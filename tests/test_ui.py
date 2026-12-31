"""Front ends: which one a run gets, what the plain one shows, and how it asks."""

from __future__ import annotations

import shlex
import sys
import threading
import warnings
from dataclasses import replace

import pytest

from pyptr import _config, _lane, _setup, _ui
from pyptr._gateway import peter
from pyptr._providers.fake import fake
from pyptr._types import Answer, Approval, Event, Question, Tool, ToolResult


def code(text):
    return {"name": "python", "args": {"code": text}}


@pytest.fixture
def typed(monkeypatch):
    """What the person types, line by line. Gives the lines still to come, and the questions."""
    lines, asked = [], []

    def text(self, question, *args):
        asked.append(question)
        return lines.pop(0)

    monkeypatch.setattr(_setup.Terminal, "text", text)
    return lines, asked


def approval(**changes):
    given = {"tool": "python", "summary": "write a.txt", "detail": "open('a.txt', 'w')", "reason": "it writes a file"}
    return Approval(**(given | {"rule": "write(a.txt)"} | changes))


def test_which_front_end(monkeypatch):
    s = peter("go", ns={}, model=fake("ok"))
    assert isinstance(_ui.pick(s), _ui.QuietUI)  # nobody is there
    monkeypatch.setattr(_config, "can_ask", lambda: True)
    assert isinstance(_ui.pick(s), _ui.PlainUI) and _ui.pick(s).can_ask
    s.settings["quiet"] = True
    assert isinstance(_ui.pick(s), _ui.QuietUI)
    del s.settings["quiet"]
    mine = _ui.QuietUI()
    monkeypatch.setattr(_ui, "FRONTENDS", [lambda session: None, lambda session: mine])
    assert _ui.pick(s) is mine
    with _config.override(quiet=True):
        assert _ui.pick(s) is not mine
    with _lane.agent_code():
        assert _ui.pick(None) is not mine and not _ui.pick(None).can_ask


def test_a_question_during_agent_code_is_asked_for_the_person():
    names = {"ask": lambda: _ui.as_person(lambda: (_lane.in_agent(), _lane.by_agent()))}
    with _lane.agent_code():
        exec(compile("seen = ask()", f"{_lane.CODE_PREFIX}1>", "exec"), names)
        assert names["seen"] == (False, False) and _lane.in_agent()


def test_verbose_without_a_person():
    with _config.override(verbose=True):
        ui = _ui.pick(None)
    assert isinstance(ui, _ui.PlainUI) and not ui.can_ask


@pytest.mark.skipif(sys.platform == "win32", reason="there a question goes to standard output")
@pytest.mark.parametrize("into, seen", [("> out.txt 2> err.txt", "needs your approval"), ("2> err.txt", "  \u203a")])
def test_a_person_sees_the_question_of_a_script_that_writes_to_a_file(tmp_path, into, seen):
    from ptyterm import ENTER, Term

    script = (
        "import pyptr\nfrom pyptr import peter\nprint('mine')\n"
        "model = pyptr.fake([{'name': 'python', 'args': {'code': 'd[1] = 2'}}, 'Done.'])\n"
        "d = {}\npeter('go', model=model, mode='manual')\nprint(d)\n"
    )
    (tmp_path / "job.py").write_text(script)
    command = f"cd {shlex.quote(str(tmp_path))} && {shlex.quote(sys.executable)} job.py {into}"
    with Term(["/bin/sh", "-c", command]) as t:
        t.wait("Allow", seen).send("y", ENTER)
        assert t.exit_status() == 0
    if into.startswith(">"):
        assert (tmp_path / "out.txt").read_text() == "mine\n{1: 2}\n"
        assert "Done.\n" in (tmp_path / "err.txt").read_text()
    else:
        assert (tmp_path / "err.txt").read_text() == ""


def of_pyptr(caught):
    """Those at a line of this file, where pyptr was called."""
    return [str(warning.message) for warning in caught if warning.filename == __file__]


def test_a_script_is_warned_of_what_it_would_not_see():
    with pytest.warns(UserWarning) as caught:
        peter("go", ns={}, model=fake("no number"), returns=float)
    assert len(of_pyptr(caught)) == 1


def test_a_script_is_warned_of_a_cost_budget_without_a_price():
    model = fake("ok")
    (info,) = model.models()
    model.models = lambda: [replace(info, price_in=None, price_out=None)]
    with pytest.warns(UserWarning, match="is not enforced") as caught:
        peter("go", ns={}, model=model, budget={"cost": 0.01})
    assert len(of_pyptr(caught)) == 1


@pytest.mark.parametrize("setting", [{"quiet": True}, {"verbose": False}])
def test_a_silent_script_is_not_warned(setting):
    with _config.override(**setting), warnings.catch_warnings():
        warnings.simplefilter("error")
        s = peter("go", ns={}, model=fake("no number"), returns=float)
        assert type(_ui.pick(s)) is _ui.QuietUI


def test_quiet():
    ui = _ui.QuietUI()
    ui.emit(Event("text", "s", 1, {"delta": "x"}))
    assert ui.approve(approval()) == Answer(False) and ui.ask([Question("?", [])]) == []


def test_what_a_run_shows(capsys):
    model = fake([["Let me look.", code("print('inside')\n1 / 0")], "It fails.\nThe end."])
    with _config.override(verbose=True):
        peter("go", ns={}, model=model)
    out, err = capsys.readouterr()
    assert not out  # a script keeps its own output
    out = err
    assert "Let me look." in out and out.endswith("It fails.\nThe end.\n")
    row = next(line for line in out.splitlines() if line.startswith("  python  "))
    assert "[failed, " in row and out.index("Let me look.\n") < out.index(row)


def test_text_cannot_control_the_terminal(capsys):
    ui = _ui.PlainUI()
    ui.emit(Event("text", "s", 1, {"delta": "a\x1b[2Jb\u202ec\r\nd\té"}))
    assert capsys.readouterr().out == "a<U+001B>[2Jb<U+202E>c\nd\té"


def test_text_cannot_hide_a_part_of_itself(typed, capsys):
    assert _ui.safe("ok\U000e0041") == "ok<U+E0041>" and _ui.safe("a\u00adb") == "a<U+00AD>b"
    typed[0].append("n")
    _ui.PlainUI().approve(approval(detail="ls\U000e0041"))
    assert "ls<U+E0041>" in capsys.readouterr().out


def test_a_call_of_an_hour(capsys):
    ui = _ui.PlainUI()
    ui.emit(Event("tool_start", "s", 1, {"id": "1", "name": "python", "preview": "fit()"}))
    ui.emit(Event("tool_end", "s", 1, {"id": "1", "refused": False, "result": ToolResult([]), "elapsed": 3700}))
    assert "[ok, 61m 40s]" in capsys.readouterr().out


def test_an_encoding_without_the_character(monkeypatch):
    import io

    from pyptr import _evaluate

    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, "ascii", write_through=True)
    monkeypatch.setattr(_evaluate, "real_stdout", lambda: out)
    _ui.PlainUI().emit(Event("text", "s", 1, {"delta": "größe"}))
    assert raw.getvalue() == b"gr??e"


@pytest.mark.parametrize(
    ("lines", "answer"),
    [
        (["y"], Answer(True)),
        (["YES "], Answer(True)),
        (["a"], Answer(True, "session")),
        (["session", "always"], Answer(True, "session")),
        (["p"], Answer(True, "always")),
        (["n"], Answer(False)),
        (["n use b.txt instead"], Answer(False, text="use b.txt instead")),
        (["No, use b.txt"], Answer(False, text="use b.txt")),
        (["", "what", "now", "y"], Answer(True)),
        (["", "", "", "", ""], Answer(False)),
    ],
)
def test_approvals(typed, capsys, lines, answer):
    typed[0].extend(lines)
    assert _ui.PlainUI().approve(approval()) == answer
    out = capsys.readouterr().out
    assert (
        "python: write a.txt" in out
        and "open('a.txt', 'w')" in out
        and "It needs your approval: it writes a file." in out
    )
    assert "write(a.txt)" in typed[1][0]


def test_an_approval_without_a_rule_is_for_once(typed):
    typed[0].extend(["a", "p", "y"])
    assert _ui.PlainUI().approve(approval(rule=None)) == Answer(True) and "always" not in typed[1][0]


def test_a_long_detail_is_cut(typed, capsys):
    typed[0].append("n")
    _ui.PlainUI().approve(approval(detail="\n".join(f"line {n}" for n in range(100))))
    out = capsys.readouterr().out
    assert "line 11" in out and "line 12\n" not in out and "(+88 more lines)" in out


def test_one_line_that_is_left_out(typed, capsys):
    typed[0].append("n")
    _ui.PlainUI().approve(approval(detail="\n".join("abcdefghijklm")))
    assert "(+1 more line)" in capsys.readouterr().out


def test_a_call_that_the_person_stopped(capsys):
    ui, result = _ui.PlainUI(), ToolResult(is_error=True, details={"status": "interrupt"})
    ui.emit(Event("tool_start", "s", 1, {"id": "1", "name": "python", "preview": "wait()"}))
    ui.emit(Event("tool_end", "s", 1, {"id": "1", "result": result, "elapsed": 2.0, "refused": False}))
    assert "[stopped, 2.0 s]" in capsys.readouterr().out


def test_a_team_that_the_code_starts_says_below_the_call_how_its_members_end(person):
    from pyptr._team import parallel

    ns = {"parallel": parallel, "member": fake(lambda request: "text of a member")}
    peter("go", ns=ns, model=fake([code("parallel({'a': 'x', 'b': 'y'}, model=member)"), "ok"]))
    said = [event for event in person.events if event.type == "tool_output" and "sub-agent" in event.text]
    (call,) = [event.id for event in person.events if event.type == "tool_start"]
    assert {event.id for event in said} == {call} and not any("text of" in event.text for event in said)
    assert sum(" done (" in event.text for event in said) == 2 and "(2/2)" in said[-1].text


def test_ctrl_c_at_a_question(typed):
    typed[0].append(None)
    with pytest.raises(KeyboardInterrupt):
        _ui.PlainUI().approve(approval())


def test_questions(typed, capsys):
    typed[0].extend(["2", "red, then", "1,3", "free words", "9"])
    options = ["mean", "median", "mode"]
    answers = _ui.PlainUI().ask([
        Question("Which?", options), Question("Which?", options), Question("Which?", options, multi=True),
        Question("Why?", []), Question("Which?", options),
    ])  # fmt: skip
    assert answers == ["median", "red, then", "mean, mode", "free words", "9"]
    assert "2  median" in capsys.readouterr().out


def test_an_approval_in_a_run(typed, monkeypatch, isolated):
    monkeypatch.setattr(_config, "can_ask", lambda: True)
    typed[0].extend(["y", "n not there"])
    model = fake([code("open('a.txt', 'w').close()"), code("open('b.txt', 'w').close()"), "ok"])
    s = peter("go", ns={}, model=model, mode="manual")
    assert (isolated / "a.txt").exists() and not (isolated / "b.txt").exists()
    assert "not there" in s.messages[4].text


def test_the_questions_of_a_sub_agent_go_to_the_person(person, isolated):
    note = Tool("note", "", {"type": "object", "properties": {}}, lambda run: run.ui.ask([Question("Sure?", [])])[0])
    person.answers = [Answer(True), "sure"]

    def reply(request):
        if request.messages[-1].role == "tool":
            return "done"
        return {"name": "note"} if request.messages[0].content[-1].text == "sub" else code("peter('sub')")

    peter("go", ns={}, model=fake(reply), tools=["python", note], mode="manual")
    assert len(person.asked) == 2


def test_a_front_end_that_fails_does_not_stop_the_run(person, monkeypatch):
    monkeypatch.setattr(person, "emit", lambda event: 1 / 0)
    assert peter("go", ns={}, model=fake("ok")).status == "done"


def test_the_joiners_of_emoji_and_scripts_are_shown(capsys):
    text = "👩\u200d💻 \u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"
    _ui.PlainUI().emit(Event("text", "s", 1, {"delta": text}))
    assert capsys.readouterr().out == text


def test_questions_of_several_sessions_come_one_at_a_time(monkeypatch):
    first, more, open_now, most = threading.Event(), threading.Event(), [], []

    def text(self, question, *args):
        open_now.append(1)
        most.append(len(open_now))
        first.set()
        more.wait(0.2)  # time for the other question, which has to wait
        open_now.pop()
        return "y"

    monkeypatch.setattr(_setup.Terminal, "text", text)
    asking = [threading.Thread(target=_ui.PlainUI().approve, args=(approval(),)) for _ in range(2)]
    for thread in asking:
        thread.start()
    for thread in asking:
        thread.join(60)
    assert most == [1, 1]
