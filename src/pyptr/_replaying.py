"""Replay: run what a recording holds, and answer `peter()` calls from it, without a model."""

from __future__ import annotations

import os
import secrets
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import FrameType, ModuleType
from typing import TYPE_CHECKING, Any, NamedTuple

from . import _config, _lane, _notebook, _text, _tools, _workspace
from ._errors import ConfigError, ReplayError
from ._notebook import Cell, about, failed, prompt_hash
from ._redact import redact
from ._tools.members import replayed
from ._types import Event, Message, Text, ToolCall, ToolResult

if TYPE_CHECKING:
    from ._session import Session
    from ._types import UI
    from ._workspace import Layer

CHANGED_TEXT = ". The prompt may have changed since the recording"
OTHER_TEXT = (
    ": it was recorded with another harness, system prompt or list of sub-agents, or as a message to a run that worked, "
    "or one of the two is a plan"
)
TEAM_TEXT = 'The code of the team for "{}" did not run: only the script or notebook that made the call runs it.'
UNDONE_TEXT = 'The recorded code for "{}" was undone, so nothing ran. To ask the model again: replay="live".'


@dataclass(slots=True)
class Recording:
    """One recorded turn: a prompt, the code that ran for it, and the answer."""

    prompt: str
    hash: str
    n: int = 0  # how often the same prompt came before it, in the run of the script or cell
    caller: str | None = None  # the script or notebook that made the call
    cell: str | None = None  # the hash of the notebook cell that made it
    session: str | None = None
    model: str | None = None
    answer: str | None = None  # None: the run did not finish
    undone: bool = False
    steps: list[dict[str, Any]] = field(default_factory=list)  # {"text"} or {"source", "failed", "output", "value"}
    agents: list[Recording] = field(default_factory=list)  # the calls that its code made
    is_agent: bool = False
    team: bool = False  # its answer is that of its sub-agents
    verdict: dict[str, Any] | None = None  # of the judge of a loop
    noted: dict[str, Any] = field(default_factory=dict)  # what else its cell says: model, mode, harness, name ...
    cells: list[str] = field(default_factory=list)  # the ids of its cells, its prompt first
    file: Path | None = None  # that a call found it in

    @property
    def finished(self) -> bool:
        return self.answer is not None or self.team

    @property
    def title(self) -> str:
        return _notebook.cut(" ".join(self.prompt.split()), 60)


@dataclass
class ReplayResult:
    """What `replay()` did. `rows` has one dict for each prompt: `prompt` and `action`, which is replayed (its code ran
    again), ran (a model was asked) or skipped (it was undone, or a team did it). `objects` holds what the code made, by
    name."""

    path: Path
    rows: list[dict[str, str]] = field(default_factory=list)
    objects: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        done = [row["action"] for row in self.rows]
        counts = [f"{done.count(action)} {action}" for action in ("replayed", "ran", "skipped") if action in done]
        names = f"\nObjects: {', '.join(self.objects)}" if self.objects else ""
        return f"{self.path.name}: {', '.join(counts) or 'no prompts'}{names}"

    __repr__ = __str__


@dataclass
class _Scope:
    """Where calls come from while `replay()` or a recorded turn runs."""

    caller: str | None = None
    cell: str | None = None
    counts: dict[Any, int] = field(default_factory=dict)
    result: ReplayResult | None = None
    model: Any = None  # that `replay()` was given for the calls
    agents: list[Recording] | None = None  # of the turn that runs; its calls are answered from here only
    layers: list[Layer] = field(default_factory=list)  # the namespaces of its sub-agents


class _Index(NamedTuple):
    """What a recording holds."""

    cells: list[Cell]  # without their outputs
    turns: list[Recording]
    owner: dict[str, Recording]  # the turn of each cell, by the cell's id
    calls: dict[tuple[str, int], list[Recording]]  # the turns of each call, by the hash of its prompt and its number


_indexes: dict[Path, tuple[tuple[int, int], _Index]] = {}  # of recordings, by file, with its time and size
_scope: ContextVar[_Scope | None] = ContextVar("pyptr_replay", default=None)
played: ContextVar[Recording | None] = ContextVar("pyptr_played", default=None)  # the last turn that was replayed
_counts: dict[Any, int] = {}  # of prompts, by where they come from
_cells: set[str] = set()  # the notebook cells of this kernel that made calls, by their text
# for what is counted and taken here: recorded code may start sub-agents from threads
_lock = _lane.fork_safe(threading.Lock())
_missed: dict[str, list[dict[str, Any]]] = {}  # places of calls that no recording answered: they are recorded next
_made: dict[Any, tuple[int, set[str]]] = {}  # the turns of this run of a script or cell, by the ids of their prompts
_known: set[str] = set()  # the prompt cells that were in the file when `record()` chose it
_replaced: dict[Any, set[str]] = {}  # cells of turns that made room for another one in this run


@contextmanager
def _within(scope: _Scope) -> Iterator[None]:
    token = _scope.set(scope)
    try:
        yield
    finally:
        _scope.reset(token)


# ---------------------------------------------------------------- finding a turn


def restart() -> None:
    """Count prompts from the start again: another file was chosen."""
    for kept in (_counts, _missed, _made, _replaced, _known):
        kept.clear()
    if (file := _notebook.bound()) and file.exists():
        _known.update(turn.cells[0] for turn in _indexed(file).turns if turn.cells)


def place(prompt: str, options: Mapping[str, Any]) -> dict[str, Any]:
    """What a prompt that is being recorded will be found by."""
    from ._workspace import caller_frame

    waiting = _missed.get(prompt_hash(prompt))
    caller = "<console>" if _typed() else caller_frame().f_code.co_filename
    found = waiting.pop(0) if waiting else _place(prompt, caller)
    if (scope := _scope.get()) and scope.result:
        scope.result.rows.append({"prompt": prompt, "action": "ran"})
    return found | told(options)


def _place(prompt: str, frame_key: str) -> dict[str, Any]:
    """The hash of the prompt, how often it came before in this run of the script or cell, and where from."""
    scope, tick, where = _scope.get(), 0, dict[str, Any]()
    shell = _workspace.shell()
    if scope:
        where |= {"caller": scope.caller, "cell": scope.cell}
    elif shell is not None:
        name, tick = _notebook.open_notebook(), shell.execution_count
        cell = prompt_hash((shell.history_manager.input_hist_raw or [""])[-1])
        _cells.add(cell)
        where |= {"caller": name.name if name else "<console>", "cell": cell}
        if at := (getattr(shell, "parent_header", None) or {}).get("metadata", {}).get("cellId"):
            where["at"] = at  # the front end's name for the cell, whatever is in it
    else:
        where |= {"caller": "<console>" if frame_key.startswith("<") else os.path.basename(frame_key), "cell": None}
    counts, key = scope.counts if scope else _counts, prompt_hash(prompt)
    with _lock:
        n = counts[tick, key] = counts.get((tick, key), -1) + 1
        if _made.get(_site(where), (tick,))[0] != tick:
            del _made[_site(where)]
        _made.setdefault(_site(where), (tick, set()))
    return where | {"hash": key, "n": n}


def _typed() -> bool:
    """Whether the prompt was typed in the chat. Such a prompt is new, whatever was asked before."""
    frame: FrameType | None = sys._getframe(1)
    while frame and not frame.f_globals.get("__name__", "").startswith("pyptr._console"):
        frame = frame.f_back
    return frame is not None


def _site(where: Mapping[str, Any]) -> tuple[Any, Any]:
    return where["caller"], where.get("at")


def told(options: Mapping[str, Any]) -> dict[str, str]:
    """What else the model is told by the options of a call. An answer to other instructions is not its answer."""
    harness, system = options.get("harness"), options.get("system")
    return ({"harness": harness.id} if harness else {}) | ({"system": redact(str(system))} if system else {})


def lookup(prompt: str, frame_key: str, options: Mapping[str, Any] | None = None) -> Recording | None:
    """The recorded turn for a call: by its prompt, and by how many calls with that prompt came before.

    It comes from the file of `record()`. In the mode "replay" without such a file, it comes from the last sessions that
    the same script or notebook (its file is `frame_key`) made in this project. `options` are the settings and the mode
    of the session with the options of the call: a turn that was recorded with another harness or system prompt does not
    fit, nor does a plan when this is none. With a `session` of None nor does a steer. Without options any turn does.

    Returns None when the model is to be asked. In the mode "replay" that is a ReplayError.
    """
    return _lookup(prompt, frame_key, lambda turn: options is None or _fits(turn, options))


def _fits(turn: Recording, options: Mapping[str, Any]) -> bool:
    if turn.noted.get("kind") == "steer" and options.get("session", turn) is None:
        return False  # it was said to a run that worked, and this call starts a session
    if "mode" in turn.noted and (turn.noted["mode"] == "plan") != (options.get("mode") == "plan"):
        return False  # what was only planned is not done, and a plan does nothing
    return told(options) == {key: x for key, x in turn.noted.items() if key in ("harness", "system")}


def _lookup(prompt: str, frame_key: str, fits: Callable[[Recording], bool]) -> Recording | None:
    strict, scope = _config.get("replay") == "replay", _scope.get()
    if scope and scope.agents is not None:
        key = prompt_hash(prompt)
        with _lock:
            at = next((i for i, turn in enumerate(scope.agents) if turn.hash == key), None)
            found = None if at is None else scope.agents.pop(at)
        where: dict[str, Any] = {}
        near = ""
    else:
        where = _place(prompt, frame_key)
        found, near = _find(where, strict, fits)
    if found and (found.undone or found.finished):
        if where and found.cells:
            _made[_site(where)][1].add(found.cells[0])
        return found
    if strict:
        why = "was recorded, but its run did not finish" if found else f"has no recorded answer{near}"
        title = Recording(prompt, "").title
        raise ReplayError(f'The call peter("{title}") {why}.', hint='To ask the model and record it: replay="live".')
    if where:
        _missed.setdefault(where["hash"], []).append(where)
    return None


def _find(where: Mapping[str, Any], strict: bool, fits: Callable[[Recording], bool]) -> tuple[Recording | None, str]:
    """The last turn that fits, or what may be the reason that there is none."""
    file, near = _notebook.bound(), ""
    if ids := _replaced.pop((_made[_site(where)][0], where["hash"], where["n"]), None):  # it was not gone, only later
        _notebook.redo(ids)
    files = ([file] if os.path.exists(file) else []) if file else _notebook.recordings() if strict else []
    for path in files:
        try:
            index = _indexed(path)
        except ConfigError:  # it is broken, and the recorder says so when it writes
            if strict:
                raise
            continue
        same = index.calls.get((where["hash"], where["n"]), [])
        same = same if file else [turn for turn in same if turn.caller == where["caller"]]
        fitting = [turn for turn in same if fits(turn)]
        exact = [turn for turn in fitting if (turn.caller, turn.cell) == (where["caller"], where["cell"])]
        # A cell that was edited since is found by its prompt. A turn of a cell that ran here is not for another cell.
        if found := exact or [turn for turn in fitting if turn.cell not in _cells]:
            found[-1].file = path
            return found[-1], ""
        if same and not fitting:
            near = OTHER_TEXT
        elif any(turn.caller == where["caller"] for turn in index.turns):
            near = near or CHANGED_TEXT
    return None, near


def replaced(cell: Cell) -> list[Recording]:
    """The turns in the file of `record()` that the turn with this new prompt cell takes the place of.

    They are those of the same call: with the same prompt, or else the first one after the calls that this run of the
    script or cell made before, when the run did not make it: then its prompt was changed. In the chat nothing is
    replaced. At a prompt line, and in a notebook whose front end does not name its cells, a new prompt replaces nothing.
    Nor is a turn replaced that another process wrote since `record()` chose the file: it may be of the same script.
    """
    if _typed():
        return []
    where, file, turns = about(cell), _notebook.bound(), list[Recording]()
    with suppress(ConfigError, OSError):
        turns = [turn for turn in _indexed(file).turns if turn.cells and turn.cells[0] in _known] if file else []
    with _lock:
        made = _made.setdefault(_site(where), (0, set()))[1]
        key = [where[name] for name in ("caller", "cell", "hash", "n")]
        old = [
            turn for turn in turns if [turn.caller, turn.cell, turn.hash, turn.n] == key and turn.cells[0] not in made
        ]
        if not old and ("at" in where or (where["cell"] is None and where["caller"] != "<console>")):
            here = [turn for turn in turns if _site(turn.noted) == _site(where)]
            last = max((n for n, turn in enumerate(here) if turn.cells[0] in made), default=-1)
            old = [turn for turn in here[last + 1 :] if turn.cells[0] not in made][:1]
        made.add(cell["id"])
        _known.add(cell["id"])
    return old


def replace(old: list[Recording]) -> set[str]:
    """Note that these turns were replaced. Returns the ids of their cells."""
    for turn in old:
        _replaced[_made.get(_site(turn.noted), (0,))[0], turn.hash, turn.n] = set(turn.cells)
    return {id for turn in old for id in turn.cells}


def cells_of(path: Path) -> dict[str, list[Cell]]:
    """The cells of each turn of a recording, by the id of its prompt cell. Empty when it cannot be read."""
    try:
        cells = {cell["id"]: cell for cell in _notebook.read(path)}
    except (ConfigError, OSError):
        return {}
    return {turn.cells[0]: [cells[id] for id in turn.cells] for turn in _index([*cells.values()]).turns if turn.cells}


def _indexed(path: Path) -> _Index:
    """What a recording holds. Its last state is kept."""
    stat = os.stat(path)
    version, (known, index) = (stat.st_mtime_ns, stat.st_size), _indexes.pop(path, (None, None))
    if index is None or known != version:
        index = _index(_notebook.read(path))
    _indexes[path] = version, index
    if len(_indexes) > 64:
        _indexes.pop(next(iter(_indexes)), None)
    return index


def _index(cells: list[Cell]) -> _Index:
    turns: list[Recording] = []
    calls: dict[tuple[str, int], list[Recording]] = {}
    steers: list[tuple[Recording, Recording]] = []
    now: dict[str | None, Recording] = {}  # the turn that each session is in: sessions may take turns
    owner: dict[str, Recording] = {}
    for cell in cells:
        noted = about(cell)
        kind, session = noted.get("kind"), noted.get("session")
        if noted.get("replaced"):
            continue
        if kind in ("prompt", "steer", "follow_up") and "hash" in noted and "prompt" in noted:
            keys = ("prompt", "hash", "n", "caller", "cell", "session")
            new = Recording(**{key: noted[key] for key in keys if key in noted}, undone=bool(noted.get("undone")))
            new.noted = dict(noted)
            if kind == "prompt":
                now[session] = new
            elif session in now:  # in a replay the run is over by then: the text finds the answer that is there
                steers.append((new, now[session]))
            turns.append(new)
            calls.setdefault((new.hash, new.n), []).append(new)
        turn = now.get(session)
        if turn is None or not noted:
            continue
        owner[cell["id"]] = turn
        turn.cells.append(cell["id"])
        if noted.get("undone"):  # with its answer, a call that stayed is gone too
            turn.undone, turn.answer = True, None
        elif cell["cell_type"] == "code" and kind == "code" and not ("by" in noted and turn.noted.get("undone")):
            output = _notebook.printed(cell)
            step = {"source": cell["source"], "failed": failed(cell), "output": output, "value": noted.get("value")}
            turn.steps.append(step)
        elif kind == "text":
            turn.steps.append({"text": cell["source"]})
        elif kind == "answer":
            turn.answer, turn.model = noted.get("text", cell["source"]), noted.get("model")
            turn.noted["cost"] = noted.get("cost")
        elif kind == "team":
            turn.team, turn.noted["cost"] = True, noted.get("cost")
        elif kind == "verdict":
            turn.verdict = noted
        elif kind == "agent":
            steps = noted.get("code", [])
            agent = Recording(noted["prompt"], noted["hash"], steps=steps, answer=noted.get("text"), is_agent=True)
            agent.team, agent.noted = bool(noted.get("team")), noted
            turn.agents.append(agent)
    for steer, turn in steers:
        steer.answer, steer.undone = turn.answer, turn.undone
    bare = [{key: x for key, x in cell.items() if key != "outputs"} for cell in cells]
    return _Index(bare, turns, owner, calls)


# ---------------------------------------------------------------- playing a turn


def play(recording: Recording, ns: dict[str, Any]) -> Session:
    """Run the code of a recorded turn, in a session that is done then and has the recorded answer.

    The code of a sub-agent gets a namespace of its own above `ns`, as it did, and keeps that. A ReplayError says that
    code fails now that ran in the recording.
    """
    from . import _ui
    from ._session import Session
    from ._workspace import Layer

    scope, agents, layer = _scope.get(), list(recording.agents), None
    if scope and scope.agents is not None and recording.is_agent:
        agents = scope.agents  # its own sub-agents are there too
        layer = next((layer for layer in scope.layers if layer.ns is ns), None)
        if layer:
            layer.refresh()
        else:
            layer = Layer(ns)
            scope.layers.append(layer)
    session = Session(layer.ns if layer else ns, model=recording.model, kind="replayed", layer=layer)
    _answer(session, _ui.QuietUI() if recording.is_agent else _ui.pick(session), recording, agents)
    return session


def answered(session: Any) -> bool:
    """Answer a prepared session from a recording: one agent, or a team with its members, whose prompts wait in them.

    Each member's code runs in the member's own names, so it finds the element that it was given. Returns False when the
    models are to be asked, and raises as `lookup()` and `play()` do.
    """
    from . import _ui
    from ._workspace import caller_frame

    replay, scope = session.settings.get("replay") or _config.get("replay"), _scope.get()
    if _lane.in_agent() or replay not in ("auto", "replay"):
        return False
    members, frame = dict(getattr(session, "members", {})), caller_frame()
    wanted = {name: prompt_hash(member._queue[0].text) for name, member in members.items()}

    def of(turn: Recording) -> list[Recording]:
        return turn.agents if scope is None or scope.agents is None else scope.agents

    def of_member(name: str, agents: list[Recording]) -> Recording | None:
        options = {**members[name].settings, "mode": members[name].mode}
        there = (x for x in agents if (x.noted.get("name"), x.hash) == (name, wanted[name]))
        return next((agent for agent in there if _fits(agent, options)), None)

    def fits(turn: Recording) -> bool:
        whole = turn.undone or all(of_member(name, of(turn)) for name in members)
        return whole and _fits(turn, {**session.settings, "mode": session.mode})

    with _config.override(replay=replay), session._at_home(frame):
        recording = _lookup(session._queue[0].text, frame.f_code.co_filename, fits)
        if recording is None:
            return False
        agents = of(recording) if recording.is_agent else list(recording.agents)
        for name, member in members.items():
            if agent := of_member(name, agents):
                agents.remove(agent)
                session.apart(name, partial(_answer, member, _ui.QuietUI(), agent, agents))
        _answer(session, session.front_end(), recording, agents)
        if bad := {name: member.status for name, member in members.items() if member.status != "done"}:
            session.status, session.reason = next(iter(bad.values())), unfinished(bad, len(members))
    return True


def unfinished(bad: Mapping[str, str], size: int) -> str:
    """Why a team did not finish: `bad` has the status of each member that did not."""
    named = ", ".join(f"{name} ({ended})" for name, ended in bad.items())
    return f"{len(bad)} of {size} sub-agents did not finish: {named}"


def _answer(session: Session, ui: UI, recording: Recording, agents: list[Recording]) -> None:
    """Take a recorded turn as the next one of a session. `agents` answer the calls of its code."""
    from . import _store

    tell(session, ui, "session_start", reason="replay")
    session.runs += 1  # else the call would be taken back, as one that was refused
    session._queue.clear()
    if recording.undone and not recording.steps:
        tell(session, ui, "notice", text=UNDONE_TEXT.format(recording.title), level="info")
        action = "skipped"
    else:
        action = "replayed"
        session._starts.append(len(session.messages))
        meta: dict[str, Any] = {"kind": "prompt"}
        if recording.file and recording.cells:  # for the notebook of a session that goes on from here
            meta["recorded"] = [str(recording.file), recording.cells[0]]
        session.messages.append(Message("user", [Text(recording.prompt)], meta=meta))
        try:
            with _within(_Scope(agents=agents)):
                for step in recording.steps:
                    _step(session, ui, step, recording)
        except BaseException as error:  # else the call that broke off would be shown as running for good
            status = "aborted" if isinstance(error, KeyboardInterrupt) else "error"
            _show(session, ui, "run_end", status=status, reason=None)
            if isinstance(error, KeyboardInterrupt):
                raise _stopped(error, ui) from None
            raise
        if recording.answer is not None:
            answer = Message("assistant", [Text(recording.answer)], stop_reason="stop")
            session.messages.append(answer)
            tell(session, ui, "text", delta=recording.answer)
            tell(session, ui, "message", message=answer)
    session.status = recording.noted.get("status", "done")
    tell(session, ui, "run_end", status=session.status, reason=None)
    if not recording.is_agent:
        played.set(recording)
        _store.remember(session)
        if (scope := _scope.get()) and scope.result:
            scope.result.rows.append({"prompt": recording.prompt, "action": action})


def _stopped(error: KeyboardInterrupt, ui: UI) -> KeyboardInterrupt:
    """What a stopped replay raises: in a notebook what a live run does. Where it hit is of no use to the person."""
    from ._jupyter import NotebookUI, Stopped

    return Stopped("The run was stopped.") if isinstance(ui, NotebookUI) else error.with_traceback(None)


def _step(session: Session, ui: UI, step: dict[str, Any], recording: Recording) -> None:
    """Run one piece of code, and tell the model's side of the conversation about it."""
    if "source" not in step:
        session.messages.append(Message("assistant", [Text(step["text"])], stop_reason="stop"))
        _show(session, ui, "text", delta=step["text"])
        _show(session, ui, "message", message=session.messages[-1])
        return
    returned: list[Any] = []
    call = ToolCall(f"call_{secrets.token_hex(8)}", "python", {"code": step["source"]})
    _show(session, ui, "tool_start", id=call.id, name="python", args=call.args, preview=_tools._preview(call.args))
    token = replayed.set(returned)
    try:
        what = f'The code recorded for "{recording.title}"'
        result = _run(step["source"], session.ns, what, fails=step["failed"], prefix=_lane.CODE_PREFIX)
    finally:
        replayed.reset(token)
    now = ToolResult([Text(redact(result.output)), *result.images], is_error=result.status != "ok", value=result)
    _show(session, ui, "tool_end", id=call.id, name="python", result=now, elapsed=result.elapsed, refused=False)
    session._names.update(result.changes.added, result.changes.modified)
    said = session.messages.pop().content if session.messages[-1].role == "assistant" else []
    output = [Text((step["output"] or "[no output]") + "\n[Error; side effects may have occurred.]" * step["failed"])]
    session.messages += [
        Message("assistant", [*said, call], stop_reason="tool_use"),
        Message("tool", [*output], tool_call_id=call.id, tool_name="python", is_error=step["failed"]),
    ]
    if step.get("value") and returned:
        session.value, session._valued = returned[-1], len(session.messages)


def _run(
    source: str,
    ns: dict[str, Any],
    what: str,
    *,
    fails: bool = False,
    show: Callable[[str], None] | None = None,
    prefix: str = _lane.PERSON_PREFIX,
) -> Any:
    """Evaluate code; `prefix` says whose it is. An error that the recording does not have ends the replay."""
    from . import _evaluate

    result = _evaluate.evaluate(source, ns, on_output=show, prefix=prefix)
    error = result.error
    if error is None or fails or (isinstance(error, SystemExit) and not error.code):
        return result
    if isinstance(error, ReplayError):
        raise error
    raise ReplayError(
        f"{what} failed: {type(error).__name__}: {error}",
        hint="A replay needs the objects, files and packages that were there when it was recorded.",
    ) from error


def tell(session: Session, ui: UI, type: str, **data: Any) -> None:
    """Tell the listeners, the hooks and the front end of something that happens outside a run."""
    session.emit(type, **data)
    _show(session, ui, type, **data)


def _show(session: Session, ui: UI, type: str, **data: Any) -> None:
    """Show a step of a recorded turn as it was shown, without the hooks: they are for what a model does."""
    ui.emit(Event(type, session.id, session.turns, data))


# ---------------------------------------------------------------- public


def replay(
    path: str | os.PathLike[str], ns: dict[str, Any] | None = None, *, live: bool = False, model: Any = None
) -> ReplayResult:
    """Run a recording again: its code, in order, in your namespace, without asking a model.

    The code does again what it did: it writes files and starts programs without asking. A script or notebook that calls
    `peter()` runs as a whole, and its calls are answered from the file of `record()` or from the sessions it made.

    Args:
        path: A recording, or a script or notebook with `peter()` calls: .ipynb, .py or .qmd.
        ns: The namespace. The default is the caller's.
        live: Ask the model each prompt again. A recording says which model, and in which mode; it is not asked in a mode
            that is less strict than your usual one.
        model: The model for `live`, also for calls that name one.

    Returns:
        What was done with each prompt.

    Raises:
        ReplayError: A call has no recorded answer, or code fails that did not fail before.
        ConfigError: The file cannot be read.

    Examples:
        >>> pyptr.replay("analysis.ipynb")
        analysis.ipynb: 3 replayed
        Objects: fit, mice
    """
    from . import _ui
    from ._session import working_for
    from ._workspace import caller_frame, has_locals, of_frame

    file, frame = Path(path).expanduser().absolute(), caller_frame()
    inside = ns is None and has_locals(frame)
    ns = of_frame(frame) if ns is None else ns
    result, before = ReplayResult(file), dict(ns)
    mode = "live" if live else "replay"
    cells = _notebook.read(file)
    recorded = _notebook.is_recording(cells)
    home = working_for(frame, ns) if inside else nullcontext()
    with _config.override(replay=mode, model=model if isinstance(model, str) else None), home:
        try:
            if recorded:
                _replay_recording(file, ns, result, {} if live else None, model)
            else:
                _replay_calls(file, cells, ns, result, model)
        except KeyboardInterrupt as error:
            raise _stopped(error, _ui.pick(None)) from None
    new = {name: x for name, x in ns.items() if before.get(name, before) is not x}
    result.objects = {
        name: x for name, x in new.items() if name[0] != "_" and name != "peter" and not isinstance(x, ModuleType)
    }
    return result


def _replay_recording(
    file: Path,
    ns: dict[str, Any],
    result: ReplayResult,
    sessions: dict[str, Session] | None,
    model: Any = None,
    upto: float = float("inf"),
) -> None:
    """Run a recording, up to a number of turns. With `sessions`, by their recorded ids, the model is asked again."""
    from . import _ui
    from ._store import ID

    cells, recorded, owner, _ = _indexed(file)
    if sessions is not None and any(turn.team or "harness" in turn.noted for turn in recorded):
        raise ReplayError(
            f"{file.name} has a call with a harness or a team, which cannot be asked again from the recording.",
            hint='Run the script or notebook that made the call, with replay="live".',
        )
    scopes: dict[int, _Scope] = {}
    for cell in cells:
        noted, turn = about(cell), owner.get(cell["id"])
        kind, above = noted.get("kind"), str(noted.get("parent", ""))
        if kind == "prompt" and not noted.get("undone") and noted.get("turn", 0) > upto:  # an undone one is no turn
            break
        if ID.fullmatch(above):  # a fork: what it was forked from may be in a file of its own
            if all(about(other).get("session") != above for other in cells):
                for origin in file.parent.glob(f"*_{above}.ipynb"):
                    _replay_recording(origin, ns, result, sessions, model, noted.get("turn", 0))
            if sessions and above in sessions:
                sessions[noted["session"]] = sessions[above].fork(noted.get("turn"), share=True)
        if kind == "prompt" and turn:
            skipped = turn.team or (turn.undone and not turn.steps)
            action = "skipped" if skipped else "replayed" if sessions is None else "ran"
            if turn.team and not turn.undone:
                about_it = {"text": TEAM_TEXT.format(turn.title), "level": "warn"}
                _ui.pick(None).emit(Event("notice", data=about_it))
            result.rows.append({"prompt": turn.prompt, "action": action})
        if sessions is not None and turn and kind in ("prompt", "follow_up") and not noted.get("undone"):
            sessions[noted["session"]] = _ask_again(noted, ns, sessions.get(noted["session"]), model)
        elif cell["cell_type"] == "code" and not (sessions is not None and _notebook.by_model(cell)):
            what = f'The code recorded for "{turn.title}"' if turn else "A cell that you added"
            scope = scopes.setdefault(id(turn), _Scope(agents=list(turn.agents) if turn else None))
            with _within(scope):
                prefix = _lane.CODE_PREFIX if _notebook.by_model(cell) else _lane.PERSON_PREFIX
                _run(cell["source"], ns, what, fails=failed(cell), prefix=prefix)


def _ask_again(noted: Mapping[str, Any], ns: dict[str, Any], session: Session | None, model: Any) -> Session:
    """Send a recorded prompt again, as it was sent."""
    from ._gate import MODES
    from ._gateway import peter
    from ._session import stricter

    options: dict[str, Any] = {key: noted.get(key) for key in ("model", "mode", "thinking")}
    if model is not None:
        options["model"] = model
    usual = _config.get("mode")  # the file may be somebody else's
    options["mode"] = stricter(options["mode"], usual) if options["mode"] in MODES else usual
    options |= {"ns": ns, "system": noted.get("system")} if session is None else {"session": session}
    session = peter(noted["prompt"], run=False, **options)
    session.state["attached"] = {name: ns[name] for name in noted.get("attached", ()) if name in ns}
    return session.go()


def model_of_replay() -> Any:
    """The model that the calls of a script are asked with, whatever they name: the `model=` of `replay()`, or None."""
    scope = _scope.get()
    return scope.model if scope else None


def turns(path: str | os.PathLike[str] | None = None) -> list[dict[str, Any]]:
    """List the prompts in a recording, without running anything.

    Args:
        path: The recording. The default is the file of `record()`.

    Returns:
        One dict for each prompt: `prompt`, `status`, `time`, `model`, `mode`, `harness` (its id) and `cost` in USD. The
        status is recorded, undone, or unfinished: then a call asks the model again.

    Raises:
        ConfigError: There is no such recording.

    Examples:
        >>> rows = pyptr.turns("analysis.ipynb")
        >>> [row["prompt"] for row in rows if row["status"] == "unfinished"]
    """
    file = Path(path).expanduser().absolute() if path is not None else _notebook.bound()
    if file is None:
        raise ConfigError("There is no recording to list.", hint="Give its path.")
    cells, rows = _notebook.read(file), _text.Listing()
    if not _notebook.is_recording(cells):
        raise ConfigError(f"{file.name} is not a pyptr recording.")
    for turn in _index(cells).turns:
        status = "undone" if turn.undone else "recorded" if turn.finished else "unfinished"
        about_it = {key: turn.noted.get(key) for key in ("mode", "harness", "cost")}
        when, model = turn.noted.get("ts"), turn.model or turn.noted.get("model")
        rows.append({"prompt": turn.prompt, "status": status, "time": when, "model": model, **about_it})
    return rows


def _replay_calls(file: Path, cells: list[Cell], ns: dict[str, Any], result: ReplayResult, model: Any) -> None:
    """Run a script, or the code cells of a notebook. What it prints is shown."""
    from . import _evaluate

    def print_out(text: str) -> None:
        _evaluate.real_stdout().write(text)

    script = file.suffix == ".py"
    _made.pop((file.name, None), None)  # it runs from its start
    if script:
        cells = [{"cell_type": "code", "source": file.read_text(encoding="utf-8-sig")}]
    with as_document(file, ns):
        for cell in cells:
            if cell["cell_type"] == "code":
                scope = _Scope(file.name, None if script else prompt_hash(cell["source"]), result=result, model=model)
                with _within(scope):
                    _run(cell["source"], ns, file.name, fails=failed(cell), show=print_out)


@contextmanager
def as_document(file: Path, ns: dict[str, Any]) -> Iterator[None]:
    """In the block, code in a namespace is that of a script or notebook: it may import what is beside the file."""
    folder, script = str(file.parent), file.suffix == ".py"
    before: dict[str, Any] = {name: ns[name] for name in ("__name__", "__file__") if name in ns}
    if script:
        ns.update(__name__="__main__", __file__=str(file))
    sys.path.insert(0, folder)
    try:
        yield
    finally:
        with suppress(ValueError):
            sys.path.remove(folder)
        if script:
            for name in ("__name__", "__file__"):
                ns.pop(name, None)
            ns.update(before)
