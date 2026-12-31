"""HTTP for every part of pyptr: one client, server-sent events, errors and retries. Only this module imports httpx2."""

from __future__ import annotations

import atexit
import contextlib
import contextvars
import json as jsonlib
import os
import queue
import random
import re
import socket
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from itertools import chain, islice
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .. import _config
from .._errors import ProviderError
from .._lane import fork_safe
from .._redact import redact
from .._types import Block, Message, Request, Usage
from . import LOOPBACK

if TYPE_CHECKING:
    import httpx2

ERROR_BYTES = 65536
SECRET_HEADER = re.compile(r"authorization|api-?key|token|secret|cookie", re.I)
REQUEST_ID = ("x-request-id", "request-id", "x-amzn-requestid", "x-typesafe-request-id", "apim-request-id")
NETWORK = ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR")  # variables a client reads
# spending and plan limits: waiting a few seconds does not help
FINAL = re.compile(
    r"spend_limit|usage_limit|credit_balance|credit balance|insufficient_quota|out of budget|available balance|"
    r"UsageLimitError|usage limit reached|hit (?:the session|your(?! rate)[^\n]{0,40}?) limit\b",
    re.I,
)
TRANSIENT = re.compile(
    r"overloaded|high demand|rate.?limit|slow_down|too many requests|(?<!\d)(?:429|50[0234]|52[049])(?!\d)|"
    r"server.?error|api_error|timeout|timed out|unavailable|internal|provider.?returned.?error",
    re.I,
)
RETRY_IN = re.compile(r'(?:retryDelay"\s*:\s*"|retry in )(\d+(?:\.\d+)?)s')

_client: httpx2.Client | None = None
_client_pid = 0
_lock = fork_safe(threading.Lock())


class HttpError(ProviderError):
    """A ProviderError that knows how long the server asked to wait."""

    retry_after: float | None = None


def client() -> httpx2.Client:
    """The shared client. It follows no redirect, so a key only goes where it was sent. It keeps no cookies and
    sends no loopback request through a proxy.

    Raises:
        ProviderError: The proxy or certificate variables of this computer cannot be used.
    """
    global _client, _client_pid
    with _lock:
        if _client is None or _client_pid != os.getpid():  # a forked child must not share its parent's connections
            from http.cookiejar import CookieJar, DefaultCookiePolicy

            import httpx2

            from .. import __version__

            try:
                _client = httpx2.Client(
                    timeout=httpx2.Timeout(120, connect=20),
                    follow_redirects=False,
                    headers={"user-agent": f"pyptr/{__version__}"},
                    cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
                    mounts={f"all://{host}": None for host in ("127.0.0.1", "localhost", "[::1]")},
                )
            except (ImportError, OSError, ValueError, httpx2.InvalidURL) as error:
                raise _unusable(error) from None
            _client_pid = os.getpid()
            atexit.register(_close)
        return _client


def _unusable(error: Exception) -> ProviderError:
    """The error of a client that cannot be made. It never quotes a proxy's address, which may hold a password."""
    if isinstance(error, ImportError):
        reason = 'a SOCKS proxy needs one more package: pip install "httpx2[socks]"'
    else:
        proxy = "the address of a proxy is not valid"
        reason = f"no certificates could be read ({error})" if isinstance(error, OSError) else proxy
    named = ", ".join(sorted(name for name in os.environ if name.upper() in NETWORK))
    return ProviderError(
        f"The network settings of this computer cannot be used: {reason}.",
        hint=f"Check {named or 'the proxy settings of the system'}.",
    )


def _close() -> None:
    global _client
    if _client is not None:
        _client.close()
        _client = None  # another part of pyptr may still say goodbye to a server


def send(
    method: str, url: str, *, headers: Mapping[str, str] | None = None, json: Any = None, timeout: float = 30
) -> httpx2.Response:
    """One request with the whole reply in memory.

    Raises:
        ProviderError: The server cannot be reached or answers with an error status.
    """
    import httpx2

    sent, body = _prepare(headers, json)
    try:
        limit = httpx2.Timeout(timeout, connect=min(timeout, _config.get("connect_timeout")))
        response = client().request(method, url, headers=sent, content=body, timeout=limit)
    except (httpx2.HTTPError, httpx2.InvalidURL) as error:
        raise _unreachable(error, url, sent) from None
    if response.status_code >= 300:
        raise status_error(response.status_code, response.headers, response.content, secrets=sent)
    return response


def stream_sse(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    json: Any,
    cancel: threading.Event,
    timeout: float | None = None,
) -> Iterator[tuple[str, str]]:
    """Send a request and yield the (event, data) pairs of its server-sent event stream.

    A thread does the blocking read, so `cancel` and Ctrl-C take effect at once, also before the first byte.
    `timeout` is the longest silence in seconds; by default the settings `first_byte_timeout` and, after the first
    byte, `idle_timeout`.

    Raises:
        ProviderError: The server cannot be reached, answers with an error, or `cancel` was set.
    """
    yield from sse_events(stream_bytes(method, url, headers=headers, json=json, cancel=cancel, timeout=timeout))


def stream_bytes(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    json: Any,
    cancel: threading.Event,
    timeout: float | None = None,
    on_headers: Callable[[Mapping[str, str]], None] | None = None,
) -> Iterator[bytes]:
    """The raw chunks of a streamed reply; as `stream_sse()` otherwise. A `json` of type bytes is sent as it is.
    `on_headers` gets the headers of a reply that is no error, before the first chunk."""
    sent, body = _prepare(headers, json)
    if cancel.is_set():
        raise ProviderError("The request was cancelled.")
    first, idle = timeout or _config.get("first_byte_timeout"), timeout or _config.get("idle_timeout")
    reader = _Reader(method, url, sent, body, max(first, idle), on_headers)
    settings = contextvars.copy_context()  # those of this call count on the thread too
    threading.Thread(target=settings.run, args=(reader.run,), name="pyptr-http", daemon=True).start()
    end = time.monotonic() + _config.get("connect_timeout") + first
    try:
        while True:
            try:
                item = reader.chunks.get(timeout=0.1)
            except queue.Empty:
                item = b"" if time.monotonic() < end else _silent(urlsplit(url).netloc)
            if cancel.is_set():
                raise ProviderError("The request was cancelled.")
            if item is None:
                return
            if isinstance(item, ProviderError):
                raise item
            if item:
                yield item
                end = time.monotonic() + idle
    finally:
        reader.stop()


@dataclass
class _Reader:
    """Reads one reply on its own thread."""

    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None
    timeout: float
    on_headers: Callable[[Mapping[str, str]], None] | None
    chunks: queue.SimpleQueue[bytes | ProviderError | None] = field(default_factory=queue.SimpleQueue)  # None ends it
    log: list[bytes] | None = None  # the reply, with the setting `wire_log`
    response: httpx2.Response | None = None
    opened: Any = None  # the network stream of a connection made for this request
    stopped: bool = False
    done: threading.Event = field(default_factory=threading.Event)

    def run(self) -> None:
        end: ProviderError | None = None
        try:
            try:
                end = self._read()
            except ProviderError as error:
                end = error
            except Exception as error:
                end = _unreachable(error, self.url, self.headers)
            if self.log is not None:
                with contextlib.suppress(OSError):  # a log that cannot be written must not end the run
                    self._write_log(str(end or ""))
        finally:
            self.chunks.put(end)
            self.done.set()

    def _read(self) -> ProviderError | None:
        import httpx2

        self.log = [] if _config.get("wire_log") else None
        limit = httpx2.Timeout(self.timeout, connect=_config.get("connect_timeout"))
        more: dict[str, Any] = {"timeout": limit, "extensions": {"trace": self._connected}}
        with client().stream(self.method, self.url, headers=self.headers, content=self.body, **more) as response:
            self.response = response
            if self.stopped:  # before the headers came
                return None
            refused, problem = response.status_code >= 300, b""
            if self.on_headers and not refused:
                self.on_headers(response.headers)
            for chunk in response.iter_bytes():
                if self.stopped or len(problem) > ERROR_BYTES:
                    break
                if self.log is not None:
                    self.log.append(chunk)
                if refused:
                    problem += chunk
                else:
                    self.chunks.put(chunk)
            if refused:
                return status_error(response.status_code, response.headers, problem, secrets=self.headers)
        return None

    def _connected(self, event: str, info: dict[str, Any]) -> None:
        """Keep a new connection, so that `stop()` can end it before the headers come."""
        if event.endswith(("connect_tcp.complete", "start_tls.complete")):
            self.opened = info["return_value"]
            if self.stopped:
                _shut(self.opened)

    def _write_log(self, error: str) -> None:
        """One line of JSON per request in `cache/wire.jsonl` of the user folder (setting `wire_log`)."""
        path = _config.home() / "cache" / "wire.jsonl"
        row = {
            "time": time.time(),
            "url": _redacted(self.url, self.headers),
            "status": self.response.status_code if self.response is not None else None,
            "request": _redacted((self.body or b"").decode("utf-8", "replace"), self.headers),
            "reply": _redacted(b"".join(self.log or ()).decode("utf-8", "replace"), self.headers),
            "error": error,
        }
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "wb") as file:
            file.write(jsonlib.dumps(row).encode() + b"\n")

    def stop(self) -> None:
        """End the read. Shutting the socket down wakes a thread that waits in it; closing it would not."""
        if self.done.wait(0.05):  # the reply was about to end, so its connection can serve the next request
            return
        self.stopped = True
        response = self.response
        if response is None:  # a connection that is used again is not known yet: `_read()` ends it at the headers
            _shut(self.opened)
        elif not response.is_closed:  # a closed one may have passed its connection on
            _shut(response.extensions.get("network_stream"))


def _shut(stream: Any) -> None:
    sock = stream.get_extra_info("socket") if stream is not None else None
    if sock is not None:
        with contextlib.suppress(OSError):
            socket.socket.shutdown(sock, socket.SHUT_RDWR)


def sse_events(chunks: Iterable[bytes]) -> Iterator[tuple[str, str]]:
    """Split bytes into (event, data) pairs. Lines end at LF, CR LF or CR and nowhere else.

    Raises:
        ProviderError: The reply holds no event.
    """
    event, data, start, seen = "", [], b"", False
    for line in _lines(chunks):
        if not seen and len(start) < 200:
            start += line + b"\n"
        name, _, value = line.partition(b":")
        if name == b"data":
            data.append(value.removeprefix(b" "))
        elif name == b"event":
            event = value.removeprefix(b" ").decode("utf-8", "replace")
        elif not line:
            if data:
                seen = True
                yield event, b"\n".join(data).decode("utf-8", "replace")
            event, data = "", []
    if data:  # no blank line at the end: a whole event, or one the connection cut short
        text = b"\n".join(data).decode("utf-8", "replace")
        if text == "[DONE]" or _is_json(text):
            seen = True
            yield event, text
    if not seen and not start.startswith(b":"):
        head = _redacted(start.decode("utf-8", "replace").strip())[:200]
        if not head:
            raise ProviderError("The provider sent an empty reply.", retryable=True)
        raise ProviderError(f"The provider's reply is not an event stream: {head}")


def _lines(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """Lines without their ends, in linear time however the chunks fall."""
    parts: list[bytes] = []
    first, after_cr = True, False
    for chunk in chunks:
        if not chunk:
            continue
        tail_cr = chunk.endswith(b"\r")
        if after_cr:
            chunk = chunk.removeprefix(b"\n")
        after_cr = tail_cr
        for piece in chunk.splitlines(keepends=True):
            parts.append(piece)
            if piece.endswith((b"\n", b"\r")):
                line = b"".join(parts).rstrip(b"\r\n")
                parts.clear()
                yield line.removeprefix(b"\xef\xbb\xbf") if first else line
                first = False
    if parts:
        yield b"".join(parts)


def _is_json(text: str) -> bool:
    try:
        jsonlib.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def with_retries[T](
    fn: Callable[[], T],
    *,
    cancel: threading.Event,
    on_retry: Callable[[int, float, ProviderError], None] | None = None,
) -> T:
    """Call `fn`, again after a wait when it fails with a retryable ProviderError, up to `max_attempts` times in all.

    When `fn` returns an iterator, its first item is fetched here, so a stream is retried until it has yielded
    something and never after.

    Args:
        fn: Makes one attempt.
        cancel: Set it to end the wait; the last error is then raised.
        on_retry: Called before each wait with the attempt that failed, the delay in seconds and the error. Adapters
            pass `request.options.get("on_retry")`.
    """
    attempt, most = 0, _config.get("max_attempts")
    while True:
        attempt += 1
        try:
            result = fn()
            if not isinstance(result, Iterator):
                return result
            first = list(islice(result, 1))
            return chain(first, result)  # type: ignore[return-value]
        except ProviderError as error:
            if not error.retryable or attempt >= most:
                raise
            asked = getattr(error, "retry_after", None)
            longest = min(0.5 * 2 ** (attempt - 1), _config.get("max_retry_delay"))
            delay = asked if asked is not None else longest * (1 - 0.25 * random.random())
            if on_retry:
                on_retry(attempt, delay, error)
            if cancel.wait(delay):
                raise


def retryable(text: str) -> bool:
    """Whether an error a provider reports inside a stream (its type, code and message) may pass by itself."""
    return bool(TRANSIENT.search(text)) and not FINAL.search(text)


def failed(request: Request, error: Exception, content: Sequence[Block] = (), *, usage: Usage | None = None) -> Message:
    """The closing message of a stream that broke off: `aborted` when the run was cancelled, else `error`."""
    aborted = request.cancel.is_set()
    return Message(
        "assistant",
        list(content),
        provider=request.model.provider,
        model=request.model.id,
        stop_reason="aborted" if aborted else "error",
        error="The request was cancelled." if aborted else str(error),
        usage=usage,
    )


def status_error(status: int, headers: Mapping[str, str], body: bytes, *, secrets: Mapping[str, str]) -> HttpError:
    """The error of a reply with an error status. `secrets` are the request headers; their keys never appear in it."""
    raw = body.decode("utf-8", "replace")
    kind, text = explain(raw)
    if 300 <= status < 400:
        text = f"the server redirects to {headers.get('location', 'another address')}, which is not followed"
    message = f"HTTP {status}{f' {kind}' if kind else ''}: {text.strip() or 'no message'}"
    wait = _retry_after(headers, raw)
    told = {"true": True, "false": False}.get(headers.get("x-should-retry", "").lower())
    again = (status in (408, 409, 424, 429) or status >= 500) if told is None else told  # 424: Bedrock's model failed
    again = again and not FINAL.search(raw)
    message = _redacted(message, secrets)[:500]
    if again and wait is not None and wait > _config.get("max_retry_delay"):
        again = False
        message += f" (the server asks to wait {wait:.0f} s)"
    request_id = next(filter(None, map(headers.get, REQUEST_ID)), None)
    error = HttpError(message, status=status, request_id=request_id, retryable=again)
    error.retry_after = wait
    return error


def explain(raw: str) -> tuple[str, str]:
    """The error type and text of the body shapes providers use."""
    try:
        data = jsonlib.loads(raw)
    except (ValueError, RecursionError):
        return "", raw
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return "", raw
    error = data.get("error") or data.get("detail") or data
    if isinstance(error, list):  # validation errors
        items = [e for e in error if isinstance(e, dict)]
        return "", "; ".join(f"{'.'.join(map(str, e.get('loc', ())))}: {e.get('msg')}" for e in items) or raw
    if not isinstance(error, dict):
        return "", f"{error}: {data['error_description']}" if data.get("error_description") else str(error)
    kinds = (error.get(k) for k in ("type", "status", "error_type", "code"))
    return next((k for k in kinds if isinstance(k, str)), ""), str(error.get("message") or error.get("msg") or raw)


def _retry_after(headers: Mapping[str, str], raw: str) -> float | None:
    """Seconds the server asks to wait, from its headers or its message."""
    with contextlib.suppress(ValueError):
        return max(0.0, float(headers.get("retry-after-ms", "")) / 1000)
    value = headers.get("retry-after", "")
    with contextlib.suppress(ValueError):
        return max(0.0, float(value))
    with contextlib.suppress(ValueError):
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    found = RETRY_IN.search(raw)
    return float(found[1]) if found else None


def _unreachable(error: Exception, url: str, headers: Mapping[str, str]) -> ProviderError:
    """The error of a request that got no reply, or lost it."""
    import ssl

    import httpx2

    try:
        parts = urlsplit(url)
    except ValueError as wrong:  # a bracket that is not closed
        error = httpx2.InvalidURL(str(wrong))
    if isinstance(error, httpx2.InvalidURL):
        return ProviderError(f"The address is not usable: {_redacted(str(error), headers)}")
    where, reason = parts.netloc.rpartition("@")[2], _redacted(str(error) or type(error).__name__, headers)
    refused = getattr(error.__cause__, "__context__", None)  # what the network library met
    if isinstance(refused, ssl.SSLCertVerificationError):  # not by its text, which is in the language of the system
        return ProviderError(
            f"{where} has a certificate that this computer does not trust: {refused.verify_message}",
            hint="If it is your institution's or your own, set SSL_CERT_FILE to a file with that certificate, which is "
            "then used in place of the system's, and start Python again.",
        )
    if isinstance(error, httpx2.ConnectTimeout | httpx2.ConnectError | httpx2.ProxyError):
        # nothing listens on this computer: waiting does not start it
        return ProviderError(f"Cannot reach {where}: {reason}", retryable=parts.hostname not in LOOPBACK)
    if isinstance(error, httpx2.TimeoutException):
        return _silent(where)
    lost = isinstance(error, httpx2.NetworkError | httpx2.RemoteProtocolError)
    return ProviderError(f"The request to {where} failed: {reason}", retryable=lost)


def _silent(where: str) -> ProviderError:
    return ProviderError(
        f"{where.rpartition('@')[2]} went silent: no data within the time limit (settings first_byte_timeout and idle_timeout)."
    )


def _prepare(headers: Mapping[str, str] | None, json: Any) -> tuple[dict[str, str], bytes | None]:
    """The headers and body as sent. Bytes are sent as they are; anything else is encoded as JSON."""
    ready = {name.lower(): value for name, value in (headers or {}).items()}
    for name, value in ready.items():  # a library would quote the value, maybe a key, in its error
        if not (value.isascii() and value.isprintable()):
            raise ProviderError(f"The {name} header holds a line break or a character that is not ASCII.")
    if json is None or isinstance(json, bytes):
        return ready, json
    ready.setdefault("content-type", "application/json")
    text = jsonlib.dumps(json, separators=(",", ":"), ensure_ascii=False)
    return ready, text.encode("utf-8", "replace")


def _redacted(text: str, headers: Mapping[str, str] | None = None) -> str:
    for name, value in (headers or {}).items():
        secret = value.rpartition(" ")[2]
        if len(secret) >= 8 and SECRET_HEADER.search(name):
            text = text.replace(secret, "[secret]")
    return redact(text)
