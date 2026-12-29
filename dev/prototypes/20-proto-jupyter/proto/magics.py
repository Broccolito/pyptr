"""`%%peter`, `%peter` and the notebook renderer. `%load_ext pyptr` calls `load_ipython_extension`."""

import time

from IPython import get_ipython
from IPython.core.magic import no_var_expand

from . import fake
from .cell import Cell, Stopped, ask, fence, fold, stop_button
from .notebook import Notebook


class Session:
    def __init__(self, path=None):
        self.answer, self.turns, self.inbox, self.cell, self.running = "", 0, [], None, False
        self.record = Notebook(path or f"{time.strftime('%Y%m%d-%H%M%S')}.ipynb", {"session": "fake", "format": 1})
        self.record.code("import proto", kind="setup")

    def run(self, prompt, owns_cell=False, **options):
        self.turns += 1
        self.cell = get_ipython().execution_count
        self.record.markdown(f"## {self.turns}\n\n> " + prompt.replace("\n", "\n> "), kind="prompt", prompt=prompt)
        cell = Cell()

        def approve(code, question):  # the gate calls this from inside the audit hook
            cell.show(fold(f"{title(code)} · waiting for you", code, open=True))
            return ask(f"{question} y/n, or say what to do instead:")

        self.running = True
        try:
            with stop_button(self.inbox.append):
                render(fake.agent(get_ipython().user_ns, approve, self.inbox, **options), self, cell, owns_cell)
        finally:
            self.running = False
        return self

    def _ipython_display_(self):
        """As the last line of the cell that streamed it a session shows nothing more."""
        if self.cell != get_ipython().execution_count:
            get_ipython().display_pub.publish({"text/markdown": self.answer, "text/plain": self.answer})


def plain(outputs):
    """What the person sees inside a fold: text only, long output cut."""
    parts = []
    for o in outputs:
        text = o.get("text") or o.get("traceback") or o["data"].get("text/plain", "")
        parts.append(text if isinstance(text, str) else "".join(text))
    return "\n".join(parts)[:4000]


def title(code):
    first = code.strip().splitlines()[0]
    return "python · " + (first if len(first) <= 60 else first[:59] + "…")


def render(events, session, cell, owns_cell):
    note, answer = session.record, ""
    try:
        for event in events:
            match event:
                case fake.Text(delta):
                    answer += delta
                    cell.write(delta)
                case fake.Call(code):
                    if answer.strip():
                        note.markdown(answer, kind="text")
                    answer = ""
                    cell.close()
                    cell.show(fold(f"{title(code)} · running", code))
                case fake.Result(code, seconds, outputs, failed, refused):
                    state = "refused" if refused else f"failed · {seconds:.1f}s" if failed else f"{seconds:.1f}s"
                    cell.show(fold(f"{title(code)} · {state}", code, plain(outputs)))
                    cell.close()
                    for o in outputs:
                        if "image/png" in o.get("data", {}):
                            cell.output(o["data"])
                    if refused:
                        note.markdown(f"Not run:\n\n{fence(code, 'python')}", kind="not_run")
                    else:
                        note.code(code, outputs, failed, kind="code")
        cell.close()
        cell.show("<small>done · fake-1 · 3 requests · 1.2k tokens</small>")
    except KeyboardInterrupt:
        cell.close()
        if owns_cell:
            cell.redraw()
        raise Stopped from None
    finally:
        if answer.strip():
            note.markdown(answer, kind="answer")
        session.answer = answer


current = None


@no_var_expand
def peter_magic(line, cell=None):
    """`%peter question` or `%%peter [options]` with the question below, in the notebook's session.

    Options are Python: `%%peter tokens_per_second=200`. While a run goes on, which only a second
    channel such as JupyterLab's subshell console can see, the text steers it.
    """
    global current
    current = current or Session()
    text, options = (line, {}) if cell is None else (cell.strip(), eval(f"dict({line})", get_ipython().user_ns))
    if current.running:
        current.inbox.append(text)
        print("steer>", text)
    else:
        current.run(text, owns_cell=True, **options)


def chat(**options):
    """`peter()` in a cell: one input box per turn, until an empty one."""
    global current
    current = current or Session()
    while text := ask("you>"):
        current.run(text, **options)


def load_ipython_extension(shell):
    shell.register_magic_function(peter_magic, "line_cell", "peter")
