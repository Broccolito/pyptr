"""Runtime permission gate: one audit hook that sees what the agent's code really does.

    with Gate(root, mode="auto", ask=ask) as gate:
        gate.read(tree, ns)  # the static part
        exec(code, ns)
    gate.refused         # what was stopped, also when the code or a library hid the exception
    gate.changes         # files created, changed, deleted, moved
    gate.journal.undo()

`sys.addaudithook` reports the operation itself, with its real path or command, before it happens and
however the code spelled it. A hook cannot be removed, so there is one, installed by the first run, and it
does nothing outside a run. Advisory, not a sandbox: compiled code and other processes are not seen.
"""

from __future__ import annotations

import ast
import glob
import linecache
import os
import re
import shlex
import site
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace

from policy import READERS, SCRATCH, inside, policy, program
from undo_files import Journal, inventory

CHANGES_FILE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


@dataclass(frozen=True, slots=True)
class Op:
    kind: str  # read, write, delete, move, mkdir, chdir, run, net, env, input, kill
    target: str  # absolute path, command, address or name
    to: str = ""  # new path of a move; working directory of a command
    line: str = ""  # the agent's line that does it

    def __str__(self) -> str:
        to = f" to {self.to}" if self.kind == "move" else ""
        return f"{self.kind} {self.target}{to}" + (f" ({self.line})" if self.line else "")


class Refused(BaseException):
    """Not an Exception, so that `except Exception` in the agent's or a library's code cannot hide it."""


_gate: ContextVar[Gate | None] = ContextVar("pyptr_gate", default=None)
_asking = threading.RLock()  # one question at a time


# ---- audit events -> operations -----------------------------------------------------------------
# A handler returns None for "nothing to check", an Op, or (kind, path, dir_fd) with a path to resolve.


def _text(x) -> str:
    return x.decode(errors="replace") if isinstance(x, bytes) else str(x)


def _command(args, cwd=None) -> Op:
    argv = [_text(a) for a in ([args] if isinstance(args, str | bytes) else args)]
    if argv[1:2] == ["-c"] and argv[0].endswith("sh"):
        text = argv[2]
    else:
        text = argv[0] if len(argv) == 1 else shlex.join(argv)
    return Op("run", text, os.path.abspath(os.fsdecode(cwd or ".")))


def _address(addr) -> Op:
    return Op("net", f"{addr[0]}:{addr[1]}" if isinstance(addr, tuple) else _text(addr))


EVENTS: dict[str, Callable] = {
    "open": lambda path, mode, flags: ("write" if flags & CHANGES_FILE else "read", path, -1),
    "os.truncate": lambda path, length: ("write", path, -1),
    "os.chmod": lambda path, mode, fd: ("write", path, fd),
    "os.link": lambda src, dst, src_fd, dst_fd: ("write", dst, dst_fd),
    "os.symlink": lambda src, dst, fd: ("write", dst, fd),
    "sqlite3.connect": lambda path: None if os.path.exists(path) or ":" in _text(path) else ("write", path, -1),
    "os.mkdir": lambda path, mode, fd: ("mkdir", path, fd),
    "os.remove": lambda path, fd: ("delete", path, fd),
    "os.rmdir": lambda path, fd: ("delete", path, fd),
    "shutil.rmtree": lambda path, fd=-1: ("delete", path, fd),
    "os.rename": lambda src, dst, src_fd, dst_fd: ("move", src, src_fd, dst, dst_fd),
    "os.chdir": lambda path: ("chdir", path, -1),
    "subprocess.Popen": lambda exe, args, cwd, env: _command(args, cwd),
    "_posixsubprocess.fork_exec": lambda exes, args, env: _command(args or exes[:1]),
    "os.posix_spawn": lambda path, argv, env: _command(argv),
    "os.exec": lambda path, argv, env: _command(argv),
    "os.system": lambda cmd: Op("run", _text(cmd), os.getcwd()),
    "os.startfile": lambda path, *rest: Op("run", _text(path), os.getcwd()),
    "urllib.Request": lambda url, data, headers, method: Op("net", f"{method} {url}"),
    "socket.getaddrinfo": lambda host, port, *rest: Op("net", f"{_text(host)}:{_text(port)}") if host else None,
    "socket.connect": lambda sock, addr: _address(addr),
    "socket.sendto": lambda sock, addr: _address(addr),
    "os.putenv": lambda key, value: Op("env", _text(key)),
    "os.unsetenv": lambda key: Op("env", _text(key)),
    "os.kill": lambda pid, sig: Op("kill", "this process" if pid == os.getpid() else str(pid)) if sig else None,
    "builtins.input": lambda prompt: Op("input", _text(prompt)),
}
THREADS = {"_thread.start_new_thread", "_thread.start_joinable_thread"}
WATCHED = frozenset(EVENTS) | THREADS


def _hook(event: str, args: tuple) -> None:
    if event in WATCHED and (gate := _gate.get()) is not None:
        gate.on(event, args)


def _install(done=[]) -> None:  # noqa: B006
    if not done:
        done.append(sys.addaudithook(_hook))


# ---- paths --------------------------------------------------------------------------------------


def _fd_path(fd: int) -> str:
    if sys.platform == "darwin":
        import fcntl

        return os.fsdecode(fcntl.fcntl(fd, 50, bytes(1024)).rstrip(b"\0"))  # F_GETPATH
    return os.readlink(f"/proc/self/fd/{fd}")


def _resolve(path, dir_fd, follow: bool) -> str:
    """Absolute path, symbolic links resolved; the last part only when the operation follows a link."""
    if isinstance(path, int):
        return _fd_path(path)
    path = os.fsdecode(path)
    if dir_fd not in (-1, None):
        path = os.path.join(_fd_path(dir_fd), path)
    folder, name = os.path.split(os.path.abspath(path))
    path = os.path.join(os.path.realpath(folder), name)
    return os.path.realpath(path) if follow and os.path.islink(path) else path


LIBRARIES = tuple({*map(os.path.realpath, [sys.prefix, sys.base_prefix, *site.getsitepackages()]), sys.prefix, sys.base_prefix})


# ---- one tool call ------------------------------------------------------------------------------


class Gate:
    """`ask(op)` returns True, False or "all" (yes, and the same kind for the rest of the call); without it
    nobody can answer. `approved`: a person has said yes to this code, so only what auto mode asks about is
    asked again. The first yes in manual or edits mode approves the code."""

    def __init__(self, root: str, mode: str = "auto", ask: Callable[[Op], bool] | None = None,
                 store: str | None = None, approved: bool = False):
        self.root, self.mode, self.ask = os.path.realpath(root), mode, ask
        self.approved, self.pid = approved, os.getpid()
        self.journal = Journal(store or os.path.join(self.root, ".pyptr", "undo"))
        self.answers: list[tuple[Op, bool]] = []
        self.refused: list[Op] = []
        self.changes: list[tuple[str, str, str]] = []
        self.scratch: set[str] = set()  # new temporary and cache files
        self.others = False  # did compiled writers or commands run?

    def __enter__(self) -> Gate:
        _install()
        self.files = inventory(self.root)
        self._token = _gate.set(self)
        return self

    def __exit__(self, *exc) -> None:
        _gate.reset(self._token)
        self.ask = None  # a thread the code left running stays gated, with nobody to ask
        self.journal.found(self.files, inventory(self.root), self.others)
        self.changes = self.journal.finish()

    def read(self, tree: ast.AST, ns: Mapping[str, object]) -> None:
        """What the hook will not see: ask about it, and keep the files it may change, before the code runs."""
        token = _gate.set(None)
        try:
            for line, name in unseen(tree).items():
                kind, target = ("kill", "this process") if name in ENDS else ("write", f"with {name}()")
                self.others = True
                self._decide(Op(kind, target, line=f"line {line}"))
            self.keep_named(named_in(tree, ns), os.getcwd())
        finally:
            _gate.reset(token)

    def keep_named(self, words: Iterable[str], cwd: str) -> None:
        """Keep the files that the words name, for writers the hook does not see."""
        ends = []
        for word in words:
            path = os.path.join(cwd, word)
            if os.path.isfile(path):
                self.journal.save(os.path.realpath(path))
            elif len(word) > 2 and ("." in word or "/" in word):
                ends.append(word.removeprefix("."))  # "out/x.h5", ".h5": the end of a computed path
        for path in self.files if ends else ():
            if path.endswith(tuple(ends)):
                self.journal.save(path)

    def on(self, event: str, args: tuple) -> None:
        if event in THREADS:
            return _follow(self, args[0])
        op = EVENTS[event](*args)
        if op is None or (type(op) is tuple and op[0] == "read" and self.mode in ("auto", "yolo")):
            return
        token = _gate.set(None)  # what happens from here on is ours, not the agent's
        try:
            self._check(event, op)
        finally:
            _gate.reset(token)

    def _check(self, event: str, op: Op | tuple) -> None:
        if isinstance(op, Op):
            self._decide(op)
            if op.kind == "run" and program(op.target) not in READERS:
                self.others = True
                words = [p for w in words_of(op.target) for p in glob.glob(w, root_dir=op.to) or [w]]
                self.keep_named(words, op.to)
            return
        kind, path, fd, *new = op
        if kind in ("read", "write") and isinstance(path, int):
            return  # checked when it was opened
        path = _resolve(path, fd, follow=kind in ("read", "write", "chdir"))
        op = Op(kind, path, _resolve(*new, follow=False) if new else "")
        if kind == "read":
            return None if inside(path, LIBRARIES) else self._decide(op)
        if kind == "write" and os.path.isdir(path):
            return  # tempfile.TemporaryFile: a file without a name
        if self._is_scratch(path):
            if op.to and not self._is_scratch(op.to):
                self._decide(Op("write", op.to))
                self.journal.save(op.to, going=True)
            return
        made_here = path in self.journal.seen and self.journal.seen[path].kind == "absent"
        if not (made_here and kind == "delete"):
            self._decide(op)
        if kind == "move":
            self.journal.move(path, op.to)
        elif event not in ("os.chdir", "shutil.rmtree"):  # rmtree goes on to announce every file
            self.journal.save(path, going=kind == "delete")

    def _is_scratch(self, path: str) -> bool:
        """New files in temporary and cache folders: not asked about and not kept."""
        if "__pycache__" in path:
            return True
        if inside(path, [self.root]) or not inside(path, SCRATCH):
            return False
        while len(path) > 1:
            if path in self.scratch:
                return True
            if os.path.lexists(path):
                return False
            new, path = path, os.path.dirname(path)
            if path in SCRATCH or os.path.isdir(path):
                self.scratch.add(new)
                return True
        return False

    def _decide(self, op: Op) -> None:
        verdict = policy(self.mode, op, self.root)
        if verdict == "allow":
            return
        by_mode = policy("auto", op, self.root) == "allow"  # auto mode would not ask
        if by_mode and ((self.approved and verdict == "ask") or _importing()):
            return
        op = replace(op, line=op.line or _agent_line())
        why = "refused" if verdict == "refuse" else self._answer(op, by_mode)
        if why and os.getpid() != self.pid:
            os.write(2, f"{op}: {why}\n".encode())
            os._exit(126)  # an exception would make the forked child go on as a second copy of the program
        if why:
            self.refused.append(op)
            raise Refused(f"{op}: {why}")

    def _answer(self, op: Op, by_mode: bool) -> str:
        """Ask once: the answer holds for this operation and below its folder. Returns why not, or ""."""
        with _asking:
            if by_mode and self.approved:  # said yes to another thread
                return ""
            for old, yes in self.answers:
                if old.kind == op.kind and (yes == "all" or inside(op.target, [old.target])):
                    break
            else:
                if self.ask is None or os.getpid() != self.pid:  # nobody there, or a forked child
                    return "nobody can answer the permission question"
                yes = self.ask(op)
                self.answers.append((op, yes))
                self.approved |= by_mode and bool(yes)
        return "" if yes else "the user said no"


def _frames():
    frame = sys._getframe(2)
    while frame and not frame.f_code.co_filename.startswith("<pyptr"):
        yield frame
        frame = frame.f_back
    if frame:
        yield frame


def _agent_line() -> str:
    *_, last = _frames()
    name = last.f_code.co_filename
    if not name.startswith("<pyptr"):
        return ""
    return f"line {last.f_lineno}: {linecache.getline(name, last.f_lineno).strip()}"


def _importing() -> bool:
    """Is a library doing this while it is imported, such as matplotlib listing the fonts?"""
    inner = ""
    for frame in _frames():
        name = frame.f_code.co_filename
        if name.startswith("<frozen importlib"):
            if inner.startswith(LIBRARIES):
                return True
        else:
            inner = name
    return False


def _follow(gate: Gate, function) -> None:
    """A thread that gated code starts is gated too: its `run` sets the gate in the thread's own context."""
    thread = getattr(function, "__self__", None)
    if isinstance(thread, threading.Thread):
        run = thread.run

        def gated() -> None:
            _gate.set(gate)
            run()

        thread.run = gated


@contextmanager
def ungated():
    """For pyptr's own work inside the agent's code: a sub-agent's model call, writing the recording."""
    token = _gate.set(None)
    try:
        yield
    finally:
        _gate.reset(token)


# ---- the static part ------------------------------------------------------------------------------


def words_of(text: str) -> list[str]:
    return re.findall(r"""[^\s'"`;|&<>()]+""", text)


def named_in(tree: ast.AST, ns: Mapping[str, object]) -> set[str]:
    """Strings in the code and paths its names hold: the files a compiled writer may change."""
    words = set()
    for n in ast.walk(tree):
        value = n.value if isinstance(n, ast.Constant) else ns.get(n.id) if isinstance(n, ast.Name) else None
        if isinstance(value, str | os.PathLike) and 0 < len(text := os.fsdecode(value)) < 1000:
            words.update([text, *words_of(text)])
    return words


# Writers in compiled code, and calls that end the process: no audit event reports them.
UNSEEN = {"to_parquet", "write_parquet", "sink_parquet", "write_csv", "sink_csv", "write_ipc", "sink_ipc",
          "write_table", "write_feather", "write_dataset", "write_to_dataset", "File", "HDFStore", "to_hdf",
          "write_h5ad", "write_zarr", "Dataset", "to_netcdf", "imwrite", "save_model", "save_file", "copy_file_range"}
ENDS = {"os._exit", "os.abort"}


def unseen(tree: ast.AST) -> dict[int, str]:
    """{line: name} of calls that no audit event reports."""
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    names = [(c.lineno, ast.unparse(c.func)) for c in calls]
    return {line: name for line, name in names if name in ENDS or name.rpartition(".")[2] in UNSEEN}
