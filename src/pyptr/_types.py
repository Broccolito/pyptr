"""Records shared by every part of pyptr. Plain data; no behavior beyond JSON conversion."""

from __future__ import annotations

import base64
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import MISSING, dataclass, field, fields
from typing import Any, Literal, Protocol

# ---------------------------------------------------------------- content


@dataclass(slots=True)
class Text:
    """A piece of text in a message or a tool result.

    Attributes:
        text: The text.
    """

    text: str


@dataclass(slots=True)
class Image:
    """A picture in a message or a tool result.

    Attributes:
        data: The bytes of the image file.
        media_type: The kind of file, such as "image/png".
    """

    data: bytes = field(repr=False)
    media_type: str = "image/png"


@dataclass(slots=True)
class Thinking:
    """Model reasoning. `signature` and `data` are opaque values the same provider needs back."""

    text: str = ""
    signature: str | None = None
    data: str | None = None


@dataclass(slots=True)
class ToolCall:
    """A call of a tool, as the model asked for it.

    Attributes:
        id: The id of the call, which the message with its result repeats.
        name: The name of the tool.
        args: The arguments by name.
        error: What was wrong when the model's arguments were not valid JSON, or None.
    """

    id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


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
        """The sum of the known counts, or None when none is known."""
        parts = (self.input, self.output, self.cache_read, self.cache_write)
        return None if all(p is None for p in parts) else sum(p or 0 for p in parts)


@dataclass(slots=True)
class Message:
    """One message of a conversation: of the user, of the model, or the result of a tool.

    Attributes:
        role: user, assistant (the model) or tool.
        content: The pieces of the message, in order: `Text`, `Image`, `Thinking` and `ToolCall`.
        provider: The provider that gave an assistant message.
        model: The model that gave an assistant message.
        stop_reason: Why an assistant message ended: stop, tool_use, length, refusal, error or aborted.
        usage: The tokens that an assistant message took, or None when unknown.
        error: What went wrong in an assistant message, or None.
        tool_call_id: The id of the call that a tool message answers.
        tool_name: The tool that a tool message comes from.
        is_error: Whether the tool failed.
        meta: More about the message. `kind` says where a user message comes from: prompt, steer, follow_up, context,
            operator, summary, extension or agent_report.
    """

    role: Role
    content: list[Block] = field(default_factory=list)
    provider: str | None = None
    model: str | None = None
    stop_reason: str | None = None
    usage: Usage | None = None
    error: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    is_error: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """The text pieces as one text."""
        return "".join(b.text for b in self.content if isinstance(b, Text))

    @property
    def tool_calls(self) -> list[ToolCall]:
        """The tool calls in the message, in order."""
        return [b for b in self.content if isinstance(b, ToolCall)]


_BLOCKS: dict[str, type] = {"text": Text, "image": Image, "thinking": Thinking, "tool_call": ToolCall}
_BLOCK_NAMES = {v: k for k, v in _BLOCKS.items()}


def to_json(obj: Any) -> Any:
    """Records to JSON-ready values. A field with a default is left out when it holds None, False, '' or an empty
    container."""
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
            empty = value is None or value is False or value == "" or value == [] or value == {}
            if empty and not (f.default is MISSING and f.default_factory is MISSING):
                continue
            out[f.name] = to_json(value)
        return out
    return obj


def build[T](cls: type[T], d: Mapping[str, Any]) -> T:
    """A record from the fields this version knows; a later one may have written more."""
    return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})  # type: ignore[attr-defined]


def block_from_json(d: dict[str, Any]) -> Block:
    d = dict(d)
    cls = _BLOCKS[d.pop("type")]
    if cls is Image:
        d["data"] = base64.b64decode(d["data"])
    return build(cls, d)


def message_from_json(d: dict[str, Any]) -> Message:
    d = dict(d)
    d["content"] = [block_from_json(b) for b in d.get("content", [])]
    if d.get("usage") is not None:
        d["usage"] = build(Usage, d["usage"])
    return build(Message, d)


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
        """The name that `model=` takes: "provider/id"."""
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

    def stream(self, request: Request) -> Iterator[Delta | Message]:
        """Send the request and yield the reply: its pieces, then the whole message."""

    def models(self) -> list[ModelInfo]:
        """The models that the provider offers."""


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
        """A result that is one text. The other arguments become its `details`."""
        return cls([Text(text)], is_error=is_error, details=details)

    @property
    def text(self) -> str:
        """The text pieces as one text."""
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
    """What a piece of code did.

    Attributes:
        status: ok, error, timeout, interrupt, blocked (refused by the permission check) or syntax (it did not parse).
        output: What it printed, warnings, the last value and the traceback, in order.
        outputs: The same as nbformat output dicts, in order.
        images: The figures and pictures it showed.
        value: The value of the last expression, or None.
        error: The exception that ended it, or None.
        n_done: How many statements were completed.
        n_total: How many statements the code has.
        elapsed: Seconds it took.
        changes: The names it added, rebound or removed, and the objects it changed in place.
    """

    status: Literal["ok", "error", "timeout", "interrupt", "blocked", "syntax"]
    output: str = ""
    outputs: list[dict[str, Any]] = field(default_factory=list)
    images: list[Image] = field(default_factory=list)
    value: Any = None
    error: BaseException | None = None
    n_done: int = 0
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
        if name == "data":  # copy and pickle make the event before its fields
            raise AttributeError(name)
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
    "decision",  # question, ref, kind (yes_no, choice or score), cached, inputs, missing, answers of a System 1 call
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
    """What the person answered to an `Approval`.

    Attributes:
        allow: Whether the action may run.
        scope: How long the answer holds: once, session, or always (saved as a rule).
        text: What the person said instead of a plain yes or no, or None.
    """

    allow: bool
    scope: Literal["once", "session", "always"] = "once"
    text: str | None = None


@dataclass(slots=True)
class Question:
    """A question of the model to the person.

    Attributes:
        question: The text.
        options: The answers to choose from. Empty: the person answers in their own words.
        multi: Whether more than one option may be chosen.
    """

    question: str
    options: list[str] = field(default_factory=list)
    multi: bool = False


class UI(Protocol):
    """A front end. `can_ask` is False when nobody can answer; then approve() and ask() are never called."""

    can_ask: bool

    def emit(self, event: Event) -> None:
        """Show an event, or ignore it."""

    def approve(self, request: Approval) -> Answer:
        """Ask the person whether an action may run."""

    def ask(self, questions: list[Question]) -> list[str]:
        """Ask the person, and give one answer for each question."""
