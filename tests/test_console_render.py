"""What the chat shows: pure functions, and the events of real runs written to a scripted terminal."""

from __future__ import annotations

import contextvars
import io
import os
import random
import re
import tempfile
import threading
from pathlib import Path

import pytest
from rich.cells import cell_len
from rich.text import Text as Rich

from pyptr import _config, _console, _evaluate, _redact, _ui
from pyptr._console import markdown as _markdown
from pyptr._console.grammar import approval, choices, clock, elapsed, mentions, more, parse
from pyptr._console.markdown import MarkdownStream, inline, render
from pyptr._console.plain import Boxed, Inline
from pyptr._console.render import Call, Renderer, call_rows, context_left, save_images, spent, status_row
from pyptr._errors import PyptrError
from pyptr._gateway import peter
from pyptr._providers.fake import fake
from pyptr._session import new_session
from pyptr._team import parallel
from pyptr._types import (
    Answer,
    Approval,
    Changes,
    Delta,
    EvalResult,
    Event,
    Image,
    Message,
    ModelInfo,
    Question,
    Text,
    Thinking,
    ToolCall,
    ToolResult,
    Usage,
)
from pyptr._ui import safe

os.environ["MPLCONFIGDIR"] = os.path.join(tempfile.gettempdir(), "pyptr-tests-matplotlib")  # its font cache is slow


@pytest.fixture(autouse=True)
def no_rules(monkeypatch):
    """Rules that a test allows for the session are gone after it."""
    monkeypatch.setattr(_config, "_session", {})


def plain(text: str) -> str:
    return re.sub(r"\x1b\[[\d;]*m", "", text)


class Terminal:
    """Keeps what is written, and answers from a list."""

    state = spent = receipt = live = ""
    interrupted = False

    def __init__(self, *answers: str) -> None:
        self.answers, self.text, self.lives, self.sent = list(answers), "", [], []

    def drain(self) -> None: ...

    def write(self, rows: str = "", live: str = "") -> None:
        self.text += plain(rows)
        self.lives.append(plain(live))

    def width(self) -> int:
        return 100

    def steers(self) -> list[str]:
        sent, self.sent = self.sent, []
        return sent

    def ask(self, question: str, secret: bool = False) -> str:
        answer = self.answers.pop(0)
        self.write(f"{question}  > {'***' if secret else answer}\n")
        return answer


class Loud(Renderer):
    """The kernel drops an error of a front end. Here it is kept."""

    def __init__(self, term: Terminal) -> None:
        super().__init__(term)
        self.errors: list[BaseException] = []

    def emit(self, event: Event) -> None:
        try:
            super().emit(event)
        except Exception as error:
            self.errors.append(error)


@pytest.fixture
def show(monkeypatch):
    """Runs a script and returns the terminal."""

    def run(script, *answers, term=None, **options):
        term = term or Terminal(*answers)
        ui = Loud(term)
        monkeypatch.setattr(_ui, "FRONTENDS", [lambda session: ui])
        try:
            term.session = peter("go", model=script if hasattr(script, "stream") else fake(script), **options)
        except PyptrError as error:
            term.session = error.session
        assert not ui.errors, ui.errors
        term.ui = ui
        return term

    return run


def python(code: str) -> dict:
    return {"name": "python", "args": {"code": code}}


# ---------------------------------------------------------------- what typed text means


@pytest.mark.parametrize(
    "text, kind, body, args",
    [
        ("fit a model", "prompt", "fit a model", ""),
        ("!x = 1", "code", "x = 1", ""),
        ("!!x = 1", "own", "x = 1", ""),
        ("! x", "code", "x", ""),
        ("```python\nx = 1\n```", "code", "x = 1", ""),
        ("```\n  x = 1\n  y\n```", "code", "x = 1\ny", ""),
        ("```py x\n```", "prompt", "```py x\n```", ""),
        ("````\ns = '''\n```\n'''\n````\n\n", "code", "s = '''\n```\n'''", ""),
        ("```py\nx = 1/0\n```\nWhy?", "prompt", "```py\nx = 1/0\n```\nWhy?", ""),
        ("```sql\nselect 1\n```", "prompt", "```sql\nselect 1\n```", ""),
        ('"""two\nlines"""', "prompt", "two\nlines", ""),
        ("/model opus", "command", "model", "opus"),
        ("/goal  a\nb ", "command", "goal", "a\nb"),
        ("/coach:run x", "command", "coach:run", "x"),
        ("/Users/me/data.csv is wrong", "prompt", "/Users/me/data.csv is wrong", ""),
        ("/ what", "prompt", "/ what", ""),
    ],
)
def test_parse(text, kind, body, args):
    assert parse(text) == (kind, body, args)


@pytest.mark.parametrize(
    "text, waits",
    [
        ("hello", False),
        ("hello \\", True),
        ("!for i in x:", True),
        ("!for i in x:\n    print(i)", True),
        ("!for i in x:\n    print(i)\n", False),
        ("!x = (1,", True),
        ("!x = 1", False),
        ("!1 +* 2", False),
        ("!%timeit x", False),
        ("!'\\d'", False),
        ("!x\0", False),
        ("```", True),
        ("```\nx", True),
        ("```\nx\n```", False),
        ("````\n```\n", True),
        ("````\n```\nx", True),
        ("```\nx\n```\nWhy does this fail?", False),
        ("```\nx\n```\n", False),
        ('"""a', True),
        ('"""a"""', False),
        ('"""', True),
    ],
)
def test_more_lines_are_wanted_when_the_input_is_not_complete(text, waits):
    assert (more(text) is not None) == waits
    assert more("a\\") == "a\n"


def test_mentions():
    text = 'read @notes.md. and @"my file.csv", @df (@df) $plots, me@home.org, @pytest.fixture and $5 @~/x/ a$b'
    assert mentions(text) == [
        ("@", "notes.md"),
        ("@", "my file.csv"),
        ("@", "df"),
        ("$", "plots"),
        ("@", "pytest.fixture"),
        ("@", "~/x/"),
    ]


def test_an_approval_is_only_a_clear_answer():
    assert approval("Y", "r") == approval("yes ", None) == Answer(True)
    assert approval("a", "r") == Answer(True, "session") and approval("p", "r") == Answer(True, "always")
    assert approval("a", None) is approval("p", None) is None
    assert approval("n", None) == approval("No.", None) == Answer(False)
    assert approval("n, use a copy", None) == approval("no use a copy", "r") == Answer(False, text="use a copy")
    for text in ("", "maybe", "1", "yesterday", "nothing", "sure", "y y"):
        assert approval(text, "r") is None


def test_choices():
    options = ["mean", "median", "mode", "a, b"]
    assert [choices(x, options) for x in ("2", "MEAN", "med", "m", "9", "none of them", "a, b", "")] == [
        "median",
        "mean",
        "median",
        "m",
        "9",
        "none of them",
        "a, b",
        "",
    ]
    assert choices("1, mod", options, multi=True) == "mean, mode"
    assert choices("1, other", options, multi=True) == "1, other"


@pytest.mark.parametrize("word", ["y", "Yes", "n", "no", "ok", "none"])
def test_an_answer_by_itself_is_not_the_start_of_an_option(word):
    options = [f"{word.lower()}rmalize them first", "Drop them"]
    assert choices(word, options) == word and choices(f"2, {word}", options, multi=True) == f"2, {word}"
    assert choices(word, [word.upper(), *options]) == word.upper()


def test_times():
    assert [clock(4.9), clock(65), elapsed(0.04), elapsed(3.14), elapsed(59.96)] == [
        "4s",
        "1m 05s",
        "0.0 s",
        "3.1 s",
        "1m 00s",
    ]


# ---------------------------------------------------------------- Markdown

ANSWER = """# What I found

This **sentence** has a `name`, a [link](https://x.org) and *more*, and it goes on until it has to be wrapped.

- 中文 and emoji 🎉
  - inner
2. second

> said

| a | b |
|---|:-:|
| 1 | **2** |

```python
def mean(x):

    return "a"  # 1
```
---
[red]not markup[/red] %s {x}
"""


def stream(text: str, pieces: list[str] | None = None, width: int = 60) -> str:
    markdown = MarkdownStream(lambda: width)
    return "".join(map(markdown.feed, pieces or [text])) + markdown.finish()


def test_markdown():
    rows = plain(stream(ANSWER)).split("\n")
    for row in (
        "  What I found",
        "  This sentence has a name, a link (https://x.org) and more,",
        "  • 中文 and emoji 🎉",
        "    ◦ inner",
        "  2. second",
        "    said",
        "  a  b",
        "  1  2",
        "  def mean(x):",
        '      return "a"  # 1',
        "  ───",
        "  [red]not markup[/red] %s {x}",
    ):
        assert row in rows, rows


def test_the_rows_do_not_depend_on_the_pieces():
    chance = random.Random(1)
    whole = stream(ANSWER.replace("\n", "\r\n"))
    for _ in range(30):
        cuts = sorted(chance.sample(range(len(ANSWER)), 20))
        text = [ANSWER[a:b] for a, b in zip([0, *cuts], [*cuts, len(ANSWER)], strict=True)]
        assert stream("", text) == whole
    assert stream("", list(ANSWER)) == whole


def test_the_line_in_progress_is_shown():
    markdown = MarkdownStream(lambda: 60)
    assert markdown.feed("one\ntwo **thr") == "  one\n"
    assert plain(markdown.live) == "  two **thr"
    assert not markdown.feed("ee**") and plain(markdown.live) == "  two three"
    markdown.feed("\n| a")
    assert plain(markdown.live) == "  | a"


def test_long_code_is_not_highlighted_again_and_again(monkeypatch):
    highlighted = []
    monkeypatch.setattr(_markdown, "code", lambda text, *more: highlighted.append(text.count("\n") + 1) or Rich(text))
    markdown = MarkdownStream(lambda: 60)
    markdown.feed("```python\n")
    for n in range(300):
        markdown.feed(f"x{n} = {n}\n")
    assert len(highlighted) == 300 and max(highlighted) <= 61  # one line, and those that its colours depend on


@pytest.mark.parametrize(("term", "blue"), [("xterm-256color", "a"), ("xterm", "b"), ("screen", "c")])
def test_colours_are_the_same_in_a_terminal_that_does_not_name_its_256(monkeypatch, term, blue):
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", term)
    # GOLD and DIM but for the last digit: rich keeps the codes that a style was first written with.
    gold, dim = _markdown.GOLD[:-1] + blue, _markdown.DIM[:-1] + blue
    assert render(Rich("▌", gold)) == "  \x1b[38;5;179m▌\x1b[0m\n"
    assert render(Rich("dim", dim)) == "  \x1b[38;5;244mdim\x1b[0m\n"


def test_the_columns_of_a_table_are_aligned_as_marked():
    table = "| name | n | mid |\n|:---|---:|:-:|\n| a | 1 | x |\n| bb | 1000 | y |\n| - | - | - |\n"
    rows = "  name     n  mid\n  a        1   x\n  bb    1000   y\n  -        -   -\n"  # the last one is data
    assert plain(stream(table)) == rows


def test_a_long_word_in_a_table_is_whole():
    rows = plain(stream(f"| a | b |\n|---|---|\n| x | {'w' * 80} |\n", width=40))
    assert rows.count("w") == 80 and all(len(row) <= 42 for row in rows.split("\n"))


def test_paths_stay_whole_and_words_wrap():
    path = "/a" * 60 + "/x.ipynb"
    text = plain(render(Rich(f"notebook  {path}\n" + "word " * 30 + "\n" + "数据" * 40), 50))
    assert f"  notebook  {path}\n" in text and text.count("word") == 30
    assert all(len(row) <= 50 for row in text.split("\n") if "word" in row)
    assert all(cell_len(row) <= 50 for row in text.split("\n") if "数" in row)
    assert plain(stream(f"See {path} now")) == f"  See {path} now\n"
    markdown = MarkdownStream(lambda: 50)
    markdown.feed(path)
    assert all(len(row) <= 50 for row in plain(markdown.live).split("\n"))


def test_rows_are_text_in_a_kernel_too(monkeypatch):
    monkeypatch.setattr("rich.console._is_jupyter", lambda: True)
    assert plain(render(Rich("a row"), 40)) == "  a row\n"


def test_no_text_is_lost_in_a_dumb_terminal(monkeypatch):
    monkeypatch.setenv("TERM", "dumb")
    path = "/" + "b" * 120
    assert render(Rich(f"rm {path} end"), 100) == f"  rm {path} end\n"


def test_text_cannot_drive_the_terminal():
    assert safe("a\x1b[31m\x07\x9b\u202e\ud800\r\nb\tc") == "a<U+001B>[31m<U+0007><U+009B><U+202E><U+D800>\nb\tc"
    assert safe("👩\u200d🔬 é") == "👩\u200d🔬 é"
    assert "\x1b[31m" not in stream("a\x1b[31mb") and "\x1b]" not in stream("```\n\x1b]0;x\x07\n```\n")
    assert inline("[bold]x[/bold]").plain == "[bold]x[/bold]"


def test_long_lines_of_code_are_whole_and_drawn_short():
    line = "x = [" + ", ".join(map(str, range(90))) + "]\t# 数据"
    markdown = MarkdownStream(lambda: 60)
    markdown.feed("```python\n" + line)
    assert len(plain(markdown.live)) <= 60 and "\n" not in markdown.live
    assert line[:-6] in (row := plain(markdown.feed("\n"))) and row.endswith("# 数据\n")
    assert plain(call_rows(Call("python", {"code": line}), 60, whole=True)).count(", 89]") == 1
    markdown = MarkdownStream(lambda: 60)
    markdown.feed("| a | " + "b" * 90 + "|\n| c")
    assert [len(row) <= 60 for row in plain(markdown.live).split("\n")] == [True, True]


@pytest.mark.parametrize(
    "text, bold",
    [
        ("```print(1)``` is code\n**b**", True),
        ("```\n```python\n**b**", False),
        ("```\n**b**\n```\n**b**", True),
        ("~~~\n```\n~~~\n**b**", True),
        ("````\n```\n**b**", False),
        ("```\nx\n`````\n**b**", True),
    ],
)
def test_fences(text, bold):
    assert plain(stream(text)).endswith("  b\n" if bold else "  **b**\n")


def test_hostile_text_is_quick():
    for text in (
        "[" * 20_000,
        "*a " * 5_000,
        "- " * 5_000 + "x",
        "|" * 5_000,
        "```\na" + " " * 50_000 + "b",
        "`" * 5_001,
    ):
        assert stream(text) and stream("", [text[:7], text[7:]])


def test_the_tags_of_a_plan_are_not_shown():
    assert plain(stream("Look:\n<proposed_plan>\n1. Fit\n</proposed_plan>")) == "  Look:\n  1. Fit\n"


# ---------------------------------------------------------------- calls


def test_a_call_is_one_row_with_its_outcome_and_time():
    changes = Changes(added=["fit"], modified=["df"], removed=["a", "b", "c", "d", "e"])
    value = EvalResult("ok", "".join(f"line {n}\n" for n in range(9)), changes=changes)
    call = Call("python", {"code": "\nfit = ols(df)\nfit"}, result=ToolResult(value=value), seconds=3.14)
    rows = plain(call_rows(call, 100)).split("\n")
    assert rows[0] == "  ▎ python  fit = ols(df)  (+1 more line) · + fit  ~ df  - a, b, c, d and 1 more · 3.1 s"
    assert rows[1:] == [*(f"    line {n}" for n in range(5)), "    (+4 more lines · ctrl-o shows all)", ""]
    whole = plain(call_rows(call, 100, whole=True))
    assert "    fit\n" in whole and "    line 8\n" in whole and "ctrl-o" not in whole


def test_a_stopped_call_is_not_shown_as_failed():
    stopped = ToolResult.of("The call was not executed.", is_error=True, status="interrupt")
    rows = plain(call_rows(Call("slow", preview="1", result=stopped, seconds=1), 80))
    assert rows == "  ▎ slow  1 · stopped · 1.0 s\n    The call was not executed.\n"
    code = ToolResult(is_error=True, value=EvalResult("interrupt"), details={"status": "interrupt"})
    assert "· stopped ·" in plain(call_rows(Call("python", {"code": "f()"}, result=code), 80))
    failed = ToolResult.of("ValueError: x", is_error=True)
    assert "· failed ·" in plain(call_rows(Call("slow", preview="1", result=failed), 80))


def test_the_number_of_lines_left_out_is_whole_or_not_there():
    code = "x = np.log10(cells.dose)\ny = 1\nz = 2"
    call = Call("python", {"code": code}, result=ToolResult(value=EvalResult("ok", "")))
    assert plain(call_rows(call, 61)) == "  ▎ python  x = np.log10(cells.dose)  (+2 more lines) · 0.0 s\n"
    assert plain(call_rows(call, 60)) == "  ▎ python  x = np.log10(cells.dose) · 0.0 s\n"


def test_a_narrow_terminal_keeps_the_outcome():
    call = Call(
        "python", {"code": "x = " + "1 + " * 50 + "1"}, result=ToolResult(value=EvalResult("ok", "")), seconds=1
    )
    wide = plain(call_rows(call, 300))
    assert wide.count("\n") == 1 and len(wide) <= 103 and wide.endswith("… · 1.0 s\n")
    row = plain(call_rows(call, 40))
    assert row.count("\n") == 1 and len(row) <= 41 and row.endswith("… · 1.0 s\n")


def test_output_with_tabs_is_one_row_for_each_line():
    table = "\n".join("\t".join(f"value{n}" for n in range(13)) for _ in range(3))
    call = Call("python", {"code": "print(table)"}, result=ToolResult(value=EvalResult("ok", table)))
    rows = plain(call_rows(call, 80)).split("\n")[1:-1]
    assert len(rows) == 3 and all(row.startswith("    value0  value1  ") and row.endswith("…") for row in rows)
    assert max(map(cell_len, rows)) <= 80


def test_diffs_sizes_and_server_names():
    diff = "--- a/x\n+++ b/x\n@@ -1,2 +1,3 @@\n a\n-b\n+c\n+d\n"
    rows = plain(call_rows(Call("edit", preview="x.py", result=ToolResult(details={"diff": diff})), 80))
    assert rows == "  ▎ edit  x.py · +2 -1 · 0.0 s\n    @@ -1,2 +1,3 @@\n     a\n    -b\n    +c\n    +d\n"
    rows = plain(call_rows(Call("write", preview="x.csv", result=ToolResult(details={"bytes": 12345})), 80))
    assert rows == "  ▎ write  x.csv · 12,345 bytes · 0.0 s\n"
    assert plain(call_rows(Call("mcp__github__list", preview="q"), 80)).startswith("  ▎ github/list  q")


def test_a_line_that_looks_like_the_head_of_a_diff_is_shown():
    details = {"diff": "--- a/x.sql\n+++ b/x.sql\n@@ -1 +1 @@\n--- drop it\n+++ y\n"}
    text = plain(call_rows(Call("edit", preview="x.sql", result=ToolResult(details=details)), 80))
    assert "+1 -1" in text and "    --- drop it\n    +++ y\n" in text and "a/x.sql" not in text
    term = Terminal("n")
    Renderer(term).approve(Approval("edit", "write x.sql", "because", "--- drop it\n+x", 2, None))
    assert "--- drop it\n" in term.text


def test_status_says_what_is_unknown():
    known, unknown = Usage(input=1000, output=200, cost=0.0042), Usage(input=1000, output=200)
    assert status_row("done", "m", [known], 0.824) == "done · m · 1 request · 1.2k tokens · $0.0042 · 82% context left"
    assert spent([known, unknown]) == "2.4k tokens · at least $0.0042"
    assert spent([known, Usage()]) == "at least 1.2k tokens · at least $0.0042 · 1 request not counted"
    assert spent([unknown]) == "1.2k tokens · unknown cost"
    assert spent([Usage(input=1, output=1, cost=0.0)]) == "2 tokens"
    assert spent([Usage()]) == "unknown tokens · unknown cost"
    assert status_row("aborted", "m", []) == "stopped · the session is kept · m"
    assert status_row("aborted", "m", [], single=True) == "stopped · pyptr.last() has the session · m"
    assert status_row("max_turns", "m", []) == "max turns · m"


# ---------------------------------------------------------------- the events of a run


def test_a_run(show):
    term = show([["I will see.", python("x = 1\nprint('hi')")], "**All** good"])
    assert re.sub(r"\d+\.\d s|[\d.]+k", "#", term.text) == (
        "  I will see.\n\n"
        "  ▎ python  x = 1  (+1 more line) · + x · #\n    hi\n\n"
        "  All good\n\n"
        "  done · fake/scripted · 2 requests · # tokens · 99% context left\n"
    )
    assert any("▎ python" in live and "    hi" in live for live in term.lives)
    assert not term.lives[-1]


def test_nothing_of_a_run_is_markup_or_an_escape_code(show):
    term = show([python("print('[red]x[/red] \\x1b[31mred\\x1b[0m \\x1b]0;t\\x07 %s {y}')"), "[bold]y[/bold]"])
    assert "[red]x[/red]" in term.text and "%s {y}" in term.text and "[bold]y[/bold]" in term.text
    assert "\x1b" not in term.text and "\x07" not in term.text


def test_secrets_are_not_shown(show):
    _redact.register_secret("DEMO", "hunter2-hunter2")
    code = "k = 'hunter2-hunter2'\nprint(k)\nopen('k.txt', 'w').write(k)\nraise ValueError(k)"
    term = show([python(code), "done"], "?", "y", mode="manual")
    assert "hunter2" not in term.text + "".join(term.lives) + plain(term.ui.whole(9))
    assert "print(k)" in term.text


def test_errors(show):
    term = show([python("1 / 0"), python("def f(:"), {"name": "read", "args": {"path": "none.csv"}}, "ok"])
    assert "1 / 0 · failed" in term.text and "\n    ZeroDivisionError: division by zero\n" in term.text
    assert "SyntaxError" in term.text and "none.csv · failed" in term.text
    assert "Traceback" not in term.text and "ZeroDivisionError" in term.ui.whole(3)
    term = show([python("print('be' + 'fore')\nraise ValueError('x has no rows\\nsee the manual')"), "ok"])
    assert "\n    ValueError: x has no rows\n    see the manual\n" in term.text and "before" not in term.text


def test_a_model_that_fails(show):
    term = show(Message("assistant", [Text("Half an answ")], stop_reason="length"))
    assert "Half an answ\n  …\n" in term.text
    assert context_left(term.session) is None or "context left" in term.text


def test_a_long_line_is_not_drawn_for_every_word(show):
    term = show("word " * 3000)
    assert term.text.count("word") == 3000 and len(term.lives) < 2500


def test_figures_are_saved_and_named(show):
    pytest.importorskip("matplotlib.font_manager")  # makes its cache here, not in the time of the call
    code = "import matplotlib\nmatplotlib.use('agg')\nimport matplotlib.pyplot as plt\nplt.plot([1, 2])\nplt.show()"
    term = show([python(code), "ok"], mode="yolo")
    path = re.search(r"    figure  (\S+)\n", term.text)[1]
    file = Path(path).absolute()
    assert file.read_bytes()[:4] == b"\x89PNG" and file.is_relative_to(_config.sessions_dir())


def test_figures_of_an_unrecorded_session_stay_out_of_the_project(isolated, monkeypatch):
    monkeypatch.setitem(_config.DEFAULTS, "record", True)
    unrecorded = peter("hi", model=fake("x"), record=False)
    [path] = save_images(unrecorded, [Image(b"1")])
    assert Path(path) == _config.temporary() / unrecorded.id / "figure-1.png" and Path(path).read_bytes() == b"1"
    assert not list(isolated.rglob("figure-*"))
    recorded = peter("hi", model=fake("x"))
    [path] = save_images(recorded, [Image(b"1")])
    assert Path(path).absolute() == _config.sessions_dir() / recorded.file.stem / "figure-1.png"


def test_the_folder_of_figures_is_listed_once(monkeypatch):
    session = new_session(ns={}, model=fake("x"))
    listed, glob = [], Path.glob
    monkeypatch.setattr(Path, "glob", lambda self, pattern: listed.append(pattern) or glob(self, pattern))
    first = [Path(path) for path in save_images(session, [Image(b"1")] * 2)]
    first[0].with_name("figure-7.svg").write_bytes(b"")
    first[0].with_name("figure-of-mine.png").write_bytes(b"")
    more = [Path(path) for path in save_images(session, [Image(b"2")] * 2)]
    assert [path.name for path in first + more] == [f"figure-{n}.png" for n in (1, 2, 8, 9)]
    assert len(listed) == 2 and first[0].read_bytes() == b"1"


def test_calls_made_by_code_are_not_rows_of_their_own(show):
    term = show([python("peter.read('pyproject.toml')"), "ok"])
    assert term.text.count("▎") == 1


def test_steering_is_handed_over_and_its_receipt_not_repeated(show):
    term = Terminal()

    def first(request):
        term.sent.append("use the median")
        return python("1")

    model = fake([first, "ok"])
    show(model, term=term)
    assert any("use the median" in m.text for m in model.requests[1].messages)
    assert "use the median" not in term.text  # the input line has shown it


def test_a_blank_row_between_two_answers(show):
    """A steer that came while the first one was written gets the second."""
    term = Terminal()

    def first(request):
        term.sent.append("use the median")
        return "The mean is 2."

    assert "  The mean is 2.\n\n  The median is 3.\n" in show([first, "The median is 3."], term=term).text


def test_a_stop_that_the_code_caught(show):
    term = Terminal()

    def first(request):
        term.interrupted = True
        return python("1")

    assert show([first, "Never shown"], term=term).session.status == "aborted"
    assert "stopped · the session is kept" in term.text and "Never" not in term.text


def test_what_is_seen_with_the_setting_all(show, monkeypatch):
    code = "\n".join(f"print({n})" for n in range(9))
    reply = Message(
        "assistant", [Thinking("First I count,\nthen [red]I[/red] sum."), ToolCall("c1", "python", {"code": code})]
    )
    assert "I count" not in show([reply, "ok"]).text
    monkeypatch.setitem(_config.DEFAULTS, "verbose", "all")
    text = show([reply, "ok"]).text
    assert text.startswith("    First I count,\n    then [red]I[/red] sum.\n\n  ▎ python  print(0)")
    assert "    print(8)\n" in text and "\n    8\n" in text


def test_reasoning_between_two_texts(monkeypatch):
    monkeypatch.setitem(_config.DEFAULTS, "verbose", "all")
    ui = Renderer(term := Terminal())
    for kind, delta in (("text", "One"), ("thinking", "hm"), ("thinking", ", so\nyes"), ("text", "**Two**")):
        ui.emit(Event(kind, data={"delta": delta}))
    ui.emit(Event("message", data={"message": Message("assistant", [Text("One**Two**")], stop_reason="stop")}))
    assert term.text == "  One\n\n    hm, so\n    yes\n\n  Two\n"


def test_a_long_line_of_reasoning_is_not_drawn_for_every_word(monkeypatch):
    monkeypatch.setitem(_config.DEFAULTS, "verbose", "all")
    ui, clock = Renderer(term := Terminal()), iter(range(10**9))
    monkeypatch.setattr("pyptr._console.render.time.monotonic", lambda: next(clock))  # each draw takes a second
    for n in range(600):
        ui.emit(Event("thinking", data={"delta": f"w{n} "}))
    ui.emit(Event("text", data={"delta": "Done."}))
    assert len(term.lives) < 300 and re.findall(r"w(\d+)", term.text) == [str(n) for n in range(600)]


@pytest.mark.parametrize("width", [24, 40, 80, 200])
def test_no_row_in_progress_is_wider_than_the_terminal(width, monkeypatch):
    """A single call draws over the rows it wrote: one that the terminal wraps would be left behind."""
    monkeypatch.setitem(_config.DEFAULTS, "verbose", "all")
    monkeypatch.setattr(Terminal, "width", lambda self: width)
    pieces = ["a\tb\t", "https://x.org/" + "a" * 250, "\n", "| a |", "漢字" * 60, "```\n", "\u202e", "word " * 60, "\r"]
    picks = random.Random(width)
    for _ in range(60):
        ui = Renderer(term := Terminal())
        name = picks.choice(["python", "mcp__s__query"])
        text = "".join(picks.choices(pieces, k=6))
        for kind, data in (
            ("thinking", {"delta": text}),
            ("text", {"delta": text}),
            ("tool_start", {"id": "c1", "name": name, "args": {"code": text}, "preview": text}),
            ("tool_output", {"id": "c1", "text": text}),
        ):
            ui._due = float("-inf")  # draw it now
            ui.emit(Event(kind, data=data))
        assert len(term.lives) >= 4
        assert max(cell_len(row) for live in term.lives for row in live.split("\n")) <= width


# ---------------------------------------------------------------- a team


@pytest.fixture
def team(monkeypatch):
    """Runs members with a script each and returns the terminal."""

    def run(*answers, **scripts):
        term = Terminal(*answers)
        term.ui = Loud(term)
        monkeypatch.setattr(_ui, "FRONTENDS", [lambda session: term.ui])
        members = {
            name: peter("go", model=script if hasattr(script, "stream") else fake(script), run=False, ns={})
            for name, script in scripts.items()
        }
        term.session = parallel(members)
        assert not term.ui.errors, term.ui.errors
        return term

    return run


def test_members_are_shown_apart(team):
    turn = [threading.Event(), threading.Event()]

    def words(mine, *said):  # one word each in turn, as two models that answer at the same time
        def script(request):
            for word in said:
                assert turn[mine].wait(60)
                turn[mine].clear()
                yield Delta("text", word + " ")
                turn[1 - mine].set()
            yield Message("assistant", [Text(" ".join(said))], stop_reason="stop")

        return script

    class Slow:
        name = "slow"

        def __init__(self, script):
            self.stream, self.models = script, lambda: [ModelInfo("slow", "m", local=True)]

    turn[0].set()
    term = team(a=Slow(words(0, "alpha", "one", "two")), b=Slow(words(1, "**beta**", "uno", "dos")))
    assert "\n  sub-agent a\n  alpha one two\n" in term.text and "\n  sub-agent b\n  beta uno dos\n" in term.text
    assert not any("alpha" in live or "beta" in live for live in term.lives)
    assert "sub-agent a done (" in term.text and "sub-agent a: " not in term.text
    assert term.text.count("done · ") == 1  # the end of the team


def test_calls_of_members_name_them(team):
    """Both fakes give their calls the same id, and one member ends while the other one works."""
    begun, ended = threading.Event(), threading.Event()

    def last(request):
        ended.set()
        return "First is over."

    def slow(request):
        begun.set()
        assert ended.wait(60)
        return python("y = 2")

    term = team(first=[lambda request: begun.wait(60) and python("x = 1"), last], second=[slow, "Second is over."])
    assert re.search(r"  ▎ first  python  x = 1 · \+ x · ", term.text)
    assert re.search(r"  ▎ second  python  y = 2 · \+ y · ", term.text)
    assert "▎ first  python" in plain(term.ui.whole(2)) and "  sub-agent second\n  Second is over.\n" in term.text


def test_a_member_named_by_the_data_is_one_row(team):
    term = team(**{"a\n\x1b[2Jb": [python("x = 1"), "[bold]ok"]})
    assert (
        "▎ a <U+001B>[2Jb  python  x = 1 · " in term.text and "\n  sub-agent a <U+001B>[2Jb\n  [bold]ok\n" in term.text
    )


def test_equal_ids_of_members_are_kept_apart():
    ui = Renderer(term := Terminal())
    for member, id in (("a", "bc"), ("ab", "c")):
        data = {"name": "python", "args": {"code": f"{member} = 1"}, "preview": "", "id": id, "member": member}
        ui.emit(Event("tool_start", data=data))
    for member, id in (("a", "bc"), ("ab", "c")):
        data = {"id": id, "member": member, "result": ToolResult(), "elapsed": 0.0, "refused": False}
        ui.emit(Event("tool_end", data=data))
    assert "▎ a  python  a = 1" in term.text and "▎ ab  python  ab = 1" in term.text


def test_a_question_of_a_member(team, isolated):
    (isolated / ".env").write_text("A=1")
    _config.trust()
    term = team("n use the copy", first=[python("open('.env').read()"), "ok"], second="ok")
    assert "? sub-agent first: Allow python?" in term.text and term.text.count("sub-agent first: ") == 1
    assert "▎ first  python  open('.env').read() · refused" in term.text


# ---------------------------------------------------------------- questions


def test_approval_view(show):
    code = "import os\n" + "\n".join(f"x{n} = {n}" for n in range(15)) + "\nos.remove('pyproject.toml')"
    term = show([python(code), "ok"], "?", "maybe", "a", mode="manual")
    text = term.text
    assert "  ▎ python  import os  (+16 more lines)\n    import os\n    x0 = 0\n" in text
    assert "    (+5 more lines · ? shows all)\n" in text
    assert re.search(r"\n    os.remove\(.*\)\n    manual mode asks before .* · dangerous\n", text)
    assert "  ? Allow python?\n    y yes · a always (session) · p always (project) · n no, or n and what to" in text
    assert "    a and p allow python(fn:os.remove)\n" in text
    before, after = text.split("  > ?\n")
    assert "x14 = 14" not in before and "x14 = 14" in after
    assert "not an answer" in after and "allowed python(fn:os.remove) for this session" in after
    show([python("import os\nos.remove('gone')"), "ok"], mode="manual")  # not asked again


def test_a_refusal_with_words_reaches_the_model(show):
    model = fake([{"name": "write", "args": {"path": "a.csv", "content": "a\nb\n"}}, "ok"])
    term = show(model, "n write b.csv instead", mode="manual")
    assert "▎ write  a.csv\n    a\n    b\n" in term.text
    assert "▎ write  a.csv · not run · you denied it" in term.text
    assert "write b.csv instead" in str(model.requests[1].messages[-1])


def test_code_with_tabs_is_shown_to_its_end():
    term, source = Terminal("n"), "if x:\n\tos.remove(a)\n\tshutil.rmtree(b)"
    Renderer(term).approve(Approval("python", "x", "because", source, 3, None))
    assert "    if x:\n        os.remove(a)\n        shutil.rmtree(b)\n" in term.text


def test_a_long_line_that_needs_approval_is_shown_to_its_end():
    source = f"df = compute({'a' * 50}, {'b' * 50}); wipe(df)"
    for lines, row in ((source, "wipe(df)\n"), ("\n".join(["x"] * 13), "    (+1 more line · ? shows all)\n")):
        term = Terminal("n")
        Renderer(term).approve(Approval("python", "x", "because", lines, 3, None))
        assert row in term.text


def test_a_sub_agent_is_named_and_shows_its_own_code(show):
    asked = []

    def script(request):
        asked.append(request)
        remove = "import os\nos.remove('pyproject.toml')"
        return ["", python("out = 1\npeter('sub')"), python(remove), "sub", "ok"][len(asked)]

    text = show(script, "y", "n", mode="manual").text
    question = text[text.index("> y") :]
    assert "▎ python  import os\n" in question.replace("  (+1 more line)", "") and "sub-agent s" in question
    assert Path("pyproject.toml").exists() and "denied" not in question


def test_five_wrong_answers_refuse(show):
    term = show([python("import os\nos.remove('x')"), "ok"], *["what"] * 5, mode="manual")
    assert "no valid answer after 5 tries · refused" in term.text and not term.answers


def test_no_rule_no_lasting_answer():
    term = Terminal("a", "y")
    assert Renderer(term).approve(Approval("python", "x", "because", "x", 9, None)) == Answer(True)
    assert "a always" not in term.text and "a and p are not offered" in term.text and "because\n" in term.text


def test_a_question_of_the_model(show):
    questions = [{"question": "Which one?", "options": ["mean", "median"]}, {"question": "Why?"}]
    model = fake([{"name": "ask", "args": {"questions": questions}}, "ok"])
    term = show(model, "2", "just so")
    assert "  ? Which one?\n     1  mean\n     2  median\n    A number or your own words\n  > 2\n" in term.text
    assert "  ? Why?\n  > just so\n" in term.text and "▎ ask  Which one? · " in term.text
    assert "  > 2\n    median\n" in term.text and "    just so\n" not in term.text.partition("  > just so\n")[2]
    assert "median" in str(model.requests[1].messages[-1]) and "just so" in str(model.requests[1].messages[-1])


def test_a_secret_is_not_echoed():
    term = Terminal("sk-123")
    assert Renderer(term).secret("Key?") == "sk-123"
    assert "sk-123" not in term.text


def test_a_question_that_looks_like_markup():
    term = Terminal("1")
    assert Renderer(term).ask([Question("[red]\x1b[31m?", ["[/]"])]) == ["[/]"]
    assert "[red]<U+001B>[31m?" in term.text


# ---------------------------------------------------------------- one call without the chat


class Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_ui_is_for_terminals_only(monkeypatch):
    out: io.StringIO = Tty()
    monkeypatch.setattr(_evaluate, "real_stdout", lambda: out)
    monkeypatch.setattr(_config, "can_ask", lambda: True)
    monkeypatch.setenv("TERM", "xterm")
    session = peter("x", run=False, model=fake())
    assert isinstance(_console.ui(session), Renderer)
    peter("x", ns={}, model=fake([{"name": "python", "args": {"code": "print('row\\n' * 9)"}}, "ok"]))
    assert "(+4 more lines)" in out.getvalue()  # no key shows them after a single call
    _console.ui(session).emit(Event("run_end", session.id, data={"status": "aborted"}))
    assert "stopped · pyptr.last() has the session · " in out.getvalue()  # the chat is not there to go on with it
    _config.config(verbose=False)
    assert _console.ui(session) is None
    _config.config(verbose=None)
    monkeypatch.setenv("TERM", "dumb")
    assert _console.ui(session) is None
    monkeypatch.setenv("TERM", "xterm")
    out = io.StringIO()
    assert _console.ui(session) is None


def test_a_notice_from_the_background_starts_its_rows_at_the_left(monkeypatch):
    """While the Python prompt waits, the terminal is raw: a line feed alone does not return to the first column."""
    out = Tty()
    monkeypatch.setattr(_evaluate, "real_stdout", lambda: out)
    thread = threading.Thread(target=Inline().write, args=("one\ntwo\n",))
    thread.start()
    thread.join()
    assert out.getvalue() == "one\r\ntwo\r\n"


def test_the_box_of_positron_answers_and_nothing_typed_is_a_no(monkeypatch):
    out, asked, answers = Tty(), [], ["a key", None]
    monkeypatch.setattr(_evaluate, "real_stdout", lambda: out)
    monkeypatch.setenv("COLUMNS", "61")

    def box(prompt, password):
        asked.append(password)
        return answers.pop(0)

    term = Boxed(box, contextvars.copy_context())
    term.state = "python"
    assert term.ask("Key?", True) == "a key" and term.ask("Allow it?") == "n"
    assert asked == [True, False] and term.state == "python" and term.width() == 61 and "Allow it?" in out.getvalue()


def test_a_replayed_answer_is_not_called_a_request(show, isolated, monkeypatch):
    from pyptr._notebook import record

    monkeypatch.setitem(_config.DEFAULTS, "record", True)
    try:
        texts = []
        for script in ("One.", "Two."):
            record("kept.ipynb")
            term = show(script, ns={})
            texts.append(term.text)
        assert "One." in texts[1] and "done, replayed from a recording · fake" in texts[1]
        assert "done · fake" in texts[0] and "replayed" not in texts[0]
        ui, session = term.ui, term.session
        monkeypatch.setattr(_ui, "FRONTENDS", [lambda session: ui])
        term.text = ""
        session("Now ask", model=fake("Three."))
        assert "Three." in term.text and "done · fake" in term.text and "replayed" not in term.text
    finally:
        record(False)


def test_a_stopped_replay_says_that_it_was_stopped():
    session, term = new_session(ns={}, model=fake("x")), Terminal()
    Renderer(term).emit(Event("run_end", session.id, data={"status": "aborted"}))
    assert "stopped · the session is kept" in term.text and "replayed" not in term.text


def test_a_single_call_redraws_only_its_last_rows(monkeypatch):
    out = Tty()
    monkeypatch.setattr(_evaluate, "real_stdout", lambda: out)
    term = Inline()
    term.state = "thinking"
    term.write()
    assert plain(out.getvalue()) == "▌ thinking"
    term.write("done\n", "a\nb")
    assert out.getvalue().endswith("\r\x1b[Jdone\na\nb")
    term.state = ""
    term.write("end")
    assert out.getvalue().endswith("\r\x1b[1A\x1b[Jend\n")
    term.write("next\n")
    assert out.getvalue().endswith("end\nnext\n")
