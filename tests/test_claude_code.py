"""The Claude Code route against a scripted stand-in for the CLI, and what it shares with the Codex route."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import pyptr
from pyptr import _config, _gate, _lane, _providers, _redact
from pyptr._errors import ProviderError, SetupError
from pyptr._providers import _cli
from pyptr._providers.claude_code import CLAUDE
from pyptr._types import Delta, Image, Message, ModelInfo, Request, Text, Thinking, ToolCall, ToolResult, ToolSpec

FIXTURES = Path(__file__).parent / "fixtures"
PYTHON = ToolSpec("python", "Run Python", {"type": "object", "properties": {"code": {"type": "string"}}})


class Bench:
    """A scripted CLI, a session's history and a record of the tool calls that reached pyptr."""

    def __init__(self, folder: Path, command: str, provider: str) -> None:
        self.script, self.command, self.provider = folder / f"{command}.json", command, provider
        self.messages: list[Message] = []
        self.calls: list[ToolCall] = []
        self.threads: list[str] = []
        self.notices: list[str] = []
        self.result = lambda call: ToolResult.of(f"ran {call.args.get('code')}")
        fake = [sys.executable, str(FIXTURES / f"fake_{command}.py"), str(self.script)]
        _config.config(cli_path={command: fake})
        self.route, self.model, _ = _providers.resolve(provider)

    def plays(self, *runs: list[dict], **more) -> Bench:
        """Set what each start of the CLI does."""
        self.script.write_text(json.dumps({"runs": runs, **more}))
        return self

    def _tool(self, call: ToolCall) -> ToolResult:
        self.calls.append(call)
        self.threads.append(threading.current_thread().name)
        return self.result(call)

    def request(self, prompt: str | Message = "go", **more) -> Request:
        self.messages.append(prompt if isinstance(prompt, Message) else Message("user", [Text(prompt)]))
        options = {"call_tool": self._tool, "notice": self.notices.append, **more.pop("options", {})}
        settings = {"model": self.model, "system": "You are Peter.", "tools": [PYTHON], "session_id": "s1"} | more
        return Request(messages=list(self.messages), options=options, **settings)

    def turn(self, prompt: str | Message = "go", **more) -> list[Delta | Message]:
        """One turn as the kernel runs it: every whole message joins the history, unless the turn failed."""
        items = list(self.route.stream(self.request(prompt, **more)))
        said = [item for item in items if isinstance(item, Message)]
        if said[-1].stop_reason not in ("error", "aborted"):
            self.messages += said
        return items

    def log(self, key: str) -> list:
        """What the CLI noted under a key, over all its starts."""
        rows = map(json.loads, Path(f"{self.script}.log").read_text().splitlines())
        return [row[key] for row in rows if key in row]

    def gone(self) -> bool:
        """Whether every process that was started has ended."""
        return not any(map(alive, self.log("pid")))


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def whole(items: list) -> list[Message]:
    return [item for item in items if isinstance(item, Message)]


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(_cli, "_told", set())
    monkeypatch.setattr(_cli, "_kept", {})
    monkeypatch.setattr(_cli, "_listings", {})
    monkeypatch.setattr(_config, "_session", {})
    for name in os.environ:  # the tests may run inside one of the CLIs
        if name.startswith(("ANTHROPIC", "CLAUDE", "CODEX", "OPENAI")):
            monkeypatch.delenv(name)


@pytest.fixture
def claude(tmp_path):
    return Bench(tmp_path, "claude", "claude-code")


def option(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


def told(bench: Bench) -> list[list[dict]]:
    """The content of each user message the CLI got."""
    return [line["message"]["content"] for line in bench.log("heard") if line["type"] == "user"]


# ---------------------------------------------------------------- a turn


def test_the_tokens_of_a_turn_are_counted_once(claude):
    """Numbers of a real turn of CLI 2.1.337: two steps with calls, then the answer; the result has their sum."""

    def event(**event):
        return {"say": {"type": "stream_event", "event": event}}

    def said(content, input, output, read, write):
        usage = {"input_tokens": input, "cache_read_input_tokens": read, "cache_creation_input_tokens": write}
        block = {"type": "tool_use", "id": f"t{write}", "name": "mcp__pyptr__python", "input": {}}
        delta = {"type": "input_json_delta", "partial_json": '{"code": "z"}'}
        if content == "text":
            block, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": "42"}
        return [
            event(type="message_start", message={"id": "m", "usage": usage | {"output_tokens": 1}}),
            event(type="content_block_start", index=0, content_block=block),
            event(type="content_block_delta", index=0, delta=delta),
            event(type="content_block_stop", index=0),
            event(type="message_delta", delta={"stop_reason": "x"}, usage=usage | {"output_tokens": output}),
            event(type="message_stop"),
        ]

    usage = {"input_tokens": 6, "output_tokens": 154, "cache_read_input_tokens": 9131}
    usage["cache_creation_input_tokens"] = 2467
    steps = [*said("tool", 2, 61, 1488, 2284), *said("tool", 2, 54, 3772, 99), *said("text", 2, 39, 3871, 84)]
    claude.plays([*steps, {"result": {"usage": usage, "total_cost_usd": 0.0007}}])
    rows = [m.usage for m in whole(claude.turn()) if m.role == "assistant"]
    assert [(u.input, u.output, u.cache_read, u.cache_write) for u in rows] == [
        (2, 61, 1488, 2284),
        (2, 54, 3772, 99),
        (2, 39, 3871, 84),
    ]
    assert [u.cost for u in rows] == [None, None, 0.0007]


def test_text_turn(claude):
    claude.plays([{"thinking": "hm", "write": "Hello there"}, {"result": {"result": "Hello there"}}])
    items = claude.turn("hi")
    assert "".join(d.text for d in items if isinstance(d, Delta) and d.kind == "text") == "Hello there"
    assert "".join(d.text for d in items if isinstance(d, Delta) and d.kind == "thinking") == "hm"
    [message] = whole(items)
    assert message is items[-1]
    assert message.content == [Thinking("hm"), Text("Hello there")]
    assert (message.provider, message.model, message.stop_reason) == ("claude-code", "default", "stop")
    usage = message.usage
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write, usage.cost) == (12, 9, 100, 20, 0.1)
    assert usage.model == "claude-real-1"
    assert claude.gone()


def test_the_command_line_and_the_system_prompt(claude):
    claude.plays([{"write": "ok"}, {"result": {}}])
    claude.turn("hi", thinking="high")
    [argv] = claude.log("argv")
    assert argv[:5] == ["-p", "--input-format", "stream-json", "--output-format", "stream-json"]
    assert option(argv, "--tools") == "" and option(argv, "--setting-sources") == ""
    assert "--strict-mcp-config" in argv and option(argv, "--permission-prompt-tool") == "stdio"
    assert json.loads(option(argv, "--mcp-config")) == {"mcpServers": {"pyptr": {"type": "sdk", "name": "pyptr"}}}
    assert option(argv, "--allowedTools") == "mcp__pyptr__*"
    assert option(argv, "--effort") == "high"
    assert option(argv, "--model") is None and "--resume" not in argv
    assert claude.log("system") == ["You are Peter."]
    assert not Path(option(argv, "--system-prompt-file")).exists()


def test_the_cli_sees_pyptrs_tools(claude):
    claude.plays([{"write": "ok"}, {"result": {}}])
    claude.turn()
    answers = [
        line["response"]["response"]["mcp_response"]
        for line in claude.log("heard")
        if line["type"] == "control_response"
    ]
    assert answers[0]["result"]["protocolVersion"] == "2025-11-25"
    assert answers[1] == {"jsonrpc": "2.0", "result": {}}
    [tool] = answers[2]["result"]["tools"]
    assert tool == {"name": "python", "description": "Run Python", "inputSchema": PYTHON.schema}


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("meta", [False, True])
def test_tool_calls_run_on_the_calling_thread(claude, early, meta):
    tools = [{"name": "python", "args": {"code": "x = 1"}, "id": "toolu_a"}]
    tools.append({"name": "python", "args": {"code": "x = 2"}, "id": "toolu_b"})
    claude.plays([{"text": "Look:", "tools": tools, "early": early, "meta": meta}, {"write": "Done."}, {"result": {}}])
    first, one, two, last = whole(claude.turn())
    assert first.content[0] == Text("Look:")
    assert [(c.id, c.name, c.args) for c in first.tool_calls] == [
        ("toolu_a", "python", {"code": "x = 1"}),
        ("toolu_b", "python", {"code": "x = 2"}),
    ]
    assert (first.stop_reason, first.usage.output, first.usage.cost) == ("tool_use", 9, None)
    assert (one.role, one.tool_call_id, one.tool_name, one.text) == ("tool", "toolu_a", "python", "ran x = 1")
    assert (two.tool_call_id, two.text, two.is_error) == ("toolu_b", "ran x = 2", False)
    assert last.text == "Done." and last.usage.cost == 0.1
    assert claude.threads == ["MainThread"] * 2


def test_a_refused_tool_and_an_image_reach_the_cli(claude):
    claude.plays([{"tools": [{"name": "python"}]}, {"tools": [{"name": "python"}]}, {"write": "ok"}, {"result": {}}])
    results = [ToolResult.of("Refused: it deletes files.", is_error=True), ToolResult([Image(b"png")])]
    claude.result = lambda call: results.pop(0)
    items = whole(claude.turn())
    assert items[1].is_error and items[1].text == "Refused: it deletes files."
    sent = [
        line["response"]["response"]["mcp_response"]["result"]
        for line in claude.log("heard")
        if "content" in str(line) and line["type"] == "control_response"
    ]
    assert {"content": [{"type": "text", "text": "Refused: it deletes files."}], "isError": True} in sent
    image = {"type": "image", "data": base64.b64encode(b"png").decode(), "mimeType": "image/png"}
    assert {"content": [image], "isError": False} in sent


def test_a_call_the_stream_did_not_show_gets_a_message(claude):
    params = {"name": "python", "arguments": {"code": "1"}}
    message = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": params}
    ask = {"subtype": "mcp_message", "server_name": "pyptr", "message": message}
    claude.plays([{"ask": ask}, {"write": "ok"}, {"result": {}}])
    call, result, _ = whole(claude.turn())
    assert call.tool_calls[0].id == result.tool_call_id


def test_only_pyptrs_tools_may_run(claude):
    def may(name):
        return {"ask": {"subtype": "can_use_tool", "tool_name": name, "input": {"a": 1}, "tool_use_id": "t"}}

    claude.plays([may("Bash"), may("mcp__pyptr__python"), {"ask": {"subtype": "new"}}, {"write": ""}, {"result": {}}])
    claude.turn()
    verdicts = [line["response"] for line in claude.log("heard") if line["type"] == "control_response"][3:]
    assert verdicts[0]["response"]["behavior"] == "deny"
    assert verdicts[1]["response"] == {"behavior": "allow", "updatedInput": {"a": 1}}
    assert verdicts[2]["subtype"] == "error"


def test_a_call_the_cli_refuses_itself_is_recorded(claude):
    claude.plays([{"tools": [{"name": "Bash", "own": True, "refused": True}]}, {"write": "ok"}, {"result": {}}])
    call, result, last = whole(claude.turn())
    assert call.tool_calls[0].name == "Bash"
    assert result.is_error and result.text == "No such tool available"
    assert last.text == "ok" and claude.calls == []


def test_a_command_of_the_cli_itself_ends_the_turn(claude):
    claude.plays([{"tools": [{"name": "Bash", "own": True}]}, {"write": "ok"}, {"result": {}}])
    last = claude.turn()[-1]
    assert last.stop_reason == "error" and "ran its Bash tool by itself" in last.error
    assert claude.gone()


def test_a_tool_may_end_the_run(claude):
    claude.plays([{"tools": [{"name": "python"}]}, {"hang": "polite"}])
    claude.result = lambda call: ToolResult([Text("bye")], terminate=True)
    items = whole(claude.turn())
    assert [m.role for m in items] == ["assistant", "tool", "assistant"]
    assert items[-1].stop_reason == "stop" and claude.gone()


def test_a_kernel_that_stops_at_a_message_stops_its_calls(claude):
    claude.plays([{"tools": [{"name": "python", "id": f"t{i}"}], "early": False} for i in range(3)])
    stream = claude.route.stream(claude.request())
    for item in stream:  # as the kernel does at its limit of model requests: where the next message begins
        if claude.calls and isinstance(item, Delta):
            break
    stream.close()
    assert len(claude.calls) == 1 and claude.gone()


@pytest.mark.parametrize("content", [[], [Text("")], [Text(" \n")]])
def test_a_result_without_text_is_not_sent_blank(claude, content):
    turn = _cli.Turn(claude.route.cli, claude.request(), None)
    claude.result = lambda call: ToolResult(content)
    message, result = turn.tool(ToolCall("c", "python"))
    assert message.content == content
    assert result == {"content": [{"type": "text", "text": "(no output)"}], "isError": False}


def test_a_call_whose_arguments_the_cli_completed_is_still_the_models(claude):
    tools = [{"name": "python", "args": {"code": "1"}, "sent": {"code": "1", "timeout": 5}, "id": "toolu_a"}]
    claude.plays([{"tools": tools, "meta": False}, {"write": "ok"}, {"result": {}}])
    call, result, last = whole(claude.turn())
    assert (call.tool_calls[0].id, result.tool_call_id, last.text) == ("toolu_a", "toolu_a", "ok")
    assert claude.calls[0].args == {"code": "1", "timeout": 5}


def test_a_call_that_ran_before_the_turn_broke_off_is_told(claude):
    claude.plays([{"text": "Look:", "tools": [{"name": "python", "id": "toolu_a"}], "early": True}, {"hang": "deaf"}])
    cancel = threading.Event()
    claude.result = lambda call: (cancel.set(), ToolResult.of("half done", is_error=True))[1]
    call, result, last = whole(claude.turn(cancel=cancel))
    assert call.text == "Look:" and call.tool_calls[0].id == result.tool_call_id == "toolu_a"
    assert result.text == "half done" and (last.stop_reason, last.content) == ("aborted", [])


def test_the_final_text_when_only_earlier_text_was_streamed(claude):
    claude.plays([{"text": "Look:", "tools": [{"name": "python"}]}, {"result": {"result": "The answer."}}])
    items = claude.turn()
    assert items[-1].text == "The answer." and items[-2] == Delta("text", "The answer.", 0)


def test_large_and_strange_text_goes_both_ways(claude):
    text = "é\u2028\u0000\ud800 🧬" * 100_000
    claude.plays([{"tools": [{"name": "python"}]}, {"write": text}, {"result": {}}])
    claude.result = lambda call: ToolResult.of(text)
    items = whole(claude.turn(text, system=text))
    assert items[-1].text == text and items[1].text == text
    sent = text.replace("\ud800", "?")
    assert told(claude)[0][0]["text"] == sent and claude.log("system") == [sent]


def test_lines_that_are_no_messages_are_skipped(claude):
    noise = ["[1]", "3", '"x"', "null", "", "[" * 200_000, '{"type":', '{"type": "new"}', '{"type": "system"}']
    claude.plays([*({"raw": line} for line in noise), {"write": "ok"}, {"result": {}}])
    assert claude.turn()[-1].text == "ok"


def test_a_cancel_before_the_start(claude):
    claude.plays([{"write": "no"}, {"result": {}}])
    cancel = threading.Event()
    cancel.set()
    assert claude.turn(cancel=cancel)[-1].stop_reason == "aborted" and claude.gone()


def test_images_and_a_schema_are_sent(claude):
    claude.plays([{"write": "{}"}, {"result": {}}])
    claude.turn(Message("user", [Text("  "), Image(b"png"), Text("What is it?")]), schema={"type": "object"})
    [content] = told(claude)
    assert content[0]["source"] == {
        "type": "base64",
        "media_type": "image/png",
        "data": base64.b64encode(b"png").decode(),
    }
    assert content[1]["text"] == "What is it?"
    assert content[2]["text"].endswith('JSON Schema, with no other text and no code fence: {"type":"object"}')


def test_a_model_that_does_not_exist(claude):
    said = "There's an issue with the selected model (x). Run --model to pick a different model."
    claude.plays([{"result": {"is_error": True, "result": said, "api_error_status": 404}}])
    error = claude.turn()[-1].error
    assert "does not offer the model" in error and 'pyptr.models("claude-code")' in error and "--model" not in error


def test_the_cli_holds_the_answer_to_the_schema(claude):
    """CLI 2.1.337 gives the answer in a tool of its own and in the result. One that missed the schema is asked again."""
    schema = {"type": "object", "properties": {"answer": {"type": "number"}}}
    answers = [
        {"tools": [{"name": "StructuredOutput", "id": id, "args": args, "own": True, "refused": refused}]}
        for id, args, refused in (("t1", {"answer": {"answer": 1}}, True), ("t2", {"answer": 0.99}, False))
    ]
    end = {"stop_reason": "tool_use", "structured_output": {"answer": 0.99}}
    claude.plays([*answers, {"result": end}])
    [message] = whole(claude.turn(schema=schema, tools=[], session_id=""))
    assert (message.text, message.stop_reason, message.tool_calls) == ('{"answer": 0.99}', "stop", [])
    assert message.usage.output == 9  # of both attempts
    [argv] = claude.log("argv")
    assert json.loads(option(argv, "--json-schema")) == schema and "--no-session-persistence" in argv


@pytest.mark.filterwarnings("ignore:claude-code/x states:UserWarning", "ignore:The claude-code route:UserWarning")
def test_the_question_of_a_decision_is_not_on_the_command_line(claude, monkeypatch):
    """Other users of the computer can read a command line."""
    monkeypatch.setattr(_config, "consent", lambda name: True)
    claude.plays([{"result": {"structured_output": {"answers": {"answer": {"sepsis": 0.9, "none": 0.1}}}}}])
    choices = {"sepsis": "as the ward defines it", "none": None}
    answer = pyptr.peter("Has Ann Lee sepsis?", "text", choices=choices, model="emulate:claude-code/x")
    assert answer == "sepsis"
    [argv], [content] = claude.log("argv"), told(claude)
    assert "Ann Lee" not in str(argv) and "ward" not in str(argv)
    assert "Ann Lee" in str(content) and "ward" in str(content)
    options = json.loads(option(argv, "--json-schema"))["properties"]["answers"]["properties"]["answer"]
    assert options["properties"] == {"sepsis": {"type": "number"}, "none": {"type": "number"}}


def test_a_property_named_description_stays_in_the_schema(claude):
    text = {"type": "string", "description": "private"}
    names = {"description": text, "properties": text, "list": {"anyOf": [text, {"$ref": "#/$defs/description"}]}}
    part = {"type": "object", "description": "private", "properties": names, "required": ["description"]}
    claude.plays([{"write": "{}"}, {"result": {}}])
    claude.turn(schema=part | {"$defs": {"description": part}})
    [argv] = claude.log("argv")
    bare = {"type": "string"}
    names = {"description": bare, "properties": bare, "list": {"anyOf": [bare, {"$ref": "#/$defs/description"}]}}
    part = {"type": "object", "properties": names, "required": ["description"]}
    assert json.loads(option(argv, "--json-schema")) == part | {"$defs": {"description": part}}


def test_a_result_without_a_stream(claude):
    claude.plays([{"raw": "not json"}, {"result": {"result": "All in one", "usage": None, "total_cost_usd": None}}])
    delta, message = claude.turn()
    assert delta == Delta("text", "All in one", 0) and message.text == "All in one"
    usage = message.usage
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write, usage.cost) == (None,) * 5


# ---------------------------------------------------------------- continuity


def test_the_next_turn_resumes_and_costs_only_what_it_added(claude):
    claude.plays(
        [{"write": "one"}, {"result": {"total_cost_usd": 0.10}}],
        [{"write": "two"}, {"result": {"total_cost_usd": 0.25}}],
        [{"write": "three"}, {"result": {"total_cost_usd": 0.05}}],
    )
    costs = [claude.turn(prompt)[-1].usage.cost for prompt in ("first", "second", "third")]
    assert costs == pytest.approx([0.10, 0.15, 0.05])
    assert [option(argv, "--resume") for argv in claude.log("argv")] == [
        None,
        *["11111111-1111-4111-8111-111111111111"] * 2,
    ]
    assert told(claude) == [[{"type": "text", "text": text}] for text in ("first", "second", "third")]


def test_a_prompt_after_a_stop_is_apart_from_the_results(claude):
    """Next to each other, the model took the prompt for a part of the tool's output and refused to follow it."""
    claude.plays([{"write": "ok"}, {"result": {}}])
    claude.messages = [
        Message("user", [Text("wait")]),
        Message("assistant", [ToolCall("c1", "python", {})], provider="claude-code", model="m"),
        Message("tool", [Text("[Interrupted after 3 s.]")], tool_call_id="c1", tool_name="python", is_error=True),
    ]
    claude.turn("ask me")
    history, prompt = [part["text"] for part in told(claude)[0]]
    assert history.endswith("Tool result (python): [Interrupted after 3 s.]\n</conversation_history>")
    assert prompt == "ask me"


def test_results_without_a_prompt_stay_together(claude):
    """As when the request is sent again after the connection broke."""
    claude.plays([{"write": "ok"}, {"result": {}}])
    claude.messages = [
        Message("user", [Text("go")]),
        Message("assistant", [ToolCall("c1", "python", {}), ToolCall("c2", "python", {})], "claude-code", "m"),
        Message("tool", [Text("1")], tool_call_id="c1", tool_name="python"),
    ]
    claude.turn(Message("tool", [Text("2")], tool_call_id="c2", tool_name="python"))
    history, *results = [part["text"] for part in told(claude)[0]]
    assert "Tool result" not in history and results == ["Tool result (python): 1", "Tool result (python): 2"]


def test_what_another_model_did_is_told_once(claude):
    claude.plays(*[[{"write": text}, {"result": {}}] for text in ("one", "two", "three")])
    claude.messages = [
        Message("user", [Text("load it")]),
        Message("assistant", [Text("Loading."), ToolCall("c1", "python", {})], provider="openai", model="gpt"),
        Message("tool", [Text("x" * 3000)], tool_call_id="c1", tool_name="python"),
        Message("assistant", [Text("Loaded.")], provider="openai", model="gpt"),
    ]
    claude.turn("plot it")
    claude.messages += [
        Message("user", [Text("why?")]),
        Message("assistant", [Text("Because.")], provider="openai", model="gpt"),
    ]
    claude.turn("again")
    claude.turn("more")
    first, second, third = told(claude)
    history = first[0]["text"]
    assert history.startswith("<conversation_history>\nThe conversation so far (")
    assert "User: load it\n\nAssistant: Loading.\n[called tool python]\n\nTool result (python): " in history
    assert "x" * 2000 + " [...]\n\nAssistant: Loaded.\n</conversation_history>" in history
    assert first[1]["text"] == "plot it"
    assert "User: why?\n\nAssistant: Because.\n<" in second[0]["text"] and "load it" not in second[0]["text"]
    assert [part["text"] for part in third] == ["more"]


def test_an_undone_turn_is_forgotten(claude):
    claude.plays(*[[{"write": text}, {"result": {}}] for text in ("one", "two", "three")])
    claude.turn("keep")
    claude.turn("undo me")
    claude.messages = claude.messages[:2]
    claude.turn("go on")
    assert "--resume" not in claude.log("argv")[2]
    text = told(claude)[2][0]["text"]
    assert "User: keep\n\nAssistant: one" in text and "undo me" not in text


def test_a_conversation_with_a_value_that_became_known_is_told_again(claude):
    """The CLI may hold it, and only the messages of the session lose it."""
    claude.plays(*[[{"write": text}, {"result": {}}] for text in ("one", "two", "three")])
    claude.turn("first")
    _redact.register_secret("LATE_TOKEN", "zebra-quartz-late-77410")
    claude.turn("second")
    claude.turn("third")
    assert ["--resume" in argv for argv in claude.log("argv")] == [False, False, True]


def test_a_conversation_the_cli_lost_is_told_again(claude):
    lost = "No conversation found with session ID: 11111111"
    claude.plays(
        [{"write": "one"}, {"result": {}}],
        [{"exit": 1, "stderr": lost}],
        [{"write": "two"}, {"result": {}}],
        [{"result": {"is_error": True, "subtype": "error_during_execution", "errors": [lost]}}],
        [{"write": "three"}, {"result": {}}],
    )
    assert [whole(claude.turn(prompt))[-1].text for prompt in ("first", "second", "third")] == ["one", "two", "three"]
    assert ["--resume" in argv for argv in claude.log("argv")] == [False, True, False, True, False]
    assert "User: first\n\nAssistant: one" in told(claude)[1][0]["text"]


def test_sessions_do_not_share_a_conversation(claude):
    claude.plays([{"write": "one"}, {"result": {}}], [{"write": "two"}, {"result": {}}])
    claude.turn("first")
    claude.turn("second", session_id="s2")
    assert "--resume" not in claude.log("argv")[1]


def test_an_empty_tool_result_is_no_blank_block(claude):
    claude.plays([{"write": "ok"}, {"result": {}}])
    claude.messages = [Message("assistant", [ToolCall("c", "python")], provider="openai", model="gpt")]
    claude.turn(Message("tool", [Text("")], tool_call_id="c", tool_name="python"))
    history, *rest = told(claude)[0]
    assert "[called tool python]" in history["text"] and rest == []


def test_an_earlier_image_is_named_and_what_an_agent_of_the_cli_says_is_not_shown(claude):
    delta = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "inner"}}
    claude.plays([{"say": {"type": "stream_event", "event": delta, "parent_tool_use_id": "t"}}, {"write": "ok"}, {"result": {}}])  # fmt: skip
    claude.messages = [
        Message("user", [Image(b"png")]),
        Message("assistant", [Text("A cat.")], provider="openai", model="gpt"),
    ]
    assert claude.turn("sure?")[-1].text == "ok"
    assert "User: [image omitted]\n\nAssistant: A cat." in told(claude)[0][0]["text"]


# ---------------------------------------------------------------- the end of a turn that fails


@pytest.mark.parametrize("hang", ["polite", "deaf"])
def test_cancel_interrupts_and_kills(claude, hang):
    claude.plays([{"tools": [{"name": "python"}]}, {"hang": hang}], [{"write": "back"}, {"result": {}}])
    cancel = threading.Event()
    claude.result = lambda call: (threading.Timer(0.3, cancel.set).start(), ToolResult.of("ok"))[1]
    last = claude.turn(cancel=cancel)[-1]
    assert (last.stop_reason, last.error) == ("aborted", "The request was cancelled.")
    if hang == "polite":
        assert claude.log("heard")[-1]["request"] == {"subtype": "interrupt"}
    assert claude.gone()
    claude.turn("again")
    assert "--resume" not in claude.log("argv")[1]


def test_ctrl_c_in_a_tool_leaves_no_process(claude):
    claude.plays([{"tools": [{"name": "python"}]}, {"write": "no"}])

    def stop(call):
        raise KeyboardInterrupt

    claude.result = stop
    with pytest.raises(KeyboardInterrupt):
        claude.turn()
    assert claude.gone()


def test_a_stream_nobody_reads_on_leaves_no_process(claude):
    claude.plays([{"write": "Hello"}, {"hang": "polite"}])
    stream = claude.route.stream(claude.request())
    assert next(stream).text == "He"
    stream.close()
    assert claude.gone()


def test_no_process_outlives_python(claude):
    claude.plays([{"write": "Hello"}, {"hang": "deaf"}])
    code = f"""if True:
        import sys
        from pyptr import _config, _providers
        from pyptr._types import Message, Request, Text
        _config.config(cli_path={_config.get("cli_path")!r})
        route, model, _ = _providers.resolve("claude-code")
        stream = route.stream(Request(model, "", [Message("user", [Text("hi")])], options={{"notice": print}}))
        next(stream)
        import os
        kept = [stream]
        kept.append(kept)  # not freed before the end
        """
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert (done.returncode, done.stderr) == (0, "")
    assert claude.log("pid") and claude.gone()


def test_the_route_is_not_gated_but_its_tools_are(claude):
    guard = _gate.Guard("manual", Path.cwd(), _gate.Rules(()), None)
    claude.plays([{"tools": [{"name": "python"}]}, {"write": "ok"}, {"result": {}}])

    def write(call):
        with pytest.raises(BaseException) as refused:
            Path("made-by-agent").write_text("x")
        return ToolResult.of(type(refused.value).__name__)

    claude.result = write
    with _lane.agent_code(), _gate.armed(guard):
        items = whole(claude.turn())
    assert [m.text for m in items] == ["", "Denied", "ok"]
    assert not Path("made-by-agent").exists() and len(guard.notes) == 1


def test_the_time_limit(claude, monkeypatch):
    claude.plays([{"write": "partial"}, {"hang": "polite"}])
    monkeypatch.setattr(_cli, "TURN_SECONDS", 3.0)
    last = claude.turn()[-1]
    assert last.stop_reason == "error" and "out of budget: it ran past the limit of 3 s" in last.error
    assert claude.gone()


def test_time_in_tools_does_not_count(claude, monkeypatch):
    claude.plays([{"write": "ok"}, {"result": {}}])
    turn = _cli.Turn(claude.route.cli, claude.request(), None)
    before = turn.deadline
    claude.result = lambda call: (time.sleep(0.05), ToolResult.of("ok"))[1]
    turn.tool(ToolCall("c", "python"))
    assert turn.deadline >= before + 0.05


def test_a_cli_that_dies(claude):
    claude.plays([{"write": "half"}, {"exit": 3, "stderr": "something broke"}])
    last = claude.turn()[-1]
    assert last.stop_reason == "error" and last.text == "half"
    assert "exit code 3" in last.error and "something broke" in last.error and "update Claude Code" in last.error


def test_output_that_makes_no_sense(claude):
    claude.plays([{"say": {"type": "stream_event"}}, {"hang": "polite"}])
    assert "not usable" in claude.turn()[-1].error
    assert claude.gone()


def test_a_missing_cli(claude, monkeypatch, tmp_path):
    _config.config(cli_path={"claude": str(tmp_path / "none")})
    with pytest.raises(SetupError, match=r"does not exist: .*none\.\nInstall it .*claude\.ai/install"):
        claude.turn()
    monkeypatch.setattr(_config, "get", lambda key: {} if key == "cli_path" else 50)
    monkeypatch.setattr(_cli.shutil, "which", lambda name, path=None: None)
    with pytest.raises(SetupError, match="Claude Code is not installed"):
        claude.route.models()


def test_a_cli_that_cannot_start(claude, tmp_path):
    broken = tmp_path / "claude"
    broken.write_text("")
    broken.chmod(0o755)
    _config.config(cli_path={"claude": str(broken)})
    with pytest.raises(SetupError, match="cannot be started"):
        claude.turn()


@pytest.mark.parametrize(
    "result", [{"result": "Not logged in · Please run /login"}, {"result": "Bad token", "api_error_status": 401}]
)
def test_not_signed_in(claude, result):
    claude.plays([{"result": {"is_error": True, **result}}])
    with pytest.raises(SetupError, match=r"not signed in(.|\n)*Run this in a terminal: claude auth login"):
        claude.turn()


def test_an_api_key_stops_the_turn(claude):
    claude.plays([{"hang": "polite"}], init={"apiKeySource": "ANTHROPIC_API_KEY"})
    with pytest.raises(SetupError, match="apiKeySource ANTHROPIC_API_KEY: this turn would be billed"):
        claude.turn()
    assert claude.gone()


def test_a_plan_limit(claude):
    rejected = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1790870400}}
    allowed = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": "?"}}
    limit = {"is_error": True, "api_error_status": 429, "result": "You've hit your weekly limit · resets Mon 12:00am"}
    claude.plays([{"say": rejected}, {"result": limit}], [{"say": allowed}, {"result": limit}])
    first, second = claude.turn()[-1].error, claude.turn()[-1].error
    assert "reached a usage limit of your plan: You've hit your weekly limit" in first
    assert "It resets at 2026-" in first and "It resets at" not in second
    claude.plays(*[[]] * 2, [{"say": {**rejected, "rate_limit_info": {"status": "rejected"}}}, {"result": limit}])
    assert "It resets at an unknown time." in claude.turn()[-1].error


def test_paid_credits_are_announced_once_in_a_turn(claude):
    from pyptr._providers._cli import LIMIT

    credits = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "isUsingOverage": True}}
    claude.plays(*[[{"say": credits}, {"say": credits}, {"result": {"result": "Done."}}]] * 2)
    assert claude.turn()[-1].text == claude.turn()[-1].text == "Done."
    said = [text for text in claude.notices if "paid usage credits" in text]
    assert len(said) == 2
    assert LIMIT.search(said[0])  # coaching stops there
    none = {"type": "rate_limit_event", "rate_limit_info": {"errorCode": "credits_required"}}
    claude.plays(*[[]] * 2, [{"say": none}, {"result": {"is_error": True, "result": "No credits."}}])
    assert "reached a usage limit of your plan: No credits." in claude.turn()[-1].error


def test_another_failure_keeps_its_usage(claude):
    claude.plays([{"result": {"subtype": "error_during_execution", "is_error": True, "errors": ["overloaded"]}}])
    last = claude.turn()[-1]
    assert last.error == "Claude Code reported an error: overloaded" and last.usage.cost == 0.1


@pytest.mark.parametrize("said", ["", "I can't help with that."])
def test_a_model_that_declines_is_no_error_of_the_cli(claude, said):
    claude.plays([{"result": {"is_error": True, "stop_reason": "refusal", "result": said}}])
    last = claude.turn()[-1]
    assert (last.stop_reason, last.error, last.text) == ("refusal", "The model declined to answer.", said)


def test_an_error_without_a_reason_is_not_called_success(claude):
    claude.plays([{"result": {"is_error": True}}])
    assert claude.turn()[-1].error == "Claude Code reported an error: no reason given"


def test_a_turn_the_cli_broke_off_itself(claude):
    aborted = {"subtype": "error_during_execution", "is_error": True, "terminal_reason": "aborted_streaming"}
    claude.plays([{"write": "half"}, {"result": aborted}])
    last = claude.turn()[-1]
    assert (last.error, last.text) == ("Claude Code's turn was interrupted.", "half")


# ---------------------------------------------------------------- the environment, finding the CLI, models


def test_the_environment(claude, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "FOO_TOKEN"):
        monkeypatch.setenv(name, "value-of-" + name)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/somewhere")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-abcdefghijklmnop")
    claude.plays([{"write": "ok"}, {"result": {}}], [{"write": "ok"}, {"result": {}}])
    claude.turn()
    claude.turn()
    env = claude.log("env")[0]
    assert not {"ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "FOO_TOKEN"} & set(
        env
    )
    assert env["CLAUDE_CONFIG_DIR"] == "/somewhere" and env["CLAUDE_CODE_OAUTH_TOKEN"].startswith("sk-ant-oat")
    assert env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"
    assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"  # the model waits for the result of a long call
    assert env["PATH"].startswith(os.environ["PATH"]) and str(Path.home() / ".local/bin") in env["PATH"]
    route, removed = claude.notices
    assert route.startswith("The claude-code route is experimental: pyptr drives your own claude CLI")
    assert "ANTHROPIC_API_KEY" in removed and "ANTHROPIC_BASE_URL" in removed and "value-of" not in removed
    assert "CLAUDECODE" not in removed


def test_the_persons_certificates_reach_the_cli(monkeypatch):
    names = [f"CLAUDE_CODE_{name}" for name in ("CLIENT_CERT", "CLIENT_KEY", "CLIENT_KEY_PASSPHRASE", "CERT_STORE")]
    for name in names:
        monkeypatch.setenv(name, "value-of-" + name)
    env = CLAUDE.environment()
    assert [env.get(name) for name in names] == ["value-of-" + name for name in names]


def test_notices_without_a_front_end(claude):
    claude.plays([{"write": "ok"}, {"result": {}}])
    with pytest.warns(UserWarning, match="experimental") as said:
        claude.turn(options={"notice": None})
    assert said[0].filename == __file__


def test_the_cli_is_found_outside_path(monkeypatch):
    folder = Path.home() / ".local" / "bin"
    folder.mkdir(parents=True)
    monkeypatch.setenv("PATH", "/nowhere")
    which = shutil.which

    def at_home(name, path):  # a CLI installed on this computer must not be found
        return which(name, path=os.pathsep.join(p for p in path.split(os.pathsep) if p.startswith(str(Path.home()))))

    monkeypatch.setattr(_cli.shutil, "which", at_home)
    (folder / "claude").write_text("")
    with pytest.raises(SetupError):  # not executable
        CLAUDE.find()
    (folder / "claude").chmod(0o755)
    assert CLAUDE.find() == [str(folder / "claude")]


def test_the_persons_own_model(claude, monkeypatch):
    claude.plays(*[[{"write": "ok"}, {"result": {}}]] * 3)
    folder = Path.home() / ".claude"
    folder.mkdir()
    (folder / "settings.json").write_text('{"model": "opus[1m]"}')
    claude.turn()
    claude.turn(model=ModelInfo("claude-code", "claude-new-9"))
    monkeypatch.setenv("ANTHROPIC_MODEL", "theirs")
    claude.turn()
    assert [option(argv, "--model") for argv in claude.log("argv")] == ["opus[1m]", "claude-new-9", None]


def test_models(claude):
    rows = [
        {"value": "default", "resolvedModel": "large-3", "displayName": "Default"},
        {"value": "large", "resolvedModel": "large-3", "displayName": "Large 3", "supportsEffort": True},
        {"value": "small", "displayName": "Small"},
    ]
    claude.plays(
        models={"initialize": {"models": rows, "account": {}}, "get_settings": {"applied": {"model": "small"}}}
    )
    found = claude.route.models()
    assert [(m.ref, m.name, m.thinking) for m in found] == [
        ("claude-code/default", "Default (small)", True),
        ("claude-code/large-3", "Large 3", True),
        ("claude-code/small", "Small", False),
    ]
    assert claude.route.models() == found and len(claude.log("argv")) == 1
    assert "--no-session-persistence" in claude.log("argv")[0] and claude.gone()


def test_models_that_cannot_be_listed(claude):
    claude.plays()
    with pytest.raises(ProviderError, match=r"^Claude Code did not list its models\.$"):
        claude.route.models()


def test_importing_the_routes_is_light():
    heavy = ["httpx2", "rich", "prompt_toolkit", "yaml", "asyncio", "numpy", "pandas", "http.server"]
    code = "import sys, pyptr._providers.claude_code, pyptr._providers.codex;"
    code += f"print([m for m in {heavy} if m in sys.modules])"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.stdout.strip() == "[]", done.stderr


def test_sessions_side_by_side(claude):
    claude.plays(*[[{"tools": [{"name": "python"}]}, {"write": "ok"}, {"result": {}}]] * 3)
    done = {}

    def work(name):
        options = {"call_tool": lambda call: ToolResult.of(name), "notice": print}
        messages = [Message("user", [Text(name)])]
        request = Request(claude.model, name, messages, tools=[PYTHON], session_id=name, options=options)
        done[name] = whole(list(claude.route.stream(request)))

    threads = [threading.Thread(target=work, args=(name,)) for name in "abc"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert {name: [m.text for m in items] for name, items in done.items()} == {n: ["", n, "ok"] for n in "abc"}
    assert sorted(claude.log("system")) == ["a", "b", "c"] and claude.gone()
