"""Stands in for the `claude` command: speaks its stream-json protocol from a script.

Called as `fake_claude.py <script.json> <the CLI's arguments>`. The script is {"runs": [[step, ...], ...]} with one
list per start. What the process was given goes to `<script.json>.log`, one JSON object per line.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

SESSION = "11111111-1111-4111-8111-111111111111"
script_file, *argv = sys.argv[1:]
log_file = script_file + ".log"
kinds = set()  # of the lines heard


def log(**entry):
    with open(log_file, "a", encoding="utf-8") as file:
        file.write(json.dumps(entry) + "\n")


def say(line):
    sys.stdout.buffer.write(json.dumps(line).encode() + b"\n")
    sys.stdout.buffer.flush()


def hear():
    line = sys.stdin.buffer.readline()
    if not line:
        log(closed=True)
        sys.exit(0)
    heard = json.loads(line)
    log(heard=heard)
    kinds.add(heard["type"])
    if heard.get("request", {}).get("subtype") == "interrupt":
        say({"type": "control_response", "response": {"subtype": "success", "request_id": heard["request_id"]}})
    return heard


def ask(request, id="cli_1"):
    """Send a control request and wait for its answer."""
    say({"type": "control_request", "request_id": id, "request": request})
    while True:
        heard = hear()
        if heard["type"] == "control_response" and heard["response"]["request_id"] == id:
            return heard["response"]


def mcp(method, params=None, **more):
    message = {"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}} | more
    return ask({"subtype": "mcp_message", "server_name": "pyptr", "message": message})


def event(**event):
    say({"type": "stream_event", "event": event, "session_id": SESSION, "parent_tool_use_id": None})


def write(blocks, stop, after_blocks=lambda: None):
    """One model message, streamed."""
    event(type="message_start", message={"id": "msg_1", "usage": {"input_tokens": 5, "output_tokens": 1}})
    for index, block in enumerate(blocks):
        kind = block["type"]
        start = {"text": {"text": ""}, "thinking": {"thinking": ""}, "tool_use": {"input": {}}}[kind]
        event(type="content_block_start", index=index, content_block={**block, **start})
        if kind == "tool_use":
            pieces = [{"type": "input_json_delta", "partial_json": json.dumps(block["input"])}]
        else:
            text = block[kind]
            half = len(text) // 2
            pieces = [{"type": f"{kind}_delta", kind: text[:half]}, {"type": f"{kind}_delta", kind: text[half:]}]
        for piece in pieces:
            event(type="content_block_delta", index=index, delta=piece)
        event(type="content_block_stop", index=index)
    after_blocks()
    event(type="message_delta", delta={"stop_reason": stop}, usage={"output_tokens": 9})
    event(type="message_stop")


def call(step):
    """The model calls one or more tools, and the CLI passes the calls on."""
    calls = step["tools"]
    blocks = [{"type": "text", "text": step["text"]}] if "text" in step else []
    for number, one in enumerate(calls):
        one.setdefault("id", f"toolu_{number}_{one['name']}")
        name = one["name"] if one.get("own") else "mcp__pyptr__" + one["name"]
        blocks.append({"type": "tool_use", "id": one["id"], "name": name, "input": one.get("args", {})})

    def run():
        for one in calls:
            if one.get("own"):
                refused = one.get("refused", False)
                result = {"content": "No such tool available" if refused else "done", "is_error": refused}
            else:
                meta = {"_meta": {"claudecode/toolUseId": one["id"]}} if step.get("meta", True) else {}
                args = one.get("sent", one.get("args", {}))  # the CLI may complete what the model wrote
                got = mcp("tools/call", {"name": one["name"], "arguments": args, **meta})
                got = got["response"]["mcp_response"]["result"]
                result = {"content": got["content"], "is_error": got["isError"]}
            content = [{"type": "tool_result", "tool_use_id": one["id"], **result}]
            say({"type": "user", "message": {"role": "user", "content": content}, "parent_tool_use_id": None})

    if step.get("early", True):  # the real program asks while the message is still arriving
        write(blocks, "tool_use", run)
    else:
        write(blocks, "tool_use")
        run()


def result(**changes):
    usage = {
        "input_tokens": 12,
        "output_tokens": 9,
        "cache_read_input_tokens": 100,
        "cache_creation_input_tokens": 20,
    }
    line = {"type": "result", "subtype": "success", "is_error": False, "result": "", "stop_reason": "end_turn"}
    line |= {"session_id": SESSION, "total_cost_usd": 0.1, "usage": usage, "terminal_reason": "completed"}
    say(line | changes)


def main():
    with open(log_file, "a+", encoding="utf-8") as file:
        file.seek(0)
        started = sum('"argv"' in line for line in file)
    system = argv[argv.index("--system-prompt-file") + 1] if "--system-prompt-file" in argv else None
    text = Path(system).read_text("utf-8") if system else None
    log(argv=argv, env=dict(os.environ), system=text, pid=os.getpid())
    with open(script_file, encoding="utf-8") as file:
        script = json.load(file)
    if system is None:
        list_models(script.get("models"))
        return
    steps = script["runs"][started]
    if steps and "exit" in steps[0]:
        sys.stderr.write(steps[0].get("stderr", ""))
        sys.exit(steps[0]["exit"])
    hear()  # the client's initialize
    mcp("initialize", {"protocolVersion": "2025-11-25"})
    ask(
        {
            "subtype": "mcp_message",
            "server_name": "pyptr",
            "message": {"jsonrpc": "2.0", "method": "notifications/initialized"},
        }
    )
    mcp("tools/list")
    while "user" not in kinds:
        hear()
    init = {
        "type": "system",
        "subtype": "init",
        "session_id": SESSION,
        "model": "claude-real-1",
        "apiKeySource": "none",
    }
    say(init | script.get("init", {}))
    for step in steps:
        if "say" in step:
            say(step["say"])
        elif "raw" in step:
            sys.stdout.write(step["raw"] + "\n")
            sys.stdout.flush()
        elif "write" in step:
            blocks = [
                {"type": kind, kind: step[key]}
                for kind, key in (("thinking", "thinking"), ("text", "write"))
                if key in step
            ]
            write(blocks, "end_turn")
        elif "tools" in step:
            call(step)
        elif "ask" in step:
            ask(step["ask"])
        elif "result" in step:
            result(**step["result"])
        elif "exit" in step:
            sys.stderr.write(step.get("stderr", ""))
            sys.exit(step["exit"])
        elif "hang" in step:
            if step["hang"] == "polite":
                hear()
            time.sleep(600)
    while True:
        hear()


def list_models(models):
    if models is None:
        sys.exit(1)
    for answer in (models["initialize"], models["get_settings"]):
        id = hear()["request_id"]
        say({"type": "control_response", "response": {"subtype": "success", "request_id": id, "response": answer}})
    time.sleep(600)


main()
