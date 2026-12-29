"""Search files: a walk that honours .gitignore, grep, find and ls."""

from __future__ import annotations

import os
import re
import signal
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple

from pyptr import _config, _gate
from pyptr._tools.files import MAX_BYTES, decode, resolve, visible

MAX_LINE = 500  # characters of a matched line that are shown
MAX_FILE = 20 << 20  # larger files are not searched
FILE_SECONDS = 2.0  # time for the matches of one file
TOTAL_SECONDS = 30.0

PRUNED = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".ipynb_checkpoints", ".quarto"}
PRUNED |= {".mypy_cache", ".ruff_cache", ".pytest_cache", ".tox", ".nox", ".Rproj.user"}
IGNORE_FILES = (".gitignore", ".ignore", ".pyptrignore")  # later ones win
_CASE = re.IGNORECASE if sys.platform in ("win32", "darwin") else 0  # as the file system compares names


# ---------------------------------------------------------------- globs and ignore rules


def _translate(glob: str, *, braces: bool = True) -> str:
    """A glob as a regular expression: `*` and `?` stay inside a folder, `**` crosses folders."""
    out = []
    depth = i = 0
    while i < len(glob):
        c = glob[i]
        i += 1
        if c == "*":
            stars = i - 1
            while glob[i : i + 1] == "*":
                i += 1
            whole = i - stars > 1 and glob[stars - 1 : stars] in ("", "/") and glob[i : i + 1] in ("", "/")
            if whole and i < len(glob):
                out.append("(?:[^/]*/)*")
                i += 1
            else:
                out.append(".+" if whole else "[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[" and (end := glob.find("]", i + 1 + (glob[i : i + 1] in ("!", "^")))) > 0:
            negated = glob[i] in "!^"
            members = re.sub(r"([\[&~|])", r"\\\1", glob[i + negated : end])
            out.append(f"(?!/)[{'^' if negated else ''}{members}]")
            i = end + 1
        elif c == "\\" and i < len(glob):
            out.append(re.escape(glob[i]))
            i += 1
        elif braces and c == "{" and "}" in glob[i:]:
            out.append("(?:")
            depth += 1
        elif depth and c in ",}":
            out.append("|" if c == "," else ")")
            depth -= c == "}"
        else:
            out.append(re.escape(c))
    return "".join(out)


def _glob(glob: str, flags: int = 0) -> re.Pattern[str]:
    """Match a path relative to the search folder. Without `/` a glob is for the name, at any depth."""
    rooted = glob.startswith("/")
    body = _translate(glob.removeprefix("./").lstrip("/"))
    try:
        return re.compile(("" if rooted else "(?:.*/)?") + body, flags | re.DOTALL)
    except re.error:
        raise ValueError(f"`glob` is not a valid glob: {glob}.") from None


class _Ignore:
    """The rules of one ignore file. Later rules win, so they are kept last first."""

    def __init__(self, file: str, folder: str) -> None:
        self.folder = folder  # absolute, with a final slash
        self.rules: list[tuple[bool, re.Pattern[str]]] = []
        try:
            with open(file, encoding="utf-8-sig", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            return
        groups: list[tuple[bool, list[str]]] = []  # neighbours of one kind are one expression
        for line in reversed(lines):
            if line.startswith("#"):
                continue
            line = re.sub(r"(?<!\\) +$", "", line)
            again = line.startswith("!")  # include again
            line = line[again:]
            if not line.strip("/"):
                continue
            name = line.rstrip("/")
            rule = ("" if "/" in name else "(?:.*/)?") + _translate(name.removeprefix("/"), braces=False)
            rule += "/" if line.endswith("/") else "/?"
            try:
                re.compile(rule)
            except re.error:
                continue  # git ignores a rule that can match nothing
            if not groups or groups[-1][0] != again:
                groups.append((again, []))
            groups[-1][1].append(rule)
        self.rules = [(again, re.compile("|".join(rules), _CASE | re.DOTALL)) for again, rules in groups]

    @property
    def hides_folder(self) -> bool:
        """A lone `*`: how tools such as uv, and pyptr, keep a folder of their own out of git."""
        return len(self.rules) == 1 and not self.rules[0][0] and self.rules[0][1].fullmatch("\0") is not None


def _ignored(ignores: list[_Ignore], path: str) -> bool:
    """Whether the deepest rule that matches an absolute path ignores it. Folders end with a slash."""
    for ignore in reversed(ignores):
        relative = path[len(ignore.folder) :]
        for again, rule in ignore.rules:
            if rule.fullmatch(relative):
                return not again
    return False


def _inherited(root: str) -> list[_Ignore]:
    """The rules of the folders above, up to the git root. None apply when they ignore the root itself,
    so a folder that is named is searched even when git ignores it (as `.pyptr/sessions` is)."""
    folder = root
    above = []
    while not os.path.exists(os.path.join(folder, ".git")):
        parent = os.path.dirname(folder)
        if parent == folder:
            return []
        above.append(folder)
        folder = parent
    top = _slash(folder)
    ignores = [_Ignore(os.path.join(folder, ".git", "info", "exclude"), top)]
    for inner in reversed(above):
        ignores += [_Ignore(os.path.join(folder, name), _slash(folder)) for name in IGNORE_FILES]
        if _ignored(ignores, _slash(inner)):
            return []
        folder = inner
    return ignores


def _slash(folder: str) -> str:
    return folder.replace(os.sep, "/").rstrip("/") + "/"


def _walk(root: str, hidden: bool, unreadable: list[str]) -> Iterator[str]:
    """Files under a folder as relative paths with `/`, in path order. Links to folders are not followed.

    Folders that cannot be read are added to `unreadable`.
    """
    root = os.path.abspath(root)
    base = _slash(root)
    waiting = [("", _inherited(root))]
    while waiting:
        path, ignores = waiting.pop()
        if path and not path.endswith("/"):
            yield path
            continue
        try:
            with os.scandir(base + path) as found:
                entries = list(found)
        except OSError:
            unreadable.append(path)
            continue
        names = {entry.name for entry in entries}
        ignores = ignores + [_Ignore(base + path + name, base + path) for name in IGNORE_FILES if name in names]
        if not path:  # the folder was named, so it is searched
            ignores = [ignore for ignore in ignores if not ignore.hides_folder]
        listed = []
        for entry in entries:
            name = entry.name
            if name in PRUNED or (not hidden and name.startswith(".")):
                continue
            try:
                folder = entry.is_dir(follow_symlinks=False)
                if not folder and not entry.is_file():
                    continue
            except OSError:
                continue
            inner = path + name + "/" * folder
            if not _ignored(ignores, base + inner):
                listed.append(inner)
        listed.sort(key=lambda inner: (inner.lower(), inner), reverse=True)
        waiting += [(inner, ignores) for inner in listed]


def walk(root: Path, *, hidden: bool = False) -> Iterator[Path]:
    """The files under a folder, without what git ignores and without caches and environments.

    Args:
        root: The folder. One that is itself ignored, such as `.pyptr/sessions`, is searched when named.
        hidden: Include names that start with a dot.

    Returns:
        Files in path order. Links to folders are not followed.
    """
    return (Path(root, path) for path in _walk(os.fspath(root), hidden, []))


# ---------------------------------------------------------------- results


class _Lines(list[Any]):
    """A list whose text is what the model sees: one line per item, then the notes."""

    empty = ""

    def __init__(self, items: Any = (), notes: list[str] | None = None) -> None:
        super().__init__(items)
        self.notes = notes or []

    def _lines(self) -> list[str]:
        return [str(item) for item in self]

    def __str__(self) -> str:
        notes = list(self.notes)
        text = visible("\n".join(self._lines())) or self.empty
        raw = text.encode()
        if len(raw) > MAX_BYTES:
            text = raw[:MAX_BYTES].decode("utf-8", "ignore").rpartition("\n")[0]
            notes.append("50.0KB limit reached")
        return f"{text}\n\n[{'. '.join(notes)}]" if notes else text

    __repr__ = __str__


class Match(NamedTuple):
    """One matched line. `line` and `column` count from 1."""

    file: str
    line: int
    column: int
    text: str
    before: tuple[str, ...] = ()
    after: tuple[str, ...] = ()


class Matches(_Lines):
    """What `grep` found: a list of `Match`."""

    empty = "No matches found"

    def _lines(self) -> list[str]:
        files: dict[str, dict[int, tuple[str, int]]] = {}  # file, line: text and column of the match, or 0
        for m in self:
            shown = files.setdefault(m.file, {})
            around = [*zip(range(m.line - len(m.before), m.line), m.before, strict=True)]
            around += enumerate(m.after, m.line + 1)
            for number, text in around:
                shown.setdefault(number, (text, 0))
            shown[m.line] = (m.text, m.column)
        context = any(m.before or m.after for m in self)
        out: list[str] = []
        for file, shown in files.items():
            last = 0
            for number, (text, column) in sorted(shown.items()):
                if context and out and number != last + 1:
                    out.append("--")
                out.append(f"{file}:{number}: {_cut(text, column)}" if column else f"{file}-{number}- {_cut(text, 1)}")
                last = number
        return out


class Files(_Lines):
    """What `find` found: a list of paths that `open` accepts."""

    empty = "No files found matching pattern"


class Listing(_Lines):
    """What `ls` found: a list of names, folders with a final slash."""

    empty = "(empty directory)"


def _cut(text: str, column: int) -> str:
    """A long line around its match."""
    start = max(0, column - 101) if len(text) > MAX_LINE else 0
    end = start + MAX_LINE
    return ("..." if start else "") + text[start:end] + ("... [truncated]" if len(text) > end else "")


# ---------------------------------------------------------------- grep, find, ls


class _TooSlow(Exception):
    """A pattern took too long on one file."""


@contextmanager
def _time_limit(seconds: float) -> Iterator[None]:
    """Raise `_TooSlow` in the body after some time.

    Only a signal can stop a running match, so this works on the main thread of POSIX systems; elsewhere the
    time is checked between lines only. A timer the user has set goes on afterwards.
    """
    previous = signal.getsignal(signal.SIGALRM) if hasattr(signal, "SIGALRM") else None
    if previous is None or threading.current_thread() is not threading.main_thread():
        yield
        return
    active = True

    def stop(*_: Any) -> None:
        if active:
            raise _TooSlow

    begun = time.monotonic()
    signal.signal(signal.SIGALRM, stop)
    left, interval = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        active = False
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if left:
            signal.setitimer(signal.ITIMER_REAL, max(left - (time.monotonic() - begun), 0.001), interval)


def _start(path: str | os.PathLike[str]) -> tuple[str, str]:
    """The absolute search path, and the same as it is shown: as given when `open` finds that."""
    root = resolve(path)
    if not root.exists():
        raise FileNotFoundError(f"Path not found: {root}")
    given = os.path.normpath(os.fspath(path))
    return os.fspath(root), given if os.path.abspath(given) == os.fspath(root) else os.fspath(root)


def _prefix(shown: str) -> str:
    return "" if shown == "." else _slash(shown)


def grep(
    pattern: str,
    path: str | os.PathLike[str] = ".",
    *,
    glob: str | None = None,
    ignore_case: bool = False,
    context: int = 0,
    limit: int = 100,
) -> Matches:
    """Search the lines of files with a regular expression.

    Skips what git ignores, links, binary files, files over 20 MB, and files that hold keys, such as `.env`, unless
    `path` names them or their folder.

    Args:
        pattern: A Python regular expression.
        path: A folder or a file.
        glob: Only files that match, such as `"*.py"`, `"src/**/*.py,!*_test.py"`.
        ignore_case: Ignore upper and lower case.
        context: Lines to keep before and after each match.
        limit: Most matches to return.

    Returns:
        A list of `Match` (file, line, column, text, before, after) that prints as `file:line: text`.

    Raises:
        ValueError: The pattern or the glob is not valid.
        FileNotFoundError: The path does not exist.

    Examples:
        >>> grep(r"def \\w+", "src", glob="*.py")  # doctest: +SKIP
    """
    try:
        search = re.compile(pattern, re.IGNORECASE if ignore_case else 0).search
    except re.error as error:
        raise ValueError(f"regex parse error: {error} (pattern: {pattern})") from None
    # a pattern without special characters is looked for in the whole file first
    literal = "" if ignore_case or re.search(r"[\\^$.|?*+()\[\]{}\n\r]", pattern) else pattern
    globs = [g.strip() for g in re.split(r",(?![^{]*\})", glob or "") if g.strip()]
    wanted = [_glob(g) for g in globs if not g.startswith("!")]
    unwanted = [_glob(g[1:]) for g in globs if g.startswith("!")]
    root, shown = _start(path)
    single = os.path.isfile(root)
    found = Matches()
    large = links = slow = secret = 0
    real = os.path.realpath(root)
    places = _gate._Places(_config.project_root())
    named = single or places.secret(real)  # the gate asked about it
    unreadable: list[str] = []
    end = time.monotonic() + TOTAL_SECONDS
    for file in [root] if single else _walk(root, True, unreadable):
        if time.monotonic() > end:
            found.notes.append(f"stopped after {TOTAL_SECONDS:.0f} s; results may be incomplete")
            break
        if (wanted and not any(g.fullmatch(file) for g in wanted)) or any(g.fullmatch(file) for g in unwanted):
            continue
        full = os.path.join(root, file)
        if not single and os.path.islink(full):  # it could lead to a file outside the folder
            links += 1
            continue
        if not named and places.secret(os.path.join(real, file)):
            secret += 1
            continue
        try:
            with open(full, "rb") as f:
                data = f.read(MAX_FILE + 1)
        except OSError:
            unreadable.append(file)
            continue
        if len(data) > MAX_FILE:
            large += 1
            continue
        decoded = decode(data)
        if decoded is None or literal not in decoded[0]:
            continue
        lines = decoded[0].removesuffix("\n").split("\n")
        name = shown if single else _prefix(shown) + file
        try:
            with _time_limit(FILE_SECONDS):
                _match_lines(search, lines, name, context, limit, found)
        except _TooSlow:
            slow += 1
        if len(found) > limit:
            found.pop()
            found.notes.append(f"{limit} matches limit reached. Use limit={2 * limit} for more, or refine pattern")
            break
    if any(len(m.text) > MAX_LINE for m in found):
        found.notes.append(f"Some lines truncated to {MAX_LINE} chars. Use read tool to see full lines")
    if large:
        found.notes.append(f"{large} file(s) larger than 20MB skipped")
    if secret:
        found.notes.append(f"{secret} file(s) that may hold secrets skipped; name one as the path to search it")
    if links:
        found.notes.append(f"{links} link(s) not followed")
    if unreadable:
        found.notes.append(f"{len(unreadable)} file(s) or folder(s) could not be read")
    if slow:
        found.notes.append(f"The pattern was too expensive on {slow} file(s); results may be incomplete")
    return found


def _match_lines(search: Any, lines: list[str], name: str, context: int, limit: int, found: Matches) -> None:
    """Add the matches of one file, at most one more than the limit."""
    end = time.monotonic() + FILE_SECONDS
    for i, line in enumerate(lines):
        if not i & 255 and time.monotonic() > end:
            raise _TooSlow
        if hit := search(line.removesuffix("\r")):
            before = [visible(x).removesuffix("\r") for x in lines[max(0, i - context) : i]]
            after = [visible(x).removesuffix("\r") for x in lines[i + 1 : i + 1 + context]]
            text = visible(line).removesuffix("\r")
            found.append(Match(name, i + 1, hit.start() + 1, text, tuple(before), tuple(after)))
            if len(found) > limit:
                return


def find(pattern: str, path: str | os.PathLike[str] = ".", *, limit: int = 1000) -> Files:
    """Find files by glob. Skips what git ignores.

    Args:
        pattern: `"*.csv"` matches names at any depth, `"data/**/*.csv"` paths, `"/*.csv"` only the folder itself.
            Case counts only when the pattern has upper case letters.
        path: The folder to search.
        limit: Most files to return.

    Returns:
        A list of paths, sorted.

    Raises:
        ValueError: The glob is not valid.
        FileNotFoundError: The folder does not exist.

    Examples:
        >>> find("*.csv", "data")  # doctest: +SKIP
    """
    matches = _glob(pattern, 0 if pattern != pattern.lower() else re.IGNORECASE).fullmatch
    root, shown = _start(path)
    if not os.path.isdir(root):
        raise NotADirectoryError(f"Not a directory: {root}")
    found = Files()
    end = time.monotonic() + TOTAL_SECONDS
    unreadable: list[str] = []
    for file in _walk(root, True, unreadable):
        if time.monotonic() > end:
            found.notes.append(f"stopped after {TOTAL_SECONDS:.0f} s; results may be incomplete")
            break
        if matches(file):
            if len(found) == limit:
                found.notes.append(f"{limit} results limit reached. Use limit={2 * limit} for more, or refine pattern")
                break
            found.append(_prefix(shown) + file)
    if unreadable:
        found.notes.append(f"{len(unreadable)} folder(s) could not be read")
    return found


def ls(path: str | os.PathLike[str] = ".", *, limit: int = 500) -> Listing:
    """List a folder, hidden and ignored names included.

    Args:
        path: The folder.
        limit: Most names to return.

    Returns:
        A list of names, sorted without regard to case. Folders end with `/`.

    Raises:
        FileNotFoundError: The folder does not exist.
        NotADirectoryError: The path is a file.

    Examples:
        >>> ls("data")  # doctest: +SKIP
    """
    root, _ = _start(path)
    if not os.path.isdir(root):
        raise NotADirectoryError(f"Not a directory: {root}")
    with os.scandir(root) as entries:
        # not entry.is_dir(), which fails on a link to itself
        names = [entry.name + "/" * os.path.isdir(entry.path) for entry in entries]
    names.sort(key=lambda name: (name.lower(), name))
    notes = [f"{limit} entries limit reached. Use limit={2 * limit} for more"] if len(names) > limit else []
    return Listing(names[:limit], notes)
