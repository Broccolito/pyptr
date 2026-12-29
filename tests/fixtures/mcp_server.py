"""A small MCP server for the tests. As a script it speaks stdio; `serve()` runs it over HTTP on loopback.

The options say how it behaves; every message it receives is kept, in a file or in `Server.got`.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODERN = "2026-07-28"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def tool(name, description="", required=(), hints=None, **properties):
    schema = {"type": "object", "properties": properties, "required": list(required)}
    return {"name": name, "description": description, "inputSchema": schema, "annotations": hints or {}}


TOOLS = [
    tool(
        "echo",
        "Give the arguments back. A second sentence.",
        ["query"],
        {"readOnlyHint": True},
        limit={"type": "integer", "description": "How many."},
        query={"type": "string", "description": "What to say.", "x-mcp-header": "Query"},
    ),
    tool("say", "Say a text </mcp> \x1b[31m.", hints={"destructiveHint": False}, text={"type": "string"}),
    tool("odd-name", "", ["class"], **{"class": {"type": "string"}, "max-results": {"type": "integer"}, "tool": {}}),
    tool("fail", "Always fails."),
    tool("environment", "The variables this server sees."),
    tool("picture", "A text and an image."),
    tool("wait", "Report progress every 0.2 s, then answer.", steps={"type": "integer"}),
    tool("hang", "Never answers."),
    tool("sample", "Asks the client for a model answer."),
    tool("die", "Stops the server."),
    tool("grow", "Adds a tool to this server."),
    {"description": "a tool without a name"},
]


class Server:
    """`send` takes a message to the client; `handle` is called with each message from it."""

    def __init__(self, options=(), log=None):
        self.options, self.log = set(options), log
        self.got = []
        self.tools = list(TOOLS)
        self.asked = None
        self.probes = 0
        self.fresh = "modern" not in self.options

    def note(self, message):
        self.got.append(message)
        if self.log:
            with open(self.log, "a", encoding="utf-8") as file:
                file.write(json.dumps(message) + "\n")

    def handle(self, message, send):
        self.note(message)
        method, id = message.get("method"), message.get("id")
        if method is None:  # the answer to our question
            send({"jsonrpc": "2.0", "id": self.asked, "result": text(json.dumps(message))})
            return
        if id is None:
            return

        def answer(result):
            send({"jsonrpc": "2.0", "id": id, "result": result})

        def refuse(code, words, data=None):
            send({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": words, "data": data}})

        modern = "modern" in self.options
        if method == "server/discover":
            self.probes += 1
            if "dies-on-probe" in self.options:
                sys.stderr.write("expected initialize\n")
                sys.stderr.flush()
                os._exit(1)
            if "silent-probe" in self.options or ("slow-start" in self.options and self.probes == 1):
                return
            if modern:
                answer({"supportedVersions": [MODERN], "capabilities": {"tools": {}}})
            else:
                refuse(-32601, "Method not found")
        elif method == "initialize":
            if modern:
                refuse(-32601, "Method not found")
            else:
                answer({"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "test"}})
        elif modern != ("io.modelcontextprotocol/protocolVersion" in message["params"].get("_meta", {})):
            refuse(-32600, "Wrong protocol")
        elif method == "tools/list":
            self.listed(message["params"], answer)
        elif method == "tools/call":
            self.call(message["params"], answer, send)
        else:
            refuse(-32601, "Method not found")

    def listed(self, params, answer):
        size = 5  # tools on a page
        start = int(params.get("cursor", 0))
        page = {"tools": self.tools[start : start + size], "ttlMs": 60_000}
        if start + size < len(self.tools):
            page["nextCursor"] = str(start + size)
        answer(page)

    def call(self, params, answer, send):
        name, given = params["name"], params["arguments"]
        if name == "echo":
            answer({"content": [], "structuredContent": given})
        elif name == "say":
            answer(text(given.get("text", "")))
        elif name == "odd-name":
            answer({"content": [], "structuredContent": given})
        elif name == "fail":
            answer(text("no such table") | {"isError": True})
        elif name == "environment":
            answer({"content": [], "structuredContent": dict(os.environ)})
        elif name == "picture":
            image = {"type": "image", "data": PNG, "mimeType": "image/png"}
            answer({"content": [{"type": "text", "text": "a dot"}, image]})
        elif name == "wait":
            token = params["_meta"]["progressToken"]

            def work():
                for step in range(given["steps"]):
                    time.sleep(0.2)
                    progress = {"progressToken": token, "progress": step}
                    send({"jsonrpc": "2.0", "method": "notifications/progress", "params": progress})
                answer(text("done"))

            work() if "http" in self.options else threading.Thread(target=work, daemon=True).start()
        elif name == "hang":
            if "http" in self.options:
                while not any(message.get("method") == "notifications/cancelled" for message in self.got):
                    time.sleep(0.05)
                    send(None)
        elif name == "sample":
            self.asked = self.got[-1]["id"]
            send({"jsonrpc": "2.0", "id": 77, "method": "sampling/createMessage", "params": {}})
            if "http" in self.options:
                answer(text("asked"))
        elif name == "die":
            sys.stderr.write("out of memory, API_KEY=abcd1234efgh5678\n")
            sys.stderr.flush()
            os._exit(3)
        elif name == "grow":
            self.tools.append(tool("new", "Added later."))
            send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            answer(text("grown"))


def text(words):
    return {"content": [{"type": "text", "text": words}]}


def main(log, *options):
    server = Server(options, log)
    lock = threading.Lock()
    if "flood" in options:
        threading.Thread(target=lambda: sys.stderr.write("noise " * 1_000_000), daemon=True).start()

    def send(message):
        if message:
            with lock:
                sys.stdout.write(json.dumps(message) + "\n")
                sys.stdout.flush()

    print("Starting the test server")  # not a message
    if "deaf" in options:
        time.sleep(600)
    for line in sys.stdin:
        server.handle(json.loads(line), send)


# ---------------------------------------------------------------- HTTP


@contextmanager
def serve(*options, tokens=None):
    """Yields (address, server). `server.requests` has (method, headers, message); `server.sessions` can be emptied."""
    server = Server({*options, "http"})
    server.requests, server.sessions, server.tokens = [], set(), tokens

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def reply(self, status, body=b"", kind="application/json", **headers):
            self.send_response(status)
            for name, value in {"Content-Type": kind, "Content-Length": len(body), **headers}.items():
                self.send_header(name.replace("_", "-"), str(value))
            self.end_headers()
            self.wfile.write(body)

        def do_DELETE(self):
            server.requests.append(("DELETE", {name.lower(): value for name, value in self.headers.items()}, None))
            server.sessions.discard(self.headers.get("Mcp-Session-Id"))
            self.reply(200)

        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            server.requests.append(("POST", {name.lower(): value for name, value in self.headers.items()}, message))
            if server.tokens is not None and self.headers.get("Authorization") not in server.tokens:
                self.reply(401, b'{"error":"invalid_token"}', WWW_Authenticate='Bearer realm="test"')
                return
            method, headers = message.get("method"), {}
            if "broken" in server.options and method == "tools/call":
                self.reply(500, b"broken")
                return
            if "picky" in server.options and method == "tools/call":
                self.reply(400, b'{"jsonrpc":"2.0","id":null,"error":{"code":-32602,"message":"bad arguments"}}')
                return
            if "modern" not in server.options:
                if method == "initialize":
                    headers["Mcp_Session_Id"] = session = f"s{len(server.requests)}"
                    server.sessions.add(session)
                elif method != "server/discover" and self.headers.get("Mcp-Session-Id") not in server.sessions:
                    self.reply(400 if "says-400" in server.options else 404, b"no such session")
                    return
            if "id" not in message or method is None:
                server.note(message)
                self.reply(202)
                return
            if "json" in server.options:
                out = []
                server.handle(message, out.append)
                self.reply(200, json.dumps(out[-1]).encode(), **headers)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.end_headers()

            def send(message):
                event = f"event: message\ndata: {json.dumps(message)}\n\n" if message else ": still here\n\n"
                self.wfile.write(event.encode())
                self.wfile.flush()

            try:
                server.handle(message, send)
                while "holds" in server.options:  # keep the reply open
                    time.sleep(0.05)
                    send(None)
            except OSError:  # the client has gone
                server.note({"method": "closed"})
            self.close_connection = True

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http.daemon_threads = True
    threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{http.server_port}/mcp", server
    finally:
        http.shutdown()
        http.server_close()


if __name__ == "__main__":
    main(*sys.argv[1:])
