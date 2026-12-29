"""Time the command-line providers and System 1, offline: uv run python dev/bench/O7.py [repeats]. Prints the least."""

import json
import os
import sys
import tempfile
import time
from collections import deque
from contextlib import suppress
from pathlib import Path

home = tempfile.TemporaryDirectory()
# no project: answers stay in memory
os.environ |= {"PYPTR_HOME": home.name, "PYPTR_PROJECT_ROOT": os.sep, "TYPESAFE_API_KEY": "ts-bench-0123456789"}

from pyptr import _config, _providers, _system1, _types  # noqa: E402
from pyptr._providers.fake import fake  # noqa: E402

NONE = dict.fromkeys(("choices", "levels", "threshold", "min_confidence", "uncertain", "returns", "session"))


def measure(what, run, before=lambda: None):
    times = []
    for _ in range(int(sys.argv[1]) if sys.argv[1:] else 3):
        before()
        start = time.perf_counter(), time.process_time()
        with suppress(ZeroDivisionError):  # how the slow server ends its call
            run()
        times.append((time.perf_counter() - start[0], time.process_time() - start[1]))
    wall, cpu = map(min, zip(*times, strict=True))
    print(f"{what:<58}{wall:>8.2f} s wall{cpu:>8.2f} s CPU", flush=True)


def turn(command, provider, lines):  # that the program wrote to a file
    Path(home.name, command).write_text("".join(json.dumps(line) + "\n" for line in lines))
    _config.config(cli_path={command: ["/bin/sh", "-c", f"cat {home.name}/{command}; cat > /dev/null"]})
    route, model, _ = _providers.resolve(provider)
    request = _types.Request(model, "", [_types.Message("user", [_types.Text("go")])])
    request.options = {"call_tool": lambda call: _types.ToolResult.of("ok"), "notice": lambda text: None}
    measure(f"{provider}: a turn of {len(lines):,} lines", lambda: deque(route.stream(request), 1)[0].error and exit(1))


text = {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}}
delta = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "x" * 20}}
lines = [{"type": "system", "subtype": "init", "session_id": "s"}]
for id in map(str, range(300)):  # messages with a text and a call, which then runs
    call = {"type": "tool_use", "id": id, "name": "mcp__pyptr__python", "input": {"code": "x = 1"}}
    use = {"type": "content_block_start", "index": 1, "content_block": call}
    ends = {"type": "content_block_stop", "index": 1}, {"type": "message_stop"}
    events = {"type": "message_start", "message": {}}, text, *[delta] * 100, use, *ends
    lines += [{"type": "stream_event", "event": event} for event in events]
    params = {"name": "python", "arguments": {"code": "x = 1"}, "_meta": {"claudecode/toolUseId": id}}
    asked = {"subtype": "mcp_message", "message": {"id": id, "method": "tools/call", "params": params}}
    lines += [{"type": "control_request", "request_id": id, "request": asked}]
turn("claude", "claude-code", [*lines, {"type": "result", "subtype": "success", "result": "done"}])
items = [{"type": kind, "text": "x" * 20} for kind in ("reasoning", "agent_message")] * 10_000
lines = [{"type": "thread.started", "thread_id": "t"}, *({"type": "item.completed", "item": item} for item in items)]
turn("codex", "codex", [*lines, {"type": "turn.completed"}])


def ask(data, answer=None):
    _system1.decide("Is it?", (data,), {}, model=fake(answer, kind="decision") if answer else "jev", **NONE)


def slow(state, question):
    time.sleep(0.2)
    return 1 / 0 if state["input"] == "text 600" else 0.9


texts = [f"text {i}" for i in range(100_000)]
_config.config(s1_max_elements=len(texts))
_config.set_consent("typesafe")
_system1.SystemOne.decide = lambda self, state, question, **more: {"answers": {"answer": {"type": "noul", "noul": 0.9}}}
measure("System 1, 100,000 texts, 1,000 different: fake provider", lambda: ask(texts[:1000] * 100, 0.9))
measure("System 1, 100,000 texts: fake provider", lambda: ask(texts, 0.9))
measure("System 1, 100,000 texts: 15 s of waiting for a slow server", lambda: ask(texts, slow))
measure("System 1, 100,000 texts: cold cache in memory", lambda: ask(texts), _system1.cache.clear)
measure("System 1, 100,000 texts: warm cache in memory", lambda: ask(texts))
assert "pandas" not in sys.modules
import pandas  # noqa: E402

measure("System 1, a Series of 100,000 texts: warm cache in memory", lambda: ask(pandas.Series(texts)))
measure(
    "System 1, a table of 100,000 rows: cold cache in memory",
    lambda: ask(pandas.DataFrame({"text": texts})),
    _system1.cache.clear,
)
os.environ["PYPTR_PROJECT_ROOT"] = home.name  # now it is a project: one file per answer
measure("System 1, 5,000 texts: cold cache in files", lambda: ask(texts[:5000]), _system1.cache.clear)
measure("System 1, 5,000 texts: warm cache in files", lambda: ask(texts[:5000]))
