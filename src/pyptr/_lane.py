"""One lane for agent code: a process-wide lock, and a queue that brings calls to the thread that owns it."""

from __future__ import annotations

import contextvars
import queue
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

from ._errors import Cancelled

T = TypeVar("T")

EXEC_LOCK = threading.RLock()
_POLL = 0.02  # seconds between two looks at `done` while nothing is queued


_agent: contextvars.ContextVar[bool] = contextvars.ContextVar("pyptr_agent", default=False)
_running: contextvars.ContextVar[Lane | None] = contextvars.ContextVar("pyptr_lane", default=None)


def in_agent() -> bool:
    """True while agent code is running in this context: on this thread, or on a thread that agent code started.

    The mark is a context variable. The evaluator starts the threads of agent code in a copy of the starter's
    context, so they carry it; a thread started any other way begins unmarked.
    """
    return _agent.get()


@contextmanager
def _marked(agent: bool) -> Iterator[None]:
    token = _agent.set(agent)
    try:
        yield
    finally:
        _agent.reset(token)


@contextmanager
def agent_code() -> Iterator[None]:
    """Hold EXEC_LOCK and mark this thread as running agent code."""
    while not EXEC_LOCK.acquire(timeout=0.5):  # a wait without a timeout ignores Ctrl-C on Windows
        pass
    try:
        with _marked(True):
            yield
    finally:
        EXEC_LOCK.release()


@contextmanager
def person() -> Iterator[None]:
    """Mark this thread as acting for the person, e.g. to store the answer to a question asked during agent code."""
    with _marked(False):
        yield


class _Call:
    """A call waiting for the owner thread. It runs in a copy of the caller's context variables."""

    def __init__(self, fn: Callable[[], Any]) -> None:
        self.fn = fn
        self.context = contextvars.copy_context()
        self.done = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None

    def run(self) -> bool:
        """Run it for the caller. True when a person interrupted it."""
        try:
            self.value = self.context.run(self._unmarked)
        except BaseException as exc:
            self.error = exc
            return isinstance(exc, KeyboardInterrupt)
        finally:
            self.done.set()
        return False

    def _unmarked(self) -> Any:
        with _marked(False):
            return self.fn()

    def cancel(self) -> None:
        if not self.done.is_set():
            self.error = Cancelled()
            self.done.set()


class Lane:
    """Runs calls from any thread on the thread that created the lane."""

    def __init__(self) -> None:
        self._owner = threading.current_thread()
        self._calls: queue.SimpleQueue[_Call] = queue.SimpleQueue()
        self._waiting: set[_Call] = set()  # calls whose caller waits, queued or running
        self._lock = threading.Lock()
        self._closed = False

    def call(self, fn: Callable[[], T]) -> T:
        """Run `fn` on the owner thread and return its value or raise its exception.

        From the owner thread `fn` runs directly. From another thread the call waits until the owner pumps, and
        raises `Cancelled` when the owner was interrupted or has ended.
        """
        if threading.current_thread() is self._owner:
            return fn()
        call = _Call(fn)
        with self._lock:
            if self._closed:
                raise Cancelled()
            self._waiting.add(call)
            self._calls.put(call)
        try:
            while not call.done.wait(1.0):
                if (self._closed or not self._owner.is_alive()) and not call.done.is_set():
                    raise Cancelled()
        finally:
            call.done.set()  # a call whose caller gave up is not run later
            with self._lock:
                self._waiting.discard(call)
        error, call.error = call.error, None
        try:
            if error is not None:
                raise error
            return call.value
        finally:
            del error  # its traceback refers to this frame: a cycle would keep the caller's data alive

    def pump(self, done: Callable[[], bool]) -> None:
        """Serve queued calls until `done()` is true. Only the owner thread may pump.

        An interrupt, in a call or between two, leaves the pump: every waiting and later call then raises
        `Cancelled`, until the owner pumps again.
        """
        if threading.current_thread() is not self._owner:
            raise RuntimeError("only the thread that created a lane can pump it")
        self._closed = False
        try:
            while not done():
                try:
                    call = self._calls.get(timeout=_POLL)
                except queue.Empty:
                    continue
                if not call.done.is_set() and call.run():
                    raise KeyboardInterrupt
        except BaseException:
            self._closed = True
            with self._lock:
                for waiting in self._waiting:
                    waiting.cancel()
            raise


def current() -> Lane:
    """The lane of the running session, else a lane of this thread, whose calls run directly."""
    return _running.get() or Lane()


@contextmanager
def use(lane: Lane) -> Iterator[None]:
    """Make `lane` the current lane inside the block."""
    token = _running.set(lane)
    try:
        yield
    finally:
        _running.reset(token)
