"""The MCP server: other agents work in this Python session, on the objects that are already there."""

from __future__ import annotations

import atexit
import base64
import contextvars
import hmac
import json
import os
import re
import secrets
import signal
import socket
import stat
import sys
import threading
import time
from bisect import bisect_right
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import TYPE_CHECKING, Any, cast

from .. import _config, _lane
from .._errors import ConfigError, PermissionDenied, PyptrError
from .._redact import is_secret_name, redact, register_secret
from .._text import middle
from .._types import Image, Message, ModelInfo, Text, Tool, ToolCall, ToolResult
from .client import LEGACY, META, MODERN, _client_info, _encoded

if TYPE_CHECKING:
    from .._session import Session

BUSY = 5.0  # seconds a call waits for the main thread
LIMIT = 280.0  # seconds a call may run unless it asks for more: clients give up at about 300
MOST = 3600.0
SERVED = ("plan", "manual", "edits", "auto")  # never yolo
GRACE = 10.0  # seconds for code to stop at its limit
BODY = 64 * 1024 * 1024
RECORD = re.compile(r"serve-(\d{1,10})\.json")
_RESULT = 4000  # tokens of a listing, a history or a description
_ON_MAIN = ("inspect", "python")  # the others answer at once, whatever the session does

INSTRUCTIONS = (
    "These tools work inside a Python session, with the user's data already loaded. Objects persist and belong to the "
    "user. Look with inspect before computing, never reload data that is in memory, change objects in place under "
    "their names, and print compact summaries instead of whole objects. Every result begins with the session it came "
    "from: never mix objects of two sessions, and when several are listed, ask the user which one to use. The user's "
    "permission settings decide every call: when one is refused, tell the user once what the refusal says they can do, "
    "and do not reword the code to get around it. Do not run Python in a shell for this work: a new process does not "
    "have the objects. Keep calls under four minutes, and do not run a call that timed out again before you have "
    "checked what it did. Calls are recorded in the session's history and notebook. To set pyptr up for the user, call "
    "setup_guide first."
)
NOBODY_TEXT = (
    "Nobody can approve it while pyptr serves other agents. Tell the user: they can run it themselves, or allow it "
    'with pyptr.permissions(allow="...").'
)
LOOSER_TEXT = ' To allow changes in general, they can serve again with mode="auto".'
STUCK_TEXT = (
    "The code did not stop at its time limit of {:g} s and still runs. Do not run it again; the user can stop it."
)
MODEL_TEXT = "Model code cannot start or stop the server: only the user decides who may work here."
SERVED_TEXT = "Another agent works in this session through pyptr's MCP server. Its calls and their results follow."
SETUP_TEXT = """\
How to set pyptr up for the user, so that they can call peter():

1. Ask the user which provider to use, and whether prompts and session context may be sent to it. --ack records their \
consent: pass it only after they said yes to you.
2. Never ask for a key, and never read, print or pass one on. The user saves the key in a file; you only need its path.
3. Run this in a shell, not with the python tool, which may not change settings:

   pyptr setup anthropic --key ~/keys/anthropic.txt --ack

   It checks the key with the provider and stores it on this computer. When the shell does not find pyptr, run
   {python} -m pyptr setup ...

Without --key and --ack the user runs the same command in a terminal and answers its questions. Open Python sessions \
use the new key at once.

Ready now: {ready}.
Others: {others}.

To let you work on their objects, the user runs in their Python session: import pyptr; pyptr.serve()"""


# ---------------------------------------------------------------- the main thread


class _Busy(Exception):
    """The main thread did not become free. The function was not run and never will be."""


class _Job:
    """A function for the main thread. It runs once, or never."""

    def __init__(self, work: Callable[[], ToolResult]) -> None:
        self.work, self.future, self.started = work, Future[ToolResult](), threading.Event()

    def attempt(self) -> None:
        """Run it on the main thread, unless agent code runs somewhere or the prompt is one inside a run."""
        if self.started.is_set() or _foreground() is not None or not _lane.EXEC_LOCK.acquire(False):
            return
        try:
            if not self.future.set_running_or_notify_cancel():
                return
            self.started.set()
            before = signal.signal(signal.SIGINT, signal.default_int_handler)  # an idle kernel ignores the stop button
            try:
                self.future.set_result(contextvars.Context().run(self.work))
            except BaseException as error:
                self.future.set_exception(error)
            finally:
                signal.signal(signal.SIGINT, before or signal.SIG_DFL)
        finally:
            _lane.EXEC_LOCK.release()


_jobs: list[_Job] = []
_queued = threading.Event()


def drain() -> None:
    """Run what served calls wait for. Only for the main thread, when nothing else runs there: front ends call it."""
    for job in list(_jobs):
        job.attempt()


def pump(done: Callable[[], bool]) -> None:
    """Do nothing but serve on this thread until `done()`."""
    while not done():
        _queued.wait(0.5)
        _queued.clear()
        drain()


def _foreground() -> Session | None:
    """The session that a person's call runs on the main thread now, if any."""
    return next((session for session in _running() if session._thread is None), None)


def _on_main(wake: Callable[[], None], work: Callable[[], ToolResult], limit: float, cancel: threading.Event) -> Any:
    """Run `work` on the main thread once it is free, from another thread.

    Raises:
        _Busy: It was not free for `BUSY` seconds. The work will not run.
        TimeoutError: The work did not stop at its limit.
    """
    job = _Job(work)
    _jobs.append(job)
    try:
        end = time.monotonic() + BUSY
        while not job.started.is_set():
            _queued.set()
            with suppress(RuntimeError):  # the event loop of the front end is closed
                wake()
            if job.started.wait(0.1):
                break
            if (cancel.is_set() or time.monotonic() >= end) and job.future.cancel():
                raise _Busy
        return job.future.result(limit + GRACE)
    finally:
        _jobs.remove(job)


def _connect() -> tuple[str, Callable[[], None], Callable[[], None]]:
    """How the main thread is reached when it is idle: the front end, a function that wakes it, one that ends it."""

    def nothing() -> None: ...

    shell: Any = sys.modules["IPython"].get_ipython() if "IPython" in sys.modules else None
    if hasattr(shell, "kernel"):  # its event loop is free between cells
        loop = shell.kernel.io_loop.asyncio_loop
        return "jupyter", lambda: loop.call_soon_threadsafe(drain), nothing
    if getattr(shell, "pt_app", None):  # an event loop that lives only at the prompt

        def wake() -> None:
            app = shell.pt_app.app
            if app.is_running:
                app.loop.call_soon_threadsafe(drain)

        return "ipython", wake, nothing
    if hasattr(sys, "ps1") or sys.flags.interactive:
        return "terminal", nothing, _hook_prompt()
    return "script", nothing, nothing


_hooks: list[Any] = []  # kept for good: Python may be about to call one


def _hook_prompt() -> Callable[[], None]:
    """Have plain Python call `drain()`, about ten times a second while it waits at the prompt."""
    import ctypes

    kind = ctypes.PYFUNCTYPE(ctypes.c_int)
    slot = ctypes.c_void_p.in_dll(ctypes.pythonapi, "PyOS_InputHook")
    before = slot.value
    earlier = kind(before) if before else None  # it keeps plot windows alive

    def hook() -> int:
        drain()
        return earlier() if earlier else 0

    _hooks.append(kind(hook))
    ours = ctypes.cast(_hooks[-1], ctypes.c_void_p).value
    slot.value = ours

    def undo() -> None:
        if slot.value == ours:
            slot.value = before

    return undo


# ---------------------------------------------------------------- the tools


class Target:
    """A namespace that other agents work in, with the tools for it. Its python calls make one pyptr session."""

    def __init__(
        self,
        ns: dict[str, Any],
        *,
        tools: Iterable[str] | None = None,
        mode: str | None = None,
        label: str = "",
        front_end: str = "",
    ) -> None:
        from .._gateway import peter
        from .._session import new_session

        names = list(TOOLS if tools is None else tools)
        if unknown := [name for name in names if name not in TOOLS]:
            raise ConfigError(f"There is no tool {unknown[0]!r} to serve.", hint=f"Tools: {', '.join(TOOLS)}.")
        if mode not in (None, *SERVED):
            raise ConfigError(f"Other agents cannot get the mode {mode!r}.", hint=f"Modes: {', '.join(SERVED)}.")
        self.tools = {name: TOOLS[name] for name in names}
        self.wake: Callable[[], None] = lambda: None
        self.front_end = front_end
        self.label = label or f"Python session {os.getpid()} in {_folder()}"
        configured = _config.get("mode")
        ns.setdefault("peter", peter)
        self.session = new_session(ns=ns, mode=mode or ("auto" if configured == "yolo" else configured), kind="served")
        self._cancels: dict[threading.Event, Any] = {}  # two clients may use the same id

    def call(self, name: str, arguments: Mapping[str, Any], id: Any = None) -> dict[str, Any]:
        """Run a tool and give the result as MCP has it. A failure is a result too."""
        from .._tools import _arguments

        tool, cancel = self.tools[name], threading.Event()
        limit = LIMIT
        try:
            try:
                args = _arguments(tool, dict(arguments))
            except ValueError as error:
                raise ConfigError(f"Invalid arguments for {name}: {error}.") from None
            if name not in _ON_MAIN:
                result = tool.fn(self, **args)
            else:
                if name == "python":
                    given = args.get("timeout") or 0
                    limit = min(given, MOST) if given > 0 else LIMIT
                    args |= {"timeout": limit, "cancel": cancel}
                self._cancels[cancel] = id
                try:
                    result = _on_main(self.wake, lambda: tool.fn(self, **args), limit, cancel)
                finally:
                    del self._cancels[cancel]
        except _Busy:
            result = ToolResult.of(f"The session is busy{self._why()}. Nothing in this call ran.", is_error=True)
        except TimeoutError:
            result = ToolResult.of(STUCK_TEXT.format(limit), is_error=True)
        except KeyboardInterrupt:  # the person pressed Ctrl-C while an object was described
            result = ToolResult.of("Interrupted by the user.", is_error=True)
        except PyptrError as error:
            result = ToolResult.of(str(error), is_error=True)
        blocks: list[dict[str, Any]] = [{"type": "text", "text": f"[{self.label}]\n{redact(result.text)}"}]
        for block in result.content:
            if isinstance(block, Image):
                data = base64.b64encode(block.data).decode()
                blocks.append({"type": "image", "data": data, "mimeType": block.media_type})
        return {"content": blocks, "isError": result.is_error}

    def cancel(self, id: Any = None) -> None:
        """Stop a call that runs or waits; without an id, all of them."""
        for event, key in list(self._cancels.items()):
            if id is None or key == id:
                event.set()

    def _why(self) -> str:
        if self.session._run:
            return ": another call of an agent still runs"
        if (session := _foreground()) is not None:
            return f": session {session.id} runs{_doing(session)}"
        if self.front_end == "script":
            return ": it is a script, which answers this tool only while it waits in pyptr.serve(block=True)"
        return ": the user's code or a background session runs, or a plot window has the prompt"


def _running() -> list[Session]:
    """The sessions of this process that run now, without sub-agents."""
    from .._store import live

    found = [ref() for ref in live.valuerefs()]
    return [session for session in found if session is not None and session._run and session.parent is None]


def _doing(session: Session) -> str:
    """The tool call that a session is running."""
    run = session._run
    id = run.call_id if run else None
    for message in reversed(session.messages[-3:]):
        for call in message.tool_calls:
            if call.id == id:
                line = str(call.args.get("code") or call.args.get("path") or "").strip().partition("\n")[0]
                return f" ({call.name}: {line[:80]})"
    return ""


def _status(target: Target) -> ToolResult:
    from .._store import live

    info, own = _client_info(), target.session
    sessions = [found for ref in live.valuerefs() if (found := ref()) is not None and found.parent is None]
    lines = [
        f"pyptr {info['version']}, Python {sys.version.split()[0]}, {target.front_end}; folder {_folder()}",
        f"Mode {own.mode}; what needs the user's approval is refused",
        f"Default model: {_config.get('model') or 'none is set up'}",
        "Sessions of the user's agent:",
    ]
    for session in sorted(sessions, key=lambda session: session.used):
        if session is not own and session.messages:
            turns = f"{session.turns} turn{'' if session.turns == 1 else 's'}"
            state = f"{session.status}{_doing(session)}"
            lines.append(f"  {session.id}: {state}, {turns}, model {session.model or 'unknown'}, mode {session.mode}")
    if len(lines) == 4:
        lines[3] = "The user's agent has no session here."
    if own._run:
        lines.append(f"A call of an agent runs{_doing(own)}.")
    return ToolResult.of("\n".join(lines))


def _inspect(target: Target, *, names: list[str] | None = None) -> ToolResult:
    from .. import _describe, _workspace

    ns = target.session.ns
    if not names:
        return ToolResult.of(f"{_workspace.environment_block()}\n{_workspace.workspace_block(ns, budget=2000)}")
    parts, missing = [], [name for name in names if name not in ns]
    for name in names:
        if name in ns:
            hidden = is_secret_name(name) and isinstance(ns[name], str | bytes)
            parts.append(f"{name}: {'[a secret]' if hidden else _describe.describe(ns[name], budget=300)}")
    if missing:
        parts.append(f"Not in the namespace: {', '.join(missing)}.")
    return ToolResult.of(middle(redact("\n\n".join(parts)), _RESULT)[0], is_error=len(missing) == len(names))


class _NoModel:
    """The provider of a run in which no model is asked."""

    name = "mcp"


_ROUTE: Any = (_NoModel(), ModelInfo("mcp", "client", images=True, local=True), None)


def _python(target: Target, *, code: str, timeout: float, cancel: threading.Event) -> ToolResult:
    """Run code as a call of the model in the target's session: gate, undo, recording and hooks are the same."""
    from .. import _prompt, _store
    from .._loop import Run
    from .._session import is_answer
    from .._ui import QuietUI

    session = target.session
    with _config.override(noninteractive_ask="deny", replay="off"):
        route, session.route = session.route, _ROUTE
        try:
            run = Run(session, QuietUI())
        finally:
            session.route = route
        run.cancel = cancel
        session._run, session.status, session.reason = run, "running", None
        try:
            _store.remember(session)
            session.open()
            session.emit("run_start")
            messages = session.messages
            if not messages or is_answer(messages[-1]):  # what a later prompt to this session builds on
                with run.active():
                    blocks = [*(() if messages else _prompt.first_blocks(run)), *_prompt.turn_blocks(run)]
                session._starts.append(len(messages))
                run._add(Message("user", [*blocks, Text(SERVED_TEXT)], meta={"kind": "operator"}))
            session.checkpoints.position = len(messages)
            call = ToolCall(f"mcp_{secrets.token_hex(6)}", "python", {"code": code})
            run._add(Message("assistant", [call], "mcp", "client", stop_reason="tool_use"))
            timed = ToolCall(call.id, "python", {"code": code, "timeout": timeout})
            try:
                result = run._call(timed)
            except KeyboardInterrupt as stop:  # the person pressed Ctrl-C: that ends this call and nothing else
                found = getattr(stop, "result", None)
                result = found if isinstance(found, ToolResult) else ToolResult.of("Interrupted.", is_error=True)
            run._answer_call(call, result)
        finally:
            run._settle("done", None)
    if "no one can approve this action" in result.text:
        looser = LOOSER_TEXT if session.mode in ("manual", "edits") else ""
        result.content.append(Text(f"\n{NOBODY_TEXT}{looser}"))
    return result


def _history(target: Target, *, id: str | None = None, search: str | None = None, turns: int = 3) -> ToolResult:
    from .. import _store

    session: Any = None
    if id is None:
        running = [each for each in _running() if each is not target.session]
        session = running[0] if running else _store.last()
        id = next((row["id"] for row in _store.sessions()), None) if session is None else session.id
        if id is None:
            return ToolResult.of("Nothing is recorded here yet.")
    elif not _store.ID.fullmatch(id):
        raise ConfigError("A session's id is letters and numbers.")
    session = _store.live.get(id) if session is None else session
    if session is None:
        stored = _store.read(_store._find(id))
        messages, starts, id = stored.messages, stored.starts, stored.header["id"]
    else:
        messages, starts = list(session.messages), list(session._starts)
    first = 0 if search else starts[-turns] if 0 < turns <= len(starts) else 0
    found = []
    for n, message in enumerate(messages[first:], first):
        for who, text in _said(message):
            text = redact(text).strip()
            if search:
                text = "\n".join([line[:300] for line in text.split("\n") if search.lower() in line.lower()][:5])
            if text:
                found.append(f"turn {bisect_right(starts, n)}, {who}: {middle(text, 500)[0]}")
    if search and len(found) > 20:
        found = [f"({len(found) - 20} earlier matches)", *found[-20:]]
    body = "\n".join(found) or (f"No message has {search!r}." if search else "It has no messages.")
    return ToolResult.of(f"Session {id}, turns: {len(starts)}\n{middle(body, _RESULT)[0]}")


def _said(message: Message) -> Iterable[tuple[str, str]]:
    """Who said what in a message. The blocks that pyptr puts before a prompt are left out."""
    if message.role == "user":
        texts = [block.text for block in message.content if isinstance(block, Text)]
        yield "user", texts[-1] if texts else ""
        return
    yield "result" if message.role == "tool" else "agent", message.text
    for call in message.tool_calls:
        yield call.name, str(call.args.get("code") or json.dumps(call.args, default=str))


def _sessions(target: Target) -> ToolResult:
    here = [record for record in records() if record["here"]]
    return ToolResult.of("Served Python sessions of this project:\n" + listing(here, os.getpid()))


def _steer(target: Target, *, text: str, id: str | None = None) -> ToolResult:
    from .._session import Input

    running = [session for session in _running() if session is not target.session and id in (None, session.id)]
    if not running:
        which = f"Session {id} does not run" if id else "The user's agent is not running"
        return ToolResult.of(f"{which}, so nothing was sent.", is_error=True)
    if len(running) > 1:
        ids = ", ".join(session.id for session in running)
        return ToolResult.of(f"Several sessions run: {ids}. Give the id of one. Nothing was sent.", is_error=True)
    if not text.strip():
        raise ConfigError("There is no text to send.")
    running[0].put(Input("extension", text, name="pyptr MCP server"))  # the model must not take it for the user's word
    return ToolResult.of(f"Queued for session {running[0].id}, which reads it after its current step.")


def _setup_guide(target: Target) -> ToolResult:
    import shlex

    from .._providers import providers

    rows = providers()
    ready, others = ([row["name"] for row in rows if bool(row["ready"]) is state] for state in (True, False))
    text = SETUP_TEXT.format(
        python=shlex.quote(sys.executable), ready=", ".join(ready) or "none", others=", ".join(others) or "none"
    )
    return ToolResult.of(text)


def _schema(*required: str, **properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(required)}


_ID = {
    "type": "string",
    "description": "The id of a session, from status. The default is the one that runs, or ran last.",
}
TOOLS = {
    tool.name: tool
    for tool in (
        Tool(
            "status",
            "What the Python session is and does: versions, folder, permission mode, default model, and the sessions of "
            "the user's own agent with what each is running. Answers also while the session is busy.",
            _schema(),
            _status,
            readonly=True,
        ),
        Tool(
            "inspect",
            "Describe objects in memory by name: type, size, columns and a preview. Without names, list all objects and "
            "the installed packages. Changes nothing. Start here: the data is already loaded.",
            _schema(names={"type": "array", "items": {"type": "string"}, "description": "Names of objects."}),
            _inspect,
            readonly=True,
        ),
        Tool(
            "python",
            "Run Python code in the live session, where the user's objects already are. Objects persist. Returns "
            "printed output, the last expression's value, errors with a traceback, the names that changed, and figures "
            "as images. The user's permission settings may refuse it: relay the refusal. Do not call peter() in the "
            "code: it starts a second agent on the user's account.",
            _schema(
                "code",
                code={"type": "string", "description": "Python code. May contain several statements."},
                timeout={
                    "type": "number",
                    "description": f"Seconds after which the code is stopped, {LIMIT:g} by default and at most {MOST:g}.",
                },
            ),
            _python,
        ),
        Tool(
            "history",
            "Read what happened in a session: its last turns with prompts, code, results and answers, or the messages "
            "that contain some words.",
            _schema(
                id=_ID,
                search={"type": "string", "description": "Words to look for in the whole recording."},
                turns={"type": "integer", "description": "How many of the last turns to show, 3 by default."},
            ),
            _history,
            readonly=True,
        ),
        Tool(
            "sessions",
            "List the Python sessions of this project that the user serves to other agents.",
            _schema(),
            _sessions,
            readonly=True,
        ),
        Tool(
            "steer",
            "Send a note to the user's own agent while it runs. It reads the note after its current step.",
            _schema("text", text={"type": "string", "description": "The note."}, id=_ID),
            _steer,
        ),
        Tool(
            "setup_guide",
            "How to set up a model provider for pyptr on this computer, without ever seeing a key. Read it before you "
            "help the user with pyptr's setup.",
            _schema(),
            _setup_guide,
            readonly=True,
        ),
    )
}


# ---------------------------------------------------------------- JSON-RPC


class _Failure(Exception):
    """An error answer."""

    def __init__(self, code: int, message: str, **data: Any) -> None:
        self.error = {"code": code, "message": message} | ({"data": data} if data else {})


def dispatch(message: dict[str, Any], target: Any) -> dict[str, Any] | None:
    """Answer one JSON-RPC message, of the 2026-07-28 protocol or an older one. A notification has no answer.

    Args:
        message: The message.
        target: What the tools work on: `tools`, by name, and `call(name, arguments, id)`.
    """
    method, id = message.get("method"), message.get("id")
    if id is None or not isinstance(method, str):
        return None
    reply = {"jsonrpc": "2.0", "id": id}
    try:
        params = _object(message.get("params"))
        version = _version(params)
        if version not in (None, MODERN):
            raise _Failure(-32022, "Unsupported protocol version", supported=[MODERN], requested=version)
        result = _answer(method, params, target, id)
        if version:
            result |= {"resultType": "complete", "_meta": {META + "serverInfo": _client_info()}}
            if method != "tools/call":
                result |= {"ttlMs": 0, "cacheScope": "private"}
        return {**reply, "result": result}
    except _Failure as failure:
        return {**reply, "error": failure.error}
    except Exception as error:
        text = redact(f"Internal error: {type(error).__name__}: {error}")
        return {**reply, "error": {"code": -32603, "message": text}}


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _version(params: dict[str, Any]) -> Any:
    """The protocol version that a request of the new protocol carries."""
    return _object(params.get("_meta")).get(META + "protocolVersion")


def _answer(method: str, params: dict[str, Any], target: Any, id: Any) -> dict[str, Any]:
    about = {"capabilities": {"tools": {"listChanged": False}}, "instructions": INSTRUCTIONS}
    match method:
        case "initialize":
            wanted = params.get("protocolVersion")
            version = wanted if wanted in LEGACY else LEGACY[0]
            return {"protocolVersion": version, "serverInfo": _client_info(), **about}
        case "server/discover":
            return {"supportedVersions": [MODERN], **about}
        case "ping":
            return {}
        case "tools/list":
            return {"tools": [_listed(tool) for tool in target.tools.values()]}
        case "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in target.tools:
                raise _Failure(-32602, f"Unknown tool: {name}")
            return target.call(name, _object(params.get("arguments")), id)
    raise _Failure(-32601, f"Method not found: {method}")


def _listed(tool: Tool) -> dict[str, Any]:
    destroys = tool.name == "python"
    hints = {"readOnlyHint": tool.readonly, "destructiveHint": destroys, "openWorldHint": destroys}
    return {"name": tool.name, "description": tool.description, "inputSchema": tool.schema, "annotations": hints}


# ---------------------------------------------------------------- HTTP


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, target: Target) -> None:
        self.target, self.token, self.stopped = target, secrets.token_hex(24), False
        super().__init__(("127.0.0.1", port), _Handler)

    def server_bind(self) -> None:
        TCPServer.server_bind(self)  # HTTPServer would ask the name server for this computer's name
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that has gone away is no news."""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version, sys_version = "pyptr", ""
    timeout = 120  # seconds an idle connection is kept
    disable_nagle_algorithm = True  # else Linux holds the body of an answer back for 40 ms

    def do_POST(self) -> None:
        server = cast(_Server, self.server)
        given = self.headers.get("Authorization", "").encode("utf-8", "replace")
        length = self.headers.get("Content-Length", "")
        if server.stopped:
            self._send(503, {"error": "stopped"})
        elif self.path != "/mcp":
            self._send(404, {"error": "not found"})
        elif "Origin" in self.headers or not re.fullmatch(
            r"(127\.0\.0\.1|localhost)(:\d+)?", self.headers.get("Host", "")
        ):
            self._send(403, {"error": "forbidden"})  # it comes from a web page
        elif not hmac.compare_digest(given, f"Bearer {server.token}".encode()):
            self._send(401, {"error": "invalid_token"}, ("WWW-Authenticate", 'Bearer error="invalid_token"'))
        elif self.command != "POST":
            self._send(405, {"error": "method not allowed"}, ("Allow", "POST"))
        elif not length.isdecimal() or int(length) > BODY:
            self._send(413 if length.isdecimal() else 411, {"error": "length"})
        else:
            self._take(self.rfile.read(int(length)), server.target)

    do_GET = do_DELETE = do_PUT = do_OPTIONS = do_POST

    def _take(self, body: bytes, target: Target) -> None:
        try:
            message = json.loads(body)
        except (ValueError, RecursionError):
            self._refuse(None, -32700, "Parse error")
            return
        if not isinstance(message, dict):
            self._refuse(None, -32600, "Send one JSON-RPC message")
            return
        version = _version(_object(message.get("params")))
        said = self.headers.get("MCP-Protocol-Version"), self.headers.get("Mcp-Method")
        if version and said != (version, message.get("method")):
            self._refuse(message.get("id"), -32020, "Header mismatch")
            return
        reply = dispatch(message, target)
        self._send(202 if reply is None else 200, reply, keep=True)

    def _refuse(self, id: Any, code: int, text: str) -> None:
        self._send(400, {"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": text}}, keep=True)

    def _send(self, status: int, body: Any, *headers: tuple[str, str], keep: bool = False) -> None:
        data = b"" if body is None else _encoded(body)
        self.send_response(status)
        for name, value in (("Content-Type", "application/json"), ("Content-Length", str(len(data))), *headers):
            self.send_header(name, value)
        if not keep:  # what the client sent was not read
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:
        """Nothing is written to the person's terminal."""


# ---------------------------------------------------------------- the discovery record


def _folder() -> str:
    try:
        return os.getcwd()
    except OSError:
        return "a deleted folder"


def _project(folder: str | None = None) -> str:
    """The project of a folder, or the folder itself; of the working directory without one."""
    return str(_config.project_root(Path(folder) if folder else None) or folder or _folder())


def records() -> list[dict[str, Any]]:
    """The served sessions on this computer, the oldest first. Records of processes that are gone are removed.

    Each has the fields of its file and `here`: whether it belongs to the project of the working directory.
    """
    found, project = [], _project()
    for path in (_config.home() / "serve").glob("serve-*.json"):
        with suppress(Exception):  # whatever the file holds
            record = _read(path)
            if _alive(record["pid"], record["port"]):
                found.append({**record, "here": _project(record["wd"]) == project})
            elif record["host"] == socket.gethostname():  # else another computer may share this home folder
                path.unlink()
    return sorted(found, key=lambda record: record["started"])


def _read(path: Path) -> dict[str, Any]:
    """A record, if it is the person's own private file and is what `ServerHandle` writes. ValueError otherwise."""
    name = RECORD.fullmatch(path.name)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with open(os.open(path, flags), "rb") as file:
        about = os.fstat(file.fileno())
        private = os.name == "nt" or (about.st_uid == os.geteuid() and not about.st_mode & 0o077)
        record = json.loads(file.read(65536)) if private and stat.S_ISREG(about.st_mode) else {}
    texts = ("host", "started", "wd", "mode", "python_version", "pyptr_version", "front_end")
    if (
        not name
        or record["format"] != 1
        or record["pid"] != int(name[1])
        or not 0 < record["port"] < 65536
        or record["url"] != f"http://127.0.0.1:{record['port']}/mcp"
        or not re.fullmatch(r"[0-9a-f]{48}", record["token"])
        or not all(isinstance(record[key], str) and record[key].isprintable() for key in texts)
        or not all(name.isidentifier() for name in record["tools"])
    ):
        raise ValueError
    return record


def _alive(pid: int, port: int) -> bool:
    if os.name != "nt":  # there it would end the process
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            pass
    try:
        socket.create_connection(("127.0.0.1", port), 2).close()
    except ConnectionRefusedError:
        return False
    except OSError:  # it is slow
        pass
    return True


def listing(found: Iterable[Mapping[str, Any]], marked: int | None = None) -> str:
    """One line for each record."""
    rows = [
        f"- session {each['pid']}: folder {each['wd']}, Python {each['python_version']}, {each['front_end']}, "
        f"mode {each['mode']}, since {each['started']}" + (" (this one)" if each["pid"] == marked else "")
        for each in found
    ]
    return "\n".join(rows) or "(none)"


# ---------------------------------------------------------------- pyptr.serve()


class ServerHandle:
    """A running server. `pyptr.serve()` returns it.

    Attributes:
        url: Its address.
        port: The port.
        token: What a client sends as `Authorization: Bearer <token>`. `pyptr mcp` finds it by itself.
        mode: The permission mode of the calls.
    """

    def __init__(self, target: Target, port: int | None, undo: Callable[[], None]) -> None:
        from .._store import now

        try:
            self._server = _Server(port or 0, target)
        except (OSError, OverflowError) as error:
            raise ConfigError(f"Port {port} cannot be used: {error}.", hint="Leave out port=.") from None
        self.pid, self._undo, self.mode = os.getpid(), undo, target.session.mode
        self.port, self.token = self._server.server_port, self._server.token
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.target = target
        register_secret("PYPTR_MCP_TOKEN", self.token)
        self._record = _config.home() / "serve" / f"serve-{self.pid}.json"
        folder = _folder()
        record = {
            "format": 1,
            "pid": self.pid,
            "host": socket.gethostname(),
            "url": self.url,
            "port": self.port,
            "token": self.token,
            "started": now(),
            "wd": folder,
            "label": Path(folder).name,
            "mode": self.mode,
            "tools": list(target.tools),
            "python_version": sys.version.split()[0],
            "pyptr_version": _client_info()["version"],
            "front_end": target.front_end,
        }
        threading.Thread(target=self._server.serve_forever, args=(0.1,), name="pyptr-serve", daemon=True).start()
        try:
            _config.write_file(self._record, json.dumps(record, indent=1), private=True)
        except OSError as error:
            self.stop()
            raise ConfigError(
                f"{self._record} cannot be written, so no agent could find this session: {error}"
            ) from None
        atexit.register(self._forget)

    @property
    def stopped(self) -> bool:
        return self._server.stopped

    def _forget(self) -> None:
        if os.getpid() == self.pid:  # not in a forked child
            with suppress(OSError):
                self._record.unlink(missing_ok=True)

    def stop(self) -> None:
        """Stop serving. A call that runs now is asked to stop."""
        if _lane.in_agent():
            raise PermissionDenied(MODEL_TEXT)
        if self.stopped:
            return
        self._server.stopped = True
        self._forget()
        atexit.unregister(self._forget)
        self._undo()
        self.target.cancel()
        if os.getpid() == self.pid:
            self._server.shutdown()
        self._server.server_close()

    def __repr__(self) -> str:
        state = "stopped" if self.stopped else f"mode {self.mode}; other agents reach it through `pyptr mcp`"
        return f"<pyptr server {self.url} | {state}>"


_handle: ServerHandle | None = None


def serve(
    tools: Iterable[str] | None = None,
    ns: dict[str, Any] | None = None,
    port: int | None = None,
    stop: bool = False,
    mode: str | None = None,
    block: bool = False,
) -> ServerHandle | None:
    """Let other agents on this computer work in this Python session, on the objects in memory.

    Claude Code, Codex and others reach it through `pyptr mcp`. Their code runs while the prompt or the kernel is idle,
    and waits at most 5 seconds for that. It passes your permission settings, and nobody is asked: what would need your
    approval is refused. The calls are recorded as a session, which `pyptr.last()` returns.

    Args:
        tools: Names of the tools to serve; the default is all: status, inspect, python, history, sessions, steer and
            setup_guide.
        ns: The namespace. The default is the caller's.
        port: The port on 127.0.0.1. The default is a free one.
        stop: Stop the server.
        mode: plan, manual, edits or auto. The default is your configured mode.
        block: Serve until Ctrl-C, for a script. Without it a script answers only what needs no code to run.

    Returns:
        The running server, with `url` and `stop()`. A second call returns the same one, or starts it again with the
        options that differ. None after `stop` or `block`.

    Raises:
        ConfigError: An option is wrong.
        PermissionDenied: Code of a model made the call.

    Examples:
        >>> pyptr.serve()
        >>> pyptr.serve(stop=True)
    """
    global _handle
    if _lane.in_agent():
        raise PermissionDenied(MODEL_TEXT)
    if block and threading.current_thread() is not threading.main_thread():
        raise ConfigError("pyptr.serve(block=True) works only on the main thread.")
    names = [tools] if isinstance(tools, str) else tools if tools is None else list(tools)
    running = _handle if _handle and not _handle.stopped and _handle.pid == os.getpid() else None
    replaced: ServerHandle | None = None
    if running and not stop:  # what this call leaves out stays as it is, above all the mode
        old = (running.target.session.ns, list(running.target.tools), running.mode, running.port)
        ns = old[0] if ns is None else ns
        names, mode = old[1] if names is None else names, mode or running.mode
        if ns is not old[0] or (names, mode, port or running.port) != old[1:]:
            replaced, running = running, None
    if stop:
        if running:
            running.stop()
        return None
    if running is None:
        from .._workspace import caller_frame, of_frame

        records()  # removes what dead processes left
        target = Target(of_frame(caller_frame()) if ns is None else ns, tools=names, mode=mode)
        if replaced:
            replaced.stop()
        target.front_end, target.wake, undo = _connect()
        try:
            running = _handle = ServerHandle(target, port, undo)
        except BaseException:
            undo()
            raise
    if not block:
        return running
    try:
        pump(lambda: running.stopped)
    except KeyboardInterrupt:
        pass
    finally:
        running.stop()
    return None
