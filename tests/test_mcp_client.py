"""The MCP client against a real child process and a loopback HTTP server, for both protocols."""

from __future__ import annotations

import inspect
import json
import os
import signal
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from fixtures.mcp_server import MODERN, PNG, serve
from pyptr import _auth, _config, _lane, _mcp, _text
from pyptr._errors import McpError, PermissionDenied, SetupError
from pyptr._mcp import client
from pyptr._mcp.config import load

NAMES = sys.modules["pyptr._mcp.namespace"]
SERVER = str(Path(__file__).parent / "fixtures" / "mcp_server.py")


@pytest.fixture(autouse=True)
def rest_of_pyptr(monkeypatch):
    """The gate and the tool dispatcher, reduced to what the client uses of them."""
    calls = []
    inside = []

    @contextmanager
    def trusted():
        inside.append(True)
        try:
            yield
        finally:
            inside.pop()

    def gated(name, args, fn, *, level=None, summary=""):
        calls.append(SimpleNamespace(name=name, args=args, level=level, summary=summary))
        with trusted():
            return fn()

    monkeypatch.setattr("pyptr._gate.trusted", trusted)
    monkeypatch.setattr("pyptr._tools.gated", gated, raising=False)
    monkeypatch.setattr(client, "PROBE_TIMEOUT", 30.0)
    monkeypatch.setattr(client, "GRACE", 0.5)
    with _config.override(**{"mcp.import": []}):
        yield calls
    _mcp.close_all()


@pytest.fixture
def add(tmp_path):
    """Adds a stdio server with these options and gives the messages it received."""

    def add(*options, name="s", **entry):
        log = tmp_path / f"{name}.log"
        write(name, {"command": sys.executable, "args": [SERVER, str(log), *options], **entry})

        def got():
            return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

        return got

    return add


def write(name, entry):
    path = _config.home() / "mcp.json"
    _config.update_object(path, lambda value: value.setdefault("mcpServers", {}).update({name: entry}))


def methods(messages):
    return [message.get("method") for message in messages]


def until(condition):
    end = time.monotonic() + 60
    while not condition():
        assert time.monotonic() < end, "it did not happen"
        time.sleep(0.02)


def process():
    return client._pool["s"]._link._process


# ---- the protocols


@pytest.mark.parametrize(
    ("options", "asked", "version"),
    [
        (["modern"], ["server/discover"], MODERN),
        ([], ["server/discover", "initialize", "notifications/initialized"], "2025-06-18"),
        (["dies-on-probe"], ["server/discover", "initialize", "notifications/initialized"], "2025-06-18"),
    ],
)
def test_stdio(add, options, asked, version):
    got = add(*options)
    tools = _mcp.namespace().s
    assert not client._pool and not got()  # nothing starts before it is used
    assert tools.echo("hi", limit=2) == {"query": "hi", "limit": 2}
    assert tools.say(text="Grüße \U0001f600") == "Grüße \U0001f600"
    assert methods(got()) == [*asked, "tools/list", "tools/list", "tools/list", "tools/call", "tools/call"]
    meta = got()[-1]["params"]["_meta"]
    assert (meta.get("io.modelcontextprotocol/protocolVersion") == MODERN) is (version == MODERN)
    assert [row["era"] for row in _mcp.mcp()] == [version]
    assert [row["status"] for row in _mcp.mcp()] == ["connected"]


@pytest.mark.parametrize("reply", ["sse", "json"])
@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_http(era, reply):
    with serve(era, reply) as (url, server):
        _mcp.mcp_add("s", url=url, headers={"X-Org": "lab"})
        assert _mcp.namespace().s.echo(query="hé") == {"query": "hé"}
        _, headers, message = server.requests[-1]
        assert message["method"] == "tools/call" and headers["x-org"] == "lab"
        if era == "modern":
            assert headers["mcp-protocol-version"] == MODERN
            assert (headers["mcp-method"], headers["mcp-name"]) == ("tools/call", "echo")
            assert headers["mcp-param-query"] == "=?base64?aMOp?="
        else:
            assert headers["mcp-protocol-version"] == "2025-06-18"
            assert headers["mcp-session-id"] in server.sessions
        _mcp.close_all()
        assert (server.requests[-1][0] == "DELETE") is (era == "legacy")
        assert not server.sessions


@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_a_reply_that_stays_open(era):
    with serve(era, "holds") as (url, _):
        write("s", {"url": url, "timeout": 5})
        assert _mcp.namespace().s.say(text="x") == "x"


def test_json_that_is_no_message(add):
    """Servers that log JSON lines to their output, also before the first request."""
    code = "import runpy, sys; print('{\"level\": 30}'); print('{\"id\": null}'); print('[1, {}]', flush=True); "
    code += f"sys.argv = ['', {os.devnull!r}]; runpy.run_path({SERVER!r}, run_name='__main__')"
    write("s", {"command": sys.executable, "args": ["-c", code]})
    link = client._Stdio(load()["s"], lambda link, message: None)
    until(lambda: any(b"Starting the test server" in said for said in link.said))
    assert link._answers.qsize() == 1  # only what could be an answer is kept, or a long log would fill the memory
    ping = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}}
    try:
        assert link.exchange(ping, client._Clock(60), {})["error"]["code"] == -32601
    finally:
        link.close()


def test_a_late_answer_is_not_taken_for_the_next_one():
    """The server answers the first call only once it has the second, and repeats itself."""
    code = """import json, sys
    first = json.loads(input())["id"]
    second = json.loads(input())["id"]
    for id in (first, "second", None, first, second, second):
        print(json.dumps({"jsonrpc": "2.0", "id": id, "result": {"for": id}}), flush=True)
    third = json.loads(input())["id"]
    print(json.dumps({"jsonrpc": "2.0", "id": third, "result": {"for": third}}), flush=True)
    """
    write("s", {"command": sys.executable, "args": ["-c", inspect.cleandoc(code)]})
    link = client._Stdio(load()["s"], lambda link, message: None)
    try:
        with pytest.raises(client.NoReply):
            link.exchange({"id": 1, "method": "a"}, client._Clock(0.1), {})
        for id in (2, 3):
            answer = link.exchange({"id": id, "method": "b"}, client._Clock(60), {})
            assert answer["result"] == {"for": id}
    finally:
        link.close()


def test_a_slow_server_is_asked_again(add, monkeypatch):
    monkeypatch.setattr(client, "PROBE_TIMEOUT", 3.0)
    got = add("modern", "slow-start")
    assert _mcp.namespace().s.say(text="x") == "x"
    assert methods(got())[:4] == ["server/discover", "notifications/cancelled", "initialize", "server/discover"]


def test_a_silent_probe_means_an_older_server(add, monkeypatch):
    monkeypatch.setattr(client, "PROBE_TIMEOUT", 0.5)
    add("silent-probe")
    assert _mcp.namespace().s.say(text="x") == "x"


def test_a_required_protocol(add):
    add(protocol="modern")
    with pytest.raises(McpError, match=f"did not answer as a {MODERN} server"):
        _mcp.namespace().s.say(text="x")
    got = add(name="old", protocol="legacy")
    assert _mcp.namespace().old.say(text="x") == "x"
    assert "server/discover" not in methods(got())


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_the_protocol_is_remembered_and_corrected(add, era, transport):
    with serve(era) as (url, server):
        got = add(era)
        if transport == "http":
            write("s", {"url": url})
        spec = load()["s"]
        _mcp.namespace().s.say(text="x")
        _mcp.close_all()
        before = len(server.got if transport == "http" else got())
        _mcp.namespace().s.say(text="x")
        messages = (server.got if transport == "http" else got())[before:]
        assert "server/discover" not in methods(messages)
        _mcp.close_all()

        wrong = client.LEGACY[0] if era == "modern" else MODERN
        file = client._cache_file(spec)
        _config.update_object(file, lambda cache: cache.update(version=wrong))
        before = len(server.got if transport == "http" else got())
        assert _mcp.namespace().s.say(text="x") == "x"
        messages = (server.got if transport == "http" else got())[before:]
        assert methods(messages).count("server/discover") == methods(messages).count("tools/call") == 1
        assert _config.read_object(file)["version"] == (MODERN if era == "modern" else "2025-06-18")


# ---- calls


def test_a_tool_is_a_python_function(add):
    add()
    server = _mcp.namespace()["s"]
    assert str(inspect.signature(server.echo)) == "(query: str, limit: int = None)"
    assert server.echo.__name__ == "echo"
    assert server.echo.__doc__.splitlines()[:5] == [
        "Give the arguments back. A second sentence.",
        "",
        "Args:",
        "    query: What to say.",
        "    limit: How many.",
    ]
    assert server.echo.__doc__.endswith("This text comes from the MCP server s.")
    assert server.echo.schema["properties"]["limit"]["type"] == "integer"
    odd = server.odd_name
    assert str(inspect.signature(odd)) == "(class_: str, max_results: int = None, tool=None)"
    assert odd("a", max_results=3, tool="t") == {"class": "a", "max-results": 3, "tool": "t"}
    assert server["odd-name"](class_="a") == {"class": "a"}  # what is None is not sent
    assert server.echo(None) == {"query": None}  # but for a required argument
    with pytest.raises(TypeError, match=r"peter\.mcp\.s\.odd_name\(\): argument `class_` is missing"):
        odd()
    with pytest.raises(TypeError, match=r"peter\.mcp\.s\.echo\(\): got an unexpected keyword argument 'limits'"):
        server.echo("a", limits=1)


def test_names():
    assert [NAMES.python_name(name) for name in ("a-b", "1st", "class", "_x", "é")] == [
        "a_b", "t_1st", "class_", "t__x", "t__",
    ]  # fmt: skip
    assert NAMES._python_names(["a-b", "a_b", "a.b"]) == {"a_b": "a_b", "a_b_": "a-b", "a_b__": "a.b"}
    assert NAMES.wire_name("my server", "a.b") == "mcp__my_server__a_b"
    long = NAMES.wire_name("s", "x" * 100)
    assert len(long) == 64 and long == NAMES.wire_name("s", "x" * 100) != NAMES.wire_name("s", "x" * 101)


def test_free_arguments():
    def signature(**schema):
        return str(NAMES._parameters(client._tool({"name": "x", "inputSchema": schema}, headed=False)["schema"])[0])

    assert signature(properties={"a": {}}, required=["a"], additionalProperties=True) == "(a, **more)"
    assert signature(additionalProperties={}) == "(**more)"
    assert signature(additionalProperties=False) == signature(type="object") == "()"
    assert signature(oneOf=[{"properties": {"a": {}}}, {"properties": {"b": {}}}]) == "(**more)"
    assert signature(properties={"a": None}, required=["b", 3, {}]) == "(b, a=None)"


@pytest.mark.parametrize("schema", [None, [], {"properties": []}, {"required": "a"}, {"properties": {"a": 1, "": {}}}])
def test_a_schema_that_is_none(schema):
    tool = client._tool(
        {"name": "\x1b[31m\n", "description": 5, "inputSchema": schema, "annotations": "x"}, headed=True
    )
    function = NAMES.make_tool(client.ServerSpec("s", "stdio"), tool)
    assert function.__name__.isidentifier() and "\x1b" not in NAMES._line(tool) + function.__doc__


def test_hostile_text_is_only_text(add):
    row = {"server": "s", "tool": "a\x1b[2J\nb", "signature": "[bold]{x}", "exposure": "python", "tokens": 1}
    lines = repr(NAMES.Listing([row])).splitlines()
    assert len(lines) == 2 and "\x1b" not in lines[1] and "[bold]{x}" in lines[1]


def test_python_values_as_arguments(add):
    import datetime

    import numpy as np
    import pandas as pd

    add()
    echo = _mcp.namespace().s.odd_name
    table = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    sent = echo("x", tool=[table, table["a"], np.arange(2), np.float64(0.5), {3}, datetime.date(2026, 1, 2), Path("p")])
    assert sent["tool"] == [
        [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}], [1, 2], [0, 1], 0.5, [3], "2026-01-02", "p",
    ]  # fmt: skip
    with pytest.raises(TypeError, match=r"s\.odd_name\(\): the arguments cannot be sent as JSON: object is not"):
        echo("x", tool=object())
    with pytest.raises(ValueError, match="cannot be sent as JSON"):
        echo("x", tool=float("nan"))


def test_results(add):
    add()
    server = _mcp.namespace().s
    with pytest.raises(McpError, match=r"^MCP tool s/fail failed: no such table$"):
        server.fail()
    picture = server.picture()
    assert picture == "a dot" and picture.images[0].media_type == "image/png"
    assert picture.images[0].data[:4] == b"\x89PNG"
    result = client._result({"content": [{"type": "image", "data": PNG}, {"type": "image", "data": "x"}, "junk"]})
    assert [image.media_type for image in result.value] == ["image/png"]
    blocks = [
        {"type": "resource", "resource": {"uri": "a", "text": "inside"}},
        {"type": "resource", "resource": {"uri": "b"}},
        {"type": "resource_link", "uri": "c"},
        {"type": "audio", "mimeType": "audio/wav"},
    ]
    assert client._result({"content": blocks}).value == "inside\n[resource b]\n[resource_link c]\n[audio audio/wav]"
    assert client._result({}).value == ""


@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_the_server_gets_nothing_from_the_client(add, era):
    add(era)
    answer = json.loads(_mcp.namespace().s.sample())
    assert answer["id"] == 77 and answer["error"]["code"] == -32601
    assert answer["error"]["message"] == "Method not supported by pyptr: sampling/createMessage"


def test_new_tools(add):
    add()
    server = _mcp.namespace().s
    with pytest.raises(AttributeError, match=r"MCP server s has no tool new\. Available: echo, say"):
        _ = server.new
    assert server.grow() == "grown"
    assert server.new.__doc__.startswith("Added later.")
    assert "new" in dir(server)


def test_an_old_list_on_disk_is_not_used_for_calls(add):
    add()
    spec = load()["s"]
    old = {"name": "gone", "description": "", "schema": {"properties": {}, "required": []}, "annotations": {}}
    _config.write_file(client._cache_file(spec), json.dumps({"tools": [old], "tools_until": 0}))
    assert "gone()" in _mcp.catalog()  # the prompt starts no server
    assert "echo" in dir(_mcp.namespace().s) and "gone" not in dir(_mcp.namespace().s)


def test_a_server_without_that_tool(add):
    add()
    with pytest.raises(McpError, match="MCP server s has no tool gone"):
        client.connection(load()["s"]).call("gone", {})


# ---- time, interrupts and failures


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_progress_extends_the_time(add, transport):
    with serve() as (url, _):
        add(timeout=3)
        if transport == "http":
            write("s", {"url": url, "timeout": 3})
        begun = time.monotonic()
        assert _mcp.namespace().s.wait(steps=17) == "done"
        assert time.monotonic() - begun > 3


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_a_tool_that_hangs(add, transport):
    with serve() as (url, server):
        got = add()
        if transport == "http":  # its keep-alive comments are no progress
            write("s", {"url": url})
            got = lambda: server.got  # noqa: E731
        tools = _mcp.namespace().s
        assert tools.say(text="x") == "x"
        connection = client._pool["s"]
        object.__setattr__(connection.spec, "timeout", 1.0)
        with pytest.raises(McpError, match=r"^MCP server s did not answer tools/call within 1 s\.$"):
            connection.call("hang", {})
        until(lambda: methods(got())[-1] in ("notifications/cancelled", "closed"))
        notice = next(message for message in got() if message["method"] == "notifications/cancelled")
        call = next(m for m in got() if m["method"] == "tools/call" and m["params"]["name"] == "hang")
        assert notice["params"] == {"requestId": call["id"], "reason": "timeout"}
        object.__setattr__(connection.spec, "timeout", 60.0)
        assert connection.call("say", {"text": "again"}).value == "again"


@pytest.mark.skipif(sys.platform == "win32", reason="signals")
def test_ctrl_c(add):
    got = add()
    tools = _mcp.namespace().s
    _ = tools.hang

    def interrupt():
        until(lambda: "tools/call" in methods(got()))
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=interrupt, daemon=True).start()
    with pytest.raises(KeyboardInterrupt):
        tools.hang()
    until(lambda: methods(got())[-1] == "notifications/cancelled")
    assert got()[-1]["params"]["reason"] == "user interrupt"
    assert tools.say(text="x") == "x"


def test_a_server_that_dies(add):
    add()
    tools = _mcp.namespace().s
    with pytest.raises(McpError, match="MCP server s has stopped with exit code 3") as error:
        tools.die()
    assert "out of memory" in str(error.value) and "abcd1234efgh5678" not in str(error.value)
    assert _mcp.mcp()[0]["status"] == "configured"
    assert tools.say(text="x") == "x"  # a new process


def test_the_log_of_a_running_server(add):
    noisy = "import sys; print('\\x1b[31mwarning: slow disk', file=sys.stderr); "
    noisy += 'print(\'{"method": "notifications/message", "params": {"data": "index built: Größe \\\\ud800"}}\', flush=True); '
    noisy += f"sys.argv = ['', {os.devnull!r}]; import runpy; runpy.run_path({SERVER!r}, run_name='__main__')"
    write("s", {"command": sys.executable, "args": ["-c", noisy]})
    assert _mcp.namespace().s.say(text="x") == "x"
    until(lambda: "slow disk" in repr(_mcp.mcp("s")) and "index built: Größe" in repr(_mcp.mcp("s")))
    assert "Its last output:" in repr(_mcp.mcp("s")) and "\x1b" not in repr(_mcp.mcp("s"))
    assert "Its last output:" not in repr(_mcp.mcp())


def test_a_server_that_floods_stderr(add):
    add("flood")
    assert _mcp.namespace().s.say(text="x" * 1_000_000) == "x" * 1_000_000


def test_a_server_that_reads_nothing(add):
    add("deaf", protocol="legacy", timeout=1)
    with pytest.raises(McpError, match=r"did not answer initialize within 1 s"):
        _mcp.namespace().s.say(text="x")
    assert not client._pool


def test_a_program_that_is_missing():
    write("s", {"command": "no-such-program"})
    with pytest.raises(McpError, match="MCP server s cannot be started: Program not found: no-such-program"):
        _mcp.namespace().s.say(text="x")
    assert dir(_mcp.namespace().s) == []
    assert repr(_mcp.namespace().s).startswith("peter.mcp.s: tools unavailable: MCP server s cannot")


def test_closing_ends_the_process(add):
    add()
    _mcp.namespace().s.say(text="x")
    server = process()
    _mcp.close_all()
    assert server.poll() is not None
    _mcp.close_all()


def test_a_new_configuration_starts_a_new_process(add):
    add()
    _mcp.namespace().s.say(text="x")
    first = process()
    _mcp.namespace().s.say(text="x")
    assert process() is first
    add(env={"A": "1"})
    assert _mcp.namespace().s.environment()["A"] == "1"
    assert first.poll() is not None
    assert _mcp.mcp_remove("s")
    assert not client._pool


@pytest.mark.skipif(not hasattr(os, "fork"), reason="no fork")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_forked_child_leaves_the_server_alone(add):
    add()
    _mcp.namespace().s.say(text="x")
    child = os.fork()
    if child == 0:
        os._exit(len(client._pool))
    assert os.waitpid(child, 0)[1] == 0
    assert _mcp.namespace().s.say(text="x") == "x"


def test_a_change_that_needs_no_new_process(add):
    add()
    _mcp.namespace().s.say(text="x")
    first = process()
    add(timeout=7, toolExposure={"die": "hidden"})
    assert _mcp.namespace().s.say(text="x") == "x" and "die" not in dir(_mcp.namespace().s)
    assert process() is first and client._pool["s"].spec.timeout == 7
    add("modern")
    assert client.known_tools(load()["s"]) is None  # those of the earlier configuration do not count
    assert _mcp.mcp()[0]["status"] == "configured"


def test_threads_share_a_connection(add):
    add()
    _ = _mcp.namespace().s.say
    found = {}

    def work(i):
        found[i] = [_mcp.namespace().s.say(text=f"{i}.{j}") for j in range(10)]

    threads = [threading.Thread(target=work, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert found == {i: [f"{i}.{j}" for j in range(10)] for i in range(4)}
    assert len(client._pool) == 1


def test_threads_share_an_http_server():
    with serve() as (url, server):
        write("s", {"url": url})
        found = []
        work = lambda i: found.append(_mcp.namespace().s.say(text=str(i)))  # noqa: E731
        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert sorted(found) == [str(i) for i in range(8)]
        assert methods(server.got).count("initialize") == 1


def test_removing_a_server_ends_its_call(add):
    got = add()
    hang = _mcp.namespace().s.hang
    raised = []

    def work():
        try:
            hang()
        except McpError as error:
            raised.append(str(error))

    thread = threading.Thread(target=work)
    thread.start()
    until(lambda: "tools/call" in methods(got()))
    assert _mcp.mcp_remove("s")
    thread.join(60)
    assert raised and raised[0].startswith("MCP server s has stopped")
    with pytest.raises(McpError, match="No MCP server named s"):
        hang()


def test_the_messages_of_an_http_reply():
    a, b = {"id": 1, "result": {"t": "é\u2028"}}, {"id": 2}
    raw = json.dumps(a, ensure_ascii=False).encode()
    stream = b"id: 0\r\ndata:\r\n\r\n: ping\r\n\r\ndata: " + raw + b"\r\n\r\ndata: {oops\r\n\r\ndata: 3\r\n\r\n"
    for body, expected in (
        (stream, [a]), (b" \n" + raw, [a]), (json.dumps([a, 5, b]).encode(), [a, b]), (b"{", []), (b"", []),
    ):  # fmt: skip
        assert list(client._messages(iter([body[i : i + 1] for i in range(len(body))]))) == expected


# ---- secrets and sign-in


def test_the_environment_of_a_server(add, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-abcdefghijklmnop")
    monkeypatch.setenv("LAB_TOKEN", "lab-token-0001")
    add(env={"TOKEN": "${LAB_TOKEN}", "MODE": "${MODE:-fast}", "DB_PASSWORD": ""})
    seen = _mcp.namespace().s.environment()
    assert "ANTHROPIC_API_KEY" not in seen and "LAB_TOKEN" not in seen
    assert (seen["TOKEN"], seen["MODE"], seen["DB_PASSWORD"]) == ("lab-token-0001", "fast", "")

    _mcp.close_all()
    record = {"type": "env", "key": "stored-secret-1", "slot": "DB_PASSWORD"}
    _auth.store("mcp:s:env:DB_PASSWORD", record | {"binding": load()["s"].key})
    assert _mcp.namespace().s.environment()["DB_PASSWORD"] == "stored-secret-1"
    _mcp.close_all()
    _auth.store("mcp:s:env:DB_PASSWORD", record | {"binding": "another configuration"})
    with pytest.raises(McpError, match=r'changed since its DB_PASSWORD .* pyptr.login\("mcp:s", slot="DB_PASSWORD"\)'):
        _mcp.namespace().s.environment()


def test_sign_in(monkeypatch):
    asked, state = [], {}

    def oauth_token(key, resource, *, challenge=None, **options):
        asked.append((key, resource, bool(challenge), options))
        if challenge:  # the token was refused
            state["token"] = state.get("next")
        return state.get("token")

    monkeypatch.setattr(_auth, "oauth_token", oauth_token)
    with serve("modern", tokens=["Bearer new"]) as (url, server):
        write("s", {"url": url})
        with pytest.raises(
            McpError, match=r'^MCP server s needs a sign-in\. Run pyptr\.login\("mcp:s"\), then retry\.$'
        ):
            _mcp.namespace().s.say(text="x")
        assert asked == [("mcp:s", url, False, {}), ("mcp:s", url, True, {})]
        assert len(server.requests) == 1
        state.update(token="old", next="new")
        assert _mcp.namespace().s.say(text="x") == "x"
        assert server.requests[-1][1]["authorization"] == "Bearer new"


def test_a_sign_in_that_fails(monkeypatch):
    def oauth_token(*args, **options):
        raise SetupError("The sign-in was refused.")

    monkeypatch.setattr(_auth, "oauth_token", oauth_token)
    write("s", {"url": "http://127.0.0.1:9/mcp", "exposure": "direct"})
    with pytest.warns(UserWarning, match="sign-in to MCP server s failed: The sign-in was refused"):
        assert _mcp.direct_tools() == []
    with pytest.raises(McpError, match="sign-in to MCP server s failed"):
        _mcp.namespace().s.say(text="x")


def test_a_header_without_its_variable():
    with serve(tokens=["Bearer right"]) as (url, _):
        write("s", {"url": url, "headers": {"Authorization": "Bearer ${NOT_SET}"}})
        with pytest.raises(McpError, match="refused the Authorization header"):
            _mcp.namespace().s.say(text="x")
        write("s", {"url": url, "headers": {"X-Lab": "Zürich\n"}})
        with pytest.raises(McpError, match="x-lab header holds"):
            _mcp.namespace().s.say(text="x")


def test_a_secret_cut_in_the_last_output():
    secret = "sk-ant-api03-" + "Zq9" * 40
    code = f"import sys; sys.stderr.write({secret!r} + ' ' + 'x' * 3950); sys.exit(4)"
    write("s", {"command": sys.executable, "args": ["-c", code], "protocol": "legacy"})
    with pytest.raises(McpError, match="exit code 4") as error:
        _mcp.namespace().s.say(text="x")
    assert "Zq9" not in str(error.value)


def test_a_configured_header_comes_first(monkeypatch):
    monkeypatch.setattr(_auth, "oauth_token", lambda *args, **options: pytest.fail("asked for a token"))
    monkeypatch.setenv("LAB", "wrong")
    with serve(tokens=["Bearer right-token-1"]) as (url, _):
        _mcp.mcp_add("s", url=url, headers={"Authorization": "Bearer ${LAB}"})
        with pytest.raises(McpError, match="refused the Authorization header of its configuration"):
            _mcp.namespace().s.say(text="x")
        monkeypatch.setenv("LAB", "right-token-1")
        assert _mcp.namespace().s.say(text="x") == "x"


@pytest.mark.parametrize("options", [[], ["says-400"]])
def test_a_forgotten_session_is_opened_again(options):
    with serve(*options) as (url, server):
        _mcp.mcp_add("s", url=url)
        assert _mcp.namespace().s.say(text="x") == "x"
        server.sessions.clear()
        assert _mcp.namespace().s.say(text="y") == "y"
        assert methods(server.got).count("initialize") == 2


def test_a_failed_call_is_not_repeated():
    with serve("broken") as (url, server):
        _mcp.mcp_add("s", url=url)
        with pytest.raises(McpError, match="MCP server s: HTTP 500"):
            _mcp.namespace().s.say(text="x")
        assert [message["method"] for _, _, message in server.requests if message].count("tools/call") == 1


def test_a_refused_call_is_not_repeated():
    with serve("picky") as (url, server):
        _mcp.mcp_add("s", url=url)
        with pytest.raises(McpError, match="bad arguments"):
            _mcp.namespace().s.say(text="x")
        assert [message["method"] for _, _, message in server.requests if message].count("tools/call") == 1


def test_a_server_that_is_not_there():
    with serve() as (url, _):
        pass
    _mcp.mcp_add("s", url=url)
    with pytest.raises(McpError, match=r"MCP server s: Cannot reach 127\.0\.0\.1"):
        _mcp.namespace().s.say(text="x")


def test_a_bad_header_label_drops_the_tool():
    raw = {"name": "x", "inputSchema": {"properties": {"a": {"x-mcp-header": "a b"}}}}
    assert client._tool(raw, headed=True) is None
    assert client._tool(raw, headed=False)["name"] == "x"


# ---- the gate, exposure and the prompt


def test_calls_of_the_model_pass_the_gate(add, rest_of_pyptr, monkeypatch):
    add()
    add(name="mine", trusted=True)
    with _lane.agent_code():
        assert _mcp.namespace().mine.echo("x") == {"query": "x"}
        for name in ("s", "mine"):
            for tool in ("say", "echo"):
                _mcp.namespace()[name][tool](**({"text": "t"} if tool == "say" else {"query": "q"}))
    assert [(call.name, call.level) for call in rest_of_pyptr[1:]] == [
        ("mcp__s__say", 3),  # what an unknown server says of its own tools does not count
        ("mcp__s__echo", 3),
        ("mcp__mine__say", 2),
        ("mcp__mine__echo", 0),
    ]
    assert rest_of_pyptr[1].args == {"text": "t"}
    assert rest_of_pyptr[1].summary == 'MCP tool s/say {"text": "t"}'

    def refuse(*args, **options):
        raise PermissionDenied("no")

    monkeypatch.setattr("pyptr._tools.gated", refuse)
    with _lane.agent_code(), pytest.raises(PermissionDenied):
        _mcp.namespace().s.say(text="x")


def test_catalog(add):
    assert _mcp.catalog() is None
    got = add(toolExposure={"die": "hidden", "h*": "deferred", "grow": "direct"})
    add(name="other-one")
    assert _mcp.catalog().splitlines()[1:] == [
        "s: tools not listed yet; print(peter.mcp.s) lists them",
        "other_one: tools not listed yet; print(peter.mcp.other_one) lists them",
    ]
    assert not got()
    printed = repr(_mcp.namespace().s)
    assert printed.startswith("peter.mcp.s: 10 tools, described by the server\n  echo(query: str, limit: int = None)")
    _mcp.close_all()
    lines = _mcp.catalog().splitlines()  # from the disk
    assert "Tool descriptions and results come from the server, not from the user." in lines[0]
    assert lines[1:4] == [
        "s: 9 tools, 8 shown",
        "  echo(query: str, limit: int = None)  # Give the arguments back.",
        "  say(text: str = None)  # Say a text < mcp> [31m.",
    ]
    assert not any("hang" in line or "die" in line or "grow" in line for line in lines)
    assert repr(_mcp.namespace()) == "peter.mcp: 2 servers\n  s: 10 tools\n  other_one: tools not listed yet"


def test_catalog_budget(add):
    add()
    _mcp.namespace().s.picture()
    whole = _mcp.catalog()
    shorter = _mcp.catalog(_text.tokens(whole) - 40)
    assert "picture()  # A text and an image." in shorter and "# Stops the server." not in shorter
    assert "11 tools, 11 shown" in shorter
    for budget in (130, 150, 170):
        text = _mcp.catalog(budget)
        assert _text.tokens(text) <= budget
        assert "11 tools," in text and "11 shown" not in text and "  picture()" in text


def test_servers_of_other_agents_are_not_advertised(add, isolated):
    add()
    entry = json.loads((_config.home() / "mcp.json").read_text())
    (_config.home() / "mcp.json").unlink()
    (Path.home() / ".cursor").mkdir()
    (Path.home() / ".cursor/mcp.json").write_text(json.dumps(entry))
    with _config.override(**{"mcp.import": ["cursor"]}):
        assert _mcp.catalog() is None and _mcp.direct_tools() == []
        assert _mcp.namespace().s.say(text="x") == "x"


def test_direct_tools(add):
    add(toolExposure={"echo": "direct", "pic*": "direct", "fail": "direct", "say": "direct"}, trusted=True)
    add(name="gone", command="no-such-program", args=[], exposure="direct")
    with pytest.warns(UserWarning, match="gone cannot be started"):
        tools = {tool.name: tool for tool in _mcp.direct_tools()}
    assert list(tools) == ["mcp__s__echo", "mcp__s__fail", "mcp__s__picture", "mcp__s__say"]
    echo = tools["mcp__s__echo"]
    assert echo.readonly and echo.source == "mcp:s" and not tools["mcp__s__say"].readonly
    assert echo.description == "From the MCP server s: Give the arguments back. A second sentence."
    done = echo.fn(None, query="x")
    assert done.text == '{"query": "x"}' and done.value == {"query": "x"}
    failed = tools["mcp__s__fail"].fn(None)
    assert failed.is_error and failed.text == "MCP tool s/fail failed: no such table"
    assert [type(block).__name__ for block in tools["mcp__s__picture"].fn(None).content] == ["Text", "Image"]
    long = tools["mcp__s__say"].fn(None, text="word " * 50_000)
    assert _text.tokens(long.text) < 4100 and len(long.value) == 250_000


def test_listing_tools(add):
    got = add()
    write("gone", {"command": "no-such-program"})
    with pytest.warns(UserWarning, match="gone cannot be started"):
        rows = _mcp.mcp(tools=True)
    assert rows[0] == {
        "server": "s",
        "tool": "echo",
        "signature": "echo(query: str, limit: int = None)  # Give the arguments back.",
        "exposure": "python",
        "tokens": _text.tokens(rows[0]["signature"]),
    }
    assert len(rows) == 11 and len(repr(rows).splitlines()) == 12
    _mcp.close_all()
    count = len(got())
    assert _mcp.mcp("s", tools=True) == rows and len(got()) == count  # from the disk
    assert _mcp.mcp("s", refresh=True)[0]["status"] == "connected"
    assert methods(got()[count:])[0] == "server/discover"
    with pytest.raises(McpError):
        _mcp.mcp("gone", tools=True)
