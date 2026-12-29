"""The documentation: it builds, its links resolve, its examples run and it names what the code has."""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import json
import re
import shutil
import tomllib
from collections import Counter
from pathlib import Path
from textwrap import dedent
from urllib.parse import unquote, urljoin, urlsplit

import pytest
import yaml

import pyptr
from pyptr import _config

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
PAGES = [ROOT / "README.md", *sorted(DOCS.rglob("*.md"))]
NAV = tomllib.loads((ROOT / "zensical.toml").read_text())["project"]["nav"]
FENCE = re.compile(r"^ *(?P<marks>`{3,}) *(?P<lang>\S*)(?P<info>[^\n]*)\n(?P<body>.*?)^ *(?P=marks) *$", re.M | re.S)

spec = importlib.util.spec_from_file_location("docs_script", ROOT / "dev/docs.py")
assert spec and spec.loader
docs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(docs)
PROJECT = docs.project()
HOME = PROJECT["urls"]["Homepage"]


def nav_files() -> list[str]:
    values = [value for entry in NAV for value in entry.values()]
    return [path for value in values for path in ([value] if isinstance(value, str) else value)]


def first(pattern: str, text: str) -> str:
    """The first group of the first match."""
    match = re.search(pattern, text, re.M)
    assert match, pattern
    return match[1]


def front_matter(path: Path) -> dict:
    return yaml.safe_load(path.read_text().split("---\n")[1])


# ---------------------------------------------------------------- sources


def test_every_page_is_in_the_navigation_once():
    pages = [str(path.relative_to(DOCS)) for path in DOCS.rglob("*.md") if "assets" not in path.parts]
    assert sorted(path for path in nav_files() if path.endswith(".md")) == sorted(pages)


def test_every_navigation_entry_has_a_file():
    assert not [path for path in nav_files() if not (DOCS / path).is_file()]


@pytest.mark.parametrize("path", [p for p in nav_files() if p.endswith(".md")])
def test_page_has_title_description_and_matching_heading(path):
    meta = front_matter(DOCS / path)
    assert meta["title"] and 10 < len(meta["description"]) < 200
    if path != "index.md":
        assert f"\n# {meta['title']}\n" in (DOCS / path).read_text()


def public_names() -> set[str]:
    """pyptr.__all__; until it exists, the table of contract section 4 and the classes of the two contract modules."""
    if exported := getattr(pyptr, "__all__", None):
        return {name for name in exported if not name.startswith("_")}
    table = (ROOT / "dev/CONTRACT.md").read_text().split("\n## 4. Public API\n")[1].split("\n## 5.")[0]
    names = {name for name in re.findall(r"`(\w+)`", table) if name != "pyptr"}
    for module in ("_types", "_errors"):
        names |= {
            node.name
            for node in ast.parse((ROOT / f"src/pyptr/{module}.py").read_text()).body
            if isinstance(node, ast.ClassDef)
        }
    return names


def test_every_public_name_is_in_exactly_one_reference_group():
    listed = Counter(
        name
        for path in (DOCS / "reference").glob("*.md")
        for name in re.findall(r"^- `(.+?)`: ", path.read_text(), re.M)
    )
    assert [name for name, times in listed.items() if times > 1] == []
    names = {name for name in listed if re.fullmatch(r"\w+", name)} - {"pyptr"}
    assert names == public_names()


def test_pages_use_only_public_names():
    listed = "\n".join(path.read_text() for path in (DOCS / "reference").glob("*.md"))
    for path in PAGES:
        text = path.read_text()
        assert set(re.findall(r"(?<![\w./-])pyptr\.(\w+)", text)) - {"brxt"} <= public_names(), path
        for name in re.findall(r"(?<![\w./-])peter\.(\w+)", text):
            assert f"- `peter.{name}`: " in listed, path


def test_voice():
    for path in PAGES:
        assert not re.search("<details|shields\\.io|[\u2600-\u27bf\U0001f000-\U0001ffff]", path.read_text()), path


def test_versions_and_default_mode_come_from_the_code():
    version = PROJECT["version"]
    assert pyptr.__version__ == version
    citation = yaml.safe_load((ROOT / "CITATION.cff").read_text())
    assert (citation["version"], citation["license"]) == (version, PROJECT["license"])
    assert (citation["url"], citation["repository-code"]) == (HOME, PROJECT["urls"]["Repository"])
    assert citation["keywords"] == PROJECT["keywords"]
    (author,), (person,) = PROJECT["authors"], citation["authors"]
    assert author == {"name": f"{person['given-names']} {person['family-names']}", "email": person["email"]}
    assert first(r"^## (\S+)$", (DOCS / "changelog.md").read_text()) == version
    text = "\n".join(path.read_text() for path in PAGES)
    assert set(re.findall(r"pyptr[ =@v]+(\d+\.\d+\.\d+)", text)) <= {version}
    modes = re.findall(r"default `(\w+)` mode|default mode is `(\w+)`", text)
    assert {a or b for a, b in modes} == {_config.DEFAULTS["mode"]}
    minimum = PROJECT["requires-python"].removeprefix(">=")
    assert f"Python {minimum} or later" in (ROOT / "README.md").read_text()


# ---------------------------------------------------------------- examples


def test_every_fence_names_a_known_language():
    """`py` or `python3` would be an example that never runs."""
    known = {"python", "ipython", "text", "bash", "json", "toml", "yaml", "markdown"}
    found = {block["lang"] for path in PAGES for block in FENCE.finditer(path.read_text())}
    assert found <= known


def blocks(text: str) -> list[tuple[str, str | None]]:
    """The Python examples of a page that run, each with the text block right after it."""
    found = list(FENCE.finditer(text))
    out = []
    for at, block in enumerate(found):
        if block["lang"] != "python" or "no-run" in block["info"].split():
            continue
        after = found[at + 1] if at + 1 < len(found) else None
        if after and (after["lang"] != "text" or text[block.end() : after.start()].strip()):
            after = None
        out.append((dedent(block["body"]), dedent(after["body"]) if after else None))
    return out


def run_example(code: str, ns: dict) -> str:
    """What a notebook cell would show: printed text, then the value of the last expression."""
    tree = ast.parse(code)
    last = tree.body.pop().value if tree.body and isinstance(tree.body[-1], ast.Expr) else None  # type: ignore[attr-defined]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(tree, "<example>", "exec"), ns)
        if last is not None and (value := eval(compile(ast.Expression(last), "<example>", "eval"), ns)) is not None:
            print(repr(value))
    return out.getvalue()


def test_the_example_runner():
    page = "```python\nx = 2\nprint(x)\nx + 1\n```\n\n```text\n2\n3\n```\n\n```python no-run\nboom\n```\n\n```python\nx\n```\n"
    ns: dict = {"__name__": "__main__"}
    assert [(run_example(code, ns), expected) for code, expected in blocks(page)] == [
        ("2\n3\n", "2\n3\n"),
        ("2\n", None),
    ]


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ("- step\n\n    ```python\n    if 1:\n        x = 1\n    ```\n", [("if 1:\n    x = 1\n", None)]),
        ("````markdown\n```python\nx\n```\n````\n", []),
        ("```\nplain\n```\n\n```python\nx\n``` \n", [("x\n", None)]),
        ("```python\nx\n```\n\nwords\n\n```text\n1\n```\n", [("x\n", None)]),
        ('```python title="é.py"\nprint("é")\n```\n```text\né\n```\n', [('print("é")\n', "é\n")]),
        ("```python no-run\nx\n```\n\n```text\n1\n```\n", []),
    ],
)
def test_which_examples_run(page, expected):
    assert blocks(page) == expected


def test_a_failing_example_is_reported():
    with pytest.raises(ZeroDivisionError):
        run_example("1 / 0", {})
    assert run_example("", {}) == run_example("None", {}) == run_example("x = 1", {}) == ""


@pytest.mark.parametrize("path", PAGES, ids=lambda path: str(path.relative_to(ROOT)))
def test_examples_run_and_show_what_the_page_says(path):
    text = path.read_text()
    for block in FENCE.finditer(text):
        if block["lang"] == "python":
            ast.parse(dedent(block["body"]))
    examples = blocks(text)
    if not examples:
        return
    if not hasattr(pyptr, "peter"):
        pytest.skip("`from pyptr import peter` does not work yet")
    ns: dict = {"__name__": "__main__"}
    for code, expected in examples:
        shown = run_example(code, ns)
        if expected is not None:
            assert shown.strip() == expected.strip()


# ---------------------------------------------------------------- the built site


@pytest.fixture(scope="module")
def site(tmp_path_factory) -> Path:
    pytest.importorskip("zensical", reason="zensical is not installed")
    root = tmp_path_factory.mktemp("docs")
    for name in ("zensical.toml", "README.md", "pyproject.toml"):
        shutil.copy(ROOT / name, root)
    for name in ("docs", "src"):
        shutil.copytree(ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
    with (root / "docs/reference/results.md").open("a") as page:  # what the reference writers will use
        page.write('\n- words\n\n::: pyptr._redact.redact\n\n```python exec="on"\nprint(6 * 7)\n```\n')
    docs.build(root)  # strict: a warning ends the build
    return root / "site"


def test_docstrings_and_executed_examples_are_rendered(site):
    page = (site / "reference/results/index.html").read_text()
    assert ">redact</span>" in page and "<p>42</p>" in page
    assert "- words" not in (site / "llms.txt").read_text()


def test_a_broken_page_stops_the_build(tmp_path):
    pytest.importorskip("zensical", reason="zensical is not installed")
    (tmp_path / "zensical.toml").write_text('[project]\nsite_name = "x"\n[project.plugins.markdown-exec]\n')
    (tmp_path / "docs").mkdir()
    failing = '```python exec="on"\nraise ValueError\n```\n'
    for broken in (failing, failing, "[x](nothere.md)\n"):  # the second build could take the page from the cache
        (tmp_path / "docs/index.md").write_text(broken)
        with pytest.raises(SystemExit, match="not built"):
            docs.build(tmp_path)


def test_no_broken_link_or_missing_asset(site):
    ids = {page: set(re.findall(r'\bid="([^"]+)"', page.read_text())) for page in site.rglob("*.html")}
    broken = []
    for source in [*site.rglob("index.html"), site / "cheatsheet.html", *site.rglob("assets/*.css")]:
        pattern = r'\b(?:href|src)="([^"]*)"' if source.suffix == ".html" else r'url\("?([^")]+)'
        base = HOME + source.relative_to(site).as_posix().removesuffix("index.html")
        for link in re.findall(pattern, source.read_text()):
            url = urljoin(base, link)
            if not url.startswith(HOME):
                assert source.suffix == ".html" or link.startswith("data:"), link
                continue
            parts = urlsplit(url)
            target = site / unquote(parts.path).removeprefix(urlsplit(HOME).path)
            target = target / "index.html" if parts.path.endswith("/") else target
            found = target.is_file() and (
                target.suffix != ".html" or not parts.fragment or parts.fragment in ids[target]
            )
            if not found:
                broken.append((str(source.relative_to(site)), link))
    assert not broken


def test_pages_load_nothing_from_another_host(site):
    for page in site.rglob("index.html"):
        loads = re.findall(r'<(?:script|img|iframe|source)\b[^>]*\bsrc="(https?:[^"]+)', page.read_text())
        loads += re.findall(r'<link\b[^>]*rel="(?:stylesheet|preconnect)"[^>]*href="(https?:[^"]+)', page.read_text())
        assert not loads
        assert 'data-md-component="source"' not in page.read_text()  # it would ask api.github.com


def test_finish_escapes_and_measures_what_the_reader_sees():
    page = (
        '<head><title>A &lt;b&gt; &amp; "c"</title></head><table><code>f(&lt;x&gt;, &quot;yyyyyyyyyyyyyyyyyyyy&quot;)</code>'
        f"<code>{'x' * 32}</code><code>{'y' * 33}</code>"
    )
    out = docs.finish(page, PROJECT)
    assert '<meta property="og:title" content="A &lt;b&gt; &amp; &quot;c&quot;">' in out
    assert re.findall('class="short">(.)', out) == ["f", "x"]


def test_head_of_the_pages(site):
    home, guide = ((site / path).read_text() for path in ("index.html", "guide/why-peter/index.html"))
    for page, url in ((home, HOME), (guide, HOME + "guide/why-peter/")):
        assert page.count("</head>") == 1
        assert f'<link rel="canonical" href="{url}">' in page
        assert f'<meta property="og:url" content="{url}">' in page
        assert re.search(r'<meta property="og:description" content="[^"]{20,}">', page)
    data = json.loads(first(r'<script type="application/ld\+json">(.*?)</script>', home))
    assert (data["@type"], data["version"], data["url"]) == ("SoftwareSourceCode", PROJECT["version"], HOME)
    assert "ld+json" not in guide
    assert '<table tabindex="0">' in home and '<code class="short">' in home
    assert (site / docs.CARD).is_file()


def test_llms_txt(site):
    text = (site / "llms.txt").read_text()
    assert text.startswith("# pyptr")
    heads = re.findall(r"^#{1,2} .+$", text, re.M)
    order = ["## Installation", "## Learn more", "## Why Peter?", "# Package index", "# Guides", "## Get started"]
    assert [head for head in heads if head in order] == order
    assert all(f"- `{name}`: " in text for name in public_names())
    for path in (DOCS / "guide").glob("*.md"):
        meta = front_matter(path)
        assert f"- [{meta['title']}]({HOME}guide/{path.stem}/index.md): {meta['description']}\n" in text
        assert (site / "guide" / path.stem / "index.md").is_file()


def test_social_card_size():
    header = (DOCS / docs.CARD).read_bytes()[:24]
    assert (int.from_bytes(header[16:20]), int.from_bytes(header[20:24])) == (1200, 630)
