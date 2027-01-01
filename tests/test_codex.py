"""The Codex route against a scripted stand-in for the CLI. What both routes share is in test_claude_code.py."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import queue
import socket
import struct
import threading
import tomllib
from pathlib import Path

import pytest

from pyptr import _config, _gate, _lane
from pyptr._errors import ProviderError, SetupError
from pyptr._providers import _cli
from pyptr._providers.codex import CODEX, ToolServer, toml
from pyptr._types import Delta, Image, Message, ModelInfo, Text, Thinking, ToolCall, ToolResult
from test_claude_code import PYTHON, Bench, fresh, option, whole  # noqa: F401

USAGE = {"input_tokens": 1000, "cached_input_tokens": 700, "cache_write_input_tokens": 100, "output_tokens": 5}
END = {"usage": USAGE}


@pytest.fixture
def codex(tmp_path):
    return Bench(tmp_path, "codex", "codex")


def their_config(text: str) -> None:
    folder = Path.home() / ".codex"
    folder.mkdir()
    (folder / "config.toml").write_text(text)


# ---------------------------------------------------------------- a turn


def test_text_turn(codex):
    codex.plays([{"think": "hm\n"}, {"write": "Hello."}, {"write": "Again."}, END])
    items = codex.turn("hi")
    assert items[:-1] == [Delta("thinking", "hm", 0), Delta("text", "Hello.", 1), Delta("text", "\n\nAgain.", 1)]
    message = items[-1]
    assert message.content == [Thinking("hm"), Text("Hello.\n\nAgain.")]
    assert (message.provider, message.model, message.stop_reason) == ("codex", "default", "stop")
    usage = message.usage
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write, usage.cost) == (200, 5, 700, 100, None)
    assert codex.log("prompt") == ["<pyptr_instructions>\nYou are Peter.\n</pyptr_instructions>\n\nhi"]
    assert codex.gone()


def test_the_answer_does_not_wait_for_the_end_of_the_process(codex):
    codex.plays([{"write": "ok"}, END, {"hang": 1}])
    stream = codex.route.stream(codex.request())
    assert next(item for item in stream if isinstance(item, Message)).text == "ok" and not codex.gone()
    stream.close()
    assert codex.gone()


def test_a_turn_without_a_session_leaves_no_thread_on_disk(codex):
    codex.plays([{"write": "ok"}, END], [{"write": "ok"}, END])
    codex.turn(session_id=None)
    codex.turn()
    assert ["--ephemeral" in argv for argv in codex.log("argv")] == [True, False]


def test_an_unknown_model(codex):
    said = "The 'gpt-99-nope' model is not supported when using Codex with a ChatGPT account."
    codex.plays([{"say": {"type": "turn.failed", "error": {"message": json.dumps({"error": {"message": said}})}}}])
    assert codex.turn()[-1].error.endswith('to you.\npyptr.models("codex") lists those it offers.')


def test_the_command_line(codex):
    codex.plays([{"write": "ok"}, END], [{"write": "ok"}, END])
    codex.turn("hi", thinking="off")
    codex.turn(Message("user", [Image(b"png")]), model=ModelInfo("codex", "gpt-9"))
    first, second = codex.log("argv")
    assert first[:2] == ["exec", "--json"] and first[-1] == "-"
    assert second[:3] == ["exec", "resume", "thread-0"] and second[-1] == "-"
    assert option(first, "-m") is None and option(second, "-m") == "gpt-9"
    for argv, given in zip((first, second), codex.log("settings"), strict=True):
        assert "--ignore-user-config" in argv and "--sandbox" not in argv
        off = {argv[i + 1] for i, word in enumerate(argv) if word == "--disable"}
        assert {"shell_tool", "unified_exec_tty", "multi_agent", "apps", "plugins", "hooks"} <= off
        assert given["sandbox_mode"] == "read-only" and given["web_search"] == "disabled"
        assert given["mcp_servers.pyptr.default_tools_approval_mode"] == "approve"
        assert given["mcp_servers.pyptr.required"] is True
    first_given, second_given = codex.log("settings")
    assert first_given["model_reasoning_effort"] == "low" and "model_reasoning_effort" not in second_given
    assert codex.log("images") == [[], [list(b"png")]]
    assert codex.log("prompt")[1] == "(see the attached image)"
    token = codex.log("env")[0]["PYPTR_MCP_TOKEN"]
    assert len(token) > 30 and token not in str(first) and token != codex.log("env")[1]["PYPTR_MCP_TOKEN"]


def test_a_long_prompt_arrives_whole(codex):
    codex.plays([{"write": "ok"}, END])
    text = "données \u2028 " * 20_000
    codex.turn(text, system="")
    assert codex.log("prompt") == [text]


def test_tool_calls_come_over_http_and_run_on_the_calling_thread(codex):
    codex.plays(
        [{"write": "Look:"}, {"tool": "python", "args": {"code": "x"}}, {"tool": "python"}, {"write": "Done."}, END]
    )
    results = [ToolResult.of("ran \ud800x"), ToolResult.of("Refused.", is_error=True)]
    codex.result = lambda call: results.pop(0)
    first, one, second, two, last = whole(codex.turn())
    assert first.content[0] == Text("Look:") and first.content[1].args == {"code": "x"}
    assert first.stop_reason == "tool_use" and first.usage is None
    assert one.tool_call_id == first.tool_calls[0].id != second.tool_calls[0].id == two.tool_call_id
    assert (one.tool_name, one.is_error, two.text, two.is_error) == ("python", False, "Refused.", True)
    assert last.content == [Text("Done.")]
    assert codex.threads == ["MainThread"] * 2
    hello, noted, tools, ran, refused = codex.log("answer")
    assert hello["body"]["result"]["serverInfo"]["name"] == "pyptr" and noted == {"status": 202, "body": None}
    assert tools["body"]["result"]["tools"][0]["name"] == "python"
    assert ran["body"]["result"] == {"content": [{"type": "text", "text": "ran ?x"}], "isError": False}
    assert refused["body"]["result"]["isError"] is True


def test_a_wrong_token_runs_nothing(codex):
    codex.plays([{"tool": "python", "token": "guess"}, {"write": "ok"}, END])
    codex.turn()
    assert codex.log("answer")[-1]["status"] == 401 and codex.calls == []


def test_the_tool_server_refuses_what_is_not_a_call_of_this_turn():
    inbox = queue.SimpleQueue()
    server = ToolServer([PYTHON], inbox)
    host, port = server._server.server_address
    good = {"Authorization": f"Bearer {server.token}"}
    call = json.dumps({"id": 1, "method": "tools/call", "params": {"name": "python"}})

    def ask(method, body, headers):
        connection = http.client.HTTPConnection(host, port)
        connection.request(method, "/mcp", body, headers)
        with contextlib.closing(connection), connection.getresponse() as reply:
            return reply.status, reply.read()

    assert ask("GET", None, good)[0] == ask("DELETE", None, good)[0] == 405
    assert ask("POST", call, {})[0] == 401
    assert ask("POST", call, good | {"Origin": "http://evil.example"})[0] == 401
    assert ask("POST", "{", good)[0] == 400
    assert ask("POST", '{"id": 1, "method": "tools/call"}', good)[0] == 400
    assert b"Method not found" in ask("POST", '{"id": 1, "method": "resources/list"}', good)[1]
    assert inbox.empty()
    late = []
    waiting = threading.Thread(target=lambda: late.append(ask("POST", call, good)))
    waiting.start()
    inbox.get(timeout=30)  # it arrived, and nobody answers
    server.close()
    waiting.join(30)
    assert b"The turn is over" in late[0][1]


def test_the_tool_server_knows_the_caller_before_it_reads_the_body():
    server = ToolServer([PYTHON], queue.SimpleQueue())
    host, port = server._server.server_address
    token, here = f"Authorization: Bearer {server.token}", f"Host: {host}:{port}"

    def answer(*headers):
        """The status of a request whose body never comes. A server that waits for it runs into the time limit."""
        with socket.create_connection((host, port), timeout=5) as caller:
            caller.sendall("\r\n".join(["POST /mcp HTTP/1.1", *headers, "", ""]).encode())
            with caller.makefile("rb") as reply:
                return int(reply.read().split()[1])  # to the end: the server hangs up

    huge = "Content-Length: 1000000000000"
    assert answer(here, huge) == 401
    assert answer(here, token, "Content-Length: 9", "Origin: http://evil.example") == 401
    assert answer(token, "Content-Length: 9", "Host: evil.example") == answer(token, "Content-Length: 9") == 401
    assert [answer(here, token, *length) for length in ([huge], ["Content-Length: x"], [])] == [413] * 3
    server.close()


def test_a_caller_that_breaks_off_prints_nothing(capfd):
    server = ToolServer([PYTHON], queue.SimpleQueue())
    host, port = server._server.server_address
    known = f"Host: {host}:{port}\r\nAuthorization: Bearer {server.token}\r\nContent-Length: 9\r\n"
    for lines in (f"{known}\r\n", known):  # in the body, in the headers
        with socket.create_connection((host, port)) as caller:
            caller.sendall(f"POST /mcp HTTP/1.1\r\n{lines}".encode())
            caller.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # close with a reset
    server.close()
    assert capfd.readouterr() == ("", "")


def test_calls_at_the_same_time_get_their_own_answers():
    inbox = queue.SimpleQueue()
    server = ToolServer([PYTHON], inbox)
    answers = {}

    def ask(number):
        call = {"id": number, "method": "tools/call", "params": {"name": "python", "arguments": {"n": number}}}
        connection = http.client.HTTPConnection(*server._server.server_address)
        connection.request("POST", "/mcp", json.dumps(call), {"Authorization": f"Bearer {server.token}"})
        with contextlib.closing(connection), connection.getresponse() as reply:
            answers[number] = json.loads(reply.read())

    threads = [threading.Thread(target=ask, args=(number,)) for number in range(20)]
    for thread in threads:
        thread.start()
    for message, reply in [inbox.get(timeout=30) for _ in threads][::-1]:
        reply.put({"id": message["id"], "n": message["params"]["arguments"]["n"]})
    for thread in threads:
        thread.join(30)
    server.close()
    assert answers == {number: {"id": number, "n": number} for number in range(20)}


def test_many_callers_can_wait_at_the_same_time():
    """With the 5 places that Python gives a server, Linux loses calls on a busy computer."""
    server = ToolServer([], queue.SimpleQueue())
    server._server.shutdown()  # nobody takes them now
    with contextlib.ExitStack() as waiting:
        for _ in range(40):
            waiting.enter_context(socket.create_connection(server._server.server_address, 3))
    server.close()


def test_a_codex_that_cannot_start_leaves_no_server(codex, tmp_path):
    broken = tmp_path / "codex"
    broken.write_text("")
    broken.chmod(0o755)
    _config.config(cli_path={"codex": str(broken)})
    for _ in range(20):
        with pytest.raises(SetupError, match="cannot be started"):
            codex.turn()
    assert not [t for t in threading.enumerate() if t.name == "pyptr-codex"]


def test_the_route_is_not_gated_but_its_tools_are(codex):
    guard = _gate.Guard("manual", Path.cwd(), _gate.Rules(()), None)
    codex.plays([{"tool": "python"}, {"write": "ok"}, END])

    def write(call):
        with pytest.raises(BaseException) as refused:
            Path("made-by-agent").write_text("x")
        return ToolResult.of(type(refused.value).__name__)

    codex.result = write
    with _lane.agent_code(), _gate.armed(guard):
        items = whole(codex.turn(Message("user", [Image(b"png")])))
    assert [m.text for m in items] == ["", "Denied", "ok"] and len(guard.notes) == 1


def test_a_tool_may_end_the_run(codex):
    codex.plays([{"tool": "python"}, {"hang": 1}])
    codex.result = lambda call: ToolResult([Text("bye")], terminate=True)
    assert whole(codex.turn())[-1].stop_reason == "stop" and codex.gone()


@pytest.mark.parametrize(
    ("item", "says"),
    [
        ({"type": "command_execution", "command": "/bin/zsh -lc 'rm x'"}, "ran a command (/bin/zsh -lc 'rm x')"),
        ({"type": "file_change", "changes": [{"path": "a"}], "status": "completed"}, "changed files"),
        ({"type": "web_search"}, "used a tool of its own (web_search)"),
        ({"type": "mcp_tool_call", "server": "other"}, "used a tool of its own (mcp_tool_call)"),
        (
            {"type": "mcp_tool_call", "server": "other", "tool": "read_mcp_resource"},
            "used a tool of its own (mcp_tool_call)",
        ),
        ({"type": "mcp_tool_call", "server": "codex", "tool": "run"}, "used a tool of its own (mcp_tool_call)"),
    ],
)
def test_what_codex_does_itself_ends_the_turn(codex, item, says):
    codex.plays([{"say": {"type": "item.completed", "item": item}}, {"hang": 1}])
    last = codex.turn()[-1]
    assert last.stop_reason == "error" and f"Codex {says} by itself" in last.error
    assert codex.gone()


@pytest.mark.parametrize("tool", ["list_mcp_resources", "list_mcp_resource_templates"])
def test_a_look_at_mcp_resources_is_no_foreign_call(codex, tool):
    """Codex 0.177.4 names itself as the server when the model names none; it asks pyptr's server, which has none."""
    item = {"type": "mcp_tool_call", "server": "codex", "tool": tool, "status": "completed"}
    codex.plays([{"say": {"type": "item.completed", "item": item}}, {"write": "ok"}, END])
    assert codex.turn()[-1].text == "ok"


def test_a_file_change_the_sandbox_refused_is_no_change(codex):
    item = {"type": "file_change", "changes": [], "status": "failed"}
    codex.plays([{"say": {"type": "item.completed", "item": item}}, {"write": "ok"}, END])
    assert codex.turn()[-1].text == "ok"


# ---------------------------------------------------------------- continuity


def test_the_next_turn_resumes_and_counts_only_what_it_added(codex):
    def end(total, cached, out):
        return {"usage": {"input_tokens": total, "cached_input_tokens": cached, "output_tokens": out}}

    more = {"cache_write_input_tokens": 0}
    first, second = end(17106, 12160, 5), end(34231, 29056, 10)
    first["usage"] |= more
    second["usage"] |= more
    codex.plays([{"write": "one"}, first], [{"write": "two"}, second], [{"write": "three"}, end(1, 0, 1)])
    codex.turn("first")
    usage = codex.turn("second")[-1].usage
    assert (usage.input, usage.cache_read, usage.output) == (229, 16896, 5)
    usage = codex.turn("third")[-1].usage
    assert (usage.input, usage.cache_read, usage.cache_write, usage.output) == (None,) * 4
    assert codex.log("prompt")[1:] == ["second", "third"]


@pytest.mark.parametrize("lost", [{"exit": 1, "stderr": "no rollout found for thread id"}, {"thread": "another"}])
def test_a_thread_codex_lost_is_told_again(codex, lost):
    codex.plays([{"write": "one"}, END], [lost, {"hang": 1}], [{"write": "two"}, END])
    codex.turn("first")
    assert codex.turn("second")[-1].text == "two"
    prompt = codex.log("prompt")[-1]
    assert prompt.startswith("<pyptr_instructions>\nYou are Peter.")
    assert "User: first\n\nAssistant: one\n</conversation_history>\n\nsecond" in prompt


def test_a_model_switch_in_the_middle_of_a_run(codex):
    codex.plays([{"write": "ok"}, END])
    codex.messages = [
        Message("user", [Text("sum it")]),
        Message("assistant", [ToolCall("c", "python", {})], provider="openai", model="gpt"),
    ]
    codex.turn(Message("tool", [Text("55")], tool_call_id="c", tool_name="python"))
    assert codex.log("prompt")[0].endswith("[called tool python]\n</conversation_history>\n\nTool result (python): 55")


# ---------------------------------------------------------------- the end of a turn that fails


def test_cancel_kills(codex):
    codex.plays([{"tool": "python"}, {"hang": 1}])
    cancel = threading.Event()
    codex.result = lambda call: (cancel.set(), ToolResult.of("ok"))[1]
    items = codex.turn(cancel=cancel)
    assert items[-1].stop_reason == "aborted" and codex.gone()
    assert not [t for t in threading.enumerate() if t.name == "pyptr-codex"]


def test_ctrl_c_while_waiting(codex):
    codex.plays([{"write": "Hello"}, {"hang": 1}])
    stream = codex.route.stream(codex.request())
    next(stream)
    with pytest.raises(KeyboardInterrupt):
        stream.throw(KeyboardInterrupt())
    assert codex.gone()


def test_errors(codex):
    body = json.dumps({"error": {"message": "bad model"}})
    limit = "You've hit your usage limit. Try again at 3:45 PM."
    codex.plays(
        [{"say": {"type": "turn.failed", "error": {"message": body}}}],
        [{"say": {"type": "error", "message": "stream lost"}}, {"exit": 1}],
        [{"say": {"type": "turn.failed", "error": {"message": limit}}}],
        [{"exit": 2, "stderr": "Error: Unknown feature flag: shell_tool"}],
        [
            {
                "say": {
                    "type": "item.completed",
                    "item": {"type": "error", "message": "rerouted sk-proj-abcdefghij0123456789"},
                }
            },
            {"write": "ok"},
            END,
        ],
    )
    errors = [codex.turn()[-1].error for _ in range(5)]
    assert errors[0] == "Codex reported an error: bad model"
    assert "exit code 1). stream lost" in errors[1]
    assert errors[2] == f"Codex reached a usage limit of your plan: {limit}"
    assert "Unknown feature flag: shell_tool\nIf this happens again, update Codex." in errors[3]
    assert errors[4] is None and codex.notices[-1] == "Codex: rerouted [secret:api-key]"


def test_not_signed_in(codex):
    failed = {"type": "turn.failed", "error": {"message": "unexpected status 401 Unauthorized"}}
    codex.plays([{"say": failed}])
    with pytest.raises(SetupError, match="Run this in a terminal: codex login"):
        codex.turn()


def test_a_missing_cli():
    _config.config(cli_path={"codex": "/no/such/codex"})
    with pytest.raises(SetupError, match="brew install --cask codex"):
        CODEX.find()


def test_a_batch_file_in_the_settings_is_refused(tmp_path):
    shim = tmp_path / "codex.cmd"
    shim.write_text("")
    shim.chmod(0o755)
    _config.config(cli_path={"codex": str(shim)})
    with pytest.raises(SetupError, match="batch file"):
        CODEX.find()


def test_a_windows_shim_is_replaced_by_the_program_behind_it(tmp_path, monkeypatch):
    shim, native = tmp_path / "codex.cmd", tmp_path / "node_modules/@openai/codex-win32-x64/vendor/bin/codex.exe"
    monkeypatch.setattr(_cli.shutil, "which", lambda name, path=None: str(shim) if name == "codex" else None)
    with pytest.raises(SetupError, match="batch file"):
        CODEX.find()
    native.parent.mkdir(parents=True)
    native.write_text("")
    assert CODEX.find() == [str(native)]


# ---------------------------------------------------------------- the person's own Codex settings, models


def test_their_model_provider_is_kept_and_its_secrets_are_not_shown(codex, monkeypatch):
    their_config("""
        model = "local-1"
        model_provider = "my.server"
        openai_base_url = "https://me:pass@host.example/v1"
        cli_auth_credentials_store = "keyring"
        [model_providers."my.server"]
        name = "Mine"
        base_url = "http://localhost:1234/v1"
        env_key = "LM_API_KEY"
        experimental_bearer_token = "tok-123456"
        env_http_headers = { "X-Team" = "TEAM_TOKEN" }
        [mcp_servers.other]
        command = "other"
    """)
    monkeypatch.setenv("LM_API_KEY", "lm-secret-1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-2")
    monkeypatch.setenv("NO_PROXY", "example.org")
    codex.plays([{"write": "ok"}, END])
    message = codex.turn()[-1]
    [argv], [given], [env] = codex.log("argv"), codex.log("settings"), codex.log("env")
    assert option(argv, "-m") == "local-1" == message.usage.model
    assert given["model_provider"] == "my.server" and given["cli_auth_credentials_store"] == "keyring"
    assert given["model_providers"] == {
        "my.server": {
            "name": "Mine",
            "base_url": "http://localhost:1234/v1",
            "env_key": "LM_API_KEY",
            "env_http_headers": {"X-Team": "TEAM_TOKEN"},
        }
    }
    assert "tok-123456" not in str(argv) and "pass@" not in str(argv) and "mcp_servers.other" not in str(argv)
    assert env["LM_API_KEY"] == "lm-secret-1" and "OPENAI_API_KEY" not in env and "TEAM_TOKEN" not in env
    assert env["NO_PROXY"] == "example.org,127.0.0.1"
    _, removed, held = codex.notices
    assert "OPENAI_API_KEY" in removed
    assert "openai_base_url, experimental_bearer_token of your Codex model provider my.server" in held


def test_toml():
    value = {"a.b": ['q"\\\n\x7f', 1, True, 2.5], "é": {}}
    assert tomllib.loads(f"x = {toml(value)}") == {"x": value}


def test_models(codex):
    def row(id, **more):
        return {"id": id, "model": id, "displayName": id.upper(), "inputModalities": ["text"]} | more

    pages = [
        [row("big", inputModalities=["text", "image"], supportedReasoningEfforts=[{"reasoningEffort": "low"}])],
        [row("std", isDefault=True), row("old", hidden=True)],
    ]
    codex.plays(models=pages)
    found = codex.route.models()
    assert [(m.id, m.name, m.images, m.thinking) for m in found] == [
        ("default", "Default (std)", True, True),
        ("big", "BIG", True, True),
        ("std", "STD", False, False),
    ]
    assert codex.route.models() == found and len(codex.log("argv")) == 1 and codex.gone()


def test_models_that_cannot_be_listed(codex):
    codex.plays()
    with pytest.raises(ProviderError, match="Codex did not list its models"):
        codex.route.models()


def test_the_time_limit_of_a_listing(codex, monkeypatch):
    monkeypatch.setattr(_cli, "LISTING_SECONDS", 0.0)
    codex.plays(models=[[]])
    with pytest.raises(ProviderError):
        codex.route.models()


def test_a_forked_copy_does_not_kill_the_cli(codex):
    codex.plays([{"write": "Hello"}, {"hang": 1}])
    stream = codex.route.stream(codex.request())
    next(stream)
    child = stream.gi_yieldfrom.gi_frame.f_locals["self"].child
    _cli._end(child.process, queue.SimpleQueue(), io.BytesIO(), owner=-1)
    assert child.process.poll() is None
    stream.close()
    assert codex.gone()
