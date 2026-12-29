"""The chat driven in a pseudo-terminal. Run: python -m pytest -p no:cacheprovider test_console.py"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from ptyterm import BACKSPACE, CTRL_C, CTRL_D, CTRL_L, CTRL_U, CTRL_Z, ENTER, ESC, LEFT, TAB, UP, Term, Tmux, paste

HERE = Path(__file__).parent
CHAT = [sys.executable, str(HERE / "chat.py")]


def chat(**kwargs: object) -> Term:
    return Term(CHAT, **kwargs).wait("peter>")


def test_answer_streams_above_a_steady_input_line():
    seen = []

    def check(t: Term) -> None:
        if "peter> my draft" in t.text or seen:
            seen.append(sum(row == "peter> my draft" for row in t.rows))

    with chat(each_frame=check) as t:
        t.send("demo", ENTER).wait("python 0s").send("my draft").wait("my draft").wait("done · fake/model")
        assert len(seen) > 40 and set(seen) == {1}  # in every frame, once
        rows = t.transcript.split("\n")
        assert [r for r in rows if r.startswith("    row")] == [f"    row {i}" for i in range(4)]
        for once in ("  What I found", "  • the second item", "  def mean(x):", "  I will compute it."):
            assert rows.count(once) == 1
        assert not any("▌" in row for row in rows)


@pytest.mark.parametrize("cols, row", [(50, "  terminal, so it shows how a row is held until it"),
                                       (120, "  shows how a row is held until it is complete.")])
def test_rows_wrap_between_words_at_the_real_width(cols, row):
    with chat(cols=cols) as t:
        t.send("demo", ENTER).wait("done ·")
        assert row in t.rows, t.text


def test_enter_steers_and_tab_queues():
    with chat() as t:
        t.send("demo", ENTER).wait("python 0s").send("use the median", ENTER)
        t.wait("steer> use the median", "1 steer queued")
        t.send("then plot", TAB).wait("next> then plot", "1 follow-up queued")
        t.wait("You said: then plot").wait("▌", gone=True)
        order = [t.transcript.index(s) for s in ("steer> use the median", "What I found", "You told me: use the median",
                                                 "peter> then plot", "You said: then plot")]
        assert order == sorted(order)
        assert t.transcript.count("steer> use the median") == 1


def test_up_takes_back_the_newest_message():
    with chat() as t:
        t.send("sleep", ENTER).wait("python 0s").send("one", ENTER, "two", TAB).wait("1 follow-up queued")
        t.send(UP).wait("taken back · two", "peter> two").send(CTRL_U, UP).wait("peter> one")
        assert "queued" not in t.rows[-2]


@pytest.mark.parametrize("scene", ["spin", "sleep", "net", "child", "swallow"])
def test_ctrl_c_stops_the_run_and_keeps_the_draft(scene):
    with chat() as t:
        t.send(scene, ENTER).wait("▌").send("a steer", ENTER, "half a thought").wait("peter> half a thought")
        t.pump(0.5).send(CTRL_C).wait("stopped · the session is kept", "kept in history ↑ · a steer")
        t.wait("▌", gone=True).at("peter> half a thought")
        t.send(CTRL_U, "hello", ENTER).wait("You said: hello")
        assert "Never shown" not in t.transcript


def test_ctrl_c_at_any_moment():
    with chat() as t:
        for n in range(20):
            t.send("demo", ENTER).wait("▌").pump(0.13 * n).send(CTRL_C, CTRL_C).at("peter>").wait("▌", gone=True)
            t.send(CTRL_L)
        t.send("hello", ENTER).wait("You said: hello", "done ·")


def test_a_signal_without_effect_is_sent_again():
    code = """
import chat, composer
handler, seen = composer.Composer._sigint, []
composer.Composer._sigint = lambda self, *_: seen.append(1) if len(seen) == 0 else handler(self)
chat.peter({"__name__": "__main__"})
"""
    with Term([sys.executable, "-c", code], env={"PYTHONPATH": str(HERE)}) as t:
        t.at("peter>").send("sleep", ENTER).wait("python 0s").send(CTRL_C).wait("stopped", timeout=20)


def test_a_message_sent_after_ctrl_c_is_the_next_prompt():
    with chat() as t:
        t.send("slow", ENTER).wait("python 0s").send(CTRL_C, "hello", ENTER).wait("stopped", "You said: hello")


def test_a_stopped_answer_keeps_its_last_line():
    with chat() as t:
        t.send("demo", ENTER).wait("What I found", "This sentence").send(CTRL_C).wait("stopped", "This sentence")


def test_ctrl_c_in_two_runs_in_a_row():
    with chat() as t:
        for scene in ("sleep", "spin", "net"):
            t.send(scene, ENTER).wait("▌").send(CTRL_C).wait("▌", gone=True, timeout=5)


def test_a_draft_never_answers_an_approval():
    with chat() as t:
        t.send("ask", ENTER).wait("python 0s").send("y").wait("question waiting")
        t.wait("Allow python?", "draft kept").at("  ›")
        t.send("maybe", ENTER).wait("not an answer").send("n", ENTER).wait("not run · you denied it").at("peter> y")


def test_ctrl_c_at_an_approval_stops_the_run():
    with chat() as t:
        t.send("ask", ENTER).wait("Allow python?").send(CTRL_C).wait("stopped")
        t.send("hello", ENTER).wait("You said: hello")


def test_completion_only_after_a_trigger():
    with chat() as t:
        for typed, shown in [("fi", "fi"), ("/he", "/help"), ("see @fi", "see @fit"), ("$pl", "$plots"),
                             ("!len(fi", "!len(fit"), ("!df.app", "!df.append")]:
            t.send(typed, TAB).at(f"peter> {shown}").pump(0.2).at(f"peter> {shown}").send(CTRL_U).at("peter>")
        t.send("/mo", TAB).wait("mode", "model").send(TAB, TAB).at("peter> /model")
        t.send(ENTER).pump(0.2).at("peter> /model")  # Enter took the choice and sent nothing


def test_paste_is_one_draft():
    with chat() as t:
        t.send(paste("line one\r\nline two\n\x03end")).wait("line one", "line two", "end").pump(0.3)
        assert "ctrl-c again leaves" not in t.text and "You said" not in t.text
        t.send(ENTER).wait("You said").wait("done")
        assert t.transcript.count("peter> line one\n       line two") == 1
        t.send(UP).at("       ^Cend")
        t.send(CTRL_U)


def test_pasted_escape_codes_stay_text():
    with chat() as t:
        t.send(paste("a\x1b[31mred"), ENTER).wait("You said", "done ·")
        assert "peter> a<U+001B>[31mred" in t.text and b"\x1b[31m" not in t.raw


def test_newline_keys():
    with chat() as t:
        t.send("!if 1:\\", ENTER, TAB, "print(6 * 7)").at("           print(6 * 7)").send(ENTER).wait("    42", "done")
        t.send("a\\", ENTER, "b", ESC + ENTER, "c").wait("       c").send(ENTER).wait("You said")
        assert "peter> a\n       b\n       c" in t.transcript


def test_wide_characters():
    with chat() as t:
        t.send("中文🎉é").wait("中文").pump(0.2)
        assert t.cursor[1] == 7 + 2 + 2 + 2 + 1
        t.send(LEFT, LEFT, BACKSPACE).wait("文", gone=True)
        assert t.cursor[1] == 9


def test_long_draft_wraps():
    with chat(cols=40) as t:
        t.send("word " * 20).pump(0.5)
        assert t.cursor[0] - next(i for i, r in enumerate(t.rows) if r.startswith("peter>")) == 3


def test_leave():
    with chat() as t:
        t.send(CTRL_C).wait("ctrl-c again leaves").send(CTRL_C)
        assert t.exit_status() == 0
    with chat() as t:
        t.send(CTRL_D)
        assert t.exit_status() == 0
    with chat() as t:
        t.send("/exit", ENTER)
        assert t.exit_status() == 0


def test_agent_code_reads_input_and_debugs():
    with chat() as t:
        t.send("input", ENTER).wait("›").send("Ada", ENTER).wait("hello Ada").wait("done")
        t.send("key", ENTER).at("  ›").send("hunter22").at("  › ********").send(ENTER).wait("    8").wait("done")
        assert b"hunter" not in t.raw
        t.send("debug", ENTER).wait("(Pdb)").send("y\n").wait("41").send("c\n").wait("y is 41").wait("done")
        t.send("hello", ENTER).wait("You said: hello")


def test_flood():
    with chat() as t:
        t.send("flood", ENTER, "draft").wait("done", timeout=120).at("peter> draft")
        rows = [r for r in t.transcript.split("\n") if r.startswith("    line")]
        assert rows == [f"    line {i}" for i in range(20000)]


def test_progress_bar_is_one_row():
    with chat() as t:
        t.send("bar", ENTER).wait("50%").wait("    done").wait("▌", gone=True)
        assert "%" not in t.transcript


def test_no_color():
    with chat(env={"NO_COLOR": "1"}) as t:
        t.send("demo", ENTER).wait("done · fake")
        codes = {c for sgr in re.findall(rb"\x1b\[([\d;]*)m", t.raw) for c in sgr.split(b";")}
        assert codes <= {b"", b"0", b"1", b"2", b"3", b"4"}


def test_dumb_terminal():
    with Term(CHAT, env={"TERM": "dumb"}) as t:
        t.wait("peter>").send("ask\n").wait("Allow python?").send("y\n").wait("done").send("/exit\n")
        assert t.exit_status() == 0
        assert b"\x1b" not in t.raw


def test_pipe():
    run = subprocess.run(CHAT, input="ask\ny\ninput\nAda\nhello\n", capture_output=True, text=True, timeout=120)
    assert run.returncode == 0 and "\x1b" not in run.stdout and not run.stderr
    assert "hello Ada" in run.stdout and "You said: hello" in run.stdout


IPYTHON = ["-q", "-m", "IPython", "--no-banner"]


@pytest.mark.parametrize("repl", [["-q"], [*IPYTHON, "--simple-prompt"], IPYTHON], ids=["python", "simple", "ipython"])
def test_from_a_repl(repl, tmp_path):
    prompt = "In [{}]:" if "IPython" in repl else ">>>"
    env = {"PYTHONPATH": str(HERE), "PYTHON_HISTORY": str(tmp_path / "history"), "HOME": str(tmp_path)}
    with Term([sys.executable, *repl], env=env) as t:
        t.at(prompt.format(1)).send("from chat import peter; fitted = 7", ENTER).pump(1).at(prompt.format(2))
        t.send("peter()", ENTER).at("peter>").send("!fit", TAB).wait("!fitted").send("; answer = fitted * 6", ENTER)
        t.wait("done").send("sleep", ENTER).wait("python 0s").send("draft", CTRL_C).wait("stopped").at("peter> draft")
        t.send(CTRL_U, "/exit", ENTER).at(prompt.format(3)).pump(0.5)
        t.send("answer", ENTER).wait("42").at(prompt.format(4))
        t.send("peter()", ENTER).at("peter>").send("again", ENTER).wait("You said: again")


def test_output_between_prompts_goes_above_the_input_line():
    with chat() as t:
        t.send("!import threading; threading.Timer(1, print, ['a late line']).start()", ENTER).wait("done")
        t.send("draft").wait("    a late line", "peter> draft")


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux, which wraps rows again on a resize as terminals do")
@pytest.mark.parametrize("first", ["C-u", "C-l"])
def test_resize(first):
    with Tmux(CHAT, 100, 20) as t:
        t.wait("peter>").send(first).send("demo", "Enter").wait("row 1")
        t.send("-l", "a draft that wraps in a narrow terminal").wait("narrow")
        for cols, rows in ((60, 20), (40, 12), (110, 30), (50, 15), (100, 20)):
            t.resize(cols, rows)
            time.sleep(0.6)
            assert t.text.count("peter> a draft") == 1 and t.text.count("▌") <= 1
        t.wait("done ·")
        assert t.transcript.count("▌") == 0 and [f"row {i}" in t.transcript for i in range(4)] == [True] * 4


def test_suspend_and_return():
    with Term(["/bin/sh", "-i"], env={"PS1": "sh> "}) as t:
        t.at("sh>").send(" ".join(CHAT), ENTER).at("peter>").send("half").at("peter> half").send(CTRL_Z).at("sh>")
        t.send("echo $((6 * 7))", ENTER).wait("\n42").send("fg", ENTER).at("peter> half")


def test_typed_during_the_start_is_kept():
    with Term(CHAT) as t:
        t.send("early words").wait("peter> early words")
