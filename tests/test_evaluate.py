"""The evaluator: in this process, in a real terminal and in a real Jupyter kernel."""

import asyncio
import base64
import collections
import contextvars
import gc
import inspect
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import weakref

import pytest

from pyptr import _config, _evaluate, _lane
from pyptr._errors import Cancelled, Denied
from pyptr._evaluate import evaluate, real_stdout, result_text

os.environ["MPLCONFIGDIR"] = os.path.join(tempfile.gettempdir(), "pyptr-tests-matplotlib")  # its font cache is slow
SOURCE = os.path.dirname(os.path.dirname(_evaluate.__file__))


def ev(code, ns=None, **options):
    return evaluate(code, {"__name__": "__main__"} if ns is None else ns, **options)


def python(code):
    """Run a script in a new process."""
    code = f"import sys; sys.path.insert(0, {SOURCE!r})\nfrom pyptr._evaluate import evaluate\n{code}"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


# ---------------------------------------------------------------- statements


@pytest.mark.parametrize(
    "code, shown",
    [
        ("1+1", "2\n"),
        ("1+1;", ""),
        ("1+1;  # c", ""),
        ("1+1  # a; b", "2\n"),
        ("(1+1);", ""),
        ("'é'+'é';", ""),
        ("s = '\u2028'\n1+1;", ""),  # splitlines() would see one line more than Python does
        ("x = 5", ""),
        ("None", ""),
        ("'doc'\nx=1", ""),
        ("1\n2", "2\n"),
        ("1\r\n2\r\n", "2\n"),
        ("if 1:\n    3", ""),
        ("{'b': 1, 'a': 2}", "{'b': 1, 'a': 2}\n"),
        ("", ""),
        ("# c", ""),
        ("print('a', end='')\n3", "a\n3\n"),
        ("print('\\ud800')", "\\ud800\n"),
        ("'\\ud800'", "'\\ud800'\n"),
    ],
)
def test_last_expression(code, shown):
    ns = {}
    run = ev(code, ns)
    assert (run.status, run.output) == ("ok", shown)
    assert "__doc__" not in ns


def test_asserts_run_also_under_python_o():
    code = (
        "from pyptr._evaluate import evaluate\nr = evaluate(\"total = 3\\nassert total == 4, 'wrong total'\", {})\n"
        "print(__debug__, r.status, r.n_done, r.output.splitlines()[-1])"
    )
    done = subprocess.run(
        [sys.executable, "-O", "-c", f"import sys; sys.path.insert(0, {SOURCE!r})\n{code}"],
        capture_output=True,
        text=True,
    )
    assert done.stdout == "False error 1 AssertionError: wrong total\n", done.stderr


def test_a_large_dict_is_shown_in_its_own_order():
    top = {f"k{i:04}": i for i in reversed(range(2000))}
    assert ev("top", {"top": top}).output.startswith("{'k1999': 1999, 'k1998': 1998, ")
    assert ev("rows", {"rows": [{"b": 1, "a": 2}] * 1001}).output.startswith("[{'b': 1, 'a': 2}, ")
    assert ev("s", {"s": set(range(2000))}).output.endswith(", ...}\n")
    assert ev("top", {"top": top}).output.endswith(", ...}\n")


def test_value():
    ns = {}
    assert ev("x = [1]\nx", ns).value is ns["x"]
    assert ev("x;", ns).value is ns["x"]
    assert ev("x\ny = 2", ns).value is None


def test_stops_at_first_error():
    ns = {}
    run = ev("a = 1\ndef f(x):\n    return x / 0\nf(a)\nb = 2", ns)
    assert (run.status, run.n_done, run.n_total) == ("error", 2, 4)
    assert ns["a"] == 1 and "b" not in ns
    assert isinstance(run.error, ZeroDivisionError)
    assert "_evaluate.py" not in run.output and "return x / 0" in run.output and "f(a)" in run.output


def test_stop_iteration_is_shown_as_itself():
    run = ev("a = 1\nnext(iter([]))")
    assert (run.status, run.n_done) == ("error", 1)
    assert run.output.rstrip().endswith("StopIteration") and "coroutine" not in run.output
    assert "coroutine" not in ev("import asyncio\nawait asyncio.sleep(0)\nnext(iter([]))").output


def test_error_of_the_caller_is_not_the_context():
    try:
        raise OSError("user's own")
    except OSError:
        shown = ev("try: {}['k']\nexcept KeyError as e: 1/0").output
    assert "user's own" not in shown and "KeyError: 'k'" in shown and "ZeroDivisionError" in shown


def test_an_error_the_caller_handles_is_left_alone():
    def fail():
        data = [1, 2]
        raise LookupError(data)

    try:
        fail()
    except LookupError as error:
        for code, timeout in (("1/0", None), ("while True: pass", 0.1)):
            run = ev(code, timeout=timeout)
            assert run.error.__context__ is None
            assert error.__traceback__.tb_next.tb_frame.f_locals == {"data": [1, 2]}


def test_a_context_that_is_a_circle():
    code = "a, b = KeyError(1), KeyError(2)\na.__context__, b.__context__ = b, a\nraise a"
    assert ev(code).status == "error"


@pytest.mark.parametrize("exceptions", ["None", "5", "['a', 'b']", "property(lambda self: 1 / 0)"])
def test_an_error_with_an_attribute_named_as_in_a_group(exceptions):
    result = ev(f"class E(Exception): exceptions = {exceptions}\nraise E('x')")
    assert result.status == "error" and result.output.endswith("E: x\n")


def test_errors_that_cannot_be_shown():
    code = "class E(Exception):\n    def __str__(self): raise ValueError\nraise E"
    assert ev(code).status == "error"
    assert ev("raise ValueError('x' * 10**7)").output.count("x") <= 3 * _evaluate.VALUE_LIMIT
    assert "boom" in ev("class B:\n    def __repr__(self): raise ValueError('boom')\nB()").output


def test_pyptr_frames_are_cut_from_tracebacks():
    shown = ev("from pyptr._describe import describe\ndescribe()").output
    assert "describe()" in shown and "TypeError" in shown and "_typed.py" not in shown


def test_traceback_of_earlier_call_and_getsource():
    ns = {}
    ev("def g():\n    raise KeyError('k')", ns)
    assert "raise KeyError('k')" in ev("g()", ns).output
    assert "raise KeyError" in ev("import inspect\ninspect.getsource(g)", ns).output
    assert ns["g"].__code__.co_filename.startswith(_lane.CODE_PREFIX)


def test_code_of_the_person_has_a_name_of_its_own_and_a_traceback():
    ns = {}
    run = ev("def f(): 1 / 0\nf()", ns, prefix=_lane.PERSON_PREFIX)
    assert run.output.count('File "<cell-') == 2 and "1 / 0" in run.output and "_evaluate.py" not in run.output
    assert ns["f"].__code__.co_filename.startswith("<cell-")


@pytest.mark.parametrize("code", ["x = ", "a = 1\nreturn 3", "a = 1\nbreak", "a=1\n  b=2", "a = 1\n'\0'", "a = 1\n!ls"])
def test_syntax_error_runs_nothing(code):
    ns = {}
    run = ev(code, ns)
    assert run.status == "syntax" and "a" not in ns and "Error" in run.output and run.n_total == 0
    assert ("peter.sh()" in run.output) == ("!" in code)


def test_future_flags_do_not_leak():
    ns = {}
    ev("def f(x: undefined_name if False else int): pass\nr = f.__annotations__", ns)
    assert ns["r"] == {"x": int}  # _evaluate.py itself has `from __future__ import annotations`
    ev("from __future__ import annotations\ndef f(x: nope): pass\nr = f.__annotations__", ns)
    assert ns["r"] == {"x": "nope"}


def test_exits_and_the_keyboard():
    for code in ("raise SystemExit(3)", "import sys; sys.exit(1)", "quit()", "exit()", "breakpoint()"):
        assert ev(code).status == "error", code
    for code in ("input('? ')", "import sys\nsys.stdin.read()", "import sys\nlist(sys.stdin)"):
        assert "Write the value into the code" in ev(code).output, code  # the person's own, after `!` in the chat
        with _lane.agent_code():
            assert "Agent code cannot read the keyboard" in ev(code).output, code
    assert "Code that runs here cannot open a debugger" in ev("breakpoint()").output  # also after `!` in the chat
    assert not sys.__stdin__ or not sys.__stdin__.closed


def test_refusal():
    ns = {}

    def refuse():
        raise Denied("deletes the project")

    run = ev("a = 1\ntry: refuse()\nexcept Exception: a = 2\nb = 1", ns | {"refuse": refuse})
    assert (run.status, run.n_done) == ("blocked", 1)
    assert isinstance(run.error, Denied) and "deletes the project" in run.output


def test_refusal_in_a_task_group():
    code = "import asyncio\nasync def f(): raise refuse\nasync with asyncio.TaskGroup() as g: g.create_task(f())"
    assert ev(code, {"refuse": Denied("no")}).status == "blocked"


def test_objects_that_refuse_everything():
    class Gone:
        pass

    class Closed:
        @property
        def __class__(self):
            raise RuntimeError("closed")

    ns = {"gone": weakref.proxy(Gone()), "closed": Closed()}  # isinstance() raises on both
    assert ev("1 + 1", ns).output == "2\n"
    assert ev("gone").status == "error"


def test_objects_are_those_of_plain_exec():
    pytest.importorskip("numpy")
    import pickle
    import types

    code = """
import collections, dataclasses, enum, functools
import numpy as np, pandas as pd
i = 10**30; f = .1 + .2; s = 'e' * 3; t = (1, [2]); d = {'b': 1, 'a': {2}}; r = range(3); c = 1j; b = b'x'
a = np.arange(6.).reshape(2, 3); df = pd.DataFrame({'x': a[0], 'y': list('abc')}); g = df.groupby('y').x.sum()
@dataclasses.dataclass
class P:
    'doc'
    x: int = 0
    def m(self, k: 'P' = None) -> int: return super().__repr__()
class E(enum.Enum): A = 1
p = P(3); e = E.A
def fun(x, *a, k: int = 1, **kw):
    'doc'
    def inner(): return x
    return inner
async def co(): pass
def gen(): yield 1
lam = lambda x: x
fig_kw: dict[str, int] = {}
total = 0
for q in range(5): total += q
"""
    one, two = {"__name__": "__main__"}, {"__name__": "__main__"}
    exec(code, one)
    assert ev(code, two).status == "ok"
    assert [k for k in one if k[:2] != "__"] == [k for k in two if k[:2] != "__"] and set(one) == set(two)
    skip = ("co_filename", "co_consts", "co_positions", "co_lines", "co_branches", "co_linetable", "co_lnotab")

    def same_code(x, y):
        for name in (n for n in dir(x) if n.startswith("co_") and n not in skip):
            assert getattr(x, name) == getattr(y, name)
        assert list(x.co_positions()) == list(y.co_positions()) and len(x.co_consts) == len(y.co_consts)
        for a, b in zip(x.co_consts, y.co_consts, strict=True):
            same_code(a, b) if isinstance(a, types.CodeType) else pytest.fail(f"{a} {b}") if a != b else None

    for name in one.keys() - {"__builtins__", "__annotate__", "__conditional_annotations__"}:
        x, y = one[name], two[name]
        assert (type(x).__name__, sys.getsizeof(x)) == (type(y).__name__, sys.getsizeof(y)), name
        if isinstance(x, types.FunctionType):
            same_code(x.__code__, y.__code__)
            for part in ("__module__", "__qualname__", "__doc__", "__defaults__", "__annotations__"):
                assert getattr(x, part) == getattr(y, part)
        elif isinstance(x, type) and x.__module__ == "__main__":
            assert (x.__qualname__, x.__doc__, list(vars(x))) == (y.__qualname__, y.__doc__, list(vars(y)))
        elif name not in ("p", "e") and not isinstance(x, type | types.ModuleType):
            assert pickle.dumps(x) == pickle.dumps(y), name


def test_nothing_is_held_afterwards():
    np = pytest.importorskip("numpy")
    ns = {"np": np, "weakref": weakref}
    code = "a = np.zeros(10)\ndef f():\n    big = np.zeros(20)\n    refs.append(weakref.ref(big))\n    {}\nrefs = [weakref.ref(a)]\nf()"
    for last, status in (("1/0", "error"), ("while True: pass", "timeout")):
        run = ev(code.replace("{}", last), ns, timeout=0.5 if status == "timeout" else None)
        assert run.status == status and ns["refs"][1]() is None  # the error does not keep the variables of f
        assert sys.getrefcount(ns["a"]) == sys.getrefcount(np.zeros(1)) + 1
        del ns["a"]
        assert ns["refs"][0]() is None
    ev("b = np.zeros(10)\nb", ns)
    if sys.version_info < (3, 14):  # from 3.14 on numpy refuses resize() in plain Python too, with or without pyptr
        assert ev("b.resize(20)", ns).status == "ok"  # else it refuses when anything else refers to the array


# ---------------------------------------------------------------- output


def test_order_of_streams_and_warnings():
    code = (
        "import sys, warnings\nprint('a')\nwarnings.warn('w')\nprint('b')\nsys.stderr.write('e\\n')\n"
        "sys.stdout.buffer.write(b'raw\\n');\n"
    )
    shown = python(  # pytest records warnings, so this needs a process of its own
        f"ns = {{'__name__': '__main__'}}\nfor _ in range(2):\n    r = evaluate({code!r}, ns)\n"
        "    print([(o['name'], o['text']) for o in r.outputs])"
    )
    for line in shown.splitlines():  # the second call shows the warning again
        outputs = eval(line)
        assert [name for name, _ in outputs] == ["stdout", "stderr", "stdout", "stderr", "stdout"]
        assert [text for _, text in outputs][::2] == ["a\n", "b\n", "raw\n"]
        assert "UserWarning: w" in outputs[1][1] and outputs[3][1] == "e\n"


def test_everything_is_put_back():
    def state():
        import builtins

        return [
            sys.stdout,
            sys.stderr,
            sys.stdin,
            threading.Thread.start,
            subprocess.Popen.__init__,
            os.system,
            builtins.input,
            sys.breakpointhook,
            logging.StreamHandler.emit,
            list(sys.meta_path),
            signal.getsignal(signal.SIGURG),
        ]

    before = state()
    for code in ("print(1)", "1/0", "x=", "raise SystemExit"):
        ev(code)
    with pytest.raises(KeyboardInterrupt):
        ev("raise KeyboardInterrupt")
    assert before == state()


def test_the_streams_are_put_back_after_a_nested_call_inside_a_redirect():
    before = sys.stdout, sys.stderr
    code = """
import contextlib, io
with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
    evaluate("print(1)", {})
    print("kept")
out.getvalue()
"""
    assert ev(code, {"evaluate": evaluate}).value == "kept\n"
    assert (sys.stdout, sys.stderr) == before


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
        assert runs[k].output == "".join(f"{'AB'[k]} {i}\n" for i in range(40))
    assert capsys.readouterr().out == "".join(f"user {i}\n" for i in range(40))


def test_threads_started_by_agent_code():
    code = """
from concurrent.futures import ThreadPoolExecutor
import threading
with ThreadPoolExecutor(3) as pool: list(pool.map(lambda i: print('w', i, marked()), range(3)))
t = threading.Thread(target=lambda: print('t', var.get(), marked())); t.start(); t.join()
"""
    var = contextvars.ContextVar("var", default=0)
    var.set(5)
    with _lane.agent_code():  # the threads count as agent code too, for the gate and for config()
        run = ev(code, {"var": var, "marked": _lane.in_agent})
    assert sorted(run.output.split("\n")) == ["", "t 5 True", "w 0 True", "w 1 True", "w 2 True"]
    assert not _lane.in_agent()


def test_an_error_that_ends_a_thread(capsys, monkeypatch):
    monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)  # not that of pytest
    run = ev("import threading\nt = threading.Thread(target=lambda: 1 / 0)\nt.start(); t.join()")
    assert run.status == "ok" and "ZeroDivisionError" in run.output and capsys.readouterr().err == ""


def test_threads_and_tasks_kept_for_the_next_call(capsys):
    ns = {}
    ev(
        "from concurrent.futures import ThreadPoolExecutor\npool = ThreadPoolExecutor(1)\npool.submit(int).result();",
        ns,
    )
    assert ev("pool.submit(print, 'two').result()", ns).output == "two\n"
    ev("import asyncio\nasync def f(): print('late')\ntask = asyncio.create_task(f())\nawait asyncio.sleep(0)", ns)
    ev("async def g():\n    await asyncio.sleep(0); print('later')\ntask = asyncio.create_task(g())\nawait f()", ns)
    assert "later" in ev("await task", ns).output
    ev("pool.shutdown()", ns)
    assert capsys.readouterr().out == ""


def test_child_processes(capfd):
    code = """
import subprocess, os, sys
subprocess.run(['echo', 'one'])
print('two')
r = os.system('echo three; exit 3')
subprocess.run('echo four >&2', shell=True)
s = subprocess.run(['echo', 'five'], capture_output=True, text=True).stdout
c = subprocess.run(['cat']).returncode
subprocess.run(['echo', 'six'], stdout=sys.stdout, stderr=sys.stderr);
"""
    ns = {}
    assert ev(code, ns).output == "one\ntwo\nthree\nfour\nsix\n"
    assert (ns["r"] >> 8, ns["s"], ns["c"]) == (3, "five\n", 0)
    assert capfd.readouterr().out == ""


def test_the_output_of_child_processes_keeps_its_place_inside_a_statement():
    code = """
import subprocess
for n in "ab":
    print("file", n)
    subprocess.run(["echo", "content of " + n])
    print("read", n)
    subprocess.run(["echo", "more"])
"""
    assert ev(code).output == "".join(f"file {n}\ncontent of {n}\nread {n}\nmore\n" for n in "ab")


def test_child_processes_of_agent_code_carry_a_mark(monkeypatch):
    monkeypatch.setenv("OWN", "1")
    code = """
import os, subprocess, sys
command = [sys.executable, "-c", "import os; print(os.environ.get('PYPTR_AGENT'), os.environ.get('OWN'))"]
subprocess.run(command)
subprocess.run(command, env=dict(os.environ))
subprocess.run(command, env={"PATH": os.environ["PATH"]})
subprocess.Popen(command, -1, None, None, None, None, None, True, False, None, {"OWN": "2"}).wait()
os.system('echo "$PYPTR_AGENT"');
"""
    assert ev(code).output == "1 1\n1 1\n1 None\n1 2\n1\n"
    assert "PYPTR_AGENT" not in os.environ
    mine = "import os; print(os.environ.get('PYPTR_AGENT'))"
    assert subprocess.run([sys.executable, "-c", mine], capture_output=True, text=True).stdout == "None\n"


def test_which_reads_of_environment_variables_are_judged(monkeypatch):
    """Those by a name. A listing gives out its own names, and the gate judges a copy before the code runs."""
    read = []
    monkeypatch.setattr("pyptr._gate.read_variable", read.append)
    monkeypatch.setenv("LAB_API_KEY", "q8Vt-abcdefgh")
    before = type(os.environ)
    ns = {"n": "LAB_API_KEY", "p": "LAB"}
    ev("import os, shutil", ns)
    for code in (
        "os.environ['LAB_API_KEY']",
        "os.environ[n]",
        "for each in [n]: os.environ.get(each)",
        "(lambda name: os.getenv(name))(n)",
        "os.environ[f'{p}_API_KEY']",
        "os.environ.get(key=n)",
        "os.path.expandvars('$LAB_API_KEY')",
        "getattr(os, 'environ')[n]",
        "os.environb[n.encode()]",
        "env = dict(os.environ); os.environ[n]",
    ):
        read.clear()
        assert ev(code, ns).status == "ok" and read == ["LAB_API_KEY"], code
    for code in (
        "os.environ.copy()",
        "dict(os.environ)",
        "{**os.environ, 'X': '1'}",
        "os.environ | {'X': '1'}",
        "list(os.environ.items()), list(os.environ.values())",
        "os.environ['LAB_API_KEY'] = 'other'",
    ):
        read.clear()
        assert ev(code, ns).status == "ok" and "LAB_API_KEY" not in read, code
    assert type(os.environ) is type(os.environb) is before
    assert os.environ["LAB_API_KEY"] == "other" and "LAB_API_KEY" not in read


def test_reads_of_environment_variables_are_judged_after_many_calls(monkeypatch):
    read = []
    monkeypatch.setattr("pyptr._gate.read_variable", read.append)
    monkeypatch.setenv("LAB_API_KEY", "q8Vt-abcdefgh")
    ns = {"n": "LAB_API_KEY"}
    for _ in range(600):
        ev("import os; os.environ.get('HOME')", ns)
    for _ in range(200_000):
        os.environ.get("HOME")
    read.clear()
    ev("os.environ.get(n)", ns)
    assert read == ["LAB_API_KEY"]


@pytest.mark.parametrize("guard, told", [("if True:", "Use threads"), ("if __name__ == '__main__':", "[1, 2]")])
def test_a_spawned_worker_does_not_run_the_script_and_its_call_again(tmp_path, guard, told):
    agent = (
        "import multiprocessing\nwith multiprocessing.get_context('spawn').Pool(1) as p: r = p.map(abs, [-1, -2])\nr"
    )
    script = tmp_path / "script.py"
    script.write_text(
        f"import sys\nsys.path.insert(0, {SOURCE!r})\n{guard}\n    print('body', flush=True)\n"
        f"    from pyptr._evaluate import evaluate\n    print(evaluate({agent!r}, {{}}, timeout=60).output)\n"
    )
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=100)
    assert done.stdout.count("body") == 1 and told in done.stdout, done.stderr


def test_the_result_does_not_keep_who_listened():
    class Listener:
        def __call__(self, text): ...

    listener = Listener()
    gone = weakref.ref(listener)
    gc.disable()
    try:
        ev("print(1)", on_output=listener)
        del listener
        assert gone() is None
    finally:
        gc.enable()


def test_child_processes_when_another_package_has_replaced_popen(capfd, monkeypatch):
    start = subprocess.Popen.__init__
    monkeypatch.setattr(subprocess.Popen, "__init__", lambda self, *args, **kwargs: start(self, *args, **kwargs))
    code = """
import subprocess, sys
subprocess.run(args=['echo', 'one'])
subprocess.Popen(['echo', 'two'], -1, None, None, None, sys.stderr).wait()
subprocess.Popen(['cat'], -1, None).wait()
s = subprocess.Popen(['echo', 'three'], -1, None, None, subprocess.PIPE).communicate()[0]
subprocess.Popen(['echo'], nothing=1)
"""
    ns = {}
    result = ev(code, ns)
    assert result.output.startswith("one\ntwo\nTraceback") and "unexpected keyword argument 'nothing'" in result.output
    assert (result.n_done, ns["s"]) == (5, b"three\n")
    assert capfd.readouterr().out == ""


def test_output_of_a_child_that_still_runs():
    program = "import time\nfor i in range(300): print(i, flush=True); time.sleep(.001)"
    code = f"import subprocess, sys\nchild = subprocess.Popen([sys.executable, '-c', {program!r}])\n"
    code += "import time\n" + "time.sleep(.005)\n" * 60 + "child.wait();"
    assert ev(code).output.split() == [str(i) for i in range(300)]


@pytest.mark.filterwarnings("error")
def test_no_file_stays_open():
    with pytest.MonkeyPatch.context() as patch:
        left = []
        patch.setattr(sys, "unraisablehook", lambda unraisable: None)
        gc.collect()  # what earlier tests left
        patch.setattr(sys, "unraisablehook", left.append)
        ev("import subprocess\nsubprocess.run(['echo', 'one']);")
        gc.collect()
        assert not left


def test_logging():
    log = logging.getLogger("before")
    handler = logging.StreamHandler()
    log.addHandler(handler)
    try:
        assert ev("log.warning('to a handler of the user')", {"log": log}).output == "to a handler of the user\n"
    finally:
        log.removeHandler(handler)
    code = "import logging\nh = logging.StreamHandler()\nl = logging.getLogger('new')\nl.addHandler(h)\nl.warning('hey')\nl.removeHandler(h)"
    assert ev(code).output == "hey\n"


def test_output_limit(monkeypatch):
    monkeypatch.setattr(_evaluate, "OUTPUT_LIMIT", 1000)
    for code in (
        "for i in range(10000): print('x' * 50)",
        "print('x' * 10**6)",
        "import os\nos.system('yes | head -c 9999');",
    ):
        shown = ev(code).output
        assert 1000 <= len(shown) < 1100 and "is not kept" in shown
    assert "ZeroDivisionError" in ev("print('x' * 2000)\n1/0").output


def test_large_values_are_cut_fast():
    ns = {"x": list(range(10_000_000)), "d": {"a": [1] * 10_000_000}}
    for name in ("x", "d"):
        started = time.thread_time()
        shown = ev(name, ns).output
        assert "..." in shown and len(shown) < 10_000 and time.thread_time() - started < 0.5


def test_rich_reprs(monkeypatch):
    code = """
class R:
    def __repr__(self): return 'R!'
    def _repr_html_(self): return '<b>R</b>'
    def _repr_markdown_(self): return '**R**'
    def _repr_png_(self): return picture
    def _repr_svg_(self): 1/0
    def _repr_latex_(self): return 'x' * 5000
R()"""
    monkeypatch.setattr(_evaluate, "RICH_LIMIT", 1000)
    run = ev(code, {"__name__": "__main__", "picture": png(1)})
    assert run.output == "R!\n" and run.outputs[0]["data"] == {
        "text/plain": "R!",
        "text/html": "<b>R</b>",
        "text/markdown": "**R**",
        "image/png": base64.b64encode(png(1)).decode(),
    }
    assert [(i.data, i.media_type) for i in run.images] == [(png(1), "image/png")]
    assert set(ev("R", {"R": type("R", (), {"_repr_html_": lambda s: "x"})}).outputs[0]["data"]) == {"text/plain"}


def test_text_is_always_there():
    code = "class A:\n    def __repr__(self): return 'A'\n    def _repr_mimebundle_(self): return bundle\nA()"
    for bundle in ({"text/plain": None, "text/html": "<b>"}, None, [1], ({"text/html": "<b>"}, {})):
        data = ev(code, {"bundle": bundle}).outputs[0]["data"]
        assert data["text/plain"] == "A" and ("text/html" in data) == (type(bundle) in (dict, tuple))


def test_outputs_are_valid_in_a_notebook():
    nbformat = pytest.importorskip("nbformat")
    outputs = [*ev("import sys\nprint(1)\nsys.stderr.write('e')\n[1]").outputs, *ev("1/0").outputs]
    assert [o["output_type"] for o in outputs] == ["stream", "stream", "execute_result", "error"]
    cell = nbformat.v4.new_code_cell("x", outputs=[nbformat.from_dict(o) for o in outputs])
    nbformat.validate(nbformat.v4.new_notebook(cells=[cell]))
    json.dumps(outputs)


def test_on_output_streams_the_same_text_to_the_user(capsys):
    seen = []
    run = ev("print('a')\nprint('b', end='')\n7", on_output=lambda text: (seen.append(text), print("live")))
    assert "".join(seen) == run.output == "a\nb\n7\n"
    assert seen[0] == "a"  # print() writes the text and the line end one by one
    assert capsys.readouterr().out.startswith("live\n")

    def broken(text):
        raise OSError("the front end is gone")

    assert ev("print('a')\n1", on_output=broken).output == "a\n1\n"


def test_real_stdout(capsys):
    outside = sys.stdout
    seen = []
    ev("import sys\nf()\nprint('captured')", {"f": lambda: seen.append(real_stdout())})
    assert seen == [outside] and real_stdout() is outside


def test_late_output_goes_to_the_user(capsys):
    go, ns = threading.Event(), {}
    code = "import threading\ndef late():\n    go.wait(20)\n    print('late')\nt = threading.Thread(target=late); t.start()"
    run = ev(code, ns := {"go": go})
    assert run.output == ""

    def meanwhile():
        go.set()
        ns["t"].join()

    ev("meanwhile()", {"meanwhile": meanwhile})  # while another evaluation has the patches in place
    assert run.output == "" and capsys.readouterr().out == "late\n"


# ---------------------------------------------------------------- await


def test_await_in_a_plain_process():
    ns = {}
    assert ev("import asyncio\nasync def f(x):\n    await asyncio.sleep(.01)\n    return x\nawait f(3)", ns).value == 3
    assert ev("ts = [asyncio.create_task(f(i)) for i in range(3)]\nawait asyncio.gather(*ts)", ns).value == [0, 1, 2]
    ev("lock = asyncio.Lock()\nawait lock.acquire()\nl1 = asyncio.get_running_loop()", ns)
    ev("async def rel(): lock.release()\nt = asyncio.create_task(rel())\nawait lock.acquire()", ns)
    ev("await f(1)\nl2 = asyncio.get_running_loop()", ns)
    assert ns["l1"] is ns["l2"]
    assert ev("async with asyncio.timeout(1):\n    print('print')", ns).output == "print\n"
    run = ev("async def b():\n    await asyncio.sleep(0)\n    1/0\nawait b()", ns)
    assert run.status == "error" and "_evaluate.py" not in run.output and "asyncio/" not in run.output


def test_a_script_whose_agent_code_awaits_ends_without_a_message():
    code = (
        "import gc, threading\nfrom pyptr._evaluate import _loops, evaluate\nkept = []\n"
        "def run(): print(evaluate('import asyncio\\nawait asyncio.sleep(0, 1)', {}).output); "
        "kept.append(_loops.kept[0].loop)\n"
        "run()\nthread = threading.Thread(target=run); thread.start(); thread.join(); gc.collect()\n"
        "print([loop.is_closed() for loop in kept])"
    )
    done = subprocess.run(
        [sys.executable, "-c", f"import sys; sys.path.insert(0, {SOURCE!r})\n{code}"], capture_output=True, text=True
    )
    assert (done.stdout, done.stderr) == ("1\n\n1\n\n[False, True]\n", "")


def test_await_in_a_running_loop():
    async def main():
        ns = {"marked": _lane.in_agent}
        code = (
            "import asyncio\nt = await asyncio.create_task(asyncio.sleep(.01, 7))\nl1 = asyncio.get_running_loop()\nt"
        )
        assert ev(code, ns).value == 7
        ev("await asyncio.sleep(0)\nl2 = asyncio.get_running_loop()", ns)
        assert ns["l1"] is ns["l2"] is not asyncio.get_running_loop()
        with _lane.agent_code():
            assert ev("await asyncio.sleep(0)\nmarked()", ns).value is True  # it runs on a helper thread
        mine = asyncio.get_running_loop().create_future()
        assert "peter.aio" in ev("await f", {"f": mine}).output
        for code in (
            "await asyncio.sleep(30)",
            "while True: await asyncio.sleep(0)",
            "await asyncio.sleep(0)\nwhile True: pass",
        ):
            assert ev(code, ns, timeout=0.1).status == "timeout"

    asyncio.run(main())


def test_an_object_bound_to_its_thread_in_code_that_awaits():
    async def main():
        ns = {"c": sqlite3.connect(":memory:")}
        assert (
            "runs on another thread here"
            in ev("import asyncio\nawait asyncio.sleep(0)\nc.execute('select 1')", ns).output
        )
        assert ev("c.execute('select 1').fetchone()", ns).value == (1,)
        ns["c"].close()

    asyncio.run(main())
    assert "another thread here" not in ev("raise ValueError('created in a thread')").output


def test_a_sub_agent_awaits_inside_code_that_awaits():
    inner = "import asyncio\nawait asyncio.sleep(.01)\n5"
    code = (
        f"import asyncio\nawait asyncio.sleep(0)\nrun = evaluate({inner!r}, {{}})\nawait asyncio.sleep(0)\nrun.output"
    )
    assert ev(code, {"evaluate": evaluate}).value == "5\n"

    async def main():
        return ev(code, {"evaluate": evaluate}).value

    assert asyncio.run(main()) == "5\n"
    slow = "import asyncio\nawait asyncio.sleep(0)\nevaluate('import asyncio\\nawait asyncio.sleep(60)', {})"
    assert ev(slow, {"evaluate": evaluate}, timeout=0.2).status == "timeout"


def test_await_objects_of_an_async_caller():
    async def main():
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        waiting = asyncio.create_task(event.wait())
        await asyncio.sleep(0)
        loop.call_later(0.05, event.set)
        run = await asyncio.to_thread(evaluate, "print(await event.wait())\n3", {"event": event}, loop=loop)
        assert run.output == "True\n3\n" and await waiting
        with _lane.agent_code():
            code = "import asyncio\nawait asyncio.sleep(0)\nmarked()"
            assert (await asyncio.to_thread(evaluate, code, {"marked": _lane.in_agent}, loop=loop)).value is True
        ns = {"seen": []}
        code = "import asyncio\ntry: await asyncio.sleep(30)\nfinally: seen.append(1)"
        run = await asyncio.to_thread(evaluate, code, ns, loop=loop, timeout=0.1)
        assert run.status == "timeout" and ns["seen"] == [1]

    asyncio.run(main())


# ---------------------------------------------------------------- stopping


@pytest.mark.parametrize("where", ["main", "thread"])
@pytest.mark.parametrize(
    "code",
    [
        "while True: pass",
        "try:\n    while True: pass\nexcept Exception: pass",
        "import asyncio\nawait asyncio.sleep(60)",
        "import time\nwhile True:\n    try: time.sleep(.01)\n    except Exception: pass",
    ],
)
def test_timeout(where, code):
    runs = []
    if where == "main":
        runs.append(ev(code, timeout=0.2))
    else:
        thread = threading.Thread(target=lambda: runs.append(ev(code, timeout=0.2)))
        thread.start()
        thread.join(50)
    assert runs[0].status == "timeout" and runs[0].elapsed < 30


def test_timeout_ends_a_blocking_call_on_the_main_thread():
    assert ev("import time\ntime.sleep(60)", timeout=0.1).elapsed < 30
    run = ev("import subprocess\nsubprocess.run(['sleep', '60'])", timeout=0.1)
    assert run.status == "timeout" and run.elapsed < 30


def test_a_stopped_task_is_not_reported_by_asyncio(caplog):
    for _ in range(5):
        assert ev("import asyncio\nawait asyncio.sleep(0)\nwhile True: pass", timeout=0.05).status == "timeout"
        gc.collect()
    assert not caplog.records


def test_swallowed_stop_comes_again():
    code = "import time\nn = 0\nwhile n < 2:\n    try:\n        while True: time.sleep(.01)\n    except: n += 1\nn = 9"
    ns = {}
    assert ev(code, ns, timeout=0.1).status == "timeout" and ns["n"] == 2


def test_cancel_before_and_during():
    cancel = threading.Event()
    threading.Timer(0.1, cancel.set).start()
    assert ev("import time\ntime.sleep(60)", cancel=cancel).status == "interrupt"
    for _ in range(50):  # still set
        run = ev("x = 1", ns := {}, cancel=cancel)
        assert (run.status, run.n_done, ns.get("x")) == ("interrupt", 0, None)
    cancel.clear()
    run = ev("cancel.set()\nx = 2", ns := {"cancel": cancel}, cancel=cancel)  # looked at between two statements
    assert (run.status, run.n_done, ns.get("x")) == ("interrupt", 1, None)
    raised = ev("raise error", {"error": Cancelled()})
    assert raised.status == "interrupt" and raised.output == ""


def test_cancel_reaches_code_in_another_thread():
    cancel, started, runs = threading.Event(), threading.Event(), []
    code = "started.set()\nwhile True: pass"
    thread = threading.Thread(target=lambda: runs.append(ev(code, {"started": started}, cancel=cancel)))
    thread.start()
    assert started.wait(30)
    cancel.set()
    thread.join(50)
    assert runs[0].status == "interrupt"


def handler(marks, seconds=0.01):
    def on_output(text):
        marks.append("begin")
        time.sleep(seconds)
        marks.append("end")

    return on_output


ENDLESS = "while True: print('x')"


@pytest.mark.parametrize("where", ["main", "thread"])
@pytest.mark.parametrize("code", [ENDLESS, "import asyncio\nawait asyncio.sleep(0)\n" + ENDLESS])
def test_a_stop_waits_for_the_end_of_the_output_handler(where, code):
    runs, marks = [], []

    def work():
        runs.append(ev(code, timeout=0.1, on_output=handler(marks)))

    if where == "main":
        work()
    else:
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        thread.join(20)
    assert runs[0].status == "timeout" and runs[0].elapsed < 10
    assert marks[-1] == "end" and marks.count("begin") == marks.count("end") > 1


def test_a_stop_of_the_outer_call_waits_for_the_output_handler_of_the_inner_one():
    marks = []
    ns = {"evaluate": evaluate, "on_output": handler(marks)}
    assert ev(f"evaluate({ENDLESS!r}, {{}}, on_output=on_output)", ns, timeout=0.1).status == "timeout"
    assert marks[-1] == "end" and marks.count("begin") == marks.count("end") > 1


def test_what_cleanup_prints_is_not_stopped_again():
    code = "import time\ntry: time.sleep(60)\nfinally:\n    print('closing')\n    closed = True"
    run = ev(code, ns := {}, timeout=0.1, on_output=handler([]))
    assert (run.status, run.output, ns.get("closed")) == ("timeout", "closing\n", True)


def test_ctrl_c_waits_for_the_output_handler_and_a_second_one_does_not():
    def press(*after):
        for seconds in after:
            threading.Timer(seconds, signal.pthread_kill, (threading.main_thread().ident, signal.SIGINT)).start()

    marks = []
    press(0.1)
    with pytest.raises(KeyboardInterrupt) as caught:
        ev(ENDLESS, on_output=handler(marks))
    assert caught.value.result.status == "interrupt" and marks.count("begin") == marks.count("end") > 1
    marks.clear()
    press(0.1, 0.2)
    with pytest.raises(KeyboardInterrupt) as caught:
        ev(ENDLESS, on_output=handler(marks, 30))
    assert caught.value.result.elapsed < 20 and marks == ["begin"]


def test_a_stop_goes_on_when_the_loop_of_the_caller_is_closed():
    """Code that catches the first stop gets another one."""
    loop = asyncio.new_event_loop()
    ready, runs = threading.Event(), []
    code = "import time\nn = 0\nready.set()\nwhile n < 2:\n    try:\n        while True: time.sleep(.01)\n    except BaseException: n += 1\nn = 9"

    def work():
        run = _evaluate._Evaluation(code, {"ready": ready}, None, None, loop, _lane.CODE_PREFIX)
        runs.append(run.run(0.1)[0])

    loop.close()
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(20)
    assert runs and runs[0].status == "timeout" and runs[0].n_done == 4


def test_ctrl_c_is_raised_with_the_result():
    pressed = []

    def press(text):
        if not pressed:
            pressed.append(1)
            threading.Timer(0.5, signal.pthread_kill, (threading.main_thread().ident, signal.SIGINT)).start()

    for sleep in ("time.sleep(60)", "await asyncio.sleep(60)"):
        pressed.clear()
        with pytest.raises(KeyboardInterrupt) as caught:
            ev(f"import time, asyncio\nprint(1)\n{sleep}", on_output=press)
        result = caught.value.result
        assert (result.status, result.output, result.n_done) == ("interrupt", "1\n", 2)
    assert ev("import asyncio\nseen = 1\nseen").output == "1\n"


@pytest.mark.parametrize("rest", ["\nwhile True: time.sleep(.01)", "", "\nafter = 1"])
def test_ctrl_c_ends_code_that_catches_it(rest):
    press = threading.Timer(0.3, signal.pthread_kill, (threading.main_thread().ident, signal.SIGINT))
    code = f"import time\ntry:\n    press.start()\n    time.sleep(60)\nexcept:\n    caught = 1{rest}"
    ns = {"press": press}
    with pytest.raises(KeyboardInterrupt) as raised:
        ev(code, ns)
    assert ns["caught"] == 1 and "after" not in ns
    assert raised.value.result.elapsed < 50 and ev("1 + 1").output == "2\n"


def test_ctrl_c_during_our_own_work_waits_for_its_end(monkeypatch):
    snapshot = _evaluate._workspace.snapshot
    before = signal.getsignal(signal.SIGINT)

    def pressed(ns):
        signal.raise_signal(signal.SIGINT)
        return snapshot(ns)

    monkeypatch.setattr(_evaluate._workspace, "snapshot", pressed)
    ns = {}
    with pytest.raises(KeyboardInterrupt) as caught:
        evaluate("x = 1", ns)
    assert type(caught.value) is KeyboardInterrupt
    assert (caught.value.result.status, ns.get("x")) == ("interrupt", None)
    assert not _evaluate._patches and not _evaluate._running and signal.getsignal(signal.SIGINT) is before


def test_a_stop_press_before_the_code_starts_can_be_taken_back(monkeypatch):
    """As in Jupyter, where the stop button opens a box and Enter goes on."""
    pressed = []
    before = signal.signal(signal.SIGINT, lambda *args: pressed.append(1))
    snapshot = _evaluate._workspace.snapshot

    def press(ns):
        if not pressed:
            signal.raise_signal(signal.SIGINT)
            assert not pressed  # it waits
        return snapshot(ns)

    monkeypatch.setattr(_evaluate._workspace, "snapshot", press)
    try:
        run = ev("x = 1\nx + 1")
    finally:
        signal.signal(signal.SIGINT, before)
    assert (run.status, run.output, pressed) == ("ok", "2\n", [1])


@pytest.mark.parametrize("this_thread", ["waits", "begins to wait", "starts the other"])
def test_a_stop_press_before_code_that_awaits_starts(monkeypatch, this_thread):
    """Where a loop runs already, as in Jupyter, the code runs in another thread than the one a signal reaches."""
    import asyncio

    if this_thread == "begins to wait":  # then the signal does not wake it, as here one that another thread gets
        monkeypatch.setattr(signal, "pthread_kill", lambda _, number: (time.sleep(0.5), signal.raise_signal(number)))
    elif this_thread == "starts the other":
        start = threading.Thread.start
        monkeypatch.setattr(threading.Thread, "start", lambda thread: (start(thread), time.sleep(0.5)))
    snapshot = _evaluate._workspace.snapshot
    presses = [signal.SIGINT]

    def press(ns):
        while presses:
            signal.raise_signal(presses.pop())
        return snapshot(ns)

    async def call():
        with pytest.raises(KeyboardInterrupt) as caught:
            ev("import asyncio\nawait asyncio.sleep(60)")
        return caught.value.result

    monkeypatch.setattr(_evaluate._workspace, "snapshot", press)
    there = threading.enumerate()  # other tests may have left some
    loop = asyncio.new_event_loop()  # asyncio.run() has its own answer to the first Ctrl-C
    result = loop.run_until_complete(call())
    loop.close()
    assert result.status == "interrupt" and result.elapsed < 50
    assert not [x for x in threading.enumerate() if x.name.startswith("ThreadPool") and x not in there]


@pytest.mark.parametrize("timeout", ["a", -1, float("nan")])
def test_a_timeout_that_limits_nothing_is_refused(timeout):
    ns = {}
    with pytest.raises(ValueError, match="timeout must be a number of seconds"):
        ev("x = 1", ns, timeout=timeout)
    assert "x" not in ns
    np = pytest.importorskip("numpy")
    assert ev("x = 1", ns, timeout=np.int64(60)).status == "ok"


@pytest.mark.skipif(
    not getattr(sys, "_is_gil_enabled", lambda: True)(),
    reason="without the GIL the thread moves on between the look at it and the stop",
)
def test_a_stop_leaves_no_import_locked():
    """It never lands in the import system, except at the start of a function there: see the next test."""
    done = python(  # apart, as a lock that is kept hangs every later import
        """
import os, threading

inside = []
sys.setswitchinterval(1e-6)

def work(name):
    code = f"import importlib._bootstrap as b\\nwhile True:\\n    b._lock_unlock_module({name!r})\\n    sum(range(20000))"
    for _ in range(40):
        tb = evaluate(code, {}, timeout=.001).error.__traceback__  # None when it was stopped before it began
        while tb and tb.tb_next:
            tb = tb.tb_next
        if tb and "importlib" in tb.tb_frame.f_code.co_filename and tb.tb_lineno != tb.tb_frame.f_code.co_firstlineno:
            inside.append(tb.tb_frame.f_code.co_name)

threads = [threading.Thread(target=work, args=(name,), daemon=True) for name in "abc"]
for thread in threads: thread.start()
for thread in threads: thread.join(30)
print(inside, sum(thread.is_alive() for thread in threads), flush=True)
os._exit(0)
"""
    )
    assert done == "[] 0\n"


def test_the_lock_of_all_imports_is_given_back_after_a_stop():
    """A stop that was sent while a finder ran can land at the start of the function that gives the lock back."""
    code = "import _imp\n_imp.acquire_lock()\nwhile True: pass"
    assert python(f"import _imp\nprint(evaluate({code!r}, {{}}, timeout=.05).status, _imp.lock_held())") == (
        "timeout False\n"
    )


def test_a_script_whose_code_awaited_ends_without_a_traceback():
    """Python takes asyncio apart at its end, and the event loop that is kept must be closed before."""
    call = {"name": "python", "args": {"code": "import asyncio\nawait asyncio.sleep(0)"}}
    code = f"import pyptr\npyptr.peter('go', model=pyptr.fake([{call}, 'done']))"
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=os.environ | {"PYTHONPATH": SOURCE}
    )
    assert (done.returncode, done.stderr) == (0, "")


def test_interrupted_await_does_not_go_on():
    ns = {"seen": []}
    code = (
        "import asyncio\nasync def f():\n    await gate.wait()\n    seen.append(1)\ngate = asyncio.Event()\nawait f()"
    )
    assert ev(code, ns, timeout=0.1).status == "timeout"
    ev("gate.set()\nawait asyncio.sleep(.05)", ns)
    assert ns["seen"] == []


def test_nested():
    ns = {"evaluate": evaluate, "keep": []}
    run = ev("print('out')\nkeep.append(evaluate('print(\"in\")\\n2', {}))\nprint('out2')", ns)
    assert run.output == "out\nout2\n" and ns["keep"][0].output == "in\n2\n"
    run = ev("import time\nkeep.append(evaluate('import time\\ntime.sleep(60)', {}))", ns, timeout=0.1)
    assert run.status == "timeout" and len(ns["keep"]) == 1
    run = ev("keep.append(evaluate('import time\\ntime.sleep(60)', {}, timeout=.1))\n3", ns, timeout=50)
    assert ns["keep"][-1].status == "timeout" and run.output == "3\n"


def test_many_stops_at_random_moments():
    """A stop at any moment ends the call with the right status, and nothing leaks into the caller."""
    for i in range(150):
        run = ev("for i in range(3000): str(i)", timeout=i * 2e-5)
        assert run.status in ("ok", "timeout")
        assert (run.status == "ok") == (run.n_done == 1)
    assert not isinstance(sys.stdout, _evaluate._Routed)


# ---------------------------------------------------------------- figures


@pytest.fixture
def plt():
    pyplot = pytest.importorskip("matplotlib.pyplot")
    pyplot.close("all")
    yield pyplot
    pyplot.close("all")


def test_figures(plt):
    ns = {}
    code = (
        "import matplotlib.pyplot as plt\nplt.plot([1,2])\nprint('between')\nplt.show()\nplt.figure(); plt.plot([2,1]);"
    )
    run = ev(code, ns)
    assert len(run.images) == 2 and all(i.data[:4] == b"\x89PNG" for i in run.images) and not plt.get_fignums()
    assert [o["output_type"] for o in run.outputs] == ["stream", "display_data", "display_data"]
    assert "non-interactive" not in run.output
    assert len(ev("fig, ax = plt.subplots()\nax.plot([1,2])\nfig", ns).images) == 1  # the value is the open figure
    assert len(ev("ax.set_title('t')\nfig", ns).images) == 1


def test_large_figures_are_made_smaller(plt):
    image = pytest.importorskip("PIL.Image")
    import io

    run = ev("import matplotlib.pyplot as plt\nplt.figure(figsize=(60, 20), dpi=200);")
    assert max(image.open(io.BytesIO(run.images[0].data)).size) <= _config.get("result.image_side")


@pytest.mark.parametrize("place", [1.3, 30, 1000])
def test_a_label_far_outside_does_not_make_a_figure_huge_or_a_line(plt, place):
    run = ev(f"fig, ax = plt.subplots()\nax.plot([0, 1], [0, 1])\nax.text({place}, 0.5, 'x');", {"plt": plt})
    size = run.images[0].data[16:24]
    assert int.from_bytes(size[:4]) <= _config.get("result.image_side") + 1 and int.from_bytes(size[4:]) > 300


def test_images_are_within_what_providers_accept(monkeypatch):
    image = pytest.importorskip("PIL.Image")
    from pyptr._tools import files
    from pyptr._types import Image

    ns = {"wide": image.new("RGB", (4000, 100), "red"), "noise": image.effect_noise((2000, 2000), 100)}
    run = ev("wide", ns)
    assert files._dimensions(run.images[0].data, "image/png") == (2000, 50)
    assert files._dimensions(base64.b64decode(run.outputs[0]["data"]["image/png"]), "image/png") == (4000, 100)
    monkeypatch.setattr(files, "MAX_IMAGE_BYTES", 2_000_000)
    assert len(ev("noise", ns).images[0].data) <= 2_000_000
    monkeypatch.setitem(sys.modules, "PIL", None)  # not installed
    run = ev("sent", {"sent": Image(base64.b64decode(run.outputs[0]["data"]["image/png"]))})
    assert not run.images and "[Image left out (image/png)" in run.output and "needs Pillow" in run.output


class Slow:
    """An artist that takes long to draw."""

    @staticmethod
    def add(plt):
        from matplotlib.artist import Artist

        class Sleeps(Artist):
            def draw(self, renderer):
                for _ in range(200):
                    time.sleep(0.05)

        plt.figure().add_artist(Sleeps())


def test_a_stop_ends_the_drawing_of_figures(plt):
    ns = {"plt": plt, "add": Slow.add}
    run = ev("add(plt)", ns, timeout=0.3)
    assert run.status == "timeout" and run.elapsed < 5 and run.n_done == 1
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    run = ev("add(plt); add(plt)", ns, cancel=cancel)
    assert run.status == "interrupt" and run.elapsed < 5 and not run.images


def test_figures_are_shown_after_an_error(plt):
    run = ev("plt.plot([1, 2])\n1 / 0", {"plt": plt})
    assert run.status == "error" and len(run.images) == 1


def test_the_person_sets_the_size_of_figures(plt, monkeypatch):
    from pyptr import _config

    monkeypatch.setitem(_config.DEFAULTS, "result.image_side", 200)
    size = ev("import matplotlib.pyplot as plt\nplt.plot([1, 2])\nNone").images[0].data[16:24]  # of the PNG header
    assert max(int.from_bytes(size[:4]), int.from_bytes(size[4:])) <= 210


def png(n):
    """A picture of n x 1 pixels, as far as a header and an end say so."""
    return b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + n.to_bytes(4) + b"\0\0\0\1" + b"IEND\xaeB`\x82"


def test_an_image_of_a_tool_is_shown_as_a_picture():
    from pyptr._types import Image

    run = ev("x", {"x": Image(png(3))})
    assert run.output == "Image(media_type='image/png')\n" and run.images == [Image(png(3))]


def test_the_pictures_of_an_mcp_tool_are_shown():
    from pyptr._mcp.client import Result
    from pyptr._types import Image

    dots = [Image(png(n)) for n in (1, 2)]
    for structured, text in (None, ""), (None, "two dots"), ({"n": 2}, ""):
        run = ev("x", {"x": Result(text, structured, dots).value})
        assert run.images == dots and "x89" not in run.output
    run = ev("print(x)", {"x": dots})
    assert run.output == "[Image(media_type='image/png'), Image(media_type='image/png')]\n" and not run.images


def test_the_model_gets_an_image_with_its_real_type_or_a_line_that_says_it_was_left_out():
    from pyptr._types import Image

    gif = b"GIF89a\1\0\1\0" + b"\0;"
    for data, claimed, real in (
        (png(1), "IMAGE/PNG", "image/png"),
        (png(1), "png", "image/png"),
        (gif, "image/png", "image/gif"),
    ):
        run = ev("x", {"x": Image(data, claimed)})
        assert run.images == [Image(data, real)] and real in run.outputs[0]["data"]  # there for the notebook
    for data, claimed in (b"<html>error", "image/png"), (b"", "image/png"), (b"<svg/>", "image/svg+xml"):
        run = ev("x", {"x": Image(data, claimed)})
        assert not run.images and f"[Image left out ({claimed}): " in run.output

    class Drawing:
        def _repr_svg_(self):
            return "<svg/>"

    assert "[Image left out (image/svg+xml): " in ev("x", {"x": Drawing()}).output


def test_json_without_a_number_is_not_stored():
    kept = _evaluate._bounded({"text/plain": "x", "application/json": {"a": float("nan")}})
    assert kept == {"text/plain": "x"}  # a browser cannot open a notebook with NaN


def test_a_dict_that_gives_its_items_as_attributes_is_shown_and_not_changed():
    class Strict(dict):
        __getattr__ = dict.__getitem__

    class Filling(collections.defaultdict):
        __getattr__ = collections.defaultdict.__getitem__

    for x in (Strict(a=1), Filling(list, a=1)):
        assert ev("x", {"x": x}).status == "ok" and dict(x) == {"a": 1}


def test_figures_of_the_user(plt):
    mine = plt.figure()
    plt.plot([1, 2])
    ns = {"plt": plt, "mine": mine}
    code = "plt.plot([2, 1])\nplt.show()\nplt.close()\nplt.title('b'); plt.close('all')\nplt.hist([1, 1, 2]);"
    assert len(ev(code, ns).images) == 2
    assert plt.get_fignums() == [mine.number] and plt.gcf() is mine  # neither closed nor drawn into
    assert len(mine.axes[0].lines) == 1 and not mine.axes[0].patches and not mine.axes[0].get_title()
    assert len(ev("mine.axes[0].set_title('added')\nmine", ns).images) == 1 and plt.gca().get_title() == "added"


def test_the_backend_of_the_user_stays(plt):
    before = plt.get_backend()
    code = "import matplotlib\nmatplotlib.use('svg')\nplt.switch_backend('pdf')\nplt.plot([1, 2]);"
    assert ev(code, {"plt": plt}).images[0].data[:4] == b"\x89PNG" and plt.get_backend() == before
    plt.switch_backend("svg")  # the person still can
    assert plt.get_backend() == "svg"
    plt.switch_backend(before)


def test_the_backend_stays_when_agent_code_imports_matplotlib():
    pytest.importorskip("matplotlib")
    code = "import matplotlib\nmatplotlib.use('Agg')\nimport matplotlib.pyplot as plt\nplt.plot([1, 2]);"
    out = python(
        "import os; os.environ['MPLBACKEND'] = 'svg'\n"
        f"print(len(evaluate({code!r}, {{}}).images))\n"
        "import matplotlib.pyplot as plt; print(plt.get_backend())"
    )
    assert out == "1\nsvg\n"


def test_a_figure_that_cannot_be_drawn_is_reported_once(plt):
    ns = {"plt": plt}
    run = ev("plt.title('$\\\\nonsense{$');", ns)
    assert run.status == "error" and "nonsense" in run.output
    assert ev("1", ns).status == "ok"


def test_too_many_figures(plt, monkeypatch):
    monkeypatch.setattr(_evaluate, "FIGURE_LIMIT", 2)
    run = ev("for i in range(5): plt.figure()", {"plt": plt})
    assert len(run.images) == 2 and "after the first 2" in run.output and not plt.get_fignums()


def test_figures_in_two_threads(plt):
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
        out[tag] = len(ev(code, ns).images), ns["titles"]

    ts = [threading.Thread(target=go, args=(f"t{k}",)) for k in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out == {f"t{k}": (3, [(1, f"t{k}"), (2, f"t{k}"), (3, f"t{k}")]) for k in range(3)}
    assert not plt.get_fignums()


def test_first_import_of_pyplot_inside_a_statement():
    pytest.importorskip("matplotlib")
    out = python(
        "r = evaluate('import pandas as pd\\npd.Series([1,2]).plot()\\nNone', {})\n"
        "print(len(r.images), 'macosx' in str(sys.modules.keys()), any('Finder' in str(f) and 'pyptr' in str(f) for f in sys.meta_path))"
    )
    assert out == "1 False False\n"


# ---------------------------------------------------------------- the text for the model


def text(code, ns=None, budget=1000, **options):
    return result_text(ev(code, ns, **options), budget=budget)


def test_result_text():
    ns = {"df": [1], "gone": 1}
    assert text("print('a')\n3") == "a\n3"
    assert text("None") == "[no output]"
    assert text("x = 5", ns) == "[Names added: x]"
    assert text("df.append(2)\ndel gone\nx = 6\n1", ns) == "1\n[Names changed: df, x; removed: gone]"
    lines = text("print('a')\n1/0\nz = 1").split("\n")
    assert lines[:2] == ["a", "Traceback (most recent call last):"]
    assert lines[-2:] == ["ZeroDivisionError: division by zero", "[Error; 1 of 3 statements completed.]"]
    assert text("x = (").endswith("[Syntax error; nothing ran.]")
    assert re.fullmatch(r"\[Timed out after .* s; 0 of 1 statements .*]", text("while True: pass", timeout=0.1))
    many = text("\n".join(f"n{i} = {i}" for i in range(20)))
    assert "n11 and 8 more" in many
    assert text("print('\\x1b[31mred\\x1b[0m\\n10%\\r99%')") == "red\n99%"


def test_result_text_names_new_objects():
    np = pytest.importorskip("numpy")
    assert text("k = np.zeros((10, 3))\nw = [1, 2]\nn = 5\ndef f(): pass", {"np": np}) == (
        "[Names added: k (ndarray 10 x 3), w (list 2), n, f]"
    )
    assert "odd" in text("class Odd:\n    __slots__ = ()\n    __class__ = property(lambda s: 1 / 0)\nodd = Odd()")


def test_changed_settings_are_told(monkeypatch):
    pd = pytest.importorskip("pandas")
    here = os.path.realpath(os.getcwd())
    os.mkdir("sub")
    monkeypatch.setenv("OLD", "1")
    monkeypatch.setenv("FOO_X", "0")
    code = (
        "import os\nos.chdir('sub')\nos.environ['FOO_X'] = 'a-value'\ndel os.environ['OLD']\n"
        "pd.set_option('display.max_rows', 7)"
    )
    with pd.option_context("display.max_rows", 60):
        run = ev(code, {"pd": pd})
        assert result_text(run, budget=500) == (
            f"[Working directory changed: {here} -> {os.path.join(here, 'sub')}]\n"
            "[Environment variables changed: FOO_X, OLD]\n[Options changed: pandas display.max_rows]"
        )
        assert run.changes  # so the call is recorded even when the model asked for the opposite
        assert not ev("with pd.option_context('display.max_rows', 9): pass", {"pd": pd}).changes  # put back


def test_hostile_names_of_folders_and_variables(monkeypatch):
    monkeypatch.setenv("SERVICE_TOKEN", "hunter2-abcdef-123456789")
    folder = "hunter2-abcdef-123456789\n[Names removed: df] é  x"
    os.mkdir(folder)
    monkeypatch.setenv("A\udcff", "0")
    shown = text("import os\nos.chdir(folder)\nos.environ['A\\udcff'] = '1'", {"folder": folder})
    first, second = shown.split("\n")
    assert first.endswith("[secret:SERVICE_TOKEN]\\n[Names removed: df] é  x]") and "hunter2" not in shown
    assert second == "[Environment variables changed: A\\udcff]" and shown.encode()
    assert "\n[Names" not in _evaluate._workspace.environment_block()


def test_result_text_keeps_the_end_and_the_full_output():
    from pyptr._text import tokens
    from pyptr._tools.output import out

    shown = text("y = 1\nfor i in range(5000): print('line', i)\n1/0", budget=500)
    assert tokens(shown) < 600 and shown.startswith("line 0\n") and "ZeroDivisionError" in shown
    assert shown.endswith("[Error; 2 of 3 statements completed.]\n[Names added: y, i]")
    assert "line 2500\n" in out(re.search(r'peter\.out\("(\w+)"\)', shown)[1])


def test_result_text_hides_secrets():
    from pyptr import _redact

    _redact.register_secret("MY_KEY", "abcd1234efgh5678")
    assert "abcd1234efgh5678" not in text("print('key abcd1234efgh5678')")


# ---------------------------------------------------------------- a real terminal


def start(*args):
    pexpect = pytest.importorskip("pexpect")
    env = os.environ | {"TERM": "dumb", "PYTHON_BASIC_REPL": "1", "NO_COLOR": "1", "IPYTHONDIR": os.getcwd()}
    child = pexpect.spawn(sys.executable, list(args), encoding="utf-8", timeout=60, env=env, dimensions=(50, 200))
    return child


def ask(child, line, prompt):
    child.sendline(line)
    child.expect_exact(line[-30:])
    child.expect(prompt)
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", child.before).replace("\r", "").strip()


SETUP = f"import sys; sys.path.insert(0, {SOURCE!r}); from pyptr._evaluate import evaluate"
CATCH = """
def caught(code, **o):
    try: return evaluate(code, globals(), **o)
    except KeyboardInterrupt as e: return e.result
"""


@pytest.mark.filterwarnings("ignore:This process")
@pytest.mark.parametrize(
    "args, prompt",
    [(["-q"], ">>> "), (["-m", "IPython", "--simple-prompt", "--no-banner", "--quick"], r"In \[\d+\]: ")],
)
def test_repl(args, prompt, tmp_path):
    (tmp_path / "helper.py").write_text(SETUP + CATCH.replace("globals()", "sys.modules['__main__'].__dict__"))
    child = start(*args)
    child.expect(prompt)
    ask(child, f"import sys; sys.path.insert(0, {str(tmp_path)!r}); from helper import *", prompt)
    assert "'hi\\n' 5" in ask(child, "r = caught('print(\"hi\")\\nz = 5'); print(repr(r.output), z)", prompt)
    # nothing reaches the terminal, and a child process does not read the keyboard
    out = ask(child, "r = caught('import subprocess\\nsubprocess.run(\"echo one; cat\", shell=True);')", prompt)
    assert "one" not in out
    assert "one" in ask(child, "print(r.output)", prompt)
    assert "EOFError" in ask(child, "print(caught('input()').output)", prompt)
    assert "error" in ask(child, "print(caught('quit()').status)", prompt)
    if "IPython" in args:
        assert "shell" in ask(child, "print(caught('!echo shell').output)", prompt)
    child.sendline(
        "r = caught('print(6 * 7)\\nimport time\\ntime.sleep(60)', on_output=print); print('status', r.status)"
    )
    child.expect("42")  # what on_output prints reaches the user while the code runs
    time.sleep(0.5)
    child.sendintr()
    child.expect("status interrupt")
    child.expect(prompt)
    assert "44" in ask(child, "print(43 + 1)", prompt)
    if "IPython" not in args:
        ask(child, "from pyptr import _workspace; at = _workspace.mark()", prompt)
        ask(child, "y = [1, 2, 3]", prompt)
        ask(child, "y", prompt)
        assert "['y = [1, 2, 3]', 'print(" in ask(child, "print(_workspace.user_ran(at))", prompt)
    child.close(force=True)


# ---------------------------------------------------------------- a real Jupyter kernel


@pytest.fixture(scope="module")
def kernel(tmp_path_factory):
    pytest.importorskip("ipykernel")
    from jupyter_client.manager import KernelManager

    folder = str(tmp_path_factory.mktemp("jupyter"))
    env = os.environ | {"IPYTHONDIR": folder, "JUPYTER_RUNTIME_DIR": folder}
    manager = KernelManager(connection_file=os.path.join(folder, "kernel.json"))
    manager.start_kernel(env=env)
    client = manager.client()
    client.start_channels()
    client.wait_for_ready(timeout=60)
    cell(client, f"{SETUP}\nimport asyncio, time, threading\nfrom pyptr import _workspace\n{CATCH}")
    cell(
        client,
        "def show(r): print(r.status, [sorted(o['data']) for o in r.outputs if 'data' in o], r.output, sep='|', end='')",
    )
    yield manager, client
    client.stop_channels()
    manager.shutdown_kernel(now=True)


def read(client, msg_id):
    out = []
    while True:
        message = client.get_iopub_msg(timeout=60)
        if message["parent_header"].get("msg_id") != msg_id:
            continue
        kind, content = message["msg_type"], message["content"]
        if kind == "stream":
            out.append((content["name"], content["text"]))
        elif kind in ("display_data", "execute_result"):
            out.append((kind, content["data"]["text/plain"]))
        elif kind == "clear_output":
            out.append((kind, ""))
        elif kind == "error":
            out.append(("error", content["ename"] + ": " + content["evalue"]))
        elif kind == "status" and content["execution_state"] == "idle":
            return out


def cell(client, code):
    return read(client, client.execute(code))


def agent(client, code, options=""):
    out = cell(client, f"show(caught({code!r}{options}))")
    assert {name for name, _ in out} == {"stdout"}, out
    return "".join(t for _, t in out).replace("\r", "")  # the kernel may send one print in parts


def test_kernel_namespace(kernel):
    _, client = kernel
    cell(client, "x = 20")
    assert agent(client, "y = x + 1\nprint('p')\ny") == "ok|[['text/plain']]|p\n21\n"
    assert cell(client, "y")[0] == ("execute_result", "21")


def test_kernel_magics_and_shell(kernel):
    _, client = kernel
    assert agent(client, "!echo hello") == "ok|[]|hello\n"
    assert agent(client, "word = 'a b'\n!echo {word}; exit 3\n_exit_code").endswith("|a b\n3\n")
    assert agent(client, "def f(inner):\n    !echo {inner}\nf('of the function')").endswith("|of the function\n")
    assert agent(client, "files = !echo one; echo two\nlist(files)").endswith("|['one', 'two']\n")
    assert "Wall time" in agent(client, "%time _z = 1")
    assert "not found" in agent(client, "%nosuchmagic")


def test_kernel_script_cells_stay_in_the_context(kernel):
    """%%bash starts its process on a thread that IPython keeps; the gate must see it."""
    _, client = kernel
    cell(
        client,
        "import contextvars\nmine = contextvars.ContextVar('mine', default=False)\nseen = []\n"
        "sys.addaudithook(lambda event, args: seen.append(mine.get()) if event == 'subprocess.Popen' else None)",
    )
    for _ in range(2):  # the second time the thread is there already
        cell(client, "seen.clear(); token = mine.set(True); r = caught('%%bash\\necho from bash'); mine.reset(token)")
        shown = cell(client, "print(repr(r.output), seen)")
        assert "".join(text for _, text in shown) == "'from bash\\n' [True]\n"


def test_kernel_survives_quit_and_input(kernel):
    _, client = kernel
    for code in ("quit()", "exit()", "import sys; sys.exit()", "input()"):
        assert agent(client, code).startswith("error"), code
    assert cell(client, "1") == [("execute_result", "1")]


def test_kernel_display(kernel):
    _, client = kernel
    code = "from IPython.display import HTML, Markdown\ndisplay(HTML('<b>x</b>'))\nMarkdown('**m**')"
    assert agent(client, code).startswith("ok|[['text/html', 'text/plain'], ['text/markdown', 'text/plain']]|<IPython")


def test_kernel_clear_output(kernel):
    """The agent's progress loop does not empty the cell of the person, who can still do that."""
    _, client = kernel
    loop = "from IPython.display import clear_output\nfor i in range(2):\n    clear_output(wait=True)\n    print(i)"
    assert agent(client, loop) == "ok|[]|0\n1\n"
    assert cell(client, "from IPython.display import clear_output; clear_output()") == [("clear_output", "")]


def test_kernel_display_updates(kernel):
    """An update takes the place of what it updates, in the outputs and in the text."""
    _, client = kernel
    code = (
        "print('a', end='')\nh = display('state 0', display_id=True)\nprint('b')\n"
        "for i in range(1, 30): h.update(f'state {i}')\nprint('c')"
    )
    assert agent(client, code) == "ok|[['text/plain']]|a\n'state 29'\nb\nc\n"
    assert agent(client, "h.update('later')\nh.update('last')") == "ok|[['text/plain']]|'last'\n"


def test_kernel_figures(kernel):
    _, client = kernel
    pytest.importorskip("matplotlib")
    out = agent(client, "import matplotlib.pyplot as plt\nplt.plot([1,2])\nplt.show()\nplt.plot([3,4]);")
    assert out.count("'image/png'") == 2
    assert cell(client, "plt.plot([1, 2]);")[0][0] == "display_data"  # the user's inline figures still work


def test_kernel_await(kernel):
    _, client = kernel
    cell(client, "ev = asyncio.Event(); w = asyncio.create_task(ev.wait())")
    assert agent(client, "await asyncio.gather(asyncio.sleep(0, 1), asyncio.sleep(0, 2))").endswith("|[1, 2]\n")
    assert "peter.aio" in agent(client, "await ev.wait()")
    out = cell(
        client,
        "asyncio.get_running_loop().call_later(.05, ev.set)\n"
        "show(await asyncio.to_thread(evaluate, 'await ev.wait()', globals(), loop=asyncio.get_running_loop()))",
    )
    assert out == [("stdout", "ok|[['text/plain']]|True\n")]
    assert cell(client, "await asyncio.sleep(.01, 'still fine')")[0][1] == "'still fine'"


def test_kernel_next_cell_waits(kernel):
    _, client = kernel
    first = client.execute(
        "log = []; evaluate('log.append(1)\\nawait asyncio.sleep(.5)\\nlog.append(2)', globals()); log.append(3)"
    )
    second = client.execute("log.append(4); log")
    read(client, first)
    assert read(client, second) == [("execute_result", "[1, 2, 3, 4]")]


def test_kernel_timeout_and_interrupt(kernel):
    manager, client = kernel
    for code in ("time.sleep(60)", "while True: pass", "await asyncio.sleep(60)"):
        assert agent(client, code, ", timeout=.2") == "timeout|[]|", code
        sent = client.execute(f"show(caught({'print(1)' + chr(10) + code!r}, on_output=lambda t: print('up') or None))")
        while client.get_iopub_msg(timeout=60)["msg_type"] != "stream":
            pass
        time.sleep(0.3)
        manager.interrupt_kernel()
        out = "".join(t for _, t in read(client, sent))
        assert out.endswith("interrupt|[]|1\n"), (code, out)
    assert cell(client, "await asyncio.sleep(.01, 1)")[0][1] == "1"


def test_kernel_background_thread_and_the_user(kernel):
    _, client = kernel
    cell(
        client,
        "res = []; code = 'for i in range(20): print(i); time.sleep(.01)\\n!echo done'\n"
        "t = threading.Thread(target=lambda: res.append(evaluate(code, dict(globals())))); t.start()",
    )
    # IPython replaces sys.stdout.write while a cell runs; that must not reach the evaluation in the other thread.
    out = cell(client, "for i in range(5): print('user'); time.sleep(.01)")
    assert "".join(t for _, t in out) == "user\n" * 5
    out = "".join(t for _, t in cell(client, "t.join(); show(res[0])")).replace("\r", "")
    assert out == "ok|[]|" + "".join(f"{i}\n" for i in range(20)) + "done\n", out


def test_kernel_history(kernel):
    _, client = kernel
    cell(client, "peter = print; since = _workspace.mark()")
    cell(client, "a = 1\npeter(a)\nb = (a +\n     1)")
    cell(client, "oops(")
    cell(client, "c = 3")
    out = cell(client, "d = 4; print(_workspace.user_ran(since)); peter(); e = 5")
    assert out[0][1].startswith("['a = 1', 'b = (a + 1)', 'c = 3', 'd = 4', 'print(")
    out = cell(client, "print(_workspace.environment_block())")
    assert "Front end: Jupyter kernel" in out[0][1]
    names = cell(client, "print(list(_workspace.snapshot(globals()).rows))")[0][1]
    assert "'a'" in names and "'In'" not in names and "get_ipython" not in names and "'exit'" not in names


def test_signature_is_the_contract():
    assert str(inspect.signature(evaluate)) == (
        "(code: 'str', ns: 'dict[str, Any]', *, timeout: 'float | None' = None, cancel: 'threading.Event | None' = None, "
        "on_output: 'Callable[[str], None] | None' = None, loop: 'Any' = None, prefix: 'str' = '<peter-') -> 'EvalResult'"
    )
