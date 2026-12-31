"""`peter`: the one function that people and the model's own code call."""

from __future__ import annotations

import ast
import enum
import functools
import io
import linecache
import os
import re
import typing
from collections import deque
from collections.abc import Callable, Coroutine, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from itertools import islice
from pathlib import Path
from types import CodeType, FrameType, SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

from ._errors import ConfigError, NobodyToAsk, PyptrError, outside, warn

if TYPE_CHECKING:
    from ._session import Session
    from ._types import Event, Image

SYSTEM1 = ("choices", "levels", "threshold", "min_confidence", "uncertain")
_FOR_ANSWERS = (*SYSTEM1, "model", "returns", "session", "budget", "replay", "images", "quiet", "harness")
_MANY = {"agents", "parallel", "until"}  # the options that start more than one run
_COMMANDS = ("/goal", "/loop")
_PLAIN = (str, bytes, int, float, complex, type(None))  # equal values may be one object by chance
_NO_PROMPT = "peter() needs a prompt: a text that says what to do."


class Peter:
    """Runs an agent in this Python session. Use the ready object `peter`."""

    __slots__ = ()

    def __call__(
        self,
        /,
        prompt: Any = None,
        *data: Any,
        model: Any = None,
        mode: Literal["plan", "manual", "edits", "auto", "yolo"] | None = None,
        session: Session | None = None,
        ns: dict[str, Any] | None = None,
        tools: Any = None,
        skills: Any = None,
        plugins: Any = None,
        agents: Any = None,
        parallel: int | None = None,
        returns: Any = None,
        choices: Any = None,
        levels: Any = None,
        threshold: float | None = None,
        min_confidence: float | None = None,
        uncertain: Any = None,
        budget: Mapping[str, float] | None = None,
        until: Any = None,
        replay: str | None = None,
        background: bool = False,
        run: bool = True,
        thinking: Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None,
        max_turns: int | None = None,
        context: str | None = None,
        system: str | None = None,
        images: Any = None,
        timeout: float | None = None,
        quiet: bool | None = None,
        name: str | None = None,
        record: bool | None = None,
        **named_data: Any,
    ) -> Any:
        """Give the model a task on the objects of this Python session, or ask it one question about data.

        Without a prompt it opens the chat.

        Args:
            prompt: What to do.
            *data: Objects the model should look at. It is told their names and works on the objects themselves.
            model: A model such as "opus" or "openai/gpt-6.2-sol". A System 1 model answers the prompt as one question
                about the data, with a value to use in code.
            mode: plan, manual, edits, auto or yolo: what runs without asking.
            session: Go on with this session.
            ns: The namespace to work in. The default is the caller's.
            tools: The only tools the model gets, by name or as `Tool`. "+name" adds one to the usual tools and
                "-name" leaves one out.
            skills: Skills to load.
            plugins: Plugins to use.
            agents: Sub-agents: a name or `pyptr.agent()` for one session, a list or dict of them for a team.
            parallel: Do the prompt for each element of the data, this many at a time.
            returns: The type of the result, which is then in `session.value`. Without a value of this type it is
                None, with a warning. For an Enum or a Literal, System 1 gives the label, as with choices=.
            choices: System 1: the labels to choose from. With an Enum or a Literal the answer is still the label, a
                str, and not equal to the Enum member: compare `answer.member`.
            levels: System 1: the levels of a scale, from low to high.
            threshold: System 1: the probability from which an answer is yes.
            min_confidence: System 1: answers below it are uncertain.
            uncertain: System 1: what an uncertain answer becomes.
            budget: Limits for this call: {"tokens": ..., "cost": ..., "turns": ...}, and "runs", the rounds of until=.
            until: Repeat until this is true: a function of the session, a comparison such as "auc >= 0.85", or a
                sentence that the session's model judges after each round, as for /goal.
            replay: auto, replay, live or off: whether a recorded answer is used.
            background: Return at once; `session.wait()` waits for the end.
            run: False only prepares the session.
            thinking: off, minimal, low, medium, high, xhigh or max. A model without the level gets the nearest one
                it has.
            max_turns: The most model requests in this call.
            context: summary, names or none: what the model is told about the namespace.
            system: Text to add to the system prompt.
            images: Images for the model: paths, bytes or figures.
            timeout: Seconds that one piece of code may run.
            quiet: Show nothing, and ask nothing.
            name: A name for the session.
            record: False keeps a new session out of all files.
            **named_data: Objects the model should look at, under these names.

        Returns:
            The session, or for a System 1 model the answers.

        Raises:
            PyptrError: The call was refused, or the run did not end well; then `.session` is the session.
            TypeError: An option is misspelled.

        Examples:
            >>> s = peter("Fit a model of weight on diet", mice)
            >>> if peter("Is this abstract about a trial?", abstract, model="jev"): ...
        """
        given = {key: value for key, value in locals().items() if key in OPTIONS and value is not None}
        try:
            return Call(prompt, data, named_data, given).run()
        except (PyptrError, KeyboardInterrupt) as stop:
            stop.__traceback__ = outside(stop.__traceback__)
            raise

    def stream(self, /, prompt: Any, *data: Any, **options: Any) -> Iterator[Event]:
        """Like `peter()`, but gives the events while the run goes on. The last one is "run_end".

        The events of a tool call come together when the call has ended; `session.on("tool_start", fn)` and
        `session.on("tool_output", fn)` are called at once. The prompt is queued by the call itself: when the events
        are never read, it waits and goes with the next prompt of the session.

        It is never answered from a recording: with replay="replay" it raises ReplayError, otherwise it asks the model.

        Examples:
            >>> for event in peter.stream("Summarize the data", df):
            ...     if event.type == "text":
            ...         print(event.delta, end="")
        """
        return Call(prompt, data, *split(options)).events()

    def aio(self, /, prompt: Any, *data: Any, **options: Any) -> Coroutine[Any, Any, Any]:
        """Like `peter()`, for `await`. The event loop goes on meanwhile, and the model's code can await on it.

        The prompt is queued by the call itself: when the await is cancelled before it begins, it goes with the next
        prompt of the session.

        Examples:
            >>> session = await peter.aio("Summarize the data", df)
        """
        return Call(prompt, data, *split(options)).aio()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        from ._registry import members

        found = getattr(_members(), name, None)
        if found is not None:
            return found
        if make := members().get(name):
            return make()
        from ._text import closest

        near = closest(name, dir(self))
        raise AttributeError(f"peter has no member {name!r}." + (f" Did you mean {near!r}?" if near else ""))

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("peter is read-only. pyptr.tool() adds a member.")

    def __dir__(self) -> list[str]:
        from ._registry import members

        own = [name for name in dir(_members()) if not name.startswith("_")]
        return sorted({"stream", "aio", *own, *members()})

    def __repr__(self) -> str:
        return '<peter: peter("a task", objects, model=, mode=) runs an agent in this Python session>'


peter = Peter()
OPTIONS = tuple(Peter.__call__.__kwdefaults__ or ())  # the arguments that go by name


@functools.cache
def _members() -> Any:
    from ._tools.members import Members

    return Members()


def split(options: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The objects given by name, and the options."""
    named = {key: value for key, value in options.items() if key not in OPTIONS}
    return named, {key: value for key, value in options.items() if key in OPTIONS and value is not None}


@contextmanager
def undone(session: Session, back: Callable[[], None]) -> Iterator[None]:
    """Take the call back when the session did not begin to run. One in the background tells the reason later."""
    runs = session.runs
    try:
        yield
    finally:
        if session.runs == runs:
            back()


class Call:
    """The arguments of one call, sorted."""

    def __init__(self, prompt: Any, data: tuple[Any, ...], named: dict[str, Any], options: dict[str, Any]) -> None:
        from ._session import Session
        from ._workspace import caller_frame

        self.frame = caller_frame()
        given = [*([prompt] if prompt is not None or data else []), *data]
        sources = _sources(self.frame, len(given))
        if given and isinstance(given[0], Session) and "session" not in options:
            options["session"] = given.pop(0)
            sources.pop(0)
        if (session := options.get("session")) is not None and not isinstance(session, Session):
            raise TypeError(
                f"session= takes a session, not {type(session).__name__}. For the session of an id: "
                'pyptr.resume("s123")'
            )
        if (ns := options.get("ns")) is not None and not isinstance(ns, dict):
            raise TypeError(f"ns= takes a dict such as globals(), not {type(ns).__name__}.")
        # The first text is the prompt: `df.pipe(peter, "...")` gives df before it.
        at = next((i for i, x in enumerate(given) if isinstance(x, str)), None)
        if at is None and given:
            raise TypeError(_NO_PROMPT)
        self.prompt: str | None = None if at is None else given.pop(at)
        self.literal = at is not None and _written(sources.pop(at))  # a value may not start /goal or /loop
        self.data, self.sources = tuple(given), sources
        self.named, self.options = named, options
        if self.prompt is not None and not self.prompt.strip():
            raise ConfigError(_NO_PROMPT)
        self._check_names()

    def _check_names(self) -> None:
        """TypeError for a misspelled option, which would be taken for an object."""
        from ._text import closest

        for word in self.named:
            near = closest(word, OPTIONS) if len(word) > 3 else None  # xs= is no misspelled ns=
            how = "pass it without a name"
            if near and self.is_question():  # `judge` and `level` are good names for what is judged
                near, how = closest(word, SYSTEM1), f'pass a dict: {{"{word}": ...}}'
                near = None if near == f"{word}s" else near
            if near:
                raise TypeError(
                    f"peter() has no option {word!r}. Did you mean {near!r}? To give an object under that name, {how}."
                )

    def run(self) -> Any:
        """What `peter()` returns for the call."""
        if self.is_question():
            from ._system1 import decide

            with self.asking() as options:
                return decide(self.prompt or "", self.data, self.named, **options)
        return self.start()

    def events(self) -> Iterator[Event]:
        """What `peter.stream()` returns for the call."""
        self.runs_here("stream")
        if self.is_question():
            raise ConfigError("A System 1 question has no events to stream.", hint="Use peter(...) or peter.aio(...).")
        session, back = self.build()
        try:
            steps = session.events()
        except BaseException:
            back()
            raise

        def events() -> Iterator[Event]:
            try:
                yield from steps
            finally:  # it may be refused at the start, which is at the first event
                back()

        return events()

    def aio(self) -> Coroutine[Any, Any, Any]:
        """What `peter.aio()` returns for the call."""
        import asyncio

        from . import _lane

        self.runs_here("aio")
        if self.is_question():
            return asyncio.to_thread(self.run)
        # now, not at the await: the caller's names and the order of its calls are known only here
        if self.prompt is not None and not _lane.in_agent() and not self.options.keys() & _MANY:
            played = self._replayed(self.prompt, self.options.get("session"))
            if played is not None:
                return asyncio.sleep(0, played)
        session, back = self.build()

        async def work() -> Session:
            with session._at_home(self.frame):
                with undone(session, back):
                    session.go(background=True, loop=asyncio.get_running_loop())
                try:
                    return await session
                except asyncio.CancelledError:
                    session.cancel()
                    raise

        return work()

    def runs_here(self, member: str) -> None:
        """ConfigError for the options that say when to run, which this member of `peter` says already. A warning for
        /goal and /loop, which it does not run."""
        from . import _lane

        for name in ("background", "run"):
            if name in self.options:
                raise ConfigError(f"peter.{member}() takes no {name}=.", hint=f"Use peter(..., {name}=...).")
        if self.prompt is not None and self.prompt.split(maxsplit=1)[0] in _COMMANDS and not _lane.in_agent():
            warn(f"peter.{member}() does not run /goal and /loop, so the text is an ordinary prompt. Use peter(...).")

    # ---- one question to System 1

    def is_question(self) -> bool:
        """Whether a System 1 model answers: one is named, or an option only it understands is given."""
        from . import _providers

        model, returns = self.options.get("model"), self.options.get("returns")
        used = [name for name in SYSTEM1 if name in self.options]
        if model is None:
            kinds = returns is bool or (isinstance(returns, type) and issubclass(returns, enum.Enum))
            asked = bool(used) or kinds or typing.get_origin(returns) is typing.Literal
        elif isinstance(model, str) and model.startswith("emulate:"):
            asked = True
        else:
            found = _providers.resolve(model, ready=False)[1]  # an answer that is kept needs no key
            asked = found.kind == "decision"
            if used and not asked:
                raise ConfigError(
                    f"{used[0]}= is for one System 1 question, and {found.ref} is a chat model.",
                    hint=f"Name a System 1 model, leave out model=, or leave out {used[0]}=.",
                )
        if asked and self.prompt is None:
            raise TypeError(_NO_PROMPT)
        return asked

    @contextmanager
    def asking(self) -> Iterator[dict[str, Any]]:
        """The arguments of `decide()`, with the setting `replay`. The running session pays."""
        from . import _config, _loop, _store, _ui
        from ._types import Event
        from ._usage import Ledger

        options = self.options
        for name in ("name", "context"):  # no session gets them, so they are inputs
            if name in options:
                self.named[name] = options.pop(name)
        given = [
            name for name, x in options.items() if name not in _FOR_ANSWERS and x is not (name in ("run", "record"))
        ]
        if given and "harness" not in options:  # what a harness fixes is for its tasks
            raise ConfigError(
                f"{'=, '.join(given)}= {'does' if len(given) == 1 else 'do'} not go with a System 1 question: a model "
                "answers it, and no agent runs.",
                hint="Leave it out, or name a chat model with model=.",
            )
        if "session" in options:  # what it answered is judged
            if self.data or self.named:
                self.named.setdefault("session", options["session"])
            else:
                self.data = (options["session"],)
        run = _loop.current_run()
        session = run.session if run else options.get("session")
        with _config.override(replay=options.get("replay"), quiet=options.get("quiet")):
            ui = run.ui if run else _ui.pick(None)
            ledger = Ledger(_store.spent if session is None else session.usage)
            if run and "budget" not in options:
                ledger.rows += run.rows  # they count for the budget of the run
            payer = SimpleNamespace(
                usage=ledger,
                settings={"budget": options.get("budget") or (run.budget if run else None)},
                emit=(lambda type, **data: ui.emit(Event(type, data=data))) if session is None else session.emit,
            )
            yield {
                **{name: options.get(name) for name in (*SYSTEM1, "model", "returns")},
                "session": payer,
                "images": to_images(options.get("images", ())),
                "allow": lambda provider, model: _loop.consent(provider, model, ui),
            }

    # ---- a session

    def start(self) -> Any:
        """Do what the call asks for: the chat, a team, a loop, a replay, or a run of a session."""
        from . import _lane
        from ._session import ONE_CALL

        options, prompt = self.options, self.prompt
        background, now = options.pop("background", False), options.pop("run", True)
        in_agent = _lane.in_agent()
        if prompt is None:
            session = options.get("session")
            if session is None or not session.has_work():
                return self._chat()
            session, back = self.build()
            with undone(session, back):
                return session.go(background=background)
        if options.keys() & _MANY:
            if not now:
                raise ConfigError("run=False does not go with agents=, parallel= or until=.")
            if background:
                options["background"] = True
        if "agents" in options or "parallel" in options:
            from ._team import run_team

            agents, parallel = options.pop("agents", None), options.pop("parallel", None)
            options["ns"] = self.namespace()
            options |= _model_of_replay()
            return run_team(prompt, self.labelled(), agents=agents, parallel=parallel, options=options)
        word, *rest = prompt.split(maxsplit=1)
        command = word in _COMMANDS and self.literal and not in_agent
        if word in _COMMANDS and not (command or in_agent):
            warn(
                f"{word} starts no rounds here, so its text is an ordinary prompt: it has to stand in the call itself, "
                "in a file or a cell."
            )
        if "until" in options or command:
            from ._loops import run_loop

            until = options.pop("until", None)
            kind, text = (word[1:], "".join(rest)) if command else ("until", prompt)
            again = {key: options[key] for key in (*ONE_CALL, "images", "background") if key in options}
            options.pop("images", None)
            self.prompt = None
            return run_loop(kind, text, until=until, options={"session": self.build()[0], **again})
        session = options.get("session")
        if session is not None and session.status in ("running", "waiting"):
            if self.data or self.named or options.keys() - {"session", "replay"}:
                session.check_free()
            session.steer(prompt)
            return session
        if now and not in_agent and (played := self._replayed(prompt, session)) is not None:
            return played
        session, back = self.build()
        if now:
            with undone(session, back):
                session.go(background=background)
        return session

    def _replayed(self, prompt: str, session: Session | None) -> Any:
        """The session with the turn that a recording has for this call, or None to ask the model."""
        from . import _config
        from ._session import attempt, working_for

        replay = self.options.get("replay") or _config.get("replay")
        if replay not in ("auto", "replay"):
            return None
        options = {name: x for name, x in self.options.items() if name not in ("session", "ns", "images")}
        kept = {"mode": _config.get("mode")} if session is None else {**session.settings, "mode": session.mode}
        about = {**kept, **options, "session": session}
        where = prompt, self.frame.f_code.co_filename, about
        with _config.override(replay=replay, mode=options.get("mode"), quiet=options.get("quiet")):
            if replay == "auto":
                recording = attempt("_replaying", "lookup", *where)
            else:
                from ._replaying import lookup

                recording = lookup(*where)
            if recording is None:
                return None
            from ._jupyter import go_on_with
            from ._replaying import play

            back = _nothing
            ns, home = (self.namespace(), self.home()) if session is None else (session.ns, session.home)
            if session is not None:
                session.check_free()
                back = session.configure(options)
            bind(ns, self.labelled())
            try:
                with working_for(self.frame, ns) if home is self.frame.f_code else nullcontext():
                    played = play(recording, ns)
            except BaseException:
                back()
                raise
            if session is not None:
                played = session.follow(played)
            else:
                model, value = played.model, (played.value, played._valued)
                played.configure({"mode": _config.get("mode"), **options})
                played._model, played.home, (played.value, played._valued) = model, home, value
        go_on_with(played)
        return played

    def _chat(self) -> Any:
        from . import _config, _lane, _plugins, _skills
        from ._session import attempt

        if _lane.in_agent() or not _config.can_ask():
            raise NobodyToAsk(
                "peter() without a prompt starts the chat, which needs a person.",
                hint='In a script, give a prompt: peter("...").',
            )
        if attempt("_jupyter", "ui", SimpleNamespace(_run=None)):
            from ._jupyter import chat as run
        else:
            from ._console import run
        session = self.build()[0]
        if _lane.by_agent():  # refuse its plugins now: the first prompt is the person's and would load them
            _plugins.load(_skills.names(session.settings.get("plugins")))
        with _lane.person():  # what is typed is the person's, also when a function that the agent wrote opened the chat
            return run(session)

    def namespace(self) -> dict[str, Any]:
        from ._workspace import of_frame

        given = self.options.get("ns")
        return of_frame(self.frame) if given is None else given

    def home(self) -> CodeType | None:
        """The function that the session works for, if a function made the call without `ns=`."""
        from ._workspace import globals_of, has_locals

        names = globals_of(self.frame)
        inside = "ns" not in self.options and names is self.frame.f_globals and has_locals(self.frame)
        return self.frame.f_code if inside else None

    def labelled(self) -> dict[str, Any]:
        """The objects given to the call, by the names the model is told."""
        from ._workspace import of_frame

        given, found = self.options.get("ns") or {}, dict(self.named)  # the names in `ns=` come first
        ns = {**given, **{name: x for name, x in of_frame(self.frame).items() if name not in given}}
        for x, source in zip(self.data, self.sources, strict=True):
            name, x = _label(x, source, ns)
            if name == "data" and isinstance(x, str):
                warn(
                    "peter() got two texts without a name: the first is the prompt, the second is context. "
                    "To make this clear, name the second: peter(prompt, notes=...)."
                )
            found[free_name(name, found, x)] = x
        return found

    def build(self) -> tuple[Session, Callable[[], None]]:
        """The session with the prompt queued and the options set, and a function that takes all of it back, unless the
        session has run since."""
        from . import _lane, _loop
        from ._session import Input, new_session
        from ._workspace import globals_of

        options = {key: x for key, x in self.options.items() if key not in ("background", "run")} | _model_of_replay()
        session, ns = options.pop("session", None), options.pop("ns", None)
        images = to_images(options.pop("images", ()))
        if special := options.keys() & _MANY:
            raise ConfigError(f"{min(special)}= works only with peter(...) itself.")
        run = _loop.current_run() if _lane.in_agent() else None
        if run:
            count_call(run, new=session is None)
        objects = self.labelled()
        if session is None:
            if run:  # the names that this code sees, not those of the function it is in
                names = globals_of(self.frame) if ns is None else ns
                session = new_session(ns=names, parent=run.session, kind="child", **options)
            else:
                session = new_session(ns=self.namespace(), **options)
                session.home = self.home()
            back = _nothing
        else:
            session.check_free()
            back = session.configure(options)
        before, runs = (session.ns, session.layer, deque(session._queue), dict(session.state)), session.runs
        if ns is not None:
            session.ns, session.layer = ns, None
        bound = bind(session.ns, objects)
        session.state["attached"] = {**session.state.get("attached", {}), **{name: session.ns[name] for name in bound}}
        new = [name for name, is_new in bound.items() if is_new]
        if self.prompt is not None:
            session.put(Input("prompt", self.prompt, images))

        def undo() -> None:
            if session.runs != runs:
                return
            back()
            for name in new:
                session.ns.pop(name, None)
            session.ns, session.layer, session._queue, session.state = before

        return session, undo


def _nothing() -> None: ...


def _model_of_replay() -> dict[str, Any]:
    """The option `model` where `pyptr.replay(model=...)` runs a script: it goes before the one of the call."""
    from . import _lane
    from ._session import attempt

    model = None if _lane.in_agent() else attempt("_replaying", "model_of_replay")
    return {} if model is None else {"model": model}


def typed(text: str | None, **options: Any) -> Any:
    """`peter(text)` for what a person typed at a prompt of pyptr: there /goal and /loop are commands."""
    call = Call(text, (), *split(options))
    call.literal = True
    return call.run()


def count_call(run: Any, *, new: bool) -> None:
    """Keep the calls of model code within the limits."""
    from . import _config

    most, deep = _config.get("max_nested_calls"), min(2, _config.get("subagents.max_depth"))
    run.nested += 1
    if run.nested > most:
        raise ConfigError(
            f"Too many peter() calls in one evaluation (limit {most}).",
            hint="Give the data as a list to one call, or use pyptr.parallel().",
        )
    depth, above = 1, run.session
    while above.parent is not None:
        depth, above = depth + 1, above.parent
    active = _config.get("subagents.max_active")
    if new and sum(child._run is not None for child in run.session.children) >= active:
        raise ConfigError(f"There are {active} sub-agents at work, which is the most.", hint="Wait for one: s.wait().")
    if new and depth > deep:
        raise ConfigError(
            f"A sub-agent cannot start another one here (subagents.max_depth is {deep}). Do the work itself."
        )


def bind(ns: dict[str, Any], objects: Mapping[str, Any]) -> dict[str, bool]:
    """Make the objects reachable by name. Returns the names, and whether each is new."""
    bound = {}
    if "peter" not in ns:
        ns["peter"] = peter
    for wanted, x in objects.items():
        name = free_name(wanted, ns, x)
        bound[name] = name not in ns
        ns[name] = x
    return bound


def free_name(name: str, taken: Mapping[str, Any], x: Any) -> str:
    """The name, or with a number when it stands for something else."""
    free, n = name, 2
    while free in taken and taken[free] is not x:
        free, n = f"{name}{n}", n + 1
    return free


# ---------------------------------------------------------------- names of the objects


def _label(x: Any, source: ast.expr | None, ns: Mapping[str, Any]) -> tuple[str, Any]:
    """The name for an object, and the object. pandas gives `.pipe()` a copy: then the object itself is found."""
    if isinstance(source, ast.Name):
        own = ns.get(source.id)
        if own is x or (getattr(source, "piped", False) and type(own) is type(x)):
            return source.id, own
    if not isinstance(x, _PLAIN):
        for name, y in ns.items():
            if y is x and not name.startswith("_"):
                return name, x
    return _named(source) or "data", x


def _written(source: Any) -> bool:
    """Whether the first word of a text stands in the call. An f-string may go on with values after it."""
    if isinstance(source, ast.JoinedStr) and source.values:
        source = source.values[0]
        return isinstance(source, ast.Constant) and bool(re.match(r"\S+\s", str(source.value)))
    return isinstance(source, ast.Constant)


def _named(source: ast.expr | None) -> str:
    """A name from a short expression: `df.head()` gives df_head."""
    words: list[str] = []
    while source is not None:
        if isinstance(source, ast.Call) and not source.args and not source.keywords:
            source = source.func
        elif isinstance(source, ast.Attribute):
            words.insert(0, source.attr)
            source = source.value
        elif isinstance(source, ast.Name):
            return "_".join([source.id, *words])
        else:
            break
    return ""


def _sources(frame: FrameType, n: int) -> list[Any]:
    """The expressions of the `n` unnamed arguments in the call that runs in this frame. None where unknown."""
    unknown: list[Any] = [None] * n
    try:
        at = next(islice(frame.f_code.co_positions(), frame.f_lasti // 2, None))
        first, last, start, end = at
        if None in at or first is None or last is None:
            return unknown
        lines = [
            linecache.getline(frame.f_code.co_filename, i, frame.f_globals).encode() for i in range(first, last + 1)
        ]
        lines[-1] = lines[-1][:end]
        lines[0] = lines[0][start:]
        call = ast.parse(b"(" + b"".join(lines) + b")", mode="eval").body
    except (StopIteration, SyntaxError, ValueError, IndexError):
        return unknown
    if not isinstance(call, ast.Call):
        return unknown
    args: list[Any] = list(call.args)
    if isinstance(call.func, ast.Attribute) and call.func.attr == "pipe" and args:  # x.pipe(peter, "...")
        args[0] = call.func.value
        args[0].piped = True
    if any(isinstance(arg, ast.Starred) for arg in args):
        return unknown
    given = [keyword.value for keyword in call.keywords if keyword.arg == "prompt"]
    args = [*given, *args]
    return args if len(args) == n else unknown


# ---------------------------------------------------------------- images


def to_images(images: Any) -> list[Image]:
    """Images as the model takes them, from paths, bytes, figures or images. ConfigError for one that no model takes."""
    from ._types import Image

    found: list[Image] = []
    for x in images if isinstance(images, list | tuple) else [images]:
        from ._tools.files import _read_image, read, sniff

        if isinstance(x, str | os.PathLike):
            blocks = [block for block in read(os.fspath(x)).content if isinstance(block, Image)]
            if not blocks:
                raise ConfigError(f"{x} is not an image that can be read.")
            found += blocks
            continue
        if hasattr(x, "savefig"):
            file = io.BytesIO()
            x.savefig(file, format="png")
            x = file.getvalue()
        data = x.data if isinstance(x, Image) else x
        if not isinstance(data, bytes):
            raise ConfigError(f"images= takes paths, bytes or figures, not {type(x).__name__}.")
        if (kind := sniff(data[:4100])) is None:
            raise ConfigError("images= got bytes that are not a PNG, JPEG, GIF, WebP or BMP image.")
        result = _read_image(data, kind, Path())
        blocks = [block for block in result.content if isinstance(block, Image)]
        if not blocks:
            raise ConfigError("images= got an image that cannot be sent.", hint=result.text)
        found += blocks
    return found
