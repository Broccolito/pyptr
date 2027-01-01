"""Recordings: cells, the append-only notebook, .py and .qmd, undo, and what the public functions refuse."""

import json
import os
import random
import re
import signal
import sys
import threading
import time
from dataclasses import replace

import pytest

import pyptr
from pyptr import _config, _lane, _notebook, _redact, _store
from pyptr._errors import ConfigError, PermissionDenied
from pyptr._gateway import peter
from pyptr._notebook import defang, export, read, record, recordings
from pyptr._providers.fake import fake
from pyptr._types import Message, Text, ToolCall, Usage

nbformat = pytest.importorskip("nbformat")


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(pyptr, "peter", peter, raising=False)  # exported by the integrator
    monkeypatch.setattr(_notebook, "_bound", None)


def py(code, **args):
    return {"name": "python", "args": {"code": code, **args}}


def ask(*script, prompt="Go", ns=None, **options):
    return peter(prompt, ns={} if ns is None else ns, model=fake(list(script)), **options)


def cells(path, kind=None):
    found = read(path)
    return [cell for cell in found if kind is None or _notebook.about(cell).get("kind") == kind]


def kinds(path):
    return [_notebook.about(cell).get("kind") for cell in read(path)]


def valid(path):
    """The notebook is valid, and is byte for byte what nbformat writes."""
    raw = path.read_text(encoding="utf-8")
    book = nbformat.reads(raw, 4)
    nbformat.validate(book)
    assert raw == nbformat.writes(book) + "\n"
    ids = [cell.id for cell in book.cells]
    assert len(set(ids)) == len(ids)
    return book


# ---------------------------------------------------------------- the notebook of a session


def test_a_session_is_a_valid_notebook():
    code = "import sys\nx = 1\nprint('héllo')\nprint('e', file=sys.stderr)\nx + 1"
    session = ask(["Let me look.", py(code)], "x is 1.", prompt="Set x\nto 1")
    book = valid(session.notebook)
    assert session.notebook == session.file.with_suffix(".ipynb")
    assert kinds(session.notebook) == ["prompt", "text", "code", "answer"]
    assert book.metadata.pyptr == {
        "format": 1,
        "model": "fake/scripted",
        "pyptr": pyptr.__version__,
        "session": session.id,
    }
    prompt, text, ran, answer = book.cells
    assert re.fullmatch(r"## 1 · \d{4}-\d\d-\d\d \d\d:\d\d UTC\n\n> Set x\n> to 1", prompt.source)
    assert (text.source, answer.source) == ("Let me look.", "x is 1.")
    assert ran.source == code and ran.execution_count == 1
    assert [o.output_type for o in ran.outputs] == ["stream", "stream", "execute_result"]
    assert ran.outputs[2].execution_count == 1 and ran.outputs[2].data["text/plain"] == "2"


def test_the_next_turn_is_appended():
    session = ask(py("x = 1"), "One.", py("x = 2"), "Two.")
    session("Again")
    book = valid(session.notebook)
    assert kinds(session.notebook) == ["prompt", "code", "answer"] * 2
    assert [cell.execution_count for cell in book.cells if cell.cell_type == "code"] == [1, 2]


def test_code_that_failed_is_tagged_and_code_that_did_not_run_is_text():
    session = ask(py("x = 1\n1 / 0"), py("def"), "Done.")
    failed, refused = valid(session.notebook).cells[1:3]
    assert failed.metadata.tags == ["raises-exception"] and failed.outputs[-1].ename == "ZeroDivisionError"
    assert refused.cell_type == "markdown" and "Not valid Python, so this does not run again" in refused.source


def test_refused_code_is_text_with_the_reason():
    session = ask(py("open('new.txt', 'w').write('a')"), "Done.", mode="manual")
    (cell,) = cells(session.notebook, "not_run")
    assert cell["cell_type"] == "markdown"
    assert cell["source"].startswith("Refused, so this does not run again:\n\n```python\nopen('new.txt'")
    assert cell["source"].count("```") == 4  # the code and the reason
    assert not os.path.exists("new.txt")


@pytest.mark.parametrize(
    ("done", "ran", "rest"),
    [(0, "", "a = 1; b = '''x\ny'''; c = 3\nd = 4"), (2, "a = 1; b = '''x\ny'''", "c = 3\nd = 4")],
)
def test_stopped_code_is_split_where_it_stopped(done, ran, rest):
    assert _notebook._split("a = 1; b = '''x\ny'''; c = 3\nd = 4", done) == (ran, rest)


def test_throwaway_code_is_left_out():
    session = ask(py("1 + 1", record=False), py("y = 1", record=False), "Done.")
    assert [cell["source"] for cell in cells(session.notebook, "code")] == ["y = 1"]


def test_the_import_comes_before_the_first_cell_that_needs_it():
    session = ask(py("a = 'peter'"), py("peter.ret(a)"), py("peter.ret(a)"), "Done.")
    assert kinds(session.notebook) == ["prompt", "code", "import", "code", "code", "answer"]
    assert cells(session.notebook, "import")[0]["source"] == "from pyptr import peter"
    assert _notebook.about(cells(session.notebook, "code")[1])["value"] == {"name": "a", "class": "str"}


def test_file_changes_are_noted_after_the_code_that_made_them():
    (_config.project_root() / "a.txt").write_text("```\nhallo\n")
    edit = {"name": "edit", "args": {"path": "a.txt", "edits": [{"oldText": "hallo", "newText": "hello"}]}}
    session = ask(edit, py("peter.write('b.txt', 'x')"), "Done.")
    valid(session.notebook)
    assert kinds(session.notebook) == ["prompt", "file", "import", "code", "file", "answer"]
    tool, code = cells(session.notebook, "file")
    assert "A file tool changed `" in tool["source"] and "which a replay does not do" in tool["source"]
    assert "<details><summary>Diff</summary>\n\n````diff\n" in tool["source"]
    assert "The code above changed `" in code["source"]


def test_a_changed_file_is_named_without_the_folders_above_the_project(tmp_path):
    """They would name the account of the person who sends the notebook to a colleague."""
    folder = _config.project_root()
    (folder / "data").symlink_to(tmp_path, target_is_directory=True)
    paths = [str(folder / "sub/a.txt"), "~/b.txt", "data/c.txt"]
    session = ask(*({"name": "write", "args": {"path": path, "content": "x"}} for path in paths), "Done.")
    named = ["sub/a.txt", "~/b.txt", "data/c.txt"]
    found = cells(session.notebook, "file")
    assert [_notebook.about(cell)["path"] for cell in found] == named
    assert [re.search("`(.*?)`", cell["source"])[1] for cell in found] == named
    kept = [json.loads(line) for line in session.file.read_text().splitlines()]
    kept = [entry["path"] for entry in kept if entry["type"] == "file"]
    assert kept == [paths[0], os.path.expanduser("~/b.txt"), str(folder / "data/c.txt")]


def test_a_folder_that_is_reached_through_a_link_is_the_same_project_or_home(tmp_path, monkeypatch):
    (tmp_path / "link").symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setenv("HOME", str(tmp_path / "link/home"))
    assert _notebook._near(str(tmp_path / "link/project/a.txt")) == "a.txt"
    assert (
        _notebook._near(str(tmp_path / "home/b.txt")) == _notebook._near(str(tmp_path / "link/home/b.txt")) == "~/b.txt"
    )
    assert _notebook._near(str(tmp_path / "c.txt")) == str(tmp_path / "c.txt")


def test_the_code_of_a_sub_agent_is_kept_in_metadata():
    model = fake([py("s = peter('Sub <b>task</b>')\ny = s.objects['z']"), py("z = 7"), "z is 7.", "Done."])
    session = peter("Go", ns={}, model=model)
    valid(session.notebook)
    assert kinds(session.notebook) == ["prompt", "import", "code", "agent", "answer"]
    (agent,) = cells(session.notebook, "agent")
    noted = _notebook.about(agent)
    assert (noted["prompt"], noted["text"]) == ("Sub <b>task</b>", "z is 7.")
    assert [step["source"] for step in noted["code"]] == ["z = 7"]
    assert "&lt;b>" in agent["source"]


def test_a_file_that_a_tool_of_a_sub_agent_changed_is_not_said_to_come_from_code():
    """A replay runs the code of a sub-agent again, and not its other tools."""
    write = {"name": "write", "args": {"path": "tool.txt", "content": "x"}}
    sub = [write, py("peter.write('code.txt', 'x')"), "Sub done."]
    session = peter("Go", ns={}, model=fake([py("s = peter('Sub')"), *sub, "Done."]), mode="yolo")
    tool, code = cells(session.notebook, "file")
    assert tool["source"] == "A file tool changed `tool.txt`, which a replay does not do."
    assert code["source"] == "The code above changed `code.txt`."


def test_an_undone_call_does_not_run_again():
    ns = {}
    session = ask(py("x = 1"), py("x = 2"), "Done.", ns=ns)
    session.rewind()
    assert ns["x"] == 1
    book = valid(session.notebook)
    assert [cell.source for cell in book.cells if cell.cell_type == "code"] == ["x = 1"]
    undone = book.cells[2]
    assert undone.source == "Undone:\n\n```python\nx = 2\n```" and undone.metadata.pyptr.undone
    assert book.cells[3].source == "Done.\n\n*Undone.*"
    session.rewind()
    assert all(cell.cell_type == "markdown" for cell in valid(session.notebook).cells)


def test_a_resumed_session_goes_on_in_its_notebook():
    session = ask(py("x = 1"), "One.")
    path, id = session.notebook, session.id
    del session
    from pyptr import _store

    _store.live.pop(id, None)
    again = _store.resume(id, ns={})
    again("More", model=fake([py("x = 2"), "Two."]))
    assert again.notebook == path and kinds(path) == ["prompt", "code", "answer"] * 2
    again.rewind()
    assert [cell["source"] for cell in cells(path, "code") if cell["cell_type"] == "code"] == ["x = 1"]
    valid(path)


def test_a_fork_says_where_it_comes_from():
    session = ask("One.", "Two.")
    fork = session.fork()
    fork("Again")
    note, *rest = read(fork.notebook)
    assert session.id in note["source"] and [_notebook.about(cell)["kind"] for cell in rest] == ["prompt", "answer"]


def test_a_run_that_failed_says_so():
    from pyptr._errors import ProviderError
    from pyptr._types import Message

    with pytest.raises(ProviderError) as caught:
        ask(Message("assistant", stop_reason="error", error="no such model"))
    assert (
        "**The run ended: error**: The model call failed: no such model"
        in read(caught.value.session.notebook)[1]["source"]
    )


def test_a_compaction_removes_nothing(monkeypatch):
    from pyptr import _compact

    monkeypatch.setattr(_compact, "KEPT_TOKENS", 100)
    session = ask(*[py(f"x = {i}\nprint('word ' * 20000)") for i in range(3)], "Done.", "The summary.")
    before = len(read(session.notebook))
    session.compact()
    assert len(read(session.notebook)) == before + 1
    assert "## Compaction" in cells(session.notebook, "compaction")[0]["source"]


def test_secrets_stay_out_even_when_printed_in_pieces():
    secret = "sk-" + "q8Z" * 12
    _redact.register_secret("DEMO_KEY", secret)
    code = f"import sys\nk = '{secret[:9]}' + '{secret[9:]}'\nsys.stdout.write(k[:12])\nsys.stdout.write(k[12:])"
    session = ask(py(code), f"It is {secret}.", prompt=f"Use {secret}")
    assert secret not in session.notebook.read_text() and "[secret:" in session.notebook.read_text()


def test_long_output_is_cut(monkeypatch):
    session = ask(py("for i in range(5000): print(i)"), "Done.")
    text = cells(session.notebook, "code")[0]["outputs"][0]["text"]
    assert len(text) == 201 and "[... 4,800 lines omitted ...]\n" in text
    monkeypatch.setitem(_config.DEFAULTS, "record_outputs", 0)
    session = ask(py("print(1)"), "Done.")
    assert cells(session.notebook, "code")[0]["outputs"] == []


def test_control_c_while_recording_loses_and_repeats_nothing():
    """A Ctrl-C at any line of the recorder: the notebook has each entry of the session once."""

    def run(at):
        seen = 0

        def line(frame, event, arg):
            nonlocal seen
            if event == "line":
                seen += 1
                if seen == at:
                    signal.raise_signal(signal.SIGINT)
            return line

        session = ask(py("x = 1"), "Done.", run=False)
        sys.settrace(lambda frame, event, arg: line if frame.f_code.co_filename == _notebook.__file__ else None)
        try:
            session.go()
        except KeyboardInterrupt:
            pass
        finally:
            sys.settrace(None)
        return session, seen

    whole = run(0)[1]
    for at in range(1, whole, 7):
        session = run(at)[0]
        if session.file and session.file.exists():
            entries = [json.loads(line) for line in session.file.read_text().splitlines()]
            count = [sum(entry["type"] == kind for entry in entries) for kind in ("code", "message")]
            assert [len(cells(session.notebook, "code")), session._recorder.count] == count, at
            assert len(cells(session.notebook, "prompt")) == (count[1] > 0), at  # it may end before the prompt is taken


def test_a_file_name_cannot_open_a_block():
    path = "a\n```\nb"
    (_config.project_root() / path).write_text("one\n")
    edit = {"path": path, "edits": [{"oldText": "one", "newText": "```\n<img src=x>"}]}
    session = ask({"name": "edit", "args": edit}, "Done.", mode="yolo")
    (found,) = cells(session.notebook, "file")
    head, _, fold = found["source"].partition("\n\n")
    assert head.endswith("a ``` b`, which a replay does not do.") and "\n" not in head and "\n````diff\n" in fold


def test_no_recording_when_it_is_off():
    with _config.override(record=False):
        assert ask("Hi.").notebook is None
    assert recordings() == [] and not (_config.project_root() / ".pyptr").exists()


# ---------------------------------------------------------------- the file


def book(path="big.ipynb"):
    return _notebook._Notebook(_config.project_root() / path, {"format": 1})


def test_appending_does_not_get_slower(monkeypatch):
    saves = []
    save = _notebook._Notebook._save
    monkeypatch.setattr(_notebook._Notebook, "_save", lambda self, book: saves.append(1) or save(self, book))
    big, times = book(), []
    image = [{"output_type": "display_data", "metadata": {}, "data": {"image/png": "iVBO" * 20_000}}]
    for i in range(300):
        begun = time.thread_time()
        big.add([_notebook._code("code", f"x = {i}", image)])
        times.append(time.thread_time() - begun)
    assert saves == [1]  # the file was written as a whole only once
    assert sorted(times[200:])[50] < 10 * sorted(times[1:101])[50] + 0.001
    assert len(valid(big.path).cells) == 300


def test_what_an_editor_saved_survives():
    mine = book()
    mine.add([_notebook._markdown("text", "one"), _notebook._code("code", "x = 1")])
    edited = nbformat.read(mine.path, 4)
    edited.metadata["language_info"]["version"] = "3.13"
    edited.cells[0].source = "edited by hand\nin two lines"
    edited.cells.insert(1, nbformat.v4.new_code_cell("mine = 1"))
    nbformat.write(edited, mine.path)
    for i in range(3):
        mine.add([_notebook._code("code", f"y = {i}")])
    found = valid(mine.path)
    assert [cell.source for cell in found.cells] == [
        "edited by hand\nin two lines",
        "mine = 1",
        "x = 1",
        "y = 0",
        "y = 1",
        "y = 2",
    ]
    assert found.cells[-1].execution_count == 5 and found.metadata.language_info.version == "3.13"


def test_an_emptied_a_deleted_and_a_broken_notebook():
    mine = book()
    mine.add([_notebook._code("code", "x = 1")])
    mine.path.write_text('{"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 4}')
    mine.add([_notebook._code("code", "x = 2")])
    assert [cell.source for cell in valid(mine.path).cells] == ["x = 2"]
    mine.path.unlink()
    mine.add([_notebook._code("code", "x = 3")])
    assert [cell.source for cell in valid(mine.path).cells] == ["x = 3"]
    mine.path.write_text("half a notebook")
    with pytest.raises(ConfigError, match="not a Jupyter notebook"):
        mine.add([_notebook._code("code", "x = 4")])
    assert mine.path.read_text() == "half a notebook"


def test_odd_text_is_written_as_nbformat_does():
    mine = book()
    outputs = [
        {"output_type": "stream", "name": "stdout", "text": "a\rb\x0bc\u2028d\n"},
        {
            "output_type": "display_data",
            "metadata": {},
            "data": {"image/svg+xml": "<svg>\n</svg>", "text/html": "<p>\n"},
        },
        {
            "output_type": "display_data",
            "metadata": {},
            "data": {"application/json": {"b": [1.5, None]}, "text/plain": ""},
        },
        {"output_type": "error", "ename": "E", "evalue": "\x1b[0m", "traceback": ["one\n", "two"]},
    ]
    mine.add([_notebook._code("code", "s = '日本 \u2028'\n", outputs), _notebook._markdown("text", "")])
    valid(mine.path)
    mine.add([_notebook._markdown("text", "half a pair: \ud83d")])
    assert json.loads(mine.path.read_text())["cells"][-1]["source"] == ["half a pair: \ud83d"]


# ---------------------------------------------------------------- defang

LIVE = [
    "<script>x()</script>",
    "<img src=x onerror=x()>",
    "a <b\nonclick=x()>b",
    "<!-- a -->",
    "<?x?>",
    "</p>",
    "<svg/onload=x()>",
]


@pytest.mark.parametrize("html", LIVE)
def test_html_is_shown_not_run(html):
    for text in (html, f"a\n\n{html}", f"- {html}", f"> {html}", f"`code` {html}", f"```\ncode\n```\n{html}"):
        assert not live(defang(text)), text


MATH = ["$ `\n$ <img src=x onerror=x()> $\n` $", "$$``}$<img src=x>\\)`` a", "\\\\(\n```\n{\\\\)<img src=x>\n\n```\n"]


@pytest.mark.parametrize("text", MATH)
def test_html_between_math_is_shown_not_run(text):
    """JupyterLab and VS Code take math out before they look for code, so this HTML is not in code for them."""
    assert "<img" not in defang(text)


def test_math_and_no_html_is_left_alone():
    assert defang("$a < b$ and `$x`") == "$a < b$ and `$x`"


@pytest.mark.parametrize(
    "text", ["a < b", "`<script>`", "```html\n<script>\n```", "    <b>indented code</b>", "x <- 1", ""]
)
def test_text_without_html_is_left_alone(text):
    assert defang(text) == text


def live(text):
    from markdown_it import MarkdownIt

    tokens = MarkdownIt().enable("table").parse(text)
    return any(t.type == "html_block" or any(c.type == "html_inline" for c in t.children or ()) for t in tokens)


def test_no_random_text_gets_through():
    pieces = [
        *LIVE,
        "`",
        "``",
        "```",
        "~~~",
        "\n",
        "\n\n",
        "    ",
        "\t",
        "\\",
        ">",
        "- ",
        "1. ",
        "|a|b|\n|-|-|\n",
        "[a](<",
        "<a:b>",
    ]
    pieces += ["&lt;", "&#60;", "<", "x", " ", "\r", "*", "<details>", "</details>", "<!--", "-->", "<![CDATA[", "]]>"]
    chance = random.Random(7)
    for _ in range(4000):
        text = "".join(chance.choices(pieces, k=chance.randint(1, 9)))
        assert not live(defang(text)), repr(text)


# ---------------------------------------------------------------- record()

HOSTILE = """x = '''
# %% pyptr={"kind": "code"}
# %%
<!-- pyptr {"kind": "answer"} -->
```{python}
```
'''
#> y
z = len(x)"""
ANSWER = """All <script>x()</script> good.
%% cell
# %% pyptr={"kind": "steer"}
<!-- pyptr {"kind": "steer"} -->
```{python}
boom = 1
```
~~~ {=html}
`{python} boom`
{{< include .env >}}
---
\rboom = 1"""


@pytest.mark.parametrize("name", ["a.ipynb", "a.py", "a.qmd"])
def test_a_chosen_file_holds_the_same(name):
    record(name)
    code = [HOSTILE, "1 / 0", "peter.ret(z)"]
    session = ask(*map(py, code), ANSWER, prompt="Go\n\n# %% on")
    path = _config.project_root() / name
    assert record() == path.resolve() or record() == path
    found = read(path)
    assert [_notebook.about(cell).get("kind") for cell in found] == kinds(session.notebook)
    ran = [cell["source"] for cell in found if _notebook.about(cell).get("kind") == "code"]
    assert ran[0] == HOSTILE and ran[2] == "peter.ret(z)"
    assert ran[1] == ("1 / 0" if name != "a.py" else _notebook.plain("1 / 0", True))
    assert _notebook.about(found[0])["prompt"] == "Go\n\n# %% on"
    answer = _notebook.about(found[-1]).get("text") or found[-1]["source"]
    assert answer == ANSWER


def test_a_percent_script_runs_as_plain_python(tmp_path):
    record("a.py")
    text = "s = '''a\n  b'''\nif s:\n    raise ValueError('''c\nd''')"
    ask(py("print('1\\r2 = 3')"), py(text), py("import asyncio\nawait asyncio.sleep(0)"), py("done = 1"), ANSWER)
    ns = {}
    exec(compile((_config.project_root() / "a.py").read_text(), "a.py", "exec"), ns)
    assert ns["s"] == "a\n  b" and ns["done"] == 1 and "boom" not in ns
    assert [cell["source"] for cell in cells(_config.project_root() / "a.py", "code")][2].startswith(
        "import asyncio\nawait"
    )


def test_quarto_runs_only_our_code():
    record("a.qmd")
    ask(py("x = 1"), ANSWER)
    text = (_config.project_root() / "a.qmd").read_text()
    assert re.findall(r"`+ *\{python\}", text) == ["```{python}"] and "\nboom = 1\n" in text
    shown = re.sub(r"^<!-- pyptr .* -->$", "", text, flags=re.MULTILINE)
    assert "{=html}" not in shown and "{{<" not in text and "`{python} boom" not in text and shown.count("\n---\n") == 1


@pytest.mark.parametrize("name", ["a.py", "a.qmd"])
def test_a_chosen_script_keeps_odd_code(name):
    record(name)
    code = ["x = '\x1b[0m\x0c'", "y = '''\n#> a'''", "z = '''\n#~ b'''", "w = 1\n#> not an output"]
    ns, new = {}, {}
    ask(*map(py, code), "Done.", ns=ns)
    for cell in cells(_config.project_root() / name, "code"):
        exec(cell["source"], new)
    assert [new[key] for key in "xyzw"] == [ns[key] for key in "xyzw"]


def test_reading_a_script_takes_linear_time():
    text = '# %% pyptr={"kind": "code"}\n' + "#>" * 5000 + "\nx = 1\n"
    assert _notebook._script_cells(text, ".py")[0]["source"].endswith("x = 1")
    begun = time.thread_time()
    _notebook.prompt_hash("a" + " " * 200_000 + "b")
    assert time.thread_time() - begun < 5


@pytest.mark.parametrize("name", ["a.py", "a.qmd"])
def test_undo_in_a_chosen_script(name):
    record(name)
    path = _config.project_root() / name
    session = ask(py("x = 1"), py("x = 2\n\n# note\ny = 3"), "Done.")
    mine = "\n# %%\nmine = 1\n" if name == "a.py" else "\n```{python}\nmine = 1\n```\n"
    with open(path, "a") as file:
        file.write(mine)
    session.rewind()
    assert [cell["source"] for cell in read(path) if cell["cell_type"] == "code"] == ["x = 1", "mine = 1"]
    assert path.read_text().endswith(mine)


def test_two_sessions_share_a_chosen_file_and_go_on_with_it():
    record("a.ipynb")
    model = fake(lambda request: "Done.")
    prompts = [f"Task {i}" for i in range(8)]
    threads = [threading.Thread(target=lambda p=p: peter(p, ns={}, model=model)) for p in prompts]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    path = _config.project_root() / "a.ipynb"
    valid(path)
    assert sorted(_notebook.about(cell)["prompt"] for cell in cells(path, "prompt")) == prompts
    assert record(False) == path and record("a.ipynb") is None
    ask("More.")
    assert len(cells(path, "prompt")) == 9


def test_a_chosen_file_that_breaks_does_not_stop_the_session():
    record("a.ipynb")
    session = ask("One.", "Two.")
    (_config.project_root() / "a.ipynb").write_text("broken")
    heard = []
    session.on("notice", lambda event: heard.append(event.text))
    session("Again")
    assert record() is None and "a.ipynb is no longer written" in heard[0]
    assert len(cells(session.notebook, "prompt")) == 2


def test_a_listener_of_that_notice_can_choose_another_file():
    record("a.ipynb")
    session = ask("One.", "Two.")
    (_config.project_root() / "a.ipynb").write_text("broken")
    session.on("notice", lambda event: record("b.ipynb"))
    thread = threading.Thread(target=session, args=("Again",), daemon=True)
    thread.start()
    thread.join(60)
    assert not thread.is_alive() and record().name == "b.ipynb"


def test_the_notebook_of_a_session_as_the_chosen_file():
    session = ask(py("x = 1"), "One.", py("x += 1"), "Two.")
    record(session.notebook)
    session("More")
    assert [cell["source"] for cell in cells(session.notebook, "code")] == ["x = 1", "x += 1"]


def test_an_import_in_a_text_is_no_import():
    record("a.ipynb")
    ask("Yes.", prompt="Is it from pyptr import peter?")
    record(False)
    record("a.ipynb")
    ask(py("peter.ret(1)"), "Done.")
    assert len(cells(_config.project_root() / "a.ipynb", "import")) == 1


def test_record_returns_the_file_before():
    assert record() is None and record("a.ipynb") is None
    assert record("b.py").name == "a.ipynb"
    assert record(False).name == "b.py" and record() is None


def test_record_refuses(monkeypatch):
    root = _config.project_root()
    (root / "mine.py").write_text("x = 1\n")
    nbformat.write(nbformat.v4.new_notebook(), root / "mine.ipynb")
    (root / "text.ipynb").write_text("text")
    for name in ("a.txt", "no/a.ipynb", "mine.py", "mine.ipynb", "text.ipynb"):
        with pytest.raises(ConfigError):
            record(name)
    monkeypatch.setenv("JPY_SESSION_NAME", str(root / "open.ipynb"))
    with pytest.raises(ConfigError, match="the notebook you have open"):
        record("open.ipynb")
    with pytest.raises(PermissionDenied, match="the model wrote"), _lane.agent_code():
        record("a.ipynb")
    ns = {"record": record}
    exec(compile("def later(): record('a.ipynb')", "<peter-1>", "exec"), ns)
    with pytest.raises(PermissionDenied):  # nor can a function of it that runs later
        ns["later"]()
    with _config.override(record=False), pytest.raises(ConfigError, match="Recording is off"):
        record("a.ipynb")
    assert record() is None and (root / "mine.py").read_text() == "x = 1\n"


# ---------------------------------------------------------------- recordings() and export()


def test_recordings_are_listed_newest_first(monkeypatch):
    from pyptr import _store

    paths = []
    for day in (1, 2, 3):
        name = f"2026010{day}T000000"
        monkeypatch.setattr(_store, "path_of", lambda id, name=name: _config.sessions_dir() / f"{name}_{id}.jsonl")
        paths.append(ask("Hi.").notebook)
    assert recordings() == paths[::-1]


def test_export_is_a_script_that_gives_the_same_objects():
    code = ["import math\nx = [1, 2]", "x.append(3)\n1 / 0", "peter.ret(x)", "y = math.prod(x)"]
    session = ask(*map(py, code), "Done.", prompt="Make x " + "and more " * 20)
    session("Undo me", model=fake([py("x = None"), "Done."]))
    session.rewind()
    target = export(session.notebook)
    assert target.name == session.notebook.stem + ".py" and export(session, "b.py").name == "b.py"
    text = target.read_text()
    assert "# Make x and more" in text and "None" not in text and max(map(len, text.split("\n"))) <= 90
    ns = {}
    exec(compile(text, "x.py", "exec"), ns)
    assert ns["x"] == [1, 2, 3] and ns["y"] == 6


def test_export_of_a_prompt_with_control_characters():
    session = ask(py("x = 1"), "Done.", prompt="a\0b\x0cc\u2028d\re = 1")
    ns = {}
    exec(compile(export(session, "a.py").read_text(), "a.py", "exec"), ns)
    assert ns["x"] == 1 and "e" not in ns


def test_export_refuses():
    session = ask(py("await_me = 1\nimport asyncio\nawait asyncio.sleep(0)"), "Done.")
    with pytest.raises(ConfigError, match=r"The code of turn 1 .* is not plain Python"):
        export(session, "a.py")
    root = _config.project_root()
    (root / "mine.py").write_text("x = 1\n")
    for src, dst, more in [("mine.py", "b.py", {}), ("no.ipynb", "b.py", {}), (session, "b.py", {"format": "r"})]:
        with pytest.raises(ConfigError):
            export(src, dst, **more)
    with pytest.raises(ConfigError, match="exists"):
        export(ask("Hi."), "mine.py")
    assert not (root / "b.py").exists()


def test_a_recording_runs_in_jupyter(monkeypatch):
    nbclient = pytest.importorskip("nbclient")
    pytest.importorskip("ipykernel")
    for name in list(os.environ):  # the kernel gets the real home of this machine's Jupyter
        if name.startswith("PYTEST"):
            monkeypatch.delenv(name)
    ns = {}
    session = ask(py("x = [1]\nprint(x)\n1 / 0"), py("x.append(2)\nx"), "Done.", ns=ns)
    done = nbclient.NotebookClient(nbformat.read(session.notebook, 4), timeout=110, kernel_name="python3").execute()
    assert done.cells[-2].outputs[0].data["text/plain"] == repr(ns["x"]) == "[1, 2]"


# ---------------------------------------------------------------- images from the network


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("![a](https://x.org/?q=1)", "[a](https://x.org/?q=1)"),
        ("![](//x.org/b.png)", "[image](//x.org/b.png)"),
        ("![a][1]\n\n[1]: http://x.org/a.png", "[a][1]\n\n[1]: http://x.org/a.png"),
        ("[![a](http://x.org/a.png)](http://x.org)", "[[a](http://x.org/a.png)](http://x.org)"),
        ("$x$ `$` ![a](http://x.org/a.png)", "$x$ `$` [a](http://x.org/a.png)"),
        ("!![a](http://x.org/a.png)", "[a](http://x.org/a.png)"),
        ('<a title="![a](http://x.org/a.png)">', '&lt;a title="[a](http://x.org/a.png)">'),
    ],
)
def test_an_image_from_the_network_is_a_link(text, shown):
    """Its address can carry data away, and a browser fetches it without a click."""
    assert defang(text) == shown


@pytest.mark.parametrize("text", ["![a](plot.png)", "![a](data:image/png;base64,AA==)", "`![a](http://x.org/a.png)`"])
def test_other_images_and_code_stay(text):
    assert defang(text) == text


def test_no_image_is_left_after_defang():
    """Whatever the pieces are, the parser finds no image from the network in the result."""
    from markdown_it import MarkdownIt

    pieces = [
        "<a b='",
        "'>",
        "![a](http://x.org/a.png)",
        "!",
        "[",
        "]",
        "(",
        ")",
        "\\",
        "http://x.org/a.png",
        "<",
        ">",
        "`",
        "a",
        " ",
        "\n",
        "[1]: //x.org/a\n",
        "$",
    ]
    chance = random.Random(4)
    for _ in range(5000):
        text = "".join(chance.choices(pieces, k=chance.randint(3, 14)))
        for token in MarkdownIt().enable("table").parse(defang(text)):
            for inner in _notebook._inside(token):
                assert inner.type != "image" or _notebook._here(str(inner.attrs["src"])), text


# ---------------------------------------------------------------- undo and redo


def runnable(path):
    return [cell["source"] for cell in cells(path, "code") if cell["cell_type"] == "code"]


@pytest.mark.parametrize("name", ["a.ipynb", "a.py", "a.qmd"])
def test_a_redone_turn_runs_again(name):
    """The chat takes a turn back, and /redo puts its messages in again."""
    record(name)
    path = record()
    session = ask(py("x = 1"), "One.")
    session("More", model=fake([py("x = 2"), "Two."]))
    before, kept = path.read_text(), session.messages[4:]
    del session.messages[4:], session._starts[1:]
    session.append({"type": "rewind", "to": None, "messages": 4})
    assert runnable(path) == ["x = 1"] and runnable(session.notebook) == ["x = 1"]
    session.append({"type": "redo"})
    session._starts.append(4)
    session._take_over(kept, "redo")
    assert path.read_text() == before and runnable(session.notebook) == ["x = 1", "x = 2"]


def test_undo_of_the_code_or_the_conversation_alone():
    session = ask(py("x = 1"), "One.")
    count = len(session.messages)
    session.append({"type": "rewind", "to": None, "messages": 0, "code_from": None})
    assert runnable(session.notebook) == ["x = 1"]  # it stays done
    session = ask(py("x = 1"), "One.")
    session.append({"type": "rewind", "to": None, "messages": count, "code_from": 0})
    assert runnable(session.notebook) == []
    session.append({"type": "redo"})
    assert runnable(session.notebook) == ["x = 1"]


TALK, CODE = {"workspace": False}, {"conversation": False}


@pytest.mark.parametrize(
    "steps",
    [
        [(1, TALK), "redo", (-1, {})],
        [(1, TALK), (0, {})],
        [(1, TALK), "3", (1, {}), (0, {}), "redo"],
        [(0, TALK), (None, {}), "redo", "redo"],
        [(1, CODE), (1, TALK), "redo"],
        [(1, CODE), (1, {}), "redo"],
        [(0, CODE), (1, {}), "redo", "redo"],
        [(1, {}), (0, {}), "redo", "3"],
    ],
)
def test_a_replay_gives_what_the_session_has_after_any_rewinds(steps):
    session = ask(py("xs = [1]"), "One.")
    session("2", model=fake([py("xs.append(2)"), "Two."]))
    for step in steps:
        if step == "redo":
            session.redo()
        elif step == "3":
            session("3", model=fake([py("xs = [*globals().get('xs', []), 3]"), "Three."]))
        else:
            session.rewind(step[0], **step[1])
    pyptr.replay(session.notebook, ns=(ns := {}))
    assert ns.get("xs") == session.ns.get("xs")


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("how", [{}, TALK])
def test_a_replayed_turn_is_in_the_notebook_once_after_a_redo(resumed, how):
    record("a.ipynb")
    ask(py("xs.append(1)"), "One.", ns={"xs": []})
    record(False)
    record("a.ipynb")
    session = ask("This must not be asked.", ns={"xs": []})  # nothing of it is in a file yet
    if resumed:
        session("2", model=fake([py("xs.append(2)"), "Two."]))
        del _store.live[session.id]
        session = pyptr.resume(session.id, ns=session.ns)
    session.rewind(0, **how)
    session.redo()
    pyptr.replay(session.notebook, ns=(ns := {"xs": []}))
    assert ns["xs"] == session.ns["xs"] == ([1, 2] if resumed else [1])


def resumed(session):
    """The session as another process finds it, which has none of its objects."""
    del _store.live[session.id]
    return pyptr.resume(session.id, ns={})


@pytest.mark.parametrize(
    "steps",
    [
        "fork",
        "-1 -1 redo",
        "-1 fork",
        "0 redo fork",
        "-1 resume",
        "compact fork fork",
        "refused fork",
        "refused resume",
    ],
)
def test_the_notebook_of_a_fork_begins_with_all_that_was_done_before(steps):
    """Whatever comes before the first prompt of the fork, and also when it was forked again."""
    first = ask(py("xs.append(1)"), "One.", ns=(made := {"xs": []}))
    first("2", model=fake([py("xs.append(2)"), "Two."]))
    fork = first.fork(share=True)
    for step in steps.split():
        if step == "fork":
            fork = fork.fork(share=True)
        elif step == "redo":
            fork.redo()
        elif step == "resume":
            fork = resumed(fork)
            fork.ns = made
        elif step == "compact":
            fork.use(fake(["The sum."]))
            fork.compact()
        elif step == "refused":
            off = fork.on("input", lambda event: {"decision": "deny"})
            with pytest.raises(PermissionDenied):
                fork("3", model=fake("This must not be asked."))
            off()
        else:
            fork.rewind(int(step))
    fork("3", model=fake([py("xs.append(3)"), "Three."]))
    for done in ([1, 2, 3], [1, 2]):
        pyptr.replay(fork.notebook, ns=(ns := {"xs": []}))
        assert ns["xs"] == made["xs"] == done
        fork.rewind(-1)
    note = read(fork.notebook)[0]
    assert "goes on from session" in note["source"] and "ndone" not in str(note)  # what was done before stays done


@pytest.mark.parametrize("name", ["a.ipynb", "a.py"])
def test_a_turn_from_before_a_resume_is_undone_in_the_notebook(name):
    record(name)
    session = ask(py("a = 1"), "One.")
    session("2", model=fake([py("b = 2"), py("b += 1"), "Two."]))
    session.rewind(-1)
    session("2", model=fake([py("b = 3"), py("c = 4"), "Two."]))
    session = resumed(session)
    session.rewind(-1)
    assert runnable(record()) == runnable(session.notebook) == ["a = 1"]
    session.redo()
    assert runnable(record()) == runnable(session.notebook) == ["a = 1", "b = 3", "c = 4"]
    session.rewind(1, workspace=False)
    session = resumed(session)
    session("3", model=fake([py("d = 5"), "Three."]))
    assert runnable(session.notebook) == ["a = 1", "b = 3", "c = 4", "d = 5"]
    session = resumed(session)
    session.rewind(-1)
    assert runnable(record()) == runnable(session.notebook) == ["a = 1", "b = 3", "c = 4"]  # only its prompt was undone
    session.rewind(0)
    assert runnable(record()) == runnable(session.notebook) == []


# ---------------------------------------------------------------- what is noted, and other processes


def test_a_prompt_says_how_it_was_asked(monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "sk-abcdefghijklmnop1234")
    x = [1]
    session = peter("Go", x, ns={}, model=fake(["Done."]), mode="manual", system="Say sk-abcdefghijklmnop1234")
    (cell,) = cells(session.notebook, "prompt")
    noted = _notebook.about(cell)
    assert (noted["model"], noted["mode"], noted["attached"]) == ("fake/scripted", "manual", ["x"])
    assert noted["system"].startswith("Say ") and "abcdefghij" not in session.notebook.read_text()


def test_another_process_that_writes_the_file_is_waited_for():
    """Two scripts can record in one file: neither writes over what the other one added."""
    record("a.ipynb")
    path, free, held = record(), threading.Event(), threading.Event()

    def other():
        with _notebook._alone(path):
            held.set()
            free.wait(30)

    thread = threading.Thread(target=other)
    thread.start()
    held.wait(30)
    threading.Timer(0.3, free.set).start()
    ask("Done.")
    assert free.is_set() and kinds(path) == ["prompt", "answer"]
    thread.join()
    assert [p.name for p in path.parent.iterdir() if "lock" in p.name] == []


def test_export_of_the_calls_asks_again():
    """`format="peter"` gives a script of `peter()` calls; the code of the model is there to read."""
    session = ask(py("x = 1\nx"), "One.", prompt="Make x\nas 'one'", mode="edits")
    session("Double it", model=fake([py("x = 2"), "Two."]))
    text = export(session, "calls.py", format="peter").read_text()
    calls, ns = [], {}

    def stand_in(prompt, **options):
        calls.append((prompt, options))
        return lambda prompt: calls.append((prompt, {}))

    exec(text.replace("from pyptr import peter", ""), {"peter": stand_in}, ns)
    told = {"model": "fake/scripted", "mode": "edits"}
    assert calls == [("Make x\nas 'one'", told), ("Double it", {})]
    assert "# x = 1\n# x" in text and "x" not in ns


def test_export_of_the_calls_gives_the_same_objects():
    """The data of a call is named again, so a script without it fails and does not ask about nothing."""
    session = peter("Sum them", ns={}, model=fake([py("total = sum(rows)"), "Done."]), rows=[1, 2], thinking="low")
    session("Double it", model=fake([py("total *= 2"), "Done."]))
    text = export(session, "calls.py", format="peter").read_text()
    assert (
        "session1 = peter(\n    'Sum them',\n    rows,\n    model='fake/scripted'" in text and "thinking='low'" in text
    )
    assert "session1 = session1(\n    'Double it',\n)" in text
    compile(text, "calls.py", "exec")


@pytest.mark.parametrize("name", ["a.ipynb", "a.py", "a.qmd"])
def test_a_chat_that_goes_on_in_a_file_replaces_nothing(name):
    """Prompts typed in the chat are new ones, also when the chat was started by a script and says the same again."""
    from pyptr._session import Input, Session

    def typed(prompts, code):
        session = Session({}, model=fake([item for x in code for item in (py(x), "Done.")]))
        for prompt in prompts:
            session.put(Input("prompt", prompt))
            session.go()

    chat = {"__name__": "pyptr._console.chat", "typed": typed}
    exec("def prompt(*given): typed(*given)", chat)
    script = {"prompt": chat["prompt"]}
    exec(compile("def main(*given): prompt(*given)", "/usr/local/bin/pyptr", "exec"), script)
    record(name)
    script["main"](["Load", "Go on"], ["a = 1", "b = 1"])
    record(False)
    record(name)
    script["main"](["Load it all", "Go on"], ["a = 2", "b = 2"])
    path = _config.project_root() / name
    assert [cell["source"] for cell in cells(path, "code")] == ["a = 1", "b = 1", "a = 2", "b = 2"]


def test_a_carriage_return_ends_a_line_of_code(tmp_path):
    code = "a = 1\rb = 2\r"
    stopped = ask(py(code + "import time\rtime.sleep(60)", timeout=2), "Done.")
    assert [cell["source"] for cell in cells(stopped.notebook, "code")] == ["a = 1\nb = 2\nimport time"]
    assert "time.sleep(60)" in cells(stopped.notebook, "not_run")[0]["source"]
    wrong = ask(py(code + "1 / 0"), "Done.")
    ns = {}
    exec(export(wrong, tmp_path / "wrong.py").read_text(encoding="utf-8"), ns)  # the error is let pass
    assert (ns["a"], ns["b"]) == (1, 2)


# ---------------------------------------------------------------- what an output may hold


def recorded_output(data):
    (output,) = _notebook._outputs(
        [{"output_type": "display_data", "metadata": {}, "data": {"text/plain": "x"} | data}]
    )
    return output["data"]


def test_the_table_of_a_frame_stays_in_the_recording():
    pandas = pytest.importorskip("pandas")
    plain = pandas.DataFrame({"a": [1, 2], "b": ["<b>x", "c:\\url(x)"]})
    levels = plain.set_index(["a", "b"]).assign(c=pandas.array([1, None], dtype="Int64"))
    levels.columns = pandas.MultiIndex.from_tuples([("u", "v")])
    for frame in (plain, levels, plain.describe()):
        assert recorded_output({"text/html": frame._repr_html_()})["text/html"] == frame._repr_html_()


def test_the_table_of_a_polars_frame_stays_in_the_recording():
    html = pytest.importorskip("polars").DataFrame({"a": [1, None], "b": ["x", "<y>"]})._repr_html_()
    assert recorded_output({"text/html": html})["text/html"] == html


@pytest.mark.parametrize(
    "html",
    [
        "<script>alert(1)</script>",
        "<img src=http://x/a.png>",
        '<td onclick="alert(1)">1</td>',
        '<td style="background:url(http://x/a)">1</td>',
        '<td style="background:ur&#108;(http://x/a.png)">1</td>',
        "<div style=\"background:image-set('http://x/a.png' 1x)\">x</div>",
        "<style>p{background:image-set('http://x/a.png' 1x)}</style>",
        "<style>@import 'http://x/a.css';</style>",
        "<b onclick=x",
        "<!-- a -->",
        "<table><tr><td>1</td></tr></table><iframe src='http://x'></iframe>",
        "<p>" + "x" * 200_000,
    ],
)
def test_html_that_could_run_or_fetch_is_not_recorded(html):
    assert recorded_output({"text/html": html}) == {"text/plain": "x"}


def test_scripts_and_svg_are_not_recorded_and_markdown_is_made_harmless():
    active = {"image/svg+xml": "<svg onload=alert(1)/>", "application/javascript": "alert(1)", "text/html": ["<b>"]}
    assert recorded_output(active | {"image/png": "AAAA"}) == {"text/plain": "x", "image/png": "AAAA"}
    assert _notebook._outputs([{"output_type": "display_data", "metadata": {}, "data": active}]) == []
    text = "<script>x</script> ![a](http://x/b.png)"
    assert recorded_output({"text/markdown": text})["text/markdown"] == defang(text) != text


def test_an_active_output_of_a_session_is_not_in_its_notebook():
    code = "class A:\n    def _repr_html_(self):\n        return '<script>alert(1)</script>'\nA()"
    path = ask(py(code), "Done.").notebook
    (output,) = cells(path, "code")[0]["outputs"]
    assert list(output["data"]) == ["text/plain"]


# ---------------------------------------------------------------- files that cannot be written


@pytest.mark.skipif(sys.platform == "win32", reason="limits of a process are of Unix")
@pytest.mark.parametrize("name", ["a.ipynb", "a.py"])
@pytest.mark.parametrize("size", [3_000, 20_000])
def test_a_cell_that_does_not_fit_on_the_disk_leaves_the_recording_whole(size, name, tmp_path):
    import resource

    book = (_notebook._Notebook if name == "a.ipynb" else _notebook._Script)(tmp_path / name, {})
    book.add([_notebook._code("code", "x = 1")])
    before = book.path.read_bytes()
    limits, handler = resource.getrlimit(resource.RLIMIT_FSIZE), signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (len(before) + 1000, limits[1]))
    try:
        with pytest.raises(OSError):
            book.add([_notebook._code("code", "x" * size)])
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
        signal.signal(signal.SIGXFSZ, handler)
    assert book.path.read_bytes() == before


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs a folder that cannot be written")
def test_a_recording_needs_no_home_folder(tmp_path, monkeypatch):
    home = tmp_path / "closed"
    home.mkdir(mode=0o555)
    monkeypatch.setattr(_config, "home", lambda: home / ".pyptr")
    book = tmp_path / "a.ipynb"
    monkeypatch.setattr(_notebook, "_bound", _notebook._Notebook(book, {}))
    recorder = _notebook._Recorder.__new__(_notebook._Recorder)
    recorder.book, recorder.lost = _notebook._Notebook(tmp_path / "b.ipynb", {}), ""
    recorder._each(lambda file: file.add([_notebook._code("code", "x = 1")]))
    assert recorder.lost == "" and [cell["source"] for cell in read(book)] == ["x = 1"]


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs a folder that cannot be written")
@pytest.mark.parametrize("name", ["a.ipynb", "a.py"])
def test_record_refuses_a_file_that_cannot_be_written(name, tmp_path):
    folder = tmp_path / "closed"
    folder.mkdir()
    folder.chmod(0o555)
    with pytest.raises(ConfigError, match="cannot be written"):
        record(folder / name)
    assert record() is None and not (folder / name).exists()


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs a folder that cannot be read")
@pytest.mark.parametrize("use", [read, record])
def test_a_file_in_a_folder_that_cannot_be_read_is_a_config_error(use, tmp_path):
    folder = tmp_path / "closed"
    folder.mkdir()
    folder.chmod(0)
    try:
        with pytest.raises(ConfigError):
            use(folder / "a.ipynb")
    finally:
        folder.chmod(0o700)


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs a folder that cannot be written")
def test_a_recording_that_is_only_replayed_need_not_be_writable(tmp_path, monkeypatch):
    folder = tmp_path / "closed"
    folder.mkdir()
    record(folder / "a.ipynb")
    ask("Done.")
    record(False)
    (folder / "a.ipynb").chmod(0o444)
    folder.chmod(0o555)
    monkeypatch.setenv("PYPTR_REPLAY", "replay")
    record(folder / "a.ipynb")
    model = fake(["Not this."])
    assert peter("Go", ns={}, model=model).text == "Done." and not model.requests


def test_scrub_and_the_recorder_take_the_same_lock(monkeypatch):
    held = []
    real = _notebook._alone
    monkeypatch.setattr(_notebook, "_alone", lambda path: held.append(path.suffix) or real(path))
    ask("Done.")
    assert ".ipynb" in held


# ---------------------------------------------------------------- the import of peter


@pytest.mark.parametrize("name", ["a.ipynb", "a.py"])
def test_a_cell_put_before_others_has_its_import_above_it(name, tmp_path):
    book = (_notebook._Notebook if name == "a.ipynb" else _notebook._Script)(tmp_path / name, {})
    first, second = _notebook._code("code", "a = 1"), _notebook._code("code", "b = bool(peter)")
    book.add([first])
    book.add([second])
    book.add([_notebook._code("code", "a = bool(peter)")], first["id"])
    assert [cell["source"] for cell in read(book.path)] == [
        "from pyptr import peter",
        "a = bool(peter)",
        "a = 1",
        "from pyptr import peter",
        "b = bool(peter)",
    ]


@pytest.mark.parametrize("name", ["a.ipynb", "a.py"])
def test_an_import_in_code_of_the_model_does_not_count_for_a_later_process(name, tmp_path):
    kind = _notebook._Notebook if name == "a.ipynb" else _notebook._Script
    kind(tmp_path / name, {}).add([_notebook._code("code", "from pyptr import peter\na = 1")])
    kind(tmp_path / name, {}).add([_notebook._code("code", "b = bool(peter)")])
    assert [cell["source"] for cell in read(tmp_path / name)][1:] == ["from pyptr import peter", "b = bool(peter)"]


def test_the_format_of_an_export_is_named():
    with pytest.raises(TypeError):
        export("a.ipynb", "b.py", "peter")


@pytest.mark.parametrize("mark", ["", '<!-- pyptr {"kind": "answer"} -->\n'])
def test_the_options_of_a_quarto_chunk_count(mark):
    text = (
        "```{python}\nx = 1\n```\n\n```{python}\n#| echo: true\n#| eval: false\ny = 1\n```\n\n"
        "```{python}\n#| echo: false\n#|error:  True\n1 / 0\n```\n"
    )
    code = [cell for cell in _notebook._script_cells(mark + text, ".qmd") if cell["cell_type"] == "code"]
    assert [_notebook.failed(cell) for cell in code] == [False, True] and code[1]["source"].endswith("1 / 0")


@pytest.mark.parametrize("name", ["b.ipynb", "b.qmd", "b.IPYNB"])
def test_an_export_is_not_named_as_a_notebook(name):
    path = ask("One.").notebook
    with pytest.raises(ConfigError, match=r"writes a Python script[^$]*ends in \.py"):
        export(path, name)
    assert not os.path.exists(name)


def test_a_recording_of_a_later_format_is_refused(tmp_path):
    path = ask("One.").notebook
    book = json.loads(path.read_text(encoding="utf-8"))
    book["metadata"]["pyptr"]["format"] = 99
    later = tmp_path / "later.ipynb"
    later.write_text(json.dumps(book), encoding="utf-8")
    before = later.read_bytes()
    for use in (record, pyptr.replay, pyptr.turns, export):
        with pytest.raises(ConfigError, match=r"recorded by a newer pyptr \(format 99\)"):
            use(later)
    assert record() is None and later.read_bytes() == before


@pytest.mark.parametrize("metadata", [None, {}, {"pyptr": None}, {"pyptr": {}}, {"pyptr": {"format": "2"}}, []])
def test_a_notebook_without_our_metadata_is_read(metadata, tmp_path):
    book = {"cells": [], "nbformat": 4, "nbformat_minor": 5} | ({} if metadata is None else {"metadata": metadata})
    (tmp_path / "mine.ipynb").write_text(json.dumps(book), encoding="utf-8")
    assert read(tmp_path / "mine.ipynb") == []


@pytest.mark.parametrize("cost", [0.25, None])
def test_the_cost_of_a_route_that_runs_its_tools_is_in_the_recording(cost):
    class Route(type(fake())):
        """It tells what all of its steps cost at the end, as the Claude Code one does."""

        runs_tools = True

        def models(self):
            return [replace(model, price_in=None, price_out=None) for model in super().models()]

        def stream(self, request):
            call = ToolCall("c1", "python", {"code": "x = 1"})
            yield Message("assistant", [call], "fake", "scripted", stop_reason="tool_use")
            result = request.options["call_tool"](call)
            yield Message("tool", list(result.content), tool_call_id=call.id, tool_name=call.name)
            usage = Usage(input=1, output=1, cost=cost)
            yield Message("assistant", [Text("Done.")], "fake", "scripted", stop_reason="stop", usage=usage)

    session = peter("Go", ns={}, model=Route(["-"], "fake", "chat"))
    (answer,) = cells(session.notebook, "answer")
    assert _notebook.about(answer)["cost"] == cost == pyptr.turns(session.notebook)[0]["cost"]
