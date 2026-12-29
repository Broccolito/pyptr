"""File undo: the old content of a file is kept before its first change.

A deleted or replaced file is kept by a hard link (no copy). A file changed in place is cloned where the
file system can (APFS, btrfs, XFS) and copied otherwise, up to `COPY_MAX`. What cannot be kept is named.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

COPY_MAX = 100_000_000  # bytes copied for one file; links and clones are free and have no limit
SCAN_MAX = 5_000  # files in one inventory
SKIP_DIRS = {".git", ".hg", ".pyptr", ".venv", "venv", "node_modules", "__pycache__", ".ipynb_checkpoints"}
DATABASES = (".db", ".sqlite", ".sqlite3", ".duckdb")  # a copy of an open database is not a database
SECRET = {".env", ".netrc", ".pypirc", ".ssh", ".aws", ".gnupg"}  # never kept, not even as a link

Sig = tuple[int, int, int] | None  # mode, size, mtime; None: no such file


@dataclass(slots=True)
class Entry:
    path: str
    kind: str  # file, dir, symlink, absent, moved, lost
    keep: str = ""  # the kept copy, the link target, the old name, or why there is none
    before: Sig = None
    after: Sig = None


def signature(path: str) -> Sig:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_mode, 0, 0) if stat.S_ISDIR(st.st_mode) else (st.st_mode, st.st_size, st.st_mtime_ns)


def clone(src: str, dst: str) -> bool:
    """Copy-on-write copy; False where the system has none."""
    try:
        if sys.platform == "darwin":
            import ctypes

            return ctypes.CDLL(None).clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0
        if sys.platform == "linux":
            import fcntl

            with open(src, "rb") as a, open(dst, "wb") as b:
                fcntl.ioctl(b, 0x40049409, a.fileno())  # FICLONE
            return True
    except OSError:
        pass
    return False


def inventory(root: str) -> dict[str, Sig]:
    """Signatures of the project's files, breadth first, at most SCAN_MAX."""
    found: dict[str, Sig] = {}
    dirs = [root]
    for folder in dirs:
        try:
            with os.scandir(folder) as entries:
                for e in entries:
                    if e.is_dir(follow_symlinks=False):
                        if e.name not in SKIP_DIRS:
                            dirs.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        st = e.stat(follow_symlinks=False)
                        found[e.path] = (st.st_mode, st.st_size, st.st_mtime_ns)
        except OSError:
            continue
        if len(found) >= SCAN_MAX:
            break
    return found


class Journal:
    """What one tool call did to files, in order. Undone backwards."""

    def __init__(self, store: str | Path):
        self.store = str(store)
        self.entries: list[Entry] = []
        self.seen: dict[str, Entry] = {}
        self.linked: set[str] = set()  # kept by a link: safe only while the file itself is gone
        self.pending: dict[int, Entry] = {}  # announced renames by thread; see _settle
        self.lock = threading.RLock()

    def save(self, path: str, going: bool = False) -> None:
        """Keep `path` as it is now. `going`: it is about to be deleted or replaced, not edited."""
        with self.lock:
            self._settle(threading.get_ident())
            self._save(path, going)

    def _save(self, path: str, going: bool) -> None:
        if old := self.seen.get(path):
            if path in self.linked and not going:  # the delete did not happen, and now it is edited
                self.linked.discard(path)
                old.kind, old.keep = self._keep(path, going)
            return
        entry = Entry(path, "absent", before=signature(path))
        if entry.before:
            mode = entry.before[0]
            if stat.S_ISDIR(mode):
                entry.kind = "dir"
            elif stat.S_ISLNK(mode):
                entry.kind, entry.keep = "symlink", os.readlink(path)
            elif not stat.S_ISREG(mode):
                entry.kind, entry.keep = "lost", "not a regular file"
            elif not SECRET.isdisjoint(path.split(os.sep)):
                entry.kind, entry.keep = "lost", "may hold secrets"
            elif path.endswith(DATABASES) and not going:
                entry.kind, entry.keep = "lost", "a database"
            else:
                entry.kind, entry.keep = self._keep(path, going)
        self.seen[path] = entry
        self.entries.append(entry)

    def found(self, before: dict[str, Sig], now: dict[str, Sig], ours: bool) -> None:
        """Add changes that nobody announced. `ours`: compiled code or a command of this call may have made
        them; if not, somebody else did, and undo must not remove their new file."""
        complete = len(before) < SCAN_MAX
        for thread in list(self.pending):
            self._settle(thread)
        known = {p for e in self.entries for p in (e.path, e.kind == "moved" and e.keep)}
        folders = tuple(p + os.sep for p in known if p)
        for path in before.keys() | now.keys():
            if before.get(path) != now.get(path) and path not in known and not path.startswith(folders):
                old = before.get(path)
                if old:
                    self.entries.append(Entry(path, "lost", "it was not kept", old))
                elif complete:  # else it may have been there, unseen
                    self.entries.append(Entry(path, "absent") if ours else Entry(path, "lost", "not made by this code"))

    def move(self, old: str, new: str) -> None:
        """`old` is about to be renamed to `new`."""
        if not os.path.lexists(old):
            return  # it will fail
        with self.lock:
            self.save(new, going=True)
            made_here = old in self.seen and self.seen[old].kind == "absent" and os.path.isfile(old)
            if not made_here:  # else: write a temporary file, then put it in place; only `new` changes
                self.pending[threading.get_ident()] = Entry(new, "moved", old)

    def _settle(self, thread: int) -> None:
        """The hook runs before the rename; whether it happened is known at the thread's next step."""
        entry = self.pending.pop(thread, None)
        if entry and not os.path.lexists(entry.keep):
            self.entries.append(entry)
            self.seen.clear()  # both names mean something else now; later changes are kept afresh

    def _keep(self, path: str, going: bool) -> tuple[str, str]:
        st = os.stat(path)
        # Named by identity, not by hash: the same unchanged file is never read or kept twice.
        blob = f"{self.store}/{st.st_dev:x}-{st.st_ino:x}-{st.st_size:x}-{st.st_mtime_ns:x}"
        try:
            if os.path.exists(blob):
                if os.stat(blob).st_ino != st.st_ino:
                    return "file", blob
                os.unlink(blob)  # still the file itself: an earlier delete did not happen
            os.makedirs(self.store, mode=0o700, exist_ok=True)
            if going and st.st_nlink <= 2:  # 2: the link just dropped may still be counted
                try:
                    os.link(path, blob)
                    self.linked.add(path)
                    return "file", blob
                except OSError:
                    pass  # another file system
            if not clone(path, blob):
                if st.st_size > COPY_MAX:
                    return "lost", f"{st.st_size / 1e6:.0f} MB, over the {COPY_MAX / 1e6:.0f} MB limit"
                shutil.copyfile(path, blob)
            return "file", blob
        except OSError as e:
            return "lost", e.strerror or type(e).__name__

    def finish(self) -> list[tuple[str, str, str]]:
        """Net changes as (created|changed|deleted|moved, path, why it cannot be undone)."""
        for thread in list(self.pending):
            self._settle(thread)
        moves = [e for e in self.entries if e.kind == "moved"]
        moved = {e.path for e in moves}
        rows = [("moved", f"{e.keep} -> {e.path}", "") for e in moves]
        first: dict[str, Entry] = {}
        for e in self.entries:
            e.after = signature(e.path)
            if e.kind != "moved" and e.path not in moved:
                first.setdefault(e.path, e)
        for e in first.values():
            if e.after != e.before:
                what = "created" if not e.before else "deleted" if not e.after else "changed"
                rows.append((what, e.path, e.keep if e.kind == "lost" else ""))
        if not moves:
            self.entries = [e for e in self.entries if e.after != e.before]
        return rows

    def undo(self, force: bool = False) -> tuple[list[tuple[str, str]], Journal]:
        """Put everything back; return (path, outcome) rows and the journal that redoes the change.

        A file somebody changed after `finish()` is left alone unless `force`.
        """
        redo = Journal(self.store)
        later = set() if force else {e.path for e in self.entries if signature(e.path) != e.after}
        rows = {}
        for e in reversed(self.entries):
            rows[e.path] = "not restored (changed since)" if e.path in later else self._restore(e, redo)
        redo.finish()
        return list(rows.items()), redo

    def _restore(self, e: Entry, redo: Journal) -> str:
        if e.kind == "lost":
            return f"not restored ({e.keep})"
        try:
            if e.kind == "moved":
                if os.path.lexists(e.keep):
                    return f"not restored ({e.keep} exists)"
                redo.move(e.path, e.keep)
                os.rename(e.path, e.keep)
                return f"moved back to {e.keep}"
            now = signature(e.path)
            if now == e.before:
                return "restored"
            redo.save(e.path, going=True)
            if now and stat.S_ISDIR(now[0]):
                os.rmdir(e.path)
            elif now and e.kind != "file":
                os.unlink(e.path)
            if e.kind == "absent":
                return "removed"
            os.makedirs(os.path.dirname(e.path), exist_ok=True)
            if e.kind == "dir":
                os.mkdir(e.path)
            elif e.kind == "symlink":
                os.symlink(e.keep, e.path)
            else:
                temp = f"{e.path}.pyptr-{os.getpid()}"
                if not clone(e.keep, temp):
                    shutil.copyfile(e.keep, temp)
                os.chmod(temp, stat.S_IMODE(e.before[0]))
                os.utime(temp, ns=(e.before[2], e.before[2]))
                os.replace(temp, e.path)
            return "restored"
        except OSError as err:
            return f"not restored ({err.strerror or type(err).__name__})"
