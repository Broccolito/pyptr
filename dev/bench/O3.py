"""The hot paths of the kernel, the least of several repeats: uv run python dev/bench/O3.py"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

IMPORT = """
import sys, time
before, cpu, wall = len(sys.modules), time.process_time(), time.perf_counter()
{}
print(time.process_time() - cpu, time.perf_counter() - wall, len(sys.modules) - before)
heavy = {{"httpx2", "rich", "prompt_toolkit", "yaml", "asyncio", "numpy", "pandas"}} & set(sys.modules)
print(*heavy or ["none"])
"""


class Judge(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"model": "jev", "answers": {"answer": {"type": "noul", "noul": 0.9}}}')  # it says yes


def row(what, times, note=""):
    print(f"{what:<40} {min(t[0] for t in times) * 1e3:>9.3f} {min(t[1] for t in times) * 1e3:>9.3f}  {note}")


def measure(what, fn, per=1):
    times = []
    for _ in range(7):
        cpu, wall = time.process_time(), time.perf_counter()
        fn()
        times.append(((time.process_time() - cpu) / per, (time.perf_counter() - wall) / per))
    row(what, times)


def main():
    print(f"{'':<40} {'CPU ms':>9} {'wall ms':>9}")
    for line in ("import pyptr", "from pyptr import peter", "import pyptr._loop"):
        code = [sys.executable, "-c", IMPORT.format(line)]
        runs = [subprocess.check_output(code, text=True).split() for _ in range(9)]
        row(line, [(float(run[0]), float(run[1])) for run in runs], f"{runs[0][2]} modules, heavy: {runs[0][3:]}")
    from pyptr import Message, Text, Usage, _config, _store, fake, peter

    times = []
    for _ in range(20):
        begun = time.process_time(), time.perf_counter()
        model = fake(lambda _: times.append((time.process_time() - begun[0], time.perf_counter() - begun[1])) or "ok")  # noqa: B023
        session = peter("Go", ns={}, model=model, quiet=True)
    row("peter() to its request, first call", times[:1])
    row("peter() to its request, later calls", times[1:])
    script = [*[{"name": "python", "args": {"code": "x = 1"}}] * 100, "done"]
    measure(
        "a turn with one python call", lambda: peter("Go", ns={}, model=fake(script), quiet=True, max_turns=200), 101
    )
    session = peter("Go", ns={}, model=fake("ok"), quiet=True)
    measure("a further prompt", lambda: [session("Go on") for _ in range(20)], 20)
    message = Message("assistant", [Text("word " * 60)], "fake", "scripted", "stop", Usage(10, 10, 0, 0, 0.0))
    entry = {"type": "message", "turn": 1, "message": message}
    measure("append an event", lambda: [session.append(entry) for _ in range(500)], 500)
    header, text = session.file.read_text().partition("\n")[0], json.dumps(_store.to_json(entry))[1:]
    lines = [header.replace(session.id, "long"), *[f'{{"id": "{n}", {text}' for n in range(10_000)]]
    session.file.with_name("20260101T000000_long.jsonl").write_text("\n".join(lines) + "\n")
    measure("resume a session of 10,000 events", lambda: _store.resume("long", ns={}))
    measure("sessions(), with 30 files", _store.sessions)
    server = HTTPServer(("127.0.0.1", 0), Judge)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_port}/v1"
    _config.config(providers={"typesafe": {"base_url": address}}, scope="user")
    _config.set_consent("typesafe")
    os.environ["TYPESAFE_API_KEY"] = "bench"
    peter("Is it?", "a text", model="jev")
    server.shutdown()
    measure("a decision from the cache", lambda: [peter("Is it?", "a text", model="jev") for _ in range(50)], 50)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        os.environ |= {"HOME": folder, "PYPTR_HOME": f"{folder}/.pyptr"}
        Path(folder, "project/.git").mkdir(parents=True)
        os.chdir(f"{folder}/project")
        main()
        os.chdir("/")
