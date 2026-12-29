"""The evaluator in a real terminal: the plain REPL, a script, and IPython."""

import os
import re
import signal
import sys
import time

import pytest

pexpect = pytest.importorskip("pexpect")
HERE = os.path.dirname(os.path.abspath(__file__))

signal.signal(signal.SIGINT, signal.default_int_handler)  # a shell starts background jobs with SIGINT ignored
SETUP = f"import sys; sys.path.insert(0, {HERE!r}); from evaluate import evaluate"


def start(*args):
    child = pexpect.spawn(
        sys.executable,
        list(args),
        encoding="utf-8",
        timeout=30,
        env={**os.environ, "TERM": "dumb", "PYTHON_BASIC_REPL": "1", "NO_COLOR": "1"},
        dimensions=(50, 200),
    )
    return child


def ask(child, line, prompt):
    child.sendline(line)
    child.expect_exact(line[-30:])
    child.expect(prompt)
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", child.before).replace("\r", "").strip()


@pytest.mark.parametrize(
    "args, prompt",
    [(["-q"], ">>> "), (["-m", "IPython", "--simple-prompt", "--no-banner", "--quick"], r"In \[\d+\]: ")],
)
def test_repl(args, prompt):
    child = start(*args)
    child.expect(prompt)
    ask(child, SETUP, prompt)
    assert "'hi\\n'" in ask(child, "r = evaluate('print(\"hi\")\\nz = 5', globals()); print(r.outputs, z)", prompt)
    # nothing reaches the terminal, and a child process does not read the keyboard
    out = ask(
        child, "r = evaluate('import subprocess\\nsubprocess.run(\"echo one; cat\", shell=True);', globals())", prompt
    )
    assert "one" not in out
    assert "one" in ask(child, "print(r.outputs)", prompt)
    assert "EOFError" in ask(child, "print(evaluate('input()', globals()).outputs)", prompt)
    assert "error" in ask(child, "print(evaluate('quit()', globals()).status)", prompt)
    if "IPython" in args:
        assert "shell" in ask(child, "print(evaluate('!echo shell', globals()).outputs)", prompt)
    # Ctrl-C
    child.sendline(
        "r = evaluate('print(6 * 7)\\nimport time\\ntime.sleep(20)', globals(), emit=lambda o: print(o)); print('status', r.status)"
    )
    child.expect("'text': '42'")  # what emit() prints reaches the user while the code runs
    time.sleep(0.3)
    child.sendintr()
    child.expect("status interrupt")
    child.expect(prompt)
    assert "44" in ask(child, "print(43 + 1)", prompt)
    child.sendline("exit()")
    child.expect(pexpect.EOF)


def test_ctrl_c_in_await(tmp_path):
    script = tmp_path / "s.py"
    script.write_text(
        SETUP
        + "\nr = evaluate('import asyncio\\nprint(6 * 7)\\nawait asyncio.sleep(20)', globals(), emit=lambda o: print('ready', flush=True))\nprint('status', r.status, evaluate('await asyncio.sleep(0, 7)', globals()).outputs)"
    )
    child = start(str(script))
    child.expect("ready")
    time.sleep(0.3)
    child.sendintr()
    child.expect("status interrupt .*'7'")
    child.expect(pexpect.EOF)
