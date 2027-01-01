"""Sub-agents that work at the same time, and the definitions of agents."""

from __future__ import annotations

import ast
import contextvars
import functools
import hashlib
import itertools
import random
import re
import sys
import threading
import time
from collections import abc, deque
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, fields, replace
from pathlib import Path
from types import CodeType, FunctionType, ModuleType
from typing import Any, NamedTuple, TypedDict, cast

from . import _config, _gate, _gateway, _lane, _plugins, _providers, _registry, _replaying, _skills, _text, _ui
from ._errors import BudgetExceeded, Cancelled, ConfigError, PyptrError
from ._loop import Run, current_run
from ._redact import redact
from ._session import Input, Session, is_answer, new_session, stricter
from ._text import Listing
from ._types import Answer, Approval, Event, Message, ModelInfo, Provider, Question, Text
from ._undo import RewindReport
from ._workspace import Layer, caller_frame, has_locals, of_frame

REPORT_TOKENS = 2000  # of one member's answer, for the model that goes on with a team
REPORTS_TOKENS = 20_000  # of all of them
CATALOG_TOKENS = 1000

CATALOG_TEXT = (
    'Agents with instructions of their own: peter("Find the outliers in x.", x, agents="name") in python code '
    'starts one as a sub-agent, and agents=["a", "b"] a team on the same task.'
)
ITEM_TEXT = "Your part is one element only: `{}` ({}, {} of {}). Other sub-agents have the rest."
SHARED_TEXT = (
    "Sub-agents that run in parallel share the objects of the user, so they may not change them in place ({}). Work on "
    "a copy under a new name."
)
CONTINUED_TEXT = (
    "agents= and parallel= start new sub-agents and cannot go on with a session. To go on with a team, call it without "
    "them: team(...)."
)
FOREGROUND_TEXT = "A team runs in the foreground: background= does not go with it."
UNTIL_TEXT = "until= does not go with agents= and parallel=."

# What the members of a team take over from the call; `new_session()` gives them the model, the mode and the tools.
_FOR_MEMBERS = ("returns", "max_turns", "system", "skills", "replay")
_NOT_PARALLEL = {"session", "agents", "parallel", "until", "background", "run", "images", *_gateway.SYSTEM1}


# ---------------------------------------------------------------- definitions of agents


@dataclass(frozen=True, slots=True, kw_only=True)
class Agent:
    """What `pyptr.agent()` returns: the options of `peter()` for one kind of sub-agent."""

    name: str | None = None
    description: str = ""
    model: Any = None
    mode: str | None = None
    tools: Any = None
    skills: Any = None
    system: str | None = None
    max_turns: int | None = None
    thinking: str | None = None
    returns: Any = None

    def options(self) -> dict[str, Any]:
        """The options that are set, without the name and the description."""
        found = {field.name: getattr(self, field.name) for field in fields(self)[2:]}
        return {key: value for key, value in found.items() if value is not None}


_FIELDS = [field.name for field in fields(Agent)[1:]]

_TOOLS = {
    **{name: name for name in ("read", "write", "edit", "python", "ask")},
    **dict.fromkeys(("bash", "powershell", "shell", "r", "grep", "glob", "find", "ls"), "python"),
    "multiedit": "edit",
    "askuserquestion": "ask",
    "task": None,  # any agent whose code runs can start sub-agents
    "agent": None,
}
_NOT_FORBIDDEN = ("grep", "glob", "find", "ls", "task", "agent")  # python code can do these
_TYPES = {"None": None, "Any": Any, **{kind.__name__: kind for kind in (str, int, float, bool, list, dict, tuple, set)}}
_MODES = {
    **{mode: mode for mode in _gate.MODES},
    "default": "manual",
    "acceptedits": "edits",
    "dontask": "auto",
    "bypasspermissions": "auto",
}


def agent(name: str | None = None, **definition: Any) -> Agent:
    """Define an agent for `peter(..., agents=...)`, or fetch a defined one by its name.

    An agent with a name can be used by that name until Python ends. To keep it, write a Markdown file:
    `.pyptr/agents/<name>.md` in a project or `~/.pyptr/agents/<name>.md`, with `name`, `description` and the other
    fields between two lines `---`, and below them its instructions. There, `returns` is a type of Python such as
    `list[str]`, or lists the fields of a dict: `returns: {estimate: float, reason: str}`.

    Args:
        name: Its name. Without a definition, the agent of that name is returned.
        **definition: `description`, `model`, `mode`, `tools`, `skills`, `system` (its instructions), `max_turns`,
            `thinking` and `returns`, which mean what they mean in `peter()`. The mode is never less strict than that
            of the call that starts the agent.

    Returns:
        The definition.

    Raises:
        ConfigError: There is no agent of that name.
        TypeError: A field is misspelled.

    Examples:
        >>> stats = pyptr.agent("stats", model="opus", system="You check statistics.")
        >>> peter("Review analysis.py", agents=[stats, "reviewer"])
    """
    if unknown := next((key for key in definition if key not in _FIELDS), None):
        raise TypeError(f"agent() has no field {unknown!r}. {_skills.near(unknown, _FIELDS)}")
    if name is not None and not definition:
        if name not in (found := _usable()):
            raise ConfigError(f'There is no agent "{name}".', hint=_skills.near(name, found))
        return found[name]
    made = Agent(name=name, **definition)
    if mode := made.mode:
        with _config.override(mode=mode):  # checks the name
            pass
    if name is not None and not _lane.in_agent():  # model code changes no agent for the person
        _registry.add_agent(name, made)
    return made


class _Row(NamedTuple):
    agent: Agent
    source: str
    path: Path | None
    usable: bool


def _from_file(path: Path) -> tuple[Agent | None, str]:
    """The agent in a Markdown file, and what is wrong with it. A file that is not about an agent gives neither."""
    page = _skills.page(path)
    name, description = page.word("name"), page.word("description")
    if page.problem or not name:
        return None, page.problem or ("it has no name" if description else "")
    if re.search(r"[\s:]", name) or name.startswith("-"):
        return None, f"{name!r} is no name for an agent: leave out spaces, colons and a dash at the start"
    if not description:
        return None, "it has no description"
    if (mode := page.word("mode", "permissionMode").lower()) and mode not in _MODES:  # it may have been a strict one
        return None, f"there is no mode {mode!r}"
    turns, model = page.word("max_turns", "maxTurns"), page.word("model")
    known, dropped = _known_tools(_tool_names(page.meta.get("tools")))
    problems = [f"it goes without {', '.join(dropped)}, which pyptr does not have"] if dropped else []
    if denied := _tool_names(page.meta.get("disallowedTools")):
        if kept := [name for name in denied if name.lower() in _NOT_FORBIDDEN or name.startswith("mcp__")]:
            problems.append(f"it cannot forbid {', '.join(kept)}")
        without = _known_tools([name for name in denied if name not in kept])[0]
        if without is None:  # all
            known = []
        elif known is None or (known and known[0].startswith("-")):
            known = [*(known or ()), *(f"-{name}" for name in without)] or None
        else:
            known = [name for name in known if name not in without]
    thinking: str | None = page.word("thinking", "effort").lower() or None
    if thinking and thinking not in _providers._catalog.LEVELS:
        problems.append(f"there is no thinking level {thinking!r}")
        thinking = None
    returns = page.meta.get("returns") or None
    try:
        returns = returns and _type(returns)
    except (SyntaxError, ValueError, TypeError, RecursionError):
        problems.append(f"returns: {returns} is no type such as list[str]")
        returns = None
    made = Agent(
        name=name,
        description=" ".join(description.split()),
        model=None if model.lower() in ("", "inherit") else model,
        mode=_MODES.get(mode),
        tools=known,
        skills=_skills.words(page.meta.get("skills")),
        system=page.body or None,
        max_turns=int(turns) if re.fullmatch(r"[1-9]\d{0,5}", turns, re.ASCII) else None,
        thinking=thinking,
        returns=returns,
    )
    return made, "; ".join(problems)


def _tool_names(value: Any) -> list[str] | None:
    """The tools that a file lists, or None. The rule in `Bash(git log:*)` counts for the whole tool."""
    if isinstance(value, str):
        value = re.sub(r"\([^)]*\)", "", value)
    return _skills.words(value or None)  # nothing after the colon: as if it was not there


def _type(written: Any) -> Any:
    """The type that `list[str]`, `str | None` or a mapping of fields to types stands for."""
    if isinstance(written, Mapping):
        name = f"dict with {', '.join(f'{key}: {kind}' for key, kind in written.items())}"  # what the model is told
        return TypedDict(name, {str(key): _type(kind) for key, kind in written.items()})  # type: ignore[operator]

    def build(node: ast.expr) -> Any:
        match node:
            case ast.Name(name) if name in _TYPES:
                return _TYPES[name]
            case ast.Constant(None):
                return None
            case ast.BinOp(left, ast.BitOr(), right):
                return build(left) | build(right)
            case ast.Subscript(kind, ast.Tuple(parts)):
                return build(kind)[tuple(build(part) for part in parts)]
            case ast.Subscript(kind, part):
                return build(kind)[build(part)]
        raise ValueError

    return build(ast.parse(str(written), mode="eval").body)


def _known_tools(names: list[str] | None) -> tuple[list[str] | None, list[str]]:
    """The tools of pyptr for the names that other agents use, and the names that stand for none."""
    if names is None or "*" in names:
        return None, []
    known: dict[str, None] = {}
    dropped = []
    for name in names:
        short = name.partition("(")[0].strip()
        minus, short = "-" * short.startswith("-"), short.removeprefix("-")
        if short in _registry.tools():
            known[minus + short] = None
        elif short.startswith("mcp__"):  # python code has peter.mcp
            known["python"] = None
        elif short.lower() not in _TOOLS:
            dropped.append(name)
        elif tool := _TOOLS[short.lower()]:
            known[minus + tool] = None
    return list(known), dropped


def _found() -> tuple[list[_Row], list[str]]:
    """The agents by name, and what is wrong with files. One of an untrusted project hides none."""
    defined = [_Row(made, source, None, True) for made, source in _registry.agents().values()]
    found = {(str(row.agent.name), True): row for row in defined if not row.source.startswith("plugin:")}
    problems = []
    for place in _skills.places("agents"):
        if place.source == "builtin":  # the last one
            found = {(str(row.agent.name), True): row for row in defined} | found
        for path in _skills.markdown(place, deep=True):
            made, problem = _from_file(path)
            if problem:
                problems.append(f"{'' if made else 'Not used: '}{path}: {problem}")
            if made:
                found.setdefault((str(made.name), place.usable), _Row(made, place.source, path, place.usable))
    return sorted(found.values(), key=lambda row: str(row.agent.name)), problems


def _usable() -> dict[str, Agent]:
    return {str(row.agent.name): row.agent for row in _found()[0] if row.usable}


def agents() -> Listing:
    """List the agents that `peter(..., agents="name")` can start.

    They are Markdown files in `agents/` below `.pyptr`, `.agents`, `.claude` and `.codex`, in the project and in the
    home folder, in plugins and in pyptr, and those made with `pyptr.agent(name, ...)`.

    Returns:
        One dict per agent: `name`, `description`, `model`, `mode`, `tools`, `source` and `path`. It prints as a
        table, with the files that were left out and why.

    Examples:
        >>> pyptr.agents()
    """
    found, problems = _found()
    if _lane.in_agent():  # the model gets only what it may use
        found = [row for row in found if row.usable]
    rows = Listing()
    for made, source, path, _ in found:
        about = {"name": made.name, "description": made.description, "model": made.model, "mode": made.mode}
        tools = None if made.tools is None else ", ".join(str(tool) for tool in _skills.names(made.tools))
        rows.append({**about, "tools": tools, "source": source, "path": None if path is None else str(path)})
    rows.footer = _skills.footer(problems, untrusted=not all(row.usable for row in found))
    return rows


def catalog(session: Session) -> str | None:
    """The block of the prompt that lists the agents, or None for a session that may start none."""
    from ._prompt import may_start, within

    if not may_start(session):
        return None
    lines = [f"- {name}: {made.description}"[:200] for name, made in _usable().items() if made.description]
    shown = list(within(lines, CATALOG_TOKENS))
    if len(shown) < len(lines):
        shown.append(f"({len(lines) - len(shown)} more: pyptr.agents() lists them)")
    return "\n".join([CATALOG_TEXT, *shown]) if lines else None


# ---------------------------------------------------------------- a team


class Team(Session):
    """Sub-agents that worked at the same time. It is a session: call it to go on with their answers.

    Attributes:
        members: The sessions of the sub-agents, by name. `team["stats"]`, `team[0]` and `team.stats` are short forms.
            `"stats" in team` tells whether there is one, and `len(team.members)` how many.
        text: The answers of the members under their names, or the answer of the team itself once it has one.
        value: The members' values by name, or the team's own once it was asked for one or gave one.
        objects: The members' objects by name of the member, and those that the team itself made.

    Examples:
        >>> team = pyptr.parallel({"plan": "Plan the analysis", "check": "Check the data"})
        >>> team.members["check"].text
        >>> team("Make one list of what to do")
    """

    members: dict[str, Session]
    chances: dict[str, _Chance]

    def apart(self, name: str, fn: Callable[[], Any]) -> Any:
        """Call `fn` with the random numbers of a member."""
        return self.chances[name].run(fn)

    def steer(self, text: str, *, follow_up: bool = False) -> None:
        """Send a message to every member that works. A follow-up, and a message when none works, is for the team."""
        working = [] if follow_up else [member for member in self.members.values() if member.status == "running"]
        for member in working:
            member.steer(text)
        if not working:
            super().steer(text, follow_up=follow_up)

    @property
    def text(self) -> str:
        if any(is_answer(message) for message in self.messages):
            return super().text
        members = self.members.items()
        return "\n\n".join(f"### {name} ({x.model})\n{_how(x)}{x.text}".rstrip() for name, x in members)

    @property
    def value(self) -> Any:
        """The members' values by name, or the team's own once it was asked for one or gave one."""
        own = self._valued is not None
        return self.__dict__["value"] if own else {name: member.value for name, member in self.members.items()}

    @value.setter
    def value(self, value: Any) -> None:
        self.__dict__["value"] = value

    @property
    def objects(self) -> dict[str, Any]:
        return {name: member.objects for name, member in self.members.items()} | super().objects

    @functools.wraps(Session.rewind)
    def rewind(self, *args: Any, **how: Any) -> RewindReport:
        report = super().rewind(*args, **how)
        name = next((name for name, member in self.members.items() if member.checkpoints.list()), None)
        if name and how.get("workspace", True) and not (report.restored or report.not_restored):
            way = f"rewind the members, such as team.members[{name!r}].rewind(-1)"
            report.add("objects and files of the members", why=f"the team itself has nothing to undo: {way}")
        return report

    def __contains__(self, item: object) -> bool:
        """Whether it is the name of a member, or a member."""
        return item in self.members or item in self.members.values()

    def __getitem__(self, name: str | int) -> Session:
        """The member of a name, or at a position."""
        return list(self.members.values())[name] if isinstance(name, int) else self.members[name]

    def __getattr__(self, name: str) -> Session:
        try:
            return self.__dict__["members"][name]
        except KeyError:
            raise AttributeError(f"The team has no member or attribute {name!r}.") from None


class _Voice:
    """The front end of a member: the team's, with the name of the member, and only on the team's thread."""

    def __init__(self, run: _Together, name: str) -> None:
        self.run, self.name = run, name
        self.can_ask = run.ui.can_ask

    def emit(self, event: Event) -> None:
        event.data["member"] = self.name
        self.run.hear(event)

    def approve(self, request: Approval) -> Answer:
        named = replace(request, summary=f"sub-agent {self.name}: {request.summary}")
        return self.run.lane.call(lambda: self.run.ui.approve(named))

    def ask(self, questions: list[Question]) -> list[str]:
        named = [replace(q, question=f"sub-agent {self.name}: {q.question}") for q in questions]
        return self.run.lane.call(lambda: self.run.ui.ask(named))


class _Chance:
    """The random numbers of one member, apart from those of the person and of the other members."""

    def __init__(self, seed: int, ns: dict[str, Any]) -> None:
        self.seed = seed
        self.states: dict[str, Any] = {}
        numpy = sys.modules.get("numpy.random")
        for name, x in list(ns.items()):  # generators that the names stand for
            own = _hash(seed, name)
            if type(x) is random.Random:
                ns[name] = random.Random(own)
            elif numpy and type(x) is numpy.Generator:
                ns[name] = numpy.Generator(type(x.bit_generator)(own))
            elif numpy and type(x) is numpy.RandomState:
                ns[name] = numpy.RandomState(own)

    def run(self, fn: Callable[[], Any]) -> Any:
        """Call it with the global random state of the member, and put that of the person back.

        It holds the lane, so that code of other sessions does not run with this state.
        """
        lock = _lane.turns.get().acquire()
        try:
            before = {name: get() for name, (get, _, _) in _generators().items()}
            for name, (_, put, seed) in _generators().items():
                if name in self.states:
                    put(self.states[name])
                else:
                    seed(self.seed)
            try:
                return fn()
            finally:
                for name, (get, put, _) in _generators().items():
                    self.states[name] = get()
                    if name in before:
                        put(before[name])
        finally:
            lock.release()


def _generators() -> dict[str, tuple[Callable[[], Any], Callable[[Any], None], Callable[[int], Any]]]:
    """How to get, set and seed the global random state of Python and of the packages that are imported."""
    found: dict[str, Any] = {"random": (random.getstate, random.setstate, random.seed)}
    if numpy := sys.modules.get("numpy.random"):
        get = functools.partial(numpy.get_state, legacy=False)
        if get()["bit_generator"] == "MT19937":  # another one can be neither set nor seeded this way
            found["numpy"] = get, numpy.set_state, numpy.seed
    if torch := getattr(sys.modules.get("torch"), "default_generator", None):
        found["torch"] = torch.get_state, torch.set_state, torch.manual_seed
    return found


def _hash(*parts: Any) -> int:
    return int.from_bytes(hashlib.sha256(repr(parts).encode()).digest()[:4])


_teams = itertools.count()


def _chances(team: Team) -> dict[str, _Chance]:
    """A stream for each member. A script that sets a seed first gets the same ones each time it runs."""
    states = [str(get()) for get, _, _ in _generators().values()]
    count = _teams if team.parent is None else team.parent.state.setdefault("teams", itertools.count())
    start = _hash(next(count), *states)
    return {name: _Chance(_hash(start, name), member.ns) for name, member in team.members.items()}


class _Apart(_lane.Lane):
    """The team's lane, for the calls of one member."""

    def __init__(self, team: _lane.Lane, chance: _Chance) -> None:
        self.team, self.chance = team, chance

    def call(self, fn: Callable[[], Any]) -> Any:
        return self.team.call(lambda: self.chance.run(fn))


class _Together(Run):
    """The run of a team. Each member asks its model on a thread of its own; this thread runs their tool calls."""

    def __init__(self, team: Team, most: int) -> None:
        self.team, self.most_active = team, most
        self.thread = threading.current_thread()
        self.heard: deque[Event] = deque()  # events of members that were not shown yet
        self.begun: dict[str, float] = {}
        self.ended = 0
        super().__init__(team)

    def _route(self) -> tuple[Provider, ModelInfo, str | None]:
        """The model for going on with the team. When each member names its own, the first one that is ready."""
        routes = [member.route for member in self.team.members.values()]
        if self.team.route is None and None not in routes:
            for route in routes:
                with suppress(PyptrError):
                    provider, model, thinking = route if isinstance(route, tuple) else _providers.resolve(route)
                    allowed = model.local or _config.consent(provider.name) or self.ui.can_ask
                    if model.kind == "chat" and allowed:
                        return provider, model, thinking
        return super()._route()

    def _work(self) -> Generator[Event, None, str]:
        team, members = self.team, self.team.members
        self._deliver(team.take(idle=True))
        yield from self._news()
        waiting, at_work, stopping = deque(members), dict[str, threading.Thread](), False

        def something() -> bool:
            stopped = self.cancel.is_set() and not stopping
            return stopped or bool(self.heard) or not all(thread.is_alive() for thread in at_work.values())

        try:
            while waiting or at_work:
                if self.cancel.is_set() and not stopping:
                    stopping = True
                    waiting.clear()
                    for name in at_work:
                        members[name].cancel()
                if waiting:
                    self._stop_at_budget(waiting)
                while waiting and len(at_work) < self.most_active:
                    name = waiting.popleft()
                    if thread := self._begin(name):
                        at_work[name] = thread
                        thread.start()
                if at_work:
                    self.lane.pump(something)
                over = [name for name, thread in at_work.items() if not thread.is_alive()]
                self._flush()
                for name in over:
                    del at_work[name]
                    self._end(name)
                yield from self._news()
        finally:
            if at_work:
                self._stop(at_work.values())
        if self.cancel.is_set():
            self._check()
        if not any(member.status == "done" for member in members.values()):
            for member in members.values():
                if member.error:
                    raise member.error
        self._add(_reports(members))
        return "done"

    def _begin(self, name: str) -> threading.Thread | None:
        """The thread for a member that starts now. One that cannot start has failed, and the others go on."""
        member = self.team.members[name]
        self.begun[name] = time.monotonic()
        try:
            run = Run(member, _Voice(self, name))
            run.lane = _Apart(self.lane, self.team.chances[name])
            events = run.events()
            next(events, None)  # its first message is made here, where no code changes the objects meanwhile
        except Exception as error:
            member.status, member.error = "error", error
            member.reason = redact(getattr(error, "message", "") or f"{type(error).__name__}: {error}")
            self._end(name)
            return None
        self._note(f"sub-agent {name} ({member.model}) started", name)

        def work() -> None:
            with _gate.trusted(), _lane.person():
                try:
                    for _ in events:
                        pass
                except BaseException as error:  # there is no caller
                    if isinstance(error, Exception):
                        member.error = member.error or error

        context = contextvars.copy_context()
        return threading.Thread(target=context.run, args=(work,), name=f"pyptr-{member.id}", daemon=True)

    def _stop_at_budget(self, waiting: deque[str]) -> None:
        """Give up the members that wait once the budget of all is used up, without starting each of them."""
        try:
            self._check()
        except BudgetExceeded as error:
            for name in waiting:
                member = self.team.members[name]
                member.status, member.error, member.reason = "budget", error, error.message
                self.team.children.append(member)
            self.ended += len(waiting)
            text = f"{len(waiting)} of {len(self.team.members)} sub-agents did not start: {error.message}"
            self.team.emit("notice", text=text, level="warn")
            waiting.clear()

    def _end(self, name: str) -> None:
        """Say how a member ended."""
        member = self.team.members[name]
        self.ended += 1
        place = f"({self.ended}/{len(self.team.members)})"
        if member.status == "done":
            self._note(f"sub-agent {name} done {place}, {time.monotonic() - self.begun[name]:.1f} s", name)
        else:
            why = member.reason or member.status
            self._note(f"sub-agent {name} did not finish {place}: {why}", name, level="warn")

    def _note(self, text: str, name: str, level: str = "info") -> None:
        self.team.emit("notice", text=text, level=level, member=name)

    def _stop(self, threads: Iterable[threading.Thread]) -> None:
        """End the members that are at work. A second Ctrl-C does not wait for them."""

        def over() -> bool:
            raise Cancelled

        for member in self.team.members.values():
            member.cancel()
        with suppress(Cancelled):
            self.lane.pump(over)  # their waiting and later calls are refused
        for thread in threads:
            while thread.is_alive():
                thread.join(0.1)
        self._flush()

    def hear(self, event: Event) -> None:
        """Take an event of a member, from any thread."""
        self.heard.append(event)
        if threading.current_thread() is self.thread:
            self._flush()

    def _flush(self) -> None:
        """Pass on what the members did."""
        while self.heard:
            event = self.heard.popleft()
            if type(self.ui) is _ui.PlainUI:  # lines of text cannot keep several answers apart
                self.new.append(event)
            else:
                self.show(event)

    def _settle(self, status: str, reason: str | None) -> None:
        members = self.team.members
        bad = {name: member.status for name, member in members.items() if member.status != "done"}
        if bad and status != "aborted":
            status, reason = next(iter(bad.values())), _replaying.unfinished(bad, len(members))
        super()._settle(status, reason)


def _how(member: Session) -> str:
    """A line before the answer of a member that did not finish."""
    return "" if member.status == "done" else f"(ended with status {member.status})\n"


def _reports(members: Mapping[str, Session]) -> Message:
    """What the members said, as data for the model that goes on."""
    from ._prompt import tag

    reports = []
    for name, member in members.items():
        text = _text.middle(redact(member.text), min(REPORT_TOKENS, REPORTS_TOKENS // len(members)))[0]
        reports.append(tag("agent_report", f"{_how(member)}{text or '(no report)'}", **{"from": name}))
    text = str(tag("agent_reports", "\n".join(map(str, reports))))
    return Message("user", [Text(text)], meta={"kind": "agent_report"})


# ---------------------------------------------------------------- shared objects

_CHANGERS = {"append", "appendleft", "extend", "insert", "pop", "popleft", "popitem", "setdefault"}
_MAY_COPY = {"remove", "clear", "update", "sort", "reverse", "fill", "resize", "setflags"}  # in polars and torch


def _keep_shared(member: Session, event: Event) -> dict[str, str] | None:
    """Refuse code of a member that would change, in place, an object that the other members see too."""
    changed = _changed(str(event.args.get("code", "")), member)
    return {"decision": "block", "reason": SHARED_TEXT.format(", ".join(changed))} if changed else None


def _changed(code: str, member: Session) -> list[str]:
    """The shared objects that the code would change. It reads the names in it, so it finds the usual ways and no others."""
    try:
        nodes = list(ast.walk(ast.parse(code)))
    except (SyntaxError, ValueError, RecursionError):
        return []
    added = {id(node.target): node.target for node in nodes if isinstance(node, ast.AugAssign)}
    own = set(member.layer.own()) if member.layer else set(member.ns)
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and id(node) not in added:
            own.add(node.id)
        elif isinstance(node, ast.arg):
            own.add(node.arg)
        elif isinstance(node, ast.alias):
            own.add(node.asname or node.name.partition(".")[0])
    changed: dict[str, None] = {}
    for node in nodes:
        target: ast.AST | None = None
        if isinstance(node, ast.Attribute | ast.Subscript) and isinstance(node.ctx, ast.Store | ast.Del):
            target = node
        elif isinstance(node, ast.Name) and id(node) in added:  # `xs += [1]` changes a list, `n += 1` no number
            x = member.ns.get(node.id)
            target = node if hasattr(x, "__iadd__") or hasattr(x, "__ior__") else None
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            inplace = any(k.arg == "inplace" and getattr(k.value, "value", False) is True for k in node.keywords)
            target = node.func.value if inplace or _changes(node.func, member.ns) else None
        while isinstance(target, ast.Attribute | ast.Subscript):
            target = target.value
        if not isinstance(target, ast.Name) or target.id not in member.ns or target.id in own:
            continue
        if not isinstance(member.ns[target.id], ModuleType | FunctionType | type):
            changed[target.id] = None
    return list(changed)


def _changes(method: ast.Attribute, ns: Mapping[str, Any]) -> bool:
    """Whether a method changes its object in place. Where one of the same name may give a new object, the type tells."""
    if method.attr in _CHANGERS:
        return True
    x = _reached(method.value, ns)
    if method.attr in ("add", "discard"):
        return isinstance(x, abc.MutableSet)
    known = isinstance(x, abc.MutableSequence | abc.MutableMapping | abc.MutableSet)
    return method.attr in _MAY_COPY and (known or type(x).__module__.partition(".")[0] in ("numpy", "pandas"))


def _reached(node: ast.AST, ns: Mapping[str, Any]) -> Any:
    """The object that `x` or `x["key"]` stands for, or None where finding it would run code of the object."""
    if isinstance(node, ast.Name):
        return ns.get(node.id)
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        holder = _reached(node.value, ns)
        if type(holder) in (dict, list, tuple):
            with suppress(LookupError, TypeError):
                return holder[node.slice.value]
    return None


# ---------------------------------------------------------------- starting one


class _Task(NamedTuple):
    """What a new sub-agent starts with."""

    prompt: Input
    made: Agent
    objects: Mapping[str, Any]


def run_team(
    prompt: str, data: Mapping[str, Any], *, agents: Any, parallel: int | None, options: Mapping[str, Any]
) -> Session:
    """Do `peter(prompt, ..., agents=..., parallel=...)`; `options` has the others, `ns` always.

    One agent, by name or as `Agent`, gives its session. A list, a dict by role, or `parallel` gives a team.
    """
    options = dict(options)
    background = options.pop("background", False)
    if "session" in options:
        raise ConfigError(CONTINUED_TEXT)
    if "until" in options:
        raise ConfigError(UNTIL_TEXT)
    _plugins.load(_skills.names(options.get("plugins")))  # they may bring the agent
    ns, images = options.pop("ns"), _gateway.to_images(options.pop("images", ()))
    if parallel is None and isinstance(agents, str | Agent):
        return _alone(Input("prompt", prompt, images), ns, data, _one(agents), options, background)
    if background:
        raise ConfigError(FOREGROUND_TEXT)
    names = dict(ns)  # the members are told the names that the team will bind
    data = {name: names[name] for name in _gateway.bind(names, data)}
    chosen = {"": Agent()} if agents is None else _chosen(agents)
    if parallel is None:
        tasks = {name: _Task(Input("prompt", prompt, images), made, data) for name, made in chosen.items()}
    elif len(chosen) == 1:
        tasks = _spread(Input("prompt", prompt, images), data, next(iter(chosen.values())), options)
    else:
        raise ConfigError("parallel= goes with one agent, which works on each element.")
    return _start(prompt, ns, data, options, tasks, parallel)


def parallel(
    items: Mapping[str, str | Session] | Iterable[str | Session],
    *,
    max_active: int | None = None,
    on_error: str = "return",
    **options: Any,
) -> Team:
    """Run different tasks at the same time, each by a sub-agent of its own.

    The requests to the models run together; the code of the sub-agents runs one call at a time, on the same live
    objects. Each reads your names and keeps the names it assigns to itself. Its random numbers are its own: yours go
    on as if it had not run, and a script that sets a seed first gives the same ones each time it runs.

    Args:
        items: Prompts, or sessions made with `peter(..., run=False)`: a list, or a dict that names them.
        max_active: How many work at a time. The setting `subagents.max_active` is the default and the most.
        on_error: "return" gives the team also when some members did not finish; "stop" then raises the error of the
            first one.
        **options: Those of `peter()`, for the prompts: `model`, `mode`, `tools`, `budget` (of all together) and so on.

    Returns:
        The team. A member that failed never stops the others: `team.status` and `team.reason` tell.

    Raises:
        ConfigError: There is nothing to run, or a session has run already.
        PyptrError: No member finished. Its `session` is the team.

    Examples:
        >>> check = peter("Check df", df, run=False)
        >>> team = pyptr.parallel({"plan": "Plan the analysis", "check": check})
        >>> team.members["plan"].text
    """
    allowed = [name for name in _gateway.OPTIONS if name not in _NOT_PARALLEL]
    if unknown := next((key for key in options if key not in allowed), None):
        raise TypeError(f"parallel() has no option {unknown!r}. {_skills.near(unknown, allowed)}")
    if on_error not in ("return", "stop"):
        raise ConfigError(f'on_error= is "return" or "stop", not "{on_error}".')
    if isinstance(items, str | Session):
        raise TypeError("pyptr.parallel() takes a list or a dict of prompts and sessions.")
    _plugins.load(_skills.names(options.get("plugins")))
    ns = options.pop("ns", None)
    ns = of_frame(caller_frame()) if ns is None else ns
    options |= _gateway._model_of_replay()
    if isinstance(items, Mapping):
        named = _texts(items)
    else:
        given = list(items)
        named = _named([getattr(item, "name", None) for item in given], given)
    tasks: dict[str, _Task | Session] = {}
    about = []
    for name, item in named.items():
        if isinstance(item, Session):
            if item.runs or item.messages or not item.has_work() or item in tasks.values():
                raise ConfigError(f'Member "{name}" has nothing to run. Make it with peter(..., run=False).')
            tasks[name] = item
            about.append(f"### {name}\n{item._queue[0].text}")
        elif isinstance(item, str) and item.strip():
            tasks[name] = _Task(Input("prompt", item), Agent(), {})
            about.append(f"### {name}\n{item}")
        else:
            raise ConfigError(f'Member "{name}" is neither a prompt nor a session.')
    if not tasks:
        raise ConfigError("There is nothing to run.")
    team = _start("\n\n".join(about), ns, {}, options, tasks, max_active)
    for name, member in team.members.items() if on_error == "stop" else ():
        if member.status != "done":  # one from a recording has no error
            raise member.error or PyptrError(f"Sub-agent {name} ended with status {member.status}.", session=team)
    return team


def _prepared(
    prompt: Input,
    ns: dict[str, Any],
    data: Mapping[str, Any],
    options: Mapping[str, Any],
    kind: str = "",
    tasks: int = 1,
) -> tuple[Session, Callable[[], None]]:
    """A session with its prompt and objects, and a function that takes them back, also out of the namespace.

    It is a child of the session whose code makes the call, if any, and `tasks` sub-agents count for that code.
    """
    run = current_run() if _lane.in_agent() else None
    for _ in range(tasks if run else 0):
        _gateway.count_call(run, new=True)
    kind = kind or ("child" if run else "chat")
    session = new_session(ns=ns, parent=run.session if run else None, kind=kind, **options)
    session.home = None if run else _home(ns)
    bound = _gateway.bind(session.ns, data)
    session.state["attached"] = {name: session.ns[name] for name in bound}
    session.put(prompt)

    def back() -> None:
        for name, new in bound.items():
            if new:
                session.ns.pop(name, None)
        session._queue.clear()
        session.state.pop("attached", None)

    return session, back


def _home(ns: Mapping[str, Any]) -> CodeType | None:
    """The function that made the call, when `ns` holds its names: they go back to it."""
    frame = caller_frame()
    names = of_frame(frame)
    inside = has_locals(frame) and names is not ns and names.keys() == ns.keys()
    return frame.f_code if inside else None


def _start(
    prompt: str,
    ns: dict[str, Any],
    data: Mapping[str, Any],
    options: Mapping[str, Any],
    tasks: Mapping[str, _Task | Session],
    most: int | None,
) -> Team:
    """Run a team of new sub-agents and of sessions that wait, `most` at a time."""
    if most is not None and (not isinstance(most, int) or most < 1):
        raise ConfigError("The number of sub-agents at a time is a whole number above 0.")
    limit = _config.get("subagents.max_active")
    own = {key: value for key, value in options.items() if key not in ("returns", "max_turns", "skills")}
    new = sum(isinstance(task, _Task) for task in tasks.values())
    session, back = _prepared(Input("prompt", prompt), ns, data, own, "team", new)
    session.__class__ = Team  # `new_session()` has the rules of what a session takes over from its parent
    team = cast(Team, session)
    team.members = {}
    shared = {key: options[key] for key in _FOR_MEMBERS if key in options}
    alone = []
    waiting = [
        (task, dict(vars(task)), task.usage.parent, task.checkpoints.parent)
        for task in tasks.values()
        if isinstance(task, Session)
    ]

    def undo() -> None:
        back()
        for task, before, usage, checkpoints in waiting:  # it can still run alone
            vars(task).update(before)
            task.usage.parent, task.checkpoints.parent = usage, checkpoints

    try:
        with _gateway.undone(team, undo), _gate.trusted():
            for name, task in tasks.items():
                member = team.members[name] = _member(team, name, task, shared)
                if len(tasks) > 1:
                    check = functools.partial(_keep_shared, member)
                    alone.append(member.on("tool_start", check, matcher="python"))
                _skills.pin(member)  # a wrong name is told before anything runs
            team.chances = _chances(team)
            if _replaying.answered(team):
                team.children = list(team.members.values())
                team.messages.append(_reports(team.members))
            else:
                for _ in _Together(team, min(most or limit, limit)).events():
                    pass
            team.check()
    finally:
        for off in alone:
            off()
    return team


def _member(team: Team, name: str, task: _Task | Session, shared: Mapping[str, Any]) -> Session:
    """A sub-agent of the team. A session that waits becomes one that keeps its names to itself."""
    if isinstance(task, _Task):
        member = new_session(ns=team.ns, parent=team, kind="child", **{**_merged(shared, task.made), "name": name})
        bound = team.state["attached"]  # these are not its own: it may not change them
        member.ns.update({key: x for key, x in task.objects.items() if bound.get(key) is not x})
        member.state["attached"] = dict(task.objects)
        member.put(task.prompt)
        return member
    if task.parent is None:
        task.layer = Layer(task.ns)
        task.ns, task.home = task.layer.ns, None
    if task.route is None:
        task.use(team.route)
    task.kind, task.begun = "child", "child"
    task.parent, task.usage.parent, task.checkpoints.parent = team, team.usage, team.checkpoints
    return task


def _alone(
    prompt: Input, ns: dict[str, Any], data: Mapping[str, Any], made: Agent, options: dict[str, Any], background: bool
) -> Session:
    """One agent without a team: a session with the agent's options."""
    chosen = {"name": made.name, **_merged(options, made)}
    base = options.get("mode") or _config.get("mode")
    chosen["mode"] = stricter(chosen.get("mode", base), base)
    session, back = _prepared(prompt, ns, data, chosen)
    with _gateway.undone(session, back):
        _skills.pin(session)
        return session if _replaying.answered(session) else session.go(background=background)


def _merged(options: Mapping[str, Any], made: Agent) -> dict[str, Any]:
    """The options of a call with those of an agent, which count more. Instructions and skills add up."""
    both = {**options, **made.options(), **_gateway._model_of_replay()}
    if options.get("system") and made.system:
        both["system"] = f"{options['system']}\n\n{made.system}"
    if skills := [*_skills.names(options.get("skills")), *_skills.names(made.skills)]:
        both["skills"] = list(dict.fromkeys(skills))
    return both


def _one(x: Any) -> Agent:
    if isinstance(x, Agent):
        return x
    if isinstance(x, str):
        return agent(x)
    if isinstance(x, Mapping):
        return Agent(**x)
    raise TypeError(f"agents= takes names and what pyptr.agent() returns, not {type(x).__name__}.")


def _chosen(agents: Any) -> dict[str, Agent]:
    """What `agents=` holds, by role."""
    if isinstance(agents, Mapping):
        found = {role: _one(x) for role, x in _texts(agents).items()}
    else:
        given = [_one(x) for x in ([agents] if isinstance(agents, str | Agent) else agents)]
        found = _named([made.name for made in given], given)
    if not found:
        raise ConfigError("agents= is empty.")
    return found


def _texts[T](named: Mapping[str, T]) -> dict[str, T]:
    """A dict as it was given: `team.members[1]` would not find what is kept as "1"."""
    if not all(isinstance(name, str) for name in named):
        raise TypeError('The names of sub-agents are text: {"1": ...} and not {1: ...}.')
    return dict(named)


def _named[T](names: Sequence[Any], items: Sequence[T]) -> dict[str, T]:
    """Items by name, or by position when a name is missing or occurs twice."""
    if not all(isinstance(name, str) and name for name in names) or len(set(names)) < len(names):
        names = [str(n) for n in range(1, len(items) + 1)]
    return dict(zip(names, items, strict=True))


def _spread(prompt: Input, data: Mapping[str, Any], made: Agent, options: Mapping[str, Any]) -> dict[str, _Task]:
    """One task for each element of the only list-like object."""
    if (options.get("context") or _config.get("context")) == "none":
        raise ConfigError('parallel= tells each sub-agent its element, so it does not go with context="none".')
    lists = {name: found for name, x in data.items() if (found := _elements(x))}
    if len(lists) != 1:
        raise ConfigError(
            f"parallel= goes over exactly one list, dict, array or table; this call has {len(lists)}.",
            hint='For example: peter("Summarize this cohort", cohorts, parallel=4).',
        )
    ((listed, elements),) = lists.items()
    others = {name: x for name, x in data.items() if name != listed}
    name = _gateway.free_name("item", others, None)
    tasks = {}
    for n, (key, element) in enumerate(elements.items(), 1):
        text = f"{prompt.text}\n\n{ITEM_TEXT.format(name, key, n, len(elements))}"
        tasks[key] = _Task(Input("prompt", text, prompt.images), made, {**others, name: element})
    return tasks


def _elements(x: Any) -> dict[str, Any] | None:
    """The elements of a list, dict, array or column, or the rows of a table, by name. None for anything else."""
    if isinstance(x, Mapping):
        keys, items = list(x), list(x.values())
    elif hasattr(x, "columns") and hasattr(x, "shape"):  # each row as a table, which keeps the types of its columns
        rows = getattr(x, "iloc", x)
        items = [rows[n : n + 1] for n in range(len(x))]
        keys = list(getattr(x, "index", ()))
    elif isinstance(x, list | tuple | range) or hasattr(x, "to_list") or getattr(x, "ndim", 0) == 1:
        items = list(x)
        index = getattr(x, "index", ())
        keys = [] if callable(index) else list(index)
    else:
        return None
    return _named(keys if len(keys) == len(items) else [None], items)
