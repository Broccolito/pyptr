"""Speed of the terminal chat and the Jupyter front end (paced: 2,000 characters a second): O9.py [repeats]"""

import os
import pty
import sys
import tempfile
import termios
import threading
import time
from types import SimpleNamespace as Space

from prompt_toolkit.completion import DummyCompleter
from prompt_toolkit.data_structures import Size
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input

from pyptr._console.composer import Composer, FrameOutput
from pyptr._console.render import Renderer
from pyptr._jupyter import NotebookUI
from pyptr._types import Event

SECTION = """## Fit\n\nThe **slope** is `0.42` per year; see [the notes](https://example.org), *also* on the residuals.\n
- drop the rows without a date\n- fit `y ~ x` again\n\n```python\nmodel = fit(table[table.age > 40], "y ~ x")\n```\n
| site | n | slope |\n|---|---|---|\n| A | 120 | 0.41 |\n| B | 98 | 0.44 |\n\n"""
START = "from pyptr import _console, _session, fake; _console.run(_session.new_session(ns={}, model=fake('ok')))"


def stream(emit, size, pause):
    """Send an answer in pieces of twenty characters, and give the wall and the CPU time."""
    text, wall, cpu = (SECTION * (size // len(SECTION) + 1))[:size], time.perf_counter(), time.process_time()
    for at in range(0, size, 20):
        time.sleep(max(0, wall + at / 20 * pause - time.perf_counter()))
        emit(Event("text", data={"delta": text[at : at + 20]}))
    return time.perf_counter() - wall, time.process_time() - cpu


def chat(size, pause):
    """Also gives the frames that were drawn, and the median and longest time from a key press to its frame."""
    frames, sent, delays, done = [], [], [], threading.Event()

    def write(data):  # on the thread that reads the keys
        frames.append(data)
        delays.extend(time.perf_counter() - at for at in sent[len(delays) : len(line.draft.text) if sent else 0])

    def person():
        while not done.wait(0.05):
            sent.append(time.perf_counter())
            keys.send_text("k")

    with create_pipe_input() as keys:
        screen = Space(encoding="utf-8", write=write, flush=lambda: None, fileno=lambda: 1)
        output = FrameOutput(screen, lambda: Size(40, 100), term="xterm-256color", enable_cpr=False)
        Composer._keyboard, Composer._screen = lambda self: keys, lambda self: output
        with Composer(DummyCompleter(), InMemoryHistory()) as line, line.working():
            (typist := threading.Thread(target=person)).start()
            times = stream(Renderer(line).emit, size, pause)
            done.set()
            typist.join()
    return *times, len(frames), 1000 * sorted(delays)[len(delays) // 2], 1000 * max(delays)


def notebook(size, pause):
    """Also gives the number of display updates."""
    sent = []
    pub = Space(publish=lambda *args, **kwargs: sent.append(args))
    shell = Space(display_pub=pub, kernel=Space(_parent_ident={"shell": b""}))
    front = NotebookUI(Space(), shell, {"header": {"msg_id": "1"}, "content": {}})
    return *stream(front.emit, size, pause), len(sent)


def start():
    """CPU seconds of a process that opens the chat, until it shows its first prompt."""
    pid, terminal = pty.fork()
    if pid == 0:
        termios.tcsetwinsize(0, (24, 80))
        os.chdir(tempfile.mkdtemp())
        os.environ |= {"TERM": "xterm-256color", "PYPTR_HOME": os.getcwd()}
        os.execv(sys.executable, [sys.executable, "-c", START])
    while b"/help lists" not in os.read(terminal, 65536):
        pass
    os.kill(pid, 9)
    os.close(terminal)
    return sum(os.wait4(pid, 0)[2][:2])  # user and system


repeats = int(sys.argv[1]) if len(sys.argv) > 1 else 3
for name, size, pause in (("fast", 100_000, 0), ("paced", 10_000, 0.01)):
    for run, more in ((chat, ("frames", "ms, key to frame, median", "ms, longest")), (notebook, ("display updates",))):
        best = [min(numbers) for numbers in zip(*(run(size, pause) for _ in range(repeats)), strict=True)]
        units = ("s wall", "s CPU", *more, "characters per CPU second")
        for number, unit in zip([*best, size / best[1]], units, strict=True):
            print(f"{run.__name__}, {name}, {size:,} characters".ljust(42), f"{number:>12,.4g} {unit}")
print("start of the chat to its prompt".ljust(42), f"{min(start() for _ in range(3 * repeats)):>12,.4g} s CPU")
