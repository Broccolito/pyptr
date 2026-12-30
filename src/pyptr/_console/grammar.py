"""What typed text means: a prompt, Python, a command, and the names in it. How counts, times and costs are written."""

from __future__ import annotations

import ast
import codeop
import re
import textwrap
from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

from .. import _gate, _text
from .._types import Answer, Usage
from .._ui import safe

_FENCE = re.compile(r"(`{3,})[ \t]*(\S*)[ \t]*(?:\n|\Z)")
_COMMAND = re.compile(r"/([\w:.-]+)(?:\s+(.*))?", re.DOTALL)
_MENTION = re.compile(r'(?<![\w@$/.])(?:@"([^"\n]+)"|@([\w./~-]*[\w/~-])|\$([A-Za-z][\w-]*))')
_WORDS = "y", "yes", "n", "no", "ok", "none"  # answers by themselves, not the start of an option
_NO = re.compile(r"no?(?:[,.;:!]*\s+(.*)|[,.;:!]*)", re.IGNORECASE | re.DOTALL)


class Entry(NamedTuple):
    """One input. `kind` is prompt, code, own (code the model is not told of) or command."""

    kind: str
    text: str
    args: str = ""


def more(text: str) -> str | None:
    """The text to go on with when it is not complete, else None."""
    if text.endswith("\\"):
        return text[:-1] + "\n"
    if text.startswith('"""'):
        return None if len(text) > 5 and text.rstrip().endswith('"""') else text + "\n"
    if fence := _FENCE.match(text):
        return None if _closing(text, fence) else text + "\n"
    return text + "\n" if text.startswith("!") and not _complete(text.lstrip("! \t")) else None


def _closing(text: str, fence: re.Match[str]) -> re.Match[str] | None:
    """The line that ends the block that a fence opens."""
    return re.compile(rf"\n[ \t]*`{{{len(fence[1])},}}[ \t]*(?:\n|\Z)").search(text, fence.end() - 1)


def _complete(code: str) -> bool:
    try:
        with _gate.without_warnings():  # the code says it when it runs
            if codeop.compile_command(code, "<input>", "exec") is None:
                return False
            last = ast.parse(code).body[-1:]
    except (SyntaxError, ValueError, OverflowError):  # or a line that only IPython knows
        return True
    # As at the Python prompt, an empty line ends a block of several lines.
    return "\n" not in code or code.endswith("\n") or not last or not hasattr(last[0], "body")


def parse(text: str) -> Entry:
    """Read one complete input."""
    if text.startswith("!"):
        own = text.startswith("!!")
        return Entry("own" if own else "code", text[1 + own :].lstrip(" \t"))
    if (fence := _FENCE.match(text)) and fence[2].lower() in ("", "py", "python"):
        closing = _closing(text, fence)
        if closing and text[closing.end() :].strip():  # words about the code
            return Entry("prompt", text)
        return Entry("code", textwrap.dedent(text[fence.end() : closing.start() if closing else None]))
    if text.startswith('"""'):
        return Entry("prompt", text[3:].removesuffix('"""').strip())
    if found := _COMMAND.fullmatch(text):
        return Entry("command", found[1], (found[2] or "").strip())
    return Entry("prompt", text)


def mentions(text: str) -> list[tuple[str, str]]:
    """The names after `@` and `$` in a prompt, each once: ("@", "notes.md"), ("$", "plots")."""
    found = [("$", m[3]) if m[3] else ("@", m[1] or m[2]) for m in _MENTION.finditer(text)]
    return list(dict.fromkeys(found))


def approval(text: str, rule: str | None) -> Answer | None:
    """The answer to an approval question, or None when the text is not one."""
    word = text.strip().lower()
    if word in ("y", "yes"):
        return Answer(True)
    if rule and word in ("a", "always"):
        return Answer(True, "session")
    if rule and word in ("p", "project"):
        return Answer(True, "always")
    if found := _NO.fullmatch(text.strip()):
        return Answer(False, text=(found[1] or "").strip() or None)
    return None


def choices(text: str, options: list[str], *, multi: bool = False) -> str:
    """An answer in the words of the options, given by number or by how they start. Else the text itself."""
    parts = [part.strip() for part in text.split(",")] if multi else [text.strip()]
    chosen = []
    for part in parts:
        if part.isdecimal() and 0 < int(part) <= len(options):
            chosen.append(options[int(part) - 1])
            continue
        starts = [option for option in options if part and option.lower().startswith(part.lower())]
        exact = [option for option in starts if option.lower() == part.lower()]
        if len(exact or starts) != 1 or (not exact and part.lower() in _WORDS):
            return text.strip()
        chosen.append((exact or starts)[0])
    return ", ".join(dict.fromkeys(chosen))


def counted(n: int, what: str) -> str:
    """A number of things: 1 line, 2 lines."""
    return f"{n} {what}{'s' * (n != 1)}"


def spent(rows: Sequence[Usage]) -> str:
    """Tokens and cost. What is unknown is said to be; a cost of zero is left out."""
    if not rows:
        return ""
    cost = known([row.cost for row in rows], _text.money)
    cost = "unknown cost" if cost == "unknown" else "" if cost == _text.money(0) else cost
    return " · ".join(
        filter(None, [f"{known([row.total for row in rows], _text.count)} tokens", cost, uncounted(rows)])
    )


def status_row(
    status: str, model: str, rows: Sequence[Usage], left: float | None = None, *, single: bool = False
) -> str:
    """The end of a run: how it ended, the model, the requests, the tokens and the cost. `single`: not in a chat."""
    says = status.replace("_", " ")
    if status == "aborted":
        says = f"stopped · {'pyptr.last() has the session' if single else 'the session is kept'}"
    parts = [says, model, counted(len(rows), "request") if rows else "", spent(rows)]
    if left is not None:
        parts.append(f"{left:.0%} context left")
    return safe(" · ".join(filter(None, parts)))


def known(values: Sequence[float | None], write: Callable[[Any], str]) -> str:
    """The sum of what is known: "at least 1.2k" when a part is not, "unknown" when nothing is."""
    total = sum(x for x in values if x is not None)
    if None not in values:
        return write(total)
    return f"at least {write(total)}" if total else write(None)


def uncounted(rows: Sequence[Usage]) -> str:
    """How many requests a sum leaves out."""
    missing = sum(row.total is None for row in rows)
    return f"{counted(missing, 'request')} not counted" if 0 < missing < len(rows) else ""


def clock(seconds: float) -> str:
    """A running time: 4s, 1m 05s."""
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes}m {rest:02d}s" if minutes else f"{rest}s"


def elapsed(seconds: float) -> str:
    """How long something took: 3.1 s, 1m 05s."""
    return f"{seconds:.1f} s" if seconds < 59.95 else clock(round(seconds))
