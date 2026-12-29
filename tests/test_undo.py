"""Undo and redo of names, objects changed in place, and files."""

from __future__ import annotations

import collections
import linecache
import os
import re
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path

import pytest

import pyptr._config as config
from pyptr import _undo as U
from pyptr._gate import Guard, Rules, armed, check_code, trusted
from pyptr._undo import CONFLICT_TEXT, Checkpoints, preimage

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
pl = pytest.importorskip("polars")
posix = pytest.mark.skipif(os.name == "nt", reason="uses POSIX commands")


@pytest.fixture(autouse=True)
def box(isolated, tmp_path, monkeypatch):
    """A project outside the temporary folder."""
    monkeypatch.setattr(config, "_session", {})
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
    return isolated


def setting(name, value):
    config.config(scope="session", **{name: value})


count = iter(range(10**6))


class Calls:
    """A session's python calls, as the tool makes them, in auto mode. `keep`: a folder for the files."""

    def __init__(self, keep=None, **ns):
        self.ns, self.undo, self.turn = ns, Checkpoints(), 0
        if keep:
            self.undo.keep(keep)

    def __call__(self, code, during=None, fails=None):
        self.turn += 1
        g = Guard("auto", Path.cwd(), Rules(), None, self.undo.save_file, self.undo.save_command)
        assert check_code(code, g, self.ns).action == "allow"
        name = f"<peter-{next(count)}>"
        linecache.cache[name] = (len(code), None, code.splitlines(True), name)
        id = self.undo.before(self.ns, code, label=code.splitlines()[0][:30], turn=self.turn)
        try:
            with armed(g):
                exec(compile(code, name, "exec"), self.ns)
        except Exception as error:
            assert fails and isinstance(error, fails), repr(error)
        self.notes = self.undo.after(self.ns, spawned=g.spawned)
        return id

    def rewind(self, to=None, **how):
        return self.undo.rewind(self.ns, to, **how)

    def redo(self, **how):
        return self.undo.redo(self.ns, **how)


# ---- objects


@dataclass
class Point:
    x: int
    tags: list = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Frozen:
    x: list


class Slotted:
    __slots__ = ("x",)

    def __init__(self, x):
        self.x = x


class Model:
    def __init__(self):
        self.coef = np.zeros(2)

    def fit(self, v):
        self.coef += v
        self.done = True


def frame():
    return pd.DataFrame({"a": [1, 2], "b": ["u", "v"]})


CASES = {
    "rebind": (lambda: 1, "x = 2"),
    "delete": (lambda: [1], "del x"),
    "list": (lambda: [1, 2], "x.append(3)"),
    "nested": (lambda: {"a": [1, {2}]}, "x['a'][1].add(3); x['b'] = 1"),
    "tuple": (lambda: ([1], 2), "x[0].append(2)"),
    "alias": (lambda: [[1]], "y = x[0]; y.append(2); del y"),
    "loop": (lambda: [{"a": 1}], "for r in x: r['a'] = 2\ndel r"),
    "ordered": (lambda: collections.OrderedDict(a=1, b=2), "x.move_to_end('a')"),
    "default": (lambda: collections.defaultdict(list), "x['k'].append(1)"),
    "deque": (lambda: collections.deque([1, 2], maxlen=2), "x.append(3)"),
    "set": (lambda: {1}, "x |= {2}"),
    "bytearray": (lambda: bytearray(b"ab"), "x[0] = 0"),
    "dataclass": (lambda: Point(1, [1]), "x.x = 5; x.tags.append(2); x.new = 1"),
    "frozen": (lambda: Frozen([1]), "x.x.append(2)"),
    "slots": (lambda: Slotted(1), "x.x = 2"),
    "object": (Model, "x.fit(np.ones(2))"),
    "np set": (lambda: np.arange(6.0), "x[2] = 9"),
    "np iadd": (lambda: np.arange(6.0), "x += 1"),
    "np view": (lambda: np.arange(6.0), "v = x[1:3]\nv[:] = 0\ndel v"),
    "np 2d F": (lambda: np.asfortranarray(np.arange(6.0).reshape(2, 3)), "x[1, 2] = 9"),
    "np strided": (lambda: np.arange(12)[::3], "x[1] = 9"),
    "np out": (lambda: np.arange(3.0), "np.exp(x, out=x)"),
    "np shuffle": (lambda: np.arange(60), "np.random.default_rng(0).shuffle(x)"),
    "np object": (lambda: np.array([1, "a"], dtype=object), "x[0] = 2"),
    "np sort": (lambda: np.array([3, 1.0]), "x.sort()"),
    "np scalar": (lambda: np.array(5.0), "x[...] = 1"),
    "np struct": (lambda: np.zeros(2, dtype=[("a", int)]), "x['a'] = 1"),
    "pd loc": (frame, "x.loc[0, 'a'] = 9"),
    "pd new": (frame, "x['c'] = 1"),
    "pd drop": (frame, "x.drop(columns='a', inplace=True)"),
    "pd columns": (frame, "x.columns = ['p', 'q']"),
    "pd index": (frame, "x.index.name = 'i'"),
    "pd del": (frame, "del x['a']"),
    "pd series": (lambda: pd.Series([1, 2]), "x[0] = 5"),
    "pd function": (frame, "def f(d): d['z'] = 1\nf(x)\ndel f"),
    "pd in dict": (lambda: {"d": frame()}, "x['d'].loc[0, 'a'] = 9"),
    "pd attrs": (frame, "x.attrs['k'] = 1"),
    "pl set": (lambda: pl.DataFrame({"a": [1, 2]}), "x[0, 'a'] = 9"),
    "pl columns": (lambda: pl.DataFrame({"a": [1, 2]}), "x.columns = ['b']"),
    "pl series": (lambda: pl.Series([1, 2]), "x[0] = 9"),
    "rng": (lambda: np.random.default_rng(1), "x.normal()"),
    "pd attrs array": (lambda: with_attrs(np.arange(3)), "x.loc[0, 'a'] = 9"),
    "np dates": (lambda: np.array(["2020-01-01"], dtype="M8[D]"), "x[0] = '2021-01-01'"),
    "np struct objects": (lambda: np.array([(1, "a")], dtype=[("n", int), ("o", object)]), "x['o'][0] = 'b'"),
    "np strings": (lambda: np.array(["a", "b"], dtype=np.dtypes.StringDType()), "x[0] = 'a longer text than before'"),
    "simple namespace": (lambda: types.SimpleNamespace(a=1), "x.a = 2; x.b = 3"),
    "class": (lambda: type("New", (), {"a": 1, "rows": [1]}), "x.a = 2; x.b = 3; x.rows.append(2)"),
}


def with_attrs(value):
    x = frame()
    x.attrs["k"] = value
    return x


def content(x):
    """A value that does not change with the object."""
    if isinstance(x, np.random.Generator):
        return repr(x.bit_generator.state)
    if isinstance(x, pd.DataFrame | pd.Series):
        return x.to_csv(), str(x.dtypes), repr(x.index), repr(x.attrs), x.index.name
    if isinstance(x, pl.DataFrame | pl.Series):
        return repr(x)
    if isinstance(x, np.ndarray):
        return x.tolist(), x.dtype, x.shape
    if isinstance(x, dict):
        return type(x), [(k, content(v)) for k, v in x.items()]
    if isinstance(x, list | tuple | collections.deque):
        return type(x), [content(v) for v in x]
    if isinstance(x, type):
        return content({k: v for k, v in vars(x).items() if k[:2] != "__"})
    if isinstance(x, Point | Model | types.SimpleNamespace):
        return content(vars(x))
    if isinstance(x, Slotted | Frozen):
        return content(x.x)
    return repr(x)


@pytest.mark.parametrize("case", CASES)
def test_undo_and_redo_of_an_object(case):
    make, code = CASES[case]
    x = make()
    calls = Calls(x=x, np=np, other=[1])
    before = content(x)
    calls(code)
    after = content(calls.ns.get("x"))
    assert after != before and calls.notes == []
    for _ in range(2):
        report = calls.rewind()
        assert report.restored == {"object x": "restored"} and not report.not_restored
        assert calls.ns["x"] is x and content(x) == before
        assert {k for k in calls.ns if k[0] != "_"} == {"x", "np", "other"}
        assert calls.redo().restored
        assert content(calls.ns.get("x")) == after


@pytest.mark.parametrize(
    "make",
    [
        lambda: [1, float("nan")],
        frame,
        lambda: np.array([1, np.nan]),
        lambda: pl.DataFrame({"a": [1.0, None]}),
        Model,
        lambda: Point(1),
        lambda: {1: {2}},
        lambda: pd.Series([1.0, np.nan]),
        lambda: np.array([1, None], dtype=object),
        lambda: with_attrs(np.arange(3)),
        lambda: np.array(["a", "b"], dtype=np.dtypes.StringDType()),
        lambda: Path("a/b"),
        lambda: pd.Timestamp("2020"),
        lambda: Point,
    ],
)
def test_reading_is_not_a_change(make):
    calls = Calls(x=make(), mystery=lambda x: None)
    calls("mystery(x)")
    assert calls.undo.list() == [] and str(calls.rewind()) == "Nothing to undo."


def test_names_are_restored_and_new_ones_removed():
    calls = Calls(rows=[1])
    calls("rows.append(2)\nn = len(rows)")
    assert calls.undo.list()[0]["objects"] == ["n", "rows"]
    report = calls.rewind()
    assert report.restored == {"object rows": "restored", "object n": "removed (created by the call)"}
    assert calls.ns["rows"] == [1] and "n" not in calls.ns


def test_what_functions_of_the_namespace_reach():
    calls = Calls()
    calls("cache = []\ndef helper(): cache.append(1)\ndef f(): helper()")
    calls("f()")
    assert calls.ns["cache"] == [1]
    assert calls.rewind().restored == {"object cache": "restored"} and calls.ns["cache"] == []


def test_modules_and_their_settings():
    module = types.ModuleType("module")
    module.X, module.options = 1, {"width": 80}
    calls = Calls(module=module)
    calls("module.X = 5; module.Y = 2")
    calls("module.options['width'] = 7")
    assert calls.rewind().restored == {"object module.options": "restored"} and module.options == {"width": 80}
    calls.rewind()
    assert module.X == 1 and not hasattr(module, "Y")


def test_what_cannot_be_copied_is_named(tmp_path):
    setting("undo.capture_max", 1_000_000)
    calls = Calls(g=iter([1, 2]), a=np.zeros(2_000_000), s=[1], mystery=lambda *a: 0)
    calls("mystery(g)\na[0] = 1\ns.append(2)")
    assert calls.notes == ["note: a was modified without an undo copy (16 MB, larger than undo.capture_max)."]
    report = calls.rewind()
    assert report.restored == {"object s": "restored"} and calls.ns["s"] == [1] and calls.ns["a"][0] == 1
    assert "16 MB" in report.not_restored["object a"] and "cannot be copied" in report.not_restored["object g"]
    assert "object a: not restored (it may have changed" in str(report)


def test_an_object_is_copied_whole_or_not_at_all():
    setting("undo.capture_max", 1_000_000)
    calls = Calls(rows=[{"a": i} for i in range(1000)])
    calls("rows[0]['a'] = 1")
    assert "objects" in calls.notes[0] and calls.undo.list()[0]["lost"] == ["rows"]


def test_large_arrays_are_copied_only_for_code_that_may_write():
    a = np.zeros(3_000_000)
    ns = {"a": a, "np": np, "box": {"a": a}, "fs": [print], "f": lambda x: x}
    for code, copied in {
        "a.mean()": 0,
        "np.mean(a)": 0,
        "b = a * 2": 0,
        "a[:10]": 0,
        "a[0] = 1": 1,
        "b = a[5:]\nb += 1": 1,
        "a += 1": 1,
        "np.add(a, 1, out=a)": 1,
        "np.random.shuffle(a)": 1,
        "f(a)": 1,
        "unknown(a)": 1,
        "a.sort()": 1,
        "print(a.sum())": 0,
        "for r in a.reshape(3, -1): r[:] = 0": 1,
        "from scanpy import pp\npp.log1p(a)": 1,
        "a = a[a > 0]": 0,
        "(lambda a: 0)(a)": 1,
        "fs[0](a)": 1,
        "box['a'].mean()": 0,
        "box['a'].rebuild()": 1,
        "box['a'].sort()": 1,
        "''.join(map(str, a))": 0,
    }.items():
        undo = Checkpoints()
        undo.before(ns, code, label="", turn=1)
        assert len([image for image in undo._open.images if image.x is a]) == copied, code


def test_a_large_frame_is_copied_only_within_the_budget():
    setting("undo.capture_max", 1_000_000)
    df = pd.DataFrame({"a": np.zeros(500_000)})
    calls = Calls(df=df)
    calls("df['b'] = 1")  # a new column needs no copy of the others
    assert calls.notes == [] and calls.rewind().restored and list(df.columns) == ["a"]
    calls("df.loc[0, 'a'] = 1")
    assert "4 MB" in calls.notes[0] and "object df" in calls.rewind().not_restored


def test_what_changed_since_is_kept():
    calls = Calls(rows=[1], a=np.zeros(3), n=1)
    calls("rows.append(2); a[0] = 1; n = 2; m = 1")
    calls.ns["rows"].append("mine")
    calls.ns["a"][1] = 7
    calls.ns["n"] = "mine"
    report = calls.rewind()
    assert report.not_restored == dict.fromkeys(["object rows", "object a", "object n"], CONFLICT_TEXT)
    assert report.restored == {"object m": "removed (created by the call)"}
    assert calls.ns["rows"] == [1, 2, "mine"] and calls.ns["n"] == "mine"


def test_rewind_to_a_checkpoint_and_redo():
    calls = Calls()
    ids = [calls(code) for code in ("x = [1]", "x.append(2)", "x.append(3)", "print(x)")]
    assert [c["id"] for c in calls.undo.list()] == ids[:3], "a call that changed nothing is not listed"
    report = calls.rewind(ids[1])
    assert calls.ns["x"] == [1] and sorted(report.checkpoints) == ids[1:3]
    assert calls.redo() and calls.ns["x"] == [1, 2, 3]
    assert str(calls.redo()) == "Nothing to undo."
    calls.rewind()
    calls.rewind()
    calls.redo()
    assert calls.ns["x"] == [1, 2]
    calls("y = 1")
    assert not calls.redo().restored, "new work ends the redo history"


def test_a_failed_call_can_be_undone():
    calls = Calls(x=[1])
    calls("x.append(2)\n1 / 0", fails=ZeroDivisionError)
    calls.rewind()
    assert calls.ns["x"] == [1]


def test_old_turns_are_dropped():
    setting("undo.turns", 3)
    calls = Calls()
    ids = [calls(f"x{i} = {i}") for i in range(6)]
    assert [c["id"] for c in calls.undo.list()] == ids[3:]
    report = calls.rewind(ids[0])
    assert "dropped" in report.not_restored["x0 = 0"] and set(calls.ns) - {"__builtins__"} == {"x0", "x1", "x2"}


def test_the_oldest_copies_go_when_memory_is_full():
    setting("undo.memory", 20_000_000)
    calls = Calls(a=np.zeros(1_000_000))
    for i in range(3):
        calls(f"a[{i}] = 1")
    assert calls.notes == ["note: Undo no longer covers a[0] = 1 (undo.memory)."]
    assert len(calls.undo.list()) == 2


def test_objects_of_the_person_are_not_kept_alive_by_a_new_name():
    import gc
    import weakref

    calls = Calls(Model=Model)
    calls("m = Model()")
    gone = weakref.ref(calls.ns["m"])
    del calls.ns["m"]
    gc.collect()
    assert gone() is None


def test_preimage_by_type_and_by_name():
    x = {"a": [1]}
    restore = preimage(x)
    x["b"] = 2
    restore()
    assert x == {"a": [1]} and preimage(1) is None and preimage("a") is None and preimage(iter([])) is None

    class Counter:
        n = 0

    Counter.__module__ = "lab.tools"
    saved = []

    @preimage.register("lab.Counter")
    def _(counter):
        n = counter.n
        saved.append(n)
        return lambda: setattr(counter, "n", n)

    calls = Calls(c=Counter())
    calls("c.n = 5")
    assert saved and calls.rewind().restored == {"object c": "restored"} and calls.ns["c"].n == 0
    calls.redo()
    assert calls.ns["c"].n == 5


# ---- files


def tree_of(root):
    out = {}
    for p in sorted(Path(root).rglob("*")):
        if ".pyptr" not in p.parts:
            out[str(p.relative_to(root))] = os.readlink(p) if p.is_symlink() else p.is_file() and p.read_bytes()
    return out


@posix
@pytest.mark.parametrize(
    "code",
    [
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
    ],
)
def test_undo_and_redo_of_files(box, code):
    (box / "a.txt").write_text("old a")
    (box / "b.txt").write_text("old b")
    (box / "d/s").mkdir(parents=True)
    (box / "d/x").write_text("old x")
    (box / "d/s/y").write_text("old y")
    (box / "link").symlink_to("b.txt")
    before = tree_of(box)
    calls = Calls()
    calls(code)
    after = tree_of(box)
    assert calls.notes == [] and calls.undo.list()[0]["files"]
    for _ in range(2):
        report = calls.rewind()
        assert not report.not_restored and tree_of(box) == before
        assert not calls.redo().not_restored and tree_of(box) == after


def test_mode_and_time_come_back(box):
    (box / "a.sh").write_text("x")
    os.chmod("a.sh", 0o750)
    os.utime("a.sh", (1e9, 1e9))
    calls = Calls()
    calls("open('a.sh','w').write('y')")
    assert calls.rewind().restored["file a.sh"] == "restored"
    st = os.stat("a.sh")
    assert st.st_mtime == 1e9 and (os.name == "nt" or st.st_mode & 0o777 == 0o750)


def test_later_edits_are_left_alone_and_named(box):
    (box / "a.txt").write_text("old")
    calls = Calls()
    calls("open('a.txt','w').write('agent'); open('b.txt','w').write('agent')")
    (box / "a.txt").write_text("the user's own edit")
    report = calls.rewind()
    assert report.not_restored == {"file a.txt": CONFLICT_TEXT}
    assert report.restored == {"file b.txt": "removed (created by the call)"}
    assert (box / "a.txt").read_text() == "the user's own edit" and not (box / "b.txt").exists()


def test_the_file_tools_save_too(box):
    (box / "a.txt").write_text("old")
    undo = Checkpoints()
    undo.before({}, None, label="edit a.txt", turn=1)
    undo.save_file(box.resolve() / "a.txt")
    (box / "a.txt").write_text("new")
    assert undo.after({"x": 1}) == [] and undo.list()[0]["objects"] == []
    undo.rewind({})
    assert (box / "a.txt").read_text() == "old"


@posix
@pytest.mark.skipif(hasattr(os, "getuid") and os.getuid() == 0, reason="root may delete anything")
def test_a_delete_that_failed(box):
    (box / "a.txt").write_text("old")
    calls = Calls()
    code = """import os
os.chmod('.', 0o500)
try: os.remove('a.txt')
except OSError: pass
os.chmod('.', 0o700)
open('a.txt', 'w').write('new')"""
    calls(code)
    calls.rewind()
    assert (box / "a.txt").read_text() == "old", "a kept link must not follow the later write"


def test_secrets_and_databases_are_not_kept(box):
    (box / ".env").write_text("KEY=1")
    (box / "x.sqlite").write_text("db")
    calls = Calls()
    calls("open('.env','w').close(); open('x.sqlite','w').close()")
    assert calls.notes == [
        "note: .env was changed without an undo copy (it may hold secrets).",
        "note: x.sqlite was changed without an undo copy (it is a database).",
    ]
    assert calls.rewind().not_restored == {"file x.sqlite": "it is a database", "file .env": "it may hold secrets"}
    assert not [p for p in config.home().parent.rglob("*") if p.is_file()]


def test_kept_files_go_with_their_checkpoint(box):
    setting("undo.turns", 2)
    (box / "a.txt").write_text("old")
    calls = Calls()
    calls("open('a.txt','w').write('new')")
    folder = calls.undo._folder()
    assert len([p for p in folder.rglob("*") if p.is_file()]) == 1
    assert box.resolve() / ".pyptr" in folder.resolve().parents or os.name == "nt"
    for _ in range(3):
        calls("x = 1\ndel x\ny = object()")
    assert not [p for p in folder.rglob("*") if p.is_file()]
    del calls
    import gc

    gc.collect()
    assert not folder.exists()


def test_a_session_freed_while_agent_code_runs_removes_its_files(box):
    (box / "a.txt").write_text("old")
    old = Calls()
    old("open('a.txt','w').write('new')")
    folder, held = old.undo._folder(), [old]
    del old
    code = "import gc; held.clear(); gc.collect()"
    g = Guard("plan", Path.cwd(), Rules(), None)
    with armed(g):
        exec(compile(code, "<peter-0>", "exec"), {"held": held})
    assert not folder.exists() and g.notes == []


# ---- what announces nothing: commands and compiled writers


class Writer:
    """Writes as compiled code does: without an audit event."""

    def _write(self, path):
        with trusted():
            Path(path).write_text("new")

    to_parquet = write_csv = _write


@pytest.mark.parametrize(
    "code",
    [
        "df.to_parquet('out/x.parquet')",
        "import pathlib; df.to_parquet(pathlib.Path('out') / 'x.parquet')",
        "name = 'x'; df.write_csv(f'out/{name}.parquet')",
        "df.to_parquet(target)",
    ],
)
def test_files_named_for_compiled_writers_are_kept(box, code):
    (box / "out").mkdir()
    (box / "out/x.parquet").write_text("old")
    calls = Calls(df=Writer(), target=str(box / "out/x.parquet"))
    calls(code)
    assert calls.notes == [] and (box / "out/x.parquet").read_text() == "new"
    calls.rewind()
    assert (box / "out/x.parquet").read_text() == "old"


@pytest.mark.parametrize("library", ["pyarrow", "polars", "pandas"])
def test_real_compiled_writers(box, library):
    pytest.importorskip("pyarrow")
    code = {
        "pyarrow": "import pyarrow as pa, pyarrow.parquet as pq; pq.write_table(pa.table({'a': [2]}), 'x.parquet')",
        "polars": "import polars as pl; pl.DataFrame({'a': [2]}).write_parquet('x.parquet')",
        "pandas": "import pandas as pd; pd.DataFrame({'a': [2]}).to_parquet('x.parquet')",
    }[library]
    (box / "x.parquet").write_text("old")
    calls = Calls()
    calls(code)
    assert (box / "x.parquet").read_bytes()[:4] == b"PAR1" and calls.notes == []
    calls.rewind()
    assert (box / "x.parquet").read_text() == "old"


def test_copies_of_named_files_are_limited(box, monkeypatch):
    monkeypatch.setattr(U, "_clone", lambda src, dst: False)
    setting("undo.capture_max", 130_000)
    for name in "abc":
        (box / f"{name}.bin").write_bytes(b"x" * 60_000)
    calls = Calls(df=Writer())
    calls("df.to_parquet('a.bin'); df.to_parquet('b.bin'); mentioned = 'c.bin'")
    assert calls.notes == [
        "note: b.bin was changed without an undo copy (0 MB, more than undo.capture_max leaves for this call)."
    ]
    report = calls.rewind()
    assert report.restored["file a.bin"] == "restored" and list(report.not_restored) == ["file b.bin"]


def test_an_unnamed_change_is_reported_and_a_new_file_removed(box):
    (box / "x.h5").write_text("old")
    calls = Calls(df=Writer(), name=lambda n: chr(120 + n) + chr(46) + chr(104) + "5")
    calls("df.to_parquet(name(0)); df.to_parquet(name(1))")
    assert calls.notes == [
        "note: x.h5 was changed without an undo copy (it was changed by a command or compiled code)."
    ]
    report = calls.rewind()
    assert report.restored == {"file y.h5": "removed (created by the call)"} and not (box / "y.h5").exists()
    assert list(report.not_restored) == ["file x.h5"] and (box / "x.h5").read_text() == "new"


@posix
def test_undo_never_removes_what_a_partial_list_missed(box, monkeypatch):
    monkeypatch.setattr(U, "SCAN_MAX", 10)
    for d in "abc":
        (box / d).mkdir()
        for i in range(9):
            (box / d / f"f{i}").write_text("mine")
    before = tree_of(box)
    first, second, last = (e.name for e in os.scandir(box) if e.is_dir())  # the list stops before `last`
    calls = Calls()
    calls(f"import os; os.system('rm {first}/f* {second}/f*')")
    assert not list((box / first).iterdir())
    calls.rewind()
    assert {k: v for k, v in tree_of(box).items() if k[0] == last} == {k: v for k, v in before.items() if k[0] == last}


def test_undo_never_removes_a_file_somebody_else_made(box):
    def user_saves():
        with trusted():
            Path("notes.txt").write_text("mine")

    calls = Calls(user_saves=user_saves)
    calls("x = 1\nuser_saves()")
    calls.rewind()
    assert (box / "notes.txt").read_text() == "mine"


def test_calls_that_start_nothing_never_list_the_project(monkeypatch):
    listed = []
    monkeypatch.setattr(U, "_inventory", lambda root: listed.append(root) or {})
    calls = Calls(sys=sys)
    calls("open('a', 'w').close(); x = 1")
    assert not listed
    calls("import subprocess; subprocess.run([sys.executable, '-c', '']); subprocess.run([sys.executable, '-c', ''])")
    assert len(listed) == 2, "once before the first process and once after the call"


def test_a_process_without_a_list_is_named():
    undo = Checkpoints()
    ns = {}
    undo.before(ns, "x = 1", label="x", turn=1)
    ns["x"] = 1
    assert "cannot be undone" in undo.after(ns, spawned=True)[0]


def test_undo_after_many_threads(box):
    for i in range(200):
        (box / f"f{i}").write_text(f"old {i}")
    before = tree_of(box)
    calls = Calls()
    calls("""import os
from concurrent.futures import ThreadPoolExecutor
def work(i):
    if i % 4 == 0: os.rename(f'f{i}', f'g{i}')
    elif i % 4 == 1: os.remove(f'f{i}')
    elif i % 4 == 2: open(f'f{i}', 'a').write('x')
    else:
        open(f't{i}', 'w').write('new'); os.replace(f't{i}', f'f{i}')
with ThreadPoolExecutor(16) as pool: list(pool.map(work, range(200)))""")
    report = calls.rewind()
    assert tree_of(box) == before, report.not_restored


# ---- the namespace is large


def test_a_large_namespace_costs_little():
    big = pd.DataFrame(np.zeros((1_000_000, 4)))
    ns = {f"v{i}": [i] for i in range(5000)} | {"big": big, "n": 1}
    undo = Checkpoints()
    undo.before(ns, "n = big.shape[0]", label="", turn=1)
    assert undo._open.images == [] and undo._open.held == 0
    ns["n"] = 2
    undo.after(ns)
    assert undo.list()[0]["objects"] == ["n"]
    assert not re.search("big", str(undo.rewind(ns))) and ns["n"] == 1


# ---- what a tester found


class Broken:
    """An object whose own code fails."""

    @property
    def __dict__(self):
        raise RuntimeError("no")


class Custom:
    def __init__(self, x):
        self.x = x


def test_an_object_that_fails_stops_neither_the_call_nor_the_undo(monkeypatch):
    preimage.register(Custom)(lambda x: 1 / 0)
    calls = Calls(bad=Broken(), own=Custom(1), rows=[1])
    calls("bad.y = 1\nown.x = 2\nrows.append(2)")
    assert "failed with ZeroDivisionError" in "".join(calls.notes)
    report = calls.rewind()
    assert calls.ns["rows"] == [1] and "object own" in report.not_restored


def test_a_registered_copier_decides_by_itself():
    """It may say that there is nothing to copy, and its objects are put back whatever happened to them since."""
    preimage.register(Custom)(lambda c: None if c.x == 0 else (lambda x=c.x: setattr(c, "x", x)))
    calls = Calls(still=Custom(0), own=Custom(1))
    calls("still.x = 5; own.x = 0")
    calls.ns["own"].x = 7
    assert calls.rewind().restored == {"object own": "restored"}
    assert calls.ns["own"].x == 1 and calls.ns["still"].x == 5
    assert calls.redo().restored == {"object own": "restored"} and calls.ns["own"].x == 7
    calls("own.x = 3")
    told = calls.rewind(1, preview=True).restored
    assert told == {"object own": "would be restored"}  # it does not depend on what happened between the calls


def test_the_oldest_calls_go_first_when_the_copies_are_too_large():
    setting("undo.memory", 20_000_000)
    calls = Calls(a=np.zeros(10**6), b=np.zeros(10**6), c=np.zeros(10**6))
    calls("a[0] = 1")
    calls("b[0] = 1")
    setting("undo.memory", 9_000_000)
    calls("c[0] = 1")
    assert calls.notes == ["note: Undo no longer covers a[0] = 1, b[0] = 1 (undo.memory)."]
    assert [call["label"] for call in calls.undo.list()] == ["c[0] = 1"]


def test_one_object_that_cannot_be_put_back_does_not_stop_the_rest():
    a = np.arange(3)
    calls = Calls(a=a, rows=[1])
    calls("a[0] = 9; rows.append(2)")
    a.flags.writeable = False
    report = calls.rewind()
    assert calls.ns["rows"] == [1] and "read-only" in report.not_restored["object a"]


def test_an_object_with_compiled_content_is_named():
    class Text(collections.abc.Iterator):
        def __next__(self):
            raise StopIteration

    calls = Calls(x=Text(), e=ValueError("a"))
    calls("x.y = 1; e.y = 1")
    assert len(calls.notes) == 2 and "cannot be copied" in calls.notes[1]


def test_none_of_the_person_is_kept_when_the_new_object_is_gone():
    calls = Calls(Model=Model)
    calls("m = Model()")
    calls.ns["m"] = None
    assert calls.rewind().not_restored == {"object m": CONFLICT_TEXT} and calls.ns["m"] is None


@posix
def test_the_mode_of_a_folder_comes_back(box):
    (box / "d").mkdir(mode=0o755)
    calls = Calls()
    calls("import os; os.chmod('d', 0o700)")
    assert calls.rewind().restored["file d"] == "restored" and (box / "d").stat().st_mode & 0o777 == 0o755
    calls.redo()
    assert (box / "d").stat().st_mode & 0o777 == 0o700


def test_the_notes_on_many_files_are_few(box):
    for i in range(50):
        (box / f"f{i}.db").write_text("x")
    calls = Calls()
    calls("for i in range(50): open(f'f{i}.db', 'a').write('y')")
    assert len(calls.notes) == U.NOTES_MAX + 1 and calls.notes[-1].startswith("note: 40 more files")
    assert len(calls.rewind().not_restored) == 50


def test_a_list_of_the_project_is_limited_in_one_folder_too(box, monkeypatch):
    monkeypatch.setattr(U, "SCAN_MAX", 10)
    for i in range(40):
        (box / f"f{i}").touch()
    assert len(U._inventory(box)) <= 11


def test_a_file_is_changed_also_when_its_copy_cannot_be_stored(box, monkeypatch):
    (box / "a").write_text("old")

    def fails(self):
        raise U.PyptrError("no session folder")

    monkeypatch.setattr(Checkpoints, "_folder", fails)
    calls = Calls()
    calls("open('a', 'w').write('new')")
    assert (box / "a").read_text() == "new" and "without an undo copy" in calls.notes[0]


# ---- how a rewind goes


def test_force_puts_back_what_changed_since(box):
    (box / "a.txt").write_text("old")
    calls = Calls(x=1, y=[1])
    calls("x = 2\ny.append(2)\nopen('a.txt','w').write('new')")
    calls.ns["x"], held = 3, calls.ns["y"]
    held.append(3)
    (box / "a.txt").write_text("mine")
    report = calls.rewind(preview=True, force=True)
    assert not report.not_restored and calls.ns["x"] == 3, "a preview changes nothing"
    assert not calls.rewind(force=True).not_restored
    assert calls.ns["x"] == 1 and held == [1] and (box / "a.txt").read_text() == "old"
    assert not calls.redo().not_restored
    assert calls.ns["x"] == 3 and held == [1, 2, 3] and (box / "a.txt").read_text() == "mine"


def test_a_preview_tells_what_a_rewind_does(box):
    (box / "a.txt").write_text("old")
    calls = Calls(x=1, y=[1])
    first = calls("x = 2\ny.append(2)\nz = 1\nopen('a.txt','w').write('new')\nopen('b.txt','w').close()")
    calls("x = 3\ny.append(3)\nopen('a.txt','w').write('newer')")
    calls("w = 1")
    calls.ns["w"] = 2
    ns = dict(calls.ns)
    told = calls.rewind(first, preview=True)
    assert calls.ns == ns and calls.ns["y"] == [1, 2, 3] and (box / "a.txt").read_text() == "newer"
    did = calls.rewind(first)
    assert told.not_restored == did.not_restored == {"object w": CONFLICT_TEXT}
    assert told.checkpoints == did.checkpoints and told.restored.keys() == did.restored.keys()
    assert told.restored["object z"] == "would be removed" and told.restored["file a.txt"] == "would be restored"
    assert calls.ns["y"] == [1] and (box / "a.txt").read_text() == "old" and not (box / "b.txt").exists()


def test_files_outside_the_project_are_confirmed(box, tmp_path):
    outside = tmp_path / "theirs.csv"
    outside.write_text("old")
    (box / "a.txt").write_text("old")
    calls, asked = Calls(), []
    code = f"for p in ('a.txt', {str(outside)!r}): open(p, 'w').write('new')"
    calls(code)
    report = calls.rewind(confirm=lambda path: asked.append(Path(path)))  # no answer is a no
    assert [p.name for p in asked] == ["theirs.csv"] and list(report.not_restored.values()) == [U.OUTSIDE_TEXT]
    assert outside.read_text() == "new" and (box / "a.txt").read_text() == "old"
    outside.write_text("old")
    calls(code)
    assert not calls.rewind(confirm=lambda path: True).not_restored
    assert outside.read_text() == "old"


def test_model_code_undoes_a_session_only_when_the_person_agrees(box):
    from pyptr import _lane
    from pyptr._errors import PermissionDenied

    calls = Calls(w=[1])
    calls("w.append(2)")
    with _lane.agent_code():
        for change in (calls.rewind, calls.redo):
            with pytest.raises(PermissionDenied, match="rewind"):
                change()
        assert calls.rewind(preview=True).restored
    assert calls.ns["w"] == [1, 2]
    calls.rewind()
    assert calls.ns["w"] == [1]


# ---- the files outlive the session


def test_undo_of_files_in_a_later_process(box, tmp_path):
    """The folder is what a new process finds. Objects of the first one are named as lost."""
    keep = tmp_path / "undo" / "s1"
    code = f"""
import os, sys
sys.path.insert(0, {str(Path(__file__).parent)!r})
from pathlib import Path
from test_undo import Calls
calls = Calls(Path({str(keep)!r}), df=[1])
calls.undo.position = 4
calls("open('a.txt','w').write('new'); open('b.txt','w').close(); df.append(2)")
calls.undo.position = 7
calls("import os; os.rename('d', 'e')")
calls("y = 1")
"""
    import subprocess

    (box / "a.txt").write_text("old")
    (box / "d").mkdir()
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=box)
    assert not out.returncode, out.stderr
    later = Calls(keep)
    rows = later.undo.list()
    assert [(row["id"], row["files"]) for row in rows] == [(1, ["a.txt", "b.txt"]), (2, ["e"])]
    assert rows[0]["lost"] == ["df"] and later.undo.places == {1: 4, 2: 7}
    id = later("open('a.txt','w').write('third')")
    assert id == 3, "ids go on"
    report = later.rewind(1)
    assert (box / "a.txt").read_text() == "old" and (box / "d").is_dir() and not (box / "b.txt").exists()
    assert report.not_restored == {"object df": f"it may have changed; {U.EARLIER_TEXT}"}
    assert Calls(keep).undo.list() == [], "undone in every later process"
    later.redo()
    assert (box / "a.txt").read_text() == "third"
    assert len(Calls(keep).undo.list()) == 3


def test_files_of_an_earlier_process_outside_the_project_need_a_yes(box, tmp_path):
    outside = tmp_path / "theirs.csv"
    for i, (confirm, text) in enumerate(((None, "new"), (lambda path: True, "old"))):
        outside.write_text("old")
        Calls(tmp_path / f"undo/s{i}")(f"open({str(outside)!r}, 'w').write('new')")
        later = Calls(tmp_path / f"undo/s{i}")
        assert bool(later.rewind(preview=True, confirm=confirm).restored) == bool(confirm), "it asks nothing"
        later.rewind(confirm=confirm)
        assert outside.read_text() == text


def test_what_a_kept_folder_holds_is_limited(box, tmp_path):
    keep = tmp_path / "undo" / "s1"
    (box / "small.txt").write_text("old")
    (box / "large.bin").write_bytes(b"x" * 5000)
    setting("undo.capture_max", 1000)
    old = tmp_path / "undo" / "s0"
    old.mkdir(parents=True)
    os.utime(old, (0, 0))
    calls = Calls(keep)
    calls("import os; os.remove('small.txt'); os.remove('large.bin')")
    assert not old.exists(), "nobody used it for long"
    del calls
    import gc

    gc.collect()
    report = Calls(keep).rewind()
    assert (box / "small.txt").read_text() == "old" and not (box / "large.bin").exists()
    assert "undo.capture_max" in report.not_restored["file large.bin"]


def test_a_damaged_folder_is_no_obstacle(box, tmp_path):
    keep = tmp_path / "undo" / "s1"
    for id, text in enumerate(("", "[]", '{"turn": 1}', '{"files": [[1]], "objects": [], "place": 0}'), start=1):
        (keep / str(id)).mkdir(parents=True)
        (keep / str(id) / "undo.json").write_text(text)
    calls = Calls(keep)
    assert calls.undo.list() == [] and calls("x = 1") == 5


def test_a_new_folder_of_compiled_code_goes_with_what_is_in_it(box):
    calls = Calls()
    calls.undo.before(calls.ns, "", label="", turn=1)
    calls.undo.save_file(box / "out")
    (box / "out/k=1").mkdir(parents=True)
    (box / "out/k=1/part.csv").write_text("1")
    calls.undo.after(calls.ns)
    assert not calls.rewind().not_restored and not (box / "out").exists()
    calls.redo()
    assert (box / "out/k=1/part.csv").read_text() == "1"


def test_the_memory_of_undo_counts_unevenly_filled_objects():
    calls = Calls(x=["a"] * 500 + [str(i) * 50_000 for i in range(5)])
    setting("undo.memory", 100_000)
    calls("x = 1")
    calls("y = 1")
    assert calls.notes == ["note: Undo no longer covers x = 1 (undo.memory)."]


# ---- what a rewind leaves, and what it only tells


def test_a_rewind_that_left_something_can_be_forced_after_a_redo(box):
    calls = Calls(d={"a": 1}, n=1)
    (box / "f").write_text("0")
    (box / "secret.env").write_text("K=1")
    calls("d['b'] = 2; n = 2; open('f', 'w').write('1'); open('secret.env', 'w').write('')", during=None)
    calls.ns["n"], calls.ns["d"]["mine"] = 3, 3
    (box / "f").write_text("mine")
    for _ in range(2):
        left = calls.rewind().not_restored
        assert left.keys() == {"object d", "object n", "file f", "file secret.env"}
        assert list(left.values()).count(CONFLICT_TEXT) == 3
        calls.redo()
    assert not calls.rewind(force=True).not_restored.keys() - {"file secret.env"}
    assert calls.ns["d"] == {"a": 1} and calls.ns["n"] == 1 and (box / "f").read_text() == "0"
    calls.redo()
    assert calls.ns["n"] == 3 and "mine" in calls.ns["d"] and (box / "f").read_text() == "mine"


def test_a_preview_tells_what_a_rewind_of_several_calls_does(box):
    for mine in (False, True):
        calls = Calls(d={"a": 1})
        (box / "f").write_text("0")
        first = calls("x = 1; open('f', 'w').write('1'); d['b'] = 1; import os; os.mkdir('out')")
        calls("os.rename('f', 'g'); os.rename('g', 'f')")
        if mine:
            calls.ns["x"] = 5
            (box / "f").write_text("mine")
        calls("x = 2; open('f', 'w').write('2'); d['c'] = 1; open('out/a', 'w').write('1')")
        told = calls.rewind(first, preview=True)
        assert len(calls.undo.list()) == 3 and calls.ns["x"] == 2 and (box / "f").read_text() == "2"
        assert "unless it was changed between" in told.restored["object d"]
        done = calls.rewind(first)
        assert told.restored.keys() == done.restored.keys() and told.not_restored == done.not_restored
        assert done.not_restored.keys() == ({"object x", "file f", "file g"} if mine else set())


def test_an_interrupted_question_leaves_the_call_and_the_redo(box, tmp_path):
    outside = tmp_path / "theirs.csv"
    outside.write_text("old")
    calls = Calls(d=[1])
    first = calls(f"d.append(2); open({str(outside)!r}, 'w').write('new')")
    calls("y = 1")

    def leave(path):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        calls.rewind(first, confirm=leave)
    assert calls.ns["d"] == [1, 2] and "y" not in calls.ns
    calls.redo()
    assert calls.ns["y"] == 1
    assert not calls.rewind(first, confirm=lambda path: True).not_restored
    assert calls.ns["d"] == [1] and outside.read_text() == "old"
    with pytest.raises(KeyboardInterrupt):
        calls.redo(confirm=leave)
    assert not calls.redo(confirm=lambda path: True).not_restored
    assert calls.ns["d"] == [1, 2] and calls.ns["y"] == 1 and outside.read_text() == "new"


@posix
def test_a_link_made_by_one_call_and_deleted_by_the_next(box):
    calls = Calls()
    first = calls("import os; os.symlink('t', 'l')")
    os.utime("l", ns=(1, 1), follow_symlinks=False)
    calls.undo._done[-1].files.entries[-1].after = U._signature(str(box / "l"))
    calls("os.remove('l')")
    assert not calls.rewind(first).not_restored and not os.path.lexists("l")


@posix
def test_kept_files_are_never_links(box, tmp_path):
    """Somebody who can write in the folder could have a file of the person copied into the project."""
    private, notes = tmp_path / "private", box / "notes.txt"
    private.write_text("private")
    notes.write_text("old")
    calls = Calls(tmp_path / "undo/s1")
    calls("open('notes.txt', 'w').write('new')")
    (kept,) = (path for path in (tmp_path / "undo/s1/1").iterdir() if path.name != "undo.json")
    kept.unlink()
    kept.symlink_to(private)
    assert "file notes.txt" in Calls(tmp_path / "undo/s1").rewind().not_restored
    assert notes.read_text() == "new"


def test_forged_notes_stop_nothing(box, tmp_path):
    import json

    path = str(box / "q")
    for n, entry in enumerate([
        [path, "weird", "", [33188, 1, 1], None],
        [path, "symlink", "\0", [41453, 1, 1], None],
        [path, "moved", "\0", None, None],
        ["a\0b", "absent", "", None, None],
        [str(box / ".pyptr/settings.json"), "symlink", "x", [41453, 1, 1], None],
    ]):  # fmt: skip
        folder = tmp_path / f"undo/s{n}"
        (folder / "1").mkdir(parents=True)
        row = {"turn": 1, "label": "", "time": 1, "place": 0, "objects": [], "files": [entry]}
        (folder / "1/undo.json").write_text(json.dumps(row))
        calls = Calls(folder)
        calls.rewind(preview=True)
        calls.rewind()
        assert os.listdir(box) == [".git"] or not os.path.lexists(box / ".pyptr/settings.json"), entry


@posix
@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root may write everywhere")
def test_a_folder_that_became_read_only_stops_no_rewind(box, tmp_path):
    (box / "f").write_text("0")
    calls = Calls(tmp_path / "undo/s1", n=1)
    calls("n = 2; open('f', 'w').write('1')")
    folder = tmp_path / "undo/s1/1"
    folder.chmod(0o500)
    try:
        assert not calls.rewind().not_restored and calls.ns["n"] == 1 and (box / "f").read_text() == "0"
    finally:
        folder.chmod(0o700)


def test_many_threads_of_one_call_keep_each_file_once(box):
    for n in range(40):
        (box / f"{n}.txt").write_text("old")
    calls = Calls()
    calls(
        "import threading\n"
        "def work(k):\n"
        "    for n in range(40):\n"
        "        open(f'{n}.txt', 'a').write(str(k))\n"
        "ts = [threading.Thread(target=work, args=(k,)) for k in range(8)]\n"
        "for t in ts: t.start()\n"
        "for t in ts: t.join()"
    )
    assert not calls.rewind().not_restored
    assert {(box / f"{n}.txt").read_text() for n in range(40)} == {"old"}


# ---- through a session


def test_sessions_undo_after_a_resume_and_not_for_each_other(box):
    from pyptr import _store
    from pyptr._gateway import peter
    from pyptr._providers.fake import fake

    def said(code):
        return fake([{"name": "python", "args": {"code": code}}, "ok"])

    (box / "f").write_text("0")
    w = [1]
    first = peter("a", ns={"w": w}, model=said("w.append(2); open('f', 'w').write('1')"))
    second = peter("b", ns={"first": first, "w": w}, model=said("first.rewind()"))
    assert "rewind is a critical action" in second.messages[2].text and w == [1, 2]
    second = peter("b", ns={"first": first, "w": w}, model=said("print(first.rewind(preview=True))"))
    assert "object w: would be restored" in second.messages[2].text and w == [1, 2]
    later = _store.resume(first.id)
    assert not later.rewind().not_restored.keys() - {"object w"} and (box / "f").read_text() == "0"
    later.redo()
    assert (box / "f").read_text() == "1"


def test_undo_of_the_folder_that_the_code_works_in(box):
    from pyptr._gateway import peter
    from pyptr._providers.fake import fake

    code = "import os\nos.mkdir('new')\nos.chdir('new')\nopen('f', 'w').close()"
    session = peter("a", ns={}, model=fake([{"name": "python", "args": {"code": code}}, "ok"]))
    try:
        assert not session.rewind().not_restored and not (box / "new").exists()
    finally:
        os.chdir(box)
