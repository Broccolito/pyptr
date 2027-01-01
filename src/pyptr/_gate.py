"""The permission gate: what agent code and tools may do, who is asked, and the hook that watches code run.

`check_code`, `check_tool` and `check_command` judge a call before it runs, `decide` asks the person, and `armed`
watches the real operations while code runs, with their real paths and commands, however the code spelled them.
Advisory, not a sandbox: compiled code and other processes are not seen.
"""

from __future__ import annotations

import ast
import builtins
import glob
import json
import linecache
import os
import re
import shlex
import site
import sys
import sysconfig
import tempfile
import threading
import time
import types
import warnings
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from functools import cached_property, lru_cache, wraps
from itertools import dropwhile, islice, pairwise, takewhile
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast
from urllib.parse import unquote, urlsplit

from . import _config, _lane, _redact, _registry
from ._errors import ConfigError, Denied, PermissionDenied, PyptrError
from ._lane import CODE_PREFIX
from ._types import Answer, Approval

MODES = ("plan", "manual", "edits", "auto", "yolo")
LABELS = ("read-only", "local", "mutating", "dangerous", "critical")
_PYPTR = os.path.dirname(__file__) + os.sep

# ---------------------------------------------------------------- texts

POLICY_TEXT = (
    "Refused in every mode: ending or pausing Python, reading the keyboard, showing the whole environment or a "
    "secret, and changing pyptr's own configuration, consent, trust or stored credentials.",
    "Your own policies and rules come next: deny wins, then ask, then allow.",
    "Every mode asks before deleting the project, the home folder, a top-level or temporary folder, a protected file "
    "or a file outside the project that this run did not make, or a path that the shell computes; before leaving the "
    "project folder; before clearing the namespace; before disk and power commands; and "
    "before connecting after using a secret.",
    "Every mode but yolo asks before changing a disk, a file that configures Python, git, the shell or ssh, or a "
    "plugin, agent, skill or prompt of the project; before changing HOME or a variable from which pyptr takes the key, "
    "the address or the folder of a model provider; and before reading a secret: a variable or a file whose name says "
    "that it holds keys.",
    "auto and yolo run everything else.",
    "manual runs what only reads and assigns new names, and asks once for any other code. That yes covers what the "
    "code then does, except what auto asks about.",
    "edits is manual, and the write and edit tools run without asking inside the project and the temporary folder, "
    "except on instruction files such as AGENTS.md.",
    "plan runs what only reads and assigns new names, and refuses the rest without asking.",
)
MODES_TEXT = (
    "The permission mode, stated in the latest <mode> block, decides what needs the user's approval: plan "
    "(read-only), manual (everything not known to be read-only), edits (Python code and changes outside the project) "
    "or auto (only critical actions). The harness asks for approval itself; if an action is denied, do not work "
    "around it: say what you need and why."
)
_AUTO_TEXT = (
    "Auto mode is on: actions run without approval, except critical ones such as deleting the project. Keep going "
    "until the task is done; ask only if the request is ambiguous."
)
MODE_TEXT = {
    "plan": "Plan mode is on: read-only. Explore with read and python (peter.grep, peter.find, peter.ls); only code "
    "known to be read-only runs, and you may assign only new names, which are discarded. File writes are refused. "
    "{ask}End your answer with one <proposed_plan> block: goal, numbered steps naming the functions and objects "
    "involved, files that will change, and how the result will be checked. Nothing runs until the user approves or "
    "switches mode.",
    "manual": "Manual mode is on: the user approves each action that changes a file or an object. Group related "
    "changes into one call so there is one approval, and say in one line what the call will change.",
    "edits": "Edits mode is on: file edits inside the project are applied without asking; code that changes objects, "
    "and anything outside the project, still needs approval.",
    "auto": _AUTO_TEXT,
    "yolo": _AUTO_TEXT,
}
PLAN_ASK_TEXT = "Use the ask tool when an open choice would change the plan. "
NOBODY_MODE_TEXT = (
    "No one can answer questions or approvals in this run, so actions that need approval are refused. State your "
    "assumptions instead of asking."
)
STOP_MODE_TEXT = NOBODY_MODE_TEXT.replace(
    "actions that need approval are refused", "an action that needs approval ends it"
)
DENIED_TEXT = "Permission denied: {}. Explain what you need or choose another approach."
DECLINED_TEXT = (
    'The user declined this call and said: "{}". This is the user\'s own instruction: do that instead; any call it '
    "needs is approved separately."
)
NOBODY_TEXT = (
    "Permission denied: {}; no one can approve this action in this run. Choose an approach that needs no approval, or "
    "report what you need."
)
STOP_TEXT = "Permission denied: approval is needed and no one can answer in this run. The run stops here."
BEFORE_TEXT = " Nothing in this call ran."
DURING_TEXT = " The lines before it have run."
PLAN_TEXT = "plan mode is read-only: describe this change in your plan instead of performing it"
RULE_TEXT = "Invalid permission rule {!r}: expected a rule such as write(results/**), python(fn:os.remove) or level<=1."
PATH_RULE_TEXT = (
    "Invalid permission rule {!r}: a path knows *, ** and ?, not {{a,b}} or [ab]. Write one rule for each alternative; "
    "? stands for one such character."
)

# ---------------------------------------------------------------- records

Kind = Literal["read", "write", "delete", "spawn", "net", "chdir", "env", "stdin", "exit", "sql", "tool"]


@dataclass
class Verdict:
    """What happens with a call: it runs, a person is asked, or it is refused."""

    action: Literal["allow", "ask", "deny"]
    reason: str = ""
    level: int = 0
    summary: str = ""
    rule: str | None = None  # the rule "always" would save


@dataclass
class Op:
    """One operation. `target` is a real path, a command, host:port, a variable or a tool; `detail` the rest of it."""

    kind: Kind
    target: str
    detail: str = ""


@dataclass
class Risk:
    """How far code reaches: `level` 0 (read-only) to 4 (critical), and `rows`, the parts that make it so.

    A row has its own `level`, its `kind` (read, write, delete, object and so on), its `target` (such as a real
    path), the `names` of the functions that do it, and its `text` in the code.
    """

    level: int
    label: str
    rows: list[Row]

    @property
    def reasons(self) -> list[str]:
        """The parts as text, each once."""
        return list(dict.fromkeys(f"[{row.level} {row.kind}] {row}" for row in self.rows))

    def __str__(self) -> str:
        return "\n  ".join([f"risk {self.level} ({self.label})", *self.reasons])


@dataclass
class Row:
    """One flagged part of a call, which rules are matched against."""

    level: int
    kind: str  # the kind of an Op, or call, object, dynamic, secret
    target: str = ""
    names: tuple[str, ...] = ()  # the functions that do it
    commands: tuple[str, ...] = ()  # the command that does it, as sh(...) rules see it
    text: str = ""  # as the code or the command has it
    why: str = ""  # why it needs a person

    def __str__(self) -> str:
        return self.text or self.target


@lru_cache(maxsize=1)
def table() -> dict[str, Any]:
    """Commands and functions with their risk, from data/risk.json."""
    data = json.loads(Path(__file__).with_name("data").joinpath("risk.json").read_text("utf-8"))
    data["levels"] = {name: int(level) for level, names in data["commands"].items() for name in names}
    data["programs"] = {*data["levels"], *(p for key in ("managers", "wrappers", "delete", "dumps") for p in data[key])}
    data["kinds"] = {name: kind for kind, names in data["functions"].items() for name in names}
    lines = Path(__file__).with_name("data").joinpath("readonly.txt").read_text("utf-8").splitlines()
    data["readonly"] = frozenset(word for line in lines if not line.startswith("#") for word in line.split())
    return data


# ---------------------------------------------------------------- rules

_RULE = re.compile(r"(?:level\s*<=\s*([0-4])|(python|sh|sql|read|write|net|mcp)\((.+)\))", re.DOTALL)
_CATEGORIES = "read|write|delete|spawn|net|chdir|env|stdin|exit|sql|tool|call|object|dynamic|secret|clear"
_WORDS = {"fn": r"[\w.*]+", "category": f"({_CATEGORIES})", "secret": r"\w+"}
_WINDOWS = sys.platform == "win32"


def _glob(text: str) -> str:
    return re.escape(text).replace(r"\*", ".*")


@dataclass(frozen=True)
class Rule:
    """One permission rule: its text, its list (allow, ask or deny) and the settings layer it comes from."""

    text: str
    action: str
    scope: str = "session"

    def __post_init__(self) -> None:
        if not (match := _RULE.fullmatch(self.text.strip())):
            raise ConfigError(RULE_TEXT.format(_redact.redact(self.text)))
        level, tool, spec = match.groups()
        lists = (rf"{key}: *{word}( *, *{word})* *" for key, word in _WORDS.items())
        valid = {"python": "|".join(lists), "mcp": r"\*|.+\..+"}
        if tool in valid and not re.fullmatch(valid[tool], spec):  # a rule that never matches protects nothing
            raise ConfigError(RULE_TEXT.format(_redact.redact(self.text)))
        if tool in ("read", "write") and re.search(r"[{[]", spec):
            raise ConfigError(PATH_RULE_TEXT.format(_redact.redact(self.text)))
        object.__setattr__(self, "_parts", (level, tool, spec))

    def matches(self, row: Row, root: Path | None) -> bool:
        """Whether the rule speaks about this part of a call."""
        level, tool, spec = self._parts  # type: ignore[attr-defined]
        fold = 0 if self.action == "allow" else re.IGNORECASE  # another spelling is never allowed and always caught
        if level is not None:
            return row.level <= int(level)
        kinds = {row.kind, "read"} if row.kind == "secret" and os.path.isabs(row.target) else {row.kind}
        if row.kind == "net" and row.target in os.environ:  # a command sends this variable
            kinds.add("secret")
        if tool == "python":
            key, _, listed = spec.partition(":")
            words = [word.strip() for word in listed.split(",")]
            if key == "category":
                return not kinds.isdisjoint(words)
            if key == "secret":
                return "secret" in kinds and row.target in words
            ends = [name.rpartition(".")[2] for name in row.names]
            return any(re.fullmatch(_glob(word), name) for word in words for name in (*row.names, *ends))
        if tool == "sh":
            glob = _glob(spec[:-2]) + "( .*)?" if spec.endswith(" *") else _glob(spec)
            return any(re.fullmatch(glob, text, re.DOTALL | fold) for text in row.commands)
        if tool == "sql":
            return row.kind == "sql" and row.target.upper() in [word.strip().upper() for word in spec.split(",")]
        if tool == "net":
            return row.kind == "net" and bool(re.fullmatch(_glob(spec), _host(row.target), re.IGNORECASE))
        if tool == "mcp":
            server, _, name = row.target.removeprefix("mcp__").partition("__")
            return row.target.startswith("mcp__") and bool(re.fullmatch(_glob(spec), f"{server}.{name}"))
        if kinds.isdisjoint(("read",) if tool == "read" else ("write", "delete")):
            return False
        path, (names, rest) = row.target.replace(os.sep, "/"), _path_glob(spec, str(root or os.getcwd()))
        below = re.escape(path.removesuffix("/_").rstrip("/") + "/")  # `/_`: something in it, which `find` finds
        # to delete or move a folder takes what is in it
        takes = self.action != "allow" and bool(path) and (row.kind == "delete" or path.endswith("/_"))
        return any(
            re.fullmatch(re.escape(name) + rest, path, fold) or (takes and re.match(below, f"{name}/", fold))
            for name in names
        )

    def allows(self, row: Row, root: Path | None) -> bool:
        """Whether an allow rule covers this part. A secret needs a rule that itself names one."""
        _, tool, spec = self._parts  # type: ignore[attr-defined]
        names = secret_file(spec.replace("*", "x")) if tool == "read" else (spec or "").startswith("secret:")
        named = row.kind == "secret" and names
        return (row.level < 4 or named) and self.matches(row, root)


@lru_cache(maxsize=256)
def _path_glob(glob: str, folder: str) -> tuple[set[str], str]:
    """The names of the folder or file that a glob begins with, and a regular expression for the rest of real paths.

    A glob without a slash is a file name anywhere in `folder`, the project.
    """
    base = os.path.realpath(folder).replace(os.sep, "/").rstrip("/") + "/"
    glob = os.path.expanduser(glob)
    if not os.path.isabs(glob):
        glob = base + ("" if "/" in glob else "**/") + glob.removeprefix("./")
    fixed = re.split(r"[*?]", glob)[0]
    fixed = fixed if fixed == glob else fixed[: fixed.rfind("/")]
    pieces = {"/**/": "/(?:.*/)?", "/**": "(?:/.*)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    parts = re.split(r"(/\*\*/|/\*\*$|\*\*|\*|\?)", glob[len(fixed) :].replace(os.sep, "/"))
    names = {name.replace(os.sep, "/") for name in (fixed, os.path.realpath(fixed))}  # both names of a link
    return names, "".join(pieces.get(part) or re.escape(part) for part in parts)


class Rules(list[Rule]):
    """Permission rules. Deny and ask rules match any part of a call; allow rules must cover all of it."""

    def hit(self, action: str, rows: Iterable[Row], root: Path | None) -> Rule | None:
        rows = list(rows)
        return next((r for r in self if r.action == action and any(r.matches(row, root) for row in rows)), None)

    def cover(self, rows: Iterable[Row], root: Path | None) -> bool:
        rows = [row for row in rows if row.level]
        allow = [rule for rule in self if rule.action == "allow"]
        return bool(rows) and all(any(rule.allows(row, root) for rule in allow) for row in rows)

    def __repr__(self) -> str:
        return "\n".join(f"{r.action:<6}{r.text}  [{r.scope}]" for r in self) or "No permission rules."


def rules(*, scope: str | None = None) -> Rules:
    """The permission rules in force, or those of one settings layer.

    Raises:
        ConfigError: A settings file cannot be read or holds a value that is not valid, such as a text that is no rule.
    """
    if scope is None:
        _config.check_files()
    out = Rules()
    for action in ("deny", "ask", "allow"):
        for layer, texts in _config.layers(f"permissions.{action}"):
            for text in texts if scope in (None, layer) else ():
                try:
                    out.append(Rule(text, action, layer))
                except ConfigError:
                    raise ConfigError(
                        f"The {action} rule {text!r} in the {layer} settings is not a rule.",
                        hint="Correct or remove the file. pyptr starts no run with settings it cannot read, because a "
                        "rule in them would be lost.",
                    ) from None
    return out


def permissions(
    *,
    allow: str | Iterable[str] | None = None,
    ask: str | Iterable[str] | None = None,
    deny: str | Iterable[str] | None = None,
    remove: str | Iterable[str] | None = None,
    scope: str = "project",
) -> Rules:
    """Show or change the permission rules.

    Without scope=, a rule is saved in the project's settings (.pyptr/settings.json) and stays for later sessions;
    scope="session" keeps it for this process only.

    A rule is `write(results/**)`, `read(~/data/**)`, `sh(git push*)`, `python(fn:os.remove)`,
    `python(category:net)`, `python(secret:LAB_API_KEY)`, `sql(select)`, `net(*.example.org)`,
    `mcp(github.search_issues)` or `level<=1`.
    The categories are read, write, delete, spawn, net, chdir, env, sql, tool, call, object, dynamic and secret.
    Deny wins over ask, and ask over allow. An allow rule never covers what every mode asks about, and covers the
    reading of a secret only when it names it, as `read(.env)` and `python(secret:LAB_API_KEY)` do.

    Args:
        allow: Rules for what runs without asking.
        ask: Rules for what a person is asked about.
        deny: Rules for what is refused.
        remove: Rules to take out of the scope.
        scope: Where a change is kept: "project" (used once the project is trusted), "user" or "session" (this
            process).

    Returns:
        The rules in force.

    Raises:
        ConfigError: A rule or the scope is not valid. Nothing is changed then.
        PermissionDenied: Code that the model wrote tried to change a rule.

    Examples:
        >>> pyptr.permissions(allow="write(results/**)", scope="session")
        allow write(results/**)  [session]
    """

    def listed(value: str | Iterable[str] | None) -> list[str]:
        return [text.strip() for text in ([value] if isinstance(value, str) else value or [])]

    gone = listed(remove)
    changes = {}
    for action, value in (("allow", allow), ("ask", ask), ("deny", deny)):
        new = [Rule(text, action).text for text in listed(value)]
        if new or gone:
            old = _stored(scope, action)
            changes[f"permissions.{action}"] = [
                r for r in dict.fromkeys(old + new) if r not in gone or r in new
            ] or None
    if changes:
        _config.config(scope=scope, **changes)
    return rules()


def _stored(scope: str, action: str) -> list[str]:
    """The rules a scope holds, also those of a project that is not trusted."""
    if scope == "session":
        return next((list(texts) for layer, texts in _config.layers(f"permissions.{action}") if layer == scope), [])
    folder = _config.home() if scope == "user" else _config.project_dir()
    raw = _config.read_object(folder / "settings.json") if folder else {}
    group = raw.get("permissions")
    found = raw.get(f"permissions.{action}") or (group.get(action) if isinstance(group, dict) else None)
    return [text for text in found if isinstance(text, str)] if isinstance(found, list) else []


# ---------------------------------------------------------------- places

_CONTROL = re.compile(  # files that configure pyptr, git, Python, the shell or ssh
    r"(^|/)(\.pyptr|\.pyptr/(mcp\.json|\.env|SYSTEM\.md|(plugins|agents|skills|prompts)(/.*)?)"
    r"|\.git/(modules/.+/)?(config(\.worktree)?|hooks(/.*)?)|\.gitconfig|\.config/git/.*|\.ssh(/.*)?"
    r"|(site|user)customize\.py|(site|dist)-packages/[^/]+\.pth"
    r"|\.(bashrc|bash_profile|bash_login|bash_logout|profile|zshrc|zshenv|zprofile|zlogin|zlogout)|\.config/fish/.*"
    r"|\.ipython/profile_[^/]+/startup/.*)$",
    re.IGNORECASE,
)
_EXTRAS = re.compile(r"(^|/)\.pyptr/(plugins|agents|skills|prompts)(/|$)", re.IGNORECASE)  # free to read and to run
_PROTECTED = re.compile(
    r"(^|/)(\.git|\.secrets|\.ssh|\.codex|\.claude|\.aws|\.gnupg)(/|$)"
    r"|(^|/)([^/]*\.env|\.env\.[^/]*|\.netrc|uv\.lock|poetry\.lock)$",
    re.IGNORECASE,
)
_INSTRUCTIONS = re.compile(r"(^|/)((AGENTS|CLAUDE)(\.\w+)?|\.pyptr/[^/]+)\.md$", re.IGNORECASE)  # of later sessions
_SECRET_FILE = re.compile(
    r"(^|/)([^/]*\.env(\.[\w-]+)?|\.Renviron|\.netrc|_netrc|\.pgpass|\.pypirc|auth\.json|\.?credentials(\.json)?"
    r"|\.git-credentials|\.npmrc|\.envrc|\.my\.cnf|\.databrickscfg|\.boto|\.s3cfg|kaggle\.json|rclone\.conf"
    r"|secrets\.toml|kubeconfig|\.config/gh/hosts\.yml|\.?huggingface/token"
    r"|id_(rsa|dsa|ecdsa|ed25519)|[^/]+\.(pem|key|p12|pfx))$"
    r"|(^|/)(\.ssh|\.aws|\.gnupg|\.kube|\.docker|\.config/gcloud|\.secrets)(/|$)"
    r"|^(/var)?/run/secrets(/|$)|^/etc/g?shadow-?$",
    re.IGNORECASE,
)
_PUBLIC = re.compile(  # the name says that it is the public half of a key, or a template without values
    r"\.pub$|(^|[/._-])pub(lic)?[._-]?(key)?\.(pem|key)$|(example|sample|template)\.env$|\.env\.(example|sample|template)$",
    re.IGNORECASE,
)
# the names the hook looks at closely
_SPECIAL = re.compile(_SECRET_FILE.pattern + r"|environ$|^(tty|token|hosts\.yml|g?shadow-?)$", re.IGNORECASE)
_TRUST_STORE = re.compile(r"/certs/[^/]+\.pem$|(cert|bundle)\.pem$", re.IGNORECASE)  # public, in a folder of the system
_CREDENTIALS = re.compile(r"/(auth\.json|serve/[^/]*)$", re.IGNORECASE)
_DEVICE = re.compile(r"(/dev/(null|zero|full|u?random|std\w+|fd/.*|pt.*|tty.+)|nul|\\\\\.\\nul)$", re.IGNORECASE)
_SHARED = "/dev/shm"  # of Linux: the memory that processes share, as a folder like any other
_SYSTEM = ("/System", "/Library", "/usr", "/etc", "/opt", "/var/db", "/sys", "/proc", "/bin", "/lib", "/nix")
_DATA_VOLUME = "/System/Volumes/Data"  # of macOS: every file of a user has a second path below it
_CACHES = ("~/.cache", "~/Library/Caches", "~/.matplotlib", "~/.config/matplotlib")


def secret_file(path: str) -> bool:
    """Whether a file with this path usually holds keys."""
    path = path.replace(os.sep, "/")
    return bool(_SECRET_FILE.search(path)) and not _PUBLIC.search(path)


def real_path(path: str, *, link: bool = False) -> str:
    """The real path. `link`: the last part keeps its name, as when it is deleted. No path at all stays as it is."""
    try:
        path = os.path.expanduser(path)
        if link:  # what is above a link, and the folder `link/`, are where it leads to
            folder, name = os.path.split(path)
            path = os.path.abspath(os.path.join(os.path.realpath(folder), name))
        else:
            path = os.path.realpath(path)
        size = len(_DATA_VOLUME)
        second = sys.platform == "darwin" and path[: size + 1].casefold() == f"{_DATA_VOLUME}/".casefold()
        return path[size:] if second else path
    except ValueError:
        return path


def is_inside(path: str, folders: Iterable[str]) -> bool:
    return any(path == folder or path.startswith(folder.rstrip(os.sep) + os.sep) for folder in folders)


def _upwards(path: str) -> Iterator[str]:
    """The path, and each folder above it but the top one."""
    while path != (above := os.path.dirname(path)):
        yield path
        path = above


class Folders:
    """The folders that decide how much an operation matters."""

    def __init__(self, root: Path | None) -> None:
        def real(*paths: str | None) -> tuple[str, ...]:
            return tuple({real_path(path) for path in paths if path})

        env = os.environ.get
        self.root = os.path.realpath(root) if root else None
        self.home = os.path.realpath(os.path.expanduser("~"))
        self.pyptr = os.path.realpath(_config.home())
        self.settings = os.path.realpath(os.path.join(self.root or self.home, ".pyptr", "settings.json"))
        self.startup = real(env("PYTHONSTARTUP"))
        temporary = None
        with suppress(FileNotFoundError):  # a read-only file system may have none
            temporary = tempfile.gettempdir()
        self.temps = real(temporary, _SHARED, env("XDG_CACHE_HOME"), env("MPLCONFIGDIR"), *_CACHES)
        packages = site.getsitepackages() if hasattr(site, "getsitepackages") else []
        packages += [sysconfig.get_path(name) for name in ("stdlib", "platstdlib", "purelib", "platlib")]
        self.libraries = (*real(*packages), *packages)
        self.readable = (*self.libraries, *real(sys.prefix, sys.base_prefix, *_SYSTEM))

    def _below(self, path: str) -> tuple[bool, str]:
        """Whether the path is in the project, and the part that decides: there only what is below its folder."""
        ours = bool(self.root) and is_inside(path, [self.root or ""])
        return ours, (path[len(self.root or "") :] if ours else path).replace(os.sep, "/")

    def of(self, path: str) -> str:
        """pyptr, control, critical, protected, project, temp, library or outside. The first that fits counts."""
        ours, below = self._below(path)
        fold = str.casefold
        settings = fold(path) == fold(self.settings) or fold(below).endswith("/.pyptr/settings.json")
        if settings or is_inside(fold(path), [fold(self.pyptr)]):
            return "pyptr"
        disk = path.startswith("/dev/") and not _DEVICE.match(path) and not is_inside(path, [_SHARED])
        if disk or _CONTROL.search(below) or path in self.startup:
            return "control"
        if (
            path == self.root
            or path in self.temps
            or is_inside(self.home, [path])
            or is_inside(self.pyptr, [path])
            or os.path.dirname(path) in (path, os.sep)
        ):
            return "critical"
        if _PROTECTED.search(below):
            return "protected"
        if ours:
            return "project"
        if is_inside(path, self.temps):
            return "temp"
        return "library" if is_inside(path, self.readable) else "outside"

    def secret(self, path: str) -> bool:
        """Whether this is a file with keys that is there. Those of packages and the system's trust stores are public."""
        below = self._below(path)[1]
        if not (secret_file(below) and os.path.lexists(path)) or (os.path.isdir(path) and not secret_file(below + "/")):
            return False
        real = real_path(path)
        installed = is_inside(real, self.libraries) or "/site-packages/" in real.replace(os.sep, "/")
        return not (installed or (is_inside(real, self.readable) and _TRUST_STORE.search(path.replace(os.sep, "/"))))

    def judged(self, path: str, real: str | None = None, *, read: bool = False) -> str:
        """The path that decides: the name, when it is that of a protected file and a link elsewhere, else the target.

        `read`: when one of the two is a secret file, that one.
        """
        real = real_path(path) if real is None else real
        name = os.path.abspath(os.path.expanduser(path))
        if read and (secret := next((x for x in (real, name) if self.secret(x)), "")):
            return secret
        return name if name != real and self.of(name) in ("pyptr", "control", "protected") else real


# ---------------------------------------------------------------- commands

_SHELL_VARIABLE = re.compile(r"\$\{?(\w+)")
_VARIABLE = re.compile(r"\$(\w+)|\$\{(\w+)[^}]*\}")
_INNER = r"""\$\((?:'[^']*'|"[^"]*"|[^()'"])*\)"""  # the $(grep "a b" c) of "$(grep "a b" c)"
_STREAM = re.compile(  # texts, the end of a line, also of one that goes on, $'a\nb', the 2 of 2>, and comments
    rf"""(?s)('[^']*'|\\[^\n])|("(?>\\.|{_INNER}|[^"\\])*")|\\?\n|\$('(?:\\.|[^'\\])*'|(?="))"""
    r"""|(?<![^\s;&|(])(?<!\\ )(?:\d+(?=[<>])|\#[^\n]*)"""
)
_QUOTED_SIGNS = re.compile(r"""^(?:\\|(['"]))([();<>|&`]+)(?(1)\1)$""")
_SUBSTITUTED = re.compile(r"(?<!\\)\$\((?!\()((?:[^()]|\([^()]*\))*)(?:\)|$)")  # $(command)
_SPELLINGS = {  # and the usual one: `command`, the folder, and the folder before it
    r"((?<![^\s;&|('])#.*)|(?<!\\)\\\n": r"\1",  # a line written on two; a comment never goes on in the next line
    r"\\(?=\$[\w{'(])": "",  # the shell of `sh -c "rm \"\$X\""` reads the variable
    r"(?<!\\)`([^`]*)`": r"$(\1)",
    r"\$\(pwd\)|(?<=[\s=<>])~\+(?![^/\s;&|)'\"])": "$PWD",
    r"(?<=[\s=<>])~-(?![^/\s;&|)'\"])": "$OLDPWD",
}
_INTERPRETER = re.compile(r"python[\d.]*|uvx?|rscript|julia|node|ruby|(ba|z)?sh")
_HERE_TEXT = re.compile(
    r"^([^\n]*?)<<-?\s*(['\"]?)(\w+)\2([^\n]*)\n((?:.*?\n)??)[ \t]*\3(?=[ \t]*$|\\?['\"])", re.DOTALL | re.MULTILINE
)


class _Simple(NamedTuple):
    """One program of a command line, its folder, and the files the shell writes for it."""

    words: list[str]
    cwd: str
    writes: list[str]


def _without_text(here: re.Match[str]) -> str:
    """A command without the text that follows it, unless a shell reads that. The commands inside the text stay."""
    # the command that it is for, as in `sh -c 'ls; cat <<E`; a shell may run what `$(cat <<E)` gives
    begun = re.sub(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*\"""", lambda quoted: re.sub(r"\W", " ", quoted[0]), here[1])
    begun = begun if "$(" in begun else re.split(r"""[;|](?!\s*(?:}|done\b|fi\b))|&&|\s['"]""", begun)[-1]
    if _program_in(f"{begun} {here[4].partition('|')[2]}", table()["shells"]):  # sh <<E, or cat <<E | sh
        return f"{here[1]}{here[4]}\n({here[5]})"  # a shell of its own
    return " ; ".join([here[1] + here[4], *([] if here[2] else _SUBSTITUTED.findall(here[5]))])


def _read(part: re.Match[str]) -> str:
    """What `_STREAM` finds, for the lexer: a quoted operator such as the `\\(` of `find` is marked as a word."""
    double = re.sub(_INNER, lambda inner: re.sub(r'["\\]', r"\\\g<0>", inner[0]), part[2] or "")  # it is one text
    plain = re.sub(r"\\([nt'\"\\])", lambda x: {"n": "\n", "t": "\t", "'": "'\\''"}.get(x[1], x[1]), part[3] or "")
    return " ; " if part[0] == "\n" else _QUOTED_SIGNS.sub("'\0\\2'", part[1] or double or plain)


def simple_commands(command: str | Sequence[str], cwd: str, before: str = "$") -> Generator[_Simple, None, str]:
    """The programs a command starts, those behind `sudo` and `sh -c` too. Returns the folder where it ends.

    `before`: the folder of `cd -`. `$` is one that only the shell knows.
    """
    if not isinstance(command, str):
        yield from _opened([str(word) for word in command], cwd, [])
        return cwd
    for other, usual in _SPELLINGS.items():
        command = re.sub(other, usual, command)
    command = _STREAM.sub(_read, _HERE_TEXT.sub(_without_text, command))
    lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&`")
    # on Windows a backslash is a part of a path
    lexer.whitespace_split, lexer.commenters, lexer.escape = True, "", "" if _WINDOWS else "\\"
    try:
        tokens = list(lexer)
    except ValueError:  # an open quote: read it roughly
        tokens = re.sub(r"([;&|<>()`]+)", r" \1 ", re.sub("[\"']", "", command).replace("\n", ";")).split()
    words: list[str] = []
    writes: list[str] = []
    pushed: list[str] = []  # the folders that `popd` goes back to
    ahead, outer, said = "", [], ""
    assigned: set[str] = set()  # the shell gives these variables another value than this process has
    for token in [*tokens, ";"]:
        if token and not set(token) - set("();<>|&`"):
            ahead = token if set(token) & set("<>") and "(" not in token else ""  # <(command) is no redirect
            if not ahead and (words or writes):
                words = yield from _opened(_bare(words), cwd, writes, said)
                if token[0] == "|" and program_of(words) in ("echo", "printf"):
                    said = " ".join(dropwhile(lambda word: word.startswith("-"), words[1:]))
                    said = said.replace("\\n", "\n").replace("\\t", "\t")
                elif token[0] != "|" or program_of(words) not in ("cat", "tee"):  # those pass it on
                    said = ""
                if program_of(words) in ("cd", "pushd", "popd"):
                    to = words[-1] if len(words) > 1 else "~" if words[0] == "cd" else (pushed or ["$"])[0]
                    pushed = [cwd] * (words[0] == "pushd") + pushed[words in (["pushd"], ["popd"]) :]
                    to = before if to == "-" else "$" if re.match(r"[+-]\d", to) else _joined(cwd, to)
                    # `$/..` may be anywhere; after `cd -P link`, `..` is the folder above its target
                    cwd, before = to if "$" in to else (real_path if "-P" in words else os.path.abspath)(to), cwd
                words, writes = [], []
            for sign in token:  # what a subshell does to the folder ends with it
                if sign == "(":
                    outer.append((cwd, before, pushed))
                elif sign == ")" and outer:
                    cwd, before, pushed = outer.pop()
            continue
        token = _VARIABLE.sub(lambda m: "$" if (m[1] or m[2]) in assigned else m[0], token.replace("\0", ""))
        assigned.update(re.findall(r"^(\w+)=", token))
        for inner in _SUBSTITUTED.findall(token):  # it may move, so its $OLDPWD is its own
            yield from simple_commands(inner, cwd, before)
        token = re.sub(r"\$(OLDPWD\b|\{OLDPWD\})", lambda _: before, token)  # noqa: B023
        said = token if ahead == "<<<" else said
        if ahead:
            if ahead in ("<", "<>"):
                yield _Simple(["<", token], cwd, [])
            if ">" in ahead and not (ahead.endswith("&") and re.fullmatch(r"\d+|-", token)):
                writes.append(token)
            ahead = ""
        else:
            words.append(token)
    return cwd


def _bare(words: list[str]) -> list[str]:
    """The words from the program on."""
    while words and (words[0] in (*table()["shell_words"], "function") or re.match(r"\w+=", words[0])):  # X=1 make
        words = words[2 if words[0] == "function" else 1 :]
    return words


def _opened(words: list[str], cwd: str, writes: list[str], said: str = "") -> Generator[_Simple, None, list[str]]:
    """The programs that words start, with `said` as their input. Returns the words that the shell itself runs."""
    known = table()
    name = program_of(words)
    if name == "eval":
        yield _Simple(words, cwd, writes)
        to = yield from simple_commands(" ".join(words[1:]), cwd)
        return words if to == cwd else ["cd", "-" if to == "$" else to]  # it moves the shell itself
    if name == "trap":
        yield from simple_commands(next((word for word in words[1:] if not word.startswith("-")), ""), cwd)
    if name in known["wrappers"]:
        rest = [
            i
            for i, word in enumerate(words)
            if i and not re.fullmatch(r"-.*|\w+=.*|[\d.]+[smhd]?", word, re.DOTALL) and words[i - 1] not in _WITH_VALUE
        ]
        named = [i for i in rest if program_of(words[i:]) in known["programs"]]
        if rest:
            at = (named or rest)[0]
            inner = words[at:]
            if name in ("xargs", "parallel"):  # paths nobody knows yet, in the place of a sign or as the last words
                sign = (re.findall(r"(?:-\w*[IJ] ?|--replace=)(\S+)", " ".join(words[:at])) or ["{}"])[0]
                inner = [word.replace(sign, "${}") for word in inner]
                if "${}" not in " ".join(inner) and _program_in(" ".join(inner), (*known["delete"], *known["move"])):
                    inner.append("$@")
                inner = ["sh", "-c", " ".join(inner)] if name == "parallel" else inner  # a shell reads its words again
            inner = yield from _opened(inner, cwd, writes, said)
            if name in ("sudo", "su", "doas"):
                yield _Simple(words[:1], cwd, [])
            return inner if name in ("builtin", "command", "time") else words  # the others start a process
    if name in known["shells"]:
        flag = next((i for i, word in enumerate(words) if re.fullmatch(r"-\w*c|-c\w*|/[cC]|-[cC]ommand", word)), None)
        if flag is not None and len(words) > flag + 1:
            text = " ".join(words[flag + 1 :]) if words[flag].startswith("/") else words[flag + 1]
            yield from simple_commands(text, cwd)
            if writes:
                yield _Simple([], cwd, writes)
            return words
        yield from simple_commands(said, cwd)  # echo 'rm x' | sh
    if name == "find":
        for i, word in enumerate(words):
            if word in ("-exec", "-execdir", "-ok", "-okdir"):
                sub = list(takewhile(lambda part: part not in (";", "+"), words[i + 1 :]))
                deletes = _program_in(" ".join(sub), known["delete"])  # also in the text of `sh -c`
                inside = _found(words) if deletes else [os.path.join(top, "_") for top in _find_tops(words)]
                if program_of(sub) not in known["delete"]:  # `$`: somewhere
                    looked = [re.sub(r"^\*", "_", b).rstrip("*") for a, b in pairwise(words) if a.endswith("name")]
                    inside += [f"$/{file}" for file in looked if secret_file(file)]
                for path in inside:
                    yield from _opened([part.replace("{}", path) for part in sub], cwd, [])
    if words or writes:
        yield _Simple(words, cwd, writes)
    return words


_WITH_VALUE = ("-u", "-C", "-g", "-I", "-s")  # options of wrappers whose next word is no program


def _program_in(text: str, programs: Iterable[str]) -> bool:
    return not set(re.findall(r"[\w.-]+", text)).isdisjoint(programs)


def _find_tops(words: list[str]) -> list[str]:
    after = dropwhile(lambda word: re.fullmatch("-[HLPEXdsx]+", word), words[1:])
    return list(takewhile(lambda word: not word.startswith(("-", "(", "!")), after)) or ["."]


_CHOOSING = ("-name", "-iname", "-path", "-ipath", "-regex", "-iregex", "-newer", "-mtime", "-mmin", "-size", "-empty")


def _found(words: list[str]) -> list[str]:
    """What a `find` that deletes takes: something in its folders, or without a test that chooses, the folders."""
    tops = _find_tops(words)
    return tops if set(words).isdisjoint(_CHOOSING) else [os.path.join(top, "_") for top in tops]


def program_of(words: Sequence[str]) -> str:
    return os.path.basename(words[0].replace("\\", "/")).lower().removesuffix(".exe") if words else ""


def expanded(cwd: str, word: str) -> str:
    """A word with the values of its variables. The `$PWD` of a shell is the folder it runs in, not Python's."""
    return os.path.expandvars(os.path.expanduser(re.sub(r"\$(PWD\b|\{PWD\})", lambda _: cwd, word)))


def _joined(cwd: str, word: str) -> str:
    """The path a word of a command names. A final `*` stands for the folder's content, so for the folder."""
    path = expanded(cwd, word.removeprefix("file://"))
    whole = path.rpartition("/")[2] in ("*", "**")
    return os.path.join(cwd, path.rstrip("*") if whole else path)


def _command_rows(command: str | Sequence[str], cwd: str, guard: Guard, *, holds: str = "") -> list[Row]:
    """What a command does: a row for each program, and one for each file or secret it names.

    `holds`: the code that runs it has used this secret, so its arguments may contain it.
    """
    known = table()
    rows: list[Row] = []
    text = command if isinstance(command, str) else " ".join(map(str, command))
    secrets = [name for name in _SHELL_VARIABLE.findall(text) if name in os.environ]
    programs = list(simple_commands(command, cwd))
    online = any(program_of(words) in known["network"] for words, _, _ in programs)
    heard = bool(guard.rules or _registry.policies())  # only they speak about files that are read, and about hosts
    for words, cwd, writes in programs:
        name, rest, line, folder, configured = program_of(words), words[1:], shlex.join(words), cwd, False
        if name == "git":  # git -C folder push
            while rest and rest[0].startswith("-"):
                option = rest[0].partition("=")[0]
                configured |= option in ("-c", "--config-env", "--exec-path")  # it may start any program
                if option == "-C" and len(rest) > 1:
                    folder = _joined(folder, rest[1])
                rest = rest[2 if rest[0] in ("-C", "-c", "--config-env") else 1 :]
        commands = tuple(dict.fromkeys((shlex.join([name, *rest]), line)))
        plain = [word for word in rest if not word.startswith("-")]
        into = _into(name, rest)
        if words and re.search(r"[/\\]", words[0]):  # ./date is not the one of the system
            configured |= guard.places.of(real_path(_joined(cwd, words[0]))) != "library"
        level = max(_program_level(name, rest, plain), 2 * (configured or bool(into)))
        ops: list[Op] = []
        named: list[Row] = []
        if name in known["dumps"] and (
            rest in ([], ["-p"], ["-0"]) or (name == "env" and not {"-i", "--help", "--version"} & set(rest))
        ):
            rows.append(Row(4, "env", "environment", text=line))
        if name == "printenv":
            secrets += plain
        if name == "find" and "-delete" in words:
            ops += _deletes(folder, _found(words))
        if name in known["delete"]:
            ops += _deletes(folder, plain)
        elif name in (*known["move"], *known["copy"]) and plain:
            moves = name in known["move"] or ("--remove-source-files" in rest and not _is_dry(rest))
            into = into or [word for word in plain[-1:] if word != "$@"]  # what `xargs mv` moves is among these
            ops += _deletes(folder, [word for word in plain if moves and word not in into])
            if name == "rsync" and any(re.match("--del(ete|$)", word) for word in rest) and not _is_dry(rest):
                ops += _deletes(folder, [f"{to}/" for to in into])  # what is in it, also behind a link
        elif name in known["change"] and level:
            into = into or plain
        elif name == "git" and plain[:1] == ["clean"] and not _is_dry(rest):
            kept = [word for option, word in pairwise(rest) if _option(option, "-e") or option == "--exclude"]
            ops += _deletes(folder, [word for word in plain[1:] if word not in kept] or ["."])
        elif name == "git" and plain[:1] == ["config"] and _sets_config(rest, plain):
            file = {"--global": "~/.gitconfig", "--system": "/etc/gitconfig"}
            into = [next((file[word] for word in rest if word in file), ".git/config")]
        folder = real_path(folder)  # for the rest `$/..` is the folder above, which it mostly is
        ops += _writes(folder, into, guard)
        changes = name != "find" and _has_option("writing", name, rest, plain)  # what `find` starts has its own rows
        script = _script(name, rest, plain)
        for option, word in zip(["", *rest], rest, strict=False):  # any word may name a file that configures something
            if option == "-i" and name in known["network"]:  # ssh reads the key for itself
                continue
            urls = re.findall(r"\w+://[^\s'\"<>()]+", word)
            is_host = name in known["network"] and word in plain and (name != "rsync" or ":" in word)
            for host in (urls or [word] * is_host) if heard else ():
                with suppress(ValueError):  # it is no host
                    named.append(Row(0, "net", _host(host), commands=commands, text=line))
            for path in _targets(folder, [word.rpartition("=")[2]]):
                real = real_path(path)
                if heard and os.path.lexists(path):
                    target = guard.places.judged(path, real, read=True)
                    named.append(Row(0, "read", target, commands=commands, text=line))
                if "/" in word or "." in word:
                    op = Op("write", guard.places.judged(path, real))
                    runs = _INTERPRETER.fullmatch(name) and _EXTRAS.search(op.target.replace(os.sep, "/"))
                    op.kind = "write" if level and not runs else "read"  # `python .pyptr/skills/x/run.py`
                    secret = op.kind == "read" and guard.places.secret(op.target)  # that is judged below
                    if (
                        (changes and word != script and not re.fullmatch(r"-\w*e", option))
                        or _refusal(op, guard.places)
                        or (guard.places.of(op.target) == "control" and not secret)
                    ):
                        ops.append(op)
        if words:
            rows.append(Row(level, "spawn", line, commands=commands, text=line, why=_ASKED_TEXT["spawn"]))
        for path in dict.fromkeys(_secrets_read(name, rest, folder, guard)):
            for kind in ("secret", "net") if online else ("secret",):
                rows.append(Row(4, kind, path, (), commands, text[:80], _ASKED_TEXT[kind].format(path)))
        rows += [_row(op, guard, commands=commands, text=line) for op in ops]
        rows += named
        shell = _writes(folder, writes, guard)  # these need a rule of their own
        rows += [_row(op, guard, text=f"{line} > {op.target}") for op in shell if not _DEVICE.match(op.target)]
    if holds and online:
        rows.append(Row(4, "net", holds, text=text[:80], why=_ASKED_TEXT["net"].format(holds)))
    for name in dict.fromkeys(secrets):
        if _redact.is_secret_name(name):
            kind = "net" if online else "secret"
            rows.append(Row(4, kind, name, text=f"${name}", why=_ASKED_TEXT[kind].format(name)))
    return rows


def _sets_config(rest: list[str], plain: list[str]) -> bool:
    """Whether `git config` changes a value, and does not only show some."""
    if plain[1:2] in (["get"], ["list"]) or any(word in ("-l", "--list") or word.startswith("--get") for word in rest):
        return False
    alone = ("edit", "-e", "--edit", "--unset", "--unset-all", "--remove-section")  # with one name, or none
    return len(plain) > 2 or not set(rest).isdisjoint(alone)


def _secrets_read(name: str, rest: list[str], folder: str, guard: Guard) -> Iterator[str]:
    """The secret files that the words of a command hand to its program, unless that looks only at their names."""
    known, plain = table(), [word for word in rest if not word.startswith("-")]
    if name in known["delete"] or not {name, f"{name} {plain[0] if plain else ''}"}.isdisjoint(known["names_only"]):
        return
    given = list(rest)
    if name in (*known["copy"], *known["move"]) and len(plain) > 1 and not _into(name, rest):
        given.remove(plain[-1])  # the copy
    if script := _script(name, rest, plain):
        given.remove(script)
    for option, word in zip(["", *given], given, strict=False):
        if (option == "-i" and name in known["network"]) or option == "--exclude" or word.startswith("--exclude"):
            continue  # ssh reads it for itself, and the others pass over it
        for part in {x for whole in islice(_braces(word), 100) for x in (whole, *re.split(r"^-\w|[=:@]", whole))}:
            part = expanded(folder, part.removesuffix("/_"))  # `/_`: what `find` finds
            matches = glob.iglob(os.path.join(glob.escape(folder), part)) if re.search(r"[*?[]", part) else ()
            with suppress(ValueError):  # it is no path
                for file in (os.path.join(folder, part), *islice(matches, 1000)):
                    if "$" in file and secret_file(file):  # the shell or `find` computes it
                        yield file
                    elif (os.path.lexists(file) or os.pardir in part) and guard.places.secret(
                        real := guard.places.judged(file, read=True)
                    ):
                        yield real


def _script(name: str, rest: list[str], plain: list[str]) -> str:
    """The word that is the pattern or script of a program such as `grep` or `sed`, and no file."""
    if name not in table()["pattern_first"] or any(
        re.match("-[a-zA-Z]*[ef]|--(regexp|file|expr)", word) for word in rest
    ):
        return ""
    return next(filter(None, plain), "")  # `sed -i '' s/a/b/ file`


def _braces(word: str) -> Iterator[str]:
    """`id_{rsa,dsa}` as the shell reads it."""
    if not (found := re.search(r"\{([^{}]*,[^{}]*)\}", word)):
        yield word
        return
    for part in found[1].split(","):
        yield from _braces(word[: found.start()] + part + word[found.end() :])


def _targets(folder: str, words: Iterable[str]) -> Iterator[str]:
    """The paths that words name, with what a pattern finds now."""
    for word in (form for whole in words for form in islice(_braces(whole), 100)):
        yield (path := _joined(folder, word))
        if re.search(r"[*?[]", path):
            yield from islice(glob.iglob(path), 1000)


def _deletes(folder: str, words: Iterable[str]) -> list[Op]:
    """A path that the shell computes has no target."""
    return [Op("delete", "" if "$" in path else real_path(path, link=True)) for path in _targets(folder, words)]


def _writes(folder: str, words: Iterable[str], guard: Guard) -> list[Op]:
    return [Op("write", guard.places.judged(path)) for path in _targets(folder, words)]


def _program_level(name: str, rest: list[str], plain: list[str]) -> int:
    known = table()
    key = f"{name} {plain[0]}" if plain and f"{name} {plain[0]}" in known["levels"] else name
    level = known["levels"].get(key, 2)
    if name in known["delete"] or (name in known["managers"] and plain and plain[0] in known["install_words"]):
        return 3
    given = [re.split("[A-Z]", word)[0] for word in rest]  # a capital may take the rest as its value: -Ccrc32
    if rest in (["--version"], ["--help"], ["-V"], ["-h"]) or _has_option("reading", name, given, plain):
        return 0
    lists = key not in known["only_lists"] or len(plain) <= key.count(" ")
    return level if lists and not _has_option("writing", name, rest, plain) else max(level, 2)


def _has_option(kind: str, name: str, rest: list[str], plain: list[str]) -> bool:
    """Whether an option makes it write no file (`reading`), or change what it names or start a program (`writing`)."""
    options = table()[f"{kind}_options"]
    given = (*options.get(name, ()), *(options.get(f"{name} {plain[0]}", ()) if plain else ()))
    return any(_option(word, option) for option in given for word in rest)


def _into(name: str, rest: list[str]) -> list[str]:
    """The files or folders that options name as the place where the program writes. `-` is no file."""
    options = table()["into_options"].get(name, ())
    found = [(x, after) for word, after in pairwise([*rest, ""]) for option in options if (x := _option(word, option))]
    return [to for given, after in found if (to := given[1] or after) not in ("", "-")]


def _option(word: str, option: str) -> re.Match[str] | None:
    """The option, which may be a pattern, in a word, with what the word gives it: --output=x, of=x, -ox and -sox."""
    short = re.fullmatch("-.", option)
    return re.fullmatch(rf"-\w*?{option[1]}(.*)" if short else rf"{option}(?:=(.*))?", word, re.DOTALL)


def _is_dry(words: list[str]) -> bool:
    """Whether `rsync` or `git clean` only says what it would do."""
    return any(_option(word, option) for word in words for option in ("-n", "--dry-run"))


# ---------------------------------------------------------------- one run


@dataclass
class Guard:
    """The gate of one run."""

    mode: str
    root: Path | None
    rules: Rules
    ask: Callable[[Approval], Answer] | None  # None: nobody to ask
    on_write: Callable[..., None] | None = None  # (path, going=False, to=None), before a file changes
    on_spawn: Callable[[str, str], None] | None = None  # (command, folder), before a process starts
    emit: Callable[..., list[dict[str, Any]]] | None = None  # Session.emit, so that a hook can answer a question
    notes: list[str] = field(default_factory=list)  # refusals during the call, for the model
    spawned: bool = False  # a process was started during the call
    waited: float = 0.0  # seconds that questions to the person took
    blocked: str = ""  # what nobody could say yes to, when `noninteractive_ask` is "stop"
    _call: _Call | None = field(default=None, init=False, repr=False, compare=False)
    _made: set[str] = field(default_factory=set, init=False, repr=False, compare=False)  # files this run made
    _names: set[str] = field(default_factory=set, init=False, repr=False, compare=False)  # names this run made
    _tainted: dict[str, str] = field(default_factory=dict, init=False, repr=False, compare=False)  # name: secret
    _hosts: set[str] = field(default_factory=set, init=False, repr=False, compare=False)  # may get a secret
    _pid: int = field(default_factory=os.getpid, init=False, repr=False, compare=False)
    _lock: Any = field(default_factory=threading.RLock, init=False, repr=False, compare=False)

    @cached_property
    def places(self) -> Folders:
        return Folders(self.root)


# ---------------------------------------------------------------- the policy

_REFUSED_TEXT = {
    "exit": "it would end the user's Python session",
    "stdin": "it reads the keyboard, which would hang the user's Python session",
    "env": "it shows the whole environment, which may hold secrets; read the variables you need by name",
    "pyptr": "it changes pyptr's own configuration, consent, trust or credentials, which only the user can",
    "credentials": "it reads pyptr's stored credentials",
}
_ASKED_TEXT = {
    "write": "it changes a disk, or a file that configures pyptr, Python, git, the shell or ssh",
    "critical": "it deletes the project, the home folder, a top-level folder or the temporary folder",
    "control": "it deletes a file that configures pyptr, Python, git, the shell or ssh",
    "protected": "it deletes a protected file",
    "computed": "it deletes a path that the shell computes",
    "delete": "it deletes a file outside the project",
    "chdir": "it leaves the project folder",
    "env": "it changes the home folder, or where pyptr finds a model provider or its key",
    "secret": "it reads the secret {}",
    "net": "it connects after using the secret {}",
    "spawn": "it is a disk or power command",
    "clear": "it clears the whole namespace",
}
_SAY = {"spawn": "run", "net": "connect to", "chdir": "change the working directory to", "env": "set", "sql": "run"}


def _refusal(op: Op | Row, places: Folders) -> str:
    """Why no mode allows this, or an empty text."""
    key = ""
    if op.kind in ("exit", "stdin"):
        key = op.kind
    elif op.kind == "env":
        key = "env" if op.target == "environment" else "pyptr" if op.target.startswith("PYPTR_") else ""
    elif op.kind in ("read", "secret") and re.fullmatch(r"/proc/[^/]+/(task/[^/]+/)?environ", op.target):
        key = "env"
    elif op.kind in ("read", "secret", "write", "delete") and op.target and places.of(op.target) == "pyptr":
        stored = _CREDENTIALS.search(op.target.replace(os.sep, "/"))
        key = "pyptr" if op.kind in ("write", "delete") else "credentials" if stored else ""
    return _REFUSED_TEXT.get(key, "")


_LEVELS = {  # of an operation by the place of its path; 4 is what even auto mode asks about
    "read": {"project": 0, "temp": 0, "library": 0, "outside": 1, "": 2},
    "write": {"temp": 1, "project": 2, "critical": 2, "control": 4, "pyptr": 4, "": 3},
    "delete": {"temp": 1, "project": 3, "": 4},
}
_SQL_READS = ("SELECT", "WITH", "VALUES", "SHOW", "DESCRIBE", "EXPLAIN", "SUMMARIZE", "TABLE", "FROM")
_SQL_CHANGES = ("INSERT", "UPDATE", "DELETE", "MERGE", "UPSERT", "REPLACE", "CREATE", "INTO")


def _row(op: Op, guard: Guard, *, names: tuple[str, ...] = (), commands: tuple[str, ...] = (), text: str = "") -> Row:
    """How much an operation matters, and why a person decides when that is 4."""
    level, why, places = 2, _ASKED_TEXT.get(op.kind, ""), guard.places
    if op.kind == "read" and places.secret(op.target) and real_path(op.target) not in guard._made:
        return Row(4, "secret", op.target, names, commands, text, _ASKED_TEXT["secret"].format(op.target))
    if op.kind in _LEVELS:
        place = places.of(op.target) if op.target else "computed"
        if op.kind == "read" and (op.target == places.root or _EXTRAS.search(places._below(op.target)[1])):
            place = "project"  # to list or search it, or to use a skill
        levels = _LEVELS[op.kind]
        level = levels.get(place, levels[""])
        if op.kind == "delete":
            why = _ASKED_TEXT.get(place, why)
            if place not in ("control", "pyptr") and any(path in guard._made for path in _upwards(op.target)):
                level = 1
    elif op.kind == "chdir":
        level = 1 if is_inside(op.target, [places.root or places.home, *places.temps]) else 4
    elif op.kind == "env":
        level = 4 if op.target in ("HOME", "USERPROFILE") or _is_for_models(op.target) else 0
    elif op.kind == "sql":
        level = 0 if op.target in _SQL_READS else 2 if op.target in _SQL_CHANGES else 3
    return Row(level, op.kind, op.target, names, commands, text, why)


def _is_for_models(variable: str) -> bool:
    """Whether pyptr, or a program it starts for a model, reads its key, address or folder from this variable."""
    if re.match(r"(AZURE_)?OPENAI_|ANTHROPIC_|CLAUDE_|CODEX_|AWS_SESSION_TOKEN$|.*_BASE_URL$", variable):
        return True
    from . import _providers

    try:
        known = map(_providers.record, _providers.names())
        return any(variable in (*r.env, *r.extra.get("url_env", ()), *r.extra.get("env_pair", ())) for r in known)
    except PyptrError:  # broken settings cannot tell
        return True


def _judge(op: Op, rows: list[Row], guard: Guard, *, edit: bool = False) -> tuple[Verdict, bool]:
    """The policy, in the order of POLICY_TEXT. The second value says that only the mode decided."""
    root, plan = guard.root, guard.mode == "plan"
    level = max((row.level for row in rows), default=0)

    def verdict(
        action: Any, reason: str = "", *, by_mode: bool = False, rule: str | None = None
    ) -> tuple[Verdict, bool]:
        by_mode = by_mode and all(row.kind != "secret" or not row.level for row in rows)
        return Verdict(action, reason, level, f"{_SAY.get(op.kind, op.kind)} {op.target}", rule), by_mode

    for part in (Row(0, op.kind, op.target), *rows):
        if reason := _refusal(part, guard.places):
            return verdict("deny", reason)
    parts = [op]
    if op.kind == "spawn":
        parts += [Op(cast(Kind, row.kind), row.target) for row in rows if row.kind in ("read", "write", "delete")]
    said = {o.action: o for policy in _registry.policies() for part in parts if (o := _opinion(policy, part))}
    if "deny" in said:
        return verdict("deny", said["deny"].reason or "a policy refuses it")
    if rule := guard.rules.hit("deny", rows, root):
        return verdict("deny", f"your rule {rule.text} refuses it")
    code = (op.kind, op.target) == ("tool", "python")  # the hook asks about its other parts, when they happen
    if asked := [r for r in rows if (r.kind in ("clear", "secret") or not code) and _asks(r, guard) and not plan]:
        return verdict("ask", asked[0].why, rule=_suggest(rows, guard))
    if "ask" in said and not plan:
        return verdict("ask", said["ask"].reason or "a policy asks")
    if (rule := guard.rules.hit("ask", rows, root)) and not plan:
        return verdict("ask", f"your rule {rule.text} asks")
    if level == 0 or guard.mode in ("auto", "yolo"):
        return verdict("allow")
    allowed = "allow" in said or guard.rules.cover(rows, root)
    if allowed and (not plan or op.kind == "read"):
        return verdict("allow")
    if plan:
        why = "plan mode reads only the project, without its protected files and secrets"
        return verdict("deny", PLAN_TEXT if op.kind != "read" else why, by_mode=True)
    ours = edit and guard.mode == "edits" and guard.places.of(op.target) in ("project", "temp")
    if ours and not _INSTRUCTIONS.search(op.target.replace(os.sep, "/")):
        return verdict("allow")
    return verdict("ask", f"{guard.mode} mode asks before this", by_mode=True, rule=_suggest(rows, guard))


def _asks(row: Row, guard: Guard) -> bool:
    """Whether every mode asks about this part, or every mode but yolo and no rule allows it."""
    lifted = guard.mode == "yolo" and row.kind in ("write", "env", "secret")
    return row.level == 4 and not lifted and not guard.rules.cover([row], guard.root)


def _opinion(policy: Callable[[Any], Any], op: Op) -> Verdict | None:
    """What an added policy says: None, a Verdict, or a dict with its `action` and `reason`. One that fails refuses."""
    try:
        said = policy(op)
        verdict = Verdict(said["action"], str(said.get("reason") or "")) if isinstance(said, dict) else said
        if verdict is None or verdict.action in ("allow", "ask", "deny"):
            return verdict
    except PermissionDenied as error:
        return Verdict("deny", error.message)
    except Exception as error:
        return Verdict("deny", f"a policy failed with {type(error).__name__}")
    return Verdict("deny", 'a policy gave no valid answer, such as None or {"action": "deny", "reason": "..."}')


def _suggest(rows: Sequence[Row], guard: Guard) -> str | None:
    """The rule an "always" answer saves. None when no rule could cover the call."""
    rows = [row for row in rows if (_asks(row, guard) if guard.mode == "auto" else row.level)]
    secret = len(rows) == 1 and rows[0].kind == "secret"
    if secret and not os.path.isabs(rows[0].target):
        return f"python(secret:{rows[0].target})" if re.fullmatch(r"\w+", rows[0].target) else None
    if not rows or (any(row.level == 4 for row in rows) and not secret):
        return None
    if all(row.commands for row in rows) and not secret:
        known, heads = table(), set()
        for command in {row.commands[0] for row in rows}:
            first, *rest = shlex.split(command)
            wide = rest and (first in ("git", *known["managers"]) or f"{first} {rest[0]}" in known["levels"])
            heads.add(f"sh({first} {shlex.quote(rest[0])}*)" if wide else f"sh({command})")
        return heads.pop() if len(heads) == 1 else None
    row = rows[0]
    if len(rows) == 1 and row.target and (secret or row.kind in ("read", "write")):
        root, kind = guard.places.root, "read" if secret else row.kind
        ours = root and is_inside(row.target, [root])
        path = os.path.relpath(row.target, root).replace(os.sep, "/") if ours else row.target
        if re.search(r"[{[]", path):  # no rule can name it
            return None
        if not ours:
            return f"{kind}({path})"
        return f"{kind}(./{path})" if secret or "/" not in path else f"{kind}({os.path.dirname(path)}/**)"
    if len(rows) == 1 and row.kind == "net" and row.target:
        return f"net({_host(row.target)})"
    if len(rows) == 1 and row.target.startswith("mcp__"):
        return f"mcp({row.target.removeprefix('mcp__').replace('__', '.', 1)})"
    names = list(dict.fromkeys(name for row in rows for name in row.names[:1]))
    covered = len(names) <= 4 and all(row.names and row.kind != "dynamic" for row in rows)
    return f"python(fn:{','.join(names)})" if covered else None


def _host(target: str) -> str:
    return (urlsplit(target if "//" in target else f"//{target}").hostname or target).lower()


# ---------------------------------------------------------------- reading code

_REFUSED_NAMES = {
    **dict.fromkeys(("sys.exit", "os._exit", "os.abort", "signal.raise_signal", "exit", "quit"), "exit"),
    "signal.pidfd_send_signal": "exit",  # nothing reports it
    **dict.fromkeys(("input", "breakpoint", "sys.stdin", "sys.__stdin__", "sys.breakpointhook"), "stdin"),
    **dict.fromkeys(("getpass.getpass", "code.interact", "IPython.embed"), "stdin"),
}
_PUBLIC_MODULES = {"posix": "os", "nt": "os", "_signal": "signal"}  # `os.remove` says that it is of `posix`
_INTERNALS = ("pyptr._auth", "pyptr._redact", "pyptr._gate", "pyptr._config", "pyptr._lane")
# the hook sees most others
_READERS = re.compile(r"open|(read|scan)_\w+|load\w*|copy\w*|dotenv_values|sql|query|execute")
_ENVIRON = ("os.environ", "os.environb")
_NEW = (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp, ast.Constant, ast.BinOp, ast.Compare)
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


_filters = _lane.fork_safe(threading.Lock())


@contextmanager
def without_warnings() -> Iterator[None]:
    """Parsing says nothing here. Python's filters are one list for all threads, so one at a time changes them."""
    with _filters, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        yield


@lru_cache(maxsize=4)
def parse(code: str) -> ast.Module | None:
    """The syntax tree, which nobody may change. None when the code cannot run."""
    with without_warnings():
        try:
            return ast.parse(code)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            transformer = sys.modules.get("IPython.core.inputtransformer2")
        with suppress(Exception):  # %magic and !command
            return ast.parse(transformer.TransformerManager().transform_cell(code)) if transformer else None
    return None


MISSING: Any = object()


def _attribute(x: Any, name: str) -> Any:
    """An attribute, or MISSING, also when the object's own code fails."""
    try:
        return getattr(x, name, MISSING)
    except Exception:
        return MISSING


def _resolved(x: Any) -> Any:
    """What a `lazy import` of Python 3.15 stands for. A module that is not loaded stays as it is: loading runs its
    code, which nothing watches before the call begins."""
    if type(x) is getattr(types, "LazyImportType", None):
        full = repr(x)[len("<lazy_import '") : -len("'>")]
        module, _, name = full.rpartition(".")
        if full in sys.modules or name in vars(sys.modules.get(module, object)):
            with trusted(), suppress(Exception):
                return x.resolve()
    return x


class Reading(ast.NodeVisitor):
    """What code calls, changes and names, read from its syntax tree without running it."""

    def __init__(self, tree: ast.Module, guard: Guard, ns: Mapping[str, Any]) -> None:
        self.guard, self.ns, self.known = guard, ns, table()
        self.refused = ""  # why no mode runs it
        self.rows: list[Row] = []  # what is not known to be read-only
        self.unseen: list[Op] = []  # what no audit event will report
        self.writes_unseen = False
        self.new: set[str] = set()  # names it makes
        self.changed: dict[str, bool] = {}  # names whose objects it may change in place; True: only `x["name"] = `
        self.surely: set[str] = set()  # those it changes for sure
        self.tainted: dict[str, str] = {}  # names that hold a secret
        self._aliases: dict[str, str] = {}
        self._values: dict[str, list[ast.expr | None]] = {}  # what is assigned to a name; None: unknown
        self._defined: set[str] = set()
        self._globals: set[str] = set()
        self._environs: set[str] = set()
        self._parents: dict[ast.AST, ast.AST] = {}
        self._depth = 0
        try:
            self._prepare(tree)
            self.visit(tree)
            self._follow_names()
        except RecursionError:
            self.refused = "the code is nested too deeply to be checked; split it into shorter statements"
        except ValueError:  # Python writes no number of more than 4300 digits
            self.refused = "the code has a number that is too long to be shown; read it from a file or compute it"

    def _prepare(self, tree: ast.Module) -> None:
        nodes: list[ast.AST] = [tree]
        for node in nodes:
            inside = list(ast.iter_child_nodes(node))
            nodes += inside
            self._parents.update(dict.fromkeys(inside, node))
            if isinstance(node, (ast.expr, ast.expr_context)) and not isinstance(node, ast.NamedExpr):
                continue  # most nodes, and they name nothing
            match node:
                case ast.Import():
                    for a in node.names:
                        top = a.name.partition(".")[0]
                        self._aliases[a.asname or top] = a.name if a.asname else top
                case ast.ImportFrom():
                    for a in node.names:
                        self._aliases[a.asname or a.name] = f"{node.module or ''}.{a.name}"
                case ast.Assign():
                    self._assigned(node.targets, node.value)
                case ast.AnnAssign() | ast.NamedExpr():
                    self._assigned([node.target], node.value)
                case ast.For() | ast.AsyncFor() | ast.comprehension():
                    self._assigned([ast.Tuple([node.target])], node.iter)
                case ast.withitem() if node.optional_vars:
                    self._assigned([node.optional_vars], node.context_expr)
                case ast.arg():
                    self._values.setdefault(node.arg, []).append(None)
                case ast.ExceptHandler() if node.name:
                    self._values.setdefault(node.name, []).append(None)
                case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef():
                    if not isinstance(self._parents.get(node), ast.ClassDef):
                        self._defined.add(node.name)
                case ast.Global() | ast.Nonlocal():
                    self._globals.update(node.names)

    def _assigned(self, targets: Sequence[ast.expr], value: ast.expr | None) -> None:
        for target in targets:
            for node in ast.walk(target):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    whole = value if node is target else ast.Starred(value) if value else None
                    self._values.setdefault(node.id, []).append(whole)

    # ---- names

    def find(self, name: str) -> Any:
        """The object behind a name, or behind `module.name`, or MISSING."""
        first, *rest = name.split(".")
        x = _resolved(self.ns[first]) if first in self.ns else sys.modules.get(self._aliases.get(first, ""), MISSING)
        for part in rest:
            x = _attribute(x, part)
        return x

    def _held(self, node: ast.AST) -> str | None:
        """The name of the object that an expression is, or is a part of: `df` for `df.loc[0]`, `plt.rcParams`."""
        path: list[str] = []
        while isinstance(node, ast.Attribute | ast.Subscript | ast.Call | ast.Starred):
            if isinstance(node, ast.Attribute):
                path.append(node.attr)
            else:
                path.clear()
            node = node.func if isinstance(node, ast.Call) else node.value
        if not isinstance(node, ast.Name):
            return None
        name = node.id
        while path and isinstance(self.find(name), types.ModuleType):
            name += f".{path.pop()}"
        return name

    def _objects_in(self, node: ast.AST) -> Iterator[str]:
        """The names of the objects an expression may be, hold or share memory with."""
        if isinstance(node, ast.Name):
            yield node.id
        elif isinstance(node, ast.Attribute) and "." in (name := self._held(node) or ""):
            yield name
        elif not isinstance(node, ast.BinOp | ast.UnaryOp | ast.Compare | ast.Lambda | ast.JoinedStr | ast.Constant):
            for child in ast.iter_child_nodes(node):
                yield from self._objects_in(child)

    def _name(self, node: ast.AST, seen: tuple[str, ...] = ()) -> tuple[str, bool]:
        """The dotted name of what an expression refers to, and whether it is an attribute of some object."""
        path: list[str] = []
        through = False
        while isinstance(node, ast.Attribute | ast.Call | ast.Subscript | ast.Await | ast.Starred):
            if isinstance(node, ast.Attribute):
                path.append(node.attr)
                node = node.value
            else:
                through = True
                node = node.func if isinstance(node, ast.Call) else node.value
        base, is_object = "", True
        if isinstance(node, ast.Name):
            base, is_object = self._root(node.id, seen)
        return ".".join([*([base] if base else []), *reversed(path)]), through or is_object

    def _root(self, name: str, seen: tuple[str, ...]) -> tuple[str, bool]:
        if name in self._aliases:
            return self._aliases[name], False
        if name in self._values and name not in seen:
            value = self._values[name][-1]
            return ("", True) if value is None else self._name(value, (*seen, name))
        if name in ("peter", "get_ipython"):
            return name, False
        if name in self._defined and name not in self.ns:
            return f"<here>.{name}", False
        if name not in self.ns:
            return name, not hasattr(builtins, name)
        x = _resolved(self.ns[name])
        if x is os.environ:  # after `from os import environ` in an earlier call
            return "os.environ", False
        if isinstance(x, types.ModuleType):
            return x.__name__, False
        kind = x if isinstance(_attribute(x, "__qualname__"), str) else type(x)
        module, full = _attribute(kind, "__module__"), kind.__qualname__
        module = module if isinstance(module, str) else ""
        module = _PUBLIC_MODULES.get(module, module)
        top = module.partition(".")[0]
        if top != module and _attribute(sys.modules.get(top), full) is kind:  # pandas.DataFrame, wherever it is made
            module = top
        return full if module == "builtins" else f"{module}.{full}", kind is not x

    def _is_fresh(self, node: ast.AST | None) -> bool:
        """Whether this is a name, and every object that the code gives it is made by the code itself."""
        name = getattr(node, "id", "")
        if name in self.ns or name not in self._values:
            return False
        return all(
            isinstance(value, _NEW)
            or (
                isinstance(value, ast.Call)
                and (
                    self._name(value.func)[0] in self.known["new_objects"] or getattr(value.func, "attr", "") == "copy"
                )
            )
            for value in self._values[name]
        )

    # ---- calls and references

    def visit_Call(self, node: ast.Call) -> None:
        name, is_object = self._name(node.func)
        last = getattr(node.func, "attr", "" if is_object else name)
        changes = last in self.known["changing_methods"] and is_object
        inplace = any(k.arg in ("inplace", "out") and getattr(k.value, "value", True) for k in node.keywords)
        fresh = changes and self._is_fresh(getattr(node.func, "value", None))
        if last == "run_cell_magic" and len(node.args) == 3:
            self._cell_of_a_shell(*map(_literal, node.args))
        reset = last == "run_line_magic" and _text(node) == "reset"
        if reset or name in ("globals.clear", "locals.clear", "vars.clear"):
            self.rows.append(Row(4, "clear", names=(name,), text=_shown(node), why=_ASKED_TEXT["clear"]))
        elif name.startswith("<here>."):
            self._touch(node.args, node.keywords)
        elif not fresh and (inplace or not self._reads(node, name, last, is_object)):
            self.rows += self._weigh(node, name, last, is_object, changes or inplace)
            self._touch([node.func], [], sure=changes or inplace)
            self._touch(node.args, node.keywords)
        if name in ("os.getenv", "os.environ.get", "os.environ.pop", "os.environ.setdefault"):
            self._secret(node, _text(node))
        if _READERS.fullmatch(last.rpartition(".")[2]):
            self._secret_file(node, name, last)
        self.generic_visit(node)

    def _cell_of_a_shell(self, magic: Any, line: Any, body: Any) -> None:
        """%%bash hands its text to a shell that the hook sees start, but not what it is told to do."""
        if _program_in(f"{magic} {line}", self.known["shells"]):
            self.writes_unseen = True
            self.unseen.append(Op("spawn", str(body).strip(), os.getcwd()))

    def _reads(self, node: ast.Call, name: str, last: str, is_object: bool) -> bool:
        """Whether a call is on the read-only list."""
        if name == "open":
            modes = [*node.args[1:2], *(k.value for k in node.keywords if k.arg == "mode")]
            return all(isinstance(m, ast.Constant) and not set(str(m.value)) & set("wax+") for m in modes)
        if self.known["kinds"].get(name) == "spawn":
            rows = _command_rows(_text(node) or "", os.getcwd(), self.guard)
            return bool(rows) and not any(row.level for row in rows)
        if name in ("peter.write", "peter.edit"):
            return self.guard.mode == "edits"  # the tool itself is checked when it runs
        if name.startswith("peter.") and (tool := _registry.tools().get(last)) and tool.readonly:
            return True
        listed = self.known["readonly"]
        if is_object:
            return isinstance(node.func, ast.Attribute) and (
                f".{last}" in listed or self._reads_there(node.func.value, last)
            )
        return name in listed or any(f"{name[: i + 1]}*" in listed for i, c in enumerate(name) if c in "._")

    def _reads_there(self, node: ast.expr, method: str) -> bool:
        """Whether a method only reads in some package, and nothing says that this object is of another one."""
        packages = [word.partition(":")[0] for word in self.known["readonly"] if word.endswith(f":.{method}")]
        x = self.ns.get(node.id, MISSING) if isinstance(node, ast.Name) else MISSING
        kinds = () if x is MISSING else (x if isinstance(x, type) else type(x)).__mro__
        return bool(packages) and (not kinds or any(str(k.__module__).partition(".")[0] in packages for k in kinds))

    def _weigh(self, node: ast.Call, name: str, last: str, is_object: bool, changes: bool) -> list[Row]:
        kinds = self.known["kinds"]
        wild = next((k for n, k in kinds.items() if n.endswith(".*") and name.startswith(n[:-1])), None)
        kind = kinds.get(name) or wild or (kinds.get(f".{last}") if is_object or "." in name else None)
        names = (name or f".{last}",)
        first = _text(node)
        reads = last == "File" and all(_literal(value) in (None, "r") for value in node.args[1:2])  # h5py
        if not reads and (last in self.known["compiled_writers"] or name in self.known["compiled_writers"]):
            self.writes_unseen = True
            for value in (*node.args, *(k.value for k in node.keywords)) if not name.startswith("duckdb.") else ():
                path = _literal(value) or (self.ns.get(value.id) if isinstance(value, ast.Name) else None)
                if isinstance(path, str | os.PathLike) and re.search(r"[./\\]", str(path)):
                    self.unseen.append(Op("write", self.guard.places.judged(str(path))))
            kind = "write"
        if kind == "spawn" and first:
            return [replace(row, names=names) for row in _command_rows(first, os.getcwd(), self.guard) if row.level]
        if kind in ("write", "delete", "chdir") and isinstance(first, str):
            op = Op(cast(Kind, kind), real_path(first, link=kind == "delete"))
            return [_row(op, self.guard, names=names, text=_shown(node))]
        level = {"delete": 3, "spawn": 3, "dynamic": 3, None: 2 if changes else 1}.get(kind, 2)
        if name.startswith("peter.mcp") and name.count(".") < 4:  # not a method of what the tool returns
            level = _mcp_level(name)
        return [Row(level, kind or ("object" if changes else "call"), names=names, text=_shown(node))]

    def _reference(self, node: ast.expr) -> None:
        """A name that is used: refuse some, and flag a risky function that is passed on."""
        name, is_object = self._name(node)
        called = isinstance(parent := self._parents.get(node), ast.Call) and parent.func is node
        if not is_object and not name.startswith("<here>"):
            kind = _REFUSED_NAMES.get(name) or ("stdin" if name.startswith(("pdb.", "ipdb.")) else None)
            if kind and ("." in name or called):
                self._refuse(f"the code refers to {name}, and {_REFUSED_TEXT[kind]}")
            if name.startswith(_INTERNALS):
                self._refuse(f"the code refers to {name}: {_REFUSED_TEXT['pyptr']}")
            if not called and not isinstance(parent, ast.Attribute) and (kind := self.known["kinds"].get(name)):
                self.rows.append(Row(3, kind, names=(name,), text=ast.unparse(node)))
        passed = is_object and not called and isinstance(parent, ast.Call | ast.keyword)  # map(xs.append, ys)
        method = isinstance(node, ast.Attribute) and node.attr in self.known["changing_methods"]
        if passed and method and not self._is_fresh(getattr(node, "value", None)):
            self.rows.append(Row(2, "object", text=f"passes on {ast.unparse(node)[:70]}"))
            self._touch([node], [], sure=True)
        if name in _ENVIRON and (not is_object or isinstance(node, ast.Name)):
            self._environ(node, parent)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            self._reference(node)
        else:
            self._store(node)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        name = node.id
        if isinstance(node.ctx, ast.Load):
            if name in self._environs:
                self._environ(node, self._parents.get(node))
            elif secret := self.guard._tainted.get(name):
                self.tainted.setdefault(name, secret)
            if name not in self._values:
                self._reference(node)
            method = getattr(self._parents.get(node), "attr", "read")
            if method.startswith("read") and hasattr(type(self.ns.get(name)), "__next__"):
                self._change(name)  # `list(x)`, `for y in x` and `x.read()` use up an iterator
        else:
            self._bind(name, "del" if isinstance(node.ctx, ast.Del) else "assigns")

    def _bind(self, name: str, what: str, new: Any = MISSING) -> None:
        """The code gives a name, unless that is one of a function, another object. `new`: the object, if known."""
        if self._depth and name not in self._globals:
            return
        if name in self._globals or (name in self.ns and name not in self.guard._names):
            if _resolved(self.ns.get(name)) is not new:
                self.rows.append(Row(2, "object", text=f"{what} {name}"))
        else:
            self.new.add(name)

    def visit_comprehension(self, node: ast.comprehension) -> None:
        for part in (node.iter, *node.ifs):  # its names are its own
            self.visit(part)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if not isinstance(node.ctx, ast.Load):
            self._store(node)
        elif self._name(node.value)[0] in _ENVIRON or self._held(node.value) in self._environs:
            self._secret(node, _literal(node.slice))
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        name = getattr(node.target, "id", "")
        anew = isinstance(self.ns.get(name), int | float | str | bytes | tuple)  # the name gets another object
        if name and not anew and not self._is_fresh(node.target):
            self.rows.append(Row(2, "object", text=ast.unparse(node)[:80]))
            self._change(name, sure=True)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import | ast.ImportFrom) -> None:
        for a in node.names:
            module = a.name if isinstance(node, ast.Import) else f"{node.module or ''}.{a.name}"
            if module.startswith(_INTERNALS):
                self._refuse(f"the code imports {module}: {_REFUSED_TEXT['pyptr']}")
            name = a.asname or (a.name.partition(".")[0] if isinstance(node, ast.Import) else a.name)
            if name == "*":
                self.rows.append(Row(2, "object", text=f"{ast.unparse(node)} may replace names"))
            else:
                self._bind(name, "imports", self._imported(name))

    def _imported(self, name: str) -> Any:
        """What an import gives a name, when it is imported already."""
        module, _, part = self._aliases[name].rpartition(".")
        found = sys.modules.get(self._aliases[name])
        return _attribute(sys.modules.get(module), part) if found is None else found

    visit_ImportFrom = visit_Import

    def visit_Raise(self, node: ast.Raise) -> None:
        if node.exc and self._name(node.exc)[0] == "SystemExit":
            self._refuse(f"the code raises SystemExit, and {_REFUSED_TEXT['exit']}")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and (found := re.search(r"\[secret:([^\]\s]*)", node.value)):
            self._refuse(
                f"the code contains the marker [secret:{found[1]}]. Read the value with "
                f'os.environ["{found[1]}"] instead'
            )

    def generic_visit(self, node: ast.AST) -> None:
        name = getattr(node, "name", None) or getattr(node, "rest", None)  # def, class, except and match
        if isinstance(name, str) and not isinstance(node, ast.alias | ast.type_param):
            self._bind(name, "redefines")
        self._depth += isinstance(node, _SCOPES)
        super().generic_visit(node)
        self._depth -= isinstance(node, _SCOPES)

    def _refuse(self, why: str) -> None:
        self.refused = self.refused or why

    # ---- the environment

    def _environ(self, node: ast.expr, parent: ast.AST | None) -> None:
        """The whole environment is used. Reading one variable, a test with `in` and `env=` of a process are fine."""
        if isinstance(parent, ast.Subscript):
            return
        if isinstance(parent, ast.Attribute) and parent.attr not in ("copy", "items", "keys", "values"):
            return
        top: ast.AST = node
        while (parent := self._parents.get(top)) and (
            isinstance(parent, ast.Dict | ast.BinOp | ast.Attribute)
            or (isinstance(parent, ast.Call) and self._name(parent.func)[0].endswith(("dict", "copy", "keys")))
        ):
            top = parent
        if isinstance(parent, ast.Assign | ast.AnnAssign | ast.NamedExpr):
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            self._environs.update(target.id for target in targets if isinstance(target, ast.Name))
        elif not (isinstance(parent, ast.Compare) or (isinstance(parent, ast.keyword) and parent.arg == "env")):
            self._refuse(_REFUSED_TEXT["env"])

    def _secret(self, node: ast.expr, name: Any) -> None:
        """A variable is read. One that holds a secret asks, and taints the names it is assigned to."""
        if not (isinstance(name, str) and _redact.is_secret_name(name) and name in os.environ):
            return
        parent = self._parents.get(node)
        printed = isinstance(parent, ast.Call) and self._name(parent.func)[0] in ("print", "repr", "display")
        if printed or isinstance(parent, ast.Expr):
            self._refuse(f"the code would show the secret {name}")
        self._add_secret(Row(4, "secret", name, text=ast.unparse(node), why=_ASKED_TEXT["secret"].format(name)), node)

    def _secret_file(self, node: ast.Call, name: str, last: str) -> None:
        """A call that reads a file, by a path in the code: `open(".env")` or `Path(".env").read_text()`."""
        calls = [node, *([node.func.value] if isinstance(node.func, ast.Attribute) else [])]
        given = [[*call.args, *(k.value for k in call.keywords)] for call in calls if isinstance(call, ast.Call)]
        if last.endswith("open") and any(re.fullmatch(r"[bt]*[wax][bt]*", str(_literal(x))) for x in given[0]):
            return
        firsts = [_literal(values[0]) for values in given if values]
        texts = [x for y in firsts for x in (y if isinstance(y, list | tuple) else [y]) if isinstance(x, str)]
        for path in (*texts, *(quoted for text in texts for quoted in re.findall("'([^']+)'", text))):  # of SQL
            op = Op("read", self.guard.places.judged(path, read=True))
            if reason := _refusal(op, self.guard.places):
                self._refuse(reason)
            row = _row(op, self.guard, names=(name,), text=f"{_shown(node)} (line {node.lineno})")
            if row.kind == "secret":
                self._add_secret(row, node)
            else:  # only rules speak about it: a compiled reader reports nothing
                self.rows.append(replace(row, level=0))

    def _add_secret(self, row: Row, node: ast.expr) -> None:
        """A secret that is read. The names it is assigned to hold it, also when a rule allows the reading."""
        name, allowed = row.target, self.guard.rules.cover([row], self.guard.root)
        self.rows.append(replace(row, level=0) if allowed else row)
        self.tainted[""] = name
        parent = self._parents.get(node)
        while parent and not isinstance(parent, ast.stmt):
            parent = self._parents.get(parent)
        if isinstance(parent, ast.Assign):
            self.tainted.update({t.id: name for t in parent.targets if isinstance(t, ast.Name)})

    # ---- objects

    def _store(self, node: ast.Attribute | ast.Subscript) -> None:
        """x.a = 1, x[0] = 1, del x[0]"""
        root = self._held(node.value)
        if self._name(node.value)[0] in _ENVIRON or (root in self._environs):
            variable = _literal(node.slice) if isinstance(node, ast.Subscript) else None
            if isinstance(variable, str) and (reason := _refusal(Op("env", variable), self.guard.places)):
                self._refuse(reason)
            if root not in self._environs:
                self.rows.append(Row(2, "env", text=ast.unparse(node)))
        elif not self._is_fresh(node.value):
            self.rows.append(Row(2, "object", text=f"changes {ast.unparse(node)[:70]}"))
            if root:
                key = _literal(node.slice) if isinstance(node, ast.Subscript) else None
                whole = isinstance(node.value, ast.Name) and isinstance(node.ctx, ast.Store)
                self._change(root, sure=True, column=whole and isinstance(key, str))

    def _touch(self, nodes: Iterable[ast.expr], keywords: Iterable[ast.keyword], *, sure: bool = False) -> None:
        for node in (*nodes, *(k.value for k in keywords)):
            for name in self._objects_in(node):
                self._change(name, sure=sure)

    def _change(self, name: str, *, sure: bool = False, column: bool = False) -> None:
        self.changed[name] = column and self.changed.get(name, True)
        if sure:
            self.surely.add(name)

    def _follow_names(self) -> None:
        """What is done to `y` after `y = x[1:]` is done to `x`; a function may change what it names."""
        # `type`, since isinstance() asks an object for its `__class__`, which loads a lazy one
        functions = {name for name, x in self.ns.items() if type(x) is types.FunctionType}
        todo = [*self.changed, *(n.id for n in self._parents if isinstance(n, ast.Name) and n.id in functions)]
        seen = set()
        while todo:
            name = todo.pop()
            sure = name in self.surely
            if (name, sure) in seen:
                continue
            seen.add((name, sure))
            others = [o for value in self._values.get(name, ()) if value is not None for o in self._objects_in(value)]
            if name in functions and self.ns[name].__globals__ is self.ns:
                used = {n: self.ns[n] for n in self.ns[name].__code__.co_names if n in self.ns}
                others += [n for n, x in used.items() if not isinstance(x, types.ModuleType | type)]
            if held := _held_by(self.ns.get(name)):
                others += [n for n, x in self.ns.items() if any(x is y for y in held)]
            for other in others:
                self._change(other, sure=sure)
            todo += others


def _mcp_level(name: str) -> int:
    """The level of `peter.mcp.<server>.<tool>`, as the call itself will have it. No server is asked for its tools."""
    from ._mcp.namespace import _level, known_tools, load, python_name

    server, _, tool = name.removeprefix("peter.mcp.").partition(".")
    levels: list[int] = []
    with suppress(PyptrError):
        levels = [
            _level(spec, each)
            for real, spec in load().items()
            if server in (real, python_name(real))
            for each in known_tools(spec) or ()
            if tool in (each["name"], python_name(each["name"]))
        ]
    return max(levels, default=3)


def _held_by(x: Any) -> list[Any]:
    """The objects that a method or a function changes without naming them: its own, and those of its closure."""
    if isinstance(x, types.MethodType | types.BuiltinMethodType):
        return [x.__self__]
    held = []
    for cell in (x.__closure__ or ()) if isinstance(x, types.FunctionType) else ():
        with suppress(ValueError):  # it is empty
            held.append(cell.cell_contents)
    return held


def _literal(node: ast.AST) -> Any:
    try:
        return ast.literal_eval(cast(ast.expr, node))
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None


def _shown(node: ast.Call) -> str:
    """A call as a question shows it."""
    text = ast.unparse(node) if len(node.args) < 9 else f"{ast.unparse(node.func)}(...)"
    return text if len(text) <= 80 else text[:77] + "..."


def _text(node: ast.Call) -> Any:
    """The first argument when it is a text, or a list as a command is."""
    value = _literal(node.args[0]) if node.args else None
    return value if isinstance(value, str | list | tuple) else None


# ---------------------------------------------------------------- before a call


def read_code(code: str, guard: Guard, ns: Mapping[str, Any]) -> Reading | None:
    """What the code does as far as its text says. None when it cannot run."""
    tree = parse(code)
    return None if tree is None else Reading(tree, guard, ns)


def check_code(code: str, guard: Guard, ns: Mapping[str, Any]) -> Verdict:
    """Judge code before it runs: what is refused, your rules, secrets, and whether the mode asks about it.

    Paths, processes and connections are judged by the hook when they happen, except those it cannot see.
    """
    call = guard._call = _Call(guard)
    reading = read_code(code, guard, ns)
    if reading is None:
        return Verdict("allow", "the code cannot run")
    rows = sorted(reading.rows, key=lambda row: -row.level)
    flagged = list(dict.fromkeys(str(row) for row in rows if row.level))
    summary = ", ".join(flagged[:5]) + (f" (+{len(flagged) - 5} more)" if len(flagged) > 5 else "")
    if reading.refused:
        return Verdict("deny", reading.refused, 4, summary)
    call.rows, call.secret = rows, next(iter(reading.tainted.values()), "")
    call.names = reading.new & reading._values.keys()
    guard._names |= reading.new
    guard._tainted |= {name: secret for name, secret in reading.tainted.items() if name}
    judged = [
        _judge(op, _command_rows(op.target, op.detail, guard) if op.kind == "spawn" else [_row(op, guard)], guard)
        for op in reading.unseen
    ]
    judged.append(_judge(Op("tool", "python", code), rows, guard))
    whole = judged[-1][0]
    whole.summary = summary
    level = max(verdict.level for verdict, _ in judged)
    for action in ("deny", "ask"):
        if found := [verdict for verdict, by_mode in judged if verdict.action == action and not by_mode]:
            rule = found[0].rule if len(found) == 1 else None
            return replace(found[0], level=level, summary=found[0].summary if action == "deny" else summary, rule=rule)
    whole.level = level
    if whole.action == "allow":
        call.approved = bool(level) and guard.mode in ("manual", "edits")
    elif whole.action == "deny":
        whole.reason = f"{PLAN_TEXT}. Not known to be read-only: {summary}"
    else:
        whole.reason = f"{guard.mode} mode asks before code that is not known to be read-only"
        if not guard.ask:  # the model reads it, and sees no summary
            whole.reason += f": {summary}"
        else:
            from ._undo import uncovered

            whole.reason += "".join(f"; {name} cannot be undone ({why})" for name, why in uncovered(reading).items())
    return whole


_SQL_TEXTS = re.compile(r"'(?:[^']|'')*'|\"[^\"]*\"|--[^\n]*|/\*.*?\*/", re.DOTALL)  # strings, names and comments
_FREE_TOOLS = ("ask", "compact", "describe", "help", "jobs", "out", "ret", "search")


def check_tool(name: str, args: Mapping[str, Any], guard: Guard, *, level: int | None = None) -> Verdict:
    """Judge a tool call or a `peter.<name>()` call from agent code.

    Args:
        name: The tool. An MCP tool is `mcp__<server>__<tool>`.
        args: Its arguments.
        guard: The gate of the run.
        level: The caller's estimate, 0 to 4, for a tool the gate does not know. The default is 0 for a tool
            registered as read-only and 2 for others.
    """
    if name in ("sh", "bg"):
        return check_command(args.get("cmd") or "", guard, cwd=args.get("cwd"))
    if name in ("read", "edit", "write", "grep", "find", "ls"):
        from ._tools.files import resolve

        path = args.get("path") or "."
        with suppress(ValueError):  # else it is no path, and the tool says so
            path = guard.places.judged(str(resolve(path)), read=name not in ("edit", "write"))
        op = Op("write" if name in ("edit", "write") else "read", str(path))
        rows = [_row(op, guard)]
    elif name == "sql":
        query = str(args.get("query") or "")
        text = _SQL_TEXTS.sub(" ", query)
        words = [part.split()[0].upper() for part in text.replace("(", " ").split(";") if part.split()]
        if {"WITH", "SELECT", "FROM", "EXPLAIN"} & set(words):
            words += re.findall(r"\b(INSERT|UPDATE|DELETE|MERGE|INTO|COPY)\b", text.upper())
        op = Op("sql", " ".join(query.split())[:200])
        rows = [_row(Op("sql", word), guard) for word in words]
    else:
        if level is None:
            tool = _registry.tools().get(name)
            level = 0 if name in _FREE_TOOLS or (tool and tool.readonly) else 2
        op = Op("tool", name)
        if _registry.policies():  # only they read it, and it can be large
            with suppress(Exception):
                op.detail = repr(dict(args))[:500]
        why = f"{name} is a critical action"
        rows = [Row(level, "tool", name, (name,), text=name, why=why)]
    verdict = _nested(op, rows, guard, edit=name in ("edit", "write"))
    if op.kind == "write" and verdict.action == "allow" and not os.path.lexists(op.target):
        guard._made.add(op.target)
    return verdict


def check_command(cmd: str | Sequence[str], guard: Guard, *, cwd: str | os.PathLike[str] | None = None) -> Verdict:
    """Judge a command for `peter.sh` and `peter.bg`, run in the folder `cwd`."""
    folder = os.path.realpath(os.path.expanduser(cwd or "."))
    line = cmd if isinstance(cmd, str) else shlex.join(map(str, cmd))
    call = _running(guard)
    rows = _command_rows(cmd, folder, guard, holds=call.untold if call else "")
    verdict = _nested(Op("spawn", line, folder), rows, guard)
    if verdict.action != "deny":
        _spawning(guard, line, folder, rows)
    return verdict


def _running(guard: Guard) -> _Call | None:
    """The python call of this guard that is running here."""
    call = _own(_active.get()) or (guard._call if _lane.in_agent() else None)
    return call if call and call.guard is guard and not call.over else None


def _nested(op: Op, rows: list[Row], guard: Guard, *, edit: bool = False) -> Verdict:
    """Judge a call of a tool. A yes to the code it is in covers what only the mode asks about."""
    call = _running(guard)
    verdict, by_mode = _judge(op, call.news(rows) if call else rows, guard, edit=edit)
    if call and by_mode and verdict.action == "ask" and call.approved:
        verdict = Verdict("allow", "", verdict.level, verdict.summary)
    if call and verdict.action != "deny":
        call.uses(rows)
    return verdict


def _spawning(guard: Guard, line: str, folder: str, rows: Iterable[Row]) -> None:
    if any(row.level for row in rows) and os.getpid() == guard._pid:
        guard.spawned = True
        if guard.on_spawn:
            guard.on_spawn(line, folder)


def decide(verdict: Verdict, guard: Guard, *, tool: str, detail: str = "") -> str | None:
    """Ask the person when the verdict says so. None means go on; a text is the refusal the model reads."""
    if verdict.action == "allow":
        return None
    if verdict.action == "deny":
        return DENIED_TEXT.format(verdict.reason) + BEFORE_TEXT
    refusal, _ = _ask(verdict, guard, tool, detail)
    if refusal:
        return refusal if guard.ask is None else refusal + BEFORE_TEXT * refusal.startswith("Permission")
    if tool == "python" and guard._call:
        guard._call.approved = True
    return None


def _ask(verdict: Verdict, guard: Guard, tool: str, detail: str) -> tuple[str, bool]:
    """Why not, or an empty text; and whether a person or a hook said it. A hook cannot allow a critical action."""
    shown = _redact.redact
    rule = verdict.rule if verdict.rule and shown(verdict.rule) == verdict.rule else None  # a rule is stored
    request = Approval(tool, shown(verdict.summary), shown(verdict.reason), shown(detail), verdict.level, rule)
    for said in guard.emit("permission_request", **asdict(request)) if guard.emit and os.getpid() == guard._pid else ():
        if said.get("decision", "allow") != "allow":
            return DENIED_TEXT.format(said.get("reason") or "a hook refused it"), True
        if "decision" in said and verdict.level < 4:
            return "", True
    if guard.ask is None or os.getpid() != guard._pid:
        if _config.get("noninteractive_ask") == "stop":
            guard.blocked = request.summary
            return STOP_TEXT, False
        return NOBODY_TEXT.format(verdict.reason), False
    with guard._lock:
        begun = time.perf_counter()
        try:
            answer = guard.ask(request)
            allow, scope, text = answer.allow is True, answer.scope, answer.text
        except Exception as error:
            return DENIED_TEXT.format(f"the question failed with {type(error).__name__}"), False
        finally:
            guard.waited += time.perf_counter() - begun
    if not allow:
        return DECLINED_TEXT.format(text) if text else DENIED_TEXT.format("the user said no"), True
    if rule and scope != "once":
        # an untrusted project's allow rules are not used, so there the answer holds for this process
        layer = "project" if scope == "always" and _config.trusted() else "session"
        with trusted(), _lane.person():
            try:
                permissions(allow=rule, scope=layer)
            except (OSError, PyptrError):  # the settings file cannot be changed
                permissions(allow=rule, scope=(layer := "session"))
        guard.rules.append(Rule(rule, "allow", layer))
    return "", True


# ---------------------------------------------------------------- while code runs

_CHANGES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_active: _lane.Mark[_Call | _Trusted | None] = _lane.Mark("pyptr_gate", None)

_READ_ONLY = re.compile(r"file:.*[?&](mode=ro|immutable=1)\b")  # a database

# Audit events about files: (kind, path, folder descriptor), or None for nothing to check.
_FILES: dict[str, Callable[..., tuple[Kind, Any, Any] | None]] = {
    "open": lambda path, mode, flags: ("write" if flags & _CHANGES else "read", path, None),
    "os.truncate": lambda path, *_: ("write", path, None),
    "os.chmod": lambda path, mode, fd=None, *_: ("write", path, fd),
    "os.chown": lambda path, user, group, fd=None, *_: ("write", path, fd),
    "os.setxattr": lambda path, *_: ("write", path, None),
    "os.removexattr": lambda path, *_: ("write", path, None),
    "os.link": lambda src, dst, src_fd, dst_fd, *_: ("write", dst, dst_fd),
    "os.symlink": lambda src, dst, fd=None, *_: ("write", dst, fd),
    "os.mkdir": lambda path, mode, fd=None, *_: ("write", path, fd),
    "os.remove": lambda path, fd=None, *_: ("delete", path, fd),
    "os.rmdir": lambda path, fd=None, *_: ("delete", path, fd),
    "shutil.rmtree": lambda path, fd=None, *_: ("delete", path, fd),
    "os.chdir": lambda path, *_: ("chdir", path, None),
    "sqlite3.connect": lambda given, *_: (
        ("read" if _READ_ONLY.match(_decoded(given)) else "write", path, None) if (path := _database(given)) else None
    ),
}
# The others: an Op, or None.
_OTHERS: dict[str, Callable[..., Op | None]] = {
    "subprocess.Popen": lambda exe, argv, cwd=None, *_: _process(
        argv if isinstance(argv, str) else [exe or argv[0], *argv[1:]], cwd
    ),
    # Popen has reported its own, with the folder
    "_posixsubprocess.fork_exec": lambda exes, argv, *_: (
        None if next(_frames()).f_globals.get("__name__") == "subprocess" else _process(argv or exes[:1])
    ),
    "os.posix_spawn": lambda path, argv, *_: _process([path, *argv[1:]]),
    "os.spawn": lambda mode, path, argv, *_: _process([path, *argv[1:]]),
    "os.exec": lambda path, argv, *_: Op("exit", "os.exec"),
    "os.system": lambda command, *_: _process(_decoded(command)),
    "os.startfile": lambda path, *_: _process([_decoded(path)]),
    "urllib.Request": lambda url, *_: Op("net", _host(url), url) if url.startswith(("http", "ftp")) else None,
    "socket.getaddrinfo": lambda host, port, *_: (
        Op("net", f"{_decoded(host)}:{_decoded(port)}", "lookup") if host else None
    ),
    "socket.gethostbyname": lambda host, *_: Op("net", _decoded(host), "lookup"),
    "socket.connect": lambda sock, address: _address(address),
    "socket.sendto": lambda sock, address: _address(address),
    "os.putenv": lambda key, *_: Op("env", _decoded(key)),
    "os.unsetenv": lambda key, *_: Op("env", _decoded(key)),
    "os.kill": lambda pid, sig, *_: Op("exit", "os.kill") if sig and pid in (0, -1, os.getpid()) else None,
    "os.killpg": lambda group, sig, *_: Op("exit", "os.killpg") if sig and group in (0, os.getpgrp()) else None,
    "signal.pthread_kill": lambda thread, sig: Op("exit", "signal.pthread_kill") if sig else None,
    "builtins.input": lambda *_: Op("stdin", "input()"),
}
_THREADS = ("_thread.start_new_thread", "_thread.start_joinable_thread")
_FORKS = ("os.fork", "os.forkpty")
_WATCHED = frozenset((*_FILES, *_OTHERS, *_THREADS, *_FORKS, "os.rename"))


def _decoded(value: Any) -> str:
    return os.fsdecode(value) if isinstance(value, bytes | os.PathLike) else str(value)


def _database(path: Any) -> str:
    """The file of a database, or an empty text for one in memory."""
    path = _decoded(path)
    if path.startswith("file:"):
        path = "" if "mode=memory" in path else unquote(urlsplit(path).path)
    return "" if path.startswith(":") else path


def _process(command: Any, cwd: Any = None) -> Op:
    if not isinstance(command, str):
        words = [_decoded(word) for word in ([command] if isinstance(command, bytes | os.PathLike) else command)]
        shell = len(words) > 2 and words[1] == "-c" and words[0].endswith("sh")
        command = words[2] if shell else words[0] if len(words) == 1 and " " in words[0] else shlex.join(words)
    return Op("spawn", command, os.path.realpath(_decoded(cwd or ".")))


def _address(address: Any) -> Op | None:
    """A socket of this machine has no host."""
    return Op("net", f"{address[0]}:{address[1]}") if isinstance(address, tuple) and len(address) > 1 else None


def _hook(event: str, args: tuple[Any, ...], watched: frozenset[str] = _WATCHED, active: Any = _active) -> None:
    """Every operation of the process pays this. The defaults stay when Python, as it ends, clears the module."""
    if event in watched and (call := active.get()) is not None:
        call.on(event, args)


_hook.__cantrace__ = True  # type: ignore[attr-defined]  # so that coverage and debuggers see it
_installing = _lane.fork_safe(threading.Lock())
_installed = False


def _install() -> None:
    """The hook cannot be removed, so there is one, added when agent code first runs."""
    global _installed
    with _installing:
        if not _installed:
            sys.addaudithook(_hook)
            _installed = True


class _Call:
    """The gate during one call. A thread that outlives the call stays gated, with nobody to ask."""

    def __init__(self, guard: Guard) -> None:
        self.guard = guard
        self.approved = False  # a person said yes to this code
        self.over = False
        self.rows: list[Row] = []
        self.secret = ""  # the code uses this secret
        self.names: set[str] = set()  # what the code assigns
        # not when a file is opened: finding the folders opens some
        self._ours = guard.places.pyptr.replace(os.sep, "/").casefold() + "/"
        self._folders: dict[str, tuple[str, bool]] = {}  # where a folder leads, and whether that needs a closer look
        self.looked_up = False  # a host name passed, so its address does
        self.answers: list[tuple[str, str, bool]] = []  # (kind, target, yes)
        # in auto mode the usual read costs nothing, unless somebody has a say in it
        self.reads_matter = bool(_registry.policies()) or any(
            rule.action != "allow" and rule.text.strip().startswith(("read", "python", "level")) for rule in guard.rules
        )

    @property
    def untold(self) -> str:
        """The secret the code uses, unless the person approved the code that names it."""
        return "" if self.secret in self._told else self.secret

    @property
    def _told(self) -> set[str]:
        return {row.target for row in self.rows if row.kind == "secret" and row.level} if self.approved else set()

    def news(self, rows: list[Row]) -> list[Row]:
        """The rows without the secrets that the person said yes to when the code named them."""
        return [row for row in rows if row.kind != "secret" or row.target not in self._told]

    def uses(self, rows: Iterable[Row]) -> None:
        """The code reads the secrets of these rows, and the names it assigns may hold them."""
        for row in rows:
            if row.kind == "secret":
                self.secret, self.looked_up = row.target, False
                self.guard._tainted |= dict.fromkeys(self.names, row.target)

    def _folder(self, path: str) -> tuple[str, bool]:
        """Where a folder leads, and whether it holds secrets or files of pyptr. Each part is looked up once."""
        if (found := self._folders.get(path)) is None:
            above, _, name = path.rpartition("/")
            if above and name not in ("", ".", "..") and not os.path.islink(path):
                real = f"{self._folder(above)[0].rstrip('/')}/{name}"
            else:
                real = os.path.realpath(path or ".").replace(os.sep, "/")
            ours = f"{real.casefold().removeprefix(_DATA_VOLUME.casefold())}/".startswith(self._ours)
            found = self._folders[path] = (real, ours or secret_file(real + "/"))
        return found

    def _ordinary(self, path: str) -> bool:
        """Whether the name says that a file holds no keys and nothing of pyptr. A link has to be followed."""
        folder, _, name = path.replace(os.sep, "/").rpartition("/")
        found = self._folders.get(folder) or self._folder(folder)
        return not (found[1] or _SPECIAL.search(name) or os.path.islink(path))

    def on(self, event: str, args: tuple[Any, ...]) -> None:
        if event in _THREADS:
            return _gate_thread(self, args[0])
        if (
            event == "open"
            and not (args[2] or 0) & _CHANGES
            and not self.reads_matter
            and self.guard.mode in ("auto", "yolo")
            and self._ordinary(args[0] if type(args[0]) is str else _decoded(args[0]))
        ):
            return None
        if event != "open":
            self._folders.clear()  # it may be another folder, or lead elsewhere, afterwards
        with _active.use(None):  # what happens from here on is ours
            if event == "os.rename":
                self._move(*args)
            elif event in _FORKS:
                _spawning(self.guard, "", os.getcwd(), [Row(2, "spawn")])
            elif event in _FILES:
                if event in ("os.link", "os.symlink"):
                    self._second_name(event, args[0], args[2] if event == "os.link" else None)
                if found := _FILES[event](*args):
                    self._file(event, *found)
                flags = (args[2] or 0) if event == "open" else 0
                if event == "os.link" or (flags & _CHANGES and not flags & (os.O_WRONLY | os.O_TRUNC)):
                    self._file(event, "read", args[0], args[2] if event == "os.link" else None)  # as well
            elif op := _OTHERS[event](*args):
                self._other(op)
        return None

    def _other(self, op: Op) -> None:
        guard = self.guard
        if op.kind == "spawn":
            rows = _command_rows(op.target, op.detail, guard, holds=self.untold)
            self._check(op, rows)
            self.uses(rows)
            _spawning(guard, op.target, op.detail, rows)
            return
        row = _row(op, guard)
        if op.kind == "net":
            host = _host(op.target)
            ruled = any(guard.rules.hit(action, [row], guard.root) for action in ("deny", "ask"))
            if self.looked_up and not ruled and re.fullmatch(r"[\d.]+|.*:.*", host):
                return
            if self.untold and host not in guard._hosts:
                row = Row(4, "net", op.target, why=_ASKED_TEXT["net"].format(self.secret))
            self._check(op, [row])
            if self.secret:
                guard._hosts.add(host)
            self.looked_up |= op.detail == "lookup"
        else:
            self._check(op, [row])

    def _file(self, event: str, kind: Kind, path: Any, fd: Any) -> None:
        if isinstance(path, int) and kind in ("read", "write"):
            return  # checked when it was opened
        follow = kind in ("read", "write", "chdir")
        written = _whole(path, fd)
        real = _resolve(written, follow=follow)
        if real == "/dev/tty":
            return self._check(Op("stdin", real), [])
        if _DEVICE.match(real) or (event in ("open", "os.mkdir") and os.path.isdir(real)):
            return None  # a temporary file without a name, or a folder that is there
        if kind == "read" and (is_inside(real, self.guard.places.libraries) or _loading_module(real) or _logging_in()):
            return None
        if kind in ("write", "delete") and self._is_scratch(real):
            return None
        there = kind == "write" and event == "sqlite3.connect" and os.path.exists(real)
        does: Kind = "read" if there else kind
        op = Op(does, self.guard.places.judged(written, real, read=does == "read") if follow else real)
        rows = [_row(op, self.guard, names=(event,))]
        if not there or rows[0].kind == "secret":
            self._check(op, rows)
            self.uses(rows)
        if there:  # nothing is written yet, and nothing will say so later: only rules and policies speak
            hint = " To only read it: sqlite3.connect('file:PATH?mode=ro', uri=True)."
            self._check(Op("write", op.target), [Row(0, "write", op.target, names=(event,))], hint)
        if kind in ("write", "delete") and event != "shutil.rmtree":  # rmtree goes on to announce every file
            self._keep(real, going=kind == "delete")
        return None

    def _second_name(self, event: str, path: Any, fd: Any) -> None:
        """A link to a file that its own name protects counts as a change of that file."""
        op = Op("write", _resolve(_whole(path, fd), follow=True))
        if self.guard.places.of(op.target) in ("pyptr", "control"):
            self._check(op, [_row(op, self.guard, names=(event,))])

    def _move(self, src: Any, dst: Any, src_fd: Any = None, dst_fd: Any = None) -> None:
        old, new = (_resolve(_whole(path, fd), follow=False) for path, fd in ((src, src_fd), (dst, dst_fd)))
        scratch = self._is_scratch(old)
        if self.guard.places.secret(old):
            self._file("os.rename", "read", src, src_fd)
        if scratch and self._is_scratch(new):
            return
        for op in (Op("write", new),) if scratch else (Op("delete", old), Op("write", new)):
            self._check(op, [_row(op, self.guard, names=("os.rename",))])
        self._keep(new if scratch else old, going=True, to=None if scratch else new)

    def _keep(self, path: str, *, going: bool, to: str | None = None) -> None:
        """The operation goes ahead: note new files, and let undo keep the old one first."""
        for made in (to or path,) if (path in self.guard._made if to else not going) else ():
            if not os.path.lexists(made):
                self.guard._made.add(made)
        if self.guard.on_write and os.getpid() == self.guard._pid:
            self.guard.on_write(Path(path), going=going, to=Path(to) if to else None)

    def _is_scratch(self, path: str) -> bool:
        """New files in temporary and cache folders, and compiled modules: nobody's business."""
        places, made = self.guard.places, self.guard._made
        if "/__pycache__" in path.replace(os.sep, "/") and (
            _by_import() or places.of(path) not in ("pyptr", "control")
        ):
            return True
        if places.of(path) != "temp":
            return False
        for new in _upwards(path):
            if new in made or os.path.lexists(new):
                return new in made
            if os.path.isdir(os.path.dirname(new)):
                made.add(new)
                return True
        return False

    def _check(self, op: Op, rows: list[Row], hint: str = "") -> None:
        verdict, by_mode = _judge(op, self.news(rows), self.guard)
        if verdict.action == "allow" or (by_mode and self.approved and verdict.action == "ask"):
            return
        if by_mode and _importing(self.guard.places.libraries):
            return
        line, source = _agent_line()
        verdict.summary = _redact.redact(verdict.summary + (f" (line {line}: {source})" if line else ""))
        asks = verdict.action == "ask"
        why = self._answer(op, verdict, by_mode, source) if asks else DENIED_TEXT.format(verdict.reason)
        if not why:
            return
        if os.getpid() != self.guard._pid:
            workers = sys.modules.get("multiprocessing.process")
            parent = workers and workers.parent_process()
            if parent and parent.pid == os.getppid():  # a worker hands an Exception to its pool, and no `Denied`
                raise PermissionDenied(f"{verdict.summary}: {why}")
            # an exception would make another child go on as a second copy of the program
            os.write(2, f"{verdict.summary}: {why}\n".encode(errors="replace"))
            os._exit(126)
        text = f"{verdict.summary}: {why}" + DURING_TEXT * bool(line) + hint
        if text not in self.guard.notes:
            self.guard.notes.append(text)
        raise Denied(text)

    def _answer(self, op: Op, verdict: Verdict, by_mode: bool, source: str) -> str:
        """Ask once: the answer holds for this operation and below its folder."""
        with self.guard._lock:
            if by_mode and self.approved:  # said to another thread
                return ""
            for kind, target, yes in self.answers:
                below = kind in ("read", "write", "delete", "chdir") and is_inside(op.target, [target])
                if kind == op.kind and (op.target == target or below):
                    return "" if yes else DENIED_TEXT.format("the user said no")
            if self.over:
                return DENIED_TEXT.format(f"{verdict.reason}, and the call that started this thread is over")
            refusal, answered = _ask(verdict, self.guard, "python", source)
            if answered or not refusal:
                self.answers.append((op.kind, op.target, not refusal))
            self.approved |= by_mode and not refusal
            return refusal


def _whole(path: Any, fd: Any) -> str:
    """The path that an operation gives, from the root on. A `~` means nothing to Python's `open`."""
    if isinstance(path, int):
        return _fd_path(path)
    path = os.fsdecode(path)
    if isinstance(fd, int) and fd >= 0:
        return os.path.join(_fd_path(fd), path)
    return path if os.path.isabs(path) else os.path.join(os.getcwd(), path)


def _resolve(path: str, *, follow: bool) -> str:
    """The real path. The last part keeps its name when the operation is about the link itself."""
    path = real_path(path, link=True)
    return real_path(path) if follow and os.path.islink(path) else path


def _fd_path(fd: int) -> str:
    if sys.platform == "darwin":
        import fcntl

        return os.fsdecode(fcntl.fcntl(fd, 50, bytes(1024)).rstrip(b"\0"))  # F_GETPATH
    return os.readlink(f"/proc/self/fd/{fd}")


def _frames() -> Iterator[types.FrameType]:
    """From the operation outwards to the agent's code, or to the start of the thread."""
    frame: types.FrameType | None = sys._getframe(1)
    while frame:
        if frame.f_code.co_filename != __file__:
            yield frame
        if frame.f_code.co_filename.startswith(CODE_PREFIX):
            return
        frame = frame.f_back


def _agent_line() -> tuple[int, str]:
    *_, last = _frames()
    name = last.f_code.co_filename
    if not name.startswith(CODE_PREFIX):
        return 0, ""
    return last.f_lineno, linecache.getline(name, last.f_lineno).strip()


def _by_import() -> bool:
    return next(_frames()).f_code.co_filename.startswith("<frozen importlib")


def _loading_module(path: str) -> bool:
    return (path.endswith((".py", ".pyc")) or not secret_file(path)) and _by_import()


def _logging_in() -> bool:
    """Whether a package looks up the login of a host in `.netrc` for itself, as `requests` does for every request."""
    names = [frame.f_code.co_filename.replace(os.sep, "/") for frame in islice(_frames(), 3)]
    return names[0].endswith("/netrc.py") and all("/site-packages/" in name for name in names[1:])


def _importing(libraries: tuple[str, ...]) -> bool:
    """Whether a library does this while it is imported, as matplotlib lists the fonts."""
    inner = ""
    for frame in _frames():
        name = frame.f_code.co_filename
        if name.startswith("<frozen importlib"):
            if inner.startswith(libraries):
                return True
        else:
            inner = name
    return False


_LOOKUPS = ("os", "collections.abc", "posixpath", "ntpath", "pyptr._evaluate")  # between a reader and `os.environ`


def read_variable(name: str) -> None:
    """Agent code read an environment variable: judge a secret name like a secret file that is read."""
    call = _own(_active.get())
    if call is None or not _redact.is_secret_name(name):
        return
    frame: types.FrameType | None = sys._getframe(1)
    while frame and frame.f_globals.get("__name__") in _LOOKUPS:
        if frame.f_code.co_name == "__contains__":
            return
        frame = frame.f_back
    file = frame.f_code.co_filename if frame else ""
    installed = is_inside(file, call.guard.places.libraries) or re.search(r"[/\\](site|dist)-packages[/\\]", file)
    if not file or installed or file.startswith((_PYPTR, "<frozen ")):
        return
    with _active.use(None):
        rows = [Row(4, "secret", name, why=_ASKED_TEXT["secret"].format(name))]
        call._check(Op("read", name), rows)
        call.uses(rows)


def _gate_thread(call: _Call, function: Any) -> None:
    """A thread that gated code starts is gated too: its `run` sets the gate in the thread's own context."""
    thread = getattr(function, "__self__", None)
    if isinstance(thread, threading.Thread):
        run = _inside(call, thread.run)

        def gated() -> None:
            vars(thread).pop("run", None)
            try:
                run()
            except Denied as error:  # it names the line, and the frames are those of this module
                error.__traceback__ = None
                thread._invoke_excepthook(thread)  # type: ignore[attr-defined]

        thread.run = gated  # type: ignore[method-assign]


def _inside[T](call: _Call, fn: Callable[..., T]) -> Callable[..., T]:
    @wraps(fn)
    def of_agent(*args: Any, **kwargs: Any) -> T:
        with _active.use(call), _lane.marked(True):  # so that it cannot change the settings either
            return fn(*args, **kwargs)

    return of_agent


def in_call[T](fn: Callable[..., T]) -> Callable[..., T]:
    """A function that agent code hands to pyptr for later, such as a listener: it stays gated by that call.

    Outside agent code the function itself.
    """
    call = _own(_active.get())
    return _inside(call, fn) if call else fn


def _own(active: _Call | _Trusted | None) -> _Call | None:
    return active.call if isinstance(active, _Trusted) else active


_REDIRECTS = ("call", "_start", "_popen", "_system", "_shell_system")  # of `_evaluate`: what agent code starts


class _Trusted:
    """pyptr's own work on a call. Agent code that it calls, such as a tool or a `__str__`, stays gated."""

    def __init__(self, call: _Call | None, guard: Guard | None) -> None:
        self.call, self.guard = call, guard

    def on(self, event: str, args: tuple[Any, ...]) -> None:
        frame: types.FrameType | None = sys._getframe(2)  # what does it, past the hook
        while frame:
            file, name = frame.f_code.co_filename, frame.f_code.co_name
            if file.startswith(CODE_PREFIX) or name == "of_agent":
                call = self.call or _current(cast(Guard, self.guard))
                with _active.use(call):
                    return call.on(event, args)
            if file.startswith(_PYPTR) and (name not in _REDIRECTS or not file.endswith("_evaluate.py")):
                return None
            frame = frame.f_back
        return None


def _current(guard: Guard) -> _Call:
    if guard._call is None or guard._call.over:
        guard._call = _Call(guard)
    return guard._call


@contextmanager
def armed(guard: Guard) -> Iterator[None]:
    """Watch what this thread, and the threads it starts, do inside the block, and ask or refuse at that moment."""
    _install()
    call = _current(guard)
    guard.notes.clear()
    guard.spawned = False
    try:
        with _active.use(call):
            yield
    finally:
        call.over = True


@contextmanager
def trusted(guard: Guard | None = None) -> Iterator[None]:
    """pyptr's own file, process and network work, and the threads it starts, are not gated.

    Code of the agent that it calls back is, by the running call or else by a call of `guard`.
    """
    active = _active.get()
    if not isinstance(active, _Trusted):
        active = _Trusted(active, guard) if active or guard else None
    with _active.use(active):
        yield


# ---------------------------------------------------------------- public


def risk(code: str, *, kind: str = "python", ns: Mapping[str, Any] | None = None) -> Risk:
    """How far code reaches, read from its text. Nothing is run.

    Args:
        code: Python code, or a command line with `kind="sh"`.
        kind: "python" or "sh".
        ns: The objects the code would work on, by name. The default are those of the caller.

    Returns:
        The level, 0 (read-only) to 4 (critical), its label, and the parts of the code that make it so: `rows`, or
        `reasons` as text.

    Raises:
        ConfigError: The kind is not known, or the Python code is not valid.

    Examples:
        >>> print(pyptr.risk("shutil.rmtree('build')"))
        risk 3 (dangerous)
          [3 delete] shutil.rmtree('build')
    """
    from ._workspace import caller_frame, of_frame

    guard = Guard("auto", _config.project_root(), Rules(), None)
    if kind == "sh":
        rows = _command_rows(code, os.getcwd(), guard)
    elif kind == "python":
        reading = read_code(code, guard, of_frame(caller_frame()) if ns is None else ns)
        if reading is None:
            raise ConfigError("The code is not valid Python.")
        rows = [*reading.rows, *([Row(4, "refused", text=reading.refused)] if reading.refused else [])]
    else:
        raise ConfigError(f'The kind is "python" or "sh", not "{kind}".')
    rows = sorted((row for row in rows if row.level), key=lambda row: -row.level)
    level = rows[0].level if rows else 0
    return Risk(level, LABELS[level], rows)


def mode_text(mode: str, *, can_ask: bool) -> str:
    """The <mode> block that tells the model what runs, what asks and what is refused."""
    text = MODE_TEXT[mode].format(ask=PLAN_ASK_TEXT if can_ask else "")
    if not can_ask:
        text += " " + (STOP_MODE_TEXT if _config.get("noninteractive_ask") == "stop" else NOBODY_MODE_TEXT)
    return f'<mode name="{mode}">\n{text}\n</mode>'
