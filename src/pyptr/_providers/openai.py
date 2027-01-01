"""The OpenAI adapters: the Responses API, and chat completions for every compatible endpoint. What every adapter shares
is here too: the request with its retries, the reply being streamed, and the pieces of a request."""

from __future__ import annotations

import base64
import json
import math
import os
import re
import secrets
import time
from collections.abc import Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass, field, replace
from hashlib import sha256
from itertools import groupby
from typing import Any, Literal
from urllib.parse import quote

from .._errors import ProviderError, PyptrError, warn
from .._redact import redact
from .._types import Block, Delta, Image, Message, ModelInfo, Request, Text, Thinking, ToolCall, Usage
from . import ProviderRecord, _catalog, key_for, key_header, offline
from ._http import failed, retryable, send, stream_sse, with_retries

NO_IMAGES_TEXT = "(image omitted: this model does not accept images)"
SCHEMA_TEXT = (
    "When your work is complete, reply with only a JSON value that matches this JSON Schema, "
    "with no other text and no code fence: "
)
NO_OUTPUT_TEXT = "(no tool output)"
SEE_IMAGE_TEXT = "(see attached image)"
TOOL_IMAGES_TEXT = "Attached image(s) from tool result:"

LISTING_SECONDS = 30  # how long a local server's model list is reused
REASONING_FIELDS = ("reasoning_content", "reasoning", "reasoning_text")
CONTEXT_FIELDS = ("context_length", "max_context_length", "max_model_len", "context_window")
Kind = Literal["text", "thinking", "tool"]

_told: set[str] = set()  # notices given in this process
_unsummarized: set[str] = set()  # models that refused to sum up their reasoning in this process
_renamed: set[str] = set()  # models that refused `max_tokens` in this process and want `max_completion_tokens`
_listings: dict[tuple[str, str], tuple[float, list[ModelInfo]]] = {}  # by name and address


# ---------------------------------------------------------------- the reply being streamed


@dataclass(slots=True)
class Part:
    """One block of the reply, in pieces."""

    kind: Kind
    index: int
    id: str = ""
    name: str = ""
    signature: str | None = None
    data: str | None = None
    phase: str | None = None
    args: Any = None  # arguments that came whole
    pieces: list[str] = field(default_factory=list)
    done: bool = False

    @property
    def text(self) -> str:
        return "".join(self.pieces)


class Reply:
    """What has arrived of one attempt at a reply."""

    def __init__(self, request: Request) -> None:
        self.request = request
        self.parts: dict[int, Part] = {}  # by the provider's index, else by position
        self.stop: str | None = None
        self.note: str | None = None  # why it stopped, when that is not usual
        self.counts: Usage | None = None  # None until the provider reports any
        self.id: str | None = None

    def part(self, index: int, kind: Kind, **known: Any) -> Part:
        """The part at that index, opened when it is new."""
        return self.parts.setdefault(index, Part(kind, len(self.parts), **known))

    def open(self, kind: Kind, **known: Any) -> Part:
        return self.part(len(self.parts), kind, **known)

    def going(self, kind: Kind) -> Part:
        """The part that text of this kind continues."""
        last = self.parts.get(len(self.parts) - 1)
        return last if last and last.kind == kind else self.open(kind)

    def add(self, part: Part, text: Any) -> Iterator[Delta]:
        if isinstance(text, str) and text:
            part.pieces.append(text)
            yield Delta(part.kind, text, part.index)

    def settle(self, part: Part, text: Any) -> Iterator[Delta]:
        """Make `text` the whole of a part, unless there is none."""
        had = part.text
        if isinstance(text, str) and text.startswith(had):
            yield from self.add(part, text[len(had) :])
        elif isinstance(text, str) and text:
            part.pieces = [text]

    def blocks(self, *, whole: bool) -> list[Block]:
        """The blocks so far. A signature that came with a text or a call goes before it, in a Thinking without text.
        Unless the reply is whole, a call that is not known to be complete is left out."""
        blocks: list[Block] = []
        seen = {"", *(call.id for message in self.request.messages for call in message.tool_calls)}
        for part in self.parts.values():
            text = part.text
            if part.kind == "thinking":
                if text or part.signature or part.data:
                    blocks.append(Thinking(text, part.signature or None, part.data or None))
                continue
            wanted = whole or part.done if part.kind == "tool" else text
            if not wanted:
                continue
            if part.signature:
                blocks.append(Thinking(signature=part.signature))
            if part.kind == "text":
                blocks.append(Text(text))
                continue
            id = str(part.id)  # some servers number their calls
            id = id if id not in seen else f"call_{secrets.token_hex(8)}"
            seen.add(id)
            args, problem = self.arguments(text or compact(part.args or {}))
            # a name that the model made up must be one that providers take back
            name = re.sub(r"[^A-Za-z0-9_-]", "_", str(part.name or "unknown_tool"))[:64]
            blocks.append(ToolCall(id, name, args, problem))
        return blocks

    def arguments(self, text: str) -> tuple[dict[str, Any], str | None]:
        return arguments(text)

    def close(self) -> None:
        """Raise when the reply is not complete."""
        if self.stop is None:
            raise ProviderError("The provider's reply ended before it was complete.", retryable=True)

    def ended(self, word: Any, known: Mapping[str, str], other: str = "stop") -> str:
        """The stop reason that the provider's word stands for. An unknown word is `other`, and the person is told."""
        if not word or not isinstance(word, str):
            raise ProviderError(redact(f"The provider stopped the reply: {word or 'no reason given'}.")[:500])
        if word not in known:
            self.request.options.get("notice", warn)(f"The provider ended the reply with: {word}.")
        return known.get(word, other)

    def ending(self) -> tuple[str | None, str | None]:
        """The stop reason, and why when that is not usual."""
        return self.stop, self.note or ("The model declined to answer." if self.stop == "refusal" else None)

    def message(self) -> Message:
        content, (stop, note), model = self.blocks(whole=True), self.ending(), self.request.model
        if stop in ("stop", "tool_use"):  # what the reply holds counts, not what the provider calls it
            stop = "tool_use" if any(isinstance(block, ToolCall) for block in content) else "stop"
        phases = [part.phase for part in self.parts.values() if part.kind == "text" and part.pieces]
        return Message(
            "assistant",
            content,
            provider=model.provider,
            model=model.id,
            stop_reason=stop,
            usage=self.usage(),
            error=note,
            meta={"phase": phases} if any(phases) else {},
        )

    def failed(self, error: ProviderError) -> Message:
        if error.request_id:
            error = ProviderError(f"{error} (request {error.request_id})")
        usage = self.usage() if self.counts else None
        return failed(self.request, error, self.blocks(whole=False), usage=usage)

    def usage(self) -> Usage:
        model = self.request.model
        return replace(self.counts or Usage(), provider=model.provider, model=model.id, request_id=self.id)


def until_stop[T](stream: Iterator[T], reply: Reply) -> Iterator[T]:
    """The stream of a reply. One that breaks off or falls silent after the stop reason has ended."""
    try:
        yield from stream
    except ProviderError:
        if reply.stop is None:
            raise


def arguments(text: str) -> tuple[dict[str, Any], str | None]:
    """The arguments a model wrote, or {} and what is wrong with them."""
    if not text.strip():
        return {}, None
    try:
        try:
            args = _loads(text)
        except json.JSONDecodeError:  # a backslash that JSON does not know, as in a regular expression
            args = _loads(re.sub(r'(\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))|\\', lambda m: m[1] or r"\\", text))
    except (ValueError, RecursionError) as error:
        return {}, f"The arguments are not valid JSON: {error}"
    return (args, None) if isinstance(args, dict) else ({}, "The arguments are not a JSON object.")


def _loads(text: str) -> Any:
    return json.loads(text, strict=False, parse_float=_finite, parse_constant=_finite)


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} is not a JSON number")
    return value


def count(source: dict[str, Any], *keys: str) -> int | None:
    """A token count: 0 when the report leaves it out, None when it is not a count."""
    value = next((source[key] for key in keys if key in source), 0)
    return value if type(value) is int and 0 <= value < 1 << 53 else None


def fresh(prompt: int | None, *cached: int | None) -> int | None:
    """The prompt tokens that did not come from or go to a cache."""
    known = [n for n in cached if n is not None]
    return None if prompt is None or len(known) < len(cached) else max(0, prompt - sum(known))


def reported(error: Any) -> ProviderError:
    """An error that came inside a stream."""
    if not isinstance(error, dict):
        error = {"message": error}
    kinds = [str(error[key]) for key in ("status", "code", "type") if error.get(key) and error[key] != "error"]
    text = str(error.get("message") or "The provider reported an error.")
    return ProviderError(redact(": ".join([*kinds[:1], text]))[:500], retryable=retryable(" ".join([*kinds, text])))


# ---------------------------------------------------------------- requests


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def schema_text(schema: dict[str, Any]) -> str:
    """The instruction for a model without structured output."""
    return SCHEMA_TEXT + compact(schema)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def data_url(image: Image) -> str:
    return f"data:{image.media_type};base64,{b64(image.data)}"


def wire_id(id: str, most: int = 64) -> str:
    """A tool call's id in the characters and length every provider takes. Equal ids stay equal."""
    clean = re.sub(r"[^A-Za-z0-9_-]", "_", id)[:most]
    return id if clean == id else f"{clean[: most - 9]}_{digest(id)[:8]}"


def digest(id: str) -> str:
    return sha256(id.encode("utf-8", "replace")).hexdigest()


def history(request: Request) -> Iterator[Message]:
    """The messages as this model may read them, without empty texts: thinking of another model becomes text without
    its signatures, and a model that takes no images gets a note for each."""
    model = request.model
    for message in request.messages:
        other = message.role == "assistant" and (message.provider, message.model) != (model.provider, model.id)
        content: list[Block] = []
        for block in message.content:
            if isinstance(block, Thinking) and other:
                if not block.text.strip():
                    continue
                block = Text(f"{block.text}\n\n")
            elif isinstance(block, Thinking) and "[secret:" in (block.data or ""):
                block = replace(block, data=None)  # redaction changed it, and the provider would refuse it
            elif isinstance(block, Text) and not block.text:
                continue
            elif isinstance(block, Image) and not model.images:
                block = Text(NO_IMAGES_TEXT)
            content.append(block)
        yield replace(message, content=content, meta={} if other else message.meta)


def grouped(request: Request) -> Iterator[tuple[bool, list[Message]]]:
    """The history with consecutive tool results together: (are they results, messages)."""
    for results, group in groupby(history(request), key=lambda m: m.role == "tool"):
        yield results, list(group)


def split(message: Message) -> tuple[str, list[Image]]:
    """The text and the images of a tool result."""
    text = "\n".join(b.text for b in message.content if isinstance(b, Text))
    return text, [b for b in message.content if isinstance(b, Image)]


def budget(level: str | None, limits: dict[str, int]) -> int:
    """The thinking tokens of a level, for models that take a number instead."""
    wanted = max({"minimal": 1024, "low": 2048, "medium": 8192}.get(level or "", 16384), limits.get("min", 0))
    return min(wanted, limits.get("max", wanted))


class Adapter:
    """What the adapters share: one streamed request, its retries and its errors."""

    path = ""  # `{model}` stands for the model's id
    reply: type[Reply] = Reply
    unusable = "The request or its reply has an unexpected form"

    def __init__(self, record: ProviderRecord) -> None:
        self.record = record
        self.name = record.name

    def models(self) -> list[ModelInfo]:
        """The models of the catalog and of the settings."""
        return offline(self.record)

    def stream(self, request: Request) -> Iterator[Delta | Message]:
        """Send a request; yield the reply in pieces, then as one Message."""
        reply: Reply
        message: Message

        def attempt() -> Iterator[Delta]:
            nonlocal reply, message
            reply = self.reply(request)
            try:
                for delta in self.events(reply):
                    yield delta
                    if request.cancel.is_set():
                        break
                if request.cancel.is_set():  # a cancelled reply never counts as finished
                    raise ProviderError("The request was cancelled.")
                reply.close()
                message = reply.message()
            except PyptrError:  # a missing key or a wrong setting is the person's to fix
                raise
            except Exception as error:  # the server decides what is in a reply
                raise ProviderError(redact(f"{self.unusable}: {error!r}")[:500]) from error

        begun = False
        try:
            events = with_retries(attempt, cancel=request.cancel, on_retry=request.options.get("on_retry"))
            begun = True
            yield from events
        except ProviderError as error:  # its calls never run
            message = reply.failed(error)
            message.meta["retryable"] = error.retryable and begun  # else its attempts are used up
        yield message

    def events(self, reply: Reply) -> Iterator[Delta]:
        """Send the request of a reply once and fill the reply."""
        request = reply.request
        url = f"{self.record.base_url}{self.path.format(model=quote(request.model.id))}"
        headers, body = self.headers(request), self.body(request)
        with closing(stream_sse("POST", url, headers=headers, json=body, cancel=request.cancel)) as raw:  # type: ignore[type-var]
            yield from self.read(_events(until_stop(raw, reply)), reply)

    def headers(self, request: Request) -> dict[str, str]:
        return {**self.record.extra.get("headers", {}), "accept": "text/event-stream", **self.auth()}

    def auth(self) -> dict[str, str]:
        return key_header(self.record, key_for(self.name))

    def model_id(self, model: ModelInfo) -> str:
        """The model's name in a request: on Azure that of its deployment."""
        names = (
            os.environ.get("AZURE_OPENAI_DEPLOYMENT_NAME_MAP", "") if self.record.extra.get("deployment_model") else ""
        )
        pairs = (pair.partition("=") for pair in names.split(","))  # "model=deployment,model2=deployment2"
        return {k.strip(): v.strip() for k, _, v in pairs}.get(model.id) or model.id

    def body(self, request: Request) -> dict[str, Any]:
        raise NotImplementedError

    def read(self, events: Iterator[dict[str, Any]], reply: Reply) -> Iterator[Delta]:
        """Fill `reply` from the events of a stream."""
        raise NotImplementedError


def _events(raw: Iterator[tuple[str, str]]) -> Iterator[dict[str, Any]]:
    for name, data in raw:
        data = data.strip()
        if data == "[DONE]":
            return
        if not data:
            continue
        try:
            event = json.loads(data)
        except (ValueError, RecursionError):
            event = None
        if not isinstance(event, dict):
            raise ProviderError(f"Cannot read a streamed event: {redact(data)[:200]}")
        if event.get("error") or "error" in (name, event.get("type")):
            raise reported(event.get("error") or event)
        yield event


def _usage(report: Any, prompt: str, completion: str) -> Usage | None:
    if not report or not isinstance(report, dict):
        return None
    details = _dict(report.get(f"{prompt}_details"))
    if "cached_tokens" in details:
        cached = count(details, "cached_tokens")
    else:
        cached = count(report, "prompt_cache_hit_tokens", "cached_tokens")
    written = count(details, "cache_write_tokens")
    return Usage(fresh(count(report, prompt), cached, written), count(report, completion), cached, written)


# ---------------------------------------------------------------- Responses

STREAMED = {  # event type to the kind of part it extends
    "response.output_text.delta": "text",
    "response.refusal.delta": "text",
    "response.reasoning_summary_text.delta": "thinking",
    "response.reasoning_text.delta": "thinking",
    "response.function_call_arguments.delta": "tool",
}
ITEMS: dict[str, Kind] = {"message": "text", "reasoning": "thinking", "function_call": "tool"}
INCOMPLETE = {"max_output_tokens": "length", "content_filter": "refusal"}


class OpenAIResponses(Adapter):
    """OpenAI's Responses API. Nothing is stored there: reasoning goes back as the encrypted items it came in."""

    path = "/responses"

    def events(self, reply: Reply) -> Iterator[Delta]:
        """One attempt, made again without a summary of the reasoning when the organization may not have one."""
        ref = reply.request.model.ref
        asked = ref not in _unsummarized  # as this request does; another thread may learn it meanwhile
        try:
            yield from super().events(reply)
        except ProviderError as error:
            if error.status != 400 or "reasoning summar" not in str(error).lower() or not asked:
                raise
            _unsummarized.add(ref)
            yield from super().events(reply)

    def body(self, request: Request) -> dict[str, Any]:
        model, facts = request.model, _catalog.facts(request.model)
        explicit = self.record.extra.get("explicit_cache_mode", False) and model.price_cache_write is not None
        body: dict[str, Any] = {"model": self.model_id(model), "store": False, "stream": True}
        if request.session_id:
            body["prompt_cache_key"] = request.session_id[:64]
        level = _catalog.level(model, request.thinking)
        if level == "off":
            if "off" in facts.get("levels", ()) or (model.thinking and not facts):
                body["reasoning"] = {"effort": "none"}
        elif level or model.thinking:
            summary = {} if model.ref in _unsummarized else {"summary": "auto"}
            if reasoning := ({"effort": level} if level else {}) | summary:
                body["reasoning"] = reasoning
            body["include"] = ["reasoning.encrypted_content"]
        if request.max_tokens:
            body["max_output_tokens"] = max(16, request.max_tokens)
        if request.tools and model.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.schema,
                    "strict": False,
                }
                for tool in request.tools
            ]
        items: list[dict[str, Any]] = []
        if request.system:
            part: dict[str, Any] = {"type": "input_text", "text": request.system}
            if explicit:
                part["prompt_cache_breakpoint"] = {"mode": "explicit"}
            items.append({"role": "developer", "content": [part]})
        for message in history(request):
            items += self._items(message)
        if schema := request.schema:
            if facts.get("structured") and schema.get("type") == "object":
                form = {"type": "json_schema", "name": "answer", "schema": schema, "strict": _closed(schema)}
                body["text"] = {"format": form}
            else:
                items.append({"role": "developer", "content": schema_text(schema)})
        body["input"] = items
        return body

    def _items(self, message: Message) -> list[dict[str, Any]]:
        if message.role == "tool":
            text, images = split(message)
            output: Any = text or NO_OUTPUT_TEXT
            if images:
                output = list(map(_input, message.content))
            return [
                {"type": "function_call_output", "call_id": wire_id(message.tool_call_id or ""), "output": output},
            ]
        if message.role == "user":
            role = "developer" if message.meta.get("kind") == "operator" else "user"
            return [{"role": role, "content": list(map(_input, message.content))}] if message.content else []
        items: list[dict[str, Any]] = []
        phases = iter(message.meta.get("phase", ()))
        for block in message.content:
            if isinstance(block, Thinking) and block.data:
                items.append(json.loads(block.data))
            elif isinstance(block, Text):
                phase = next(phases, None)
                item = {"type": "message", "role": "assistant", "content": block.text}
                items.append({**item, "phase": phase} if phase else item)
            elif isinstance(block, ToolCall):
                call = {"call_id": wire_id(block.id), "name": block.name, "arguments": compact(block.args)}
                items.append({"type": "function_call", **call})
        while items and items[-1]["type"] == "reasoning":  # refused without the item it led to
            items.pop()
        return items

    def read(self, events: Iterator[dict[str, Any]], reply: Reply) -> Iterator[Delta]:
        parts: dict[Any, Part] = {}  # by item id and by output index
        refused = False

        def find(index: Any, id: Any) -> Part | None:
            return parts.get(id) or parts.get(index)

        def start(index: Any, item: dict[str, Any]) -> Part | None:
            part = find(index, item.get("id"))
            kind = ITEMS.get(item.get("type", ""))
            if part is None and kind:
                part = reply.open(kind, id=item.get("call_id") or "", name=item.get("name") or "")
                parts.update({key: part for key in (index, item.get("id")) if key is not None})
            return part

        def gap(part: Part) -> str:
            """What separates a message from an earlier one of the same reply."""
            earlier = any(p.kind == "text" and p.pieces for p in reply.parts.values() if p.index < part.index)
            return "\n\n" if earlier else ""

        def finish(index: Any, item: dict[str, Any]) -> Iterator[Delta]:
            nonlocal refused
            part = start(index, item)
            if part is None:
                return
            if part.kind == "text":
                part.phase = item.get("phase") or part.phase
                content = item.get("content") or []
                refused = refused or any(c.get("type") == "refusal" for c in content)
                text = "".join(c.get("text") or c.get("refusal") or "" for c in content)
                yield from reply.settle(part, text and gap(part) + text)
            elif part.kind == "tool":
                yield from reply.settle(part, item.get("arguments"))
            else:
                texts = [c["text"] for c in item.get("summary") or item.get("content") or [] if c.get("text")]
                yield from reply.settle(part, "\n\n".join(texts))
                if item.get("encrypted_content"):  # without it the item cannot go back
                    keep = ("type", "id", "summary", "encrypted_content", "content")
                    part.data = compact({key: item[key] for key in keep if key in item})

        for event in events:
            type = event.get("type", "")
            if type in STREAMED:
                part = find(event.get("output_index"), event.get("item_id"))
                if part and part.kind == STREAMED[type]:
                    refused = refused or type == "response.refusal.delta"
                    if part.kind == "text" and not part.pieces and event["delta"]:
                        yield from reply.add(part, gap(part))
                    yield from reply.add(part, event["delta"])
            elif type == "response.output_item.added":
                item = event["item"]
                if part := start(event.get("output_index"), item):
                    part.phase = item.get("phase")
            elif type == "response.reasoning_summary_part.added":
                part = find(event.get("output_index"), event.get("item_id"))
                if part and event.get("summary_index"):
                    yield from reply.add(part, "\n\n")
            elif type == "response.output_item.done":
                yield from finish(event.get("output_index"), event["item"])
            elif type in ("response.completed", "response.incomplete", "response.failed"):
                response = event["response"]
                reply.id = response.get("id")
                reply.counts = _usage(response.get("usage"), "input_tokens", "output_tokens")
                if type == "response.failed":
                    raise reported(response.get("error"))
                for index, item in enumerate(response.get("output") or []):  # what the events left out
                    yield from finish(index, item)
                if type == "response.completed":
                    reply.stop = "refusal" if refused else "stop"
                    return
                reason = (response.get("incomplete_details") or {}).get("reason")
                reply.stop = reply.ended(reason, INCOMPLETE, "length")
                if reply.stop == "refusal":
                    reply.note = f"The provider stopped the reply: {reason}."
                return


def _input(block: Block) -> dict[str, Any]:
    if isinstance(block, Image):
        return {"type": "input_image", "detail": "auto", "image_url": data_url(block)}
    return {"type": "input_text", "text": getattr(block, "text", "")}


def _closed(schema: Any) -> bool:
    """Whether OpenAI can enforce a schema: every object names all its properties as required and allows no others."""
    if isinstance(schema, list):
        return all(map(_closed, schema))
    if not isinstance(schema, dict):
        return True
    if schema.get("type") == "object" or "properties" in schema:
        listed = schema.get("properties", {})
        if schema.get("additionalProperties") is not False or set(schema.get("required", ())) != set(listed):
            return False
    if schema.keys() & {"oneOf", "allOf", "not", "if", "patternProperties", "default"}:
        return False
    return all(map(_closed, schema.values()))


# ---------------------------------------------------------------- chat completions

FINISH = {
    "stop": "stop",
    "end": "stop",
    "eos": "stop",
    "length": "length",
    "model_length": "length",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refusal",
    "error": "error",
}
LEVEL_NAMES = {"minimal": "low", "xhigh": "high", "max": "high"}  # what a local server is sent for these levels


class OpenAIChat(Adapter):
    """Chat completions, as OpenAI-compatible providers and local servers offer them. What differs between them
    is in the switches of the provider's record."""

    path = "/chat/completions"

    def events(self, reply: Reply) -> Iterator[Delta]:
        """One attempt, made again when an address of one's own serves a model that wants the newer name of the limit."""
        ref = reply.request.model.ref
        older = reply.request.max_tokens and self._switch("max_tokens_field") == "max_tokens"
        older = older and ref not in _renamed  # as this request does; another thread may learn it meanwhile
        try:
            yield from super().events(reply)
        except ProviderError as error:
            if error.status != 400 or "max_completion_tokens" not in str(error) or not older:
                raise
            _renamed.add(ref)
            yield from super().events(reply)

    def headers(self, request: Request) -> dict[str, str]:
        headers = super().headers(request)
        if self._switch("session_affinity") == "openrouter" and request.session_id:
            headers["x-session-id"] = request.session_id
        return headers

    def _switch(self, name: str, default: Any = False) -> Any:
        return self.record.extra.get(name, default)

    def body(self, request: Request) -> dict[str, Any]:
        model = request.model
        body: dict[str, Any] = {"model": self.model_id(model), "stream": True}
        if self._switch("supports_usage_in_streaming", True):
            body["stream_options"] = {"include_usage": True}
        if self._switch("supports_store", True):
            body["store"] = False
        if request.max_tokens:
            newer = "max_completion_tokens"
            body[newer if model.ref in _renamed else self._switch("max_tokens_field", newer)] = request.max_tokens
        body |= self._thinking(request)
        strict = {"strict": False} if self._switch("supports_strict_mode") else {}
        tools = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.schema,
                    **strict,
                },
            }
            for tool in request.tools
            if model.tools
        ]
        if tools or (model.tools and any(m.tool_calls for m in request.messages)):  # some refuse old calls without it
            body["tools"] = tools
        messages = self._messages(request)
        if request.schema:
            if self.record.local and not tools:  # local servers enforce it, and then the model can call no tool
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "answer", "schema": request.schema},
                }
            else:
                messages.append({"role": "user", "content": schema_text(request.schema)})
        body["messages"] = messages
        return body

    def _thinking(self, request: Request) -> dict[str, Any]:
        """The fields that set the thinking level. The person is told, once per model, when it cannot be sent."""
        fields, wanted, ref = self._thinking_fields(request), request.thinking, request.model.ref
        text = ""
        if wanted == "off":
            if not fields and request.model.thinking:
                text = f"{ref} cannot be told not to think, so it may."
        elif wanted and not fields:
            text = f"The thinking level {wanted} is not sent: {ref} takes none."
        elif wanted and not re.search("effort|max_tokens", compact(fields)):
            text = f"Thinking is turned on, without the level {wanted}: {ref} takes none."
        if text and text not in _told:
            _told.add(text)
            request.options.get("notice", warn)(text)
        return fields

    def _thinking_fields(self, request: Request) -> dict[str, Any]:
        model, facts = request.model, _catalog.facts(request.model)
        level = _catalog.level(model, request.thinking)
        if self.record.local and level:
            level = self._switch("level_names", LEVEL_NAMES).get(level, level) if model.thinking else None
        if level is None:
            return {}
        on = level != "off"
        # "off" goes only to a model known to take it
        effort = level if on else "none" if "off" in facts.get("levels", ()) or (model.thinking and not facts) else None
        form = self._switch("thinking_format", "openai")
        if form == "openrouter":
            if on and "budget" in facts and not facts.get("effort"):
                return {"reasoning": {"max_tokens": budget(level, facts["budget"])}}
            return {"reasoning": {"effort": effort}} if effort else {}
        switch = {"type": "enabled" if on else "disabled"}
        forms: dict[str, dict[str, Any]] = {
            "deepseek": {"thinking": switch} | ({"reasoning_effort": level} if on else {}),
            "zai": {"thinking": switch | ({"clear_thinking": False} if on else {})},
            "qwen": {"enable_thinking": on},
            "qwen-chat-template": {"chat_template_kwargs": {"enable_thinking": on, "preserve_thinking": True}},
            "together": {"reasoning": {"enabled": on}},
        }
        if form in forms:
            return forms[form]
        named = facts.get("effort", not facts) and self._switch("supports_reasoning_effort", True)
        return {"reasoning_effort": effort} if effort and named else {}

    def _messages(self, request: Request) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if request.system:
            developer = request.model.thinking and self._switch("supports_developer_role", True)
            out.append({"role": "developer" if developer else "system", "content": request.system})
        for results, group in grouped(request):
            if results:
                out += self._results(group)
                continue
            for message in group:
                sent = self._assistant(message, request.model) if message.role == "assistant" else _user(message)
                if sent:
                    out.append(sent)
        if self._switch("cache_control_format") == "anthropic" and request.model.price_cache_write is not None:
            last = next((m for m in reversed(out) if m["role"] == "user"), None)
            for sent in filter(None, (out[0] if request.system else None, last)):
                _cached(sent)
        return out

    def _results(self, group: list[Message]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        attached: list[Image] = []
        for message in group:
            text, images = split(message)
            sent = {
                "role": "tool",
                "tool_call_id": self._tool_id(message.tool_call_id or ""),
                "content": text or (SEE_IMAGE_TEXT if images else NO_OUTPUT_TEXT),
            }
            if self._switch("requires_tool_result_name"):
                sent["name"] = message.tool_name or ""
            out.append(sent)
            attached += images
        if attached:  # a tool message holds only text
            out.append({"role": "user", "content": [_part(Text(TOOL_IMAGES_TEXT)), *map(_part, attached)]})
        return out

    def _assistant(self, message: Message, model: ModelInfo) -> dict[str, Any] | None:
        text = message.text
        calls = [
            {
                "id": self._tool_id(call.id),
                "type": "function",
                "function": {"name": call.name, "arguments": compact(call.args)},
            }
            for call in message.tool_calls
        ]
        if not text.strip() and not calls:
            return None
        out: dict[str, Any] = {"role": "assistant", "content": text if text.strip() else None}
        if calls:
            out["tool_calls"] = calls
        thoughts = [b for b in message.content if isinstance(b, Thinking)]
        thought = "".join(b.text for b in thoughts)
        name = next((b.signature for b in thoughts if b.signature in REASONING_FIELDS), None)
        if name and thought:
            out[name] = thought
        elif self._switch("requires_reasoning_content") and model.thinking:
            out["reasoning_content"] = ""
        elif self._switch("thinking_in_content") and thought:
            thinking = {"type": "thinking", "thinking": [_part(Text(thought))]}
            out["content"] = [thinking, *([_part(Text(text))] if text.strip() else [])]
        details = [item for b in thoughts if b.data for item in json.loads(b.data)]
        if details:
            out["reasoning_details"] = details
        return out

    def _tool_id(self, id: str) -> str:
        if self._switch("tool_id") == "alnum9":
            return id if re.fullmatch(r"[A-Za-z0-9]{9}", id) else digest(id)[:9]
        return id if len(id) <= 40 else wire_id(id, 40)

    def read(self, events: Iterator[dict[str, Any]], reply: Reply) -> Iterator[Delta]:
        calls: dict[Any, Part] = {}  # by index and by id
        details: list[tuple[dict[str, Any], str | None, list[str]]] = []
        tags = _ThinkTags() if self._switch("think_tags") else None
        refused = False
        for event in events:
            reply.id = reply.id or event.get("id")
            choice = (event.get("choices") or [{}])[0]
            counts = _usage(event.get("usage") or choice.get("usage"), "prompt_tokens", "completion_tokens")
            reply.counts = counts or reply.counts
            delta = choice.get("delta") or {}
            if name := next((name for name in REASONING_FIELDS if delta.get(name)), None):
                part = reply.going("thinking")
                part.signature = name  # it goes back in the same field
                yield from reply.add(part, delta[name])
            items = delta.get("reasoning_details") or []
            for item in _rows(items if isinstance(items, list) else [items]):
                _merge(details, item)
            for kind, text in _pieces(delta.get("content")):
                for of, piece in tags.split(text or "") if tags and kind == "text" else [(kind, text)]:
                    if piece:
                        yield from reply.add(reply.going(of), piece)
            if refusal := delta.get("refusal"):
                yield from reply.add(reply.going("text"), refusal)
                refused = True
            for call in delta.get("tool_calls") or []:
                yield from self._call(call, calls, reply)
            reply.stop = choice.get("finish_reason") or reply.stop
            if reply.stop and counts:  # nothing comes after them, and some servers keep the connection open
                break
        if tags:
            for of, piece in tags.split("", end=True):
                if piece:
                    yield from reply.add(reply.going(of), piece)
        if details:
            thinking = next((p for p in reply.parts.values() if p.kind == "thinking"), None) or reply.open("thinking")
            thinking.data = compact([{**item, key: "".join(texts)} if key else item for item, key, texts in details])
        if reply.stop is None and not self._switch("supports_finish_reason", True):
            reply.stop = "stop"
        if finish := reply.stop:
            reply.stop = reply.ended(finish, FINISH)
            if reply.stop in ("refusal", "error"):
                reply.note = f"The provider stopped the reply: {finish}."
            if reply.stop == "error":
                raise ProviderError(str(reply.note))
        if refused:
            reply.stop = "refusal"

    def _call(self, call: dict[str, Any], calls: dict[Any, Part], reply: Reply) -> Iterator[Delta]:
        """One fragment of a tool call."""
        function = call.get("function") or {}
        id, index, name, args = call.get("id"), call.get("index"), function.get("name"), function.get("arguments")
        part = calls.get(index) if index is not None else None
        if part and id and name and part.id not in ("", id):  # a server that numbers every call 0
            part = None
        part = part or calls.get(id or None)
        if part is None and index is None and not id and not name:
            part = next((p for p in reversed(reply.parts.values()) if p.kind == "tool"), None)
        part = part or reply.open("tool")
        part.id, part.name = part.id or id or "", part.name or name or ""
        for key in (index, id):
            if key is not None and key != "":
                calls[key] = part
        yield from reply.add(part, args if args is None or isinstance(args, str) else compact(args))

    def models(self) -> list[ModelInfo]:
        """The models a local server has, asked again after 30 seconds; for others, those pyptr knows.

        Raises:
            ProviderError: The local server does not answer.
        """
        if not self.record.local:
            return super().models()
        base = self.record.base_url or ""
        asked, found = _listings.get((self.name, base), (0.0, []))
        if not found or time.monotonic() - asked > LISTING_SECONDS:
            form = self._switch("listing")
            found = getattr(self, f"_{form}")(base.removesuffix("/v1")) if form else self._listed(base)
            _listings[self.name, base] = time.monotonic(), found
        return [replace(model) for model in found]

    def _ask(self, method: str, url: str, json: Any = None) -> dict[str, Any]:
        headers = {**self.record.extra.get("headers", {}), **self.auth()}
        response = send(method, url, headers=headers, json=json, timeout=5)
        try:
            reply = response.json()
        except (ValueError, RecursionError):
            reply = None
        if not isinstance(reply, dict):
            raise ProviderError(f"{url} did not answer with a JSON object. Is it {self.record.label}?", status=200)
        return reply

    def _listed(self, base: str) -> list[ModelInfo]:
        """An OpenAI-style listing."""
        found = []
        for row in _rows(self._ask("GET", f"{base}/models").get("data")):
            meta = _dict(row.get("meta"))
            sizes = [*map(row.get, CONTEXT_FIELDS), meta.get("n_ctx"), meta.get("n_ctx_train")]
            takes = _dict(row.get("architecture")).get("input_modalities") or ()
            if isinstance(row.get("id"), str):
                found.append(self._local(row["id"], context_window=size_of(*sizes), images="image" in takes))
        return found

    def _lmstudio(self, root: str) -> list[ModelInfo]:
        """LM Studio's own listing, which says what each model can do; an old version has only the other one."""
        rows = None
        try:
            rows = self._ask("GET", f"{root}/api/v1/models").get("models")
        except ProviderError as error:
            if error.status is None:
                raise
        if rows is None:
            return self._listed(f"{root}/v1")
        found = []
        for row in _rows(rows):
            if row.get("type") != "llm" or not isinstance(row.get("key"), str):
                continue
            caps = _dict(row.get("capabilities"))
            sizes = [_dict(one.get("config")).get("context_length") for one in _rows(row.get("loaded_instances"))]
            known = {
                "context_window": size_of(*sizes) or size_of(row.get("max_context_length")),
                "images": caps.get("vision") is True,
                "tools": caps.get("trained_for_tool_use") is not False,
                "thinking": bool(caps.get("reasoning")),
            }
            found.append(self._local(row["key"], **known))
        return found

    def _ollama(self, root: str) -> list[ModelInfo]:
        """Ollama's own listing, which says what each model can do."""
        found = []
        for tag in _rows(self._ask("GET", f"{root}/api/tags").get("models")):
            id = tag.get("name") or tag.get("model")
            if not isinstance(id, str):
                continue
            try:
                shown = self._ask("POST", f"{root}/api/show", {"model": id})
            except ProviderError as error:  # one model it cannot describe must not hide the others
                if error.status is None:
                    raise
                shown = {}
            known: dict[str, Any] = {}
            if caps := shown.get("capabilities"):
                if not {"completion", "decision"} & set(caps):  # it only embeds
                    continue
                decision = "decision" in caps
                known = {
                    "kind": "decision" if decision else "chat",
                    "tools": "tools" in caps and not decision,
                    "thinking": "thinking" in caps and not decision,
                    "images": "vision" in caps,
                }
            trained = [n for key, n in _dict(shown.get("model_info")).items() if key.endswith(".context_length")]
            set_to = re.search(r"^\s*num_ctx\s+(\d+)", str(shown.get("parameters") or ""), re.M)
            window = size_of(int(set_to[1]) if set_to else None, *trained)
            away = any(row.get(key) for row in (tag, shown) for key in ("remote_host", "remote_model"))
            if away or re.search(r"[:-]cloud$", id):
                known |= {"local": False, "price_in": None, "price_out": None}
            found.append(self._local(id, context_window=window, **known))
        return found

    def _local(self, id: str, **known: Any) -> ModelInfo:
        return ModelInfo(self.name, id, id, **{"local": True, "price_in": 0.0, "price_out": 0.0, **known})


def size_of(*candidates: Any) -> int | None:
    """The context window: the smallest of the sizes a server gives."""
    return min((n for n in candidates if type(n) is int and n > 0), default=None)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _part(block: Block) -> dict[str, Any]:
    if isinstance(block, Image):
        return {"type": "image_url", "image_url": {"url": data_url(block)}}
    return {"type": "text", "text": getattr(block, "text", "")}


def _user(message: Message) -> dict[str, Any] | None:
    """A user message: one string when it is all text, which every server and template takes."""
    if any(isinstance(b, Image) for b in message.content):
        return {"role": "user", "content": list(map(_part, message.content))}
    text = "\n\n".join(b.text for b in message.content if isinstance(b, Text))
    return {"role": "user", "content": text} if text else None


def _cached(message: dict[str, Any]) -> None:
    """Ask for the prompt to be cached up to the end of this message."""
    if isinstance(message["content"], str):
        message["content"] = [_part(Text(message["content"]))]
    texts = [part for part in message["content"] if part["type"] == "text"]
    if texts:
        texts[-1]["cache_control"] = {"type": "ephemeral"}


def _pieces(content: Any) -> Iterator[tuple[Kind, Any]]:
    """The texts of a content field: a string, or a list of typed parts."""
    if isinstance(content, str):
        yield "text", content
    for part in _rows(content):
        if part.get("type") == "thinking":
            thinking = part.get("thinking")
            texts = [thinking] if isinstance(thinking, str) else [p.get("text") or "" for p in _rows(thinking)]
            yield "thinking", "".join(texts)
        else:
            yield "text", part.get("text")


def _merge(details: list[tuple[dict[str, Any], str | None, list[str]]], item: dict[str, Any]) -> None:
    """Collect OpenRouter's `reasoning_details`: fragments of one text join, other items stay as they came."""
    key = {"reasoning.text": "text", "reasoning.summary": "summary"}.get(item.get("type", ""))
    text = item.get(key) or "" if key else ""
    if key and details:
        last, _, texts = details[-1]
        ids = {last.get("id"), item.get("id")} - {None, ""}
        if all(last.get(name) == item.get(name) for name in ("type", "index")) and len(ids) < 2:
            last.update({name: value for name, value in item.items() if value is not None})
            texts.append(text)
            return
    details.append((dict(item), key, [text]))


class _ThinkTags:
    """Separates the `<think>...</think>` a reply starts with, however the stream cuts the tags."""

    def __init__(self) -> None:
        self.tag: str | None = "<think>"  # the one to look for next
        self.held = ""

    def split(self, text: str, *, end: bool = False) -> Iterator[tuple[Kind, str]]:
        text = self.held + text
        self.held = ""
        if self.tag == "<think>":
            start = text.lstrip()
            if self.tag.startswith(start) and not end:
                self.held = text
                return
            self.tag = "</think>" if start.startswith("<think>") else None
            text = start.removeprefix("<think>") if self.tag else text
        if self.tag:
            thought, closed, rest = text.partition(self.tag)
            if not closed and not end:  # it may end in the first letters of the tag
                keep = next((n for n in range(len(self.tag) - 1, 0, -1) if thought.endswith(self.tag[:n])), 0)
                thought, self.held = thought[: len(thought) - keep], thought[len(thought) - keep :]
            yield "thinking", thought
            if closed:
                self.tag = None
            text = rest
        yield "text", text
