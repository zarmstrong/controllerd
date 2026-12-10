"""A unix-socket forwarder (stdlib only): connections to `path` are relayed
to the unix socket at `target`.

storage_readiness uses it to make the Docker daemon reachable for a console
container part-way through a run: the console's DOCKER_HOST names a socket
path in a bind-mounted scratch directory where nothing listens at first
(a cold outage), and starting the forwarder there is Docker coming back.
stop() closes the listening socket and every relayed connection, removes
the socket file and waits (bounded) for its threads; all of them are
daemon threads, so even a missed stop() can't keep the harness alive.
"""

from __future__ import annotations

import os
import socket
import threading
from typing import List, Optional

ACCEPT_POLL = 0.2  # seconds between checks of the stop flag while accepting
JOIN_WAIT = 5.0


class UnixForwarder:
    def __init__(self, path: str, target: str, connect_timeout: float = 5.0) -> None:
        self.path, self.target, self.connect_timeout = path, target, connect_timeout
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._conns: List[socket.socket] = []
        self._threads: List[threading.Thread] = []
        self._listener: Optional[socket.socket] = None
        self.accepted = 0

    def start(self) -> "UnixForwarder":
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(self.path)
            os.chmod(self.path, 0o600)
            listener.listen(16)
            listener.settimeout(ACCEPT_POLL)
        except BaseException:
            listener.close()
            raise
        self._listener = listener
        self._spawn(self._accept, "sockfwd-accept")
        return self

    def _spawn(self, fn, name: str, *args) -> None:
        thread = threading.Thread(target=fn, args=args, name=name, daemon=True)
        # Started before it is published (under the lock, so stop() can't
        # snapshot the list in between): stop() never sees an unstarted one.
        with self._lock:
            thread.start()
            self._threads.append(thread)

    def _track(self, sock: socket.socket) -> bool:
        with self._lock:
            if self._stop.is_set():
                return False
            self._conns.append(sock)
            return True

    def _accept(self) -> None:
        listener = self._listener
        while not self._stop.is_set():
            try:
                conn, _addr = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return  # closed by stop()
            conn.settimeout(None)
            if not self._track(conn):
                conn.close()
                return
            self.accepted += 1
            self._spawn(self._relay, "sockfwd-conn", conn)

    def _relay(self, conn: socket.socket) -> None:
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            upstream.settimeout(self.connect_timeout)
            upstream.connect(self.target)
            upstream.settimeout(None)
        except OSError:
            upstream.close()
            _close(conn)
            return
        if not self._track(upstream):
            upstream.close()
            _close(conn)
            return
        self._spawn(_pump, "sockfwd-up", upstream, conn)
        _pump(conn, upstream)

    def stop(self, timeout: float = JOIN_WAIT) -> None:
        self._stop.set()
        if self._listener is not None:
            self._listener.close()
        with self._lock:
            conns, threads = list(self._conns), list(self._threads)
        for sock in conns:
            _close(sock)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        for thread in threads:
            if thread.ident is None:
                continue  # never started: nothing to wait for (join() would raise)
            thread.join(timeout)

    def alive(self) -> int:
        """Threads still running (0 after a clean stop)."""
        with self._lock:
            return sum(1 for t in self._threads if t.is_alive())


def _pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _close(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


__all__ = ["UnixForwarder"]
