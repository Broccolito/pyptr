"""The Converse adapter against a server on this computer that replays AWS event streams."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import random
import struct
import threading
import time
import zlib
from dataclasses import replace
from datetime import UTC, datetime

import pytest

import pyptr
from pyptr import _auth, _config, _providers
from pyptr._errors import ProviderError, SetupError
from pyptr._providers import anthropic, bedrock
from pyptr._redact import redact
from pyptr._types import Delta, Image, Message, Request, Text, Thinking, ToolCall, to_json
from test_anthropic import HELLO, PNG, RUN, hanging, reply, web  # noqa: F401  (web is a fixture)

# the credentials of AWS's published signature test suite
KEY_ID = "AKIDEXAMPLE"
SECRET = "wJalrXUtnFEMI/K7MDENG" + "+bPxRfiCYEXAMPLEKEY"  # the example key of the AWS documentation
SONNET = "bedrock/us.anthropic.claude-sonnet-5-5"
HAIKU = "bedrock/anthropic.claude-haiku-4-5-20251001-v1:0"
NOVA = "bedrock/amazon.nova-pro-v1:0"
ERGO = "bedrock/global.amazon.ergo-1.0"  # takes cache points in the system prompt, not in the messages


def frame(payload, **headers):
    data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
    names = b""
    for name, value in headers.items():
        name, value = f":{name.replace('_', '-')}".encode(), value.encode()
        names += bytes([len(name)]) + name + b"\x07" + struct.pack(">H", len(value)) + value
    head = struct.pack(">II", 16 + len(names) + len(data), len(names))
    head += struct.pack(">I", zlib.crc32(head)) + names + data
    return head + struct.pack(">I", zlib.crc32(head))


def event(kind, **payload):
    return frame(payload, event_type=kind, content_type="application/json", message_type="event")


def refused(kind, message):
    return frame({"message": message}, exception_type=kind, message_type="exception")


def delta(index, **fields):
    return event("contentBlockDelta", contentBlockIndex=index, delta=fields)


def closed(index):
    return event("contentBlockStop", contentBlockIndex=index)


def ended(reason="end_turn", **usage):
    counts = usage or {"inputTokens": 300, "outputTokens": 41, "totalTokens": 341}
    return event("messageStop", stopReason=reason) + event("metadata", usage=counts, metrics={"latencyMs": 5})


START = event("messageStart", role="assistant", p="abcdefgh")
TEXT = START + delta(0, text="Hel") + delta(0, text="lo — ça") + closed(0)
CALL = event("contentBlockStart", contentBlockIndex=2, start={"toolUse": {"toolUseId": "tooluse_1", "name": "python"}})
TOOLS = (
    START
    + delta(0, reasoningContent={"text": "The user "})
    + delta(0, reasoningContent={"text": "wants rows."})
    + delta(0, reasoningContent={"signature": "EqQB=="})
    + closed(0)
    + delta(1, text="Counting.")
    + closed(1)
    + CALL
    + delta(2, toolUse={"input": '{"code":'})
    + delta(2, toolUse={"input": '"len(d)"}'})
    + closed(2)
    + ended("tool_use", inputTokens=300, outputTokens=41, cacheReadInputTokens=512, cacheWriteInputTokens=20)
)


@pytest.fixture
def aws(web, monkeypatch):  # noqa: F811
    """Resolves a Bedrock model whose address is the test server, with a key pair in the environment."""
    monkeypatch.setattr(_providers, "_origins", {})
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SECRET)

    def make(ref=SONNET, **settings):
        settings = {"base_url": web.url, "region": "eu-west-1", **settings}
        with _config.override(providers={"bedrock": settings}):
            return _providers.resolve(ref)

    return make


def run(made, *messages, system="Be brief.", **fields):
    provider, model, level = made
    fields.setdefault("thinking", level)
    *deltas, last = provider.stream(Request(model, system, list(messages) or [Message("user", [Text("Hi")])], **fields))
    assert all(isinstance(d, Delta) for d in deltas)
    assert isinstance(last, Message)
    return deltas, last


# ---------------------------------------------------------------- the signature


@pytest.mark.parametrize(
    ("method", "url", "headers", "service", "names", "signature"),
    [
        ("GET", "https://example.amazonaws.com/", {}, "service", "host;x-amz-date",
         "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"),
        ("POST", "https://example.amazonaws.com:443", {}, "service", "host;x-amz-date",
         "5da7c1a2acd57cee7505fc6676e4e544621c30862966e37dddb68e92efbe5d6b"),
        ("GET", "https://iam.amazonaws.com/?Action=ListUsers&Version=2010-05-08",
         {"content-type": "application/x-www-form-urlencoded; charset=utf-8"}, "iam", "content-type;host;x-amz-date",
         "5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7"),
    ],
)  # fmt: skip
def test_the_signatures_aws_publishes(method, url, headers, service, names, signature):
    """`get-vanilla` and `post-vanilla` of the test suite, and the ListUsers example of the AWS documentation."""
    empty = hashlib.sha256(b"").hexdigest()
    at = datetime(2015, 8, 30, 12, 36, tzinfo=UTC)
    signed = bedrock.sign(method, url, headers, empty, KEY_ID, SECRET, "us-east-1", service, at)
    assert signed == {
        **headers,
        "x-amz-date": "20150830T123600Z",
        "authorization": f"AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/{service}/aws4_request, "
        f"SignedHeaders={names}, Signature={signature}",
    }


def test_a_gateway_under_ones_own_name_thinks_and_caches(web, aws):  # noqa: F811
    web.replies = [reply(TEXT + ended())]
    model = "lab-opus"  # an id of the gateway's own, whose maker has to be said
    own = {"id": model, "owner": "anthropic", "levels": ["low", "high"]}
    gateway = {"api": "bedrock", "base_url": web.url, "region": "eu-west-1", "models": [own]}
    for id in (model, "us.anthropic.claude-sonnet-5-5"):
        with _config.override(providers={"gateway": gateway}):
            made = _providers.resolve(f"gateway/{id}:high")
            message = run(made)[1]
        body = web.body()
        assert (message.provider, message.model) == ("gateway", id)
        assert body["additionalModelRequestFields"]["output_config"] == {"effort": "high"}
        assert ("cachePoint" in body["system"][-1]) == (id != model)  # a model without cache prices is not cached


def test_the_silence_a_person_allows_ends_the_request(web, aws):  # noqa: F811
    release = threading.Event()
    web.replies = [hanging(START, release)]
    with _config.override(first_byte_timeout=0.3):
        last = run(aws(HAIKU))[1]
    release.set()
    assert last.stop_reason == "error" and "went silent" in last.error


def test_a_loaded_key_pair_signs_without_the_environment(web, aws, monkeypatch, tmp_path):  # noqa: F811
    """`load_env(set_env=False)`: a pair of the file is used whole, also beside half a pair in the environment."""
    monkeypatch.setattr(_auth, "_env", {})
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "token-of-another-pair")
    with pytest.raises(SetupError, match="No key for Amazon Bedrock"):
        aws(HAIKU)
    file = tmp_path / "lab.env"
    file.write_text(f"LAB_ID=AKIDLOADED\nLAB_SECRET={SECRET}\n")
    names = {"AWS_ACCESS_KEY_ID": "LAB_ID", "AWS_SECRET_ACCESS_KEY": "LAB_SECRET"}
    pyptr.load_env(file, aliases=names, set_env=False)
    web.replies = [reply(TEXT + ended())]
    assert run(aws(HAIKU))[1].text == "Hello — ça"
    headers = web.seen[0][1]
    assert "Credential=AKIDLOADED/" in headers["authorization"] and "x-amz-security-token" not in headers
    assert _auth.child_keys("bedrock") == {"AWS_ACCESS_KEY_ID": "AKIDLOADED", "AWS_SECRET_ACCESS_KEY": SECRET}


def test_a_key_pair_signs_what_is_sent(web, aws, monkeypatch):  # noqa: F811
    web.replies = [reply(TEXT + ended())]
    monkeypatch.setenv("AWS_SESSION_TOKEN", "session-token-0123456789")
    assert run(aws(HAIKU, headers={"X-Team": "lab", "Authorization": "other"}))[1].text == "Hello — ça"
    path, headers, body = web.seen[0]
    assert path == "/model/anthropic.claude-haiku-4-5-20251001-v1%3A0/converse-stream"
    digest = hashlib.sha256(body).hexdigest()
    assert (headers["x-amz-content-sha256"], headers["x-amz-security-token"]) == (digest, "session-token-0123456789")
    assert (headers["host"], headers["x-team"]) == (web.url.removeprefix("http://"), "lab")
    signed = {name: headers[name] for name in ("x-amz-content-sha256", "x-amz-security-token")}
    at = datetime.strptime(headers["x-amz-date"], "%Y%m%dT%H%M%SZ")
    url = web.url + path
    again = bedrock.sign("POST", url, signed, digest, KEY_ID, SECRET, "eu-west-1", now=at)
    assert headers["authorization"] == again["authorization"]
    assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date;x-amz-security-token," in headers["authorization"]
    assert SECRET not in redact(f"it is {SECRET}")


def test_an_encoded_path_is_encoded_once_more(monkeypatch):
    """AWS signs the path as sent, percent-encoded again."""
    seen = []
    real = hashlib.sha256
    monkeypatch.setattr(bedrock.hashlib, "sha256", lambda data: seen.append(data) or real(data))
    bedrock.sign("POST", "https://gw.example.test:8443/aws/model/a.b-v1%3A0/converse-stream", {}, "d", "k", "s", "r")
    lines = seen[0].decode().split("\n")
    assert lines[1] == "/aws/model/a.b-v1%253A0/converse-stream"
    assert lines[3] == "host:gw.example.test:8443"


@pytest.mark.parametrize(
    ("base", "region"),
    [
        ("https://bedrock-runtime.us-west-2.amazonaws.com", "us-west-2"),
        ("https://bedrock-runtime-fips.us-gov-west-1.amazonaws.com", "us-gov-west-1"),
        ("https://vpce-1.bedrock-runtime.eu-central-1.vpce.amazonaws.com", "eu-central-1"),
        ("https://gateway.example", None),
    ],
)
def test_the_region_comes_from_the_address(aws, base, region):
    provider, _, _ = aws(base_url=base, region=None)
    if region:
        assert f"/{region}/bedrock/aws4_request" in provider._headers(f"{base}/model/x", b"{}")["authorization"]
    else:
        with pytest.raises(SetupError, match="does not name an AWS region"):
            list(provider.stream(Request(aws()[1], "", [Message("user", [Text("Hi")])])))


def test_an_api_key_comes_first(web, aws, monkeypatch):  # noqa: F811
    web.replies = [reply(TEXT + ended())]
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-api-key-0123456789")
    run(aws())
    headers = web.seen[0][1]
    assert headers["authorization"] == "Bearer bedrock-api-key-0123456789"
    assert not [name for name in headers if name.startswith("x-amz")]


def test_no_key(aws, monkeypatch):
    made = aws()
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    with pytest.raises(SetupError, match=r'No key for Amazon Bedrock. Run pyptr.setup\("bedrock"\)'):
        run(made)


# ---------------------------------------------------------------- the framing


def test_the_frames_aws_publishes():
    """`empty_message` and `payload_one_str_header` of aws-c-event-stream."""
    empty = bytes.fromhex("000000100000000005c248eb7d98c8ff")
    one = bytes.fromhex(
        "0000003d0000002007fd83960c636f6e74656e742d747970650700106170706c69636174696f6e2f6a736f6e"
        "7b27666f6f273a27626172277d8d9c08b1"
    )
    assert list(bedrock.frames([empty + one])) == [
        ({}, b""),
        ({"content-type": "application/json"}, b"{'foo':'bar'}"),
    ]


def test_every_header_type_is_read_past():
    values = [b"\x00", b"\x01", b"\x02\x07", b"\x03\x00\x07", b"\x04" + b"\0" * 4, b"\x05" + b"\0" * 8]
    values += [b"\x06\x00\x03abc", b"\x07\x00\x02hi", b"\x08" + b"\0" * 8, b"\x09" + b"\0" * 16]
    names = b"".join(b"\x01" + bytes([97 + i]) + value for i, value in enumerate(values))
    head = struct.pack(">II", 16 + len(names), len(names))
    head += struct.pack(">I", zlib.crc32(head)) + names
    assert list(bedrock.frames([head + struct.pack(">I", zlib.crc32(head))])) == [({"h": "hi"}, b"")]


def test_frames_are_the_same_however_they_are_cut():
    whole = list(bedrock.frames([TOOLS]))
    assert len(whole) == 13
    assert list(bedrock.frames(TOOLS[i : i + 1] for i in range(len(TOOLS)))) == whole
    rng = random.Random(1)
    for _ in range(100):
        cuts = sorted(rng.choices(range(len(TOOLS) + 1), k=rng.randint(1, 12)))
        parts = [TOOLS[a:b] for a, b in zip([0, *cuts], [*cuts, len(TOOLS)], strict=True)]
        assert list(bedrock.frames(parts)) == whole


def test_damage_is_found():
    good = event("messageStart", role="assistant")
    for at in range(len(good)):
        bad = bytearray(good)
        bad[at] ^= 1
        with pytest.raises(ProviderError):
            list(bedrock.frames([bytes(bad)]))


# ---------------------------------------------------------------- replies


def test_reasoning_text_and_a_tool_call(web, aws):  # noqa: F811
    web.replies = [reply(TOOLS)]
    made = aws()
    deltas, message = run(made)
    assert message.content == [
        Thinking("The user wants rows.", "EqQB=="),
        Text("Counting."),
        ToolCall("tooluse_1", "python", {"code": "len(d)"}),
    ]
    assert [(d.kind, d.index) for d in deltas] == [("thinking", 0)] * 2 + [("text", 1)] + [("tool", 2)] * 2
    assert (message.stop_reason, message.error) == ("tool_use", None)
    assert (message.provider, message.model) == ("bedrock", "us.anthropic.claude-sonnet-5-5")
    usage = message.usage
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (300, 41, 512, 20)
    assert usage.cost == pytest.approx((300 * 2.2 + 41 * 11 + 512 * 0.11 + 20 * 2.75) / 1e6)


@pytest.mark.parametrize(
    ("reason", "stop", "error"),
    [
        ("max_tokens", "length", None),
        ("model_context_window_exceeded", "length", "model_context_window_exceeded"),
        ("guardrail_intervened", "refusal", "The model declined to answer (guardrail_intervened)."),
        ("content_filtered", "refusal", "content_filtered"),
        ("malformed_tool_use", "error", "stopped the reply: malformed_tool_use"),
        ("brand_new", "stop", None),
    ],
)
def test_stop_reasons(web, aws, reason, stop, error):  # noqa: F811
    web.replies = [reply(TEXT + ended(reason))]
    message = run(aws(), options={"notice": str})[1]
    assert (message.stop_reason, message.text) == (stop, "Hello — ça")
    assert message.error is None if error is None else error in message.error


@pytest.mark.parametrize("reason", ["malformed_tool_use", "malformed_model_output"])
def test_a_malformed_reply_is_asked_for_again(web, aws, reason):  # noqa: F811
    web.replies = [reply(START + ended(reason)), reply(TEXT + ended())]
    assert run(aws())[1].text == "Hello — ça"
    web.replies = [reply(TEXT + ended(reason))]
    assert run(aws())[1].meta["retryable"] is True


def test_the_reply_ends_with_the_token_counts(web, aws):  # noqa: F811
    release = threading.Event()
    web.replies = [hanging(TEXT + ended(), release)]
    began = time.monotonic()
    message = run(aws())[1]
    release.set()
    assert (message.stop_reason, message.usage.output) == ("stop", 41)
    assert time.monotonic() - began < 5


def test_a_reply_that_is_cut_after_its_stop_reason_is_whole(web, aws):  # noqa: F811
    web.replies = [reply((TEXT + ended())[:-5])]
    message = run(aws())[1]
    assert (message.stop_reason, message.text) == ("stop", "Hello — ça")


def test_usage_that_is_not_reported_is_unknown(web, aws):  # noqa: F811
    web.replies = [reply(TEXT + event("messageStop", stopReason="end_turn"))]
    message = run(aws())[1]
    assert (message.stop_reason, message.usage.total, message.usage.cost) == ("stop", None, None)


def test_redacted_reasoning_goes_back(web, aws):  # noqa: F811
    web.replies = [reply(START + delta(0, reasoningContent={"redactedContent": "QUJD"}) + closed(0) + ended())]
    made = aws()
    message = run(made)[1]
    assert message.content == [Thinking("", None, "QUJD")]
    run(made, Message("user", [Text("a")]), message)
    assert web.body()["messages"][1]["content"] == [{"reasoningContent": {"redactedContent": "QUJD"}}]


# ---------------------------------------------------------------- failures


@pytest.mark.parametrize(
    ("broken", "retried"),
    [
        (reply({"message": "Too many requests"}, 429, retry_after="0"), True),
        (reply(START + refused("throttlingException", "Too many requests")), True),
        (reply(START + refused("modelStreamErrorException", "Oops")), True),
        (reply(START), True),
        (reply(TEXT[:30]), True),
        (reply(START + refused("validationException", "Bad")), False),
        (reply(START + frame(b"", error_code="Other", error_message="Why", message_type="error")), False),
        (reply(b"<html>login page of a proxy</html>"), False),
        (reply({"message": "no"}, 403), False),
    ],
)
def test_what_is_retried_before_the_first_delta(web, aws, broken, retried):  # noqa: F811
    web.replies = [broken, reply(TEXT + ended())]
    message = run(aws())[1]
    assert len(web.seen) == 1 + retried
    assert message.stop_reason == ("stop" if retried else "error")


def test_an_error_after_a_delta_keeps_the_partial_reply(web, aws):  # noqa: F811
    web.replies = [reply(TEXT + CALL + refused("throttlingException", "Too many requests"))]
    message = run(aws())[1]
    assert len(web.seen) == 1
    assert (message.stop_reason, message.content) == ("error", [Text("Hello — ça")])
    assert message.error == "throttlingException: Too many requests"
    assert message.usage is None


def test_an_error_message_frame(web, aws):  # noqa: F811
    web.replies = [reply(START + frame(b"", error_code="Other", error_message="Why", message_type="error"))]
    assert run(aws())[1].error == "Other: Why"


def test_the_overflow_error_keeps_its_words_and_request_id(web, aws):  # noqa: F811
    text = "Input is too long for requested model."
    web.replies = [reply({"message": text}, 400, x_amzn_requestid="r-1")]
    assert run(aws())[1].error == f"HTTP 400: {text} (request r-1)"


def test_a_reply_of_another_kind_is_an_error(web, aws):  # noqa: F811
    web.replies = [reply(HELLO)]
    assert "not an AWS event stream: event: message_start" in run(aws())[1].error


def test_cancel(web, aws):  # noqa: F811
    release = threading.Event()
    web.replies = [hanging(TEXT, release)]
    provider, model, _ = aws()
    request = Request(model, "", [Message("user", [Text("Hi")])])
    items = []
    for item in provider.stream(request):
        items.append(item)
        request.cancel.set()
    release.set()
    assert items == [Delta("text", "Hel", 0), items[-1]]
    assert (items[-1].stop_reason, items[-1].text) == ("aborted", "Hel")


# ---------------------------------------------------------------- the request


def test_the_request(web, aws):  # noqa: F811
    web.replies = [reply(TEXT + ended())]
    messages = [
        Message("user", [Text("a"), Image(PNG, "image/jpg")]),
        Message(
            "assistant", [Thinking("t", "S"), ToolCall("one", "python", {"code": "1"}), ToolCall("two|x", "python")]
        ),
        Message("tool", [Text("1"), Image(PNG)], tool_call_id="one", tool_name="python"),
        Message("tool", [], tool_call_id="two|x", tool_name="python", is_error=True),
        Message("user", [Text("next"), Text(" ")]),
    ]
    messages[1].provider, messages[1].model = "bedrock", "us.anthropic.claude-sonnet-5-5"
    run(aws(f"{SONNET}:high"), *messages, tools=[RUN], max_tokens=4096)
    path, headers, body = web.seen[0]
    assert path == "/model/us.anthropic.claude-sonnet-5-5/converse-stream"
    assert headers["accept"] == "application/vnd.amazon.eventstream"
    picture = base64.b64encode(PNG).decode()
    point = {"cachePoint": {"type": "default"}}
    second = json.loads(body)["messages"][2]["content"][1]["toolResult"]["toolUseId"]
    assert second.startswith("call_")
    assert body.decode() == json.dumps(
        {
            "inferenceConfig": {"maxTokens": 4096},
            "additionalModelRequestFields": {
                "thinking": {"type": "adaptive", "display": "omitted"},
                "output_config": {"effort": "high"},
            },
            "system": [{"text": "Be brief."}, point],
            "toolConfig": {
                "tools": [{"toolSpec": {"name": "python", "description": "Run code.", "inputSchema": {"json": RUN.schema}}}]
            },
            "messages": [
                {"role": "user", "content": [{"text": "a"}, {"image": {"format": "jpeg", "source": {"bytes": picture}}}, point]},
                {
                    "role": "assistant",
                    "content": [
                        {"reasoningContent": {"reasoningText": {"text": "t", "signature": "S"}}},
                        {"toolUse": {"toolUseId": "one", "name": "python", "input": {"code": "1"}}},
                        {"toolUse": {"toolUseId": second, "name": "python", "input": {}}},
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "toolResult": {
                                "toolUseId": "one",
                                "content": [{"text": "1"}, {"image": {"format": "png", "source": {"bytes": picture}}}],
                            }
                        },
                        {"toolResult": {"toolUseId": second, "content": [{"text": "(no tool output)"}], "status": "error"}},
                        {"text": "next"},
                        point,
                    ],
                },
            ],
        },
        separators=(",", ":"),
    )  # fmt: skip


def test_a_failed_result_with_a_figure_has_no_error_mark(aws):
    model = aws()[1]
    figure = Message("tool", [Text("ZeroDivisionError"), Image(PNG)], tool_call_id="one", is_error=True)
    plain = Message("tool", [Text("No such file")], tool_call_id="two", is_error=True)

    def sent(message, model):
        return bedrock._content(message, model, True)[0]["toolResult"]

    assert [list(part) for part in sent(figure, model)["content"]] == [["text"], ["image"]]
    assert "status" not in sent(figure, model)
    assert sent(plain, model)["status"] == "error"
    blind = sent(figure, replace(model, images=False))
    assert [list(part) for part in blind["content"]] == [["text"], ["text"]]
    assert blind["status"] == "error"


def test_cache_points_only_where_the_model_takes_them(web, aws):  # noqa: F811
    web.replies = [reply(TEXT + ended())]
    said = [Message("user", [Text("a")]), Message("assistant", [Text("b")])]
    for ref, count in (
        (SONNET, 3),
        (NOVA, 3),
        (ERGO, 1),
        ("bedrock/openai.gpt-6-sol", 0),
        ("bedrock/new.model-v1:0", 0),
    ):
        run(aws(ref), *said, *said, *said, Message("user", [Text("c")]))
        assert web.seen[-1][2].count(b"cachePoint") == count, ref
    assert "cachePoint" in web.body(0)["messages"][-3]["content"][-1]
    assert "cachePoint" in web.body(2)["system"][-1]


def test_reasoning_that_lost_a_secret_goes_back_without_its_words(web, aws):  # noqa: F811
    web.replies = [reply(TEXT + ended())]
    thought = Message("assistant", [Thinking("It is [secret:aws-key].", "S")], provider="bedrock", model=SONNET[8:])
    run(aws(), Message("user", [Text("a")]), thought, Message("user", [Text("b")]))
    sent = {"reasoningContent": {"reasoningText": {"text": "", "signature": "S"}}}
    assert web.body()["messages"][1]["content"] == [sent]


def test_without_tools_past_calls_are_text(web, aws):  # noqa: F811
    web.replies = [reply(TEXT + ended())]
    run(
        aws("bedrock/new.model-v1:0"),
        Message("user", [Text("a"), Image(PNG)]),
        Message("assistant", [Thinking("unsigned"), ToolCall("t", "python", {"code": "é"})]),
        Message("tool", [Text("1")], tool_call_id="t", tool_name="python"),
        system="",
    )
    note = {"text": "(image omitted: this model does not accept images)"}
    assert web.body() == {
        "messages": [
            {"role": "user", "content": [{"text": "a"}, note]},
            {"role": "assistant", "content": [{"text": "unsigned"}, {"text": '[tool call python {"code": "é"}]'}]},
            {"role": "user", "content": [{"text": "[tool result of python]"}, {"text": "1"}]},
        ]
    }


@pytest.mark.parametrize(
    ("ref", "fields", "most"),
    [
        (f"{HAIKU}:low", {"thinking": {"type": "enabled", "budget_tokens": 2048}}, 64000),
        ("bedrock/anthropic.claude-opus-4-8:off", {"thinking": {"type": "disabled"}}, 128000),
        ("bedrock/openai.gpt-6-sol:high", None, 128000),  # its own thinking fields are not known here
        (NOVA, None, 10000),
    ],
)
def test_thinking_fields(web, aws, ref, fields, most):  # noqa: F811
    web.replies = [reply(TEXT + ended())]
    run(aws(ref))
    body = web.body()
    assert body.get("additionalModelRequestFields") == fields
    assert body["inferenceConfig"] == {"maxTokens": most}


def test_a_schema_is_an_instruction(web, aws):  # noqa: F811
    web.replies = [reply(TEXT + ended())]
    run(aws(NOVA), schema={"type": "object"})
    (message,) = web.body()["messages"]
    assert message["content"][0] == {"text": "Hi"}
    assert message["content"][1]["text"].endswith('no code fence: {"type":"object"}')


def test_a_profile_arn_is_one_path_segment(web, aws):  # noqa: F811
    web.replies = [reply(TEXT + ended())]
    arn = "arn:aws:bedrock:eu-west-1:123456789012:application-inference-profile/abc"
    assert run(aws(f"bedrock/{arn}"))[1].text == "Hello — ça"
    assert web.seen[0][0] == (
        "/model/arn%3Aaws%3Abedrock%3Aeu-west-1%3A123456789012%3Aapplication-inference-profile%2Fabc/converse-stream"
    )


def test_models(aws):
    offered = {m.id for m in aws()[0].models()}
    assert {"us.anthropic.claude-sonnet-5-5", "amazon.nova-pro-v1:0"} <= offered


# ---------------------------------------------------------------- hostile and odd replies


@pytest.fixture
def replay(aws, monkeypatch):
    """Runs one request on the given bytes, without a server."""

    def go(data, made=None):
        monkeypatch.setattr(bedrock._http, "stream_bytes", lambda *args, **kw: iter([data]))
        return run(made or aws())

    return go


def test_no_reply_makes_the_adapter_raise(replay, aws):
    """Every value of the events, replaced in turn by one of another type or left out."""
    events = [(headers, json.loads(payload)) for headers, payload in bedrock.frames([TOOLS])]

    def places(value, path=()):
        for key in value if isinstance(value, dict) else ():
            yield (*path, key)
            yield from places(value[key], (*path, key))

    made = aws()
    with _config.override(max_attempts=1):
        for n, (_, payload) in enumerate(events):
            for path in list(places(payload)):
                for wrong in (None, 3, "x", [], {}, [1], {"a": 1}, 10**400, True, ...):
                    changed = copy.deepcopy(payload)
                    at = changed
                    for key in path[:-1]:
                        at = at[key]
                    if wrong is ...:
                        del at[path[-1]]
                    else:
                        at[path[-1]] = wrong
                    parts = [changed if i == n else p for i, (_, p) in enumerate(events)]
                    body = b"".join(event(h[":event-type"], **p) for (h, _), p in zip(events, parts, strict=True))
                    message = replay(body, made)[1]
                    assert message.stop_reason in ("stop", "tool_use", "error"), path
                    assert all(isinstance(call.args, dict) for call in message.tool_calls)
                    to_json(message)


@pytest.mark.parametrize(
    "headers", [b"\x05ab", b"\x01a\x0c", b"\x01a\x07\xff\xffx", b"\x02\xff\xfe\x07\x00\x01x", b"\x01"]
)
def test_malformed_frame_headers_are_an_error(replay, headers):
    head = struct.pack(">II", 16 + len(headers), len(headers))
    head += struct.pack(">I", zlib.crc32(head)) + headers
    with _config.override(max_attempts=1):
        message = replay(head + struct.pack(">I", zlib.crc32(head)))[1]
    assert (message.stop_reason, message.content) == ("error", [])


def test_metadata_without_usage_is_unknown(replay):
    data = TEXT + event("messageStop", stopReason="end_turn") + event("metadata", metrics={"latencyMs": 5})
    message = replay(data)[1]
    assert (message.stop_reason, message.usage.total, message.usage.cost) == ("stop", None, None)


def test_an_error_that_is_not_json_keeps_its_type(replay):
    broken = frame(b"Try later", exception_type="validationException", message_type="exception")
    assert replay(broken)[1].error == "validationException: Try later"


def test_redacted_reasoning_in_pieces_is_joined(replay):
    pieces = [base64.b64encode(x).decode() for x in (b"a", b"bcde", b"fg")]
    data = START + b"".join(delta(0, reasoningContent={"redactedContent": x}) for x in pieces) + closed(0) + ended()
    assert replay(data)[1].content == [Thinking("", None, base64.b64encode(b"abcdefg").decode())]


def test_an_error_event_ends_the_request_before_the_next_attempt(web, aws):  # noqa: F811
    release = threading.Event()
    web.replies = [hanging(START + refused("throttlingException", "Slow"), release), reply(TEXT + ended())]
    alive, others = [], threading.enumerate()

    def waiting(*args):
        for thread in threading.enumerate():
            if thread.name == "pyptr-http" and thread not in others:
                thread.join(10)
                alive.append(thread.is_alive())

    message = run(aws(), options={"on_retry": waiting})[1]
    release.set()
    assert message.stop_reason == "stop" and not any(alive)  # none: it had ended already


def test_each_attempt_is_signed_anew(web, aws, monkeypatch):  # noqa: F811
    web.replies = [reply(b"", 503, retry_after="0"), reply(TEXT + ended())]
    real, times = bedrock.sign, []

    def sign(*args):
        times.append(datetime(2026, 1, 1, 0, 0, len(times), tzinfo=UTC))
        return real(*args, now=times[-1])

    monkeypatch.setattr(bedrock, "sign", sign)
    assert run(aws())[1].stop_reason == "stop"
    assert [seen[1]["x-amz-date"] for seen in web.seen] == ["20260101T000000Z", "20260101T000001Z"]


def test_a_large_reply_takes_linear_time():
    data = event("contentBlockDelta", contentBlockIndex=0, delta={"text": "x"}) * 40_000
    before = time.process_time()
    assert sum(1 for _ in bedrock.frames([data])) == 40_000
    assert time.process_time() - before < 10


def test_a_conversation_that_was_changed_goes_on_without_its_thinking(web, aws, monkeypatch):  # noqa: F811
    monkeypatch.setattr(anthropic, "_changed", set())
    why = "messages.1.content.0: Invalid `signature`. The block is bound to a different conversation."
    web.replies = [reply({"message": why}, 400), reply(TEXT + ended())]
    made = aws("bedrock/us.anthropic.claude-sonnet-5-5")
    thought = Message("assistant", [Thinking("Hm.", "sig"), Text("One.")], provider="bedrock", model=made[1].id)
    talk = [Message("user", [Text("Hi")]), thought, Message("user", [Text("Go on")])]
    assert run(made, *talk, session_id="s")[1].stop_reason == "stop"
    run(made, *talk, session_id="s")  # and is not refused again
    kinds = [[kind for part in web.body(n)["messages"][1]["content"] for kind in part] for n in range(3)]
    assert kinds == [["reasoningContent", "text"], ["text"], ["text"]]
