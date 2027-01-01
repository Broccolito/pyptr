"""The names agent code sees: the caller's namespace, what changed in it, and how the model is told."""

from __future__ import annotations

import ast
import contextlib
import ctypes
import functools
import os
import sys
import types
import zlib
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from inspect import CO_OPTIMIZED
from types import BuiltinFunctionType, CodeType, FrameType, FunctionType, ModuleType
from typing import Any

from . import _config
from ._describe import CODE, PLAIN, fields_of, nbytes, parts_of, sample, shape_of, size_text
from ._redact import redact, secret_text
from ._text import tokens
from ._typed import typed
from ._types import Changes

_MISSING: Any = object()
_MODULES = (ModuleType, getattr(types, "LazyImportType", ModuleType))  # the second: `lazy import` of Python 3.15
_ROWS = 12  # objects listed one by one in the workspace block
_RAN = 20  # statements of the person listed
_PACKAGE = os.path.dirname(os.path.abspath(__file__))
_LIBRARY = ("<frozen ", *{os.path.dirname(f) + os.sep for f in (os.__file__, os.path.realpath(os.__file__))})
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
    library = filename.startswith(_LIBRARY) or "site-packages" in parts or "dist-packages" in parts
    return "library" if library else "user"


def globals_of(frame: FrameType) -> dict[str, Any]:
    """The globals of a caller. When only a library is one, as in a thread pool: those of the running session or script."""
    if place(frame.f_code.co_filename) != "library":
        return frame.f_globals
    from ._loop import current_run

    run = current_run()
    return sys.modules["__main__"].__dict__ if run is None else run.session.ns


def has_locals(frame: FrameType) -> bool:
    """Whether a frame has variables of its own beside its globals: a function, a class body, exec() with locals.

    While a comprehension at module level runs, `f_locals` is not the globals but a new object at each look.
    """
    own = frame.f_locals
    return own is not frame.f_globals and (bool(frame.f_code.co_flags & CO_OPTIMIZED) or own is frame.f_locals)


def of_frame(frame: FrameType) -> dict[str, Any]:
    """The namespace of a caller: its globals, or in a function a flat dict of the globals, then the variables."""
    names = globals_of(frame)
    if names is not frame.f_globals or not has_locals(frame):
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
    """The global names that functions and classes among `values` use, and those that these use.

    Of a list or dict with more than a thousand items, some are looked at, and of all of them together 10,000.
    """
    names: set[str] = set()
    todo = deque(values)
    seen: set[int] = set()
    room = 10_000
    while todo:
        x = todo.popleft()
        kind = type(x)  # isinstance() would ask the object, which may refuse anything
        if id(x) in seen or issubclass(kind, PLAIN):
            continue
        seen.add(id(x))
        if issubclass(kind, CodeType):
            new = {n for n in x.co_names if n in ns} - names
            names |= new
            todo += [*(ns[n] for n in new), *x.co_consts]  # among them the code of inner functions
        elif issubclass(kind, property):
            todo += [x.fget, x.fset, x.fdel]
        elif issubclass(kind, type):
            if x.__module__ == ns.get("__name__"):
                todo += [*vars(x).values(), *x.__bases__]
        elif issubclass(kind, (list, tuple, set, frozenset, dict)):
            with contextlib.suppress(Exception):  # of a subclass
                items = sample(dict.values(x) if issubclass(kind, dict) else x, min(1000, room)) if room else []
                room -= len(items)
                todo += items
        elif issubclass(kind, functools.partial):
            todo += [x.func, x.args, x.keywords]
        elif issubclass(kind, FunctionType):
            todo += [x.__code__, x.__defaults__, x.__kwdefaults__, vars(x).get("__wrapped__")]
            for cell in x.__closure__ or ():
                with contextlib.suppress(ValueError):  # empty
                    todo.append(cell.cell_contents)
        else:
            with contextlib.suppress(Exception):
                todo.append((fields_of(x) or {}).get("__wrapped__"))  # what a decorator such as `cache` was given
                function = getattr(x, "__func__", None)
                if issubclass(type(function), FunctionType):  # some objects answer to any attribute with a new object
                    todo.append(function)
    return names


# ---------------------------------------------------------------- what changed


@dataclass(slots=True)
class Snapshot:
    """The names of a namespace, each with its id, its class and a cheap signature, and the settings of the process."""

    rows: dict[str, tuple[int, int, Any]] = field(default_factory=dict)  # the class as an id too
    state: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(slots=True)
class Difference(Changes):
    """What changed between two snapshots."""

    kinds: dict[str, str] = field(default_factory=dict)  # of names added: "ndarray 10 x 3"
    state: list[str] = field(default_factory=list)  # one line each: folder, environment variables, options

    def __bool__(self) -> bool:
        return Changes.__bool__(self) or bool(self.state)


def snapshot(ns: Mapping[str, Any]) -> Snapshot:
    """Take a snapshot of the public names that are not modules. Of a large object it reads a few thousand values."""
    rows: dict[str, tuple[int, int, Any]] = {}
    for name, x in _public(ns):
        try:
            sign = _signature(x)
        except Exception:  # an object may refuse anything
            sign = _shape(x)
        rows[name] = id(x), id(type(x)), sign
    return Snapshot(rows, _state())


def diff(before: Snapshot, after: Snapshot) -> Difference:
    """The names added, changed (rebound, or the same object with another signature) and removed, and the settings."""
    old, new = before.rows, after.rows
    return Difference(
        added=[name for name in new if name not in old],
        modified=[name for name, row in new.items() if name in old and old[name] != row],
        removed=[name for name in old if name not in new],
        state=list(_state_changes(before.state, after.state)),
    )


def kind_of(x: Any) -> str:
    """ "DataFrame 10 x 3", or "" for a plain value or a function, which the code shows."""
    return "" if issubclass(type(x), (*PLAIN, *CODE)) else f"{type(x).__name__} {_shape(x)}".rstrip()


def _shape(x: Any) -> str:
    try:
        return shape_of(x)
    except Exception:
        return ""


def _state() -> dict[str, dict[str, Any]]:
    """The settings of the process that code can change: the folder, environment variables, options of packages."""
    variables = getattr(os.environ, "_data", os.environ)  # not decoded, which takes longer than the rest
    state: dict[str, dict[str, Any]] = {"folder": {"": _folder()}}
    state["environment"] = {name: hash(value) for name, value in list(variables.items())}
    for package, options in _OPTIONS.items():
        if module := sys.modules.get(package):
            with contextlib.suppress(Exception):  # another version of the package
                state[package] = options(module)
    return state


def _folder() -> str:
    try:
        return _config.working_dir()
    except OSError:
        return "(deleted)"


def _flat(options: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    found: dict[str, Any] = {}
    for name, value in options.items():
        found |= _flat(value, f"{prefix}{name}.") if isinstance(value, dict) else {prefix + name: value}
    return found


_OPTIONS: dict[str, Callable[[Any], dict[str, Any]]] = {
    "numpy": lambda numpy: numpy.get_printoptions() | numpy.geterr(),
    "pandas": lambda pandas: _flat(object.__getattribute__(pandas.options, "d")),
    # not dict(...), which would load a backend
    "matplotlib": lambda module: {k: v for k, v in dict.items(module.rcParams) if not k.startswith("backend")},
}


def _state_changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> Iterator[str]:
    options = []
    for part in filter(after.__contains__, before):
        old, new = before[part], after[part]
        if not _differ(old, new):
            continue
        names = sorted(n for n in old.keys() | new.keys() if _differ(old.get(n, _MISSING), new.get(n, _MISSING)))
        if part == "folder":
            yield f"Working directory changed: {_line(old[''])} -> {_line(new[''])}"
        elif part == "environment":
            yield f"Environment variables changed: {listed(_line(os.fsdecode(name)) for name in names)}"
        else:
            options += [f"{part} {name}" for name in names]
    if options:
        yield f"Options changed: {listed(options)}"


def _differ(a: Any, b: Any) -> bool:
    try:
        return a is not b and bool(a != b)
    except Exception:  # an array has no truth value
        return True


def _line(text: str) -> str:
    """A path or name without secrets, on one line, that can be encoded: `a\\nb`."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in redact(text))


def listed(names: Iterable[str], most: int = 12) -> str:
    """ "a, b, c and 5 more"."""
    names = list(names)
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def add_assigned(changes: Changes, before: Snapshot, body: Iterable[ast.stmt]) -> None:
    """Add to `changes` the names that statements assign into, which a signature may miss: `df.loc[0, "a"] = 1`."""
    known = {*changes.added, *changes.modified, *changes.removed}
    for node in _outside_functions(body):
        target: ast.AST | None = None
        if isinstance(node, (ast.Attribute, ast.Subscript)) and not isinstance(node.ctx, ast.Load):
            target = node
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            if before.rows.get(node.target.id, (0, 0))[1] not in map(id, PLAIN):  # of these diff() sees every change
                target = node.target
        elif isinstance(node, ast.Call) and any(
            k.arg == "inplace" and isinstance(k.value, ast.Constant) and k.value.value is True for k in node.keywords
        ):
            target = node.func
        while isinstance(target, (ast.Attribute, ast.Subscript)):
            target = target.value
        if isinstance(target, ast.Name) and target.id in before.rows and target.id not in known:
            known.add(target.id)
            changes.modified.append(target.id)


def _outside_functions(body: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """All nodes that run in the namespace itself."""
    own_names = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, ast.comprehension)
    todo = list(body)
    while todo:
        node = todo.pop()
        if not isinstance(node, own_names):
            yield node
            todo += ast.iter_child_nodes(node)


def _public(ns: Mapping[str, Any]) -> Iterator[tuple[str, Any]]:
    """The names a person would list: no private ones, no modules, nothing IPython or pyptr put there."""
    hidden = getattr(shell(), "user_ns_hidden", {})
    for name, x in list(ns.items()):
        if (
            not isinstance(name, str)
            or not name.isidentifier()  # code cannot use it, and it may hold any text
            or name[:1] == "_"
            or issubclass(type(x), _MODULES)  # isinstance() asks the object, and a dead weak reference then raises
            or (name in hidden and hidden[name] is x)
            or (name == "peter" and type(x).__module__.startswith("pyptr."))
        ):
            continue
        yield name, x


# ---------------------------------------------------------------- signatures

_WHOLE = 1_000_000  # bytes of an array that are read in full; of a larger one, some values
_SOME: Any = object()  # in a signature that was made of some of the values only


@typed
def _signature(x: Any, /) -> Any:
    """What shows that an object changed in place, or None. Cheap, and it holds no reference.

    One value changed in the middle of an array or a column of more than a megabyte can be missed.
    """
    if shape_of.find(type(x)) is not shape_of.__wrapped__:
        return shape_of(x)
    fields = fields_of(x) or {}
    values = (x if type(x) is int else id(x) for x in fields.values())  # a new int each time it is read
    return tuple(values) if len(fields) <= 100 else (len(fields), _SOME)


def sampled(sign: Any) -> bool:
    """Whether a signature was made of some of the values only, so that it can miss a change."""
    return sign is _SOME or (isinstance(sign, tuple | list) and any(map(sampled, sign)))


_signature.register(bool, int, float, complex, range)(hash)  # an id can be used again by another number
_signature.register(type, FunctionType, BuiltinFunctionType, "pyptr.Session")(lambda x: None)  # it changes by itself


@_signature.register(str, bytes)
def _(x: Any) -> Any:
    return len(x), hash(x) if len(x) < 10_000 else (x[:50], x[-50:])


@_signature.register(list, set, deque, dict)
def _(x: Any) -> Any:
    items = [*sample(dict.keys(x), 1000), *sample(dict.values(x), 1000)] if isinstance(x, dict) else sample(x, 1000)
    return len(x), hash(tuple(map(id, items))), len(x) > 1000 and _SOME


@_signature.register("numpy.ndarray")
def _array(x: Any) -> Any:
    if x.nbytes <= _WHOLE:
        return x.shape, x.dtype, zlib.crc32(x.tobytes())  # of an array of objects, their addresses
    parts = x.flat[:1000], x.flat[:: x.size // 1000 + 1], x.flat[-1000:]
    return x.shape, x.dtype, _SOME, *(zlib.crc32(part.tobytes()) for part in parts)


@_signature.register("pandas.DataFrame", "pandas.Series")
def _(x: Any) -> Any:
    """By column: pandas may join the blocks that hold them when it only reads. Of a wide table, some columns."""
    step = x.size // max(1, len(x)) // 100 + 1
    found: dict[int, Any] = {-1: _SOME} if step > 1 else {}
    for block in x._mgr.blocks:
        where, values = block.mgr_locs.as_array[: None if x.ndim == 2 else 1], block.values  # of a series, all rows
        for i in (where % step == 0).nonzero()[0]:
            found[int(where[i])] = (
                _column(values[i]) if getattr(values, "ndim", 1) == 2 else (id(values), _column(values))
            )
    return x.shape, tuple(map(id, x._mgr.axes)), sorted(found.items())


def _column(x: Any) -> Any:
    """Of an array of pandas, those that hold its content."""
    arrays = [x] if hasattr(x, "tobytes") else [getattr(x, n, None) for n in ("_ndarray", "_data", "_mask")]
    found = [_array(a) for a in arrays if hasattr(a, "flat")]
    numpy: Any = sys.modules["numpy"]
    for chunk in getattr(getattr(x, "_pa_array", None), "chunks", ()):
        found.append((chunk.offset, len(chunk)))
        found += [_array(numpy.frombuffer(b, "u1")) for b in chunk.buffers() if b]
    return found


@_signature.register("polars.DataFrame", "polars.Series")
def _(x: Any) -> Any:
    columns = x.get_columns() if hasattr(x, "get_columns") else [x]
    steps = [(c, c.estimated_size() // _WHOLE + 1) for c in sample(columns)]
    found = [(c.name, c.dtype, zlib.crc32(c.gather_every(step).hash().to_numpy())) for c, step in steps]
    return x.shape, found, (len(columns) > len(steps) or any(step > 1 for _, step in steps)) and _SOME


@_signature.register("torch.Tensor")
def _(x: Any) -> Any:
    return shape_of(x), x._version  # torch counts the changes


@_signature.register("scipy.sparray", "scipy.spmatrix")
def _(x: Any) -> Any:
    return x.shape, [_array(a) for a in vars(x).values() if hasattr(a, "flat")]


@_signature.register("anndata.AnnData")
def _(x: Any) -> Any:
    return x.shape, [(name, _signature(part)) for name, part in parts_of(x).items()]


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
    most = max(100, 20_000 // max(1, total))  # parts of each that are measured
    sizes = {name: nbytes(x, most=most) for name, x in objects.items() if not issubclass(type(x), code)}
    rest = sorted(sizes.keys() - set(first), key=lambda name: (-(sizes[name] or 0), name))
    shown = {name: objects[name] for name in (first + rest)[: max(_ROWS, len(first))]}
    rows = [(name, type(x).__name__, _shape(x), size_text(sizes.get(name))) for name, x in shown.items()]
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

    free = "" if getattr(sys, "_is_gil_enabled", lambda: True)() else ", free-threaded"
    memory = _memory()
    cores = os.cpu_count() or 1
    machine = f"{cores} cores (use at most {max(1, cores - 1)} workers)" + (f"; {memory} memory" if memory else "")
    installed = _installed()
    absent = [package for package in _PACKAGES.split() if package not in installed]
    body = [
        f"Date: {time.strftime('%Y-%m-%d')}",
        f"Working directory: {_line(_folder())}",
        f"Front end: {_front_end()}",
        f"Python {platform.python_version()}{free} on {platform.platform(terse=True)} {platform.machine()}; {machine}",
        f"Installed: {', '.join(installed.values()) or 'none of the usual data packages'}",
        *([f"Not installed (ask before you install one): {', '.join(absent)}"] if absent else []),
        *lines,
    ]
    return "<environment>\n" + "\n".join(body) + "\n</environment>"


def _memory() -> str:
    try:
        return size_text(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, ValueError, OSError):  # Windows
        return ""


def _front_end() -> str:
    if ipython := shell():
        return "Jupyter kernel" if hasattr(ipython, "kernel") else "IPython terminal"
    return "Python session" if hasattr(sys, "ps1") else "Python script"


def _installed() -> dict[str, str]:
    """Data packages with their versions, by name. None is imported to find out."""
    folders = [folder for folder in sys.path if os.path.isdir(folder)]
    found, known = {}, _versions(tuple((folder, os.stat(folder).st_mtime_ns) for folder in folders))
    for package in _PACKAGES.split():
        loaded = sys.modules.get(_IMPORTS.get(package, package))
        if version := getattr(loaded, "__version__", None) or known.get(package):
            found[package] = f"{package} {version}{' (imported)' if loaded else ''}"
    return found


@functools.lru_cache(maxsize=1)
def _versions(folders: tuple[tuple[str, int], ...]) -> dict[str, str]:
    """The versions of the data packages in these folders, looked up again when a folder has changed."""
    from importlib import metadata

    found = {}
    for package in _PACKAGES.split():
        with contextlib.suppress(metadata.PackageNotFoundError):
            found[package] = metadata.version(package)
    return found


def shell() -> Any:
    """The running IPython shell, if there is one."""
    return getattr(sys.modules.get("IPython"), "get_ipython", lambda: None)()


def mark() -> int:
    """The place in the person's history to give to `user_ran` later: after the cell that runs now."""
    return len(_cells())


def user_ran(since: Any) -> list[str]:
    """The statements the person ran since a mark, one line each and without secrets, except those that call `peter`.

    From the history of IPython, Jupyter or the Python prompt; a script has none. A statement that failed is listed
    too. The plain prompt of older versions keeps lines: of a statement of several lines, nothing is listed.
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
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Name | ast.Constant):
                continue  # only a look, or an answer to a question
            text = ast.unparse(node) if _hide(node) else ast.get_source_segment(cell, node) or ""
            line = " ".join(redact(text).split())  # before a cut hides a key
            ran.append(line if len(line) <= 120 else line[:117] + "...")
    return ran[-_RAN:]


def _hide(statement: ast.stmt) -> bool:
    """Replace the texts that a statement assigns or passes under a secret-looking name, and whether it had any."""
    found = False
    for node in ast.walk(statement):
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [getattr(target, "id", None) or getattr(target, "attr", None) for target in targets]
        elif isinstance(node, ast.keyword):
            names = [node.arg]
        else:
            continue
        value = node.value
        if isinstance(value, ast.Constant) and any(name and secret_text(name, value.value) for name in names):
            node.value, found = ast.Name("[a secret]"), True
    return found


def _cells() -> list[str]:
    if shell() or not hasattr(sys, "ps1"):
        return getattr(getattr(shell(), "history_manager", None), "input_hist_parsed", [])
    for name in ("_pyrepl.readline", "readline"):  # the prompt of 3.13 and later, and the one before
        with contextlib.suppress(Exception):  # that of 3.13 is loaded, but fails, where the terminal cannot show it
            if (history := sys.modules.get(name)) and (n := history.get_current_history_length()):
                return [history.get_history_item(i) or "" for i in range(1, n + 1)]
    return []
