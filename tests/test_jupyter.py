"""The notebook front end, without a browser: a fake kernel records what is shown, and one test drives a real one."""

from __future__ import annotations

import base64
import contextvars
import queue
import random
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from pyptr import _config, _gateway, _jupyter, _store
from pyptr._errors import BudgetExceeded, Cancelled, ConfigError
from pyptr._gateway import peter
from pyptr._jupyter import (
    BLOCKS,
    ConsoleUI,
    NotebookUI,
    Stopped,
    _here,
    _magic,
    _questions,
    _quoted,
    chat,
    go_on_with,
    shown,
    ui,
)
from pyptr._providers.fake import fake
from pyptr._team import parallel
from pyptr._types import Approval, EvalResult, Event, Image, Message, Question, Text, Thinking, ToolResult

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)

# ---------------------------------------------------------------- a kernel that only records


class Pub:
    """Applies display and update messages as a notebook does. `where` is a context variable, as in ipykernel 7."""

    def __init__(self):
        self.messages, self.outputs, self.where = [], {}, contextvars.ContextVar("parent", default="lost")

    def publish(self, data, metadata=None, *, transient=None, update=False):
        id = transient["display_id"] if transient else f"other {len(self.messages)}"
        assert update == (id in self.outputs)
        self.messages.append((id, update, dict(data), self.where.get()))
        self.outputs[id] = dict(data)

    def clear_output(self, wait=False):
        self.outputs.clear()

    @property
    def shown(self):
        return [data.get("text/markdown") or next(iter(data)) for data in self.outputs.values()]


class Wire:
    """jupyter_client's Session with its stdin socket: `person(request)` gives the replies to a question."""

    def __init__(self, person):
        self.person, self.replies, self.asked, self.n = person, queue.SimpleQueue(), [], 0

    def send(self, socket, kind, content, parent, ident=None):
        assert (socket, kind, ident) == (self, "input_request", b"me")
        self.n += 1
        request = {"header": {"msg_id": f"ask-{self.n}"}, "content": content, "parent": parent}
        self.asked.append(content["prompt"])
        for reply in self.person(request) or ():
            self.replies.put(reply)
        return request

    def recv(self, socket):
        try:
            return b"me", self.replies.get_nowait()
        except queue.Empty:
            return None, None

    def poll(self, ms):
        time.sleep(0.002)


def reply(value, to=None):
    return {"parent_header": {"msg_id": to} if to else {}, "content": {"value": value}}


class Notebook:
    def __init__(self):
        self.pub, self.stdin, self.cell_id, self.n, self.client = Pub(), True, "a1", 1, ""
        self.answers = []
        self.wire = Wire(self.answer)
        self.shell = SimpleNamespace(
            display_pub=self.pub,
            user_ns={},
            kernel=SimpleNamespace(stdin_socket=self.wire, session=self.wire, _parent_ident={"shell": b"me"}),
        )
        self.shell.kernel.get_parent = lambda: self.parent

    @property
    def parent(self):
        return {
            "header": {"msg_id": f"cell-{self.n}{self.client}", "msg_type": "execute_request"},
            "content": {"allow_stdin": self.stdin},
            "metadata": {"cellId": self.cell_id},
        }

    def answer(self, request):
        given = self.answers.pop(0)
        if callable(given):
            return given(request)
        return [reply(given, request["header"]["msg_id"])]

    def ui(self, session=None):
        session = session or SimpleNamespace(
            state={}, turns=1, model="fake/scripted", usage=SimpleNamespace(rows=[]), _run=None
        )
        return NotebookUI(session, self.shell, self.parent)


@pytest.fixture
def notebook(monkeypatch):
    note = Notebook()
    # Not through IPython: the evaluator would need a complete shell.
    monkeypatch.setattr(_jupyter, "_workspace", SimpleNamespace(shell=lambda: note.shell))
    monkeypatch.setattr(_jupyter, "_current", None)
    monkeypatch.setattr(_jupyter, "_before", None)
    monkeypatch.setattr(_jupyter, "_owned", "")
    monkeypatch.setattr(_jupyter, "_displays", {})
    monkeypatch.setattr(_jupyter, "_tail", None)
    note.pub.where.set("here")
    monkeypatch.setitem(_config.DEFAULTS, "record", False)
    before = signal.getsignal(signal.SIGINT)
    yield note
    assert signal.getsignal(signal.SIGINT) == before
    assert not _jupyter._boxes.locked()


def code(text):
    return {"name": "python", "args": {"code": text}}


def text(front, *deltas):
    for delta in deltas:
        front.emit(Event("text", data={"delta": delta}))


def start(front, code="x = 1", id="c1", name="python"):
    args = {"code": code} if name == "python" else {"path": code}
    front.emit(Event("tool_start", data={"id": id, "name": name, "args": args, "preview": code.partition("\n")[0]}))


def end(front, output="", id="c1", *, images=(), failed=False, refused=False, elapsed=1.94):
    value = EvalResult("ok", images=list(images))
    result = ToolResult([Text(output)], is_error=failed, value=value)
    front.emit(Event("tool_end", data={"id": id, "result": result, "elapsed": elapsed, "refused": refused}))


# ---------------------------------------------------------------- where it applies


def test_only_in_a_cell_of_a_kernel(monkeypatch):
    session = SimpleNamespace(state={}, turns=0)
    monkeypatch.delitem(sys.modules, "IPython", raising=False)
    assert ui(session) is None and not shown(session)
    note = Notebook()
    for shell in (None, SimpleNamespace()):  # no IPython shell; the terminal's
        monkeypatch.setitem(sys.modules, "IPython", SimpleNamespace(get_ipython=lambda shell=shell: shell))
        assert ui(session) is None
    monkeypatch.setitem(sys.modules, "IPython", SimpleNamespace(get_ipython=lambda: note.shell))
    assert _here()[0] is note.shell
    assert isinstance(ui(session), NotebookUI)
    note.client = "_123_7"  # the end of an id of jupyter_client
    assert isinstance(ui(session), ConsoleUI)
    note.stdin = False  # nbclient, which makes a notebook
    assert not isinstance(ui(session), ConsoleUI)
    note.shell.kernel.get_parent = dict  # between two cells
    assert ui(session) is None
    note.shell.kernel.get_parent = lambda: {"header": {"msg_type": "comm_msg"}, "content": {}}
    assert ui(session) is None


def test_import_is_light():
    code = (
        "import sys, pyptr._jupyter\n"
        "print([m for m in ('httpx2', 'rich', 'prompt_toolkit', 'yaml', 'asyncio', 'numpy', 'pandas', 'IPython', "
        "'markdown_it') if m in sys.modules])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


# ---------------------------------------------------------------- blocks


def test_text_and_calls_alternate(notebook):
    front = notebook.ui()
    text(front, "I look at ", "the *data*.")
    start(front, "df.head()\ndf.shape")
    end(front, "(3, 2)")
    text(front, "Three rows.")
    front.emit(Event("message", data={}))
    first, fold, last = notebook.pub.shown
    assert (first, last) == ("I look at the *data*.", "Three rows.")
    assert fold == (
        "<details><summary>python · df.head() · 1.9 s</summary>\n\n```python\ndf.head()\ndf.shape\n```\n\n---\n\n"
        "```\n(3, 2)\n```\n\n</details>"
    )
    ids = [id for id, *_ in notebook.pub.messages]
    assert ids == sorted(ids, key=list(notebook.pub.outputs).index)  # a finished display never changes


def test_updates_are_throttled_and_plain_text_comes_last(notebook, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(_jupyter.time, "monotonic", lambda: clock[0])
    front = notebook.ui()
    for _ in range(200):  # 2 seconds
        clock[0] += 0.01
        text(front, "word ")
    front.emit(Event("message", data={}))
    messages = notebook.pub.messages
    assert 15 <= len(messages) <= 21
    assert [update for _, update, *_ in messages] == [False] + [True] * (len(messages) - 1)
    assert [list(data) for _, _, data, _ in messages[:-1]] == [["text/markdown"]] * (len(messages) - 1)
    assert messages[-1][2] == {"text/markdown": "word " * 200, "text/plain": "word " * 200}


def test_plain_text_has_no_html(notebook):
    front = notebook.ui()
    text(front, "Is a < b, for $5?")
    start(front, "f(a, '<b>')")
    call = notebook.pub.messages[-1][2]
    assert call["text/plain"] == "python · f(a, '<b>') · running\n\nf(a, '<b>')"
    notebook.answers = ["y"]
    front.approve(Approval("python", "f", detail="f(a, '<b>')", reason="it changes a"))
    asked = next(data for _, _, data, _ in notebook.pub.messages if "waiting" in data["text/markdown"])
    assert "f(a, '<b>')" in asked["text/plain"] and "It needs your approval: it changes a." in asked["text/plain"]
    end(front, "3")
    front.emit(Event("notice", data={"text": "a < b", "level": "info"}))
    plain = [data["text/plain"] for data in notebook.pub.outputs.values()]
    assert plain[0] == "Is a < b, for $5?" and plain[1].endswith(" s\n\nf(a, '<b>')\n\n3") and plain[2] == "a < b"


def test_blank_text_makes_no_block(notebook):
    front = notebook.ui()
    text(front, "\n", " ")
    start(front)
    end(front)
    assert len(notebook.pub.outputs) == 1


def test_titles_and_states(notebook):
    front = notebook.ui()
    start(front, "x = '<b>' " + "+ y" * 40)
    assert "· running</summary>" in notebook.pub.shown[0]
    end(front, "[Error]", failed=True, elapsed=0.04)
    start(front, "rm()", id="c2")
    end(front, "not run", id="c2", refused=True)
    start(front, "a/b.py", id="c3", name="read")
    end(front, "text", id="c3")
    failed, refused, read = notebook.pub.shown
    title = failed.partition("</summary>")[0]
    assert title.startswith("<details><summary>python · x = &#x27;&lt;b&gt;&#x27; + y") and title.endswith(
        "… · failed · 0.0 s"
    )
    assert "<summary>python · rm() · refused</summary>" in refused
    assert "<summary>read · a/b.py · 1.9 s</summary>" in read and '```\n{\n  "path": "a/b.py"\n}\n```' in read


def test_a_fence_is_longer_than_what_it_holds(notebook):
    assert _quoted("a ```` b", "python", False) == "`````python\na ```` b\n`````"
    front = notebook.ui()
    start(front, "s = '''\n```\n<script>x</script>\n'''")
    end(front, "```\n<img src=x onerror=y>")
    from markdown_it import MarkdownIt

    tokens = MarkdownIt().parse(notebook.pub.shown[0])
    raw = [token.content for token in tokens if token.type == "html_block"]
    assert [token.type for token in tokens if token.type in ("fence", "hr")] == ["fence", "hr", "fence"]
    assert len(raw) == 2 and raw[1].strip() == "</details>" and "script" not in raw[0].partition("</summary>")[2]


def test_model_text_is_defanged_at_every_draw(notebook):
    front = notebook.ui()
    front._every = 0
    for piece in ("See <scr", "ipt>alert(1)</scr", "ipt> and `a<b>c`", "\n\n```\n<b>\n```"):
        text(front, piece)
    front.emit(Event("message", data={}))
    for _, _, data, _ in notebook.pub.messages:
        assert "<script" not in data["text/markdown"]
    assert "&lt;script>alert(1)" in notebook.pub.shown[0]


def test_calls_of_agent_code_stay_inside_its_fold(notebook):
    front = notebook.ui()
    start(front)
    start(front, "inner", id="c1/1", name="sh")
    end(front, id="c1/1")
    end(front)
    assert len(notebook.pub.shown) == 1 and "x = 1 · 1.9 s" in notebook.pub.shown[0]


def test_figures_are_shown_once_and_rich_html_never(notebook):
    front = notebook.ui()
    start(front, "plot()")
    front.emit(
        Event(
            "tool_end",
            data={
                "id": "c1",
                "elapsed": 1.0,
                "refused": False,
                "result": ToolResult(
                    [Text("a figure"), Image(PNG)],
                    value=EvalResult(
                        "ok",
                        images=[Image(PNG), Image(PNG), Image(b"<svg onload=x>", "image/svg+xml")],
                        outputs=[{"output_type": "execute_result", "data": {"text/html": "<script>x</script>"}}],
                    ),
                ),
            },
        )
    )
    text(front, "Done.")
    front.emit(Event("message", data={}))
    kinds = [list(data) for data in notebook.pub.outputs.values()]
    assert kinds == [["text/markdown", "text/plain"]] + [["image/png", "text/plain"]] * 2 + [kinds[0]]
    assert base64.b64decode(list(notebook.pub.outputs.values())[1]["image/png"]) == PNG
    assert not any("text/html" in data or "script" in str(data) for _, _, data, _ in notebook.pub.messages)


def test_after_forty_blocks_one_display_is_shared(notebook):
    front = notebook.ui()
    for i in range(60):
        text(front, f"text {i}")
        start(front, f"f({i})", id=f"c{i}")
        end(front, f"out {i}", id=f"c{i}")
    assert len(notebook.pub.outputs) == BLOCKS
    last = notebook.pub.shown[-1]
    assert last.count("<details>") == 41 and "text 20" in last and "text 59" in last
    assert last.index("text 58") < last.index("f(58)") < last.index("text 59")


def test_a_shared_display_holds_no_html_of_others(notebook):
    """There an open fence of one text would turn the code of the next one into HTML."""
    front = notebook.ui()
    for i in range(BLOCKS + 5):
        text(front, "```\nopen <i>" if i % 2 else "![x](https://example.org/a.png)")
        front.emit(Event("message", data={}))
        start(front, "a = '````'\nb = '<script>x</script>'", id=f"c{i}")
        end(front, "```\n<img src=x onerror=y>", id=f"c{i}")
    last = notebook.pub.shown[-1]
    for ours in ("<details>", "</details>", "<summary>", "</summary>", "<pre>", "</pre>"):
        last = last.replace(ours, "")
    assert "script" in last and "![x](https:" not in last and not _jupyter._TAG.search(last)


def test_a_shared_display_does_not_grow_without_end(notebook):
    front = notebook.ui()
    for i in range(BLOCKS + 200):
        start(front, "x" * 3000, id=f"c{i}")
        end(front, id=f"c{i}")
    text(front, "The answer.")
    front.emit(Event("run_end", data={"status": "done"}))
    assert BLOCKS < len(notebook.pub.outputs) <= _jupyter.LAST and "The answer." in notebook.pub.shown[-1]
    assert max(len(shown) for shown in notebook.pub.shown) < _jupyter.SHARED + 4000


def test_an_answered_box_is_an_output_too(notebook):
    """JupyterLab hides what follows 50 outputs, and a hidden question cannot be answered."""
    notebook.answers = ["y"] * 60
    front = notebook.ui()
    for i in range(60):
        front.approve(Approval("python", f"changes x{i}", "manual mode asks", f"x{i} = 1"))
    assert len(notebook.pub.outputs) < 25 and "x59 = 1" in notebook.pub.shown[-1]


def test_nothing_of_others_is_live_in_any_block(notebook):
    """Random text of the model, code, output and questions: a browser finds no HTML in it but pyptr's own."""
    from markdown_it import MarkdownIt

    pieces = [*"`~<>$|#-_*[]()!\\ \n", "\n\n", "```", "~~~\n", "    ", "> ", "- ", "<script>", "</pre>", "</details>"]
    pieces += ["<img src=x onerror=y>", "<!--", "<div>", "</div>", "&lt;", "é", "\u2028", "\r", "a", "![x](http://e)"]
    draw = random.Random(7)
    ours = re.compile(r"</?(?:details|summary|pre|div|small|span)>|<br>|<details open>")

    def some():
        return "".join(draw.choice(pieces) for _ in range(draw.randrange(1, 14)))

    for round in range(8):
        notebook.n += 1
        front = notebook.ui()
        for i in range(25 if round % 2 else 5):  # the last of many share a display
            text(front, some())
            front.emit(Event("message", data={}))
            notebook.answers = ["y"]
            front.approve(Approval("python", some(), some(), some()))
            start(front, some(), id=f"c{i}")
            notebook.answers = ["x"]
            front.ask([Question(some(), [some()])])
            end(front, some(), id=f"c{i}")
            front.emit(Event("notice", data={"text": some(), "level": "info"}))
    seen = {data["text/markdown"] for _, _, data, _ in notebook.pub.messages}
    assert len(seen) > 700
    for block in seen:
        for token in MarkdownIt().enable("table").parse(block):
            for each in (token, *(token.children or ())):
                assert each.type != "image", block  # the browser would load it
                if each.type in ("html_block", "html_inline"):
                    assert not re.search("<[a-zA-Z/!?]", ours.sub("", each.content)), block


def test_dollars_are_no_formula(notebook):
    """JupyterLab typesets what stands between two of them, also in HTML."""
    notebook.answers = [lambda request: [reply("n", request["header"]["msg_id"])]] * 2
    front = notebook.ui()
    front.approve(Approval("sh", "echo $HOME $PATH", "it costs $1 or $2", "echo $HOME $PATH"))
    front.emit(Event("notice", data={"text": "$a$", "level": "info"}))
    for block in (data["text/markdown"] for _, _, data, _ in notebook.pub.messages):
        assert "$" not in block.replace("```\necho $HOME $PATH\n```", "")
    assert "$" not in _quoted("$a < $b", "", True)


@pytest.mark.parametrize(
    ("said", "stays"),
    [
        ("$5 and $6", "D5 and D6"),
        (r"\$5 and \$6", "D5 and D6"),
        ("$5-$6", "D5-D6"),
        ("Set $HOME, then $PATH.", "Set DHOME, then DPATH."),
        ("Set $HOME, not `$PATH`, for $5", "Set DHOME, not `$PATH`, for D5"),
        ("It is $x_1$, for $5.", "It is $x_1$, for D5."),
        ("$$a = 5$$ and `$5 $6`", "$$a = 5$$ and `$5 $6`"),
        ("```sh\necho $A $B\n```\n$1, $2", "```sh\necho $A $B\n```\nD1, D2"),
        ("[a](http://b/?$top=1) for $5", "[a](http://b/?$top=1) for D5"),
    ],
)
def test_prices_are_no_formula(notebook, said, stays):
    text(notebook.ui(), said)
    assert notebook.pub.shown == [stays.replace("D", "<span>&#36;</span>")]


def test_many_runs_in_one_cell_share_the_displays(notebook):
    model = fake(lambda request: "Text.")
    for _ in range(BLOCKS):
        peter("Go", model=model, ns={})
    assert len(notebook.pub.outputs) == _jupyter.LAST  # JupyterLab shows 50
    last = notebook.pub.shown[-1]
    assert last.count("done · ") == last.count("Text.") > 10 and last.endswith("</small></div>")
    notebook.n, before = 2, len(notebook.pub.outputs)
    peter("Go", model=model, ns={})
    assert len(notebook.pub.outputs) == before + 2


def test_control_characters(notebook):
    front = notebook.ui()
    start(front, "x\u202ey")
    end(front, "\x1b[31mred\x1b[0m\nline")
    fold = notebook.pub.shown[0]
    assert "\x1b" not in fold and "\u202e" not in fold and "x<U+202E>y" in fold and "red\nline" in fold


def test_a_fold_shows_a_long_output_as_the_model_read_it(notebook):
    long = "print('x' * 5000)\nfor i in range(3000):\n    print(i)"
    said = peter("Go", model=fake([code(long), "Done."]), ns={}).messages[-2].text
    fold = notebook.pub.shown[0]
    assert said in fold and fold.count(" omitted ...]") == 1 and "All 3001 lines: peter.out(" in fold


def test_lines_of_pyptr_wait_for_the_call(notebook):
    front = notebook.ui()
    text(front, "Hello")
    front.emit(Event("retry", data={"attempt": 1, "delay": 2.0, "reason": "busy\n<b>"}))
    start(front)
    front.emit(Event("notice", data={"text": "![x](http://evil)", "level": "info"}))
    assert len(notebook.pub.shown) == 3
    end(front)
    front.emit(Event("compact", data={"tokens_before": 90_000, "tokens_after": 12_000, "summary": "s"}))
    assert [each for each in notebook.pub.shown if each.startswith("<div>")] == [
        "<div><small>Trying again in 2 s: busy &lt;b&gt;</small></div>",
        "<div><small>![x](http://evil)</small></div>",  # inside a block of HTML it is no image
        "<div><small>compacted · 90k to 12k tokens</small></div>",
    ]


# ---------------------------------------------------------------- questions

REMOVE = Approval("python", "delete a.csv", "it deletes a file", "os.remove('a.csv')", 3, "write(a.csv)")


@pytest.mark.parametrize(
    ("typed", "allow", "scope", "said"),
    [
        ("y", True, "once", None),
        ("a", True, "session", None),
        ("p", True, "always", None),
        ("n", False, "once", None),
        ("no, use a copy", False, "once", "use a copy"),
        ("", False, "once", None),  # also Escape in VS Code
    ],
)
def test_approvals(notebook, typed, allow, scope, said):
    notebook.answers = [typed]
    front = notebook.ui()
    start(front, "os.remove('a.csv')")
    seen = []
    notebook.wire.person = lambda request, answer=notebook.answer: (
        seen.append(notebook.pub.shown[-1]) or answer(request)
    )
    answer = front.approve(REMOVE)
    assert (answer.allow, answer.scope, answer.text) == (allow, scope, said)
    assert len(notebook.wire.asked) == 1 and notebook.wire.asked[0].startswith("Allow it? y yes")
    assert "<details open><summary>python · delete a.csv · waiting for you</summary>" in seen[0]
    assert seen[0].count("os.remove") == 1 and "It needs your approval: it deletes a file." in seen[0]
    assert "· running</summary>" in notebook.pub.shown[-1]  # the same display goes on
    end(front)
    assert len(notebook.pub.shown) == 1


def test_an_approval_inside_other_code_shows_both(notebook):
    notebook.answers = ["what", "y"]
    front = notebook.ui()
    start(front, "clean()")
    asked = []
    notebook.wire.person = lambda request, answer=notebook.answer: (
        asked.append(notebook.pub.shown[-1]) or answer(request)
    )
    assert front.approve(REMOVE).allow
    assert "python · clean() · running" in asked[0] and "delete a.csv · waiting for you" in asked[0]
    assert notebook.wire.asked[1] == "Please answer y, a, p or n: "


def test_an_approval_says_once_and_in_full_what_it_is_about(notebook):
    notebook.answers = ["what", "y"]
    front = notebook.ui()
    summary = "deletes data/raw/measurements_2024.csv, writes data/clean/measurements_2024.csv"
    front.approve(Approval("python", summary, detail="clean()", reason="it deletes a file"))
    asked = [data for _, _, data, _ in notebook.pub.messages if "waiting" in data["text/markdown"]]
    assert len(asked) == 2
    for data in asked:
        assert f"<summary>python · {summary} · waiting for you</summary>" in data["text/markdown"]
        assert data["text/markdown"].count(summary) == data["text/plain"].count(summary) == 1


def test_an_approval_of_an_empty_file_is_one_fold(notebook):
    notebook.answers = ["y"]
    front = notebook.ui()
    start(front, "a.csv", name="write")
    front.approve(Approval("write", "write data/a.csv", "manual mode asks before this"))
    asked = next(data["text/markdown"] for _, _, data, _ in notebook.pub.messages if "waiting" in str(data))
    assert asked.count("<details") == asked.count("write data/a.csv") == 1


def test_a_question_without_a_call_stays(notebook):
    """`session.wait()` asks what a background session wants to know."""
    notebook.answers = ["n", "2"]
    front = notebook.ui()
    front.approve(REMOVE)
    assert front.ask([Question("Which <b>one</b>?", ["left", "right"])]) == ["right"]
    approval, question = notebook.pub.shown
    assert "delete a.csv · refused" in approval
    assert question == "<div>Which &lt;b&gt;one&lt;/b&gt;?<br>1  left<br>2  right</div>"
    assert notebook.pub.messages[-2][2]["text/markdown"] == question  # while it waited


def test_a_call_that_asks_has_the_question_as_its_title(notebook):
    ask = {
        "name": "ask",
        "args": {"questions": [{"question": "Which one?", "options": ["a", "b"]}, {"question": "Why?"}]},
    }
    drawn = []
    notebook.answers = [lambda request: drawn.append(notebook.pub.shown[-1]) or [reply("1")], "So."]
    run_of(notebook, [ask, "Done."])
    assert "<summary>ask · Which one? · waiting for you</summary>" in drawn[0]
    assert "<summary>ask · Which one? · 0." in notebook.pub.shown[0]


def test_a_question_with_blank_lines_is_no_markdown(notebook):
    from markdown_it import MarkdownIt

    notebook.answers = ["x"]
    notebook.ui().ask([Question("Which?\n\n![x](http://evil)\n\n# Big")])
    (token,) = MarkdownIt().parse(notebook.pub.shown[0])
    assert token.type == "html_block" and "Which?<br><br>![x](http://evil)<br><br># Big" in token.content


def test_a_question_stays_visible_until_it_is_answered(notebook):
    """A background sub-agent asks through the front end of its parent, whose model writes meanwhile."""
    asked, front, answers = threading.Event(), notebook.ui(), []
    notebook.answers = [lambda request: asked.set()]
    child = threading.Thread(target=lambda: answers.append(front.approve(REMOVE)), daemon=True)
    child.start()
    assert asked.wait(30)
    question = notebook.pub.shown[-1]
    parent = threading.Thread(
        target=lambda: (text(front, "The answer."), front.emit(Event("message", data={}))), daemon=True
    )
    parent.start()
    front.emit(Event("queue", data={"op": "add", "kind": "steer", "text": "x"}))  # a steer does not wait
    parent.join(0.2)
    assert notebook.pub.shown == [question] and "waiting for you" in question
    notebook.wire.replies.put(reply("y", "ask-1"))
    child.join(30)
    parent.join(30)
    approval, answer = notebook.pub.shown
    assert answers[0].allow and "allowed" in approval and answer == "The answer."


def test_nobody_answers_after_the_run(notebook):
    """The cell is over, so its box would never appear, and the wait for it would block every later question."""
    front = notebook.ui()
    front.emit(Event("run_start"))
    front.emit(Event("run_end", data={"status": "done"}))
    assert not front.approve(REMOVE).allow and notebook.wire.asked == []


def test_cancel_ends_a_question(notebook):
    front = notebook.ui()
    front.session._run = SimpleNamespace(cancel=threading.Event())
    notebook.answers = [lambda request: front.session._run.cancel.set()]
    assert not front.approve(REMOVE).allow


def test_a_dead_box_answers_nothing(notebook):
    """JupyterLab keeps the box of an interrupted question, and sends what is typed there."""
    notebook.wire.replies.put(reply("y", "ask-0"))  # typed before the question
    notebook.answers = [lambda request: [reply("y", "ask-0"), reply("n", request["header"]["msg_id"])]]
    assert not notebook.ui().approve(REMOVE).allow
    notebook.answers = [lambda request: [reply("y")]]  # a client that names no request
    assert notebook.ui().approve(REMOVE).allow


def test_nobody_to_ask(notebook):
    notebook.stdin = False
    front = notebook.ui()
    assert not front.can_ask and front._box("?") is None and front.secret("Key?") is None
    assert notebook.wire.asked == []


def test_a_setting_says_that_nobody_is_there(notebook):
    with _config.override(interactive=False):
        assert not notebook.ui().can_ask
    notebook.stdin = False
    with _config.override(interactive=True):  # the client has no box: a question would hang
        assert not notebook.ui().can_ask


def test_a_secret_is_hidden(notebook):
    requests = []
    notebook.answers = [lambda request: requests.append(request) or [reply("k-1", request["header"]["msg_id"])]]
    assert notebook.ui().secret("Key?") == "k-1"
    assert requests[0]["content"] == {"prompt": "Key? ", "password": True}
    assert not notebook.pub.messages


def test_a_stop_during_a_question_ends_the_run(notebook):
    notebook.answers = [lambda request: signal.raise_signal(signal.SIGINT)]
    front = notebook.ui()
    with pytest.raises(Stopped) as stopped:
        front.approve(REMOVE)
    assert stopped.value._render_traceback_() == ["stopped"]
    assert len(notebook.wire.asked) == 1 and front._box("again?") is None
    assert "refused" in notebook.pub.shown[-1]


def test_a_timeout_during_a_question_is_no_stop(notebook):
    class Late(Cancelled, KeyboardInterrupt):  # what the evaluator raises
        pass

    def late(request):
        raise Late

    notebook.answers = [late]
    front = notebook.ui()
    with pytest.raises(Late):
        front.approve(REMOVE)
    assert not front._ended


def test_questions_from_a_thread_belong_to_the_cell(notebook):
    notebook.answers = ["y"]
    front, answers = notebook.ui(), []
    thread = threading.Thread(target=lambda: answers.append(front.approve(REMOVE)), daemon=True)
    thread.start()
    thread.join()
    assert answers[0].allow and {where for *_, where in notebook.pub.messages} == {"here"}


# ---------------------------------------------------------------- the stop button


def press():
    signal.raise_signal(signal.SIGINT)


def run_of(notebook, script, prompt="Go", **options):
    """A run whose model may press the button."""
    ns = {"press": press, "seen": []}
    options = {"mode": "yolo", "ns": ns} | options
    return peter(prompt, model=fake(script), **options)


CODE = {"name": "python", "args": {"code": "press()\nseen.append(1)"}}


def test_enter_continues(notebook):
    notebook.answers = [""]
    session = run_of(notebook, [CODE, "Finished."])
    assert session.status == "done" and session.ns["seen"] == [1]
    assert notebook.wire.asked == [_jupyter.PAUSED_TEXT + " "]


def test_text_steers(notebook):
    notebook.answers = ["use the median"]
    model = fake([CODE, "Finished."])
    session = peter("Go", model=model, mode="yolo", ns={"press": press, "seen": []})
    assert session.status == "done" and session.ns["seen"] == [1]
    assert "use the median" in model.requests[1].messages[-1].text
    assert "<div><small>↳ use the median</small></div>" in notebook.pub.shown


@pytest.mark.parametrize("answer", ["\t", " \x04\n", "\u00a0"])
def test_blanks_are_no_steer(notebook, answer):
    notebook.answers = [answer]
    session = run_of(notebook, [CODE, "Finished."])
    assert session.status == "done" and "· 0." in notebook.pub.shown[0]


@pytest.mark.parametrize("answer", ["stop", lambda request: press()], ids=["the word", "a second press"])
def test_stop_ends_the_run(notebook, answer):
    notebook.answers = [answer]
    with pytest.raises(Stopped):
        run_of(notebook, [CODE, "never"])
    session = _jupyter._current
    assert session.status == "aborted" and session.ns["seen"] == []
    assert "· stopped · " in notebook.pub.shown[0] and notebook.pub.shown[-1].startswith(
        "<div><small>stopped · pyptr.last() has the"
    )


def test_stop_while_the_model_answers(notebook):
    def reply(request):
        press()
        return "never"

    notebook.answers = ["stop"]
    with pytest.raises(Stopped):
        run_of(notebook, reply)


@pytest.mark.parametrize("why", ["nobody", "vscode"])
def test_the_first_press_ends_the_run(notebook, why):
    notebook.stdin = why != "nobody"
    notebook.cell_id = "vscode-notebook-cell:/a.ipynb#x" if why == "vscode" else "a1"
    with pytest.raises(Stopped):
        run_of(notebook, [CODE, "never"])
    assert notebook.wire.asked == []


def test_a_press_while_a_thread_asks_ends_both(notebook):
    """The thread waits for the box, and the code waits for the thread."""
    asked = threading.Event()
    notebook.answers = [lambda request: asked.set()]
    front = notebook.ui()
    front._begin()
    answers = []
    thread = threading.Thread(target=lambda: answers.append(front.approve(REMOVE)), daemon=True)
    thread.start()
    assert asked.wait(30)
    with pytest.raises(Stopped):
        press()
        thread.join(30)
    thread.join(30)
    assert not thread.is_alive() and not answers[0].allow
    front._end("aborted")


def test_a_stopped_question_in_a_cell_of_the_magic_is_removed(notebook, monkeypatch):
    for owned in ("cell-1", ""):
        monkeypatch.setattr(_jupyter, "_owned", owned)
        notebook.pub.outputs = {"box": {"stdin": ""}}
        notebook.answers = [lambda request: press()]
        with pytest.raises(Stopped):
            run_of(notebook, ["Text.", CODE][::-1])
        assert ("box" in notebook.pub.outputs) is not bool(owned)
        assert notebook.pub.shown[-1].startswith("<div><small>stopped · pyptr.last() has the")


def test_a_stop_keeps_what_the_cell_showed_before(notebook, monkeypatch):
    """`until=` and the chat make several runs in one cell."""
    monkeypatch.setattr(_jupyter, "_owned", "cell-1")
    run_of(notebook, ["The first answer."])
    notebook.answers = [lambda request: press()]
    with pytest.raises(Stopped):
        run_of(notebook, [CODE, "never"])
    assert notebook.pub.shown[0] == "The first answer." and len(notebook.pub.shown) == 4


# ---------------------------------------------------------------- two consoles


@pytest.fixture(params=["positron", "jupyter console"])
def console(notebook, monkeypatch, request):
    """Positron's kernel says `console`. The ids of the requests tell the other one. No request names a cell."""
    notebook.cell_id = None
    if request.param == "positron":
        notebook.shell.session_mode = "console"
    else:
        notebook.client = "_123_7"
    monkeypatch.setenv("COLUMNS", "77")
    return notebook


def is_positron(console):
    return not console.client


def test_the_console_shows_rows_and_no_display(console, capsys):
    session = run_of(console, [code("n = 2\nprint('one\\n' * 20)"), "It is **two**."])
    out = capsys.readouterr().out
    assert "python" in out and "It is " in out and "done · fake/scripted · 2 requests" in out
    assert "more lines)" in out and "ctrl-o" not in out
    assert ("\x1b[J" in out) is is_positron(console)  # nothing is drawn over in the other one
    assert not console.pub.messages and shown(session)


def test_a_figure_stands_alone_in_the_console(console, capsys):
    """For the Plots pane. The row that is drawn over is gone before it: nothing after it can reach that row."""
    front = ui(SimpleNamespace(state={}, turns=1, model="fake/scripted", _run=None))
    start(front, "plot()")
    published = []
    console.pub.publish = lambda data, **_: published.append((data, capsys.readouterr().out))
    end(front, images=[Image(PNG)])
    [(data, before)] = published
    assert list(data) == ["image/png"] and "plot()" in before
    assert before.endswith("\r\x1b[J" if is_positron(console) else "\n")


def test_a_question_in_the_console_shows_what_it_is_about(console, capsys):
    console.answers = ["n use log10"]
    session = run_of(console, [code("xs.append(1)"), "I did not."], mode="manual", ns={"xs": []})
    assert session.ns["xs"] == [] and "use log10" in session.messages[2].text
    out = capsys.readouterr().out
    assert console.wire.asked == ["  \u203a "] and out.index("append") < out.index("Allow python?")


def test_the_stop_button_in_the_console(console, capsys):
    """Positron takes the button away after one press, so a run that goes on could not be stopped."""
    console.answers = ["use the median"]
    if is_positron(console):
        with pytest.raises(Stopped):
            run_of(console, [CODE, "never"])
        assert console.wire.asked == [] and "stopped · pyptr.last() has the session" in capsys.readouterr().out
    else:
        session = run_of(console, [CODE, "Finished."])
        assert session.status == "done" and "steer> use the median" in capsys.readouterr().out


def test_a_long_chat_in_the_console(console, capsys):
    questions = [f"Question {n}" for n in range(45)]
    console.answers = [*questions, ""]
    session = peter("x", model=fake(lambda request: "The answer."), run=False, ns={})
    session._queue.clear()
    assert chat(session) is session and session.turns == 45 and not console.pub.messages
    out = capsys.readouterr().out
    assert out.count("The answer.\n") == 45 and "Question" not in out  # the console shows what was typed


def test_a_team_in_the_console(console, capsys):
    parallel({name: peter("Go", model=fake(f"Said by {name}."), run=False, ns={}) for name in "ab"})
    out = capsys.readouterr().out
    assert "Said by a." in out and "Said by b." in out and not console.pub.messages


# ---------------------------------------------------------------- runs


def test_a_run_from_start_to_end(notebook):
    session = run_of(notebook, [["I count.", {"name": "python", "args": {"code": "n = 2\nn"}}], "It is **two**."])
    first, fold, answer, status = notebook.pub.shown
    assert (first, answer) == ("I count.", "It is **two**.")
    assert "<summary>python · n = 2 · 0." in fold and "```\n2\n" in fold
    assert status.startswith("<div><small>done · fake/scripted · 2 requests · ") and status.endswith(
        " tokens</small></div>"
    )
    assert shown(session)
    notebook.n = 2
    assert not shown(session)


def test_a_replayed_cell_shows_what_the_first_run_showed(notebook, monkeypatch):
    from dataclasses import replace

    from pyptr import _evaluate
    from pyptr._notebook import record

    evaluate = _evaluate.evaluate
    drawn = [Image(PNG, "image/png")]
    monkeypatch.setattr(_evaluate, "evaluate", lambda *args, **kw: replace(evaluate(*args, **kw), images=drawn))
    monkeypatch.setitem(_config.DEFAULTS, "record", True)

    def cell(model):
        record("kept.ipynb")
        notebook.pub.outputs.clear()
        session = peter("Go", model=model, ns={})("More")
        assert shown(session)
        return [list(data) for data in notebook.pub.outputs.values()], notebook.pub.shown

    try:
        kinds, live = cell(fake([code("n = 2\nn"), "It is 2.", code("m = 3\nm"), "It is 3."]))
        notebook.n = 2
        again, played = cell(fake("never"))
    finally:
        record(False)
    assert again == kinds and "image/png" in again[1]
    assert "<summary>python · n = 2 · 0." in played[0] and "```\n2\n" in played[0]
    assert "done, replayed from a recording · fake" in played[3] and "replayed" not in str(live)


def test_a_question_after_a_replay_is_not_called_replayed(notebook, monkeypatch):
    from pyptr._notebook import record

    monkeypatch.setitem(_config.DEFAULTS, "record", True)
    try:
        record("kept.ipynb")
        peter("Go", model=fake("One."), ns={})
        record("kept.ipynb")
        session = peter("Go", model=(model := fake("Two.")), ns={})
        assert "done, replayed" in notebook.pub.shown[-1]
        session("Now ask", model=model)
    finally:
        record(False)
    assert session.text == "Two." and "done · fake" in notebook.pub.shown[-1]


def test_reasoning_is_a_fold_for_those_who_want_it(notebook, monkeypatch):
    script = [Message("assistant", [Thinking("I <b>add</b>."), Text("Two.")])]
    run_of(notebook, script)
    assert len(notebook.pub.shown) == 2 and "add" not in str(notebook.pub.shown)
    monkeypatch.setitem(_config.DEFAULTS, "verbose", "all")
    notebook.pub.outputs.clear()
    run_of(notebook, script)
    fold, answer, _ = notebook.pub.shown
    assert fold == "<details><summary>thinking · done</summary>\n\n```\nI <b>add</b>.\n```\n\n</details>"
    assert answer == "Two."


def test_a_team_shows_each_member_in_one_block(notebook):
    """The members take turns, use the same call id, and ask."""
    begun, ended = threading.Event(), threading.Event()

    def last(request):
        ended.set()
        return "# First\n<script>x</script> ![x](http://a.b/c)"

    def slow(request):
        begun.set()
        assert ended.wait(60)
        return code("open('.env').read()")

    scripts = {"a": [lambda request: begun.wait(60) and code("x = 1\nx"), last], "b": [slow, "Second."]}
    members = {name: peter("Go", model=fake(script), run=False, ns={}) for name, script in scripts.items()}
    notebook.answers = ["n"]
    open(".env", "w").close()
    _config.trust()
    team = parallel(members)
    a, b, question, status = notebook.pub.shown
    assert a.startswith("<div><b>a</b></div>\n\n") and b.startswith("<div><b>b</b></div>\n\n")
    assert "started" in a and "python · x = 1 · 0." in a and "# First\n&lt;script>" in a and "done (1/2)" in a
    assert "![" not in a and "Second" not in a and "First" not in b
    assert "refused" in b and b.index("refused") < b.index("Second.") < b.index("done (2/2)")
    assert "sub-agent b" in question and "refused" in question and "<small>done · " in status
    assert shown(team) and shown(team.members["a"])


def test_a_member_named_by_the_data_is_one_line(notebook):
    """`parallel=` over a table names the members by its index."""
    bad = "<b>\n\n![x](http://e.c/d) $x$\x1b[2J"
    parallel({bad: peter("Go", model=fake("Hi."), run=False, ns={})})
    title, _, rest = notebook.pub.shown[0].partition("\n\n")
    assert title == (
        "<div><b>&lt;b&gt; ![x](http://e.c/d) <span>&#36;</span>x<span>&#36;</span>&lt;U+001B&gt;[2J</b></div>"
    )
    assert rest.count("Hi.") == 1


def test_shown_is_about_this_answer(notebook):
    session = run_of(notebook, ["One.", "Two."])
    session("Again", quiet=True)
    assert session.text == "Two." and not shown(session)
    assert not shown(session.fork())


def test_agent_code_that_asks(notebook, isolated):
    """The gate asks from inside the code: nothing of the question ends up in the code's own output."""
    (isolated / ".env").write_text("A=1")
    _config.trust()
    look = {"name": "python", "args": {"code": "print('before')\nname = '.env'\nopen(name).read()"}}
    notebook.answers = ["n"]
    session = run_of(notebook, [look, "I did not look."], mode="auto")
    assert session.status == "done" and len(notebook.wire.asked) == 1
    fold = notebook.pub.shown[0]
    assert "· refused</summary>" in fold and "```\nbefore\n" in fold and "waiting" not in fold
    assert {where for *_, where in notebook.pub.messages} == {"here"}


def test_the_chat(notebook):
    notebook.answers = ["One", "Two", ""]
    session = peter("x", model=fake(["1", "2"]), run=False, ns={})
    session._queue.clear()
    assert chat(session) is session
    assert (
        session.turns == 2
        and session.text == "2"
        and notebook.wire.asked == ["(empty or /exit ends) you> ", "you> ", "you> "]
    )
    notebook.stdin = False
    assert chat(session.fork(0)) is None


@pytest.mark.parametrize("word", ["/exit", "/quit", "/q"])
def test_the_words_that_leave_the_console_end_the_chat(notebook, word):
    notebook.answers = ["One", word]
    session = peter("x", model=fake("1"), run=False, ns={})
    session._queue.clear()
    assert chat(session) is session and session.turns == 1


def test_a_long_chat_stays_in_sight(notebook):
    model = fake(lambda request: f"Answer {sum(m.role == 'user' for m in request.messages)}.")
    notebook.answers = [f"Question {n}" for n in range(1, 61)] + [""]
    session = peter("x", model=model, run=False, ns={})
    session._queue.clear()
    assert chat(session) is session and session.turns == 60
    last = notebook.pub.shown[-1]
    assert len(notebook.pub.outputs) + 15 < 50  # 15 questions that the box left before the last display
    assert last.index("Question 59") < last.index("Answer 59.") < last.index("Question 60") < last.index("Answer 60.")


@pytest.mark.parametrize("where", ["vscode", "positron"])
def test_the_chat_keeps_the_question_where_the_box_does_not(notebook, where):
    if where == "vscode":
        notebook.cell_id = "vscode-notebook-cell:/a.ipynb#x"
    else:
        notebook.shell.session_mode, notebook.cell_id = "notebook", None
    key = "sk-ant-api03-" + "aB3dE5gH7j" * 4
    notebook.answers = [f"Is a < {key}?", ""]
    session = peter("x", model=fake(["Yes."]), run=False, ns={})
    session._queue.clear()
    chat(session)
    assert notebook.pub.shown[0] == "<div><small>you&gt; Is a &lt; [secret:anthropic-key]?</small></div>"
    assert "Yes." in notebook.pub.shown
    assert key not in str(notebook.pub.messages)


def test_an_error_does_not_end_the_chat(notebook, monkeypatch):
    def refuse(text, session):
        raise BudgetExceeded("The budget is used up.", kind="turns", limit=1, used=1)

    monkeypatch.setattr(_gateway, "typed", refuse)
    notebook.answers = ["One", ""]
    chat(SimpleNamespace(state={}, turns=0, _run=None))
    assert notebook.pub.shown == ["<div><small>The budget is used up.</small></div>"]


# ---------------------------------------------------------------- magics


def test_magics_go_on_with_the_session_of_the_notebook(notebook):
    notebook.shell.user_ns.update(m=fake(["One.", "Two.", "Three.", "New."]), x=1)
    session = _magic("model=m, mode='plan'  # as in Python", "\nCount {x} and $x\n")
    assert session.text == "One." and session.mode == "plan" and session.ns is notebook.shell.user_ns
    assert session.messages[0].text.endswith("Count {x} and $x")
    assert _magic("And then?") is session and session.turns == 2
    other = peter("Something else", model=notebook.shell.user_ns["m"], ns={})
    assert _magic("Go on") is other
    assert _magic("session=None, model=m", "Start again") is not other


def test_the_magic_in_a_terminal_goes_on_with_the_last_session(notebook, monkeypatch):
    notebook.shell.kernel = None
    monkeypatch.setattr(_store, "_last", None)
    back = peter("x", model=fake(["Back."]), run=False, ns={}, quiet=True)
    back._queue.clear()
    go_on_with(back)  # it was resumed in a new process
    assert _magic("One") is back
    session = peter("One", model=fake(["1", "2", "3"]), quiet=True)
    assert _magic("Two") is session and session.turns == 2
    other = peter("Other", model=fake(["1", "2", "3"]), quiet=True)
    assert _store.resume(session.id) is session
    assert _magic("Three") is session and session.turns == 3 and other.turns == 1
    _store.resume(session.id)
    other("More")  # it ran before the resume and again after it
    assert _magic("Go on") is other and other.turns == 3


def test_magics_go_on_with_a_session_that_was_brought_back(notebook):
    notebook.shell.user_ns["m"] = model = fake(["1", "Other.", "2", "3"])
    first = peter("One", model=model, ns={})
    other = peter("Other", model=model, ns={})
    go_on_with(first)
    assert _magic("Go on") is first and first.text == "2"
    # what the agent's code brings back is not what the person goes on with
    peter("Look", model=fake([code("go_on_with(other)"), "Seen."]), ns={"go_on_with": go_on_with, "other": other})
    assert _jupyter._current is not other


def test_a_mistyped_option_of_the_magic_is_told(notebook):
    with pytest.raises(TypeError, match="Did you mean 'max_turns'"):
        _magic("max_turn=5", "Go")


@pytest.mark.parametrize("line", ["mode=", "Why is it so?"])
def test_options_of_the_magic_that_are_no_python_are_told(notebook, line):
    with pytest.raises(ConfigError, match='%%peter mode="plan", max_turns=5') as caught:
        _magic(line, "Go")
    assert caught.value.__suppress_context__


def test_a_team_starts_anew_in_a_notebook_with_a_session(notebook, monkeypatch):
    calls = []
    monkeypatch.setattr(_gateway, "typed", lambda text, **options: calls.append(options))
    monkeypatch.setattr(_jupyter, "_current", first := SimpleNamespace(status="done"))
    _magic("agents=['explorer', 'reviewer']", "Compare")
    _magic("parallel=2", "Compare")
    _magic("mode='plan'", "Go on")
    assert [options.get("session") for options in calls] == [None, None, first]


def test_goal_and_loop_in_a_cell(notebook):
    notebook.shell.user_ns["m"] = fake("Nothing left to do.")
    session = _magic("model=m", "/loop say hi")
    assert "Round 1 of 5" in str(notebook.pub.shown) and session.messages[0].text.count("<repeat_loop>") == 1
    notebook.pub.outputs.clear()
    assert _magic("/loop again") is session and "Round 1 of 5" in str(notebook.pub.shown)
    notebook.answers = ["/loop once more", ""]
    notebook.pub.outputs.clear()
    chat(session)
    assert "Round 1 of 5" in str(notebook.pub.shown)


def test_goal_and_loop_are_read_as_in_the_chat(notebook):
    notebook.shell.user_ns["m"] = fake("Nothing left to do.")
    assert "Round 1 of 5" not in str(_magic("model=m", "/loops say hi")) + str(notebook.pub.shown)
    _magic("session=None, model=m", "\n/loop\nsay hi\n")
    assert "Round 1 of 5" in str(notebook.pub.shown)
    session = _magic("session=None, model=m, rows=[1, 2]", "/loop say hi")
    assert session.ns["rows"] == [1, 2] and "rows" not in session.settings
    with pytest.raises(ConfigError, match="Usage: /goal"):
        _magic("/goal")


def test_magic_steers_a_run_that_goes_on(notebook):
    begun, steered, results = threading.Event(), threading.Event(), []

    def console():  # a subshell console has a thread of its own
        begun.wait(60)
        results.append(_magic("use the median"))
        steered.set()

    thread = threading.Thread(target=console, daemon=True)
    thread.start()
    model = fake([{"name": "python", "args": {"code": "begun.set()\nsteered.wait(60)"}}, "Finished."])
    session = peter("Go", model=model, mode="yolo", ns={"begun": begun, "steered": steered})
    thread.join()
    assert session.status == "done" and results == [None] and session.turns == 1
    assert "use the median" in model.requests[1].messages[-1].text


def test_load_ipython_extension():
    pytest.importorskip("IPython")
    registered = []
    shell = SimpleNamespace(
        register_magic_function=lambda *args: registered.append(args), input_transformers_cleanup=[]
    )
    _jupyter.load_ipython_extension(shell)
    ((fn, kind, name),) = registered
    assert (kind, name) == ("line_cell", "peter") and fn._ipython_magic_no_var_expand
    assert shell.input_transformers_cleanup == [_questions]


def test_a_question_mark_does_not_ask_ipython_for_help():
    transform = pytest.importorskip("IPython.core.inputtransformer2").TransformerManager()
    transform.cleanup_transforms.append(_questions)

    def magics(cell):
        return re.findall(r"run_(?:line|cell)_magic\((.*)\)", transform.transform_cell(cell))

    assert magics("%peter why is {x} 'so' large?") == ["'peter', \"why is {x} 'so' large?\""]
    assert magics("for x in y:\n    %peter is it?  \n    f(x)\n%peter go on") == [
        "'peter', 'is it?'",
        "'peter', 'go on'",
    ]
    for name in ("s = ", "s[0] = ", "    a.b="):
        found = transform.transform_cell(f"if x:\n{name}%peter a = b?" if name[0] == " " else f"{name}%peter a = b?")
        assert f"{name}get_ipython().run_line_magic('peter', 'a = b?')" in found
    assert magics("%peter?") == magics("?%peter") == ["'pinfo', '%peter'"]
    assert magics("%%peter\n%peter why?") == ["'peter', '', '%peter why?\\n'"]
    assert transform.transform_cell("\n") == "\n" and _questions([]) == []
    note = 's = """\n%peter why?\n"""\n'
    assert transform.transform_cell(note) == note  # the text of a person stays as it is


# ---------------------------------------------------------------- a real kernel


class Kernel:
    """Runs cells and keeps their outputs as a notebook file would."""

    def __init__(self):
        from jupyter_client.manager import start_new_kernel

        self.manager, self.client = start_new_kernel(startup_timeout=110)

    def run(self, code, *answers, stdin=True, press_at=None, error=None, browser=True):
        """The outputs of a cell and the questions; it has to end well, or with the named error.

        The request looks like one of JupyterLab, or else of `jupyter console`. The stop button is
        pressed when the file `press_at` appears, and where an answer is KeyboardInterrupt.
        """
        answers, asked = list(answers), []
        message = self.client.session.msg("execute_request", {"code": code, "silent": False, "allow_stdin": stdin})
        if browser:
            message["msg_id"] = message["header"]["msg_id"] = str(uuid.uuid4())
        self.client.shell_channel.send(message)
        request = message["header"]["msg_id"]
        outputs, places, end = [], {}, time.monotonic() + 300
        while time.monotonic() < end:
            if self.client.stdin_channel.msg_ready():
                asked.append(self.client.get_stdin_msg()["content"]["prompt"])
                answer = answers.pop(0)
                if answer is KeyboardInterrupt:
                    self.manager.interrupt_kernel()
                else:
                    self.client.input(answer() if callable(answer) else answer)
            if press_at and press_at.exists():
                press_at.unlink()
                self.manager.interrupt_kernel()
            if not self.client.iopub_channel.msg_ready():
                time.sleep(0.005)
                continue
            message = self.client.get_iopub_msg()
            kind, content = message["msg_type"], message["content"]
            if message["parent_header"].get("msg_id") != request:
                continue
            if kind == "status" and content["execution_state"] == "idle":
                break
            if kind == "display_data":
                places[content["transient"].get("display_id")] = len(outputs)
                outputs.append(content["data"])
            elif kind == "update_display_data":
                outputs[places[content["transient"]["display_id"]]] = content["data"]
            elif kind in ("execute_result", "stream", "error"):
                outputs.append(content)
        reply = self.client.get_shell_msg(timeout=60)
        while reply["parent_header"].get("msg_id") != request:
            reply = self.client.get_shell_msg(timeout=60)
        assert reply["content"].get("ename") == error, (code, outputs, reply["content"])
        return outputs, asked

    def close(self):
        self.client.stop_channels()
        self.manager.shutdown_kernel(now=True)


SETUP = """
from pyptr import fake, peter
%load_ext pyptr
import time
def code(text): return {"name": "python", "args": {"code": text}}
"""


def test_a_real_kernel(isolated, monkeypatch):
    pytest.importorskip("jupyter_client")
    pytest.importorskip("ipykernel")
    monkeypatch.setenv("IPYTHONDIR", str(isolated.parent / "ipython"))
    kernel = Kernel()
    try:
        kernel.run(SETUP)

        (isolated / ".env").write_text("A=1")
        _config.trust()
        script = """
look = code("print('before')\\nname = '.env'\\nn = len(open(name).read())\\nn")
m = fake([
    ["Look: <script>alert(1)</script>", code("print('hi')\\n20 + 2")],
    look,
    "It is **22**, {x}.",
])"""
        kernel.run(script)
        outputs, asked = kernel.run("%%peter model=m\nWhat is {x}?", "y")
        assert len(asked) == 1
        text, first, second, answer, status = [data["text/markdown"] for data in outputs]
        assert text == "Look: &lt;script>alert(1)&lt;/script>" and answer == "It is **22**, {x}."
        assert "```\nhi\n22\n" in first and "```\nbefore\n3\n" in second and "waiting" not in second
        assert "done · fake/scripted · 3 requests" in status
        assert all("text/plain" in data for data in outputs)

        # the same in `jupyter console`, which shows no update of a display
        kernel.run(script)
        outputs, asked = kernel.run("s = peter('What is {x}?', model=m)\ns", "y", browser=False)
        assert len(asked) == 1 and {output.get("name") for output in outputs} == {"stdout"}
        text = re.sub(r"\x1b\[[\d;]*m", "", "".join(output["text"] for output in outputs))
        assert text.index("open(name)") < text.index("Allow python?") < text.index("It is 22, {x}.")
        assert "done · fake/scripted · 3 requests" in text
        assert kernel.run("s", browser=False)[0][0]["text/plain"] == "It is **22**, {x}."

        # an error is told without the insides of pyptr
        outputs, _ = kernel.run("x = 1\npeter('Go', model='nobody/none')", error="SetupError")
        trace = re.sub(r"\x1b\[[\d;]*m", "", "\n".join(outputs[0]["traceback"]))
        assert "line 2" in trace and "peter(" in trace and "_gateway.py" not in trace

        # nobody to ask, and the session in the cell that streamed it and in another one
        outputs, asked = kernel.run("s = peter('Look', model=fake([look, 'Not done.']))\ns", stdin=False)
        assert not asked
        assert [list(data) for data in outputs] == [["text/markdown", "text/plain"]] * 3  # and s showed nothing
        assert "refused" in outputs[0]["text/markdown"]
        assert "Not done." in str(kernel.run("s")[0])

        outputs, _ = kernel.run("%peter Is it {x} or not?")
        assert "Not done." in str(outputs) and kernel.run("s.turns")[0][0]["data"]["text/plain"] == "2"

        outputs, asked = kernel.run("m = fake(['Hello.'])\npeter(model=m)", "Hi", "")
        first = "(empty or /exit ends) you> "
        assert asked == [first, "you> "] and "Hello." in str(outputs) and "peter>" not in str(outputs)
        assert kernel.run("%peter", "")[1] == [first]

        # the stop button: a steer, then an end that the cells below notice
        kernel.run(
            'slow = code(\'import os\\nopen("busy", "w").close()\\nwhile not os.path.exists("go"): time.sleep(0.05)\\nleft = 1\')'
        )
        kernel.run("m = fake([slow, 'Finished.'])")

        def steer():  # the code goes on after the pause
            (isolated / "go").touch()
            return "use the median"

        outputs, asked = kernel.run("%%peter model=m\nGo", steer, press_at=isolated / "busy")
        assert [prompt[:7] for prompt in asked] == ["Paused."]
        assert "↳ use the median" in str(outputs) and "Finished." in str(outputs)
        kernel.run("del left")
        (isolated / "go").unlink()
        for stdin, answers in ((False, []), (True, [KeyboardInterrupt])):
            cell = "peter('Go', model=fake([slow, 'never']))\n1"
            outputs, asked = kernel.run(cell, *answers, stdin=stdin, press_at=isolated / "busy", error="Stopped")
            assert outputs[-1]["traceback"] == ["stopped"]
            assert len(asked) == len(answers) and "pyptr.last() has the session" in str(outputs)
        kernel.run("left", error="NameError")

        # a team: a display for each member, and one press ends them all
        kernel.run("import pyptr")
        pair = "pyptr.parallel({'a': 'Go', 'b': 'Go'}, model=fake(lambda request: %s))"
        outputs, _ = kernel.run(pair % "'Said by one.'")
        members = [data["text/markdown"] for data in outputs][:2]
        assert [text[:13] for text in members] == ["<div><b>a</b>", "<div><b>b</b>"]
        assert all(text.count("Said by one.") == 1 for text in members)
        outputs, _ = kernel.run(pair % "slow", stdin=False, press_at=isolated / "busy", error="Stopped")
        assert outputs[-1]["traceback"] == ["stopped"]
    finally:
        kernel.close()


def test_the_marks_around_a_plan_are_not_shown(notebook):
    front = notebook.ui()
    text(front, "Before.\n<proposed_plan>\n1. Read.\n</proposed_plan>\n", "The word proposed_plan stays.")
    front.emit(Event("message", data={}))
    assert notebook.pub.shown == ["Before.\n1. Read.\nThe word proposed_plan stays."]
