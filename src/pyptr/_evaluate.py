"""Run agent code in a live namespace, one statement at a time, and keep what it shows.

While code runs, a few names of the process are replaced: `sys.stdout`, `sys.stderr`, `sys.stdin`, `input`,
`Thread.start`, `Popen.__init__`, `os.system`, the reads of `os.environ`, log handlers, pyplot's table of figures and
IPython's display. Each replacement acts only in the context of an evaluation, so the person and other threads notice
nothing, and all of them are taken back when the last evaluation ends.

Not captured, but shown in the person's terminal: what C code prints, `os.write(1, ...)`, `sys.__stdout__`,
`multiprocessing` children and threads started with the raw `_thread` module.
"""

from __future__ import annotations
import __future__

import _imp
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
import operator
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from types import CodeType, ModuleType
from typing import IO, Any, TextIO, cast

from . import _gate, _lane, _workspace
from ._config import AGENT_ENV
from ._describe import InOrder, fields_of
from ._errors import Cancelled, Denied
from ._lane import CODE_PREFIX
from ._types import EvalResult, Image

OUTPUT_LIMIT = 1_000_000  # characters printed that are kept per call
VALUE_LIMIT = 100_000  # characters of one value or error message
RICH_LIMIT = 10_000_000  # characters of one HTML, image or other rich form; a longer one is left out
FIGURE_LIMIT = 50  # figures drawn per call
_POLL = 0.05  # seconds between two looks at the cancel event, and between two tries to stop
_AGAIN = 1.0  # seconds after which a stop that the code swallowed is sent again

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
    prefix: str = CODE_PREFIX,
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
        prefix: The start of the file name that the code gets, by which pyptr knows who wrote it.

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
    run = _Evaluation(code, ns, cancel, on_output, loop, prefix)
    with _CtrlC(run) as held:
        try:
            result, interrupt = run.run(timeout)
        finally:
            run.on_output = None  # it holds the session, and `run` holds itself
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
        if not self.run.open and not (self.run.telling and self.run.pressed):  # a second one ends a slow on_output
            self.run.pressed = True
            return
        self.run.pressed = False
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

    def __init__(
        self,
        code: str,
        ns: dict[str, Any],
        cancel: threading.Event | None,
        on_output: Callable[[str], None] | None,
        loop: Any,
        prefix: str,
    ) -> None:
        self.name = f"{prefix}{next(_numbers)}>"  # the file name of the code
        self.code, self.ns, self.cancel, self.on_output, self.loop = code, ns, cancel, on_output, loop
        self.body: list[ast.stmt] = []
        self.done = 0  # statements
        self.value: Any = None
        self.outputs: list[dict[str, Any]] = []
        self.text: list[str] = []  # the same as plain text
        self.open = False  # agent code runs, so a stop or Ctrl-C may raise
        self.telling = False  # on_output is at work, and it is not open for that long
        self.pressed = False  # Ctrl-C came while it was not open
        self.outside = False  # the stop was meant for an outer evaluation
        self.finished = False  # from then on what its threads print goes to the person
        self.own: dict[str, Any] = {  # what the code gets in place of the person's
            "stdin": _NoInput(),
            "stdout": _sink(self, "stdout"),
            "stderr": _sink(self, "stderr"),
            "figures": OrderedDict(),
        }
        self.shown: set[int] = set()  # the ids of values
        self.named: dict[Any, tuple[dict[str, Any], int]] = {}  # by display_id: the output, its place in `text`
        self.drawn = 0  # figures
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
        shell = _workspace.shell()
        with _Installed(), shell.builtin_trap if shell else contextlib.nullcontext():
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
        result.outputs = [o | {"text": "".join(o["text"])} if "text" in o else o for o in self.outputs]
        result.images = self._images(result.outputs)
        result.output = "".join(self.text)
        result.n_done, result.n_total = self.done, len(self.body)
        if result.status == "ok":
            result.value = self.value
        self.value = None
        if self.body:
            result.changes = changes = _workspace.diff(before, _workspace.snapshot(self.ns))
            _workspace.add_assigned(changes, before, self.body[: self.done + 1])
            kinds = {name: _workspace.kind_of(self.ns.get(name)) for name in changes.added[:12]}
            changes.kinds = {name: kind for name, kind in kinds.items() if kind}
        return result, interrupt

    def _run(self, timeout: float | None) -> None:
        units, quiet = self._compile()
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
                if not self._why:  # what is left after an error
                    self.collect_figures()
                self._child_output()
            finally:
                self.open = False

    def _compile(self) -> tuple[list[CodeType], bool]:
        """The statements, all compiled before the first one runs, and whether the last value stays hidden."""
        shell, name = _workspace.shell(), self.name
        code = shell.transform_cell(self.code) if shell else self.code
        code = code.replace("\r\n", "\n").replace("\r", "\n")
        lines = list(io.StringIO(code))
        # The size and no time: linecache never drops the lines as stale.
        cast(dict[str, Any], linecache.cache)[name] = (len(code), None, lines, name)
        flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
        body = cast(ast.Module, compile(code, name, "exec", ast.PyCF_ONLY_AST, dont_inherit=True)).body
        units: list[CodeType] = []
        for node in body:
            tree: ast.Module | ast.Expression = ast.Module([node], [])
            if isinstance(node, ast.Expr):  # compiled as an expression, so that a lone string is no __doc__
                tree = ast.Expression(node.value)
            kind = "exec" if isinstance(tree, ast.Module) else "eval"
            # optimize=0: the agent's `assert` also runs under python -O
            units.append(compile(tree, name, kind, flags, dont_inherit=True, optimize=0))
            flags |= units[-1].co_flags & _FUTURE
        self.body = body
        if not body or not isinstance(body[-1], ast.Expr):
            return units, True
        end = body[-1]
        rest = lines[cast(int, end.end_lineno) - 1].encode()[end.end_col_offset :]
        return units, rest.lstrip().startswith(b";")

    async def _statements(self, units: list[CodeType], quiet: bool) -> None:
        value = None
        try:
            for unit in units:
                if self.cancel and self.cancel.is_set():
                    self._why = self._why or "interrupt"
                self._press_again()  # it came before the code began: now a front end can ask what the person wants
                if self._why:  # stopped before it began, or the last statement swallowed the stop
                    raise _Stop
                value = eval(unit, self.ns)
                if unit.co_flags & inspect.CO_COROUTINE:
                    value = await value
                self.done += 1
                self._child_output()
            if value is not None and not quiet:
                self.show(value, "execute_result")
            self.collect_figures()  # here, as a stop can still end it
            self.value = value
        except StopIteration as error:  # a coroutine cannot raise it
            self._leaving = error
        finally:
            value = None
            self._end()

    # ------------------------------------------------------------ output

    def write(self, name: str, text: str) -> None:
        """Printed text, after what child processes wrote before it."""
        self._catch_up()
        self._keep(name, text)

    def _keep(self, name: str, text: str) -> None:
        """After the limit the rest is dropped."""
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
        self.shown.add(id(value))
        # the pictures in what an MCP tool gave: a list of them, or beside its text or its values
        beside = value
        if isinstance(value, str | dict):  # getattr() would ask a dict that gives its items as attributes
            beside = (fields_of(value) or {}).get("images")
        if type(beside) is list and all(isinstance(each, Image) for each in beside[:FIGURE_LIMIT]):
            for image in beside[:FIGURE_LIMIT]:
                self.add("display_data", _mimebundle(image))

    def collect_figures(self) -> None:
        """Show the open figures and close them, as Jupyter does."""
        while self.own["figures"]:
            figure = self.own["figures"].popitem(last=False)[1].canvas.figure
            if figure.stale or id(figure) not in self.shown:
                self.drawn += 1
                if self.drawn <= FIGURE_LIMIT:
                    self.show(figure)
                elif self.drawn == FIGURE_LIMIT + 1:
                    self.write("stderr", f"[Figures after the first {FIGURE_LIMIT} are not shown.]\n")

    def add(
        self,
        kind: str,
        data: Mapping[str, Any],
        metadata: Mapping[str, Any] | None = None,
        *,
        name: Any = None,
        update: bool = False,
    ) -> None:
        """A displayed value. An update takes the place of what was displayed under its name."""
        output: dict[str, Any] = {"output_type": kind, "data": data, "metadata": dict(metadata or {})}
        if kind == "execute_result":
            output["execution_count"] = None
        text = _cut(str(data.get("text/plain", ""))) + "\n"
        if update and name in self.named:
            earlier, place = self.named[name]
            earlier.update(output)
            self._tell(text, place)
            return
        self._catch_up()
        self.outputs.append(output)
        place = self._tell_apart(text)
        if name is not None:
            self.named[name] = output, place

    def _tell_apart(self, text: str) -> int:
        """Text that starts on a line of its own, and its place in `self.text`."""
        if not next((t for t in reversed(self.text) if t), "\n").endswith("\n"):
            self._tell("\n")
        self._tell(text)
        return len(self.text) - 1

    def _tell(self, text: str, place: int | None = None) -> None:
        if place is None:
            self.text.append(text)
        else:
            self.text[place] = text
        if not self.on_output:
            return
        here = [run for run in _running if run.open and run.thread == threading.get_ident()]
        token = _current.set(None)  # as `aside` does, but for each print() that costs too much
        try:
            self.telling = self in here
            for run in here:
                run.open = False  # a stop waits: it must not end the front end's own work half-way
            self.on_output(text)
        except Exception:  # a front end that fails must not fail the agent's code
            self.on_output = None
        finally:
            _current.reset(token)
            self.telling = False
            for run in here:
                run.open = True
        if self in here:  # the watcher may never find code open that prints in a loop
            self._press_again()
            now = time.monotonic()
            if due := [run for run in here if run._why and now - run._sent >= _AGAIN * 0.9]:
                for run in due:
                    run._sent = now
                raise _Stop

    def _press_again(self) -> None:
        """Send a Ctrl-C that had to wait."""
        if self.pressed:
            self.pressed = False
            if hasattr(signal, "pthread_kill"):  # the main thread may be waiting for this one
                signal.pthread_kill(cast(int, threading.main_thread().ident), signal.SIGINT)
            else:
                signal.raise_signal(signal.SIGINT)

    def _images(self, outputs: list[dict[str, Any]]) -> list[Image]:
        """The images for the model, as providers accept them."""
        images = []
        for data in (o["data"] for o in outputs if "data" in o):
            kinds = (m for m in ("image/png", "image/jpeg", *data) if m.lower().startswith("image/"))
            mime = next((m for m in kinds if isinstance(data.get(m), str)), "")
            if not mime:
                continue
            from ._tools import files

            try:
                image = files.accepted_image(Image(base64.b64decode(data[mime]), mime))
            except ValueError:  # an SVG is text
                image = None
            if isinstance(image, Image):
                images.append(image)
            else:
                self._tell_apart(
                    f"[Image left out ({mime}): it is damaged, of a kind that models do not take, or too large and "
                    "could not be made smaller, which needs Pillow.]\n"
                )
        return images

    def child_file(self) -> IO[bytes]:
        """Where child processes write that would otherwise write to the person's terminal."""
        if self._child is None:
            self._child = tempfile.TemporaryFile("a+b", 0)  # noqa: SIM115
        return self._child

    def _catch_up(self) -> None:
        """Before other output: what child processes wrote so far. On one thread, as two would read it twice."""
        if self._child is not None and threading.get_ident() == self.thread:
            self._child_output()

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
                self._keep("stdout", data.decode(errors="replace"))

    def _failed(self, error: BaseException) -> Any:
        """Show an error, and return the status it means."""
        tb = error.__traceback__
        while tb and tb.tb_frame.f_code.co_filename != self.name:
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
            if "created in a thread" in str(error) and self.thread != threading.get_ident():  # sqlite3
                error.add_note(
                    "Code with a top-level await runs on another thread here. Use the object in a call without await."
                )
        lines = _traceback(error)
        output = {"output_type": "error", "ename": type(error).__name__, "evalue": _message(error), "traceback": lines}
        self.outputs.append(output)
        self._tell_apart("".join(lines))

    # ------------------------------------------------------------ stopping

    def stop(self, why: str) -> None:
        """Stop the code from another thread. Sent at most once a second, so that a stop does not stop the cleanup."""
        with self._lock:
            now = time.monotonic()
            if self._over.is_set() or now - self._sent < _AGAIN * 0.9:
                return
            self._why = self._why or why
            if not self.open:
                return  # the watcher tries again
            self._sent = now
            if self._future:
                self._future.cancel()
            elif self.thread == threading.main_thread().ident and hasattr(signal, "pthread_kill"):
                signal.pthread_kill(self.thread, signal.SIGURG)  # also ends a blocking system call
            elif not _stop_in(self.thread):
                self._sent = float("-inf")
            elif self.loop:
                with contextlib.suppress(RuntimeError):  # it was closed meanwhile
                    self.loop.call_soon_threadsafe(int)  # wakes a loop that waits

    def _end(self) -> None:
        """The code ended: from here on stop() does nothing."""
        self.open = False  # first: an error raised inside the event below would leave its lock taken
        with self._lock:
            if threading.get_ident() == self.thread:
                _raise_in(ctypes.c_ulong(self.thread), None)  # takes back a stop that is waiting
                if self._why:
                    with contextlib.suppress(RuntimeError):  # it is not held
                        while True:  # a stop at the start of the function that gives it back keeps this lock
                            _imp.release_lock()
            self._over.set()

    def _watch(self, timeout: float | None) -> None:
        end = float("inf") if timeout is None else time.monotonic() + timeout
        step = _POLL if self.cancel else 1.0
        while not self._over.wait(_POLL if self._why else min(step, max(0.0, end - time.monotonic()))):
            if self._why or (self.cancel and self.cancel.is_set()):
                self.stop("interrupt")
            elif time.monotonic() >= end:
                self.stop("timeout")


_raise_in = ctypes.pythonapi.PyThreadState_SetAsyncExc  # at the next step of Python code in a thread
# The file name of the import system itself. Interrupted there, it can keep a lock, and then every import hangs.
_IMPORTING = "<frozen importlib._bootstrap>"


def _stop_in(thread: int) -> bool:
    """Raise a stop in a thread, unless it is in the import system.

    The look and the stop are one call of C code, during which the thread cannot move on.
    """
    ended = [sys._getframe()]  # stands for the frame of a thread that ended, where a stop does nothing
    frames = map(dict.get, iter(sys._current_frames, None), [thread], ended)
    free = map(operator.ne, map(operator.attrgetter("f_code.co_filename"), frames), [_IMPORTING])
    return any(map(_raise_in, itertools.compress([ctypes.c_ulong(thread)], free), [ctypes.py_object(_Stop)]))


def _on_stop(signum: int, frame: Any) -> None:
    here = [run for run in _running if run.thread == threading.main_thread().ident]
    if any(run._why and not run._over.is_set() for run in here):  # else the code ended meanwhile
        if here[-1].open and frame.f_code.co_filename != _IMPORTING:
            raise _Stop
        for run in here:
            run._sent = float("-inf")  # sent again by the watcher, or after on_output


def _active() -> _Evaluation | None:
    """The evaluation this thread or task belongs to: for one kept from an earlier call, that of the call now."""
    run = _current.get()
    if run is None or not run.finished:
        return run
    return next((r for r in reversed(_running) if r.ns is run.ns), None)


# ---------------------------------------------------------------- errors


def _chain(error: Any) -> Iterator[Any]:
    """An error, or a TracebackException, with its causes, its contexts and the members of groups."""
    seen: set[int] = set()
    todo: list[Any] = [error]
    while todo:
        each = todo.pop()
        if each is not None and id(each) not in seen:
            seen.add(id(each))
            yield each
            todo += [each.__cause__, each.__context__]
            if isinstance(each, (BaseExceptionGroup, traceback.TracebackException)):  # others use the name too
                todo += each.exceptions or ()


def _traceback(error: BaseException) -> list[str]:
    """The traceback as Python prints it, without pyptr's own frames."""
    with _gate.trusted():  # it reads the source of each frame
        whole = traceback.TracebackException.from_exception(error)
        for each in _chain(whole):
            each.stack[:] = [frame for frame in each.stack if _workspace.place(frame.filename) != "pyptr"]
        return [_cut(line) for line in whole.format()]


def _message(error: BaseException) -> str:
    try:
        return _cut(str(error))
    except Exception:
        return "<the error has no readable message>"


# ---------------------------------------------------------------- what a value shows

_GAP = "\0..."
_short = InOrder()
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
    if isinstance(value, Image):  # of a tool, which may give it a wrong type
        from ._tools import files

        return _bounded({"text/plain": repr(value), files.sniff(value.data[:4096]) or value.media_type: value.data})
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
            text = part if isinstance(part, str) else json.dumps(part, allow_nan=False)
            if part is not None and len(text) <= RICH_LIMIT:
                kept[str(mime)] = part
    return kept


def _png(figure: Any) -> bytes:
    from matplotlib.transforms import Bbox

    from . import _config

    with _gate.trusted():
        side = _config.get("result.image_side")
    file = io.BytesIO()
    figure.draw_without_rendering()  # puts everything in its place; "tight" does this too, but after the dpi is chosen
    # Not what is more than the size of the figure away: a label at a wrong place would leave a line of pixels.
    box = Bbox.intersection(figure.get_tightbbox().padded(0.1), figure.bbox_inches.expanded(3, 3)) or figure.bbox_inches
    figure.savefig(file, format="png", dpi=min(figure.dpi, side / max(box.size)), bbox_inches=box)
    figure.stale = False  # savefig leaves it True; from here on True means changed since it was shown
    return file.getvalue()


# ---------------------------------------------------------------- streams


class _Routed:
    """Stands for a stream of the current evaluation, or else for the person's own.

    When a call starts inside a `redirect_stdout` of agent code, the stream is what that code (`run`) put there itself.
    """

    def __init__(self, name: str, real: Any, run: _Evaluation | None = None) -> None:
        self.__dict__.update(_name=name, _real=real._real if isinstance(real, _Routed) else real, _run=run)

    def _target(self) -> Any:
        run = _active()
        return self._real if run in (None, self._run) else run.own[self._name]

    def __getattr__(self, attribute: str) -> Any:
        return getattr(self._target(), attribute)

    def __setattr__(self, attribute: str, value: Any) -> None:
        setattr(self._target(), attribute, value)  # IPython replaces sys.stdout.write while a cell runs

    def __iter__(self) -> Iterator[Any]:
        return iter(self._target())


def _real(name: str) -> Any:
    stream = getattr(sys, name)
    return stream._real if isinstance(stream, _Routed) else stream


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
        if _lane.in_agent():
            raise EOFError("Agent code cannot read the keyboard. Ask the person instead.")
        raise EOFError("Code that runs here cannot read the keyboard. Write the value into the code.")

    read = __next__ = readline  # type: ignore[assignment]

    def close(self) -> None:
        """quit() closes standard input before it raises."""


# ---------------------------------------------------------------- patches

_patches: dict[tuple[Any, str], tuple[Any, Any, bool]] = {}  # the old value, the new one, and whether it was its own
_installs = 0
_patch_lock = _lane.fork_safe(threading.RLock())


class _Installed:
    """The patches are in place inside the block. Counted: the last evaluation takes them back."""

    def __enter__(self) -> None:
        global _installs
        with _patch_lock:
            _installs += 1
            for name in ("stdout", "stderr", "stdin"):
                _patch(sys, name, functools.partial(_Routed, name, run=_active()))
            _redirect(sys, "breakpointhook", functools.partial(_refuse, "open a debugger"))
            _redirect(builtins, "input", _input)  # a kernel's input() would ask in the notebook
            _redirect(threading.Thread, "start", _start)
            _redirect(subprocess.Popen, "__init__", _popen)
            _redirect(os, "system", _system)
            _reclass(os._Environ, _Environ)
            _redirect(logging.StreamHandler, "emit", _emit)
            if shell := _workspace.shell():
                _redirect(shell.display_pub, "publish", _publish)
                _redirect(shell.display_pub, "clear_output", _clear)
                _redirect(shell, "ask_exit", functools.partial(_refuse, "end the session"))  # quit() in IPython
                _redirect(shell, "system", _shell_system)
            if _Finder not in sys.meta_path:
                sys.meta_path.insert(0, _Finder)
            for name, route in _ROUTES.items():
                if (module := sys.modules.get(name)) and not getattr(module.__spec__, "_initializing", False):
                    route(module)

    def __exit__(self, *exc: object) -> None:
        global _installs
        with _patch_lock:
            _installs -= 1
            if _installs == 0:
                if _Finder in sys.meta_path:
                    sys.meta_path.remove(_Finder)
                for (owner, name), (old, new, own) in _patches.items():
                    if getattr(owner, name) is not new:  # someone else replaced it since
                        continue
                    if own:
                        setattr(owner, name, old)
                    else:
                        delattr(owner, name)
                _patches.clear()
                _reclass(_Environ, os._Environ)
                for name in ("stdout", "stderr", "stdin"):  # patched twice when a nested call ran inside a redirect
                    setattr(sys, name, _real(name))


def _patch(owner: Any, name: str, wrap: Callable[[Any], Any]) -> None:
    if not hasattr(owner, name):  # another version of the package
        return
    old = getattr(owner, name)
    if (owner, name) not in _patches or _patches[owner, name][1] is not old:
        new = wrap(old)
        _patches[owner, name] = old, new, name in vars(owner)
        setattr(owner, name, new)


def _redirect(owner: Any, name: str, ours: Callable[..., Any]) -> None:
    """Have agent code call `ours(run, original, ...)` in place of a function."""

    def wrap(original: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            run = _active()
            return original(*args, **kwargs) if run is None else ours(run, original, *args, **kwargs)

        return call

    _patch(owner, name, wrap)


def _refuse(what: str, /, *args: Any, **kwargs: Any) -> None:
    raise RuntimeError(f"Code that runs here cannot {what}.")


def _input(run: _Evaluation, original: Any, *args: Any) -> str:
    return run.own["stdin"].readline()


def _start(run: _Evaluation, original: Any, thread: threading.Thread) -> None:
    """A thread started by agent code belongs to the same evaluation, and stays agent code for the gate."""
    context = contextvars.copy_context()
    for name in ("run", "_invoke_excepthook"):  # the second prints the error that ends the thread
        if hasattr(thread, name):
            setattr(thread, name, functools.partial(context.run, getattr(thread, name)))
    original(thread)


def _popen(run: _Evaluation, original: Any, *args: Any, **kwargs: Any) -> None:
    """A child process of agent code writes to the evaluation, not to the terminal, and cannot read the keyboard.

    It carries a mark in its environment, by which pyptr refuses it to change what is stored.
    """
    given = list(args)  # the process, args, bufsize, executable, stdin, ...
    for place, name in ((4, "stdin"), (5, "stdout"), (6, "stderr"), (11, "env")):
        value = given[place] if place < len(given) else kwargs.get(name)
        if name == "env":
            value = {**(os.environ if value is None else value), AGENT_ENV: "1"}
        elif value is None or isinstance(value, _Routed):
            value = subprocess.DEVNULL if name == "stdin" else run.child_file()
        if place < len(given):
            given[place] = value
        else:
            kwargs[name] = value
    original(*given, **kwargs)


def _system(run: _Evaluation, original: Any, command: Any) -> int:
    code = subprocess.call(command, shell=True)
    return code if os.name == "nt" else -code if code < 0 else code << 8


_names = threading.local()


class _Environ(os._Environ):
    """The class of `os.environ` while agent code runs. Python 3.13 goes on calling the old `__getitem__` of a class
    that changed about a thousand times, so the class is another one and not a changed one."""

    def __iter__(self) -> Iterator[Any]:
        """The names. Kept for the thread: who reads by them copies the environment whole, and the gate judges a copy
        before the code runs."""
        kept: dict[int, Any] = {}
        if _active():
            _names.kept = kept
        for name in super().__iter__():
            kept[id(name)] = name
            yield name

    def __getitem__(self, name: Any) -> Any:
        """A read of one variable. Python has no audit event for it."""
        value = super().__getitem__(name)
        if _active() and getattr(_names, "kept", {}).get(id(name)) is not name:
            _gate.read_variable(os.fsdecode(name))
        return value


def _reclass(old: type, new: type) -> None:
    for environ in (os.environ, getattr(os, "environb", None)):  # Windows has no second one
        if type(environ) is old:
            environ.__class__ = new


def _emit(run: _Evaluation, original: Any, handler: Any, record: logging.LogRecord) -> None:
    """A log handler made before the call holds the person's stream."""
    if handler.stream is not _real("stdout") and handler.stream is not _real("stderr"):
        original(handler, record)
        return
    try:
        run.write("stderr", handler.format(record) + handler.terminator)
    except Exception:
        handler.handleError(record)


# ---------------------------------------------------------------- matplotlib


class _Tables(_Routed):
    """pyplot's table of open figures. Each evaluation has its own: agent code cannot draw into, or close, the
    figures of the person or of another agent."""


for _name in ("__setitem__", "__getitem__", "__contains__", "__len__"):
    setattr(_Tables, _name, lambda self, *args, _name=_name: getattr(self._target(), _name)(*args))


class _Finder:
    """Routes a module at the end of its import, as that of matplotlib may happen inside `df.plot()`."""

    @staticmethod
    def find_spec(name: str, path: Any = None, target: Any = None) -> Any:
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


def _route_pyplot(pyplot: Any) -> None:
    """Figures of agent code are drawn by Agg, whatever the person's backend is: no window opens."""
    from matplotlib.backend_bases import _Backend
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    class Backend(_Backend):
        FigureCanvas = FigureCanvasAgg

        @classmethod
        def show(cls, *args: Any, **kwargs: Any) -> None:
            if run := _active():
                run.collect_figures()

    _patch(pyplot._pylab_helpers.Gcf, "figs", functools.partial(_Tables, "figures"))
    _redirect(pyplot, "_get_backend_mod", lambda run, original: Backend)
    _redirect(pyplot, "switch_backend", _switch)


def _switch(run: _Evaluation, original: Any, *args: Any, **kwargs: Any) -> None:
    """`matplotlib.use("Agg")`, which agent code often starts with, would close the person's windows for good."""
    if not any(isinstance(x, str) for x in (*args, *kwargs.values())):
        with _gate.trusted():
            contextvars.Context().run(original, *args)  # matplotlib finds out which backend the person has


def _worker(run: _Evaluation, original: Any, *args: Any, **kwargs: Any) -> Any:
    """What a spawned worker process gets. It runs the main script again, and with it the call that waits here."""
    data = original(*args, **kwargs)
    main = sys.modules["__main__"]
    if data.keys() & {"init_main_from_path", "init_main_from_name"}:
        with _gate.trusted():
            source = "".join(linecache.getlines(getattr(main, "__file__", None) or "", vars(main)))
        if "__main__" not in source:
            raise RuntimeError(
                'The script has no `if __name__ == "__main__":`, so each worker process would run it again, this call '
                "included. Use threads, or start the work with peter.bg()."
            )
    return data


_ROUTES: dict[str, Callable[[Any], None]] = {
    "multiprocessing.spawn": lambda module: _redirect(module, "get_preparation_data", _worker),
    "matplotlib": lambda module: _redirect(module, "use", _switch),
    "matplotlib.pyplot": _route_pyplot,
}


# ---------------------------------------------------------------- IPython


def _shell_system(run: _Evaluation, original: Any, command: str) -> None:
    """!command. IPython would fork a terminal, where neither the gate nor the capture sees it."""
    shell = _workspace.shell()
    command = shell.var_expand(command, depth=2)  # {names} of the code, two calls up
    shell.user_ns["_exit_code"] = subprocess.call(command, shell=True)


def _publish(
    run: _Evaluation, original: Any, data: Any, metadata: Any = None, *, transient: Any = None, **kwargs: Any
) -> None:
    name = (transient or {}).get("display_id")
    run.add("display_data", _bounded(data), metadata, name=name, update=bool(kwargs.get("update")))


def _clear(run: _Evaluation, original: Any, wait: bool = False) -> None:
    """clear_output(), as in a progress loop. It would empty the person's cell, with what the agent showed there."""


# ---------------------------------------------------------------- await

_loops = threading.local()


class _Loop:
    """The event loop of a thread for agent code. It is kept: a client opened in one call works in the next."""

    def __init__(self) -> None:
        import asyncio

        self.loop = loop = asyncio.new_event_loop()
        # When the thread ends, or before the interpreter takes asyncio apart. A daemon thread may still run it then.
        weakref.finalize(self, lambda: loop.is_running() or loop.close())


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
    from concurrent.futures import ThreadPoolExecutor, wait

    with ThreadPoolExecutor(1) as pool:
        pool.submit(int).result()  # starts its thread: the pool would not wait for one whose start is interrupted
        try:
            future = pool.submit(contextvars.copy_context().run, _spin, run, coroutine)
            while wait([future], _POLL).not_done:
                pass  # a signal that comes just before a wait does not end it
            future.result()
        except KeyboardInterrupt:
            if not run._over.is_set():  # it reached this thread, not the one that runs the code
                run.outside = run._why is None
                run.stop("interrupt")
                pool.submit(int).result()  # its turn comes after the code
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
