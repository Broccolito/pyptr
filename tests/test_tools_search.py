"""The walk, grep, find and ls."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from pyptr import _config, _gate
from pyptr._tools import files, search
from pyptr._tools.search import find, grep, ls

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")


def tree(*names, **contents):
    for name in names:
        contents.setdefault(name, "x\n")
    for name, text in contents.items():
        path = Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())


def walked(root="."):
    return [Path(p).relative_to(root).as_posix() for p in find("*", root)]


@pytest.fixture(autouse=True)
def empty_project(isolated):
    os.remove("pyproject.toml")


# ---------------------------------------------------------------- walk


def test_walk_order_hidden_and_pruned():
    tree(
        "b.txt", "B/x", "a/z", "a.txt", ".hidden", ".github/ci.yml", "node_modules/m", ".git/config", "a/__pycache__/c"
    )
    assert walked() == [".github/ci.yml", ".hidden", "a.txt", "a/z", "b.txt", "B/x"]
    tree(**{".gitignore": "!node_modules/\n"})
    assert not any("node_modules" in p for p in walked())


def test_walk_ignore_rules():
    tree("a.log", "keep.log", "sub/b.log", "sub/keep.log", "build/x", "sub/build/y", "docs/a.pdf", "docs/x/a.pdf", "#x")
    tree(
        **{
            ".gitignore": "# comment\n*.log\n!keep.log\n/build/\ndocs/*.pdf\n\\#x\n\n",
            "sub/.gitignore": "keep.log\r\n",
            "sub/.ignore": "!b.log   \n",
        }
    )
    kept = ["docs/x/a.pdf", "keep.log", "sub/b.log", "sub/build/y"]
    assert walked() == [".gitignore", *kept[:2], "sub/.gitignore", "sub/.ignore", *kept[2:]]


def test_walk_uses_the_rules_of_the_folders_above():
    os.mkdir(".git")
    tree("pkg/a.tmp", "pkg/a.py", "pkg/gen/b.py", **{".gitignore": "*.tmp\n/pkg/gen\n"})
    assert walked("pkg") == ["a.py"]
    assert walked("pkg/gen") == ["b.py"]  # named, so searched


def test_walk_searches_the_recordings_when_named():
    os.mkdir(".git")
    tree(**{".pyptr/.gitignore": "*\n", ".pyptr/sessions/s.jsonl": "needle\n"})
    assert walked() == []
    assert walked(".pyptr/sessions") == ["s.jsonl"]
    assert walked(".pyptr") == [".gitignore", "sessions/s.jsonl"]
    assert [m.file for m in grep("needle", ".pyptr/sessions")] == [".pyptr/sessions/s.jsonl"]


@posix
def test_walk_does_not_follow_links():
    tree("real/a")
    os.symlink("real", "link")
    os.symlink("real/a", "file")
    os.symlink("nowhere", "dangling")
    os.symlink("..", "real/up")
    os.mkfifo("pipe")
    assert walked() == ["file", "real/a"]


RULES = [
    "*.a",
    "/x",
    "x/",
    "y/*.a",
    "**/z",
    "x/**",
    "!keep.a",
    "a?b",
    "[a-c].b",
    "[!a-c].b",
    "y/**/k",
    "!x/",
    "\\!w",
    "z*/",
]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_ignore_rules_agree_with_git():
    rng = random.Random(5)
    names = ["a.a", "keep.a", "x", "y", "z", "a.b", "d.b", "a1b", "k", "!w", "zz"]
    subprocess.run(["git", "init", "-q", "."], check=True)
    for round in range(12):
        top = Path(f"r{round}")
        Path(".gitignore").write_text("\n".join([*rng.sample(RULES, 3), f"/r{round}/a.b", f"r{round}/*/zz"]) + "\n")
        for _ in range(60):
            path = top.joinpath(*rng.choices(names, k=rng.randint(1, 4)))
            if not path.exists() and not any(p.is_file() for p in path.parents):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("")
        (top / ".gitignore").write_text("\n".join(rng.sample(RULES, 6)) + "\n")
        if (top / "y").is_dir():
            (top / "y" / ".gitignore").write_text("\n".join(rng.sample(RULES, 3)) + "\n")
        command = ["git", "-c", "core.quotepath=off", "ls-files", "-o", "--exclude-standard", str(top)]
        listed = subprocess.run(command, capture_output=True, text=True, check=True).stdout.splitlines()
        assert sorted(f"{top}/{p}" for p in walked(top)) == sorted(listed), (top / ".gitignore").read_text()


# ---------------------------------------------------------------- globs


@pytest.mark.parametrize(
    ("glob", "yes", "no"),
    [
        ("*.py", ["a.py", "x/y/a.py"], ["a.pyc", "a.py/b"]),
        ("src/**/*.py", ["src/a.py", "src/x/y/a.py", "lib/src/a.py"], ["a.py", "srcs/a.py"]),
        ("/a*", ["a", "ab"], ["x/a", "a/b"]),
        ("**", ["a", "a/b"], []),
        ("**/*", ["a", "a/b"], []),
        ("data/**", ["data/a", "data/a/b"], ["data", "a"]),
        ("a?c", ["abc"], ["ac", "a/c"]),
        ("*.{csv,tsv}", ["a.csv", "b/a.tsv"], ["a.xsv", "a.{csv,tsv}"]),
        ("x{,.{a,b}}", ["x", "x.a", "x.b"], ["x.c"]),
        ("[ab]1", ["a1", "b1"], ["c1"]),
        ("[!ab]1", ["c1"], ["a1"]),
        ("a[", ["a["], ["a"]),
        ("a{b", ["a{b"], ["ab"]),
        ("a+(1).txt", ["a+(1).txt"], ["aa1.txt"]),
    ],
)
def test_globs(glob, yes, no):
    match = search._glob(glob, ".").fullmatch
    assert [p for p in yes if not match(p)] == []
    assert [p for p in no if match(p)] == []


@pytest.mark.parametrize(
    "glob", ["{here}/*.csv", "{here}/a.csv", "../project/*.csv", "a/../*.csv", "~/*.csv", "C:/x/*"]
)
def test_a_glob_that_leaves_the_search_folder_is_an_error(isolated, glob):
    tree("a.csv", "data/b.csv", "~$a.docx")
    glob = glob.format(here=isolated.as_posix())
    with pytest.raises(ValueError, match=r"relative to `path`.*peter\.find\(\"\*\.csv\", \"/abs/folder\"\)"):
        find(glob)
    for globs in (glob, f"*.csv,!{glob}"):
        with pytest.raises(ValueError, match="relative to `path`"):
            grep("x", glob=globs)
    assert find("/*.csv") == ["a.csv"]
    assert find("/data/*.csv") == ["data/b.csv"]
    assert find("~$*") == ["~$a.docx"]


def test_a_rooted_glob_may_name_a_folder_that_the_disk_has_too(isolated):
    top = isolated.as_posix().split("/")[1]
    tree(f"{top}/a.csv")
    assert find(f"/{top}/*.csv") == [f"{top}/a.csv"]


@pytest.mark.parametrize("glob", ["*a" * 6 + "*b", "**/a*/" * 8 + "b", "*a?[a-c]" * 5 + "*b"])
def test_a_glob_with_many_stars_is_quick(glob):
    match = search._glob(glob, ".").fullmatch
    begun = time.thread_time()
    assert not match("a" * 150)
    assert not match("a/" * 60 + "c")
    assert time.thread_time() - begun < 1
    assert match(re.sub(r"\*\*/|\*", "", glob).replace("?[a-c]", "ac"))


def test_an_ignore_rule_with_many_stars_is_quick():
    tree("a" * 150, "a" * 20 + "b", "x.toml")
    Path(".gitignore").write_text("*a" * 6 + "*b\n")
    begun = time.thread_time()
    assert find("*.toml") == ["x.toml"]
    assert "a" * 20 + "b" not in find("*")
    assert time.thread_time() - begun < 1


@pytest.mark.parametrize(
    ("glob", "yes", "no"),
    [
        ("*ab*b", ["abb", "xaabxb", "ababb"], ["ab", "xab"]),
        ("**/a/**/a*c*/c", ["a/ac/c", "x/a/a/a/xacc/ac/c"], ["a/c", "a/ac/x"]),
        ("*{ab,a}*b", ["ab", "abb"], ["aba"]),
        ("**/a/{b,c/**}/d*e*", ["a/b/de", "x/a/c/x/dxe"], ["a/x/de"]),
    ],
)
def test_globs_with_several_stars(glob, yes, no):
    test_globs(glob, yes, no)


def test_a_wrong_glob_is_named():
    with pytest.raises(ValueError, match=r"`glob` is not a valid glob: \[b-a\]\."):
        find("[b-a]")


# ---------------------------------------------------------------- grep


def test_grep_lines():
    tree(**{"a.txt": "one\r\ntwo needle\r\n", "b/c.py": "needle\n", "bin": b"needle\0"})
    found = grep("needle")
    assert str(found) == repr(found) == "a.txt:2: two needle\nb/c.py:1: needle"
    assert found[0][:4] == ("a.txt", 2, 5, "two needle")
    assert str(grep("needle", "b")) == "b/c.py:1: needle"
    assert str(grep("needle", "a.txt")) == "a.txt:2: two needle"
    assert str(grep("NEEDLE$", ignore_case=True, glob="*.py")) == "b/c.py:1: needle"
    assert str(grep("needle", glob="*.{py,txt},!b/**")) == "a.txt:2: two needle"
    assert str(grep("nothing")) == "No matches found"
    assert Path(found[1].file).read_text() == "needle\n"


def test_grep_context():
    lines = [str(i) for i in range(1, 21)]
    lines[4] = lines[6] = lines[14] = "hit"
    tree(a="\n".join(lines))
    text = str(grep("hit", context=1))
    assert text == "a-4- 4\na:5: hit\na-6- 6\na:7: hit\na-8- 8\n--\na-14- 14\na:15: hit\na-16- 16"
    assert grep("hit", context=1)[0].before == ("4",)
    assert "--" not in str(grep("hit"))


def test_grep_limit():
    tree(a="hit\n" * 150, b="hit\n")
    found = grep("hit")
    assert len(found) == 100
    assert str(found).endswith("\n\n[100 matches limit reached. Use limit=200 for more, or refine pattern]")
    assert len(grep("hit", limit=150)) == 150
    assert not grep("hit", limit=151).notes


def test_grep_long_lines_and_size():
    tree(a="-" * 1500 + "hit" + "-" * 1500, b="hit" + "y" * 490 + "\n")
    text = str(grep("hit", "a"))
    assert text.startswith("a:1: ...---")
    assert "hit" in text
    assert "... [truncated]\n\n[Some lines truncated to 500 chars. Use read tool to see full lines]" in text
    assert len(grep("hit", "a")[0].text) == 3003
    tree(c=("hit" + "y" * 490 + "\n") * 200)
    text = str(grep("hit", "c", limit=200))
    assert text.endswith("\n\n[50.0KB limit reached]")
    assert len(text) < 51300


def test_grep_encodings_and_big_files(monkeypatch):
    monkeypatch.setattr(search, "MAX_FILE", 1000)
    tree(a="\ufeffcaf\u00e9 x".encode("utf-16-le"), b="caf\u00e9".encode("cp1252"), c="caf\u00e9\n" * 1000)
    found = grep("caf\u00e9")
    assert [m.file for m in found] == ["a", "b"]
    assert str(found).endswith("[1 file(s) larger than 20MB skipped]")
    assert str(grep("zzz")) == "No matches found\n\n[1 file(s) larger than 20MB skipped]"
    tree(d=b"\xc3\xa9\xc3\xa9 \xff hit")
    str(grep("hit", "d")).encode()


@posix
@pytest.mark.skipif(hasattr(os, "getuid") and os.getuid() == 0, reason="root reads everything")
def test_grep_reports_unreadable_files():
    tree("a")
    os.chmod("a", 0)
    assert str(grep("x")) == "No matches found\n\n[1 file(s) or folder(s) could not be read]"


def test_grep_errors():
    with pytest.raises(ValueError, match=r"regex parse error: .*\(pattern: \(\)"):
        grep("(")
    with pytest.raises(FileNotFoundError, match="Path not found: "):
        grep("x", "none")


@posix
def test_grep_stops_a_catastrophic_pattern(monkeypatch):
    monkeypatch.setattr(search, "FILE_SECONDS", 0.2)
    tree(a="a" * 60 + "!\n", b="ab\n")
    begun = time.monotonic()
    found = grep("(a+)+b")
    assert time.monotonic() - begun < 10
    assert [m.file for m in found] == ["b"]
    assert found.notes == ["The pattern was too expensive on 1 file(s); results may be incomplete"]


def test_grep_stops_between_lines_on_other_threads(monkeypatch):
    monkeypatch.setattr(search, "FILE_SECONDS", 0.05)
    tree(a=("a" * 12 + "!\n") * 50000)
    found = []
    thread = threading.Thread(target=lambda: found.append(grep("(a+)+b")))
    thread.start()
    thread.join(60)
    assert "too expensive on 1 file(s)" in str(found[0])


def test_grep_stops_after_a_total_time(monkeypatch):
    monkeypatch.setattr(search, "TOTAL_SECONDS", -1.0)
    tree("a")
    for found in (grep("x"), find("*")):
        assert found == []
        assert found.notes == ["stopped after -1 s; results may be incomplete"]
    assert grep("x", "a").notes == []  # one file has only its own limit


@posix
def test_the_total_time_also_ends_a_walk_through_empty_folders(monkeypatch):
    monkeypatch.setattr(search, "TOTAL_SECONDS", -1.0)
    os.makedirs("a/b/c")
    for found in (grep("x"), find("*")):
        assert found.notes == ["stopped after -1 s; results may be incomplete"]


@pytest.mark.parametrize("pattern", ["a\nb", "a\\nb", r"[x]\\\nb"])
def test_a_pattern_with_a_line_break_that_finds_nothing_says_why(pattern):
    tree(a="a\nb\n")
    assert grep(pattern).notes == [search.LINES_TEXT]


@pytest.mark.parametrize("pattern", ["b|\n", r"zz\\n", r"zz[^\n]", r"zz[^]\n]", r"zz\[x"])
def test_no_note_about_line_breaks_without_need(pattern):
    tree(a="a\nb\n")
    assert grep(pattern).notes == []


def test_grep_searches_a_notebook_as_read_shows_it(monkeypatch):
    figure = {"output_type": "display_data", "data": {"image/png": "A" * 3000}}
    cells = [{"cell_type": "code", "source": 'x = 1\nkept = df[df["age"] > 1]', "outputs": [figure]}]
    tree(**{"n.ipynb": json.dumps({"cells": cells}), "wrong.ipynb": '{"age": 1}'})
    monkeypatch.setattr(search, "MAX_FILE", 1000)  # figures do not count
    (hit,) = grep(r'df\["age"\]')
    assert hit.text == 'kept = df[df["age"] > 1]'
    assert files.read("n.ipynb", offset=hit.line, limit=1).text.startswith(hit.text)
    assert [m.file for m in grep('"age": 1')] == ["wrong.ipynb"]


def test_grep_keeps_the_timer_of_the_user():
    rang = []
    before = signal.signal(signal.SIGALRM, lambda *_: rang.append(1))
    timer = signal.setitimer(signal.ITIMER_REAL, 0.3)
    try:
        tree("a")
        grep("x")
        time.sleep(0.4)
        assert rang == [1]
    finally:
        signal.signal(signal.SIGALRM, before)
        signal.setitimer(signal.ITIMER_REAL, *timer)


# ---------------------------------------------------------------- find and ls


def test_find():
    tree("a.csv", "data/B.CSV", "data/x/c.csv", "data/c.txt", ".config/d.csv")
    assert find("*.csv") == [".config/d.csv", "a.csv", "data/B.CSV", "data/x/c.csv"]
    assert find("*.CSV") == ["data/B.CSV"]
    assert find("x/*.csv", "data") == ["data/x/c.csv"]
    assert find("*.csv", "data/") == ["data/B.CSV", "data/x/c.csv"]
    assert find("*.txt", os.path.abspath("data")) == [Path("data/c.txt").absolute().as_posix()]
    assert str(find("*.txt")) == str(find("*.txt", "./")) == "data/c.txt"
    tree(os.path.expanduser("~/h.txt"))
    assert Path(find("*.txt", "~")[0]).read_text() == "x\n"
    assert Path(grep("x", "~/h.txt")[0].file).read_text() == "x\n"
    assert str(find("*.zip")) == "No files found matching pattern"
    limited = str(find("*", limit=2))
    assert limited.endswith("a.csv\n\n[2 results limit reached. Use limit=4 for more, or refine pattern]")
    assert not find("*.csv", limit=4).notes
    with pytest.raises(NotADirectoryError):
        find("*", "a.csv")


def test_ls():
    tree("b.txt", "A/x", ".hidden", "c")
    assert ls() == [".hidden", "A/", "b.txt", "c"]
    assert str(ls()) == ".hidden\nA/\nb.txt\nc"
    assert str(ls(limit=1)) == ".hidden\n\n[1 entries limit reached. Use limit=2 for more]"
    os.mkdir("empty")
    assert str(ls("empty")) == "(empty directory)"
    with pytest.raises(NotADirectoryError, match="Not a directory: "):
        ls("c")
    with pytest.raises(FileNotFoundError):
        ls("none")


# ---------------------------------------------------------------- hostile and unusual input


@posix
def test_grep_does_not_open_links(tmp_path):
    (tmp_path / "outside").write_text("needle\n")
    tree(a="needle\n")
    os.symlink(tmp_path / "outside", "link")
    found = grep("needle")
    assert str(found) == "a:1: needle\n\n[1 link(s) not followed]"
    assert len(grep("needle", "link")) == 1  # named


@posix
@pytest.mark.skipif(hasattr(os, "getuid") and os.getuid() == 0, reason="root reads everything")
def test_folders_that_cannot_be_read_are_reported():
    tree("locked/a", "b")
    os.chmod("locked", 0)
    try:
        assert str(grep("zzz")) == "No matches found\n\n[1 file(s) or folder(s) could not be read]"
        assert str(find("*")) == "b\n\n[1 folder(s) could not be read]"
        assert walked() == ["b"]
    finally:
        os.chmod("locked", 0o755)


@posix
def test_ls_with_a_link_to_itself():
    os.symlink("loop", "loop")
    os.mkdir("d")
    os.symlink("d", "to_d")
    assert ls() == ["d/", "loop", "to_d/"]


def test_walk_of_very_deep_folders_near_the_recursion_limit():
    deep = "/".join(["d"] * 300)
    tree(f"{deep}/f")

    def below(n):
        return below(n - 1) if n else walked()

    assert below(sys.getrecursionlimit() - 300) == [f"{deep}/f"]


def test_ignore_file_with_a_byte_order_mark_and_odd_lines():
    tree("skip", "#x", "a\u2028b", **{".gitignore": b"\xef\xbb\xbfskip\n!#x\n[\n***\\\n/\n"})
    assert "skip" not in walked()


def test_names_that_are_not_unicode_can_be_sent():
    str(search.Files(["a\udcff"])).encode()
    str(search.Listing(["a\udcff"] * 60_000)).encode()


def test_find_accepts_a_leading_dot_slash():
    tree("src/a.py", "a.py")
    assert find("./src/*.py") == ["src/a.py"]


def test_grep_from_several_threads():
    tree(**{f"d{i}/f{j}": f"needle {i}\n" for i in range(5) for j in range(20)})
    results = []
    threads = [threading.Thread(target=lambda: results.append(grep("needle \\d"))) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [len(r) for r in results] == [100] * 6
    assert all(r == results[0] for r in results)


def test_grep_leaves_out_files_that_hold_keys(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in (".env", "deploy/prod.env", "server.pem", ".aws/config", "config.txt"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("API_TOKEN_EXAMPLE=abc123")
    everything = grep("API_TOKEN")
    assert [m.file for m in everything] == ["config.txt"]
    assert "4 file(s) that may hold secrets skipped" in str(everything)
    assert "1 file(s) that may hold secrets skipped" in str(grep("API_TOKEN", glob="*.pem"))
    assert "skipped" not in str(grep("API_TOKEN", glob="*.txt"))
    for path in (".env", ".aws", "deploy/prod.env"):  # named: the gate asks about it
        assert "abc123" in str(grep("API_TOKEN", path)), path


@pytest.mark.parametrize("action", ["deny", "ask"])
def test_files_that_a_read_rule_names_are_skipped(monkeypatch, action):
    tree("data/raw/p.csv", "data/q.csv")
    monkeypatch.setattr(_config, "_session", {})
    _gate.permissions(**{action: "read(data/raw/**)"}, scope="session")
    assert grep("x", "data").notes == ["1 file(s) skipped that a permission rule keeps from being read"]
    assert [m.file for m in grep("x", "data")] == ["data/q.csv"]
    assert find("*.csv") == ["data/q.csv"]
    assert find("*.csv").notes == ["1 file(s) skipped that a permission rule keeps from being read"]
    assert not find("q.csv").notes
    assert [m.file for m in grep("x", "data/raw")] == ["data/raw/p.csv"]  # the gate asked about it
    monkeypatch.setattr(_config, "_session", {})
    _gate.permissions(**{action: "read(p.csv)"}, scope="session")
    assert grep("x", "data/raw") == []  # the rule is for the file, and the gate asked about the folder
