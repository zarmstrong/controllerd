"""Verified self identity (identity.py, issue #12 stage 2b): the console's
own container from /proc/self/mountinfo, verified with `docker inspect`
through the Compose policy; the self-update helper's role; none outside a
container."""

import dataclasses
import json
import os

import pytest

import fake_containers as fc
from controllerd import identity
from controllerd.dockerctl import Docker

OTHER = "0f" * 32

# Docker with its data-root on a partition of its own, on a cgroup v1 host:
# the cgroup mounts' roots name the container too (another ID here, so a
# cgroup-based reading would be caught out), and a mount point holds an
# escaped space.
MOUNTINFO_V1 = f"""\
623 547 0:58 / / rw,relatime master:248 - overlay overlay rw,lowerdir=/data/docker/overlay2/l/AB:/data/docker/overlay2/l/CD,upperdir=/data/docker/overlay2/77/diff,workdir=/data/docker/overlay2/77/work
628 623 0:62 / /sys rw,nosuid,nodev,noexec,relatime - sysfs sysfs ro
629 628 0:63 / /sys/fs/cgroup rw,nosuid,nodev,noexec,relatime - tmpfs tmpfs rw,mode=755
630 629 0:29 /docker/{OTHER} /sys/fs/cgroup/memory ro,nosuid,nodev,noexec,relatime master:15 - cgroup cgroup rw,memory
631 629 0:30 /docker/{OTHER} /sys/fs/cgroup/cpu,cpuacct ro,nosuid,nodev,noexec,relatime master:16 - cgroup cgroup rw,cpu,cpuacct
640 623 8:17 /docker/containers/{fc.CONSOLE_ID}/resolv.conf /etc/resolv.conf rw,relatime - ext4 /dev/sdb1 rw
641 623 8:17 /docker/containers/{fc.CONSOLE_ID}/hostname /etc/hostname rw,relatime - ext4 /dev/sdb1 rw
642 623 8:17 /docker/containers/{fc.CONSOLE_ID}/hosts /etc/hosts rw,relatime - ext4 /dev/sdb1 rw
643 623 8:2 /srv/media\\040files /media\\040files rw,relatime - ext4 /dev/sda2 rw
"""

# The host CLI: no container bind mounts at all.
MOUNTINFO_HOST = """\
22 1 259:2 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw,errors=remount-ro
23 22 0:21 / /proc rw,nosuid,nodev,noexec,relatime shared:12 - proc proc rw
24 22 0:5 / /dev rw,nosuid,relatime shared:2 - devtmpfs udev rw,size=8128212k,nr_inodes=2032053,mode=755,inode64
"""


def test_runtime_id_from_docker_v20_cgroup_v2_mountinfo():
    assert identity.runtime_ids(fc.MOUNTINFO) == {fc.CONSOLE_ID}
    points = identity.mount_points(fc.MOUNTINFO)
    assert {"/etc/hostname", "/etc/hosts", "/opt", "/run/docker.sock", "/root/.ssh"} <= points


def test_runtime_id_ignores_cgroup_roots_and_unescapes_mount_points():
    assert identity.runtime_ids(MOUNTINFO_V1) == {fc.CONSOLE_ID}
    assert "/media files" in identity.mount_points(MOUNTINFO_V1)


def test_no_runtime_id_on_the_host_and_two_ids_are_ambiguous():
    assert identity.runtime_ids(MOUNTINFO_HOST) == frozenset()
    twice = fc.MOUNTINFO.replace(f"{fc.CONSOLE_ID}/hosts", f"{OTHER}/hosts")
    assert identity.runtime_ids(twice) == {fc.CONSOLE_ID, OTHER}
    local = fc.local(runtime_ids=identity.runtime_ids(twice))
    assert local.inspect_ref() == ""
    result = identity.verify([fc.console()], local)
    assert result.state == identity.UNVERIFIED and "more than one" in result.reason


def test_local_addresses_from_proc():
    trie = """Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 172.18.0.0/16 2 0 2
        +-- 172.18.0.0/30 2 0 2
           |-- 172.18.0.0
              /32 link BROADCAST
              /16 link UNICAST
           |-- 172.18.0.2
              /32 host LOCAL
        |-- 172.18.255.255
           /32 link BROADCAST
Local:
  +-- 127.0.0.0/8 2 0 2
     |-- 127.0.0.1
        /32 host LOCAL
"""
    assert identity.parse_fib_trie(trie) == {"172.18.0.2", "127.0.0.1"}
    inet6 = ("00000000000000000000000000000001 01 80 10 80       lo\n"
             "fe800000000000000042acfffe120002 1c 40 20 80     eth0\n")
    assert identity.parse_if_inet6(inet6) == {"::1", "fe80::42:acff:fe12:2"}


def test_verified_identity_keeps_the_fields_separate():
    result = identity.verify([fc.proxy(), fc.console()], fc.local())
    assert result.state == identity.VERIFIED, result.reason
    me = result.identity
    assert (me.id, me.name, me.hostname, me.project, me.service, me.image_tag, me.image_id, me.role) == (
        fc.CONSOLE_ID, "controllerd", fc.CONSOLE_HOST, "zachs_stack", "controllerd", "controllerd:local",
        "sha256:" + "a1" * 32, identity.CONSOLE)
    assert me.endpoint(fc.DEFAULT_NET).ipv4 == "172.18.0.2"
    assert me.endpoint(fc.DEFAULT_NET).network_id == fc.NET_IDS[fc.DEFAULT_NET]
    assert me.endpoint("edge") is None
    # /var/run/docker.sock is mounted at /run/docker.sock (the image's /var/run link).
    assert {m.destination for m in me.mounts} == {"/var/run/docker.sock", "/opt", "/root/.ssh"}


@pytest.mark.parametrize("change, words", [
    ({"running": False}, "not running"),
    ({"status": "paused"}, "not running"),
    ({"status": "restarting"}, "not running"),
    ({"hostname": "elsewhere"}, "hostname"),
    ({"hostname": ""}, "hostname"),
    ({"mounts": fc.CONSOLE_MOUNTS + (("bind", "/srv", "/srv"),)}, "not mounted here"),
])
def test_unverified_when_the_daemon_disagrees(change, words):
    result = identity.verify([fc.console(**change)], fc.local())
    assert result.state == identity.UNVERIFIED and words in result.reason
    assert result.identity is None


def test_unverified_when_the_runtime_id_is_not_found():
    other = fc.container(OTHER, "controllerd", project="zachs_stack", service="controllerd",
                         hostname=fc.CONSOLE_HOST, mounts=fc.CONSOLE_MOUNTS)
    result = identity.verify([other], fc.local())
    assert result.state == identity.UNVERIFIED and "not found" in result.reason
    assert identity.verify([fc.console()], fc.local(mount_points=None)).state == identity.UNVERIFIED


@pytest.mark.parametrize("labels", [{}, {fc.PROJECT: "zachs_stack", fc.SERVICE: "controllerd"}])
def test_the_self_update_helper_is_verified_by_runtime_id_and_mounts(labels):
    """Round-14 minor finding 2: the helper is a plain `docker run` (no
    Compose container labels; maybe the image's project/service labels) with
    CONTROLLERD_IN_CONTAINER=0."""
    helper_id = "4e" * 32
    item = fc.container(helper_id, "controllerd-self-update-20261209-ab12", config_hash=False,
                        mounts=fc.CONSOLE_MOUNTS, extra_labels=labels)
    assert fc.CONFIG_HASH not in item["Config"]["Labels"]
    local = fc.local(runtime_ids=frozenset({helper_id}), hostname=helper_id[:12], in_container=False)
    result = identity.verify([item], local)
    assert result.state == identity.VERIFIED, result.reason
    assert result.identity.role == identity.HELPER
    assert result.identity.id == helper_id and result.identity.project == labels.get(fc.PROJECT, "")
    # Its mounts still have to be its own.
    bad = dict(item, Mounts=item["Mounts"] + [{"Type": "bind", "Source": "/x", "Destination": "/x"}])
    assert identity.verify([bad], local).state == identity.UNVERIFIED


def test_a_compose_run_one_off_has_its_own_role():
    item = fc.console(oneoff=True)
    assert identity.verify([item], fc.local()).identity.role == identity.ONEOFF


def test_outside_a_container_is_none_and_asks_nothing(settings):
    def query(*a, **kw):
        raise AssertionError("no docker call outside a container")

    local = identity.Local(runtime_ids=identity.runtime_ids(MOUNTINFO_HOST), hostname="host",
                           mount_points=identity.mount_points(MOUNTINFO_HOST), in_container=False)
    result = identity.resolve(settings, query=query, local=local)
    assert result.state == identity.NONE and result.identity is None and not result.verified


def test_found_by_hostname_needs_its_addresses_to_be_ours():
    local = fc.local(runtime_ids=frozenset(), in_container=True)
    assert local.inspect_ref() == fc.CONSOLE_HOST
    result = identity.verify([fc.console()], local, "")  # "": this host's Docker socket
    assert result.state == identity.VERIFIED and result.identity.id == fc.CONSOLE_ID
    elsewhere = fc.local(runtime_ids=frozenset(), in_container=True, addresses=frozenset({"172.18.0.9"}))
    assert identity.verify([fc.console()], elsewhere, "").state == identity.UNVERIFIED
    assert identity.verify([fc.console(networks={})], local, "").state == identity.UNVERIFIED


def test_resolve_with_a_fake_daemon():
    query = fc.FakeQuery([fc.console(), fc.proxy()])
    result = identity.resolve(None, query=query, local=fc.local())
    assert result.verified and result.identity.role == identity.CONSOLE
    assert query.calls == [["inspect", "--type", "container", "--", fc.CONSOLE_ID]]
    gone = fc.FakeQuery([fc.proxy()])
    assert identity.resolve(None, query=gone, local=fc.local()).state == identity.UNVERIFIED
    broken = fc.FakeQuery([fc.console()])
    broken.fail["inspect"] = (1, "Cannot connect to the Docker daemon at unix:///var/run/docker.sock.")
    result = identity.resolve(None, query=broken, local=fc.local())
    assert result.state == identity.UNVERIFIED and "exit 1" in result.reason


def test_resolve_goes_through_the_compose_policy(pristine_settings, tmp_path, monkeypatch):
    """The real Docker.from_settings: `docker inspect` in the policy's
    environment and the compose directory (a fake docker CLI on PATH)."""
    import fake_docker

    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    s = dataclasses.replace(pristine_settings, compose_dir=compose_dir, in_container=True)
    data = tmp_path / "fake"
    data.mkdir()
    (data / "inspect.json").write_text(json.dumps([fc.console()]))
    fake_docker.install(str(tmp_path / "bin"))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_DIR", str(data))
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "calls.log"))
    result = identity.resolve(s, local=fc.local())
    assert result.verified, result.reason
    calls = [json.loads(line) for line in (tmp_path / "calls.log").read_text().splitlines()]
    assert calls == [{"argv": ["inspect", "--type", "container", "--", fc.CONSOLE_ID],
                      "cwd": os.path.realpath(compose_dir)}]


def test_docker_query_runs_read_only_commands_only(settings):
    docker = Docker.from_settings(settings)
    for args in (["run", "x"], ["compose", "up"], ["rm", "-f", "x"], []):
        with pytest.raises(ValueError):
            docker.query(args, timeout=1)


def test_read_local_in_this_process():
    local = identity.read_local(in_container=False)
    assert local.hostname and isinstance(local.mount_points, frozenset)
