import dataclasses

import pytest
from _pytest.monkeypatch import MonkeyPatch

from dartboard import cache, watch
from dartboard.config import config


@pytest.fixture(autouse=True)
def isolate_global_state(monkeypatch: MonkeyPatch):
    config_snapshot = {
        field.name: getattr(config, field.name)
        for field in dataclasses.fields(config)
    }
    cache.items.clear()
    watch.in_progress_items.clear()

    def reject_archive_requests(*args, **kwargs):
        raise AssertionError("Tests must not make Internet Archive requests")

    monkeypatch.setattr(cache.ia, "get_item", reject_archive_requests)
    yield

    for name, value in config_snapshot.items():
        setattr(config, name, value)
    cache.items.clear()
    watch.in_progress_items.clear()
