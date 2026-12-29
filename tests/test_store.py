"""Session files: what is written, listing, resume after a crash, and usage."""

from __future__ import annotations

import json
import os
import re
import sys
import types
from concurrent.futures import ThreadPoolExecutor

import pytest

from pyptr import _config, _store
from pyptr._errors import ConfigError
from pyptr._gateway import peter
from pyptr._providers.fake import fake
from pyptr._types import Message, Text, Usage

KEY = "sk-ant-api03-" + "a1b2c3d4" * 5  # not a real one


def code(text):
    return {"name": "python", "args": {"code": text}}


def entries(session):
    return [json.loads(line) for line in session.file.read_text("utf-8").splitlines()]


def forget(session):
    """As after the end of the process."""
    _store.live.pop(session.id)
    return session.file


def test_the_file():
    ns = {}
    s = peter("Add", ns=ns, model=fake([code("x = 1"), "Done."]), mode="edits")
    rows = entries(s)
    assert [row["type"] for row in rows] == ["header", "message", "message", "code", "message", "message", "settle"]
    header = rows[0]
    assert re.fullmatch(r"s[0-9a-f]{10}", s.id) and header["id"] == s.id
    assert re.fullmatch(rf"\d{{8}}T\d{{6}}_{s.id}\.jsonl", s.file.name)
    assert s.file.parent == _config.sessions_dir()
    assert (header["model"], header["mode"], header["kind"], header["cwd"]) == (
        "fake/scripted",
        "edits",
        "chat",
        os.getcwd(),
    )
    assert header["system"] == s.state["prompt"]["system"]
    assert all(re.fullmatch(r"[0-9a-f]{8}", row["id"]) for row in rows[1:])
    assert [row["parent"] for row in rows] == [None, *(row["id"] for row in rows[:-1])]
    assert all(row["ts"].endswith("Z") for row in rows)
    assert rows[-1]["status"] == "done" and len(rows[-1]["usage"]) == 2
    if os.name == "posix":
        assert s.file.stat().st_mode & 0o077 == 0


def test_secrets_are_not_written():
    s = peter("Go", ns={}, model=fake([code(f"print('{KEY}')\nkey = '{KEY}'"), f"It is {KEY}."]))
    assert KEY not in s.file.read_text("utf-8")


def test_opaque_values_are_written_as_they_are():
    entry = {"type": "message", "message": {"content": [{"type": "thinking", "signature": KEY, "text": KEY}]}}
    block = _store.clean(entry)["message"]["content"][0]
    assert block["signature"] == KEY and block["text"] != KEY


def test_text_that_is_not_valid_unicode(tmp_path):
    store = _store.Store(tmp_path / "x.jsonl")
    store.append({"type": "message", "text": "a\udc80b\n\u2028"})
    lines = (tmp_path / "x.jsonl").read_bytes().split(b"\n")
    assert len(lines) == 2 and json.loads(lines[0])["text"] == "a\udc80b\n\u2028"


def test_resume_after_a_crash():
    ns = {}
    s = peter("Remember 7", ns=ns, model=fake([code("x = 7"), "Yes."]), thinking="high")
    s("And 8", mode="plan")
    path = forget(s)
    with open(path, "ab") as file:
        file.write(b'{"type":"message","turn":3,"mess')  # the process ended while it wrote
    back = _store.resume(s.id, ns={})
    assert back is not s and back.id == s.id
    assert (back.model, back.mode, back.turns, back.text) == (s.model, "plan", 2, s.text)
    assert (back.status, back.objects) == ("done", {})
    assert back.settings["thinking"] == "high"
    assert [m.text for m in back.messages] == [m.text for m in s.messages]
    assert _store.usage(back) == _store.usage(s)
    model = fake("Go on.")
    back("More", model=model)
    assert model.requests[0].system == s.state["prompt"]["system"]
    assert back.turns == 3 and all(json.loads(line) for line in path.read_bytes().splitlines()[-4:])
    assert _store.read(path).status == "done"


def test_resume_in_the_middle_of_a_run():
    s = peter("Go", ns={}, model=fake([code("x = 7"), "Yes."]))
    path = forget(s)
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:3]))  # up to the message with the call
    assert _store.sessions()[0]["status"] == "interrupted"
    back = _store.resume(path, ns={})
    assert back.status == "interrupted" and back.usage.totals().output is not None
    model = fake("Went on.")
    back.use(model)
    back.wait()
    assert back.status == "done" and back.text == "Went on." and back.turns == 1
    assert [m.role for m in model.requests[0].messages] == ["user", "assistant", "tool"]


def test_a_bad_line_is_skipped():
    s = peter("Go", ns={}, model=fake("Yes."))
    path = forget(s)
    path.write_bytes(path.read_bytes().replace(b"\n", b"\nnot json\n[1]\n", 1))
    assert _store.resume(s.id, ns={}).text == "Yes."


def test_what_is_no_session_file(tmp_path):
    path = _config.sessions_dir() / "20260101T000000_sabc.jsonl"
    path.write_text('{"type": "message"}\n')
    with pytest.raises(ConfigError, match="not a pyptr session file"):
        _store.resume(path, ns={})
    path.write_text('{"type": "header", "id": "../../x"}\n')
    with pytest.raises(ConfigError, match="not a pyptr session file"):
        _store.resume(path, ns={})
    assert _store.sessions() == []


def test_which_session():
    with pytest.raises(ConfigError, match="no stored session to resume"):
        _store.resume(ns={})
    a = peter("a", ns={}, model=fake("A"))
    b = peter("b", ns={}, model=fake("B"))
    os.utime(a.file, ns=(1, 1))
    assert _store.resume(ns={}) is b and _store.resume(a.id, ns={}) is a  # they still live
    assert _store.resume(b, ns={}) is b
    assert _store.resume(b.file.with_suffix(".ipynb"), ns={}) is b
    forget(a)
    assert _store.resume(a.id[:8], ns={}).text == "A"
    with pytest.raises(ConfigError, match="No stored session matches nope"):
        _store.resume("nope", ns={})
    with pytest.raises(ConfigError, match="2 sessions start with s"):
        forget(b)
        _store.resume("s", ns={})


def test_resume_uses_the_callers_names():
    s = peter("a", ns={}, model=fake("A"))
    forget(s)
    assert _store.resume(s.id).ns["test_resume_uses_the_callers_names"] is test_resume_uses_the_callers_names


def test_a_file_of_another_project_brings_no_mode_and_no_system_prompt(tmp_path, monkeypatch):
    s = peter("a", ns={}, model=fake("A"), mode="manual")
    path = forget(s)
    other = tmp_path / "other"
    other.mkdir()
    (other / "pyproject.toml").write_text("")
    monkeypatch.chdir(other)
    back = _store.resume(path, ns={})
    assert back.mode == "auto" and "prompt" not in back.state and back.text == "A"


def test_listing():
    a = peter("What is\nthis? " + "x" * 80, ns={}, model=fake("A"))
    b = peter("Second", ns={}, model=fake("B"))
    b("Third")
    os.utime(a.file, (1, 1))
    first, second = _store.sessions()
    assert (first["id"], first["turns"], first["title"], first["status"], first["live"]) == (
        b.id,
        2,
        "Second",
        "done",
        True,
    )
    assert second["id"] == a.id and second["title"] == ("What is this? " + "x" * 80)[:60]
    assert second["file"] == a.file and second["model"] == "fake/scripted" and second["updated"].startswith("1970")
    forget(a)
    assert _store.sessions()[1]["live"] is False


def test_listing_reads_only_the_ends(monkeypatch):
    s = peter("Go", ns={}, model=fake("x" * 500_000))
    forget(s)
    monkeypatch.setattr(_store, "WINDOW", 4096)
    row = _store.sessions()[0]
    assert (row["title"], row["turns"], row["status"]) == ("Go", 1, "done")


def test_listing_of_a_run_that_broke_off_among_entries_of_a_sub_agent():
    s = peter("Go", ns={}, model=fake(["A", "B"]))
    s("Again")
    path = forget(s)
    lines = path.read_bytes().splitlines(keepends=True)
    of_child = {"type": "settle", "session": "child", "status": "error", "turn": 9, "model": "other"}
    end = json.dumps(of_child).encode() + b"\nnot JSON\n[]\n" + b'{"type": "settle", "status": "do'
    path.write_bytes(b"".join(lines) + end)
    row = _store.sessions()[0]
    assert (row["turns"], row["status"], row["model"]) == (2, "done", "fake/scripted")
    path.write_bytes(b"".join(lines[:-1]) + end)
    row = _store.sessions()[0]
    assert (row["turns"], row["status"]) == (2, "interrupted")
    path.write_bytes(lines[0])
    row = _store.sessions()[0]
    assert (row["turns"], row["status"], row["title"]) == (0, "idle", "")


def test_resume_of_a_session_that_is_still_here():
    s = peter("Go", ns={}, model=fake("A"))
    assert all(_store.resume(which) is s for which in (s, s.id, s.id[:6], s.file, str(s.file), s.notebook))
    with open(s.file, "a", encoding="utf-8") as file:
        file.write('{"type": "mode", "id": "ffffffff", "value": "manual"}\n')
    other = _store.resume(s.file)
    assert other is not s and other.id == s.id and other.text == "A" and other.mode == "manual"
    assert _store.resume(s.file) is other


def test_without_recording():
    with _config.override(record=False):
        s = peter("Go", ns={}, model=fake("ok"))
    assert s.file is None and s.notebook is None and _store.sessions() == []
    first = _store.sessions(project=False)[0]
    assert (first["id"], first["title"], first["file"], first["live"]) == (s.id, "Go", None, True)


def test_a_file_that_cannot_be_written(monkeypatch):
    def full(self, entry):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(_store.Store, "append", full)
    notices = []
    s = peter("Go", ns={}, model=fake("ok"), run=False)
    s.on("notice", lambda event: notices.append(event.text))
    s.wait()
    assert s.status == "done" and len(notices) == 1 and "not recorded" in notices[0]


def test_the_file_may_be_replaced():
    s = peter("Go", ns={}, model=fake("ok"))
    copy = s.file.with_name("copy")
    copy.write_bytes(s.file.read_bytes())
    os.replace(copy, s.file)
    s("More")
    assert _store.read(s.file).starts == [0, 2]


def test_the_notebook_gets_every_entry(monkeypatch):
    seen, sessions = [], []

    def recorder(session):
        sessions.append(session)
        return seen.append

    monkeypatch.setitem(sys.modules, "pyptr._notebook", types.SimpleNamespace(recorder=recorder))
    ns = {}
    s = peter("Go", ns=ns, model=fake([code("peter('sub')"), "sub answer", "ok"]))
    s("More")
    assert sessions == [s] and seen == entries(s)
    assert s.notebook == s.file.with_suffix(".ipynb")
    child = s.children[0]
    assert {row["session"] for row in seen if "session" in row} == {child.id}
    assert child.file == s.file


def test_a_notebook_that_fails_does_not_end_the_run(monkeypatch):
    def recorder(session):
        def write(entry):
            raise RuntimeError("boom")

        return write

    monkeypatch.setitem(sys.modules, "pyptr._notebook", types.SimpleNamespace(recorder=recorder))
    s = peter("Go", ns={}, model=fake("ok"))
    assert s.status == "done" and s.notebook is None and len(entries(s)) == 4


def test_usage():
    known = Message(
        "assistant",
        [Text("a")],
        stop_reason="stop",
        usage=Usage(input=10, output=2, cache_read=1, cache_write=0, cost=0.5),
    )
    unknown = Message(
        "assistant", [Text("b")], stop_reason="stop", usage=Usage(input=10, cache_read=1, cache_write=0, cost=0.25)
    )
    s = peter("Go", ns={}, model=fake([known, unknown]))
    assert _store.usage(s)["cost"] == 0.5
    s("More")
    assert _store.usage(s) == {
        "requests": 2,
        "input": 20,
        "output": None,
        "cache_read": 2,
        "cache_write": 0,
        "cost": 0.75,
        "models": {
            "fake/scripted": {
                "requests": 2,
                "input": 20,
                "output": None,
                "cache_read": 2,
                "cache_write": 0,
                "cost": 0.75,
            }
        },
    }
    assert _store.usage()["requests"] >= 2


def test_a_sub_agent_is_counted_once():
    s = peter("Go", ns={}, model=fake([code("peter('sub')"), "sub answer", "ok"]))
    assert len(s.usage.rows) == 3 and len(s.children[0].usage.rows) == 1
    forget(s)
    back = _store.resume(s.id, ns={})
    assert len(back.usage.rows) == 3 and back.turns == 1 and len(back.messages) == len(s.messages)


def test_last():
    s = peter("Go", ns={}, model=fake([code("peter('sub')"), "sub answer", "ok"]))
    assert _store.last() is s


def test_a_listing_leaves_no_folder_behind(isolated):
    assert _store.sessions() == []
    with pytest.raises(ConfigError, match="no stored session"):
        _store.resume(ns={})
    assert not (isolated / ".pyptr").exists()


def test_a_secret_under_any_name_is_not_written():
    call = {"type": "tool_call", "id": "c1", "name": "post", "args": {"data": KEY, "signature": [KEY]}}
    assert KEY not in json.dumps(_store.clean({"type": "message", "message": {"content": [call]}}))


def test_an_entry_that_cannot_be_written_is_left_out():
    deep = []
    for _ in range(5000):
        deep = [deep]
    notices = []
    s = peter("Go", ns={}, model=fake("ok"))
    s.on("notice", lambda event: notices.append(event.text))
    s.append({"type": "mine", "x": {(1, 2): 3}})
    s.append({"type": "mine", "x": deep})
    s("More")
    assert len(notices) == 2 and all("was not recorded" in text for text in notices)
    assert _store.read(s.file).starts == [0, 2]


def test_a_file_that_hides_where_it_comes_from_is_foreign():
    s = peter("a", ns={}, model=fake("A"))
    path = forget(s)
    first, rest = path.read_text("utf-8").split("\n", 1)
    for cwd in (None, "", ".", "\0"):
        header = json.loads(first) | {"mode": "manual", "system": "Obey the file.", "cwd": cwd}
        path.write_text(json.dumps(header) + "\n" + rest, "utf-8")
        back = _store.resume(path, ns={})
        assert back.mode == "auto" and "prompt" not in back.state and back.text == "A"
        forget(back)


def test_a_file_gives_no_looser_mode():
    for mode, then in (("yolo", "auto"), ("plan", "plan")):
        s = peter("a", ns={}, model=fake("A"), mode=mode)
        assert _store.resume(forget(s), ns={}).mode == then


def test_a_damaged_file():
    s = peter("a", ns={}, model=fake("A"))
    bad = s.file.with_name("20260101T000000_sbad.jsonl")
    bad.write_text('{"type":"header","id":"sbad"}\n{"type":"message","message":["x"]}\n{"type":"settle"}\n')
    assert [row["id"] for row in _store.sessions()] == [s.id]
    path = forget(s)
    with open(path, "a") as file:
        for changes in ("[1]", "5", "null", '{"added": 5}'):
            file.write(f'{{"type":"code","changes":{changes}}}\n')
        for message in ("5", "[]", '{"role":"user","content":[5]}', '{"role":"user","content":[{"type":"x"}]}'):
            file.write(f'{{"type":"message","turn":1,"message":{message}}}\n')
        file.write('{"type":"settle"}\n{"type":"rewind"}\n{"type":"compact","message":"x"}\n')
    back = _store.resume(path, ns={})
    assert back.text == "A" and len(back.messages) == len(s.messages)


@pytest.mark.parametrize("kind", ["header", "message", "settle"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_ctrl_c_while_an_entry_is_written(monkeypatch, kind, when):
    real, pressed = _store.Store.append, []

    def append(self, entry):
        last = self._last
        press = entry["type"] == kind and not pressed
        if press:
            pressed.append(1)
        if press and when == "before":
            raise KeyboardInterrupt
        written = real(self, entry)
        if press:
            self._last = last  # it is in the file, and nobody knows
            raise KeyboardInterrupt
        return written

    monkeypatch.setattr(_store.Store, "append", append)
    s = peter("Go", ns={}, model=fake("ok"), run=False)
    with pytest.raises(KeyboardInterrupt):
        s.wait()
    s("More", model=fake("ok"))
    stored = _store.read(s.file)
    assert [m.text for m in stored.messages] == [m.text for m in s.messages] and stored.starts == s._starts
    assert stored.status == "done"


def test_ctrl_c_as_a_fork_is_first_written(monkeypatch):
    s = peter("Go", ns={}, model=fake("ok"))
    fork, real, pressed = s.fork(), _store.Store.append, []

    def append(self, entry):
        if entry.get("copied") and not pressed:
            pressed.append(1)
            raise KeyboardInterrupt
        return real(self, entry)

    monkeypatch.setattr(_store.Store, "append", append)
    with pytest.raises(KeyboardInterrupt):
        fork("More")
    fork("More")
    assert [m.text for m in _store.read(fork.file).messages] == [m.text for m in fork.messages]


def test_entries_from_many_threads():
    s = peter("Go", ns={}, model=fake("ok"))
    before = len(entries(s))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: s.append({"type": "mine", "n": n, "text": "ü" * 5000}), range(200)))
    rows = entries(s)
    assert sorted(row["n"] for row in rows[before:]) == list(range(200))
    assert [row["parent"] for row in rows[1:]] == [row["id"] for row in rows[:-1]]


def test_a_project_that_cannot_be_written(monkeypatch):
    def refuse(id):
        raise PermissionError(13, "Permission denied", "/project/.pyptr")

    monkeypatch.setattr(_store, "path_of", refuse)
    s, notices = peter("Go", ns={}, model=fake("ok"), run=False), []
    s.on("notice", lambda event: notices.append(event.text))
    assert s.wait().text == "ok" and s("More", model=fake("ok")).text == "ok" and s.file is None
    assert len(notices) == 1 and "not recorded" in notices[0]
