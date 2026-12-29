"""The hot paths of the permission gate and undo, the least of several repeats: uv run python dev/bench/O2.py"""

import os
import sys
import tempfile
import time
import tracemalloc
from contextlib import nullcontext
from pathlib import Path

import numpy as np
import pandas as pd

from pyptr._gate import Guard, Rules, armed, check_code, check_command, check_tool, parse
from pyptr._undo import Checkpoints

BLOCK = """
import os
def clean{0}(rows, limit={0}):
    out = [{{**row, "value": round(row["value"] * 1.5, 2)}} for row in rows if row.get("value") is not None]
    return sorted(out, key=lambda row: row["value"])[:limit]
table{0} = df[df["a"] > {0}].assign(b=lambda d: d.a * 2).groupby("a").agg(n=("b", "sum"), m=("b", "mean"))
df["c{0}"] = df["a"].rolling(3).mean().fillna(0)
print(f"{{len(table{0})}} rows", clean{0}([{{"value": v}} for v in range(5)])[:3])
"""
LONG = "\n".join(BLOCK.format(i) for i in range(63))
CALLS = ["small['n'] += 1", "big[0] += 1", "part[0] += 1", "df['a'] += 1", "Path('a.csv').write_text('b')", LONG]
EVENTS = {"code.__new__": (None,), "import": ("json", None, None, None, None), "open": ("a.csv", "r", 0)}
SCALE = {"ms": 1e3, "us": 1e6, "ns": 1e9}


def row(what, cpu, wall, unit):
    print(f"{what:<50} {cpu:>10} {wall:>10}  {unit}")


def least(what, fn, *args, repeats=7, per=1, unit="ms"):
    """Measure a call of `fn`, which does `per` things."""
    cpu, wall = [], []
    for _ in range(repeats):
        a, b = time.process_time(), time.perf_counter()
        fn(*args)
        cpu.append(time.process_time() - a)
        wall.append(time.perf_counter() - b)
    row(what, f"{min(cpu) * SCALE[unit] / per:,.2f}", f"{min(wall) * SCALE[unit] / per:,.2f}", unit)


def many(fn, *args):
    for _ in range(200):
        fn(*args)


def main():
    ns = {"big": np.ones(125_000_000), "part": np.ones(10_000_000), "small": {"n": 1}, "Path": Path}
    ns["df"], undo = pd.DataFrame({"a": range(1000)}), Checkpoints()
    guard = Guard("auto", Path.cwd(), Rules(), None, undo.save_file)

    def call(code):
        undo.before(ns, code, label="", turn=1)
        with armed(guard):
            exec(code if code != LONG else "", ns)
        undo.after(ns)

    row("the least of the repeats", "CPU", "wall", "")
    least(f"check_code(), {LONG.count(chr(10)) + 1} lines", lambda: (parse.cache_clear(), check_code(LONG, guard, ns)))
    least("check_command('git status')", many, check_command, "git status", guard, per=200, unit="us")
    least("check_tool('read')", many, check_tool, "read", {"path": "a.csv"}, guard, per=200, unit="us")
    call("x = 1")  # installs the hook
    for state in ("no call runs", "auto", "manual"):
        guard.mode = "manual" if state == "manual" else "auto"
        with nullcontext() if state == "no call runs" else armed(guard):
            for event, args in EVENTS.items():
                least(f"event {event}, {state}", many, sys.audit, event, *args, per=200, unit="ns", repeats=200)
    guard.mode = "auto"
    for code in CALLS:
        least(f"undo of {code if code != LONG else 'the long block, not run'}", call, code)
        tracemalloc.start()
        call(code)
        row("  kept for it", f"{tracemalloc.get_traced_memory()[0] / 1e6:,.2f}", "", "MB")
        tracemalloc.stop()
        if code not in ("big[0] += 1", LONG):
            least("  its rewind() and redo()", lambda: (undo.rewind(ns), undo.redo(ns)))


with tempfile.TemporaryDirectory() as folder:
    os.environ["PYPTR_HOME"] = str(Path(folder, "home"))
    os.chdir(folder)
    Path("pyproject.toml").write_text('[project]\nname = "bench"\n')
    Path("a.csv").write_text("a\n1\n")
    main()
    os.chdir("/")
