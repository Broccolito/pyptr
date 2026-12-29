"""Plugins: installed packages and folders that add tools, commands, skills, agents and prompts."""

from __future__ import annotations

import json
import operator
import os
import re
import sys
import threading
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import _config, _registry, _skills
from ._errors import ConfigError, PermissionDenied, PyptrError
from ._lane import in_agent
from ._redact import redact

if TYPE_CHECKING:
    from ._mcp.namespace import Listing
    from ._session import Session

API = (1, 0)  # what `"pyptr": {"api": ">= 1.0, < 2"}` in a manifest is compared with
FAILED_TEXT = 'The plugin "{}" is not used: {}'
MARKET_TEXT = "it is a marketplace of plugins; name the folder of one of them"
EMPTY_TEXT = "it has no skills, agents, prompts or extensions"
_KINDS = ("skills", "agents", "prompts")


@dataclass
class _Plugin:
    name: str
    path: Path | None = None
    entry: Any = None  # the entry point of an installed package
    version: str | None = None
    folders: list[tuple[str, Path, str]] = field(default_factory=list)  # kind, path, prefix of the names
    notes: list[str] = field(default_factory=list)  # what is left out
    error: str | None = None
    loaded: bool = False
    source: str = "user"
    blocked: str = ""  # why it is not used: untrusted, off, hidden

    @property
    def state(self) -> str:
        return "loaded" if self.loaded else "failed" if self.error else self.blocked or "found"


_known: dict[Path | str, _Plugin] = {}  # by folder or entry point, for the whole process
_given: list[Path] = []  # folders that a call or a setting named
_news: list[str] = []  # for the person, with the next run
_told: set[str] = set()
_lock = threading.RLock()


# ---------------------------------------------------------------- what is there


def _all() -> list[_Plugin]:
    """The plugins that can be found, without running any of their code. The first of a name hides the others."""
    root = _config.project_root()
    trusted = root is not None and _config.trusted(root)
    found: list[_Plugin] = []

    def add(folder: Path, source: str) -> None:
        if folder not in _known:
            _known[folder] = _read(folder)
        if (plugin := _known[folder]) not in found:
            plugin.source, plugin.blocked = source, "" if trusted or source != "project" else "untrusted"
            found.append(plugin)

    with _lock:
        for top, source in (root and root / ".pyptr", "project"), (_config.home(), "user"):
            for folder in _below(top / "plugins") if top else ():
                add(folder, source)
        for folder in _given:
            add(folder, "project" if root and folder.is_relative_to(root) else "user")
        found += _packages()
        off = {name[1:] for name in _config.get("plugins") if name.startswith("-")}
        names = set()
        for plugin in found:
            if plugin.entry:
                plugin.blocked = ""
            if plugin.name in off and not plugin.loaded:
                plugin.blocked = plugin.blocked or "off"
            if plugin.blocked != "untrusted":  # one that is not trusted hides none
                plugin.blocked = "hidden" if plugin.name in names else plugin.blocked
                names.add(plugin.name)
    return found


def _below(top: Path) -> list[Path]:
    """The folders in a folder by name; none when it cannot be read."""
    try:
        return [x.resolve() for x in sorted(top.iterdir()) if x.is_dir() and not x.name.startswith(".")]
    except (OSError, RuntimeError):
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
    plugin = _Plugin(folder.name, folder)
    files = [folder / "plugin.json", folder / ".claude-plugin/plugin.json"]
    file = next((file for file in files if file.is_file()), None)
    meta: Any = {}
    if file:
        try:
            meta = json.loads(file.read_text("utf-8-sig"))
        except (OSError, ValueError, RecursionError) as error:
            plugin.error = f"{file.name} cannot be read: {error}"
            return plugin
        if not isinstance(meta, dict):
            plugin.error = f"{file.name} is not a JSON object"
            return plugin
    elif (folder / ".claude-plugin/marketplace.json").is_file():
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
        for path in dict.fromkeys(_paths(folder, named, plugin.notes)):
            if kind == "commands":
                plugin.folders.append(("prompts", path, f"{plugin.name}:"))
            else:
                plugin.folders.append((kind, path, ""))
    if "hooks" in meta or (folder / "hooks").exists():
        plugin.notes.append("its hooks are not used; pyptr.hook() in extensions/*.py adds hooks")
    if "mcpServers" in meta or (folder / ".mcp.json").exists():
        plugin.notes.append("its MCP servers are not added; pyptr.mcp_add() adds one")
    if not plugin.folders and not _extensions(plugin):
        plugin.error = EMPTY_TEXT
    return plugin


def _fits(wanted: str) -> bool:
    """Whether the version of the interface is one that a manifest asks for."""
    signs = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "==": operator.eq}
    asked = re.findall(r"([<>]=?|==)\s*(\d+)(?:\.(\d+))?", wanted, re.ASCII)
    return all(signs[sign](API, (int(major), int(minor or 0))) for sign, major, minor in asked)


def _paths(folder: Path, value: Any, notes: list[str]) -> Iterator[Path]:
    """The files and folders that a manifest names, below the plugin only."""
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
            yield path


def _extensions(plugin: _Plugin) -> list[Path]:
    return sorted((plugin.path / "extensions").glob("*.py")) if plugin.path else []


def folders(kind: str) -> Iterator[_skills.Place]:
    """Where plugins keep their "skills", "agents" or "prompts"."""
    for plugin in _all():
        if not plugin.error and not plugin.blocked:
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
    load(_skills.names(session.settings.get("plugins")))
    _skills.pin(session)
    with _lock:
        news = _news.copy()
        _news.clear()
    return news


def load(wanted: Iterable[str] = ()) -> None:
    """Load what is not loaded yet, for the whole process: plugins that are found, those of the setting, and `wanted`.

    Code of the model loads none.
    """
    if in_agent():
        loaded = [plugin for plugin in _all() if plugin.loaded]
        for text in wanted:  # nothing is remembered of what it asks for: the next session would load it
            if not any(text in (plugin.name, str(plugin.path)) for plugin in loaded):
                raise PermissionDenied(f"Code that the model runs cannot load the plugin {text}.")
        return
    with _lock:
        for text in _config.get("plugins"):
            if not text.startswith("-"):
                try:
                    _named(text, _config.project_root())
                except PyptrError as error:
                    _tell(FAILED_TEXT.format(text, error))
        for plugin in _all():
            if not plugin.blocked:
                _load(plugin)
        for text in wanted:
            plugin = _named(text)
            if plugin.error:  # it may have been repaired; if not, that is said again
                _told.discard(FAILED_TEXT.format(plugin.name, plugin.error))
                _known.pop(plugin.path or "", None)
                plugin = _named(text)
            _load(plugin)


def _named(text: str, base: Path | None = None) -> _Plugin:
    """The plugin of a name, or in a folder when the text looks like a path, which may be relative to `base`."""
    if re.search(r"[/\\]|^[.~]", text):
        try:
            folder = Path(base or "", os.path.expanduser(text)).resolve()
            there = folder.is_dir()
        except (OSError, ValueError, RuntimeError):  # it is no path
            there = False
        if not there:
            raise ConfigError(f"There is no folder {text}.")
    else:
        for plugin in _all():
            if plugin.name == text and plugin.blocked in ("", "off"):
                return plugin
        if not (folder_ := _installed(text)):
            untrusted = any(plugin.name == text for plugin in _all())
            hint = _skills.UNTRUSTED_TEXT if untrusted else _skills.near(text, [plugin.name for plugin in _all()])
            raise ConfigError(f'There is no plugin "{text}".', hint=hint)
        folder = folder_
    if folder not in _given:
        _given.append(folder)
    plugin = next(plugin for plugin in _all() if plugin.path == folder)
    if plugin.blocked == "untrusted":
        raise ConfigError(f"The plugin {text} is in a project that is not trusted.", hint=_skills.UNTRUSTED_TEXT)
    return plugin


def _installed(name: str) -> Path | None:
    """The folder of a plugin that Claude Code installed, the newest one."""
    try:
        file = Path.home() / ".claude/plugins/installed_plugins.json"
        listed = json.loads(file.read_text("utf-8"))["plugins"]
        installs = [x for key, rows in listed.items() if key.partition("@")[0] == name for x in rows]
        installs.sort(key=lambda x: str(x.get("lastUpdated")), reverse=True)
        paths = [Path(x["installPath"]).resolve() for x in installs]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return next((path for path in paths if path.is_dir()), None)


def _load(plugin: _Plugin) -> None:
    """Run the code of a plugin. When it fails, nothing that it added stays, and the person is told."""
    from . import _providers, _team

    if plugin.loaded:
        return
    before, agents, modules = dict(_providers._registered), _team._defined, set(sys.modules)
    try:
        if plugin.error:
            raise ConfigError(plugin.error)
        with _registry.loading(f"plugin:{plugin.name}"):
            if plugin.entry:
                made = plugin.entry.load()
                if callable(made):
                    made()
                file = getattr(sys.modules.get(plugin.entry.module), "__file__", None)
                if file and Path(file).name == "__init__.py":  # a package can bring folders too
                    top = Path(file).parent
                    plugin.path = top
                    plugin.folders = [(kind, top / kind, "") for kind in _KINDS if (top / kind).is_dir()]
            for file in _extensions(plugin) if not plugin.entry else ():
                _run_file(file, plugin.name)
        plugin.loaded = True
    except BaseException as error:
        _providers._registered.clear()
        _providers._registered.update(before)
        _team._defined = agents
        for name in set(sys.modules) - modules:
            if name.startswith("pyptr_plugin_"):
                del sys.modules[name]
        if not isinstance(error, Exception | SystemExit):  # Ctrl-C
            raise
        known = isinstance(error, PyptrError)
        plugin.error = redact(str(error) if known else f"{type(error).__name__}: {error}")
        _tell(FAILED_TEXT.format(plugin.name, plugin.error))


def _run_file(file: Path, name: str) -> None:
    """Import one extension under a name of its own."""
    from importlib.util import module_from_spec, spec_from_file_location

    module_name = re.sub(r"\W", "_", f"pyptr_plugin_{name}_{file.stem}")
    spec = spec_from_file_location(module_name, file)
    assert spec and spec.loader
    module = module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)


def _tell(text: str) -> None:
    """Keep a notice for the next run; the same one is given once."""
    if text not in _told:
        _told.add(text)
        _news.append(text)


def plugins() -> Listing:
    """List the plugins: installed packages, and folders in `.pyptr/plugins` and `~/.pyptr/plugins`.

    A plugin is a folder with any of `skills/`, `agents/`, `prompts/` and `extensions/*.py` (code that calls
    `pyptr.tool`, `pyptr.command` and so on), and an optional `plugin.json` with its name and version; or a package
    with an entry point in the group `pyptr.plugins`. Plugins load when the first session starts. Those of a project
    load only when it is trusted. The setting `plugins` names more folders, and `-name` turns one off.

    Returns:
        One dict per plugin: `name`, `version`, `source`, `state` (found, loaded, failed, off, untrusted or hidden by
        another one of its name), `registered`, `error` and `path`. It prints as a table. No code of a plugin is run.

    Examples:
        >>> pyptr.plugins()
    """
    from . import _team
    from ._mcp.namespace import Listing

    added: dict[str, list[str]] = {}
    for row in _registry.listing():
        added.setdefault(row["source"], []).append(f"{row['kind']} {row['name']}")
    for kind, rows in ("skill", _skills.skills()), ("agent", _team.agents()):
        for row in rows:
            added.setdefault(row["source"], []).append(f"{kind} {row['name']}")
    for template in _skills.templates().values():
        added.setdefault(template.source, []).append(f"/{template.name}")
    found = Listing()
    notes = []
    for plugin in _all():
        about = {"name": plugin.name, "version": plugin.version, "source": plugin.source, "state": plugin.state}
        registered = ", ".join(added.get(f"plugin:{plugin.name}", ())) if plugin.state in ("found", "loaded") else ""
        path = None if plugin.path is None else str(plugin.path)
        found.append({**about, "registered": registered, "error": plugin.error, "path": path})
        notes += [f"{plugin.name}: {note}." for note in dict.fromkeys(plugin.notes)]
    untrusted = [_skills.UNTRUSTED_TEXT] if any(plugin.blocked == "untrusted" for plugin in _all()) else []
    found.footer = "\n".join([*untrusted, *notes])
    return found
