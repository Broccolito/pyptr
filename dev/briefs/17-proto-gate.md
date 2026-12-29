# Prototype 17: runtime gate and file undo on one audit hook (D7, D9)

Code: `dev/prototypes/17-proto-gate/` = `gate.py` (297 code lines), `policy.py` (62), `undo_files.py` (219),
`test_gate.py` (371). Measured on macOS 26 (APFS, arm64), 28 Dec 2026, under heavy load, so times are CPU time, best of
several runs. **Not tested: Linux and Windows.** The Linux branches (`/proc/self/fd`, `FICLONE`) are written but never ran.

| Python | 3.11 | 3.12 | 3.13 | 3.14 | 3.15 | 3.14 free-threaded |
|---|---|---|---|---|---|---|
| 83 tests | 6 fail (threads escape) | pass (IPython test skipped) | pass | pass | pass | 75 pass, 8 skipped (libraries not installed) |

## Verdict

D7 and D9 hold. One hook sees the file, process and network operations that agent code makes through Python, on its own
thread and on threads it starts, whatever the spelling, and can ask, refuse and save the old file at that moment. It replaces most of gptr's `perm-classify.R` (3,376 lines).
Three limits shape the design:

1. **Compiled writers are invisible**: pandas 3 `to_parquet`, pyarrow, polars, h5py, duckdb. A short static list, the file
   names in the code and a scan before and after cover them, for asking and for undo, but only as well as the list and names go.
2. **Python 3.11 has no audit event for starting a thread**, so threads escape there. Require 3.12.
3. **The gate acts in the middle of the code.** Lines before a refused operation have already run.

## Recommended mechanism

```python
with Gate(root, mode, ask) as gate:
    try:
        gate.read(tree, ns)                       # static part: compiled writers, os._exit, names of files
        exec(compile(tree, "<pyptr 12>", "exec"), ns)   # the file name must start with "<pyptr"
    except Refused as e: ...
gate.refused, gate.changes, gate.journal.undo()   # undo returns (rows, journal that redoes)
```

- **One hook, idle outside a run.** `if event in WATCHED and (gate := _gate.get()) is not None: gate.on(...)`. `_gate` is a
  `ContextVar`. Installed on the first run, never at import (tested).
- **ContextVar, not thread-local.** It covers asyncio tasks, `asyncio.to_thread` and `run_coroutine_threadsafe` by itself, and
  keeps the user's own threads and parallel sub-agents apart. A new thread does not inherit it (default builds), so the hook
  catches `_thread.start_new_thread` / `start_joinable_thread`, whose argument is the bound `Thread._bootstrap`, and wraps that
  thread's `run` to set the gate. Covers Thread, Timer, ThreadPoolExecutor, nested threads.
- **In the real module the ContextVar should hold the session's gate, with the state of the current call swapped inside it.** In the prototype a
  worker pool made in call 1 and used in call 2 still reports to call 1: its question is refused ("nobody can answer") and recorded there.
- **Refusal is a `BaseException`** (`Refused`), and every refusal is also appended to `gate.refused`.
- **Re-entrancy**: the hook sets `_gate` to None while it works, so the question, the copying and the policy are not gated.
  `ungated()` does the same for pyptr's own work inside agent code (sub-agent model calls, recording).
- **First yes approves the code.** In manual and edits mode the first question shows the operation and its line; yes covers the
  rest of that code, except what auto mode would ask about too. 100 file writes = 1 question. No read-only classifier is needed.
- An answer for a folder covers everything below it (`rmtree` = 1 question). `ask` may return `"all"` for a loop of outside deletes.
- **Journal**: ordered entries, first touch per path, undone backwards. Deleted or replaced file: hard link. Edited in place: APFS clone,
  else copy up to 100 MB. Rename: recorded as a move. Mode and mtime come back. Kept files are named by device, inode, size and mtime, so
  nothing is hashed and an unchanged file is kept once. Secrets are never kept; databases edited in place are not.
- **Undo is conservative**: a file changed after the call is left alone unless forced; undo itself is journaled, so redo is free.

## What audit events show (3.13; the same on 3.12-3.15 unless said)

| Visible, with real path or argv | Event |
|---|---|
| `open` in all writing modes, `io.FileIO`, `os.open`, pathlib, `codecs`, tempfile, zipfile, fileinput, logging, mmap (through its open) | `open` (path, mode, flags); **test the flags**, `os.open` gives mode None |
| `os.remove/unlink/rmdir/mkdir/rename/replace/truncate/ftruncate/chmod/link/symlink`, pathlib and shutil equivalents | `os.*`, plus `shutil.rmtree` first |
| pandas `to_csv/json/pickle/html/excel/feather`, `np.save/savez/savetxt/tofile/memmap`, pickle, `savefig`, `joblib.dump` | `open` |
| `subprocess` list and shell, `os.system`, `os.popen`, asyncio subprocess, `os.posix_spawn`, `x = !cmd` | `subprocess.Popen`, `os.system`, `os.posix_spawn` |
| urllib (full URL), httpx sync and async, requests, sockets | `urllib.Request`, `socket.getaddrinfo`, `socket.connect` |
| `os.chdir`, `os.environ[...] =`, `input()`, `getpass` (opens /dev/tty), `os.kill` | `os.chdir`, `os.putenv`, `builtins.input`, `open`, `os.kill` |
| `getattr(os, "re"+"move")`, `eval`, `exec`, `importlib`, `map(Path.unlink, ...)` | same events: spelling does not matter |

| Not visible | Cover in the prototype |
|---|---|
| pandas 3 `to_parquet` (pandas 2.3 was visible), pyarrow, polars, h5py, duckdb `COPY` | `UNSEEN` list asks in manual, refuses in plan; files named in the code are kept; scan reports the rest |
| Files changed by a child process | names and globs in the command are kept before it starts; scan |
| `multiprocessing` spawn on 3.12 and 3.13 (3.14+ reports `_posixsubprocess.fork_exec`) | none; workers are ungated in every version |
| Sub-interpreters, `InterpreterPoolExecutor` (3.14+): their file writes and deletes | none; name it in the docs |
| `os._exit`, `os.abort` | static: refused in every mode |
| `sys.exit`, `sys.stdin.read()` | evaluator: catch `SystemExit`, replace `sys.stdin` |
| `!cmd` in IPython: only `os.forkpty`; the command starts in the forked child, where nobody can answer, so an outside delete is refused there, unrecorded | evaluator must turn `!cmd` into `peter.sh` |
| **`%%bash` in IPython: it deleted an outside file ungated**, because it runs on a helper thread that existed before | evaluator must turn `%%bash` into `peter.sh` |
| Work handed to a thread the user started before the run (`user_pool.submit(os.remove, p)`): ungated. asyncio's `run_coroutine_threadsafe` is covered | none; name it in the docs |
| `os.environ["KEY"]` reads | redaction; the gate cannot do it |
| SQL `DROP`/`DELETE` | none here; a static check if parity needs it |
| `ctypes` calls (3.13 shows only `dlsym`; 3.14+ shows address and arguments), `os.mkfifo`, network from C, Rust or C++ | none |
| Raw `_thread.start_new_thread(f)`; Python callbacks on a library's own threads (polars `map_elements` in a lazy query) | none |

## Overhead (3.13)

| Step | no hook | idle | active |
|---|---|---|---|
| one audit event | 12 ns | 60-85 ns | same |
| `import pandas` (12,610 events, 8,387 of them `id()`) | 945 ms | 964 | 956 |
| loop of 1M iterations; `read_csv` 100k rows; groupby | 27.5; 16.4; 0.76 ms | within noise | within noise |
| 100,000 `id()` calls | 2.0 ms | 9.1 | 8.4 |
| 2,000 opens for reading | 31 ms | 32 | 30 (auto mode) |
| 1,000 files created / deleted | 46 / 24 ms | 51 / 26 | 93 / 71: about 45 µs per operation |

An empty gated call costs 0.4 ms in a project of 100 files, 5 ms at 1,000, 33 ms CPU at 5,000 (two scans; the scan stops at 5,000).
Keeping a file: clone 0.08 ms at any size (1 GB tested), hard link 0.18 ms, plain copy 20 ms per 100 MB.

## Asking from inside the hook

Works: 18 of 18 terminal cases (plain Python and IPython in a pty; `input()` and prompt_toolkit; main thread, worker thread, running
event loop; yes and no) and 5 of 5 in a real Jupyter kernel (cell, thread, top-level `await`). Ctrl-C at the question stops the operation.

- The evaluator captures stdout, so `ask` must write to the real one.
- prompt_toolkit needs `in_thread=True`, or it fails inside a running event loop.
- One lock serialises questions. A forked child must not ask, and a refusal there must end the child (`os._exit(126)`). Raising in it, between
  `fork` and `exec`, made the child go on as a second copy of the program and hung IPython's `!rm`.

## Noise

Questions with an empty matplotlib font cache: **auto 0 in all 13 workloads; manual 0** for importing 11 libraries, pandas work, plotting in
memory, sklearn with threads, time zones, `platform`, temporary files and joblib processes (whose start 3.13 does not report), and **1** for each of to_csv, savefig, to_excel,
to_parquet and 100 files. Three rules do it: new files in temp and cache folders and `__pycache__` are nobody's business; what a
library does while it is being imported is not asked (matplotlib runs `fc-list` and `system_profiler`); a file created by this call may be deleted
by it. Reads are checked only in manual, edits and plan mode, and only outside project, libraries, temp and system folders.

## What hides a refusal

35 cases tried with three exception types. As `PermissionError` it was swallowed or changed in 15, among them `except OSError`,
`rmtree(ignore_errors=True)` and logging, and httpx, requests and urllib turned it into a connection error. As `Exception`, 9. As `BaseException`, 6:
bare `except:`, a plain thread, an ignored future, `gather(return_exceptions=True)`, `__del__`, and a sqlite callback (becomes `OperationalError`).
Hence `gate.refused`: the tool result must report it even when the code seemed to finish.

## Traps found while building (each has a test unless marked)

- The hook runs *before* the operation, which may then fail. A rename is only recorded at the same thread's next step, once the old name is gone;
  one shared "pending" slot lost renames under 16 threads.
- A hard link is safe only while the original is gone. If the delete failed and the file is then edited in place, the kept content changes too.
- Undo must not remove a file only because the scan first saw it now. My first version deleted a file the user saved meanwhile, and files a truncated
  scan had missed. Now an unannounced new file is removed only if this call ran a command or a listed compiled writer, and the scan was complete.
- Remaining risk (no test): if the user edits a file by hand during a call whose code names it, undo puts the old content back. Redo returns the edit.
- `os.remove` inside `rmtree` gives a bare name and a directory descriptor; `open(..., dir_fd=)` does not report the descriptor (*no test*).
- `TemporaryFile` reports an open for writing on the *folder*. `open(fd)` reports a number.
- 3.14+ reports `subprocess.Popen` and `_posixsubprocess.fork_exec` for one process; the same command text gets the same answer.
- Do not subclass `Exception` for `Refused`, and do not raise anything else from the hook: it would surface inside the user's libraries.
- Coverage and debuggers skip the hook unless it sets `__cantrace__ = True` (*from the docs, not tried*). Profilers did not show it.
- A kept database copied while open is not a database: not kept when edited in place, kept (by link) when deleted.

## Changes for DESIGN.md

1. Rules: **Python 3.12 or later** (already adopted while this ran).
2. D7: add `ContextVar`, `Refused(BaseException)` plus `gate.refused`, and the static part named exactly: compiled writers, `os._exit`/`os.abort`, file names.
3. D7: say that a refusal stops the code at that line and earlier lines have run; the tool result names the line and the files already changed.
4. D8: "the first yes approves the code" replaces a read-only classifier for files, processes and network. Changes to *objects* raise no audit event: if manual
   mode must ask before rebinding a user's object, as gptr does, that needs a static check. This is a decision for the maintainer.
5. D8: the policy is `policy.py`, 62 lines; brief 08 or the contract should settle the protected names. No `py:`, `sh:`, `path:` rules yet: they would match `Op.kind` and `Op.target`.
6. D9: "saves the old content before the first write" is true for Python writers; add names, scan and "cannot be undone: ..." for the others.
7. D6: the evaluator must replace `sys.stdin`, route `!cmd` and `%%bash` through `peter.sh`, name code `<pyptr N>`, and catch `Refused` before `Exception` handlers.
8. D16: worker processes, sub-interpreters and the user's existing thread pools are ungated. Say so in the security page.

Estimate for the real module: about 650 code lines, with user rules, saving the journal in the session file, limits by turn and clean-up of kept files.
