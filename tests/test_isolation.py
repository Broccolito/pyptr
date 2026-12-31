"""The suite's own promise: what a test leaves in pyptr is gone before the next one, in one process and any order."""

import os
import signal
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

import pyptr
from conftest import process_hooks
from pyptr import _auth, _config, _plugins, _providers, _registry, _replaying, _store
from pyptr._errors import SetupError
from pyptr._mcp import client
from pyptr._tools import proc
from pyptr._types import Message, Request, ToolCall


def test_what_a_test_leaves_is_taken_back(pristine):
    @pyptr.tool
    def weigh(x: int) -> int:
        """Weigh."""
        return x

    class Sample:
        pass

    pyptr.describer(Sample)(lambda x: "a sample")
    pyptr.provider("lab", lambda record: None)
    pyptr.config(mode="plan", scope="session")
    pyptr.peter("Go", ns={}, model=pyptr.fake("Done."))
    _plugins.chosen.append("folder")
    _replaying.played.set("a turn")
    os.environ["LAB_NOTE"] = "left"
    sys.ps1 = ">>> "
    assert "a sample" in pyptr.describe(Sample()) and "weigh" in _registry.tables["tool"]
    assert "lab" in _providers.registered and _store.spent.rows and _store._last is not None

    pristine.restore()
    assert "a sample" not in pyptr.describe(Sample()) and "weigh" not in _registry.tables["tool"]
    assert not _providers.registered and not _store.spent.rows and _store._last is None
    assert not _plugins.chosen and _replaying.played.get() is None and not hasattr(sys, "ps1")
    assert "LAB_NOTE" not in os.environ
    assert _config.get("mode") == _config.DEFAULTS["mode"]


def test_the_state_is_found_without_a_list(pristine):
    """A module that keeps something new is covered: these were not named anywhere."""
    for kept in (client._pool, proc._jobs, _registry.tables["tool"], _providers.registered, _store.live):
        assert id(kept) in pristine.contents
    assert not hasattr(sys, "ps1") and not client._pool and not proc._jobs


@pytest.mark.parametrize("name", ["connect", "connect_ex", "sendto", "getaddrinfo"])
def test_no_way_of_a_socket_leaves_the_machine(name):
    outside = ("127.0.0.2", 9)  # not an address the tests use
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as made, pytest.raises(OSError, match="tests are offline"):
        if name == "getaddrinfo":
            socket.getaddrinfo(*outside)
        else:
            getattr(made, name)(*([b"x"] if name == "sendto" else []), outside)


def test_the_fake_refuses_a_history_that_a_provider_refuses():
    model, call = pyptr.fake("ok"), Message("assistant", [ToolCall("c1", "python", {})])
    result = Message("tool", "2", tool_call_id="c1")

    def send(*messages):
        return list(model.stream(Request(model.models()[0], "", messages=list(messages))))

    assert send(Message("user", "Go"), call, result)
    for wrong in ([call], [call, Message("user", "Go")], [result], [call, result, result]):
        with pytest.raises(AssertionError, match="without"):
            send(*wrong)


@pytest.fixture(scope="module")
def proxies():
    """Those of the shell and of the system settings of macOS, set before a test begins."""
    address = "http://127.0.0.1:9"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("http_proxy", address)
        patch.setenv("ALL_PROXY", address)
        patch.setattr(urllib.request, "getproxies_macosx_sysconf", lambda: {"http": address}, raising=False)
        yield


def test_no_proxy_of_the_computer_is_used(proxies):
    assert urllib.request.getproxies() == {}


def test_ctrl_c_works_in_a_run_started_in_the_background():
    """A shell starts such a run with the signal ignored, and its children would inherit that."""
    run = "import signal, conftest\nprint(signal.getsignal(signal.SIGINT) is signal.default_int_handler)"
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        where = Path(__file__).parent
        done = subprocess.run([sys.executable, "-c", run], cwd=where, capture_output=True, text=True, timeout=60)
    finally:
        signal.signal(signal.SIGINT, before)
    assert done.stdout == "True\n", done.stderr


def test_no_test_reaches_the_keyring_of_the_system():
    with pytest.raises(SetupError, match="keyring package"):
        _auth.check_scope("keyring")


def test_a_handler_or_hook_that_a_test_leaves_is_seen(monkeypatch):
    before = process_hooks()
    monkeypatch.setattr(sys, "excepthook", print)
    assert process_hooks() != before
    monkeypatch.undo()
    old = signal.signal(signal.SIGURG, lambda *args: None)
    try:
        assert process_hooks() != before
    finally:
        signal.signal(signal.SIGURG, old)
    assert process_hooks() == before
