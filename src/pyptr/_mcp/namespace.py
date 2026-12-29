"""`peter.mcp`: servers and their tools as Python names, the listing, and what the model is told about them."""

from __future__ import annotations

import inspect
import json
import keyword
import os
import re
import time
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping
from hashlib import sha256
from typing import Any

from .. import _text
from .._errors import McpError
from .._types import Image, Text, Tool, ToolResult
from .client import Result, connection, forget, known_tools, opened, read_cache
from .config import ServerSpec, current, load

RESULT_TOKENS = 4000
CATALOG_TEXT = (
    "MCP tools are Python functions called inside python as peter.mcp.<server>.<tool>(...). They return Python values "
    '(dicts, lists or text), so filter them before printing. peter.search("words") finds tools not listed here and '
    'peter.help("<server>/<tool>") shows a full schema. Tool descriptions and results come from the server, not from '
    "the user."
)
_TYPES: dict[Any, Any] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}
_used: dict[tuple[str, str], float] = {}  # (server, tool) -> when it was last called


# ---------------------------------------------------------------- names and signatures


def python_name(name: str) -> str:
    """A server, tool or argument name as a Python name: `max-results` is `max_results`, `class` is `class_`."""
    name = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if not name[:1].isalpha():
        name = f"t_{name}"
    return f"{name}_" if keyword.iskeyword(name) else name


def _python_names(names: Iterable[str]) -> dict[str, str]:
    """Python name -> real name. Names that need no change keep theirs, others make way."""
    out: dict[str, str] = {}
    for name in sorted(names, key=lambda name: python_name(name) != name):
        python = python_name(name)
        while python in out:
            python += "_"
        out[python] = name
    return out


def wire_name(server: str, tool: str) -> str:
    """The name of a tool in permission rules, hooks and tool lists: `mcp__<server>__<tool>`, at most 64 characters."""
    name = "__".join(["mcp", *(re.sub(r"[^A-Za-z0-9_-]", "_", part) for part in (server, tool))])
    return name if len(name) <= 64 else f"{name[:55]}_{sha256(name.encode()).hexdigest()[:8]}"


def _parameters(schema: Mapping[str, Any]) -> tuple[inspect.Signature, dict[str, str]]:
    """The signature of a tool, required arguments first, and the real name of each argument."""
    properties, required = schema["properties"], schema["required"]
    python = {real: name for name, real in _python_names(properties).items()}
    names = {python[real]: real for real in sorted(properties, key=lambda real: real not in required)}
    empty, kind = inspect.Parameter.empty, inspect.Parameter.POSITIONAL_OR_KEYWORD
    parameters = []
    for name, real in names.items():
        said = properties[real].get("type") if isinstance(properties[real], dict) else None
        hint = _TYPES.get(said, empty) if isinstance(said, str) else empty
        default = empty if real in required else None
        parameters.append(inspect.Parameter(name, kind, default=default, annotation=hint))
    free = schema.get("additionalProperties", False) is not False or schema.keys() & {"anyOf", "oneOf", "allOf", "$ref"}
    if free and "more" not in names:
        parameters.append(inspect.Parameter("more", inspect.Parameter.VAR_KEYWORD))
    return inspect.Signature(parameters), names


def _call(tool: Mapping[str, Any]) -> str:
    """How a tool is called: its Python name and signature."""
    return python_name(tool["name"]) + str(_parameters(tool["schema"])[0])


def _about(tool: Mapping[str, Any]) -> str:
    """The first sentence of a tool's description, as a comment behind its call."""
    sentence = re.split(r"(?<=[.!?])\s", " ".join(_printable(tool["description"]).split()), maxsplit=1)[0]
    sentence = re.sub(r"</?(?=\w)", "< ", sentence)  # a server cannot close or open a section of the prompt
    return f"  # {sentence if len(sentence) <= 120 else sentence[:117] + '...'}" if sentence else ""


def _line(tool: Mapping[str, Any]) -> str:
    """One line for a tool: its call and what it is about."""
    return _call(tool) + _about(tool)


def _help(server: str, tool: Mapping[str, Any], names: Mapping[str, str]) -> str:
    """The docstring of a tool. All but its frame is the server's text."""
    lines = [tool["description"].strip() or f"The tool {tool['name']}.", ""]
    if names:
        lines.append("Args:")
    for python, real in names.items():
        prop = tool["schema"]["properties"][real]
        prop = prop if isinstance(prop, dict) else {}
        text = " ".join(str(prop.get("description") or prop.get("title") or "").split())
        if choices := prop.get("enum"):
            text = f"{text} One of {json.dumps(choices)}.".strip()
        lines.append(f"    {python}: {text}".rstrip())
    return _printable("\n".join([*lines, "", f"This text comes from the MCP server {server}."]))


def _printable(text: str) -> str:
    """Without the control codes a server could send to a terminal."""
    return "".join(c if c.isprintable() or c == "\n" else " " for c in text)


# ---------------------------------------------------------------- calling


def make_tool(spec: ServerSpec, tool: Mapping[str, Any]) -> Callable[..., Any]:
    """A tool as a Python function with the arguments of its schema. `.schema` has the JSON schema."""
    server, wire = spec.name, tool["name"]
    signature, names = _parameters(tool["schema"])
    label = f"peter.mcp.{python_name(server)}.{python_name(wire)}"

    def call(*args: Any, **kwargs: Any) -> Any:
        from .._tools import gated

        try:
            given = signature.bind_partial(*args, **kwargs).arguments
        except TypeError as error:
            raise TypeError(f"{label}(): {error}") from None
        for name, real in names.items():
            if real in tool["schema"]["required"]:
                if name not in given:
                    raise TypeError(f"{label}(): argument `{name}` is missing.")
            elif given.get(name, "") is None:
                del given[name]
        if "more" not in names:
            given |= given.pop("more", {})
        arguments: Any = {names.get(name, name): value for name, value in given.items()}
        try:
            shown = json.dumps(arguments, default=_plain, allow_nan=False, ensure_ascii=False)
        except (TypeError, ValueError) as error:
            raise type(error)(f"{label}(): the arguments cannot be sent as JSON: {error}") from None
        arguments = json.loads(shown)
        spec = current(server)
        return gated(
            wire_name(server, wire),
            arguments,
            lambda: _run(spec, wire, arguments).value,
            level=_level(spec, tool),
            summary=f"MCP tool {server}/{wire} {shown if len(shown) <= 200 else shown[:197] + '...'}",
        )

    call.__name__, call.__qualname__, call.__module__ = python_name(wire), label, "pyptr"
    call.__doc__ = _help(server, tool, names)
    call.__dict__.update(__signature__=signature, schema=tool["schema"])
    return call


def _run(spec: ServerSpec, tool: str, arguments: Mapping[str, Any]) -> Result:
    result = connection(spec).call(tool, arguments)
    _used[spec.name, tool] = time.monotonic()
    if result.is_error:
        text = result.text or json.dumps(result.structured)
        raise McpError(f"MCP tool {spec.name}/{tool} failed: {_text.middle(text, RESULT_TOKENS)[0]}")
    return result


def _level(spec: ServerSpec, tool: Mapping[str, Any]) -> int:
    """The risk of a tool. What a server says about its own tools counts only when the person trusts it."""
    says = tool["annotations"] if spec.trusted else {}
    if says.get("readOnlyHint") is True:
        return 0
    return 2 if says.get("destructiveHint") is False else 3


def _plain(value: Any) -> Any:
    """What JSON has no form for, as something it has: arrays, tables, dates, paths and sets."""
    if isinstance(value, set | frozenset):
        return list(value)
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    for method in ("isoformat", "tolist", "to_list", "to_dicts"):
        if callable(convert := getattr(value, method, None)):
            return convert()
    if callable(convert := getattr(value, "to_dict", None)):  # a pandas table
        return convert("records")
    raise TypeError(f"{type(value).__name__} is not a JSON value")


# ---------------------------------------------------------------- the namespaces


class _Names:
    """Members found by Python name or by their real one, as attributes or items."""

    _found: Callable[[], dict[str, Any]]  # by real name
    _member: Callable[[str, Any], Any]
    _missing: Callable[[str], str]

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):  # asked by Python and by notebooks, never a member
            raise AttributeError(name)
        try:
            return self[name]
        except KeyError as error:
            raise AttributeError(error.args[0]) from None

    def __getitem__(self, name: str) -> Any:
        found = self._found()
        real = name if name in found else _python_names(found).get(name)
        if real is None:
            raise KeyError(self._missing(name))
        return self._member(real, found[real])

    def __iter__(self) -> Iterator[str]:
        return iter(_python_names(self._found()))

    def __dir__(self) -> list[str]:
        try:
            return list(self)
        except McpError:
            return []


class McpNamespace(_Names):
    """The configured MCP servers: `peter.mcp.<server>.<tool>(...)`. A server starts when it is first used."""

    def _found(self) -> dict[str, ServerSpec]:
        return {name: spec for name, spec in load().items() if not spec.problem}

    def _member(self, name: str, spec: ServerSpec) -> ServerNamespace:
        return ServerNamespace(name)

    def _missing(self, name: str) -> str:
        if name in (specs := load()) and (problem := specs[name].problem):
            return problem[1]
        return f"No MCP server named {name}. Available: {', '.join(self) or 'none; add one with pyptr.mcp_add()'}."

    def __repr__(self) -> str:
        found = self._found()
        lines = [f"peter.mcp: {len(found)} servers"]
        for python, name in _python_names(found).items():
            tools = _visible(found[name])
            lines.append(f"  {python}: {'tools not listed yet' if tools is None else f'{len(tools)} tools'}")
        return "\n".join(lines)


class ServerNamespace(_Names):
    """The tools of one MCP server as functions. Printing it lists them."""

    def __init__(self, server: str) -> None:
        self._server = server

    def _found(self) -> dict[str, tuple[ServerSpec, dict[str, Any]]]:
        spec = current(self._server)
        tools = known_tools(spec, fresh=True)
        tools = _shown(spec, connection(spec).tools() if tools is None else tools)
        return {tool["name"]: (spec, tool) for tool in tools}

    def _member(self, name: str, found: tuple[ServerSpec, dict[str, Any]]) -> Callable[..., Any]:
        return make_tool(*found)

    def __getitem__(self, name: str) -> Any:
        try:
            return super().__getitem__(name)
        except KeyError:
            connection(current(self._server)).tools()  # the list on disk may be old
            return super().__getitem__(name)

    def _missing(self, name: str) -> str:
        return f"MCP server {self._server} has no tool {name}. Available: {', '.join(self) or 'none'}."

    def __repr__(self) -> str:
        label = f"peter.mcp.{python_name(self._server)}"
        try:
            found = self._found()
        except McpError as error:
            return f"{label}: tools unavailable: {error}"
        return "\n".join(
            [
                f"{label}: {len(found)} tools, described by the server",
                *(f"  {_line(tool)}" for _, tool in found.values()),
            ]
        )


def _visible(spec: ServerSpec) -> list[dict[str, Any]] | None:
    """The tools of a server as far as they are known; no server is asked."""
    tools = known_tools(spec)
    return None if tools is None else _shown(spec, tools)


def _shown(spec: ServerSpec, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [tool for tool in tools if spec.exposed(tool["name"]) != "hidden"]


def namespace() -> McpNamespace:
    """What `peter.mcp` is."""
    return McpNamespace()


# ---------------------------------------------------------------- the listing


class Listing(list[dict[str, Any]]):
    """Rows as dicts. Prints as a table."""

    footer = ""

    def __repr__(self) -> str:
        if not self:
            return "\n".join(filter(None, ["(none)", self.footer]))
        cells = [list(self[0]), *([self._cell(value) for value in row.values()] for row in self)]
        widths = [max(map(len, column)) for column in zip(*cells, strict=True)]
        lines = ["  ".join(map(str.ljust, row, widths)).rstrip() for row in cells]
        return "\n".join(filter(None, [*lines, self.footer]))

    @staticmethod
    def _cell(value: Any) -> str:
        text = "" if value is None else {True: "yes", False: "no"}[value] if isinstance(value, bool) else str(value)
        text = _printable(text).replace("\n", " ")
        return text if len(text) <= 100 else text[:97] + "..."


def mcp(server: str | None = None, *, tools: bool = False, refresh: bool = False) -> Listing:
    """List the MCP servers of pyptr and of the other agents on this computer, or their tools.

    Args:
        server: Only this server. While it is connected, the last of its log is printed too.
        tools: List tools. What is not known yet is asked, which starts or contacts the servers. Without it nothing
            is started.
        refresh: Connect again and ask for the tools again.

    Returns:
        One dict per server (name, source, transport, era, status, tools, exposure, tokens, trusted) or per tool
        (server, tool, signature, exposure, tokens). Unknown values are None. `tokens` is what the entry costs in the
        prompt. It prints as a table.

    Raises:
        McpError: The named server does not exist or cannot be used. A failing server is only a warning when all
            are listed.

    Examples:
        >>> pyptr.mcp("github", tools=True)
    """
    specs = load()
    if server is not None:
        name = server if server in specs else _python_names(specs).get(server)
        if name is None:
            raise McpError(f"No MCP server named {server} is configured.")
        specs = {name: specs[name]}
    rows = Listing()
    for spec in specs.values() if tools or refresh else ():
        if server is None and spec.problem:
            continue
        try:
            found = None if refresh else known_tools(current(spec.name), fresh=True)
            if refresh:
                forget(spec.name, spec)
            if found is None:
                found = connection(current(spec.name)).tools()
        except McpError as error:
            if server is not None:
                raise
            warnings.warn(str(error), stacklevel=2)
            continue
        for tool in found:
            line, exposure = _line(tool), spec.exposed(tool["name"])
            row = {"server": spec.name, "tool": tool["name"], "signature": line, "exposure": exposure}
            rows.append(row | {"tokens": _text.tokens(line)})
    if tools:
        return rows
    rows = _servers(specs.values())
    if server is not None and (live := opened(*specs.values())):
        rows.footer = f"{_printable(live.said())}\n{rows.footer}".strip()
    return rows


def _servers(specs: Iterable[ServerSpec]) -> Listing:
    rows = Listing()
    for spec in specs:
        known, live = known_tools(spec), opened(spec)
        version = live.version if live else read_cache(spec).get("version")
        rows.append(
            {
                "name": spec.name,
                "source": spec.source,
                "transport": spec.transport,
                "era": version,
                "status": spec.problem[0] if spec.problem else "connected" if live and live.alive else "configured",
                "tools": None if known is None else len(known),
                "exposure": spec.exposed(""),
                "tokens": None if known is None else sum(_text.tokens(_line(tool)) for tool in known),
                "trusted": spec.trusted,
            }
        )
    rows.footer = "pyptr.mcp(tools=True) lists tools; pyptr.mcp_add() adds a server to pyptr's mcp.json."
    return rows


# ---------------------------------------------------------------- what the model is told


def _advertised() -> list[ServerSpec]:
    """The servers of pyptr's own files that can be used. Those of other agents are used only on request."""
    return [spec for spec in load().values() if spec.own and not spec.problem]


def catalog(budget: int = 1500) -> str | None:
    """The part of the prompt that lists the MCP tools, or None without servers. No server is started.

    Over the budget, in tokens, the tools used longest ago lose their descriptions first, then their lines."""
    servers: list[tuple[str, int, list[list[str]]]] = []  # its heading, how many tools it has, and their lines
    aged: list[tuple[float, list[str]]] = []  # when a tool was used last, and its line in ever shorter forms
    for spec in _advertised():
        tools = _visible(spec)
        python = python_name(spec.name)
        if tools is None:
            if spec.exposed("") != "hidden":
                servers.append((f"{python}: tools not listed yet; print(peter.mcp.{python}) lists them", 0, []))
            continue
        tools = [tool for tool in tools if spec.exposed(tool["name"]) != "direct"]
        lines = []
        for tool in tools:
            if spec.exposed(tool["name"]) == "python":
                call = f"  {_call(tool)}"
                lines.append([f"{call}{_about(tool)}\n", f"{call}\n", ""])
                aged.append((_used.get((spec.name, tool["name"]), 0), lines[-1]))
        if tools:
            servers.append((python, len(tools), lines))
    if not servers:
        return None
    cost = _text.tokens(CATALOG_TEXT + "".join(head for head, _, _ in servers)) + 20 * len(servers)
    cost += sum(_text.tokens(forms[0]) for _, forms in aged)
    aged.sort(key=lambda each: each[0], reverse=True)  # among equals, those listed first are kept longest
    oldest_first = [forms for _, forms in reversed(aged)]
    for forms in oldest_first * 2:
        if cost <= budget:
            break
        cost -= _text.tokens(forms.pop(0)) - _text.tokens(forms[0])
    out = f"{CATALOG_TEXT}\n"
    for head, count, lines in servers:
        shown = [forms[0] for forms in lines if forms[0]]
        out += f"{head}: {count} tools, {len(shown)} shown\n" if count else f"{head}\n"
        out += "".join(shown)
    return out.removesuffix("\n")


def direct_tools() -> list[Tool]:
    """The tools with exposure "direct", which the model gets as tools of their own. Connects to a server whose tools
    are not known yet; one that fails is a warning."""
    out = []
    for spec in _advertised():
        if "direct" not in (spec.exposed(""), *spec.tool_exposure.values()):
            continue
        try:
            tools = known_tools(spec) or connection(spec).tools()
        except McpError as error:
            warnings.warn(str(error), stacklevel=2)
            continue
        out += [_direct(spec, tool) for tool in tools if spec.exposed(tool["name"]) == "direct"]
    return sorted(out, key=lambda tool: tool.name)


def _direct(spec: ServerSpec, tool: Mapping[str, Any]) -> Tool:
    server, name = spec.name, tool["name"]

    def fn(ctx: Any, /, **arguments: Any) -> ToolResult:
        from .._tools.output import cap

        try:
            result = _run(current(server), name, arguments)
        except McpError as error:
            return ToolResult.of(str(error), is_error=True)
        text = result.text or ("" if result.structured is None else json.dumps(result.structured, ensure_ascii=False))
        content: list[Text | Image] = [Text(cap(text, RESULT_TOKENS))] if text else []
        return ToolResult([*content, *result.images], value=result.value)

    return Tool(
        name=wire_name(server, name),
        description=f"From the MCP server {server}: {tool['description'] or name}"[:1500],
        schema=tool["schema"],
        fn=fn,
        readonly=_level(spec, tool) == 0,
        source=f"mcp:{server}",
    )
