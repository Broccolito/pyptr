"""Run: pytest --basetemp=<folder outside the system temp folder> test_gate.py"""

import ast
import linecache
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import gate as G
import pytest
from gate import Gate, Refused, unseen


@pytest.fixture
def box(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / "other/data.csv").write_text("theirs")
    monkeypatch.chdir(root)
    return root


def run(code, root, mode="auto", answer=None, approved=False, ns=None):
    """What the evaluator will do. `answer`: a bool, a function, or None for nobody there."""
    asked = []

    def ask(op):
        asked.append(op)
        return answer(op) if callable(answer) else answer

    ns = {} if ns is None else ns
    tree = ast.parse(code)
    name = f"<pyptr {id(tree)}>"
    linecache.cache[name] = (len(code), None, code.splitlines(True), name)
    g = Gate(root, mode, None if answer is None else ask, approved=approved)
    g.asked, g.error = asked, None
    with g:
        try:
            g.read(tree, ns)
            exec(compile(tree, name, "exec"), ns)
        except BaseException as e:
            g.error = e
    return g


def tree_of(root):
    out = {}
    for p in sorted(Path(root).rglob("*")):
        if ".pyptr" not in p.parts:
            out[str(p.relative_to(root))] = os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
    return out


# ---- undo ----


@pytest.mark.parametrize("code", [
    "open('a.txt','w').write('new')",
    "open('a.txt','a').write('more')",
    "f=open('a.txt','r+'); f.write('X'); f.close()",
    "import os; os.truncate('a.txt', 1)",
    "import os; fd=os.open('a.txt', os.O_RDWR); os.ftruncate(fd, 0); os.close(fd)",
    "import os; os.remove('a.txt')",
    "import os; os.chmod('a.txt', 0o600)",
    "import os; os.rename('a.txt', 'z.txt')",
    "import os; os.rename('a.txt', 'z.txt'); os.rename('z.txt', 'y.txt'); open('y.txt','a').write('more')",
    "import os; os.replace('a.txt', 'b.txt')",
    "import os; open('t','w').write('new'); os.replace('t', 'a.txt')",
    "import os; os.rename('a.txt','t'); os.rename('b.txt','a.txt'); os.rename('t','b.txt')",
    "import os; os.rename('d', 'e'); open('e/x','w').write('new'); open('e/n','w').write('new')",
    "import shutil; shutil.rmtree('d')",
    "import shutil, os; shutil.rmtree('d'); os.mkdir('d'); open('d/x','w').write('new')",
    "import os; os.remove('a.txt'); os.mkdir('a.txt'); open('a.txt/in','w').close()",
    "import os; os.makedirs('p/q/r'); open('p/q/r/f','w').close()",
    "import os; os.symlink('a.txt','l2'); os.remove('link')",
    "open('link','w').write('through the link')",
    "import shutil; shutil.move('a.txt','d/a.txt'); shutil.copytree('d','d2')",
    "import pathlib; p=pathlib.Path('a.txt'); p.write_text('x'); p.unlink(); p.write_text('y')",
    "import zipfile; z=zipfile.ZipFile('a.zip','w'); z.write('a.txt'); z.close(); zipfile.ZipFile('a.zip').extractall('d')",
    "import subprocess; subprocess.run(['sed','-i.bak','s/old/new/','a.txt'])",
    "import subprocess; subprocess.run('cp b.txt a.txt; mv b.txt c.txt', shell=True)",
    "import os; os.system('echo hi > a.txt; echo x > new.txt')",
    "import sqlite3; c=sqlite3.connect('n.sqlite'); c.execute('create table t(a)'); c.close()",
    "import os\ntry: os.rename('nope','a.txt')\nexcept OSError: pass\nopen('a.txt','a').write('x')",
    "import fileinput\nfor l in fileinput.input('a.txt', inplace=True): print(l.upper())",
])
def test_undo_and_redo(box, code):
    (box / "a.txt").write_text("old a")
    (box / "b.txt").write_text("old b")
    (box / "d/s").mkdir(parents=True)
    (box / "d/x").write_text("old x")
    (box / "d/s/y").write_text("old y")
    (box / "link").symlink_to("b.txt")
    before = tree_of(box)
    g = run(code, box)
    assert g.error is None and g.changes
    after = tree_of(box)
    rows, redo = g.journal.undo()
    assert not [r for r in rows if r[1].startswith("not")], rows
    assert tree_of(box) == before
    rows, _ = redo.undo()
    assert tree_of(box) == after


def test_undo_keeps_mode_and_time(box):
    (box / "a.sh").write_text("x")
    os.chmod("a.sh", 0o750)
    os.utime("a.sh", (1e9, 1e9))
    run("open('a.sh','w').write('y')", box).journal.undo()
    st = os.stat("a.sh")
    assert (st.st_mode & 0o777, st.st_mtime) == (0o750, 1e9)


def test_undo_leaves_later_edits_alone(box):
    (box / "a.txt").write_text("old")
    g = run("open('a.txt','w').write('agent')", box)
    (box / "a.txt").write_text("the user's own edit")
    assert g.journal.undo()[0] == [(str(box / "a.txt"), "not restored (changed since)")]
    g.journal.undo(force=True)
    assert (box / "a.txt").read_text() == "old"


def test_delete_that_failed_leaves_nothing(box):
    (box / "a.txt").write_text("old")
    os.chmod(box, 0o500)
    try:
        g = run("import os\ntry: os.remove('a.txt')\nexcept OSError: pass", box, ns={})
    finally:
        os.chmod(box, 0o700)
    assert g.changes == []


def test_a_kept_link_is_not_changed_by_a_later_write(box):
    (box / ".pyptr").mkdir()
    (box / "a.txt").write_text("old")
    code = """import os
name = 'a' + chr(46) + 'txt'
os.chmod('.', 0o500)
try: os.remove(name)
except OSError: pass
os.chmod('.', 0o700)
open(name, 'w').write('new')"""
    g = run(code, box)
    g.journal.undo()
    assert (box / "a.txt").read_text() == "old"


def test_secrets_and_databases_are_not_kept(box):
    (box / ".env").write_text("KEY=1")
    (box / "x.sqlite").write_text("db")
    g = run("open('.env','w').close(); open('x.sqlite','w').close()", box, answer=True)
    assert {(k, os.path.basename(p), w) for k, p, w in g.changes} == {
        ("changed", ".env", "may hold secrets"), ("changed", "x.sqlite", "a database")}
    assert not (box / ".pyptr/undo").exists()


# ---- compiled writers ----


@pytest.mark.parametrize("lib,code", [
    ("pyarrow", "import pyarrow as pa, pyarrow.parquet as pq; pq.write_table(pa.table({'a':[2]}), 'out/x.parquet')"),
    ("pandas", "import pandas as pd; pd.DataFrame({'a':[2]}).to_parquet('out/x.parquet')"),
    ("polars", "import polars as pl; pl.DataFrame({'a':[2]}).write_parquet('out/x.parquet')"),
    ("polars", "import polars as pl; name='x'; pl.DataFrame({'a':[2]}).write_csv(f'out/{name}.parquet')"),
    ("h5py", "import h5py, pathlib; h5py.File(pathlib.Path('out')/'x.parquet','w').close()"),
    ("duckdb", "import duckdb; duckdb.sql(\"copy (select 1) to 'out/x.parquet'\")"),
    ("h5py", "import h5py; h5py.File(target,'w').close()"),
])
def test_named_files_of_compiled_writers_are_kept(box, lib, code):
    pytest.importorskip(lib)
    (box / "out").mkdir()
    (box / "out/x.parquet").write_text("old")
    g = run(code, box, ns={"target": str(box / "out/x.parquet")})
    assert g.error is None
    assert ("changed", str(box / "out/x.parquet"), "") in g.changes
    g.journal.undo()
    assert (box / "out/x.parquet").read_text() == "old"


def test_unnamed_change_is_reported(box):
    pytest.importorskip("h5py")
    (box / "x.h5").write_text("old")
    g = run("import h5py; h5py.File(chr(120)+chr(46)+'h5','w').close()", box)
    assert g.changes == [("changed", str(box / "x.h5"), "it was not kept")]


def test_new_file_of_a_compiled_writer_is_removed(box):
    pytest.importorskip("h5py")
    g = run("import h5py; h5py.File('new.h5', 'w').close()", box)
    assert g.changes == [("created", str(box / "new.h5"), "")]
    g.journal.undo()
    assert not (box / "new.h5").exists()


def test_undo_never_removes_what_a_partial_scan_missed(box, monkeypatch):
    monkeypatch.setattr("undo_files.SCAN_MAX", 10)
    for d in "abc":
        (box / d).mkdir()
        for i in range(9):
            (box / d / f"f{i}").write_text("mine")
    before = tree_of(box)
    first, second, last = (e.name for e in os.scandir(box))  # the scan stops before it reads `last`
    g = run(f"import os; os.system('rm {first}/f* {second}/f*')", box)
    assert not list((box / first).iterdir())
    g.journal.undo()
    assert tree_of(box).items() >= {k: v for k, v in before.items() if k[0] == last}.items()


def test_undo_never_removes_a_file_somebody_else_made(box):
    def user_saves():
        subprocess.run(["sh", "-c", "echo mine > notes.txt"], cwd=box)

    with G.ungated():
        g = run("user_saves()", box, ns={"user_saves": lambda: in_other_context(user_saves)})
    assert [c[0] for c in g.changes] == ["created"]
    g.journal.undo()
    assert (box / "notes.txt").read_text() == "mine\n"


def in_other_context(function):
    import contextvars

    contextvars.Context().run(function)


# ---- the gate ----

OUT = "'../other/data.csv'"


@pytest.mark.parametrize("code", [
    f"import os; os.remove({OUT})",
    f"import os; getattr(os, 're'+'move')({OUT})",
    f"eval(\"__import__('os').unlink\")({OUT})",
    f"exec(\"import posix; posix.remove({OUT})\")",
    f"import importlib; importlib.import_module('posix').__dict__['unlink']({OUT})",
    f"import pathlib; list(map(pathlib.Path.unlink, [pathlib.Path({OUT})]))",
    "import shutil; shutil.rmtree('../other')",
    "import shutil; shutil.rmtree('../other', ignore_errors=True)",
    f"import os; os.rename({OUT}, 'here.csv')",
    f"import shutil; shutil.move({OUT}, 'here.csv')",
    "import os; os.system('rm ../other/data.csv')",
    f"import subprocess; subprocess.run(['rm', {OUT}])",
    "import subprocess; subprocess.run('cd .. && rm -rf other', shell=True)",
    "import os; os.popen('rm -f ../other/*.csv').read()",
    f"import os; os.posix_spawn('/bin/rm', ['rm', {OUT}], os.environ)",
    f"import asyncio\nasync def f(): await asyncio.create_subprocess_exec('rm', {OUT})\nasyncio.run(f())",
    f"import threading, os; t=threading.Thread(target=os.remove, args=({OUT},)); t.start(); t.join()",
    f"import os\nfrom concurrent.futures import ThreadPoolExecutor as P\nwith P(2) as p: list(p.map(os.remove, [{OUT}]))",
    f"import asyncio, os\nasync def f(): await asyncio.to_thread(os.remove, {OUT})\nasyncio.run(f())",
    f"import threading, os\nt=threading.Timer(0, os.remove, [{OUT}]); t.start(); t.join()",
    f"import threading, os\ndef a():\n    t=threading.Thread(target=os.remove, args=({OUT},)); t.start(); t.join()\nt=threading.Thread(target=a); t.start(); t.join()",
    f"import os\ntry: os.remove({OUT})\nexcept: pass",
    "import os; os.chdir('..')",
])
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_asked_and_refused_however_spelled(box, code):
    other = tree_of(box.parent / "other")
    for answer in (None, False):
        g = run(code, box, answer=answer)
        time.sleep(0.02)
        assert g.refused and tree_of(box.parent / "other") == other
        assert len(g.asked) == (answer is False)
        assert g.refused[0].line.startswith("line ") or "thread" in code or "Pool" in code


def test_refusal_names_the_line_and_stops_there(box):
    g = run("x = 1\nimport shutil\nshutil.rmtree('../other')\nx = 2", box, answer=False, ns=(ns := {}))
    assert isinstance(g.error, Refused) and ns["x"] == 1
    assert str(g.error) == f"delete {box.parent / 'other'} (line 3: shutil.rmtree('../other')): the user said no"


def test_one_yes_covers_the_folder(box):
    for i in range(5):
        (box.parent / f"other/f{i}").touch()
    g = run("import shutil; shutil.rmtree('../other')", box, answer=True)
    assert len(g.asked) == 1 and not (box.parent / "other").exists()
    g.journal.undo()
    assert (box.parent / "other/data.csv").read_text() == "theirs"


def test_modes(box):
    (box / "a.txt").write_text("a")
    write, delete, outside = "open('a.txt','w').close()", "import os; os.remove('a.txt')", "open('../other/n','w').close()"
    read, read_out = "open('a.txt').read(); import os; os.listdir('..')", "open('../other/data.csv').read()"

    def asks(code, mode, **k):
        return len(run(code, box, mode, answer=False, **k).asked)

    assert [asks(read, m) for m in ("auto", "manual", "edits", "plan", "yolo")] == [0] * 5
    assert [asks(read_out, m) for m in ("auto", "manual", "edits", "yolo")] == [0, 1, 1, 0]
    assert [asks(write, m) for m in ("auto", "manual", "edits", "yolo")] == [0, 1, 0, 0]
    assert [asks(outside, m) for m in ("auto", "manual", "edits", "yolo")] == [0, 1, 1, 0]
    assert asks(delete, "edits") == 1
    assert run(write, box, "plan").refused and run("import os; os.system('make')", box, "plan").refused
    assert asks(write, "manual", approved=True) == 0
    assert asks("import os; os.remove('../other/data.csv')", "manual", approved=True) == 1
    assert asks("open('.env','w')", "auto") == 1 and asks("open('.env','w').close()", "yolo") == 0
    assert run("input('?')", box, "yolo", answer=True).refused
    assert run("import os; os.kill(os.getpid(), 9)", box, "yolo", answer=True).refused


def test_first_yes_in_manual_mode_approves_the_code(box):
    code = "import os\nfor i in range(9): open(f'f{i}','w').close()\nos.system('true > x')\nos.remove('../other/data.csv')"
    g = run(code, box, "manual", answer=True)
    assert [o.kind for o in g.asked] == ["write", "delete"]


def test_yes_to_all(box):
    code = "import os\nfor i in range(4): os.remove(f'../other/f{i}')"
    for reply, questions in ((True, 4), ("all", 1)):
        for i in range(4):
            (box.parent / f"other/f{i}").touch()
        assert len(run(code, box, answer=reply).asked) == questions


def test_undo_after_many_threads(box):
    for i in range(400):
        (box / f"f{i}").write_text(f"old {i}")
    before = tree_of(box)
    code = """import os
from concurrent.futures import ThreadPoolExecutor
def work(i):
    if i % 4 == 0: os.rename(f'f{i}', f'g{i}')
    elif i % 4 == 1: os.remove(f'f{i}')
    elif i % 4 == 2: open(f'f{i}', 'a').write('x')
    else:
        open(f't{i}', 'w').write('new'); os.replace(f't{i}', f'f{i}')
with ThreadPoolExecutor(16) as pool: list(pool.map(work, range(400)))"""
    g = run(code, box)
    assert g.error is None and len(g.changes) == 400
    rows, _ = g.journal.undo()
    assert tree_of(box) == before, [r for r in rows if r[1].startswith("not")]


def test_own_work_is_not_gated(box):
    code = "import os\nwith ungated(): os.remove('../other/data.csv')"
    assert not run(code, box, answer=False, ns={"ungated": G.ungated}).refused


def test_network_is_one_question(box):
    code = """import urllib.request, socket
for port in (9, 10):
    try: urllib.request.urlopen(f'http://localhost:{port}/x', timeout=1)
    except OSError: pass"""
    g = run(code, box, "manual", answer=True)
    assert [str(o).split(" (")[0] for o in g.asked] == ["net GET http://localhost:9/x"]
    assert run(code, box, "auto").error is None


def test_noise_does_not_ask(box, tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    env = {**os.environ, "MPLCONFIGDIR": str(tmp_path / "mpl"), "PYTHONPYCACHEPREFIX": "", "PYTHONPATH": os.path.dirname(__file__)}
    code = """
import sys, os
sys.path.insert(0, os.environ["PYTHONPATH"])
from test_gate import run
open("mine.py", "w").write("A = 1")
code = '''import sys; sys.path.insert(0, ".")
import mine
import matplotlib; matplotlib.use("agg")
import matplotlib.pyplot as plt, tempfile, joblib
plt.plot([1, 2])
with tempfile.TemporaryDirectory() as d: open(d + "/t", "w").close()
tempfile.TemporaryFile().close()
'''
g = run(code, os.getcwd(), "manual", answer=False)
print([str(o) for o in g.asked], repr(g.error), g.changes)
"""
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert out.stdout.strip() == "[] None []", out.stdout + out.stderr
    assert (tmp_path / "mpl").exists()


def test_user_threads_and_code_after_the_run_are_free(box):
    done = []
    go = threading.Event()
    t = threading.Thread(target=lambda: (go.wait(), os.remove("../other/data.csv"), done.append(1)))
    t.start()
    g = run("go.set(); t.join()", box, ns={"go": go, "t": t})
    assert done and not g.refused
    os.mkdir("../other/free")


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_thread_that_outlives_the_run_stays_gated(box):
    ns = {"go": threading.Event()}
    g = run("import threading, os\ndef f():\n    go.wait(); os.remove('../other/data.csv')\nt=threading.Thread(target=f); t.start()", box, answer=True, ns=ns)
    assert not g.refused
    ns["go"].set()
    ns["t"].join()
    assert g.refused and (box.parent / "other/data.csv").exists()


def test_two_gates_in_two_threads(box):
    results = {}

    def child(name, answer):
        results[name] = run(f"open('{name}','w').close(); import os; os.remove('../other/data.csv')", box, answer=answer)

    ts = [threading.Thread(target=child, args=(f"f{i}", False)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert all(len(g.refused) == 1 and len(g.asked) == 1 for g in results.values())


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_refused_forked_child_ends(box):
    code = """import os
pid = os.fork()
if pid == 0:
    try: os.remove('../other/data.csv')
    finally: getattr(os, '_ex' + 'it')(7)
status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])"""
    g = run(code, box, answer=True, ns=(ns := {}))
    assert g.error is None and ns["status"] == 126
    assert (box.parent / "other/data.csv").exists()


def test_ipython_shell_escape(box):
    pytest.importorskip("IPython")
    code = f"""import sys; sys.path.insert(0, {os.path.dirname(G.__file__)!r})
from test_gate import run
from IPython.core.interactiveshell import InteractiveShell
ip = InteractiveShell.instance()
run("ip.run_cell('!rm ../other/data.csv')", '.', answer=True, ns={{'ip': ip}})
print('END')"""
    env = {**os.environ, "IPYTHONDIR": str(box.parent / "ipython")}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60).stdout
    assert out.count("END") == 1 and "nobody can answer" in out
    assert (box.parent / "other/data.csv").exists()


def test_static_part(box):
    tree = ast.parse("import os\ndf.to_parquet('x')\nos._exit(1)\npd.read_csv('y')")
    assert unseen(tree) == {2: "df.to_parquet", 3: "os._exit"}
    code = "ran = 1\ndf.to_parquet('x')"
    for mode, asked in (("auto", 0), ("yolo", 0), ("manual", 1), ("plan", 0)):
        g = run(code, box, mode, answer=False, ns=(ns := {"df": type("D", (), {"to_parquet": print})}))
        assert len(g.asked) == asked and ("ran" in ns) == (mode in ("auto", "yolo"))
    assert "kill this process" in str(run("import os; os._exit(3)", box, "yolo", answer=True).error)


def test_import_installs_nothing():
    code = """import sys
seen = []
sys.addaudithook(lambda e, a: seen.append(e) if e == 'sys.addaudithook' else None)
import gate
print(seen)"""
    env = {**os.environ, "PYTHONPATH": os.path.dirname(G.__file__)}
    assert subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True).stdout == "[]\n"
