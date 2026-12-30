"""`pyptr mcp`: the MCP server that other agents start. It works in the Python session that the user serves."""

from __future__ import annotations

import builtins
import json
import os
import sys
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import IO, Any

from .. import _config
from .._errors import McpError
from .client import Connection, NoReply, encoded
from .config import ServerSpec
from .server import BUSY, GRACE, LIMIT, MOST, TOOLS, Target, dispatch, listing, pump, records

CONNECT = 10.0  # seconds for a session to answer the first message
MARGIN = 5.0  # seconds a result may take to travel
LAST = 2.0  # seconds for the calls that still run when the client has gone
OWN_LABEL = (
    "pyptr's own Python process, session {}: it has none of the user's objects. To let you work on those, the user runs "
    "in their Python session: import pyptr; pyptr.serve()"
)
OWN_TEXT = "session={} is pyptr's own process, which has none of the user's objects."
SERVE_TEXT = "The user serves one by running in it: import pyptr; pyptr.serve()"
ASK_TEXT = "Ask the user which one to work in, then give its number as `session`. Do not choose one yourself."
_SESSION = {
    "type": "integer",
    "description": "The number of the served Python session to work in, from sessions. Leave it out when there is one.",
}


class _Unclear(Exception):
    """No session can take the call; the message is for the model."""


class Bridge:
    """What `dispatch()` works on here: it hands each call to a served session, or to a namespace of its own."""

    def __init__(self) -> None:
        self.tools = {
            name: tool
            if name in ("sessions", "setup_guide")
            else replace(tool, schema={**tool.schema, "properties": {**tool.schema["properties"], "session": _SESSION}})
            for name, tool in TOOLS.items()
        }
        self.attached: int | None = None  # the process that the calls of this client go to
        self._own: Target | None = None
        self._lock = threading.Lock()

    @property
    def own(self) -> Target:
        """The namespace of this process, made when it is needed."""
        with self._lock:
            if self._own is None:
                ns = {"__name__": "__main__", "__builtins__": builtins}
                self._own = Target(ns, label=OWN_LABEL.format(os.getpid()), front_end="pyptr mcp")
            return self._own

    def call(self, name: str, arguments: dict[str, Any], id: Any = None) -> dict[str, Any]:
        """Run a tool where it belongs."""
        if name == "setup_guide":
            return _text(self.tools[name].fn(None).text)
        if name == "sessions":
            return _text(self._listing())
        from .._tools import checked_args, fit

        arguments = dict(arguments)
        wanted = arguments.pop("session", None)
        try:
            record = self._choose(None if wanted is None else fit(wanted, _SESSION, "session"))
            arguments = checked_args(TOOLS[name], arguments)
        except (_Unclear, ValueError) as why:
            return _text(str(why), error=True)
        if record is not None and record["format"] != 1:
            return _text(f"Nothing ran. This server cannot work in that session:\n{listing([record])}", error=True)
        if record is not None and name not in record["tools"]:
            text = f"Session {record['pid']} serves only: {', '.join(record['tools'])}. Nothing ran."
            return _text(text, error=True)
        if record is not None:
            self.attached = record["pid"]
            return _forward(record, name, arguments)
        if name == "python":  # from now on there may be objects here
            self.attached = os.getpid()
        result = self.own.call(name, arguments, id)
        if served := records():
            text = f"The user serves these sessions now; name one as `session` to work there:\n{listing(served)}"
            result["content"].append({"type": "text", "text": text})
        return result

    def _choose(self, wanted: Any) -> dict[str, Any] | None:
        """The served session for a call, or None for the own namespace. It never changes to another one by itself."""
        served = records()
        by_pid = {record["pid"]: record for record in served}
        pid = self.attached if wanted is None else wanted
        if pid == os.getpid():
            return None
        if pid in by_pid:
            return by_pid[pid]
        own = OWN_TEXT.format(os.getpid())
        others = f"{listing(served)}\n{ASK_TEXT} {own}"
        if pid is not None:
            now = f"Served now:\n{others}" if served else f"No session is served now. {SERVE_TEXT}\n{own}"
            raise _Unclear(f"Session {pid} is not served (any more), so nothing ran. {now}")
        here = [record for record in served if record["here"]]
        if not here and _homeless():
            here = served
        if len(here) == 1:
            return here[0]
        if not served:
            return None
        which = "Several sessions are" if here else "No session of this project is served, but others are"
        raise _Unclear(f"{which}:\n{others}")

    def _listing(self) -> str:
        served = records()
        here, away = ([record for record in served if record["here"] is state] for state in (True, False))
        text = f"Served Python sessions of this project:\n{listing(here, self.attached)}"
        if away:
            text += f"\nOf other folders:\n{listing(away, self.attached)}"
        if not served:
            text += f"\n{SERVE_TEXT}"
        return f"{text}\nName the one for a call as `session`; {OWN_TEXT.format(os.getpid())}"

    def cancel(self, id: Any = None) -> None:
        """Stop calls in the own namespace. Code in the user's session is theirs to stop."""
        if self._own:
            self._own.cancel(id)


def _homeless() -> bool:
    """Whether the client starts this process outside every project: at home, or in the folder of the extension."""
    return _config.project_root() is None or Path(__file__).resolve().parents[3] == Path.cwd()


def _text(text: str, *, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _forward(record: Mapping[str, Any], name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Send a call to a served session, once: code must not run twice."""
    given = arguments.get("timeout") or 0
    limit = min(given, MOST) if given > 0 else LIMIT
    who, wait = f"session {record['pid']}", BUSY + limit + GRACE + MARGIN
    headers = {"Authorization": f"Bearer {record['token']}"}
    spec = ServerSpec(who, "http", url=record["url"], headers=headers, timeout=CONNECT, protocol="modern")
    try:
        connection = Connection(spec)
    except McpError as error:
        return _text(f"The Python {who} cannot be reached, so nothing ran. {error}", error=True)
    connection.spec = replace(spec, timeout=wait)
    try:
        result = connection._request("tools/call", {"name": name, "arguments": arguments}, headers={"mcp-name": name})
    except NoReply:
        text = f"The Python {who} did not answer within {wait:g} s. It may still run the code"
    except McpError as error:
        text = f"The connection to the Python {who} ended before it answered, and the code may have run. {error}\nIt may run on"
    else:
        return {"content": result.get("content") or [], "isError": result.get("isError") is True}
    return _text(f"{text}: do not run it again before you have checked with inspect or status.", error=True)


class _Client:
    """The agent at the other end of the standard streams: one JSON message per line."""

    def __init__(self, source: IO[bytes], sink: IO[bytes]) -> None:
        self.source, self.sink = source, sink
        self.bridge = Bridge()
        self.done = threading.Event()
        self._write = threading.Lock()
        self._open: dict[Any, threading.Thread] = {}  # the requests without an answer yet
        self._threads: set[threading.Thread] = set()  # each until its answer is written

    def read(self) -> None:
        """Take messages until the client closes the stream; each request gets a thread of its own."""
        try:
            for line in self.source:
                if line.strip():
                    self._take(line)
            end = time.monotonic() + LAST
            for thread in list(self._threads):
                thread.join(max(0.0, end - time.monotonic()))
        finally:
            self.bridge.cancel()
            self.done.set()
            time.sleep(GRACE)  # the process has ended by then, unless code that does not stop holds it
            os._exit(1)

    def _take(self, line: bytes) -> None:
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            self._send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return
        for message in value if isinstance(value, list) else [value]:
            if not isinstance(message, dict):
                continue
            id = message.get("id")
            if message.get("method") == "notifications/cancelled":
                params = message.get("params")
                wanted = params.get("requestId") if isinstance(params, dict) else None
                if isinstance(wanted, str | int) and (thread := self._open.pop(wanted, None)):
                    self._threads.discard(thread)  # it gets no answer
                    self.bridge.cancel(wanted)
            elif isinstance(id, str | int):
                self._open[id] = thread = threading.Thread(target=self._answer, args=(message, id), daemon=True)
                self._threads.add(thread)
                thread.start()

    def _answer(self, message: dict[str, Any], id: str | int) -> None:
        reply = dispatch(message, self.bridge)
        if self._open.pop(id, None) and reply:
            self._send(reply)
        self._threads.discard(threading.current_thread())

    def _send(self, message: dict[str, Any]) -> None:
        with self._write, suppress(OSError, ValueError):  # the client may be gone
            self.sink.write(encoded(message) + b"\n")
            self.sink.flush()


def main(argv: list[str] | None = None) -> int:
    """Run the server on the standard streams until the client closes them. Returns the exit code."""
    if sys.argv[1:] if argv is None else argv:
        print("Usage: pyptr mcp. An MCP client starts it; it takes no arguments.", file=sys.stderr)
        return 2
    if sys.stdin.isatty():
        print("This server is started by other agents and reads JSON-RPC here. Ctrl-C ends it.", file=sys.stderr)
    # What code of an agent prints or reads, a child process included, must not reach the protocol.
    source, sink = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    sys.path.append("")  # the working directory; last, so that no file of the project takes the place of a library
    client = _Client(source, sink)
    threading.Thread(target=client.read, name="pyptr-mcp", daemon=True).start()
    with suppress(KeyboardInterrupt):
        pump(client.done.is_set)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
