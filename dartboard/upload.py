import errno
from functools import reduce
import hashlib
import json
import logging
import os
import re
import shutil
from pathlib import Path

import requests
from internetarchive.exceptions import ItemLocateError

from dartboard import cache
from dartboard.__version__ import version
from dartboard.config import config
from dartboard.items import UploaderMeta


def _json_merge(initial: dict[str, str | list[str]], changes: dict[str, str | list[str]]) -> dict[
    str, str | list[str]]:
    # TODO: are there any fields we should merge instead of simple overwriting
    for key, value in changes.items():
        initial[key] = value
    return initial

class DartboardItem:
    def _detect_identifier(self) -> str:
        """
        :return: the identifier of the item, raises ValueError if it is not a valid Internet Archive identifier
        """
        identifier: str = self.path.name
        if not identifier:
            raise ValueError(f"{self.path} does not have an identifier")

        # identifier validity: https://archive.org/developers/metadata-schema/index.html#archive-org-identifiers
        if not re.match(r"^[a-zA-Z0-9-_.]{5,100}$", identifier):
            raise ValueError(f"{identifier} is not a valid identifier. Identifiers should be 5-100 characters long and can only contain letters, numbers, dashes, underscores, and periods.")

        return identifier

    def __init__(self, *, path: Path):


        if not path.is_dir():
            raise ValueError(f"Provided item path ({path}) is not a directory.")

        self.path: Path = path.absolute()
        self.identifier: str = self._detect_identifier()

        self.logger: logging.Logger = logging.Logger(f"{__name__}.{self.identifier}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False

        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter(f'%(asctime)s | {self.identifier} | %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
        self.logger.addHandler(handler)

        self.item_exists: bool = False
        if not config.fast:
            self.item_exists = cache.get_item(self.identifier).exists

    def _move_file(self, file: Path, parent: Path):
        """
        Move a file to a given location, preserving item directory structure. For example, if file is
        "dartboard-staging/IDENTIFIER/a/b/c.txt" and parent is "dartboard-done/", the file would move to
        "dartboard-done/IDENTIFIER/a/b/c.txt"
        :param file: The file to move
        :param parent: The new parent directory of the file
        :return:
        """
        rel_path = file.absolute().relative_to(self.path)
        destination = parent / self.identifier / rel_path

        if config.dry_run:
            self.logger.info(f"Dry run: Skipped moving {file} to {destination}")
            return

        self.logger.info(f"Moving {str(file)} to {str(destination)}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        _ = shutil.move(str(file), str(destination))

    def _fail_file(self, file: Path):
        """
        Marks a file as failed. In daemon mode, this moves it to the failed files directory. Otherwise, the upload is
        stopped.
        :param file: The file being failed
        """
        if not config.daemon_mode:
            raise RuntimeError(f"A file was failed: {file}")

        self.logger.error(f"A file was failed: {file}")
        self._move_file(file=file, parent=Path(config.failure_directory))

    def _finish_file(self, file: Path):
        if config.dry_run:
            self.logger.info(f"Dry run: Not cleaning up {file}")
            return
        if config.delete_after_upload:
            self.logger.info(f"Deleting finished file {str(file)}")
            file.unlink()
            return
        if config.daemon_mode:
            self._move_file(file, Path(config.done_directory))

    def _get_files_to_upload(self) -> dict[str, str]:
        """
        :return: a dict [absolute path on disk: relative path inside Internet Archive item] of files to be uploaded
        """
        files: dict[str, str] = {}
        for dirpath, _, filenames in os.walk(self.path):
            for f in filenames:
                fp = Path(dirpath) / f
                # skip if it is symbolic link
                if fp.is_symlink():
                    continue

                # get the relative path
                rel_path = fp.relative_to(self.path).as_posix()
                abs_path = str(fp.resolve())
                files[abs_path] = rel_path

        # remove __ia_meta.json and __uploader_meta.json from the list
        for filepath, destination in list(files.items()):
            if destination.startswith("__"):
                _ = files.pop(filepath, None)

        if self.item_exists:
            return self._remove_existing_ia_files(files)

        return files

    def _remove_existing_ia_files(self, files: dict[str, str]):
        """
        Take a dict of files to upload, and remove any files already existing in the file with matching hashes
        :param files: The files to check against the IA item
        :return:
        """
        for filepath, destination in list(files.items()):
            ia_file = next((f for f in cache.get_item(self.identifier).files if f.get("name") == destination), None)

            if ia_file:
                md5_remote = ia_file.get("md5")
                if not md5_remote:
                    self.logger.error(
                        f"{destination} already exists in {self.identifier}. No md5 to compare, failing file...")
                    self._fail_file(Path(filepath))
                    _ = files.pop(filepath, None)
                    continue

                try:
                    with open(filepath, "rb") as f:
                        md5_local = hashlib.file_digest(f, "md5").hexdigest()
                except Exception:
                    self.logger.error(f"Failed to read local file {filepath} for hashing", exc_info=True)
                    raise

                if md5_remote == md5_local:
                    self.logger.info(f"{destination} already exists in {self.identifier}. Skipping...")
                    _ = files.pop(filepath, None)
                    self._finish_file(Path(filepath))
                    continue
                else:
                    self.logger.error(
                        f"{destination} already exists in {self.identifier}, but the hashes don't match. Failing file...")
                    self.logger.error(f"local file: {md5_local}")
                    self.logger.error(f"remote file: {md5_remote}")
                    self._fail_file(Path(filepath))
                    _ = files.pop(filepath, None)
                    continue

        return files

    def _load_meta_info(self) -> tuple[dict[str, str | list[str]], UploaderMeta]:
        metadata = {}
        settings: UploaderMeta | None = None

        try:
            meta_path = self.path / "__uploader_meta.json"
            if meta_path.exists():
                with meta_path.open("r") as meta_file:
                    settings_raw = meta_file.read()
                    if settings_raw:
                        settings = UploaderMeta.from_json(settings_raw)
        except FileNotFoundError:
            pass

        try:
            with open(self.path / "__ia_meta.json", "r") as meta_file:
                raw_metadata = meta_file.read()
                if raw_metadata:
                    metadata = json.loads(raw_metadata)
        except FileNotFoundError:
            pass

        if not settings:
            settings = UploaderMeta()

        # make metadata changes that depend on settings
        if settings.set_scanner:
            if "scanner" not in metadata or not metadata["scanner"]:
                metadata["scanner"] = []
            if isinstance(metadata["scanner"], str):
                metadata["scanner"] = [metadata["scanner"]]

            if not any("dartboard" in i for i in metadata["scanner"]):
                # to prevent duplicates in case meta has dartboard from some previous run
                metadata["scanner"].append(f"dartboard (v{version})")

        if settings.set_upload_state:
            metadata["upload-state"] = "uploading"

        return metadata, settings

    def _calculate_size_hint(self, files: dict[str, str]) -> int:
        """
        Calculate the size of the files in the IA item
        :param files: The files to calculate the size of
        :return:
        """
        total: int = 0
        for local_path, remote_path in list(files.items()):
            total += os.path.getsize(local_path)
        return total

    def _cleanup_empty_directories(self):
        """
        Cleans up any empty directories left behind on the disk, including the item path itself if empty.
        """
        for dirpath, dirnames, _ in os.walk(self.path, topdown=False):
            directories = [Path(dirpath) / name for name in dirnames]
            directories.append(Path(dirpath))

            for directory in directories:
                if directory.is_symlink() or not directory.is_dir():
                    continue
                if any(directory.iterdir()):
                    continue

                if config.dry_run:
                    self.logger.info(f"Dry run: Skipped removing empty directory {directory}")
                    continue

                self.logger.info(f"Cleanup: Removing empty directory {directory}")
                try:
                    directory.rmdir()
                except OSError as error:
                    if error.errno in (errno.ENOTEMPTY, errno.EEXIST) or getattr(error, "winerror", None) == 145:
                        self.logger.info(f"Skipping directory that is no longer empty: {directory}")
                        continue
                    raise

    def _get_metadata_changes(self, settings: UploaderMeta, metadata: dict[str, str | list[str]], *, new_item: bool = False) -> dict[str, str | list[str]]:
        existing_diff: dict[str, str | list[str]] = {}
        item_metadata: dict[str, str | list[str]] = {}

        if not new_item:
            item = cache.get_item(self.identifier) # no cache=False here since waiting for the item will get a fresh one into the cache already
            item_metadata = item.metadata

            # diff the metadata
            # keys that are in metadata but not in item_metadata or keys that are present in both, but have different values
            # ignore keys that are only in item_metadata
            for key in metadata.keys():
                if key == "description" and "<a" in metadata[key]:
                    # TODO: IA sanitizes description HTML (eg. with nofollow) so this will result in us always updating the description field...
                    # For now we just skip it
                    continue

                if key == "scanner":
                    # Don't add the dartboard scanner to existing items
                    item_scanner = item_metadata.get(key, [])
                    item_scanner_values = item_scanner if isinstance(item_scanner, list) else [item_scanner]
                    metadata_scanner = metadata[key]
                    metadata_scanner_values = metadata_scanner if isinstance(metadata_scanner, list) else [metadata_scanner]
                    scanner_additions = [
                        value
                        for value in metadata_scanner_values
                        if value not in item_scanner_values and "dartboard" not in value
                    ]
                    if scanner_additions:
                        existing_diff[key] = list(set(item_scanner_values) | set(scanner_additions))
                    continue

                if key not in item_metadata:
                    existing_diff[key] = metadata[key]
                    continue

                if isinstance(item_metadata[key], list) or isinstance(metadata[key], list):
                    item_value = item_metadata[key] if isinstance(item_metadata[key], list) else [item_metadata[key]]
                    metadata_value = metadata[key] if isinstance(metadata[key], list) else [metadata[key]]
                    value = list(set(item_value) | set(metadata_value))

                    if len(value) > len(item_value):
                        existing_diff[key] = value  # pyright: ignore[reportArgumentType] TODO
                    continue

                if item_metadata[key] != metadata[key]:
                    existing_diff[key] = metadata[key]
        else:
            # The initial upload already sent this metadata; only apply post-upload edits.
            existing_diff = {}

        # Check for __ia_meta.json.(N)
        additional_files = [f for f in self.path.iterdir() if not f.is_dir() and not f.is_symlink() and f.name.startswith("__ia_meta.json.")]
        additional_files.sort() # apply changes in order

        all_diffs = [existing_diff]
        for f in additional_files:
            with open(f, "r", encoding="utf-8") as file:
                all_diffs.append(json.load(file))

        if settings.set_upload_state:
            all_diffs.append({"upload-state": "uploaded"})

        changes: dict[str, str | list[str]] = reduce(_json_merge, all_diffs)

        if not new_item:
            for key, value in list(changes.items()):
                item_value = item_metadata.get(key)
                if not isinstance(item_value, list):
                    continue
                if isinstance(value, list):
                    already_present = all(entry in item_value for entry in value)
                else:
                    already_present = value in item_value
                if already_present:
                    del changes[key]

        self.logger.info(f"Finished merging metadata. Changes: {changes}")

        if (self.path / "__ia_meta.json").exists():
            additional_files.append(self.path / "__ia_meta.json")

        self.logger.info("Completing IA metadata files...")
        for f in additional_files:
            self._finish_file(f)

        return changes

    def _needs_metadata_check(self, settings: UploaderMeta) -> bool:
        """
        Whether the metadata at IA needs to be checked, diffed, and updated after upload
        :param settings: uploader settings
        :return: true (check for changes) or false (don't check for changes)
        """
        if config.fast or config.dry_run:
            # Fast mode never checks against IA, and dry run can't do this style check.
            return False

        if self.item_exists and (self.path / "__ia_meta.json").exists():
            # Since the item wasn't newly created, any metadata may need to be reconciled
            return True

        if settings.set_upload_state:
            # Upload state requires a metadata change after every upload
            return True

        for f in self.path.iterdir():
            # __ia_meta.json.N is always reconciled after the fact
            if not f.is_dir() and not f.is_symlink() and f.name.startswith("__ia_meta.json."):
                return True

        # Technically, set_scanner could add scanner metadata even if there's no metadata file present. However, this
        # really is not worth checking for, and is probably not the expected or desired outcome when adding files to an
        # item created by a different tool.
        return False

    def _update_metadata(self, settings: UploaderMeta, metadata: dict[str, str | list[str]]) -> bool:
        """
        Update item metadata.
        :param settings:
        :param metadata:
        :return: True if no changes are necessary or all changes were completed successfully, otherwise returns the needed changes
        """
        self.logger.info("Starting post-upload metadata checks...")
        if not self._needs_metadata_check(settings):
            self.logger.info("Metadata changes are not necessary, skipping check")
            return True

        # If the item was newly created, all we have to do is change upload-state and similar if necessary,
        # and apply changes from "__ia_meta.json.1" and further files.
        # Otherwise, we should diff the metadata first.
        # In daemon mode, if the item isn't immediately available, we should just write __ia_meta.json with changes
        # and exit, edits can be picked up in the next regular on-disk pass, instead of busy-waiting for the item to
        # be ready.

        if settings.set_upload_state:
            metadata["upload-state"] = "uploaded"

        metadata_changes = None

        try:
            if config.daemon_mode:
                item = cache.get_item(self.identifier, cache=False)
            else:
                item = cache.wait_for_item(self.identifier)
            metadata_changes = self._get_metadata_changes(settings, metadata, new_item=not self.item_exists)

            if not metadata_changes:
                return True

            if item.exists:
                self.logger.info(f"Updating metadata for {self.identifier}...")
                self.logger.info(f"Metadata changes: {json.dumps(metadata_changes, indent=4)}")
                response = item.modify_metadata(metadata_changes)  # TODO will the library raise for status for us?
                if not isinstance(response, requests.Response):
                    raise RuntimeError(f"Failed to update metadata for {self.identifier}: {response}")
                response.raise_for_status()
                return True

        except ItemLocateError as e:
            if not config.daemon_mode:
                raise e
            self.logger.warning(
                f"Item {self.identifier} is not available for metadata updates yet; deferring changes: {e}")
        except Exception as e:
            if not config.daemon_mode:
                raise e
            self.logger.exception(f"Failed to update metadata for {self.identifier}: {e}")

        # If we reach this point, update must have failed or there was an exception updating the item
        if metadata_changes is not None:
            self.logger.info("Writing metadata changes to __ia_meta.json for next pass...")
            with open(self.path / "__ia_meta.json", "w", encoding="utf-8") as file:
                _ = file.write(json.dumps(metadata_changes, indent=4))
        return False


    def upload(self) -> bool:
        self.logger.info(f"Uploading {self.path}...")
        self.logger.info(f"Identifier: {self.identifier} - this item will try to upload to https://archive.org/details/{self.identifier}")

        metadata, settings = self._load_meta_info()
        if not self.item_exists:
            if not metadata:
                raise RuntimeError(f"No metadata found for {self.identifier} and the item doesn't already exist. Can't upload.")
            if not "mediatype" in metadata or not "collection" in metadata:
                raise RuntimeError(f"{self.identifier} doesn't exist, and mediatype or collection metadata is missing. Can't upload.")
        self.logger.info(f"Metadata: {json.dumps(metadata, indent=4)}") # TODO is this worth keeping?

        files_to_upload = self._get_files_to_upload()
        headers: dict[str, str | list[str]] = {}

        if not files_to_upload and config.fast:
            self.item_exists = cache.get_item(self.identifier).exists

        if not files_to_upload and not self.item_exists:
            raise RuntimeError("There are no files to upload and the item does not exist, aborting.")

        if settings.send_size_hint and not self.item_exists:
            headers["x-archive-size-hint"] = str(self._calculate_size_hint(files_to_upload))

        item = cache.get_item(self.identifier)
        for index, (local_path, remote_path) in enumerate(list(files_to_upload.items())):
            self.logger.info(f"Uploading {local_path}...")

            if config.dry_run:
                self.logger.info(f"Dry run, not uploading {local_path}...")
                continue

            try:
                result = item.upload(
                    files={remote_path: local_path},
                    metadata=metadata,
                    headers=headers,
                    queue_derive=settings.derive and index == len(files_to_upload) - 1,
                )

                for resp in result:
                    if not isinstance(resp, requests.Response):
                        continue
                    resp.raise_for_status() # TODO is this necessary, or will the library raise for us?
            except Exception as e:
                self.logger.exception(f"Failed to upload {local_path}: {e}")
                raise e

            self._finish_file(Path(local_path))

        # Yay, upload complete! Post upload metadata tasks
        metadata_success = self._update_metadata(settings, metadata)
        if not metadata_success:
            self.logger.info(f"Upload completed successfully, but metadata changes are pending for the next pass.")
            return True

        self.logger.info(f"Final cleanup...")
        if (self.path / "__ia_meta.json").exists():
            self._finish_file(self.path / "__ia_meta.json")
        if (self.path / "__uploader_meta.json").exists():
            self._finish_file(self.path / "__uploader_meta.json")
        self._cleanup_empty_directories()

        self.logger.info(f"Success! Upload complete - {self.identifier} is now available at https://archive.org/details/{self.identifier}")
        return True