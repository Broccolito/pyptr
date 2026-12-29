# 18 Prototype: evaluator and object undo (D3, D6, D9, D16)

Code: `dev/prototypes/18-proto-eval/`. Measured on a Mac that was busy with other work (load average 100 to 300), so wall times are noisy.
Unless marked as wall time, numbers are CPU time, best of several runs. The 3.13 timings are from the final code. The pandas 2 row, the comparison with 3.11
and 3.15, the stopping times and the stream comparison are from slightly earlier versions.

| Module | Code lines | What it is |
|---|---|---|
| `evaluate.py` | 456 | run code statement by statement, capture, figures, await, stop |
| `undo.py` | 324 | what a call can touch, copies per type, undo and redo |
| `workspace.py` | 48 | caller's namespace, function callers, layers for sub-agents |
| `typed.py` | 22 | `singledispatch` by class name, for undo and `describe` |

| Environment | evaluator (59) | undo (62) | Jupyter kernel (9) | terminal (3) |
|---|---|---|---|---|
| 3.13, pandas 3.1, numpy 2.6, polars 2.2, torch 2.16, ipykernel 7.4 | pass | pass | pass | pass |
| 3.11, pandas 2.3 | pass | 61, no torch there | pass | pass |
| 3.15, pandas 3.1 | pass | 61, no torch there | pass | pass |
| 3.15 free-threaded, GIL off | pass | not run, no polars there | pass | pass |
| 3.11, ipykernel 6.29, IPython 8.39 | not run | not run | pass | not run |

Not tested: Windows, Linux, 3.12, 3.14, JupyterLab in a browser (brief 20), remote kernels, CUDA or MPS tensors.

**Open**: one of 56 runs of the evaluator tests with the final code (3.13) had one failure. The name of the test was not recorded, and it did not come back in
55 more runs, 36 of them at the same time. Cause unknown. Several tests have time limits and the machine was overloaded, but that is a guess: watch
for it in CI.

## What matters most

1. **It works and it is cheap.** A small call costs 0.05 ms, and 0.3 ms with undo and 1,000 names in the namespace (target 2 ms).
2. **Synchronous `peter()` in Jupyter cannot nest event loops.** Re-entering the kernel's loop hangs the notebook under ipykernel 7. Code that
   awaits runs in a helper thread there. Objects that belong to the kernel's loop work only through `await peter.aio(...)`.
3. **Sub-agents are harder to stop than the main agent.** A signal ends `time.sleep`, a lock or a subprocess wait on the main thread. On any
   other thread these run to their end. One long C call (a sort, an SVD, a regex) cannot be stopped anywhere.
4. **Undo is free for pandas 3, a copy for numpy, torch and pandas 2**, and only when the code can write to the object.
5. **Undo keeps the old objects alive.** `del df` frees nothing until the undo entry is dropped, so the undo history needs a memory limit.
6. **Python 3.11 can stay.** Brief 17 asks for 3.12 because threads escape its gate on 3.11. The evaluator patches `Thread.start`, and with it
   that gate also sees threads and pools on 3.11 (run together: main thread, thread, pool, await, 3.11 and 3.13).

## Recommended mechanism

```python
ns = of_frame(sys._getframe(1))                  # a dict; in a function a Layer: use its .ns
run = Evaluation(code, ns, timeout=60, emit=show)
gate.read(run.tree, ns)                          # one parse for gate, undo and evaluator
undo = Undo(run.tree, ns)
run.run()                                        # never raises for what the agent code does
undo.done(ns)                                    # names, changed, missed: the change report
run.status, run.outputs                          # nbformat output dicts, in order
undo.swap(ns)                                    # undo; again: redo
```

### Running

- `ast` parse, each statement compiled by itself, all before the first one runs, so a syntax error runs nothing. `from __future__` flags carry
  over. The last expression is shown unless it ends in `;`.
- Each evaluation has a file name `<peter-12>` and its source in `linecache` with mtime None, so later errors in functions it defined still show
  source lines. Brief 17 looks for `<pyptr`: the two must agree.
- The traceback starts at the first agent frame. The exception chain is cut where the caller was already handling an exception.
- All statements live in one coroutine. Without `await` it is driven by one `send(None)`: no loop, no cost. With it:

| Caller | Where agent code runs |
|---|---|
| plain process, any thread | a loop kept per thread, so a client opened in one call works in the next |
| inside a running loop, sync call (`peter()` in Jupyter) | the same kept loop, turned by a helper thread |
| `await peter.aio(...)` | the caller's loop, through `run_coroutine_threadsafe`; pass `loop=` |

- IPython: `shell.transform_cell` for `%` and `!`. `!cmd` is sent to `subprocess`: ipykernel forks a pseudo-terminal, in which
  the gate (brief 17) sees nothing it can answer. Without IPython a leading `!` or `%` is a syntax error with a hint to use `peter.sh()`.

### Capturing

`sys.stdout`, `sys.stderr` and `sys.stdin` are replaced, only while an evaluation runs, by proxies that look up a `ContextVar`. The user, other
threads and other agents keep their own stream. Patches are counted, checked again at each start, and removed when the last evaluation ends.

Two agents and the user, 200 prints each at the same time:

| | Agent A | Agent B | User | Afterwards |
|---|---|---|---|---|
| `contextlib.redirect_stdout` | 1 of its 200 lines | 199 of A, 198 of B, 12 of the user | 0 of 200, 2 of B | `sys.stdout` is a dead `StringIO` |
| contextvar proxy | 200 | 200 | 200 | restored |

| Captured | Not captured |
|---|---|
| `print`, `sys.stderr`, `sys.stdout.buffer`, warnings, `traceback.print_exc`, `help()` | `sys.__stdout__`, `os.write(1, ...)` |
| `logging`, also handlers made before the call; `rich` consoles made before | C `printf` and other C-level writes |
| `subprocess`, `os.system`, `!cmd`, asyncio subprocesses | `os.spawn*`, `multiprocessing` children |
| threads, pools, timers, `asyncio.to_thread` | raw `_thread.start_new_thread` |
| IPython `display()`, `plt.show()` | |

What is not captured goes to the user's terminal; it is not lost. Redirecting file descriptors would catch it, but also the live console (reasoned, not
measured). A thread that outlives the call prints to the user again.

Child processes write to one temporary file that is read after each statement, so their output is in order with `print` between statements, not
within one, and does not stream. Agent code has no keyboard: `input()` raises `EOFError`. `breakpoint()` and
`quit()` end the call with an error, not the session.

### Figures

- Always the Agg backend inside agent code, whatever the user chose: no window opens and no GUI is touched off the main thread. The user's own figures
  keep their backend.
- New figures are shown at `plt.show()` or at the end of the call and then closed, as in Jupyter. Off the main thread each evaluation has its own
  table of open figures (`Gcf.figs`); with the shared one, two threads draw into each other's figure.
- On the main thread agent code can change a figure the user has open; it is shown when it changed (`figure.stale`).
- PNG with a longest side of 1,568 pixels.

### Stopping

`stop()` sends SIGURG when agent code is on the main thread (its default action is to do nothing, and the program may use SIGALRM), else
`PyThreadState_SetAsyncExc`, else cancels the task in the caller's loop. `Stop` subclasses `KeyboardInterrupt`, so `except Exception` does not
catch it. A timeout is sent again every second if the code swallowed it, and no further statement starts after a stop.

Seconds until the call ended, with a timeout of 0.2 s:

| Code | Main thread | Other thread |
|---|---|---|
| Python loop; many small numpy calls | 0.26; 0.24 | 0.22; 0.31 |
| `time.sleep(3)`; lock; `queue.get`; `subprocess` (3 s each) | 0.21; 0.21; 0.20; 0.46 | 3.01; 3.00; 3.00; 3.02 |
| one numpy sort of 1.6 GB; polars sort | 1.9; 7.8 | 0.4; 4.0 |
| SVD; `sum(range(3e8))`; regex backtracking | 6.5; 14; 24 | 13; 17; 24 |

900 stops at random moments on the main thread (timeout, `stop()`, Ctrl-C) and 600 on four other threads all ended the call with the right status.
`ok` appears only when the code had already ended before the stop (checked in 720 more runs). A Ctrl-C that lands just before or after the agent's
code raises an ordinary `KeyboardInterrupt` in the caller (1 to 17 of 300): the loop must handle it there.

### Namespace

- Module, REPL, notebook: the caller's real globals.
- Function: a flat dict of globals and locals. `write_back()` works on **3.11 and 3.12 too**, with `PyFrame_LocalsToFast`, for existing, unbound, closure and
  generator variables. A name the function does not already have cannot be added; it stays in `session.objects`.
- Sub-agent: `Layer`, a flat dict of the parent's names plus its own, refreshed before each call (0.06 ms per 1,000 names). `trim()` at the end
  releases the parent's objects that its functions do not use.

| Layer as | Class bodies | `"n" in globals()` | cloudpickle | Global lookup |
|---|---|---|---|---|
| dict subclass with `__missing__` | NameError | False | fails | 250 to 810 ns |
| parent names merged in `__builtins__` | work | False | fails | 144 ns (3.13) |
| flat copy (chosen) | work | True | works | 12 to 22 ns |

- Objects made by the evaluator equal those of plain `exec` in type, size, pickle, code object, `__module__`, qualified name and docstring.
  Nothing stays alive after an error.

### Object undo

1. Keep the old bindings of all names (references only).
2. Read the syntax tree: which names, or paths such as `plt.rcParams`, the code reads and which it can change in place. Assignments, `del`,
   augmented assignment, `inplace=`, `out=`, and calls. A call can change its receiver and arguments unless it is a known reading method or comes
   from the standard library or a listed package. Changes to `y` count for `x` after `y = x[1:]`.
3. Copy the content of names it can change, up to 1 GB per call, and of names it only reads up to 16 MB.
4. After the call compare and keep only what changed. Restoring puts the content back **into the same object**, so every reference sees it.

| Type | Copy | Compare |
|---|---|---|
| pandas 3 | free (copy-on-write) | free (block references) |
| pandas 2 | full copy | full |
| polars | free (`clone`) | full (`equals`) |
| numpy, torch | full copy | full |
| list, dict, set, deque | references, then the same for each item | by identity |
| dataclass, slots, any Python object | its fields, then the same for each | by identity |
| `numpy.random.Generator` | its state | its state |
| open file, iterator, connection, C object | named in `missed` | |

Over the limit nothing of that name is copied and `missed` says so: `{'df': 'too large to copy (1,200 MB)'}`.

## Numbers

Python 3.13, milliseconds. On the small calls 3.15 is up to 15% slower. 3.11 is up to 30% faster, except 25% slower for prints.

| Small calls | `exec` | evaluator | with undo |
|---|---|---|---|
| `y = x + 1; y`, 1,000 names | 0.012 | 0.046 | 0.28 |
| the same with a timeout | | 0.079 | |
| 200 statements | 0.47 | 1.5 | 5.1 |
| 5 lines of pandas ending in `df.describe()` | 3.7 | | 5.6 |
| `1/0`; one `await`; 1,000 prints | | 0.048; 0.048; 1.0 | |

| Large objects | `exec` | with undo |
|---|---|---|
| pandas 3, 2 GB: `df.head()` | 0.014 | 0.026, or 1.3 with repr and HTML |
| pandas 3, 2 GB: `df["new"] = 1` | 4.2 | 1.2 |
| pandas 3, 2 GB: `df.loc[0, "c1"] = 1` | 3.2 | 2.0 |
| pandas 3, 2 GB: `df = df[df.c1 > .5]` | 55 | 54 |
| pandas 3, 2 GB: `df.iloc[0] = 0.0` | 0.3 | 34, pandas copies every column it writes to |
| pandas 2, 2 GB: `df.loc[0, "c1"] = 1` | 88 | 95, over the limit: not undoable, and named |
| 1 GB numpy: `a.mean()` | 15.6 | 16.0 |
| 1 GB numpy: `a[0] = 1` | 0.004 | 23; 35 to 180 wall |
| 1 GB numpy: passed to an unknown function, unchanged | | 17 to 73; 20 to 140 wall |
| polars, 2 GB: `df[0, "c1"] = 1` | 10 | 74, the compare |
| list of 1e7: read; `l[0] = 1` | | 0.05; 126 |
| dict of 1e6: read; `d[0] = 1` | | 0.05; 22 |
| list of 100,000 dicts: read; change one | | 4.4; 358 (590 wall) |

Putting back a 1 GB array takes 32 ms, a pandas frame under 1 ms. Choosing a describer by class name takes 0.2 us, and pandas, numpy and torch are not
imported. Importing `evaluate` takes about 50 ms, the whole budget of `import pyptr`, so it must be loaded at the first call.

## Traps

- **ipykernel 7** runs all cells in one `Context` object. Running its loop from inside a cell fails with "context already entered", the queued
  cell never runs and the front end waits forever.
- **IPython 9** assigns `sys.stdout.write` while a cell runs. On a proxy that shadows the routing and sends a background agent's output to the user.
  The proxy forwards attribute assignment.
- Threads do not inherit context variables except on free-threaded 3.14+. The audit event for thread starts exists from 3.12 on.
- `SetAsyncExc` does not wake a loop waiting in `select`: also `call_soon_threadsafe`. It can arrive after the code ended: clear it under a lock in the thread
  that ran the code.
- `quit()` closes `sys.stdin` before it raises; in IPython it ends the session through `ask_exit`.
- `savefig` leaves `figure.stale` True. `fig` as the last value plus the open figure gives two images unless one is remembered.
- `df.plot()` and seaborn import pyplot inside a statement: the backend must be set at the end of that import, not between statements.
- `__warningregistry__` hides a warning the second time: remove it before each call.
- A lone string compiled as a module sets `__doc__`. `compile()` inherits this module's `__future__` flags without `dont_inherit=True`.
- Class names differ by version (`pandas.core.frame.DataFrame`, `pandas.DataFrame`): register by first package and class name.
- `functools.singledispatch` needs the class itself, so it would import pandas.
- **`a.resize(20)` fails** ("cannot resize an array that references or is referenced") because undo holds a reference. It works in plain
  `exec`. `np.resize` or `refcheck=False` works. The only difference in behaviour found.
- `emit` gets one event per `write`, so `print(42)` gives "42" and "\n": the console joins them.
- A task that ends with `Stop` must be read once more, or asyncio prints "Task exception was never retrieved" to the user (fixed, tested). A stop
  in the microseconds in which the first event loop of a thread is made can still print one "Exception ignored" line; the call ends correctly.
- Jobs started in the background by a shell ignore SIGINT, so tests of Ctrl-C must set the handler. ipykernel may send one `print` in two
  messages, so tests must join them.
- Benchmarks of undo must drop the previous undo first: it holds gigabytes, and the page faults look like a cost of undo.
- Reading the tree is a judgement, not a proof. A change through a name the code does not mention (a C extension, a module's private state) is
  neither undone nor reported.

## What DESIGN.md should change

1. **D3**: write-back on all versions, not only 3.13+. Say that new names stay in `session.objects`, and that `global x` in code called from a function
   writes to the layer; the module's `x` stays as it was.
2. **D4, D24**: in Jupyter, code that awaits runs in a helper thread, and objects of the kernel's loop need `await peter.aio(...)`, which gives its loop to
   the evaluator. `%%peter` could use that route by default. Decide with brief 20.
3. **D6**: outputs are nbformat dicts from the start, used unchanged by D12. Figures are always Agg and closed after the call, so the terminal needs a way to show
   them (path or viewer). List what is not captured. Subprocess output is captured, against the prompt text quoted in brief 04.
4. **D7**: keep Python 3.11 and share one thread patch between gate and evaluator. One file name pattern for agent code. `sys.stdin` and `!cmd` are done here,
   as brief 17 asks.
5. **D9**: replace `functools.singledispatch` by `typed`. State the limits (1 GB, 16 MB), that numpy, torch and pandas 2 are copied, and that undo
   holds old objects. Give the history a memory limit and `del` a note.
6. **D16**: a layer is a flat copy, refreshed per call and trimmed at the end. Say that a sub-agent waiting in a sleep, lock or subprocess cannot be stopped; its result is
   dropped. `peter.sh` should wait with short polls so that it can be.
7. **New**: random state is shared with the user, as in any Python code. gptr's isolation is not carried over; put a line in `PARITY.md`.
8. **Rule on import**: `evaluate` and `undo` are loaded at the first call.

Estimate for the real modules: about 900 code lines (`evaluate`, `undo`, `workspace`, `typed`), tests 900.
