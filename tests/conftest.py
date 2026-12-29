"""Shared fixtures: every test runs offline in a temporary home and project."""

from __future__ import annotations

import ast
import os
import re
import socket
from pathlib import Path

import pytest

import pyptr

SECRET_MARKS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
LOOPBACK = ("127.0.0.1", "::1", "localhost")
OPTIONS = {"agents": "agent", "parallel": "parallel", "skills": "skills", "plugins": "plugins"}  # options of peter()


def contract_names() -> set[str]:
    """The public names of contract section 4, without the classes of `_errors.py` and `_types.py`."""
    text = (Path(__file__).parents[1] / "dev/CONTRACT.md").read_text("utf-8")
    table = text.split("\n## 4. Public API\n")[1].split("\n## 5.")[0]
    return set(re.findall(r"`(\w+)`", table)) - {"pyptr"}


def unbuilt(code: str) -> set[str]:
    """The public names that an example needs and that pyptr does not export yet. An example that has any is skipped."""
    used = set(re.findall(r"\bpyptr\.([A-Za-z]\w*)", code))
    used |= {name for option, name in OPTIONS.items() if re.search(rf"\b{option} ?= ?", code)}
    return used & contract_names() - set(pyptr.__all__)


class Skipped:
    """The examples of a page that are left out: those that need an unbuilt name, or what another one left out made."""

    def __init__(self) -> None:
        self.names: set[str] = set()  # not made, or not built
        self.examples: list[str] = []

    def __call__(self, code: str) -> bool:
        names = [node for node in ast.walk(ast.parse(code)) if isinstance(node, ast.Name)]
        used = {node.id for node in names if isinstance(node.ctx, ast.Load)}
        if not (missing := unbuilt(code) | used & self.names):
            return False
        self.names |= missing | {node.id for node in names if isinstance(node.ctx, ast.Store)}
        self.examples.append(code)
        return True

    def report(self, of: int) -> None:
        """Print how many there were."""
        if self.examples:
            left = "\n".join(self.examples)
            print(f"{len(self.examples)} of {of} examples skipped: not built yet ({sorted(self.names)}):\n{left}")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """A temporary PYPTR_HOME and working directory, no settings of an earlier test, no keys, no network."""
    from pyptr import _config

    monkeypatch.setattr(_config, "_session", {})
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    monkeypatch.setenv("PYPTR_HOME", str(home / ".pyptr"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(project)
    for name in list(os.environ):
        if (name.startswith("PYPTR_") and name != "PYPTR_HOME") or any(mark in name.upper() for mark in SECRET_MARKS):
            monkeypatch.delenv(name, raising=False)

    real_connect = socket.socket.connect

    def connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, str) and host not in LOOPBACK and not host.startswith("/"):
            raise OSError(f"tests are offline: connection to {host} refused")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    return project


class Person:
    """A front end with a scripted person. `answers` are taken in order: an Answer for approve(), a text for ask()."""

    can_ask = True

    def __init__(self, *answers):
        self.answers, self.events, self.asked = list(answers), [], []

    def emit(self, event):
        self.events.append(event)

    def approve(self, request):
        self.asked.append(request)
        return self.answers.pop(0)

    def ask(self, questions):
        self.asked += questions
        return [self.answers.pop(0) for _ in questions]


@pytest.fixture
def person(monkeypatch):
    """Runs of this test have a person at the front end, who answers as the test says."""
    from pyptr import _config, _ui

    someone = Person()
    monkeypatch.setattr(_ui, "FRONTENDS", [lambda session: someone])
    monkeypatch.setattr(_config, "can_ask", lambda: True)
    return someone
