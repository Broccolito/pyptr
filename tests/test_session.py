"""Sessions: going on, background, waiting, fork, rewind, events and their record."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import types
import warnings
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from pyptr import _config, _lane, _store
from pyptr._errors import ConfigError, MaxTurns, PermissionDenied, ProviderError
from pyptr._gateway import peter
from pyptr._providers.fake import fake
from pyptr._session import Input, Session, new_session, wait
from pyptr._types import Answer, Message, Tool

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


def test_repr_has_no_secret_and_one_line():
    s = ask([code("x = 1"), "ok"], name="first")
    assert repr(s).startswith(f"<Session {s.id} first | done | 1 turn | ") and repr(s).endswith("| fake/scripted>")
    assert "\n" not in repr(s)


def test_a_session_is_no_yes_or_no():
    s = ask("Yes")
    with pytest.raises(TypeError, match="System 1"):
        bool(s)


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


def test_a_refused_call_changes_nothing():
    s = ask("ok")
    size = s.file.stat().st_size
    before = s.model, s.mode, dict(s.settings), len(s.messages)
    with pytest.raises(ConfigError):
        s("more", mode="plan", max_turns=2, tools=["no such tool"])
    assert (s.model, s.mode, s.settings, len(s.messages)) == before
    assert not s._queue and s.file.stat().st_size == size and s.status == "done"


def test_mode_is_checked():
    s = ask("ok")
    with pytest.raises(ConfigError):
        s.mode = "careless"
    s.mode = "yolo"
    assert s.mode == "yolo"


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
            if not loads or name.startswith("__"):
                raise RuntimeError("half written")
            return lambda *args: 1 / 0

    monkeypatch.setitem(sys.modules, f"pyptr.{module}", Broken(module))
    with warnings.catch_warnings(record=True) as told:
        warnings.simplefilter("always")
        s = peter("go", ns={}, model=fake([code("x = 1"), "ok"]))
    assert s.text == "ok" and s.objects == {"x": 1}
    notices = [str(warning.message) for warning in told]
    assert any(f"pyptr.{module} does not work and is left out" in text for text in notices) or loads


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


def test_await():
    async def main():
        s = ask("ok", background=True)
        return await s

    assert asyncio.run(main()).text == "ok"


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


def test_rewind_of_an_app_says_that_the_later_one_still_runs(isolated):
    (isolated / "demo").mkdir()
    (isolated / "demo/artifact.json").write_text("1")
    s = ask([code("_ = open('demo/artifact.json', 'w').write('2')"), "ok"])
    assert 'pyptr.artifacts("demo", version=...)' in str(s.rewind())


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
        patch.setattr(s, "_asked", pressed)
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
    display = SimpleNamespace(
        Markdown=lambda text: f"markdown {text}", display=lambda x, raw=False: shown.append((x, raw))
    )
    kernel = SimpleNamespace(get_ipython=lambda: SimpleNamespace(kernel=object()))
    monkeypatch.setitem(sys.modules, "IPython", kernel)
    monkeypatch.setitem(sys.modules, "IPython.display", display)
    monkeypatch.setitem(sys.modules, "pyptr._jupyter", SimpleNamespace(shown=lambda session: False))
    defang = SimpleNamespace(defang=str.upper) if notebook else SimpleNamespace()
    monkeypatch.setitem(sys.modules, "pyptr._notebook", defang)
    new = new_session(ns={}, model=fake("ok"))
    new._ipython_display_()
    new.put(Input("prompt", "go"))
    new.wait()._ipython_display_()
    assert shown[0][0]["text/plain"].startswith("<Session ") and shown[0][1]
    assert shown[1] == (("markdown OK", False) if notebook else ({"text/plain": "ok"}, True))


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
