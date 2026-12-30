"""The `pyptr` command."""

from __future__ import annotations

import io
import os
import re
import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from argparse import Namespace

MCP_TEXT = """\
usage: pyptr mcp

The MCP server that Claude Code, Codex and other agents start to work in your Python session. They speak to it on its
standard input and output. In the session, pyptr.serve() lets them in."""


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command.

    Args:
        argv: The words after `pyptr`. The default is those of this process.

    Returns:
        The exit code: 0, 1 when it did not work, 2 for wrong words, 130 after Ctrl-C.
    """
    words = list(sys.argv[1:] if argv is None else argv)
    if words[:1] == ["mcp"]:
        if set(words[1:]) & {"-h", "--help"}:
            print(MCP_TEXT)
            return 0
        from ._mcp import bridge

        return bridge.main(words[1:])
    from ._errors import PyptrError

    given = _parser().parse_args(words)
    for stream in (sys.stdin, sys.stdout, sys.stderr):  # a file in another encoding is no reason to stop
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")
    try:
        code = int(given.do(given))
        sys.stdout.flush()
        return code
    except PyptrError as error:
        print(_in_shell(str(error)), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:  # `| head` has read enough
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        return 0


def _in_shell(text: str) -> str:
    """A message for Python with the command of the shell: `pyptr.setup("groq", ack=True)` is `pyptr setup groq --ack`."""

    def command(call: re.Match[str]) -> str:
        words = re.sub(r"(\w+)=(True)?", r"--\1 ", call[2]).replace(",", " ").replace('"', "")
        return " ".join(["pyptr", call[1], *words.split()])

    return re.sub(r"pyptr\.(setup|models|providers)\(([^()]*)\)", command, text)


def _parser() -> Any:
    import argparse

    from . import __version__

    parser = argparse.ArgumentParser(
        "pyptr",
        description="A coding agent inside Python. Alone it opens the chat; with a prompt on standard input it prints "
        "the answer.",
    )
    parser.add_argument("--version", action="version", version=f"pyptr {__version__}")
    parser.add_argument("--json", action="store_true", help="with a piped prompt: print each event as a line of JSON")
    parser.set_defaults(do=_peter)
    commands = parser.add_subparsers(metavar="command")
    setup = commands.add_parser("setup", help="set up a provider or the default model")
    setup.add_argument(
        "provider", nargs="?", help="such as anthropic, openai/gpt-6.2-sol or jev; alone it shows a list"
    )
    setup.add_argument("--key", metavar="FILE", help="the file that holds the API key")
    setup.add_argument("--url", metavar="ADDRESS", help="the address of the provider, or the AWS region")
    setup.add_argument("--ack", action="store_true", help="you allow sending prompts and session context to it")
    setup.set_defaults(do=_setup)
    models = commands.add_parser("models", help="list the models")
    models.add_argument("provider", nargs="?", help="only of this provider, or with this text in the name")
    models.add_argument("--refresh", action="store_true", help="fetch the list anew")
    models.set_defaults(do=_models)
    providers = commands.add_parser("providers", help="list the providers and which are ready")
    providers.add_argument("--check", action="store_true", help="ask each one whether it takes your key")
    providers.set_defaults(do=_providers)
    commands.add_parser("mcp", help="the MCP server that other agents start")  # for the help: main() runs it
    return parser


def _peter(given: Namespace) -> int:
    from types import ModuleType

    from ._gateway import peter

    sys.path.append("")  # the working directory; last, so that no file of it takes the place of a library
    sys.modules["__main__"] = fresh = ModuleType("__main__")  # so that objects of classes made here can be pickled
    ns = vars(fresh)
    if sys.stdin.isatty():
        peter(ns=ns)
        return 0
    prompt = sys.stdin.read()
    if not prompt.strip():
        print('There is no prompt on standard input: echo "Describe data.csv" | pyptr', file=sys.stderr)
        return 2
    if given.json:
        import json
        from dataclasses import replace

        from ._store import clean
        from ._types import to_json

        for event in peter.stream(prompt, ns=ns):
            if "result" in event.data:  # its value is the object itself
                event.data["result"] = replace(event.data["result"], value=None)
            print(json.dumps(clean(to_json(event)), default=str), flush=True)
        return 0
    from ._redact import redact

    print(redact(peter(prompt, ns=ns).text))
    return 0


def _setup(given: Namespace) -> int:
    from pathlib import Path

    from ._setup import setup

    result = setup(given.provider, key=given.key and Path(given.key), url=given.url, ack=given.ack)
    print(_in_shell(str(result)))
    return 0 if result else 1


def _models(given: Namespace) -> int:
    from ._providers import models

    found = models(given.provider, refresh=given.refresh)
    for model in found:
        print(model.ref)
    if not found:
        print(f"No model found for {given.provider}. The providers: pyptr providers", file=sys.stderr)
    return 0 if found else 1


def _providers(given: Namespace) -> int:
    from ._providers import providers

    for row in providers(check=given.check):
        print(f"{row['name']:<14} {'ready' if row['ready'] else '-':<6} {_in_shell(row['why'])}")
    return 0
