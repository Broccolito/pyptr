"""Front ends: which one a run gets, what the plain one shows, and how it asks."""

from __future__ import annotations

import threading

import pytest

from pyptr import _config, _lane, _setup, _ui
from pyptr._gateway import peter
from pyptr._providers.fake import fake
from pyptr._types import Answer, Approval, Event, Question, Tool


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


def test_verbose_without_a_person():
    with _config.override(verbose=True):
        ui = _ui.pick(None)
    assert isinstance(ui, _ui.PlainUI) and not ui.can_ask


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
