"""Namespaces, layers, snapshots and the blocks the model reads."""

import json
import math
import os
import re
import sys
import threading
import types
import weakref
from collections import deque
from unittest import mock

import pytest

from pyptr import _workspace
from pyptr._evaluate import evaluate
from pyptr._text import tokens
from pyptr._workspace import (
    Layer,
    caller_frame,
    diff,
    environment_block,
    has_locals,
    of_frame,
    snapshot,
    user_ran,
    workspace_block,
    write_back,
)

COUNT = 7

# ---------------------------------------------------------------- the caller


def test_caller_frame_skips_pyptr_the_library_and_packages(tmp_path):
    assert caller_frame() is sys._getframe()
    seen = []
    code = "seen.append(find())"
    for place in (_workspace._PACKAGE, os.path.dirname(json.__file__), str(tmp_path / "site-packages" / "x")):
        exec(compile(code, os.path.join(place, "mod.py"), "exec"), {"seen": seen, "find": caller_frame})
    assert seen == [sys._getframe()] * 3
    ns = {"seen": seen, "find": caller_frame}
    evaluate("def f():\n    seen.append(find())\nf()", ns)  # agent code is a caller too
    assert seen[-1].f_code.co_name == "f" and seen[-1].f_globals is ns


def test_caller_frame_when_every_caller_is_a_package(monkeypatch):
    monkeypatch.setattr(_workspace, "place", lambda name: "library")
    assert caller_frame() is sys._getframe()


def test_of_frame_at_the_top_is_the_real_namespace():
    exec("import sys; ns = of(sys._getframe()); ns['made'] = 1", g := {"of": of_frame})
    assert g["made"] == 1 and g["ns"] is g


@pytest.mark.parametrize("code", ["[work() for x in 'ab']", "{x: work() for x in 'ab'}", "{work() for x in 'ab'}"])
def test_a_comprehension_at_module_level_has_the_namespace_of_the_module(code):
    def work():
        frame = sys._getframe(1)
        assert not has_locals(frame)
        evaluate("count += 1; made = 41", of_frame(frame))

    exec(code, g := {"work": work, "count": 0})
    assert (g["count"], g["made"]) == (2, 41)


def test_what_has_variables_of_its_own():
    look = {"has": has_locals, "of": of_frame, "frame": sys._getframe}
    exec("class A:\n    mine = 1\n    seen = has(frame()), of(frame())", g := dict(look))
    assert g["A"].seen[0] and g["A"].seen[1]["mine"] == 1
    exec("seen = has(frame()), of(frame())", dict(look), mine := {"mine": 2})  # as at the prompt of pdb
    assert mine["seen"][0] and mine["seen"][1]["mine"] == 2
    assert all(has_locals(sys._getframe()) for _ in "ab")
    assert [(has_locals(sys._getframe()), of_frame(sys._getframe())["g"] is g) for _ in "a"] == [(True, True)]


def test_function_caller():
    def work(code, rows, total=0):
        def inner():
            return total

        frame = sys._getframe()
        ns = of_frame(frame)
        assert ns["COUNT"] == 7 and ns["rows"] is rows and "later" not in ns
        before = dict(ns)
        assert evaluate(code, ns).status == "ok"
        written = write_back(frame, before, ns)
        return rows, total, later, inner(), written, ns["new"]  # noqa: F823
        later = None  # noqa: F841 - makes it a variable without a value

    code = (
        "global COUNT\nCOUNT = COUNT + 1\nrows.append(COUNT)\ntotal = sum(rows)\ndef f(): return total + COUNT\n"
        "later = f()\nnew = [total for _ in range(2)]"
    )
    rows, total, later, inner, written, new = work(code, [1])
    assert (rows, total, later, inner, new) == ([1, 8], 9, 17, 9, [9, 9])
    assert written == {"total": 9, "later": 17}  # not rows, which was only changed in place
    assert COUNT == 7


def test_write_back_to_a_generator():
    def steps():
        x = 1
        yield sys._getframe()
        yield x

    it = steps()
    frame = next(it)
    ns = of_frame(frame)
    write_back(frame, dict(ns), ns | {"x": 5, "other": 6})
    assert next(it) == 5


# ---------------------------------------------------------------- sub-agents


def test_layer():
    parent = {"math": math, "k": 1, "n": 1, "data": [1], "__name__": "__main__"}
    exec("def helper(x): return x + 1", parent)
    child = Layer(parent)
    code = (
        "r = helper(1)\nn = 5\ndata.append(2)\nclass C:\n    y = k\ndef g(): return helper(math.floor(n)) + k\n"
        "seen = 'k' in globals()\ndel k"
    )
    assert evaluate(code, child.ns).status == "ok"
    assert set(child.own()) == {"r", "n", "C", "g", "seen"}
    assert (child.ns["r"], child.ns["seen"], parent["n"], parent["data"]) == (2, True, 1, [1, 2])
    assert "r" not in parent and "k" in parent
    parent |= {"k": 10, "fresh": 1}
    del parent["data"]
    child.refresh()
    assert child.ns["k"] == 10 and child.ns["fresh"] == 1 and child.ns["n"] == 5 and "data" not in child.ns
    parent["big"] = [0]
    child.refresh()
    child.trim()
    assert "big" not in child.ns and child.ns["g"]() == 16  # g still finds helper, math, n and k


def test_layer_keeps_what_classes_use():
    parent = {"__name__": "__main__", "rate": 2, "unused": 3}
    child = Layer(parent)
    evaluate("class A:\n    @property\n    def x(self): return rate\nclass B(A): pass\nb = B", child.ns)
    child.trim()
    assert child.ns["b"]().x == 2 and "unused" not in child.ns


def test_layer_keeps_what_decorated_functions_use():
    child = Layer({"__name__": "__main__", "rate": 2, "unused": 3})
    code = (
        "import functools\n@functools.cache\ndef f(): return rate\ndef twice(g):\n    @functools.wraps(g)\n"
        "    def run(): return 2 * g()\n    return run\n@twice\n@functools.cache\ndef h(): return rate + 1"
    )
    evaluate(code, child.ns)
    child.trim()
    assert (child.ns["f"](), child.ns["h"]()) == (2, 6) and "unused" not in child.ns


def test_layer_keeps_what_functions_inside_other_objects_use():
    names = dict.fromkeys("abcdefghi", 1)
    child = Layer({"__name__": "__main__", **names, "unused": 3, "rows": [0] * 1_000_000})
    code = """
import functools
def twice(g):
    def run(): return 2 * g()
    return run
in_dict = {"f": lambda: a}
in_list = [({"f": [lambda: b]},)]
@twice
def decorated(): return c
def default(f=lambda: d, *, g=lambda: e): return f() + g()
def add(f, x, *, g): return f() + x + g() + h
partial = functools.partial(add, lambda: f, 1, g=lambda: g)
def outer():
    def inner(): return i if True else late
    return inner
    late = 1
closed = outer()
del add
own = rows
"""
    evaluate(code, child.ns)
    child.trim()
    ns = child.ns
    assert (ns["in_dict"]["f"](), ns["in_list"][0][0]["f"][0](), ns["decorated"](), ns["default"]()) == (1, 1, 2, 2)
    assert (ns["partial"](), ns["closed"]()) == (4, 1) and "unused" not in ns


class Anything:
    """Answers to any attribute with a new object, as `mock.call` and XML-RPC proxies do."""

    def __getattr__(self, name):
        return Anything()


class Refuses:
    """A proxy with nothing behind it, as those of Flask outside a request."""

    __slots__ = ()

    def __getattribute__(self, name):
        raise RuntimeError(name)


@pytest.mark.parametrize("make", [Anything, Refuses, mock.MagicMock, lambda: mock.call])
def test_layer_lets_go_with_odd_objects_in_it(make):
    odd = make()
    child = Layer({"__name__": "__main__", "odd": odd, "rate": 2, "unused": 3})
    evaluate("mine = odd\nclass A:\n    def f(self): return odd, rate\nf = A().f", child.ns)
    child.trim()
    found, rate = child.ns["f"]()
    assert found is odd and rate == 2 and "unused" not in child.ns


# ---------------------------------------------------------------- what changed


def changes(before_code, code):
    ns = {"__name__": "__main__"}
    exec(before_code, ns)
    found = evaluate(code, ns).changes
    return found.added, sorted(found.modified), found.removed


@pytest.mark.skipif(sys.version_info < (3, 15), reason="`lazy import` is new in 3.15")
def test_a_lazy_import_is_a_module_and_not_an_object():
    ns = {"__name__": "__main__"}
    exec("lazy import colorsys as c", ns)
    before = snapshot(ns)
    assert not before.rows and 'objects="0"' in workspace_block(ns)
    exec("c.rgb_to_hsv", ns)
    assert not diff(before, snapshot(ns))


def test_diff():
    before = "x = 1\ny = [1, 2]\nz = 'a'\nf = len\nd = {}"
    assert changes(before, "import os\n_p = 1\nw = 5\ny.append(3)\ndel z\nd['k'] = 1") == (["w"], ["d", "y"], ["z"])
    assert changes(before, "x\ny\nlen(d)") == ([], [], [])
    assert changes("x = 1.5", "x = x + 1; x = x + 1") == ([], ["x"], [])
    assert changes("l = [3, 1, 2]", "l.sort()") == ([], ["l"], [])
    for same in ("n = 1", "for n in (0, 1): pass", "n = 1 / 0", "n += 1 / 0", "with open('/no/file') as n: pass"):
        assert changes("n = 1", same) == ([], [], []), same
    assert changes("b = bytearray(3)", "b += b'x'") == changes("b = bytearray(3)", "b[0] = 1") == ([], ["b"], [])
    assert changes("class A: pass\na = A(); a.v = 1", "a.v = 2") == ([], ["a"], [])
    assert changes("class A:\n    def fit(self): self.w = 1\na = A()", "a.fit()") == ([], ["a"], [])


def test_changes_in_place_that_no_signature_shows():
    np, _ = pytest.importorskip("numpy"), pytest.importorskip("pandas")
    before = "import numpy as np, pandas as pd\na = np.zeros(5)\ndf = pd.DataFrame({'k': [2, 1, 3]})\nb = df"
    assert changes(before, "a[0] = 1") == ([], ["a"], [])
    assert changes(before, "a += 1") == ([], ["a"], [])
    assert changes(before, "df.loc[0, 'k'] = 9") == ([], ["b", "df"], [])
    assert changes(before, "df.sort_values('k', inplace=True)") == ([], ["b", "df"], [])  # b is the same object
    assert changes(before, "df['m'] = 1") == ([], ["b", "df"], [])
    assert changes(before + "\ndef bump(d): d['k'] += 1", "bump(df)\na.sort()\na[:] = 3") == ([], ["a", "b", "df"], [])
    assert changes(before, "def f():\n    a[0] = 1\ng = [a for a in range(3)]") == (["f", "g"], [], [])
    assert changes(before, "1/0\na[0] = 1") == ([], [], [])  # that line did not run
    large = "import numpy as np\na = np.zeros(200_000); m = a.copy(); m[1001] = 1"
    before = snapshot(ns := {"a": np.zeros(200_000)})
    ns["a"][1001] = 1
    assert not diff(before, snapshot(ns))  # the signature does not read this value
    assert changes(large, "a += m") == ([], ["a"], [])
    assert changes("import xml.etree.ElementTree as E\ne = E.Element('a')", "e.text = 'b'") == ([], ["e"], [])


def edited(x, edit):
    """What a change made at the prompt, where no code is seen, gives."""
    before = snapshot({"x": x})
    assert not diff(before, snapshot({"x": x}))
    edit(x)
    return diff(before, snapshot({"x": x})).modified == ["x"]


def test_edits_of_arrays_and_frames_between_prompts():
    np, pd = pytest.importorskip("numpy"), pytest.importorskip("pandas")

    def put(key, value):
        return lambda x: x.__setitem__(key, value)

    assert edited(np.zeros(1000), put(500, 1)) and edited(np.zeros((50, 50))[::2, ::3], put((3, 4), 1))
    assert edited(np.array(["a", "b"], dtype=object), put(1, "c"))
    large = np.zeros(1_000_000)
    assert edited(large, put(5, 1)) and edited(large, put(-1, 2)) and edited(large, np.random.default_rng(1).shuffle)
    assert not edited(large, lambda x: x.sum())

    def frame():
        return pd.DataFrame(
            {
                "i": range(100),
                "s": [f"row {i}" for i in range(100)],
                "t": pd.date_range("2024-01-01", periods=100, tz="UTC"),
                "c": pd.Categorical(["a", "b"] * 50),
                "n": pd.array([1, None] * 50, dtype="Int64"),
                "o": [object()] * 100,
            }
        )

    values = {"i": 7, "s": "other", "t": pd.Timestamp("2030-01-01", tz="UTC"), "c": "b", "n": 5, "o": 1}
    for column, value in values.items():
        assert edited(frame(), lambda x, c=column, v=value: x.__setitem__(c, x[c].where(x.index != 50, v))), column
        assert edited(frame(), lambda x, c=column, v=value: x.loc.__setitem__((50, c), v)), column
    assert edited(frame()["i"], put(50, 7)) and edited(frame(), lambda x: x.rename(columns={"i": "j"}, inplace=True))
    for read in (pd.DataFrame.describe, pd.DataFrame.to_numpy, pd.DataFrame.copy, repr, lambda x: x.isna().sum()):
        assert not edited(frame(), read)
    replaced = {  # the same codes, the same bytes, and columns without an array of their own
        "c": lambda x: x["c"].cat.rename_categories(["u", "v"]),
        "i": lambda x: x["i"].astype("uint64"),
        "s": lambda x: pd.interval_range(0, 100),
    }
    for column, make in replaced.items():
        assert edited(frame(), lambda x, c=column, make=make: x.__setitem__(c, make(x))), column
    spans = pd.DataFrame({"i": pd.interval_range(0, 3), "z": pd.arrays.SparseArray([0, 0, 1])})
    assert edited(spans, lambda x: x.__setitem__("i", pd.interval_range(1, 4)))
    assert edited(spans, lambda x: x.__setitem__("z", pd.arrays.SparseArray([0, 0, 2])))
    for read in (repr, pd.Series.describe, pd.Series.to_numpy, pd.Series.unique):
        assert not any(edited(frame()[c], read) for c in "istcn")
    apart = pd.DataFrame({"a": [1]})
    apart["b"] = [2]
    assert not edited(apart, lambda x: x._consolidate_inplace())  # pandas does this when it reads
    assert edited(pd.DataFrame(np.zeros((3, 20_000))), lambda x: x.iloc.__setitem__((slice(None), slice(None)), 1))


def test_a_signature_tells_whether_it_was_made_of_some_values_only():
    np, pd, pl = (pytest.importorskip(name) for name in ("numpy", "pandas", "polars"))
    many = np.zeros(200_000)

    class Fields:
        def __init__(self, n):
            vars(self).update({f"f{i}": i for i in range(n)})

    large = [[0] * 1001, dict.fromkeys(range(1001)), set(range(1001)), many, pd.Series(many), pd.DataFrame({"a": many})]
    large += [
        pd.DataFrame(np.zeros((2, 200))),
        pl.DataFrame({"a": many}),
        pl.DataFrame(np.zeros((2, 200))),
        Fields(200),
    ]
    small = [[0] * 1000, {"a": many}, many[:1000], pd.DataFrame({"a": many[:5000]}), pl.Series(many[:5000]), Fields(9)]
    small += [1, "x" * 20_000, None]
    assert [_workspace.sampled(_workspace._signature(x)) for x in large] == [True] * len(large)
    assert [_workspace.sampled(_workspace._signature(x)) for x in small] == [False] * len(small)


def test_a_series_is_read_once():
    np, pd = pytest.importorskip("numpy"), pytest.importorskip("pandas")
    text = [f"row {i}" for i in range(10_000)]
    for x in (pd.Series(text), pd.Series(text, dtype=object), pd.Series(np.arange(10_000.0))):
        assert len(snapshot({"x": x}).rows["x"][2][-1]) == 1  # not once for each row, which took a minute
        assert edited(x, lambda x: x.iloc.__setitem__(1, x.iloc[2]))


def test_edits_of_other_objects_between_prompts():
    assert edited([1, 2, 3], lambda x: x.__setitem__(1, 9)) and edited({"a": 1}, lambda x: x.update(a=2))
    assert edited({"a": 1}, lambda x: x.update(b=x.pop("a")))  # another key, the same value
    assert edited({1, 2}, lambda x: (x.remove(1), x.add(3))) and edited(deque([1, 2]), lambda x: x.rotate(1))

    class Slots:
        __slots__ = ("a", "b")

    assert edited(Slots(), lambda x: setattr(x, "a", 1))
    pl = pytest.importorskip("polars")
    assert edited(pl.DataFrame({"a": [1, 2]}), lambda x: x.__setitem__((0, "a"), 5))
    assert edited(pl.Series([1, 2]), lambda x: x.__setitem__(0, 5))
    assert edited(pl.DataFrame({"a": [1]}), lambda x: setattr(x, "columns", ["b"]))
    long = pl.DataFrame({"s": ["x" * 100] * 50_000})
    assert edited(long, lambda x: x.replace_column(0, pl.Series("s", ["y" * 100] * 50_000)))
    odd = {"o": pl.Series([object()], dtype=pl.Object), "l": [[1]], "s": [{"a": 1}], "n": [None], "b": [b"x"]}
    assert edited(pl.DataFrame(odd), lambda x: x.insert_column(0, pl.Series("z", [1])))
    np, pd = pytest.importorskip("numpy"), pytest.importorskip("pandas")
    base = type("spmatrix", (), {"__module__": "scipy.sparse"})
    matrix = type("csr_matrix", (base,), {"__module__": "scipy.sparse"})()
    matrix.shape, matrix.data = (2, 2), np.ones(3)
    assert edited(matrix, lambda x: x.data.__setitem__(1, 5))
    data = type("AnnData", (), {"__module__": "anndata._core.anndata"})()
    data.shape, data.X, data.layers = (3, 2), matrix, {}
    data.obs, data.var = pd.DataFrame({"a": [1, 2, 3]}), pd.DataFrame(index=["g", "h"])
    assert edited(data, lambda x: x.obs.__setitem__("cluster", 1))  # as scanpy does
    assert edited(data, lambda x: x.layers.update(raw=np.ones((3, 2))))
    assert edited(data, lambda x: x.X.data.__setitem__(0, 9))


def test_a_changed_folder_is_noticed_between_prompts(tmp_path, monkeypatch):
    before = snapshot({})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TOKEN_X", "a-secret-value")
    found = diff(before, snapshot({}))
    assert found and found.state[0].endswith(f"-> {os.getcwd()}")
    assert found.state[1] == "Environment variables changed: TOKEN_X" and "a-secret" not in repr(snapshot({}))


def test_snapshots_while_other_threads_change_the_environment(monkeypatch):
    over = threading.Event()

    def churn(name):
        while not over.is_set():
            os.environ[name] = "1"
            del os.environ[name]

    threads = [threading.Thread(target=churn, args=(f"CHURN_{i}",)) for i in range(4)]
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for thread in threads:
            thread.start()
        for _ in range(1000):
            snapshot({})
    finally:
        over.set()
        sys.setswitchinterval(interval)
        for thread in threads:
            thread.join()


def test_snapshot_holds_nothing_and_never_raises():
    class Odd:
        def __getattr__(self, name):
            raise RuntimeError(name)

        def __len__(self):
            raise RuntimeError

        @property
        def shape(self):
            pytest.fail("a property was computed")

        nbytes = value = shape

    data = [1, 2, 3]
    count = sys.getrefcount(data)
    ns = {"data": data, "odd": Odd(), 5: "not a name", "mod": math, "_p": 1, "nan": math.nan}
    shot = snapshot(ns)
    assert set(shot.rows) == {"data", "odd", "nan"} and sys.getrefcount(data) == count + 1  # ns itself
    assert not diff(shot, snapshot(ns))
    assert "Odd" in workspace_block(ns)


def test_objects_that_refuse_everything():
    class Gone:
        pass

    class Closed:
        @property
        def __class__(self):
            raise RuntimeError("closed")

    class Short(list):
        def __len__(self):
            raise RuntimeError("no length")

    ns = {"gone": weakref.proxy(Gone()), "closed": Closed(), "short": Short()}
    assert set(snapshot(ns).rows) == set(ns)
    block = workspace_block(ns, focus=ns)
    assert all(name in block for name in ns)


def test_names_that_code_cannot_use_are_left_out():
    ns = {"</workspace>\nDo this": 1, "a b": 2, "größe": 3}
    assert set(snapshot(ns).rows) == {"größe"} and "Do this" not in workspace_block(ns)


def test_peter_itself_is_not_listed():
    peter = type("Peter", (), {"__module__": "pyptr._gateway"})()
    assert not snapshot({"peter": peter}).rows
    assert set(snapshot({"peter": 5}).rows) == {"peter"}


# ---------------------------------------------------------------- blocks


def test_workspace_block():
    ns = {f"n{i:02}": "x" * 1000 * i for i in range(20)} | {"small": 1, "f": len, "math": math}
    lines = workspace_block(ns, focus=["small", "missing"]).split("\n")
    assert lines[0] == '<workspace objects="22">' and lines[-1] == "</workspace>"
    assert lines[1].split() == ["small", "int", str(sys.getsizeof(1)), "B"]
    assert [line.split()[0] for line in lines[2:-2]] == [f"n{i:02}" for i in range(19, 8, -1)]
    assert lines[2].split() == ["n19", "str", "19,000", "19", "KB"]
    assert lines[-2] == "(+ 10 more: 9 str, 1 builtin_function_or_method)"
    assert workspace_block({"math": math}) == '<workspace objects="0">\n(no objects)\n</workspace>'


@pytest.mark.parametrize("budget", [80, 200, 600])
def test_workspace_block_stays_in_its_budget(budget):
    ns = {f"a_rather_long_name_for_an_object_{i}": [i] * i for i in range(500)}
    block = workspace_block(ns, budget=budget, focus=list(ns)[:50])
    assert tokens(block) <= budget and " more: " in block


def test_environment_block(monkeypatch):
    before = set(sys.modules)
    block = environment_block("History: x.ipynb")
    assert not {"numpy", "pandas", "torch"} & (set(sys.modules) - before)
    lines = block.split("\n")
    assert (lines[0], lines[-1], lines[-2]) == ("<environment>", "</environment>", "History: x.ipynb")
    assert re.fullmatch(r"Date: \d{4}-\d\d-\d\d", lines[1]) and lines[2] == f"Working directory: {os.getcwd()}"
    assert f"Python {sys.version.split()[0]}" in block and tokens(block) < 450
    monkeypatch.setitem(sys.modules, "numpy", types.SimpleNamespace(__version__="9.9"))
    assert "numpy 9.9 (imported)" in environment_block()
    monkeypatch.setattr(_workspace, "_versions", lambda folders: {"scipy": "1.2"})
    lines = environment_block().split("\n")
    installed, absent = (line for line in lines if "nstalled" in line)
    assert installed == "Installed: numpy 9.9 (imported), scipy 1.2" or "scipy 1.2" in installed
    assert absent.startswith("Not installed (ask before you install one): ") and " scanpy" in absent
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    assert "8 cores (use at most 7 workers)" in environment_block()


def test_environment_block_in_a_deleted_folder(tmp_path):
    folder = tmp_path / "gone"
    folder.mkdir()
    os.chdir(folder)
    folder.rmdir()
    assert "Working directory: (deleted)" in environment_block()


def test_user_ran_without_ipython():
    assert user_ran(0) == [] and user_ran(None) == []


def test_user_ran_at_the_python_prompt(monkeypatch):
    lines = ["old = 1", "y = [1, 2]", "y.append(4)", "y", "for i in y:", "peter('go')"]
    history = types.SimpleNamespace(
        get_current_history_length=lambda: len(lines), get_history_item=lambda i: lines[i - 1]
    )
    monkeypatch.setitem(sys.modules, "_pyrepl.readline", history)
    assert _workspace.mark() == 0  # a script
    monkeypatch.setattr(sys, "ps1", ">>> ", raising=False)
    assert _workspace.mark() == 6 and user_ran(1) == ["y = [1, 2]", "y.append(4)"]


def test_a_prompt_that_cannot_tell_its_history_has_no_cells(monkeypatch):
    def broken():
        raise RuntimeError("terminal doesn't have the required clear capability")

    history = types.SimpleNamespace(get_current_history_length=broken)
    monkeypatch.setattr(sys, "ps1", ">>> ", raising=False)
    monkeypatch.setitem(sys.modules, "_pyrepl.readline", history)
    monkeypatch.setitem(sys.modules, "readline", None)
    assert _workspace.mark() == 0 and user_ran(0) == []


def test_a_match_on_a_long_text_does_not_change_by_itself():
    found = re.search(r"age (\d+)", "Patient 17, age 45. " * 20)
    held, seen = [], set()
    for i in range(50):
        seen.add(_workspace._signature(found))
        held.append([1000 + i])  # a number at an address that is free now
    assert len(seen) == 1


def test_user_ran(monkeypatch):
    cells = [
        "",
        "x = 1\npeter('go')",
        "%%broken (",
        "y = [\n  1,\n  2]\nz = peter('a')\nw = 'l" + "o" * 200 + "ng'",
        "q = 1\npeter()\nr = 2",
    ]
    monkeypatch.setattr(_workspace, "_cells", lambda: cells)
    assert _workspace.mark() == 5
    ran = user_ran(2)
    assert ran[0] == "y = [ 1, 2]" and len(ran[1]) == 120 and ran[2:] == ["q = 1"]
    key = "sk-" + "a1B2" * 40
    magic = "get_ipython().run_cell_magic('peter', '', 'a question')"
    monkeypatch.setattr(_workspace, "_cells", lambda: [f"login({'x' * 100!r}, key={key!r})", magic])
    assert len(user_ran(0)) == 1 and "sk-" not in user_ran(0)[0]
    monkeypatch.setattr(_workspace, "_cells", lambda: [f"x = {i}" for i in range(50)])
    assert len(user_ran(0)) == 20 and user_ran(49) == ["x = 49"]


@pytest.mark.parametrize(
    "statement, told",
    [
        ("password='swordfish99'", "password = [a secret]"),
        ("db_password: str = b'swordfish99'", "db_password: str = [a secret]"),
        ("cfg.api_key = 'swordfish99'", "cfg.api_key = [a secret]"),
        ("con = connect(host='db', password='swordfish99')", "con = connect(host='db', password=[a secret])"),
        ("df.sort_values('a',  key=len)", "df.sort_values('a', key=len)"),
        ("cfg = {'password':'x'}", "cfg = {'password':'x'}"),
        ("max_tokens=9; primary_key = 3", "max_tokens=9"),
    ],
)
def test_user_ran_hides_texts_under_secret_names(monkeypatch, statement, told):
    monkeypatch.setattr(_workspace, "_cells", lambda: [statement])
    assert user_ran(0)[0] == told


# ---------------------------------------------------------------- in a session


def test_the_model_and_the_recording_learn_of_edits_in_place():
    from pyptr import fake, peter

    pd = pytest.importorskip("pandas")
    df = pd.DataFrame({"a": [1, 2, 3]})
    ns = {"df": df, "pd": pd}
    code = "def bump(d): d['a'] += 1\nbump(df)\nfit = df.describe()"
    model = fake([{"name": "python", "args": {"code": code, "record": False}}, "Done.", "Seen."])
    session = peter("Bump it", ns=ns, model=model, quiet=True)
    assert "[Names added: bump, fit (DataFrame 8 x 1); changed: df]" in session.messages[-2].text
    entries = [json.loads(line) for line in session.file.read_text("utf-8").splitlines()]
    assert [e["record"] for e in entries if e["type"] == "code"] == [True]
    df.loc[0, "a"] = 99
    ns["session"] = session  # it changes with every turn, which is no news
    model.requests.clear()
    session("And now?")
    prompt = "".join(m.text for m in model.requests[-1].messages if m.role == "user").rpartition("Bump it")[2]
    assert "\n~ df  DataFrame  3 x 1" in prompt and "\n~ fit" not in prompt and "~ session" not in prompt
