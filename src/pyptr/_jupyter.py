"""The notebook front end: a run in a cell, its questions in the input box, the stop button, and the magics."""

from __future__ import annotations

import base64
import contextvars
import html
import re
import secrets
import signal
import sys
import threading
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from . import _config, _redact, _text
from ._errors import Cancelled, PyptrError
from ._types import Answer, Approval, EvalResult, Event, Image, Question, ToolResult
from ._ui import PlainUI, safe
from ._usage import Ledger

if TYPE_CHECKING:
    from ._session import Session

EVERY = 0.1  # seconds between two draws of a block
BLOCKS = 40  # displays of their own; JupyterLab hides the outputs of a cell after 50
SHARED = 100_000  # characters of a shared display, which is sent whole each time
OUTPUT_TOKENS = 1000  # of a result that are shown
PAUSED_TEXT = "Paused. Enter continues, text steers, stop ends the run:"

_PLAN = re.compile(r"^\s*</?proposed_plan>\s*$\n?", re.MULTILINE)  # rows of their own around a plan
_TAG = re.compile(r"<(?=[a-zA-Z/!?])|!(?=\[)")  # HTML, and images, which the browser would load
_QUESTION = re.compile(r"(\s*)%peter\s+(.*\?)\s*")
_INERT = {"<": "&lt;", "!": "&#33;"}
_RASTER = ("image/png", "image/jpeg", "image/gif")  # SVG can hold scripts
_LANGUAGES = {"python": "python", "edit": "diff"}
_boxes = threading.Lock()  # the kernel has one channel for answers
_displays: dict[str, dict[str, dict[str, Any]]] = {}  # of the cell that ran last, by its execution: what they show
_current: Session | None = None  # the last session that ran in a cell: `%peter` goes on with it
_owned = ""  # the execution of a `%%peter` cell, whose output is all pyptr's


class Stopped(KeyboardInterrupt):
    """The person ended the run. The cell fails, so Run All stops too, but it shows one line and no traceback."""

    def _render_traceback_(self) -> list[str]:
        return ["stopped"]


def ui(session: Session) -> NotebookUI | None:
    """The front end for a call that runs in a cell of an ipykernel notebook, else None."""
    here = _here()
    return None if here is None else NotebookUI(session, *here)


def shown(session: Session) -> bool:
    """Whether the cell that runs now already showed the session's answer while it arrived."""
    here = _here()
    return here is not None and session.state.get("jupyter") == (here[1]["header"]["msg_id"], session.turns)


def _shell() -> Any:
    get = getattr(sys.modules.get("IPython"), "get_ipython", None)
    return get() if get else None


def _here() -> tuple[Any, dict[str, Any]] | None:
    """IPython's shell and the request of the cell that runs, or None outside a cell."""
    shell = _shell()
    kernel = getattr(shell, "kernel", None)
    if kernel is None:
        return None
    parent = kernel.get_parent()
    return (shell, parent) if parent and parent["header"].get("msg_type") == "execute_request" else None


# ---------------------------------------------------------------- Markdown


def _html(text: str) -> str:
    """Text for HTML inside Markdown. JupyterLab takes what stands between two dollars for a formula, also there."""
    return html.escape(text).replace("$", "<span>&#36;</span>")


def _quoted(text: str, language: str, shared: bool) -> str:
    """Text shown as it is. In a shared display HTML does it: a fence there may meet an open one of the model."""
    from ._notebook import fence

    return f"<pre>{_html(text.rstrip())}</pre>" if shared else fence(text, language)


def _plain(rows: list[str]) -> str:
    """Lines of text. The block of HTML keeps Markdown in them, such as an image to load, from having an effect.

    A blank line would end it.
    """
    return f"<div>{'<br>'.join(_html(line.strip()) for row in rows for line in row.split(chr(10)))}</div>"


@dataclass
class _Call:
    """A tool call as a fold."""

    id: str
    title: str
    code: str
    language: str

    def fold(self, state: str, output: str = "", *, opened: bool = False, shared: bool = False) -> str:
        title = _html(" ".join(f"{self.title} · {state}".split()))
        body = [_quoted(self.code, self.language, shared)]
        if output:
            body += ["---", _quoted(output, "", shared)]
        # The blank lines make the body Markdown in every renderer.
        return "\n\n".join([f"<details{' open' * opened}><summary>{title}</summary>", *body, "</details>"])


def _call(id: str, name: str, line: str, code: str) -> _Call:
    line = line.strip().partition("\n")[0]
    line = line if len(line) <= 60 else line[:59] + "…"
    return _Call(id, safe(f"{name} · {line}"), safe(code), _LANGUAGES.get(name, ""))


# ---------------------------------------------------------------- one run


class NotebookUI(PlainUI):
    """Shows one run in a cell. Text and tool calls alternate, each in a display of its own, and only the last one
    changes: a fold that the person opened stays open.

    Questions are worded and read as in the terminal. They can come from inside the agent's code and from its
    threads, where the cell is not known, so what belongs to the cell is kept from the start. While one is open
    nothing else is drawn.

    Each member of a team has one of these for itself, with its name as the `title`: all it does is in one display.
    """

    def __init__(self, session: Session, shell: Any, parent: dict[str, Any], title: str = "") -> None:
        super().__init__(
            can_ask=_config.get("interactive") is not False and parent["content"].get("allow_stdin", False)
        )
        self.session, self._shell, self._parent = session, shell, parent
        self._ident = shell.kernel._parent_ident["shell"]
        self._context = contextvars.copy_context()
        self._cell: str = parent["header"]["msg_id"]
        self._vscode = str(parent.get("metadata", {}).get("cellId")).startswith("vscode-notebook-cell:")
        if self._cell not in _displays:
            _displays.clear()
        self._blocks = _displays.setdefault(self._cell, {})  # also those of the runs before in this cell
        self._drawing = threading.RLock()
        self._title = f"<div><b>{_html(' '.join(safe(title).split()))}</b></div>\n\n" if title else ""
        self._members: dict[str, NotebookUI] = {}
        self._next()
        self._text = ""  # of the model, in the live block
        self._thought = ""  # its reasoning, for a person who wants to see it
        self._drawn, self._every = 0.0, EVERY
        self._call: _Call | None = None  # the one that runs
        self._held: list[str] = []  # lines that wait for its end
        self._question, self._blank = "", ""  # what stands above a question, and what an empty answer means
        self._rows: list[str] = []
        self._typed: list[str] = []  # at the pause, for the model
        self._ended = False  # nobody answers any more: the person stopped the run, or it is over
        self._dead = False  # an input box was left open, which JupyterLab keeps
        self._since = 0  # requests before this run
        self._before: Any = None  # the handler of Ctrl-C that this run replaced

    def emit(self, event: Event) -> None:
        # These two come from other threads and draw nothing: they do not wait for the answer to a question.
        if event.type != "tool_output" and event.data.get("op") != "add":
            with self._drawing:
                self._emit(event.type, event.data)

    def _emit(self, kind: str, data: dict[str, Any]) -> None:
        while self._typed:  # not where it was typed: a signal handler may take no lock
            self._context.copy().run(self.session.steer, self._typed.pop(0))
        if name := data.get("member"):
            self._member(name)._emit(kind, {key: value for key, value in data.items() if key != "member"})
        elif kind == "run_start" and not self._title:
            self._begin()
        elif kind == "text":
            self._text += data["delta"]
            if time.monotonic() - self._drawn >= self._every:
                self._show_text()
        elif kind == "thinking" and _config.get("verbose") == "all":
            self._thought += data["delta"]
        elif kind == "message":
            self._show_text(done=True)
        elif kind == "tool_start" and "/" not in data["id"]:  # else a call by the code of another
            from ._tools import detail

            self._show_text(done=True)
            code = _redact.redact(detail(data["name"], data["args"]))
            self._call = _call(data["id"], data["name"], data["preview"], code)
            self._show(self._call.fold("running", shared=self._shared))
        elif kind == "tool_end" and self._call and data["id"] == self._call.id:
            self._finish(data["result"], data["elapsed"], data["refused"])
        elif kind == "queue" and data["op"] == "take":
            self._say(f"↳ {data['text']}")
        elif kind == "retry":
            after = f" in {data['delay']:.0f} s" if data["delay"] else ""
            self._say(f"Trying again{after}: {data['reason']}")
        elif kind == "compact":
            before, now = _text.count(data.get("tokens_before")), _text.count(data.get("tokens_after"))
            self._say(f"compacted · {before} to {now} tokens")
        elif kind == "notice":
            self._say(data["text"])
        elif kind == "run_end":
            self._end(data["status"])

    def _member(self, name: str) -> NotebookUI:
        if name not in self._members:
            self._members[name] = NotebookUI(self.session.members[name], self._shell, self._parent, name)  # type: ignore[attr-defined]
            self._members[name]._context = self._context
        return self._members[name]

    def _begin(self) -> None:
        global _current
        _current = self.session
        self._since = len(self.session.usage.rows)
        if threading.current_thread() is threading.main_thread():
            self._before = signal.signal(signal.SIGINT, self._pause)

    def _end(self, status: str) -> None:
        if self._before is not None and signal.getsignal(signal.SIGINT) == self._pause:
            signal.signal(signal.SIGINT, self._before)
        self._ended = True
        self.session.state["jupyter"] = self._cell, self.session.turns
        if self._call:
            self._show(self._call.fold("stopped", shared=self._shared), done=True)
            self._call = None
        if self._title:  # the team says how its members ended
            return self._say()
        parts, spent = [status, self.session.model], Ledger()
        spent.rows = self.session.usage.rows[self._since :]
        if n := len(spent.rows):
            total = spent.totals()
            parts += [f"{n} request{'s' * (n > 1)}", f"{_text.count(total.total)} tokens"]
            if total.cost != 0:
                parts.append("unknown cost" if total.cost is None else _text.money(total.cost))
        self._say(" · ".join(parts))
        if self._dead and _owned == self._cell:  # else this would also clear what the person's code printed
            self._context.copy().run(self._shell.display_pub.clear_output)
            blocks = dict(self._blocks)
            self._blocks.clear()
            for id, data in blocks.items():
                self._publish(id, data)

    def _finish(self, result: ToolResult, elapsed: float, refused: bool) -> None:
        from ._tools.output import clean

        assert self._call
        ended = "stopped · " if self._ended else "failed · " if result.is_error else ""
        state = "refused" if refused else f"{ended}{elapsed:.1f}s"
        output = safe(_text.middle(clean(result.text), OUTPUT_TOKENS)[0])
        self._show(self._call.fold(state, output, shared=self._shared), done=True)
        self._call = None
        value = result.value
        blocks = value.images if isinstance(value, EvalResult) else result.content
        for image in blocks:
            if isinstance(image, Image) and image.media_type in _RASTER:
                data = base64.b64encode(image.data).decode()
                self._publish(secrets.token_hex(8), {image.media_type: data, "text/plain": "<Figure>"})
                self._next()
        self._say()

    # ---- displays

    def _next(self) -> None:
        """What follows gets a display of its own, or one that it shares when the cell has too many."""
        self._live: str | None = None  # the display that still changes
        self._past = self._title  # the finished blocks in it
        self._shared = bool(self._title) or len(self._blocks) >= BLOCKS - 1

    def _show(self, markdown: str, *, done: bool = False) -> None:
        """Draw the live block. After it is done, what follows gets the next one."""
        markdown = self._past + markdown
        self._live = self._live or secrets.token_hex(8)
        self._publish(self._live, {"text/markdown": markdown} | ({"text/plain": markdown} if done else {}))
        self._drawn = time.monotonic()
        if done and self._shared and len(markdown) < SHARED:
            self._past = markdown + "\n\n"
        elif done:
            self._next()

    def _publish(self, id: str, data: dict[str, Any]) -> None:
        update = id in self._blocks
        self._blocks[id] = data if _owned == self._cell else {}  # only there it may be shown again
        publish = self._shell.display_pub.publish
        self._context.copy().run(publish, data, {}, transient={"display_id": id}, update=update)

    def _show_text(self, *, done: bool = False) -> None:
        """Draw what the model wrote, with its HTML made harmless: a notebook runs scripts found in Markdown."""
        if thought := self._thought:
            self._thought = ""
            self._show(_Call("", "thinking", safe(thought), "").fold("done", shared=self._shared), done=True)
        if self._text.strip():
            from ._notebook import defang

            begun, text = time.monotonic(), defang(safe(_PLAN.sub("", self._text)))
            if self._shared:  # next to other blocks a text can turn code of another one into HTML: no tag is left
                text = _TAG.sub(lambda mark: _INERT[mark[0]], text)
            self._show(text, done=done)
            self._every = max(EVERY, 10 * (self._drawn - begun))  # a long text takes a while to parse
        if done:
            self._text = ""

    def _say(self, *texts: str) -> None:
        """Lines of pyptr's own. While a call runs they wait: its fold is the display that changes."""
        self._held += texts
        if self._call:
            return
        self._show_text(done=True)
        while self._held:
            line = _html(" ".join(safe(self._held.pop(0)).split()))
            self._show(f"<div><small>{line}</small></div>", done=True)

    # ---- questions

    def approve(self, request: Approval) -> Answer:
        with self._drawing:
            return super().approve(request)

    def ask(self, questions: list[Question]) -> list[str]:
        with self._drawing:
            return super().ask(questions)

    def _approve(self, request: Approval) -> Answer:
        call = _call("", request.tool, request.summary, request.detail or request.summary)
        same = self._call is not None and self._call.code == call.code
        answer = Answer(False)
        self._show_text(done=True)
        self._question = "" if same or not self._call else self._call.fold("running", shared=self._shared) + "\n\n"
        self._question += call.fold("waiting for you", opened=True, shared=self._shared)
        self._blank = "n"  # VS Code sends an empty answer when the person presses Escape
        try:
            answer = super()._approve(replace(request, detail=request.summary))
        finally:
            self._answered(call.fold("allowed" if answer.allow else "refused", shared=self._shared))
        return answer

    def _ask(self, question: Question) -> str:
        self._show_text(done=True)
        self._question = self._call.fold("running", shared=self._shared) if self._call else ""
        try:
            return super()._ask(question)
        finally:
            self._answered(_plain(self._rows))

    def _answered(self, question: str) -> None:
        """Take the question away from a call that goes on, or leave it as a block."""
        if self._call:
            self._show(self._call.fold("running", shared=self._shared))
        else:
            self._show(question, done=True)
        self._question, self._rows, self._blank = "", [], ""

    def _line(self, text: str = "") -> None:
        """A row of the question that is prepared."""
        self._rows.append(text)

    def _read(self, question: str) -> str:
        self._show("\n\n".join(filter(None, [self._question, _plain(self._rows)])))
        return self._box(question.strip()) or self._blank

    def secret(self, question: str) -> str | None:
        """An answer that is hidden while it is typed, or None when nobody can answer."""
        return self._box(question, password=True)

    def _box(self, prompt: str, *, password: bool = False, wait: bool = True) -> str | None:
        """The answer typed in the kernel's input box, or None when nobody can answer.

        Not `input()`: the box of an interrupted cell stays on screen, and `input()` would take what is typed there as
        the answer to this question. Here a reply must name this request.

        Raises:
            Stopped: The stop button was pressed. It never opens a second question.
        """
        socket, session = self._shell.kernel.stdin_socket, self._shell.kernel.session
        main, before = threading.current_thread() is threading.main_thread(), signal.getsignal(signal.SIGINT)
        if not self.can_ask or self._ended or not _boxes.acquire(blocking=wait):
            return None
        try:
            if main:
                signal.signal(signal.SIGINT, signal.default_int_handler)
            self._context.copy().run(sys.stdout.flush)
            while session.recv(socket)[1]:  # old replies
                pass
            content = {"prompt": prompt + " ", "password": password}
            request = session.send(socket, "input_request", content, self._parent, ident=self._ident)
            run = self.session._run
            while not (self._ended or (run and run.cancel.is_set())):
                socket.poll(100)  # short, so that the stop button works on every system
                reply = session.recv(socket)[1]
                if reply and reply["parent_header"].get("msg_id") in (None, request["header"]["msg_id"]):
                    return str(reply["content"]["value"]).replace("\x04", "").strip()
            self._dead = True
            return None
        except Cancelled:  # the time of the code that asks is over
            self._dead = True
            raise
        except KeyboardInterrupt:
            self._ended = self._dead = True
            raise Stopped("The run was stopped.") from None
        finally:
            if main:
                signal.signal(signal.SIGINT, before)
            _boxes.release()

    def _pause(self, signum: int, frame: Any) -> None:
        """The stop button during the run. What was interrupted goes on when this returns.

        VS Code offers to restart the kernel when a cell outlives the button by 10 s, so there it ends the run. So does
        a press while a thread of the agent's code asks something.
        """
        text = None if self._vscode else self._box(PAUSED_TEXT, wait=False)
        if text is None or text.lower() == "stop":
            self._ended = True
            raise Stopped("The run was stopped.")
        if text:
            self._typed.append(text)


# ---------------------------------------------------------------- the chat in a cell, and the magics


def chat(session: Session) -> Session | None:
    """`peter()` in a cell: one question after the other in the input box, until an empty one."""
    from ._gateway import typed

    here = ui(session)
    while here and (text := here._box("you>")):
        try:
            typed(text, session=session)
        except PyptrError as error:
            here._say(str(error))
    return session if session.turns else None


def _magic(line: str, cell: str | None = None) -> Any:
    """Give Peter a task, in the conversation of this notebook.

    %peter QUESTION

    %%peter [OPTIONS]
    QUESTION

    It goes on with the last session that ran in the notebook; %%peter session=None starts a new one, and so do agents=
    and parallel=. The options are those of peter(), written as in Python: %%peter model="opus", mode="plan". A question
    that starts with /goal or /loop is worked on in rounds. While a run goes on, which only a subshell console can see,
    the text steers it. Without a question it opens the chat.
    """
    global _current, _owned
    from ._gateway import typed
    from ._session import Session

    shell = _shell()
    options: dict[str, Any] = {} if cell is None else eval(f"dict({line}\n)", shell.user_ns)
    if options.get("agents") is None and options.get("parallel") is None:
        options.setdefault("session", _current)
    text, session = (line if cell is None else cell).strip() or None, options.get("session")
    if text and session is not None and session.status in ("running", "waiting"):
        typed(text, **options)
        shell.display_pub.publish({"text/plain": f"↳ {safe(text)}"})
        return None
    if cell is not None and (here := _here()):
        _owned = here[1]["header"]["msg_id"]
    result = typed(text, **{"ns": shell.user_ns} | options)
    if isinstance(result, Session):
        _current = result
    return result


def _questions(lines: list[str]) -> list[str]:
    """Code for `%peter why?`: IPython takes a question mark at the end for a request for help, here on `why`."""
    if lines and lines[0].startswith("%%"):
        return lines
    found = [(_QUESTION.fullmatch(line), line) for line in lines]
    return [f"{m[1]}get_ipython().run_line_magic('peter', {m[2]!r})\n" if m else line for m, line in found]


def load_ipython_extension(ipython: Any) -> None:
    """Register `%peter` and `%%peter`. `%load_ext pyptr` calls it."""
    from IPython.core.magic import no_var_expand

    # Without it IPython replaces {x} and $x in the question.
    ipython.register_magic_function(no_var_expand(_magic), "line_cell", "peter")
    ipython.input_transformers_cleanup.append(_questions)
