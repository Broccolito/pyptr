"""Token estimates, truncation, and how numbers and tables are shown."""

from __future__ import annotations

import json
import math
import re
from bisect import bisect_right
from collections.abc import Iterable
from typing import Any

_WORD_BYTES = b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ \n"
_CJK = re.compile("[\u1100-\u11ff\u3040-\u30ff\u3130-\u318f\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_PER_WORD_CHAR = 0.205  # letters, spaces and line ends; digits and punctuation cost much more
_PER_OTHER_ASCII = 0.75
_PER_CJK = 0.848
_PER_OTHER = 0.35


def tokens(text: str) -> int:
    """Estimate how many tokens a text costs, from its mix of characters."""
    ascii_only = text.encode("ascii", "ignore")
    other = len(ascii_only.translate(None, _WORD_BYTES))
    total = _PER_WORD_CHAR * (len(ascii_only) - other) + _PER_OTHER_ASCII * other
    if len(ascii_only) < len(text):
        cjk = len(_CJK.findall(text))
        total += _PER_CJK * cjk + _PER_OTHER * (len(text) - len(ascii_only) - cjk)
    return math.ceil(total)


def _fit(text: str, budget: float, *, end: bool) -> str:
    """The longest start (or end) of `text` within a token budget, cut at a line break when one is near."""
    sizes = range(1, min(len(text), int(budget / _PER_WORD_CHAR) + 1) + 1)
    size = bisect_right(sizes, budget, key=lambda n: tokens(text[-n:] if end else text[:n]))
    if end:
        kept = text[len(text) - size :]
        line = kept.find("\n") + 1
        return kept[line:] if 0 < line <= size // 2 else kept
    line = text.rfind("\n", 0, size) + 1
    return text[: line if line > size // 2 else size]


def middle(text: str, budget: int, *, head: float = 0.4) -> tuple[str, bool]:
    """Shorten a text to a token budget by leaving out its middle.

    Args:
        text: The text.
        budget: Tokens to keep.
        head: Share of the budget for the start; the end gets the rest.

    Returns:
        The text and whether anything was left out. A line in the gap says how much.
    """
    if len(text) * _PER_WORD_CHAR <= budget and tokens(text) <= budget:
        return text, False
    first = _fit(text, budget * head, end=False)
    last = _fit(text[len(first) :], budget * (1 - head), end=True)
    left_out = text[len(first) : len(text) - len(last)]
    lines = left_out.count("\n")
    size = f"{lines:,} lines" if lines > 1 else f"{len(left_out):,} characters"
    if first and not first.endswith("\n"):
        first += "\n"
    return f"{first}[... {size} omitted ...]\n{last}", True


def json_in(text: str) -> Any:
    """The JSON object in a text, from its first `{` to its last `}`. ValueError when there is none."""
    return json.loads(text[text.index("{") : text.rindex("}") + 1])


def count(n: int | None) -> str:
    """A count for people: 950, 1.2k, 3.4M, or "unknown"."""
    if n is None:
        return "unknown"
    if n < 1000:
        return str(n)
    size, unit = (n / 1e3, "k") if n < 999_950 else (n / 1e6, "M")
    return f"{size:.1f}".removesuffix(".0") + unit


def money(x: float | None) -> str:
    """An amount in US dollars, or "unknown". Small amounts keep four decimals."""
    if x is None:
        return "unknown"
    if 0 < x < 0.0001:
        return "<$0.0001"
    return f"${x:,.4f}" if 0 < x < 1 else f"${x:,.2f}"


def closest(word: str, options: Iterable[str], *, distance: int = 2) -> str | None:
    """The option a misspelled word most likely means, or None.

    Counts typed-wrong, missing, extra and swapped letters. Short words are allowed fewer mistakes than
    `distance`, one for about three letters, so that `df` is not taken for `ns`.
    """
    limit = min(distance, (len(word) + 1) // 3)
    ranked = ((_edits(word, option), abs(len(word) - len(option)), option) for option in options)
    best = min(ranked, default=None, key=lambda item: item[:2])
    return best[2] if best and best[0] <= limit else None


def _edits(a: str, b: str) -> int:
    """Edit distance where swapping two neighbors counts once."""
    before: list[int] = []
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        before, last, row = row, before, [i]
        for j, y in enumerate(b, 1):
            cost = min(before[j] + 1, row[j - 1] + 1, before[j - 1] + (x != y))
            if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                cost = min(cost, last[j - 2] + 1)
            row.append(cost)
    return row[-1]


# ---------------------------------------------------------------- tables


def _printable(text: str) -> str:
    """Without the control codes a server could send to a terminal."""
    return "".join(c if c.isprintable() or c == "\n" else " " for c in text)


class Listing(list[dict[str, Any]]):
    """Rows as dicts. Prints as a table that aims at 95 characters a row; the dicts hold all in full."""

    footer = ""

    def __repr__(self) -> str:
        # The id of a session leads to its file, whose name tells when it was made: a row has no room for these.
        names = [x for row in self[:1] for x in row if x not in ("file", "created")] or ["(none)"]
        columns = [[x, *(self._cell(x, row[x]) for row in self)] for x in names]
        widths = [max(map(len, column)) + 2 for column in columns]  # with the gap
        for i in sorted(range(len(widths)), key=widths.__getitem__, reverse=True):  # the widest column is cut first
            # JupyterLab in a window of 1200 pixels has room for 95. A time keeps its 17, and a name to type up to 40.
            n = widths[i] = min(widths[i], max(42 if names[i] == "name" else 19, widths[i] + 97 - sum(widths)))
            columns[i] = [(x if len(x) < n - 1 else x[: n - 3] + "…").ljust(n) for x in columns[i]]
        return "\n".join(filter(None, [*("".join(row).rstrip() for row in zip(*columns, strict=True)), self.footer]))

    @staticmethod
    def _cell(name: str, value: Any) -> str:
        """A value in short: a path by its name, a time to the minute, a cost with four digits."""
        value = f"{value:.4g}" if isinstance(value, float) else value
        text = "" if value is None else {True: "yes", False: "no"}[value] if isinstance(value, bool) else str(value)
        text = text.rpartition("/")[2] if name == "path" else re.sub(r"(?<=^....-..-..T..:..):[\d.]+Z$", "Z", text)
        return _printable(text).replace("\n", " ")
