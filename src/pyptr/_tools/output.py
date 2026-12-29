"""Long output: a shortened view for the model, and the full text kept under an id."""

from __future__ import annotations

import hashlib
import re
import time
from contextlib import suppress
from pathlib import Path

from pyptr import _config, _redact, _text

KEEP = 20  # full texts held in memory
SPILL_DAYS = 7

_store: dict[str, str] = {}
_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b\n]*(?:\x07|\x1b\\)?|[ -/]*[0-~])")


def clean(text: str) -> str:
    """Terminal output as it would look: no colour codes, and only the last state of a progress bar."""
    if "\x1b" in text:
        text = _ESCAPES.sub("", text)
    if "\r" in text:
        lines = text.replace("\r\n", "\n").split("\n")
        text = "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in lines)
    return text


def cap(text: str, budget: int) -> str:
    """Shorten text to a token budget, keeping its start and end.

    The full text stays available through `out`: in memory for the last 20 texts, and with secrets
    removed in a file that is kept for a week.

    Args:
        text: Any text.
        budget: Tokens to keep, about.

    Returns:
        The text itself when it fits, else its first 40% and last 60% and a line that names the id.

    Examples:
        >>> cap("short", 100)
        'short'
    """
    kept, cut = _text.middle(text, budget)
    if not cut:
        return text
    raw = text.encode("utf-8", "replace")
    id = "o" + hashlib.blake2b(raw, digest_size=4).hexdigest()
    _store.pop(id, None)
    _store[id] = text
    for old in list(_store)[:-KEEP]:
        _store.pop(old, None)
    _spill(id, text)
    lines = text.count("\n") + (not text.endswith("\n"))
    return f'{kept}\n[Output shortened. All {lines} lines: peter.out("{id}")]'


def out(id: str) -> str:
    """The full text behind a shortened output.

    Args:
        id: The id named in the notice of the shortened output.

    Returns:
        The text. From an earlier process, the copy with secrets removed.

    Raises:
        LookupError: Nothing is stored under this id.
    """
    if id in _store:
        return _store[id]
    if re.fullmatch(r"o[0-9a-f]+", id):
        with suppress(OSError):
            return (_folder() / f"{id}.txt").read_bytes().decode()
    raise LookupError(f"There is no stored output with id '{id}'.")


def _folder() -> Path:
    """Beside the recordings, so that a resumed session finds the outputs it names."""
    return _config.sessions_dir() / "output"


def _spill(id: str, text: str) -> None:
    """Write the redacted text to a file, and drop files older than a week. Without a file, memory is enough."""
    from pyptr._gate import trusted

    with trusted(), suppress(OSError):
        folder = _folder()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{id}.txt").write_text(_redact.redact(text), "utf-8", errors="replace", newline="")
        for file in folder.glob("o*.txt"):
            if file.stat().st_mtime < time.time() - SPILL_DAYS * 86400:
                file.unlink()
