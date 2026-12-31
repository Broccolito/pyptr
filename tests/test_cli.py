"""The `pyptr` command, as a shell or another program starts it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pyptr import _config, cli

LONG = 110  # seconds: only a command that hangs gets there


def run(*words, stdin="", first=""):
    """Run the command in a process of its own; `first` is code that runs before it."""
    start = [sys.executable, "-m", "pyptr"]
    if first:
        start = [sys.executable, "-c", f"import sys, pyptr\n{first}\nfrom pyptr.cli import main\nsys.exit(main())"]
    env = os.environ | {"PATH": "/usr/bin:/bin"}  # where no claude or codex is
    return subprocess.run([*start, *words], input=stdin, capture_output=True, text=True, timeout=LONG, env=env)


def with_model(*script):
    """Code that makes a scripted model the default one."""
    return (
        f"from pyptr import _providers\nreal, model = _providers.resolve, pyptr.fake({list(script)!r})\n"
        "_providers.resolve = lambda ref=None, **how: real(model if ref is None else ref, **how)"
    )


def test_version_and_help():
    import pyptr

    assert run("--version").stdout == f"pyptr {pyptr.__version__}\n"
    shown = run("--help").stdout
    assert all(word in shown for word in ("setup", "models", "providers", "mcp", "--json"))
    done = run("mcp", "--help")
    assert done.returncode == 0 and "usage: pyptr mcp" in done.stdout


@pytest.mark.parametrize("words", [("mcp", "x"), ("nosuch",), ("--nosuch",)])
def test_wrong_words(words):
    done = run(*words)
    assert done.returncode == 2 and done.stderr and not done.stdout and "Traceback" not in done.stderr


def test_a_prompt_from_a_pipe(isolated):
    write = {"name": "python", "args": {"code": "class A: pass\nx = A()\nopen('a.txt', 'w').close()\nprint(__name__)"}}
    done = run(stdin="Go", first=with_model(write, "The answer."))
    assert (done.returncode, done.stdout, done.stderr) == (0, "The answer.\n", "")
    assert (isolated / "a.txt").exists() and list(isolated.glob(".pyptr/sessions/*.jsonl"))


def test_messages_name_the_command_of_the_shell(monkeypatch, capsys):
    from pyptr import _errors, _setup

    def refuse(*args, **options):
        raise _errors.SetupError("No model is set up. Run pyptr.setup().", hint='Or pyptr.setup("groq", ack=True).')

    monkeypatch.setattr(_setup, "setup", refuse)
    assert cli.main(["setup"]) == 1
    assert capsys.readouterr().err == "No model is set up. Run pyptr setup.\nOr pyptr setup groq --ack.\n"
    monkeypatch.setattr(_setup, "setup", lambda *args, **options: 'To change it: pyptr.setup("groq/m")')
    assert cli.main(["setup", "groq"]) == 0
    assert capsys.readouterr().out == "To change it: pyptr setup groq/m\n"
    assert cli.main(["providers"]) == 0
    listed = capsys.readouterr().out
    assert "pyptr setup groq" in listed and "pyptr.setup(" not in listed


def test_events_as_json():
    done = run("--json", stdin="Go", first=with_model({"name": "python", "args": {"code": "1 + 1"}}, "Two."))
    events = [json.loads(line) for line in done.stdout.splitlines()]
    kinds = [event["type"] for event in events]
    assert done.returncode == 0 and {"run_start", "tool_end", "text", "run_end"} <= set(kinds)
    assert "Two." in "".join(event["data"].get("delta", "") for event in events if event["type"] == "text")


def test_without_a_prompt():
    done = run()
    assert done.returncode == 2 and "no prompt on standard input" in done.stderr


def test_an_error_is_a_line():
    done = run(stdin="Go")
    assert done.returncode == 1 and "Traceback" not in done.stderr and "setup" in done.stderr and not done.stdout


def test_the_chat_on_a_terminal(monkeypatch):
    from pyptr import _gateway

    seen = []
    monkeypatch.setitem(sys.modules, "__main__", sys.modules["__main__"])  # and sys.path: the command changes both
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(_gateway, "peter", lambda *given, **options: seen.append((given, options["ns"]["__name__"])))
    assert cli.main([]) == 0 and seen == [((), "__main__")]


def test_setup(isolated, monkeypatch, capsys):
    from pyptr import _setup

    calls = []

    class Result(str):
        def __bool__(self):
            return self == "Ready."

    monkeypatch.setattr(_setup, "setup", lambda name, **how: calls.append((name, how)) or Result("Ready."))
    assert cli.main(["setup", "openai", "--key", "key.txt", "--ack"]) == 0
    assert (
        calls == [("openai", {"key": Path("key.txt"), "url": None, "ack": True})]
        and capsys.readouterr().out == "Ready.\n"
    )
    monkeypatch.setattr(_setup, "setup", lambda name, **how: Result("Not ready."))
    assert cli.main(["setup"]) == 1


def test_a_setup_that_needs_an_answer_says_what_to_run():
    done = run("setup", "openai", "--ack")
    assert done.returncode == 1 and "Run: pyptr setup openai --key <file> --ack" in done.stderr
    assert not _config.consent("openai")


def test_models_and_providers():
    found = run("models", "anthropic").stdout.split()
    assert found and all(ref.startswith("anthropic/") for ref in found)
    rows = run("providers").stdout.splitlines()
    assert any(row.startswith("anthropic ") for row in rows) and all(len(row.split()) >= 2 for row in rows)


def test_no_model_is_said(capsys):
    assert cli.main(["models", "nosuch"]) == 1
    said = capsys.readouterr()
    assert not said.out and said.err == "No model found for nosuch. The providers: pyptr providers\n"


def test_a_reader_that_ends_early():
    command = f"{sys.executable} -m pyptr models | head -1"
    done = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=LONG, env=os.environ)
    assert len(done.stdout.splitlines()) == 1 and "Traceback" not in done.stderr and "Exception" not in done.stderr


def test_the_chat_in_a_real_terminal(isolated):
    ptyterm = pytest.importorskip("ptyterm")  # not on Windows
    write = {"name": "python", "args": {"code": "x = 41 + 1"}}
    first = with_model(write, "The answer.")
    start = f"import sys, pyptr\n{first}\nfrom pyptr.cli import main\nsys.exit(main())"
    with ptyterm.Term([sys.executable, "-c", start], env={"PATH": "/usr/bin:/bin"}) as t:
        t.wait("peter>").send("Go", ptyterm.ENTER).wait("The answer.")
        t.wait("peter>").send("!x", ptyterm.ENTER).wait("42")
        t.send("/quit", ptyterm.ENTER)
        assert t.exit_status() == 0


@pytest.mark.parametrize("words", [(), ("--json",)])
def test_text_in_another_encoding(words, monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "latin-1")
    done = run(*words, stdin="caf\xe9", first=with_model("Done \u2713 \udcff."))
    assert done.returncode == 0 and "Done" in done.stdout and not done.stderr


def test_events_do_not_hold_the_objects():
    ret = {"name": "python", "args": {"code": "import numpy as np\npeter.ret(np.arange(9))\nnp.arange(3)"}}
    done = run("--json", stdin="Go", first=with_model(ret, "Two."))
    results = [
        event["data"]["result"] for event in map(json.loads, done.stdout.splitlines()) if event["type"] == "tool_end"
    ]
    assert done.returncode == 0 and len(results) == 1 and "value" not in results[0]
    assert "array([0, 1, 2])" in results[0]["content"][0]["text"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="the folder would be writable")
def test_settings_that_cannot_be_written(isolated, capsys):
    home = _config.home()
    home.mkdir()
    home.chmod(0o500)
    try:
        assert cli.main(["setup", "claude-code", "--ack"]) == 1
    finally:
        home.chmod(0o700)
    assert capsys.readouterr().err == (
        f"Cannot write {home / 'settings.json'}: Permission denied.\nSet PYPTR_HOME to a folder you can write.\n"
    )


def test_the_command_that_agent_code_starts_cannot_give_consent(monkeypatch):
    monkeypatch.setenv(_config.AGENT_ENV, "1")
    done = run("setup", "claude-code", "--ack")
    assert done.returncode == 1 and "Code that the model runs cannot use" in done.stderr
    assert not _config.consent("claude-code")


def test_a_key_file_that_is_not_there():
    done = run("setup", "openai", "--key", "nofile", "--ack")
    assert done.returncode == 1 and done.stderr == "There is no file at that path.\n"
