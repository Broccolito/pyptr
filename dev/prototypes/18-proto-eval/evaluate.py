"""Run agent code in a live namespace, one statement at a time, and keep what it shows.

    run = Evaluation(code, ns).run()
    run.status    ok | error | syntax | interrupt | timeout | cancelled
    run.outputs   notebook outputs (nbformat dicts), in the order they happened
"""

from __future__ import annotations

import __future__
import ast
import asyncio
import base64
import contextvars
import ctypes
import functools
import inspect
import io
import itertools
import linecache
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

LIMIT = 10_000_000  # characters of output kept per call
IMAGE_SIDE = 1568  # longest side of a figure, in pixels

_current: contextvars.ContextVar[Evaluation | None] = contextvars.ContextVar("pyptr_run", default=None)
_numbers = itertools.count(1)
_FUTURE = functools.reduce(int.__or__, (getattr(__future__, n).compiler_flag for n in __future__.all_feature_names))


class Stop(KeyboardInterrupt):
    """Raised inside agent code by a timeout or a cancel. `except Exception` does not catch it."""


class Evaluation:
    def __init__(self, code, ns, *, timeout=None, emit=None):
        self.code, self.ns, self.timeout, self.emit = code, ns, timeout, emit
        self.status, self.outputs = "ok", []
        self.done = self.total = self.seconds = 0
        self.streams = {name: _sink(self, name) for name in ("stdout", "stderr")} | {"stdin": _NoInput()}
        self._size, self._file, self._read = 0, None, 0
        self._lock, self._over = threading.Lock(), threading.Event()
        self._why = None  # "timeout" or "cancelled" once stop() was called

    def run(self):
        started = time.perf_counter()
        self._thread = threading.get_ident()
        if self.timeout is not None:
            threading.Thread(target=self._watch, daemon=True).start()
        with _installed(), _ipython_builtins():
            token = _current.set(self)
            try:
                self._run()
            except BaseException as error:  # SystemExit too: agent code never ends the process
                self._failed(error)
            finally:
                _current.reset(token)
        for out in self.outputs:
            if out["output_type"] == "stream":
                out["text"] = "".join(out["text"])
        self.seconds = time.perf_counter() - started
        return self

    def _run(self):
        units, quiet = self._compile()
        self.total = len(units)
        self._figures = _Figures(self)
        try:
            value = _drive(self._statements(units), any(u.co_flags & inspect.CO_COROUTINE for u in units))
            if value is not None and not quiet:
                self.show(value, "execute_result")
        finally:
            with self._lock:  # from here on stop() does nothing
                self._over.set()
                ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(self._thread), None)
            self._figures.collect(close=True)
            self._child_output()

    def _compile(self):
        self.code = _ipython_syntax(self.code)
        self.name = f"<peter-{next(_numbers)}>"
        lines = self.code.splitlines(True)
        linecache.cache[self.name] = (len(self.code), None, lines, self.name)  # mtime None: never dropped as stale
        body = compile(self.code, self.name, "exec", ast.PyCF_ONLY_AST, dont_inherit=True).body
        flags, units = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT, []
        for node in body:
            # an expression is compiled as one, so that a lone string does not become __doc__
            tree, mode = (ast.Expression(node.value), "eval") if isinstance(node, ast.Expr) else (ast.Module([node], []), "exec")
            units.append(compile(tree, self.name, mode, flags, dont_inherit=True))
            flags |= units[-1].co_flags & _FUTURE
        if not body or not isinstance(body[-1], ast.Expr):
            return units, True
        rest = lines[body[-1].end_lineno - 1].encode()[body[-1].end_col_offset :]
        return units, rest.lstrip().startswith(b";")

    async def _statements(self, units):
        value = None
        for unit in units:
            value = eval(unit, self.ns)
            if unit.co_flags & inspect.CO_COROUTINE:
                value = await value
            self.done += 1
            self._child_output()
            _route_pyplot()  # it may have just been imported
        return value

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
            self._file = tempfile.TemporaryFile()
        return self._file

    def _child_output(self):
        if self._file is not None:
            size = os.fstat(self._file.fileno()).st_size
            if size > self._read:
                self.write("stdout", os.pread(self._file.fileno(), size - self._read, self._read).decode(errors="replace"))
                self._read = size

    def _failed(self, error):
        if isinstance(error, Stop) and not self._why:
            raise error  # an outer evaluation was stopped, not this one
        if self.done == 0 and isinstance(error, SyntaxError) and self.total == 0:
            self.status = "syntax"
        else:
            self.status = self._why or ("interrupt" if isinstance(error, KeyboardInterrupt) else "error")
        if self.status in ("error", "syntax"):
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
            self._why = why
            if self._thread == threading.main_thread().ident and hasattr(signal, "pthread_kill"):
                signal.pthread_kill(self._thread, signal.SIGURG)  # also ends a blocking system call
            else:
                ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(self._thread), ctypes.py_object(Stop))

    def _watch(self):
        wait = self.timeout
        while not self._over.wait(wait):
            self.stop("timeout")
            wait = 1  # again, in case the code swallowed it


# What agent code shows


class _Text(reprlib.Repr):
    """repr() of small values; only the start of a list of ten million."""

    def __init__(self):
        super().__init__()
        self.maxlevel = 20
        self.maxlist = self.maxtuple = self.maxset = self.maxfrozenset = self.maxdeque = self.maxdict = self.maxarray = 1000
        self.maxstring = self.maxother = self.maxlong = 100_000

    def repr_dict(self, x, level):  # reprlib sorts the keys
        shown = [f"{self.repr1(k, level - 1)}: {self.repr1(v, level - 1)}" for k, v in itertools.islice(x.items(), self.maxdict)]
        return "{" + ", ".join(shown + ["..."] * (len(x) > self.maxdict)) + "}"

    def repr_set(self, x, level):
        return self._any_order(x, level) if x else "set()"

    def _any_order(self, x, level):
        return "{" + ", ".join([self.repr1(i, level - 1) for i in itertools.islice(x, self.maxset)] + ["..."] * (len(x) > self.maxset)) + "}"

    def repr_instance(self, x, level):
        text = repr(x)
        return text if len(text) <= self.maxother else text[: self.maxother] + " ..."


_text = _Text().repr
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
    data = {"text/plain": _text(value)}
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
    return file.getvalue()


# Streams: sys.stdout and the like stand for the evaluation of the current context, or for the user's own


class _Stream:
    def __init__(self, name, real):
        self._name, self._real = name, real

    def _target(self):
        run = _current.get()
        return self._real if run is None else run.streams[self._name]

    def __getattr__(self, attribute):
        return getattr(self._target(), attribute)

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

_running, _install_lock, _undo = 0, threading.Lock(), []


class _installed:
    def __enter__(self):
        global _running
        with _install_lock:
            _running += 1
            if _running == 1:
                for name in ("stdout", "stderr", "stdin"):
                    if not isinstance(getattr(sys, name), _Stream):
                        _patch(sys, name, _Stream(name, getattr(sys, name)))
                _patch(threading.Thread, "start", _start)
                _patch(subprocess.Popen, "__init__", _popen)
                _patch(os, "system", _system)
                if shell := _shell():
                    _patch(shell.display_pub, "publish", functools.partial(_publish, shell.display_pub.publish))
                _route_pyplot()

    def __exit__(self, *exc):
        global _running
        with _install_lock:
            _running -= 1
            while _running == 0 and _undo:
                owner, name, old, new = _undo.pop()
                if getattr(owner, name) is new:  # else someone replaced it since
                    setattr(owner, name, old)


def _patch(owner, name, new):
    _undo.append((owner, name, getattr(owner, name), new))
    setattr(owner, name, new)


_thread_start, _popen_init, _os_system = threading.Thread.start, subprocess.Popen.__init__, os.system


def _start(self):
    """A thread started by agent code belongs to the same evaluation."""
    if _current.get():
        self.run = functools.partial(contextvars.copy_context().run, self.run)
    return _thread_start(self)


def _popen(self, *args, **kwargs):
    """A child process of agent code writes to the evaluation, not to the terminal, and cannot read the keyboard."""
    if run := _current.get():
        call = inspect.signature(_popen_init).bind(self, *args, **kwargs)
        call.apply_defaults()
        given = call.arguments
        given["stdin"] = subprocess.DEVNULL if given["stdin"] is None else given["stdin"]
        for name in ("stdout", "stderr"):
            given[name] = run.child_file() if given[name] is None else given[name]
        return _popen_init(*call.args, **call.kwargs)
    return _popen_init(self, *args, **kwargs)


def _system(command):
    if _current.get() is None:
        return _os_system(command)
    code = subprocess.call(command, shell=True)
    return code if os.name == "nt" else -code if code < 0 else code << 8


# matplotlib: figures of agent code are drawn without a window and belong to the evaluation


class _Tables:
    """pyplot's table of open figures: each evaluation off the main thread has its own."""

    def __init__(self, user):
        self._user = user

    def _table(self):
        run = _current.get()
        return self._user if run is None else run._figures.table

    def __getattr__(self, name):
        return getattr(self._table(), name)

    def __setitem__(self, key, value):
        self._table()[key] = value

    def __contains__(self, key):
        return key in self._table()

    def __iter__(self):
        return iter(self._table())

    def __len__(self):
        return len(self._table())


def _route_pyplot():
    pyplot = sys.modules.get("matplotlib.pyplot")
    if pyplot is None or not hasattr(pyplot, "show") or isinstance(pyplot._pylab_helpers.Gcf.figs, _Tables):
        return
    from matplotlib.backend_bases import _Backend
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    class backend(_Backend):
        FigureCanvas = FigureCanvasAgg

        @classmethod
        def show(cls, *args, **kwargs):
            _current.get()._figures.collect(close=True)

    users = pyplot._get_backend_mod
    helpers = pyplot._pylab_helpers.Gcf
    if run := _current.get():
        run._figures.adopt(helpers.figs)
    _patch(helpers, "figs", _Tables(helpers.figs))
    _patch(pyplot, "_get_backend_mod", lambda: users() if _current.get() is None else backend)


class _Figures:
    def __init__(self, run):
        self.run, self.table, self.before = run, OrderedDict(), {}
        if threading.current_thread() is threading.main_thread() and (helpers := sys.modules.get("matplotlib._pylab_helpers")):
            figs = helpers.Gcf.figs
            self.table = figs._user if isinstance(figs, _Tables) else figs
            self.before = {manager: manager.canvas.figure.stale for manager in self.table.values()}

    def adopt(self, table):
        """pyplot was imported during this call: every figure in it is new."""
        self.table = table

    def collect(self, close):
        """Show the figures this call made or changed, then close those it made, as Jupyter does."""
        for manager in list(self.table.values()):
            figure = manager.canvas.figure
            if manager not in self.before:
                if figure.axes or figure.texts or figure.images:
                    self.run.show(figure)
                self.table.pop(manager.num, None)
            elif figure.stale and not self.before[manager]:
                self.run.show(figure)


# IPython, only when it runs


def _shell():
    ipython = sys.modules.get("IPython")
    return ipython.get_ipython() if ipython else None


def _ipython_builtins():
    shell = _shell()
    return shell.builtin_trap if shell else threading.RLock()  # any context manager that does nothing


def _ipython_syntax(code):
    shell = _shell()
    return shell.transform_cell(code) if shell else code


def _publish(original, data, metadata=None, **kwargs):
    if run := _current.get():
        run.add({"output_type": "display_data", "data": data, "metadata": metadata or {}})
    else:
        original(data, metadata, **kwargs)


# await

_loops = threading.local()


def _drive(coroutine, awaits):
    """Run the statements to their end on this thread, inside an event loop when they await."""
    if not awaits:
        try:
            coroutine.send(None)
        except StopIteration as end:
            return end.value
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = getattr(_loops, "loop", None)
        if loop is None:
            loop = _loops.loop = asyncio.new_event_loop()  # kept, so that clients opened in one call work in the next
        spin = loop.run_until_complete
    else:
        spin = functools.partial(_nested, loop)
    task = loop.create_task(coroutine)
    try:
        return spin(task)
    except BaseException:
        if not task.done():  # interrupted while waiting
            task.cancel()
            spin(asyncio.gather(task, return_exceptions=True))
        raise


def _nested(loop, task):
    """Turn a loop that is already running, as in Jupyter, until `task` is done."""
    outer = asyncio.current_task(loop)
    waiting = len(loop._ready)
    if outer:
        asyncio._leave_task(loop, outer)
    try:
        while not task.done():
            loop._run_once()
    finally:
        if outer:
            asyncio._enter_task(loop, outer)
        # the outer turn still counts the callbacks this one took from the queue
        for _ in range(waiting):
            blank = asyncio.Handle(int, (), loop)
            blank.cancel()
            loop._ready.append(blank)
    return task.result()


def _on_stop(signum, frame):
    raise Stop


def evaluate(code, ns, **options):
    return Evaluation(code, ns, **options).run()
