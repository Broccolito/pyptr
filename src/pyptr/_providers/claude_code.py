"""Claude Code as a model route: a Claude plan through the person's own `claude` command.

One process per turn, resumed by its session id. pyptr's tools reach it as an MCP server that lives in the CLI's
own control protocol, so each call comes in as a line and runs on the calling thread.
"""

from __future__ import annotations

import json
import math
import os
import queue
import re
import time
from collections.abc import Generator, Iterator
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

from .._errors import ProviderError, SetupError
from .._types import Block, Delta, Image, Message, ModelInfo, Text, ToolCall, Usage
from ._cli import CREDITS_TEXT, SERVER, Child, Cli, Line, Lost, Route, Steps, Turn, answer, ask, count, new_id, rpc
from .anthropic import STOPS, Reply, b64, block_delta, start_block, take_usage

PREFIX = f"mcp__{SERVER}__"
ANSWER = "StructuredOutput"  # the CLI's own tool for an answer with a schema; the result line has its input
FLAGS = (
    "-p --input-format stream-json --output-format stream-json --verbose --strict-mcp-config --disable-slash-commands"
)
RUN_FLAGS = f"{FLAGS} --include-partial-messages --permission-prompt-tool stdio --permission-mode default"
# No memory and CLAUDE.md files of the person: pyptr reads those of a trusted project itself. No long call in the
# background: the model would go on without its result.
QUIET = {
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
}
_NAMED = ("properties", "$defs", "definitions", "patternProperties")  # their keys are names, not keywords
COUNTS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
CLAUDE = Cli(
    command="claude",
    label="Claude Code",
    install="Install it (macOS and Linux: curl -fsSL https://claude.ai/install.sh | bash; Windows PowerShell: "
    "irm https://claude.ai/install.ps1 | iex), then run `claude` once to sign in.",
    login="claude auth login",
    enclosing=re.compile(r"CLAUDECODE$|CLAUDE_CODE_|CLAUDE_AGENT_SDK_|CLAUDE_PID$", re.I),
    keep=(
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        "CLAUDE_CODE_GIT_BASH_PATH",
        "CLAUDE_CODE_CLIENT_CERT",
        "CLAUDE_CODE_CLIENT_KEY",
        "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
        "CLAUDE_CODE_CERT_STORE",
    ),
    billing=re.compile(
        r"ANTHROPIC_(API_KEY|AUTH_TOKEN|PROFILE|BASE_URL|FEDERATION_RULE_ID|ORGANIZATION_ID)$|"
        r"CLAUDE_CODE_USE_(BEDROCK|VERTEX|FOUNDRY)$"
    ),
    notice="The claude-code route is experimental: pyptr drives your own claude CLI with your own sign-in and is "
    "intended for your Claude plan. Check your CLI account and billing; login status alone does not establish "
    "subscription access. Anthropic's terms apply. pyptr never reads or stores Claude credentials.",
)


class ClaudeTurn(Turn):
    paid = False  # whether the turn draws on paid credits
    reply: Reply | None = None  # the model message that is arriving, or a whole one that has not been passed on

    def start(self, command: list[str], env: dict[str, str]) -> Child:
        assert self.folder
        system = Path(self.folder.name, "system.md")
        system.write_text(self.request.system, "utf-8", errors="replace")
        self.calls: dict[str, ToolCall] = {}  # of the messages passed on
        self.answered: set[str] = set()
        self.early: list[Message] = []  # results of calls whose message is still arriving
        self.steps: list[Usage] = []  # of the messages passed on
        model = self.request.model.id if self.request.model.id != "default" else _own_model()
        servers = {"mcpServers": {SERVER: {"type": "sdk", "name": SERVER}}}
        command = [
            *command,
            *RUN_FLAGS.split(),
            *("--tools", ""),
            *("--setting-sources", ""),
            *("--mcp-config", json.dumps(servers)),
            *("--allowedTools", f"{PREFIX}*"),
            *("--system-prompt-file", str(system)),
            *(("--model", model) if model else ()),
            *(("--effort", effort) if (effort := self.effort()) else ()),
            *(("--json-schema", json.dumps(_bare(self.request.schema))) if self.request.schema is not None else ()),
            *(() if self.request.session_id else ("--no-session-persistence",)),  # one answer: nothing resumes it
            *(("--resume", self.before.id) if self.before else ()),
        ]
        child = Child(command, env | QUIET)
        child.send(_control("start", {"subtype": "initialize", "hooks": None}))
        content = [_block(part) for part in self.prompt()]
        message = {"role": "user", "content": content}
        child.send({"type": "user", "message": message, "parent_tool_use_id": None, "session_id": ""})
        return child

    def interrupt(self, child: Child) -> None:
        child.send(_control("stop", {"subtype": "interrupt"}))
        until = time.monotonic() + 2
        while (left := until - time.monotonic()) > 0:
            with suppress(queue.Empty):
                line = child.inbox.get(timeout=left)
                if line is None or (line.get("response") or {}).get("request_id") == "stop":
                    return

    def held(self) -> Iterator[Message]:
        if self.reply and self.early:
            yield from self._pass_on(self.reply)

    def partial(self) -> list[Block]:
        blocks = self.reply.blocks(whole=False) if self.reply else []
        return [block for block in blocks if not isinstance(block, ToolCall)]

    def read(self) -> Steps:
        for line in self.events():
            kind = line.get("type")
            if line.get("parent_tool_use_id"):
                continue
            if kind == "stream_event":
                yield from self._streamed(line["event"])
            elif kind == "control_request":
                yield from self._asked(line["request_id"], line["request"])
            elif kind == "user":
                yield from self._ran(line["message"]["content"])
            elif kind == "system" and line.get("subtype") == "init":
                self._begun(line)
            elif kind == "rate_limit_event":
                self._limited(line.get("rate_limit_info") or {})
            elif kind == "result":
                return (yield from self._finished(line))
            if self.stopped and not self.early:
                break
        return self.message([], "stop")

    def _begun(self, line: Line) -> None:
        source = line.get("apiKeySource") or "none"
        if source != "none":
            raise SetupError(
                f"The claude CLI reported apiKeySource {source}: this turn would be billed to an API key instead of "
                "your Claude plan, so pyptr stopped it.",
                hint="Remove the key from the claude CLI's own settings, or use the anthropic provider for API billing.",
            )
        self.id, self.model = line["session_id"], line.get("model") or self.model

    def _limited(self, info: Line) -> None:
        if info.get("isUsingOverage") is True:
            if not self.paid:  # told in each turn, because it costs money
                (self.request.options.get("notice") or self.tell)(CREDITS_TEXT)
            self.paid = True
        if info.get("status") == "rejected" or info.get("errorCode") == "credits_required":
            self.resets = "an unknown time"
            with suppress(LookupError, TypeError, ValueError, OverflowError, OSError):
                self.resets = time.strftime("%Y-%m-%d %H:%M", time.localtime(int(info["resetsAt"])))

    # what the model writes

    def _streamed(self, event: Line) -> Iterator[Delta | Message]:
        """One event of the Messages API."""
        kind = event.get("type")
        if kind == "message_start":
            whole = self.request.schema is None  # else it missed the schema, and the CLI asks again
            if self.reply and whole and (self.reply.stop or self.early):  # else the CLI dropped it and asks again
                yield from self._pass_on(self.reply)
            self.reply = Reply(self.request)
            take_usage(self.reply, event["message"].get("usage"))
        elif (reply := self.reply) is None:
            return
        elif kind == "content_block_start" and event["content_block"].get("name") != ANSWER:
            yield from start_block(reply, event["index"], event["content_block"])
        elif kind == "content_block_delta":
            yield from block_delta(reply, event)
        elif kind == "content_block_stop" and event["index"] in reply.parts:
            reply.parts[event["index"]].done = True
        elif kind == "message_delta":
            reply.stop = event["delta"].get("stop_reason") or reply.stop
            take_usage(reply, event.get("usage"))
        elif kind == "message_stop" and any(part.kind == "tool" for part in reply.parts.values()):
            yield from self._pass_on(reply)

    def _pass_on(self, reply: Reply) -> Iterator[Message]:
        message = self._whole(reply)
        message.usage = replace(reply.usage(), model=self.model, cost=None)  # the CLI tells the cost at the turn's end
        self.steps.append(message.usage)
        yield message
        self.reply = None
        yield from self.early
        self.early = []

    def _whole(self, reply: Reply) -> Message:
        if reply.stop not in STOPS:
            reply.stop = "end_turn"
        reply.parts = {i: p for i, p in reply.parts.items() if p.done or p.kind != "tool"}  # half a call is none
        message = reply.message()
        for call in message.tool_calls:
            call.name = call.name.removeprefix(PREFIX)
            self.calls[call.id] = call
        return message

    # its tool calls

    def _asked(self, id: str, request: Line) -> Iterator[Message]:
        """Answer a control request of the CLI."""
        assert self.child
        kind, reply = request.get("subtype"), {"subtype": "success", "request_id": id}
        if kind == "mcp_message":
            message = request["message"]
            if message.get("method") == "tools/call":
                result = rpc(message, (yield from self._call(message["params"])))
            elif "id" in message:
                result = answer(message, self.request.tools)
            else:
                result = {"jsonrpc": "2.0", "result": {}}
            reply["response"] = {"mcp_response": result}  # type: ignore[assignment]
        elif kind == "can_use_tool":
            verdict: Line = {"behavior": "deny", "message": "Only pyptr's own tools may run here."}
            if str(request.get("tool_name")).startswith(PREFIX):  # pyptr's gate decides when the call comes in
                verdict = {"behavior": "allow", "updatedInput": request.get("input") or {}}
            reply["response"] = verdict  # type: ignore[assignment]
        else:
            reply |= {"subtype": "error", "error": f"Unsupported control request subtype: {kind}"}
        self.child.send({"type": "control_response", "response": reply})

    def _known(self) -> dict[str, ToolCall]:
        """Every call the model has written so far, by id."""
        arriving = self.reply.blocks(whole=False) if self.reply else []
        calls = [b for b in arriving if isinstance(b, ToolCall)]
        return self.calls | {c.id: ToolCall(c.id, c.name.removeprefix(PREFIX), c.args) for c in calls}

    def _call(self, params: Line) -> Generator[Message, None, Line]:
        name, args, known = params["name"], params.get("arguments") or {}, self._known()
        id = (params.get("_meta") or {}).get("claudecode/toolUseId")
        if id not in known:
            waiting = [c for c in known.values() if c.name == name and c.id not in self.answered]
            waiting.sort(key=lambda c: c.args != args)  # stable: the call with these arguments, else the first
            id = waiting[0].id if waiting else None
        call = ToolCall(id or new_id(), name, args)
        if id is None:  # a call the stream did not show
            yield self.message([call], "tool_use")
        self.answered.add(call.id)
        message, result = self.tool(call)
        yield from self._result(message)
        return result

    def _result(self, message: Message) -> Iterator[Message]:
        """Pass on a tool result, after the message with its call."""
        if self.reply is None or message.tool_call_id in self.calls:
            yield message
        else:
            self.early.append(message)

    def _ran(self, content: Any) -> Iterator[Message]:
        """The results the CLI gives its model. pyptr knows its own; the others are calls the CLI refused itself."""
        for block in content if isinstance(content, list) else ():
            call = self._known().get(block.get("tool_use_id"))
            if block.get("type") != "tool_result" or call is None or call.id in self.answered:
                continue
            if not block.get("is_error"):
                raise self.foreign(f"ran its {call.name} tool")
            self.answered.add(call.id)
            said = block.get("content")
            if isinstance(said, list):
                said = "\n".join(str(part.get("text") or "") for part in said)
            yield from self._result(
                Message("tool", [Text(str(said))], tool_call_id=call.id, tool_name=call.name, is_error=True)
            )

    # the end

    def _finished(self, line: Line) -> Steps:
        self.ended = True
        self.usage = self._usage(line)
        text, errors, kind = line.get("result"), line.get("errors"), line.get("subtype")
        declined = kind == "success" and line.get("stop_reason") == "refusal"  # the CLI calls this an error too
        if not declined and (line.get("is_error") or kind != "success"):
            detail = (
                "; ".join(map(str, errors)) if errors else text or (kind != "success" and kind) or "no reason given"
            )
            if self.before and "No conversation found" in detail:
                raise Lost(detail)
            if str(line.get("terminal_reason")).startswith("aborted"):
                raise ProviderError("Claude Code's turn was interrupted.")
            raise self.problem(detail, status=line.get("api_error_status"))
        reply = self.reply or Reply(self.request)
        if (answer := line.get("structured_output")) is not None:
            reply, text = Reply(self.request), json.dumps(answer, ensure_ascii=False)
        if isinstance(text, str) and not any(part.kind == "text" and part.pieces for part in reply.parts.values()):
            yield from reply.add(reply.part(-1, "text"), text)
        reply.stop = line.get("stop_reason") or reply.stop
        message = self._whole(reply)
        message.usage = self.usage
        return message

    def _usage(self, line: Line) -> Usage:
        """The tokens that no earlier message of the turn has, and the cost of the whole turn as an estimate at API prices.

        The CLI's total cost covers the whole session.
        """
        said = line.get("usage") or {}
        total: Any = line.get("total_cost_usd")
        input, output, read, written = (count(said.get(name)) for name in COUNTS)
        usage = Usage(input, output, read, written, provider=self.request.model.provider, model=self.model)
        for name in ("input", "output", "cache_read", "cache_write"):
            if (tokens := getattr(usage, name)) is not None:
                setattr(usage, name, max(0, tokens - sum(getattr(step, name) or 0 for step in self.steps)))
        before = self.before.totals if self.before else 0.0
        self.totals = before
        if type(total) in (int, float) and math.isfinite(total) and total >= 0:
            usage.cost = total - before if total >= before else total
            self.totals = total
        return usage


class ClaudeCode(Route):
    """A Claude plan through the person's own `claude` command."""

    cli = CLAUDE
    turn = ClaudeTurn

    def listing(self, command: list[str]) -> tuple[list[ModelInfo], str | None]:
        got: dict[str, Line] = {}

        def heard(line: Line, child: Child) -> bool:
            if line.get("type") == "control_response":
                if not got:
                    child.send(_control("settings", {"subtype": "get_settings"}))
                got[line["response"]["request_id"]] = line["response"].get("response") or {}
            return len(got) == 2

        nothing = ["--no-session-persistence", "--mcp-config", '{"mcpServers":{}}', "--tools", ""]
        env = self.cli.environment() | QUIET | {"CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1"}
        first = _control("models", {"subtype": "initialize"})
        ask([*command, *FLAGS.split(), *nothing], env, first, heard)
        rows: dict[str, ModelInfo] = {}
        default = (got.get("settings", {}).get("applied") or {}).get("model")
        for row in got["models"]["models"]:
            id = row.get("resolvedModel") or row["value"]
            if row["value"] == "default":
                default = default or id
                continue
            thinks = bool(row.get("supportsEffort") or row.get("supportsAdaptiveThinking"))
            rows.setdefault(id, ModelInfo(self.name, id, row.get("displayName") or id, images=True, thinking=thinks))
        return list(rows.values()), default


def _control(id: str, request: Line) -> Line:
    return {"type": "control_request", "request_id": id, "request": request}


def _block(part: str | Image) -> Line:
    if isinstance(part, str):
        return {"type": "text", "text": part}
    return {"type": "image", "source": {"type": "base64", "media_type": part.media_type, "data": b64(part.data)}}


def _bare(schema: Any, names: bool = False) -> Any:
    """A schema without its descriptions.

    They hold the question and go with the message; other users can read a command line.
    """
    if isinstance(schema, dict):
        return {
            key: _bare(value, key in _NAMED and not names)
            for key, value in schema.items()
            if names or key != "description"
        }
    return [_bare(item) for item in schema] if isinstance(schema, list) else schema


def _own_model() -> str | None:
    """The model the person chose in Claude Code. The CLI does not read it, as pyptr keeps its settings out."""
    if os.environ.get("ANTHROPIC_MODEL"):  # this one it reads
        return None
    folder = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    with suppress(OSError, ValueError, AttributeError):
        model = json.loads(Path(folder, "settings.json").read_text("utf-8")).get("model")
        return model if isinstance(model, str) and model else None
    return None
