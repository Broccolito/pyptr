"""Descriptions of objects, and their sizes."""

import collections
import datetime
import enum
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import types

import pytest

from pyptr import _describe
from pyptr._describe import describe, nbytes, shape_of, size_text
from pyptr._text import tokens

os.environ["MPLCONFIGDIR"] = os.path.join(tempfile.gettempdir(), "pyptr-tests-matplotlib")  # its font cache is slow


class Model:
    """A model."""

    def __init__(self):
        self.rate = 0.1
        self.steps = [1, 2]

    def fit(self, data):
        """Fit it."""

    @property
    def score(self):
        pytest.fail("a property was computed")


Point = collections.namedtuple("Point", "x y")


@pytest.mark.parametrize(
    "x, expected",
    [
        (5, "int: 5"),
        (None, "NoneType: None"),
        ("hello", "str of 5: 'hello'"),
        (b"abc", "bytes of 3: b'abc'"),
        ([], "empty list"),
        ({}, "empty dict"),
        ([3, 1, 2], "list of 3: 1 to 3, median 2\n[3, 1, 2]"),
        ([1, 2], "list of 2: 1 to 2, median 1.5\n[1, 2]"),
        ([True, False, None], "list of 3: 50% True, 33% missing\n[True, False, None]"),
        (["b", "a"], "list of 2: 'b', 'a'\n['b', 'a']"),
        ((1, "a"), "tuple of 2: int, str\n(1, 'a')"),
        ([math.nan], "list of 1: all missing\n[nan]"),
        (Point(1, [2]), "Point\n  x: 1\n  y: [2]"),
        (collections.Counter("aab"), "Counter of 2\n  'a': 2\n  'b': 1"),
        (datetime.date(2020, 1, 2), "datetime.date(2020, 1, 2)"),
        (
            [datetime.date(2020, 1, 2), datetime.date(2020, 1, 1)],
            "list of 2: 2020-01-01 to 2020-01-02\n[datetime.date(2020, 1, 2), datetime.date(2020, 1, 1)]",
        ),
        ([{"a": 1, "b": 2}], "list of 1: dict\n  [0]: dict of 2: 'a', 'b'"),
        (
            {"lr": 0.1, "net": {"depth": 3}, "rows": list(range(500))},
            "dict of 3\n  'lr': 0.1\n  'net': dict of 1: 'depth'\n    'depth': 3\n  'rows': [0, 1, 2, 3, 4, 5, ...]",
        ),
    ],
)
def test_builtin_values(x, expected):
    assert describe(x) == expected


def test_own_objects_and_code():
    shown = describe(Model())
    assert shown.startswith("test_describe.Model, ") and "  rate: 0.1\n  steps: [1, 2]\n  methods: fit" in shown
    assert describe(Model).startswith("class test_describe.Model()\n  A model.\n  methods: fit")
    shown = describe(Model().fit)
    assert "Model.fit(data)" in shown and "Fit it." in shown and "def fit(self, data):" in shown
    assert "len(obj, /)" in describe(len)
    assert describe(math).startswith("module math") and "names: " in describe(math)
    exec("def f(a, b=1): pass", ns := {"__name__": "made"})  # its source is not known
    assert describe(ns["f"]) == "function made.f(a, b=1)"


def test_large_values_cost_little():
    for x in ([1] * 10_000_000, "x" * 50_000_000, dict.fromkeys(range(1_000_000), "v"), [[i] for i in range(200_000)]):
        import time

        started = time.thread_time()
        shown = describe(x)
        assert nbytes(x) and time.thread_time() - started < 0.5
        assert tokens(shown) < 200
    assert describe(list(range(100_000))).startswith("list of 100,000: about 0 to ")


def test_a_describer_that_fails():
    class Bad:
        def __repr__(self):
            raise RuntimeError("no repr")

        def __len__(self):
            raise RuntimeError("no length")

    assert describe(Bad()).startswith("test_describe.test_a_describer_that_fails.<locals>.Bad")
    assert "Bad" in describe([Bad()])

    class Worse:
        @property
        def __dict__(self):
            raise RuntimeError

    assert describe(Worse())
    assert describe(datetime.timezone(datetime.timedelta(0), "x"))


def test_half_a_secret_is_not_shown():
    key = "sk-ant-api03-" + "Ab1" * 30
    text = "some words " * 100
    for x in (key, {"k": key}, [key, "b"], [[key]], key + " " + text, text + key, {"a": {"b": key}}):
        for budget in (20, 150):
            shown = describe(x, budget=budget)
            assert "Ab1Ab1" not in shown and "sk-ant" not in shown, shown


def test_values_of_small_classes():
    class Slots:
        __slots__ = ("name", "unset", "when")

        def __init__(self):
            self.name, self.when = "x", datetime.date(2024, 5, 1)

    class Color(enum.Enum):
        RED = 1

    assert describe(Slots()).split("\n")[1:] == ["  name: 'x'", "  when: 2024-05-01"]
    assert nbytes(types.SimpleNamespace()) is None and nbytes(threading.Lock()) is None
    assert describe(Color.RED) == "Color: " + ascii(Color.RED)
    assert "'c': Color.RED" in describe({"c": Color.RED})


def test_register(monkeypatch):
    class Mine:
        pass

    class Sub(Mine):
        pass

    @describe.register(Mine)
    def mine(x):
        return "mine\n" + "a long line of words\n" * 100

    assert mine(1).startswith("mine")  # the decorator gives the function back
    shown = describe(Sub(), budget=40)
    assert shown.startswith("mine\n") and shown.endswith("more lines") and tokens(shown) < 60

    @describe.register("test_describe.Mine")
    def broken(x, budget):
        raise RuntimeError

    Mine.__module__ = "test_describe"
    describe.register(Mine)(broken)
    assert describe(Mine()).startswith("test_describe.")


def test_the_budget_holds():
    np, pd = pytest.importorskip("numpy"), pytest.importorskip("pandas")
    objects = [
        pd.DataFrame(np.zeros((50, 300)), columns=[f"column_{i}" for i in range(300)]),
        {f"key {i}": "v" * 100 for i in range(100)},
        "word " * 10_000,
        np.zeros((100, 100)),
        np,
        describe,
        Model(),
        ["中文" * 500],
    ]
    for x in objects:
        for budget in (20, 60, 150, 600):
            assert tokens(describe(x, budget=budget)) <= budget + 25, (type(x), budget, describe(x, budget=budget))


def test_numpy():
    np = pytest.importorskip("numpy")
    a = np.arange(12.0).reshape(3, 4)
    assert describe(a) == (
        "ndarray 3 x 4, 96 B, float64\n  0 to 11, median 5.5\n  [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9, 10, 11]]"
    )
    assert "corner: " in describe(np.zeros((9, 9)))
    assert "fields: a int64, b float64" in describe(np.zeros(3, dtype=[("a", int), ("b", float)]))
    assert describe(np.zeros((0, 3))) == "ndarray 0 x 3, 0 B, float64"
    assert describe(np.float64(1.5)).startswith("float64: ") and "1.5" in describe(np.float64(1.5))
    days = np.array(["2024-01-01", "NaT", "2024-03-01"], dtype="datetime64[ns]")
    assert "2024-01-01 to 2024-03-01, 33% missing" in describe(days)
    assert describe(np.array(5)).startswith("ndarray scalar, 8 B")
    words = np.array(["word" * 100 + str(i) for i in range(1000)], dtype=object)
    assert nbytes(words) > 400_000


def test_pandas():
    pd = pytest.importorskip("pandas")
    df = pd.DataFrame(
        {"age": [30, 40, 50], "name": ["a", "b", None], "day": pd.date_range("2020-01-01", periods=3)},
        index=["p", "q", "r"],
    )
    shown = describe(df)
    assert shown.startswith("DataFrame 3 x 3, ") and "\nindex: 'p', 'q', 'r'\n" in shown
    assert "\n  age int64: 30 to 50, median 40\n" in shown and "'a', 'b', 33% missing\n" in shown
    assert ": 2020-01-01 to 2020-01-03\n" in shown and "2020-01-02" in shown
    assert describe(df, budget=60).split("\n")[-1].startswith("columns: age int64, ")
    assert "Series 3, " in describe(df["age"]) and "age int64\n  30 to 50" in describe(df["age"])
    assert "33% missing" in describe(pd.Series([1, None, 2], dtype="Int64"))
    assert describe(pd.DataFrame()).startswith("DataFrame 0 x 0")
    twice = pd.DataFrame([[1, 2.5]], columns=["a", "a"])
    assert "a int64: 1 to 1" in describe(twice) and "a float64: 2.5" in describe(twice)
    objects = pd.DataFrame({"o": pd.Series(["x" * 1000 + str(i) for i in range(1000)], dtype=object)})
    assert nbytes(objects) > 1_000_000


def test_polars_and_arrow():
    pl, pa = pytest.importorskip("polars"), pytest.importorskip("pyarrow")
    df = pl.DataFrame({"a": [1, 2, None], "b": ["x", "y", "z"]})
    assert "\n  a Int64: 1 to 2, median 1.5, 33% missing\n  b String: 'x', 'y', 'z'\n  (1, 'x')\n" in describe(df)
    assert "\n  about 0 to " in describe(pl.Series("s", range(5000)))
    table = pa.table({"a": [1, 2, 3], "b": ["x", None, "z"]})
    assert "\n  b string: 'x', 'z', 33% missing\n" in describe(table)
    assert "ChunkedArray 3" in describe(table["a"]) and nbytes(table) == table.nbytes


def test_figures():
    plt = pytest.importorskip("matplotlib.figure")
    figure = plt.Figure()
    ax = figure.subplots()
    ax.plot([1, 2])
    ax.set_title("Growth")
    assert describe(figure) == "Figure 6.4 x 4.8 inches, 1 axes\n  axes 0, title 'Growth', draws Line2D"


def fake(name, **fields):
    """An instance of a class that looks like one of a package that is not installed."""
    module, _, cls = name.rpartition(".")
    return type(cls, (), {"__module__": module, **fields})()


def test_packages_that_are_not_installed():
    values = types.SimpleNamespace(tolist=lambda: [1.0, 2.0])
    flat = type("Flat", (), {"__getitem__": lambda self, key: values})()
    tensor = fake(
        "torch.Tensor",
        shape=(1, 2),
        dtype="torch.float32",
        device=types.SimpleNamespace(type="cpu", __str__=lambda s: "cpu"),
        requires_grad=True,
        nelement=lambda self: 2,
        element_size=lambda self: 4,
        is_contiguous=lambda self: True,
        detach=lambda self: self,
        reshape=lambda self, n: flat,
    )
    assert re.match(r"Tensor 1 x 2, 8 B, float32 on .*, requires grad\n  1 to 2, median 1.5", describe(tensor))
    pd, np = pytest.importorskip("pandas"), pytest.importorskip("numpy")
    data = fake(
        "anndata._core.anndata.AnnData",
        shape=(2, 3),
        X=np.zeros((2, 3)),
        obs=pd.DataFrame({"cell": ["a", "b"]}),
        var=pd.DataFrame(index=[1, 2, 3]),
        layers={"raw": 1},
        obsm={},
        varm={},
        obsp={},
        uns={"note": 1},
    )
    shown = describe(data)
    assert (
        shown.startswith("AnnData 2 x 3, ")
        and "2 observations, 3 variables\n  X: ndarray float64\n  obs: cell " in shown
    )
    assert "\n  layers: raw\n  uns: note" in shown
    var = types.SimpleNamespace(dims=("t",), dtype="int64")
    ds = fake(
        "xarray.core.dataset.Dataset", sizes={"t": 4}, coords={"t": var}, data_vars={"v": var}, attrs={}, nbytes=64
    )
    assert describe(ds) == "Dataset 4, 64 B: t 4\n  coord t (t) int64\n  v (t) int64"


def test_anndata_counts_every_matrix():
    np, pd = pytest.importorskip("numpy"), pytest.importorskip("pandas")
    parts = {
        "shape": (1000, 100),
        "X": np.zeros((1000, 100)),
        "obs": pd.DataFrame(index=range(1000)),
        "var": pd.DataFrame(index=range(100)),
        "layers": {"counts": np.zeros((1000, 1000))},
        "obsm": {"X_umap": np.zeros((1000, 2))},
        "obsp": {"distances": np.zeros((1000, 1000))},
        "varm": {},
        "uns": {},
    }
    assert 16_816_000 <= nbytes(fake("anndata.AnnData", **parts)) < 16_830_000
    never = property(lambda self: pytest.fail("a view would copy its matrix"))
    view = fake("anndata.AnnData", **parts | {"X": never, "is_view": True})
    assert describe(view).startswith("AnnData 1,000 x 100: 1,000 observations, 100 variables, a view\n  obs: ")


def test_sparse_matrices():
    np = pytest.importorskip("numpy")
    base = type("spmatrix", (), {"__module__": "scipy.sparse._matrix"})
    x = type(
        "csr_matrix", (base,), {"__module__": "scipy.sparse._csr", "nnz": 200, "shape": (1000, 20), "dtype": "float64"}
    )()
    x.data, x.indices, x.indptr = np.ones(200), np.zeros(200, "int32"), np.zeros(1001, "int32")
    assert shape_of(x) == "1,000 x 20" and 1600 + 800 + 4004 <= nbytes(x) < 7000
    assert re.fullmatch(
        r"csr_matrix 1,000 x 20, 6\.\d KB, float64, 200 values stored \(1% of the cells\)\n  stored: 1 to 1, median 1",
        describe(x),
    )


def test_tables_on_disk_show_their_columns(tmp_path):
    pa, ds = pytest.importorskip("pyarrow"), pytest.importorskip("pyarrow.dataset")
    pl, duckdb = pytest.importorskip("polars"), pytest.importorskip("duckdb")
    file = tmp_path / "t.parquet"
    pl.DataFrame({"age": [1, 2], "name": ["x", "y"]}).write_parquet(file)
    dataset, table = ds.dataset(file), pa.table({"age": [1]})
    assert describe(dataset).startswith("FileSystemDataset: 2 columns, rows not counted\ncolumns: age int64, name ")
    assert describe(pl.scan_parquet(file)) == (
        "LazyFrame: 2 columns, rows not counted\ncolumns: age Int64, name String"
    )
    assert "columns: age int64" in describe(table.to_reader())
    con = duckdb.connect()
    con.execute("create table t as select 1 as age")
    assert describe(con.table("t")) == "DuckDBPyRelation: 1 columns, rows not counted\ncolumns: age INTEGER"
    con.execute("select 5")
    assert describe(con).endswith("a database. Its tables are not listed here: SHOW ALL TABLES")
    assert con.fetchall() == [(5,)]  # the person's query is still there


def test_connections_say_how_to_list_the_tables():
    import sqlite3

    shown = describe(sqlite3.connect(":memory:"))
    assert shown.startswith("sqlite3.Connection: a database.") and shown.endswith("FROM sqlite_master")


def test_fitted_models():
    np = pytest.importorskip("numpy")
    fit = fake(
        "statsmodels.base.wrapper.ResultsWrapper",
        model=fake("statsmodels.OLS", formula="y ~ x", exog_names=["Intercept", "x"]),
        params=np.array([0.51234, 2.0]),
        nobs=50.0,
        rsquared=np.float64(0.91),
    )
    assert describe(fit) == "OLS fit: y ~ x\n  n 50, R2 0.91\n  coefficients: Intercept 0.5123, x 2"


def test_fitted_models_name_each_coefficient():
    pd = pytest.importorskip("pandas")

    def fit(params):
        model = fake("statsmodels.SARIMAX", endog_names="y", exog_names=["x1"])
        return describe(fake("statsmodels.base.wrapper.ResultsWrapper", model=model, params=params, nobs=9.0))

    assert fit(pd.Series([1.0, 2.0], index=["x1", "sigma2"])) == (
        "SARIMAX fit: y on x1\n  n 9\n  coefficients: x1 1, sigma2 2"
    )
    # one column for each outcome: no list of coefficients, rather than a wrong one
    assert "coefficients" not in fit(pd.DataFrame({0: [0.1, 0.2], 1: [0.3, 0.4]}, index=["const", "x1"]))


def test_a_session_is_described_by_what_it_did():
    from pyptr import fake as provider
    from pyptr import peter

    session = peter("Say hello", ns={}, model=provider(["Hello there."]), quiet=True)
    lines = describe(session).split("\n")
    assert lines[0] == repr(session) and lines[1] == "  answer: 'Hello there.'"


def test_deep_dicts():
    assert describe({"a": {"b": {"c": {"d": 1}}}}).split("\n")[1:] == [
        "  'a': dict of 1: 'b'",
        "    'b': dict of 1: 'c'",
        "      'c': dict of 1: 'd'",
        "        'd': 1",
    ]
    config = {f"part {i}": {"x": {"y": {"z": i}}} for i in range(10)}  # the lower levels do not fit, so all parts show
    assert "'part 9': " in describe(config) and "'z'" not in describe(config)


def test_nothing_is_imported():
    code = (
        "import sys\nfrom pyptr import _describe, _evaluate, _workspace\n"
        "_describe.describe({'a': [1]}); _workspace.workspace_block({'a': 1}); _evaluate.evaluate('1', {})\n"
        "names = 'numpy pandas polars torch matplotlib IPython httpx2 rich prompt_toolkit yaml asyncio'.split()\n"
        "print([n for n in names if n in sys.modules])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.stdout == "[]\n", done.stderr


def test_sizes_of_uneven_containers():
    np = pytest.importorskip("numpy")
    small, large = [np.zeros(1) for _ in range(9999)], np.zeros(10_000_000)
    for x in ([*small, large], [large, *small]):
        assert 80_000_000 < nbytes(x) < 81_000_000 and not size_text(nbytes(x)).startswith("about")
    assert 80_000_000 < nbytes({"a": large, "b": large, "c": [large]}) < 80_001_000  # counted once
    rows = [{"id": i, "text": "x" * 500 + str(i), "tags": ["a", f"b{i}"]} for i in range(50_000)]
    true = sum(
        sys.getsizeof(o) for r in rows for o in (r, r["id"], r["text"], r["tags"], r["tags"][1])
    ) + sys.getsizeof(rows)
    assert 0.8 * true < nbytes(rows) < 1.2 * true and size_text(nbytes(rows)).startswith("about ")
    assert nbytes([threading.Lock()]) and size_text(nbytes([threading.Lock()])).startswith("about ")
    handle = Model()
    handle.pointer = threading.Lock()
    assert nbytes(handle) is None  # what is behind it is not known


def test_an_object_that_holds_itself():
    node = Model()
    node.block, node.children = "x" * 1_000_000, [Model()]
    node.children[0].parent = node
    assert nbytes(node) < 1_002_000
    loop = {}
    loop["me"] = loop
    assert nbytes(loop) < 1000 and describe(loop).startswith("dict of 1\n  'me': dict of 1: 'me'")


def test_long_reprs_are_cut_without_showing_half_a_secret(monkeypatch):
    monkeypatch.setenv("SERVICE_TOKEN", "hunter2-abcdef-123456789")

    class Client:
        def __init__(self, n):
            self.n = n

        def __repr__(self):
            return f"Client({'a' * self.n} hunter2-abcdef-123456789 {'z' * 80})"

    assert not any("hunter" in describe([Client(n)]) for n in range(60))
    assert "hunter" not in describe([b"a" * 10 + b" hunter2-abcdef-123456789 " + b"z" * 80])
    assert len(describe({"a": bytes(10_000_000)})) < 200


def test_sizes():
    assert nbytes("abc") == sys.getsizeof("abc")
    block = "x" * 1_000_000
    assert 10_000_000 <= nbytes([block + str(i) for i in range(10)]) < 11_000_000
    assert nbytes([block] * 1000) < 2_000_000  # the same string a thousand times
    assert 40_000_000 < nbytes({i: "v" * 400 + str(i) for i in range(100_000)}) < 70_000_000
    assert nbytes(len) is None and nbytes(open) is None
    loop = []
    loop.append(loop)
    assert nbytes(loop) and describe(loop)
    model = Model()
    model.data = block
    assert nbytes(model) > 1_000_000
    assert size_text(_describe.About(15_400)) == "about 15 KB"
    texts = {0: "0 B", 999: "999 B", 1000: "1.0 KB", 15_400: "15 KB", 3_400_000: "3.4 MB", 2 * 10**15: "2000 TB"}
    assert {n: size_text(n) for n in texts} == texts and size_text(None) == ""
    assert shape_of([1, 2]) == "2" and shape_of(5) == "" and _describe.SAMPLE == 1000
