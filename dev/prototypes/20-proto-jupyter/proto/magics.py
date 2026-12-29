"""`%%peter`, `%peter` and the notebook renderer. `%load_ext pyptr` calls `load_ipython_extension`."""

import time

from IPython import get_ipython
from IPython.core.magic import no_var_expand

from . import fake
from .cell import Cell, ask, fence, fold, stop_button
from .notebook import Notebook


class Session:
    def __init__(self, path=None):
        self.answer, self.turns, self.inbox, self.cell = "", 0, [], None
        self.record = Notebook(path or f"{time.strftime('%Y%m%d-%H%M%S')}.ipynb", {"session": "fake", "format": 1})
        self.record.code("import pyptr", kind="setup")

    def run(self, prompt, **options):
        self.turns += 1
        self.cell = get_ipython().execution_count
        self.record.markdown(f"## {self.turns}\n\n> {prompt}", kind="prompt", prompt=prompt)
        with stop_button(self.inbox.append):
            render(fake.agent(get_ipython().user_ns, ask, self.inbox, **options), self)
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


def render(events, session):
    cell, note, answer = Cell(), session.record, ""
    try:
        for event in events:
            match event:
                case fake.Text(delta):
                    cell.write(delta)
                    answer += delta
                case fake.Call(code):
                    if answer.strip():
                        note.markdown(answer, kind="text")
                    answer = ""
                    cell.close()
                    cell.show(fold("python · running", fence(code, "python")))
                case fake.Result(code, seconds, outputs, failed, refused):
                    state = "refused" if refused else "failed" if failed else "done"
                    text = plain(outputs)
                    cell.show(fold(f"python · {state} · {seconds:.1f}s", fence(code, "python"), *([fence(text)] if text else [])))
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
        cell.show("<small>stopped</small>")
    if answer.strip():
        note.markdown(answer, kind="answer")
    session.answer = answer


current = None


@no_var_expand
def peter_magic(line, cell=None):
    """`%peter question` or `%%peter [options]` with the question below, in the notebook's session.

    Options are Python: `%%peter tokens_per_second=200`.
    """
    global current
    current = current or Session()
    options = eval(f"dict({line})", get_ipython().user_ns) if cell is not None else {}
    current.run(line if cell is None else cell.strip(), **options)


def load_ipython_extension(shell):
    shell.register_magic_function(peter_magic, "line_cell", "peter")
