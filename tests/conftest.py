"""Shared fixtures: every test runs offline in a temporary home and project."""

from __future__ import annotations

import os
import socket

import pytest

SECRET_MARKS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
LOOPBACK = ("127.0.0.1", "::1", "localhost")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """A temporary PYPTR_HOME and working directory, no keys in the environment, no network."""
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
