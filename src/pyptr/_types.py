"""Records shared by every part of pyptr. Plain data; no behaviour beyond JSON conversion."""

from __future__ import annotations

import base64
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, fields
from typing import Any, Literal, Protocol

# ---------------------------------------------------------------- content


@dataclass(slots=True)
class Text:
    text: str


@dataclass(slots=True)
class Image:
    data: bytes
    media_type: str = "image/png"


@dataclass(slots=True)
class Thinking:
    """Model reasoning. `signature` and `data` are opaque values the same provider needs back."""

    text: str = ""
    signature: str | None = None
    data: str | None = None


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    error: str | None = None  # set when the model's arguments were not valid JSON


Block = Text | Image | Thinking | ToolCall
Role = Literal["user", "assistant", "tool"]


@dataclass(slots=True)
class Usage:
    """Token counts of one model request. None means unknown, never zero."""

    input: int | None = None
    output: int | None = None
    cache_read: int | None = None
    cache_write: int | None = None
    cost: float | None = None
    provider: str = ""
    model: str = ""
    request_id: str | None = None

    @property
    def total(self) -> int | None:
        parts = (self.input, self.output, self.cache_read, self.cache_write)
        return None if all(p is None for p in parts) else sum(p or 0 for p in parts)


@dataclass(slots=True)
class Message:
    role: Role
    content: list[Block] = field(default_factory=list)
    # assistant messages
    provider: str | None = None
    model: str | None = None
    stop_reason: str | None = None  # stop | tool_use | length | refusal | error | aborted
    usage: Usage | None = None
    error: str | None = None
    # tool messages
    tool_call_id: str | None = None
    tool_name: str | None = None
    is_error: bool = False
    # kind: prompt | steer | follow_up | context | operator | summary | extension | agent_report
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return "".join(b.text for b in self.content if isinstance(b, Text))

    @property
    def tool_calls(self) -> list[ToolCall]:
        return [b for b in self.content if isinstance(b, ToolCall)]


_BLOCKS: dict[str, type] = {"text": Text, "image": Image, "thinking": Thinking, "tool_call": ToolCall}
_BLOCK_NAMES = {v: k for k, v in _BLOCKS.items()}


def to_json(obj: Any) -> Any:
    """Records to JSON-ready values. Fields that hold None, False, '' or an empty container are left out."""
    if isinstance(obj, bytes):
        return base64.b64encode(obj).decode("ascii")
    if isinstance(obj, list | tuple):
        return [to_json(x) for x in obj]
    if isinstance(obj, dict):
        return {k: to_json(v) for k, v in obj.items()}
    if hasattr(obj, "__dataclass_fields__"):
        out: dict[str, Any] = {}
        if type(obj) in _BLOCK_NAMES:
            out["type"] = _BLOCK_NAMES[type(obj)]
        for f in fields(obj):
            value = getattr(obj, f.name)
            if value is None or value is False or value == "" or value == [] or value == {}:
                continue
            out[f.name] = to_json(value)
        return out
    return obj


def block_from_json(d: dict[str, Any]) -> Block:
    d = dict(d)
    cls = _BLOCKS[d.pop("type")]
    if cls is Image:
        d["data"] = base64.b64decode(d["data"])
    return cls(**d)


def message_from_json(d: dict[str, Any]) -> Message:
    d = dict(d)
    d["content"] = [block_from_json(b) for b in d.get("content", [])]
    if d.get("usage") is not None:
        d["usage"] = Usage(**d["usage"])
    return Message(**d)


# ---------------------------------------------------------------- models and providers


@dataclass(slots=True)
class ToolSpec:
    """A tool as the model sees it."""

    name: str
    description: str
    schema: dict[str, Any]


@dataclass(slots=True)
class ModelInfo:
    """One model of one provider. Unknown limits and prices are None."""

    provider: str
    id: str
    name: str = ""
    kind: Literal["chat", "decision"] = "chat"
    context_window: int | None = None
    max_output: int | None = None
    images: bool = False
    thinking: bool = False
    tools: bool = True
    price_in: float | None = None  # USD per million tokens
    price_out: float | None = None
    price_cache_read: float | None = None
    price_cache_write: float | None = None
    local: bool = False

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.id}"


@dataclass(slots=True)
class Request:
    """One model request. `messages` is append-only between requests so provider caches stay warm."""

    model: ModelInfo
    system: str
    messages: list[Message]
    tools: list[ToolSpec] = field(default_factory=list)
    thinking: str | None = None  # off | low | medium | high | max; None is the provider default
    max_tokens: int | None = None
    schema: dict[str, Any] | None = None  # JSON Schema the final answer must match
    cancel: threading.Event = field(default_factory=threading.Event)
    session_id: str = ""
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Delta:
    """A streamed piece of the reply."""

    kind: Literal["text", "thinking", "tool"]
    text: str
    index: int = 0


class Provider(Protocol):
    """A model route. `stream` yields Delta items, then exactly one assistant Message, and never raises
    for a model-side failure: it yields a Message with stop_reason 'error' and `error` set."""

    name: str

    def stream(self, request: Request) -> Iterator[Delta | Message]: ...

    def models(self) -> list[ModelInfo]: ...


# ---------------------------------------------------------------- tools


@dataclass(slots=True)
class ToolResult:
    """What a tool gives back. `content` goes to the model; `value` stays in Python."""

    content: list[Text | Image] = field(default_factory=list)
    is_error: bool = False
    value: Any = None
    details: dict[str, Any] = field(default_factory=dict)
    terminate: bool = False

    @classmethod
    def of(cls, text: str, *, is_error: bool = False, **details: Any) -> ToolResult:
        return cls([Text(text)], is_error=is_error, details=details)

    @property
    def text(self) -> str:
        return "".join(b.text for b in self.content if isinstance(b, Text))


@dataclass(slots=True)
class Tool:
    """A registered tool. `fn(ctx, **args)` returns a ToolResult, a str, or any value (shown with repr)."""

    name: str
    description: str
    schema: dict[str, Any]
    fn: Callable[..., Any]
    model_facing: bool = True  # False: only a `peter.<name>()` member
    readonly: bool = False
    source: str = "builtin"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(self.name, self.description, self.schema)


# ---------------------------------------------------------------- evaluation


@dataclass(slots=True)
class Changes:
    """Names the code added, rebound or removed, and objects it changed in place."""

    added: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.added or self.modified or self.removed)


@dataclass(slots=True)
class EvalResult:
    status: Literal["ok", "error", "timeout", "interrupt", "blocked", "syntax"]
    output: str = ""  # stdout, stderr, warnings, the last value and the traceback, in order
    outputs: list[dict[str, Any]] = field(default_factory=list)  # the same as nbformat output dicts, in order
    images: list[Image] = field(default_factory=list)
    value: Any = None  # the last expression's value, or None
    error: BaseException | None = None
    n_done: int = 0  # statements completed
    n_total: int = 0
    elapsed: float = 0.0
    changes: Changes = field(default_factory=Changes)


# ---------------------------------------------------------------- events and approvals


@dataclass(slots=True)
class Event:
    """Something that happened in a session. `type` names are public (hooks, `peter.stream()`)."""

    type: str
    session: str = ""
    turn: int = 0
    data: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def __getattr__(self, name: str) -> Any:
        try:
            return self.data[name]
        except KeyError:
            raise AttributeError(name) from None


EVENTS = (
    "session_start",  # reason: new | resume | fork | child | replay
    "run_start",
    "input",  # text, kind: prompt | steer | follow_up | extension: before the model gets it; a hook may change or block it
    "turn_start",
    "request",  # provider, model, tokens_est
    "text",  # delta
    "thinking",  # delta
    "message",  # message: the finished assistant Message
    "usage",  # usage: Usage
    "retry",  # attempt, delay, reason
    "tool_start",  # id, name, args, preview
    "permission_request",  # tool, summary, reason, detail, level, rule; a hook may answer it
    "tool_output",  # id, text (streamed while the tool runs)
    "tool_end",  # id, name, result: ToolResult, elapsed, refused
    "turn_end",
    "decision",  # question, ref, kind, cached, inputs, missing, answers of a System 1 call
    "queue",  # op: add | take | drop, kind: steer | follow_up, text
    "notice",  # text, level: info | warn
    "compact",  # tokens_before, tokens_after, summary
    "budget",  # kind, limit, used
    "run_end",  # status, reason
)


@dataclass(slots=True)
class Approval:
    """A question to the person before an action runs."""

    tool: str
    summary: str  # one line: what will happen
    reason: str  # why it needs a person
    detail: str = ""  # code or diff to show
    level: int = 2  # 0 read .. 4 critical
    rule: str | None = None  # the rule "always" would save


@dataclass(slots=True)
class Answer:
    allow: bool
    scope: Literal["once", "session", "always"] = "once"
    text: str | None = None  # what the person said instead


@dataclass(slots=True)
class Question:
    question: str
    options: list[str] = field(default_factory=list)
    multi: bool = False


class UI(Protocol):
    """A front end. `can_ask` is False when nobody can answer; then approve() and ask() are never called."""

    can_ask: bool

    def emit(self, event: Event) -> None: ...

    def approve(self, request: Approval) -> Answer: ...

    def ask(self, questions: list[Question]) -> list[str]: ...
