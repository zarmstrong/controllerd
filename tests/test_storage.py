"""Stage 3b: the data directory's checks (storage.py) before anything is
written, at the CLI's entry point and in the Store's open-time checks: the
directory and its known entries, the legacy modes kept as they are, new
files 0600, locks opened in place, the persistent-mount rule in a container
(the self-update helper included) and the session key's rules."""

import errno
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from controllerd import cli, identity, storage
from controllerd.store import Store

KEY64 = "k" * 64
RUNTIME_ID = "c" * 64


# -- helpers ------------------------------------------------------------------------------------------

def listing(root: Path) -> dict:
    """Everything under root (root included), as lstat sees it: what would
    show any write, chmod, replacement or new entry."""
    out = {}
    for path in [root, *sorted(root.rglob("*"))]:
        st = os.lstat(path)
        out[str(path.relative_to(root))] = (stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), st.st_ino, st.st_size,
                                            st.st_mtime_ns, st.st_ctime_ns)
    return out


def make_dir(path: Path, mode=0o700) -> Path:
    path.mkdir(parents=True)
    os.chmod(path, mode)
    return path


def write(path: Path, text: str, mode=0o600) -> Path:
    path.write_text(text)
    os.chmod(path, mode)
    return path


def legacy_data(root: Path) -> Path:
    """The owner's layout: 0700 dir, 0600 files, 0644 logs and locks, 0755
    logs/, no cancelled-helpers/, a 64-character session key."""
    data = make_dir(root / "data")
    for name in ("state.json", "snapshot.json", "users.json", "jobs.json", "notified.json", "settings.json"):
        write(data / name, "{}" if name != "jobs.json" else "[]")
    write(data / "session.key", KEY64 + "\n")
    for name in ("run.lock", "notify.lock", "state.json.lock", "session.key.lock", "users.json.lock"):
        write(data / name, "", 0o644)
    logs = make_dir(data / "logs", 0o755)
    for i in range(5):
        write(logs / f"job-2026010{i}-abcdef.log", "line\n", 0o644)
    write(logs / "self-update-20260101-000000.log", "built\n", 0o644)
    return data


class S:
    """The Settings fields storage reads."""

    def __init__(self, data_dir, in_container=False):
        self.data_dir = Path(data_dir)
        self.in_container = in_container


def mountinfo(*mounts) -> str:
    """/proc/self/mountinfo lines for (mount point, fstype) pairs (escaped as the kernel does)."""
    lines = []
    for i, (point, fstype) in enumerate(mounts, start=20):
        esc = point.replace("\\", "\\134").replace(" ", "\\040")
        lines.append(f"{i} 1 0:{i} / {esc} rw,relatime - {fstype} src rw")
    return "\n".join(lines) + "\n"


def inside(points=(), realpath=os.path.realpath) -> identity.Local:
    return identity.Local(frozenset({RUNTIME_ID}), "ctr", frozenset(points), in_container=True, realpath=realpath)


def verified(*mounts, role=identity.CONSOLE):
    ident = identity.SelfIdentity(id=RUNTIME_ID, name="controllerd", hostname="ctr", project="p", service="s",
                                  image_tag="controllerd:local", image_id="sha256:x", role=role,
                                  mounts=tuple(identity.Mount(t, src, dst) for t, src, dst in mounts))
    return lambda settings, local, cancel=None: identity.IdentityResult(identity.VERIFIED, ident)


def unverified(reason="docker inspect failed (exit 1)"):
    return lambda settings, local, cancel=None: identity.IdentityResult(identity.UNVERIFIED, reason=reason)


# -- the directory ----------------------------------------------------------------------------------

def test_missing_directory_is_a_named_refusal_and_nothing_is_created(tmp_path):
    with pytest.raises(storage.StorageError) as exc:
        storage.preflight(S(tmp_path / "parent" / "data"))
    assert "doesn't exist" in str(exc.value) and "install -d -m 700" in str(exc.value)
    assert not (tmp_path / "parent").exists()


def test_directory_owned_by_another_user_is_refused(tmp_path, monkeypatch):
    data = make_dir(tmp_path / "data")
    before = listing(data)
    monkeypatch.setattr(storage, "_euid", lambda: os.geteuid() + 1)
    with pytest.raises(storage.StorageError, match="owned by uid"):
        storage.preflight(S(data))
    assert listing(data) == before


@pytest.mark.parametrize("mode", [0o770, 0o707, 0o777, 0o720])
def test_group_or_world_writable_directory_is_refused_unchanged(tmp_path, mode):
    data = make_dir(tmp_path / "data", mode)
    before = listing(data)
    with pytest.raises(storage.StorageError, match="group- or world-writable"):
        storage.preflight(S(data))
    assert listing(data) == before  # no chmod, no logs/


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o711])
def test_looser_but_safe_directory_is_tightened_to_0700(tmp_path, mode):
    data = make_dir(tmp_path / "data", mode)
    ino = os.stat(data).st_ino
    assert storage.preflight(S(data)) == Path(os.path.realpath(data))
    assert stat.S_IMODE(os.stat(data).st_mode) == 0o700 and os.stat(data).st_ino == ino


def test_failed_tightening_refuses(tmp_path, monkeypatch):
    data = make_dir(tmp_path / "data", 0o755)

    def no_chmod(fd, mode):
        raise PermissionError(errno.EPERM, "nope")

    monkeypatch.setattr(storage.os, "fchmod", no_chmod)
    with pytest.raises(storage.StorageError, match="can't be made private"):
        storage.preflight(S(data))
    assert not (data / "logs").exists()


def test_a_file_where_the_directory_should_be_is_refused(tmp_path):
    write(tmp_path / "data", "x")
    with pytest.raises(storage.StorageError, match="not a directory"):
        storage.preflight(S(tmp_path / "data"))


@pytest.mark.parametrize("name, kind", [("state.json", "file"), ("run.lock", "file"), ("summaries-sent.json", "file"),
                                        ("session.key", "file"), ("logs", "dir"), ("cancelled-helpers", "dir")])
def test_symlinked_known_entries_are_refused(tmp_path, name, kind):
    data = make_dir(tmp_path / "data")
    target = tmp_path / "elsewhere"
    if kind == "dir":
        make_dir(target)
    else:
        write(target, "{}")
    os.symlink(target, data / name)
    before, outside = listing(data), listing(tmp_path / "elsewhere") if kind == "dir" else target.read_bytes()
    with pytest.raises(storage.StorageError, match="symbolic link"):
        storage.preflight(S(data))
    assert listing(data) == before
    assert (listing(target) if kind == "dir" else target.read_bytes()) == outside


@pytest.mark.parametrize("name, make", [
    ("state.json", lambda p: make_dir(p)),  # a directory where a file belongs
    ("logs", lambda p: write(p, "")),  # a file where a directory belongs
    ("users.json", lambda p: write(p, "{}", 0o664)),  # group-writable
    ("notify.lock", lambda p: write(p, "", 0o646)),  # world-writable
    ("cancelled-helpers", lambda p: make_dir(p, 0o775)),
])
def test_wrong_kind_or_writable_known_entries_are_refused(tmp_path, name, make):
    data = make_dir(tmp_path / "data")
    make(data / name)
    before = listing(data)
    with pytest.raises(storage.StorageError):
        storage.preflight(S(data))
    assert listing(data) == before


def test_check_stat_refuses_another_owner():
    st = os.stat_result((stat.S_IFREG | 0o600, 1, 1, 1, os.geteuid() + 1, 0, 0, 0, 0, 0))
    with pytest.raises(storage.StorageError, match="owned by uid"):
        storage.check_stat(st, "users.json", storage.FILE)


def test_unknown_entries_are_ignored(tmp_path):
    data = make_dir(tmp_path / "data")
    os.symlink("/nonexistent", data / "notes")
    write(data / "backup.tar", "x", 0o666)
    make_dir(data / "old", 0o777)
    storage.preflight(S(data))


def test_legacy_owner_layout_passes_with_nothing_changed(tmp_path):
    data = legacy_data(tmp_path)
    before = listing(data)
    assert storage.preflight(S(data)) == data
    assert listing(data) == before  # no chmod, no replaced inode, no new entry (logs/ exists, no cancelled-helpers/)
    store = Store(data)
    with store.run_lock():
        pass
    with store.lock("notify", timeout=0):
        pass
    assert store.read("state.json", None) == {} and store.helper_cancelled("controllerd-selfupdate-x") is False
    assert store.session_secret() == KEY64
    assert listing(data) == before  # locks kept their inode and 0644; the key as it was


def test_checks_create_no_state_or_key(tmp_path):
    data = make_dir(tmp_path / "data")
    storage.preflight(S(data))
    assert sorted(os.listdir(data)) == ["logs"]
    assert stat.S_IMODE(os.stat(data / "logs").st_mode) == 0o700


def test_symlinked_data_directory_is_resolved_once(tmp_path):
    real = make_dir(tmp_path / "real")
    link = tmp_path / "link"
    os.symlink(real, link)
    assert storage.preflight(S(link)) == Path(os.path.realpath(real))
    assert (real / "logs").is_dir() and link.is_symlink()


def test_new_files_are_0600_and_new_directories_0700_whatever_the_umask(tmp_path):
    data = make_dir(tmp_path / "data")
    old = os.umask(0)
    try:
        storage.preflight(S(data))
        store = Store(data)
        with store.run_lock():
            pass
        store.write("state.json", {})
        store.update("notified.json", {}, lambda d: {"x": 1})
        os.close(store.open_log("job-1.log", os.O_WRONLY | os.O_APPEND, create=True))
        store.cancel_helper("controllerd-selfupdate-1")
        store.session_secret()
    finally:
        os.umask(old)
    modes = {str(p.relative_to(data)): stat.S_IMODE(os.lstat(p).st_mode) for p in data.rglob("*")}
    assert modes == {"logs": 0o700, "run.lock": 0o600, "state.json": 0o600, "notified.json": 0o600,
                     "notified.json.lock": 0o600, "logs/job-1.log": 0o600, "cancelled-helpers": 0o700,
                     "cancelled-helpers/controllerd-selfupdate-1": 0o600, "session.key": 0o600,
                     "session.key.lock": 0o600}


def test_a_lock_file_keeps_its_inode_and_mode(tmp_path):
    data = make_dir(tmp_path / "data")
    write(data / "run.lock", "", 0o644)
    before = os.stat(data / "run.lock")
    store = Store(data)
    for _ in range(3):
        with store.run_lock():
            pass
    after = os.stat(data / "run.lock")
    assert (after.st_ino, stat.S_IMODE(after.st_mode)) == (before.st_ino, 0o644)


def test_entries_swapped_after_the_check_are_refused_when_opened(tmp_path):
    data = make_dir(tmp_path / "data")
    storage.preflight(S(data))
    store = Store(data)
    secret = write(tmp_path / "secret.json", '{"a": 1}')
    os.symlink(secret, data / "snapshot.json")
    with pytest.raises(storage.StorageError, match="symbolic link"):
        store.snapshot()
    with pytest.raises(storage.StorageError, match="symbolic link"):
        store.save_snapshot({})  # never drops the link quietly either
    assert (data / "snapshot.json").is_symlink() and secret.read_text() == '{"a": 1}'
    os.symlink(tmp_path / "made-by-lock", data / "run.lock")
    with pytest.raises(storage.StorageError, match="symbolic link"):
        with store.run_lock():
            pass
    assert not (tmp_path / "made-by-lock").exists()  # O_NOFOLLOW: nothing created through the link
    (data / "logs").rmdir()
    os.symlink(make_dir(tmp_path / "other-logs"), data / "logs")
    with pytest.raises(storage.StorageError, match="symbolic link"):
        store.open_log("job-1.log", os.O_WRONLY | os.O_APPEND, create=True)
    assert os.listdir(tmp_path / "other-logs") == []


def test_cancelled_helpers_rules(tmp_path):
    data = make_dir(tmp_path / "data")
    store = Store(data)
    assert store.helper_cancelled("h1") is False  # no directory at all: legacy, fine
    os.symlink(make_dir(tmp_path / "markers"), data / "cancelled-helpers")
    write(tmp_path / "markers" / "h1", "")
    with pytest.raises(storage.StorageError):
        store.helper_cancelled("h1")
    with pytest.raises(storage.StorageError):
        store.cancel_helper("h2")
    assert os.listdir(tmp_path / "markers") == ["h1"]  # nothing removed or made through the link
    os.unlink(data / "cancelled-helpers")
    make_dir(data / "cancelled-helpers", 0o755)  # legacy 0755: kept as it is
    store.cancel_helper("h3")
    assert stat.S_IMODE(os.stat(data / "cancelled-helpers").st_mode) == 0o755
    assert store.helper_cancelled("h3") is True and store.helper_cancelled("h3") is False


def test_store_never_creates_parents(tmp_path):
    with pytest.raises(storage.StorageError, match="doesn't exist"):
        Store(tmp_path / "missing" / "data")
    assert not (tmp_path / "missing").exists()


# -- the mount ------------------------------------------------------------------------------------

OWNER_MOUNTS = mountinfo(("/", "overlay"), ("/opt", "ext4"), ("/etc/hostname", "ext4"), ("/root/.ssh", "ext4"),
                         ("/run/docker.sock", "tmpfs"))


def test_bind_and_volume_mounts_are_persistent():
    owner = storage.parse_mounts(OWNER_MOUNTS)
    assert storage.mount_problem("/opt/controllerd/data", owner, [identity.Mount("bind", "/opt", "/opt")]) == ""
    vol = storage.parse_mounts(mountinfo(("/", "overlay"), ("/data", "ext4")))
    assert storage.mount_problem("/data", vol, [identity.Mount("volume", "/var/lib/docker/volumes/v/_data", "/data")]) == ""
    assert storage.mount_problem("/data/sub", vol, [identity.Mount("volume", "v", "/data")]) == ""


def test_tmpfs_and_the_root_filesystem_are_refused():
    tmp = storage.parse_mounts(mountinfo(("/", "overlay"), ("/data", "tmpfs")))
    assert "tmpfs" in storage.mount_problem("/data", tmp, [identity.Mount("tmpfs", "", "/data")])
    assert "tmpfs" in storage.mount_problem("/data", tmp, [])  # `--tmpfs` isn't in .Mounts at all
    root = storage.parse_mounts(mountinfo(("/", "overlay"), ("/opt", "ext4")))
    problem = storage.mount_problem("/srv/data", root, [identity.Mount("bind", "/opt", "/opt")])
    assert "container's own filesystem" in problem


def test_a_tmpfs_inside_a_bind_is_refused():
    mounts = storage.parse_mounts(mountinfo(("/", "overlay"), ("/opt", "ext4"), ("/opt/controllerd", "tmpfs")))
    docker = [identity.Mount("bind", "/opt", "/opt"), identity.Mount("tmpfs", "", "/opt/controllerd")]
    assert "tmpfs" in storage.mount_problem("/opt/controllerd/data", mounts, docker)
    # A tmpfs mounted over the bind at the same point: the later line wins.
    stacked = storage.parse_mounts(mountinfo(("/", "overlay"), ("/opt", "ext4"), ("/opt", "tmpfs")))
    assert "tmpfs" in storage.mount_problem("/opt/data", stacked, [identity.Mount("bind", "/opt", "/opt")])


def test_mount_points_match_whole_path_components():
    assert storage.under("/opt/x", "/opt") and storage.under("/opt", "/opt") and storage.under("/x", "/")
    assert not storage.under("/opt2/x", "/opt") and not storage.under("/op", "/opt")
    mounts = storage.parse_mounts(mountinfo(("/", "overlay"), ("/opt", "ext4")))
    problem = storage.mount_problem("/opt2/data", mounts, [identity.Mount("bind", "/opt", "/opt")])
    assert "container's own filesystem" in problem


def test_a_mount_docker_does_not_report_is_refused():
    mounts = storage.parse_mounts(mountinfo(("/", "overlay"), ("/srv", "ext4")))
    assert "not a bind or volume" in storage.mount_problem("/srv/data", mounts, [identity.Mount("bind", "/opt", "/opt")])


def test_escaped_mount_points():
    mounts = storage.parse_mounts(mountinfo(("/", "overlay"), ("/srv/my data", "ext4"), ("/srv/a\\b", "ext4")))
    assert [m.point for m in mounts] == ["/", "/srv/my data", "/srv/a\\b"]
    assert storage.mount_problem("/srv/my data/x", mounts, [identity.Mount("bind", "/h", "/srv/my data")]) == ""
    assert storage.mount_problem("/srv/a\\b", mounts, [identity.Mount("bind", "/h", "/srv/a\\b")]) == ""


def test_destination_matched_by_its_real_path():
    mounts = storage.parse_mounts(mountinfo(("/", "overlay"), ("/run/data", "ext4")))
    real = {"/var/run/data": "/run/data"}.get
    assert storage.mount_problem("/run/data", mounts, [identity.Mount("bind", "/h", "/var/run/data")],
                                 realpath=lambda p: real(p, p)) == ""


def _in_container(tmp_path, link=False):
    root = Path(os.path.realpath(tmp_path))
    data = make_dir(root / "opt" / "controllerd" / "data")
    configured = data
    if link:
        configured = root / "data-link"
        os.symlink(data, configured)
    text = mountinfo(("/", "overlay"), (str(root / "opt"), "ext4"))
    return root, data, configured, text


def test_in_container_check_on_a_bind_passes(tmp_path):
    root, data, configured, text = _in_container(tmp_path, link=True)
    got = storage.check(S(configured, True), local=inside({str(root / "opt")}),
                        resolve=verified(("bind", "/opt", str(root / "opt"))), mountinfo=lambda: text)
    assert got.path == data


def test_in_container_unverified_identity_is_unverified(tmp_path):
    _root, _data, configured, text = _in_container(tmp_path)
    with pytest.raises(storage.Unverified) as exc:
        storage.check(S(configured, True), local=inside(), resolve=unverified(), mountinfo=lambda: text)
    assert str(exc.value).startswith("could not verify the data directory's mount: docker inspect failed")
    assert str(exc.value).endswith("try again when Docker answers")


def test_in_container_wrong_mount_is_a_storage_error(tmp_path):
    _root, _data, configured, text = _in_container(tmp_path)
    with pytest.raises(storage.StorageError) as exc:
        storage.check(S(configured, True), local=inside(), resolve=verified(), mountinfo=lambda: text)
    assert not isinstance(exc.value, storage.Unverified) and "not a bind or volume" in str(exc.value)


def test_unreadable_mountinfo_refuses(tmp_path):
    _root, _data, configured, _text = _in_container(tmp_path)
    with pytest.raises(storage.StorageError, match="mountinfo"):
        storage.check(S(configured, True), local=inside(), resolve=verified(), mountinfo=lambda: None)


def test_self_update_helper_passes_by_runtime_id_and_mounts(tmp_path):
    """The helper is a plain `docker run` of the console's image: no
    Compose container labels (the image's project/service labels only),
    CONTROLLERD_IN_CONTAINER=0 but /.dockerenv, HELPER_VOLUMES binds. Its
    identity is verified (role helper) through identity.resolve with that
    inspect shape, and its data directory under the /opt bind passes."""
    from controllerd.ops import HELPER_VOLUMES

    root = Path(os.path.realpath(tmp_path))
    data = make_dir(root / "opt" / "controllerd" / "data")
    opt, sock, ssh = str(root / "opt"), str(root / "run" / "docker.sock"), str(root / "root" / ".ssh")
    item = {
        "Id": RUNTIME_ID, "Name": "/controllerd-selfupdate-20260101-000000-abcdef",
        "State": {"Status": "running", "Running": True, "Paused": False, "Restarting": False},
        "Config": {"Hostname": "helperhost", "Image": "sha256:console",
                   "Labels": {"com.docker.compose.project": "zachs_stack", "com.docker.compose.service": "controllerd"}},
        "Image": "sha256:console",
        "Mounts": [{"Type": "bind", "Source": src, "Destination": dst} for src, dst in
                   (("/var/run/docker.sock", sock), ("/opt", opt), ("/root/.ssh", ssh))],
    }
    assert [v.split(":")[1] for v in HELPER_VOLUMES] == ["/var/run/docker.sock", "/opt", "/root/.ssh"]
    calls = []

    def query(args, timeout):
        import json

        calls.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps([item]), "")

    # /.dockerenv makes it "in a container" although CONTROLLERD_IN_CONTAINER=0.
    local = identity.Local(frozenset({RUNTIME_ID}), "helperhost", frozenset({"/", opt, sock, ssh}), in_container=True)
    seen = {}

    def resolve(settings, local, cancel=None):
        seen["result"] = identity.resolve(settings, query=query, local=local)
        return seen["result"]

    text = mountinfo(("/", "overlay"), (opt, "ext4"), (sock, "tmpfs"), (ssh, "ext4"))
    got = storage.check(S(data, in_container=False), local=local, resolve=resolve, mountinfo=lambda: text)
    assert got.path == data
    assert seen["result"].identity.role == identity.HELPER
    assert calls == [["inspect", "--type", "container", "--", RUNTIME_ID]]


# -- the session key -------------------------------------------------------------------------------

def test_existing_key_is_kept_byte_for_byte(tmp_path):
    data = make_dir(tmp_path / "data")
    key = write(data / "session.key", "  " + KEY64 + "\n\n", 0o644)
    before = listing(data)
    assert Store(data).session_secret() == KEY64
    after = listing(data)
    assert key.read_bytes() == ("  " + KEY64 + "\n\n").encode() and after["session.key"] == before["session.key"]


@pytest.mark.parametrize("content", [b"", b"\n", b"   \n", ("x" * 31 + "\n").encode(), b"\xff" * 40])
def test_damaged_key_is_refused_with_the_repair_and_kept(tmp_path, content):
    data = make_dir(tmp_path / "data")
    (data / "session.key").write_bytes(content)
    os.chmod(data / "session.key", 0o600)
    with pytest.raises(storage.StorageError) as exc:
        Store(data).session_secret()
    assert "delete it to generate a new one; this signs everyone out" in str(exc.value)
    assert (data / "session.key").read_bytes() == content


def test_symlinked_or_unreadable_key_is_refused(tmp_path, monkeypatch):
    data = make_dir(tmp_path / "data")
    target = write(tmp_path / "key", KEY64)
    os.symlink(target, data / "session.key")
    with pytest.raises(storage.StorageError) as exc:
        Store(data).session_secret()
    assert "symbolic link" in str(exc.value) and "this signs everyone out" in str(exc.value)
    os.unlink(data / "session.key")
    write(data / "session.key", KEY64)
    real_open = os.open

    def denied(path, flags, *a, **kw):
        if str(path).endswith("session.key") and not flags & os.O_CREAT:
            raise PermissionError(errno.EACCES, "denied")
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", denied)
    with pytest.raises(storage.StorageError) as exc:
        Store(data).session_secret()
    assert "EACCES" in str(exc.value) and "this signs everyone out" in str(exc.value)


def test_absent_key_is_generated_once(tmp_path):
    data = make_dir(tmp_path / "data")
    store = Store(data)
    key = store.session_secret()
    assert len(key) == 64 and (data / "session.key").read_text() == key + "\n"
    ino = os.stat(data / "session.key").st_ino
    assert store.session_secret() == key and os.stat(data / "session.key").st_ino == ino
    assert not [n for n in os.listdir(data) if n.startswith(".session.key.")]  # no temp file left


def test_a_creator_that_lost_the_race_reads_the_winners_key(tmp_path):
    data = make_dir(tmp_path / "data")
    real_link = os.link

    def late(src, dst, **kw):  # another process links its key first
        write(data / "session.key", KEY64 + "\n")
        return real_link(src, dst, **kw)

    os_link = storage.os.link
    storage.os.link = late
    try:
        assert storage.create_session_key(data) == KEY64
    finally:
        storage.os.link = os_link
    assert (data / "session.key").read_text() == KEY64 + "\n"


def test_concurrent_creators_end_with_one_key(tmp_path):
    data = make_dir(tmp_path / "data")
    barrier = threading.Barrier(4)
    got = []

    def create():
        barrier.wait()
        got.append(storage.create_session_key(data))  # without the lock: the link decides

    threads = [threading.Thread(target=create) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(set(got)) == 1 and (data / "session.key").read_text() == got[0] + "\n"


def test_concurrent_processes_read_one_key(tmp_path):
    data = make_dir(tmp_path / "data")
    src = str(Path(__file__).resolve().parents[1] / "src")
    code = "import sys; from controllerd.store import Store; print(Store(sys.argv[1]).session_secret())"
    env = {**os.environ, "PYTHONPATH": src, "PYTHONDONTWRITEBYTECODE": "1"}
    procs = [subprocess.Popen([sys.executable, "-c", code, str(data)], stdout=subprocess.PIPE, text=True, env=env)
             for _ in range(4)]
    keys = {p.communicate(timeout=30)[0].strip() for p in procs}
    assert len(keys) == 1 and (data / "session.key").read_text() == keys.pop() + "\n"


# -- the CLI ----------------------------------------------------------------------------------------

@pytest.fixture
def cli_data(tmp_path, monkeypatch):
    data = make_dir(tmp_path / "cli-data", 0o755)  # looser: a write would show as a chmod
    write(data / "state.json", "{}")
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(data))
    return data


@pytest.fixture
def restore_signals():
    import signal

    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    yield
    for s, h in saved.items():
        signal.signal(s, h)


@pytest.mark.parametrize("argv", [["status", "--no-fetch"], ["check"], ["build", "stack"],
                                  ["set-password", "--username", "x"], ["pull", "db", "--changelog"]])
def test_cli_in_a_container_refuses_75_when_unverified_and_writes_nothing(cli_data, monkeypatch, capsys, argv,
                                                                           restore_signals):
    monkeypatch.setattr(storage, "read_local", lambda in_container=False: inside())
    monkeypatch.setattr(storage, "_resolve", unverified("docker inspect timed out"))
    monkeypatch.setattr("getpass.getpass", lambda *a: pytest.fail("prompted before the check"))
    before = listing(cli_data)
    assert cli.main(argv) == 75
    err = capsys.readouterr().err
    assert ("could not verify the data directory's mount: docker inspect timed out; try again when Docker answers"
            in err)
    assert listing(cli_data) == before


def test_cli_in_a_container_refuses_2_on_the_wrong_mount_and_writes_nothing(cli_data, monkeypatch, capsys,
                                                                            restore_signals):
    monkeypatch.setattr(storage, "read_local", lambda in_container=False: inside())
    monkeypatch.setattr(storage, "_resolve", verified(("bind", "/opt", "/opt")))
    monkeypatch.setattr(storage, "_read_mountinfo", lambda: mountinfo(("/", "overlay"), ("/opt", "ext4")))
    before = listing(cli_data)
    assert cli.main(["status", "--no-fetch"]) == 2
    assert "container's own filesystem" in capsys.readouterr().err
    assert listing(cli_data) == before


def test_cli_outside_a_container_checks_the_filesystem_only(cli_data, monkeypatch, capsys, restore_signals):
    monkeypatch.setattr(storage, "_resolve", lambda *a, **kw: pytest.fail("Docker asked outside a container"))
    os.symlink(cli_data / "state.json", cli_data / "snapshot.json")
    before = listing(cli_data)
    assert cli.main(["pull", "db", "--changelog"]) == 2
    assert "snapshot.json in the data directory is a symbolic link" in capsys.readouterr().err
    assert listing(cli_data) == before
    os.unlink(cli_data / "snapshot.json")
    assert cli.main(["pull", "db", "--changelog"]) == 1  # past the checks: no snapshot to show
    assert stat.S_IMODE(os.stat(cli_data).st_mode) == 0o700 and (cli_data / "logs").is_dir()


def test_cli_refuses_a_missing_data_directory(tmp_path, monkeypatch, capsys, restore_signals):
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(tmp_path / "nope" / "data"))
    assert cli.main(["status", "--no-fetch"]) == 2
    assert "install -d -m 700" in capsys.readouterr().err and not (tmp_path / "nope").exists()


@pytest.mark.parametrize("argv", [["--help"], ["--version"], ["status", "--help"]])
def test_help_and_version_need_no_checks(tmp_path, monkeypatch, argv, capsys):
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(tmp_path / "nope"))
    monkeypatch.setattr(storage, "preflight", lambda *a, **kw: pytest.fail("checked"))
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 0 and not (tmp_path / "nope").exists()
