"""Token estimates, truncation, and how numbers are shown."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable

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
    low, high = 0, min(len(text), int(budget / _PER_WORD_CHAR) + 1)
    while low < high:
        size = (low + high + 1) // 2
        if tokens(text[-size:] if end else text[:size]) <= budget:
            low = size
        else:
            high = size - 1
    if end:
        kept = text[len(text) - low :]
        line = kept.find("\n") + 1
        return kept[line:] if 0 < line <= low // 2 else kept
    line = text.rfind("\n", 0, low) + 1
    return text[: line if line > low // 2 else low]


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
    gap = f"[... {size} omitted ...]\n"
    return f"{first}{'' if first.endswith(chr(10)) or not first else chr(10)}{gap}{last}", True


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
    """The option a misspelt word most likely means, or None.

    Counts typed-wrong, missing, extra and swapped letters. Short words are allowed fewer mistakes than
    `distance`, one for about three letters, so that `df` is not taken for `ns`.
    """
    limit = min(distance, (len(word) + 1) // 3)
    ranked = ((_edits(word, option), abs(len(word) - len(option)), option) for option in options)
    best = min(ranked, default=None, key=lambda item: item[:2])
    return best[2] if best and best[0] <= limit else None


def _edits(a: str, b: str) -> int:
    """Edit distance where swapping two neighbours counts once."""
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
