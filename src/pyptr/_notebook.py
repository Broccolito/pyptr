"""Recordings: every session as a notebook that runs again, and the file a person chose (.ipynb, .py or .qmd).

Each cell says in `metadata["pyptr"]` what it is. Readers go by that and never by the text, which a model wrote.
"""

from __future__ import annotations

import ast
import hashlib
import itertools
import json
import os
import re
import secrets
import textwrap
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext, suppress
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from . import _config, _lane, _text, _workspace
from ._errors import ConfigError, PermissionDenied
from ._redact import redact
from ._store import live
from ._types import Message, Text, message_from_json
from ._undo import whole

if TYPE_CHECKING:
    from ._replaying import Recording
    from ._session import Session

Cell = dict[str, Any]  # as nbformat has it, but with its source in one piece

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
UNDONE, REPLACED = "Undone", "Replaced by a later run"
_OFF = {UNDONE: {"undone": True}, REPLACED: {"undone": True, "replaced": True}}  # as the metadata says it
_CHANGED = {True: "The code above changed", False: "A file tool changed"}

# HTML that a front end can neither run nor fetch from: tables and marked text. The whole text has to match.
_TAGS = (
    "table|thead|tbody|tfoot|tr|th|td|caption|colgroup|col|div|span|p|br|hr|b|i|em|strong|small|code|pre|sub|sup"
    "|h[1-6]|ul|ol|li"
)
_CSS = r"(?:(?!@import)[^<\"\\&(])*+"  # no bracket: no url(), image-set() or expression(). No &: no hidden bracket
_ATTRIBUTE = rf'\s+(?:(?:class|border|colspan|rowspan|scope|align|valign|halign)="[^"<>]*+"|style="{_CSS}"|scoped)'
_PLAIN_HTML = re.compile(
    rf"(?:[^<>]++|<style(?:\s+scoped)?>{_CSS}</style>|</?(?:{_TAGS})(?:{_ATTRIBUTE})*+\s*/?>)*+", re.IGNORECASE
)
_MOST_HTML = 200_000  # characters
_ACTIVE = ("application/javascript", "application/x-javascript", "text/javascript", "image/svg+xml")


# ---------------------------------------------------------------- text


def defang(text: str) -> str:
    """Model text that is safe in a notebook: its HTML is shown, not run, and images from the network become links.

    JupyterLab, VS Code and nbconvert run the scripts they find in Markdown, and a script in JupyterLab can execute
    code through the server, past every permission check. An image is fetched without a click, and its address can
    carry data away.
    """
    tag = "<(?=[a-zA-Z/!?])"
    html, images = re.search(tag, text) is not None, "![" in text
    if not (html or images):
        return text
    # A front end takes math out first, and with it the end of what is code here: then HTML in code runs too.
    if not re.search(r"\$|\\\\[(\[]|\\begin", text):
        from markdown_it import MarkdownIt

        found = [t for token in MarkdownIt().enable("table").parse(text) for t in (token, *_inside(token))]
        html = any(t.type in ("html_block", "html_inline") for t in found)
        # HTML can hide an image, which is one as soon as the HTML is text.
        images = images and (html or any(t.type == "image" and not _here(str(t.attrs["src"])) for t in found))
    text = re.sub(tag, "&lt;", text) if html else text
    return re.sub(r"!+(?=\[)", "", re.sub(r"!+\[(?=\])", "[image", text)) if images else text


def _inside(token: Any) -> Iterator[Any]:
    """The tokens in a token: an image can stand in the text of another one."""
    for child in token.children or ():
        yield child
        yield from _inside(child)


def _here(address: str) -> bool:
    """Whether an image comes with the notebook, or is a file beside it."""
    return address.startswith(("data:", "attachment:")) or not re.match(r"[\\/]{2}|[a-zA-Z][\w+.-]*:", address)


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


def _harmless(mime: str, x: Any) -> Any:
    """A part of a rich output as it is recorded: None when a front end could run it, or fetch something for it."""
    if mime == "text/html":
        return x if isinstance(x, str) and len(x) <= _MOST_HTML and _PLAIN_HTML.fullmatch(x) else None
    if mime == "text/markdown":
        return defang(x) if isinstance(x, str) else None
    return None if mime in _ACTIVE else x


def _outputs(outputs: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The outputs of a call as they are recorded: long texts are cut, and nothing in them can run or fetch."""
    lines = _config.get("record_outputs")
    kept: list[dict[str, Any]] = []
    for output in outputs if lines else ():
        output = dict(output)
        if "text" in output:  # a secret may have been printed in pieces
            output["text"] = _short(redact(output["text"]), lines)
        elif "data" in output:
            safe = ((mime, _harmless(mime, x)) for mime, x in output["data"].items())
            data = {mime: x for mime, x in safe if x is not None}
            if plain := data.get("text/plain"):
                data["text/plain"] = _short(plain, lines)
            if not data:
                continue
            output["data"] = data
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
    return secrets.token_hex(4)


def about(cell: Cell) -> dict[str, Any]:
    """What pyptr noted about a cell; empty for a cell that a person added."""
    found = cell.get("metadata", {}).get("pyptr")
    return found if isinstance(found, dict) else {}


def failed(cell: Cell) -> bool:
    return "raises-exception" in cell.get("metadata", {}).get("tags", ())


def by_model(cell: Cell) -> bool:
    """Whether the model wrote it. In the chat a person can run code too."""
    return about(cell).get("kind") == "code" and "by" not in about(cell)


def _uses_peter(code: str) -> bool:
    if "peter" not in code:
        return False
    try:
        return any(isinstance(node, ast.Name) and node.id == "peter" for node in ast.walk(ast.parse(code)))
    except (SyntaxError, ValueError, RecursionError):  # IPython's own syntax
        return True


def _undone(cell: Cell, why: str) -> Cell:
    """A cell of a call that was taken back or replaced: it is shown and does not run."""
    if why == UNDONE and "by" in about(cell):  # the person's own code stays done. It may need what is gone, and fail
        return cell | {"metadata": cell["metadata"] | {"tags": ["raises-exception"]}}
    source = cell["source"]
    text = f"{why}:\n\n{fence(source, 'python')}" if cell["cell_type"] == "code" else f"{source}\n\n*{why}.*"
    metadata = {"pyptr": about(cell) | _OFF[why]}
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
    """A cell of a file with its source in one piece, and an id."""
    source = cell.get("source", "")
    cell = cell | {"source": source if isinstance(source, str) else "".join(source)}
    return cell if "id" in cell else cell | {"id": _id()}


def _load(path: Path) -> dict[str, Any]:
    """The JSON of a notebook.

    Raises:
        ConfigError: It is not a notebook of format 4, or a recording in a format of a later pyptr.
    """
    book: Any = None
    try:
        book = json.loads(path.read_text(encoding="utf-8-sig"))
        cells = book["cells"]
        whole = isinstance(cells, list) and all(isinstance(x["metadata"], dict) and x["cell_type"] for x in cells)
        fits = book["nbformat"] == 4 and whole
    except (ValueError, LookupError, TypeError, RecursionError):
        fits = False
    if not fits:
        raise ConfigError(f"{path} is not a Jupyter notebook of format 4.")
    n = about(book).get("format") if isinstance(book.get("metadata"), dict) else None
    if isinstance(n, int) and n > 1:
        hint = "Update pyptr to read it or to add to it."
        raise ConfigError(f"{path} was recorded by a newer pyptr (format {n}).", hint=hint)
    return book


class _Book:
    """A recording that grows at its end. What a person or an editor changed in it stays."""

    def __init__(self, path: Path, info: Mapping[str, Any]) -> None:
        self.path, self.info = path, info
        self.gone: dict[str, Any] = {}  # cells that `undo()` changed, as they were
        cells = read(path) if path.exists() else []
        self.ids = {cell["id"] for cell in cells}
        code = [cell for cell in cells if cell["cell_type"] == "code"]
        # a recorded call may be taken back or replaced, and its import with it
        self.imported = any(_IMPORT in cell["source"] for cell in code if about(cell).get("kind") != "code")

    def add(self, cells: Iterable[Cell], before: str | None = None) -> None:
        """Append cells, or put them before the cell with an id; and before the first that uses `peter` its import.

        Cells that are put before others get their own: the import that is there may come after them.
        """
        new: list[Cell] = []
        for cell in cells:
            if (before or not self.imported) and cell["cell_type"] == "code" and _uses_peter(cell["source"]):
                new.append(_code("import", _IMPORT))
                self.imported = True
            new.append(cell)
        if new:
            self.ids.update(cell["id"] for cell in new)
            self.append(new, before)

    def append(self, cells: list[Cell], before: str | None) -> None:
        raise NotImplementedError

    def undo(self, ids: set[str], why: str) -> None:
        """Make these cells ones that do not run."""
        raise NotImplementedError

    def redo(self, ids: set[str]) -> None:
        """Bring back what `undo()` changed."""
        raise NotImplementedError


class _Notebook(_Book):
    """An .ipynb. A cell is one small write over the constant end of the file, so its cost does not grow."""

    def __init__(self, path: Path, info: Mapping[str, Any], *, private: bool = False) -> None:
        super().__init__(path, info)
        self.private = private
        self.tail = b""  # what the file ends with when only this object wrote it
        self.count = 0  # code cells

    def append(self, cells: list[Cell], before: str | None) -> None:
        if self.tail and not before:
            self._number(cells)
            new = "".join(f",\n  {_json(_wire(cell), 2)}" for cell in cells).encode()
            end = None
            with suppress(OSError), open(self.path, "r+b") as file:
                start = file.seek(-len(self.tail), os.SEEK_END)
                end = start if file.read() == self.tail else None
            if end is not None:
                try:
                    self._put(end, new + self.tail)
                except OSError:  # the disk is full: what was there before stays whole
                    self._put(end, self.tail)
                    raise
                return
        book = self._book()  # it is new, or an editor saved it meanwhile: take what is there
        self._number(cells)
        old = book["cells"]
        at = next((n for n, cell in enumerate(old) if before and cell.get("id") == before), len(old))
        old[at:at] = map(_wire, cells)
        self._save(book)

    def _put(self, at: int, data: bytes) -> None:
        """Let the file go on with this from a place, and end there."""
        with open(self.path, "r+b") as file:
            file.seek(at)
            file.write(data)
            file.truncate()

    def undo(self, ids: set[str], why: str) -> None:
        self._change(ids, lambda cell: _wire(_undone(_joined(cell), why)))

    def redo(self, ids: set[str]) -> None:
        self._change(ids, lambda cell: self.gone.get(cell["id"], cell))

    def _change(self, ids: set[str], change: Callable[[Cell], Cell]) -> None:
        book = self._book()
        for n, cell in enumerate(book["cells"]):
            if cell.get("id") in ids:
                book["cells"][n], self.gone[cell["id"]] = change(cell), cell
        self._save(book)

    def _number(self, cells: list[Cell]) -> None:
        for cell in cells:
            if cell["cell_type"] == "code":
                self.count += 1
                cell["execution_count"] = self.count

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

    def append(self, cells: list[Cell], before: str | None) -> None:
        kind = self.path.suffix
        text = "".join(f"\n{_mark(cell, kind)}\n{_body(cell, kind)}\n" for cell in cells)
        if before and self._change({before}, lambda mark, body: (f"{text[1:]}\n{mark}", body)):
            return
        old = self.path.read_text(encoding="utf-8")[-1:] if self.path.exists() else None
        head = "" if old == "\n" else "\n" if old else _HEADS[kind]
        end = self.path.stat().st_size if old is not None else 0
        try:
            with open(self.path, "a", encoding="utf-8", newline="") as file:
                file.write(_encodable(head + text))
        except OSError:  # the disk is full: half a cell would break the script
            os.truncate(self.path, end)
            raise

    def undo(self, ids: set[str], why: str) -> None:
        kind = self.path.suffix

        def off(mark: str, body: str) -> tuple[str, str]:
            noted = _noted(mark)
            code, stays = noted.get("kind") in ("code", "import"), why == UNDONE and "by" in noted  # as in `_undone()`
            if not stays:
                cell = {"id": noted["id"], "metadata": {"pyptr": noted | _OFF[why]}}
                mark = _mark(cell | {"cell_type": "code" if code else "markdown"}, kind)
            if code and kind == ".qmd":  # the first chunk: others are the person's
                chunk = r"\1{python}\n#| error: true" if stays else r"\1python"
                body = re.sub(r"^(`{3,})\{python\}(\n#\| error: true)?", chunk, body, count=1, flags=re.MULTILINE)
            elif code and not stays:
                body = re.sub(r"^(?!#[>~])(?=.*\S)", "#~ ", body, flags=re.MULTILINE)
            elif code and "failed" not in noted:
                body = f"\n{plain(body[1:], True) or body[1:]}"
            return mark, body

        self._change(ids, off)

    def redo(self, ids: set[str]) -> None:
        self._change(ids, lambda mark, body: self.gone.get(_noted(mark)["id"], (mark, body)))

    def _change(self, ids: set[str], change: Callable[[str, str], tuple[str, str]]) -> bool:
        """Change the cells with these ids. False when there is none."""
        first, *rest = _MARKS[self.path.suffix].split(self.path.read_text(encoding="utf-8"))
        parts, found = [first], False
        for old in zip(rest[::2], rest[1::2], strict=True):
            new, id = old, _noted(old[0]).get("id")
            if id in ids:
                new, self.gone[id], found = change(*old), old, True
            parts += new
        if found:
            _config.write_file(self.path, "".join(parts))
        return found


def _mark(cell: Cell, kind: str) -> str:
    """The line that a cell starts with. It holds what is known about the cell."""
    noted = about(cell) | {"id": cell["id"]} | ({"failed": True} if failed(cell) else {})
    text = json.dumps(noted, ensure_ascii=False, sort_keys=True)
    if kind == ".qmd":  # which must not end the comment, or be a shortcode or inline code
        return f"<!-- pyptr {re.sub('[<>`]', lambda found: f'{chr(92)}u{ord(found[0]):04x}', text)} -->"
    return f"# %%{' [markdown]' if cell['cell_type'] == 'markdown' else ''} pyptr={text}"


def _noted(mark: str) -> dict[str, Any]:
    with suppress(ValueError):
        found = _text.json_in(mark)
        if "pyptr" in mark.partition("{")[0]:
            return found
    return {}


def _body(cell: Cell, kind: str) -> str:
    source, code = "\n".join(text_lines(cell["source"])).strip("\n"), cell["cell_type"] == "code"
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
    shown = [line for line in text_lines(printed(cell)) if line.strip()]
    more = [f"... ({len(shown) - 12} more lines)"] if len(shown) > 12 else []
    outputs = [f"#> {cut(line, 76)}" for line in [*shown[:12], *more]]
    return "\n".join([re.sub(r"^(#+ %%)", r"#\1", text, flags=re.MULTILINE), *outputs])


def text_lines(text: str) -> list[str]:
    """The lines of a text as Python and Quarto count them, so that none of them leaves its comment or block."""
    return re.sub(r"\r\n?", "\n", text.replace("\0", "")).split("\n")


def cut(line: str, most: int) -> str:
    return line if len(line) <= most else line[: most - 3] + "..."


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
        if fails and (tree := ast.parse(code)).body:  # not for a comment alone
            strings = [node for node in ast.walk(tree) if isinstance(node, ast.Constant | ast.JoinedStr)]
            inside = {n for node in strings for n in range(node.lineno + 1, (node.end_lineno or 0) + 1)}
            lines = enumerate(text_lines(code), 1)
            block = "\n".join(line if n in inside or not line.strip() else f"    {line}" for n, line in lines)
            code = f"import contextlib\n\nwith contextlib.suppress(Exception, SystemExit):\n{block}"
        compile(code, "<recording>", "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError):
        return None
    return code


def _chunk(text: str) -> Cell:
    """The cell of a chunk of a Quarto document, with the options at its start that say how it runs."""
    lines = itertools.takewhile(lambda line: line.startswith("#|"), text.split("\n"))
    options = {key.strip(): x.strip().lower() for key, _, x in (line[2:].partition(":") for line in lines)}
    if options.get("eval") == "false":
        return _markdown("", fence(text, "python"))
    code = text.removeprefix("#| error: true\n").rstrip("\n")
    return _code("", code, failed=options.get("error") == "true")


def _ink(text: str) -> int:
    """The characters of a text without its white space, which a formatter of the script may change."""
    return len("".join(text.split()))


def _script_cells(text: str, kind: str) -> list[Cell]:
    first, *rest = _MARKS[kind].split(text)
    cells = [_chunk(chunk[2]) for chunk in _CHUNK.finditer(first)] if kind == ".qmd" else []
    if kind == ".py" and any(line.strip() and line[0] != "#" for line in first.split("\n")):
        cells.append(_code("", first.strip("\n")))
    for mark, body in zip(rest[::2], rest[1::2], strict=True):
        noted, body = _noted(mark), body.strip("\n")
        if kind == ".qmd":
            body = re.sub(r"^<!-- (?= +pyptr )", "<!--", body, flags=re.MULTILINE)
            chunks = [_chunk(chunk[2]) for chunk in _CHUNK.finditer(body)]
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
            chunks = [_code("", re.sub("^#~ ?", "", body, flags=re.MULTILINE) if inert else body)]
        for cell in chunks:
            cell["metadata"]["pyptr"], noted = noted, {}
            cells.append(cell)
    last = about(cells[-1]) if cells else {}
    if last.get("kind") == "answer" and _ink(cells[-1]["source"]) < last.get("chars", 0):
        last["kind"] = "text"  # it was cut off while it was written: a call is asked again
    return [cell | {"id": about(cell).get("id", cell["id"])} for cell in cells]


def read(path: Path) -> list[Cell]:
    """The cells of a notebook, a percent script or a Quarto document, in order.

    Raises:
        ConfigError: The file is something else, or missing.
    """
    if path.suffix not in (".ipynb", *_MARKS):
        raise ConfigError(f"{path} is not a .ipynb, .py or .qmd file.")
    if not os.path.isfile(path):  # in a closed folder pathlib raises
        raise ConfigError(f"There is no file {path}.")
    if path.suffix == ".ipynb":
        return [_joined(cell) for cell in _load(path)["cells"]]
    return _script_cells(path.read_text(encoding="utf-8-sig"), path.suffix)


def is_recording(cells: Iterable[Cell]) -> bool:
    return any(about(cell).get("kind") for cell in cells)


# ---------------------------------------------------------------- the recorder

_bound: _Book | None = None  # the file of `record()`
_lock = _lane.fork_safe(threading.Lock())  # for `_bound`, which all sessions write


def _alone(path: Path) -> AbstractContextManager[None]:
    """No other process writes this recording meanwhile: two scripts can record in one.

    Without a home folder that can be written there is no lock, and the recording goes on.
    """
    lock = _config.home() / "cache/recording" / prompt_hash(str(path.resolve()))
    with suppress(OSError):
        lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return _config.locked(lock) if os.access(lock.parent, os.W_OK) else nullcontext()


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
        began, last = [0, *(start + 1 for start in session._starts)], session.turns
        for cell in reversed(read(self.book.path) if self.book.ids else ()):  # before a resume: when its turn began
            if "turn" in (noted := about(cell)) and not noted.keys() & {"undone", "parent"}:
                self.places.append((began[min(noted["turn"], last)], cell["id"]))
                last = min(last, noted["turn"] - (noted.get("kind") == "prompt"))  # what is before a prompt is older
        self.after: list[tuple[dict[str, Any], Cell | None]] = []  # what recorded code did besides, until it is written
        self.gone: list[list[tuple[int, str]]] = []  # the places before each undo since the last prompt, for a redo
        self.old: list[Recording] = []  # turns in the file of `record()` that this one is to replace
        self.above: str | None = None  # the session this one was forked from, until that is noted
        self.recorded: dict[str, dict[str, list[Cell]]] = {}  # by file: the turns that replayed ones are copied from
        self.cost: float | None = 0.0  # of the turn
        self.agents: dict[str, dict[str, Any]] = {}  # sub-agents at work
        self.ran: set[tuple[str, str]] = set()  # their calls that a replay does again: the session and the call
        self.value: dict[str, Any] | None = None  # what the code that runs gave to `peter.ret()`
        self.done = ""  # the last entry that was taken: after a Ctrl-C it may come again
        self.lost = ""  # why the file of `record()` is no longer written, until that is told

    def __call__(self, entry: dict[str, Any]) -> None:
        if entry["id"] == self.done:
            return
        with whole():
            self._take(entry)
            self.done = entry["id"]
        if self.lost:
            text, self.lost = self.lost, ""
            if (session := live.get(self.id)) is not None:
                session._notice(text)

    def _take(self, entry: dict[str, Any]) -> None:
        kind = entry["type"]
        if "session" in entry:
            self._agent(entry)
        elif kind == "file":
            self.after.append((entry, None))
        elif kind == "value":
            self.value = {"name": entry["name"], "class": entry["class"]}
        elif kind == "rewind":
            self._rewind(entry["messages"], entry.get("code_from", entry["messages"]))
        elif kind == "redo":
            self._redo(self.gone.pop() if self.gone else [])
        elif kind == "header":
            self.count, self.above = 0, entry.get("parent_session")
        else:
            note = [] if entry.get("copied") else self._origin()
            cells = [*note, *self._cells(entry)]
            after = [cell or self._changed(entry, kind == "code") for entry, cell in self.after]
            self.after = []
            self._write([*cells, *after] if kind == "code" else [*after, *cells])
            if kind == "settle" and entry["status"] == "done" and self.old:
                from . import _replaying

                ids = _replaying.replace(self.old)
                self._each(lambda book: None if book is self.book else book.undo(ids, REPLACED))
            self.old = [] if kind == "settle" else self.old

    @cached_property
    def _theirs(self) -> set[str]:
        """The cells in the notebooks of what this session was forked from: a replay of this one runs those first."""
        ids, above = set[str](), [self.above]
        while above:
            for path in self.book.path.parent.glob(f"*_{above.pop()}.ipynb"):
                for cell in read(path):
                    ids.add(cell["id"])
                    above += [about(cell)["parent"]] if "parent" in about(cell) else []
        return ids

    def _copy(self, path: str, id: str, turn: int) -> None:
        """Take over the cells of a replayed turn: the notebook of a session makes its objects again by itself."""
        from . import _replaying

        if self._theirs:
            self._write(self._origin())
        self.gone, self.above, self.turn = [], None, turn
        if id not in self.recorded.get(path, {}):
            self.recorded[path] = _replaying.cells_of(Path(path))
        gone = self._cell(
            "note", defang(f"This turn was replayed from {_near(path)}, which does not have it any more.")
        )
        where = {"session": self.id, "turn": turn}
        cells = [
            cell | {"metadata": cell["metadata"] | {"pyptr": about(cell) | where}}
            for cell in self.recorded[path].get(id, [gone])
        ]
        if id in self.book.ids:  # its cell ran again: a rewind is to take back only one of the two
            cells = [cell | {"id": _id()} for cell in cells]
        self.places += [(self.count, cell["id"]) for cell in cells]
        with _alone(self.book.path):
            self.book.add(cells)

    def _origin(self) -> list[Cell]:
        """The note, once, that a fork goes on from another session."""
        if not self.above:
            return []
        text = f"This session goes on from session {self.above}, which has its own file."
        note, self.above = self._cell("note", text, parent=self.above), None
        return [note]

    def _cell(self, kind: str, source: str, **more: Any) -> Cell:
        return _markdown(kind, source, session=self.id, turn=self.turn, **more)

    def _cells(self, entry: dict[str, Any]) -> list[Cell]:
        match entry["type"]:
            case "message":
                self.count += 1
                if entry.get("copied"):  # by a fork or a redo, or a turn that was replayed
                    path, id = entry["message"].get("meta", {}).get("recorded", ("", ""))
                    if id and entry["copied"] != "redo" and id not in self._theirs:
                        self._copy(path, id, entry["turn"])
                    else:
                        self.turn = entry["turn"]
                    return []
                self.gone, self.recorded, self.turn = [], {}, entry["turn"]
                return self._message(entry)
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
        self._spent(message, self.id)
        if message.role == "assistant":
            text, model = message.text, f"{message.provider}/{message.model}"
            if not is_answer(message):
                return [self._cell("text", defang(text))] if text.strip() else []
            safe = defang(text) if text.strip() else "*No text.*"
            suffix = _bound.path.suffix if _bound else ""
            as_written: dict[str, Any] = {"chars": _ink(text)} if suffix == ".py" else {}  # which shows a cut
            if safe != text or text != text.strip() or re.search("[\r\0]", text) or suffix == ".qmd":  # it changes more
                as_written = {"text": text}
            return [self._cell("answer", safe, model=model, cost=self.cost, **as_written)]
        kind = message.meta.get("kind")
        if message.role != "user" or kind in ("operator", "context", "summary"):
            return []
        from . import _loop, _replaying

        text, session = _said(message), live.get(self.id)
        settings = {} if session is None else session.settings
        if kind == "prompt":
            self.cost = 0.0
            quoted = "\n".join(f"> {line}".rstrip() for line in text.split("\n"))
            source = defang(f"## {self.turn} · {_time(entry)}\n\n{quoted}")
            more: dict[str, Any] = {} if session is None else {"model": session.model, "mode": session.mode}
            more |= {"thinking": settings["thinking"]} if settings.get("thinking") else {}
            more |= {"attached": names} if (names := _attached(message)) else {}
            cell = self._cell("prompt", source, prompt=text, ts=entry["ts"], **more, **_replaying.place(text, settings))
            self.old = _replaying.replaced(cell)
            return [cell]
        if kind in ("steer", "follow_up"):
            text = text.removeprefix(_loop.STEER_TEXT.format(""))
            title = "Steer" if kind == "steer" else "Follow-up"
            place = _replaying.place(text, settings)
            return [self._cell(kind, defang(f"**{title}:** {text}"), prompt=text, **place)]
        team = kind == "agent_report" and session is not None and session.kind == "team"
        return [self._cell("team" if team else "note", defang(text), **({"cost": self.cost} if team else {}))]

    def _spent(self, message: Message, id: str) -> None:
        """Add the cost of a message to the turn. A route that runs the tools itself may tell it only with the answer."""
        usage, run = message.usage, getattr(live.get(id), "_run", None)
        later = message.stop_reason == "tool_use" and getattr(run and run.provider, "runs_tools", False)
        if usage and not (usage.cost is None and later):
            self.cost = None if self.cost is None or usage.cost is None else self.cost + usage.cost

    def _ran(self, entry: dict[str, Any]) -> list[Cell]:
        value, self.value = self.value, None
        if not (entry["record"] or value or self.after):
            return []
        where = {"session": self.id, "turn": self.turn} | ({"by": entry["by"]} if "by" in entry else {})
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
        by_code &= "session" not in entry or (entry["session"], entry["call"]) in self.ran
        near = _near(entry["path"])
        path = " ".join(near.split())  # a line of its own could start a block, and end it in the diff
        head = defang(f"{_CHANGED[by_code]} `{path}`{'.' if by_code else ', which a replay does not do.'}")
        diff = entry.get("diff", "")
        fold = f"\n\n<details><summary>Diff</summary>\n\n{fence(diff, 'diff')}\n\n</details>" if diff.strip() else ""
        return self._cell("file", head + fold, path=near)

    def _agent(self, entry: dict[str, Any]) -> None:
        """An entry of a sub-agent. Its code is kept in the metadata of one cell: as a cell it would run twice."""
        from . import _replaying
        from ._session import is_answer

        id, kind = entry["session"], entry["type"]
        work = self.agents.setdefault(id, {"prompt": "", "text": None, "code": []})
        if kind == "message":
            message = message_from_json(entry["message"])
            self._spent(message, id)
            if message.role == "user" and message.meta.get("kind") == "prompt":
                work["prompt"] = _said(message)
            elif message.role == "assistant" and is_answer(message):
                work["text"] = message.text
            elif message.meta.get("kind") == "agent_report" and getattr(live.get(id), "kind", "") == "team":
                work["team"] = True
        elif kind == "value":
            work["value"] = {"name": entry["name"], "class": entry["class"]}
        elif kind == "code":
            value, code = {"value": work.pop("value")} if "value" in work else {}, entry["code"]
            if entry["status"] not in ("ok", "error"):
                code = _split(code, entry.get("done", 0))[0] if value else ""
            if code.strip() and (entry["record"] or value):
                more = {"failed": entry["status"] == "error", "output": _short(entry["output"], 40)}
                work["code"].append({"source": code, **more, **value})
                self.ran.add((id, entry["call"]))
        elif kind == "file":
            self.after.append((entry, None))
        elif kind == "settle" and work["prompt"]:
            del self.agents[id]
            agent = live.get(id)
            roles = getattr(getattr(agent, "parent", None), "members", {})  # in a team it goes by its role
            name = next((role for role, x in roles.items() if x is agent), None) or getattr(agent, "name", None) or id
            work |= {"name": name, "status": entry["status"]}
            if agent is not None:
                work |= {"mode": agent.mode, **_replaying.told(agent.settings)}
            quoted = "\n".join(f"> {line}".rstrip() for line in work["prompt"].split("\n"))
            source = defang(f"**Sub-agent {name}** ({entry['status']})\n\n{quoted}\n\n{work['text'] or ''}".rstrip())
            cell = self._cell("agent", source, hash=prompt_hash(work["prompt"]), agent=id, **work)
            self.after.append((entry, cell))

    def _write(self, cells: list[Cell]) -> None:
        if cells:
            self.places += [(self.count, cell["id"]) for cell in cells if "parent" not in about(cell)]  # that stays
            before = self.old[0].cells[0] if self.old else None
            self._each(lambda book: book.add([dict(cell) for cell in cells], None if book is self.book else before))

    def _rewind(self, kept: int, code_from: int | None) -> None:
        """`kept` messages stay, and the code that ran before the message `code_from`: all of it when that is None."""
        self._write(self._origin())
        off = [] if code_from is None else [place for place in self.places if place[0] > code_from]
        self.gone.append(self.places)
        self.places = [(min(count, kept), id) for count, id in self.places if (count, id) not in off]
        self.count = kept
        if ids := {id for _, id in off}:
            self._each(lambda book: book.undo(ids, UNDONE))

    def _redo(self, before: list[tuple[int, str]]) -> None:
        known = {id for _, id in before}
        ids = known - {id for _, id in self.places}
        self.places = before + [place for place in self.places if place[1] not in known]
        if ids:
            self._each(lambda book: book.redo(ids))

    def _each(self, change: Callable[[_Book], Any]) -> None:
        """Do it in the notebook of the session and in the file of `record()`. One that fails does not stop the other."""
        global _bound
        with _lock:
            if (bound := _bound) and bound.path.resolve() != self.book.path.resolve():
                try:
                    with _alone(bound.path):
                        change(bound)
                except (OSError, ConfigError, ValueError) as error:
                    _bound, self.lost = None, f"{bound.path} is no longer written: {error}"
        with _alone(self.book.path):
            change(self.book)


def _said(message: Message) -> str:
    """What the person wrote: the last text, after the blocks of context."""
    return next((block.text for block in reversed(message.content) if isinstance(block, Text)), "")


def _near(path: str) -> str:
    """A path as a recording names it: from the project folder, else from ~. The full path would name the account."""
    given = Path(path)
    for folder, lead in ((_config.project_root(), ""), (_config.user_home().resolve(), "~/")):
        for file in (given, given.resolve()):  # both folders are without links
            if folder and file.is_relative_to(folder):
                return lead + file.relative_to(folder).as_posix()
    return path


def _attached(message: Message) -> list[str]:
    """The names of the objects that were passed with a prompt."""
    for block in message.content:
        if found := re.search('^<attached name="([^"]*)"', getattr(block, "text", ""), re.MULTILINE):
            return found[1].split(", ")
    return []


def _time(entry: Mapping[str, Any]) -> str:
    return f"{entry['ts'][:16].replace('T', ' ')} UTC"


def _split(code: str, done: int) -> tuple[str, str]:
    """The statements that ran, and the rest."""
    try:
        end = ast.parse(code).body[: done or 0][-1]
    except (SyntaxError, ValueError, IndexError, RecursionError):
        return "", code
    lines = text_lines(code)
    line, column = (end.end_lineno or 1) - 1, end.end_col_offset or 0
    raw = lines[line].encode()
    first, second = raw[:column].decode(), raw[column:].decode().lstrip("; \t")
    return "\n".join([*lines[:line], first]), "\n".join([second, *lines[line + 1 :]]).strip("\n")


# ---------------------------------------------------------------- public


def open_notebook() -> Path | None:
    """The notebook that this kernel runs, when the front end says so."""
    name = os.environ.get("JPY_SESSION_NAME") or getattr(_workspace.shell(), "user_ns", {}).get("__vsc_ipynb_file__")
    return Path(name) if name else None


def is_open(file: Path) -> bool:
    """Whether this kernel runs the notebook."""
    running = open_notebook()
    return running is not None and file.resolve() in (running.resolve(), Path(running.name).resolve())


def bound() -> Path | None:
    """The file of `record()`."""
    return _bound.path if _bound else None


def redo(ids: set[str]) -> None:
    """Bring cells back in the file of `record()`."""
    with _lock:
        if _bound:
            with _alone(_bound.path):
                _bound.redo(ids)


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
    if _lane.by_agent():
        raise PermissionDenied("Code that the model wrote cannot choose where sessions are recorded.")
    from . import _replaying

    new: _Book | None = None
    if path is not False:
        file = Path(path).expanduser().absolute()
        if file.suffix not in (".ipynb", *_MARKS):
            raise ConfigError(f"Cannot record in {file.name}.", hint="Use a file that ends in .ipynb, .py or .qmd.")
        if not os.path.isdir(file.parent):
            raise ConfigError(f"There is no folder {file.parent}.")
        needed = [file] if os.path.exists(file) else []
        if not needed or file.suffix == ".ipynb":  # a notebook is also replaced as a whole
            needed.append(file.resolve().parent)
        writes = _config.get("replay") != "replay"  # which only reads: the file may be somebody else's
        if writes and not all(os.access(path, os.W_OK) for path in needed):
            raise ConfigError(f"{file} cannot be written.", hint="Choose a file in a folder that you can write in.")
        if is_open(file):
            raise ConfigError(f"{file.name} is the notebook you have open.", hint="Record in another file.")
        if not _config.get("record"):
            raise ConfigError("Recording is off.", hint="Turn it on: pyptr.config(record=True).")
        if os.path.exists(file) and not is_recording(read(file)):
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
    src: str | os.PathLike[str] | Session, dst: str | os.PathLike[str] | None = None, *, format: str = "python"
) -> Path:
    """Write a recording as a Python script: what ran and was not undone, in order.

    Objects that you made yourself, and files that the file tools changed, are not in it.

    Args:
        src: A recording, or a session.
        dst: The new file. The default has the name of the recording and ends in .py, in the working directory.
        format: "python": the code, with the prompts as comments. "peter": the prompts as `peter()` calls on the
            same objects, which ask the model again when the script runs, with the code it wrote then as comments.

    Returns:
        The new file.

    Raises:
        ConfigError: `src` is not a recording, `dst` exists or is named as a notebook, or code in it is not plain
            Python.

    Examples:
        >>> pyptr.export("analysis.ipynb", "analysis.py")
    """
    if format not in ("python", "peter"):
        raise ConfigError(f'There is no export format "{format}".', hint='Use "python" or "peter".')
    from ._session import Session

    if isinstance(src, Session):
        if src.notebook is None:
            raise ConfigError(f"Session {src.id} has no recording.")
        src = src.notebook
    source = Path(src).expanduser()
    target = Path(f"{source.stem}.py") if dst is None else Path(dst).expanduser()
    if target.suffix.lower() in (".ipynb", ".qmd"):
        raise ConfigError("export() writes a Python script.", hint="Use a name that ends in .py.")
    cells = read(source)
    if not is_recording(cells):
        raise ConfigError(f"{source.name} is not a pyptr recording.")
    if target.exists():
        raise ConfigError(f"{target} exists.", hint="Choose a new file.")
    parts = [f"# The Python code of {source.name}, written by pyptr."]
    calls, names = format == "peter", dict[str, str]()
    if calls:
        parts = [f"# The prompts of {source.name}, written by pyptr.", _IMPORT]
    for cell in cells:
        noted = about(cell)
        if calls and noted.get("kind") in ("prompt", "follow_up") and not noted.get("undone"):
            name = names.get(noted["session"])
            options = () if name else ("model", "mode", "thinking", "system")
            told = [x for x in noted.get("attached", ()) if x.isidentifier()]
            told += [f"{key}={noted[key]!r}" for key in options if noted.get(key)]
            names[noted["session"]] = name or f"session{len(names) + 1}"
            prompt = "\n    ".join(map(repr, noted["prompt"].splitlines(keepends=True)))
            lines = ",\n    ".join([prompt, *told])
            parts.append(f"{names[noted['session']]} = {name or 'peter'}(\n    {lines},\n)")
        elif calls and by_model(cell):
            parts.append("\n".join(f"# {line}".rstrip() for line in text_lines(cell["source"].strip("\n"))))
        elif calls and noted.get("kind") == "import":
            pass
        elif cell["cell_type"] == "code" and cell["source"].strip():
            code = plain(cell["source"].strip("\n"), failed(cell))
            if code is None:
                where = f"The code of turn {noted['turn']}" if "turn" in noted else "A cell"
                raise ConfigError(
                    f"{where} of {source.name} is not plain Python: it has IPython syntax or awaits.",
                    hint="Run the notebook itself, or change that cell.",
                )
            parts.append(code)
        elif noted.get("kind") == "prompt" and not noted.get("undone"):
            rows = [textwrap.wrap(line, 86) or [""] for line in text_lines(noted["prompt"].strip())]
            parts.append("\n".join(f"# {line}".rstrip() for row in rows for line in row))
    _config.write_file(target, _encodable("\n\n".join(parts) + "\n"))
    return target
