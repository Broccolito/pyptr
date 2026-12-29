"""Short descriptions of objects for the model: what it is, its shape, its columns or keys, and what the values look like.

Describers are chosen by class name, so no package is imported. None of them computes over all of a large object:
statistics come from at most `SAMPLE` values, evenly spaced, and then say "about".
"""

from __future__ import annotations

import contextlib
import inspect
import itertools
import reprlib
import sys
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import date, timedelta
from enum import Enum
from pathlib import PurePath
from types import BuiltinFunctionType, FunctionType, MemberDescriptorType, MethodType, ModuleType
from typing import Any

from ._redact import redact
from ._text import tokens
from ._typed import typed

SAMPLE = 1000  # values looked at for statistics
_MARGIN = 4000  # characters beyond a cut that are searched for a secret
_PARTS = (0, 3, 5, 10, 100)  # items looked at for a size, from the innermost level out

_ARRAYS = ("numpy.ndarray", "torch.Tensor")
_FRAMES = ("pandas.DataFrame", "polars.DataFrame", "pyarrow.Table")
_COLUMNS = ("pandas.Series", "pandas.Index", "polars.Series", "pyarrow.ChunkedArray", "pyarrow.Array")

# ---------------------------------------------------------------- shape and size


@typed
def shape_of(x: Any) -> str:
    """The shape or length of an object in a few characters, or "" when it has none that is cheap to know."""
    return ""


@shape_of.register(str, bytes, bytearray, list, tuple, dict, set, frozenset, deque, *_COLUMNS)
def _(x: Any) -> str:
    return f"{len(x):,}"


@shape_of.register(*_ARRAYS, *_FRAMES, "anndata.AnnData", "xarray.DataArray")
def _(x: Any) -> str:
    return " x ".join(f"{n:,}" for n in x.shape) or "scalar"


@shape_of.register("xarray.Dataset")
def _(x: Any) -> str:
    return " x ".join(f"{n:,}" for n in x.sizes.values())


def nbytes(obj: Any) -> int | None:
    """The memory an object takes, in bytes, or None when it is not cheap to know.

    Exact for arrays and for columns of numbers. Containers and columns of Python objects are estimated from a few
    of their items. Memory shared with other objects is counted in full.

    Args:
        obj: Any object.

    Examples:
        >>> nbytes(b"")
        33
    """
    try:
        return _nbytes(obj, len(_PARTS) - 1)
    except Exception:  # an object may refuse anything
        return None


def _nbytes(x: Any, depth: int) -> int | None:
    cls = type(x)
    how = _measured.find(cls)
    if how is not _measured.__wrapped__:
        return how(x)
    if isinstance(x, str | bytes | bytearray | bool | int | float | complex | None):
        return sys.getsizeof(x)
    if isinstance(x, list | tuple | set | frozenset | deque):
        return sys.getsizeof(x) + _of_items(_some(x, _PARTS[depth]), len(x), depth)
    if isinstance(x, dict):
        first = list(itertools.islice(x.items(), _PARTS[depth]))
        return sys.getsizeof(x) + sum(_of_items(part, len(x), depth) for part in zip(*first, strict=True))
    if isinstance(x, type | FunctionType | BuiltinFunctionType | MethodType | ModuleType):
        return None
    if cls.__module__.partition(".")[0] not in sys.stdlib_module_names and isinstance(vars_ := _fields(x), dict):
        parts = [_nbytes(part, depth - 1) for part in vars_.values()] if depth else []
        return None if None in parts else sys.getsizeof(x) + sum(filter(None, parts))
    return None


def _of_items(items: Sequence[Any], n: int, depth: int) -> int:
    """The size of n items, estimated from some of them. The same object is counted once."""
    different = {id(item): item for item in items}
    if not different or not depth:
        return 0
    size = sum(_nbytes(item, depth - 1) or sys.getsizeof(item, 0) for item in different.values())
    return size * n // len(items) if len(different) > len(items) // 2 else size


def _some(x: Any, most: int = 100) -> list[Any]:
    """Some items: evenly spaced in a sequence, the first ones of a set."""
    if isinstance(x, list | tuple):
        return list(x[:: _step(len(x), most)])
    return list(itertools.islice(x, most))


def _step(n: int, most: int = SAMPLE) -> int:
    return max(1, -(-n // max(1, most)))


@typed
def _measured(x: Any) -> int | None:
    """Sizes that packages know."""
    return None


@_measured.register("numpy.ndarray", "cupy.ndarray", "jaxlib.ArrayImpl", "xarray.Dataset", "xarray.DataArray")
@_measured.register("pyarrow.Table", "pyarrow.ChunkedArray", "pyarrow.Array")
def _(x: Any) -> int:
    size = int(x.nbytes)
    if getattr(x, "dtype", None) == "object":
        size += _of_items(x.flat[:: _step(x.size, 100)].tolist(), x.size, 2)
    return size


@_measured.register("torch.Tensor")
def _(x: Any) -> int:
    return x.element_size() * x.nelement()


@_measured.register("pandas.DataFrame")
def _(x: Any) -> int:
    size, rows = _column(x.index), len(x)
    for i, dtype in enumerate(x.dtypes):  # there can be 20,000, and taking one out is slow
        plain = getattr(dtype, "hasobject", True) is False
        size += rows * dtype.itemsize if plain else _column(x.iloc[:, i], index=False)
    return size


@_measured.register("pandas.Series", "pandas.Index")
def _column(x: Any, **options: Any) -> int:
    size = int(x.memory_usage(**options))
    objects = x.dtype == "object" and not hasattr(x, "levels")  # a MultiIndex makes its tuples when asked
    if objects or getattr(x.dtype, "storage", "") == "python":
        size += _of_items(getattr(x, "iloc", x)[:: _step(len(x), 100)].tolist(), len(x), 2)
    return size


@_measured.register("polars.DataFrame", "polars.Series")
def _(x: Any) -> int:
    return int(x.estimated_size())


@_measured.register("anndata.AnnData")
def _(x: Any) -> int:
    matrix = x.X
    parts = [matrix] if hasattr(matrix, "nbytes") else [getattr(matrix, n, None) for n in ("data", "indices", "indptr")]
    return sum(getattr(part, "nbytes", 0) for part in parts) + (nbytes(x.obs) or 0) + (nbytes(x.var) or 0)


def size_text(n: int | None) -> str:
    """A size for people: 812 B, 3.4 MB, or "" when it is not known."""
    if n is None:
        return ""
    size, units = float(n), ["B", "KB", "MB", "GB", "TB"]
    while size >= 1000 and len(units) > 1:
        size /= 1000
        del units[0]
    return f"{size:.0f} {units[0]}" if units[0] == "B" or size >= 10 else f"{size:.1f} {units[0]}"


# ---------------------------------------------------------------- describe


@typed
def describe(obj: Any, *, budget: int = 150) -> str:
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
        >>> describe([3, 1, 2])
        'list of 3: 1 to 3, median 2\\n[3, 1, 2]'
    """
    cls = type(obj)
    head = f"{cls.__module__}.{cls.__qualname__}".removeprefix("builtins.").removeprefix("__main__.")
    if cls.__module__.partition(".")[0] in sys.stdlib_module_names:
        shown = _short(obj)
        return shown if head.rpartition(".")[2] in shown else f"{head}: {shown}"
    fields = _fields(obj)
    lines = [_header(obj, head)]
    if isinstance(fields, dict) and fields:
        lines += [f"  {name}: {_brief(value)}" for name, value in itertools.islice(fields.items(), 30)]
    methods = [name for name in dir(cls) if name[:1] != "_" and callable(inspect.getattr_static(cls, name, None))]
    if methods:
        lines.append("  methods: " + ", ".join(methods[:30]))
    return "\n".join(lines)


_plain = describe.__wrapped__
_register = describe.register


def _registered(*classes: type | str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a describer for classes, given themselves or as "package.Class".

    The describer takes the object, and `budget` if it wants to fit the text itself. One that fails is replaced by
    the general description.
    """

    def add(function: Callable[..., Any]) -> Callable[..., Any]:
        _register(*classes)(_fitted(function))
        return function

    return add


def _fitted(function: Callable[..., Any]) -> Callable[..., str]:
    """A describer that keeps to its budget and does not fail."""
    wants_budget = "budget" in inspect.signature(function).parameters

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


describe.register = _registered
_register(object)(_fitted(_plain))


def _fit(lines: Sequence[str], budget: int) -> str:
    """The first lines that fit, and how many do not."""
    kept: list[str] = []
    left = budget
    for line in lines:
        cost = tokens(line) + 1
        if cost > left and kept:
            return "\n".join([*kept, f"... {len(lines) - len(kept)} more lines"])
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


def _fields(x: Any) -> Any:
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


class _Repr(reprlib.Repr):
    def repr_str(self, x: str, level: int) -> str:
        """Secrets go before the middle does: half a key is no longer recognised."""
        if len(x) > self.maxstring:
            x = _start(x, self.maxstring) + _end(x, self.maxstring)
        return super().repr_str(x, level)


def _start(x: Any, n: int) -> Any:
    """About the first n characters, without a part of a secret."""
    return redact(x[: n + _MARGIN])[:n] if isinstance(x, str) else x[:n]


def _end(x: Any, n: int) -> Any:
    return redact(x[-n - _MARGIN :])[-n:] if isinstance(x, str) else x[-n:]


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
        return text if len(text) <= 60 else f"{type(x).__name__} of {shape}: {_types(_some(x))}"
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


def _stats(values: list[Any], n: int | None = None) -> str:
    """What the values look like: range and median, distinct strings, share of True. From a sample of n values: about."""
    there = [v for v in values if not _missing(v)]
    about = "about " if n is not None and n > len(values) else ""
    missing = len(values) - len(there)
    gaps = f", {about}{max(1, round(100 * missing / len(values)))}% missing" if missing else ""
    if not there:
        return "all missing" if values else "empty"
    if all(isinstance(v, bool) for v in there):
        return f"{about}{round(100 * sum(there) / len(there))}% True{gaps}"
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
    if all(hasattr(v, "isoformat") for v in there):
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
    values = _some(x, SAMPLE)
    lines = [f"{type(x).__name__} of {len(x):,}: {_stats(values, len(x))}"]
    if all(isinstance(v, dict | list | tuple) or shape_of(v) for v in values) and not isinstance(values[0], str):
        lines += [f"  [{i}]: {_brief(v)}" for i, v in enumerate(itertools.islice(x, 5))]
    else:
        lines.append(_short(x))
    return "\n".join(lines)


@describe.register(dict)
def _(x: Any) -> str:
    if not x:
        return f"empty {type(x).__name__}"
    lines = [f"{type(x).__name__} of {len(x):,}"]
    for key, value in itertools.islice(x.items(), 50):
        lines.append(f"  {_short(key)}: {_brief(value)}")
        if isinstance(value, dict):
            lines += [f"    {_short(k)}: {_brief(v)}" for k, v in itertools.islice(value.items(), 5)]
    return "\n".join(lines + ["  ..."] * (len(x) > 50))


@describe.register(Enum, "numpy.generic")
@describe.register(
    *(f"pandas.{name}" for name in ("Timestamp", "Timedelta", "Period", "Interval", "NaTType", "NAType"))
)
def _(x: Any) -> str:
    return f"{type(x).__name__}: {_short(x)}"


@describe.register("numpy.ndarray")
def _(x: Any) -> str:
    lines = [f"{_header(x)}, {x.dtype}"]
    if x.dtype.names:
        lines.append(f"  fields: {_list((f'{n} {x.dtype[n]}' for n in x.dtype.names), len(x.dtype.names), 60)}")
    elif x.size:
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
    index = (
        "" if type(x.index).__name__ == "RangeIndex" else f"index: {_name(x.index)}{_stats(_items(x.index), len(x))}"
    )
    return _table(x, columns, x.shape, index, lambda: x.iloc[:3, :12].to_string(), budget)


@describe.register("polars.DataFrame")
def _(x: Any, budget: int) -> str:
    columns = ((c, dtype, lambda c=c: _items(x[c])) for c, dtype in x.schema.items())
    return _table(x, columns, x.shape, "", lambda: _rows(x[:3, :12].rows()), budget)


@describe.register("pyarrow.Table")
def _(x: Any, budget: int) -> str:
    columns = (
        (field.name, field.type, lambda i=i: _items(x.column(i))) for i, field in enumerate(x.schema)
    )  # one column at a time: taking rows would read them all
    return _table(
        x, columns, x.shape, "", lambda: _rows(zip(*(_items(c[:3]) for c in x.columns[:12]), strict=True)), budget
    )


def _table(
    x: Any,
    columns: Iterable[tuple[str, Any, Callable[[], list[Any]]]],
    shape: tuple[int, int],
    index: str,
    head: Callable[[], str],
    budget: int,
) -> str:
    """A table: a line with statistics for each column if they fit, else only names and types."""
    rows, n = shape
    lines = [_header(x), *([index] if index else [])]
    left = budget - sum(map(tokens, lines)) - 5
    columns = list(columns)
    if 12 * n <= left and n and rows:
        full = [f"  {name} {dtype}: {_stats(values(), rows)}" for name, dtype, values in columns]
        if tokens("\n".join(full)) + n <= left:
            lines += full
            left -= tokens("\n".join(full)) + n
            shown = head()
            return "\n".join([*lines, shown]) if tokens(shown) + 5 <= left else "\n".join(lines)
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
    if len(x):
        lines.append("  first: " + _short(tuple(_items(x[:5]))))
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
    lines = [f"{_header(x)}: {n_obs:,} observations, {n_vars:,} variables", f"  X: {_kind(x.X)}"]
    for part in ("obs", "var"):
        frame = getattr(x, part)
        lines.append(f"  {part}: {_list((f'{c} {t}' for c, t in frame.dtypes.items()), frame.shape[1], 60)}")
    for part in ("layers", "obsm", "varm", "obsp", "uns"):
        if keys := list(getattr(x, part).keys()):
            lines.append(f"  {part}: {_list(map(str, keys), len(keys), 40)}")
    return "\n".join(lines)


def _kind(x: Any) -> str:
    return f"{type(x).__name__} {getattr(x, 'dtype', '')}".rstrip()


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
    if hasattr(x, "__code__"):
        try:
            source = inspect.getsource(x).rstrip().split("\n")
        except (OSError, TypeError):
            return "\n".join(lines)
        lines += [f"  {len(source)} lines:", *source]
    return "\n".join(lines)


def _call(x: Any) -> str:
    try:
        return str(inspect.signature(x))
    except (TypeError, ValueError):
        return "(...)"


def _doc(x: Any) -> Iterator[str]:
    """The first line of the docstring."""
    if isinstance(doc := getattr(x, "__doc__", None), str) and doc.strip():
        yield "  " + doc.strip().split("\n")[0]
