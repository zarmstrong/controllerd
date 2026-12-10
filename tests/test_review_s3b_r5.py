"""Review round 5 of stage 3b (#12): a chmod the filesystem reports as done
but ignores (CIFS without Unix extensions, noperm mounts) must not pass."""

import os
import stat

import pytest

from controllerd import storage, store


def _ignoring_fchmod(monkeypatch):
    """os.fchmod that succeeds and changes nothing, as such filesystems do."""
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: None)


def test_r5_1_prepare_refuses_when_chmod_700_is_ignored(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    os.chmod(data, 0o755)
    checked = storage.inspect_dir(data)
    _ignoring_fchmod(monkeypatch)
    with pytest.raises(storage.StorageError, match="ignored"):
        storage.prepare(checked)
    assert stat.S_IMODE(os.stat(data).st_mode) == 0o755
    assert not (data / "logs").exists()  # refused before logs/ is created


def test_r5_1_atomic_write_refuses_when_chmod_is_ignored(tmp_path, monkeypatch):
    # A CIFS mount with file_mode=0644 reports every file as 0644, whatever
    # chmod asked (mkstemp's own 0600 included).
    real = os.fchmod
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: real(fd, 0o644))
    target = tmp_path / "state.json"
    with pytest.raises(storage.StorageError, match="ignored"):
        store.atomic_write(target, "{}")
    assert not target.exists()
    assert [p for p in tmp_path.iterdir()] == []  # no temp file left


def test_r6_3_session_key_refused_when_chmod_is_ignored(tmp_path, monkeypatch):
    # Round 6: the session key's own create path (a sibling of round 5's).
    real = os.fchmod
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: real(fd, 0o644))
    with pytest.raises(OSError):
        storage.create_session_key(tmp_path)
    assert not (tmp_path / "session.key").exists()
    assert [p for p in tmp_path.iterdir()] == []  # no temp file left
