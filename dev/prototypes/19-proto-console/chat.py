"""The chat loop with a scripted agent in place of a model. `python chat.py`, or `from chat import peter`."""

from __future__ import annotations

import builtins
import codecs
import functools
import getpass
import inspect
import os
import pdb
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import markdown
from markdown import DIM, RED
from plain import Plain
from rich.text import Text

ANSWER = """## What I found

The **mean** of `x` is 2.0. This sentence is long enough to need a second row on a narrow terminal, so it \
shows how a row is held until it is complete.

- 中文 and emoji 🎉 keep their columns
- the second item

```python
def mean(x):
    return sum(x) / len(x)  # plain Python
```
"""
SCENES: dict[str, list[tuple[str, str]]] = {
    "demo": [("text", "I will compute it.\n"), ("python", "import time\nx = [1, 2, 3]\nfor i in range(4):\n"
              "    print('row', i)\n    time.sleep(0.5)"), ("text", ANSWER)],
    "ask": [("text", "This needs your permission.\n"), ("ask", "shutil.rmtree('out')"), ("text", "Finished.\n")],
    "spin": [("python", "while True: pass")],
    "sleep": [("python", "import time; time.sleep(60)")],
    "child": [("python", "import os; os.system('echo from a child; sleep 60')")],
    "net": [("request", "")],
    "input": [("python", "name = input('Your name? '); print('hello', name)")],
    "flood": [("python", "for i in range(20000): print('line', i)")],
    "key": [("python", "import getpass; print(len(getpass.getpass('Key? ')))")],
    "bar": [("python", "import time\nfor i in range(20):\n    print(f'\\r{i * 5}%', end='', flush=True)\n"
             "    time.sleep(0.05)\nprint('\\rdone')")],
    "slow": [("python", "import time\ntry:\n    time.sleep(60)\nfinally:\n    time.sleep(1)")],
    "swallow": [("python", "import time\ntry: time.sleep(60)\nexcept BaseException: print('swallowed')"),
                ("text", "Never shown.\n")],
    "debug": [("python", "y = 41\nbreakpoint()\nprint('y is', y)")],
}


class Printed:
    """What code prints, in any pieces: whole rows go to the transcript, the rest is the row in progress."""

    def __init__(self, term: object) -> None:
        self.term, self.tail = term, ""

    def add(self, text: str) -> None:
        *rows, self.tail = (self.tail + text).split("\n")
        self.term.write("".join(self._row(row) + "\n" for row in rows), self._row(self.tail) if self.tail else "")

    def end(self) -> None:
        if self.tail:
            self.add("\n")

    @staticmethod
    def _row(row: str) -> str:  # a progress bar writes its row again after a carriage return
        return "    " + markdown.clean(row.rstrip("\r").rpartition("\r")[2])


@contextmanager
def captured(term: object) -> Iterator[None]:
    """Lines written to stdout and stderr, by Python, C code or a child, go to the transcript."""
    saved = [os.dup(fd) for fd in (0, 1, 2)]
    out, into = os.pipe()
    null = os.open(os.devnull, os.O_RDONLY)

    def pump() -> None:
        printed, decode = Printed(term), codecs.getincrementaldecoder("utf-8")("replace").decode
        while data := os.read(out, 65536):
            printed.add(decode(data))
        printed.end()

    sys.stdout.flush()
    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        for fd, new in enumerate((null, into, into)):
            os.dup2(new, fd)
        os.close(null), os.close(into)
        yield
    finally:
        sys.stdout.flush()
        for fd, old in enumerate(saved):
            os.dup2(old, fd)
            os.close(old)
        reader.join(1)


def run_code(code: str, ns: dict[str, object], term: object) -> None:
    class Debugger(pdb.Pdb):  # each stop borrows the terminal
        def interaction(self, *args: object, **kwargs: object) -> None:
            with term.released():
                super().interaction(*args, **kwargs)

    def debug() -> None:
        Debugger(nosigint=True, stdin=open("/dev/tty"), stdout=open("/dev/tty", "w")).set_trace(sys._getframe(1))

    old = builtins.input, getpass.getpass, sys.breakpointhook
    builtins.input, sys.breakpointhook = term.ask, debug
    getpass.getpass = functools.partial(term.ask, secret=True)
    try:
        with captured(term):
            exec(compile(code, "<peter>", "exec"), ns)
    finally:
        builtins.input, getpass.getpass, sys.breakpointhook = old


def agent(prompt: str, ns: dict[str, object], term: object) -> None:
    """Runs one prompt: a stand-in for the event loop and its renderer."""
    steps = list(SCENES.get(prompt.split()[0], [("text", f"You said: **{prompt.splitlines()[0]}**\n")]))
    for kind, body in steps:
        if kind == "text":
            term.state = "responding"
            stream = markdown.MarkdownStream(term.width)
            try:
                for word in body.replace(" ", " \0").split("\0"):
                    term.write(stream.feed(word), stream.live)
                    time.sleep(0.03)
            finally:  # a stopped answer keeps the line it was in
                term.write(stream.finish())
        elif kind == "request":
            term.state = "thinking"
            term.write()
            a, _b = socket.socketpair()
            a.recv(1)
        elif kind == "ask":
            term.state = "python"
            term.write(row(term, ("▎ ", RED), "python  " + body, ("\n  flagged: [3 delete] rmtree `out`", DIM)))
            while (answer := term.ask("  ? Allow python?\n    y yes · n no").lower()) not in ("y", "yes", "n", "no"):
                term.write(row(term, ("  not an answer · y or n", DIM)))
            term.write(row(term, ("  done" if answer[0] == "y" else "  not run · you denied it", DIM)))
        else:
            term.state = "python"
            first, *more = body.split("\n")
            folded = f"  (+{len(more)} more lines)" if more else ""
            term.write(row(term, ("▎ ", RED), "python  " + first, (folded, DIM)))
            run_code(body, ns, term)
        if term.interrupted:  # the code caught the KeyboardInterrupt
            raise KeyboardInterrupt
        steps.extend(("text", f"You told me: *{text}*\n") for text in term.steers())  # the step boundary


def row(term: object, *parts: str | tuple[str, str]) -> str:
    return markdown.render(Text.assemble(*parts), term.width(), 2)


def terminal(ns: dict[str, object]) -> object:
    if not (sys.stdin.isatty() and sys.stdout.isatty()) or os.environ.get("TERM", "dumb") == "dumb":
        return Plain()
    from complete import TriggerCompleter
    from composer import Composer
    return Composer(TriggerCompleter(ns, lambda: ["exit", "help", "mode", "model"], lambda: ["plots", "stats"]))


def peter(ns: dict[str, object] | None = None, agent: Callable[..., None] = agent) -> None:
    ns = inspect.currentframe().f_back.f_globals if ns is None else ns
    with terminal(ns) as term, captured(term):  # a thread that prints between prompts does not break the input line
        term.write(row(term, ("pyptr prototype · scripted agent\n/exit leaves · tab completes after / @ $ !\n", DIM)))
        while (text := term.read()) not in (None, "/exit"):
            try:
                with term.working():
                    if text.startswith("!"):
                        term.state = "python"
                        run_code(text[1:], ns, term)
                    elif text:
                        agent(text, ns, term)
                term.write(row(term, ("\ndone · fake/model\n", DIM)))
            except KeyboardInterrupt:
                term.write(row(term, ("\nstopped · the session is kept\n", DIM)))
            except Exception as error:
                term.write(row(term, (f"error: {error!r}\n", RED)))


if __name__ == "__main__":
    peter({"df": [1, 2], "fit": object(), "__name__": "__main__"})
