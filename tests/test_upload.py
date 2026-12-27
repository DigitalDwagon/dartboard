import json

import pytest
import requests
from internetarchive.exceptions import ItemLocateError

from dartboard import cache
from dartboard.config import config
from dartboard.items import UploaderMeta
from dartboard.upload import DartboardItem


class FakeItem:
    def __init__(self, *, exists=False, metadata=None, files=None):
        self.exists = exists
        self.identifier = "valid-item"
        self.metadata = metadata or {}
        self.files = files or []
        self.upload_calls = []
        self.metadata_updates = []

    def upload(self, **kwargs):
        self.upload_calls.append(kwargs)
        return []

    def modify_metadata(self, changes):
        self.metadata_updates.append(changes)
        response = requests.Response()
        response.status_code = 200
        return response


def make_item_path(tmp_path, *, with_metadata=True):
    path = tmp_path / "valid-item"
    path.mkdir()
    (path / "payload.txt").write_text("payload", encoding="utf-8")
    if with_metadata:
        (path / "__ia_meta.json").write_text(
            '{"collection": "opensource", "mediatype": "data", "title": "Example"}',
            encoding="utf-8",
        )
    return path


def test_upload_requires_required_metadata_for_a_new_item(tmp_path):
    config.fast = True
    path = make_item_path(tmp_path, with_metadata=False)

    with pytest.raises(RuntimeError, match="mediatype or collection"):
        DartboardItem(path=path).upload()


def test_upload_requires_collection_and_mediatype_for_a_new_item(tmp_path):
    config.fast = True
    path = make_item_path(tmp_path)
    (path / "__ia_meta.json").write_text('{"title": "Example"}', encoding="utf-8")

    with pytest.raises(RuntimeError, match="mediatype or collection"):
        DartboardItem(path=path).upload()


def test_upload_sends_files_and_queues_derive_only_on_last_file(
    tmp_path, monkeypatch
):
    config.fast = True
    path = make_item_path(tmp_path)
    second = path / "second.txt"
    second.write_text("second", encoding="utf-8")
    fake_item = FakeItem()
    monkeypatch.setattr(cache, "get_item", lambda identifier, **kwargs: fake_item)

    assert DartboardItem(path=path).upload() is True

    assert len(fake_item.upload_calls) == 2
    assert {next(iter(call["files"])) for call in fake_item.upload_calls} == {
        "payload.txt",
        "second.txt",
    }
    assert sum(call["queue_derive"] for call in fake_item.upload_calls) == 1
    assert fake_item.upload_calls[-1]["metadata"]["title"] == "Example"


def test_item_loggers_do_not_duplicate_lines(tmp_path, capsys):
    config.fast = True
    path = make_item_path(tmp_path)
    first = DartboardItem(path=path)
    second = DartboardItem(path=path)

    first.logger.info("single log line")

    assert first.logger is not second.logger
    assert capsys.readouterr().err.count("single log line") == 1


def test_upload_sends_size_hint_when_enabled_for_new_item(tmp_path, monkeypatch):
    config.fast = True
    path = make_item_path(tmp_path)
    (path / "__uploader_meta.json").write_text(
        '{"sendSizeHint": true}', encoding="utf-8"
    )
    fake_item = FakeItem()
    monkeypatch.setattr(cache, "get_item", lambda identifier, **kwargs: fake_item)

    DartboardItem(path=path).upload()

    assert fake_item.upload_calls[0]["headers"]["x-archive-size-hint"] == "7"


def test_upload_dry_run_does_not_upload_or_remove_files(tmp_path, monkeypatch):
    config.fast = True
    config.dry_run = True
    path = make_item_path(tmp_path)
    fake_item = FakeItem()
    monkeypatch.setattr(cache, "get_item", lambda identifier, **kwargs: fake_item)

    DartboardItem(path=path).upload()

    assert fake_item.upload_calls == []
    assert (path / "payload.txt").exists()
    assert (path / "__ia_meta.json").exists()


def test_upload_propagates_http_response_errors(tmp_path, monkeypatch):
    config.fast = True
    path = make_item_path(tmp_path)
    response = requests.Response()
    response.status_code = 500
    fake_item = FakeItem()
    fake_item.upload = lambda **kwargs: [response]
    monkeypatch.setattr(cache, "get_item", lambda identifier, **kwargs: fake_item)

    with pytest.raises(requests.HTTPError):
        DartboardItem(path=path).upload()


def test_existing_item_uploads_and_updates_only_changed_metadata(
    tmp_path, monkeypatch
):
    config.fast = False
    path = make_item_path(tmp_path)
    (path / "__uploader_meta.json").write_text(
        '{"setUploadState": true}', encoding="utf-8"
    )
    fake_item = FakeItem(
        exists=True,
        metadata={"collection": "opensource", "title": "Old title"},
    )
    monkeypatch.setattr(cache, "get_item", lambda identifier, **kwargs: fake_item)
    monkeypatch.setattr(cache, "wait_for_item", lambda identifier: fake_item)

    assert DartboardItem(path=path).upload() is True

    assert len(fake_item.upload_calls) == 1
    changes = fake_item.metadata_updates[0]
    assert changes["title"] == "Example"
    assert changes["upload-state"] == "uploaded"
    assert "collection" not in changes


def test_new_item_without_post_upload_metadata_edits_skips_item_lookup(
    tmp_path, monkeypatch
):
    config.fast = False
    path = make_item_path(tmp_path)
    fake_item = FakeItem(exists=False)
    monkeypatch.setattr(cache, "get_item", lambda identifier, **kwargs: fake_item)

    def unexpected_wait(identifier):
        raise AssertionError("A newly uploaded item should not need to be fetched")

    monkeypatch.setattr(cache, "wait_for_item", unexpected_wait)

    assert DartboardItem(path=path).upload() is True

    assert len(fake_item.upload_calls) == 1
    assert fake_item.metadata_updates == []


def test_daemon_defers_metadata_when_item_is_not_locatable(
    tmp_path, monkeypatch, capsys
):
    config.fast = False
    config.daemon_mode = True
    path = make_item_path(tmp_path)
    fake_item = FakeItem(exists=True)

    def reject_metadata_update(changes):
        raise ItemLocateError("item is not available yet")

    fake_item.modify_metadata = reject_metadata_update
    monkeypatch.setattr(cache, "get_item", lambda identifier, **kwargs: fake_item)

    assert DartboardItem(path=path).upload() is True

    saved_changes = json.loads((path / "__ia_meta.json").read_text(encoding="utf-8"))
    assert saved_changes["title"] == "Example"
    output = capsys.readouterr().err
    assert output.count("Metadata changes:") == 1
    assert "deferring changes" in output
    assert "metadata changes are pending" in output
    assert "Traceback" not in output


def test_daemon_defers_metadata_when_item_is_not_yet_visible(
    tmp_path, monkeypatch, capsys
):
    config.fast = False
    config.daemon_mode = True
    path = make_item_path(tmp_path)
    (path / "__uploader_meta.json").write_text(
        '{"setUploadState": true}', encoding="utf-8"
    )
    fake_item = FakeItem(exists=False)
    monkeypatch.setattr(cache, "get_item", lambda identifier, **kwargs: fake_item)

    assert DartboardItem(path=path).upload() is True

    saved_changes = json.loads((path / "__ia_meta.json").read_text(encoding="utf-8"))
    assert saved_changes == {"upload-state": "uploaded"}
    assert fake_item.metadata_updates == []
    assert (
        "Upload completed successfully, but metadata changes are pending for the next pass."
        in capsys.readouterr().err
    )


def test_metadata_diff_merges_lists_and_applies_additional_files_in_order(
    tmp_path, monkeypatch
):
    config.fast = True
    path = make_item_path(tmp_path)
    (path / "__ia_meta.json.2").write_text('{"title": "second"}', encoding="utf-8")
    (path / "__ia_meta.json.1").write_text(
        '{"title": "first"}', encoding="utf-8"
    )
    item = DartboardItem(path=path)
    existing = FakeItem(
        exists=True,
        metadata={"subject": ["old"], "title": "old"},
    )
    monkeypatch.setattr(cache, "get_item", lambda identifier, **kwargs: existing)

    changes = item._get_metadata_changes(
        UploaderMeta(set_scanner=False),
        {"subject": ["old", "new"], "title": "ignored"},
    )

    assert changes["title"] == "second"
    assert set(changes["subject"]) == {"old", "new"}


def test_new_item_metadata_changes_include_upload_complete_state(tmp_path):
    config.fast = True
    path = make_item_path(tmp_path)
    item = DartboardItem(path=path)

    changes = item._get_metadata_changes(
        UploaderMeta(set_upload_state=True, set_scanner=False),
        {"title": "Example", "upload-state": "uploading"},
        new_item=True,
    )

    assert changes == {"upload-state": "uploaded"}


def test_new_item_metadata_changes_include_additional_file_overrides_only(tmp_path):
    config.fast = True
    path = make_item_path(tmp_path)
    (path / "__ia_meta.json.1").write_text(
        '{"title": "Updated title", "subject": "new subject"}',
        encoding="utf-8",
    )
    item = DartboardItem(path=path)

    changes = item._get_metadata_changes(
        UploaderMeta(set_scanner=False),
        {"title": "Example", "mediatype": "data", "collection": "opensource"},
        new_item=True,
    )

    assert changes == {"title": "Updated title", "subject": "new subject"}
