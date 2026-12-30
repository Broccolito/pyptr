"""Plugins: installed packages and folders that add tools, commands, skills, agents and prompts."""

from __future__ import annotations

import json
import operator
import os
import re
import sys
import threading
from collections.abc import Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from . import _config, _registry, _skills
from ._errors import ConfigError, PermissionDenied, PyptrError
from ._lane import by_agent, fork_safe
from ._redact import redact
from ._text import Listing

if TYPE_CHECKING:
    from ._session import Session

API = (1, 0)  # what `"pyptr": {"api": ">= 1.0, < 2"}` in a manifest is compared with
FAILED_TEXT = 'The plugin "{}" is not used: {}'
MARKET_TEXT = "it is a marketplace of plugins; name the folder of one of them"
EMPTY_TEXT = "it has no skills, agents, prompts, extensions or MCP servers"
TAKEN_TEXT = "The plugin {} brings something whose name is taken already, and it is left out: {}."
_KINDS = ("skills", "agents", "prompts")
_MANIFESTS = ("plugin.json", ".claude-plugin/plugin.json")


@dataclass
class _Plugin:
    name: str
    path: Path | None = None
    entry: Any = None  # the entry point of an installed package
    version: str | None = None
    folders: list[tuple[str, Path, str]] = field(default_factory=list)  # kind, path, prefix of the names
    servers: list[tuple[Path, dict[str, Any]]] = field(default_factory=list)  # MCP servers by name, and their file
    stamp: list[Any] = field(default_factory=list)  # of the files that count
    notes: list[str] = field(default_factory=list)  # what is left out
    error: str | None = None
    loaded: bool = False
    source: str = "user"
    blocked: str = ""  # why it is not used: untrusted, off, hidden

    @property
    def state(self) -> str:
        return "loaded" if self.loaded else "failed" if self.error else self.blocked or "found"


_known: dict[Path | str, _Plugin] = {}  # by folder or entry point, for the whole process
chosen: list[Path] = []  # folders that a call or a setting named
_news: list[str] = []  # for the person, with the next run
_told: set[str] = set()
_lock = fork_safe(threading.RLock())


# ---------------------------------------------------------------- what is there


def known() -> list[_Plugin]:
    """The plugins that can be found, without running any of their code. The first of a name hides the others."""
    root = _config.project_root()
    trusted = root is not None and _config.trusted(root)
    with _lock:
        sources = dict.fromkeys(_below(root / ".pyptr/plugins") if root else (), "project")
        # A link in the project to a folder of the person makes it no less theirs.
        sources |= dict.fromkeys(_below(_config.home() / "plugins"), "user")
        for folder in chosen:
            if root and folder.is_relative_to(root):
                sources.setdefault(folder, "project")
            else:
                sources[folder] = "user"
        for folder, source in sources.items():
            if folder not in _known:
                _known[folder] = _read(folder)
            _known[folder].source = source
            _known[folder].blocked = "" if trusted or source != "project" else "untrusted"
        found = [*(_known[folder] for folder in sources), *_packages()]
        off = {name[1:] for name in _config.get("plugins") if name.startswith("-")}
        names = set()
        for plugin in found:
            if plugin.entry:
                plugin.blocked = ""
            if plugin.name in off and not (plugin.entry and plugin.loaded):  # a package registers only once
                plugin.blocked = plugin.blocked or "off"
            if plugin.blocked != "untrusted":  # one that is not trusted hides none
                plugin.blocked = "hidden" if plugin.name in names else plugin.blocked
                names.add(plugin.name)
    return found


def _below(top: Path) -> list[Path]:
    """The folders and Python files in a folder by name; none when it cannot be read."""
    try:
        found = [Path(os.path.realpath(x)) for x in sorted(top.iterdir()) if x.name[0] not in "._"]
        return [x for x in found if os.path.isdir(x) or x.suffix == ".py"]
    except OSError:
        return []


def _packages() -> list[_Plugin]:
    """The installed packages with an entry point in the group `pyptr.plugins`; looked up once."""
    if "packages" not in _known:
        from importlib.metadata import entry_points

        _known["packages"] = _Plugin("")
        for entry in entry_points(group="pyptr.plugins"):
            version = entry.dist.version if entry.dist else None
            _known[f"package {entry.name}"] = _Plugin(entry.name, entry=entry, version=version, source="package")
    return [plugin for plugin in _known.values() if plugin.entry]


def _read(folder: Path) -> _Plugin:
    """What a folder says about itself. It never raises: a manifest that cannot be used is the plugin's error."""
    plugin = _Plugin(folder.stem if os.path.isfile(folder) else folder.name, folder, stamp=_stamp(folder))
    file = _manifest(folder)
    meta: Any = {}
    if file:
        meta, problem = _json(file, folder)
        if problem:
            plugin.error = problem
            return plugin
    elif os.path.isfile(folder / ".claude-plugin/marketplace.json"):
        plugin.error = MARKET_TEXT
        return plugin
    name, version, ours = meta.get("name"), meta.get("version"), meta.get("pyptr")
    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][\w.-]*", name):
        plugin.name = name
    plugin.version = str(version) if version is not None else None
    wanted = str(ours.get("api", "")) if isinstance(ours, dict) else ""
    if not _fits(wanted):
        plugin.error = f"it needs version {wanted} of the plugin interface, and this is {API[0]}.{API[1]}"
        return plugin
    for kind in (*_KINDS, "commands"):
        named = meta.get(kind, kind)
        if kind == "skills" and file and file.parent != folder:  # Claude's adds to the folder of that name
            named = ["skills", *(named if isinstance(named, list) else [named])]
        of, prefix = ("prompts", f"{plugin.name}:") if kind == "commands" else (kind, "")
        plugin.folders += [(of, path, prefix) for path in _paths(folder, named, plugin.notes)]
    if "hooks" in meta or os.path.exists(folder / "hooks"):
        plugin.notes.append("its hooks are not used; pyptr.hook() in extensions/*.py adds hooks")
    named = meta.get("mcpServers")
    if isinstance(named, dict):
        plugin.servers.append((file or folder, named))
    for path in _server_files(folder, named, plugin.notes):
        found, problem = _json(path, folder)
        servers = found.get("mcpServers", found)
        if problem or not servers or not isinstance(servers, dict):
            plugin.notes.append(f"its MCP servers are not added: {problem or path.name + ' lists none'}")
        else:
            plugin.servers.append((path, servers))
    try:
        os.listdir(folder / "extensions")
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as error:  # without its code it may lack a guard that the person relies on
        plugin.error = f"extensions/ cannot be read: {error.strerror}"
        return plugin
    if not plugin.folders and not plugin.servers and not _code(folder):
        plugin.error = EMPTY_TEXT
    return plugin


def _json(file: Path, folder: Path) -> tuple[dict[str, Any], str]:
    """The object in a file of a plugin, whose folder it may name, and what is wrong with it."""
    here = json.dumps(str(folder))[1:-1]
    try:
        found = json.loads(re.sub(r"\$\{(CLAUDE|PYPTR)_PLUGIN_ROOT\}", lambda _: here, file.read_text("utf-8-sig")))
    except (OSError, ValueError, RecursionError) as error:
        return {}, f"{file.name} cannot be read: {error}"
    return (found, "") if isinstance(found, dict) else ({}, f"{file.name} is not a JSON object")


def _manifest(folder: Path) -> Path | None:
    return next((folder / name for name in _MANIFESTS if os.path.isfile(folder / name)), None)


def _server_files(folder: Path, named: Any, notes: list[str]) -> list[Path]:
    """The files with MCP servers; `named` is what the manifest has under `mcpServers`."""
    return _paths(folder, [".mcp.json", *(named if isinstance(named, list) else [named])], notes)


def files(path: Path) -> list[Path]:
    """The files of a plugin that pyptr runs or reads as configuration."""
    if os.path.isfile(path):
        return _code(path)
    meta = _json(file, path)[0] if (file := _manifest(path)) else {}
    return [*(path / name for name in _MANIFESTS), *_server_files(path, meta.get("mcpServers"), []), *_code(path)]


def _stamp(folder: Path) -> list[Any]:
    """What changes with the code, the manifest and the folders of a plugin."""
    out: list[Any] = [kind for kind in (*_KINDS, "commands") if os.path.exists(folder / kind)]
    for file in files(folder):
        with suppress(OSError):
            found = file.stat()
            out.append((file, found.st_mtime_ns, found.st_size))
    return out


def _fits(wanted: str) -> bool:
    """Whether the version of the interface is one that a manifest asks for."""
    signs = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "==": operator.eq}
    asked = re.findall(r"([<>]=?|==)\s*(\d+)(?:\.(\d+))?", wanted, re.ASCII)
    return all(signs[sign](API, (int(major), int(minor or 0))) for sign, major, minor in asked)


def _paths(folder: Path, value: Any, notes: list[str]) -> list[Path]:
    """The files and folders that a manifest names, below the plugin only."""
    found: dict[Path, None] = {}
    for text in value if isinstance(value, list) else [value]:
        if not isinstance(text, str):
            continue
        try:
            path = (folder / text.replace("\\", "/")).resolve()
            there = path.exists()
        except (OSError, ValueError, RuntimeError):  # it is no path
            continue
        if not path.is_relative_to(folder):
            notes.append("a path outside the plugin was ignored")
        elif there:
            found[path] = None
    return list(found)


def _extensions(plugin: _Plugin) -> list[Path]:
    return _code(plugin.path) if plugin.path and not plugin.entry else []


def _code(path: Path) -> list[Path]:
    """The Python files of a plugin; none when the folder cannot be read, which glob() raises for on Python 3.12."""
    try:
        return [path] if os.path.isfile(path) else sorted((path / "extensions").glob("*.py"))
    except OSError:
        return []


def _used() -> list[_Plugin]:
    _choose()
    # one that the setting turns off is loaded only while a call names it
    return [x for x in known() if not x.error and (not x.blocked or (x.loaded and x.blocked == "off"))]


def mcp_servers() -> list[tuple[str, str, Path, dict[str, Any]]]:
    """The MCP servers of the plugins in use: plugin, "project" or "user", file, and its entries by server name.

    An entry is one of `mcpServers` in Claude's format, with the folder of the plugin filled in.
    """
    return [
        (plugin.name, "project" if plugin.source == "project" else "user", file, servers)
        for plugin in _used()
        for file, servers in plugin.servers
    ]


def folders(kind: str) -> Iterator[_skills.Place]:
    """Where plugins keep their "skills", "agents" or "prompts"."""
    for plugin in _used():
        for of, path, prefix in plugin.folders:
            if of == kind:
                yield _skills.Place(path, f"plugin:{plugin.name}", prefix=prefix)


# ---------------------------------------------------------------- loading


def prepare(session: Session) -> list[str]:
    """Load the plugins and check the skills of a session, before its tools are collected.

    Returns:
        What the person should know, such as a plugin that failed. The session runs without it.

    Raises:
        ConfigError: `plugins=` or `skills=` names something that is not there or not trusted.
    """
    wanted, above = _skills.names(session.settings.get("plugins")), session.parent
    while above is not None and not by_agent():  # what a call names stays for its sub-agents
        wanted += _skills.names(above.settings.get("plugins"))
        above = above.parent
    load(wanted)
    _skills.pin(session)
    with _lock:
        news = _news.copy()
        _news.clear()
    return news


def load(wanted: Iterable[str] = ()) -> None:
    """Load what is not loaded yet, for the whole process: plugins that are found, those of the setting, and `wanted`.

    A plugin whose code or manifest changed is taken back first and loaded again; one that is hidden or not trusted any
    more is only taken back. Code of the model loads none.
    """
    if by_agent():
        loaded = {x for plugin in known() if plugin.loaded for x in (plugin.name, plugin.path)}
        for text in wanted:  # nothing is remembered of what it asks for: the next session would load it
            if not loaded & {text, _folder(text) or text}:
                raise PermissionDenied(f"Code that the model wrote cannot load the plugin {text}.")
        return
    wanted = list(wanted)
    asked = {*wanted, *map(_folder, wanted)}
    with _lock:
        for plugin in list(_known.values()):
            if plugin.path and not plugin.entry and plugin.stamp != _stamp(plugin.path):
                _forget(plugin)
        _choose()
        for plugin in known():
            # one that is off but named stays: its guards must not be gone for a moment while others of a team work
            named = plugin.blocked == "off" and (plugin.name in asked or plugin.path in asked)
            if plugin.loaded and plugin.blocked and not named:
                _forget(plugin)
        for plugin in known():
            if not plugin.blocked:
                _load(plugin)
        for text in wanted:
            plugin = _named(text)
            if plugin.error:  # it may have been repaired; if not, that is said again
                _forget(plugin)
                plugin = _named(text)
            _load(plugin)


def _choose() -> None:
    """Find the plugins that the setting names. One that is not there is news for the person."""
    if by_agent():  # code of the model adds none
        return
    with _lock:
        for text in _config.get("plugins"):
            if not text.startswith("-"):
                try:
                    _named(text, _config.project_root())
                except PyptrError as error:
                    _tell(FAILED_TEXT.format(text, error))


def _forget(plugin: _Plugin) -> None:
    """Take back what a plugin added, so that it is read again."""
    _told.discard(FAILED_TEXT.format(plugin.name, plugin.error))
    if plugin.path in _known:
        del _known[plugin.path]
    if plugin.loaded:
        _registry.drop(lambda _, entry: entry.source == f"plugin:{plugin.name}")
        plugin.loaded = False
    for file in _extensions(plugin):
        sys.modules.pop(_module(file, plugin.name), None)


def _named(text: str, base: Path | None = None) -> _Plugin:
    """The plugin of a name, or in a folder when the text looks like a path, which may be relative to `base`."""
    if re.search(r"[/\\]|^[.~]", text):
        if (folder := _folder(text, base)) is None:
            raise ConfigError(f"There is no folder or Python file {text}.")
    else:
        found = known()
        for plugin in found:
            if plugin.name == text and plugin.blocked in ("", "off"):
                return plugin
        names = [plugin.name for plugin in found]
        if (folder := _installed(text)) is None:
            hint = _skills.UNTRUSTED_TEXT if text in names else _skills.near(text, names)
            raise ConfigError(f'There is no plugin "{text}".', hint=hint)
    if folder not in chosen:
        chosen.append(folder)
    plugin = next(plugin for plugin in known() if plugin.path == folder)
    if plugin.blocked == "untrusted":
        raise ConfigError(f"The plugin {text} is in a project that is not trusted.", hint=_skills.UNTRUSTED_TEXT)
    return plugin


def _folder(text: str, base: Path | None = None) -> Path | None:
    """The folder or Python file of a path, which may be relative to `base`; None when there is none."""
    with suppress(OSError, ValueError, RuntimeError):  # it is no path
        there = Path(base or "", os.path.expanduser(text)).resolve()
        if there.is_dir() or (there.suffix == ".py" and there.is_file()):
            return there
    return None


def _installed(name: str) -> Path | None:
    """The folder of a plugin that Claude Code installed, the newest one."""
    try:
        file = _config.user_home() / ".claude/plugins/installed_plugins.json"
        listed = json.loads(file.read_text("utf-8"))["plugins"]
        installs = [x for key, rows in listed.items() if key.partition("@")[0] == name for x in rows]
        installs.sort(key=lambda x: str(x.get("lastUpdated")), reverse=True)
        paths = [Path(os.path.realpath(x["installPath"])) for x in installs]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return next((path for path in paths if os.path.isdir(path)), None)


def _load(plugin: _Plugin) -> None:
    """Run the code of a plugin. When it fails, nothing that it added stays, and the person is told."""
    if plugin.loaded:
        return
    try:
        if plugin.error:
            raise ConfigError(plugin.error)
        with _registry.loading(f"plugin:{plugin.name}") as taken:
            if plugin.entry:
                made = plugin.entry.load()
                if callable(made):
                    made()
                file = getattr(sys.modules.get(plugin.entry.module), "__file__", None)
                if file and Path(file).name == "__init__.py":  # a package can bring folders too
                    top = plugin.path = Path(file).parent
                    plugin.folders = [(kind, top / kind, "") for kind in _KINDS if (top / kind).is_dir()]
            for file in _extensions(plugin):
                _run_file(file, plugin.name)
        plugin.loaded = True
        if taken:
            _tell(TAKEN_TEXT.format(plugin.name, ", ".join(taken)))
    except BaseException as error:
        for file in _extensions(plugin):
            sys.modules.pop(_module(file, plugin.name), None)
        if not isinstance(error, Exception | SystemExit):  # Ctrl-C
            raise
        ours = isinstance(error, PyptrError)
        plugin.error = redact(str(error) if ours else f"{type(error).__name__}: {error}")
        _tell(FAILED_TEXT.format(plugin.name, plugin.error))


def _module(file: Path, name: str) -> str:
    return re.sub(r"\W", "_", f"pyptr_plugin_{name}_{file.stem}")


def _run_file(file: Path, name: str) -> None:
    """Run one extension as a module. No bytecode file is used: it can be old, and trust does not cover it."""
    module = ModuleType(_module(file, name))
    module.__file__ = str(file)
    sys.modules[module.__name__] = module
    exec(compile(file.read_bytes(), str(file), "exec", dont_inherit=True), vars(module))


def _tell(text: str) -> None:
    """Keep a notice for the next run; the same one is given once."""
    if text not in _told:
        _told.add(text)
        _news.append(text)


def plugins() -> Listing:
    """List the plugins: installed packages, and folders in `.pyptr/plugins` and `~/.pyptr/plugins`.

    A plugin is a folder with any of `skills/`, `agents/`, `prompts/` and `extensions/*.py` (code that calls
    `pyptr.tool`, `pyptr.command` and so on), a `.mcp.json` with MCP servers, and an optional `plugin.json` with its
    name and version; or a single Python file with such code; or a package with an entry point in the group
    `pyptr.plugins`. Plugins load when the first session starts, and again after their code changed. Those of a project
    load only when it is trusted. The setting `plugins` names more folders, and `-name` turns one off.

    Returns:
        One dict per plugin: `name`, `version`, `source`, `state` (found, loaded, failed, off, untrusted or hidden by
        another one of its name), `registered`, `error` and `path`. It prints as a table. No code of a plugin is run.

    Examples:
        >>> pyptr.plugins()
    """
    from . import _team

    _choose()
    there, notes = known(), []
    added: dict[str, list[str]] = {}
    for row in _registry.listing():
        added.setdefault(row["source"], []).append(f"{row['kind']} {row['name']}")
    for kind, rows in ("skill", _skills.skills()), ("agent", _team.agents()):
        for row in rows:
            if row["path"]:
                added.setdefault(row["source"], []).append(f"{kind} {row['name']}")
    for template in _skills.templates().values():
        added.setdefault(template.source, []).append(f"/{template.name}")
    found = Listing()
    for plugin in there:
        about = {"name": plugin.name, "version": plugin.version, "source": plugin.source, "state": plugin.state}
        brought = added.get(f"plugin:{plugin.name}", [])
        brought += [f"MCP server {name}" for _, servers in plugin.servers for name in servers]
        registered = ", ".join(brought) if plugin.state in ("found", "loaded") else ""
        path = None if plugin.path is None else str(plugin.path)
        found.append({**about, "registered": registered, "error": plugin.error, "path": path})
        notes += [f"{plugin.name}: {note}." for note in dict.fromkeys(plugin.notes)]
    found.footer = _skills.footer(notes, untrusted=any(plugin.blocked == "untrusted" for plugin in there))
    return found
