"""What a run shows: its events as rows of text, and the questions it asks."""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.text import Text

from .. import _config, _gate, _loop, _store, _text
from .._redact import redact
from .._tools.output import clean as printed
from .._types import Answer, Approval, EvalResult, Event, Image, Question, ToolResult, Usage
from .._ui import as_person, safe
from .grammar import approval, choices, counted, elapsed, spent
from .markdown import BLUE, DIM, GOLD, RED, WIDTH, MarkdownStream, code, render

if TYPE_CHECKING:
    from .._session import Session

OUTPUT_ROWS = 5  # of what a call printed
DIFF_ROWS = 12  # of a change, or of code that needs approval
ERROR_ROWS = 6
CTRL_O = "ctrl-o shows all"
KEPT = 20  # calls that can be shown in full
_TRIES = 5
_FILES = re.compile(r"\A--- .*\n\+\+\+ .*\n")  # the head of a unified diff
_OF_MEMBERS = "tool_start", "tool_end", "usage", "retry", "notice"  # shown while a team works; text waits for the end


@dataclass
class Call:
    """A tool call, as far as it is known."""

    name: str
    args: dict[str, Any] = field(default_factory=dict)
    preview: str = ""
    output: str = ""  # printed so far
    result: ToolResult | None = None
    seconds: float = 0.0
    refused: bool = False
    declined: bool = False  # by the person
    images: list[str] = field(default_factory=list)  # where they were saved
    by: str = ""  # the member of a team that made it

    @property
    def code(self) -> list[str]:
        """The lines of Python, without secrets."""
        return safe(redact(str(self.args.get("code", "")))).strip("\n").split("\n") if self.name == "python" else []


# ---------------------------------------------------------------- rows


def head(call: Call, width: int, less: int = 2) -> Text:
    """What a call does, on one line of the terminal with room for `less` more columns."""
    by = f"{call.by}  " if call.by else ""
    row = Text.assemble(("▎ ", GOLD), by, (_name(call.name), "bold"), "  ", no_wrap=True)
    if lines := call.code:
        first = next((line for line in lines if line.strip()), "")
        more = _more(len(lines) - 1)
        if row.append_text(code(first)).cell_len + len(more) <= _room(width, less):
            row.append(more, DIM)
    else:
        row.append(safe(call.preview).replace("\n", " "))
    _cut(row, width, less)
    return row


def _room(width: int, less: int) -> int:
    return max(20, min(width, WIDTH + 2) - less)


def _cut(row: Text, width: int, less: int) -> None:
    """Keep a row on one line of the terminal, with room for `less` more columns."""
    row.expand_tabs()
    row.truncate(_room(width, less), overflow="ellipsis")


def _named(member: str) -> str:
    """The name of a member on one row. It can be a label from the data."""
    return " ".join(safe(member).split())


def _name(name: str) -> str:
    return "/".join(name.split("__")[1:]) if name.startswith("mcp__") else name


def _more(lines: int) -> str:
    return f"  (+{counted(lines, 'more line')})" if lines > 0 else ""


def call_rows(call: Call, width: int, *, whole: bool = False, how: str = CTRL_O) -> str:
    """A finished call: one row with its outcome and time, then a few rows of its output, its change or its error."""
    result = call.result or ToolResult()
    value = result.value if isinstance(result.value, EvalResult) else None
    diff = redact(_FILES.sub("", str(result.details.get("diff", ""))))
    stopped = (value.status if value else result.details.get("status")) == "interrupt"
    failed = result.is_error and not stopped
    if call.refused:
        outcome, style = "not run · you denied it" if call.declined else "refused", DIM
    else:
        done = "stopped" if stopped else _outcome(value, diff, result.details)
        outcome, style = ("failed", RED) if failed else (done, DIM)
    tail = Text(" · ".join(["", *filter(None, [outcome, elapsed(call.seconds)])]), style)
    rows = [render(head(call, width, 2 + tail.cell_len).append_text(tail), width)]
    if whole:
        rows += [render(part, width, 4) for part in _whole(call, value, diff)]
    elif call.refused or failed or (stopped and not value):
        if not call.declined:
            rows.append(render(Text(_error(result, value), style), width, 4))
    elif diff:
        rows += _folded(diff_text(diff), DIFF_ROWS, width, how)
    elif value:
        rows += _folded(Text(_output(value.output)), OUTPUT_ROWS, width, how)
    rows += [render(Text(f"figure  {path}", DIM), width, 4) for path in call.images]
    return "".join(rows)


def _outcome(value: EvalResult | None, diff: str, details: dict[str, Any]) -> str:
    """What a call changed, in a few words."""
    if value:
        kinds = (("+", value.changes.added), ("~", value.changes.modified), ("-", value.changes.removed))
        return safe("  ".join(f"{mark} {some(names)}" for mark, names in kinds if names))
    if diff:
        first = [line[:1] for line in diff.split("\n")]
        return f"+{first.count('+')} -{first.count('-')}"
    return f"{details['bytes']:,} bytes" if "bytes" in details else ""


def some(names: Sequence[str], most: int = 4) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def _output(text: str) -> str:
    return safe(redact(printed(text))).strip("\n")


def _error(result: ToolResult, value: EvalResult | None) -> str:
    text = value.output if value and value.output.strip() else result.text
    for output in value.outputs if value and value.status in ("error", "syntax") else ():
        if output["output_type"] == "error":  # all of its message, without the traceback
            text = ": ".join(filter(None, [output["ename"], output["evalue"]]))
    lines = _output(text).split("\n")
    return "\n".join(lines[:ERROR_ROWS]) + _more(len(lines) - ERROR_ROWS)


def diff_text(diff: str) -> Text:
    """The lines of a unified diff in color."""
    styles = {"+": BLUE, "-": RED}
    return Text("\n").join(Text(line, styles.get(line[:1], DIM)) for line in safe(diff).strip("\n").split("\n"))


def _folded(text: Text, most: int, width: int, how: str) -> list[str]:
    """The first rows, each on one line, how many there are more, and how to see them."""
    if not text.plain:
        return []
    lines = list(text.split("\n", allow_blank=True))
    for line in lines[:most]:
        _cut(line, width, 4)
    rows = [render(Text("\n").join(lines[:most]), width, 4)]
    if len(lines) > most:
        more = " · ".join(filter(None, [f"+{counted(len(lines) - most, 'more line')}", how]))
        rows.append(render(Text(f"({more})", DIM), width, 4))
    return rows


def _whole(call: Call, value: EvalResult | None, diff: str) -> Iterable[Text]:
    """All of a call: its code or arguments, then its output or change."""
    if call.code:
        yield code("\n".join(call.code))
    elif not diff:
        yield Text(safe(redact(json.dumps(call.args, ensure_ascii=False, indent=2, default=repr))), DIM)
    if diff:
        yield diff_text(diff)
    elif text := _output(value.output if value else call.result.text if call.result else call.output):
        yield Text("─" * 3, DIM)
        yield Text(text)


def status_row(
    status: str, model: str, rows: Sequence[Usage], left: float | None = None, *, single: bool = False
) -> str:
    """The end of a run: how it ended, the model, the requests, the tokens and the cost. `single`: not in a chat."""
    says = status.replace("_", " ")
    if status == "aborted":
        says = f"stopped · {'pyptr.last() has the session' if single else 'the session is kept'}"
    parts = [says, model, counted(len(rows), "request") if rows else "", spent(rows)]
    if left is not None:
        parts.append(f"{left:.0%} context left")
    return safe(" · ".join(filter(None, parts)))


def context_left(session: Session) -> float | None:
    """The share of the context that is left before the next compaction, or None when it is unknown."""
    from .._compact import limit

    route = session.route if isinstance(session.route, tuple) else None
    last = next((m for m in reversed(session.messages) if m.usage or m.meta.get("kind") == "summary"), None)
    used = last.usage.total if last and last.usage else None  # not what was used before a compaction
    if route is None or used is None or not route[1].context_window or getattr(route[0], "runs_tools", False):
        return None
    most = limit(route[1])
    return max(0.0, 1 - used / most)


def _by(event: Event) -> str:
    """Whose event it is, when it comes from a member of a team."""
    return f"sub-agent {event.data['member']}: " if event.data.get("member") else ""


def _everything() -> bool:
    """Whether the person wants to see calls in full and the model's reasoning."""
    return bool(_config.get("verbose") == "all")


def save_images(session: Session, images: Sequence[Image]) -> list[str]:
    """Write figures into the folder of the session. Returns the paths, short where that is possible."""
    if not images:
        return []
    folder = _config.sessions_dir() / session.file.stem if session.file else _config.temporary() / session.root.id
    paths = []
    with contextlib.suppress(OSError):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        taken = [int(file.stem[7:]) for file in folder.glob("figure-*.*") if file.stem[7:].isdecimal()]
        for number, image in enumerate(images, max(taken, default=0) + 1):
            path = folder / f"figure-{number}.{image.media_type.rpartition('/')[2]}"
            path.write_bytes(image.data)
            paths.append(os.path.relpath(path) if path.is_relative_to(Path.cwd()) else str(path))
    return paths


# ---------------------------------------------------------------- the front end


class Renderer:
    """Shows what happens in a run and asks the person. `term` writes the rows and reads the answers.

    `how` says how to see all of a call. It is empty for a single call.
    """

    def __init__(self, term: Any, *, can_ask: bool = True, how: str = CTRL_O) -> None:
        self.term, self.can_ask, self.how = term, can_ask, how
        self.calls: deque[Call] = deque(maxlen=KEPT)
        self.sent: list[str] = []  # steering messages whose receipt is shown
        self.kind = ""  # of the block that was written last
        self.ended = False  # a run settled, and its status was shown
        self._blank = False  # the last row is a blank one
        self._open: dict[tuple[str, str], Call] = {}  # by member and id
        self._stream: MarkdownStream | None = None
        self._due = 0.0  # when the row in progress may be drawn again
        self._thought = ""  # the line of reasoning in progress
        self._said: dict[str, str] = {}  # the last text of each member of a team
        self._lock = threading.RLock()  # the output of a call comes from a thread of its own

    def emit(self, event: Event) -> None:
        kind, member = event.type, event.data.get("member")
        with self._lock:
            if member and kind == "message":
                self._said[member] = event.data["message"].text.strip() or self._said.get(member, "")
            elif member and kind == "run_end":
                self._answer_of(member)
            elif (not member or kind in _OF_MEMBERS) and (show := getattr(self, f"_on_{kind}", None)):
                show(event)

    def _answer_of(self, member: str) -> None:
        """What a member of a team said last, in one block under its name."""
        if text := self._said.pop(member, ""):
            stream = MarkdownStream(self.term.width)
            name = render(Text(f"sub-agent {_named(member)}", f"bold {BLUE}"), self.term.width())
            self._put(f"answer of {member}", name + stream.feed(redact(text)) + stream.finish())

    def say(self, text: Any, style: str = "", *, kind: str = "notice") -> None:
        """Write rows of plain text, dim unless a style is given."""
        self._put(kind, render(Text(safe(str(text)), style or DIM), self.term.width()))

    def error(self, text: str) -> None:
        self.say(f"error: {text}", RED, kind="error")

    def _put(self, kind: str, rows: str, live: str = "") -> None:
        """Write rows; a blank one goes before a block of another kind."""
        if (rows or live) and kind != self.kind:
            gap, self.kind = "\n" * (bool(self.kind) and not self._blank), kind
            self._blank = not rows
            rows = gap + rows
        elif rows:
            self._blank = False
        self.term.write(rows, live)

    def _doing(self, state: str) -> None:
        self.term.state = state
        self.term.write()

    # ---- the answer

    def _on_run_start(self, event: Event) -> None:
        self._said.clear()
        self.ended, self.term.spent = False, ""
        session = _store.live.get(event.session)
        run = session._run if session is not None else None
        # A program that runs the tools itself reads nothing before its answer is done.
        self.term.steering = not getattr(run and run.provider, "runs_tools", False)
        self._doing("thinking")

    def _on_request(self, event: Event) -> None:
        self._doing("thinking")

    def _on_text(self, event: Event) -> None:
        delta = event.data["delta"]
        if self._stream is None:
            if not (delta := delta.lstrip("\r\n")):
                return
            self._stream = MarkdownStream(self.term.width)
        stream = self._stream
        self._end_thought()
        self.term.state = "responding"
        begun = time.monotonic()
        self._go_on("text", begun, stream.feed(delta), lambda: stream.live)

    def _on_thinking(self, event: Event) -> None:
        if not _everything():
            return
        if self._stream:  # a model may think between two texts
            self._put("text", self._stream.finish())
        begun = time.monotonic()
        *done, self._thought = (self._thought + event.data["delta"]).split("\n")
        rows = "".join(map(self._dim, done))
        self._go_on("thinking", begun, rows, lambda: self._dim(self._thought, whole=False).rstrip("\n"))

    def _go_on(self, kind: str, begun: float, rows: str, live: Callable[[], str]) -> None:
        """Write the rows and the one in progress, which takes long when it is long: at most a fifth of the time."""
        if rows or begun >= self._due:
            self._put(kind, rows, live())
            self._due = 5 * time.monotonic() - 4 * begun

    def _end_thought(self) -> None:
        thought, self._thought = self._thought, ""
        if thought:
            self._put("thinking", self._dim(thought))

    def _dim(self, line: str, *, whole: bool = True) -> str:
        return render(Text(safe(line), DIM), self.term.width(), 4, whole=whole)

    def _on_message(self, event: Event) -> None:
        message = event.data["message"]
        if self._stream is None and message.text.strip():  # it did not come in pieces
            self._on_text(Event("text", data={"delta": redact(message.text)}))
        self._close(cut=message.stop_reason in ("aborted", "error", "length"))

    def _close(self, *, cut: bool = False) -> None:
        """End the text that is being written; a stopped answer keeps the line it was in."""
        self._end_thought()
        stream, self._stream = self._stream, None
        if stream:
            self._put("text", stream.finish() + render(Text("…", DIM)) * cut)

    # ---- tool calls

    def _on_tool_start(self, event: Event) -> None:
        if "/" in event.data["id"]:  # made by the code of another call
            return
        self._close()
        data, member = event.data, event.data.get("member", "")
        by = _named(member)
        call = self._open[member, data["id"]] = Call(data["name"], dict(data["args"]), data["preview"], by=by)
        self.term.state = f"{by} {_name(call.name)}".lstrip()
        if by:  # one row in progress cannot show several calls
            self.term.write()
        else:
            self._show(call)

    def _on_tool_output(self, event: Event) -> None:
        if call := self._open.get(("", event.data["id"])):
            call.output = (call.output + event.data["text"])[-100_000:]
            self._show(call)

    def _show(self, call: Call) -> None:
        """The call while it runs, with the end of its output."""
        width = self.term.width()
        last = _output("\n".join(call.output.rstrip("\n").rsplit("\n", OUTPUT_ROWS)[-OUTPUT_ROWS:]))
        rows = [render(head(call, width), width), *_folded(Text(last), OUTPUT_ROWS, width, self.how)]
        self._put("call", "", "".join(rows).rstrip("\n"))

    def _on_tool_end(self, event: Event) -> None:
        data = event.data
        call = self._open.pop((data.get("member", ""), data["id"]), None)
        if call:
            call.result, call.seconds, call.refused = data["result"], data["elapsed"], data["refused"]
            images = [block for block in call.result.content if isinstance(block, Image)]
            if isinstance(call.result.value, EvalResult):
                images = call.result.value.images  # those that the model did not get, too
            session = _store.live.get(event.session)
            if session is not None and images and call.name != "read":
                call.images = save_images(session, images)
            self.calls.append(call)
            self.term.drain()  # what C code printed goes before the row
            self._put("call", call_rows(call, self.term.width(), whole=_everything(), how=self.how))
            self._doing("thinking")
        self._stop_if_wanted(event)

    def whole(self, number: int = 1) -> str:
        """The last calls in full."""
        return "\n".join(call_rows(call, self.term.width(), whole=True) for call in list(self.calls)[-number:])

    # ---- the rest

    def _on_turn_end(self, event: Event) -> None:
        """Hand over what the person sent meanwhile."""
        session = _store.live.get(event.session)
        if session is not None and not self._stop_if_wanted(event):
            for text in self.term.steers():
                self.sent.append(redact(text))
                session.steer(text)

    def _stop_if_wanted(self, event: Event) -> bool:
        """End the run after a Ctrl-C that the code caught."""
        session = _store.live.get(event.session)
        if stop := self.term.interrupted and session is not None:
            session.root.cancel()  # the team, when it is a member
        return stop

    def _on_queue(self, event: Event) -> None:
        data = event.data
        if data["op"] != "take" or data["kind"] not in ("steer", "follow_up"):
            return
        if data["text"] in self.sent:
            self.sent.remove(data["text"])
        else:  # sent by code
            self.term.write(f"{'steer' if data['kind'] == 'steer' else 'next'}> {safe(data['text'])}\n")

    def _on_usage(self, event: Event) -> None:
        session = _store.live.get(event.session)
        if session is not None and session.root._run:
            self.term.spent = spent(session.root._run.rows)

    def _on_retry(self, event: Event) -> None:
        after = f" in {event.data['delay']:.1f} s" if event.data["delay"] else ""
        self._close(cut=True)
        self.say(f"{_by(event)}retrying{after} ({' '.join(str(event.data['reason']).split())[:200]})")
        self._doing("retrying")

    def _on_notice(self, event: Event) -> None:
        text, by = event.data["text"], _by(event)
        if not text.startswith(by[:-2]):  # a team that speaks of its member names it
            text = by + text
        self.say(text, "default" if event.data["level"] == "warn" else "")

    def _on_compact(self, event: Event) -> None:
        before, after = (_text.count(event.data[key]) for key in ("tokens_before", "tokens_after"))
        self.say(f"compacted · {before} to {after} tokens")

    def _on_run_end(self, event: Event) -> None:
        status, session = event.data["status"], _store.live.get(event.session)
        self._close(cut=status != "done")
        self._open.clear()
        self.ended, self.term.state = True, ""
        if session is not None:
            rows = session._run.rows if session._run else []
            if not session._run and status != "aborted":
                status += ", replayed from a recording"
            row = status_row(status, session.model, rows, context_left(session), single=not self.how)
            self.say(row, kind="status")

    # ---- questions

    def approve(self, request: Approval) -> Answer:
        run = _loop.current_run()
        who, child = "", None if run is None else run.session
        if child is not None and child.parent is not None:
            team = getattr(child.parent, "members", {})
            who = f"sub-agent {next((n for n, x in team.items() if x is child), child.name or child.id)}: "
            request = replace(request, summary=request.summary.removeprefix(who))
        return as_person(lambda: self._approve(request, who))

    def _approve(self, request: Approval, who: str) -> Answer:
        same = (call for call in reversed(self._open.values()) if call.name == request.tool and not who)
        running = next(same, None)
        call = running or Call(request.tool, {"code": request.detail}, request.summary)
        width, rule = self.term.width(), request.rule
        cut = self._put_request(request, call, width)
        always = " · a always (session) · p always (project)" if rule else ""
        rows = [
            render(Text(f"? {safe(who)}Allow {safe(_name(request.tool))}?", "bold"), width),
            render(Text(f"y yes{always} · n no, or n and what to do instead"), width, 4),
        ]
        if rule:
            rows.append(render(Text(f"a and p allow {safe(rule)}", DIM), width, 4))
        question = "".join(rows)
        for _ in range(_TRIES):
            text = self.term.ask(question)
            question = ""
            if cut and text == "?":
                question = render(self._detail(request, call), width, 4)
                continue
            if answer := approval(text, rule):
                if answer.allow and answer.scope != "once":
                    kept = "project" if answer.scope == "always" and _config.trusted() else "session"
                    self.say(f"  allowed {rule} for this {kept}", kind="question")
                call.declined = not answer.allow
                if running:
                    self._show(running)
                return answer
            if text.lower() in ("a", "always", "p", "project"):
                self.say("  a and p are not offered: no rule covers this", kind="question")
            else:
                self.say(
                    f"  not an answer · y{', a, p' if rule else ''}, n, or n and what to do instead", kind="question"
                )
        self.say(f"  no valid answer after {_TRIES} tries · refused", kind="question")
        return Answer(False)

    def _put_request(self, request: Approval, call: Call, width: int) -> bool:
        """Show what needs approval. Returns whether a part of it was left out."""
        self._close()
        row = head(call, width)
        said = row.plain
        rows, cut = [render(row, width)], False
        text = self._detail(request, call)
        lines = text.split("\n", allow_blank=True)
        shown = safe(request.summary)
        if text.plain.strip() not in ("", shown) and (len(lines) > 1 or text.plain not in said):
            cut = len(lines) > DIFF_ROWS
            rows.append(render(Text("\n").join(lines[:DIFF_ROWS]), width, 4))
            if cut:
                rows.append(
                    render(Text(f"(+{counted(len(lines) - DIFF_ROWS, 'more line')} · ? shows all)", DIM), width, 4)
                )
        if shown not in said:
            rows.append(render(Text(shown), width, 4))
        level = _gate.LABELS[request.level] if 0 <= request.level < len(_gate.LABELS) else ""
        rows.append(render(Text(" · ".join(filter(None, [safe(request.reason), level])), DIM), width, 4))
        self._put("question", "".join(rows))
        return cut

    @staticmethod
    def _detail(request: Approval, call: Call) -> Text:
        if request.tool == "python":
            text = code(safe(request.detail).strip("\n"))
        elif request.tool == "edit":
            text = diff_text(request.detail)
        else:
            text = Text(safe(request.detail).strip("\n"))
        text.no_wrap = False  # a person who approves has to see all of a long line
        return text

    def ask(self, questions: list[Question]) -> list[str]:
        return as_person(lambda: [self._ask(question) for question in questions])

    def _ask(self, question: Question) -> str:
        width, options = self.term.width(), [safe(option) for option in question.options]
        rows = [render(Text(f"? {safe(question.question)}", "bold"), width)]
        rows += [render(Text(f"{n:>2}  {option}"), width, 4) for n, option in enumerate(options, 1)]
        if options:
            hint = "Numbers, separated by commas, or your own words" if question.multi else "A number or your own words"
            rows.append(render(Text(hint, DIM), width, 4))
        self._close()
        self._put("question", "", " ")  # a blank row before the first question
        text = self.term.ask("".join(rows))
        self._blank = False
        answer = choices(text, question.options, multi=question.multi)
        if answer != text.strip():  # what is understood is seen
            self.say(f"  {answer}", kind="question")
        return answer

    def secret(self, question: str) -> str | None:
        """An answer that is not shown while it is typed. `setup()` asks for keys with it."""
        return as_person(lambda: self.term.ask(render(Text(f"? {safe(question)}", "bold"), self.term.width()), True))
