"""A scripted provider: tests, examples and documentation run with no key and no network."""

from __future__ import annotations

import copy
import json
import re
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import Any

from .._errors import ConfigError, ProviderError
from .._types import Block, Delta, Message, ModelInfo, Request, Text, Thinking, ToolCall, Usage
from ._http import failed

Reply = str | ToolCall | Mapping[str, Any] | Message | Sequence[Any] | Callable[..., Any]


def fake(script: Any = None, *, name: str = "fake", kind: str = "chat") -> Fake:
    """A provider that answers from a script instead of a model. Pass it as `model=`.

    Args:
        script: For `kind="chat"`, one reply or a list of replies: request 1 gets the first, and the last one
            repeats. A reply is a string (text), a dict `{"name": "python", "args": {"code": "1 + 1"}}` or a
            `ToolCall` (a tool call), a list of these (one reply with several blocks), a `Message` (sent as it
            is), or a function of the request that returns any of these. A function as the whole script answers
            every request.

            For `kind="decision"`, a function `(state, question)`, or one answer or a list of answers in the same
            way. The inputs of one call get the answers of a list in order, equal inputs one between them. An answer is the probability of yes, a dict or list of probabilities per choice or
            level, or the name of a choice. For a score, a level is its position from 0: `[[0.1, 0.2, 0.7]]` (the
            outer list holds the replies), `{"0": 0.1, "1": 0.2, "2": 0.7}` or `"2"`.
        name: The provider's name in references, sessions and usage.
        kind: `chat` or `decision`.

    Returns:
        The provider. `.requests` holds every request it received.

    Examples:
        >>> model = pyptr.fake([
        ...     {"name": "python", "args": {"code": "total = sum(xs)"}},
        ...     "The total is in `total`.",
        ... ])
        >>> peter("Add them up", xs, model=model)
        >>> peter("Is it about a dog?", text, model=pyptr.fake(0.94, kind="decision"))
    """
    if kind not in ("chat", "decision"):
        raise ConfigError(f'kind must be "chat" or "decision", not {kind!r}.')
    if script is None:
        script = "Done." if kind == "chat" else _even
    return Fake(list(script) if isinstance(script, list | tuple) else [script], name, kind)


class Fake:
    """What `fake()` returns."""

    def __init__(self, script: list[Reply], name: str, kind: str) -> None:
        if not script:
            raise ConfigError("The script of a fake model needs at least one reply.")
        self.name, self.kind, self.script = name, kind, script
        self.requests: list[Any] = []
        self._lock = threading.Lock()

    def models(self) -> list[ModelInfo]:
        chat = self.kind == "chat"
        return [
            ModelInfo(
                provider=self.name,
                id="scripted",
                name="Scripted model",
                kind="chat" if chat else "decision",
                context_window=200_000,
                max_output=8192,
                images=chat,
                thinking=chat,
                tools=chat,
                price_in=0.0,
                price_out=0.0,
                local=True,
            )
        ]

    def _next(self, request: Any) -> tuple[int, Any]:
        with self._lock:
            self.requests.append(request)
            n = len(self.requests)
        return n, self.script[min(n, len(self.script)) - 1]

    def stream(self, request: Request) -> Iterator[Delta | Message]:
        """Answer one request, in pieces as a real provider does."""
        # the caller goes on appending to its list of messages
        n, reply = self._next(replace(request, messages=list(request.messages)))
        if self.kind == "decision":
            yield failed(request, ProviderError(f"{self.name} is a decision model and cannot chat."))
            return
        message = self._message(reply(request) if callable(reply) else reply, request, n)
        sent: list[Block] = []
        for index, block in enumerate(message.content):
            kind, text = _streamed(block)
            at = 0
            for piece in re.findall(r"\s*\S+\s*|\s+", text):
                if request.cancel.is_set():
                    break
                yield Delta(kind, piece, index)
                at += len(piece)
            if request.cancel.is_set():
                if at and isinstance(block, Text | Thinking):
                    sent.append(replace(block, text=text[:at]))
                yield failed(request, ProviderError(""), sent, usage=message.usage)
                return
            sent.append(block)
        yield message

    def _message(self, reply: Any, request: Request, n: int) -> Message:
        if not isinstance(reply, Message):
            items = reply if isinstance(reply, list | tuple) else [reply]
            reply = Message("assistant", [_block(item) for item in items])
        content = copy.deepcopy(reply.content)  # a hook may change the arguments, and the reply may be sent again
        calls = [(i, b) for i, b in enumerate(content, 1) if isinstance(b, ToolCall)]
        for i, call in calls:
            call.id = call.id or f"call_{n}_{i}"
        prompt = [request.system, *(_streamed(b)[1] for m in request.messages for b in m.content)]
        return replace(
            reply,
            content=content,
            provider=self.name,
            model=request.model.id,
            stop_reason=reply.stop_reason or ("tool_use" if calls else "stop"),
            usage=reply.usage
            or Usage(
                input=_tokens(prompt),
                output=_tokens(_streamed(b)[1] for b in content),
                cache_read=0,
                cache_write=0,
                cost=0.0,
                provider=self.name,
                model=request.model.id,
                request_id=f"{self.name}-{n}",
            ),
        )

    def decide(self, state: dict[str, Any], question: dict[str, Any]) -> dict[str, Any]:
        """Answer one System 1 question as the reply body of a System 1 server."""
        n, reply = self._next({"state": state, "question": question})
        answer = reply(state, question) if callable(reply) else reply
        try:
            wire = _wire(answer, question)
        except (TypeError, ValueError):
            kind = question.get("type", "noul").replace("noul", "yes or no")
            raise ConfigError(f"The script answered {answer!r}, which does not fit a {kind} question.") from None
        return {
            "model": "scripted",
            "id": f"{self.name}-{n}",
            "answers": {"answer": wire},
            "usage": {"input_tokens": _tokens([json.dumps([state, question], default=str)]), "output_tokens": 1},
        }


def _wire(answer: Any, question: dict[str, Any]) -> dict[str, Any]:
    kind = question.get("type", "noul")
    if kind == "noul":
        return {"type": kind, "noul": float(answer)}
    criteria = question["criteria"]
    names = list(criteria) if kind == "choice" else [str(i) for i in range(len(criteria))]
    if isinstance(answer, str):
        if answer not in names:
            raise ValueError(answer)
        answer = {name: float(name == answer) for name in names}
    elif not isinstance(answer, Mapping):
        answer = dict(zip(names, answer, strict=True))
    chances = {str(name): float(p) for name, p in answer.items()}
    if kind == "choice":
        return {"type": kind, "choice": max(chances, key=chances.__getitem__), "probabilities": chances}
    return {"type": kind, "score": sum(int(name) * p for name, p in chances.items()), "probabilities": chances}


def _even(state: Any, question: dict[str, Any]) -> Any:
    n = len(question.get("criteria") or ())
    return 0.5 if question.get("type", "noul") == "noul" else [1 / n] * n


def _block(item: Any) -> Block:
    if isinstance(item, str):
        return Text(item)
    if isinstance(item, Mapping):
        return ToolCall(id=item.get("id", ""), name=item["name"], args=dict(item.get("args", {})))
    if isinstance(item, Text | Thinking | ToolCall):
        return item
    raise ConfigError(f"A scripted reply cannot hold a {type(item).__name__}.")


def _streamed(block: Block) -> tuple[Any, str]:
    if isinstance(block, ToolCall):
        return "tool", json.dumps(block.args, ensure_ascii=False, default=str)
    if isinstance(block, Thinking):
        return "thinking", block.text
    return "text", block.text if isinstance(block, Text) else ""


def _tokens(texts: Any) -> int:
    return sum(len(text) for text in texts) // 4 + 1
