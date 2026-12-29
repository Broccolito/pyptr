"""Hot paths of the MCP client, server and bridge, and of served apps: uv run python dev/bench/O10.py"""

import base64
import http.client
import io
import os
import resource
import sys
import tempfile
import threading
import time
from pathlib import Path
from subprocess import run

folder = tempfile.TemporaryDirectory()
os.environ |= {"PYPTR_HOME": f"{folder.name}/home", "HOME": folder.name}
os.chdir(folder.name)

from pyptr import _app, _mcp  # noqa: E402
from pyptr._mcp import bridge, client, config, server  # noqa: E402

SERVER = """import json, sys
schema = {"type": "object", "properties": {f"arg_{i}": {"type": "string", "description": "words"} for i in range(8)}}
tools = [{"name": f"tool-{i}", "description": "Find things. And more.", "inputSchema": schema} for i in range(50)]
note = json.dumps({"jsonrpc": "2.0", "method": "notifications/other", "params": {"text": "x" * 200}}) + "\\n"
for line in sys.stdin:
    asked = json.loads(line)
    if asked["method"] == "tools/call": sys.stdout.write(note * int(asked["params"]["arguments"].get("arg_0") or 0))
    answer = {"supportedVersions": ["2026-07-28"], "tools": tools, "content": [{"type": "text", "text": "done"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": asked["id"], "result": answer}), flush=True)
"""


def cpu():
    return time.process_time() + sum(resource.getrusage(resource.RUSAGE_CHILDREN)[:2])


def best(label, work, *, times=5, per=1, before=lambda: None):
    """The least of several runs, in wall and CPU time, for one of `per` things."""
    found = []
    for _ in range(times):
        before()
        start = time.perf_counter(), cpu()
        work()
        found.append((time.perf_counter() - start[0], cpu() - start[1]))
    wall, used = (min(column) / per * 1000 for column in zip(*found, strict=True))
    print(f"{label:52} {wall:10.4f} {used:10.4f}  ms")


def bridged(line, count, agent):
    for _ in range(count):
        agent._take(line)


def served(code):
    def ask():
        shown.append(target.call("python", {"code": code}))
        server._queued.set()

    asked = threading.Thread(target=ask)
    asked.start()
    server.pump(lambda: not asked.is_alive())


Path("server.py").write_text(SERVER)
_mcp.mcp_add("bench", sys.executable, ["server.py"])
spec, tools, shown = config.current("bench"), _mcp.namespace(), []
rows = [{"id": i, "name": f"row {i}", "value": i / 7} for i in range(1_000_000)]
picture = {"type": "image", "data": base64.b64encode(os.urandom(4_000_000)).decode()}
wire = client.encoded({"id": 1, "result": {"structuredContent": rows, "content": [picture]}})
ping = b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
print(f"{'':52} {'wall':>10} {'CPU':>10}")
best("bridge: import in a new process", lambda: run([sys.executable, "-c", "import pyptr._mcp.bridge"], check=True))
best("bridge: one of 10,000 messages", lambda: bridged(ping, 10_000, bridge._Client(None, io.BytesIO())), per=10_000)
best("client: connect and list 50 tools, cold", lambda: dir(tools.bench), before=lambda: client.forget("bench", spec))
best("client: the 50 tools from the kept list", lambda: dir(tools.bench), before=client.close_all)
best("client: one of 10,000 messages", lambda: tools.bench.tool_0("10000"), per=10_000)
best("client: one tool call", lambda: [tools.bench.tool_0() for _ in range(100)], per=100)
best("client: load() of the configured servers", lambda: [config.load() for _ in range(100)], per=100)
best("client: the prompt's list of 50 tools", lambda: [_mcp.catalog() for _ in range(20)], per=20)
best("client: a result of 1,000,000 rows and an image", lambda: client._result(client._decoded(wire)[0]["result"]))
best("client: an argument of 100,000 rows", lambda: tools.bench.tool_0(arg_1=rows[:100_000]))
target = server.Target({"rows": rows, "__name__": "__main__"}, front_end="script")
best("server: python shows the 1,000,000 rows", lambda: served("rows"))
print(f"{'server: size of that result':52} {len(client.encoded(shown[-1])):10,}             bytes")
artifact = _app.Artifact("bench", "bench", 0)
_app._serve(artifact, _app._page("x" * 1000), None)
link, path = http.client.HTTPConnection(artifact.url.split("/")[2]), artifact.url
best("app: one request", lambda: [(link.request("GET", path), link.getresponse().read()) for _ in range(300)], per=300)
client.close_all()
