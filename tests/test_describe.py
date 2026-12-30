"""Descriptions of objects, and their sizes."""

import collections
import dataclasses
import datetime
import enum
import inspect
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import types

import pytest

from pyptr import _describe, _redact, _workspace, peter
from pyptr import fake as provider
from pyptr._describe import describe, named, nbytes, shape_of, size_text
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
    assert "\n  1 line:\n" in describe(lambda x: x) and "\n  3 lines:\n" in describe(Model.__init__)


def test_the_signature_says_that_the_object_goes_by_position():
    assert str(inspect.signature(describe, eval_str=True)) == "(obj: Any, /, *, budget: int = 150) -> str"


def test_empty_private_fields_leave_room_for_the_others():
    module = Model()
    module.__dict__ = {f"_hooks_{i}": {} for i in range(40)} | {"_layers": {"conv1": 1}, "size": None}
    shown = describe(module)
    assert "_hooks" not in shown and "\n  _layers: dict of 1: 'conv1'\n  size: None" in shown


def test_a_lazy_proxy_is_not_asked_for_its_class():
    asked = []

    class Proxy:
        @property
        def __class__(self):
            asked.append(1)
            return Model

    for x in (Proxy(), [Proxy()], {"a": Proxy()}):
        nbytes(x), shape_of(x)
    assert not asked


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


def test_the_lines_left_out_are_counted():
    lines = ["a b c d"] * 3
    assert _describe._fit([*lines, "x " * 50], 20).endswith("\n... 1 more line")
    assert _describe._fit([*lines, *["x " * 50] * 2], 20).endswith("\n... 2 more lines")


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
    assert describe(np.array(5)) == "ndarray scalar, 8 B, int64\n  5"
    row = np.zeros(1, dtype=[("a", int)])[0]
    assert "(0,)" in describe([row])  # its values are in memory
    assert describe([row.dtype]).endswith("[dtype([('a', '<i8')])]")  # though it has a length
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


def test_the_index_of_a_series_is_shown():
    pd = pytest.importorskip("pandas")
    assert "\n  index: 'p', 'q'\n" in describe(pd.Series([1, 2], index=["p", "q"]))
    assert "index" not in describe(pd.Series([1, 2]))
    levels = pd.MultiIndex.from_product([["a", "b"], [1, 2]], names=["gene", "dose"])
    assert "\n  index: levels gene, dose\n" in describe(pd.Series(range(4), index=levels))
    assert "\nindex: levels gene, dose\n" in describe(pd.DataFrame({"v": range(4)}, index=levels))


def test_a_share_is_0_or_100_percent_only_when_it_is_exact():
    assert describe([True] * 999 + [False]).startswith("list of 1,000: 99% True")
    assert describe([True] + [False] * 999).startswith("list of 1,000: 1% True")
    assert describe([True] * 9).startswith("list of 9: 100% True")
    assert describe([False] * 9).startswith("list of 9: 0% True")
    assert describe([1.0] + [None] * 999).startswith("list of 1,000: 1 to 1, median 1, 99% missing")
    assert describe([None] * 5000 + [1]).startswith("list of 5,001: about 100% missing")


def test_a_lazy_collection_inside_a_container_is_not_asked_for_its_text():
    asked = []

    class Query:
        def __repr__(self):
            asked.append("repr")
            return "rows"

        def __iter__(self):
            asked.append("iter")
            return iter(())

        def __len__(self):
            asked.append("len")
            return 0

    q = Query()
    assert describe([q, q]) == "list of 2: Query\n[<Query>, <Query>]"
    assert "  'a': [<Query>]" in describe({"a": [q]})
    assert describe({q: 1}).endswith("<Query>: 1") and describe(q) and not asked
    peter("go", [q], q, ns={}, model=provider(["Done."]), quiet=True)
    assert not asked

    @dataclasses.dataclass
    class Row:
        n: int

    assert "Row(n=1)" in describe([Row(1)])

    class Mode(enum.Flag):
        READ = 1

    rows = type("Rows", (list,), {})([q] * 1000)
    assert describe(rows).endswith("[<Query>, <Query>, <Query>, <Query>, <Query>, <Query>, ...]") and describe([rows])
    assert describe([type("Bag", (dict,), {})(a=q)]) and not asked

    names = type("Names", (collections.UserList,), {})(["a"])  # these get their __iter__ from the standard library
    assert "<Mode.READ: 1>" in describe([Mode.READ]) and "['a']" in describe([names])


def test_records_and_models_inside_a_list_show_their_fields_though_they_can_be_iterated():
    pydantic = pytest.importorskip("pydantic")
    user = pydantic.create_model("User", id=(int, ...), name=(str, ...))(id=1, name="Ann")
    assert describe([user]) == "list of 1: User\n[User(id=1, name='Ann')]"
    assert nbytes(user)
    before = _workspace._signature(user)
    user.name = "Bea"
    assert _workspace._signature(user) != before  # a change in place is still seen
    methods = {"__iter__": lambda self: pytest.fail("it was read"), "__len__": lambda self: pytest.fail("it was read")}
    # sqlalchemy: the base of Row, and of the RowMapping that `mappings()` gives
    bases = "sklearn.base.BaseEstimator", "sqlalchemy.engine._py_row.BaseRow"
    for name in (*bases, "cupy._core.core.ndarray", "jaxlib._jax.ArrayImpl"):
        base = type(fake(name, **methods))
        x = type("Mine", (base,), {"__repr__": lambda self: "its text"})()
        assert describe([x]).endswith("[its text]")
    plate = type("Plate", (), {**methods, "__repr__": lambda self: "its text"})
    assert describe([plate()]).endswith("[<Plate>]")
    describe.register(plate)(lambda x: "a plate")
    assert describe([plate()]).endswith("[its text]")


def test_of_a_large_subclass_of_a_container_only_what_is_shown_gives_its_text():
    asked = []

    class Item:
        def __repr__(self):
            asked.append(1)
            return "item"

    for base in (list, tuple, collections.deque):
        many = type("Many", (base,), {})([Item()] * 1000)
        assert "item, item, item, item, item, item, ..." in describe(many) and describe([many])
    assert len(asked) < 50


def test_the_tags_of_a_web_page_show_their_text():
    soup = pytest.importorskip("bs4").BeautifulSoup("<p>one</p><p>two</p>", "html.parser")
    assert describe(soup.find_all("p")) == "ResultSet of 2: Tag\n[<p>one</p>, <p>two</p>]"
    assert describe([soup.p]) == "list of 1: Tag\n[<p>one</p>]"  # a tag says that it has any attribute


def test_a_response_inside_a_list_shows_its_status():
    answer = pytest.importorskip("requests").Response()
    answer.status_code = 404
    assert describe([answer]) == "list of 1: Response\n[<Response [404]>]"  # though its body can be iterated


def test_a_relation_inside_a_list_runs_no_query():
    duckdb = pytest.importorskip("duckdb")
    read = []

    def seen(x: int) -> int:
        read.append(x)
        return x

    con = duckdb.connect()
    con.create_function("seen", seen, side_effects=True)
    relation = con.sql("select seen(range::int) as n from range(3)")
    read.clear()
    assert "<DuckDBPyRelation>" in describe([relation, relation]) and not read


def test_nested_dicts_keep_their_order_and_a_large_set_is_not_sorted():
    assert describe([[{"b": 1, "a": 2}]]).endswith("[0]: [{'b': 1, 'a': 2}]")
    compared = []

    class Item(int):
        def __lt__(self, other):
            compared.append(1)
            return int(self) < int(other)

    for kind in (set, frozenset):
        assert describe([1, kind(map(Item, range(20_000)))]).endswith("...})]" if kind is frozenset else "...}]")
    assert len(compared) < 40_000


def test_the_views_of_a_large_dict_are_not_scanned():
    asked = []

    class Item:
        def __repr__(self):
            asked.append(1)
            return "item"

    given = dict.fromkeys(range(20_000), Item())
    for view, some in ((given.keys(), "0, 1"), (given.values(), "item, item"), (given.items(), "(0, item), (1, item)")):
        assert describe(view).startswith(f"{type(view).__name__}([{some}, ") and describe([view]).endswith(", ...])]")
    assert len(asked) < 100


def test_a_text_under_a_secret_name_is_not_described():
    for name in ("api_key", "db_password", "token"):
        for value in ("dilution", b"dilution"):
            assert named(name, value, budget=150) == f"{name}: [a secret]"
    assert named("tokens", [1, 2], budget=150) == f"tokens: {describe([1, 2])}"
    assert named("api_key", 5, budget=150) == "api_key: int: 5" and named("city", "Bern", budget=150).endswith("'Bern'")


@pytest.mark.parametrize("size", range(56, 64))
def test_a_secret_about_as_long_as_the_cut_is_not_shown(size):
    _redact.register_secret("LAB", value := ("i0VpEBOWfbZAVaBSo63bbH6xnAbnBEoonCrb" * 2)[:size])
    for text in (value, f"\\\\\n{value}", f"{value}\\\n"):
        for x in ([text], {"conf": text}, {text: 1}):
            shown = describe(x)
            assert value[:12] not in shown and value[-12:] not in shown, shown


def test_figures():
    plt = pytest.importorskip("matplotlib.figure")
    figure = plt.Figure()
    ax = figure.subplots()
    ax.plot([1, 2])
    ax.set_title("Growth")
    assert describe(figure) == "Figure 6.4 x 4.8 inches, 1 axes\n  axes 0, title 'Growth', draws Line2D"


def test_an_image_shows_its_size_and_mode():
    image = pytest.importorskip("PIL.Image").new("RGB", (640, 480))
    assert shape_of(image) == "640 x 480 RGB"
    assert "'photo': Image 640 x 480 RGB" in describe({"photo": image})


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
        layers={None: 1, "raw": 1},  # anndata 0.14 lists X here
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
    assert "\n  layers: raw\n  uns: note" in shown and "layers None" not in _describe.parts_of(data)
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


def test_a_lazy_frame_whose_server_does_not_answer(monkeypatch):
    never = threading.Event()
    monkeypatch.setattr(_describe, "_within", lambda seconds, read, within=_describe._within: within(0.05, read))
    lazy = fake("polars.LazyFrame", collect_schema=lambda self: never.wait(20))
    assert describe(lazy) == "LazyFrame: its columns cannot be read now, rows not counted"
    never.set()


def test_the_schema_of_a_lazy_frame_is_read_as_agent_code():
    from pyptr import _lane

    lazy = fake("polars.LazyFrame", collect_schema=lambda self: {"agent": _lane.in_agent()})
    with _lane.agent_code():
        assert "agent True" in describe(lazy)


def hdf5(cls, items=None, name="/", **fields):
    """An object like one of h5py, whose class is a subclass of Group or Dataset, or is one. Reading a value fails."""

    def get(self, key):
        return items[key] if items is not None else pytest.fail("a value was read")

    methods = {"__getitem__": get, "__iter__": lambda self: iter(items), "__len__": lambda self: len(items)}
    made = fake(cls, __bool__=lambda self: not fields.get("closed"), **methods)
    type(made).name = name
    for field, value in fields.items():
        setattr(type(made), field, value)
    return made


def test_hdf5_shows_names_shapes_and_types_and_reads_no_value():
    table = hdf5("h5py._hl.dataset.Dataset", shape=(1000, 20), dtype="float32", chunks=(100, 20))
    assert shape_of(table) == "1,000 x 20"
    assert describe(table) == "Dataset 1,000 x 20, float32, chunks 100 x 20, in a file: its values are not read"
    one = hdf5("h5py._hl.dataset.Dataset", shape=(), dtype="int64", chunks=None)
    assert describe(one) == "Dataset scalar, int64, in a file: its values are not read"
    group = hdf5("h5py._hl.group.Group", {"x": table, "sub": hdf5("h5py._hl.group.Group", {}, name="/sub")}, name="/")
    assert describe(group) == "Group /: 2 entries\n  x: Dataset 1,000 x 20 float32\n  sub: Group"
    many = hdf5("h5py._hl.group.Group", {f"d{i}": one for i in range(100)}, name="/many")
    assert len(describe(many, budget=1000).split("\n")) == 32


def test_hdf5_of_a_closed_file_is_said_to_be_closed():
    never = property(lambda self: pytest.fail("a closed object raises"))
    table = hdf5("h5py.Dataset", closed=True, shape=never, dtype=never, chunks=never)
    assert describe(table) == "Dataset closed" and describe(hdf5("h5py.Group", closed=True)) == "Group closed"


def test_connections_say_how_to_list_the_tables():
    import sqlite3

    con = sqlite3.connect(":memory:")
    shown = describe(con)
    con.close()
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


def test_sizes_of_what_is_behind_a_class_of_a_package():
    np = pytest.importorskip("numpy")
    forest = Model()
    forest.trees = [[np.random.RandomState(0)]]
    assert nbytes(forest) is None  # compiled content in a list is as unknown as in an attribute
    assert nbytes([forest, Model()])
    forest.trees = [np.int64(1), np.float32(2)]
    assert nbytes(forest)  # the size of a number is known
    masked = np.ma.masked_greater(np.arange(1000.0), 5)
    assert nbytes(masked) == 9000
    texts = np.array(["x" * 1000, "y" * 1000], dtype=object)
    assert nbytes(np.ma.masked_array(texts, mask=[True, False])) == nbytes(texts) + 2

    class Matrix(dict):
        pass

    matrix = Matrix()
    matrix.items_of_it = {i: float(i) for i in range(1000)}
    assert nbytes(matrix) > 50_000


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
