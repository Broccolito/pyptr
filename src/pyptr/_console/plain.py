"""The terminal without an input line of its own: for pipes and TERM=dumb, and for a single call."""

from __future__ import annotations

import os
import re
import select
import sys
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from .grammar import more
from .markdown import BLUE, Text, clean, render

_ASCII = str.maketrans(
    {"▎": "|", "▌": "#", "\u203a": ">", "·": "-", "…": "...", "↳": "->", "↑": "Up", "•": "*", "◦": "-", "─": "-"}
)


def _size(file: Any) -> os.terminal_size:
    try:
        columns, lines = os.get_terminal_size(file.fileno())
    except (AttributeError, OSError, ValueError):
        columns = lines = 0
    return os.terminal_size((columns or 80, lines or 24))


class Plain:
    """The methods of `Composer`, in lines and without escape codes. What is typed while Peter works waits."""

    live = state = spent = ""
    label = "peter> "
    more: Callable[[], str]
    drain: Callable[[], None] = staticmethod(lambda: None)
    interrupted = False

    def __init__(self) -> None:
        # Its own descriptors: the chat points 0, 1 and 2 elsewhere.
        self._in, self._out = open(os.dup(0), errors="replace"), open(os.dup(1), "w", errors="replace")  # noqa: SIM115
        self.person = self._in.isatty()  # else the lines come from a program
        self._next: deque[str] = deque()

    def __enter__(self) -> Plain:
        return self

    def __exit__(self, *exc: object) -> None:
        self._in.close()
        self._out.close()

    def write(self, rows: str = "", live: str = "") -> None:
        if rows:
            self._print(re.sub(r"\x1b\[[\d;]*m", "", rows if rows.endswith("\n") else rows + "\n"))

    def width(self) -> int:
        return _size(self._out).columns

    def read(self, idle: Callable[[], None]) -> str | None:
        leaving = False
        while True:
            try:
                idle()
                if self._next:
                    self._print(f"{self.label}{self._next[0]}\n")
                    return self._next.popleft()
                line = self._line(self.label)
                while line is not None and (rest := more(line)) is not None:
                    following = self._line("... ")
                    if following is None:
                        return line
                    line = rest + following
                return line if line is None else line.strip()
            except KeyboardInterrupt:
                if leaving:
                    return None
                leaving = True
                self._print("\nctrl-c again leaves\n")

    def steers(self) -> list[str]:
        return []

    def queued(self) -> bool:
        return bool(self._next)

    def keep(self) -> None:
        if left := " · ".join(self._next):
            self._print(f"  ↳ not sent · {clean(left)}\n")
        self._next.clear()

    def ask(self, question: str, secret: bool = False) -> str:
        """Show a question and read the answer: typed after it on a terminal, else the next line."""
        self.write(question)
        if secret:
            from .._setup import Terminal

            return Terminal().secret("  >") or ""
        if self.person:
            self._set_aside()
        answer = self._line("  > ")
        if answer is None:
            raise KeyboardInterrupt
        return answer.strip()

    def _set_aside(self) -> None:
        """What was typed before the question is no answer to it. It becomes the next prompt."""
        if sys.platform == "win32":
            import msvcrt

            while msvcrt.kbhit():
                msvcrt.getwch()
            return
        while select.select([self._in], [], [], 0)[0] and (early := self._in.readline()):
            self._next.append(early.strip())

    @contextmanager
    def working(self) -> Iterator[None]:
        try:
            yield
        except KeyboardInterrupt:  # what waited for the end of the run is not sent after a stop
            self.keep()
            raise

    @contextmanager
    def released(self) -> Iterator[None]:
        yield

    def _print(self, text: str) -> None:
        if "utf" not in (self._out.encoding or "").lower():
            text = text.translate(_ASCII)
        self._out.write(text)
        self._out.flush()

    def _line(self, label: str) -> str | None:
        self._print(label)
        line = self._in.readline()
        if not self.person or not line:
            self._print(line.rstrip("\n") + "\n")
        return line.rstrip("\r\n") if line else None


class Inline:
    """A terminal that shows one call: finished rows stay, and the row in progress is drawn over."""

    state = spent = ""
    interrupted = False
    drain: Callable[[], None] = staticmethod(lambda: None)

    def __init__(self) -> None:
        self._drawn = 0  # rows of the part that is drawn over

    def write(self, rows: str = "", live: str = "") -> None:
        from .._evaluate import real_stdout

        out = real_stdout()
        if not live and self.state:
            live = render(Text.assemble(("▌ ", BLUE), self.state), margin=0)
        kept = live.rstrip("\n").split("\n")[-max(1, _size(out).lines - 2) :] if live else []
        up = f"\x1b[{self._drawn - 1}A" * (self._drawn > 1)
        erase = f"\r{up}\x1b[J" if self._drawn else ""
        text = erase + rows + "\n" * bool(rows and not rows.endswith("\n")) + "\n".join(kept)
        encoding = getattr(out, "encoding", None) or "utf-8"
        out.write(text.encode(encoding, "replace").decode(encoding))
        out.flush()
        self._drawn = len(kept)

    def width(self) -> int:
        from .._evaluate import real_stdout

        return _size(real_stdout()).columns

    def steers(self) -> list[str]:
        return []

    def ask(self, question: str, secret: bool = False) -> str:
        from .._setup import Terminal

        state, self.state = self.state, ""
        self.write(question)
        answer = Terminal().secret("  \u203a") if secret else Terminal().text("  \u203a")
        self.state = state
        if answer is None:
            raise KeyboardInterrupt
        return answer.strip()
