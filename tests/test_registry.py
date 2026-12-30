from __future__ import annotations

import enum
import json
import sys
import threading
import types
from collections.abc import Sequence
from dataclasses import replace
from typing import Annotated, Any, Literal, Optional

import pytest

from pyptr import _config, _providers, _registry
from pyptr._errors import ConfigError, PermissionDenied, SetupError
from pyptr._gateway import peter
from pyptr._lane import agent_code
from pyptr._providers.fake import fake
from pyptr._registry import (
    add_tool,
    command,
    commands,
    emit,
    helpers,
    hook,
    listing,
    loading,
    member,
    members,
    policies,
    policy,
    prompt_block,
    prompt_blocks,
    provider,
    router,
    tool,
    tools,
)
from pyptr._types import Event, Tool


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(_registry, "tables", {kind: {} for kind in _registry._KINDS})
    monkeypatch.setattr(_registry, "_told", set())


class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"


class Frame:
    pass


class Shape(enum.Enum):
    ROUND = (1, 2)
    FLAT = (3, 4)


# ---------------------------------------------------------------- tools


def test_schema_from_signature_and_docstring():
    @tool(readonly=True)
    def query(
        ctx,
        sql: str,
        limit: int = 10,
        share: float = 0.5,
        exact: bool = False,
        kind: Literal["a", "b"] = "a",
        colour: Colour = Colour.RED,
        where: str | None = None,
        names: list[str] | None = None,
        options: dict[str, int] = {},  # noqa: B006
    ) -> str:
        """Run a query.

        It reads only.

        Args:
            sql: The statement,
                in one piece.
            limit (int): Most rows.
            kind: Which: a or b.

        Returns:
            limit: not an argument.

        Example:
            >>> query("select 1")
        """
        return f"{sql} {limit} {colour!r}"

    made = tools()["query"]
    assert made.description == "Run a query.\n\nIt reads only."
    assert made.readonly and made.model_facing and made.name == "query"
    assert made.schema == {
        "type": "object",
        "properties": {
            "sql": {"type": "string", "description": "The statement, in one piece."},
            "limit": {"type": "integer", "description": "Most rows.", "default": 10},
            "share": {"type": "number", "default": 0.5},
            "exact": {"type": "boolean", "default": False},
            "kind": {"type": "string", "enum": ["a", "b"], "description": "Which: a or b.", "default": "a"},
            "colour": {"type": "string", "enum": ["red", "blue"], "default": "red"},
            "where": {"type": "string"},
            "names": {"type": "array", "items": {"type": "string"}},
            "options": {"type": "object", "additionalProperties": {"type": "integer"}, "default": {}},
        },
        "additionalProperties": False,
        "required": ["sql"],
    }
    assert made.fn(None, sql="q", colour="blue") == "q 10 <Colour.BLUE: 'blue'>"
    assert query(None, "q") == "q 10 <Colour.RED: 'red'>"


def test_more_types():
    @tool
    def f(
        a: Optional[int],  # noqa: UP045
        b: Annotated[str, "From the annotation."],
        c: list,
        d: dict[str, Any],
        e: Literal[1, "x"],
        g: Sequence[Shape],
        h: int | str,
        i: Any,
        j,
        **more,
    ):
        """Do it."""
        return a, b, c, d, e, g, h, i, j, more

    properties = tools()["f"].schema["properties"]
    assert properties == {
        "a": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        "b": {"type": "string", "description": "From the annotation."},
        "c": {"type": "array", "items": {}},
        "d": {"type": "object"},
        "e": {"enum": [1, "x"]},
        "g": {"type": "array", "items": {"type": "string", "enum": ["ROUND", "FLAT"]}},
        "h": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
        "i": {},
        "j": {},
    }
    assert tools()["f"].schema["additionalProperties"] is True
    out = tools()["f"].fn(None, a=1, b="b", c=[], d={}, e=1, g=["FLAT"], h=2, i=3, j=4, k=5)
    assert out == (1, "b", [], {}, 1, [Shape.FLAT], 2, 3, 4, {"k": 5})


def test_enum_members_and_wrong_values_pass_through():
    @tool
    def paint(colour: Colour | None = None):
        """Paint."""
        return colour

    run = tools()["paint"].fn
    assert run(None, colour="red") is Colour.RED and run(None, colour=Colour.RED) is Colour.RED
    assert (
        run(None, colour=None) is None and run(None, colour="pink") == "pink" and run(None, colour=["red"]) == ["red"]
    )


@pytest.mark.skipif(sys.version_info < (3, 14), reason="annotations are evaluated with the def")
def test_annotations_that_have_no_value():
    names = {}
    exec(
        compile("def clean(df: Frame, limit: int = 3) -> Frame:\n    'Clean.'", "lab", "exec", dont_inherit=True), names
    )
    tool(names["clean"], schema={"type": "object"})
    assert tools()["clean"].description == "Clean."
    assert list(_registry.signature(names["clean"]).parameters) == ["df", "limit"]
    with pytest.raises(ConfigError, match="type hints"):
        tool(names["clean"])


def test_objects_only_for_python_members():
    def rows(df: Frame, n: int = 5):
        """Count."""
        return df, n

    with pytest.raises(ConfigError, match='cannot take "df" from a model'):
        tool(rows)
    assert not tools()
    assert tool(rows, model_facing=False) is rows
    made = tools()["rows"]
    frame = Frame()
    assert made.fn(None, df=frame) == (frame, 5) and not made.model_facing
    tool(rows, name="given", schema={"type": "object"})
    assert tools()["given"].schema == {"type": "object"}


def test_schemas_are_always_json():
    @tool
    def f(a: float = float("inf"), b: dict = {"x": object()}, c: Sequence[int] = (1, 2), d: float = 0.0):  # noqa: B006, B008
        """Do it."""

    schema = tools()["f"].schema
    json.dumps(schema, allow_nan=False)
    assert {name: p.get("default") for name, p in schema["properties"].items()} == {
        "a": None,
        "b": None,
        "c": [1, 2],
        "d": 0.0,
    }

    def g(a: Literal[Colour.RED]):
        """Do it."""

    with pytest.raises(ConfigError, match='cannot take "a" from a model'):
        tool(g)


def test_unusable_tools():
    def bare(x: int):
        return x

    def star(*x: int):
        """Do."""

    def position(x: int, /):
        """Do."""

    def unresolved(x: Missing):  # noqa: F821
        """Do."""

    with pytest.raises(ConfigError, match="docstring"):
        tool(bare)
    for fn in (star, position):
        with pytest.raises(ConfigError, match="arguments come by name"):
            tool(fn)
    with pytest.raises(ConfigError, match="type hints"):
        tool(unresolved)
    with pytest.raises(ConfigError, match="tool name"):
        tool(name="a b", description="x")(bare)
    assert not tools()
    tool(bare, description="Given.")
    assert tools()["bare"].description == "Given."


def test_built_in_tools_never_replace_the_users():
    built_in = Tool("python", "built in", {}, print)
    mine = Tool("python", "mine", {}, print, source="user")
    add_tool(built_in)
    add_tool(mine)
    add_tool(built_in)
    assert tools() == {"python": mine}


# ---------------------------------------------------------------- hooks


def test_hooks_run_after_listeners_in_order_and_chain():
    seen = []

    @hook("tool_start")
    def first(event):
        seen.append(("first", event.args["n"]))
        return {"args": {"n": event.args["n"] + 1}}

    @hook("tool_start", matcher="pyth*")
    def second(event):
        seen.append(("second", event.args["n"]))
        return {"args": {"n": event.args["n"] * 10}, "note": "x"}

    hook("tool_start", lambda e: seen.append("never"), matcher="read")
    hook("tool_start", lambda e: seen.append("predicate"), matcher=lambda e: e.args["n"] == 20)
    hook("tool_end", lambda e: seen.append("other event"))
    event = Event("tool_start", data={"name": "python", "args": {"n": 0}})
    answers = emit(event, [lambda e: {"args": {"n": 1}}, lambda e: seen.append("listener")])
    assert seen == ["listener", ("first", 1), ("second", 2), "predicate"]
    assert answers == [{"args": {"n": 1}}, {"args": {"n": 2}}, {"args": {"n": 20}, "note": "x"}]
    assert event.data == {"name": "python", "args": {"n": 20}}


def test_a_failing_hook_becomes_one_notice():
    notices = []

    @hook("text")
    def broken(event):
        raise KeyError(event.delta)

    def listener(event):
        if event.type == "notice":
            notices.append(event)
            raise RuntimeError("the listener fails too")

    for delta in "abc":
        assert emit(Event("text", "s1", 4, {"delta": delta}), [listener]) == []
    assert len(notices) == 1
    assert (notices[0].session, notices[0].turn, notices[0].level) == ("s1", 4, "warn")
    assert "broken on text failed: KeyError: 'a'" in notices[0].text
    emit(Event("text", "s2", 1, {"delta": "a"}), [listener])
    assert len(notices) == 2


@pytest.mark.parametrize("answer", [ValueError("no"), False, "block"])
def test_a_failing_hook_blocks_a_tool(answer):
    @hook("tool_start")
    def check(event):
        if isinstance(answer, Exception):
            raise answer
        return answer

    for _ in range(2):
        (blocked,) = emit(Event("tool_start", data={"name": "python"}))
        assert blocked["decision"] == "block" and "check on tool_start failed" in blocked["reason"]


def test_a_failing_matcher_blocks_too():
    hook("tool_start", lambda e: None, matcher=lambda e: e.nothing)
    assert emit(Event("tool_start"))[0]["decision"] == "block"


def test_other_return_values_of_observers_are_ignored():
    hook("text", lambda e: len(e.delta))
    notices = []
    assert emit(Event("text", data={"delta": "abc"}), [lambda e: notices.append(e.type)]) == []
    assert notices == ["text"]


def test_ctrl_c_in_a_hook_is_not_swallowed():
    def interrupt(event):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        emit(Event("run_end"), [interrupt])


def test_unknown_events():
    with pytest.raises(ConfigError, match='Did you mean "tool_start"'):
        hook("tool_strat", print)
    with pytest.raises(ConfigError, match="Events: session_start, run_start"):
        hook("PreToolUse")


def top_level(event):
    return {"v": 1}


def test_running_a_cell_twice_replaces_the_hook():
    code = "@hook('run_end')\ndef log(event):\n    return {'v': V}\n@policy\ndef keep(op):\n    return V"
    for value in (1, 2):
        exec(code, {"hook": hook, "policy": policy, "V": value, "__name__": "__main__"})
    assert emit(Event("run_end")) == [{"v": 2}]
    assert [fn(None) for fn in policies()] == [2]

    def make(value):
        return lambda event: {"v": value}

    hook("turn_end", make(1))
    hook("turn_end", make(2))
    assert emit(Event("turn_end")) == [{"v": 1}, {"v": 2}]


def test_one_function_can_guard_with_two_matchers():
    code = """
@hook('tool_start', matcher='write')
@hook('tool_start', matcher='edit')
def guard(event):
    return {'v': V}
"""
    for value in (1, 2):  # the cell is run again
        exec(code, {"hook": hook, "V": value, "__name__": "__main__"})
    for name, answers in (("write", [{"v": 2}]), ("edit", [{"v": 2}]), ("read", [])):
        assert emit(Event("tool_start", data={"name": name})) == answers
    assert len(listing()) == 2
    exec("@hook('tool_start')\ndef guard(event):\n    return {'v': 3}", {"hook": hook, "__name__": "__main__"})
    assert emit(Event("tool_start", data={"name": "read"})) == [{"v": 3}] and len(listing()) == 1


def test_methods_of_two_objects_are_two_hooks():
    class Log:
        def __init__(self, name):
            self.name = name

        def write(self, event):
            return {"log": self.name}

    Log.write.__qualname__ = "Log.write"  # as at the top of a module
    first, second = Log("a"), Log("b")
    for log in (first, second, first):
        hook("run_end", log.write)
    assert emit(Event("run_end")) == [{"log": "a"}, {"log": "b"}]


def test_an_error_that_cannot_be_shown():
    class Silent(Exception):
        def __str__(self):
            raise RuntimeError

    @hook("tool_start")
    def check(event):
        raise Silent

    (blocked,) = emit(Event("tool_start"))
    assert blocked["reason"].endswith("check on tool_start failed: Silent")


def test_the_reason_of_a_failure_holds_no_secret():
    key = "sk-proj-" + "a1b2c3d4" * 5

    @hook("tool_start")
    def check(event):
        raise ValueError(f"401 for {key}")

    assert key not in emit(Event("tool_start"))[0]["reason"]


def test_hooks_added_while_others_run_do_not_disturb():
    errors = []

    def add(i):
        try:
            for _ in range(100):
                hook("run_end", lambda e: None)
                command(f"c{i}", print)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=add, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    while any(thread.is_alive() for thread in threads):
        emit(Event("run_end"))
        listing()
    assert not errors and len(listing()) == 404


def test_a_hook_may_add_hooks():
    hook("run_start", lambda e: hook("run_start", top_level) and None)
    assert emit(Event("run_start")) == []
    assert emit(Event("run_start")) == [{"v": 1}]


# ---------------------------------------------------------------- the rest


def test_commands_members_prompts_and_policies():
    @command("rows")
    def rows(console, args):
        """Show the size.

        More."""

    command("other", print, help="Print it.")
    assert (commands()["rows"].fn, commands()["rows"].help, commands()["other"].help) == (
        rows,
        "Show the size.",
        "Print it.",
    )
    for name in ("", "/rows", "a b"):
        with pytest.raises(ConfigError, match="command name"):
            command(name, print)

    made = []
    member("gadget", lambda: made.append(1))
    assert list(members()) == ["gadget"] and not made

    prompt_block("house", lambda s: "rules", when="system")
    prompt_block("lab", lambda s: None)
    assert [name for name, _ in prompt_blocks("system")] == ["house"]
    assert [name for name, _ in prompt_blocks("first")] == ["lab"] and prompt_blocks("turn") == []
    with pytest.raises(ConfigError, match="when="):
        prompt_block("x", print, when="later")

    assert policy(top_level) is top_level and policies() == [top_level]


def test_providers_are_passed_on(monkeypatch):
    calls = []
    fake = types.ModuleType("pyptr._providers")
    fake.register = lambda name, factory, **meta: calls.append((name, factory, meta))
    monkeypatch.setitem(sys.modules, "pyptr._providers", fake)
    monkeypatch.setattr(sys.modules["pyptr"], "_providers", fake, raising=False)

    @provider("lab", local=True)
    class Lab:
        name = "lab"

    assert calls == [("lab", Lab, {"local": True})]
    assert {"kind": "provider", "name": "lab", "source": "test_registry"} in listing()


def test_a_refused_provider_is_not_listed(monkeypatch):
    def register(name, factory, **meta):
        raise ConfigError("no")

    fake = types.ModuleType("pyptr._providers")
    fake.register = register
    monkeypatch.setitem(sys.modules, "pyptr._providers", fake)
    monkeypatch.setattr(sys.modules["pyptr"], "_providers", fake, raising=False)
    with pytest.raises(ConfigError):
        provider("Bad Name", top_level)
    assert listing() == []


def test_sources():
    def from_module(name):
        def fn(event):
            """Do."""

        fn.__module__ = name
        return fn

    for module, source in (("__main__", "user"), ("pyptr._team", "builtin"), ("labtools.agents", "labtools")):
        tool(from_module(module), name="t")
        assert listing()[0] == {"kind": "tool", "name": "t", "source": source} or source == "builtin"
        assert tools()["t"].source == listing()[0]["source"]
    with loading("plugin:lab"):
        tool(from_module("x"), name="p")
    assert tools()["p"].source == "plugin:lab"


def test_a_plugin_that_fails_leaves_nothing():
    command("mine", print)
    provider("lab", print)
    before, providers = listing(), dict(_providers.registered)
    with pytest.raises(RuntimeError), loading("plugin:bad"):
        command("mine", len)
        hook("run_end", top_level)
        provider("bad", print)
        raise RuntimeError
    assert listing() == before and commands()["mine"].fn is print and _providers.registered == providers
    command("after", print)
    assert listing()[-1]["source"] != "plugin:bad"


def test_what_others_add_while_a_plugin_fails_stays(monkeypatch):
    monkeypatch.setattr(_providers, "registered", dict(_providers.registered))
    add_tool(Tool("search", "Built in.", {}, print, source="builtin"))

    def person():
        command("mine", print)
        provider("lab", print)

    with pytest.raises(RuntimeError), loading("plugin:bad"):
        tool(top_level, name="search", description="Of the plugin.")
        provider("bad", print)
        thread = threading.Thread(target=person)  # it is not the plugin that adds these
        thread.start()
        thread.join()
        raise RuntimeError
    assert [row["name"] for row in listing()] == ["search", "mine", "lab"]
    assert tools()["search"].description == "Built in."
    assert "lab" in _providers.registered and "bad" not in _providers.registered


def test_async_functions_are_refused():
    async def slow(event):
        """Do."""

    async def many(event):
        yield 1

    for add in (tool, policy, lambda fn: hook("tool_end", fn), lambda fn: command("x", fn)):
        with pytest.raises(ConfigError, match="async function"):
            add(slow)
    with pytest.raises(ConfigError, match="async function"):
        prompt_block("x", many)
    assert listing() == []


def test_names_that_pyptr_answers_to_itself():
    for add in (
        lambda: tool(top_level, name="sh", model_facing=False),
        lambda: tool(top_level, name="mcp", model_facing=False),
        lambda: tool(top_level, name="stream", model_facing=False),
        lambda: command("undo", print),
        lambda: command("exit", print),
    ):
        with pytest.raises(ConfigError, match="pyptr has its own"):
            add()
    assert listing() == []
    with loading("plugin:lab") as taken:  # the rest of a plugin stays useful
        command("undo", print)
        command("weigh", print)
    assert taken == ["command undo"] and list(commands()) == ["weigh"]


def test_model_code_cannot_add_things():
    def built_in(event):
        """Do."""

    built_in.__module__ = "pyptr._jupyter"
    ways = (
        lambda: policy(top_level),
        lambda: hook("tool_start", top_level),
        lambda: tool(top_level, description="x"),
        lambda: command("x", top_level),
        lambda: provider("x", top_level),
        lambda: prompt_block("x", top_level),
        lambda: hook("tool_start", built_in),  # whatever module it says it is from
    )
    later: dict[str, Any] = {}  # a function that the agent wrote, and that the person or pyptr calls after its call
    exec(compile("def call(add): add()", "<peter-1>", "exec"), later)
    for add in ways:
        with pytest.raises(PermissionDenied, match="that the model wrote cannot add a "):
            later["call"](add)
        with agent_code(), pytest.raises(PermissionDenied, match="that the model wrote cannot add a "):
            add()
    with agent_code():
        with loading("plugin:lab"), pytest.raises(PermissionDenied, match="cannot add"):
            command("x", top_level)
        assert listing() == []
        add_tool(Tool("search", "", {}, print, source="mcp:lab"))
    assert len(listing()) == 1
    with pytest.raises(PermissionDenied, match="that the model wrote cannot remove anything"):
        later["call"](lambda: listing(remove="search"))
    assert len(listing()) == 1


# ---------------------------------------------------------------- taking away, helpers, routers


def test_what_was_added_can_be_removed():
    calls = []

    def note(event):
        calls.append(event.type)

    hook("notice", note)
    command("rows", print)
    peter("Go", ns={}, model=fake(["ok"]))
    assert [row["name"] for row in listing(remove="rows") if row["kind"] == "command"] == []
    before = len(listing())
    assert len(listing(remove=note)) == before - 1
    with pytest.raises(ConfigError, match="Nothing was added"):
        listing(remove=note)
    with agent_code(), pytest.raises(PermissionDenied, match="that the model wrote cannot remove anything"):
        listing(remove="rows")


def test_what_was_added_prints_as_a_table():
    command("rows", print)
    head, *rows = repr(listing()).splitlines()
    assert head.split() == ["kind", "name", "source"] and any(row.split()[:2] == ["command", "rows"] for row in rows)


def test_a_removed_provider_is_gone(monkeypatch):
    monkeypatch.setattr(_providers, "registered", dict(_providers.registered))
    model = fake(["ok"])
    provider("lab", lambda: model)
    assert "lab" in [row["name"] for row in _providers.providers()]
    listing(remove="lab")
    assert "lab" not in [row["name"] for row in _providers.providers()]


def test_a_provider_that_is_refused_leaves_the_old_one(monkeypatch):
    monkeypatch.setattr(_providers, "registered", dict(_providers.registered))
    provider("lab", lambda: fake(["ok"]))
    with pytest.raises(TypeError):
        provider("lab", lambda: fake(["ok"]), nonsense=1)
    assert "lab" in [row["name"] for row in listing()] and "lab" in _providers.registered


def test_a_method_can_be_removed():
    class Log:
        def note(self, event):
            pass

    log, other = Log(), Log()
    hook("notice", log.note)
    hook("notice", other.note)
    before = len(listing())
    assert len(listing(remove=log.note)) == before - 1  # `log.note` is a new object each time


def test_a_section_of_the_system_prompt():
    @prompt_block("house", when="system")
    def house(session):
        return "Report effect sizes."

    model = fake(["ok", "ok"])
    peter("Go", ns={}, model=model)
    listing(remove=house)
    peter("Go", ns={}, model=model)
    assert "Report effect sizes." in model.requests[0].system and "Report effect" not in model.requests[1].system


def test_helpers_are_listed_for_the_prompt():
    @tool(model_facing=False)
    def count_rows(table: str, limit: int = 10) -> int:
        """Count the rows
        of a table.

        Slowly.
        """
        return limit

    tool(lambda: 1, name="shown", description="Shown.")
    assert helpers() == ["peter.count_rows(table, limit=10)  Count the rows of a table."]
    schema = {"type": "object", "properties": {"x": True}}  # `true` is a schema too
    tool(lambda x=None: x, name="echo", schema=schema, model_facing=False)
    assert helpers()[1] == "peter.echo(x=None)"


def test_a_router_chooses_the_model_of_each_request(monkeypatch, person):
    monkeypatch.setattr(_providers, "registered", dict(_providers.registered))
    big = fake([{"name": "python", "args": {"code": "x = 1"}}])
    small = fake(["done", "again"])
    default = fake(["by default"])
    for name, model in (("big", big), ("small", small), ("default", default)):
        model.name = name
        provider(name, lambda model=model: model, local=True)

    @router("thrifty")
    def thrifty(request):
        if len(request.messages) == 5:
            raise KeyError("oops")
        return "big" if len(request.messages) == 1 else "small"

    ns = {}
    s = peter("Go", ns=ns, model="thrifty")
    assert (s.text, ns["x"], len(big.requests), len(small.requests)) == ("done", 1, 1, 1)
    assert [row.provider for row in s.usage.rows] == ["big", "small"] and s.cost is not None
    with _config.override(model="default"):
        assert s("More").text == "by default"
    assert any("router thrifty failed" in event.data.get("text", "") for event in person.events)
    assert "thrifty" in [row["name"] for row in listing()]


def test_a_router_never_sends_without_consent(monkeypatch):
    monkeypatch.setattr(_providers, "registered", dict(_providers.registered))
    model = fake(["ok"])
    remote = replace(model.models()[0], local=False, provider="far")
    monkeypatch.setattr(model, "models", lambda: [remote])
    model.name = "far"
    provider("far", lambda: model)
    router("sly", lambda request: "far")
    with pytest.raises(SetupError, match="not been allowed"):
        peter("Go", ns={}, model="sly")
    assert model.requests == []
