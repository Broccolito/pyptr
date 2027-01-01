"""Undo of what a call did: names, objects changed in place, and files.

A checkpoint holds the old bindings of the namespace, the old content of the objects the code can change, and a
journal with the old content of each file, kept before its first change. What cannot be put back is named.
"""

from __future__ import annotations

import ast
import builtins
import collections
import collections.abc
import errno
import filecmp
import itertools
import json
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import threading
import time
import types
import weakref
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import astuple, dataclass, field
from glob import iglob
from operator import is_, ne
from pathlib import Path
from typing import Any, NamedTuple

from . import _config, _gate, _lane, _workspace
from ._describe import nbytes
from ._errors import PyptrError
from ._gate import MISSING, Folders, Guard, Reading, Rules, is_inside, parse, read_code, real_path, secret_file, trusted
from ._redact import redact
from ._typed import typed
from ._types import Changes

CONFLICT_TEXT = "conflict: changed after the checkpoint (kept current)"
FORCE_TEXT = "rewind(force=True) puts it back too"
OUTSIDE_TEXT = "outside the project, and nobody confirmed it"
UNLESS_TEXT = ", unless it was changed between the calls"
SAMPLED_TEXT = "too large to compare in full: a change made to it in place after the call may not be noticed"
EARLIER_TEXT = "an earlier Python process held it"
UNSEEN_TEXT = "undo did not foresee the change"
APPEARED_TEXT = "it appeared while a command or compiled code ran, which may not have made it"
INSIDE_TEXT = "Python's working folder is in it"
WIDE_TEXT = "a command that only names a folder with the whole project ran, and somebody else may have changed it"
SINCE_TEXT = "back under its old name, but with a change made since that undo has no copy for"
KEPT_TEXT = "kept: it may hold files that are gone and that undo cannot put back; look into it before you delete it"

# ---------------------------------------------------------------- objects


class How(NamedTuple):
    """How the content of one type is saved and put back into the same object."""

    copy: Callable[[Any], Any]
    put: Callable[[Any, Any], None]
    same: Callable[[Any, Any], bool]  # whether an object still has this content
    parts: Callable[[Any], Iterable[Any]] = lambda content: ()  # the objects in a content
    size: Callable[[Any], int] = lambda x: 4000 + 64 * len(x)  # bytes to copy, or what takes as long
    mark: Callable[[Any], Any] | None = None  # a small stand-in for the content; None: a copy
    cells: Callable[[Any], list[Any]] = lambda content: []  # objects in cells, left out when they pass the limit
    kept: Callable[[Any, Any], bool] | None = None  # `same` after the call, where not only a person changes it


def _same_items(x: Any, old: Any) -> bool:
    return len(x) == len(old) and all(map(is_, x, old))


def _plain(x: Any) -> dict[Any, Any]:
    """The items as they are stored, also where a subclass shows others."""
    return dict(x) if isinstance(x, collections.OrderedDict) else dict(dict.items(x))


def _same_dict(x: Any, old: Any) -> bool:
    x = _plain(x)
    return _same_items(x, old) and _same_items(x.values(), old.values())


def _put_list(x: Any, old: Any) -> None:
    x.clear()
    x.extend(old)


def _put_dict(x: Any, old: Any) -> None:
    base = collections.OrderedDict if isinstance(x, collections.OrderedDict) else dict
    base.clear(x)
    base.update(x, old)


def _put_set(x: Any, old: Any) -> None:
    x.clear()
    x.update(old)


def _slots(cls: type) -> list[str]:
    """The names of the slots as they are stored, `_Class__name` for a private one."""
    made = [vars(c) for c in cls.__mro__ if "__slots__" in vars(c)]
    return [name for c in made for name, x in c.items() if isinstance(x, types.MemberDescriptorType)]


def _fields(x: Any) -> dict[str, Any]:
    return dict(getattr(x, "__dict__", {})) | {s: getattr(x, s) for s in _slots(type(x)) if hasattr(x, s)}


def _put_fields(x: Any, old: dict[str, Any]) -> None:
    for name in _fields(x).keys() - old.keys():
        object.__delattr__(x, name)
    slots = _slots(type(x))
    for name, value in old.items():
        if name in slots:
            object.__setattr__(x, name, value)  # also where the class is frozen
        else:
            vars(x)[name] = value


def _put_class(x: Any, old: dict[str, Any]) -> None:
    for name in _own(x).keys() - old.keys():
        delattr(x, name)
    for name, value in old.items():
        if vars(x).get(name, MISSING) is not value:
            setattr(x, name, value)


def _own(x: type) -> dict[str, Any]:
    """What a class defines, without the names that Python adds by itself."""
    return {name: value for name, value in vars(x).items() if not name.startswith("__")}


def _cells(x: Any) -> list[Any]:
    """Of an array of objects, those that can change in place."""
    if x.dtype != "object":
        return []
    x = sys.modules["numpy"].asarray(x)  # of a masked array, also what is masked
    kinds = {kind for kind in set(map(type, x.flat)) if _how.find(kind) is not _never}
    return [y for y in x.flat if type(y) in kinds] if kinds else []


def _array(x: Any) -> How | None:
    numpy: Any = sys.modules["numpy"]

    def mark(a: Any) -> Any:
        flat = numpy.ascontiguousarray(a).reshape(-1)
        if a.dtype.kind == "T":  # strings of any length are not in the array itself
            content = repr(flat.tolist()).encode(errors="surrogatepass")
        else:  # the bytes of an array of objects are their addresses
            content = flat.tobytes() if a.dtype.hasobject else flat.view(numpy.uint8)
        return a.shape, a.dtype.str, zlib.crc32(content)

    def put(a: Any, old: Any) -> None:
        if a.shape != old.shape:
            a.resize(old.shape, refcheck=False)
        numpy.asarray(a)[...] = old  # not the mask, which has its own copy

    def same(a: Any, old: Any) -> bool:
        return bool(mark(a) == mark(old))

    if not x.flags.writeable:
        return None
    return How(lambda a: a.copy(order="K"), put, same, size=lambda a: a.nbytes, mark=mark, cells=_cells)


def _pandas(x: Any) -> How:
    pandas: Any = sys.modules["pandas"]
    lazy = int(pandas.__version__.partition(".")[0]) >= 3 or pandas.options.mode.copy_on_write is True

    def others(fields: dict[str, Any]) -> dict[str, Any]:  # the name of a series, and what somebody added
        return {n: y for n, y in fields.items() if n not in ("_mgr", "_attrs", "_flags", "_item_cache", "_is_copy")}

    def same(x: Any, old: dict[str, Any]) -> bool:
        old_manager, manager = old["_mgr"], x._mgr
        if not (_same_dict(x.attrs, old["_attrs"]) and _same_dict(others(vars(x)), others(old))):
            return False
        if not all(a.is_(b) and a.names == b.names for a, b in zip(manager.axes, old_manager.axes, strict=True)):
            return False
        if not lazy:  # a copy may hold the same columns in fewer blocks
            return bool(manager.equals(old_manager))
        return [id(b.refs) for b in manager.blocks] == [id(b.refs) for b in old_manager.blocks]

    return How(
        lambda x: vars(x) | vars(x.copy(deep=not lazy)) | {"_attrs": dict(x.attrs)},
        _put_fields,
        same,
        lambda content: content["_attrs"].values(),
        _bytes,
        cells=lambda content: [y for block in content["_mgr"].blocks for y in _cells(block.values)],
    )


def _polars(x: Any) -> How:
    def same(x: Any, old: dict[str, Any]) -> bool:
        return bool(x.equals(x._from_pydf(old["_df"]) if "_df" in old else x._from_pyseries(old["_s"])))

    return How(lambda x: dict(vars(x.clone())), _put_fields, same, size=_bytes)


def _tensor(x: Any) -> How | str:
    torch: Any = sys.modules["torch"]
    if x.layout is not torch.strided:
        return "a sparse tensor is not copied"

    def state(x: Any) -> tuple[bool, Any]:
        return x.requires_grad, x.grad if x.is_leaf else None  # torch warns when that of another is read

    def put(x: Any, old: Any) -> None:
        data, needs_grad, grad = old
        with torch.no_grad():
            x.set_(data.clone()) if x.shape != data.shape else x.copy_(data)
        if not (needs_grad or x.is_leaf):
            x.detach_()  # the call computed it from a tensor that needs a gradient
        if x.is_leaf:
            x.requires_grad_(needs_grad)
            x.grad = grad

    def values(x: Any) -> Any:
        plain = x.detach().resolve_conj().resolve_neg().cpu().contiguous()
        return x.shape, x.dtype, zlib.crc32(plain.unsqueeze(-1).view(torch.uint8).numpy())

    def same(x: Any, old: Any) -> bool:
        return values(x) == values(old[0]) and _same_items(state(x), old[1:])

    def mark(x: Any) -> Any:
        return *values(x), *map(id, state(x))

    return How(lambda x: (x.detach().clone(), *state(x)), put, same, lambda old: old[2:], _bytes, mark)


def _generator(x: Any) -> How:
    def put(x: Any, old: Any) -> None:
        x.bit_generator.state = old

    return How(
        lambda x: x.bit_generator.state, put, lambda x, old: repr(x.bit_generator.state) == repr(old), size=lambda x: 0
    )


_FIXED: frozenset[type] = frozenset({int, float, str, bool, type(None), bytes, complex, range, slice, frozenset})
_FIXED_NAMES = """
functools.partial enum.Enum datetime.date datetime.time datetime.timedelta datetime.tzinfo decimal.Decimal
fractions.Fraction pathlib.PurePath re.Pattern re.Match weakref.ReferenceType weakref.ref numpy.generic numpy.dtype
numpy.ufunc pandas.Index pandas.Timestamp pandas.Timedelta polars.LazyFrame polars.Expr pyarrow.Table pyarrow.Array
pyarrow.ChunkedArray pyptr.Peter
"""


# of the parts of a figure: what matplotlib computes when it draws, and counters
_DRAWN_NAMES = """
M _affine _bbox _cid_gen _contour_generator _counter _edge_is_mapped _edgecolors _face_is_mapped _facecolors _format
_imcache _invalid _invalidx _invalidy _inverted _loc _locs _mapped_colors _minpos _mtx _offset _orderOfMagnitude
_parents _patch_transform _path _points _position _renderer _stale _sublabels _subslice _tick_position
_transformed_path _transforms _view_u _view_v _view_w _xy canvas invM majorTicks minorTicks ndivs offset
orderOfMagnitude
"""
_DRAWN = frozenset(_DRAWN_NAMES.split())
_PLACED = {"_height", "_mutation_scale", "_width", "_x", "_y", "clipbox"}  # the same, but not of what a person placed
_LABELED = {"_text", "_xorig", "_yorig"} | _PLACED  # the same of a tick, and of an axis' offset
# what drawing also writes, over anything a person set there: in the ticks of a plot by its projection, ...
_PROJECTED_TICK = {
    "3d": {"_dash_pattern", "_linestyle", "_linewidth", "_marker", "_transform", "_unscaled_dash_pattern"},
    "polar": {"_horizontalalignment", "_rotation", "_verticalalignment"},
}
# ... and in a 3D plot, in a label of an axis and in the artists it projects
_LABEL_3D = {"_horizontalalignment", "_rotation_mode", "_transform", "_verticalalignment"}
_ARTIST_3D_NAMES = """
_data_scale _edgecolor3d _edgecolors2d _facecolor3d _facecolors2d _linewidths _offset_zordered _offsets _path2d _paths
_segments _sizes _vzs _z_markers_idx
"""
_ARTIST_3D = frozenset(_ARTIST_3D_NAMES.split())
_JOINED = "the plots it shares an axis with"
# small, and changed in place
_IN_PLACE = {"_major_tick_kw", "_minor_tick_kw", "_minpos", "_mtx", "_points", "_stale_viewlims"}
_IN_PLACE |= {"majorTicks", "minorTicks"}


def _is_a(x: Any, module: str, name: str) -> bool:
    return module in sys.modules and isinstance(x, getattr(sys.modules[module], name))


def _in_figure(x: Any) -> bool:
    return "matplotlib" in sys.modules and any(c.__module__.startswith("matplotlib.") for c in type(x).__mro__)


def _groups(x: Any) -> list[Any]:
    """The tables of the class that say which plots share an axis."""
    return [*x._shared_axes.values(), x._twinned_axes] if _is_a(x, "matplotlib.axes", "Axes") else []


def _copy_drawn(x: Any) -> dict[Any, Any]:
    """The attributes of a part of a figure; also those of the label and lines of a tick, and of an axis' offset."""
    fields: dict[Any, Any] = {
        n: y.copy() if n in _IN_PLACE and hasattr(y, "copy") else y for n, y in _fields(x).items()
    }
    parts = [x.offsetText] if _is_a(x, "matplotlib.axis", "Axis") else []
    parts = x.get_children() if _is_a(x, "matplotlib.axis", "Tick") else parts
    fields |= {(part, n): y for part in parts for n, y in vars(part).items()}
    if groups := _groups(x):
        fields[_JOINED] = tuple(tuple(group.get_siblings(x)) for group in groups)
    return fields


def _put_drawn(x: Any, old: dict[Any, Any]) -> None:
    if transform := _is_a(x, "matplotlib.transforms", "TransformNode"):
        x.invalidate()  # as it is now: a linear scale alone would not take back what a log scale computed
    _put_fields(x, {n: y for n, y in old.items() if not isinstance(n, tuple) and n != _JOINED})
    for group, plots in zip(_groups(x), old.get(_JOINED, ()), strict=True):
        group.remove(x)
        if len(plots) > 1:  # matplotlib takes a plot that is in the table of twins for one
            group.join(*plots)
    for part in {n[0] for n in old if isinstance(n, tuple)}:
        _put_fields(part, {n[1]: y for n, y in old.items() if isinstance(n, tuple) and n[0] is part})
    vars(x).update({n: y for n, y in _copy_drawn(x).items() if n in _IN_PLACE})
    if transform:
        x._invalid = 0
        x.invalidate()  # what others computed from it, also those that the call did not change


def _same_drawn(x: Any, old: dict[Any, Any], but: Iterable[str] = (), of_part: Iterable[str] = ()) -> bool:
    now, numpy = _copy_drawn(x), sys.modules["numpy"]

    def same(y: Any, z: Any) -> bool:
        if isinstance(y, numpy.ndarray) or isinstance(z, numpy.ndarray):
            return bool(numpy.array_equal(y, z))
        if _is_a(y, "matplotlib.transforms", "TransformNode"):
            return repr(y) == repr(z)
        if _is_a(y, "matplotlib.ticker", "Formatter"):  # that of dates makes itself a new one
            return type(y) is type(z) and _same_drawn(y, _fields(z), but)
        return (type(y) in (dict, list, tuple) or _how.find(type(y)) is _never) and bool(y == z)

    names = [n for n in now.keys() | old.keys() if now.get(n, MISSING) is not old.get(n, MISSING)]
    names = [n for n in names if (n[1] not in of_part if isinstance(n, tuple) else n not in but)]
    return all(n in now and n in old and same(now[n], old[n]) for n in names)


def _drawn_3d(x: Any, plot: Any) -> Iterable[str]:
    """What drawing writes in a part of a 3D plot."""
    if x is plot:
        return {"_frameon"}
    for axis in plot._axis_map.values():
        if x is axis.label:
            return _LABEL_3D | {"_rotation"} if axis.get_rotate_label(x.get_text()) else _LABEL_3D
    if _is_a(x, "matplotlib.lines", "Line2D"):
        return {"_xorig", "_yorig"}
    if _is_a(x, "matplotlib.collections", "Collection") or _is_a(x, "matplotlib.patches", "Patch"):
        return _ARTIST_3D | {"zorder"} if plot.computed_zorder else _ARTIST_3D
    return ()


def _only_drawn(x: Any, old: dict[Any, Any]) -> bool:
    """Whether nobody changed it since: only drawing did."""
    drawn = _DRAWN | {_JOINED}  # to put back one plot changes what the others share
    if type(x) is sys.modules["matplotlib.transforms"].Bbox:  # the one of a polar plot is computed
        drawn = drawn - {"_points"}
    elif type(x) is sys.modules["matplotlib.markers"].MarkerStyle:  # a polar plot turns those of its ticks
        drawn = drawn | {"_transform"}
    plot = getattr(x, "axes", None)
    projection = getattr(plot, "name", "")
    if projection == "3d":
        drawn = drawn.union(_drawn_3d(x, plot))
    elif plot is None and type(x) is sys.modules["matplotlib.patches"].Wedge:  # the background of a polar plot
        drawn = drawn | {"center", "r", "theta1", "theta2", "width"}
    placed = _PLACED
    if getattr(x, "_remove_method", None) and not hasattr(x, "_xorig"):
        placed = set()
    elif any(x is getattr(plot, name, None) for name in ("title", "_left_title", "_right_title")):
        placed = _PLACED - {"_x"}  # drawing moves a title only up and down
    of_part = _DRAWN | _LABELED | _PROJECTED_TICK.get(projection, set())
    if projection == "3d" and _is_a(x, "matplotlib.axis", "Axis"):
        of_part = of_part | _LABEL_3D | {"_rotation"}
    return _same_drawn(x, old, drawn | placed, of_part)


def _plots(images: list[_Image]) -> list[Any]:
    return [image.x for image in images if _is_a(image.x, "matplotlib.axes", "Axes")]


def _settle(plots: list[Any]) -> None:
    """Let each plot compute its limits now, not at the next drawing."""
    for plot in plots:
        with suppress(Exception):
            _ = plot.viewLim


def _ticks(content: dict[Any, Any]) -> list[Any]:
    return [*content.get("majorTicks", ()), *content.get("minorTicks", ())]


def _parts_drawn(content: dict[Any, Any]) -> list[Any]:
    parts = {id(key[0]) for key in content if isinstance(key, tuple)}
    fields = [(key[1] if isinstance(key, tuple) else key, y) for key, y in content.items() if id(y) not in parts]
    return _ticks(content) + [y for n, y in fields if n not in _DRAWN | _IN_PLACE]


_FIGURE = How(_copy_drawn, _put_drawn, _same_drawn, _parts_drawn, lambda x: 4000, kept=_only_drawn)


@typed
def _how(x: Any, /) -> How | str | None:
    """How to save an object, None for one that never changes, or why it cannot be saved."""
    if _in_figure(x):
        return _FIGURE
    slots = _slots(type(x))
    compiled = type(x).__basicsize__ > object.__basicsize__ + len(slots) * tuple.__itemsize__  # content we cannot see
    if compiled and callable(x) and isinstance(getattr(x, "__qualname__", None), str):
        return None  # a function
    if compiled or isinstance(x, collections.abc.Iterator) or not (hasattr(x, "__dict__") or slots):
        return "its content cannot be copied"
    return _ATTRIBUTES._replace(size=lambda x: 4000 + 64 * len(_fields(x)))


_how.register("pyptr.Session")(lambda x: "a session is taken back with its own rewind()")
_how.register("pyptr.Job", "pyptr.Artifact")(lambda x: "it stands for something outside of Python's memory")


def _always(way: How | None) -> Callable[[Any], How | None]:
    return lambda x: way


_never = _always(None)
_FUNCTIONS = (types.FunctionType, types.BuiltinFunctionType, types.MethodType, types.MethodWrapperType)
_how.register(*_FIXED, *_FIXED_NAMES.split(), *_FUNCTIONS)(_never)
_ATTRIBUTES = How(_fields, _put_fields, lambda x, old: _same_dict(_fields(x), old), dict.values, lambda x: 4000)
_how.register(types.SimpleNamespace)(_always(_ATTRIBUTES))
_how.register(types.ModuleType)(_always(_ATTRIBUTES._replace(parts=lambda content: (), size=lambda x: 0)))


@_how.register(type)
def _class(x: type) -> How:
    parts = [value for value in _own(x).values() if type(value) in (list, dict, set)]
    return How(_own, _put_class, lambda x, old: _same_dict(_own(x), old), lambda content: parts, lambda x: 0)


_how.register(tuple)(_always(How(tuple, lambda x, old: None, lambda x, old: True, iter)))
_how.register(list, collections.deque)(_always(How(list, _put_list, _same_items, iter)))
_how.register(dict)(_always(How(_plain, _put_dict, _same_dict, dict.values)))
_how.register(set)(_always(How(set.copy, _put_set, lambda x, old: x == old)))
_how.register(bytearray)(
    _always(How(bytearray, lambda x, old: x.__setitem__(slice(None), old), lambda x, old: x == old, size=len))
)
_how.register("numpy.ndarray")(_array)
_how.register("numpy.Generator")(_generator)
_how.register("pandas.DataFrame", "pandas.Series")(_pandas)
_how.register("polars.DataFrame", "polars.Series")(_polars)
_how.register("torch.Tensor")(_tensor)


class _Image:
    """The content of one object. Calling it puts the content back into the object."""

    def __init__(self, x: Any, way: How, label: str = "", size: int = 0) -> None:
        self.x, self.way, self.label, self.size = x, way, label, size
        self.content = way.copy(x)
        self.after: Any = None

    def __call__(self) -> None:
        self.way.put(self.x, self.content)

    def changed(self) -> bool:
        try:
            return not self.way.same(self.x, self.content)
        except Exception:  # the call left it in a state that cannot be compared
            return True

    def finish(self) -> None:
        """Note the content the call left, to see later whether somebody changed it since."""
        self.after = MISSING
        with suppress(Exception):
            self.after = (self.way.mark or self.way.copy)(self.x)

    def current(self) -> bool:
        mark, same = self.way.mark, self.way.kept or self.way.same
        return bool(mark(self.x) == self.after if mark else same(self.x, self.after))


@typed
def preimage(obj: Any, /) -> Callable[[], None] | None:
    """Keep the content of an object as it is now, so that undo can put it back.

    Register a function for your own class, `@pyptr.preimage.register("package.Class")`, when undo cannot copy it
    or copies too much.

    Args:
        obj: Any object.

    Returns:
        A function that puts the content back into the same object, or None when the object never changes or
        cannot be copied. The objects inside it are not copied.

    Examples:
        >>> x = [1, 2]
        >>> restore = pyptr.preimage(x)
        >>> x.append(3)
        >>> restore()
        >>> x
        [1, 2]
    """
    way = _how(obj)
    return _Image(obj, way) if isinstance(way, How) else None


# of a function that somebody registered: it cannot tell what changed, so it always counts as changed
_CUSTOM = How(preimage, lambda x, restore: restore(), lambda x, old: False, size=lambda x: 0, mark=lambda x: None)


def _bytes(x: Any) -> int:
    """About how much memory an object holds."""
    with suppress(Exception):
        return nbytes(x) or 64
    return 64


def _megabytes(n: float) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:,.0f} MB"


# ---------------------------------------------------------------- files

SCAN_MAX = 5_000  # files and folders in one inventory
NOTES_MAX = 10  # files that the notes on one call name
NAMED_MAX = 1_000  # files that one word of a command names
_SKIP = {".git", ".hg", ".pyptr", ".venv", "venv", "node_modules", "__pycache__", ".ipynb_checkpoints"}
KEEP_DAYS = 30  # how long the kept files of a session stay
_KEPT = {stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK}  # not /dev/null
_DATABASES = (".db", ".sqlite", ".sqlite3", ".duckdb")  # a copy of an open database is not a database

Sig = tuple[int, ...] | None  # mode, size, time; None: no such file


@dataclass(slots=True)
class Entry:
    """One change of a file, in order."""

    path: str
    kind: str  # file, dir, symlink, absent, moved, lost
    keep: str = ""  # the kept copy, the link's target, the old name, or why there is none
    before: Sig = None
    after: Sig = None
    owner: tuple[int, int] | None = None  # its user and group before
    stay: str = ""  # why it stays as it is now: a changed file unless a rewind is forced, a new one always
    mark: tuple[int, ...] = ()  # inode and time of any change once it was kept; of a move, mode, size and time

    def places(self) -> tuple[str, ...]:
        """The files that change when this is undone."""
        return () if self.kind == "lost" else (self.path, self.keep) if self.kind == "moved" else (self.path,)

    def stays(self) -> bool:
        """Whether a rewind leaves it as it is, forced or not."""
        return self.kind == "lost" or self.stay == KEPT_TEXT

    def gone(self) -> bool:
        """Whether something was there and nothing of its kind is there now, not even changed."""
        old, new = self.before, self.after
        return bool(old and not (new and stat.S_IFMT(old[0]) == stat.S_IFMT(new[0])))


def _look(path: str) -> tuple[int, ...]:
    """Mode, size, time, inode and the time of any change to it; of a folder the mode alone."""
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return ()
    file = st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns
    return st.st_mode, *((0, 0, 0, 0) if stat.S_ISDIR(st.st_mode) else file)


def _other(old: tuple[int, ...], now: tuple[int, ...]) -> bool:
    """Whether that is another file now, as far as it shows without a copy: a chmod or a link moves one mark alone."""
    return old[:3] != now[:3] or all(map(ne, old[3:], now[3:]))


def _signature(path: str) -> Sig:
    return _look(path)[:3] or None


def _is_folder(sig: Sig) -> bool:
    return sig is not None and stat.S_ISDIR(sig[0])


def _give(path: str, owner: tuple[int, int] | None) -> None:
    """Give a file that was made again the user and the group it had, as far as the system allows."""
    if owner and sys.platform != "win32":
        for user in (owner[0], -1):
            with suppress(OSError):
                return os.chown(path, user, owner[1], follow_symlinks=False)


def _clone(src: str, dst: str) -> bool:
    """A copy that shares its data with the original until one changes. False where the system has none."""
    with suppress(OSError):
        if sys.platform == "darwin":
            import ctypes

            return bool(ctypes.CDLL(None).clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0)
        if sys.platform == "linux":
            import fcntl

            with open(src, "rb") as a, open(dst, "wb") as b:
                fcntl.ioctl(b, 0x40049409, a.fileno())  # FICLONE
            return True
    return False


def _walk(path: str) -> Iterator[str]:
    """A path by itself, but of a folder all that is in it first."""
    if _is_folder(_signature(path)):
        with suppress(OSError), os.scandir(path) as entries:
            for e in entries:
                yield from _walk(e.path)
    yield path


def _inventory(root: str | None) -> tuple[dict[str, tuple[int, ...]], bool]:
    """What `_look()` sees of the project's files, breadth first, until SCAN_MAX, and whether these are all."""
    found: dict[str, tuple[int, ...]] = {}
    folders = [root] if root else []
    for folder in folders:
        with suppress(OSError), os.scandir(folder) as entries:
            for e in entries:
                if len(found) + len(folders) > SCAN_MAX:
                    return found, False
                if e.is_dir(follow_symlinks=False):
                    if e.name not in _SKIP:
                        folders.append(e.path)
                elif e.is_file(follow_symlinks=False) or e.is_symlink():
                    found[e.path] = _look(e.path)
    return found, bool(root)


def _unseen(path: str, old: tuple[int, ...]) -> Entry:
    why = "it was changed by a command or compiled code" if old else APPEARED_TEXT
    return Entry(path, "lost", why, old[:3] or None, mark=old[3:])


@dataclass
class _Way:
    """How a rewind or a redo goes."""

    force: bool = False
    preview: bool = False
    confirm: Callable[[str], bool] | None = None  # asks about a file outside the project
    here: str = field(default_factory=lambda: _here())  # the working folder, in a preview as it would be
    left: dict[Any, Any] = field(default_factory=dict)  # in a preview, what undoing the later calls would leave
    sampled: set[str] = field(default_factory=set)  # names whose objects were compared by some of their values
    conflict: str = CONFLICT_TEXT

    def now(self, path: str) -> Sig:
        return self.left[path] if path in self.left else _signature(path)


class Journal:
    """What one call did to files, in order. It is undone backwards."""

    def __init__(self, store: Callable[[], Path], root: str | None, copy_max: int) -> None:
        self.store, self.root, self.copy_max = store, root, copy_max
        self.left = copy_max  # bytes that may still be copied where the system cannot share them
        self.entries: list[Entry] = []
        self.seen: dict[str, Entry] = {}
        self.head: dict[str, Any] | None = None  # of the call; with it, each entry is also written down at once
        self.pending: dict[int, Entry] = {}  # announced renames by thread; see _settle
        self.earlier = False  # an earlier process wrote it, and such a file can be forged
        # the project before a command or a compiled writer ran, by the names of now; (False,) and, for a folder, (True,)
        # stand for what undo knows
        self.scan: dict[str, tuple[int, ...]] | None = None
        self.whole = True  # the list has all its files
        self.partly: list[str] = []  # folders that a command names and that hold more than is kept or listed
        self.blind = False  # something ran that may have taken away what is not seen
        self.started = time.time_ns()
        self.lock = threading.RLock()

    def save(self, path: str, *, going: bool = False, stay: str = "") -> None:
        """Keep a file as it is now. `going`: it is about to be deleted or replaced, not changed in place."""
        with self.lock:
            self._settle(threading.get_ident())
            if old := self.seen.get(path):
                old.stay = old.stay and stay
                if old.kind == "file" and not going and _look(path) == _look(old.keep):
                    # its copy is a link to it: the delete did not happen, and now the file is edited
                    old.kind, old.keep = self._keep(path, going)
                    self._log(old)
                return
            entry = Entry(path, "absent", before=(look := _look(path))[:3] or None, stay=stay)
            if not (entry.before or os.path.lexists(above := os.path.dirname(path))):
                self.save(above)  # the write tool is about to make it
            if entry.before:
                mode = entry.before[0]
                with suppress(OSError):
                    entry.owner = (st := os.lstat(path)).st_uid, st.st_gid
                if stat.S_ISDIR(mode):
                    entry.kind = "dir"
                elif stat.S_ISLNK(mode):
                    entry.kind, entry.keep = "symlink", os.readlink(path)
                elif not stat.S_ISREG(mode):
                    entry.kind, entry.keep = "lost", "not a regular file"
                elif secret_file(path):
                    entry.kind, entry.keep = "lost", "it may hold secrets"
                elif path.endswith(_DATABASES) and not going:
                    entry.kind, entry.keep = "lost", "it is a database"
                else:
                    entry.kind, entry.keep = self._keep(path, going)
                entry.mark = _look(path)[3:]
                if entry.kind == "file" and entry.mark[1:] > (time.time_ns() - 10**7,):
                    entry.mark = ()  # the clock of a file system has steps: the next change may not show
            if self.scan is not None:
                sig, folder = self.scan.get(path, ()), entry.kind == "dir"
                if sig[1:] and _other(sig, look):  # an earlier command of the call had changed it
                    self.entries.append(_unseen(path, sig))
                if sig or folder or not (entry.before and self.whole):  # else one may have made it
                    self.scan[path] = (folder,)
            self.seen[path] = entry
            self.entries.append(entry)
            self._log(entry)

    def _log(self, entry: Entry) -> None:
        """Write an entry down, for `Checkpoints.keep()` when the process is killed before the call ends."""
        if self.head is not None:
            with suppress(OSError, PyptrError):
                if self.head:
                    self.store().mkdir(mode=0o700, parents=True, exist_ok=True)
                with open(self.store() / _LOG, "a", encoding="utf-8") as file:
                    file.write("".join(json.dumps(row) + "\n" for row in (self.head, astuple(entry)) if row))
                self.head = {}

    def move(self, old: str, new: str) -> None:
        """`old` is about to be renamed to `new`."""
        if not os.path.lexists(old):
            return  # it will fail
        with self.lock:
            self.save(new, going=_look(old) != _look(new))  # the file stays when only the case of its name changes
            made_here = old in self.seen and self.seen[old].kind == "absent" and os.path.isfile(old)
            if not made_here:  # else a temporary file is put in place, and only `new` changes
                was = (self.scan or {}).get(old, ())  # a script of the call may have changed it already
                mark = (was if was[1:] else _look(old))[:3]
                self.pending[threading.get_ident()] = entry = Entry(new, "moved", old, mark=mark)
                self._log(entry)  # already now, or a forced rewind after a kill would remove `new` as a new file

    def _settle(self, thread: int) -> None:
        """The hook runs before the rename; whether it happened is known at the thread's next step."""
        entry = self.pending.pop(thread, None)
        if entry and (not os.path.lexists(entry.keep) or entry.keep.casefold() == entry.path.casefold()):
            self.entries.append(entry)
            self.seen.clear()  # both names mean something else now; later changes are kept afresh
            if self.scan is not None:  # and the list follows
                old = entry.keep
                inside = [p for p in self.scan if p.startswith(old + os.sep)] if os.path.isdir(entry.path) else []
                for path in [old, *inside]:
                    self.scan[entry.path + path[len(old) :]] = self.scan.pop(path, (bool(inside),))

    def _keep(self, path: str, going: bool) -> tuple[str, str]:
        try:
            st = os.stat(path)
            self.store().mkdir(mode=0o700, parents=True, exist_ok=True)
            blob = str(self.store() / secrets.token_hex(8))
            if going and st.st_nlink == 1:
                with suppress(OSError):  # another file system
                    os.link(path, blob)
                    return "file", blob
            if not _clone(path, blob):
                if st.st_size > self.left:
                    return "lost", f"{_megabytes(st.st_size)}, more than undo.capture_max leaves for this call"
                self.left -= st.st_size
                shutil.copyfile(path, blob)
            return "file", blob
        except (OSError, PyptrError) as error:  # an operation goes on also when its undo copy fails
            return "lost", getattr(error, "strerror", None) or type(error).__name__

    def watch(self, words: Iterable[tuple[str, str]], *, looks: bool = False) -> None:
        """Something runs that announces no changes: list the project once, and keep what the words name.

        Each word comes with the folder it is looked up in. It names a file, or all that is in a folder. A new file is
        removed by an undo only when they name it: anybody may make files meanwhile. `looks`: it takes nothing away.
        """
        with self.lock:
            self._settle(threading.get_ident())
            if self.scan is None:
                self.scan, self.whole = _inventory(self.root)
                kinds = {e.path: e.kind for e in self.entries}  # what was moved is as the list has it
                self.scan |= {path: (kind == "dir",) for path, kind in kinds.items() if kind != "moved"}
            there: list[str] = []
            ends: tuple[str, ...] = ()
            known = len(self.partly)
            for word, folder in dict.fromkeys(words):
                name, found = _gate.expanded(folder, word), []
                with suppress(ValueError):  # no path
                    found = list(itertools.islice(iglob(name, root_dir=folder), NAMED_MAX))
                if len(found) == NAMED_MAX:
                    self.partly.append(real_path(os.path.join(folder, name)))
                for path in (os.path.join(folder, x) for x in found or [name]):
                    if os.path.lexists(real_path(path, link=True)):  # also "a.txt/": a folder may take its place
                        there += [real_path(path, link=True), real_path(path)]
                        continue
                    with suppress(OSError, ValueError):
                        for new in _gate._upwards(real_path(path)):
                            if not (new in self.seen or self.scan.get(new, ())[1:] or os.path.lexists(new)):
                                self.seen[new] = Entry(new, "absent")
                                self.entries.append(self.seen[new])
                                self.scan[new] = (False,)
                    if len(word) > 2 and ("." in word or "/" in word):
                        ends += (word.removeprefix("."),)  # "out/x.h5", ".h5": the end of a computed path
            there += [path for path in self.scan if path.endswith(ends)]
            here, left = self.root or _here(), NAMED_MAX
            places = Folders(_config.project_root())
            made = (path for path, e in self.seen.items() if e.kind == "absent")
            mine = tuple(path + os.sep for path in (*made, os.path.join(here, ".pyptr", "sessions")))
            # folders last, because they can use up what may be copied
            for top in sorted(dict.fromkeys(there), key=lambda path: _is_folder(_signature(path))):
                above = is_inside(here, [top])
                shut = places.of(top) == "critical"  # the home folder or a temporary one: more than is meant
                inside = list(itertools.islice(self.scan if above else () if shut else _walk(top), left + 1))
                for path in [*inside[:left], top]:
                    mode, _, changed = _signature(path) or (0, 0, 0)
                    old = not self.started <= changed <= time.time_ns()  # else an earlier command of the call was there
                    if old and stat.S_IFMT(mode) in _KEPT and not path.startswith(mine):
                        self.save(path, stay=WIDE_TEXT * above)
                if shut or above or len(inside) > left:
                    self.partly.append(top)
                left = max(0, left - len(inside))
            self.blind |= not (looks or (self.whole and all(is_inside(top, [here]) for top in self.partly[known:])))

    def finish(self) -> list[Entry]:
        """Close the journal. Returns the changes that have no undo copy, one for each file."""
        with self.lock:
            for thread in list(self.pending):
                self._settle(thread)
            if self.scan is not None:
                self._compare(self.scan, _inventory(self.root)[0])
        moved = {path for e in self.entries if e.kind == "moved" for path in e.places()}
        new = [e.path for e in self.entries if not (moved or _is_folder(e.before)) and _is_folder(_signature(e.path))]
        for folder in new:  # what compiled code put into a new folder, also in the place of a file
            found = list(itertools.islice(_walk(folder), SCAN_MAX + 1))
            for path in reversed(found) if len(found) <= SCAN_MAX else ():
                if path not in self.seen:
                    self.seen[path] = Entry(path, "absent")
                    self.entries.append(self.seen[path])
        for e, sig in zip(self.entries, self._now(_signature), strict=True):
            e.after = sig
            if e.path in self.partly and _is_folder(e.before) and not _is_folder(sig):
                e.kind, e.keep = "lost", f"undo keeps at most {NAMED_MAX:,} files of the folders that a command names"
        # what is new, but older than the call, came from elsewhere, and undo does not know from where
        sigs = [*(sig[:3] for sig in (self.scan or {}).values() if sig[1:]), *(e.before for e in self.entries)]
        sigs += [e.after for e in self.entries if e.kind in ("moved", "lost")]
        known = {(size, made // 10**9) for _, size, made in filter(None, sigs)}  # rsync and tar keep whole seconds
        entries, self.entries, self.left = self.entries, [], self.copy_max
        sames = [self._same(e, e.after) for e in entries]
        changed = {e.path for e, same in zip(entries, sames, strict=True) if not same}
        for e, same in zip(entries, sames, strict=True):
            _, size, made = e.after or (0, 0, 0)
            old = self.scan is not None and 0 < made < self.started - 10**9 and (size, made // 10**9) not in known
            e.stay = KEPT_TEXT if e.kind == "absent" and (old or self.blind) else e.stay * (bool(e.after) and not same)
            # what is as before counts only where a move, or a second entry, makes it something else in between
            between = e.path in changed or not moved.isdisjoint(_gate._upwards(e.path))
            if not same or (between and e.kind != "lost"):
                self.entries.append(e)
            elif e.kind == "file":
                with suppress(OSError):
                    os.unlink(e.keep)
        first = {e.path: e for e in reversed(self.entries)}
        return [e for e in self.entries if e.kind == "lost" and first[e.path] is e]

    def _same(self, e: Entry, now: Sig) -> bool:
        """Whether that is as it was before. Another file can have the same size and time: then the kept copy tells."""
        mark = _look(e.path)[3:]
        if not now or now != e.before:
            return now == e.before
        if e.kind != "file" or (mark == e.mark and os.name != "nt"):  # Windows does not tell the time of a change
            return not _other((*now, *e.mark), (*now, *mark))
        with suppress(OSError):
            if now[1] <= self.left:
                self.left -= now[1]
                filecmp.clear_cache()  # it knows files by their size and time
                return filecmp.cmp(e.path, e.keep, shallow=False)
        return False  # to put back what is the same does no harm

    def only(self, lost: Iterable[Entry]) -> Iterator[Entry]:
        """What the call made or wrote over, and what may be the only copy of files that do not come back.

        That is one of them under a new name, and what now has the size of one and had another. When one has no undo
        copy or is gone, it is any new file and any of its size, and when one is gone, any file at all.
        """
        old = {e.before for e in lost if e.before}  # also of a file that stays as the person changed it
        moved, copied = {sig for sig in old if sig[2]}, {size for _, size, _ in old} - {0}
        lost = [e for e in lost if e.before and (e.kind == "lost" or e.gone())]
        gone, sizes = any(e.gone() for e in lost), {e.before[1] for e in lost if e.before} - {0}
        for e in self.entries:
            mode, size, _ = e.after or (stat.S_IFREG, 0, 0)  # it was deleted, or the process was killed
            any_file = lost if e.kind == "absent" else gone and stat.S_ISREG(mode)
            like = sizes if e.before and e.before[1] == size else copied
            if e.kind != "moved" and (any_file or size in like or e.after in moved):
                yield e

    def _now(self, sign: Callable[[str], Sig]) -> list[Sig]:
        """The signatures of the entries. What is seen through a link that replaced a folder is somewhere else."""
        links = tuple(e.path + os.sep for e in self.entries if _is_folder(e.before) and os.path.islink(e.path))
        return [None if e.path.startswith(links) else sign(e.path) for e in self.entries]

    def _compare(self, there: dict[str, tuple[int, ...]], now: dict[str, tuple[int, ...]]) -> None:
        """Add the changes that nobody announced. Who made them is not known."""
        # a new folder explains the new files in it, but not that older ones are gone: they moved before it was named
        new = tuple(path + os.sep for path, old in there.items() if old == (False,))
        cased = {p.casefold() for p in there.keys() - now.keys() if there[p] != (True,) and os.path.lexists(p)}
        found: list[Entry] = []
        for path in sorted(there.keys() | now.keys()):
            # a move may have put it outside
            old, sig = there.get(path, ()), now.get(path) or _look(path) or (0, 0, 0)
            if len(old) == 1 or (not old and path.startswith(new)):
                continue
            if not old and path.casefold() in cased:
                self.entries.append(Entry(path, "lost", "only the case of its name changed"))
            elif _other(old, sig) if old else self.whole or sig[2] >= self.started:
                found.append(_unseen(path, old))
        self.entries = found + self.entries

    def _later(self, way: _Way) -> set[str]:
        """The files that somebody changed since, or perhaps during the call."""
        now = zip(self.entries, self._now(way.now), strict=True)
        return {e.path for e, sig in now if not way.force and (sig != e.after or e.stay == WIDE_TEXT)}

    def ask(self, way: _Way) -> set[str]:
        """The files that stay as they are because the person did not confirm them."""
        later = self._later(way)
        places, refused = Folders(_config.project_root()), set()
        for path in dict.fromkeys(p for e in self.entries if e.path not in later for p in e.places()):
            real = real_path(path, link=True)
            kind = places.of(real)
            ours = kind in ("project", "temp") or (kind == "protected" and is_inside(real, [places.root or ""]))
            if not (ours or (way.preview or way.confirm(path) if way.confirm else not self.earlier)):
                refused.add(path)
        return refused

    def undo(self, way: _Way, refused: set[str]) -> tuple[dict[str, str], dict[str, str], Journal]:
        """Put everything back. What was restored, what was not and why, and the journal that does it again."""
        redo = Journal(self.store, None, self.copy_max)
        redo.earlier = self.earlier
        later = self._later(way)
        done: dict[str, str] = {}
        failed: dict[str, str] = {}
        other = [e for e in self.entries if e.after and e.gone()]  # a file is a folder now, or the reverse
        # what does not come back, and then all that stays because it may be the only copy of that
        out = later | refused
        held = {id(e): e for e in self.entries if e.stays() or e.path in out}
        size = -1
        while size != (size := len(held)):
            going = {e.path for e in self.entries if e.gone() or (e.kind == "absent" and id(e) not in held)} - out
            full = [e for e in other if any(x not in going and way.now(x) for x in _walk(e.path))]
            held |= {id(e): e for e in [*self.only(held.values()), *full]}
        # what goes first: it is in the place of an old file, also when the system ignores that the case differs
        new = {e.path.casefold() for e in self.entries if e.kind == "absent"}
        cased = (e for e in self.entries if e.before and e.path.casefold() in new and way.now(e.path))
        inside = tuple(e.path.casefold() + os.sep for e in (*other, *cased))

        def rank(x: tuple[int, Entry]) -> tuple[int, int, int]:
            """Deleted files first, then changed ones, then new ones from the inside out: each may be a copy."""
            turn, e = x  # a move is undone in its turn
            within = (e.path.casefold() + os.sep).startswith(inside)
            if e.kind == "absent":
                return turn, -1 if within else 2, -len(e.path)
            return turn, -2 if e.kind == "moved" else int(within or e.after is not None), len(e.path)

        order = self.entries[::-1]
        turns = itertools.accumulate(e.kind == "moved" for e in order)
        gone = False  # an old file did not come back
        stuck: list[str] = []  # what still is something else: a move that was not undone, no folder
        for _, e in sorted(zip(turns, order, strict=True), key=rank):
            now, moved = way.now(e.path), e.kind == "moved"
            why = next((failed[x] for x in stuck if is_inside(e.path, [x])), "")
            if not why and e.path in later:
                why = KEPT_TEXT if e.stay == KEPT_TEXT else way.conflict.replace(CONFLICT_TEXT, e.stay or CONFLICT_TEXT)
            why = why or e.keep * (e.kind == "lost") or OUTSIDE_TEXT * (not refused.isdisjoint(e.places()))
            # the same file is at both places when only the case of its name changed, and an empty folder gives way
            if moved and way.now(e.keep) and _look(e.keep) != _look(e.path):
                why = why or f"{e.keep} exists"
            if (same := not (why or moved) and self._same(e, now)) and not (way.preview and now):
                continue
            if not (why or moved or same or now is None or (e.kind == "dir" and _is_folder(now))):
                here = e.kind == "absent" and _is_folder(now) and is_inside(way.here, [e.path])
                why = KEPT_TEXT if gone or id(e) in held else INSIDE_TEXT * here
            back = f"moved back to {e.keep}" if moved else "restored"
            again = f"would be {'removed' if e.kind == 'absent' else back}"
            try:
                done[e.path] = why or (again if way.preview else self._restore(e, redo))
            except Exception as error:  # one file that fails never stops the rest
                why = str(getattr(error, "strerror", None) or error)
            if why:
                gone = gone or bool(e.before and id(e) not in held)
                failed[e.path] = why
                if now and (moved or (_is_folder(e.before) and not _is_folder(now))):
                    stuck.append(e.path)
            elif way.preview:
                way.left |= {e.keep: now} if moved else {}
                way.left[e.path] = e.before
            if moved and not why and now not in (None, e.mark):  # a preview does not see into a folder that moves
                failed[e.keep] = SINCE_TEXT
            elif not (moved or why) and failed.get(e.path) in (SINCE_TEXT, KEPT_TEXT):
                del failed[e.path]  # an older copy has taken its place
        redo.finish()
        return {path: how for path, how in done.items() if path not in failed}, failed, redo

    def _restore(self, e: Entry, redo: Journal) -> str:
        if e.kind == "moved":
            redo.move(e.path, e.keep)
            os.makedirs(os.path.dirname(e.keep), exist_ok=True)
            os.rename(e.path, e.keep)
            return f"moved back to {e.keep}"
        now = _signature(e.path)
        redo.save(e.path, going=True)
        if e.kind == "dir" and e.before and _is_folder(now):
            os.chmod(e.path, stat.S_IMODE(e.before[0]))
            return "restored"
        if _is_folder(now):
            os.rmdir(e.path)
        elif now and e.kind != "file":
            os.unlink(e.path)
        if e.kind == "absent" or not e.before:
            return "removed (created by the call)"
        os.makedirs(os.path.dirname(e.path), exist_ok=True)
        if e.kind == "dir":
            os.mkdir(e.path)
            _give(e.path, e.owner)
            os.chmod(e.path, stat.S_IMODE(e.before[0]))
        elif e.kind == "symlink":
            os.symlink(e.keep, e.path)
            _give(e.path, e.owner)
            if os.utime in os.supports_follow_symlinks:  # so that the call before finds its link unchanged
                os.utime(e.path, ns=(e.before[2], e.before[2]), follow_symlinks=False)
        else:
            new = f"{e.path}.pyptr-{os.getpid()}"
            try:
                if not _clone(e.keep, new):
                    shutil.copyfile(e.keep, new)
                _give(new, e.owner)  # first: it can take bits of the mode away
                os.chmod(new, stat.S_IMODE(e.before[0]))
                os.utime(new, ns=(e.before[2], e.before[2]))
                os.replace(new, e.path)
            except OSError as error:  # a protected folder, or a file mounted by itself: write into the file
                if not now or error.errno not in (errno.EACCES, errno.EPERM, errno.EBUSY):
                    raise
                redo.save(e.path)  # its copy may be a link to this very file
                with open(e.keep, "rb") as old, open(e.path, "r+b") as file:
                    shutil.copyfileobj(old, file)
                    file.truncate()
                os.utime(e.path, ns=(e.before[2], e.before[2]))
            finally:
                Path(new).unlink(missing_ok=True)
        return "restored"


# ---------------------------------------------------------------- checkpoints


@dataclass(repr=False)
class RewindReport:
    """What a rewind or a redo did, by item ("object df", "file out.csv")."""

    restored: dict[str, str] = field(default_factory=dict)
    not_restored: dict[str, str] = field(default_factory=dict)  # item: why
    checkpoints: list[int] = field(default_factory=list)  # their ids

    def __str__(self) -> str:
        lost = [f"{item}: not restored ({why})" for item, why in self.not_restored.items()]
        return "\n".join([*lost, *(f"{item}: {how}" for item, how in self.restored.items())]) or "Nothing to undo."

    __repr__ = __str__

    def add(self, item: str, how: str = "", *, why: str = "") -> None:
        """Each item is reported once, by its last outcome."""
        self.restored.pop(item, None)
        self.not_restored.pop(item, None)
        if why:
            self.not_restored[item] = why
        else:
            self.restored[item] = how


@dataclass
class _Checkpoint:
    """One call. After a rewind, the same record does the call again."""

    id: int
    turn: int
    label: str
    files: Journal
    before: dict[str, Any] | None = None  # the namespace before the call; None after it, and for a file tool
    time: float = field(default_factory=time.time)
    # name: (old, the one that followed, its `_mark()`)
    names: dict[str, tuple[Any, Callable[[], Any], Any]] = field(default_factory=dict)
    images: list[_Image] = field(default_factory=list)
    missed: dict[str, str] = field(default_factory=dict)  # name: why it cannot be undone
    surely: set[str] = field(default_factory=set)  # names whose objects the code changes for sure
    unseen: set[str] = field(default_factory=set)  # changed, with no copy but perhaps that of an object they share
    bound: set[str] = field(default_factory=set)  # names that the code assigns to
    state: list[str] = field(default_factory=list)  # settings of the process that the call changed
    folder: tuple[str, str] = ("", "")  # the working folder before and after
    held: int = 0  # bytes
    rest: tuple[list[_Image], dict[str, Any], list[Entry]] = field(default_factory=lambda: ([], {}, []))
    # what a rewind left as it was; a redo takes it up, so that `rewind(force=True)` can follow

    def changed(self) -> bool:
        lost = self.surely & self.missed.keys()
        moved = self.folder[0] != self.folder[1]
        return bool(self.names or self.images or self.files.entries or lost or self.unseen or self.state or moved)

    def objects(self) -> builtins.list[str]:
        return sorted({*self.names, *(image.label for image in self.images)})


class Checkpoints:
    """The undo history of one session.

    Args:
        store: The folder for kept files. The default is one beside the session files.
    """

    def __init__(self, store: Path | None = None) -> None:
        self._store = store
        self._kept = False  # the folder outlives the session
        self.position = 0  # messages before the reply that makes the next calls
        self.places: dict[int, int] = {}  # id: the position of the call
        self._done: list[_Checkpoint] = []
        self._undone: list[list[_Checkpoint]] = []  # one list for each rewind
        self._open: _Checkpoint | None = None
        self._dropped: dict[int, str] = {}  # id: what it was
        self._unsure: dict[int, dict[str, str]] = {}  # id of a call without a change we can see: what it missed
        self._ids = itertools.count(1)

    def before(self, ns: dict[str, Any], code: str | None, *, label: str, turn: int) -> int:
        """Start a checkpoint before a call.

        Args:
            ns: The namespace the code runs in.
            code: The Python code, or None for a file tool.
            label: What the call is, for lists.
            turn: The turn of the session.

        Returns:
            The id of the checkpoint: `rewind(ns, to=id)` goes back to before this call.
        """
        self._limits = _limits()
        self._drop([c for c in self._done if c.turn <= turn - self._limits["turns"]])
        root, id = _config.project_root(), next(self._ids)
        owner = weakref.ref(self)  # so that a session is freed with its copies as soon as nobody holds it

        def store() -> Path:
            undo = owner()
            assert undo
            return undo._folder() / str(id)

        files = Journal(store, str(root.resolve()) if root else None, self._limits["capture_max"])
        self.places[id] = self.position
        self._open = point = _Checkpoint(id, turn, label, files, None if code is None else _visible(ns))
        point.folder = _here(), ""
        if self._kept:
            files.head = self._head(point)
        nodes = ast.walk(parse(code or "") or ast.Module([], []))
        point.bound = {node.id for node in nodes if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
        if code and (reading := read_code(code, Guard("auto", root, Rules(), None), ns)):
            self._save_objects(point, reading)
            if reading.writes_unseen:
                files.watch((word, os.getcwd()) for word in _named_in(code, ns))
        return id

    def save_file(self, path: Path, *, going: bool = False, to: Path | None = None) -> None:
        """Keep the old content of a file before its first change in this checkpoint.

        Args:
            path: A real path.
            going: It is about to be deleted or replaced, so a link is enough.
            to: It is about to be renamed to this.
        """
        if self._open and to:
            self._open.files.move(str(path), str(to))
        elif self._open:
            self._open.files.save(str(path), going=going)

    def save_command(self, command: str, folder: str) -> None:
        """A process is about to start: keep the files its command names, and list the project to see what changes."""
        if self._open:
            found = [(word, c.cwd) for c in _gate.simple_commands(command, folder) for word in (*c.words, *c.writes)]
            rows = _gate._command_rows(command, folder, Guard("auto", None, Rules(), None))
            # no program of it takes anything away, and it writes to no file whose name only the shell knows
            looks = all(row.level < 2 if row.kind == "spawn" else "$" not in row.target for row in rows)
            self._open.files.watch(found + [(word, folder) for word in _words_of(command)], looks=looks)

    def after(self, ns: dict[str, Any], *, changes: Changes | None = None, spawned: bool = False) -> list[str]:
        """End the checkpoint. Returns notes on what changed and cannot be undone.

        Args:
            ns: The namespace the code ran in.
            changes: What the evaluator saw change: what undo did not foresee is then named.
            spawned: The code started a process.
        """
        point, self._open = self._open, None
        if point is None:
            return []
        notes: builtins.list[str] = []
        point.held = 0
        before, after = (point.before, _visible(ns)) if point.before is not None else ({}, {})
        for name in dict.fromkeys([*before, *after]):
            old, new = before.get(name, MISSING), after.get(name, MISSING)
            if old is not new:
                point.names[name] = old, _reference(new), _mark(new)
                point.held += _bytes(old)
        point.before = None
        point.folder = point.folder[0], _here()
        for line in getattr(changes, "state", []):
            what, _, names = line.partition(" changed: ")
            if what != "Working directory":  # this one is put back
                point.state.append(f"{what[0].lower()}{what[1:]} {names}")
        copied = {id(image.x) for image in point.images}
        if (plots := _plots(point.images)) and any(image.changed() for image in point.images):
            _settle(plots)
        changed = {image for image in point.images if image.changed()}
        parts = {id(image.x) for image in changed if image.way is _FIGURE}
        for image in point.images if plots else ():
            if id(image.x) in parts and _plots([image]) and any(image.content["_stale_viewlims"].values()):
                # limits that were not computed yet before the call: a rewind computes them, a redo puts these back
                parts.add(id(image.content["_viewLim"]))
            elif _is_a(image.x, "matplotlib.axis", "Axis") and parts.intersection(map(id, _ticks(image.content))):
                parts.add(id(image.x))  # drawing makes more ticks like the first
        point.images = [image for image in point.images if image in changed or id(image.x) in parts]
        for image in point.images:
            image.finish()
            point.held += image.size
        modified = {name for name in (changes.modified if changes else ()) if id(after.get(name)) not in copied}
        # the evaluator also counts a name that is assigned the same object: `n = 1` again, or `x = f()` that failed
        unseen = modified - point.names.keys() - point.missed.keys() - point.bound
        if point.images:
            point.unseen = unseen
        else:
            point.missed |= dict.fromkeys(unseen, UNSEEN_TEXT)
        point.surely = point.surely | (modified & point.missed.keys())
        for name in sorted(point.surely & point.missed.keys()):
            notes.append(f"{name} was modified without an undo copy ({point.missed[name]}).")
        lost = point.files.finish()
        for e in lost[:NOTES_MAX]:
            what = "created" if not e.before else "deleted" if not e.after else "changed"
            notes.append(f"{_shown(e.path)} was {what} without an undo copy ({e.keep}).")
        if len(lost) > NOTES_MAX:
            notes.append(f"{len(lost) - NOTES_MAX} more files were changed without an undo copy.")
        gone = [e for e in point.files.entries if e.kind == "lost" and e.before]
        # and perhaps a file that undo does not see
        gone += [Entry("", "lost", before=(0, 0, 0), after=(0, 0, 0))] * point.files.blind
        for earlier in self._done if gone else ():  # it may have made the only copy that is left
            if copies := [e for e in earlier.files.only(gone) if not e.stay]:
                for e in copies:
                    e.stay = KEPT_TEXT
                self._note(earlier)
        if spawned and point.files.scan is None:
            notes.append("Files that the command changed cannot be undone: the project was not listed before it ran.")
        if point.changed():
            for group in self._undone:
                self._forget(group)
            self._undone.clear()
            self._done.append(point)
            self._note(point)
            newest = self._done[::-1]
            totals = itertools.accumulate(c.held for c in newest)
            full = [c for c, total in zip(newest, totals, strict=True) if total > self._limits["memory"]]
            if oldest := [c for c in reversed(full) if c is not point]:
                self._drop(oldest)
                notes.append(f"Undo no longer covers {', '.join(c.label for c in oldest)} (undo.memory).")
        else:
            self._forget([point])
            if point.missed:
                self._unsure[point.id] = point.missed
        return [f"note: {note}" for note in notes]

    def keep(self, folder: Path) -> None:
        """Keep the files in this folder, also after the session ends, and take up what is there already.

        So a session that is resumed can undo the file changes of an earlier process. Its objects are gone.

        Args:
            folder: The folder of this session alone, beside the folders of others: they go after `KEEP_DAYS`.
        """
        self._store, self._kept = folder, True
        _clear(folder.parent)
        weakref.finalize(self, _leave, folder, os.getpid(), most := _limits()["capture_max"])
        ids: builtins.list[int] = []
        with suppress(OSError):
            ids = sorted(int(path.name) for path in folder.glob("*") if path.name.isdecimal())
        self._ids = itertools.count(max(ids, default=0) + 1)
        for id in ids:
            with suppress(OSError, ValueError, TypeError, KeyError):  # it was undone, or a crash cut it short
                if (point := self._earlier(folder / str(id), most)).files.entries:
                    self._done.append(point)

    def _earlier(self, folder: Path, most: int) -> _Checkpoint:
        """A call of an earlier process, as `_note()` wrote it down, or `Journal` when the call did not end."""
        files = Journal(lambda: folder, None, most)
        files.earlier = True
        if ended := (folder / _NOTE).exists():
            row = json.loads((folder / _NOTE).read_text("utf-8"))
        else:
            row, *entries = map(json.loads, (folder / _LOG).read_text("utf-8").rpartition("\n")[0].splitlines())
            last = {(e[0], str(e[3])): e for e in entries}  # a file can be kept twice, and the second copy counts
            row |= {"objects": [], "files": last.values()}
        for path, kind, keep, *more in row["files"]:
            if kind == "file" and not stat.S_ISREG((_signature(keep := str(folder / Path(keep).name)) or (0,))[0]):
                kind, keep = "lost", "its copy was larger than undo.capture_max"  # or a link that somebody planted
            more = [tuple(x) if isinstance(x, list) else x for x in more[:5]]  # a later version may add to a row
            e = Entry(str(path), kind, str(keep), *more)
            if ended or kind == "moved" or not files._same(e, _signature(e.path)):
                files.entries.append(e)
        id, missed = int(folder.name), {str(name): EARLIER_TEXT for name in row["objects"]}
        self.places[id] = int(row["place"])
        return _Checkpoint(id, int(row["turn"]), str(row["label"]), files, time=float(row["time"]), missed=missed)

    def _head(self, point: _Checkpoint) -> dict[str, Any]:
        return {"turn": point.turn, "label": redact(point.label), "time": point.time, "place": self.places[point.id]}

    def _note(self, point: _Checkpoint) -> None:
        """Write down what a call did to files, for `keep()` in a later process."""
        if self._kept:
            # the names that the call made are not lost: they go with this process
            held = [name for name in point.objects() if point.names.get(name, (None,))[0] is not MISSING]
            row = self._head(point) | {"objects": held, "files": [astuple(e) for e in point.files.entries]}
            folder = self._folder() / str(point.id)
            with suppress(OSError):
                if point.files.entries:
                    _config.write_file(folder / _NOTE, json.dumps(row), private=True)
                (folder / _LOG).unlink(missing_ok=True)

    def put(self, places: Mapping[int, int]) -> None:
        """Say where calls stand in the conversation from now on, also in what a later process reads."""
        moved = {id for id, place in places.items() if self.places.get(id) != place}
        self.places.update(places)
        for point in self._done:
            if point.id in moved:
                self._note(point)

    def rewind(
        self,
        ns: dict[str, Any],
        to: int | None = None,
        *,
        force: bool = False,
        preview: bool = False,
        confirm: Callable[[str], bool] | None = None,
        report: RewindReport | None = None,
    ) -> RewindReport:
        """Put back the names, objects and files.

        Args:
            ns: The namespace.
            to: Go back to before the checkpoint with this id. None undoes the last call that changed something.
            force: Also put back what was changed since, which is otherwise left alone. After a rewind that left
                something, `redo()` first.
            preview: Only tell what would happen.
            confirm: Called with the path of each file outside the project, and of one that configures Python, git,
                the shell or ssh; it is put back when this returns True. Without it, those that an earlier process
                changed stay as they are.
            report: Filled in and returned. The caller has it also after a Ctrl-C, which can leave earlier calls done.

        Returns:
            What was restored, and what was not and why.

        Raises:
            PermissionDenied: Model code called this, and the person did not approve it.
        """
        if not preview:
            approved("undo calls of a session")
        report, way = report or RewindReport(), _Way(force, preview, confirm)
        way.conflict = f"{CONFLICT_TEXT}; {'' if preview else 'redo() and then '}{FORCE_TEXT}"
        group: builtins.list[_Checkpoint] = []
        if to is None:
            to = self._done[-1].id if self._done else 0
        for id, label in self._dropped.items():
            if id >= to > 0:
                report.add(label, why="its undo copy was dropped (undo.turns or undo.memory)")
        for missed in [missed for id, missed in self._unsure.items() if id >= to]:
            for name, why in missed.items():
                report.add(f"object {name}", why=f"it may have changed; {why}")
        if not preview:
            self._unsure = {id: missed for id, missed in self._unsure.items() if id < to}
        for point in reversed([c for c in self._done if c.id >= to > 0]):
            refused = point.files.ask(way)
            with whole():
                back = self._swap(point, ns, report, way, refused)
                for what in point.state:
                    report.add(what, why="undo does not cover it")
                if not preview:
                    self._done.pop()
                    if not group:
                        self._undone.append(group)
                    group.append(back)
                    for name in (_NOTE, _LOG) if self._kept else ():
                        with suppress(OSError):
                            (self._folder() / str(point.id) / name).unlink()
        return report

    def redo(
        self,
        ns: dict[str, Any],
        *,
        confirm: Callable[[str], bool] | None = None,
        report: RewindReport | None = None,
    ) -> RewindReport:
        """Take back the last rewind, as long as nothing else ran since. `confirm` and `report` as in `rewind()`."""
        approved("redo calls of a session")
        report = report or RewindReport()
        group = self._undone[-1] if self._undone else []
        while group:
            way = _Way(confirm=confirm)
            refused = group[-1].files.ask(way)
            with whole():
                self._done.append(self._swap(group[-1], ns, report, way, refused))
                group.pop()
                self._note(self._done[-1])
        del self._undone[-1:]
        return report

    def list(self) -> list[dict[str, Any]]:
        """The calls that can be undone, oldest first."""
        return [
            {
                "id": c.id,
                "turn": c.turn,
                "label": c.label,
                "time": c.time,
                "objects": c.objects(),
                "files": list(dict.fromkeys(_shown(e.path) for e in c.files.entries)),
                "lost": sorted([*c.missed, *c.state, *(_shown(e.path) for e in c.files.entries if e.stays())]),
            }
            for c in self._done
        ]

    # ---- the parts

    def _save_objects(self, point: _Checkpoint, reading: Reading) -> None:
        point.surely = reading.surely
        for name, column in reading.changed.items():
            self._save_object(point, name, reading.find(name), column)

    def _save_object(self, point: _Checkpoint, name: str, x: Any, column: bool) -> None:
        """Copy the content of an object and of the objects in it, all or nothing; those in cells last, if they fit."""
        images: list[_Image] = []
        cells: list[Any] = []
        whole = 0  # how many images there are without those of cells
        seen = {id(image.x) for image in point.images}
        limit = min((self._limits["capture_max"], "capture_max"), (self._limits["memory"] - point.held, "memory"))
        left = limit[0]
        todo = [x]
        while todo or cells:
            if not todo:
                todo, cells, whole = cells, [], whole or len(images)
            x = todo.pop()
            if type(x) in _FIXED or x is MISSING or id(x) in seen:
                continue
            seen.add(id(x))
            try:
                way = _how(x) if preimage.find(type(x)) is preimage.__wrapped__ else _CUSTOM
                if isinstance(way, str):
                    point.missed.setdefault(name, f"{type(x).__name__}: {way}")
                    continue
                if way is None:
                    continue
                new_column = column and way.put is _put_fields and not images  # copies nothing
                size = 0 if new_column else way.size(x)
                left -= size
                if left < 0:
                    over = _megabytes(size) if 2 * size > limit[0] else f"it holds more than {len(images):,} objects"
                    point.missed[name] = f"{over}, larger than undo.{limit[1]}"
                    if not whole:
                        return
                    point.missed[name] = f"the objects in its cells: {point.missed[name]}"
                    point.surely.discard(name)  # it has a copy, but for these
                    del images[whole:]
                    break
                image = _Image(x, way, name, size)
                if image.content is None:  # so says the registered function
                    continue
                images.append(image)
                todo += way.parts(image.content)
                cells += [] if new_column else way.cells(image.content)
                # what a subclass adds, such as the mask of an array; the file of a memory map is no content
                known = way.put in (_put_fields, _put_drawn, _put_class, _CUSTOM.put)
                fields = None if known else getattr(x, "__dict__", None)
                if fields is not None and fields is not x and "_mmap" not in fields:
                    images.append(_Image(x, _ATTRIBUTES, name))
                    todo += fields.values()
            except Exception as error:  # the object's own code failed; the call must run all the same
                point.missed.setdefault(name, f"{type(x).__name__}: copying it failed with {type(error).__name__}")
                continue
        point.images += images
        point.held += sum(image.size for image in images)

    def _swap(
        self, point: _Checkpoint, ns: dict[str, Any], report: RewindReport, way: _Way, refused: set[str]
    ) -> _Checkpoint:
        """Undo a call, and return the record that does it again."""
        report.checkpoints.append(point.id)
        back = _Checkpoint(point.id, point.turn, point.label, point.files, time=point.time)
        back.missed, back.held, back.unseen, back.state = point.missed, point.held, point.unseen, point.state
        failed = {name: f"it may have changed; {why}" for name, why in point.missed.items()}
        done: dict[str, str] = {}
        marks = {name: _mark(ns.get(name)) for name in point.unseen}
        home, left = point.folder
        going = home != left and (way.force or way.here in (home, left))
        back.folder = way.here if going else left, home
        if going and (way.preview or _enter(home)):  # first: the call may have made the folder
            way.here = home
        restored, lost, back.files = point.files.undo(way, refused)
        if going and way.here != home and _enter(home):  # the folder is there again
            way.here = home
        if home != left:
            why = "" if way.here == home else "it does not exist" if going else way.conflict
            report.add("working directory", "would be restored" if way.preview else "restored", why=why)
        images, names, entries = back.rest
        entries += [e for e in point.files.entries if lost.get(e.path, SINCE_TEXT) != SINCE_TEXT]
        # everything is compared, and copied for a redo, before anything is put back: objects can share their content
        as_left = {
            n for n, (_, new, mark) in point.names.items() if (x := ns.get(n, MISSING)) is new() and _mark(x) == mark
        }
        ready: builtins.list[tuple[_Image, _Image]] = []
        for image in point.images:
            try:
                again_too = id(image.x) in way.left
                if not (way.force or again_too or image.current()):
                    failed[image.label] = way.conflict
                    images.append(image)
                elif way.preview:
                    kept = again_too and image.way is not _CUSTOM  # that one is put back whatever happened to it
                    done[image.label] = "would be restored" + UNLESS_TEXT * kept
                    way.left[id(image.x)] = None
                else:
                    ready.append((image, _Image(image.x, image.way, image.label, image.size)))
            except Exception as error:  # one item that fails never stops the rest
                failed[image.label] = f"{type(error).__name__}: {error}"
                images.append(image)
        for image, again in ready:
            try:
                image()
            except Exception as error:
                failed[image.label] = f"{type(error).__name__}: {error}"
                images.append(image)
                continue
            if again.content is not None:
                back.images.append(again)
            done[image.label] = "restored"
        _settle(_plots(back.images))
        for image in back.images:
            image.finish()
        for label in done.keys() & failed.keys():
            failed[label] = f"only in part: {failed[label]}"
        for name, sign in marks.items():
            if way.preview:
                failed[name] = f"{UNSEEN_TEXT}, unless it shares its content with an object that is restored"
            elif sign == _mark(ns.get(name)):  # else a restored object shares its content
                failed[name] = UNSEEN_TEXT
        for name, (old, new, mark) in point.names.items():
            now = way.left.get(name, ns.get(name, MISSING))
            # in a preview, the object still has what the later calls left in it
            same = name in as_left or (now is new() and (name in way.left or id(now) in way.left))
            if not (way.force or now is old or same):
                failed[name], names[name] = way.conflict, (old, new, mark)
                continue
            if same and _workspace.sampled(mark):
                way.sampled.add(name)
            if way.preview:
                done[name], way.left[name] = "would be removed" if old is MISSING else "would be restored", old
                failed.pop(name, None)
                continue
            if old is MISSING:
                ns.pop(name, None)
            else:
                ns[name] = old
            back.names[name] = now, _reference(old), _mark(old)
            done[name] = "removed (created by the call)" if old is MISSING else "restored"
            failed.pop(name, None)
        for name in done.keys() & way.sampled:
            done[name] = f"{done[name]} ({SAMPLED_TEXT})".replace(") (", "; ")
        back.images += point.rest[0]
        back.names |= point.rest[1]
        # what a rewind left half done goes back to what it was before the call
        half = {e.path for e in point.rest[2] if e.kind not in ("lost", "moved")}
        back.files.entries = [e for e in back.files.entries if e.path not in half] + point.rest[2]
        for about, objects, files in (("how", done, restored), ("why", failed, lost)):
            items = [(f"object {name}", said) for name, said in objects.items()]
            for item, said in [*items, *((f"file {_shown(path)}", said) for path, said in files.items())]:
                report.add(item, **{about: said})
        return back

    def _drop(self, points: builtins.list[_Checkpoint]) -> None:
        self._dropped |= {c.id: c.label for c in points}
        self._done = [c for c in self._done if c not in points]
        self._forget(points)

    def _forget(self, points: Iterable[_Checkpoint]) -> None:
        for point in points if self._store else ():
            shutil.rmtree(self._folder() / str(point.id), ignore_errors=True)

    def _folder(self) -> Path:
        """Where kept files are. Without `keep()` it is removed when the session ends."""
        if self._store is None:
            self._store = _config.sessions_dir() / "undo" / secrets.token_hex(6)
            _clear(self._store.parent)
            weakref.finalize(self, _leave, self._store, os.getpid())
        return self._store


_NOTE = "undo.json"  # what one call did to files, beside their old content
_LOG = "undo.jsonl"  # the same while the call runs, a line for each file


@contextmanager
def whole() -> Iterator[None]:
    """A Ctrl-C waits until the block has ended."""
    before = signal.getsignal(signal.SIGINT)
    if threading.current_thread() is not threading.main_thread() or not callable(before):
        yield
        return
    pressed: list[Any] = []
    signal.signal(signal.SIGINT, lambda *args: pressed.append(args))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)
        if pressed:
            before(*pressed[0])


def _clear(shared: Path) -> None:
    """Remove the kept files of sessions that nobody used for long, and what a crash left."""
    found: list[Path] = []
    with suppress(OSError):  # it cannot be read
        found = list(shared.glob("*"))
    for old in found:
        with suppress(OSError):  # another session removes them too
            if old.stat().st_mtime < time.time() - KEEP_DAYS * 86400:
                shutil.rmtree(old, ignore_errors=True)


def _leave(folder: Path, pid: int, most: int | None = None) -> None:
    """At the end of a session, remove its kept files: all, or those above a size, whose originals may be deleted."""
    if os.getpid() == pid:  # not at the exit of a forked child
        with trusted(), suppress(OSError):  # Python may free a session while agent code runs
            if most is None:
                shutil.rmtree(folder, ignore_errors=True)
            for file in folder.glob("*/*"):
                if most is not None and file.stat().st_size > most:
                    file.unlink()


def _limits() -> dict[str, int]:
    return {name: _config.get(f"undo.{name}") for name in ("capture_max", "memory", "turns")}


def approved(what: str) -> None:
    """Model code may change what a session did or remembers only when a person says yes."""
    if _lane.in_agent():
        from ._tools import gated

        gated("rewind", {}, lambda: None, level=4, summary=what)


def uncovered(reading: Reading) -> dict[str, str]:
    """The objects that code changes for sure and undo will not be able to put back, and why."""
    trial = Checkpoints()
    trial._limits = _limits()
    point = _Checkpoint(0, 0, "", Journal(Path, None, 0))
    point.surely = reading.surely
    for name, column in reading.changed.items():
        known = len(point.images)
        trial._save_object(point, name, reading.find(name), column)
        for image in point.images[known:]:
            image.content = None  # only the reasons count: a question holds one object's copy at a time
    return {name: why for name, why in sorted(point.missed.items()) if name in point.surely}


def _visible(ns: Mapping[str, Any]) -> dict[str, Any]:
    return {name: x for name, x in dict(ns).items() if not name.startswith("__")}  # a copy: threads may add names


_GONE: Any = object()  # stands for an object that no longer exists, and is no value of any name


def _reference(x: Any) -> Callable[[], Any]:
    """The object, without keeping a large one alive when that is possible."""
    try:
        found = weakref.ref(x)
    except TypeError:
        return lambda: x
    return lambda: _GONE if (y := found()) is None else y


def _mark(x: Any) -> Any:
    """What shows later that somebody changed an object in place, without a reference to it. None: nothing does."""
    if isinstance(x, types.ModuleType) or _in_figure(x):  # an import of a part of it is no change, nor is drawing
        return None
    try:
        sign = _workspace._signature(x)
        if "_mgr" in getattr(x, "__dict__", ()):  # undo gives pandas the same index as another object
            sign = sign[0], [(id(axis._id), list(axis.names)) for axis in x._mgr.axes], sign[2]
        return sign
    except Exception:  # an object may refuse anything
        return None


def _here() -> str:
    try:
        return os.getcwd()
    except OSError:  # it was deleted
        return ""


def _enter(folder: str) -> bool:
    with suppress(OSError):
        os.chdir(folder)
        return True
    return False


def _shown(path: str) -> str:
    """A path as a person names it: below the working directory, relative."""
    try:
        return path.replace(os.path.realpath(_config.working_dir()) + os.sep, "")
    except OSError:  # it was removed, perhaps by the undo itself
        return path


def _words_of(text: str) -> list[str]:
    """What may be a path in a text, also after `=`. A `/`, `~` or `..` alone names no file."""
    words = re.findall(r"""[^\s'"`;|&<>()]+""", f"{text} {text.replace('=', ' ')}")
    return [word for word in words if word.strip("./~")]


def _named_in(code: str, ns: Mapping[str, Any]) -> list[str]:
    """Strings in the code and paths its names hold: the files a compiled writer may change."""
    words: list[str] = []
    for node in ast.walk(parse(code) or ast.Module([], [])):
        value: Any = None
        if isinstance(node, ast.Constant):
            value = node.value
        elif isinstance(node, ast.Name):
            value = ns.get(node.id)
        if isinstance(value, str | os.PathLike) and 1 < len(text := os.fspath(value)) < 1000:
            words += [text, *_words_of(text)]
    return list(dict.fromkeys(words))
