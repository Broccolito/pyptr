"""Markdown to terminal rows while it streams.

A source line is the unit: a finished line gives rows that never change again, the line in
progress is shown as it stands. The rows do not depend on how the text was cut into deltas.
"""

from __future__ import annotations

import io
import re
import unicodedata
from collections.abc import Callable

from markdown_it import MarkdownIt
from pygments.token import Comment, Keyword, Name, Number, String, Token
from rich.console import Console, ConsoleRenderable, RichCast
from rich.padding import Padding
from rich.style import Style
from rich.syntax import ANSISyntaxTheme, Syntax
from rich.table import Table
from rich.text import Text

RED, BLUE, DIM = "#b85450", "#4f81b6", "#878787"
CODE = ANSISyntaxTheme({
    Token: Style(), Keyword: Style(color=RED), Name.Function: Style(bold=True), Comment: Style(color=DIM),
    String: Style(color=BLUE), Number: Style(color=BLUE), Keyword.Constant: Style(color=BLUE),
})
INLINE = MarkdownIt("commonmark").enable("strikethrough")
STYLES = {"strong": "bold", "em": "italic", "s": "strike", "link": BLUE}
FENCE = re.compile(r"\s*(`{3,}|~{3,})\s*([\w+-]*)")
BLOCK = re.compile(r"(\s*)(#{1,6} |> ?|[-*+] |\d+[.)] )?(.*)")


def clean(text: str) -> str:
    """Control and direction characters as visible codes, so text cannot drive the terminal."""
    return "".join(c if c in "\n\t\u200d" or unicodedata.category(c) not in ("Cc", "Cf") else f"<U+{ord(c):04X}>"
                   for c in text)


def inline(text: str, style: str = "") -> Text:
    out, open_, url = Text(style=style), [], ""
    for token in INLINE.parseInline(text)[0].children or []:
        kind, _, end = token.type.rpartition("_")
        if end == "open" and kind in STYLES:
            open_.append(STYLES[kind])
        elif end == "close" and kind in STYLES:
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

    def __init__(self, width: Callable[[], int], margin: int = 2) -> None:
        self.width, self.margin = width, margin
        self.line, self.fence, self.lang = "", "", ""
        self.code: list[str] = []
        self.table: list[str] = []

    def feed(self, delta: str) -> str:
        *done, self.line = (self.line + clean(delta.replace("\r\n", "\n"))).split("\n")
        return "".join(self._line(line) for line in done)

    def finish(self) -> str:
        rows = (self._line(self.line) if self.line else "") + self._flush_table()
        self.line = ""
        return rows

    @property
    def live(self) -> str:
        if self.table or self.line.startswith("|"):
            return "\n".join([*self.table, self.line])
        return self._show(self._block(self.line)).rstrip("\n") if self.line else ""

    def _line(self, line: str) -> str:
        if not self.fence and line.startswith("|"):
            self.table.append(line)
            return ""
        return self._flush_table() + self._show(self._block(line, final=True))

    def _block(self, line: str, final: bool = False) -> RichCast | ConsoleRenderable:
        fence = FENCE.match(line)
        if self.fence and not (fence and line.strip().startswith(self.fence)):
            text = Syntax("", self.lang or "text", theme=CODE).highlight("\n".join([*self.code, line]))
            if final:
                self.code.append(line)
            row = text.split("\n", allow_blank=True)[len(self.code) - final]
            row.no_wrap = True
            return row
        if fence:
            if final:
                self.fence, self.lang, self.code = "" if self.fence else fence[1], fence[2], []
            return Text(line, DIM)
        if re.fullmatch(r"\s*([-*_]\s*){3,}", line):
            return Text("─" * 3, DIM)
        indent, mark, rest = BLOCK.match(line).groups("")  # type: ignore[union-attr]  # matches any line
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
        for name in cells[0]:
            grid.add_column(inline(name))
        for row in cells[1:]:
            if not all(re.fullmatch(r":?-+:?", c) for c in row):
                grid.add_row(*(inline(c) for c in row[: len(cells[0])]))
        return self._show(grid)

    def _show(self, renderable: ConsoleRenderable | RichCast) -> str:
        return render(renderable, self.width(), self.margin)


def render(renderable: ConsoleRenderable | RichCast, width: int = 100, margin: int = 0) -> str:
    out = io.StringIO()
    console = Console(file=out, force_terminal=True, width=min(width, 100 + margin), highlight=False)
    console.print(Padding(renderable, (0, 0, 0, margin), expand=False), crop=False, soft_wrap=False)
    return re.sub(r"[ \t]+(\x1b\[0m)?\n", r"\1\n", out.getvalue()) or "\n"
