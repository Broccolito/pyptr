"""Secrets: which values are known, how they are taken out of text, and what child processes may see."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import threading
import warnings
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ._errors import ConfigError

MIN_CHARS = 8  # shorter values would hit ordinary words
HOLD_MAX = 4096
LATE_TEXT = (
    "The value of {0} is already in session {1}: its model has seen it, and it may be in the recording. Replace that "
    "key, and run pyptr.scrub(write=True) to clean the files."
)

_SECRET_NAME = re.compile(
    r"API_?KEY|ACCESS_?KEY|SECRET|TOKEN(?!IZ)|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|PRIVATE_?KEY|COOKIE|(^|_)PAT$|(^|_)KEY$",
    re.IGNORECASE,
)
_PLAIN_SUFFIX = re.compile(
    r"(_(FILE|PATH|DIR|HOME|URL|URI|HOST|PORT|USER|USERNAME|MODEL|REGION|LEVEL|SOCK)|(?<!KEY)_ID)$", re.IGNORECASE
)
_PROXY_PASSWORD = re.compile(r"://[^/\s:@]*:([^/\s@]+)@")


def _after(chars: str) -> str:
    """Not after one of these characters, unless it ends an escaped line break or tab, as in JSON text."""
    return rf"(?:(?<![{chars}])|(?<=\\[nrt]))"


_WORD = _after("A-Za-z0-9_")
_SLUG = _after("A-Za-z0-9_-")

_PEM_HEAD = r"-----BEGIN[ A-Z0-9_-]{0,100}PRIVATE KEY(?: BLOCK)?-----"
_PEM_TAIL = r"-----END[ A-Z0-9_-]{0,100}PRIVATE KEY(?: BLOCK)?-----"
_PEM_BODY = r"[^-]*(?:-(?!-)[^-]*)*"
_TOKEN = "".join(map(chr, range(33, 127)))  # the characters keys are made of

Replacement = str | Callable[[re.Match[str]], str]


def _named(match: re.Match[str]) -> str:
    name, separator, quoted = match.group(1, 2, 3)
    return f"{name}{separator}{quoted}[secret:{name}]" if is_secret_name(name) else match.group()


# name, texts of which one must be present (a cheap test that spares most regex work), pattern, replacement
_RULES: tuple[tuple[str, tuple[str, ...], re.Pattern[str], Replacement], ...] = tuple(
    (name, probes, re.compile(pattern), replacement or f"[secret:{name}]")
    for name, probes, pattern, replacement in (
        (
            "private-key",
            ("PRIVATE KEY",),
            _PEM_HEAD  # to its end, or as far as it goes when the text was cut
            + rf"(?:{_PEM_BODY}{_PEM_TAIL}|(?:\s|\\[nr]|[A-Z][A-Za-z-]+: [^\n\\]*(?:\\r)?(?:\n|\\n))*[A-Za-z0-9+/=]{{40,}}(?:[A-Za-z0-9+/=\s]|\\[nr])*)",
            None,
        ),
        ("anthropic-key", ("sk-ant-",), _SLUG + r"sk-ant-[a-z]{2,8}[0-9]{2}-[A-Za-z0-9_-]{16,}", None),
        ("api-key", ("sk-",), _SLUG + r"sk-(?:proj-|svcacct-|admin-|or-v1-)?[A-Za-z0-9_-]{20,}", None),
        ("google-api-key", ("AIza",), _SLUG + r"AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])", None),
        (
            "github-token",
            ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"),
            _WORD + r"(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})",
            None,
        ),
        (
            "slack-token",
            ("xox", "xapp-"),
            _after("A-Za-z0-9") + r"(?:xox[abpers]-[A-Za-z0-9-]{10,}|xapp-[0-9]-[A-Za-z0-9-]{10,})",
            None,
        ),
        ("hf-token", ("hf_",), _WORD + r"hf_[A-Za-z0-9]{30,}", None),
        ("aws-access-key", ("AKIA", "ASIA"), r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z2-7]{16}(?![A-Z0-9])", None),
        (
            "jwt",
            ("eyJ",),
            _SLUG + r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*",
            None,
        ),
        (
            "auth-header",
            ("earer", "EARER", "Basic", "BASIC"),
            r"(" + _WORD + r"(?:[Bb]earer|BEARER|Basic|BASIC)[ \t]+)(?:(?=[A-Za-z._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{16,}"
            r"|[A-Za-z0-9._~+/=-]+\[secret:[^\]]+\][A-Za-z0-9._~+/=-]*|\[secret:[^\]]+\][A-Za-z0-9._~+/=-]+)",
            r"\1[secret:auth-header]",
        ),
        (
            "url-password",
            ("://",),
            r"(" + _WORD + r"[A-Za-z][A-Za-z0-9+.-]{0,30}://[^/\s:@\[]*:)[^/\s@\[]{3,}(@)",
            r"\1[secret:url-password]\2",
        ),
        (
            "named-secret",
            ("KEY", "SECRET", "TOKEN", "PASS", "CREDENTIAL"),
            _WORD + r"([A-Z][A-Z0-9_]{0,60}(?:API_?KEY|ACCESS_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASSPHRASE"
            r"|CREDENTIALS?|PRIVATE_?KEY)[A-Z0-9_]{0,60}|(?:API_?KEY|ACCESS_?KEY|SECRET|TOKEN|PASSWORD|PASSWD"
            r"|PASSPHRASE|CREDENTIALS?|PRIVATE_?KEY)[A-Z0-9_]{0,60})([ \t]*[=:][ \t]*|[ \t]{2,})([\"']?)"
            r"(?=[A-Za-z._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{12,}",
            _named,
        ),
    )
)


# ---------------------------------------------------------------- known values

_lock = threading.Lock()
_known: dict[str, str] = {}  # value -> name
_forms: dict[str, str] = {}  # every spelling of a known value -> name


@lru_cache(maxsize=4096)
def is_secret_name(name: str) -> bool:
    """Whether a variable with this name usually holds a secret: `OPENAI_API_KEY` does, `TOKEN_FILE` does not."""
    return bool(_SECRET_NAME.search(name)) and not _PLAIN_SUFFIX.search(name)


def _is_limit(name: str, value: str) -> bool:
    """Whether a variable is a number of tokens, such as MAX_TOKENS, and no secret."""
    return "TOKEN" in name.upper() and value.isdigit()


def register_secret(name: str, value: str) -> None:
    """Have `redact()` replace this value, and its encoded spellings, from now on. Values under 8 characters are not."""
    global _forms
    value = value.strip()
    if len(value) < MIN_CHARS or value in _known:
        return
    marker = re.sub(r"[^A-Za-z0-9_.:-]", "_", name)
    spellings = _spellings(value)
    with _lock:
        _known[value] = marker
        _forms = dict.fromkeys(spellings, marker) | _forms
    store = sys.modules.get("pyptr._store")
    for session in list(store.live.values()) if store else ():
        blocks = [block for message in list(session.messages) for block in message.content]
        said = [str(getattr(block, "text", "") or getattr(block, "args", "")) for block in blocks]
        if any(form in text for text in said for form in spellings):
            warnings.warn(LATE_TEXT.format(marker, session.id), stacklevel=2)


def _spellings(value: str) -> set[str]:
    raw = value.encode("utf-8", "surrogateescape")
    forms = {
        value,
        value.replace("\r\n", "\n"),
        quote(raw),
        quote(raw, safe=""),
        json.dumps(value)[1:-1],
        repr(value)[1:-1],
    }
    if len(raw) >= 12:
        for shift in range(3):  # the text of a value inside base64 depends on its offset modulo 3
            coded = base64.b64encode(b"\0" * shift + raw).decode()
            coded = coded[(8 * shift + 5) // 6 : 8 * (shift + len(raw)) // 6]
            forms |= {coded, coded.replace("+", "-").replace("/", "_")}
    return forms


def _scan_environment() -> None:
    """Register secrets of the environment, also those that code has just put there."""
    for name in os.environ:
        if name.upper().endswith("_PROXY"):
            if found := _PROXY_PASSWORD.search(os.environ.get(name, "")):
                register_secret(name, found[1])
        elif is_secret_name(name) and not _is_limit(name, value := os.environ.get(name, "")):
            register_secret(name, value)


# ---------------------------------------------------------------- text


def _replace(text: str, found: Counter[str] | None = None) -> str:
    """Replace known values, then what looks like a key. `found` collects the names."""
    forms = _forms
    hits = sorted((form for form in forms if form in text), key=len, reverse=True)
    if hits:
        markers = {f"[secret:{name}]": name for name in (*forms.values(), *(rule[0] for rule in _RULES))}

        def known(match: re.Match[str]) -> str:
            if match.group() in markers:  # written by an earlier pass
                return match.group()
            name = forms[match.group()]
            if found is not None:
                found[name] += 1
            return f"[secret:{name}]"

        text = re.sub("|".join(map(re.escape, (*markers, *hits))), known, text)
    for name, probes, pattern, replacement in _RULES:
        if any(probe in text for probe in probes):
            changed = pattern.sub(replacement, text)
            if found is not None and changed != text:
                found[name] += max(1, changed.count("[secret:") - text.count("[secret:"))
            text = changed
    return text


def redact[T](x: T) -> T:
    """Take secrets out of a text, or out of all texts in lists, tuples and dicts.

    Known values (registered ones and those of secret-looking environment variables, also URL-, JSON- or
    base64-encoded) and strings that look like keys become `[secret:NAME]`.

    Args:
        x: A text, or a container of texts. Other values stay as they are.

    Returns:
        The same without the secrets; a container is copied.

    Examples:
        >>> redact("Authorization: Bearer abcdef0123456789abcdef")
        'Authorization: Bearer [secret:auth-header]'
    """
    if isinstance(x, str) and not x:
        return x
    _scan_environment()
    return _each(x)


def _each(x: Any) -> Any:
    if isinstance(x, str):
        return _replace(x)
    if isinstance(x, dict):
        return {_each(key): _each(value) for key, value in x.items()}
    if isinstance(x, tuple) and hasattr(x, "_fields"):
        return type(x)(*map(_each, x))
    return next((kind(map(_each, x)) for kind in (list, tuple, set, frozenset) if isinstance(x, kind)), x)


# Before a value, the words that make it a secret: "Bearer ", "API_KEY = ".
_LEAD = re.compile(_WORD + r"(?:[Bb]earer|BEARER|Basic|BASIC|[A-Z][A-Z0-9_]{0,130}[ \t]*[=:]?)[ \t]+\Z")
_OPEN_PEM = re.compile(rf"-----BEGIN[ A-Z0-9_-]{{0,100}}\Z|{_PEM_HEAD}{_PEM_BODY}(?:--[ A-Z0-9_-]{{0,120}})?\Z")
_PEM_END = re.compile(_PEM_TAIL)
_NOT_TOKEN = re.compile(r"[^!-~]")


class Redactor:
    """Redacts a text that arrives in pieces. What could be the start of a secret waits for the next piece.

    A stretch of more than 4096 characters that cannot be decided is shown as `[...]`.
    """

    def __init__(self) -> None:
        self._held = ""
        self._skip_to: re.Pattern[str] | None = None  # set while an undecidable stretch is left out

    def feed(self, chunk: str) -> str:
        """Add a piece and return the text that is safe to show."""
        _scan_environment()
        self._held += chunk
        if self._skip_to is not None:
            end = self._skip_to.search(self._held)
            if end is None:
                self._held = self._held[-200:]
                return ""
            self._held = self._held[end.start() if self._skip_to is _NOT_TOKEN else end.end() :]
            self._skip_to = None
        cut = self._cut()
        ready, self._held = _replace(self._held[:cut]), self._held[cut:]
        if len(self._held) > HOLD_MAX:
            self._skip_to = _PEM_END if self._held.startswith("-----BEGIN") else _NOT_TOKEN
            self._held = ""
            ready += "[...]"
        return ready

    def flush(self) -> str:
        """Return the rest at the end of the text. The start of a known secret stays out."""
        text, self._held = self._held, ""
        if self._skip_to is not None:
            self._skip_to = None
            return ""
        starts = [(at, name) for form, name in _forms.items() if (at := _start_of(form, text)) <= len(text) - MIN_CHARS]
        if starts:
            at, name = min(starts)
            return _replace(text[:at]) + f"[secret:{name}]"
        return _replace(text)

    def _cut(self) -> int:
        """Where the text can be split so that no secret lies on both sides."""
        text, cut = self._held, len(self._held)
        if pem := _OPEN_PEM.search(text):
            cut = pem.start()
        for form in _forms:
            if _NOT_TOKEN.search(form):  # others lie inside one run of token characters
                cut = min(cut, _start_of(form, text))
        spans = [
            (at.start(), at.end()) for form in _forms if form in text for at in re.finditer(re.escape(form), text)
        ] + [
            at.span()
            for _, probes, pattern, _ in _RULES
            if any(probe in text for probe in probes)
            for at in pattern.finditer(text)
        ]
        while True:
            cut = len(text[:cut].rstrip(_TOKEN))
            if lead := _LEAD.search(text, max(0, cut - 200), cut):
                cut = lead.start()
            inside = [start for start, end in spans if start < cut < end]
            if not inside:
                return cut
            cut = min(inside)


def _start_of(form: str, text: str) -> int:
    """Where an unfinished `form` begins at the end of `text`; the length of `text` when there is none."""
    at = text.find(form[0], max(0, len(text) - len(form) + 1))
    while at >= 0:
        if form.startswith(text[at:]):
            return at
        at = text.find(form[0], at + 1)
    return len(text)


# ---------------------------------------------------------------- files and child processes


def scrub(path: str | Path | None = None, *, write: bool = False) -> list[str]:
    """Find secrets that reached a file, such as a session recorded before a key was known.

    Args:
        path: A file, or a folder to search. The default is what pyptr keeps for this project: sessions, caches,
            artifacts and plans. `.git`, binary files and the files where keys belong (`.env`, `auth.json`) are left alone.
        write: Replace what was found by `[secret:NAME]`. The default only reports.

    Returns:
        One line per file and secret, with the number of places. Never a value.

    Raises:
        ConfigError: The path does not exist.

    Examples:
        >>> scrub(".pyptr/sessions", write=True)
        ['.pyptr/sessions/20260102T090000_ab12.jsonl: OPENAI_API_KEY (2)']

        As a check before a commit, which fails when something is found:

        >>> sys.exit("\\n".join(pyptr.scrub()) or None)
    """
    from . import _auth
    from ._config import project_dir, sessions_dir, write_file

    if path is None:
        kept = (
            [folder / name for name in ("sessions", "cache", "artifacts", "plans")] if (folder := project_dir()) else []
        )
        places = dict.fromkeys([*kept, sessions_dir(create=False)])
        return [line for place in places if place.exists() for line in scrub(place, write=write)]
    top = Path(path).expanduser()
    if not top.exists():
        raise ConfigError(f"{top} does not exist.")
    _scan_environment()
    _auth.known()
    lines = []
    for file in [top] if top.is_file() else sorted(top.rglob("*")):
        inside = file.relative_to(top).parts
        name = file.name
        if ".git" in inside or name == "auth.json" or name.startswith(".env") or name.endswith(".env"):
            continue
        if (inside and file.is_symlink()) or not file.is_file():
            continue
        try:
            text = file.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        found: Counter[str] = Counter()
        clean = _replace(text, found)
        if clean == text:
            continue
        lines += [f"{file}: {secret} ({n})" for secret, n in sorted(found.items())]
        if write:
            write_file(file, clean)
    return lines


_CHILD_SETTINGS = {
    "NO_COLOR": "1",
    "TERM": "dumb",
    "PAGER": "cat",
    "GIT_PAGER": "cat",
    "GIT_TERMINAL_PROMPT": "0",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUNBUFFERED": "1",
}


def child_env(extra: Mapping[str, str] | None = None, *, keep: Iterable[str] = ()) -> dict[str, str]:
    """The environment for a child process: this one without variables that are or contain a secret.

    Proxy variables stay, since the child has no network without them. `keep` names variables to pass on
    anyway; `extra` is added last, unchecked.
    """
    _scan_environment()
    kept = {"PATH", *keep}
    env = {
        name: value
        for name, value in os.environ.items()
        if name in kept
        or name.upper().endswith("_PROXY")
        or not (
            name == "PYTHONSTARTUP" or (is_secret_name(name) and not _is_limit(name, value)) or _replace(value) != value
        )
    }
    return env | _CHILD_SETTINGS | dict(extra or {})
