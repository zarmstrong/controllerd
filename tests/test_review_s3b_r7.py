"""Review round 7 of stage 3b (#12): a data directory that disappears
between the storage check and the Store (renamed during a restore, say) is
refused, never recreated empty."""

import dataclasses
import os

import pytest

from controllerd import cli, storage
from controllerd.web import create_app


def _vanishing_prepare(monkeypatch, moved):
    real = storage.prepare

    def prepare(checked):
        path = real(checked)
        os.rename(path, moved)  # gone right after the check passed
        return path

    monkeypatch.setattr(storage, "prepare", prepare)


def test_r7_1_cli_refuses_a_data_dir_gone_after_the_check(tmp_path, monkeypatch):
    data, moved = tmp_path / "data", tmp_path / "moved"
    data.mkdir(mode=0o700)
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(data))
    _vanishing_prepare(monkeypatch, moved)
    monkeypatch.setattr(cli, "cmd_status", lambda settings, store, args: 0)
    assert cli.main(["status", "--no-fetch"]) == 2
    assert not data.exists()  # not recreated empty


def test_r7_1_console_stays_not_ready_when_the_data_dir_goes(settings, tmp_path, monkeypatch):
    data, moved = tmp_path / "gone", tmp_path / "moved"
    data.mkdir(mode=0o700)
    # An existing key: the check reads it and creates nothing, so the build
    # (the Store) is what meets the missing directory.
    (data / "session.key").write_text("k" * 64 + "\n")
    os.chmod(data / "session.key", 0o600)
    _vanishing_prepare(monkeypatch, moved)
    # stage 3b: recovery re-execs (owner decision): the normal start's Store
    # refuses (serve would then run cold); nothing is built.
    with pytest.raises(storage.StorageError):
        create_app(dataclasses.replace(settings, data_dir=data), start_scheduler=False)
    assert not data.exists()  # not recreated empty, so no new session.key either
