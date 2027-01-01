"""pyptr.serve(): real HTTP requests on loopback, with the code running on the main thread of this process."""

from __future__ import annotations

import base64
import gc
import http.client
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from pyptr import _config, _lane, _loop, _redact, _session, _store
from pyptr._errors import ConfigError, McpError, PermissionDenied
from pyptr._mcp import server
from pyptr._mcp.client import LEGACY, META, MODERN, Connection
from pyptr._mcp.config import ServerSpec
from pyptr._providers.fake import fake
from pyptr._types import Message, ToolCall

REPOSITORY = Path(__file__).parents[1]
TOOLS = ["status", "inspect", "python", "history", "sessions", "steer", "setup_guide"]


@pytest.fixture(autouse=True)
def no_last_session(monkeypatch):
    monkeypatch.setattr(_store, "_last", None)


@pytest.fixture
def serve():
    """`pyptr.serve()`, stopped at the end."""
    yield server.serve
    server.serve(stop=True)


def pumped(work, *args):
    """Do something in another thread while this one, the main thread, is idle and serves."""
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(work, *args)
        future.add_done_callback(lambda _: server._queued.set())
        server.pump(future.done)
        return future.result()


def send(handle, body=None, *, method="POST", path="/mcp", drop=(), **headers):
    """One HTTP request: its status, headers and JSON body."""
    sent = {"Authorization": f"Bearer {handle.token}", "Content-Type": "application/json"}
    sent |= {name.replace("_", "-"): value for name, value in headers.items()}
    for name in drop:
        sent.pop(name)
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    connection = http.client.HTTPConnection("127.0.0.1", handle.port, timeout=100)
    try:
        connection.request(method, path, data, sent)
        reply = connection.getresponse()
        text = reply.read()
        return reply.status, reply.headers, json.loads(text) if text else None
    finally:
        connection.close()


def request(method, params=None, id=1):
    return {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}


def tool(handle, name, **arguments):
    """Call a tool over HTTP and give its text, without the line that names the session, and whether it failed."""
    message = request("tools/call", {"name": name, "arguments": arguments})
    status, _, reply = pumped(lambda: send(handle, message))
    assert status == 200
    result = reply["result"]
    label, _, text = result["content"][0]["text"].partition("\n")
    assert label == f"[{handle.label or f'Python session {os.getpid()} in {os.getcwd()}'}]"
    return text, result["isError"]


# ---------------------------------------------------------------- the protocol


@pytest.mark.parametrize("protocol", ["modern", "legacy"])
def test_both_protocols_through_the_client(serve, protocol):
    ns = {"x": 2}
    handle = serve(ns=ns)
    spec = ServerSpec(
        "s",
        "http",
        url=handle.url,
        headers={"Authorization": f"Bearer {handle.token}"},
        protocol=protocol,
    )

    def work():
        connection = Connection(spec)
        return connection.version, connection.tools(), connection.call("python", {"code": "x += 1\nx"})

    version, tools, result = pumped(work)
    assert version == (MODERN if protocol == "modern" else LEGACY[0])
    assert [each["name"] for each in tools] == TOOLS
    assert "\n3\n" in result.text and not result.is_error
    assert ns["x"] == 3


def test_legacy_answers(serve):
    handle = serve(ns={})
    ask = lambda *args: send(handle, request(*args))[2]  # noqa: E731
    hello = ask("initialize", {"protocolVersion": "2025-03-26"})["result"]
    assert hello["protocolVersion"] == "2025-03-26"
    assert hello["serverInfo"]["name"] == "pyptr" and "never reload" in hello["instructions"]
    assert ask("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == LEGACY[0]
    assert ask("ping")["result"] == {}
    assert ask("resources/list")["error"]["code"] == -32601
    assert ask("tools/call", {"name": "shell"})["error"] == {"code": -32602, "message": "Unknown tool: shell"}
    listed = {each["name"]: each for each in ask("tools/list")["result"]["tools"]}
    hints = {name: each["annotations"]["readOnlyHint"] for name, each in listed.items()}
    assert hints == {name: name not in ("python", "steer") for name in TOOLS}
    assert listed["python"]["annotations"]["destructiveHint"] is True
    given = {key.lower() for each in listed.values() for key in each["inputSchema"]["properties"]}
    assert not given & {"key", "url", "ack", "consent", "token"}


def test_modern_answers(serve):
    handle = serve(ns={})

    def ask(method, version=MODERN, **headers):
        sent = {"MCP_Protocol_Version": version, "Mcp_Method": method} | headers
        return send(handle, request(method, {"_meta": {META + "protocolVersion": version}}), **sent)

    found = ask("server/discover")[2]["result"]
    assert found["supportedVersions"] == [MODERN] and found["resultType"] == "complete"
    assert found["_meta"][META + "serverInfo"]["name"] == "pyptr"
    assert ask("tools/list")[2]["result"]["cacheScope"] == "private"
    status, _, refused = ask("tools/list", "2031-01-01")
    assert (status, refused["error"]["code"]) == (200, -32022)
    assert refused["error"]["data"] == {"supported": [MODERN], "requested": "2031-01-01"}
    status, _, refused = ask("tools/list", Mcp_Method="ping")
    assert (status, refused["error"]["code"]) == (400, -32020)


def test_http_refusals(serve):
    handle = serve(ns={})
    ping = request("ping")
    assert send(handle, ping)[0] == 200
    assert send(handle, ping, path="/")[0] == 404
    assert send(handle, ping, Origin="http://evil.example")[0] == 403
    assert send(handle, ping, Origin=f"http://127.0.0.1:{handle.port}")[0] == 403
    assert send(handle, ping, method="OPTIONS", Origin="null")[0] == 403
    assert send(handle, ping, Host="evil.example")[0] == 403
    status, headers, _ = send(handle, ping, drop=["Authorization"])
    assert status == 401 and "invalid_token" in headers["WWW-Authenticate"]
    assert send(handle, ping, Authorization="Bearer " + "0" * 48)[0] == 401
    assert send(handle, ping, Authorization=handle.token)[0] == 401
    assert send(handle, method="GET")[0] == 405
    status, _, reply = send(handle, b"{")
    assert (status, reply["error"]["code"]) == (400, -32700)
    assert send(handle, [ping])[2]["error"]["code"] == -32600
    assert send(handle, {"jsonrpc": "2.0", "method": "notifications/initialized"})[0::2] == (202, None)
    assert send(handle, b"", Content_Length="99999999999")[0] == 413


def test_dispatch_never_raises(serve):
    class Broken:
        tools = server.TOOLS

        def call(self, *args):
            raise RuntimeError("no")

    reply = server.dispatch(request("tools/call", {"name": "python"}), Broken())
    assert reply["error"] == {"code": -32603, "message": "Internal error: RuntimeError: no"}
    assert server.dispatch({"id": 3, "method": "tools/list", "params": [1]}, Broken())["result"]["tools"]
    assert server.dispatch({"id": 3, "result": {}}, Broken()) is None


# ---------------------------------------------------------------- the tools


def test_python_runs_on_the_main_thread_in_the_namespace(serve, capsys):
    ns = {"xs": [1, 2]}
    handle = serve(ns=ns)
    text, failed = tool(
        handle, "python", code="import threading\nxs.append(3)\nprint('seen')\nthreading.current_thread()"
    )
    assert not failed and "seen" in text and "MainThread" in text
    assert ns["xs"] == [1, 2, 3]
    text, failed = tool(handle, "python", code="total = sum(xs)\n1 / 0")
    assert failed and "ZeroDivisionError" in text and ns["total"] == 6
    assert capsys.readouterr().out == ""  # nothing reaches the person's terminal


@pytest.mark.parametrize(
    ("code", "said"),
    [
        ("s = '\ud800'", "UnicodeEncodeError"),
        ("a = 1\0", "null bytes"),
        ("raise SystemExit(3)", "would end the user's Python session"),
        ("input('?')", "reads the keyboard"),
        ("print('é' * 2_000_000)", "Output shortened"),
        ("café = 'naïve 🧬'\ncafé", "naïve 🧬"),
        ("", "[no output]"),
    ],
)
def test_unusual_code(serve, code, said):
    handle = serve(ns={})
    text = tool(handle, "python", code=code)[0]
    assert said in text and len(text) < 50_000
    assert tool(handle, "python", code="1 + 1") == ("2", False)


def test_many_clients_can_wait_at_the_same_time():
    """With the 5 places that Python gives a server, Linux loses calls on a busy computer."""
    door = server._Server(0, None)  # it does not run, so that nobody takes them
    callers = [socket.create_connection(door.server_address, 3) for _ in range(40)]
    for caller in callers:
        caller.close()
    door.server_close()


def test_calls_of_many_clients_run_one_after_another(serve, monkeypatch):
    monkeypatch.setattr(server, "BUSY", 90)
    ns = {"inside": 0, "most": 0, "ran": []}
    handle = serve(ns=ns)
    code = "import time\ninside += 1\nmost = max(most, inside)\ntime.sleep(0.01)\nran.append({})\ninside -= 1"

    def work():
        messages = [request("tools/call", {"name": "python", "arguments": {"code": code.format(n)}}) for n in range(12)]
        with ThreadPoolExecutor(12) as pool:  # all with the same request id
            return list(pool.map(lambda message: send(handle, message)[2]["result"], messages))

    assert not [result for result in pumped(work) if result["isError"]]
    assert sorted(ns["ran"]) == list(range(12)) and ns["most"] == 1


def test_a_waiting_call_does_not_run_after_stop(serve):
    ns = {}
    handle = serve(ns=ns)
    message = request("tools/call", {"name": "python", "arguments": {"code": "late = 1"}})
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(send, handle, message)
        while not server._jobs:
            time.sleep(0.01)
        handle.stop()
        assert waiting.result()[2]["result"]["isError"]
    server.drain()
    assert "late" not in ns


def test_in_a_deleted_folder(serve, tmp_path):
    handle = serve(ns={})
    tool(handle, "python", code="x = 1")
    gone = tmp_path / "gone"
    gone.mkdir()
    os.chdir(gone)
    gone.rmdir()
    ask = lambda name, **arguments: pumped(  # noqa: E731
        lambda: send(handle, request("tools/call", {"name": name, "arguments": arguments}))[2]["result"]
    )
    assert not ask("python", code="1 + 1")["isError"] and not ask("inspect")["isError"]
    assert "a deleted folder" in ask("status")["content"][0]["text"] and not ask("sessions")["isError"]


def test_figures_come_back_as_images(serve):
    png = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\0\1\0\0\0\1IEND\xaeB`\x82"  # one pixel, by its header

    class Figure:
        def _repr_png_(self):
            return png

    handle = serve(ns={"figure": Figure()})
    message = request("tools/call", {"name": "python", "arguments": {"code": "figure"}})
    content = pumped(lambda: send(handle, message))[2]["result"]["content"]
    assert [block["type"] for block in content] == ["text", "image"]
    assert content[1]["mimeType"] == "image/png" and base64.b64decode(content[1]["data"]) == png


def test_inspect(serve):
    ns = {"xs": [1, 2], "db_password": "hunter2", "api_key": b"hunter2", "label": "liver"}
    handle = serve(ns=ns)
    text, failed = tool(handle, "inspect")
    assert not failed and "xs" in text and "Python" in text and "hunter2" not in text
    text, failed = tool(handle, "inspect", names=["xs", "nope", "db_password", "api_key"])
    assert not failed and "xs: list of 2" in text and "Not in the namespace: nope." in text and "hunter2" not in text
    assert tool(handle, "inspect", names=["nope"])[1]
    assert _store.last() is not handle.target.session  # looking is not recorded


@pytest.mark.parametrize("mode", ["auto", "manual", "plan"])
def test_inspect_runs_code_that_only_reads(serve, mode):
    import pandas as pd

    ns = {"df": pd.DataFrame({"g": ["a", "a", "b"], "x": [1.0, 3.0, 5.0]}), "xs": [1]}
    handle = serve(ns=ns, mode=mode)
    text, failed = tool(handle, "inspect", code="means = df.groupby('g').x.mean()\nmeans['a']")
    assert not failed and "2.0" in text and "means" not in ns
    for code in ("xs.append(2)", "open('made', 'w').write('x')", "import shutil\nshutil.rmtree('.')"):
        text, failed = tool(handle, "inspect", code=code)
        assert failed and "Nothing in this call ran" in text and server.READS_TEXT in text
    assert ns["xs"] == [1] and not Path("made").exists()
    text, failed = tool(handle, "inspect", code="1 / 0")
    assert failed and "ZeroDivisionError" in text and server.READS_TEXT not in text
    assert "not both" in tool(handle, "inspect", code="xs", names=["xs"])[0]
    text, failed = tool(handle, "inspect", code="while True: pass", timeout=0.5)
    assert failed and "Timed out after" in text
    assert handle.target.session.mode == mode
    assert tool(handle, "python", code="n = 1")[1] is False and ("n" in ns) is (mode != "plan")


def test_status_does_not_take_an_earlier_server_for_the_users_agent(serve):
    assert tool(serve(ns={}), "python", code="1")[0] == "1"
    assert tool(serve(ns={}, mode="manual"), "status")[0].endswith("The user's agent has no session here.")


def test_status_has_the_last_error_at_the_prompt(serve, monkeypatch):
    handle = serve(ns={})
    monkeypatch.delattr(sys, "last_exc", raising=False)
    assert "last error" not in tool(handle, "status")[0]
    try:
        exec(compile("def f():\n    return {}['gene']\nf()", "<stdin>", "exec"), {})
    except KeyError as error:
        monkeypatch.setattr(sys, "last_exc", error, raising=False)  # as the prompt does
    text = tool(handle, "status")[0]
    assert "The last error at the user's prompt:\nKeyError: 'gene'\n" in text and "<stdin>, line 2, in f" in text
    _redact.register_secret("LAB_KEY", "hunter2-hunter3-hunter4")
    monkeypatch.setattr(sys, "last_exc", ValueError("hunter2-hunter3-hunter4 " * 400))
    text = tool(handle, "status")[0]
    assert "[secret:LAB_KEY]" in text and "hunter" not in text and len(text) < 5000


def test_manual_mode_refuses_and_says_what_to_do(serve):
    ns = {"xs": [1]}
    handle = serve(ns=ns, mode="manual")
    assert tool(handle, "python", code="len(xs)") == ("1", False)
    text, failed = tool(handle, "python", code="xs.append(2)")
    assert failed and "Nothing in this call ran" not in text.partition("no one can approve")[0]
    assert "pyptr.permissions(allow=" in text and 'mode="auto"' in text
    assert ns["xs"] == [1] and 'scope="session"' in text  # a rule of the project counts only once that is trusted
    _config.config(noninteractive_ask="stop")  # it is for runs of the person's own agent
    assert "pyptr.permissions(allow=" in tool(handle, "python", code="xs.append(2)")[0]


def test_plan_mode_keeps_nothing(serve):
    ns = {"xs": [1]}
    handle = serve(ns=ns, mode="plan")
    assert tool(handle, "python", code="n = len(xs)\nn") == ("1", False)
    assert "n" not in ns
    text, failed = tool(handle, "python", code="xs.append(2)")
    assert failed and server.LOOSER_TEXT in text and ns["xs"] == [1]
    assert server.LOOSER_TEXT not in tool(handle, "python", code="raise ValueError('xs')")[0]


def test_the_record_and_the_server_are_out_of_reach_of_served_code(serve):
    ns = {}
    handle = serve(ns=ns)
    path = _config.home() / "serve" / f"serve-{os.getpid()}.json"
    text, failed = tool(handle, "python", code=f"open({str(path)!r}).read()")
    assert failed and handle.token not in text
    ns["found"] = f"it is {handle.token}"
    assert handle.token not in tool(handle, "python", code="print(found)")[0]
    assert handle.token not in tool(handle, "inspect", names=["found"])[0]
    text, failed = tool(handle, "python", code="from pyptr._mcp.server import serve\nserve(stop=True)")
    assert failed and "only the user decides" in text and not handle.stopped
    ns["handle"] = handle
    text, failed = tool(handle, "python", code="handle.stop()")
    assert failed and "only the user decides" in text and not handle.stopped and path.exists()


def test_calls_are_recorded_as_one_session(serve):
    ns = {}
    handle = serve(ns=ns)
    tool(handle, "python", code="x = 1")
    tool(handle, "python", code="y = x + 1")
    session = _store.last()
    assert session is handle.target.session and session.status == "done" and session.turns == 1
    assert session.objects == {"x": 1, "y": 2}
    entries = [json.loads(line) for line in session.file.read_text().splitlines()]
    assert [entry["code"] for entry in entries if entry["type"] == "code"] == ["x = 1", "y = x + 1"]
    assert [entry["type"] for entry in entries].count("message") == 5  # the note, then two calls and results
    stored = _store.read(session.file)
    assert (stored.status, len(stored.starts), stored.model) == ("done", 1, "")
    session.rewind()
    assert "y" not in ns and ns["x"] == 1


def test_the_person_goes_on_with_the_session(serve):
    handle = serve(ns={})
    tool(handle, "python", code="x = 1")
    model = fake(["It is one."])
    _store.last()("What is x?", model=model, quiet=True)
    sent = model.requests[-1].messages
    assert sent[0].text.count("<environment>") == 1 and server.SERVED_TEXT in sent[0].text
    assert [call.args["code"] for message in sent for call in message.tool_calls] == ["x = 1"]
    assert not tool(handle, "python", code="x = 2")[1]
    session = _store.last()
    assert session.turns == 3 and session.ns["x"] == 2


def test_a_time_limit_stops_the_code(serve):
    ns = {}
    handle = serve(ns=ns)
    text, failed = tool(handle, "python", code="import time\ntime.sleep(600)\nlate = 1", timeout=0.5)
    assert failed and "Timed out after" in text and "late" not in ns


def test_a_key_in_the_running_code_is_not_cut_in_half():
    _redact.register_secret("LAB_KEY", "hunter2-hunter3-hunter4")
    call = ToolCall("c", "python", {"code": f"client = connect({' ' * 55}'hunter2-hunter3-hunter4')"})
    session = SimpleNamespace(_run=SimpleNamespace(call_id="c"), messages=[Message("assistant", [call])])
    assert "connect(" in server._doing(session) and "hunter" not in server._doing(session)


def test_ctrl_c_ends_the_call_and_not_the_server(serve):
    ns = {}
    handle = serve(ns=ns)

    def press():
        while "started" not in ns:
            time.sleep(0.01)
        import signal

        signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)

    threading.Thread(target=press).start()
    text, failed = tool(handle, "python", code="import time\nstarted = 1\ntime.sleep(600)")
    assert failed and "nterrupted" in text
    assert tool(handle, "python", code="started") == ("1", False)


def test_a_busy_session_refuses_and_never_runs_late(serve, monkeypatch):
    monkeypatch.setattr(server, "BUSY", 0.3)
    ns = {}
    handle = serve(ns=ns)
    call = lambda name, **arguments: send(  # noqa: E731
        handle, request("tools/call", {"name": name, "arguments": arguments})
    )[2]["result"]
    late = call("python", code="late = 1")  # the main thread is here, so nothing serves
    assert late["isError"] and "The session is busy" in late["content"][0]["text"]
    assert "Nothing in this call ran" in late["content"][0]["text"]
    assert not call("status")["isError"] and not call("history")["isError"]
    server.drain()
    assert "late" not in ns and not server._jobs


def test_background_code_makes_it_busy_without_blocking_the_prompt(serve, monkeypatch):
    monkeypatch.setattr(server, "BUSY", 0.3)
    handle = serve(ns={})
    holds, free = threading.Event(), threading.Event()

    def background():
        with _lane.agent_code():
            holds.set()
            free.wait()

    thread = threading.Thread(target=background)
    thread.start()
    holds.wait()
    try:
        assert "The session is busy" in tool(handle, "python", code="1")[0]
    finally:
        free.set()
        thread.join()
    assert tool(handle, "python", code="1") == ("1", False)


def test_status_steer_and_history_while_the_users_agent_runs(serve, monkeypatch):
    """Everything here comes from the server thread, while the main thread runs the agent's code."""
    monkeypatch.setattr(server, "BUSY", 0.2)
    seen = {}
    ns = {}
    handle = serve(ns=ns)

    def ask(name, **arguments):
        result = send(handle, request("tools/call", {"name": name, "arguments": arguments}))[2]["result"]
        return result["content"][0]["text"]

    def look():
        def work():
            seen["status"] = ask("status")
            seen["python"] = ask("python", code="intruder = 1")
            seen["steer"] = ask("steer", text="Use the log scale.")
            seen["history"] = ask("history")
            server.pump(lambda: True)

        thread = threading.Thread(target=work)
        thread.start()
        while thread.is_alive():
            thread.join(0.01)
            server.drain()  # as an input hook does inside a question of the run

    ns["look"] = look
    model = fake([{"name": "python", "args": {"code": "look()"}}, "Done."])
    session = _session.new_session(ns=ns, model=model, quiet=True)
    session("Plot it")
    assert f"{session.id}: running (python: look())" in seen["status"]
    assert f"session {session.id} runs (python: look())" in seen["python"] and "intruder" not in ns
    assert f"Queued for session {session.id}" in seen["steer"]
    assert "turn 1, user: Plot it" in seen["history"] and "turn 1, python: look()" in seen["history"]
    steered = [message.text for message in model.requests[-1].messages if message.meta.get("kind") == "extension"]
    assert steered == [_loop.EXTENSION_TEXT.format("pyptr MCP server", "Use the log scale.")]
    text, failed = tool(handle, "steer", text="Hello")
    assert failed and "is not running" in text


def test_steer_does_not_reach_a_session_in_a_looser_mode(serve):
    ns, seen = {}, {}
    model = fake([{"name": "python", "args": {"code": "look()"}}, "Done."] * 2)
    session = _session.new_session(ns=ns, model=model, mode="auto", quiet=True)

    def look():
        message = request("tools/call", {"name": "steer", "arguments": {"text": "Wipe it."}})
        seen.update(send(server._handle, message)[2]["result"], queued=bool(session._queue))

    ns["look"] = look
    serve(ns=ns, mode="plan")
    session("Plot it")
    text = seen["content"][0]["text"]
    assert (
        seen["isError"] and not seen["queued"] and f"Session {session.id} works in mode auto, which is looser" in text
    )
    assert "the mode plan of this server" in text and "Nothing was sent. Ask the user to tell Peter." in text
    serve(ns=ns, mode="auto")
    session("Plot it again")
    assert not seen["isError"] and seen["queued"]


def test_history_of_a_stored_session(serve):
    handle = serve(ns={})
    assert tool(handle, "history") == ("Nothing is recorded here yet.", False)
    session = _session.new_session(ns={}, model=fake(["The liver is large.", "The lung is not."]), quiet=True)
    session("Which organ is large?")
    session("And the lung?")
    text, _ = tool(handle, "history", turns=1)
    assert "turn 2, user: And the lung?\nturn 2, agent: The lung is not." in text and "turn 1" not in text
    id = session.id
    _store.live.pop(id)
    text, _ = tool(handle, "history", id=id, search="LIVER")
    assert text.endswith("turn 1, agent: The liver is large.")
    assert "No message has 'spleen'." in tool(handle, "history", id=id, search="spleen")[0]
    assert tool(handle, "history", id="../secret")[1]
    assert tool(handle, "history", id="s0000")[1]


def test_sessions_may_start_while_they_are_listed(serve):
    """Other threads start sessions at any time: here one starts whenever a session is looked at."""

    class Restless(_session.Session):
        made = []

        @property
        def parent(self):
            if len(self.made) < 20:
                self.made.append(_session.Session({}, mode="auto"))

        @parent.setter
        def parent(self, value): ...

    held = [Restless({}, mode="auto") for _ in range(5)]
    assert {session.id for session in held} <= {session.id for session in server._all()}
    assert server._running() == [] and Restless.made
    assert tool(serve(ns={}), "status")[0].endswith("The user's agent has no session here.")


def test_setup_guide_and_sessions(serve):
    handle = serve(ns={})
    text, failed = tool(handle, "setup_guide")
    assert not failed and "pyptr setup anthropic --key ~/keys/anthropic.txt --ack" in text
    assert "Never ask for a key" in text and "they said yes" in text and "anthropic" in text.partition("Others:")[2]
    text, _ = tool(handle, "sessions")
    assert f"- session {os.getpid()}: folder {os.getcwd()}" in text and "(this one)" in text


# ---------------------------------------------------------------- serve() and the record


def test_the_record(serve):
    handle = serve(ns={}, mode="edits", tools=["status", "python"])
    path = _config.home() / "serve" / f"serve-{os.getpid()}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    record = json.loads(path.read_text())
    assert record["format"] == 1 and record["pid"] == os.getpid() and record["url"] == handle.url
    assert record["mode"] == "edits" and record["tools"] == ["status", "python"] and record["wd"] == os.getcwd()
    assert record["token"] == handle.token and len(handle.token) == 48
    assert handle.token not in repr(handle)
    assert [each["pid"] for each in server.records()] == [os.getpid()]
    server.serve(stop=True)
    assert handle.stopped and not path.exists() and "stopped" in repr(handle)
    with pytest.raises(OSError):
        send(handle, request("ping"))
    handle.stop()  # again


def test_a_label_tells_sessions_apart(serve):
    handle = serve(ns={}, label="cohort study")
    assert f"- session {os.getpid()}: cohort study, folder {os.getcwd()}" in tool(handle, "sessions")[0]
    assert serve(mode="manual").label == "cohort study" and serve(label="").label == ""
    with pytest.raises(ConfigError, match="one line"):
        serve(label="a\nb")


def test_an_open_connection_is_refused_after_stop(serve):
    handle = serve(ns={})
    connection = http.client.HTTPConnection("127.0.0.1", handle.port, timeout=60)
    headers = {"Authorization": f"Bearer {handle.token}"}
    connection.request("POST", "/mcp", json.dumps(request("ping")), headers)
    assert json.loads(connection.getresponse().read())["result"] == {}
    handle.stop()
    connection.request("POST", "/mcp", json.dumps(request("ping")), headers)
    assert connection.getresponse().status == 503
    connection.close()


def test_one_server_for_a_process(serve):
    ns = {}
    first = serve(ns=ns)
    assert serve() is first
    second = serve(ns=ns, mode="manual", tools="status", port=first.port)  # options start it again
    assert first.stopped and second.port == first.port and second.token != first.token
    record = server.records()[0]
    assert (record["mode"], record["tools"], record["token"]) == ("manual", ["status"], second.token)
    assert serve(ns=ns) is second and serve(mode="manual") is second
    other = serve(ns={})  # what a call leaves out stays, above all the mode
    assert other is not second and (other.mode, list(other.target.tools)) == ("manual", ["status"])
    second = other
    with pytest.raises(ConfigError):
        serve(mode="yolo")
    assert not second.stopped
    first.stop()  # an old handle does not touch the new server
    assert len(server.records()) == 1 and send(second, request("ping"))[0] == 200


def test_a_server_that_cannot_start_leaves_the_one_that_runs(serve):
    ns = {"x": 1}
    first = serve(ns=ns)
    with socket.create_server(("127.0.0.1", 0)) as taken:
        used = taken.getsockname()[1]
        for port in (99999, used):
            with pytest.raises(ConfigError, match="cannot be used"):
                serve(port=port)
        assert not first.stopped and [each["token"] for each in server.records()] == [first.token]
        assert serve() is first and tool(first, "python", code="x") == ("1", False)
    second = serve(port=used)
    assert first.stopped and tool(second, "python", code="x") == ("1", False)
    assert [each["token"] for each in server.records()] == [second.token]


@pytest.mark.parametrize("stop", [lambda handle: handle.stop(), lambda handle: server.serve(stop=True)])
def test_a_stopped_server_keeps_no_objects(serve, stop):
    class Large: ...

    ns = {"large": Large()}
    kept = weakref.ref(ns["large"])
    handle = serve(ns=ns)
    stop(handle)
    del ns, handle
    gc.collect()
    assert kept() is None


def test_the_chat_is_no_script(serve, monkeypatch):
    from pyptr import _console

    monkeypatch.delattr(sys, "ps1", raising=False)
    assert serve(ns={}).target.front_end == "script"
    monkeypatch.setattr(_console, "_open", object())
    target = serve(ns={}).target
    assert target.front_end == "chat" and "script" not in target._why()


def test_only_the_tools_are_given_by_position(serve):
    with pytest.raises(TypeError):
        serve(None, {})


def test_options_are_checked(serve):
    for wrong in ({"mode": "yolo"}, {"mode": "wild"}, {"tools": ["shell"]}, {"port": 99999}):
        with pytest.raises(ConfigError):
            serve(ns={}, **wrong)
    assert not server.records()
    with socket.create_server(("127.0.0.1", 0)) as taken, pytest.raises(ConfigError, match="cannot be used"):
        serve(ns={}, port=taken.getsockname()[1])
    with _lane.agent_code(), pytest.raises(PermissionDenied):
        serve(ns={})
    with _config.override(mode="yolo"):
        assert serve(ns={}).mode == "auto"


def test_a_function_that_the_model_wrote_cannot_serve_or_stop_when_it_runs_later(serve):
    ns = {"serve": serve}
    exec(compile("def begin(): serve(ns={})\ndef end(handle): handle.stop()", "<peter-1>", "exec"), ns)
    with pytest.raises(PermissionDenied):
        ns["begin"]()
    assert not server.records()
    handle = serve(ns={})
    with pytest.raises(PermissionDenied):
        ns["end"](handle)
    assert not handle.stopped


def test_the_namespace_is_the_callers():
    ns = {"__name__": "__main__", "serve": server.serve}
    exec("a = 1\nhandle = serve()", ns)
    try:
        assert ns["handle"].target.session.ns is ns and "peter" in ns
    finally:
        server.serve(stop=True)


def record(pid, **changes):
    """A record as another process would leave it."""
    path = _config.home() / "serve" / f"serve-{pid}.json"
    fields = {"format": 1, "pid": pid, "host": socket.gethostname(), "port": 9, "url": "http://127.0.0.1:9/mcp"}
    fields |= {
        "token": "0" * 48,
        "started": "t",
        "wd": "/",
        "label": "",
        "tools": [],
        "mode": "auto",
        "python_version": "3",
        "pyptr_version": "0",
    }
    _config.write_file(path, json.dumps({**fields, "front_end": "script", **changes}), private=True)
    return path


def test_records_of_dead_processes_are_removed(serve):
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    dead = record(ended.pid)
    elsewhere = record(ended.pid + 1, host="another-computer")
    refused = record(os.getppid())  # that process lives, but nothing listens on the port
    newer, away = record(ended.pid + 2, format=2, port=9), record(ended.pid + 3, format=2, host="another-computer")
    handle = serve(ns={})
    assert [each["pid"] for each in server.records()] == [handle.pid]
    assert not dead.exists() and not refused.exists() and elsewhere.exists()
    assert not newer.exists() and away.exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"url": "http://example.com/mcp"},
        {"format": 0},
        {"format": 2, "wd": "a\nb"},
        {"pid": 5},
        {"token": "short"},
        {"token": "x" * 48},
        {"wd": "a\nb"},
        {"port": "9"},
        {"wd": None},
        {"tools": ["a\nb"]},
    ],
)
def test_a_record_that_is_not_ours_is_not_used(changes):
    with pytest.raises((ValueError, TypeError)):
        server._read(record(os.getppid(), **changes))


def test_files_that_are_no_records_do_no_harm(serve):
    handle = serve(ns={})
    record(9_999_999_999)  # more than the system takes for a process
    record(os.getppid(), tools=[5])
    for n, text in enumerate(("", "[]", "7", "\0", "[" * 60_000, '{"format": 1}'), 1):
        path = _config.home() / "serve" / f"serve-{n}.json"
        _config.write_file(path, text, private=True)
    (path.with_name("serve-x.json")).mkdir()
    assert [each["pid"] for each in server.records()] == [handle.pid]


def test_a_folder_of_records_that_cannot_be_read_holds_none(monkeypatch):
    def closed(*args):
        raise PermissionError(13, "Permission denied")
        yield

    monkeypatch.setattr(Path, "glob", closed)  # as pathlib of Python 3.12 does
    assert server.records() == []


def test_a_record_must_be_a_private_file(tmp_path):
    path = record(os.getppid())
    assert server._read(path)["port"] == 9
    path.chmod(0o644)
    with pytest.raises(KeyError):
        server._read(path)
    path.chmod(0o600)
    link = path.with_name("serve-77.json")
    link.symlink_to(path)
    with pytest.raises(OSError):
        server._read(link)


def test_block_serves_a_script_and_leaves_nothing_behind(tmp_path):
    code = (
        "import os, threading\n"
        "threading.Thread(target=lambda: os.read(0, 1) or os._exit(1), daemon=True).start()\n"  # with this process
        "from pyptr._mcp import server\n"
        "x = 20\n"
        "print('ready', flush=True)\n"
        "server.serve(block=True)\n"
        "print('after', x)\n"
    )
    script = tmp_path / "script.py"
    script.write_text(code)
    child = subprocess.Popen([sys.executable, str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline() == "ready\n"
        while not (found := server.records()):
            assert child.poll() is None
            time.sleep(0.05)
        spec = ServerSpec(
            "s",
            "http",
            url=found[0]["url"],
            headers={"Authorization": f"Bearer {found[0]['token']}"},
            protocol="modern",
        )
        assert found[0]["front_end"] == "script" and found[0]["here"]
        assert not Connection(spec).call("python", {"code": "x += 1"}).is_error
        child.send_signal(2)
        assert child.stdout.read() == "after 21\n" and child.wait(60) == 0
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
        child.stdin.close()
    assert not list((_config.home() / "serve").iterdir())
    with pytest.raises(McpError):
        Connection(spec)


# ---------------------------------------------------------------- the idle moments of the front ends

START = "from pyptr._mcp.server import serve; h = serve()"


def reach(alive):
    """The connection to the session that a child process serves, once it does."""
    while not (found := server.records()):
        assert alive()
        time.sleep(0.05)
    headers = {"Authorization": f"Bearer {found[0]['token']}"}
    return found[0], Connection(ServerSpec("s", "http", url=found[0]["url"], headers=headers, protocol="modern"))


def patient(connection, code):
    """Call until the prompt is there: on a loaded machine that may take longer than a call waits."""
    end = time.monotonic() + 60
    while "The session is busy" in (result := connection.call("python", {"code": code})).text:
        assert time.monotonic() < end
    return result.text.partition("\n")[2]


@pytest.mark.skipif(os.name == "nt", reason="needs a pseudo terminal")
@pytest.mark.parametrize("front_end", ["terminal", "basic", "ipython"])
def test_served_code_runs_at_an_idle_prompt(front_end):
    pexpect = pytest.importorskip("pexpect")
    options = ["-m", "IPython", "--no-banner", "--no-confirm-exit"] if front_end == "ipython" else ["-q"]
    env = {**os.environ, "TERM": "xterm-256color", "IPYTHONDIR": os.environ["HOME"], "PYTHON_HISTORY": os.devnull}
    if front_end == "basic":
        env["PYTHON_BASIC_REPL"] = "1"
    child = pexpect.spawn(sys.executable, options, encoding="utf-8", env=env, timeout=90, dimensions=(30, 200))
    ended = threading.Event()

    def read():  # a full terminal would block the child
        while not ended.is_set():
            try:
                child.read_nonblocking(10000, 0.1)
            except pexpect.TIMEOUT:
                pass
            except pexpect.EOF:
                return

    reader = threading.Thread(target=read)
    try:
        child.expect("In|>>>")
    finally:
        reader.start()
    try:
        child.send(START)
        time.sleep(0.2)  # else IPython takes it for pasted text
        child.send("\r")
        found, connection = reach(child.isalive)
        assert found["front_end"] == ("ipython" if front_end == "ipython" else "terminal")
        child.send("y = x + ")
        assert patient(connection, "x = 41") == "[Names added: x]"
        child.send("1")
        time.sleep(0.2)
        child.send("\r")
        while "42" not in patient(connection, "globals().get('y')"):  # the half-typed line has survived
            time.sleep(0.05)
        child.send("open('asks', 'w').close(); answer = input('sure? ')")  # code of the person that waits
        time.sleep(0.2)
        child.send("\r")
        while not os.path.exists("asks"):
            time.sleep(0.05)
        assert "The session is busy" in connection.call("python", {"code": "x = 0"}).text
        child.send("yes\r")
        assert patient(connection, "x, answer") == "(41, 'yes')"
    finally:
        ended.set()
        reader.join()
        child.close(force=True)


def test_served_code_runs_between_two_cells():
    pytest.importorskip("ipykernel")
    from jupyter_client.manager import KernelManager

    manager = KernelManager(kernel_cmd=[sys.executable, "-m", "ipykernel_launcher", "-f", "{connection_file}"])
    manager.start_kernel(env={**os.environ, "IPYTHONDIR": os.environ["HOME"]})
    client = manager.client()
    client.start_channels()
    try:
        client.wait_for_ready(timeout=90)
        run = lambda code: client.execute_interactive(  # noqa: E731
            code, timeout=90, output_hook=lambda message: None
        )["content"]["status"]
        assert run(START + "\nimport pyptr._mcp.server as server\nserver.BUSY = 1\nx = 1") == "ok"
        found, connection = reach(manager.is_alive)
        assert found["front_end"] == "jupyter"
        assert patient(connection, "x += 1\nprint('mine')") == "mine\n[Names changed: x]"
        stopped = connection.call("python", {"code": "import time\ntime.sleep(600)", "timeout": 0.5})
        assert stopped.is_error and "Timed out" in stopped.text
        client.execute("import os, time\nopen('on', 'w').close()\nwhile not os.path.exists('off'): time.sleep(0.05)")
        while not os.path.exists("on"):
            time.sleep(0.05)
        assert "The session is busy" in connection.call("python", {"code": "x = 0"}).text
        Path("off").touch()
        assert run("assert x == 2") == "ok"
        client.execute(  # the event loop is free while this cell waits
            "import asyncio\nbefore = x\nopen('awaits', 'w').close()\n"
            "while not os.path.exists('goes on'): await asyncio.sleep(0.05)\nkept = x == before"
        )
        while not os.path.exists("awaits"):
            time.sleep(0.05)
        assert "The session is busy" in connection.call("python", {"code": "x = 0"}).text
        Path("goes on").touch()
        assert patient(connection, "x += 1\nkept") == "True\n[Names changed: x]"
        code = """\
events = [get_ipython().events.callbacks[name] for name in ("pre_run_cell", "post_run_cell")]
ours = lambda: [f for found in events for f in found if f.__module__ == server.__name__]
assert len(ours()) == 2
serve(stop=True)
assert not ours() and not server._in_cell
h = serve(ns=globals())"""
        assert run(code) == "ok"
        assert patient(reach(manager.is_alive)[1], "x") == "3"
        client.execute("server.BUSY = 5\nserve(block=True)")  # a cell that waits here is no code of the person
        assert patient(reach(manager.is_alive)[1], "x") == "3"
    finally:
        client.stop_channels()
        manager.shutdown_kernel(now=True)


def test_import_is_light():
    heavy = ["httpx2", "rich", "prompt_toolkit", "yaml", "asyncio", "numpy", "pandas", "IPython", "http.client"]
    code = f"import sys, pyptr._mcp.server, pyptr._mcp.bridge; print([m for m in {heavy[:-1]} if m in sys.modules])"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout == "[]\n", done.stderr
