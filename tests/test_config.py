import json
import os

from dartboard.config import Config, config, load_config


def test_config_defaults():
    assert Config() == Config(
        s3_key="",
        s3_secret="",
        dry_run=False,
        delete_after_upload=False,
        fast=False,
        daemon_mode=False,
        staging_directory="./dartboard-staging",
        failure_directory="./dartboard-failed",
        done_directory="./dartboard-done",
        start_delay=5,
        max_concurrent_uploads=3,
        scan_interval=3600,
    )


def test_load_config_updates_known_fields_and_ignores_unknown_fields(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "s3_key": "test-key",
                "fast": True,
                "unknown_option": "ignored",
            }
        ),
        encoding="utf-8",
    )
    original_config = config

    load_config(str(config_path))

    assert config is original_config
    assert config.s3_key == "test-key"
    assert config.fast is True
    assert not hasattr(config, "unknown_option")


def test_load_config_uses_ia_cli_config_when_explicit_config_is_missing(
    tmp_path, monkeypatch
):
    ia_config = tmp_path / "ia.ini"
    ia_config.write_text(
        " [s3]\naccess = configured-key\nsecret = configured-secret\n",
        encoding="utf-8",
    )
    explicit_config = tmp_path / "missing.json"
    monkeypatch.setattr(os.path, "exists", lambda path: path == str(ia_config))
    monkeypatch.setattr(os.path, "expanduser", lambda path: str(ia_config))

    load_config(str(explicit_config))

    assert config.s3_key == "configured-key"
    assert config.s3_secret == "configured-secret"


def test_load_config_without_any_config_reports_missing_credentials(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("dartboard.config.os.path.exists", lambda _: False)
    load_config(str(tmp_path / "missing.json"))

    assert "Couldn't find credentials" in capsys.readouterr().out
    assert config.s3_key == ""
    assert config.s3_secret == ""
