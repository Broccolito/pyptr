"""The chat's input and output for a pipe or TERM=dumb: lines in, lines out, no escape codes."""

from __future__ import annotations

import os
import re
import select
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager


class Plain:
    """The methods of `Composer`. What is typed while Peter works waits for the next prompt."""

    live = state = ""
    interrupted = False

    def __init__(self) -> None:
        # Own descriptors: the evaluator points 0, 1 and 2 elsewhere while agent code runs.
        self._in, self._out = open(os.dup(0), errors="replace"), open(os.dup(1), "w", errors="replace")
        self._tty = self._in.isatty()
        self._next: deque[str] = deque()

    def __enter__(self) -> Plain:
        return self

    def __exit__(self, *exc: object) -> None:
        self._in.close()
        self._out.close()

    def write(self, rows: str = "", live: str = "") -> None:
        if rows:
            self._out.write(re.sub(r"\x1b\[[\d;]*m", "", rows if rows.endswith("\n") else rows + "\n"))
            self._out.flush()

    def width(self) -> int:
        try:
            return os.get_terminal_size(self._out.fileno()).columns or 80
        except OSError:
            return 80

    def read(self) -> str | None:
        return self._next.popleft() if self._next else self._line("peter> ")

    def steers(self) -> list[str]:
        return []

    def ask(self, question: str, secret: bool = False) -> str:
        self.write(question)
        while self._tty and select.select([self._in], [], [], 0)[0]:  # typed before the question
            self._next.append(self._in.readline().strip())
        answer = self._line("  > ")
        if answer is None:
            raise KeyboardInterrupt
        return answer

    @contextmanager
    def working(self) -> Iterator[None]:
        yield

    @contextmanager
    def released(self) -> Iterator[None]:
        yield

    def _line(self, label: str) -> str | None:
        self._out.write(label)
        self._out.flush()
        line = self._in.readline()
        if not self._tty or not line:
            self._out.write(line.rstrip("\n") + "\n")
        return line.strip() if line else None
