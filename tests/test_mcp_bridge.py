"""`pyptr mcp` as a child process on its standard streams, and the plugins that start it."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
import zipfile
from pathlib import Path

import pytest

import pyptr
from pyptr import _config
from pyptr._mcp import bridge, server
from pyptr._mcp.client import LEGACY, MODERN, Connection
from pyptr._mcp.config import ServerSpec

REPOSITORY = Path(__file__).parents[1]
ENDS = (  # a process that ends with the one that started it, however that ends
    "import os as o, threading as t\nt.Thread(target=lambda: o.read(0, 1) or o._exit(1), daemon=True).start()"
)
BRIDGE = [sys.executable, "-m", "pyptr._mcp.bridge"]


class Client:
    """An agent that has started the bridge."""

    def __init__(self, cwd=None, command=BRIDGE):
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd
        )
        self.last = 0

    def send(self, message):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        self.process.stdin.flush()

    def read(self):
        return json.loads(self.process.stdout.readline())

    def ask(self, method, **params):
        self.last += 1
        self.send({"id": self.last, "method": method, "params": params})
        reply = self.read()
        assert reply["id"] == self.last
        return reply["result"] if "result" in reply else reply["error"]

    def tool(self, name, **arguments):
        """A tool's text, all blocks joined, and whether it failed."""
        result = self.ask("tools/call", name=name, arguments=arguments)
        return "\n".join(block["text"] for block in result["content"]), result["isError"]

    def end(self):
        """Close the stream as a client does; the rest of what the bridge wrote."""
        out, err = self.process.communicate(timeout=90)
        assert self.process.returncode == 0, err
        return out, err.decode()


@pytest.fixture
def start():
    clients = []

    def begin(*args, **options):
        clients.append(Client(*args, **options))
        return clients[-1]

    yield begin
    for client in clients:
        with client.process:  # closes the pipes: what the bridge started may hold their other ends
            client.process.kill()


@pytest.fixture
def session():
    """Starts Python processes that serve; each ends when the test does."""
    children = []

    def begin(code="x = 1", cwd=None, **options):
        text = f"{ENDS}\n{code}\nimport pyptr._mcp.server as s\ns.serve(block=True, **{options!r})"
        command = [sys.executable, "-c", text]
        child = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        children.append(child)
        while child.pid not in [record["pid"] for record in server.records()]:
            assert child.poll() is None
            time.sleep(0.05)
        return child

    yield begin
    for child in children:
        child.kill()
        child.wait()
        child.stdin.close()


# ---------------------------------------------------------------- alone


def test_alone_it_has_a_namespace_of_its_own(start):
    client = start()
    hello = client.ask("initialize", protocolVersion=LEGACY[0], capabilities={}, clientInfo={"name": "t"})
    assert hello["protocolVersion"] == LEGACY[0] and hello["serverInfo"]["name"] == "pyptr"
    client.send({"method": "notifications/initialized"})
    tools = {each["name"]: each["inputSchema"]["properties"] for each in client.ask("tools/list")["tools"]}
    assert list(tools) == list(server.TOOLS)
    assert {name for name, properties in tools.items() if "session" not in properties} == {"sessions", "setup_guide"}
    text, failed = client.tool("python", code="n = 20\nn + 1")
    assert not failed and "\n21\n" in text and "none of the user's objects" in text and "pyptr.serve()" in text
    assert "20" in client.tool("inspect", names=["n"])[0]
    assert client.tool("inspect", code="n * 2")[0].endswith("\n40")
    assert "pyptr mcp" in client.tool("status")[0]
    assert "(none)" in client.tool("sessions")[0]
    assert "pyptr setup" in client.tool("setup_guide")[0]
    assert "n = 20" in client.tool("history")[0]
    assert client.end()[0] == b""


def test_only_protocol_messages_reach_the_client(start):
    client = start()
    code = (
        "import os, subprocess, sys\n"
        "os.write(1, b'raw\\n')\n"
        "sys.__stdout__.write('dunder\\n'); sys.__stdout__.flush()\n"
        "subprocess.run([sys.executable, '-c', 'import sys; print([sys.stdin.read()])'])\n"
        "print('captured')"
    )
    text, _ = client.tool("python", code=code)
    assert "captured" in text and "['']" in text  # a child process has nothing to read, and its output is caught
    client.process.stdin.write(b"{\n\n")
    client.process.stdin.flush()
    assert client.read()["error"]["code"] == -32700
    assert client.ask("ping") == {}
    out, err = client.end()
    assert out == b"" and "raw" in err and "dunder" in err


def test_modern_protocol_through_the_client(session):
    child = session()
    spec = ServerSpec("own", "stdio", command=BRIDGE[0], args=tuple(BRIDGE[1:]), timeout=90, protocol="modern")
    connection = Connection(spec)
    try:
        assert connection.version == MODERN
        result = connection.call("python", {"code": "x + 1"})
        assert not result.is_error and result.text.startswith(f"[Python session {child.pid} in ")
    finally:
        connection.close()


def test_a_cancelled_call_stops_and_gets_no_answer(start):
    client = start()
    client.tool("python", code="import os, time")
    code = "open('on', 'w').close()\ntime.sleep(600)"
    client.send({"id": "a", "method": "tools/call", "params": {"name": "python", "arguments": {"code": code}}})
    while not os.path.exists("on"):
        time.sleep(0.05)
    client.send({"method": "notifications/cancelled", "params": {"requestId": "a"}})
    text = ""
    while "\n4" not in text:  # the next answer is that of the next call, once the first has ended
        text, _ = client.tool("python", code="2 + 2")
    assert client.end()[0] == b""


def test_the_end_of_the_stream_stops_what_runs(start):
    client = start()
    code = "import time\nopen('on', 'w').close()\ntime.sleep(600)"
    client.send({"id": 1, "method": "tools/call", "params": {"name": "python", "arguments": {"code": code}}})
    while not os.path.exists("on"):
        time.sleep(0.05)
    client.end()


@pytest.fixture
def reading(monkeypatch):
    """Runs the client's end in this process: the lines that `source` yields, until they end."""
    monkeypatch.setattr(bridge, "LAST", 60)
    monkeypatch.setattr(bridge, "GRACE", 0)
    monkeypatch.setattr(os, "_exit", lambda code: None)
    return bridge._Client


def test_the_end_of_the_stream_waits_for_an_answer_that_is_being_written(reading):
    writing, ended = threading.Event(), []

    def source():
        yield b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}\n'
        assert writing.wait(60)

    class Sink(io.BytesIO):
        def write(self, data):
            writing.set()
            ended.append(client.done.wait(0.3))
            return super().write(data)

    client = reading(source(), sink := Sink())
    client.read()
    assert ended == [False] and json.loads(sink.getvalue())["id"] == 1


def test_the_end_of_the_stream_does_not_wait_for_a_cancelled_call(reading, monkeypatch):
    running, over, ended = threading.Event(), threading.Event(), []

    def dispatch(message, target):  # a call in the user's session, which is not stopped from here
        running.set()
        ended.append(client.done.wait(20))
        over.set()
        return {"id": message["id"]}

    def source():
        yield b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call"}\n'
        assert running.wait(60)
        yield b'{"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}\n'

    monkeypatch.setattr(bridge, "dispatch", dispatch)
    client = reading(source(), sink := io.BytesIO())
    client.read()
    assert over.wait(60) and ended == [True] and sink.getvalue() == b""


def test_it_ends_even_when_the_code_does_not_stop(start):
    command = "import pyptr._mcp.bridge as bridge; bridge.GRACE = 0.5; bridge.main([])"
    client = start(command=[sys.executable, "-c", command])
    code = "import threading\nthreading.Thread(target=threading.Event().wait).start()"  # Python would wait for it
    assert not client.tool("python", code=code)[1]
    client.process.communicate(timeout=90)
    assert client.process.returncode is not None


def test_odd_messages_do_not_end_it(start):
    client = start()
    lines = [b"\xff\xfe", b"[" * 60_000, b"7", b"null", b'[1, "x", null]', b'{"id": [1], "method": "ping"}', b"{}"]
    client.process.stdin.write(b"\n".join(lines) + b"\n")
    client.send({"method": "notifications/cancelled", "params": {"requestId": [1]}})
    client.send({"method": "notifications/cancelled", "params": 5})
    client.process.stdin.write(b'[{"id": "a", "method": "ping"}, {"method": "x"}]\n')
    client.process.stdin.flush()
    replies = [client.read() for _ in range(3)]
    assert [reply["error"]["code"] for reply in replies[:2]] == [-32700, -32700]
    assert replies[2] == {"jsonrpc": "2.0", "id": "a", "result": {}}
    assert client.ask("tools/call", name="python", arguments=[1])["isError"]
    assert client.tool("python", code="'é🧬'")[0].endswith("'é🧬'")
    assert client.end()[0] == b""


def test_wrong_use():
    done = subprocess.run([*BRIDGE, "--port", "1"], capture_output=True, text=True, timeout=90)
    assert done.returncode == 2 and done.stdout == "" and "no arguments" in done.stderr


# ---------------------------------------------------------------- attached


def test_calls_go_to_the_served_session(start, session):
    child = session("cells = [1, 2, 3]")
    client = start()
    label = f"[Python session {child.pid} in {os.getcwd()}]"
    assert client.tool("python", code="cells.append(4)\nlen(cells)") == (f"{label}\n4\n[Names changed: cells]", False)
    assert "list of 4" in client.tool("inspect", names=["cells"])[0]
    text, _ = client.tool("sessions")
    assert f"- session {child.pid}: folder {os.getcwd()}" in text and "(this one)" in text
    text, failed = client.tool("python", code="n = 5", session=client.process.pid)  # on purpose, in its own process
    assert not failed and "none of the user's objects" in text
    assert client.tool("inspect", names=["cells"])[1]  # it stays where the last call went
    assert client.tool("inspect", code="sum(cells)", session=child.pid)[0] == f"{label}\n10"
    assert "Nothing in this call ran" not in client.tool("status")[0]
    out, err = client.end()
    assert out == b"" and child.poll() is None
    assert not any(record["token"] in err for record in server.records())


def test_the_token_does_not_go_through_a_proxy(start, session, monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # nothing listens there
    child = session()
    text, failed = start().tool("python", code="x")
    assert not failed and text.startswith(f"[Python session {child.pid} in ")


def test_the_session_argument(start, session):
    child = session()
    client = start()
    assert not client.tool("python", code="x", session=None)[1]
    text, failed = client.tool("python", code="x", session="the first")
    assert failed and "session must be of type integer" in text
    text, failed = client.tool("python", code="x", session=1)
    assert failed and "Session 1 is not served" in text and str(child.pid) in text


def test_the_mode_of_the_session_holds(start, session):
    session("cells = [1]", mode="manual")
    client = start()
    text, failed = client.tool("python", code="cells.clear()")
    assert failed and "pyptr.permissions(allow=" in text and 'mode="auto"' in text
    assert "list of 1" in client.tool("inspect", names=["cells"])[0]


def test_several_sessions_are_listed_for_the_user_to_choose(start, session):
    one, two = session("who = 'one'"), session("who = 'two'")
    client = start()
    text, failed = client.tool("python", code="who")
    assert failed and "Several sessions" in text and "Ask the user" in text
    assert text.endswith(f"Do not choose one yourself. {bridge.OWN_TEXT.format(client.process.pid)}")
    assert str(one.pid) in text and str(two.pid) in text
    assert "'two'" in client.tool("python", code="who", session=two.pid)[0]
    assert "'two'" in client.tool("python", code="who", session=str(two.pid))[0]
    assert "'two'" in client.tool("python", code="who")[0]
    two.kill()
    two.wait()
    text, failed = client.tool("python", code="who")  # it never goes over to the other by itself
    assert failed and f"Session {two.pid} is not served" in text and "'one'" not in text
    assert "'one'" in client.tool("python", code="who", session=one.pid)[0]
    one.kill()
    one.wait()
    text, failed = client.tool("python", code="who")
    assert failed and "pyptr.serve()" in text and "which one" not in text  # there is none to choose


def test_a_session_of_a_newer_pyptr_is_named_and_not_passed_over(start):
    pid = os.getpid()
    with socket.create_server(("127.0.0.1", 0)) as listens:
        record = {"format": 2, "pid": pid, "host": socket.gethostname(), "port": listens.getsockname()[1]}
        record |= {"started": "t", "wd": os.getcwd(), "pyptr_version": "9.8.7"}
        _config.write_file(_config.home() / "serve" / f"serve-{pid}.json", json.dumps(record), private=True)
        client = start()
        said = f"session {pid}: folder {os.getcwd()}, served by pyptr 9.8.7, which pyptr {pyptr.__version__} cannot"
        text, failed = client.tool("python", code="n = 1")
        assert failed and said in text and "Nothing ran" in text and "update" in text
        assert said in client.tool("sessions")[0]
        assert not client.tool("python", code="n = 1", session=client.process.pid)[1]  # on purpose


def test_a_time_limit_given_as_text_counts(monkeypatch):
    """The bridge waits as long as the session lets the code run."""
    asked = []

    class Session:
        def __init__(self, spec):
            self.spec = spec

        def _request(self, method, params, headers):
            asked.append((self.spec.timeout, params["arguments"]))
            return {"content": []}

    texts = dict.fromkeys(("label", "wd", "python_version", "front_end", "mode", "started", "token"), "")
    record = {**texts, "pid": 5, "format": 1, "tools": ["python"], "here": True, "url": "http://127.0.0.1:9/mcp"}
    monkeypatch.setattr(bridge, "records", lambda: [record])
    monkeypatch.setattr(bridge, "Connection", Session)
    client = bridge.Bridge()
    for given in (600, "600"):
        assert not client.call("python", {"code": "1", "timeout": given})["isError"]
    assert asked[0] == asked[1] and asked[0][0] > 600
    result = client.call("python", {"code": "1", "timeout": "soon"})
    assert result["isError"] and "timeout must be of type number" in result["content"][0]["text"] and len(asked) == 2


def test_a_session_of_another_project_is_not_taken(start, session, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "pyproject.toml").touch()
    child = session("x = 1", cwd=other)
    client = start()
    text, failed = client.tool("python", code="x")
    assert failed and "No session of this project" in text and str(child.pid) in text
    assert client.tool("python", code="x", session=child.pid) == (f"[Python session {child.pid} in {other}]\n1", False)


def test_outside_every_project_the_only_session_is_taken(start, session):
    """An app starts the server at home, where no project is."""
    child = session("x = 1")
    text, failed = start(os.environ["HOME"]).tool("python", code="x")
    assert not failed and text.startswith(f"[Python session {child.pid} in ")


def test_only_the_served_tools_are_called(start, session):
    session(tools=["status", "inspect"])
    text, failed = start().tool("python", code="x = 2")
    assert failed and "serves only: status, inspect" in text


def test_own_objects_are_kept_when_a_session_appears(start, session):
    client = start()
    client.tool("python", code="n = 5")
    child = session()
    text, failed = client.tool("python", code="n")
    assert not failed and "\n5\n" in text and f"- session {child.pid}" in text


def test_a_call_whose_answer_is_lost_is_not_repeated(start, session, tmp_path):
    child = session("import os\ndef leave(): os._exit(1)")
    client = start()
    text, failed = client.tool("python", code="open('ran', 'a').write('x')\nleave()")
    assert failed and "may have run" in text and "do not run it again" in text
    assert Path("ran").read_text() == "x" and child.wait() == 1


def test_calls_are_answered_side_by_side(start, session):
    session("import os, time")
    client = start()
    client.ask("ping")
    code = "open('on', 'w').close()\nwhile not os.path.exists('off'): time.sleep(0.05)"
    client.send({"id": "slow", "method": "tools/call", "params": {"name": "python", "arguments": {"code": code}}})
    while not os.path.exists("on"):
        time.sleep(0.05)
    assert "A call of an agent runs (python: open('on'" in client.tool("status")[0]
    Path("off").touch()
    assert client.read()["id"] == "slow"


# ---------------------------------------------------------------- the plugins


@pytest.fixture
def copy(tmp_path):
    """The parts of the repository that the build reads, and `dev/plugins.py` to run there."""
    folder = tmp_path / "copy"
    for name in ("src", "plugins"):
        shutil.copytree(REPOSITORY / name, folder / name, ignore=shutil.ignore_patterns("__pycache__"))
    (folder / "dev").mkdir()
    for name in ("dev/plugins.py", "pyproject.toml", "LICENSE", "NOTICE", "README.md"):
        shutil.copy(REPOSITORY / name, folder / name)

    def run(*args):
        command = [sys.executable, str(folder / "dev" / "plugins.py"), *map(str, args)]
        return subprocess.run(command, capture_output=True, text=True, timeout=90)

    return folder, run


def test_manifests():
    folder = REPOSITORY / "plugins" / "pyptr"
    command = ["uvx", f"pyptr@{pyptr.__version__}", "mcp"]
    for name in (".claude-plugin", ".codex-plugin"):
        manifest = json.loads((folder / name / "plugin.json").read_text())
        assert (manifest["name"], manifest["version"]) == ("pyptr", pyptr.__version__)
        started = manifest["mcpServers"]["pyptr"]
        assert [started["command"], *started["args"]] == command
    listed = json.loads((folder / "server.json").read_text())
    assert f"mcp-name: {listed['name']} " in (REPOSITORY / "README.md").read_text()  # the registry looks for it on PyPI
    package = listed["packages"][0]
    assert (listed["version"], package["version"], package["identifier"]) == (*[pyptr.__version__] * 2, "pyptr")
    assert [part["value"] for part in package["packageArguments"]] == ["mcp"]
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["version"] == pyptr.__version__ and manifest["tools_count"] == len(server.TOOLS)
    skill = (folder / "skills" / "pyptr-live-python" / "SKILL.md").read_text()
    assert skill.startswith("---\nname: pyptr-live-python\ndescription: ")
    assert all(f"`{name}`" in skill for name in server.TOOLS)


def test_the_repository_has_the_current_plugin_files():
    """`claude plugin marketplace add` and `codex plugin marketplace add` read them from there."""
    done = subprocess.run([sys.executable, "dev/plugins.py", "--check"], cwd=REPOSITORY, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_a_release_is_published_only_by_hand():
    import yaml

    text = (REPOSITORY / ".github/workflows/release.yml").read_text()
    workflow = yaml.safe_load(text)
    jobs = workflow["jobs"]
    assert jobs["github"]["if"] == "github.event_name == 'push'" and "publish" not in str(jobs["github"])
    assert jobs["pypi"]["if"] == "github.event_name == 'workflow_dispatch'" and jobs["pypi"]["environment"] == "pypi"
    # The token that can write releases is not there while tests and packages run.
    assert "env" not in workflow and "'persist-credentials': False" in str(jobs["build"])
    assert jobs["build"]["permissions"] == {"contents": "read"} and "GH_TOKEN" not in str(jobs["build"])
    assert not [step for step in jobs["github"]["steps"] if "uv" in step.get("run", "") + step.get("uses", "")]


def test_the_site_is_deployed_from_main_alone():
    import yaml

    workflow = yaml.safe_load((REPOSITORY / ".github/workflows/docs.yml").read_text())
    jobs, main = workflow["jobs"], "github.ref == 'refs/heads/main'"  # of a pull request it is refs/pull/<n>/merge
    assert set(workflow[True]) == {"push", "pull_request", "workflow_dispatch"}  # YAML reads the key `on` as true
    (upload,) = [step for step in jobs["build"]["steps"] if "upload-pages-artifact" in step.get("uses", "")]
    assert upload["if"] == jobs["deploy"]["if"] == main and jobs["deploy"]["needs"] == "build"
    assert workflow["permissions"] == {"contents": "read"} and "permissions" not in jobs["build"]
    assert jobs["deploy"]["permissions"] == {"pages": "write", "id-token": "write"}
    # Two runs for main wait for each other, and none is cancelled in the middle of a deploy.
    rules = workflow["concurrency"]
    assert rules["group"] == "docs-${{ github.ref }}"
    assert rules["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


@pytest.mark.parametrize("name", ["ci", "docs", "release"])
def test_every_action_of_a_workflow_is_pinned_to_a_commit(name):
    used = re.findall(r"uses: *(\S+)", (REPOSITORY / f".github/workflows/{name}.yml").read_text())
    assert used and not [action for action in used if not re.search("@[0-9a-f]{40}$", action)]


def test_bundle(copy, tmp_path, session):
    _, run = copy
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    (first / "pyptr-1.tar.gz").write_bytes(b"sdist")
    for folder in (first, second):
        done = run("--out", folder)
        assert done.returncode == 0, done.stderr
    data = (first / "pyptr.brxt").read_bytes()
    assert data == (second / "pyptr.brxt").read_bytes()  # the same sources give the same bytes
    lines = [f"{hashlib.sha256(d).hexdigest()}  {n}" for d, n in ((b"sdist", "pyptr-1.tar.gz"), (data, "pyptr.brxt"))]
    assert (first / "SHA256SUMS").read_text().splitlines() == lines
    unpacked = tmp_path / "extension"
    with zipfile.ZipFile(first / "pyptr.brxt") as bundle:
        names = bundle.namelist()
        bundle.extractall(unpacked)
    assert {"manifest.json", "LICENSE", "README.md", "src/pyptr/__init__.py"} <= set(names)
    assert not [name for name in names if "__pycache__" in name or name.startswith(("dev/", "tests/", "/"))]
    project = tomllib.loads((unpacked / "pyproject.toml").read_text())
    assert project["project"]["scripts"] == {"pyptr": "pyptr._mcp.bridge:main"}
    assert "dependency-groups" not in project and "ruff" in project["tool"]

    child = session("x = 1")
    params = {"name": "python", "arguments": {"code": "x"}}
    with subprocess.Popen(  # as Biorouter starts it: in the extension's own folder, without arguments
        [sys.executable, "-c", "from pyptr._mcp.bridge import main; raise SystemExit(main())"],
        cwd=unpacked,
        env={**os.environ, "PYTHONPATH": str(unpacked / "src")},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as bridge:
        bridge.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}).encode())
        bridge.stdin.write(b"\n")
        bridge.stdin.flush()  # it stays open: a call gets only LAST seconds once the client has gone
        text = json.loads(bridge.stdout.readline())["result"]["content"][0]["text"]
    assert text.startswith(f"[Python session {child.pid} in ") and text.endswith("\n1")


def test_the_version_and_the_marketplaces_follow_the_package(copy, tmp_path):
    root, run = copy
    assert run("--check").returncode == 1  # the marketplace files are not in the copy
    assert run("--out", tmp_path).returncode == 0
    assert run("--check").returncode == 0
    for name in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
        listed = json.loads((root / name).read_text())
        source = listed["plugins"][0]["source"]
        assert listed["name"] == listed["plugins"][0]["name"] == "pyptr"
        assert (root / (source if isinstance(source, str) else source["path"])).is_dir()
    text = (root / "pyproject.toml").read_text().replace(f'version = "{pyptr.__version__}"', 'version = "9.8.7"')
    (root / "pyproject.toml").write_text(text)
    assert "manifest.json" in run("--check").stderr
    assert run("--out", tmp_path).returncode == 0
    manifest = json.loads((root / "plugins/pyptr/.codex-plugin/plugin.json").read_text())
    assert manifest["version"] == "9.8.7" and manifest["mcpServers"]["pyptr"]["args"] == ["pyptr@9.8.7", "mcp"]
