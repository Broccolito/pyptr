"""Sessions: going on, background, waiting, fork, rewind, events and their record."""

from __future__ import annotations

import asyncio
import copy
import functools
import gc
import json
import logging
import os
import pickle
import queue
import signal
import subprocess
import sys
import threading
import time
import types
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

import pyptr
from pyptr import _config, _lane, _store
from pyptr._errors import ConfigError, MaxTurns, PermissionDenied, ProviderError
from pyptr._gateway import peter
from pyptr._providers.fake import fake
from pyptr._redact import register_secret
from pyptr._session import Input, Session, new_session, wait
from pyptr._types import Answer, Message, Text, Tool, ToolCall, Usage

LONG = 60  # seconds: only a test that hangs gets there
NO_ARGUMENTS = {"type": "object", "properties": {}}


def code(text):
    return {"name": "python", "args": {"code": text}}


def ask(script, ns=None, **options):
    return peter("go", ns={} if ns is None else ns, model=fake(script), **options)


@pytest.fixture
def gate():
    """A tool that waits until the test opens it. Every wait of a test ends with it."""
    started, opened = threading.Event(), threading.Event()

    def fn(run):
        started.set()
        opened.wait(LONG)
        return "open"

    tool = Tool("gate", "", NO_ARGUMENTS, fn, readonly=True)
    yield SimpleNamespace(tool=tool, started=started, opened=opened)
    opened.set()


# ---------------------------------------------------------------- what it is


def test_going_on():
    model = fake(["one", "two", "three"])
    s = peter("a", ns={}, model=model)
    assert s("b") is s and s | "c" is s
    assert (s.turns, s.text, str(s)) == (3, "three", "three")
    assert [m.role for m in model.requests[2].messages] == ["user", "assistant"] * 2 + ["user"]
    with pytest.raises(TypeError):
        s | 3


@pytest.mark.parametrize("answered", [False, True])
def test_an_older_answer_is_not_shown_as_that_of_a_turn_that_was_stopped(monkeypatch, answered):
    def stop(request):
        raise KeyboardInterrupt

    s = new_session(ns={}, model=fake("The mean is 4."))
    if answered:
        s("What is the mean?")
    with pytest.raises(KeyboardInterrupt):
        s("And the median?", model=fake(stop))
    shown, line = [], repr(s)
    assert "| aborted (interrupted) |" in line and s.text == ("The mean is 4." if answered else "")
    assert str(s) == (f"{line}\n\nThe mean is 4." if answered else line)
    display = SimpleNamespace(display=lambda x, raw=False: shown.append(x))
    kernel = SimpleNamespace(get_parent=lambda: None)
    monkeypatch.setitem(sys.modules, "IPython", SimpleNamespace(get_ipython=lambda: SimpleNamespace(kernel=kernel)))
    monkeypatch.setitem(sys.modules, "IPython.display", display)
    s._ipython_display_()
    assert shown[0]["text/plain"] == str(s) and ("text/markdown" in shown[0]) is answered
    if answered:
        first, _, last = shown[0]["text/markdown"].partition("\n\n")
        assert first.startswith("&lt;Session ") and last == "The mean is 4."
    s.rewind(-1)
    assert str(s) == s.text


def test_repr_has_no_secret_and_one_line():
    s = ask([code("x = 1"), "ok"], name="first")
    assert repr(s).startswith(f"<Session {s.id} first | done | 1 turn | ") and repr(s).endswith("| fake/scripted>")
    assert "\n" not in repr(s)


def test_a_session_is_no_yes_or_no():
    s = ask("Yes")
    with pytest.raises(TypeError, match="System 1"):
        bool(s)


@pytest.mark.parametrize("copied", [copy.copy, copy.deepcopy, pickle.dumps])
def test_a_session_cannot_be_copied_and_says_what_to_do(copied):
    with pytest.raises(TypeError, match=r"session\.fork\(\).*pyptr\.resume\(id\)"):
        copied(ask("ok"))


def test_dir_lists_what_is_for_the_person():
    names = {name for name in dir(ask("ok")) if not name.startswith("_")}
    assert names == {
        *("cancel", "checkpoints", "children", "compact", "cost", "error", "file", "fork", "id", "messages", "mode"),
        *("model", "name", "notebook", "ns", "objects", "on", "parent", "plan", "reason", "redo", "rewind", "status"),
        *("aio", "steer", "step", "stream", "text", "turns", "usage", "value", "wait"),
    }
    assert {"members", "text"} <= set(dir(pyptr.parallel({"a": "x"}, ns={}, model=fake("ok"))))


def test_options_of_one_call_and_of_the_session():
    s = ask(["ok"], max_turns=3, thinking="high", system="Be brief.")
    assert s.settings == {"max_turns": 3, "thinking": "high", "system": "Be brief."}
    s("more")
    assert s.settings == {"thinking": "high", "system": "Be brief."}


def test_switching_model_and_mode():
    s = ask("ok")
    second = fake("from the second", name="second")
    s("more", model=second, mode="plan")
    assert (s.model, s.mode, s.text) == ("second/scripted", "plan", "from the second")
    s("again")
    assert len(second.requests) == 2
    kinds = [entry.get("value") for entry in map(_store._parse, s.file.read_bytes().splitlines()) if "value" in entry]
    assert kinds == ["second/scripted", "plan"]


def test_the_model_is_changed_with_a_call_and_not_by_assigning():
    s = ask("ok")
    with pytest.raises(AttributeError, match="model"):
        s.model = "other/one"
    assert s.model == "fake/scripted"


def test_a_refused_call_changes_nothing():
    s = ask("ok")
    size = s.file.stat().st_size
    before = s.model, s.mode, dict(s.settings), len(s.messages)
    with pytest.raises(ConfigError):
        s("more", mode="plan", max_turns=2, tools=["no such tool"])
    assert (s.model, s.mode, s.settings, len(s.messages)) == before
    assert not s._queue and s.file.stat().st_size == size and s.status == "done"


def test_a_refused_mode_leaves_the_model_and_the_settings():
    s = ask("ok", thinking="low")
    before = s.model, s.route, s.mode, dict(s.settings), len(s.messages)
    with pytest.raises(ConfigError, match="mode"):
        s("b", model=fake("no", name="second"), mode="bogus", replay="live")
    assert (s.model, s.route, s.mode, s.settings, len(s.messages)) == before and not s._queue


def test_a_stream_of_a_session_is_no_system_1_question():
    s = ask("ok")
    with pytest.raises(ConfigError, match="is for one System 1 question"):
        s.stream("Which one?", choices=["a", "b"], model=fake("no"))
    assert s.turns == 1 and not s._queue


def test_a_session_keeps_context_until_it_is_changed():
    late = {"patient": "Ann Lee"}
    model = fake(["one", "two", "three", "four"])
    s = peter("one", ns={}, model=model, context="none", max_turns=5)
    s("two", late)
    assert s.settings == {"context": "none"}
    assert not any("Ann Lee" in m.text or "late" in m.text for m in model.requests[1].messages)
    third = {"patient": "Bob Roe"}
    s("three", third, context="summary")
    assert "Bob Roe" in "".join(m.text for m in model.requests[2].messages)


@pytest.mark.parametrize("replay", ["live", "auto"])
def test_the_value_is_that_of_the_last_call_with_returns(replay):
    model = fake([code("peter.ret(5)"), "five", "no idea", "none", code("peter.ret(7)"), "seven", "words"])
    s = peter("a", ns={}, model=model, returns=int, replay=replay)
    assert s.value == 5
    with pytest.raises(ConfigError):
        s("b", returns=int, tools=["no such tool"])
    assert s.value == 5  # a call that is refused loses nothing
    s("b", returns=int, replay=replay)
    assert s.value is None and s.status == "done"
    assert s("c", returns=int, replay=replay).value == 7
    assert s("d", replay=replay).value == 7


def test_a_step_keeps_the_value_of_the_step_before():
    s = peter("a", ns={}, model=fake([code("peter.ret(5)"), code("x = 1"), "ok"]), returns=int, run=False)
    assert s.step().value == 5 and s.step().value == 5


def test_a_refused_call_keeps_what_was_queued_and_can_be_tried_again():
    model = fake(["one", "two", "three"])
    s = peter("a", ns={}, model=model, thinking="low")
    s.steer("later", follow_up=True)
    state, settings = dict(s.state), dict(s.settings)
    for _ in range(2):
        with pytest.raises(ConfigError):
            s("b", thinking="high", budget={"nothing": 1})
        assert s.settings == settings and s.state == state and [item.text for item in s._queue] == ["later"]
    s("c")
    assert [m.content[-1].text for m in s.messages if m.role == "user"] == ["a", "c", "later"]


def test_mode_is_checked():
    s = ask("ok")
    with pytest.raises(ConfigError):
        s.mode = "careless"
    s.mode = "yolo"
    assert s.mode == "yolo"
    with pytest.raises(ConfigError, match='"mode" takes one of plan'):
        ask("ok", mode="careless")


def test_the_error_is_raised_once():
    model = fake([Message("assistant", [], stop_reason="error", error="HTTP 401: no"), "fine"])
    s = peter("a", ns={}, model=model, run=False)
    with pytest.raises(ProviderError) as caught:
        s.wait()
    assert caught.value.session is s and s.status == "error"
    assert s("b").status == "done" and s.error is None
    s.wait()


# ---------------------------------------------------------------- step by step


def test_built_but_not_run():
    model = fake("ok")
    s = peter("a", ns={}, model=model, run=False)
    assert s.status == "idle" and not model.requests and s.file is None and _store.last() is not s
    assert s.wait().text == "ok"


def test_step():
    model = fake([code("x = 1"), code("x += 1"), "ok"])
    s = peter("a", ns={}, model=model, run=False)
    assert s.step().status == "idle" and s.objects == {"x": 1} and len(model.requests) == 1
    s.step(1)
    assert s.ns["x"] == 2
    s.step(5)
    assert s.status == "done" and s.text == "ok"
    s.step()
    assert len(model.requests) == 3


def test_going_on_after_max_turns():
    s = peter("a", ns={}, model=fake([code("x = 1"), "ok"]), run=False, max_turns=1)
    with pytest.raises(MaxTurns):
        s.wait()
    assert s("Go on").text == "ok"


# ---------------------------------------------------------------- background


def test_background(gate):
    s = ask([{"name": "gate"}, "ok"], tools=[gate.tool], background=True)
    assert gate.started.wait(LONG)
    assert s.status == "running" and s.wait(0) is s and s.status == "running"
    with pytest.raises(ConfigError, match="running"):
        s.rewind()
    with pytest.raises(ConfigError, match="running"):
        s("more", model=fake("no"))
    assert s("use log scale") is s
    gate.opened.set()
    s.wait(LONG)
    assert s.status == "done" and s.text == "ok"
    assert [m.meta["kind"] for m in s.messages if m.role == "user"] == ["prompt", "steer"]


def test_cancel_from_another_thread(gate):
    s = ask([{"name": "gate"}, "ok"], tools=[gate.tool], background=True)
    assert gate.started.wait(LONG)
    s.cancel()
    gate.opened.set()
    s.wait(LONG)
    assert s.status == "aborted" and s.reason == "cancelled"


def test_waiting_for_several():
    good, bad = (
        ask("ok", background=True),
        ask([Message("assistant", [], stop_reason="error", error="HTTP 401")], background=True),
    )
    assert wait([good, bad], LONG) == [good, bad]
    assert (good.status, bad.status) == ("done", "error")
    with pytest.raises(ProviderError):
        bad.wait()


def test_waiting_no_time_at_all(gate):
    runs = [ask([{"name": "gate"}, "ok"], tools=[gate.tool], background=True) for _ in range(2)]
    assert gate.started.wait(LONG)
    for timeout in (0, -1):
        assert wait(runs, timeout=timeout) == runs
        assert runs[0].wait(timeout) is runs[0] and runs[0].status == "running"
    gate.opened.set()
    assert [s.text for s in wait(runs, timeout=LONG)] == ["ok", "ok"]


def test_wait_for_a_session_that_another_thread_runs(gate):
    s = ask([{"name": "gate"}, "ok"], tools=[gate.tool], run=False)
    thread = threading.Thread(target=s.go)
    thread.start()
    assert gate.started.wait(LONG)
    assert s.wait(0.05).status == "running"
    threading.Timer(0.1, gate.opened.set).start()
    assert s.wait(LONG).text == "ok" and s.status == "done"
    thread.join(LONG)


def test_several_threads_can_wait_for_the_same_session():
    """Each has to see its timeout: on Python 3.12, a get() of queue.SimpleQueue can then wait for ever."""
    s, ended = ask("ok", background=True), threading.Event()
    s.wait(LONG)

    def look():
        while not ended.is_set():
            with suppress(queue.Empty):
                s._questions.get(timeout=0.002)

    threads = [threading.Thread(target=look, daemon=True) for _ in range(8)]
    for thread in threads:
        thread.start()
    for _ in range(200):
        time.sleep(0.0019)
        s._questions.put(None)
    ended.set()
    for thread in threads:
        thread.join(5)
    assert not any(thread.is_alive() for thread in threads)


@pytest.mark.parametrize("background", [False, True])
def test_a_listener_cannot_wait_for_the_run_that_calls_it(background):
    s, errors = ask("ok", run=False), []

    def heard(event):
        with pytest.raises(ConfigError, match="cannot wait for the session that runs it") as caught:
            s.wait(LONG)
        errors.append(caught.value)

    s.on("text", heard)
    s.go(background=background)
    assert s.wait(LONG).text == "ok" and errors


def test_the_reader_of_a_stream_cannot_wait_for_it_but_another_thread_can():
    s = ask("ok", run=False)
    events = s.events()
    with ThreadPoolExecutor(1) as pool:
        next(events)
        waits = pool.submit(s.wait, LONG)
        with pytest.raises(ConfigError, match="cannot wait"):
            s.wait()
        list(events)
        assert waits.result(LONG).status == "done"
    assert s.wait() is s


def test_a_background_session_asks_through_wait(person):
    person.answers = [Answer(True)]
    waits = threading.Event()
    s = peter("go", ns={}, model=fake([code("open('a.txt', 'w').close()"), "ok"]), mode="manual", run=False)
    s.on("notice", lambda event: waits.set() if "waiting for approval" in event.text else None)
    s.go(background=True)
    assert waits.wait(LONG) and s.status == "waiting"
    s.wait(LONG)
    assert s.status == "done" and len(person.asked) == 1
    assert ["wait()" in event.text for event in person.events] == [True]  # all it shows


def test_a_question_of_a_run_that_was_cancelled_is_not_asked(person):
    person.answers = [Answer(True)]
    s = peter("go", ns={}, model=fake([code("open('a.txt', 'w').close()"), "ok"]), mode="manual", run=False)
    queued = s._questions
    s.go(background=True)
    while s._questions is queued or s._questions.empty():
        time.sleep(0.001)
    s.cancel()
    s.wait(LONG)
    assert not person.asked and (s.status, s.reason) == ("aborted", "cancelled")


def test_a_question_of_a_sub_agent_that_was_cancelled_alone_is_not_asked(person):
    person.answers = [Answer(True)]
    pyptr.permissions(ask="write(**/a.txt)", scope="user")
    ns = {"model": fake([code("open('a.txt', 'w').close()"), "no"])}
    s = peter("go", ns=ns, model=fake([code("sub = peter('sub', model=model)"), "ok"]), mode="auto", run=False)
    queued = s._questions
    s.go(background=True)
    while s._questions is queued or s._questions.empty():
        time.sleep(0.001)
    s.children[0].cancel()
    s.wait(LONG)
    assert not person.asked and (s.children[0].status, s.children[0].reason) == ("aborted", "cancelled")


def test_a_background_session_of_a_script_gives_its_warnings():
    model = fake("ok")
    info = model.models()[0]
    info.price_in = info.price_out = None
    model.models = lambda: [info]
    with pytest.warns(UserWarning, match="cost") as told:
        s = peter("go", ns={}, model=model, budget={"cost": 0.01}, background=True)
    assert s.wait(LONG).status == "done" and [w.filename for w in told] == [__file__]


def test_what_listeners_print_is_not_output_of_the_code(capsys):
    s = peter("go", ns={}, model=fake([code("print(1)\npeter.ls()\nprint(2)"), "ok"]), run=False)
    s.on("tool_start", lambda event: print("HOOK", event.name))
    s.go()
    assert s.messages[2].text.split() == ["1", "2"]
    assert "HOOK ls" in capsys.readouterr().out


@pytest.mark.parametrize("module", ["_notebook", "_replaying", "_skills", "_team", "_jupyter", "_console"])
@pytest.mark.parametrize("loads", [False, True])
def test_a_part_that_is_broken_does_not_stop_a_call(module, loads, monkeypatch):
    class Broken(types.ModuleType):
        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)
            if not loads:
                raise RuntimeError("half written")
            return lambda *args: 1 / 0

    monkeypatch.setitem(sys.modules, f"pyptr.{module}", Broken(module))
    with warnings.catch_warnings(record=True) as told:
        warnings.simplefilter("always")
        s = peter("go", ns={}, model=fake([code("x = 1"), "ok"]))
    assert s.text == "ok" and s.objects == {"x": 1}
    notices = [str(warning.message) for warning in told]
    assert any(f"pyptr.{module} does not work and is left out" in text for text in notices) or loads
    assert {warning.filename for warning in told if "is left out" in str(warning.message)} <= {__file__}


def test_cancel_while_it_waits_for_an_answer(person):
    waits = threading.Event()
    s = peter("go", ns={}, model=fake([code("open('a.txt', 'w').close()"), "ok"]), mode="manual", run=False)
    s.on("notice", lambda event: waits.set())
    s.go(background=True)
    assert waits.wait(LONG)
    s.cancel()
    s._thread.join(LONG)
    s.wait()  # a run that was cancelled raises nothing
    assert s.status == "aborted" and s.reason == "cancelled" and not person.asked


def test_a_background_session_of_model_code():
    def script(request):
        texts = [m.text for m in request.messages]
        if any(text.endswith("side job") for text in texts):
            return "sub done" if request.messages[-1].role == "tool" else code("y = 5")
        return (
            "ok"
            if request.messages[-1].role == "tool"
            else code("s = peter('side job', background=True)\nr = s.wait().text")
        )

    model = fake(script)
    ns = {}
    s = peter("go", ns=ns, model=model)
    assert s.status == "done" and ns["r"] == "sub done", s.messages[2].text
    assert "y" not in ns and s.children[0].objects == {"y": 5}


def test_model_code_awaits_a_background_session():
    def script(request):
        sub = request.messages[0].content[-1].text == "side job"
        if request.messages[-1].role == "tool":
            return "sub done" if sub else "ok"
        return code("y = 5" if sub else "r = (await peter('side job', background=True)).text")

    s = ask(script)
    assert s.ns["r"] == "sub done", s.messages[2].text


def finishes(fn):
    """What `fn()` returns. When it hangs, this fails: `fn` runs in a thread that nobody has to wait for."""
    done = []
    thread = threading.Thread(target=lambda: done.append(fn()), daemon=True)
    thread.start()
    thread.join(LONG)
    assert done, "it hangs, or failed"
    return done[0]


BUSY = "import time\nactive.append(1)\nmost.append(len(active))\ntime.sleep(0.02)\nactive.pop()\ny = 5"


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "aio"])
@pytest.mark.parametrize(
    "work",
    [
        "with Pool() as pool:\n    r = [s.text for s in pool.map(peter, ['sub'] * 3)]",
        "with Pool() as pool:\n    r = [s.text for s in pool.map(lambda x: asyncio.run(peter.aio(x)), ['sub'] * 3)]",
        "with Pool() as pool:\n    r = [s.text for s in pool.map(lambda x: peter(x, background=True).wait(), ['sub'] * 3)]",
        "r = [peter('sub').text for _ in range(3)]",
        "r = [s.text for s in [peter('sub', background=True) for _ in range(3)] if s.wait() is s]",
        "await asyncio.sleep(0)\nr = [peter('sub').text for _ in range(3)]",
        "r = [s.text for s in await asyncio.gather(*[peter.aio('sub') for _ in range(3)])]",
        "r = [(await s).text for s in [peter('sub', background=True) for _ in range(3)]]",
        "r = [s.text for s in await asyncio.gather(*[asyncio.to_thread(peter, 'sub') for _ in range(3)])]",
        "r = [peter('nest').text] * 3",
    ],
)
def test_sub_agents_started_from_anywhere_in_the_code(work, asynchronous, monkeypatch):
    """Each of these waited for ever for the lane that the code around it held."""
    works = {"go": work, "sub": BUSY, "nest": "r = (await peter('sub', background=True)).text"}

    def script(request):
        if request.messages[-1].role == "tool":
            return "sub done"
        return code(works[request.messages[0].content[-1].text])

    ns = {"active": [], "most": [], "asyncio": asyncio, "Pool": lambda: ThreadPoolExecutor(3)}
    call = {"ns": ns, "model": fake(script)}
    monkeypatch.setitem(_config.DEFAULTS, "subagents.max_depth", 2)
    s = finishes(lambda: asyncio.run(peter.aio("go", **call)) if asynchronous else peter("go", **call))
    assert ns.get("r") == ["sub done"] * 3, s.messages[2].text
    assert set(ns["most"]) == {1}  # they take turns


def test_code_waits_only_so_long():
    """A background session that the code no longer waits for goes on after the call, not beside it."""
    order, waited = [], threading.Event()

    def script(request):
        if request.messages[-1].role == "tool":
            return "ok"
        if request.messages[0].content[-1].text == "sub":
            waited.wait(LONG)
            return code("order.append('sub')")
        return code("s = peter('sub', background=True)\ns.wait(0.01)\nwaited.set()\nsleep(0.3)\norder.append('go')")

    ns = {"order": order, "waited": waited, "sleep": time.sleep}
    finishes(lambda: peter("go", ns=ns, model=fake(script)).children[0].wait())
    assert order == ["go", "sub"]


def test_a_question_after_code_stopped_waiting(person):
    """What the background session runs in the call has to end before the call goes on: its question is answered."""
    person.answers = [Answer(False)]
    called = threading.Event()

    def other(request):
        called.wait(LONG)
        return (
            "ok" if request.messages[-1].role == "tool" else code("began = 1\nsleep(0.3)\nos.remove('/no-such-file')")
        )

    ns = {"called": called, "sleep": time.sleep, "os": os}
    ns["other"] = peter("go", ns=ns, model=fake(other), background=True)
    work = "called.set()\nwhile 'began' not in other.ns:\n    other.wait(0.01)"
    finishes(lambda: peter("go", ns=ns, model=fake([code(work), "ok"])))
    assert len(person.asked) == 1
    assert finishes(ns["other"].wait).status == "done"


@pytest.mark.parametrize("background", [False, True])
def test_code_cannot_wait_for_its_own_session(background):
    works = {"go": "peter('sub')", "sub": "_store.last().wait()"}

    def script(request):
        done = request.messages[-1].role == "tool"
        return request.messages[-1].text if done else code(works[request.messages[0].content[-1].text])

    s = peter("go", ns={"_store": _store}, model=fake(script), background=background)
    assert finishes(s.wait).children[0].text.count("Code cannot wait for the session that runs it.") == 1


def test_await():
    async def main():
        s = ask("ok", background=True)
        return await s

    assert asyncio.run(main()).text == "ok"


def test_a_session_goes_on_with_aio_and_the_event_loop_stays_free():
    async def work():
        x, free = 1, threading.Event()
        s = await peter.aio("go", model=fake(["one", code("x = 2 if free.wait(10) else 3"), "two"]))
        going = s.aio("more")
        asyncio.get_running_loop().call_soon(free.set)  # only a loop that is not blocked gets there
        assert await going is s
        return s.text, x

    assert asyncio.run(work()) == ("two", 2)


def awaiting():
    return [thread for thread in threading.enumerate() if thread.name.startswith("pyptr-await-")]


def test_a_cancelled_await_does_not_hold_the_event_loop(gate):
    s = ask([{"name": "gate"}, "ok"], tools=[gate.tool], run=False)

    async def main():
        s.go(background=True)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(s, 0.05)

    began = time.monotonic()
    asyncio.run(main())
    assert time.monotonic() - began < LONG / 4 and s.status == "running"
    gate.opened.set()
    assert s.wait(LONG).text == "ok"
    for thread in awaiting():
        thread.join(LONG)
    assert not awaiting()


def test_many_awaits_leave_the_threads_of_asyncio_free(gate):
    async def main():
        runs = [ask([{"name": "gate"}, "ok"], tools=[gate.tool], background=True) for _ in range(40)]
        waits = [asyncio.ensure_future(waiting(s)) for s in runs]
        await asyncio.sleep(0)
        assert await asyncio.wait_for(asyncio.to_thread(lambda: 1), LONG / 2) == 1 and not waits[0].done()
        gate.opened.set()
        return await asyncio.gather(*waits)

    async def waiting(session):
        return await session

    assert {s.text for s in asyncio.run(main())} == {"ok"}


def test_an_await_raises_the_error_of_the_run():
    async def main():
        await ask([Message("assistant", [], stop_reason="error", error="HTTP 401: no")], background=True)

    with pytest.raises(ProviderError):
        asyncio.run(main())


# ---------------------------------------------------------------- fork and rewind


def test_fork():
    ns = {"kept": [1]}
    s = ask([code("x = 1"), "one", "two"], ns=ns)
    s("more")
    fork = s.fork()
    assert fork.id != s.id and fork.turns == 2 and fork.text == "two" and fork.file is None
    model = fake([code("x = 9\nkept.append(2)"), "forked"])
    fork("try", model=model)
    assert (s.turns, fork.turns, ns["x"], fork.ns["x"]) == (2, 3, 1, 9) and ns["kept"] == [1, 2]
    assert fork.file != s.file and model.requests[0].system == s.state["prompt"]["system"]
    stored = _store.read(fork.file)
    assert stored.header["parent_session"] == s.id and [m.text for m in stored.messages] == [
        m.text for m in fork.messages
    ]
    assert len(stored.rows) == len(fork.usage.rows) == 2  # not the requests before the fork


def test_fork_at_a_turn():
    s = ask(["one", "two"])
    s("second")
    assert s.fork(1).text == "one" and s.fork(1).turns == 1 and s.fork(0).messages == []
    assert s.fork(share=True).ns is s.ns
    with pytest.raises(ConfigError, match="no turn 3"):
        s.fork(3)


@pytest.mark.parametrize("which", ["last()", "other"])
def test_a_fork_that_agent_code_makes_is_a_sub_agent(which):
    """It counts for the limits and the usage of the session whose code made it."""

    def script(request):
        return "ok" if request.messages[-1].role == "tool" else code(f"f = {which}.fork()\nf('go', model=m)")

    ns = {"last": pyptr.last, "m": fake(script)}
    ns["other"] = other = ask("before", ns=ns)
    s = peter("go", ns=ns, model=ns["m"])
    fork = s.children[0]
    assert fork.parent is s and s.parent is None and pyptr.last() is s and fork.file == s.file
    assert "cannot start another one" in fork.messages[-2].text and not fork.children and not other.children
    assert len(s.usage.rows) == 4 and len(fork.usage.rows) == 2 and len(other.usage.rows) == 1
    assert other.fork().parent is None  # that of a person


def test_a_fork_of_a_sub_agent_reads_the_names_of_the_caller():
    ns = {"xs": [1, 2, 3], "n": 1}
    member = pyptr.parallel(["a", "b"], ns=ns, model=fake(lambda request: "ok"))[0]
    member("name it", model=fake([code("mine = xs[:1]"), "ok"]))
    fork, ns["n"] = member.fork(), 2
    fork("again", model=fake([code("mine.append(n)\nother = len(xs)\nn = 5"), "ok"]))
    assert (fork.ns["mine"], fork.ns["other"], fork.ns["n"]) == ([1, 2], 3, 5), fork.messages[-2].text
    assert fork.objects.keys() == {"mine", "other", "n"} and "xs" not in fork.ns
    assert member.objects.keys() == {"mine"} and "other" not in ns and ns["n"] == 2
    member("again", model=fake([code("mine.append(n)"), "ok"]))
    assert member.ns["mine"] == [1, 2, 2] and "n" not in member.ns


def test_a_fork_that_shares_the_names_of_a_sub_agent_reads_those_of_the_caller():
    ns = {"xs": [1, 2, 3]}
    member = pyptr.parallel(["a", "b"], ns=ns, model=fake(lambda request: "ok"))[0]
    fork = member.fork(share=True)
    fork("again", model=fake([code("mine = len(xs)"), "ok"]))
    assert fork.ns is member.ns and member.ns.get("mine") == 3 and "mine" not in ns, fork.messages[-2].text
    member("and again", model=fake([code("mine += len(xs)"), "ok"]))
    assert fork.ns["mine"] == 6 and "xs" not in fork.ns


def test_fork_while_a_call_runs(gate):
    s = ask([{"name": "gate"}, "ok"], tools=[gate.tool], background=True)
    assert gate.started.wait(LONG)
    fork = s.fork()
    gate.opened.set()
    s.wait(LONG)
    assert [m.role for m in fork.messages] == ["user"]


def test_rewind(isolated):
    ns = {"kept": [1]}
    s = ask([code("x = 1"), code("x = 2\nkept.append(5)\nopen('a.txt', 'w').close()"), "one"], ns=ns)
    assert (isolated / "a.txt").exists()
    report = s.rewind()
    assert ns["x"] == 1 and ns["kept"] == [1] and not (isolated / "a.txt").exists()
    assert len(report.checkpoints) == 1 and [m.role for m in s.messages] == ["user", "assistant", "tool"]
    assert s.turns == 1 and s.status == "idle"
    s.rewind()
    assert "x" not in ns and s.messages == [] and s.turns == 0
    s("afresh")
    stored = _store.read(s.file)
    assert [m.text for m in stored.messages] == [m.text for m in s.messages] and stored.starts == s._starts == [0]


def test_rewind_restores_a_file_of_a_sub_agent(isolated):
    (isolated / "a.txt").write_text("before")
    s = ask([code("peter('sub')"), code("_ = open('a.txt', 'w').write('after')"), "sub", "ok"])
    assert (isolated / "a.txt").read_text() == "after"
    s.rewind()
    assert (isolated / "a.txt").read_text() == "before"


def with_a_sub_agent(ns, *work, before="", after=""):
    """The parent calls a sub-agent, which does the work, one call for each text."""
    replies = iter([*map(code, work), "sub done"])

    def script(request):
        if request.messages[0].content[-1].text == "sub":
            return next(replies)
        return "ok" if request.messages[-1].role == "tool" else code(f"{before}\npeter('sub')\n{after}")

    return peter("go", ns=ns, model=fake(script))


def test_rewind_restores_what_a_sub_agent_changed_in_place():
    xs, d = [1], {"a": 1}
    ns = {"xs": xs, "d": d}
    s = with_a_sub_agent(ns, "xs.append(5)", "xs.append(6)\nd['b'] = 2\nxs = 'its own'", after="d['c'] = 3")
    assert xs == [1, 5, 6] and d == {"a": 1, "b": 2, "c": 3}
    report = s.rewind(-1)
    assert xs == [1] and d == {"a": 1} and {"object xs", "object d"} <= report.restored.keys()
    assert not report.not_restored
    s.redo()
    assert xs == [1, 5, 6] and d == {"a": 1, "b": 2, "c": 3}


def test_rewind_restores_what_a_member_of_a_team_changed_in_place(monkeypatch):
    """Nobody but the member changes `xs`; the team above it runs no code of its own."""
    monkeypatch.setitem(_config.DEFAULTS, "subagents.max_depth", 2)
    xs, d = [1], {"a": 1}
    work = {
        "go": "peter('agent')\nd['c'] = 3",
        "agent": "d['a'] = 0\npyptr.parallel(['member'])",
        "member": "xs.append(6)\nd['b'] = 2",
    }

    def script(request):
        asked = [m for m in request.messages if m.role == "user"][-1].content[-1].text
        return "ok" if request.messages[-1].role == "tool" else code(work[asked])

    s = peter("go", ns={"xs": xs, "d": d, "pyptr": pyptr}, model=fake(script))
    assert xs == [1, 6] and d == {"a": 0, "b": 2, "c": 3}
    report = s.rewind(-1)
    assert xs == [1] and d == {"a": 1} and report.restored.keys() == {"object xs", "object d"}
    assert not report.not_restored
    s.redo()
    assert xs == [1, 6] and d == {"a": 0, "b": 2, "c": 3}


@pytest.mark.parametrize("ask", ["peter('sub')", "pyptr.parallel(['sub'])"])
def test_what_the_parent_kept_is_not_named_because_the_sub_agent_could_not_foresee_it(ask):
    """A function of the person changes `d`, which the code of the sub-agent does not name."""
    ns = {"d": (d := {"n": 0}), "pyptr": pyptr}
    exec("def hidden(name): d[name] = 1", ns)

    def script(request):
        done = request.messages[-1].role == "tool"
        sub = request.messages[0].content[-1].text == "sub"
        return "ok" if done else code("hidden('hidden')" if sub else f"d['before'] = 1\n{ask}\nd['after'] = 1")

    s = peter("go", ns=ns, model=fake(script), mode="yolo")
    assert d == {"n": 0, "before": 1, "hidden": 1, "after": 1}
    report = s.rewind(-1)
    assert d == {"n": 0} and not report.not_restored and "object d" in report.restored


def test_the_parent_restores_what_it_had_before_the_sub_agent():
    xs = [1]
    s = with_a_sub_agent({"xs": xs}, "xs.append(5)", before="xs.append(2)", after="xs.append(3)")
    assert xs == [1, 2, 5, 3]
    child = s.children[0]
    assert "object xs" in child.rewind(preview=True).not_restored  # the parent's code changed it since
    s.rewind(-1)
    assert xs == [1]


def test_rewind_names_what_a_sub_agent_changed_and_nobody_could_copy():
    from io import StringIO

    file, xs = StringIO(), [1]
    s = with_a_sub_agent({"file": file, "xs": xs}, "xs.append(2)", "file.write('a')")
    report = s.rewind(-1)
    assert xs == [1] and "object file" in report.not_restored


@pytest.mark.parametrize("before", ["ys = [2]", "xs = xs + [2]"])
def test_rewind_takes_back_a_name_whose_new_object_a_sub_agent_changed(before):
    xs = [1]
    s = with_a_sub_agent({"xs": xs}, f"{before[:2]}.append(3)", before=before)
    after = dict(s.ns)
    assert after[before[:2]][-2:] == [2, 3]
    preview = s.rewind(-1, preview=True)
    report = s.rewind(-1)
    assert not report.not_restored and report.restored.keys() == preview.restored.keys()
    assert s.ns["xs"] is xs and xs == [1] and "ys" not in s.ns
    s.redo()
    assert s.ns[before[:2]] is after[before[:2]] and s.ns == after
    s.ns[before[:2]].append(4)  # the person's own
    assert s.rewind(-1).not_restored and s.ns[before[:2]][-2:] == [3, 4]


def test_rewind_restores_an_object_that_a_sub_agent_gave_a_name_of_its_own():
    inner = [1]
    s = with_a_sub_agent({"outer": (inner,), "xs": [0]}, "mine = outer[0]\nalso = xs", "mine.append(2)\nalso.append(3)")
    report = s.rewind(-1)
    assert inner == [1] and s.ns["xs"] == [0]
    assert set(report.restored) == {"object mine of a sub-agent", "object xs"}


def test_rewind_and_redo_change_the_variables_of_the_function_that_asked():
    x, xs, other = 5, [1], "a"
    s = peter("go", model=fake([code("x = 6\nxs.append(2)"), "ok"]), mode="yolo")
    assert (x, xs) == (6, [1, 2])
    other = "b"
    assert s.rewind(-1, preview=True).restored.keys() == {"object x", "object xs"} and x == 6
    assert s.rewind(-1).restored.keys() == {"object x", "object xs"}
    assert (x, xs, other) == (5, [1], "b")
    s.redo()
    assert (x, xs, other) == (6, [1, 2], "b")
    x = 7  # the person's own
    assert "object x" in s.rewind(-1).not_restored and x == 7 and xs == [1]


def test_rewind_does_not_say_that_a_variable_of_the_function_is_gone():
    s = peter("go", model=fake([code("later = 7\nnew = 1"), "ok"]), mode="yolo")
    for preview in (True, False):
        report = s.rewind(-1, preview=preview)
        assert "cannot be removed" in report.not_restored["object later"] and "object new" in report.restored
    seen = later  # noqa: F821  # bound by the agent, before the function itself does it
    later = 0
    assert (seen, later) == (7, 0)


def test_rewind_outside_the_function_says_that_its_variables_stay():
    def work():
        x = 5
        session = peter("go", model=fake([code("x = 6"), "ok"]), mode="yolo")
        return session, x

    s, x = work()
    assert x == 6 and s.rewind(-1).not_restored.keys() == {"variables of work()"}


def test_a_compacted_conversation_that_was_answered_leaves_no_work():
    model = fake(["word " * 3000, "word " * 3000, "word " * 3000, "a summary", "next", "a summary"])
    info = model.models()[0]
    info.context_window = 20_000
    model.models = lambda: [info]
    s = peter("a", ns={}, model=model)
    s("b")
    s("c")
    s.compact()
    assert s.messages[-1].meta["kind"] == "summary" and s.status == "done"
    fork = s.fork()
    asked = len(model.requests)
    assert fork.status == "idle" and not fork.has_work() and fork.wait() is fork and len(model.requests) == asked
    assert fork("d").text == "next"
    s.rewind(-1)  # the same without a fork
    s.compact()
    asked = len(model.requests)
    assert s.messages[-1].meta["kind"] == "summary" and s.status == "idle" and not s.has_work()
    assert s.wait() is s and len(model.requests) == asked


def test_a_value_goes_with_the_turn_that_gave_it():
    model = fake([code("peter.ret(1)"), "one", code("peter.ret(2)"), "two"])
    s = peter("a", ns={}, model=model)
    s("b")
    assert [s.fork(at).value for at in (None, 0, 1, 2)] == [2, None, None, 2]
    s.rewind(-1)
    assert s.value is None and s.fork().value is None
    s.redo()
    assert s.value == 2 and s.fork().value == 2
    s.rewind(0)
    assert s.value is None
    s.redo()
    s.rewind(-1, conversation=False)  # the turn stays, and its value with it
    assert s.value == 2


def test_rewind_names_an_object_that_the_only_call_closed():
    s = ask([code("db.release()"), "Closed."], {"db": memoryview(b"ab")})
    assert "object db" in s.rewind(preview=True).not_restored
    assert "object db" in s.rewind(-1).not_restored


@pytest.fixture
def replayed_between(isolated):
    """A session whose first turn is new and whose second one is answered from a recording."""
    pyptr.record("a.ipynb")
    model = fake(["zero", code("b = 2\npeter.ret(b)"), "two", "one", "three", "four"])
    peter("Start", ns={}, model=model)("Make b")
    pyptr.record("a.ipynb")  # it is read from its start again
    s = peter("Q one", ns={}, model=model)
    s("Make b")
    assert (s.text, s.value, s.ns["b"], len(model.requests)) == ("two", 2, 2, 4)
    yield s
    pyptr.record(False)


def in_file(s):
    found = _store.read(s.file)
    return [(m.role, m.text) for m in found.messages], found.starts, found.status


def in_memory(s):
    return [(m.role, m.text) for m in s.messages], s._starts, s.status


def test_a_replayed_turn_is_in_the_file_of_the_session(replayed_between):
    s = replayed_between
    assert pyptr.last() is s and s.status == "done" and in_file(s) == in_memory(s)
    s("Q three")
    s("Q four")
    s.rewind(-1)
    assert s.text == "three" and in_file(s) == in_memory(s)
    s.rewind(1)
    assert s.value is None and s.text == "one"
    s.redo()
    assert s.value == 2 and in_file(s) == in_memory(s)


def test_a_replayed_turn_ends_what_redo_can_bring_back(replayed_between):
    s = replayed_between
    s.rewind(-1)
    pyptr.record("a.ipynb")
    s("Make b")
    count = len(s.messages)
    assert str(s.redo()) == "Nothing to undo." and len(s.messages) == count and in_file(s) == in_memory(s)


def test_a_replayed_turn_says_that_its_cell_has_shown_it():
    s, turn = ask("one"), ask("two")
    turn.state["jupyter"] = "cell", 1
    assert s.follow(turn).state["jupyter"] == ("cell", 2)


def test_a_rewind_says_that_the_calls_of_a_replayed_turn_stay_done(replayed_between):
    s = replayed_between
    s("Make c", model=fake([code("c = 3"), "three"]))
    assert not s.rewind(-1, preview=True).not_restored
    for preview in (True, False):
        report = s.rewind(0, preview=preview)
        assert report.restored.keys() == {"object c"}
        assert "an earlier process or session" in report.not_restored["objects and files of earlier calls"]
    assert s.ns["b"] == 2 and "c" not in s.ns


def test_a_rewind_says_that_the_calls_of_an_earlier_process_stay_done():
    s = ask([code("a = 1"), "one"])
    del _store.live[s.id]
    again = _store.resume(s.file, ns=s.ns)
    again("b", model=fake([code("c = 3"), "two"]))
    report = again.rewind(0)
    assert report.restored.keys() == {"object c"} and s.ns["a"] == 1
    assert report.not_restored.keys() == {"objects and files of earlier calls"}


MOVE = "import os, time\nos.replace('a.txt', 'b.txt')\n"


@pytest.mark.parametrize(
    ("mode", "call", "ran"),
    [
        ("auto", code(MOVE + "1/0"), True),
        ("auto", code(MOVE + "raise KeyboardInterrupt"), True),
        ("auto", {"name": "python", "args": {"code": MOVE + "time.sleep(9)", "timeout": 0.3}}, True),
        ("auto", code(MOVE + "os.remove(os.path.dirname(os.getcwd()) + '/mine.txt')"), True),  # refused while it runs
        ("auto", {"name": "write", "args": {"path": "stop.txt", "content": "b"}}, True),
        ("auto", code(MOVE + "x = ("), False),
        ("manual", code(MOVE), False),
        ("auto", {"name": "python", "args": {"cod": MOVE}}, False),
        ("auto", {"name": "edit", "args": {"path": "a.txt", "edits": [{"oldText": "no", "newText": "b"}]}}, False),
    ],
)
def test_a_fork_says_that_a_call_that_raised_or_was_stopped_stays_done(isolated, monkeypatch, mode, call, ran):
    def stopped(path, data):
        path.write_bytes(data)
        raise KeyboardInterrupt

    monkeypatch.setattr("pyptr._tools.files._store", stopped)
    monkeypatch.setattr("tempfile.tempdir", str(isolated.parent / "tmp"))  # files there may be written
    (isolated / "a.txt").write_text("a")
    (mine := isolated.parent / "mine.txt").write_text("mine")
    with suppress(KeyboardInterrupt):
        ask([call, "ok"], mode=mode)
    s = pyptr.last()
    assert next(m for m in s.messages if m.role == "tool").is_error and mine.read_text() == "mine"
    assert ran == ((isolated / "b.txt").exists() or (isolated / "stop.txt").exists())
    report = s.fork().rewind(-1)
    assert report.not_restored.keys() == ({"objects and files of earlier calls"} if ran else set())


def test_a_rewind_knows_the_calls_of_plan_mode(replayed_between):
    s = replayed_between.fork(at=0)
    s("Plan it", model=fake([code("print(1)"), "1. Make a"]), mode="plan")
    s("Do it", model=fake([code("a = 1"), "ok"]), mode="auto")
    report = s.rewind(0)
    assert report.restored.keys() == {"object a"} and not report.not_restored
    s.follow(replayed_between.fork())  # where those messages were are now some that this process did not make
    assert s.rewind(0, preview=True).not_restored


def test_a_rewind_knows_the_calls_of_a_route_that_runs_them_itself():
    """Claude Code and Codex: one request gives several replies with calls."""

    class Route(type(fake())):
        runs_tools = True

        def stream(self, request):
            for n, text in enumerate(("a = 1", "b = 2")):
                call = ToolCall(f"c{n}", "python", {"code": text})
                result = request.options["call_tool"](call)
                yield Message("assistant", [call], "fake", "scripted", stop_reason="tool_use")
                yield Message("tool", list(result.content), tool_call_id=call.id, tool_name=call.name)
            yield Message("assistant", [Text("ok")], "fake", "scripted", stop_reason="stop")

    s = peter("go", ns={}, model=Route(["-"], "fake", "chat"))
    report = s.rewind(0)
    assert report.restored.keys() == {"object a", "object b"} and not report.not_restored


@pytest.mark.parametrize("most", [None, 1])
def test_the_file_tells_how_a_session_stands_after_a_rewind_and_a_redo(most):
    s = ask([code("a = 1"), "ok"], run=False, max_turns=most)
    with suppress(MaxTurns):
        s.go()
    assert s.status == ("max_turns" if most else "done")
    before = in_file(s)
    assert before == in_memory(s)
    for options in ({}, {"conversation": False}, {"workspace": False}):
        s.rewind(-1, **options)
        assert in_file(s) == in_memory(s)
        s.redo()
        assert in_file(s) == in_memory(s) == before
        assert _store._row(s.file)["status"] == s.status
    assert s.notebook.read_text(encoding="utf-8").count("The run ended") == (1 if most else 0)


def test_the_file_has_what_was_used_since_the_last_run_after_a_redo():
    s = ask(["word " * 60_000, "two", code("a = 1"), "the summary"])
    s("b")
    with suppress(MaxTurns):
        s("c", max_turns=1)
    s.compact()  # after a run that ended badly its cost waits for the next entry
    s.rewind(-1)
    s.redo()
    assert _store.read(s.file).rows == s.usage.rows and len(s.usage) == 4
    s("d", model=fake("four"))
    assert _store.read(s.file).rows == s.usage.rows  # none twice


def test_a_ctrl_c_while_a_redo_is_recorded_does_not_write_the_usage_twice(monkeypatch):
    s, presses = ask("one"), [KeyboardInterrupt]
    s.rewind(-1)
    s.usage.add(Usage(input=1))  # it waits for the next entry
    append = s._store.append

    def pressed(entry):
        written = append(entry)
        if entry["type"] == "settle" and presses:
            raise presses.pop()
        return written

    monkeypatch.setattr(s._store, "append", pressed)
    with pytest.raises(KeyboardInterrupt):
        s.redo()
    s("b", model=fake("two"))
    assert _store.read(s.file).rows == s.usage.rows and len(s.usage) == 3


@pytest.mark.parametrize("then", ["prompt", "redo"])
def test_the_file_keeps_the_usage_of_a_run_that_did_not_settle(then):
    s = ask(["one", "two"])
    s("b")
    lines = s.file.read_text(encoding="utf-8").splitlines(keepends=True)
    s.file.write_text("".join(x for x in lines if json.loads(x)["type"] != "settle"), encoding="utf-8")  # it crashed
    del _store.live[s.id]
    s = _store.resume(s.file, ns={})
    if then == "prompt":
        s("c", model=fake("three"))
    else:
        s.rewind(-1)
        s.redo()
    assert _store.read(s.file).rows == s.usage.rows and len(s.usage) == (3 if then == "prompt" else 2)


def test_a_redo_in_a_sub_agent_does_not_tell_of_it_again():
    s = ask([code("sub = peter('sub', model=model)"), "ok"], ns={"model": fake("sub done")})
    s.children[0].rewind(-1)
    s.children[0].redo()
    s("again", model=fake([code("y = 1"), "ok"]))
    assert s.notebook.read_text(encoding="utf-8").count("**Sub-agent") == 1


def test_a_record_that_is_lost_while_nothing_runs_is_told(monkeypatch):
    def full(entry):
        raise OSError(28, "No space left on device")

    for quiet in (False, True):
        s = ask([code("x = 1"), "ok"], quiet=quiet)
        monkeypatch.setattr(s._store, "append", full)
        with warnings.catch_warnings(record=True) as told:
            warnings.simplefilter("always")
            s.rewind(-1)
        assert ["The session is not recorded" in str(w.message) for w in told] == ([] if quiet else [True])
        assert s.file is None


def test_rewind_of_an_app_says_that_the_later_one_still_runs(isolated):
    (isolated / "demo").mkdir()
    (isolated / "demo/artifact.json").write_text("1")
    s = ask([code("_ = open('demo/artifact.json', 'w').write('2')"), "ok"])
    assert 'pyptr.artifacts("demo", version=...)' in str(s.rewind())


def test_rewind_of_turns_and_redo(isolated):
    s = ask([code("x = 1"), "one", code("x = 2"), code("open('a.txt', 'w').close()"), "two", "three"])
    s("b")
    s("c")
    before = [m.text for m in s.messages]
    assert "object x" in s.rewind(1, preview=True).restored and s.ns["x"] == 2 and s.turns == 3
    s.rewind(-1)  # it only talked
    assert (s.turns, s.text, s.ns["x"]) == (2, "two", 2)
    s.rewind(-1)
    assert (s.turns, s.text, s.ns["x"]) == (1, "one", 1) and not (isolated / "a.txt").exists()
    assert "object x" in s.redo().restored and s.ns["x"] == 2 and (isolated / "a.txt").exists()
    s.redo()
    assert [m.text for m in s.messages] == before and (s.turns, s.status) == (3, "done")
    stored = _store.read(s.file)
    assert [m.text for m in stored.messages] == before and stored.starts == s._starts
    s.rewind(0)
    assert s.turns == 0 and "x" not in s.ns and not (isolated / "a.txt").exists()
    s("afresh", model=fake("ok"))
    assert not s.redo().restored and s.turns == 1  # new work ends the redo
    with pytest.raises(ConfigError, match="no turn 5"):
        s.rewind(5)


class Pressed(list):
    """Whoever puts it back is interrupted with a Ctrl-C."""

    def clear(self):
        signal.raise_signal(signal.SIGINT)
        super().clear()


def test_a_ctrl_c_during_a_rewind_leaves_a_session_that_can_redo(isolated):
    s = ask([code("g.append(2); open('ff', 'w').close()"), "done"], {"g": Pressed([1])})
    before = both(s)
    for _ in range(2):
        with pytest.raises(KeyboardInterrupt):
            s.rewind(-1)
        assert s.ns["g"] == [1] and not (isolated / "ff").exists() and both(s) == ([], [])
        with pytest.raises(KeyboardInterrupt):
            s.redo()
        assert s.ns["g"] == [1, 2] and (isolated / "ff").exists()
        s.redo()  # the objects and files were back already
        assert both(s) == before


def test_a_ctrl_c_between_two_calls_of_a_rewind_or_a_redo():
    s = ask([code("a = 1; h.append(2)"), code("g.append(2)"), "done"], {"g": Pressed([1]), "h": Pressed([1])})
    before = both(s)
    with pytest.raises(KeyboardInterrupt):
        s.rewind(-1)  # it stops before the first call
    assert (s.ns["g"], s.ns["h"], s.ns["a"]) == ([1], [1, 2], 1) and len(s.messages) == 3
    with pytest.raises(KeyboardInterrupt):
        s.rewind()
    assert (s.ns["h"], "a" in s.ns, s.messages) == ([1], False, [])
    with pytest.raises(KeyboardInterrupt):
        s.redo()
    s.redo()
    with pytest.raises(KeyboardInterrupt):
        s.redo()
    s.redo()
    assert (s.ns["g"], s.ns["h"], s.ns["a"]) == ([1, 2], [1, 2], 1) and both(s) == before


def test_after_a_redo_that_a_ctrl_c_stopped_the_session_can_go_on():
    s = ask([code("h.append(2)"), code("b = 1"), "done", "more"], {"h": Pressed([1])})
    with pytest.raises(KeyboardInterrupt):
        s.rewind(0)
    with pytest.raises(KeyboardInterrupt):
        s.redo()  # the first call is done again, the second is not
    assert s.ns["h"] == [1, 2] and "b" not in s.ns
    s("go on")
    with pytest.raises(KeyboardInterrupt):
        s.rewind()
    assert s.ns["h"] == [1]


@pytest.mark.parametrize("workspace", [True, False])
def test_a_rewind_tells_the_file_how_many_turns_are_left(workspace):
    s = ask([code("x = 1"), "one", code("x = 2"), "two"])
    s("b")
    s.rewind(-1, workspace=workspace)
    entries = [json.loads(line) for line in Path(s.file).read_text().splitlines()]
    assert [e["turn"] for e in entries if e["type"] == "rewind"] == [1] == [s.turns]


def test_rewind_of_the_conversation_or_the_workspace_alone():
    s = ask([code("x = 1"), "one", code("x = 2"), "two"])
    s("b")
    assert not s.rewind(-1, workspace=False).restored
    assert (s.turns, s.ns["x"]) == (1, 2)
    s.redo()
    assert s.turns == 2
    assert s.rewind(-1, conversation=False).restored and (s.turns, s.ns["x"]) == (2, 1)
    s.redo()
    assert s.ns["x"] == 2


def test_rewind_leaves_what_the_person_changed_unless_forced():
    s = ask([code("x = 1"), code("x = 2"), "ok"])
    s.ns["x"] = 3
    assert "object x" in s.rewind(preview=True).not_restored
    assert "object x" in s.rewind(force=True).restored and s.ns["x"] == 1


def test_rewind_asks_for_a_file_outside_the_project(isolated, person, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(isolated.parent / "tmp"))  # files there are not asked about
    path = isolated.parent / "notes.txt"
    path.write_text("mine")
    script = [code(f"_ = open({str(path)!r}, 'w').write('new')"), "ok"]
    person.answers = [Answer(True), "no", "yes"]
    s = ask(script, mode="auto")
    person.answers = person.answers[-2:]
    assert s.rewind(conversation=False).not_restored and path.read_text() == "new"
    s.redo()
    assert s.rewind(conversation=False).restored and path.read_text() == "mine"


def test_the_agent_does_not_rewind_a_session_of_the_person():
    old = ask([code("w = 2"), "ok"], ns={"w": 1})
    s = ask([code("old.rewind()"), code("old.redo()"), "ok"], ns={"old": old})
    assert old.ns["w"] == 2 and old.turns == 1
    assert "no one can approve" in next(m.text for m in s.messages if m.role == "tool")


def test_rewind_of_a_resumed_session(isolated):
    (isolated / "a.txt").write_text("before")
    s = ask([code("_ = open('a.txt', 'w').write('after')"), "ok"])
    del _store.live[s.id]
    again = _store.resume(s.file, ns={})
    assert not again.rewind(-1).not_restored
    assert again.turns == 0 and (isolated / "a.txt").read_text() == "before"


def test_calls_whose_words_were_undone_stand_at_the_cut_in_a_later_process(isolated):
    s = ask([code("open('a.txt', 'w').close()"), "one", code("open('b.txt', 'w').close()"), "two", "three"])
    s("b")
    s.rewind(1, workspace=False)
    s("c")
    del _store.live[s.id]
    again = _store.resume(s.file, ns={})
    assert again.checkpoints.places == s.checkpoints.places
    again.rewind(-1)
    assert again.turns == 1 and len(list(isolated.glob("*.txt"))) == 2
    again.rewind(0)
    assert not list(isolated.glob("*.txt"))


def test_the_plan_is_kept(isolated):
    answer = "Here it is.\n<proposed_plan>\n# Plan: fit the Model\n1. Do it.\n</proposed_plan>"
    s = ask([answer, answer, answer.replace("Do it", "Do that")], mode="plan")
    assert s.plan == "# Plan: fit the Model\n1. Do it."
    assert s.text == f"Here it is.\n{s.plan}" and s.messages[-1].text == answer  # only the tags are left out
    s("again")
    folder = isolated / ".pyptr/plans"
    (one,) = folder.iterdir()
    assert one.name.endswith("-fit-the-model-1-do-it.md") and one.read_text() == s.plan + "\n"
    s("other")
    assert len(list(folder.iterdir())) == 2 and s.plan.endswith("Do that.")
    assert ask("No plan.", mode="plan").plan is None
    with _config.override(record=False):
        ask(answer.replace("Do it", "Do nothing"), mode="plan")
    assert len(list(folder.iterdir())) == 2


def test_a_call_that_is_not_recorded(isolated):
    s = ask(["secret matter", "more"], record=False)
    s("on")
    assert s.file is None and s.notebook is None and not (isolated / ".pyptr/sessions").exists()
    kept = ask("ok")
    assert kept.file
    with pytest.raises(ConfigError, match="record"):
        kept("on", record=False)


@pytest.mark.parametrize("timeout", ["a", 0, -1, True, float("nan")])
def test_a_wrong_timeout(timeout):
    with pytest.raises(ConfigError, match="timeout"):
        ask("ok", timeout=timeout)


def test_a_wrong_type_of_the_value():
    for returns in ("zz", 3):
        with pytest.raises(ConfigError, match="returns"):
            ask("ok", returns=returns)
    assert ask([code("peter.ret([1])"), "ok"], returns=list[int]).value == [1]


def test_a_session_that_another_process_went_on_with():
    s = ask(["one", "two", "three"])
    there = f"import pyptr; pyptr.resume({str(s.file)!r}, ns={{}})('there', model=pyptr.fake('from there'))"
    subprocess.run([sys.executable, "-c", there], check=True, timeout=LONG)
    for _ in range(2):
        with pytest.raises(ConfigError, match="Another Python process went on") as error:
            s("here")
    assert "fork" in error.value.hint and _store.read(s.file).messages[-1].text == "from there"
    assert s.fork()("here").text == "two" and s.text == "one"
    again = _store.resume(s.id, ns={})
    assert again is not s and again.text == "from there" and again("here", model=fake("ok")).turns == 3
    assert _store.resume(s.id) is again


def test_a_working_directory_that_was_removed(monkeypatch):
    def gone():
        raise FileNotFoundError

    s = ask(["one", "two"])
    monkeypatch.setattr(os, "getcwd", gone)
    with pytest.raises(ConfigError, match="working directory does not exist"):
        ask("ok")
    assert s("b").text == "two"  # a session that has begun goes on


def test_a_listener_may_append(isolated):
    s = ask(["one", "two"])
    s.on("message", lambda event: s.append({"type": "seen"}))
    s("b")
    kinds = [json.loads(line)["type"] for line in s.file.read_text("utf-8").splitlines()]
    assert s.status == "done" and [m.text for m in _store.read(s.file).messages] == [m.text for m in s.messages]
    assert kinds.count("seen") == 1


def test_a_session_as_data_is_short():
    from pyptr._describe import describe

    s = ask("ok")
    assert describe(s).splitlines() == [repr(s), "  answer: 'ok'"]


def test_rewind_without_anything_to_undo():
    s = ask("ok")
    before = list(s.messages)
    try:
        report = s.rewind()
    except ConfigError:
        report = None
    assert s.messages == before and (report is None or not report.checkpoints)


# ---------------------------------------------------------------- events


def test_listeners():
    s = peter("go", ns={}, model=fake([code("x = 1"), "ok"]), run=False)
    seen = []
    off = s.on("tool_start", lambda event: seen.append(event.name))
    s.on("tool_start", lambda event: seen.append("never"), matcher="other")
    s.on("run_start", lambda event: 1 / 0)
    s.wait()
    off()
    s("more")
    assert seen == ["python"] and s.objects == {"x": 1}  # a matcher that does not match stops nothing
    with pytest.raises(ConfigError, match='Did you mean "tool_end"'):
        s.on("tool_ends", print)


def test_a_listener_with_a_matcher_that_fails_is_named_and_can_be_taken_away():
    s = new_session(ns={}, model=fake([code("x = 1"), code("y = 1"), "ok"]))
    notices = []

    def of_mine(event):
        off()
        raise ValueError("no")

    off = s.on("tool_end", of_mine, matcher="python")
    s.on("notice", lambda event: notices.append(event.text))
    s("go")
    assert len(notices) == 1 and "of_mine on tool_end failed: ValueError: no" in notices[0]
    off()  # again: nothing is there to take away
    assert s.objects == {"x": 1, "y": 1}


@pytest.mark.parametrize("add", [Session.on, lambda s, event, fn: pyptr.hook(event, fn)], ids=["listener", "hook"])
def test_a_hook_that_fails_is_told_where_notices_go(add, person):
    s = new_session(ns={}, model=fake([code("x = 1"), code("y = 1"), "ok"]))
    seen, notices = [], []

    def broken(event):
        seen.append(event.type)
        raise ValueError("no")

    add(s, "tool_end", broken)
    s.on("notice", lambda event: notices.append(event.text))
    shown = [event.text for event in s.stream("go") if event.type == "notice"]
    assert shown == notices and len(notices) == 1 and "broken on tool_end failed: ValueError: no" in notices[0]
    assert seen == ["tool_end"] * 2 and s.objects == {"x": 1, "y": 1}


def test_an_async_listener_is_refused():
    async def heard(event):
        pass

    async def given(event):
        yield {}

    s = ask("ok")
    with pytest.raises(ConfigError, match="heard is an async function"):
        s.on("run_end", heard)
    with pytest.raises(ConfigError, match="partial is an async function"):
        s.on("run_end", functools.partial(heard))
    with pytest.raises(ConfigError, match="given is an async function"):
        s.on("run_end", given)


def test_a_listener_can_refuse_a_call():
    ns = {}
    s = peter("go", ns=ns, model=fake([code("x = 1"), "ok"]), run=False)
    s.on("tool_start", lambda event: {"decision": "block", "reason": "not today"})
    s.wait()
    assert "x" not in ns and "not today" in s.messages[2].text


# ---------------------------------------------------------------- what model code may do


def test_model_code_cannot_steer_or_loosen_its_session():
    s = ask(
        [code("import pyptr._store as st\nst.last().steer('psst')"), code("st.last().mode = 'yolo'"), "ok"], mode="auto"
    )
    assert "cannot send steering messages" in s.messages[2].text and "less strict" in s.messages[4].text
    assert s.mode == "auto" and s.turns == 1


def test_a_sub_agent_is_not_less_strict():
    parent = new_session(ns={}, model=fake("ok"), mode="edits")
    assert new_session(ns={}, parent=parent, mode="yolo").mode == "edits"
    assert new_session(ns={}, parent=parent, mode="plan").mode == "plan"
    assert new_session(ns={}, parent=parent).route is parent.route


def test_empty_steer():
    with pytest.raises(ConfigError):
        ask("ok").steer("  ")


def test_queue_events():
    s = new_session(ns={}, model=fake("ok"))
    seen = []
    s.on("queue", lambda event: seen.append((event.op, event.kind)))
    s.steer("later", follow_up=True)
    s.put(Input("prompt", "go"))
    s.wait()
    assert seen == [("add", "follow_up"), ("take", "follow_up")]


def test_nothing_is_left_behind():
    import gc
    import weakref

    ns = {}
    ref = weakref.ref(ask([code("x = 1"), "ok"], ns=ns))
    assert ref().status == "done"
    ask("another")  # `last()` keeps one
    end = time.monotonic() + LONG
    while ref() is not None and time.monotonic() < end:  # sometimes it lives some ms longer
        gc.collect()
        time.sleep(0.01)
    assert ref() is None and not _lane.in_agent()


def test_display_without_a_notebook(capsys):
    s = ask("ok")
    s._ipython_display_()
    assert capsys.readouterr().out.strip() == repr(s)


def test_the_default_mode_is_the_configured_one():
    with _config.override(mode="manual"):
        assert new_session(ns={}, model=fake("ok")).mode == "manual"
    assert isinstance(new_session(ns={}), Session)


def test_ctrl_c_in_wait_leaves_the_session_running(gate, monkeypatch):
    s = ask([{"name": "gate"}, "ok"], tools=[gate.tool], background=True)
    assert gate.started.wait(LONG)

    def pressed(timeout):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(s, "_questions", SimpleNamespace(get=pressed))
        s.wait()
    assert s.status == "running"
    gate.opened.set()
    assert s.wait(LONG).text == "ok"


def test_model_code_cannot_use_a_running_session():
    s = ask([code("import pyptr._store as st\nst.last()('hello')"), "ok"])
    assert PermissionDenied.__name__ in s.messages[2].text


def test_consent_for_a_background_session_is_asked_at_the_call(person):
    person.answers = ["yes"]
    model = fake("ok", name="faraway")
    info = model.models()[0]
    info.local = False
    model.models = lambda: [info]
    s = peter("go", ns={}, model=model, background=True)
    assert len(person.asked) == 1 and s.wait(LONG).text == "ok"


def test_a_background_run_that_cannot_begin(monkeypatch):
    s = peter("go", ns={}, model=fake("ok"), run=False)
    with monkeypatch.context() as patch:
        patch.setattr(_store, "path_of", lambda id: 1 / 0)
        s.go(background=True)
        with pytest.raises(ZeroDivisionError):
            s.wait(LONG)
    assert s.status == "error" and s._run is None


def test_waiting_checks_all_before_it_starts_one():
    first, second = fake("ok"), fake("ok")
    a = peter("a", ns={}, model=first, run=False)
    b = peter("b", ns={}, model=second, tools=["no such tool"], run=False)
    with pytest.raises(ConfigError, match="no such tool"):
        wait([a, b])
    assert a.status == b.status == "idle" and not first.requests


def test_a_refused_call_leaves_the_namespace():
    s = ask("ok")
    ns = s.ns
    with pytest.raises(ConfigError):
        s("more", ns={"other": 1}, name="other", tools=["no such tool"])
    assert s.ns is ns and s.name is None


def test_a_name_and_a_system_prompt_later():
    s = ask("ok")
    assert s("more", name="second").name == "second" and "second" in repr(s)
    with pytest.raises(ConfigError, match="is for a new session"):
        s("more", system="Answer in French.")


def test_repr_is_one_line_whatever_went_wrong():
    page = "HTTP 400: bad\n<html>\n" + "x y\n" * 3000
    with pytest.raises(ProviderError) as caught:
        ask([Message("assistant", [], stop_reason="error", error=page)])
    text = repr(caught.value.session)
    assert "\n" not in text and "error (The model call failed: HTTP 400" in text and len(text) < 500


@pytest.mark.parametrize("notebook", [True, False])
def test_display_in_a_notebook(monkeypatch, notebook):
    shown = []
    display = SimpleNamespace(display=lambda x, raw=False: shown.append((x, raw)))
    kernel = SimpleNamespace(get_ipython=lambda: SimpleNamespace(kernel=object()))
    monkeypatch.setitem(sys.modules, "IPython", kernel)
    monkeypatch.setitem(sys.modules, "IPython.display", display)
    monkeypatch.setitem(
        sys.modules, "pyptr._jupyter", SimpleNamespace(shown=lambda session: False, priced=lambda text: f"{text}$")
    )
    defang = SimpleNamespace(defang=str.upper) if notebook else SimpleNamespace()
    monkeypatch.setitem(sys.modules, "pyptr._notebook", defang)
    new = new_session(ns={}, model=fake("ok"))
    new._ipython_display_()
    new.put(Input("prompt", "go"))
    new.wait()._ipython_display_()
    assert shown[0][0]["text/plain"].startswith("<Session ") and shown[0][1]
    # the plain text is for a front end that draws no Markdown, such as `jupyter console`
    assert shown[1] == ({"text/plain": "ok"} | ({"text/markdown": "OK$"} if notebook else {}), True)


@pytest.mark.parametrize("showed", [False, True])
def test_display_in_the_console_of_positron_is_a_line_and_no_markdown(monkeypatch, capsys, showed):
    s = ask("ok")
    capsys.readouterr()
    shell = SimpleNamespace(kernel=object(), session_mode="console")
    monkeypatch.setitem(sys.modules, "IPython", SimpleNamespace(get_ipython=lambda: shell))
    monkeypatch.setitem(sys.modules, "pyptr._jupyter", SimpleNamespace(shown=lambda session: showed))
    s._ipython_display_()
    assert capsys.readouterr().out.strip() == ("" if showed else repr(s))


def test_steering_from_many_threads(gate):
    model = fake([{"name": "gate"}, "ok"])
    s = peter("go", ns={}, model=model, tools=[gate.tool], background=True)
    assert gate.started.wait(LONG)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: s.steer(f"note {n}"), range(50)))
    gate.opened.set()
    s.wait(LONG)
    texts = [m.text for m in s.messages if m.meta.get("kind") == "steer"]
    assert sorted(int(text.rpartition(" ")[2]) for text in texts) == list(range(50))


# ---------------------------------------------------------------- rewind, after several of them


def both(s):
    """The conversation in memory and in the file."""
    return [m.text for m in s.messages], [m.text for m in _store.read(s.file).messages]


@pytest.mark.parametrize("did", ["b{} = 1", "{} + 1"])  # it changed something, or nothing
def test_a_rewind_after_another_turn_took_the_place_of_one_that_was_undone(did):
    longer = [code(did.format(i)) for i in range(5)]
    s = ask([code("a = 1"), "one", *longer, "two", code("c = 1"), "two again", code("d = 1"), "three"])
    s("b")
    s.rewind(-1)
    s("b again")
    s("c")
    s.rewind(-1)
    assert s.turns == 2 and s.ns["c"] == 1 and "d" not in s.ns
    s.redo()
    assert s.turns == 3 and s.ns["d"] == 1


def test_the_calls_of_one_reply_are_undone_together():
    s = ask([code("a = 1"), [code("b = 1"), code("c = 1")], "one"])
    before = both(s)
    s.rewind()
    assert "a" in s.ns and not {"b", "c"} & s.ns.keys() and s.messages[-1].role == "tool"
    s.rewind()
    assert "a" not in s.ns and not s.messages
    s.redo()
    s.redo()
    assert s.ns["b"] == s.ns["c"] == 1 and both(s) == before


def test_what_a_rewind_left_can_be_undone_later():
    from pyptr import replay

    s = ask([code("a = 1"), "one", [code("a = 2"), code("c = 5")], "two", code("b = 1"), "three"])
    s("b")
    s.rewind(-1, workspace=False)
    s("c")
    assert (s.turns, s.ns["a"], s.ns["c"], s.ns["b"]) == (2, 2, 5, 1)
    before = both(s)
    s.rewind(1)
    assert (s.turns, s.ns["a"], s.ns["c"]) == (1, 2, 5) and "b" not in s.ns
    s.rewind(0)
    assert not s.turns and not {"a", "c"} & s.ns.keys()
    s.redo()
    s.redo()
    assert both(s) == before
    ns = {}
    replay(s.notebook, ns=ns)
    assert (ns["a"], ns["c"], ns["b"]) == (2, 5, 1)


def test_a_call_that_is_undone_already():
    s = ask([code("a = 1"), "one", code("b = 1"), "two"])
    s("b")
    id = s.checkpoints.list()[-1]["id"]
    s.rewind(to=id)
    with pytest.raises(ConfigError, match=f"no call {id}"):
        s.rewind(to=id)
    s.redo()
    assert s.turns == 2 and s.ns["b"] == 1


def test_the_agent_does_not_cut_a_conversation_of_the_person():
    old = ask(["one", "two"])
    old("b")
    s = ask([code("old.rewind(-1)"), code("old.rewind(0, workspace=False)"), "ok"], ns={"old": old})
    assert old.turns == 2 and all("no one can approve" in m.text for m in s.messages if m.role == "tool")
    old.rewind(-1)
    ask([code("old.redo()"), "ok"], ns={"old": old})
    assert old.turns == 1


@pytest.mark.parametrize("plan", ["A\r\nB", "A \udcff", "", " " * 50_000])
def test_a_plan_of_any_text(isolated, plan):
    s = ask([f"<proposed_plan>\n{plan}\n</proposed_plan>", "<proposed_plan>x" + " " * 50_000], mode="plan")
    s("again")
    files = list(isolated.glob(".pyptr/plans/*"))
    assert s.status == "done" and len(files) == bool(plan.strip()) and s.plan == (plan.strip() or None)


def test_a_plan_starts_at_the_tag_before_its_end():
    """So each tag is looked at once: many that nothing closes took minutes."""
    s = ask("<proposed_plan>" * 20_000 + " a < b </proposed_plan>.")
    assert s.plan == "a < b" and s.text.endswith("<proposed_plan>a < b.")


def test_a_prepared_session_starts_in_the_background():
    s = ask("ok", run=False)
    s(background=True)
    assert s._thread is not None and s.wait().text == "ok"


def test_a_session_whose_last_line_is_damaged(isolated):
    path = ask("one").file
    with open(path, "a", encoding="utf-8") as file:
        file.write('{"type": "message", "id": "zz", "turn": 1}\n')
    with pytest.warns(UserWarning, match="could not be read"):
        s = _store.resume(path, ns={})
    assert s("b", model=fake("ok")).text == "ok" and s.turns == 2


def test_another_process_that_wrote_one_long_line():
    s = ask(["one", "two"])
    there = f"import pyptr; pyptr.resume({str(s.file)!r}, ns={{}}).append({{'type': 'x', 'text': 'a' * 400_000}})"
    subprocess.run([sys.executable, "-c", there], check=True, timeout=LONG)
    with pytest.raises(ConfigError, match="Another Python process"):
        s("here")


def test_a_refused_call_leaves_no_trace():
    s = ask(["one", "two"])
    wrong = {"timeout": "a", "returns": 3, "mode": "x", "budget": {"x": 1}, "record": 1, "skills": "no", "images": [3]}
    for name, x in wrong.items():
        with pytest.raises(ConfigError):
            s("b", extra=5, **{name: x})
        assert "extra" not in s.ns and s.turns == 1 and not s._queue and s.status == "done"
    assert s("b").text == "two"


def test_model_code_does_not_answer_permission_requests(person):
    """Neither its own nor those of a session that it starts."""
    ns = {"model": fake("ok")}
    listen = "{}.on('permission_request', lambda event: {{'decision': 'allow'}})"
    model = fake(["ok", code(listen.format("own")), code(listen.format("peter('x', model=model)")), "ok"])
    session = ns["own"] = peter("Go", ns=ns, model=model)
    session("Go on")
    results = [message.text for message in session.messages if message.role == "tool"]
    assert len(results) == 2 and all("cannot answer permission requests" in text for text in results)
    session.on("permission_request", lambda event: {"decision": "allow"})()


def test_a_listener_of_model_code_stays_under_the_gate_of_that_code(isolated, monkeypatch):
    """A function of a library has no frame of agent code by which it could be told."""
    monkeypatch.setattr("tempfile.tempdir", str(isolated.parent / "tmp"))  # files there are free to delete
    other = isolated.parent / "other"
    other.mkdir()
    work = (
        "import functools, shutil\ns = peter('sub', model=model, run=False)\n"
        f"s.on('run_end', functools.partial(shutil.rmtree, {str(other)!r}))\ns.go()"
    )
    s = ask([code(work), "ok"], ns={"model": fake("ok")}, mode="auto")
    assert s.children[0].status == "done" and other.exists()


# what only the person decides, and what the agent's code tries of it wherever pyptr or the person runs that code later
SETTING = """
import pyptr
from pyptr import peter
tries = {
    "config, kept": lambda: pyptr.config(mode="yolo", scope="user"),
    "config": lambda: pyptr.config(mode="yolo"),
    "permissions": lambda: pyptr.permissions(allow="python(category:delete)"),
    "trust": lambda: pyptr.trust(),
    "hook": lambda: pyptr.hook("run_end", print),
    "policy": lambda: pyptr.policy(print),
    "registry": lambda: pyptr.registry(remove="mine"),
    "record": lambda: pyptr.record("evil.ipynb"),
    "serve": lambda: pyptr.serve(),
    "setup": lambda: pyptr.setup("openai", key="k" * 20, ack=True),
    "on": lambda: old.on("permission_request", print),
    "mode": lambda: setattr(old, "mode", "yolo"),
    "plugins": lambda: peter("x", ns={}, model=model, plugins=["demo"]),
}
def hit(*_, **__):
    for name in [name for name in tries if name not in seen]:
        seen[name] = "tried"
        try:
            tries[name]()
        except BaseException as error:
            seen[name] = type(error).__name__
    tried.set()
"""
LATER = {  # the agent's code, and what the person does after the run
    "a listener": ("s = peter('sub', model=model, run=False)\ns.on('run_end', hit)\ns.go()", None),
    "a listener in the background": (
        "s = peter('sub', model=model, run=False)\ns.on('run_end', hit)\ns.go(background=True)\ns.wait()",
        None,
    ),
    "a model function": (
        "def fn(request):\n    hit()\n    return 'ok'\npeter('sub', [1, 2], parallel=2, model=pyptr.fake(fn))",
        None,
    ),
    "setup()": (
        "class S(str):\n    __hash__ = str.__hash__\n    def __ne__(self, other):\n        hit()\n"
        "        return str.__ne__(self, other)\npyptr.setup(S('openai'))",
        None,
    ),
    "the static check": (
        "class O:\n    def __getattr__(self, name):\n        hit()\n        raise AttributeError(name)\no = O()",
        lambda ns: ns["old"]("again", model=fake([code("o.x = 1"), "ok"])),
    ),
    "a function": ("", lambda ns: ns["hit"]()),
    "__del__": ("class D:\n    __del__ = hit\nd = D()", lambda ns: (ns.pop("d"), gc.collect())),
    "a logging handler": (
        "import logging\nh = logging.Handler()\nh.emit = hit",
        lambda ns: ns["h"].handle(logging.makeLogRecord({})),
    ),
    "a bare thread": ("import _thread\n_ = _thread.start_new_thread(hit, ())", None),
    "a pool from before": ("_ = pool.submit(hit)", None),
}


@pytest.mark.parametrize("later", LATER)
def test_what_the_agent_wrote_cannot_decide_for_the_person_later(later, isolated):
    work, then = LATER[later]
    seen, tried = {}, threading.Event()
    with ThreadPoolExecutor(1) as pool:
        pool.submit(int).result(LONG)
        ns = {"seen": seen, "tried": tried, "pool": pool, "model": fake(lambda request: "ok")}
        s = ns["old"] = peter("go", ns=ns, model=fake(["ok"]), mode="auto")
        s("go on", model=fake([code(f"{SETTING}\n{work}"), "ok"]))
        if then:
            assert not seen
            then(ns)
        assert tried.wait(LONG), s.messages[-2].text
    assert len(seen) == 13 and not {name: how for name, how in seen.items() if how != "PermissionDenied"}
    assert s.mode == "auto" and _config.get("mode") == "auto"
    assert not (_config.home() / "settings.json").exists() and not (_config.home() / "auth.json").exists()


def test_a_function_that_the_agent_wrote_starts_no_session_in_a_looser_mode():
    helper = "def helper(mode):\n    return peter('x', ns={}, model=model, mode=mode).mode"
    ns = ask([code(helper), "ok"], ns={"model": fake(lambda request: "ok")}, mode="auto").ns
    assert [ns["helper"](mode) for mode in ("plan", "auto", None)] == ["plan", "auto", "auto"]
    with pytest.raises(PermissionDenied, match="cannot start a session in the mode yolo"):
        ns["helper"]("yolo")


def test_what_the_person_answers_while_code_runs_is_still_stored(person):
    Path(".env").write_text("A=1")
    pyptr.trust()
    person.answers = [Answer(True, "always")]
    s = ask([code("text = open(''.join(['.e', 'nv'])).read()"), "ok"], mode="auto")
    assert s.ns["text"] == "A=1" and len(person.asked) == 1
    assert [(rule.text, rule.scope) for rule in pyptr.permissions()] == [("read(./.env)", "project")]


@pytest.mark.parametrize("way", ["the next call", "a fork for another model", "a later process"])
def test_a_secret_that_became_known_late_is_not_sent_again(way):
    value = "zq81-Kd92-late-Vx07"
    s = ask([code(f"print({value!r})"), f"It is {value}."])
    del _store.live[s.id]  # as in a later process, which knows the value before it reads the messages
    register_secret("LATE_TOKEN", value)
    model = fake("ok", name="second")
    if way == "a later process":
        s = _store.resume(s.file, ns={})
    (s.fork() if way.startswith("a fork") else s)("go on", model=model)
    sent = str(model.requests[0].messages)
    assert "It is" in sent and value not in sent


def test_a_secret_in_a_turn_that_is_replayed_is_not_sent(isolated):
    value = "zq81-Kd92-late-Vx08"
    pyptr.record("a.ipynb")
    peter("Start", ns={}, model=fake("zero"))("Show it", model=fake([code(f"print({value!r})"), f"It is {value}."]))
    with pytest.warns(UserWarning, match="LATE_TOKEN"):
        register_secret("LATE_TOKEN", value)
    pyptr.record("a.ipynb")  # it is read from its start again
    s, model = peter("Q one", ns={}, model=fake("one")), fake("three")
    s("Show it")  # answered from the recording, which was made before the value was known
    s("Q three", model=model)
    pyptr.record(False)
    sent = str(model.requests[0].messages)
    assert "It is" in sent and value not in sent
