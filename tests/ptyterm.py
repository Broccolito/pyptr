"""Test helper: a program in a pseudo-terminal, seen through a terminal emulator (pyte).

with Term([sys.executable, "chat.py"]) as t:
    t.wait("peter>").send("hello", ENTER).wait("done")
    assert "You said: hello" in t.text
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import pty
import select
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import time
import warnings
from collections.abc import Callable, Mapping, Sequence

import pyte

ENTER, TAB, ESC, UP, BACKSPACE, LEFT = "\r", "\t", "\x1b", "\x1b[A", "\x7f", "\x1b[D"
CTRL_C, CTRL_D, CTRL_L, CTRL_U, CTRL_Z = "\x03", "\x04", "\x0c", "\x15", "\x1a"


def paste(text: str) -> str:
    return f"\x1b[200~{text}\x1b[201~"


class Term:
    def __init__(
        self,
        argv: Sequence[str],
        cols: int = 80,
        rows: int = 24,
        env: Mapping[str, str] | None = None,
        each_frame: Callable[[Term], None] | None = None,
    ) -> None:
        self.screen = pyte.HistoryScreen(cols, rows, history=100_000, ratio=0.001)
        self.stream = pyte.ByteStream(self.screen)
        self.raw = b""
        self.each_frame = each_frame
        with warnings.catch_warnings(action="ignore"):  # of forking beside threads: another program starts at once
            self.pid, self.fd = pty.fork()
        if self.pid == 0:
            signal.alarm(0)  # what conftest.py sets for a forked child would end the program too
            keep = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TMUX", "COLORTERM")}
            os.execvpe(argv[0], list(argv), {**keep, "TERM": "xterm-256color", **(env or {})})
        self.screen.write_process_input = self.send  # type: ignore[method-assign, assignment]  # cursor reports
        self.resize(cols, rows)

    def __enter__(self) -> Term:
        return self

    def __exit__(self, *exc: object) -> None:
        if exc[0]:
            print(self.transcript)
        with contextlib.suppress(ProcessLookupError, ChildProcessError):
            os.kill(self.pid, signal.SIGKILL)
        os.close(self.fd)  # first: on macOS a process cannot finish while its output waits here
        with contextlib.suppress(ChildProcessError):
            os.waitpid(self.pid, 0)

    @property
    def rows(self) -> list[str]:
        """The visible rows."""
        return [row.rstrip() for row in self.screen.display]

    @property
    def text(self) -> str:
        return "\n".join(self.rows).rstrip()

    @property
    def transcript(self) -> str:
        """The rows that scrolled away, then the visible ones."""
        gone = ("".join(row[x].data for x in range(self.screen.columns)).rstrip() for row in self.screen.history.top)
        return "\n".join([*gone, self.text])

    @property
    def cursor(self) -> tuple[int, int]:
        return self.screen.cursor.y, self.screen.cursor.x

    def send(self, *keys: str) -> Term:
        for key in keys:
            os.write(self.fd, key.encode())
        return self

    def pump(self, seconds: float) -> Term:
        """Let the program run and read what it writes."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0 and self._read(left):
            pass
        return self

    def wait(self, *texts: str, gone: bool = False, timeout: float = 60) -> Term:
        """Read until every text is on the screen, or with `gone` until none is."""
        return self._until(lambda: all((text in self.text) != gone for text in texts), texts, timeout)

    def at(self, row: str, timeout: float = 60) -> Term:
        """Read until the cursor's row is `row`."""
        return self._until(lambda: self.rows[self.screen.cursor.y] == row, row, timeout)

    def _until(self, true: Callable[[], bool], what: object, timeout: float) -> Term:
        end = time.monotonic() + timeout
        while not true():
            if not self._read(max(0.0, end - time.monotonic())) and time.monotonic() > end:
                raise TimeoutError(f"not seen: {what!r}\n{self.transcript}")
        return self

    def resize(self, cols: int, rows: int) -> Term:
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.screen.resize(rows, cols)
        return self

    def exit_status(self, timeout: float = 30) -> int:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.pump(0.05)
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                return os.waitstatus_to_exitcode(status)
        raise TimeoutError(f"still running:\n{self.transcript}")

    def _read(self, timeout: float) -> bool:
        if not select.select([self.fd], [], [], timeout)[0]:
            return False
        try:
            data = os.read(self.fd, 65536)
        except OSError:  # Linux: the program closed the terminal
            data = b""
        if not data:
            time.sleep(min(timeout, 0.05))
            return False
        self.raw += data
        for part in data.splitlines(keepends=True) if not self.each_frame else data.split(b"\x1b[?2026l"):
            self.stream.feed(part)
            if self.each_frame:
                self.each_frame(self)
        return True


class Tmux:
    """The same for a real terminal emulator. `send` takes tmux key names; `-l` sends text as it is."""

    def __init__(self, argv: Sequence[str], cols: int = 80, rows: int = 24) -> None:
        self.folder = tempfile.mkdtemp(prefix="pyptr-")
        self.run(
            "-f", "/dev/null", "new-session", "-d", "-x", str(cols), "-y", str(rows), "env", "-u", "NO_COLOR", *argv
        )

    def run(self, *args: str) -> str:
        return subprocess.run(["tmux", "-S", self.folder + "/socket", *args], capture_output=True, text=True).stdout

    def __enter__(self) -> Tmux:
        return self

    def __exit__(self, *exc: object) -> None:
        if exc[0]:
            print(self.transcript)
        self.run("kill-server")
        shutil.rmtree(self.folder)

    @property
    def text(self) -> str:
        return self.run("capture-pane", "-p").rstrip()

    @property
    def transcript(self) -> str:
        return self.run("capture-pane", "-p", "-S", "-").rstrip()

    def send(self, *keys: str) -> Tmux:
        self.run("send-keys", *keys)
        return self

    def resize(self, cols: int, rows: int) -> Tmux:
        self.run("resize-window", "-x", str(cols), "-y", str(rows))
        return self

    def wait(self, text: str, timeout: float = 60) -> Tmux:
        end = time.monotonic() + timeout
        while text not in self.text:
            if time.monotonic() > end:
                raise TimeoutError(f"{text!r} not shown:\n{self.transcript}")
            time.sleep(0.05)
        return self
