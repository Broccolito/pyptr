"""The Google adapter against a server on this computer that replays recorded streams."""

# ruff: noqa: F811  (server is a fixture)
from __future__ import annotations

import json
import threading
import time

import pytest

from pyptr._providers import _catalog, record
from pyptr._providers.google import Google
from pyptr._types import (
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
from test_openai import SCHEMA, TOOL, ask, result, server, sse, staying, text_of, user  # noqa: F401

KEY = "AIza" + "Test0123456789abcdefghijklmnopqrstu"  # built here so no scanner reads it as a key
FLASH = "gemini-3.8-flash"


@pytest.fixture
def google(server, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    rec = record("google")
    rec.base_url = server.url
    return Google(rec)


def chunk(*parts, finish=None, usage=None, **more):
    answer = {"content": {"parts": list(parts), "role": "model"}, "index": 0}
    if finish:
        answer["finishReason"] = finish
    return {"candidates": [answer], "responseId": "r1", **({"usageMetadata": usage} if usage else {}), **more}


STREAM = [
    chunk({"text": "**Query**\n", "thought": True}),
    chunk({"text": "List first.", "thought": True, "thoughtSignature": "dGhvdWdodDE="}),
    chunk({"text": "Let me "}),
    chunk({"text": "look."}),
    chunk(
        {"functionCall": {"id": "fc_1", "name": "find", "args": {"n": 1}}, "thoughtSignature": "Y2FsbC1zaWcx"},
        {"functionCall": {"name": "read", "args": {"path": "a"}}},
        {"functionCall": {"id": "fc_1", "name": "now"}},
        finish="STOP",
        usage={
            "promptTokenCount": 812,
            "cachedContentTokenCount": 512,
            "candidatesTokenCount": 31,
            "thoughtsTokenCount": 43,
        },
    ),
]
OK = sse(chunk({"text": "ok"}, finish="STOP"))


def test_stream(server, google):
    server.replies = [sse(*STREAM)]
    deltas, message = ask(google, FLASH)
    second, third = message.tool_calls[1:]
    assert message.content == [
        Thinking("**Query**\nList first.", "dGhvdWdodDE="),
        Text("Let me look."),
        Thinking("", "Y2FsbC1zaWcx"),  # belongs to the call after it
        ToolCall("fc_1", "find", {"n": 1}),
        ToolCall(second.id, "read", {"path": "a"}),
        ToolCall(third.id, "now", {}),
    ]
    assert len({"fc_1", second.id, third.id}) == 3
    assert message.stop_reason == "tool_use"
    usage = message.usage
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (300, 74, 512, 0)
    assert usage.request_id == "r1"
    assert text_of(deltas) == "Let me look."


def test_body(server, google):
    server.replies = [OK]
    schema = {"$schema": "x", "type": "object", "properties": {"a": {"$comment": "y", "type": "string"}}}
    ask(google, FLASH, tools=[ToolSpec("f", "Does f", schema)], thinking="high", max_tokens=100)
    path, headers, body = server.seen[0]
    assert path == f"/v1/models/{FLASH}:streamGenerateContent?alt=sse"
    assert headers["x-goog-api-key"] == KEY
    assert "authorization" not in headers
    declared = {"type": "object", "properties": {"a": {"type": "string"}}}
    assert body == {
        "systemInstruction": {"parts": [{"text": "Be brief."}]},
        "tools": [
            {"functionDeclarations": [{"name": "f", "description": "Does f", "parametersJsonSchema": declared}]},
        ],
        "generationConfig": {
            "maxOutputTokens": 100,
            "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "HIGH"},
        },
        "contents": [{"role": "user", "parts": [{"text": "Hi"}]}],
    }


@pytest.mark.parametrize(
    ("model", "level", "config"),
    [
        (FLASH, None, {"includeThoughts": True}),
        (FLASH, "off", {"thinkingLevel": "LOW"}),
        ("gemini-4-hydrogen", "max", {"includeThoughts": True, "thinkingLevel": "XHIGH"}),
        ("gemma-4-31b-it", "off", {"thinkingLevel": "MINIMAL"}),
        ("gemini-2.5-flash-lite", None, {"includeThoughts": True, "thinkingBudget": -1}),
        ("gemini-2.5-flash-lite", "off", {"thinkingBudget": 0}),
        ("gemini-2.5-flash-lite", "medium", {"includeThoughts": True, "thinkingBudget": 8192}),
        ("gemini-9", None, None),
        ("gemini-9", "high", {"includeThoughts": True, "thinkingLevel": "HIGH"}),
    ],
)
def test_thinking(google, model, level, config):
    model = _catalog.find("google", model) or ModelInfo("google", model)
    body = google.body(Request(model, "", [user("Hi")], thinking=level))
    assert body.get("generationConfig", {}).get("thinkingConfig") == config


def test_the_conversation_goes_back(server, google):
    server.replies = [sse(*STREAM)]
    _, message = ask(google, FLASH)
    message = message_from_json(json.loads(json.dumps(to_json(message))))
    image = {"inlineData": {"mimeType": "image/png", "data": "cG5n"}}
    results = [result("fc_1", "2", Image(b"png")), result("x.y", "bad", is_error=True)]
    model = _catalog.find("google", FLASH)
    first, turn = google.body(Request(model, "", [message, *results]))["contents"]
    assert first["role"] == "model"
    assert first["parts"][:4] == [
        {"thought": True, "text": "**Query**\nList first.", "thoughtSignature": "dGhvdWdodDE="},
        {"text": "Let me look."},
        {"functionCall": {"name": "find", "args": {"n": 1}, "id": "fc_1"}, "thoughtSignature": "Y2FsbC1zaWcx"},
        {"functionCall": {"name": "read", "args": {"path": "a"}, "id": message.tool_calls[1].id}},
    ]
    one, two = (p["functionResponse"] for p in turn["parts"])
    assert one == {"name": "python", "response": {"output": "2"}, "id": "fc_1", "parts": [image]}
    assert two["response"] == {"error": "bad"}
    assert two["id"].startswith("x_y_")
    # a model with a thinking budget takes the image after the results, and no signature of another model
    old = _catalog.find("google", "gemini-2.5-flash-lite")
    first, turn, after = google.body(Request(old, "", [message, *results]))["contents"]
    assert "thoughtSignature" not in json.dumps(first)
    assert first["parts"][0] == {"text": "**Query**\nList first.\n\n"}
    assert "parts" not in turn["parts"][0]["functionResponse"]
    assert after == {"role": "user", "parts": [{"text": "Tool result image:"}, image]}


def test_a_signature_after_the_text(server, google):
    server.replies = [
        sse(chunk({"text": "The mean."}), chunk({"text": "", "thoughtSignature": "dGV4dA=="}, finish="STOP"))
    ]
    _, message = ask(google, FLASH)
    assert message.content == [Thinking("", "dGV4dA=="), Text("The mean.")]
    (sent,) = google.body(Request(_catalog.find("google", FLASH), "", [message]))["contents"]
    assert sent["parts"] == [{"text": "The mean.", "thoughtSignature": "dGV4dA=="}]


def test_a_call_of_another_model_is_vouched_for_in_the_current_turn_only(google):
    """The first call of each step after the last prompt, for models that refuse a call without a signature."""
    vouched = "skip_thought_signature_validator"
    calls = [ToolCall("a", "python"), ToolCall("b", "python")]
    other = Message("assistant", [Text("Look."), *calls], provider="openai", model="gpt-x")
    own = Message("assistant", [Thinking("", "dGV4dA=="), *calls], provider="google", model=FLASH)
    step = [result("a", "1"), result("b", "2")]

    def signatures(*messages, model=FLASH):
        contents = google.body(Request(_catalog.find("google", model), "", list(messages)))["contents"]
        return [p.get("thoughtSignature") for turn in contents for p in turn["parts"] if "functionCall" in p]

    assert signatures(user("Hi"), other, *step, other, *step) == [vouched, None, vouched, None]
    assert signatures(user("Hi"), other, *step, user("Go on")) == [None, None]
    assert signatures(user("Hi"), other, *step, user("Go on"), other, *step) == [None, None, vouched, None]
    assert signatures(user("Hi"), own, *step) == ["dGV4dA==", None]
    assert signatures(user("Hi"), other, *step, model="gemini-2.5-flash-lite") == [None, None]


def test_a_damaged_signature_is_left_out(google):
    message = Message("assistant", [Thinking("a", "[secret]"), Text("b")], provider="google", model=FLASH)
    (sent,) = google.body(Request(_catalog.find("google", FLASH), "", [message]))["contents"]
    assert sent["parts"] == [{"thought": True, "text": "a"}, {"text": "b"}]


def test_values_of_the_wrong_type(server, google):
    call = {"functionCall": {"id": 7, "name": "f", "args": {}}, "thoughtSignature": 5}
    server.replies = [sse(chunk(call, finish="STOP", usage={"promptTokenCount": None})), OK]
    _, message = ask(google, FLASH)
    assert message.tool_calls == [ToolCall("7", "f", {})]
    assert message.usage.input is None
    assert ask(google, FLASH, user("Hi"), message, result("7", "1"))[1].text == "ok"
    sent = server.seen[1][2]["contents"]
    (part,) = sent[1]["parts"]
    assert part["functionCall"] == {"name": "f", "args": {}, "id": "7"}
    assert part["thoughtSignature"] == "skip_thought_signature_validator"  # what came was no signature
    assert sent[2]["parts"][0]["functionResponse"]["id"] == "7"


def test_structured_output(google):
    model = _catalog.find("google", FLASH)
    body = google.body(Request(model, "", [user("Hi")], schema=SCHEMA))
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert body["generationConfig"]["responseJsonSchema"] == SCHEMA
    body = google.body(Request(model, "", [user("Hi")], schema=SCHEMA, tools=[TOOL]))
    assert "responseJsonSchema" not in body["generationConfig"]
    assert "JSON Schema" in body["contents"][-1]["parts"][0]["text"]


@pytest.mark.parametrize(
    ("finish", "stop"),
    [
        ("STOP", "stop"),
        ("MAX_TOKENS", "length"),
        ("CONTINUATION", "length"),  # Gemini 4, when more tokens are asked for than one request gives
        ("SAFETY", "refusal"),
        ("MALFORMED_FUNCTION_CALL", "error"),
        ("MISSING_THOUGHT_SIGNATURE", "error"),
        ("OTHER", "stop"),
    ],
)
def test_finish(server, google, finish, stop):
    server.replies = [sse(chunk({"text": "x"}, finish=finish))]
    told = []
    _, message = ask(google, FLASH, options={"notice": told.append})
    assert told == (["The provider ended the reply with: OTHER."] if finish == "OTHER" else [])
    assert (message.stop_reason, message.text) == (stop, "x")
    assert (message.error is None) == (stop in ("stop", "length"))


@pytest.mark.parametrize("finish", ["MALFORMED_FUNCTION_CALL", "MALFORMED_RESPONSE", "UNEXPECTED_TOOL_CALL"])
def test_a_malformed_call_is_asked_for_again(server, google, finish):
    server.replies = [sse(chunk(finish=finish)), OK]
    assert ask(google, FLASH)[1].text == "ok"
    server.replies = [sse(chunk({"text": "x"}, finish=finish))]
    assert ask(google, FLASH)[1].meta["retryable"] is True


def test_the_reply_ends_with_the_token_counts(server, google):
    release = threading.Event()
    server.replies = [staying(STREAM, release)]
    began = time.monotonic()
    message = ask(google, FLASH)[1]
    release.set()
    assert (message.text, message.usage.output) == ("Let me look.", 74)
    assert time.monotonic() - began < 5


@pytest.mark.parametrize(
    ("write", "prompt", "expected"),
    [(None, 9000, (8000, 0)), (1.875, 9000, (0, 8000)), (1.875, 4095, (3095, 0)), (1.875, None, (None, 0))],
)
def test_new_tokens_count_as_written_to_the_cache_where_that_has_a_price(server, google, write, prompt, expected):
    model = ModelInfo("google", "x", price_in=1.5, price_out=7.5, price_cache_read=0.075, price_cache_write=write)
    counts = {"promptTokenCount": prompt, "cachedContentTokenCount": 1000}
    server.replies = [sse(chunk({"text": "x"}, finish="STOP", usage=counts))]
    usage = ask(google, model)[1].usage
    assert (usage.input, usage.cache_write, usage.cache_read) == (*expected, 1000)


def test_blocked_prompt(server, google):
    server.replies = [sse({"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {"promptTokenCount": 10}})]
    _, message = ask(google, FLASH)
    assert (message.stop_reason, message.content, message.usage.input) == ("refusal", [], 10)
    assert "SAFETY" in message.error


def test_errors(server, google):
    busy = {"error": {"code": 503, "status": "UNAVAILABLE", "message": "high demand"}}
    server.replies = [sse(busy), sse(chunk({"text": "Part"}), busy), sse(chunk({"text": "Part"}))]
    _, message = ask(google, FLASH)  # retried before the first text, never after
    assert (message.stop_reason, message.text, message.error) == ("error", "Part", "UNAVAILABLE: high demand")
    assert len(server.seen) == 2
    _, message = ask(google, FLASH)
    assert "ended before" in message.error


def test_overflow(server, google):
    text = "The input token count (2000000) exceeds the maximum number of tokens allowed (1048576)."
    server.replies = [(400, {"error": {"code": 400, "message": text, "status": "INVALID_ARGUMENT"}}, {})]
    _, message = ask(google, FLASH)
    assert message.error == f"HTTP 400 INVALID_ARGUMENT: {text}"


def test_cancel(server, google):
    server.replies = [sse(*STREAM)]
    request = Request(_catalog.find("google", FLASH), "", [user("Hi")])
    stream = google.stream(request)
    next(stream)
    request.cancel.set()
    (message,) = stream
    assert (message.stop_reason, message.tool_calls) == ("aborted", [])


def test_models(google):
    assert FLASH in [m.id for m in google.models()]
