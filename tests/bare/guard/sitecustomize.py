"""Network guard for the bare suite's subprocesses (stdlib only).

tests/bare puts this directory first on PYTHONPATH, so every controllerd
process it starts imports it at startup. With NETWORK_GUARD_ROOT set, any
connection or name lookup beyond loopback (and unix sockets under that root)
is logged to NETWORK_GUARD_LOG and refused with PermissionError. Always (unless
BARE_IN_CONTAINER=1): controllerd's identity.read_local sees the host as
outside a container (below). Other pytest tests that start a controllerd
child put this directory first on its PYTHONPATH too (conftest.CHILD_PYTHONPATH).
"""

import ipaddress
import os
import socket

_ROOT = os.environ.get("NETWORK_GUARD_ROOT", "")
_LOG = os.environ.get("NETWORK_GUARD_LOG", "")


def _loopback(host) -> bool:
    host = (host.decode() if isinstance(host, bytes) else str(host)).split("%", 1)[0]
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _refuse(what) -> None:
    if _LOG:
        with open(_LOG, "a") as fh:
            fh.write(f"{what!r}\n")
    raise PermissionError(f"network guard: refused {what!r}")


def _check(sock, address) -> None:
    if sock.family == getattr(socket, "AF_UNIX", None):
        path = os.path.realpath(os.fsdecode(address)) if isinstance(address, (str, bytes)) and address[:1] not in ("\0", b"\0") else ""
        if path and path.startswith(os.path.realpath(_ROOT).rstrip("/") + "/"):
            return
        _refuse(address)
    if not (isinstance(address, tuple) and address and _loopback(address[0])):
        _refuse(address)


if _ROOT:
    _connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex
    _create_connection, _getaddrinfo = socket.create_connection, socket.getaddrinfo

    def connect(self, address):
        _check(self, address)
        return _connect(self, address)

    def connect_ex(self, address):
        _check(self, address)
        return _connect_ex(self, address)

    def create_connection(address, *a, **kw):
        if not _loopback(address[0]):
            _refuse(address)
        return _create_connection(address, *a, **kw)

    def getaddrinfo(host, *a, **kw):
        if host is not None and not _loopback(host):
            _refuse(host)
        return _getaddrinfo(host, *a, **kw)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.create_connection = create_connection
    socket.getaddrinfo = getaddrinfo


# -- the host's container signals ------------------------------------------------
# Every controllerd child started with this directory on PYTHONPATH sees the
# host as outside a container: when the suite itself runs in a Docker
# container, the real /.dockerenv and /proc/self/mountinfo would otherwise
# make storage preflight verify the child through the fake docker (exit 75).
# identity.read_local is wrapped as controllerd.identity is loaded (so
# storage.read_local, bound at import, gets the wrapper too): no runtime
# IDs, and in a container only when the CLI is told so (its in_container
# argument, CONTROLLERD_IN_CONTAINER). BARE_IN_CONTAINER=1 keeps the real
# view for a test that wants the host's own signals.

import sys as _sys


def _outside(module) -> None:
    import dataclasses

    real = module.read_local

    def read_local(in_container=False):
        local = real(in_container)
        return dataclasses.replace(local, runtime_ids=frozenset(), in_container=bool(in_container))

    read_local.__wrapped__ = real
    module.read_local = read_local


class _IdentityLoader:
    def __init__(self, inner) -> None:
        self._inner = inner

    def create_module(self, spec):
        return self._inner.create_module(spec)

    def exec_module(self, module) -> None:
        self._inner.exec_module(module)
        _outside(module)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _IdentityHook:
    """A meta path finder for controllerd.identity only (nothing is imported early)."""

    def find_spec(self, name, path=None, target=None):
        if name != "controllerd.identity":
            return None
        for finder in _sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(name, path, target)
            if spec is not None:
                if spec.loader is not None:
                    spec.loader = _IdentityLoader(spec.loader)
                return spec
        return None


if os.environ.get("BARE_IN_CONTAINER") != "1":
    _sys.meta_path.insert(0, _IdentityHook())
