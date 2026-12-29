"""Front ends: what a run shows, and how it asks a person. The plain one and the silent one are here."""

from __future__ import annotations

import contextvars
import re
import sys
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from . import _config, _lane
from ._types import UI, Answer, Approval, Event, Question

if TYPE_CHECKING:
    from ._session import Session

FRONTENDS: list[Callable[[Session], UI | None]] = []  # the first that returns one is used
_ROWS = 12  # of code or a diff shown with a question
_TRIES = 5
# Control characters, and characters that change the direction of text or are not visible. Not the two joiners, which
# emoji and some scripts need.
_UNSAFE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
_asking = threading.RLock()  # one question at a time, whoever asks
_NO = re.compile(r"no?(?:[,.;:!]*\s+(.*)|[,.;:!]*)$", re.IGNORECASE | re.DOTALL)


def pick(session: Session | None) -> UI:
    """The front end for a run that starts here."""
    from ._session import attempt

    settings = session.settings if session is not None else {}
    quiet = settings.get("quiet")
    if quiet or (quiet is None and _config.get("quiet")) or (_lane.in_agent() and not getattr(session, "parent", None)):
        return QuietUI()
    if session is not None:
        for make in FRONTENDS:
            if (ui := make(session)) is not None:
                return ui
    asking = SimpleNamespace(_run=None) if session is None else session  # a question without a session is of no run
    if (ui := attempt("_jupyter", "ui", asking) or attempt("_console", "ui", asking)) is not None:
        return ui
    person, verbose = _config.can_ask(), _config.get("verbose")
    return PlainUI(can_ask=person) if (person if verbose is None else verbose) else QuietUI()


def safe(text: str) -> str:
    """Text that cannot move the cursor, change the terminal or hide a part of itself."""
    return _UNSAFE.sub(lambda match: f"<U+{ord(match[0]):04X}>", text.replace("\r\n", "\n"))


class QuietUI:
    """Shows nothing and asks nothing."""

    can_ask = False

    def emit(self, event: Event) -> None: ...

    def approve(self, request: Approval) -> Answer:
        return Answer(False)

    def ask(self, questions: list[Question]) -> list[str]:
        return []


class ChildUI(QuietUI):
    """The front end of a sub-agent: it shows nothing, and its questions go to the person of its parent."""

    def __init__(self, parent: UI) -> None:
        self.parent, self.can_ask = parent, parent.can_ask
        if secret := getattr(parent, "secret", None):  # a front end that hides what is typed itself
            self.secret = secret

    def approve(self, request: Approval) -> Answer:
        return self.parent.approve(request)

    def ask(self, questions: list[Question]) -> list[str]:
        return self.parent.ask(questions)


class PlainUI:
    """Lines of text: the answer while it arrives, one line for each tool call, and questions on the terminal."""

    def __init__(self, *, can_ask: bool = True) -> None:
        self.can_ask = can_ask
        self._calls: dict[str, str] = {}  # what each running call does
        self._column = 0  # 0 at the start of a line

    def emit(self, event: Event) -> None:
        kind, data = event.type, event.data
        if kind == "text":
            self._write(safe(data["delta"]))
        elif kind == "message":
            self._line()
        elif kind == "tool_start" and "/" not in data["id"]:  # else a call by the code of another
            self._calls[data["id"]] = f"  {data['name']}  {safe(data['preview'])}"
        elif kind == "tool_end" and data["id"] in self._calls:
            outcome = "refused" if data["refused"] else "failed" if data["result"].is_error else "ok"
            self._line(f"{self._calls.pop(data['id'])}  [{outcome}, {_seconds(data['elapsed'])}]")
        elif kind == "retry":
            after = f" in {data['delay']:.0f} s" if data["delay"] else ""
            self._line(f"  Trying again{after}: {safe(data['reason'])}")
        elif kind == "notice":
            self._line(f"  {safe(data['text'])}")
        elif kind == "run_end":
            self._calls.clear()
            self._line()

    def _write(self, text: str) -> None:
        from ._evaluate import real_stdout

        if text:
            out = real_stdout() if self.can_ask else sys.stderr  # what a script prints stays its own
            encoding = getattr(out, "encoding", None) or "utf-8"
            out.write(text.encode(encoding, "replace").decode(encoding))
            out.flush()
            self._column = 0 if text.endswith("\n") else 1

    def _line(self, text: str = "") -> None:
        """Write a line of its own; without text, end the one that is open."""
        self._write(("\n" if self._column else "") + (f"{text}\n" if text else ""))

    # ---- questions

    def approve(self, request: Approval) -> Answer:
        return as_person(lambda: self._approve(request))

    def _approve(self, request: Approval) -> Answer:
        self._line(f"  {request.tool}: {safe(request.summary)}")
        rows = safe(request.detail).strip("\n").split("\n") if request.detail != request.summary else []
        for row in rows[:_ROWS]:
            self._line(f"    {row}")
        if len(rows) > _ROWS:
            self._line(f"    (+{len(rows) - _ROWS} more lines)")
        self._line(f"  It needs your approval: {safe(request.reason)}.")
        rule = request.rule
        always = f" · a always this session · p always in this project ({safe(rule)})" if rule else ""
        question = f"  Allow it? y yes{always} · n no, or n and what to do instead:"
        for _ in range(_TRIES):
            answer = self._read(question).strip()
            word = answer.lower()
            if word in ("y", "yes"):
                return Answer(True)
            if rule and word in ("a", "always", "session"):
                return Answer(True, "session")
            if rule and word in ("p", "project"):
                return Answer(True, "always")
            if found := _NO.fullmatch(answer):
                return Answer(False, text=(found[1] or "").strip() or None)
            question = f"  Please answer y{', a, p' if rule else ''} or n:"
        return Answer(False, text=None)

    def ask(self, questions: list[Question]) -> list[str]:
        return as_person(lambda: [self._ask(question) for question in questions])

    def _ask(self, question: Question) -> str:
        self._line(f"  {safe(question.question)}")
        options = question.options
        for number, option in enumerate(options, 1):
            self._line(f"    {number}  {safe(option)}")
        hint = "Numbers, separated by commas, or your own words:" if question.multi else "A number or your own words:"
        answer = self._read(f"  {hint if options else '>'}").strip()
        parts = [part.strip() for part in answer.split(",")] if question.multi else [answer]
        if options and all(part.isdecimal() and 0 < int(part) <= len(options) for part in parts):
            return ", ".join(options[int(part) - 1] for part in parts)
        return answer

    def _read(self, question: str) -> str:
        """A line that the person types now. What was typed before does not count."""
        from ._setup import Terminal

        answer = Terminal().text(question)
        self._column = 0
        if answer is None:
            raise KeyboardInterrupt
        return answer


def as_person(ask: Callable[[], Any]) -> Any:
    """Ask outside the context of the agent's code, where the keyboard and the terminal are the person's own."""
    from ._gate import trusted

    with _asking, trusted(), _lane.person():
        return contextvars.Context().run(ask)


def _seconds(elapsed: float) -> str:
    return f"{elapsed:.1f} s" if elapsed < 60 else time.strftime("%M:%S min", time.gmtime(elapsed))
