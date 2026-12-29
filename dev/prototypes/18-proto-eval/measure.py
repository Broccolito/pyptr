"""Cost of the evaluator and of undo. Prints the best of many runs, in wall and CPU time."""

import gc
import resource
import sys
import time

import numpy as np

from describe import describe
from evaluate import evaluate
from undo import Undo
from workspace import Layer


def best(f, n=200):
    wall = cpu = 9e9
    for _ in range(n):
        a, b = time.perf_counter(), time.thread_time()
        f()
        wall, cpu = min(wall, time.perf_counter() - a), min(cpu, time.thread_time() - b)
    return wall * 1e3, cpu * 1e3


def row(name, f, n=200):
    print("%-62s %9.3f ms wall %9.3f ms cpu" % (name, *best(f, n)))


def call(code, ns):
    """One whole call: undo before, run, undo after."""
    u = Undo(code, ns)
    evaluate(code, ns)
    return u.done(ns)


if __name__ == "__main__":
    print(sys.version.split()[0], "numpy", np.__version__)
    ns = {"x": 1, "np": np, "s": [1, 2, 3], **{f"v{i}": i for i in range(1000)}}
    small = "y = x + 1\nz = [i for i in range(10)]\nprint(y)\nlen(z)"
    row("exec(small)", lambda: exec("y = x + 1\nz = [i for i in range(10)]\nlen(z)", ns), 2000)
    row("evaluate(small)", lambda: evaluate(small, ns), 2000)
    row("evaluate(small, timeout=60)", lambda: evaluate(small, ns, timeout=60), 500)
    row("Undo + evaluate + done (small, 1000 names)", lambda: call(small, ns), 2000)
    long = "\n".join(f"a{i} = x * {i} + len(s)\ns.append({i})" for i in range(100)) + "\ns.clear()"
    row("exec(200 statements)", lambda: exec(long, ns), 200)
    row("evaluate(200 statements)", lambda: evaluate(long, ns), 200)
    row("Undo + evaluate + done (200 statements)", lambda: call(long, ns), 200)
    row("evaluate('1/0')", lambda: evaluate("1/0", ns), 500)
    evaluate("import asyncio\nawait asyncio.sleep(0)", ns)
    row("evaluate(await)", lambda: evaluate("await asyncio.sleep(0)", ns), 500)
    row("evaluate(1000 prints)", lambda: evaluate("for i in range(1000): print(i)", ns), 100)
    row("Layer.refresh() of 1000 names", Layer(ns).refresh, 500)
    row("describe(int) x 1000", lambda: [describe(1) for _ in range(1000)], 100)
    row("describe(ndarray) x 1000", lambda: [describe(A) for _ in range(1000)], 100) if (
        A := np.zeros(3)
    ) is not None else 0

    print("\nUndo of large objects")
    ns = {"np": np}
    ns["a"] = np.random.default_rng(0).random(125_000_000)
    row("1 GB array, a.mean(): exec", lambda: exec("a.mean()", ns), 3)
    row("1 GB array, a.mean(): whole call", lambda: call("a.mean()", ns), 3)
    row("1 GB array, a[0] = 1: exec", lambda: exec("a[0] = 1", ns), 20)
    row("1 GB array, a[0] = 1: whole call, changed", lambda: call("a[0] = 1 - a[0]", ns), 3)
    f = Undo("a[0] = 1", ns)
    u = f.saved[id(ns["a"])]
    row("  copy alone (np.copy)", ns["a"].copy, 3)
    row("  compare, unchanged", lambda: u.how.same(u.x, u.content), 3)
    row("  swap back", u.swap, 3)
    del f, u
    row("1 GB array, unknown(a): whole call, unchanged", lambda: call("(lambda a: a.sum())(a)", ns), 3)
    del ns["a"]
    gc.collect()
    ns["l"] = list(range(10_000_000))
    ns["d"] = {i: i for i in range(1_000_000)}
    ns["rows"] = [{"a": i, "b": [i]} for i in range(100_000)]
    for name in ("l", "d", "rows"):
        row(f"{name}: read, len({name})", lambda: call(f"len({name})", ns), 5)
    row("list of 1e7, l[0] = 1", lambda: call("l[0] = 1 - l[0]", ns), 3)
    row("dict of 1e6, d[0] = 1", lambda: call("d[0] = 1 - d[0]", ns), 3)
    row("100,000 records, rows[0]['a'] = 1", lambda: call("rows[0]['a'] += 1", ns), 3)
    ns.clear()
    gc.collect()

    import pandas as pd

    print("\npandas", pd.__version__)
    ns = {
        "np": np,
        "pd": pd,
        "df": pd.DataFrame(np.random.default_rng(0).random((12_500_000, 20)), columns=[f"c{i}" for i in range(20)]),
    }
    print("df: %.1f GB in %d block(s)" % (ns["df"].memory_usage().sum() / 1e9, len(ns["df"]._mgr.blocks)))
    row("2 GB df, df.head(): exec", lambda: exec("df.head()", ns), 50)
    row("2 GB df, df.head(): Undo + done only", lambda: Undo("df.head()", ns).done(ns), 50)
    row("2 GB df, df.head(): whole call with repr and html", lambda: call("df.head()", ns), 20)
    row("2 GB df, df['new'] = 1: exec", lambda: exec("df['new'] = 1", ns), 3)
    row("2 GB df, df['new'] = 1: whole call", lambda: call("df['new'] = 1", ns), 3)
    row("2 GB df, df.loc[0, 'c1'] = 1: exec", lambda: exec("df.loc[0, 'c1'] = 1", ns), 5)
    row("2 GB df, df.loc[0, 'c1'] = 1: whole call", lambda: call("df.loc[0, 'c1'] = 1 - df.loc[0, 'c1']", ns), 3)
    ns["df"] = pd.concat([ns["df"][c].copy() for c in ns["df"]], axis=1)
    print("now %d blocks" % len(ns["df"]._mgr.blocks))
    row(
        "one block per column, df.loc[0, 'c1'] = 1: whole call",
        lambda: call("df.loc[0, 'c1'] = 1 - df.loc[0, 'c1']", ns),
        3,
    )
    ns.pop("df")
    gc.collect()

    import polars as pl

    print("\npolars", pl.__version__)
    ns = {"pl": pl, "df": pl.DataFrame({f"c{i}": np.random.default_rng(i).random(12_500_000) for i in range(20)})}
    print("df: %.1f GB" % (ns["df"].estimated_size() / 1e9))
    row("2 GB polars, df.head(): Undo + done only", lambda: Undo("df.head()", ns).done(ns), 10)
    row("2 GB polars, df[0, 'c1'] = 1: exec", lambda: exec("df[0, 'c1'] = 1.0", ns), 3)
    row("2 GB polars, df[0, 'c1'] = 1: whole call", lambda: call("df[0, 'c1'] = 1.0", ns), 3)
    print(
        "\npeak memory %.1f GB"
        % (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1e9 if sys.platform == "darwin" else 1e6))
    )
