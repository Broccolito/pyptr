"""Time teams, skills, plugins and hooks on the scripted provider: uv run python dev/bench/O11.py [part of a row's name]"""

from __future__ import annotations

import cProfile
import os
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

SKILL = "---\nname: skill-{0}\ndescription: Do the work of kind {0} on a table.\n---\n" + "One line of text.\n" * 60
PLUGIN = """import pyptr
@pyptr.tool
def tool_{0}(table: str, limit: int = 10) -> int:
    '''Count rows.'''
@pyptr.command("command_{0}")
def command_{0}(console, args):
    '''Show rows.'''
@pyptr.hook("tool_start")
def hook_{0}(event): ...
"""


def write(file: Path, text: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)


def measure(fn: Callable[[], object], repeats: int, before: Callable[[], object] = lambda: None) -> tuple[float, float]:
    """The least wall and CPU time of one call, in ms."""
    times = []
    for _ in range(repeats):
        before()
        wall, cpu = time.perf_counter(), time.process_time()
        fn()
        times.append((time.perf_counter() - wall, time.process_time() - cpu))
    return min(wall for wall, _ in times) * 1000, min(cpu for _, cpu in times) * 1000


def main(root: Path, only: str) -> None:
    os.environ |= {"HOME": str(root / "home"), "PYPTR_HOME": str(root / "home/.pyptr")}
    from pyptr import _config, _plugins, _registry, _skills, _team, fake
    from pyptr._types import Event

    write(root / "work/pyproject.toml", "")
    os.chdir(root / "work")
    for n in range(500):
        write(root / f"home/.pyptr/skills/group-{n % 20}/skill-{n}/SKILL.md", SKILL.format(n))
    for n in range(50):
        write(root / f"home/.pyptr/agents/agent-{n}.md", SKILL.format(n))
    for n in range(10):
        write(root / f"plugin/extensions/part_{n}.py", PLUGIN.format(n))
    for n in range(20):
        _registry.add("hook", f"bench {n}", _registry._Hook("tool_end", lambda event: None, "p*"), "user")

    def forget() -> None:
        for plugin in list(_plugins._known.values()):
            _plugins._forget(plugin)

    def team() -> None:
        with _config.override(system1="jev"):  # else it looks for Ollama on this computer
            _team.parallel({f"m{n}": "say it" for n in range(8)}, ns={}, model=fake("ok"))

    event = Event("tool_end", data={"name": "python"})
    rows = {
        "500 skills listed, cold": (_skills.skills, 5, _skills._page.cache_clear),
        "500 skills listed, warm": (_skills.skills, 20),
        "catalog of 500 skills, warm": (lambda: _skills.catalog(None), 20),
        "one of 500 skills resolved": (lambda: _skills.resolve("skill:skill-250/SKILL.md"), 20),
        "50 agents listed, warm": (_team.agents, 20),
        "plugin of 10 files loaded": (lambda: _plugins.load([str(root / "plugin")]), 20, forget),
        "plugins checked again": (_plugins.load, 20),
        "team of 8 with 500 skills": (team, 10),
        "1000 events, 20 hooks": (lambda: [_registry.emit(event) for _ in range(1000)], 20),
    }
    print(f"{'measured':32}{'wall ms':>10}{'CPU ms':>10}")
    for name, row in rows.items():
        if only in name:
            row[0]()  # imports and first use
            print(f"{name:32}{'{:>10.2f}{:>10.2f}'.format(*measure(*row))}")
            if only:
                cProfile.runctx("run()", {"run": row[0]}, {}, sort="cumulative")


with tempfile.TemporaryDirectory(prefix="pyptr-bench-", ignore_cleanup_errors=True) as folder:
    main(Path(folder).resolve(), "".join(sys.argv[1:]))
