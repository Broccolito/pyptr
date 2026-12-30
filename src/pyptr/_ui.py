"""Front ends: what a run shows, and how it asks a person. The plain one and the silent one are here."""

from __future__ import annotations

import contextvars
import sys
import threading
import unicodedata
from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TextIO

from . import _config, _lane
from ._types import UI, Answer, Approval, Event, Question

if TYPE_CHECKING:
    from ._session import Session

FRONTENDS: list[Callable[[Session], UI | None]] = []  # the first that returns one is used
_ROWS = 12  # of code or a diff shown with a question
_TRIES = 5
_asking = _lane.fork_safe(threading.RLock())  # one question at a time, whoever asks


def pick(session: Session | None) -> UI:
    """The front end for a run that starts here."""
    from ._session import attempt

    settings = session.settings if session is not None else {}
    quiet = settings.get("quiet")
    if (
        quiet
        or (quiet is None and _config.get("quiet"))
        or (_lane.in_agent() and getattr(session, "parent", None) is None)
    ):
        return QuietUI()
    if session is not None:
        for make in FRONTENDS:
            if (ui := make(session)) is not None:
                return ui
    asking = SimpleNamespace(_run=None) if session is None else session  # a question without a session is of no run
    if (ui := attempt("_jupyter", "ui", asking) or attempt("_console", "ui", asking)) is not None:
        return ui
    person, verbose = _config.can_ask(), _config.get("verbose")
    if person if verbose is None else verbose:
        from ._evaluate import real_stdout

        return PlainUI(can_ask=person, aside=not (person and real_stdout().isatty()))
    return QuietUI() if verbose is False else ScriptUI()


def safe(text: str) -> str:
    """Text that cannot move the cursor, change the terminal or hide a part of itself.

    Control, format and surrogate characters are shown as codes. Not the two joiners, which emoji and some scripts need.
    """
    text = text.replace("\r\n", "\n")
    if text.replace("\n", "").replace("\t", "").isprintable():
        return text
    return "".join(
        c if c in "\n\t\u200c\u200d" or unicodedata.category(c) not in ("Cc", "Cf", "Cs") else f"<U+{ord(c):04X}>"
        for c in text
    )


class QuietUI:
    """Shows nothing and asks nothing."""

    can_ask = False

    def emit(self, event: Event) -> None: ...

    def approve(self, request: Approval) -> Answer:
        return Answer(False)

    def ask(self, questions: list[Question]) -> list[str]:
        return []


class ScriptUI(QuietUI):
    """The front end of a script that nobody watches: it shows nothing, and a warning becomes a Python warning."""

    def emit(self, event: Event) -> None:
        if event.type == "notice" and event.data["level"] == "warn":
            from ._errors import warn

            warn(safe(event.data["text"]))


class ChildUI(QuietUI):
    """The front end of a sub-agent: its questions go to the person of its parent.

    It shows nothing but how the members of a team start and end, as output of the call that waits for them.
    """

    def __init__(self, parent: UI) -> None:
        self.parent, self.can_ask = parent, parent.can_ask
        if secret := getattr(parent, "secret", None):  # a front end that hides what is typed itself
            self.secret = secret

    def emit(self, event: Event) -> None:
        from ._store import live

        if event.type == "notice" and "member" in event.data:
            above = live[event.session].parent
            if above is not None and above._run and above._run.call_id:
                above.emit("tool_output", id=above._run.call_id, text=f"{event.data['text']}\n")

    def approve(self, request: Approval) -> Answer:
        return self.parent.approve(request)

    def ask(self, questions: list[Question]) -> list[str]:
        return self.parent.ask(questions)


class PlainUI:
    """Lines of text: the answer while it arrives, one line for each tool call, and questions on the terminal.

    With `aside` the lines go to standard error: what a script prints into a file stays its own.
    """

    def __init__(self, *, can_ask: bool = True, aside: bool = False) -> None:
        self.can_ask, self.aside = can_ask, aside
        self._calls: dict[str, str] = {}  # what each running call does
        self._column = 0  # 0 at the start of a line
        self._screen: TextIO | None = None  # where a question goes, when not to standard output

    def emit(self, event: Event) -> None:
        kind, data = event.type, event.data
        if kind == "text":
            self._write(safe(data["delta"]))
        elif kind == "message":
            self._line()
        elif kind == "tool_start" and "/" not in data["id"]:  # else a call by the code of another
            self._calls[data["id"]] = f"  {data['name']}  {safe(data['preview'])}"
        elif kind == "tool_end" and data["id"] in self._calls:
            from ._console.grammar import elapsed

            outcome = "refused" if data["refused"] else "failed" if data["result"].is_error else "ok"
            if data["result"].details.get("status") == "interrupt":
                outcome = "stopped"
            self._line(f"{self._calls.pop(data['id'])}  [{outcome}, {elapsed(data['elapsed'])}]")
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
            out = self._screen or (sys.stderr if self.aside else real_stdout())
            encoding = getattr(out, "encoding", None) or "utf-8"
            out.write(text.encode(encoding, "replace").decode(encoding))
            out.flush()
            self._column = 0 if text.endswith("\n") else 1

    def _line(self, text: str = "") -> None:
        """Write a line of its own; without text, end the one that is open."""
        self._write(("\n" if self._column else "") + (f"{text}\n" if text else ""))

    # ---- questions

    def approve(self, request: Approval) -> Answer:
        return as_person(lambda: self._on_screen(lambda: self._approve(request)))

    def _on_screen(self, ask: Callable[[], Any]) -> Any:
        """Ask where the person types, also when standard output goes into a file."""
        from ._setup import screen

        with screen() as self._screen:
            try:
                return ask()
            finally:
                self._screen = None

    def _approve(self, request: Approval) -> Answer:
        from ._console.grammar import approval, counted

        self._line(f"  {request.tool}: {safe(request.summary)}")
        rows = safe(request.detail).strip("\n").split("\n") if request.detail != request.summary else []
        for row in rows[:_ROWS]:
            self._line(f"    {row}")
        if len(rows) > _ROWS:
            self._line(f"    (+{counted(len(rows) - _ROWS, 'more line')})")
        self._line(f"  It needs your approval: {safe(request.reason)}.")
        rule = request.rule
        always = f" · a always this session · p always in this project ({safe(rule)})" if rule else ""
        question = f"  Allow it? y yes{always} · n no, or n and what to do instead:"
        for _ in range(_TRIES):
            if (answer := approval(self._read(question), rule)) is not None:
                return answer
            question = f"  Please answer y{', a, p' if rule else ''} or n:"
        return Answer(False)

    def ask(self, questions: list[Question]) -> list[str]:
        return as_person(lambda: self._on_screen(lambda: [self._ask(question) for question in questions]))

    def _ask(self, question: Question) -> str:
        from ._console.grammar import choices

        self._line(f"  {safe(question.question)}")
        options = question.options
        for number, option in enumerate(options, 1):
            self._line(f"    {number}  {safe(option)}")
        hint = "Numbers, separated by commas, or your own words:" if question.multi else "A number or your own words:"
        return choices(self._read(f"  {hint if options else '>'}"), options, multi=question.multi)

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
