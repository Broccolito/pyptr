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
from dataclasses import dataclass, field
from glob import iglob
from operator import is_
from pathlib import Path
from typing import Any, NamedTuple

from . import _config
from ._describe import nbytes
from ._errors import PyptrError
from ._gate import MISSING, Guard, Rules, parse, read_code, secret_file, trusted
from ._typed import typed

CONFLICT_TEXT = "conflict: changed after the checkpoint (kept current)"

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
pyarrow.ChunkedArray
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


def _signature(path: str) -> Sig:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_mode, 0, 0) if stat.S_ISDIR(st.st_mode) else (st.st_mode, st.st_size, st.st_mtime_ns)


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


class Journal:
    """What one call did to files, in order. It is undone backwards."""

    def __init__(self, store: Callable[[], Path], root: str | None, copy_max: int) -> None:
        self.store, self.root, self.copy_max = store, root, copy_max
        self.left = copy_max  # bytes that may still be copied where the system cannot share them
        self.entries: list[Entry] = []
        self.seen: dict[str, Entry] = {}
        self.linked: set[str] = set()  # kept by a link: safe only while the file itself is gone
        self.pending: dict[int, Entry] = {}  # announced renames by thread; see _settle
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

    def undo(self) -> tuple[dict[str, str], dict[str, str], Journal]:
        """Put everything back. What was restored, what was not and why, and the journal that does it again."""
        redo = Journal(self.store, None, self.copy_max)
        later = {e.path for e in self.entries if _signature(e.path) != e.after}
        done: dict[str, str] = {}
        failed: dict[str, str] = {}
        for e in reversed(self.entries):
            why = CONFLICT_TEXT if e.path in later else e.keep if e.kind == "lost" else ""
            try:
                done[e.path] = why or self._restore(e, redo)
            except OSError as error:
                why = str(error.strerror or error)
            if why:
                failed[e.path] = why
        redo.finish()
        return {path: how for path, how in done.items() if path not in failed}, failed, redo

    def _restore(self, e: Entry, redo: Journal) -> str:
        if e.kind == "moved":
            if os.path.lexists(e.keep):
                raise OSError(f"{e.keep} exists")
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
        else:
            new = f"{e.path}.pyptr-{os.getpid()}"
            if not _clone(e.keep, new):
                shutil.copyfile(e.keep, new)
            os.chmod(new, stat.S_IMODE(e.before[0]))
            os.utime(new, ns=(e.before[2], e.before[2]))
            os.replace(new, e.path)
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

    def changed(self) -> bool:
        lost = self.surely & self.missed.keys()
        return bool(self.names or self.images or self.custom or self.files.entries or lost)


class Checkpoints:
    """The undo history of one session.

    Args:
        store: The folder for kept files. The default is one beside the session files.
    """

    def __init__(self, store: Path | None = None) -> None:
        self._store = store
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
        self._limits = {name: _config.get(f"undo.{name}") for name in ("capture_max", "memory", "turns")}
        self._drop([c for c in self._done if c.turn <= turn - self._limits["turns"]])
        root, id = _config.project_root(), next(self._ids)
        files = Journal(
            lambda: self._folder() / str(id), str(root.resolve()) if root else None, self._limits["capture_max"]
        )
        self._open = point = _Checkpoint(id, turn, label, files, None if code is None else _visible(ns))
        if code and (reading := read_code(code, Guard("auto", root, Rules(), None), ns)):
            point.surely = reading.surely
            for name, column in reading.changed.items():
                self._save_object(point, name, reading.find(name), column)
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

    def rewind(self, ns: dict[str, Any], to: int | None = None) -> RewindReport:
        """Put back the names, objects and files.

        Args:
            ns: The namespace.
            to: Go back to before the checkpoint with this id. None undoes the last call that changed something.

        Returns:
            What was restored, and what was not and why. Something changed since is left alone.
        """
        report, group = RewindReport(), []
        if to is None:
            to = self._done[-1].id if self._done else 0
        for id, label in self._dropped.items():
            if id >= to > 0:
                report.add(label, why="its undo copy was dropped (undo.turns or undo.memory)")
        while to and self._done and self._done[-1].id >= to:
            group.append(self._swap(self._done.pop(), ns, report))
        if group:
            self._undone.append(group)
        return report

    def redo(self, ns: dict[str, Any]) -> RewindReport:
        """Take back the last rewind, as long as nothing else ran since."""
        report = RewindReport()
        for point in reversed(self._undone.pop() if self._undone else []):
            self._done.append(self._swap(point, ns, report))
        return report

    def list(self) -> list[dict[str, Any]]:
        """The calls that can be undone, oldest first."""
        return [
            {
                "id": c.id,
                "turn": c.turn,
                "label": c.label,
                "time": c.time,
                "objects": sorted({*c.names, *(image.label for image in c.images), *(name for name, *_ in c.custom)}),
                "files": list(dict.fromkeys(_shown(e.path) for e in c.files.entries)),
                "lost": sorted([*c.missed, *(_shown(e.path) for e in c.files.entries if e.kind == "lost")]),
            }
            for c in self._done
        ]

    # ---- the parts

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

    def _swap(self, point: _Checkpoint, ns: dict[str, Any], report: RewindReport) -> _Checkpoint:
        """Undo a call, and return the record that does it again."""
        report.checkpoints.append(point.id)
        back = _Checkpoint(point.id, point.turn, point.label, point.files, time=point.time)
        back.missed, back.held = point.missed, point.held
        failed = {name: f"it may have changed; {why}" for name, why in point.missed.items()}
        done: dict[str, str] = {}
        for image in point.images:
            try:
                if not image.current():
                    failed[image.label] = CONFLICT_TEXT
                    continue
                again = _Image(image.x, image.way, image.label, image.size)
                image()
            except Exception as error:  # one item that fails never stops the rest
                failed[image.label] = f"{type(error).__name__}: {error}"
                continue
            again.finish()
            back.images.append(again)
            done[image.label] = "restored"
        for name, x, restore in point.custom:
            try:
                again_ = preimage(x)
                restore()
            except Exception as error:
                failed[name] = f"{type(error).__name__}: {error}"
                continue
            back.custom += [(name, x, again_)] if again_ else []
            done[name] = "restored"
        for name, (old, new) in point.names.items():
            now = ns.get(name, MISSING)
            if now is not old and now is not new():
                failed[name] = CONFLICT_TEXT
                continue
            if old is MISSING:
                ns.pop(name, None)
            else:
                ns[name] = old
            back.names[name] = now, _reference(old)
            done[name] = "removed (created by the call)" if old is MISSING else "restored"
            failed.pop(name, None)
        restored, lost, back.files = point.files.undo()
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
        """Where kept files are. It is removed when the session ends; what a crash left goes after a week."""
        if self._store is None:
            shared = _config.sessions_dir() / "undo"
            for old in shared.glob("*"):
                with suppress(OSError):  # another session removes them too
                    if old.stat().st_mtime < time.time() - 7 * 86400:
                        shutil.rmtree(old, ignore_errors=True)
            self._store = shared / secrets.token_hex(6)
            weakref.finalize(self, _remove, self._store, os.getpid())
        return self._store


def _remove(folder: Path, pid: int) -> None:
    if os.getpid() == pid:  # not at the exit of a forked child
        with trusted():  # Python may free a session while agent code runs
            shutil.rmtree(folder, ignore_errors=True)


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
    here = os.path.realpath(os.getcwd()) + os.sep
    return path.replace(here, "")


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
