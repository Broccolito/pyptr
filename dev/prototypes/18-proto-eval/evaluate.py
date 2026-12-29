"""Run agent code in a live namespace, one statement at a time, and keep what it shows.

run = Evaluation(code, ns)
run.tree      the parsed code, for the gate and undo
run.run()
run.status    ok | error | syntax | interrupt | timeout | cancelled
run.outputs   notebook outputs (nbformat dicts), in the order they happened
"""

from __future__ import annotations
import __future__

import ast
import asyncio
import base64
import contextlib
import contextvars
import ctypes
import functools
import importlib.machinery
import inspect
import io
import itertools
import linecache
import logging
import os
import reprlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

LIMIT = 10_000_000  # characters of output kept per call
IMAGE_SIDE = 1568  # longest side of a figure, in pixels

_current: contextvars.ContextVar[Evaluation | None] = contextvars.ContextVar("pyptr_run", default=None)
_numbers = itertools.count(1)
_FUTURE = functools.reduce(int.__or__, (getattr(__future__, n).compiler_flag for n in __future__.all_feature_names))


def _active():
    """The evaluation that this thread or task belongs to. Afterwards a thread left behind prints to the user again."""
    run = _current.get()
    return None if run is None or run.finished else run


class Stop(KeyboardInterrupt):
    """Raised inside agent code by a timeout or a cancel. `except Exception` does not catch it."""


class Evaluation:
    def __init__(self, code, ns, *, timeout=None, emit=None, loop=None):
        """`loop`: the event loop of an async caller, running in another thread; code that awaits runs there."""
        self.code, self.ns, self.timeout, self.emit, self.loop, self.future = code, ns, timeout, emit, loop, None
        self.name = f"<peter-{next(_numbers)}>"  # the file name in tracebacks
        self.status, self.outputs, self.finished = "ok", [], False
        self.done = self.total = self.seconds = 0
        self.streams = {name: _sink(self, name) for name in ("stdout", "stderr")} | {"stdin": _NoInput()}
        self._size, self._file, self._read = 0, None, 0
        self._lock, self._over = threading.Lock(), threading.Event()
        self._thread, self._handled = None, sys.exception()
        self._why = None  # "timeout" or "cancelled" once stop() was called

    def run(self):
        started = time.perf_counter()
        main = threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGURG")
        with _installed(), _ipython_builtins():
            token = _current.set(self)
            handler = main and signal.signal(signal.SIGURG, _on_stop)
            try:
                self._run()
            except BaseException as error:  # SystemExit too: agent code never ends the process
                self._failed(error)
            finally:
                self._end()
                if main:
                    signal.signal(signal.SIGURG, handler or signal.SIG_DFL)
                _current.reset(token)
                self.finished = True
                for out in self.outputs:
                    if out["output_type"] == "stream":
                        out["text"] = "".join(out["text"])
                self.seconds = time.perf_counter() - started
        return self

    def _run(self):
        units, quiet = self._compile()
        self.total = len(units)
        self.figures = _Figures(self)
        self.ns.pop("__warningregistry__", None)  # else a warning shows in the first call only
        self._thread = threading.get_ident()
        if self.timeout is not None:
            contextvars.Context().run(threading.Thread(target=self._watch, daemon=True).start)
        try:
            _drive(self, self._statements(units, quiet), any(u.co_flags & inspect.CO_COROUTINE for u in units))
        finally:
            self.figures.collect(end=True)
            self._child_output()

    @functools.cached_property
    def tree(self):
        """The syntax tree, also for the gate and for undo. Raises SyntaxError."""
        self.code = _ipython_syntax(self.code)
        self.lines = self.code.splitlines(True)
        linecache.cache[self.name] = (len(self.code), None, self.lines, self.name)  # mtime None: never dropped as stale
        return compile(self.code, self.name, "exec", ast.PyCF_ONLY_AST, dont_inherit=True)

    def _compile(self):
        body, flags, units = self.tree.body, ast.PyCF_ALLOW_TOP_LEVEL_AWAIT, []
        for node in body:
            # an expression is compiled as one, so that a lone string does not become __doc__
            tree, mode = (
                (ast.Expression(node.value), "eval") if isinstance(node, ast.Expr) else (ast.Module([node], []), "exec")
            )
            units.append(compile(tree, self.name, mode, flags, dont_inherit=True))
            flags |= units[-1].co_flags & _FUTURE
        if not body or not isinstance(body[-1], ast.Expr):
            return units, True
        rest = self.lines[body[-1].end_lineno - 1].encode()[body[-1].end_col_offset :]
        return units, rest.lstrip().startswith(b";")

    async def _statements(self, units, quiet):
        value = None
        try:
            for unit in units:
                if self._why:  # stopped before it began, or the last statement swallowed it
                    raise Stop
                value = eval(unit, self.ns)
                if unit.co_flags & inspect.CO_COROUTINE:
                    value = await value
                self.done += 1
                self._child_output()
            if value is not None and not quiet:
                self.show(value, "execute_result")
        finally:
            self._end()

    # Output

    def write(self, name, text):
        self._size += len(text)
        if self._size > LIMIT:
            if self._size - len(text) > LIMIT:
                return
            text = f"\n[output over {LIMIT:,} characters is not kept]\n"
        last = self.outputs[-1] if self.outputs else {}
        if last.get("name") != name:
            last = {"output_type": "stream", "name": name, "text": []}
            self.outputs.append(last)
        last["text"].append(text)
        self._tell({"output_type": "stream", "name": name, "text": text})

    def show(self, value, kind="display_data"):
        self.add({"output_type": kind, "data": mimebundle(value), "metadata": {}})
        self.figures.shown.add(id(value))

    def add(self, output):
        self.outputs.append(output)
        self._tell(output)

    def _tell(self, output):
        if self.emit:
            token = _current.set(None)
            try:
                self.emit(output)
            finally:
                _current.reset(token)

    def child_file(self):
        """Where child processes write that would otherwise write to the user's terminal."""
        if self._file is None:
            self._file = tempfile.TemporaryFile("a+b")  # append: reading does not move where they write
        return self._file

    def _child_output(self):
        if self._file is not None:
            self._file.seek(self._read)
            if data := self._file.read():
                self._read += len(data)
                self.write("stdout", data.decode(errors="replace"))

    def _failed(self, error):
        if isinstance(error, Stop) and not self._why:
            raise error  # an outer evaluation was stopped, not this one
        if self.total == 0 and isinstance(error, SyntaxError):
            self.status = "syntax"
            if (error.text or "").lstrip().startswith(("!", "%")):
                error.add_note("Magics and ! need IPython. Run programs with peter.sh().")
        else:
            self.status = self._why or ("interrupt" if isinstance(error, KeyboardInterrupt) else "error")
        if self.status in ("error", "syntax"):
            if isinstance(error, RuntimeError) and "different" in str(error) and "loop" in str(error):
                error.add_note(
                    "The object belongs to the caller's event loop; it can be awaited in a call made with `await peter.aio(...)`."
                )
            link = error  # called in an `except` block, the user's exception is the context of ours
            while link.__context__ not in (None, self._handled):
                link = link.__context__
            link.__context__ = None
            tb = error.__traceback__
            while tb and not tb.tb_frame.f_code.co_filename.startswith("<peter-"):
                tb = tb.tb_next
            lines = traceback.format_exception(type(error), error, tb)
            self.add({"output_type": "error", "ename": type(error).__name__, "evalue": str(error), "traceback": lines})

    # Stopping

    def stop(self, why="cancelled"):
        """Stop the code from another thread. Compiled code that does not return cannot be stopped."""
        with self._lock:
            if self._over.is_set():
                return
            self._why = self._why or why
            if self._thread is None:
                return
            if self.future:
                self.future.cancel()
            elif self._thread == threading.main_thread().ident and hasattr(signal, "pthread_kill"):
                signal.pthread_kill(self._thread, signal.SIGURG)  # also ends a blocking system call
            else:
                ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(self._thread), ctypes.py_object(Stop))
                if self.loop:
                    self.loop.call_soon_threadsafe(int)  # wakes a loop that waits

    def _end(self):
        """The code ended: from here on stop() does nothing."""
        with self._lock:
            self._over.set()
            if threading.get_ident() == self._thread:
                ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(self._thread), None)

    def _watch(self):
        wait = self.timeout
        while not self._over.wait(wait):
            self.stop("timeout")
            wait = 1  # again, in case the code swallowed it


# What agent code shows


_CUT = "\0..."
_short = reprlib.Repr()
_short.fillvalue, _short.maxlevel = _CUT, 20
for _name in ("list", "tuple", "dict", "set", "frozenset", "deque", "array"):
    setattr(_short, "max" + _name, 1000)
_short.maxstring = _short.maxlong = _short.maxother = 100_000


def text(value):
    """repr(value), but only the start of a list of ten million."""
    if type(value) in (list, tuple, dict, set, frozenset, str, bytes):
        short = _short.repr(value)
        if _CUT in short:
            return short.replace(_CUT, "...")
    full = repr(value)
    return full if len(full) <= 100_000 else full[:100_000] + " ..."


_MIME = {
    "_repr_html_": "text/html",
    "_repr_markdown_": "text/markdown",
    "_repr_latex_": "text/latex",
    "_repr_svg_": "image/svg+xml",
    "_repr_png_": "image/png",
    "_repr_jpeg_": "image/jpeg",
}


def mimebundle(value):
    """{"text/plain": ..., "text/html": ...}, from the methods Jupyter uses."""
    data = {"text/plain": text(value)}
    cls = type(value)  # looked up on the class: some objects answer to any attribute
    if hasattr(cls, "_repr_mimebundle_"):
        more = value._repr_mimebundle_()
        data |= more[0] if isinstance(more, tuple) else more or {}
    for method, mime in _MIME.items():
        if mime not in data and hasattr(cls, method):
            part = getattr(value, method)()
            data[mime] = part[0] if isinstance(part, tuple) else part
    if (figure := sys.modules.get("matplotlib.figure")) and isinstance(value, figure.Figure):
        data["image/png"] = png(value)
    return {k: base64.b64encode(v).decode() if isinstance(v, bytes) else v for k, v in data.items() if v is not None}


def png(figure):
    file = io.BytesIO()
    dpi = min(figure.dpi, IMAGE_SIDE / max(figure.get_size_inches()))
    figure.savefig(file, format="png", dpi=dpi, bbox_inches="tight")
    figure.stale = False  # until it changes again
    return file.getvalue()


# Streams: sys.stdout and the like stand for the evaluation of the current context, or for the user's own


class _Stream:
    def __init__(self, name, real):
        self.__dict__.update(_name=name, _real=real)

    def _target(self):
        run = _active()
        return self._real if run is None else run.streams[self._name]

    def __getattr__(self, attribute):
        return getattr(self._target(), attribute)

    def __setattr__(self, attribute, value):  # IPython replaces sys.stdout.write while a cell runs
        setattr(self._target(), attribute, value)

    def __iter__(self):
        return iter(self._target())


class _Raw(io.RawIOBase):
    def __init__(self, run, name):
        self._to = functools.partial(run.write, name)

    def writable(self):
        return True

    def write(self, data):
        self._to(bytes(data).decode("utf-8", "replace"))
        return len(data)


def _sink(run, name):
    return io.TextIOWrapper(_Raw(run, name), "utf-8", "surrogateescape", newline="", write_through=True)


class _NoInput(io.TextIOBase):
    def readline(self, size=-1):
        raise EOFError("agent code cannot read the keyboard; ask the user instead")

    read = __next__ = readline

    def close(self):  # quit() closes standard input first
        pass


# Patches, in place only while an evaluation runs. Each acts only in the context of an evaluation.

_running, _patches, _patch_lock = 0, {}, threading.RLock()


class _installed:
    def __enter__(self):
        global _running
        with _patch_lock:
            _running += 1
            for name in ("stdout", "stderr", "stdin"):
                _patch(sys, name, functools.partial(_Stream, name))
            _patch(sys, "breakpointhook", _refused("open a debugger"))
            _patch(threading.Thread, "start", _start)
            _patch(subprocess.Popen, "__init__", _popen)
            _patch(os, "system", _system)
            _patch(logging.StreamHandler, "emit", _emit)
            if shell := _shell():
                _patch(shell.display_pub, "publish", _publish)
                _patch(shell, "ask_exit", _refused("end the session"))  # what quit() does in IPython
                _patch(shell, "system", functools.partial(_shell_system, shell))
            if _finder not in sys.meta_path:
                sys.meta_path.insert(0, _finder)
            if pyplot := sys.modules.get("matplotlib.pyplot"):
                _route(pyplot)

    def __exit__(self, *exc):
        global _running
        with _patch_lock:
            _running -= 1
            if _running == 0:
                if _finder in sys.meta_path:
                    sys.meta_path.remove(_finder)
                for (owner, name), (old, new) in _patches.items():
                    if getattr(owner, name) is new:  # else someone else replaced it since
                        setattr(owner, name, old)
                _patches.clear()


def _patch(owner, name, wrap):
    old = getattr(owner, name)
    if (owner, name) not in _patches or _patches[owner, name][1] is not old:
        _patches[owner, name] = old, wrap(old)
        setattr(owner, name, _patches[owner, name][1])


def _refused(what):
    def wrap(original):
        def refuse(*args, **kwargs):
            if _active():
                raise RuntimeError(f"agent code cannot {what}")
            return original(*args, **kwargs)

        return refuse

    return wrap


def _start(original):
    def start(self):
        """A thread started by agent code belongs to the same evaluation."""
        if _active():
            self.run = functools.partial(contextvars.copy_context().run, self.run)
        return original(self)

    return start


def _popen(original):
    def __init__(self, *args, **kwargs):
        """A child process of agent code writes to the evaluation, not to the terminal, and cannot read the keyboard."""
        if run := _active():
            call = inspect.signature(original).bind(self, *args, **kwargs)
            call.apply_defaults()
            for name, stream in (
                ("stdin", subprocess.DEVNULL),
                ("stdout", run.child_file()),
                ("stderr", run.child_file()),
            ):
                if call.arguments[name] is None:
                    call.arguments[name] = stream
            args, kwargs = call.args[1:], call.kwargs
        original(self, *args, **kwargs)

    return __init__


def _system(original):
    def system(command):
        if _active() is None:
            return original(command)
        code = subprocess.call(command, shell=True)
        return code if os.name == "nt" else -code if code < 0 else code << 8

    return system


def _real(name):
    stream = getattr(sys, name)
    return stream._real if isinstance(stream, _Stream) else stream


def _emit(original):
    def emit(self, record):
        """A log handler made before the call holds the user's stream."""
        run = _active()
        if run and self.stream in (_real("stdout"), _real("stderr")):
            run.write("stderr", self.format(record) + self.terminator)
        else:
            original(self, record)

    return emit


# matplotlib: figures of agent code are drawn without a window and belong to the evaluation


class _Tables:
    """pyplot's table of open figures: each evaluation off the main thread has its own."""

    def __init__(self, user):
        self._user = user

    def _table(self):
        run = _active()
        return self._user if run is None else run.figures.table

    def __getattr__(self, name):
        return getattr(self._table(), name)


for _name in ("__setitem__", "__getitem__", "__contains__", "__iter__", "__len__"):
    setattr(_Tables, _name, lambda self, *args, _name=_name: getattr(self._table(), _name)(*args))


class _Finder:
    """Routes pyplot at the end of its import."""

    def find_spec(self, name, path=None, target=None):
        if name == "matplotlib.pyplot":
            spec = importlib.machinery.PathFinder.find_spec(name, path)
            load = spec.loader.exec_module
            spec.loader.exec_module = lambda module: (load(module), _route(module))
            return spec


_finder = _Finder()


def _route(pyplot):
    from matplotlib.backend_bases import _Backend
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    class backend(_Backend):
        FigureCanvas = FigureCanvasAgg

        @classmethod
        def show(cls, *args, **kwargs):
            _active().figures.collect()

    helpers = pyplot._pylab_helpers.Gcf
    _patch(helpers, "figs", _Tables)
    _patch(pyplot, "_get_backend_mod", lambda users: lambda: users() if _active() is None else backend)


class _Figures:
    """On the main thread agent code sees the user's open figures, elsewhere only its own."""

    def __init__(self, run):
        self.run, self.table, self.before, self.shown = run, OrderedDict(), {}, set()
        pyplot = sys.modules.get("matplotlib.pyplot")
        if pyplot and threading.current_thread() is threading.main_thread():
            self.table = pyplot._pylab_helpers.Gcf.figs._user
            self.before = {manager: manager.canvas.figure.stale for manager in self.table.values()}
            for manager in self.before:
                manager.canvas.figure.stale = False  # so that a change by agent code shows

    def collect(self, end=False):
        """Show the figures this call made or changed, and close those it made, as Jupyter does."""
        for manager in list(self.table.values()):
            figure = manager.canvas.figure
            new = manager not in self.before
            if figure.stale or new and id(figure) not in self.shown:
                self.run.show(figure)
            if new:
                self.table.pop(manager.num, None)
            elif end and self.before[manager]:
                figure.stale = True


# IPython, only when it runs


def _shell():
    ipython = sys.modules.get("IPython")
    return ipython.get_ipython() if ipython else None


def _ipython_builtins():
    shell = _shell()
    return shell.builtin_trap if shell else contextlib.nullcontext()


def _ipython_syntax(code):
    shell = _shell()
    return shell.transform_cell(code) if shell else code


def _shell_system(shell, original):
    def system(command):
        """!command. ipykernel would fork a terminal, where the gate cannot ask about it."""
        if _active() is None:
            return original(command)
        shell.user_ns["_exit_code"] = subprocess.call(shell.var_expand(command, depth=1), shell=True)

    return system


def _publish(original):
    def publish(data, metadata=None, **kwargs):
        if run := _active():
            run.add({"output_type": "display_data", "data": data, "metadata": metadata or {}})
        else:
            original(data, metadata, **kwargs)

    return publish


# await

_loops = threading.local()


def _drive(run, coroutine, awaits):
    """Run the statements to their end: directly, or in an event loop when they await."""
    if not awaits:
        try:
            coroutine.send(None)
        except StopIteration:
            return
    if run.loop:
        run.future = asyncio.run_coroutine_threadsafe(coroutine, run.loop)
        run.future.result()
        return
    if not hasattr(_loops, "loop"):
        _loops.loop = asyncio.new_event_loop()  # kept, so that clients opened in one call work in the next
    run.loop = _loops.loop
    if asyncio._get_running_loop() is None:
        return _spin(run, coroutine)
    # This thread already turns a loop, as in Jupyter, and loops do not nest. Another thread turns ours meanwhile.
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(contextvars.copy_context().run, _spin, run, coroutine)
        try:
            return future.result()
        except KeyboardInterrupt:
            if future.done():
                raise
            run.stop("interrupt")
            return future.result()


def _spin(run, coroutine):
    run._thread = threading.get_ident()
    task = run.loop.create_task(coroutine)
    try:
        return run.loop.run_until_complete(task)
    except BaseException:
        task.cancel()  # if it was interrupted while waiting
        run.loop.run_until_complete(asyncio.gather(task, return_exceptions=True))  # else asyncio logs its exception
        raise


def _on_stop(signum, frame):
    raise Stop


def evaluate(code, ns, **options):
    return Evaluation(code, ns, **options).run()
