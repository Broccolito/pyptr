"""The cost of the evaluator, the descriptions and the workspace view: uv run python dev/bench/O1.py

Each number is the least of several runs, as wall and CPU time.
"""

import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

import numpy as np
import pandas as pd

from pyptr import _config, _text
from pyptr._describe import describe, nbytes
from pyptr._evaluate import evaluate, result_text
from pyptr._workspace import diff, environment_block, snapshot, workspace_block


def least(fn: Callable[[], Any], repeats: int = 30, loops: int = 1) -> tuple[float, float]:
    """The least wall and CPU milliseconds of one call."""
    best = [float("inf"), float("inf")]
    for _ in range(repeats):
        wall, cpu = time.perf_counter(), time.process_time()
        for _ in range(loops):
            fn()
        spent = time.perf_counter() - wall, time.process_time() - cpu
        best = [min(old, new / loops * 1000) for old, new in zip(best, spent, strict=True)]
    return best[0], best[1]


def show(what: str, fn: Callable[[], Any], repeats: int = 30, loops: int = 1) -> None:
    wall, cpu = least(fn, repeats, loops)
    print(f"{what:<62}{wall:>10.4f}{cpu:>10.4f}  ms")


def import_cost(module: str) -> None:
    """In a process of its own, after the modules that every session loads."""
    code = f"import time, pyptr._config; t = time.process_time(); import {module}; print(time.process_time() - t)"
    runs = [subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout for _ in range(9)]
    print(f"{f'import {module}, after _config':<62}{'':>10}{1000 * min(map(float, runs)):>10.4f}  ms")


lines = "\n".join(f"x = {i}" for i in range(1000))
many: dict[str, Any] = {f"name_{i}": [i, i + 1] for i in range(10_000)}
objects = {f"f{i}": type(f"C{i % 50}", (), {})() for i in range(10_000)}
frame = pd.DataFrame({"i": np.arange(10_000_000), "f": np.random.default_rng(1).random(10_000_000)})
frame["s"] = pd.Series(["ab", "cd"] * 5_000_000)
wide = pd.DataFrame(np.zeros((1000, 2000)))
printed = "\n".join(f"line {i} of the output" for i in range(20_000))
result = evaluate("print(text)\n1 / 0", {"text": printed})
before, after = snapshot(many), snapshot(many)
change = "name_5000.append(1)"

print(f"{'':<62}{'wall':>10}{'CPU':>10}")
show("exec of one line", lambda: exec(compile("x = 1", "a", "exec"), {}), loops=200)
show("evaluate of one line", lambda: evaluate("x = 1", {}), loops=50)
show("exec of 1,000 statements", lambda: exec(compile(lines, "a", "exec"), {}))
show("evaluate of 1,000 statements", lambda: evaluate(lines, {}))
show("evaluate of 10,000 print() calls", lambda: evaluate("for i in range(10_000): print(i)", {}))
show("evaluate, one of 10,000 names changes", lambda: evaluate(change, many), 15)
show("evaluate, a frame of 10 million rows in the namespace", lambda: evaluate("x = 1", {"df": frame}))
show("snapshot of 10,000 lists", lambda: snapshot(many), 15)
show("snapshot of 10,000 objects of own classes", lambda: snapshot(objects), 15)
show("diff of 10,000 names", lambda: diff(before, after), 15)
show("result_text of 20,000 lines and an error", lambda: result_text(result, budget=4000), 15)
show("workspace_block of 10,000 names", lambda: workspace_block(many), 15)
show("environment_block", environment_block, 15)
show("describe a frame of 10 million rows", lambda: describe(frame))
show("describe a frame of 2,000 columns", lambda: describe(wide))
show("nbytes of a frame of 10 million rows", lambda: nbytes(frame))
show("describe a list of a million numbers", lambda x=list(range(1_000_000)): describe(x))
show("describe a dict of settings", lambda: describe({key: {"x": 1} for key in "abcdefgh"}))
show("tokens of 400 KB", lambda: _text.tokens(printed))
show("middle of 400 KB", lambda: _text.middle(printed, 4000))
show("closest among all settings", lambda: _text.closest("compact_att", _config.DEFAULTS))
for name in ("_text", "_describe", "_workspace", "_evaluate"):
    import_cost(f"pyptr.{name}")
