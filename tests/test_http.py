"""The HTTP layer against a server on this computer: events, errors, retries, cancelling."""

from __future__ import annotations

import contextlib
import json
import os
import random
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from pyptr import _config
from pyptr._errors import ProviderError
from pyptr._providers import _http
from pyptr._types import ModelInfo, Request, Text

KEY = "sk-test-0123456789abcdef"


@pytest.fixture
def server():
    """A server whose `replies` are functions of the request handler, one per request, the last repeating."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length", 0)))
            web.seen.append((self.client_address, dict(self.headers), body))
            web.replies[min(len(web.seen), len(web.replies)) - 1](self)

        do_GET = do_POST

        def log_message(self, *args):
            pass

    web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    web.daemon_threads = True
    web.handle_error = lambda *args: None  # clients that hang up are part of the tests
    web.seen, web.replies = [], []
    web.url = f"http://127.0.0.1:{web.server_address[1]}/v1/x"
    threading.Thread(target=web.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield web
    web.shutdown()
    web.server_close()


def reply(status=200, body=b"", **headers):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()

    def send(handler):
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name.replace("_", "-"), value)
        handler.send_header("content-length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    return send


def events(server, cancel=None, headers=None, **kw):
    return _http.stream_sse(
        "POST",
        server.url,
        headers=headers or {"x-api-key": KEY},
        json={"a": "é"},
        cancel=cancel or threading.Event(),
        **kw,
    )


# ---------------------------------------------------------------- the splitter

STREAM = (
    b'\xef\xbb\xbf: hello\n\nevent: start\r\ndata: {"a": 1}\r\n\r\n'
    + "data: one\u2028two \x0b\x0c\x85\rdata:  \u00e9\r\r".encode()
    + b"id: 7\nevent: no data\n\ndata\n\ndata: [DONE]"
)
EVENTS = [("start", '{"a": 1}'), ("", "one\u2028two \x0b\x0c\x85\n \u00e9"), ("", ""), ("", "[DONE]")]


def test_sse_is_the_same_however_it_is_cut():
    assert list(_http.sse_events([STREAM])) == EVENTS
    assert list(_http.sse_events([STREAM[i : i + 1] for i in range(len(STREAM))])) == EVENTS
    rng = random.Random(1)
    for _ in range(200):
        cuts = sorted(rng.choices(range(len(STREAM) + 1), k=rng.randint(1, 12)))
        parts = [STREAM[a:b] for a, b in zip([0, *cuts], [*cuts, len(STREAM)], strict=True)]
        assert list(_http.sse_events(parts)) == EVENTS


@pytest.mark.parametrize(
    ("tail", "kept"),
    [(b'data: {"b": 2}', True), (b'data: {"b": 2}\n', True), (b'data: {"b"', False), (b"event: x", False)],
)
def test_an_event_cut_short_is_dropped(tail, kept):
    found = list(_http.sse_events([b"data: 1\n\n", tail]))
    assert len(found) == 1 + kept


def test_a_reply_that_is_not_an_event_stream():
    with pytest.raises(ProviderError, match="not an event stream: <html>") as error:
        list(_http.sse_events([b"<html>", b"\nlogin</html>"]))
    assert not error.value.retryable
    with pytest.raises(ProviderError, match="empty reply") as error:
        list(_http.sse_events([]))
    assert error.value.retryable
    assert list(_http.sse_events([b": ping\n\n"])) == []


def test_the_splitter_is_linear():
    start = time.process_time()
    assert sum(1 for _ in _http.sse_events(b"data: x\n\n" for _ in range(40_000))) == 40_000
    long = [b"data: ", *[b"x" * 100] * 40_000, b"\n\n"]  # one line of 4 MB in small chunks
    assert len(next(iter(_http.sse_events(long)))[1]) == 4_000_000
    assert time.process_time() - start < 2


# ---------------------------------------------------------------- requests


def test_stream(server):
    server.replies = [reply(200, b"event: a\ndata: 1\n\ndata: 2\n\n")]
    assert list(events(server)) == [("a", "1"), ("", "2")]
    _, headers, body = server.seen[0]
    assert body == '{"a":"é"}'.encode()
    assert headers["x-api-key"] == KEY
    assert headers["content-type"] == "application/json"
    assert headers["user-agent"].startswith("pyptr/")


def test_the_connection_is_used_again(server):
    """Also when the reader of the events stops at the last one, before the end of the reply."""
    server.replies = [reply(200, b"data: 1\n\n")]
    for _ in range(3):
        stream = events(server)
        assert next(stream) == ("", "1")
        stream.close()
    assert len({address for address, _, _ in server.seen}) == 1


def test_many_streams_at_once(server):
    server.replies = [reply(200, b"data: 1\n\n" * 50)]
    with ThreadPoolExecutor(16) as pool:
        counts = list(pool.map(lambda _: len(list(events(server))), range(64)))
    assert counts == [50] * 64


def test_bytes_are_sent_as_they_are(server):
    server.replies = [reply(200, b"\x00\x01\xff")]
    raw = _http.stream_bytes("POST", server.url, headers={}, json=b"{ }", cancel=threading.Event())
    assert b"".join(raw) == b"\x00\x01\xff"
    assert server.seen[0][2] == b"{ }"


def test_a_lone_surrogate_does_not_break_the_request(server):
    server.replies = [reply(200, {})]
    _http.send("POST", server.url, json={"a": "x\ud83d"})
    assert json.loads(server.seen[0][2]) == {"a": "x?"}


@pytest.mark.parametrize(
    ("status", "body", "text", "retryable"),
    [
        (529, {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}, "HTTP 529 overloaded_error: Overloaded", True),
        (401, {"error": {"type": "authentication_error", "message": f"invalid key {KEY}"}}, "invalid key [secret]", False),
        (404, {"error": 'model "clef" not found'}, 'HTTP 404: model "clef" not found', False),
        (400, {"error": "invalid_grant", "error_description": "expired"}, "invalid_grant: expired", False),
        (422, {"detail": [{"loc": ["body", "state"], "msg": "field required", "type": "missing"}]}, "body.state: field required", False),
        (403, {"detail": {"error_type": "auth", "message": "no"}}, "HTTP 403 auth: no", False),
        (429, {"message": "slow", "error_type": "rate_limit"}, "HTTP 429 rate_limit: slow", True),
        (429, [{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota"}}], "HTTP 429 RESOURCE_EXHAUSTED: Quota", True),
        (429, {"error": {"code": "insufficient_quota", "message": "You exceeded your quota"}}, "insufficient_quota", False),
        (429, {"error": {"type": "rate_limit_error", "message": "x", "details": {"error_code": "enforced_spend_limit_reached"}}}, "HTTP 429", False),
        (429, {"error": {"message": "You have hit your weekly limit"}}, "weekly limit", False),
        (502, b"<html>bad gateway</html>", "HTTP 502: <html>bad gateway", True),
        (500, b"", "HTTP 500: no message", True),
        (424, {"message": "The model failed. Retry your request."}, "HTTP 424: The model failed", True),
        (302, b"", "redirects to https://evil.example/, which is not followed", False),
    ],
)  # fmt: skip
def test_error_replies(server, status, body, text, retryable):
    server.replies = [reply(status, body, request_id="req_1", location="https://evil.example/")]
    for call in (lambda: list(events(server)), lambda: _http.send("GET", server.url, headers={"x-api-key": KEY})):
        with pytest.raises(ProviderError) as error:
            call()
        assert text in str(error.value)
        assert KEY not in str(error.value)
        assert (error.value.status, error.value.request_id) == (status, "req_1")
        assert error.value.retryable is retryable
    assert len(server.seen) == 2  # a redirect is not followed


def test_long_errors_are_cut(server):
    server.replies = [reply(500, b"x" * 200_000)]
    with pytest.raises(ProviderError) as error:
        list(events(server))
    assert len(str(error.value)) <= 500


@pytest.mark.parametrize(
    ("headers", "body", "wait"),
    [
        ({"retry_after": "2"}, {}, 2),
        ({"retry_after_ms": "150", "retry_after": "2"}, {}, 0.15),
        ({"retry_after": "Wed, 01 Jan 2020 00:00:00 GMT"}, {}, 0),
        ({}, {"error": {"message": "Please retry in 32.5s."}}, 32.5),
        ({}, {"error": {"message": "no", "details": [{"retryDelay": "7s"}]}}, 7),
        ({"retry_after": "soon"}, {}, None),
    ],
)
def test_the_wait_a_server_asks_for(server, headers, body, wait):
    server.replies = [reply(429, body, **headers)]
    with pytest.raises(_http.HttpError) as error:
        _http.send("GET", server.url)
    assert error.value.retry_after == wait
    assert error.value.retryable


def test_a_long_wait_ends_the_call(server):
    server.replies = [reply(429, {}, retry_after="3600")]
    with pytest.raises(ProviderError, match="asks to wait 3600 s") as error:
        _http.send("GET", server.url)
    assert not error.value.retryable


@pytest.mark.parametrize(
    ("status", "told", "body", "again"),
    [
        (500, "false", {}, False),
        (400, "true", {}, True),
        (503, "maybe", {}, True),
        (429, "true", {"error": {"code": "insufficient_quota"}}, False),
    ],
)
def test_the_server_says_whether_to_try_again(server, status, told, body, again):
    server.replies = [reply(status, body, x_should_retry=told, retry_after="0"), reply(200, b"data: 1\n\n")]
    with contextlib.suppress(ProviderError):
        list(_http.with_retries(lambda: events(server), cancel=threading.Event()))
    assert len(server.seen) == 1 + again


def test_nothing_listens(server):
    server.shutdown()
    server.server_close()
    with pytest.raises(ProviderError, match=r"Cannot reach 127\.0\.0\.1:\d+") as error:
        list(events(server))
    assert not error.value.retryable


def test_silence_ends_the_stream_and_is_final(server):
    server.replies = [lambda handler: time.sleep(1)]
    with pytest.raises(ProviderError, match="went silent") as error:
        list(events(server, timeout=0.2))
    assert not error.value.retryable


def test_a_lost_connection_is_retryable(server):
    def cut(handler):
        handler.send_response(200)
        handler.send_header("content-length", "100")
        handler.end_headers()
        handler.wfile.write(b"data: 1\n\n")
        handler.wfile.flush()
        handler.connection.shutdown(2)

    server.replies = [cut]
    found = []
    with pytest.raises(ProviderError) as error:
        for event in events(server):
            found.append(event)
    assert found == [("", "1")]
    assert error.value.retryable


@pytest.mark.parametrize("value", [KEY + "\n", KEY + "\u2019"])
def test_a_header_that_cannot_be_sent_is_not_quoted(server, value):
    with pytest.raises(ProviderError, match="x-api-key header") as error:
        next(events(server, headers={"X-Api-Key": value}))
    assert KEY not in str(error.value)
    assert not server.seen


# ---------------------------------------------------------------- cancelling


def test_the_silence_before_the_first_byte_and_after_it(server):
    done = threading.Event()

    def slow(handler):
        time.sleep(0.5)  # a model that loads
        handler.send_response(200)
        handler.end_headers()
        handler.wfile.write(b"data: 1\n\n")
        done.wait(60)

    server.replies.append(slow)
    with _config.override(first_byte_timeout=60, idle_timeout=0.2):
        got = events(server)
        assert next(got)[1] == "1"
        with pytest.raises(ProviderError, match="went silent"):
            list(got)
    done.set()


def test_the_headers_of_a_reply_are_reported(server):
    server.replies = [reply(200, b"ok", x_session="s1"), reply(400, b"no", x_session="s2")]
    seen = []
    for _ in range(2):
        with contextlib.suppress(ProviderError):
            more = {"cancel": threading.Event(), "on_headers": lambda headers: seen.append(headers["x-session"])}
            assert list(_http.stream_bytes("POST", server.url, headers={}, json={}, **more)) == [b"ok"]
    assert seen == ["s1"]


@pytest.mark.parametrize("first", [b"", b"data: 1\n\n"])
def test_cancel_takes_effect_while_the_server_is_silent(server, first):
    gone = threading.Event()

    def slow(handler):
        if first:
            handler.send_response(200)
            handler.send_header("content-length", "100")
            handler.end_headers()
            handler.wfile.write(first)
            handler.wfile.flush()
        handler.connection.settimeout(5)
        if handler.connection.recv(1) == b"":
            gone.set()

    server.replies = [slow]
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    start = time.perf_counter()
    with pytest.raises(ProviderError, match="cancelled"):
        list(events(server, cancel))
    assert time.perf_counter() - start < 2
    assert gone.wait(2)  # the server sees the connection close


def test_a_request_cancelled_while_it_connects_does_not_wait_for_the_server(server):
    over = threading.Event()
    server.replies = [lambda handler: over.wait(5)]
    reader = _http._Reader("POST", server.url, {}, b"{}", 30, None, stopped=True)
    start = time.perf_counter()
    reader.run()
    assert time.perf_counter() - start < 2
    over.set()


def test_closing_the_stream_closes_the_connection(server):
    gone = threading.Event()

    def endless(handler):
        handler.send_response(200)
        handler.end_headers()
        try:
            while True:
                handler.wfile.write(b"data: 1\n\n")
                time.sleep(0.01)
        except OSError:
            gone.set()

    server.replies = [endless]
    stream = events(server)
    assert next(stream) == ("", "1")
    stream.close()
    assert gone.wait(2)


# ---------------------------------------------------------------- retries


def test_retries_then_success(server, monkeypatch):
    monkeypatch.setattr(_http.random, "random", lambda: 0.0)
    server.replies = [reply(529, {}, retry_after_ms="5"), reply(503, {}, retry_after="0"), reply(200, b"data: 1\n\n")]
    told = []
    found = _http.with_retries(
        lambda: events(server), cancel=threading.Event(), on_retry=lambda n, delay, error: told.append((n, delay, error.status))
    )  # fmt: skip
    assert list(found) == [("", "1")]
    assert told == [(1, 0.005, 529), (2, 0, 503)]


def test_at_most_four_attempts(monkeypatch):
    waits = []
    cancel = threading.Event()
    monkeypatch.setattr(cancel, "wait", lambda delay: waits.append(delay))
    calls = []

    def fail():
        calls.append(1)
        raise ProviderError("busy", retryable=True)

    with pytest.raises(ProviderError, match="busy"):
        _http.with_retries(fail, cancel=cancel)
    assert len(calls) == 4
    assert [0.375 * 2**i <= w <= 0.5 * 2**i for i, w in enumerate(waits)] == [True] * 3


def test_no_wait_is_longer_than_max_retry_delay(monkeypatch):
    waits, cancel = [], threading.Event()
    monkeypatch.setattr(cancel, "wait", lambda delay: waits.append(delay))

    def fail():
        raise ProviderError("busy", retryable=True)

    with _config.override(max_attempts=12, max_retry_delay=8.0), pytest.raises(ProviderError, match="busy"):
        _http.with_retries(fail, cancel=cancel)
    assert len(waits) == 11
    assert all(6 <= wait <= 8 for wait in waits[4:])


def test_max_attempts_is_the_number_of_requests(server):
    server.replies = [reply(503, {}, retry_after="0")]
    with _config.override(max_attempts=2), pytest.raises(ProviderError, match="HTTP 503"):
        _http.with_retries(lambda: events(server), cancel=threading.Event())
    assert len(server.seen) == 2


def test_final_errors_and_plain_values():
    calls = []

    def fail():
        calls.append(1)
        raise ProviderError("no")

    with pytest.raises(ProviderError):
        _http.with_retries(fail, cancel=threading.Event())
    assert len(calls) == 1
    assert _http.with_retries(lambda: [1], cancel=threading.Event()) == [1]
    assert list(_http.with_retries(lambda: iter(()), cancel=threading.Event())) == []


def test_never_after_the_first_item():
    calls = []

    def stream():
        calls.append(1)
        yield "a"
        raise ProviderError("overloaded", retryable=True)

    found = _http.with_retries(stream, cancel=threading.Event())
    assert next(found) == "a"
    with pytest.raises(ProviderError):
        next(found)
    assert len(calls) == 1


def test_cancel_ends_the_wait():
    cancel = threading.Event()
    threading.Timer(0.05, cancel.set).start()

    def fail():
        error = _http.HttpError("busy", retryable=True)
        error.retry_after = 30
        raise error

    start = time.perf_counter()
    with pytest.raises(ProviderError, match="busy"):
        _http.with_retries(fail, cancel=cancel)
    assert time.perf_counter() - start < 2


def test_retryable_text():
    assert _http.retryable("overloaded_error Overloaded")
    assert _http.retryable("rate_limit_exceeded")
    assert not _http.retryable("rate_limit_error enforced_spend_limit_reached")
    assert not _http.retryable("invalid_request_error")


def test_failed():
    request = Request(ModelInfo("p", "m"), "", [])
    message = _http.failed(request, ProviderError("boom"), [Text("half")])
    assert (message.stop_reason, message.error, message.text) == ("error", "boom", "half")
    request.cancel.set()
    assert _http.failed(request, ProviderError("boom")).stop_reason == "aborted"


# ---------------------------------------------------------------- wire log, imports


def test_wire_log_is_off_by_default_and_holds_no_key(server):
    from pyptr import _config

    server.replies = [reply(200, f"data: your key is {KEY}\n\n".encode())]
    list(events(server))
    log = _config.home() / "cache" / "wire.jsonl"
    assert not log.exists()
    with _config.override(wire_log=True):
        list(events(server, headers={"authorization": f"Bearer {KEY}"}))
    text = log.read_text("utf-8")
    assert KEY not in text
    row = json.loads(text)
    assert (row["url"], row["status"], row["request"]) == (server.url, 200, '{"a":"é"}')
    assert "[secret]" in row["reply"]
    assert os.name == "nt" or log.stat().st_mode & 0o077 == 0


def test_imports_stay_light():
    code = (
        "import sys, pyptr._providers, pyptr._providers._http, pyptr._providers.fake, pyptr._usage\n"
        "heavy = {'httpx2', 'rich', 'prompt_toolkit', 'yaml', 'asyncio', 'numpy', 'pandas'}\n"
        "print(sorted(heavy & set(sys.modules)))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


# ---------------------------------------------------------------- hostile and unusual conditions


def test_a_request_cancelled_before_it_starts_is_not_sent(server):
    server.replies = [reply(200, b"data: 1\n\n")]
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ProviderError, match="cancelled"):
        list(events(server, cancel))
    time.sleep(0.1)
    assert not server.seen


def test_settings_of_one_call_count_in_a_stream(server):
    from pyptr import _config

    server.replies = [reply(429, {}, retry_after="5")]
    with _config.override(max_retry_delay=1), pytest.raises(ProviderError, match="asks to wait 5 s") as error:
        list(events(server))
    assert not error.value.retryable


def test_a_wire_log_that_cannot_be_written_is_no_error(server, monkeypatch):
    from pyptr import _config

    crashes = []
    monkeypatch.setattr(threading, "excepthook", crashes.append)
    _config.home().mkdir()
    (_config.home() / "cache").write_text("a file where the folder should be")
    server.replies = [reply(200, b"data: 1\n\n")]
    with _config.override(wire_log=True):
        assert list(events(server)) == [("", "1")]
    time.sleep(0.05)
    assert not crashes


def test_a_forked_process_gets_its_own_client(monkeypatch):
    first = _http.client()
    assert _http.client() is first
    monkeypatch.setattr(_http, "_client", first)
    monkeypatch.setattr(_http, "_client_pid", _http._client_pid)
    monkeypatch.setattr(_http.os, "getpid", lambda: -1)
    second = _http.client()
    assert second is not first
    assert _http.client() is second
    second.close()


def test_a_key_cut_by_the_length_limit_does_not_show():
    from pyptr._redact import register_secret

    register_secret("LAB", "plain-secret-value-1234567890")
    with pytest.raises(ProviderError) as error:
        list(_http.sse_events([b"x" * 185 + b" plain-secret-value-1234567890"]))
    assert "plain-" not in str(error.value)


def test_deeply_nested_json_is_not_a_crash(server):
    deep = b"[" * 200_000
    assert list(_http.sse_events([b"data: 1\n\ndata: " + deep])) == [("", "1")]
    server.replies = [reply(500, b"[" * 60_000)]
    with pytest.raises(ProviderError) as error:
        list(events(server))
    assert (error.value.status, error.value.retryable) == (500, True)


def test_random_bytes_only_give_provider_errors():
    rng = random.Random(7)
    pieces = [
        b"data",
        b"event",
        b":",
        b" ",
        b"\n",
        b"\r",
        b"\r\n",
        b"\xff\xfe",
        b"\x00",
        b"{",
        b"[DONE]",
        b"\xef\xbb\xbf",
    ]
    for _ in range(500):
        chunks = [b"".join(rng.choices(pieces, k=rng.randint(0, 5))) for _ in range(10)]
        try:
            found = list(_http.sse_events(chunks))
        except ProviderError:
            continue
        whole = list(_http.sse_events([b"".join(chunks)]))
        assert found == whole


def test_errors_in_a_stream_that_pass_by_themselves():
    for text in (
        "Too Many Requests",
        "currently experiencing high demand",
        "502 Provider returned error",
        "server error",
    ):
        assert _http.retryable(text), text
    for text in ("prompt is 15000 tokens too long", "Monthly usage limit reached (429)", "insufficient_quota 429"):
        assert not _http.retryable(text), text


@pytest.mark.parametrize(
    "url", ["http://", "nonsense", "http://127.0.0.1:99999/", "ftp://127.0.0.1/x", "http://[::1", "http://[b?t=1"]
)
def test_an_unusable_address(url):
    with pytest.raises(ProviderError):
        _http.send("GET", url)
    with pytest.raises(ProviderError) as error:
        list(_http.stream_sse("POST", url, headers={}, json={}, cancel=threading.Event()))
    assert "[" not in url or error.value.message.startswith("The address is not usable: ")


def test_cancelling_one_stream_leaves_the_others(server):
    def slow(handler):
        handler.send_response(200)
        handler.send_header("connection", "close")
        handler.end_headers()
        for i in range(20):
            handler.wfile.write(f"data: {i}\n\n".encode())
            time.sleep(0.01)
        handler.close_connection = True

    server.replies = [slow]
    cancels = [threading.Event() for _ in range(12)]

    def one(i):
        found = []
        try:
            for _, data in events(server, cancels[i]):
                found.append(data)
                if i % 2 and len(found) == 3:
                    cancels[i].set()
        except ProviderError:
            return "cancelled"
        return len(found)

    with ThreadPoolExecutor(12) as pool:
        assert list(pool.map(one, range(12))) == [20, "cancelled"] * 6


def test_cookies_are_not_kept(server):
    """One client serves every provider and MCP server, and a cookie would go to any port of this computer."""
    server.replies = [reply(200, b"data: 1\n\n", set_cookie="session=1; Path=/")]
    for _ in range(2):
        list(events(server))
    assert "cookie" not in {name.lower() for name in server.seen[1][1]}


def test_a_reply_that_comes_after_the_cancel_is_dropped(server):
    go, gone = threading.Event(), threading.Event()

    def late(handler):
        go.wait(5)
        handler.send_response(200)
        handler.send_header("content-length", "100")
        handler.end_headers()
        handler.wfile.flush()
        handler.connection.settimeout(3)
        if handler.connection.recv(1) == b"":
            gone.set()

    server.replies = [reply(200, b"data: 1\n\n"), late]
    list(events(server))  # only a connection that is used again cannot be ended before the headers come
    cancel = threading.Event()
    threading.Timer(0.1, cancel.set).start()
    with pytest.raises(ProviderError, match="cancelled"):
        list(events(server, cancel))
    go.set()
    assert gone.wait(2)


# ---------------------------------------------------------------- the network settings of the computer


@pytest.fixture
def network(monkeypatch):
    """No client yet, and no proxy or certificate variable."""
    monkeypatch.setattr(_http, "_client", None)
    for name in list(os.environ):
        if name.upper() in _http.NETWORK:
            monkeypatch.delenv(name)


@pytest.mark.parametrize(
    ("name", "value", "reason"),
    [
        ("SSL_CERT_FILE", "/nowhere/cacert.pem", "No such file"),
        ("ALL_PROXY", "socks5://annette:hunter22@127.0.0.1:1", r'pip install "httpx2\[socks\]"'),
        ("https_proxy", "foo://annette:hunter22@127.0.0.1:1", "address of a proxy is not valid"),
        ("HTTP_PROXY", "http://annette:hunter22@proxy.example:port", "address of a proxy is not valid"),
    ],
)
def test_network_settings_that_cannot_be_used_are_named(server, network, monkeypatch, name, value, reason):
    monkeypatch.setitem(sys.modules, "socksio", None)
    monkeypatch.setenv(name, value)
    server.replies = [reply(200, b"data: 1\n\n")]
    for call in (lambda: list(events(server)), lambda: _http.send("GET", server.url)):
        with pytest.raises(
            ProviderError, match=f"network settings of this computer cannot be used: .*{reason}"
        ) as error:
            call()
        assert name in error.value.hint
        assert not error.value.retryable
        assert "annette" not in str(error.value)
        assert "hunter22" not in str(error.value)
    monkeypatch.delenv(name)
    assert _http.send("GET", server.url).status_code == 200  # no new process is needed


@pytest.mark.parametrize("host", ["127.0.0.1", "llm.example.org"])
@pytest.mark.parametrize("reason", ["the host's certificate is not trusted", "“127.0.0.1”证书不受信任"])
def test_a_refused_certificate_is_final_and_says_what_to_do(server, network, monkeypatch, host, reason):
    import socket
    import ssl

    import truststore

    def refuse(*args, **more):  # as the check of macOS and Windows does, in the language of the system
        error = ssl.SSLCertVerificationError(reason)
        error.verify_message = reason
        raise error

    connect = socket.create_connection
    monkeypatch.setattr(socket, "create_connection", lambda address, *args, **more: connect(server.server_address))
    monkeypatch.setattr(truststore.SSLContext, "wrap_socket", refuse)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", refuse)  # Linux
    with pytest.raises(ProviderError) as error:
        _http.send("GET", f"https://{host}/v1")
    assert error.value.message == f"{host} has a certificate that this computer does not trust: {reason}"
    assert "SSL_CERT_FILE" in error.value.hint
    assert not error.value.retryable
