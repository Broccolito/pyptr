"""One registry for everything that can be added: tools, hooks, commands, providers, prompt blocks, agents and others."""

from __future__ import annotations

import collections.abc
import contextlib
import contextvars
import enum
import fnmatch
import inspect
import json
import re
import sys
import threading
import types
import typing
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

from ._errors import ConfigError, PermissionDenied
from ._lane import by_agent, fork_safe
from ._redact import redact
from ._text import Listing, closest
from ._types import EVENTS, Event, Image, Message, ModelInfo, Request, Text, Tool, ToolResult

Matcher = str | Callable[[Event], Any] | None


@dataclass(frozen=True, slots=True)
class Command:
    """A `/name` of the console. `fn(console, args)` runs it."""

    name: str
    fn: Callable[[Any, str], Any]
    help: str = ""


@dataclass(frozen=True, slots=True)
class _Hook:
    event: str
    fn: Callable[[Event], Any]
    matcher: Matcher


@dataclass(frozen=True, slots=True)
class _Entry:
    value: Any
    source: str
    fn: Any = None  # what the person gave


_KINDS = ("tool", "member", "hook", "command", "provider", "prompt", "policy", "agent")
tables: dict[str, dict[str, _Entry]] = {kind: {} for kind in _KINDS}  # inner dicts are replaced, never changed
_lock = fork_safe(threading.Lock())
_loading: contextvars.ContextVar[tuple[str, list[str]] | None] = contextvars.ContextVar("pyptr_loading", default=None)


def add(kind: str, name: str, value: Any, source: str, fn: Any = None) -> bool:
    """Add or replace. False when somebody else's entry of that name stays.

    What pyptr brings replaces nothing of others, and what a plugin brings only what pyptr brought.
    """
    with _lock:
        table = tables[kind]
        held = table[name].source if name in table else source
        if held != source and (source == "builtin" or (source.startswith("plugin:") and held != "builtin")):
            if (plugin := _loading.get()) and source != "builtin":
                plugin[1].append(f"{kind} {name}")
            return False
        tables[kind] = {**table, name: _Entry(value, source, fn)}
        return True


def drop(chosen: Callable[[str, _Entry], bool]) -> bool:
    """Take the chosen entries away. Returns whether there were any."""
    gone = []
    with _lock:
        for kind, table in tables.items():
            tables[kind] = {name: entry for name, entry in table.items() if not chosen(name, entry)}
            gone += [(kind, name) for name in table.keys() - tables[kind].keys()]
    for kind, name in gone:
        if kind == "provider":
            from . import _providers

            _providers.registered.pop(name, None)
    return bool(gone)


def _add_public(kind: str, name: str, value: Any, fn: Any) -> bool:
    """Add for the person or a plugin. PermissionDenied when the model's own code does it."""
    if by_agent():
        raise PermissionDenied(
            f"Code that the model wrote cannot add a {kind} to pyptr.", hint="Ask the user to run it."
        )
    if inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn):
        raise ConfigError(
            f"{_label(fn)} is an async function, and pyptr calls a {kind} without await.",
            hint="Make it a plain function, which may run async code itself, as with asyncio.run().",
        )
    if _built_in(kind, name, value):
        if plugin := _loading.get():  # the rest of the plugin stays useful
            plugin[1].append(f"{kind} {name}")
            return False
        raise ConfigError(f'pyptr has its own {kind} "{name}", which would hide this one.', hint="Choose another name.")
    return add(kind, name, value, _source(fn), fn)


def _built_in(kind: str, name: str, value: Any) -> bool:
    """Whether pyptr's own command or `peter.<name>` answers to the name, so that an added one would never run."""
    if kind == "command":
        from ._console import commands

        return name in commands._COMMANDS or name in commands._ALIASES
    if kind == "tool" and not value.model_facing:
        from ._gateway import Peter
        from ._tools.members import Members

        return name in vars(Members) or name in vars(Peter)
    return False


def _source(fn: Any) -> str:
    """Who adds it: the plugin being loaded, "builtin", "user" for a script or notebook, else the package."""
    package = (getattr(fn, "__module__", None) or "__main__").partition(".")[0]
    plugin = _loading.get()
    return plugin[0] if plugin else {"pyptr": "builtin", "__main__": "user"}.get(package, package)


@contextmanager
def loading(source: str) -> Iterator[list[str]]:
    """Everything added inside belongs to `source`. When the block raises, nothing of it stays.

    Gives a list of what was not added because the person has something of that name.
    """
    from . import _providers

    before, providers, taken = dict(tables), dict(_providers.registered), list[str]()
    token = _loading.set((source, taken))
    try:
        yield taken
    except BaseException:
        with _lock:
            for name, entry in tables["provider"].items():
                if entry.source == source and name in providers:
                    _providers.registered[name] = providers[name]
                elif entry.source == source:
                    _providers.registered.pop(name, None)
            for kind, table in tables.items():  # what others added meanwhile stays
                old = {name: before[kind].get(name) if x.source == source else x for name, x in table.items()}
                tables[kind] = {name: x for name, x in old.items() if x}
        raise
    finally:
        _loading.reset(token)


def _values(kind: str) -> dict[str, Any]:
    return {name: entry.value for name, entry in tables[kind].items()}


def agents() -> dict[str, tuple[Any, str]]:
    """The agents that code defined, with their sources, by name."""
    return {name: (entry.value, entry.source) for name, entry in tables["agent"].items()}


def add_agent(name: str, agent: Any) -> None:
    plugin = _loading.get()
    add("agent", name, agent, plugin[0] if plugin else "user", agent)


def _key(fn: Any) -> str:
    """The same for a function defined again, as when a notebook cell is run twice, so that it replaces the old one."""
    name, owner = getattr(fn, "__qualname__", None), getattr(fn, "__self__", None)
    if owner is None and (name is None or "<" in name):  # lambdas and inner functions share their names
        owner = fn
    return f"{getattr(fn, '__module__', None)}.{_label(fn)}" + ("" if owner is None else f" {id(owner):#x}")


def _label(fn: Any) -> str:
    return getattr(fn, "__qualname__", None) or type(fn).__name__


def signature(fn: Any) -> inspect.Signature:
    """The signature. From Python 3.14 on, an annotation that has no value stays a reference and raises nothing."""
    if sys.version_info >= (3, 14):
        import annotationlib

        return inspect.signature(fn, annotation_format=annotationlib.Format.FORWARDREF)
    return inspect.signature(fn)


# ---------------------------------------------------------------- tools


@typing.overload
def tool[F: Callable[..., Any]](fn: F, /) -> F: ...
@typing.overload
def tool[F: Callable[..., Any]](
    fn: None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    schema: dict[str, Any] | None = None,
    model_facing: bool = True,
    readonly: bool = False,
) -> Callable[[F], F]: ...
def tool(
    fn: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    schema: dict[str, Any] | None = None,
    model_facing: bool = True,
    readonly: bool = False,
) -> Any:
    """Give the model a function as a tool.

    The arguments come from the signature and the text from the Google-style docstring. A first parameter named
    `ctx` receives the running session's context and is not shown to the model.

    Args:
        fn: The function. It is returned unchanged.
        name: Tool name; the default is the function's.
        description: What the model reads; the default is the docstring.
        schema: JSON Schema of the arguments, in place of the one from the signature.
        model_facing: False adds it only as `peter.<name>()`, for code the model writes. Then any Python object
            can be an argument.
        readonly: The tool changes nothing, so it also runs in plan and manual mode.

    Returns:
        The function, or a decorator when called without one.

    Raises:
        ConfigError: The name, a parameter type or a missing docstring makes it unusable, or it is an async function.

    Examples:
        >>> @pyptr.tool(readonly=True)
        ... def count_rows(table: str) -> int:
        ...     '''Count the rows of a table in the lab database.'''
        ...     return db.execute(f"select count(*) from {table}").fetchone()[0]
    """
    if fn is None:
        return lambda f: tool(
            f, name=name, description=description, schema=schema, model_facing=model_facing, readonly=readonly
        )
    label = name or getattr(fn, "__name__", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", label):
        raise ConfigError(f'"{label}" cannot be a tool name: use letters, digits, _ and -.', hint="Pass name=.")
    text, arguments = _docstring(fn)
    text = description or text
    if model_facing and not text:
        raise ConfigError(f'The tool "{label}" needs a docstring or description=: the model reads it.')
    parameters = list(signature(fn).parameters.values())
    takes_ctx = bool(parameters) and parameters[0].name == "ctx"
    try:
        hints = typing.get_type_hints(fn, include_extras=True)
    except Exception as exc:
        if model_facing and schema is None:
            raise ConfigError(f'The type hints of the tool "{label}" cannot be read: {exc}.') from exc
        hints = {}
    if schema is None:
        schema = _signature_schema(label, parameters[takes_ctx:], hints, arguments, strict=model_facing)

    def run(ctx: Any, **args: Any) -> Any:
        args = {key: _to_python(hints.get(key), value) for key, value in args.items()}
        return fn(ctx, **args) if takes_ctx else fn(**args)

    _add_public("tool", label, Tool(label, text, schema, run, model_facing, readonly, _source(fn)), fn)
    return fn


def add_tool(tool: Tool) -> None:
    """Add a tool record. A later tool of the same name replaces it, but a built-in one never replaces another's."""
    add("tool", tool.name, tool, tool.source)


def tools() -> dict[str, Tool]:
    """All registered tools by name."""
    return _values("tool")


def helpers() -> list[str]:
    """A line for each tool that only code can call: `peter.count_rows(table, limit=10)  Count the rows of a table.`"""
    lines = []
    for name, tool in tools().items():
        if not tool.model_facing:
            given, needed = tool.schema.get("properties", {}), tool.schema.get("required", ())
            defaults = {arg: about.get("default") if isinstance(about, dict) else None for arg, about in given.items()}
            args = [arg if arg in needed else f"{arg}={default!r}" for arg, default in defaults.items()]
            text = " ".join(tool.description.split("\n\n")[0].split())
            lines.append(f"peter.{name}({', '.join(args)})  {text}".rstrip())
    return lines


_SECTION = re.compile(r"(Args|Arguments|Parameters|Returns|Yields|Raises|Examples?|Notes?|See Also|Attributes):\s*$")


def _docstring(fn: Any) -> tuple[str, dict[str, str]]:
    """The text before the first section of a Google-style docstring, and the argument descriptions."""
    lines = (inspect.getdoc(fn) or "").splitlines()
    first = next((i for i, line in enumerate(lines) if _SECTION.match(line)), len(lines))
    arguments: dict[str, str] = {}
    section, indent, last = "", 0, ""
    for line in lines[first:]:
        if match := _SECTION.match(line):
            section, indent, last = match[1], 0, ""
        elif section in ("Args", "Arguments", "Parameters") and line.strip():
            depth = len(line) - len(line.lstrip())
            indent = indent or depth
            entry = re.match(r"\s*\*{0,2}(\w+)\s*(?:\([^)]*\))?:\s*(.*)", line) if depth <= indent else None
            if entry:
                last = entry[1]
                arguments[last] = entry[2]
            elif last:
                arguments[last] = f"{arguments[last]} {line.strip()}".strip()
    return "\n".join(lines[:first]).strip(), arguments


def _signature_schema(
    label: str, parameters: list[inspect.Parameter], hints: dict[str, Any], texts: dict[str, str], *, strict: bool
) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required = []
    extra = False
    for p in parameters:
        if p.kind is p.VAR_KEYWORD:
            extra = True
            continue
        if p.kind in (p.VAR_POSITIONAL, p.POSITIONAL_ONLY):
            raise ConfigError(f'The tool "{label}" cannot have the parameter "{p.name}": arguments come by name.')
        hint = hints.get(p.name, Any)
        text = texts.get(p.name, "")
        if typing.get_origin(hint) is typing.Annotated:
            text = next((note for note in hint.__metadata__ if isinstance(note, str)), text)
        entry = _type_schema(hint, nullable=p.default is not None)
        if entry is None:
            if strict:
                raise ConfigError(
                    f'The tool "{label}" cannot take "{p.name}" from a model: its type is {hint}.',
                    hint="Use str, int, float, bool, list, dict, Literal or an Enum, or pass schema=.",
                )
            entry = {}
        if text:
            entry["description"] = text
        if p.default is p.empty:
            required.append(p.name)
        else:
            default = _to_json(p.default)
            with contextlib.suppress(TypeError, ValueError):  # JSON has no such value
                if default is not None:
                    entry["default"] = json.loads(json.dumps(default, allow_nan=False))
        properties[p.name] = entry
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": extra}
    if required:
        schema["required"] = required
    return schema


_SIMPLE = {str: "string", int: "integer", float: "number", bool: "boolean", type(None): "null"}


def _type_schema(hint: Any, *, nullable: bool = True) -> dict[str, Any] | None:
    """JSON Schema of a type, or None when a model cannot send it. `nullable` False leaves out `| None`."""
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if origin is typing.Annotated:
        return _type_schema(args[0], nullable=nullable)
    if hint is Any:
        return {}
    if hint in _SIMPLE:
        return {"type": _SIMPLE[hint]}
    if origin is typing.Literal:
        return _choices(list(args)) if all(type(arg) in _SIMPLE for arg in args) else None
    if isinstance(hint, type) and issubclass(hint, enum.Enum):
        return _choices(list(_members(hint)))
    if origin in (typing.Union, types.UnionType):
        parts = [_type_schema(arg) for arg in args if nullable or arg is not type(None)]
        if any(part is None for part in parts):
            return None
        return parts[0] if len(parts) == 1 else {"anyOf": parts}
    if (origin or hint) in (list, collections.abc.Sequence, collections.abc.Iterable):
        items = _type_schema(args[0]) if args else {}
        return None if items is None else {"type": "array", "items": items}
    if (origin or hint) in (dict, collections.abc.Mapping):
        values = _type_schema(args[1]) if args else {}
        if values is None:
            return None
        return {"type": "object", "additionalProperties": values} if values else {"type": "object"}
    return None


def _choices(values: list[Any]) -> dict[str, Any]:
    kinds = {_SIMPLE.get(type(value)) for value in values}
    kind = kinds.pop() if len(kinds) == 1 else None
    return {"type": kind, "enum": values} if kind else {"enum": values}


def _members(cls: type[enum.Enum]) -> dict[Any, enum.Enum]:
    """Enum members by what the model sends: the value when JSON has it, else the name."""
    return {_to_json(member): member for member in cls}


def _to_json(value: Any) -> Any:
    if isinstance(value, enum.Enum):
        return value.value if type(value.value) in (str, int, float, bool) else value.name
    return value


def _to_python(hint: Any, value: Any) -> Any:
    """Turn what the model sent into the annotated type, where JSON has no such value: Enum members."""
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if isinstance(hint, type) and issubclass(hint, enum.Enum):
        return _members(hint).get(value, value) if isinstance(value, str | int | float) else value
    if origin is typing.Annotated:
        return _to_python(args[0], value)
    if origin in (typing.Union, types.UnionType):
        return next((new for arg in args if (new := _to_python(arg, value)) is not value), value)
    if origin in (list, collections.abc.Sequence, collections.abc.Iterable) and isinstance(value, list) and args:
        new = [_to_python(args[0], item) for item in value]
        return value if all(a is b for a, b in zip(new, value, strict=True)) else new
    if origin in (dict, collections.abc.Mapping) and isinstance(value, dict) and args:
        changed = {key: _to_python(args[1], item) for key, item in value.items()}
        return value if all(changed[key] is value[key] for key in value) else changed
    return value


# ---------------------------------------------------------------- hooks


@typing.overload
def hook[F: Callable[..., Any]](event: str, fn: F, *, matcher: Matcher = None) -> F: ...
@typing.overload
def hook[F: Callable[..., Any]](event: str, fn: None = None, *, matcher: Matcher = None) -> Callable[[F], F]: ...
def hook(event: str, fn: Callable[[Event], Any] | None = None, *, matcher: Matcher = None) -> Any:
    """Run a function when something happens in any session.

    The function gets the event. What it returns, a dict or None, goes back to the session: on "tool_start",
    `{"decision": "block", "reason": "..."}` stops the call and `{"args": {...}}` changes it; on "input", the same
    stops a prompt and `{"text": "..."}` changes it; on "tool_end", `{"result": ...}` replaces what the model gets; on
    "permission_request", `{"decision": "allow"}` answers for the person. A hook on "tool_start" or "input" that fails
    also stops what it was asked about; any other failure is only reported.

    Args:
        event: Event name, such as "tool_start", "tool_end" or "run_end".
        fn: The function. It is returned unchanged. The same one can be added with several matchers.
        matcher: For tool events, a glob on the tool name, or a function of the event that says whether to run.

    Returns:
        The function, or a decorator when called without one.

    Raises:
        ConfigError: There is no such event.

    Examples:
        >>> @pyptr.hook("tool_start", matcher="write")
        ... def only_results(event):
        ...     if not event.args["path"].startswith("results/"):
        ...         return {"decision": "block", "reason": "Write only below results/."}
    """
    if event not in EVENTS:
        near = closest(event, EVENTS)
        raise ConfigError(
            f'There is no event "{event}".',
            hint=f'Did you mean "{near}"?' if near else f"Events: {', '.join(EVENTS)}.",
        )
    if fn is None:
        return lambda f: hook(event, f, matcher=matcher)
    key = _key(fn)
    label = "" if matcher is None else f" {matcher if isinstance(matcher, str) else _key(matcher)}"
    if _add_public("hook", f"{event} {key}{label}", _Hook(event, fn, matcher), fn):
        # a function defined again takes the place of the old one under all its matchers
        drop(lambda _, x: isinstance(x.value, _Hook) and x.value.event == event and _key(x.fn) == key and x.fn != fn)
    return fn


_GUARDED = ("tool_start", "input")  # events before something happens
_told: set[tuple[str, str]] = set()  # (session, hook and event) of failures already reported


def emit(event: Event, listeners: Iterable[Callable[[Event], Any]] = ()) -> list[dict[str, Any]]:
    """Call listeners, then hooks in the order they were added, and return the dicts they gave back.

    A field of the event that a dict names is replaced, so the next hook and the caller see the change. A failing
    hook becomes one "notice" event for the listeners; on "tool_start" and "input" it also blocks what is to happen.
    """
    listeners = tuple(listeners)
    hooks = [entry.value for entry in tables["hook"].values() if entry.value.event == event.type]
    answers: list[dict[str, Any]] = []
    for fn, matcher in (*((fn, None) for fn in listeners), *((h.fn, h.matcher) for h in hooks)):
        try:
            if not matches(matcher, event):
                continue
            answer = fn(event)
            if isinstance(answer, dict):
                if event.type == "tool_end" and "result" in answer:
                    answer = answer | {"result": as_result(answer["result"], event.data["result"])}
                event.data.update({key: value for key, value in answer.items() if key in event.data})
                answers.append(answer)
            elif answer is not None and event.type in _GUARDED:
                raise TypeError(f"it returned {type(answer).__name__}, not a dict or None")
        except Exception as exc:
            try:
                why = f"{type(exc).__name__}: {exc}"
            except Exception:  # the error cannot be shown
                why = type(exc).__name__
            text = redact(f"The hook {_label(fn)} on {event.type} failed: {why}")
            if event.type in _GUARDED:
                answers.append({"decision": "block", "reason": text})
            failure = (event.session, f"{_key(fn)} {event.type}")
            if event.type != "notice" and failure not in _told:
                _told.add(failure)
                emit(Event("notice", event.session, event.turn, {"text": text, "level": "warn"}), listeners)
    return answers


def as_result(value: Any, before: ToolResult | None = None) -> ToolResult:
    """What a tool or a hook gave, as a result. A text in place of one says no more than that: the call failed as before."""
    if isinstance(value, ToolResult):
        return value
    text = value if isinstance(value, str) else "" if value is None else repr(value)
    return replace(before or ToolResult(), content=[value if isinstance(value, Image) else Text(text)], value=value)


def matches(matcher: Matcher, event: Event) -> bool:
    if matcher is None:
        return True
    if callable(matcher):
        return bool(matcher(event))
    return fnmatch.fnmatchcase(str(event.data.get("name", "")), matcher)


# ---------------------------------------------------------------- the rest


def member(name: str, factory: Callable[[], Any]) -> None:
    """Add `peter.<name>`. `factory` is called on first use."""
    add("member", name, factory, _source(factory))


def members() -> dict[str, Callable[[], Any]]:
    """The factories of the added members of `peter`, by name."""
    return _values("member")


@typing.overload
def command[F: Callable[..., Any]](name: str, fn: F, *, help: str = "") -> F: ...
@typing.overload
def command[F: Callable[..., Any]](name: str, fn: None = None, *, help: str = "") -> Callable[[F], F]: ...
def command(name: str, fn: Callable[[Any, str], Any] | None = None, *, help: str = "") -> Any:
    """Add a console command.

    Args:
        name: The command without its slash.
        fn: Called as `fn(console, args)`, where `args` is the text after the name. A value that it returns is shown,
            and `{"prompt": "..."}` is sent to the model. The function is returned unchanged.
        help: One line for `/help`; the default is the first line of the docstring.

    Returns:
        The function, or a decorator when called without one.

    Raises:
        ConfigError: The name has a space or a slash, or the chat has a command of that name.

    Examples:
        >>> @pyptr.command("rows")
        ... def rows(console, args):
        ...     '''Show the size of an object.'''
        ...     console.print(len(console.session.ns[args]))
    """
    if not name or re.search(r"[\s/]", name):
        raise ConfigError(f'"{name}" cannot be a command name: leave out the slash and spaces.')
    if fn is None:
        return lambda f: command(name, f, help=help)
    text = help or (inspect.getdoc(fn) or "").partition("\n")[0]
    _add_public("command", name, Command(name, fn, text), fn)
    return fn


def commands() -> dict[str, Command]:
    """The added console commands by name."""
    return _values("command")


@typing.overload
def provider[F: Callable[..., Any]](name: str, factory: F, **meta: Any) -> F: ...
@typing.overload
def provider[F: Callable[..., Any]](name: str, factory: None = None, **meta: Any) -> Callable[[F], F]: ...
def provider(name: str, factory: Callable[[], Any] | None = None, **meta: Any) -> Any:
    """Add a model provider.

    Args:
        name: Provider name, the part of a model name before the slash.
        factory: A class or function that returns the provider when it is first used. It is returned unchanged.
        **meta: `env` (names of key variables), `base_url`, and `local`: it runs on this computer and needs no key.

    pyptr asks for consent before it sends anything to a model, unless its `ModelInfo` has `local=True`, which says that
    the model sends nothing off this computer.

    Returns:
        The factory, or a decorator when called without one.

    Examples:
        >>> @pyptr.provider("lab", local=True)
        ... class Lab:
        ...     name = "lab"
        ...     def models(self):
        ...         return [pyptr.ModelInfo("lab", "notes", local=True)]
        ...     def stream(self, request): ...
    """
    if factory is None:
        return lambda f: provider(name, f, **meta)
    _add_provider(name, factory, factory, **meta)
    return factory


def _add_provider(name: str, factory: Callable[[], Any], fn: Any, **meta: Any) -> None:
    from . import _providers

    old = tables["provider"].get(name)
    if _add_public("provider", name, factory, fn):
        try:
            _providers.register(name, factory, **meta)
        except BaseException:
            with _lock:
                others = {key: x for key, x in tables["provider"].items() if key != name}
                tables["provider"] = others | ({name: old} if old else {})
            raise


class _Router:
    """A provider that passes each request on to the model a function chooses."""

    def __init__(self, name: str, choose: Callable[[Any], str | None]) -> None:
        self.name, self.choose = name, choose

    def models(self) -> list[ModelInfo]:
        return [ModelInfo(self.name, "auto", images=True, thinking=True, local=True)]  # the chosen one needs consent

    def stream(self, request: Request) -> Iterator[Any]:
        from . import _loop, _providers, _ui
        from ._prompt import NO_IMAGE_TEXT
        from ._providers import _catalog
        from ._usage import price

        try:
            provider, model, thinking = _providers.resolve(self.choose(request))
        except Exception as error:
            text = f"The router {self.name} failed, and the default model answers: {type(error).__name__}: {error}"
            if notice := request.options.get("notice"):
                notice(text)
            provider, model, thinking = _providers.resolve()
        if isinstance(provider, _Router) or getattr(provider, "runs_tools", False):
            raise ConfigError(f"The router {self.name} cannot use {model.ref}: it takes models that pyptr asks itself.")
        _loop.consent(provider, model, _ui.QuietUI())
        request = replace(request, model=model, thinking=thinking or _catalog.level(model, request.thinking))
        if not model.images:
            request.messages = [
                replace(m, content=[Text(NO_IMAGE_TEXT) if isinstance(x, Image) else x for x in m.content])
                for m in request.messages
            ]
        for item in provider.stream(request):
            if isinstance(item, Message) and (usage := item.usage):
                usage.provider, usage.model = usage.provider or model.provider, usage.model or model.id
                usage.cost = price(usage, model) if usage.cost is None else usage.cost
            yield item


@typing.overload
def router[F: Callable[..., Any]](name: str, fn: F) -> F: ...
@typing.overload
def router[F: Callable[..., Any]](name: str, fn: None = None) -> Callable[[F], F]: ...
def router(name: str, fn: Callable[[Any], str | None] | None = None) -> Any:
    """Add a model that lets a function choose the real one for each request.

    Args:
        name: What `model=` names it.
        fn: Called with the `Request` before it is sent; `request.messages` is the conversation. It returns a model such
            as "haiku" or "opus:high". None means the default model, which also answers when `fn` fails.

    Returns:
        The function, or a decorator when called without one.

    Examples:
        >>> @pyptr.router("thrifty")
        ... def thrifty(request):
        ...     return "opus" if len(request.messages) == 1 else "haiku"
        >>> peter("Refactor the cache", model="thrifty")
    """
    if fn is None:
        return lambda f: router(name, f)
    _add_provider(name, lambda: _Router(name, fn), fn, local=True)
    return fn


@typing.overload
def prompt_block[F: Callable[..., Any]](name: str, fn: F, *, when: str = "first") -> F: ...
@typing.overload
def prompt_block[F: Callable[..., Any]](name: str, fn: None = None, *, when: str = "first") -> Callable[[F], F]: ...
def prompt_block(name: str, fn: Callable[[Any], str | None] | None = None, *, when: str = "first") -> Any:
    """Tell the model something in every session.

    Args:
        name: Names the block; it is the tag around the text.
        fn: Called as `fn(session)`. It gives the text, or None for none, and is returned unchanged.
        when: "system" (once, in the system prompt), "first" (with the first message) or "turn" (with each prompt, when
            the text is another one than before).

    Returns:
        The function, or a decorator when called without one.

    Raises:
        ConfigError: There is no such place.

    Examples:
        >>> @pyptr.prompt_block("lab_rules", when="system")
        ... def lab_rules(session):
        ...     return "Report effect sizes with 95% intervals."
    """
    if when not in ("system", "first", "turn"):
        raise ConfigError(f'when= is "system", "first" or "turn", not "{when}".')
    if fn is None:
        return lambda f: prompt_block(name, f, when=when)
    _add_public("prompt", name, (when, fn), fn)
    return fn


def prompt_blocks(when: str) -> list[tuple[str, Callable[[Any], str | None]]]:
    """The added prompt blocks for one place, in the order they were added."""
    return [(name, fn) for name, (place, fn) in _values("prompt").items() if place == when]


def policy(fn: Callable[[Any], Any]) -> Callable[[Any], Any]:
    """Add a permission policy, asked before the mode and the rules.

    Args:
        fn: Called with each operation that is about to happen: `op.kind` (such as "write", "spawn", or "tool" for
            the code of the python tool), `op.target` and `op.detail`. It returns {"action": "allow", "ask" or
            "deny", "reason": ...}, or None for no opinion.

    Examples:
        >>> @pyptr.policy
        ... def keep_raw(op):
        ...     if op.kind in ("write", "delete") and "/raw/" in op.target:
        ...         return {"action": "deny", "reason": "Raw data stays as it is."}
    """
    _add_public("policy", _key(fn), fn, fn)
    return fn


def policies() -> list[Callable[[Any], Any]]:
    """The added policies in the order they were added."""
    return list(_values("policy").values())


def listing(*, remove: Any = None) -> list[dict[str, str]]:
    """Everything that was added to pyptr, and the way to take something away again.

    Args:
        remove: What to remove first: the function that was added, or a name as it is listed. What a plugin brought
            under that name comes back in a new Python process.

    Returns:
        One dict per item: `kind`, `name` and `source` ("builtin", "user", or the package or plugin). It prints as a
        table.

    Raises:
        ConfigError: Nothing like `remove` was added.

    Examples:
        >>> [item["name"] for item in pyptr.registry() if item["source"] == "user"]
        ['count_rows']
        >>> pyptr.registry(remove=count_rows)
    """
    if remove is not None:
        if by_agent():
            raise PermissionDenied("Code that the model wrote cannot remove anything from pyptr.")
        if not drop(lambda name, entry: entry.source != "builtin" and (name == remove or entry.fn == remove)):
            raise ConfigError(f"Nothing was added as {remove!r}.", hint="pyptr.registry() lists what was.")
    return Listing(
        {"kind": kind, "name": name, "source": entry.source}
        for kind, table in tables.items()
        for name, entry in table.items()
    )
