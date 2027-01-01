"""The OpenAI adapters against a server on this computer that replays recorded streams."""

from __future__ import annotations

import gc
import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from pyptr import _config, _providers
from pyptr._errors import ProviderError, SetupError
from pyptr._providers import _catalog, _http, openai, record, resolve
from pyptr._providers.openai import OpenAIChat, OpenAIResponses, Reply, arguments
from pyptr._types import (
    Delta,
    Image,
    Message,
    ModelInfo,
    Request,
    Text,
    Thinking,
    ToolCall,
    ToolSpec,
    message_from_json,
    to_json,
)

KEY = "sk-test-0123456789abcdef"
TOOL = ToolSpec("python", "Run code", {"type": "object", "properties": {"code": {"type": "string"}}})
SCHEMA = {
    "type": "object",
    "properties": {"n": {"type": "integer"}},
    "required": ["n"],
    "additionalProperties": False,
}


@pytest.fixture
def server():
    """A server whose `replies` are used one per request, the last repeating: (status, body, headers) or a function
    of the request handler. `seen` holds (path, headers, body)."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length", 0)))
            sent = json.loads(body) if body else None
            web.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}, sent))
            reply = web.replies[min(len(web.seen), len(web.replies)) - 1]
            if callable(reply):
                reply = reply(self)
            if reply is None:
                return
            status, data, headers = reply
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data if isinstance(data, bytes) else json.dumps(data).encode())

        do_GET = do_POST

        def log_message(self, *args):
            pass

    web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    web.daemon_threads = True
    web.handle_error = lambda *args: None
    web.seen, web.replies = [], []
    web.root = f"http://127.0.0.1:{web.server_address[1]}"
    web.url = f"{web.root}/v1"
    threading.Thread(target=web.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield web
    web.shutdown()
    web.server_close()


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(openai, "_listings", {})
    monkeypatch.setattr(openai, "_told", set())
    monkeypatch.setattr(_providers, "_origins", {})  # one test key serves every provider


def sse(*events):
    return 200, "".join(f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events).encode(), {}


@pytest.fixture
def make(server, monkeypatch):
    """An adapter for a real row of the provider table, sent to the server here."""

    def build(name, **extra):
        rec = record(name)
        if rec.env:
            monkeypatch.setenv(rec.env[0], KEY)
        rec.base_url = server.url
        rec.extra = {**rec.extra, **extra}
        return (OpenAIResponses if rec.api == "openai-responses" else OpenAIChat)(rec)

    return build


def ask(adapter, model, *messages, **options):
    """Run one request; the deltas and the message."""
    if isinstance(model, str):
        model = _catalog.find(adapter.name, model) or ModelInfo(adapter.name, model)
    request = Request(model, options.pop("system", "Be brief."), list(messages) or [user("Hi")], **options)
    *deltas, message = adapter.stream(request)
    assert all(isinstance(d, Delta) and d.text for d in deltas)
    assert isinstance(message, Message)
    assert (message.provider, message.model) == (model.provider, model.id)
    return deltas, message


def user(*content):
    return Message("user", [Text(c) if isinstance(c, str) else c for c in content])


def result(id, *content, **kw):
    return Message(
        "tool", [Text(c) if isinstance(c, str) else c for c in content], tool_call_id=id, tool_name="python", **kw
    )


def text_of(deltas, kind="text"):
    return "".join(d.text for d in deltas if d.kind == kind)


# ---------------------------------------------------------------- arguments


def test_arguments():
    assert arguments("") == ({}, None)
    assert arguments('{"a": [1, 2.5], "b": "x\ny"}') == ({"a": [1, 2.5], "b": "x\ny"}, None)
    assert arguments(r'{"p": "\d+\\w \u00e9 \n"}') == ({"p": "\\d+\\w é \n"}, None)
    for bad in ('{"a": NaN}', '{"a": -Infinity}', '{"a": 1e999}', '{"a": ', '{"a":' + "[" * 200_000):
        args, error = arguments(bad)
        assert args == {}
        assert "not valid JSON" in error
    assert arguments("[1]") == ({}, "The arguments are not a JSON object.")


# ---------------------------------------------------------------- Responses

REASONING = {
    "id": "rs_1",
    "type": "reasoning",
    "summary": [{"type": "summary_text", "text": "**Plan**"}, {"type": "summary_text", "text": "Count rows."}],
    "encrypted_content": "gAAAAB==",
    "status": "completed",
}
KEPT = {k: v for k, v in REASONING.items() if k != "status"}
TOOLS_STREAM = [
    {"type": "response.created", "response": {"id": "resp_1", "status": "in_progress", "output": []}},
    {
        "type": "response.output_item.added",
        "output_index": 0,
        "item": {"id": "rs_1", "type": "reasoning", "summary": []},
    },
    {"type": "response.reasoning_summary_part.added", "item_id": "rs_1", "output_index": 0, "summary_index": 0},
    {"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "output_index": 0, "delta": "**Plan**"},
    {"type": "response.reasoning_summary_part.added", "item_id": "rs_1", "output_index": 0, "summary_index": 1},
    {"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "output_index": 0, "delta": "Count rows."},
    {"type": "response.output_item.done", "output_index": 0, "item": REASONING},
    {
        "type": "response.output_item.added",
        "output_index": 1,
        "item": {"id": "msg_1", "type": "message", "role": "assistant", "phase": "commentary", "content": []},
    },
    {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 1, "delta": "Checking é "},
    {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 1, "delta": "✓."},
    {
        "type": "response.output_item.added",
        "output_index": 2,
        "item": {"id": "fc_1", "type": "function_call", "call_id": "call_1", "name": "python", "arguments": ""},
    },
    {
        "type": "response.output_item.added",
        "output_index": 3,
        "item": {"id": "fc_2", "type": "function_call", "call_id": "call_2", "name": "read", "arguments": ""},
    },
    # the output index is wrong on purpose: the item id decides
    {"type": "response.function_call_arguments.delta", "item_id": "fc_2", "output_index": 2, "delta": '{"path":"a"}'},
    {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 2, "delta": '{"code":'},
    {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 2, "delta": '"1+1"}'},
    {
        "type": "response.completed",
        "response": {
            "id": "resp_1",
            "status": "completed",
            "output": [],
            "usage": {
                "input_tokens": 812,
                "input_tokens_details": {"cached_tokens": 512, "cache_write_tokens": 100},
                "output_tokens": 64,
            },
        },
    },
]


def done(*output, **response):
    return {"type": "response.completed", "response": {"id": "r", "output": list(output), **response}}


def said(text, **item):
    return {"type": "message", "id": "msg_9", "content": [{"type": "output_text", "text": text}], **item}


def test_responses_stream(server, make):
    server.replies = [sse(*TOOLS_STREAM)]
    deltas, message = ask(make("openai"), "gpt-6-luna")
    assert message.content == [
        Thinking("**Plan**\n\nCount rows.", None, message.content[0].data),
        Text("Checking é ✓."),
        ToolCall("call_1", "python", {"code": "1+1"}),
        ToolCall("call_2", "read", {"path": "a"}),
    ]
    assert json.loads(message.content[0].data) == KEPT
    assert message.stop_reason == "tool_use"
    usage = message.usage
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (200, 64, 512, 100)
    assert (usage.provider, usage.model, usage.request_id, usage.cost) == ("openai", "gpt-6-luna", "resp_1", None)
    assert text_of(deltas) == "Checking é ✓."
    assert text_of(deltas, "thinking") == "**Plan**\n\nCount rows."
    assert [d.index for d in deltas if d.kind == "tool"] == [3, 2, 2]


def test_responses_body(server, make):
    server.replies = [sse(done(said("ok")))]
    ask(make("openai"), "gpt-6.2-sol", tools=[TOOL], thinking="high", max_tokens=5, session_id="s1")
    path, headers, body = server.seen[0]
    assert path == "/v1/responses"
    assert headers["authorization"] == f"Bearer {KEY}"
    assert headers["accept"] == "text/event-stream"
    assert body == {
        "model": "gpt-6.2-sol",
        "store": False,
        "stream": True,
        "prompt_cache_key": "s1",
        "reasoning": {"effort": "high", "summary": "auto"},
        "include": ["reasoning.encrypted_content"],
        "max_output_tokens": 16,
        "tools": [
            {
                "type": "function",
                "name": "python",
                "description": "Run code",
                "parameters": TOOL.schema,
                "strict": False,
            }
        ],
        "input": [
            {
                "role": "developer",
                "content": [
                    {"type": "input_text", "text": "Be brief.", "prompt_cache_breakpoint": {"mode": "explicit"}}
                ],
            },
            {"role": "user", "content": [{"type": "input_text", "text": "Hi"}]},
        ],
    }


@pytest.mark.parametrize(("model", "marked"), [("gpt-5.2", False), ("gpt-5.5", False), ("gpt-5.6", True)])
def test_responses_mark_the_cache_only_from_gpt_5_6_on(make, model, marked):
    found = next(m for m in _catalog.listing("openai") if m.id.startswith(model))
    body = make("openai").body(Request(found, "Be brief.", [user("Hi")]))
    assert "prompt_cache_options" not in body
    assert ("prompt_cache_breakpoint" in body["input"][0]["content"][0]) is marked


UNVERIFIED = {
    "message": "Your organization must be verified to generate reasoning summaries. Please go to the settings.",
    "type": "invalid_request_error",
    "param": "reasoning.summary",
    "code": "unsupported_value",
}


def test_responses_go_on_without_summaries_that_the_organization_may_not_have(server, make):
    server.replies = [(400, {"error": UNVERIFIED}, {}), sse(done(said("ok")))]
    adapter = make("openai")
    for level in ("high", None):
        assert ask(adapter, "gpt-6.2-sol", thinking=level)[1].text == "ok"
    first, second, third = (body for _, _, body in server.seen)  # it is asked for once in a process
    assert first["reasoning"] == {"effort": "high", "summary": "auto"}
    assert second["reasoning"] == {"effort": "high"}
    assert "reasoning" not in third
    assert second["include"] == third["include"] == ["reasoning.encrypted_content"]


def test_responses_explicit_cache_mode_off(server, make):
    server.replies = [sse(done(said("ok")))]
    ask(make("openai", explicit_cache_mode=False), "gpt-6-luna")
    body = server.seen[0][2]
    assert "prompt_cache_options" not in body
    assert body["input"][0]["content"] == [{"type": "input_text", "text": "Be brief."}]


@pytest.mark.parametrize(
    ("model", "level", "reasoning", "encrypted"),
    [
        ("gpt-6-luna", None, {"summary": "auto"}, True),
        ("gpt-6-luna", "off", {"effort": "none"}, False),
        ("gpt-6.2-sol", "off", {"effort": "low", "summary": "auto"}, True),  # it cannot stop thinking
        ("gpt-5.2", "max", {"effort": "xhigh", "summary": "auto"}, True),
        ("gpt-99", None, None, False),
        ("gpt-99", "off", None, False),
        ("gpt-99", "high", {"effort": "high", "summary": "auto"}, True),
    ],
)
def test_responses_thinking(server, make, model, level, reasoning, encrypted):
    server.replies = [sse(done(said("ok")))]
    ask(make("openai"), model, thinking=level)
    body = server.seen[0][2]
    assert body.get("reasoning") == reasoning
    assert ("include" in body) == encrypted


def test_responses_carry_the_conversation_back(server, make):
    server.replies = [sse(*TOOLS_STREAM), sse(done(said("ok")))]
    adapter = make("openai")
    _, message = ask(adapter, "gpt-6-luna")
    message = message_from_json(json.loads(json.dumps(to_json(message))))  # as a recording keeps it
    operator = Message("user", [Text("Mode: plan")], meta={"kind": "operator"})
    follow = [result("call_1", "2", Image(b"png")), result("call_2"), operator]
    ask(adapter, "gpt-6-luna", user("Hi"), message, *follow)
    assert server.seen[1][2]["input"][2:] == [
        KEPT,
        {"type": "message", "role": "assistant", "content": "Checking é ✓.", "phase": "commentary"},
        {"type": "function_call", "call_id": "call_1", "name": "python", "arguments": '{"code":"1+1"}'},
        {"type": "function_call", "call_id": "call_2", "name": "read", "arguments": '{"path":"a"}'},
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": [
                {"type": "input_text", "text": "2"},
                {"type": "input_image", "detail": "auto", "image_url": "data:image/png;base64,cG5n"},
            ],
        },
        {"type": "function_call_output", "call_id": "call_2", "output": "(no tool output)"},
        {"role": "developer", "content": [{"type": "input_text", "text": "Mode: plan"}]},
    ]
    # another model gets the thinking as text, and none of the opaque values
    ask(adapter, "gpt-6.2-sol", user("Hi"), message)
    first, second = server.seen[2][2]["input"][2:4]
    assert first["content"] == "**Plan**\n\nCount rows.\n\n"
    assert second == {"type": "message", "role": "assistant", "content": "Checking é ✓."}


def test_responses_two_messages_in_one_reply(server, make):
    """GPT-5.6 may say a comment and its answer as two messages of one reply."""
    parts = said("It was refused.", phase="commentary"), {**said("I could not.", phase="final_answer"), "id": "msg_8"}
    stream = []
    for index, item in enumerate(parts):
        begun = {**item, "content": []}
        text = item["content"][0]["text"]
        stream += [
            {"type": "response.output_item.added", "output_index": index, "item": begun},
            {"type": "response.output_text.delta", "output_index": index, "item_id": item["id"], "delta": text[:4]},
            {"type": "response.output_text.delta", "output_index": index, "item_id": item["id"], "delta": text[4:]},
            {"type": "response.output_item.done", "output_index": index, "item": item},
        ]
    server.replies = [sse(*stream, done(*parts)), sse(done(*parts))]
    for _ in range(2):  # in pieces, and only at the end
        deltas, message = ask(make("openai"), "gpt-6-luna")
        assert message.text == text_of(deltas) == "It was refused.\n\nI could not."
        assert message.meta == {"phase": ["commentary", "final_answer"]}


def test_responses_thinking_off_for_a_declared_model(make):
    model = ModelInfo("lab", "gpt-5.6-luna-2026-07-09", thinking=True)  # not in the catalogue
    body = make("openai").body(Request(model, "", [user("Hi")], thinking="off"))
    assert body["reasoning"] == {"effort": "none"} and "include" not in body


def test_responses_prefix_is_the_same_bytes(make):
    adapter = make("openai")
    call = Message("assistant", [ToolCall("c", "python", {"b": 1, "a": "é"})], provider="openai", model="gpt-6-luna")
    messages = [user("Hi"), call]
    model = _catalog.find("openai", "gpt-6-luna")
    first = openai.compact(adapter.body(Request(model, "S", messages, tools=[TOOL]))["input"])
    second = openai.compact(adapter.body(Request(model, "S", [*messages, result("c", "x")], tools=[TOOL]))["input"])
    assert second.startswith(first[:-1])


def test_responses_reasoning_without_its_item_is_not_sent(make):
    model = _catalog.find("openai", "gpt-6-luna")
    cut = Message("assistant", [Thinking("hm", None, json.dumps(KEPT))], provider="openai", model="gpt-6-luna")
    bare = Message("assistant", [Thinking("hm"), Text("a")], provider="openai", model="gpt-6-luna")
    items = make("openai").body(Request(model, "", [user("Hi"), cut, bare]))["input"]
    assert [item.get("role") for item in items] == ["user", "assistant"]


def test_responses_ids_of_other_providers(make):
    model = _catalog.find("openai", "gpt-6-luna")
    call = Message("assistant", [ToolCall("functions.python:0", "python", {})], provider="x", model="y")
    items = make("openai").body(Request(model, "", [call, result("functions.python:0", "1")]))["input"]
    assert items[0]["call_id"] == items[1]["call_id"]
    assert items[0]["call_id"].replace("_", "").replace("-", "").isalnum()
    assert openai.wire_id("a.b") != openai.wire_id("a:b")
    assert len(openai.wire_id("x" * 100)) == 64


def test_responses_final_items_fill_gaps(server, make):
    late = {"id": "rs_1", "type": "reasoning", "summary": [{"type": "summary_text", "text": "Thinking."}]}
    server.replies = [
        sse(
            {"type": "response.output_item.done", "output_index": 0, "item": late},
            {"type": "response.output_item.added", "output_index": 1, "item": {"id": "msg_9", "type": "message"}},
            {"type": "response.output_text.delta", "output_index": 1, "delta": "Do"},
            done({**late, "encrypted_content": "late=="}, said("Done.", phase="final_answer")),
        )
    ]
    deltas, message = ask(make("openai"), "gpt-6-luna")
    assert json.loads(message.content[0].data)["encrypted_content"] == "late=="
    assert message.content[1:] == [Text("Done.")]
    assert message.meta == {"phase": ["final_answer"]}
    assert text_of(deltas) == "Done."
    assert message.usage.input is None  # nothing reported is unknown, not zero


def test_responses_structured_output(server, make):
    server.replies = [sse(done(said('{"n": 1}')))]
    adapter = make("openai")
    ask(adapter, "gpt-6-luna", schema=SCHEMA)
    ask(adapter, "gpt-6-luna", schema={**SCHEMA, "required": []})
    ask(adapter, "gpt-5.2-pro", schema=SCHEMA)
    one, two, three = (body for _, _, body in server.seen)
    assert one["text"] == {"format": {"type": "json_schema", "name": "answer", "schema": SCHEMA, "strict": True}}
    assert two["text"]["format"]["strict"] is False
    assert "text" not in three
    assert three["input"][-1]["content"].endswith(openai.compact(SCHEMA))


@pytest.mark.parametrize(
    ("event", "stop", "error"),
    [
        ({"incomplete_details": {"reason": "max_output_tokens"}}, "length", None),
        ({"incomplete_details": {"reason": "content_filter"}}, "refusal", "content_filter"),
        ({"incomplete_details": None}, "error", "no reason given"),
        ({"incomplete_details": {"reason": ["odd"]}}, "error", "odd"),
        ({"incomplete_details": {"reason": "max_tool_calls"}}, "length", None),
    ],
)
def test_responses_incomplete(server, make, event, stop, error):
    server.replies = [sse({"type": "response.incomplete", "response": {"output": [said("Long")], **event}})]
    told = []
    _, message = ask(make("openai"), "gpt-6-luna", options={"notice": told.append})
    assert message.stop_reason == stop
    assert message.content == [Text("Long")]
    assert message.error is None if error is None else error in message.error
    assert told == (["The provider ended the reply with: max_tool_calls."] if "max_tool" in str(event) else [])


def test_responses_refusal(server, make):
    refusal = {"type": "message", "id": "m", "content": [{"type": "refusal", "refusal": "I cannot."}]}
    server.replies = [sse(done(refusal))]
    _, message = ask(make("openai"), "gpt-6-luna")
    assert (message.stop_reason, message.text) == ("refusal", "I cannot.")
    assert message.error == "The model declined to answer."


def test_responses_final_item_without_arguments_keeps_the_streamed_ones(server, make):
    bare = {"type": "function_call", "id": "fc_1", "call_id": "c", "name": "read"}
    server.replies = [
        sse(
            {"type": "response.output_item.added", "output_index": 0, "item": bare},
            {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '{"path":"a"}'},
            done({**bare, "arguments": ""}, usage={}),
        )
    ]
    _, message = ask(make("openai"), "gpt-6-luna")
    assert message.tool_calls == [ToolCall("c", "read", {"path": "a"})]
    assert message.usage.input is None  # an empty report says nothing


def test_reasoning_that_redaction_changed_is_not_sent(make):
    spoiled = json.dumps({**KEPT, "encrypted_content": "gAAA-[secret:hf-token]-x"})
    message = Message("assistant", [Thinking("hm", None, spoiled), Text("a")], provider="openai", model="gpt-6-luna")
    items = make("openai").body(Request(_catalog.find("openai", "gpt-6-luna"), "", [message]))["input"]
    assert items == [{"type": "message", "role": "assistant", "content": "a"}]


def test_empty_texts_are_not_sent(make):
    messages = [user("", "Hi"), user(""), result("c", "", Image(b"png")), user("", Image(b"png"))]
    items = make("openai").body(Request(_catalog.find("openai", "gpt-6-luna"), "", messages))["input"]
    assert [len(i.get("content") or i.get("output")) for i in items] == [1, 1, 1]
    chat = make("groq").body(Request(ModelInfo("groq", "x", images=True), "", messages))["messages"]
    assert [len(m["content"]) for m in chat if isinstance(m["content"], list)] == [2, 1]


def test_responses_failure_after_text_is_not_retried(server, make):
    failed = {"code": "server_error", "message": "The model failed."}
    server.replies = [sse(*TOOLS_STREAM[:-1], {"type": "response.failed", "response": {"error": failed}})]
    _, message = ask(make("openai"), "gpt-6-luna")
    assert (message.stop_reason, message.error) == ("error", "server_error: The model failed.")
    assert [type(b) for b in message.content] == [Thinking, Text]  # calls of a broken reply never run
    assert len(server.seen) == 1


def test_responses_error_before_text_is_retried(server, make):
    overloaded = {"type": "error", "code": "server_is_overloaded", "message": "Try later"}
    server.replies = [sse(TOOLS_STREAM[0], overloaded), sse(done(said("ok")))]
    retries = []
    _, message = ask(make("openai"), "gpt-6-luna", options={"on_retry": lambda *a: retries.append(a)})
    assert message.text == "ok"
    assert (retries[0][0], str(retries[0][2])) == (1, "server_is_overloaded: Try later")


def test_responses_overflow_is_named(server, make):
    too_long = {"code": "context_length_exceeded", "message": "Your input exceeds the context window of this model."}
    server.replies = [sse({"type": "error", "error": too_long}), (400, {"error": too_long}, {"x-request-id": "req_7"})]
    adapter = make("openai")
    _, message = ask(adapter, "gpt-6-luna")
    assert message.error.startswith("context_length_exceeded: Your input exceeds the context window")
    _, message = ask(adapter, "gpt-6-luna")
    assert "exceeds the context window" in message.error
    assert message.error.endswith("(request req_7)")
    assert len(server.seen) == 2


def test_responses_cut_short(server, make):
    server.replies = [sse(*TOOLS_STREAM[:9])]
    _, message = ask(make("openai"), "gpt-6-luna")
    assert (message.stop_reason, message.text) == ("error", "Checking é ")
    assert "ended before" in message.error


def test_responses_an_item_without_a_type_does_not_end_the_reply(server, make):
    untyped = {"id": "odd"}
    server.replies = [
        sse(
            {"type": "response.output_item.added", "output_index": 7, "item": untyped},
            {"type": "response.output_item.done", "output_index": 7, "item": untyped},
            done(said("ok")),
        )
    ]
    _, message = ask(make("openai"), "gpt-6-luna")
    assert (message.stop_reason, message.text) == ("stop", "ok")


# ---------------------------------------------------------------- chat: the stream


def chunk(finish=None, usage=None, **delta):
    return {"id": "chatcmpl-1", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], "usage": usage}


def fragment(args=None, **call):
    function = {k: v for k, v in {"name": call.pop("name", None), "arguments": args}.items() if v is not None}
    return {**call, "function": function}


CHAT_STREAM = [
    chunk(role="assistant", content="", reasoning_content="Two lookups. "),
    chunk(content="Checking "),
    chunk(content="both."),
    chunk(tool_calls=[fragment("", index=0, id="call_A", name="read")]),
    chunk(tool_calls=[fragment('{"pa', index=0)]),
    chunk(tool_calls=[fragment('{"pattern":"n"}', index=1, id="call_B", name="grep")]),
    chunk(tool_calls=[fragment('th":"a"}', index=0)]),
    chunk("tool_calls"),
    {
        "id": "chatcmpl-1",
        "choices": [],
        "usage": {
            "prompt_tokens": 1500,
            "completion_tokens": 96,
            "prompt_tokens_details": {"cached_tokens": 1024},
        },
    },
    "[DONE]",
]
OK = sse(chunk(content="ok"), chunk("stop"), "[DONE]")


def test_chat_stream(server, make):
    server.replies = [sse(*CHAT_STREAM)]
    deltas, message = ask(make("deepseek"), "deepseek-flash")
    assert message.content == [
        Thinking("Two lookups. ", "reasoning_content"),
        Text("Checking both."),
        ToolCall("call_A", "read", {"path": "a"}),
        ToolCall("call_B", "grep", {"pattern": "n"}),
    ]
    usage = message.usage
    assert message.stop_reason == "tool_use"
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (476, 96, 1024, 0)
    assert text_of(deltas) == "Checking both."
    assert usage.request_id == "chatcmpl-1"


def calls_of(make, server, *deltas):
    server.replies = [sse(*(chunk(tool_calls=[d]) for d in deltas), chunk("stop"), "[DONE]")]
    _, message = ask(make("groq"), "x")
    assert message.stop_reason == "tool_use"
    return message.tool_calls


def test_chat_calls_all_numbered_zero(server, make):
    a, b = fragment('{"x":1}', index=0, id="a", name="f"), fragment('{"x":2}', index=0, id="b", name="f")
    assert calls_of(make, server, a, b) == [ToolCall("a", "f", {"x": 1}), ToolCall("b", "f", {"x": 2})]


def test_chat_calls_without_index_or_id(server, make):
    whole = fragment({"x": 1}, name="f")  # arguments as an object
    one, two = calls_of(make, server, whole, fragment('{"x":', name="g"), fragment("2}"))
    assert (one.name, one.args, two.name, two.args) == ("f", {"x": 1}, "g", {"x": 2})
    assert one.id
    assert one.id != two.id


def test_chat_calls_with_bad_arguments(server, make):
    nan, cut = calls_of(
        make, server, fragment('{"x": NaN}', index=0, id="a", name="f"), fragment('{"x"', index=1, id="b", name="f")
    )
    assert nan.args == cut.args == {}
    assert "NaN" in nan.error
    assert cut.error


def test_chat_calls_whose_id_changes_with_every_piece(server, make):
    first, more = fragment('{"x":', index=0, id="a", name="f"), fragment("1}", index=0, id="b")
    assert calls_of(make, server, first, more) == [ToolCall("a", "f", {"x": 1})]


@pytest.mark.parametrize("name", ["groq", "mistral"])
@pytest.mark.parametrize(("id", "kept"), [(7, "7"), ("\ud800" * 50, "\ud800" * 50)])
def test_chat_odd_call_ids_do_not_break_the_next_request(server, make, name, id, kept):
    server.replies = [sse(chunk(tool_calls=[fragment("{}", index=0, id=id, name="f")]), chunk("stop")), OK]
    adapter = make(name)
    _, message = ask(adapter, "x")
    assert message.tool_calls == [ToolCall(kept, "f", {})]
    assert ask(adapter, "x", user("Hi"), message, result(kept, "1"))[1].text == "ok"
    sent = server.seen[1][2]["messages"]
    assert sent[2]["tool_calls"][0]["id"] == sent[3]["tool_call_id"]


def test_chat_arguments_that_are_no_object(server, make):
    (call,) = calls_of(make, server, fragment([1], index=0, id="a", name="f"))
    assert call == ToolCall("a", "f", {}, "The arguments are not a JSON object.")


@pytest.mark.parametrize("size", [1, 3, 7, 100])
def test_chat_think_tags(server, make, size):
    text = "\n<think>Plan: x < 3.</think>\n\nUse <think> tags."
    pieces = [text[i : i + size] for i in range(0, len(text), size)]
    server.replies = [sse(*(chunk(content=p) for p in pieces), chunk("stop"), "[DONE]")]
    _, message = ask(make("together"), "x")
    assert message.content == [Thinking("Plan: x < 3."), Text("\n\nUse <think> tags.")]


def test_chat_think_tags_that_never_come_or_never_close(server, make):
    adapter = make("together")
    for text, content in (
        ("<thi", [Text("<thi")]),
        ("<think>a</th", [Thinking("a</th")]),
        ("a<think>", [Text("a<think>")]),
    ):
        server.replies = [sse(chunk(content=text), chunk("stop"), "[DONE]")]
        assert ask(adapter, "x")[1].content == content


def test_chat_mistral_thinking_in_content(server, make):
    model = _catalog.find("mistral", "mistral-large-4")
    thinking = {"type": "thinking", "thinking": [{"type": "text", "text": "Hm."}]}
    server.replies = [sse(chunk(content=[thinking]), chunk(content=[{"type": "text", "text": "Yes"}]), chunk("stop"))]
    adapter = make("mistral")
    _, message = ask(adapter, model)
    assert message.content == [Thinking("Hm."), Text("Yes")]
    sent = adapter.body(Request(model, "", [message]))["messages"]
    assert sent == [{"role": "assistant", "content": [thinking, {"type": "text", "text": "Yes"}]}]


def test_chat_reasoning_details_go_back(server, make):
    model = _catalog.find("openrouter", "anthropic/claude-sonnet-5.5") or ModelInfo("openrouter", "m")
    a = {"type": "reasoning.text", "index": 0, "text": "One ", "id": None}
    b = {"type": "reasoning.text", "index": 0, "text": "two", "signature": "sig"}
    c = {"type": "reasoning.encrypted", "index": 1, "data": "xx"}
    server.replies = [
        sse(
            chunk(reasoning="One ", reasoning_details=[a]),
            chunk(reasoning="two", reasoning_details=[b, c]),
            chunk(content="Hi"),
            chunk("stop"),
        )
    ]
    adapter = make("openrouter")
    _, message = ask(adapter, model)
    whole = {**a, "text": "One two", "signature": "sig"}
    assert message.content[0].text == "One two"
    (sent,) = adapter.body(Request(model, "", [message]))["messages"]
    assert sent == {"role": "assistant", "content": "Hi", "reasoning": "One two", "reasoning_details": [whole, c]}
    (other,) = adapter.body(Request(ModelInfo("openrouter", "z"), "", [message]))["messages"]
    assert other == {"role": "assistant", "content": "One two\n\nHi"}


@pytest.mark.parametrize(
    ("finish", "stop", "error"),
    [
        ("stop", "stop", None),
        ("length", "length", None),
        ("tool_calls", "stop", None),  # it named a call and sent none
        ("content_filter", "refusal", "content_filter"),
        ("eos", "stop", None),  # Together
        ("error", "error", "stopped the reply: error"),
        ("timeout", "stop", None),
        (["stop"], "error", "['stop']"),
        (17, "error", "17"),
    ],
)
def test_chat_finish(server, make, finish, stop, error):
    server.replies = [sse(chunk(content="Hi"), chunk(finish), chunk(finish, {"prompt_tokens": 9}), "[DONE]")]
    told = []
    _, message = ask(make("groq"), "x", options={"notice": told.append})
    assert (message.stop_reason, message.text) == (stop, "Hi")
    assert message.error is None if error is None else error in message.error
    assert message.usage.input == 9  # it is paid, however it ended
    assert told == (["The provider ended the reply with: timeout."] if finish == "timeout" else [])


def staying(events, release):
    """Sends `events`, then nothing until `release` is set."""

    def send(handler):
        handler.send_response(200)
        handler.end_headers()
        handler.wfile.write(sse(*events)[1])
        handler.wfile.flush()
        release.wait(30)

    return send


def breaking(events):
    """Sends `events` and breaks the connection where more was announced."""
    status, data, _ = sse(*events)
    return status, data, {"content-length": str(len(data) + 1)}


def test_chat_ends_with_the_token_counts(server, make):
    release = threading.Event()
    server.replies = [staying(CHAT_STREAM[:-1], release)]
    began = time.monotonic()
    message = ask(make("groq"), "x")[1]
    release.set()
    assert (message.stop_reason, message.text, message.usage.output) == ("tool_use", "Checking both.", 96)
    assert time.monotonic() - began < 5


def test_chat_a_whole_reply_outlives_a_broken_or_silent_connection(server, make):
    detail = {"type": "reasoning.encrypted", "data": "x"}
    whole = chunk(content="Hi", reasoning_details=[detail]), chunk("stop")
    release = threading.Event()
    server.replies = [breaking(whole), staying(whole, release), breaking(whole[:1])]
    for _ in range(2):
        with _config.override(idle_timeout=0.2, first_byte_timeout=2):
            message = ask(make("openrouter"), "x")[1]
        assert (message.stop_reason, message.text) == ("stop", "Hi")
        assert json.loads(message.content[-1].data) == [detail]
    release.set()
    message = ask(make("openrouter"), "x")[1]
    assert (message.stop_reason, message.text) == ("error", "Hi")


def test_chat_a_refusal_goes_on_after_token_counts(server, make):
    usage = {"prompt_tokens": 9, "completion_tokens": 1}
    server.replies = [sse(chunk(refusal="I "), chunk(refusal="cannot", usage=usage), chunk(refusal="."), chunk("stop"))]
    message = ask(make("groq"), "x")[1]
    assert (message.stop_reason, message.text) == ("refusal", "I cannot.")


# ---------------------------------------------------------------- what every adapter does with a call and an error


@pytest.mark.parametrize(
    ("made_up", "kept"),
    [
        ("functions.python", "functions_python"),
        ("multi tool", "multi_tool"),
        ("x" * 70, "x" * 64),
        ("", "unknown_tool"),
    ],
)
def test_a_made_up_tool_name_can_go_back(server, make, made_up, kept):
    server.replies = [sse(chunk(tool_calls=[fragment("{}", index=0, id="c", name=made_up)]), chunk("tool_calls"))]
    assert [call.name for call in ask(make("groq"), "x")[1].tool_calls] == [kept]


def test_a_call_id_of_an_earlier_reply_is_replaced(server, make):
    server.replies = [sse(chunk(tool_calls=[fragment("{}", index=0, id="0", name="f")]), chunk("tool_calls"))]
    adapter = make("groq")
    first = ask(adapter, "x")[1]
    second = ask(adapter, "x", user("Hi"), first, result("0", "1"))[1]
    assert first.tool_calls[0].id == "0"
    assert second.tool_calls[0].id.startswith("call_")


def test_a_failure_says_whether_another_request_may_help(server, make):
    down = 503, {"error": {"message": "overloaded"}}, {"retry-after-ms": "1"}
    adapter = make("groq")
    server.replies = [down]
    with _config.override(max_attempts=2):
        message = ask(adapter, "x")[1]
    assert (len(server.seen), message.meta["retryable"]) == (2, False)  # the attempts are used up
    server.replies = [sse(chunk(content="Half"))]
    assert ask(adapter, "x")[1].meta["retryable"] is True
    server.replies = [sse(chunk(content="Half"), {"error": {"code": "insufficient_quota", "message": "No."}})]
    assert ask(adapter, "x")[1].meta["retryable"] is False
    server.replies = [OK]
    assert "retryable" not in ask(adapter, "x")[1].meta


def test_chat_stream_without_a_finish(server, make):
    server.replies = [sse(chunk(content="Half"))]
    assert ask(make("groq"), "x")[1].stop_reason == "error"
    assert ask(make("groq", supports_finish_reason=False), "x")[1].stop_reason == "stop"
    assert len(server.seen) == 2


def test_chat_error_in_the_stream(server, make):
    broken = {**chunk("error"), "error": {"code": 502, "message": f"Upstream failed for {KEY}"}}
    server.replies = [sse(chunk(content="Partial"), broken), sse({"error": "out of memory"})]
    _, message = ask(make("groq"), "x")
    assert (message.stop_reason, message.text) == ("error", "Partial")
    assert message.error.startswith("502: Upstream failed")
    assert KEY not in message.error
    assert ask(make("groq"), "x")[1].error == "out of memory"


def test_chat_events_that_cannot_be_read(server, make):
    for event in ("{oops", "[" * 100_000, "[1]", {"choices": 5}, {"choices": [{"delta": {"tool_calls": [1]}}]}):
        server.replies = [sse(chunk(content="a"), event, chunk("stop"))]
        _, message = ask(make("groq"), "x")
        assert (message.stop_reason, message.text) == ("error", "a")


def test_chat_an_odd_side_field_does_not_end_the_reply(server, make):
    detail = {"type": "reasoning.encrypted", "data": "x"}
    odd = (
        {"reasoning_details": ["x", detail]},
        {"reasoning_details": detail},  # one object, not in a list
        {"reasoning_details": "x"},
        {"content": [{"type": "thinking"}, {"type": "thinking", "thinking": ["x"]}]},
    )
    server.replies = [sse(chunk(**delta), chunk(content="Hi"), chunk("stop")) for delta in odd]
    messages = [ask(make("openrouter"), "x")[1] for _ in odd]
    assert [(m.stop_reason, m.text) for m in messages] == [("stop", "Hi")] * len(odd)
    assert [json.loads(m.content[-1].data) for m in messages[:2]] == [[detail]] * 2


@pytest.mark.parametrize(("name", "extra"), [("groq", {}), ("openai", {}), ("groq", {"type": "error"})])
def test_an_error_event_without_a_wrapper_is_told(server, make, name, extra):
    event = json.dumps({"message": "boom", **extra})
    server.replies = [(200, f"event: error\ndata: {event}\n\n".encode(), {})]
    _, message = ask(make(name), "x")
    assert (message.stop_reason, message.error) == ("error", "boom")
    assert len(server.seen) == 1


def test_chat_takes_the_name_of_the_limit_that_the_server_asks_for(server, make):
    """A gateway can serve GPT-5 models, which refuse the name that older servers know."""
    text = "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."
    wrong = (400, {"error": {"message": text, "type": "invalid_request_error", "param": "max_tokens"}}, {})
    server.replies = [wrong, OK, OK, OK, wrong, wrong]
    lab = make("groq", max_tokens_field="max_tokens")
    for model in ("gpt-new", "gpt-new", "llama-old"):  # it is asked once for each model
        assert ask(lab, model, max_tokens=9)[1].text == "ok"
    names = ["max_completion_tokens" if "max_completion_tokens" in body else "max_tokens" for _, _, body in server.seen]
    assert names == ["max_tokens", "max_completion_tokens", "max_completion_tokens", "max_tokens"]
    assert "HTTP 400" in ask(lab, "gpt-odd", max_tokens=9)[1].error and len(server.seen) == 6

    other = (400, {"error": {"message": "The prompt is empty."}}, {})
    busy = (422, {"error": {"message": text}}, {})
    server.replies += [wrong, other, busy, wrong, wrong]
    asked = [(lab, "gpt-odd", 9), (lab, "a", 9), (lab, "b", 9), (lab, "c", None), (make("groq"), "d", 9)]
    for n, (adapter, model, most) in enumerate(asked, 7):  # nothing would change in a second request
        assert ask(adapter, model, max_tokens=most)[1].error and len(server.seen) == n


def test_chat_waits_and_retries_after_429(server, make):
    server.replies = [(429, {"error": {"message": "slow down"}}, {"retry-after-ms": "1"}), OK]
    waits = []
    _, message = ask(make("groq"), "x", options={"on_retry": lambda n, delay, error: waits.append((n, delay))})
    assert message.text == "ok"
    assert waits == [(1, 0.001)]


def test_chat_spending_limit_is_final(server, make):
    server.replies = [(429, {"error": {"message": "stop", "code": "insufficient_quota"}}, {})]
    _, message = ask(make("groq"), "x")
    assert "HTTP 429" in message.error
    assert len(server.seen) == 1


def test_chat_cancel(server, make):
    waiting = threading.Event()

    def slow(handler):
        handler.send_response(200)
        handler.end_headers()
        handler.wfile.write(sse(chunk(content="One"))[1])
        handler.wfile.flush()
        waiting.wait(30)

    server.replies = [slow]
    request = Request(ModelInfo("groq", "x"), "", [user("Hi")])
    stream = make("groq").stream(request)
    assert next(stream).text == "One"
    request.cancel.set()
    (message,) = stream
    waiting.set()
    assert (message.stop_reason, message.text) == ("aborted", "One")


def test_chat_cancel_never_ends_as_stop(server, make):
    server.replies = [OK]
    request = Request(ModelInfo("groq", "x"), "", [user("Hi")])
    stream = make("groq").stream(request)
    next(stream)
    request.cancel.set()
    assert next(stream).stop_reason == "aborted"


def test_cancel_before_the_first_byte_and_while_waiting_to_retry(server, make):
    arrived, over = threading.Event(), threading.Event()

    def silent(handler):
        arrived.set()
        over.wait(30)

    server.replies = [silent, (503, {"error": "busy"}, {"retry-after": "50"})]
    adapter = make("groq")
    request = Request(ModelInfo("groq", "x"), "", [user("Hi")])
    threading.Thread(target=lambda: (arrived.wait(30), request.cancel.set()), daemon=True).start()
    (message,) = adapter.stream(request)
    over.set()
    assert message.stop_reason == "aborted"
    request = Request(ModelInfo("groq", "x"), "", [user("Hi")])
    request.options["on_retry"] = lambda *args: request.cancel.set()
    (message,) = adapter.stream(request)
    assert (message.stop_reason, len(server.seen)) == ("aborted", 2)


def test_one_adapter_serves_many_threads(server, make):
    def echo(handler):
        text = server.seen_by[handler.headers["x-session-id"]]
        return sse(*(chunk(content=c) for c in text), chunk("stop"), "[DONE]")

    server.seen_by = {f"s{i}": f"reply {i} é✓" * 20 for i in range(12)}
    server.replies = [echo]
    adapter, got = make("openrouter"), {}

    def run(id):
        got[id] = ask(adapter, ModelInfo("openrouter", "m"), session_id=id)[1].text

    threads = [threading.Thread(target=run, args=(id,)) for id in server.seen_by]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert got == server.seen_by


ODD = (None, 5, 1.5, True, "", "x", "\ud800", [], [1], [None], {}, {"a": 1}, {"type": "thinking"}, "9" * 50)


def places(value, path=()):
    """The path of everything inside a JSON value."""
    for key in value if isinstance(value, dict) else range(len(value)) if isinstance(value, list) else ():
        yield (*path, key)
        yield from places(value[key], (*path, key))


@pytest.mark.parametrize("name", ["openai", "openrouter", "mistral", "together", "google"])
def test_odd_replies_never_raise_and_can_be_sent_on(make, monkeypatch, name):
    """One value of a recorded stream at a time becomes something else."""
    from pyptr._providers.google import Google

    call = {"id": "g1", "name": "f", "args": {"a": 1}}
    part = {"text": "Hm", "thought": True, "thoughtSignature": "dGV4dA=="}
    answer = {"content": {"parts": [part, {"text": "Yes"}, {"functionCall": call}]}, "finishReason": "STOP"}
    counts = {"promptTokenCount": 9, "cachedContentTokenCount": 3, "candidatesTokenCount": 1}
    detail = {"type": "reasoning.text", "index": 0, "text": "Hm", "id": "d"}
    mixed = [{"type": "thinking", "thinking": [{"type": "text", "text": "Hm"}]}, {"type": "text", "text": "a"}]
    first = [chunk(reasoning="Hm", reasoning_details=[detail]), chunk(content=mixed)]
    streams = {
        "openai": [*TOOLS_STREAM[:-1], done(REASONING, said("ok", phase="x"), usage={"input_tokens": 3})],
        "google": [{"candidates": [answer], "usageMetadata": counts, "responseId": "r"}],
    }
    stream = streams.get(name, [*first, *CHAT_STREAM[:-1]])
    adapters = {n: make(n) for n in ("openai", "groq", "mistral", "openrouter")}
    adapters["google"] = Google(record("google"))
    adapter = adapters.get(name) or make(name)
    monkeypatch.setattr(openai, "key_for", lambda name: None)
    model = ModelInfo(name, "x", images=True, thinking=True)
    stops = set()
    with _config.override(max_attempts=1):
        for i, path in enumerate(places(stream)):
            events = json.loads(json.dumps(stream))
            *parents, last = path
            place = events
            for key in parents:
                place = place[key]
            place[last] = ODD[i % len(ODD)]
            monkeypatch.setattr(openai, "stream_sse", lambda *a, sent=events, **k: (("", json.dumps(e)) for e in sent))
            _, message = ask(adapter, model, options={"notice": str})
            stops.add(message.stop_reason)
            assert (message.error is None) == (message.stop_reason in ("stop", "tool_use", "length"))
            message = message_from_json(json.loads(json.dumps(to_json(message))))
            for other in adapters.values():
                to = ModelInfo(other.name, "x", images=True, thinking=True)
                follow = [message, *(result(c.id, "1") for c in message.tool_calls)]
                assert all(isinstance(m, Message) for m in list(other.stream(Request(to, "", follow)))[-1:])
    assert {"tool_use", "error"} <= stops


def test_a_stream_can_be_dropped(server, make):
    server.replies = [OK]
    stream = make("groq").stream(Request(ModelInfo("groq", "x"), "", [user("Hi")]))
    next(stream)
    stream.close()
    assert list(stream) == []


ADAPTERS = {
    "anthropic": ("https://api.example/v1", "ANTHROPIC_API_KEY"),
    "openai": ("https://api.example/v1", "OPENAI_API_KEY"),
    "groq": ("https://api.example/v1", "GROQ_API_KEY"),
    "google": ("https://api.example/v1", "GEMINI_API_KEY"),
    "bedrock": ("https://bedrock-runtime.us-east-1.amazonaws.com", "AWS_BEARER_TOKEN_BEDROCK"),
}


def routed(monkeypatch, name, **extra):
    """The adapter `resolve()` would make for a provider, with a key."""
    url, variable = ADAPTERS[name]
    monkeypatch.setenv(variable, KEY)
    rec = record(name)
    rec.base_url, rec.extra = url, {**rec.extra, **extra}
    return _providers._provider(rec, "")


@pytest.mark.parametrize("name", ADAPTERS)
def test_a_dropped_stream_ends_its_request_at_once(monkeypatch, name):
    from test_bedrock import delta
    from test_google import chunk as part

    first = {
        "anthropic": sse({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "a"}}),
        "openai": sse(
            {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message", "id": "m"}},
            {"type": "response.output_text.delta", "output_index": 0, "item_id": "m", "delta": "a"},
        ),
        "groq": sse(chunk(content="a")),
        "google": sse(part({"text": "a"})),
        "bedrock": (200, delta(0, text="a"), {}),
    }
    ended = []

    def endless(*args, **kw):
        try:
            while True:
                yield first[name][1]
        finally:
            ended.append(name)

    monkeypatch.setattr(_http, "stream_bytes", endless)
    stream = routed(monkeypatch, name).stream(Request(ModelInfo(name, "x"), "", [user("Hi")]))
    gc.disable()  # the end must not wait for the garbage collector
    try:
        assert next(stream) == Delta("text", "a")
        assert not ended
        stream.close()
        assert ended == [name]
    finally:
        gc.enable()


@pytest.mark.parametrize("name", ADAPTERS)
def test_a_request_that_is_not_json_ends_as_an_error(monkeypatch, name):
    monkeypatch.setattr(_http, "client", lambda: pytest.fail("the request was sent"))
    adapter = routed(monkeypatch, name)
    circle: list[object] = []
    circle.append(circle)  # JSON on no Python version; very deep nesting is JSON from Python 3.14 on, on Linux
    calls = Message("assistant", [ToolCall("c", "python", {"x": circle})], name, "x")
    for sent in (
        {"schema": {"enum": {1, 2}}},
        {"tools": [ToolSpec("t", "", {"default": object()})]},
        {"messages": [calls, result("c", "1")]},
    ):
        (message,) = adapter.stream(Request(**{"model": ModelInfo(name, "x"), "system": "", "messages": [], **sent}))
        assert (message.stop_reason, message.content) == ("error", [])
        assert "The request or its reply" in message.error


@pytest.mark.parametrize("name", [name for name in ADAPTERS if name != "bedrock"])
@pytest.mark.parametrize(
    ("header", "carried"),
    [("api-key", {"api-key": KEY}), ("Authorization", {"authorization": f"Bearer {KEY}"})],
)
def test_the_header_of_a_key_can_be_chosen(monkeypatch, name, header, carried):
    seen = []

    def refuse(method, url, *, headers, json, **more):
        seen.append(_http._prepare(headers, json)[0])
        raise ProviderError("not sent")

    monkeypatch.setattr(_http, "stream_bytes", refuse)
    adapter = routed(monkeypatch, name, auth_header=header, headers={header.upper(): "old"})
    list(adapter.stream(Request(ModelInfo(name, "x"), "", [user("Hi")])))
    seen.append(_http._prepare(_providers.listing_request(adapter.record, KEY)[1], None)[0])
    for sent in seen:
        assert {k: v for k, v in sent.items() if KEY in v or v == "old"} == carried


def test_the_request_id_is_kept_without_token_counts(server, make):
    server.replies = [sse(chunk(content="a"), chunk("stop"), "[DONE]")]
    usage = ask(make("groq"), "x")[1].usage
    assert (usage.request_id, usage.input, usage.output, usage.cost) == ("chatcmpl-1", None, None, None)


def test_long_streams_are_linear():
    def run(n):
        def events():
            yield from (
                chunk(content="word ", reasoning_details=[{"type": "reasoning.text", "text": "x"}]) for _ in range(n)
            )
            yield chunk("stop")

        rec = record("openrouter")
        reply = Reply(Request(ModelInfo("openrouter", "x"), "", []))
        for _ in OpenAIChat(rec).read(events(), reply):
            pass
        return reply

    assert len(run(40_000).parts[0].text) == 200_000


# ---------------------------------------------------------------- chat: the request


def sent_by(server, make, name, model="x", *messages, extra=None, **options):
    server.replies = [OK]
    server.seen.clear()
    ask(make(name, **(extra or {})), model, *messages, **options)
    return server.seen[0]


def test_chat_body(server, make):
    path, headers, body = sent_by(server, make, "groq", tools=[TOOL], max_tokens=100)
    assert path == "/v1/chat/completions"
    assert headers["authorization"] == f"Bearer {KEY}"
    assert body == {
        "model": "x",
        "stream": True,
        "stream_options": {"include_usage": True},
        "store": False,
        "max_completion_tokens": 100,
        "tools": [
            {"type": "function", "function": {"name": "python", "description": "Run code", "parameters": TOOL.schema}}
        ],
        "messages": [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hi"}],
    }


CHAT_ROWS = [name for name, row in _providers._table().items() if row["api"] == "openai-chat"]


@pytest.mark.parametrize("name", CHAT_ROWS)
def test_switches_every_row_sets(server, make, name):
    row = record(name).extra
    _, headers, body = sent_by(
        server, make, name, ModelInfo(name, "m", thinking=True), tools=[TOOL], max_tokens=9, session_id="s1"
    )
    assert ("store" in body) == row.get("supports_store", True)
    assert body["messages"][0]["role"] == ("developer" if row.get("supports_developer_role", True) else "system")
    assert body[row.get("max_tokens_field", "max_completion_tokens")] == 9
    assert ("x-session-id" in headers) == (row.get("session_affinity") == "openrouter")
    assert "tool_choice" not in body
    for header, value in row.get("headers", {}).items():
        assert headers[header.lower()] == value
    carried = {"api-key": KEY} if row.get("auth_header") == "api-key" else {"authorization": f"Bearer {KEY}"}
    if not record(name).env:
        carried = {}
    assert {k: v for k, v in headers.items() if k in ("api-key", "authorization")} == carried


THINKING = [
    ("groq", "openai/gpt-oss-120b", "high", {"reasoning_effort": "high"}),
    ("groq", "openai/gpt-oss-120b", "off", {"reasoning_effort": "low"}),  # it cannot stop thinking
    ("groq", "qwen/qwen3.8-27b", "off", {"reasoning_effort": "none"}),
    ("groq", "qwen/qwen3.8-27b", None, {}),
    ("groq", "unlisted", "high", {"reasoning_effort": "high"}),
    ("groq", "unlisted", "off", {}),
    ("mistral", "ministral-8b-latest", "high", {}),  # it does not think
    ("xai", "grok-4.7", "high", {"reasoning_effort": "high"}),
    ("xai", "grok-4.20-0309-reasoning", "high", {}),  # it takes no level
    ("deepseek", "deepseek-flash", "high", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
    ("deepseek", "deepseek-flash", "off", {"thinking": {"type": "disabled"}}),
    ("together", "unlisted", "high", {"reasoning": {"enabled": True}}),
    ("together", "unlisted", "off", {"reasoning": {"enabled": False}}),
    ("openrouter", "unlisted", "high", {"reasoning": {"effort": "high"}}),
    ("openrouter", "lab/by-budget", "medium", {"reasoning": {"max_tokens": 8192}}),
    ("openrouter", "lab/by-budget", "off", {"reasoning": {"effort": "none"}}),
]


@pytest.mark.parametrize(("name", "model", "level", "fields"), THINKING)
@pytest.mark.filterwarnings("ignore::UserWarning")
def test_chat_thinking(server, make, name, model, level, fields):
    by_budget = {"levels": ["off", "low", "medium", "high"], "budget": {"max": 32768}}
    if model == "lab/by-budget":
        model = _catalog.declared(ModelInfo("openrouter", model), by_budget)
    body = sent_by(server, make, name, model, thinking=level)[2]
    assert {k: v for k, v in body.items() if k in ("reasoning", "reasoning_effort", "thinking")} == fields


@pytest.mark.parametrize(
    ("form", "on", "off"),
    [
        ("zai", {"thinking": {"type": "enabled", "clear_thinking": False}}, {"thinking": {"type": "disabled"}}),
        ("qwen", {"enable_thinking": True}, {"enable_thinking": False}),
        (
            "qwen-chat-template",
            {"chat_template_kwargs": {"enable_thinking": True, "preserve_thinking": True}},
            {"chat_template_kwargs": {"enable_thinking": False, "preserve_thinking": True}},
        ),
    ],
)
@pytest.mark.filterwarnings("ignore::UserWarning")
def test_chat_thinking_forms_for_settings(make, form, on, off):
    adapter = make("groq", thinking_format=form)
    for level, fields in (("high", on), ("off", off)):
        body = adapter.body(Request(ModelInfo("groq", "x", thinking=True), "", [user("Hi")], thinking=level))
        assert fields.items() <= body.items()


@pytest.mark.filterwarnings("ignore::UserWarning")
def test_local_thinking(make):
    def sent(name, level, thinks=True):
        model = ModelInfo(name, "x", thinking=thinks, local=True)
        return make(name).body(Request(model, "", [], thinking=level)).get("reasoning_effort")

    assert [sent("ollama", level) for level in ("off", None)] == ["none", None]
    assert sent("ollama", "high", thinks=False) is None
    asked = ("minimal", "high", "xhigh", "max")  # each server gets the strongest name that it takes
    assert [sent("ollama", level) for level in asked] == ["low", "high", "max", "max"]
    assert [sent("vllm", level) for level in asked] == list(asked)
    for name in ("lmstudio", "llamacpp"):
        assert [sent(name, level) for level in asked] == ["low", "high", "high", "high"]


def test_the_person_is_told_when_a_thinking_level_is_not_sent(make):
    def told(name, model, *levels, **extra):
        said = []
        for level in levels:
            request = Request(model, "", [], thinking=level, options={"notice": said.append})
            make(name, **extra).body(request)
        return said

    grok = _catalog.find("xai", "grok-4.20-0309-reasoning")
    assert told("xai", grok, "high", "high") == [f"The thinking level high is not sent: {grok.ref} takes none."]
    assert told("xai", grok, "off") == [f"{grok.ref} cannot be told not to think, so it may."]
    assert told("ollama", ModelInfo("ollama", "plain", local=True), "low", "off") == [
        "The thinking level low is not sent: ollama/plain takes none."
    ]
    assert told("together", ModelInfo("together", "x", thinking=True), "high") == [
        "Thinking is turned on, without the level high: together/x takes none."
    ]
    assert told("xai", _catalog.find("xai", "grok-4.7"), "high", None) == []


def test_chat_switches_for_settings(server, make):
    extra = {"supports_strict_mode": True, "requires_tool_result_name": True, "supports_usage_in_streaming": False}
    call = Message("assistant", [ToolCall("c1", "python", {})], provider="groq", model="x")
    body = sent_by(server, make, "groq", "x", user("Hi"), call, result("c1", "1"), extra=extra, tools=[TOOL])[2]
    assert body["tools"][0]["function"]["strict"] is False
    assert body["messages"][-1]["name"] == "python"
    assert "stream_options" not in body


def test_deepseek_needs_reasoning_content(make):
    model = _catalog.find("deepseek", "deepseek-flash")
    messages = [
        Message("assistant", [Thinking("Hm", "reasoning_content"), Text("a")], provider="deepseek", model=model.id),
        Message("assistant", [Text("b")], provider="deepseek", model=model.id),
    ]
    sent = make("deepseek").body(Request(model, "", messages))["messages"]
    assert [m["reasoning_content"] for m in sent] == ["Hm", ""]


def test_mistral_tool_ids(make):
    ids = ["abcDEF123", "call_1", "call_2"]
    calls = Message("assistant", [ToolCall(i, "python", {}) for i in ids], provider="x", model="y")
    model = ModelInfo("mistral", "m")
    sent = make("mistral").body(Request(model, "", [calls, *(result(i, "1") for i in ids)]))["messages"]
    wire = [c["id"] for c in sent[0]["tool_calls"]]
    assert wire == [m["tool_call_id"] for m in sent[1:]]
    assert wire[0] == "abcDEF123"
    assert len(set(wire)) == 3
    assert all(len(i) == 9 and i.isalnum() for i in wire)


def test_chat_tool_ids_stay_when_they_fit(make):
    ids = ["functions.python:0", "x" * 60]
    calls = Message("assistant", [ToolCall(i, "python", {}) for i in ids], provider="groq", model="x")
    sent = make("groq").body(Request(ModelInfo("groq", "x"), "", [calls, result(ids[1], "1")]))["messages"]
    kept, short = (c["id"] for c in sent[0]["tool_calls"])
    assert kept == ids[0]
    assert len(short) == 40
    assert sent[1]["tool_call_id"] == short


def test_openrouter_marks_the_cache_only_where_writes_are_billed(make):
    adapter = make("openrouter")
    mark = {"cache_control": {"type": "ephemeral"}}
    messages = [user("One"), Message("assistant", [Text("a")]), user("Two")]
    billed = ModelInfo("openrouter", "m", price_cache_write=1.0)
    first, one, _, two = adapter.body(Request(billed, "S", messages))["messages"]
    assert first["content"] == [{"type": "text", "text": "S", **mark}]
    assert one["content"] == "One"
    assert two["content"] == [{"type": "text", "text": "Two", **mark}]
    plain = adapter.body(Request(ModelInfo("openrouter", "m"), "S", messages))["messages"]
    assert plain[0]["content"] == "S"


def test_settings_headers_do_not_replace_the_key(server, make):
    extra = {"headers": {"Authorization": "Bearer other", "X-Team": "lab"}}
    headers = sent_by(server, make, "groq", extra=extra)[1]
    assert headers["authorization"] == f"Bearer {KEY}"
    assert headers["x-team"] == "lab"


@pytest.mark.parametrize(
    ("settings", "path"), [({}, "/v1/responses"), ({"api": "openai-chat"}, "/v1/chat/completions")]
)
def test_azure_deployments(server, make, monkeypatch, settings, path):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://demo.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT_NAME_MAP", "gpt-5.2=lab-gpt, other = x")
    server.replies = [OK if settings else sse(done(said("ok")))]
    with _config.override(providers={"azure": settings}):
        adapter = make("azure")
    for model in ("gpt-5.2", "gpt-5.4"):
        assert ask(adapter, model)[1].text == "ok"
    (at, headers, one), (_, _, two) = server.seen
    assert (at, one["model"], two["model"]) == (path, "lab-gpt", "gpt-5.4")
    assert headers["api-key"] == KEY
    assert "authorization" not in headers


def test_chat_images(make):
    adapter = make("groq")
    call = Message("assistant", [ToolCall("a", "p", {}), ToolCall("b", "p", {})], provider="groq", model="x")
    messages = [user("Look", Image(b"png")), call, result("a", Image(b"png")), result("b"), user("So?")]
    url = {"type": "image_url", "image_url": {"url": "data:image/png;base64,cG5n"}}
    sent = adapter.body(Request(ModelInfo("groq", "x", images=True), "", messages))["messages"]
    assert sent[0]["content"] == [{"type": "text", "text": "Look"}, url]
    assert sent[1]["content"] is None
    assert [m["content"] for m in sent[2:4]] == ["(see attached image)", "(no tool output)"]
    assert sent[4]["content"] == [{"type": "text", "text": "Attached image(s) from tool result:"}, url]
    assert sent[5]["content"] == "So?"
    note = "(image omitted: this model does not accept images)"
    sent = adapter.body(Request(ModelInfo("groq", "x"), "", messages))["messages"]
    assert sent[0]["content"] == f"Look\n\n{note}"
    assert sent[2]["content"] == note
    assert len(sent) == 5


def test_chat_model_without_tools(make):
    call = Message("assistant", [ToolCall("a", "p", {})])
    adapter = make("groq")
    assert "tools" not in adapter.body(Request(ModelInfo("groq", "x", tools=False), "", [call], tools=[TOOL]))
    assert adapter.body(Request(ModelInfo("groq", "x"), "", [call]))["tools"] == []
    assert "tools" not in adapter.body(Request(ModelInfo("groq", "x"), "", [user("Hi")]))


def test_chat_structured_output(make):
    model = ModelInfo("ollama", "x", local=True)
    local = make("ollama")
    body = local.body(Request(model, "", [user("Hi")], schema=SCHEMA))
    assert body["response_format"] == {"type": "json_schema", "json_schema": {"name": "answer", "schema": SCHEMA}}
    for body in (
        local.body(Request(model, "", [user("Hi")], schema=SCHEMA, tools=[TOOL])),
        make("groq").body(Request(ModelInfo("groq", "x"), "", [user("Hi")], schema=SCHEMA)),
    ):
        assert "response_format" not in body
        assert body["messages"][-1]["content"].endswith(openai.compact(SCHEMA))


def test_a_key_for_another_address_is_refused(server, make, monkeypatch):
    adapter = make("groq")
    monkeypatch.setattr(openai, "key_for", lambda name: (_ for _ in ()).throw(SetupError("The key belongs elsewhere")))
    with pytest.raises(SetupError):
        list(adapter.stream(Request(ModelInfo("groq", "x"), "", [user("Hi")])))
    assert server.seen == []


# ---------------------------------------------------------------- local models

SHOWN = {
    "qwen:8b": {
        "capabilities": ["completion", "tools", "thinking", "vision"],
        "model_info": {"qwen.context_length": 40960, "qwen.block_count": 3},
        "parameters": "temperature 1\nnum_ctx    8192",
    },
    "plain:latest": {"capabilities": ["completion"], "model_info": {"x.context_length": 4096}},
    "clef-flash:latest": {"capabilities": ["decision", "vision"], "model_info": {}},
    "embed:latest": {"capabilities": ["embedding"]},
    "big:cloud": {"capabilities": ["completion", "tools"]},
    "far:latest": {"capabilities": ["completion"], "remote_host": "https://ollama.com"},
}


@pytest.fixture
def ollama(server, monkeypatch):
    def answer(handler):
        path, _, body = server.seen[-1]
        if path == "/api/tags":
            return 200, {"models": [{"name": name} for name in (*SHOWN, "broken:latest")]}, {}
        shown = SHOWN.get(body["model"])
        return (200, shown, {}) if shown else (500, {"error": "cannot"}, {})

    server.replies = [answer]
    _config.config(scope="user", providers={"ollama": {"base_url": server.url}})
    return server


def test_ollama_lists_what_is_installed(ollama):
    provider = OpenAIChat(record("ollama"))
    found = {m.id: m for m in provider.models()}
    assert list(found) == ["qwen:8b", "plain:latest", "clef-flash:latest", "big:cloud", "far:latest", "broken:latest"]
    assert found["qwen:8b"] == ModelInfo(
        "ollama", "qwen:8b", "qwen:8b", "chat", 8192, None, True, True, True, 0.0, 0.0, local=True
    )
    plain = found["plain:latest"]
    assert (plain.context_window, plain.tools, plain.thinking, plain.images) == (4096, False, False, False)
    clef = found["clef-flash:latest"]
    assert (clef.kind, clef.tools, clef.images) == ("decision", False, True)
    for remote in ("big:cloud", "far:latest"):
        assert (found[remote].local, found[remote].price_in) == (False, None)
    assert found["broken:latest"].context_window is None


def test_ollama_listing_is_kept_for_a_moment(ollama, monkeypatch):
    _, model, _ = resolve("ollama/qwen:8b")
    asked = len(ollama.seen)
    assert model.context_window == 8192
    assert resolve("ollama/plain")[1].id == "plain:latest"
    with pytest.raises(SetupError, match="does not run on this computer"):
        resolve("ollama/far")
    assert len(ollama.seen) == asked
    monkeypatch.setattr(openai, "LISTING_SECONDS", -1)
    resolve("ollama/plain")
    assert len(ollama.seen) > asked


def test_openai_style_listing(server, make):
    rows = [
        {"id": "a", "max_model_len": 32768},
        {"id": "b", "meta": {"n_ctx_train": 131072, "n_ctx": 4096}},
        {"id": "c", "architecture": {"input_modalities": ["text", "image"]}},
        {"object": "model"},
        5,
    ]
    server.replies = [(200, {"data": rows}, {})]
    found = make("vllm").models()
    assert [(m.id, m.context_window, m.images, m.local) for m in found] == [
        ("a", 32768, False, True),
        ("b", 4096, False, True),
        ("c", None, True, True),
    ]
    assert server.seen[0][0] == "/v1/models"
    assert server.seen[0][1]["authorization"] == f"Bearer {KEY}"


def test_ollama_that_stops_while_it_is_asked(server, make):
    def answer(handler):
        if server.seen[-1][0] == "/api/tags":
            return 200, {"models": [{"name": name} for name in SHOWN]}, {}
        handler.close_connection = True  # no answer
        return None

    server.replies = [answer]
    with pytest.raises(ProviderError):
        make("ollama").models()
    assert len(server.seen) == 2  # not once per model


def test_lm_studio_says_what_its_models_can_do(server, make):
    rows = [
        {
            "type": "llm",
            "key": "qwen/qwen3.8-9b",
            "max_context_length": 262144,
            "loaded_instances": [{"config": {"context_length": 32768}}],
            "capabilities": {"vision": True, "trained_for_tool_use": True, "reasoning": {"allowed_options": ["on"]}},
        },
        {
            "type": "llm",
            "key": "gemma",
            "max_context_length": 131072,
            "loaded_instances": [],
            "capabilities": {"vision": False, "trained_for_tool_use": False},
        },
        {"type": "embedding", "key": "nomic"},
    ]
    server.replies = [(200, {"models": rows}, {})]
    found = make("lmstudio").models()
    assert server.seen[0][0] == "/api/v1/models"
    assert [(m.id, m.context_window, m.images, m.tools, m.thinking) for m in found] == [
        ("qwen/qwen3.8-9b", 32768, True, True, True),
        ("gemma", 131072, False, False, False),
    ]


def test_an_old_lm_studio_has_the_plain_listing(server, make):
    server.replies = [(404, {"error": "no such path"}, {}), (200, {"data": [{"id": "gemma"}]}, {})]
    assert [m.id for m in make("lmstudio").models()] == ["gemma"]
    assert [path for path, _, _ in server.seen] == ["/api/v1/models", "/v1/models"]


def test_two_names_for_one_server_keep_their_own_listings(server, make):
    server.replies = [(200, {"data": [{"id": "m"}]}, {})]
    assert [make(name).models()[0].ref for name in ("vllm", "llamacpp", "vllm")] == ["vllm/m", "llamacpp/m", "vllm/m"]


def test_a_local_server_that_is_something_else(server, make):
    server.replies = [(200, b"<html>", {})]
    with pytest.raises(ProviderError, match="Is it Ollama"):
        make("ollama").models()


def test_a_local_server_that_is_down():
    _config.config(scope="user", providers={"ollama": {"base_url": "http://127.0.0.1:9/v1"}})
    with pytest.raises(SetupError, match="Start it first"):
        resolve("ollama/qwen")


def test_remote_models_come_from_the_catalogue(server, make):
    assert "openai/gpt-oss-120b" in [m.id for m in make("groq").models()]
    assert server.seen == []


def test_import_is_light():
    code = (
        "import sys, pyptr._providers.openai, pyptr._providers.google\n"
        "heavy = {'httpx2', 'rich', 'prompt_toolkit', 'yaml', 'asyncio', 'numpy', 'pandas'}\n"
        "print(sorted(heavy & set(sys.modules)))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_warnings_name_the_line_that_called(server, make):
    grok = _catalog.find("xai", "grok-4.20-0309-reasoning")
    with pytest.warns(UserWarning, match="is not sent") as caught:
        make("xai").body(Request(grok, "", [], thinking="high"))
    server.replies = [sse(chunk(content="Hi"), chunk("odd"))]
    with pytest.warns(UserWarning, match="ended the reply with: odd") as more:
        ask(make("groq"), "x")
    assert {w.filename for w in [*caught, *more]} == {__file__}
