"""The Messages adapter against a server on this computer that replays recorded event streams."""

from __future__ import annotations

import base64
import copy
import json
import random
import re
import subprocess
import sys
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from pyptr import _config, _providers
from pyptr._errors import SetupError
from pyptr._providers import anthropic
from pyptr._types import Delta, Image, Message, ModelInfo, Request, Text, Thinking, ToolCall, ToolSpec, to_json
from pyptr._usage import price

KEY = "sk-ant-api03-0123456789abcdef"
PNG = b"\x89PNG\r\n\x1a\n\x00\xff"
RUN = ToolSpec("python", "Run code.", {"type": "object", "properties": {"code": {"type": "string"}}})


class Web(ThreadingHTTPServer):
    """Answers request n with `replies[n]`, the last one repeating, and keeps what it was sent."""

    daemon_threads = True

    def __init__(self):
        self.seen, self.replies = [], []
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"

    def handle_error(self, *args):  # clients that hang up are part of the tests
        pass

    def body(self, n=-1):
        return json.loads(self.seen[n][2])


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: Web

    def do_POST(self):
        self.body = body = self.rfile.read(int(self.headers["content-length"]))
        self.server.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        self.server.replies[min(len(self.server.seen), len(self.server.replies)) - 1](self)

    def log_message(self, *args):
        pass


def reply(body=b"", status=200, **headers):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()

    def send(handler):
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name.replace("_", "-"), value)
        handler.send_header("content-length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    return send


def hanging(body, release):
    """Sends `body`, then nothing until `release` is set."""

    def send(handler):
        handler.send_response(200)
        handler.end_headers()
        handler.wfile.write(body)
        handler.wfile.flush()
        release.wait(60)
        handler.close_connection = True

    return send


@pytest.fixture
def web():
    server = Web()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def claude(web, monkeypatch):
    """Resolves a model of the Anthropic provider whose address is the test server."""
    monkeypatch.setattr(_providers, "_origins", {})
    monkeypatch.setattr(anthropic, "_tails", {})
    monkeypatch.setattr(anthropic, "_changed", set())
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)

    def make(ref="sonnet", **settings):
        with _config.override(providers={"anthropic": {"base_url": web.url, **settings}}):
            provider, model, level = _providers.resolve(ref)
        return provider, model, level

    return make


def run(made, *messages, system="Be brief.", **fields):
    """The deltas and the closing message of one request."""
    provider, model, level = made
    fields.setdefault("thinking", level)
    request = Request(model, system, list(messages) or [Message("user", [Text("Hi")])], **fields)
    *deltas, last = provider.stream(request)
    assert all(isinstance(d, Delta) for d in deltas)
    assert isinstance(last, Message)
    return deltas, last


def sse(*events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events).encode()


def start(**usage):
    return {"type": "message_start", "message": {"id": "msg_1", "usage": usage or {"input_tokens": 25}}}


def opened(index, kind, **fields):
    return {"type": "content_block_start", "index": index, "content_block": {"type": kind, **fields}}


def delta(index, kind, **fields):
    return {"type": "content_block_delta", "index": index, "delta": {"type": kind, **fields}}


def closed(index):
    return {"type": "content_block_stop", "index": index}


def stopped(reason="end_turn", usage=None, **fields):
    return (
        {"type": "message_delta", "delta": {"stop_reason": reason, **fields}, "usage": usage or {"output_tokens": 7}},
        {"type": "message_stop"},
    )


def said(text, *end):
    return opened(0, "text", text=""), delta(0, "text_delta", text=text), closed(0), *(end or stopped())


HELLO = sse(start(), *said("Hello"))
TOOLS = sse(
    start(
        input_tokens=2140,
        cache_read_input_tokens=18000,
        cache_creation_input_tokens=1200,
        cache_creation={"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 1000},
        output_tokens=3,
    ),
    opened(0, "thinking", thinking="", signature=""),
    {"type": "ping"},
    delta(0, "thinking_delta", thinking="The user wants "),
    delta(0, "thinking_delta", thinking="mpg."),
    delta(0, "signature_delta", signature="EqQB/sig=="),
    closed(0),
    opened(1, "redacted_thinking", data="EmwK=="),
    closed(1),
    {"type": "future_event", "detail": 1},
    opened(2, "text", text=""),
    delta(2, "text_delta", text="Je calcule — ça."),
    closed(2),
    opened(3, "tool_use", id="toolu_01A", name="python", input={}),
    delta(3, "input_json_delta", partial_json=""),
    delta(3, "input_json_delta", partial_json='{"code": "df.group'),
    delta(3, "input_json_delta", partial_json='by(1)"}'),
    closed(3),
    opened(4, "tool_use", id="toolu_01B", name="read", input={}),
    delta(4, "input_json_delta", partial_json='{"path": "a.py"}'),
    closed(4),
    *stopped("tool_use", {"output_tokens": 187, "input_tokens": None, "cache_creation_input_tokens": 1200}),
)
SPOKEN = [
    Thinking("The user wants mpg.", "EqQB/sig=="),
    Thinking("", None, "EmwK=="),
    Text("Je calcule — ça."),
    ToolCall("toolu_01A", "python", {"code": "df.groupby(1)"}),
    ToolCall("toolu_01B", "read", {"path": "a.py"}),
]


# ---------------------------------------------------------------- replies


def test_text(web, claude):
    web.replies = [reply(HELLO)]
    deltas, message = run(claude())
    assert deltas == [Delta("text", "Hello", 0)]
    assert (message.role, message.provider, message.model) == ("assistant", "anthropic", "claude-sonnet-5-6")
    assert (message.content, message.stop_reason, message.error) == ([Text("Hello")], "stop", None)
    usage = message.usage
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (25, 7, 0, 0)
    assert usage.cost == pytest.approx((25 * 2 + 7 * 10) / 1e6)
    assert (usage.provider, usage.model, usage.request_id) == ("anthropic", "claude-sonnet-5-6", "msg_1")


def test_thinking_tools_and_usage(web, claude):
    web.replies = [reply(TOOLS)]
    made = claude()
    deltas, message = run(made)
    assert message.content == SPOKEN
    assert message.stop_reason == "tool_use"
    assert [(d.kind, d.index) for d in deltas] == [("thinking", 0)] * 2 + [("text", 2)] + [("tool", 3)] * 2 + [
        ("tool", 4)
    ]
    assert "".join(d.text for d in deltas if d.index == 3) == '{"code": "df.groupby(1)"}'
    usage = message.usage
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (2140, 187, 18000, 1200)
    assert usage.cost == price(usage, made[1], hour_write=1000) != price(usage, made[1])


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ({"input_tokens": 5, "output_tokens": 1}, (5, 7, 0, 0)),
        ({"input_tokens": None}, (None, 7, 0, 0)),
        ({"input_tokens": True, "cache_read_input_tokens": "many"}, (None, 7, None, 0)),
        ({"input_tokens": 5, "cache_creation": {"ephemeral_5m_input_tokens": 3, "ephemeral_1h_input_tokens": 4}}, (5, 7, 0, 7)),
        ({"input_tokens": 5, "cache_creation_input_tokens": 9}, (5, 7, 0, 9)),
    ],
)  # fmt: skip
def test_unknown_counts_are_not_zero(web, claude, reported, expected):
    web.replies = [reply(sse(start(**reported), *said("x")))]
    usage = run(claude())[1].usage
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == expected
    assert (usage.cost is None) == (None in expected)


def test_no_usage_at_all_is_unknown(web, claude):
    end = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
    web.replies = [reply(sse({"type": "message_start", "message": {}}, *said("x", end, {"type": "message_stop"})))]
    usage = run(claude())[1].usage
    assert (usage.total, usage.cost) == (None, None)


@pytest.mark.parametrize(
    ("reason", "fields", "stop", "error"),
    [
        ("stop_sequence", {}, "stop", None),
        ("max_tokens", {}, "length", None),
        ("model_context_window_exceeded", {}, "length", "model_context_window_exceeded"),
        ("refusal", {"stop_details": {"category": "cyber", "explanation": "It was declined."}}, "refusal", "It was declined."),
        ("refusal", {"stop_details": None}, "refusal", "The model declined to answer."),
        ("pause_turn", {}, "stop", None),
        ("malformed_tool_use", {}, "error", "stopped the reply: malformed_tool_use"),
        (17, {}, "error", "stopped the reply: 17"),
        ({"a": 1}, {}, "error", "stopped the reply: {'a': 1}"),
    ],
)  # fmt: skip
def test_stop_reasons(web, claude, reason, fields, stop, error):
    web.replies = [reply(sse(start(), *said("Part", *stopped(reason, **fields))))]
    told = []
    message = run(claude(), options={"notice": told.append})[1]
    assert told == (["The provider ended the reply with: pause_turn."] if reason == "pause_turn" else [])
    assert (message.stop_reason, message.content) == (stop, [Text("Part")])
    assert message.error is None if error is None else error in message.error


def test_a_stop_with_a_tool_call_is_tool_use(web, claude):
    call = opened(0, "tool_use", id="", name="", input={"code": "1"})
    web.replies = [reply(sse(start(), call, closed(0), *stopped("end_turn")))]
    deltas, message = run(claude())
    assert deltas == []
    assert message.stop_reason == "tool_use"
    (call,) = message.tool_calls
    assert (call.name, call.args) == ("unknown_tool", {"code": "1"})
    assert re.fullmatch(r"call_\w+", call.id)


def test_a_reply_that_breaks_off_after_its_stop_reason_is_whole(web, claude):
    whole = sse(start(), *said("Whole", stopped()[0]))

    def broken(handler):
        handler.send_response(200)
        handler.send_header("content-length", str(len(whole) + 1))
        handler.end_headers()
        handler.wfile.write(whole)
        handler.close_connection = True

    web.replies = [broken]
    message = run(claude())[1]
    assert (message.stop_reason, message.text, message.usage.output) == ("stop", "Whole", 7)


def test_a_made_up_tool_name_can_go_back(web, claude):
    call = opened(0, "tool_use", id="t", name="functions.python", input={})
    web.replies = [reply(sse(start(), call, closed(0), *stopped("tool_use")))]
    assert [call.name for call in run(claude())[1].tool_calls] == ["functions_python"]


@pytest.mark.parametrize(
    ("text", "args", "error"),
    [
        ("", {}, None),
        ('{"code": "a\nb"}', {"code": "a\nb"}, None),
        ('{"code": "1', {}, "not valid JSON"),
        ("[1]", {}, "a JSON list, not an object"),
        ('{"x": NaN}', {}, "not valid JSON"),
        ('{"x": 1e999}', {}, "not valid JSON"),
        ("[" * 200_000, {}, "not valid JSON"),
    ],
)
def test_tool_arguments(web, claude, text, args, error):
    events = opened(0, "tool_use", id="t", name="python", input={}), delta(0, "input_json_delta", partial_json=text)
    web.replies = [reply(sse(start(), *events, *stopped("max_tokens")))]
    message = run(claude())[1]
    (call,) = message.tool_calls
    assert (message.stop_reason, call.args) == ("length", args)
    assert call.error is None if error is None else error in call.error


def test_blocks_pyptr_does_not_use_are_left_out(web, claude):
    other = opened(0, "server_tool_use", id="s", name="web"), delta(0, "input_json_delta", partial_json="{}"), closed(0)
    text = opened(1, "text", text="Hi "), delta(1, "text_delta", text="you"), delta(1, "citations_delta", citation={})
    web.replies = [reply(sse(start(), *other, *text, *stopped()))]
    assert run(claude())[1].content == [Text("Hi you")]


def test_many_deltas_take_linear_time(web, claude):
    pieces = [delta(0, "text_delta", text="x") for _ in range(40_000)]
    web.replies = [reply(sse(start(), opened(0, "text", text=""), *pieces, *stopped()))]
    before = time.process_time()
    assert run(claude())[1].text == "x" * 40_000
    assert time.process_time() - before < 20


# ---------------------------------------------------------------- failures


def overloaded(message="Overloaded", kind="overloaded_error", **fields):
    return {"type": "error", "error": {"type": kind, "message": message, **fields}, "request_id": "req_9"}


def test_an_error_after_a_delta_keeps_the_partial_reply(web, claude):
    half = opened(1, "tool_use", id="t", name="python", input={}), delta(1, "input_json_delta", partial_json='{"co')
    web.replies = [reply(sse(start(), *said("Partial ans", *half), overloaded()))]
    _, message = run(claude())
    assert len(web.seen) == 1
    assert (message.stop_reason, message.content) == ("error", [Text("Partial ans")])
    assert message.error == "overloaded_error: Overloaded (request req_9)"
    assert message.usage.input == 25


@pytest.mark.parametrize(
    "broken",
    [
        reply({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}, 529, retry_after="0"),
        reply({"type": "error", "error": {"type": "rate_limit_error", "message": "Slow"}}, 429, retry_after="0"),
        reply(sse(start(), overloaded())),
        reply(sse(start(), opened(0, "text", text=""))),
        reply(sse(start(), *stopped("schema_enforcement_failed"))),
    ],
)
def test_a_failure_before_the_first_delta_is_retried(web, claude, broken):
    web.replies = [broken, reply(HELLO)]
    waits = []
    deltas, message = run(claude(), options={"on_retry": lambda *args: waits.append(args)})
    assert (message.text, len(deltas), len(web.seen), len(waits)) == ("Hello", 1, 2, 1)


@pytest.mark.parametrize(
    "event",
    [
        overloaded("Bad", "invalid_request_error"),
        overloaded("Your key is invalid", "authentication_error"),
        overloaded("Limit", "rate_limit_error", details={"error_code": "enforced_spend_limit_reached"}),
        overloaded(None, {"a": 1}),
    ],
)
def test_final_errors_are_not_retried(web, claude, event):
    web.replies = [reply(sse(start(), event))]
    assert run(claude())[1].stop_reason == "error"
    assert len(web.seen) == 1


def test_a_stream_cut_short(web, claude):
    web.replies = [reply(sse(start(), *said("Half", closed(0))))]
    _, message = run(claude())
    assert (message.stop_reason, message.text) == ("error", "Half")
    assert "ended before it was complete" in message.error


@pytest.mark.parametrize(
    "data", [b"[1]", b"{nonsense", b'{"type": "content_block_delta"}', b'{"type": "message_start", "message": 3}']
)
def test_a_malformed_event_is_an_error_and_not_an_exception(web, claude, data):
    web.replies = [reply(b"data: " + data + b"\n\n")]
    _, message = run(claude())
    assert message.stop_reason == "error"
    assert "not usable" in message.error


def test_the_overflow_error_keeps_its_words_and_request_id(web, claude):
    text = "prompt is too long: 213462 tokens > 200000 maximum"
    refusal = {"type": "error", "error": {"type": "invalid_request_error", "message": text}}
    web.replies = [reply(refusal, 400, request_id="req_7")]
    message = run(claude())[1]
    assert message.error == f"HTTP 400 invalid_request_error: {text} (request req_7)"
    assert (message.stop_reason, message.usage, len(web.seen)) == ("error", None, 1)


def test_a_key_never_shows(web, claude):
    web.replies = [reply(sse(start(), overloaded(f"bad key {KEY}", "authentication_error")))]
    assert KEY not in run(claude())[1].error


@pytest.mark.parametrize("sent", [start(), None])
def test_cancel(web, claude, sent):
    release = threading.Event()
    events = [start(), *said("Some", closed(0))] if sent else [start()]
    web.replies = [hanging(sse(*events), release)]
    provider, model, _ = claude()
    request = Request(model, "", [Message("user", [Text("Hi")])])
    if not sent:  # nothing to show yet: cancelled from another thread, as the console does
        threading.Timer(0.3, request.cancel.set).start()
    items = []
    for item in provider.stream(request):
        items.append(item)
        request.cancel.set()
    release.set()
    assert (items[-1].stop_reason, items[-1].error) == ("aborted", "The request was cancelled.")
    assert items[-1].text == ("Some" if sent else "")
    assert len(web.seen) == 1


def test_a_cancel_between_two_events_never_ends_as_stop(web, claude):
    web.replies = [reply(HELLO)]
    provider, model, _ = claude()
    request = Request(model, "", [Message("user", [Text("Hi")])])
    stream = provider.stream(request)
    assert next(stream) == Delta("text", "Hello", 0)
    request.cancel.set()
    (last,) = stream
    assert last.stop_reason == "aborted"


# ---------------------------------------------------------------- the request


def test_the_request_byte_for_byte(web, claude):
    web.replies = [reply(HELLO)]
    run(claude("sonnet:high"), tools=[RUN], max_tokens=4096)
    path, headers, body = web.seen[0]
    assert path == "/v1/messages"
    assert body.decode() == (
        '{"model":"claude-sonnet-5-6","max_tokens":4096,"stream":true,"cache_control":{"type":"ephemeral"},'
        '"thinking":{"type":"adaptive","display":"omitted"},"output_config":{"effort":"high"},'
        '"tools":[{"name":"python","description":"Run code.","input_schema":{"type":"object",'
        '"properties":{"code":{"type":"string"}}}}],'
        '"system":[{"type":"text","text":"Be brief.","cache_control":{"type":"ephemeral","ttl":"1h"}}],'
        '"messages":[{"role":"user","content":[{"type":"text","text":"Hi"}]}]}'
    )
    assert headers["content-type"] == "application/json"
    assert headers["accept"] == "text/event-stream"
    assert headers["anthropic-version"] == "2026-10-21"
    assert headers["x-api-key"] == KEY
    assert not {"authorization", "anthropic-beta"} & set(headers)


def test_a_conversation_that_was_changed_goes_on_without_the_old_thinking(web, claude):
    why = "messages.1.content.0: the thinking block is bound to a different conversation"
    refused = reply({"type": "error", "error": {"type": "invalid_request_error", "message": why}}, status=400)
    web.replies = [refused, reply(HELLO)]
    made = claude("sonnet")
    assert run(made, session_id="s")[1].text == "Hello"
    run(made, session_id="s")  # and is not refused again
    dropped = {"prefix_mismatch_behavior": "drop_block"}
    assert [web.body(n)["thinking"].get("block_binding") for n in range(3)] == [None, dropped, dropped]
    assert web.seen[1][1]["anthropic-beta"] == "thinking-binding-controls-2026-08-01"
    assert "anthropic-beta" not in web.seen[0][1]


def test_a_conversation_goes_back_unchanged(web, claude):
    web.replies = [reply(TOOLS), reply(HELLO)]
    made = claude()
    asked = Message("user", [Text("# Project"), Text("Hi")])
    first = run(made, asked)[1]
    results = [
        Message("tool", [Text("mpg 20"), Image(PNG)], tool_call_id="toolu_01A", tool_name="python"),
        Message("tool", [Text("No such file"), Text(" ")], tool_call_id="toolu_01B", tool_name="read", is_error=True),
    ]
    run(made, asked, first, *results)
    image = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(PNG).decode()},
    }
    one, two = web.body(0), web.body(1)
    assert {k: v for k, v in one.items() if k != "messages"} == {k: v for k, v in two.items() if k != "messages"}
    assert one["messages"][0]["content"] == [
        {"type": "text", "text": "# Project", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        {"type": "text", "text": "Hi"},
    ]
    assert two["messages"] == [
        one["messages"][0],
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "The user wants mpg.", "signature": "EqQB/sig=="},
                {"type": "redacted_thinking", "data": "EmwK=="},
                {"type": "text", "text": "Je calcule — ça."},
                {"type": "tool_use", "id": "toolu_01A", "name": "python", "input": {"code": "df.groupby(1)"}},
                {"type": "tool_use", "id": "toolu_01B", "name": "read", "input": {"path": "a.py"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_01A", "content": [{"type": "text", "text": "mpg 20"}, image]},
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_01B",
                    "content": [{"type": "text", "text": "No such file"}],
                    "is_error": True,
                },
            ],
        },
    ]  # fmt: skip


def test_a_failed_result_with_a_figure_has_no_error_mark(web, claude):
    """The API is reported to refuse an image in a result that is marked as an error."""
    web.replies = [reply(TOOLS), reply(HELLO)]
    made = claude()
    first = run(made)[1]
    failed = [
        Message("tool", [Text("ZeroDivisionError"), Image(PNG)], tool_call_id="toolu_01A", is_error=True),
        Message("tool", [Text("No such file")], tool_call_id="toolu_01B", is_error=True),
    ]
    run(made, first, *failed)
    figure, plain = web.body()["messages"][-1]["content"]
    assert [part["type"] for part in figure["content"]] == ["text", "image"]
    assert "is_error" not in figure
    assert plain["is_error"] is True
    blind = replace(made[1], images=False)
    (sent,) = anthropic._content(failed[0], blind)
    assert [part["type"] for part in sent["content"]] == ["text", "text"]
    assert sent["is_error"] is True


def test_reasoning_without_its_words_goes_back(web, claude):
    """With `display: omitted` a thinking block has a signature and no text."""
    web.replies = [reply(sse(start(), opened(0, "thinking", thinking="", signature="S"), closed(0), *stopped()))]
    made = claude()
    message = run(made)[1]
    assert message.content == [Thinking("", "S")]
    run(made, Message("user", [Text("a")]), message, Message("user", [Text("b")]))
    assert web.body()["messages"][1]["content"] == [{"type": "thinking", "thinking": "", "signature": "S"}]


def test_reasoning_that_lost_a_secret_goes_back_without_its_words(web, claude):
    """A session file is redacted, and the provider refuses changed words with their old signature."""
    web.replies = [reply(sse(start(), opened(0, "thinking", thinking="", signature="S"), closed(0), *stopped()))]
    made = claude()
    message = run(made)[1]
    message.content = [Thinking("The key is [secret:anthropic-key] so", "S")]
    run(made, Message("user", [Text("a")]), message, Message("user", [Text("b")]))
    assert web.body()["messages"][1]["content"] == [{"type": "thinking", "thinking": "", "signature": "S"}]


@pytest.mark.parametrize(
    "odd",
    [
        [delta(0, "signature_delta"), closed(0)],
        [closed(0), {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_details": "x"}}],
    ],
)
def test_an_odd_side_field_does_not_end_the_reply(web, claude, odd):
    opening = opened(0, "thinking", thinking="Hm", signature="")
    answer = [opened(1, "text", text="Hi"), closed(1)]
    web.replies = [reply(sse(start(), opening, *odd[:1], *answer, *odd[1:], *stopped()))]
    message = run(claude())[1]
    assert (message.stop_reason, message.text) == ("stop", "Hi")


def test_history_of_another_model(web, claude):
    web.replies = [reply(HELLO)]
    long = "call|item:" + "x" * 80
    foreign = Message(
        "assistant",
        [Thinking("I think", "S"), Thinking("", None, "D"), Thinking("", "S"), Text("\n"), ToolCall(long, "f")],
        provider="openai",
        model="gpt-6",
    )
    run(claude(), Message("user", [Text("a")]), foreign, Message("tool", [], tool_call_id=long))
    _, assistant, result = web.body()["messages"]
    text, call = assistant["content"]
    assert text == {"type": "text", "text": "I think"}
    assert re.fullmatch("call_[0-9a-f]{24}", call["id"])
    assert result["content"] == [{"type": "tool_result", "tool_use_id": call["id"]}]
    assert call["input"] == {}


def test_images(web, claude):
    web.replies = [reply(HELLO)]
    messages = [
        Message("user", [Image(PNG, "image/webp")]),
        Message("assistant", [ToolCall("t", "plot")]),
        Message("tool", [Image(PNG)], tool_call_id="t"),
    ]
    provider, model, _ = claude()
    run((provider, model, None), *messages)
    user, _, result = web.body()["messages"]
    assert user["content"][0]["source"]["media_type"] == "image/webp"
    assert [b["type"] for b in result["content"][0]["content"]] == ["text", "image"]
    assert result["content"][0]["content"][0]["text"] == "(see attached image)"
    model.images = False
    run((provider, model, None), *messages)
    user, _, result = web.body()["messages"]
    note = {"type": "text", "text": "(image omitted: this model does not accept images)"}
    assert user["content"] == result["content"][0]["content"] == [note]


def operator(text):
    return Message("user", [Text(text)], meta={"kind": "operator"})


@pytest.mark.parametrize(("ref", "role"), [("sonnet", "system"), ("anthropic/claude-sonnet-5", "user")])
def test_operator_messages(web, claude, ref, role):
    web.replies = [reply(HELLO)]
    user, spoken = Message("user", [Text("a")]), Message("assistant", [Text("b")])
    run(claude(ref), user, operator("one"), operator("two"), spoken, user, operator("three"))
    messages = web.body()["messages"]
    assert [m["role"] for m in messages] == ["user", role, "assistant", "user", role]
    assert [b["text"] for b in messages[1]["content"]] == ["one", "two"]
    # not after a reply, and not before the person speaks
    run(claude(ref), operator("zero"), user, operator("one"), user, spoken, operator("two"))
    assert [m["role"] for m in web.body()["messages"]] == ["user"] * 4 + ["assistant", "user"]


@pytest.mark.parametrize(
    ("ref", "asked", "thinking", "effort", "most"),
    [
        ("sonnet", None, "adaptive", None, 128000),
        ("sonnet:max", None, "adaptive", "max", 128000),
        ("sonnet:off", None, "adaptive", "low", 128000),  # it always thinks, so off is its lowest level
        ("haiku:off", 500, "disabled", None, 500),
        ("anthropic/claude-haiku-4-5", None, None, None, 64000),
        ("anthropic/claude-haiku-4-5:minimal", None, 1024, None, 64000),
        ("anthropic/claude-haiku-4-5:medium", None, 8192, None, 64000),
        ("anthropic/claude-haiku-4-5:high", 1000, 16384, None, 17408),
        ("anthropic/claude-haiku-4-5", 90000, None, None, 64000),
        ("anthropic/claude-next-9", None, None, None, 16384),
        ("anthropic/claude-next-9:high", None, "adaptive", "high", 16384),
        ("anthropic/claude-next-9:minimal", None, "adaptive", "low", 16384),
        ("anthropic/claude-next-9:off", None, None, None, 16384),
    ],
)
def test_thinking_follows_the_facts_of_the_model(web, claude, ref, asked, thinking, effort, most):
    web.replies = [reply(HELLO)]
    run(claude(ref), max_tokens=asked)
    body, headers = web.body(), web.seen[0][1]
    assert body["max_tokens"] == most
    assert body.get("output_config") == (effort and {"effort": effort})
    budget = isinstance(thinking, int)
    assert headers.get("anthropic-beta") == ("interleaved-thinking-2025-05-14" if budget else None)
    if budget:
        assert body["thinking"] == {"type": "enabled", "budget_tokens": thinking}
    else:
        assert body.get("thinking", {}).get("type") == thinking
    assert not {"temperature", "top_p", "top_k"} & set(body)


def test_a_budget_without_room_sends_no_thinking(claude):
    _, model, _ = claude("anthropic/claude-haiku-4-5")
    model.max_output = 1000
    assert anthropic.plan_thinking(Request(model, "", [], thinking="low")) == (None, None, 1000)
    model.max_output = 3000
    plan = {"type": "enabled", "budget_tokens": 1976}, None, 3000
    assert anthropic.plan_thinking(Request(model, "", [], thinking="high")) == plan


def test_the_least_budget_of_a_model_counts_without_a_greatest():
    model = _providers._catalog.declared(ModelInfo("lab", "m", max_output=9000), {"budget": {"min": 3000}})
    assert anthropic.plan_thinking(Request(model, "", [], thinking="low"))[0] == {
        "type": "enabled",
        "budget_tokens": 3000,
    }


def test_output_is_at_most_half_the_window(claude):
    _, model, _ = claude()
    model.context_window = 100_000
    assert anthropic.plan_thinking(Request(model, "", []))[2] == 50_000


def test_a_person_who_watches_sees_a_summary(web, claude):
    web.replies = [reply(HELLO)]
    with _config.override(interactive=True):
        run(claude())
    assert web.body()["thinking"] == {"type": "adaptive", "display": "summarized"}


def test_structured_output(web, claude):
    web.replies = [reply(HELLO)]
    schema = {
        "type": "object",
        "properties": {"é": {"type": "integer"}},
        "required": ["é"],
        "additionalProperties": False,
    }
    run(claude("sonnet:low"), schema=schema)
    body = web.body()
    assert body["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": schema}}
    assert len(body["messages"]) == 1
    run(claude("anthropic/claude-next-9"), schema=schema)  # nothing is known of it
    body = web.body()
    assert "output_config" not in body
    text = body["messages"][-1]["content"][0]["text"]
    assert text.endswith(':{"é":{"type":"integer"}},"required":["é"],"additionalProperties":false}')


def test_a_model_without_tools_gets_none(web, claude):
    web.replies = [reply(HELLO)]
    provider, model, _ = claude()
    model.tools = False
    run((provider, model, None), tools=[RUN], system="")
    assert not {"tools", "system"} & set(web.body())


def test_the_cache_lasts_an_hour_once_a_session_has_paused(web, claude, monkeypatch):
    web.replies = [reply(HELLO)]
    clock = [1000.0]
    monkeypatch.setattr(anthropic.time, "time", lambda: clock[0])
    made, lives = claude(), []
    for wait in (0, 200, 241, 1):
        clock[0] += wait
        run(made, session_id="s1")
        lives.append(web.body()["cache_control"].get("ttl"))
    assert lives == [None, None, "1h", "1h"]
    run(made, session_id="s2")
    assert web.body()["cache_control"] == {"type": "ephemeral"}


# ---------------------------------------------------------------- keys, headers and other servers


def test_a_subscription_token_is_a_bearer_token(web, claude, monkeypatch):
    web.replies = [reply(HELLO)]
    monkeypatch.setattr(anthropic, "key_for", lambda name: "sk-ant-oat01-0123456789")
    run(claude("anthropic/claude-haiku-4-5:low"))
    headers = web.seen[0][1]
    assert headers["authorization"] == "Bearer sk-ant-oat01-0123456789"
    assert headers["anthropic-beta"] == "interleaved-thinking-2025-05-14,oauth-2025-04-20"
    assert "x-api-key" not in headers


def test_configured_headers_never_replace_the_adapters(web, claude):
    web.replies = [reply(HELLO)]
    extra = {
        "X-Api-Key": "other",
        "Authorization": "Bearer other",
        "Anthropic-Version": "1999-01-01",
        "Anthropic-Beta": "a-1, interleaved-thinking-2025-05-14",
        "X-Team": "lab",
    }
    run(claude("anthropic/claude-haiku-4-5:low", headers=extra))
    headers = web.seen[0][1]
    assert (headers["x-api-key"], headers["x-team"], headers["anthropic-version"]) == (KEY, "lab", "2026-10-21")
    assert headers["anthropic-beta"] == "a-1,interleaved-thinking-2025-05-14"
    assert "authorization" not in headers


def test_a_compatible_server(web, monkeypatch):
    """An endpoint of one's own: a bearer key, no cache markers, and an address with or without /v1."""
    web.replies = [reply(HELLO)]
    monkeypatch.setattr(_providers, "_origins", {})
    monkeypatch.setenv("LAB_KEY", "lab-0123456789")
    lab = {
        "api": "anthropic",
        "base_url": f"{web.url}/anthropic/v1",
        "env": ["LAB_KEY"],
        "auth_header": "authorization",
        "cache_control_format": "none",
    }
    with _config.override(providers={"lab": lab}):
        made = _providers.resolve("lab/some-model")
        _, message = run(made, Message("user", [Text("a"), Text("b")]), tools=[RUN])
    path, headers, body = web.seen[0]
    assert path == "/anthropic/v1/messages"
    assert headers["authorization"] == "Bearer lab-0123456789"
    assert b"cache_control" not in body
    assert (message.text, message.provider) == ("Hello", "lab")


def test_a_key_bound_to_another_address_is_not_sent(web, claude):
    web.replies = [reply(HELLO)]
    run(claude())
    with (
        _config.override(providers={"anthropic": {"base_url": "http://127.0.0.1:9"}}),
        pytest.raises(SetupError, match="belongs to"),
    ):
        run(claude())


def test_models(claude):
    provider = claude(models=[{"id": "claude-next-9", "context_window": 5}])[0]
    offered = {m.id: m for m in provider.models()}
    assert isinstance(offered["claude-sonnet-5-5"], ModelInfo)
    assert offered["claude-next-9"].context_window == 5


def test_importing_the_adapters_is_light():
    heavy = ("httpx2", "rich", "prompt_toolkit", "yaml", "asyncio", "numpy", "pandas")
    code = f"import sys, pyptr._providers.anthropic, pyptr._providers.bedrock; print([m for m in {heavy} if m in sys.modules])"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout == "[]\n"


# ---------------------------------------------------------------- hostile and odd replies


@pytest.fixture
def replay(claude, monkeypatch):
    """Runs one request on the given chunks, without a server."""

    def go(*chunks, made=None, **fields):
        monkeypatch.setattr(anthropic._http, "stream_bytes", lambda *args, **kw: iter(chunks))
        return run(made or claude(), **fields)

    return go


def test_the_reply_is_the_same_however_it_is_cut(replay):
    whole = replay(TOOLS)
    assert replay(*(TOOLS[i : i + 1] for i in range(len(TOOLS)))) == whole
    rng = random.Random(1)
    for _ in range(30):
        cuts = sorted(rng.choices(range(len(TOOLS) + 1), k=5))
        assert replay(*(TOOLS[a:b] for a, b in zip([0, *cuts], [*cuts, len(TOOLS)], strict=True))) == whole


def test_no_reply_makes_the_adapter_raise(replay, claude):
    """Every value of the events, replaced in turn by one of another type or left out."""
    events = [json.loads(line[6:]) for line in TOOLS.decode().splitlines() if line.startswith("data: ")]

    def places(value, path=()):
        for key in value if isinstance(value, dict) else range(len(value)) if isinstance(value, list) else ():
            yield (*path, key)
            yield from places(value[key], (*path, key))

    made = claude()
    with _config.override(max_attempts=1):
        for path in list(places(events)):
            for wrong in (None, 3, "x", [], {}, [1], {"a": 1}, 10**400, True, ...):
                changed = copy.deepcopy(events)
                at = changed
                for key in path[:-1]:
                    at = at[key]
                if wrong is ...:
                    del at[path[-1]]
                else:
                    at[path[-1]] = wrong
                body = "".join(f"data: {json.dumps(e)}\n\n" for e in changed).encode()
                _, message = replay(body, made=made)
                assert message.stop_reason in ("stop", "tool_use", "length", "refusal", "error"), path
                assert message.error is None or isinstance(message.error, str)
                assert (message.stop_reason == "tool_use") <= bool(message.tool_calls)
                assert all(isinstance(call.args, dict) for call in message.tool_calls)
                to_json(message)


@pytest.mark.parametrize(
    ("event", "error"),
    [
        ({"type": "error", "error": "The backend is gone"}, "error: The backend is gone"),
        ({"type": "error", "message": "The backend is gone"}, "error: The backend is gone"),
        ({"type": "error", "error": {"type": "api_error", "message": "Oops", "details": "none"}}, "api_error: Oops"),
    ],
)
def test_errors_of_other_shapes_keep_their_words(replay, event, error):
    with _config.override(max_attempts=1):
        assert replay(sse(start(), event))[1].error == error


def test_usage_without_numbers_is_unknown(replay):
    message = {"type": "message_start", "message": {"usage": {}}}
    end = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {}}
    assert replay(sse(message, *said("x", end)))[1].usage.total is None


def test_a_null_total_does_not_hide_the_cache_writes(replay):
    written = {"ephemeral_5m_input_tokens": 3, "ephemeral_1h_input_tokens": 4}
    usage = replay(sse(start(input_tokens=5, cache_creation_input_tokens=None, cache_creation=written), *said("x")))
    assert usage[1].usage.cache_write == 7


def test_arguments_sent_whole_must_be_an_object(replay):
    call = opened(0, "tool_use", id="t", name="python", input=["1"])
    (call,) = replay(sse(start(), call, closed(0), *stopped("tool_use")))[1].tool_calls
    assert (call.args, "not an object" in call.error) == ({}, True)


def test_tool_use_without_a_call_is_a_stop(replay):
    assert replay(sse(start(), *said("Done", *stopped("tool_use"))))[1].stop_reason == "stop"


def test_a_request_that_is_not_json_is_an_error(web, claude):
    web.replies = [reply(HELLO)]
    message = run(claude(), tools=[ToolSpec("f", "", {"default": object()})])[1]
    assert message.stop_reason == "error"
    assert message.error.startswith("The request or its reply is not usable: TypeError")
    assert web.seen == []


def test_text_of_any_script_survives_both_ways(web, claude):
    text = "שלום \u2028 日本語 👩‍🔬 \x00\x85 \\u00e9 \"'"
    web.replies = [reply(sse(start(), *said(text)))]
    made = claude()
    message = run(made, Message("user", [Text(text)]))[1]
    assert message.text == text == web.body()["messages"][0]["content"][0]["text"]
    run(made, Message("user", [Text("half a pair \ud83d")]))
    assert web.body()["messages"][0]["content"][0]["text"] == "half a pair ?"


def test_a_request_does_not_change_what_it_was_given(web, claude):
    web.replies = [reply(HELLO)]
    messages = [Message("user", [Text("a"), Text("b")]), Message("user", [Text("c")], meta={"kind": "operator"})]
    schema = {"type": "object"}
    before = copy.deepcopy((messages, RUN, schema))
    made = claude()
    for _ in range(2):
        run(made, *messages, tools=[RUN], schema=schema)
    assert (messages, RUN, schema) == before
    assert web.seen[0][2] == web.seen[1][2]


def test_requests_of_several_threads_do_not_mix(web, claude):
    def echo(handler):
        text = json.loads(handler.body)["messages"][0]["content"][0]["text"]
        reply(sse(start(), *said(text)))(handler)

    web.replies = [echo]
    made, seen = claude(), {}

    def ask(n):
        seen[n] = run(made, Message("user", [Text(f"q{n}")]), session_id=f"s{n}")[1].text

    threads = [threading.Thread(target=ask, args=(n,)) for n in range(12)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert seen == {n: f"q{n}" for n in range(12)}


def test_closing_the_stream_early_ends_the_request(web, claude):
    release = threading.Event()
    web.replies = [hanging(sse(start(), *said("Some", closed(0))), release)]
    provider, model, _ = claude()
    others = threading.enumerate()
    stream = provider.stream(Request(model, "", [Message("user", [Text("Hi")])]))
    assert next(stream).text == "Some"
    (reader,) = [t for t in threading.enumerate() if t.name == "pyptr-http" and t not in others]
    stream.close()
    reader.join(30)
    assert not reader.is_alive()
    release.set()


def test_a_cancel_during_the_wait_for_a_retry(web, claude):
    web.replies = [reply({"error": {"type": "rate_limit_error", "message": "Slow"}}, 429, retry_after="50")]
    provider, model, _ = claude()
    request = Request(model, "", [Message("user", [Text("Hi")])])
    request.options["on_retry"] = lambda *args: request.cancel.set()
    (message,) = provider.stream(request)
    assert (message.stop_reason, len(web.seen)) == ("aborted", 1)


def test_retries_stop_at_the_limit(web, claude):
    web.replies = [reply(b"", 529, retry_after="0")]
    message = run(claude())[1]
    assert (message.stop_reason, len(web.seen)) == ("error", _config.get("max_attempts"))


def test_a_changed_conversation_that_does_not_think_leaves_the_old_thinking_out(web, claude):
    why = "messages.1.content.0: Invalid `signature`. The block is bound to a different conversation."
    refused = reply({"type": "error", "error": {"type": "invalid_request_error", "message": why}}, status=400)
    made = claude("haiku")
    past = [Thinking("Hm.", "sig"), Text("One.")]
    talk = [
        Message("user", [Text("Hi")]),
        Message("assistant", past, provider="anthropic", model=made[1].id, stop_reason="stop"),
        Message("user", [Text("Go on")]),
    ]
    web.replies = [refused, reply(HELLO)]
    # the setting is refused with thinking off, so the blocks have to go
    assert run(made, *talk, session_id="s", thinking="off")[1].text == "Hello"
    kinds = [[part["type"] for part in web.body(n)["messages"][1]["content"]] for n in range(2)]
    assert kinds == [["thinking", "text"], ["text"]]
    assert "block_binding" not in web.body(1)["thinking"] and "anthropic-beta" not in web.seen[1][1]
    assert talk[1].content == past


def test_a_conversation_refused_twice_ends_with_the_error(web, claude):
    why = "The block is bound to a different conversation."
    refused = reply({"type": "error", "error": {"type": "invalid_request_error", "message": why}}, status=400)
    web.replies = [refused]
    message = run(claude("sonnet"), session_id="s")[1]
    assert (message.stop_reason, len(web.seen)) == ("error", 2) and why in message.error
