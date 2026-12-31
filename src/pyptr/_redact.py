"""Secrets: which values are known, how they are taken out of text, and what child processes may see."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack
from functools import lru_cache, partial
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import _config
from ._errors import ConfigError, warn
from ._lane import fork_safe

MIN_CHARS = 8  # shorter values would hit ordinary words
HOLD_MAX = 4096
LATE_TEXT = (
    "The value of {0} is already in session {1}: its model has seen it, and it may be in the recording. It is taken "
    "out of the conversation before the next request. Replace that key, and run pyptr.scrub(write=True) to clean the "
    "session files and the file of pyptr.record()."
)

_SECRET_NAME = re.compile(
    r"API_?KEY|ACCESS_?KEY|SECRET|TOKEN(?!IZ)|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|PRIVATE_?KEY|COOKIE|AUTHORIZATION$"
    r"|(^|_)(PAT|KEY|PASS|CREDS?)$|_PWD$",
    re.IGNORECASE,
)
_PLAIN_SUFFIX = re.compile(
    r"(_(FILE|PATH|DIR|HOME|URL|URI|HOST|PORT|USER|USERNAME|MODEL|REGION|LEVEL|SOCK)|(?<!KEY)_ID)$", re.IGNORECASE
)
_PROXY_PASSWORD = re.compile(r"://[^/\s:@]*:([^/\s@]+)@")


def _after(chars: str, start: str) -> str:
    """`start`, not after one of these characters, unless they end an escaped line break or tab, as in JSON text.

    The condition stands behind the text it is about, because `re` finds a literal start many times faster.
    """
    return rf"{start}(?:(?<![{chars}]{start})|(?<=\\[nrt]{start}))"


_WORD = "A-Za-z0-9_"
_SLUG = "A-Za-z0-9_-"

_PEM_HEAD = r"-----BEGIN[ A-Z0-9_-]{0,100}PRIVATE KEY(?: BLOCK)?-----"
_PEM_TAIL = r"-----END[ A-Z0-9_-]{0,100}PRIVATE KEY(?: BLOCK)?-----"
_BASE64 = r"(?:[A-Za-z0-9+/]|\\++/)"  # some JSON has a backslash before a slash
_PEM_GAP = r"(?:\s|\\++[nr])"
_PEM_HEADERS = rf"(?:{_PEM_GAP}|[A-Z][A-Za-z-]{{1,40}}: [^\n\\\"]*)*+"
_PEM_LINES = rf"{_BASE64}{{24,}}+={{0,2}}+(?:{_PEM_GAP}++{_BASE64}{{24,}}+={{0,2}}+)*+"  # hardly a word is as long
# one of them that stands among words, without the n of a \n before it, and not from the middle of many backslashes
_PEM_LINE = rf"(?<!\\(?=[nrt\\]))(?=(?:{_BASE64}|=){{40}}){_BASE64}{{38,}}+={{0,2}}+"
_PEM_WORDS = r"(?:[^-]|-(?!----(?:BEGIN|END)))"  # up to the next mark
_PEM_NEXT = rf"(?:{_PEM_WORDS}{{0,400}}?{_PEM_LINE})*+"
_AUTH = "(?:" + _after(_WORD, "[Bb]") + r"(?:earer|(?<=B)(?:EARER|asic|ASIC)))"
_KEY_WORD = r"(?:API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|SECRET|TOKEN|PASS(?:WORD|WD|PHRASE)|CREDENTIAL)"
_KEY_NAME = (
    _after(_WORD, "[A-Z]")
    + r"(?=[A-Z0-9_]*+(?:[ \t]*+[=:]|[ \t]{2}))"  # a separator follows; else sequences and gene names are slow
    + rf"(?:(?<=(?={_KEY_WORD})[A-Z])|[A-Z0-9_]{{0,60}}?{_KEY_WORD})[A-Z0-9_]{{0,70}}"
)
_ALNUM_KEY = "(?=[A-Za-z]*[0-9])[A-Za-z0-9]{20,}"  # with a digit: ordinary names have the same starts
_TOKEN = "".join(map(chr, range(33, 127)))  # the characters keys are made of
_NOT_TOKEN = re.compile(r"[^!-~]")


def _named(match: re.Match[str]) -> str:
    name, separator, quoted = match.group(1, 2, 3)
    return f"{name}{separator}{quoted}[secret:{name}]" if is_secret_name(name) else match.group()


def _private_key(match: re.Match[str]) -> str:
    """The marks and the lines of a key are replaced, words among them stay. Marks without a line are no key."""
    plain, rest = match.groups()
    if rest is None or re.search(_PEM_LINE, rest):
        return re.sub(f"{_PEM_LINE}|{_PEM_TAIL}", "[secret:private-key]", f"[secret:private-key]{rest or ''}")
    return f"[secret:private-key]{rest}" if plain else match.group()


_RULES: tuple[tuple[str, re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = tuple(
    (name, re.compile(pattern), replacement or f"[secret:{name}]")
    for name, pattern, replacement in (
        (
            "private-key",
            rf"{_PEM_HEAD}(?:{_PEM_HEADERS}{_PEM_LINES}(?:{_PEM_GAP}++(?:{_BASE64}|=)++){{0,2}}{_PEM_GAP}*+{_PEM_TAIL}"
            # or as far as it goes when the text was cut, and each line that stands among words
            rf"|((?:{_PEM_HEADERS}(?={_PEM_LINE}){_PEM_LINES}(?:{_PEM_GAP}++{_BASE64}++(?![ \t]*+[\w=(:]))?+)?+)"
            rf"({_PEM_WORDS}*+{_PEM_TAIL}|{_PEM_NEXT}))",
            _private_key,
        ),
        ("anthropic-key", _after(_SLUG, "sk-ant-") + r"[a-z]{2,8}[0-9]{2}-[A-Za-z0-9_-]{16,}", None),
        (
            "api-key",
            _after(_SLUG, "sk-") + r"(?=[A-Za-z_-]*[0-9])(?:proj-|svcacct-|admin-|or-v1-)?[A-Za-z0-9_-]{20,}",
            None,
        ),
        ("api-key", _after(_SLUG, "gsk_") + _ALNUM_KEY, None),  # Groq
        ("api-key", _after(_SLUG, "xai-") + _ALNUM_KEY, None),
        ("api-key", _after(_SLUG, "csk-") + _ALNUM_KEY, None),  # Cerebras
        ("api-key", _after(_SLUG, "fw_") + _ALNUM_KEY, None),  # Fireworks
        ("api-key", _after(_SLUG, "vck_") + _ALNUM_KEY, None),  # Vercel
        ("api-key", _after(_SLUG, "tgp_v1_") + r"[A-Za-z0-9_-]{30,}", None),  # Together
        ("google-api-key", _after(_SLUG, "AIza") + r"[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])", None),
        ("github-token", _after(_WORD, "gh") + r"[pousr]_[A-Za-z0-9]{36,}", None),
        ("github-token", _after(_WORD, "github_pat_") + r"[A-Za-z0-9_]{22,}", None),
        ("slack-token", _after("A-Za-z0-9", "xapp-") + r"[0-9]-[A-Za-z0-9-]{10,}", None),
        ("slack-token", _after("A-Za-z0-9", "xox") + r"[abpers]-[A-Za-z0-9-]{10,}", None),
        ("hf-token", _after(_WORD, "hf_") + r"[A-Za-z0-9]{30,}", None),
        ("aws-access-key", r"A[KS]IA(?<![A-Z0-9]....)[A-Z2-7]{16}(?![A-Z0-9])", None),
        ("jwt", _after(_SLUG, "eyJ") + r"[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*", None),
        (
            "auth-header",
            rf"({_AUTH}[ \t]+)(?:(?=[A-Za-z._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{{16,}}"
            r"|[A-Za-z0-9._~+/=-]+\[secret:[^\]]+\][A-Za-z0-9._~+/=-]*|\[secret:[^\]]+\][A-Za-z0-9._~+/=-]+)",
            r"\1[secret:auth-header]",
        ),
        (
            "url-password",
            # digits before one of these marks are a port, or a time
            r"""(://(?<=[A-Za-z0-9+.-]://)[^/\s:@\["']*:)(?!\d{1,5}["',;:|?])[^/\s@\["']{3,}(@)""",
            r"\1[secret:url-password]\2",
        ),
        (
            "named-secret",
            rf"({_KEY_NAME})([ \t]*[=:][ \t]*|[ \t]{{2,}})([\"']?)"
            r"(?=[A-Za-z._~+/=-]{0,200}[0-9])[A-Za-z0-9._~+/=-]{12,}",  # without the limit, many names take minutes
            _named,
        ),
    )
)


# ---------------------------------------------------------------- known values

_lock = fork_safe(threading.Lock())
_known: set[str] = set()  # values
_forms: dict[str, str] = {}  # every spelling of a known value -> name
_spaced: list[str] = []  # the spellings that are no single run of token characters
_stamp: tuple[int, int] | None = None  # of the file with the stored keys, when it was last read


@lru_cache(maxsize=4096)
def is_secret_name(name: str) -> bool:
    """Whether a variable with this name usually holds a secret: `OPENAI_API_KEY` does, `TOKEN_FILE` does not."""
    name = name.replace("-", "_")
    return bool(_SECRET_NAME.search(name)) and not _PLAIN_SUFFIX.search(name)


def secret_text(name: str, value: object) -> bool:
    """Whether a value is a text under a name that usually holds a secret."""
    return issubclass(type(value), str | bytes) and is_secret_name(name)  # isinstance() would ask the object


def _is_limit(name: str, value: str) -> bool:
    """Whether a variable is a number of tokens, such as MAX_TOKENS, and no secret."""
    return "TOKEN" in name.upper() and value.isdigit()


def register_secret(name: str, value: str) -> None:
    """Have `redact()` replace this value, and its encoded spellings, from now on. Values under 8 characters are not."""
    global _forms, _spaced
    value = value.strip()
    if len(value) < MIN_CHARS or value in _known:
        return
    marker = re.sub(r"[^A-Za-z0-9_.:-]", "_", name)
    spellings = _spellings(value)
    with _lock:
        _known.add(value)
        _forms = dict.fromkeys(spellings, marker) | _forms
        _spaced = [form for form in _forms if _NOT_TOKEN.search(form)]
    store = sys.modules.get("pyptr._store")
    for session in list(store.live.values()) if store else ():
        blocks = [block for message in list(session.messages) for block in message.content]
        said = [str(getattr(block, "text", "") or getattr(block, "args", "")) for block in blocks]
        if any(form in text for text in said for form in spellings):
            warn(LATE_TEXT.format(marker, session.id))


def known_count() -> int:
    """How many values are known; it grows when one is added."""
    _scan_environment()
    return len(_known)


def for_child() -> bytes:
    """The known values, for the standard input of a child process that must redact them too."""
    with _lock:
        return json.dumps({value: _forms[value] for value in _known}).encode()


def from_parent(data: bytes) -> None:
    """Register what the parent process wrote with `for_child()`."""
    for value, name in json.loads(data or b"{}").items():
        register_secret(name, value)


def _spellings(value: str) -> set[str]:
    raw = value.encode("utf-8", "surrogateescape")
    forms = {
        value,
        value.replace("\r\n", "\n"),
        quote(raw),
        quote(raw, safe=""),
        json.dumps(value)[1:-1],
        json.dumps(value, ensure_ascii=False)[1:-1],
        repr(value)[1:-1],
    }
    if len(raw) >= 12:
        for shift in range(3):  # the text of a value inside base64 depends on its offset modulo 3
            coded = base64.b64encode(b"\0" * shift + raw).decode()
            coded = coded[(8 * shift + 5) // 6 : 8 * (shift + len(raw)) // 6]
            forms |= {coded, coded.replace("+", "-").replace("/", "_")}
    return forms


def _scan_environment() -> None:
    """Register the secrets of the environment, also those that code has just put there, and stored keys that are new."""
    global _stamp
    for name in os.environ:
        if name.upper().endswith("_PROXY"):
            if found := _PROXY_PASSWORD.search(os.environ.get(name, "")):
                register_secret(name, found[1])
        elif is_secret_name(name) and not _is_limit(name, value := os.environ.get(name, "")):
            register_secret(name, value)
    try:
        about = os.stat(_config.home() / "auth.json")
    except OSError:
        return
    if (stamp := (about.st_mtime_ns, about.st_size)) != _stamp:
        _stamp = stamp  # first: reading the keys comes here again
        from . import _auth

        _auth.known()


# ---------------------------------------------------------------- text


def _replace_known(text: str, found: Counter[str] | None = None, *, more: bool = False) -> str:
    """Replace known values. `more`: the text goes on, so one that could still become a longer value stays."""
    forms = _forms
    hits = sorted((form for form in forms if form in text), key=len, reverse=True)
    if hits:
        end = min(_start_of(form, text) for form in forms) if more else len(text)
        markers = {f"[secret:{name}]" for name in (*forms.values(), *(rule[0] for rule in _RULES))}

        def known(match: re.Match[str]) -> str:
            if match.group() in markers or match.end() > end:  # written by an earlier pass, or not decided
                return match.group()
            name = forms[match.group()]
            if found is not None:
                found[name] += 1
            return f"[secret:{name}]"

        text = re.sub("|".join(map(re.escape, (*markers, *hits))), known, text)
    return text


def _replace(text: str, found: Counter[str] | None = None) -> str:
    """Replace known values, then what looks like a key. `found` collects the names."""
    text = _replace_known(text, found)
    for name, pattern, replacement in _RULES:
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
        x: A text, or a container of texts. Other values stay as they are, and a container inside itself becomes
            `[...]`.

    Returns:
        The same without the secrets; a container is copied.

    Examples:
        >>> pyptr.redact("Authorization: Bearer abcdef0123456789abcdef")
        'Authorization: Bearer [secret:auth-header]'
    """
    _scan_environment()
    return _each(x)


def _each(x: Any, around: tuple[int, ...] = ()) -> Any:
    """`x` without secrets. `around` holds the ids of the containers it lies in."""
    if isinstance(x, str):
        return _replace(x)
    if not isinstance(x, dict | list | tuple | set | frozenset):
        return x
    if id(x) in around:
        return "[...]"
    each = partial(_each, around=(*around, id(x)))
    if isinstance(x, dict):
        return {each(key): each(value) for key, value in x.items()}
    if isinstance(x, tuple) and hasattr(x, "_fields"):
        return type(x)(*map(each, x))
    return next(kind(map(each, x)) for kind in (list, tuple, set, frozenset) if isinstance(x, kind))


# Before a value, the words that make it a secret: "Bearer ", "API_KEY = ".
_LEAD = re.compile(rf"(?:{_AUTH}|{_after(_WORD, '[A-Z]')}[A-Z0-9_]{{0,150}}[ \t]*[=:]?)[ \t]+\Z")
_OPEN_PEM = re.compile(
    rf"-----BEGIN[ A-Z0-9_-]{{0,100}}\Z|{_PEM_HEAD}(?! (?:[a-z]+ ){{4}}){_PEM_NEXT}{_PEM_WORDS}{{0,400}}+"
    r"(?:-----END[ A-Z0-9_-]{0,100})?\Z"
)
_PEM_END = re.compile(_PEM_TAIL)
# An address whose password may not be complete. The limit is for text without spaces, which would never be shown.
_OPEN_URL = re.compile(r"""://[^/\s@\["']{0,200}\Z""")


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
        self._held = _replace_known(self._held, more=True)  # what follows one is then the start of a word
        cut = self._cut()
        ready, self._held = _replace(self._held[:cut]), self._held[cut:]
        if len(self._held) > HOLD_MAX:
            self._skip_to = _PEM_END if _OPEN_PEM.search(self._held) else _NOT_TOKEN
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
            return _replace(f"{text[:at]}[secret:{name}]")
        return _replace(text)

    def _cut(self) -> int:
        """Where the text can be split so that no secret lies on both sides."""
        text, cut = self._held, len(self._held)
        for pattern in (_OPEN_PEM, _OPEN_URL):
            if found := pattern.search(text):
                cut = min(cut, found.start())
        for form in _spaced:  # others lie inside one run of token characters
            cut = min(cut, _start_of(form, text))
        patterns = [re.compile(re.escape(form)) for form in _forms if form in text] + [rule[1] for rule in _RULES]
        spans = [at.span() for pattern in patterns for at in pattern.finditer(text)]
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

_STRING = r'"[^"\\]*+(?:\\.[^"\\]*+)*+"'
_JSON_STRINGS = re.compile(rf"(\[\s*+){_STRING}(?:(\s*+,\s*+){_STRING})*+(\s*+\])|{_STRING}")  # a list of them, or one


def _clean_file(text: str, found: Counter[str], *, lines: bool) -> str:
    """The text of a file without secrets. In JSON only the strings change, each by itself, so that it stays JSON.

    `lines`: the file holds one JSON value in each line.
    """
    try:
        value = json.loads(text.removeprefix("\ufeff"))
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict | list):  # also a text that is only a number, which can be a secret
        if not lines:
            return _replace(text, found)
        return "".join(_clean_file(line, found, lines=False) for line in _lines(text))

    def each(match: re.Match[str]) -> str:
        texts = json.loads(match.group())
        if isinstance(texts, str):
            clean = _replace(texts, found)
            return match.group() if clean == texts else _json(clean)
        whole = "".join(texts)
        split = next((split for split in (_lines, _rows) if split(whole) == texts), None)
        if split is None:
            return re.sub(_STRING, each, match.group())
        clean = _replace(whole, found)  # a text as a notebook keeps it: a key can go over several lines
        if clean == whole:
            return match.group()
        return match[1] + (match[2] or ", ").join(map(_json, split(clean))) + match[3]

    return _JSON_STRINGS.sub(each, text)


def _lines(text: str) -> list[str]:
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def _rows(text: str) -> list[str]:
    return text.splitlines(keepends=True)  # also at \r, \f and others, as nbformat does


def _json(text: str) -> str:
    return json.dumps(text, ensure_ascii=False).encode("utf-8", "backslashreplace").decode()


def _cleaned(file: Path) -> tuple[str, Counter[str]] | None:
    """A file's text without secrets, and their names. None when it holds none, or no text."""
    try:
        text = file.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    found: Counter[str] = Counter()
    clean = _clean_file(text, found, lines=file.suffix == ".jsonl")
    return None if clean == text else (clean, found)


def _exists(path: Path) -> bool:
    """Whether there is such a path. One that cannot be read is an error: no answer would say that it holds no secret."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        pass
    if not os.access(path, os.R_OK):
        raise ConfigError(f"{path} cannot be read.")
    return True


def scrub(path: str | Path | None = None, *, write: bool = False) -> list[str]:
    """Find secrets that reached a file, such as a session recorded before a key was known.

    Args:
        path: A file, or a folder to search. The default is what pyptr keeps for this project: sessions, caches,
            artifacts and plans, and the file of `record()` that is in use. Earlier recordings, exported scripts and
            the two files in the home folder (`history` and `cache/wire.jsonl`) are searched only when you pass their
            path. `.git`, binary files, files inside a folder that cannot be read and the files where keys belong
            (`.env`, `auth.json`) are left alone.
        write: Replace what was found by `[secret:NAME]`. The default only reports. The copies for undo in
            `sessions/undo` are your own files and stay as they are: remove that folder, and with it the undo, before
            you share the sessions.

    Returns:
        One line per file and secret, with the number of places. Never a value.

    Raises:
        ConfigError: The path does not exist or cannot be read.

    Examples:
        >>> pyptr.scrub(".pyptr/sessions", write=True)
        ['.pyptr/sessions/20260102T090000_ab12.jsonl: OPENAI_API_KEY (2)']

        As a check before a commit, which fails when something is found:

        >>> sys.exit("\\n".join(pyptr.scrub()) or None)
    """
    from . import _auth, _gate, _notebook

    if path is None:
        folder = _config.project_dir()
        kept = [folder / name for name in ("sessions", "cache", "artifacts", "plans")] if folder else []
        bound = _notebook.bound()
        places = dict.fromkeys([*kept, _config.sessions_dir(create=False), *([bound] if bound else [])])
        told = (line for place in places if _exists(place) for line in scrub(place, write=write))
        return list(dict.fromkeys(told))  # the recording may lie in one of the folders
    top = Path(path).expanduser()
    if not _exists(top):
        raise ConfigError(f"{top} does not exist.")
    _scan_environment()
    _auth.known(keyring=True)
    copies = _config.sessions_dir(create=False).resolve() / "undo"  # in the home directory a temporary folder
    lines = []
    for file in [top] if top.is_file() else sorted(top.rglob("*")):
        inside = file.relative_to(top).parts
        name = file.name
        if ".git" in inside or name == "auth.json" or name.startswith(".env") or name.endswith(".env"):
            continue
        if (inside and os.path.islink(file)) or not os.path.isfile(file):
            continue
        found = _cleaned(file)
        real = file.resolve()  # a rewind puts the undo copies back
        undo = ("sessions", "undo") in pairwise(real.parts) or real.is_relative_to(copies)
        if found and write and not undo:
            with ExitStack() as held:  # a session that adds to the file waits, and what it wrote until now is kept
                with _gate.trusted():  # the lock lies in the home folder, which agent code must not write to
                    held.enter_context(_notebook._alone(file))
                if found := _cleaned(file):
                    _config.write_file(file, found[0])
        if found:
            note = " (an undo copy of your file, left as it is)" if undo else ""
            lines += [f"{file}: {secret} ({n}){note}" for secret, n in sorted(found[1].items())]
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
