"""The documentation site. Run: uv run python dev/docs.py build | card | check."""

from __future__ import annotations

import html
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CARD = "assets/social-card.png"
SOURCE = ' data-md-component="source"'  # with it the theme's script asks api.github.com for the star count
LINES = ("LLM agents in your", "live Python session")


def project(root: Path = ROOT) -> dict:
    """The [project] table of pyproject.toml."""
    return tomllib.loads((root / "pyproject.toml").read_text())["project"]


def build(root: Path = ROOT) -> None:
    """Build site/, finish the head of each page and write llms.txt."""
    site = root / "site"
    # Without --clean a page from the cache hides a failed example, which --strict does not count as a warning.
    command = [sys.executable, "-m", "zensical", "build", "--clean", "--strict"]
    done = subprocess.run(command, cwd=root, stderr=subprocess.PIPE, encoding="utf-8")
    sys.stderr.write(done.stderr)
    if done.returncode or "markdown_exec: " in done.stderr:
        sys.exit("The site was not built.")
    info = project(root)
    for page in site.rglob("index.html"):
        page.write_text(finish(page.read_text(), info), encoding="utf-8")
    sheet = site / "cheatsheet.html"  # not a page of the theme: only its head is finished
    address = f'<link rel="canonical" href="{info["urls"]["Homepage"]}cheatsheet.html">\n</head>'
    page = sheet.read_text().replace("</head>", address, 1)
    sheet.write_text(page.replace("</head>", social(page, info) + "</head>", 1), encoding="utf-8")
    missing = site / "404.html"
    missing.write_text(not_found(missing.read_text(), info["urls"]["Homepage"]), encoding="utf-8")
    (site / "llms.txt").write_text(llms(root), encoding="utf-8")


def not_found(page: str, home: str) -> str:
    """The page for an address that has none, with a way on."""
    page = page.replace(SOURCE, "").replace("<title>pyptr</title>", "<title>Page not found - pyptr</title>")
    way = f'<h1>Page not found</h1>\n<p>Start from the <a href="{home}">home page</a>, or search.</p>'
    return page.replace("<h1>404 - Not found</h1>", way)


def about(page: str) -> tuple[str, str, str]:
    """The title, description and canonical address of a built page."""
    found = (
        re.search(pattern, page)
        for pattern in (r"<title>(.*?)</title>", r'name="description" content="(.*?)"', r'rel="canonical" href="(.*?)"')
    )
    title, description, url = (html.unescape(match[1]) if match else "" for match in found)
    return title, description, url


def social(page: str, info: dict) -> str:
    """The social tags of a page."""
    title, description, url = about(page)
    tags = {
        "og:site_name": info["name"],
        "og:type": "website",
        "og:title": title,
        "og:description": description,
        "og:url": url,
        "og:image": info["urls"]["Homepage"] + CARD,
        "og:image:alt": f"The pyptr mark beside the words {' '.join(LINES)}",
    }
    head = "".join(f'<meta property="{name}" content="{html.escape(text)}">\n' for name, text in tags.items())
    return head + '<meta name="twitter:card" content="summary_large_image">\n'


def finish(page: str, info: dict) -> str:
    """Add the social tags and, on the home page, JSON-LD; adjust tables, short code and the repository link."""
    _, description, url = about(page)
    home = info["urls"]["Homepage"]
    head = social(page, info)
    if url == home:
        data = {
            "@context": "https://schema.org",
            "@type": "SoftwareSourceCode",
            "name": info["name"],
            "description": description,
            "version": info["version"],
            "url": home,
            "codeRepository": info["urls"]["Repository"],
            "programmingLanguage": "Python",
            "license": "https://www.apache.org/licenses/LICENSE-2.0",
            "author": {
                "@type": "Person",
                "name": info["authors"][0]["name"],
                "@id": "https://orcid.org/0000-0002-7342-7000",
            },
            "keywords": [
                "large language models",
                "AI agents",
                "Model Context Protocol",
                "reproducible research",
            ],
        }
        head += f'<script type="application/ld+json">{json.dumps(data)}</script>\n'
    page = page.replace("</head>", head + "</head>", 1).replace("<table>", '<table tabindex="0">')
    page = page.replace(SOURCE, "")
    # Under a heading of our own the signature starts with that name: peter(...), not __call__(...).
    named = r'(class="doc doc-heading">\s*)([\w.]+)(\s*<a [^>]*>&para;</a></h3>\s*<div [^>]*><pre><span></span><code><span class="nf">)\w+'
    page = re.sub(named, r"\1\2\3\2", page)
    return re.sub(r"<code>(?=(?:&#?\w+;|[^<&\n]){1,32}</code>)", '<code class="short">', page)


def llms(root: Path = ROOT) -> str:
    """The home page, the call, the sheet for agents, then a line per reference entry and guide, from the built pages."""
    site = root / "site"
    parts = [re.sub(r" !\[.*", "", (site / "index.md").read_text().strip(), count=1)]  # no logo in the heading
    index, guides = ["# Package index"], ["# Guides"]
    for entry in tomllib.loads((root / "zensical.toml").read_text())["project"]["nav"]:
        ((group, pages),) = entry.items()
        if isinstance(pages, str):
            continue
        lines = []
        for path in pages:
            folder = site / path.removesuffix(".md")
            title, description, url = about((folder / "index.html").read_text())
            title = title.removesuffix(" - pyptr")
            if group == "Reference":
                entries = re.findall(r"^- `.+?`: .+$", (folder / "index.md").read_text(), re.M)
                index += [f"## [{title}]({url}index.md)", "\n".join(entries)]
            else:
                lines.append(f"- [{title}]({url}index.md): {description}")
        if lines:
            guides += [f"## {group}", "\n".join(lines)]
    page = (site / "reference/ask-peter/index.md").read_text()
    call = page.split("## The call\n")[1].split("### What a call returns")[0].strip().replace("__call__(", "peter(")
    sheet = (root / "src/pyptr/data/agent.md").read_text().partition("\n")[2].strip()
    parts += ["# The call", call, "# Inside agent code", sheet]
    return "\n\n".join(parts + index + guides) + "\n"


def card() -> None:
    """Draw docs/assets/social-card.png: the mark, two lines and the address."""
    import matplotlib
    from PIL import Image, ImageDraw, ImageFont

    assets = ROOT / "docs/assets"
    image = Image.new("RGB", (1200, 630), "#f3f1ec")
    mark = Image.open(assets / "logo.png").convert("RGBA")
    image.paste(mark, (82, (630 - mark.height) // 2), mark)
    draw = ImageDraw.Draw(image)
    font = Path(matplotlib.get_data_path(), "fonts/ttf/DejaVuSansMono.ttf")
    address = project()["urls"]["Homepage"].removeprefix("https://").rstrip("/")
    for text, baseline, size in ((LINES[0], 278, 50), (LINES[1], 348, 50), (address, 438, 28)):
        draw.text((544, baseline), text, fill="#1c1e22", font=ImageFont.truetype(font, size), anchor="ls")
    image.save(ROOT / "docs" / CARD, optimize=True)


def check() -> None:
    """Run the documentation tests."""
    sys.exit(subprocess.call([sys.executable, "-m", "pytest", "tests/test_docs.py"], cwd=ROOT))


if __name__ == "__main__":
    {"build": build, "card": card, "check": check}[sys.argv[1]]()
