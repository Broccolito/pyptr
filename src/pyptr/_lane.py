"""One lane for agent code: a process-wide lock, and a queue that brings calls to the thread that owns it.

A call of agent code holds the lane while it runs. The sub-agents it starts, from any of its threads and tasks, run
inside that call: they take turns with each other and not with the call, which may be waiting for them. A background
session waits for the lane itself, except while agent code waits for that session: then it runs inside that call too.
"""

from __future__ import annotations

import contextvars
import os
import queue
import sys
import threading
import weakref
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any, TypeVar

from ._errors import Cancelled

T = TypeVar("T")

CODE_PREFIX = "<peter-"  # code that the agent wrote is compiled as "<peter-N>"
PERSON_PREFIX = "<cell-"  # code of the person that pyptr runs for them, in the chat and in a replay

_forked: weakref.WeakSet[Any] = weakref.WeakSet()  # the locks and marks to put right in a forked process


def fork_safe[L: (threading.Lock, threading.RLock)](lock: L) -> L:
    """The lock itself. In a forked process it is free when a thread held it that did not come along."""
    _forked.add(lock)
    return lock


def _after_fork() -> None:
    for x in list(_forked):
        if isinstance(x, Mark):
            x.keep_this_thread()
        elif x.acquire(blocking=False):  # free, or held by the thread that forked, which still releases it
            x.release()
        else:
            x._at_fork_reinit()


if hasattr(os, "register_at_fork"):  # not on Windows
    os.register_at_fork(after_in_child=_after_fork)

EXEC_LOCK = fork_safe(threading.RLock())
_left: dict[threading.RLock, list[threading.RLock]] = {}  # what a call left running, by the lock that the call held
_POLL = 0.02  # seconds between two looks at `done` while nothing is queued, and at which lock to wait for


class Turns:
    """The lock that agent code of one place waits for. It changes while other agent code waits for that place."""

    def __init__(self, lock: threading.RLock) -> None:
        self._locks = [lock]

    def acquire(self) -> threading.RLock:
        while True:
            lock = self._locks[-1]
            if lock.acquire(timeout=_POLL):  # without a timeout, Windows ignores Ctrl-C
                try:
                    if lock is self._locks[-1]:
                        _wait_for_left(lock)
                        return lock
                except BaseException:  # Ctrl-C
                    lock.release()
                    raise
                lock.release()  # it changed meanwhile

    @contextmanager
    def use(self) -> Iterator[None]:
        """Agent code that starts inside the block waits for this."""
        token = turns.set(self)
        try:
            yield
        finally:
            turns.reset(token)

    @contextmanager
    def inside(self) -> Iterator[Callable[[], bool]]:
        """The agent code around this block waits for the session with these turns, which goes on inside its call.

        Gives a function that says whether none of the session's code runs in that call: true before the call goes on.
        """
        lock = turns.get()._locks[-1]

        def idle() -> bool:
            if free := lock.acquire(blocking=False):
                lock.release()
            return free

        self._locks.append(lock)
        try:
            yield idle
        finally:
            self._locks.remove(lock)


def _wait_for_left(lock: threading.RLock) -> None:
    """Wait for the code that earlier calls with this lock left running."""
    while left := _left.get(lock):
        while not left[-1].acquire(timeout=_POLL):
            pass
        last = left.pop()
        left += _left.pop(last, [])  # what that code left itself
        last.release()
    _left.pop(lock, None)


class Mark[T]:
    """A context variable that holds for the thread too, when code there runs in a context made empty.

    Shiny does that to all but the first run of an app's code, and code of the model could.
    """

    def __init__(self, name: str, default: T) -> None:
        self._var: contextvars.ContextVar[T] = contextvars.ContextVar(name)
        self._default, self._threads = default, dict[int, T]()
        self._here = threading.get_ident  # kept: the gate asks also while Python shuts down
        _forked.add(self)

    def keep_this_thread(self) -> None:
        """Forget the other threads. A forked process has only this one, and may use their numbers again."""
        here = self._here()
        self._threads = {here: self._threads[here]} if here in self._threads else {}

    def get(self) -> T:
        return self._var.get(self._threads.get(self._here(), self._default))

    @contextmanager
    def use(self, value: T) -> Iterator[None]:
        thread = self._here()
        token, before = self._var.set(value), self._threads.get(thread, self._default)
        self._threads[thread] = value
        try:
            yield
        finally:
            self._var.reset(token)
            if before is self._default:
                self._threads.pop(thread, None)
            else:
                self._threads[thread] = before


# True: agent code runs. A frame: the function running in it acts for the person.
_agent: Mark[Any] = Mark("pyptr_agent", False)
turns: contextvars.ContextVar[Turns] = contextvars.ContextVar("pyptr_turns", default=Turns(EXEC_LOCK))  # noqa: B039


def in_agent() -> bool:
    """True while agent code is running in this context: on this thread, or on a thread that agent code started.

    The evaluator starts the threads of agent code in a copy of the starter's
    context, so they carry it; a thread started any other way begins unmarked, unless Python lets threads inherit the
    context.
    """
    return _agent.get() is True


def by_agent() -> bool:
    """Whether code that the agent wrote asks for something that only the person decides.

    True while agent code runs. True also when a frame of agent code is nearer on the stack than the frame that
    entered `person()`: a function of the agent that pyptr calls back, or that runs after its call.
    """
    mark = _agent.get()
    frame = None if mark is True else sys._getframe(1)
    while frame and frame is not mark:
        if frame.f_code.co_filename.startswith(CODE_PREFIX):
            return True
        frame = frame.f_back
    return mark is True


def marked(agent: bool) -> AbstractContextManager[None]:
    """Mark what runs in the block as agent code, or as not."""
    return _agent.use(agent)


@contextmanager
def agent_code() -> Iterator[None]:
    """Hold the lane and mark this thread as running agent code."""
    inner = fork_safe(threading.RLock())
    lock = turns.get().acquire()  # last: a Ctrl-C after it would leave the lane held
    try:
        with marked(True), Turns(inner).use():
            yield
    finally:
        if free := inner.acquire(blocking=False):
            inner.release()
        # Code of a session that this call waited for goes on after a time limit or Ctrl-C. The next code waits for it.
        if left := _left.pop(inner, []) + [inner] * (not free):
            _left.setdefault(lock, []).extend(left)
        lock.release()


def person() -> AbstractContextManager[None]:
    """Mark this thread as acting for the person, from the calling function inwards, e.g. to store the answer to a
    question asked during agent code.
    """
    return _agent.use(sys._getframe(1))


class _Call:
    """A call waiting for the owner thread. It runs in a copy of the caller's context variables."""

    def __init__(self, fn: Callable[[], Any]) -> None:
        self.fn = fn
        self.context = contextvars.copy_context()
        self.done = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None

    def run(self) -> KeyboardInterrupt | None:
        """Run it for the caller. Returns the interrupt when a person pressed Ctrl-C in it."""
        try:
            self.value = self.context.run(self._unmarked)
        except BaseException as exc:
            self.error = exc
            return exc if isinstance(exc, KeyboardInterrupt) else None
        finally:
            self.done.set()
        return None

    def _unmarked(self) -> Any:
        with person():  # the frames below are the owner's, not the caller's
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
                if not call.done.is_set() and (stop := call.run()):
                    raise stop
        except BaseException:
            self._closed = True
            with self._lock:
                for waiting in self._waiting:
                    waiting.cancel()
            raise
