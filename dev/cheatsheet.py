"""Print docs/cheatsheet.html to the PDF the site serves, and check that nothing is cut off.

    uv run python dev/cheatsheet.py pdf      fill in the version and the month, write docs/assets/pyptr-cheatsheet.pdf
    uv run python dev/cheatsheet.py check    the PDF has two pages and every column fits its page

Needs Chrome or Chromium ($CHROME, else the usual places) and says so when there is none.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "docs/cheatsheet.html"
PDF = ROOT / "docs/assets/pyptr-cheatsheet.pdf"

MEASURE = """<script>
  const columns = [...document.querySelectorAll(".col")].map((col) => ({
    title: col.querySelector("h2").textContent, height: [col.scrollHeight, col.clientHeight],
    width: [col.scrollWidth, col.clientWidth] }));
  document.body.innerHTML = '<pre id="columns"></pre>';
  document.getElementById("columns").textContent = JSON.stringify(columns);
</script>"""


def find_chrome() -> str | None:
    """The browser to print with."""
    names = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome")
    places = [os.environ.get("CHROME"), "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    return next((place for place in (*places, *map(shutil.which, names)) if place and Path(place).exists()), None)


def run_chrome(chrome: str, page: Path, *options: str) -> str:
    """Open a page in a headless browser with a profile of its own and return what it prints.

    The callers check the result, not the exit code. Without the mock keychain Chrome looks for the user's, and
    where HOME has none (the tests) it hangs at the end for ten seconds.
    """
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        fixed = ["--headless=new", "--disable-gpu", "--use-mock-keychain", f"--user-data-dir={profile}"]
        command = [chrome, *fixed, *options, page.as_uri()]
        printed = Path(profile, "stdout.txt")
        with printed.open("w") as stream:  # a pipe would stay open as long as a helper process Chrome leaves behind
            process = subprocess.Popen(command, stdout=stream, stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                process.wait(timeout=120)
            except subprocess.TimeoutExpired:
                pass
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
        return printed.read_text()


def fill(html: str, month: str) -> str:
    """The page with the version of pyproject.toml and the month in its footers."""
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    for name, value in (("version", version), ("month", month)):
        html = re.sub(rf'(<span data-fill="{name}">)[^<]*', rf"\g<1>{value}", html)
    return html


def mark(html: str) -> bytes:
    """The comment at the end of a PDF that tells which page it was printed from."""
    return f"% {hashlib.sha256(html.encode()).hexdigest()}\n".encode()


def print_pdf(chrome: str, pdf: Path = PDF) -> None:
    """Print the page to a PDF. The one that is there stays when Chrome prints nothing."""
    with tempfile.TemporaryDirectory() as folder:
        printed = Path(folder, pdf.name)
        run_chrome(chrome, PAGE, "--no-pdf-header-footer", f"--print-to-pdf={printed}")
        if not printed.exists():
            raise SystemExit("Chrome did not print the cheat sheet.")
        pdf.write_bytes(printed.read_bytes() + mark(PAGE.read_text(encoding="utf-8")))


def pages(pdf: Path) -> int:
    """How many pages a PDF printed by Chrome has."""
    return len(re.findall(rb"/Type\s*/Page\b", pdf.read_bytes()))


def columns(chrome: str, html: str) -> list[dict[str, Any]]:
    """The size of each column's content and of the column itself, under the print rules."""
    html = html.replace("@media print", "@media all").replace("@media screen", "@media not all")
    with tempfile.TemporaryDirectory() as folder:
        page = Path(folder, "print.html")
        page.write_text(html.replace("</body>", MEASURE + "</body>"), encoding="utf-8")
        shown = run_chrome(chrome, page, "--window-size=1056,1632", "--dump-dom")
    found = re.search(r'<pre id="columns">(.*?)</pre>', shown, re.S)
    if not found:
        raise SystemExit("Chrome did not show the cheat sheet.")
    result: list[dict[str, Any]] = json.loads(found[1].replace("&amp;", "&"))
    return result


def problems(chrome: str, html: str, pdf: Path = PDF) -> list[str]:
    """What is wrong with the printed sheet."""
    count = pages(pdf) if pdf.exists() else 0
    wrong = [] if count == 2 else [f"{pdf.name} has {count} pages, not 2"]
    for col in columns(chrome, html):
        for side, (content, room) in (("height", col["height"]), ("width", col["width"])):
            if content > room:
                wrong.append(f'the column "{col["title"]}" needs {content} px of {side} and has {room}')
    return wrong


def main(args: list[str]) -> int:
    """Run one command and return the exit code."""
    if args not in (["pdf"], ["check"]):
        print(__doc__)
        return 2
    chrome = find_chrome()
    if chrome is None:
        print("cheatsheet: skipped, there is no Chrome or Chromium here; set CHROME to its path")
        return 0
    if args == ["pdf"]:
        PAGE.write_text(fill(PAGE.read_text(encoding="utf-8"), f"{date.today():%Y-%m}"), encoding="utf-8")
        print_pdf(chrome)
        print(f"cheatsheet: wrote {PDF.relative_to(ROOT)}")
        return 0
    wrong = problems(chrome, PAGE.read_text(encoding="utf-8"))
    print("\n".join(f"cheatsheet: {line}" for line in wrong) or "cheatsheet: two pages, nothing cut off")
    return int(bool(wrong))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
