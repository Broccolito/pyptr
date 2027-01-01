"""The agent loop: statuses, steering, limits, retries, compaction, tools and routes that run their own loop."""

from __future__ import annotations

import os
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from typing import NotRequired, Required, TypedDict

import pytest

import pyptr
from pyptr import _config, _loop, _providers, _types
from pyptr._errors import (
    BudgetExceeded,
    ConfigError,
    MaxTurns,
    NobodyToAsk,
    PermissionDenied,
    ProviderError,
    ReplayError,
    SetupError,
)
from pyptr._gateway import peter
from pyptr._providers.fake import fake
from pyptr._session import Input, new_session
from pyptr._tools.members import AskThrough
from pyptr._types import Answer, Delta, Image, Message, ModelInfo, Text, Thinking, ToolCall, ToolResult, Usage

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
    assert session.reason == "The run stopped after its maximum number of model requests (1)."
    assert [item.text for item in session._queue] == ["later"]
    assert events[-1].type == "run_end" and events[-1].status == "max_turns"


def test_what_max_turns_says_to_run_works():
    with pytest.raises(MaxTurns) as caught:
        peter("Go", ns={}, model=fake([code("1"), "Done."]), max_turns=1)
    line = caught.value.hint.partition(": ")[2].partition(". To allow")[0]
    assert line == 'pyptr.last()("Go on")' and eval(line, {"pyptr": pyptr}).text == "Done."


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
    notices = [(event.level, event.text) for event in play(session) if event.type == "notice"]
    assert session.status == "done"
    assert notices == [
        (
            "warn",
            "The cost budget of this call ($0.5000) is not enforced: fake/scripted has no prices, so its cost is "
            "unknown; tokens and turns limits still apply.",
        )
    ]
    assert not [event for event in play(session) if event.type == "notice"]


def test_a_route_that_tells_its_cost_last_says_that_the_budget_comes_too_late():
    session = session_with(without_prices(Route([])), budget={"cost": 0.5})
    texts = [event.text for _ in range(2) for event in play(session) if event.type == "notice"]
    assert session.cost == 0.5 and [text for text in texts if text != "told once"] == [
        "The cost budget of this call ($0.5000) cannot stop it halfway: faulty/m reports a cost only after the answer, "
        "if at all. Limits on tokens and turns still apply."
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


def test_a_stop_before_the_first_word_ends_the_prompt():
    """Else the model finds two prompts in a row and answers both."""
    model = fake("Second.")
    answer, seen = model.stream, []

    def stream(request):
        seen.append([message.role for message in request.messages])
        if len(seen) == 1:
            raise KeyboardInterrupt
        yield from answer(request)

    model.stream = stream
    session = session_with(model)
    with pytest.raises(KeyboardInterrupt):
        play(session)
    assert session.messages[-1].stop_reason == "aborted" and session.usage.rows == []
    session("Another")
    assert seen[-1] == ["user", "assistant", "user"] and session.text == "Second."


@pytest.mark.parametrize("closed", [False, True])
def test_a_stop_while_the_run_waits_to_ask_again_ends_the_prompt(closed):
    model = fake([failure("HTTP 503: overloaded"), "Second."])
    session = session_with(model)
    session.put(Input("prompt", "go"))
    events = _loop.run(session)
    next(event for event in events if event.type == "retry")
    if closed:
        events.close()
    else:
        session.cancel()
        list(events)
    assert session.status == "aborted" and session.messages[-1].stop_reason == "aborted"
    session("Another")
    assert [message.role for message in model.requests[-1].messages] == ["user", "assistant", "user"]


@pytest.mark.parametrize("end", [KeyboardInterrupt, ValueError])
def test_the_end_of_a_text_that_breaks_off_is_shown_before_the_message(end):
    """The last word is held back, because it may be the start of a secret."""

    def stream(request):
        yield Delta("text", "one tw")
        raise end

    session, seen = session_with(Faulty(stream)), []
    session.on("text", lambda event: seen.append(event.data["delta"]))
    session.on("message", lambda event: seen.append(event.data["message"].text))
    with pytest.raises(KeyboardInterrupt) if end is KeyboardInterrupt else nullcontext():
        play(session)
    assert seen == ["one ", "tw", "one tw"]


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


@pytest.mark.parametrize("content", [[], [Thinking("hm")]])
@pytest.mark.parametrize("stop", ["stop", "tool_use"])
def test_a_reply_with_no_text_and_no_call_is_told(content, stop):
    events = play(session_with([Message("assistant", content, stop_reason=stop)]))
    assert [event.text for event in events if event.type == "notice"] == [_loop.EMPTY_TEXT]
    assert events[-1].status == "done"


def test_a_model_that_says_nothing_after_the_value_is_done():
    empty = Message("assistant", [], stop_reason="stop")
    session = session_with([code("peter.ret(3)"), empty], {"peter": peter}, returns=int)
    assert not [event.text for event in play(session) if event.type == "notice"] and session.value == 3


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


@pytest.mark.parametrize(
    ("text", "told", "requests"),
    [
        ("peer closed connection", True, 3),
        ("The provider's reply ended before it was complete.", True, 3),
        ("HTTP 503: overloaded", False, 1),
        ("HTTP 400: max_tokens must be at least 500", False, 1),
        ("HTTP 429: slow down (the server asks to wait 3600 s)", False, 1),
        ("127.0.0.1 sent nothing for 300 s (idle_timeout).", False, 1),
    ],
)
def test_what_an_adapter_says_about_a_new_try_counts_more_than_the_text(no_waits, text, told, requests):
    broken = failure(text)
    broken.meta["retryable"] = told
    model = fake([broken])
    play(session_with(model))
    assert len(model.requests) == requests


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
        ("HTTP 403: The IP Address is invalid: 192.0.2.7", "does not accept calls from this network"),
        ("HTTP 400: The provided model identifier is invalid. (request 1)", 'pyptr.models("fake")'),
        ("HTTP 404 not_found_error: model: claude-nonesuch", 'pyptr.models("fake")'),
        ("HTTP 400: Invocation of model ID a.b with on-demand throughput isn\u2019t supported.", "bedrock/global.<id>"),
        ("HTTP 400: messages: text content blocks must be non-empty", None),
        ("HTTP 429: insufficient_quota", None),
        ("HTTP 500: no message", 'To try again: pyptr.last()("Go on")'),
        ("HTTP 429: slow down (the server asks to wait 3600 s)", 'To try again: pyptr.last()("Go on")'),
        ("Cannot reach api.example.com: nodename nor servname provided", 'To try again: pyptr.last()("Go on")'),
        ("The provider's reply ended before it was complete.", 'To try again: pyptr.last()("Go on")'),
    ],
)
def test_an_error_says_what_to_do(text, hint):
    broken = failure(text)
    broken.meta["retryable"] = False  # the adapter used up its attempts
    session = session_with(fake([broken]))
    play(session)
    assert session.reason == f"The model call failed: {text}"
    assert hint in session.error.hint if hint else session.error.hint is None
    assert ("this network" in (session.error.hint or "")) == text.startswith("HTTP 403")


def test_what_a_failed_first_request_says_to_run_works():
    broken = failure("HTTP 500: no message")
    broken.meta["retryable"] = False
    model = fake([broken, "Done."])
    with pytest.raises(ProviderError) as caught:
        peter("Fit it", ns={}, model=model)
    line = caught.value.hint.partition(": ")[2]
    assert eval(line, {"pyptr": pyptr}).text == "Done."
    assert [message.content[-1].text for message in model.requests[1].messages] == ["Fit it", "Go on"]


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
    line = session.error.hint.partition(": ")[2].replace("...", "larger")
    larger = fake("Done.")
    assert eval(line, {"pyptr": pyptr, "larger": larger}).text == "Done." and len(larger.requests) == 1


@pytest.mark.parametrize("kind", ["HTTP 429", "throttlingException"])
def test_a_limit_on_the_rate_of_tokens_is_no_full_context(monkeypatch, no_waits, kind):
    from pyptr import _compact

    monkeypatch.setattr(_compact, "compact", lambda *args, **how: pytest.fail("compacted"))
    throttled = failure(f"{kind}: Too many tokens, please wait before trying again.")
    throttled.meta["retryable"] = True
    session = session_with([throttled, "ok"])
    play(session)
    assert session.status == "done" and no_waits == [2.0]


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


def test_the_file_has_the_cost_of_a_manual_compaction_at_once():
    from pyptr import _store

    session = session_with(["word " * 60_000, "second answer", "the summary", "third"])
    play(session, "first")
    play(session, "second")
    session.compact()
    stored = _store.read(session.file)
    assert stored.rows == session.usage.rows and len(stored.rows) == 3
    assert (stored.status, stored.starts) == ("done", session._starts)
    play(session, "third")
    assert _store.read(session.file).rows == session.usage.rows


def test_a_compaction_after_a_failed_run_does_not_tell_the_failure_again():
    session = session_with(["word " * 60_000, "second", failure("HTTP 400: no"), "the summary"])
    for prompt in ("first", "second", "third"):
        play(session, prompt)
    session.compact()
    assert session.status == "error" and session.messages[-1].meta["kind"] == "summary"
    assert session.notebook.read_text("utf-8").count("The run ended: error") == 1


@pytest.mark.parametrize("stepwise", [False, True])
def test_a_wish_to_compact_during_the_last_reply_is_carried_out(stepwise):
    def last(request):
        session.compact("keep x")
        return "third"

    model = fake(["word " * 60_000, "second answer", last, "the summary"])
    session = session_with(model)
    play(session, "first")
    play(session, "second")
    if stepwise:
        session.put(Input("prompt", "third"))
        session.step()
        session.wait()
    else:
        play(session, "third")
    assert session.status == "done" and session.messages[-1].meta["kind"] == "summary"
    assert len(model.requests) == 4 and "keep x" in str(model.requests[-1].messages)


def test_blocked_when_nobody_can_answer(isolated):
    with _config.override(noninteractive_ask="stop"):
        session = session_with([code("open('a.txt', 'w').close()"), "ok"], mode="manual")
        play(session)
    assert session.status == "blocked" and isinstance(session.error, NobodyToAsk)
    assert session.error.session is session and not (isolated / "a.txt").exists()
    assert "a.txt" in str(session.error)  # what needed approval
    assert "pyptr.permissions()" in session.error.hint and "auto" not in session.error.hint  # which may ask too


def test_an_image_that_no_provider_takes_is_a_note():
    svg = tool("draw", lambda run: ToolResult([Text("drawn"), Image(b"<svg/>", "image/svg+xml")]))
    session = session_with([{"name": "draw"}, "ok"], tools=[svg])
    play(session)
    assert session.messages[2].content == [Text("drawn"), Text("[image/svg+xml, 6 bytes, not shown]")]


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


def test_steps_with_returns_end_when_the_value_is_there():
    model = fake([code("peter.ret(3.5)"), "ok", "extra"])
    session = session_with(model, {"peter": peter}, returns=float)
    session.put(Input("prompt", "go"))
    while session.has_work() and len(model.requests) < 5:
        session.step()
    assert (session.status, session.value, len(model.requests)) == ("done", 3.5, 2)


def test_steps_with_returns_ask_once_for_a_value_that_is_missing():
    model = fake("no idea")
    session = session_with(model, returns=float)
    session.put(Input("prompt", "go"))
    while session.has_work() and len(model.requests) < 5:
        session.step()
    assert session.status == "done" and len(model.requests) == 2


def test_a_new_prompt_after_a_step_needs_a_value_of_its_own():
    model = fake([code("peter.ret(1.0)"), "no idea"])
    session = session_with(model, {"peter": peter}, returns=float)
    session.put(Input("prompt", "go"))
    session.step()
    play(session, "and now?")
    assert session.status == "done" and "peter.ret()" in said(model.requests[-1])[-1]


@pytest.mark.parametrize("end", ["while True: time.sleep(0.01)", "raise KeyboardInterrupt"])
def test_sub_agents_on_threads_of_code_that_is_stopped_stop_too(end):
    def busy(request):
        time.sleep(0.01)
        return ToolCall(f"c{len(kid.requests)}", "python", {"code": "1"})

    kid = fake(busy)
    text = f"""
import time
from concurrent.futures import ThreadPoolExecutor
pool = ThreadPoolExecutor(2)
jobs = [pool.submit(peter, f"do {{n}}", model=kid, max_turns=200) for n in range(3)]
while len(kid.requests) < 4: time.sleep(0.01)
{end}
"""
    session = session_with([code(text), "ok"], {"peter": peter, "kid": kid}, timeout=1.0)
    try:
        play(session)
    except KeyboardInterrupt:
        assert session.status == "aborted"
    until = time.monotonic() + 5
    while any(child.status == "running" for child in session.children) and time.monotonic() < until:
        time.sleep(0.01)
    asked = len(kid.requests)
    assert {child.status for child in session.children} == {"aborted"} and asked < 200
    time.sleep(0.1)
    assert len(kid.requests) == asked


def test_a_background_session_of_a_sub_agent_goes_on_when_code_is_stopped():
    release = threading.Event()

    def slow(request):
        release.wait(20)
        return "done"

    kid = fake([code("bg = peter('wait', model=slow, background=True)"), "kid"])
    model = fake([code("peter('start it', model=kid)"), code("raise KeyboardInterrupt")])
    session = session_with(model, {"peter": peter, "kid": kid, "slow": fake(slow)})
    with _config.override(**{"subagents.max_depth": 2}), pytest.raises(KeyboardInterrupt):
        play(session)
    release.set()
    (background,) = session.children[0].children
    assert background.wait(20).text == "done"


def test_events_can_be_read_on_other_threads():
    events = peter.stream("go", ns={}, model=fake([code("1"), "ok"]))
    kinds = []

    def read():
        kinds.append(getattr(next(events, None), "type", None))

    while None not in kinds:
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(5)
        assert not reader.is_alive(), f"it hangs after {kinds[-1]}"
    assert "tool_end" in kinds and kinds[-2] == "run_end"


@pytest.mark.skipif(os.name == "nt", reason="modes of folders are those of POSIX")
def test_a_plan_is_kept_where_only_the_person_can_read_it(isolated):
    before = os.umask(0o022)
    try:
        play(session_with("<proposed_plan>\n# Remove Ann Lee\n</proposed_plan>", mode="plan"))
    finally:
        os.umask(before)
    (kept,) = isolated.glob(".pyptr/plans/*.md")
    assert kept.parent.stat().st_mode & 0o777 == 0o700


def test_the_notice_about_a_kept_plan_names_it_from_the_project_folder(isolated):
    events = play(session_with("<proposed_plan>\n# Fit\n</proposed_plan>", mode="plan"))
    (kept,) = isolated.glob(".pyptr/plans/*.md")
    notices = [event.text for event in events if event.type == "notice"]
    assert _loop.PLAN_TEXT.format(kept.relative_to(isolated)) in notices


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
    line = stream.__code__.co_firstlineno + 2
    assert session.error.message == f"The model call failed: ValueError: boom (test_loop.py, line {line})"


def test_the_line_of_an_error_in_a_provider_is_no_http_status(no_waits):
    calls = []

    def stream(request):
        calls.append(1)
        exec(compile("\n" * 502 + "raise ValueError('no')", "mine.py", "exec"))
        yield

    session = session_with(Faulty(stream))
    play(session)
    assert "(mine.py, line 503)" in session.reason and len(calls) == 1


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


def test_the_text_before_a_call_is_shown_before_it():
    """The end of a text is held back, as it may begin a secret, and such a route runs the call before its message."""

    def stream(request):
        yield Delta("text", "It is viability / 100.")
        call = ToolCall("c", "python", {"code": "1"})
        result = request.options["call_tool"](call)
        yield Message("assistant", [Text("It is viability / 100."), call], "faulty", "m", stop_reason="tool_use")
        yield Message("tool", list(result.content), tool_call_id="c", tool_name="python")
        yield Message("assistant", [Text("ok")], "faulty", "m", stop_reason="stop")

    route = Route([])
    route.stream = stream
    events = play(session_with(route))
    seen = [event.data.get("delta", event.type) for event in events if event.type in ("text", "tool_start")]
    start = seen.index("tool_start")
    assert "".join(seen[:start]) == "It is viability / 100." and seen[start:] == ["tool_start"]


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


class Fit(TypedDict):
    slope: float
    note: NotRequired[str]


class Loose(TypedDict, total=False):
    names: list[str]
    count: Required[int]


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        (Fit, "a dict Fit(slope: float, note: NotRequired[str])"),
        (Loose, "a dict Loose(names: NotRequired[list[str]], count: Required[int])"),
    ],
)
def test_a_typed_dict_to_return_comes_with_its_fields(kind, text):
    session = session_with(["Done."], returns=kind)
    play(session)
    assert f"It has to be of this type: {text}." in session.messages[0].text


@dataclass
class Best:
    count: int


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        (list[Best], "list[{0}.Best], with the user's class Best(count: 'int')"),
        (Best | None, "{0}.Best | None, with the user's class Best(count: 'int')"),
        (
            dict[str, list[Fit] | Best],
            "dict[str, list[{0}.Fit] | {0}.Best], with a dict Fit(slope: float, note: NotRequired[str]) and the user's "
            "class Best(count: 'int')",
        ),
        (list[int], "list[int]"),
    ],
)
def test_records_inside_a_type_to_return_come_with_their_fields(kind, text):
    model = fake(["Done.", "Done."])
    play(session_with(model, returns=kind))
    told = f"it has to be of this type: {text.format(__name__)}."
    assert [told in said(request)[-1].replace("It has", "it has") for request in model.requests] == [True, True]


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


@pytest.mark.parametrize(
    ("local", "hint"),
    [(False, 'To allow it: pyptr.setup("faraway", ack=True)'), (True, "Set local=True on its ModelInfo too.")],
)
def test_the_hint_for_a_provider_defined_in_code(remote, local, hint):
    _providers.register("faraway", lambda: remote, local=local)
    with pytest.raises(SetupError) as caught:
        play(session_with(remote))
    assert caught.value.hint == hint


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


@pytest.mark.parametrize("done", [True, False])
def test_setup_when_no_model_is_ready(monkeypatch, person, done):
    from pyptr import _setup

    ready = []
    real = _providers.resolve
    result = _setup.SetupResult(True, "Lab is ready.\nThe key could not be checked.")

    def resolve(ref=None, *, kind="chat", **how):
        if ref is None and not ready:
            raise SetupError("No model is set up.")
        return real(fake("hi") if ref is None else ref, kind=kind)

    monkeypatch.setattr(_providers, "resolve", resolve)
    monkeypatch.setattr(_setup, "setup", lambda *args, **kwargs: (done and ready.append(1)) or result)
    session = new_session(ns={})
    if done:
        play(session)
        assert ready == [1] and session.text == "hi"
        assert result.message in [event.data["text"] for event in person.events if event.type == "notice"]
    else:  # a provider without a default model, or a System 1 model
        with pytest.raises(SetupError, match=r"could not be checked\.\nNo model is set up"):
            play(session)


def test_a_setup_that_is_not_finished_says_so(monkeypatch, person):
    monkeypatch.setattr("pyptr._providers._cli._search_path", lambda: "")  # no Claude Code and no Codex
    person.answers = ["antropic", ""]
    with pytest.raises(SetupError, match=r"^Cancelled: the setup is not finished\.\nNo model is set up"):
        play(new_session(ns={}))
    again = person.asked[1]  # without the list, which would push it off the screen
    assert "'antropic' is none of these" in again.question and not again.options


def test_a_choice_takes_the_names_that_the_list_in_the_terminal_takes(person):
    ask = AskThrough(person)
    person.answers = ["claude-code", "", "nosuch", "2"]
    options = ["Anthropic (Claude)", "Claude Code", "Codex"]
    assert [ask.choose("Which?", options) for _ in range(3)] == [1, None, 1]
    assert [bool(question.options) for question in person.asked] == [True, True, True, False]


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


@pytest.mark.parametrize("text", ['{"mode": "plan",}', '{"permissions": {"deny": ["write(**)", null]}}'])
def test_no_run_starts_with_settings_that_cannot_be_read(isolated, text):
    (isolated / ".pyptr").mkdir()
    (isolated / ".pyptr/settings.json").write_text(text)
    model = fake("ok")
    with pytest.warns(UserWarning), pytest.raises(ConfigError, match=r"settings\.json"):
        play(session_with(model))
    assert not model.requests


def test_the_prompt_of_a_call_that_could_not_start_is_not_sent_later(tmp_path, monkeypatch):
    model = fake("ok")
    session = session_with(model)
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    with pytest.raises(ConfigError, match="working directory"):
        session("one")
    monkeypatch.chdir(tmp_path)
    session("two")
    assert [message.content[-1].text for message in model.requests[0].messages] == ["two"]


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
        with pytest.raises(ReplayError, match=r"peter\.stream\(\) and a session built with run=False are not"):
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


def test_the_first_live_turn_after_a_replayed_one_has_the_instructions(isolated):
    (isolated / "AGENTS.md").write_text("RULE: always use seed 42")
    _config.trust()
    model = fake(["one", "two"])
    session = session_with(model)
    session._starts.append(0)
    session.messages += [Message("user", [Text("Make a")]), Message("assistant", [Text("Made.")], stop_reason="stop")]
    play(session, "Make b")
    play(session, "Make c")
    first, second = ("\n".join(said(request)) for request in model.requests)
    for text in ("RULE: always use seed 42", "<environment", "<workspace ", "<mode"):
        assert first.count(text) == second.count(text) == 1, text
    assert "resumed" not in second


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


def test_a_call_without_a_model_after_a_compaction_starts_a_turn():
    session = session_with(["word " * 60_000, "second answer", "the summary"])
    play(session, "first")
    play(session, "second")
    session.compact()
    run_call(session, "x = 1")
    assert session.turns == 3 and session.messages[-3].meta["kind"] == "operator"


def test_a_run_that_ended_lets_go_of_the_guard_of_its_code():
    session = session_with([code("1"), "ok"])
    session.put(Input("prompt", "go"))
    run = _loop.Run(session)
    list(run.events())
    assert session.status == "done" and run.guard._call is None
