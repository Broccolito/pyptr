"""Long outputs: shortened for the model, whole under an id, and in a redacted file."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager

import pytest

import pyptr
from pyptr import _config, _gate, _redact
from pyptr._tools import output

LINES = "\n".join(f"line {i} of the output" for i in range(1, 10_001))


@pytest.fixture(autouse=True)
def entered(monkeypatch):
    """An empty store, and a note of each time the gate was asked to stand aside."""
    calls, aside = [], _gate.trusted

    @contextmanager
    def trusted(*guard):
        calls.append("in")
        with aside(*guard):
            yield
        calls.append("out")

    monkeypatch.setattr(output, "_store", {})
    monkeypatch.setattr(_gate, "trusted", trusted)
    return calls


def the_id(text):
    return text.rsplit('peter.out("', 1)[1].split('"')[0]


def spill_file(id):
    return _config.sessions_dir() / "output" / f"{id}.txt"


def test_short_text_is_unchanged_and_not_stored():
    assert output.cap("a\nb", 100) == "a\nb"
    assert not output._store


def test_long_text_keeps_head_and_tail_and_names_the_id(entered):
    shown = output.cap(LINES, 4000)
    assert entered == ["in", "out"]
    assert shown.startswith("line 1 of")
    assert "line 10000 of the output\n[Output shortened. All 10000 lines: peter.out(" in shown
    assert output._text.tokens(shown) < 4200
    head, tail = shown.split("[...")
    assert 0.3 < len(head) / (len(head) + len(tail)) < 0.5
    assert output.out(the_id(shown)) == LINES


def test_same_text_has_the_same_id():
    assert output.cap(LINES, 400) == output.cap(LINES, 400)
    assert len(output._store) == 1


def test_one_very_long_line_keeps_something():
    shown = output.cap("x" * 100_000, 200)
    assert shown.count("x") > 100
    assert output.out(the_id(shown)) == "x" * 100_000


def test_only_the_last_twenty_stay_in_memory():
    ids = [the_id(output.cap(f"{i}\n{LINES}", 200)) for i in range(22)]
    assert list(output._store) == ids[2:]
    assert output.out(ids[0]) == f"0\n{LINES}"  # from the file


def test_the_file_is_redacted_and_read_back():
    secret = "zq8fK2mP0vXw7RtY"
    _redact.register_secret("MY_API_KEY", secret)
    id = the_id(output.cap(f"key {secret}\r\n{LINES}", 200))
    saved = spill_file(id).read_bytes().decode()
    assert secret not in saved
    assert "\r\n" in saved
    assert secret in output.out(id)
    output._store.clear()
    assert output.out(id) == f"key [secret:MY_API_KEY]\r\n{LINES}"


def test_the_file_exists_only_for_a_recorded_session():
    """A sub-agent has no store of its own: its parent decides."""
    printing = {"name": "python", "args": {"code": f"print({LINES!r})"}}
    team = {"name": "python", "args": {"code": "peter('Print it', model=inner, quiet=True)"}}
    for record in (False, True):
        for calls in ([printing, "ok"], [team, "ok"]):
            output._store.clear()
            ns = {"peter": pyptr.peter, "inner": pyptr.fake([printing, "ok"])}
            session = pyptr.peter("Go", ns=ns, model=pyptr.fake(calls), record=record, quiet=True)
            assert bool(session.children) == (calls[0] is team)
            (id,) = output._store
            assert spill_file(id).exists() == record
            spill_file(id).unlink(missing_ok=True)


def test_without_a_run_the_setting_decides_about_the_file():
    with _config.override(record=False):
        id = the_id(output.cap(LINES, 200))
        assert not spill_file(id).exists()
        assert output.out(id) == LINES


def test_old_files_are_removed():
    old = spill_file("o00000000")
    old.parent.mkdir(parents=True)
    old.write_text("old")
    os.utime(old, (time.time() - 8 * 86400,) * 2)
    output.cap(LINES, 200)
    assert not old.exists()


def test_a_file_that_cannot_be_written_does_not_matter(monkeypatch, tmp_path):
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(output, "_folder", lambda: tmp_path / "file" / "x")
    shown = output.cap(LINES, 200)
    assert output.out(the_id(shown)) == LINES


@pytest.mark.parametrize("id", ["o123456", "../../etc/passwd", ""])
def test_unknown_id(id):
    with pytest.raises(LookupError, match="There is no stored output with id"):
        output.out(id)


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("\x1b[31mred\x1b[0m", "red"),
        ("\x1b]0;title\x07text \x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\", "text link"),
        ("a\r\nb\r\n", "a\nb\n"),
        (" 10%\r 50%\r100%\ndone", "100%\ndone"),
        ("100%\r", "100%"),
        ("a\x1b(Bb\x1b=c\x1b7d", "abcd"),
        ("a\x1b]0;never ended\nb\nc", "a\nb\nc"),
    ],
)
def test_clean(raw, shown):
    assert output.clean(raw) == shown


def test_clean_is_linear():
    start = time.process_time()
    output.clean("x" * 1_000_000 + "\r" + "\x1b[" * 100_000)
    assert time.process_time() - start < 1


def test_cap_from_several_threads():
    wrong = []

    def work(k):
        for i in range(20):
            text = f"{k} {i} " * 2000
            if output.out(the_id(output.cap(text, 100))) != text:
                wrong.append((k, i))

    threads = [threading.Thread(target=work, args=(k,)) for k in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not wrong
    assert len(output._store) == 20


def test_imports_nothing_heavy():
    code = (
        "import sys, pyptr._tools.files, pyptr._tools.search, pyptr._tools.proc, pyptr._tools.output\n"
        "print([m for m in 'httpx2 rich prompt_toolkit yaml asyncio numpy pandas PIL'.split() if m in sys.modules])"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "[]"
