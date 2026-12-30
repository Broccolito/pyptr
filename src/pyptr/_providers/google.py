"""The Google adapter: Gemini's `streamGenerateContent`."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from .._errors import ProviderError
from .._types import Block, Delta, Image, Message, Request, Thinking, ToolCall, Usage
from . import _catalog
from .openai import (
    Adapter,
    Reply,
    b64,
    budget,
    compact,
    count,
    fresh,
    grouped,
    schema_text,
    split,
    wire_id,
)

TOOL_IMAGES_TEXT = "Tool result image:"

FINISH = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "CONTINUATION": "length",
    **dict.fromkeys(("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY"), "refusal"),
}
FAULTS = {  # a call that went wrong, and whether it can be right the next time
    "MALFORMED_FUNCTION_CALL": True,
    "MALFORMED_RESPONSE": True,
    "UNEXPECTED_TOOL_CALL": True,
    "TOO_MANY_TOOL_CALLS": False,
    "MISSING_THOUGHT_SIGNATURE": False,
}
CACHED_FROM = 4096  # prompt tokens from which Google caches by itself


class Google(Adapter):
    """Gemini models. Thought signatures go back on the part they came with, to the same model only."""

    path = "/models/{model}:streamGenerateContent?alt=sse"

    def body(self, request: Request) -> dict[str, Any]:
        model, facts = request.model, _catalog.facts(request.model)
        named = "budget" not in facts or facts.get("effort", False)  # takes thinking levels by name
        body: dict[str, Any] = {}
        if request.system:
            body["systemInstruction"] = {"parts": [{"text": request.system}]}
        tools = [
            {"name": tool.name, "description": tool.description, "parametersJsonSchema": _schema(tool.schema)}
            for tool in request.tools
            if model.tools
        ]
        if tools:
            body["tools"] = [{"functionDeclarations": tools}]
        contents: list[dict[str, Any]] = []
        for results, group in grouped(request):
            contents += _results(group, inline=named) if results else filter(None, map(_content, group))
        settings: dict[str, Any] = {}
        if request.max_tokens:
            settings["maxOutputTokens"] = request.max_tokens
        level = _catalog.level(model, request.thinking)
        if level == "off" and named:  # these models always think: the least they can
            level = next((x for x in facts.get("levels", ()) if x != "off"), None)
        if level or model.thinking:
            thinking: dict[str, Any] = {} if request.thinking == "off" else {"includeThoughts": True}
            if not named:
                thinking["thinkingBudget"] = {"off": 0, None: -1}.get(level, budget(level, facts["budget"]))
            elif level:
                thinking["thinkingLevel"] = level.upper()
            if thinking:
                settings["thinkingConfig"] = thinking
        if request.schema:
            if facts.get("structured") and not tools:  # older models refuse it beside tools
                settings |= {"responseMimeType": "application/json", "responseJsonSchema": _schema(request.schema)}
            else:
                contents.append({"role": "user", "parts": [{"text": schema_text(request.schema)}]})
        if named:
            _vouch(contents)
        if settings:
            body["generationConfig"] = settings
        body["contents"] = contents
        return body

    def read(self, events: Iterator[dict[str, Any]], reply: Reply) -> Iterator[Delta]:
        for event in events:
            reply.id = reply.id or event.get("responseId")
            if (report := event.get("usageMetadata")) and isinstance(report, dict):
                cached = count(report, "cachedContentTokenCount")
                said, thought = count(report, "candidatesTokenCount"), count(report, "thoughtsTokenCount")
                output = None if said is None or thought is None else said + thought
                prompt = count(report, "promptTokenCount")
                input, written = fresh(prompt, cached), 0
                # Google does not count what it writes to the cache: where that has a price, all that is new may be
                if (prompt or 0) >= CACHED_FROM and _catalog.rates(reply.request.model, prompt or 0)[3] is not None:
                    input, written = 0, input
                reply.counts = Usage(input, output, cached, written)
            if reason := (event.get("promptFeedback") or {}).get("blockReason"):
                reply.stop, reply.note = "refusal", f"The provider blocked the prompt: {reason}."
            answer = (event.get("candidates") or [{}])[0]
            for part in (answer.get("content") or {}).get("parts") or []:
                yield from _read(part, reply)
            if reason := answer.get("finishReason"):
                more = answer.get("finishMessage")
                note = f"The provider stopped the reply: {reason}{f' ({more})' if more else ''}."
                if reason in FAULTS:
                    raise ProviderError(note, retryable=FAULTS[reason])
                reply.stop = reply.ended(reason, FINISH)
                reply.note = note if reply.stop == "refusal" else None
            if reply.stop and report:  # nothing comes after them, and some servers keep the connection open
                return


def _read(sent: dict[str, Any], reply: Reply) -> Iterator[Delta]:
    """One part of the reply. A call comes whole; text comes in pieces, the signature with the last."""
    signature = sent.get("thoughtSignature")
    if call := sent.get("functionCall"):
        part = reply.open("tool", id=call.get("id") or "", name=call.get("name") or "", signature=signature)
        yield from reply.add(part, compact(call.get("args") or {}))
    elif isinstance(text := sent.get("text"), str):
        kind: Any = "thinking" if sent.get("thought") else "text"
        last = reply.parts.get(len(reply.parts) - 1)
        if last is None or last.kind != kind or (last.signature and text):
            if not text:  # nothing to carry the signature
                return
            last = reply.open(kind)
        yield from reply.add(last, text)
        last.signature = signature or last.signature


def _schema(schema: Any) -> Any:
    """A JSON Schema without the keywords Google refuses."""
    if isinstance(schema, list):
        return [_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    return {key: _schema(value) for key, value in schema.items() if key not in ("$schema", "$id", "$comment")}


def _part(block: Block) -> dict[str, Any]:
    if isinstance(block, Image):
        return {"inlineData": {"mimeType": block.media_type, "data": b64(block.data)}}
    if isinstance(block, ToolCall):
        return {"functionCall": {"name": block.name, "args": block.args, "id": wire_id(block.id)}}
    return {"thought": True, "text": block.text} if isinstance(block, Thinking) else {"text": block.text}


def _content(message: Message) -> dict[str, Any] | None:
    parts: list[dict[str, Any]] = []
    signature = None  # of the next part
    for block in message.content:
        own = block.signature if isinstance(block, Thinking) and _signed(block.signature) else None
        if isinstance(block, Thinking) and not block.text:
            signature = own
            continue
        if own or signature:
            parts.append({**_part(block), "thoughtSignature": own or signature})
        else:
            parts.append(_part(block))
        signature = None
    return {"role": "model" if message.role == "assistant" else "user", "parts": parts} if parts else None


def _vouch(contents: list[dict[str, Any]]) -> None:
    """Models with thinking levels refuse the current turn when the first call of a step has no signature. A call of
    another model gets the value Google names for that."""
    for content in reversed(contents):
        parts = content["parts"]
        if content["role"] == "user":
            if not any("functionResponse" in part for part in parts):
                return
        elif call := next((part for part in parts if "functionCall" in part), None):
            call.setdefault("thoughtSignature", "skip_thought_signature_validator")


def _signed(signature: Any) -> bool:
    return bool(
        isinstance(signature, str)
        and signature
        and len(signature) % 4 == 0
        and re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", signature)
    )


def _results(group: list[Message], *, inline: bool) -> list[dict[str, Any]]:
    """Tool results as one user turn. Models with thinking levels take images in a result, others after it."""
    parts: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    for message in group:
        text, images = split(message)
        result: dict[str, Any] = {
            "name": message.tool_name or "",
            "response": {"error" if message.is_error else "output": text},
            "id": wire_id(message.tool_call_id or ""),
        }
        if images and inline:
            result["parts"] = [_part(image) for image in images]
        else:
            after += map(_part, images)
        parts.append({"functionResponse": result})
    turns = [{"role": "user", "parts": parts}]
    if after:
        turns.append({"role": "user", "parts": [{"text": TOOL_IMAGES_TEXT}, *after]})
    return turns
