"""Short descriptions of objects for the model: what it is, its shape, its columns or keys, and what the values look like.

Describers are chosen by class name, so no package is imported. None of them computes over all of a large object:
statistics come from at most `SAMPLE` values, evenly spaced, and then say "about".
"""

from __future__ import annotations

import contextlib
import contextvars
import inspect
import itertools
import math
import reprlib
import sys
import threading
from collections import Counter, deque
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence, Set, ValuesView
from datetime import date, timedelta
from enum import Enum
from pathlib import PurePath
from types import BuiltinFunctionType, FunctionType, MemberDescriptorType, MethodType, ModuleType
from typing import Any

from ._redact import redact, secret_text
from ._registry import signature
from ._text import tokens
from ._typed import typed

SAMPLE = 1000  # values looked at for statistics
_MARGIN = 4000  # characters beyond a cut that are searched for a secret

_COLUMNS = ("pandas.Series", "pandas.Index", "polars.Series", "pyarrow.ChunkedArray", "pyarrow.Array")
_SPARSE = ("scipy.sparray", "scipy.spmatrix")  # the base classes of all formats
PLAIN = (str, bytes, bytearray, bool, int, float, complex, type(None))
CODE = (type, FunctionType, BuiltinFunctionType, MethodType, ModuleType)

# ---------------------------------------------------------------- shape and size


@typed
def shape_of(x: Any, /) -> str:
    """The shape or length of an object in a few characters, or "" when it has none that is cheap to know."""
    return ""


@shape_of.register(str, bytes, bytearray, list, tuple, dict, set, frozenset, deque, *_COLUMNS)
def _(x: Any) -> str:
    return f"{len(x):,}"


@shape_of.register("numpy.ndarray", "torch.Tensor", "pandas.DataFrame", "polars.DataFrame", "pyarrow.Table")
@shape_of.register(*_SPARSE, "anndata.AnnData", "xarray.DataArray")
def _(x: Any) -> str:
    return " x ".join(f"{n:,}" for n in x.shape) or "scalar"


@shape_of.register("xarray.Dataset")
def _(x: Any) -> str:
    return " x ".join(f"{n:,}" for n in x.sizes.values())


@shape_of.register("h5py.Dataset")
def _(x: Any) -> str:
    return " x ".join(f"{n:,}" for n in x.shape or ()) or "scalar" if x else "closed"  # its file may be


@shape_of.register("PIL.Image")
def _(x: Any) -> str:
    return f"{x.width:,} x {x.height:,} {x.mode}"


class About(int):
    """A size that is an estimate. `size_text` says so."""


def nbytes(obj: Any, *, most: int = 10_000) -> int | None:
    """The memory an object takes with what it holds, in bytes, or None when it is not cheap to know.

    Each part is counted once. When it holds more than `most` parts, some of them stand for all, and the size is an
    `About`. Memory that a view shares with another array is counted in full.

    Args:
        obj: Any object.
        most: How many parts to look at, about.

    Examples:
        >>> nbytes(b"")
        33
    """
    walk = _Walk()
    walk.seen[id(obj)] = obj  # it may hold itself
    try:
        size = walk.size(obj, most)
    except Exception:  # an object may refuse anything
        return None
    return About(size) if walk.about and size is not None else size


class _Walk:
    """One measurement."""

    def __init__(self) -> None:
        self.seen: dict[int, Any] = {}  # holds the parts, or the id of a dead one would be used again
        self.about = False
        self.hidden = False  # it holds an object of a package, such as a compiled model, that does not tell its size
        self.start = 0.0

    def size(self, x: Any, most: int, depth: int = 10) -> int | None:
        cls, whole = type(x), False
        held: Sequence[Collection[Any]] = ()
        if (how := _held.find(cls)) is not _held.__wrapped__:
            if (known := how(x)) is None:
                return None
            own, held = known
        elif issubclass(cls, PLAIN):  # `isinstance` asks the object, which makes a lazy proxy load
            own = sys.getsizeof(x)
        elif issubclass(cls, list | tuple | set | frozenset | deque):
            own, held = sys.getsizeof(x), (x,)
        elif issubclass(cls, dict):
            own, held = sys.getsizeof(x), (dict.keys(x), dict.values(x))
            if cls is not dict and (fields := getattr(x, "__dict__", None)):  # as a sparse `dok_matrix` has
                held = *held, list(fields.values())
        elif (
            not issubclass(cls, CODE)
            and cls.__module__.partition(".")[0] not in sys.stdlib_module_names
            and isinstance(fields := fields_of(x), dict)
        ):
            own, held, whole = sys.getsizeof(x), (list(fields.values()),), True
        else:
            return None
        outside, self.hidden = self.hidden, False
        for items in held:
            size, complete = self.items(items, max(1, most // len(held)), depth)
            if whole and (self.hidden or not complete):  # such as the handle of a compiled model
                return None
            self.about |= not complete
            own += size
        self.hidden |= outside
        return own

    def items(self, items: Collection[Any], most: int, depth: int) -> tuple[int, bool]:
        """The size of what a container holds, and whether that of each item is known."""
        if not items or not depth:
            self.about |= bool(items)
            return 0, True
        some = sample(items, most, self.start)
        self.start = (self.start + 0.618) % 1  # of small containers in a large one, not always the first item
        new = {id(x): x for x in some if id(x) not in self.seen}
        self.seen |= new
        size, complete = 0, True
        if set(PLAIN).issuperset(map(type, new.values())):
            size = sum(map(sys.getsizeof, new.values()))
        else:
            for x in new.values():
                part = self.size(x, max(1, most // len(new)), depth - 1)
                if part is None and not issubclass(type(x), CODE):
                    complete = False
                    self.hidden |= type(x).__module__.partition(".")[0] not in sys.stdlib_module_names
                size += sys.getsizeof(x, 0) if part is None else part
        if len(some) < len(items):
            self.about = True
            if len(new) > len(some) // 2:  # else the same few objects again and again
                size = size * len(items) // len(some)
        return size, complete


def sample(x: Any, most: int = 100, start: float = 0) -> list[Any]:
    """Some items, evenly spaced. Of a large set or dict not the last ones: it has to be read from its beginning."""
    if len(x) <= most:
        return list(x)
    step = _step(len(x), most)
    if isinstance(x, Set | ValuesView | deque):
        step = min(step, 100)
        first = int(start * step)
        return list(itertools.islice(x, first, first + most * step, step))
    return list(x[int(start * step) :: step])


def _step(n: int, most: int = SAMPLE) -> int:
    return max(1, -(-n // max(1, most)))


@typed
def _held(x: Any, /) -> tuple[int, Sequence[Collection[Any]]] | None:
    """For classes of packages: the bytes of their own, and the collections of Python objects they hold. None: unknown."""
    return None


@_held.register("numpy.ndarray", "cupy.ndarray", "jaxlib.ArrayImpl", "xarray.Dataset", "xarray.DataArray")
@_held.register("pyarrow.Table", "pyarrow.ChunkedArray", "pyarrow.Array")
def _array(x: Any) -> tuple[int, Sequence[Collection[Any]]]:
    return int(x.nbytes), (x.flat,) if getattr(x, "dtype", None) == "object" else ()


@_held.register("numpy.generic")
def _(x: Any) -> tuple[int, Sequence[Collection[Any]]]:
    return sys.getsizeof(x), ()


@_held.register("numpy.MaskedArray")
def _(x: Any) -> tuple[int, Sequence[Collection[Any]]]:
    size, held = _array(x.data)
    return size + (x._mask.nbytes if x._mask.shape else 0), held


@_held.register("torch.Tensor")
def _(x: Any) -> tuple[int, Sequence[Collection[Any]]]:
    return x.element_size() * x.nelement(), ()


@_held.register("pandas.DataFrame")
def _(x: Any) -> tuple[int, Sequence[Collection[Any]]]:
    size, held = _column(x.index)
    for i, dtype in enumerate(x.dtypes):  # there can be 20,000, and taking one out is slow
        if getattr(dtype, "hasobject", True) is False:
            size += len(x) * dtype.itemsize
        else:
            own, objects = _column(x.iloc[:, i], index=False)
            size, held = size + own, [*held, *objects]
    return size, held


@_held.register("pandas.Series", "pandas.Index")
def _column(x: Any, **options: Any) -> tuple[int, Sequence[Collection[Any]]]:
    objects = x.dtype == "object" and not hasattr(x, "levels")  # a MultiIndex makes its tuples when asked
    python = objects or getattr(x.dtype, "storage", "") == "python"
    return int(x.memory_usage(**options)), (x.array,) if python else ()


@_held.register("polars.DataFrame", "polars.Series")
def _(x: Any) -> tuple[int, Sequence[Collection[Any]]]:
    return int(x.estimated_size()), ()


@_held.register("anndata.AnnData")
def _(x: Any) -> tuple[int, Sequence[Collection[Any]]] | None:
    parts = parts_of(x)
    return (0, (list(parts.values()),)) if parts else None


def parts_of(x: Any) -> dict[str, Any]:
    """The tables and matrices of an AnnData object. None for a view: it would copy them."""
    if getattr(x, "is_view", False):
        return {}
    # From anndata 0.14 on, `layers[None]` is X.
    parts = {"X": x.X, "obs": x.obs, "var": x.var, "raw": getattr(getattr(x, "raw", None), "X", None)}
    for name in ("layers", "obsm", "varm", "obsp", "varp", "uns"):
        parts |= {f"{name} {key}": part for key, part in getattr(x, name, {}).items() if key is not None}
    return {name: part for name, part in parts.items() if part is not None}


def size_text(n: int | None) -> str:
    """A size for people: 812 B, about 3.4 MB when it is an estimate, or "" when it is not known."""
    if n is None:
        return ""
    size, units = float(n), ["B", "KB", "MB", "GB", "TB"]
    while size >= 1000 and len(units) > 1:
        size /= 1000
        del units[0]
    about = "about " if isinstance(n, About) else ""
    return about + (f"{size:.0f} {units[0]}" if units[0] == "B" or size >= 10 else f"{size:.1f} {units[0]}")


# ---------------------------------------------------------------- describe


@typed
def describe(obj: Any, /, *, budget: int = 150) -> str:
    """Describe an object in a few lines: class, shape, size, columns, keys or fields, and typical values.

    It never changes the object, imports nothing, and does not compute over all of a large one: ranges that start
    with "about" come from a sample. Add a describer for your own class with `pyptr.describer`; it returns text
    whose first lines matter most, and is cut to the budget.

    Args:
        obj: Any object.
        budget: Tokens, about.

    Returns:
        The description.

    Examples:
        >>> pyptr.describe([3, 1, 2])
        'list of 3: 1 to 3, median 2\\n[3, 1, 2]'
    """
    cls = type(obj)
    head = f"{cls.__module__}.{cls.__qualname__}".removeprefix("builtins.").removeprefix("__main__.")
    if cls.__module__.partition(".")[0] in sys.stdlib_module_names:
        shown = _short(obj)
        return shown if head.rpartition(".")[2] in shown else f"{head}: {shown}"
    fields = fields_of(obj)
    lines = [_header(obj, head)]
    if isinstance(fields, dict) and fields:
        told = (f"  {k}: {_brief(v)}" for k, v in fields.items() if k[:1] != "_" or not _is_empty(v))
        lines += itertools.islice(told, 30)
    methods = [name for name in dir(cls) if name[:1] != "_" and callable(inspect.getattr_static(cls, name, None))]
    if methods:
        lines.append("  methods: " + ", ".join(methods[:30]))
    return "\n".join(lines)


def _is_empty(x: Any) -> bool:
    """None or an empty container. A torch module has a dozen of them for hooks, before its layers."""
    return x is None or (isinstance(x, dict | list | set) and not x)


_plain = describe.__wrapped__
_register = describe.register


def named(name: str, x: object, *, budget: int) -> str:
    """An object described beside its name. A text whose name looks like a secret stays hidden."""
    return f"{name}: {'[a secret]' if secret_text(name, x) else describe(x, budget=budget)}"


def describer[F: Callable[..., Any]](*classes: type | str) -> Callable[[F], F]:
    """Register a describer for classes, given themselves or as "package.Class".

    The describer takes the object, and `budget` if it wants to fit the text itself. One that fails is replaced by
    the general description.

    Args:
        *classes: Classes, or names such as "pandas.DataFrame", which import nothing. Subclasses are included.

    Returns:
        A decorator for the describer. It gives the function back as it is.

    Examples:
        >>> class Plate:
        ...     wells = 96
        >>> @pyptr.describer(Plate)
        ... def plate(x):
        ...     return f"a plate of {x.wells} wells"
        >>> pyptr.describe(Plate())
        'a plate of 96 wells'
    """

    def add(function: F) -> F:
        _register(*classes)(_fitted(function))
        return function

    return add


def _fitted(function: Callable[..., Any]) -> Callable[..., str]:
    """A describer that keeps to its budget and does not fail."""
    wants_budget = "budget" in signature(function).parameters

    def run(x: Any, *, budget: int = 150) -> str:
        for each, options in ((function, {"budget": budget} if wants_budget else {}), (_plain, {})):
            try:
                text = str(each(x, **options))
            except Exception as error:
                failed = error
                continue
            return _fit(redact(text.encode("utf-8", "backslashreplace").decode()).split("\n"), budget)
        return f"{type(x).__name__} (it cannot be described: {type(failed).__name__})"

    return run


describe.register = describer  # type: ignore[method-assign]
_register(object)(_fitted(_plain))
# their text loads nothing: registered, so inside a container they show it though they are collections (`_Repr.repr_instance`)
_register("pydantic.BaseModel", "sklearn.BaseEstimator", "sqlalchemy.BaseRow", "requests.Response")(_fitted(_plain))
_register("cupy.ndarray", "jaxlib.ArrayImpl", "numpy.dtype", "bs4.Tag")(_fitted(_plain))


def _fit(lines: Sequence[str], budget: int) -> str:
    """The first lines that fit, and how many do not."""
    kept: list[str] = []
    left = budget
    for line in lines:
        cost = tokens(line) + 1
        if cost > left and kept:
            more = len(lines) - len(kept)
            return "\n".join([*kept, f"... {more} more line{'s' * (more != 1)}"])
        if cost > left:  # the header alone is too long
            line = line[: max(20, len(line) * left // cost)] + " ..."
        kept.append(line)
        left -= cost
    return "\n".join(kept)


def _list(items: Iterable[str], n: int, budget: int) -> str:
    """ "a, b, c" within a budget, then how many of the n items are left out."""
    kept: list[str] = []
    left = budget
    for item in items:
        left -= tokens(item) + 2
        if left < 0 and kept:
            break
        kept.append(item)
    return ", ".join(kept) + (f" and {n - len(kept):,} more" if n > len(kept) else "")


def fields_of(x: Any) -> dict[str, Any] | None:
    """The attributes stored in an object, or None. No property is computed."""
    try:
        return object.__getattribute__(x, "__dict__")
    except AttributeError:
        fields = {}
        for cls in type(x).__mro__:
            for name, slot in vars(cls).items():
                if isinstance(slot, MemberDescriptorType):
                    with contextlib.suppress(AttributeError):  # not set
                        fields[name] = slot.__get__(x)
        return fields or None


class InOrder(reprlib.Repr):
    """Dicts in their own order, where reprlib sorts them. Of a large set some items, sorted: all would take seconds."""

    def repr_dict(self, x: dict[Any, Any], level: int) -> str:
        if not x or level <= 0:
            return f"{{{self.fillvalue}}}" if x else "{}"
        some = itertools.islice(x.items(), self.maxdict)
        pieces = [f"{self.repr1(k, level - 1)}: {self.repr1(v, level - 1)}" for k, v in some]
        return "{" + ", ".join(pieces + [self.fillvalue] * (len(x) > self.maxdict)) + "}"

    def repr_set(self, x: Any, level: int) -> str:
        return super().repr_set(x if len(x) <= 1000 else {*itertools.islice(x, 1001)}, level)

    def repr_frozenset(self, x: Any, level: int) -> str:
        return super().repr_frozenset(x if len(x) <= 1000 else frozenset(itertools.islice(x, 1001)), level)


class _Repr(InOrder):
    def repr_str(self, x: str, level: int) -> str:
        """Secrets go before the middle does: half a key is no longer recognized."""
        n = self.maxstring  # of the text with its quotes and escapes, so that a shorter one can be cut too
        return super().repr_str(_start(x, n) + _end(x, n) if len(x) > n else redact(x), level)

    def _view(self, x: Any, level: int) -> str:
        """The first keys, values or items of a dict: all would take seconds."""
        return f"{type(x).__name__}({self.repr_list([*itertools.islice(x, self.maxlist + 1)], level)})"

    repr_dict_keys = repr_dict_values = repr_dict_items = _view

    def repr_instance(self, x: Any, level: int) -> str:
        """The same for the text an object gives. Of bytes only the ends are turned into text.

        A collection of a package without a describer gives none, nor does lazy data: making it can run a query.
        """
        cls = type(x)
        own = [vars(c) for c in cls.__mro__ if c.__module__.partition(".")[0] not in sys.stdlib_module_names]
        if describe.find(cls) in (describe.find(object), _lazy) and any("__iter__" in c or "__len__" in c for c in own):
            return f"<{cls.__name__}>"
        for kind in (list, tuple, set, frozenset, deque, dict):
            if cls.__repr__ is kind.__repr__:  # a subclass is cut like its base, before its items give their text
                cut: str = getattr(self, f"repr_{kind.__name__}")(x, level)
                return cut
        n = self.maxother
        text = _whole.repr_instance(x[:n] + x[-n:] if isinstance(x, bytes) and len(x) > 2 * n else x, level)
        return text if len(text) <= n else f"{_start(text, n // 2 - 2)}...{_end(text, n // 2 - 1)}"


def _start(x: Any, n: int) -> Any:
    """About the first n characters, without a part of a secret."""
    return redact(x[: n + _MARGIN])[:n] if isinstance(x, str) else x[:n]


def _end(x: Any, n: int) -> Any:
    return redact(x[-n - _MARGIN :])[-n:] if isinstance(x, str) else x[-n:]


_whole = reprlib.Repr(maxother=sys.maxsize)
_repr = _Repr()
_repr.maxstring = _repr.maxother = _repr.maxlong = 60
_repr.maxlist = _repr.maxtuple = _repr.maxset = _repr.maxfrozenset = _repr.maxdeque = _repr.maxdict = 6
_repr.maxlevel = 3


def _short(x: Any) -> str:
    return " ".join(_repr.repr(x).split())


def _header(x: Any, name: str | None = None) -> str:
    """ "DataFrame 10 x 3, 1.2 KB"."""
    size = size_text(nbytes(x))
    return f"{name or type(x).__name__} {shape_of(x)}".rstrip() + (f", {size}" if size else "")


def _brief(x: Any) -> str:
    """One value in one line."""
    if x is None or isinstance(x, bool | int | float | complex | str | bytes):
        return _short(x)
    if isinstance(x, date | timedelta | PurePath):
        return str(x)
    if isinstance(x, Enum):
        return f"{type(x).__name__}.{x.name}"
    shape = shape_of(x)
    if isinstance(x, dict):
        return f"dict of {shape}: {_list(map(_short, itertools.islice(x, 8)), len(x), 40)}" if x else "{}"
    if isinstance(x, list | tuple | set | frozenset | deque):
        text = _short(x)
        return text if len(text) <= 60 else f"{type(x).__name__} of {shape}: {_types(sample(x))}"
    if isinstance(x, type | FunctionType | BuiltinFunctionType | ModuleType):
        return f"{'class' if isinstance(x, type) else type(x).__name__} {getattr(x, '__name__', '')}"
    return f"{type(x).__name__} {shape}".rstrip()


def _types(values: Iterable[Any]) -> str:
    return ", ".join(name for name, _ in Counter(type(v).__name__ for v in values).most_common(3))


# ---------------------------------------------------------------- statistics


def _missing(v: Any) -> bool:
    return v is None or (isinstance(v, float) and v != v) or type(v).__name__ in ("NAType", "NaTType")


def _number(v: Any) -> str:
    return f"{v:.4g}" if isinstance(v, float) or abs(v) >= 10**15 else str(v)


def _share(part: int, whole: int) -> str:
    """A share in percent. 0% and 100% are said only when they are exact."""
    percent = round(100 * part / whole)
    return f"{min(99, max(1, percent)) if 0 < part < whole else percent}%"


def _stats(values: list[Any], n: int) -> str:
    """What the values look like: range and median, distinct strings, share of True. From a sample of n values: about."""
    there = [v for v in values if not _missing(v)]
    about = "about " if n > len(values) else ""
    missing = len(values) - len(there)
    gaps = f", {about}{_share(missing, len(values))} missing" if missing else ""
    if not there:
        return ("about 100% missing" if about else "all missing") if values else "empty"
    if all(isinstance(v, bool) for v in there):
        return f"{about}{_share(sum(there), len(there))} True{gaps}"
    if all(isinstance(v, int | float) for v in there):
        there.sort()
        low, high = there[(len(there) - 1) // 2], there[len(there) // 2]
        median = low if low == high else (low + high) / 2
        return f"{about}{_number(there[0])} to {_number(there[-1])}, median {_number(median)}{gaps}"
    if all(isinstance(v, str) for v in there):
        counts = Counter(there)
        shown = ", ".join(_short(v) for v, _ in counts.most_common(3))
        if len(counts) <= 3 and not about:
            return shown + gaps
        return f"{'at least ' if about else ''}{len(counts):,} distinct, such as {shown}{gaps}"
    if all(hasattr(type(v), "isoformat") for v in there):
        try:
            low, high = (str(v).removesuffix(" 00:00:00") for v in (min(there), max(there)))
            return f"{about}{low} to {high}{gaps}"
        except TypeError:  # with and without a time zone
            pass
    return _types(there) + gaps


# ---------------------------------------------------------------- describers


@describe.register(str, bytes, bytearray)
def _(x: Any, budget: int) -> str:
    kind = type(x).__name__
    if len(x) <= 2 * budget:
        return f"{kind} of {len(x):,}: {x!r}"
    unit = "characters" if isinstance(x, str) else "bytes"
    breaks = x.count("\n") if isinstance(x, str) and len(x) < 10_000_000 else 0
    return f"{kind} of {len(x):,} {unit}{f', {breaks + 1:,} lines' if breaks else ''}\nstart: {_start(x, budget)!r}\nend: {_end(x, budget // 2)!r}"


@describe.register(list, tuple, set, frozenset, deque)
def _(x: Any) -> str:
    if not x:
        return f"empty {type(x).__name__}"
    if hasattr(x, "_fields"):  # a named tuple
        return "\n".join([type(x).__name__, *(f"  {k}: {_brief(v)}" for k, v in zip(x._fields, x, strict=False))])
    values = sample(x, SAMPLE)
    lines = [f"{type(x).__name__} of {len(x):,}: {_stats(values, len(x))}"]
    if all(isinstance(v, dict | list | tuple) or shape_of(v) for v in values) and not isinstance(values[0], str):
        lines += [f"  [{i}]: {_brief(v)}" for i, v in enumerate(itertools.islice(x, 5))]
    else:
        lines.append(_short(x))
    return "\n".join(lines)


@describe.register(dict)
def _(x: Any, budget: int) -> str:
    if not x:
        return f"empty {type(x).__name__}"
    lines: list[str] = []
    for depth in (1, 2, 3, 4):  # the deepest levels that fit
        entries = itertools.islice(_entries(x, depth, 50), max(50, budget))  # more do not fit
        deeper = [f"{type(x).__name__} of {len(x):,}", *entries]
        if lines and (deeper == lines or sum(map(tokens, deeper)) + len(deeper) > budget):
            break
        lines = deeper
    return "\n".join(lines + ["  ..."] * (len(x) > 50))


def _entries(x: dict[Any, Any], depth: int, most: int = 5) -> Iterator[str]:
    for key, value in itertools.islice(x.items(), most):
        yield f"  {_short(key)}: {_brief(value)}"
        if isinstance(value, dict) and depth > 1:
            yield from ("  " + line for line in _entries(value, depth - 1))


@describe.register(Enum, "numpy.generic", "pandas.Timestamp", "pandas.Timedelta", "pandas.Period")
@describe.register("pandas.Interval", "pandas.NaTType", "pandas.NAType")
def _(x: Any) -> str:
    return f"{type(x).__name__}: {_short(x)}"


@describe.register("numpy.ndarray")
def _(x: Any) -> str:
    lines = [f"{_header(x)}, {x.dtype}"]
    if x.dtype.names:
        lines.append(f"  fields: {_list((f'{n} {x.dtype[n]}' for n in x.dtype.names), len(x.dtype.names), 60)}")
    elif x.size:
        if x.ndim:
            lines.append("  " + _stats(_values(x.flat[:: _step(x.size)]), x.size))
        corner = x[(slice(3),) * (x.ndim - 1) + (slice(5),)] if x.ndim else x
        if x.ndim < 3:
            lines.append(("  " if corner.shape == x.shape else "  corner: ") + _short_array(_values(corner)))
    return "\n".join(lines)


def _values(x: Any) -> Any:
    """The elements of a small array as Python values. Python has no nanoseconds."""
    return (x.astype(f"{x.dtype.kind}8[us]") if x.dtype.kind in "mM" else x).tolist()


def _short_array(x: Any) -> str:
    if isinstance(x, list):
        return f"[{', '.join(map(_short_array, x))}]"
    return _number(x) if isinstance(x, int | float) and not isinstance(x, bool) else _brief(x)


@describe.register("torch.Tensor")
def _(x: Any) -> str:
    grad = ", requires grad" if x.requires_grad else ""
    lines = [f"{_header(x)}, {str(x.dtype).removeprefix('torch.')} on {x.device}{grad}"]
    if x.nelement() and x.device.type == "cpu" and x.is_contiguous():
        lines.append("  " + _stats(x.detach().reshape(-1)[:: _step(x.nelement())].tolist(), x.nelement()))
    return "\n".join(lines)


@describe.register("pandas.DataFrame")
def _(x: Any, budget: int) -> str:
    part = x.iloc[:: _step(len(x))]
    columns = ((str(c), dtype, lambda i=i: part.iloc[:, i].tolist()) for i, (c, dtype) in enumerate(x.dtypes.items()))
    return _table(x, columns, lambda: x.iloc[:3, :12].to_string(), budget, _index(x.index))


def _index(x: Any) -> str:
    """What the index of a pandas object holds, or "" when it only counts the rows."""
    if type(x).__name__ == "RangeIndex":
        return ""
    if len(x.names) > 1:
        return f"index: levels {', '.join(map(str, x.names))}"
    return f"index: {_name(x)}{_stats(_items(x), len(x))}"


@describe.register("polars.DataFrame")
def _(x: Any, budget: int) -> str:
    columns = ((c, dtype, lambda c=c: _items(x[c])) for c, dtype in x.schema.items())
    return _table(x, columns, lambda: _rows(x[:3, :12].rows()), budget)


@describe.register("pyarrow.Table")
def _(x: Any, budget: int) -> str:
    # One column at a time: taking rows would read them all.
    columns = ((field.name, field.type, lambda i=i: _items(x.column(i))) for i, field in enumerate(x.schema))
    return _table(x, columns, lambda: _rows(zip(*(_items(c[:3]) for c in x.columns[:12]), strict=True)), budget)


def _table(
    x: Any,
    columns: Iterable[tuple[str, Any, Callable[[], list[Any]]]],
    head: Callable[[], str],
    budget: int,
    index: str = "",
) -> str:
    """A table: a line with statistics for each column if they fit, else only names and types."""
    rows, n = x.shape
    lines = [_header(x), *([index] if index else [])]
    left = budget - sum(map(tokens, lines)) - 5
    columns = list(columns)
    if 12 * n <= left and n and rows:
        full = "\n".join(f"  {name} {dtype}: {_stats(values(), rows)}" for name, dtype, values in columns)
        spare = left - tokens(full) - n
        if spare >= 0:
            shown = head()
            return "\n".join([*lines, full, *([shown] if tokens(shown) + 5 <= spare else [])])
    if n:
        lines.append("columns: " + _list((f"{name} {dtype}" for name, dtype, _ in columns), n, left - 5))
    return "\n".join(lines)


def _rows(rows: Iterable[Sequence[Any]]) -> str:
    return "\n".join(f"  {_short(tuple(row))}" for row in rows)


def _name(x: Any) -> str:
    return f"{x.name} " if getattr(x, "name", None) is not None else ""


def _items(x: Any) -> list[Any]:
    """Evenly spaced values of a column of any library, as Python values."""
    step = _step(len(x))
    if type(x).__module__.startswith("pyarrow"):
        return x.take(list(range(0, len(x), step))).to_pylist() if step > 1 else x.to_pylist()
    return getattr(x, "iloc", x)[::step].to_list()


@describe.register(*_COLUMNS)
def _(x: Any) -> str:
    dtype = getattr(x, "dtype", None) or getattr(x, "type", "")
    lines = [f"{_header(x)}, {_name(x)}{dtype}", "  " + _stats(_items(x), len(x))]
    if hasattr(x, "iloc") and (index := _index(x.index)):  # a pandas Series
        lines.append(f"  {index}")
    if len(x):
        lines.append("  first: " + _short(tuple(_items(x[:5]))))
    return "\n".join(lines)


@describe.register(*_SPARSE)
def _(x: Any) -> str:
    lines = [f"{_header(x)}, {x.dtype}, {_stored(x)}"]
    values: Any = getattr(x, "data", None)
    if x.nnz and getattr(values, "ndim", 0) == 1 and not values.dtype.hasobject:
        lines.append("  stored: " + _stats(values[:: _step(len(values))].tolist(), len(values)))
    return "\n".join(lines)


def _stored(x: Any) -> str:
    cells = math.prod(x.shape)
    return f"{x.nnz:,} values stored" + (f" ({100 * x.nnz / cells:.2g}% of the cells)" if cells else "")


@_register("polars.LazyFrame", "pyarrow.Dataset", "pyarrow.RecordBatchReader")
@_register("duckdb.DuckDBPyRelation", "_duckdb.DuckDBPyRelation")
@_fitted
def _lazy(x: Any, budget: int) -> str:
    """Data that is not in memory: its rows are neither read nor counted."""
    if hasattr(x, "collect_schema"):
        found: list[tuple[str, Any]] | None = _within(5, lambda: list(x.collect_schema().items()))
        if found is None:
            return f"{type(x).__name__}: its columns cannot be read now, rows not counted"
        columns = found
    elif hasattr(x, "types"):
        columns = list(zip(x.columns, x.types, strict=True))
    else:
        columns = [(field.name, field.type) for field in x.schema]
    head = f"{type(x).__name__}: {len(columns):,} columns, rows not counted"
    shown = _list((f"{name} {dtype}" for name, dtype in columns), len(columns), budget - tokens(head) - 5)
    return f"{head}\ncolumns: {shown}"


def _within(seconds: float, read: Callable[[], Any]) -> Any:
    """What a function returns, or None when it fails or takes longer: a scan of remote files waits for their server."""
    found = []

    def run() -> None:
        with contextlib.suppress(Exception):
            found.append(read())

    # in this context, or agent code would run there unmarked
    thread = threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True)
    thread.start()
    thread.join(seconds)
    return found[0] if found else None


@describe.register("h5py.Dataset")
def _(x: Any) -> str:
    """Data in a file: no value is read."""
    chunks = f", chunks {' x '.join(map(str, x.chunks))}" if x and x.chunks else ""
    return f"{_brief(x)}" + (f", {x.dtype}{chunks}, in a file: its values are not read" if x else "")


@describe.register("h5py.Group")
def _(x: Any) -> str:
    kind = type(x).__name__
    if not x:
        return f"{kind} closed"
    lines = [f"{kind} {x.name}: {len(x):,} entries"]
    for key in itertools.islice(x, 30):
        try:
            entry = x[key]
            lines.append(f"  {key}: {_brief(entry)} {getattr(entry, 'dtype', '')}".rstrip())
        except (KeyError, OSError):
            lines.append(f"  {key}: a link that leads nowhere")
    return "\n".join(lines + ["  ..."] * (len(x) > 30))


_TABLES = {
    "sqlite3": "SELECT name, sql FROM sqlite_master",
    "sqlalchemy": "sqlalchemy.inspect(x).get_table_names()",
}


@describe.register("sqlite3.Connection", "duckdb.DuckDBPyConnection", "_duckdb.DuckDBPyConnection")
@describe.register("sqlalchemy.Engine", "sqlalchemy.Connection")
def _(x: Any) -> str:
    """No query is sent: the connection may be in the middle of one."""
    package = type(x).__module__.partition(".")[0]
    name = f"{package.lstrip('_')}.{type(x).__name__}"
    return f"{name}: a database. Its tables are not listed here: {_TABLES.get(package, 'SHOW ALL TABLES')}"


@describe.register("statsmodels.ResultsWrapper", "statsmodels.Results")
def _(x: Any) -> str:
    model, params = x.model, x.params.tolist()  # one column of them; other models get the general description
    names = list(getattr(model, "exog_names", None) or ())
    formula = getattr(model, "formula", None) or f"{model.endog_names} on {_list(names, len(names), 40)}"
    if hasattr(x.params, "index"):  # there can be more than the variables, such as a variance
        names = list(x.params.index)
    facts = {"n": "nobs", "R2": "rsquared", "adjusted R2": "rsquared_adj", "AIC": "aic"}
    found = ((label, getattr(x, name, None)) for label, name in facts.items())
    fit = ", ".join(f"{label} {_number(float(v))}" for label, v in found if isinstance(v, int | float))
    values = [_number(float(v)) for v in params]
    coefs = [f"{name} {v}" for name, v in zip(names, values, strict=True)] if len(names) == len(values) else values
    return f"{type(model).__name__} fit: {formula}\n  {fit}\n  coefficients: {_list(coefs, len(coefs), 80)}"


@describe.register("pyptr.Session")
def _(x: Any) -> str:
    lines = [repr(x)]
    if x.text:
        lines.append(f"  answer: {_start(x.text, 200)!r}")
    if names := list(x.objects):
        lines.append(f"  objects: {_list(names, len(names), 40)}")
    return "\n".join(lines)


@describe.register("xarray.Dataset", "xarray.DataArray")
def _(x: Any) -> str:
    lines = [f"{_header(x)}: " + ", ".join(f"{name} {n:,}" for name, n in x.sizes.items())]
    parts = {**x.coords, **getattr(x, "data_vars", {})}
    if hasattr(x, "dtype"):
        lines.append(f"  {_name(x)}{x.dtype}")
    lines += [f"  {'coord ' * (k in x.coords)}{k} ({', '.join(map(str, v.dims))}) {v.dtype}" for k, v in parts.items()]
    return "\n".join(lines + ([f"  attrs: {_brief(dict(x.attrs))}"] if x.attrs else []))


@describe.register("anndata.AnnData")
def _(x: Any) -> str:
    n_obs, n_vars = x.shape
    lines = [f"{_header(x)}: {n_obs:,} observations, {n_vars:,} variables"]
    if getattr(x, "is_view", False):
        lines[0] += ", a view"  # reading X would copy it
    else:
        kind = f"{type(x.X).__name__} {getattr(x.X, 'dtype', '')}".rstrip()
        lines.append(f"  X: {kind}{f', {_stored(x.X)}' if hasattr(x.X, 'nnz') else ''}")
    for part in ("obs", "var"):
        frame = getattr(x, part)
        lines.append(f"  {part}: {_list((f'{c} {t}' for c, t in frame.dtypes.items()), frame.shape[1], 60)}")
    for part in ("layers", "obsm", "varm", "obsp", "uns"):
        if keys := [key for key in getattr(x, part) if key is not None]:
            lines.append(f"  {part}: {_list(map(str, keys), len(keys), 40)}")
    return "\n".join(lines)


@describe.register("matplotlib.Figure")
def _(x: Any) -> str:
    width, height = x.get_size_inches()
    lines = [f"Figure {width:g} x {height:g} inches, {len(x.axes)} axes"]
    for i, ax in enumerate(x.axes):
        labels = (("title", ax.get_title()), ("x", ax.get_xlabel()), ("y", ax.get_ylabel()))
        named = "".join(f", {name} {text!r}" for name, text in labels if text)
        drawn = _types([*ax.lines, *ax.collections, *ax.patches, *ax.images])
        lines.append(f"  axes {i}{named}{f', draws {drawn}' if drawn else ''}")
    return "\n".join(lines)


@describe.register(ModuleType)
def _(x: Any, budget: int) -> str:
    fields = vars(x)
    version = fields.get("__version__")
    names = [n for n in fields.get("__all__") or fields if n[:1] != "_" and not isinstance(fields.get(n), ModuleType)]
    lines = [f"module {x.__name__}{f' {version}' if isinstance(version, str) else ''}", *_doc(x)]
    return "\n".join([*lines, f"  names: {_list(names, len(names), budget - 40)}"])


@describe.register(type)
def _(x: Any) -> str:
    bases = ", ".join(b.__name__ for b in x.__bases__ if b is not object)
    methods = [
        n for n, v in vars(x).items() if n[:1] != "_" and (callable(v) or isinstance(v, classmethod | staticmethod))
    ]
    lines = [f"class {x.__module__}.{x.__qualname__}{f'({bases})' if bases else ''}{_call(x)}", *_doc(x)]
    return "\n".join(lines + ([f"  methods: {', '.join(methods[:30])}"] if methods else []))


@describe.register(FunctionType, BuiltinFunctionType, MethodType)
def _(x: Any) -> str:
    lines = [f"function {x.__module__}.{x.__qualname__}{_call(x)}", *_doc(x)]
    with contextlib.suppress(OSError, TypeError):  # its source is not known
        source = inspect.getsource(x).rstrip().split("\n")
        lines += [f"  {len(source)} line{'s' * (len(source) != 1)}:", *source]
    return "\n".join(lines)


def _call(x: Any) -> str:
    try:
        return str(signature(x))
    except (TypeError, ValueError):
        return "(...)"


def _doc(x: Any) -> Iterator[str]:
    """The first line of the docstring."""
    if isinstance(doc := getattr(x, "__doc__", None), str) and doc.strip():
        yield "  " + doc.strip().split("\n")[0]
