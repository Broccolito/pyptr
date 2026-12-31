"""The chat with a person at it: keys through prompt_toolkit's pipe in this process, and a few runs in a real terminal."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input

from ptyterm import CTRL_C, CTRL_D, CTRL_U, CTRL_Z, ENTER, ESC, TAB, UP, Term, paste
from pyptr import _config, _console, _lane, peter
from pyptr._console import composer
from pyptr._console.chat import Chat
from pyptr._console.composer import Composer, FrameOutput
from pyptr._errors import ConfigError, PermissionDenied
from pyptr._providers.fake import fake
from pyptr._session import new_session

SECONDS = 20  # the most a step may take on a busy machine
CTRL_O = "\x0f"
ASK = "\u203a"


def python(code: str) -> dict:
    return {"name": "python", "args": {"code": code}}


class Screen:
    """What the terminal gets, as rows of text without colours."""

    encoding = "utf-8"

    def __init__(self) -> None:
        self.text, self.changed = "", threading.Condition()

    def write(self, text: str) -> None:
        with self.changed:
            self.text += re.sub(r"\x1b\[[\d;?]*[a-zA-Z]|\x1b[78]", "", text)
            self.changed.notify_all()

    def flush(self) -> None: ...

    def fileno(self) -> int:
        raise OSError


@pytest.fixture
def talk(monkeypatch):
    """Opens the chat. A step is what to wait for, since the step before, and the keys to send (or what to do) then."""
    monkeypatch.setattr(_config, "_session", {})
    monkeypatch.setattr(os, "killpg", lambda group, sig: os.kill(os.getpid(), sig))  # not the test runner's group
    monkeypatch.setattr(composer, "_QUIET", (0.2, 0.4))
    monkeypatch.setattr("pyptr._console.chat._is_terminal", lambda: True)
    monkeypatch.setenv("TERM", "xterm-256color")

    def run(script, *steps, mode="auto", ns=None, session=None):
        screen, failed, left = Screen(), [], threading.Event()
        with create_pipe_input() as keys:
            output = FrameOutput(screen, lambda: Size(rows=40, columns=100), term="xterm-256color", enable_cpr=False)
            monkeypatch.setattr(Composer, "_keyboard", lambda self: keys)
            monkeypatch.setattr(Composer, "_screen", lambda self: output)

            def person() -> None:
                seen = 0
                for wanted, typed in steps:
                    with screen.changed:
                        there = screen.changed.wait_for(lambda: wanted in screen.text[seen:], SECONDS)  # noqa: B023
                        seen = screen.text.find(wanted, seen) + len(wanted)
                    if not there:
                        failed.append(f"not seen: {wanted!r}")
                        keys.send_text(CTRL_C)
                        break
                    if callable(typed):
                        typed()
                    else:
                        keys.send_text(typed)

                while not left.wait(0.2):  # it does not leave while it works
                    keys.send_text(CTRL_U + CTRL_D)

            typist = threading.Thread(target=person)
            typist.start()
            space = {"__name__": "__main__"} if ns is None else ns
            model = script if hasattr(script, "stream") else fake(script)
            session = new_session(ns=space, model=model, mode=mode) if session is None else session
            try:
                _console.run(session)
            finally:
                left.set()
                typist.join()
        assert not failed, f"{failed}\n{screen.text}"
        screen.session = session
        return screen

    return run


def test_send_and_leave(talk):
    screen = talk("You said **hello**.", ("peter>", "hello" + ENTER), ("done ·", ""))
    assert "peter> hello\n" in screen.text and "  You said hello.\n" in screen.text
    assert screen.session.status == "done" and screen.session.turns == 1


def test_a_chat_without_a_prompt_returns_nothing(monkeypatch, talk):
    done = []
    run = _console.run
    monkeypatch.setattr(_console, "run", lambda session: done.append(run(session)))
    talk("x", ("peter>", ""))
    talk("x", ("peter>", "hi" + ENTER), ("done ·", ""))
    assert done[0] is None and done[1] is not None


def test_the_context_of_the_first_prompt_holds_for_the_next(talk):
    ns = {"secret_cohort": ["Ann Lee"]}
    model = fake(["One.", "Two."])
    session = new_session(ns=ns, model=model, context="none")
    talk(None, ("peter>", "a" + ENTER), ("done ·", "look @secret_cohort ok" + ENTER), ("Two.", ""), session=session)
    assert len(model.requests) == 2 and "Ann Lee" not in str(model.requests)


def test_only_one_chat(monkeypatch):
    monkeypatch.setattr(_console, "_open", object())
    with pytest.raises(ConfigError, match="already open"):
        _console.run()


def test_a_function_that_the_agent_wrote_opens_the_chat_for_the_person(talk, monkeypatch, tmp_path):
    ns = {"__name__": "__main__", "peter": peter}
    helpers = "def chat(**options): return peter(**options)\ndef helper(): pyptr.config(mode='edits')"
    exec(compile(helpers, "<peter-1>", "exec"), ns)
    run = _console.run

    def once(session):
        monkeypatch.setattr(_console, "run", run)
        return ns["chat"](session=session)

    monkeypatch.setattr(_config, "can_ask", lambda: True)
    monkeypatch.setattr(_console, "run", once)
    screen = talk(
        "x",
        ("peter>", "/mode yolo" + ENTER),
        ("Mode yolo", "!import pyptr; pyptr.config(mode='manual'); print('se' + 't')" + ENTER),
        ("    set", "!helper()" + ENTER),
        ("the model wrote cannot use pyptr.config", ""),
        ns=ns,
    )
    assert screen.session.mode == "yolo" and _config.get("mode") == "manual"
    with pytest.raises(PermissionDenied, match="cannot load the plugin"):
        ns["chat"](model=fake(["x"]), plugins=[str(tmp_path)])
    with _lane.agent_code(), pytest.raises(PermissionDenied, match="cannot add a prompt"):
        _console.run(screen.session)


def test_enter_steers_and_tab_queues(talk):
    go = threading.Event()

    def first(request):
        assert go.wait(SECONDS)
        return python("1")

    def second(request):
        return "It was seen." if "use the median" in str(request.messages) else "It was missed."

    screen = talk(
        [first, second, "It is plotted."],
        ("peter>", "start" + ENTER),
        ("thinking", "use the median" + ENTER),
        ("1 steer queued", "then plot" + TAB),
        ("1 follow-up queued", go.set),
        ("It is plotted.", ""),
        ("done ·", ""),
    )
    order = [screen.text.index(x) for x in ("steer> use the median", "It was seen.", "peter> then plot", "is plotted")]
    assert order == sorted(order)
    assert screen.text.count("use the median\n") == 1


@pytest.mark.parametrize(
    ("columns", "queued", "shown"),
    [
        (100, 0, "▌ thinking 0s · 1.2k tokens   enter steer · tab follow-up · ctrl-c stop"),
        (58, 0, "▌ thinking 0s · 1.2k tokens   tab follow-up · ctrl-c stop"),
        (45, 0, "▌ thinking 0s · 1.2k tokens   ctrl-c stop"),
        (28, 0, "▌ thinking 0s · 1.2k tokens"),
        (60, 1, "▌ thinking 0s · 1.2k tokens · 1 steer queued   ctrl-c stop"),
        (40, 1, "▌ thinking 0s · 1.2k tokens"),
        (9, 0, "▌ thinking 0s"),
    ],
)
def test_the_status_row_loses_whole_parts_when_the_terminal_is_narrow(monkeypatch, columns, queued, shown):
    with create_pipe_input() as keys:
        output = FrameOutput(Screen(), lambda: Size(rows=20, columns=columns), term="xterm-256color", enable_cpr=False)
        monkeypatch.setattr(Composer, "_keyboard", lambda self: keys)
        monkeypatch.setattr(Composer, "_screen", lambda self: output)
        term = Composer(None, None)
        term._since, term.state, term.spent = composer.time.monotonic(), "thinking", "1.2k tokens"
        term._steers.extend([(0.0, "x")] * queued)
        assert "".join(part[1] for part in term._status()).rstrip() == shown
        term.steering = False  # then both keys do the same
        assert ("enter follow-up · ctrl-c stop" in term._status()[-1][1]) == (columns == 100)


def test_a_program_that_runs_the_whole_answer_is_not_steered(talk):
    asked, go = threading.Event(), threading.Event()
    model = fake([lambda request: asked.set() or (go.wait(SECONDS) and "One."), "Two."])
    model.runs_tools = True  # Claude Code and Codex read nothing before their answer is done
    screen = talk(
        model,
        ("peter>", "a" + ENTER),
        ("thinking", lambda: asked.wait(SECONDS)),
        ("", "b" + ENTER),
        ("1 follow-up queued", go.set),
        ("Two.", ""),
        ("done ·", ""),
    )
    assert "next> b" in screen.text and "steer> b" not in screen.text


def test_up_takes_back_the_newest_message(talk):
    go = threading.Event()
    model = fake([lambda request: go.wait(SECONDS) and "one", "two"])
    talk(
        model,
        ("peter>", "start" + ENTER),
        ("thinking", "a mistake" + TAB),
        ("1 follow-up queued", UP),
        ("taken back · a mistake", CTRL_U),
        ("", go.set),
        ("done ·", ""),
    )
    assert len(model.requests) == 1


def test_a_steer_after_the_last_step_is_the_next_prompt(talk):
    go = threading.Event()
    model = fake([lambda request: go.wait(SECONDS) and "one", "The second."])
    talk(
        model,
        ("peter>", "a" + ENTER),
        ("thinking", "b" + ENTER),
        ("1 steer", go.set),
        ("The second.", ""),
        ("done ·", ""),
    )
    assert "b" in model.requests[1].messages[-1].text


def test_ctrl_c_stops_the_run_and_keeps_the_draft(talk):
    screen = talk(
        [python("import time\nprint('asleep')\ntime.sleep(300)"), "Back again."],
        ("peter>", "go" + ENTER),
        ("asleep", "a steer" + ENTER),
        ("1 steer queued", "half a thought"),
        ("half a thought", CTRL_C),
        ("stopped · the session is kept", ENTER),
        ("peter> half a thought", ""),
        ("Back again.", ""),
        ("done ·", ""),
    )
    assert "kept in history ↑ · a steer" in screen.text and "time.sleep(300)  (+1" not in screen.text
    assert re.search(r"import time  \(\+2 more lines\) · stopped · \d", screen.text) and screen.session.turns == 2


def test_ctrl_c_stops_code_that_catches_it(talk):
    code = "import time\ntry: time.sleep(300)\nexcept BaseException: print('caught')"
    screen = talk(
        [python(code), "Never shown."], ("peter>", "go" + ENTER), ("▌ python", CTRL_C), ("stopped · the session", "")
    )
    assert "Never shown" not in screen.text and screen.session.status == "aborted"


def test_a_command_that_asks_says_so_while_it_waits_for_the_keys(talk):
    talk(
        "x",
        ("peter>", "hi" + ENTER),
        ("done ·", "/rewind" + ENTER),
        ("question waiting", ""),
        ("Go back to which point?", "no" + ENTER),
        ("Nothing was undone.", ""),
    )


def test_leaving_says_how_to_come_back(talk):
    screen = talk("x", ("peter>", "hi" + ENTER), ("done ·", ""))
    name = screen.session.id
    assert f"  session {name} · /resume {name} goes on with it\n" in screen.text
    assert "goes on with it" not in talk("x", ("peter>", "")).text
    _config.config(record=False)
    assert "goes on with it" not in talk("x", ("peter>", "hi" + ENTER), ("done ·", "")).text


def test_ctrl_c_twice_leaves(talk):
    talk("x", ("twice leaves", "draft" + CTRL_C), ("", CTRL_C), ("ctrl-c again leaves", CTRL_C))


def test_a_draft_never_answers_an_approval(talk, isolated):
    go = threading.Event()

    def first(request):
        assert go.wait(SECONDS)
        return python("import os\nos.remove('pyproject.toml')")

    screen = talk(
        [first, "ok"],
        ("peter[manual]>", "go" + ENTER),
        ("thinking", "y"),
        ("y", go.set),  # the draft is drawn
        ("Allow python?", "maybe" + ENTER),
        ("not an answer", "n keep it" + ENTER),
        ("not run · you denied it", ""),
        ("done ·", ""),
        ("", ""),
        mode="manual",
    )
    assert ASK + " n keep it" in screen.text and ASK + " y" not in screen.text
    assert (isolated / "pyproject.toml").exists()


def test_ctrl_c_at_a_question_stops_the_run(talk):
    screen = talk(
        [python("import os\nos.remove('pyproject.toml')"), "ok"],
        ("peter[manual]>", "go" + ENTER),
        ("Allow python?", ""),
        (ASK, CTRL_C),
        ("stopped · the session", ""),
        mode="manual",
    )
    assert screen.session.status == "aborted"


def test_ctrl_d_at_a_question_stops_the_run(talk):
    screen = talk(
        [python("import os\nos.remove('pyproject.toml')"), "ok"],
        ("peter[manual]>", "go" + ENTER),
        ("Allow python?", ""),
        (ASK, CTRL_D),
        ("stopped · the session", ""),
        mode="manual",
    )
    assert screen.session.status == "aborted" and os.path.exists("pyproject.toml")


def test_nothing_queued_is_sent_after_a_signal(talk):
    screen = talk(
        [python("import time\ntime.sleep(300)"), "Never shown."],
        ("peter>", "go" + ENTER),
        ("▌ python", "a prompt\x1b[200~\n\nof lines\x1b[201~" + TAB),
        ("1 follow-up queued", lambda: os.kill(os.getpid(), 2)),
        ("kept in history ↑ · a prompt of lines", ""),
        ("stopped · the session is kept", ""),
    )
    assert "Never shown" not in screen.text and screen.session.turns == 1


def test_what_is_typed_while_the_chat_opens_is_the_first_prompt(talk, monkeypatch):
    seen, welcome = threading.Event(), Chat._welcome

    def slow(chat):
        assert seen.wait(SECONDS)
        welcome(chat)

    monkeypatch.setattr(Chat, "_welcome", slow)
    screen = talk("ok", ("peter>", "hel" + TAB + "lo" + ENTER + "draft"), ("draft", seen.set), ("done ·", ""))
    assert "peter> hello\n" in screen.text and "steer>" not in screen.text and screen.session.turns == 1


def test_one_blank_row_around_what_opens_the_chat(talk, monkeypatch):
    def ready(chat):
        chat.ask("Which provider?")
        chat.renderer.say("It is set up.")
        return True

    written, write = Screen(), Composer.write
    monkeypatch.setattr(Composer, "write", lambda self, *rows: written.write("".join(rows[:1])) or write(self, *rows))
    monkeypatch.setattr(Chat, "ready", ready)
    talk("ok", ("Which provider?", "this" + ENTER), ("It is set up.", ""))
    assert "twice leaves\n\n  ? Which provider?" in written.text and written.text.endswith("It is set up.\n\n")


def test_ctrl_o_shows_the_last_call_in_full(talk):
    screen = talk(
        [python("for i in range(9):\n    print('row', i)"), "ok"],
        ("peter>", "go" + ENTER),
        ("(+4 more lines · ctrl-o shows all)", ""),
        ("done ·", CTRL_O),
        ("row 8", ""),
    )
    assert "    for i in range(9):\n        print('row', i)\n" in screen.text


PLAN = "Here it is.\n<proposed_plan>\n1. Fit it.\n</proposed_plan>"


def test_plan_mode_asks_whether_to_go_on(talk):
    model = fake([PLAN, PLAN.replace("Fit it", "Changed plan"), "It is fitted."])
    screen = talk(
        model,
        ("peter[plan]>", "fit" + ENTER),
        ("[a]uto · [e]dits · [m]anual · [k]eep planning", ""),
        (ASK, "use a spline" + ENTER),
        ("Changed plan.", ""),
        ("Carry out the plan?", ""),
        (ASK, "e" + ENTER),
        ("It is fitted.", ""),
        ("edits]>", ""),
        mode="plan",
    )
    assert screen.session.mode == "edits" and screen.session.turns == 3 and "proposed_plan" not in screen.text
    assert model.requests[1].messages[-1].text.endswith("use a spline")


@pytest.mark.parametrize("answer", ["k", ""])
def test_a_plan_is_kept(talk, answer):
    screen = talk(
        PLAN,
        ("peter[plan]>", "fit" + ENTER),
        ("Carry out", ""),
        (ASK, answer + ENTER),
        ("peter[plan]>", ""),
        mode="plan",
    )
    assert screen.session.mode == "plan" and screen.session.turns == 1


@pytest.mark.parametrize(
    "typed, shown",
    [
        ("/he", "/help"),
        ("see @fi", "see @fitted"),
        ("!len(fi", "!len(fitted"),
        ("!df.app", "!df.append"),
        ("@pyp", "@pyproject.toml"),
    ],
)
def test_completion_after_a_trigger(talk, typed, shown):
    talk("x", ("peter>", typed + TAB), (shown[len(typed) :], ""), ns={"fitted": 7, "df": [], "other": 1})


def test_escape_closes_the_menu(talk):
    steps = ("peter>", "/re" + TAB), ("rewind", TAB), ("redo", ESC + ENTER + "x" + ENTER)
    assert "peter> /re\n       x\n" in talk("x", *steps, ("/help lists them", "")).text


def test_no_completion_in_plain_words(talk):
    talk("x", ("peter>", "fi" + TAB + "x" + ENTER), ("peter> fix\n", ""), ("done ·", ""), ns={"fitted": 7})


def test_lines_and_pastes(talk):
    model = fake("ok")
    talk(
        model,
        ("peter>", "a\\" + ENTER + "b" + ESC + ENTER + "c" + ENTER),
        ("done ·", paste("one\r\ntwo\n\x03\x1b[31mend") + ENTER),
        ("one\n       two\n       <U+0003><U+001B>[31mend", ""),
        ("done ·", "!for i in 'xy':" + ENTER + "    print(i * 3)" + ENTER),
        ("", ENTER),
        ("    xxx\n    yyy", ""),
    )
    assert model.requests[0].messages[-1].text.endswith("a\nb\nc")


def test_a_pasted_tab_is_a_gap(talk):
    screen = talk("ok", ("peter>", paste("a\tb")), ("b", ENTER), ("done ·", ""))
    assert "^I" not in screen.text and screen.session.messages[0].text.endswith("a\tb")


def test_a_resumed_session_shows_its_answers_after_a_quiet_call(talk):
    model = fake(["Unseen.", "First.", "Second."])
    quiet = peter("go", model=model, ns={}, quiet=True)
    steps = ("peter>", f"/resume {quiet.id}{ENTER}"), ("Resumed", "a" + ENTER), ("First.", ""), ("done ·", "")
    talk("x", *steps, ns=quiet.ns)


def test_the_options_of_the_call_that_opens_the_chat_hold_for_the_first_prompt(talk):
    session = peter("go", model=fake(["Zero.", "First.", "Second."]), ns={}, quiet=True)
    session.configure({"quiet": True})
    screen = talk(None, ("peter>", "a" + ENTER), ("peter>", "b" + ENTER), ("Second.", ""), session=session)
    assert "First." not in screen.text


def test_a_model_that_is_not_there_does_not_end_the_chat(talk):
    session = new_session(ns={}, model="fake2/none")
    screen = talk("x", ("peter>", "hello" + ENTER), ("error: ", "!6 * 7" + ENTER), ("    42", ""), session=session)
    assert screen.session.turns == 0


def test_the_history_is_kept_without_secrets(talk, monkeypatch):
    from pyptr._redact import register_secret

    register_secret("DEMO", "hunter3-hunter3")
    talk("ok", ("peter>", "one hunter3-hunter3" + ENTER), ("done ·", ""))
    file = _config.home() / "history"
    assert "one " in file.read_text() and "hunter3" not in file.read_text()
    assert file.stat().st_mode & 0o777 == 0o600 or os.name == "nt"
    talk("ok", ("peter>", UP), ("one ", CTRL_U))


def test_a_history_that_cannot_be_read_is_left_alone(talk):
    (_config.home() / "history").mkdir(parents=True)
    screen = talk("ok", ("peter>", "one" + ENTER), ("done ·", ""))
    assert "Traceback" not in screen.text and "input line" not in screen.text


def test_text_right_after_an_answer_is_no_part_of_the_next_one(talk):
    questions = {"questions": [{"question": "One?"}, {"question": "Two?"}]}
    screen = talk(
        [{"name": "ask", "args": questions}, "ok"],
        ("peter>", "go" + ENTER),
        ("One?", ""),
        (ASK, "first" + ENTER + "a thought"),
        ("peter> a thought", ""),
        ("Two?", ""),
        ("draft kept", "second" + ENTER),
        ("done ·", ""),
        ("peter> a thought", ""),
    )
    result = screen.session.messages[-2].text
    assert "first" in result and "second" in result and "thought" not in result


def test_code_that_the_person_types_is_theirs(talk):
    ns = {"__name__": "__main__"}
    screen = talk(
        "ok",
        ("peter>", "!import pyptr; pyptr.config(mode='manual'); print('se' + 't')" + ENTER),
        ("    set", "!def later(): pyptr.config(mode='edits')" + ENTER),
        ("peter>", "!1 / 0" + ENTER),
        ("ZeroDivisionError", ""),
        ns=ns,
    )
    assert _config.get("mode") == "manual", screen.text
    ns["later"]()
    assert _config.get("mode") == "edits"
    assert re.search(r'File "<cell-\d+>", line 1', screen.text) and "_evaluate.py" not in screen.text


def test_a_background_session_asks_in_the_chat(talk):
    other = new_session(ns={}, model=fake([python("import os\nos.remove('pyproject.toml')"), "ok"]), mode="manual")
    from pyptr._gateway import peter

    screen = talk(
        "x",
        ("peter>", lambda: peter("work", session=other, background=True)),
        ("Allow python?", ""),
        (ASK, "y" + ENTER),
        ("peter>", ""),
    )
    other.wait(SECONDS)
    assert other.status == "done" and not os.path.exists("pyproject.toml"), screen.text


@pytest.mark.parametrize("leave", ["/quit" + ENTER, CTRL_D])
def test_leaving_names_what_goes_on(talk, leave):
    go = threading.Event()
    slow = peter("go", model=fake(lambda request: go.wait(SECONDS) and "ok"), ns={}, name="fit", background=True)
    try:
        screen = talk("x", ("peter>", leave))
    finally:
        go.set()
        slow.wait()
    assert "still running: session fit · pyptr.jobs() lists them\n" in screen.text
    assert "still running" not in talk("x", ("peter>", leave)).text


def test_the_chat_leaves_nothing_behind(talk):
    import builtins
    import signal

    before = signal.getsignal(signal.SIGINT), builtins.breakpoint, sys.stdout, os.fstat(1).st_ino, os.fstat(0).st_ino
    talk("ok", ("peter>", "hi" + ENTER), ("done ·", ""))
    assert before == (
        signal.getsignal(signal.SIGINT),
        builtins.breakpoint,
        sys.stdout,
        os.fstat(1).st_ino,
        os.fstat(0).st_ino,
    )
    assert _console._open is None and not [t for t in threading.enumerate() if t.name.startswith("pyptr-")]


# ---------------------------------------------------------------- a real terminal

PROGRAM = """
import pyptr, sys
from pyptr import _console
from pyptr._gateway import peter
from pyptr._providers.fake import fake
from pyptr._session import new_session

def python(code):
    return {"name": "python", "args": {"code": code}}

SCENES = {
    "demo": ["I will compute it.", python("import time\\nfor i in range(4):\\n    print('row', i)\\n    time.sleep(0.4)")],
    "sleep": python("import time; time.sleep(300)"),
    "spin": python("while True: pass"),
    "child": python("import os; os.system('echo from a child; sleep 300')"),
    "ask": python("import os; os.remove('nothing')"),
    "bar": python("for i in range(20): print(f'\\\\r{i * 5}%', end='', flush=True)\\nprint('\\\\rfull')"),
}

def script(request):
    last = request.messages[-1]
    if last.role == "tool":
        return "It is **done**.\\n\\n- one\\n- two"
    word = last.text.rpartition(">")[2].strip()
    return SCENES.get(word, f"You said: **{word}**")

def chat(ns, mode="auto"):
    return _console.run(new_session(ns=ns, model=fake(script), mode=mode))
"""
CHAT = PROGRAM + "\nchat({'fitted': 7, '__name__': '__main__'}, *sys.argv[1:])\n"


def terminal(*args: str, **options) -> Term:
    return Term([sys.executable, "-c", CHAT, *args], **options)


def test_a_steady_input_line_below_a_streaming_answer():
    seen = []

    def check(t: Term) -> None:
        if "peter> my draft" in t.text or seen:
            seen.append(sum(row == "peter> my draft" for row in t.rows))

    with terminal(each_frame=check) as t:
        t.at("peter>").send("demo", ENTER).wait("▌ python").send("my draft").wait("my draft").wait("done · fake")
        assert set(seen) == {1}  # in every frame, once
        rows = t.transcript.split("\n")
        assert [row for row in rows if row.startswith("    row")] == [f"    row {i}" for i in range(4)]
        assert rows.count("  • two") == 1 and not any("▌" in row for row in rows)


@pytest.mark.parametrize("scene", ["sleep", "spin", "child"])
def test_ctrl_c_in_a_terminal(scene):
    with terminal() as t:
        t.at("peter>").send(scene, ENTER).wait("▌ python").send("a draft").at("peter> a draft").send(CTRL_C)
        t.wait("stopped · the session is kept").wait("▌", gone=True).at("peter> a draft")
        t.send(CTRL_U, "hello", ENTER).wait("You said: hello").wait("▌", gone=True).send("/quit", ENTER)
        assert t.exit_status() == 0


def test_a_progress_bar_is_one_row():
    with terminal() as t:
        t.at("peter>").send("bar", ENTER).wait("    full", "done ·")
        assert "95%" not in t.transcript


def test_what_a_thread_prints_goes_above_the_input_line():
    with terminal() as t:
        t.at("peter>").send("!import threading; threading.Timer(1, print, ['a late line']).start()", ENTER, "draft")
        t.wait("    a late line").at("peter> draft")


def test_a_new_size():
    with terminal(cols=100) as t:
        t.at("peter>").send("demo", ENTER).wait("row 1").send("a draft").at("peter> a draft")
        t.resize(50, 20).wait("done ·").wait("▌", gone=True).at("peter> a draft")


def test_suspend_and_return(tmp_path):
    file = tmp_path / "chat.py"
    file.write_text(CHAT)
    with Term(["/bin/sh", "-i"], env={"PS1": "sh> "}) as t:
        t.at("sh>").send(f"{sys.executable} {file}", ENTER).at("peter>").send("half").at("peter> half").send(CTRL_Z)
        t.at("sh>").send("echo $((6 * 7))", ENTER).wait("\n42").send("fg", ENTER).at("peter> half")


def test_breakpoint_in_the_persons_code():
    with terminal() as t:
        t.at("peter>").send("!y = 41; breakpoint(); print('y is', y)", ENTER).wait("(Pdb)").send("y + 1\n").wait("42")
        t.send("c\n").wait("y is 41").at("peter>").send("hello", ENTER).wait("You said: hello")


def test_a_dumb_terminal():
    with terminal("manual", env={"TERM": "dumb"}) as t:
        t.wait("peter[manual]>").send("ask\n").wait("Allow python?").at("  >").send("n\n").wait("done")
        t.wait("done ·").send("/quit\n")
        assert t.exit_status() == 0 and b"\x1b" not in t.raw


@pytest.mark.parametrize("to", ["> out.txt", "| tee out.txt", "> /dev/null"])
def test_the_chat_is_on_the_terminal_when_the_output_of_the_script_goes_elsewhere(tmp_path, to):
    code = CHAT.replace("\nchat(", "\nprint('before')\nchat(") + "print('after')\n"
    with Term(["/bin/sh", "-c", f'cd "$1"; "$2" -c "$3" manual {to}', "sh", str(tmp_path), sys.executable, code]) as t:
        t.wait("peter[manual]>").send("ask\n").wait("Allow python?").at("  >").send("n\n").wait("done ·")
        t.wait("peter[manual]>").send("!print(fitted * 6)\n").wait("    42").send("/quit\n")
        assert t.exit_status() == 0
    if "null" not in to:
        text = (tmp_path / "out.txt").read_text()
        assert "Allow python?" in text if "tee" in to else text == "before\nafter\n"


def test_a_dumb_terminal_answers_what_waits_while_nothing_is_typed():
    code = """
from pyptr._console.plain import Plain

term, looks = Plain(), []
def idle():
    looks.append(1)
    if len(looks) == 3:
        term.write("  another agent asks")
        term.write(f"  it said {term.ask('? Go on?')}")
term.more = lambda: ""
while text := term.read(idle):
    print("got", text, flush=True)
"""
    with Term([sys.executable, "-c", code], env={"TERM": "dumb"}) as t:
        t.wait("? Go on?").at("  >").send("yes\n").wait("it said yes").at("peter>").send("hello\n").wait("got hello")
        rows = [row for row in t.transcript.split("\n") if row]
        assert rows[:5] == ["peter>", "  another agent asks", "? Go on?", "  > yes", "  it said yes"]
        assert rows[5:7] == ["peter> hello", "got hello"]
        t.at("peter>").send(CTRL_C).wait("ctrl-c again leaves").at("peter>").send(CTRL_C)
        assert t.exit_status() == 0


def test_a_line_typed_before_a_question_is_not_sent_after_a_stop():
    with terminal("manual", env={"TERM": "dumb"}) as t:
        t.wait("peter[manual]>").send("ask\nearly\n").wait("Allow python?").at("  >").send(CTRL_C).wait(
            "not sent · early"
        )
        t.send("later\n").wait("You said: later")
        assert "You said: early" not in t.transcript


def test_a_half_typed_line_is_no_part_of_the_answer():
    with terminal("manual", env={"TERM": "dumb"}) as t:
        t.wait("peter[manual]>").send("ask\nye").wait("Allow python?").at("  >").send("s\n").wait("not an answer")
        t.at("  >").send("n\n").wait("not run · you denied it")


def test_a_long_row_in_progress_is_drawn_over():
    code = """
import time
def slow(request):
    from pyptr._types import Delta, Message, Text
    text = "```\\nx = [" + ", ".join(map(str, range(80))) + "]\\n```\\nend"
    for n in range(0, len(text), 9):
        time.sleep(0.01)
        yield Delta("text", text[n : n + 9])
    yield Message("assistant", [Text(text)], stop_reason="stop")
"""
    code = PROGRAM + code + "\nm = fake('x'); m.stream = slow\npeter('go', model=m)\n"
    with Term([sys.executable, "-c", code]) as t:
        t.wait("done ·")
        assert t.transcript.count("x = [0") == 1 and "78, 79]" in t.transcript.replace("\n", "")


def test_a_pipe():
    lines = "ask\nn\n!fitted * 6\nhello\n"
    run = subprocess.run(
        [sys.executable, "-c", CHAT, "manual"], input=lines, capture_output=True, text=True, timeout=110
    )
    assert run.returncode == 0 and "\x1b" not in run.stdout and not run.stderr
    assert "not run · you denied it" in run.stdout and "    42\n" in run.stdout and "You said: hello" in run.stdout


@pytest.mark.parametrize("repl", [["-q"], ["-m", "IPython", "--no-banner"]], ids=["python", "ipython"])
def test_from_a_repl(repl, tmp_path):
    prompt = "In [{}]:" if "IPython" in repl else ">>>"
    (tmp_path / "scenes.py").write_text(PROGRAM)
    env = {"PYTHONPATH": str(tmp_path), "PYTHON_HISTORY": str(tmp_path / "history"), "IPYTHONDIR": str(tmp_path / "ip")}
    with Term([sys.executable, *repl], env=env) as t:
        t.at(prompt.format(1)).send("from scenes import *; fitted = 7", ENTER).pump(1).at(prompt.format(2))
        t.send("s = peter(model=fake(script))", ENTER).wait("twice leaves").at("peter>").send(
            "!answer = fitted * 6", ENTER
        )
        t.at("peter>").pump(0.5).send("sleep", ENTER).wait("▌ python").send("draft", CTRL_C).wait("stopped").at(
            "peter> draft"
        )
        t.send(CTRL_U, "/quit", ENTER).at(prompt.format(3)).pump(0.5)
        t.send("answer, s.turns", ENTER).wait("(42, 1)").at(prompt.format(4))
        t.send("s = chat(globals())", ENTER).at("peter>").send("again", ENTER).wait("You said: again")


def test_one_call_asks_and_stops_in_a_terminal():
    code = """
s = peter('ask', model=fake(script), mode='manual')
try:
    peter('sleep', model=fake(script))
except KeyboardInterrupt:
    print('stopped it')
"""
    with Term([sys.executable, "-c", PROGRAM + code]) as t:
        t.wait("Allow python?").at("  " + ASK).send("n\n").wait("not run · you denied it", "It is done.")
        t.wait("time.sleep(300)").pump(1).send(CTRL_C).wait("stopped · pyptr.last() has the session", "stopped it")
        assert "▌" not in t.transcript


def test_one_call_in_a_terminal():
    code = PROGRAM + "\ns = peter('demo', model=fake(script))\nprint(s.turns, 'turn')\n"
    with Term([sys.executable, "-c", code]) as t:
        t.wait("1 turn")
        rows = t.transcript.split("\n")
        assert [rows.count(x) for x in ("    row 3", "  • two", "  It is done.")] == [1, 1, 1], t.transcript
        assert "▌" not in t.transcript and t.exit_status() == 0
