"""The MCP client: JSON-RPC over a child process or HTTP, for servers of the 2026-07-28 protocol and older ones."""

from __future__ import annotations

import atexit
import base64
import itertools
import json
import os
import queue
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from .. import _config
from .._errors import Cancelled, ConfigError, McpError, ProviderError, PyptrError
from .._redact import is_secret_name, redact, register_secret
from .._text import _printable
from .._types import Image
from .config import ServerSpec, expand, ours, query_secrets

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
META = "io.modelcontextprotocol/"
PROBE_TIMEOUT = 5.0
HARD_LIMIT = 10  # times the timeout, however much progress a server reports
ERA_FRESH = 7 * 86400
TOOLS_FRESH = 86400.0
MAX_PAGES = 100
GRACE = 2.0  # seconds for a server to end by itself

Message = dict[str, Any]


class _Refused(McpError):
    """The server answered with an error (a JSON-RPC `code`, or an HTTP `status`) or cannot be reached."""

    def __init__(self, message: str, *, code: Any = None, status: int | None = None, data: Any = None) -> None:
        super().__init__(_printable(message))
        self.code, self.status, self.data = code, status, data


class NoReply(McpError):
    """The time is over."""


class _Exited(McpError):
    """The server's process has ended."""


class _Clock(threading.Event):
    """Set once the time is over. Progress starts the time again, up to a hard limit.

    It is an Event so that `_http.stream_bytes()` takes it as its cancel flag.
    """

    def __init__(self, timeout: float) -> None:
        super().__init__()
        self.timeout = timeout
        self._last = time.monotonic() + HARD_LIMIT * timeout
        self.restart()

    def restart(self) -> None:
        self._end = min(time.monotonic() + self.timeout, self._last)

    def is_set(self) -> bool:
        return time.monotonic() >= self._end


# ---------------------------------------------------------------- transports


class _Stdio:
    """A server that is a child process: one JSON message per line on its standard input and output."""

    session = None

    def __init__(self, spec: ServerSpec, handle: Callable[[Any, Message], None]) -> None:
        from .._auth import lookup
        from .._tools.proc import spawn

        env: dict[str, str] = {}
        unset: list[str] = []
        for name, value in spec.env.items():
            stored = lookup(f"mcp:{spec.name}:env:{name}")
            if stored and stored.get("binding") != spec.key:
                raise McpError(
                    f"MCP server {spec.name} has changed since its {name} was stored. "
                    f'Run pyptr.login("mcp:{spec.name}", slot="{name}") again.'
                )
            env[name] = stored["key"] if stored else expand(value, unset)
            if is_secret_name(name):
                register_secret(name, env[name])
        command = [expand(text, unset) for text in (spec.command or "", *spec.args)]
        cwd = expand(spec.cwd, unset) if spec.cwd else None
        self._unset = _not_set(unset)
        pipe = subprocess.PIPE
        try:
            self._process = spawn(command, cwd, env, stdin=pipe, stdout=pipe, stderr=pipe)
        except (OSError, ValueError) as error:
            raise McpError(f"MCP server {spec.name} cannot be started: {error}{self._unset}") from None
        self._reading = True  # its output is open
        self._name, self._handle = spec.name, handle
        self._end = 0.0  # when it is killed, once it was asked to end
        self._answers: queue.SimpleQueue[Message | None] = queue.SimpleQueue()  # None: the process has ended
        self._outgoing: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()  # None: close its input
        self.said: deque[bytes] = deque(maxlen=50)  # the last it wrote that is no message
        for work in (self._write, self._read, self._drain):
            thread = threading.Thread(target=work, name=f"pyptr-mcp-{spec.name}", daemon=True)
            thread.start()
        self._drainer = thread

    def _write(self) -> None:
        """A thread of its own, so that a server that reads nothing cannot hold up the caller."""
        stdin: IO[bytes] = self._process.stdin  # type: ignore[assignment]
        with suppress(OSError):
            while (line := self._outgoing.get()) is not None:
                stdin.write(line)
                stdin.flush()
        with suppress(OSError):
            stdin.close()

    def _read(self) -> None:
        try:
            with self._process.stdout as stdout:  # type: ignore[union-attr]
                for line in stdout:
                    messages = _decoded(line)
                    if messages is None:
                        self.said.append(line[-65536:])
                    for message in messages or ():
                        if "method" in message:
                            self._handle(self, message)
                        elif message.get("id") is not None:
                            self._answers.put(message)
                        else:
                            self._handle(self, message)
        finally:
            self._reading = False
            self._answers.put(None)

    @property
    def alive(self) -> bool:  # a child of it can keep its output open after its end
        return self._reading and self._process.poll() is None

    def _drain(self) -> None:
        with self._process.stderr as stderr:  # type: ignore[union-attr]
            while chunk := os.read(stderr.fileno(), 65536):
                self.said.append(chunk)

    def exchange(self, message: Message, clock: _Clock, headers: Mapping[str, str]) -> Message:
        """Send a request and wait for its answer, in short steps so that Ctrl-C works everywhere."""
        self.send(message, headers)
        while not clock.is_set():
            ended = not self.alive
            try:
                answer = self._answers.get(timeout=0.2 if ended else 0.1)
            except queue.Empty:
                if not ended:
                    continue
                answer = None
            if answer is None:
                self._answers.put(None)
                raise _Exited(self._ending())
            if answer["id"] == message["id"]:  # not a late one
                return answer
        raise NoReply("")

    def send(self, message: Message, headers: Mapping[str, str]) -> None:
        self._outgoing.put(encoded(message) + b"\n")

    def _ending(self) -> str:
        """How the process ended, with its last words."""
        self._drainer.join(1)
        with suppress(subprocess.TimeoutExpired):
            self._process.wait(1)
        code = self._process.returncode
        ended = f" with exit code {code}" if code is not None else ""
        return f"MCP server {self._name} has stopped{ended}. {_last(self.said)}".strip() + self._unset

    def hang_up(self) -> None:
        self._end = self._end or time.monotonic() + GRACE
        self._outgoing.put(None)

    def close(self) -> None:
        from .._tools.proc import kill

        self.hang_up()
        try:
            with suppress(subprocess.TimeoutExpired):
                self._process.wait(max(0, self._end - time.monotonic()))
        finally:
            kill(self._process)  # and what it started


class _Http:
    """A server behind an address: one POST per message, answered with JSON or an event stream."""

    def __init__(self, spec: ServerSpec, handle: Callable[[Any, Message], None]) -> None:
        self.alive = True
        self.session: str | None = None
        self.said: deque[bytes] = deque(maxlen=50)  # its log messages
        self._name, self._handle = spec.name, handle
        unset: list[str] = []
        self._url = expand(spec.url or "", unset)
        query_secrets(self._url)
        self._headers = {}
        for name, value in spec.headers.items():
            self._headers[name.lower()] = text = expand(value, unset).strip()
            if is_secret_name(name):
                register_secret(name, text.rpartition(" ")[2])
        self._unset = _not_set(unset)

    def _token(self, *, refused: bool = False) -> str | None:
        """The token of the sign-in; a new one when the server has `refused` it."""
        if "authorization" in self._headers:
            return None
        from .._auth import oauth_token

        try:
            return oauth_token(f"mcp:{self._name}", self._url, challenge="Bearer" if refused else None)
        except PyptrError as error:
            raise McpError(f"The sign-in to MCP server {self._name} failed: {_printable(error.message)}") from None

    def _all_headers(self, headers: Mapping[str, str]) -> dict[str, str]:
        ready = {"accept": "application/json, text/event-stream", "content-type": "application/json", **headers}
        if self.session:
            ready["mcp-session-id"] = self.session
        if token := self._token():  # for each request, so that a new sign-in or a sign-out counts at once
            ready["authorization"] = f"Bearer {token}"
        return ready | self._headers

    def exchange(self, message: Message, clock: _Clock, headers: Mapping[str, str], *, last: bool = False) -> Message:
        """Send a request and read its answer. It is sent again only with a new token after a 401: a tool must not
        run twice."""
        from .._providers import _http

        try:
            sent = self._all_headers(headers)
            chunks = _http.stream_bytes(
                "POST",
                self._url,
                headers=sent,
                json=encoded(message),
                cancel=clock,
                timeout=HARD_LIMIT * clock.timeout,
                on_headers=self._opened if message["method"] == "initialize" else None,
            )
            with closing(chunks):  # type: ignore[type-var]
                for each in _messages(chunks):
                    if "method" not in each and each.get("id") == message["id"]:
                        return each
                    self._handle(self, each)
            what = message["method"]
            ran = "; the tool may have run" if what == "tools/call" else ""
            raise ProviderError(f"it ended its reply to {what} without a result{ran}. {_last(self.said)}".strip())
        except ProviderError as error:
            failure = error
        if failure.status != 401 or last or not self._token(refused=True):
            raise self._failure(failure, clock)
        return self.exchange(message, clock, headers, last=True)

    def _opened(self, headers: Mapping[str, str]) -> None:
        self.session = headers.get("mcp-session-id")

    def _failure(self, error: ProviderError, clock: _Clock) -> McpError:
        if error.status == 401:
            self.alive = False  # the next use reads the configuration and the variables in it again
            why = f'needs a sign-in. Run pyptr.login("mcp:{self._name}"), then retry.'
            if "authorization" in self._headers:
                why = "refused the Authorization header of its configuration (401)."
            return McpError(f"MCP server {self._name} {why}{self._unset}")
        if error.status is None and clock.is_set():
            return NoReply("")
        return _Refused(f"MCP server {self._name}: {error.message}", status=error.status)

    def send(self, message: Message, headers: Mapping[str, str]) -> None:
        """A message without an answer: a notification, or the answer to a request of the server."""
        from .._providers import _http

        limit = GRACE if message.get("method") == "notifications/cancelled" else 10
        with suppress(PyptrError):
            sent = self._all_headers(headers)
            _http.send("POST", self._url, headers=sent, json=encoded(message), timeout=limit)

    def hang_up(self) -> None:
        pass

    def close(self) -> None:
        self.alive = False
        if self.session:
            from .._providers import _http

            with suppress(PyptrError):
                _http.send("DELETE", self._url, headers=self._all_headers({}), timeout=GRACE)


def _last(said: deque[bytes]) -> str:
    text = _printable(redact(b"".join(said.copy()).decode("utf-8", "replace"))).strip()[-4000:]
    return f"Its last output:\n{text}" if text else ""


def _not_set(names: list[str]) -> str:
    """The line of an error for the variables of a configuration that are not set."""
    return f"\nNot set: {', '.join(dict.fromkeys(names))} (pyptr.load_env() loads a file)." if names else ""


def encoded(message: Message) -> bytes:
    """ASCII only: some servers read their input in another encoding."""
    return json.dumps(message, separators=(",", ":"), allow_nan=False).encode()


def _decoded(text: str | bytes) -> list[Message] | None:
    """The messages in a JSON text, usually one; None when it is something else."""
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    messages = [each for each in (value if isinstance(value, list) else [value]) if isinstance(each, dict)]
    return messages or None


def _messages(chunks: Iterator[bytes]) -> Iterator[Message]:
    """The messages of an HTTP reply, JSON or server-sent events."""
    from .._providers._http import sse_events

    start = next(filter(bytes.strip, chunks), b"")
    if start.lstrip()[:1] in (b"{", b"["):
        yield from _decoded(start + b"".join(chunks)) or ()
    elif start:
        for _, data in sse_events(itertools.chain([start], chunks)):
            yield from _decoded(data) or ()


# ---------------------------------------------------------------- results


class TextResult(str):
    """The text of a tool result that also holds images or files."""

    images: list[Image]
    files: list[bytes]


class DictResult(dict[str, Any]):
    """The structured content of a tool result that also holds images or files."""

    images: list[Image]
    files: list[bytes]
    text: str


@dataclass(slots=True)
class Result:
    """What a tool call gave."""

    text: str = ""
    structured: Any = None
    images: list[Image] = field(default_factory=list)
    files: list[bytes] = field(default_factory=list)
    is_error: bool = False

    @property
    def value(self) -> Any:
        """The structured content, else the text, else the images. A dict or text that came with images or files has
        them in `.images` and `.files`, and such a dict has the text in `.text`. A list or a number cannot hold them,
        so it is then the "result" of a dict."""
        value = self.text if self.structured is None else self.structured
        if not (self.images or self.files):
            return value
        if self.structured is None and not self.text:
            return self.images
        if isinstance(value, str):
            held: TextResult | DictResult = TextResult(value)
        else:
            held = DictResult(value if isinstance(value, dict) else {"result": value})
            held.text = self.text
        held.images, held.files = self.images, self.files
        return held


def _result(reply: Message) -> Result:
    result = Result(structured=reply.get("structuredContent"), is_error=reply.get("isError") is True)
    texts = []

    def note(label: str, data: Any) -> None:
        """A line for a block that is no text, with the place of its bytes."""
        if (file := _bytes(data)) is not None:
            label += f": .files[{len(result.files)}]"
            result.files.append(file)
        texts.append(f"[{label}]")

    content = reply.get("content")
    for block in content if isinstance(content, list) else ():
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "text":
            texts.append(str(block.get("text", "")))
        elif kind == "image":
            if (data := _bytes(block.get("data"))) is not None:
                result.images.append(Image(data, str(block.get("mimeType") or "image/png")))
        elif kind == "resource" and isinstance(resource := block.get("resource"), dict):
            if text := resource.get("text"):
                texts.append(str(text))
            else:
                note(f"resource {resource.get('uri')}", resource.get("blob"))
        elif kind == "resource_link":
            texts.append(f"[resource_link {block.get('uri')}]")
        elif kind:
            note(f"{kind} {block.get('mimeType', '')}", block.get("data"))
    result.text = "\n".join(texts)
    return result


def _bytes(data: Any) -> bytes | None:
    with suppress(ValueError, TypeError):
        return base64.b64decode(data)
    return None


# ---------------------------------------------------------------- connections


class Connection:
    """An open server. Threads may share it: requests go one after another."""

    def __init__(self, spec: ServerSpec) -> None:
        self.spec = spec
        self.version: str | None = None
        self.known: list[dict[str, Any]] | None = None  # the tools, once this connection has listed them
        self._stale = False
        self._lock = threading.RLock()
        self._ids = itertools.count(1)
        self._running: tuple[str, _Clock] | None = None  # the progress token and time of the request under way
        self._assumed = False  # the protocol comes from the cache and no answer has confirmed it
        self._cache = read_cache(spec)
        self._link = self._open()
        try:
            self._handshake()
        except BaseException:
            self.close()
            raise

    @property
    def alive(self) -> bool:
        return self._link.alive

    def _open(self) -> _Stdio | _Http:
        return (_Stdio if self.spec.transport == "stdio" else _Http)(self.spec, self._handle)

    def close(self) -> None:
        self._link.close()

    def said(self) -> str:
        """What the server wrote to its log lately."""
        return _last(self._link.said)

    # ---- the protocol version

    def _handshake(self, *, cached: bool = True) -> None:
        """Agree on a protocol. Servers of 2026-07-28 answer `server/discover`; older ones want `initialize`."""
        want, silent = self.spec.protocol, False
        self.version, self._assumed = None, False
        known = self._cache.get("version") if cached and want == "auto" else None
        if known and time.time() - self._cache.get("version_at", 0) < ERA_FRESH:
            self._assumed = True
            if known == MODERN:
                self.version = MODERN
                return
            want = "legacy"
        if want != "legacy":
            try:
                found = self._discover(PROBE_TIMEOUT if want == "auto" else self.spec.timeout)
            except NoReply:
                if want == "modern":
                    raise
                found, silent = False, True
            except _Exited:  # some older servers stop when the first message is not `initialize`
                if want == "modern":
                    raise
                self._link.close()
                self._link, found = self._open(), False
            if want == "modern" and not found:
                raise McpError(f"MCP server {self.spec.name} did not answer as a {MODERN} server.")
        if self.version is None:
            try:
                try:
                    self._initialize()
                except _Exited:
                    if not silent:
                        raise
                    self._link.close()  # it was still starting, and has now stopped at the first question
                    self._link = self._open()
                    self._initialize()
            except _Refused:
                if self._assumed:
                    self._handshake(cached=False)
                    return
                # silent and refusing: it was still starting when it was asked first
                if not silent or not self._discover(PROBE_TIMEOUT):
                    raise
        if self.spec.protocol == "auto":
            self._remember(version=self.version, version_at=time.time())

    def _discover(self, timeout: float) -> bool:
        try:
            supported = self._exchange("server/discover", {}, timeout, version=MODERN).get("supportedVersions")
        except _Refused as error:
            supported = error.data.get("supported") if error.code == -32022 and isinstance(error.data, dict) else None
        if not isinstance(supported, list) or MODERN not in supported:
            return False
        self.version = MODERN
        return True

    def _initialize(self) -> None:
        hello = {"protocolVersion": LEGACY[0], "capabilities": {}, "clientInfo": client_info()}
        version = self._exchange("initialize", hello).get("protocolVersion")
        if version not in LEGACY:
            raise McpError(
                f"MCP server {self.spec.name} speaks protocol version {_printable(str(version))}, which pyptr does not."
            )
        self.version, self._assumed = version, False
        self._link.send({"jsonrpc": "2.0", "method": "notifications/initialized"}, self._headers())

    # ---- requests

    def _request(self, method: str, params: Message, *, headers: Mapping[str, str] | None = None) -> Message:
        """A request with its answer. When the server speaks another protocol than the cache says, or has forgotten
        this session, so that nothing has run, the connection is made again and the request sent once more."""
        try:
            answer = self._exchange(method, params, headers=headers)
            self._assumed = False
            return answer
        except (_Refused, NoReply, _Exited) as error:
            status = error.status if isinstance(error, _Refused) else None
            # some servers say 400 for this, which can also be the answer to a call
            lost = status == 404 or (status == 400 and re.search(r"session|initializ", str(error), re.I))
            forgotten = lost and self._link.session is not None
            if not (self._assumed or forgotten):
                raise
        self._link.session = None
        self._link.close()
        self._link = self._open()
        self._handshake(cached=False)
        return self._exchange(method, params, headers=headers)

    def _exchange(
        self,
        method: str,
        params: Message,
        timeout: float | None = None,
        *,
        version: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Message:
        timeout, version = timeout or self.spec.timeout, version or self.version
        id = next(self._ids)
        meta: Message = {"progressToken": f"p{id}"}
        sent = self._headers()
        if version == MODERN:
            meta |= {
                META + "protocolVersion": MODERN,
                META + "clientCapabilities": {},
                META + "clientInfo": client_info(),
            }
            sent = {"mcp-protocol-version": MODERN, "mcp-method": method, **(headers or {})}
        message = {"jsonrpc": "2.0", "id": id, "method": method, "params": {**params, "_meta": meta}}
        clock = _Clock(timeout)
        self._running = (f"p{id}", clock)
        try:
            answer = self._link.exchange(message, clock, sent)
        except NoReply:
            self._cancel(message, "timeout")
            what, advice = method, ""
            if method == "tools/call":
                what, advice = _printable(params["name"]), "Raise it with timeout= in pyptr.mcp_add(). "
            why = f"MCP server {self.spec.name} did not answer {what} within {timeout:g} s. {advice}{self.said()}"
            raise NoReply(why.strip()) from None
        except (KeyboardInterrupt, Cancelled):
            self._cancel(message, "user interrupt")
            raise
        finally:
            self._running = None
        if error := answer.get("error"):
            error = error if isinstance(error, dict) else {"message": error}
            code, text = error.get("code"), redact(str(error.get("message") or "no message"))[:4000]
            why = f"MCP server {self.spec.name} answered {method} with error {code}: {text}"
            raise _Refused(why, code=code, data=error.get("data"))
        result = answer.get("result")
        return result if isinstance(result, dict) else {}

    def _headers(self) -> dict[str, str]:
        return {"mcp-protocol-version": self.version} if self.version else {}

    def _cancel(self, message: Message, reason: str) -> None:
        """Tell the server. A modern HTTP server knows it from the closed reply; `initialize` cannot be cancelled."""
        modern_http = self.spec.transport == "http" and META + "protocolVersion" in message["params"]["_meta"]
        if message["method"] != "initialize" and not modern_http:
            params = {"requestId": message["id"], "reason": reason}
            self._link.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": params}, self._headers())

    def _handle(self, link: _Stdio | _Http, message: Message) -> None:
        """What a server sends besides answers. A stdio server's messages come on the thread that reads them."""
        method, params = message.get("method"), message.get("params")
        if method and "id" in message:  # sampling, roots, elicitation: no use of the model, the files or the person
            refusal = {"code": -32601, "message": f"Method not supported by pyptr: {method}"}
            answer: Message = {"result": {}} if method == "ping" else {"error": refusal}
            link.send({"jsonrpc": "2.0", "id": message["id"], **answer}, self._headers())
        elif message.get("id") is None and "error" in message:  # it could not read a request, or wants no notification
            link.said.append(json.dumps(message).encode()[-65536:] + b"\n")
        elif method == "notifications/tools/list_changed":
            self._stale = True
        elif method == "notifications/message" and isinstance(params, dict):
            said = params.get("data")
            text = said if isinstance(said, str) else json.dumps(said, ensure_ascii=False)
            link.said.append(text.encode("utf-8", "replace")[-65536:] + b"\n")
        elif method == "notifications/progress" and isinstance(params, dict):
            running = self._running
            if running and params.get("progressToken") == running[0]:
                running[1].restart()

    # ---- tools

    def tools(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        """The server's tools: `name`, `description`, `schema`, `annotations` and `returns` (keys) of each."""
        with held(self._lock), ours():
            if self.known is None or self._stale or refresh:
                self._stale = False
                self._cache["tools_until"] = 0  # the list is old until this one is complete
                found: list[Any] = []
                fresh = TOOLS_FRESH
                params: Message = {}
                for _ in range(MAX_PAGES):
                    page = self._request("tools/list", params)
                    found += page["tools"] if isinstance(page.get("tools"), list) else []
                    if isinstance(ttl := page.get("ttlMs"), int | float):
                        fresh = min(max(ttl / 1000, 0), TOOLS_FRESH)
                    if not (cursor := page.get("nextCursor")):
                        break
                    params = {"cursor": cursor}
                headed = self.spec.transport == "http" and self.version == MODERN
                self.known = [tool for each in found if (tool := _tool(each, headed=headed))]
                self._remember(tools=self.known, tools_until=time.time() + fresh)
            return self.known

    def renewed(self) -> list[dict[str, Any]]:
        """The tools, asked for again when the list may be old. While a call runs, those known."""
        if self.known is None:
            return self.tools()
        old = self._stale or time.time() > self._cache.get("tools_until", 0)
        if not old or not self._lock.acquire(blocking=False):
            return self.known
        try:
            return self.tools(refresh=True)
        finally:
            self._lock.release()

    def call(self, name: str, arguments: Mapping[str, Any]) -> Result:
        """Run a tool. The arguments are JSON values."""
        with held(self._lock), ours():
            tool = _named(self.tools(), name) or _named(self.tools(refresh=True), name)
            if tool is None:
                raise McpError(f"MCP server {self.spec.name} has no tool {name}.")
            headers = {"mcp-name": _header(name)}
            for key, prop in tool["schema"]["properties"].items():
                label = prop.get("x-mcp-header") if isinstance(prop, dict) else None
                if label and arguments.get(key) is not None:
                    headers[f"mcp-param-{label}"] = _header(arguments[key])
            answer = self._request("tools/call", {"name": name, "arguments": dict(arguments)}, headers=headers)
        if answer.get("resultType") == "input_required":
            raise McpError(f"MCP tool {self.spec.name}/{name} asks for more input, which pyptr does not support.")
        return _result(answer)

    def _remember(self, **facts: Any) -> None:
        self._cache |= facts
        with suppress(OSError):
            _config.write_file(_cache_file(self.spec), json.dumps(self._cache), private=True)


def client_info() -> dict[str, str]:
    from .. import __version__

    return {"name": "pyptr", "version": __version__}


def _tool(raw: Any, *, headed: bool) -> dict[str, Any] | None:
    """A listed tool in the shape the rest of pyptr relies on; None for one that cannot be called."""
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not raw["name"]:
        return None
    schema = raw["inputSchema"] if isinstance(raw.get("inputSchema"), dict) else {}
    properties = schema["properties"] if isinstance(schema.get("properties"), dict) else {}
    required = schema["required"] if isinstance(schema.get("required"), list) else []
    required = [name for name in required if isinstance(name, str)]
    properties = properties | {name: {} for name in required if name not in properties}
    output = raw["outputSchema"].get("properties") if isinstance(raw.get("outputSchema"), dict) else None
    labels = [p["x-mcp-header"] for p in properties.values() if isinstance(p, dict) and "x-mcp-header" in p]
    if headed and not all(isinstance(label, str) and re.fullmatch(r"[A-Za-z0-9-]+", label) for label in labels):
        return None
    return {
        "name": raw["name"],
        "description": str(raw.get("description") or raw.get("title") or ""),
        "schema": {**schema, "type": "object", "properties": properties, "required": required},
        "annotations": raw["annotations"] if isinstance(raw.get("annotations"), dict) else {},
        "returns": list(output) if isinstance(output, dict) else [],
    }


def _named(tools: Iterable[dict[str, Any]], name: str) -> dict[str, Any] | None:
    return next((tool for tool in tools if tool["name"] == name), None)


def _header(value: Any) -> str:
    """A value as an HTTP header: as it is when that is safe, else in base64."""
    text = value if isinstance(value, str) else json.dumps(value)
    if text.isascii() and text.isprintable() and text == text.strip() and not text.startswith("=?base64?"):
        return text
    return f"=?base64?{base64.b64encode(text.encode('utf-8', 'replace')).decode()}?="


# ---------------------------------------------------------------- what is kept on disk


def _cache_file(spec: ServerSpec) -> Path:
    return _config.home() / "cache" / "mcp" / f"{spec.key[:32]}.json"


def read_cache(spec: ServerSpec) -> dict[str, Any]:
    """What is known about a server from earlier connections: `version`, `version_at`, `tools`, `tools_until`."""
    with ours(), suppress(ConfigError):
        return _config.read_object(_cache_file(spec))
    return {}


def known_tools(spec: ServerSpec, *, fresh: bool = False) -> list[dict[str, Any]] | None:
    """The tools of a server without asking it; None when it was never asked. `fresh`: only a list still valid."""
    connection = opened(spec)
    if connection and connection.known is not None:
        ended = not connection.alive and time.time() > connection._cache.get("tools_until", 0)
        return None if fresh and (connection._stale or ended) else connection.known
    cache = read_cache(spec)
    return None if fresh and time.time() > cache.get("tools_until", 0) else cache.get("tools")


def forget(name: str, spec: ServerSpec | None = None) -> None:
    """Close a server's connection. With `spec`, what is on disk about it goes too."""
    with ours():
        if connection := _pool.pop(name, None):
            connection.close()
        if spec:
            with suppress(OSError):
                _cache_file(spec).unlink(missing_ok=True)


# ---------------------------------------------------------------- the open connections

_pool: dict[str, Connection] = {}
_locks: dict[str, threading.RLock] = {}
_hooked = False


@contextmanager
def held(lock: threading.RLock) -> Iterator[None]:
    """A lock whose wait Ctrl-C can end on every system."""
    while not lock.acquire(timeout=0.5):
        pass
    try:
        yield
    finally:
        lock.release()


def opened(spec: ServerSpec) -> Connection | None:
    """The connection made for this server, if any. One made for an earlier configuration does not count."""
    found = _pool.get(spec.name)
    return found if found and (found.spec.key, found.spec.protocol) == (spec.key, spec.protocol) else None


def connection(spec: ServerSpec) -> Connection:
    """The open connection of a server, made now when there is none, it has ended or its configuration changed.
    McpError when the server cannot be reached or refuses."""
    global _hooked
    if not _hooked:
        _hooked = True
        atexit.register(close_all)
        if hasattr(os, "register_at_fork"):  # a forked child must leave its parent's servers alone
            os.register_at_fork(after_in_child=_leave)
    with held(_locks.setdefault(spec.name, threading.RLock())):
        found = opened(spec)
        if found and found.alive:
            found.spec = spec  # its time limit may be another
            return found
        forget(spec.name)
        with ours():
            made = _pool[spec.name] = Connection(spec)
        return made


def _leave() -> None:
    _pool.clear()
    _locks.clear()


def close_all() -> None:
    """Close every connection. The next use of a server opens a new one."""
    connections = [_pool.pop(name) for name in list(_pool)]
    for each in connections:  # they all end at the same time
        each._link.hang_up()
    for each in connections:
        each.close()
