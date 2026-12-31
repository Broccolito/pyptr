"""Markdown to terminal rows while it streams.

A source line is the unit: a finished line gives rows that never change again, the line in progress is shown as it
stands. The rows do not depend on how the text was cut into deltas.
"""

from __future__ import annotations

import io
import re
from collections import deque
from collections.abc import Callable
from functools import partial
from itertools import zip_longest

from markdown_it import MarkdownIt
from pygments.token import Comment, Keyword, Name, Number, String, Token
from rich.cells import cell_len
from rich.console import Console, ConsoleRenderable, JustifyMethod, RichCast
from rich.padding import Padding
from rich.style import Style
from rich.syntax import ANSISyntaxTheme, Syntax
from rich.table import Table
from rich.text import Text

from .._ui import safe

RED, BLUE, GOLD, DIM = "#b85450", "#4f81b6", "#d9a53a", "#878787"
WIDTH = 100  # of prose, without the margin
_CODE = ANSISyntaxTheme(
    {
        Token: Style(),
        Keyword: Style(bold=True),
        Name.Function: Style(bold=True),
        Comment: Style(color=DIM),
        String: Style(color=BLUE),
        Number: Style(color=BLUE),
        Keyword.Constant: Style(color=BLUE),
    }
)
_CONTEXT = 60  # lines before a line of code that its colors depend on
_INLINE = MarkdownIt("commonmark").enable("strikethrough")
_STYLES = {"strong": "bold", "em": "italic", "s": "strike", "link": BLUE}
_FENCE = re.compile(r"\s*(`{3,}(?!.*`)|~{3,})\s*([\w+-]*)")
PLAN = "<proposed_plan>", "</proposed_plan>"  # rows of their own around the plan of plan mode
_BLOCK = re.compile(r"(\s*)(#{1,6} |> ?|[-*+] |\d+[.)] )?(.*)")


def code(text: str, language: str = "python") -> Text:
    """Source code in color."""
    text = text.expandtabs(4)  # as the highlighter does, which also adds a line end
    found = Syntax("", language, theme=_CODE).highlight(text)
    if len(found) > len(text):
        found.right_crop(len(found) - len(text))
    found.no_wrap = True
    return found


def inline(text: str, style: str = "") -> Text:
    """One line of Markdown, without its marks."""
    out, open_, url = Text(style=style), [], ""
    for token in _INLINE.parseInline(text)[0].children or []:
        kind, _, end = token.type.rpartition("_")
        if end == "open" and kind in _STYLES:
            open_.append(_STYLES[kind])
        elif end == "close" and kind in _STYLES:
            open_.pop()
            if kind == "link":
                out.append(f" ({url})", DIM)
        elif token.type == "code_inline":
            out.append(token.content, " ".join([*open_, BLUE]))
        else:
            out.append(token.content or ("\n" if "break" in token.type else ""), " ".join(open_))
        if token.type == "link_open":
            url = str(token.attrGet("href"))
    return out


class MarkdownStream:
    """`feed(delta)` returns the rows finished by it; `live` is the line in progress."""

    def __init__(self, width: Callable[[], int]) -> None:
        self.width = width
        self.line, self.fence, self.language = "", "", ""
        self.code: deque[str] = deque(maxlen=_CONTEXT)
        self.table: list[str] = []

    def feed(self, delta: str) -> str:
        *done, self.line = (self.line + delta).split("\n")
        return "".join(self._line(line) for line in done)

    def finish(self) -> str:
        rows = (self._line(self.line) if self.line else "") + self._flush_table()
        self.line = ""
        return rows

    @property
    def live(self) -> str:
        line = safe(self.line.removesuffix("\r"))
        raw = bool(self.table) or (line.startswith("|") and not self.fence)
        block = Text("\n".join([*self.table, line]), no_wrap=True) if raw else self._block(line)
        return render(block, self.width(), whole=False).rstrip("\n") if line or raw else ""

    def _line(self, line: str) -> str:
        line = safe(line.removesuffix("\r"))
        if line.strip() in PLAN:
            return ""
        if not self.fence and line.startswith("|"):
            self.table.append(line)
            return ""
        return self._flush_table() + render(self._block(line, final=True), self.width())

    def _block(self, line: str, final: bool = False) -> RichCast | ConsoleRenderable:
        fence, mark = _FENCE.match(line), line.strip()
        if self.fence and (not mark.startswith(self.fence) or mark.strip(self.fence[0])):
            block = code("\n".join([*self.code, line]), self.language or "text")
            row = block.split("\n", allow_blank=True)[len(self.code)]
            if final:
                self.code.append(line)
            return row
        if fence:
            if final:
                self.fence, self.language = "" if self.fence else fence[1], fence[2]
                self.code.clear()
            return Text(line, DIM)
        if re.fullmatch(r"\s*([-*_]\s*){3,}", line):
            return Text("─" * 3, DIM)
        found = _BLOCK.match(line)
        assert found  # it matches any line
        indent, mark, rest = found.groups("")
        if mark.startswith("#"):
            return inline(rest, "bold underline" if mark == "# " else "bold")
        if mark.startswith(">"):
            return Padding(inline(rest, DIM), (0, 0, 0, len(indent) + 2))
        if mark:
            bullet = f"{mark.strip()} " if mark[0].isdigit() else ("◦ " if indent else "• ")
            body = Table.grid(padding=0)
            body.add_column(width=len(indent + bullet), no_wrap=True)
            body.add_column()
            body.add_row(indent + bullet, inline(rest))
            return body
        return inline(rest)

    def _flush_table(self) -> str:
        cells = [[c.strip() for c in re.split(r"(?<!\\)\|", row.strip().strip("|"))] for row in self.table]
        self.table = []
        if not cells:
            return ""
        grid = Table(box=None, pad_edge=False, padding=(0, 2, 0, 0), header_style="bold")
        ruled = len(cells) > 1 and all(re.fullmatch(r":?-+:?", cell) for cell in cells[1])
        marks = cells[1] if ruled else []  # they say how each column is aligned
        for name, mark in zip_longest(cells[0], marks[: len(cells[0])], fillvalue=""):
            side: JustifyMethod = "left" if mark[-1:] != ":" else "center" if mark[0] == ":" else "right"
            grid.add_column(inline(name), overflow="fold", justify=side)
        for row in cells[1 + ruled :]:
            grid.add_row(*(inline(c) for c in row[: len(cells[0])]))
        return render(grid, self.width())


def render(renderable: ConsoleRenderable | RichCast, width: int = WIDTH, margin: int = 2, *, whole: bool = True) -> str:
    """Rows of text with color codes, each with its line end.

    With `whole`, long rows of code, paths and addresses are left to the terminal to wrap, so that they can be copied.
    Else no row is wider than `width`, and code is cut there.
    """
    out, width = io.StringIO(), min(width, WIDTH + margin)
    # Without a height rich takes 80 columns where TERM is dumb, and cuts the rest of a row.
    make = partial(Console, file=out, force_terminal=True, force_jupyter=False, width=width, height=25, highlight=False)
    console = make()
    if console.color_system == "standard":  # TERM=xterm or screen, which show the 256 colours of the input line too
        console = make(color_system="256")
    if whole and isinstance(renderable, Text):
        rows: list[Text] = []
        room = max(1, width - margin)
        for row in renderable.split("\n", allow_blank=True):
            row.expand_tabs()
            as_is = renderable.no_wrap or re.search(rf"[!-~]{{{room + 1}}}", row.plain)
            rows += [row] if as_is else row.wrap(console, room)
        renderable = Text("\n", no_wrap=True).join(rows)
        console.width = max(width, *(margin + cell_len(row.plain) for row in rows))
    console.print(Padding(renderable, (0, 0, 0, margin), expand=False), crop=False, soft_wrap=False)
    return re.sub(r"(?<![ \t])[ \t]++(?=(\x1b\[[\d;]*m|[ \t])*+\n)", "", out.getvalue()) or "\n"
