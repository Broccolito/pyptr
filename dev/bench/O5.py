"""Hot paths of the tools and of the helpers behind `peter.<name>`: uv run python dev/bench/O5.py."""

import os
import sys
import tempfile
import time
import tracemalloc
from collections.abc import Callable
from itertools import cycle
from pathlib import Path
from typing import Any

from pyptr import peter
from pyptr._providers.fake import fake
from pyptr._tools import files, output, proc, search
from pyptr._tools.members import Members


def measure(what: str, fn: Callable[[], Any], *, times: int = 1, memory: bool = False) -> None:
    """Print the fastest of several repeats, per call, and the most memory that one call held."""
    spent = []
    for _ in range(5):
        wall, cpu = time.perf_counter(), time.process_time()
        for _ in range(times):
            fn()
        spent.append((time.perf_counter() - wall, time.process_time() - cpu))
    wall, cpu = (min(each) / times * 1000 for each in zip(*spent, strict=True))
    peak = ""
    if memory:
        tracemalloc.start()
        fn()
        peak = f"{tracemalloc.get_traced_memory()[1] / 2**20:10.0f} MB"
        tracemalloc.stop()
    print(f"{what:44}{wall:10.2f} ms wall{cpu:10.2f} ms CPU{peak}", flush=True)


def big_file(name: str, text: str) -> None:
    line = text.splitlines()[-1000]
    turns = (line, "changed"), ("changed", line)
    exact = cycle([[{"oldText": old, "newText": new}] for old, new in turns])
    loose = cycle([[{"oldText": old + "  ", "newText": new}] for old, new in turns])
    Path("big.txt").write_text(text)
    measure(f"read, {name}", lambda: files.read("big.txt"))
    measure(f"read near the end, {name}", lambda: files.read("big.txt", offset=790_000, limit=100))
    measure(f"edit, {name}", lambda: files.edit("big.txt", next(exact)), memory=True)
    Path("big.txt").write_text(text)
    measure(f"edit with a loose match, {name}", lambda: files.edit("big.txt", next(loose)))
    measure(f"write, {name}", lambda: files.write("big.txt", text), memory=True)
    measure(f"grep, {name}", lambda: search.grep(r"nowhere\d", "big.txt"))  # none above 20 MB
    measure(f"cap, {name}", lambda: output.cap(text, 1500), memory=True)
    measure(f"clean a progress bar, {name}", lambda: output.clean("1%\r2%\n" + text))
    Path("big.txt").unlink()


def tree() -> None:
    for i in range(10_000):
        folder = Path(f"tree/p{i % 100}")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"f{i}.py").write_text(f"def f{i}(x):\n" + "    y = x + 1\n" * 40)
    Path("tree/.gitignore").write_text("*.log\nbuild/\n!keep.log\n/data/**/*.csv\n")
    measure("find, 10,000 files", lambda: search.find("*.csv", "tree"))
    measure("grep for a word, 10,000 files", lambda: search.grep("nowhere", "tree"))
    measure("grep with a pattern, 10,000 files", lambda: search.grep(r"def g\d+", "tree"))


def programs() -> None:
    measure("sh, a program that does nothing", lambda: proc.sh(["true"]), times=20)
    fast = [sys.executable, "-c", "import sys; sys.stdout.write('some output of a program\\n' * 2_000_000)"]
    measure("sh, 50 MB of output", lambda: proc.sh(fast))
    result = proc.sh(fast)
    measure("print a result of 50 MB", lambda: str(result))


def calls() -> None:
    script = [{"name": "python", "args": {"code": "peter.jobs(); 1 + 1"}}] * 50
    measure("a run of 50 python calls", lambda: peter("x", model=fake([*script, "done"]), ns={}, max_turns=99))
    measure("peter.search", lambda: Members().search("run a program in the background"), times=5)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as scratch:
        os.environ["PYPTR_HOME"] = os.path.join(scratch, "home")
        os.chdir(scratch)
        big_file(
            "50 MB", "".join(f"{i:09d} the quick brown fox jumps over the lazy dog, twice\n" for i in range(800_000))
        )
        big_file("a million lines", "".join(f"row {i}\n" for i in range(1_000_000)))
        tree()
        programs()
        calls()
