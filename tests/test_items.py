import json

import pytest

from dartboard.config import config
from dartboard.items import UploaderMeta
from dartboard.upload import DartboardItem, _json_merge


def make_item_path(tmp_path, name="valid-item"):
    path = tmp_path / name
    path.mkdir()
    return path


def test_uploader_meta_loads_camel_case_fields():
    settings = UploaderMeta.from_json(
        '{"setScanner": false, "setUploadState": true, '
        '"sendSizeHint": true, "derive": false}'
    )

    assert settings == UploaderMeta(
        set_scanner=False,
        set_upload_state=True,
        send_size_hint=True,
        derive=False,
    )


def test_json_merge_overwrites_existing_keys():
    initial: dict[str, str | list[str]] = {
        "title": "old title",
        "collection": "opensource",
    }

    merged = _json_merge(initial, {"title": "new title", "tag": ["one", "two"]})

    assert merged == {
        "title": "new title",
        "collection": "opensource",
        "tag": ["one", "two"],
    }


@pytest.mark.parametrize(
    "identifier",
    ["four", "contains space", "a" * 101],
)
def test_item_rejects_invalid_identifiers(tmp_path, identifier):
    config.fast = True
    with pytest.raises(ValueError, match="valid identifier"):
        DartboardItem(path=make_item_path(tmp_path, identifier))


def test_item_requires_a_directory(tmp_path):
    file_path = tmp_path / "valid-item"
    file_path.write_text("not a directory", encoding="utf-8")

    with pytest.raises(ValueError, match="is not a directory"):
        DartboardItem(path=file_path)


def test_item_discovers_identifier_without_archive_lookup_in_fast_mode(tmp_path):
    config.fast = True

    item = DartboardItem(path=make_item_path(tmp_path, "my-item.1"))

    assert item.identifier == "my-item.1"
    assert item.item_exists is False


def test_load_meta_info_applies_settings_and_adds_scanner(tmp_path):
    config.fast = True
    path = make_item_path(tmp_path)
    (path / "__ia_meta.json").write_text(
        json.dumps({"title": "Example", "scanner": "prior scanner"}),
        encoding="utf-8",
    )
    (path / "__uploader_meta.json").write_text(
        '{"setUploadState": true, "derive": false}',
        encoding="utf-8",
    )

    metadata, settings = DartboardItem(path=path)._load_meta_info()

    assert metadata["title"] == "Example"
    assert metadata["scanner"][0] == "prior scanner"
    assert any(value.startswith("dartboard (v") for value in metadata["scanner"])
    assert metadata["upload_state"] == "uploading"
    assert settings.set_upload_state is True
    assert settings.derive is False


def test_load_meta_info_does_not_duplicate_dartboard_scanner(tmp_path):
    config.fast = True
    path = make_item_path(tmp_path)
    (path / "__ia_meta.json").write_text(
        '{"scanner": ["custom", "dartboard (v1.0.0)"]}',
        encoding="utf-8",
    )

    metadata, _ = DartboardItem(path=path)._load_meta_info()

    assert sum("dartboard" in value for value in metadata["scanner"]) == 1


def test_get_files_to_upload_skips_top_level_metadata_and_nested_folders(tmp_path):
    config.fast = True
    path = make_item_path(tmp_path)
    (path / "payload.txt").write_text("data", encoding="utf-8")
    (path / "__ia_meta.json").write_text("{}", encoding="utf-8")
    nested = path / "nested"
    nested.mkdir()
    (nested / "__notes.txt").write_text("included", encoding="utf-8")

    files = DartboardItem(path=path)._get_files_to_upload()

    assert {destination for destination in files.values()} == {
        "payload.txt",
        "nested/__notes.txt",
    }


def test_calculate_size_hint_sums_file_sizes(tmp_path):
    config.fast = True
    path = make_item_path(tmp_path)
    first = path / "first.bin"
    second = path / "second.bin"
    first.write_bytes(b"123")
    second.write_bytes(b"45678")
    item = DartboardItem(path=path)

    assert item._calculate_size_hint(
        {str(first): "first.bin", str(second): "second.bin"}
    ) == 8
