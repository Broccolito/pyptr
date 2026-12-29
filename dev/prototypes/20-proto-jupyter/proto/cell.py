"""Show one run in a notebook cell: streamed Markdown, folded tool calls, figures, questions."""

import html
import re
import signal
import sys
import threading
import time
from contextlib import contextmanager

from IPython import get_ipython
from IPython.display import clear_output, display


def defang(text):
    """Model text with its HTML shown, not run. JupyterLab, VS Code and nbconvert run scripts in Markdown,
    and a script in JupyterLab can use the server to execute code, past every permission check."""
    tag = "<(?=[a-zA-Z/!?])"
    if not re.search(tag, text):
        return text
    from markdown_it import MarkdownIt  # comes with rich; the grammar VS Code uses

    tokens = MarkdownIt().enable("table").parse(text)
    live = any(t.type == "html_block" or any(c.type == "html_inline" for c in t.children or ()) for t in tokens)
    return re.sub(tag, "&lt;", text) if live else text


def fence(text, lang=""):
    """A code block that stays closed whatever `text` contains."""
    ticks = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
    return f"{ticks}{lang}\n{text.rstrip()}\n{ticks}"


def fold(title, code, output="", open=False):
    """A tool call as a closed fold. The blank lines make its body Markdown in every renderer."""
    body = [fence(code, "python"), *(["---", fence(output)] if output else [])]
    return "\n\n".join([f"<details{' open' * open}><summary>{html.escape(title)}</summary>", *body, "</details>"])


class Cell:
    """One live block at a time. A finished block is never drawn again, so a fold the person opened stays open."""

    def __init__(self, every=0.1, most=40):
        self.every, self.most = every, most  # seconds between draws; JupyterLab hides outputs after 50
        self.blocks, self.handle, self.drawn = [], None, 0.0
        self.past = ""  # finished blocks that share the live display, once there are `most`
        self.text = ""  # model text of the live block

    def write(self, delta):
        """Add streamed model text to the live block."""
        self.text += delta
        if time.monotonic() - self.drawn >= self.every:
            self.show(defang(self.text))

    def show(self, markdown):
        """Draw the live block."""
        markdown = self.past + markdown
        data = {"text/markdown": markdown, "text/plain": markdown}
        if self.handle:
            self.blocks[-1] = data
            self.handle.update(data, raw=True)
        else:
            self.blocks.append(data)
            self.handle = display(data, raw=True, display_id=True)
        self.drawn = time.monotonic()

    def close(self):
        """Finish the live block. What follows gets its own display."""
        if self.text.strip():
            self.show(defang(self.text))
        self.text = ""
        if len(self.blocks) < self.most:
            self.handle = None
        elif self.handle:
            self.past = self.blocks[-1]["text/markdown"] + "\n\n"

    def output(self, data):
        """Show a figure or another rich result once, in its place."""
        self.close()
        self.past, self.handle = "", None
        self.blocks.append(data)
        display(data, raw=True)

    def redraw(self):
        """Show everything again, which removes the dead input box that JupyterLab keeps after a stop.

        Only for `%%peter`, which owns its cell: this also clears what other code printed there.
        """
        clear_output()
        for data in self.blocks:
            display(data, raw=True)


def can_ask():
    """False in nbconvert, papermill, nbclient and other clients without an input box."""
    return get_ipython().kernel.get_parent()["content"].get("allow_stdin", False)


def ask(prompt):
    """The answer typed in the kernel's input box, or None when nobody can answer. Main thread only.

    Not `input()`: a box left over from an interrupted cell still sends what is typed in it, and `input()`
    would take that as the answer to this question. Here a reply must name this request.
    An empty answer is a refusal: VS Code sends "" when the person presses Escape.
    The stop button during a question ends the run, never opens a second question.
    """
    if not can_ask():
        return None
    kernel = get_ipython().kernel
    socket, session = kernel.stdin_socket, kernel.session
    sys.stdout.flush()
    while session.recv(socket)[1]:
        pass  # old replies
    content = {"prompt": prompt + " ", "password": False}
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        request = session.send(socket, "input_request", content, kernel.get_parent(), ident=kernel._parent_ident["shell"])
        while True:
            socket.poll(100)
            reply = session.recv(socket)[1]
            if reply and reply["parent_header"].get("msg_id") in (None, request["header"]["msg_id"]):
                return reply["content"]["value"].strip("\x04\n ")
    finally:
        signal.signal(signal.SIGINT, before)


class Stopped(KeyboardInterrupt):
    """Ends the cell as an error, so that Run All stops too, but shows no traceback."""

    def _render_traceback_(self):
        return ["stopped"]


@contextmanager
def stop_button(on_steer):
    """The stop button pauses the run and asks; a second press ends it.

    The handler runs between two bytecodes of whatever was interrupted, which goes on when it returns.
    VS Code offers a kernel restart when a cell outlives the stop button by 10 s, so there it just ends.
    """
    if threading.current_thread() is not threading.main_thread():
        yield  # a subshell cell: signals never arrive here
        return

    def pause(signum, frame):
        text = None if in_vscode() else ask("Paused. Enter continues, text steers, stop ends the run:")
        if text is None:
            raise KeyboardInterrupt
        if text:
            on_steer(text)

    before = signal.signal(signal.SIGINT, pause)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


def in_vscode():
    return str(get_ipython().kernel.get_parent()["metadata"].get("cellId")).startswith("vscode-notebook-cell:")
