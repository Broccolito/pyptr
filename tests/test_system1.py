"""System 1: values, inputs, wire formats, emulation, uncertainty, batches and the cache."""

from __future__ import annotations

import base64
import copy
import enum
import hashlib
import json
import os
import pickle
import signal
import subprocess
import sys
import threading
import warnings
from contextlib import nullcontext
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Literal

import numpy as np
import pandas as pd
import polars as pl
import pytest

import pyptr
from pyptr import _config, _describe, _gate, _lane, _providers, _redact
from pyptr import _system1 as s1
from pyptr._errors import (
    BudgetExceeded,
    ConfigError,
    NoAnswerError,
    ProviderError,
    ReplayError,
    SetupError,
)
from pyptr._providers import openai
from pyptr._providers.fake import fake
from pyptr._types import Image, Message, ModelInfo, Request, Text, Usage
from pyptr._usage import Ledger

ANIMALS = ["dog", "cat", "other"]


@pytest.fixture(autouse=True)
def neighbours(monkeypatch):
    """Stand-ins for the units this one calls."""
    monkeypatch.setitem(sys.modules, "pyptr._gate", SimpleNamespace(trusted=nullcontext))
    monkeypatch.setitem(
        sys.modules, "pyptr._describe", SimpleNamespace(describe=lambda x, budget=150: f"<{type(x).__name__}>")
    )
    monkeypatch.setattr(s1.cache, "_memory", {})
    monkeypatch.setattr(s1, "_told", set())


def ask(question, *data, model=None, session=None, named=None, **options):
    names = ("choices", "levels", "threshold", "min_confidence", "uncertain", "returns")
    given = {name: options.pop(name, None) for name in names}
    more = {name: options.pop(name) for name in ("images", "allow") if name in options}
    assert not options
    return s1.decide(question, data, named or {}, model=model, session=session, **given, **more)


def by_text(chances, label="input"):
    """A fake that answers by the text of the input."""
    return fake(lambda state, question: chances[state[label]], kind="decision")


def always(*chances):
    """A fake that gives these probabilities every time."""
    return fake(lambda state, question: chances, kind="decision")


class Session:
    def __init__(self, budget=None, parent=None):
        self.usage, self.settings, self.events = Ledger(parent), {"budget": budget} if budget else {}, []

    def emit(self, type, **data):
        self.events.append((type, data))
        return []


# ---------------------------------------------------------------- a server


@pytest.fixture
def server():
    """A System 1 server. `answer(body)` gives (status, reply); `tags` is what Ollama has installed."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            with web.lock:
                web.seen.append(SimpleNamespace(path=self.path, headers=dict(self.headers), body=body))
            self.reply(*web.answer(body))

        def do_GET(self):
            self.reply(200, {"models": web.tags})

        def reply(self, status, body, headers=None):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    web.daemon_threads = True
    web.handle_error = lambda *args: None
    web.lock, web.seen = threading.Lock(), []
    web.url = f"http://127.0.0.1:{web.server_address[1]}"
    web.tags = [{"name": "clef-flash:latest", "digest": "aaa"}, {"name": "qwen:latest", "digest": "bbb"}]
    web.answer = lambda body: (200, yes(0.94))
    threading.Thread(target=web.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield web
    web.shutdown()
    web.server_close()


@pytest.fixture
def jev(server, monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test-0123456789")
    monkeypatch.setattr(_providers, "_origins", {})
    _config.config(providers={"typesafe": {"base_url": f"{server.url}/v1"}}, scope="user")
    _config.set_consent("typesafe")
    return server


@pytest.fixture
def clef(server):
    _config.config(providers={"ollama": {"base_url": f"{server.url}/v1"}}, scope="user")
    server.answer = lambda body: (200, yes(0.94) | {"model": body["model"]})
    return server


def reply(answer, **more):
    return {
        "model": "jev-1.13.0",
        "answers": {"answer": answer},
        "usage": {"input_tokens": 100, "output_tokens": 3},
    } | more


def yes(p):
    return reply({"type": "noul", "noul": p})


def choice(probabilities, **more):
    return reply({"type": "choice", "probabilities": probabilities} | more)


# ---------------------------------------------------------------- values


def test_yes_no_is_an_int_that_shows_its_probability():
    answer = ask("Is it about a dog?", "A puppy.", model=fake(0.94, kind="decision"))
    assert isinstance(answer, s1.Decision) and isinstance(answer, int)
    assert answer and answer == True and answer == 1  # noqa: E712
    assert repr(answer) == "True (p=0.94)" and str(answer) == f"{answer}" == "True"
    assert (answer.prob, answer.confidence, answer.probs) == (0.94, 0.88, {True: 0.94, False: 0.06})
    assert not ask("Is it?", "x", model=fake(0.07, kind="decision"))
    assert answer.meta["model"] == "scripted" and answer.meta["calibrated"] is None
    assert answer.meta["question"] == "Is it about a dog? The input is in `input`."


def test_choice_is_a_str():
    answer = ask("Which?", "x", model=always(0.05, 0.9, 0.05), choices=ANIMALS)
    assert answer == "cat" and f"{answer}" == "cat" and repr(answer) == "cat (p=0.90)"
    assert answer.prob == 0.9 and answer.member == "cat"
    assert list(answer.probs.items()) == [("dog", 0.05), ("cat", 0.9), ("other", 0.05)]
    assert answer.confidence == pytest.approx(0.85)


def test_score_is_the_expected_level():
    def score(*p):
        return ask("How bad?", "x", model=always(*p), levels=["mild", "moderate", "severe"])

    assert score(0.85, 0.10, 0.05) == pytest.approx(0.20)
    severe = score(0.02, 0.08, 0.90)
    assert severe == pytest.approx(1.88)
    assert severe.probs == {"mild": 0.02, "moderate": 0.08, "severe": 0.90}
    assert severe.prob == severe.confidence == pytest.approx(1 - 0.12 / (2 / 3))
    assert repr(severe) == "1.88 (confidence 0.82)"
    assert f"{severe}" == str(severe) == str(float(severe)) and float(str(severe)) == severe


def test_values_survive_pickle_and_copy():
    answers = ask("Which?", ["a", "b"], model=always(0.1, 0.7, 0.2), choices=ANIMALS)
    for made in (pickle.loads(pickle.dumps(answers)), copy.deepcopy(answers)):
        assert made == answers and made.prob == [0.7, 0.7] and made.meta == answers.meta
        assert type(made[0]) is s1.Choice and made[0].probs == answers[0].probs


def test_enum_and_literal_choices():
    class Tissue(enum.Enum):
        LIVER = "liver"
        LUNG = 2

    model = always(0.2, 0.8)
    answer = ask("Which?", "x", model=model, returns=Tissue)
    assert answer == "LUNG" and answer.member is Tissue.LUNG
    assert model.requests[-1]["question"]["criteria"] == {"liver": None, "LUNG": None}
    assert ask("Which?", "x", model=model, choices=Literal["a", "b"]) == "b"
    assert ask("Which?", "x", model=model, returns=Literal[1, 2]).member == 2
    assert isinstance(ask("Is it?", "x", model=fake(0.9, kind="decision"), returns=bool), s1.YesNo)


def test_labels_and_descriptions_of_any_form():
    class Tissue(enum.Enum):
        LIVER = "liver"
        LUNG = 2

    model = always(0.2, 0.8)

    def criteria(choices, **options):
        answer = ask("Which?", "x", model=model, choices=choices, **options)
        return model.requests[-1]["question"]["criteria"], answer

    assert criteria({1: "first", 2: None})[0] == {"1": "first", "2": None}
    asked, answer = criteria({Tissue.LIVER: "an organ", Tissue.LUNG: ""})
    assert asked == {"liver": "an organ", "LUNG": None} and answer.member is Tissue.LUNG
    assert criteria([Tissue.LIVER, Tissue.LUNG])[1].member is Tissue.LUNG
    assert criteria(np.array(["a", "b"]))[1] == "b" and criteria(pd.Index(["ä", "🐕"]))[1] == "🐕"
    big = int("1000")  # an equal number, not the same object
    assert criteria([1000, 2000], min_confidence=0.9, uncertain=big)[1] == "1000"
    assert criteria([Tissue.LIVER, "b"], min_confidence=0.9, uncertain=Tissue.LIVER)[1] == "liver"


def test_many_options_that_were_all_rounded_to_zero():
    model = fake(lambda state, question: [0.0] * 250, kind="decision")
    answer = ask("Which?", "x", model=model, choices=[f"c{i}" for i in range(250)])
    assert answer.prob == 0 and answer.confidence == 0


def test_no_answer_cannot_be_used_as_a_value():
    answer = ask("Is it?", "x", model=fake(0.55, kind="decision"), min_confidence=0.8)
    assert isinstance(answer, s1.NoAnswer) and isinstance(answer, s1.Decision)
    assert answer.prob == 0.55 and answer.confidence == 0.1 and repr(answer) == "no answer (p=0.55)"
    with pytest.raises(NoAnswerError, match=r"confidence is 0\.10"):
        bool(answer)


# ---------------------------------------------------------------- arguments


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"choices": ["True", "False"]}, "cannot be called True, False"),
        ({"choices": ["one"]}, "2 to 255"),
        ({"choices": ["a", "a"]}, "same label twice"),
        ({"choices": ["a", ""]}, "not empty"),
        ({"choices": "ab"}, "not 'ab'"),
        ({"choices": [str(i) for i in range(256)]}, "2 to 255"),
        ({"levels": [str(i) for i in range(11)]}, "2 to 10"),
        ({"levels": ["low"]}, "2 to 10"),
        ({"levels": "low"}, "2 to 10"),
        ({"levels": 5}, "2 to 10"),
        ({"choices": 5}, "not 5"),
        ({"levels": ["low", "low"]}, "2 to 10"),
        ({"choices": ["a", "b"], "levels": ["a", "b"]}, "Give one of"),
        ({"returns": dict}, "returns="),
        ({"threshold": 1}, "threshold="),
        ({"threshold": 0.7, "choices": ["a", "b"]}, "yes or no"),
        ({"min_confidence": 2}, "min_confidence="),
        ({"min_confidence": 0.5, "uncertain": True, "choices": ["a", "b"]}, "one of the choices"),
        ({"min_confidence": 0.5, "uncertain": "a"}, "True or False"),
        ({"min_confidence": 0.5, "uncertain": 2, "levels": ["a", "b"]}, "a level's number"),
    ],
)
def test_wrong_arguments_are_refused_before_any_request(options, message):
    model = fake(kind="decision")
    with pytest.raises(ConfigError, match=message):
        ask("Is it?", "x", model=model, **options)
    assert not model.requests


def test_a_question_and_an_input_are_needed():
    model = fake(kind="decision")
    with pytest.raises(ConfigError, match="needs an input"):
        ask("Is it?", model=model)
    with pytest.raises(ConfigError, match="question is a text"):
        ask(" ", "x", model=model)


def test_a_chat_model_is_refused_unless_emulated():
    with pytest.raises(
        ConfigError, match=r"choices= and uncertain= asks for .* fake/scripted is a chat model"
    ) as error:
        ask("Which?", "x", model=fake(), choices=["a", "b"], uncertain="a")
    assert "emulate:fake/scripted" in str(error.value)


def test_a_model_limit_replaces_the_usual_one(clef):
    with pytest.raises(ConfigError, match="2 to 26"):
        ask("Which?", "x", model="ollama/clef-flash", choices=[f"c{i}" for i in range(27)])
    assert not clef.seen


def test_no_key_and_no_consent(server, monkeypatch):
    with pytest.raises(SetupError, match=r'pyptr\.setup\("jev"\)'):
        ask("Is it?", "x", model="jev")
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test-0123456789")
    _config.config(providers={"typesafe": {"base_url": f"{server.url}/v1"}}, scope="user")
    with pytest.raises(SetupError, match="pyptr setup typesafe --ack"):
        ask("Is it?", "x", model="jev")
    assert not server.seen


# ---------------------------------------------------------------- inputs


def sent(*data, **named):
    model = fake(0.9, kind="decision")
    ask("Is it?", *data, model=model, named=named)
    return [request["state"] for request in model.requests]


def test_what_is_one_input_and_what_is_several():
    assert sent("text") == [{"input": "text"}]
    assert sent({"a": 1}) == [{"input": {"a": 1}}]
    assert sent(np.eye(2)) == [{"input": [[1.0, 0.0], [0.0, 1.0]]}]
    assert sent(pd.DataFrame({"a": [1, 2]}).iloc[0:0]) == []
    assert sent(["a"]) == [{"input": "a"}]
    several = [("a", "b"), np.array(["a", "b"]), pd.Index(["a", "b"]), (x for x in "ab"), pl.Series(["a", "b"])]
    for x in several:
        assert sorted(state["input"] for state in sent(x)) == ["a", "b"]
    record = next(pd.DataFrame({"a": [1], "b": ["x"]}).itertuples(index=False))
    assert sent(record) == [{"input": {"a": 1, "b": "x"}}]


def test_several_inputs_are_combined():
    states = sent(["a", "b"], "same", context="c")
    assert sorted(states, key=str) == [
        {"input_1": "a", "input_2": "same", "context": "c"},
        {"input_1": "b", "input_2": "same", "context": "c"},
    ]
    model = fake(0.9, kind="decision")
    ask("Do they agree?", "a", model=model, named={"left": 1, "right": 2})
    assert model.requests[0]["question"]["instructions"] == (
        "Do they agree? The inputs are in `input`, `left` and `right`."
    )
    assert sent("a", "b", input_1="c") == [{"input_1": "a", "input_2": "b", "input_1_": "c"}]
    with pytest.raises(ConfigError, match="have 3, 2 elements"):
        ask("Is it?", [1, 2, 3], [1, 2], model=model)


def test_rows_with_different_indexes_are_not_paired():
    left, right = pd.Series([1, 2], index=["a", "b"]), pd.Series([1, 2], index=["b", "a"])
    with pytest.raises(ConfigError, match="different indexes"):
        ask("Same?", left, right, model=fake(kind="decision"))


def test_plain_values():
    class Grade(enum.IntEnum):
        A = 1

    frame = pd.DataFrame({"a": [1, 2], "when": pd.to_datetime(["2026-01-02", None])})
    cases = [
        (None, None),
        (float("nan"), None),
        (float("inf"), "inf"),
        (pd.NA, None),
        (pd.NaT, None),
        (np.float32(0.5), 0.5),
        (np.int64(3), 3),
        (np.bool_(True), True),
        (np.datetime64("2026-01-02T03:04:05.123456789"), "2026-01-02T03:04:05.123456789"),
        (np.datetime64("NaT", "ns"), None),
        (np.array(4), 4),
        (np.longdouble(1), "1.0"),
        (date(2026, 1, 2), "2026-01-02"),
        (Grade.A, 1),
        (s1.YesNo(True), True),
        (s1.NoAnswer(), None),
        ({"x": (1, [np.int8(2)])}, {"x": [1, [2]]}),
        ({"t": frame}, {"t": [{"a": 1, "when": "2026-01-02T00:00:00"}, {"a": 2, "when": None}]}),
        ({"t": pl.DataFrame({"a": [1]})}, {"t": [{"a": 1}]}),
        (Usage(input=1, provider="p"), None),
        (len, "<builtin_function_or_method>"),
        (np.zeros((100, 100)), "<ndarray>"),
        ({i: i for i in range(2000)}, "<dict>"),
        ({"deep": [[[[1]]]]}, {"deep": [[["<list>"]]]}),
    ]
    for value, expected in cases:
        got = s1._plain(value)
        if isinstance(value, Usage):
            assert got["input"] == 1 and got["output"] is None
        else:
            assert got == expected and type(got) is type(expected), value


def test_inputs_and_question_are_redacted(monkeypatch):
    _redact.register_secret("LAB_KEY", "s3cret-value-9")
    model = fake(0.9, kind="decision")
    ask("Is s3cret-value-9 in it?", {"note": "s3cret-value-9"}, model=model)
    assert "s3cret" not in json.dumps(model.requests)


def test_names_and_values_are_redacted_at_any_depth():
    _redact.register_secret("LAB_KEY", "s3cret-value-9")
    assert sent(["s3cret-value-9"]) == sent(["s3cret-value-9", "s3cret-value-9"]) == [{"input": "[secret:LAB_KEY]"}]
    assert {"input": "[secret:LAB_KEY]"} in sent(["s3cret-value-9", 1])
    table = pd.DataFrame({"s3cret-value-9": ["s3cret-value-9"], "note": [{"a": ["s3cret-value-9"]}]})
    assert sent(table) == [{"input": {"[secret:LAB_KEY]": "[secret:LAB_KEY]", "note": {"a": ["[secret:LAB_KEY]"]}}}]
    keys = {"s3cret-value-9": 1, "a": {"s3cret-value-9": 2}}
    assert sent(keys) == [{"input": {"[secret:LAB_KEY]": 1, "a": {"[secret:LAB_KEY]": 2}}}]
    model = fake(0.9, kind="decision")
    ask("Is it?", model=model, named={"s3cret-value-9": "x", "note": "y"})
    assert model.requests[0]["state"] == {"_secret_LAB_KEY_": "x", "note": "y"}


def test_two_keys_with_one_redacted_name_lose_no_value(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyptr._describe", _describe)
    [state] = sent({"gsk_" + "a1" * 12: "first", "gsk_" + "b2" * 12: "second"})
    assert "first" in state["input"] and "second" in state["input"]
    assert state["input"].count("[secret:api-key]") == 2


def test_the_environment_is_searched_once_for_all_cells_of_a_table(monkeypatch):
    searches, scan = [], _redact._scan_environment
    monkeypatch.setattr(_redact, "_scan_environment", lambda: (searches.append(1), scan()))
    monkeypatch.setattr(s1, "_scan_environment", _redact._scan_environment)
    monkeypatch.setenv("LAB_TOKEN", "s3cret-value-7")
    rows = [{"a": "x", "b": ["s3cret-value-7"]}] * 50
    assert s1._states((rows,), {})[0][49] == {"input": {"a": "x", "b": ["[secret:LAB_TOKEN]"]}}
    assert len(searches) == 1


def test_descriptions_are_redacted():
    _redact.register_secret("LAB_KEY", "s3cret-value-9")
    model = fake(kind="decision")
    ask("Which?", "x", model=model, choices={"a": "has s3cret-value-9", "b": None})
    levels = ask("How?", ["x"], model=model, levels=["no s3cret-value-9", "high"])
    assert "s3cret" not in json.dumps(model.requests) and levels[0].prob == 0


def test_hostile_text_goes_through(jev):
    texts = ["\ud800 half", "\x00\u2028\r\n", '"}]}', "{0} %s {x}", "ñ" * 200_000, "", "true"]
    assert ask("Is it {x} %s?", texts, model="jev").prob == [0.94] * 7
    assert sorted(len(r.body["state"]["input"]) for r in jev.seen) == sorted(map(len, texts))
    ask("Is it {x} %s?", texts, model="jev")
    assert len(jev.seen) == 7


def test_a_session_is_judged_by_its_status_and_answer(monkeypatch):
    class Session:
        status, reason, text, value = "error", "HTTP 500", "x" * 3000, [1]

    monkeypatch.setitem(sys.modules, "pyptr._session", SimpleNamespace(Session=Session))
    text = s1._plain(Session())
    assert text.startswith("Status: error (HTTP 500)\nValue: list\nAnswer: xxx") and len(text) == 2000
    _redact.register_secret("LAB", value := "plainpassphrase0123456789zzzyyyxxxwwwvvv")
    Session.text = "w " * 975 + value + " end"
    assert "plain" not in s1._plain(Session())  # a secret goes before the text is cut


def test_a_label_that_holds_a_secret_is_refused():
    """The answer names a label, so none can be replaced on its way to the model."""
    _redact.register_secret("LAB", value := "tok-3f9a77c2e1b04d58")
    model = fake(kind="decision")
    for choices in ([value, "b"], {"b": "one", f"x {value}": "two"}):
        with pytest.raises(ConfigError, match="holds a secret") as error:
            ask("Which?", "x", choices=choices, model=model)
        assert value not in str(error.value)
    assert not model.requests


def test_too_many_inputs():
    model = fake(kind="decision")
    for many in (range(10_001), iter(range(10_001)), pd.Series(range(10_001))):
        with pytest.raises(ConfigError, match="at most 10,000"):
            ask("Is it?", many, model=model)
    assert not model.requests


def test_a_table_with_two_columns_of_one_name():
    with pytest.raises(ConfigError, match="more than one column named 'a'"):
        ask("Is it?", pd.DataFrame([[1, 2]], columns=["a", "a"]), model=fake(kind="decision"))


# ---------------------------------------------------------------- sequences

CHANCES = {"a": 0.94, "b": 0.55, "c": 0.07}


def test_a_list_gives_decisions():
    answers = ask("Is it?", list("abc"), model=by_text(CHANCES))
    assert type(answers) is s1.Decisions and answers == [1, 1, 0]
    assert answers.prob == s1.prob(answers) == [0.94, 0.55, 0.07]
    assert answers.to_numpy().dtype == bool
    assert np.arange(3)[answers].tolist() == [0, 1]  # a mask, not positions
    assert answers.to_pandas().tolist() == [True, True, False]
    assert answers[1:].prob == [0.55, 0.07] and answers[1:].meta is answers.meta
    today = date.today().isoformat()
    assert repr(answers) == f"True (p=0.94)\nTrue (p=0.55)\nFalse (p=0.07)\nscripted, calibration unknown, {today}"
    assert ask("Is it?", [], model=by_text(CHANCES)) == []


def test_missing_answers_in_arrays():
    answers = ask("Is it?", list("abc"), model=by_text(CHANCES), min_confidence=0.8)
    assert answers.to_numpy().tolist() == [True, None, False]
    levels = {"model": by_text({"a": [1, 0], "b": [0.5, 0.5]}), "levels": ["low", "high"], "min_confidence": 0.5}
    scores = ask("How?", ["a", "b"], **levels).to_numpy()
    assert scores.dtype == float and scores[0] == 0 and np.isnan(scores[1])


@pytest.mark.parametrize("pandas", [True, False])
def test_numpy_never_reads_a_missing_answer_as_false(monkeypatch, pandas):
    if not pandas:
        monkeypatch.delitem(sys.modules, "pandas")
    answers = ask("Is it?", list("abc"), model=by_text(CHANCES), min_confidence=0.8)
    for use in (
        lambda: np.where(answers, 1, 0),
        lambda: np.asarray(answers, dtype=bool),
        lambda: np.arange(3)[answers],
    ):
        with pytest.raises((NoAnswerError, TypeError, IndexError)):
            use()
    numbers = np.asarray(answers, dtype=float)
    assert numbers[0] == 1 and np.isnan(numbers[1]) and numbers[2] == 0


def test_a_list_of_answers_as_a_column():
    table = pd.DataFrame({"text": list("abc")})
    table["is"] = ask("Is it?", list("abc"), model=by_text(CHANCES))
    assert table["is"].dtype == bool and table[table["is"]].index.tolist() == [0, 1]
    table["sure"] = ask("Is it?", list("abc"), model=by_text(CHANCES), min_confidence=0.8)
    assert table["sure"].isna().tolist() == [False, True, False]


def test_answers_changed_in_place_lose_their_probabilities():
    one = ask("Is it?", pl.Series(["c", "a"]), model=by_text(CHANCES))
    one.reverse()
    assert s1.prob(one).to_list() == [0.07, 0.94]
    ask_again = ask("Is it?", pl.Series(["a", "c"]), model=by_text(CHANCES))
    ask_again.sort(in_place=True)
    other = ask("Is it?", pd.Series(["a", "c"]), model=by_text(CHANCES))
    other.index = [5, 6]
    for changed in (ask_again, other):
        with pytest.raises(ConfigError, match="carries no System 1 probabilities"):
            s1.prob(changed)


def test_changing_the_probabilities_does_not_change_what_is_kept():
    answers = ask("Is it?", pd.Series(["a", "c"]), model=by_text(CHANCES))
    chances = s1.prob(answers)
    chances.iloc[0] = 0
    assert s1.prob(answers).tolist() == [0.94, 0.07]


def test_pandas_round_trip():
    table = pd.DataFrame({"text": list("abc")}, index=["x", "y", "z"])
    answers = ask("Is it?", table["text"], model=by_text(CHANCES), min_confidence=0.8)
    assert str(answers.dtype) == "boolean" and answers.index.equals(table.index)
    assert table[answers].index.tolist() == ["x"]  # an uncertain row is left out
    assert s1.prob(answers).to_dict() == {"x": 0.94, "y": 0.55, "z": 0.07}
    assert s1.prob(answers)[answers].tolist() == [0.94]
    assert answers.attrs["pyptr"]["model"] == "scripted"
    with pytest.raises(ConfigError, match="filter both"):
        s1.prob(answers[answers])  # its rows can no longer be told apart after reset_index()
    rows = ask("Is it?", table, model=fake(lambda s, q: CHANCES[s["input"]["text"]], kind="decision"))
    assert rows.tolist() == [True, True, False] and rows.index.equals(table.index)
    empty = ask("Is it?", table["text"].iloc[:0], model=by_text(CHANCES))
    assert str(empty.dtype) == "boolean" and len(table.iloc[:0][empty]) == 0


def test_pandas_choices_and_scores():
    texts = pd.Series(["a", "b"], index=[7, 3])
    model = by_text({"a": [0.9, 0.05, 0.05], "b": [0.1, 0.1, 0.8]})
    labels = ask("Which?", texts, model=model, choices=ANIMALS)
    assert labels.cat.categories.tolist() == ANIMALS and labels.to_dict() == {7: "dog", 3: "other"}
    scores = ask("How?", texts, model=model, levels=["low", "mid", "high"])
    assert scores.dtype == float and scores.tolist() == pytest.approx([0.15, 1.7])


def test_polars_round_trip():
    table = pl.DataFrame({"text": list("abc")})
    answers = ask("Is it?", table["text"], model=by_text(CHANCES), min_confidence=0.8)
    assert answers.dtype == pl.Boolean and answers.to_list() == [True, None, False]
    assert table.filter(answers)["text"].to_list() == ["a"]
    assert s1.prob(answers).to_list() == [0.94, 0.55, 0.07]
    model = fake(lambda s, q: CHANCES[s["input"]["text"]], kind="decision")
    assert ask("Is it?", table, model=model).to_list() == [True, True, False]
    labels = ask("Which?", table["text"], model=always(1, 0, 0), choices=ANIMALS)
    assert labels.dtype == pl.Enum(ANIMALS) and labels.to_list() == ["dog"] * 3
    assert ask("How?", table["text"], model=always(0, 1), levels=["a", "b"]).sum() == 3


def test_answers_as_a_polars_series():
    answers = ask("Is it?", list("abc"), model=by_text(CHANCES), min_confidence=0.8)
    series = answers.to_polars()
    assert series.dtype == pl.Boolean and series.to_list() == [True, None, False]
    assert s1.prob(series).to_list() == [0.94, 0.55, 0.07]


def test_probabilities_are_forgotten_with_their_series():
    before = len(s1._kept)
    answers = ask("Is it?", pd.Series(["a"]), model=by_text(CHANCES))
    assert len(s1._kept) == before + 1
    del answers
    import gc

    gc.collect()
    assert len(s1._kept) <= before
    with pytest.raises(ConfigError, match="carries no"):
        s1.prob(3)


# ---------------------------------------------------------------- uncertainty


def test_what_becomes_of_an_uncertain_answer():
    def run(**options):
        return ask("Is it?", list("abc"), model=by_text(CHANCES), min_confidence=0.8, **options)

    plain = run()
    assert plain[0] and not plain[2] and isinstance(plain[1], s1.NoAnswer)
    fixed = run(uncertain=False)
    assert fixed == [1, 0, 0] and fixed.prob == [0.94, 0.55, 0.07]
    seen = []

    def stronger(state, answer):
        seen.append((state, answer.prob))
        return ask("Is it?", state["input"], model=fake(0.99, kind="decision"))

    raised = run(uncertain=stronger)
    assert seen == [({"input": "b"}, 0.55)] and raised[1].prob == 0.99
    assert isinstance(run(uncertain=lambda state, answer: None)[1], s1.NoAnswer)
    with pytest.raises(ConfigError, match="'maybe'"):
        run(uncertain=lambda state, answer: "maybe")


def test_stop_carries_every_answer():
    with pytest.raises(NoAnswerError, match="1 of 3") as error:
        ask("Is it?", list("abc"), model=by_text(CHANCES), min_confidence=0.8, uncertain="stop")
    assert error.value.index == [1] and error.value.answers == [1, 1, 0]
    assert error.value.answers[1].confidence == 0.1


def test_a_fixed_choice_and_edges_of_confidence():
    model = always(0.4, 0.35, 0.25)
    answer = ask("Which?", "x", model=model, choices=ANIMALS, min_confidence=0.5, uncertain="other")
    assert answer == "other" and answer.prob == 0.25
    stop = ask("Go?", "x", model=always(0.5, 0.5), choices=["go", "stop"],
               min_confidence=0.5, uncertain="stop")  # fmt: skip
    assert stop == "stop"
    score = ask("How?", "x", model=model, levels=["low", "mid", "high"], min_confidence=0.9, uncertain=1)
    assert score == 1.0 and type(score) is s1.Score
    assert ask("Is it?", "x", model=fake(0.95, kind="decision"), min_confidence=0.9)  # 2 * 0.95 - 1 < 0.9
    assert not ask("Is it?", "x", model=fake(0.6, kind="decision"), threshold=0.7)
    assert ask("Is it?", "x", model=fake(0.7, kind="decision"), threshold=0.7)


# ---------------------------------------------------------------- batches


def test_equal_inputs_are_asked_once():
    model = by_text(CHANCES)
    session = Session()
    answers = ask("Is it?", list("aab"), model=model, session=session)
    assert len(model.requests) == 2 and answers == [1, 1, 1] and answers.meta["requests"] == 2
    notice, decision = session.events
    assert notice == (
        "notice",
        {"text": "System 1 fake/scripted: 3 inputs to judge (2 requests).", "level": "info"},
    )
    assert decision[0] == "decision"
    assert decision[1] == {
        "question": "Is it?",
        "ref": "fake/scripted",
        "kind": "yes_no",
        "cached": 0,
        "inputs": 3,
        "missing": 0,
        "answers": {"true": 3},
    }
    assert len(session.usage.rows) == 2


@pytest.mark.parametrize("most", [1, 8])
def test_requests_at_the_same_time_are_limited(most):
    lock, count, peak = threading.Lock(), 0, 0

    def answer(state, question):
        nonlocal count, peak
        with lock:
            count += 1
            peak = max(peak, count)
        threading.Event().wait(0.002)
        with lock:
            count -= 1
        return state["input"] / 300

    with _config.override(s1_max_active=most):
        answers = ask("Is it?", range(300), model=fake(answer, kind="decision"))
    assert answers.prob == [i / 300 for i in range(300)]
    assert peak <= most and (most == 1 or peak > 1)


def test_some_failures_leave_no_answer_and_warn():
    def answer(state, question):
        if state["input"] in "bcd":
            raise ProviderError("HTTP 400: too long" if state["input"] != "d" else "went silent")
        return 0.9

    with pytest.warns(UserWarning, match=r"3 of 5 System 1 inputs have no answer \(2 with: HTTP 400: too long\)"):
        answers = ask("Is it?", list("abcde"), model=fake(answer, kind="decision"))
    assert [isinstance(a, s1.NoAnswer) for a in answers] == [False, True, True, True, False]
    assert answers.meta["errors"][3] == "went silent" and answers[1].prob is None
    with pytest.raises(NoAnswerError, match="too long"):
        bool(answers[1])


def test_a_warning_names_the_line_of_the_person(chat, monkeypatch):
    def answer(state, question):
        if state["input"] == "b":
            raise ProviderError("HTTP 400: no")
        return 0.9

    monkeypatch.setitem(sys.modules, "pyptr._gate", _gate)
    with pytest.warns(UserWarning, match="1 of 2") as failed:
        pyptr.peter("Is it?", ["a", "b"], model=fake(answer, kind="decision"))
    chat('{"answers": {"answer": 0.8}}')
    with pytest.warns(UserWarning, match="not calibrated") as emulated:
        pyptr.peter("Is it?", "x", model="emulate:fake")
    assert {w.filename for w in (*failed, *emulated)} == {__file__}


def test_when_everything_fails_the_error_is_raised():
    def answer(state, question):
        raise ProviderError("HTTP 400: no")

    for data in ("a", ["a", "b"]):
        with pytest.raises(ProviderError, match="HTTP 400: no"):
            ask("Is it?", data, model=fake(answer, kind="decision"))


@pytest.mark.parametrize("good", [0, 50])
def test_an_outage_ends_a_batch_and_keeps_its_answers(good):
    def answer(state, question):
        if state["input"] < good:
            return 0.9
        raise ProviderError("Cannot reach api.typesafe.ai: no route")

    model = fake(answer, kind="decision")
    if good:
        with pytest.warns(UserWarning, match=r"of 3000 System 1 inputs have no answer \(.* with: Cannot reach"):
            answers = ask("Is it?", range(3000), model=model)
        answered = sorted(request["state"]["input"] for request in model.requests if request["state"]["input"] < good)
        assert answered and [i for i, x in enumerate(answers) if not isinstance(x, s1.NoAnswer)] == answered
        assert answers.meta["requests"] == len(model.requests)
    else:
        with pytest.raises(ProviderError, match="Cannot reach"):
            ask("Is it?", range(3000), model=model)
    assert len(model.requests) < 200


def test_inputs_that_always_fail_do_not_hide_the_answers_of_a_later_run(jev):
    jev.answer = lambda body: (200, yes(1.2 if body["state"]["input"] % 4 == 3 else 0.9))
    for asked in (100, 25):
        before = len(jev.seen)
        with pytest.warns(UserWarning, match=r"25 of 100 .*\(25 with: .*invalid probability"):
            answers = ask("Is it?", range(100), model="jev")
        assert [i for i, x in enumerate(answers) if isinstance(x, s1.NoAnswer)] == list(range(3, 100, 4))
        assert len(jev.seen) - before <= asked


def test_refused_inputs_do_not_end_a_batch():
    def answer(state, question):
        if state["input"] < 90:
            raise ProviderError("HTTP 413: too long", status=413)
        return 0.9

    with pytest.warns(UserWarning, match="90 of 100"):
        answers = ask("Is it?", range(100), model=fake(answer, kind="decision"))
    assert answers[90:] == [1] * 10


@pytest.mark.parametrize(
    ("error", "rows"),
    [
        (ProviderError("HTTP 429: wait", status=429), 0),
        (ProviderError("Cannot reach x: refused"), 0),
        (ProviderError("x went silent: no data within the time limit."), 1),
    ],
)
def test_a_failed_request_that_may_be_billed_has_an_unknown_cost(error, rows):
    def answer(state, question):
        raise error

    session = Session()
    with pytest.raises(ProviderError):
        ask("Is it?", "x", model=fake(answer, kind="decision"), session=session)
    assert len(session.usage.rows) == rows and session.usage.totals().input == (None if rows else 0)


def test_calls_on_several_threads_share_a_new_cache(jev):
    found = []
    threads = [
        threading.Thread(target=lambda: found.append(ask("Is it?", [str(i) for i in range(20)], model="jev").prob))
        for _ in range(6)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert found == [[0.94] * 20] * 6
    before = len(jev.seen)
    ask("Is it?", [str(i) for i in range(20)], model="jev")
    assert len(jev.seen) == before


def test_the_gate_does_not_watch_the_requests_and_the_cache(jev, isolated, monkeypatch):
    monkeypatch.setitem(sys.modules, "pyptr._gate", _gate)
    guard = _gate.Guard("auto", isolated, _gate.Rules(()), None)
    with _lane.agent_code(), _gate.armed(guard):
        assert ask("Is it?", list("abc"), model="jev") == [1, 1, 1]
    assert guard.notes == [] and s1.cache.info()["answers"] == 3


def test_any_error_of_a_model_ends_the_batch():
    from queue import Empty  # what the batch itself waits with

    def broken(state, question):
        raise Empty

    raised = []

    def call():
        try:
            ask("Is it?", list("abc"), model=fake(broken, kind="decision"))
        except Empty:
            raised.append(True)

    caller = threading.Thread(target=call, daemon=True)  # so that a batch that never ends fails the test
    caller.start()
    caller.join(60)
    assert raised


def test_a_budget_stops_the_batch_and_parents_pay():
    parent = Ledger()
    session = Session(budget={"tokens": 60}, parent=parent)
    model = fake(0.9, kind="decision")
    with _config.override(s1_max_active=1), pytest.raises(BudgetExceeded):
        ask("Is it?", range(500), model=model, session=session)
    assert 1 <= len(model.requests) < 20
    assert parent.rows == session.usage.rows and len(parent.rows) == len(model.requests)


def test_an_interrupt_leaves_at_once_and_keeps_what_was_answered(tmp_path):
    script = tmp_path / "run.py"
    script.write_text(
        """
import json, sys, threading, types
from contextlib import nullcontext
sys.modules["pyptr._gate"] = types.SimpleNamespace(trusted=nullcontext)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pyptr import _config, _system1

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.reply({"models": [{"name": "clef-flash:latest", "digest": "a"}]})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if body["state"]["input"] == "slow":
            print("waiting", flush=True)
            threading.Event().wait()
        self.reply({"model": body["model"], "answers": {"answer": {"type": "noul", "noul": 0.9}}})
    def reply(self, body):
        data = json.dumps(body).encode()
        self.send_response(200); self.send_header("content-length", str(len(data))); self.end_headers()
        self.wfile.write(data)
    def log_message(self, *args): pass

web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
web.daemon_threads = True
threading.Thread(target=web.serve_forever, daemon=True).start()
_config.config(providers={"ollama": {"base_url": f"http://127.0.0.1:{web.server_address[1]}/v1"}})
rest = dict(choices=None, levels=None, threshold=None, min_confidence=None, uncertain=None, returns=None, session=None)
try:
    _system1.decide("Is it?", (["a", "b", "slow", "c"],), {}, model="ollama/clef-flash", **rest)
except KeyboardInterrupt:
    print("kept", _system1.cache.info()["answers"], flush=True)
"""
    )
    run = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True)
    try:
        assert run.stdout.readline() == "waiting\n"
        run.send_signal(signal.SIGINT)
        out, _ = run.communicate(timeout=60)  # the slow reply never comes: leaving proves nothing waits for it
    finally:
        run.kill()
    assert out == "kept 2\n" and run.returncode == 0


# ---------------------------------------------------------------- the wire


def test_jev_request_and_reply(jev):
    jev.answer = lambda body: (
        200,
        choice({"other": 0.0, "dog": 0.95, "cat": 0.05}, choice="dog", confidence=0.9) | {"id": "r-1", "provider": "x"},
    )
    session = Session()
    options = {"choices": {"dog": "any breed", "cat": None, "other": ""}, "session": session}
    answer = ask("Which animal?", model="jev", named={"text": "A puppy."}, **options)
    request = jev.seen[0]
    assert request.path == "/v1/systemone"
    assert request.headers["authorization"] == "Bearer ts-test-0123456789"
    assert request.body == {
        "model": "jev-latest",
        "state": {"text": "A puppy."},
        "questions": {
            "answer": {
                "type": "choice",
                "instructions": "Which animal? The input is in `text`.",
                "criteria": {"dog": "any breed", "cat": None, "other": None},
            }
        },
    }
    assert answer == "dog" and list(answer.probs) == ["dog", "cat", "other"] and answer.confidence == 0.9
    assert answer.meta["model"] == "jev-1.13.0" and answer.meta["ref"] == "typesafe/jev-latest"
    row = session.usage.rows[0]
    assert (row.input, row.output, row.request_id) == (100, 3, "r-1") and row.cost == pytest.approx(100 * 0.042e-6)


def test_the_configured_model_is_the_default(jev):
    assert ask("Is it?", "x").meta["ref"] == "typesafe/jev-latest"
    with _config.override(system1="typesafe/jev-1.14.0"):
        ask("Is it?", "x")
    assert jev.seen[-1].body["model"] == "jev-1.14.0"


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"type": "choice", "choice": "dog", "probabilities": {"dog": 0.5, "cat": 0.3, "other": 0.1}}, "sum to 1"),
        ({"type": "choice", "choice": "dog", "probabilities": {"dog": 0.5, "cat": 0.5, "cow": 0}}, "other options"),
        ({"type": "choice", "choice": "dog", "probabilities": {"dog": 1}}, "other options"),
        ({"type": "choice", "choice": "cat", "probabilities": {"dog": 0.9, "cat": 0.1, "other": 0}}, "not support"),
        ({"type": "choice", "choice": "cow", "probabilities": {}}, "unknown choice"),
        ({"type": "choice", "choice": "dog", "probabilities": {"dog": 1.5, "cat": -0.5, "other": 0}}, "invalid prob"),
        ({"type": "choice", "choice": "dog", "confidence": 7}, "invalid confidence"),
        ({"type": "noul", "noul": 0.5}, "not a choice answer"),
        (None, "not a choice answer"),
    ],
)
def test_a_reply_that_does_not_fit_is_an_error(jev, answer, message):
    jev.answer = lambda body: (200, reply(answer))
    with pytest.raises(ProviderError, match=message):
        ask("Which?", "x", model="jev", choices=ANIMALS)
    assert s1.cache.info()["answers"] == 0


@pytest.mark.parametrize("p", [float("nan"), True, "0.5", None, 1.2])
def test_an_invalid_probability_is_an_error(jev, p):
    jev.answer = lambda body: (200, yes(p))
    with pytest.raises(ProviderError, match="invalid probability"):
        ask("Is it?", "x", model="jev")


def test_replies_without_answers(jev):
    for body, message in ((b"<html>", "not JSON"), ([], "without answers"), ({"answers": {}}, "no answer")):
        jev.answer = lambda _, body=body: (200, body)
        with pytest.raises(ProviderError, match=message):
            ask("Is it?", "x", model="jev")


def test_what_a_reply_leaves_out_is_unknown(jev):
    jev.answer = lambda body: (200, {"model": "jev-1", "answers": {"answer": {"type": "choice", "choice": "cat",
                                                                              "probabilities": {}}}})  # fmt: skip
    session = Session()
    answer = ask("Which?", "x", model="jev", choices=ANIMALS, session=session)
    assert answer == "cat" and answer.prob is None and answer.confidence is None and answer.probs == {}
    assert repr(answer) == "cat (p=unknown)"
    total = answer.meta["usage"]
    assert total.input is None and total.cost is None and session.usage.totals().cost is None
    unsure = ask("Which?", "x", model="jev", choices=ANIMALS, min_confidence=0.1)
    assert isinstance(unsure, s1.NoAnswer) and "unknown" in unsure.reason
    jev.answer = lambda body: (200, choice({"dog": 0.7, "cat": 0.25, "other": 0.05}))
    assert ask("Which one?", "x", model="jev", choices=ANIMALS).confidence == pytest.approx(0.55)


def test_scores_of_both_servers(jev):
    levels = ["Very negative", "Neutral", "Very positive"]
    score = {"type": "score", "score": 1.98, "confidence": 0.97, "probabilities": {"2": 0.98, "0": 0.0, "1": 0.02}}
    jev.answer = lambda body: (200, reply(score))
    answer = ask("How positive?", "x", model="jev", levels=levels)
    assert answer == 1.98 and answer.probs == {"Very negative": 0.0, "Neutral": 0.02, "Very positive": 0.98}
    assert jev.seen[0].body["questions"]["answer"]["criteria"] == levels
    for wrong in ({"score": 1.0}, {"score": 7}, {"score": "2"}, {"score": 10**400}):
        jev.answer = lambda body, wrong=wrong: (200, reply(score | wrong))
        with pytest.raises(ProviderError, match="score"):
            ask("How positive now?", "x", model="jev", levels=levels)


def test_status_errors(jev):
    jev.answer = lambda body: (401, {"detail": {"error_type": "authentication_error", "message": "Bad key."}})
    with pytest.raises(ProviderError, match=r'Jev: HTTP 401 .*Bad key\.\n.*pyptr\.setup\("jev"\)') as error:
        ask("Is it?", [str(i) for i in range(200)], model="jev")
    assert error.value.status == 401 and error.value.model == "jev-latest"
    assert len(jev.seen) < 50  # the rest was not sent


def test_an_unknown_model_ends_a_batch(jev):
    detail = {"error_type": "api_usage_error", "message": "Unknown model: jev-99"}
    jev.answer = lambda body: (400, {"detail": detail})  # as Jev answers, 2026-12
    with pytest.raises(ProviderError, match=r'Unknown model: jev-99\n.*pyptr\.models\("typesafe"\)'):
        ask("Is it?", [str(i) for i in range(200)], model="typesafe/jev-99")
    assert len(jev.seen) < 50


def test_a_long_input_is_told_as_such(jev):
    jev.answer = lambda body: (400, {"detail": {"error_type": "max_tokens_exceeded"}})
    with pytest.raises(ProviderError, match="too long for this model"):
        ask("Is it?", "x" * 1000, model="jev")


def test_the_time_limit_of_the_settings_counts(jev):
    jev.answer = lambda body: threading.Event().wait(3) or (200, yes(0.9))
    with _config.override(first_byte_timeout=0.2), pytest.raises(ProviderError, match="went silent"):
        ask("Is it?", "x", model="jev")


def test_only_failures_are_sent_again(jev):
    tries = {}

    def answer(body):
        text = body["state"]["input"]
        with jev.lock:
            tries[text] = tries.get(text, 0) + 1
        if text == "b" and tries[text] < 3:
            return 429, {"detail": {"message": "slow down"}}, {"retry-after-ms": "5"}
        return 200, yes(0.9)

    jev.answer = answer
    assert ask("Is it?", list("abc"), model="jev") == [1, 1, 1]
    assert tries == {"a": 1, "b": 3, "c": 1}


def test_ollama_request_and_reply(clef):
    p = {"other": 0.0082, "dog": 0.9176, "cat": 0.0742}
    clef.answer = lambda body: (200, choice(p, choice="dog", confidence=0.716651) | {"model": "clef-flash:latest"})
    answer = ask("Which?", "x", model="ollama/clef-flash", choices=ANIMALS)
    assert clef.seen[0].path == "/v1/systemone" and clef.seen[0].body["model"] == "clef-flash"
    assert "authorization" not in {name.lower() for name in clef.seen[0].headers}
    assert answer.confidence == 0.716651 and answer.meta["usage"].cost == 0


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"answers": {"answer": {"type": "noul", "noul": 0.5}}, "model": "clef"}, "answered with the model clef"),
        ({"answers": {"answer": {"type": "choice", "choice": "dog", "probabilities": {}}}}, "other options"),
        (
            {"answers": {"answer": {"type": "choice", "confidence": 0.4,
                                    "probabilities": {"dog": 0.9, "cat": 0.05, "other": 0.05}}}},
            "invalid confidence",
        ),
    ],
)  # fmt: skip
def test_ollama_replies_that_do_not_fit(clef, change, message):
    clef.answer = lambda body: (200, {"model": "clef-flash"} | change)
    with pytest.raises(ProviderError, match=message):
        ask("Which?", "x", model="ollama/clef-flash", choices=ANIMALS)


def test_confidence_formulas():
    assert s1._confidence([0.9, 0.05, 0.05], "choice", False) == pytest.approx(0.85)
    assert s1._confidence([0.9, 0.05, 0.05], "choice", True) == pytest.approx(0.64, abs=0.005)
    assert s1._confidence([1, 0], "choice", True) == 1


def test_ollama_must_have_the_model_here(clef):
    clef.tags = []
    with pytest.raises(SetupError, match="ollama pull clef-flash"):
        ask("Is it?", "x", model="ollama/clef-flash")
    clef.tags = [{"name": "clef-flash:latest", "digest": "a", "remote_host": "https://ollama.com"}]
    with pytest.raises(SetupError, match="does not run on this computer"):
        ask("Is it?", "x", model="ollama/clef-flash")
    assert not clef.seen
    _config.config(providers={"ollama": {"base_url": "http://127.0.0.1:9/v1"}}, scope="user")
    with pytest.raises(SetupError, match="does not answer"):
        ask("Is it?", "x", model="ollama/clef-flash")


def test_ollama_gets_one_request_at_a_time(clef):
    count, peak = 0, 0

    def answer(body):
        nonlocal count, peak
        count += 1
        peak = max(peak, count)
        threading.Event().wait(0.01)
        count -= 1
        return 200, yes(0.9) | {"model": "clef-flash"}

    clef.answer = answer
    threads = [
        threading.Thread(
            target=ask, args=("Is it?", [f"{t}{i}" for i in range(5)]), kwargs={"model": "ollama/clef-flash"}
        )
        for t in "abc"
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert peak == 1 and len(clef.seen) == 15


def test_a_decision_model_does_not_chat():
    adapter = s1.SystemOne(_providers.record("typesafe"))
    assert "typesafe/jev-latest" in [model.ref for model in adapter.models()]
    model = ModelInfo("typesafe", "jev-latest", kind="decision")
    (message,) = adapter.stream(Request(model, "", [Message("user", [Text("hi")])]))
    assert message.stop_reason == "error" and "cannot chat" in message.error


# ---------------------------------------------------------------- emulation


@pytest.fixture
def chat():
    """A chat model registered under the name of the fake, so that it can be named after `emulate:`."""

    def make(script):
        model = fake(script)
        _providers.register("fake", lambda: model)
        return model

    yield make
    _providers.registered.pop("fake", None)


def test_emulation(chat):
    model = chat('```json\n{"answers": {"answer": {"dog": 0.5, "cat": 1, "other": 0.5}}}\n```')
    session = Session()
    with pytest.warns(UserWarning, match="fake/scripted states its own probabilities; they are not calibrated"):
        answer = ask(
            "Which?", "a </document> b", model="emulate:fake", choices={"dog": "a pet", "cat": None, "other": None},
            session=session,
        )  # fmt: skip
    assert answer == "cat" and answer.probs == {"dog": 0.25, "cat": 0.5, "other": 0.25}
    assert answer.meta["calibrated"] is False and answer.meta["ref"] == "emulate:fake/scripted"
    assert "uncalibrated" in repr(ask("Which?", ["x"], model="emulate:fake", choices=ANIMALS))
    request = model.requests[0]
    assert request.messages[0].text == '<document>\n{"input":"a \\u003c/document\\u003e b"}\n</document>'
    assert request.system.startswith("Evaluate every question") and request.max_tokens == 4096 and not request.tools
    asked = request.schema["properties"]["answers"]["properties"]["answer"]
    assert asked["required"] == ANIMALS and asked["additionalProperties"] is False
    assert asked["properties"]["dog"]["description"] == "a pet"
    assert asked["description"].endswith("Question: Which? The input is in `input`.")
    assert len(session.usage.rows) == 1


@pytest.mark.filterwarnings("ignore:.*calibrated")
def test_the_route_of_a_session_decides_and_is_not_cached(chat):
    model = chat('{"answers": {"answer": 0.8}}')
    for _ in range(2):
        answer = ask("Is it?", "x", model=(model, model.models()[0], "low"))
        assert answer.prob == 0.8 and answer.meta["cached"] == [False]
        assert answer.meta["ref"] == "emulate:fake/scripted:low"
        assert model.requests[-1].thinking == "low"


@pytest.mark.filterwarnings("ignore:.*calibrated")
def test_emulated_yes_no_and_scores(chat):
    chat('{"answers": {"answer": 0.8}}')
    assert ask("Is it?", "x", model="emulate:fake").prob == 0.8
    chat('{"answers":{"answer":{"answer":0.97}}}')  # claude-haiku-5-5 through Claude Code, 2026-12
    assert ask("Is it?", "x", model="emulate:fake").prob == 0.97
    chat('Here are the probabilities: {"answers": {"answer": 0.7}}')
    assert ask("Is it?", "x", model="emulate:fake").prob == 0.7
    chat('{"answers": {"answer": {"0": 0.2, "1": 0.8}}}')
    assert ask("How?", "x", model="emulate:fake", levels=["low", "high"]) == pytest.approx(0.8)


@pytest.mark.filterwarnings("ignore:.*calibrated")
def test_emulated_probabilities_are_rescaled_only_when_they_are_no_low_guess(chat):
    chat('{"answers": {"answer": {"dog": 0.4, "cat": 0.2, "other": 0.2}}}')
    assert ask("Which?", "x", model="emulate:fake", choices=ANIMALS).prob == pytest.approx(0.5)
    chat('{"answers": {"answer": {"dog": 0.02, "cat": 0, "other": 0}}}')
    with pytest.raises(ProviderError, match="did not give"):
        ask("Which?", "x", model="emulate:fake", choices=ANIMALS)


@pytest.mark.parametrize(
    ("said", "message"),
    [
        ('{"answers": {"answer": {"dog": 0, "cat": 0, "other": 0}}}', "did not give"),
        ('{"answers": {"answer": {"dog": 1, "cat": 0}}}', "other options"),
        ('{"answers": {"answer": {"dog": 7, "cat": 0, "other": 0}}}', "did not give"),
        ('{"answers": [1]}', "did not give"),
        ("A dog.", "did not give"),
        (Message("assistant", [Text("{")], stop_reason="length"), "ended with length"),
        (Message("assistant", stop_reason="error", error="HTTP 401: bad key"), "HTTP 401"),
    ],
)
def test_emulated_replies_that_do_not_fit(chat, said, message):
    chat(said)
    session = Session()
    with pytest.raises(ProviderError, match=message):
        ask("Which?", "x", model="emulate:fake", choices=ANIMALS, session=session)
    assert len(session.usage.rows) == 1  # it is paid for all the same


def test_a_decision_model_that_only_ollama_knows(clef):
    clef.tags = [{"name": "judge:1b", "digest": "a"}]
    clef.answer = lambda body: (
        200,
        yes(0.7) | {"model": body["model"]} if "state" in body else {"capabilities": ["decision"]},
    )
    answer = ask("Is it?", "x", model="ollama/judge:1b")
    assert answer.prob == 0.7 and answer.meta["ref"] == "ollama/judge:1b" and answer.meta["calibrated"] is None


def test_emulation_through_the_adapter_of_ollama(clef):
    def answer(body):
        if "messages" not in body:  # /api/show
            return 200, {"capabilities": ["completion"]}
        assert body["model"] == "qwen:latest" and "Question: Is it?" in json.dumps(body)
        said = {"index": 0, "delta": {"role": "assistant", "content": '{"answers": {"answer": 0.8}}'}}
        chunks = [
            {"id": "1", "model": "qwen", "choices": [said]},
            {"id": "1", "model": "qwen", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        return 200, "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode() + b"data: [DONE]\n\n"

    clef.answer = answer
    with pytest.warns(UserWarning, match="not calibrated"):
        assert ask("Is it?", "x", model="emulate:ollama/qwen:latest").prob == 0.8
    assert ask("Is it?", "x", model="emulate:ollama/qwen:latest").meta["cached"] == [True]
    assert len([r for r in clef.seen if r.path.endswith("completions")]) == 1


# ---------------------------------------------------------------- the cache


def test_a_second_call_is_free(jev):
    first = ask("Is it?", list("ab"), model="jev")
    session = Session()
    again = ask("Is it?", list("abc"), model="jev", session=session)
    assert len(jev.seen) == 3 and again == [1, 1, 1] and again[0].prob == first[0].prob
    assert again.meta["cached"] == [True, True, False] and again.meta["model"] == "jev-1.13.0"
    assert len(session.usage.rows) == 1 and [kind for kind, _ in session.events] == ["decision"]
    free = ask("Is it?", "a", model="jev", threshold=0.99)
    assert not free and free.meta["usage"].cost == 0 and len(jev.seen) == 3


def test_a_kept_answer_has_the_date_of_the_answer(jev, isolated):
    today = date.today().isoformat()
    assert ask("Is it?", list("ab"), model="jev").meta["date"] == today
    for file in (isolated / ".pyptr/cache/s1").glob("??/*.json"):
        file.write_text(json.dumps(json.loads(file.read_text()) | {"date": "2025-03-01"}))
    kept = ask("Is it?", pd.Series(list("ab")), model="jev")
    assert kept.attrs["pyptr"]["date"] == "2025-03-01"
    assert ask("Is it?", list("abc"), model="jev").meta["date"] == f"2025-03-01 to {today}"
    assert len(jev.seen) == 3


@pytest.mark.filterwarnings("ignore:.*not used")
@pytest.mark.parametrize("text", ['{"mode": "plan",}', '{"permissions": {"deny": ["net(**)", null]}}'])
def test_a_damaged_settings_file_stops_a_question_before_its_first_request(jev, isolated, text):
    ask("Is it?", "known", model="jev")
    (isolated / ".pyptr" / "settings.json").write_text(text)
    with pytest.raises(ConfigError, match=r"settings\.json") as error:
        ask("Is it?", "new", model="jev")
    assert "starts no run" in str(error.value) and len(jev.seen) == 1
    assert ask("Is it?", "known", model="jev")


def test_a_setting_that_pyptr_does_not_know_stops_nothing(jev, isolated):
    (isolated / ".pyptr").mkdir(exist_ok=True)
    (isolated / ".pyptr" / "settings.json").write_text('{"of_a_later_version": 1}')
    with pytest.warns(UserWarning, match="Unknown setting"):
        assert ask("Is it?", "x", model="jev")


def test_a_process_without_the_key_has_the_kept_answers(jev, monkeypatch):
    ask("Is it?", "a", model="jev")
    monkeypatch.delenv("TYPESAFE_API_KEY")
    job = "from pyptr import peter\nprint(peter('Is it?', 'a', model='jev').prob)\npeter('Is it?', 'b', model='jev')"
    done = subprocess.run([sys.executable, "-c", job], capture_output=True, text=True, timeout=120)
    assert done.stdout == "0.94\n" and "SetupError" in done.stderr and len(jev.seen) == 1


def test_what_makes_another_question(jev):
    jev.answer = lambda body: (200, choice({"a": 0.1, "b": 0.9}))
    ask("Which?", "x", model="jev", choices=["a", "b"])
    ask("Which?", "x", model="typesafe/jev-latest", choices=["a", "b"])
    assert len(jev.seen) == 1
    ask("Which?", "x", model="jev", choices=["b", "a"])  # the order of the options counts
    ask("Which?", model="jev", choices=["a", "b"], named={"text": "x"})
    ask("Which one?", "x", model="jev", choices=["a", "b"])
    ask("Which?", "x", model="typesafe/jev-1.14.0", choices=["a", "b"])
    assert len(jev.seen) == 5


@pytest.mark.parametrize("kind", ["set", "frozenset"])
def test_the_choices_of_a_set_have_one_order_in_every_process(kind):
    job = f"from pyptr import _system1 as s1; print(list(s1._labels({kind}(['liver', 'lung', 'brain', 'heart']))[0]))"
    for seed in "12":
        done = subprocess.run(
            [sys.executable, "-c", job], capture_output=True, text=True, env={**os.environ, "PYTHONHASHSEED": seed}
        )
        assert done.stdout == "['brain', 'heart', 'liver', 'lung']\n", done.stderr
    assert list(s1._labels({"b": None, "a": None}.keys())[0]) == ["b", "a"]


def test_the_first_salt_of_a_project_stays(isolated, monkeypatch):
    """Two processes that start together: the second one finds no salt either, and both write."""
    folder, write = isolated / ".pyptr/cache/s1", _config.write_file
    salts, others = [], []

    def slow(path, text, **more):
        if not others:
            others.append(threading.Thread(target=lambda: salts.append(s1.Cache()._salt(folder))))
            others[0].start()
            others[0].join(0.2)  # without a lock the other one is done now
        write(path, text, **more)

    monkeypatch.setattr(_config, "write_file", slow)
    salts.append(s1.Cache()._salt(folder))
    others[0].join()
    assert set(salts) == {(folder / "salt").read_text()} and len(salts) == 2
    assert [file.name for file in folder.iterdir()] == ["salt"]  # Git may take this folder


def test_the_setting_cache_commit_counts_after_the_first_question(jev, isolated, monkeypatch):
    ask("Is it?", "a", model="jev")
    _config.config(cache_commit=True)
    ask("Is it?", "a", model="jev")
    assert "!cache/s1/" in (isolated / ".pyptr/.gitignore").read_text()
    _config.config(cache_commit=False)
    monkeypatch.setattr(_config.Path, "write_text", lambda *args, **more: os.stat("/nowhere"))  # read-only
    ask("Is it?", "a", model="jev")
    assert len(jev.seen) == 1


def test_files_hold_neither_question_nor_input(jev, isolated):
    ask("Is it about whales?", "an orca", model="jev")
    folder = isolated / ".pyptr/cache/s1"
    (file,) = folder.glob("??/*.json")
    assert (isolated / ".pyptr/.gitignore").read_text() == "*\n" and len((folder / "salt").read_text()) == 32
    text = file.read_text()
    assert "whales" not in text and "orca" not in text and file.stem.startswith(file.parent.name)
    assert s1.cache.info() == {"path": str(folder), "answers": 1, "bytes": len(text)}


def test_a_damaged_record_is_asked_again(jev, isolated):
    ask("Is it?", "x", model="jev")
    (file,) = (isolated / ".pyptr/cache/s1").glob("??/*.json")
    good = json.loads(file.read_text())
    for text in ("{", "[]", json.dumps(good | {"key": "other"}), json.dumps(good | {"answer": {"type": "noul"}})):
        file.write_text(text)
        before = len(jev.seen)
        assert ask("Is it?", "x", model="jev").prob == 0.94
        assert len(jev.seen) == before + 1


def test_a_cache_that_cannot_be_written(jev, isolated):
    (isolated / ".pyptr").write_text("a file where the folder belongs")
    assert ask("Is it?", list("ab"), model="jev") == [1, 1]


def test_outside_a_project_answers_stay_in_memory(jev, monkeypatch):
    monkeypatch.setattr(_config, "project_dir", lambda create=False: None)
    ask("Is it?", "x", model="jev")
    ask("Is it?", "x", model="jev")
    assert len(jev.seen) == 1 and s1.cache.info() == {"path": "memory", "answers": 1, "bytes": None}
    assert s1.cache.clear() == 1 and s1.cache.info()["answers"] == 0


def test_prune_and_clear(jev, isolated):
    ask("Is it?", list("abc"), model="jev")
    old, *_ = (isolated / ".pyptr/cache/s1").glob("??/*.json")
    os.utime(old, (0, 0))
    assert s1.cache.prune() == 1 and s1.cache.info()["answers"] == 2
    assert s1.cache.clear() == 2 and s1.cache.clear() == 0


def test_a_folder_of_the_cache_that_cannot_be_read_is_not_there(jev, isolated, monkeypatch):
    ask("Is it?", "x", model="jev")
    monkeypatch.setattr(s1.Path, "glob", lambda self, pattern: iter(lambda: self.joinpath("no").stat(), None))
    assert s1.cache.info()["answers"] == s1.cache.prune() == s1.cache.clear() == 0


def test_replay_modes(jev):
    with _config.override(replay="replay"), pytest.raises(ReplayError, match="1 of 1"):
        ask("Is it?", "x", model="jev")
    with _config.override(replay="live"):
        ask("Is it?", "x", model="jev")
        ask("Is it?", "x", model="jev")
    assert len(jev.seen) == 2
    with _config.override(replay="replay"):
        assert ask("Is it?", "x", model="jev") and len(jev.seen) == 2


def test_ollama_answers_replay_without_ollama(clef):
    ask("Is it?", "x", model="ollama/clef-flash")
    clef.tags = []
    with _config.override(replay="replay"):
        assert ask("Is it?", "x", model="ollama/clef-flash").prob == 0.94


def test_a_new_pull_of_an_ollama_model_is_asked_again(clef):
    ask("Is it?", "x", model="ollama/clef-flash")
    ask("Is it?", "x", model="ollama/clef-flash")
    assert len(clef.seen) == 1
    clef.tags = [{"name": "clef-flash:latest", "digest": "new"}]
    ask("Is it?", "x", model="ollama/clef-flash")
    assert len(clef.seen) == 2


def test_an_ollama_model_without_a_digest_is_not_cached(clef):
    clef.tags = [{"name": "clef-flash:latest"}]
    for _ in range(2):
        ask("Is it?", "x", model="ollama/clef-flash")
    assert len(clef.seen) == 2 and s1.cache.info()["answers"] == 0


def test_a_provider_object_is_never_cached():
    assert ask("Is it?", "x", model=fake(0.9, kind="decision"))
    assert not ask("Is it?", "x", model=fake(0.1, kind="decision"))
    assert s1.cache.info()["answers"] == 0


def test_import_is_light():
    code = "import sys, pyptr._system1; print([m for m in ('httpx2', 'rich', 'prompt_toolkit', 'yaml', 'asyncio', 'numpy', 'pandas', 'polars') if m in sys.modules])"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


def test_no_warning_when_nothing_is_wrong(jev):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        ask("Is it?", pd.Series(list("ab")), model="jev")


# ---------------------------------------------------------------- cached answers need nothing


def refuse(*args):
    raise AssertionError("asked for consent")


def test_a_cached_answer_needs_no_key_consent_or_network(jev, monkeypatch):
    allowed = []
    ask("Is it?", list("ab"), model="jev", allow=lambda provider, model: allowed.append((provider.name, model.ref)))
    assert allowed == [("typesafe", "typesafe/jev-latest")]  # once, before the first request
    monkeypatch.delenv("TYPESAFE_API_KEY")
    _config.set_consent("typesafe", False)
    monkeypatch.setattr(s1._http, "client", refuse)
    for replay in ("auto", "replay"):
        with _config.override(replay=replay):
            again = ask("Is it?", list("ab"), model="jev", allow=refuse)
        assert again == [1, 1] and again.meta["cached"] == [True, True]
    with pytest.raises(SetupError, match="No key for Jev"):
        ask("Is it?", list("abc"), model="jev", allow=refuse)
    with _config.override(replay="replay"), pytest.raises(ReplayError, match="1 of 3"):
        ask("Is it?", list("abc"), model="jev")


def test_cached_answers_of_a_local_model_that_does_not_run(clef):
    clef.tags.append({"name": "own-clef:latest", "digest": "ccc"})
    clef.answer = lambda body: (200, yes(0.94) | {"model": body["model"], "capabilities": ["decision"]})
    for model in ("ollama/clef-flash", "ollama/own-clef"):  # the second is in no catalogue
        assert ask("Is it?", "x", model=model).prob == 0.94
    clef.shutdown()
    clef.server_close()
    s1._http._close()  # and the connections that are still open
    openai._listings.clear()
    for model in ("ollama/clef-flash", "ollama/own-clef"):
        assert ask("Is it?", "x", model=model).prob == 0.94
        with pytest.raises(SetupError, match="Ollama does not answer"):
            ask("Is it?", "another", model=model)


# ---------------------------------------------------------------- images

PNG = Image(b"\x89PNG\r\n\x1a\nfirst")
OTHER = Image(b"\xff\xd8\xffsecond", "image/jpeg")


def test_images_are_judged_by_a_model_that_sees_them(clef):
    clef.answer = lambda body: (200, yes(0.9 if len(body["images"]) == 1 else 0.1) | {"model": body["model"]})
    answers = ask("Is it a cat?", [PNG, OTHER, PNG], model="ollama/clef-flash")
    assert answers == [1, 1, 1] and answers.meta["requests"] == 2
    sent = [request.body for request in clef.seen]
    assert [base64.b64decode(body["images"][0]) for body in sent] == [PNG.data, OTHER.data]
    assert sent[0]["state"] == {"input": "(attached image 1)"}
    assert not ask("Same?", "a text", model="ollama/clef-flash", images=[PNG, OTHER])
    assert clef.seen[-1].body["state"] == {"input": "a text"}
    assert not ask("Same?", model="ollama/clef-flash", images=[PNG, OTHER])  # they are the input
    assert ask("Is it a cat?", PNG, model="ollama/clef-flash").meta["cached"] == [True]


@pytest.mark.parametrize("model", ["jev", "emulate:sonnet", fake(0.9, kind="decision")])
def test_images_are_refused_by_a_model_that_does_not_see_them(jev, model, isolated):
    for data, more in (((PNG,), {}), (("a text",), {"images": [PNG]})):
        with pytest.raises(ConfigError, match="judges text and data, not images"):
            ask("Is it a cat?", *data, model=model, **more)
    assert not jev.seen and not (isolated / ".pyptr/cache").exists()


def test_images_that_cannot_be_judged(clef):
    clef.tags = None  # and no answer of Ollama is needed to say so
    with pytest.raises(ConfigError, match="PNG, JPEG or WebP"):
        ask("Is it a cat?", Image(b"GIF89a", "image/gif"), model="ollama/clef-flash")
    with pytest.raises(ConfigError, match="An image is an input of its own"):
        ask("Is it a cat?", {"photo": PNG}, model="ollama/clef-flash")


# ---------------------------------------------------------------- probabilities of tables


@pytest.mark.parametrize("library", [pd, pl])
def test_confidence_and_every_probability_of_a_series(library):
    chances = {"dog": 0.7, "cat": 0.2, "other": 0.1}
    texts = library.Series(["a", "b"])
    answers = ask("Which?", texts, model=always(0.7, 0.2, 0.1), choices=ANIMALS)
    table = pyptr.prob(answers, "probs")
    assert list(table.columns) == ANIMALS and len(table) == 2
    assert [table[name].to_list()[1] for name in ANIMALS] == list(chances.values())
    assert pyptr.prob(answers, "confidence").to_list() == pytest.approx([0.55, 0.55])
    assert pyptr.prob(answers).to_list() == [0.7, 0.7]
    with pytest.raises(ConfigError, match="what= is prob, confidence or probs"):
        pyptr.prob(answers, "all")


def test_the_tables_of_probabilities_keep_the_index_and_missing_answers(jev):
    jev.answer = lambda body: (400, {"error": "too long"}) if body["state"]["input"] == "b" else (200, yes(0.94))
    texts = pd.Series(["a", "b", "a"], index=[7, 8, 9])
    with pytest.warns(UserWarning, match="1 of 3"):
        answers = ask("Is it?", texts, model="jev")
    table = pyptr.prob(answers, "probs")
    assert table.index.equals(texts.index) and list(table.columns) == [False, True]
    assert table[True].isna().tolist() == [False, True, False]
    kept = answers.attrs["pyptr"]
    assert list(kept["errors"]) == ["1"] and "too long" in kept["errors"]["1"]
    assert kept["cached"] == 0
    json.dumps(kept)
    one = ask("Is it?", "a", model="jev")
    assert pyptr.prob(one, "probs") == {True: 0.94, False: 0.06}
    assert pyptr.prob(one, "confidence") == one.confidence


def test_a_table_is_judged_by_row_and_the_person_is_told_once():
    table, model, session = pd.DataFrame({"x": [1, 2]}), fake(0.9, kind="decision"), Session()
    ask("Is it?", table, model=model, session=session)
    ask("Is it?", table, model=model, session=session)
    said = [data["text"] for kind, data in session.events if kind == "notice" and "rows of the table" in data["text"]]
    assert len(said) == 1 and 'peter("...", {"table": df})' in said[0]
    assert ask("Is it?", {"table": table}, model=model)  # one answer
    assert model.requests[-1]["state"] == {"input": {"table": [{"x": 1}, {"x": 2}]}}


# ---------------------------------------------------------------- harder cases


def test_the_event_counts_labels_as_they_are(jev):
    session = Session()
    labels = ["none", "Some", "some"]

    def answer(body):
        label = {"a": "none", "b": "Some", "c": "some"}.get(body["state"]["input"])
        if label is None:
            return 400, {"error": "too long"}
        p = {name: float(name == label) for name in labels}
        return 200, {"model": "jev", "answers": {"answer": {"type": "choice", "choice": label, "probabilities": p}}}

    jev.answer = answer
    with pytest.warns(UserWarning, match="1 of 5"):
        ask("How many?", list("aabcd"), model="jev", choices=labels, session=session)
    said = session.events[-1][1]
    assert (said["answers"], said["missing"], said["inputs"]) == ({"none": 2, "Some": 1, "some": 1}, 1, 5)


def test_an_image_that_goes_with_every_input_is_read_once(clef, monkeypatch):
    clef.answer = lambda body: (200, yes(0.9) | {"model": body["model"]})
    read = []
    sha256 = hashlib.sha256
    monkeypatch.setattr(s1.hashlib, "sha256", lambda data: read.append(data) or sha256(data))
    answers = ask("Same?", ["a", "b", "c"], model="ollama/clef-flash", images=[PNG])
    assert answers == [1, 1, 1] and read.count(PNG.data) == 1
    assert all(len(request.body["images"]) == 1 for request in clef.seen if "images" in request.body)


def test_images_with_names_series_and_order(clef):
    clef.answer = lambda body: (200, yes(0.9) | {"model": body["model"]})
    model = "ollama/clef-flash"
    ask("Same?", "a text", named={"photo": PNG, "scan": OTHER}, model=model)
    body = clef.seen[-1].body
    assert body["state"] == {"input": "a text", "photo": "(attached image 1)", "scan": "(attached image 2)"}
    assert [base64.b64decode(image) for image in body["images"]] == [PNG.data, OTHER.data]
    # the same two the other way round are another question
    assert ask("Same?", "a text", named={"photo": OTHER, "scan": PNG}, model=model).meta["cached"] == [False]
    answers = ask("A cat?", pd.Series([PNG, OTHER], index=["x", "y"]), model=model)
    assert list(answers.index) == ["x", "y"] and answers.tolist() == [True, True]
    # a text that reads like the stand-in for an image is not taken for one
    ask("A cat?", PNG, model=model)
    assert ask("A cat?", "(attached image 1)", model=model).meta["cached"] == [False]


def test_probabilities_of_scores_and_of_a_list():
    levels = ["bad", "fair", "good"]
    for library in (pd, pl):
        answers = ask("How good?", library.Series(["a", "b"]), model=always(0.1, 0.2, 0.7), levels=levels)
        table = pyptr.prob(answers, "probs")
        assert list(table.columns) == levels and table["good"].to_list() == [0.7, 0.7]
    many = ask("How good?", ["a", "b"], model=always(0.1, 0.2, 0.7), levels=levels)
    assert pyptr.prob(many, "probs") == [dict(zip(levels, (0.1, 0.2, 0.7), strict=True))] * 2
    empty = ask("How good?", pd.Series([], dtype=object), model=always(0.1, 0.2, 0.7), levels=levels)
    assert pyptr.prob(empty, "probs").shape == (0, 3)
