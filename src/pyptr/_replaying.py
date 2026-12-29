"""Replay: run what a recording holds, and answer `peter()` calls from it, without a model."""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from . import _config, _notebook
from ._errors import ConfigError, ReplayError
from ._notebook import Cell, about, failed, prompt_hash
from ._types import Event, Message, Text, ToolCall

if TYPE_CHECKING:
    from ._session import Session
    from ._types import UI
    from ._workspace import Layer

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
    verdict: dict[str, Any] | None = None  # of the judge of a loop

    @property
    def title(self) -> str:
        line = " ".join(self.prompt.split())
        return line if len(line) <= 60 else line[:57] + "..."


@dataclass
class ReplayResult:
    """What `replay()` did. `rows` has one dict for each prompt: `prompt` and `action`, which is replayed (its code ran
    again), ran (a model was asked) or skipped (it was undone). `objects` holds what the code made, by name."""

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
    agents: list[Recording] | None = None  # of the turn that runs; its calls are answered from here only
    layers: list[Layer] = field(default_factory=list)  # the namespaces of its sub-agents


_Index = tuple[list[Cell], list[Recording], dict[str, Recording]]
_indexes: dict[Path, tuple[tuple[int, int], _Index]] = {}  # of recordings, by file, with its time and size
_scope: ContextVar[_Scope | None] = ContextVar("pyptr_replay", default=None)
played: ContextVar[Recording | None] = ContextVar("pyptr_played", default=None)  # the last turn that was replayed
_counts: dict[Any, int] = {}  # of prompts, by where they come from
_cells: set[str] = set()  # the notebook cells of this kernel that made calls, by their text
_lock = threading.Lock()  # for what is counted and taken here: recorded code may start sub-agents from threads
_missed: dict[str, list[dict[str, Any]]] = {}  # places of calls that no recording answered: they are recorded next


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
    _counts.clear()
    _missed.clear()


def place(prompt: str) -> dict[str, Any]:
    """What a prompt that is being recorded will be found by."""
    from ._workspace import caller_frame

    waiting = _missed.get(prompt_hash(prompt))
    found = waiting.pop(0) if waiting else _place(prompt, caller_frame().f_code.co_filename)
    if (scope := _scope.get()) and scope.result:
        scope.result.rows.append({"prompt": prompt, "action": "ran"})
    return found


def _place(prompt: str, frame_key: str) -> dict[str, Any]:
    """The hash of the prompt, how often it came before in this run of the script or cell, and where from."""
    scope, tick, cell = _scope.get(), 0, None
    shell = getattr(sys.modules.get("IPython"), "get_ipython", lambda: None)()
    caller: str | None = "<console>" if frame_key.startswith("<") else os.path.basename(frame_key)
    if scope:
        caller, cell = scope.caller, scope.cell
    elif shell is not None:
        name, tick = _notebook.open_notebook(), shell.execution_count
        caller = name.name if name else "<console>"
        cell = prompt_hash((shell.history_manager.input_hist_raw or [""])[-1])
        _cells.add(cell)
    counts, key = scope.counts if scope else _counts, prompt_hash(prompt)
    with _lock:
        n = counts[tick, key] = counts.get((tick, key), -1) + 1
    return {"hash": key, "n": n, "caller": caller, "cell": cell}


def lookup(prompt: str, frame_key: str) -> Recording | None:
    """The recorded turn for a call: by its prompt, and by how many calls with that prompt came before.

    It comes from the file of `record()`. In the mode "replay" without such a file, it comes from the last sessions that
    the same script or notebook made in this project.

    Args:
        prompt: The prompt of the call.
        frame_key: The file name of the code that makes the call.

    Returns:
        The turn, or None: ask the model.

    Raises:
        ReplayError: There is none, and the mode is "replay".
    """
    strict, scope = _config.get("replay") == "replay", _scope.get()
    if scope and scope.agents is not None:
        key = prompt_hash(prompt)
        with _lock:
            at = next((i for i, turn in enumerate(scope.agents) if turn.hash == key), None)
            found = None if at is None else scope.agents.pop(at)
        where: dict[str, Any] = {}
        near = False
    else:
        where = _place(prompt, frame_key)
        found, near = _find(where, strict)
    if found and (found.undone or found.answer is not None):
        return found
    if strict:
        if found:
            why = "was recorded, but its run did not finish"
        elif near:
            why = "has no recorded answer. The prompt may have changed since the recording"
        else:
            why = "has no recorded answer"
        title = Recording(prompt, "").title
        raise ReplayError(f'The call peter("{title}") {why}.', hint='To ask the model and record it: replay="live".')
    if where:
        _missed.setdefault(where["hash"], []).append(where)
    return None


def _find(where: Mapping[str, Any], strict: bool) -> tuple[Recording | None, bool]:
    """The last turn that fits, and whether the same caller has other turns."""
    file, near = _notebook.bound(), False
    files = ([file] if file.exists() else []) if file else _notebook.recordings() if strict else []
    for path in files:
        try:
            turns = _indexed(path)[1]
        except ConfigError:  # it is broken, and the recorder says so when it writes
            if strict:
                raise
            continue
        own = [turn for turn in turns if turn.caller == where["caller"]]
        near = near or bool(own)
        found = [turn for turn in (turns if file else own) if (turn.hash, turn.n) == (where["hash"], where["n"])]
        exact = [turn for turn in found if (turn.caller, turn.cell) == (where["caller"], where["cell"])]
        # A cell that was edited since is found by its prompt. A turn of a cell that ran here is not for another cell.
        if found := exact or [turn for turn in found if turn.cell not in _cells]:
            return found[-1], near
    return None, near


def _indexed(path: Path) -> _Index:
    """The cells of a recording, its turns, and the turn of each cell by the cell's id. The last state is kept."""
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
    steers: list[tuple[Recording, Recording]] = []
    now: dict[str | None, Recording] = {}  # the turn that each session is in: sessions may take turns
    owner: dict[str, Recording] = {}
    for cell in cells:
        noted = about(cell)
        kind, session = noted.get("kind"), noted.get("session")
        if kind in ("prompt", "steer", "follow_up") and "hash" in noted and "prompt" in noted:
            keys = ("prompt", "hash", "n", "caller", "cell", "session")
            new = Recording(**{key: noted[key] for key in keys if key in noted}, undone=bool(noted.get("undone")))
            if kind == "prompt":
                now[session] = new
            elif session in now:  # in a replay the run is over by then: the text finds the answer that is there
                steers.append((new, now[session]))
            turns.append(new)
        turn = now.get(session)
        if turn is None or not noted:
            continue
        owner[cell["id"]] = turn
        if noted.get("undone"):  # with its answer, a call that stayed is gone too
            turn.undone, turn.answer = True, None
        elif cell["cell_type"] == "code" and kind == "code":
            output = _notebook.printed(cell)
            step = {"source": cell["source"], "failed": failed(cell), "output": output, "value": noted.get("value")}
            turn.steps.append(step)
        elif kind == "text":
            turn.steps.append({"text": cell["source"]})
        elif kind == "answer":
            turn.answer, turn.model = noted.get("text", cell["source"]), noted.get("model")
        elif kind == "verdict":
            turn.verdict = noted
        elif kind == "agent":
            steps = noted.get("code", [])
            agent = Recording(noted["prompt"], noted["hash"], steps=steps, answer=noted.get("text"), is_agent=True)
            turn.agents.append(agent)
    for steer, turn in steers:
        steer.answer, steer.undone = turn.answer, turn.undone
    return [{key: x for key, x in cell.items() if key != "outputs"} for cell in cells], turns, owner


# ---------------------------------------------------------------- playing a turn


def play(recording: Recording, ns: dict[str, Any]) -> Session:
    """Run the code of a recorded turn. No model is asked.

    Args:
        recording: What `lookup()` found.
        ns: The namespace. The code of a sub-agent gets one of its own above it, as it did, and keeps that.

    Returns:
        A session that is done, with the recorded answer.

    Raises:
        ReplayError: Code that ran in the recording fails now.
    """
    from . import _store, _ui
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
    ui = _ui.QuietUI() if recording.is_agent else _ui.pick(session)
    tell(session, ui, "session_start", reason="replay")
    if recording.undone and not recording.steps:
        tell(session, ui, "notice", text=UNDONE_TEXT.format(recording.title), level="info")
        action = "skipped"
    else:
        action = "replayed"
        session._starts = [0]
        session.messages = [Message("user", [Text(recording.prompt)], meta={"kind": "prompt"})]
        with _within(_Scope(agents=agents)):
            for step in recording.steps:
                _step(session, step, recording)
        if recording.answer is not None:
            answer = Message("assistant", [Text(recording.answer)], stop_reason="stop")
            session.messages.append(answer)
            tell(session, ui, "text", delta=recording.answer)
            tell(session, ui, "message", message=answer)
    session.status = "done"
    tell(session, ui, "run_end", status="done", reason=None)
    if not recording.is_agent:
        played.set(recording)
        _store.remember(session)
        if scope and scope.result:
            scope.result.rows.append({"prompt": recording.prompt, "action": action})
    return session


def _step(session: Session, step: dict[str, Any], recording: Recording) -> None:
    """Run one piece of code, and tell the model's side of the conversation about it."""
    if "source" not in step:
        session.messages.append(Message("assistant", [Text(step["text"])], stop_reason="stop"))
        return
    result = _run(step["source"], session.ns, f'The code recorded for "{recording.title}"', fails=step["failed"])
    session._names.update(result.changes.added, result.changes.modified)
    if value := step.get("value"):
        session.value = session.ns.get(value["name"], result.value)
    call = ToolCall(f"call_{len(session.messages)}", "python", {"code": step["source"]})
    said = session.messages.pop().content if session.messages[-1].role == "assistant" else []
    output = [Text(step["output"] or "[no output]")]
    session.messages += [
        Message("assistant", [*said, call], stop_reason="tool_use"),
        Message("tool", [*output], tool_call_id=call.id, tool_name="python", is_error=step["failed"]),
    ]


def _run(
    source: str, ns: dict[str, Any], what: str, *, fails: bool = False, show: Callable[[str], None] | None = None
) -> Any:
    """Evaluate code. An error that the recording does not have ends the replay."""
    from . import _evaluate

    result = _evaluate.evaluate(source, ns, on_output=show)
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
    ui.emit(Event(type, session.id, session.turns, data))


# ---------------------------------------------------------------- public


def replay(
    path: str | os.PathLike[str], ns: dict[str, Any] | None = None, live: bool = False, model: Any = None
) -> ReplayResult:
    """Run a recording again: its code, in order, in your namespace, without asking a model.

    The code does again what it did: it writes files and starts programs without asking. A script or notebook that calls
    `peter()` runs as a whole, and its calls are answered from the file of `record()` or from the sessions it made.

    Args:
        path: A recording, or a script or notebook with `peter()` calls: .ipynb, .py or .qmd.
        ns: The namespace. The default is the caller's.
        live: Ask the model each prompt again.
        model: The model for `live`.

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
    from ._session import working_for
    from ._workspace import caller_frame, of_frame

    file, frame = Path(path).expanduser().absolute(), caller_frame()
    inside = ns is None and frame.f_locals is not frame.f_globals
    ns = of_frame(frame) if ns is None else ns
    result, before = ReplayResult(file), dict(ns)
    mode = "live" if live else "replay"
    cells = _notebook.read(file)
    recorded = _notebook.is_recording(cells)
    home = working_for(frame, ns) if inside else nullcontext()
    with _config.override(replay=mode, model=None if recorded else model), home:
        if recorded:
            _replay_recording(file, ns, result, live, model)
        else:
            _replay_calls(file, cells, ns, result)
    new = {name: x for name, x in ns.items() if before.get(name, before) is not x}
    result.objects = {
        name: x for name, x in new.items() if name[0] != "_" and name != "peter" and not isinstance(x, ModuleType)
    }
    return result


def _replay_recording(file: Path, ns: dict[str, Any], result: ReplayResult, live: bool, model: Any) -> None:
    from ._gateway import peter

    cells, _, owner = _indexed(file)
    scopes: dict[int, _Scope] = {}
    sessions: dict[str | None, Session] = {}
    for cell in cells:
        kind, turn = about(cell).get("kind"), owner.get(cell["id"])
        if kind == "prompt" and turn:
            action = "skipped" if turn.undone and not turn.steps else "ran" if live else "replayed"
            result.rows.append({"prompt": turn.prompt, "action": action})
        if live and turn and kind in ("prompt", "follow_up") and not about(cell).get("undone"):
            session, prompt = sessions.get(turn.session), about(cell)["prompt"]
            go_on = {"session": session} if session is not None else {"ns": ns, "model": model}
            sessions[turn.session] = peter(prompt, **go_on)
        elif cell["cell_type"] == "code" and not (live and kind == "code"):
            what = f'The code recorded for "{turn.title}"' if turn else "A cell that you added"
            scope = scopes.setdefault(id(turn), _Scope(agents=list(turn.agents) if turn else None))
            with _within(scope):
                _run(cell["source"], ns, what, fails=failed(cell))


def _replay_calls(file: Path, cells: list[Cell], ns: dict[str, Any], result: ReplayResult) -> None:
    """Run a script, or the code cells of a notebook. What it prints is shown."""
    from . import _evaluate

    def print_out(text: str) -> None:
        _evaluate.real_stdout().write(text)

    script, folder = file.suffix == ".py", str(file.parent)
    before: dict[str, Any] = {name: ns[name] for name in ("__name__", "__file__") if name in ns}
    if script:
        cells = [{"cell_type": "code", "source": file.read_text(encoding="utf-8-sig")}]
        ns.update(__name__="__main__", __file__=str(file))
    sys.path.insert(0, folder)  # as Python and Jupyter do: it may import what is beside it
    try:
        for cell in cells:
            if cell["cell_type"] == "code":
                scope = _Scope(file.name, None if script else prompt_hash(cell["source"]), result=result)
                with _within(scope):
                    _run(cell["source"], ns, file.name, fails=failed(cell), show=print_out)
    finally:
        with suppress(ValueError):
            sys.path.remove(folder)
        if script:
            del ns["__name__"], ns["__file__"]
            ns.update(before)
