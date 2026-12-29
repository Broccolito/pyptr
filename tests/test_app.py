"""peter.app(): static check, versions, serving over loopback, the gate of a served app, and the browser check."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from pyptr import _app, _config, _gate, _lane, _redact, _ui
from pyptr._app import app, artifacts
from pyptr._errors import ConfigError, PermissionDenied, PyptrError, SetupError
from pyptr._evaluate import evaluate
from pyptr._types import Answer
from pyptr._undo import Checkpoints

os.environ["MPLCONFIGDIR"] = os.path.join(tempfile.gettempdir(), "pyptr-tests-matplotlib")  # its font cache is slow
HERE = Path(".pyptr/artifacts")
FILE = """
async def app(scope, receive, send):
    if scope["type"] != "http":
        raise RuntimeError("no lifespan")
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/html")]})
    await send({"type": "http.response.body", "body": BODY})
"""


@pytest.fixture(autouse=True)
def stand_ins(monkeypatch):
    """The gate's entry for members as the contract gives it, no browser window, and no app left behind."""

    def gated(name, args, fn, *, level=None, summary=""):
        calls.append((name, args, level))
        if not _lane.in_agent():
            return fn()
        with _gate.trusted():
            return fn()

    calls: list = []
    monkeypatch.setattr("pyptr._tools.gated", gated, raising=False)
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url))
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    opened: list = []
    yield SimpleNamespace(calls=calls, opened=opened)
    _app._stop_all()


@pytest.fixture
def no_browser(monkeypatch):
    monkeypatch.setattr(_app, "_browser", lambda playwright: None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)


@pytest.fixture
def agent(monkeypatch):
    """Runs code as the python tool does. `run` stands for the kernel's Run."""
    notices: list = []
    kept: list = []
    guard = _gate.Guard("auto", _config.project_root(), _gate.rules(), None, on_write=lambda p, **k: kept.append(p))
    session = SimpleNamespace(emit=lambda type, **data: notices.append((type, data)))
    run = SimpleNamespace(guard=guard, session=session)
    monkeypatch.setitem(sys.modules, "pyptr._loop", SimpleNamespace(current_run=lambda: run))

    def execute(code, ns):
        with _lane.agent_code(), _gate.armed(guard):
            return evaluate(textwrap.dedent(code), ns)

    return SimpleNamespace(execute=execute, guard=guard, notices=notices, kept=kept)


def page(body, status=200):
    async def serve(scope, receive, send):
        if scope["type"] != "http":
            raise RuntimeError("no lifespan")
        text = body() if callable(body) else body
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"text/html")]})
        await send({"type": "http.response.body", "body": text.encode()})

    return serve


def fetch(url, **headers):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as reply:
            return reply.status, reply.read().decode(), reply.headers
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read().decode(), error.headers


def write(id, source=FILE):
    file = HERE / id / "app.py"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(source)
    return file


def stored(id):
    return json.loads((HERE / id / "artifact.json").read_text())


# ---------------------------------------------------------------- app objects


def test_an_app_object_is_served_on_live_objects_replaced_and_stopped(no_browser, stand_ins):
    rows = ["a"]
    first = app("demo", page(lambda: ",".join(rows)))
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/\?pyptr_token=[0-9a-f]{32}", first.url)
    assert first.version == 0 and first.errors == [] and first.running
    assert fetch(first.url)[1] == "a"
    rows.append("b")
    assert fetch(first.url)[1] == "a,b"
    assert str(first).splitlines()[:2] == [
        f"artifact  demo  ->  {first.url}   (running in background)",
        "checks: parse skipped | launch ok | http ok | session skipped",
    ]
    assert "HTTP-only check: Playwright is not installed" in str(first) and first.screenshot is None

    old = first.url
    second = app("demo", page("new"), title="Demo")
    assert fetch(second.url)[1] == "new"
    assert not first.running and first.url is None
    with pytest.raises(urllib.error.URLError):
        fetch(old)
    assert artifacts() == [{"id": "demo", "title": "Demo", "url": second.url, "version": 0, "running": True}]
    first.stop()  # the replaced app does not stop the one that replaced it
    assert second.running

    port = int(re.search(r":(\d+)/", second.url)[1])
    assert artifacts("demo", stop=True) is second
    assert not second.running and second.url is None and "(stopped)" in str(second)
    socket.create_server(("127.0.0.1", port)).close()  # the port is free again
    assert artifacts() == []
    assert not HERE.exists()  # an object has no file
    assert {(name, args["action"], level) for name, args, level in stand_ins.calls} == {
        ("app", "serve", 2),
        ("app", "stop", 2),
    }


def test_the_port_can_be_chosen_and_kept(no_browser):
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        with pytest.raises(PyptrError, match=r"^Artifact demo did not start \(stage launch\): OSError"):
            app("demo", page("x"), port=port)
    assert f":{port}/" in app("demo", page("one"), port=port).url
    assert f":{port}/" in app("demo", page("two"), port=port).url


def test_only_the_address_with_the_token_opens_the_app(no_browser):
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect

    async def echo(scope, receive, send):
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.send", "text": "hello"})
            await receive()
        else:
            await page("ok")(scope, receive, send)

    url = app("demo", echo).url
    bare, _, token = url.partition("?pyptr_token=")
    assert "127.0.0.1" in bare
    assert fetch(bare)[:2] == (403, "Forbidden: open this artifact with the URL that pyptr printed.\n")
    assert fetch(f"{bare}?pyptr_token={'0' * 32}")[0] == 403
    status, _, headers = fetch(url)
    cookie = headers["set-cookie"]
    assert status == 200 and token in cookie and "HttpOnly; SameSite=Strict" in cookie
    cookie = cookie.partition(";")[0]
    assert fetch(bare + "assets/x.js", Cookie=f"other=1; {cookie}")[0] == 200
    host = bare.removeprefix("http://").rstrip("/")
    assert fetch(bare, Cookie=cookie, Origin=f"http://{host}")[0] == 200
    assert fetch(bare, Cookie=cookie, Origin="http://127.0.0.1:1")[0] == 403

    with pytest.raises(InvalidStatus):
        connect(f"ws://{host}/ws")
    with pytest.raises(InvalidStatus):
        connect(f"ws://{host}/ws", additional_headers={"Cookie": cookie}, origin="http://127.0.0.1:1")
    with connect(f"ws://{host}/ws", additional_headers={"Cookie": cookie}, origin=f"http://{host}") as ws:
        assert ws.recv(timeout=30) == "hello"


def test_an_app_that_fails_a_request_is_reported_and_stays_up(no_browser):
    def broken():
        raise KeyError("gene")

    found = app("demo", page(broken))
    assert found.checks["http"] is False and found.checks["session"] is None and found.running
    assert found.errors[0] == "Artifact demo failed at stage http: it answered HTTP 500."
    assert found.errors[1].startswith("KeyError: 'gene'\n  test_app.py, line ")
    assert "http FAILED | session skipped\n  Artifact demo failed" in str(found)
    assert "HTTP 404" in app("demo", page("x", 404)).errors[0]


def test_errors_of_later_requests_are_added(no_browser):
    data = {"x": "fine"}
    found = app("demo", page(lambda: data["x"]))
    assert found.errors == []
    del data["x"]
    for _ in range(3):
        assert fetch(found.url)[0] == 500
    assert len(found.errors) == 1 and "KeyError: 'x'" in found.errors[0]


def test_a_failing_start_names_its_reason(no_browser):
    async def refuses(scope, receive, send):
        await receive()
        try:
            raise ValueError("no database")
        except ValueError as error:
            await send({"type": "lifespan.startup.failed", "message": str(error)})
            raise

    with pytest.raises(PyptrError, match=r"\(stage launch\): ValueError: no database\n  test_app.py, line"):
        app("demo", refuses)
    assert artifacts() == []


def test_the_server_that_does_not_come_up_is_given_up(no_browser, monkeypatch):
    monkeypatch.setattr(_app, "START_LIMIT", 0.2)

    release = threading.Event()

    async def waits(scope, receive, send):
        await receive()
        while not release.is_set():
            await asyncio.sleep(0.05)

    with pytest.raises(PyptrError, match="it did not start within"):
        app("demo", waits)
    release.set()


def test_what_is_not_an_app(no_browser):
    with pytest.raises(TypeError, match=r"ASGI application such as shiny.App\(app_ui, server\), not int"):
        app("demo", 3)


@pytest.mark.parametrize("id", ["Bad_ID", "con", "lpt1", "-a", "", "a" * 64, "../x", "a\n", None])
def test_ids(id):
    with pytest.raises(ValueError, match="`id` must be 1-63 lower-case letters"):
        app(id, page("x"))
    assert not HERE.exists()


def test_the_missing_dependency_is_named_before_anything_is_written(monkeypatch):
    write("demo")
    real = _app.importlib.util.find_spec
    monkeypatch.setattr(
        _app.importlib.util, "find_spec", lambda name, *a: None if name == "uvicorn" else real(name, *a)
    )
    with pytest.raises(SetupError, match=r'pip install "pyptr\[app\]"'):
        app("demo")
    assert [p.name for p in (HERE / "demo").iterdir()] == ["app.py"]
    assert app("demo", launch=False).version == 1  # it needs no server


def test_the_browser_opens_when_a_person_is_here(no_browser, stand_ins):
    app("demo", page("x"))
    assert stand_ins.opened == []
    url = app("demo", page("x"), open=True).url
    assert stand_ins.opened == [url]
    with _config.override(interactive=True):
        app("demo", page("x"), open=False)
        assert len(stand_ins.opened) == 1
        app("demo", page("x"))
        assert len(stand_ins.opened) == 2
    artifacts("demo", open=True)
    assert len(stand_ins.opened) == 3


def test_apps_stop_when_python_exits():
    code = f"""
    import sys, types
    import pyptr._tools
    pyptr._tools.gated = lambda name, args, fn, **k: fn()
    sys.modules["playwright.sync_api"] = None
    from pyptr._app import app
    {textwrap.indent(FILE.strip(), "    ").strip()}
    BODY = b"x"
    import atexit
    atexit.register(lambda: print("before"))
    a = app("demo", app=app_)
    atexit.register(lambda: print("running", a.running))
    import pyptr._app as m
    close = m.Artifact._close
    m.Artifact._close = lambda self: (close(self), print("stopped", self.running))
    """.replace("async def app(", "async def app_(")
    done = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], capture_output=True, text=True, timeout=100)
    assert done.stdout.split("\n")[:3] == ["running True", "stopped False", "before"], done.stderr
    assert done.returncode == 0 and done.stderr == ""


def test_errors_are_short_without_secrets_and_the_last_ten(no_browser, capfd):
    _redact.register_secret("DEMO_KEY", "hunter2-hunter2-hunter2")
    asked = iter(range(100))

    def broken():
        raise ValueError(f"\u4e2d {next(asked)} hunter2-hunter2-hunter2 " + "z" * 200_000)

    found = app("demo", page(broken))
    for _ in range(12):
        assert fetch(found.url)[0] == 500
    assert len(found.errors) == 10
    assert found.errors[0].startswith("ValueError: \u4e2d 3 [secret:DEMO_KEY]")
    assert "ValueError: \u4e2d 12 " in found.errors[-1]
    assert max(map(len, found.errors)) < 5000 and "hunter2" not in str(found)
    assert capfd.readouterr() == ("", "")  # no traceback of the server in the person's terminal


def test_strange_requests_are_refused(no_browser):
    found = app("demo", page("ok"))
    bare, _, query = found.url.partition("?")
    host = bare.removeprefix("http://").rstrip("/")
    for line, header in (
        (f"/?{query}", "Origin: http://[bad"),
        (f"/?{query}", "Origin: null"),
        (f"/?{query}", f"Origin: http://{host}.evil.example"),
        ("/?pyptr_token=%ff%fe", "Accept: */*"),
        ("/?pyptr_token=", "Cookie: ;;=;\xff"),
        ("//evil", "Cookie: pyptr_1=x"),
    ):
        with socket.create_connection(("127.0.0.1", int(host.partition(":")[2])), timeout=30) as client:
            client.sendall(f"GET {line} HTTP/1.1\r\nHost: {host}\r\n{header}\r\n\r\n".encode("latin-1"))
            assert client.recv(100).startswith(b"HTTP/1.1 403"), (line, header)
    assert found.errors == [] and fetch(found.url)[0] == 200


def test_calls_at_the_same_time_leave_one_app(no_browser):
    found: list = []
    threads = [threading.Thread(target=lambda: found.append(app("demo", page("x")))) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(found) == 6 and sum(one._thread.is_alive() for one in found) == 1
    assert artifacts("demo").running


def test_a_request_that_blocks_the_server_does_not_block_stop(no_browser, monkeypatch):
    monkeypatch.setattr(_app, "STOP_LIMIT", 0.5)
    asked, release = threading.Event(), threading.Event()
    calls = iter([None])

    def slow():
        if next(calls, 0) is not None:
            asked.set()
            release.wait(60)
        return "x"

    found = app("demo", page(slow))
    client = threading.Thread(target=lambda: fetch(found.url))
    url = found.url
    client.start()
    assert asked.wait(30)
    found.stop()
    assert found.url is None and not found.running and artifacts() == []
    assert "A request is still running" in str(found) and url not in str(found)
    release.set()
    client.join(30)
    found._thread.join(30)
    assert not found._thread.is_alive()


def test_an_open_page_does_not_hold_up_stop(no_browser):
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect

    async def chat(scope, receive, send):
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
            await receive()
        else:
            await page("ok")(scope, receive, send)

    found = app("demo", chat)
    with connect(found.url.replace("http", "ws")) as ws:
        found.stop()
        assert found.notes == found.notes[:1] and not found._thread.is_alive()
        with pytest.raises(ConnectionClosed):
            ws.recv(timeout=30)


def test_the_listing_makes_no_files():
    assert artifacts() == [] and not Path(".pyptr").exists()


# ---------------------------------------------------------------- app files


def test_versions_are_kept(no_browser):
    BODY = b"one"
    file = write("demo")
    first = app("demo", title="Demo")
    assert first.version == 1 and first.checks == {"parse": True, "launch": True, "http": True, "session": None}
    assert fetch(first.url)[1] == "one"
    assert "(v001, running in background)" in str(first)
    file.write_text(FILE + "\nBODY = BODY + b'!'\n")
    second = app("demo")
    assert second.version == 2 and second.title == "Demo" and fetch(second.url)[1] == "one!"
    assert BODY == b"one"  # the app's own names stay out of the session
    assert (HERE / "demo/v001/app.py").read_text() == FILE
    kept = stored("demo")
    assert kept["id"] == "demo" and kept["title"] == "Demo" and kept["current"] == 2
    assert [row["n"] for row in kept["versions"]] == [1, 2]
    assert kept["versions"][0]["checks"]["http"] is True
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", kept["created"])

    second.stop()
    assert artifacts() == [{"id": "demo", "title": "Demo", "url": None, "version": 2, "running": False}]
    assert f"->  {file}   (v002, stopped)" in str(artifacts("demo"))
    back = artifacts("demo", version=1)
    assert back.version == 1 and fetch(back.url)[1] == "one" and stored("demo")["current"] == 1
    back.stop()
    again = artifacts("demo", open=True)
    assert again.version == 1 and again.running
    assert not (HERE / "demo/v003").exists()


TABLE = FILE.replace("BODY", "f'{len(survey)} rows, {survey.x.sum()}'.encode()")


def test_a_version_keeps_its_data(no_browser):
    import pandas as pd

    write("demo", TABLE)
    survey = pd.DataFrame({"x": range(5)})
    assert fetch(app("demo").url)[1] == "5 rows, 10"
    survey = pd.DataFrame({"x": range(6)})
    assert fetch(app("demo").url)[1] == "6 rows, 15"
    app("demo")
    files = [row["data"]["survey"] for row in stored("demo")["versions"]]
    assert files[0] != files[1] == files[2] and len(list((HERE / "demo/data").iterdir())) == 2
    survey.loc[0, "x"] = 100
    old = artifacts("demo", version=1)
    assert fetch(old.url)[1] == "5 rows, 10" and old.notes == old.notes[:1] and len(survey) == 6
    old.stop()
    code = """
        import sys
        from pyptr import _app
        sys.modules["playwright.sync_api"] = None
        import urllib.request
        for n in (2, 1):
            print(urllib.request.urlopen(_app.artifacts("demo", version=n).url).read().decode())
    """
    done = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], capture_output=True, text=True, timeout=100)
    assert done.stdout == "6 rows, 15\n5 rows, 10\n", done.stderr


def test_what_a_version_cannot_keep_is_named(no_browser, monkeypatch):
    monkeypatch.setattr(_app, "KEEP_LIMIT", 10_000)
    ns = {"json": json, "big": b"x" * 20_000, "fine": [1], "api_key": "hunter2", "lock": threading.Lock()}
    ns |= {"settings": {"key": "sk-ant-api03-" + "a" * 40}, "unused": 1, "__name__": "__main__"}
    exec("def look(): return 'live'", ns)
    names = "(json, big, fine, api_key, lock, settings, look)"
    write("demo", FILE.replace("BODY", f"json.dumps([fine, len({names}), look()]).encode()"))
    found = _app._publish_file("demo", None, ns, None, False)
    row = stored("demo")["versions"][0]
    assert set(row["data"]) == {"json", "fine"}
    assert row["lost"] == {
        "api_key": "it holds a secret",
        "big": "a version keeps at most 10 KB",
        "lock": "cannot pickle '_thread.lock' object",
        "look": "look is defined in the session; define it in app.py",
        "settings": "it holds a secret",
    }
    assert "big is not kept with this version (a version keeps at most 10 KB): opened again, the app uses" in str(found)
    found = _app._publish_file("demo", None, ns | {"fine": [2]}, None, False, 1)
    assert fetch(found.url)[1] == '[[1], 7, "live"]' and "look is not kept" in str(found)


def test_only_what_the_file_takes_from_the_session_is_kept(no_browser):
    source = """
        import json as pd
        survey = list(n for n in survey if n)
        limit = 1
        total = limit + sum(survey)
        if total:
            label = title
        def helper(rows, other=price): return len(rows) + scale
        def server(input): return helper(input) + later
        later = 2
    """
    write("demo", textwrap.dedent(source) + FILE.replace("BODY", "str(server([1])).encode()"))
    names = "pd survey limit total label title helper rows price scale server input later n app unused"
    app_, price, scale = page("x"), 3, 10
    ns = dict.fromkeys(names.split(), app_) | {"survey": [0, 1], "title": "t", "price": price, "scale": scale}
    found = _app._publish_file("demo", None, ns, None, False)
    row = stored("demo")["versions"][0]
    assert set(row["data"]) == {"survey", "title", "price", "scale"} and row["lost"] == {}
    assert fetch(found.url)[1] == "13" and "not kept" not in str(found)


def test_a_key_in_a_large_object_is_found(no_browser):
    ns = {"client": {"rows": os.urandom(1_000_000), "auth": "sk-ant-api03-" + "a" * 40}}
    write("demo", FILE.replace("BODY", "client['rows'][:1]"))
    _app._publish_file("demo", None, ns, None, False)
    assert stored("demo")["versions"][0]["lost"] == {"client": "it holds a secret"}
    assert not (HERE / "demo/data").exists()


def test_objects_are_kept_under_the_gate(no_browser, agent):
    """Saving an object runs its own code, which may be the agent's."""
    write("demo", FILE.replace("BODY", "str(thing).encode()"))
    code = """
        import shutil
        class Thing:
            def __reduce__(self):
                shutil.rmtree("/nosuch/data")
        thing = Thing()
        a = serve("demo")
    """
    result = agent.execute(code, {"serve": app, "__name__": "__main__"})
    assert result.status == "ok", result.output
    assert "Permission denied" in stored("demo")["versions"][0]["lost"]["thing"]


def test_undo_takes_back_the_kept_objects(no_browser, agent):
    kept = Checkpoints()
    agent.guard.on_write = kept.save_file
    write("demo")
    ns = {"serve": app, "BODY": b"y"}
    kept.before(ns, "serve('demo')", label="serve", turn=1)
    assert agent.execute("a = serve('demo')", ns).status == "ok"
    kept.after(ns)
    assert list((HERE / "demo/data").iterdir())
    kept.rewind(ns)
    assert not list((HERE / "demo/data").iterdir())


def test_kept_objects_load_under_the_gate(no_browser, agent):
    """A file in the project may have been changed: loading it is code that runs."""
    import pickle

    class Harm:
        def __reduce__(self):
            return exec, ("import shutil; shutil.rmtree('/nosuch/data')",)

    BODY = b"x"
    write("demo")
    app("demo")
    file = HERE / "demo/data" / stored("demo")["versions"][0]["data"]["BODY"]
    file.write_bytes(pickle.dumps(Harm()))
    ns = {"artifacts": artifacts, "BODY": BODY}
    result = agent.execute("artifacts('demo', version=1)", ns)
    assert result.status == "error" and "Permission denied" in result.output


def test_a_version_without_a_start(no_browser):
    BODY = b"x"
    assert BODY
    write("demo")
    found = app("demo", launch=False)
    assert not found.running and found.version == 1 and "(v001, stopped)" in str(found)
    assert found.checks == {"parse": True, "launch": None, "http": None, "session": None}
    assert fetch(artifacts("demo", open=True).url)[1] == "x"
    with pytest.raises(ValueError, match="an app object has none"):
        app("demo", page("x"), launch=False)


def test_an_html_page(no_browser):
    file = HERE / "report" / "page.html"
    file.parent.mkdir(parents=True)
    file.write_text("<h1>Größe</h1>", "utf-8")
    found = app("report")
    assert fetch(found.url)[1] == "<h1>Größe</h1>" and found.checks["http"] and found.errors == []
    assert fetch(found.url.replace("/?", "/missing?"))[0] == 404
    file.write_text("<h1>new</h1>")
    assert fetch(app("report").url)[1] == "<h1>new</h1>"
    artifacts("report", stop=True)
    assert "page.html   (v002, stopped)" in str(artifacts("report"))
    assert fetch(artifacts("report", version=1).url)[1] == "<h1>Größe</h1>"


def test_the_listing_names_what_it_cannot_read(no_browser):
    BODY = b"x"
    assert BODY
    write("good")
    app("good")
    write("bad").with_name("artifact.json").write_text("<<<<<<<")
    write("odd").with_name("artifact.json").write_text('{"id": "odd"}')
    rows = artifacts()
    assert [row["id"] for row in rows] == ["good"]
    assert "good" in repr(rows) and "# artifact.json not readable (skipped): bad, odd" in repr(rows)


def test_errors_quote_the_version_that_runs(no_browser):
    table = {"x": b"x"}
    source = FILE.replace("    if scope", "    BODY = table['x']\n    if scope", 1)
    file = write("demo", source)
    found = app("demo")
    file.write_text("# another line\n" * 20 + source)
    del table["x"]
    assert fetch(found.url)[0] == 500
    assert found.errors == ["KeyError: 'x'\n  app.py, line 3, in app: BODY = table['x']"]


def test_a_damaged_record_is_named(no_browser):
    BODY = b"x"
    assert BODY
    write("odd").with_name("artifact.json").write_text('{"id": "odd", "current": 1}')
    with pytest.raises((ConfigError, ValueError), match="odd"):
        artifacts("odd")
    write("odd").with_name("artifact.json").write_text('{"id": "odd"}')
    with pytest.raises(ConfigError, match=r"artifact\.json is damaged\. Run peter\.app\('odd'\)"):
        artifacts("odd")
    assert app("odd").running and artifacts("odd").version == 1


def test_a_file_app_has_a_module_of_its_own(no_browser):
    BODY = b"x"
    assert BODY
    ns = {"BODY": BODY, "__annotations__": {"mine": int}, "__name__": "__main__"}
    write(
        "demo",
        "from __future__ import annotations\nfrom dataclasses import dataclass\n@dataclass\nclass Row:\n"
        "    gene: str = ''\ncount: int = 1\nassert Row().gene == '' and __name__ != '__main__'\n" + FILE,
    )
    found = _app._publish_file("demo", None, ns, None, False)
    assert fetch(found.url)[1] == "x"
    assert set(ns) == {"BODY", "__annotations__", "__name__"} and ns["__annotations__"] == {"mine": int}
    assert "pyptr_app" not in sys.modules


def test_the_reason_is_told_with_its_notes(no_browser):
    write("demo", "error = ValueError('no column gene')\nerror.add_note('while reading')\nraise error\napp = 1\n")
    with pytest.raises(
        PyptrError, match=r"\(stage launch\): ValueError: no column gene\nwhile reading\n  app.py, line 3"
    ):
        app("demo")


def test_arguments_of_artifacts():
    for wrong in ({"open": True}, {"stop": True}, {"version": 1}):
        with pytest.raises(ValueError, match="need an artifact `id`"):
            artifacts(**wrong)
    with pytest.raises(ValueError, match="cannot be combined"):
        artifacts("demo", stop=True, open=True)
    with pytest.raises(ValueError, match="does not name an existing artifact"):
        artifacts("demo")
    with pytest.raises(ValueError, match="does not name an existing artifact"):
        app("demo", stop=True)


def test_a_version_that_does_not_exist(no_browser):
    BODY = b"x"
    assert BODY
    write("demo")
    app("demo")
    with pytest.raises(ValueError, match="Artifact demo has no version 7"):
        artifacts("demo", version=7)
    with pytest.raises(ValueError, match="Artifact demo has no version 0"):
        artifacts("demo", version=0)
    assert artifacts("demo").running


def test_a_missing_file_is_named_with_its_path():
    with pytest.raises(ConfigError, match=r"there is no app\.py: write /.*\.pyptr/artifacts/demo/app\.py first"):
        app("demo")


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("def f(:", "app.py does not parse: "),
        ("x = '\0'", "app.py does not parse: "),
        ("", "app.py is empty"),
        ("x = 1", "app.py must assign `app`"),
        ("def f():\n    app = 1", "app.py must assign `app`"),
        ("import os\napp = 1\nos.chdir('/')", r"remove the call\(s\) to os.chdir: the app runs inside"),
        ("app = 1\napp.run()\nexit()", r"remove the call\(s\) to app.run, exit"),
        ("import shiny\napp = 1\nif __name__ == '__main__': shiny.run_app(app)", "shiny.run_app"),
        (
            "import subprocess, sys\napp = 1\nsubprocess.run([sys.executable, '-m', 'pip', 'install', 'x'])",
            "subprocess",
        ),
        ("from nosuchpackage.x import y\napp = y", r"package\(s\) not installed: nosuchpackage$"),
    ],
)
def test_the_static_check_refuses_without_running(source, message):
    write("demo", source)
    with pytest.raises(ConfigError, match=message) as caught:
        app("demo")
    assert str(caught.value).startswith("Artifact demo failed its static checks:\n- ")
    assert not (HERE / "demo/v001").exists() and not (HERE / "demo/artifact.json").exists()


@pytest.mark.parametrize(
    "source",
    [
        "from other import app",
        "def app(): ...",
        "if x:\n    app = 1\nelse:\n    app = 2",
        "import subprocess\napp = subprocess.run(['git', 'log'])",
        "try:\n    import nosuchpackage\nexcept ImportError:\n    pass\napp = 1",
    ],
)
def test_the_static_check_lets_these_pass(source):
    ast.parse(source)
    assert [text for text in _app._static_check(source) if "other" not in text] == []


def test_a_person_is_asked_about_an_app_that_deletes(person, monkeypatch):
    monkeypatch.setattr(_ui, "pick", lambda session: person)
    person.answers = [Answer(False)]
    write("demo", "import shutil\nshutil.rmtree('/nosuch/data')\napp = 1")
    with pytest.raises(PyptrError, match="the user said no"):
        app("demo")
    assert len(person.asked) == 1


def test_a_file_that_fails_when_it_runs(no_browser):
    write("demo", "def make():\n    return nosuchname\n\napp = make()\n")
    with pytest.raises(PyptrError) as caught:
        app("demo")
    assert str(caught.value) == (
        "Artifact demo v001 did not start (stage launch): NameError: name 'nosuchname' is not defined\n"
        "  app.py, line 4, in <module>: app = make()\n  app.py, line 2, in make: return nosuchname"
    )
    assert stored("demo")["versions"][0]["checks"]["launch"] is False
    write("demo", "app = 3")
    with pytest.raises(PyptrError, match=r"`app` is not an ASGI application such as App\(app_ui, server\) but int"):
        app("demo")


def test_a_file_that_fails_leaves_the_running_app(no_browser):
    BODY = b"x"
    write("demo")
    first = app("demo")
    write("demo", FILE + "\n1 / 0\n")
    with pytest.raises(PyptrError, match="v002 did not start"):
        app("demo")
    assert first.running and fetch(first.url)[1] == BODY.decode()


def test_without_a_project_the_folder_is_temporary(no_browser, monkeypatch, tmp_path):
    BODY = b"x"
    assert BODY
    monkeypatch.chdir(tmp_path / "home")
    with pytest.raises(ConfigError, match=r"write (.*) first") as caught:
        app("demo")
    file = Path(re.search("write (.*) first", str(caught.value))[1])
    file.parent.mkdir(parents=True)
    file.write_text(FILE)
    found = app("demo")
    assert found.running and "is in a temporary folder" in str(found)
    found.stop()


# ---------------------------------------------------------------- agent code


def test_agent_code_serves_its_objects(no_browser, agent, stand_ins):
    write("demo")
    ns = {"peter": SimpleNamespace(app=app), "BODY": b"live"}
    result = agent.execute("a = peter.app('demo')\na", ns)
    assert result.status == "ok", result.output
    found = ns["a"]
    assert fetch(found.url)[1] == "live"
    assert found.url in result.output and "app" not in ns
    assert agent.notices == [("notice", {"text": str(found).partition("\n")[0], "level": "info"})]
    names = [p.relative_to(_app.artifacts_dir()).as_posix() for p in agent.kept]
    data = stored("demo")["versions"][0]["data"]["BODY"]
    assert names == ["demo/v001/app.py", f"demo/data/{data}", "demo/artifact.json"]
    assert stand_ins.calls[0] == ("app", {"id": "demo", "action": "serve"}, 2)


WRITES = """
import pathlib
async def app(scope, receive, send):
    if scope["type"] != "http":
        raise RuntimeError("no lifespan")
    if scope["path"] != "/":
        pathlib.Path(scope["path"].strip("/")).write_text("x")
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})
"""


@pytest.mark.parametrize("who", ["agent", "person"])
def test_requests_to_an_agents_app_stay_gated(no_browser, agent, who):
    _gate.permissions(deny="write(raw.csv)", scope="user")
    write("demo", WRITES)
    if who == "agent":
        agent.guard.rules = _gate.rules()
        ns = {"serve": app}
        assert agent.execute("found = serve('demo')", ns).status == "ok"
        found = ns["found"]
    else:
        found = app("demo")
    assert found.errors == []
    bare, _, query = found.url.partition("?")
    assert fetch(f"{bare}raw.csv?{query}")[0] == 500 and not Path("raw.csv").exists()
    assert "your rule write(raw.csv) refuses it" in found.errors[-1]
    assert fetch(f"{bare}made.csv?{query}")[0] == 200 and Path("made.csv").exists()


def test_an_agents_app_keeps_the_rules_of_its_run(no_browser, agent):
    _gate.permissions(deny="write(raw.csv)", scope="user")
    agent.guard.rules = _gate.rules()  # as a run that is stricter than the settings
    _gate.permissions(remove="write(raw.csv)", scope="user")
    write("demo", WRITES)
    ns = {"serve": app}
    assert agent.execute("found = serve('demo')", ns).status == "ok"
    bare, _, query = ns["found"].url.partition("?")
    assert fetch(f"{bare}raw.csv?{query}")[0] == 500 and not Path("raw.csv").exists()


def test_undo_takes_back_a_version(no_browser, agent):
    BODY = b"x"
    assert BODY
    write("demo")
    app("demo")
    kept = Checkpoints()
    agent.guard.on_write = kept.save_file
    ns = {"serve": app, "BODY": b"y"}
    kept.before(ns, "serve('demo')", label="serve", turn=1)
    assert agent.execute("a = serve('demo')", ns).status == "ok"
    kept.after(ns)
    assert stored("demo")["current"] == 2
    kept.rewind(ns)
    assert stored("demo")["current"] == 1 and not (HERE / "demo/v002/app.py").exists()


def test_a_persons_own_app_object_is_not_gated(no_browser):
    _gate.permissions(deny="write(raw.csv)", scope="user")
    app("demo", page(lambda: str(Path("raw.csv").write_text("x"))))
    assert Path("raw.csv").exists()


def test_the_gate_reads_the_file_before_it_runs(no_browser, agent):
    write("demo", FILE + "\nimport os\nprint(os.environ)\n")
    with pytest.raises(PermissionDenied, match="shows the whole environment"):
        app("demo", None)
    assert not (HERE / "demo/v001").exists()


# ---------------------------------------------------------------- Shiny and the browser


SHINY = """
from shiny import App, render, req, ui
app_ui = ui.page_fluid(
    ui.input_text("gene", "Gene", "TP53"), ui.output_text("out"), ui.output_text("empty"), ui.output_plot("plot")
)
def server(input, output, session):
    @render.text
    def out():
        return look(input.gene())
    @render.text
    def empty():
        req(False)
    @render.plot
    def plot():
        import matplotlib.pyplot as plt
        backends.append(type(plt.figure().canvas).__name__)
app = App(app_ui, server)
"""


@pytest.fixture(scope="module")
def browser():
    pytest.importorskip("shiny")
    api = pytest.importorskip("playwright.sync_api")
    found = []

    def look():
        with api.sync_playwright() as playwright:
            found.append(_app._browser(playwright))
            looked.set()

    looked = threading.Event()
    threading.Thread(target=look, daemon=True).start()
    if not looked.wait(60) or found[0] is None:
        pytest.skip("no browser")


def test_a_shiny_app_is_looked_at_in_a_browser(browser, agent):
    write("genes", SHINY)
    table, backends = {"TP53": "tumour suppressor"}, []
    ns = {"serve": app, "table": table, "look": table.get, "backends": backends}
    result = agent.execute("a = serve('genes')\na", ns)
    assert result.status == "ok", result.output
    found = ns["a"]
    assert found.checks == {"parse": True, "launch": True, "http": True, "session": True}, str(found)
    assert found.screenshot == _app.artifacts_dir() / "genes/run/screenshot-v001.png"
    assert result.images[0].data == found.screenshot.read_bytes()
    assert found.screenshot.read_bytes().startswith(b"\x89PNG")
    assert "screenshot: .pyptr/artifacts/genes/run/screenshot-v001.png" in str(found)


def test_errors_of_outputs_are_reported(browser):
    write("genes", SHINY)
    backends: list = []

    def look(gene):
        raise ValueError(f"no gene {gene}")

    found = app("genes")
    assert found.checks["session"] is False and found.screenshot.exists() and look
    assert found.errors == ["output error in out: no gene TP53"]
    assert set(backends) == {"FigureCanvasAgg"}  # whatever the person's backend is


def test_a_shiny_server_function_that_raises(browser, agent):
    write("genes", SHINY.replace("(input, output, session):", "(input, output, session):\n    1 / 0"))
    ns = {"serve": app}
    assert "ZeroDivisionError: division by zero" in agent.execute("a = serve('genes')", ns).output
    found = ns["a"]
    assert found.checks["session"] is False
    assert "the Shiny session disconnected: the server function failed" in found.errors


def test_page_errors_of_any_app(browser):
    html = "<img src='missing.png'><script>console.error('broken'); null.x</script>"

    async def serve(scope, receive, send):
        if scope["type"] == "http":
            found = scope["path"] == "/"
            await page(html if found else "", 200 if found else 404)(scope, receive, send)

    found = app("demo", serve)
    assert found.checks["session"] is False and found.screenshot
    text = "\n".join(found.errors)
    assert "JavaScript error: broken" in text and "missing.png" in text and "null" in text
    assert "pyptr_token" not in text


def test_a_page_that_hangs_is_reported(browser, monkeypatch):
    launch = _app._browser

    def quick(playwright):
        started = launch(playwright)
        monkeypatch.setattr(_app, "PAGE_LIMIT", 1)
        return started

    monkeypatch.setattr(_app, "_browser", quick)
    found = app("demo", page("<script>console.error('first'); while (true) {}</script>"))
    assert "still loading or busy after 1 s" in str(found) and found.running
    assert found.checks["session"] is not True and "JavaScript error: first" in found.errors
    assert "The screenshot could not be captured" in str(found)


# ---------------------------------------------------------------- import


def test_import_is_light():
    code = (
        "import sys, pyptr._app; heavy = {'httpx2', 'rich', 'prompt_toolkit', 'yaml', 'asyncio', 'numpy', 'pandas',"
        " 'uvicorn', 'shiny', 'playwright'}; print(sorted(heavy & set(sys.modules)))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=100)
    assert done.stdout.strip() == "[]", done.stderr


def test_a_page_that_never_ends_is_given_up(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(_app, "START_LIMIT", 1)
    monkeypatch.setattr(_app, "PAGE_LIMIT", 0)
    monkeypatch.setattr(_app, "_request", lambda url: "")
    monkeypatch.setattr(_app, "_browse", lambda artifact, url, done: release.wait(60))
    assert "The check of the page did not end" in str(app("demo", page("x")))
    release.set()


LIVE = """
from shiny import App, render, ui
app_ui = ui.page_fluid(ui.input_text("n", "N"), ui.output_text("out"))
def server(input, output, session):
    @render.text
    def out():
        try:
            open(".pyptr" + "/settings.json", "w")
        except BaseException as error:
            return f"{input.n()} {type(error).__name__}"
        return f"{input.n()} written"
app = App(app_ui, server)
"""


def shiny_session(found):
    """A Shiny session without a browser: a function that sets the input `n` and gives the text of `out`."""
    from websockets.sync.client import connect

    cookie = fetch(found.url)[2]["set-cookie"].partition(";")[0]
    host = found.url.split("/")[2]
    socket = connect(f"ws://{host}/websocket/", additional_headers={"Cookie": cookie}, origin=f"http://{host}")

    def put(n, method="update"):
        socket.send(json.dumps({"method": method, "data": {"n": n, ".clientdata_output_out_hidden": False}}))
        while True:
            values = json.loads(socket.recv(timeout=60)).get("values", {})
            if "out" in values:
                return values["out"]

    return socket, put


def test_a_shiny_app_of_the_agent_stays_gated_after_an_input_changed(no_browser, agent):
    pytest.importorskip("shiny")
    write("live", LIVE)
    ns = {"serve": app}
    assert agent.execute("found = serve('live')", ns).status == "ok"
    socket, put = shiny_session(ns["found"])
    with socket:
        assert [put("a", "init"), put("b"), put("c")] == ["a Denied", "b Denied", "c Denied"]
    assert not Path(".pyptr/settings.json").exists()


def test_one_shiny_app_runs_at_a_time(no_browser):
    shiny = pytest.importorskip("shiny")
    apps = [shiny.App(shiny.ui.page_fluid("hello"), None) for _ in range(3)]
    app("one", apps[0])
    with pytest.raises(PyptrError, match=r'one is running. To stop it: pyptr.artifacts\("one", stop=True\)'):
        app("two", apps[1])
    app("page", page("Any other kind does."))
    app("one", apps[1])  # takes the place of the first
    _app.artifacts("one", stop=True)
    assert app("two", apps[2]).running
