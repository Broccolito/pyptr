import asyncio
import base64
import gc
import logging
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from evaluate import Evaluation, evaluate

signal.signal(signal.SIGINT, signal.default_int_handler)  # a shell starts background jobs with SIGINT ignored


def ev(code, ns=None, **o):
    ns = {"__name__": "__main__"} if ns is None else ns
    return evaluate(code, ns, **o)


def texts(run):
    return "".join(
        "".join(o["text"])
        if o["output_type"] == "stream"
        else o["data"]["text/plain"]
        if "data" in o
        else "".join(o["traceback"])
        for o in run.outputs
    )


@pytest.mark.parametrize(
    "code, shown",
    [
        ("1+1", "2"),
        ("1+1;", ""),
        ("1+1;  # c", ""),
        ("1+1  # a; b", "2"),
        ("(1+1);", ""),
        ("'é'+'é';", ""),
        ("x = 5", ""),
        ("None", ""),
        ("'doc'\nx=1", ""),
        ("1\n2", "2"),
        ("if 1:\n    3", ""),
        ("{'b': 1, 'a': 2}", "{'b': 1, 'a': 2}"),
        ("", ""),
        ("# c", ""),
    ],
)
def test_last_expression(code, shown):
    ns = {}
    assert texts(ev(code, ns)) == shown
    assert "__doc__" not in ns


def test_stops_at_first_error():
    ns = {}
    run = ev("a = 1\ndef f(x):\n    return x / 0\nf(a)\nb = 2", ns)
    assert (run.status, run.done, run.total) == ("error", 2, 4)
    assert ns["a"] == 1 and "b" not in ns
    tb = texts(run)
    assert "evaluate.py" not in tb and "return x / 0" in tb and "f(a)" in tb and "ZeroDivisionError" in tb


def test_error_of_the_user_is_not_the_context():
    try:
        raise OSError("user's own")
    except OSError:
        shown = texts(ev("try: {}['k']\nexcept KeyError as e: 1/0"))
    assert "user's own" not in shown and "KeyError: 'k'" in shown and "ZeroDivisionError" in shown


def test_traceback_of_earlier_call_and_getsource():
    ns = {}
    ev("def g():\n    raise KeyError('k')", ns)
    assert "raise KeyError('k')" in texts(ev("g()", ns))
    assert "raise KeyError" in texts(ev("import inspect\ninspect.getsource(g)", ns))


@pytest.mark.parametrize("code", ["x = ", "a = 1\nreturn 3", "a = 1\nbreak", "a=1\n  b=2"])
def test_syntax_error_runs_nothing(code):
    ns = {}
    run = ev(code, ns)
    assert run.status == "syntax" and "a" not in ns and "SyntaxError" in texts(run) or "IndentationError" in texts(run)


def test_future_flags_do_not_leak():
    ns = {}
    ev("def f(x: undefined_name if False else int): pass\nr = f.__annotations__", ns)
    assert ns["r"] == {"x": int}  # evaluate.py itself has `from __future__ import annotations`
    ev("from __future__ import annotations\ndef f(x: nope): pass\nr = f.__annotations__", ns)
    assert ns["r"] == {"x": "nope"}


def test_order_of_streams_and_warnings():
    ns = {"__name__": "__main__"}
    code = "import sys, warnings\nprint('a')\nwarnings.warn('w')\nprint('b')\nsys.stderr.write('e\\n')\nsys.stdout.buffer.write(b'raw\\n');\n"
    for _ in range(2):  # the second call shows the warning again
        run = ev(code, ns)
        t = texts(run)
        assert t.index("a\n") < t.index("UserWarning: w") < t.index("b\n") < t.index("e\n") < t.index("raw")
        assert [o["name"] for o in run.outputs] == ["stdout", "stderr", "stdout", "stderr", "stdout"]


def test_system_exit_quit_input():
    for code in (
        "raise SystemExit(3)",
        "import sys; sys.exit(1)",
        "quit()",
        "exit()",
        "input('? ')",
        "import sys\nsys.stdin.read()",
        "breakpoint()",
    ):
        assert ev(code).status == "error", code
    assert not sys.__stdin__ or not sys.__stdin__.closed


def test_streams_restored():
    before = (
        sys.stdout,
        sys.stderr,
        sys.stdin,
        threading.Thread.start,
        subprocess.Popen.__init__,
        os.system,
        list(sys.meta_path),
    )
    for code in ("print(1)", "1/0", "x=", "raise SystemExit"):
        ev(code)
    assert before == (
        sys.stdout,
        sys.stderr,
        sys.stdin,
        threading.Thread.start,
        subprocess.Popen.__init__,
        os.system,
        list(sys.meta_path),
    )


def test_two_threads_and_the_user(capsys):
    code = "import time\nfor i in range(40):\n    print(tag, i)\n    time.sleep(.001)"
    runs = [None, None]

    def go(k):
        runs[k] = ev(code, {"tag": "AB"[k]})

    ts = [threading.Thread(target=go, args=(k,)) for k in (0, 1)]
    [t.start() for t in ts]
    for i in range(40):
        print("user", i)
        time.sleep(0.001)
    [t.join() for t in ts]
    for k in (0, 1):
        assert texts(runs[k]) == "".join(f"{'AB'[k]} {i}\n" for i in range(40))
    assert capsys.readouterr().out == "".join(f"user {i}\n" for i in range(40))


def test_threads_started_by_agent_code():
    code = """
from concurrent.futures import ThreadPoolExecutor
import threading
with ThreadPoolExecutor(3) as pool: list(pool.map(lambda i: print('w', i), range(3)))
t = threading.Thread(target=print, args=('t',)); t.start(); t.join()
"""
    assert sorted(texts(ev(code)).split("\n")) == ["", "t", "w 0", "w 1", "w 2"]


def test_child_processes(capfd):
    code = """
import subprocess, os, sys
subprocess.run(['echo', 'one'])
print('two')
r = os.system('echo three; exit 3')
subprocess.run('echo four >&2', shell=True)
s = subprocess.run(['echo', 'five'], capture_output=True, text=True).stdout
c = subprocess.run(['cat']).returncode
"""
    ns = {}
    assert texts(ev(code, ns)) == "one\ntwo\nthree\nfour\n"
    assert (ns["r"] >> 8, ns["s"], ns["c"]) == (3, "five\n", 0)
    assert capfd.readouterr().out == ""


def test_logging():
    log = logging.getLogger("before")
    log.addHandler(logging.StreamHandler())
    log.addHandler(logging.NullHandler())
    assert texts(ev("log.warning('to a handler of the user')", {"log": log})) == "to a handler of the user\n"
    assert "WARNING:root:hey" in texts(
        ev("import logging\nlogging.basicConfig(force=True)\nlogging.warning('hey')\nlogging.root.handlers.clear()")
    )


def test_output_limit(monkeypatch):
    import evaluate

    monkeypatch.setattr(evaluate, "LIMIT", 1000)
    t = texts(ev("for i in range(10000): print('x' * 50)"))
    assert len(t) < 1100 and "is not kept" in t


def test_large_values_are_cut_fast():
    ns = {"x": list(range(10_000_000)), "d": {"a": [1] * 10_000_000}}
    for name in ("x", "d"):
        started = time.thread_time()
        t = texts(ev(name, ns))
        assert "..." in t and len(t) < 10_000 and time.thread_time() - started < 0.1


def test_rich_reprs():
    code = """
class R:
    def __repr__(self): return 'R!'
    def _repr_html_(self): return '<b>R</b>'
    def _repr_markdown_(self): return '**R**'
    def _repr_png_(self): return b'\\x89PNG'
R()"""
    data = ev(code).outputs[0]["data"]
    assert data == {
        "text/plain": "R!",
        "text/html": "<b>R</b>",
        "text/markdown": "**R**",
        "image/png": base64.b64encode(b"\x89PNG").decode(),
    }
    assert set(ev("R", {"R": type("R", (), {"_repr_html_": lambda s: "x"})}).outputs[0]["data"]) == {"text/plain"}
    assert "boom" in texts(ev("class B:\n    def __repr__(self): raise ValueError('boom')\nB()"))


def test_await_plain_process():
    ns = {}
    assert (
        texts(ev("import asyncio\nasync def f(x):\n    await asyncio.sleep(.01)\n    return x\nawait f(3)", ns)) == "3"
    )
    assert texts(ev("ts = [asyncio.create_task(f(i)) for i in range(3)]\nawait asyncio.gather(*ts)", ns)) == "[0, 1, 2]"
    ev("lock = asyncio.Lock()\nawait lock.acquire()\nl1 = asyncio.get_running_loop()", ns)
    ev(
        "async def rel():\n    lock.release()\nt = asyncio.create_task(rel())\nawait lock.acquire()\nl2 = asyncio.get_running_loop()",
        ns,
    )
    assert ns["l1"] is ns["l2"]
    assert "print" in texts(ev("async with asyncio.timeout(1):\n    print('print')", ns))
    run = ev("async def b():\n    await asyncio.sleep(0)\n    1/0\nawait b()", ns)
    assert run.status == "error" and "evaluate.py" not in texts(run) and "asyncio/" not in texts(run)


def test_await_in_running_loop():
    async def main():
        ns = {}
        assert (
            texts(
                evaluate(
                    "import asyncio\nt = await asyncio.create_task(asyncio.sleep(.01, 7))\nl1 = asyncio.get_running_loop()\nt",
                    ns,
                )
            )
            == "7"
        )
        evaluate("await asyncio.sleep(0)\nl2 = asyncio.get_running_loop()", ns)
        assert ns["l1"] is ns["l2"] is not asyncio.get_running_loop()
        mine = asyncio.get_running_loop().create_future()
        assert "peter.aio" in texts(evaluate("await f", {"f": mine}))
        assert evaluate("import asyncio\nawait asyncio.sleep(30)", {}, timeout=0.1).status == "timeout"
        assert evaluate("while True: await asyncio.sleep(0)", ns, timeout=0.1).status == "timeout"
        assert evaluate("await asyncio.sleep(0)\nwhile True: pass", ns, timeout=0.1).status == "timeout"

    asyncio.run(main())


def test_await_objects_of_an_async_caller():
    async def main():
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        waiting = asyncio.create_task(event.wait())
        await asyncio.sleep(0)
        loop.call_later(0.05, event.set)
        run = await asyncio.to_thread(evaluate, "print(await event.wait())\n3", {"event": event}, loop=loop)
        assert texts(run) == "True\n3" and await waiting
        run = await asyncio.to_thread(evaluate, "import asyncio\nawait asyncio.sleep(30)", {}, loop=loop, timeout=0.1)
        assert run.status == "timeout"

    asyncio.run(main())


@pytest.mark.parametrize("where", ["main", "thread"])
@pytest.mark.parametrize(
    "code",
    [
        "while True: pass",
        "import time\nwhile True: time.sleep(.01)",
        "try:\n    while True: pass\nexcept Exception: pass",
        "import asyncio\nawait asyncio.sleep(30)",
        "import time\nwhile True:\n    try: time.sleep(.01)\n    except Exception: pass",
    ],
)
def test_timeout(where, code):
    out = []

    def go():
        out.append(ev(code, timeout=0.2))

    started = time.perf_counter()
    if where == "main":
        go()
    else:
        t = threading.Thread(target=go)
        t.start()
        t.join(5)
    assert out[0].status == "timeout" and time.perf_counter() - started < 1.5


def test_timeout_ends_a_blocking_call_on_the_main_thread():
    started = time.perf_counter()
    assert ev("import time\ntime.sleep(5)", timeout=0.1).status == "timeout"
    assert ev("import subprocess\nsubprocess.run(['sleep', '5'])", timeout=0.1).status == "timeout"
    assert time.perf_counter() - started < 2


def test_a_stopped_task_is_not_reported_by_asyncio(caplog):
    for _ in range(5):
        run = ev("import asyncio\nawait asyncio.sleep(0)\nwhile True: pass", timeout=0.05)
        assert run.status == "timeout"
        del run
        gc.collect()
    assert not caplog.records


def test_stop_before_the_start():
    run = Evaluation("x = 1", ns := {})
    run.stop()
    assert run.run().status == "cancelled" and "x" not in ns


def test_late_output_and_magic_hint(capsys):
    run = ev(
        "import threading, time\ndef late():\n    time.sleep(.1)\n    print('late')\nt = threading.Thread(target=late); t.start()",
        ns := {},
    )
    assert texts(run) == ""
    other = threading.Thread(target=ev, args=("import time; time.sleep(.3)",))
    other.start()
    ns["t"].join()
    other.join()
    assert texts(run) == "" and capsys.readouterr().out == "late\n"
    assert "peter.sh()" in texts(ev("x = 1\n!ls"))


def test_swallowed_stop_comes_again():
    assert ev(
        "import time\nn = 0\nwhile n < 2:\n    try:\n        while True: time.sleep(.01)\n    except: n += 1",
        timeout=0.1,
    ).status in ("ok", "timeout")


def test_cancel_and_interrupt():
    run = Evaluation("import time\ntime.sleep(5)", {})
    threading.Timer(0.1, run.stop).start()
    assert run.run().status == "cancelled"
    press = threading.Timer(0.1, lambda: signal.pthread_kill(threading.main_thread().ident, signal.SIGINT))
    assert (
        ev("import time\nprint(1)\ntime.sleep(20)", emit=lambda out: press.ident or press.start()).status == "interrupt"
    )
    after = ev("import asyncio\nseen = 1\nseen")
    assert texts(after) == "1"


def test_interrupted_await_does_not_go_on():
    ns = {"seen": []}
    assert ev("import asyncio\nawait asyncio.sleep(.3)\nseen.append(1)", ns, timeout=0.1).status == "timeout"
    ev("import asyncio\nawait asyncio.sleep(.4)", ns)
    assert ns["seen"] == []


def test_nested():
    ns = {"evaluate": evaluate, "keep": []}
    run = ev("print('out')\nkeep.append(evaluate('print(\"in\")\\n2', {}))\nprint('out2')", ns)
    assert texts(run) == "out\nout2\n" and texts(ns["keep"][0]) == "in\n2"
    run = ev("import time\nkeep.append(evaluate('import time\\ntime.sleep(5)', {}))", ns, timeout=0.1)
    assert run.status == "timeout" and len(ns["keep"]) == 1
    run = ev("keep.append(evaluate('import time\\ntime.sleep(5)', {}, timeout=.1))\n3", ns, timeout=5)
    assert ns["keep"][-1].status == "timeout" and texts(run) == "3"


def images(run):
    return [base64.b64decode(o["data"]["image/png"]) for o in run.outputs if "image/png" in o.get("data", {})]


def test_figures():
    plt = pytest.importorskip("matplotlib.pyplot")
    plt.close("all")
    ns = {}
    run = ev(
        "import matplotlib.pyplot as plt\nplt.plot([1,2])\nprint('between')\nplt.show()\nplt.figure(); plt.plot([2,1]);",
        ns,
    )
    assert len(images(run)) == 2 and all(i[:4] == b"\x89PNG" for i in images(run)) and not plt.get_fignums()
    kinds = [o["output_type"] for o in run.outputs]
    assert kinds == ["stream", "display_data", "display_data"]
    assert "non-interactive" not in texts(run)
    run = ev("fig, ax = plt.subplots()\nax.plot([1,2])\nfig", ns)
    assert len(images(run)) == 1
    assert len(images(ev("ax.set_title('t')\nfig", ns))) == 1
    # the user's own figure
    mine = plt.figure()
    mine.canvas.draw()
    plt.plot([1, 2])
    mine.canvas.draw()
    assert not images(ev("1", ns)) and plt.get_fignums() == [mine.number]
    assert len(images(ev("plt.title('added');", ns))) == 1 and plt.gca().get_title() == "added"
    plt.close("all")


def test_figures_in_two_threads():
    plt = pytest.importorskip("matplotlib.pyplot")
    plt.close("all")
    code = """
import matplotlib.pyplot as plt, time
for i in range(3):
    plt.figure()
    time.sleep(.005)
    plt.plot([1, 2]); plt.title(tag)
    time.sleep(.005)
    titles.append((len(plt.get_fignums()), plt.gca().get_title()))
"""
    out = {}

    def go(tag):
        ns = {"tag": tag, "titles": []}
        out[tag] = len(images(ev(code, ns))), ns["titles"]

    ts = [threading.Thread(target=go, args=(f"t{k}",)) for k in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out == {f"t{k}": (3, [(1, f"t{k}"), (2, f"t{k}"), (3, f"t{k}")]) for k in range(4)}
    assert not plt.get_fignums()


def test_first_import_of_pyplot_in_one_statement():
    code = "import sys; sys.path.insert(0, %r)\nfrom evaluate import evaluate\nr = evaluate('import pandas as pd\\npd.Series([1,2]).plot()\\nNone', {})\nprint([list(o.get('data', o)) for o in r.outputs], 'macosx' in str(sys.modules.keys()))"
    out = subprocess.run([sys.executable, "-c", code % os.path.dirname(__file__)], capture_output=True, text=True)
    assert "image/png" in out.stdout and "False" in out.stdout, out


def test_emit_goes_to_the_user(capsys):
    seen = []
    ev("print('a')\n1/0", emit=lambda o: (seen.append(o), print("live")))
    assert capsys.readouterr().out.startswith("live\n") and [o["output_type"] for o in seen][-1] == "error"


def test_objects_are_those_of_plain_exec():
    import pickle
    import types

    code = """
import collections, dataclasses, enum, typing, datetime, functools, re
import numpy as np, pandas as pd
i = 10**30; f = .1 + .2; s = 'e' * 3; t = (1, [2]); d = {'b': 1, 'a': {2}}; r = range(3); c = 1j; b = b'x'
a = np.arange(6.).reshape(2, 3); df = pd.DataFrame({'x': a[0], 'y': list('abc')}); g = df.groupby('y').x.sum()
@dataclasses.dataclass
class P:
    'doc'
    x: int = 0
    def m(self, k: 'P' = None) -> int: return super().__repr__()
class E(enum.Enum): A = 1
p = P(3); e = E.A; n = collections.namedtuple('N', 'a b')(1, 2)
def fun(x, *a, k: int = 1, **kw):
    'doc'
    def inner(): return x
    return inner
async def co(): pass
def gen(): yield 1
lam = lambda x: x
part = functools.partial(int, base=2)
fig_kw: dict[str, int] = {}
total = 0
for q in range(5): total += q
"""
    one, two = {"__name__": "__main__"}, {"__name__": "__main__"}
    exec(code, one)
    assert ev(code, two).status == "ok"
    assert [k for k in one if k[:2] != "__"] == [k for k in two if k[:2] != "__"] and set(one) == set(two)

    def same_code(x, y):
        fields = [
            n
            for n in dir(x)
            if n.startswith("co_")
            and n
            not in ("co_filename", "co_consts", "co_positions", "co_lines", "co_branches", "co_linetable", "co_lnotab")
        ]
        assert [getattr(x, n) for n in fields] == [getattr(y, n) for n in fields]
        assert list(x.co_positions()) == list(y.co_positions()) and len(x.co_consts) == len(y.co_consts)
        for a, b in zip(x.co_consts, y.co_consts):
            same_code(a, b) if isinstance(a, types.CodeType) else None if a == b else pytest.fail(f"{a} {b}")

    for name in one.keys() - {"__builtins__", "__annotate__", "__conditional_annotations__"}:
        x, y = one[name], two[name]
        assert (type(x).__name__, sys.getsizeof(x)) == (type(y).__name__, sys.getsizeof(y)), name
        if isinstance(x, types.FunctionType):
            same_code(x.__code__, y.__code__)
            assert (x.__module__, x.__qualname__, x.__doc__, x.__defaults__, x.__annotations__) == (
                y.__module__,
                y.__qualname__,
                y.__doc__,
                y.__defaults__,
                y.__annotations__,
            )
        elif name not in ("P", "E", "p", "e", "n", "part") and not isinstance(x, (type, types.ModuleType)):
            assert pickle.dumps(x) == pickle.dumps(y), name
        elif isinstance(x, type) and x.__module__ == "__main__":
            assert (x.__qualname__, x.__doc__, list(vars(x))) == (y.__qualname__, y.__doc__, list(vars(y)))


def test_nothing_is_held_afterwards():

    np = pytest.importorskip("numpy")
    ns = {"np": np}
    run = ev(
        "a = np.zeros(10)\ndef f():\n    big = np.zeros(20)\n    refs.append(weakref.ref(big))\n    1/0\nimport weakref\nrefs = [weakref.ref(a)]\nf()",
        ns,
    )
    assert run.status == "error" and ns["refs"][1]() is None  # no traceback keeps the frame
    assert sys.getrefcount(ns["a"]) == sys.getrefcount(np.zeros(1)) + 1
    del ns["a"]
    assert ns["refs"][0]() is None
