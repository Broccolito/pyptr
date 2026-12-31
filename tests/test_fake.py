"""The scripted provider."""

from __future__ import annotations

import threading

import pytest

from pyptr._errors import ConfigError
from pyptr._gateway import peter
from pyptr._providers import resolve
from pyptr._providers.fake import fake
from pyptr._types import Delta, Image, Message, Request, Text, Thinking, ToolCall, Usage


def ask(provider, *messages, **kw):
    request = Request(provider.models()[0], "You are Peter.", list(messages) or [Message("user", [Text("hi")])], **kw)
    *deltas, message = provider.stream(request)
    assert all(isinstance(d, Delta) for d in deltas)
    return deltas, message


def test_text():
    deltas, message = ask(fake("Two words  and\n more."))
    assert len(deltas) == 4
    assert "".join(d.text for d in deltas) == message.text == "Two words  and\n more."
    assert (message.role, message.stop_reason, message.provider, message.model) == (
        "assistant",
        "stop",
        "fake",
        "scripted",
    )
    assert message.usage.input > 0
    assert message.usage.output > 0
    assert message.usage.cost == 0
    assert ask(fake())[1].text == "Done."


def test_script_items_in_order_and_the_last_repeats():
    provider = fake([{"name": "python", "args": {"code": "x = 1"}}, ToolCall("mine", "read"), "end"])
    messages = [ask(provider)[1] for _ in range(4)]
    assert [m.stop_reason for m in messages] == ["tool_use", "tool_use", "stop", "stop"]
    assert messages[0].tool_calls == [ToolCall("call_1_1", "python", {"code": "x = 1"})]
    assert messages[1].tool_calls[0].id == "mine"
    assert len(provider.requests) == 4


def test_repeated_calls_have_their_own_ids():
    provider = fake({"name": "python"})
    assert ask(provider)[1].tool_calls[0].id != ask(provider)[1].tool_calls[0].id


def test_several_blocks():
    deltas, message = ask(
        fake([[Thinking("hm", signature="s"), "I look.", {"name": "a"}, {"name": "b", "args": {"n": "é"}}]])
    )
    assert [type(b).__name__ for b in message.content] == ["Thinking", "Text", "ToolCall", "ToolCall"]
    assert [c.id for c in message.tool_calls] == ["call_1_3", "call_1_4"]
    assert {(d.kind, d.index) for d in deltas} == {("thinking", 0), ("text", 1), ("tool", 2), ("tool", 3)}
    assert "".join(d.text for d in deltas if d.index == 3) == '{"n": "é"}'


def test_a_message_is_sent_as_it_is():
    scripted = Message("assistant", [Text("half")], stop_reason="error", error="boom", usage=Usage(input=5, cost=0.5))
    message = ask(fake(scripted))[1]
    assert (message.stop_reason, message.error, message.usage.cost, message.provider) == ("error", "boom", 0.5, "fake")
    assert scripted.provider is None


def test_a_function_sees_the_request():
    provider = fake(lambda request: ["ok", {"name": "python"}] if "hi" in request.messages[-1].text else "no")
    assert ask(provider)[1].stop_reason == "tool_use"
    assert ask(provider, Message("user", [Text("bye")]))[1].text == "no"
    assert ask(fake(["one", lambda request: request.system]))[1].text == "one"


def test_requests_are_kept_as_they_were():
    provider = fake("ok")
    messages = [Message("user", [Text("hi"), Image(b"x")])]
    list(provider.stream(Request(provider.models()[0], "", messages)))
    messages.append(Message("user", [Text("later")]))
    assert len(provider.requests[0].messages) == 1


def test_cancel():
    provider = fake("one two three")
    request = Request(provider.models()[0], "", [])
    stream = provider.stream(request)
    assert next(stream).text == "one "
    request.cancel.set()
    (message,) = stream
    assert (message.stop_reason, message.content) == ("aborted", [Text("one ")])


def test_requests_from_many_threads():
    provider = fake([str(i) for i in range(50)])
    texts = []
    threads = [threading.Thread(target=lambda: texts.append(ask(provider)[1].text)) for _ in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(map(int, texts)) == list(range(50))


def test_as_a_model():
    provider = fake("ok", name="mine")
    assert resolve(provider) == (provider, provider.models()[0], None)
    assert provider.models()[0].ref == "mine/scripted"


@pytest.mark.parametrize("bad", [[], [[1.5]]])
def test_bad_scripts(bad):
    with pytest.raises(ConfigError):
        ask(fake(bad))
    with pytest.raises(ConfigError, match="kind"):
        fake(kind="classifier")


# ---------------------------------------------------------------- decisions

YES_NO = {"type": "noul", "instructions": "A dog?"}
CHOICE = {"type": "choice", "instructions": "Which?", "criteria": {"dog": None, "cat": None, "bird": None}}
SCORE = {"type": "score", "instructions": "How bad?", "criteria": ["mild", "moderate", "severe"]}


def decide(script, question, state=None):
    provider = fake(script, kind="decision")
    assert provider.models()[0].kind == "decision"
    reply = provider.decide(state or {"input": "Rex"}, question)
    assert reply["usage"]["input_tokens"] > 0
    return reply["answers"]["answer"]


def test_decisions():
    assert decide(lambda state, question: 0.94 if state["input"] == "Rex" else 0.1, YES_NO) == {
        "type": "noul",
        "noul": 0.94,
    }
    assert decide([0.2, 0.9], YES_NO)["noul"] == 0.2
    assert decide(True, YES_NO)["noul"] == 1
    probabilities = {"dog": 0.9, "cat": 0.05, "bird": 0.05}
    for script in ({**probabilities}, [[0.9, 0.05, 0.05]], lambda s, q: probabilities):
        assert decide(script, CHOICE) == {"type": "choice", "choice": "dog", "probabilities": probabilities}
    assert decide("cat", CHOICE)["choice"] == "cat"
    score = decide([[0.85, 0.10, 0.05]], SCORE)
    assert score["score"] == pytest.approx(0.20)
    assert score["probabilities"] == {"0": 0.85, "1": 0.10, "2": 0.05}
    assert decide(None, YES_NO)["noul"] == 0.5
    assert sum(decide(None, CHOICE)["probabilities"].values()) == pytest.approx(1)


def test_decisions_are_recorded_and_do_not_chat():
    provider = fake(0.5, kind="decision")
    provider.decide({"a": 1}, YES_NO)
    assert provider.requests == [{"state": {"a": 1}, "question": YES_NO}]
    assert ask(provider)[1].stop_reason == "error"


def test_an_answer_that_does_not_fit():
    for answer, question in ((0.9, CHOICE), ([0.5, 0.5], CHOICE), ("horse", CHOICE), ("dog", YES_NO), (None, SCORE)):
        with pytest.raises(ConfigError, match="does not fit a"):
            decide(lambda s, q, answer=answer: answer, question)
    with pytest.raises(ConfigError, match="does not fit a yes or no question"):
        decide("dog", YES_NO)


def test_the_ways_to_script_a_score():
    for script in ([[0.0, 0.0, 1.0]], {"0": 0.0, "1": 0.0, "2": 1.0}, "2"):
        assert decide(script, SCORE) == {"type": "score", "score": 2, "probabilities": {"0": 0, "1": 0, "2": 1}}


# ---------------------------------------------------------------- as a real provider behaves


def test_cancel_after_the_last_piece_is_an_abort():
    provider = fake("one")
    request = Request(provider.models()[0], "", [])
    stream = provider.stream(request)
    next(stream)
    request.cancel.set()
    (message,) = stream
    assert (message.stop_reason, message.text) == ("aborted", "one")


def test_a_half_sent_call_is_not_in_an_aborted_reply():
    provider = fake([["I look.", {"name": "python", "args": {"code": "a = 1"}}]])
    request = Request(provider.models()[0], "", [])
    stream = provider.stream(request)
    while next(stream).kind != "tool":
        pass
    request.cancel.set()
    (message,) = stream
    assert message.content == [Text("I look.")]


def test_changing_a_call_does_not_change_the_script():
    script = ToolCall("", "python", {"code": "x = 1", "deep": {"a": [1]}})
    provider = fake(script)
    first = ask(provider)[1].tool_calls[0]
    first.args["code"] = "changed"
    first.args["deep"]["a"].append(2)
    assert ask(provider)[1].tool_calls[0].args == {"code": "x = 1", "deep": {"a": [1]}}
    assert script == ToolCall("", "python", {"code": "x = 1", "deep": {"a": [1]}})


def test_text_of_any_kind_comes_back_whole():
    for text in ("", " ", "\n\n", "a\u2028b\x00c \ud83d end", "\u00e9\u4e2d\U0001f600 " * 1000):
        deltas, message = ask(fake(text))
        assert "".join(d.text for d in deltas) == message.text == text


def test_a_list_of_decisions_goes_to_the_inputs_in_order(isolated):
    chances = [i / 100 for i in range(100)]
    assert peter("Is it?", range(100), model=fake(chances, kind="decision")).prob == chances
