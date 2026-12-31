"""Reading, editing and writing files."""

from __future__ import annotations

import difflib
import errno
import io
import json
import os
import random
import re
import stat
import subprocess
import sys
import time

import pytest

import pyptr
from pyptr._tools import files
from pyptr._tools.files import edit, read, write
from pyptr._types import Image, Text

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and links")
not_root = pytest.mark.skipif(hasattr(os, "getuid") and os.getuid() == 0, reason="root may do everything")


def put(name, data):
    with open(name, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())
    return name


def get(name):
    with open(name, "rb") as f:
        return f.read()


def one(old, new):
    return [{"oldText": old, "newText": new}]


# ---------------------------------------------------------------- read


def test_read_verbatim():
    result = read(put("a.txt", "a\nb\n"))
    assert result.text == result.value == "a\nb"
    assert result.details["total"] == 2
    assert not result.is_error
    assert read(put("b.txt", "a\n\n")).text == "a\n"
    assert read(put("c.txt", "a\r\nb")).text == "a\nb"


def test_read_stops_at_2000_lines():
    put("a.txt", "".join(f"{i}\n" for i in range(1, 3001)))
    result = read("a.txt")
    assert result.value.endswith("\n2000")
    assert result.text.endswith("2000\n\n[Showing lines 1-2000 of 3000. Use offset=2001 to continue.]")
    assert read("a.txt", offset=2001).text.endswith("\n3000")


def test_read_with_limits():
    put("a.txt", "".join(f"line {i}\n" for i in range(1, 11)))
    result = read("a.txt", offset=2, limit=3)
    assert result.text == "line 2\nline 3\nline 4\n\n[6 more lines in file. Use offset=5 to continue.]"
    assert read("a.txt", offset=8, limit=3).text == "line 8\nline 9\nline 10"
    assert read("a.txt", offset=0, limit=1).value == "line 1"
    assert read("a.txt", offset=10).text == "line 10"
    result = read("a.txt", offset=11)
    assert result.is_error
    assert result.text == "Offset 11 is beyond end of file (10 lines total)"
    assert "Offset 100000 is" in read("a.txt", offset=100000).text


def test_read_size_limit_keeps_whole_lines():
    put("a.txt", "".join(f"{i:03} {'word ' * 40}\n" for i in range(1000)))
    result = read("a.txt")
    last = result.value.split("\n")[-1]
    assert last.endswith("word ")
    n = int(last[:3]) + 1
    assert result.text.endswith(f"\n\n[Showing lines 1-{n} of 1000 (50.0KB limit). Use offset={n + 1} to continue.]")
    assert read("a.txt", offset=n + 1).value.startswith(f"{n:03} ")


def test_read_a_line_of_exactly_the_size_limit():
    put("a.txt", "é" + "a " * 25599 + "\nnext\n")
    assert read("a.txt").value == "é" + "a " * 25599


def test_read_token_limit():
    put("a.csv", "".join(f"{i},{i * 7},{i * 13}\n" for i in range(100_000, 102_000)))
    result = read("a.csv")
    assert "(12000 token limit). Use offset=" in result.text
    assert files._text.tokens(result.value) <= files.MAX_TOKENS


@pytest.mark.parametrize(("char", "limit"), [("a ", "50.0KB"), ("é", "50.0KB"), ("7,", "12000 token")])
def test_read_very_long_line(char, limit):
    put("a.txt", "first\n" + char * 100_000 + "\nlast\n")
    result = read("a.txt", offset=2)
    assert f"[Line 2 exceeds the {limit} limit; showing its first " in result.text
    assert set(result.value) == set(char)
    assert len(result.value) > 10_000


@pytest.mark.parametrize(
    ("data", "text", "notice"),
    [
        ("\ufeffåb".encode(), "åb", ""),
        ("\ufeffåb".encode("utf-16-le"), "åb", "[Decoded from utf-16-le]"),
        ("\ufeffåb".encode("utf-16-be"), "åb", "[Decoded from utf-16-be]"),
        ("\ufeffåb".encode("utf-32-le"), "åb", "[Decoded from utf-32-le]"),
        ("naïve café".encode("cp1252"), "naïve café", "[Decoded from cp1252]"),
        (b"caf\xe9 \x81", "caf\xe9 \x81", "[Decoded from latin-1]"),
        ("ééééé".encode() + b"\xff", "ééééé\ufffd", "[File is not valid UTF-8; invalid bytes shown as U+FFFD]"),
    ],
)
def test_read_encodings(data, text, notice):
    result = read(put("a.txt", data))
    assert result.value == text
    assert result.text == (f"{text}\n\n{notice}" if notice else text)
    result.text.encode()


def test_read_empty_binary_and_errors():
    assert read(put("a.txt", "")).text == "[File is empty: a.txt]"
    late = read(put("a.dat", "x" * 2_000_000 + "\0"))
    assert late.text.startswith("[Binary file: a.dat (1.9MB). Not shown as text. Load it with")
    assert "pickle.load() (only for trusted files)" in read(put("a.pkl", "\0")).text
    assert "[Binary file" in read(put("b.dat", b"\xff\xfeabc")).text
    assert read("none").text == "ENOENT: no such file or directory, access 'none'"
    assert read(".").text == "EISDIR: illegal operation on a directory, read '.'"
    assert read("a\0b").is_error
    assert all(read(p).is_error for p in ("none", "."))


@posix
@not_root
def test_read_protected_file_and_pipe():
    put("a.txt", "x")
    os.chmod("a.txt", 0)
    assert read("a.txt").text == "EACCES: permission denied, access 'a.txt'"
    os.mkfifo("pipe")
    assert "not a regular file" in read("pipe").text


def test_read_large_file_does_not_load_it():
    put("a.txt", b"0123456789\n" * 3_000_000)
    result = read("a.txt", offset=2_999_999)
    assert result.text == "0123456789\n0123456789"
    assert result.details["total"] == 3_000_000


def test_read_notebook():
    cells = [
        {"cell_type": "markdown", "source": ["# Title\n", "text"]},
        {
            "cell_type": "code",
            "source": "1/0",
            "outputs": [
                {"output_type": "stream", "text": ["a\n", "b\n"]},
                {"output_type": "error", "traceback": ["\x1b[31mline 1\x1b[0m", "line 2"]},
                {"output_type": "display_data", "data": {"image/png": "AAAA", "text/plain": "<Figure>"}},
            ],
        },
    ]
    text = read(put("a.ipynb", json.dumps({"cells": cells}))).text
    assert text.startswith("# %% [markdown] cell 1\n# Title\ntext\n\n# %% [code] cell 2\n1/0\n\n# output:\na\nb\n")
    assert "# output:\nline 1\nline 2" in text
    assert "<Figure>\n[image/png]" in text
    assert "AAAA" not in text
    assert text.endswith("[Notebook shown as text. The file itself is JSON; edit works on that.]")
    assert read(put("b.ipynb", '{"cells": 3}')).text == '{"cells": 3}'


# ---------------------------------------------------------------- images


def picture(kind, size=(4, 3), mode="RGB", noise=False):
    from PIL import Image as Pillow

    if noise:
        pixels = random.Random(1).randbytes(size[0] * size[1] * 3)
        image = Pillow.frombytes("RGB", size, pixels)
    else:
        image = Pillow.new(mode, size)
    buffer = io.BytesIO()
    image.save(buffer, kind)
    return buffer.getvalue()


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "GIF", "WEBP"])
def test_read_image_by_its_bytes(kind):
    data = picture(kind)
    result = read(put("image.txt", data))
    assert result.text == f"Read image file [image/{kind.lower()}]"
    assert result.content[1] == Image(data, f"image/{kind.lower()}")


def test_read_large_image_is_resized():
    from PIL import Image as Pillow

    result = read(put("a.png", picture("PNG", (4000, 1000))))
    assert "original 4000x1000, displayed at 2000x500. Multiply coordinates by 2.00" in result.text
    assert Pillow.open(io.BytesIO(result.content[1].data)).size == (2000, 500)


def test_read_heavy_image_becomes_jpeg():
    result = read(put("a.png", picture("PNG", (1900, 1900), noise=True)))
    assert "[Image converted from image/png to image/jpeg.]" in result.text
    assert len(result.content[1].data) <= files.MAX_IMAGE_BYTES


def test_read_bmp_is_converted():
    result = read(put("a.bmp", picture("BMP")))
    assert result.content[1].media_type == "image/png"
    assert read(put("b.txt", "BM is a text")).text == "BM is a text"


def test_read_damaged_image():
    result = read(put("a.png", picture("PNG", (3000, 3000))[:200]))
    assert "[Image omitted: could not be converted" in result.text
    assert len(result.content) == 1


def test_an_image_of_a_tool_becomes_one_that_providers_accept():
    png = picture("PNG")
    assert files.accepted_image(Image(png, "image/x-any")) == Image(png, "image/png")
    assert files.accepted_image(Image(picture("BMP"), "image/png")).media_type == "image/png"
    for data in (b"<svg/>", b"", png[:20]):
        assert files.accepted_image(Image(data, "image/svg+xml")).text == (
            f"[image/svg+xml, {len(data)} bytes, not shown]"
        )


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "GIF", "WEBP"])
def test_an_image_that_is_cut_off_is_not_sent(kind, monkeypatch):
    """A provider would refuse the request, and every later one of the conversation."""
    data = picture(kind, (60, 60))
    monkeypatch.setitem(sys.modules, "PIL", None)  # which may mend it, or is not there
    for whole in (data, data + b"\0\0"):
        assert files.accepted_image(Image(whole, "image/x-any")) == Image(whole, f"image/{kind.lower()}")
    for cut in (data[: len(data) // 2], data[:-4]):
        assert isinstance(files.accepted_image(Image(cut, f"image/{kind.lower()}")), Text)


def test_the_end_of_an_image_is_looked_for_where_it_ends(monkeypatch):
    """The bytes of an end mark can also stand in the middle: in the preview inside a photo, and by chance."""
    gif, jpeg = (picture(kind, (600, 400), noise=True) for kind in ("GIF", "JPEG"))
    small = b"Exif\0\0" + picture("JPEG", (16, 12))
    photo = jpeg[:2] + b"\xff\xe1" + (len(small) + 2).to_bytes(2, "big") + small + jpeg[2:]
    monkeypatch.setitem(sys.modules, "PIL", None)
    for whole, kind, end in ((gif, "image/gif", b"\0;"), (photo, "image/jpeg", b"\xff\xd9")):
        cut = whole[: len(whole) // 2]
        assert end in cut
        assert files.accepted_image(Image(whole, kind)) == Image(whole, kind)
        assert isinstance(files.accepted_image(Image(cut, kind)), Text)


def test_read_an_image_that_is_cut_off():
    result = read(put("a.png", picture("PNG", (60, 60))[:-30]))
    assert "[Image omitted: could not be converted" in result.text
    assert len(result.content) == 1


def test_images_without_pillow(monkeypatch):
    small, large = picture("JPEG"), picture("JPEG", (3000, 10))
    monkeypatch.setattr(files.importlib.util, "find_spec", lambda name: None)
    assert len(read(put("a.jpg", small)).content) == 2
    result = read(put("a.jpg", large))
    assert len(result.content) == 1
    assert "3000x10 px; install Pillow" in result.text


# ---------------------------------------------------------------- paths


def test_resolve(tmp_path, monkeypatch):
    here = os.getcwd()
    put("a b.txt", "x")
    put("Shot 1.02\u202fPM.png", "x")
    put("it\u2019s.txt", "x")
    assert str(files.resolve("a\u00a0b.txt")) == os.path.join(here, "a b.txt")
    assert files.resolve("@a b.txt").exists()
    assert files.resolve("Shot 1.02 PM.png").exists()
    assert files.resolve("it's.txt").exists()
    assert files.resolve((tmp_path / "project" / "a b.txt").as_uri()).exists()
    assert str(files.resolve("x/../y")) == os.path.join(here, "y")
    assert files.resolve("~/z") == files.Path.home() / "z"
    assert files.resolve("@scope/new.ts").name == "new.ts"
    assert files.resolve("@scope/new.ts").parent.name == "@scope"
    put("@a.txt", "x")
    put("a.txt", "x")
    assert files.resolve("@a.txt").name == "@a.txt"


# ---------------------------------------------------------------- edit


def test_edit_basic():
    put("p.py", "a = 1\nx = 1\nb = 1\n")
    result = edit("p.py", one("x = 1", "x = 2"))
    assert result.text == "Successfully replaced 1 block(s) in p.py."
    assert get("p.py") == b"a = 1\nx = 2\nb = 1\n"
    assert result.details["diff"] == "--- p.py\n+++ p.py\n@@ -1,3 +1,3 @@\n a = 1\n-x = 1\n+x = 2\n b = 1"
    assert result.details["first_line"] == 2


def test_edits_apply_to_the_original():
    put("p", "a b")
    assert not edit("p", [*one("b", "c"), *one("a", "b")]).is_error
    assert get("p") == b"b c"


ERRORS = [
    (one("", "x"), "oldText must not be empty in p."),
    ([*one("one", "x"), *one("", "x")], "edits[1].oldText must not be empty in p."),
    (one("zzz", "x"), "Could not find the exact text in p. The old text must match exactly"),
    ([*one("one", "x"), *one("zzz", "x")], "Could not find edits[1] in p. The oldText must match exactly"),
    (one("two", "x"), "Found 2 occurrences of the text in p. The text must be unique."),
    ([*one("two", "x"), *one("one", "x")], "Found 2 occurrences of edits[0] in p. Each oldText must be unique."),
    ([*one("e t", "x"), *one("one", "x")], "edits[1] and edits[0] overlap in p."),
    (one("one", "one"), "No changes made to p. The replacement produced identical content. This might"),
    ([], "Edit tool input is invalid. edits must contain at least one replacement."),
    ([{"old": "one", "new": "x"}], "edits[0] has no oldText (it has: old, new). Use [{"),
    ([{"oldText": "one"}], "edits[0] has no newText (it has: oldText)."),
    ([{"oldText": "one", "newText": 3}], "edits[0].newText must be a string."),
    (["one"], "edits[0] must be an object with oldText and newText."),
    ("one", "edits must be a list"),
]


@pytest.mark.parametrize(("edits", "message"), ERRORS)
def test_edit_errors_change_nothing(edits, message):
    put("p", "one two two")
    result = edit("p", edits)
    assert result.is_error
    assert message in result.text
    assert get("p") == b"one two two"


@pytest.mark.parametrize("old", ["  }\n  }", "  }  \n  }"])
def test_a_text_that_occurs_twice_with_an_overlap_is_refused(old):
    text = "a {\n  }\n  }\n  }\n"
    result = edit(put("p", text), one(old, "  X"))
    assert result.text.startswith("Found 2 occurrences of the text in p.")
    assert get("p") == text.encode()


def test_edit_files_that_cannot_be_edited():
    assert edit("none", one("a", "b")).text == "Could not edit file: none. Error code: ENOENT."
    assert edit(".", one("a", "b")).text == "Could not edit file: .. Error code: EISDIR."
    assert edit(put("b", "a\0"), one("a", "b")).text == "Could not edit file: b. It is a binary file."


def test_edit_accepts_other_shapes():
    put("p", "one two three")
    assert not edit("p", {"old_text": "one", "new_text": "1"}).is_error
    assert not edit("p", json.dumps(one("two", "2"))).is_error
    assert get("p") == b"1 2 three"


def test_fuzzy_edit_changes_only_the_match():
    put("p", "say \u201chi\u201d \u2013 now   \nnext\u00a0line \u201ckeep\u201d\t\nend  \n")
    result = edit("p", one('"hi" - now\nnext line', "bye"))
    assert get("p").decode() == "say bye \u201ckeep\u201d\t\nend  \n"
    assert "[matched after whitespace, quote or dash normalization]\n--- p\n+++ p\n@@" in result.text


def test_fuzzy_edit_at_line_ends():
    put("p", "a  \r\nb\t\r\nc\r\n")
    assert not edit("p", one("a\nb\n", "x\ny\n")).is_error
    assert get("p") == b"x\r\ny\r\nc\r\n"
    put("p", "foo(a)  \nbar\n")
    assert not edit("p", one("foo(a) \nbar", "foo\nbar")).is_error
    assert get("p") == b"foo\nbar\n"


def test_fuzzy_edit_with_characters_that_change_length():
    put("p", "\ufb01le cafe\u0301 \u2019x\u2019 rest")
    assert not edit("p", one("caf\u00e9 'x'", "tea")).is_error
    assert get("p").decode() == "\ufb01le tea rest"
    assert edit("p", one("ile tea", "x")).is_error  # would cut the ligature
    assert not edit("p", one("file", "x")).is_error
    assert get("p") == b"x tea rest"


def test_uniqueness_is_counted_in_the_loose_form():
    put("p", "'a' and \u2018a\u2019")
    assert "Found 2 occurrences" in edit("p", one("'a'", "b")).text
    put("p", "x  = 1\nx = 2\n")
    assert not edit("p", one("x  ", "y ")).is_error  # spaces inside a line count
    assert get("p") == b"y = 1\nx = 2\n"


def test_edit_keeps_encoding_mark_and_line_endings():
    put("p", "\ufeffa\r\nb\nc\r\nd".encode("utf-16-le"))
    assert not edit("p", [*one("a\nb", "1\n2\n3"), *one("d", "4")]).is_error
    assert get("p") == "\ufeff1\r\n2\r\n3\nc\r\n4".encode("utf-16-le")
    put("p", "caf\u00e9 = 1".encode("cp1252"))
    assert not edit("p", one("= 1", "= \u20ac")).is_error
    assert get("p") == b"caf\xe9 = \x80"
    result = edit("p", one("caf\u00e9", "\u4e2d"))
    assert "Its encoding (cp1252) cannot hold '\\u4e2d'." in result.text
    assert get("p") == b"caf\xe9 = \x80"


def test_edit_keeps_invalid_bytes():
    put("p", "\u00e9\u00e9\u00e9\u00e9 ".encode() + b"\xff x = 1\r\n")
    result = edit("p", one("x = 1", "x = 2"))
    assert get("p") == "\u00e9\u00e9\u00e9\u00e9 ".encode() + b"\xff x = 2\r\n"
    result.details["diff"].encode()


def test_edit_random_pieces_against_a_simple_model():
    rng = random.Random(7)
    for _ in range(300):
        words = [f"w{i}" + rng.choice(["\r\n", "\n", " ", "\u00e9 ", "  \n"]) for i in range(30)]
        a, b = sorted(rng.sample(range(30), 2))
        text = "".join(words)
        put("p", text)
        old = [words[a].replace("\r\n", "\n"), words[b].replace("\r\n", "\n")]
        result = edit("p", [*one(old[1], "B;"), *one(old[0], "A;")])
        assert not result.is_error, result.text
        words[a], words[b] = "A;", "B;"
        assert get("p").decode() == "".join(words)


@pytest.mark.skipif(sys.platform == "win32", reason="needs patch")
def test_the_diff_applies():
    rng = random.Random(3)
    for _ in range(25):
        lines = [f"line {i} {rng.random()}" for i in range(200)]
        before = "\n".join(lines) + "\n"
        put("p", before)
        at = rng.sample(range(200), 4)
        new = [rng.choice(["x", "x\ny\nz", lines[i] + "\nmore"]) for i in at]
        result = edit("p", [{"oldText": lines[i], "newText": n} for i, n in zip(at, new, strict=True)])
        after = get("p")
        put("p", before)
        subprocess.run(["patch", "-s", "-F0", "p"], input=result.details["diff"].encode() + b"\n", check=True)
        assert get("p") == after


def test_diff_of_far_apart_edits_is_small():
    put("p", "".join(f"line {i % 100}\n" for i in range(200_000)) + "end\n")
    result = edit("p", one("line 99\nend", "fin"))
    assert result.details["first_line"] == 200_000
    assert len(result.details["diff"]) < 200


def test_the_diff_is_what_difflib_makes_of_the_whole_files():
    rng = random.Random(5)
    for _ in range(300):
        lines = [f"line {i}" for i in range(rng.choice([1, 2, 9, 60]))]
        before = "\n".join(lines) + rng.choice(["", "\n"])
        put("p", before)
        at = rng.sample(range(len(lines)), rng.randint(1, min(6, len(lines))))
        # with their line ends, so that "line 1" is not found in "line 10"
        olds = [lines[i] + "\n" * (i < len(lines) - 1 or before.endswith("\n")) for i in at]
        edits = [{"oldText": old, "newText": rng.choice(["", "x\n", "x\ny\nz\n", old + "more\n"])} for old in olds]
        if any(before.count(old) > 1 for old in olds):
            continue
        result = edit("p", edits)
        assert not result.is_error, result.text
        sides = [text.removesuffix("\n").split("\n") if text else [] for text in (before, get("p").decode())]
        whole = "\n".join(difflib.unified_diff(*sides, "p", "p", lineterm=""))
        assert result.details["diff"] == re.sub(r"(?<=[-+])(\d+)(?= )", r"\1,1", whole)
        assert result.details["first_line"] == min(at) + 1


def test_the_diff_of_many_edits():
    put("p", "".join(f"line {i};  \n" for i in range(3000)))
    result = edit("p", [{"oldText": f"line {i};\n", "newText": f"new {i}\n"} for i in range(2999, -1, -3)])
    assert not result.is_error
    assert get("p").decode().splitlines()[:4] == ["line 0;  ", "line 1;  ", "new 2", "line 3;  "]
    assert result.details["diff"].count("@@ -") == 1
    assert result.details["diff"].count("\n+new ") == 1000


def test_edit_that_cannot_store_is_a_result(monkeypatch):
    def full(*_):
        raise OSError(errno.ENOSPC, "No space left on device")

    put("p", "one")
    monkeypatch.setattr(files.os, "replace", full)
    assert edit("p", one("one", "x")).text == "Could not edit file: p. Error code: ENOSPC."
    assert get("p") == b"one"
    assert not [name for name in os.listdir() if name.endswith(".tmp")]


# ---------------------------------------------------------------- write


def test_write_new_file():
    result = write("deep/er/a.txt", "caf\u00e9\r\n")
    assert result.text == "Successfully wrote 7 bytes to deep/er/a.txt"
    assert result.details["created"] is True
    assert get("deep/er/a.txt") == b"caf\xc3\xa9\r\n"
    assert os.listdir("deep/er") == ["a.txt"]
    assert write("deep/er/a.txt", "").details["created"] is False


@pytest.mark.parametrize(
    ("old", "content", "new"),
    [
        (b"a\r\nb\r\n", "x\ny\n", b"x\r\ny\r\n"),
        (b"a\nb\n", "x\r\ny", b"x\ny"),
        (b"a", "x\r\ny\n", b"x\r\ny\n"),
        (b"\xef\xbb\xbfa", "x", b"\xef\xbb\xbfx"),
        (b"a\0\r\n", "x\n", b"x\n"),
        (b"caf\xe9", "th\u00e9", b"th\xe9"),
    ],
)
def test_write_keeps_the_conventions_of_the_file(old, content, new):
    put("p", old)
    assert not write("p", content).is_error
    assert get("p") == new


def test_write_changes_an_encoding_that_does_not_fit():
    put("p", b"caf\xe9")
    assert write("p", "\u4e2d").text.endswith("[encoding changed from cp1252 to utf-8]")
    assert get("p").decode() == "\u4e2d"


def test_write_errors():
    os.mkdir("d")
    put("f", "x")
    assert write("d", "x").text == "EISDIR: illegal operation on a directory, open 'd'"
    assert write("f/g", "x").is_error
    assert write("n", "\ud800").is_error
    assert sorted(os.listdir()) == ["d", "f", "pyproject.toml"]


@posix
@not_root
def test_write_modes_and_links():
    old = os.umask(0o027)
    try:
        write("new", "x")
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat("new").st_mode) == 0o640
    put("script", "x")
    os.chmod("script", 0o755)
    os.symlink("script", "link")
    assert not write("link", "y").is_error
    assert os.path.islink("link")
    assert get("script") == b"y"
    assert stat.S_IMODE(os.stat("script").st_mode) == 0o755
    os.chmod("script", 0o444)
    assert write("script", "z").text == "EACCES: permission denied, open 'script'"
    assert "EACCES" in edit("script", one("y", "z")).text
    assert get("script") == b"y"
    os.symlink("nowhere", "dangling")
    assert "it names no file" in write("dangling", "x").text


@posix
@not_root
def test_a_file_in_a_folder_that_is_not_writable_is_written_in_place():
    os.mkdir("ro")
    put("ro/f", "one, and more")
    inode = os.stat("ro/f").st_ino
    os.chmod("ro", 0o555)
    try:
        assert not edit("ro/f", one("one, and", "no")).is_error
        assert get("ro/f") == b"no more"
        assert not write("ro/f", "x").is_error
        assert get("ro/f") == b"x"
        assert write("ro/new", "x").is_error
    finally:
        os.chmod("ro", 0o755)
    assert os.stat("ro/f").st_ino == inode
    assert os.listdir("ro") == ["f"]


@pytest.mark.parametrize("code", [errno.EBUSY, errno.EPERM])
def test_a_file_that_cannot_be_renamed_over_is_written_in_place(monkeypatch, code):
    def mounted(*_):
        raise OSError(code, "no")

    put("p", "one")
    monkeypatch.setattr(files.os, "replace", mounted)
    assert not edit("p", one("one", "x")).is_error
    assert get("p") == b"x"
    assert not [name for name in os.listdir() if name.endswith(".tmp")]


@pytest.mark.parametrize("as_code", [False, True])
def test_what_is_written_in_place_can_be_undone(monkeypatch, as_code):
    """Undo holds a link to a file that is to be replaced; the text written in place must not reach it."""
    replace = os.replace

    def mounted(old, new):
        if os.path.basename(new) == "p":
            raise OSError(errno.EBUSY, "no")
        replace(old, new)

    put("p", "one")
    monkeypatch.setattr(files.os, "replace", mounted)
    tool = {"name": "write", "args": {"path": "p", "content": "x"}}
    code = {"name": "python", "args": {"code": "peter.write('p', 'x')"}}
    model = pyptr.fake([code if as_code else tool, "ok"])
    session = pyptr.peter("Go", ns={"peter": pyptr.peter}, model=model, mode="yolo", quiet=True)
    assert get("p") == b"x"
    session.rewind()
    assert get("p") == b"one"


@posix
def test_a_file_that_is_replaced_keeps_its_group():
    put("p", "one")
    other = next((group for group in os.getgroups() if group != os.stat("p").st_gid), None)
    if other is None:
        pytest.skip("the user has one group")
    os.chown("p", -1, other)
    os.chmod("p", 0o664)
    assert not write("p", "x").is_error
    assert os.stat("p").st_gid == other
    assert stat.S_IMODE(os.stat("p").st_mode) == 0o664


def test_tool_texts():
    assert files.READ_TEXT.startswith("Read the contents of a file. Supports text files and images")
    assert files.EDIT_SCHEMA["properties"]["edits"]["items"]["required"] == ["oldText", "newText"]
    assert files.WRITE_SCHEMA["required"] == ["path", "content"]


# ---------------------------------------------------------------- hostile and unusual input


def test_a_line_that_starts_like_a_byte_order_mark():
    put("p", b"caf\xe9\n\xff\xfeabc\n")
    assert read("p", offset=2).value == "\u00ff\u00feabc"


def test_an_image_type_that_only_the_header_tells(monkeypatch):
    from PIL import Image as Pillow

    monkeypatch.setattr(files.importlib.util, "find_spec", lambda name: None)
    for options in ({"lossless": True}, {"quality": 50}, {"quality": 50, "exif": b"Exif\0\0II*\0\x08\0\0\0\0\0"}):
        buffer = io.BytesIO()
        Pillow.new("RGB", (37, 53)).save(buffer, "WEBP", **options)
        assert files._dimensions(buffer.getvalue(), "image/webp") == (37, 53)
        assert len(read(put("a.webp", buffer.getvalue())).content) == 2


def test_deeply_nested_json_is_not_an_exception():
    assert read(put("a.ipynb", "[" * 200_000)).text.startswith("[[[")
    put("p", "one")
    for wrong in ("[" * 200_000, "3", 3, None):
        assert "edits must be a list" in edit("p", wrong).text


@posix
def test_a_working_directory_that_is_gone():
    os.mkdir("gone")
    os.chdir("gone")
    os.rmdir("../gone")
    assert read("x").text.startswith("ENOENT")
    assert "ENOENT" in edit("x", one("a", "b")).text
    assert write("x", "y").text.startswith("ENOENT")


def test_the_diff_of_a_file_with_doubled_carriage_returns():
    put("p", b"a\r\r\nb\r\r\nc\r\r\n")
    result = edit("p", one("b", "q"))
    assert get("p") == b"a\r\r\nq\r\r\nc\r\r\n"
    assert "-b\r\n+q\r\n" in result.details["diff"]


def test_edit_of_a_line_whose_characters_join():
    jamo = "\u1112\u1161\u11ab"  # one Korean syllable in three characters
    put("p", f"{jamo} \u201cx\u201d end\n")
    assert edit("p", one('"x"', "y")).is_error
    assert get("p").decode() == f"{jamo} \u201cx\u201d end\n"
    assert not edit("p", one("\u201cx\u201d", "y")).is_error
    assert get("p").decode() == f"{jamo} y end\n"


def test_loose_edits_keep_every_other_character():
    rng = random.Random(11)
    alphabet = ["a", " ", "\u201c", "\u2019", "\u2013", "\u00a0", "e\u0301", "\ufb01", "\u4e2d", "\uff0c", "\U0001f600"]
    for _ in range(400):
        lines = ["".join(rng.choices(alphabet, k=12)) + rng.choice(["", "  ", "\t"]) for _ in range(3)]
        words = [rng.choice("bcd") + str(i) for i in range(3)]
        text = "\n".join(
            f"{line}{word} \u201cq{i}\u201d" for i, (line, word) in enumerate(zip(lines, words, strict=True))
        )
        put("p", text)
        result = edit("p", one(f'{words[1]} "q1"', "NEW"))
        assert not result.is_error, result.text
        assert get("p").decode() == text.replace(f"{words[1]} \u201cq1\u201d", "NEW")


def test_loose_matching_of_a_large_file_is_quick():
    put("p", "\u6f22\u5b57\uff0c\u201cx\u201d\n" * 300_000 + "end\n")
    begun = time.process_time()
    assert not edit("p", one("end", "fin")).is_error
    assert time.process_time() - begun < 10


def test_write_looks_only_at_the_start_of_a_large_file(monkeypatch):
    monkeypatch.setattr(files, "SAMPLE", 64)
    for codec, mark in (("utf-8", b""), ("utf-16-le", b"\xff\xfe"), ("cp1252", b"")):
        for shift in range(4):
            put("p", mark + ("a" * shift + "\r\n" + "\u00e9" * 500).encode(codec))
            assert not write("p", "\u00e9\n").is_error
            assert get("p") == mark + "\u00e9\r\n".encode(codec)
