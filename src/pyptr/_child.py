"""One trial of a harness in a process of its own: `python -m pyptr._child JOB RESULT`.

`coach()` wrote the job as JSON, and what the trials share, such as the person's objects and tools, as pickles. The
secrets to redact come on standard input, because no file may hold them. The result is JSON: the code of a trial could
change it, so its reader trusts nothing in it and never unpickles.
"""

from __future__ import annotations

import base64
import dis
import enum
import importlib
import io
import json
import marshal
import operator
import os
import pickle
import re
import shlex
import subprocess
import sys
import threading
import time
from abc import ABCMeta
from collections.abc import Iterable, Iterator, Mapping
from contextlib import suppress
from functools import partial
from pathlib import Path
from types import CellType, CodeType, FunctionType, MappingProxyType, MemberDescriptorType, ModuleType
from typing import IO, TYPE_CHECKING, Any, ForwardRef

if TYPE_CHECKING:
    from ._gate import Op, Verdict
    from ._types import Event, Message

RESULT_BYTES = 64 * 2**20  # of a result file
_ITEMS = 100_000  # in one value; a larger one is described
_ARRAY_BYTES = 16 * 2**20
_INT_BITS = 10_000  # Python does not write longer numbers as text
_SAID = 50_000  # characters of a transcript
_INTERPRETERS = re.compile(r"(python|pypy|rscript|r|perl|ruby|node|julia|ipython|jupyter)[\d.]*")
_AWKS = ("awk", "gawk", "mawk", "nawk")
_AWK_WRITES = re.compile(
    r"""-i\s*inplace|\s-f|\s--file|\bsystem\s*\(|\bprint[^;}"\n]*("[^"]*"[^;}"\n]*)*[>|]|"\s*\|\s*getline"""
)
_LOGINS = re.compile(r"\.codex/auth\.json|\.claude/\.credentials\.json|find-generic-password")

FENCE_TEXT = "the coaching run's fence: {}"


class Summary(str):
    """The description of an object that does not travel between processes."""


# ---------------------------------------------------------------- what the trials get

_PARTS: dict[type, Any] = {  # what pickle does not take, and what it is made of
    property: lambda x: (x.fget, x.fset, x.fdel, x.__doc__),
    classmethod: lambda x: (x.__func__,),
    staticmethod: lambda x: (x.__func__,),
    MappingProxyType: lambda x: (dict(x),),
    ForwardRef: lambda x: (x.__forward_arg__,),
}
_FUNCTION = ("__defaults__", "__kwdefaults__", "__name__", "__qualname__", "__module__", "__doc__")
_NOT_COPIED = (  # of a class
    *("__dict__", "__weakref__", "__module__", "__slots__", "_abc_impl", "__annotate_func__"),
    "__classdictcell__",  # Python 3.14 and later leave it in a typing.NamedTuple
)
_ENUM_OWN = re.compile(r"__new__|(?!_missing_)_[^_].*_")  # what Python itself puts into an Enum class


class _Pickler(pickle.Pickler):
    """Sends functions and classes by value when another process cannot import them, as those of a notebook."""

    def reducer_override(self, x: Any) -> Any:
        kind = type(x)
        if kind in _PARTS:
            return kind, _PARTS[kind](x)
        if x is MappingProxyType:  # whose own name leads nowhere
            return getattr, (sys.modules["types"], "MappingProxyType")
        if isinstance(x, ModuleType):
            return importlib.import_module, (x.__name__,)
        if kind.__module__ == "dataclasses" and kind.__name__ in ("_FIELD_BASE", "_MISSING_TYPE"):  # known by identity
            return getattr, (sys.modules["dataclasses"], getattr(x, "name", "MISSING"))
        if not isinstance(x, type | FunctionType) or _importable(x):
            return NotImplemented
        if isinstance(x, FunctionType):
            home = x.__globals__.get("__name__")
            home = home if home in sys.modules else "__main__"  # that of a named tuple is no module
            used = _names(x.__code__) if home == "__main__" else ()
            names = {name: x.__globals__[name] for name in used if name in x.__globals__}
            modules = [name for y in names.values() if isinstance(y, ModuleType) for name in _submodules(y, x.__code__)]
            cells = [cell.cell_contents for cell in x.__closure__ or ()]
            own = {name: getattr(x, name) for name in _FUNCTION} | {"__annotations__": _annotations(x)} | vars(x)
            state = names, cells, own
            return _function, (marshal.dumps(x.__code__), home, modules), state, None, None, _fill
        ready, members = kind is enum.EnumType, vars(x).get("_member_map_", {})
        if kind not in (type, ABCMeta, enum.EnumType) or (ready and vars(x).keys() & {"__init__", "__new_member__"}):
            raise TypeError(f"{x.__qualname__} is defined in your session and is a {kind.__name__}")
        rest = {
            name: value
            for name, value in vars(x).items()
            if name not in {*_NOT_COPIED, *members}
            and not isinstance(value, MemberDescriptorType)
            and not (ready and _ENUM_OWN.fullmatch(name))
        }
        if vars(x).get("__annotate_func__"):  # Python 3.14 and later: they are not in vars()
            rest["__annotations__"] = _annotations(x)
        if ready:
            *mixin, base = x.__bases__
            values = {name: member.value for name, member in members.items()}
            how = partial(base, module=x.__module__, qualname=x.__qualname__, type=mixin[0] if mixin else None)
            return how, (x.__name__, values), ({}, (), rest), None, None, _fill
        body = {name: vars(x)[name] for name in ("__module__", "__slots__") if name in vars(x)}
        made = x.__name__, x.__bases__, body | {"__qualname__": x.__qualname__}
        return kind, made, ({}, (), rest), None, None, _fill


def _annotations(x: Any) -> dict[str, Any]:
    """The annotations. From Python 3.14 on, they are text when a name in them has no value."""
    try:
        return x.__annotations__
    except Exception:
        import annotationlib

        with suppress(Exception):  # `"Node" | None` has no value and no text
            return annotationlib.get_annotations(x, format=annotationlib.Format.STRING)
        return {}


def _importable(x: Any) -> bool:
    if x.__module__ == "__main__" or "<locals>" in x.__qualname__:
        return False
    try:  # a function can be hidden by a decorator
        return isinstance(x, type) or operator.attrgetter(x.__qualname__)(sys.modules[x.__module__]) is x
    except (AttributeError, KeyError):
        return False


def _codes(code: CodeType) -> Iterator[CodeType]:
    """The code of a function and of the functions inside it."""
    yield code
    for x in code.co_consts:
        if isinstance(x, CodeType):
            yield from _codes(x)


def _names(code: CodeType) -> set[str]:
    """The global names that code uses."""
    steps = (step for one in _codes(code) for step in dis.get_instructions(one))
    return {step.argval for step in steps if "GLOBAL" in step.opname or step.opname == "LOAD_NAME"}


def _submodules(module: ModuleType, code: CodeType) -> list[str]:
    """What code uses as `module.sub.name`, which is there only once something imports `module.sub`."""
    used, top = {name for one in _codes(code) for name in one.co_names}, f"{module.__name__}."
    return [name for name in list(sys.modules) if name.startswith(top) and used.issuperset(name[len(top) :].split("."))]


def _function(code: bytes, home: str, modules: list[str]) -> FunctionType:
    for name in modules:
        importlib.import_module(name)
    body = marshal.loads(code)
    return FunctionType(
        body, vars(importlib.import_module(home)), None, None, tuple(CellType() for _ in body.co_freevars)
    )


def _fill(x: Any, state: tuple[dict[str, Any], Iterable[Any], dict[str, Any]]) -> None:
    """Give a function or class the rest, which may lead back to it."""
    names, cells, attributes = state
    vars(sys.modules["__main__"]).update(names)
    for cell, value in zip(getattr(x, "__closure__", None) or (), cells, strict=True):
        cell.cell_contents = value
    for name, value in attributes.items():
        setattr(x, name, value)


def pack(things: Iterable[tuple[str, Any]]) -> bytes:
    """Things for the trials, each with what to call it in an error. What two of them share is sent once."""
    from ._errors import ConfigError
    from ._redact import redact

    pickler = _Pickler(file := io.BytesIO())
    for what, x in things:
        try:
            pickler.dump(x)
        except Exception as error:
            raise ConfigError(
                f"coach() runs in other processes, and {what} cannot be sent there: {redact(str(error))}",
                hint="Move it to a module that they can import, or leave it out.",
            ) from None
    return file.getvalue()


def unpack(file: IO[bytes]) -> Iterator[Any]:
    """What `pack()` wrote."""
    unpickler = pickle.Unpickler(file)
    with suppress(EOFError):
        while True:
            yield unpickler.load()


# ---------------------------------------------------------------- values as JSON


def encode(x: Any) -> Any:
    """A value of plain data, NumPy or pandas as JSON, and anything else as its description."""
    try:
        return _encoded(x, iter(range(_ITEMS)), 0)
    except Exception:  # too large, nested too deeply, or its own code fails
        return _summary(x)


def _summary(x: Any) -> dict[str, str]:
    from ._describe import describe
    from ._redact import redact

    return {"summary": redact(describe(x))}


def _encoded(x: Any, left: Iterator[int], depth: int) -> Any:
    next(left)  # StopIteration: too many items
    if depth > 20:
        raise ValueError("nested too deeply")
    numpy, pandas = sys.modules.get("numpy"), sys.modules.get("pandas")
    if numpy and isinstance(x, numpy.generic) and x.dtype.kind in "biufcUS":
        x = x.item()
    if type(x) in (str, float, bool, type(None)) or (type(x) is int and x.bit_length() < _INT_BITS):
        return x

    def each(items: Any) -> list[Any]:
        return [_encoded(item, left, depth + 1) for item in items]

    if type(x) in (list, tuple, set, frozenset):
        return each(x) if type(x) is list else {type(x).__name__: each(x)}
    if isinstance(x, dict) and type(x).__module__ in ("builtins", "collections"):  # a Counter too
        return {"dict": [each(pair) for pair in x.items()]}
    if type(x) is bytes:
        return {"bytes": base64.b64encode(x).decode()}
    if type(x) is complex:
        return {"complex": [x.real, x.imag]}
    if numpy and type(x) is numpy.ndarray:
        if x.dtype.kind not in "biufcmM":
            return {"array": each(x.ravel().tolist()), "shape": x.shape}
        if x.nbytes > _ARRAY_BYTES:
            raise ValueError("too large")
        return {"array": base64.b64encode(x.tobytes()).decode(), "dtype": x.dtype.str, "shape": x.shape}
    if pandas and (type(x) in (pandas.Series, pandas.DataFrame) or isinstance(x, pandas.Index)):

        def column(values: Any) -> Any:
            array = values.to_numpy()
            return _encoded(array if array.dtype.kind in "biufcmM" else values.tolist(), left, depth + 1)

        if type(x) is pandas.DataFrame:
            columns = [column(x.iloc[:, i]) for i in range(x.shape[1])]
            return {"frame": columns, "index": each([x.index, x.columns])}
        if type(x) is pandas.Series:
            return {"series": column(x), "index": each([x.index, x.name])}
        return {"labels": column(x), "names": each(x.names)}
    return _summary(x)


def decode(x: Any) -> Any:
    """What `encode()` wrote. Only plain data, arrays and tables come out of it, whatever the text holds."""
    if isinstance(x, list):
        return [decode(item) for item in x]
    if not isinstance(x, dict):
        return x
    kind = next(iter(x))
    match kind:
        case "tuple" | "set" | "frozenset":
            return {"tuple": tuple, "set": set, "frozenset": frozenset}[kind](decode(x[kind]))
        case "dict":
            return {decode(key): decode(value) for key, value in x[kind]}
        case "bytes":
            return base64.b64decode(x[kind])
        case "complex":
            return complex(*x[kind])
        case "summary":
            return Summary(x[kind])
    library = sys.modules.get("numpy" if kind == "array" else "pandas")
    if library is None:
        return Summary(f"{kind} that needs a library which is not loaded here")
    if kind == "array":
        if "dtype" not in x:
            values = library.empty(len(x[kind]), dtype=object)
            values[:] = decode(x[kind])
        elif re.fullmatch(r"[<>|=][biufcmM]\d+(\[\w+\])?", x["dtype"]):
            values = library.frombuffer(bytearray(base64.b64decode(x[kind])), dtype=x["dtype"])
        else:
            raise ValueError(x["dtype"])
        return values.reshape(x["shape"])
    if kind == "labels":
        values, names = decode(x[kind]), decode(x["names"])
        return (
            library.MultiIndex.from_tuples(values, names=names)
            if len(names) > 1
            else library.Index(values, name=names[0])
        )
    index, name = decode(x["index"])
    if kind == "series":
        return library.Series(decode(x[kind]), index=index, name=name)
    table = library.DataFrame({i: decode(column) for i, column in enumerate(x[kind])}, index=index)
    table.columns = name
    return table


# ---------------------------------------------------------------- the fence


def fence(folders: tuple[str, ...]) -> Any:
    """A policy that keeps a trial in its own folders."""
    from . import _gate

    known = _gate.table()
    programs = {*known["shells"], *known["managers"]}
    # the gate tells what these write; awk is read here, and what `find` starts comes on its own
    seen = {*_AWKS, "find", "sort", *known["delete"], *known["move"], *known["copy"], *known["change"]}

    def outside(path: str) -> bool:
        return not _gate.is_inside(path, folders) and not _gate._DEVICE.match(path)

    def policy(op: Op) -> Verdict | None:
        why = ""
        if op.kind in ("write", "delete", "chdir") and outside(op.target):
            why = "it stays in its scratch folder" if op.kind == "chdir" else "it writes only inside its scratch folder"
        elif op.kind in ("read", "spawn") and _LOGINS.search(op.target):
            why = "it does not read the login of Claude Code or Codex"
        elif op.kind == "spawn":
            for words, cwd, _ in _gate.simple_commands(op.target, op.detail or "."):
                name = _gate.program_of(words)
                own = "/" in "".join(words[:1]) and _gate.is_inside(
                    os.path.realpath(os.path.join(cwd, words[0])), folders
                )
                awk = name in _AWKS and _AWK_WRITES.search(" ".join(words))
                if own or awk or name in programs or _INTERPRETERS.fullmatch(name):
                    why = "it installs nothing and starts no shell or interpreter, whose code pyptr cannot read"
                elif name not in seen and _gate.risk(shlex.join(words), kind="sh").level:
                    given = [
                        re.sub(r"^-\w+(?=[/~.$])", "", word).rpartition("=")[2]
                        for word in words[1:]
                        if "://" not in word
                    ]
                    if any(outside(_gate.real_path(_gate._joined(cwd, word))) for word in (".", *given)):
                        why = "only a program that just reads may use a path outside its scratch folder"
        return _gate.Verdict("deny", FENCE_TEXT.format(why)) if why else None

    return policy


# ---------------------------------------------------------------- the trial


def trial(
    job: Mapping[str, Any], args: dict[str, Any], objects: dict[str, Any], added: Iterable[tuple[Any, ...]]
) -> dict[str, Any]:
    """Run the task once, with what the person added to pyptr, and tell what came of it."""
    from . import _config, _gate, _harness, _loop, _plugins, _providers, _registry
    from ._errors import ConfigError, PyptrError
    from ._gateway import bind
    from ._providers.fake import Fake
    from ._session import Input, new_session
    from ._types import to_json

    ns: dict[str, Any] = {"__name__": "__main__"}
    bound = bind(ns, objects)
    calls: dict[str, tuple[str, Mapping[str, Any]]] = {}
    refused: list[str] = []
    risks = [0]
    notices: list[str] = []

    def started(event: Event) -> None:
        calls[event.id] = event.name, event.args

    def ended(event: Event) -> None:
        name, args = calls.pop(event.id, ("", {}))
        if event.refused:
            refused.append(f"{name}: {event.result.text[:1000]}")
        elif name == "python":
            risks.append(_gate.risk(args["code"]).level)
        elif name in ("sh", "bg"):
            risks.append(_gate.risk(str(args["cmd"]), kind="sh").level)
        elif name in ("write", "edit"):
            risks.append(2)

    for kind, name, value, source, facts in added:
        if kind == "provider":
            _providers.register(name, value, **facts)
        _registry.add(kind, name, value, source)
    _harness.install()
    _registry.hook("tool_start", started)
    _registry.hook("tool_end", ended)
    _registry.hook("notice", lambda event: notices.append(event.text))
    _registry.policy(fence(tuple(map(os.path.realpath, (os.getcwd(), os.environ["TMPDIR"])))))
    if isinstance(args.get("model"), tuple):
        args["model"] = Fake(*args["model"])
    harness = _harness.Harness(args, job["rules"], job["coaching"])
    system = "\n\n".join(filter(None, [args.get("system"), job["system"]])) or None
    args = {**args, "system": system, "budget": job["budget"] or None}
    error = ""
    with _config.override(**job["settings"]):
        session = new_session(ns=ns, kind="trial", harness=harness, **args)
        session.state["attached"] = {name: ns[name] for name in bound}
        session.put(Input("prompt", job["prompt"]))
        try:
            _plugins.chosen += [Path(path) for path in job["plugins"].values() if path]
            _plugins.load()
            if lost := [f"{x.name}: {x.error}" for x in _plugins.known() if x.error and x.name in job["plugins"]]:
                raise ConfigError(f"A plugin of your session does not load in this run. {lost[0]}")
            for _ in _loop.run(session):
                pass
        except PyptrError as problem:
            session.status, error = "error", str(problem)
    return {
        "status": session.status,
        "error": error or session.reason or "",
        "text": session.text,
        "turns": len(session.usage.rows),
        "usage": to_json(session.usage.rows),
        "risk": max(risks),
        "refused": refused[:100],
        "notices": notices[:100],
        "unmet": session.state.get("harness", {}).get("unmet", []),
        "transcript": _transcript(session.messages),
        "value": encode(session.value),
        "objects": {name: encode(x) for name, x in session.objects.items() if name != "peter"},
    }


def _transcript(messages: list[Message]) -> str:
    from ._types import Text

    lines = []
    for message in messages:
        # of a prompt only what was asked, which comes after pyptr's own blocks
        texts = [block.text for block in message.content if isinstance(block, Text)]
        text = "\n".join(texts[-1:] if message.role == "user" else texts).strip()
        if text:
            lines.append(f"[{message.tool_name or message.role}] {text}")
        for call in message.tool_calls:
            code = call.args.get("code") if call.name == "python" else None
            lines.append(f"[call {call.name}] {code or json.dumps(call.args, ensure_ascii=False, default=str)}")
    return "\n".join(lines)[:_SAID]


def write_result(result: dict[str, Any], path: str) -> None:
    """Write the file in one step. When it is too large, it goes without the largest values."""
    text, none = json.dumps(result, ensure_ascii=False), {"summary": "(too large)"}
    if (over := len(text) - RESULT_BYTES // 4) > 0:
        places = [(result, "value"), *((result["objects"], name) for name in result["objects"])]
        sized = [(len(json.dumps(home[name], ensure_ascii=False)), home, name) for home, name in places]
        for size, home, name in sorted(sized, key=lambda x: x[0], reverse=True):
            if over <= 0 or size <= len(json.dumps(none)):
                break
            home[name] = none
            over -= size - len(json.dumps(none))
        text = json.dumps(result, ensure_ascii=False)
    with open(f"{path}.new", "w", encoding="utf-8", errors="backslashreplace") as file:
        file.write(text)
    os.replace(f"{path}.new", path)


def read_result(path: Path) -> dict[str, Any]:
    """The result of a trial, with its values as objects. Raises for anything that is not as it should be."""
    if path.stat().st_size > RESULT_BYTES:
        raise ValueError("it is too large")
    given = json.loads(path.read_text("utf-8"))
    kinds = {"status": str, "error": str, "text": str, "turns": int, "risk": int, "transcript": str}
    kinds |= {"usage": list, "refused": list, "notices": list, "unmet": list, "objects": dict}
    for name, kind in kinds.items():
        if type(given[name]) is not kind:
            raise ValueError(f"{name} is not {kind.__name__}")
    texts = {name: list(map(str, given[name])) for name in ("refused", "notices", "unmet")}
    objects = {name: decode(x) for name, x in given["objects"].items()}
    return {**{name: given[name] for name in kinds}, **texts, "value": decode(given["value"]), "objects": objects}


def kill_below(pid: int) -> None:
    """Kill what a process started, also what has a process group of its own."""
    below: dict[int, list[int]] = {}
    for path in Path("/proc").glob("[0-9]*/stat"):  # Linux, where `ps` may not be installed
        with suppress(OSError):  # it ended meanwhile
            parent = path.read_text(errors="replace").rpartition(")")[2].split()[1]
            below.setdefault(int(parent), []).append(int(path.parent.name))
    if not below:
        with suppress(OSError, ValueError, subprocess.SubprocessError):
            rows = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=30).stdout
            for row in rows.splitlines():
                one, above = map(int, row.split())
                below.setdefault(above, []).append(one)
    found = below.get(pid, [])
    for one in found:
        found += below.get(one, [])
        with suppress(OSError):
            os.kill(one, 9)


def main(job: str, result: str) -> None:
    from ._redact import from_parent

    from_parent(sys.stdin.buffer.read())  # before anything can show one of these values
    parent = os.getppid()

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(2)
        kill_below(os.getpid())
        os._exit(3)  # whoever wanted the result is gone

    threading.Thread(target=watch, daemon=True).start()
    given = json.loads(Path(job).read_text("utf-8"))
    sys.modules["__main__"] = ModuleType("__main__")  # that of the person's session: their functions have it as home
    with open(given["shared"], "rb") as file:
        args, objects, *added = unpack(file)
    write_result(trial(given, args, objects, added), result)
    from ._tools import proc

    proc.stop_all()
    kill_below(os.getpid())
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)  # a thread that the code left behind cannot keep the process


if __name__ == "__main__":
    main(*sys.argv[1:])
