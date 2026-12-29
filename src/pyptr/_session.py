"""A session: one conversation with a model, on one namespace."""

from __future__ import annotations

import contextvars
import importlib
import queue
import re
import secrets
import sys
import threading
import time
import typing
import warnings
from collections import deque
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import CodeType, FrameType
from typing import TYPE_CHECKING, Any

from . import _config, _gate, _lane, _registry, _store, _text
from ._errors import Cancelled, ConfigError, PermissionDenied, PyptrError
from ._redact import redact
from ._types import EVENTS, Answer, Approval, Event, Image, Message, Provider, Question, to_json
from ._undo import Checkpoints, RewindReport
from ._usage import Ledger
from ._workspace import Layer, caller_frame, write_back

if TYPE_CHECKING:
    from ._loop import Run
    from ._types import UI, ModelInfo

# Settings of one call, not of the session.
ONE_CALL = ("budget", "max_turns", "timeout", "returns", "context", "quiet", "replay")
_ACTING = ("python", "edit", "write")  # the tools whose calls can be undone
_COPIED = {"copied": True}  # a message that was written before: what it cost does not count again
_PLAN = re.compile(r"<proposed_plan>(.*?)</proposed_plan>", re.DOTALL)
_TREE_TEXT = "Model code cannot send steering messages to its own session tree."
_BOOL_TEXT = "A session is neither true nor false: a chat model answered in words."


def optional(module: str, name: str) -> Any:
    """A function of a module that may not be there, or None. One that cannot be loaded gives a warning."""
    try:
        return getattr(importlib.import_module(f"pyptr.{module}"), name, None)
    except Exception as error:
        if not (isinstance(error, ModuleNotFoundError) and (error.name or "").startswith("pyptr")):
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
    warnings.warn(redact(text), RuntimeWarning, stacklevel=3)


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


@dataclass(slots=True)
class Input:
    """Something that waits to be sent to the model."""

    kind: str  # prompt | steer | follow_up | extension | agent_report
    text: str
    images: list[Image] = field(default_factory=list)
    name: str = ""  # of the extension or the agent
    secret: bool = False  # it held one, which `Session.put()` took out


class Places(Checkpoints):
    """The checkpoints of a session. A sub-agent's file changes count for its parent too."""

    def __init__(self, parent: Checkpoints | None) -> None:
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


class Session:
    """A conversation with a model that works on live Python objects. `peter()` returns one.

    Attributes:
        id: Its name in files and listings.
        status: idle, running, waiting (for an answer to `wait()`), done, error, blocked, budget, max_turns, aborted or
            interrupted (resumed from a run that never ended).
        reason: Why it ended so, or None.
        text: The last answer.
        value: What the model passed to `peter.ret()`: the object itself.
        objects: The objects the model made or changed, by name.
        usage: The model requests, one row each.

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
        self.children: list[Session] = []
        self.settings: dict[str, Any] = {}
        self.state: dict[str, Any] = {}
        self.checkpoints: Places = Places(None if parent is None else parent.checkpoints)
        self.usage: Ledger = Ledger(_store.spent if parent is None else parent.usage)
        self.error: BaseException | None = None  # how the last run failed
        self.home: CodeType | None = None  # the function that this session works for
        self.runs = 0
        self.route: Any = None
        self.model = ""
        self.use(model)
        self._mode = "auto" if mode is None else mode
        self.begun = "new" if parent is None else "child"  # why the session starts, until it has
        self.told: tuple[Any, ...] | None = None  # the `facts` that the file has
        self._starts: list[int] = []
        self._names: set[str] = set()
        self._queue: deque[Input] = deque()
        self._listeners: list[tuple[str, Callable[[Event], Any], Any]] = []
        self._run: Run | None = None
        self._thread: threading.Thread | None = None
        self._turns = _lane.Turns(_lane.EXEC_LOCK)  # of a background run
        self._questions: queue.SimpleQueue[Any] = queue.SimpleQueue()  # that it asks
        self._undone: list[_Undone] = []  # what `redo()` brings back
        self._lock = threading.RLock()
        self._store: _store.Store | None = None
        self._recorder: Callable[[dict[str, Any]], None] | None = None
        self._opened = False
        self._unwritten: deque[dict[str, Any]] = deque()  # entries on their way to the file
        self._writing = False
        self.billed = 0  # rows of `usage` that the file has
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
        session.billed = len(stored.rows)
        if stored.thinking:
            session.settings["thinking"] = stored.thinking
        if ours and header.get("system"):
            session.state["prompt"] = {"system": header["system"]}
        if _config.get("record"):
            session._open(_store.Store(stored.path, last=stored.last, torn=stored.torn))
        session._opened, session.told = True, session.facts()
        _store.live[session.id] = session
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
        if _lane.in_agent():
            from ._loop import current_run

            if (run := current_run()) and _looser(mode, run.guard.mode):
                raise PermissionDenied(f"Model code cannot change to the mode {mode}: it is less strict.")
        self._mode = mode
        if self._run:
            self._run.guard.mode = mode

    @property
    def turns(self) -> int:
        """How many prompts the model was given."""
        return len(self._starts)

    @property
    def text(self) -> str:
        """The last answer, or an empty text."""
        return next((message.text for message in reversed(self.messages) if is_answer(message)), "")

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
        parts = [
            self.id if self.name is None else f"{self.id} {self.name}",
            *([self.kind] if self.kind != "chat" else []),
            f"{self.status} ({_text.middle(self.reason, 50)[0]})" if self.reason else self.status,
            f"{self.turns} turn{'' if self.turns == 1 else 's'}",
            *([f"{_text.count(total.total)} tokens", _cost(total.cost)] if self.usage.rows else []),
            *([self.model] if self.model else []),
        ]
        return f"<Session {' '.join(' | '.join(parts).split())}>"  # one line, whatever the reason is

    def __str__(self) -> str:
        return self.text

    def __bool__(self) -> bool:
        raise TypeError(
            f"{_BOOL_TEXT}\nFor a yes or no to use in code, ask a System 1 model: "
            'peter("...", x, returns=bool), or name one with model=.'
        )

    def _ipython_display_(self) -> None:
        shell = getattr(sys.modules.get("IPython"), "get_ipython", lambda: None)()
        if getattr(shell, "kernel", None) is None:
            print(repr(self))
            return
        if attempt("_jupyter", "shown", self):
            return
        from IPython.display import Markdown, display

        answer = redact(self.text)
        if safe := answer and attempt("_notebook", "defang", answer):
            display(Markdown(safe))
        else:
            display({"text/plain": answer or repr(self)}, raw=True)

    def __await__(self) -> Generator[Any, None, Session]:
        import asyncio

        return (yield from asyncio.to_thread(self.wait).__await__())

    # ---- using it

    def __call__(self, prompt: str | None = None, *data: Any, **options: Any) -> Session:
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
        end = None if timeout is None else time.monotonic() + timeout
        with self._turns.inside() if _lane.in_agent() else nullcontext() as idle:
            ended = self._ended(lambda: end is not None and time.monotonic() >= end)
        if not (ended or idle is None):  # code that still runs in this call ends first, and may ask
            ended = self._ended(idle)
        if ended:
            self._thread = None
            self.check()
        return self

    def _ended(self, over: Callable[[], bool]) -> bool:
        """Wait for the thread of a background run, and have the person answer what it asks. False once `over()`."""
        from . import _loop, _ui

        run = _loop.current_run() if _lane.in_agent() else None
        ui, above = (run.ui, run.session) if run else (None, None)
        while above is not None:
            if above is self:
                raise ConfigError("Code cannot wait for the session that runs it.")
            above = above.parent
        thread = self._thread
        while thread is not None and thread.is_alive():
            enough = over()
            if asked := self._asked(0 if enough else 0.05):
                question, box = asked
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

    def _asked(self, timeout: float) -> Any:
        try:
            return self._questions.get(timeout=timeout) if timeout else self._questions.get_nowait()
        except queue.Empty:
            return None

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
        """A new session with a copy of this conversation.

        Args:
            at: Keep only the first `at` turns; 0 keeps none.
            share: Work in the same namespace. Otherwise names the fork assigns stay in the fork, but an object
                changed in place changes for both.
        """
        if at is not None and not 0 <= at <= self.turns:
            raise ConfigError(f"There is no turn {at} to fork at.", hint=f"Give a number from 0 to {self.turns}.")
        cut = _closed(self.messages) if at is None or at == self.turns else self._starts[at]
        fork = Session(
            self.ns if share else dict(self.ns),
            model=self.route,
            mode=self.mode,
            parent=self.parent,
            kind=self.kind,
            name=self.name,
        )
        fork.messages = self.messages[:cut]
        fork._starts = [start for start in self._starts if start < cut]
        fork._names, fork.model, fork.value, fork.home = set(self._names), self.model, self.value, self.home
        fork.begun, fork._source = "fork", self.id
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
            >>> session.rewind(-1, preview=True)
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
            if all(message.role == "user" for message in self.messages[start:cut]):
                cut = start  # nothing is left of the turn but its prompt
        report = RewindReport()
        if workspace and to is not None:
            with _gate.trusted():
                report = self.checkpoints.rewind(self.ns, to, force=force, preview=preview, confirm=self._confirm())
            for item in report.restored:
                if item.startswith("file ") and item.endswith("artifact.json"):
                    again = f'pyptr.artifacts("{Path(item[5:]).parent.name}", version=...)'
                    report.restored[item] += f"; an app that runs is still the later version, {again} starts another"
        elif workspace and any(m.tool_name in _ACTING and not m.is_error for m in self.messages[cut:]):
            report.add("objects and files", why="an earlier process or session made these calls")
        talk = conversation and cut < size
        if preview or not (talk or report.checkpoints):
            return report
        if to is None or not workspace:  # else `Checkpoints` asked
            _approved("undo turns of a session")
        first = to if workspace else None
        gone = _Undone(first, bool(report.checkpoints), dict(places), self.status, self.reason)
        told = {"to": to, "restored": report.restored, "not_restored": report.not_restored}
        if talk:
            gone.messages, gone.starts = self.messages[cut:], [start for start in starts if start >= cut]
            _store.cut_to(cut, self.messages, starts)
            self.status, self.reason, self.error = "idle", None, None
            if not workspace:  # the calls stay done, and belong to what is before the cut now
                self.checkpoints.put({id: cut for id, place in places.items() if place > cut})
            self.append({"type": "rewind", "messages": cut, **told, **({} if workspace else {"code_from": None})})
        else:
            self.append({"type": "rewind", "messages": size, **told, "code_from": cut})
        self._undone.append(gone)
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
            with _gate.trusted():
                report = self.checkpoints.redo(self.ns, confirm=self._confirm())
        else:
            _approved("bring back turns of a session")
        self._undone.pop()
        self.checkpoints.put(gone.places)
        if not gone.messages:
            self.append({"type": "redo"})
        self._starts += gone.starts
        for message in gone.messages:
            self.messages.append(message)
            self.append(
                {"type": "message", "turn": self._turn_of(len(self.messages) - 1), "message": message} | _COPIED
            )
        self.status, self.reason = gone.status, gone.reason
        return report

    def claim(self, run: Run) -> None:
        """Give the session to a run. What was undone before cannot be brought back from now on."""
        with self._lock:
            self.check_free()
            self._run = run
        first = min((gone.first for gone in self._undone if gone.first), default=None)
        for id in [id for id in self.checkpoints.places if first and id >= first]:
            del self.checkpoints.places[id]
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
        """
        if event not in EVENTS:
            near = _text.closest(event, EVENTS)
            raise ConfigError(f'There is no event "{event}".', hint=f'Did you mean "{near}"?' if near else None)
        if event == "permission_request" and _lane.in_agent():
            raise PermissionDenied("Model code cannot answer permission requests.")
        entry = (event, fn, matcher)
        self._listeners.append(entry)

        def off() -> None:
            if entry in self._listeners:
                self._listeners.remove(entry)

        return off

    def emit(self, type: str, **data: Any) -> list[dict[str, Any]]:
        """Tell the listeners, the hooks and the front end. Returns what they answered; never fails."""
        event = Event(type, self.id, self.turns, data)
        heard = [
            fn
            if matcher is None
            else (lambda event, fn=fn, matcher=matcher: fn(event) if _registry.matches(matcher, event) else None)
            for name, fn, matcher in tuple(self._listeners)
            if name == type
        ]
        from ._evaluate import aside

        with aside():
            try:
                answers = _registry.emit(event, heard)
            except Exception:
                answers = []
            if run := self._run:
                run.show(event)
        return answers

    # ---- the record

    def append(self, entry: dict[str, Any]) -> None:
        """Record something in the session's file. An entry of a sub-agent goes to its parent's file, under its id."""
        kind = entry["type"]
        if kind == "code":
            changes = entry.get("changes", {})
            self._names.update(changes.get("added", ()), changes.get("modified", ()))
        elif kind == "value" and self._run:
            self._run.returned = True
        root = self.root
        root._write(entry if root is self else {**entry, "session": self.id})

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
            text = f"An entry of the session was not recorded: {type(error).__name__}: {error}"
            self.emit("notice", text=redact(text), level="warn")
            return
        except OSError as error:
            self._unrecorded(error)
            return
        if self._recorder:
            try:
                self._recorder(written)
            except Exception as error:
                self._recorder = None
                text = f"The notebook of the session is no longer written: {type(error).__name__}: {error}"
                self.emit("notice", text=redact(text), level="warn")

    def _unrecorded(self, error: OSError) -> None:
        self._store = self._recorder = None
        self.emit("notice", text=f"The session is not recorded: {redact(str(error))}", level="warn")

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
                text = f"The session has no notebook: {type(error).__name__}: {error}"
                self.emit("notice", text=redact(text), level="warn")

    # ---- running it

    def facts(self) -> tuple[str, str | None, str]:
        """The model, its thinking level and the mode."""
        level = self.route[2] if isinstance(self.route, tuple) else self.settings.get("thinking")
        return self.model, level, self.mode

    def use(self, model: Any) -> None:
        """Take a model: a name, a provider, None for the default, or what `_providers.resolve()` returned."""
        self.route = model
        if isinstance(model, str):
            self.model = model
        elif isinstance(model, tuple):
            self.model = model[1].ref
        else:
            self.model = getattr(model, "name", "") if model is not None else _config.get("model") or ""

    def configure(self, options: Mapping[str, Any]) -> Callable[[], None]:
        """Apply the options of a call. Returns a function that takes them back, for a call that is refused."""
        before = self.route, self.model, self._mode, self.name, deque(self._queue)
        settings, state = dict(self.settings), dict(self.state)

        def back() -> None:
            self.route, self.model, self._mode, self.name, self._queue = before
            for now, old in ((self.settings, settings), (self.state, state)):
                now.clear()
                now.update(old)

        options = dict(options)
        if "system" in options and "system" in self.state.get("prompt", {}):
            raise ConfigError("system= is for a new session: the system prompt of this one is fixed.")
        if "record" in options and (self.parent or self._opened):
            raise ConfigError("record= is for a new session of your own: this one is recorded, or not, as a whole.")
        checked = ("budget", "max_turns", "context", "quiet", "replay", "record")
        with _config.override(**{key: options[key] for key in checked if key in options}):
            pass
        _check(options)
        for key in ONE_CALL:
            self.settings.pop(key, None)
        if (model := options.pop("model", None)) is not None:
            self.use(model)
            self.settings.pop("thinking", None)  # it was for the model before
        if mode := options.pop("mode", None):
            self.mode = mode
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

    def has_work(self) -> bool:
        """Whether something is queued, or the last answer is missing."""
        paused = self.status in ("idle", "interrupted") and bool(self.messages) and not is_answer(self.messages[-1])
        return bool(self._queue) or paused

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
        self._starts += [len(self.messages) + start for start in turn._starts]
        self.messages += turn.messages
        self._names |= turn._names
        self.value = self.value if turn.value is None else turn.value
        self.status, self.reason, self.error = turn.status, turn.reason, None
        return self

    def events(self) -> Iterator[Event]:
        """Run what is queued and give the events."""
        from ._loop import Run

        frame = caller_frame()
        run = Run(self)

        def events() -> Iterator[Event]:
            with self._at_home(frame):
                yield from run.events()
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
                run.lane = _lane.Lane()
                try:
                    for _ in events:
                        pass
                except BaseException as error:  # there is no caller: `wait()` raises it
                    self.error = self.error or error
                finally:
                    self._questions.put(None)  # wakes `wait()`

        context = contextvars.copy_context()
        self._questions = queue.SimpleQueue()
        self._thread = threading.Thread(target=context.run, args=(work,), name=f"pyptr-{self.id}", daemon=True)
        self._thread.start()


def _check(options: Mapping[str, Any]) -> None:
    """ConfigError for the options that no setting stands for."""
    seconds, returns = options.get("timeout"), options.get("returns")
    if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, int | float) or not seconds > 0):
        raise ConfigError(f"timeout= is a number of seconds, not {seconds!r}.")
    kind = isinstance(returns, type) or typing.get_origin(returns) or type(returns).__module__ == "typing"
    if returns is not None and not kind:
        raise ConfigError(f"returns= is a type such as float or list[str], not {_text.middle(repr(returns), 20)[0]}.")


class _Background:
    """The front end of a background session: it shows only that a question is open, and leaves it to `wait()`."""

    def __init__(self, session: Session) -> None:
        from . import _ui

        self.session, self.ui = session, _ui.pick(session)
        self.can_ask = self.ui.can_ask

    def emit(self, event: Event) -> None:
        if event.type == "notice" and self.session.status == "waiting":
            self.ui.emit(event)

    def approve(self, request: Approval) -> Answer:
        return self._put(lambda ui: ui.approve(request), f"approval: {request.summary}")

    def ask(self, questions: list[Question]) -> list[str]:
        return self._put(lambda ui: ui.ask(questions), f"an answer: {questions[0].question}")

    def _put(self, question: Callable[[UI], Any], what: str) -> Any:
        session = self.session
        if session._run is None:  # it has not begun: this is still the call of the person
            return question(self.ui)
        box: queue.SimpleQueue[Any] = queue.SimpleQueue()
        session.status, session.reason = "waiting", f"waiting for {what}"
        session.emit(
            "notice", text=f"Background session {session.id} is {session.reason}. Call its wait()", level="info"
        )
        session._questions.put((question, box))
        try:
            while True:
                try:
                    return box.get(timeout=0.1)
                except queue.Empty:
                    if session._run and session._run.cancel.is_set():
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


def _approved(what: str) -> None:
    """Model code may change what a session remembers only when a person says yes."""
    from ._tools import gated

    gated("rewind", {}, lambda: None, level=4, summary=what)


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


def _cost(cost: float | None) -> str:
    return "unknown cost" if cost is None else _text.money(cost)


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
        inherited = ("tools", "timeout", "context", "thinking" if model is parent.route else "tools")
        settings = {key: parent.settings[key] for key in inherited if key in parent.settings} | settings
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
    end = None if timeout is None else time.monotonic() + timeout
    for session in sessions:
        try:
            session.wait(None if end is None else max(0.0, end - time.monotonic()))
        except Exception:
            if session.error is None:  # it could not start
                raise
    return sessions
