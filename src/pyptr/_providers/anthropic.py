"""The Anthropic Messages API, and what the Converse adapter shares with it: `Reply` and the thinking plan."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Any

from .. import _config
from .._errors import ProviderError
from .._redact import redact
from .._types import Delta, Image, Message, ModelInfo, Request, Thinking, ToolCall, Usage
from .._usage import price
from . import ProviderRecord, _catalog, _http, key_for, key_header, openai
from .openai import NO_IMAGES_TEXT, SEE_IMAGE_TEXT, Adapter, b64, budget, count, digest, schema_text, until_stop

VERSION = "2026-10-21"  # this version refuses temperature, top_p and top_k, so none is sent
HOUR = {"type": "ephemeral", "ttl": "1h"}
CACHE_GAP = 240  # seconds between two requests after which a five-minute cache entry is likely gone
TRANSIENT = ("overloaded_error", "api_error", "timeout_error", "rate_limit_error")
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
FAULTS = ("schema_enforcement_failed", "malformed_tool_use", "malformed_model_output")  # can be right the next time

# Thinking is bound to what came before it. When that changed (a tool was added, the start was summed up) newer models
# refuse the request, unless they are told to leave out that thinking.
CHANGED = "bound to a different conversation"
BINDING = "thinking-binding-controls-2026-08-01"

_changed: set[tuple[str, str]] = set()  # session and model of the requests that say so from the start
_tails: dict[str, tuple[float, bool]] = {}  # session id to its last request and whether its cache entries last an hour


class Reply(openai.Reply):
    """A reply of the Messages API or of Converse. `stop` is the provider's own word."""

    def __init__(self, request: Request) -> None:
        super().__init__(request)
        self.reported: dict[str, Any] = {}

    def count(self, usage: Any, *names: str) -> None:
        """Take over reported token counts. Each report replaces the last, but null keeps the earlier value.

        `names` are those of the input, the output, the tokens read from and written to a cache, and, of the last, those
        written for an hour.
        """
        if not isinstance(usage, dict) or usage.keys().isdisjoint(names):
            return
        self.reported |= {key: n for key, n in usage.items() if n is not None or key not in self.reported}
        input, output, read, written, hour = (count(self.reported, name) for name in names)
        self.counts = Usage(input, output, read, written)
        self.counts.cost = None if hour is None else price(self.counts, self.request.model, hour_write=hour)

    def arguments(self, text: str) -> tuple[dict[str, Any], str | None]:
        """The arguments of a tool call, or {} and what is wrong with them."""
        try:
            args = json.loads(text, strict=False)
            json.dumps(args, allow_nan=False)  # what cannot be sent back would break every later request
        except (ValueError, RecursionError) as error:
            return {}, f"The arguments are not valid JSON: {error}"
        if not isinstance(args, dict):
            return {}, f"The arguments are a JSON {type(args).__name__}, not an object."
        return args, None

    def close(self) -> None:
        super().close()
        if self.stop in FAULTS:
            raise ProviderError(f"The provider stopped the reply: {self.stop}.", retryable=True)

    def ending(self) -> tuple[str | None, str | None]:
        stop, note = self.ended(self.stop, STOPS), None
        if stop == "refusal":
            filtered = "" if self.stop == "refusal" else f" ({self.stop})"
            note = str(self.note or f"The model declined to answer{filtered}.")
        elif self.stop == "model_context_window_exceeded":
            note = f"The reply filled the model's context window ({self.stop})."
        return stop, note


class Anthropic(Adapter):
    """A provider that speaks the Messages API.

    Switches in `record.extra`: `headers`; `auth_header="authorization"` sends the key as a bearer token;
    `cache_control_format="none"` leaves out the cache markers.
    """

    reply = Reply
    unusable = "The request or its reply is not usable"

    def events(self, reply: Any) -> Iterator[Delta]:
        """One attempt, made again without the thinking that the history no longer fits when it is refused for that."""
        session = reply.request.session_id, reply.request.model.id
        try:
            yield from self._attempt(reply, session in _changed)
        except ProviderError as error:
            if CHANGED not in str(error) or session in _changed:
                raise
            _changed.add(session)
            yield from self._attempt(reply, True)

    def _attempt(self, reply: Reply, changed: bool) -> Iterator[Delta]:
        request, hour = reply.request, _lasts_an_hour(reply.request.session_id)
        url = (self.record.base_url or "").removesuffix("/v1") + "/v1/messages"
        body = self._body(request, hour)
        if drops := changed and body.get("thinking", {}).get("type") == "adaptive":
            body["thinking"]["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
        elif changed:  # only a request that thinks may ask for this
            body = self._body(without_thinking(request), hour)
        headers = self._sent_headers(body.get("thinking"))
        if drops:
            headers["anthropic-beta"] = ",".join(filter(None, (headers.get("anthropic-beta"), BINDING)))
        for _, data in until_stop(  # the stream has no name here: an error would keep it open
            _http.stream_sse("POST", url, headers=headers, json=body, cancel=request.cancel), reply
        ):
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
                reply.note = openai._dict(event["delta"].get("stop_details")).get("explanation")
            elif kind == "message_stop":
                return
            elif kind == "error":
                raise _error(event, data)

    def _sent_headers(self, thinking: Mapping[str, Any] | None) -> dict[str, str]:
        own = {"accept": "text/event-stream", "anthropic-version": VERSION}
        betas = ["interleaved-thinking-2025-05-14"] if thinking and thinking["type"] == "enabled" else []
        key = key_for(self.name)
        if key and key.startswith("sk-ant-oat"):
            own["authorization"] = f"Bearer {key}"
            betas.append("oauth-2025-04-20")
        else:
            own |= key_header(self.record, key)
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
        if isinstance(block, Image) and model.images:
            source = {"type": "base64", "media_type": block.media_type, "data": b64(block.data)}
            out.append({"type": "image", "source": source})
        elif isinstance(block, Image):
            out.append({"type": "text", "text": NO_IMAGES_TEXT})
        elif isinstance(block, ToolCall):
            out.append({"type": "tool_use", "id": tool_id(block.id), "name": block.name, "input": block.args})
        elif isinstance(block, Thinking) and same_model(message, model) and (block.data or block.signature):
            if block.data:
                out.append({"type": "redacted_thinking", "data": block.data})
            else:
                out.append({"type": "thinking", "thinking": signed_text(block), "signature": block.signature})
        elif block.text.strip():  # the API refuses blank text
            out.append({"type": "text", "text": block.text})
    if message.role != "tool":
        return out
    if model.images and out and all(part["type"] == "image" for part in out):
        out.insert(0, {"type": "text", "text": SEE_IMAGE_TEXT})
    result: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_id(message.tool_call_id or "")}
    if out:
        result["content"] = out
    if message.is_error and all(part["type"] == "text" for part in out):  # it goes with text only
        result["is_error"] = True
    return [result]


def start_block(reply: Reply, index: int, block: dict[str, Any]) -> Iterator[Delta]:
    kind = block.get("type")
    if kind == "text":
        yield from reply.add(reply.part(index, "text"), block.get("text"))
    elif kind == "thinking":
        part = reply.part(index, "thinking", signature=block.get("signature") or "")
        yield from reply.add(part, block.get("thinking"))
    elif kind == "redacted_thinking":
        reply.part(index, "thinking", data=block.get("data"))
    elif kind == "tool_use":
        reply.part(index, "tool", id=block.get("id") or "", name=block.get("name") or "", args=block.get("input"))


def block_delta(reply: Reply, event: dict[str, Any]) -> Iterator[Delta]:
    part, delta = reply.parts.get(event["index"]), event["delta"]
    if part is None:  # a block of a type pyptr does not use
        return
    if delta.get("type") == "signature_delta":
        part.signature = (part.signature or "") + (delta.get("signature") or "")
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
    cached = "cache_read_input_tokens", "cache_creation_input_tokens"
    reply.count(usage, "input_tokens", "output_tokens", *cached, "hour")


def _error(event: dict[str, Any], data: str) -> ProviderError:
    """The error of an `error` event."""
    kind, text = _http.explain(data)
    again = kind in TRANSIENT and _http.retryable(data)  # its details tell a spending limit from a rate limit
    return ProviderError(redact(f"{kind or 'error'}: {text}"), request_id=event.get("request_id"), retryable=again)


# ---------------------------------------------------------------- shared with bedrock.py


def without_thinking(request: Request) -> Request:
    """The request with a history that holds no thinking."""
    kept = [replace(m, content=[b for b in m.content if not isinstance(b, Thinking)]) for m in request.messages]
    return replace(request, messages=kept)


def signed_text(block: Thinking) -> str:
    """The words that go back with their signature: none, which is always allowed, when a secret was taken out of them,
    because changed words are refused."""
    return "" if "[secret:" in block.text else block.text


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
        tokens = budget(level, limits)
        room = min(max(most, tokens + 1024), cap)
        tokens = min(tokens, max(1024, room - 1024))
        return ({"type": "enabled", "budget_tokens": tokens}, None, room) if tokens < room else (None, None, most)
    shown = "summarized" if _config.can_ask() else "omitted"  # nobody reads it in a script
    return {"type": "adaptive", "display": shown}, "low" if level == "minimal" else level, most


def with_own(record: ProviderRecord, own: Mapping[str, str]) -> dict[str, str]:
    """The provider's configured headers under the adapter's own, which win. A key replaces configured ones."""
    extra = {name.lower(): value for name, value in record.extra.get("headers", {}).items()}
    if "x-api-key" in own or "authorization" in own:
        extra = {name: value for name, value in extra.items() if name not in ("x-api-key", "authorization")}
    return extra | dict(own)


def same_model(message: Message, model: ModelInfo) -> bool:
    """Whether this model wrote the message; only then can it take its signed reasoning back."""
    return (message.provider, message.model) == (model.provider, model.id)


def tool_id(id: str) -> str:
    """A tool-call id the API accepts. One from another provider that it would refuse is replaced by a hash of it."""
    return id if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", id) else "call_" + digest(id)[:24]
