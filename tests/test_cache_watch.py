from datetime import datetime, timedelta
from typing import cast
from concurrent.futures import ThreadPoolExecutor

from dartboard import cache, watch
from dartboard.config import config
from internetarchive import Item


class FakeItem:
    def __init__(self, exists):
        self.exists = exists


def test_get_item_uses_cache_until_cache_is_disabled(monkeypatch):
    fetched = []

    def fake_get_item(identifier, archive_session=None):
        item = FakeItem(exists=bool(fetched))
        fetched.append(identifier)
        return item

    monkeypatch.setattr(cache.ia, "get_item", fake_get_item)

    first = cache.get_item("valid-item")
    cached = cache.get_item("valid-item")
    refreshed = cache.get_item("valid-item", cache=False)

    assert first is cached
    assert refreshed is not first
    assert fetched == ["valid-item", "valid-item"]


def test_get_item_refreshes_stale_cache(monkeypatch):
    fetched = []
    monkeypatch.setattr(
        cache.ia,
        "get_item",
        lambda identifier, archive_session=None: fetched.append(identifier)
        or FakeItem(exists=True),
    )
    cache.items["valid-item"] = (
        cast(Item, cast(object, FakeItem(exists=False))),
        datetime.now() - timedelta(seconds=cache.CACHE_TTL_SECONDS + 1),
    )

    result = cache.get_item("valid-item")

    assert result.exists is True
    assert fetched == ["valid-item"]


def test_wait_for_item_retries_then_returns_when_item_exists(monkeypatch):
    results = iter([FakeItem(False), FakeItem(True)])
    monkeypatch.setattr(cache, "get_item", lambda identifier, cache=False: next(results))
    monkeypatch.setattr(cache.time, "sleep", lambda seconds: None)

    result = cache.wait_for_item("valid-item")

    assert result.exists is True


def test_wait_for_item_raises_after_retry_limit(monkeypatch):
    monkeypatch.setattr(cache, "MAX_WAIT_FOR_ITEM_TRIES", 2)
    monkeypatch.setattr(cache, "get_item", lambda identifier, cache=False: FakeItem(False))
    monkeypatch.setattr(cache.time, "sleep", lambda seconds: None)

    try:
        cache.wait_for_item("valid-item")
    except RuntimeError as error:
        assert "not created after 2 tries" in str(error)
    else:
        raise AssertionError("wait_for_item should fail when item never appears")


def test_find_item_folder_identifies_item_for_nested_file(tmp_path):
    staging = tmp_path / "staging"
    item_path = staging / "valid-item"
    item_path.mkdir(parents=True)
    nested_file = item_path / "nested" / "payload.txt"
    nested_file.parent.mkdir()
    nested_file.write_text("payload", encoding="utf-8")
    config.staging_directory = str(staging)

    assert watch.find_item_folder(str(nested_file)) == item_path.resolve()


def test_find_item_folder_rejects_paths_outside_staging(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    config.staging_directory = str(staging)

    assert watch.find_item_folder(str(tmp_path / "elsewhere" / "file.txt")) is None
    assert watch.find_item_folder(str(staging)) is None


def test_scan_staging_directory_submits_each_item(tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    (staging / "valid-one").mkdir(parents=True)
    (staging / "valid-two").mkdir()
    (staging / "plain-file.txt").write_text("ignored", encoding="utf-8")
    config.staging_directory = str(staging)

    submitted = []
    monkeypatch.setattr(
        watch, "submit_upload", lambda path, queued_at: submitted.append(path)
    )
    executor = ThreadPoolExecutor(max_workers=2)
    watch.scan_staging_directory(executor)
    executor.shutdown(wait=True)

    assert {path.name for path in submitted} == {
        "valid-one",
        "valid-two",
    }


def test_submit_upload_runs_until_item_is_removed_and_clears_in_progress(
    tmp_path, monkeypatch
):
    item_path = tmp_path / "valid-item"
    item_path.mkdir()
    calls = []

    class FakeDartboardItem:
        def __init__(self, path):
            self.path = path

        def upload(self):
            calls.append(self.path)
            if len(calls) == 2:
                self.path.rmdir()
            return True

    monkeypatch.setattr(watch, "DartboardItem", FakeDartboardItem)
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    config.start_delay = 0

    watch.submit_upload(item_path)

    assert len(calls) == 2
    assert str(item_path.absolute()) not in watch.in_progress_items


def test_submit_upload_skips_start_delay_after_waiting_in_queue(tmp_path, monkeypatch):
    item_path = tmp_path / "valid-item"
    item_path.mkdir()
    sleeps = []

    class FakeDartboardItem:
        def __init__(self, path):
            self.path = path

        def upload(self):
            self.path.rmdir()
            return True

    monkeypatch.setattr(watch, "DartboardItem", FakeDartboardItem)
    monkeypatch.setattr(watch.time, "sleep", sleeps.append)
    config.start_delay = 5

    watch.submit_upload(item_path, queued_at=watch.time.monotonic() - 10)

    assert sleeps == []
