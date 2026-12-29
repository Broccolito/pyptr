"""Show one run in a notebook cell: streamed Markdown, folded tool calls, figures, questions."""

import html
import re
import signal
import threading
import time
from contextlib import contextmanager

from IPython import get_ipython
from IPython.display import display


def fence(text, lang=""):
    """A code block that stays closed whatever `text` contains."""
    ticks = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
    return f"{ticks}{lang}\n{text.rstrip()}\n{ticks}"


def fold(title, *blocks):
    """A closed fold. The blank lines make the body Markdown in every renderer."""
    return "\n\n".join([f"<details><summary>{html.escape(title)}</summary>", *blocks, "</details>"])


class Cell:
    """One live block at a time. A finished block is never touched again, so its fold stays open."""

    def __init__(self, every=0.1, most=40):
        self.every, self.most = every, most  # seconds between draws; JupyterLab hides outputs after 50
        self.blocks, self.text, self.drawn, self.handle = 0, "", 0.0, None

    def write(self, delta):
        """Add streamed text to the live block."""
        self.text += delta
        if time.monotonic() - self.drawn >= self.every:
            self.draw()

    def show(self, text):
        """Replace the live block."""
        self.text = text
        self.draw()

    def draw(self):
        data = {"text/markdown": self.text, "text/plain": self.text}
        if self.handle is None:
            self.handle = display(data, raw=True, display_id=True)
        else:
            self.handle.update(data, raw=True)
        self.drawn = time.monotonic()

    def close(self):
        """Finish the live block; the next write starts a new one."""
        if self.text.strip():
            self.draw()
        self.blocks += 1
        if self.blocks < self.most:
            self.text, self.handle = "", None
        else:
            self.text = self.text.rstrip() + "\n\n"

    def output(self, data):
        """Show a figure or another rich result once, in its place."""
        self.close()
        display(data, raw=True)


def can_ask():
    """False in nbconvert, papermill, nbclient and other clients without an input box."""
    kernel = getattr(get_ipython(), "kernel", None)
    return bool(getattr(kernel, "_allow_stdin", False))


def ask(prompt):
    """The answer typed in the kernel's input box, or None when nobody can answer. Main thread only.

    An empty answer is a refusal: VS Code sends "" when the person presses Escape.
    The stop button during a question ends the run, never opens a second question.
    """
    if not can_ask():
        return None
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        return get_ipython().kernel.raw_input(prompt + " ").strip()
    finally:
        signal.signal(signal.SIGINT, before)


@contextmanager
def stop_button(on_steer):
    """The stop button pauses the run and asks; a second press ends it.

    The handler runs between two bytecodes of whatever was interrupted, which goes on when it returns.
    VS Code offers a kernel restart when a cell outlives the stop button by 10 s, so there it just ends.
    """
    shell = get_ipython()
    pausable = can_ask() and "__vsc_ipynb_file__" not in shell.user_ns
    if threading.current_thread() is not threading.main_thread():
        yield  # a subshell cell: signals never arrive here
        return

    def pause(signum, frame):
        if text := ask("Paused. Enter continues, text steers, stop ends the run:"):
            on_steer(text)

    before = signal.signal(signal.SIGINT, pause if pausable else signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)
