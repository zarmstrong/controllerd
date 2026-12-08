"""Network guard for the bare suite's subprocesses (stdlib only).

tests/bare puts this directory first on PYTHONPATH, so every controllerd
process it starts imports it at startup. With NETWORK_GUARD_ROOT set, any
connection or name lookup beyond loopback (and unix sockets under that root)
is logged to NETWORK_GUARD_LOG and refused with PermissionError.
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
