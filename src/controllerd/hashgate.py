"""Bounded password hashing for the console's sign-in (serve only).

A sign-in's password check (users.json read and scrypt, 64 MiB each) runs on
a dedicated hash thread, at most WORKERS at a time, never on the event loop
or asyncio's default thread pool. A sign-in that finds every worker busy
waits in FIFO order, at most WAITERS of them; a waiter holds no thread (it
awaits an asyncio future, woken from the finishing worker), and gives up
after WAIT_TIMEOUT seconds without a worker. One client key may have one
sign-in pending (waiting or hashing) at a time. Every refusal (queue full,
wait timed out, a second pending sign-in, shutting down) happens before
anything is hashed: the caller answers 429 with Retry-After and gives the
reserved attempt back (the `refund` callback runs exactly then).

Shutdown (close) refuses new sign-ins and answers every waiter at once. A
hash already running can't be interrupted: it finishes on its daemon
thread, and nothing waits for it (the process may exit first). Its answer
goes to the request's event loop if that is still running.

The bare CLI never imports this module (auth.py has no asyncio or threads
at import).
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Hashable, Optional, Set

WORKERS = 2  # password checks at once
WAITERS = 8  # sign-ins waiting for a worker
WAIT_TIMEOUT = 5.0  # seconds a sign-in waits for a worker
RETRY_AFTER = 5  # seconds, in the 429 of every refusal here

# Refusal reasons.
FULL = "full"
TIMEOUT = "timeout"
PENDING = "pending"
CLOSED = "closed"
NO_THREAD = "no-thread"


class Refused(Exception):
    """Nothing was hashed; reason is one of the constants above."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Waiter:
    __slots__ = ("loop", "future", "granted", "deadline", "refused")

    def __init__(self, loop: asyncio.AbstractEventLoop, deadline: float) -> None:
        self.loop = loop
        self.future: "asyncio.Future[bool]" = loop.create_future()
        self.granted = False
        # time.monotonic() after which no worker is granted to this waiter,
        # even if its own timeout hasn't run yet (a busy event loop).
        self.deadline = deadline
        self.refused: Optional[str] = None


def _settle(future: "asyncio.Future", ok: bool, value: Any) -> None:
    if future.done():  # the request was cancelled meanwhile
        return
    if ok:
        future.set_result(value)
    else:
        future.set_exception(value)


class HashGate:
    """The hash workers and their waiting line, for one console."""

    def __init__(self, workers: int = WORKERS, waiters: int = WAITERS, wait_timeout: float = WAIT_TIMEOUT,
                 thread_name: str = "login-hash") -> None:
        if workers < 1 or waiters < 0 or wait_timeout <= 0:
            raise ValueError("workers must be positive, waiters not negative, wait_timeout positive")
        self.workers = workers
        self.max_waiters = waiters
        self.wait_timeout = wait_timeout
        self.thread_name = thread_name
        self._lock = threading.Lock()
        self._running = 0  # workers handed out (a hash thread runs, or is starting)
        self._queue: Deque[_Waiter] = deque()
        self._pending: Set[Hashable] = set()
        self._closed = False
        self.calls = 0  # sign-ins that reached the gate (tests)
        self.started = 0  # hash threads started (tests)

    # -- state (tests, diagnostics) ---------------------------------------------------
    @property
    def running(self) -> int:
        with self._lock:
            return self._running

    @property
    def waiting(self) -> int:
        with self._lock:
            return len(self._queue)

    @property
    def pending(self) -> int:
        with self._lock:
            return len(self._pending)

    # -- lifecycle ----------------------------------------------------------------------
    def open(self) -> None:
        """Take sign-ins again after close() (the app's startup)."""
        with self._lock:
            self._closed = False

    def close(self) -> None:
        """Refuse from now on and answer every waiter (refused), without
        waiting for anything. Thread-safe; callable from any thread."""
        with self._lock:
            self._closed = True
            waiters = list(self._queue)
            self._queue.clear()
            for w in waiters:
                w.refused = CLOSED
                self._wake(w, False)

    # -- the gate -----------------------------------------------------------------------
    async def run(self, key: Hashable, fn: Callable[..., Any], *args: Any,
                  refund: Optional[Callable[[], None]] = None) -> Any:
        """fn(*args) on a hash worker, for the client `key`. Raises Refused
        when it can't run (refund() was called then, once); refund() is also
        called when the request is cancelled before fn started."""
        loop = asyncio.get_running_loop()
        entered = started = False
        try:
            waiter = self._enter(key, loop)
            entered = True
            if waiter is not None:
                await self._wait(waiter)
            # A worker is ours: hand it the job (its thread clears the
            # pending mark when the job is done).
            result: "asyncio.Future[Any]" = loop.create_future()
            self._start(key, fn, args, loop, result)
            started = True
            return await result
        finally:
            if not started:
                if entered:  # (a PENDING refusal's mark is the other request's)
                    with self._lock:
                        self._pending.discard(key)
                if refund is not None:
                    refund()

    def _enter(self, key: Hashable, loop: asyncio.AbstractEventLoop) -> Optional[_Waiter]:
        """Take a worker (None) or a place in line (the waiter), or refuse."""
        with self._lock:
            self.calls += 1
            if self._closed:
                raise Refused(CLOSED)
            if key in self._pending:
                raise Refused(PENDING)
            waiter = None
            if self._running < self.workers and not self._queue:
                self._running += 1
            elif len(self._queue) >= self.max_waiters:
                raise Refused(FULL)
            else:
                waiter = _Waiter(loop, time.monotonic() + self.wait_timeout)
                self._queue.append(waiter)
            self._pending.add(key)
            return waiter

    async def _wait(self, waiter: _Waiter) -> None:
        """Until the waiter is granted a worker (return), or refused."""
        try:
            await asyncio.wait({waiter.future}, timeout=self.wait_timeout)
        except BaseException:  # cancelled while waiting: hand back what we hold
            with self._lock:
                if waiter.granted:
                    self._release_locked()
                else:
                    self._unqueue_locked(waiter)
            raise
        with self._lock:
            if waiter.granted:  # granted before its deadline (_release_locked checks it)
                return
            self._unqueue_locked(waiter)
            reason = waiter.refused or TIMEOUT
        raise Refused(reason)

    def _start(self, key: Hashable, fn: Callable[..., Any], args: tuple, loop: asyncio.AbstractEventLoop,
               result: "asyncio.Future[Any]") -> None:
        with self._lock:
            # A waiter granted a worker just before close() is no longer in
            # the queue close() empties: it must not start a hash either.
            # This locked check is where a sign-in counts as started: a
            # close() after it finds a check already running, which (like
            # any running check) finishes on its own thread.
            if self._closed:
                self._release_locked()
                raise Refused(CLOSED)
        thread = threading.Thread(target=self._work, args=(key, fn, args, loop, result),
                                  name=self.thread_name, daemon=True)
        try:
            thread.start()
        except BaseException:
            with self._lock:
                self._release_locked()
            raise Refused(NO_THREAD) from None
        with self._lock:
            self.started += 1

    def _work(self, key: Hashable, fn: Callable[..., Any], args: tuple, loop: asyncio.AbstractEventLoop,
              result: "asyncio.Future[Any]") -> None:
        ok, value = False, None
        try:
            value = fn(*args)
            ok = True
        except BaseException as exc:  # noqa: BLE001 - handed to the request, never lost in the thread
            value = exc
        finally:
            # The worker and the client's pending mark go first, so the
            # client's next sign-in, sent once this answer arrives, is taken.
            with self._lock:
                self._release_locked(key)
            try:
                loop.call_soon_threadsafe(_settle, result, ok, value)
            except RuntimeError:  # the request's loop is gone (shutdown): nobody to answer
                pass

    # -- under the lock -------------------------------------------------------------------
    def _release_locked(self, key: Hashable = None) -> None:
        """A worker is free again (and the key no longer pending): hand it
        to the first waiter still waiting."""
        if key is not None:
            self._pending.discard(key)
        self._running -= 1
        while not self._closed and self._running < self.workers and self._queue:
            w = self._queue.popleft()
            if time.monotonic() >= w.deadline:
                # Its wait is over even if its timeout hasn't run yet (the
                # event loop was busy): refuse it, never hand it a worker.
                w.refused = TIMEOUT
                self._wake(w, False)
                continue
            w.granted = True
            self._running += 1
            if not self._wake(w, True):
                w.granted = False
                self._running -= 1

    def _unqueue_locked(self, waiter: _Waiter) -> None:
        try:
            self._queue.remove(waiter)
        except ValueError:  # already taken off (close)
            pass

    @staticmethod
    def _wake(waiter: _Waiter, value: bool) -> bool:
        try:
            waiter.loop.call_soon_threadsafe(_settle, waiter.future, True, value)
        except RuntimeError:  # its loop is closed: that request is gone
            return False
        return True


__all__ = ["HashGate", "Refused", "RETRY_AFTER", "WAITERS", "WAIT_TIMEOUT", "WORKERS"]
