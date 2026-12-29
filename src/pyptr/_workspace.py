"""The names agent code sees: the caller's namespace, what changed in it, and how the model is told."""

from __future__ import annotations

import ast
import contextlib
import ctypes
import functools
import os
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from types import BuiltinFunctionType, FrameType, FunctionType, ModuleType
from typing import Any

from ._describe import nbytes, shape_of, size_text
from ._redact import redact
from ._text import tokens
from ._types import Changes

_MISSING: Any = object()
_ROWS = 12  # objects listed one by one in the workspace block
_RAN = 20  # statements of the person listed
_PACKAGE = os.path.dirname(os.path.abspath(__file__))
_LIBRARY = tuple({os.path.dirname(os.__file__), os.path.dirname(os.path.realpath(os.__file__))})
# What the environment block looks for, by name of distribution.
_PACKAGES = (
    "numpy pandas polars pyarrow duckdb scipy scikit-learn statsmodels matplotlib seaborn plotly numba dask xarray "
    "torch jax tensorflow anndata scanpy requests shiny"
)
_IMPORTS = {"scikit-learn": "sklearn"}

# ---------------------------------------------------------------- the caller


def caller_frame() -> FrameType:
    """The first calling frame outside pyptr, the standard library and installed packages."""
    frame: FrameType | None = sys._getframe(1)
    outside: FrameType | None = None  # of pyptr: the answer when every caller is a library
    while frame is not None:
        kind = place(frame.f_code.co_filename)
        if kind == "user":
            return frame
        if kind == "library" and outside is None:
            outside = frame
        frame = frame.f_back
    return outside or sys._getframe(1)


@functools.lru_cache(maxsize=4096)
def place(filename: str) -> str:
    """Whose code a file is: pyptr, library or user. `<stdin>`, `<string>` and agent code are the user's."""
    if filename.startswith(_PACKAGE + os.sep):
        return "pyptr"
    parts = filename.replace("\\", "/").split("/")
    if filename.startswith(("<frozen ", *(root + os.sep for root in _LIBRARY))):
        return "library"
    return "library" if "site-packages" in parts or "dist-packages" in parts else "user"


def globals_of(frame: FrameType) -> dict[str, Any]:
    """The globals of a caller. When only a library is one, as in a thread pool: those of the running session or script."""
    if place(frame.f_code.co_filename) != "library":
        return frame.f_globals
    from ._loop import current_run

    run = current_run()
    return sys.modules["__main__"].__dict__ if run is None else run.session.ns


def of_frame(frame: FrameType) -> dict[str, Any]:
    """The namespace of a caller: its globals, or in a function a flat dict of the globals, then the variables."""
    names = globals_of(frame)
    if names is not frame.f_globals or frame.f_locals is names:
        return names
    return {**names, **frame.f_locals}


def write_back(frame: FrameType, before: Mapping[str, Any], ns: Mapping[str, Any]) -> dict[str, Any]:
    """Give the variables of a running function the values that agent code assigned.

    Args:
        frame: The frame of the function.
        before: A copy of the namespace from before the run.
        ns: The namespace now.

    Returns:
        What was written. Names the function does not have cannot be added to it.
    """
    code = frame.f_code
    names = (*code.co_varnames, *code.co_cellvars, *code.co_freevars)
    new = {n: ns[n] for n in names if n in ns and ns[n] is not before.get(n, _MISSING)}
    frame.f_locals.update(new)
    if sys.version_info < (3, 13):  # there f_locals is a copy (PEP 667)
        ctypes.pythonapi.PyFrame_LocalsToFast(ctypes.py_object(frame), ctypes.c_int(0))
    return new


# ---------------------------------------------------------------- sub-agents


class Layer:
    """The namespace of a sub-agent: it reads the parent's names, and its assignments stay here.

    `ns` is a plain dict that holds the parent's names too. A dict subclass with `__missing__` would save that
    copy, but breaks class bodies, `"x" in globals()` and pickling, and slows every global lookup.
    """

    def __init__(self, parent: Mapping[str, Any]) -> None:
        self.parent = parent
        self._base: dict[str, Any] = dict(parent)
        self.ns: dict[str, Any] = dict(self._base)

    def own(self) -> dict[str, Any]:
        """The names assigned here."""
        base = self._base
        return {k: v for k, v in self.ns.items() if base.get(k, _MISSING) is not v and k != "__builtins__"}

    def refresh(self) -> None:
        """Before each call: take over what changed in the parent."""
        own, self._base = self.own(), dict(self.parent)
        for name in self.ns.keys() - self._base.keys() - own.keys() - {"__builtins__"}:
            del self.ns[name]
        self.ns.update(self._base | own)

    def trim(self) -> None:
        """At the end: let go of the parent's objects, except those that functions defined here use."""
        own = self.own()
        keep = _used_names(own.values(), self.ns) | {"__name__", "__builtins__"}
        for name in self.ns.keys() - own.keys() - keep:
            del self.ns[name]
        self._base = {k: v for k, v in self._base.items() if k in self.ns}


def _used_names(values: Iterable[Any], ns: Mapping[str, Any]) -> set[str]:
    """The global names that functions and classes among `values` use, and those that these use."""
    names: set[str] = set()
    todo = list(values)
    seen: set[int] = set()
    while todo:
        x = todo.pop()
        if id(x) in seen:
            continue
        seen.add(id(x))
        if isinstance(x, type) and x.__module__ == ns.get("__name__"):
            todo += [*vars(x).values(), *x.__bases__]
        if isinstance(x, property):
            todo += [x.fget, x.fset, x.fdel]
        whole = getattr(getattr(x, "__func__", x), "__code__", None)
        codes: list[Any] = [whole] if hasattr(whole, "co_names") else []
        while codes:
            code = codes.pop()
            new = {n for n in code.co_names if n in ns} - names
            names |= new
            todo += [ns[n] for n in new]
            codes += [c for c in code.co_consts if hasattr(c, "co_names")]
    return names


# ---------------------------------------------------------------- what changed


@dataclass(slots=True)
class Snapshot:
    """The names of a namespace, each with id, type name and a cheap signature. Holds no object."""

    rows: dict[str, tuple[int, str, Any]] = field(default_factory=dict)


def snapshot(ns: Mapping[str, Any]) -> Snapshot:
    """Take a snapshot of the public names that are not modules. It computes nothing on the data."""
    rows: dict[str, tuple[int, str, Any]] = {}
    kinds: dict[type, tuple[str, Callable[[Any], Any] | None]] = {}
    for name, x in _public(ns):
        cls = type(x)
        kind, sign = "", None
        try:
            if cls not in kinds:
                kinds[cls] = cls.__name__, _signature(cls)
            kind, how = kinds[cls]
            sign = how(x) if how else None
        except Exception:  # an object may refuse anything
            pass
        rows[name] = id(x), kind, sign
    return Snapshot(rows)


def diff(before: Snapshot, after: Snapshot) -> Changes:
    """The names added, changed (rebound, or the same object with another signature) and removed."""
    old, new = before.rows, after.rows
    return Changes(
        added=[name for name in new if name not in old],
        modified=[name for name, row in new.items() if name in old and old[name] != row],
        removed=[name for name in old if name not in new],
    )


def add_assigned(changes: Changes, before: Snapshot, body: Iterable[ast.stmt]) -> None:
    """Add to `changes` the names that statements assign to or into, which a signature may miss: `df.loc[0, "a"] = 1`."""
    known = {*changes.added, *changes.modified, *changes.removed}
    for node in _outside_functions(body):
        target: ast.AST | None = None
        if isinstance(node, ast.Name | ast.Attribute | ast.Subscript) and not isinstance(node.ctx, ast.Load):
            target = node
        elif isinstance(node, ast.Call) and any(
            k.arg == "inplace" and isinstance(k.value, ast.Constant) and k.value.value is True for k in node.keywords
        ):
            target = node.func
        while isinstance(target, ast.Attribute | ast.Subscript):
            target = target.value
        if isinstance(target, ast.Name) and target.id in before.rows and target.id not in known:
            known.add(target.id)
            changes.modified.append(target.id)


def _outside_functions(body: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """All nodes that run in the namespace itself."""
    own_names = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda | ast.comprehension
    todo = list(body)
    while todo:
        node = todo.pop()
        if not isinstance(node, own_names):
            yield node
            todo += ast.iter_child_nodes(node)


def _public(ns: Mapping[str, Any]) -> Iterator[tuple[str, Any]]:
    """The names a person would list: no private ones, no modules, nothing IPython or pyptr put there."""
    hidden = getattr(_shell(), "user_ns_hidden", {})
    for name, x in list(ns.items()):
        if (
            not isinstance(name, str)
            or not name.isidentifier()  # code cannot use it, and it may hold any text
            or name[:1] == "_"
            or issubclass(type(x), ModuleType)  # isinstance() asks the object, and a dead weak reference then raises
            or (name in hidden and hidden[name] is x)
            or (name == "peter" and type(x).__module__.startswith("pyptr."))
        ):
            continue
        yield name, x


def _signature(cls: type) -> Callable[[Any], Any] | None:
    """How to see that an object of this class changed in place, or None. Must be cheap and free of side effects."""
    if issubclass(cls, bool | int | float | complex | range):
        return hash  # an id can be used again by another number
    if issubclass(cls, str | bytes):
        return lambda x: (len(x), hash(x) if len(x) < 10_000 else (x[:50], x[-50:]))
    if issubclass(cls, list):
        return lambda x: (len(x), id(x[0]), id(x[-1])) if x else 0
    if issubclass(cls, type | FunctionType | BuiltinFunctionType):
        return None
    if shape_of.find(cls) is not shape_of.__wrapped__:
        return shape_of
    if hasattr(cls, "__dict__") and cls.__module__ != "builtins":
        return _fields
    return None


def _fields(x: Any) -> Any:
    fields = object.__getattribute__(x, "__dict__")
    return tuple(map(id, fields.values())) if len(fields) <= 100 else len(fields)


# ---------------------------------------------------------------- what the model is told


def workspace_block(ns: Mapping[str, Any], *, budget: int = 600, focus: Iterable[str] = ()) -> str:
    """The `<workspace>` block: the names in `focus`, then the largest objects, then the rest as counts by type.

    Args:
        ns: The namespace.
        budget: Tokens, about.
        focus: Names to list first, such as the objects passed to the call.
    """
    objects = dict(_public(ns))
    total = len(objects)
    code = (type, FunctionType, BuiltinFunctionType)
    first = [name for name in dict.fromkeys(focus) if name in objects]
    sizes = {name: nbytes(x) for name, x in objects.items() if not issubclass(type(x), code)}
    rest = sorted(sizes.keys() - set(first), key=lambda name: (-(sizes[name] or 0), name))
    rows = []
    for name in (first + rest)[: max(_ROWS, len(first))]:
        x = objects[name]
        try:
            shape = shape_of(x)
        except Exception:
            shape = ""
        rows.append((name, type(x).__name__, shape, size_text(sizes.get(name))))
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    lines: list[str] = []
    left = budget - 40  # the tags and the last line
    for row in rows:
        line = "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        left -= tokens(line)
        if left < 0:
            break
        lines.append(line)
        del objects[row[0]]
    if objects:
        counts = Counter(type(x).__name__ for x in objects.values()).most_common()
        kinds = ", ".join(f"{n} {kind}" for kind, n in counts[:6])
        others = sum(n for _, n in counts[6:])
        lines.append(f"({'+ ' if lines else ''}{len(objects)} more: {kinds}{f', {others} other' if others else ''})")
    return f'<workspace objects="{total}">\n' + ("\n".join(lines) or "(no objects)") + "\n</workspace>"


def environment_block(*lines: str) -> str:
    """The `<environment>` block: date, working directory, front end, Python, and the installed data packages.

    Args:
        *lines: Lines to add, such as where the recording is.
    """
    import platform
    import time

    try:
        folder = os.getcwd()
    except OSError:
        folder = "(deleted)"
    free = "" if getattr(sys, "_is_gil_enabled", lambda: True)() else ", free-threaded"
    memory = _memory()
    machine = f"{os.cpu_count()} cores" + (f"; {memory} memory" if memory else "")
    packages = ", ".join(_installed()) or "none of the usual data packages"
    body = [
        f"Date: {time.strftime('%Y-%m-%d')}",
        f"Working directory: {folder}",
        f"Front end: {_front_end()}",
        f"Python {platform.python_version()}{free} on {platform.platform(terse=True)} {platform.machine()}; {machine}",
        f"Installed: {packages}",
        *lines,
    ]
    return "<environment>\n" + "\n".join(body) + "\n</environment>"


def _memory() -> str:
    try:
        return size_text(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, ValueError, OSError):  # Windows
        return ""


def _front_end() -> str:
    shell = _shell()
    if shell is None:
        return "Python session" if hasattr(sys, "ps1") else "Python script"
    return "Jupyter kernel" if hasattr(shell, "kernel") else "IPython terminal"


def _installed() -> Iterator[str]:
    """Data packages with their versions. None is imported to find out."""
    folders = [folder for folder in sys.path if os.path.isdir(folder)]
    known = _versions(tuple((folder, os.stat(folder).st_mtime_ns) for folder in folders))
    for package in _PACKAGES.split():
        loaded = sys.modules.get(_IMPORTS.get(package, package))
        if version := getattr(loaded, "__version__", None) or known.get(package):
            yield f"{package} {version}{' (imported)' if loaded else ''}"


@functools.lru_cache(maxsize=1)
def _versions(folders: tuple[tuple[str, int], ...]) -> dict[str, str]:
    """The versions of the data packages in these folders, looked up again when a folder has changed."""
    from importlib import metadata

    found = {}
    for package in _PACKAGES.split():
        with contextlib.suppress(metadata.PackageNotFoundError):
            found[package] = metadata.version(package)
    return found


def _shell() -> Any:
    get = getattr(sys.modules.get("IPython"), "get_ipython", None)
    return get() if get else None


def mark() -> int:
    """The place in the person's history to give to `user_ran` later: after the cell that runs now."""
    return len(_cells())


def user_ran(since: Any) -> list[str]:
    """The statements the person ran since a mark, one line each and without secrets, except those that call `peter`.

    Only IPython and Jupyter keep a history; elsewhere the list is empty. A statement that failed is listed too.
    """
    cells = _cells()
    ran: list[str] = []
    for number, cell in enumerate(cells[since or 0 :], since or 0):
        try:
            body = ast.parse(cell).body
        except (SyntaxError, ValueError):
            continue
        for node in body:
            # `%peter` becomes a call with the constant "peter"
            if any("peter" in (getattr(x, "id", None), getattr(x, "value", None)) for x in ast.walk(node)):
                if number == len(cells) - 1:  # this cell runs now: what follows has not run
                    break
                continue
            line = " ".join(redact(ast.get_source_segment(cell, node) or "").split())  # before a cut hides a key
            ran.append(line if len(line) <= 120 else line[:117] + "...")
    return ran[-_RAN:]


def _cells() -> list[str]:
    return getattr(getattr(_shell(), "history_manager", None), "input_hist_parsed", [])
