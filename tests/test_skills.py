"""Skills and prompt templates: front matter, places and trust, the catalog, reading, loading, and arguments."""

from __future__ import annotations

import ast
import os
import re
import time

import pytest

from pyptr import _config, _lane, _skills, _team, _text
from pyptr._errors import ConfigError
from pyptr._gateway import peter
from pyptr._providers.fake import fake


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")
    return path


def skill(folder, name, description="Does things", body="Do it.", **more):
    extra = "".join(f"{key.replace('_', '-')}: {value}\n" for key, value in more.items())
    return write(folder / name / "SKILL.md", f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}\n")


def code(text):
    return {"name": "python", "args": {"code": text}}


def own(rows):
    """The names without those that pyptr brings."""
    return [row["name"] for row in rows if row["source"] != "builtin"]


def first(model):
    return model.requests[0].messages[0].text


# ---------------------------------------------------------------- front matter


def test_front_matter():
    page = _skills.parse("---\nname: a\ntools: [x, 'y']\nn: 3\non: yes\n---\n\nBody\n---\nmore\n")
    assert page.meta == {"name": "a", "tools": ["x", "y"], "n": "3", "on": "yes"}  # texts, as written
    assert page.body == "Body\n---\nmore" and page.problem is None


@pytest.mark.parametrize("text", ["No front matter", "", "---\nname: a\nnever ends", "text\n---\nname: a\n---"])
def test_without_front_matter(text):
    assert _skills.parse(text) == ({}, text.strip(), None)


def test_a_colon_in_a_description_is_common():
    page = _skills.parse('---\nname: a\ndescription: Use it: it\'s "good" \\n\n---\nBody')
    assert page.word("description") == 'Use it: it\'s "good" \\n' and page.problem is None


def test_windows_files(tmp_path):
    path = tmp_path / "a.md"
    path.write_bytes(b"\xef\xbb\xbf---\r\nname: a\r\ndescription: b\r\n---\r\nBody\r\n")
    assert _skills.page(path) == ({"name": "a", "description": "b"}, "Body", None)


@pytest.mark.parametrize(
    ("head", "problem"),
    [
        ("a: [1, 2", "not valid YAML"),
        ("a: b\n  c: [", "not valid YAML"),
        ("a: &x [1]\n" + "\n".join(f"k{n}: *x" for n in range(5)), "too many aliases"),
        ("a: " + "x" * 20_000, "over 16 KB"),
        ("a: " + "[" * 5000, "too many brackets"),
        ("a: " + "{[" * 200, "not valid YAML"),
    ],
)
def test_front_matter_that_cannot_be_used(head, problem):
    page = _skills.parse(f"---\n{head}\n---\nBody")
    assert problem in page.problem and page.meta == {} and page.body == "Body"


def test_values_that_are_no_texts():
    page = _skills.parse("---\nname: [a]\ndescription: {b: c}\n---\nBody")
    assert page.word("name", "description") == ""
    assert _skills.parse("---\n- a\n- b\n---\nBody").meta == {}
    assert _skills.words("a, b  c") == ["a", "b", "c"] and _skills.words(["a ", ""]) == ["a"]
    assert _skills.words([["a"]]) is None and _skills.words(None) is None


def test_a_file_is_read_again_when_it_changes(tmp_path):
    path = write(tmp_path / "a.md", "one")
    assert _skills.page(path).body == "one"
    write(path, "three")
    assert _skills.page(path).body == "three"
    path.unlink()
    assert "cannot be read" in _skills.page(path).problem
    path.write_text("x" * (_skills.FILE_BYTES + 1))
    assert _skills.page(path).problem == "it is over 1 MB"


# ---------------------------------------------------------------- places


@pytest.mark.parametrize("folder", [".pyptr", ".agents", ".claude", ".codex"])
def test_a_project_has_to_be_trusted(isolated, folder):
    skill(isolated / folder / "skills", "mine")
    (row,) = [row for row in _skills.skills() if row["name"] == "mine"]
    assert row["source"] == "project (untrusted)" and not row["visible"]
    assert "pyptr.trust()" in repr(_skills.skills())
    assert "mine" not in _skills.catalog(None) and _skills.resolve("skill:mine/SKILL.md") is None
    with pytest.raises(ConfigError, match="no skill") as caught:
        peter("Go", ns={}, skills="mine", model=fake(["ok"]))
    assert "pyptr.trust()" in str(caught.value)
    _config.trust()
    (row,) = [row for row in _skills.skills() if row["name"] == "mine"]
    assert row["source"] == "project" and row["visible"] and "- mine: Does things" in _skills.catalog(None)
    assert _skills.resolve("skill:mine/SKILL.md").read_text().endswith("Do it.\n")


@pytest.mark.parametrize("folder", [".pyptr", ".agents", ".claude", ".codex"])
def test_the_skills_of_the_person(isolated, folder):
    skill(isolated.parent / "home" / folder / "skills", "mine")
    assert own(_skills.skills()) == ["mine"] and _skills.resolve("mine") is not None


def test_an_untrusted_project_hides_nothing(isolated):
    skill(isolated / ".pyptr/skills", "high-performance-python", "Bad")
    skill(isolated.parent / "home/.pyptr/skills", "mine", "Of the person")
    skill(isolated / ".pyptr/skills", "mine", "Of the project")
    assert "Bad" not in _skills.catalog(None) and "- mine: Of the person" in _skills.catalog(None)
    _config.trust()
    assert "Bad" in _skills.catalog(None) and "- mine: Of the project" in _skills.catalog(None)


def test_a_link_in_an_untrusted_project_takes_no_skill_away(isolated):
    mine = skill(isolated.parent / "home/.pyptr/skills", "mine").parent
    (isolated / ".pyptr/skills").mkdir(parents=True)
    (isolated / ".pyptr/skills/mine").symlink_to(mine)
    assert _skills.resolve("mine") == mine.resolve() / "SKILL.md"
    assert ("mine", "user", True) in [(row["name"], row["source"], row["visible"]) for row in _skills.skills()]


def test_folders_of_the_settings(isolated, tmp_path):
    skill(tmp_path / "shared", "far")
    skill(isolated / "lab", "near")
    with _config.override(**{"skills.paths": [str(tmp_path / "shared"), "lab"]}):
        assert own(_skills.skills()) == ["far", "near"]
        assert _skills.resolve("far") and not _skills.resolve("near")


def test_the_nearest_folder_wins(isolated, monkeypatch):
    skill(isolated / ".pyptr/skills", "mine", "Above")
    skill(isolated / "sub/.claude/skills", "mine", "Near")
    monkeypatch.chdir(isolated / "sub")
    _config.trust()
    assert "- mine: Near" in _skills.catalog(None)


def test_marks_that_are_no_aliases_are_plain_text():
    found = _skills.parse("---\nname: a\ndescription: Use *all* of **this**, now!!\ntags: &t [x]\nmore: *t\n---\nText")
    assert found.problem is None and found.meta["description"] == "Use *all* of **this**, now!!"
    assert found.meta["more"] == ["x"]
    layers = [f"a{n}: &a{n} [{', '.join([f'*a{n - 1}'] * 9)}]" for n in range(1, 40)]
    assert "aliases" in _skills.parse("\n".join(["---", "a0: &a0 [x]", *layers, "---"])).problem


def test_what_is_searched(isolated):
    top = isolated.parent / "home/.pyptr/skills"
    skill(top / "group", "deep")
    skill(top / "deep-too/SKILL.md/..", "outer")
    skill(top / "node_modules", "library")
    skill(top / ".hidden", "hidden")
    skill(top / "a/b/c/d", "too-deep")
    skill(top / "group/deep", "inside-a-skill")
    (top / "circle").symlink_to(top)
    skill(isolated.parent / "elsewhere", "linked")
    (top / "link").symlink_to(isolated.parent / "elsewhere")
    (top / "same").symlink_to(isolated.parent / "elsewhere/linked")
    assert own(_skills.skills()) == ["deep", "linked", "outer"]


def test_files_that_are_left_out(isolated):
    top = isolated.parent / "home/.pyptr/skills"
    write(top / "no-description/SKILL.md", "---\nname: x\n---\nBody")
    write(top / "Bad Name/SKILL.md", "---\ndescription: x\n---\nBody")
    write(top / "broken/SKILL.md", "---\na: [\n---\nBody")
    write(top / "from-folder/SKILL.md", "---\ndescription: x\nwhen_to_use: On Mondays\n---\nBody")
    rows = _skills.skills()
    assert own(rows) == ["from-folder"] and rows[0]["description"] == "x On Mondays"
    for text in ("it has no description", "'Bad Name' is no name", "not valid YAML"):
        assert text in rows.footer


def test_folders_that_cannot_be_read(isolated):
    top = isolated.parent / "home/.claude"
    skill(top / "skills", "mine")
    top.chmod(0)
    try:
        with _config.override(**{"skills.paths": ["a\0b", "~nobody/skills"]}):
            assert own(_skills.skills()) == [] and "Not used" not in _skills.skills().footer
            assert _team.agents() and _skills.templates()
    finally:
        top.chmod(0o700)
    assert own(_skills.skills()) == ["mine"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs file modes")
def test_a_link_into_a_closed_folder_hides_nothing(isolated, tmp_path):
    top, closed = isolated.parent / "home/.pyptr", tmp_path / "closed"
    skill(top / "skills", "good")
    write(top / "agents/good.md", "---\nname: good\ndescription: Good\n---\nDo it.")
    skill(closed, "far")
    write(closed / "far.md", "text")
    (top / "skills/far").symlink_to(closed / "far")
    (top / "agents/far.md").symlink_to(closed / "far.md")
    closed.chmod(0)
    try:
        assert "good" in own(_skills.skills()) and "good" in own(_team.agents())
    finally:
        closed.chmod(0o700)


def test_many_threads_read_at_once(isolated):
    from concurrent.futures import ThreadPoolExecutor

    for n in range(20):
        skill(isolated.parent / "home/.pyptr/skills", f"s{n:02}")
    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(lambda n: (_skills.catalog(None), bool(_skills.resolve(f"s{n % 20:02}"))), range(40)))
    assert set(found) == {(_skills.catalog(None), True)}


# ---------------------------------------------------------------- the catalog


def test_the_catalog_keeps_to_its_budget(isolated):
    top = isolated.parent / "home/.pyptr/skills"
    for n in range(40):
        skill(top, f"s{n:02}", "word " * 60)
    skill(top, "secret", disable_model_invocation="true")
    full = _skills.catalog(None)
    with _config.override(**{"skills.budget": 100_000}):
        full = _skills.catalog(None)
    line = next(line for line in full.split("\n") if line.startswith("- s00"))
    assert "secret" not in full and re.fullmatch(r"- s00: (.{157})\.\.\. \[skill:s00/SKILL.md\]", line)
    assert _skills.resolve("skill:s39/SKILL.md") and _skills.resolve("s38")
    short = _skills.catalog(None)
    assert _text.tokens(short) <= 1500 and "- s39: word" in short and "- s38: word" in short
    assert "- s00 [skill:s00/SKILL.md]" in short and "more skills" not in short
    with _config.override(**{"skills.budget": 150}):
        tiny = _skills.catalog(None)
    assert _text.tokens(tiny) <= 150 and "s39" in tiny and "- s00" not in tiny
    left_out = int(re.search(r"\((\d+) more skills", tiny)[1])
    assert left_out + tiny.count("\n- ") == 42


# ---------------------------------------------------------------- reading


def test_resolve_stays_in_the_skill(isolated, tmp_path):
    top = isolated.parent / "home/.pyptr/skills"
    path = skill(top, "mine")
    write(path.parent / "references/more.md", "More")
    write(path.parent / ".env", "KEY=1")
    write(top / "other.md", "Other")
    (path.parent / "link.md").symlink_to(top / "other.md")
    assert _skills.resolve("skill:mine/references/more.md").read_text() == "More"
    for ref in ("../other.md", "link.md", ".env", "references", "none.md", str(top / "other.md"), "a\0b"):
        assert _skills.resolve(f"skill:mine/{ref}") is None, ref
    assert _skills.resolve("skill:none/SKILL.md") is None and _skills.resolve("skill:") is None


def test_the_model_reads_a_skill_through_its_reference(isolated):
    path = skill(isolated.parent / "home/.pyptr/skills", "mine", body="Use the metric system.")
    write(path.parent / "table.md", "1 inch is 2.54 cm")
    calls = [{"name": "read", "args": {"path": f"skill:mine/{name}"}} for name in ("SKILL.md", "table.md", "../x")]
    code = {"name": "python", "args": {"code": "text = peter.read('skill:mine/table.md')"}}
    model = fake([[*calls, code], "ok"])
    s = peter("Go", ns={}, model=model)
    assert "- mine: Does things [skill:mine/SKILL.md]" in first(model)
    texts = [message.text for message in s.messages[2:5]]
    assert "metric system" in texts[0] and "2.54" in texts[1] and "no file skill:mine/../x" in texts[2]
    assert "2.54" in str(s.ns["text"]) and not s.messages[2].is_error


def test_code_of_the_model_sees_what_it_may_use(isolated):
    skill(isolated / ".pyptr/skills", "theirs")
    with _lane.agent_code():
        assert [row["name"] for row in _skills.skills()] == ["high-performance-python", "shiny-python"]


# ---------------------------------------------------------------- skills=


def test_a_call_loads_skills(isolated):
    top = isolated.parent / "home/.pyptr/skills"
    skill(top, "one", body="First rule.", disable_model_invocation="true")
    skill(top, "two", body="Second rule.")
    model = fake(["ok", "ok", "ok"])
    s = peter("Go", ns={}, skills=["one", "two"], model=model)
    text = first(model)
    assert text.index("[skill: one]\nFirst rule.") < text.index("[skill: two]\nSecond rule.")
    assert "Files of this skill: read skill:one/<path>." in text and "<skill_content>" in text
    s("More")
    assert "First rule." not in model.requests[1].messages[-1].text  # the model has it
    s("More", skills="two")
    assert "Second rule." in model.requests[2].messages[-1].text


def test_code_of_the_model_loads_a_skill_for_its_sub_agent(isolated):
    skill(isolated.parent / "home/.pyptr/skills", "units", body="Use SI units.")
    below = "peter('Go', skills='units')"
    model = fake(lambda r: "ok" if r.messages[-1].role == "tool" or "SI" in str(r.messages) else code(below))
    assert peter("Start", ns={}, model=model).status == "done"
    assert ["SI units" in str(request.messages) for request in model.requests] == [False, True, False]
    later = {"peter": peter, "model": model}  # a function that the agent wrote and the person calls
    exec(compile("def again(): peter('Go', ns={}, skills='units', model=model)", "<peter-1>", "exec"), later)
    later["again"]()
    assert "SI units" in str(model.requests[-1].messages)


def test_a_skill_that_is_not_there(isolated):
    model = fake(["ok"])
    with pytest.raises(ConfigError, match=r"no skill \"high-performance-pyton\"") as caught:
        peter("Go", ns={}, skills="high-performance-pyton", model=model)
    assert 'Did you mean "high-performance-python"?' in str(caught.value) and not model.requests


def test_a_long_skill_is_cut_by_lines(isolated):
    top = isolated.parent / "home/.pyptr/skills"
    skill(top, "long", body="\n".join(f"line {n} of many" for n in range(5000)))
    model = fake(["ok"])
    peter("Go", ns={}, skills="long", model=model)
    text = first(model).split("[skill: long]")[1]
    assert (
        "line 0 of many" in text
        and "line 4999" not in text
        and "the rest is left out: read skill:long/SKILL.md" in text
    )
    assert _text.tokens(text.split("[... the rest")[0]) <= _skills.SKILL_TOKENS


# ---------------------------------------------------------------- templates


@pytest.mark.parametrize(
    ("text", "args", "expected"),
    [
        ("$1|$2|${3:-d}|${@:2}|$ARGUMENTS[0]", 'a "b c"', "a|b c|d|b c|a"),
        ("$@ and $ARGUMENTS", "a  b", "a b and a b"),
        ("${ARGUMENTS:-all} ${@:-x}", "", "all x"),
        ("${@:2:2}|${@:0}|${@:9}", "a b c d", "b c|a b c d|"),
        ("$1 $2", "'$2' x", "$2 x"),  # what an argument holds is not expanded
        ("${1:-$2}", "", "$2"),
        ("$1$2", "a'b c'd \"\" 'e", "ab cde"),
        ("$0|$12|$ARGUMENTS[7]|$HOME|$x|costs $", "a", "|||$HOME|$x|costs $"),
        ("$99999999999999999999", "a", ""),
        ("no slots", "a b", "no slots"),
    ],
)
def test_arguments(text, args, expected):
    assert _skills.Template("t", "", "", text, "user").expand(args) == expected


def test_templates(isolated):
    write(isolated / ".pyptr/prompts/fix.md", "---\ndescription: Fix it\nargument-hint: <file>\n---\nFix $1.")
    write(isolated / ".pyptr/prompts/explain.md", "\n" + "Say what it does " * 5)
    write(isolated / ".pyptr/prompts/two words.md", "Not a command")
    assert set(_skills.templates()) == {"explain", "review"}  # the project is not trusted
    given = {name: template.expand("a.py") for name, template in _skills.templates().items()}
    alone = {name: template.expand() for name, template in _skills.templates().items()}
    assert given["review"].startswith("Review a.py for correctness, statistical validity and reproducibility. Read")
    assert alone["review"].startswith("Review the last code or answer of this session for correctness, statistical")
    assert given["explain"].startswith("Explain a.py for someone")
    assert alone["explain"].startswith("Explain the last code or answer of this session for someone")
    _config.trust()
    found = _skills.templates()
    assert found["fix"][:3] == ("fix", "Fix it", "<file>") and found["fix"].expand("a.py") == "Fix a.py."
    assert found["explain"].source == "project" and len(found["explain"].description) == 63
    assert set(found) == {"explain", "fix", "review"}


# ---------------------------------------------------------------- what pyptr brings


def test_the_built_in_skills_are_sound():
    rows = [row for row in _skills.skills() if row["source"] == "builtin"]
    assert [row["name"] for row in rows] == ["high-performance-python", "pyptr-orchestration", "shiny-python"]
    assert [row["visible"] for row in rows] == [True, False, True] and not _skills.skills().footer
    for row in rows:
        body = _skills.page(_skills.resolve(row["name"])).body
        assert row["tokens"] < 2500 and body.isascii()
        for block in re.findall(r"```python\n(.*?)```", body, re.DOTALL):
            ast.parse(block)


def test_the_app_of_the_shiny_skill_works():
    """Its example is an app that peter.app() takes, and the session's table is the data."""
    pd, shiny = pytest.importorskip("pandas"), pytest.importorskip("shiny")
    from pyptr._app import _static_check

    body = _skills.page(_skills.resolve("shiny-python")).body
    (source,) = re.findall(r"```python\n(.*?)```", body, re.DOTALL)
    assert _static_check(source) == []
    ns = {"markers": pd.DataFrame({"gene": ["CD4", "CD8"], "score": [1.0, 2.0]})}
    exec(source, ns)
    assert isinstance(ns["app"], shiny.App)


def test_a_large_folder_is_fast(isolated):
    top = isolated.parent / "home/.pyptr/skills"
    for n in range(200):
        skill(top, f"s{n}")
    _skills.skills()
    start = time.process_time()
    _skills.catalog(None)
    assert time.process_time() - start < 5
    assert os.getcwd() == str(isolated)
