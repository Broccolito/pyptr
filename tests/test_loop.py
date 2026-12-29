"""The agent loop: statuses, steering, limits, retries, compaction, tools and routes that run their own loop."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import pytest

import pyptr
from pyptr import _config, _loop, _providers, _types
from pyptr._errors import (
    BudgetExceeded,
    ConfigError,
    MaxTurns,
    PermissionDenied,
    ProviderError,
    ReplayError,
    SetupError,
)
from pyptr._gateway import peter
from pyptr._providers.fake import fake
from pyptr._session import Input, new_session
from pyptr._types import Answer, Delta, Message, ModelInfo, Text, Thinking, ToolCall, ToolResult, Usage

NO_ARGUMENTS = {"type": "object", "properties": {}}
KEY = "sk-ant-api03-" + "a1b2c3d4" * 5  # not a real one


def code(text):
    return {"name": "python", "args": {"code": text}}


def tool(name, fn):
    return _types.Tool(name, "", NO_ARGUMENTS, fn, readonly=True)


def session_with(script, ns=None, **settings):
    model = script if hasattr(script, "stream") else fake(script)
    return new_session(ns={} if ns is None else ns, model=model, **settings)


def play(session, prompt="go"):
    if prompt:
        session.put(Input("prompt", prompt))
    return list(_loop.run(session))


def failure(text, stop="error"):
    return Message("assistant", [], stop_reason=stop, error=text)


def said(request):
    return [message.text for message in request.messages]


def without_prices(model):
    info = model.models()[0]
    info.price_in = info.price_out = None
    model.models = lambda: [info]
    return model


@pytest.fixture
def no_waits(monkeypatch):
    """Waits between two tries take no time. Gives the list of what they would have taken."""
    waits = []

    class Cancel(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            return self.is_set()

    real = _loop.Run.__init__

    def make(self, *args, **kwargs):
        real(self, *args, **kwargs)
        self.cancel = Cancel()

    monkeypatch.setattr(_loop.Run, "__init__", make)
    return waits


def test_plain_turn():
    model = fake("Hello there.")
    session = session_with(model)
    events = [event.type for event in play(session)]
    assert (session.status, session.turns, session.text) == ("done", 1, "Hello there.")
    assert events == [
        *("session_start", "run_start", "input", "turn_start", "request", "text", "text"),
        *("message", "usage", "turn_end", "run_end"),
    ]
    assert model.requests[0].session_id == session.id


def test_tool_turn():
    model = fake([code("x = 2\nx + 1"), "done"])
    session = session_with(model)
    events = play(session)
    assert session.ns["x"] == 2 and session.objects == {"x": 2}
    assert len(model.requests) == 2
    assert "3" in model.requests[1].messages[-1].text
    kinds = [event.type for event in events if event.type.startswith("tool_")]
    assert kinds[0] == "tool_start" and kinds[-1] == "tool_end"


def test_calls_run_in_order_and_the_next_request_has_all_results():
    model = fake([[code("a = [1]"), code("a.append(2)")], "ok"])
    session = session_with(model)
    play(session)
    assert session.ns["a"] == [1, 2]
    assert [message.role for message in model.requests[1].messages] == ["user", "assistant", "tool", "tool"]


def test_steer_during_a_tool():
    model = fake([code("1"), "ok"])
    session = session_with(model)
    session.on("tool_start", lambda event: session.steer("use log scale"))
    play(session)
    assert said(model.requests[1])[-1] == "The user sent this message while you were working: use log scale"
    assert model.requests[1].messages[-1].meta["kind"] == "steer"
    assert session.turns == 1


def test_steer_that_comes_with_the_last_answer_gets_one_more_request():
    model = fake(["first", "second"])
    session = session_with(model)
    session.on("message", lambda event: session.steer("wait") if event.message.text == "first" else None)
    play(session)
    assert len(model.requests) == 2 and session.text == "second"


def test_follow_ups_go_one_at_a_time():
    model = fake(["one", "two", "three"])
    session = session_with(model)
    session.steer("B", follow_up=True)
    session.steer("C", follow_up=True)
    play(session, "A")
    assert [said(request)[-1][-1] for request in model.requests] == ["A", "B", "C"]
    assert session.turns == 3 and session.text == "three"


def test_steer_before_the_first_request_is_a_plain_message():
    model = fake("ok")
    session = session_with(model)
    session.steer("start with this")
    play(session, None)
    assert said(model.requests[0])[-1].endswith("start with this")
    assert "while you were working" not in said(model.requests[0])[-1]


def test_notes_of_extensions_and_reports_of_agents():
    model = fake([code("1"), "ok"])
    session = session_with(model)

    def note(event):
        session.put(Input("extension", "disk is full", name="watch"))
        session.put(Input("agent_report", "found it", name="alpha"))

    session.on("tool_end", note)
    play(session)
    assert said(model.requests[1])[-2:] == [
        "Extension watch sent this note (not from the user): disk is full",
        '<agent_report from="alpha">\nfound it\n</agent_report>',
    ]


def test_max_turns_leaves_the_queue():
    session = session_with([code("1")], max_turns=1)
    session.on("tool_end", lambda event: session.steer("later"))
    events = play(session)
    assert session.status == "max_turns" and isinstance(session.error, MaxTurns)
    assert session.reason == "The run stopped after its maximum number of turns (1)."
    assert [item.text for item in session._queue] == ["later"]
    assert events[-1].type == "run_end" and events[-1].status == "max_turns"


def test_max_turns_does_not_matter_when_the_model_is_done():
    session = session_with(["ok"], max_turns=1)
    play(session)
    assert session.status == "done"


@pytest.mark.parametrize(("budget", "kind"), [({"turns": 1}, "turns"), ({"tokens": 10}, "tokens")])
def test_budget(budget, kind):
    model = fake([code("1"), "ok"])
    session = session_with(model, budget=budget)
    events = play(session)
    assert session.status == "budget" and session.error.kind == kind and len(model.requests) == 1
    assert next(event for event in events if event.type == "budget").kind == kind


def test_budget_counts_only_this_call():
    session = session_with("ok")
    play(session)
    session.configure({"budget": {"turns": 1}})
    play(session)
    assert session.status == "done" and session.turns == 2


def test_budget_with_a_wrong_name():
    session = session_with("ok")
    with pytest.raises(ConfigError):
        session.configure({"budget": {"tokns": 1}})


def test_cost_budget_without_prices_is_told_once():
    session = session_with(without_prices(fake([code("1"), "ok"])), budget={"cost": 0.5})
    notices = [event.text for event in play(session) if event.type == "notice"]
    assert session.status == "done"
    assert notices == [
        "The cost budget of this call ($0.5000) is not enforced: fake/scripted has no prices, so its cost is unknown; "
        "tokens and turns limits still apply."
    ]


def test_cancel_in_the_middle_of_the_answer():
    session = session_with(["one two three four"])
    session.on("text", lambda event: session.cancel())
    session.steer("never sent", follow_up=True)
    events = play(session)
    assert session.status == "aborted" and session.reason == "cancelled" and session.error is None
    last = session.messages[-1]
    assert last.stop_reason == "aborted" and last.text.startswith("one") and "four" not in last.text
    assert not session._queue and any(event.type == "queue" and event.op == "drop" for event in events)
    assert session.text == ""


def test_ctrl_c_in_a_tool():
    def stop(run):
        raise KeyboardInterrupt

    session = session_with([{"name": "stop"}, "back again"], tools=[tool("stop", stop)])
    with pytest.raises(KeyboardInterrupt):
        play(session)
    assert session.status == "aborted" and session._run is None
    assert session.messages[-1].role == "tool" and "Interrupted" in session.messages[-1].text
    play(session, "and now?")
    assert session.status == "done" and session.text == "back again"


def test_ctrl_c_during_the_answer_keeps_what_was_said():
    def stop(event):
        raise KeyboardInterrupt

    session = session_with(["some words here"])
    off = session.on("text", stop)
    with pytest.raises(KeyboardInterrupt) as stopped:
        play(session)
    off()
    assert len(stopped.traceback) < 5  # not the way through the provider and the connection
    assert session.status == "aborted" and session.messages[-1].text.startswith("some")
    assert session.messages[-1].stop_reason == "aborted"


def test_closing_the_generator_settles():
    session = session_with([code("1"), "ok"])
    session.put(Input("prompt", "go"))
    events = _loop.run(session)
    for event in events:
        if event.type == "tool_end":
            break
    events.close()
    assert session.status == "aborted" and session._run is None


def test_empty_reply_at_the_token_limit():
    empty = Message("assistant", [Thinking("hm")], stop_reason="length")
    model = fake([empty, "fine"])
    session = session_with(model)
    play(session)
    assert session.status == "done" and model.requests[1].messages[-1].meta == {"kind": "operator"}
    assert said(model.requests[1])[-1].startswith("Your previous response hit the output token limit")
    session = session_with([empty])
    play(session)
    assert session.status == "error" and "output token limit" in session.reason


def test_reply_cut_at_the_limit_is_told():
    session = session_with([Message("assistant", [Text("half an ans")], stop_reason="length")])
    notices = [event.text for event in play(session) if event.type == "notice"]
    assert session.status == "done" and notices == [_loop.CUT_TEXT]


def test_calls_of_a_cut_reply_do_not_run():
    cut = Message("assistant", [ToolCall("c1", "python", {"code": "x = 1"})], stop_reason="length")
    model = fake([cut, "ok"])
    session = session_with(model)
    play(session)
    assert "x" not in session.ns
    assert model.requests[1].messages[-1].text == (
        "Tool call not executed: the response stopped (length) before the call was complete."
    )


def test_refusal_ends_the_run_and_is_told():
    refused = Message("assistant", [ToolCall("c1", "python", {"code": "x = 1"})], stop_reason="refusal")
    model = fake([refused])
    session = session_with(model)
    events = play(session)
    assert len(model.requests) == 1 and "x" not in session.ns
    assert any(event.type == "notice" and "declined" in event.text for event in events)


def test_notices_hold_no_secret(monkeypatch):
    monkeypatch.setattr(_loop._plugins, "prepare", lambda session: [f"loaded with {KEY}"])
    session = session_with([Message("assistant", [], stop_reason="refusal", error=f"not with {KEY}")])
    notices = [event.text for event in play(session) if event.type == "notice"]
    assert len(notices) == 2 and KEY not in str(notices)
    assert notices[0].startswith("loaded with ") and "declined to answer: not with " in notices[1]


def test_unknown_tool_and_bad_json_are_results():
    call = ToolCall("c1", "python", {}, error="the arguments are not valid JSON")
    model = fake([{"name": "nope"}, Message("assistant", [call], stop_reason="tool_use"), "ok"])
    session = session_with(model)
    play(session)
    assert session.status == "done"
    assert "Tool nope not found" in said(model.requests[1])[-1]
    assert "not valid JSON" in said(model.requests[2])[-1]


def test_passing_errors_are_tried_again(no_waits):
    model = fake([failure("HTTP 529: overloaded"), failure("HTTP 529: overloaded"), "ok"])
    session = session_with(model)
    retries = [(event.attempt, event.delay) for event in play(session) if event.type == "retry"]
    assert session.status == "done" and retries == [(1, 2.0), (2, 4.0)] and no_waits == [2.0, 4.0]
    assert all(message.stop_reason != "error" for message in model.requests[2].messages)


def test_third_failure_ends_the_run(no_waits):
    model = fake([failure("HTTP 529: overloaded")])
    session = session_with(model)
    play(session)
    assert len(model.requests) == 3 and session.status == "error"
    assert isinstance(session.error, ProviderError) and session.error.session is session
    assert session.reason == "The model call failed: HTTP 529: overloaded"


@pytest.mark.parametrize("text", ["HTTP 401: bad key", "HTTP 429: insufficient_quota"])
def test_final_errors_are_not_tried_again(text):
    model = fake([failure(text)])
    session = session_with(model)
    play(session)
    assert len(model.requests) == 1 and session.status == "error"


@pytest.mark.parametrize(
    ("text", "hint"),
    [
        ("HTTP 401: Invalid client id or secret", 'pyptr.setup("fake")'),
        ("HTTP 403: Invalid Client Id", 'pyptr.setup("fake")'),
        ("HTTP 400: The provided model identifier is invalid. (request 1)", 'pyptr.models("fake")'),
        ("HTTP 404 not_found_error: model: claude-nonesuch", 'pyptr.models("fake")'),
        ("HTTP 400: messages: text content blocks must be non-empty", None),
    ],
)
def test_a_final_error_says_what_to_do(text, hint):
    session = session_with(fake([failure(text)]))
    play(session)
    assert session.reason == f"The model call failed: {text}"
    assert hint in session.error.hint if hint else session.error.hint is None


def test_a_failed_call_shows_no_inner_frames():
    with pytest.raises(ProviderError) as caught:
        peter("Go", ns={}, model=fake([failure("HTTP 401: bad key")]))
    assert "_loop.py" not in {entry.path.name for entry in caught.traceback}


def test_cancel_ends_the_wait_between_two_tries():
    session = session_with([failure("HTTP 529: overloaded")])
    session.on("retry", lambda event: session.cancel())
    play(session)
    assert session.status == "aborted"


@pytest.mark.parametrize("stop", ["error", "length"])
def test_too_long_is_compacted_once(monkeypatch, stop):
    from pyptr import _compact

    text = "model_context_window_exceeded" if stop == "length" else "prompt is too long: 1 > 0"
    reasons = []

    def compact(run, *, reason="auto", focus=None):
        reasons.append(reason)
        run.session.messages.append(Message("user", [Text("summary")], meta={"kind": "summary", "first_kept": 0}))

    monkeypatch.setattr(_compact, "compact", compact)
    session = session_with([failure(text, stop), "ok"])
    play(session)
    assert session.status == "done" and reasons == ["overflow"]
    session = session_with([failure(text, stop)])
    play(session)
    assert session.status == "error" and "still too large after one compaction and retry" in session.reason
    assert reasons == ["overflow"] * 2


def test_compaction_when_due(monkeypatch):
    from pyptr import _compact

    due, reasons = iter([False, True, False]), []
    monkeypatch.setattr(_compact, "due", lambda run: next(due))
    monkeypatch.setattr(
        _compact, "compact", lambda run, reason, focus=None: reasons.append((reason, _loop.current_run() is run))
    )
    play(session_with([code("1"), "ok"]))
    assert reasons == [("auto", True)]


def test_compact_of_a_session_that_rests(monkeypatch):
    from pyptr import _compact

    reasons = []
    monkeypatch.setattr(_compact, "compact", lambda run, reason, focus=None: reasons.append(reason))
    session = session_with(["ok"])
    play(session)
    session.compact()
    assert reasons == ["user"] and session.status == "done" and session._run is None


def test_real_compaction_survives_resume():
    from pyptr import _store

    session = session_with(["word " * 60_000, "second answer", "the summary", "third"])
    play(session, "first")
    play(session, "second")
    session.compact()
    assert session.messages[-1].meta["kind"] == "summary"
    play(session, "third")
    assert session.text == "third"
    stored = _store.read(session.file)
    assert [message.text for message in stored.messages] == [message.text for message in session.messages]
    assert stored.starts == session._starts and stored.messages[-3].meta == session.messages[-3].meta


def test_blocked_when_nobody_can_answer(isolated):
    with _config.override(noninteractive_ask="stop"):
        session = session_with([code("open('a.txt', 'w').close()"), "ok"], mode="manual")
        play(session)
    assert session.status == "blocked" and isinstance(session.error, PermissionDenied)
    assert session.error.session is session and not (isolated / "a.txt").exists()
    assert "a.txt" in str(session.error)  # what needed approval


def test_tool_that_ends_the_run():
    model = fake([{"name": "end"}])
    session = session_with(model, tools=[tool("end", lambda run: ToolResult([Text("bye")], terminate=True))])
    play(session)
    assert session.status == "done" and len(model.requests) == 1


def test_current_run_only_while_code_runs():
    seen = []
    look = tool("look", lambda run: seen.append(_loop.current_run() is run))
    play(session_with([{"name": "look"}, "ok"], tools=[look]))
    assert seen == [True] and _loop.current_run() is None


def test_returns_is_asked_for_once():
    model = fake("It is 3.")
    session = session_with(model, returns=int)
    play(session)
    assert "peter.ret(x)" in said(model.requests[0])[0]
    assert len(model.requests) == 2 and "peter.ret()" in said(model.requests[1])[-1]
    assert session.status == "done" and session.value is None


def test_secrets_do_not_reach_the_reader_in_pieces():
    session = session_with([f"The key is {KEY[:20]} and\n{KEY} there."])
    shown = "".join(event.delta for event in play(session) if event.type == "text")
    assert KEY not in shown and "[secret:" in shown


def test_a_secret_in_the_prompt():
    model = fake("ok")
    session = session_with(model)
    notices = [event.text for event in play(session, f"use {KEY}") if event.type == "notice"]
    assert KEY not in str(model.requests[0]) and notices == [_loop.SECRET_TEXT]


def test_a_secret_in_the_prompt_can_be_asked_about(person):
    person.answers = ["no"]
    model = fake("ok")
    session = session_with(model)
    with _config.override(prompt_secrets="ask"), pytest.raises(PermissionDenied):
        play(session, f"use {KEY}")
    assert not model.requests and session.turns == 0


def test_usage_without_a_price_is_unknown():
    reply = Message("assistant", [Text("ok")], stop_reason="stop", usage=Usage(input=10, output=5))
    session = session_with(without_prices(fake([reply])))
    play(session)
    assert session.cost is None and session.usage.rows[0].provider == "fake"


class Faulty:
    name = "faulty"

    def __init__(self, stream):
        self.stream = stream

    def models(self):
        return [ModelInfo("faulty", "m", context_window=200_000, local=True, price_in=0.0, price_out=0.0)]


def test_provider_that_raises():
    def stream(request):
        yield Delta("text", "half")
        raise ValueError("boom")

    session = session_with(Faulty(stream))
    play(session)
    assert session.status == "error" and "ValueError: boom" in session.reason
    assert session.messages[-1].text == "half"


def test_provider_that_ends_without_a_message():
    session = session_with(Faulty(lambda request: iter(())))
    play(session)
    assert session.status == "error" and "without a message" in session.reason


class Route(Faulty):
    """A route that runs the model's calls itself, as the Claude Code one does."""

    runs_tools = True

    def __init__(self, codes, error=None):
        self.codes, self.error, self.closed, self.requests = codes, error, False, []
        super().__init__(self._stream)

    def _stream(self, request):
        self.requests.append(request)
        try:
            for n, text in enumerate(self.codes):
                call = ToolCall(f"c{n}", "python", {"code": text})
                yield Message("assistant", [call], "faulty", "m", stop_reason="tool_use")
                result = request.options["call_tool"](call)
                yield Message("tool", list(result.content), tool_call_id=call.id, tool_name=call.name)
            if self.error:
                raise self.error
            request.options["notice"]("told once")
            yield Delta("text", "all done")
            usage = Usage(input=1, output=1, cost=0.25)
            yield Message("assistant", [Text("all done")], "faulty", "m", stop_reason="stop", usage=usage)
        finally:
            self.closed = True


def test_route_that_runs_its_own_loop():
    route = Route(["x = 1", "x += 1"])
    session = session_with(route)
    events = play(session)
    assert session.status == "done" and session.ns["x"] == 2 and session.text == "all done"
    assert [message.role for message in session.messages] == ["user", *["assistant", "tool"] * 2, "assistant"]
    assert len(route.requests) == 1 and session.turns == 1
    assert [event.text for event in events if event.type == "notice"] == ["told once"]


def test_usage_of_such_a_route():
    """It tells the counts of all its steps with its last message. What nobody tells stays unknown."""
    session = session_with(Route(["x = 1", "x += 1"]))
    play(session)
    total = session.usage.totals()
    assert (total.input, total.output, total.cost, len(session.usage.rows)) == (1, 1, 0.25, 3)
    broken = session_with(Route(["x = 1"], ProviderError("gone")))
    play(broken)
    assert broken.usage.totals().output is None


def test_a_budget_stops_such_a_route_between_steps():
    route = Route(["x = 1", "x += 1", "x += 1"])
    session = session_with(route, budget={"turns": 2})
    play(session)
    assert session.status == "budget" and session.ns["x"] == 2 and route.closed


@pytest.mark.parametrize("shown", [True, False])
def test_a_call_that_ctrl_c_ends_on_such_a_route_is_kept(shown):
    """The CLI asks for a call while the message that holds it is still arriving."""
    call = ToolCall("c1", "python", {"code": "raise KeyboardInterrupt"})

    def stream(request):
        yield Delta("text", "Let me see.")
        if shown:
            yield Message("assistant", [Text("Let me see."), call], "faulty", "m", stop_reason="tool_use")
        request.options["call_tool"](call)

    route = Route([])
    route.stream = stream
    session = session_with(route)
    with pytest.raises(KeyboardInterrupt):
        play(session)
    assert [m.role for m in session.messages] == ["user", "assistant", "tool"] and session.status == "aborted"
    assert session.messages[1].tool_calls == [call] and session.messages[1].text == "Let me see."
    assert "nterrupt" in session.messages[2].text and session.messages[2].is_error


def test_such_a_route_needs_no_list_of_models():
    route = Route([])
    route.models = lambda: [ModelInfo("faulty", "m")]
    _config.set_consent("faulty")
    assert not [event for event in play(session_with(route)) if event.type == "notice" and "list of" in event.text]


def test_max_turns_on_such_a_route():
    route = Route(["x = 1", "x += 1", "x += 1"])
    session = session_with(route, max_turns=2)
    play(session)
    assert session.status == "max_turns" and session.ns["x"] == 2 and route.closed


def test_such_a_route_that_loses_its_login():
    session = session_with(Route(["x = 1"], SetupError("Not signed in.")))
    play(session)
    assert session.status == "error" and isinstance(session.error, SetupError) and session.ns["x"] == 1


def test_a_record_to_return_comes_with_its_fields():
    @dataclass
    class Summary:
        count: int
        mean: float = 0.0

    model = fake([code("peter.ret(Summary(3))"), "Done."])
    session = session_with(model, returns=Summary)
    session.ns |= {"Summary": Summary, "peter": peter}
    play(session)
    assert session.value == Summary(3)
    told = session.messages[0].text
    assert "It has to be of this type: the user's class Summary(count: 'int', mean: 'float' = 0.0)." in told


# ---------------------------------------------------------------- before the run


@pytest.fixture
def remote():
    """A provider elsewhere, which needs consent."""
    model = fake("hello", name="faraway")
    info = model.models()[0]
    info.local = False
    model.models = lambda: [info]
    return model


def test_consent_is_needed(remote):
    with pytest.raises(SetupError, match="pyptr setup faraway --ack"):
        play(session_with(remote))
    assert not remote.requests


def test_consent_is_asked_once(remote, person):
    person.answers = ["yes"]
    play(session_with(remote))
    play(session_with(remote))
    assert len(remote.requests) == 2 and len(person.asked) == 1 and _config.consent("faraway")


def test_consent_refused(remote, person):
    person.answers = ["no"]
    with pytest.raises(SetupError, match="Nothing was sent"):
        play(session_with(remote))
    assert not remote.requests and not _config.consent("faraway")


def test_setup_when_no_model_is_ready(monkeypatch, person):
    from pyptr import _setup

    ready = []
    real = _providers.resolve

    def resolve(ref=None, *, kind="chat", **how):
        if ref is None and not ready:
            raise SetupError("No model is set up.")
        return real(fake("hi") if ref is None else ref, kind=kind)

    monkeypatch.setattr(_providers, "resolve", resolve)
    monkeypatch.setattr(_setup, "setup", lambda *args, **kwargs: ready.append(1) or True)
    session = new_session(ns={})
    play(session)
    assert ready == [1] and session.text == "hi"


def test_approval_goes_to_the_person(person):
    person.answers = [Answer(True), Answer(False, text="keep it")]
    model = fake([code("x = 1\nopen('a.txt', 'w').close()"), code("open('b.txt', 'w').close()"), "ok"])
    session = session_with(model, mode="manual")
    play(session)
    assert len(person.asked) == 2 and session.ns["x"] == 1
    assert "keep it" in said(model.requests[2])[-1]


def test_the_time_of_a_call_leaves_out_the_question(person, monkeypatch):
    person.approve = lambda request: time.sleep(0.5) or Answer(True)
    session = session_with([code("open('a.txt', 'w').close()"), "ok"], mode="manual")
    [ended] = [event for event in play(session) if event.type == "tool_end"]
    assert ended.elapsed < 0.4 and not ended.result.is_error


def test_an_error_of_a_helper_in_plan_mode_is_its_own():
    """Its traceback reads the source files of pyptr, which plan mode would refuse to the code."""
    session = session_with([code("peter.read('none.txt')"), "ok"], mode="plan")
    play(session)
    assert "none.txt" in session.messages[-2].text and "Denied" not in session.messages[-2].text


def test_a_listener_answers_an_approval(isolated):
    session = session_with(
        [code("open('a.txt', 'w').close()"), code("open('b.txt', 'w').close()"), "ok"], mode="manual"
    )
    answers = [{"decision": "allow"}, {"decision": "deny", "reason": "not b"}]
    session.on("permission_request", lambda event: answers.pop(0))
    play(session)
    assert (isolated / "a.txt").exists() and not (isolated / "b.txt").exists()
    assert "not b" in session.messages[-2].text


def test_a_listener_changes_or_stops_what_is_sent():
    model = fake("ok")
    session = session_with(model)
    session.on("input", lambda event: {"text": event.text.replace("Ann", "P1")})
    play(session, "Compare Ann with Bob.")
    assert said(model.requests[0])[-1].endswith("Compare P1 with Bob.") and "Ann" not in session.messages[0].text
    off = session.on(
        "input", lambda event: {"decision": "block", "reason": "it names a person"} if "Bob" in event.text else None
    )
    play(session, "And Bob?")
    assert (session.status, session.reason) == ("blocked", "Nothing was sent: it names a person")
    assert len(model.requests) == 1 and len(session.messages) == 2
    off()
    session.on("input", lambda event: 1 / 0)
    play(session, "Go on.")
    assert session.status == "blocked" and "ZeroDivisionError" in session.reason and len(model.requests) == 1


def test_nothing_to_run():
    with pytest.raises(ConfigError, match="nothing to run"):
        play(session_with("ok"), None)


def test_budget_error_is_raised_by_the_call():
    with pytest.raises(BudgetExceeded) as caught:
        peter("go", ns={}, model=fake([code("1"), "ok"]), budget={"turns": 1})
    assert caught.value.session.status == "budget"


def test_a_run_never_starts_when_only_a_recording_may_answer():
    model = fake("ok")
    with _config.override(replay="replay"):
        with pytest.raises(ReplayError, match="no recorded answer"):
            play(session_with(model))
        with pytest.raises(ReplayError):
            peter.stream("go", ns={}, model=model)
        s = peter("go", ns={}, model=model, run=False)
        with pytest.raises(ReplayError):
            s.wait()
        assert not model.requests
        assert list(peter.stream("go", ns={}, model=model, replay="live"))[-1].status == "done"
        nested = fake([code("t = peter('sub').text"), "from below", "ok"])  # code of a live run may ask too
        assert peter("go", ns={}, model=nested, replay="live").ns.get("t") == "from below"
    assert s.wait().status == "done"  # nothing was lost


def test_secrets_in_messages_of_agents_and_extensions():
    model = fake([code("1"), "ok"])
    session = session_with(model)
    heard = []
    session.on("queue", lambda event: heard.append(event.text))
    session.on("tool_end", lambda event: session.put(Input("agent_report", f"found {KEY}", name="alpha")))
    play(session)
    assert "found [secret:" in said(model.requests[1])[-1] and KEY not in str(model.requests) + str(heard)


def test_code_cannot_use_a_session_with_a_looser_mode():
    seen = []
    look = tool("look", lambda run: seen.append(run.guard.mode))
    loose = session_with([{"name": "look"}, "done", {"name": "look"}, "done"], mode="yolo", tools=[look])
    peter("go", ns={"loose": loose}, model=fake([code("_ = loose('do it')"), "ok"]), mode="auto")
    play(loose)
    assert seen == ["auto", "yolo"] and loose.mode == "yolo"


# ---------------------------------------------------------------- what a person is told


def notices(events):
    return [event.data["text"] for event in events if event.type == "notice"]


def test_a_thinking_level_that_is_replaced(monkeypatch):
    from pyptr._providers import _catalog

    model = fake("ok")
    monkeypatch.setattr(_catalog, "level", lambda model, level: "low")
    session = session_with(model, thinking="minimal")
    (told,) = notices(play(session))
    assert "minimal" in told and "low" in told
    assert not notices(play(session)) and not notices(play(session_with(fake("ok"), thinking="low")))


def test_a_value_that_never_came():
    session = session_with(lambda request: "done", returns=int)
    (told,) = notices(play(session))
    assert "int" in told and session.value is None and session.status == "done"
    ns = {"peter": peter}
    session = session_with([code("peter.ret('x')"), "done", "done", "done"], ns, returns=int)
    assert any("does not fit" in text for text in notices(play(session)))
    assert not notices(play(session_with([code("peter.ret(1)"), "ok"], ns, returns=int)))


def test_a_mode_that_changes_during_the_run():
    model = fake([code("1"), code("2"), "ok"])
    session = session_with(model)
    session.on("tool_end", lambda event: setattr(session, "mode", "manual"))
    play(session)
    texts = [said(request) for request in model.requests]
    assert not any("<mode" in text for text in texts[0][1:])
    assert "manual" in texts[1][-1] and texts[2].count(texts[1][-1]) == 1


# ---------------------------------------------------------------- skills and plugins of an ordinary call


def test_a_skill_of_a_call(isolated, monkeypatch):
    from pyptr import _registry

    monkeypatch.setattr(_registry, "tables", dict(_registry.tables))  # the agent below is for this test
    _config.trust()
    folder = isolated / ".agents/skills/units"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: units\ndescription: Units.\n---\nAlways use SI units.\n")
    model = fake("ok")
    session = peter("go", ns={}, model=model, skills="units")
    assert "Always use SI units." in str(model.requests[0]) and session.status == "done"
    model = fake("ok")
    peter("go", ns={}, model=model, agents=pyptr.agent("k", skills="units"))
    assert "Always use SI units." in str(model.requests[0])
    for name in ("skills", "plugins"):
        model = fake("ok")
        with pytest.raises(ConfigError, match="nope"):
            peter("go", ns={}, model=model, **{name: "nope"})
        assert not model.requests


# ---------------------------------------------------------------- one call without a model


def run_call(session, text, **how):
    return _loop.run_call(session, ToolCall("c1", "python", {"code": text}), "From outside.", **how)


def test_a_call_without_a_model():
    from pyptr import _store

    model = fake("After.")
    session = session_with(model)
    result = run_call(session, "x = 1\nx + 1")
    assert not result.is_error and "2" in str(result.content) and session.ns["x"] == 1 and session.status == "done"
    assert run_call(session, "1 / 0").is_error and session.turns == 1
    play(session, "What was it?")
    assert "From outside." in str(model.requests[0].messages) and session.turns == 2
    assert [m.text for m in _store.read(session.file).messages] == [m.text for m in session.messages]
    session.rewind(0)
    assert "x" not in session.ns and not session.messages


def test_a_call_without_a_model_in_another_mode():
    session = session_with("ok")
    assert run_call(session, "open('a.txt', 'w').close()", mode="plan").is_error
    assert session.mode != "plan" and not run_call(session, "y = 2").is_error


def test_a_call_without_a_model_that_is_stopped():
    session = session_with("ok")
    assert run_call(session, "import time\nwhile True: time.sleep(0.01)", timeout=0.2).is_error
    assert run_call(session, "raise KeyboardInterrupt").is_error and session.status == "done"
    assert not run_call(session, "z = 3").is_error and session.ns["z"] == 3


def test_a_call_without_a_model_ends_the_redo():
    session = session_with([code("a = 1"), "one", "two"])
    play(session)
    play(session)
    session.rewind(-1)
    run_call(session, "b = 1")
    size = len(session.messages)
    session.redo()
    assert len(session.messages) == size and session.ns["b"] == 1


def test_a_call_without_a_model_waits_its_turn():
    session = session_with("ok")
    session._run = object()
    with pytest.raises(ConfigError, match="is running"):
        run_call(session, "a = 1")
    session._run = None
    assert run_call(session, "a = 1").is_error is False
