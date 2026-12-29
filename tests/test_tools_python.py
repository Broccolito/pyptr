"""The python tool: what the model reads, what is recorded, undo, figures, interruption."""

# ruff: noqa: F811  (fixtures of test_tools)

from __future__ import annotations

import signal
import threading
from pathlib import Path

import pytest

from pyptr import _gate, _registry
from pyptr._types import Image
from test_tools import Person, call, clean, make_run, python  # noqa: F401

pytestmark = pytest.mark.usefixtures("clean")


def test_objects_persist(make_run):
    run = make_run()
    assert "[Names added: x" in python(run, "x = [1]").text
    assert python(run, "x.append(2)\nx").text.startswith("[1, 2]")
    assert run.session.ns["x"] == [1, 2]


def test_an_error_is_a_result_with_a_traceback(make_run):
    result = python(make_run(), "a = 1\n1 / 0")
    assert result.is_error
    assert "ZeroDivisionError" in result.text
    assert result.details["status"] == "error"


def test_the_entry_of_a_call(make_run):
    run = make_run()
    python(run, "print('hi')\nx = 1\nx")
    (entry,) = run.session.entries
    assert {key: entry[key] for key in ("type", "turn", "call", "code", "status", "images", "record")} == {
        "type": "code",
        "turn": 1,
        "call": "c1",
        "code": "print('hi')\nx = 1\nx",
        "status": "ok",
        "images": 0,
        "record": True,
    }
    assert entry["output"].startswith("hi\n")
    assert entry["outputs"]
    assert entry["changes"]["added"] == ["x"]
    assert entry["elapsed"] >= 0


def test_only_inspection_can_stay_out_of_the_notebook(make_run):
    run = make_run()
    python(run, "1", record=False)
    python(run, "x = 1", record=False)
    assert [entry["record"] for entry in run.session.entries] == [False, True]


def test_undo_of_a_call(make_run):
    run = make_run()
    python(run, "x = [1]")
    python(run, "x.append(2)\nopen('a.txt', 'w').write('1')")
    run.session.checkpoints.rewind(run.session.ns, to=2)
    assert run.session.ns["x"] == [1]
    assert not Path("a.txt").exists()


def test_what_cannot_be_undone_is_told(make_run, monkeypatch):
    run = make_run()
    seen = []

    def after(ns, *, spawned=False):
        seen.append(spawned)
        return ["note: big cannot be undone."]

    monkeypatch.setattr(run.session.checkpoints, "after", after)
    assert python(run, "import subprocess\nsubprocess.run(['touch', 'b.txt'])").text.endswith(
        "\nnote: big cannot be undone."
    )
    assert seen == [True]


def test_plan_mode_throws_assignments_away(make_run):
    run = make_run("plan")
    run.session.ns["x"] = 1
    assert python(run, "y = x + 1\ny").text == "2"
    assert "y" not in run.session.ns
    assert run.session.entries[0]["record"] is False


# ---------------------------------------------------------------- the gate


def test_refused_before_it_runs(make_run):
    run = make_run()
    result = python(run, "x = 1\nexit()")
    assert "Permission denied" in result.text
    assert "Nothing in this call ran." in result.text
    assert "x" not in run.session.ns
    assert run.session.entries[0]["status"] == "blocked"


def test_refused_while_it_runs(make_run, isolated):
    _gate.permissions(deny="write(*.csv)", scope="session")
    run = make_run()
    result = python(run, "x = 1\nopen('out' + chr(46) + 'csv', 'w')\ny = 2")
    assert result.is_error
    assert "Permission denied" in result.text
    assert run.session.ns["x"] == 1
    assert "y" not in run.session.ns
    assert run.session.named("tool_end")[0].refused
    assert not (isolated / "out.csv").exists()


def test_a_refusal_that_the_code_hides_is_told(make_run):
    _gate.permissions(deny="write(*.csv)", scope="session")
    text = python(
        make_run(), "try:\n    open('out' + chr(46) + 'csv', 'w')\nexcept BaseException:\n    pass\n'fine'"
    ).text
    assert "fine" in text
    assert "Permission denied" in text


# ---------------------------------------------------------------- output


def test_output_is_streamed_without_secrets(make_run, monkeypatch):
    monkeypatch.setenv("DEMO_API_KEY", "demo-value-123456789")
    run = make_run()
    result = python(run, "print('a')\nfor part in ('demo-value-', '123456789'):\n    print(part, end='')\nprint('z')")
    pieces = [event.text for event in run.session.named("tool_output")]
    assert "".join(pieces).startswith("a\n")
    assert "".join(pieces).endswith("z\n")
    assert "demo-value" not in "".join(pieces) + result.text
    assert all(event.id == "c1" for event in run.session.named("tool_output"))


def test_the_last_line_before_a_long_computation_is_shown(make_run):
    shown = threading.Event()
    run = make_run()
    run.session.emit = lambda type, **data: [shown.set()] * 0 if "two" in data.get("text", "") else []
    run.session.ns["shown"] = shown
    assert python(run, "print('one')\nprint('two')\nshown.wait(60)").text.split()[2] == "True"


def test_many_small_writes_are_few_events(make_run):
    run = make_run()
    python(run, "for i in range(3000):\n    print(i)")
    pieces = [event.text for event in run.session.named("tool_output")]
    assert "".join(pieces) == "".join(f"{i}\n" for i in range(3000))
    assert len(pieces) < 1000


def test_long_output_is_cut_once_with_a_handle(make_run):
    text = python(make_run(), "print('word ' * 20000)\nx = 1").text
    assert text.count("peter.out(") == 1
    assert "[Names added: x" in text


FIGURES = """
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
for i in range({}):
    plt.figure()
    plt.plot([1, i])
"""


def test_figures_go_to_a_model_with_vision(make_run):
    result = python(make_run(), FIGURES.format(2))
    assert [type(block) for block in result.content[1:]] == [Image, Image]


def test_figures_for_a_model_without_vision_are_told(make_run):
    result = python(make_run(images=False), FIGURES.format(1))
    assert len(result.content) == 1
    assert "[1 of 1 figures not attached: this model does not take images.]" in result.text


def test_no_more_than_three_figures(make_run):
    result = python(make_run(), FIGURES.format(5))
    assert len(result.content) == 4
    assert "[2 of 5 figures not attached: at most 3 per call.]" in result.text


# ---------------------------------------------------------------- stopping


def test_the_timeout_of_the_call_goes_before_the_setting(make_run):
    run = make_run(timeout=600)
    result = python(run, "x = 1\nwhile True: pass", timeout=0.3)
    assert result.is_error
    assert result.details["status"] == "timeout"
    assert run.session.ns["x"] == 1
    assert python(make_run(timeout=0.3), "while True: pass").details["status"] == "timeout"


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_a_timeout_that_is_none_does_not_count(make_run, timeout):
    assert python(make_run(timeout=0.3), "while True: pass", timeout=timeout).details["status"] == "timeout"


def test_nobody_there_means_a_limit(make_run, monkeypatch):
    from pyptr import _evaluate

    seen = []
    real = _evaluate.evaluate
    monkeypatch.setattr(
        _evaluate, "evaluate", lambda code, ns, **kw: seen.append((kw["timeout"], kw["loop"])) or real(code, ns, **kw)
    )
    python(make_run(ui=Person(can_ask=False)), "1")
    run = make_run()
    run.loop = "the loop"
    monkeypatch.setattr(_evaluate, "evaluate", lambda code, ns, **kw: seen.append((kw["timeout"], kw["loop"])) or 1 / 0)
    python(run, "1")
    assert seen == [(3600.0, None), (None, "the loop")]


def test_cancel_stops_the_code(make_run):
    run = make_run()
    run.session.ns["cancel"] = run.cancel
    result = python(run, "x = 1\ncancel.set()\nwhile True: pass")
    assert result.is_error
    assert run.session.ns["x"] == 1
    assert run.session.entries[0]["status"] == result.details["status"]


def test_ctrl_c_is_settled_then_raised(make_run):
    run = make_run()
    run.session.ns["stop"] = lambda: signal.raise_signal(signal.SIGINT)
    with pytest.raises(KeyboardInterrupt) as caught:
        python(run, "x = 1\nstop()\ny = 2")
    result = caught.value.result
    assert result.is_error
    assert result.details["status"] == "interrupt"
    assert run.session.ns["x"] == 1
    assert "y" not in run.session.ns
    assert run.session.entries[0]["status"] == "interrupt"
    assert run.session.named("tool_end")[0].result.is_error
    assert run.call_id is None


def test_code_on_the_lane_of_another_thread(make_run):
    run, results = make_run(), []
    worker = threading.Thread(
        target=lambda: results.append(python(run, "import threading\nthreading.current_thread().name"))
    )
    worker.start()
    run.lane.pump(lambda: not worker.is_alive())
    worker.join()
    assert threading.current_thread().name in results[0].text


def test_a_registered_python_tool_takes_the_place(make_run):
    from pyptr._types import Tool

    _registry.add_tool(Tool("python", "", {"type": "object"}, lambda ctx, code: code.upper(), source="user"))
    assert call(make_run(), "python", code="x").text == "X"
