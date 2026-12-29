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
from types import SimpleNamespace

import pytest

from pyptr import _config, _jupyter
from pyptr._errors import BudgetExceeded, Cancelled
from pyptr._gateway import peter
from pyptr._jupyter import BLOCKS, NotebookUI, Stopped, _here, _magic, _quoted, chat, shown, ui
from pyptr._providers.fake import fake
from pyptr._types import Approval, EvalResult, Event, Image, Question, Text, ToolResult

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
        self.pub, self.stdin, self.cell_id, self.n = Pub(), True, "a1", 1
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
            "header": {"msg_id": f"cell-{self.n}", "msg_type": "execute_request"},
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
    monkeypatch.setattr(_jupyter, "_shell", lambda: note.shell)
    monkeypatch.setattr(_jupyter, "_current", None)
    monkeypatch.setattr(_jupyter, "_owned", "")
    monkeypatch.setattr(_jupyter, "_displays", {})
    note.pub.where.set("here")
    monkeypatch.setitem(_config.DEFAULTS, "record", False)
    before = signal.getsignal(signal.SIGINT)
    yield note
    assert signal.getsignal(signal.SIGINT) == before
    assert not _jupyter._boxes.locked()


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
        "<details><summary>python · df.head() · 1.9s</summary>\n\n```python\ndf.head()\ndf.shape\n```\n\n---\n\n"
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
        "… · failed · 0.0s"
    )
    assert "<summary>python · rm() · refused</summary>" in refused
    assert "<summary>read · a/b.py · 1.9s</summary>" in read and '```\n{\n  "path": "a/b.py"\n}\n```' in read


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
    assert len(notebook.pub.shown) == 1 and "x = 1 · 1.9s" in notebook.pub.shown[0]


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
        text(front, "```\nopen <i>")
        front.emit(Event("message", data={}))
        start(front, "a = '````'\nb = '<script>x</script>'", id=f"c{i}")
        end(front, "```\n<img src=x onerror=y>", id=f"c{i}")
    last = notebook.pub.shown[-1]
    for ours in ("<details>", "</details>", "<summary>", "</summary>", "<pre>", "</pre>"):
        last = last.replace(ours, "")
    assert "script" in last and not _jupyter._TAG.search(last)


def test_a_shared_display_does_not_grow_without_end(notebook):
    front = notebook.ui()
    for i in range(BLOCKS + 200):
        start(front, "x" * 3000, id=f"c{i}")
        end(front, id=f"c{i}")
    assert len(notebook.pub.outputs) > BLOCKS
    assert max(len(shown) for shown in notebook.pub.shown) < _jupyter.SHARED + 4000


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
                if each.type in ("html_block", "html_inline"):
                    assert not _jupyter._TAG.search(ours.sub("", each.content)), block


def test_dollars_are_no_formula(notebook):
    """JupyterLab typesets what stands between two of them, also in HTML."""
    notebook.answers = [lambda request: [reply("n", request["header"]["msg_id"])]] * 2
    front = notebook.ui()
    front.approve(Approval("sh", "echo $HOME $PATH", "it costs $1 or $2", "echo $HOME $PATH"))
    front.emit(Event("notice", data={"text": "$a$", "level": "info"}))
    for block in (data["text/markdown"] for _, _, data, _ in notebook.pub.messages):
        assert "$" not in block.replace("```\necho $HOME $PATH\n```", "")
    assert "$" not in _quoted("$a < $b", "", True)


def test_many_runs_in_one_cell_share_the_displays(notebook):
    model = fake(lambda request: "Text.")
    for _ in range(BLOCKS):
        peter("Go", model=model, ns={})
    assert len(notebook.pub.outputs) == BLOCKS + BLOCKS // 2  # 20 runs with two each, and 20 with one
    notebook.n, before = 2, len(notebook.pub.outputs)
    peter("Go", model=model, ns={})
    assert len(notebook.pub.outputs) == before + 2


def test_long_output_and_control_characters(notebook):
    front = notebook.ui()
    start(front, "x\u202ey")
    end(front, "\x1b[31mred\x1b[0m\n" + "line\n" * 20_000 + "end")
    fold = notebook.pub.shown[0]
    assert "\x1b" not in fold and "\u202e" not in fold and "x<U+202E>y" in fold
    assert "red\nline" in fold and "omitted" in fold and len(fold) < 10_000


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


def test_a_question_without_a_call_stays(notebook):
    """`session.wait()` asks what a background session wants to know."""
    notebook.answers = ["n", "2"]
    front = notebook.ui()
    front.approve(REMOVE)
    assert front.ask([Question("Which <b>one</b>?", ["left", "right"])]) == ["right"]
    approval, question = notebook.pub.shown
    assert "delete a.csv · refused" in approval
    assert question == "<div>Which &lt;b&gt;one&lt;/b&gt;?<br>1  left<br>2  right</div>"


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
    assert "· stopped · " in notebook.pub.shown[0] and notebook.pub.shown[-1].startswith("<div><small>aborted")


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
        assert notebook.pub.shown[-1].startswith("<div><small>aborted")


def test_a_stop_keeps_what_the_cell_showed_before(notebook, monkeypatch):
    """`until=` and the chat make several runs in one cell."""
    monkeypatch.setattr(_jupyter, "_owned", "cell-1")
    run_of(notebook, ["The first answer."])
    notebook.answers = [lambda request: press()]
    with pytest.raises(Stopped):
        run_of(notebook, [CODE, "never"])
    assert notebook.pub.shown[0] == "The first answer." and len(notebook.pub.shown) == 4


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


def test_shown_is_about_this_answer(notebook):
    session = run_of(notebook, ["One.", "Two."])
    session("Again", quiet=True)
    assert session.text == "Two." and not shown(session)
    assert not shown(session.fork())


def test_agent_code_that_asks(notebook, isolated):
    """The gate asks from inside the code: nothing of the question ends up in the code's own output."""
    (isolated / ".env").write_text("A=1")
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
    assert session.turns == 2 and session.text == "2" and notebook.wire.asked == ["you> "] * 3
    notebook.stdin = False
    assert chat(session.fork(0)) is None


def test_an_error_does_not_end_the_chat(notebook):
    class Failing(SimpleNamespace):
        def __call__(self, text):
            raise BudgetExceeded("The budget is used up.", kind="turns", limit=1, used=1)

    notebook.answers = ["One", ""]
    chat(Failing(state={}, turns=0, _run=None))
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
    shell = SimpleNamespace(register_magic_function=lambda *args: registered.append(args))
    _jupyter.load_ipython_extension(shell)
    ((fn, kind, name),) = registered
    assert (kind, name) == ("line_cell", "peter") and fn._ipython_magic_no_var_expand


# ---------------------------------------------------------------- a real kernel


class Kernel:
    """Runs cells and keeps their outputs as a notebook file would."""

    def __init__(self):
        from jupyter_client.manager import start_new_kernel

        self.manager, self.client = start_new_kernel(startup_timeout=300)

    def run(self, code, *answers, stdin=True, press_at=None, error=None):
        """The outputs of a cell and the questions; it has to end well, or with the named error.

        The stop button is pressed when the file `press_at` appears, and where an answer is KeyboardInterrupt.
        """
        answers, asked = list(answers), []
        request = self.client.execute(code, allow_stdin=stdin)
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
from pyptr import _jupyter
from pyptr._gateway import peter
from pyptr._providers.fake import fake
_jupyter.load_ipython_extension(get_ipython())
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

        # nobody to ask, and the session in the cell that streamed it and in another one
        outputs, asked = kernel.run("s = peter('Look', model=fake([look, 'Not done.']))\ns", stdin=False)
        assert not asked
        assert [list(data) for data in outputs] == [["text/markdown", "text/plain"]] * 3  # and s showed nothing
        assert "refused" in outputs[0]["text/markdown"]
        assert "Not done." in str(kernel.run("s")[0])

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
            assert len(asked) == len(answers) and "aborted" in str(outputs)
        kernel.run("left", error="NameError")
    finally:
        kernel.close()
