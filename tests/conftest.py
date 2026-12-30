"""Shared fixtures: every test runs offline in a temporary home and project."""

from __future__ import annotations

import contextlib
import importlib
import os
import pkgutil
import re
import signal
import sys
import tempfile
import threading
import time
import urllib.request
from collections import deque
from collections.abc import Iterable, MutableMapping
from contextvars import ContextVar
from pathlib import Path
from types import FunctionType, ModuleType
from typing import Any

import pytest

if hasattr(os, "register_at_fork"):  # a forked child that waits forever ends; before pyptr, whose own hook may wait
    os.register_at_fork(after_in_child=lambda: signal.alarm(60))

import pyptr
from pyptr._providers.fake import Fake

SECRET_MARKS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
LOOPBACK = (None, "", "127.0.0.1", "::1", "localhost", b"127.0.0.1", b"::1", b"localhost")
signal.signal(signal.SIGINT, signal.default_int_handler)  # a shell starts a run in the background without it
os.environ["MPLCONFIGDIR"] = os.path.join(tempfile.gettempdir(), "pyptr-tests-matplotlib")  # its font cache is slow


def offline(event: str, args: tuple[Any, ...]) -> None:
    """Refuse every address but loopback, in this process: the programs that a test starts are not covered."""
    if event in ("socket.connect", "socket.sendto"):
        host = args[1][0] if isinstance(args[1], tuple) else None  # else the path of a Unix socket
    elif event == "socket.getaddrinfo":
        host = args[0]
    else:
        return
    if host not in LOOPBACK:
        raise OSError(f"tests are offline: connection to {host} refused")


sys.addaudithook(offline)


def contract_names() -> set[str]:
    """The public names of contract section 4, without the classes of `_errors.py` and `_types.py`."""
    text = (Path(__file__).parents[1] / "dev/CONTRACT.md").read_text("utf-8")
    table = text.split("\n## 4. Public API\n")[1].split("\n## 5.")[0]
    return set(re.findall(r"`(\w+)`", table)) - {"pyptr"}


KEPT = {  # what Python holds on to as well, or what a thread that outlives a test still counts down
    "_gate._installed",  # an audit hook cannot be removed
    "_mcp.client._hooked",  # nor can what runs after a fork
    "_mcp.server._hooks",  # Python may be about to call one
    "_evaluate._installs",
    "_evaluate._patches",
    "_evaluate._running",
}


class State:
    """What pyptr keeps for the life of the process, as it is now: everything its modules hold, found by looking.

    A registered tool, a loaded plugin or a notice that was given stays until Python ends, which is right for a person
    and wrong for the next test. Two things are left out: caches of functions, whose arguments say it all, and the
    counters that make names unique.
    """

    def __init__(self, modules: Iterable[ModuleType]) -> None:
        self.names: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self.contents: dict[int, tuple[Any, list[Any]]] = {}  # of dicts, lists and sets, by their ids
        self.variables: dict[ContextVar[Any], Any] = {}
        self.environ = self._environ()
        self.ps1 = getattr(sys, "ps1", None)  # IPython sets it, and it makes a script look like a prompt
        for module in modules:
            short = module.__name__.removeprefix("pyptr.")
            held = {name: x for name, x in vars(module).items() if name[:2] != "__" and f"{short}.{name}" not in KEPT}
            self.names.append((vars(module), held))
            for value in held.values():
                self._look(value)

    def _look(self, x: Any) -> None:
        if id(x) in self.contents:
            return
        if isinstance(x, ContextVar):
            with contextlib.suppress(LookupError):
                self.variables[x] = x.get()
        elif isinstance(x, MutableMapping | list | set | deque):
            self.contents[id(x)] = x, self._content(x)
            for value in list(x.values()) if isinstance(x, MutableMapping) else x:
                self._look(value)
        elif isinstance(x, FunctionType):  # the table of `typed` is in one
            for cell in x.__closure__ or ():
                with contextlib.suppress(ValueError):  # it is empty
                    self._look(cell.cell_contents)
            self._look(vars(x))
        elif type(x).__module__.partition(".")[0] == "pyptr" and hasattr(x, "__dict__"):
            self._look(vars(x))

    @staticmethod
    def _environ() -> dict[str, str]:
        return {name: value for name, value in os.environ.items() if name != "PYTEST_CURRENT_TEST"}

    @staticmethod
    def _content(x: Any) -> list[Any]:
        return [part for pair in x.items() for part in pair] if isinstance(x, MutableMapping) else list(x)

    def restore(self) -> None:
        """Put it back. Modules keep the names they got since: those are other modules, and public names."""
        for names, before in self.names:
            names.update({name: x for name, x in before.items() if names.get(name, names) is not x})
        for x, before in self.contents.values():
            now = self._content(x)
            if len(now) == len(before) and all(a is b for a, b in zip(now, before, strict=True)):
                continue
            x.clear()
            if isinstance(x, MutableMapping):
                x.update(zip(before[::2], before[1::2], strict=True))
            else:
                (x.update if isinstance(x, set) else x.extend)(before)
        for variable, value in self.variables.items():
            if variable.get() is not value:
                variable.set(value)
        for name in self._environ().keys() - self.environ.keys():
            del os.environ[name]
        os.environ.update(self.environ)
        if self.ps1 is None and hasattr(sys, "ps1"):
            del sys.ps1


@pytest.fixture(scope="session")
def pristine():
    """The state of pyptr before the first test, with all its modules imported: none can bring state in later."""
    found = [
        info.name for info in pkgutil.walk_packages(pyptr.__path__, "pyptr.") if not info.name.endswith("__main__")
    ]
    return State([pyptr, *map(importlib.import_module, found)])


def process_hooks() -> list[Any]:
    """What pyptr changes of Python itself while it works, and has to put back."""
    return [*map(signal.getsignal, (signal.SIGINT, signal.SIGURG, signal.SIGALRM)), sys.displayhook, sys.excepthook]


@pytest.fixture(autouse=True)
def restored(pristine):
    """After each test pyptr is as in a new process. This goes around `isolated`, so patches are off by then."""
    before = process_hooks()
    yield
    pristine.restore()
    assert process_hooks() == before, "the test left a signal handler or a hook of Python changed"


def close_all() -> None:
    """Close what a test left open: connections, programs, served apps and sessions, threads, the temporary folder."""
    from pyptr import _app, _config, _mcp
    from pyptr._mcp import server
    from pyptr._providers import _http
    from pyptr._tools import proc

    _mcp.close_all()
    proc.stop_all()
    _app._stop_all()
    if server._handle:
        server._handle.stop()
    end, left = time.monotonic() + 90, [t for t in threading.enumerate() if t.name.startswith("pyptr-")]
    # Closing a browser can take over half a minute; the limit of a whole test is 120 s, and it ends the run.
    for thread in left:  # before the client is closed: one that still reads from it would never wake
        thread.join(max(0, end - time.monotonic()))
    assert not [thread for thread in left if thread.is_alive()], "the test left a thread that does not end"
    _http._close()
    if _config._temporary:
        _config._temporary.cleanup()


@pytest.fixture(autouse=True)
def isolated(restored, tmp_path, monkeypatch):
    """A temporary PYPTR_HOME and working directory, no keys, no keyring, no proxy. The network is off: see `offline`."""
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    monkeypatch.setenv("PYPTR_HOME", str(home / ".pyptr"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setitem(sys.modules, "keyring.backend", None)  # the system's store of the person does not follow HOME
    monkeypatch.chdir(project)
    for name in list(os.environ):
        ours = name.startswith("PYPTR_") and name != "PYPTR_HOME"
        if ours or name.upper().endswith("_PROXY") or any(mark in name.upper() for mark in SECRET_MARKS):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(urllib.request, "getproxies_macosx_sysconf", dict, raising=False)  # the proxies of macOS
    yield project
    close_all()


@pytest.fixture(autouse=True)
def paired(monkeypatch):
    """The fake refuses, as real providers do, a history in which a call has no result or a result has no call."""
    stream = Fake.stream

    def checked(self, request):
        waiting = []
        for message in request.messages:
            if message.role == "tool":
                assert message.tool_call_id in waiting, f"a result without its call: {message.tool_call_id}"
                waiting.remove(message.tool_call_id)
            else:
                assert not waiting, f"calls without a result: {waiting}"
                waiting = [call.id for call in message.tool_calls]
        assert not waiting, f"calls without a result: {waiting}"
        return stream(self, request)

    monkeypatch.setattr(Fake, "stream", checked)


class Person:
    """A front end with a scripted person. `answers` are taken in order: an Answer for approve(), a text for ask()."""

    can_ask = True

    def __init__(self, *answers):
        self.answers, self.events, self.asked = list(answers), [], []

    def emit(self, event):
        self.events.append(event)

    def approve(self, request):
        self.asked.append(request)
        return self.answers.pop(0)

    def ask(self, questions):
        self.asked += questions
        return [self.answers.pop(0) for _ in questions]


@pytest.fixture
def person(monkeypatch):
    """Runs of this test have a person at the front end, who answers as the test says."""
    from pyptr import _config, _ui

    someone = Person()
    monkeypatch.setattr(_ui, "FRONTENDS", [lambda session: someone])
    monkeypatch.setattr(_config, "can_ask", lambda: True)
    return someone
