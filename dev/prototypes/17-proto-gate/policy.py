"""The permission policy. This file is the whole of it."""

from __future__ import annotations

import os
import shlex
import tempfile
from collections.abc import Iterable


def inside(path: str, folders: Iterable[str]) -> bool:
    return any(path == f or path.startswith(f.rstrip(os.sep) + os.sep) for f in folders)


def _real(*paths: str) -> tuple[str, ...]:
    return tuple(os.path.realpath(os.path.expanduser(p)) for p in paths if p)


HOME, = _real("~")
SCRATCH = _real(tempfile.gettempdir(), "/dev", "~/.cache", "~/Library/Caches", os.environ.get("XDG_CACHE_HOME", ""),
                os.environ.get("MPLCONFIGDIR", ""), "~/.matplotlib", "~/.config/matplotlib")
PROTECTED = {".git", ".ssh", ".gnupg", ".aws", ".env", ".netrc", ".pypirc", ".pyptr", ".bashrc", ".bash_profile",
             ".profile", ".zshrc", ".zshenv", ".zprofile"}
SYSTEM = _real("/System", "/Library", "/usr", "/etc", "/opt", "/var/db", "/sys", "/proc")
READERS = {"ls", "cat", "head", "tail", "wc", "grep", "rg", "file", "stat", "du", "df", "pwd", "echo", "which",
           "uname", "whoami", "date", "diff", "ps", "true"}
REMOVERS = {"rm", "rmdir", "shred", "unlink"}


def policy(mode: str, op, root: str) -> str:
    """"allow", "ask" or "refuse"."""
    if op.kind == "input" or (op.kind == "kill" and op.target == "this process"):
        return "refuse"  # it would hang or end the user's session
    paths = [p for p in (op.target, op.kind == "move" and op.to) if p]
    # Asked in every mode, also yolo.
    if op.kind in ("delete", "move", "chdir") and not inside(op.target, [root, *SCRATCH]):
        return "ask"
    if op.kind in ("delete", "move") and (op.target == root or inside(HOME, [op.target])):
        return "ask"
    if op.kind == "run" and _removes_outside(op, root):
        return "ask"
    if mode == "yolo":
        return "allow"
    if op.kind in ("write", "delete", "move") and any(not PROTECTED.isdisjoint(p.split(os.sep)) for p in paths):
        return "ask"
    if op.kind == "env" and op.target.startswith(("PYPTR_", "HOME")):
        return "ask"
    if mode == "auto" or op.kind in ("env", "chdir") or (op.kind == "run" and program(op.target) in READERS):
        return "allow"
    if op.kind == "read" and inside(op.target, [root, *SCRATCH, *SYSTEM]):
        return "allow"
    if mode == "plan":
        return "refuse"
    if mode == "edits" and op.kind in ("write", "mkdir", "move") and all(inside(p, [root]) for p in paths):
        return "allow"
    return "ask"  # manual


def program(text: str) -> str:
    """The program of a simple command; "" for a pipeline, a redirection or a computed one."""
    return "" if set(text) & set(";|&<>`$\n") else os.path.basename((text.split() or [""])[0])


def _removes_outside(op, root: str) -> bool:
    """Does the command name a remover and a path outside the project, or one that the shell computes?"""
    try:
        words = list(shlex.shlex(op.target, posix=True, punctuation_chars=True))
    except ValueError:
        return True
    names = [os.path.basename(w) for w in words]
    if not REMOVERS.intersection(names) and "-delete" not in names:
        return False
    for word, name in zip(words, names, strict=True):
        path = os.path.normpath(os.path.join(op.to, os.path.expanduser(word.rstrip("*"))))
        if name not in REMOVERS and ("$" in word or path == root or not inside(path, [root, *SCRATCH])):
            return True
    return False
