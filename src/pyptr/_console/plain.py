"""The terminal without an input line of its own: for pipes and TERM=dumb, and for a single call."""

from __future__ import annotations

import os
import re
import select
import shutil
import stat
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import Context
from typing import Any

from .._ui import safe
from .grammar import more
from .markdown import BLUE, Text, render

_ASCII = str.maketrans(
    {"▎": "|", "▌": "#", "\u203a": ">", "·": "-", "…": "...", "↳": "->", "↑": "Up", "•": "*", "◦": "-", "─": "-"}
)


def _size(file: Any) -> os.terminal_size:
    try:
        columns, lines = os.get_terminal_size(file.fileno())
    except (AttributeError, OSError, ValueError):
        columns = lines = 0
    return os.terminal_size((columns or 80, lines or 24))


class _Lines:
    """A terminal where nobody types while Peter works."""

    live = state = spent = ""
    interrupted = False
    drain: Callable[[], None] = staticmethod(lambda: None)

    def steers(self) -> list[str]:
        return []


class Plain(_Lines):
    """The methods of `Composer`, in lines and without escape codes. What is typed while Peter works waits."""

    label = "peter> "
    more: Callable[[], str]

    def __init__(self) -> None:
        from .._setup import screen

        # Its own descriptors: the chat points 0, 1 and 2 elsewhere. Behind a pipe, as in `| tee`, somebody may read.
        self._screen = nullcontext() if stat.S_ISFIFO(os.fstat(1).st_mode) else screen()
        self._in = open(os.dup(0), errors="replace")  # noqa: SIM115
        self._out = self._screen.__enter__() or open(os.dup(1), "w", errors="replace")  # noqa: SIM115
        self.person = self._in.isatty()  # else the lines come from a program
        self._next: deque[str] = deque()
        self._labeled = False  # a label waits for its line: what else is shown starts a new row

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
        """The next prompt, or None when the person leaves. `idle` is called now and then while a person types none."""
        leaving = False
        while True:
            try:
                idle()
                if self._next:
                    self._print(f"{self.label}{self._next[0]}\n")
                    return self._next.popleft()
                if not self._labeled:
                    self._label(self.label)
                if self.person and not self._typed(0.1):
                    continue
                line = self._line()
                while line is not None and (rest := more(line)) is not None:
                    self._label("... ")
                    following = self._line()
                    if following is None:
                        return line
                    line = rest + following
                return line if line is None else line.strip()
            except KeyboardInterrupt:
                if leaving:
                    return None
                leaving = True
                self._print("ctrl-c again leaves\n")

    def queued(self) -> bool:
        return bool(self._next)

    def keep(self) -> None:
        if left := " · ".join(self._next):
            self._print(f"  ↳ not sent · {safe(left)}\n")
        self._next.clear()

    def ask(self, question: str, secret: bool = False) -> str:
        """Show a question and read the answer: typed after it on a terminal, else the next line."""
        self.write(question)
        if secret:
            from .._setup import Terminal

            return Terminal().secret("  >") or ""
        if self.person:
            self._set_aside()
        self._label("  > ")
        answer = self._line()
        if answer is None:
            raise KeyboardInterrupt
        return answer.strip()

    def _set_aside(self) -> None:
        """What was typed before the question is no answer to it. A whole line becomes the next prompt."""
        if sys.platform == "win32":
            import msvcrt

            while msvcrt.kbhit():
                msvcrt.getwch()
            return
        import termios

        while self._typed(0) and (early := self._in.readline()):
            self._next.append(early.strip())
        termios.tcflush(self._in, termios.TCIFLUSH)  # a line without its end would go before the answer

    def _typed(self, seconds: float) -> bool:
        """Whether something is typed on the terminal, now or within `seconds`."""
        if sys.platform == "win32":  # select() takes only sockets there
            import msvcrt

            time.sleep(seconds)
            return msvcrt.kbhit()
        return bool(select.select([self._in], [], [], seconds)[0])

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
        self._out.write("\n" * self._labeled + text)
        self._out.flush()
        self._labeled = False

    def _label(self, label: str) -> None:
        self._print(label)
        self._labeled = True

    def _line(self) -> str | None:
        line = self._in.readline()
        self._labeled = False
        if not self.person or not line:
            self._print(line.rstrip("\n") + "\n")
        return line.rstrip("\r\n") if line else None


class Inline(_Lines):
    """A terminal that shows one call: finished rows stay, and the row in progress is drawn over."""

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
        if threading.current_thread() is not threading.main_thread():
            text = text.replace("\n", "\r\n")  # the Python prompt that waits there has the terminal in raw mode
        encoding = getattr(out, "encoding", None) or "utf-8"
        out.write(text.encode(encoding, "replace").decode(encoding))
        out.flush()
        self._drawn = len(kept)

    def width(self) -> int:
        from .._evaluate import real_stdout

        return _size(real_stdout()).columns

    def ask(self, question: str, secret: bool = False) -> str:
        from .._setup import Terminal

        state, self.state = self.state, ""
        self.write(question)
        answer = Terminal().secret("  \u203a") if secret else Terminal().text("  \u203a")
        self.state = state
        if answer is None:
            raise KeyboardInterrupt
        return answer.strip()


class Boxed(Inline):
    """The console of Positron: output that can be drawn over, and an input box that `box` reads."""

    def __init__(self, box: Callable[..., str | None], context: Context) -> None:
        super().__init__()
        self._box, self._context = box, context  # that of the person's cell, also in a thread of the agent's code

    def write(self, rows: str = "", live: str = "") -> None:
        self._context.copy().run(super().write, rows, live)

    def width(self) -> int:
        return shutil.get_terminal_size().columns  # Positron keeps COLUMNS up to date

    def ask(self, question: str, secret: bool = False) -> str:
        state, self.state = self.state, ""
        self.write(question)
        answer = self._box("  \u203a", password=secret)
        self.state = state
        return "n" if answer is None else answer
