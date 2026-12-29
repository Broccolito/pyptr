"""Amazon Bedrock's ConverseStream API, with a bearer API key or an AWS key pair (Signature Version 4)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import struct
import zlib
from base64 import b64decode
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit

from .._errors import ProviderError, SetupError
from .._redact import redact, register_secret
from .._types import Delta, Image, Message, ModelInfo, Request, Thinking, ToolCall
from . import ProviderRecord, _catalog, _http, _offline, key_for
from .anthropic import (
    NO_IMAGES_TEXT,
    Reply,
    b64,
    plan_thinking,
    respond,
    same_model,
    schema_text,
    tool_id,
    with_own,
)

SILENCE = 600  # seconds; unlike the Messages API, Bedrock sends nothing while a model thinks
CACHES = ("anthropic", "amazon")  # makers whose models take cache points; others cache by themselves or not at all
KEY_PAIR = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
CACHE_POINT = {"cachePoint": {"type": "default"}}
TRANSIENT = (
    "throttlingException",
    "serviceUnavailableException",
    "internalServerException",
    "modelStreamErrorException",
)
SIZES = {0: 0, 1: 0, 2: 1, 3: 2, 4: 4, 5: 8, 8: 8, 9: 16}  # bytes of a header value by its type; 6 and 7 carry theirs


class Bedrock:
    """Amazon Bedrock. `record.extra["region"]` names the region when the address does not, as with a gateway."""

    def __init__(self, record: ProviderRecord) -> None:
        self.name, self.record = record.name, record

    def models(self) -> list[ModelInfo]:
        return _offline(self.record)

    def stream(self, request: Request) -> Iterator[Delta | Message]:
        yield from respond(request, self._events)

    def _events(self, reply: Reply) -> Iterator[Delta]:
        request = reply.request
        url = f"{self.record.base_url}/model/{quote(request.model.id, safe='')}/converse-stream"
        body = json.dumps(_body(request), separators=(",", ":"), ensure_ascii=False).encode("utf-8", "replace")
        sent = self._headers(url, body)
        for headers, payload in frames(
            _http.stream_bytes("POST", url, headers=sent, json=body, cancel=request.cancel, timeout=SILENCE)
        ):
            if headers.get(":message-type", "event") != "event":
                raise _error(headers, payload)
            event = json.loads(payload or b"{}")
            kind, index = headers.get(":event-type"), event.get("contentBlockIndex", 0)
            if kind == "contentBlockDelta":
                yield from _delta(reply, index, event["delta"])
            elif kind == "contentBlockStart":
                if call := event["start"].get("toolUse"):
                    part = reply.part(index, "tool")
                    part.id, part.name = str(call.get("toolUseId") or ""), str(call.get("name") or "")
            elif kind == "contentBlockStop":
                if index in reply.parts:
                    reply.parts[index].done = True
            elif kind == "messageStop":
                reply.stop = event.get("stopReason")
            elif kind == "metadata":
                reply.count(
                    event.get("usage"),
                    input="inputTokens",
                    output="outputTokens",
                    cache_read="cacheReadInputTokens",
                    cache_write="cacheWriteInputTokens",
                )

    def _headers(self, url: str, body: bytes) -> dict[str, str]:
        """The request headers, signed anew for each attempt when there is no API key."""
        own = {"content-type": "application/json", "accept": "application/vnd.amazon.eventstream"}
        if key := key_for(self.name):
            return with_own(self.record, own | {"authorization": f"Bearer {key}"})
        names = (*self.record.extra.get("env_pair", KEY_PAIR), "AWS_SESSION_TOKEN")
        id, secret, token = (os.environ.get(name, "").strip() for name in names)
        if not id or not secret:
            raise SetupError(f'No key for {self.record.label}. Run pyptr.setup("{self.name}").')
        for name, value in zip(names, (id, secret, token), strict=True):
            if value:
                register_secret(name, value)
        found = re.search(r"bedrock-runtime(?:-fips)?\.([a-z0-9-]+)\.", self.record.base_url or "")
        region = self.record.extra.get("region") or (found and found[1])
        if not region:
            raise SetupError(
                f"{self.record.base_url} does not name an AWS region to sign for.",
                hint=f'Set it: pyptr.config(providers={{"{self.name}": {{"region": "us-east-1"}}}}, scope="user")',
            )
        digest = hashlib.sha256(body).hexdigest()
        signed = {"x-amz-content-sha256": digest} | ({"x-amz-security-token": token} if token else {})
        return with_own(self.record, own | sign("POST", url, signed, digest, id, secret, region))


def sign(
    method: str,
    url: str,
    headers: Mapping[str, str],
    digest: str,
    id: str,
    secret: str,
    region: str,
    service: str = "bedrock",
    now: datetime | None = None,
) -> dict[str, str]:
    """AWS Signature Version 4 of a request.

    Args:
        method: HTTP method.
        url: The address as sent.
        headers: Lower-case headers to sign besides `host` and `x-amz-date`.
        digest: SHA-256 of the body in hex.
        id: Access key id.
        secret: Secret access key.
        region: AWS region.
        service: AWS service.
        now: Time of the signature; the current time when omitted.

    Returns:
        `headers` with `x-amz-date` and `authorization`.
    """
    parts = urlsplit(url)
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    host = parts.netloc.rpartition("@")[2].lower().removesuffix(":443" if parts.scheme == "https" else ":80")
    sent = {**headers, "x-amz-date": stamp}
    signed = sorted({**sent, "host": host}.items())
    names = ";".join(name for name, _ in signed)
    canonical = "\n".join(
        [
            method,
            quote(parts.path or "/", safe="/"),  # AWS encodes the path as sent once more
            parts.query,
            *(f"{name}:{' '.join(value.split())}" for name, value in signed),
            "",
            names,
            digest,
        ]
    )
    scope = f"{stamp[:8]}/{region}/{service}/aws4_request"
    text = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    key = f"AWS4{secret}".encode()
    for step in [*scope.split("/"), text]:
        key = hmac.digest(key, step.encode(), "sha256")
    credential = f"Credential={id}/{scope}, SignedHeaders={names}, Signature={key.hex()}"
    return {**sent, "authorization": f"AWS4-HMAC-SHA256 {credential}"}


def frames(chunks: Iterable[bytes]) -> Iterator[tuple[dict[str, str], bytes]]:
    """The (text headers, payload) of each message in an AWS event stream.

    Raises:
        ProviderError: A checksum is wrong or the stream ends inside a message.
    """
    buffer = bytearray()
    for chunk in chunks:
        buffer += chunk
        while len(buffer) >= 12:
            total, size, check = struct.unpack_from(">III", buffer)
            if zlib.crc32(buffer[:8]) != check or total < size + 16:
                head = redact(buffer[:200].decode("utf-8", "replace"))
                raise ProviderError(f"The provider's reply is not an AWS event stream: {head}")
            if len(buffer) < total:
                break
            message = bytes(buffer[:total])
            del buffer[:total]
            if zlib.crc32(message[:-4]) != int.from_bytes(message[-4:], "big"):
                raise ProviderError("The provider's reply was damaged on the way: a checksum does not match.")
            yield _frame_headers(message[12 : 12 + size]), message[12 + size : -4]
    if buffer:
        raise ProviderError("The provider's reply ended before it was complete.", retryable=True)


def _frame_headers(data: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    at = 0
    while at < len(data):
        end = at + 1 + data[at]
        name, kind, at = data[at + 1 : end].decode(), data[end], end + 1
        if kind in (6, 7):
            size, at = int.from_bytes(data[at : at + 2], "big"), at + 2
            if kind == 7:
                out[name] = data[at : at + size].decode("utf-8", "replace")
        else:
            size = SIZES[kind]
        at += size
    return out


def _error(headers: Mapping[str, str], payload: bytes) -> ProviderError:
    """The error of an exception or error message inside the stream."""
    kind = headers.get(":exception-type") or headers.get(":error-code") or "error"
    text = _http._explain(payload.decode("utf-8", "replace"))[1] or headers.get(":error-message") or "no message"
    return ProviderError(redact(f"{kind}: {text}"), retryable=kind in TRANSIENT)


def _delta(reply: Reply, index: int, delta: dict[str, Any]) -> Iterator[Delta]:
    if "text" in delta:
        yield from reply.add(reply.part(index, "text"), delta["text"])
    elif "toolUse" in delta:
        yield from reply.add(reply.part(index, "tool"), delta["toolUse"].get("input"))
    elif thought := delta.get("reasoningContent"):
        part = reply.part(index, "thinking")
        part.signature += thought.get("signature") or ""
        if data := thought.get("redactedContent"):  # each piece is encoded by itself
            part.data = b64(b64decode(part.data) + b64decode(data))
        yield from reply.add(part, thought.get("text"))


def _body(request: Request) -> dict[str, Any]:
    model = request.model
    owner = _catalog.facts(model).get("owner")
    body: dict[str, Any] = {}
    thinking, effort, most = plan_thinking(request)
    if owner != "anthropic":  # every maker's models have thinking fields of their own, and a wrong one is refused
        thinking, effort = None, None
    if request.max_tokens or model.max_output:
        body["inferenceConfig"] = {"maxTokens": most}
    fields = {"thinking": thinking, "output_config": effort and {"effort": effort}}
    if fields := {name: value for name, value in fields.items() if value}:
        body["additionalModelRequestFields"] = fields
    cached = owner in CACHES and _catalog.rates(model)[2] is not None
    if request.system:
        body["system"] = [{"text": request.system}, *([CACHE_POINT] if cached else [])]
    tools = request.tools if model.tools else []
    if tools:
        body["toolConfig"] = {
            "tools": [
                {
                    "toolSpec": {
                        "name": t.name,
                        "description": t.description or t.name,
                        "inputSchema": {"json": t.schema},
                    }
                }
                for t in tools
            ]
        }
    messages: list[dict[str, Any]] = []  # the API wants the roles to alternate
    for message in request.messages:
        _append(messages, message.role, _content(message, model, bool(tools)))
    if request.schema is not None:
        _append(messages, "user", [{"text": schema_text(request.schema)}])
    if cached:  # the end of this request and that of the one before it
        for entry in [m for m in messages if m["role"] == "user"][-2:]:
            entry["content"].append(CACHE_POINT)
    return body | {"messages": messages}


def _append(messages: list[dict[str, Any]], role: str, content: list[dict[str, Any]]) -> None:
    role = "assistant" if role == "assistant" else "user"
    if content and messages and messages[-1]["role"] == role:
        messages[-1]["content"].extend(content)
    elif content:
        messages.append({"role": role, "content": content})


def _content(message: Message, model: ModelInfo, tools: bool) -> list[dict[str, Any]]:
    """The blocks of one message. Without tools to send, Converse refuses past calls and results, so they are text."""
    out: list[dict[str, Any]] = []
    for block in message.content:
        if isinstance(block, Image):
            out.append(_image(block, model))
        elif isinstance(block, ToolCall):
            if tools:
                out.append({"toolUse": {"toolUseId": tool_id(block.id), "name": block.name, "input": block.args}})
            else:
                out.append({"text": f"[tool call {block.name} {json.dumps(block.args, ensure_ascii=False)}]"})
        elif isinstance(block, Thinking) and same_model(message, model):
            if block.data:
                out.append({"reasoningContent": {"redactedContent": block.data}})
            elif block.signature:
                text = {"text": block.text, "signature": block.signature}
                out.append({"reasoningContent": {"reasoningText": text}})
        elif block.text.strip():
            out.append({"text": block.text})
    if message.role != "tool":
        return out
    out = out or [{"text": "(no tool output)"}]
    if not tools:
        return [{"text": f"[tool result of {message.tool_name}]"}, *out]
    result: dict[str, Any] = {"toolUseId": tool_id(message.tool_call_id or ""), "content": out}
    if message.is_error:
        result["status"] = "error"
    return [{"toolResult": result}]


def _image(image: Image, model: ModelInfo) -> dict[str, Any]:
    if not model.images:
        return {"text": NO_IMAGES_TEXT}
    kind = image.media_type.removeprefix("image/").replace("jpg", "jpeg")
    return {"image": {"format": kind, "source": {"bytes": b64(image.data)}}}
