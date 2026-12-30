"""Compaction: when it starts, what it keeps, what the model reads after it, and what happens when it fails."""

from __future__ import annotations

import math
import threading
from types import SimpleNamespace

import pytest

from pyptr import _compact, _config, _prompt, _providers, _session, _usage
from pyptr._providers.fake import fake
from pyptr._types import (
    Event,
    Image,
    Message,
    ModelInfo,
    Text,
    Thinking,
    Tool,
    ToolCall,
    Usage,
    message_from_json,
)


class Session:
    """The attributes and methods of the contract's Session that the unit uses."""

    def __init__(self, messages=()):
        self.id, self.ns, self.settings, self.state = "s1", {"df": [1, 2]}, {}, {}
        self.messages, self.entries, self.events = list(messages), [], []
        self.kind, self.file, self.notebook, self.parent = "chat", None, None, None
        self.usage = _usage.Ledger()

    def on(self, event, fn, *, matcher=None): ...

    def emit(self, type, **data):
        self.events.append(Event(type, self.id, data=data))

    def append(self, entry):
        self.entries.append(entry)

    def told(self, type):
        return [event for event in self.events if event.type == type]


@pytest.fixture(autouse=True)
def no_catalogs(monkeypatch):
    """Without the skills and agents that pyptr comes with."""
    monkeypatch.setattr(_session, "optional", lambda module, name: None)


def make_run(session, script="## Goal\n- count", *, window=200_000, provider=None):
    provider = provider or fake(script)
    model = provider.models()[0]
    model.context_window = window
    tool = Tool("python", "Run code.", {"type": "object"}, print)
    return SimpleNamespace(
        session=session,
        ui=SimpleNamespace(can_ask=False),
        guard=SimpleNamespace(mode="auto"),
        cancel=threading.Event(),
        provider=provider,
        model=model,
        thinking=None,
        budget=None,
        tools={"python": tool},
        turn=0,
    )


def user(text, kind="prompt"):
    return Message("user", [Text("<mode name='auto'>"), Text(text)], meta={"kind": kind})


def reply(text, tokens=None):
    usage = None if tokens is None else Usage(input=tokens - 10, output=10, cache_read=0, cache_write=0)
    return Message("assistant", [Text(text)], stop_reason="stop", usage=usage)


def step(id, size=100, name="python", **args):
    """A tool call and its result of about `size` tokens."""
    return [
        Message("assistant", [Thinking("so", signature="x"), ToolCall(id, name, args)], stop_reason="tool_use"),
        Message("tool", [Text("word " * size)], tool_call_id=id, tool_name=name),
    ]


def long_session():
    messages = [user("Count the rows"), *step("a", 9000, "read", path="data.csv")]
    messages += [*step("b", 9000, "write", path="out.csv"), *step("c", 9000), reply("There are 32."), user("Plot it")]
    return Session([*messages, *step("d", 9000)])


# ---------------------------------------------------------------- when


@pytest.mark.parametrize(
    ("window", "max_output", "expected"),
    [
        (1_000_000, 64_000, 200_000),
        (200_000, 32_000, 120_000),
        (None, None, 120_000),
        (32_000, 4096, 16_000),  # 19,200, but the reply needs half of a small window at most
        (100_000, 100_000, 50_000),
    ],
)
def test_the_limit(window, max_output, expected):
    assert _compact.limit(ModelInfo("p", "m", context_window=window, max_output=max_output)) == expected


def test_the_limit_follows_the_setting():
    model = ModelInfo("p", "m", context_window=200_000)
    for setting, expected in ((50_000, 50_000), (0.5, 100_000), ([0.9, 30_000], 30_000), (math.inf, math.inf)):
        with _config.override(compact_at=setting):
            assert _compact.limit(model) == expected


def test_due_at_the_limit_and_not_before():
    session = Session([user("a"), reply("b", tokens=119_999)])
    run = make_run(session)
    assert not _compact.due(run)
    session.messages[-1] = reply("b", tokens=120_000)
    assert _compact.due(run)
    with _config.override(compact_at=math.inf):
        assert not _compact.due(run)
    run.provider.runs_tools = True  # Claude Code and Codex keep the conversation themselves
    assert not _compact.due(run)


def test_what_was_added_since_the_last_count_is_estimated():
    session = Session([user("a"), reply("b", tokens=119_000)])
    run = make_run(session)
    assert _compact.context_tokens(run) == 119_000
    session.messages.append(user("word " * 2000))
    assert 121_000 < _compact.context_tokens(run) < 122_000
    assert _compact.due(run)


def test_unknown_counts_are_not_zero():
    session = Session([user("word " * 200_000), reply("b")])
    session.messages[-1].usage = Usage(output=5)
    run = make_run(session)
    assert _compact.context_tokens(run) > 190_000
    failed = Message("assistant", [], stop_reason="error", usage=Usage(input=7, output=0))
    session.messages.append(failed)
    assert _compact.context_tokens(run) > 190_000


def test_due_when_the_images_are_too_many():
    session = Session([Message("user", [Image(b"x")] * 90), reply("b", tokens=1000)])
    run = make_run(session)
    assert not _compact.due(run)
    session.messages.append(Message("user", [Image(b"x")]))
    assert _compact.due(run)


def test_again_only_after_a_fifth_more():
    session = long_session()
    run = make_run(session)
    _compact.compact(run)
    after = session.told("compact")[0].tokens_after
    with _config.override(compact_at=10_000):  # a limit below what is left
        assert after > 10_000 and not _compact.due(run)
        session.messages.append(reply("x", tokens=after + 1999))
        assert not _compact.due(run)
        session.messages[-1] = reply("x", tokens=after + 2000)
        assert _compact.due(run)


def test_a_smaller_model_does_not_wait_for_the_growth_of_a_larger_one():
    session = long_session()
    run = make_run(session, window=1_000_000)
    _compact.compact(run)
    after = session.told("compact")[0].tokens_after
    session.messages.append(reply("x", tokens=after + 5000))
    assert not _compact.due(run)
    run.model.context_window = 32_000
    assert _compact.due(run)


# ---------------------------------------------------------------- how


def test_the_older_part_becomes_a_summary(tmp_path):
    session = long_session()
    session.notebook = tmp_path / "s.ipynb"
    before = list(session.messages)
    run = make_run(session)
    size = _compact.context_tokens(run)
    _compact.compact(run)

    # what is kept: the newest messages that fit in 20,000 tokens, from an assistant message or a prompt on
    assert session.messages[:-1] == before
    [entry] = session.entries
    assert (entry["type"], entry["summary"], entry["tokens_before"]) == ("compact", "## Goal\n- count", size)
    assert before[entry["first_kept"]].tool_calls[0].id == "c"
    assert message_from_json(entry["message"]) == session.messages[-1]

    # what the model that writes it is sent: the conversation as it was, then the request
    asked = run.provider.requests[0]
    assert asked.messages[:-1] == before[: entry["first_kept"]]
    assert asked.messages[-1].text.startswith("<compaction_request>") and asked.max_tokens == 8192
    assert asked.system == _prompt.system_prompt(session) and [t.name for t in asked.tools] == ["python"]
    assert session.usage.rows[0].request_id == "fake-1" and session.told("usage")

    # what the model reads from now on
    sent = _prompt.request(run).messages
    assert sent[1:] == before[entry["first_kept"] :]
    kinds = [_prompt.tag_of(block.text) for block in sent[0].content]
    assert kinds == ["environment", "workspace", "mode", "checkpoint"]
    checkpoint = sent[0].content[-1].text
    assert "<summary>\n## Goal\n- count\n</summary>" in checkpoint
    assert "<user_messages>\n1. Count the rows\n</user_messages>" in checkpoint
    assert "modified: out.csv\nread: data.csv" in checkpoint
    assert f'peter.grep("words", "{tmp_path}/s.ipynb")' in checkpoint
    assert "The latest request" not in checkpoint  # it is among the messages that stay

    [event] = session.told("compact")
    assert event.tokens_before == size and event.tokens_after == _compact.context_tokens(run) < size
    assert event.summary == "## Goal\n- count"


def test_the_latest_request_stays_whole():
    session = Session([user("first " * 3000), *step("a", 9000)])
    session.messages += [Message("user", [Text("<x>"), Text("plot " * 3000), Image(b"png")], meta={"kind": "prompt"})]
    session.messages += [*step("b", 9000), *step("c", 9000), *step("d", 9000)]
    run = make_run(session)
    _compact.compact(run)
    message = session.messages[-1]
    checkpoint = message.content[-2].text
    assert "The latest request was:\n" + ("plot " * 3000).strip() in checkpoint
    assert message.content[-1] == Image(b"png")
    assert "omitted ...]" in checkpoint  # the first one is shortened


def test_many_requests_keep_the_first_and_the_newest():
    texts = [f"request {i} " + "word " * 100 for i in range(100)]
    lines = _compact._requests(texts).split("\n")
    assert lines[0].startswith("1. request 0") and lines[-1].startswith("100. request 99")
    assert "messages omitted)" in lines[1]
    assert _compact._requests([]) == ""


def test_reasoning_in_the_kept_part_is_left_out_where_it_would_be_refused():
    session = long_session()
    run = make_run(session)
    run.provider.record = SimpleNamespace(api="anthropic")
    _prompt.request(run)
    _compact.compact(run)
    session.messages += step("e")
    sent = _prompt.request(run).messages
    calls = {m.tool_calls[0].id: isinstance(m.content[0], Thinking) for m in sent if m.tool_calls}
    assert calls == {"c": False, "d": False, "e": True}


def test_the_type_of_the_result_stays_known_in_a_run():
    def after(reason, returned=False):
        session = long_session()
        session.settings["returns"] = float
        run = make_run(session)
        run.returned = returned
        _compact.compact(run, reason=reason)
        return "peter.ret(x). It has to be of this type: float." in session.messages[-1].text

    assert after("auto") and after("agent") and after("overflow")
    assert not after("user") and not after("auto", returned=True)


def test_the_focus_reaches_the_model_that_writes_the_summary():
    session = long_session()
    run = make_run(session)
    _compact.compact(run, reason="user", focus="the numbers of {fit}")
    asked = run.provider.requests[0].messages[-1].text
    assert asked.endswith("\n" + _compact.FOCUS_TEXT.format("the numbers of {fit}"))
    assert session.told("compact")


def test_compacting_in_the_middle_of_a_call():
    session = long_session()
    [call, result] = step("now")
    session.messages.append(call)  # peter.compact() runs in this call
    run = make_run(session)
    _compact.compact(run, reason="agent")
    session.messages.append(result)
    sent = _prompt.request(run).messages
    assert sent[0].meta["kind"] == "summary" and sent[-2:] == [call, result]


def test_compacting_twice_keeps_what_the_first_one_said():
    session = long_session()
    run = make_run(session, ["first summary", "second summary"])
    _compact.compact(run)
    session.messages += [reply("ok"), user("More"), *step("e", 9000), *step("f", 9000), *step("g", 9000)]
    _compact.compact(run)
    asked = run.provider.requests[1].messages
    assert "first summary" in asked[0].text and asked[0].meta["kind"] == "summary"
    sent = _prompt.request(run).messages
    assert "second summary" in sent[0].text and "first summary" not in sent[0].text
    assert "1. Count the rows\n2. Plot it" in sent[0].text
    assert [m.meta.get("kind") == "summary" for m in sent].count(True) == 1


def test_an_overflow_shows_that_the_window_is_small():
    session = Session([user("Count"), *step("a", 2000), *step("b", 2000), *step("c", 2000), *step("d", 100)])
    run = make_run(session, window=None)  # an unlisted model
    size = _compact.context_tokens(run)
    _compact.compact(run)
    assert session.entries == []  # all of it is less than what is usually kept
    _compact.compact(run, reason="overflow")
    assert session.messages[session.entries[0]["first_kept"]].tool_calls[0].id == "d"
    assert run.provider.requests[0].max_tokens == size // 4
    assert _compact.context_tokens(run) < size / 3


def test_the_summary_is_no_longer_than_the_model_can_write():
    session = long_session()
    run = make_run(session)
    run.model.max_output = 4096
    _compact.compact(run)
    assert run.provider.requests[0].max_tokens == 4096


def test_no_reasoning_is_sent_that_the_service_would_refuse():
    """Tools that changed since the last request, a resumed session, or another model for the summary."""

    def thinks(request):
        return any(isinstance(block, Thinking) for message in request.messages for block in message.content)

    session = long_session()
    run = make_run(session)
    run.provider.record = SimpleNamespace(api="anthropic")
    session.messages, late = [], session.messages
    _prompt.request(run)
    session.messages += late
    _compact.compact(run)
    assert thinks(run.provider.requests[0])

    session = long_session()
    run = make_run(session)
    run.provider.record = SimpleNamespace(api="anthropic")
    _compact.compact(run)  # nothing is known of the requests before
    assert not thinks(run.provider.requests[0])

    session = long_session()
    run = make_run(session)
    with _config.override(small_model="fake/small"):
        writer = run.provider, ModelInfo("fake", "small", context_window=500_000), None
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(_providers, "resolve", lambda ref=None, **kind: writer)
            _compact.compact(run)
    assert run.provider.requests[0].model.id == "small" and not thinks(run.provider.requests[0])


def test_hostile_text_goes_through_unchanged(tmp_path):
    folder = tmp_path / "a {0} b"
    folder.mkdir()
    session = Session([user("{x} %s </checkpoint> \ud83d 北京 {0}"), *step("a", 9000, path=3), *step("b", 9000)])
    session.messages += [*step("c", 9000, "read", path=None), *step("d", 9000)]
    session.notebook = folder / "s.ipynb"
    _compact.compact(make_run(session, "{braces} %d 要約"))
    text = session.messages[-1].content[-1].text
    assert "{braces} %d 要約" in text and "{x} %s <\\/checkpoint>" in text and f"{folder}/s.ipynb" in text


# ---------------------------------------------------------------- when it does not work


def test_an_entry_that_cannot_be_written_changes_nothing():
    session = long_session()
    before = list(session.messages)

    def full(entry):
        raise OSError("disk full")

    session.append = full
    with pytest.raises(OSError, match="disk full"):
        _compact.compact(make_run(session))
    assert session.messages == before


def test_ctrl_c_changes_nothing():
    session = long_session()
    before = list(session.messages)
    run = make_run(session)

    def stream(request):
        raise KeyboardInterrupt

    run.provider.stream = stream
    with pytest.raises(KeyboardInterrupt):
        _compact.compact(run)
    assert unchanged(session, before)


def test_a_provider_that_ends_without_a_reply():
    session = long_session()
    before = list(session.messages)
    run = make_run(session)
    run.provider.stream = lambda request: iter(())
    _compact.compact(run)
    assert unchanged(session, before) and session.told("notice")[-1].text.endswith("StopIteration")


def unchanged(session, before):
    return session.messages == before and session.entries == [] and not session.told("compact")


def test_a_refusal_is_not_asked_again():
    asked = []

    def refuse(request):
        asked.append(request)
        return Message("assistant", [], stop_reason="refusal", error="Not in this context.")  # not a size problem

    session = long_session()
    _compact.compact(make_run(session, refuse))
    assert len(asked) == 1 and "not compacted" in session.told("notice")[-1].text


def test_a_failure_leaves_the_session_as_it_is():
    session = long_session()
    session.messages.append(reply("x", tokens=130_000))
    before = list(session.messages)
    failed = Message("assistant", [], stop_reason="error", error="HTTP 401: no credit")
    run = make_run(session, failed)
    assert _compact.due(run)
    _compact.compact(run)
    assert unchanged(session, before) and len(run.provider.requests) == 1
    assert session.told("notice")[-1].data == {
        "text": "The conversation was not compacted: HTTP 401: no credit",
        "level": "warn",
    }
    assert not _compact.due(run)  # not at once again
    run.provider.stream = lambda request: 1 / 0
    _compact.compact(run)
    assert unchanged(session, before) and "division" in session.told("notice")[-1].text


def test_too_long_to_summarize_is_tried_once_without_the_older_half():
    long = Message("assistant", [], stop_reason="error", error="HTTP 400: prompt is too long: 210000 tokens")
    session = long_session()
    run = make_run(session, [long, "short summary"])
    _compact.compact(run)
    whole, half = run.provider.requests
    assert half.messages[0].text == _compact.LEFT_OUT_TEXT and len(half.messages) < len(whole.messages) + 1
    assert half.messages[1].role != "tool"
    assert not any(isinstance(b, Thinking) for m in half.messages for b in m.content)
    assert session.entries[0]["summary"] == "short summary"

    session = long_session()
    before = list(session.messages)
    run = make_run(session, long)
    _compact.compact(run, reason="overflow")
    assert unchanged(session, before) and len(run.provider.requests) == 2


def test_a_reply_that_is_no_summary_is_asked_for_once_more():
    session = long_session()
    run = make_run(session, [{"name": "python", "args": {}}, "good"])
    _compact.compact(run)
    assert session.entries[0]["summary"] == "good" and len(session.usage.rows) == 2
    session = long_session()
    before = list(session.messages)
    _compact.compact(make_run(session, " "))
    assert unchanged(session, before) and _compact.NO_SUMMARY_TEXT in session.told("notice")[-1].text


def test_a_summary_without_counts_makes_the_total_unknown():
    session = long_session()
    session.usage.add(Usage(input=10, output=5, cost=0.1))
    unknown = Message("assistant", [Text("short summary")], stop_reason="stop")
    run = make_run(session)
    run.model = ModelInfo("p", "m", context_window=200_000)  # the scripted one is free
    run.provider.stream = lambda request: iter([unknown])
    _compact.compact(run)
    assert session.entries[0]["summary"] == "short summary"
    total = session.usage.totals()
    assert (total.input, total.output, total.cost) == (None, None, None) and len(session.told("usage")) == 1


def test_a_stop_ends_it_without_a_word():
    session = long_session()
    before = list(session.messages)
    run = make_run(session)
    run.cancel.set()
    _compact.compact(run)
    assert unchanged(session, before)
    assert [event.text for event in session.told("notice")] == [_compact.START_TEXT]


def test_nothing_to_compact():
    session = Session([user("hello"), reply("hi")])
    run = make_run(session)
    _compact.compact(run)
    assert session.events == []
    _compact.compact(run, reason="user")
    assert session.told("notice")[0].text == _compact.NOTHING_TEXT
    run.provider.runs_tools = True
    _compact.compact(run, reason="user")
    assert "keeps the conversation itself" in session.told("notice")[1].text
    assert run.provider.requests == [] and session.entries == []


def test_the_small_model_writes_it_when_allowed_and_large_enough(monkeypatch):
    small = fake("by the small one", name="small")
    monkeypatch.setattr(_providers, "resolve", lambda ref=None, **kind: (small, small.models()[0], "low"))
    with _config.override(small_model="small/scripted"):
        session = long_session()
        run = make_run(session)
        _compact.compact(run)
        assert session.entries[0]["summary"] == "by the small one" and small.requests[0].thinking == "low"
        monkeypatch.setattr(
            _providers, "resolve", lambda ref=None, **kind: (small, ModelInfo("small", "x", local=False), None)
        )
        assert _compact._writer(run, 1000)[0] is run.provider  # no consent
        _config.set_consent("small")
        assert _compact._writer(run, 1000)[0] is small
        assert _compact._writer(run, 195_000)[0] is run.provider  # it would not fit
