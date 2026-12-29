"""Hot paths of settings, the prompt, compaction and redaction: uv run python dev/bench/O4.py [name ...]"""

import os
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from pyptr import _compact, _config, _loop, _prompt, _redact, _session, fake
from pyptr._types import Message, Text, ToolCall, Usage


def measure(name, fn, *, times=1, repeats=7, before=lambda: None, size=None):
    """Print the least wall and CPU time of a call: µs, or MB/s when it goes through `size` characters."""
    if sys.argv[1:] and not any(part in name for part in sys.argv[1:]):
        return
    best = [float("inf")] * 2
    for _ in range(repeats):
        before()
        wall, cpu = time.perf_counter(), time.process_time()
        for _ in range(times):
            fn()
        best = list(map(min, best, (time.perf_counter() - wall, time.process_time() - cpu)))
    wall, cpu = (size / 1e6 / x if size else x / times * 1e6 for x in best)
    print(f"{name:<48}{wall:>12,.1f}{cpu:>12,.1f}  {'MB/s' if size else 'µs'}")


def conversation(messages):
    for n in range(messages // 4):
        yield Message("user", [Text(f"Question {n}: " + "how do the groups differ? " * 5)], meta={"kind": "prompt"})
        call = ToolCall(f"c{n}", "python", {"code": f"x{n} = df.groupby('g').mean()\nx{n}.head()"})
        yield Message("assistant", [Text("I look at the means."), call], stop_reason="tool_use")
        yield Message("tool", [Text("group  mean\n" + "a  1.25\n" * 40)], tool_call_id=f"c{n}", tool_name="python")
        yield Message("assistant", [Text("The groups differ. " * 10)], stop_reason="stop", usage=Usage(n * 300, 60))


def shrink(run, messages):
    run.session.messages[:] = messages
    run.session.state["prompt"].pop("compacted", None)


print(f"{'':<48}{'wall':>12}{'CPU':>12}")
start = "import time; t = time.perf_counter(); import pyptr._setup; print((time.perf_counter() - t) * 1e6)"
took = min(float(subprocess.run([sys.executable, "-c", start], capture_output=True).stdout) for _ in range(7))
print(f"{'import _setup, with all of this lane':<48}{took:>12,.1f}{'':>12}  µs")

folder = tempfile.TemporaryDirectory()
root = Path(os.path.realpath(folder.name), "project")
os.environ["PYPTR_HOME"] = f"{folder.name}/home"
(root / ".git").mkdir(parents=True)
os.chdir(root)
_config.config(scope="user", undo={"turns": 9})
for project in ("plain", "trusted"):
    if project == "trusted":
        (root / ".pyptr/plugins").mkdir(parents=True)
        for n in range(29):
            (root / f".pyptr/plugins/p{n}.py").write_text(f"# {n}\n" * 500)
        (root / ".pyptr/settings.json").write_text('{"max_turns": 7}')
        _config.trust()
    time.sleep(2.1)  # a file that has just changed is read each time
    forget = _config._parse_settings.cache_clear
    measure(f"get, cold, {project}", lambda: _config.get("max_turns"), before=forget, repeats=50)
    measure(f"get, warm, {project}", lambda: _config.get("max_turns"), times=300)
    measure(f"get, not set by the project, {project}", lambda: _config.get("mode"), times=300)
    measure(f"config(), {project}", _config.config, times=20)

ns = {f"x{n}": [list(range(n)), {"a": n}, "text" * n, n * 1.5][n % 4] for n in range(200)}
session = _session.new_session(ns=ns, model=fake("## Goal\nKnow the groups."), record=False)
run = _loop.Run(session)
measure("system prompt", lambda: _prompt.system_prompt(session), before=lambda: session.state.pop("prompt", None))
measure("first and turn blocks, 200 objects", lambda: [_prompt.first_blocks(run), _prompt.turn_blocks(run)], times=5)
messages = list(conversation(2000))
_prompt.system_prompt(session)
measure("request, 2000 messages", lambda: _prompt.request(run), before=lambda: shrink(run, messages), times=20)
measure("due, 2000 messages", lambda: _compact.due(run), before=lambda: shrink(run, messages), times=20)
measure("compact, 2000 messages", lambda: _compact.compact(run), before=lambda: shrink(run, messages))
rows = ["2026-01-02 INFO step %d loss=%.4f acc=%.3f", "https://example.org/data/%d?x=%.2f&y=%.2f", "row %d  %.3f  %.3f",
        "    value = frame.loc[%d, 'KEYWORD'] * %.3f + %.3f", 'File "/usr/lib/python3/site.py", line %d, in f%.1f %.1f']  # fmt: skip
make = random.Random(4)
text = "\n".join(make.choice(rows) % (n, make.random(), make.random()) for n in range(230_000))[:10_000_000]
for known in (0, 50):
    for n in range(known):
        _redact.register_secret(f"SECRET_{n}", "".join(make.choices("abcdefghijkmnpqrstuvwxyzABCDEFGH23456789", k=40)))
    for what, given in (("10 MB", text), ("sequences and genes", ("ACGTNACGTTAG" * 5 + "\nTP53 HBB  NA\n") * 20_000)):
        measure(f"redact {what}, {known} secrets", lambda: _redact.redact(given), size=len(given), repeats=4)  # noqa: B023
    measure(f"redact 100 characters, {known} secrets", lambda: _redact.redact(text[:100]), times=300)
    stream = _redact.Redactor()
    measure(f"Redactor, 100 characters, {known} secrets", lambda: stream.feed(text[:100]), times=300)  # noqa: B023
