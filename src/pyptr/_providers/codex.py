"""Codex as a model route: a ChatGPT plan through the person's own `codex` command.

One `codex exec` per turn, resumed by its thread id, in a read-only sandbox and without its own shell, web and
agent tools. pyptr's tools reach it through an MCP server on this computer that lives as long as the turn.
"""

from __future__ import annotations

import hmac
import json
import os
import queue
import re
import secrets
import threading
import tomllib
from collections.abc import Iterator, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from .. import __version__
from .._redact import redact
from .._types import Block, Delta, Image, ModelInfo, Text, Thinking, ToolCall, ToolSpec, Usage
from ._cli import SERVER, Child, Cli, Line, Lost, Route, Steps, Turn, answer, ask, count, new_id, rpc

TOKEN = "PYPTR_MCP_TOKEN"
CODEX = Cli(
    command="codex",
    label="Codex",
    install="Install it (brew install --cask codex, or npm install -g @openai/codex; Windows PowerShell: "
    "irm https://chatgpt.com/codex/install.ps1 | iex), then run `codex login`.",
    login="codex login",
    enclosing=re.compile(r"CODEX_MANAGED_|CODEX_SANDBOX", re.I),
    keep=("CODEX_HOME",),
    billing=re.compile(r"(OPENAI_API_KEY|CODEX_API_KEY|CODEX_ACCESS_TOKEN|OPENAI_BASE_URL)$"),
    notice="The codex route uses your own Codex CLI and its active authentication. A signed-in status can include "
    "an API-key login and does not establish subscription billing. Check your CLI account and billing. Codex "
    "adds its own instructions to each turn (about 6-9K input tokens), and the AGENTS.md of your Codex folder.",
)
# what Codex can do by itself and lets us switch off; newer models still call our tools from JavaScript that it runs
OFF = (
    "shell_tool unified_exec_tty view_image multi_agent apps plugins tool_suggest image_generation memories goals "
    "sleep_tool skill_search browser_use computer_use hooks"
)
SETTINGS: dict[str, Any] = {
    "sandbox_mode": "read-only",
    "web_search": "disabled",
    "agents.enabled": False,
    "tools.experimental_request_user_input.enabled": False,
    # instructions pyptr gives itself, the project's only when it is trusted
    "project_doc_max_bytes": 0,
    "skills.bundled.enabled": False,
    "skills.include_instructions": False,
    "cloud.skills.enabled": False,
    "include_permissions_instructions": False,
    "include_environment_context": False,
    "include_apps_instructions": False,
    # pyptr's gate decides about each call, so Codex does not ask; a call may take long
    f"mcp_servers.{SERVER}.bearer_token_env_var": TOKEN,
    f"mcp_servers.{SERVER}.default_tools_approval_mode": "approve",
    f"mcp_servers.{SERVER}.required": True,
    f"mcp_servers.{SERVER}.startup_timeout_sec": 60,
    f"mcp_servers.{SERVER}.tool_timeout_sec": 604800,
}
# the parts of a model provider's table that hold no credential: a command line can be read by other users
PROVIDER_KEYS = (
    "name base_url env_key env_key_instructions env_http_headers wire_api requires_openai_auth request_max_retries "
    "stream_max_retries stream_idle_timeout_ms supports_websockets supports_standalone_web_search model_catalog_url "
    "capabilities"
)
# asked of every MCP server when the model names none, and pyptr's is the only one; Codex then names itself
LISTINGS = ("list_mcp_resources", "list_mcp_resource_templates")
COUNTS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")


class CodexTurn(Turn):
    server: ToolServer | None = None

    def start(self, command: list[str], env: dict[str, str]) -> Child:
        assert self.folder
        self.content: list[Block] = []  # of the assistant message that is arriving
        config = _config_file()
        model = self.request.model.id if self.request.model.id != "default" else config.get("model")
        self.model = model or self.model
        settings, names = self._endpoint(config)
        settings |= SETTINGS
        if effort := self.effort():
            settings["model_reasoning_effort"] = effort
        prompt = self.prompt()
        images = []
        for number, part in enumerate(part for part in prompt if isinstance(part, Image)):
            path = Path(self.folder.name, f"{number}.{part.media_type.rpartition('/')[2]}")
            path.write_bytes(part.data)
            images += ["-i", str(path)]
        text = "\n\n".join(part for part in prompt if isinstance(part, str)) or "(see the attached image)"
        if self.request.system and not self.before:
            text = f"<{SERVER}_instructions>\n{self.request.system}\n</{SERVER}_instructions>\n\n{text}"
        inbox: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self.server = ToolServer(self.request.tools, inbox)
        settings[f"mcp_servers.{SERVER}.url"] = self.server.url
        env |= {name: os.environ[name] for name in names if name in os.environ}
        env |= {TOKEN: self.server.token, "NO_PROXY": f"{env.get('NO_PROXY') or env.get('no_proxy', '')},127.0.0.1"}
        child = Child(
            [
                *command,
                "exec",
                *(("resume", self.before.id) if self.before else ()),
                *images,
                "--json",
                "--ignore-user-config",
                "--skip-git-repo-check",
                *(() if self.request.session_id else ("--ephemeral",)),  # nothing will resume it
                *(("-m", model) if model else ()),
                *(word for feature in OFF.split() for word in ("--disable", feature)),
                *(word for key, value in settings.items() for word in ("-c", f"{key}={toml(value)}")),
                "-",
            ],
            env,
            inbox,
        )
        child.send(text)
        child.send(None)
        return child

    def _endpoint(self, config: Line) -> tuple[dict[str, Any], list[str]]:
        """The settings that say where the person's Codex gets its models, and the variables they name.

        `--ignore-user-config` keeps their other settings, MCP servers among them, out of the turn.
        """
        keys = ("model_provider", "openai_base_url", "model_catalog_json", "cli_auth_credentials_store")
        settings = {key: config[key] for key in keys if isinstance(config.get(key), str)}
        provider = settings.get("model_provider", "openai")
        table = (config.get("model_providers") or {}).get(provider) or {}
        held = [key for key, value in settings.items() if _has_login(value)]
        held += [key for key, value in table.items() if key not in PROVIDER_KEYS.split() or _has_login(value)]
        if held:
            self.tell(
                f"pyptr leaves the {', '.join(held)} of your Codex model provider {provider} off the codex command "
                "line, where other users of this computer could read them; give a key through env_key or "
                "env_http_headers in your Codex config."
            )
        settings = {key: value for key, value in settings.items() if key not in held}
        table = {key: value for key, value in table.items() if key not in held}
        if table:  # Codex splits the key of a setting at each dot, so the provider's name goes in the value
            settings["model_providers"] = {provider: table}
        return settings, [table.get("env_key", ""), *(table.get("env_http_headers") or {}).values()]

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self.server:
                self.server.close()

    def partial(self) -> list[Block]:
        return self.content

    def read(self) -> Steps:
        for item in self.events():
            if isinstance(item, tuple):
                yield from self._call(*item)
                if self.stopped:
                    break
                continue
            kind = item.get("type")
            if kind == "thread.started":
                if self.before and item["thread_id"] != self.before.id:
                    raise Lost("Codex started another thread.")
                self.id = item["thread_id"]
            elif kind in ("item.started", "item.completed"):
                yield from self._item(item["item"], done=kind == "item.completed")
            elif kind == "turn.completed":
                self.ended = True
                self.usage = self._usage(item.get("usage") or {})
                return self.message(self.content, "stop")
            elif kind == "turn.failed":
                raise self.problem(_why(item) or self.said or "no reason given")
            elif kind == "error":  # Codex may recover from it
                self.said = _why(item) or self.said
        return self.message([], "stop")

    def _item(self, item: Line, *, done: bool) -> Iterator[Delta]:
        kind, text = item.get("type"), str(item.get("text") or "").rstrip()
        if kind == "command_execution":
            raise self.foreign(f"ran a command ({str(item.get('command'))[:200]})")
        if kind == "file_change" and done and item.get("status") not in ("failed", "declined"):
            raise self.foreign("changed files")
        looked = item.get("server") == "codex" and item.get("tool") in LISTINGS
        if kind in ("web_search", "collab_tool_call") or (
            kind == "mcp_tool_call" and item.get("server") != SERVER and not looked
        ):
            raise self.foreign(f"used a tool of its own ({kind})")
        if not done:
            return
        if kind == "error":
            self.tell(redact(f"Codex: {item.get('message')}"))
        elif kind == "reasoning" and text:
            self.content.append(Thinking(text))
            yield Delta("thinking", text, len(self.content) - 1)
        elif kind == "agent_message" and text:
            if self.content and isinstance(last := self.content[-1], Text):
                text = f"\n\n{text}"
                last.text += text
            else:
                self.content.append(Text(text))
            yield Delta("text", text, len(self.content) - 1)

    def _call(self, message: Line, reply: queue.SimpleQueue[Line]) -> Iterator[Any]:
        """Run a tool call that came in over HTTP."""
        params = message["params"]
        call = ToolCall(new_id(), params["name"], params.get("arguments") or {})
        content, self.content = [*self.content, call], []
        yield self.message(content, "tool_use")
        ran, result = self.tool(call)
        reply.put(rpc(message, result))
        yield ran

    def _usage(self, said: Line) -> Usage:
        """The turn's tokens. Codex reports totals of the thread, and cached tokens as part of the input."""
        before = (self.before and self.before.totals) or {}
        self.totals = {key: count(said.get(key)) for key in COUNTS}
        grown: dict[str, int | None] = {}
        for key, total in self.totals.items():
            start = before.get(key, 0)
            grown[key] = None if total is None or start is None or total < start else total - start
        whole, read, write, out = grown.values()
        fresh = None if None in (whole, read, write) else whole - read - write  # type: ignore[operator]
        return Usage(count(fresh), out, read, write, provider=self.request.model.provider, model=self.model)


class ToolServer:
    """pyptr's tools as an MCP server on this computer. It runs none: the calls go to the turn's thread."""

    def __init__(self, tools: Sequence[ToolSpec], inbox: queue.SimpleQueue[Any]) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from .._mcp.server import BODY

        self.token = token = secrets.token_urlsafe(32)
        self.closed = closed = threading.Event()

        def run(message: Line) -> Line:
            reply: queue.SimpleQueue[Line] = queue.SimpleQueue()
            inbox.put((message, reply))
            while not closed.is_set():
                with suppress(queue.Empty):
                    return reply.get(timeout=0.5)
            text = {"type": "text", "text": "The turn is over; nothing was run."}
            return rpc(message, {"content": [text], "isError": True})

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True  # else Linux holds the body of an answer back for 40 ms

            def do_POST(self) -> None:
                sent = self.headers.get("Authorization", "").encode()
                length = self.headers.get("Content-Length", "")
                if (
                    "Origin" in self.headers
                    or self.headers.get("Host") != host
                    or not hmac.compare_digest(sent, f"Bearer {token}".encode())
                ):
                    return self.reply(401, unread=True)
                if not length.isdecimal() or int(length) > BODY:
                    return self.reply(413, unread=True)
                body = self.rfile.read(int(length))
                try:
                    message = json.loads(body)
                    if "id" not in message:
                        return self.reply(202)
                    if message.get("method") == "tools/call":
                        message["params"]["name"]
                except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
                    return self.reply(400)
                made = run(message) if message.get("method") == "tools/call" else answer(message, tools)
                self.reply(200, json.dumps(made, ensure_ascii=False).encode("utf-8", "replace"))

            def do_GET(self) -> None:
                self.reply(405)

            do_DELETE = do_GET

            def reply(self, status: int, body: bytes = b"", *, unread: bool = False) -> None:
                with suppress(OSError):  # Codex may be gone
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    if unread:  # what the caller sent
                        self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.socket.listen(128)  # of many calls at the same time, Python's 5 places can lose some
        # a caller that hangs up; the default prints a traceback
        self._server.handle_error = lambda *args: None  # type: ignore[method-assign]
        host = f"127.0.0.1:{self._server.server_address[1]}"
        self.url = f"http://{host}/mcp"
        threading.Thread(target=self._server.serve_forever, args=(0.05,), name="pyptr-codex", daemon=True).start()

    def close(self) -> None:
        self.closed.set()
        self._server.shutdown()
        self._server.server_close()


class Codex(Route):
    """A ChatGPT plan through the person's own `codex` command."""

    cli = CODEX
    turn = CodexTurn

    def listing(self, command: list[str]) -> tuple[list[ModelInfo], str | None]:
        rows: dict[str, ModelInfo] = {}
        default = _config_file().get("model")

        def heard(line: Line, child: Child) -> bool:
            nonlocal default
            if line.get("id") == "start":
                child.send({"method": "initialized"})
                child.send({"id": "models", "method": "model/list", "params": {}})
            if line.get("id") != "models":
                return False
            for row in line["result"]["data"]:
                id = row.get("model") or row["id"]
                if row.get("isDefault"):
                    default = default or id
                if not row.get("hidden"):
                    images = "image" in (row.get("inputModalities") or ())
                    thinks = bool(row.get("supportedReasoningEfforts"))
                    rows[id] = ModelInfo(self.name, id, row.get("displayName") or id, images=images, thinking=thinks)
            if cursor := line["result"].get("nextCursor"):
                child.send({"id": "models", "method": "model/list", "params": {"cursor": cursor}})
            return not cursor

        hello = {"clientInfo": {"name": SERVER, "version": __version__}}
        first = {"id": "start", "method": "initialize", "params": hello}
        whole = ask([*command, "app-server"], self.cli.environment(), first, heard)
        return list(rows.values()) if whole else [], default


def _config_file() -> Line:
    """The person's own Codex settings."""
    folder = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    with suppress(OSError, ValueError):
        return tomllib.loads(Path(folder, "config.toml").read_text("utf-8"))
    return {}


def toml(value: Any) -> str:
    """A value as TOML on one line."""
    if isinstance(value, dict):
        return "{" + ",".join(f"{toml(str(key))}={toml(item)}" for key, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(toml, value)) + "]"
    return json.dumps(value, ensure_ascii=False, default=str).replace("\x7f", "\\u007f")


def _has_login(value: Any) -> bool:
    return bool(re.search(r"://[^/?#\"]*@", toml(value)))


def _why(event: Line) -> str | None:
    """The text of an error event. It may hold the provider's whole reply, as JSON."""
    error = event.get("message") or event.get("error")
    text = error.get("message") if isinstance(error, dict) else error
    if not isinstance(text, str):
        return None
    with suppress(ValueError, TypeError, AttributeError):
        inner = json.loads(text).get("error")
        return str(inner.get("message") or text) if isinstance(inner, dict) else text
    return text
