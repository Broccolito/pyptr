"""The chat loop with a scripted agent in place of a model. `python chat.py`, or `from chat import peter`."""

from __future__ import annotations

import builtins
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
from plain import Plain

DIM, RED, OFF = "\x1b[2m", "\x1b[31m", "\x1b[0m"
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
    "bar": [("python", "import time\nfor i in range(20):\n    print(f'\\r{i * 5}%', end='', flush=True)\n"
             "    time.sleep(0.05)\nprint('\\rdone')")],
    "swallow": [("python", "import time\ntry: time.sleep(60)\nexcept BaseException: print('swallowed')"),
                ("text", "Never shown.\n")],
    "debug": [("python", "y = 41\nbreakpoint()\nprint('y is', y)")],
}


@contextmanager
def captured(term: object) -> Iterator[None]:
    """Lines written to stdout and stderr, by Python, C code or a child, go to the transcript."""
    saved = [os.dup(fd) for fd in (0, 1, 2)]
    out, into = os.pipe()
    null = os.open(os.devnull, os.O_RDONLY)

    def pump() -> None:
        tail = ""
        while data := os.read(out, 65536).decode(errors="replace"):
            *rows, tail = (tail + data).split("\n")
            shown = "".join(f"    {markdown.clean(row.rstrip(chr(13)).rpartition(chr(13))[2])}\n" for row in rows)
            term.write(shown, "    " + markdown.clean(tail.rpartition("\r")[2]) if tail else "")
        term.write(f"    {tail}\n" if tail else "")

    sys.stdout.flush()
    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    for new, fd in zip((null, into, into), (0, 1, 2)):
        os.dup2(new, fd)
    os.close(null), os.close(into)
    try:
        yield
    finally:
        sys.stdout.flush()
        for old, fd in zip(saved, (0, 1, 2)):
            os.dup2(old, fd)
            os.close(old)
        reader.join(1)


def run_code(code: str, ns: dict[str, object], term: object) -> None:
    class Debugger(pdb.Pdb):  # each stop borrows the terminal
        def interaction(self, *args: object, **kwargs: object) -> None:
            with term.released():
                super().interaction(*args, **kwargs)

    def debug() -> None:
        Debugger(stdin=open("/dev/tty"), stdout=open("/dev/tty", "w")).set_trace(sys._getframe(1))

    old = builtins.input, sys.breakpointhook
    builtins.input, sys.breakpointhook = term.ask, debug
    try:
        with captured(term):
            exec(compile(code, "<peter>", "exec"), ns)
    finally:
        builtins.input, sys.breakpointhook = old


def agent(prompt: str, ns: dict[str, object], term: object) -> None:
    """Runs one prompt: a stand-in for the event loop and its renderer."""
    steps = list(SCENES.get(prompt.split()[0], [("text", f"You said: **{prompt}**\n")]))
    for kind, body in steps:
        if kind == "text":
            term.state = "responding"
            stream = markdown.MarkdownStream(term_width())
            for word in body.replace(" ", " \0").split("\0"):
                term.write(stream.feed(word), stream.live)
                time.sleep(0.03)
            term.write(stream.finish())
        elif kind == "request":
            term.state = "thinking"
            term.write()
            a, _b = socket.socketpair()
            a.recv(1)
        elif kind == "ask":
            term.state = "python"
            term.write(f"  {RED}▎{OFF} python  {body}\n    flagged: [3 delete] rmtree `out`")
            while (answer := term.ask("  ? Allow python?\n    y yes · n no").lower()) not in ("y", "yes", "n", "no"):
                term.write(f"    {DIM}not an answer · y or n{OFF}")
            term.write(f"    {DIM}{'done' if answer[0] == 'y' else 'not run · you denied it'}{OFF}")
        else:
            term.state = "python"
            first, *more = body.split("\n")
            term.write(f"  {RED}▎{OFF} python  {first}" + (f"  (+{len(more)} more lines)" if more else ""))
            run_code(body, ns, term)
        if term.interrupted:  # the code caught the KeyboardInterrupt
            raise KeyboardInterrupt
        steps.extend(("text", f"You told me: *{text}*\n") for text in term.steers())  # the step boundary


def term_width() -> int:
    try:
        return os.get_terminal_size(sys.__stdout__.fileno()).columns
    except (OSError, ValueError, AttributeError):
        return 80


def terminal(ns: dict[str, object]) -> object:
    if not (sys.stdin.isatty() and sys.stdout.isatty()) or os.environ.get("TERM", "dumb") == "dumb":
        return Plain()
    from complete import TriggerCompleter
    from composer import Composer
    return Composer(TriggerCompleter(ns, lambda: ["exit", "help", "mode", "model"], lambda: ["plots", "stats"]))


def peter(ns: dict[str, object] | None = None, agent: Callable[..., None] = agent) -> None:
    ns = inspect.currentframe().f_back.f_globals if ns is None else ns
    with terminal(ns) as term:
        term.write(f"  {DIM}pyptr prototype · scripted agent\n  /exit leaves · tab completes after / @ $ !{OFF}\n")
        while (text := term.read()) not in (None, "/exit"):
            try:
                with term.working():
                    if text.startswith("!"):
                        term.state = "python"
                        run_code(text[1:], ns, term)
                    elif text:
                        agent(text, ns, term)
                term.write(f"\n  {DIM}done · fake/model{OFF}\n")
            except KeyboardInterrupt:
                kept = term.drop_queue()
                term.write(f"\n  {DIM}stopped · the session is kept{OFF}")
                if kept:
                    term.write(f"{DIM}↳ kept in history ↑ · {' · '.join(kept)}{OFF}")
                term.write("\n")
            except Exception as error:
                term.write(f"  {RED}error: {error!r}{OFF}\n")


if __name__ == "__main__":
    peter({"df": [1, 2], "fit": object(), "__name__": "__main__"})
