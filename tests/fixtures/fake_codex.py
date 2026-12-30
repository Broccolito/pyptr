"""Stands in for the `codex` command: `exec --json` and `app-server` from a script.

Called as `fake_codex.py <script.json> <the CLI's arguments>`; script and log work as in fake_claude.py.
"""

from __future__ import annotations

import json
import os
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

script_file, *argv = sys.argv[1:]
log_file = script_file + ".log"


def log(**entry):
    with open(log_file, "a", encoding="utf-8") as file:
        file.write(json.dumps(entry) + "\n")


def say(**line):
    sys.stdout.write(json.dumps(line) + "\n")
    sys.stdout.flush()


def settings():
    pairs = [argv[i + 1] for i, word in enumerate(argv) if word == "-c"]
    return {
        key: tomllib.loads("value = " + value)["value"] for key, _, value in (pair.partition("=") for pair in pairs)
    }


def post(message, token=None):
    given = settings()
    token = token or os.environ[given["mcp_servers.pyptr.bearer_token_env_var"]]
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    request = urllib.request.Request(given["mcp_servers.pyptr.url"], json.dumps(message).encode(), headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request) as reply:
            body = reply.read()
            answer = {"status": reply.status, "body": json.loads(body) if body else None}
    except urllib.error.HTTPError as error:
        answer = {"status": error.code, "body": None}
    log(answer=answer)
    return answer["body"]


def item(kind, id="item_0", event="item.completed", **fields):
    say(type=event, item={"id": id, "type": kind, **fields})


def run(steps, started):
    prompt = sys.stdin.buffer.read().decode()
    images = [argv[i + 1] for i, word in enumerate(argv) if word == "-i"]
    log(prompt=prompt, settings=settings(), images=[list(Path(path).read_bytes()) for path in images])
    if steps and "exit" in steps[0]:
        sys.stderr.write(steps[0].get("stderr", ""))
        sys.exit(steps[0]["exit"])
    post({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized"})
    post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    thread = argv[argv.index("resume") + 1] if "resume" in argv else f"thread-{started}"
    if steps and "thread" in steps[0]:
        thread = steps[0]["thread"]
    say(type="thread.started", thread_id=thread)
    say(type="turn.started")
    for step in steps:
        if "write" in step:
            item("agent_message", text=step["write"])
        elif "think" in step:
            item("reasoning", text=step["think"])
        elif "tool" in step:
            call = {"server": "pyptr", "tool": step["tool"], "arguments": step.get("args", {})}
            item("mcp_tool_call", event="item.started", **call, status="in_progress")
            params = {"name": step["tool"], "arguments": step.get("args", {})}
            message = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": params}
            result = (post(message, step.get("token")) or {}).get("result")
            status = "failed" if result is None or result.get("isError") else "completed"
            item("mcp_tool_call", **call, result=result, status=status)
        elif "say" in step:
            say(**step["say"])
        elif "usage" in step:
            say(type="turn.completed", usage=step["usage"])
        elif "exit" in step:
            sys.stderr.write(step.get("stderr", ""))
            sys.exit(step["exit"])
        elif "hang" in step:
            time.sleep(600)


def app_server(models):
    if models is None:
        sys.exit(1)
    pages = list(models)
    for line in sys.stdin:
        asked = json.loads(line)
        log(heard=asked)
        if asked["method"] == "initialize":
            say(method="account/updated", params={})
            say(id=asked["id"], result={"userAgent": "fake"})
        elif asked["method"] == "model/list":
            say(id=asked["id"], result={"data": pages.pop(0), "nextCursor": "more" if pages else None})


def main():
    with open(log_file, "a+", encoding="utf-8") as file:
        file.seek(0)
        started = sum('"argv"' in line for line in file)
    log(argv=argv, env=dict(os.environ), pid=os.getpid())
    with open(script_file, encoding="utf-8") as file:
        script = json.load(file)
    if argv[0] == "app-server":
        app_server(script.get("models"))
    else:
        run(script["runs"][started], started)


main()
