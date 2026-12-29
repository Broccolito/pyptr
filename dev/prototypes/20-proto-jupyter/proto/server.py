"""A small MCP server (streamable HTTP, JSON answers) inside the session. No SDK."""

import hmac
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import mainthread

TOOLS = [
    {
        "name": "python",
        "description": "Run Python code in the live session.",
        "inputSchema": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
    },
    {"name": "status", "description": "Is the session busy?", "inputSchema": {"type": "object", "properties": {}}},
    {
        "name": "steer",
        "description": "Send a message to the run that is going on.",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    },
]


class Server:
    """`tools` maps a name to a function; those in `on_main` run on the main thread, the rest at once."""

    def __init__(self, tools, on_main, port=0):
        self.tools, self.on_main, self.token = tools, on_main, secrets.token_urlsafe(24)
        self.wake = mainthread.connect()
        handler = type("Handler", (Handler,), {"server_": self})
        self.http = ThreadingHTTPServer(("127.0.0.1", port), handler)
        self.http.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.http.server_port}/mcp"
        threading.Thread(target=self.http.serve_forever, name="pyptr-serve", daemon=True).start()

    def call(self, name, arguments):
        tool = self.tools[name]
        if name not in self.on_main:
            return tool(**arguments)
        return mainthread.call(self.wake, lambda: tool(**arguments), limit=arguments.pop("timeout", 280))

    def close(self):
        self.http.shutdown()
        self.http.server_close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        server = self.server_
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        # a web page can reach localhost: the token stops it, and it always sends Origin
        if self.headers.get("Origin") or not hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {server.token}"):
            return self.answer(403, {"error": "forbidden"})
        request = json.loads(body)
        if "id" not in request:
            return self.answer(202, None)
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        params = request.get("params") or {}
        match request["method"]:
            case "initialize":
                reply["result"] = {
                    "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "pyptr", "version": "0"},
                }
            case "tools/list":
                reply["result"] = {"tools": TOOLS}
            case "tools/call":
                try:
                    text, failed = str(server.call(params["name"], params.get("arguments") or {})), False
                except BaseException as error:
                    text, failed = f"{type(error).__name__}: {error}", True
                reply["result"] = {"content": [{"type": "text", "text": text}], "isError": failed}
            case _:
                reply["error"] = {"code": -32601, "message": "method not found"}
        self.answer(200, reply)

    def answer(self, status, value):
        data = b"" if value is None else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def demo(ns, port=0):
    """Serve `ns`: run code on the main thread, report the state, accept steers."""
    inbox, start = [], time.monotonic()

    def python(code):
        out = {}
        try:
            out["value"] = eval(compile(code, "<served>", "eval"), ns)
        except SyntaxError:
            exec(compile(code, "<served>", "exec"), ns)
        return f"{out.get('value')!r} on {threading.current_thread().name}"

    server = Server(
        {
            "python": python,
            "status": lambda: f"up {time.monotonic() - start:.0f}s",
            "steer": lambda text: inbox.append(text) or "queued",
        },
        {"python"},
        port,
    )
    server.inbox = inbox
    return server
