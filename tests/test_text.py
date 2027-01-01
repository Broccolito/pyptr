from __future__ import annotations

import pytest

from pyptr._text import Listing, closest, count, json_in, middle, money, tokens

PROSE = "The model was fitted to the data of all patients, and the residuals were checked by eye afterwards. "
CODE = "for name, group in df.groupby('site'):\n    out[name] = group['age'].mean() + offsets.get(name, 0)\n"
CSV = "12.5,0.33,1987,4.021,77\n13.1,0.35,1988,4.100,79\n"


@pytest.mark.parametrize(("text", "per_token"), [(PROSE, 4.36), (CODE, 3.24), (CSV, 1.57)])
def test_estimate_is_near_the_measured_ratio_of_each_kind(text, per_token):
    text = text * 50
    assert tokens(text) == pytest.approx(len(text) / per_token, rel=0.2)


def test_estimate_of_other_scripts():
    assert tokens("") == 0
    assert tokens("数据分析" * 100) == pytest.approx(339, abs=2)
    assert tokens("é" * 100) == 35
    assert tokens("\ud800") == 1


def test_middle_keeps_a_short_text():
    assert middle("abc", 10) == ("abc", False)
    assert middle("", 0) == ("", False)


def test_middle_keeps_start_and_end_on_whole_lines():
    text = "".join(f"line number {i}\n" for i in range(5000))
    short, cut = middle(text, 1000)
    assert cut
    first, _, last = short.partition("[... ")
    assert first.startswith("line number 0\n") and first.endswith("\n")
    left_out, _, last = last.partition(" lines omitted ...]\n")
    assert last.startswith("line number ") and last.endswith("line number 4999\n")
    assert first.count("\n") + int(left_out.replace(",", "")) + last.count("\n") == 5000
    assert tokens(first) <= 400 and tokens(first) > 300
    assert tokens(last) <= 600 and tokens(last) > 450


def test_middle_of_one_long_line_and_tiny_budgets():
    short, cut = middle("x" * 1_000_000, 100)
    assert cut and "characters omitted" in short and tokens(short) < 130
    for budget in range(4):
        short, cut = middle("word 12;\n" * 100, budget)
        assert cut and "omitted" in short and len(short) < 80


def test_middle_head_share():
    text = "".join(f"{i}\n" for i in range(10000))
    assert middle(text, 200, head=0)[0].startswith("[... ")
    assert middle(text, 200, head=1)[0].endswith("omitted ...]\n")


@pytest.mark.parametrize(
    ("n", "shown"),
    [
        (None, "unknown"),
        (0, "0"),
        (950, "950"),
        (1000, "1k"),
        (1234, "1.2k"),
        (999_949, "999.9k"),
        (999_950, "1M"),
        (3_400_000, "3.4M"),
    ],
)
def test_count(n, shown):
    assert count(n) == shown


@pytest.mark.parametrize(
    ("x", "shown"),
    [
        (None, "unknown"),
        (0, "$0.00"),
        (0.00001, "<$0.0001"),
        (0.0123, "$0.0123"),
        (1.5, "$1.50"),
        (1234.5, "$1,234.50"),
    ],
)
def test_money(x, shown):
    assert money(x) == shown


@pytest.mark.parametrize(
    ("word", "options", "found"),
    [
        ("raed", ["edit", "read"], "read"),
        ("modle", ["mode", "model"], "model"),
        ("model", ["mode", "model"], "model"),
        ("bugdet", ["budget"], "budget"),
        ("df", ["ns", "run"], None),
        ("x", ["ns"], None),
        ("date", ["name", "tools"], None),
        ("anything", [], None),
        ("", ["ns"], None),
    ],
)
def test_closest(word, options, found):
    assert closest(word, options) == found


def test_json_in_finds_the_object_between_other_words():
    assert json_in('Here it is:\n```json\n{"a": {"b": 1}}\n```\nDone.') == {"a": {"b": 1}}
    for text in ("", "no object", "} {", "{not json}", "{ unfinished"):
        with pytest.raises(ValueError):
            json_in(text)


def test_a_listing_prints_as_a_table_without_control_codes():
    rows = Listing([{"name": "a", "on": True, "note": None}, {"name": "long", "on": False, "note": "x\x1b[31m\ny"}])
    assert repr(rows) == "name  on   note\na     yes\nlong  no   x [31m y"
    rows.footer = "and 3 more"
    assert repr(rows).endswith("\nand 3 more") and repr(Listing()) == "(none)" and rows[0]["on"] is True
    assert len(repr(Listing([{"text": "x" * 500}])).split("\n")[1]) == 95


def test_the_rows_of_a_listing_fit_and_the_items_stay_whole():
    row = {
        "id": "sd9aa4506a7",
        "file": "/home/ada/growth/.pyptr/sessions/20261231T203044_sd9aa4506a7.jsonl",
        "created": "2026-12-31T20:30:44.203Z",
        "updated": "2026-12-31T20:30:44Z",
        "title": "Look at the plate and tell me whether anything is odd with t",
        "turns": 1,
        "model": "anthropic/claude-opus-5-5",
        "status": "interrupted",
    }
    other = dict(reversed(row.items())) | {"title": "Go on", "updated": None}  # its keys come in another order
    rows = Listing([row, other])
    assert repr(rows).splitlines() == [
        "id           updated            title              turns  model                     status",
        "sd9aa4506a7  2026-12-31T20:30Z  Look at the plat…  1      anthropic/claude-opus-5…  interrupted",
        "sd9aa4506a7                     Go on              1      anthropic/claude-opus-5…  interrupted",
    ]
    assert rows[0] is row and row["title"].endswith(" with t") and row["updated"].endswith(":44Z")
    name, noisy = "bioinformatics-pipeline-reviewer", 0.1 + 0.2
    agent = {"name": name, "description": "word " * 40, "tools": "read, " * 20, "path": "/agents/qc.md", "cost": noisy}
    line = repr(Listing([agent])).splitlines()[1]  # the name, which a person types, is not cut
    assert len(line) == 94 and line.startswith(f"{name}  word") and line.endswith("…  0.3") and "qc.md" not in line
