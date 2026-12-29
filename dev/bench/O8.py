"""Costs of recording, replay, harnesses and coaching runs: `uv run python dev/bench/O8.py`. The least of some repeats."""

import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path

folder = tempfile.TemporaryDirectory()
os.environ |= {"PYPTR_HOME": f"{folder.name}/home", "TMPDIR": folder.name, "PYTHONPATH": os.pathsep.join(sys.path)}
os.chdir(folder.name)

import pyptr  # noqa: E402
from pyptr import _child, _harness, _notebook, _replaying, _store  # noqa: E402
from pyptr._session import Session  # noqa: E402

print(f"{'what':54}{'CPU':>9} {'wall':>9} unit")


def least(what, fn, per=1, repeat=5):
    took = []
    for _ in range(repeat):
        before = resource.getrusage(resource.RUSAGE_CHILDREN), time.process_time(), time.perf_counter()
        fn()
        wall, own, children = time.perf_counter(), time.process_time(), resource.getrusage(resource.RUSAGE_CHILDREN)
        started = sum(children[:2]) - sum(before[0][:2])
        took.append((own - before[1] + started, wall - before[2]))
    cpu, wall = (min(times) * 1000 / per for times in zip(*took, strict=True))
    print(f"{what:54}{cpu:9.3f} {wall:9.3f} ms")


def recorded(name, n, every):  # n tool calls, `every` so many in one turn
    path = Path(f"{name}.ipynb")
    path.unlink(missing_ok=True)
    session = Session({}, model="fake/m", kind="chat")
    session._store = _store.Store(path.with_suffix(".jsonl").absolute())
    write, count = _notebook.recorder(session), 0

    def say(role, text, **more):
        message = {"role": role, "content": [{"type": "text", "text": text}], **more}
        put({"type": "message", "turn": count // every + 1, "message": message})

    def put(entry):
        write({"id": os.urandom(4).hex(), "ts": _store.now(), **entry})

    for count in range(n):
        if count % every == 0:
            say("user", f"Task {count}", meta={"kind": "prompt"})
        shown = [{"output_type": "stream", "name": "stdout", "text": f"row {count}\n" * 20}]
        code = {"code": f"x{count} = {count}\nprint('row')", "status": "ok", "record": True, "output": ""}
        put({"type": "code", "outputs": shown, **code})
        if (count + 1) % every == 0:
            say("assistant", f"Did {count}, **well**.", stop_reason="stop")
    return path


def look_up(*numbers, fresh=False):
    _replaying.restart()
    if fresh:
        _replaying._indexes.clear()
    for n in numbers:
        assert _replaying.lookup(f"Task {n}", "s.py")


least("write one of 1,000 calls to the notebook", lambda: recorded("a", 1000, 1000), 1000)
print(f"{'size of that notebook':54}{Path('a.ipynb').stat().st_size / 1024:9.0f} {'':9} KiB")
least("export() it to .py", lambda: pyptr.export("a.ipynb", "a.py").unlink())
pyptr.record("chosen.py")
least("write one of 200 calls to it and the .py of record()", lambda: recorded("b", 200, 200), 200)
pyptr.record(False)
pyptr.record(recorded("big", 10_000, 1))
least("first look-up among 10,000 turns", lambda: look_up(0, fresh=True))
least("a later look-up", lambda: look_up(*range(9_800, 9_900)), 100)
pyptr.record(False)

guides = [{"name": f"guide-{i}", "description": "When to use it.", "text": "Do it well. " * 100} for i in range(50)]
least("make a harness with 50 guides, with its id", lambda: _harness.tailor(skills=guides))
least("make, save and load it", lambda: _harness.tailor(_harness.tailor(skills=guides).save("h.yaml")))

args = {"model": (["Done."], "fake", "chat"), "mode": "auto"}
Path("shared").write_bytes(_child.pack([("", args), ("", {})]))
job = {"prompt": "Go", "shared": "shared", "settings": {}, "plugins": {}, "system": None, "rules": None, "budget": {}}
Path("job").write_text(json.dumps(job | {"coaching": _harness.EMPTY}))
for what, given in (("start Python", ["-c", "pass"]), ("a coaching run", ["-m", "pyptr._child", "job", "result"])):
    least(what, lambda given=given: subprocess.run([sys.executable, *given], check=True))
