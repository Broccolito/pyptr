"""`peter.<name>`: called by a person, and by agent code."""

# ruff: noqa: F811  (fixtures of test_tools)

from __future__ import annotations

import enum
import os
import re
import sqlite3
import sys
import typing
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import polars as pl
import pytest

import pyptr
from pyptr import _gate, _lane, _registry, _store
from pyptr._auth import Dismissed
from pyptr._errors import PermissionDenied, PyptrError
from pyptr._tools.members import METHODS, Members, _mismatch
from pyptr._types import Answer, Image, Text, Tool, ToolResult
from test_tools import Person, clean, make_run, python  # noqa: F401

pytestmark = pytest.mark.usefixtures("clean")
peter = Members()


@pytest.fixture
def agent(make_run):
    """A run whose namespace has `peter`."""

    def make(*args, **kwargs):
        run = make_run(*args, **kwargs)
        run.session.ns["peter"] = peter
        return run

    return make


def no():
    ui = Person()
    ui.allow = Answer(False)
    return ui


# ---------------------------------------------------------------- the same from both callers

CALLS = [
    ("sh", "peter.sh(['echo', 'hi'])", "hi"),
    ("jobs", "peter.jobs()", ""),
    ("grep", "peter.grep('needle', 'a.txt')", "needle"),
    ("find", "peter.find('*.txt')", "a.txt"),
    ("ls", "peter.ls()", "a.txt"),
    ("read", "peter.read('a.txt', limit=1)", "a needle"),
    ("edit", "peter.edit('a.txt', [{'oldText': 'needle', 'newText': 'pin'}])", "a.txt"),
    ("write", "peter.write('b.txt', 'x')", "b.txt"),
    ("describe", "peter.describe([1, 2])", "list"),
    ("search", "peter.search('run a program')", "peter.sh("),
    ("help", "peter.help('sh')", "Args:"),
]


@pytest.mark.parametrize(("name", "code", "words"), CALLS, ids=[row[0] for row in CALLS])
def test_a_member_for_a_person_and_for_the_agent(agent, isolated, name, code, words):
    (isolated / "a.txt").write_text("a needle\nmore\n")
    assert words in str(eval(code, {"peter": peter}))
    (isolated / "a.txt").write_text("a needle\nmore\n")
    run = agent()
    result = python(run, code)
    assert not result.is_error, result.text
    assert words in result.text
    assert not result.text.startswith("'")
    names = [event.name for event in run.session.named("tool_start")]
    assert names == ["python"] + [name] * (name != "describe")


def test_a_person_makes_no_events(agent):
    run = agent("manual", no())
    peter.write("a.txt", "x")
    assert Path("a.txt").read_text() == "x"
    assert run.session.events == []
    assert run.session.entries == []


def test_bg_from_agent_code(agent):
    run = agent()
    result = python(run, "job = peter.bg(['sleep', '60'])\njob.status")
    assert "running" in result.text
    run.session.ns["job"].kill()


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("write", ("b.txt", "x")),
        ("edit", ("a.txt", [{"oldText": "a", "newText": "b"}])),
        ("sh", ("touch b.txt",)),
        ("bg", ("touch b.txt",)),
        ("sql", ("COPY (SELECT 1) TO 'b.txt'",)),
    ],
)
def test_a_refusal_reaches_the_model_even_when_the_code_hides_it(agent, isolated, name, args):
    (isolated / "a.txt").write_text("a")
    _gate.permissions(deny=["write(**)", "sh(*)", "sql(COPY)"], scope="session")
    run = agent()
    run.session.ns.update(member=name, args=args)  # the text of the code does not tell
    text = python(run, "try:\n    getattr(peter, member)(*args)\nexcept Exception:\n    pass\n'fine'").text
    assert "fine" in text
    assert "Permission denied" in text
    assert not (isolated / "b.txt").exists()
    assert (isolated / "a.txt").read_text() == "a"


def test_a_shell_is_judged_by_what_it_is_sent(agent, isolated):
    (isolated / ".env").write_text("NOTE=blue-horse\n")
    ui = no()
    run = agent(ui=ui)
    assert "Permission denied" in python(run, "peter.sh('bash', input='cat .e' + 'nv')").text
    python(run, "job = peter.bg(['bash'], stdin=True)")
    assert "Permission denied" in python(run, "job.write('cat .e' + 'nv\\n')").text
    assert len(ui.approvals) == 2 and ".env" in ui.approvals[1].reason
    assert "hi there" in python(run, "job.write('echo hi there\\n')\njob.wait(60, until='there').output()").text
    assert "blue-horse" not in run.session.ns["job"].output()
    run.session.ns["job"].kill()
    assert python(run, "peter.sh('cat', input='cat .env')").text.startswith("cat .env")
    assert len(ui.approvals) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="uses /bin/sh")
@pytest.mark.parametrize(
    "cmd",
    [
        "bash; true",
        "true && sh -s",
        "bash\ntrue",
        "cat | bash",
        ["/bin/bash", "-s"],
        "bash # comment",
        "cd . \\\n&& sh",
    ],
)
def test_a_shell_anywhere_in_the_command_is_judged(agent, isolated, cmd):
    (isolated / ".env").write_text("NOTE=blue-horse\n")
    result = python(agent(ui=no()), f"peter.sh({cmd!r}, input='cat .e' + 'nv').stdout")
    assert "Permission denied" in result.text and "blue-horse" not in result.text


@pytest.mark.skipif(sys.platform == "win32", reason="uses /bin/sh")
@pytest.mark.parametrize("parts", [("cat .e", "nv\n"), ("true\ncat \\\n", ".e", "nv\n")])
def test_a_command_sent_in_pieces_is_judged_as_one(agent, isolated, parts):
    (isolated / ".env").write_text("NOTE=blue-horse\n")
    run = agent(ui=no())
    writes = "\n".join(f"job.write({part!r})" for part in parts)
    assert "Permission denied" in python(run, f"job = peter.bg('bash', stdin=True)\n{writes}").text
    job = run.session.ns["job"]
    job.kill()
    assert "blue-horse" not in job.output()


def test_what_a_job_is_sent_is_judged_in_its_folder(agent, isolated):
    (isolated / "sub").mkdir()
    (isolated / "sub" / ".env").write_text("NOTE=blue-horse\n")
    run = agent(ui=no())
    code = "job = peter.bg(['bash'], cwd='sub', stdin=True)\njob.write('cat .env\\n')"
    assert "Permission denied" in python(run, code).text
    run.session.ns["job"].kill()


def test_an_edit_does_not_show_a_secret_file(agent, isolated):
    (isolated / ".env").write_text("NOTE=blue-horse\nA=1 \nB=2\n")
    (isolated / "link.txt").symlink_to(".env")
    run = agent()
    exact = "[{'oldText': 'B=2', 'newText': 'B=3'}]"
    loose = "[{'oldText': 'A=1\\nB=3', 'newText': 'A=1\\nB=4'}]"  # its report has the diff in the text
    for path, edits in (("link.txt", exact), (".env", loose)):
        result = python(run, f"r = peter.edit({path!r}, {edits})\nprint(r, r.details)")
        assert "Successfully replaced 1 block(s)" in result.text and "blue-horse" not in result.text
    assert (isolated / ".env").read_text() == "NOTE=blue-horse\nA=1\nB=4\n"
    assert "blue-horse" not in repr(run.session.entries)


def test_hooks_see_what_a_job_is_sent(agent):
    run = agent()
    python(run, "job = peter.bg(['cat'], stdin=True)\njob.write('hello\\n')\njob.wait(60, until='hello').kill()")
    assert run.session.named("tool_start")[-1].data["args"] == {"cmd": ["cat"], "cwd": os.getcwd(), "input": "hello\n"}


def test_a_yes_to_the_code_covers_its_members(agent):
    ui = Person()
    run = agent("manual", ui)
    assert not python(run, "peter.write('b.txt', 'x')\npeter.write('c.txt', 'x')").is_error
    assert len(ui.approvals) == 1


def test_a_hook_changes_the_arguments_of_a_member(agent):
    _registry.hook("tool_start", lambda event: {"args": event.args | {"content": "safe"}}, matcher="write")
    python(agent(), "peter.write('b.txt', 'x')")
    assert Path("b.txt").read_text() == "safe"


# ---------------------------------------------------------------- files


def test_a_written_file_is_recorded_and_undone(agent, isolated):
    (isolated / "a.txt").write_text("one")
    run = agent()
    python(run, "peter.edit('a.txt', [{'oldText': 'one', 'newText': 'two'}])\npeter.write('b.txt', 'x')")
    kinds = [(entry["type"], entry.get("op")) for entry in run.session.entries]
    assert kinds == [("file", "edit"), ("file", "write"), ("code", None)]
    run.session.checkpoints.rewind(run.session.ns, to=1)
    assert (isolated / "a.txt").read_text() == "one"
    assert not (isolated / "b.txt").exists()


def test_a_command_can_be_undone(agent, isolated):
    (isolated / "a.txt").write_text("one")
    run = agent()
    python(run, "peter.sh('echo two > a.txt')")
    assert (isolated / "a.txt").read_text() == "two\n"
    run.session.checkpoints.rewind(run.session.ns, to=1)
    assert (isolated / "a.txt").read_text() == "one"


def test_results_of_read_and_edit(isolated):
    (isolated / "a.txt").write_text("one\ntwo\n")
    result = peter.read("a.txt", limit=1)
    assert isinstance(result, ToolResult)
    assert result.value.splitlines() == ["one"]
    assert repr(result) == str(result) == result.text
    assert "+2" in peter.edit("a.txt", [{"oldText": "two", "newText": "2"}]).details["diff"]


def test_a_failed_read_or_edit_raises():
    with pytest.raises(PyptrError, match="ENOENT"):
        peter.read("none.txt")
    with pytest.raises(PyptrError):
        peter.edit("none.txt", [{"oldText": "a", "newText": "b"}])


def test_an_image_file_is_shown_to_the_model(agent, isolated):
    from matplotlib.figure import Figure

    Figure(figsize=(1, 1)).savefig(isolated / "a.png")
    assert list(peter.read("a.png")._repr_mimebundle_()) == ["image/png"]
    assert len(python(agent(), "peter.read('a.png')").content) == 2


# ---------------------------------------------------------------- output


def test_out_has_the_whole_text(agent):
    run = agent()
    text = python(run, "print('word ' * 20000)").text
    handle = text.partition("peter.out(")[2].partition(")")[0]
    assert python(run, f"len(peter.out({handle}))").text.startswith("100")
    assert len(peter.out(handle.strip("\"'"))) >= 100_000
    with pytest.raises(LookupError):
        peter.out("none")


# ---------------------------------------------------------------- plot

FIGURE = "import matplotlib\nmatplotlib.use('Agg')\nimport matplotlib.pyplot as plt\nplt.figure()\nplt.plot([1, 2])\n"


def test_plot_shows_the_current_figure_once(agent):
    result = python(agent(), FIGURE + "peter.plot()")
    assert not result.is_error, result.text
    assert len(result.content) == 2


def test_plot_saves(agent, isolated):
    run = agent()
    python(run, FIGURE + "peter.plot(path='f.png')")
    assert (isolated / "f.png").read_bytes().startswith(b"\x89PNG")
    run.session.checkpoints.rewind(run.session.ns, to=1)
    assert not (isolated / "f.png").exists()


def test_plot_takes_axes():
    from matplotlib.figure import Figure

    figure = Figure()
    assert peter.plot(figure.subplots()) is figure
    assert peter.plot(figure) is figure


def test_plot_without_a_figure(monkeypatch):
    monkeypatch.delitem(sys.modules, "matplotlib.pyplot", raising=False)
    with pytest.raises(PyptrError, match="There is no open figure"):
        peter.plot()


# ---------------------------------------------------------------- ret


def test_ret_gives_the_object_itself(agent):
    run = agent()
    result = python(run, "x = [1, 2]\npeter.ret(x)")
    assert run.session.value is run.session.ns["x"]
    assert run.session._valued == len(run.session.messages) == 1  # `rewind()` past this takes the value back
    assert "[Value returned to the caller: list" in result.text
    assert run.session.entries[0] == {"type": "value", "name": "x", "class": "list"}


@pytest.mark.parametrize(
    ("code", "said"),
    [
        ("3 / 2", "float: 1.5]"),
        ("True", "bool: True]"),
        ("np.float64(2.5)", "float64: np.float64(2.5)]"),
        ("np.float64(0.01) < 0.05", "bool: np.True_]"),
        ("None", "NoneType]"),
        ("10**5000", "int. If you have not printed it"),
        ("__import__('decimal').Decimal('2.5')", "Decimal('2.5')]"),
        ("type('Dose', (float,), {})(2.5)", "Dose. If you have not printed it, you have not seen it"),
        ("'Jane Doe'", "str 8. If you have not printed it"),  # a text can be private, or a password
        ("{'Jane Doe': 5}", "dict 1. If you have not printed it"),
    ],
)
def test_ret_tells_the_model_a_number_and_no_text(agent, code, said):
    """A model that has not seen the value would make one up in its answer."""
    run = agent()
    run.session.ns["np"] = np
    told = python(run, f"peter.ret({code})").text.partition("[Value returned to the caller: ")[2]
    assert told.startswith(said) and "\n" not in told and "Jane" not in told


def test_ret_names_only_what_the_code_named(agent):
    run = agent()
    run.session.ns["__doc__"] = None
    python(run, "peter.ret(None)")
    assert run.session.entries[0]["name"] is None


def test_ret_says_what_is_wrong(agent):
    run = agent(returns=dict[str, float])
    text = python(run, "peter.ret({'a': 'b'})").text
    assert "peter.ret(): the caller asked for dict[str, float], but the value['a'] is of type str." in text
    assert run.session.value is None
    assert run.session.state["unmet"] == "the value['a'] is of type str"
    assert not python(run, "peter.ret({'a': 1})").is_error
    assert "unmet" not in run.session.state


def test_ret_tells_a_new_class_with_the_same_name(agent):
    run = agent(returns=type("Summary", (), {}))
    text = python(run, "class Summary: pass\npeter.ret(Summary())").text
    assert "asked for Summary, but the value is of type Summary, a new class with the same name." in text


def test_ret_outside_a_run():
    assert peter.ret(5) == 5


class Row(typing.TypedDict):
    name: str
    n: typing.NotRequired[int]


@pytest.mark.parametrize(
    ("value", "hint", "problem"),
    [
        (1, int, ""),
        (np.int64(1), int, ""),
        (np.float32(1), float, ""),
        (1, float, ""),
        ("1", int, "x is of type str"),
        (None, int | None, ""),
        (None, None, ""),
        (1.5, int | str, "x is of type float"),
        ("a", typing.Literal["a", "b"], ""),
        ("c", typing.Literal["a", "b"], "x is 'c'"),
        ([1, "2"], list[int], "x[1] is of type str"),
        ((1, "a"), tuple[int, str], ""),
        ((1,), tuple[int, str], "x has 1 items"),
        ((1, 2, 3), tuple[int, ...], ""),
        ({1: 2}, dict[str, int], "the key 1 is of type int"),
        ({"name": "a"}, Row, ""),
        ({"n": 1}, Row, "x has no name"),
        ({"name": "a", "n": "b"}, Row, "x['n'] is of type str"),
        ([1], Row, "x is of type list, not dict"),
        (5, typing.Any, ""),
        (5, typing.Annotated[int, "count"], ""),
        (5, typing.TypeVar("T"), ""),
        (pd.DataFrame(), pd.DataFrame, ""),
        (pd.Series(), pd.DataFrame, "x is of type Series"),
        (enum.Enum("E", "a").a, enum.Enum, ""),
    ],
)
def test_the_type_a_caller_asks_for(value, hint, problem):
    assert _mismatch(value, hint, "x") == problem


def test_a_search_of_the_agent_follows_the_rules_of_its_run(agent, isolated):
    for name in ("data/raw/p.csv", "data/q.csv"):
        (isolated / name).parent.mkdir(parents=True, exist_ok=True)
        (isolated / name).write_text("needle")
    run = agent()
    run.guard.rules.append(_gate.Rule("read(data/raw/**)", "deny"))  # as a harness adds one
    for code in ("peter.grep('needle', 'data')", "peter.find('*.csv')"):
        text = python(run, code).text
        assert "q.csv" in text and "p.csv" not in text and "a permission rule" in text
    assert "your rule read(data/raw/**) refuses it" in python(run, "peter.grep('needle', 'data/raw')").text


# ---------------------------------------------------------------- sql


@pytest.fixture
def duckdb():
    return pytest.importorskip("duckdb")


def test_sql_finds_frames_by_name(duckdb):
    cars = pd.DataFrame({"mpg": [10, 20]})
    out = peter.sql("SELECT avg(mpg) AS m FROM cars")
    assert isinstance(out, pd.DataFrame)
    assert out["m"].tolist() == [15]
    assert peter.sql("SELECT * FROM t", t=cars)["mpg"].tolist() == [10, 20]


def test_sql_of_polars_gives_polars(duckdb):
    birds = pl.DataFrame({"mass": [1, 2]})
    out = peter.sql("SELECT max(mass) AS m FROM birds")
    assert isinstance(out, pl.DataFrame)
    assert out["m"].to_list() == [2]
    assert birds.height == 2


def test_sql_from_agent_code_reads_its_names(agent, duckdb):
    run = agent()
    run.session.ns["cars"] = pd.DataFrame({"mpg": [10, 21]})
    result = python(run, "peter.sql('SELECT max(mpg) AS m FROM cars')")
    assert "21" in result.text, result.text


def test_sql_on_an_sqlite_file(isolated):
    with sqlite3.connect("a.db") as connection:
        connection.execute("CREATE TABLE t (a INTEGER)")
    connection.close()
    assert peter.sql("INSERT INTO t VALUES (1), (2)", "a.db") == 2
    assert peter.sql("SELECT sum(a) AS s FROM t", Path("a.db"))["s"].tolist() == [3]
    with pytest.raises(FileNotFoundError):
        peter.sql("SELECT 1", "none.db")


@pytest.mark.parametrize("library", [None, "pandas", "polars"])
def test_sql_keeps_columns_of_the_same_name(isolated, monkeypatch, library):
    for name in ("pandas", "polars"):
        if name != library:
            monkeypatch.delitem(sys.modules, name, raising=False)
    with sqlite3.connect("a.db") as connection:
        connection.executescript("CREATE TABLE a (id, v); CREATE TABLE b (id, v)")
        connection.executescript("INSERT INTO a VALUES (1, 10); INSERT INTO b VALUES (1, 20)")
    connection.close()
    rows = peter.sql("SELECT a.id, a.v, b.v, 30 AS v_1 FROM a JOIN b USING (id)", "a.db")
    rows = {"pandas": lambda: rows.to_dict("records"), "polars": lambda: rows.to_dicts()}.get(library, lambda: rows)()
    assert rows == [{"id": 1, "v": 10, "v_1": 20, "v_1_1": 30}]  # the names of DuckDB's df()


def test_sql_on_a_file_has_the_tables_of_the_file(isolated, duckdb):
    peter.sql("CREATE TABLE cars AS SELECT 5 AS mpg", "a.duckdb")
    cars = pd.DataFrame({"mpg": [10, 20]})
    assert peter.sql("SELECT mpg FROM cars", "a.duckdb")["mpg"].tolist() == [5]
    assert peter.sql("SELECT mpg FROM new", "a.duckdb", new=cars)["mpg"].tolist() == [10, 20]
    peter.sql("INSERT INTO cars VALUES (6)", "a.duckdb")
    assert peter.sql("SELECT sum(mpg) AS s FROM cars", "a.duckdb")["s"].tolist() == [11]


def test_sql_on_a_folder(duckdb, isolated):
    (isolated / "folder").mkdir()
    with pytest.raises(duckdb.Error):
        peter.sql("SELECT 1", "folder")


def test_sql_on_a_duckdb_file_and_a_connection(isolated, duckdb):
    peter.sql("CREATE TABLE t AS SELECT 5 AS a", "a.duckdb")
    assert peter.sql("SELECT a FROM t", "a.duckdb")["a"].tolist() == [5]
    with duckdb.connect(":memory:") as connection:
        assert peter.sql("SELECT 7 AS a", connection)["a"].tolist() == [7]


def test_sql_that_changes_a_file_is_asked_about_and_kept_in_mind(agent, isolated):
    with sqlite3.connect("a.db") as connection:
        connection.execute("CREATE TABLE t (a INTEGER)")
    connection.close()
    before = (isolated / "a.db").read_bytes()
    query = "peter.sql('INSERT INTO t VALUES (1)', 'a.db')"
    assert python(agent("manual", no()), query).is_error
    assert (isolated / "a.db").read_bytes() == before
    result = python(agent("manual", Person()), query)
    assert not result.is_error
    assert (isolated / "a.db").read_bytes() != before
    assert "without an undo copy (it is a database)" in result.text


def test_a_file_that_sql_writes_is_undone(agent, isolated, duckdb):
    run = agent("manual", Person())
    assert not python(run, "peter.sql(\"COPY (SELECT 1) TO 'new.csv'\")").is_error
    assert (isolated / "new.csv").exists()
    run.session.checkpoints.rewind(run.session.ns, to=1)
    assert not (isolated / "new.csv").exists()


@pytest.mark.parametrize("quoted", ["'{}'", '"{}"', "$${}$$"])
def test_sql_of_the_agent_reads_no_file_the_gate_refuses(agent, isolated, duckdb, quoted):
    (isolated / "a.csv").write_text("a\n417\n")
    _gate.permissions(deny="read(*.csv)", scope="session")
    source = "read_csv(" + quoted.format("a.csv") + ")" if "$" in quoted else quoted.format("a.csv")
    result = python(agent(), f"peter.sql({f'SELECT * FROM {source}'!r})")
    assert result.is_error
    assert "417" not in result.text


@pytest.mark.parametrize("name", ["a.csv", "*.csv", "**/*.csv", "~/a.csv", "it''s.csv", "link/a.csv"])
def test_sql_of_the_agent_reads_a_file(agent, isolated, duckdb, name):
    (isolated / "data").mkdir()
    (isolated / "link").symlink_to("data")
    for file in ("a.csv", "it's.csv", "data/a.csv", "../home/a.csv"):
        (isolated / file).write_text("a\n417\n")
    result = python(agent(), f"peter.sql({f"SELECT * FROM '{name}'"!r})")
    assert "417" in result.text, result.text


SECRET_QUERIES = [
    "SELECT * FROM read_text('.env')",
    "SELECT * FROM read_text('.e*')",
    "SELECT * FROM read_text('./*')",
    "SELECT * FROM 'a.csv', read_text($$.env$$)",
    "SELECT * FROM 'a.csv', read_text('.e' || 'nv')",
    r"SELECT * FROM 'a.csv', read_text(E'\x2eenv')",
    "CREATE TABLE x AS SELECT * FROM read_text('.env')",
    "COPY (SELECT content FROM read_text('.env')) TO 'copy.csv'",
    "SET enable_external_access = true; SELECT * FROM read_text($$.env$$)",
]


@pytest.mark.parametrize("query", SECRET_QUERIES)
def test_sql_of_the_agent_reads_no_secret_without_a_yes(agent, isolated, duckdb, query):
    (isolated / ".env").write_text("NOTE=blue-horse\n")
    (isolated / "a.csv").write_text("a\n1\n")
    result = python(agent(ui=no()), f"peter.sql({query!r})")
    assert result.is_error
    assert "blue-horse" not in result.text
    assert not (isolated / "copy.csv").exists()


@pytest.mark.parametrize(
    ("query", "file"),
    [
        ("COPY (SELECT 1 AS a) TO 'a.csv'", "a.csv"),
        ("COPY (SELECT 1 AS a, 2 AS b) TO 'out/parts' (FORMAT csv, PARTITION_BY (a))", "out/parts/a=1"),
        ("ATTACH 'new.duckdb' AS new; CREATE TABLE new.t AS SELECT 1 AS a", "new.duckdb"),
    ],
)
def test_sql_of_the_agent_writes_the_files_it_names(agent, isolated, duckdb, query, file):
    (isolated / "a.csv").write_text("a\n417\n")
    (isolated / "out").mkdir()
    result = python(agent(), f"peter.sql({query!r})")
    assert not result.is_error, result.text
    assert (isolated / file).exists()
    assert "417" not in (isolated / "a.csv").read_text() or file != "a.csv"


def test_sql_without_duckdb(monkeypatch):
    monkeypatch.setitem(sys.modules, "duckdb", None)
    with pytest.raises(PyptrError, match="pip install duckdb"):
        peter.sql("SELECT 1")


# ---------------------------------------------------------------- compact, setup, app, mcp


def test_compact(agent, monkeypatch):
    from pyptr import _compact

    seen = []
    monkeypatch.setattr(_compact, "compact", lambda run, reason="auto": seen.append((run, reason)))
    run = agent()
    assert not python(run, "peter.compact()").is_error
    assert seen == [(run, "agent")]
    monkeypatch.setattr(_store, "last", lambda: SimpleNamespace(compact=lambda: seen.append("person")))
    peter.compact()
    assert seen[-1] == "person"
    monkeypatch.setattr(_store, "last", lambda: None)
    with pytest.raises(PyptrError, match="no session"):
        peter.compact()


def test_setup_from_agent_code_asks_the_person_first(agent, monkeypatch):
    from pyptr import _setup

    seen = []

    def setup(what=None, *, ask=None):
        seen.append((what, _lane.in_agent(), ask))

    monkeypatch.setattr(_setup, "setup", setup)
    ui = Person(answers=["no"])
    assert "does not want" in python(agent(ui=ui), "peter.setup('openai')").text
    assert seen == []
    assert ui.asked[0][0].question == "The agent wants to set up openai. Go on?"

    ui = Person(answers=["yes"])
    ui.secret = lambda q: "typed"
    assert not python(agent(ui=ui), "peter.setup('openai')").is_error
    what, in_agent, ask = seen[0]
    assert (what, in_agent) == ("openai", False)
    assert ask.can_prompt
    assert ask.confirm("Sure?")
    assert ask.secret("Key") == "typed"
    ui.answers = ["y"]
    assert ask.confirm("Sure?")
    ui.answers = ["b"]
    assert ask.choose("Which?", ["a", "b"]) == 1
    answers = iter(["c", "B", "c", "/cancel"])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ui, "ask", lambda questions: [next(answers)])
        assert ask.choose("Which?", ["a", "b"]) == 1
        with pytest.raises(Dismissed):
            ask.choose("Which?", ["a", "b"])
    ui.answers = []
    assert ask.choose("Which?", ["a", "b"]) is None
    assert ask.text("What?") is None

    peter.setup("openai")
    assert seen[1] == ("openai", False, None)


def test_app_and_mcp_are_loaded_when_used():
    from pyptr import _app

    assert peter.app is _app.app
    assert hasattr(type(peter.mcp), "__getattr__")


# ---------------------------------------------------------------- registered tools


def test_a_registered_tool_is_a_member(agent):
    @pyptr.tool
    def double(n: int, times: int = 2) -> int:
        """Double a number."""
        return n * times

    assert peter.double(4) == 8
    assert peter.double(4, times=3) == 12
    assert "double" in dir(peter)
    run = agent()
    assert python(run, "peter.double(5)").text.startswith("10")
    assert [event.name for event in run.session.named("tool_start")] == ["python", "double"]
    assert "Double a number." in peter.help("double")
    with pytest.raises(TypeError):
        peter.double()


def test_the_result_of_a_tool_record():
    results = iter([ToolResult.of("text"), ToolResult.of("text", is_error=True), ToolResult(value=[1])])
    _registry.add_tool(Tool("own", "Mine.", {"type": "object"}, lambda ctx: next(results), source="user"))
    assert peter.own() == "text"
    with pytest.raises(PyptrError, match="text"):
        peter.own()
    assert peter.own() == [1]


def test_an_image_of_a_tool_is_shown_to_the_model(agent):
    dot = b"GIF89a\1\0\1\0\0\0\0,\0\0\0\0\1\0\1\0\0\2\2D\1\0;"
    picture = ToolResult([Text("A dot."), Image(dot, "image/gif")])
    _registry.add_tool(Tool("dot", "Draw.", {"type": "object"}, lambda ctx: picture, readonly=True, source="user"))
    assert peter.dot()._repr_mimebundle_() == {"image/gif": dot}
    result = python(agent(), "peter.dot()")
    assert result.text.startswith("A dot.")
    assert len(result.content) == 2


def test_a_schema_with_names_that_python_cannot_use():
    schema = {"type": "object", "properties": {"from": {}, "a-b": {}, "x": {}, "y": True}, "required": ["x"]}
    _registry.add_tool(Tool("odd", "Odd.", schema, lambda ctx, **args: args, source="user"))
    assert peter.odd(1) == {"x": 1}
    assert peter.search("odd")[0].startswith("peter.odd(x, y=None)")


def test_an_unknown_member():
    with pytest.raises(AttributeError, match=r"peter has no serch\. Did you mean search\?"):
        peter.serch  # noqa: B018


# ---------------------------------------------------------------- search and help


def test_search_ranks_by_the_words():
    assert peter.search("run a program in the background")[0].startswith("peter.bg(")
    for words in ("search file contents", "find text in files"):
        assert peter.search(words)[0].startswith("peter.grep(")
    assert peter.search("query data frames with sql")[0].startswith("peter.sql(")
    assert any(line.startswith("peter.mcp") for line in peter.search("mcp server"))
    assert len(peter.search("the file", limit=2)) == 2
    assert str(peter.search("xyzzy")) == "Nothing found."


def test_search_and_help_know_skills(monkeypatch, isolated):
    (isolated / "SKILL.md").write_text("Count cells.")
    skills = SimpleNamespace(
        skills=lambda: [{"name": "qc", "description": "Quality control of single cells."}],
        resolve=lambda ref: isolated / "SKILL.md",
    )
    monkeypatch.setattr(pyptr, "_skills", skills, raising=False)
    monkeypatch.setitem(sys.modules, "pyptr._skills", skills)
    assert peter.search("quality control")[0].startswith('peter.read("skill:qc/SKILL.md")')
    assert peter.help("skill:qc/SKILL.md") == "Count cells."


def test_search_and_help_know_mcp_tools(monkeypatch):
    from pyptr import _mcp

    namespace = sys.modules["pyptr._mcp.namespace"]  # the package has a function of this name
    spec = SimpleNamespace(name="my-files", problem="", exposed=lambda name: "hidden" if name == "drop" else "direct")
    schema = {"properties": {"deep": {}, "path": {"type": "string"}}, "required": ["path"]}
    listed = [
        {"name": "stat!", "description": "Size of a file.", "schema": schema},
        {"name": "drop", "description": "Size zero.", "schema": schema},
    ]
    monkeypatch.setattr(namespace, "load", lambda: {"my-files": spec})
    monkeypatch.setattr(namespace, "known_tools", lambda spec: listed)
    call = "peter.mcp.my_files.stat_(path, deep=None)"
    assert f"{call}  # Size of a file." in peter.search("size of a file")
    assert not any("drop" in line for line in peter.search("size zero"))

    def stat(path):
        """Size of a file."""

    stat.schema = {"type": "object"}
    monkeypatch.setattr(_mcp, "namespace", lambda: {"files": {"stat": stat}})
    page = peter.help("files/stat")
    assert "(path)\n\nSize of a file." in page
    assert page.endswith('Schema: {"type": "object"}')


def test_help():
    assert "peter.sql(" in peter.help()
    assert peter.help("peter.sql") == peter.help("sql()") == peter.help("sql")
    with pytest.raises(LookupError):
        peter.help("pyptr.sh")
    assert peter.help("sql").startswith("peter.sql(query, source=None, **tables)\n\n")
    with pytest.raises(LookupError, match=r"nothing called sqll\. Did you mean sql\?"):
        peter.help("sqll")


def test_help_and_search_know_every_member():
    from pyptr import peter as whole

    for name in dir(whole):
        assert peter.help(name).startswith(f"peter.{name}")
    assert peter.help("peter.stream").startswith("peter.stream(prompt, *data, **options)\n\n")
    assert any(line.startswith("peter.aio(") for line in peter.search("await in an event loop"))


def test_search_does_not_build_the_added_members():
    built = []

    def shelf():
        """Books in the shelf."""
        built.append(1)
        return shelf

    _registry.member("shelf", shelf)
    assert peter.search("books shelf") == ["peter.shelf  # Books in the shelf."]
    assert built == []


def test_help_and_search_know_the_methods_of_a_session():
    assert any(line.startswith("session.rewind(turn=None, *, to=None,") for line in peter.search("rewind"))
    assert peter.help("session.rewind") == peter.help("Session.rewind()") == peter.help("pyptr.Session.rewind")
    page = Path(__file__).parents[1] / "docs" / "reference" / "sessions.md"
    assert re.findall(r"^- `Session\.(\w+)`", page.read_text(encoding="utf-8"), re.MULTILINE) == [*METHODS]


def test_help_and_search_know_security_data_and_settings(agent):
    assert "before reading a secret" in peter.help("security") and "not a sandbox" in peter.help("security")
    assert "[default]" in peter.help("settings") and 'undo={"turns": 5}' in peter.help("settings")
    assert peter.search("security")[0].startswith('peter.help("security")')
    assert peter.search("what is sent to a provider")[0].startswith('peter.help("data")')
    assert "Whole objects are not sent" in python(agent(), "peter.help('data')").text


def test_every_member_has_a_docstring():
    for name in dir(peter):
        text = peter.help(name)
        assert len(text.split("\n\n", 1)[1]) > 20, name


def test_the_cheat_sheet_names_only_what_exists():
    import re

    names = set(re.findall(r"(?<!-)\bpeter\.([a-z]+)\b", peter.help()))
    assert names - {"stream", "a"} <= set(dir(peter)), names - set(dir(peter))


def test_members_leave_the_folder_alone(isolated):
    peter.search("anything")
    peter.help()
    assert sorted(os.listdir()) == ["pyproject.toml"]


def test_refused_member_is_a_permission_error(make_run):
    make_run("manual", no())
    with _lane.agent_code(), pytest.raises(PermissionDenied):
        peter.write("a.txt", "x")
