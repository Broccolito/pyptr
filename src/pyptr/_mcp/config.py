"""Which MCP servers are configured: pyptr's own files, and those of other agents, which are only read."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import sys
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import unquote

from .. import _config, _lane
from .._errors import ConfigError, McpError, warn
from .._redact import is_secret_name, redact, register_secret

EXPOSURES = ("python", "direct", "deferred", "hidden")
TIMEOUT = 60.0


@dataclass(frozen=True)
class ServerSpec:
    """One configured server, as written: placeholders such as `${TOKEN}` are filled in when it is started."""

    name: str
    transport: str | None  # stdio | http | sse (refused)
    command: str | None = None
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    timeout: float = TIMEOUT
    protocol: str = "auto"  # auto | modern | legacy
    exposure: str | None = None  # None: the setting mcp.exposure
    tool_exposure: Mapping[str, str] = field(default_factory=dict)  # glob -> exposure, the first match counts
    enabled: bool = True
    trusted: bool = False  # the person vouches for what the server says about its tools
    oauth: Mapping[str, Any] = field(default_factory=dict)
    source: str = ""  # "<agent>:<scope>" or "plugin:<name>"
    path: str = ""
    also_in: tuple[str, ...] = ()
    needs_input: bool = False
    startable: bool = True  # False: from a project that is not trusted

    @property
    def own(self) -> bool:
        """Whether pyptr's own files or a plugin have it. Others can be called but are not advertised to the model."""
        return self.source.startswith(("pyptr:", "plugin:"))

    @property
    def key(self) -> str:
        """The same for two entries that start or reach the same server."""
        names = ("transport", "command", "args", "url", "env", "headers", "cwd")
        parts = {name: value for name in names if (value := getattr(self, name))}
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    @property
    def problem(self) -> tuple[str, str] | None:
        """Why it cannot be used, as a status and a sentence; None when it can."""
        name = f"MCP server {self.name}"
        if not self.enabled:
            return "disabled", f"{name} is disabled in {self.path}."
        if not self.startable:
            return "untrusted", f'{name} comes from a project you have not trusted; run pyptr.trust(".") to use it.'
        if self.transport == "sse":
            return "unsupported (sse)", (
                f"{name} uses the old HTTP+SSE transport, which pyptr does not support; use its Streamable HTTP "
                "endpoint (often the same URL ending in /mcp)."
            )
        if self.needs_input:
            return "needs input", f"{name} uses VS Code ${{input:...}} values; add it with pyptr.mcp_add()."
        if self.transport is None:
            return "incomplete", f"{name} has neither a command nor a url in {self.path}."
        return None

    def exposed(self, tool: str) -> str:
        """How the model reaches one tool: python, direct, deferred or hidden."""
        for pattern, exposure in self.tool_exposure.items():
            if fnmatch.fnmatchcase(tool, pattern):
                return exposure
        return self.exposure or _config.get("mcp.exposure")


@contextmanager
def ours() -> Iterator[None]:
    """pyptr's own file, process and network work, which the gate leaves alone also while agent code runs."""
    if not _lane.in_agent():
        yield
        return
    from .._gate import trusted

    with trusted():
        yield


# ---------------------------------------------------------------- reading


class _Source(NamedTuple):
    agent: str
    scope: str  # project | user | local
    path: Path


def _sources(root: Path | None) -> list[_Source]:
    """The files that can configure servers, strongest first."""
    user, get = _config.user_home(), os.environ.get
    if sys.platform == "win32":
        apps = Path(get("APPDATA") or user / "AppData" / "Roaming")
        r_files = apps / "R" / "config"
    elif sys.platform == "darwin":
        apps = user / "Library" / "Application Support"
        r_files = user / "Library" / "Preferences" / "org.R-project.R"
    else:
        apps = r_files = Path(get("XDG_CONFIG_HOME") or user / ".config")
    r_files = Path(get("R_USER_CONFIG_DIR") or get("XDG_CONFIG_HOME") or r_files)
    files: list[tuple[str, str, str | Path]] = [
        ("pyptr", "project", ".pyptr/mcp.json"),
        ("pyptr", "user", _config.home() / "mcp.json"),
        ("claude-code", "local", user / ".claude.json"),
        ("claude-code", "project", ".mcp.json"),
        ("claude-code", "user", user / ".claude.json"),
        ("claude-desktop", "user", apps / "Claude" / "claude_desktop_config.json"),
        ("codex", "project", ".codex/config.toml"),
        ("codex", "user", Path(get("CODEX_HOME") or user / ".codex") / "config.toml"),
        ("cursor", "project", ".cursor/mcp.json"),
        ("cursor", "user", user / ".cursor" / "mcp.json"),
        ("vscode", "project", ".vscode/mcp.json"),
        ("vscode", "user", apps / "Code" / "User" / "mcp.json"),
        ("pi", "project", ".pi/mcp.json"),
        ("pi", "user", user / ".pi" / "agent" / "mcp.json"),
        # a project's .gptr/mcp.json is not read: trust does not cover it
        ("gptr", "user", r_files / "R" / "gptr" / "mcp.json"),
    ]
    return [_Source(agent, scope, (root or Path()) / path) for agent, scope, path in files if root or scope == "user"]


def load() -> dict[str, ServerSpec]:
    """Every configured server by name. Nothing is started or contacted.

    pyptr's project file comes before its user file, then its plugins, then the files of the agents in the setting
    `mcp.import`. In a project that is not trusted every project file comes last. A server that several files configure
    alike is listed once; another name collision is settled as `<agent>_<name>` or `<plugin>_<name>`.
    """
    from .. import _plugins

    with ours():
        root = _config.project_root()
        trust = root is not None and _config.trusted(root)
        agents = ("pyptr", *_config.get("mcp.import"))
        sources = [source for source in _sources(root) if source.agent in agents]
        entries = [
            (source.agent, replace(spec, startable=source.scope != "project" or trust))
            for source in sources
            for spec in _read(source, root)
        ]
        for plugin, scope, path, servers in _plugins.mcp_servers():
            for name, entry in servers.items():
                if isinstance(entry, dict):
                    spec = _spec(name, entry, _Source("plugin", scope, path))
                    entries.append((plugin, replace(spec, source=f"plugin:{plugin}")))
    entries.sort(key=lambda entry: (not entry[1].startable, not entry[1].source.startswith("pyptr:"), not entry[1].own))
    found: dict[str, ServerSpec] = {}
    seen: dict[str, str] = {}
    for agent, spec in entries:
        if spec.startable:  # else a project that is not trusted could have any word replaced
            headers = {name: value.rpartition(" ")[2] for name, value in spec.headers.items() if "${" not in value}
            for name, value in {**spec.env, **headers}.items():
                if is_secret_name(name) and "${" not in value:
                    register_secret(name, value)
            if spec.url and "${" not in spec.url:
                query_secrets(spec.url)
        first_come = spec.source.startswith("pyptr:")
        if first_come and spec.name in found:
            continue
        if not first_come and (first := seen.get(spec.key)):
            found[first] = replace(found[first], also_in=(*found[first].also_in, spec.source))
            continue
        name, n = spec.name, 1
        while name in found:
            name = f"{agent}_{spec.name}" + (f"_{n}" if n > 1 else "")
            n += 1
        found[name] = replace(spec, name=name)
        seen.setdefault(spec.key, name)
    return found


def query_secrets(url: str) -> None:
    """Let redaction know the values in an address whose parameter has a secret-looking name, as in ?api_key=..."""
    for pair in url.partition("#")[0].partition("?")[2].split("&"):
        name, _, value = pair.partition("=")
        if is_secret_name(unquote(name)):
            register_secret(unquote(name), value)  # as written, which is how the wire log has it
            register_secret(unquote(name), unquote(value))


def _read(source: _Source, root: Path | None) -> tuple[ServerSpec, ...]:
    """The servers of one file. It is parsed again only after a change."""
    try:
        stat = os.stat(source.path)
    except OSError:
        return ()
    return _parse(source, root, (stat.st_mtime_ns, stat.st_size, stat.st_ino))


@lru_cache(maxsize=64)
def _parse(source: _Source, root: Path | None, version: tuple[int, ...]) -> tuple[ServerSpec, ...]:
    try:
        if source.path.suffix == ".toml":
            import tomllib

            data: Any = tomllib.loads(source.path.read_text(encoding="utf-8-sig"))
        else:
            data = _config.read_object(source.path)
    except (OSError, ValueError, ConfigError) as error:
        warn(f"The MCP servers in {source.path} are not used: {error}")
        return ()
    if source.scope == "local":  # ~/.claude.json keeps servers per project folder too
        projects = data.get("projects")
        here = os.path.normpath(str(root)).casefold()
        folders = projects.items() if isinstance(projects, dict) else ()
        data = next((value for folder, value in folders if os.path.normpath(folder).casefold() == here), None)
    section = {"codex": "mcp_servers", "vscode": "servers"}.get(source.agent, "mcpServers")
    servers = data.get(section) if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return ()
    defaults = data.get("defaults") if source.agent == "pyptr" else None
    defaults = defaults if isinstance(defaults, dict) else {}
    shared = {k: v for k, v in defaults.items() if k in ("exposure", "timeout", "protocol")}
    return tuple(_spec(name, shared | entry, source) for name, entry in servers.items() if isinstance(entry, dict))


def _spec(name: str, entry: Mapping[str, Any], source: _Source) -> ServerSpec:
    """An entry of any agent's file in one shape."""
    env, headers = _texts(entry.get("env")), _texts(entry.get("headers"))
    exposures = entry.get("toolExposure")
    timeout = entry.get("timeout")
    if source.agent == "codex":
        names = [v.get("name") if isinstance(v, dict) else v for v in _items(entry.get("env_vars"))]
        env |= {v: f"${{{v}}}" for v in names if isinstance(v, str)}
        headers |= _texts(entry.get("http_headers"))
        headers |= {k: f"${{{v}}}" for k, v in _texts(entry.get("env_http_headers")).items()}
        if variable := entry.get("bearer_token_env_var"):
            headers["Authorization"] = f"Bearer ${{{variable}}}"
        timeout = entry.get("tool_timeout_sec")
        exposures = dict.fromkeys(map(str, _items(entry.get("disabled_tools"))), "hidden")
        if enabled := _items(entry.get("enabled_tools")):
            exposures = {**{str(tool): "python" for tool in enabled}, **exposures, "*": "hidden"}
    if not isinstance(timeout, int | float) or isinstance(timeout, bool) or not 0 < timeout < math.inf:
        timeout = TIMEOUT
    elif source.agent == "claude-code" or (source.agent not in ("pyptr", "gptr", "codex") and timeout >= 1000):
        timeout /= 1000  # milliseconds
    kind, command, url = entry.get("type"), entry.get("command"), entry.get("url") or entry.get("httpUrl")
    transport = "stdio" if command else "http" if url else None
    if kind == "sse":
        transport = "sse"
    elif kind in ("http", "streamable-http", "streamableHttp") and url:
        transport = "http"
    args = tuple(map(_text, _items(entry.get("args"))))
    protocol = entry.get("protocol")
    oauth = entry.get("oauth")
    return ServerSpec(
        name=name,
        transport=transport,
        command=_text(command) if command else None,
        args=args,
        env=env,
        cwd=_text(entry["cwd"]) if entry.get("cwd") else None,
        url=_text(url) if url else None,
        headers=headers,
        timeout=float(timeout),
        protocol=protocol if protocol in ("modern", "legacy") else "auto",
        exposure=_exposure(entry.get("exposure"), source),
        tool_exposure={
            glob: exposure
            for glob, value in (exposures.items() if isinstance(exposures, dict) else ())
            if (exposure := _exposure(value, source))
        },
        enabled=entry.get("enabled") is not False and entry.get("disabled") is not True,
        trusted=(source.agent, source.scope) == ("pyptr", "user") and entry.get("trusted") is True,
        oauth=oauth if isinstance(oauth, dict) else {},
        source=f"{source.agent}:{source.scope}",
        path=str(source.path),
        needs_input=any("${input:" in text for text in (*args, *env.values(), *headers.values(), str(url))),
    )


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, default=str)


def _texts(value: Any) -> dict[str, str]:
    return {name: _text(v) for name, v in value.items() if v is not None} if isinstance(value, dict) else {}


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _exposure(value: Any, source: _Source) -> str | None:
    value = "python" if value == "r" else value  # gptr's name for it
    if value is None or value in EXPOSURES:
        return value
    if source.agent != "pyptr":
        return None
    warn(
        f'{source.path}: the exposure {str(value)[:40]!r} is not one of {", ".join(EXPOSURES)}; it is read as "hidden".'
    )
    return "hidden"


# ---------------------------------------------------------------- placeholders

_PLACEHOLDER = re.compile(r"\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)")


def expand(text: str, unset: list[str] | None = None) -> str:
    """Fill in `${NAME}`, `${env:NAME}` and `${NAME:-default}`, `${userHome}` and `${workspaceFolder}`.

    The value of a variable is taken as it is; only a default, which is configuration text, is expanded in turn.
    A variable that is not set and has no default gives an empty text, and its name goes into `unset`.
    """
    out, at = [], 0
    while match := _PLACEHOLDER.search(text, at):
        end = _closing_brace(text, match.end())
        default = text[match.end() : end]
        if end < 0 or not (default == "" or default.startswith(":-")):
            out.append(text[at : match.end()])
            at = match.end()
            continue
        name = match[1]
        if name == "userHome":
            value: str | None = str(_config.user_home())
        elif name == "workspaceFolder":
            value = str(_config.project_root() or Path.cwd())
        else:
            value = os.environ.get(name)
            if value is None and not default and unset is not None:
                unset.append(name)
        out += [text[at : match.start()], expand(default[2:], unset) if value is None else value]
        at = end + 1
    return "".join(out) + text[at:]


def _closing_brace(text: str, start: int) -> int:
    depth = 1
    for at in range(start, len(text)):
        depth += {"{": 1, "}": -1}.get(text[at], 0)
        if depth == 0:
            return at
    return -1


# ---------------------------------------------------------------- changing pyptr's own files


def mcp_add(
    name: str,
    command: str | None = None,
    args: Iterable[str] = (),
    *,
    url: str | None = None,
    env: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
    exposure: str = "python",
    timeout: float = TIMEOUT,
    scope: str = "user",
) -> ServerSpec:
    """Add an MCP server to pyptr's configuration. It is started or contacted at its first use.

    A server of this name in the same file is replaced. It keeps its `toolExposure`, `cwd`, `protocol` and `oauth`, and
    `trusted` if command, args and url are the same.

    Args:
        name: 1 to 64 letters, digits, `_` or `-`. Its tools are `peter.mcp.<name>.<tool>()`.
        command: The program of a server that runs on this computer. Give this or `url`.
        args: The arguments of the program.
        url: The address of a Streamable HTTP server.
        env: Environment variables for the program. It does not see your keys unless you name them here, as
            `{"GITHUB_TOKEN": "${GITHUB_TOKEN}"}`.
        headers: HTTP headers. Secrets are placeholders here too.
        exposure: How the model reaches the tools: "python" (functions listed in the prompt), "direct" (tools of
            their own), "deferred" (found by `peter.search()`) or "hidden".
        timeout: Seconds a request may take. Progress reports of the server extend it.
        scope: "user" (`~/.pyptr/mcp.json`) or "project" (`.pyptr/mcp.json`, used once the project is trusted).

    Returns:
        The server as configured.

    Raises:
        ConfigError: An argument is wrong or holds a secret, or the file is not usable. Nothing is changed then.
        PermissionDenied: Code that the model wrote called it.

    Examples:
        >>> pyptr.mcp_add("files", "npx", ["-y", "@modelcontextprotocol/server-filesystem", "."])
    """
    _config.refuse_agent("pyptr.mcp_add()")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise ConfigError("The name of an MCP server is 1 to 64 letters, digits, _ or -.")
    if (command is None) == (url is None):
        raise ConfigError("Give either command (a program to start) or url (a Streamable HTTP server).")
    if isinstance(args, str):
        raise ConfigError('args is a list, such as ["-y", "package"].')
    if exposure not in EXPOSURES:
        raise ConfigError(f"exposure is one of {', '.join(EXPOSURES)}.")
    if not isinstance(timeout, int | float) or not 1 <= timeout < math.inf:
        raise ConfigError("timeout is a number of seconds, at least 1.")
    entry: dict[str, Any] = {"command": command, "args": list(args)} if command is not None else {"url": url}
    entry |= {key: dict(value) for key, value in (("env", env), ("headers", headers)) if value}
    _refuse_secrets(entry)
    entry |= {"exposure": exposure, "timeout": timeout}
    path = _own_file(scope)
    _update(path, scope, name, entry)
    spec = _spec(name, entry, _Source("pyptr", scope, path))
    return replace(spec, startable=scope == "user" or _config.trusted())


def mcp_remove(name: str, *, scope: str = "user") -> bool:
    """Remove an MCP server from pyptr's configuration and close its connection.

    Args:
        name: The server.
        scope: The file it is in: "user" or "project".

    Returns:
        Whether it was there. Servers of other agents are removed in those agents.

    Raises:
        PermissionDenied: Code that the model wrote called it.

    Examples:
        >>> pyptr.mcp_remove("files")
        True
    """
    _config.refuse_agent("pyptr.mcp_remove()")
    path = _own_file(scope)
    servers = _config.read_object(path).get("mcpServers")
    if not isinstance(servers, dict) or name not in servers:
        return False
    _update(path, scope, name, None)
    return True


def _refuse_secrets(entry: Mapping[str, Any]) -> None:
    """The files hold no secret, only the name of the variable that has it."""
    values = [(kind, "", entry[kind]) for kind in ("command", "url") if kind in entry]
    args = entry.get("args", [])
    for i, (flag, value) in enumerate(zip(["", *args], args, strict=False)):  # "--token", "value"
        follows = re.fullmatch(r"-[\w-]+", str(flag)) and not str(value).startswith("-")
        values.append((f"args[{i}]", flag if follows else "", value))
    values += [(f'{kind}["{key}"]', key, v) for kind in ("env", "headers") for key, v in entry.get(kind, {}).items()]
    for label, key, value in values:
        if not isinstance(value, str):
            raise ConfigError(f"{label} is a text.")
        literal = re.sub(r"\$\{(?:env:)?[A-Za-z_]\w*(?::-)?|\}", "", value)  # a default is literal too
        named = [(key, literal.strip()), *re.findall(r"([\w-]+)=([^\s&;]+)", literal)]
        if redact(literal) != literal or any(is_secret_name(name) and len(text) >= 8 for name, text in named):
            raise ConfigError(
                f"The value of {label} looks like a secret; write it as a ${{VAR}} placeholder and set VAR in the "
                "environment."
            )


def _own_file(scope: str) -> Path:
    if scope == "user":
        return _config.home() / "mcp.json"
    if scope != "project":
        raise ConfigError(f'The scope is "user" or "project", not "{scope}".')
    root = _config.project_root()
    if root is None:
        raise ConfigError("The home directory is not a project.", hint='Use scope="user".')
    if (folder := _config.project_dir()) is None:
        raise ConfigError(
            f"{root} has a .pyptr folder that another user made.", hint="Start Python in a folder of your own."
        )
    return folder / "mcp.json"


def _update(path: Path, scope: str, name: str, entry: dict[str, Any] | None) -> None:
    """Set a server in one of pyptr's files, or take it out, and close its connection. `entry` gets what is kept of the
    one before."""
    from .client import forget

    def edit(value: dict[str, Any]) -> None:
        servers = value.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise ConfigError(f'"mcpServers" in {path} is not an object.')
        if entry is None:
            servers.pop(name, None)
            return
        if isinstance(old := servers.get(name), dict):  # what mcp_add() has no argument for
            same = all((old.get(key) or None) == (entry.get(key) or None) for key in ("command", "args", "url"))
            kept = ("toolExposure", "cwd", "protocol", "oauth", *(["trusted"] if same else []))
            entry.update({key: old[key] for key in kept if key in old})
        servers[name] = entry

    private = scope == "user"
    trusted = private or _config.trusted()
    if not private:
        with _config.writing(path):
            _config.project_dir(create=True)
    _config.update_object(path, edit, private=private)
    forget(name)
    if not trusted:
        warn("Saved in .pyptr/mcp.json. It is used once you trust this project: pyptr.trust()")
    elif not private and _config.trust_state()[1] == [".pyptr/mcp.json"]:  # nothing but this change ended the trust
        _config.trust()


def current(name: str) -> ServerSpec:
    """A usable server by name. McpError when there is none or it cannot be used: the message says what to do."""
    spec = load().get(name)
    if spec is None:
        raise McpError(f"No MCP server named {name} is configured.")
    if spec.problem:
        raise McpError(spec.problem[1])
    return spec
