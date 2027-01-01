"""Undo and redo of names, objects changed in place, and files."""

from __future__ import annotations

import collections
import gc
import glob
import inspect
import io
import json
import linecache
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import tracemalloc
import types
import weakref
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import pytest

import pyptr._config as config
from pyptr import _gate, _workspace
from pyptr import _undo as U
from pyptr._gate import Guard, Rules, armed, check_code
from pyptr._types import Answer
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


TOLD = f"{CONFLICT_TEXT}; {U.FORCE_TEXT}"  # of a preview
KEPT = f"{CONFLICT_TEXT}; redo() and then {U.FORCE_TEXT}"


def unseen():
    """What compiled code or another program does: the hook sees nothing."""
    return _gate._active.use(None)


count = iter(range(10**6))


class Calls:
    """A session's python calls, as the tool makes them, in auto mode. `keep`: a folder for the files."""

    ask = None

    def __init__(self, keep=None, **ns):
        self.ns, self.undo, self.turn = ns, Checkpoints(), 0
        if keep:
            self.undo.keep(keep)

    def __call__(self, code, during=None, fails=None):
        self.turn += 1
        g = Guard("auto", Path.cwd(), Rules(), self.ask, self.undo.save_file, self.undo.save_command)
        assert self.ask or check_code(code, g, self.ns).action == "allow"
        name = f"<peter-{next(count)}>"
        linecache.cache[name] = (len(code), None, code.splitlines(True), name)
        id = self.undo.before(self.ns, code, label=code.splitlines()[0][:30], turn=self.turn)
        then = _workspace.snapshot(self.ns)
        try:
            with armed(g):
                exec(compile(code, name, "exec"), self.ns)
        except Exception as error:
            assert fails and isinstance(error, fails), repr(error)
        changes = _workspace.diff(then, _workspace.snapshot(self.ns))
        _workspace.add_assigned(changes, then, _gate.parse(code).body)
        self.notes = self.undo.after(self.ns, changes=changes, spawned=g.spawned)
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


class Private:
    __slots__ = ("__x",)

    def __init__(self):
        self.__x = 1

    def set(self):
        self.__x = 2

    def __repr__(self):
        return f"Private {self.__x}"


class Model:
    def __init__(self):
        self.coef = np.zeros(2)

    def fit(self, v):
        self.coef += v
        self.done = True


class Tagged(list):
    def __init__(self, items):
        super().__init__(items)
        self.tags = [1]


class Plain(list):
    pass


class Open(dict):
    def __init__(self, **items):
        super().__init__(**items)
        self.__dict__ = self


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
    "private slot": (Private, "x.set()"),
    "object": (Model, "x.fit(np.ones(2))"),
    "np set": (lambda: np.arange(6.0), "x[2] = 9"),
    "np iadd": (lambda: np.arange(6.0), "x += 1"),
    "np view": (lambda: np.arange(6.0), "v = x[1:3]\nv[:] = 0\ndel v"),
    "np 2d F": (lambda: np.asfortranarray(np.arange(6.0).reshape(2, 3)), "x[1, 2] = 9"),
    "np strided": (lambda: np.arange(12)[::3], "x[1] = 9"),
    "np out": (lambda: np.arange(3.0), "np.exp(x, out=x)"),
    "np shuffle": (lambda: np.arange(60), "np.random.default_rng(0).shuffle(x)"),
    "np object": (lambda: np.array([1, "a"], dtype=object), "x[0] = 2"),
    "np object nested": (lambda: np.array([[1], {"a": 1}], dtype=object), "x[0].append(2); x[1]['b'] = 2"),
    "np mask": (lambda: np.ma.masked_greater(np.arange(5.0), 3), "x[0] = np.ma.masked"),
    "np mask and value": (lambda: np.ma.masked_greater(np.arange(5.0), 3), "x[0] = np.ma.masked; x[4] = 9"),
    "in a simple namespace": (lambda: types.SimpleNamespace(a=[1]), "x.a.append(2)"),
    "np first mask": (lambda: np.ma.array(np.arange(5.0)), "x[0] = np.ma.masked"),
    "dict as attributes": (lambda: Open(a=[1]), "x.a.append(2); x.b = 1"),
    "list subclass": (lambda: Tagged([1]), "x.tags.append(2); x.more = 1"),
    "list subclass first field": (lambda: Plain([1]), "x.more = 1"),
    "pd field": (frame, "x.more = 1"),
    "pd series name": (lambda: pd.Series([1], name="a"), "x.name = 'b'"),
    "pd cell": (lambda: pd.DataFrame({"a": [[1], [2]], "b": 1}), "x.loc[0, 'a'].append(5)"),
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
        return x.to_csv(), str(x.dtypes), repr(x.index), repr(x.attrs), x.index.name, getattr(x, "more", None)
    if isinstance(x, pl.DataFrame | pl.Series):
        return repr(x)
    if isinstance(x, np.ndarray):
        return [content(v) for v in x.tolist()] if x.dtype == object else x.tolist(), x.dtype, x.shape
    if isinstance(x, Tagged | Plain):
        return list(x), content(vars(x))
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


def test_many_objects_in_cells_do_not_keep_a_frame_from_undo():
    setting("undo.capture_max", 1_000_000)
    x = pd.DataFrame({"a": [[i] for i in range(1000)], "n": 0})
    calls = Calls(x=x)
    calls("x.loc[0, 'n'] = 5")
    assert not calls.notes
    assert "the objects in its cells: " in calls.rewind().not_restored["object x"] and x["n"].sum() == 0


def test_what_may_have_changed_unseen_is_named():
    db, rows = memoryview(b"ab"), iter([1, 2])
    calls = Calls(db=db, rows=rows, n=0)
    calls("n = 1")
    calls("db.release()")
    calls("rows.__next__()")
    text = "it may have changed; {}: its content cannot be copied"
    calls("n = 2")
    assert calls.rewind().restored == {"object n": "restored"}  # the calls before it are not undone
    calls("rows.__setstate__(2)")
    for preview in (True, False):
        report = calls.undo.rewind(calls.ns, preview=preview)
        assert report.not_restored == {
            "object db": text.format("memoryview"),
            "object rows": text.format("list_iterator"),
        }
        assert report.restored.keys() == {"object n"}
    assert str(calls.rewind()) == "Nothing to undo."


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


def test_a_question_holds_the_copy_of_one_object_at_a_time():
    ns = {name: np.zeros(10**6) for name in "abc"}
    reading = U.read_code("a[0] = 1; b[0] = 1; c[0] = 1", Guard("manual", None, Rules(), None), ns)
    tracemalloc.start()
    assert U.uncovered(reading) == {}
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 10_000_000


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
    assert report.not_restored == dict.fromkeys(["object rows", "object a", "object n"], KEPT)
    assert report.restored == {"object m": "removed (created by the call)"}
    assert calls.ns["rows"] == [1, 2, "mine"] and calls.ns["n"] == "mine"


def test_what_the_person_changed_in_a_new_object_is_kept():
    calls = Calls(df=pd.DataFrame({"a": [1.0, None]}), pd=pd)
    calls("df = df.dropna(); rows = [1]; settings = {'k': 1}; other = [1]")
    calls.ns["df"]["note"] = "mine"
    calls.ns["rows"].append("mine")
    calls.ns["settings"]["k"] = 2
    for how, text in (({"preview": True}, TOLD), ({}, KEPT)):
        report = calls.rewind(**how)
        kept = dict.fromkeys(["object df", "object rows", "object settings"], text)
        assert report.not_restored == kept and list(report.restored) == ["object other"]
    assert list(calls.ns["df"]) == ["a", "note"] and calls.ns["rows"] == [1, "mine"]
    calls.redo()
    assert not calls.rewind(force=True).not_restored and "rows" not in calls.ns and list(calls.ns["df"]) == ["a"]
    calls.ns["df"]["late"] = 1
    assert calls.redo().not_restored == {"object df": CONFLICT_TEXT}


def test_a_rewind_says_which_new_objects_were_too_large_to_compare_in_full():
    df = pd.DataFrame({"x": np.ones(200_000)})
    calls = Calls(df=df, rows=[0], n=1)
    first = calls("df = df + 1; rows = list(range(3000)); big = rows * 2; few = [1]; n = 2")
    calls.ns["df"].loc[100_003, "x"] = -5
    preview, report = calls.rewind(preview=True), calls.rewind()
    assert not report.not_restored and calls.ns["df"] is df and calls.ns["rows"] == [0]
    assert preview.restored == {
        "object df": f"would be restored ({U.SAMPLED_TEXT})",
        "object rows": f"would be restored ({U.SAMPLED_TEXT})",
        "object big": f"would be removed ({U.SAMPLED_TEXT})",
        "object few": "would be removed",
        "object n": "would be restored",
    }
    assert report.restored == {
        "object df": f"restored ({U.SAMPLED_TEXT})",
        "object rows": f"restored ({U.SAMPLED_TEXT})",
        "object big": f"removed (created by the call; {U.SAMPLED_TEXT})",
        "object few": "removed (created by the call)",
        "object n": "restored",
    }
    calls.redo()
    assert calls.ns["df"].x[100_003] == -5  # the version of the person can be reached
    calls("rows = [1]")
    calls("rows = list(range(3000))")
    for how in ({"preview": True}, {}):  # also when an earlier version was compared in full
        assert calls.rewind(first, **how).restored["object rows"].endswith(f"({U.SAMPLED_TEXT})")


def test_a_new_object_that_a_later_call_changed_is_no_conflict():
    calls = Calls(pd=pd)
    first = calls("rows = [1]; df = pd.DataFrame({'a': [1, 2]}); import types")
    calls("rows.append(2); df['b'] = 1; df.columns = ['c', 'd']")
    calls("df.index.name = 'i'")
    for how in ({"preview": True}, {}):
        assert not calls.rewind(first, **how).not_restored
    assert not calls.ns.keys() & {"rows", "df"}
    assert not calls.redo().not_restored and calls.ns["rows"] == [1, 2] and list(calls.ns["df"]) == ["c", "d"]


def test_a_change_that_undo_did_not_foresee_is_named():
    calls = Calls(xs=[1], ys=[1])
    calls("globals()['xs'].append(2)")
    assert calls.notes == [f"note: xs was modified without an undo copy ({U.UNSEEN_TEXT})."]
    assert calls.rewind(preview=True).not_restored.keys() == calls.rewind().not_restored.keys() == {"object xs"}
    calls("globals()['xs'].append(3); ys.append(2)")
    assert "object xs" in calls.rewind(preview=True).not_restored
    report = calls.rewind()
    assert report.not_restored == {"object xs": U.UNSEEN_TEXT} and report.restored == {"object ys": "restored"}


def test_a_new_name_goes_also_when_its_object_changed_in_the_call_that_made_it():
    calls = Calls(xs=[1])
    calls("ys = xs; ys.append(2); xs.append(3)")
    assert calls.rewind().restored.keys() == {"object xs", "object ys"} and calls.ns["xs"] == [1]
    assert "ys" not in calls.ns


def test_objects_that_share_their_content_are_compared_before_one_is_put_back():
    a = np.arange(4)
    calls = Calls(a=a, v=a[:2])
    calls("w = a[1:]; v[0] = 8; a[1] = 9")
    assert calls.rewind().restored.keys() == {"object a", "object v", "object w"}
    assert "w" not in calls.ns and a.tolist() == [0, 1, 2, 3]
    assert not calls.redo().not_restored and calls.ns["w"].tolist() == [9, 2, 3] and a.tolist() == [8, 9, 2, 3]
    a[1] = 7  # the person's own
    assert not calls.rewind().restored and a.tolist() == [8, 7, 2, 3]


def test_a_name_that_is_assigned_the_same_object_did_not_change():
    calls = Calls(n=1, i=2, rows=[1])
    calls("n = 1\nfor i in range(3): pass")
    calls("rows = 1 / 0", fails=ZeroDivisionError)
    assert calls.notes == [] and str(calls.rewind()) == "Nothing to undo."


def test_an_attribute_that_a_person_added_to_a_list_stays():
    x = Plain([1])
    calls = Calls(x=x)
    calls("x.append(2)")
    x.note = "mine"
    assert str(calls.rewind()) == "object x: restored" and x == [1] and x.note == "mine"


def test_what_a_person_added_to_a_frame_stays():
    df = frame()
    df.note = "mine"
    calls = Calls(df=df)
    calls("df['c'] = 1")
    calls.rewind()
    assert list(df) == ["a", "b"] and df.note == "mine"


def test_other_names_of_a_restored_object_are_not_called_lost():
    xs, a = [1], np.arange(4)
    calls = Calls(xs=xs, alias=xs, a=a, v=a[:2])
    calls("xs.append(2); v[0] = 9; xs[0] = xs[0]; alias[0] = alias[0]")
    assert calls.notes == [] and calls.undo.list()[0]["lost"] == []
    assert not calls.rewind().not_restored and a[0] == 0 and xs == [1]
    calls("xs[0] = xs[0]; alias[0] = alias[0]")
    assert str(calls.rewind()) == "Nothing to undo."


def test_an_array_that_the_call_made_larger_gets_its_shape_back():
    calls = Calls(a=np.arange(4))
    calls("a.resize(6, refcheck=False); a[:] = 9")
    assert not calls.rewind().not_restored and calls.ns["a"].tolist() == [0, 1, 2, 3]


def test_the_inside_of_pyptr_is_not_copied(box):
    from pyptr._gateway import peter
    from pyptr._providers.fake import fake

    big = np.zeros(5)
    child = peter("a", ns={"big": big}, model=fake(["one", "two"]))
    calls = Calls(child=child)
    calls("child('again')")
    assert not calls.undo._done or calls.undo._done[-1].images == []
    calls("n = 1; child('again')")
    messages = list(child.messages)
    report = calls.rewind()
    assert "its own rewind()" in report.not_restored["object child"] and child.messages == messages


def test_settings_of_the_process_are_named_and_the_folder_is_put_back(box, monkeypatch):
    monkeypatch.setenv("ZZ", "0")
    (box / "sub").mkdir()
    calls = Calls(os=os)
    try:
        calls("os.environ['ZZ'] = '1'; os.chdir('sub')")
        lost = {"environment variables ZZ": "undo does not cover it"}
        for how in ({"preview": True}, {}):
            report = calls.rewind(**how)
            assert report.not_restored == lost and list(report.restored) == ["working directory"]
        assert Path.cwd() == box
        assert not calls.redo().not_restored and Path.cwd() == box / "sub"
        os.chdir(box / "..")
        assert calls.rewind().not_restored["working directory"] == KEPT and Path.cwd() == box.parent
    finally:
        os.chdir(box)


def test_undo_leaves_the_folder_that_the_person_works_in(box):
    calls = Calls(os=os)
    calls("os.makedirs('new/sub'); open('new/sub/f', 'w').close()")
    os.chdir("new/sub")
    try:
        for how in ({"preview": True}, {}):
            report = calls.rewind(**how)
            assert list(report.not_restored.values()) == [U.INSIDE_TEXT] * 2
        assert not Path("f").exists() and Path.cwd() == box / "new/sub"
    finally:
        os.chdir(box)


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


def test_preimage_takes_its_object_by_position():
    assert str(inspect.signature(preimage)).startswith("(obj: 'Any', /)")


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
        "import subprocess; subprocess.run('sed -i.bak s/old/new/ a.txt; rm a.txt.bak', shell=True)",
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
    assert report.not_restored == {"file a.txt": KEPT}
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
    gc.collect()
    assert not folder.exists()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
@pytest.mark.filterwarnings("ignore:.*fork:DeprecationWarning")
def test_a_forked_child_that_ends_leaves_the_kept_files(box):
    (box / "a.txt").write_text("old")
    calls = Calls()
    calls("open('a.txt', 'w').write('new')")
    gc.collect()  # now only `calls` holds the session
    if not (child := os.fork()):
        try:
            calls.undo = None  # it is freed, as at the end of the process
        finally:
            os._exit(0)
    assert os.waitpid(child, 0)[1] == 0
    assert not calls.rewind().not_restored and (box / "a.txt").read_text() == "old"


def test_a_deleted_file_that_has_a_second_name_keeps_its_old_content(box):
    (box / "a.txt").write_text("old")
    os.link(box / "a.txt", box / "b.txt")
    calls = Calls()
    calls("import os; os.remove('a.txt'); open('b.txt', 'w').write('new')")
    calls.rewind()
    assert (box / "a.txt").read_text() == (box / "b.txt").read_text() == "old"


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
        with unseen():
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


def test_what_no_word_names_is_reported_and_stays(box):
    (box / "x.h5").write_text("old")
    calls = Calls(df=Writer(), name=lambda n: chr(120 + n) + chr(46) + chr(104) + "5")
    calls("df.to_parquet(name(0)); df.to_parquet(name(1))")
    assert calls.notes == [
        "note: x.h5 was changed without an undo copy (it was changed by a command or compiled code).",
        f"note: y.h5 was created without an undo copy ({U.APPEARED_TEXT}).",
    ]
    report = calls.rewind()
    assert not report.restored and report.not_restored.keys() == {"file x.h5", "file y.h5"}
    assert (box / "x.h5").read_text() == (box / "y.h5").read_text() == "new"


@posix
def test_undo_removes_of_a_command_only_the_new_files_that_it_names(box):
    calls = Calls(sys=sys)
    script = "from pathlib import Path; Path('notes.md').write_text('mine')"  # stands for another program
    (box.parent / "other.py").write_text(script)
    calls("""import subprocess
subprocess.run([sys.executable, '../other.py'])
subprocess.run("mkdir out; echo 1 > out/a.csv; echo 2 > b.csv; echo 'c.csv'", shell=True)""")
    assert {"b.csv", "out", "notes.md"} <= {*calls.undo.list()[0]["files"]}
    report = calls.rewind()
    assert report.not_restored == {"file notes.md": U.APPEARED_TEXT}
    assert (box / "notes.md").read_text() == "mine"
    assert not (box / "out").exists() and not (box / "b.csv").exists() and "c.csv" not in str(report)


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


@posix
def test_a_new_file_that_a_partial_list_sees_is_named(box, monkeypatch):
    monkeypatch.setattr(U, "SCAN_MAX", 10)
    (box / "many").mkdir()  # listed after the files beside it
    for i in range(12):
        (box / "many" / f"f{i}").touch()
    calls = Calls(sys=sys)
    (box.parent / "other.py").write_text("open('new.md', 'w').close()")
    calls("import subprocess; subprocess.run([sys.executable, '../other.py'])")
    assert calls.notes == [f"note: new.md was created without an undo copy ({U.APPEARED_TEXT})."]


def results(folder):
    """A folder as an analysis leaves it."""
    (folder / "deep/none").mkdir(parents=True)
    (folder / "fit.csv").write_text("fit")
    (folder / "deep/b.csv").write_text("deep fit")
    (folder / "last").symlink_to("fit.csv")


class Shell(Calls):
    """Calls that run one command each, to all of which the person says yes."""

    def ask(self, approval):
        return Answer(allow=True)

    def __call__(self, command):
        return super().__call__(f"import subprocess; subprocess.run({command!r}, shell=True, check=True)")


def held(*folders):
    """What the files hold, wherever they are, also inside archives."""
    found = set()
    for path in (p for folder in folders for p in Path(folder).rglob("*") if ".pyptr" not in p.parts and p.is_file()):
        found.add(path.read_bytes())
        if tarfile.is_tarfile(path):
            with tarfile.open(path) as archive:
                found |= {archive.extractfile(m).read() for m in archive if m.isfile()}
    return found


@posix
@pytest.mark.parametrize(
    "command",
    [
        "mv results old",
        "mkdir -p bak && mv results bak/",
        "mkdir done && find results -name '*.csv' -exec mv {} done/ \\;",
        "tar czf results.tgz results && rm -r results",
        f"{sys.executable} -m zipfile -c r.zip results && rm -rf results",
        "rm -r results",
        "find results -type f -delete",
        "find . -name 'fit.csv' -exec mv {} new.csv \\;",
        "mv results old && ln -s old results",
        "mv results old && mkdir results && echo 1 > results/fit.csv",
        "tar cf r results && rm -r results && mv r results",
        "cd results && mv deep ../old && rm fit.csv",
        "mv 'my results' old; mv my\\ results/none old/x || true",
        "F=results; mv $F old",
        "mv $PWD/results old",
        "sh -c 'mv res*s old' > log.txt 2> /dev/null",
        "mv results/last old; rm -r results/deep",
        "mkdir -p out/figures && echo 1 > out/figures/fit.txt",
        # a folder in the place of a file, and the reverse
        "mv notes.md notes.txt && mkdir notes.md && mv notes.txt notes.md/",
        "mv notes.md t && mkdir notes.md && mv t notes.md/first.md",
        "rm notes.md && mkdir notes.md && echo new > notes.md/a.md",
        "rm notes.md && mkdir notes.md && cp results/*.csv notes.md/",
        "mv notes.md x.md && cp -r results notes.md",
        "mv results t && mkdir results && mv t results/readme.md",
        "mv results t && mv notes.md results && mv t notes.md",
    ],
)
def test_a_folder_that_a_command_names_is_put_back(box, monkeypatch, command):
    monkeypatch.setenv("PWD", str(box))
    results(box / "results")
    results(box / "my results")
    (box / "notes.md").write_text("mine")
    before, calls = tree_of(box), Shell()
    calls(command)
    after = tree_of(box)
    assert after != before and calls.notes == []
    for _ in range(2):
        assert not calls.rewind().not_restored and tree_of(box) == before
        assert not calls.redo().not_restored and tree_of(box) == after


@posix
def test_the_pwd_of_a_command_is_the_folder_it_runs_in(box, monkeypatch):
    monkeypatch.setenv("PWD", str(box.parent))
    results(box / "results")
    before, calls = tree_of(box), Calls()
    calls("""import subprocess
subprocess.run('rm $PWD/fit.csv; echo 1 > ${PWD}/new.csv; cd deep; mv $PWD/b.csv ..', shell=True, cwd='results')""")
    assert not (box / "results/fit.csv").exists() and (box / "results/new.csv").exists() and calls.notes == []
    assert not calls.rewind().not_restored and tree_of(box) == before


@posix
@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_a_folder_that_git_moved_is_put_back(box):
    results(box / "results")
    git = ["git", "-c", "user.name=a", "-c", "user.email=a@example.com"]
    for words in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
        subprocess.run([*git, *words], check=True)
    before, calls = {k: v for k, v in tree_of(box).items() if ".git" not in k}, Calls()
    calls("import subprocess; subprocess.run(['git', 'mv', 'results', 'old'], check=True)")
    assert (box / "old/fit.csv").exists() and not (box / "results/fit.csv").exists()
    assert not calls.rewind().not_restored
    assert {k: v for k, v in tree_of(box).items() if ".git" not in k} == before


MOVES = [
    "mv results old",
    "mkdir -p bak && mv results bak/",
    "mkdir done && find results -type f -exec mv {} done/ \\;",
    "tar czf results.tgz results && rm -r results",
    "mv results old && ln -s old results",
    "F=results; tar czf x.tgz $F && rm -r $F",
    "tar czf x.tgz `ls -d r*` && rm -r `ls -d r*`",
]


@posix
@pytest.mark.parametrize("command", MOVES)
@pytest.mark.parametrize("why", ["number", "size", "kind", "large project"])
def test_no_file_of_the_person_is_gone_after_a_rewind(box, monkeypatch, command, why):
    results(box / "results")
    for n in range(12):
        (box / f"results/deep/{n}.csv").write_text(f"{n}" * 90)
    if why == "number":
        monkeypatch.setattr(U, "NAMED_MAX", 5)
    elif why == "size":
        monkeypatch.setattr(U, "_clone", lambda src, dst: False)
        setting("undo.capture_max", 500)
    elif why == "kind":
        (box / "results/x.sqlite").write_text("a database")
        (box / "results/deep/.env").write_text("KEY=1")
    else:
        monkeypatch.setattr(U, "NAMED_MAX", 5)
        monkeypatch.setattr(U, "SCAN_MAX", 9)
    before, calls = held(box), Shell()
    calls(command)
    after = held(box)
    assert before <= after
    left = tree_of(box)
    preview, report = calls.rewind(preview=True), calls.rewind()
    assert before <= held(box), report
    assert preview.not_restored == report.not_restored and U.KEPT_TEXT in report.not_restored.values()
    calls.redo()
    assert tree_of(box) == left
    assert calls.rewind(force=True).not_restored == report.not_restored and before <= held(box)


@posix
@pytest.mark.parametrize(
    "command", ["mv {} old", "tar czf old -C {} . && rm -r {}", "cd {}/.. && mv it ../project/old"]
)
@pytest.mark.parametrize("most", [1000, 3])
def test_a_folder_outside_the_project_is_put_back_or_what_became_of_it_stays(box, tmp_path, monkeypatch, command, most):
    away = tmp_path / "their data/it"
    results(away)
    before, calls = tree_of(away), Shell()
    monkeypatch.setattr(U, "NAMED_MAX", most)
    calls(command.replace("{}", str(away).replace(" ", "\\ ")))
    assert not away.exists() and (box / "old").exists()
    report = calls.rewind(confirm=lambda path: False)  # the person does not want it back there
    assert {b"fit", b"deep fit"} <= held(tmp_path), report
    calls.redo()
    report = calls.rewind(confirm=lambda path: True)
    assert {b"fit", b"deep fit"} <= held(tmp_path), report
    if most == 1000:
        assert not report.not_restored and tree_of(away) == before and not (box / "old").exists()
    else:
        assert "at most 3 files" in report.not_restored[f"file {away}"]


@posix
def test_a_copy_that_an_earlier_call_made_stays_when_its_original_is_gone(box, tmp_path, monkeypatch):
    monkeypatch.setattr(U, "NAMED_MAX", 2)
    keep = tmp_path / "undo/s1"
    for later in (False, True):  # also in a later process
        shutil.rmtree(box / "results", ignore_errors=True)
        results(box / "results")
        (box / "results/more.csv").write_text("more")
        calls = Shell(keep)
        first = calls("tar czf results.tgz results")
        Calls.__call__(calls, "open('plot.png', 'w').close()")
        calls("rm -r results")
        calls = Shell(keep) if later else calls
        assert calls.rewind().not_restored["file results"].startswith("undo keeps at most 2 files")
        calls = Shell(keep) if later else calls
        report = calls.rewind(first)
        assert report.not_restored == {"file results.tgz": U.KEPT_TEXT, "file plot.png": U.KEPT_TEXT}
        assert {b"fit", b"deep fit", b"more"} <= held(box)
        for name in ("results.tgz", "plot.png"):
            (box / name).unlink()


@posix
@pytest.mark.parametrize("how", ["the person made a new one", "the copy is gone", "no space"])
def test_what_a_command_made_stays_when_the_old_file_does_not_come_back(box, monkeypatch, how):
    (box / "a.csv").write_text("mine")
    (box / "b.csv").write_text("mine too")
    calls = Shell()
    calls("mv a.csv new.csv && mkdir out && mv b.csv out/")
    if how == "the person made a new one":
        (box / "a.csv").write_text("newer")
    elif how == "the copy is gone":
        shutil.rmtree(calls.undo._folder())
    else:

        def full(*args):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(U, "_clone", lambda src, dst: False)
        monkeypatch.setattr("shutil.copyfile", full)
    report = calls.rewind()
    assert report.not_restored["file new.csv"] == U.KEPT_TEXT and {b"mine", b"mine too"} <= held(box)


def test_a_backup_of_a_file_without_an_undo_copy_stays(box):
    (box / "data.sqlite").write_text("mine")
    (box / "a.txt").write_text("old")
    calls = Calls()
    calls("""import shutil
shutil.copy('data.sqlite', 'backup')
open('data.sqlite', 'w').write('worse')
open('a.txt', 'w').write('new')""")
    report = calls.rewind()
    assert report.not_restored == {"file data.sqlite": "it is a database", "file backup": U.KEPT_TEXT}
    assert (box / "backup").read_text() == "mine" and (box / "a.txt").read_text() == "old"


@posix
def test_a_file_without_an_undo_copy_that_replaced_another_stays(box, monkeypatch):
    monkeypatch.setattr(U, "_clone", lambda src, dst: False)
    setting("undo.capture_max", 1000)
    (box / "large.csv").write_text("x" * 5000)
    (box / "data.csv").write_text("small")
    calls = Shell()
    calls("mv large.csv data.csv")
    for force in (False, True):  # it is all that is left of the large file
        report = calls.rewind(force=force)
        assert report.not_restored["file data.csv"] == U.KEPT_TEXT and (box / "data.csv").stat().st_size == 5000
        calls.redo()
    (box / "data.csv").rename(box / "mine.csv")
    calls.rewind(force=True)
    assert (box / "data.csv").read_text() == "small" and (box / "mine.csv").exists()


OVER = {  # what a call wrote over, and what does not come back because of it
    "a database": "mv shop.db shop.db.bak && echo new > shop.db",
    "a copy of a database": "cp shop.db shop.db.bak && echo new > shop.db",
    "secrets": "mv .env env.old && cp notes.md .env",
    "more than is kept": "tar czf backup.tgz results && rm -r results",
    "outside": "mv ../away/notes.md notes.md",
    "outside into the project": "mv ../away/notes.md .",
}


@posix
@pytest.mark.parametrize("what", OVER)
def test_an_older_file_does_not_come_back_over_the_only_copy(box, tmp_path, monkeypatch, what):
    if what == "more than is kept":
        monkeypatch.setattr(U, "NAMED_MAX", 3)
    results(box / "results")
    for name in ("shop.db", ".env", "../away/notes.md"):
        (box / name).parent.mkdir(exist_ok=True)
        (box / name).write_text(f"the only {name}")
    for name in ("shop.db.bak", "env.old", "backup.tgz", "notes.md"):
        (box / name).write_text(f"an older {name}")
    before, calls = held(tmp_path), Shell()
    calls(OVER[what])
    only = {x for x in before if b"older" not in x}
    for force in (False, True):
        report = calls.rewind(force=force, confirm=lambda path: False)
        assert only <= held(tmp_path), report
        assert any(why.startswith(("kept: ", "a command that only")) for why in report.not_restored.values())
        calls.redo()


@posix
@pytest.mark.parametrize("later", [False, True])
@pytest.mark.parametrize(
    ("backup", "change"),
    [
        ("cp shop.db shop.db.bak", "echo worse > shop.db"),
        ("cp shop.db new.bak", "echo worse > shop.db"),
        ("cp -r results backup", "sh ../worse.sh"),  # it does not say what it changes
    ],
)
def test_a_backup_of_an_earlier_call_stays_when_a_later_one_changed_the_file(box, tmp_path, backup, change, later):
    results(box / "results")
    (box / "shop.db").write_text("the only copy")
    (box / "shop.db.bak").write_text("an older copy")
    (tmp_path / "worse.sh").write_text("for f in results/*.csv; do echo worse > $f; done")
    calls = Shell(tmp_path / "undo/s1")
    first = calls(backup)
    calls(change)
    calls = Shell(tmp_path / "undo/s1") if later else calls
    report = calls.rewind(first)
    assert U.KEPT_TEXT in report.not_restored.values() and {b"the only copy", b"fit"} <= held(box), report


@pytest.mark.parametrize(
    ("code", "again"),
    [
        ("import os; os.rename('data.csv', 'old.csv')", "data.csv"),
        ("import os; os.replace('data.csv', 'notes.md')", "data.csv"),
        ("import shutil; open('new.csv', 'w').close(); shutil.move('../away/x.csv', 'new.csv')", None),
        ("import shutil; shutil.move('../away/x.csv', 'notes.md')", None),
    ],
)
def test_a_moved_file_that_cannot_go_back_stays(box, tmp_path, code, again):
    for name in ("data.csv", "notes.md", "../away/x.csv"):
        (box / name).parent.mkdir(exist_ok=True)
        (box / name).write_text(f"mine: {name}")
    calls = Calls()
    calls.ask = lambda approval: Answer(allow=True)
    calls(code)
    if again:
        (box / again).write_text("a new one")
    report = calls.rewind(confirm=lambda path: False)
    assert {b"mine: data.csv", b"mine: ../away/x.csv"} <= held(tmp_path) and len(report.not_restored) == 1


@pytest.mark.parametrize("new", ["best.npy", "runs/1.NPY"])
@pytest.mark.parametrize("by", ["the person", "a script"])
def test_a_moved_file_does_not_go_back_over_another_of_its_size_and_time(twins, by, new):
    if (twins / "runs/1.NPY").exists():
        new = "best.npy"  # this file system does not tell the names apart
    (twins.parent / "x.py").write_text("import os; os.rename('runs/2.npy', 'runs/1.npy')")
    calls = Calls(os=os, sys=sys)
    calls.ask = lambda approval: Answer(allow=True)
    script = "; os.system(sys.executable + ' ../x.py')" * (by == "a script")
    calls(f"os.rename('runs/1.npy', '{new}'){script}")
    if not script:
        os.rename("runs/2.npy", "runs/1.npy")
    for preview in (True, False):
        assert calls.rewind(preview=preview).not_restored[f"file {new}"].endswith("1.npy exists")
    assert (twins / new).read_text() == "one" and (twins / "runs/1.npy").read_text() == "two"


def test_what_a_moved_file_replaced_comes_back_also_when_that_file_is_gone(box):
    for name in ("a.csv", "c.csv"):
        (box / name).write_text(f"mine: {name}")
    calls = Calls(os=os)
    calls("os.replace('a.csv', 'c.csv')")
    os.remove("c.csv")
    for _ in range(2):
        assert calls.rewind(force=True).not_restored and (box / "c.csv").read_text() == "mine: c.csv"
        calls.redo()
        assert not (box / "c.csv").exists()


@posix
@pytest.mark.parametrize(
    ("code", "named"),
    [
        ("f = open('a.csv', 'w'); f.write('new'); os.rename('a.csv', 'b.csv'); f.close()", set()),
        ("os.remove('a.csv'); os.rename('c.csv', 'd.csv'); os.system('sh ../x.sh a.csv')", set()),
        ("os.rename('a.csv', 't'); os.rename('c.csv', 'a.csv'); os.rename('t', 'c.csv')", {"file a.csv", "file t"}),
    ],
)
def test_a_rewind_after_a_redo_does_the_same(box, code, named):
    for name in ("a.csv", "c.csv"):
        (box / name).write_text(f"mine: {name}")
    (box.parent / "x.sh").write_text("printf old > $1; touch -t 202001010000 $1")
    before, calls = tree_of(box), Calls(os=os)
    calls.ask = lambda approval: Answer(allow=True)
    calls(code)
    if named:
        (box / "c.csv").write_text("changed since")
        before["a.csv"] = b"changed since"
    after = tree_of(box)
    for _ in range(3):
        assert calls.rewind(force=True).not_restored.keys() <= named and tree_of(box) == before
        calls.redo()
        assert tree_of(box) == after


@posix
def test_a_moved_file_goes_back_also_when_its_folder_is_gone(box):
    (box / "d/s").mkdir(parents=True)
    (box / "d/s/c.csv").write_text("mine")
    calls = Calls(os=os)
    first = calls("os.system('cp -R d old')")
    calls("os.rename('d/s/c.csv', 'old/s/c.csv')")
    os.rename("d/s", "d9")
    after = tree_of(box)
    for _ in range(2):
        assert not calls.rewind(first).not_restored
        assert (box / "d/s/c.csv").read_text() == "mine" and not (box / "old").exists()
        calls.redo()
        assert tree_of(box) == after


@pytest.mark.parametrize(
    ("code", "apart"),
    [
        ("os.rename('a.csv', 'b.csv')", True),
        ("os.rename('a.csv', 'b.csv')", False),
        ("os.replace('a.csv', 'c.csv')", True),
        ("os.replace('a.csv', 'c.csv')", False),
    ],
)
@pytest.mark.parametrize("before", [True, False])
def test_a_moved_file_that_a_command_changed_is_named_where_it_goes_back_to(box, code, apart, before):
    for name in ("a.csv", "c.csv"):
        (box / name).write_text("mine")
    new = code[-7:-2]
    (box.parent / "x.py").write_text(f"open('{'a.csv' if before else new}', 'w').write('worse')")
    calls = Calls(os=os, sys=sys)
    calls.ask = lambda approval: Answer(allow=True)
    parts = [code, "os.system(sys.executable + ' ../x.py')"][:: -1 if before else 1]
    first = min([calls(part) for part in (parts if apart else ["; ".join(parts)])])
    for preview in (True, False):
        assert "file a.csv" in calls.rewind(first, force=True, preview=preview).not_restored
    assert (box / "a.csv").read_text() == "worse" and not (box / "b.csv").exists()
    assert (box / "c.csv").read_text() == "mine"


@posix
@pytest.mark.parametrize(
    "command",
    ["mv results old; echo new > a.txt", "tar cf r results && rm -r results", "rm -r results; mv a.txt results"],
)
def test_a_full_disk_during_a_rewind_loses_nothing(box, monkeypatch, command):
    results(box / "results")
    (box / "a.txt").write_text("mine")
    before, left = held(box), iter(())

    def limited(real):
        def write(*args, **more):
            if next(left, None) is None:
                raise OSError(28, "No space left on device")
            return real(*args, **more)

        return write

    monkeypatch.setattr(U, "_clone", lambda src, dst: False)
    monkeypatch.setattr("shutil.copyfile", limited(shutil.copyfile))
    monkeypatch.setattr(os, "mkdir", limited(os.mkdir))
    for writes in range(8):
        calls, left = Shell(), iter(range(100))
        calls(command)
        mine, left = before & held(box), iter(range(writes))
        report = calls.rewind()
        assert mine <= held(box), report
        left = iter(range(100))
        calls.redo()
        assert not calls.rewind().not_restored and held(box) == before


@posix
def test_a_file_that_was_there_before_the_call_and_came_from_elsewhere_stays(box, tmp_path):
    (tmp_path / "mover.sh").write_text("mv ../theirs.csv $1; echo new > $2")
    (tmp_path / "theirs.csv").write_text("mine")
    os.utime(tmp_path / "theirs.csv", (1e9, 1e9))
    calls = Shell()
    calls("sh ../mover.sh a.csv b.csv")
    assert calls.rewind().not_restored == {"file a.csv": U.KEPT_TEXT}
    assert (box / "a.csv").read_text() == "mine" and not (box / "b.csv").exists()


@posix
def test_a_file_that_an_older_version_replaced_comes_back(box):
    (box / "data.csv").write_text("a week of work")
    before, calls = tree_of(box), Shell()
    first = calls("cp data.csv data.bak")
    calls("printf old > data.csv; touch -t 202001010000 data.csv")  # as `unzip -o` and `tar xf` do
    after = tree_of(box)
    for _ in range(2):
        assert not calls.rewind(first).not_restored and tree_of(box) == before
        calls.redo()
        assert tree_of(box) == after


@posix
@pytest.mark.parametrize("command", ["ls . && sh ../other.sh", "sh ../other.sh $PWD $TMPDIR"])
def test_what_another_program_saves_while_a_command_names_the_whole_project_stays(box, monkeypatch, command):
    monkeypatch.setenv("PWD", str(box))
    monkeypatch.setenv("TMPDIR", str(box.parent / "tmp"))
    (box.parent / "other.sh").write_text("echo new > notes.md; echo new > ../tmp/theirs.txt; echo 1 > plot.txt")
    for path in ("notes.md", "plot.txt", "../tmp/theirs.txt"):
        (box / path).write_text("old")
    calls = Shell()
    calls(command + "; echo 2 > plot.txt")  # and this one is named
    report = calls.rewind()
    assert report.not_restored == {"file notes.md": KEPT.replace(CONFLICT_TEXT, U.WIDE_TEXT)}
    assert (box / "notes.md").read_text() == "new\n" and (box / "plot.txt").read_text() == "old"
    calls.redo()
    assert not calls.rewind(force=True).not_restored and (box / "notes.md").read_text() == "old"
    assert (box / "../tmp/theirs.txt").read_text() == "new\n"


def test_a_new_case_of_a_name_is_taken_back_or_named(box):
    (box / "Data.csv").write_text("mine")
    if not (box / "data.csv").exists():
        pytest.skip("this file system tells them apart")
    calls = Shell()
    Calls.__call__(calls, "import os; os.rename('Data.csv', 'data.csv')")
    assert "data.csv" in os.listdir(box)
    calls.rewind()
    assert "Data.csv" in os.listdir(box) and (box / "Data.csv").read_text() == "mine"
    calls("mv Data.csv data.csv")
    assert calls.rewind().not_restored == {"file data.csv": "only the case of its name changed"}


@pytest.mark.parametrize("apart", [False, True])
@pytest.mark.parametrize("to", ["Data.csv", "data.csv"])
def test_a_file_that_got_its_own_name_or_a_new_case_of_it_comes_back(box, to, apart):
    (box / "Data.csv").write_text("mine, and long")
    before, calls = tree_of(box), Calls(os=os)
    if not (box / to).exists():
        pytest.skip("this file system tells them apart")
    code = [f"os.replace('Data.csv', './{to}')", f"open('{to}', 'w').write('new')"]
    first = min([calls(part) for part in (code if apart else ["; ".join(code)])])
    after = tree_of(box)
    for _ in range(2):
        assert not calls.rewind(first, preview=True).not_restored
        assert not calls.rewind(first).not_restored and tree_of(box) == before
        calls.redo()
        assert tree_of(box) == after


@posix
@pytest.mark.parametrize(
    "code",
    [
        "os.remove('Data.csv'); open('data.csv', 'w').write('new')",
        "os.rename('Data.csv', 'old.csv'); open('data.csv', 'w').write('new')",
        "os.system('rm Data.csv'); os.system('echo new > data.csv')",
        "os.system('mv Data.csv old.csv'); os.system('mkdir data.csv; mv old.csv data.csv/')",
    ],
)
def test_a_new_file_whose_name_differs_only_in_case_does_not_take_the_old_one_with_it(box, code):
    """Where the system ignores case, both names are one place: the new file goes before the old one comes back."""
    (box / "Data.csv").write_text("mine")
    before, calls = tree_of(box), Calls(os=os)
    calls(code)
    after = tree_of(box)
    for _ in range(2):
        assert not calls.rewind().not_restored and tree_of(box) == before
        assert not calls.redo().not_restored and tree_of(box) == after


@posix
def test_what_several_commands_of_one_call_did_is_put_back(box):
    results(box / "results")
    (box / "a.csv").write_text("a")
    before, calls = tree_of(box), Calls()
    calls("""import os, subprocess
def sh(command): subprocess.run(command, shell=True, check=True)
sh("mkdir out && mv results/*.csv out/")
sh("mv out out2; tar czf out.tgz out2")
sh("mv results rest")
sh("mv rest/deep a.csv out2/")
sh("rm -r out2 rest")""")
    assert not calls.rewind().not_restored and tree_of(box) == before
    calls.redo()
    calls.rewind()
    calls("""import os, subprocess
os.rename('results', 'moved')
subprocess.run('mv moved old; mv a.csv b.csv', shell=True, check=True)""")
    calls.rewind()
    assert before.items() <= tree_of(box).items()


@pytest.fixture
def twins(box):
    """Files of one size and one time, as an archive unpacks them: only their content tells them apart."""
    (box / "runs").mkdir()
    for name, text in (("runs/1.npy", "one"), ("runs/2.npy", "two"), ("runs/3.npy", "six"), ("1.npy", "ten")):
        (box / name).write_text(text)
        os.utime(box / name, (1.6e9, 1.6e9))
    with tarfile.open("new.tar", "w") as tar, zipfile.ZipFile("new.zip", "w") as archive:
        tar.add("1.npy", "runs/1.npy")
        archive.write("1.npy")
    os.remove("1.npy")
    return box


REPLACED = [
    "os.system('mv runs/2.npy runs/1.npy')",
    "os.system('cp -p runs/2.npy runs/1.npy')",
    "os.system('tar xf new.tar; ls runs')",
    "os.system('mkdir t && cp -p runs/2.npy t/1.npy && rsync -ac t/ runs/')",
    "os.system('cd runs && unzip -oq ../new.zip')",
    "os.system('sed s/one/two/ runs/1.npy > t; touch -r runs/2.npy t; cat t > runs/1.npy; touch -r t runs/1.npy')",
    "shutil.copy2('runs/2.npy', 'runs/1.npy')",
    "os.replace('runs/2.npy', 'runs/1.npy')",
    "open('runs/1.npy', 'w').write('two'); os.utime('runs/1.npy', (1.6e9, 1.6e9))",
]


@pytest.mark.parametrize("calls", [1, 2])
@pytest.mark.parametrize("code", REPLACED)
def test_a_file_that_another_of_its_size_and_time_replaced_comes_back(twins, code, calls):
    commands = ("rsync", "unzip", "os.system") if os.name == "nt" else ("rsync", "unzip")
    if any(program in code and not shutil.which(program) for program in commands):
        pytest.skip("the program is not there")
    run, before = Calls(os=os, shutil=shutil), tree_of(twins)
    first = run("shutil.copy2('runs/3.npy', 'runs/1.npy')") if calls == 2 else 1
    run(code)
    changed = tree_of(twins)
    assert changed != before and run.notes == []
    for _ in range(2):
        assert not run.rewind(first, preview=True).not_restored
        assert not run.rewind(first).not_restored and tree_of(twins) == before
        assert not run.redo().not_restored and tree_of(twins) == changed


@posix
@pytest.mark.parametrize(
    "then",
    [
        "pass",
        "open('runs/1.npy', 'a').write('more')",
        "os.system('true runs; rm -f x')",
    ],
)
def test_a_file_without_a_copy_that_another_of_its_size_and_time_replaced_is_named(twins, then):
    for name in ("a.db", "b.db"):
        (twins / name).write_text(name)
        os.utime(name, (1.6e9, 1.6e9))
    (twins.parent / "x.py").write_text("import os; os.replace('runs/2.npy', 'runs/1.npy')")
    calls = Calls(os=os)
    calls.ask = lambda approval: Answer(allow=True)
    calls(f"os.system('mv b.db a.db; {sys.executable} ../x.py'); {then}")  # no word says what the script replaces
    named = {"a.db", "b.db", "runs/1.npy", "runs/2.npy"}
    assert {note.split()[1] for note in calls.notes} == named
    assert {f"file {name}" for name in named} <= calls.rewind().not_restored.keys()


@posix
def test_what_leaves_a_file_without_a_copy_as_it_is_is_no_change(box):
    for name in (".env", "app.sqlite"):
        (box / name).write_text("KEY=1")
        os.chmod(box / name, 0o600)
    calls = Calls(os=os)
    calls.ask = lambda approval: Answer(allow=True)
    first = calls("open('out.csv', 'w').write('1')")
    calls("os.system('chmod 600 .env; chmod -R u+w .; ln app.sqlite x; ln .env y; rm x y')")
    assert calls.notes == [] and not calls.rewind(first).not_restored and not (box / "out.csv").exists()


def test_a_change_at_once_shows_also_where_the_clock_has_steps(box, monkeypatch):
    look, step = U._look, 5 * 10**6
    monkeypatch.setattr(U, "_look", lambda path: (*(x := look(path))[:4], *(y // step * step for y in x[4:])))
    for _ in range(20):
        (box / "a.csv").write_text("old")
        os.utime("a.csv", (1.6e9, 1.6e9))
        journal = U.Journal(lambda: box / "kept", None, 10**6)
        journal.save(str(box / "a.csv"))
        with open("a.csv", "r+") as file:
            file.write("new")
        os.utime("a.csv", (1.6e9, 1.6e9))
        journal.finish()
        assert [e.kind for e in journal.entries] == ["file"]


@posix
def test_a_file_that_only_looks_changed_is_no_change(twins, monkeypatch):
    """Time of change and inode also move with a link, and some systems make up a new inode each time."""
    look, sizes, same = U._look, [], U.filecmp.cmp
    monkeypatch.setattr(
        U, "_look", lambda p: (*look(p)[:3], *(next(count) if i == 0 else x for i, x in enumerate(look(p)[3:])))
    )
    monkeypatch.setattr(U.filecmp, "cmp", lambda a, b, **how: sizes.append(os.path.getsize(a)) or same(a, b, **how))
    (twins / ".env").write_text("KEY=1")
    calls = Calls(os=os)
    calls.ask = lambda approval: Answer(allow=True)
    calls("os.system('ln runs/1.npy x; rm x; cat .env runs/2.npy new.tar; true')")
    assert calls.notes == [] and calls.undo.list() == []
    size = os.path.getsize("new.tar")
    setting("undo.capture_max", size + 3)
    monkeypatch.setattr(U, "_clone", lambda src, dst: bool(shutil.copyfile(src, dst)))
    sizes.clear()
    calls("os.system('rm -f x; true runs/1.npy new.tar runs/2.npy new.zip')")  # what is compared has a limit
    before = tree_of(twins)
    assert size in sizes and sum(sizes) <= size + 3
    assert not calls.rewind().not_restored and tree_of(twins) == before


@posix
def test_a_move_is_undone_also_when_a_command_then_names_the_whole_project(box, tmp_path):
    results(box / "results")
    (tmp_path / "theirs.csv").write_text("theirs")
    before, calls = tree_of(box), Calls(os=os)
    calls.ask = lambda approval: Answer(allow=True)
    calls(f"""os.system('rm -f x; true ../theirs.csv')
os.rename('results/fit.csv', 'new.csv')
os.system('cd {box} && ls')
os.system('rm -f x; true ../theirs.csv')""")
    assert calls.undo.list()[0]["files"] == ["new.csv"]
    report = calls.rewind()
    assert not report.not_restored and tree_of(box) == before
    assert report.restored["file new.csv"].startswith("moved back to ") and len(report.restored) == 1


@posix
def test_what_a_command_made_in_a_folder_goes_after_the_folder_was_moved(box):
    results(box / "results")
    before, calls = tree_of(box), Calls(os=os)
    calls(
        "os.system('cp results/fit.csv results/new.csv; false && cp x results/other.csv')\nos.rename('results', 'old')"
    )
    report = calls.rewind()
    assert not report.not_restored and tree_of(box) == before and "other.csv" not in str(report)


def test_a_folder_that_the_write_tool_makes_goes_too(box):
    results(box / "results")
    before, calls = tree_of(box), Calls()
    first = calls("import os; os.rename('results', 'old')")
    calls.undo.before(calls.ns, None, label="write results/new/a.md", turn=2)
    calls.undo.save_file(box / "results/new/a.md")
    (box / "results/new").mkdir(parents=True)
    (box / "results/new/a.md").write_text("new")
    calls.undo.after(calls.ns)
    after = tree_of(box)
    assert not calls.rewind(first).not_restored and tree_of(box) == before
    assert not calls.redo().not_restored and tree_of(box) == after


@posix
@pytest.mark.parametrize("later", ["results", "results/fit.csv", "r2.csv"])
@pytest.mark.parametrize("where", [".", "../away"])
def test_what_a_command_moved_beyond_the_limit_is_not_forgotten(box, tmp_path, monkeypatch, where, later):
    """Also when the next command of the call names it: it was there before."""
    monkeypatch.setattr(U, "NAMED_MAX", 1)
    monkeypatch.setattr(U, "iglob", lambda *args, **more: iter(sorted(glob.iglob(*args, **more))))
    (box / where).mkdir(exist_ok=True)
    (box / where / "r1.csv").write_text("the first")
    if later == "r2.csv":
        (box / where / later).write_text("mine")
    else:
        results(box / where / "results")
    before, calls = held(tmp_path), Shell()
    Calls.__call__(
        calls,
        f"""import subprocess
subprocess.run('mkdir {box}/t && mv r* {box}/t/', shell=True, cwd='{where}')
subprocess.run('mv {later} old', shell=True, capture_output=True, cwd='{where}')""",
    )
    assert not (box / where / later).exists()
    report = calls.rewind(confirm=lambda path: True)
    assert before <= held(tmp_path) and U.KEPT_TEXT in report.not_restored.values(), report


@posix
def test_a_file_that_a_command_changed_unseen_is_not_taken_for_the_old_one_later(box):
    results(box / "results")
    (box.parent / "clean.py").write_text("open('results/fit.csv', 'w').write('worse')")
    calls = Calls(sys=sys)
    calls("""import subprocess
subprocess.run([sys.executable, '../clean.py'])
subprocess.run(['mv', 'results', 'old'])""")
    report = calls.rewind()
    assert report.not_restored["file results/fit.csv"] == "it was changed by a command or compiled code"
    assert report.not_restored["file old/fit.csv"] == U.KEPT_TEXT and (box / "results/deep/b.csv").exists()


@posix
@pytest.mark.parametrize(
    ("script", "then", "left"),
    [
        ("os.remove('a.csv')", "open('a.csv', 'w').write('new')", "new"),
        ("open('a.csv', 'w').write('worse')", "open('a.csv', 'w').write('new')", "worse"),
        ("open('b.csv', 'w').write('1')", "open('b.csv', 'w').write('2')", "1"),
        # a new file with an old time
        ("shutil.copy2('a.csv', 'b.csv')", "os.system('rm -f x; true b.csv')", "mine"),
        ("shutil.copy2('a.csv', 'b.csv')", "os.rename('c.csv', 'd.csv'); os.system('echo worse > b.csv')", "mine"),
    ],
)
def test_what_a_command_did_unseen_is_named_also_when_the_call_then_names_the_file(box, script, then, left):
    for name in ("a.csv", "c.csv"):
        (box / name).write_text("mine")
        os.utime(box / name, (1e9, 1e9))
    (box.parent / "script.py").write_text(f"import os, shutil; {script}")
    calls = Calls(os=os, sys=sys)
    calls.ask = lambda approval: Answer(allow=True)
    calls(f"os.system(sys.executable + ' ../script.py'); {then}")
    name = "b.csv" if "b.csv" in script else "a.csv"
    why = U.APPEARED_TEXT if name == "b.csv" else "it was changed by a command or compiled code"
    what = "created" if name == "b.csv" else "changed"
    assert calls.notes[0] == f"note: {name} was {what} without an undo copy ({why})."
    after = tree_of(box)
    for _ in range(2):
        report = calls.rewind()
        assert report.not_restored == {f"file {name}": why} and (box / name).read_text() == left, report
        calls.redo()
        assert tree_of(box) == after


@posix
@pytest.mark.parametrize(
    ("code", "named"),
    [
        ("run('d/a.csv'); os.replace('c.csv', 'd/a.csv')", ["d/a.csv"]),
        ("run('d/a.csv'); os.rename('d', 'e')", ["e/a.csv"]),
        ("run('d/new.csv'); os.rename('d', 'e')", ["e/new.csv"]),
        ("os.rename('d', 'e'); run('e/a.csv')", ["e/a.csv"]),
        ("os.rename('d/a.csv', 'b.csv'); run('b.csv')", ["b.csv", "d/a.csv"]),
        ("os.rename('d/a.csv', 'b.csv'); run('b.csv'); open('b.csv', 'w').write('new')", ["b.csv", "d/a.csv"]),
        ("run(); os.rename('d', 'e'); os.rename('e/a.csv', 'd'); run('d')", ["d", "e/a.csv"]),
        ("run(); os.rename('d', '../elsewhere'); os.rename('../theirs', 'd')", []),
        ("open('d/b.csv', 'w').write('new'); run(); os.rename('d', 'e'); os.rename('e/b.csv', 'b.csv')", []),
    ],
)
def test_what_a_command_did_unseen_is_named_also_where_python_moves_files(box, code, named):
    for name in ("project/d", "theirs"):
        (box.parent / name).mkdir()
        (box.parent / name / "a.csv").write_text("mine")
    (box / "c.csv").write_text("also mine")
    (box.parent / "script.py").write_text("import sys; [open(x[:-1], 'w').write('worse') for x in sys.argv[1:]]")
    before, calls = tree_of(box.parent), Calls(os=os, sys=sys)
    calls.ask = lambda approval: Answer(allow=True)
    calls("run = lambda *names: os.system(' '.join([sys.executable, '../script.py', *(name + '_' for name in names)]))")
    first = calls(code)
    after = tree_of(box.parent)
    for _ in range(2):
        report = calls.rewind(first, confirm=lambda path: True)
        assert sorted(report.not_restored) == [f"file {name}" for name in named]
        left = {name for name, text in tree_of(box.parent).items() if before.get(name) != text}
        assert len(left) == bool(named) and before.keys() <= tree_of(box.parent).keys()
        calls.redo()
        assert tree_of(box.parent) == after


@posix
def test_a_copy_stays_when_a_later_command_may_have_deleted_the_original(box, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(box.parent / "tmp"))
    (box.parent / "tmp/x.log").write_text("theirs")
    calls = Shell()
    first = calls("cp $TMPDIR/x.log backup.csv")
    calls("find $TMPDIR -name 'x*' -delete")
    assert calls.rewind(first).not_restored == {"file backup.csv": U.KEPT_TEXT} and b"theirs" in held(box)


@posix
@pytest.mark.parametrize(
    ("code", "copy"),
    [
        ("os.system('cp data/a.csv a.bak; echo new > data/a.csv')", "a.bak"),
        ("os.system('cat data/a.csv > old.csv; sed s/the/my/ old.csv > data/a.csv')", "old.csv"),
        ("os.system('cp -R data data.bak; echo new > data/a.csv')", "data.bak/a.csv"),
        ("os.system('cp data/a.csv theirs.csv; echo new > data/a.csv')", "theirs.csv"),
        ("shutil.copy('data/a.csv', 'a.bak'); open('data/a.csv', 'w').write('new')", "a.bak"),
    ],
)
def test_a_copy_of_a_file_that_the_person_went_on_with_stays(box, code, copy):
    (box / "data").mkdir()
    for name, text in (("data/a.csv", "the old text"), ("data/b.csv", "other"), ("theirs.csv", "more")):
        (box / name).write_text(text)
    before, calls = tree_of(box), Calls(os=os, shutil=shutil)
    calls(f"{code}; open('data/b.csv', 'w').write('new'); open('new.csv', 'w').write('new')")
    with open("data/a.csv", "a") as file:
        file.write("and mine")
    for preview in (True, False):
        report = calls.rewind(preview=preview)
        kept = {name for name, why in report.not_restored.items() if why == U.KEPT_TEXT}
        assert "file data/a.csv" in report.not_restored and f"file {copy}" in kept
    assert (box / copy).read_text() == "the old text" and (box / "data/b.csv").read_text() == "other"
    assert not (box / "new.csv").exists()
    calls.redo()
    assert not calls.rewind(force=True).not_restored and tree_of(box) == before


@posix
@pytest.mark.parametrize(
    "command",
    [
        "echo 1 > new.csv 2> /dev/null",
        "ls . > new.csv; cd results",
        "echo '3 / 4' '~ x' > new.csv",
        "cp -r results new.csv",
        "cd results && echo 1 > new.csv",
        "cd results && echo 1 > new.csv && cd ..",
        "cd results/deep && cp b.csv ../..",
        "rm results/last",
        "rm results/last && ln -s deep results/last",
        "cp results/fit.csv new.csv && touch -t 202001010000 new.csv",  # rsync and tar also keep whole seconds only
        # it only looks at a folder above the project, or at the temporary one, and takes nothing away
        "ls .. > new.csv",
        "ls $TMPDIR; echo 1 > new.csv",
        "cd $TMPDIR && echo 1 > $OLDPWD/new.csv",
        "mkdir out && (ls ..; find $TMPDIR -name '*.log') | sort > out/list.txt",
    ],
)
def test_nothing_else_keeps_what_a_command_made(box, command, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(box.parent / "tmp"))
    monkeypatch.setattr(U, "NAMED_MAX", 6)
    results(box / "results")
    os.utime(box / "results/fit.csv", (time.mktime((2020, 1, 1, 0, 0, 0, 0, 0, -1)) + 0.5,) * 2)
    before, calls = tree_of(box), Shell()
    calls(command)
    assert calls.notes == [] and not calls.rewind().not_restored and tree_of(box) == before


@pytest.mark.parametrize("number", [1, 2])
@pytest.mark.parametrize(
    "code",
    [
        ["shutil.move('a.txt', tmp + '/p')", "shutil.move(tmp + '/p', 'c.txt')"],
        ["shutil.move('a.txt', tmp + '/p')", "os.remove(tmp + '/p')"],
        ["shutil.move('d', tmp + '/p')", "shutil.rmtree(tmp + '/p')"],
        ["t = tempfile.TemporaryDirectory(); shutil.move('a.txt', t.name)", "t.cleanup()"],
    ],
)
def test_a_file_of_the_person_stays_theirs_in_the_temporary_folder(box, tmp_path, code, number):
    """What the call made there is nobody's business, but not what it moved there."""
    (box / "d").mkdir()
    for name in ("a.txt", "d/b.txt"):
        (box / name).write_text("mine")
    before, calls = tree_of(box), Calls(os=os, shutil=shutil, tempfile=tempfile, tmp=str(tmp_path / "tmp"))
    first = min([calls(part) for part in (code if number == 2 else ["; ".join(code)])])
    after = tree_of(box)
    for _ in range(2):
        report = calls.rewind(first)
        assert not report.not_restored and tree_of(box) == before, report
        calls.redo()
        assert tree_of(box) == after


@posix
def test_a_comment_in_the_text_of_a_shell_hides_nothing_from_undo(box):
    results(box / "results")
    before, calls = tree_of(box), Shell()
    calls("bash -c '\n# clean up\nrm -r results\n'")
    assert not (box / "results").exists()
    assert not calls.rewind().not_restored and tree_of(box) == before


@posix
def test_a_program_of_the_project_with_the_name_of_a_reading_one_is_watched(box):
    """As with any script, what it changed is named. It is not taken for one that only looks."""
    (box / "date").write_text("#!/bin/sh\necho gone > keep.csv\n")
    (box / "date").chmod(0o755)
    (box / "keep.csv").write_text("mine")
    calls = Shell()
    calls("./date")
    assert "file keep.csv" in calls.rewind().not_restored


@posix
@pytest.mark.parametrize("delete", ["; find $TMPDIR -name 'x*' -delete", " && sort -o $TMPDIR/x.log /dev/null"])
@pytest.mark.parametrize("calls", [1, 2])
def test_what_a_command_made_of_a_folder_it_only_names_stays(box, monkeypatch, delete, calls):
    """The first program only looks, and tells another one what to take."""
    monkeypatch.setenv("TMPDIR", str(box.parent / "tmp"))
    (box.parent / "tmp/x.log").write_text("theirs")
    run, make = Shell(), "find $TMPDIR -name 'x*' | xargs tar czf logs.tgz"
    first = run(make + delete * (calls == 1))
    if calls == 2:
        run(f"true{delete}")
    assert b"theirs" not in held(box.parent / "tmp")
    run.rewind(first)
    assert b"theirs" in held(box)


@posix
@pytest.mark.parametrize(
    ("change", "stays"),
    [
        ("sh ../clean.sh", True),
        ("f=$(ls raw/de*/fit.csv); echo worse > $f", True),
        ("echo worse > `ls raw/deep/*.csv`", True),
        ("ls -l . > list.txt", False),
        ("true", False),
    ],
)
def test_a_backup_stays_when_a_change_of_the_file_could_not_be_seen(box, monkeypatch, change, stays):
    monkeypatch.setattr(U, "SCAN_MAX", 10)
    (box / "raw/deep").mkdir(parents=True)
    for i in range(12):
        (box / f"raw/{i}").touch()
    (box / "raw/deep/fit.csv").write_text("the only copy")
    (box.parent / "clean.sh").write_text("for f in raw/de*/fit.csv; do echo worse > $f; done")
    calls = Shell()
    first = Calls.__call__(calls, "import shutil; shutil.copy('raw/deep/fit.csv', 'backup.csv')")
    calls(change)
    for force in (False, True):
        report = calls.rewind(first, force=force)
        assert report.not_restored == ({"file backup.csv": U.KEPT_TEXT} if stays else {})
        assert b"the only copy" in held(box) and (box / "backup.csv").exists() is stays
        assert not (box / "list.txt").exists()
        calls.redo()


@posix
def test_the_files_of_the_session_are_not_put_back(box):
    folder = box / ".pyptr/sessions"
    folder.mkdir(parents=True)
    (folder / "s1.jsonl").write_text("one line\n")
    calls = Shell()
    calls("cp -r .pyptr copy; echo 'another line' >> .pyptr/sessions/s1.jsonl")
    calls.rewind()
    assert (folder / "s1.jsonl").read_text() == "one line\nanother line\n" and not (box / "copy").exists()


def test_what_undo_keeps_of_a_folder_is_limited(box, monkeypatch):
    monkeypatch.setattr(U, "NAMED_MAX", 20)
    for n in range(30):
        (box / f"many/{n}").mkdir(parents=True)
        (box / f"many/{n}/f").touch()
    (box / "one.txt").write_text("old")
    read, scandir = [], os.scandir
    files = U.Journal(lambda: box.parent / "kept", str(box), 1000)
    files.scan = {}  # the list of the project has a limit of its own
    monkeypatch.setattr(os, "scandir", lambda path: read.append(path) or scandir(path))
    files.watch([("many", str(box)), ("many/*", str(box)), ("one.txt", str(box))])
    read = [path for path in read if str(path).startswith(str(box))]  # not what cleans up after other tests
    assert len(files.entries) <= 20 + 31 + 1 and len(read) < 60, "no more is read than is kept"
    assert files.seen[str(box / "one.txt")].kind == "file"


def test_undo_never_removes_a_file_somebody_else_made(box):
    def user_saves():
        with unseen():
            Path("notes.txt").write_text("mine")

    calls = Calls(user_saves=user_saves)
    calls("x = 1\nuser_saves()")
    calls.rewind()
    assert (box / "notes.txt").read_text() == "mine"


def test_calls_that_start_nothing_never_list_the_project(monkeypatch):
    listed = []
    monkeypatch.setattr(U, "_inventory", lambda root: listed.append(root) or ({}, True))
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


def test_what_a_c_class_with_attributes_holds_is_named():
    a, b = socket.socketpair()
    dice = random.Random(1)
    calls = Calls(a=a, dice=dice)
    calls("a.close(); dice.note = 1; dice.random()")
    b.close()
    report = calls.rewind()  # a class of C code can look like one made by a `class` statement
    assert report.not_restored.keys() == {"object a", "object dice"} and not report.restored


def picture(figure):
    data = io.BytesIO()
    figure.savefig(data, format="rgba", dpi=30)
    return data.getvalue()


def line_plot():
    figure = pytest.importorskip("matplotlib.figure").Figure()
    axes = figure.subplots()
    axes.plot([1, 2, 3])
    axes.scatter([0, 1], [1, 2])
    return figure


@pytest.mark.parametrize(
    "code",
    [
        "axes.plot([9, 1, 1]); axes.set_xlabel('X')",
        "axes.grid(True); axes.tick_params(labelsize=20)",
        "axes.lines[0].set_ydata([5, 5, 9]); axes.legend(['new'])",
        "axes.scatter([1, 5], [3, 9], c=[1, 2]); figure.savefig(io.BytesIO(), dpi=50)",
        "axes.clear()",
        "axes.collections[0].set_color('red')",
    ],
)
@pytest.mark.parametrize("shown", [False, True])
def test_a_figure_drawn_after_the_call_is_restored(code, shown, capsys):
    before = picture(line_plot())
    figure = line_plot()
    calls = Calls(figure=figure, axes=figure.axes[0], io=io)
    if shown:
        picture(figure)
    calls(code)
    after = picture(figure)
    assert after != before
    for force in (False, True):
        report = calls.rewind(force=force)
        assert set(report.restored.values()) == {"restored"} and not report.not_restored
        assert picture(figure) == before
        assert not calls.redo().not_restored and picture(figure) == after
    calls.rewind()
    del report
    gc.collect()
    assert capsys.readouterr().err == ""  # no callback of a transform that is gone fails


def image_plot(figure):
    figure.subplots().imshow([[1, 2], [3, 4]])


def shared_plots(figure):
    left, right = figure.subplots(1, 2, sharey=True)
    left.plot([1, 2, 3])
    right.plot([5, 9])


def contour_plot(figure):
    figure.colorbar(figure.subplots().contourf([[1, 2], [3, 4]]))


@pytest.mark.parametrize("plot", [image_plot, shared_plots, contour_plot])
@pytest.mark.parametrize("code", ["axes.twinx().plot([9, 1])", "figure.delaxes(axes)", "figure.clear()"])
def test_which_plots_share_an_axis_is_restored(plot, code):
    kind = pytest.importorskip("matplotlib.figure").Figure
    plot(figure := kind())
    plot(other := kind())
    calls = Calls(figure=figure, axes=figure.axes[0])
    calls(code)
    assert not calls.rewind().not_restored and picture(figure) == picture(other)


def projected_plot(projection):
    figure = pytest.importorskip("matplotlib.figure").Figure()
    if projection == "polar":
        figure.add_subplot(projection="polar").plot([1, 2], [3, 4])
        return figure
    axes = figure.add_subplot(projection="3d")
    axes.plot([1, 2], [3, 4], [5, 6])
    axes.scatter([1, 2, 1], [3, 4, 4], [5, 6, 5], c=[1, 2, 3])
    axes.bar3d([1], [3], [5], 0.2, 0.2, 0.2)
    return figure


@pytest.mark.parametrize(
    ("projection", "code"),
    [
        ("3d", "axes.set_title('Z'); axes.set_xlabel('u'); axes.set_ylabel('a long label')"),
        ("3d", "axes.view_init(80, 10); axes.lines[0].set_color('red')"),
        ("3d", "axes.collections[0].set_alpha(0.2); axes.collections[1].set_facecolor('red')"),
        ("3d", "axes.tick_params(labelsize=20)"),
        ("polar", "axes.set_xlim(0, 2)"),
        ("polar", "axes.grid(False)"),
        ("polar", "axes.clear()"),
        ("polar", "axes.set_facecolor('yellow'); axes.spines['polar'].set_visible(False)"),
        ("polar", "axes.set_xticks([1, 2], ['a', 'b'])"),
        ("3d", "axes.set_xticks([1, 2])"),
    ],
)
@pytest.mark.parametrize("shown", [False, True])
def test_a_plot_with_a_projection_drawn_after_the_call_is_restored(projection, code, shown):
    before = picture(projected_plot(projection))
    figure = projected_plot(projection)
    calls = Calls(figure=figure, axes=figure.axes[0])
    if shown:
        picture(figure)
    calls(code)
    after = picture(figure)
    assert after != before
    assert not calls.rewind().not_restored and picture(figure) == before
    assert not calls.redo().not_restored and picture(figure) == after


def test_what_a_person_changed_in_a_3d_plot_since_is_kept():
    figure = projected_plot("3d")
    axes = figure.axes[0]
    calls = Calls(axes=axes)
    calls("axes.set_xlabel('u'); axes.lines[0].set_color('red'); axes.collections[1].set_alpha(0.5)")
    axes.xaxis.label.set_rotation(45)  # drawing turns only a long label
    axes.lines[0].set_marker("o")
    axes.collections[1].set_facecolor("green")
    picture(figure)
    assert calls.rewind().not_restored == {"object axes": f"only in part: {KEPT}"}
    assert (axes.get_xlabel(), axes.xaxis.label.get_rotation(), axes.lines[0].get_marker()) == ("u", 45, "o")
    assert axes.collections[1].get_alpha() == 0.5


def test_a_figure_that_the_call_made_goes_also_when_it_was_drawn():
    calls = Calls(Figure=pytest.importorskip("matplotlib.figure").Figure)
    calls("figure = Figure(); axes = figure.subplots(); line = axes.plot([1, 2])[0]; title = axes.set_title('t')")
    picture(calls.ns["figure"])
    assert not calls.rewind().not_restored and not calls.ns.keys() & {"figure", "axes", "line", "title"}


def test_an_axis_of_dates_is_restored():
    def plot():
        figure = pytest.importorskip("matplotlib.figure").Figure()
        figure.subplots().plot(pd.date_range("2020-01-01", periods=3).to_pydatetime(), [1, 2, 3])
        return figure

    figure = plot()
    calls = Calls(figure=figure)
    calls("figure.axes[0].set_xticks([0, 1], ['p', 'q'])")
    picture(figure)
    assert not calls.rewind().not_restored and picture(figure) == picture(plot())


def test_what_a_person_changed_in_a_figure_since_is_kept():
    figure = line_plot()
    axes = figure.axes[0]
    calls = Calls(axes=axes)
    calls("axes.set_title('new'); axes.set_ylim(0, 50)")
    axes.set_xlabel("mine")  # another part than those of the call
    picture(figure)
    assert not calls.rewind(preview=True).not_restored
    axes.set_title("mine")
    axes.set_ylim(0, 7)
    picture(figure)
    assert calls.rewind().not_restored == {"object axes": f"only in part: {KEPT}"}
    assert (axes.get_title(), axes.get_xlabel(), axes.get_ylim()) == ("mine", "mine", (0, 7))
    calls("axes.grid(True)")
    axes.xaxis.majorTicks[0].label1.set_rotation(45)
    assert calls.rewind().not_restored and axes.xaxis.majorTicks[0].label1.get_rotation() == 45
    calls("axes.lines[0].set_color('red')")
    axes.lines[0].set_ydata([9, 9, 9])
    assert calls.rewind().not_restored == {"object axes": f"only in part: {KEPT}"}


def test_a_title_that_a_person_moved_since_is_kept():
    figure = line_plot()
    calls = Calls(axes=(axes := figure.axes[0]))
    calls("axes.set_title('new')")
    picture(figure)
    axes.title.set_x(0.2)
    picture(figure)
    assert calls.rewind().not_restored == {"object axes": f"only in part: {KEPT}"}
    assert axes.title.get_position()[0] == 0.2


@pytest.mark.parametrize(
    "code",
    [
        "axes.xaxis.majorTicks[0].label1.set_color('red')",
        "axes.get_yticklabels()[0].set_color('red')",
        "axes.lines[0].set_ydata([3e7, 4e7, 9e7])",
        "axes.clear()",
    ],
)
@pytest.mark.parametrize(("big", "scale"), [(1, "linear"), (1e7, "linear"), (1e7, "log")])
def test_ticks_and_offsets_that_drawing_makes_after_the_call_are_no_change(code, big, scale):
    def plot():
        figure = pytest.importorskip("matplotlib.figure").Figure()
        axes = figure.subplots()
        axes.plot([big, 2 * big, 3 * big])
        axes.set_yscale(scale)
        axes.minorticks_on()
        return figure

    figure = plot()
    calls = Calls(axes=figure.axes[0])
    calls(code)
    after = picture(figure)
    assert not calls.rewind().not_restored and picture(figure) == picture(plot())
    assert not calls.redo().not_restored and picture(figure) == after


def test_a_line_follows_the_scale_that_a_redo_brings_back():
    figure = line_plot()
    figure.axes[0].set_yscale("log")
    before = picture(figure)
    calls = Calls(axes=figure.axes[0])
    calls("axes.set_yscale('linear')")
    after = picture(figure)
    assert not calls.rewind().not_restored and picture(figure) == before
    assert not calls.redo().not_restored and picture(figure) == after


def test_an_object_that_is_restored_except_for_a_part_is_named_so():
    calls = Calls(x=Point(1, [ValueError("a")]))
    calls("x.x = 2")
    assert calls.rewind().not_restored["object x"].startswith("only in part: it may have changed; ValueError: ")
    assert calls.ns["x"].x == 1


def test_a_tensor_with_its_gradient():
    torch = pytest.importorskip("torch")
    x = torch.ones(3, requires_grad=True)
    calls = Calls(x=x)
    calls("x.sum().backward()")
    calls("x.sum().backward()")  # adds to the gradient in place
    calls("x.requires_grad_(False); x[0] = 5")
    assert calls.rewind().restored == {"object x": "restored"} and x.requires_grad and x.tolist() == [1, 1, 1]
    assert calls.rewind().restored and x.grad.tolist() == [1, 1, 1]
    assert calls.rewind().restored and x.grad is None
    assert calls.redo().restored and x.grad.tolist() == [1, 1, 1]
    y = torch.ones(3)
    calls = Calls(y=y, x=torch.ones(3, requires_grad=True))
    calls("y.mul_(x)")
    assert y.requires_grad and calls.rewind().restored and not y.requires_grad


@pytest.mark.parametrize("view", [lambda x: x.conj(), lambda x: x[:1].conj().imag, lambda x: x[:1].real])
def test_a_view_of_a_complex_tensor(view):
    torch = pytest.importorskip("torch")
    x = view(torch.ones(3, dtype=torch.complex64))
    before = x.tolist()
    calls = Calls(x=x)
    calls("x.add_(1)")
    assert calls.rewind().restored == {"object x": "restored"} and x.tolist() == before


def test_a_tensor_that_was_resized():
    torch = pytest.importorskip("torch")
    x = torch.ones(3)
    calls = Calls(x=x)
    calls("x.resize_(5); x.fill_(9)")
    assert calls.rewind().restored == {"object x": "restored"} and x.tolist() == [1, 1, 1]
    assert calls.redo().restored and x.tolist() == [9] * 5


def test_a_sparse_tensor_is_named():
    torch = pytest.importorskip("torch")
    calls = Calls(x=torch.eye(2).to_sparse())
    calls("x.mul_(3)")
    assert calls.rewind().not_restored == {"object x": "it may have changed; Tensor: a sparse tensor is not copied"}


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
    assert calls.rewind().not_restored == {"object m": KEPT} and calls.ns["m"] is None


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
    found, whole = U._inventory(box)
    assert len(found) <= 11 and not whole and U._inventory(None) == ({}, False)


def test_a_file_is_changed_also_when_its_copy_cannot_be_stored(box, monkeypatch):
    (box / "a").write_text("old")

    def fails(self):
        raise U.PyptrError("no session folder")

    monkeypatch.setattr(Checkpoints, "_folder", fails)
    calls = Calls()
    calls("open('a', 'w').write('new')")
    assert (box / "a").read_text() == "new" and "without an undo copy" in calls.notes[0]


# ---- how a rewind goes


def test_a_report_shows_itself_as_its_text():
    calls = Calls()
    calls("n = 1")
    assert repr(calls.rewind()) == "object n: removed (created by the call)"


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
    (box / "c.txt").write_text("mine")
    calls = Calls(x=1, y=[1], os=os)
    first = calls("x = 2\ny.append(2)\nz = 1\nopen('a.txt','w').write('new')\nopen('b.txt','w').close()")
    calls("x = 3\ny.append(3)\nopen('a.txt','w').write('newer')")
    calls("w = 1; os.rename('c.txt', 'd.txt')")
    calls.ns["w"] = 2
    ns = dict(calls.ns)
    told = calls.rewind(first, preview=True)
    assert calls.ns == ns and calls.ns["y"] == [1, 2, 3] and (box / "a.txt").read_text() == "newer"
    did = calls.rewind(first)
    assert told.not_restored == {"object w": TOLD} and did.not_restored == {"object w": KEPT}
    assert told.checkpoints == did.checkpoints and told.restored.keys() == did.restored.keys()
    assert told.restored["object z"] == "would be removed" and told.restored["file a.txt"] == "would be restored"
    assert told.restored["file d.txt"] == f"would be {did.restored['file d.txt']}"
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


def test_the_notes_of_a_later_version_with_more_in_a_row_are_read(box, tmp_path):
    (box / "a.txt").write_text("old")
    keep = tmp_path / "undo" / "s1"
    first = Calls(keep)
    first("open('a.txt', 'w').write('new')")
    note = keep / "1" / "undo.json"
    row = json.loads(note.read_text())
    row["files"] = [[*file, "more"] for file in row["files"]]
    note.write_text(json.dumps(row))
    later = Calls(keep)
    assert [call["files"] for call in later.undo.list()] == [["a.txt"]]
    assert not later.rewind().not_restored and (box / "a.txt").read_text() == "old"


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
    gc.collect()
    report = Calls(keep).rewind()
    assert (box / "small.txt").read_text() == "old" and not (box / "large.bin").exists()
    assert "undo.capture_max" in report.not_restored["file large.bin"]


def test_what_a_killed_process_changed_is_known_later(box, tmp_path):
    keep = tmp_path / "undo" / "s1"

    def die():
        raise KeyboardInterrupt  # so that the call has no end

    for name in "abc":
        (box / f"{name}.csv").write_text("old")
    calls = Calls(keep, die=die)
    calls.undo.position = 4
    with pytest.raises(KeyboardInterrupt):
        calls("""import os
os.remove('b.csv'); open('c.csv', 'r+').close()
with open('a.csv', 'w') as file: file.write('half')
die()""")
    for how, text in (({}, "half"), ({"force": True}, "old")):
        later = Calls(keep)
        (row,) = later.undo.list()
        assert row["files"] == ["b.csv", "a.csv"] and later.undo.places == {1: 4}
        report = later.rewind(**how)
        assert (box / "a.csv").read_text() == text and (box / "b.csv").read_text() == "old"
        assert report.not_restored == ({} if how else {"file a.csv": KEPT})
        later.redo()
    later.rewind(force=True)
    assert Calls(keep).undo.list() == []
    assert not list(keep.rglob("*.jsonl"))


def test_a_file_that_a_killed_process_renamed_is_moved_back(box, tmp_path):
    keep = tmp_path / "undo/s1"
    (box / "a").write_text("mine")
    calls = Calls(keep)
    calls.undo.before(calls.ns, "", label="", turn=1)
    calls.undo.save_file(box / "a", to=box / "b")
    os.rename("a", "b")  # and nothing comes after it
    later = Calls(keep)
    assert later.rewind().not_restored == {"file b": KEPT}
    later.redo()
    assert not later.rewind(force=True).not_restored
    assert (box / "a").read_text() == "mine" and not (box / "b").exists()


def test_a_file_that_a_killed_process_replaced_by_one_of_its_size_and_time_comes_back(box, tmp_path):
    for name in ("one", "two", "six"):
        (box / name).write_text(name)
        os.utime(box / name, (1.6e9, 1.6e9))
    calls = Calls(tmp_path / "undo/s1")
    calls.undo.before(calls.ns, "", label="", turn=1)
    for name in ("one", "six"):
        calls.undo.save_file(box / name)
    shutil.copy2("two", "one")  # and nothing comes after it
    later = Calls(tmp_path / "undo/s1")
    assert later.undo.list()[0]["files"] == ["one"]
    assert not later.rewind(force=True).not_restored and (box / "one").read_text() == "one"


def test_the_list_of_a_running_call_goes_when_it_ends(box, tmp_path):
    calls = Calls(tmp_path / "undo/s1")
    calls("open('a', 'w').close()")
    calls("open('b', 'w').close(); import os; os.remove('b'); x = 1")
    calls("open('b', 'w').close(); os.remove('b')")
    assert not list(tmp_path.rglob("*.jsonl")) and len(list(tmp_path.rglob("undo.json"))) == 1


@posix
def test_restored_files_have_the_owner_they_had(box, monkeypatch):
    for name in ("a", "b", "d/c"):
        (box / name).parent.mkdir(exist_ok=True)
        (box / name).write_text("old")
    os.symlink("a", box / "l")
    calls, given = Calls(), []
    calls("import os; open('a', 'w').write('new'); [os.remove(p) for p in ('b', 'd/c', 'l')]; os.rmdir('d')")
    mine = os.lstat(box).st_uid
    monkeypatch.setattr(os, "chown", lambda path, *owner, **how: given.append((Path(path).name[:1], owner[0])))
    assert not calls.rewind().not_restored
    assert sorted(given) == [(name, mine) for name in "abcdl"]


@posix
@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root may read everywhere")
def test_a_folder_that_cannot_be_read_is_no_obstacle(box, tmp_path):
    (tmp_path / "undo/s1").mkdir(parents=True)
    for closed in ("undo/s1", "undo"):
        (tmp_path / closed).chmod(0)
        try:
            assert Calls(tmp_path / "undo/s1").undo.list() == []
        finally:
            (tmp_path / closed).chmod(0o700)


def test_an_undo_history_that_nobody_holds_is_freed_at_once(box):
    import gc

    ns, undo = {"d": [1]}, Checkpoints()
    gc.disable()
    try:
        undo.before(ns, "d.append(1)", label="", turn=1)
        undo.save_file(box / "f")
        ns["d"].append(1)
        undo.after(ns)
        gone = weakref.ref(undo)
        del undo
        assert gone() is None
    finally:
        gc.enable()


def test_a_damaged_folder_is_no_obstacle(box, tmp_path):
    keep = tmp_path / "undo" / "s1"
    for id, text in enumerate(("", "[]", '{"turn": 1}', '{"files": [[1]], "objects": [], "place": 0}'), start=1):
        (keep / str(id)).mkdir(parents=True)
        (keep / str(id) / "undo.json").write_text(text)
    (keep / "4" / "undo.json").rename(keep / "4" / "undo.jsonl")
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
        assert list(left.values()).count(KEPT) == 3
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
        assert told.restored.keys() == done.restored.keys() and told.not_restored.keys() == done.not_restored.keys()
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


def test_a_ctrl_c_while_things_move_waits_for_the_end_of_the_call(box):
    (box / "f").write_text("old")
    calls = Calls(d=[1], e=[1], n=1)
    pressing = True

    class Pressed(list):
        def clear(self):
            if pressing:
                signal.raise_signal(signal.SIGINT)
            super().clear()

    calls.ns["d"] = Pressed([1])
    first = calls("d.append(2); e.append(2); n = 2; open('f', 'w').write('new')")
    calls("y = 1")
    with pytest.raises(KeyboardInterrupt):
        calls.rewind(first)
    assert calls.ns["d"] == calls.ns["e"] == [1] and calls.ns["n"] == 1 and (box / "f").read_text() == "old"
    assert calls.undo.list() == [] and "y" not in calls.ns
    with pytest.raises(KeyboardInterrupt):
        calls.redo()
    pressing = False
    calls.redo()
    assert calls.ns["d"] == calls.ns["e"] == [1, 2] and calls.ns["y"] == 1 and (box / "f").read_text() == "new"
    assert not calls.rewind(first).not_restored


def test_a_ctrl_c_leaves_the_caller_the_report_of_what_moved():
    class Pressed(list):
        def clear(self):
            signal.raise_signal(signal.SIGINT)
            super().clear()

    calls = Calls(d=Pressed([1]), e=[1])
    first, second = calls("e.append(2)"), calls("d.append(2)")
    for change in (lambda **how: calls.rewind(first, **how), calls.redo) * 2:
        report = U.RewindReport()
        with pytest.raises(KeyboardInterrupt):
            change(report=report)
        assert report.checkpoints == [second] and report.restored == {"object d": "restored"}
    assert calls.ns["d"] == calls.ns["e"] == [1, 2] and [c["id"] for c in calls.undo.list()] == [first, second]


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
    path = str(box / "q")
    for n, entry in enumerate([
        [path, "weird", "", [33188, 1, 1], None, [0, 0]],
        [path, "symlink", "\0", [41453, 1, 1], None, None],
        [path, "moved", "\0", None, None, None],
        ["a\0b", "absent", "", None, None, None],
        [str(box / ".pyptr/settings.json"), "symlink", "x", [41453, 1, 1], None, None],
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
@posix
def test_a_file_in_a_protected_folder_is_restored_in_place(box):
    (box / "d").mkdir()
    (box / "d/f").write_text("old text")
    (box / "d").chmod(0o500)
    try:
        calls = Calls()
        calls("open('d/f', 'w').write('new')")
        assert calls.rewind().restored == {"file d/f": "restored"} and (box / "d/f").read_text() == "old text"
        assert calls.redo().restored == {"file d/f": "restored"} and (box / "d/f").read_text() == "new"
    finally:
        (box / "d").chmod(0o700)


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
