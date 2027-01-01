"""The slash commands, the person's own code and the names in a prompt, without a terminal."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from pyptr import _config, _console, _registry, _session, _store
from pyptr._console.chat import Chat, Printed, captured
from pyptr._console.commands import _COMMANDS, _table, names
from pyptr._console.complete import TriggerCompleter, triggered
from pyptr._console.grammar import mentions
from pyptr._errors import ConfigError, ProviderError, SetupError
from pyptr._gateway import peter
from pyptr._notebook import export, record
from pyptr._providers.fake import fake
from pyptr._redact import register_secret
from pyptr._replaying import replay
from pyptr._session import new_session
from pyptr._types import Image, ModelInfo, Usage
from pyptr._undo import SAMPLED_TEXT

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)

PLAN = "<proposed_plan>\n1. Fit it.\n</proposed_plan>"


def python(code: str) -> dict:
    return {"name": "python", "args": {"code": code}}


class Lines:
    """An input line whose person answers from a list."""

    person, state, spent, receipt, label, interrupted = True, "", "", "", "", False

    def __init__(self) -> None:
        self.text, self.answers, self.kept = "", [], False

    def __enter__(self) -> Lines:
        return self

    def __exit__(self, *exc: object) -> None: ...

    working = __call__ = lambda self: self  # `with term.working():`

    def drain(self) -> None: ...

    def keep(self) -> None:
        self.kept = True

    def queued(self) -> bool:
        return False

    def steers(self) -> list[str]:
        return []

    def width(self) -> int:
        return 100

    def write(self, rows: str = "", live: str = "") -> None:
        self.text += re.sub(r"\x1b\[[\d;]*m", "", rows)

    def ask(self, question: str, secret: bool = False) -> str:
        self.write(question)
        return self.answers.pop(0)


@pytest.fixture
def chat(monkeypatch):
    """`chat(script)` opens one; `chat.type(text)` returns what one input shows."""
    monkeypatch.setattr(_config, "_session", {})

    def open_chat(script="ok", *, ns=None, **options):
        model = script if hasattr(script, "stream") else fake(script)
        space = {"__name__": "__main__"} if ns is None else ns
        made = Chat(new_session(ns=space, model=model, **options), plain=True)
        made.term.__exit__()
        made.term = made.renderer.term = Lines()
        monkeypatch.setattr(_console, "_open", made)
        made.model_ = model

        def type_(text, *answers):
            made.term.text, made.term.answers, made.renderer.kind = "", list(answers), ""
            made._work(made.take, text)
            return made.term.text

        made.type = type_
        return made

    return open_chat


# ---------------------------------------------------------------- commands


def test_unknown_commands_name_the_closest(chat):
    c = chat()
    assert c.type("/hlep") == "  error: Unknown command /hlep. Did you mean /help? /help lists them.\n"
    assert "Did you mean" not in c.type("/zzzzzzzz")
    assert c.session.turns == 0 and c.term.kept is False


def test_help(chat):
    text = chat().type("/help")
    assert all(f"    /{name} " in text for name in _COMMANDS) and "ctrl-c" in text and "!code" in text
    assert chat().type("/help /mode").startswith("  /mode  Show or change the mode")
    assert "Unknown command /hlep. Did you mean /help? /help lists them.\n" in chat().type("/help hlep")


def test_a_long_help_stays_in_its_column(chat):
    c = chat()
    c.term.width = lambda: 60
    rows = c.type("/help compact-it-all") and c.type("/help").split("\n")
    at = next(n for n, row in enumerate(rows) if row.startswith("    /compact "))
    column = rows[at].index("Summarize")
    assert rows[at + 1][:column].isspace() and rows[at + 1][column] != " " and max(map(len, rows)) <= 60
    path = "/" + "long" * 20
    assert _table(c, {"file": path, "none": ""}) == f"  file  {path}\n  none  "  # not on a row of its own


@pytest.mark.parametrize("name", ["quit", "exit", "q"])
def test_quit(chat, name):
    c = chat()
    c.type(f"/{name}")
    assert c.left


def test_model(chat, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-key")
    c = chat()
    assert c.type("/model") == "  Model: fake/scripted\n"
    assert "error: " in c.type("/model nobody/none") and c.model() == "fake/scripted"
    text = c.type("/model openai/gpt-5.5")
    assert re.fullmatch(r"  Model: openai/\S+ \(from the next prompt\)\n", text), text
    assert c.model().startswith("openai/")


def test_a_hint_says_what_is_typed_in_the_chat(chat, monkeypatch):
    c = chat()
    assert "/sessions lists them." in c.type("/resume nothing-like-it")
    assert "!import pyptr; pyptr.models() lists them." in c.type("/model nosuch/x")

    def refused(text):
        raise SetupError("No.", hint='To allow it: pyptr.setup("a", ack=True)')  # more than the command takes

    monkeypatch.setattr(c, "prompt", refused)
    assert 'To allow it: !import pyptr; pyptr.setup("a", ack=True)' in c.type("go")
    c.session.ns["pyptr"] = sys.modules["pyptr"]
    assert "\n  !pyptr.models() lists them." in c.type("/model nosuch/x")


@pytest.mark.parametrize("text", ["exit", "quit", "exit()", "quit()", "!exit()"])
def test_a_word_that_leaves_python_is_no_prompt(chat, text):
    c = chat()
    assert c.type(text) == "  /quit leaves the chat\n" and not c.model_.requests and not c.left


def test_model_lists_what_a_program_on_this_computer_has(chat, monkeypatch):
    c = chat()
    c.model_.runs_tools = True
    listed = [ModelInfo("codex", "gpt-6", "GPT 6"), ModelInfo("codex", "gpt-6-mini", "GPT 6 mini")]
    monkeypatch.setattr("pyptr._providers.models", lambda name: listed)
    text = c.type("/model")
    assert text.startswith("  Model: fake/scripted\n\n") and "codex/gpt-6-mini  GPT 6 mini\n" in text

    def silent(name):
        raise ProviderError("codex does not answer")

    monkeypatch.setattr("pyptr._providers.models", silent)
    assert c.type("/model") == "  Model: fake/scripted\n"


def test_tools_and_plugins(chat):
    @_registry.tool
    def count_rows(path: str) -> int:
        """Count the rows of a file."""
        return 0

    text = chat(tools=["python", "count_rows"]).type("/tools")
    tools, members = " ".join(text.split()).split(" Members of peter: ")
    assert tools == "Tools: python, count_rows" and {"sh", "grep", "count_rows"} <= set(members.split(", "))
    folder = _config.home() / "plugins" / "lab" / "prompts"
    folder.mkdir(parents=True)
    (folder / "check.md").write_text("Check it.")
    assert " lab " in f" {chat().type('/plugins')} "


def test_mode_and_plan(chat):
    c = chat(["No plan yet.", PLAN])
    assert c.type("/mode") == "  Mode: auto\n"
    assert c.type("/mode x") == "  Unknown mode 'x': use plan, manual, edits, auto or yolo.\n"
    assert "Mode: edits" in c.type("/mode edits") and c.session.mode == "edits"
    assert "not a sandbox" in c.type("/mode yolo") and c.session.mode == "yolo"
    assert "Mode: plan" in c.type("/plan") and c.session.mode == "plan"
    assert "Carry out" not in c.type("what is there?")
    assert "Carry out the plan?" in c.type("/plan fit it", "keep") and c.session.turns == 2


@pytest.mark.parametrize(
    "opened, typed, mode",
    [
        ("auto", [], "auto"),
        ("manual", [], "manual"),
        ("auto", ["/mode manual", "/mode plan", "/plan"], "manual"),
        ("auto", ["/mode yolo", "/plan", "/clear", "/fork"], "yolo"),
        ("plan", [], "manual"),
    ],
)
@pytest.mark.parametrize("answer", ["y", "Yes "])
def test_yes_carries_a_plan_out_in_the_mode_before_it(chat, opened, typed, mode, answer):
    c = chat([PLAN, "It is fitted."], mode=opened)
    for text in typed:
        c.type(text)
    shown = c.type("/plan fit it", answer)
    assert f"    [y]es, in {mode} · [a]uto · [e]dits · " in shown and "It is fitted." in shown
    assert c.session.mode == mode and c.model_.requests[1].messages[-1].text.endswith("Go ahead.")


def test_yes_means_the_mode_that_was_chosen_for_the_plan_before(chat):
    c = chat([PLAN, python("import pyptr\npyptr.last().mode = 'plan'"), PLAN, "It is fitted."], mode="yolo")
    shown = c.type("/plan fit it", "m", "y", "y")
    assert shown.count("Carry out") == 2 and "[y]es, in manual ·" in shown and c.session.mode == "manual"


@pytest.mark.parametrize(
    "answer, mode",
    [("1", "yolo"), ("2", "auto"), ("3", "edits"), ("4", "manual"), ("5", "plan"), ("n", "plan"), ("No", "plan")],
)
def test_a_plan_is_answered_by_number_or_no(chat, answer, mode):
    c = chat([PLAN, "It is fitted."], mode="yolo")
    c.type("/plan fit it", answer)
    assert c.session.mode == mode and len(c.model_.requests) == (1 if mode == "plan" else 2)


def test_a_command_or_code_at_the_question_about_a_plan_is_done(chat):
    c = chat(PLAN)
    c.type("/plan fit it", "/mode manual")
    c.type("/plan fit it", "!z = 1")
    assert c.session.mode == "plan" and c.usual == "manual" and c.session.ns["z"] == 1
    assert len(c.model_.requests) == 2


def test_yes_to_a_plan_of_a_resumed_session_asks_about_each_change(chat):
    c = chat([PLAN, PLAN, "It is fitted."])
    c.type("/plan fit it", "keep")
    id = c.session.id
    c.type("/clear")
    c.type("/mode auto")
    c.type(f"/resume {id}")
    assert "[y]es, in manual ·" in c.type("fit it so", "y") and c.session.mode == "manual"


def test_permissions(chat):
    c = chat([python("import os\nos.remove('pyproject.toml')"), "ok"], mode="manual")
    assert "Added allow rule python(fn:os.remove)" in c.type("/permissions allow python(fn:os.remove)")
    assert "python(fn:os.remove)" in c.type("/permissions")
    assert "Allow python?" not in c.type("remove it") and c.session.status == "done"
    assert "Removed python(fn:os.remove)" in c.type("/permissions remove python(fn:os.remove)")
    c.type("/permissions allow write(./a.csv)")
    text = "  There is no rule write(a.csv) for this process.\n  allow write(./a.csv)  [session]\n"
    assert c.type("/permissions remove write(a.csv)") == text
    assert "Usage: /permissions" in c.type("/permissions grant x") and "Usage" in c.type("/permissions allow")
    assert "error: " in c.type("/permissions allow nonsense(")


def test_undo_and_redo(chat, isolated):
    space = {"__name__": "__main__", "x": [1]}
    write = {"name": "write", "args": {"path": "a.txt", "content": "a\n"}}
    c = chat([python("x.append(2)"), python("y = 3"), write, "First.", python("x.append(4)"), "Second."], ns=space)
    assert c.type("/undo") == "  Nothing to undo.\n" and c.type("/redo") == "  Nothing to redo.\n"
    c.type("one")
    c.type("two")
    assert space["x"] == [1, 2, 4]
    messages = list(c.session.messages)
    assert c.type("/undo") == "  Undone.\n  The prompt was: two\n"
    assert space["x"] == [1, 2] and c.session.turns == 1 and c.session.messages[-1].text == "First."
    assert "The prompt was: one" in c.type("/undo")
    assert space["x"] == [1] and "y" not in space and not c.session.messages and c.session.turns == 0
    assert not (isolated / "a.txt").exists()
    assert c.type("/redo") == c.type("/redo") == "  Done again.\n"
    assert space["x"] == [1, 2, 4] and space["y"] == 3 and (isolated / "a.txt").read_text() == "a\n"
    assert c.session.messages == messages and c.session.turns == 2
    assert c.type("/redo") == "  Nothing to redo.\n"
    assert c.type("again") and c.session.turns == 3


def test_undo_and_redo_are_in_the_file(chat):
    c = chat([python("x = 1"), "First.", python("y = 2"), "Second."])
    c.type("one")
    c.type("two")
    c.type("/undo")
    assert len(_store.resume(c.session.file).messages) == len(c.session.messages) == 4
    before = _store.usage(c.session)["requests"]
    c.type("/redo")
    again = _store.resume(c.session.file)
    assert [m.text for m in again.messages] == [m.text for m in c.session.messages] and again.turns == 2
    assert _store.usage(c.session)["requests"] == before


@pytest.mark.parametrize("undo", [["/undo"], ["/rewind", "2", "both"], ["/rewind", "2", "code"]])
def test_the_notebook_follows_undo_and_redo(chat, undo):
    def cells():
        book = json.loads(c.session.file.with_suffix(".ipynb").read_text())
        return ["".join(cell["source"]) for cell in book["cells"] if cell["cell_type"] == "code"]

    c = chat([python("x = 1"), "First.", python("y = 2"), "Second."])
    c.type("one")
    c.type("two")
    before = cells()
    assert "x = 1" in before and "y = 2" in before
    c.type(*undo)
    assert "x = 1" in cells() and "y = 2" not in cells()
    c.type("/redo")
    assert cells() == before and c.session.ns["y"] == 2
    c.type("/rewind", "2", "conversation")
    assert cells() == before and c.session.turns == 1


def test_nothing_to_undo_leaves_nothing_to_redo(chat):
    c = chat([python("x = 1"), "First.", python("y = 2"), "Second."])
    c.type("one")
    c.type("two")

    assert "Undone." in c.type("/rewind", "2", "code")
    assert "Nothing was undone." in c.type("/rewind", "2", "code")
    assert "Done again." in c.type("/redo") and c.type("/redo") == "  Nothing to redo.\n"
    assert "Undone" not in c.session.file.with_suffix(".ipynb").read_text()
    assert c.session.ns["y"] == 2


@pytest.mark.parametrize("name", ["a.ipynb", "a.py", "a.qmd"])
def test_an_undo_leaves_the_persons_own_code_in_the_recordings(chat, isolated, name):
    """It stays done. What it did with an object that is gone now fails, and the rest runs all the same."""
    record(name)
    c = chat([python("ic50 = 4.33"), "Fitted.", python("total = extra + 1"), "Added."])
    for typed in ("fit", "!extra = 41", "!round(ic50, 1)", "!1 / 0", "!# only a comment"):
        c.type(typed)
    files = [isolated / name, c.session.notebook]
    before = [file.read_text() for file in files]
    c.type("/undo")
    c.type("/redo")
    assert [file.read_text() for file in files] == before
    c.type("/undo")
    c.type("add")
    record(False)
    for n, file in enumerate(files):
        ns, script = {}, export(file, f"{n}.py")
        assert [row["action"] for row in replay(file, ns).rows] == ["skipped", "replayed"]
        assert (ns["extra"], ns["total"]) == (41, 42) and "ic50" not in ns, file
        exec(compile(script.read_text(), "script", "exec"), ns := {})
        assert (ns["extra"], ns["total"]) == (41, 42) and "ic50" not in ns, file


def test_the_persons_code_after_the_first_turn_was_undone_is_recorded(chat):
    c = chat([python("ic50 = 4.33"), "Fitted."])
    for typed in ("fit", "/undo", "!extra = 41"):
        c.type(typed)
    replay(c.session.notebook, ns := {})
    assert ns["extra"] == 41 and "ic50" not in ns
    c.type("/redo")
    replay(c.session.notebook, ns := {})
    assert (ns["extra"], ns["ic50"]) == (41, 4.33)


@pytest.mark.parametrize("typed", [["/undo", "!extra = 41"], ["!extra = 41", "/undo"]])
@pytest.mark.parametrize("prompts", [["fit"], ["fit", "two"]])
def test_the_persons_code_before_a_fork_is_replayed_with_the_fork(chat, prompts, typed):
    c = chat([*("Fine." for _ in prompts), python("total = extra + 1"), "Added."])
    for text in [*prompts, *typed, "/fork", "add"]:
        c.type(text)
    rows = replay(c.session.notebook, ns := {}).rows
    assert [row["action"] for row in rows] == ["replayed", "skipped", "replayed"][-len(prompts) - 1 :]
    assert (ns["extra"], ns["total"]) == (41, 42)


def test_a_stop_at_the_request_limit_says_what_to_type(chat, monkeypatch):
    monkeypatch.setitem(_config.DEFAULTS, "max_turns_console", 1)
    c = chat([python("x = 1"), "Done."])
    shown = " ".join(c.type("go").split())
    assert "To go on: type Go on. To allow more: max_turns=" in shown and "pyptr.last()" not in shown
    assert "Done." in c.type("Go on")


@pytest.mark.parametrize("typed", [["!d = ic50 * 2", "add"], ["add", "!d = ic50 * 2"], ["!d = ic50 * 2"]])
def test_the_persons_code_after_a_fork_is_replayed_after_the_first_session(chat, typed):
    c = chat([python("ic50 = 4.33"), "Fitted.", "Added."])
    for text in ["fit", "/fork", *typed]:
        c.type(text)
    replay(c.session.notebook, ns := {})
    assert (ns["ic50"], ns["d"]) == (4.33, 8.66)


@pytest.mark.parametrize("name", ["a.ipynb", "a.py", "a.qmd"])
def test_what_finished_of_the_persons_code_before_a_stop_is_recorded(chat, name):
    record(name)
    c = chat(["Fitted.", python("total = part + 1"), "Added."])
    for typed in ("fit", "!part = 7; raise KeyboardInterrupt", "add"):
        c.type(typed)
    record(False)
    for file in (name, c.session.notebook):
        replay(file, ns := {})
        assert (ns["part"], ns["total"]) == (7, 8)


@pytest.mark.parametrize("name", ["a.ipynb", "a.py", "a.qmd"])
def test_a_turn_is_undone_whatever_the_person_ran_in_it(chat, name):
    record(name)
    c = chat([python("x = 1"), python("x = 2"), "Done.", "Asked again."])
    c.type("fit")
    c.type("!extra = 41")
    c.session.rewind()  # the last call
    record(False)
    record(name)
    peter("fit", ns=(ns := {}))
    assert (ns["x"], ns["extra"]) == (1, 41)
    c.type("/undo")
    record(False)
    rows = replay(name, ns := {}, live=True, model=c.model_).rows
    assert [row["action"] for row in rows] == ["skipped"] and ns["extra"] == 41
    record(name)
    c.term.text = ""
    session = peter("fit", ns=(ns := {}))
    assert 'The recorded code for "fit" was undone, so nothing ran.' in " ".join(c.term.text.split())
    assert "x" not in ns and session.text == "" and session.turns == 0


def test_undo_leaves_code_that_was_kept_before(chat):
    c = chat([python("x = 1"), "First.", python("x = 2"), "Second.", python("y = 5"), "Third."])
    for prompt in ("one", "two"):
        c.type(prompt)
    c.type("/rewind", "2", "conversation")
    c.type("three")
    c.type("/undo")
    assert c.session.ns["x"] == 2 and "y" not in c.session.ns and c.session.turns == 1
    c.type("/undo")
    assert "x" not in c.session.ns
    c.type("/redo")
    c.type("/redo")
    assert c.session.ns["y"] == 5 and c.session.ns["x"] == 2 and c.session.turns == 2


def test_undo_says_that_a_large_object_was_only_sampled(chat):
    names = [f"n{i}" for i in range(3000)]
    c = chat([python("names = [n.upper() for n in names]"), "Done."], ns={"names": names})
    c.type("go")
    c.type("!names[1501] = 'FIXED'")
    row = f"object names: restored ({SAMPLED_TEXT})"
    assert " ".join(c.type("/undo").split()) == f"Undone. {row} The prompt was: go"
    assert c.session.ns["names"][1501] == "n1501"
    assert " ".join(c.type("/redo").split()) == f"Done again. {row}" and c.session.ns["names"][1501] == "FIXED"


def test_undo_waits_for_a_background_run(chat):
    go = threading.Event()
    c = chat(["First.", lambda request: go.wait(20) and "Second."])
    c.type("one")
    peter("two", session=c.session, background=True)
    said = [c.type("/undo"), c.type("/redo"), c.type("/rewind 0")]
    go.set()
    c.session.wait()
    assert all("is running" in text for text in said) and c.session.turns == 2 and len(c.session.messages) == 4


def test_undo_says_when_the_objects_stay(chat):
    c = chat([python("x = 1"), "First."])
    c.type("one")
    c.type("/fork")
    text = c.type("/undo")
    assert "Undone, in part:" in text and "an earlier process or session made these calls" in text
    assert c.session.ns["x"] == 1 and c.session.turns == 0


def test_redo_is_gone_after_the_next_run(chat):
    c = chat([python("x = 1"), "First.", python("y = 2"), "Second."])
    c.type("one")
    c.type("/undo")
    c.type("two")
    assert c.type("/redo") == "  Nothing to redo.\n"


def test_undo_asks_when_something_cannot_be_restored(chat, monkeypatch):
    c = chat([python("import os\nos.system('echo x > made.txt')\nz = 1"), "ok"], mode="yolo")
    c.type("one")
    lost = [{**point, "lost": ["object big (too large)"]} for point in c.session.checkpoints.list()]
    monkeypatch.setattr(c.session.checkpoints, "list", lambda: lost)
    text = c.type("/undo", "2")
    assert "Some items cannot be restored:\n    object big" in text and "Nothing was undone." in text
    assert c.session.turns == 1 and "Undone" in c.type("/undo", "1") and c.session.turns == 0


def test_retry(chat):
    c = chat(["First.", python("x = 2"), "Second.", "Third."], ns={"x": 1})
    assert c.type("/retry") == "  There is no answer to retry.\n"
    c.type("one")
    c.type("!k = 7")
    c.type("Look at\n  @x")
    c.type("!!own = 1")
    c.type("!j = 8")
    text = c.type("/retry")
    assert "Third." in text and "Undone" not in text and c.session.turns == 2
    sent = c.model_.requests[-1].messages[-1].text
    assert sent.endswith("Look at\n  @x") and "> k = 7" in sent and "> j = 8" in sent and "own = 1" not in sent
    assert c.session.ns["x"] == 1 and "Second." not in str(c.session.messages)
    c.type("!import os\nos.environ")
    assert "k = 7" not in str(c.session.state["ran"])


def test_retry_sends_what_belonged_to_the_prompt(chat):
    c = chat(["First.", "Second.", "Third.", "Fourth."])
    c.type("!k = 7")
    c.type("one")
    c.type("!j = 8")
    c.type("two")
    c.type("/undo")
    c.type("/retry")
    sent = c.model_.requests[-1].messages[-1].text
    assert sent.endswith("one") and "> k = 7" in sent and "> j = 8" not in sent
    peter("What is this?", session=c.session, images=[PNG])
    c.type("/retry")
    assert c.model_.requests[-1].messages[-1].content[-1] == Image(PNG) and c.session.turns == 2


def test_a_retry_that_fails_can_be_tried_again(chat):
    c = chat([RuntimeError("no"), "ok"], ns={"x": 1})
    c.type("!x = 2")
    assert "error: " in c.type("one") and c.session.status == "error"
    assert "ok" in c.type("/retry") and c.session.turns == 1
    assert "> x = 2" in c.model_.requests[-1].messages[-1].text


def test_checkpoints(chat):
    c = chat([python("x.append(2)\ny = 1"), {"name": "write", "args": {"path": "a.txt", "content": "a"}}, "ok"])
    c.session.ns["x"] = [1]
    assert c.type("/checkpoints") == "  None yet.\n"
    c.type("go")
    text = c.type("/checkpoints")
    assert re.search(r"  1  turn 1  x, y\n    2  turn 1  a.txt\n", text) and "/undo takes back" in text


def test_rewind(chat):
    c = chat([python("x = 1"), "First.", python("x = 2"), "Second.", python("x = 3"), "Third."])
    assert c.type("/rewind") == "  Nothing to rewind.\n"
    for prompt in ("one", "two", "three"):
        c.type(prompt)
    assert "from 0 to 2" in c.type("/rewind 3") and "from 0 to 2" in c.type("/rewind x")
    text = c.type("/rewind", "3", "never mind")
    assert "1  Before turn 1" in text and "3  Keep turns 1 to 2: two" in text and "Nothing was undone." in text
    c.type("/rewind", "3", "conversation")
    assert c.session.turns == 2 and c.session.ns["x"] == 3
    c.type("/redo")
    assert c.session.turns == 3
    c.type("/rewind", "3", "code")
    assert c.session.turns == 3 and c.session.ns["x"] == 2
    c.type("/redo")
    assert c.session.ns["x"] == 3
    c.type("/rewind 0")
    assert c.session.turns == 0 and "x" not in c.session.ns


def test_compact(chat):
    c = chat(["First.", "Second.", "A summary."])
    assert c.type("/compact") == "  There is nothing to compact yet.\n"
    c.type("one")
    c.type("two")
    assert "compact" in c.type("/compact")


def test_compact_makes_room(chat):
    c = chat(["word " * 24_000, "word " * 24_000, "Short.", "The numbers are 1 and 2.", "ok"])
    for prompt in ("one", "two", "three"):
        c.type(prompt)
    text = c.type("/compact keep the numbers")
    assert re.search(r"compacted · \d\d\.\dk to \d\.\dk tokens", text)
    assert "keep the numbers" in c.model_.requests[-1].messages[-1].text
    assert re.search(r"summary +\d+\n", text := c.type("/context")) and "context left" not in text
    assert re.search(r"context left +unknown", c.type("/status")) and "% context left" in c.type("four")


def test_compact_with_a_focus(chat, monkeypatch):
    c, kept = chat(), []
    c.type("one")
    monkeypatch.setattr(_session.Session, "compact", lambda self, focus=None: kept.append(focus))
    c.type("/compact keep the numbers")
    c.type("/compact")
    assert kept == ["keep the numbers", None]


def test_context(chat):
    c = chat([python("print('word ' * 400)"), "ok", "again"])
    assert c.type("/context") == "  No request yet.\n"
    c.type("one")
    c.type("two")
    rows = {k: int(v.replace(",", "")) for k, v in re.findall(r"^ +(\S.*?)  +([\d,]+)$", c.type("/context"), re.M)}
    assert {"system prompt", "tools", "environment", "prompts", "answers", "tool calls"} <= rows.keys()
    assert rows["tool results"] > 300 and rows["prompts"] < 30
    assert rows.pop("total (est.)") == sum(rows.values())
    assert "context left" in c.type("/context")


def test_env(chat):
    c = chat(ns={"fit": [1, 2], "fit_log": 3, "df": "x"})
    text = c.type("/env fit")
    assert "fit_log  int" in text and "df" not in text and "df" in c.type("/env")
    assert c.type("/env nothing") == "  (no objects)\n"


def test_status_and_usage(chat):
    c = chat()
    c.type("one")
    text = c.type("/status")
    assert (
        f"{c.session.id} (done, 1 turn)" in text and "99%" in text and str(c.session.file) in text.replace("\n  ", "")
    )
    assert re.fullmatch(r"    fake/scripted  1 request · tokens: \S+ input, \d+ output\S* .*\n", c.type("/usage"))


def test_usage_says_what_is_not_counted(chat):
    c = chat()
    c.session.usage.add(Usage(input=1000, output=5, cache_read=0, cache_write=0, provider="p", model="m"))
    text = " ".join(c.type("/usage").split())
    assert text == "p/m 1 request · tokens: 1k input, 5 output · unknown"  # one model is the total, and 0 says nothing
    c.session.usage.add(Usage(provider="p", model="other"))
    models, _, total = " ".join(c.type("/usage").split()).partition(" total ")
    assert "at least" not in models and "p/other 1 request · tokens: unknown input" in models
    assert total.startswith("2 requests · tokens: at least 1k input, at least 5 output")
    assert total.endswith("unknown · 1 request not counted")


def test_sessions_are_listed_in_the_time_of_the_persons_clock(chat, monkeypatch):
    row = {"id": "a", "updated": "2026-12-29T03:12:00Z", "turns": 1, "title": "One"}
    monkeypatch.setattr(_store, "sessions", lambda: [row])
    monkeypatch.setenv("TZ", "XYZ8")  # 8 hours behind UTC
    time.tzset()
    try:
        assert "a  2026-12-28 19:12  1 turn  One" in chat().type("/sessions")
    finally:
        monkeypatch.undo()
        time.tzset()


def test_sessions_resume_fork_clear(chat):
    c = chat(["First.", "Second.", "Third."], ns={"x": 1})
    assert c.type("/sessions") == "  No recorded sessions.\n" and "No other" in c.type("/resume")
    c.type("one")
    first = c.session
    assert first.id in c.type("/sessions")
    assert "New conversation. Your objects are kept." in c.type("/clear")
    assert c.session is not first and c.session.ns is first.ns and c.model() == "fake/scripted"
    c.type("two")
    second = c.session
    assert f"Resumed {first.id} (1 turn)" in c.type("/resume", "1") and c.session.id == first.id
    assert f"Resumed {second.id}" in c.type(f"/resume {second.id}")
    assert "error: " in c.type("/resume nothing-like-it") and c.session.id == second.id
    assert f"Forked {second.id} into " in c.type("/fork") and c.session.id != second.id
    assert len(c.session.messages) == len(second.messages)


def test_calls(chat):
    c = chat([python("print(1)\nprint(2)"), python("print(3)"), "ok"])
    assert c.type("/calls") == "  No tool call yet.\n" and "above 0" in c.type("/calls 0")
    c.type("go")
    assert "print(3)" in c.type("/calls") and "print(2)" not in c.type("/calls") and "print(2)" in c.type("/calls 2")


def test_doc_names_the_file_that_is_written(chat, isolated, monkeypatch):
    monkeypatch.setitem(_config.DEFAULTS, "record", True)
    c = chat(["ok"])

    def doc(args=""):
        return c.type(f"/doc {args}".strip()).replace("\n  ", "").strip()

    try:
        assert doc() == "Not recording."  # nothing is written before the first prompt
        assert re.fullmatch(r"Recording into .*a\.ipynb\.", doc("a.ipynb")) and doc() == doc("a.ipynb")
        assert doc("off") == "Not recording."
        c.type("go")
        own = f"Recording into {c.session.notebook}."
        assert c.session.notebook.exists() and doc() == own
        assert "a.ipynb" in doc("a.ipynb") and doc("off") == own and doc() == own
        assert "error: Cannot record in False." in c.type("/doc False")
    finally:
        record(False)


@pytest.mark.parametrize("mode, served", [("manual", "manual"), ("yolo", "auto")])
def test_other_agents_get_the_mode_of_the_chat(chat, monkeypatch, mode, served):
    given = []
    monkeypatch.setattr("pyptr._mcp.server.serve", lambda **options: given.append(options))
    c = chat(mode=mode)
    c.type("/mcp serve")
    assert given == [{"ns": c.session.ns, "mode": served}]


def test_goal_and_loop_use_the_session(chat, monkeypatch):
    calls = []
    monkeypatch.setattr("pyptr._loops.run_loop", lambda *args, **more: calls.append((args, more)))
    c = chat()
    assert "Usage: /goal <condition>." in c.type("/goal") and "Usage: /loop <prompt>." in c.type("/loop")
    c.type("/goal the tests pass")
    c.type("/loop tidy")
    assert [args for args, _ in calls] == [("goal", "the tests pass"), ("loop", "tidy")]
    assert calls[0][1]["until"] is None and calls[0][1]["options"]["session"] is c.session


def test_goal_with_a_judge(chat):
    verdict = '{"verdict": "met", "reason": "x is 3"}'
    c = chat([python("x = 3"), "Done.", verdict, verdict])
    text = c.type("/goal x is 3")
    assert c.session.ns["x"] == 3 and "Round 1 of 5" in text, text


def test_agents_that_work_in_the_session_are_served_at_the_prompt(chat, monkeypatch):
    from pyptr._mcp import server

    served, c = [], chat()
    monkeypatch.setattr(server, "drain", lambda: served.append(c.term.state))
    c._idle()
    assert not served
    monkeypatch.setattr(server, "_jobs", ["work"])
    c._idle()
    assert served == ["another agent works"]


def test_added_commands(chat):
    def greet(chat, args):
        """Say hello."""
        return f"Hello {args}, model {chat.model()}"

    _registry.command("greet", greet)
    _registry.command("ask-it", lambda chat, args: {"prompt": f"Look at {args}"}, help="Ask")
    with pytest.raises(ConfigError, match="its own command"):
        _registry.command("help", lambda chat, args: "mine")
    c = chat()
    assert c.type("/greet you") == "  Hello you, model fake/scripted\n"
    assert "/greet" in c.type("/help") and "greet" in names()
    assert "ok" in c.type("/ask-it df") and c.model_.requests[0].messages[-1].text.endswith("Look at df")


def test_a_command_that_ends_the_program_does_not_end_the_chat(chat):
    _registry.command("cli", lambda chat, args: sys.exit("usage: [red]\x1b[31m"))
    assert chat().type("/cli") == "  error: usage: [red]<U+001B>[31m\n"


def test_setup_asks_in_the_chat(chat, monkeypatch):
    c = chat()
    text = c.type("/setup nobody")
    assert "nobody" in text
    c.session.route = None
    monkeypatch.setattr("pyptr._providers.resolve", _no_model)
    monkeypatch.setattr("pyptr._setup.setup", lambda what=None, ask=None: ask.text("Which?") and _Ready())
    assert "Which?" in c.type("hello", "this one")


def _no_model(ref):
    raise SetupError("No model is set up.")


class _Ready:
    message = "Not finished."

    def __bool__(self) -> bool:
        return False


# ---------------------------------------------------------------- the person's own code


def test_code_runs_and_the_next_prompt_tells(chat):
    c = chat(ns={"x": 20})
    assert c.type("!y = x + 1\ny * 2") == "    42\n"
    assert c.session.ns["y"] == 21 and c.type("!!z = 'mine'\nz") == "    'mine'\n"
    c.type("go on")
    text = c.model_.requests[0].messages[-1].text
    assert "> y = x + 1\n  y * 2\n#> 42" in text and "mine" not in text
    c.type("again")
    assert "y * 2" not in c.model_.requests[1].messages[-1].text


@pytest.mark.parametrize("command", ["/fork", "/clear", "/resume {}"])
@pytest.mark.parametrize("begun", [False, True])
def test_code_goes_along_to_another_session(chat, command, begun):
    c = chat()
    c.type("earlier")
    other = c.session.id
    c.type("/clear")
    if begun:
        c.type("hello")
    c.type("!a = 5")
    c.type(command.format(other))
    c.type("go on")
    assert "> a = 5" in c.model_.requests[-1].messages[-1].text
    c.type("again")
    assert "> a = 5" not in c.model_.requests[-1].messages[-1].text
    entries = map(_json, c.session.file.read_text().splitlines())
    kept = [entry["turn"] for entry in entries if entry["type"] == "code"]
    assert kept == ([] if begun else [c.session.turns - 2])


def test_a_secret_in_the_persons_code_stays_here(chat):
    register_secret("DEMO", "hunter4-hunter4")
    c = chat()
    c.type("!print('hunter4-hunter4')")
    c.type("go on")
    sent = c.model_.requests[0].messages[-1].text
    assert "#> " in sent and "hunter4" not in sent and "hunter4" not in c.session.file.read_text()


def test_errors_of_the_persons_code(chat):
    c = chat()
    assert "ZeroDivisionError: division by zero\n" in c.type("!1 / 0") and "SyntaxError" in c.type("!def f(:")
    assert "NameError" in c.type("```\nnope\n```")


def test_no_code_is_no_code(chat):
    c = chat()
    assert c.type("!") == c.type("!! ") == c.type("```\n```") == c.type('""""""') == ""
    assert "ran" not in c.session.state and c.session.turns == 0


def test_threads_that_print(chat):
    code = """import threading
def rows(n):
    for i in range(200): print('row', n, i)
threads = [threading.Thread(target=rows, args=(n,)) for n in range(8)]
[t.start() for t in threads]; [t.join() for t in threads];"""
    text = chat().type("!" + code)
    assert text.count("row") == 1600


def test_a_thread_prints_after_the_one_before_it():
    inside, go, shown = threading.Event(), threading.Event(), []

    def write(rows: str, live: str) -> None:
        inside.set()
        go.wait(10)
        shown.append((rows, live))

    printed = Printed(write)
    first, second = (threading.Thread(target=printed.add, args=(text,)) for text in ("a", "b\n"))
    first.start()
    assert inside.wait(10)
    inside.clear()
    second.start()
    assert not inside.wait(0.2)  # it waits: the row in progress is not its own yet
    go.set()
    first.join()
    second.join()
    assert shown == [("", "    a"), ("    ab\n", "")]


def test_a_colored_progress_bar_keeps_its_last_state():
    seen = []
    rows = Printed(lambda done, live: seen.append((done, live)))
    for n in (1, 2):
        rows.add(f"\x1b[32m{n} of 2\r\x1b[0m")
    assert seen == [("", "    1 of 2"), ("", "    2 of 2")]
    rows.add("\n\r\n")
    rows.end()
    assert seen[2:] == [("    2 of 2\n\n", "")]


def test_what_other_code_writes(isolated):
    register_secret("DEMO", "hunter5-hunter5")
    term, before = Lines(), len(os.listdir("/dev/fd"))
    term.live, seen = "", []
    write = term.write

    def keep(rows: str = "", live: str = "") -> None:
        write(rows)
        term.live = live

    term.write = keep
    with captured(term):
        for piece in (b"abc", b"def\n", b"hunter5-hunter5\n"):
            os.write(1, piece)
            term.drain()
            seen.append(term.live)
        term.live = "mine"
        os.system("echo a child")
        term.drain()
    assert seen == ["    abc", "", ""] and term.live == "mine"
    assert term.text.startswith("    abcdef\n") and "    a child\n" in term.text and "hunter5" not in term.text
    assert len(os.listdir("/dev/fd")) == before


def test_a_lot_of_output_is_cut_for_the_model(chat):
    c = chat()
    for n in range(12):
        c.type(f"!first_{n} = 1\nprint('word ' * 200)")
    c.type("go")
    text = c.model_.requests[0].messages[-1].text
    assert "> first_11" in text and "> first_3 " not in text and "earlier omitted)" in text


def test_the_persons_code_is_recorded(chat):
    c = chat()
    c.type("!a = 1")
    assert c.session.file is None or not c.session.file.exists()
    c.type("go")
    c.type("!b = 2")
    entries = [entry for entry in map(_json, c.session.file.read_text().splitlines()) if entry["type"] == "code"]
    assert [(entry["code"], entry["by"]) for entry in entries] == [("a = 1", "user"), ("b = 2", "user")]
    assert not c.session.objects


def _json(line: str) -> dict:
    import json

    return json.loads(line)


# ---------------------------------------------------------------- names in a prompt


def test_mentions(chat, isolated):
    pd = pytest.importorskip("pandas")
    (isolated / "notes.md").write_text("x" * 100)
    (isolated / "data").mkdir()
    c = chat(ns={"df": pd.DataFrame({"a": [1, 2]}), "notes": 3})
    text = c.type('look at @notes.md, @data/ and @df.a or @"no file.csv"')
    assert "  @ notes.md (100 B)\n  @ data/ (folder)\n  @ df (DataFrame, 2 x 1)\n" in text
    assert "  @ no file.csv not found, sent as text\n" in text
    sent = c.model_.requests[0].messages[-1].text
    assert '<attached name="df">' in sent and "xxxx" not in sent and "look at @notes.md" in sent


def test_a_skill_is_named(chat, isolated, monkeypatch):
    monkeypatch.setattr("pyptr._console.chat.skills", lambda: ["plots"])
    c = chat()
    assert "  $ plots (skill)\n" in c.type("use $plots, not $nothing")
    assert "skill:plots/SKILL.md" in c.model_.requests[0].messages[-1].text
    c.type("go on")
    assert "skill:plots" not in c.model_.requests[1].messages[-1].text


# ---------------------------------------------------------------- completion


@pytest.mark.parametrize(
    "text, found",
    [
        ("plain words", None),
        ("a/b", None),
        ("me@home", None),
        ("/he", ("/", "he")),
        ("/help me", None),
        ("see @no", ("@", "no")),
        ("$pl", ("$", "pl")),
        ("x peter.re", ("peter.", "peter.re")),
        ("!len(fi", ("!", "fi")),
        ("!x = ", ("!", "")),
    ],
)
def test_triggers(text, found):
    assert triggered(text) == found


def test_the_lists_of_the_chat_are_short(chat, monkeypatch):
    from pyptr._mcp.namespace import Listing

    rows = Listing([{"name": "plots", "description": "Make [red]plots[/red]\n" + "word " * 40, "path": "/a/b"}])
    rows.footer = "left out: x"
    monkeypatch.setattr("pyptr._skills.skills", lambda: rows)
    text = chat().type("/skills")
    assert re.fullmatch(r"    plots  Make \[red\]plots\[/red\] word .*…\n  left out: x\n", text) and len(text) < 110
    monkeypatch.setattr("pyptr._team.agents", Listing)
    assert chat().type("/agents") == "  None.\n"


def test_the_first_rows(chat, monkeypatch):
    hidden = {"In": [""], "Out": {}, "get_ipython": print, "exit": object(), "quit": object()}
    monkeypatch.setattr("pyptr._workspace.shell", lambda: SimpleNamespace(user_ns_hidden=hidden))
    c = chat(ns={**hidden, "peter": peter, "_x": 1, "re": re, "fitted": 1})
    c._welcome()
    assert "  objects: fitted\n" in c.term.text


def test_completions(isolated):
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    (isolated / "a b\x1b.txt").touch()
    (isolated / ".hidden").touch()
    (isolated / "fig").mkdir()
    completer = TriggerCompleter(lambda: {"fit": "text", "_own": 1}, lambda: ["help", "model"], lambda: ["plots"])

    def offered(text: str) -> list[str]:
        return [c.text for c in completer.get_completions(Document(text), CompleteEvent())]

    assert offered("/he") == ["help"] and offered("$") == ["plots"] and offered("words fi") == []
    assert offered("@fi") == ["fit", "fig/"] and offered("!fi") == ["fit"]
    assert "fit.upper" in offered("!fit.up") and "@fit.upper"[1:] in offered("@fit.up")
    assert ".hidden" not in offered("@") and ".hidden" in offered("@.") and "_own" not in offered("@")
    assert "peter.read" in offered("peter.re") and offered("@nowhere/x") == []


def test_a_file_name_with_a_space_is_completed_in_quotes(isolated):
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    (isolated / "my data.csv").touch()
    (isolated / "数据.csv").touch()
    completer = TriggerCompleter(dict, list, list)
    found = [c.text for word in ("@my", "@数") for c in completer.get_completions(Document(word), CompleteEvent())]
    assert found == ['"my data.csv"', "数据.csv"]
    assert mentions(f"@{found[0]} @{found[1]}") == [("@", "my data.csv"), ("@", "数据.csv")]


# ---------------------------------------------------------------- imports


def test_the_package_is_light():
    import subprocess

    code = "import sys, pyptr._console; print([m for m in ('rich', 'prompt_toolkit', 'asyncio', 'httpx2') if m in sys.modules])"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout == "[]\n"
