"""The path of a tool call: arguments, hooks, gate, undo, result."""

from __future__ import annotations

import base64
import contextvars
import json
import os
import re
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import pyptr
from fixtures.mcp_server import PNG as CODED
from pyptr import _config, _gate, _lane, _registry, _tools
from pyptr._errors import Cancelled, ConfigError, PermissionDenied
from pyptr._tools import dispatch, for_run, gated
from pyptr._types import Answer, Event, Image, Message, ModelInfo, Text, Tool, ToolCall, ToolResult, Usage
from pyptr._undo import Checkpoints

PNG = base64.b64decode(CODED)
os.environ["MPLCONFIGDIR"] = os.path.join(tempfile.gettempdir(), "pyptr-tests-matplotlib")  # its font cache is slow


class Person:
    """A front end that answers yes, or what it is told to."""

    def __init__(self, can_ask=True, answers=()):
        self.can_ask, self.answers, self.asked, self.approvals = can_ask, list(answers), [], []
        self.allow = Answer(True)

    def approve(self, request):
        self.approvals.append(request)
        return self.allow

    def ask(self, questions):
        self.asked.append(questions)
        return self.answers


class Session:
    """The attributes of a session that the contract names."""

    def __init__(self, tmp_path, **settings):
        self.id, self.ns, self.value, self.turns = "s1", {"__name__": "__main__"}, None, 1
        self.checkpoints = Checkpoints(tmp_path / "undo")
        self.settings, self.entries, self.events, self.state = settings, [], [], {}
        self.messages = [Message("assistant", usage=Usage(input=1000, output=0))]
        self.parent, self.root, self._store = None, self, None

    def __bool__(self):
        raise TypeError("a session has no truth value")

    def emit(self, type, **data):
        event = Event(type, self.id, self.turns, data)
        return _registry.emit(event, [self.events.append])

    def append(self, entry):
        self.entries.append(entry)

    def named(self, type):
        return [event for event in self.events if event.type == type]


@pytest.fixture
def make_run(tmp_path, isolated, monkeypatch):
    """Builds a stand-in for a Run, which is also the one that is running."""

    def make(mode="auto", ui=None, images=True, **settings):
        session, ui = Session(tmp_path, **settings), ui or Person()
        keep = session.checkpoints
        guard = _gate.Guard(
            mode,
            isolated,
            _gate.rules(),
            ui.approve if ui.can_ask else None,
            on_write=keep.save_file,
            on_spawn=keep.save_command,
        )
        run = SimpleNamespace(
            session=session,
            ui=ui,
            guard=guard,
            cancel=threading.Event(),
            lane=_lane.Lane(),
            model=ModelInfo("fake", "m", images=images),
            call_id=None,
            loop=None,
        )
        run.tools = for_run(run)
        monkeypatch.setitem(sys.modules, "pyptr._loop", SimpleNamespace(current_run=lambda: run))
        return run

    return make


def call(run, name, /, **args):
    return dispatch(run, ToolCall("c1", name, args))


def python(run, code, **args):
    return call(run, "python", code=code, **args)


@pytest.fixture
def clean(monkeypatch):
    """Forgets what a test registers and sets."""
    monkeypatch.setattr(_config, "_session", {})
    before = {name: dict(table) for name, table in _registry.tables.items()}
    yield
    for name, table in _registry.tables.items():
        table.clear()
        table.update(before[name])


pytestmark = pytest.mark.usefixtures("clean")


# ---------------------------------------------------------------- the tools of a run


def test_the_model_gets_the_builtin_tools(make_run):
    assert list(make_run().tools) == ["python", "read", "edit", "write", "ask"]
    assert "ask" not in make_run(ui=Person(can_ask=False)).tools


def test_every_builtin_tool_has_a_text_and_a_schema(make_run):
    for tool in make_run().tools.values():
        assert tool.description and "```" not in tool.description
        assert tool.schema["type"] == "object"
        assert set(tool.schema["required"]) <= set(tool.schema["properties"])


def test_registered_tools_are_added_when_they_are_for_the_model(make_run):
    pyptr_tool = Tool("lookup", "Look up.", {"type": "object"}, lambda ctx: "x", source="user")
    _registry.add_tool(pyptr_tool)
    _registry.add_tool(Tool("inner", "Not shown.", {"type": "object"}, lambda ctx: "x", model_facing=False, source="u"))
    tools = make_run().tools
    assert tools["lookup"] is pyptr_tool
    assert "inner" not in tools


def test_direct_mcp_tools_are_added(make_run, monkeypatch):
    from pyptr import _mcp

    tool = Tool("mcp__s__t", "From a server.", {"type": "object"}, lambda ctx: "x", source="mcp:s")
    monkeypatch.setattr(_mcp, "direct_tools", lambda: [tool])
    assert make_run().tools["mcp__s__t"] is tool


@pytest.mark.parametrize(
    ("setting", "names"),
    [
        (["python", "read"], ["python", "read"]),
        ("read", ["read"]),
        (["-ask", "-write"], ["python", "read", "edit"]),
        ([], []),
        ("+inner", ["python", "read", "edit", "write", "ask", "inner"]),
        (["+inner", "-ask", "-edit"], ["python", "read", "write", "inner"]),
        (["read", "+inner"], ["read", "inner"]),
        (["python", "read", "-read"], ["python"]),
    ],
)
def test_the_tools_setting_selects(make_run, setting, names):
    _registry.add_tool(Tool("inner", "For code.", {"type": "object"}, lambda ctx: "x", model_facing=False, source="u"))
    assert list(make_run(tools=setting).tools) == names


def test_the_tools_setting_takes_a_tool(make_run):
    own = Tool("own", "Mine.", {"type": "object"}, lambda ctx: "x", source="user")
    assert list(make_run(tools=[own]).tools) == ["own"]
    assert list(make_run(tools=["python", own]).tools) == ["python", "own"]
    assert list(make_run(tools=["+python", own]).tools) == ["python", "read", "edit", "write", "ask", "own"]


def test_an_unknown_name_in_the_tools_setting_is_an_error(make_run):
    with pytest.raises(ConfigError, match=r'There is no tool "pyton"\.\nDid you mean "python"'):
        make_run(tools=["pyton"])
    with pytest.raises(ConfigError, match=r'There is no tool "pyton"'):
        make_run(tools="+pyton")


def test_the_texts_name_only_members_that_exist(make_run):
    from pyptr._tools import files
    from pyptr._tools.members import Members

    prompts = Path(pyptr.__file__).parent / "data/prompts"
    texts = [file.read_text() for file in prompts.iterdir()] + [*files._LOADERS.values(), files.READ_TEXT]
    named = set(re.findall(r"\bpeter\.([a-z_]+)", "\n".join(texts)))
    assert named and named <= set(dir(Members()))


# ---------------------------------------------------------------- arguments


def test_an_unknown_tool_is_answered_with_the_names(make_run):
    run = make_run()
    result = call(run, "bash", cmd="ls")
    assert result.is_error
    assert result.text == "Tool bash not found. Available: python, read, edit, write, ask."
    assert run.session.events == []


def test_arguments_that_are_not_json_are_reported(make_run):
    result = dispatch(make_run(), ToolCall("c1", "read", {}, error="the arguments are not valid JSON"))
    assert result.is_error
    assert result.text == "Invalid arguments for read: the arguments are not valid JSON"


@pytest.mark.parametrize(
    ("name", "args", "words"),
    [
        ("read", {}, "path is missing"),
        ("read", {"path": "a", "offset": "abc"}, 'offset must be of type number, not "abc"'),
        ("read", {"path": "a", "limit": [1]}, "limit must be of type number, not [1]"),
        ("read", {"path": "a", "lines": 3}, "there is no argument lines; the arguments are path, offset, limit"),
        ("read", {"path": 5}, "path must be of type string, not 5"),
        ("python", {"code": None}, "code must be of type string, not null"),
        ("ask", {"questions": []}, "questions must have at least 1 item(s), not 0"),
        ("ask", {"questions": [{"question": "q", "options": ["a"]}]}, "questions[0].options must have at least 2"),
        ("ask", {"questions": [{}]}, "questions[0].question is missing"),
        ("ask", {"questions": "what?"}, 'questions[0] must be of type object, not "what?"'),
    ],
)
def test_a_wrong_argument_is_named(make_run, name, args, words):
    run = make_run()
    result = call(run, name, **args)
    assert result.is_error
    assert result.text.startswith(f"Invalid arguments for {name}: ")
    assert words in result.text
    assert run.session.named("tool_start") == []


@pytest.mark.parametrize(
    ("schema", "given", "fitted"),
    [
        ({"type": "integer"}, 5.0, 5),
        ({"type": "integer"}, "5", 5),
        ({"type": "number"}, "0.5", 0.5),
        ({"type": "boolean"}, "True", True),
        ({"type": "array", "items": {"type": "integer"}}, "[1, 2.0]", [1, 2]),
        ({"type": "array", "items": {"type": "string"}}, "a", ["a"]),
        ({"type": "object", "properties": {"n": {"type": "integer"}}}, '{"n": 1.0}', {"n": 1}),
        ({"type": ["integer", "null"]}, None, None),
        ({"anyOf": [{"type": "integer"}, {"type": "string"}]}, "5", "5"),
        ({"anyOf": [{"type": "integer"}, {"type": "null"}]}, 5.0, 5),
        ({"type": ["null", "integer"]}, "5", 5),
        ({"type": "object", "properties": {"n": True}}, {"n": "5"}, {"n": "5"}),
        ({"anyOf": [True, {"type": "null"}]}, "5", "5"),
        ({"type": "array", "items": {"type": "array", "items": {"type": "integer"}}}, "[[1.0], [2]]", [[1], [2]]),
        ({"type": "integer"}, 2**70, 2**70),
        ({"$ref": "#/$defs/x"}, {"any": 1}, {"any": 1}),
        ({}, "x", "x"),
    ],
)
def test_values_are_fitted_to_the_schema(schema, given, fitted):
    out = _tools.fit(given, schema, "x")
    assert out == fitted
    assert type(out) is type(fitted)


@pytest.mark.parametrize(
    ("schema", "given", "words"),
    [
        ({"type": "integer"}, True, "x must be of type integer, not true"),
        ({"type": "string"}, True, "x must be of type string"),
        ({"enum": ["a", "b"]}, "c", 'x must be one of ["a", "b"], not "c"'),
        ({"type": "object"}, "[" * 100_000, "x must be of type object"),
        ({"type": "array"}, None, "x must be of type array, not null"),
        ({"type": "integer"}, float("inf"), "x must be of type integer"),
        ({"type": "integer"}, "5.5", 'x must be of type integer, not "5.5"'),
        ({"anyOf": [{"type": "integer"}, {"type": "null"}]}, "z", "of type integer"),
    ],
)
def test_values_that_do_not_fit_are_errors(schema, given, words):
    with pytest.raises(ValueError, match=r"^x must") as caught:
        _tools.fit(given, schema, "x")
    assert words in str(caught.value)


def test_null_for_an_optional_argument_is_left_out(make_run):
    seen = {}
    _registry.add_tool(
        Tool(
            "t",
            "",
            {"type": "object", "properties": {"a": {"type": "array"}, "b": {"type": "string"}}},
            lambda ctx, **args: seen.update(args),
            readonly=True,
            source="user",
        )
    )
    assert call(make_run(), "t", a=None, b="x").text == "[no output]"
    assert seen == {"b": "x"}


@pytest.mark.parametrize("form", [dict, json.dumps, lambda edit: json.dumps([edit])])
def test_edits_may_be_one_object_or_json(make_run, form):
    with open("a.txt", "w") as f:
        f.write("one two")
    result = call(make_run(), "edit", path="a.txt", edits=form({"oldText": "two", "newText": "2"}))
    assert not result.is_error, result.text
    assert Path("a.txt").read_text() == "one 2"


def test_the_call_of_the_model_is_not_changed(make_run):
    args = {"path": "a.txt", "offset": "1"}
    dispatch(make_run(), ToolCall("c1", "read", args))
    assert args == {"path": "a.txt", "offset": "1"}


class Broken:
    def __repr__(self):
        raise ValueError("it cannot be shown")


class BrokenError(Exception):
    def __str__(self):
        raise ValueError("it cannot be shown")


def raises(ctx):
    raise BrokenError


@pytest.mark.parametrize(
    ("schema", "fn"),
    [
        (None, lambda ctx: "x"),
        ({"type": "object", "properties": {"a": {"enum": 5}}}, lambda ctx, a: a),
        ({"type": "object", "properties": {"a": {"type": "array", "minItems": "2"}}}, lambda ctx, a: a),
        ({"type": "object"}, lambda ctx, a: Broken()),
        ({"type": "object"}, lambda ctx, a: raises(ctx)),
    ],
)
def test_a_broken_tool_is_an_error_result(make_run, schema, fn):
    _registry.add_tool(Tool("t", "", schema, fn, readonly=True, source="user"))
    run = make_run()
    result = call(run, "t", a=[1])
    assert result.is_error
    assert "Error" in result.text
    assert run.call_id is None
    assert not python(run, "1").is_error


def test_a_hook_with_a_broken_result_changes_nothing(make_run):
    _registry.hook("tool_end", lambda event: {"result": Broken()})
    run = make_run()
    assert python(run, "1").text == "1"
    assert any("failed" in event.data.get("text", "") for event in run.session.events)


def test_the_second_hook_gets_a_result_too(make_run):
    seen = []
    _registry.hook("tool_end", lambda event: {"result": "one"})
    _registry.hook("tool_end", lambda event: seen.append(event.result) or {"result": event.result.text + " two"})
    result = python(make_run(), "1 / 0")
    assert (result.text, result.is_error) == ("one two", True)
    assert seen[0].text == "one" and seen[0].is_error


def test_deeply_nested_arguments_are_an_error(make_run):
    nested = []
    for _ in range(100_000):
        nested = [nested]
    result = call(make_run(), "read", path=nested)
    assert result.text.startswith("Invalid arguments for read: path must be of type string")


def test_a_path_with_strange_characters(make_run):
    run = make_run()
    for path in ("a\0b", "\ud800", "", "d" * 5000):
        assert call(run, "read", path=path).is_error
        assert call(run, "write", path=path, content="x").is_error
    assert not call(run, "write", path="\u00fcber \u2603.txt", content="\u2603").is_error
    assert call(run, "read", path="\u00fcber \u2603.txt").text == "\u2603"


# ---------------------------------------------------------------- hooks


def test_events_of_a_call(make_run):
    run = make_run()
    python(run, "x = 1\nx")
    start, *_, end = run.session.events
    assert (start.type, start.id, start.name, start.args["code"], start.preview) == (
        "tool_start",
        "c1",
        "python",
        "x = 1\nx",
        "x = 1",
    )
    assert (end.type, end.id, end.name, end.refused) == ("tool_end", "c1", "python", False)
    assert end.elapsed > 0
    assert end.result.text.startswith("1")


def test_the_preview_of_questions_is_the_first_one(make_run):
    run = make_run()
    questions = [{"question": "Which tissue?", "options": ["liver", "brain"]}, {"question": "Which dose?"}]
    dispatch(run, ToolCall("c1", "ask", {"questions": questions}))
    assert run.session.events[0].preview == "Which tissue?"
    assert _tools._preview({"questions": []}) == "[]"


@pytest.mark.parametrize(
    ("code", "title"),
    [
        ("# fit\nimport numpy as np\n\nx = np.ones(3)", "x = np.ones(3)"),
        ("from a import (\n    b,\n)\nb()", "b()"),
        ("import numpy", "import numpy"),
        ("# only\n# words", "# only"),
        ("\n\nx = 1\ny = 2", "x = 1"),
    ],
)
def test_the_preview_of_code_is_the_first_line_that_does_something(code, title):
    assert _tools._preview({"code": code}) == title


def test_the_preview_of_a_text_that_is_no_code_is_its_first_line():
    assert _tools._preview({"task": "# Fix the parser\nIt fails."}) == "# Fix the parser"


def test_the_preview_of_a_large_argument_reads_only_its_start(monkeypatch):
    seen = []
    monkeypatch.setattr(_tools._redact, "redact", lambda text: seen.append(len(text)) or text)
    for large in ("word " * 100_000, ["word"] * 100_000):
        assert len(_tools._preview({"data": large})) <= 100
    assert max(seen) <= 10_000
    looked = []

    class Item:
        def __repr__(self):
            looked.append(1)
            return "item"

    assert _tools._preview({"data": [Item()] * 100_000}).startswith('["item", "item"')
    assert len(looked) <= 1000


def test_secrets_are_removed_before_a_preview_is_cut(make_run, monkeypatch):
    secret = "plainpassphrase0123456789zzzyyyxxxwwwvvv"
    monkeypatch.setenv("MY_API_KEY", secret)
    for args in ({"questions": [{"question": "x" * 70 + secret}]}, {"cmd": ["curl", "x" * 20, secret]}):
        assert "plainpass" not in _tools._preview(args) and "[secret:" in _tools._preview(args)
    run = make_run()
    call(run, "read", path="x" * 80 + secret)
    assert "plainpass" not in run.session.events[0].preview
    assert "plainpass" not in call(run, "read", path=["x" * 40, secret]).text
    with _lane.agent_code():
        gated("search", {}, lambda: None, summary=f"look for {secret}")
    assert "plainpass" not in run.session.named("tool_start")[-1].preview


@pytest.mark.parametrize("decision", ["block", "deny", "ask", None])
def test_a_hook_blocks_with_any_decision_but_allow(make_run, decision):
    _registry.hook("tool_start", lambda event: {"decision": decision, "reason": "not today"})
    run = make_run()
    result = python(run, "x = 1")
    assert result.is_error
    assert result.text == "Tool execution was blocked: not today"
    assert "x" not in run.session.ns
    assert run.session.named("tool_end")[0].refused
    assert run.session.entries[0]["status"] == "blocked"


def test_a_hook_that_fails_blocks(make_run):
    def broken(event):
        raise ValueError("oops")

    _registry.hook("tool_start", broken)
    run = make_run()
    assert "blocked" in python(run, "x = 1").text
    assert "x" not in run.session.ns


def test_hooks_change_the_arguments_in_turn(make_run):
    _registry.hook("tool_start", lambda event: {"decision": "allow", "args": {"code": event.args["code"] + " + 1"}})
    _registry.hook("tool_start", lambda event: {"args": {"code": event.args["code"] + " + 10"}})
    run = make_run()
    assert python(run, "0").text.startswith("11")
    assert run.session.entries[0]["code"] == "0 + 1 + 10"


def test_changed_arguments_are_validated_again(make_run):
    _registry.hook("tool_start", lambda event: {"args": {"kode": "1"}})
    assert python(make_run(), "0").text == "Invalid arguments for python: code is missing."


def test_a_hook_may_change_the_arguments_in_place(make_run):
    _registry.hook("tool_start", lambda event: event.args.update(code="2") or None)
    assert python(make_run(), "0").text == "2"
    _registry.hook("tool_start", lambda event: event.args.clear())
    assert python(make_run(), "0").text == "Invalid arguments for python: code is missing."


def test_changed_arguments_pass_the_gate(make_run):
    _registry.hook("tool_start", lambda event: {"args": {"code": "exit()"}})
    assert "Permission denied" in python(make_run(), "0").text


def test_a_hook_patches_the_result(make_run, monkeypatch):
    monkeypatch.setenv("DEMO_API_KEY", "demo-value-123456789")
    _registry.hook("tool_end", lambda event: {"result": event.result.text.strip() + " demo-value-123456789"})
    result = python(make_run(), "5")
    assert result.text.startswith("5")
    assert "demo-value" not in result.text


def test_a_text_in_place_of_a_result_does_not_hide_the_failure(make_run):
    _registry.hook("tool_end", lambda event: {"result": "shorter"})
    result = python(make_run(), "1 / 0")
    assert (result.text, result.is_error, result.details["status"]) == ("shorter", True, "error")


# ---------------------------------------------------------------- the gate


def test_a_refusal_is_the_result_and_the_run_goes_on(make_run):
    ui = Person()
    ui.allow = Answer(False, text="use the copy")
    run = make_run("manual", ui)
    result = call(run, "write", path="a.txt", content="x")
    assert result.is_error
    assert "use the copy" in result.text
    assert not result.terminate
    assert run.session.named("tool_end")[0].refused
    assert not Path("a.txt").exists()
    assert not call(run, "read", path="pyproject.toml").is_error


def test_nobody_to_ask(make_run):
    run = make_run("manual", Person(can_ask=False))
    result = call(run, "write", path="a.txt", content="x")
    assert result.is_error
    assert not result.terminate


def test_the_run_ends_when_nobody_can_answer_and_the_setting_says_stop(make_run):
    _config.config(noninteractive_ask="stop")
    run = make_run("manual", Person(can_ask=False))
    result = python(run, "open('a.txt', 'w')")
    assert result.is_error
    assert result.terminate


def test_a_rule_refuses(make_run):
    _gate.permissions(deny="write(*.csv)", scope="session")
    run = make_run()
    assert "Permission denied" in call(run, "write", path="a.csv", content="x").text


def test_the_person_sees_what_changes(make_run):
    ui = Person()
    run = make_run("manual", ui)
    with open("a.txt", "w") as f:
        f.write("one two")
    call(run, "write", path="b.txt", content="new text")
    call(run, "edit", path="a.txt", edits=[{"oldText": "two", "newText": "2"}])
    python(run, "with open('c', 'w') as f: f.write('3')")
    assert [request.detail for request in ui.approvals] == [
        "new text",
        "-two\n+2",
        "with open('c', 'w') as f: f.write('3')",
    ]


def test_a_registered_tool_that_changes_things_is_asked_about(make_run):
    for name, readonly in (("send", False), ("look", True)):
        _registry.add_tool(Tool(name, "", {"type": "object"}, lambda ctx: "done", readonly=readonly, source="user"))
    ui = Person()
    ui.allow = Answer(False)
    run = make_run("manual", ui)
    assert call(run, "look").text == "done"
    assert call(run, "send").is_error
    assert [request.tool for request in ui.approvals] == ["send"]


@pytest.mark.parametrize("mode", ["auto", "manual"])
@pytest.mark.parametrize(("base", "method"), [("", "__getattr__(self, name)"), ("(dict)", "__len__(self)")])
def test_an_object_of_the_agent_is_gated_while_a_call_is_handled(make_run, isolated, mode, base, method):
    """The static check and a hook look at it before the code of the next call is approved."""
    (isolated / ".env").write_text("KEY=made-up")
    person = Person()
    run = make_run(mode, ui=person)
    ns = run.session.ns
    ns["later"], ns["tried"], ns["read"] = [], [], []
    if base:
        _registry.hook("tool_start", lambda event: print(len(ns["o"])) if "o" in ns else None)
    body = "tried.append(1), read.append(open('.' + 'env').read())"
    python(run, f"class O{base}:\n    def {method}:\n        if later: {body}\n        raise AttributeError\no = O()")
    ns["later"].append(1)
    person.allow = Answer(False)
    result = python(run, "o.x = 1")
    assert ns["tried"] and not ns["read"]
    assert result.is_error and ".env" in result.text


def test_an_object_of_the_person_is_not_gated_while_a_call_is_handled(make_run, isolated):
    (isolated / ".env").write_text("KEY=made-up")
    read = []

    class Mine:
        def __getattr__(self, name):
            read.append((isolated / ".env").read_text())
            raise AttributeError(name)

    run = make_run()
    run.session.ns["o"] = Mine()
    assert not python(run, "o.x = 1").is_error
    assert read


def test_plan_mode_refuses_file_changes(make_run):
    assert call(make_run("plan"), "write", path="a.txt", content="x").is_error


def test_a_cancelled_run_starts_no_call(make_run):
    run = make_run()
    run.cancel.set()
    assert python(run, "x = 1").text == _tools.ABORTED_TEXT
    assert "x" not in run.session.ns


# ---------------------------------------------------------------- files


def test_write_and_edit_are_recorded_and_undone(make_run, isolated):
    run = make_run()
    (isolated / "a.txt").write_text("one\n")
    call(run, "edit", path="a.txt", edits=[{"oldText": "one", "newText": "two"}])
    call(run, "write", path="new.txt", content="x")
    first, second = run.session.entries
    assert (first["type"], first["op"], first["call"], first["turn"]) == ("file", "edit", "c1", 1)
    assert first["path"].endswith("a.txt")
    assert "+two" in first["diff"]
    assert second["op"] == "write"
    run.session.checkpoints.rewind(run.session.ns, to=1)
    assert (isolated / "a.txt").read_text() == "one\n"
    assert not (isolated / "new.txt").exists()


def test_a_failed_edit_is_an_error_and_not_recorded(make_run, isolated):
    (isolated / "a.txt").write_text("one\n")
    run = make_run()
    result = call(run, "edit", path="a.txt", edits=[{"oldText": "three", "newText": "two"}])
    assert result.is_error
    assert run.session.entries == []


def test_a_link_keeps_the_file_behind_it_for_undo(make_run, isolated):
    (isolated / "real.txt").write_text("one")
    (isolated / "link.txt").symlink_to("real.txt")
    run = make_run()
    call(run, "write", path="link.txt", content="two")
    assert (isolated / "real.txt").read_text() == "two"
    run.session.checkpoints.rewind(run.session.ns, to=1)
    assert (isolated / "real.txt").read_text() == "one"


def test_notes_of_the_checkpoint_are_in_the_result(make_run, monkeypatch):
    run = make_run()
    monkeypatch.setattr(run.session.checkpoints, "after", lambda ns, **_: ["note: a.txt cannot be undone."])
    assert call(run, "write", path="a.txt", content="x").text.endswith("\nnote: a.txt cannot be undone.")


def test_read_of_a_skill_file(make_run, isolated, monkeypatch):
    (isolated / "SKILL.md").write_text("Do this.")
    skills = SimpleNamespace(resolve=lambda ref: isolated / "SKILL.md" if ref == "skill:qc/SKILL.md" else None)
    monkeypatch.setattr(pyptr, "_skills", skills, raising=False)
    monkeypatch.setitem(sys.modules, "pyptr._skills", skills)
    run = make_run()
    assert call(run, "read", path="skill:qc/SKILL.md").text == "Do this."
    assert call(run, "read", path="skill:none/SKILL.md").is_error


# ---------------------------------------------------------------- the result


def test_an_empty_result_has_a_text(make_run, isolated):
    (isolated / "a.txt").write_text("\n")
    assert call(make_run(), "read", path="a.txt").text == "[no output]"


def test_secrets_are_removed_before_the_text_is_cut(make_run, monkeypatch):
    secret = "demo-" + "0123456789" * 200
    monkeypatch.setenv("DEMO_API_KEY", secret)
    filler = "word " * 3000
    _registry.add_tool(
        Tool("t", "", {"type": "object"}, lambda ctx: f"{filler}{secret}{filler * 2}", readonly=True, source="user")
    )
    run = make_run()
    text = call(run, "t").text
    assert "peter.out(" in text
    assert "0123456789" not in text
    assert "0123456789" not in run.session.named("tool_end")[0].result.text


def test_values_of_any_type_become_text(make_run):
    values = iter([{"a": 1}, None, "text", Image(PNG, "image/png"), ToolResult.of("no", is_error=True)])
    _registry.add_tool(Tool("t", "", {"type": "object"}, lambda ctx: next(values), readonly=True, source="user"))
    run = make_run()
    assert call(run, "t").text == "{'a': 1}"
    assert call(run, "t").text == "[no output]"
    assert call(run, "t").text == "text"
    assert call(run, "t").content == [Image(PNG, "image/png")]
    assert call(run, "t").is_error


def test_a_result_has_only_images_that_providers_take(make_run):
    """Checked here, as a route that runs the calls itself sends the content as it comes."""
    given = [Image(b"<svg/>", "image/svg+xml"), Image(PNG, "image/jpeg"), Image(PNG[:20], "image/png")]
    tool = Tool("t", "", {"type": "object"}, lambda ctx: ToolResult(given, value=given), readonly=True, source="user")
    _registry.add_tool(tool)
    result = call(make_run(), "t")
    whole = Image(PNG, "image/png")
    assert result.content == [
        Text("[image/svg+xml, 6 bytes, not shown]"),
        whole,
        Text("[image/png, 20 bytes, not shown]"),
    ]
    assert result.value == given  # what code gets is what the tool gave


@pytest.mark.parametrize("error", [ValueError("bad"), SystemExit(2), Cancelled()])
def test_a_tool_that_raises_is_an_error_result(make_run, error):
    def fails(ctx):
        raise error

    _registry.add_tool(Tool("t", "", {"type": "object"}, fails, readonly=True, source="user"))
    run = make_run()
    result = call(run, "t")
    assert result.is_error
    assert result.text.startswith("Interrupted" if isinstance(error, Cancelled) else type(error).__name__)
    assert run.session.named("tool_end")


def test_ctrl_c_in_a_tool_is_settled_then_raised(make_run):
    def stops(ctx):
        raise KeyboardInterrupt

    _registry.add_tool(Tool("t", "", {"type": "object"}, stops, readonly=True, source="user"))
    run = make_run()
    with pytest.raises(KeyboardInterrupt) as caught:
        call(run, "t")
    assert caught.value.result.is_error
    assert caught.value.result.text.startswith("Interrupted after")
    assert caught.value.result.details == {"status": "interrupt"}, "the front ends say stopped, not failed"
    assert run.session.named("tool_end")
    assert run.call_id is None


def test_a_call_that_waits_for_the_code_of_another_session_says_so(make_run):
    """Until it has the lane nothing ran, and a Ctrl-C there says that."""
    run, other = make_run(), make_run()
    other.session.id = "s2"
    ran, entered, leave = [], threading.Event(), threading.Event()
    other.tools["t"] = Tool("t", "", {"type": "object"}, lambda ctx: (entered.set(), leave.wait(20)), readonly=True)
    run.tools["t"] = Tool("t", "", {"type": "object"}, lambda ctx: ran.append(1), readonly=True)

    def work():
        other.lane = _lane.Lane()
        call(other, "t")

    holder = threading.Thread(target=work)
    holder.start()
    assert entered.wait(20)
    emit = run.session.emit

    def pressed(type, **data):
        answers = emit(type, **data)
        if type == "tool_output":
            raise KeyboardInterrupt
        return answers

    try:
        run.session.emit = pressed
        with pytest.raises(KeyboardInterrupt) as caught:
            call(run, "t")
        assert caught.value.result.text == _tools.NOT_RUN_TEXT
        assert caught.value.result.details == {"status": "interrupt"}
        run.session.emit = emit
        threading.Timer(0.1, leave.set).start()
        call(run, "t")
    finally:
        leave.set()
        holder.join()
    waits = [event.text for event in run.session.named("tool_output")]
    assert waits == ["[waiting for the code of session s2]\n"] * 2
    call(run, "t")
    assert ran == [1, 1]
    assert len(run.session.named("tool_output")) == 2


def test_a_call_that_waits_for_code_that_a_stopped_call_left_says_so(make_run):
    run, left = make_run(), make_run()
    left.session.id = "s2"
    entered, leave = threading.Event(), threading.Event()
    left.tools["t"] = Tool("t", "", {"type": "object"}, lambda ctx: (entered.set(), leave.wait(20)), readonly=True)
    run.tools["t"] = Tool("t", "", {"type": "object"}, lambda ctx: "x", readonly=True)

    def work():
        left.lane = _lane.Lane()
        call(left, "t")

    with _lane.agent_code():  # it ends, as after a time limit, before the code of its sub-agent does
        worker = threading.Thread(target=contextvars.copy_context().run, args=(work,))
        worker.start()
        assert entered.wait(20)
    emit = run.session.emit

    def said(type, **data):
        if type == "tool_output":
            leave.set()
        return emit(type, **data)

    run.session.emit = said
    late = threading.Timer(5, leave.set)  # so that a failure does not hang
    late.start()
    try:
        call(run, "t")
    finally:
        late.cancel()
        leave.set()
        worker.join()
    call(run, "t")
    assert [event.text for event in run.session.named("tool_output")] == ["[waiting for the code of session s2]\n"]


def test_the_call_id_is_set_while_a_call_runs(make_run):
    seen = []
    run = make_run()
    run.call_id = "outer"
    run.tools["t"] = Tool("t", "", {"type": "object"}, lambda ctx: seen.append(ctx.call_id), readonly=True)
    call(run, "t")
    assert seen == ["c1"]
    assert run.call_id == "outer"


def test_a_call_from_another_thread_runs_on_the_lane(make_run):
    run, seen, results = make_run(), [], []
    run.tools["t"] = Tool("t", "", {"type": "object"}, lambda ctx: seen.append(threading.current_thread()))
    worker = threading.Thread(target=lambda: results.append(call(run, "t")))
    worker.start()
    run.lane.pump(lambda: not worker.is_alive())
    worker.join()
    assert seen == [threading.current_thread()]
    assert results[0].text == "[no output]"


# ---------------------------------------------------------------- ask

QUESTION = {"question": "Which test?", "options": ["t", "Wilcoxon"]}


def test_ask(make_run):
    ui = Person(answers=["t", ""])
    result = call(make_run(ui=ui), "ask", questions=[QUESTION, {"question": "Why?"}])
    assert result.text == "The user answered:\n- Which test?\n  t\n- Why?\n  (no answer)"
    assert [question.options for question in ui.asked[0]] == [["t", "Wilcoxon"], []]


def test_ask_dismissed(make_run):
    assert call(make_run(), "ask", questions=[QUESTION]).text == _tools.DISMISSED_TEXT


def test_ask_does_not_hold_the_lane(make_run):
    """Other sessions run code while the person thinks."""
    run = make_run(ui=Person(answers=["t"]))
    run.lane = None
    assert "The user answered" in call(run, "ask", questions=QUESTION).text


# ---------------------------------------------------------------- calls from agent code


def test_a_person_passes_no_gate():
    assert gated("x", {}, lambda: 5, level=4) == 5


def test_an_agents_member_call_has_events_and_the_gate(make_run):
    run = make_run()
    run.call_id = "c1"
    with _lane.agent_code():
        assert gated("mcp__s__t", {"a": 1}, lambda: 5, level=1, summary="Look at a") == 5
    start, end = run.session.events
    assert start.id.startswith("c1/")
    assert (start.name, start.args, start.preview) == ("mcp__s__t", {"a": 1}, "Look at a")
    assert (end.id, end.refused, end.result.value) == (start.id, False, 5)


def test_a_refused_member_call_raises_and_is_noted(make_run):
    ui = Person()
    ui.allow = Answer(False)
    run = make_run("manual", ui)
    with _lane.agent_code(), pytest.raises(PermissionDenied):
        gated("mcp__s__t", {}, lambda: pytest.fail("it ran"), level=2, summary="Send it")
    assert ui.approvals[0].summary == "Send it"
    assert run.guard.notes
    assert run.session.named("tool_end")[0].refused


def test_hooks_see_member_calls(make_run):
    make_run()
    args = {"n": 1}
    _registry.hook("tool_start", lambda event: {"args": {"n": 2}}, matcher="t")
    _registry.hook("tool_end", lambda event: {"result": f"patched {event.result.value}"}, matcher="t")
    with _lane.agent_code():
        assert gated("t", args, lambda: args["n"], level=0) == "patched 2"
    _registry.hook("tool_start", lambda event: {"decision": "block", "reason": "no"}, matcher="t")
    with _lane.agent_code(), pytest.raises(PermissionDenied, match="blocked: no"):
        gated("t", args, lambda: 1, level=0)


def test_an_error_of_a_member_is_raised_as_it_is(make_run):
    run = make_run()
    with _lane.agent_code(), pytest.raises(ZeroDivisionError):
        gated("t", {}, lambda: 1 / 0, level=0)
    assert run.session.named("tool_end")[0].result.is_error
    assert run.guard.notes == []


def test_a_member_takes_objects_that_json_cannot_hold(make_run):
    make_run("manual")
    circle = {}
    circle["circle"] = circle
    with _lane.agent_code():
        for value in ({(1, 2): 3}, circle):
            assert gated("t", {"x": value}, lambda: 1, level=2) == 1


def test_arguments_are_only_shown_when_somebody_is_asked(make_run):
    seen = []

    class Table:
        def __repr__(self):
            seen.append("shown")
            return "a large table"

    run = make_run()
    with _lane.agent_code():
        gated("sql", {"query": "SELECT 1", "cars": Table()}, lambda: 1)
        assert seen == []
        run.guard.mode = "manual"
        gated("sql", {"query": "DROP TABLE x", "cars": Table()}, lambda: 1)
    assert seen


def test_agent_code_after_its_run_has_nobody_to_ask(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyptr._loop", SimpleNamespace(current_run=lambda: None))
    _config.config(mode="manual")
    with _lane.agent_code():
        assert gated("t", {}, lambda: 1, level=0) == 1
        with pytest.raises(PermissionDenied):
            gated("t", {}, lambda: 1, level=2)


def test_nothing_heavy_is_imported():
    import subprocess

    code = (
        "import sys, pyptr._tools, pyptr._tools.python, pyptr._tools.members as m; m.Members();"
        "print([x for x in ('httpx2','rich','prompt_toolkit','yaml','asyncio','numpy','pandas') if x in sys.modules])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"
