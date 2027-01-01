"""peter(): prompts, objects and their names, options, System 1, nested calls, streams and await."""

from __future__ import annotations

import asyncio
import copy
import enum
import io
import json
import multiprocessing
import pickle
import sys
import textwrap
import threading
import traceback
import types
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Literal

import pytest

from pyptr import _config, _errors, _store
from pyptr._errors import BudgetExceeded, ConfigError, MaxTurns, NobodyToAsk, PyptrError, ReplayError, SetupError
from pyptr._gateway import OPTIONS, Peter, peter, typed
from pyptr._harness import tailor
from pyptr._providers.fake import fake
from pyptr._session import Session, new_session
from pyptr._team import parallel
from pyptr._types import Event, Image, Message, Text, Tool, ToolCall, Usage, message_from_json, to_json

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c63f8cfc0f01f0005000"
    "1ff89993d1d0000000049454e44ae426082"
)


def code(text):
    return {"name": "python", "args": {"code": text}}


def attached(model, request=0):
    """The names and texts of the objects that the model was told about."""
    blocks = [block.text for block in model.requests[request].messages[-1].content if hasattr(block, "text")]
    return [name for block in blocks if block.startswith("<attached") for name in block.split('"')[1].split(", ")]


def script(text, tmp_path, **names):
    """Run a file as a script, and give its namespace."""
    path = tmp_path / "script.py"
    path.write_text(textwrap.dedent(text), "utf-8")
    ns = {"__name__": "__main__", "peter": peter, "fake": fake, **names}
    exec(compile(path.read_text("utf-8"), str(path), "exec"), ns)
    return ns


# ---------------------------------------------------------------- the namespace


def test_a_script_gets_its_objects_changed(tmp_path):
    ns = script(
        """
        xs = [1, 2]
        model = fake([{"name": "python", "args": {"code": "xs.append(3)\\ntotal = sum(xs)"}}, "ok"])
        kept = xs
        s = peter("Add 3", xs, model=model)
        """,
        tmp_path,
    )
    assert ns["total"] == 6 and ns["kept"] == [1, 2, 3] and ns["s"].ns is ns
    assert ns["s"].objects == {"total": 6, "xs": [1, 2, 3], "kept": [1, 2, 3]}  # one object, two names


def test_in_a_comprehension_of_a_script(tmp_path):
    ns = script(
        """
        count = 0
        done = [peter("Go", model=fake([{"name": "python", "args": {"code": "count += 1"}}, "ok"])) for _ in range(3)]
        """,
        tmp_path,
    )
    assert ns["count"] == 3 and all(s.home is None for s in ns["done"])


def test_in_a_function():
    values = [1, 2]
    result = None
    s = peter("Go", values, model=fake([code("result = sum(values)\nextra = 1"), "ok"]))
    assert result == 3 and s.objects["extra"] == 1
    assert "extra" not in globals() and "result" not in globals()
    values = [10]
    s("Again", model=fake([code("result = sum(values)"), "ok"]))
    assert result == 10


def test_in_a_function_the_module_is_seen():
    s = peter("Go", model=fake([code("found = PNG"), "ok"]))
    assert s.objects == {"found": PNG}


def test_a_given_namespace():
    ns = {}
    xs = [1]
    s = peter("Go", xs, ns=ns, model=fake([code("y = xs"), "ok"]))
    assert ns["y"] is xs and s.ns is ns and ns["peter"] is peter


def test_a_taken_name_stays():
    ns = {"peter": "a name", "xs": "other"}
    xs = [1]
    model = fake("ok")
    peter("Go", xs, ns=ns, model=model)
    assert ns["peter"] == "a name" and ns["xs"] == "other" and ns["xs2"] is xs and attached(model) == ["xs2"]


# ---------------------------------------------------------------- the names of objects


class Frame:
    """Stands for a data frame."""

    def __init__(self):
        self.columns = ["a"]

    def head(self):
        return ["row"]


def test_names():
    df, other, table = Frame(), Frame(), {"k": [1]}
    alias = other
    model = fake("ok")
    s = peter("Go", df, df.head(), df.columns, table["k"], alias, [1, 2], first=other, model=model, ns={})
    assert attached(model) == ["first", "df", "df_head", "df_columns", "data", "alias", "data2"]
    assert s.ns["df"] is df and s.ns["alias"] is other and s.ns["data2"] == [1, 2]


def test_a_name_over_several_lines_with_wide_characters():
    größe = [1]
    model = fake("ok")
    peter(
        "Größe — 测试", größe,
        größe,  # twice
        ns={}, model=model,
    )  # fmt: skip
    assert attached(model) == ["größe"]


def test_unpacked_arguments_are_found_by_identity():
    xs, ys = [1], [2]
    model = fake("ok")
    peter("Go", *[xs, ys], ns={}, model=model)
    assert attached(model) == ["xs", "ys"]


def test_a_given_namespace_names_its_objects():
    def ask(*data, **options):  # its frame knows the object only as one of `data`
        return peter("Go", *data, model=fake("ok"), **options)

    readings = [1, 2]
    ns = {"numbers": readings}
    ask(readings, ns=ns)
    assert ns.keys() == {"numbers", "peter"}


def test_without_source():
    ns = {"peter": peter, "xs": [1], "n": 3, "model": fake("ok")}
    exec("peter('Go', xs, n, model=model)", ns)
    assert attached(ns["model"]) == ["xs", "data"] and ns["data"] == 3


@pytest.mark.parametrize("library", ["pandas", "polars"])
def test_pipe(library):
    mice = pytest.importorskip(library).DataFrame({"weight": [1.0, None]})
    model = fake([code("mice.extra = 1"), "ok"])
    s = mice.pipe(peter, "Which columns have missing values?", model=model)
    assert attached(model) == ["mice"] and s.ns["mice"] is mice
    assert model.requests[0].messages[0].text.endswith("Which columns have missing values?")


def test_objects_of_a_later_call():
    s = peter("Go", ns={}, model=fake("ok"))
    more = [1]
    model = fake("ok")
    s("And this", more, model=model)
    assert attached(model) == ["more"] and s.ns["more"] is more


def test_two_texts():
    with pytest.warns(UserWarning, match="second is context") as caught:
        peter("Do this task.", "a task " * 3, ns={}, model=fake("ok"))
    assert caught[0].filename == __file__
    task = "some task"
    model = fake("ok")
    peter("Do this task.", task, ns={}, model=model)  # it has a name: no warning
    peter("Do this task.", notes="read this", ns={}, model=model)
    assert attached(model) == ["task"] and attached(model, 1) == ["notes"]


# ---------------------------------------------------------------- arguments


@pytest.mark.parametrize(("wrong", "right"), [("modle", "model"), ("max_turn", "max_turns"), ("choice", "choices")])
def test_a_misspelt_option(wrong, right):
    with pytest.raises(TypeError, match=f"Did you mean '{right}'"):
        peter("Go", ns={}, **{wrong: "opus"})
    with pytest.raises(TypeError, match=f"Did you mean '{right}'"):
        peter.stream("Go", ns={}, **{wrong: "opus"})


def test_no_prompt():
    with pytest.raises(TypeError, match="needs a prompt"):
        peter([1, 2])
    with pytest.raises(ConfigError, match="needs a prompt"):
        peter("  ")
    with pytest.raises(NobodyToAsk, match="needs a person"):
        peter()


def test_an_object_called_self():
    class Study:
        def ask(self, model):
            return peter("Go", self=self, ns={}, model=model)

    model, study = fake("ok"), Study()
    assert study.ask(model).ns["self"] is study and attached(model) == ["self"]


def test_the_prompt_by_name():
    xs = [1]
    model = fake("ok")
    peter(prompt="Go", ns={}, model=model, xs=xs)
    assert attached(model) == ["xs"] and model.requests[0].messages[0].text.endswith("Go")


def test_options_match_the_signature():
    import inspect

    parameters = inspect.signature(Peter.__call__).parameters.values()
    assert {p.name for p in parameters if p.kind is p.KEYWORD_ONLY} == set(OPTIONS)


def test_a_session_as_the_first_argument():
    s = peter("a", ns={}, model=fake(["one", "two"]))
    assert peter(s, "b") is s and s.text == "two"


def test_an_id_is_no_session():
    for call in (peter, peter.stream, peter.aio):
        with pytest.raises(TypeError, match=r'session= takes a session, not str\. .* pyptr\.resume\("s123"\)'):
            call("Go on", session="s123")


def test_a_namespace_is_a_dict():
    for call in (peter, peter.stream, peter.aio):
        with pytest.raises(TypeError, match=r"ns= takes a dict such as globals\(\), not builtin_function_or_method"):
            call("Go", ns=globals)


def test_a_call_that_cannot_start_leaves_nothing():
    before = _store.last()
    ns = {}
    xs = [1]
    with pytest.raises(PyptrError):
        peter("Go", xs, ns=ns, model="no-such-model")
    with pytest.raises(ConfigError):
        peter("Go", xs, ns=ns, model=fake("ok"), tools=["no such tool"])
    assert _store.last() is before and _store.sessions() == [] and "xs" not in ns


def test_an_error_has_the_session():
    with pytest.raises(MaxTurns) as caught:
        peter("Go", ns={}, model=fake([code("x = 1")]), max_turns=1)
    assert caught.value.session.objects == {"x": 1}


def error_of(cls):
    """An error of the class, as a run in a function raises it."""
    fields = {
        BudgetExceeded: {"kind": "cost", "limit": 1, "used": 2},
        _errors.ProviderError: {
            "provider": "openai",
            "model": "m",
            "status": 500,
            "request_id": "r",
            "retryable": True,
        },
    }
    return cls("It failed.", hint="Do this.", session=lambda: None, **fields.get(cls, {}))


@pytest.mark.parametrize(
    "cls", [x for x in vars(_errors).values() if isinstance(x, type) and issubclass(x, PyptrError)]
)
def test_errors_can_be_copied_and_pickled_without_their_session(cls):
    error = error_of(cls)
    if cls is _errors.NoAnswerError:
        error.answers, error.index = [None], [0]
    for other in (copy.copy(error), copy.deepcopy(error), pickle.loads(pickle.dumps(error))):
        assert type(other) is cls and str(other) == str(error) == "It failed.\nDo this." and other.args == error.args
        assert vars(other) == {**vars(error), "session": None}


def fail_or(x):
    if x is None:
        raise error_of(BudgetExceeded)
    return x


def test_an_error_leaves_a_worker_process():
    with ProcessPoolExecutor(1, multiprocessing.get_context("spawn")) as pool:
        bad, good = pool.submit(fail_or, None), pool.submit(fail_or, 5)
        with pytest.raises(BudgetExceeded) as caught:
            bad.result(60)
        assert (caught.value.kind, caught.value.limit, caught.value.used, good.result(60)) == ("cost", 1, 2, 5)


def test_tools_and_system():
    extra = Tool("extra", "An extra tool.", {"type": "object", "properties": {}}, lambda run: "x")
    model = fake("ok")
    peter("Go", ns={}, model=model, tools=[extra], system="Answer in French.")
    assert "extra" in [tool.name for tool in model.requests[0].tools]
    assert "Answer in French." in model.requests[0].system


def test_returns():
    s = peter("Count", ns={}, returns=int, model=fake([code("peter.ret(3)"), "Three."]))
    assert s.value == 3 and s.status == "done"


def test_the_repr_of_an_image_is_short():
    assert repr(Image(b"x" * 100_000, "image/gif")) == "Image(media_type='image/gif')"


def test_a_message_with_empty_required_fields_is_read_back():
    message = Message("assistant", [Text(""), ToolCall("", "python"), Image(b"")])
    kept = json.loads(json.dumps(to_json(message)))
    assert message_from_json(kept) == message
    assert kept["content"][1] == {"type": "tool_call", "id": "", "name": "python"}  # what may be empty stays out


def test_unknown_fields_of_a_message_are_ignored():
    call = Message("assistant", [Text("a"), ToolCall("c1", "python")], usage=Usage(input=3))
    d = to_json(call)
    for part in (d, d["usage"], *d["content"]):
        part["later"] = 1
    assert message_from_json(d) == call
    with pytest.raises(KeyError):
        message_from_json({"role": "user", "content": [{"type": "later"}]})


def test_images(tmp_path):
    path = tmp_path / "a.png"
    path.write_bytes(PNG)

    class Figure:
        def savefig(self, file, **kwargs):
            file.write(PNG)

    model = fake("ok")
    peter("Look", ns={}, model=model, images=[path, str(path), PNG, Figure(), Image(PNG)])
    images = [block for block in model.requests[0].messages[0].content if isinstance(block, Image)]
    assert len(images) == 5 and {image.media_type for image in images} == {"image/png"}
    with pytest.raises(ConfigError, match="images="):
        peter("Look", ns={}, model=model, images=[3])
    (tmp_path / "b.txt").write_text("text")
    with pytest.raises(ConfigError, match="not an image"):
        peter("Look", ns={}, model=model, images=tmp_path / "b.txt")


def test_bytes_that_no_model_takes_are_converted_or_refused_before_anything_is_kept():
    model = fake(["ok", "ok"])
    s = peter("Hello", ns={}, model=model)
    before = list(s.messages)
    for wrong in (b"<svg/>", b"", Image(b"<svg/>", "image/svg+xml"), Image(b"II*\0", "image/tiff")):
        with pytest.raises(ConfigError, match="images="):
            s("Look", images=[wrong])
    assert s.messages == before and len(model.requests) == 1

    Pillow = pytest.importorskip("PIL.Image")
    file = io.BytesIO()
    Pillow.new("RGB", (4, 3)).save(file, "BMP")
    s("Look", images=[file.getvalue(), Image(file.getvalue(), "image/bmp"), Image(PNG, "image/jpeg")])
    images = [block for block in model.requests[1].messages[-1].content if isinstance(block, Image)]
    assert [image.media_type for image in images] == ["image/png"] * 3
    assert all(image.data.startswith(PNG[:8]) for image in images)


# ---------------------------------------------------------------- System 1


class Tissue(enum.Enum):
    LIVER = "liver"
    LUNG = "lung"


def test_a_decision():
    jev = fake(0.9, kind="decision")
    abstract = "We randomised 40 patients."
    if peter("Is this about a trial?", abstract, model=jev):
        reached = True
    assert reached and len(jev.requests) == 1


def test_a_choice():
    jev = fake({"liver": 0.8, "lung": 0.2}, kind="decision")
    assert peter("Which tissue?", "hepatocytes", model=jev, choices=["liver", "lung"]) == "liver"


def test_misuse_of_system_1_options():
    with pytest.raises(ConfigError, match="choices= is for one System 1 question"):
        peter("Which?", "x", model=fake("ok"), choices=["a", "b"])
    jev = fake(0.9, kind="decision")
    with pytest.raises(TypeError):
        peter(model=jev)


@pytest.mark.parametrize(
    "options", [{"choices": ["a", "b"]}, {"returns": bool}, {"returns": Tissue}, {"returns": Literal["a"]}]
)
def test_these_options_mean_system_1(monkeypatch, options):
    from pyptr import _system1

    seen = {}
    monkeypatch.setattr(
        _system1, "decide", lambda question, data, named, **rest: seen.update(rest, data=data) or "answer"
    )
    assert peter("Which?", "x", **options) == "answer"
    assert seen["data"] == ("x",) and seen["model"] is None and seen.items() >= options.items()


def test_a_decision_by_model_code_is_paid_by_its_session():
    jev = fake(0.9, kind="decision")
    s = peter("Go", ns={"jev": jev}, model=fake([code("yes = bool(peter('Is it?', 'x', model=jev))"), "ok"]))
    assert s.ns["yes"] is True and len(s.usage.rows) == 3 and not s.children, s.messages[2].text


def test_model_code_may_use_a_model_whose_key_is_stored(monkeypatch):
    from pyptr import _auth, _providers

    for name in ("typesafe", "anthropic"):
        _auth.store(name, {"type": "api_key", "key": f"{name}-test-0123456789"})
        _config.set_consent(name)
    models = {"typesafe": fake(0.9, name="typesafe", kind="decision"), "anthropic": fake("Hi.", name="anthropic")}
    monkeypatch.setattr(_providers, "_provider", lambda rec, model: models[rec.name])
    for line in ("found = bool(peter('Is it?', 'x', model='jev'))", "found = peter('Say hi', model='sonnet').text"):
        s = peter("Go", ns=(ns := {"peter": peter}), model=fake([code(line), "ok"]))
        assert ns.get("found") in (True, "Hi."), s.messages[2].text


def test_a_rewind_does_not_name_peter():
    jev = fake(0.9, kind="decision")
    model = fake([code("y = bool(peter('Is it?', 'x', model=jev))"), "ok"])
    s = peter("Go", ns={"jev": jev, "peter": peter}, model=model)
    report = str(s.rewind())
    assert "object y: removed" in report and "object peter" not in report


def test_a_decision_with_its_own_budget():
    jev = fake(0.9, kind="decision")
    ask = "yes = bool(peter('Is it?', 'x', model=jev, budget={'turns': 1}))"  # the requests of the run are not its own
    s = peter("Go", ns={"jev": jev}, model=fake([code(ask), "ok"]))
    assert s.ns.get("yes") is True, s.messages[2].text


def test_a_decision_refuses_what_only_an_agent_does():
    jev = fake(0.9, kind="decision")
    given = {"agents": "x", "parallel": 2, "background": True, "run": False, "until": len, "tools": ["read"]}
    for name, x in {
        **given,
        "mode": "plan",
        "thinking": "high",
        "timeout": 1,
        "system": "x",
        "max_turns": 2,
        "record": False,
    }.items():
        with pytest.raises(ConfigError, match=f"^{name}= does not go with a System 1 question"):
            peter("Is it?", "x", model=jev, **{name: x})
    with pytest.raises(ConfigError, match=r"^mode=, max_turns= do not go"):
        peter("Is it?", "x", returns=bool, mode="plan", max_turns=2)
    assert not jev.requests and peter("Is it?", "x", model=jev, quiet=True, run=True, background=False, record=True)


def test_the_names_of_inputs_of_a_decision():
    jev = fake(0.9, kind="decision")
    for name in ("judge", "level", "choice", "image", "names", "content", "skill", "tool", "agent", "name", "context"):
        assert peter("Is it?", model=jev, **{name: f"the {name}"})
        assert f"the {name}" in str(jev.requests[-1])
    peter("Is it?", "the text", context="the context", model=jev)
    assert "the text" in str(jev.requests[-1]) and "the context" in str(jev.requests[-1])
    for name, near in {"thresold": "threshold", "choises": "choices", "labels": "levels"}.items():
        with pytest.raises(TypeError, match=f"Did you mean '{near}'.*pass a dict"):
            peter("Is it?", "x", model=jev, **{name: 1})
    assert peter("Is it?", {"labels": "x"}, model=jev)
    with pytest.raises(TypeError, match=r"Did you mean 'tools'.*without a name"):
        peter("Go", tool=1, model=fake("ok"))


def test_a_session_and_other_inputs_are_judged_together():
    jev = fake(0.9, kind="decision")
    s = peter("Go", ns={}, model=fake("the answer"))
    peter(s, "Does it agree?", "the reference", model=jev)
    assert "the answer" in str(jev.requests[-1]) and "the reference" in str(jev.requests[-1])


def test_images_of_a_decision():
    jev = fake(0.9, kind="decision")
    with pytest.raises(ConfigError, match="images"):  # this model takes none, and the call says so
        peter("Is it?", "x", model=jev, images=[PNG])


def test_kept_answers_are_looked_for_before_a_key_and_consent(monkeypatch, person):
    from pyptr import _loop, _providers

    jev, asked, real = fake(0.9, kind="decision", name="faraway"), [], _providers.resolve
    info = jev.models()[0]
    info.local = False
    jev.models = lambda: [info]
    monkeypatch.setattr(_loop, "consent", lambda provider, model, ui: asked.append(model.ref))

    def without_a_key(ref=None, *, kind="chat", ready=True):
        if ready:
            raise SetupError("No key.")
        return real(ref, kind=kind, ready=ready)

    with pytest.raises(SetupError, match="not been allowed"):  # by the stand-in, which only notes the question
        peter("Is it?", "x", model=jev)
    assert asked == [info.ref]
    monkeypatch.setattr(_providers, "resolve", without_a_key)
    with pytest.raises(ReplayError, match="not in the cache"):
        peter("Is it?", "x", model=jev, replay="replay")
    assert len(asked) == 1


def test_a_decision_needs_consent(monkeypatch):
    jev = fake(0.9, kind="decision", name="faraway")
    info = jev.models()[0]
    info.local = False
    jev.models = lambda: [info]
    with pytest.raises(PyptrError):
        peter("Is it?", "x", model=jev)
    assert not jev.requests


# ---------------------------------------------------------------- teams, loops, replays and the chat


def test_the_error_of_a_part_that_fails_to_load_is_told(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyptr._team", None)  # an import of it fails
    with pytest.raises(ImportError, match=r"pyptr\._team"):
        peter("Go", ns={}, model=fake("ok"), parallel=2)


def test_a_team(monkeypatch):
    seen = {}

    def run_team(prompt, data, *, agents, parallel, options):
        seen.update(prompt=prompt, data=data, agents=agents, parallel=parallel, options=options)
        return "team"

    monkeypatch.setitem(sys.modules, "pyptr._team", types.SimpleNamespace(run_team=run_team))
    cohorts = [1, 2]
    ns = {}
    assert peter("Summarise", cohorts, parallel=4, ns=ns, mode="plan", background=True) == "team"
    assert seen == {
        "prompt": "Summarise",
        "data": {"cohorts": cohorts},
        "agents": None,
        "parallel": 4,
        "options": {"mode": "plan", "ns": ns, "background": True},
    }
    with pytest.raises(ConfigError, match="run=False"):
        peter("Summarise", cohorts, parallel=4, run=False)


def test_loops(monkeypatch):
    calls = []

    def run_loop(kind, prompt, *, until, options):
        calls.append((kind, prompt, until, options))
        return options["session"]

    monkeypatch.setitem(sys.modules, "pyptr._loops", types.SimpleNamespace(run_loop=run_loop))
    model = fake("ok")
    until = len
    s = peter("Improve it", ns={}, model=model, until=until, max_turns=3, mode="plan")
    assert calls.pop() == ("until", "Improve it", until, {"session": s, "max_turns": 3})
    assert isinstance(s, Session) and s.mode == "plan" and not s._queue and not model.requests
    peter("/goal All tests pass", ns={}, model=model)
    assert calls.pop()[:3] == ("goal", "All tests pass", None)
    peter(f"/loop {len(calls)} more", ns={}, model=model)
    assert calls.pop()[:2] == ("loop", "0 more")
    typed("/goal\nAll tests pass", ns={}, model=model)
    assert calls.pop()[:2] == ("goal", "All tests pass")
    text = "/goal All tests pass"
    with pytest.warns(UserWarning, match="/goal starts no rounds here") as told:
        assert peter(text, ns={}, model=model).text == "ok" and not calls  # only as it stands in the code
        assert peter(f"{text}", ns={}, model=model).text == "ok" and not calls
    assert {warning.filename for warning in told} == {__file__}


def test_the_rounds_of_a_loop_can_be_set():
    model = fake(lambda request: "Not yet.")
    s = peter("Improve it", ns={}, model=model, until=lambda s: False, budget={"runs": 2})
    assert s.turns == 2 and len(model.requests) == 2


@pytest.fixture
def recording(monkeypatch):
    """A recording that has the code for some prompts. Gives the dict of them, and what was looked up."""
    recorded, seen = {}, []

    def lookup(prompt, key, options):
        seen.append((prompt, key, _config.get("replay")))
        return prompt if prompt in recorded else None

    def play(prompt, ns):
        exec(recorded[prompt], ns)
        return peter(prompt, ns=ns, model=fake([code("pass"), f"replayed {prompt}"]), replay="live")

    module = types.SimpleNamespace(lookup=lookup, play=play, model_of_replay=lambda: None)
    monkeypatch.setitem(sys.modules, "pyptr._replaying", module)
    return recorded, seen


def test_replay(recording):
    recorded, seen = recording
    recorded["Known"] = "x = 1"
    ns, model = {}, fake("ok")
    assert peter("Known", ns=ns, model=model).text == "replayed Known" and ns["x"] == 1 and not model.requests
    assert peter("Known", ns=ns, model=model, replay="live").text == "ok"
    assert peter("New", ns=ns, model=model).text == "ok"
    assert seen == [("Known", __file__, "auto"), ("New", __file__, "auto")]
    with pytest.raises(ReplayError):
        peter("New", ns=ns, model=model, replay="replay")
    assert seen[-1][2] == "replay" and len(model.requests) == 2


def test_replay_of_a_whole_conversation(recording):
    recorded, _ = recording
    recorded |= {"First": "total = sum(data)", "Then": "total += 1"}
    total = None
    model = fake("live")
    s = peter("First", [1, 2], model=model)
    assert total == 3  # the names of the function, and the objects of the call
    assert s("Then") is s and total == 4
    assert (s.turns, s.text, s.status, len(s.messages)) == (2, "replayed Then", "done", 8) and not model.requests
    s("And this", model=model)
    assert s.turns == 3 and s.text == "live" and "replayed First" in [m.text for m in model.requests[0].messages]


def test_await_is_answered_from_a_recording():
    from pyptr import record

    model = fake([code("x = 1"), "One.", code("x += 1"), "Two.", code("y = 1"), "Ours.", "live"])
    harness = tailor(model=model)

    async def main(**options):
        x = 0
        record("work.ipynb")
        s = await peter.aio("Make x", model=model, **options)
        assert (s.text, x) == ("One.", 1)
        assert await peter.aio("Then", session=s, **options) is s and (s.text, x) == ("Two.", 2)
        assert (await harness.aio("Make y", ns={}, **options)).text == "Ours." and len(model.requests) == 6

    asyncio.run(main())
    asyncio.run(main())
    asyncio.run(main(replay="replay"))
    with pytest.raises(ReplayError, match="New"):
        peter.aio("New", ns={}, model=model, replay="replay")
    with pytest.raises(ConfigError, match="works only with"):
        peter.aio("Make x", ns={}, model=model, parallel=2)
    assert asyncio.run(peter.aio("New", ns={}, model=model)).text == "live"


def test_a_stream_is_not_answered_from_a_recording():
    from pyptr import record

    record("work.ipynb")
    model = fake(["One.", "Two."])
    peter("Say", ns={}, model=model)
    record("work.ipynb")
    with pytest.raises(ReplayError, match=r"peter\.stream\(\) and a session built with run=False are not answered"):
        peter.stream("Say", ns={}, model=model, replay="replay")
    assert list(peter.stream("Say", ns={}, model=model))[-1].type == "run_end" and len(model.requests) == 2


def test_the_next_magic_goes_on_with_a_replayed_session(monkeypatch):
    from pyptr import _jupyter, record

    monkeypatch.setattr(_jupyter, "_current", None)
    model = fake(["One.", "Two."])
    record("work.ipynb")
    peter("First", ns={}, model=model)("Second")
    record("work.ipynb")
    s = peter("First", ns={}, model=model)
    assert _jupyter._current is s
    _jupyter._current = None
    assert s("Second") is s is _jupyter._current and len(model.requests) == 2


def test_the_options_of_a_replayed_call_count(isolated, capsys, monkeypatch):
    from pyptr import record

    record("work.ipynb")
    first, other = fake([code("x = 1"), "One."]), fake(["Two."])
    peter("Make x", ns={}, model=first)
    record("work.ipynb")  # counts from the start again
    monkeypatch.setattr(_config, "can_ask", lambda: True)
    s = peter("Make x", ns={}, model=other, name="fit", mode="manual", quiet=True)
    assert (s.text, s.name, s.mode, s.ns["x"]) == ("One.", "fit", "manual", 1) and not other.requests
    assert capsys.readouterr().out == ""
    s("Go on", mode="edits")
    assert other.requests and s.turns == 2 and s.mode == "edits"
    record("work.ipynb")
    with pytest.raises(ConfigError, match="mode"):
        peter("Make x", ns={}, model=other, mode="plam")


def test_the_value_of_a_replayed_first_turn_goes_with_the_turn():
    from pyptr import record

    model = fake([code("peter.ret(1)"), "One."])
    for _ in range(2):  # live, then replayed
        record("work.ipynb")
        s = peter("First", ns={}, model=model, returns=int)
        assert (s.value, s.fork().value, s.fork(0).value) == (1, 1, None)
        s.rewind(0)
        assert s.value is None
        s.redo()
        assert s.value == 1
    assert len(model.requests) == 2


def test_the_words_of_a_steer_do_not_answer_a_new_call():
    from pyptr import record

    started, steered = threading.Event(), threading.Event()

    def first(request):
        started.set()
        assert steered.wait(60)
        return code("x = 1")

    record("work.ipynb")
    s = peter("Start", ns={}, model=fake([first, "Started."]), background=True)
    assert started.wait(60)
    s("Go on")
    steered.set()
    s.wait()
    record("work.ipynb")
    model = fake(["Anew."])
    s = peter("Start", ns={}, model=model)
    assert s("Go on", model=model).text == "Started." and not model.requests
    record("work.ipynb")
    assert peter("Go on", ns={}, model=model).text == "Anew."


def test_teams_are_answered_from_a_recording():
    from pyptr import record

    model = fake(lambda request: "Done." if request.messages[-1].role == "tool" else code("peter.ret(2 * item)"))
    for _ in range(2):
        record("work.ipynb")
        team = peter("Double it", [1, 2], parallel=2, model=model, ns={})
        alone = peter("Say", agents={"role": "explorer"}, model=model, ns={"item": 1})
        assert [s.value for s in team.members.values()] == [2, 4] and alone.status == "done"
    assert len(model.requests) == 6
    record("work.ipynb")
    team = peter("Double it", [1, 2], parallel=2, model=model, ns={}, replay="replay")
    assert team.status == "done" and len(model.requests) == 6


def test_a_replay_says_which_model_the_calls_get(monkeypatch):
    from pyptr import _replaying

    mine = fake("mine")
    monkeypatch.setattr(_replaying, "model_of_replay", lambda: mine)
    assert peter("Go", ns={}, model="opus").text == "mine"
    assert list(peter.stream("Go", ns={}, model="opus"))[-1].type == "run_end"
    assert asyncio.run(peter.aio("Go", ns={}, model="opus")).text == "mine"
    assert peter("Go", ns={}, model="opus", agents={"role": "explorer"}).text.endswith("mine")
    assert len(mine.requests) == 4
    assert peter("Is it?", "x", model=fake(0.9, kind="decision")) and len(mine.requests) == 4


def test_the_chat_in_a_cell(monkeypatch):
    from pyptr import _jupyter

    monkeypatch.setattr(_config, "can_ask", lambda: True)
    monkeypatch.setattr(_jupyter, "ui", lambda session: "a front end")
    monkeypatch.setattr(_jupyter, "chat", lambda session: ("chat", session))
    session = peter("a", ns={}, model=fake("ok"), quiet=True)
    assert peter(session=session) == ("chat", session)


def test_the_chat(monkeypatch):
    monkeypatch.setattr(_config, "can_ask", lambda: True)
    seen = []
    monkeypatch.setitem(sys.modules, "pyptr._console", types.SimpleNamespace(run=lambda s: seen.append(s) or s))
    s = peter()
    assert seen == [s] and s.status == "idle"
    old = peter("a", ns={}, model=fake("ok"))
    assert peter(session=old) is old and seen[-1] is old


def test_members():
    assert peter.describe([1, 2]) and callable(peter.sh)
    assert {"stream", "aio", "ret", "plot"} <= set(dir(peter))
    with pytest.raises(AttributeError, match="Did you mean"):
        peter.strem  # noqa: B018
    with pytest.raises(AttributeError, match="read-only"):
        peter.model = "opus"
    assert not hasattr(peter, "_repr_html_") and "peter" in repr(peter)


# ---------------------------------------------------------------- nested calls


def by_prompt(answers):
    """A model that answers by the last prompt: code first, then the text."""

    def reply(request):
        prompt = [m for m in request.messages if m.role == "user"][-1].content[-1].text
        first, then = answers[prompt]
        return then if first is None or request.messages[-1].role == "tool" else code(first)

    return fake(reply)


def test_a_thread_pool_as_the_only_caller(monkeypatch):
    """No code of the person is on the stack of such a thread: the names are those of the script."""
    from concurrent.futures import ThreadPoolExecutor, thread

    main = types.SimpleNamespace(xs=[1])
    monkeypatch.setitem(sys.modules, "__main__", main)
    before = dict(vars(thread))
    with ThreadPoolExecutor(1) as pool:
        s = pool.submit(peter, "go", main.xs, model=fake([code("n = len(xs)"), "ok"])).result()
    assert s.ns is vars(main) and main.n == 1 and s.objects == {"n": 1} and vars(thread) == before


def test_a_sub_agent():
    ns = {"xs": [1]}
    model = by_prompt({
        "go": ("r = peter('sub', xs)\ntext, y2 = r.text, r.objects['y']", "ok"),
        "sub": ("y = 5\nxs.append(2)", "sub done"),
    })  # fmt: skip
    s = peter("go", ns=ns, model=model)
    child = s.children[0]
    assert (ns["text"], ns["y2"], ns["xs"]) == ("sub done", 5, [1, 2]) and "y" not in ns, s.messages[2].text
    assert child.parent is s and child.kind == "child" and child.mode == s.mode and child.file == s.file
    assert len(s.usage.rows) == 4 and len(child.usage.rows) == 2 and s.cost == 0.0
    assert _store.last() is s


def test_a_sub_agent_with_its_own_namespace():
    model = by_prompt({"go": ("mine = {}\n_ = peter('sub', ns=mine)", "ok"), "sub": ("y = 5", "done")})
    s = peter("go", ns={}, model=model)
    assert s.ns["mine"]["y"] == 5


def test_sub_agents_have_limits():
    calls = "for i in range(21):\n    _ = peter('sub')"
    s = peter("go", ns={}, model=by_prompt({"go": (calls, "ok"), "sub": (None, "done")}))
    assert "Too many peter() calls" in s.messages[2].text and len(s.children) == 20
    deep = by_prompt({"go": ("peter('go')", "ok")})
    s = peter("go", ns={}, model=deep)
    depth, at = 0, s
    while at.children:
        depth, at = depth + 1, at.children[0]
    assert depth == min(2, _config.get("subagents.max_depth")) and s.status == "done"


@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.parametrize("start", ["peter('sub')", "parallel(['sub'])"])
def test_a_team_that_an_agent_starts_is_no_level_of_its_own(start, depth):
    """`subagents.max_depth` counts agents. One is told that it may start others only where it may."""
    model = by_prompt({"go": ("parallel(['sub'])", "ok"), "sub": (start, "ok")})
    call = {"ns": {"parallel": parallel}, "model": model}
    with _config.override(**{"subagents.max_depth": depth}):
        peter("go", **call)
        first, last = model.requests[: depth + 1], model.requests[depth + 1 :]
        assert ["starts a sub-agent" in request.system for request in first] == [True] * depth + [False]
        refused = ["cannot start another one" in request.messages[-1].text for request in last]
        assert refused == [True] + [False] * depth  # the deepest one ends first
        parallel(["sub"], **call)
    assert len(model.requests) == 2 * (depth + 1) + 2 * depth  # the person's own team stands where "go" stood


def test_a_team_that_goes_on_is_a_level():
    """`team("...")` makes an agent of the team, and what its code starts is a level below it."""
    model = by_prompt({
        "go": ("parallel(['sub'])('a')", "ok"),
        "a": ("parallel(['sub'])('b')", "ok"),
        "b": ("peter('sub')", "ok"),
        "sub": (None, "ok"),
    })  # fmt: skip
    with _config.override(**{"subagents.max_depth": 2}):
        peter("go", ns={"parallel": parallel}, model=model)
    told, refused = model.requests[4:6]  # after those of "go", "sub", "a" and "sub"
    assert "starts a sub-agent" not in told.system and "cannot start another one" in refused.messages[-1].text


def test_only_so_many_sub_agents_at_once():
    opened = threading.Event()
    many = """
        team, told = [], ""
        while not told:
            try:
                team.append(peter("sub", background=True))
            except Exception as error:
                told = str(error)
        opened.set()
        for s in team:
            s.wait()
        last = peter("sub").text
    """

    def reply(request):
        if request.messages[0].content[-1].text == "sub":
            opened.wait(60)
            return "done"
        return "ok" if request.messages[-1].role == "tool" else code(textwrap.dedent(many))

    with _config.override(**{"subagents.max_active": 3}):
        s = peter("go", ns={"opened": opened}, model=fake(reply))
    assert "There are 3 sub-agents at work" in s.ns["told"] and len(s.ns["team"]) == 3, s.messages[2].text
    assert s.ns["last"] == "done"


def test_a_failing_sub_agent_is_an_error_in_the_code():
    broken = Message("assistant", [], stop_reason="error", error="HTTP 401: no")
    s = peter("go", ns={"bad": fake([broken])}, model=fake([code("peter('sub', model=bad)"), "ok"]))
    assert "ProviderError" in s.messages[2].text and s.status == "done" and s.children[0].status == "error"


def test_the_budget_holds_for_sub_agents():
    model = by_prompt({"go": ("_ = peter('sub')\n_ = peter('sub')", "ok"), "sub": (None, "done")})
    with pytest.raises(PyptrError) as caught:
        peter("go", ns={}, model=model, budget={"turns": 2})
    assert caught.value.session.status == "budget" and len(model.requests) == 2


def test_the_chat_is_not_for_model_code():
    s = peter("go", ns={}, model=fake([code("peter()"), "ok"]))
    assert "NobodyToAsk" in s.messages[2].text


# ---------------------------------------------------------------- stream and await


def test_stream():
    xs = [1]
    model = fake([code("n = len(xs)"), "All of it."])
    events = list(peter.stream("Go", xs, model=model))
    assert "".join(event.delta for event in events if event.type == "text") == "All of it."
    assert events[-1].type == "run_end" and attached(model) == ["xs"] and _store.last().objects == {"n": 1}


def test_the_events_of_a_tool_call_come_together_and_listeners_hear_them_at_once():
    seen = []
    s = peter("Hello", ns={"seen": seen}, model=fake(["ok", code("print(1)\nseen.append('ran')"), "ok"]))
    s.on("tool_start", lambda event: seen.append("heard"))
    for event in s.stream("Go"):
        if event.type.startswith("tool_"):
            seen.append(event.type)
    assert seen == ["heard", "ran", "tool_start", "tool_output", "tool_end"]


def test_the_prompt_of_a_stream_that_is_never_read_goes_with_the_next_one():
    model = fake(["ok", "ok"])
    s = peter("Go", ns={}, model=model)
    s.stream("Never read")
    s("Next")
    assert [m.text for m in model.requests[1].messages if m.role == "user"][1:] == ["Never read", "Next"]


def test_a_stream_that_is_left():
    model = fake([code("x = 1"), "ok"])
    for event in peter.stream("Go", ns={}, model=model):
        if event.type == "tool_end":
            break
    del event
    import gc

    gc.collect()
    assert _store.last().status == "aborted" and len(model.requests) == 1


def test_stream_raises_as_the_call_does():
    seen = []
    with pytest.raises(MaxTurns):
        for event in peter.stream("Go", ns={}, model=fake([code("1")]), max_turns=1):
            seen.append(event.type)
    assert seen[-1] == "run_end"
    with pytest.raises(ConfigError, match="works only with"):
        peter.stream("Go", ns={}, model=fake("ok"), parallel=2)


def test_a_question_has_no_events():
    model = fake("free text")
    calls = (peter.stream, peter("Go", ns={}, model=fake("ok")).stream, tailor(quiet=True).stream)
    for call in calls:
        with pytest.raises(ConfigError, match="choices= is for one System 1 question"):
            call("Which one?", {"k": 1}, choices=["a", "b"], model=model)
        with pytest.raises(ConfigError, match=r"no events to stream\.\nUse peter\(\.\.\.\) or peter\.aio"):
            call("Is it?", {"k": 1}, returns=bool)
        with pytest.raises(ConfigError, match=r"peter\.stream\(\) takes no background="):
            call("Go", background=True)
    assert not model.requests


def test_events_can_be_copied_and_pickled():
    event = Event("text", data={"delta": "x"})
    for other in (copy.copy(event), copy.deepcopy(event), pickle.loads(pickle.dumps(event))):
        assert other == event and other.delta == "x"
    with pytest.raises(AttributeError, match="nothing"):
        _ = event.nothing


def test_a_question_about_a_session():
    s = peter("Go", ns={}, model=fake("It worked."))
    judge = fake(lambda state, question: 0.9 if "It worked." in str(state) else 0.1, kind="decision")
    assert s("Did it succeed?", model=judge) and s.turns == 1


def test_stream_and_aio_say_when_to_run():
    for call in (peter.stream, peter.aio):
        with pytest.raises(ConfigError, match="takes no background="):
            call("Go", ns={}, model=fake(["ok"]), background=True)


@pytest.mark.parametrize("member", ["stream", "aio"])
def test_a_command_for_stream_or_aio_is_told_to_be_an_ordinary_prompt(member):
    model = fake(["ok"])
    with pytest.warns(UserWarning, match=rf"peter\.{member}\(\) does not run /goal and /loop") as caught:
        call = getattr(peter, member)("/goal x is 3", ns={}, model=model)
    assert caught[0].filename == __file__
    list(call) if member == "stream" else asyncio.run(call)
    assert model.requests[0].messages[-1].text.endswith("/goal x is 3")


@pytest.mark.parametrize("call", [{"mode": "wrong"}, {"model": "nobody/nothing"}, {"max_turns": 1}])
def test_the_traceback_of_a_refused_call_has_no_frame_of_pyptr(call):
    with pytest.raises(PyptrError) as caught:
        peter("Go", ns={}, **{"model": fake([code("1"), "ok"])} | call)
    assert len(caught.traceback) == 1


def test_the_traceback_keeps_the_code_of_the_person():
    def good(session):
        raise ConfigError("mine")

    with pytest.raises(ConfigError) as caught:
        peter("Go", ns={}, model=fake(["ok"]), until=good)
    assert [entry.name for entry in caught.traceback][1:] == ["good"]


def test_ctrl_c_shows_no_way_through_pyptr(monkeypatch):
    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(Session, "go", stop)
    with pytest.raises(KeyboardInterrupt) as caught:
        peter("Go", ns={}, model=fake("ok"))
    assert [entry.name for entry in caught.traceback][1:] == ["stop"]  # which is not of pyptr


def test_ipython_shows_an_error_without_the_frames_of_pyptr(monkeypatch):
    shell = types.SimpleNamespace(InteractiveTB=types.SimpleNamespace(structured_traceback=traceback.format_exception))
    monkeypatch.setitem(sys.modules, "IPython", types.SimpleNamespace(get_ipython=lambda: shell))
    with pytest.raises(ConfigError) as caught:
        _store.resume("no such session")
    text = "".join(caught.value._render_traceback_())
    assert '_store.resume("no such session")' in text and str(caught.value) in text and "_store.py" not in text


def test_aio():
    async def main():
        xs = [1]
        loop, ticks = asyncio.get_running_loop(), []
        waiter = loop.create_future()
        ns = {"waiter": waiter}
        loop.call_later(0.01, waiter.set_result, "from the loop")
        loop.call_soon(ticks.append, 1)
        s = await peter.aio("Go", xs, ns=ns, model=fake([code("got = await waiter"), "ok"]))
        return s, ticks

    s, ticks = asyncio.run(main())
    assert s.status == "done" and s.objects == {"got": "from the loop"} and ticks, s.messages[2].text


def test_aio_raises_and_cancels():
    async def main():
        with pytest.raises(MaxTurns):
            await peter.aio("Go", ns={}, model=fake([code("1")]), max_turns=1)
        started = asyncio.Event()
        ns = {"started": started}
        task = asyncio.ensure_future(
            peter.aio("Go", ns=ns, model=fake([code("import asyncio\nstarted.set()\nawait asyncio.sleep(600)"), "ok"]))
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return _store.last()

    s = asyncio.run(main())
    s.wait(60)
    assert s.status == "aborted"


@pytest.mark.parametrize("new", [False, True])
@pytest.mark.parametrize("how", ["call", "background", "aio", "stream"])
def test_a_call_refused_at_the_start_leaves_nothing_behind(monkeypatch, how, new):
    model = fake("ok")
    s = None if new else new_session(ns={}, model=model)
    options = {"session": s, "model": model, "table": [1]} | ({"ns": {}} if new else {})
    with monkeypatch.context() as patch, pytest.raises(ConfigError, match="working directory") as caught:
        patch.setattr(Path, "cwd", Path("no such folder").stat)
        if how == "aio":
            asyncio.run(peter.aio("Refused", **options))
        elif how == "stream":
            list(peter.stream("Refused", **options))
        else:
            peter("Refused", background=how == "background", **options).wait()
    s = caught.value.session if new else s
    s("Next")
    assert "table" not in s.ns
    sent = " ".join(m.text for m in model.requests[0].messages)
    assert "Next" in sent and "Refused" not in sent and not attached(model)


def test_a_stream_of_agent_code_that_fails_after_its_start_is_not_taken_back():
    text = """
mine = peter("First", model=sub, run=False)
try:
    mine.stream("Second", table=[1], max_turns=1)
except Exception as error:
    told = type(error).__name__
"""
    sub = fake([code("y = 1"), "ok"])
    ns = peter("Go", ns={"sub": sub}, model=fake([code(text), "ok"])).ns
    assert ns["told"] == "MaxTurns" and ns["mine"].ns["table"] == [1] and not ns["mine"].has_work()


def test_a_refused_call_does_not_disturb_the_run_of_another_one():
    refused = threading.Event()
    model = fake([lambda request: "Both." if refused.wait(60) else "", "Again."])
    s = new_session(ns={}, model=model)

    async def main():
        first, second = (asyncio.ensure_future(s.aio(text)) for text in ("One", "Two"))
        with pytest.raises(ConfigError, match="is running"):
            await second
        refused.set()
        await first

    asyncio.run(main())
    assert s.text == "Both." and len(model.requests) == 1  # which had both prompts
    assert [m.text for m in s.messages if m.role == "user"][-1] == "Two"


def test_aio_whose_loop_ends_before_its_code():
    """Code that catches the first stops gets another one, though the loop is closed by then."""
    ns = {"started": threading.Event()}
    text = """
import time
started.set()
for n in range(40):
    try:
        time.sleep(0.2)
    except BaseException:
        if n > 7:
            raise
"""

    async def main():
        task = asyncio.ensure_future(peter.aio("Go", ns=ns, model=fake([code(text), "ok"])))
        await asyncio.to_thread(ns["started"].wait)
        task.cancel()

    loop = asyncio.new_event_loop()  # closed without waiting for the thread of the run, as the asyncio prompt does
    loop.run_until_complete(main())
    loop.run_until_complete(asyncio.sleep(0))
    loop.close()
    s = _store.last()
    s.wait(60)
    assert s.status == "aborted" and ns["n"] < 39


def test_aio_rebinds_the_variables_of_the_function():
    async def main():
        x, y, z = 1, 1, 1

        async def other():
            nonlocal z
            z = 7

        await peter.aio("Go", model=fake([code("x = 2"), "ok"]))
        assert x == 2
        go = [peter.aio("Go", model=fake([code(text), "ok"])) for text in ("x = 3", "y = 5")]
        await asyncio.gather(*go, other())
        assert (x, y, z) == (3, 5, 7)

    asyncio.run(main())


def test_aio_made_in_a_function_that_has_returned():
    def made():
        x = 1
        return peter.aio("Go", x, model=fake([code("x += 1"), "ok"]))

    assert asyncio.run(made()).objects == {"x": 2}


def test_a_background_run_writes_nothing_back():
    x = 1
    s = peter("Go", model=fake([code("x = 2"), "ok"]), background=True).wait()
    assert x == 1 and s.objects["x"] == 2


def test_aio_with_a_decision():
    assert bool(asyncio.run(peter.aio("Is it?", "x", model=fake(0.9, kind="decision"))))


def test_aio_in_model_code():
    model = by_prompt({"go": ("r = (await peter.aio('sub')).text", "ok"), "sub": ("y = 1", "sub done")})
    s = peter("go", ns={}, model=model)
    assert s.ns["r"] == "sub done", s.messages[2].text


# ---------------------------------------------------------------- the examples of the brief


def test_example_steered_session():
    adata = [0.12, 0.3]
    s = peter("Load the counts", model=fake("loaded")) | "Run a PCA"
    s("Plot PC1 against PC2", model=fake("plotted", name="opus"))
    assert s.turns == 3 and s.text == "plotted"
    qc = peter("Run QC on adata", adata, model=fake([code("peter.ret([x < 0.2 for x in adata])"), "ok"]))
    assert qc.value == [True, False]
    fork = qc.fork()("Try a 10% cut-off as well", model=fake("tried"))
    assert fork is not qc and qc.turns == 1


def test_example_routing():
    hard = fake(lambda state, question: 0.9 if "hard" in str(state) else 0.1, kind="decision")
    opus, haiku = fake("ok", name="opus"), fake("ok", name="haiku")
    for task in ["a hard one", "an easy one"]:
        is_hard = peter("Is this task subtle enough to need the strongest model?", task, model=hard)
        peter("Do this task.", task, model=opus if is_hard else haiku, mode="auto")
    assert len(opus.requests) == len(haiku.requests) == 1


def test_example_plan_then_auto():
    ns = {}
    plan = peter("Clean up", ns=ns, mode="plan", model=fake([code("open('a.txt', 'w').close()"), "The plan."]))
    assert plan.text == "The plan." and "plan" in plan.messages[2].text
    plan("Go ahead with that plan", mode="auto", model=fake([code("done = 1"), "ok"]))
    assert ns["done"] == 1


def test_example_sub_agents():
    cohorts = ["a", "b"]
    team = peter("Summarise this cohort", cohorts, parallel=2, model=fake("short"), ns={})
    assert [s.text for s in team.children] == ["short", "short"]


def test_example_replay(tmp_path):
    s = peter("Set x", ns={}, model=fake([code("x = 1"), "ok"]), replay="live")
    assert s.notebook.exists()
