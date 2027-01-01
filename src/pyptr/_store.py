"""Session files: one JSON object per line, only ever appended to. They are what a session is resumed from."""

from __future__ import annotations

import json
import os
import re
import secrets
import weakref
from collections.abc import Callable, Mapping
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import _config, _text
from ._errors import ConfigError
from ._redact import redact
from ._types import Message, Usage, build, message_from_json, to_json
from ._usage import Ledger

if TYPE_CHECKING:
    from ._session import Session

ID = re.compile(r"[A-Za-z0-9-]{1,64}")
WINDOW = 262_144  # bytes read from the end of a file for a listing
COUNTS = ("input", "output", "cache_read", "cache_write", "cost")

spent = Ledger()  # every request of this process
live: weakref.WeakValueDictionary[str, Session] = weakref.WeakValueDictionary()  # by id
_last: Session | None = None


# ---------------------------------------------------------------- writing


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def path_of(id: str) -> Path:
    """The file for a new session."""
    return _config.sessions_dir() / f"{datetime.now(UTC):%Y%m%dT%H%M%S}_{id}.jsonl"


class Store:
    """The file of one session. It is opened for each entry, because `pyptr.scrub()` may replace it."""

    def __init__(self, path: Path, *, last: str | None = None, torn: bool = False) -> None:
        self.path, self._last = path, last
        self._size = -1  # of the file after the last entry
        self._shared = False  # another process wrote to it between two entries of this one
        self._gap = b"\n" if torn else b""  # ends a line that a crash cut short

    def append(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        """Write an entry and return it as written: with an id, the id before it and the time, and without secrets.

        An entry with the id of the last one is not written again. After a Ctrl-C in the middle of this it can be in
        the file twice, and `read()` skips the second.
        """
        from . import _notebook

        about = {"type": entry["type"], "id": secrets.token_hex(4), "parent": self._last, "ts": now()}
        full = about | clean(entry)
        if full["id"] == self._last:
            return full
        text = json.dumps(full, ensure_ascii=False, separators=(",", ":"), default=str)
        new = os.O_CREAT if full["type"] == "header" else 0  # without its header a file is no session
        flags = os.O_WRONLY | os.O_APPEND | new | getattr(os, "O_BINARY", 0)
        line = self._gap + text.encode("utf-8", "backslashreplace") + b"\n"
        shared = self._shared
        with ExitStack() as held:  # `pyptr.scrub()` waits, and does not replace the file meanwhile
            with suppress(ConfigError, OSError):  # an entry is not lost for want of a lock
                held.enter_context(_notebook._alone(self.path))
            with open(os.open(self.path, flags, 0o600), "ab") as file:
                size = file.tell()
                self._shared = shared or (self._size not in (-1, size) and self.is_behind())
                self._size = size + len(line)
                file.write(line)
        self._last, self._gap = full["id"], b""
        if self._shared and not shared:
            _tell_shared(self)
        return full

    def is_behind(self) -> bool:
        """Whether another process has written to the file since, or did between two entries of this one."""
        if self._shared:
            return True
        try:
            size = self.path.stat().st_size
            if size == self._size:
                return False
            lines = self.path.read_bytes().splitlines()
        except OSError:
            return False
        entries = map(_parse, reversed(lines))  # `pyptr.scrub()` changes the size too
        last = next((entry["id"] for entry in entries if entry and "id" in entry), self._last)
        if last == self._last:
            self._size = size
        return last != self._last


def _tell_shared(store: Store) -> None:
    for session in list(live.values()):
        if session._store is store:
            session._notice(
                f"Another Python process went on with session {session.id} at the same time. The file has what both "
                f'did; this process knows only its own part. After this run, pyptr.resume("{session.id}") goes on from '
                "the file, and session.fork() from here."
            )


def _sealed(key: str, value: Any) -> bool:
    """Whether only a machine reads it. `data` that is JSON repeats the words of the model; an adapter does not send it
    back once a secret was taken out of it."""
    return key == "signature" or (key == "data" and not str(value).startswith(("{", "[")))


def clean(value: Any) -> Any:
    """The value without secrets. What only a machine reads stays as it is: signatures, images and sealed thinking."""
    texts: list[str] = []

    def each(value: Any, key: str, change: Callable[[str], str]) -> Any:
        if isinstance(value, str):
            return value if key.startswith("image/") else change(value)
        if isinstance(value, Mapping):
            opaque = value.get("type") in ("thinking", "image")
            return {k: v if opaque and _sealed(k, v) else each(v, str(k), change) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [each(x, key, change) for x in value]
        return value

    def collect(text: str) -> str:
        texts.append(text)
        return text

    value = each(value, "", collect)
    together = "\n".join(texts)  # one look at all of them is much faster, and mostly there is nothing to take out
    return value if redact(together) == together else each(value, "", redact)


# ---------------------------------------------------------------- reading


@dataclass(slots=True)
class Stored:
    """A session as its file tells it."""

    path: Path
    header: dict[str, Any]
    messages: list[Message] = field(default_factory=list)
    starts: list[int] = field(default_factory=list)  # where each turn starts in `messages`
    names: set[str] = field(default_factory=set)
    rows: list[Usage] = field(default_factory=list)
    billed: int = 0  # rows of runs that settled
    model: str = ""
    thinking: str | None = None
    mode: str = ""
    status: str = "idle"
    reason: str | None = None
    last: str | None = None
    torn: bool = False
    unread: int = 0  # entries that this version could not read


def _parse(line: bytes) -> dict[str, Any] | None:
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return entry if isinstance(entry, dict) and isinstance(entry.get("type"), str) else None


def _header(line: bytes) -> dict[str, Any] | None:
    """The first entry of a session file. None when the line is no such entry."""
    entry = _parse(line)
    return entry if entry and entry["type"] == "header" and ID.fullmatch(str(entry.get("id"))) else None


def read(path: Path) -> Stored:
    """Rebuild a session. Lines that are no entry are skipped, such as the last one after a crash.

    Raises:
        ConfigError: The file is not a session file, or a newer pyptr wrote it.
    """
    pending: list[Usage] = []  # of the run that has not settled yet
    with open(path, "rb") as file:
        if (header := _header(file.readline())) is None:
            raise ConfigError(f"{path} is not a pyptr session file.")
        n = header.get("format", 1)
        if isinstance(n, int) and n > 1:
            raise ConfigError(f"{path} was written by a newer pyptr (format {n}).", hint="Update pyptr to resume it.")
        found = Stored(path, header, last=header["id"], thinking=header.get("thinking"))
        found.model, found.mode = header.get("model") or "", header.get("mode") or ""
        line = b"\n"
        for line in file:
            if (entry := _parse(line)) and entry.get("id") != found.last:
                found.last = entry.get("id", found.last)
                try:
                    _apply(found, entry, pending)
                except (AttributeError, KeyError, TypeError, ValueError):
                    found.unread += 1
        found.torn = not line.endswith(b"\n")
    found.billed = len(found.rows)
    found.rows += pending
    return found


def _apply(found: Stored, entry: dict[str, Any], pending: list[Usage]) -> None:
    kind, own = entry["type"], "session" not in entry  # else of a sub-agent
    if kind == "message":
        message = message_from_json(entry["message"])
        if message.usage and not entry.get("copied"):
            pending.append(message.usage)
        if own:
            if entry["turn"] > len(found.starts):
                found.starts.append(len(found.messages))
            found.messages.append(message)
            found.status, found.reason = "interrupted", None
    elif not own:
        return
    elif kind == "settle":
        found.rows += [build(Usage, row) for row in entry.get("usage", ())]
        pending.clear()
        found.status, found.reason = entry["status"], entry.get("reason")
    elif kind == "compact":
        found.messages.append(message_from_json(entry["message"]))
    elif kind == "rewind":
        cut_to(entry["messages"], found.messages, found.starts)
        found.status, found.reason = "idle", None
    elif kind == "model":
        found.model, found.thinking = entry["value"] or "", entry.get("thinking")
    elif kind == "mode":
        found.mode = entry["value"] or ""
    elif kind == "code":
        changes = entry.get("changes", {})
        found.names.update(changes.get("added", ()), changes.get("modified", ()))


def cut_to(n: int, messages: list[Message], starts: list[int]) -> None:
    """Keep the first `n` messages, and the turns that start in them."""
    del messages[n:]
    starts[:] = [start for start in starts if start < n]


# ---------------------------------------------------------------- listing


def _title(message: Mapping[str, Any]) -> str:
    texts = [block["text"] for block in message.get("content", ()) if block.get("type") == "text"]
    return " ".join(texts[-1].split())[:60] if texts else ""  # context blocks come before the prompt


def _row(path: Path) -> dict[str, Any] | None:
    """What a listing says about a file, from its start and its end. None when it is not a session file, or damaged."""
    try:
        with open(path, "rb") as file:
            if (header := _header(file.readline())) is None:
                return None
            head = [entry for entry in map(_parse, islice(file, 10)) if entry]
            size = file.seek(0, os.SEEK_END)
            file.seek(max(0, size - WINDOW))
            tail = file.readlines()
            updated = os.fstat(file.fileno()).st_mtime
        turns, undone, end = None, False, {"type": "settle", "status": "idle"}
        for entry in map(_parse, reversed(tail)):  # from the end: mostly the last line says all
            if entry and "session" not in entry:
                turns = entry.get("turn") if turns is None else turns
                undone = undone or entry["type"] == "rewind"
                if entry["type"] in ("settle", "message"):
                    end = entry
                    break
        return {
            "id": header["id"],
            "file": path,
            "created": header.get("created"),
            "updated": datetime.fromtimestamp(updated, UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "turns": 0 if turns is None and size <= WINDOW else turns,
            "model": end.get("model") or header.get("model"),
            "status": "idle" if undone else end["status"] if end["type"] == "settle" else "interrupted",
            "title": _title(next((e["message"] for e in head if e["type"] == "message"), {})),
            "live": False,
        }
    except (OSError, AttributeError, KeyError, TypeError):
        return None


def _files() -> list[Path]:
    """The session files of the project, the last changed first."""

    def changed(path: Path) -> float:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0

    return sorted(_config.sessions_dir(create=False).glob("*.jsonl"), key=changed, reverse=True)


def sessions(*, project: bool = True) -> list[dict[str, Any]]:
    """The sessions of this project, the last used first.

    Args:
        project: Only those with a file in this project. False adds the sessions of this Python process that have
            none, or one elsewhere.

    Returns:
        One dict for each session: `id`, `file`, `created`, `updated`, `turns`, `model`, `status`, `title` (the start
        of the first prompt) and `live` (it exists in this process). It prints as a table without `file` and `created`.

    Examples:
        >>> [row["title"] for row in pyptr.sessions()]
    """
    rows = {row["id"]: row for row in map(_row, _files()) if row}
    for session in list(live.values()):
        if session.parent is None and session.messages and (session.id in rows or not project):
            rows[session.id] = {
                "id": session.id,
                "file": session.file,
                "created": session.created,
                "updated": session.used,
                "title": _title(to_json(session.messages[0])),
                **rows.get(session.id, {}),
                "turns": session.turns,
                "model": session.model,
                "status": session.status,
                "live": True,
            }
    return _text.Listing(sorted(rows.values(), key=lambda row: row["updated"], reverse=True))


def jobs(*, kill: bool = False) -> list[dict[str, Any]]:
    """What was started in the background of this Python process: sessions, programs and apps.

    Args:
        kill: Stop all of them. A session stops at its next step.

    Returns:
        One dict for each: `kind` (session, program or app), `id`, `name` and `status`. A session is listed until its
        `wait()` has returned, and a program also after it ended.

    Examples:
        >>> [row["name"] for row in pyptr.jobs() if row["status"] == "running"]
    """
    from ._app import artifacts
    from ._tools import proc

    sessions = [session for session in list(live.values()) if session._thread is not None]
    programs = proc.jobs()
    apps = [row for row in artifacts() if row["running"]]
    if kill:
        for session in sessions:
            session.cancel()
        for program in programs:
            program.kill()
        for app in apps:
            artifacts(app["id"], stop=True)
    status = "stopped" if kill else "running"
    return _text.Listing(
        [
            *({"kind": "session", "id": x.id, "name": x.name, "status": x.status} for x in sessions),
            *({"kind": "program", "id": x.id, "name": x.name, "status": x.status} for x in programs),
            *({"kind": "app", "id": app["id"], "name": app["title"], "status": status} for app in apps),
        ]
    )


# ---------------------------------------------------------------- finding a session


def remember(session: Session) -> None:
    """Note the session that `last()` returns."""
    global _last
    _last = session


def last() -> Session | None:
    """The session that ran last in this Python process, or None. Sub-agents do not count.

    Examples:
        >>> pyptr.last().text
    """
    return _last


def resume(which: str | Path | None = None, *, ns: dict[str, Any] | None = None) -> Session:
    """Go on with an earlier session. The conversation comes back; the objects do not. In a notebook the next `%peter`
    goes on with it.

    Args:
        which: The id of a session or its start, or the path of its file. None is the last used of this project.
        ns: The namespace to work in. The default is the caller's.

    Returns:
        The session. One that still exists in this process is returned as it is, unless another process went on with
        it: then you get a new one, as the file tells it now.

    Raises:
        ConfigError: There is no such session, or a newer pyptr wrote it.

    Examples:
        >>> session = pyptr.resume()
        >>> session("Now plot the residuals")
    """
    from ._jupyter import go_on_with
    from ._session import Session
    from ._workspace import caller_frame, of_frame

    session = which if isinstance(which, Session) else _here(which)
    if session is None:
        stored = read(find(which))
        session = _here(stored.header["id"])
        if session is None:
            session = Session.restored(stored, of_frame(caller_frame()) if ns is None else ns)
    go_on_with(session)
    return session


def _here(id: Any) -> Session | None:
    """The session with this id in this process, unless another process went on with it."""
    session = live.get(str(id))
    behind = session is not None and session._run is None and session._store and session._store.is_behind()
    return None if behind else session


def find(which: str | Path | None) -> Path:
    """The file of a session, by its id, the start of it or a path. None is the last used of this project."""
    if which is None:
        for path in _files():
            if _row(path):
                return path
        raise ConfigError("There is no stored session to resume.")
    given = Path(which).expanduser()
    if given.suffix in (".jsonl", ".ipynb"):
        given = given.with_suffix(".jsonl")
        if os.path.isfile(given):  # `is_file()` fails in a folder that is closed to the person
            return given
    elif ID.fullmatch(str(which)):
        found = [path for path in _files() if path.stem.rpartition("_")[2].startswith(str(which))]
        if len(found) > 1:
            names = ", ".join(path.stem.rpartition("_")[2] for path in found[:5])
            raise ConfigError(f"{len(found)} sessions start with {which}: {names}.", hint="Give more of the id.")
        if found:
            return found[0]
    raise ConfigError(f"No stored session matches {which}.", hint="pyptr.sessions() lists them.")


# ---------------------------------------------------------------- usage


def usage(session: Session | None = None) -> dict[str, Any]:
    """The model requests of a session, with those of its sub-agents, or of this whole Python process.

    Returns:
        `requests`, the token counts `input`, `output`, `cache_read` and `cache_write`, `cost` in USD, and `models`
        with the same for each model. A number is None when it is unknown for one of the requests.

    Examples:
        >>> pyptr.usage()["cost"]
    """
    rows = list((spent if session is None else session.usage).rows)
    models: dict[str, list[Usage]] = {}
    for row in rows:
        models.setdefault(f"{row.provider}/{row.model}", []).append(row)
    return {**_total(rows), "models": {name: _total(of_model) for name, of_model in models.items()}}


def _total(rows: list[Usage]) -> dict[str, Any]:
    ledger = Ledger()
    ledger.rows = rows
    totals = ledger.totals()
    return {"requests": len(rows), **{name: getattr(totals, name) for name in COUNTS}}
