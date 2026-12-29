import collections
import copy
import dataclasses
import sys

import numpy as np
import pytest

from evaluate import evaluate
from undo import Undo
from workspace import Layer, of_frame, write_back

pd = pytest.importorskip("pandas")
pl = pytest.importorskip("polars")


@dataclasses.dataclass
class Point:
    x: int
    tags: list = dataclasses.field(default_factory=list)


@dataclasses.dataclass(slots=True)
class Slotted:
    x: int


class Model:
    def __init__(self):
        self.w = np.zeros(3)
        self.log = {"loss": [1]}

    def fit(self, X):
        self.w += X.sum()
        self.log["loss"].append(2)
        self.fitted = True


def frame():
    return pd.DataFrame({"a": [1.0, 2.0, 3.0], "b": list("xyz")})


CASES = {
    "rebind": (lambda: 1, "x = 2"),
    "delete": (lambda: 1, "del x"),
    "list append": (lambda: [1, 2], "x.append(3)"),
    "list set": (lambda: [1, 2], "x[0] = 9"),
    "list iadd": (lambda: [1], "x += [2]"),
    "list sort": (lambda: [2, 1], "x.sort()"),
    "nested": (lambda: {"k": [1, {"z": {1}}]}, "x['k'][1]['z'].add(2); x['n'] = 1"),
    "for alias": (lambda: [{"a": 1}, {"a": 2}], "for row in x: row['a'] = 0"),
    "alias": (lambda: [1], "y = x\ny.append(2)"),
    "tuple": (lambda: ([1], 2), "x[0].append(2)"),
    "dict order": (lambda: {"b": 1, "a": 2}, "x['b'] = x.pop('b')"),
    "ordered": (lambda: collections.OrderedDict(a=1, b=2), "x.move_to_end('a'); x['c'] = 3"),
    "counter": (lambda: collections.Counter("aab"), "x.update('zz')"),
    "defaultdict": (lambda: collections.defaultdict(list, a=[1]), "x['q'].append(1); x['a'].append(2)"),
    "deque": (lambda: collections.deque([1, 2], 3), "x.append(3); x.append(4)"),
    "set": (lambda: {1}, "x |= {2}"),
    "bytearray": (lambda: bytearray(b"ab"), "x[0] = 0"),
    "dataclass": (lambda: Point(1, [1]), "x.x = 5; x.tags.append(2); x.new = 1"),
    "slots": (lambda: Slotted(1), "x.x = 2"),
    "object": (Model, "x.fit(np.ones(2))"),
    "np set": (lambda: np.arange(6.0), "x[2] = 9"),
    "np iadd": (lambda: np.arange(6.0), "x += 1"),
    "np view": (lambda: np.arange(6.0), "v = x[1:3]\nv[:] = 0"),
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
    "pd function": (frame, "def f(d): d['z'] = 1\nf(x)"),
    "pd in dict": (lambda: {"d": frame()}, "x['d'].loc[0, 'a'] = 9"),
    "pd attrs": (frame, "x.attrs['k'] = 1"),
    "pl set": (lambda: pl.DataFrame({"a": [1, 2]}), "x[0, 'a'] = 9"),
    "pl columns": (lambda: pl.DataFrame({"a": [1, 2]}), "x.columns = ['b']"),
    "pl series": (lambda: pl.Series([1, 2]), "x[0] = 9"),
    "rng": (lambda: np.random.default_rng(1), "x.normal()"),
}


def content(x):
    if isinstance(x, np.random.Generator):
        return repr(x.bit_generator.state)
    if isinstance(x, (pd.DataFrame, pd.Series)):
        return x.to_csv(), str(x.dtypes), repr(x.index), x.attrs, getattr(x, "columns", None) is None or x.columns.name
    if isinstance(x, (pl.DataFrame, pl.Series)):
        return repr(x)
    if isinstance(x, np.ndarray):
        return x.tolist(), x.dtype, x.shape
    if isinstance(x, dict):
        return type(x), [(k, content(v)) for k, v in x.items()]
    if isinstance(x, (list, tuple, collections.deque)):
        return type(x), [content(v) for v in x]
    if isinstance(x, (Point, Model)):
        return content(vars(x))
    return x


@pytest.mark.parametrize("case", CASES)
def test_undo_redo(case):
    make, code = CASES[case]
    x = make()
    ns = {"x": x, "np": np, "other": [1]}
    before = content(copy.deepcopy(x))
    undo = Undo(code, ns)
    run = evaluate(code, ns)
    assert run.status == "ok", run.outputs
    undo.done(ns)
    after = content(copy.deepcopy(ns.get("x")))
    assert after != before and not undo.missed
    assert "x" in undo.names or undo.changed == {"x"}, undo.changed
    for _ in range(2):
        assert undo.swap(ns) == set()
        assert ns["x"] is x and content(x) == before and {k for k in ns if k[0] != "_"} == {"x", "np", "other"}
        undo.swap(ns)
        assert content(ns.get("x")) == after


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
    ],
)
def test_reading_is_not_a_change(make):
    ns = {"x": make()}
    code = "y = repr(x)\nmystery(x)"
    undo = Undo(code, ns)
    evaluate(code, ns)
    undo.done(ns)
    assert undo.changed == set() and undo.saved == [] and set(undo.names) == {"y"}


def test_torch():
    torch = pytest.importorskip("torch")
    net = torch.nn.Linear(2, 1)
    ns = {
        "net": net,
        "opt": torch.optim.SGD(net.parameters(), 0.1, momentum=0.9),
        "X": torch.ones(4, 2),
        "torch": torch,
    }
    code = "for _ in range(3):\n    opt.zero_grad(); loss = net(X).pow(2).sum(); loss.backward(); opt.step()"
    before = [p.clone() for p in net.parameters()]
    undo = Undo(code, ns)
    assert evaluate(code, ns).status == "ok"
    undo.done(ns)
    assert undo.changed >= {"net", "opt"}
    assert not torch.equal(before[0], net.weight)
    undo.swap(ns)
    assert all(torch.equal(a, b) for a, b in zip(before, net.parameters())) and not ns["opt"].state


def test_together():
    from evaluate import Evaluation

    ns = {"rows": [1]}
    run = Evaluation("rows.append(2)\nn = len(rows)\nn", ns)
    undo = Undo(run.tree, ns)
    run.run()
    undo.done(ns)
    assert (undo.changed, set(undo.names), run.outputs[0]["data"]["text/plain"]) == ({"rows"}, {"n"}, "2")


def test_what_the_call_reaches():
    ns = {"__name__": "__main__"}
    evaluate("cache = []\ndef helper(): cache.append(1)\ndef f(): helper()", ns)
    undo = Undo("f()", ns)
    evaluate("f()", ns)
    undo.done(ns)
    assert undo.changed == {"cache"}
    undo.swap(ns)
    assert ns["cache"] == []
    import matplotlib.pyplot as plt

    old = plt.rcParams["figure.dpi"]
    code = "plt.rcParams['figure.dpi'] = 33"
    ns = {"plt": plt}
    undo = Undo(code, ns)
    evaluate(code, ns)
    undo.done(ns)
    assert undo.changed == {"plt.rcParams"}
    undo.swap(ns)
    assert plt.rcParams["figure.dpi"] == old
    import types

    config = types.ModuleType("config")
    config.X = 1
    ns = {"config": config, "pd": pd}
    rows = pd.options.display.max_rows
    code = "config.X = 5; config.Y = 2; pd.options.display.max_rows = 7; pd.set_option('display.max_columns', 3)"
    undo = Undo(code, ns)
    evaluate(code, ns)
    undo.done(ns)
    assert (config.X, config.Y, pd.options.display.max_rows) == (5, 2, 7)
    undo.swap(ns)
    assert vars(config).get("Y") is None and config.X == 1 and pd.options.display.max_rows == rows
    pd.reset_option("display.max_columns")


def test_what_cannot_be_undone_is_named(tmp_path):
    ns = {
        "g": iter([1, 2]),
        "gen": (i for i in range(3)),
        "f": open(tmp_path / "x", "w"),
        "a": np.zeros(2_000_000),
        "s": [1],
        "mystery": lambda *a: 0,
    }
    undo = Undo("mystery(g, gen, f)\na[0] = 1\ns.append(2)", ns, budget=1_000_000)
    assert set(undo.missed) == {"g", "gen", "f", "a"} and "16 MB" in undo.missed["a"]
    ns = {"rows": [{"a": i} for i in range(1000)]}
    undo = Undo("rows[0]['a'] = 1", ns, budget=1_000_000)
    assert "objects" in undo.missed["rows"] and not undo.saved


def test_large_arrays_are_copied_only_for_code_that_writes():
    ns = {"a": np.zeros(3_000_000), "np": np, "box": {}, "fs": [print], "f": lambda x: x}
    ns["box"]["a"] = ns["a"]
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
        "np.sort(a)": 0,
        "print(a.sum())": 0,
        "for r in a.reshape(3, -1): r[:] = 0": 1,
        "import scipy.stats as st\nst.zscore(a)": 0,
        "from scanpy import pp\npp.log1p(a)": 1,
        "a = a[a > 0]": 0,
        "(lambda a: 0)(a)": 1,
        "fs[0](a)": 1,
        "box['a'].mean()": 0,
        "box['a'].rebuild()": 1,
        "box['a'].sort()": 1,
        "''.join(map(str, a))": 0,
        "np.where(a)[0].sum()": 0,
    }.items():
        saved = [s for s in Undo(code, ns).saved.values() if s.x is ns["a"]]
        assert len(saved) == copied, code


def test_layer():
    parent = {"__name__": "__main__", "data": [1], "n": 1, "k": 0}
    evaluate("import math\ndef helper(x): return x + n", parent)
    child = Layer(parent)
    evaluate(
        "r = helper(1)\nn = 5\ndata.append(2)\nclass C:\n    y = k\ndef g(): return helper(math.floor(n)) + k\nseen = 'k' in globals()\ndel k",
        child.ns,
    )
    assert set(child.own()) == {"r", "n", "C", "g", "seen", "__builtins__"} - (
        {"__builtins__"} if "__builtins__" in child.base else set()
    )
    assert (
        child.ns["r"] == 2 and child.ns["seen"] and parent["n"] == 1 and parent["data"] == [1, 2] and "r" not in parent
    )
    parent["k"] = 10
    parent["fresh"] = 1
    del parent["data"]
    child.refresh()
    assert child.ns["k"] == 10 and child.ns["fresh"] == 1 and child.ns["n"] == 5 and "data" not in child.ns
    big = parent["big"] = np.zeros(10)
    child.refresh()
    child.trim()
    assert "big" not in child.ns and child.ns["g"]() == 16


COUNT = 7


def test_function_caller():
    def work(ns_code):
        rows, total, later_unset = [1], 0, None
        inner = lambda: total
        frame_ = sys._getframe()
        layer = of_frame(frame_)
        before = dict(layer.ns)
        run = evaluate(ns_code, layer.ns)
        assert run.status == "ok", run.outputs
        written = write_back(frame_, before, layer.ns)
        return rows, total, later_unset, inner(), written, layer.own()

    rows, total, later, inner, written, own = work(
        "rows.append(COUNT)\ntotal = sum(rows)\ndef f(): return total + COUNT\nlater_unset = f()\nnew = [total for _ in range(2)]"
    )
    assert (rows, total, later, inner) == ([1, 7], 8, 15, 8)
    assert set(written) == {"total", "later_unset"} and own["new"] == [8, 8]
    exec("frame_ = __import__('sys')._getframe(); ns = of(frame_); ns['made'] = 1", g := {"of": of_frame})
    assert g["made"] == 1


def test_describe_by_name_imports_nothing():
    import os
    import subprocess

    code = (
        "import sys; sys.path.insert(0, %r)\nimport undo, describe\nprint(describe.describe({'a': 1}), 'pandas' in sys.modules, 'numpy' in sys.modules, 'torch' in sys.modules)"
        % os.path.dirname(__file__)
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.stdout.strip().endswith("False False False"), out
