"""The same small console built four ways. Each takes the stream it writes to and has write(), typed() and close()."""

from __future__ import annotations

import codecs
import contextlib
import os
import re
import shutil
import sys
import termios
import threading
import tty
from collections.abc import Callable
from typing import TextIO

from wcwidth import wcwidth


class Chosen:
    """composer.py."""

    def __init__(self, out: TextIO) -> None:
        import composer
        self.term = composer.Composer()
        self.term._out.stdout = out
        self.term.__enter__()
        self.term.busy, self.term.state = True, "python"
        self.write = self.term.write

    def typed(self) -> str:
        return self.term.draft.text

    def close(self) -> None:
        self.term.__exit__()


class PatchStdout:
    """prompt_toolkit as documented: PromptSession on a thread, print() through patch_stdout()."""

    def __init__(self, out: TextIO) -> None:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.patch_stdout import patch_stdout

        sys.stdout = out
        self.session = PromptSession("peter> ")
        ready, self.done = threading.Event(), threading.Event()

        def run() -> None:
            with patch_stdout(raw=True):
                ready.set()
                with contextlib.suppress(EOFError):
                    self.session.prompt(handle_sigint=False)
            self.done.set()

        threading.Thread(target=run, daemon=True).start()
        ready.wait()

    def write(self, rows: str = "", live: str = "") -> None:
        if rows:
            print(rows, end="")

    def typed(self) -> str:
        return self.session.default_buffer.text

    def close(self) -> None:
        self.session.app.loop.call_soon_threadsafe(lambda: self.session.app.exit(exception=EOFError()))
        self.done.wait()


class Keys:
    """A minimal line editor for the two variants without one: insert, backspace, arrows, Ctrl-U, paste."""

    def __init__(self, changed: Callable[[], None]) -> None:
        self.text, self.at, self.changed = "", 0, changed
        self.old = termios.tcgetattr(0)
        tty.setraw(0, termios.TCSANOW)
        mode = termios.tcgetattr(0)
        mode[1] |= termios.OPOST
        termios.tcsetattr(0, termios.TCSANOW, mode)
        threading.Thread(target=self.run, daemon=True).start()

    def run(self) -> None:
        decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        pending = ""
        while data := os.read(0, 4096):
            pending += decode(data)
            while pending:
                if pending.startswith("\x1b"):
                    if pending.startswith("\x1b[200~"):
                        if "\x1b[201~" not in pending:
                            break
                        body, _, pending = pending[6:].partition("\x1b[201~")
                        self.insert(body.replace("\r\n", "\n").replace("\r", "\n"))
                        continue
                    if not (key := re.match(r"\x1b(\[[\d;]*[A-Za-z~]|O.|[^\[O])", pending)):
                        break
                    pending = pending[key.end():]
                    self.at = min(max(self.at + {"\x1b[D": -1, "\x1b[C": 1}.get(key[0], 0), 0), len(self.text))
                    continue
                key, pending = pending[0], pending[1:]
                if key == "\x7f" and self.at:
                    self.text, self.at = self.text[: self.at - 1] + self.text[self.at:], self.at - 1
                elif key == "\x15":
                    self.text, self.at = self.text[self.at:], 0
                elif key.isprintable():
                    self.insert(key)
            self.changed()

    def insert(self, text: str) -> None:
        self.text, self.at = self.text[: self.at] + text + self.text[self.at:], self.at + len(text)

    def restore(self) -> None:
        termios.tcsetattr(0, termios.TCSANOW, self.old)


class RichLive:
    """rich.live redraws a region under the rows printed by the console. It has no input and no cursor."""

    def __init__(self, out: TextIO) -> None:
        from rich.console import Console
        from rich.live import Live
        self.console = Console(file=out, force_terminal=True, highlight=False)
        self.row = ""
        self.live = Live(console=self.console, auto_refresh=False, redirect_stdout=False, redirect_stderr=False,
                         transient=True)
        self.live.start()
        self.keys = Keys(self.draw)
        self.draw()

    def draw(self) -> None:
        from rich.console import Group
        from rich.text import Text
        before, after = self.keys.text[: self.keys.at], self.keys.text[self.keys.at:]
        draft = Text.assemble("peter> ", before, (after[:1] or " ", "reverse"), after[1:])
        rows = [Text.from_ansi(self.row)] * bool(self.row)
        self.live.update(Group(*rows, Text("▌ python   enter steer"), draft), refresh=True)

    def write(self, rows: str = "", live: str = "") -> None:
        from rich.text import Text
        self.row = live
        if rows:
            self.console.print(Text.from_ansi(rows.rstrip("\n")))
        self.draw()

    def typed(self) -> str:
        return self.keys.text

    def close(self) -> None:
        self.live.stop()
        self.keys.restore()


class ByHand:
    """Escape codes only: erase the bottom rows, write, draw them again, in one write()."""

    def __init__(self, out: TextIO) -> None:
        self.out, self.row, self.up = out, "", 0
        self.lock = threading.Lock()
        self.keys = Keys(lambda: self.write(live=self.row))
        self.write()

    def write(self, rows: str = "", live: str = "") -> None:
        with self.lock:
            self.row = live
            width = shutil.get_terminal_size().columns
            draft = "peter> " + self.keys.text
            bottom = [*live.split("\n")] * bool(live) + ["▌ python   enter steer"]
            height, column = self._place(draft, width)
            row, x = self._place(draft[: 7 + self.keys.at], width)
            text = "\r" + (f"\x1b[{self.up}A" if self.up else "") + "\x1b[J" + rows
            text += "\n".join([*bottom, draft]) + ("" if column else " \r")
            text += (f"\x1b[{height - row}A" if height > row else "") + "\r" + (f"\x1b[{x}C" if x else "")
            self.up = len(bottom) + row
            self.out.write("\x1b[?2026h" + text + "\x1b[?2026l")
            self.out.flush()

    @staticmethod
    def _place(text: str, width: int) -> tuple[int, int]:
        """The row and column after `text`."""
        row = column = 0
        for char in text:
            cells = max(wcwidth(char), 0)
            if char == "\n" or column + cells > width:
                row, column = row + 1, 0
            column += cells
        return (row + 1, 0) if column == width else (row, column)

    def typed(self) -> str:
        return self.keys.text

    def close(self) -> None:
        self.out.write("\r" + f"\x1b[{self.up}A" * bool(self.up) + "\x1b[J")
        self.out.flush()
        self.keys.restore()


VARIANTS = {"chosen": Chosen, "patch_stdout": PatchStdout, "rich_live": RichLive, "by_hand": ByHand}


if __name__ == "__main__":  # python compare/variants.py by_hand: look at one of them
    import time
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent.parent))
    shown = VARIANTS[sys.argv[1]](open(os.dup(1), "w"))
    shown.write("".join(f"earlier {n}\n" for n in range(30)))  # a full screen, as in a chat
    for n in range(20):
        shown.write(f"row {n}\n")
        for i in range(10):
            shown.write("", "a row still being written, word by word, up to here"[: 20 + 3 * i])
            time.sleep(0.1)
    shown.close()
