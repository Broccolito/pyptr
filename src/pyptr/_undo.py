"""Undo of what a call did: names, objects changed in place, and files.

A checkpoint holds the old bindings of the namespace, the old content of the objects the code can change, and a
journal with the old content of each file, kept before its first change. What cannot be put back is named.
"""

from __future__ import annotations

import ast
import builtins
import collections
import collections.abc
import itertools
import json
import os
import re
import secrets
import shutil
import stat
import sys
import threading
import time
import types
import weakref
import zlib
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import astuple, dataclass, field
from glob import iglob
from operator import is_
from pathlib import Path
from typing import Any, NamedTuple

from . import _config, _lane
from ._describe import nbytes
from ._errors import PyptrError
from ._gate import MISSING, Folders, Guard, Reading, Rules, is_inside, parse, read_code, real_path, secret_file, trusted
from ._redact import redact
from ._typed import typed

CONFLICT_TEXT = "conflict: changed after the checkpoint (kept current)"
OUTSIDE_TEXT = "outside the project, and nobody confirmed it"
UNLESS_TEXT = ", unless it was changed between the calls"
EARLIER_TEXT = "an earlier Python process held it"

# ---------------------------------------------------------------- objects


class How(NamedTuple):
    """How the content of one type is saved and put back into the same object."""

    copy: Callable[[Any], Any]
    put: Callable[[Any, Any], None]
    same: Callable[[Any, Any], bool]  # whether an object still has this content
    parts: Callable[[Any], Iterable[Any]] = lambda content: ()  # the objects in a content
    size: Callable[[Any], int] = lambda x: 4000 + 64 * len(x)  # bytes to copy, or what takes as long
    mark: Callable[[Any], Any] | None = None  # a small stand-in for the content; None: a copy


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


def _slots(cls: type) -> set[str]:
    named = [vars(c).get("__slots__", ()) for c in cls.__mro__]
    return {s for names in named for s in ((names,) if isinstance(names, str) else names)} - {"__dict__", "__weakref__"}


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
        a[...] = old

    if not x.flags.writeable:
        return None
    return How(
        lambda a: a.copy(order="K"), put, lambda a, old: mark(a) == mark(old), size=lambda a: a.nbytes, mark=mark
    )


def _pandas(x: Any) -> How:
    pandas: Any = sys.modules["pandas"]
    lazy = int(pandas.__version__.partition(".")[0]) >= 3 or pandas.options.mode.copy_on_write is True

    def same(x: Any, old: dict[str, Any]) -> bool:
        old_manager, manager = old["_mgr"], x._mgr
        if not _same_dict(x.attrs, old["_attrs"]):
            return False
        if not all(a.is_(b) and a.names == b.names for a, b in zip(manager.axes, old_manager.axes, strict=True)):
            return False
        if not lazy:  # a copy may hold the same columns in fewer blocks
            return bool(manager.equals(old_manager))
        return [id(b.refs) for b in manager.blocks] == [id(b.refs) for b in old_manager.blocks]

    return How(
        lambda x: dict(vars(x.copy(deep=not lazy))) | {"_attrs": dict(x.attrs)},
        _put_fields,
        same,
        lambda content: content["_attrs"].values(),
        _bytes,
    )


def _polars(x: Any) -> How:
    def same(x: Any, old: dict[str, Any]) -> bool:
        return bool(x.equals(x._from_pydf(old["_df"]) if "_df" in old else x._from_pyseries(old["_s"])))

    return How(lambda x: dict(vars(x.clone())), _put_fields, same, size=_bytes)


def _tensor(x: Any) -> How:
    torch: Any = sys.modules["torch"]

    def put(x: Any, old: Any) -> None:
        with torch.no_grad():
            x.set_(old.clone()) if x.shape != old.shape else x.copy_(old)

    def mark(x: Any) -> Any:
        flat = x.detach().cpu().contiguous().reshape(-1)
        return x.shape, x.dtype, zlib.crc32(flat.view(torch.uint8).numpy())

    return How(lambda x: x.detach().clone(), put, lambda x, old: mark(x) == mark(old), size=_bytes, mark=mark)


def _generator(x: Any) -> How:
    def put(x: Any, old: Any) -> None:
        x.bit_generator.state = old

    return How(
        lambda x: x.bit_generator.state, put, lambda x, old: repr(x.bit_generator.state) == repr(old), size=lambda x: 0
    )


_FIXED = frozenset({int, float, str, bool, type(None), bytes, complex, range, slice, frozenset})
_FIXED_NAMES = """
functools.partial enum.Enum datetime.date datetime.time datetime.timedelta datetime.tzinfo decimal.Decimal
fractions.Fraction pathlib.PurePath re.Pattern re.Match weakref.ReferenceType weakref.ref numpy.generic numpy.dtype
numpy.ufunc pandas.Index pandas.Timestamp pandas.Timedelta polars.LazyFrame polars.Expr pyarrow.Table pyarrow.Array
pyarrow.ChunkedArray pyptr.Peter
"""


_HEAP_TYPE = 1 << 9  # the flag of classes made by a `class` statement


@typed
def _how(x: Any) -> How | str | None:
    """How to save an object, None for one that never changes, or why it cannot be saved."""
    compiled = any(not c.__flags__ & _HEAP_TYPE for c in type(x).__mro__[:-1])  # it has content we cannot see
    if compiled or isinstance(x, collections.abc.Iterator) or not (hasattr(x, "__dict__") or _slots(type(x))):
        return "its content cannot be copied"
    return How(
        _fields,
        _put_fields,
        lambda x, old: _same_dict(_fields(x), old),
        dict.values,
        lambda x: 4000 + 64 * len(_fields(x)),
    )


def _always(way: How | None) -> Callable[[Any], How | None]:
    return lambda x: way


_FUNCTIONS = (types.FunctionType, types.BuiltinFunctionType, types.MethodType, types.MethodWrapperType)
_how.register(*_FIXED, *_FIXED_NAMES.split(), *_FUNCTIONS)(_always(None))
_how.register(types.ModuleType, types.SimpleNamespace)(
    _always(How(_fields, _put_fields, lambda x, old: _same_dict(_fields(x), old), size=lambda x: 0))
)
_how.register(type)(
    _always(
        How(
            _own,
            _put_class,
            lambda x, old: _same_dict(_own(x), old),
            lambda content: [value for value in content.values() if type(value) in (list, dict, set)],
            lambda x: 0,
        )
    )
)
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
        return bool(self.way.mark(self.x) == self.after if self.way.mark else self.way.same(self.x, self.after))


@typed
def preimage(obj: Any) -> Callable[[], None] | None:
    """The content of an object now, for undo.

    Register a function for your own class, `@pyptr.preimage.register("package.Class")`, when undo cannot copy it
    or copies too much.

    Args:
        obj: Any object.

    Returns:
        A function that puts the content back into the same object, or None when the object never changes or
        cannot be copied. The objects inside it are not copied.

    Examples:
        >>> x = [1, 2]
        >>> restore = preimage(x)
        >>> x.append(3)
        >>> restore()
        >>> x
        [1, 2]
    """
    way = _how(obj)
    return _Image(obj, way) if isinstance(way, How) else None


def _bytes(x: Any) -> int:
    """About how much memory an object holds."""
    with suppress(Exception):
        return nbytes(x) or 64
    return 64


def _megabytes(n: float) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:,.0f} MB"


# ---------------------------------------------------------------- files

SCAN_MAX = 5_000  # files in one inventory
NOTES_MAX = 10  # files that the notes on one call name
NAMED_MAX = 1_000  # files that one word of a command names
_SKIP = {".git", ".hg", ".pyptr", ".venv", "venv", "node_modules", "__pycache__", ".ipynb_checkpoints"}
KEEP_DAYS = 30  # how long the kept files of a session stay
_DATABASES = (".db", ".sqlite", ".sqlite3", ".duckdb")  # a copy of an open database is not a database

Sig = tuple[int, int, int] | None  # mode, size, time; None: no such file


@dataclass(slots=True)
class Entry:
    """One change of a file, in order."""

    path: str
    kind: str  # file, dir, symlink, absent, moved, lost
    keep: str = ""  # the kept copy, the link's target, the old name, or why there is none
    before: Sig = None
    after: Sig = None

    def places(self) -> tuple[str, ...]:
        """The files that change when this is undone."""
        return () if self.kind == "lost" else (self.path, self.keep) if self.kind == "moved" else (self.path,)


def _signature(path: str) -> Sig:
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return None
    return (st.st_mode, 0, 0) if stat.S_ISDIR(st.st_mode) else (st.st_mode, st.st_size, st.st_mtime_ns)


def _is_folder(sig: Sig) -> bool:
    return sig is not None and stat.S_ISDIR(sig[0])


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


def _inventory(root: str | None) -> dict[str, Sig]:
    """The signatures of the project's files, breadth first, at most about SCAN_MAX."""
    found: dict[str, Sig] = {}
    folders = [root] if root else []
    for folder in folders:
        with suppress(OSError), os.scandir(folder) as entries:
            for e in itertools.islice(entries, SCAN_MAX + 1 - len(found)):
                if e.is_dir(follow_symlinks=False):
                    if e.name not in _SKIP:
                        folders.append(e.path)
                elif e.is_file(follow_symlinks=False):
                    st = e.stat(follow_symlinks=False)
                    found[e.path] = (st.st_mode, st.st_size, st.st_mtime_ns)
        if len(found) >= SCAN_MAX or len(folders) > SCAN_MAX:
            break
    return found


@dataclass
class _Way:
    """How a rewind or a redo goes."""

    force: bool = False
    preview: bool = False
    confirm: Callable[[str], bool] | None = None  # asks about a file outside the project
    left: dict[Any, Any] = field(default_factory=dict)  # in a preview, what undoing the later calls would leave


class Journal:
    """What one call did to files, in order. It is undone backwards."""

    def __init__(self, store: Callable[[], Path], root: str | None, copy_max: int) -> None:
        self.store, self.root, self.copy_max = store, root, copy_max
        self.left = copy_max  # bytes that may still be copied where the system cannot share them
        self.entries: list[Entry] = []
        self.seen: dict[str, Entry] = {}
        self.linked: set[str] = set()  # kept by a link: safe only while the file itself is gone
        self.pending: dict[int, Entry] = {}  # announced renames by thread; see _settle
        self.earlier = False  # an earlier process wrote it, and such a file can be forged
        self.scan: dict[str, Sig] | None = None  # the project before a command or a compiled writer ran
        self.started = time.time_ns()
        self.lock = threading.RLock()

    def save(self, path: str, *, going: bool = False) -> None:
        """Keep a file as it is now. `going`: it is about to be deleted or replaced, not changed in place."""
        with self.lock:
            self._settle(threading.get_ident())
            if old := self.seen.get(path):
                if path in self.linked and not going and os.path.lexists(path) and os.path.samefile(path, old.keep):
                    # the delete did not happen, and now the file is edited
                    self.linked.discard(path)
                    old.kind, old.keep = self._keep(path, going)
                return
            entry = Entry(path, "absent", before=_signature(path))
            if entry.before:
                mode = entry.before[0]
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
            self.seen[path] = entry
            self.entries.append(entry)

    def move(self, old: str, new: str) -> None:
        """`old` is about to be renamed to `new`."""
        if not os.path.lexists(old):
            return  # it will fail
        with self.lock:
            self.save(new, going=True)
            made_here = old in self.seen and self.seen[old].kind == "absent" and os.path.isfile(old)
            if not made_here:  # else a temporary file is put in place, and only `new` changes
                self.pending[threading.get_ident()] = Entry(new, "moved", old)

    def _settle(self, thread: int) -> None:
        """The hook runs before the rename; whether it happened is known at the thread's next step."""
        entry = self.pending.pop(thread, None)
        if entry and not os.path.lexists(entry.keep):
            self.entries.append(entry)
            self.seen.clear()  # both names mean something else now; later changes are kept afresh

    def _keep(self, path: str, going: bool) -> tuple[str, str]:
        try:
            st = os.stat(path)
            self.store().mkdir(mode=0o700, parents=True, exist_ok=True)
            blob = str(self.store() / secrets.token_hex(8))
            if going and st.st_nlink == 1:
                with suppress(OSError):  # another file system
                    os.link(path, blob)
                    self.linked.add(path)
                    return "file", blob
            if not _clone(path, blob):
                if st.st_size > self.left:
                    return "lost", f"{_megabytes(st.st_size)}, more than undo.capture_max leaves for this call"
                self.left -= st.st_size
                shutil.copyfile(path, blob)
            return "file", blob
        except (OSError, PyptrError) as error:  # an operation goes on also when its undo copy fails
            return "lost", getattr(error, "strerror", None) or type(error).__name__

    def watch(self, words: Iterable[str], folder: str) -> None:
        """Something runs that announces no changes: list the project once, and keep the files that the words name."""
        with self.lock:
            if self.scan is None:
                self.scan = _inventory(self.root)
            ends = []
            for word in words:
                found: list[str] = []
                with suppress(ValueError):  # no path
                    found = list(itertools.islice(iglob(os.path.expanduser(word), root_dir=folder), NAMED_MAX))
                for path in (os.path.join(folder, name) for name in found or [word]):
                    if os.path.isfile(path):
                        self.save(os.path.realpath(path))
                    elif len(word) > 2 and ("." in word or "/" in word):
                        ends.append(word.removeprefix("."))  # "out/x.h5", ".h5": the end of a computed path
            for path in self.scan if ends else ():
                if path.endswith(tuple(ends)):
                    self.save(path)

    def finish(self) -> list[tuple[str, str, str]]:
        """Close the journal. The net changes as (created, changed, deleted or moved; path; why it cannot be undone)."""
        with self.lock:
            for thread in list(self.pending):
                self._settle(thread)
            if self.scan is not None:
                self._compare(self.scan, _inventory(self.root))
        moves = [e for e in self.entries if e.kind == "moved"]
        new = [e.path for e in self.entries if e.kind == "absent" and not moves and _is_folder(_signature(e.path))]
        for folder in new:  # what compiled code put into a new folder
            inside = (os.path.join(top, name) for top, dirs, files in os.walk(folder) for name in dirs + files)
            found = list(itertools.islice(inside, SCAN_MAX + 1))
            for path in found if len(found) <= SCAN_MAX else ():
                if path not in self.seen:
                    self.seen[path] = Entry(path, "absent")
                    self.entries.append(self.seen[path])
        moved = {e.path for e in moves}
        rows = [("moved", f"{e.keep} -> {e.path}", "") for e in moves]
        first: dict[str, Entry] = {}
        for e in self.entries:
            e.after = _signature(e.path)
            if e.kind != "moved" and e.path not in moved:
                first.setdefault(e.path, e)
        for e in first.values():
            if e.after != e.before:
                what = "created" if not e.before else "deleted" if not e.after else "changed"
                rows.append((what, e.path, e.keep if e.kind == "lost" else ""))
        for e in self.entries:
            if e.after == e.before and e.kind == "file" and not moves:
                with suppress(OSError):
                    os.unlink(e.keep)
        self.entries = [e for e in self.entries if e.after != e.before or (moves and e.kind != "lost")]
        return rows

    def _compare(self, before: dict[str, Sig], now: dict[str, Sig]) -> None:
        """Add the changes that nobody announced. A new file is only removed later when the first list was complete."""
        complete = len(before) < SCAN_MAX
        known = {p for e in self.entries for p in (e.path, e.kind == "moved" and e.keep) if p}
        folders = tuple(p + os.sep for p in known)
        for path in sorted(before.keys() | now.keys()):
            if before.get(path) != now.get(path) and path not in known and not path.startswith(folders):
                if old := before.get(path):
                    self.entries.append(Entry(path, "lost", "it was changed by a command or compiled code", old))
                elif complete:
                    self.entries.append(Entry(path, "absent"))
                elif (found := now[path]) and found[2] >= self.started:
                    self.entries.append(Entry(path, "lost", "the project is too large to tell who made it"))

    def undo(self, way: _Way) -> tuple[dict[str, str], dict[str, str], Journal]:
        """Put everything back. What was restored, what was not and why, and the journal that does it again."""
        redo = Journal(self.store, None, self.copy_max)
        redo.earlier = self.earlier

        def now(path: str) -> Sig:
            return way.left.get(path, _signature(path))

        later = {e.path for e in self.entries if not way.force and now(e.path) != e.after}
        places, refused = Folders(_config.project_root()), set()
        for path in dict.fromkeys(p for e in self.entries if e.path not in later for p in e.places()):
            real = real_path(path, link=True)
            kind = places.of(real)
            ours = kind in ("project", "temp") or (kind == "protected" and is_inside(real, [places.root or ""]))
            if not (ours or (way.preview or way.confirm(path) if way.confirm else not self.earlier)):
                refused.add(path)
        done: dict[str, str] = {}
        failed: dict[str, str] = {}
        for e in reversed(self.entries):
            why = CONFLICT_TEXT if e.path in later else e.keep if e.kind == "lost" else ""
            why = why or OUTSIDE_TEXT * (not refused.isdisjoint(e.places()))
            why = why or (f"{e.keep} exists" if e.kind == "moved" and now(e.keep) else "")
            again = "would be removed" if e.kind == "absent" else "would be restored"
            try:
                done[e.path] = why or (again if way.preview else self._restore(e, redo))
            except Exception as error:  # one file that fails never stops the rest
                why = str(getattr(error, "strerror", None) or error)
            if why:
                failed[e.path] = why
            elif way.preview:
                way.left |= {e.keep: now(e.path)} if e.kind == "moved" else {}
                way.left[e.path] = e.before
        redo.finish()
        return {path: how for path, how in done.items() if path not in failed}, failed, redo

    def _restore(self, e: Entry, redo: Journal) -> str:
        if e.kind == "moved":
            redo.move(e.path, e.keep)
            os.rename(e.path, e.keep)
            return f"moved back to {e.keep}"
        now = _signature(e.path)
        if now == e.before:
            return "restored"
        redo.save(e.path, going=True)
        if e.kind == "dir" and e.before and now and stat.S_ISDIR(now[0]):
            os.chmod(e.path, stat.S_IMODE(e.before[0]))
            return "restored"
        if now and stat.S_ISDIR(now[0]):
            os.rmdir(e.path)
        elif now and e.kind != "file":
            os.unlink(e.path)
        if e.kind == "absent" or not e.before:
            return "removed (created by the call)"
        os.makedirs(os.path.dirname(e.path), exist_ok=True)
        if e.kind == "dir":
            os.mkdir(e.path)
            os.chmod(e.path, stat.S_IMODE(e.before[0]))
        elif e.kind == "symlink":
            os.symlink(e.keep, e.path)
            if os.utime in os.supports_follow_symlinks:  # so that the call before finds its link unchanged
                os.utime(e.path, ns=(e.before[2], e.before[2]), follow_symlinks=False)
        else:
            new = f"{e.path}.pyptr-{os.getpid()}"
            try:
                if not _clone(e.keep, new):
                    shutil.copyfile(e.keep, new)
                os.chmod(new, stat.S_IMODE(e.before[0]))
                os.utime(new, ns=(e.before[2], e.before[2]))
                os.replace(new, e.path)
            finally:
                Path(new).unlink(missing_ok=True)
        return "restored"


# ---------------------------------------------------------------- checkpoints


@dataclass
class RewindReport:
    """What a rewind or a redo did, by item ("object df", "file out.csv")."""

    restored: dict[str, str] = field(default_factory=dict)
    not_restored: dict[str, str] = field(default_factory=dict)  # item: why
    checkpoints: list[int] = field(default_factory=list)  # their ids

    def __str__(self) -> str:
        lost = [f"{item}: not restored ({why})" for item, why in self.not_restored.items()]
        return "\n".join([*lost, *(f"{item}: {how}" for item, how in self.restored.items())]) or "Nothing to undo."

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
    names: dict[str, tuple[Any, Callable[[], Any]]] = field(default_factory=dict)  # name: (old, the one that followed)
    images: list[_Image] = field(default_factory=list)
    custom: list[tuple[str, Any, Callable[[], None]]] = field(default_factory=list)  # from a registered `preimage`
    missed: dict[str, str] = field(default_factory=dict)  # name: why it cannot be undone
    surely: set[str] = field(default_factory=set)  # names whose objects the code changes for sure
    held: int = 0  # bytes
    rest: tuple[list[_Image], dict[str, Any], list[Entry]] = field(default_factory=lambda: ([], {}, []))
    # what a rewind left as it was; a redo takes it up, so that `rewind(force=True)` can follow

    def changed(self) -> bool:
        lost = self.surely & self.missed.keys()
        return bool(self.names or self.images or self.custom or self.files.entries or lost)

    def objects(self) -> builtins.list[str]:
        return sorted({*self.names, *(image.label for image in self.images), *(name for name, *_ in self.custom)})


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
        files = Journal(
            lambda: self._folder() / str(id), str(root.resolve()) if root else None, self._limits["capture_max"]
        )
        self.places[id] = self.position
        self._open = point = _Checkpoint(id, turn, label, files, None if code is None else _visible(ns))
        if code and (reading := read_code(code, Guard("auto", root, Rules(), None), ns)):
            self._save_objects(point, reading)
            if reading.writes_unseen:
                files.watch(_named_in(code, ns), os.getcwd())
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
            self._open.files.watch(_words_of(command), folder)

    def after(self, ns: dict[str, Any], *, spawned: bool = False) -> list[str]:
        """End the checkpoint. Returns notes on what changed and cannot be undone."""
        point, self._open = self._open, None
        if point is None:
            return []
        notes: builtins.list[str] = []
        point.held = 0
        before, after = (point.before, _visible(ns)) if point.before is not None else ({}, {})
        for name in dict.fromkeys([*before, *after]):
            old, new = before.get(name, MISSING), after.get(name, MISSING)
            if old is not new:
                point.names[name] = old, _reference(new)
                point.held += _bytes(old)
        point.before = None
        point.images = [image for image in point.images if image.changed()]
        for image in point.images:
            image.finish()
            point.held += image.size
        for name in sorted(point.surely & point.missed.keys()):
            notes.append(f"{name} was modified without an undo copy ({point.missed[name]}).")
        lost = [
            f"{_shown(path)} was {what} without an undo copy ({why})" for what, path, why in point.files.finish() if why
        ]
        notes += [f"{text}." for text in lost[:NOTES_MAX]]
        if len(lost) > NOTES_MAX:
            notes.append(f"{len(lost) - NOTES_MAX} more files were changed without an undo copy.")
        if spawned and point.files.scan is None:
            notes.append("Files that the command changed cannot be undone: the project was not listed before it ran.")
        if point.changed():
            for group in self._undone:
                self._forget(group)
            self._undone.clear()
            self._done.append(point)
            self._note(point)
            extra = sum(c.held for c in self._done) - self._limits["memory"]
            freed = [0, *itertools.accumulate(c.held for c in self._done[:-1])]
            old_ones = [c for c, before_it in zip(self._done, freed, strict=True) if before_it < extra][
                : len(freed) - 1
            ]
            if old_ones:
                self._drop(old_ones)
                notes.append(f"Undo no longer covers {', '.join(c.label for c in old_ones)} (undo.memory).")
        else:
            self._forget([point])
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
        ids = sorted(int(path.name) for path in folder.glob("*") if path.name.isdecimal())
        self._ids = itertools.count(max(ids, default=0) + 1)
        for id in ids:
            with suppress(OSError, ValueError, TypeError, KeyError):  # it was undone, or a crash cut it short
                self._done.append(self._earlier(folder / str(id), most))

    def _earlier(self, folder: Path, most: int) -> _Checkpoint:
        """A call of an earlier process, as `_note()` wrote it down."""
        row, files = json.loads((folder / _NOTE).read_text("utf-8")), Journal(lambda: folder, None, most)
        files.earlier = True
        for path, kind, keep, before, after in row["files"]:
            if kind == "file" and not stat.S_ISREG((_signature(keep := str(folder / Path(keep).name)) or (0,))[0]):
                kind, keep = "lost", "its copy was larger than undo.capture_max"  # or a link that somebody planted
            files.entries.append(Entry(str(path), kind, str(keep), before and tuple(before), after and tuple(after)))
        id, missed = int(folder.name), {str(name): EARLIER_TEXT for name in row["objects"]}
        self.places[id] = int(row["place"])
        return _Checkpoint(id, int(row["turn"]), str(row["label"]), files, time=float(row["time"]), missed=missed)

    def _note(self, point: _Checkpoint) -> None:
        """Write down what a call did to files, for `keep()` in a later process."""
        if self._kept and point.files.entries:
            row = {"turn": point.turn, "label": redact(point.label), "time": point.time, "place": self.places[point.id]}
            held = [
                name for name in point.objects() if point.names.get(name, (None,))[0] is not MISSING
            ]  # not new ones
            row |= {"objects": held, "files": [astuple(e) for e in point.files.entries]}
            with suppress(OSError):
                _config.write_file(self._folder() / str(point.id) / _NOTE, json.dumps(row), private=True)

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

        Returns:
            What was restored, and what was not and why.

        Raises:
            PermissionDenied: Model code called this, and the person did not approve it.
        """
        if not preview:
            _approved("undo calls of a session")
        report, group, way = RewindReport(), [], _Way(force, preview, confirm)
        if to is None:
            to = self._done[-1].id if self._done else 0
        for id, label in self._dropped.items():
            if id >= to > 0:
                report.add(label, why="its undo copy was dropped (undo.turns or undo.memory)")
        try:
            for point in reversed([c for c in self._done if c.id >= to > 0]):
                back = self._swap(point, ns, report, way)
                if not preview:
                    self._done.pop()
                    group.append(back)
                    if self._kept:
                        with suppress(OSError):
                            (self._folder() / str(point.id) / _NOTE).unlink()
        finally:  # also after a Ctrl-C at a question
            if group:
                self._undone.append(group)
        return report

    def redo(self, ns: dict[str, Any], *, confirm: Callable[[str], bool] | None = None) -> RewindReport:
        """Take back the last rewind, as long as nothing else ran since. `confirm` is that of `rewind()`."""
        _approved("redo calls of a session")
        report = RewindReport()
        group = self._undone[-1] if self._undone else []
        while group:
            self._done.append(self._swap(group[-1], ns, report, _Way(confirm=confirm)))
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
                "lost": sorted([*c.missed, *(_shown(e.path) for e in c.files.entries if e.kind == "lost")]),
            }
            for c in self._done
        ]

    # ---- the parts

    def _save_objects(self, point: _Checkpoint, reading: Reading) -> None:
        point.surely = reading.surely
        for name, column in reading.changed.items():
            self._save_object(point, name, reading.find(name), column)

    def _save_object(self, point: _Checkpoint, name: str, x: Any, column: bool) -> None:
        """Copy the content of an object and of the objects in it, all or nothing."""
        images: list[_Image] = []
        seen = {id(image.x) for image in point.images}
        limit = min((self._limits["capture_max"], "capture_max"), (self._limits["memory"] - point.held, "memory"))
        left = limit[0]
        todo = [x]
        while todo:
            x = todo.pop()
            if type(x) in _FIXED or x is MISSING or id(x) in seen:
                continue
            seen.add(id(x))
            try:
                if preimage.find(type(x)) is not preimage.__wrapped__:
                    if restore := preimage(x):
                        point.custom.append((name, x, restore))
                    continue
                way = _how(x)
                if isinstance(way, str):
                    point.missed.setdefault(name, f"{type(x).__name__}: {way}")
                    continue
                if way is None:
                    continue
                # a new column copies nothing
                size = 0 if column and way.put is _put_fields and not images else way.size(x)
                left -= size
                if left < 0:
                    over = _megabytes(size) if 2 * size > limit[0] else f"it holds more than {len(images):,} objects"
                    point.missed[name] = f"{over}, larger than undo.{limit[1]}"
                    return
                image = _Image(x, way, name, size)
            except Exception as error:  # the object's own code failed; the call must run all the same
                point.missed.setdefault(name, f"{type(x).__name__}: copying it failed with {type(error).__name__}")
                continue
            images.append(image)
            todo += way.parts(image.content)
        point.images += images
        point.held += sum(image.size for image in images)

    def _swap(self, point: _Checkpoint, ns: dict[str, Any], report: RewindReport, way: _Way) -> _Checkpoint:
        """Undo a call, and return the record that does it again."""
        report.checkpoints.append(point.id)
        back = _Checkpoint(point.id, point.turn, point.label, point.files, time=point.time)
        back.missed, back.held = point.missed, point.held
        failed = {name: f"it may have changed; {why}" for name, why in point.missed.items()}
        done: dict[str, str] = {}
        restored, lost, back.files = point.files.undo(way)  # first, as it asks: nothing has moved after a Ctrl-C
        images, names, entries = back.rest
        entries += [e for e in point.files.entries if e.path in lost]
        for image in point.images:
            try:
                again_too = id(image.x) in way.left
                if not (way.force or again_too or image.current()):
                    failed[image.label] = CONFLICT_TEXT
                    images.append(image)
                    continue
                if way.preview:
                    done[image.label] = "would be restored" + UNLESS_TEXT * again_too
                    way.left[id(image.x)] = None
                    continue
                again = _Image(image.x, image.way, image.label, image.size)
                image()
            except Exception as error:  # one item that fails never stops the rest
                failed[image.label] = f"{type(error).__name__}: {error}"
                images.append(image)
                continue
            again.finish()
            back.images.append(again)
            done[image.label] = "restored"
        for name, x, restore in point.custom:
            if way.preview:
                done[name] = "would be restored"
                continue
            try:
                again_ = preimage(x)
                restore()
            except Exception as error:
                failed[name] = f"{type(error).__name__}: {error}"
                continue
            back.custom += [(name, x, again_)] if again_ else []
            done[name] = "restored"
        for name, (old, new) in point.names.items():
            now = way.left.get(name, ns.get(name, MISSING))
            if not (way.force or now is old or now is new()):
                failed[name], names[name] = CONFLICT_TEXT, (old, new)
                continue
            if way.preview:
                done[name], way.left[name] = "would be removed" if old is MISSING else "would be restored", old
                failed.pop(name, None)
                continue
            if old is MISSING:
                ns.pop(name, None)
            else:
                ns[name] = old
            back.names[name] = now, _reference(old)
            done[name] = "removed (created by the call)" if old is MISSING else "restored"
            failed.pop(name, None)
        back.images += point.rest[0]
        back.names |= point.rest[1]
        back.files.entries += point.rest[2]
        for kind, good, bad in (("object", done, failed), ("file", restored, lost)):
            for item, how in good.items():
                report.add(f"{kind} {_shown(item) if kind == 'file' else item}", how)
            for item, why in bad.items():
                report.add(f"{kind} {_shown(item) if kind == 'file' else item}", why=why)
        return back

    def _drop(self, points: Iterable[_Checkpoint]) -> None:
        points = list(points)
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


def _clear(shared: Path) -> None:
    """Remove the kept files of sessions that nobody used for long, and what a crash left."""
    for old in shared.glob("*"):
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


def _approved(what: str) -> None:
    """Model code may undo the calls of a session only when a person says yes."""
    if _lane.in_agent():
        from ._tools import gated

        gated("rewind", {}, lambda: None, level=4, summary=what)


def uncovered(reading: Reading) -> dict[str, str]:
    """The objects that code changes for sure and undo will not be able to put back, and why."""
    trial = Checkpoints()
    trial._limits = _limits()
    point = _Checkpoint(0, 0, "", Journal(Path, None, 0))
    trial._save_objects(point, reading)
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


def _shown(path: str) -> str:
    """A path as a person names it: below the working directory, relative."""
    try:
        return path.replace(os.path.realpath(_config.working_dir()) + os.sep, "")
    except OSError:  # it was removed, perhaps by the undo itself
        return path


def _words_of(text: str) -> list[str]:
    return re.findall(r"""[^\s'"`;|&<>()]+""", text)


def _named_in(code: str, ns: Mapping[str, Any]) -> list[str]:
    """Strings in the code and paths its names hold: the files a compiled writer may change."""
    words: list[str] = []
    for node in ast.walk(parse(code) or ast.Module([], [])):
        value = (
            node.value if isinstance(node, ast.Constant) else ns.get(node.id) if isinstance(node, ast.Name) else None
        )
        if isinstance(value, str | os.PathLike) and 0 < len(text := os.fspath(value)) < 1000:
            words += [text, *_words_of(text)]
    return list(dict.fromkeys(words))
