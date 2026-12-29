"""Namespaces, layers, snapshots and the blocks the model reads."""

import json
import math
import os
import re
import sys
import types
import weakref

import pytest

from pyptr import _workspace
from pyptr._evaluate import evaluate
from pyptr._text import tokens
from pyptr._workspace import (
    Layer,
    caller_frame,
    diff,
    environment_block,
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
    monkeypatch.setattr(_workspace, "_place", lambda name: "library")
    assert caller_frame() is sys._getframe()


def test_of_frame_at_the_top_is_the_real_namespace():
    exec("import sys; ns = of(sys._getframe()); ns['made'] = 1", g := {"of": of_frame})
    assert g["made"] == 1 and g["ns"] is g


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


# ---------------------------------------------------------------- what changed


def changes(before_code, code):
    ns = {"__name__": "__main__"}
    exec(before_code, ns)
    found = evaluate(code, ns).changes
    return found.added, sorted(found.modified), found.removed


def test_diff():
    before = "x = 1\ny = [1, 2]\nz = 'a'\nf = len\nd = {}"
    assert changes(before, "import os\n_p = 1\nw = 5\ny.append(3)\ndel z\nd['k'] = 1") == (["w"], ["d", "y"], ["z"])
    assert changes(before, "x\ny\nlen(d)") == ([], [], [])
    assert changes("x = 1.5", "x = x + 1; x = x + 1") == ([], ["x"], [])
    assert changes("l = [3, 1, 2]", "l.sort()") == ([], ["l"], [])
    assert changes("class A: pass\na = A(); a.v = 1", "a.v = 2") == ([], ["a"], [])
    assert changes("class A:\n    def fit(self): self.w = 1\na = A()", "a.fit()") == ([], ["a"], [])


def test_changes_in_place_that_no_signature_shows():
    pytest.importorskip("pandas")
    before = "import numpy as np, pandas as pd\na = np.zeros(5)\ndf = pd.DataFrame({'k': [2, 1, 3]})\nb = df"
    assert changes(before, "a[0] = 1") == ([], ["a"], [])
    assert changes(before, "a += 1") == ([], ["a"], [])
    assert changes(before, "df.loc[0, 'k'] = 9") == ([], ["df"], [])
    assert changes(before, "df.sort_values('k', inplace=True)") == ([], ["df"], [])
    assert changes(before, "df['m'] = 1") == ([], ["b", "df"], [])  # b is the same object
    assert changes(before, "def f():\n    a[0] = 1\ng = [a for a in range(3)]") == (["f", "g"], [], [])
    assert changes(before, "1/0\na[0] = 1") == ([], [], [])  # that line did not run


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


def test_environment_block_in_a_deleted_folder(tmp_path):
    folder = tmp_path / "gone"
    folder.mkdir()
    os.chdir(folder)
    folder.rmdir()
    assert "Working directory: (deleted)" in environment_block()


def test_user_ran_without_ipython():
    assert user_ran(0) == [] and user_ran(None) == []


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
