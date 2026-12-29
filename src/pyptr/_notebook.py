"""Recordings: every session as a notebook that runs again, and the file a person chose (.ipynb, .py or .qmd).

Each cell says in `metadata["pyptr"]` what it is. Readers go by that and never by the text, which a model wrote.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import signal
import sys
import textwrap
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from . import _config, _lane, _text
from ._errors import ConfigError, PermissionDenied
from ._redact import redact
from ._types import message_from_json

if TYPE_CHECKING:
    from ._session import Session

Cell = dict[str, Any]  # as nbformat has it, but with its source in one piece

OUTPUT_LINES = 200  # kept of one output, unless the setting `record_outputs` says otherwise
_LINE_TOKENS = 40  # of an output line, on average
_LANGUAGE = {
    "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
    "language_info": {"name": "python"},
}
_IMPORT = "from pyptr import peter"
_WHY = {
    "blocked": "Refused",
    "syntax": "Not valid Python",
    "timeout": "Stopped, because it ran out of time",
    "interrupt": "Stopped",
}
_CHANGED = {True: "The code above changed", False: "A file tool changed"}


# ---------------------------------------------------------------- text


def defang(text: str) -> str:
    """Model text that is safe in a notebook: its HTML is shown, not run.

    JupyterLab, VS Code and nbconvert run the scripts they find in Markdown, and a script in JupyterLab can execute
    code through the server, past every permission check.
    """
    tag = "<(?=[a-zA-Z/!?])"
    if not re.search(tag, text):
        return text
    # A front end takes math out first, and with it the end of what is code here: then HTML in code runs too.
    if not re.search(r"\$|\\\\[(\[]|\\begin", text):
        from markdown_it import MarkdownIt

        tokens = MarkdownIt().enable("table").parse(text)
        if not any(t.type == "html_block" or any(c.type == "html_inline" for c in t.children or ()) for t in tokens):
            return text
    return re.sub(tag, "&lt;", text)


def fence(text: str, language: str = "") -> str:
    """A code block that stays closed whatever the text holds."""
    ticks = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
    return f"{ticks}{language}\n{text.rstrip()}\n{ticks}"


def prompt_hash(text: str) -> str:
    """What a prompt is found by. Spaces at the ends of lines do not count: editors change them."""
    text = "\n".join(line.strip(" \t\r") for line in redact(text).strip().split("\n"))
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


def _short(text: str, lines: int) -> str:
    """The start and the end of a long output."""
    rows = text.splitlines(keepends=True)
    if len(rows) > lines:
        head = lines * 2 // 5
        gap = f"[... {len(rows) - lines:,} lines omitted ...]\n"
        text = "".join([*rows[:head], gap, *rows[len(rows) - lines + head :]])
    return _text.middle(text, lines * _LINE_TOKENS)[0]


def _outputs(outputs: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The outputs of a call as they are recorded: long texts are cut."""
    # The setting is missing from _config.DEFAULTS as long as A1 has not added it.
    lines = _config.get("record_outputs") if "record_outputs" in _config.DEFAULTS else OUTPUT_LINES
    kept: list[dict[str, Any]] = []
    for output in outputs if lines else ():
        output = dict(output)
        if "text" in output:  # a secret may have been printed in pieces
            output["text"] = _short(redact(output["text"]), lines)
        elif plain := output.get("data", {}).get("text/plain"):
            output["data"] = output["data"] | {"text/plain": _short(plain, lines)}
        kept.append(output)
    return kept


# ---------------------------------------------------------------- cells


def _markdown(kind: str, source: str, **about: Any) -> Cell:
    return {"cell_type": "markdown", "id": _id(), "metadata": {"pyptr": {"kind": kind, **about}}, "source": source}


def _code(kind: str, source: str, outputs: Sequence[Any] = (), *, failed: bool = False, **about: Any) -> Cell:
    metadata = {"pyptr": {"kind": kind, **about}} | ({"tags": ["raises-exception"]} if failed else {})
    code = {"cell_type": "code", "id": _id(), "metadata": metadata, "source": source}
    return code | {"outputs": list(outputs), "execution_count": None}


def _id() -> str:
    return uuid.uuid4().hex[:8]


def about(cell: Cell) -> dict[str, Any]:
    """What pyptr noted about a cell; empty for a cell that a person added."""
    found = cell.get("metadata", {}).get("pyptr")
    return found if isinstance(found, dict) else {}


def failed(cell: Cell) -> bool:
    return "raises-exception" in cell.get("metadata", {}).get("tags", ())


def _uses_peter(code: str) -> bool:
    if "peter" not in code:
        return False
    try:
        return any(isinstance(node, ast.Name) and node.id == "peter" for node in ast.walk(ast.parse(code)))
    except (SyntaxError, ValueError, RecursionError):  # IPython's own syntax
        return True


def _undone(cell: Cell) -> Cell:
    """A cell of a call that was taken back: it is shown and does not run."""
    source = cell["source"]
    text = f"Undone:\n\n{fence(source, 'python')}" if cell["cell_type"] == "code" else f"{source}\n\n*Undone.*"
    metadata = {"pyptr": about(cell) | {"undone": True}}
    return {"cell_type": "markdown", "id": cell["id"], "metadata": metadata, "source": text}


# ---------------------------------------------------------------- the notebook file


def _json(value: Any, depth: int = 0) -> str:
    """JSON as nbformat writes it, `depth` levels deep."""
    text = json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False)
    return _encodable(text.replace("\n", "\n" + " " * depth))


def _encodable(text: str) -> str:
    return text if text.isascii() else text.encode("utf-8", "backslashreplace").decode()


def _wire(cell: Cell) -> Cell:
    """The cell with its texts as lists of lines, as nbformat stores them."""

    def split(mime: str, x: Any) -> Any:
        lines = mime.startswith("text/") or mime in ("image/svg+xml", "application/javascript")
        return x.splitlines(keepends=True) if lines and isinstance(x, str) else x

    wire = cell | {"source": cell["source"].splitlines(keepends=True)}
    if "outputs" in cell:
        wire["outputs"] = []
        for output in cell["outputs"]:
            output = {key: split("text/" if key == "text" else "", x) for key, x in output.items()}
            if "data" in output:
                output["data"] = {mime: split(mime, x) for mime, x in output["data"].items()}
            if output["output_type"] == "execute_result":
                output["execution_count"] = cell["execution_count"]
            wire["outputs"].append(output)
    return wire


def _joined(cell: Cell) -> Cell:
    source = cell.get("source", "")
    return {"id": _id(), **cell, "source": source if isinstance(source, str) else "".join(source)}


def _load(path: Path) -> dict[str, Any]:
    """The JSON of a notebook.

    Raises:
        ConfigError: It is not a notebook of format 4.
    """
    try:
        book = json.loads(path.read_text(encoding="utf-8-sig"))
        cells = book["cells"]
        whole = isinstance(cells, list) and all(isinstance(x["metadata"], dict) and x["cell_type"] for x in cells)
        if book["nbformat"] == 4 and whole:
            return book
    except (ValueError, LookupError, TypeError, RecursionError):
        pass
    raise ConfigError(f"{path} is not a Jupyter notebook of format 4.")


class _Book:
    """A recording that grows at its end. What a person or an editor changed in it stays."""

    def __init__(self, path: Path, info: Mapping[str, Any]) -> None:
        self.path, self.info = path, info
        code = [cell["source"] for cell in read(path) if cell["cell_type"] == "code"] if path.exists() else []
        self.imported = any(_IMPORT in source for source in code)

    def add(self, cells: Iterable[Cell]) -> None:
        """Append cells, and before the first one that uses `peter` its import."""
        new: list[Cell] = []
        for cell in cells:
            if not self.imported and cell["cell_type"] == "code" and _uses_peter(cell["source"]):
                new.append(_code("import", _IMPORT))
                self.imported = True
            new.append(cell)
        if new:
            self.append(new)

    def append(self, cells: list[Cell]) -> None:
        raise NotImplementedError

    def undo(self, ids: set[str]) -> None:
        """Make these cells ones that do not run."""
        raise NotImplementedError


class _Notebook(_Book):
    """An .ipynb. A cell is one small write over the constant end of the file, so its cost does not grow."""

    def __init__(self, path: Path, info: Mapping[str, Any], *, private: bool = False) -> None:
        super().__init__(path, info)
        self.private = private
        self.tail = b""  # what the file ends with when only this object wrote it
        self.count = 0  # code cells

    def append(self, cells: list[Cell]) -> None:
        if self.tail:
            self._number(cells)
            new = "".join(f",\n  {_json(_wire(cell), 2)}" for cell in cells).encode()
            with suppress(OSError), open(self.path, "r+b") as file:
                file.seek(-len(self.tail), os.SEEK_END)
                if file.read() == self.tail:
                    file.seek(-len(self.tail), os.SEEK_END)
                    file.write(new + self.tail)
                    return
        book = self._book()  # it is new, or an editor saved it meanwhile: take what is there
        self._number(cells)
        book["cells"] += map(_wire, cells)
        self._save(book)

    def undo(self, ids: set[str]) -> None:
        book = self._book()
        book["cells"] = [_wire(_undone(_joined(cell))) if cell.get("id") in ids else cell for cell in book["cells"]]
        self._save(book)

    def _number(self, cells: list[Cell]) -> None:
        count = self.count
        for cell in cells:
            if cell["cell_type"] == "code":
                count += 1
                cell["execution_count"] = count
        self.count = count

    def _book(self) -> dict[str, Any]:
        if not self.path.exists():
            self.count = 0
            return {"cells": [], "metadata": _LANGUAGE | {"pyptr": self.info}, "nbformat": 4, "nbformat_minor": 5}
        book = _load(self.path)
        self.count = sum(cell.get("cell_type") == "code" for cell in book["cells"])
        if book.get("nbformat_minor", 0) < 5:
            book["nbformat_minor"] = 5
            book["cells"] = [{"id": _id(), **cell} for cell in book["cells"]]
        return book

    def _save(self, book: dict[str, Any]) -> None:
        _config.write_file(self.path, _json(book) + "\n", private=self.private)
        self.tail = b"\n ]" + _json(book | {"cells": []}).partition(' "cells": []')[2].encode() + b"\n"


# ---------------------------------------------------------------- .py and .qmd

_MARKS = {
    ".py": re.compile(r"^(# %%.*)$", re.MULTILINE),
    ".qmd": re.compile(r"^(<!-- pyptr \{.*\} -->)$", re.MULTILINE),
}
_CHUNK = re.compile(r"^(`{3,})\{python[^}\n]*\}[ \t]*\n(.*?)^\1`*[ \t]*$", re.MULTILINE | re.DOTALL)
_HEADS = {".py": "# A pyptr recording\n", ".qmd": "---\ntitle: A pyptr recording\njupyter: python3\n---\n"}


class _Script(_Book):
    """A percent script or a Quarto document."""

    def append(self, cells: list[Cell]) -> None:
        kind = self.path.suffix
        text = "".join(f"\n{_mark(cell, kind)}\n{_body(cell, kind)}\n" for cell in cells)
        old = self.path.read_text(encoding="utf-8")[-1:] if self.path.exists() else None
        head = "" if old == "\n" else "\n" if old else _HEADS[kind]
        with open(self.path, "a", encoding="utf-8", newline="") as file:
            file.write(_encodable(head + text))

    def undo(self, ids: set[str]) -> None:
        kind = self.path.suffix
        first, *rest = _MARKS[kind].split(self.path.read_text(encoding="utf-8"))
        parts = [first]
        for mark, body in zip(rest[::2], rest[1::2], strict=True):
            noted = _noted(mark)
            if noted.get("id") in ids:
                code = noted.get("kind") in ("code", "import")
                about_it = {"metadata": {"pyptr": noted | {"undone": True}}, "id": noted["id"]}
                mark = _mark(about_it | {"cell_type": "code" if code else "markdown"}, kind)
                if code and kind == ".qmd":  # the first chunk: others are the person's
                    body = re.sub(r"^(`{3,})\{python\}", r"\1python", body, count=1, flags=re.MULTILINE)
                elif code:
                    body = re.sub(r"^(?!#[>~])(?=.*\S)", "#~ ", body, flags=re.MULTILINE)
            parts += [mark, body]
        _config.write_file(self.path, "".join(parts))


def _mark(cell: Cell, kind: str) -> str:
    """The line that a cell starts with. It holds what is known about the cell."""
    noted = about(cell) | {"id": cell["id"]} | ({"failed": True} if failed(cell) else {})
    text = json.dumps(noted, ensure_ascii=False, sort_keys=True)
    if kind == ".qmd":  # which must not end the comment, or be a shortcode or inline code
        return f"<!-- pyptr {re.sub('[<>`]', lambda found: f'{chr(92)}u{ord(found[0]):04x}', text)} -->"
    return f"# %%{' [markdown]' if cell['cell_type'] == 'markdown' else ''} pyptr={text}"


def _noted(mark: str) -> dict[str, Any]:
    with suppress(ValueError):
        found = json.loads(mark[mark.index("{") : mark.rindex("}") + 1])
        if "pyptr" in mark.partition("{")[0]:
            return found
    return {}


def _body(cell: Cell, kind: str) -> str:
    source, code = "\n".join(_rows(cell["source"])).strip("\n"), cell["cell_type"] == "code"
    if kind == ".qmd":
        text = fence(f"#| error: true\n{source}" if failed(cell) else source, "{python}") if code else _inert(source)
        return "\n" + re.sub(r"^<!--(?= +pyptr )", "<!-- ", text, flags=re.MULTILINE)  # else it could pass for a mark
    lines = source.split("\n")
    if code:
        text = plain(source, failed(cell)) or "\n".join(f"#~ {line}" for line in lines)
        if text.rpartition("\n")[2].startswith("#>"):  # it is no output
            text += "\n#"
    else:
        text = "\n".join(f"# {line}" if line else "#" for line in lines)
    shown = [line for line in _rows(printed(cell)) if line.strip()]
    more = [f"... ({len(shown) - 12} more lines)"] if len(shown) > 12 else []
    outputs = [f"#> {_cut(line)}" for line in [*shown[:12], *more]]
    return "\n".join([re.sub(r"^(#+ %%)", r"#\1", text, flags=re.MULTILINE), *outputs])


def _rows(text: str) -> list[str]:
    """The lines of a text as Python and Quarto count them, so that none of them leaves its comment or block."""
    return re.sub(r"\r\n?", "\n", text.replace("\0", "")).split("\n")


def _cut(line: str) -> str:
    return line if len(line) <= 76 else line[:73] + "..."


def printed(cell: Cell) -> str:
    """The outputs of a cell as plain text."""
    texts = []
    for output in cell.get("outputs", ()):
        text = output.get("text") or output.get("data", {}).get("text/plain")
        error = f"{output.get('ename')}: {output.get('evalue')}" if output["output_type"] == "error" else ""
        texts.append("".join(text or error))  # a file has lists of lines
    return "\n".join(texts)


def _inert(text: str) -> str:
    """Markdown that Quarto shows and does not run: no chunks or inline code, raw HTML, shortcodes and settings."""
    text = re.sub(r"([`~]+[ \t]*)\{(?=[A-Za-z=])", r"\1{.", text)
    return re.sub(r"^---[ \t]*$", "***", text.replace("{{<", "{{\\<"), flags=re.MULTILINE)


def plain(code: str, fails: bool = False) -> str | None:
    """The code for a script, or None when plain Python cannot run it. Code that fails goes on, as it did."""
    try:
        if fails:
            strings = [node for node in ast.walk(ast.parse(code)) if isinstance(node, ast.Constant | ast.JoinedStr)]
            inside = {n for node in strings for n in range(node.lineno + 1, (node.end_lineno or 0) + 1)}
            lines = enumerate(code.split("\n"), 1)
            block = "\n".join(line if n in inside or not line.strip() else f"    {line}" for n, line in lines)
            code = f"import contextlib\n\nwith contextlib.suppress(Exception, SystemExit):\n{block}"
        compile(code, "<recording>", "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError):
        return None
    return code


def _script_cells(text: str, kind: str) -> list[Cell]:
    first, *rest = _MARKS[kind].split(text)
    cells = [_code("", chunk[2]) for chunk in _CHUNK.finditer(first)] if kind == ".qmd" else []
    if kind == ".py" and any(line.strip() and line[0] != "#" for line in first.split("\n")):
        cells.append(_code("", first.strip("\n")))
    for mark, body in zip(rest[::2], rest[1::2], strict=True):
        noted, body = _noted(mark), body.strip("\n")
        if kind == ".qmd":
            body = re.sub(r"^<!-- (?= +pyptr )", "<!--", body, flags=re.MULTILINE)
            chunks = [chunk[2].removeprefix("#| error: true\n").rstrip("\n") for chunk in _CHUNK.finditer(body)]
            if noted.get("kind") not in ("code", "import") or noted.get("undone"):
                cells.append(_markdown("", _CHUNK.sub("", body).strip("\n")))
                cells[-1]["metadata"]["pyptr"] = noted
                noted = {}
        else:
            rows = body.split("\n")
            while rows and rows[-1].startswith("#>"):
                rows.pop()
            body = re.sub(r"^#(#+ %%)", r"\1", "\n".join(rows), flags=re.MULTILINE)
            if "[markdown]" in mark or noted.get("undone"):
                cells.append(_markdown("", re.sub("^# ?", "", body, flags=re.MULTILINE)))
                cells[-1]["metadata"]["pyptr"] = noted
                continue
            inert = all(row.startswith("#~") for row in rows)
            chunks = [re.sub("^#~ ?", "", body, flags=re.MULTILINE) if inert else body]
        for source in chunks:
            cells.append(_code("", source, failed=kind == ".qmd" and bool(noted.get("failed"))))
            cells[-1]["metadata"]["pyptr"], noted = noted, {}
    return [cell | {"id": about(cell).get("id", cell["id"])} for cell in cells]


def read(path: Path) -> list[Cell]:
    """The cells of a notebook, a percent script or a Quarto document, in order.

    Raises:
        ConfigError: The file is something else, or missing.
    """
    if path.suffix not in (".ipynb", *_MARKS):
        raise ConfigError(f"{path} is not a .ipynb, .py or .qmd file.")
    if not path.is_file():
        raise ConfigError(f"There is no file {path}.")
    if path.suffix == ".ipynb":
        return [_joined(cell) for cell in _load(path)["cells"]]
    return _script_cells(path.read_text(encoding="utf-8-sig"), path.suffix)


def is_recording(cells: Iterable[Cell]) -> bool:
    return any(about(cell).get("kind") for cell in cells)


# ---------------------------------------------------------------- the recorder

_bound: _Book | None = None  # the file of `record()`
_lock = threading.Lock()  # for `_bound`, which all sessions write


@contextmanager
def _whole() -> Iterator[None]:
    """A Ctrl-C waits until the block has ended."""
    before = signal.getsignal(signal.SIGINT)
    if threading.current_thread() is not threading.main_thread() or not callable(before):
        yield
        return
    pressed: list[Any] = []
    signal.signal(signal.SIGINT, lambda *args: pressed.append(args))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)
        if pressed:
            before(*pressed[0])


def recorder(session: Session) -> Callable[[dict[str, Any]], None] | None:
    """What writes the notebook of a session: a function that gets each entry of its file, without secrets."""
    return _Recorder(session) if session.file else None


class _Recorder:
    """Turns the entries of a session into cells."""

    def __init__(self, session: Session) -> None:
        import pyptr

        assert session.file
        info = {"format": 1, "model": session.model, "pyptr": pyptr.__version__, "session": session.id}
        self.id, self.book = session.id, _Notebook(session.file.with_suffix(".ipynb"), info, private=True)
        self.count = len(session.messages)  # of the conversation: a rewind says how many stay
        self.turn = session.turns
        self.places: list[tuple[int, str]] = []  # that count when a cell was written, and the cell
        self.after: list[tuple[dict[str, Any], Cell | None]] = []  # what recorded code did besides, until it is written
        self.agents: dict[str, dict[str, Any]] = {}  # sub-agents at work
        self.value: dict[str, Any] | None = None  # what the code that runs gave to `peter.ret()`
        self.done = ""  # the last entry that was taken: after a Ctrl-C it may come again
        self.lost = ""  # why the file of `record()` is no longer written, until that is told

    def __call__(self, entry: dict[str, Any]) -> None:
        if entry["id"] == self.done:
            return
        with _whole():
            self._take(entry)
            self.done = entry["id"]
        if self.lost:
            from ._store import live

            text, self.lost = redact(self.lost), ""
            if (session := live.get(self.id)) is not None:
                session.emit("notice", text=text, level="warn")

    def _take(self, entry: dict[str, Any]) -> None:
        kind = entry["type"]
        if "session" in entry:
            self._agent(entry)
        elif kind == "file":
            self.after.append((entry, None))
        elif kind == "value":
            self.value = {"name": entry["name"], "class": entry["class"]}
        elif kind == "rewind":
            self._rewind(entry["messages"])
        elif kind == "header":
            self.count = 0
            if above := entry.get("parent_session"):
                self._write([self._cell("note", f"This session goes on from session {above}, which has its own file.")])
        else:
            cells = self._cells(entry)
            after = [cell or self._changed(entry, kind == "code") for entry, cell in self.after]
            self.after = []
            self._write([*cells, *after] if kind == "code" else [*after, *cells])

    def _cell(self, kind: str, source: str, **more: Any) -> Cell:
        return _markdown(kind, source, session=self.id, turn=self.turn, **more)

    def _cells(self, entry: dict[str, Any]) -> list[Cell]:
        match entry["type"]:
            case "message":
                self.count += 1
                self.turn = entry["turn"]
                return [] if entry.get("copied") else self._message(entry)
            case "compact":
                self.count += 1
                return [self._cell("compaction", defang(f"## Compaction · {_time(entry)}\n\n{entry['summary']}"))]
            case "code":
                return self._ran(entry)
            case "verdict":
                more = {"verdict": entry["verdict"], "reason": entry["reason"]}
                return [self._cell("verdict", defang(f"**{entry['text']}**"), **more)]
            case "settle" if entry["status"] not in ("done", "idle"):
                why = f": {entry['reason']}" if entry.get("reason") else "."
                return [self._cell("run", defang(f"**The run ended: {entry['status']}**{why}"), status=entry["status"])]
        return []

    def _message(self, entry: dict[str, Any]) -> list[Cell]:
        from ._session import is_answer

        message = message_from_json(entry["message"])
        if message.role == "assistant":
            text, model = message.text, f"{message.provider}/{message.model}"
            if not is_answer(message):
                return [self._cell("text", defang(text))] if text.strip() else []
            safe = defang(text) if text.strip() else "*No text.*"
            quarto = _bound is not None and _bound.path.suffix == ".qmd"  # which changes more of it
            more = {} if safe == text == text.strip() and "\r" not in text and not quarto else {"text": text}
            return [self._cell("answer", safe, model=model, **more)]
        kind = message.meta.get("kind")
        if message.role != "user" or kind in ("operator", "context", "summary"):
            return []
        from . import _loop, _replaying

        text = _said(message)
        if kind == "prompt":
            quoted = "\n".join(f"> {line}".rstrip() for line in text.split("\n"))
            source = defang(f"## {self.turn} · {_time(entry)}\n\n{quoted}")
            return [self._cell("prompt", source, prompt=text, **_replaying.place(text))]
        if kind in ("steer", "follow_up"):
            text = text.removeprefix(_loop.STEER_TEXT.format(""))
            title = "Steer" if kind == "steer" else "Follow-up"
            return [self._cell(kind, defang(f"**{title}:** {text}"), prompt=text, **_replaying.place(text))]
        return [self._cell("note", defang(text))]

    def _ran(self, entry: dict[str, Any]) -> list[Cell]:
        value, self.value = self.value, None
        if not (entry["record"] or value or self.after):
            return []
        where = {"session": self.id, "turn": self.turn}
        status, code = entry["status"], entry["code"]
        runs, rest = (code, "") if status in ("ok", "error") else _split(code, entry.get("done", 0))
        cells = []
        if runs.strip():
            more = {"value": value} if value else {}
            cells.append(_code("code", runs, _outputs(entry["outputs"]), failed=status == "error", **where, **more))
        if rest.strip():
            why = f"\n\n{fence(_short(entry['output'], 40))}" if entry["output"].strip() else ""
            text = f"{_WHY.get(status, status)}, so this does not run again:\n\n{fence(rest, 'python')}{why}"
            cells.append(self._cell("not_run", text, status=status))
        return cells

    def _changed(self, entry: dict[str, Any], by_code: bool) -> Cell:
        """A note about a file. Code that changed it does so again in a replay; a file tool does not."""
        path = " ".join(entry["path"].split())  # a line of its own could start a block, and end it in the diff
        head = defang(f"{_CHANGED[by_code]} `{path}`{'.' if by_code else ', which a replay does not do.'}")
        diff = entry.get("diff", "")
        fold = f"\n\n<details><summary>Diff</summary>\n\n{fence(diff, 'diff')}\n\n</details>" if diff.strip() else ""
        return self._cell("file", head + fold, path=entry["path"])

    def _agent(self, entry: dict[str, Any]) -> None:
        """An entry of a sub-agent. Its code is kept in the metadata of one cell: as a cell it would run twice."""
        from ._session import is_answer
        from ._store import live

        id, kind = entry["session"], entry["type"]
        work = self.agents.setdefault(id, {"prompt": "", "text": None, "code": []})
        if kind == "message":
            message = message_from_json(entry["message"])
            if message.role == "user" and message.meta.get("kind") == "prompt":
                work["prompt"] = _said(message)
            elif message.role == "assistant" and is_answer(message):
                work["text"] = message.text
        elif kind == "value":
            work["value"] = {"name": entry["name"], "class": entry["class"]}
        elif kind == "code" and entry["status"] in ("ok", "error") and entry["record"]:
            value = {"value": work.pop("value")} if "value" in work else {}
            more = {"failed": entry["status"] == "error", "output": _short(entry["output"], 40)}
            work["code"].append({"source": entry["code"], **more, **value})
        elif kind == "file":
            self.after.append((entry, None))
        elif kind == "settle" and work["prompt"]:
            del self.agents[id]
            name = getattr(live.get(id), "name", None) or id
            quoted = "\n".join(f"> {line}".rstrip() for line in work["prompt"].split("\n"))
            source = defang(f"**Sub-agent {name}** ({entry['status']})\n\n{quoted}\n\n{work['text'] or ''}".rstrip())
            cell = self._cell("agent", source, hash=prompt_hash(work["prompt"]), agent=id, **work)
            self.after.append((entry, cell))

    def _write(self, cells: list[Cell]) -> None:
        if cells:
            self.places += [(self.count, cell["id"]) for cell in cells]
            self._each(lambda book: book.add([dict(cell) for cell in cells]))

    def _rewind(self, kept: int) -> None:
        ids = {id for count, id in self.places if count > kept}
        self.places = [place for place in self.places if place[1] not in ids]
        self.count = kept
        if ids:
            self._each(lambda book: book.undo(ids))

    def _each(self, change: Callable[[_Book], None]) -> None:
        """Do it in the notebook of the session and in the file of `record()`. One that fails does not stop the other."""
        global _bound
        with _lock:
            if (bound := _bound) and bound.path.resolve() != self.book.path.resolve():
                try:
                    change(bound)
                except (OSError, ConfigError, ValueError) as error:
                    _bound, self.lost = None, f"{bound.path} is no longer written: {error}"
        change(self.book)


def _said(message: Any) -> str:
    """What the person wrote: the last text, after the blocks of context."""
    from ._types import Text

    return next((block.text for block in reversed(message.content) if isinstance(block, Text)), "")


def _time(entry: Mapping[str, Any]) -> str:
    return f"{entry['ts'][:16].replace('T', ' ')} UTC"


def _split(code: str, done: int) -> tuple[str, str]:
    """The statements that ran, and the rest."""
    try:
        end = ast.parse(code).body[: done or 0][-1]
    except (SyntaxError, ValueError, IndexError, RecursionError):
        return "", code
    lines = code.replace("\r\n", "\n").split("\n")
    line, column = (end.end_lineno or 1) - 1, end.end_col_offset or 0
    raw = lines[line].encode()
    first, second = raw[:column].decode(), raw[column:].decode().lstrip("; \t")
    return "\n".join([*lines[:line], first]), "\n".join([second, *lines[line + 1 :]]).strip("\n")


# ---------------------------------------------------------------- public


def open_notebook() -> Path | None:
    """The notebook that this kernel runs, when the front end says so."""
    shell = getattr(sys.modules.get("IPython"), "get_ipython", lambda: None)()
    name = os.environ.get("JPY_SESSION_NAME") or getattr(shell, "user_ns", {}).get("__vsc_ipynb_file__")
    return Path(name) if name else None


def bound() -> Path | None:
    """The file of `record()`."""
    return _bound.path if _bound else None


def record(path: str | os.PathLike[str] | Literal[False] | None = None) -> Path | None:
    """Also record the sessions of this Python process in a file you choose.

    A call that this file already has a recorded answer for is replayed from it, without asking a model.

    Args:
        path: A new file, or an earlier recording to go on with: a notebook (.ipynb), a percent script (.py) or a Quarto
            document (.qmd). False stops it. Without an argument nothing changes.

    Returns:
        The file that was in use before, or None.

    Raises:
        ConfigError: The file cannot be used.

    Examples:
        >>> pyptr.record("analysis.ipynb")
        >>> peter("Fit a model of weight on diet", mice)
    """
    global _bound
    before = bound()
    if path is None:
        return before
    if _lane.in_agent():
        raise PermissionDenied("Code that the model runs cannot choose where sessions are recorded.")
    from . import _replaying

    new: _Book | None = None
    if path is not False:
        file = Path(path).expanduser().absolute()
        if file.suffix not in (".ipynb", *_MARKS):
            raise ConfigError(f"Cannot record in {file.name}.", hint="Use a file that ends in .ipynb, .py or .qmd.")
        if not file.parent.is_dir():
            raise ConfigError(f"There is no folder {file.parent}.")
        if (running := open_notebook()) and file.resolve() in (running.resolve(), Path(running.name).resolve()):
            raise ConfigError(f"{file.name} is the notebook you have open.", hint="Record in another file.")
        if not _config.get("record"):
            raise ConfigError("Recording is off.", hint="Turn it on: pyptr.config(record=True).")
        if file.exists() and not is_recording(read(file)):
            raise ConfigError(f"{file.name} exists and is not a pyptr recording.", hint="Choose a new file.")
        import pyptr

        info = {"format": 1, "pyptr": pyptr.__version__}
        new = _Notebook(file, info) if file.suffix == ".ipynb" else _Script(file, info)
    with _lock:
        _bound = new
    _replaying.restart()
    return before


def recordings() -> list[Path]:
    """The notebooks of the sessions of this project, newest first.

    Examples:
        >>> pyptr.replay(pyptr.recordings()[0])
    """
    return sorted(_config.sessions_dir(create=False).glob("*.ipynb"), reverse=True)  # the names start with the time


def export(
    src: str | os.PathLike[str] | Session, dst: str | os.PathLike[str] | None = None, format: str = "python"
) -> Path:
    """Write the code of a recording as a plain Python script: what ran and was not undone, in order.

    The prompts become comments. Objects that you made yourself, and files that the file tools changed, are not in it.

    Args:
        src: A recording, or a session.
        dst: The new file. The default has the name of the recording and ends in .py, in the working directory.
        format: "python" is the only one.

    Returns:
        The new file.

    Raises:
        ConfigError: `src` is not a recording, `dst` exists, or code in it is not plain Python.

    Examples:
        >>> pyptr.export("analysis.ipynb", "analysis.py")
    """
    if format != "python":
        raise ConfigError(f'There is no export format "{format}".', hint='Use "python".')
    from ._session import Session

    if isinstance(src, Session):
        if src.notebook is None:
            raise ConfigError(f"Session {src.id} has no recording.")
        src = src.notebook
    source = Path(src).expanduser()
    target = Path(f"{source.stem}.py") if dst is None else Path(dst).expanduser()
    cells = read(source)
    if not is_recording(cells):
        raise ConfigError(f"{source.name} is not a pyptr recording.")
    if target.exists():
        raise ConfigError(f"{target} exists.", hint="Choose a new file.")
    parts = [f"# The Python code of {source.name}, written by pyptr."]
    for cell in cells:
        noted = about(cell)
        if cell["cell_type"] == "code" and cell["source"].strip():
            code = plain(cell["source"].strip("\n"), failed(cell))
            if code is None:
                where = f"The code of turn {noted['turn']}" if "turn" in noted else "A cell"
                raise ConfigError(
                    f"{where} of {source.name} is not plain Python: it has IPython syntax or awaits.",
                    hint="Run the notebook itself, or change that cell.",
                )
            parts.append(code)
        elif noted.get("kind") == "prompt" and not noted.get("undone"):
            rows = [textwrap.wrap(line, 86) or [""] for line in _rows(noted["prompt"].strip())]
            parts.append("\n".join(f"# {line}".rstrip() for row in rows for line in row))
    _config.write_file(target, _encodable("\n\n".join(parts) + "\n"))
    return target
