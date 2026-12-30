"""The user cheat sheet (docs/cheatsheet.html), its PDF, and the sheet the agent reads (data/agent.md)."""

from __future__ import annotations

import ast
import importlib.util
import inspect
import json
import os
import re
import tomllib
from html.parser import HTMLParser
from pathlib import Path

import pytest

import pyptr
from pyptr import _app, _config, _describe, _gate, _gateway, _mcp, _providers, _registry, _setup
from pyptr._providers.fake import fake
from pyptr._text import tokens
from pyptr._tools import files, output, proc, search

ROOT = Path(__file__).parents[1]
PAGE = (ROOT / "docs/cheatsheet.html").read_text(encoding="utf-8")
AGENT = (ROOT / "src/pyptr/data/agent.md").read_text(encoding="utf-8")
CONTRACT = (ROOT / "dev/CONTRACT.md").read_text(encoding="utf-8")
PANELS = [
    ["How it works", "Set up"],
    ["Try it offline", "Ask Peter from Python", "One session, many turns"],
    ["The console"],
    ["System 1 and System 2"],
    ["Models and providers", "Permissions and trust"],
    ["Record, replay and export", "Jupyter", "Learn more"],
    ["Tools, files and apps", "Skills, plugins and MCP"],
    ["Teams, fan-outs, background", "Tailor and coach a harness"],
]
KINDS = {"shell", "person", "service", "template", "jupyter"}  # rows that cannot run offline, by reason
VOID = {"meta", "link", "br", "img", "input", "hr"}
MEMBERS = {
    *("sh", "bg", "jobs", "grep", "find", "ls", "read", "edit", "write", "describe", "out", "search", "help"),
    *("sql", "plot", "ret", "compact", "app", "mcp", "setup", "stream", "aio"),
}
BUILT = (_app, _config, _describe, _gate, _mcp, _providers, _registry, _setup)  # modules with public functions
HELPERS = {  # the peter members that are built
    **{name: getattr(proc, name) for name in ("sh", "bg", "jobs")},
    **{name: getattr(search, name) for name in ("grep", "find", "ls")},
    **{name: getattr(files, name) for name in ("read", "edit", "write")},
    "describe": _describe.describe,
    "out": output.out,
    "app": _app.app,
}


class Sheet(HTMLParser):
    """The columns with their panel titles, the code rows, the text of each `code` and all attributes."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.open: list[tuple[str, dict[str, str | None]]] = []
        self.sheets: list[int] = []
        self.columns: list[list[str]] = []
        self.rows: list[list[str | None]] = []  # [kind, code, meaning, panel]
        self.codes: list[str] = []
        self.attributes: list[tuple[str, str, str]] = []
        self.feed(html)
        self.close()
        assert not self.open, f"not closed: {self.open}"

    def handle_starttag(self, tag, attrs):
        given = dict(attrs)
        self.attributes += [(tag, name, value or "") for name, value in attrs]
        if tag not in VOID:
            self.open.append((tag, given))
        if given.get("class") == "sheet":
            self.sheets.append(0)
        if given.get("class") == "col":
            self.sheets[-1] += 1
            self.columns.append([])
        if tag == "h2":
            self.columns[-1].append("")
        if tag == "dt":
            self.rows.append([given.get("data-kind"), "", "", self.columns[-1][-1]])
        if tag == "code":
            self.codes.append("")

    def handle_startendtag(self, tag, attrs):
        self.attributes += [(tag, name, value or "") for name, value in attrs]

    def handle_endtag(self, tag):
        assert self.open.pop()[0] == tag

    def handle_data(self, data):
        tags = [tag for tag, _ in self.open]
        if "h2" in tags:
            self.columns[-1][-1] += data
        if "dt" in tags:
            self.rows[-1][1] += data
        if "dd" in tags:
            self.rows[-1][2] += data
        if "code" in tags:
            self.codes[-1] += data


SHEET = Sheet(PAGE)
CODE = [row for row in SHEET.rows if row[0] is None]


def table(id: str) -> list[list[str]]:
    """The text of each cell of a table, by row."""
    body = re.search(rf'<table id="{id}">(.*?)</table>', PAGE, re.S)[1]
    return [re.findall(r"<td>(.*?)</td>", row) for row in body.split("<tr>")[1:]]


def cheatsheet():
    """dev/cheatsheet.py as a module."""
    spec = importlib.util.spec_from_file_location("cheatsheet", ROOT / "dev/cheatsheet.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- the page


def test_two_pages_of_four_columns_with_every_panel():
    assert SHEET.sheets == [4, 4]
    assert SHEET.columns == PANELS
    assert re.search(r"<h1>Agents in your Python session with pyptr <b>:: CHEATSHEET</b></h1>", PAGE)
    assert PAGE.count("<svg") == 6  # the logo and the five diagrams


def test_every_row_has_a_meaning_and_code_python_can_parse():
    for kind, code, meaning, _ in SHEET.rows:
        assert meaning.strip(), code
        assert kind is None or kind in KINDS, code
        if kind not in ("shell", "jupyter"):
            ast.parse(code)


def test_every_name_is_the_contracts():
    public = CONTRACT.split("## 4. Public API")[1].split("## 5.")[0]
    names = set(re.findall(r"`(\w+)`", public)) | {"wait"}
    for text in (PAGE, AGENT):
        text = re.sub(r"https?://\S+|assets/\S+|data/\S+", "", text)
        for name in re.findall(r"(?<![\w./$])pyptr\.([a-z]\w+)\(", text):
            assert name in names, name
        for name in re.findall(r"(?<![\w./])peter\.([a-z]\w+)", text):
            assert name in MEMBERS, name


def test_the_options_of_calls_exist():
    options = set(inspect.signature(_gateway.Peter.__call__).parameters)
    calls = [n for _, code, *_ in CODE for n in ast.walk(ast.parse(code)) if isinstance(n, ast.Call)]
    for call in calls:
        if isinstance(call.func, ast.Name) and call.func.id in ("peter", "run", "b", "h", "s"):
            assert {k.arg for k in call.keywords} <= options, ast.unparse(call)


def test_calls_of_built_functions_fit_their_signatures():
    """The only proof of the rows with data-kind, which never run, and of the code inside the meanings."""
    helpers = {"peter": {**HELPERS, "setup": _setup.setup}}
    helpers["pyptr"] = {name: fn for home in BUILT for name, fn in vars(home).items() if inspect.isroutine(fn)}
    seen = set()
    code = [code for kind, code, *_ in SHEET.rows if kind not in ("shell", "jupyter")]
    code += [text for text in SHEET.codes if re.match(r"(peter|pyptr)\.\w+\(.+\)$", text)]
    code += re.findall(r"```python\n(.*?)```", AGENT, re.S) + re.findall(r"`(peter\.\w+\(.*?\))`", AGENT)
    for call in (n for text in code for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Call)):
        owner, _, name = ast.unparse(call.func).partition(".")
        if fn := helpers.get(owner, {}).get(name):
            inspect.signature(fn).bind(*call.args, **{k.arg: k.value for k in call.keywords})
            seen.add(f"{owner}.{name}")
    assert {"pyptr.setup", "pyptr.mcp_add", "pyptr.mcp", "pyptr.artifacts", "pyptr.config", "peter.setup"} <= seen


def test_the_page_asks_for_nothing_outside():
    for tag, name, value in SHEET.attributes:
        if name in ("src", "srcset", "poster", "data") or (tag == "link" and name == "href"):
            assert not re.match(r"(https?:)?//", value), value
        assert name != "style" or "url(" not in value
    assert "@import" not in PAGE
    assert not re.search(r"\b(fetch|XMLHttpRequest|import)\(|<iframe", PAGE)
    assert all(url in ("url(#arrow)",) for url in re.findall(r"url\([^)]*\)", PAGE))


def test_colours_are_the_palette():
    greys = {"#ffffff", "#4a4e55", "#d8d4ca", "#26292e", "#a8a59d", "#3b3e44"}  # brief 16 B5: paper, muted, rules
    rule = next(line for line in CONTRACT.splitlines() if line.startswith("| R21 "))
    assert set(re.findall(r"#[0-9a-f]{6}\b", PAGE)) <= greys | set(re.findall(r"#[0-9a-f]{6}\b", rule))
    assert "gradient" not in PAGE


def test_the_logo_is_the_shipped_one():
    logo = (ROOT / "docs/assets/logo.svg").read_text()
    inline = re.search(r'<svg class="logo".*?</svg>', PAGE, re.S)[0]
    for shape in re.findall(r'points="[^"]+"|x="\d+" y="\d+" width="\d+" height="\d+"|stroke-width="\d+"', logo):
        assert shape in inline


def test_routes_modes_and_aliases_are_the_codes():
    for ref, need in table("routes"):
        rec = _providers.record(re.sub(r"</?code>|/…", "", ref))
        assert set(re.findall(r"\b[A-Z]+_\w*KEY\b", need)) <= set(rec.env)
        assert "Local" not in need or rec.local
    for name in ("lmstudio", "llamacpp", "vllm"):
        assert _providers.record(name).local
    assert [re.sub("</?code>", "", mode) for mode, _ in table("modes")] == list(_gate.MODES)
    aliases = re.search(r"Aliases:(.*?)</figcaption>", PAGE)[1]
    for alias in re.findall(r'"(\w+)"', aliases):
        assert _providers._find(alias), alias


def test_the_footers_hold_the_version():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert re.findall(r'data-fill="version">([^<]*)', PAGE) == [version] * 2, "run: python dev/cheatsheet.py pdf"
    assert len(re.findall(r'data-fill="month">\d{4}-\d\d<', PAGE)) == 2
    filled = cheatsheet().fill(PAGE, "2031-07")
    assert filled.count("2031-07") == 2 and version in filled


def test_slash_commands_are_the_consoles():
    source = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "src/pyptr/_console").glob("*.py"))
    commands = {m[1] for code in SHEET.codes if (m := re.match(r"/([a-z]+)", code))}
    assert {c for c in commands if not re.search(rf"\b{c}\b", source)} == set()


# ---------------------------------------------------------------- the rows run


def answer(request):
    """The scripted chat model: hands over an object for each prompt, then answers."""
    if request.schema:
        return json.dumps({"answers": {"answer": 0.9}})
    if request.messages[-1].role == "tool":
        return "Done."
    return {"name": "python", "args": {"code": "peter.ret(3)"}}


def test_every_row_runs_offline(monkeypatch):
    for module in ("pandas", "duckdb"):
        pytest.importorskip(module)
    monkeypatch.setattr(_providers, "registered", {})  # the rows change settings and rules and add a tool
    monkeypatch.setattr(_config, "_session", {})
    monkeypatch.setattr(_registry, "tables", {kind: dict(table) for kind, table in _registry.tables.items()})
    chance = lambda state, question: [0.1, 0.2, 0.7] if question.get("criteria") else 0.9  # noqa: E731
    for name in ("anthropic", "openai"):
        _providers.register(name, lambda name=name: fake(answer, name=name))
    _providers.register("typesafe", lambda: fake(chance, name="typesafe", kind="decision"))
    for name in ("anthropic", "openai", "typesafe"):
        _config.set_consent(name)
    pyptr.config(system1="jev")  # what pyptr.setup("jev") stores

    ns: dict = {"__name__": "__main__"}
    for _, code, _, panel in sorted(CODE, key=lambda row: row[3] != "Try it offline"):
        try:
            exec(compile(code, "<row>", "exec"), ns)
        except Exception as error:
            pytest.fail(f"{panel}: {code}\n{type(error).__name__}: {error}")
    assert ns["r"] < -0.9 and ns["s"].text == "Heavier cars use more fuel."
    assert ns["b"].value == 3 and ns["rct"] == [1, 1] and len(ns["cars"][ns["heavy"]]) == 3
    assert ns["run"].value is None  # `run.rewind(-1)` took it along
    assert set(ns["team"].members) == {"stats", "code"}
    assert "corr" in Path("corr.py").read_text()
    assert Path("notes.md").read_text() == "n = 20\n"


def test_the_switch_of_the_sheet_stores_what_the_site_expects():
    palettes = tomllib.loads((ROOT / "zensical.toml").read_text())["project"]["theme"]["palette"]
    media = [palette["media"] for palette in palettes]
    # The first one follows the system, for a reader who has not chosen.
    assert media == [f"(prefers-color-scheme{scheme})" for scheme in ("", ": light", ": dark")]
    assert [palette["scheme"] for palette in palettes[1:]] == ["default", "slate"]
    assert "index: 1 + dark," in PAGE and 'color.media !== "(prefers-color-scheme)"' in PAGE


# ---------------------------------------------------------------- the PDF


def test_the_pdf_of_the_site_has_two_pages():
    sheet = cheatsheet()
    assert sheet.pages(sheet.PDF) == 2


def test_the_pdf_of_the_site_is_printed_from_the_page_as_it_is():
    sheet = cheatsheet()
    assert sheet.PDF.read_bytes().endswith(sheet.mark(PAGE)), "the page has changed: python dev/cheatsheet.py pdf"


def test_the_printed_sheet_fits(tmp_path):
    sheet = cheatsheet()
    chrome = sheet.find_chrome()
    if chrome is None:
        (pytest.fail if os.environ.get("CI") else pytest.skip)("there is no Chrome here")
    sheet.print_pdf(chrome, tmp_path / "sheet.pdf")
    assert (tmp_path / "sheet.pdf").read_bytes().endswith(sheet.mark(PAGE))
    assert sheet.problems(chrome, PAGE, tmp_path / "sheet.pdf") == []
    linux = re.sub(r"--sans: [^;]+", "--sans: Arial", re.sub(r"--mono: [^;]+", '--mono: "Courier New"', PAGE))
    assert sheet.problems(chrome, linux, tmp_path / "sheet.pdf") == []  # the widths of the Liberation fonts

    longer = PAGE.replace("<h2>Jupyter</h2>", "<h2>Jupyter</h2>" + "<p>One line more.</p>" * 9)
    wider = longer.replace("pip install pyptr<", f"pip install {'pyptr' * 12}<")
    wrong = sheet.problems(chrome, wider, tmp_path / "missing.pdf")
    assert [re.sub(r"\d+", "N", line) for line in wrong] == [
        "missing.pdf has N pages, not N",
        'the column "How it works" needs N px of width and has N',
        'the column "Record, replay and export" needs N px of height and has N',
    ]


def test_a_failed_print_keeps_the_pdf(monkeypatch, tmp_path):
    sheet = cheatsheet()
    monkeypatch.setattr(sheet, "run_chrome", lambda *args: "")
    pdf = tmp_path / "sheet.pdf"
    pdf.write_bytes(b"old")
    with pytest.raises(SystemExit, match="did not print"):
        sheet.print_pdf("chrome", pdf)
    assert pdf.read_bytes() == b"old"


def test_without_chrome_the_script_says_so(monkeypatch, capsys):
    sheet = cheatsheet()
    monkeypatch.setattr(sheet, "find_chrome", lambda: None)
    assert sheet.main(["pdf"]) == 0 and sheet.main(["check"]) == 0
    assert capsys.readouterr().out.count("skipped") == 2
    assert sheet.main([]) == 2


# ---------------------------------------------------------------- the agent's sheet


def test_the_agent_sheet_fits_its_budget_and_parses():
    assert tokens(AGENT) <= 800
    said = re.search(r"about (\d+) tokens", (ROOT / "docs/agent-sheet.md").read_text())
    assert said and round(tokens(AGENT), -2) == int(said[1])
    blocks = re.findall(r"```python\n(.*?)```", AGENT, re.S)
    assert len(blocks) == 2
    for block in blocks:
        ast.parse(block)
    assert "ever ask for or print a key" in AGENT
    assert "pyptr.setup" not in AGENT  # only peter.setup asks through the front end of the run
    assert "import pyptr\n" in blocks[1]  # only `peter` is put into the user's namespace


def test_the_agent_sheet_gives_the_real_signatures():
    helpers = ast.parse(re.search(r"```python\n(.*?)```", AGENT, re.S)[1]).body
    calls = {node.value.func.attr: node.value for node in helpers}
    assert set(HELPERS) <= set(calls)
    for name, fn in HELPERS.items():
        params = inspect.signature(fn).parameters
        given = [arg.id for arg in calls[name].args]
        assert given == list(params)[: len(given)], name
        for option in calls[name].keywords:
            assert ast.literal_eval(option.value) == params[option.arg].default, f"{name}: {option.arg}"
        required = [p.name for p in params.values() if p.default is p.empty]
        assert set(required) <= set(given), name
