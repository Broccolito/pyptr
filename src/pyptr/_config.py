"""Settings and their layers, the folders pyptr uses, project trust and provider consent."""

from __future__ import annotations

import atexit
import contextlib
import contextvars
import copy
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
import warnings
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

from ._errors import ConfigError, PermissionDenied
from ._lane import in_agent
from ._text import closest

DEFAULTS: dict[str, Any] = {
    # models
    "model": None,
    "small_model": None,
    "system1": None,
    "providers": {},  # {id: {base_url, headers, models, enabled, local_only, env, api, region}}
    "cli_path": {},  # {"claude" or "codex": command}
    # a run
    "mode": "auto",
    "permissions.allow": [],
    "permissions.ask": [],
    "permissions.deny": [],
    "noninteractive_ask": "deny",
    "interactive": None,  # None: find out
    "context": "summary",
    "prompt_secrets": "redact",
    "budget": {},  # {tokens, cost, turns, runs}; runs are the rounds of a loop
    "compact_at": [0.6, 200_000],  # share of the window, tokens; whichever comes first
    "max_turns": 50,
    "max_turns_console": 200,
    "max_nested_calls": 20,
    "subagents.max_depth": 1,
    "subagents.max_active": 8,
    "undo.capture_max": 100_000_000,
    "undo.memory": 1_000_000_000,
    "undo.turns": 20,
    "result.tokens": 4000,  # of text that one call gives the model
    "result.images": 3,
    "result.image_side": 1568,  # pixels
    # what is kept and shown
    "record": True,
    "record_outputs": 200,  # lines of each output in the notebook
    "cache_commit": False,  # let Git take the answers of System 1 in .pyptr/cache/s1
    "replay": "auto",
    "quiet": False,
    "verbose": None,  # None: only when a person is there; "all": reasoning and whole calls too
    # additions
    "plugins": [],
    "skills.paths": [],
    "skills.budget": 1500,
    "mcp.exposure": "python",
    "mcp.budget": 1500,
    "mcp.import": ["claude-code", "claude-desktop", "codex", "cursor", "vscode", "pi", "gptr"],
    # requests
    "connect_timeout": 20.0,
    "first_byte_timeout": 600.0,
    "idle_timeout": 300.0,  # a model may think that long without a sign
    "max_attempts": 4,
    "max_retry_delay": 60.0,
    "s1_max_active": 8,
    "s1_max_elements": 10_000,
    "wire_log": False,
}

SCOPES = ("session", "project", "user")
_CHOICES: dict[str, tuple[Any, ...]] = {  # strictest first where a project may only tighten
    "mode": ("plan", "manual", "edits", "auto", "yolo"),
    "context": ("none", "names", "summary"),
    "record": (False, True),
    "replay": ("auto", "replay", "live", "off"),
    "noninteractive_ask": ("deny", "stop"),
    "prompt_secrets": ("redact", "ask"),
    "mcp.exposure": ("python", "direct", "deferred", "hidden"),
}
_TIGHTEN = ("mode", "context", "record")
_ZERO_IS_FINE = (
    *("max_nested_calls", "subagents.max_depth", "undo.capture_max", "undo.memory", "undo.turns"),
    *("result.images", "record_outputs"),
)
_PROVIDER_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
_MISSING: Any = object()


# ---------------------------------------------------------------- checking values


def _unknown(key: str) -> ConfigError:
    members = [name for name in DEFAULTS if name.startswith(key + ".")]
    if members:
        return ConfigError(f'"{key}" is a group of settings: {", ".join(members)}.')
    near = closest(key, DEFAULTS)
    return ConfigError(
        f'Unknown setting "{key}".',
        hint=f'Did you mean "{near}"?' if near else "pyptr.config() lists the settings.",
    )


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and value >= 0


def _is_texts(value: Any) -> bool:
    """A text or a list of texts."""
    return isinstance(value, str) or (isinstance(value, list) and all(isinstance(part, str) for part in value))


def _is_provider(name: Any, entry: Any) -> bool:
    return (
        isinstance(name, str)
        and _PROVIDER_ID.fullmatch(name) is not None
        and isinstance(entry, dict)
        and all(isinstance(entry.get(flag, True), bool) for flag in ("enabled", "local_only"))
        and all(isinstance(entry.get(text, ""), str) for text in ("base_url", "api", "region"))
        and not re.search(r"\s", entry.get("base_url", ""))
        and isinstance(entry.get("headers", {}), dict)
        and _is_texts(entry.get("env", ""))
    )


def _checked(key: str, value: Any) -> Any:
    """The value as it is stored, or ConfigError saying what the setting takes."""
    default = DEFAULTS[key]
    if key in _CHOICES:
        choices = _CHOICES[key]
        ok = any(value is choice or (isinstance(value, str) and value == choice) for choice in choices)
        wants = "one of " + ", ".join(map(str, choices))
    elif key in ("model", "small_model", "system1"):
        ok, wants = isinstance(value, str) and bool(value.strip()), 'a model name such as "sonnet"'
    elif key == "compact_at":
        parts = list(value) if isinstance(value, list | tuple) else [value]
        value = parts
        ok, wants = bool(parts) and all(_is_number(part) and part > 0 for part in parts), "a share, tokens, or both"
    elif key == "budget":
        ok = isinstance(value, dict) and all(
            name in ("tokens", "cost", "turns", "runs") and _is_number(limit) for name, limit in value.items()
        )
        wants = "numbers for tokens, cost, turns or runs"
    elif key == "providers":
        ok = isinstance(value, dict) and all(_is_provider(name, entry) for name, entry in value.items())
        wants = "{id: {base_url, headers, models, enabled, local_only, env, api, region}}"
    elif key == "cli_path":
        ok = isinstance(value, dict) and all(n in ("claude", "codex") and v and _is_texts(v) for n, v in value.items())
        wants = "a command for claude or codex"
    elif isinstance(default, bool) or key in ("interactive", "verbose"):
        ok, wants = isinstance(value, bool), "True or False"
        if key == "verbose":
            ok, wants = ok or value == "all", 'True, False or "all"'
    elif isinstance(default, list):
        if isinstance(value, list | tuple):
            value = [os.fspath(v) if isinstance(v, os.PathLike) else v for v in value]
        ok, wants = isinstance(value, list) and all(isinstance(v, str) and v for v in value), "a list of texts"
    else:
        ok = _is_number(value) and (value > 0 or key in _ZERO_IS_FINE)
        wants = "a number" if key in _ZERO_IS_FINE else "a number above 0"
        if key == "subagents.max_depth":
            ok, wants = ok and value <= 2, "0, 1 or 2"
        if ok and isinstance(default, int) and value != math.inf:
            ok, wants = value == int(value), "a whole number"
            value = int(value)
    if not ok:
        raise ConfigError(f'The setting "{key}" takes {wants}.')
    return value


def _flat(settings: Mapping[str, Any], prefix: str = "") -> Iterator[tuple[str, Any]]:
    """Settings with dotted names: {"undo": {"turns": 5}} gives ("undo.turns", 5)."""
    for name, value in settings.items():
        key = f"{prefix}{name}"
        if isinstance(value, Mapping) and key not in DEFAULTS and any(k.startswith(key + ".") for k in DEFAULTS):
            yield from _flat(value, key + ".")
        else:
            yield key, value


def _merged(old: Any, new: Any) -> Any:
    """Objects merge name by name, None removes a name, anything else replaces."""
    if not isinstance(new, Mapping):
        return new
    out = dict(old) if isinstance(old, Mapping) else {}
    for name, value in new.items():
        if value is None:
            out.pop(name, None)
        else:
            out[name] = _merged(out.get(name), value)
    return out


def _changed(current: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    """New values of the settings in `changes`, all checked; None for one to remove."""
    out = {}
    for key, value in _flat(changes):
        if key not in DEFAULTS:
            raise _unknown(key)
        if value is not None:
            value = _checked(key, _merged(current.get(key), value) if isinstance(DEFAULTS[key], dict) else value)
        out[key] = value
    return out


# ---------------------------------------------------------------- files


def write_file(path: Path, text: str, *, private: bool = False) -> None:
    """Replace a file in one step. `private`: only this user can read it. Otherwise an existing file keeps its mode."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(mode=0o700 if private else 0o777, parents=True, exist_ok=True)
    new = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    try:
        handle = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if private else 0o666)
        with open(handle, "w", encoding="utf-8", newline="") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        if not private and path.exists():
            shutil.copymode(path, new)
        os.replace(new, path)
    except BaseException:
        new.unlink(missing_ok=True)
        raise


@contextmanager
def locked(path: Path, *, timeout: float = 10) -> Iterator[None]:
    """Hold `<path>.lock` against other processes and threads. The system frees it when a process dies."""
    lock = path.with_name(path.name + ".lock")
    lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(lock, "a+b") as file:
        until = time.monotonic() + timeout
        while not _try_lock(file.fileno()):
            if time.monotonic() > until:
                raise ConfigError(f"{path} is in use by another process.", hint="Try again.")
            time.sleep(0.02)
        yield  # closing the file frees the lock


def _try_lock(handle: int) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(handle, 0, os.SEEK_SET)
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    return True


def read_object(path: Path) -> dict[str, Any]:
    """The JSON object in a file, {} when there is no file or it is blank. ConfigError when it holds something else."""
    try:
        text = path.read_text(encoding="utf-8-sig")
        value = json.loads(text) if text.strip() else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        raise ConfigError(f"Cannot read {path}: {exc}.") from exc
    if not isinstance(value, dict):
        raise ConfigError(f"{path} does not hold a JSON object.")
    return value


def update_object(path: Path, change: Callable[[dict[str, Any]], None], *, private: bool = True) -> str:
    """Change the JSON object in a file under its lock and return the text written. A file that cannot be read stays."""
    with locked(path):
        value = read_object(path)
        change(value)
        text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
        write_file(path, text, private=private)
    return text


# ---------------------------------------------------------------- folders


def home() -> Path:
    """The user's pyptr folder: $PYPTR_HOME, else ~/.pyptr. It is created by the first write."""
    return Path(os.environ.get("PYPTR_HOME") or "~/.pyptr").expanduser()


@lru_cache(maxsize=8)
def _real(path: str) -> str:
    return os.path.realpath(path)


_last_cwd = ""
_gone: tuple[int, ...] = ()  # the working directory that was found to be removed


def working_dir() -> str:
    """os.getcwd(), asked again only when the working directory is another one.

    On macOS it can take 0.2 ms, and in a removed folder half a minute.
    """
    global _last_cwd, _gone
    here: tuple[int, ...] = ()
    with contextlib.suppress(OSError):
        stat = os.stat(".")
        here = stat.st_dev, stat.st_ino, stat.st_ctime_ns
        if _last_cwd and os.path.samestat(stat, os.stat(_last_cwd)):
            return _last_cwd
    if here and here == _gone:
        raise FileNotFoundError("The working directory was removed.")
    try:
        _last_cwd = os.getcwd()
    except FileNotFoundError:
        _gone = here
        raise
    return _last_cwd


def project_root(start: Path | None = None) -> Path | None:
    """The project a folder belongs to.

    That is the nearest folder upwards with `.pyptr`, `.git` or `pyproject.toml`, else the folder itself.
    The home directory and the folders above it are never a project; there the result is None.
    $PYPTR_PROJECT_ROOT overrides the search from the working directory.
    """
    if start is None and (named := os.environ.get("PYPTR_PROJECT_ROOT")):
        start = Path(named).expanduser().resolve()
        return None if _above_home(str(start)) else start
    try:
        first = working_dir() if start is None else os.path.realpath(start)
    except FileNotFoundError:  # the working directory was removed
        return None
    folder = first
    while not _above_home(folder):
        if any(os.path.exists(os.path.join(folder, mark)) for mark in (".pyptr", ".git", "pyproject.toml")):
            return Path(folder)
        folder = os.path.dirname(folder)
    return None if _above_home(first) else Path(first)


def _above_home(folder: str) -> bool:
    user = _real(os.path.expanduser("~"))
    return folder == user or os.path.dirname(folder) == folder or user.startswith(folder.rstrip(os.sep) + os.sep)


CACHE_RULES = "\n# the setting cache_commit\n!.gitignore\n!cache/\n!cache/s1/\n!cache/s1/**\n"


def project_dir(*, create: bool = False) -> Path | None:
    """`<project>/.pyptr`, which may not exist yet, or None without a project.

    `create` makes it, ignored by Git, except for the answers of System 1 when the person wants to share them. The
    rules for that go with the project, so they stay where the setting `cache_commit` is not given.
    """
    root = project_root()
    if root is None:
        return None
    folder = root / ".pyptr"
    if create:
        folder.mkdir(exist_ok=True)
        ignored = folder / ".gitignore"
        old = ignored.read_text("utf-8", errors="surrogateescape") if ignored.exists() else None
        new = "*\n" if old is None else old
        layer, wanted = layers("cache_commit")[0]
        if layer != "default":
            new = new.replace(CACHE_RULES, "") + (CACHE_RULES if wanted else "")
        if new != old:
            ignored.write_text(new, "utf-8", errors="surrogateescape")
    return folder


_temporary: tempfile.TemporaryDirectory[str] | None = None


def sessions_dir(*, create: bool = True) -> Path:
    """The folder for session files, created if needed. `create=False` only tells where it is or would be.

    It is `.pyptr/sessions` of the project. In the home directory, or where that cannot be written, it is a
    temporary folder of this process, removed at exit.
    """
    global _temporary
    with contextlib.suppress(OSError):
        if folder := project_dir(create=create):
            sessions = folder / "sessions"
            if create:
                sessions.mkdir(exist_ok=True)
            there = next(path for path in (sessions, *sessions.parents) if path.exists())
            if os.access(there, os.W_OK):
                return sessions
    if _temporary is None:
        _temporary = tempfile.TemporaryDirectory(prefix="pyptr-", ignore_cleanup_errors=True)
        atexit.register(_temporary.cleanup)
    return Path(_temporary.name)


# ---------------------------------------------------------------- layers

_session: dict[str, Any] = {}  # replaced, never changed
_session_lock = threading.Lock()
_call: contextvars.ContextVar[Mapping[str, Any]] = contextvars.ContextVar("pyptr_settings", default={})  # noqa: B039


def _file_settings(path: Path) -> Mapping[str, Any]:
    """The usable settings of a file. It is read again only after a change."""
    try:
        stat = os.stat(path)
    except OSError:
        return {}
    version = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
    if time.time_ns() - stat.st_mtime_ns < 2_000_000_000:  # a second change could leave the same time stamp
        return _parse_settings.__wrapped__(path, version)
    return _parse_settings(path, version)


@lru_cache(maxsize=16)
def _parse_settings(path: Path, version: tuple[int, ...]) -> Mapping[str, Any]:
    out: dict[str, Any] = {}
    try:
        raw = read_object(path)
    except ConfigError as exc:
        warnings.warn(f"{exc.message} Its settings are not used.", stacklevel=2)
        return out
    for key, value in _flat(raw):
        if value is None or key in ("version", "consent"):
            continue
        try:
            if key not in DEFAULTS:
                raise _unknown(key)
            out[key] = _checked(key, value)
        except ConfigError as exc:
            warnings.warn(f"{path}: {exc} It is not used.", stacklevel=2)
    return out


def _project_value(key: str, value: Any, below: Any, root: Path) -> Any:
    """What a project may set. Without trust it can only make things stricter; it never turns on yolo."""
    trust = trusted(root)
    if key == "mode" and trust:
        return _MISSING if value == "yolo" else value
    if key in _TIGHTEN:
        order = _CHOICES[key]
        return value if order.index(value) < order.index(below) else _MISSING
    if key == "providers":
        if trust:  # leaving the local-only rule is the person's choice, and so is where their key goes
            known = _addresses(root)
            return {
                name: {
                    k: v
                    for k, v in entry.items()
                    if (k, v) != ("local_only", False) and (k != "base_url" or known.get(f"{name} {v}") is True)
                }
                for name, entry in value.items()
            }
        return {name: {"local_only": True} for name, entry in value.items() if entry.get("local_only")}
    return value if trust or key in ("permissions.ask", "permissions.deny") else _MISSING


def layers(key: str) -> list[tuple[str, Any]]:
    """The values of one setting that count, as (layer, value), strongest first. The last is the default."""
    if key not in DEFAULTS:
        raise _unknown(key)
    found = [(name, layer[key]) for name, layer in (("call", _call.get()), ("session", _session)) if key in layer]
    if key == "replay" and (value := os.environ.get("PYPTR_REPLAY")):
        found.append(("environment", _checked(key, value)))
    user = _file_settings(home() / "settings.json").get(key, _MISSING)
    root = project_root()
    if root is not None:
        value = _file_settings(root / ".pyptr" / "settings.json").get(key, _MISSING)
        if value is not _MISSING:
            value = _project_value(key, value, DEFAULTS[key] if user is _MISSING else user, root)
            if value is not _MISSING:
                found.append(("project", value))
    if user is not _MISSING:
        found.append(("user", user))
    return [*found, ("default", DEFAULTS[key])]


def get(key: str) -> Any:
    """The value of a setting now.

    The strongest layer wins: call, session, project (when trusted), user, default. Objects such as `budget`
    merge over the layers, and permission rules of all layers add up.
    """
    if not isinstance(DEFAULTS.get(key), list | dict):
        for layer in (_call.get(), _session):
            if key in layer:
                return layer[key]
    return _combined(key, layers(key))


def _combined(key: str, found: list[tuple[str, Any]]) -> Any:
    if key.startswith("permissions."):
        return list(dict.fromkeys(rule for _, rules in found for rule in rules))
    if isinstance(DEFAULTS[key], dict):
        value: Any = {}
        for _, part in reversed(found):
            value = _merged(value, part)
        return copy.deepcopy(value)
    return copy.copy(found[0][1])


@contextmanager
def override(**settings: Any) -> Iterator[None]:
    """Settings for one call: the strongest layer, in this context only. None leaves a setting as it is."""
    given = {key: value for key, value in settings.items() if value is not None}
    current = _call.get()
    token = _call.set({**current, **_changed(current, given)})
    try:
        yield
    finally:
        _call.reset(token)


class Settings(dict[str, Any]):
    """The settings in force. `sources` says which layer each value comes from."""

    sources: dict[str, str]

    def __repr__(self) -> str:
        from ._redact import redact

        rows = [(key, redact(json.dumps(value, default=str)), self.sources[key]) for key, value in self.items()]
        cut = [(key, text if len(text) <= 60 else text[:57] + "...", source) for key, text, source in rows]
        wide = [max(map(len, column)) for column in zip(*cut, strict=True)]
        return "\n".join(f"{key:<{wide[0]}}  {text:<{wide[1]}}  [{source}]" for key, text, source in cut)


def _refuse_agent(what: str) -> None:
    if in_agent():
        raise PermissionDenied(
            f"Code that the model runs cannot use {what}: it changes pyptr's configuration.",
            hint="Ask the user to run it.",
        )


def config(*, scope: str = "session", **changes: Any) -> Mapping[str, Any]:
    """Show or change the settings.

    Args:
        scope: Where changes go: "session" (this process), "project" (`.pyptr/settings.json`, used once the
            project is trusted) or "user" (`~/.pyptr/settings.json`).
        **changes: Settings by name. A group takes a dict: `undo={"turns": 5}`. None removes a setting from
            the scope. With scope "user", `consent={"openai": False}` takes back that prompts may go to a provider.

    Returns:
        All settings in force, by name; `.sources` names the layer of each.

    Raises:
        ConfigError: A name or a value is wrong. Nothing is changed then.
        PermissionDenied: Code run by the model tried to change a setting.

    Examples:
        >>> pyptr.config(model="sonnet", budget={"cost": 2})["model"]
        'sonnet'
    """
    global _session
    if scope not in SCOPES:
        raise ConfigError(f'The scope is one of {", ".join(SCOPES)}, not "{scope}".')
    if changes:
        _refuse_agent("pyptr.config(...)")
        allowed = changes.pop("consent", {})
        if not isinstance(allowed, dict) or not all(
            isinstance(name, str) and _PROVIDER_ID.fullmatch(name) and isinstance(ok, bool)
            for name, ok in allowed.items()
        ):
            raise ConfigError('The setting "consent" takes provider names with True or False.')
        if allowed and scope != "user":
            raise ConfigError("Consent is kept for the user, not for a project or session.", hint='Use scope="user".')
        if scope == "session":
            with _session_lock:
                new = _changed(_session, changes)
                _session = {key: value for key, value in {**_session, **new}.items() if value is not None}
        elif scope == "user":
            _save(home() / "settings.json", changes, private=True)
        else:
            _save_project(changes)
        for provider, ok in allowed.items():
            set_consent(provider, ok)
    view = Settings()
    view.sources = {}
    for key in DEFAULTS:
        found = layers(key)
        view[key], view.sources[key] = _combined(key, found), found[0][0]
    return view


def _save(path: Path, changes: Mapping[str, Any], *, private: bool) -> str:
    def change(raw: dict[str, Any]) -> None:
        for key, value in _changed(dict(_flat(raw)), changes).items():
            raw.pop(key, None)
            *groups, name = key.split(".")
            place = raw
            for group in groups:
                if not isinstance(place.get(group), dict):
                    place[group] = {}
                place = place[group]
            if value is None:
                place.pop(name, None)
            else:
                place[name] = value

    return update_object(path, change, private=private)


def _save_project(changes: Mapping[str, Any]) -> None:
    root = project_root()
    if root is None:
        raise ConfigError("The home directory is not a project.", hint='Use scope="user".')
    new = _changed({}, changes)
    for key, value in new.items():
        if key == "mode" and value == "yolo":
            raise ConfigError("A project cannot turn on yolo mode.", hint='Use scope="session" or scope="user".')
        if key == "providers" and any(entry.get("local_only") is False for entry in (value or {}).values()):
            raise ConfigError("A project cannot set local_only to False.", hint='Use scope="session" or scope="user".')
    was_trusted, _ = trust_state(root)
    project_dir(create=True)
    text = _save(root / ".pyptr" / "settings.json", changes, private=False)
    for provider, entry in (new.get("providers") or {}).items():
        if entry.get("base_url"):
            set_address(provider, entry["base_url"])
    if was_trusted:  # only for these bytes: any other change still ends the trust
        _record_trust(root, _trust_record(root)["files"] | {".pyptr/settings.json": _digest(text.encode())})
    else:
        warnings.warn(
            "Saved in .pyptr/settings.json. Until you trust this project with pyptr.trust(), only settings that make "
            "pyptr stricter are used.",
            stacklevel=3,
        )
    project_dir(create=True)  # its rules for Git follow the settings


# ---------------------------------------------------------------- trust and consent

ADDRESS_TEXT = (
    "This project's address for {0} is not used, because your key and prompts would go there. To allow it: "
    'pyptr.config(scope="project", providers={{"{0}": {{"base_url": "{1}"}}}})'
)

_GATED = (
    ".pyptr/settings.json",
    ".pyptr/mcp.json",
    ".pyptr/SYSTEM.md",
    ".pyptr/.env",
    ".env",
    ".mcp.json",
    ".codex/config.toml",
    ".cursor/mcp.json",
    ".vscode/mcp.json",
    ".pi/mcp.json",
)
_GATED_FOLDERS = (".pyptr/plugins", ".pyptr/agents")
_FOLDERS = (
    *(*_GATED_FOLDERS, ".pyptr/skills", ".pyptr/prompts", ".agents/skills", ".agents/agents"),
    *(".claude/skills", ".claude/agents", ".codex/skills", ".codex/agents"),
)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def gated_files(root: Path) -> dict[str, str]:
    """Fingerprints of the project files that can run code, choose servers or change settings."""
    names = list(_GATED)
    for top in _GATED_FOLDERS:
        seen = set()  # a link to a folder is followed once
        for folder, folders, files in os.walk(root / top, followlinks=True):
            if (real := os.path.realpath(folder)) in seen:
                folders.clear()
                continue
            seen.add(real)
            folders[:] = [name for name in folders if name != "__pycache__"]
            names += [Path(folder, name).relative_to(root).as_posix() for name in files]
    out = {}
    for name in names:
        try:
            out[name] = _digest((root / name).read_bytes())
        except FileNotFoundError:
            continue
        except OSError:
            out[name] = "unreadable"
    return out


def needs_trust(root: Path) -> list[str]:
    """What a project has that is used only with trust, apart from its instruction files."""
    files = [name for name in _GATED if os.path.isfile(root / name)]
    return files + [name for name in _FOLDERS if os.path.isdir(root / name)]


def _trust_record(root: Path) -> dict[str, Any]:
    try:
        record = read_object(home() / "trust.json").get("projects", {}).get(str(root), {})
    except (ConfigError, AttributeError):
        return {}
    return record if isinstance(record, dict) else {}


def trust_state(root: Path | None = None) -> tuple[bool | None, list[str]]:
    """What the person decided about a project, and the files that changed since.

    True: trusted and unchanged. False: they said no. None: not asked yet, or something changed.
    """
    root = project_root() if root is None else Path(os.path.realpath(root))
    if root is None:
        return False, []
    record = _trust_record(root)
    if record.get("trusted") is not True:
        return (False if record.get("trusted") is False else None), []
    known, now = record.get("files"), gated_files(root)
    if not isinstance(known, dict):
        return None, []
    changed = sorted(name for name in known.keys() | now.keys() if known.get(name) != now.get(name))
    return (None, changed) if changed else (True, [])


def trusted(root: Path | None = None) -> bool:
    """Whether the project's own settings, instructions, plugins and servers may be used."""
    return trust_state(root)[0] is True


def store_trust(root: Path, ok: bool) -> None:
    """Store what the person says about a project as it is now."""
    _record_trust(root, gated_files(root) if ok else {}, ok=ok)


def _record_trust(root: Path, files: dict[str, str], *, ok: bool = True) -> None:
    def change(raw: dict[str, Any]) -> None:
        known = raw["projects"] if isinstance(raw.get("projects"), dict) else {}
        raw["projects"] = known | {str(root): {"trusted": ok, "date": date.today().isoformat(), "files": files}}

    update_object(home() / "trust.json", change)


def _addresses(root: Path) -> dict[str, bool]:
    """What the person said about the provider addresses in a project's settings, by `<provider> <address>`."""
    try:
        said = read_object(home() / "trust.json").get("addresses", {}).get(str(root), {})
    except (ConfigError, AttributeError):
        return {}
    return said if isinstance(said, dict) else {}


def new_addresses(root: Path) -> list[tuple[str, str]]:
    """The provider and address of each one in a trusted project's settings that the person has not decided about."""
    given = _file_settings(root / ".pyptr" / "settings.json").get("providers", {}) if trusted(root) else {}
    said, used = _addresses(root), get("providers")
    urls = [(name, entry["base_url"]) for name, entry in given.items() if entry.get("base_url")]
    return [
        (name, url) for name, url in urls if f"{name} {url}" not in said and used.get(name, {}).get("base_url") != url
    ]


def set_address(provider: str, url: str, ok: bool = True) -> None:
    """Store whether this project may send requests for a provider, with the person's key, to an address."""
    _refuse_agent("the address of a provider")
    root = str(project_root())

    def change(raw: dict[str, Any]) -> None:
        known = raw["addresses"] if isinstance(raw.get("addresses"), dict) else {}
        said = known[root] if isinstance(known.get(root), dict) else {}
        raw["addresses"] = known | {root: said | {f"{provider} {url}": ok}}

    update_object(home() / "trust.json", change)


def trust(path: str | Path | None = None, *, revoke: bool = False, check: bool = False) -> bool | None:
    """Trust a project: use its settings, instructions, skills, agents, plugins, MCP servers and `.env`.

    The trust ends when one of the files that can run code or change settings changes. An untrusted project can
    only make settings stricter. An address for a provider in its settings is asked about on its own.

    Args:
        path: A folder of the project. The default is the current project.
        revoke: End the trust, and do not ask about this project again.
        check: Change nothing.

    Returns:
        True when the project is trusted, False when the person said no, None when it is not decided or a file changed.

    Warns:
        UserWarning: The project gives an address for a provider that you have not allowed yet.

    Raises:
        ConfigError: The folder is the home directory or does not exist.
        PermissionDenied: Code run by the model called it.

    Examples:
        >>> pyptr.trust()
        True
    """
    if not check:
        _refuse_agent("pyptr.trust()")
    if path is not None and not Path(path).expanduser().is_dir():
        raise ConfigError(f"{path} is not a folder.")
    root = project_root(None if path is None else Path(path).expanduser())
    if root is None:
        raise ConfigError("The home directory is not a project and cannot be trusted as one.")
    if not check:
        store_trust(root, not revoke)
        for address in new_addresses(root):
            warnings.warn(ADDRESS_TEXT.format(*address), stacklevel=2)
    return trust_state(root)[0]


def consent(provider: str) -> bool:
    """Whether the person allowed sending prompts and session context to this provider."""
    try:
        given = read_object(home() / "settings.json").get("consent")
    except ConfigError:
        return False
    return isinstance(given, dict) and given.get(provider) is True


def set_consent(provider: str, ok: bool = True) -> None:
    """Store the person's consent for a provider in the user settings, or take it back."""
    _refuse_agent("consent")
    if not _PROVIDER_ID.fullmatch(provider):
        raise ConfigError(f'"{provider}" is not a provider name.')

    def change(raw: dict[str, Any]) -> None:
        given = raw["consent"] if isinstance(raw.get("consent"), dict) else {}
        raw["consent"] = {name: value for name, value in given.items() if name != provider} | (
            {provider: True} if ok else {}
        )

    update_object(home() / "settings.json", change)


# ---------------------------------------------------------------- who is there


def can_ask() -> bool:
    """Whether a person can answer a question now: a terminal, or a notebook whose client allows input.

    The setting `interactive` overrides it.
    """
    forced = get("interactive")
    if forced is not None:
        return forced
    ipython = sys.modules.get("IPython")
    kernel = getattr(ipython.get_ipython(), "kernel", None) if ipython else None
    if kernel is not None:
        return bool(getattr(kernel, "_allow_stdin", False))
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (AttributeError, ValueError):  # not a real stream, or closed
        return False
