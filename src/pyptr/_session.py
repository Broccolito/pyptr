"""A session: one conversation with a model, on one namespace."""

from __future__ import annotations

import contextvars
import copy
import functools
import importlib
import inspect
import math
import queue
import re
import secrets
import threading
import time
import typing
from collections import deque
from collections.abc import Callable, Coroutine, Generator, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import CodeType, FrameType
from typing import TYPE_CHECKING, Any

from . import _config, _gate, _lane, _registry, _store, _text
from ._errors import Cancelled, ConfigError, PermissionDenied, PyptrError, warn
from ._redact import redact
from ._types import EVENTS, Answer, Approval, Event, Image, Message, Provider, Question, to_json
from ._undo import Checkpoints, RewindReport, approved
from ._usage import Ledger
from ._workspace import Layer, caller_frame, shell, write_back

if TYPE_CHECKING:
    from ._loop import Run
    from ._types import UI, ModelInfo

# Settings of one call, not of the session.
ONE_CALL = ("budget", "max_turns", "timeout", "returns", "quiet", "replay")
_ACTING = ("python", "edit", "write")  # the tools whose calls can be undone
_COPIED = {"copied": True}  # an entry that was written before: a message costs nothing again, an end is no news
_RAN = re.compile("statements completed|side effects may have occurred")  # in the result of a call that broke off
_PLAN = re.compile(r"<proposed_plan>((?:(?!</?proposed_plan>).)*)</proposed_plan>", re.DOTALL)
_TREE_TEXT = "Model code cannot send steering messages to its own session tree."
_INSIDE = {  # names for pyptr itself, which `dir()` leaves out
    *("answered", "append", "begun", "billed", "check", "check_free", "claim", "configure", "created", "emit"),
    *("events", "facts", "follow", "front_end", "go", "has_work", "home", "kind", "layer", "open", "put"),
    *("restored", "rests", "root", "route", "runs", "settings", "state", "take", "told", "use", "used"),
}
_COPY_TEXT = "A session cannot be copied or pickled. Use session.fork(), or pyptr.resume(id) in another process."
_BOOL_TEXT = "A session is neither true nor false: a chat model answered in words."


def optional(module: str, name: str) -> Any:
    """A function of a module that may not be there, or None. A module that cannot be loaded gives a warning."""
    try:
        return getattr(importlib.import_module(f"pyptr.{module}"), name, None)
    except Exception as error:
        _left_out(module, error)
        return None


def attempt(module: str, name: str, *args: Any) -> Any:
    """What such a function gives, or None. A session goes on without it, and one that fails gives a warning."""
    if fn := optional(module, name):
        try:
            return fn(*args)
        except Exception as error:
            _left_out(module, error)
    return None


def _left_out(module: str, error: Exception) -> None:
    text = f"pyptr.{module} does not work and is left out: {type(error).__name__}: {error}"
    warn(redact(text), RuntimeWarning)


@dataclass(slots=True)
class _Undone:
    """What one `rewind()` took away."""

    first: int | None  # of the calls that were undone
    calls: bool  # there are checkpoints to do again
    places: dict[int, int]
    status: str
    reason: str | None
    messages: list[Message] = field(default_factory=list)
    starts: list[int] = field(default_factory=list)
    value: Any = None
    valued: int | None = None


@dataclass(slots=True)
class Input:
    """Something that waits to be sent to the model."""

    kind: str  # prompt | steer | follow_up | extension | agent_report
    text: str
    images: list[Image] = field(default_factory=list)
    name: str = ""  # of the extension or the agent
    secret: bool = False  # it held one, which `Session.put()` took out


class Places(Checkpoints):
    """The checkpoints of a session. What a sub-agent changes counts for the running call of its parent too."""

    def __init__(self, parent: Places | None) -> None:
        super().__init__()
        self.parent = parent

    def save_file(self, *args: Any, **kwargs: Any) -> None:
        super().save_file(*args, **kwargs)
        if self.parent:
            self.parent.save_file(*args, **kwargs)

    def save_command(self, *args: Any) -> None:
        super().save_command(*args)
        if self.parent:
            self.parent.save_command(*args)

    def after(self, *args: Any, **kwargs: Any) -> list[str]:
        point, parent = self._open, self.parent
        while parent and not parent._open:  # a team runs no code of its own while its members do
            parent = parent.parent
        above = parent and parent._open
        mine = {} if point is None else point.before or {}
        notes = super().after(*args, **kwargs)
        if point and above:
            theirs = above.before or {}
            names = {id(x): name for name, x in theirs.items()}

            def named(name: str) -> str:
                """The name that the parent has for the object of this name."""
                x = mine.get(name, _gate.MISSING)
                return name if theirs.get(name) is x else names.get(id(x), f"{name} of a sub-agent")

            held = {id(image.x) for image in above.images}  # what the parent kept is older
            for image in map(copy.copy, point.images):  # it shares the content, and each call notes what it left
                if id(image.x) not in held:
                    image.label = named(image.label)
                    above.images.append(image)
            missed = {name: why for name, why in point.missed.items() if id(mine.get(name)) not in held}
            above.missed = {named(name): why for name, why in missed.items()} | above.missed
            above.surely = above.surely | {named(name) for name in point.surely}
        return notes


class Session:
    """A conversation with a model that works on live Python objects. `peter()` returns one.

    Attributes:
        id: Its name in files and listings.
        name: Its name, or None.
        model: The model it uses.
        status: idle, running, waiting (for an answer to `wait()`), done, error, blocked, budget, max_turns, aborted or
            interrupted (resumed from a run that never ended).
        reason: Why it ended so, or None.
        error: The exception of a run that failed, or None.
        text: The last answer.
        messages: The conversation.
        value: What the model passed to `peter.ret()`: the object itself.
        objects: The objects the model made or changed, by name.
        ns: The namespace its code runs in.
        usage: The model requests, one row each: iterate it, or call `.totals()`.
        checkpoints: What `rewind()` can go back to; `.list()` shows it.
        parent: The session that started it, or None.
        children: Its sub-agents.

    Examples:
        >>> s = peter("Fit a model of weight on diet", mice)
        >>> s("Now add sex as a covariate")
        >>> s.objects
    """

    def __init__(
        self,
        ns: dict[str, Any],
        *,
        model: Any = None,
        mode: str | None = None,
        parent: Session | None = None,
        kind: str = "chat",
        name: str | None = None,
        layer: Layer | None = None,
    ) -> None:
        self.id = "s" + secrets.token_hex(5)
        self.kind, self.name, self.parent = kind, name, parent
        self.ns, self.layer = ns, layer
        self.created = self.used = _store.now()
        self.status: str = "idle"
        self.reason: str | None = None
        self.messages: list[Message] = []
        self.value: Any = None
        self._valued: int | None = None  # how many messages there were when the value was given, or asked for
        self.children: list[Session] = []
        self.settings: dict[str, Any] = {}
        self.state: dict[str, Any] = {}
        self.checkpoints: Places = Places(None if parent is None else parent.checkpoints)
        self.usage: Ledger = Ledger(_store.spent if parent is None else parent.usage)
        self.error: BaseException | None = None  # how the last run failed
        self.home: CodeType | None = None  # the function that this session works for
        self.runs = 0
        self.route: Any = None
        self._model = ""
        self.use(model)
        self._mode = "auto" if mode is None else mode
        self.begun = "new" if parent is None else "child"  # why the session starts, until it has
        self.told: tuple[Any, ...] | None = None  # the `facts` that the file has
        self._starts: list[int] = []
        self._own: set[int] = set()  # positions of the messages that runs of this process added
        self._names: set[str] = set()
        self._queue: deque[Input] = deque()
        self._listeners: list[tuple[str, Callable[[Event], Any]]] = []
        self._run: Run | None = None
        self._thread: threading.Thread | None = None  # of a background run
        self._driver: threading.Thread | None = None  # the thread that runs it, or did last
        self._turns = _lane.Turns(_lane.EXEC_LOCK)  # of a background run
        # that it asks; not a SimpleQueue, where a second thread that waits can miss its timeout on Python 3.12
        self._questions: queue.Queue[Any] = queue.Queue()
        self._undone: list[_Undone] = []  # what `redo()` brings back
        self._lock = threading.RLock()
        self._store: _store.Store | None = None
        self._recorder: Callable[[dict[str, Any]], None] | None = None
        self._opened = False
        self._unwritten: deque[dict[str, Any]] = deque()  # entries on their way to the file
        self._writing = False
        self.billed = 0  # rows of `usage` that a settle entry of the file has
        self._source: str | None = None  # the session this one was forked from
        _store.live[self.id] = self

    @classmethod
    def restored(cls, stored: _store.Stored, ns: dict[str, Any]) -> Session:
        """A session as its file tells it. One of another project keeps neither its mode nor its system prompt.

        A file can be forged, so it gives no mode less strict than the usual one.
        """
        header, root = stored.header, _config.project_root()
        home = Path(str(header.get("cwd")))  # both are as the system gives the working directory
        ours = home.is_relative_to(root) if root else home == Path.cwd()
        usual = _config.get("mode")
        session = cls(
            ns,
            model=stored.model or None,
            mode=stricter(stored.mode, usual) if ours and stored.mode in _gate.MODES else usual,
            kind=header.get("kind", "chat"),
            name=header.get("name"),
        )
        del _store.live[session.id]
        session.id, session.created, session.begun = header["id"], header.get("created", session.created), "resume"
        session.messages, session._starts, session._names = stored.messages, stored.starts, stored.names
        session.status, session.reason = stored.status, stored.reason
        session.usage.rows += stored.rows
        session.billed = stored.billed
        if stored.thinking:
            session.settings["thinking"] = stored.thinking
        if ours and header.get("system"):
            session.state["prompt"] = {"system": header["system"]}
        if _config.get("record"):
            session._open(_store.Store(stored.path, last=stored.last, torn=stored.torn))
        session._opened, session.told = True, session.facts()
        _store.live[session.id] = session
        if stored.unread:
            warn(f"{stored.unread} entries of {stored.path.name} could not be read and are left out.")
        return session

    # ---- what it is

    @property
    def mode(self) -> str:
        """plan, manual, edits, auto or yolo."""
        return self._mode

    @mode.setter
    def mode(self, mode: str) -> None:
        with _config.override(mode=mode):  # checks the name
            pass
        if _lane.by_agent():
            from ._loop import current_run

            if _looser(mode, run.guard.mode if (run := current_run()) else self._mode):
                raise PermissionDenied(f"Model code cannot change to the mode {mode}: it is less strict.")
        self._mode = mode
        if self._run:
            self._run.guard.mode = mode

    @property
    def model(self) -> str:
        """The model it uses. `session("...", model=...)` changes it."""
        return self._model

    @property
    def turns(self) -> int:
        """How many prompts the model was given."""
        return len(self._starts)

    @property
    def text(self) -> str:
        """The last answer, or an empty text."""
        text = next((message.text for message in reversed(self.messages) if is_answer(message)), "")
        return _PLAN.sub(lambda found: found[1].strip(), text)

    @property
    def plan(self) -> str | None:
        """The last plan that the model proposed in the mode plan, or None."""
        texts = (message.text for message in reversed(self.messages) if message.role == "assistant")
        return next(
            (plan for text in texts for found in reversed(_PLAN.findall(text)) if (plan := found.strip())), None
        )

    @property
    def objects(self) -> dict[str, Any]:
        """The objects that the model's code made or changed, by name, as they are now."""
        return {name: self.ns[name] for name in sorted(self._names) if name in self.ns}

    @property
    def cost(self) -> float | None:
        """USD so far, with sub-agents. None when the cost of a request is unknown."""
        return self.usage.totals().cost

    @property
    def root(self) -> Session:
        """The session that a person started."""
        return self if self.parent is None else self.parent.root

    @property
    def file(self) -> Path | None:
        """The file it is recorded in, or None."""
        store = self.root._store
        return store.path if store else None

    @property
    def notebook(self) -> Path | None:
        """The notebook it is recorded in, or None."""
        root = self.root
        return root.file.with_suffix(".ipynb") if root.file and root._recorder else None

    def __repr__(self) -> str:
        total = self.usage.totals()
        cost = "unknown cost" if total.cost is None else _text.money(total.cost)
        parts = [
            self.id if self.name is None else f"{self.id} {self.name}",
            *([self.kind] if self.kind != "chat" else []),
            f"{self.status} ({_text.middle(self.reason, 50)[0]})" if self.reason else self.status,
            f"{self.turns} turn{'' if self.turns == 1 else 's'}",
            *([f"{_text.count(total.total)} tokens", cost] if self.usage.rows else []),
            *([self.model] if self.model else []),
        ]
        return f"<Session {' '.join(' | '.join(parts).split())}>"  # one line, whatever the reason is

    def __str__(self) -> str:
        """The last answer, after a line on the last turn where that did not end well: the answer may be an older one."""
        well = self.status in ("idle", "running", "waiting", "done")
        return self.text if well else f"{self!r}\n\n{self.text}".rstrip()

    def __bool__(self) -> bool:
        raise TypeError(
            f"{_BOOL_TEXT}\nFor a yes or no to use in code, ask a System 1 model: "
            'peter("...", x, returns=bool), or name one with model=.'
        )

    def __dir__(self) -> list[str]:
        return [name for name in super().__dir__() if name not in _INSIDE]

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError(_COPY_TEXT)

    def _ipython_display_(self) -> None:
        if attempt("_jupyter", "shown", self):
            return
        ip = shell()
        if getattr(ip, "kernel", None) is None or getattr(ip, "session_mode", None) == "console":  # Positron's
            print(repr(self))
            return
        from IPython.display import display

        answer = redact(str(self))
        data = {"text/plain": answer or repr(self)}
        if safe := self.text and attempt("_notebook", "defang", answer):
            data["text/markdown"] = attempt("_jupyter", "priced", safe) or safe
        display(data, raw=True)

    def __await__(self) -> Generator[Any, None, Session]:
        import asyncio

        loop = asyncio.get_running_loop()
        future: asyncio.Future[Session] = loop.create_future()

        def settle(error: BaseException | None) -> None:
            if future.done():  # nobody waits any more
                return
            if error is None:
                future.set_result(self)
            else:
                future.set_exception(error)

        def work() -> None:
            error = None
            try:
                self.wait()
            except BaseException as caught:
                error = caught
            with suppress(RuntimeError):  # the loop is closed
                loop.call_soon_threadsafe(settle, error)

        # Not a thread of asyncio's pool: that is small, and `asyncio.run()` waits for all of it.
        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(work,), name=f"pyptr-await-{self.id}", daemon=True).start()
        return (yield from future.__await__())

    # ---- using it

    def __call__(self, prompt: str | None = None, *data: Any, **options: Any) -> Any:
        """Go on with the conversation. While the session runs, the text is sent as soon as the model's step ends.

        Args:
            prompt: What to do next.
            *data: Objects the model should look at.
            **options: Those of `peter()`.
        """
        from ._gateway import peter

        return peter(prompt, *data, session=self, **options)

    def __or__(self, prompt: str) -> Session:
        return self(prompt) if isinstance(prompt, str) else NotImplemented

    def stream(self, prompt: str, *data: Any, **options: Any) -> Iterator[Event]:
        """Like calling the session, but gives the events while it runs."""
        from ._gateway import peter

        return peter.stream(prompt, *data, session=self, **options)

    def aio(self, prompt: str, *data: Any, **options: Any) -> Coroutine[Any, Any, Any]:
        """Like calling the session, for `await`."""
        from ._gateway import peter

        return peter.aio(prompt, *data, session=self, **options)

    def step(self, turns: int = 1) -> Session:
        """Run at most this many model requests, then pause. Without anything to do it does nothing."""
        if self.has_work():
            self.go(steps=turns)
        return self

    def wait(self, timeout: float | None = None) -> Session:
        """Wait until the session has ended, and answer what a background session asks meanwhile.

        A session that was built with `run=False` or paused runs now.

        Args:
            timeout: Seconds. After that the session goes on in the background.

        Raises:
            PyptrError: The run did not end well, as with `peter()`.
        """
        if self.rests() and self.has_work():
            return self.go()
        end = time.monotonic() + (math.inf if timeout is None else timeout)
        with self._turns.inside() if _lane.in_agent() else nullcontext() as idle:
            ended = self._ended(lambda: time.monotonic() >= end)
        if not (ended or idle is None):  # code that still runs in this call ends first, and may ask
            ended = self._ended(idle)
        if ended:
            self._thread = None
            self.check()
        return self

    def _ended(self, over: Callable[[], bool]) -> bool:
        """Wait for the end of a run, and have the person answer what a background run asks. False once `over()`."""
        from . import _loop, _ui

        run = _loop.current_run() if _lane.in_agent() else None
        ui, above = (run.ui, run.session) if run else (None, None)
        while above is not None:
            if above is self:
                raise ConfigError("Code cannot wait for the session that runs it.")
            above = above.parent
        thread = self._thread
        if self._run and self._driver is threading.current_thread():
            raise ConfigError("Code cannot wait for the session that runs it.")
        while self._run or (thread is not None and thread.is_alive()):
            enough, asked = over(), None
            with suppress(queue.Empty):
                asked = self._questions.get(timeout=0 if enough else 0.05)
            if asked and not asked[2].is_set():  # else the run that asks was cancelled
                question, box, _ = asked
                try:
                    ui = ui or _ui.pick(self.root)  # the person's own, not that of the run
                    box.put(question(ui))
                except BaseException:  # Ctrl-C: the question stays open
                    self._questions.put(asked)
                    raise
            elif enough:
                return False
        return True

    def rests(self) -> bool:
        """Whether it does not run, and nothing is left of a background run for `wait()` to report."""
        return self._thread is None and self._run is None

    def check(self) -> None:
        """Raise the error the last run ended with, if any."""
        if isinstance(self.error, PyptrError):  # its message says all: where pyptr found out does not help
            raise self.error.with_traceback(None)
        if self.error is not None:
            raise self.error

    def steer(self, text: str, *, follow_up: bool = False) -> None:
        """Send the model a message while it works, from any thread.

        Args:
            text: The message. The model reads it after its current step.
            follow_up: Send it only when the model has finished, as the next prompt.

        Raises:
            PermissionDenied: Code of the model tried to steer its own session.
        """
        if not text.strip():
            raise ConfigError("There is no text to send.")
        if _lane.in_agent():
            from ._loop import current_run

            if (run := current_run()) and run.session.root is self.root:
                raise PermissionDenied(_TREE_TEXT)
        self.put(Input("follow_up" if follow_up else "steer", text))

    def put(self, item: Input) -> None:
        """Queue a message for the model, without the secrets in it."""
        safe = redact(item.text)
        item.secret, item.text = safe != item.text, safe
        self._queue.append(item)
        if item.kind != "prompt":
            self.emit("queue", op="add", kind=item.kind, text=item.text)

    def take(self, *, idle: bool) -> list[Input]:
        """The messages to send now: all but follow-ups, or one follow-up when the model has nothing else to do."""
        with self._lock:
            now = [item for item in self._queue if item.kind != "follow_up"]
            if not now and idle:
                now = list(self._queue)[:1]
            for item in now:
                self._queue.remove(item)
        for item in now:
            if item.kind != "prompt":
                self.emit("queue", op="take", kind=item.kind, text=item.text)
        return now

    def cancel(self) -> None:
        """Stop the run, from any thread. What was done stays."""
        for child in list(self.children):
            child.cancel()
        if self._run:
            self._run.cancel.set()

    def fork(self, at: int | None = None, *, share: bool = False) -> Session:
        """A new session with a copy of this conversation. A value given by a turn that is cut goes with it.

        One that agent code makes is a sub-agent of the session that runs the code.

        Args:
            at: Keep only the first `at` turns; 0 keeps none.
            share: Work in the same namespace. Otherwise names the fork assigns stay in the fork, but an object
                changed in place changes for both.
        """
        from ._gateway import count_call
        from ._loop import current_run

        if at is not None and not 0 <= at <= self.turns:
            raise ConfigError(f"There is no turn {at} to fork at.", hint=f"Give a number from 0 to {self.turns}.")
        cut = _closed(self.messages) if at is None or at == self.turns else self._starts[at]
        parent, run = self.parent, current_run() if _lane.in_agent() else None
        if run:
            count_call(run, new=True)
            parent = run.session if parent is None else parent
        ns, layer = (self.ns, self.layer) if share else (dict(self.ns), copy.copy(self.layer))
        if layer:
            layer.ns = ns
        fork = Session(ns, model=self.route, mode=self.mode, parent=parent, kind=self.kind, name=self.name, layer=layer)
        fork.messages = self.messages[:cut]
        fork._starts = [start for start in self._starts if start < cut]
        fork._names, fork._model, fork.home = set(self._names), self.model, self.home
        if self._valued is not None and self._valued <= cut:
            fork.value, fork._valued = self.value, self._valued
        fork.begun, fork._source = "fork", self.id if self.file else self._source
        fork.settings = dict(self.settings)
        if system := self.state.get("prompt", {}).get("system"):
            fork.state["prompt"] = {"system": system}
        return fork

    def rewind(
        self,
        turn: int | None = None,
        *,
        to: int | None = None,
        conversation: bool = True,
        workspace: bool = True,
        force: bool = False,
        preview: bool = False,
    ) -> RewindReport:
        """Undo calls or whole turns of the model: names, objects, files, and what it remembers of them.

        A value given by a turn that is cut goes with it.

        Args:
            turn: Keep this many turns: 2 keeps the first two, -1 undoes the last one, 0 undoes all. None undoes only
                the last call that changed something. Calls that the model made in one reply go together.
            to: Go back to before the call with this id, as `session.checkpoints.list()` shows it.
            conversation: False leaves what the model remembers as it is.
            workspace: False leaves names, objects and files as they are.
            force: Also put back what you changed since, which is otherwise left alone. When a rewind has left
                something already, call `redo()` first.
            preview: Only tell what would happen.

        Returns:
            What was restored, and what was not and why. `redo()` takes it back.

        Raises:
            ConfigError: There is no such turn or call, or the session runs.
            PermissionDenied: Code of the model called this, and the person did not approve it.

        Examples:
            >>> print(session.rewind(-1, preview=True))
            object fit: would be removed
            >>> session.rewind(-1)
        """
        self.check_free()
        places, starts, size = self.checkpoints.places, self._starts, len(self.messages)
        if turn is not None:
            if not -self.turns <= turn <= self.turns:
                raise ConfigError(f"There is no turn {turn}: the session has {self.turns}.")
            cut = [*starts, size][turn if turn >= 0 else self.turns + turn]
            to = min((id for id, place in places.items() if place > cut), default=None)
        else:
            if to is None:
                to = next((point["id"] for point in reversed(self.checkpoints.list())), None)
            elif places.get(to, size + 1) > size:
                raise ConfigError(f"There is no call {to} to undo.", hint="session.checkpoints.list() shows them.")
            cut = size if to is None else places[to]
            if cut < size and self.messages[cut].role == "assistant":
                to = min(id for id, place in places.items() if place == cut)
            start = max((start for start in starts if start < cut), default=0)
            if to is not None and all(message.role == "user" for message in self.messages[start:cut]):
                cut = start  # nothing is left of the turn but its prompt
        report, stopped = RewindReport(), None
        if workspace and (to is not None or turn is None):
            how: Any = {"force": force, "preview": preview, "confirm": self._confirm(), "report": report}
            try:
                self._put_back(lambda: self.checkpoints.rewind(self.ns, to, **how))
            except KeyboardInterrupt as error:  # what is undone by now is recorded first
                if preview or not report.checkpoints:
                    raise
                stopped = error
                if any(point["id"] >= to for point in self.checkpoints.list()):  # earlier calls stay done
                    to = report.checkpoints[-1]
                    cut = places[to]
            for item in report.restored:
                if item.startswith("file ") and item.endswith("artifact.json"):
                    again = f'pyptr.artifacts("{Path(item[5:]).parent.name}", version=...)'
                    report.restored[item] += f"; an app that runs is still the later version, {again} starts another"
        if workspace and self._made_elsewhere(cut):
            report.add("objects and files of earlier calls", why="an earlier process or session made these calls")
        talk = conversation and cut < size
        if preview or not (talk or report.checkpoints):
            return report
        if to is None or not workspace:  # else `Checkpoints` asked
            approved("undo turns of a session")
        self.open()  # with turns that were replayed, before they are cut
        first = to if workspace else None
        gone = _Undone(first, bool(report.checkpoints), dict(places), self.status, self.reason)
        told = {"to": to, "restored": report.restored, "not_restored": report.not_restored}
        if talk:
            gone.messages, gone.starts = self.messages[cut:], [start for start in starts if start >= cut]
            _store.cut_to(cut, self.messages, starts)
            if self._valued is not None and self._valued > cut:
                gone.value, gone.valued = self.value, self._valued
                self.value = self._valued = None
            self.status, self.reason, self.error = "idle", None, None
            if not workspace:  # the calls stay done, and belong to what is before the cut now
                self.checkpoints.put({id: cut for id, place in places.items() if place > cut})
            code = {} if workspace else {"code_from": None}
            self.append({"type": "rewind", "messages": cut, "turn": self.turns, **told, **code})
        else:
            self.append({"type": "rewind", "messages": size, "turn": self.turns, **told, "code_from": cut})
            self._settled(**_COPIED)
        self._undone.append(gone)
        if stopped:
            raise stopped
        return report

    def redo(self) -> RewindReport:
        """Take back the last `rewind()`, as long as the session has not run since.

        Returns:
            What was brought back, and what was not and why.

        Examples:
            >>> session.rewind(-1)
            >>> session.redo()
        """
        self.check_free()
        if not self._undone:
            return RewindReport()
        gone, report = self._undone[-1], RewindReport()
        if gone.calls:
            try:
                self._put_back(lambda: self.checkpoints.redo(self.ns, confirm=self._confirm(), report=report))
            except KeyboardInterrupt:  # another redo() goes on; without it, these calls stay done
                if report.checkpoints:
                    self.checkpoints.put(dict.fromkeys(report.checkpoints, len(self.messages)))
                    gone.first = report.checkpoints[-1] + 1
                raise
        else:
            approved("bring back turns of a session")
        self._undone.pop()
        self.checkpoints.put(gone.places)
        self.append({"type": "redo"})
        self._starts += gone.starts
        self._take_over(gone.messages, "redo")
        if gone.valued is not None:
            self.value, self._valued = gone.value, gone.valued
        self.status, self.reason = gone.status, gone.reason
        self._settled(**_COPIED)
        return report

    def _made_elsewhere(self, cut: int) -> bool:
        """Whether a call from this message on is not of this process, so that nothing here can undo it."""
        places, reply = set(self.checkpoints.places.values()), cut  # also of what an earlier process did to files
        for n, message in enumerate(self.messages[cut:], cut):
            ran = not message.is_error or _RAN.search(message.text)  # else it was refused, or changed no file
            if message.role == "assistant":
                reply = n
            elif message.tool_name in _ACTING and ran and not (n in self._own or reply in places):
                return True
        return False

    def _put_back(self, change: Callable[[], RewindReport]) -> RewindReport:
        """Let a rewind or a redo change the names, also as variables of the function that the session works for."""
        frame, home = caller_frame(), self.home
        with self._at_home(frame), _gate.trusted():
            report = change()
        if home is None:
            return report
        names = {f"object {name}": name for name in (*home.co_varnames, *home.co_cellvars, *home.co_freevars)}
        mine = [item for item in report.restored if item in names]
        if frame.f_code is home:
            for item in mine:
                if "removed" in report.restored[item] and names[item] in frame.f_locals:
                    report.add(item, why="a variable of the running function cannot be removed")
        elif mine:
            report.add(f"variables of {home.co_name}()", why="it is not the function that called this")
        return report

    def claim(self, run: Run) -> None:
        """Give the session to a run. What was undone before cannot be brought back from now on."""
        with self._lock:
            self.check_free()
            self._run, self._driver = run, threading.current_thread()
        self._forget_undone()

    def _forget_undone(self) -> None:
        """The conversation goes on: what was undone before cannot be brought back."""
        first = min((gone.first for gone in self._undone if gone.first), default=None)
        for id in [id for id in self.checkpoints.places if first and id >= first]:
            del self.checkpoints.places[id]
        self._own = {n for n in self._own if n < len(self.messages)}
        self._undone.clear()

    def _turn_of(self, n: int) -> int:
        return sum(start <= n for start in self._starts)

    def _confirm(self) -> Callable[[str], bool] | None:
        """How a person is asked before a file outside the project is put back."""
        from ._loop import yes

        ui = self.front_end()
        text = "Put back {}? It is outside the project, or it configures Python, git, the shell, ssh or pyptr."
        return (lambda path: yes(ui, text.format(path))) if ui.can_ask else None

    def compact(self, focus: str | None = None) -> None:
        """Replace the older part of the conversation by a summary now, or after the current step of a running session.

        The recording keeps everything.

        Args:
            focus: What the summary has to keep, in your words.
        """
        from ._loop import Run

        if run := self._run:
            run.focus, run.compact_soon = focus, True
        else:
            Run(self).compact(focus)

    def on(self, event: str, fn: Callable[[Event], Any], *, matcher: Any = None) -> Callable[[], None]:
        """Call `fn(event)` whenever something happens in this session. Returns a function that stops it.

        Args:
            event: A name such as "tool_end"; see `pyptr.hook()`, which does the same for all sessions.
            fn: Gets the event. It may return a dict, as a hook may.
            matcher: Only for events that match, as with `pyptr.hook()`.

        Raises:
            PermissionDenied: Code of the model wants to answer permission requests.
            ConfigError: There is no such event, or `fn` is an async function.
        """
        if event not in EVENTS:
            near = _text.closest(event, EVENTS)
            raise ConfigError(f'There is no event "{event}".', hint=f'Did you mean "{near}"?' if near else None)
        if event == "permission_request" and _lane.by_agent():
            raise PermissionDenied("Model code cannot answer permission requests.")
        if inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn):
            raise ConfigError(
                f"{_registry._label(fn)} is an async function, and pyptr calls a listener without await.",
                hint="Make it a plain function, which may run async code itself, as with asyncio.run().",
            )

        fn = _gate.in_call(fn)  # a listener of model code stays under its gate

        @functools.wraps(fn)  # a failure names the function
        def heard(said: Event) -> Any:
            return fn(said) if said.type == event and _registry.matches(matcher, said) else None

        entry = event, heard
        self._listeners.append(entry)

        def off() -> None:
            with suppress(ValueError):
                self._listeners.remove(entry)

        return off

    def emit(self, type: str, **data: Any) -> list[dict[str, Any]]:
        """Tell the listeners, the hooks and the front end. Returns what they answered; never fails."""
        from ._evaluate import aside

        event = Event(type, self.id, self.turns, data)

        def told(said: Event) -> None:
            if said is not event and (run := self._run):  # the notice of a hook that failed
                run.show(said)

        with aside():
            answers = _registry.emit(event, [*(heard for _, heard in tuple(self._listeners)), told])
            if run := self._run:
                run.show(event)
        return answers

    def _notice(self, text: str, level: str = "warn") -> None:
        """Tell the person something, also when nothing runs."""
        about = {"text": redact(text), "level": level}
        self.emit("notice", **about)
        if self._run is None:
            with suppress(Exception):  # as in `Run.show()`: also a warning that Python makes an error
                self.front_end().emit(Event("notice", self.id, self.turns, about))

    # ---- the record

    def append(self, entry: dict[str, Any]) -> None:
        """Record something in the session's file. An entry of a sub-agent goes to its parent's file, under its id."""
        kind = entry["type"]
        if kind == "code":
            changes = entry.get("changes", {})
            self._names.update(changes.get("added", ()), changes.get("modified", ()))
        elif kind == "value" and self._run:
            self._run.returned = True
        elif kind == "message" and "copied" not in entry:
            self._own.add(len(self.messages) - 1)
        root = self.root
        root._write(entry if root is self else {**entry, "session": self.id})

    def _settled(self, **more: Any) -> None:
        """Record how the session stands, and what it used since the last time."""
        rows = self.usage.rows[self.billed :]
        self.billed += len(rows)  # first: a Ctrl-C while it is written does not lose the entry
        about = {"status": self.status, "reason": self.reason, "turn": self.turns, "model": self.model}
        self.append({"type": "settle", **about, "usage": rows, **more})

    def _write(self, entry: dict[str, Any]) -> None:
        self._unwritten.append({"id": secrets.token_hex(4), **entry})
        try:
            self._flush()
        except KeyboardInterrupt:  # no entry may be missing: places in the conversation are counted in entries
            self._flush()
            raise

    def _flush(self, *, write: bool = True) -> None:
        with self._lock, _gate.trusted():
            if self._writing:  # a listener appends while an entry is saved: its own is next
                return
            self._writing = True
            try:
                self._begin()
                while write and self._unwritten:
                    if self._store:
                        self._save(self._store, self._unwritten[0])
                    self._unwritten.popleft()
            finally:
                self._writing = False

    def _save(self, store: _store.Store, entry: dict[str, Any]) -> None:
        try:
            written = store.append(to_json(entry))
        except (TypeError, ValueError, RecursionError) as error:
            self._notice(f"An entry of the session was not recorded: {type(error).__name__}: {error}")
        except OSError as error:
            self._unrecorded(error)
        else:
            told = entry["type"] == "settle" and "copied" in entry  # the notebook has the end of that run
            if self._recorder and not told:
                try:
                    self._recorder(written)
                except Exception as error:
                    self._recorder = None
                    self._notice(f"The notebook of the session is no longer written: {type(error).__name__}: {error}")

    def _unrecorded(self, error: OSError) -> None:
        self._store = self._recorder = None
        self._notice(f"The session is not recorded: {error}")

    def open(self) -> None:
        """Start the session's file, once. It is written with the first entry."""
        self._flush(write=False)

    def _begin(self) -> None:
        """Queue the header, and the messages a fork begins with."""
        if self._opened:
            return
        told = self.facts()
        try:
            folder = str(Path.cwd())
        except FileNotFoundError:
            raise ConfigError(
                "The working directory does not exist any more, so no session can start.",
                hint="Change to one that does: os.chdir(...).",
            ) from None
        if self.parent is None and self.settings.get("record", _config.get("record")):
            import pyptr

            from . import _prompt

            header = {
                "type": "header",
                "id": self.id,
                "created": self.created,
                "cwd": folder,
                "model": self.model,
                "mode": self.mode,
                "system": _prompt.system_prompt(self),
                "kind": self.kind,
                "parent_session": self._source,
                "name": self.name,
                "thinking": told[1],
                "pyptr": pyptr.__version__,
                "format": 1,
            }
            first: list[dict[str, Any]] = [header]
            for n, message in enumerate(self.messages):
                about = {"type": "message", "id": secrets.token_hex(4), "turn": self._turn_of(n)}
                first.append({**about, "message": message} | _COPIED)
            try:
                self._open(_store.Store(_store.path_of(self.id)))
            except OSError as error:
                self._unrecorded(error)
            self._unwritten.extendleft(reversed(first))
        self._opened, self.told = True, told

    def _open(self, store: _store.Store) -> None:
        self._store = store
        self.checkpoints.keep(store.path.parent / "undo" / self.id)
        if make := optional("_notebook", "recorder"):
            try:
                self._recorder = make(self)
            except Exception as error:
                self._notice(f"The session has no notebook: {type(error).__name__}: {error}")

    # ---- running it

    def facts(self) -> tuple[str, str | None, str]:
        """The model, its thinking level and the mode."""
        level = self.route[2] if isinstance(self.route, tuple) else self.settings.get("thinking")
        return self.model, level, self.mode

    def use(self, model: Any) -> None:
        """Take a model: a name, a provider, None for the default, or what `_providers.resolve()` returned."""
        self.route = model
        if isinstance(model, str):
            self._model = model
        elif isinstance(model, tuple):
            self._model = model[1].ref
        else:
            self._model = getattr(model, "name", "") if model is not None else _config.get("model") or ""

    def configure(self, options: Mapping[str, Any]) -> Callable[[], None]:
        """Apply the options of a call. Returns a function that takes them back, for a call that is refused."""
        before = self.route, self.model, self._mode, self.name, self.value, self._valued
        kept = deque(self._queue), dict(self.settings), dict(self.state)

        def back() -> None:
            self.route, self._model, self._mode, self.name, self.value, self._valued = before
            self._queue, self.settings, self.state = kept

        options = dict(options)
        if "system" in options and "system" in self.state.get("prompt", {}):
            raise ConfigError("system= is for a new session: the system prompt of this one is fixed.")
        if "record" in options and (self.parent or self._opened):
            raise ConfigError("record= is for a new session of your own: this one is recorded, or not, as a whole.")
        checked = ("budget", "max_turns", "context", "quiet", "replay", "record")
        with _config.override(**{key: options[key] for key in checked if key in options}):
            pass
        _check(options)
        if mode := options.pop("mode", None):
            self.mode = mode  # first: it may be refused, and then nothing has changed
        for key in ONE_CALL:
            self.settings.pop(key, None)
        if (model := options.pop("model", None)) is not None:
            self.use(model)
            self.settings.pop("thinking", None)  # it was for the model before
        if "returns" in options:
            self.value, self._valued = None, len(self.messages) + 1  # what this call finds there is its own
        self.name = options.pop("name", self.name)
        self.settings.update(options)
        return back

    def check_free(self) -> None:
        """ConfigError while the session runs, or when another process went on with it."""
        if self._run:
            raise ConfigError(
                f"Session {self.id} is running.", hint="Send it text with session.steer(), or wait for it."
            )
        if self._store and self._store.is_behind():
            raise ConfigError(
                f"Another Python process went on with session {self.id}, and this one has not seen it.",
                hint=f'To go on with it: pyptr.resume("{self.id}"). To go on from here, apart from it: session.fork().',
            )

    def answered(self) -> bool:
        """Whether the model has answered all it was given. A summary, which is the last message, is no question."""
        from . import _prompt

        seen = _prompt.visible(self.messages)
        return not seen or is_answer(seen[-1])

    def has_work(self) -> bool:
        """Whether something is queued, or the last answer is missing."""
        return bool(self._queue) or (self.status in ("idle", "interrupted") and not self.answered())

    def front_end(self) -> UI:
        from . import _ui

        if self._run:
            return self._run.ui
        return _ui.pick(self) if self.parent is None else _ui.ChildUI(self.parent.front_end())

    def go(self, *, steps: int | None = None, background: bool = False, loop: Any = None) -> Session:
        """Run what is queued. In the background it returns at once.

        Raises:
            PyptrError: The run could not start, or did not end well.
        """
        from ._loop import Run

        if background:
            with _gate.trusted():
                self._start(loop)
            return self
        with self._at_home(caller_frame()), _gate.trusted(), closing(Run(self, steps=steps).events()) as events:
            for _ in events:
                pass
        self.check()
        return self

    def _at_home(self, frame: FrameType) -> AbstractContextManager[None]:
        return working_for(frame, self.ns) if frame.f_code is self.home else nullcontext()

    def follow(self, turn: Session) -> Session:
        """Take over a turn that was replayed from a recording as the next one of this conversation."""
        _store.remember(self)
        self._forget_undone()
        if turn._valued is not None:
            self.value, self._valued = turn.value, len(self.messages) + turn._valued
        self._starts += [len(self.messages) + start for start in turn._starts]
        self._names |= turn._names
        self._take_over(turn.messages, self._opened)
        self.status, self.reason, self.error = turn.status, turn.reason, None
        if self._opened:
            self._settled()
        if "jupyter" in turn.state:  # the cell has shown its answer
            self.state["jupyter"] = turn.state["jupyter"][0], self.turns
        return self

    def _take_over(self, messages: list[Message], copied: bool | str) -> None:
        """Add messages that a model wrote before. The file gets them if `copied`; after a "redo" the notebook has them."""
        self.state.get("prompt", {}).pop("known", None)  # they are cleaned before the next request
        for message in messages:
            self.messages.append(message)
            if copied:
                turn = self._turn_of(len(self.messages) - 1)
                self.append({"type": "message", "turn": turn, "message": message, "copied": copied})

    def events(self) -> Iterator[Event]:
        """Run what is queued and give the events."""
        from ._loop import Run

        frame = caller_frame()
        run = Run(self)

        def events() -> Iterator[Event]:
            with self._at_home(frame), closing(run.events()) as steps:
                for event in steps:
                    yield event
                    self._driver = threading.current_thread()  # each step may be on another one
            self.check()

        if not _lane.in_agent():
            return events()
        with _gate.trusted():  # a context cannot stay open between two events
            return iter(list(events()))

    def _start(self, loop: Any) -> None:
        from ._loop import Run

        ui = self.front_end() if _lane.in_agent() else _Background(self)
        run = Run(self, ui, loop=loop)
        events = run.events()
        next(events)  # it has begun, or this raises what is in the way

        def work() -> None:
            with _gate.trusted(), _lane.person(), self._turns.use():
                try:
                    for _ in events:
                        pass
                except BaseException as error:  # there is no caller: `wait()` raises it
                    self.error = self.error or error
                finally:
                    self._questions.put(None)  # wakes `wait()`

        context = contextvars.copy_context()
        self._questions = queue.Queue()
        thread = threading.Thread(target=context.run, args=(work,), name=f"pyptr-{self.id}", daemon=True)
        self._thread = self._driver = thread
        thread.start()


def _check(options: Mapping[str, Any]) -> None:
    """ConfigError for the options that no setting stands for."""
    seconds, returns = options.get("timeout"), options.get("returns")
    if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, int | float) or not seconds > 0):
        raise ConfigError(f"timeout= is a number of seconds, not {seconds!r}.")
    kind = isinstance(returns, type) or typing.get_origin(returns) or type(returns).__module__ == "typing"
    if returns is not None and not kind:
        raise ConfigError(f"returns= is a type such as float or list[str], not {_text.middle(repr(returns), 20)[0]}.")


class _Background:
    """The front end of a background session: it shows warnings, and that a question waits for `wait()`."""

    def __init__(self, session: Session) -> None:
        from . import _ui

        self.session, self.ui = session, _ui.pick(session)
        self.can_ask = self.ui.can_ask

    def emit(self, event: Event) -> None:
        if event.type == "notice" and (event.data["level"] == "warn" or self.session.status == "waiting"):
            self.ui.emit(event)

    def approve(self, request: Approval) -> Answer:
        return self._put(lambda ui: ui.approve(request), f"approval: {request.summary}")

    def ask(self, questions: list[Question]) -> list[str]:
        return self._put(lambda ui: ui.ask(questions), f"an answer: {questions[0].question}")

    def _put(self, question: Callable[[UI], Any], what: str) -> Any:
        from ._loop import current_run

        session = self.session
        if session._run is None:  # it has not begun: this is still the call of the person
            return question(self.ui)
        cancel = (current_run() or session._run).cancel  # of the sub-agent that asks, if it is one
        box: queue.SimpleQueue[Any] = queue.SimpleQueue()
        session.status, session.reason = "waiting", f"waiting for {what}"
        session._notice(f"Background session {session.id} is {session.reason}. Call its wait()", "info")
        session._questions.put((question, box, cancel))
        try:
            while True:
                try:
                    return box.get(timeout=0.1)
                except queue.Empty:
                    if cancel.is_set():
                        raise Cancelled from None
        finally:
            session.status, session.reason = "running", None


@contextmanager
def working_for(frame: FrameType, ns: dict[str, Any]) -> Iterator[None]:
    """The variables of a function go into the namespace, and what is assigned there meanwhile comes back."""
    ns.update(frame.f_locals)
    before = dict(ns)
    try:
        yield
    finally:
        write_back(frame, before, ns)


def _looser(mode: str, than: str) -> bool:
    return _gate.MODES.index(mode) > _gate.MODES.index(than)


def stricter(mode: str, other: str) -> str:
    return other if _looser(mode, other) else mode


def is_answer(message: Message) -> bool:
    """Whether the model had finished with this message."""
    ended = message.role == "assistant" and message.stop_reason not in ("error", "aborted", "tool_use")
    return ended and not message.tool_calls


def _closed(messages: list[Message]) -> int:
    """How many messages there are before a tool call that still runs."""
    for n in reversed(range(len(messages))):
        if calls := messages[n].tool_calls:
            answered = {message.tool_call_id for message in messages[n + 1 :]}
            return len(messages) if all(call.id in answered for call in calls) else n
        if messages[n].role != "tool":
            break
    return len(messages)


def new_session(
    *,
    ns: dict[str, Any],
    model: str | Provider | tuple[Provider, ModelInfo, str | None] | None = None,
    mode: str | None = None,
    parent: Session | None = None,
    kind: str = "chat",
    **settings: Any,
) -> Session:
    """A session that has not started.

    Args:
        ns: Its namespace. With a parent, the session reads these names and keeps what it assigns to itself.
        model: The model; the default is the parent's, else the configured one.
        mode: The mode. That of a sub-agent is never less strict than its parent's.
        parent: The session whose code starts this one.
        kind: chat, or another word for listings.
        **settings: Options of `peter()` for it, such as `tools`, `system` or `budget`.
    """
    with _config.override(mode=mode):  # checks the name
        pass
    layer = None if parent is None else Layer(ns)
    if parent is not None:
        mode = stricter(mode or parent.mode, parent.mode)
        model = parent.route if model is None else model
        inherited = ["tools", "timeout", "context", *(["thinking"] if model is parent.route else [])]
        settings = {key: parent.settings[key] for key in inherited if key in parent.settings} | settings
    elif mode and _lane.by_agent() and _looser(mode, _config.get("mode")):
        raise PermissionDenied(
            f"Code that the model wrote cannot start a session in the mode {mode}: it is less strict."
        )
    name = settings.pop("name", None)
    session = Session(
        layer.ns if layer else ns,
        model=model,
        mode=mode or _config.get("mode"),
        parent=parent,
        kind=kind,
        name=name,
        layer=layer,
    )
    session.configure({key: value for key, value in settings.items() if value is not None})
    return session


def wait(sessions: Iterable[Session], timeout: float | None = None) -> list[Session]:
    """Wait for several sessions. How each one ended is its `status`; nothing is raised for a run that failed.

    Args:
        sessions: The sessions. Those built with `run=False` run now, one after the other.
        timeout: Seconds for all of them. After that they go on in the background.

    Returns:
        The sessions.

    Examples:
        >>> runs = [peter("Check " + name, background=True) for name in files]
        >>> [s.status for s in pyptr.wait(runs)]
    """
    from ._loop import Run

    sessions = list(sessions)
    for session in sessions:
        if session.rests() and session.has_work():
            Run(session)  # raises what is in its way before any of them starts
    end = time.monotonic() + (math.inf if timeout is None else timeout)
    for session in sessions:
        try:
            session.wait(end - time.monotonic())
        except Exception:
            if session.error is None:  # it could not start
                raise
    return sessions
