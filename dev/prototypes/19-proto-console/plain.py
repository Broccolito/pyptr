"""The chat's input and output for a pipe or TERM=dumb: lines in, lines out, no cursor movement."""

from __future__ import annotations

import select
import sys
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager


class Plain:
    """The methods of `Composer`. What is typed while Peter works waits for the next prompt."""

    live = state = ""
    interrupted = False

    def __init__(self) -> None:
        self.tty = sys.stdin.isatty()
        self._next: deque[str] = deque()

    def __enter__(self) -> Plain:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def write(self, rows: str = "", live: str = "") -> None:
        if rows:
            print(rows, end="" if rows.endswith("\n") else "\n", flush=True)

    def read(self) -> str | None:
        if self._next:
            return self._next.popleft()
        return self._line("peter> ")

    def steers(self) -> list[str]:
        return []

    def drop_queue(self) -> list[str]:
        return []

    def ask(self, question: str) -> str:
        self.write(question)
        while self.tty and select.select([sys.stdin], [], [], 0)[0]:  # typed before the question
            self._next.append(sys.stdin.readline().strip())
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
        print(label, end="", flush=True)
        line = sys.stdin.readline()
        if not self.tty or not line:
            print(line.rstrip("\n"), flush=True)
        return line.strip() if line else None
