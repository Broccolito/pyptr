"""Cost of the model routes, offline: uv run python dev/bench/O6.py [repeats]. Prints the least of the repeats."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import time
import timeit
import zlib
from collections.abc import Callable
from functools import partial
from typing import Any

from pyptr import _config, _providers
from pyptr._providers import _catalog, _http
from pyptr._types import Message, Request, Text, ToolCall, ToolSpec

REPEATS = int(sys.argv[1]) if sys.argv[1:] else 5
EVENTS = 100_000
MODELS = {  # by the variable of its key
    "ANTHROPIC_API_KEY": "anthropic/claude-sonnet-5-5",
    "OPENAI_API_KEY": "openai/gpt-6.2-sol",
    "GROQ_API_KEY": "groq/some-model",
    "GEMINI_API_KEY": "google/gemini-3.8-flash",
    "AWS_BEARER_TOKEN_BEDROCK": "bedrock/us.anthropic.claude-sonnet-5-5",
}
PIECES: dict[str, dict[str, Any]] = {  # one streamed event of each wire format
    "anthropic": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": " word"}},
    "openai-responses": {"type": "response.output_text.delta", "output_index": 0, "item_id": "m", "delta": " word"},
    "openai-chat": {"id": "c", "choices": [{"index": 0, "delta": {"content": " word"}, "finish_reason": None}]},
    "google": {"candidates": [{"content": {"parts": [{"text": " word"}], "role": "model"}}], "responseId": "r"},
    "bedrock": {"contentBlockIndex": 0, "delta": {"text": " word"}},
}
OPENED: dict[str, dict[str, Any]] = {  # the event before the first piece
    "anthropic": {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
    "openai-responses": {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message"}},
}
FIND = "import sys, pyptr._providers as p; p.resolve('sonnet', ready=False); sys.exit('httpx2' in sys.modules)"


def row(what: str, fn: Callable[[], Any], per: int = 1, scale: float = 1e3, unit: str = "ms") -> None:
    clocks = time.perf_counter, time.process_time
    wall, cpu = (min(timeit.repeat(fn, timer=clock, number=1, repeat=REPEATS)) * scale / per for clock in clocks)
    print(f"{what:64}{wall:9.2f}{cpu:9.2f} {unit}")


def recorded(api: str) -> bytes:
    """A reply of EVENTS pieces of text."""
    body = json.dumps(PIECES[api]).encode()
    if api != "bedrock":
        first = json.dumps(OPENED.get(api, PIECES[api])).encode()
        return b"event: x\ndata: %s\n\n" % first + b"event: x\ndata: %s\n\n" % body * EVENTS
    head = b"\x0d:message-type\x07\x00\x05event\x0b:event-type\x07\x00\x11contentBlockDelta"
    frame = struct.pack(">II", 16 + len(head) + len(body), len(head))
    frame += struct.pack(">I", zlib.crc32(frame)) + head + body
    return (frame + struct.pack(">I", zlib.crc32(frame))) * EVENTS


def refuse(*args: Any, headers: Any, json: Any, **more: Any) -> Any:
    _http._prepare(headers, json)
    raise _http.ProviderError("The request is built.")


def route(ref: str) -> None:
    provider, model, _ = _providers.resolve(ref)
    request = Request(model, "You are Peter.", messages, [ToolSpec("python", "Run code.", {"type": "object"})])
    _http.stream_bytes = refuse
    row(f"{ref}: request of 1,001 messages", lambda: list(provider.stream(request)))
    data = recorded(_providers.record(provider.name).api)
    _http.stream_bytes = lambda *args, **more: (data[i : i + 4096] for i in range(0, len(data), 4096))
    row(f"{ref}: one of {EVENTS:,} events", lambda: list(provider.stream(request)), EVENTS, 1e6, "us")


print(f"{f'least of {REPEATS}':64}{'wall':>9}{'CPU':>9}")
row("new process: find a model, without httpx2", lambda: subprocess.run([sys.executable, "-c", FIND], check=True))
row("catalog, first use", _catalog._data.__wrapped__)
for ref in ("anthropic/claude-sonnet-5-5", "sonnet", "claude-sonnet-5-5", "groq/not-listed"):
    row(f"resolve({ref!r})", partial(_providers.resolve, ref, ready=False), 1, 1e6, "us")
messages = [Message("user", [Text("Fit the model.")])]
for i in range(500):
    call = ToolCall(f"toolu_{i}", "python", {"code": f"x{i} = frame.groupby('site').mean()\n" * 5})
    messages.append(Message("assistant", [Text("Next step."), call], "lab", "other", "tool_use"))
    messages.append(Message("tool", [Text("ok\n" * 200)], tool_call_id=call.id, tool_name="python"))
for variable, ref in MODELS.items():
    os.environ[variable] = f"key-for-the-bench-{ref}"
    with _config.override(max_attempts=1):  # a recording has no end
        route(ref)
