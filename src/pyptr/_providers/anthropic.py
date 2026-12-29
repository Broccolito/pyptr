"""The Anthropic Messages API, and what the Converse adapter shares with it: `Reply` and the thinking plan."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from .. import _config
from .._errors import ProviderError, PyptrError
from .._redact import redact
from .._types import Block, Delta, Image, Message, ModelInfo, Request, Text, Thinking, ToolCall, Usage
from .._usage import price
from . import ProviderRecord, _catalog, _http, key_for, offline

VERSION = "2026-10-21"  # this version refuses temperature, top_p and top_k, so none is sent
HOUR = {"type": "ephemeral", "ttl": "1h"}
CACHE_GAP = 240  # seconds between two requests after which a five-minute cache entry is likely gone
TRANSIENT = ("overloaded_error", "api_error", "timeout_error", "rate_limit_error")
BUDGETS = {"minimal": 1024, "low": 2048, "medium": 8192}  # tokens; every higher level gets 16384
STOPS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_use",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "refusal": "refusal",
    "guardrail_intervened": "refusal",
    "content_filtered": "refusal",
}
NO_IMAGES_TEXT = "(image omitted: this model does not accept images)"
SCHEMA_TEXT = (
    "When your work is complete, reply with only a JSON value that matches this JSON Schema, "
    "with no other text and no code fence: "
)

# Thinking is bound to what came before it. When that changed (a tool was added, the start was summed up) newer models
# refuse the request, unless they are told to leave out that thinking.
CHANGED = "bound to a different conversation"
BINDING = "thinking-binding-controls-2026-08-01"

_changed: set[tuple[str, str]] = set()  # session and model of the requests that say so from the start
_tails: dict[str, tuple[float, bool]] = {}  # session id to its last request and whether its cache entries last an hour


class Anthropic:
    """A provider that speaks the Messages API.

    Switches in `record.extra`: `headers`; `auth_header="authorization"` sends the key as a bearer token;
    `cache_control_format="none"` leaves out the cache markers.
    """

    def __init__(self, record: ProviderRecord) -> None:
        self.name, self.record = record.name, record

    def models(self) -> list[ModelInfo]:
        return offline(self.record)

    def stream(self, request: Request) -> Iterator[Delta | Message]:
        hour = _lasts_an_hour(request.session_id)
        yield from respond(request, lambda reply, changed: self._events(reply, hour, changed))

    def _events(self, reply: Reply, hour: bool, changed: bool) -> Iterator[Delta]:
        request = reply.request
        url = (self.record.base_url or "").removesuffix("/v1") + "/v1/messages"
        body = self._body(request, hour)
        if drops := changed and body.get("thinking", {}).get("type") == "adaptive":
            body["thinking"]["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
        elif changed:  # only a request that thinks may ask for this
            body = self._body(without_thinking(request), hour)
        headers = self._headers(body.get("thinking"))
        if drops:
            headers["anthropic-beta"] = ",".join(filter(None, (headers.get("anthropic-beta"), BINDING)))
        for _, data in _http.stream_sse("POST", url, headers=headers, json=body, cancel=request.cancel):
            event = json.loads(data)
            kind = event.get("type")
            if kind == "content_block_delta":
                yield from block_delta(reply, event)
            elif kind == "content_block_start":
                yield from start_block(reply, event["index"], event["content_block"])
            elif kind == "content_block_stop":
                if event["index"] in reply.parts:
                    reply.parts[event["index"]].done = True
            elif kind == "message_start":
                reply.id = event["message"].get("id")
                take_usage(reply, event["message"].get("usage"))
            elif kind == "message_delta":
                take_usage(reply, event.get("usage"))
                reply.stop = event["delta"].get("stop_reason") or reply.stop
                reply.why = (event["delta"].get("stop_details") or {}).get("explanation")
            elif kind == "message_stop":
                return
            elif kind == "error":
                raise _error(event, data)

    def _headers(self, thinking: Mapping[str, Any] | None) -> dict[str, str]:
        own = {"content-type": "application/json", "accept": "text/event-stream", "anthropic-version": VERSION}
        betas = ["interleaved-thinking-2025-05-14"] if thinking and thinking["type"] == "enabled" else []
        key = key_for(self.name)
        if key and key.startswith("sk-ant-oat"):
            own["authorization"] = f"Bearer {key}"
            betas.append("oauth-2025-04-20")
        elif key and self.record.extra.get("auth_header") == "authorization":
            own["authorization"] = f"Bearer {key}"
        elif key:
            own["x-api-key"] = key
        headers = with_own(self.record, own)
        asked = [beta.strip() for beta in headers.pop("anthropic-beta", "").split(",")]
        if betas := list(filter(None, dict.fromkeys([*asked, *betas]))):
            headers["anthropic-beta"] = ",".join(betas)
        return headers

    def _body(self, request: Request, hour: bool) -> dict[str, Any]:
        """The request body. Its prefix is the same bytes on every turn, so that the provider's cache holds."""
        model, facts = request.model, _catalog.facts(request.model)
        cached = self.record.extra.get("cache_control_format") != "none"
        native = request.schema is not None and bool(facts.get("structured"))
        thinking, effort, most = plan_thinking(request)
        body: dict[str, Any] = {"model": model.id, "max_tokens": most, "stream": True}
        if cached:  # the moving end of the conversation; a prefix below the model's minimum is simply not cached
            body["cache_control"] = HOUR if hour else {"type": "ephemeral"}
        if thinking:
            body["thinking"] = thinking
        output: dict[str, Any] = {"effort": effort} if effort else {}
        if native:
            output["format"] = {"type": "json_schema", "schema": request.schema}
        if output:
            body["output_config"] = output
        if request.tools and model.tools:
            body["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.schema} for t in request.tools
            ]
        if request.system:
            body["system"] = [{"type": "text", "text": request.system} | ({"cache_control": HOUR} if cached else {})]
        instruction = None if native or request.schema is None else schema_text(request.schema)
        messages = _messages(request, instruction, bool(facts.get("mid_system")))
        opening = messages[0]["content"] if messages else []
        if cached and len(opening) > 1 and opening[0]["type"] == "text":  # the project's block, before the prompt
            opening[0]["cache_control"] = HOUR
        return body | {"messages": messages}


def _lasts_an_hour(session: str) -> bool:
    """Whether to cache for an hour: once a session has paused between two requests, for the rest of it."""
    if not session:
        return False
    now = time.time()  # goes on while the computer sleeps, as the provider's clock does
    last, hour = _tails.get(session, (now, False))
    hour = hour or now - last > CACHE_GAP
    _tails[session] = now, hour
    return hour


def _messages(request: Request, instruction: str | None, mid_system: bool) -> list[dict[str, Any]]:
    """The conversation. Tool results in a row are one user message; an operator's words are a system message
    where the model takes one at that place."""
    runs: list[tuple[str, list[dict[str, Any]]]] = []
    for message in request.messages:
        kind: str = "operator" if message.meta.get("kind") == "operator" else message.role
        content = _content(message, request.model)
        if content and runs and kind in ("tool", "operator") and runs[-1][0] == kind:
            runs[-1][1].extend(content)
        elif content:
            runs.append((kind, content))
    if instruction:
        runs.append(("operator", [{"type": "text", "text": instruction}]))
    out: list[dict[str, Any]] = []
    for i, (kind, content) in enumerate(runs):
        follows = bool(out) and out[-1]["role"] == "user"
        ends = i + 1 == len(runs) or runs[i + 1][0] == "assistant"
        role = "system" if kind == "operator" and mid_system and follows and ends else "user"
        out.append({"role": "assistant" if kind == "assistant" else role, "content": content})
    return out


def _content(message: Message, model: ModelInfo) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for block in message.content:
        if isinstance(block, Image):
            out.append(_image(block, model))
        elif isinstance(block, ToolCall):
            out.append({"type": "tool_use", "id": tool_id(block.id), "name": block.name, "input": block.args})
        elif isinstance(block, Thinking) and same_model(message, model) and (block.data or block.signature):
            if block.data:
                out.append({"type": "redacted_thinking", "data": block.data})
            else:
                out.append({"type": "thinking", "thinking": block.text, "signature": block.signature})
        elif block.text.strip():  # the API refuses blank text
            out.append({"type": "text", "text": block.text})
    if message.role != "tool":
        return out
    if model.images and out and all(part["type"] == "image" for part in out):
        out.insert(0, {"type": "text", "text": "(see attached image)"})
    result: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_id(message.tool_call_id or "")}
    if out:
        result["content"] = out
    if message.is_error:
        result["is_error"] = True
    return [result]


def _image(image: Image, model: ModelInfo) -> dict[str, Any]:
    if not model.images:
        return {"type": "text", "text": NO_IMAGES_TEXT}
    return {"type": "image", "source": {"type": "base64", "media_type": image.media_type, "data": b64(image.data)}}


def start_block(reply: Reply, index: int, block: dict[str, Any]) -> Iterator[Delta]:
    kind = block.get("type")
    if kind == "text":
        yield from reply.add(reply.part(index, "text"), block.get("text"))
    elif kind == "thinking":
        part = reply.part(index, "thinking")
        part.signature = block.get("signature") or ""
        yield from reply.add(part, block.get("thinking"))
    elif kind == "redacted_thinking":
        reply.part(index, "thinking").data = block.get("data") or ""
    elif kind == "tool_use":
        part = reply.part(index, "tool")
        part.id, part.name = str(block.get("id") or ""), str(block.get("name") or "")
        part.args = block.get("input")


def block_delta(reply: Reply, event: dict[str, Any]) -> Iterator[Delta]:
    part, delta = reply.parts.get(event["index"]), event["delta"]
    if part is None:  # a block of a type pyptr does not use
        return
    if delta.get("type") == "signature_delta":
        part.signature += delta["signature"]
    else:
        yield from reply.add(
            part, delta.get({"text": "text", "thinking": "thinking", "tool": "partial_json"}[part.kind])
        )


def take_usage(reply: Reply, usage: Any) -> None:
    written = usage.get("cache_creation") if isinstance(usage, dict) else None
    if isinstance(written, dict):
        lives: list[Any] = [written.get(f"ephemeral_{life}_input_tokens") for life in ("5m", "1h")]
        usage = {**usage, "hour": lives[1]}
        if usage.get("cache_creation_input_tokens") is None:
            usage["cache_creation_input_tokens"] = None if None in lives else sum(lives)
    reply.count(
        usage,
        input="input_tokens",
        output="output_tokens",
        cache_read="cache_read_input_tokens",
        cache_write="cache_creation_input_tokens",
        hour="hour",
    )


def _error(event: dict[str, Any], data: str) -> ProviderError:
    """The error of an `error` event."""
    kind, text = _http.explain(data)
    again = kind in TRANSIENT and _http.retryable(data)  # its details tell a spending limit from a rate limit
    return ProviderError(redact(f"{kind or 'error'}: {text}"), request_id=event.get("request_id"), retryable=again)


# ---------------------------------------------------------------- shared with bedrock.py


@dataclass(slots=True)
class Part:
    """One content block while it is streamed."""

    index: int
    kind: Literal["text", "thinking", "tool"]
    pieces: list[str] = field(default_factory=list)
    signature: str = ""
    data: str = ""
    id: str = ""
    name: str = ""
    args: Any = None  # arguments sent whole, not in pieces
    done: bool = False

    def block(self) -> Block:
        text = "".join(self.pieces)
        if self.kind == "text":
            return Text(text)
        if self.kind == "thinking":
            return Thinking(text, self.signature or None, self.data or None)
        args, problem = parse_args(text or json.dumps(self.args or {}))
        return ToolCall(self.id or f"call_{uuid.uuid4().hex}", self.name or "unknown_tool", args, problem)


class Reply:
    """One attempt at a reply: the blocks, token counts and stop reason received so far."""

    def __init__(self, request: Request) -> None:
        self.request = request
        self.parts: dict[int, Part] = {}  # by the provider's block index
        self.counts: dict[str, Any] | None = None  # None until the provider reports any
        self.stop: str | None = None  # the provider's own word
        self.why: str | None = None  # its explanation of a refusal
        self.id: str | None = None

    def part(self, index: int, kind: Literal["text", "thinking", "tool"]) -> Part:
        """The block at that index, opened when it is new."""
        return self.parts.setdefault(index, Part(len(self.parts), kind))

    def add(self, part: Part, text: Any) -> Iterator[Delta]:
        if text and isinstance(text, str):
            part.pieces.append(text)
            yield Delta(part.kind, text, part.index)

    def count(self, usage: Any, **names: str) -> None:
        """Take over reported token counts. Each report replaces the last, but null keeps the earlier value."""
        if not isinstance(usage, dict) or usage.keys().isdisjoint(names.values()):
            return
        counts = self.counts = self.counts or {}
        for name, key in names.items():
            if key in usage and (usage[key] is not None or name not in counts):
                counts[name] = usage[key]

    def close(self) -> None:
        """Raise when the reply is not complete."""
        if self.stop is None:
            raise ProviderError("The provider's reply ended before it was complete.", retryable=True)
        if self.stop not in STOPS:
            # output that missed its schema can be right the next time
            raise ProviderError(
                f"The provider stopped with: {self.stop}", retryable=self.stop == "schema_enforcement_failed"
            )

    def usage(self) -> Usage:
        model = self.request.model
        usage = Usage(provider=model.provider, model=model.id, request_id=self.id)
        if self.counts is not None:  # a count the provider leaves out of its report is zero
            usage.input, usage.output, usage.cache_read, usage.cache_write, hour = (
                n if type(n := self.counts.get(name, 0)) is int and 0 <= n < 1 << 53 else None
                for name in ("input", "output", "cache_read", "cache_write", "hour")
            )
            usage.cost = None if hour is None else price(usage, model, hour_write=hour)
        return usage

    def blocks(self, *, whole: bool) -> list[Block]:
        """The blocks received. Unless the reply is whole, a tool call still being written is left out."""
        parts = [p for p in self.parts.values() if whole or p.done or p.kind != "tool"]
        return [p.block() for p in parts if p.kind == "tool" or p.pieces or p.signature or p.data]

    def message(self) -> Message:
        content, stop, error = self.blocks(whole=True), STOPS[self.stop or ""], None
        if stop in ("stop", "tool_use"):  # what the reply holds counts, not what the provider calls it
            stop = "tool_use" if any(isinstance(block, ToolCall) for block in content) else "stop"
        if stop == "refusal":
            filtered = "" if self.stop == "refusal" else f" ({self.stop})"
            error = str(self.why or f"The model declined to answer{filtered}.")
        elif self.stop == "model_context_window_exceeded":
            error = f"The reply filled the model's context window ({self.stop})."
        model = self.request.model
        return Message(
            "assistant", content, model.provider, model.id, stop_reason=stop, usage=self.usage(), error=error
        )

    def failed(self, error: ProviderError) -> Message:
        if error.request_id:
            error = ProviderError(f"{error} (request {error.request_id})")
        usage = None if self.counts is None else self.usage()
        return _http.failed(self.request, error, self.blocks(whole=False), usage=usage)


def without_thinking(request: Request) -> Request:
    """The request with a history that holds no thinking."""
    kept = [replace(m, content=[b for b in m.content if not isinstance(b, Thinking)]) for m in request.messages]
    return replace(request, messages=kept)


def respond(request: Request, events: Callable[[Reply, bool], Iterator[Delta]]) -> Iterator[Delta | Message]:
    """Run one request: the deltas, then the message.

    `events` makes one attempt and fills its Reply. It is told whether to leave out thinking that the history no
    longer fits; an attempt that is refused for such thinking is made again without it.
    """
    reply = Reply(request)
    session = request.session_id, request.model.id

    def tried() -> Iterator[Delta]:
        try:
            yield from events(reply, session in _changed)
        except ProviderError as error:
            if CHANGED not in str(error) or session in _changed:
                raise
            _changed.add(session)
            yield from events(reply, True)

    def attempt() -> Iterator[Delta]:
        nonlocal reply
        reply = Reply(request)
        for delta in tried():
            yield delta
            if request.cancel.is_set():
                break
        if request.cancel.is_set():
            raise ProviderError("The request was cancelled.")
        reply.close()

    try:
        yield from _http.with_retries(attempt, cancel=request.cancel, on_retry=request.options.get("on_retry"))
        message = reply.message()
    except ProviderError as error:
        message = reply.failed(error)
    except PyptrError:  # a missing key or a wrong setting is the person's to fix
        raise
    except Exception as error:  # the server decides what is in a reply
        message = reply.failed(ProviderError(redact(f"The request or its reply is not usable: {error!r}"[:500])))
    yield message


def plan_thinking(request: Request) -> tuple[dict[str, Any] | None, str | None, int]:
    """The `thinking` field, the effort and max_tokens of a request, from the model's facts."""
    model, facts = request.model, _catalog.facts(request.model)
    level = _catalog.level(model, request.thinking)
    cap = model.max_output or request.max_tokens or 16384
    if request.max_tokens:
        most = min(request.max_tokens, cap)
    else:  # some models may write as much as their whole window
        most = min(cap, (model.context_window or 2 * cap) // 2)
    if level is None and not model.thinking:
        return None, None, most
    if level == "off":
        return ({"type": "disabled"} if "off" in facts.get("levels", ()) else None), None, most
    if (limits := facts.get("budget")) and not facts.get("effort"):
        if level is None:
            return None, None, most
        budget = max(BUDGETS.get(level, 16384), limits.get("min", 0))
        budget = min(budget, limits.get("max", budget))
        room = min(max(most, budget + 1024), cap)
        budget = min(budget, max(1024, room - 1024))
        return ({"type": "enabled", "budget_tokens": budget}, None, room) if budget < room else (None, None, most)
    shown = "summarized" if _config.can_ask() else "omitted"  # nobody reads it in a script
    return {"type": "adaptive", "display": shown}, "low" if level == "minimal" else level, most


def with_own(record: ProviderRecord, own: Mapping[str, str]) -> dict[str, str]:
    """The provider's configured headers under the adapter's own, which win. A key replaces configured ones."""
    extra = {name.lower(): value for name, value in record.extra.get("headers", {}).items()}
    if "x-api-key" in own or "authorization" in own:
        extra = {name: value for name, value in extra.items() if name not in ("x-api-key", "authorization")}
    return extra | dict(own)


def parse_args(text: str) -> tuple[dict[str, Any], str | None]:
    """The arguments of a tool call, or {} and what is wrong with them."""
    try:
        args = json.loads(text, strict=False)
        json.dumps(args, allow_nan=False)  # what cannot be sent back would break every later request
    except (ValueError, RecursionError) as error:
        return {}, f"The arguments are not valid JSON: {error}"
    if not isinstance(args, dict):
        return {}, f"The arguments are a JSON {type(args).__name__}, not an object."
    return args, None


def same_model(message: Message, model: ModelInfo) -> bool:
    """Whether this model wrote the message; only then can it take its signed reasoning back."""
    return (message.provider, message.model) == (model.provider, model.id)


def tool_id(id: str) -> str:
    """A tool-call id the API accepts. One from another provider that it would refuse is replaced by a hash of it."""
    return id if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", id) else "call_" + hashlib.sha256(id.encode()).hexdigest()[:24]


def schema_text(schema: Mapping[str, Any]) -> str:
    """The instruction for a model without structured output."""
    return SCHEMA_TEXT + json.dumps(schema, separators=(",", ":"), ensure_ascii=False)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")
