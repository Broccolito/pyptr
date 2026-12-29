"""Run agent code in a live namespace, one statement at a time, and keep what it shows.

While code runs, a few names of the process are replaced: `sys.stdout`, `sys.stderr`, `sys.stdin`, `input`,
`Thread.start`, `Popen.__init__`, `os.system`, log handlers, pyplot's table of figures and IPython's display. Each
replacement acts only in the context of an evaluation, so the person and other threads notice nothing, and all of
them are taken back when the last evaluation ends.

Not captured, but shown in the person's terminal: what C code prints, `os.write(1, ...)`, `sys.__stdout__`,
`multiprocessing` children and threads started with the raw `_thread` module.
"""

from __future__ import annotations
import __future__

import _thread
import ast
import base64
import builtins
import contextlib
import contextvars
import ctypes
import functools
import importlib.machinery
import inspect
import io
import itertools
import json
import linecache
import logging
import numbers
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
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from types import CodeType, ModuleType
from typing import IO, Any, TextIO, cast

from . import _workspace
from ._errors import Cancelled, Denied
from ._types import EvalResult, Image

CODE_PREFIX = "<peter-"  # agent code is compiled as "<peter-N>"; the gate finds the agent's line by it
OUTPUT_LIMIT = 1_000_000  # characters printed that are kept per call
VALUE_LIMIT = 100_000  # characters of one value or error message
RICH_LIMIT = 10_000_000  # characters of one HTML, image or other rich form; a longer one is left out
FIGURE_LIMIT = 50  # figures drawn per call
_POLL = 0.05  # seconds between two looks at the cancel event, and between two tries to stop
_AGAIN = 1.0  # seconds after which a stop that the code swallowed is sent again

_PACKAGE = os.path.dirname(os.path.abspath(__file__)) + os.sep
_FUTURE = functools.reduce(int.__or__, (getattr(__future__, n).compiler_flag for n in __future__.all_feature_names))
_current: contextvars.ContextVar[_Evaluation | None] = contextvars.ContextVar("pyptr_evaluation", default=None)
_numbers = itertools.count(1)
_running: list[_Evaluation] = []  # outermost first


class _Stop(Cancelled, KeyboardInterrupt):
    """A stop inside agent code. As a KeyboardInterrupt it also leaves an event loop, which other exceptions do not."""


def evaluate(
    code: str,
    ns: dict[str, Any],
    *,
    timeout: float | None = None,
    cancel: threading.Event | None = None,
    on_output: Callable[[str], None] | None = None,
    loop: Any = None,
) -> EvalResult:
    """Run code in a namespace and return what it showed, as a notebook cell would.

    Statements run in order until the first error. A syntax error runs nothing. The value of a last expression is
    shown unless it ends in `;`. Top-level `await` works; its event loop is kept for the next call of the thread.

    Args:
        code: Python source. IPython's `%` and `!` lines work where IPython runs.
        ns: The namespace, used as the globals of the code.
        timeout: Seconds after which the code is stopped. Compiled code stops only when it returns, and so does a
            blocking call that does not run on the main thread.
        cancel: Stops the code when it is set.
        on_output: Gets each piece of output when it is written, on the thread that wrote it.
        loop: The running event loop of an async caller in another thread. Code that awaits runs there.

    Returns:
        The result. Its `status` says how the code ended.

    Raises:
        KeyboardInterrupt: The person pressed Ctrl-C. Its attribute `result` is the EvalResult.
        ValueError: The timeout is not a number of seconds. Nothing ran.

    Examples:
        >>> evaluate("x = 20\\nx + 1", {}).output
        '21\\n'
    """
    if timeout is not None and not (isinstance(timeout, numbers.Real) and timeout >= 0):  # it would limit nothing
        raise ValueError(f"timeout must be a number of seconds, not {timeout!r}.")
    run = _Evaluation(code, ns, cancel, on_output, loop)
    with _CtrlC(run) as held:
        result, interrupt = run.run(timeout)
    if interrupt := held.late() or interrupt or held.hit:
        interrupt.result = result  # type: ignore[attr-defined]
        try:
            raise interrupt
        finally:
            del interrupt
    return result


class _CtrlC:
    """Ctrl-C stops agent code at once, but waits while pyptr prepares or cleans up: that must not stop half-way."""

    def __init__(self, run: _Evaluation) -> None:
        self.run = run
        self.before: Any = None
        self.hit: BaseException | None = None  # what was raised in the code, which may have caught it

    def __enter__(self) -> _CtrlC:
        if threading.current_thread() is threading.main_thread() and callable(signal.getsignal(signal.SIGINT)):
            self.before = signal.signal(signal.SIGINT, self._handle)
        return self

    def __exit__(self, *exc: object) -> None:
        if self.before and signal.getsignal(signal.SIGINT) == self._handle:
            signal.signal(signal.SIGINT, self.before)

    def _handle(self, signum: int, frame: Any) -> None:
        if not self.run.open:
            self.run.pressed = True
            return
        try:
            self.before(signum, frame)
        except KeyboardInterrupt as error:  # a front end may have asked instead
            self.hit = type(error)(*error.args)  # a copy, as the traceback holds the objects of the code
            self.run._sent = time.monotonic()
            self.run._why = self.run._why or "interrupt"  # the watcher stops code that goes on
            raise

    def late(self) -> BaseException | None:
        """What a Ctrl-C that had to wait raises."""
        try:
            if self.run.pressed:
                self.before(signal.SIGINT, None)
        except KeyboardInterrupt as error:
            return error
        return None


def stop(ns_or_thread: Any = None) -> None:
    """Interrupt the evaluation that is running, from any thread.

    Args:
        ns_or_thread: Only the evaluation in this namespace, or on this thread. By default the outermost one.
    """
    for run in list(_running):
        if ns_or_thread is None or run.ns is ns_or_thread or run.thread == getattr(ns_or_thread, "ident", ns_or_thread):
            run.stop("interrupt")
            return


def real_stdout() -> TextIO:
    """The person's own standard output, also while agent code runs."""
    return _real("stdout")


@contextmanager
def aside() -> Iterator[None]:
    """What is printed in the block goes to the person, not into the output of the agent code around it."""
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


def result_text(result: EvalResult, *, budget: int) -> str:
    """What the model reads about a call: the output, then how the code ended and which names and settings changed.

    Secrets are removed. Output over the budget loses its middle, and a line says how to get all of it.

    Args:
        result: The result of `evaluate`.
        budget: Tokens, about.
    """
    from . import _redact, _text
    from ._tools import output

    done = f"{result.n_done} of {result.n_total} statements completed"
    tail = {
        "ok": "",
        "error": f"[Error; {done}.]",
        "timeout": f"[Timed out after {result.elapsed:.1f} s; {done}. For long programs use peter.bg().]",
        "interrupt": f"[Interrupted after {result.elapsed:.1f} s; {done}.]",
        "blocked": f"[Refused; {done}.]",
        "syntax": "[Syntax error; nothing ran.]",
    }[result.status]
    changes = result.changes
    kinds = getattr(changes, "kinds", {})
    added = [f"{name} ({kinds[name]})" if name in kinds else name for name in changes.added]
    parts = (("added", added), ("changed", changes.modified), ("removed", changes.removed))
    if names := "; ".join(f"{part}: {_workspace.listed(names)}" for part, names in parts if names):
        tail += f"\n[Names {names}]"
    tail = "\n".join([tail, *(f"[{line}]" for line in getattr(changes, "state", ()))]).strip()
    body = _redact.redact(output.clean(result.output)).rstrip("\n")
    if not body.strip() and not tail:
        return "[no output]"
    body = output.cap(body, max(budget - _text.tokens(tail) - 40, 50))  # 40: the line that cap() adds
    return "\n".join(part for part in (body, tail) if part)


class _Evaluation:
    """One call of `evaluate`."""

    figures: _Figures

    def __init__(
        self,
        code: str,
        ns: dict[str, Any],
        cancel: threading.Event | None,
        on_output: Callable[[str], None] | None,
        loop: Any,
    ) -> None:
        self.code, self.ns, self.cancel, self.on_output, self.loop = code, ns, cancel, on_output, loop
        self.name = f"{CODE_PREFIX}{next(_numbers)}>"
        self.lines: list[str] = []
        self.body: list[ast.stmt] = []
        self.total = self.done = 0
        self.value: Any = None
        self.outputs: list[dict[str, Any]] = []
        self.text: list[str] = []  # the same as plain text
        self.open = False  # agent code runs, so a stop or Ctrl-C may raise
        self.pressed = False  # Ctrl-C came while it was not open
        self.outside = False  # the stop was meant for an outer evaluation
        self.finished = False  # from then on what its threads print goes to the person
        self.streams: dict[str, Any] = {"stdout": _sink(self, "stdout"), "stderr": _sink(self, "stderr")}
        self.streams["stdin"] = _NoInput()
        self.thread = threading.get_ident()  # the thread that runs the code
        self._size = 0
        self._child: IO[bytes] | None = None
        self._read = 0
        self._lock, self._over = threading.Lock(), threading.Event()
        self._future: Any = None
        self._why: str | None = None  # "timeout" or "interrupt" once it was stopped
        self._sent = float("-inf")  # when the last stop was sent
        self._leaving: StopIteration | None = None
        self._handled = sys.exception()

    def run(self, timeout: float | None) -> tuple[EvalResult, BaseException | None]:
        """The result, and the Ctrl-C to raise again if there was one."""
        result = EvalResult("ok")
        interrupt: BaseException | None = None
        before = _workspace.snapshot(self.ns)
        started = time.perf_counter()
        main = threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGURG")
        with _Installed(), _ipython_builtins():
            token = _current.set(self)
            _running.append(self)
            handler = signal.signal(signal.SIGURG, _on_stop) if main else None
            try:
                self._run(timeout)
            except BaseException as error:  # SystemExit too: agent code never ends the process
                result.status = self._failed(error)
                result.error = error
                own = self._why and isinstance(error, _Stop) and not self.outside
                if isinstance(error, KeyboardInterrupt) and not own:
                    interrupt = error  # pressed by the person, or an outer evaluation was stopped
            finally:
                self.finished = True
                self._end()
                if self._child is not None:
                    self._child.close()
                _current.reset(token)
                _running.remove(self)
                if main:
                    signal.signal(signal.SIGURG, handler or signal.SIG_DFL)
        result.elapsed = time.perf_counter() - started
        result.output = "".join(self.text)
        result.outputs = [o | {"text": "".join(o["text"])} if "text" in o else o for o in self.outputs]
        result.images = _images(result.outputs)
        result.n_done, result.n_total = self.done, self.total
        if result.status == "ok":
            result.value = self.value
        self.value = None
        if self.total:
            result.changes = changes = _workspace.diff(before, _workspace.snapshot(self.ns))
            _workspace.add_assigned(changes, before, self.body[: self.done + 1])
            kinds = {name: _workspace.kind_of(self.ns.get(name)) for name in changes.added[:12]}
            changes.kinds = {name: kind for name, kind in kinds.items() if kind}
        return result, interrupt

    def _run(self, timeout: float | None) -> None:
        units, quiet = self._compile()
        self.figures = _Figures(self)
        self.ns.pop("__warningregistry__", None)  # else a warning shows in the first call only
        awaits = any(u.co_flags & inspect.CO_COROUTINE for u in units)
        kept = _kept_loop() if awaits and self.loop is None else None  # made before a stop can arrive
        # A raw thread in an empty context: it is not the agent's, and starting it does not wait.
        contextvars.Context().run(_thread.start_new_thread, self._watch, (timeout,))
        try:
            self.open = True
            _drive(self, self._statements(units, quiet), awaits, kept)
            if self._leaving:
                raise self._leaving
        finally:
            try:
                self.open = True
                self.figures.collect()
                self._child_output()
            finally:
                self.open = False

    def _compile(self) -> tuple[list[CodeType], bool]:
        """The statements, all compiled before the first one runs, and whether the last value stays hidden."""
        self.code = _ipython_syntax(self.code).replace("\r\n", "\n").replace("\r", "\n")
        self.lines = list(io.StringIO(self.code))
        # The size and no time: linecache never drops the lines as stale.
        cast(dict[str, Any], linecache.cache)[self.name] = (len(self.code), None, self.lines, self.name)
        flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
        body = cast(ast.Module, compile(self.code, self.name, "exec", ast.PyCF_ONLY_AST, dont_inherit=True)).body
        units: list[CodeType] = []
        for node in body:
            if isinstance(node, ast.Expr):  # compiled as an expression, so that a lone string is no __doc__
                units.append(compile(ast.Expression(node.value), self.name, "eval", flags, dont_inherit=True))
            else:
                units.append(compile(ast.Module([node], []), self.name, "exec", flags, dont_inherit=True))
            flags |= units[-1].co_flags & _FUTURE
        self.body, self.total = body, len(units)
        if not body or not isinstance(body[-1], ast.Expr):
            return units, True
        end = body[-1]
        rest = self.lines[cast(int, end.end_lineno) - 1].encode()[end.end_col_offset :]
        return units, rest.lstrip().startswith(b";")

    async def _statements(self, units: list[CodeType], quiet: bool) -> None:
        value = None
        try:
            for unit in units:
                if self.cancel and self.cancel.is_set():
                    self._why = self._why or "interrupt"
                if self.pressed:  # before the code began: now a front end can ask what the person wants
                    self.pressed = False
                    if hasattr(signal, "pthread_kill"):  # the main thread may be waiting for this one
                        signal.pthread_kill(cast(int, threading.main_thread().ident), signal.SIGINT)
                    else:
                        signal.raise_signal(signal.SIGINT)
                if self._why:  # stopped before it began, or the last statement swallowed the stop
                    raise _Stop
                value = eval(unit, self.ns)
                if unit.co_flags & inspect.CO_COROUTINE:
                    value = await value
                self.done += 1
                self._child_output()
            if value is not None and not quiet:
                self.show(value, "execute_result")
            self.value = value
        except StopIteration as error:  # a coroutine cannot raise it
            self._leaving = error
        finally:
            value = None
            self._end()

    # ------------------------------------------------------------ output

    def write(self, name: str, text: str) -> None:
        """Printed text. After the limit the rest is dropped."""
        room = OUTPUT_LIMIT - self._size
        self._size += len(text)
        if self.finished or room < 0:
            return
        if len(text) > room:
            text = f"{text[:room]}\n[Output over {OUTPUT_LIMIT:,} characters is not kept.]\n"
            self._size = OUTPUT_LIMIT + 1
        last = self.outputs[-1] if self.outputs else {}
        if last.get("name") != name:
            last = {"output_type": "stream", "name": name, "text": []}
            self.outputs.append(last)
        last["text"].append(text)
        self._tell(text)

    def show(self, value: Any, kind: str = "display_data") -> None:
        self.add(kind, _mimebundle(value))
        self.figures.shown.add(id(value))

    def add(self, kind: str, data: Mapping[str, Any], metadata: Mapping[str, Any] | None = None) -> None:
        output: dict[str, Any] = {"output_type": kind, "data": data, "metadata": dict(metadata or {})}
        if kind == "execute_result":
            output["execution_count"] = None
        self.outputs.append(output)
        self._tell(self._break() + _cut(str(data.get("text/plain", ""))) + "\n")

    def _break(self) -> str:
        """A line end when the text before does not have one."""
        last = next((t for t in reversed(self.text) if t), "\n")
        return "" if last.endswith("\n") else "\n"

    def _tell(self, text: str) -> None:
        self.text.append(text)
        if self.on_output:
            token = _current.set(None)
            try:
                self.on_output(text)
            except Exception:  # a front end that fails must not fail the agent's code
                self.on_output = None
            finally:
                _current.reset(token)

    def child_file(self) -> IO[bytes]:
        """Where child processes write that would otherwise write to the person's terminal."""
        if self._child is None:
            self._child = tempfile.TemporaryFile("a+b", 0)  # noqa: SIM115
        return self._child

    def _child_output(self) -> None:
        if self._child is not None and self._size <= OUTPUT_LIMIT:
            most = 4 * OUTPUT_LIMIT + 4  # enough to fill the limit with any characters
            if hasattr(os, "pread"):  # the position belongs to the children too, and moves when one writes
                data = os.pread(self._child.fileno(), most, self._read)
            else:
                self._child.seek(self._read)
                data = self._child.read(most)
            if data:
                self._read += len(data)
                self.write("stdout", data.decode(errors="replace"))

    def _failed(self, error: BaseException) -> Any:
        """Show an error, and return the status it means."""
        tb = error.__traceback__
        while tb and not tb.tb_frame.f_code.co_filename.startswith(CODE_PREFIX):
            tb = tb.tb_next
        error.__traceback__ = tb
        for each in _chain(error):  # called in an `except` block, the exception handled there is the context of ours
            if each.__context__ is self._handled:
                each.__context__ = None
        try:
            if self._why or isinstance(error, Cancelled | KeyboardInterrupt):
                return self._why or "interrupt"
            self._show_error(error)
        finally:
            for each in _chain(error):  # else the result keeps the variables of the functions alive
                traceback.clear_frames(each.__traceback__)
        if isinstance(error, Denied) or (isinstance(error, BaseExceptionGroup) and error.subgroup(Denied)):
            return "blocked"
        return "error" if self.body else "syntax"

    def _show_error(self, error: BaseException) -> None:
        with contextlib.suppress(Exception):
            if not self.body and isinstance(error, SyntaxError) and (error.text or "").lstrip()[:1] in ("!", "%"):
                error.add_note("Lines with ! and % need IPython. Run programs with peter.sh().")
            if isinstance(error, RuntimeError) and "different" in str(error) and "loop" in str(error):
                error.add_note(
                    "The object belongs to the caller's event loop. Only a call made with "
                    "`await peter.aio(...)` can await it."
                )
        lines = _traceback(error)
        output = {"output_type": "error", "ename": type(error).__name__, "evalue": _message(error), "traceback": lines}
        self.outputs.append(output)
        self._tell(self._break() + "".join(lines))

    # ------------------------------------------------------------ stopping

    def stop(self, why: str) -> None:
        """Stop the code from another thread. Sent at most once a second, so that a stop does not stop the cleanup."""
        with self._lock:
            now = time.monotonic()
            if self._over.is_set() or now - self._sent < _AGAIN * 0.9:
                return
            self._why = self._why or why
            if not self.open or _importing(sys._current_frames().get(self.thread)):
                return  # the watcher tries again
            self._sent = now
            if self._future:
                self._future.cancel()
            elif self.thread == threading.main_thread().ident and hasattr(signal, "pthread_kill"):
                signal.pthread_kill(self.thread, signal.SIGURG)  # also ends a blocking system call
            else:
                _raise_in(self.thread, _Stop)
                if self.loop:
                    self.loop.call_soon_threadsafe(int)  # wakes a loop that waits

    def _end(self) -> None:
        """The code ended: from here on stop() does nothing."""
        self.open = False  # first: an error raised inside the event below would leave its lock taken
        with self._lock:
            if threading.get_ident() == self.thread:
                _raise_in(self.thread, None)
            self._over.set()

    def _watch(self, timeout: float | None) -> None:
        end = float("inf") if timeout is None else time.monotonic() + timeout
        step = _POLL if self.cancel else 1.0
        while not self._over.wait(_POLL if self._why else min(step, max(0.0, end - time.monotonic()))):
            if self._why or (self.cancel and self.cancel.is_set()):
                self.stop("interrupt")
            elif time.monotonic() >= end:
                self.stop("timeout")

    @property
    def stopping(self) -> bool:
        return self._why is not None and self.open and not self._over.is_set()


def _raise_in(thread: int, error: type[BaseException] | None) -> None:
    """Raise an error in a thread at its next step of Python code, or with None take back one that is waiting."""
    what = None if error is None else ctypes.py_object(error)
    ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread), what)


def _on_stop(signum: int, frame: Any) -> None:
    here = [run for run in _running if run.thread == threading.main_thread().ident]
    if any(run.stopping for run in here):  # else the code ended meanwhile
        if here[-1].open and not _importing(frame):
            raise _Stop
        for run in here:
            run._sent = float("-inf")  # the watcher tries again


def _importing(frame: Any) -> bool:
    """The import system is at work itself. Interrupted there, it can keep a lock, and then every import hangs."""
    return frame is not None and frame.f_code.co_filename == "<frozen importlib._bootstrap>"


def _active() -> _Evaluation | None:
    """The evaluation this thread or task belongs to: for one kept from an earlier call, that of the call now."""
    run = _current.get()
    if run is None or not run.finished:
        return run
    return next((r for r in reversed(_running) if r.ns is run.ns), None)


# ---------------------------------------------------------------- errors


def _chain(error: BaseException) -> Iterator[BaseException]:
    """An error with its causes, its contexts and the members of groups."""
    seen: set[int] = set()
    todo: list[BaseException | None] = [error]
    while todo:
        each = todo.pop()
        if each is not None and id(each) not in seen:
            seen.add(id(each))
            yield each
            todo += [each.__cause__, each.__context__, *getattr(each, "exceptions", ())]


def _traceback(error: BaseException) -> list[str]:
    """The traceback as Python prints it, without pyptr's own frames."""
    from ._gate import trusted

    with trusted():  # it reads the source of each frame
        whole = traceback.TracebackException.from_exception(error)
        todo: list[Any] = [whole]
        while todo:
            each = todo.pop()
            if each is not None:
                each.stack[:] = [frame for frame in each.stack if not frame.filename.startswith(_PACKAGE)]
                todo += [each.__cause__, each.__context__, *(each.exceptions or ())]
        return [_cut(line) for line in whole.format()]


def _message(error: BaseException) -> str:
    try:
        return _cut(str(error))
    except Exception:
        return "<the error has no readable message>"


# ---------------------------------------------------------------- what a value shows

_GAP = "\0..."
_short = reprlib.Repr()
_short.fillvalue, _short.maxlevel = _GAP, 20
for _name in ("list", "tuple", "dict", "set", "frozenset", "deque", "array"):
    setattr(_short, "max" + _name, 1000)
_short.maxstring = _short.maxlong = _short.maxother = VALUE_LIMIT


def _cut(text: str) -> str:
    """Bounded text that can be encoded."""
    text = text if len(text) <= VALUE_LIMIT else text[:VALUE_LIMIT] + " ..."
    return text if text.isascii() else text.encode("utf-8", "backslashreplace").decode()


def _repr(value: Any) -> str:
    """repr(value), but only the start of a list of ten million."""
    if type(value) in (list, tuple, dict, set, frozenset, str, bytes):
        short = _short.repr(value)
        if _GAP in short:
            return _cut(short.replace(_GAP, "..."))
    return _cut(repr(value))


_RICH = {
    "_repr_html_": "text/html",
    "_repr_markdown_": "text/markdown",
    "_repr_latex_": "text/latex",
    "_repr_svg_": "image/svg+xml",
    "_repr_png_": "image/png",
    "_repr_jpeg_": "image/jpeg",
}


def _mimebundle(value: Any) -> dict[str, Any]:
    """{"text/plain": ..., "text/html": ...}, from the methods Jupyter uses."""
    if isinstance(value, Image):  # of a tool: its repr would be all of its bytes
        return _bounded({"text/plain": f"<Image {value.media_type}>", value.media_type: value.data})
    data: dict[str, Any] = {"text/plain": _repr(value)}
    cls = type(value)  # looked up on the class: some objects answer to any attribute
    if hasattr(cls, "_repr_mimebundle_"):
        with contextlib.suppress(Exception):  # as in Jupyter, a rich form that fails is left out
            more = value._repr_mimebundle_()
            data |= {k: v for k, v in (more[0] if isinstance(more, tuple) else more).items() if v is not None}
    for method, mime in _RICH.items():
        if mime not in data and hasattr(cls, method):
            with contextlib.suppress(Exception):
                part = getattr(value, method)()
                data[mime] = part[0] if isinstance(part, tuple) else part
    if (module := sys.modules.get("matplotlib.figure")) and isinstance(value, module.Figure):
        data["image/png"] = _png(value)
    return _bounded(data)


def _bounded(data: Mapping[str, Any]) -> dict[str, Any]:
    """The parts of a MIME bundle that can be stored in a notebook."""
    kept: dict[str, Any] = {}
    for mime, part in data.items():
        if isinstance(part, bytes):
            part = base64.b64encode(part).decode()
        with contextlib.suppress(TypeError, ValueError):  # not JSON
            if part is not None and len(part if isinstance(part, str) else json.dumps(part)) <= RICH_LIMIT:
                kept[str(mime)] = part
    return kept


def _images(outputs: list[dict[str, Any]]) -> list[Image]:
    images = []
    for data in (o["data"] for o in outputs if "data" in o):
        for mime in ("image/png", "image/jpeg"):
            if isinstance(data.get(mime), str):
                with contextlib.suppress(ValueError):
                    images.append(Image(base64.b64decode(data[mime]), mime))
                break
    return images


def _png(figure: Any) -> bytes:
    from . import _config
    from ._gate import trusted

    with trusted():
        side = _config.get("result.image_side")
    file = io.BytesIO()
    dpi = min(figure.dpi, side / (max(figure.get_size_inches()) + 0.2))  # the margin "tight" adds
    figure.savefig(file, format="png", dpi=dpi, bbox_inches="tight")
    figure.stale = False  # savefig leaves it True; from here on True means changed since it was shown
    return file.getvalue()


# ---------------------------------------------------------------- streams


class _Stream:
    """Stands for the stream of the current evaluation, or else for the person's own."""

    def __init__(self, name: str, real: Any) -> None:
        self.__dict__.update(_name=name, _real=real._real if isinstance(real, _Stream) else real)

    def _target(self) -> Any:
        run = _active()
        return self._real if run is None else run.streams[self._name]

    def __getattr__(self, attribute: str) -> Any:
        return getattr(self._target(), attribute)

    def __setattr__(self, attribute: str, value: Any) -> None:
        setattr(self._target(), attribute, value)  # IPython replaces sys.stdout.write while a cell runs

    def __iter__(self) -> Iterator[str]:
        return iter(self._target())


def _real(name: str) -> Any:
    stream = getattr(sys, name)
    return stream._real if isinstance(stream, _Stream) else stream


class _Raw(io.RawIOBase):
    def __init__(self, run: _Evaluation, name: str) -> None:
        self._to = functools.partial(run.write, name)

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        self._to(bytes(data).decode("utf-8", "replace"))
        return len(data)


def _sink(run: _Evaluation, name: str) -> TextIO:
    raw = cast(Any, _Raw(run, name))
    return io.TextIOWrapper(raw, "utf-8", "backslashreplace", newline="", write_through=True)


class _NoInput(io.TextIOBase):
    def readline(self, size: int = -1) -> str:  # type: ignore[override]
        raise EOFError("Agent code cannot read the keyboard. Ask the person instead.")

    read = __next__ = readline  # type: ignore[assignment]

    def close(self) -> None:
        """quit() closes standard input before it raises."""


# ---------------------------------------------------------------- patches

_patches: dict[tuple[Any, str], tuple[Any, Any, bool]] = {}  # the old value, the new one, and whether it was its own
_installs = 0
_patch_lock = threading.RLock()


class _Installed:
    """The patches are in place inside the block. Counted: the last evaluation takes them back."""

    def __enter__(self) -> None:
        global _installs
        with _patch_lock:
            _installs += 1
            for name in ("stdout", "stderr", "stdin"):
                _patch(sys, name, functools.partial(_Stream, name))
            _patch(sys, "breakpointhook", _refused("open a debugger"))
            _patch(builtins, "input", _input)  # a kernel's input() would ask in the notebook
            _patch(threading.Thread, "start", _start)
            _patch(subprocess.Popen, "__init__", _popen)
            _patch(os, "system", _system)
            _patch(logging.StreamHandler, "emit", _emit)
            if shell := _shell():
                _patch(shell.display_pub, "publish", _publish)
                _patch(shell, "ask_exit", _refused("end the session"))  # quit() in IPython
                _patch(shell, "system", functools.partial(_shell_system, shell))
            if _finder not in sys.meta_path:
                sys.meta_path.insert(0, _finder)
            for name, route in _ROUTES.items():
                if (module := sys.modules.get(name)) and not getattr(module.__spec__, "_initializing", False):
                    route(module)

    def __exit__(self, *exc: object) -> None:
        global _installs
        with _patch_lock:
            _installs -= 1
            if _installs == 0:
                if _finder in sys.meta_path:
                    sys.meta_path.remove(_finder)
                for (owner, name), (old, new, own) in _patches.items():
                    if getattr(owner, name) is not new:  # someone else replaced it since
                        continue
                    if own:
                        setattr(owner, name, old)
                    else:
                        delattr(owner, name)
                _patches.clear()


def _patch(owner: Any, name: str, wrap: Callable[[Any], Any]) -> None:
    if not hasattr(owner, name):  # another version of the package
        return
    old = getattr(owner, name)
    if (owner, name) not in _patches or _patches[owner, name][1] is not old:
        new = wrap(old)
        _patches[owner, name] = old, new, name in vars(owner)
        setattr(owner, name, new)


def _refused(what: str) -> Callable[[Any], Any]:
    def wrap(original: Any) -> Any:
        def refuse(*args: Any, **kwargs: Any) -> Any:
            if _active():
                raise RuntimeError(f"Agent code cannot {what}.")
            return original(*args, **kwargs)

        return refuse

    return wrap


def _input(original: Any) -> Any:
    def ask(*args: Any) -> str:
        run = _active()
        return original(*args) if run is None else run.streams["stdin"].readline()

    return ask


def _start(original: Any) -> Any:
    def start(self: threading.Thread) -> None:
        """A thread started by agent code belongs to the same evaluation, and stays agent code for the gate."""
        if _active():
            context = contextvars.copy_context()
            for name in ("run", "_invoke_excepthook"):  # the second prints the error that ends the thread
                if hasattr(self, name):
                    setattr(self, name, functools.partial(context.run, getattr(self, name)))
        original(self)

    return start


def _popen(original: Any) -> Any:
    def __init__(self: Any, *args: Any, **kwargs: Any) -> None:
        """A child process of agent code writes to the evaluation, not to the terminal, and cannot read the keyboard."""
        if run := _active():
            call = inspect.signature(original).bind(self, *args, **kwargs)
            call.apply_defaults()
            for name in ("stdin", "stdout", "stderr"):
                if call.arguments[name] is None or isinstance(call.arguments[name], _Stream):
                    call.arguments[name] = subprocess.DEVNULL if name == "stdin" else run.child_file()
            args, kwargs = call.args[1:], call.kwargs
        original(self, *args, **kwargs)

    return __init__


def _system(original: Any) -> Any:
    def system(command: Any) -> int:
        if _active() is None:
            return original(command)
        code = subprocess.call(command, shell=True)
        return code if os.name == "nt" else -code if code < 0 else code << 8

    return system


def _emit(original: Any) -> Any:
    def emit(self: Any, record: logging.LogRecord) -> None:
        """A log handler made before the call holds the person's stream."""
        run = _active()
        if run is None or (self.stream is not _real("stdout") and self.stream is not _real("stderr")):
            original(self, record)
            return
        try:
            run.write("stderr", self.format(record) + self.terminator)
        except Exception:
            self.handleError(record)

    return emit


# ---------------------------------------------------------------- matplotlib


class _Tables:
    """pyplot's table of open figures. Each evaluation has its own: agent code cannot draw into, or close, the
    figures of the person or of another agent."""

    def __init__(self, user: Any) -> None:
        self._user = user

    def _table(self) -> Any:
        run = _active()
        return self._user if run is None else run.figures.table

    def __getattr__(self, name: str) -> Any:
        return getattr(self._table(), name)


for _name in ("__setitem__", "__getitem__", "__contains__", "__iter__", "__len__"):
    setattr(_Tables, _name, lambda self, *args, _name=_name: getattr(self._table(), _name)(*args))


class _Finder:
    """Routes matplotlib at the end of its import, which may happen inside `df.plot()`."""

    def find_spec(self, name: str, path: Any = None, target: Any = None) -> Any:
        if name not in _ROUTES:
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is None or spec.loader is None:
            return None
        load = spec.loader.exec_module

        def exec_module(module: ModuleType) -> None:
            load(module)
            with _patch_lock:
                if _installs:
                    _ROUTES[name](module)

        spec.loader.exec_module = exec_module  # type: ignore[method-assign]
        return spec


_finder = _Finder()


def _route_pyplot(pyplot: Any) -> None:
    """Figures of agent code are drawn by Agg, whatever the person's backend is: no window opens."""
    from matplotlib.backend_bases import _Backend
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    class Backend(_Backend):
        FigureCanvas = FigureCanvasAgg

        @classmethod
        def show(cls, *args: Any, **kwargs: Any) -> None:
            if run := _active():
                run.figures.collect()

    _patch(pyplot._pylab_helpers.Gcf, "figs", _Tables)
    _patch(pyplot, "_get_backend_mod", lambda users: lambda: users() if _active() is None else Backend)
    _patch(pyplot, "switch_backend", _switch)


def _switch(original: Any) -> Any:
    """`matplotlib.use("Agg")`, which agent code often starts with, would close the person's windows for good."""

    def switch(*args: Any, **kwargs: Any) -> None:
        if _active() is None:
            original(*args, **kwargs)
        elif not any(isinstance(x, str) for x in (*args, *kwargs.values())):
            from ._gate import trusted

            with trusted():
                contextvars.Context().run(original, *args)  # matplotlib finds out which backend the person has

    return switch


_ROUTES: dict[str, Callable[[Any], None]] = {
    "matplotlib": lambda module: _patch(module, "use", _switch),
    "matplotlib.pyplot": _route_pyplot,
}


class _Figures:
    """The open figures of an evaluation."""

    def __init__(self, run: _Evaluation) -> None:
        self.run = run
        self.table: Any = OrderedDict()
        self.shown: set[int] = set()
        self.drawn = 0

    def collect(self) -> None:
        """Show the open figures and close them, as Jupyter does."""
        while self.table:
            figure = self.table.popitem(last=False)[1].canvas.figure
            if figure.stale or id(figure) not in self.shown:
                self.drawn += 1
                if self.drawn <= FIGURE_LIMIT:
                    self.run.show(figure)
                elif self.drawn == FIGURE_LIMIT + 1:
                    self.run.write("stderr", f"[Figures after the first {FIGURE_LIMIT} are not shown.]\n")


# ---------------------------------------------------------------- IPython


def _shell() -> Any:
    """The running IPython shell, if there is one."""
    get = getattr(sys.modules.get("IPython"), "get_ipython", None)
    return get() if get else None


def _ipython_builtins() -> Any:
    shell = _shell()
    return shell.builtin_trap if shell else contextlib.nullcontext()


def _ipython_syntax(code: str) -> str:
    shell = _shell()
    return shell.transform_cell(code) if shell else code


def _shell_system(shell: Any, original: Any) -> Any:
    def system(command: str) -> None:
        """!command. IPython would fork a terminal, where neither the gate nor the capture sees it."""
        if _active() is None:
            original(command)
        else:
            shell.user_ns["_exit_code"] = subprocess.call(shell.var_expand(command, depth=1), shell=True)

    return system


def _publish(original: Any) -> Any:
    def publish(data: Any, metadata: Any = None, **kwargs: Any) -> None:
        if run := _active():
            run.add("display_data", _bounded(data), metadata)
        else:
            original(data, metadata, **kwargs)

    return publish


# ---------------------------------------------------------------- await

_loops = threading.local()


class _Loop:
    """The event loop of a thread for agent code. It is kept: a client opened in one call works in the next."""

    def __init__(self) -> None:
        import asyncio

        self.loop = asyncio.new_event_loop()

    def __del__(self) -> None:
        self.loop.close()  # when the thread ends


def _kept_loop() -> Any:
    """The first loop of this thread that is free: agent code that awaits may start a sub-agent that awaits."""
    kept = _loops.__dict__.setdefault("kept", [])
    if all(each.loop.is_running() for each in kept):
        kept.append(_Loop())
    return next(each.loop for each in kept if not each.loop.is_running())


def _drive(run: _Evaluation, coroutine: Any, awaits: bool, kept: Any) -> None:
    """Run the statements to their end: directly, or in an event loop when they await."""
    if not awaits:
        with contextlib.suppress(StopIteration):
            coroutine.send(None)
        return
    import asyncio

    if kept is None:
        run._future = asyncio.run_coroutine_threadsafe(coroutine, run.loop)
        try:
            run._future.result()
        finally:
            run._over.wait(_AGAIN)  # a cancelled future is done before the code is
        return
    run.loop = kept
    if asyncio._get_running_loop() is None:
        _spin(run, coroutine)
        return
    # This thread already turns a loop, as in Jupyter, and loops do not nest. Another thread turns ours meanwhile.
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(contextvars.copy_context().run, _spin, run, coroutine)
        try:
            future.result()
        except KeyboardInterrupt:
            if not future.done():  # it reached this thread, not the one that runs the code
                run.outside = run._why is None
                run.stop("interrupt")
                future.exception()
            raise


def _spin(run: _Evaluation, coroutine: Any) -> None:
    import asyncio

    run.thread = threading.get_ident()
    task = run.loop.create_task(coroutine)
    try:
        run.loop.run_until_complete(task)
    except BaseException:
        task.cancel()  # it may have been interrupted while waiting
        run.loop.run_until_complete(asyncio.gather(task, return_exceptions=True))  # else asyncio logs its error
        raise
