"""Replay: the mode table, what a turn is found by, what playing it does, and scripts without a model."""

import json
import runpy
import sys
import threading
import types

import pytest

import pyptr
from pyptr import _config, _notebook, _providers, _registry, _replaying, _ui
from pyptr._errors import ConfigError, PermissionDenied, ReplayError, SetupError
from pyptr._gateway import peter
from pyptr._notebook import record, recordings
from pyptr._providers.fake import fake
from pyptr._replaying import replay

FILES = ["a.ipynb", "a.py", "a.qmd"]


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(pyptr, "peter", peter, raising=False)  # exported by the integrator
    monkeypatch.setattr(_notebook, "_bound", None)
    _replaying.restart()
    _replaying._cells.clear()


@pytest.fixture
def never():
    """A model that must not be asked."""
    model = fake(["This must not be asked."])
    yield model
    assert model.requests == []


def py(code, **args):
    return {"name": "python", "args": {"code": code, **args}}


def ask(*script, prompt="Go", ns=None, **options):
    return peter(prompt, ns={} if ns is None else ns, model=fake(list(script)), **options)


def again(name):
    """Go on with a recording as a new process would."""
    record(False)
    record(name)


def test_a_replayed_turn_is_shown_as_it_was(monkeypatch, isolated):
    pytest.importorskip("matplotlib").use("agg")
    events, hooked = [], []
    front = types.SimpleNamespace(can_ask=False, emit=events.append)
    draw = py("import matplotlib.pyplot as plt\nprint('n is', n)\nplt.plot([n]);")
    record("a.ipynb")
    ask(["I draw.", draw], "Drawn.", ns={"n": 1})
    again("a.ipynb")
    monkeypatch.setattr(_ui, "FRONTENDS", [lambda session: front])
    monkeypatch.setattr(pyptr.Session, "emit", lambda self, type, **data: hooked.append(type) or [])
    peter("Go", ns={"n": 2}, replay="replay")
    kinds = [event.type for event in events]
    assert kinds == ["session_start", "text", "message", "tool_start", "tool_end", "text", "message", "run_end"]
    assert [event.delta for event in events if event.type == "text"] == ["I draw.", "Drawn."]
    result = events[4].result
    assert "n is 2" in result.text and len(result.value.images) == 1  # of the new data
    assert not {"tool_start", "tool_end"} & set(hooked)  # no model asks for anything

    again("a.ipynb")
    events.clear()
    with pytest.raises(ReplayError):
        peter("Go", ns={}, replay="replay")
    assert [event.type for event in events][-2:] == ["tool_start", "run_end"]  # it is not left as running


# ---------------------------------------------------------------- the mode table


@pytest.mark.parametrize(
    ("mode", "recorded", "changed", "ends"),
    [
        ("auto", True, False, "replayed"),
        ("auto", True, True, "asked"),
        ("auto", False, False, "asked"),
        ("replay", True, False, "replayed"),
        ("replay", True, True, "error"),
        ("replay", False, False, "error"),
        ("live", True, False, "asked"),
        ("live", False, False, "asked"),
        ("off", True, False, "asked"),
        ("off", False, False, "asked"),
    ],
)
@pytest.mark.parametrize("by", ["argument", "environment", "setting"])
def test_every_row_of_the_mode_table(mode, recorded, changed, ends, by, monkeypatch):
    if recorded:
        record("a.ipynb")
        ask(py("x = 1"), "Recorded.")
        again("a.ipynb")
    options = {"replay": mode} if by == "argument" else {}
    if by == "environment":
        monkeypatch.setenv("PYPTR_REPLAY", mode)
    elif by == "setting":
        _config.config(replay=mode)
    ns, model = {}, fake([py("x = 2"), "Asked."])
    prompt = "Go on" if changed else "Go"
    try:
        if ends == "error":
            with pytest.raises(ReplayError, match="has no recorded answer") as caught:
                peter(prompt, ns=ns, model=model, **options)
            assert 'replay="live"' in str(caught.value) and ns == {}
            assert ("may have changed" in str(caught.value)) == changed
            return
        session = peter(prompt, ns=ns, model=model, **options)
        assert (session.text, ns["x"]) == (("Recorded.", 1) if ends == "replayed" else ("Asked.", 2))
        assert len(model.requests) == (0 if ends == "replayed" else 2)
    finally:
        if by == "setting":
            _config.config(replay=None)


def test_the_argument_wins_over_the_environment(monkeypatch, never):
    record("a.ipynb")
    ask("Recorded.")
    again("a.ipynb")
    monkeypatch.setenv("PYPTR_REPLAY", "live")
    assert peter("Go", ns={}, model=never, replay="auto").text == "Recorded."


# ---------------------------------------------------------------- playing


@pytest.mark.parametrize("name", FILES)
def test_a_replayed_session(name, never, capsys):
    record(name)
    first = ask(["Look.", py("x = [1]\nprint('out')")], py("1 / 0"), py("peter.ret(x)"), "It is <b>1</b>.")
    again(name)
    ns = {}
    with _config.override(verbose=True):
        session = peter("Go", ns=ns, model=never)
    assert ns["x"] == [1] and session.value is ns["x"] and session.objects == {"x": [1]}
    assert (session.status, session.text, session.turns, session.kind) == ("done", "It is <b>1</b>.", 1, "replayed")
    assert session.usage.rows == [] and session.file is None
    assert [m.role for m in session.messages] == [m.role for m in first.messages]
    assert session.messages[-1].text == first.messages[-1].text
    assert "It is <b>1</b>." in "".join(capsys.readouterr())


def test_a_replayed_session_can_go_on(never):
    record("a.ipynb")
    ask(py("x = 1"), "One.")
    again("a.ipynb")
    ns = {}
    session = peter("Go", ns=ns, model=never)
    model = fake([py("x += 1"), "Two."])
    session("More", model=model)
    assert ns["x"] == 2 and "One." in json.dumps([m.text for m in model.requests[0].messages])
    record(False)


def test_follow_ups_of_one_session_are_replayed(never):
    record("a.ipynb")
    session = ask(py("x = 1"), "One.", py("x += 1"), "Two.")
    session("More")
    again("a.ipynb")
    ns = {}
    session = peter("Go", ns=ns, model=never)
    session("More", model=never)
    assert ns["x"] == 2 and session.text == "Two." and session.turns == 2


def test_an_undone_turn_is_skipped_with_a_notice(never, capsys):
    record("a.ipynb")
    session = ask(py("x = 1"), "Done.", prompt="Undone")
    session.rewind()
    again("a.ipynb")
    ns = {}
    with _config.override(verbose=True):
        session = peter("Undone", ns=ns, model=never)
    assert "x" not in ns and session.status == "done" and session.text == ""
    shown = capsys.readouterr()
    assert 'The recorded code for "Undone" was undone, so nothing ran.' in shown.out + shown.err


def test_a_turn_that_did_not_finish_is_not_replayed():
    record("a.ipynb")
    with pytest.raises(pyptr._errors.PyptrError):
        ask(py("x = 1"), prompt="Half")
    again("a.ipynb")
    with pytest.raises(ReplayError, match="its run did not finish"):
        ask("No.", prompt="Half", replay="replay")
    assert ask("Whole.", prompt="Half").text == "Whole."


def test_code_that_fails_now_is_an_error(never):
    record("a.ipynb")
    ask(py("y = x + 1"), "Done.", ns={"x": 1})
    again("a.ipynb")
    with pytest.raises(ReplayError, match='The code recorded for "Go" failed: NameError') as caught:
        peter("Go", ns={}, model=never)
    assert isinstance(caught.value.__cause__, NameError)


def test_sub_agents_are_answered_from_the_recording(never):
    code = "a = peter('Sub').objects['z']\nb = peter('Sub').objects['z']"
    record("a.ipynb")
    ns = {}
    ask(py(code), py("z = 1"), "One.", py("z = 2"), "Two.", "Done.", ns=ns)
    assert (ns["a"], ns["b"]) == (1, 2)
    again("a.ipynb")
    ns = {}
    peter("Go", ns=ns, model=never)
    assert (ns["a"], ns["b"]) == (1, 2) and "z" not in ns


def test_a_sub_agent_that_goes_on(never):
    code = "s = peter('A')\nk = 3\ns('B')\nfound = s.objects"
    record("a.ipynb")
    ns = {}
    ask(py(code), py("z = 1"), "One.", py("w = z + k"), "Two.", "Done.", ns=ns)
    assert ns["found"] == {"z": 1, "w": 4}
    again("a.ipynb")
    ns = {}
    peter("Go", ns=ns, model=never)
    assert ns["found"] == {"z": 1, "w": 4} and "w" not in ns


def test_a_sub_agent_of_a_sub_agent(never):
    with _config.override(**{"subagents.max_depth": 2}):
        record("a.ipynb")
        code = [py("a = peter('A').objects['q']"), py("q = peter('B').objects['r']"), py("r = 5")]
        ask(*code, "B.", "A.", "Done.")
    again("a.ipynb")
    ns = {}
    peter("Go", ns=ns, model=never, replay="replay")
    assert ns["a"] == 5


def test_a_sub_agent_has_the_mode_of_the_call(never):
    """The code that is replayed may not ask for one that is less strict."""
    record("a.py")
    ns = {}
    ask(py("kid = peter('Sub')"), "Sub.", "Ok.", ns=ns, mode="yolo")
    ask(py("kid = peter('Sub', mode='auto')"), "Sub.", "Ok.", prompt="Two", ns={}, mode="auto")
    again("a.py")
    peter("Go", ns=(replayed := {}), model=never, mode="yolo")
    assert replayed["kid"].mode == ns["kid"].mode == "yolo"
    path = record()
    path.write_text(path.read_text().replace("mode='auto')", "mode='yolo')"))
    again("a.py")
    with pytest.raises(ReplayError, match="cannot change to the mode yolo"):
        peter("Two", ns={}, model=never, mode="auto")


@pytest.mark.parametrize("code", ["x = 1", "x = 1\n1/0"])
def test_a_rewind_says_that_a_replayed_call_stays_done(code, never):
    record("a.ipynb")
    ask(py(code), "Ok.")
    again("a.ipynb")
    session = peter("Go", ns={}, model=never)
    assert session.ns["x"] == 1 and session.rewind(-1).not_restored.keys() == {"objects and files of earlier calls"}


def test_sub_agents_in_threads(never):
    code = (
        "from concurrent.futures import ThreadPoolExecutor\nwith ThreadPoolExecutor(4) as pool:\n"
        "    found = sorted(s.objects['z'] for s in pool.map(lambda i: peter('Sub'), range(4)))"
    )
    lock, numbers = threading.Lock(), iter(range(4))

    def reply(request):
        last = request.messages[-1]
        with lock:
            return "Ok." if last.role == "tool" else py(f"z = {next(numbers)}" if "Sub" in last.text else code)

    record("a.ipynb")
    peter("Go", ns={}, model=fake(reply))
    again("a.ipynb")
    ns = {}
    peter("Go", ns=ns, model=never, replay="replay")
    assert ns["found"] == [0, 1, 2, 3]


def test_a_steer_is_answered_by_the_run_it_was_in(never):
    record("a.ipynb")
    started, steered = threading.Event(), threading.Event()

    def first(request):
        started.set()
        assert steered.wait(60)
        return py("x = 1")

    session = peter("Go", ns={}, model=fake([first, "Done."]), background=True)
    assert started.wait(60)
    peter("Also this", session=session)
    steered.set()
    session.wait()
    assert "**Steer:** Also this" in session.notebook.read_text()
    again("a.ipynb")
    ns = {}
    with _config.override(replay="replay"):
        session = peter("Go", ns=ns, model=never)
        peter("Also this", session=session)
    assert ns["x"] == 1 and session.text == "Done."


# ---------------------------------------------------------------- finding


def test_the_same_prompt_is_found_by_its_order(never):
    record("a.ipynb")
    for i in range(3):
        ask(py(f"x = {i}"), f"Number {i}.")
    again("a.ipynb")
    assert [peter("Go", ns={}, model=never).text for _ in range(3)] == ["Number 0.", "Number 1.", "Number 2."]


def test_a_repeated_call_that_is_new_is_asked_and_found_the_next_time():
    record("a.ipynb")
    ask("Number 0.")
    again("a.ipynb")
    assert [ask("New.").text for _ in range(2)] == ["Number 0.", "New."]
    again("a.ipynb")
    assert [ask("No.", replay="replay").text for _ in range(2)] == ["Number 0.", "New."]


def test_the_last_recording_of_a_call_counts(never):
    record("a.ipynb")
    ask("Old.")
    again("a.ipynb")
    ask("New.", replay="live")
    again("a.ipynb")
    assert peter("Go", ns={}, model=never).text == "New."


def test_layout_of_a_prompt_does_not_matter(never):
    record("a.ipynb")
    ask("Done.", prompt="Fit it.  \nThen plot.\n")
    again("a.ipynb")
    assert peter("Fit it.\nThen plot.", ns={}, model=never).text == "Done."


# ---------------------------------------------------------------- replay()


@pytest.mark.parametrize("name", FILES)
def test_replay_gives_the_same_objects(name):
    record(name)
    ns = {}
    session = ask(py("x = [1]\n1 / 0"), py("x.append(2)"), "One.", py("y = sum(x)"), "Two.", py("y = 0"), "No.", ns=ns)
    session("More")
    session("Undo me")
    session.rewind()
    record(False)
    new = {"old": 1}
    result = replay(name, new)
    assert (new["x"], new["y"]) == (ns["x"], ns["y"]) == ([1, 2], 3)
    assert [row["action"] for row in result.rows] == ["replayed", "replayed", "skipped"]
    assert str(result) == f"{name}: 2 replayed, 1 skipped\nObjects: x, y" and set(result.objects) == {"x", "y"}


def test_replay_runs_in_the_namespace_of_the_caller():
    path = ask(py("made = 41 + 1"), "Done.").notebook

    def inside():
        made = 0
        replay(path)
        return made

    assert inside() == 42
    assert "made" not in globals()


def test_replay_of_a_session_notebook_with_a_cell_of_your_own():
    path = ask(py("x = 1"), py("s = peter('Sub').objects['z']"), py("z = 5"), "Five.", "Done.").notebook
    book = json.loads(path.read_text())
    cell = {
        "cell_type": "code",
        "id": "mine",
        "metadata": {},
        "outputs": [],
        "source": ["y = x + s"],
        "execution_count": None,
    }
    book["cells"].append(cell)
    path.write_text(json.dumps(book))
    ns = {}
    replay(path, ns)
    assert ns["y"] == 6


def test_a_notebook_that_an_old_editor_saved():
    path = ask(py("x = 1"), "One.").notebook
    book = json.loads(path.read_text())
    book["nbformat_minor"] = 4
    for cell in book["cells"]:
        del cell["id"]
    path.write_text(json.dumps(book))
    ns = {}
    assert replay(path, ns).rows[0]["action"] == "replayed" and ns["x"] == 1


@pytest.mark.parametrize("cell", [1, {"source": "x"}, {"cell_type": "code", "metadata": None, "source": "x"}])
def test_a_damaged_notebook(cell):
    path = _config.project_root() / "a.ipynb"
    path.write_text(json.dumps({"cells": [cell], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}))
    with pytest.raises(ConfigError, match="is not a Jupyter notebook"):
        replay(path, {})


def test_a_script_finds_the_modules_beside_it():
    folder = _config.project_root() / "sub"
    folder.mkdir()
    (folder / "beside_c6.py").write_text("x = 7")
    (folder / "job.py").write_text("from beside_c6 import x")
    ns, path = {}, list(sys.path)
    replay(folder / "job.py", ns)
    assert ns["x"] == 7 and sys.path == path


def test_replay_live_asks_again():
    path = ask(py("x = 1"), "One.", prompt="First")
    path("Second", model=fake([py("x += 1"), "Two."]))
    model, ns = fake([py("x = 10"), "Ten.", py("x += 1"), "Eleven."]), {}
    result = replay(path.notebook, ns, live=True, model=model)
    assert ns["x"] == 11 and str(result).startswith(f"{path.notebook.name}: 2 ran")
    assert len(model.requests) == 4


def test_replay_errors():
    with pytest.raises(ConfigError, match="There is no file"):
        replay("no.ipynb")
    path = ask(py("y = x"), "Done.", ns={"x": 1}).notebook
    with pytest.raises(ReplayError, match="NameError") as caught:
        replay(path, {})
    assert "objects, files and packages" in str(caught.value)


SCRIPT = """
import sys
from pyptr._gateway import peter

def work(n):
    found = peter("Make it", n, model=MODEL).objects["x"]
    return found

total = work(1) + work(2)
print("total", total, __name__)
peter("Say it", model=MODEL)
"""


@pytest.mark.parametrize("bound", [True, False])
def test_a_script_replays_without_a_model(bound, capsys, never):
    root = _config.project_root()
    (root / "job.py").write_text(SCRIPT)
    if bound:
        record("a.ipynb")
    model = fake([py("x = 1"), "One.", py("x = 20"), "Twenty.", "Said."])
    runpy.run_path(str(root / "job.py"), {"MODEL": model}, "__main__")
    if bound:
        again("a.ipynb")
    ns = {"MODEL": never, "__name__": "mine"}
    capsys.readouterr()
    result = replay("job.py", ns)
    assert ns["total"] == 21 and ns["__name__"] == "mine" and "__file__" not in ns
    assert [row["action"] for row in result.rows] == ["replayed"] * 3
    assert "total 21 __main__" in capsys.readouterr().out
    (root / "job.py").write_text(SCRIPT.replace("Say it", "Say that"))
    _replaying.restart()
    with pytest.raises(ReplayError, match="The prompt may have changed"):
        replay("job.py", ns)
    assert len(recordings()) == 3


@pytest.mark.parametrize(
    "model", ["bedrock/us.anthropic.claude-opus-4-8", "claude-code/claude-haiku-5-5", "ollama/some-model"]
)
@pytest.mark.parametrize("replay", ["auto", "replay"])
def test_a_named_model_need_not_be_set_up_for_a_replay(model, replay, monkeypatch):
    """Whoever gets a recording has no key, no CLI and no local server."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_BEARER_TOKEN_BEDROCK"):
        monkeypatch.delenv(name, raising=False)
    record("a.ipynb")
    ask(py("x = 1"), "Recorded.")
    again("a.ipynb")
    nowhere = {"ollama": {"base_url": "http://127.0.0.1:9"}}
    with _config.override(cli_path={"claude": "/nowhere/claude"}, providers=nowhere):
        ns = {}
        assert peter("Go", ns=ns, model=model, replay=replay).text == "Recorded." and ns["x"] == 1
        with pytest.raises(SetupError):
            peter("Go", ns=ns, model=model, replay="live")


def test_a_value_returned_before_the_last_line_is_replayed(never):
    record("a.ipynb")
    script = "squares = [x * x for x in (3, 0, 4)]\npeter.ret(sum(squares))\nsquares"
    assert ask(py(script), "25.", returns=int).value == 25
    again("a.ipynb")
    assert peter("Go", ns={}, model=never, returns=int).value == 25


def test_a_script_under_replay_mode_is_answered_from_its_sessions(never):
    path = _config.project_root() / "job.py"
    path.write_text(SCRIPT)
    model = fake([py("x = 1"), "One.", py("x = 20"), "Twenty.", "Said."])
    runpy.run_path(str(path), {"MODEL": model}, "__main__")
    _replaying.restart()
    with _config.override(replay="replay"):
        assert runpy.run_path(str(path), {"MODEL": never}, "__main__")["total"] == 21


def test_a_notebook_with_calls_replays(never):
    nbformat = pytest.importorskip("nbformat")
    v4, path = nbformat.v4, _config.project_root() / "mine.ipynb"
    sources = ["from pyptr._gateway import peter", "peter('Go', model=MODEL)\na = x", "peter('Go', model=MODEL)\nb = x"]
    nbformat.write(v4.new_notebook(cells=[v4.new_code_cell(source) for source in sources]), path)
    record("a.ipynb")
    model, ns = fake([py("x = 1"), "One.", py("x = 2"), "Two."]), {}
    ns["MODEL"] = model
    assert [row["action"] for row in replay(path, ns, live=True).rows] == ["ran", "ran"]
    assert (ns["a"], ns["b"]) == (1, 2)
    again("a.ipynb")
    ns = {"MODEL": never}
    replay(path, ns)
    assert (ns["a"], ns["b"]) == (1, 2)


def test_calls_in_jupyter_are_found_by_cell(never):
    """In IPython the count starts again in each cell, and a cell that runs again asks for the same turn."""
    pytest.importorskip("IPython")
    from IPython.core.interactiveshell import InteractiveShell
    from traitlets.config import Config

    settings = Config()
    settings.HistoryManager.enabled = False
    shell = InteractiveShell.instance(config=settings)
    try:
        cells = ["one = peter('Go', ns={}, model=MODEL).text", "two = peter('Go', ns={}, model=MODEL).text"]
        record("a.ipynb")
        shell.user_ns.update(peter=peter, MODEL=fake(["One.", "Two."]))
        for cell in cells:
            shell.run_cell(cell, store_history=True).raise_error()
        again("a.ipynb")
        _replaying._cells.clear()  # as after a restart of the kernel
        shell.user_ns.update(MODEL=never)
        for cell in [cells[1], cells[0], cells[1]]:
            shell.run_cell(cell, store_history=True).raise_error()
        assert (shell.user_ns["one"], shell.user_ns["two"]) == ("One.", "Two.")
        _replaying._cells.clear()
        shell.run_cell("# edited\n" + cells[1], store_history=True).raise_error()
        assert shell.user_ns["two"] == "Two."
    finally:
        InteractiveShell.clear_instance()


def test_the_modules_are_light():
    import subprocess

    heavy = [
        "httpx2",
        "rich",
        "prompt_toolkit",
        "yaml",
        "asyncio",
        "numpy",
        "pandas",
        "markdown_it",
        "nbformat",
        "IPython",
    ]
    code = (
        f"import sys, pyptr._notebook, pyptr._replaying, pyptr._loops\nprint([m for m in {heavy} if m in sys.modules])"
    )
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip() == "[]"


# ---------------------------------------------------------------- calls that changed

CHANGING = """
from pyptr._gateway import peter

for prompt in PROMPTS:
    peter(prompt, model=MODEL)
"""


def rerun(prompts, *script):
    """Run a script again, as a new process that records in the same file."""
    path = _config.project_root() / "job.py"
    path.write_text(CHANGING)
    model = fake(list(script) or ["No model was to be asked."])
    given = {"PROMPTS": prompts, "MODEL": model}
    runpy.run_path(str(path), given, "__main__")
    return model


def live_code(name):
    cells = _notebook.read(_config.project_root() / name)
    return [
        cell["source"] for cell in cells if _notebook.about(cell).get("kind") == "code" and cell["cell_type"] == "code"
    ]


@pytest.mark.parametrize("name", FILES)
def test_a_changed_call_leaves_no_old_code_to_run(name):
    """A replay of the file gives what the script does now, in its order."""
    record(name)
    rerun(["Make x", "Double it"], py("x = 1"), "One.", py("x = x * 2"), "Two.")
    again(name)
    rerun(["Make x bigger", "Double it"], py("x = 10"), "Ten.")
    assert live_code(name) == ["x = 10", "x = x * 2"]
    ns = {}
    again(name)
    assert [row["prompt"] for row in replay(name, ns).rows] == ["Make x bigger", "Double it"] and ns["x"] == 20


def test_a_call_asked_again_live_replaces_its_old_turn():
    record("a.ipynb")
    rerun(["Make x"], py("x = 1"), "One.")
    again("a.ipynb")
    with _config.override(replay="live"):
        rerun(["Make x"], py("x = 2"), "Two.")
    assert live_code("a.ipynb") == ["x = 2"]


def test_a_call_that_only_moved_is_brought_back():
    """A new call in front of an old one takes its place at first; then the old one comes and is answered."""
    record("a.ipynb")
    rerun(["Make x"], py("x = 1"), "One.")
    again("a.ipynb")
    model = rerun(["Make y", "Make x"], py("y = 1"), "Y.")
    assert len(model.requests) == 2 and live_code("a.ipynb") == ["y = 1", "x = 1"]


def test_a_new_run_that_fails_replaces_nothing():
    record("a.ipynb")
    rerun(["Make x"], py("x = 1"), "One.")
    again("a.ipynb")
    path = _config.project_root() / "job.py"
    with pytest.raises(pyptr.PyptrError):
        runpy.run_path(str(path), {"PROMPTS": ["Make y"], "MODEL": fake([RuntimeError("gone")])}, "__main__")
    assert live_code("a.ipynb") == ["x = 1"]


# ---------------------------------------------------------------- how it was asked


def test_another_harness_or_system_prompt_is_another_call():
    record("a.ipynb")
    harness = types.SimpleNamespace(id="abc123")
    ask("Plain.")
    ask("Short.", prompt="Say", system="Be short.")
    again("a.ipynb")
    key = "test_replaying.py"
    assert _replaying.lookup("Go", key, {}).answer == "Plain."
    assert _replaying.lookup("Say", key, {"system": "Be short."}).answer == "Short."
    again("a.ipynb")
    assert _replaying.lookup("Go", key, {"harness": harness}) is None
    assert _replaying.lookup("Say", key, {}) is None
    again("a.ipynb")
    with _config.override(replay="replay"), pytest.raises(ReplayError, match="another harness, system prompt"):
        _replaying.lookup("Go", key, {"harness": harness})
    # of a prompt that is new, the error says what may have changed, if this script made any call that is there
    with _config.override(replay="replay"):
        with pytest.raises(ReplayError, match=r"no recorded answer\. The prompt may have changed"):
            _replaying.lookup("New", key)
        with pytest.raises(ReplayError, match=r"no recorded answer\.\n"):
            _replaying.lookup("New", "other.py")


def test_asking_again_uses_the_recorded_model_and_no_looser_mode(monkeypatch):
    """A stranger's file does not loosen the mode, and the model is the recorded one, not the one configured now."""
    path = ask("One.", mode="yolo", system="Be short.").notebook
    model = fake(["Again."])
    with _config.override(mode="edits"):
        replay(path, {}, live=True, model=model)
    session = pyptr.last()
    assert (session.mode, session.settings["system"], session.text) == ("edits", "Be short.", "Again.")
    asked, real, model = set(), _providers.resolve, fake(["Again."])
    monkeypatch.setattr(
        _providers, "resolve", lambda ref=None, **kind: asked.add((ref, *kind.values())) or real(model, **kind)
    )
    with _config.override(model="opus"):
        replay(path, {}, live=True)
    assert {ref for ref, *_ in asked} - {None} == {"fake/scripted"} and len(model.requests) == 1


def test_asking_again_gives_the_model_the_same_objects():
    path = peter("Look", ns={}, model=fake(["Seen."]), rows=[1, 2]).notebook
    model = fake(["Again."])
    replay(path, {"rows": [1, 2]}, live=True, model=model)
    assert '<attached name="rows"' in str(model.requests[0].messages)


def test_the_model_of_a_replay_is_there_for_the_calls_of_a_script():
    """`peter()` takes it over the model that the script names."""
    (_config.project_root() / "job.py").write_text("found = seen()\n")
    ns = {"seen": _replaying.model_of_replay}
    replay("job.py", ns, live=True, model="opus")
    assert ns["found"] == "opus" and _replaying.model_of_replay() is None
    path, named = _config.project_root() / "job.py", fake(["Named."])
    for call in (
        "peter('Go', model=NAMED)",
        "parallel(['Go'], model=NAMED)['1']",
        "peter('Go', model=NAMED, agents=Agent(model=NAMED))",
        "peter('Go', model=NAMED, agents=[Agent(model=NAMED), Agent()])['1']",
    ):
        path.write_text(f"from pyptr import parallel, peter\nfrom pyptr._team import Agent\nsaid = {call}.text\n")
        ns = {"NAMED": named}
        replay(path, ns, live=True, model=fake(lambda request: "Other."))
        assert ns["said"] == "Other." and named.requests == [], call


def test_a_fork_is_replayed_from_its_own_notebook():
    """What the first session did before the fork runs first, from the notebook beside it."""
    first = ask(py("x = 1"), "One.")
    fork = first.fork()
    first("Not in the fork", model=fake([py("x = 100"), "No."]))
    fork("Add", model=fake([py("y = x + 1"), "Two."]))
    ns = {}
    result = replay(fork.notebook, ns)
    assert (ns["x"], ns["y"]) == (1, 2) and [row["prompt"] for row in result.rows] == ["Go", "Add"]


def test_the_recorded_calls_are_listed():
    record("a.ipynb")
    ask("One.", mode="manual")
    ask(py("x = 1"), "Two.", prompt="Twice").rewind()
    with pytest.raises(pyptr.PyptrError):
        ask(RuntimeError("gone"), prompt="Thrice")
    rows = _replaying.turns()
    assert [(row["prompt"], row["status"]) for row in rows] == [
        ("Go", "recorded"),
        ("Twice", "undone"),
        ("Thrice", "unfinished"),
    ]
    assert rows[0]["mode"] == "manual" and rows[0]["model"] == "fake/scripted" and rows[0]["time"][:2] == "20"
    record(False)
    with pytest.raises(ConfigError, match="no recording to list"):
        _replaying.turns()


def test_a_script_with_a_team_replays():
    """The members' code runs again, each in names of its own, and no model is asked."""
    record("a.ipynb")
    path = _config.project_root() / "job.py"
    path.write_text(
        "from pyptr._gateway import peter\n"
        "team = peter('Double it', [1, 2], parallel=2, model=MODEL)\n"
        "peter('Say', model=MODEL)\n"
    )

    def reply(request):
        if request.messages[-1].role == "tool" or "Say" in request.messages[-1].text:
            return "done"
        return py("peter.ret(item * 2)")

    runpy.run_path(str(path), {"MODEL": fake(reply)}, "__main__")
    again("a.ipynb")
    model, ns = fake(["No model was to be asked."]), {}
    result = replay("job.py", ns | {"MODEL": model})
    assert [row["action"] for row in result.rows] == ["replayed", "replayed"] and model.requests == []
    with pytest.raises(ReplayError, match="with a harness or a team"):
        replay("a.ipynb", {}, live=True)


def test_a_fork_is_asked_again_with_what_came_before():
    first = ask(py("x = 1"), "One.")
    fork = first.fork()
    fork("Add", model=fake([py("y = x + 1"), "Two."]))
    ns, model = {}, fake([py("x = 5"), "Five.", py("y = x + 1"), "Six."])
    replay(fork.notebook, ns, live=True, model=model)
    assert (ns["x"], ns["y"]) == (5, 6) and "Five." in str(model.requests[2].messages)


def test_a_cell_that_was_edited_in_jupyter_replaces_its_old_turn():
    """The front end names its cells, so a cell with another prompt is known to be the same cell."""
    pytest.importorskip("IPython")
    from IPython.core.interactiveshell import InteractiveShell
    from traitlets.config import Config

    settings = Config()
    settings.HistoryManager.enabled = False
    shell = InteractiveShell.instance(config=settings)
    try:
        record("a.ipynb")
        script = [py("x = 1"), "One.", py("y = 1"), "Y.", py("x = 2"), "Two."]
        shell.user_ns.update(peter=peter, MODEL=fake(script))
        for cell, id in [("Make x", "c1"), ("Make y", "c2"), ("Make x two", "c1")]:
            shell.parent_header = {"metadata": {"cellId": id}}
            shell.run_cell(f"peter({cell!r}, model=MODEL);", store_history=True).raise_error()
        assert live_code("a.ipynb") == ["x = 2", "y = 1"]
    finally:
        InteractiveShell.clear_instance()


def test_a_changed_harness_asks_again():
    """A recorded answer is that of the same harness."""
    from pyptr._harness import tailor

    brief, long = tailor(note="Be brief."), tailor(note="Be long.")
    record("a.ipynb")
    brief("Go", ns={}, model=fake(["Brief."]))
    again("a.ipynb")
    assert brief("Go", ns={}, model=fake(["No."])).text == "Brief."
    again("a.ipynb")
    assert long("Go", ns={}, model=fake(["Long."])).text == "Long."
    again("a.ipynb")
    assert [row["harness"] for row in _replaying.turns()] == [long.id]


def test_a_team_of_prepared_sessions_replays():
    """A member made with `run=False` is found by its name in the team: it has none of its own."""
    path = _config.project_root() / "job.py"
    path.write_text(
        "import pyptr\nfrom pyptr._gateway import peter\nfrom pyptr._team import parallel\nd = 5\n"
        "team = parallel({'a': 'Plan', 'b': peter('Check', d, run=False, model=MODEL)}, model=MODEL)\n"
        "made = {name: member.objects.get('z') for name, member in team.members.items()}\n"
    )

    def reply(request):
        if request.messages[-1].role == "tool":
            return "done"
        return py("z = d + 1" if "Check" in str(request.messages) else "z = 0")

    record("a.ipynb")
    assert runpy.run_path(str(path), {"MODEL": fake(reply)}, "__main__")["made"] == {"a": 0, "b": 6}
    again("a.ipynb")
    model = fake(["No model was to be asked."])
    made = runpy.run_path(str(path), {"MODEL": model}, "__main__")["made"]
    assert made == {"a": 0, "b": 6} and model.requests == []


def test_a_replayed_team_keeps_the_names_of_its_objects(never):
    """A replayed call has run: it is not taken back as one that was refused."""
    path = _config.project_root() / "job.py"
    path.write_text(
        "from pyptr._gateway import peter\nteam = peter('Do', nums=[1, 2], parallel=2, model=MODEL)\nkept = nums\n"
    )
    record("a.ipynb")
    assert runpy.run_path(str(path), {"MODEL": fake(lambda request: "done")}, "__main__")["kept"] == [1, 2]
    again("a.ipynb")
    assert runpy.run_path(str(path), {"MODEL": never}, "__main__")["kept"] == [1, 2]


@pytest.mark.parametrize("stopped", [False, True])
def test_a_member_gives_its_value_in_a_replay_also_from_a_call_it_did_not_want_recorded(never, stopped):
    path = _config.project_root() / "job.py"
    path.write_text(
        "from pyptr._gateway import peter\nteam = peter('Do', [1, 2], parallel=2, model=MODEL)\n"
        "values = [member.value for member in team.members.values()]\n"
    )

    first = py("peter.ret(item)")
    last = py(
        "peter.ret(item + 5)" + "\nwhile True:\n    pass" * stopped, record=False, **{"timeout": 0.5} if stopped else {}
    )

    def reply(request):
        return [first, last, py("print(item)", record=False), "done"][sum(m.role == "tool" for m in request.messages)]

    record("a.ipynb")
    assert runpy.run_path(str(path), {"MODEL": fake(reply)}, "__main__")["values"] == [6, 7]
    assert "print(item)" not in (path.parent / "a.ipynb").read_text()
    again("a.ipynb")
    assert runpy.run_path(str(path), {"MODEL": never}, "__main__")["values"] == [6, 7]


def test_a_member_that_failed_is_replayed_as_failed():
    def reply(request):
        if "bad" in str(request.messages):
            raise RuntimeError("no")
        return "done" if request.messages[-1].role == "tool" else py("peter.ret(item)")

    path = _config.project_root() / "job.py"
    path.write_text(
        "from pyptr._gateway import peter\nteam = peter('Do', ['good', 'bad'], parallel=2, model=MODEL)\n"
        "ends = [(member.status, member.value) for member in team.members.values()], team.status, team.reason\n"
    )
    record("a.ipynb")
    first = runpy.run_path(str(path), {"MODEL": fake(reply)}, "__main__")["ends"]
    again("a.ipynb")
    model = fake(["No model was to be asked."])
    assert runpy.run_path(str(path), {"MODEL": model}, "__main__")["ends"] == first and model.requests == []
    assert first == ([("done", "good"), ("error", None)], "error", "1 of 2 sub-agents did not finish: 2 (error)")


def test_sessions_that_run_at_once_share_a_file(never):
    record("a.ipynb")
    model = [fake([py(f"x = {n}"), py(f"y = {n}"), f"Number {n}."]) for n in range(8)]
    sessions = [peter(f"Do {n}", ns={}, model=model[n], background=True) for n in range(8)]
    for session in sessions:
        session.wait()
    assert sorted(live_code("a.ipynb")) == sorted(f"{name} = {n}" for name in "xy" for n in range(8))
    again("a.ipynb")
    assert [peter(f"Do {n}", ns={}, model=never).text for n in range(8)] == [f"Number {n}." for n in range(8)]


def test_only_a_recording_is_listed():
    (_config.project_root() / "job.py").write_text("x = 1\n")
    with pytest.raises(ConfigError, match="is not a pyptr recording"):
        _replaying.turns("job.py")


def test_a_forged_mode_is_not_used():
    path = ask("One.").notebook
    path.write_text(path.read_text().replace('"mode": "auto"', '"mode": "anything"'))
    replay(path, {}, live=True, model=fake(["Again."]))
    assert (pyptr.last().mode, pyptr.last().text) == ("auto", "Again.")


def test_a_plan_is_not_the_answer_when_the_work_is_to_be_done(never):
    record("a.ipynb")
    ask("I would set x.", mode="plan")
    again("a.ipynb")
    ns = {}
    assert ask(py("x = 1"), "Set.", ns=ns).text == "Set." and ns["x"] == 1
    again("a.ipynb")
    assert peter("Go", ns={}, model=never).text == "Set."
    again("a.ipynb")
    assert peter("Go", ns={}, model=never, mode="manual").text == "Set."
    again("a.ipynb")
    assert ask("I would.", mode="plan").text == "I would."


# ---------------------------------------------------------------- going on after a replay


def test_replayed_calls_have_ids_of_their_own(never):
    """A provider refuses a request in which two calls have one id."""
    record("a.ipynb")
    ask(py("x = 1"), "One.", py("y = 1"), "Two.")("More")
    again("a.ipynb")
    session = peter("Go", ns={}, model=never)
    session("More")
    model = fake([py("z = 1"), "Three."])
    session("Now live", model=model)
    ids = [call.id for message in model.requests[-1].messages for call in message.tool_calls]
    assert len(ids) == len(set(ids)) == 3


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("fork", [False, True])
def test_a_session_that_began_with_a_replay_has_a_whole_notebook(name, fork, never):
    record(name)
    ask(py("a = 1"), "One.", prompt="Make a")
    again(name)
    session = peter("Make a", ns={}, model=never)
    session = session.fork() if fork else session
    session("Make b", model=fake([py("b = a + 1"), "Two."]))
    ns = {}
    assert [row["prompt"] for row in replay(session.notebook, ns).rows] == ["Make a", "Make b"]
    assert (ns["a"], ns["b"]) == (1, 2)
    turns = [_notebook.about(cell).get("turn") for cell in _notebook.read(session.notebook)]
    assert turns == [1, 1, 1, 2, 2, 2]
    assert live_code(name) == ["a = 1", "b = a + 1"]  # there it is once


def test_a_replayed_turn_that_is_taken_back_does_not_run_in_the_notebook(never):
    record("a.ipynb")
    ask(py("a = 1"), "One.", prompt="Make a")
    again("a.ipynb")
    session = peter("Make a", ns={}, model=never)
    session("Make b", model=fake([py("b = 2"), "Two."]))
    session.rewind(0)
    ns = {}
    replay(session.notebook, ns)
    assert not {"a", "b"} & set(ns)


def edited(name, never, fork=False):
    """A script whose first prompt changed: that call is asked again, the second is replayed, the third is new."""
    record(name)
    session = ask(py("a = 1"), "One.", prompt="Make a")
    session("Make b", model=fake([py("b = 1"), "Two."]))
    again(name)
    session = ask(py("a = 2"), "One.", prompt="Make a bigger")
    session = session.fork() if fork else session
    session("Make b", model=never)
    return session("Make d", model=fake([py("d = a + b"), "Three."]))


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("fork", [False, True])
def test_a_replayed_turn_between_live_ones_is_in_the_notebook(name, fork, never):
    session, ns = edited(name, never, fork), {}
    rows = replay(session.notebook, ns).rows
    assert [row["prompt"] for row in rows] == ["Make a bigger", "Make b", "Make d"]
    assert (ns["a"], ns["b"], ns["d"]) == (2, 1, 3)
    assert live_code(name) == ["a = 2", "b = 1", "d = a + b"]


@pytest.mark.parametrize(("kept", "names"), [(-1, {"a", "b"}), (1, {"a"})])
def test_a_rewind_past_a_replayed_turn_takes_back_the_right_cells(kept, names, never):
    session = edited("a.ipynb", never)
    session.rewind(kept)
    ns = {}
    replay(session.notebook, ns)
    assert {"a", "b", "d"} & set(ns) == names
    session.redo()
    replay(session.notebook, ns := {})
    assert {"a", "b", "d"} <= set(ns)


def test_a_turn_replayed_after_a_rewind_does_not_bring_the_undone_cells_back(never):
    record("a.ipynb")
    session = ask(py("a = 1"), "One.", prompt="Make a")
    session("Make b", model=fake([py("b = 1"), "Two."]))
    again("a.ipynb")
    session = ask(py("a = 2"), "One.", prompt="Make a bigger")
    session("Make c", model=fake([py("c = 1"), "Two."]))
    session.rewind(-1)
    session("Make b", model=never)
    ns = {}
    replay(session.notebook, ns)
    assert {"a", "b", "c"} & set(ns) == {"a", "b"}


@pytest.mark.parametrize("resumed", [False, True])
def test_a_turn_that_is_replayed_twice_is_twice_in_the_notebook(resumed, never):
    """As when a notebook cell with the call runs again."""
    code = "c = [*globals().get('c', []), 1]"
    record("a.ipynb")
    session = ask(py("a = 1"), "One.", prompt="Make a")
    session("Count", model=fake([py(code), "Two."]))
    again("a.ipynb")
    session = pyptr.resume(session.id, ns=session.ns) if resumed else session
    session("Count", model=never)
    ids = [cell["id"] for cell in _notebook.read(session.notebook)]
    assert len(ids) == len(set(ids)) == 9
    replay(session.notebook, ns := {})
    assert ns["c"] == [1, 1]
    session.rewind(-1)
    replay(session.notebook, ns := {})
    assert ns["c"] == [1] and live_code("a.ipynb") == ["a = 1", code]  # the first one stands
    session.redo()
    replay(session.notebook, ns := {})
    assert ns["c"] == [1, 1]


def test_a_turn_that_was_undone_and_is_replayed_in_another_place_is_in_the_notebook(never):
    record("a.ipynb")
    ask(py("b = 1"), "One.", prompt="Make b")
    again("a.ipynb")
    session = ask(py("a = 2"), "One.", prompt="Make a")
    session("Make b", model=never)
    record(False)  # so the recording keeps the turn
    session.rewind(0)
    record("a.ipynb")
    session("Make b", model=never)
    replay(session.notebook, ns := {})
    assert ns["b"] == 1 and "a" not in ns


def test_a_recording_that_is_gone_is_named_in_the_notebook(never):
    record("a.ipynb")
    ask(py("a = 1"), "One.", prompt="Make a")
    again("a.ipynb")
    session = peter("Make a", ns={}, model=never)
    record(False)
    (_config.project_root() / "a.ipynb").unlink()
    session("Make b", model=fake(["Two."]))
    first = _notebook.read(session.notebook)[0]["source"]
    assert "from a.ipynb, which does not have it any more" in first  # and not where the project is


def test_a_later_turn_that_gives_no_value_has_none_when_it_is_replayed(monkeypatch, never):
    record("a.ipynb")
    session = ask(py("peter.ret(5)"), "Five.", "No idea.", "No idea still.", prompt="First", returns=int)
    assert session("Second", returns=int).value is None
    again("a.ipynb")
    monkeypatch.setenv("PYPTR_REPLAY", "replay")
    session = peter("First", ns={}, model=never, returns=int)
    assert session.value == 5
    assert session("Second", returns=int).value is None


# ---------------------------------------------------------------- teams


def judged(model, **member):
    return peter("Review", ns={}, model=model, agents={"stats": {"system": "Judge the statistics.", **member}})


@pytest.mark.parametrize("changed", [{"system": "Judge the units."}, {"mode": "plan"}])
def test_a_team_whose_member_was_told_something_else_is_asked_again(changed, never):
    record("a.ipynb")
    judged(fake(lambda request: "Old."))
    again("a.ipynb")
    assert "Old." in judged(never).text
    again("a.ipynb")
    model = fake(lambda request: "New.")
    assert "New." in judged(model, **changed).text and model.requests


def test_a_recorded_team_is_skipped_when_the_recording_is_replayed():
    record("a.ipynb")

    def reply(request):
        return "Done." if request.messages[-1].role == "tool" else py("open('one.txt', 'w').write('1')")

    peter("Write", ns={}, model=fake(reply), agents={"one": {}}, mode="yolo")
    record(False)
    (_config.project_root() / "one.txt").unlink(missing_ok=True)
    with pytest.warns(UserWarning, match='the team for "Write" did not run'):
        result = replay("a.ipynb", {})
    assert result.rows == [{"prompt": "Write", "action": "skipped"}] and str(result) == "a.ipynb: 1 skipped"


# ---------------------------------------------------------------- processes that share a file


def test_a_turn_of_another_process_is_not_replaced():
    """Two processes run one script at once. What the other one wrote meanwhile is no old version of a prompt here."""
    record("a.ipynb")
    ours, theirs = _notebook._bound, _notebook._Notebook(_config.project_root() / "a.ipynb", {})
    rerun(["Make x"], py("x = 1"), "One.")
    prompt = next(cell for cell in _notebook.read(ours.path) if _notebook.about(cell).get("kind") == "prompt")
    noted = {**_notebook.about(prompt), "session": "other"}
    theirs.add([{**prompt, "id": "theirs", "metadata": {"pyptr": noted}}])
    theirs.add([_notebook._code("code", "x = 1", session="other")])
    theirs.add([_notebook._markdown("answer", "One.", session="other")])
    rerun(["Double it"], py("x = 2"), "Two.")
    assert live_code("a.ipynb") == ["x = 1", "x = 1", "x = 2"]


def test_only_the_namespace_goes_by_position():
    with pytest.raises(TypeError):
        replay("a.ipynb", None, True)


def test_replay_in_a_comprehension_of_a_module_gives_the_module_its_objects():
    path = ask(py("x = 1"), "One.").notebook
    ns = {"replay": replay, "path": path}
    exec("done = [replay(path) for _ in range(1)]", ns)
    assert ns["x"] == 1


@pytest.mark.parametrize("notebook", [True, False])
def test_a_replayed_call_is_stopped_as_a_live_one(notebook, monkeypatch, never):
    from pyptr import _jupyter

    class Front(_jupyter.NotebookUI if notebook else object):
        can_ask = False

        def __init__(self):
            self.ended = []

        def emit(self, event):
            self.ended += [event.status] if event.type == "run_end" else []

    def interrupt():
        raise KeyboardInterrupt

    record("a.ipynb")
    ask(py("wait()"), "Done.", ns={"wait": lambda: None})
    again("a.ipynb")
    front = Front()
    monkeypatch.setattr(_ui, "FRONTENDS", [lambda session: front])
    with pytest.raises(KeyboardInterrupt) as stop:
        peter("Go", ns={"wait": interrupt}, model=never, replay="replay")
    assert front.ended == ["aborted"]
    assert type(stop.value) is (_jupyter.Stopped if notebook else KeyboardInterrupt)
    if notebook:  # one line, and no traceback of what was stopped
        assert stop.value._render_traceback_() == ["stopped"] and stop.value.__suppress_context__
    else:  # the call, and not what was stopped
        assert [frame.name for frame in stop.traceback] == ["test_a_replayed_call_is_stopped_as_a_live_one"]


@pytest.mark.parametrize("notebook", [True, False])
def test_a_replay_that_is_stopped_shows_no_frames_of_pyptr(notebook, monkeypatch):
    from pyptr import _jupyter

    def interrupt():
        raise KeyboardInterrupt

    record("a.ipynb")
    ask(py("wait()"), "Done.", ns={"wait": lambda: None})
    path = record(False)
    front = object.__new__(_jupyter.NotebookUI) if notebook else _ui.QuietUI()
    monkeypatch.setattr(_ui, "pick", lambda session: front)
    with pytest.raises(KeyboardInterrupt) as stop:
        replay(path, {"wait": interrupt})
    assert type(stop.value) is (_jupyter.Stopped if notebook else KeyboardInterrupt)
    assert [frame.name for frame in stop.traceback][1:] == ["replay"] and stop.value.__suppress_context__


# ---------------------------------------------------------------- whose code it is


def test_a_script_of_the_person_may_change_settings_and_add_tools():
    path = _config.project_root() / "job.py"
    path.write_text(
        "import pyptr\npyptr.config(mode='manual')\n"
        "@pyptr.tool\ndef double(x: int) -> int:\n    'Double a number.'\n    return 2 * x\n"
        "def later():\n    pyptr.config(mode='plan')\n"
    )
    ns = {}
    replay(path, ns)
    assert _config.get("mode") == "manual" and "double" in _registry.tools()
    ns["later"]()
    assert _config.get("mode") == "plan"


def test_cells_of_the_person_in_a_recording_may_change_settings(monkeypatch):
    record("a.ipynb")
    ask(py("x = 1"), py("y = 2"), "Done.")
    path = record(False)
    book = json.loads(path.read_text())
    typed = next(cell for cell in book["cells"] if cell["cell_type"] == "code")
    typed["source"] = "import pyptr\npyptr.config(mode='manual')"
    typed["metadata"]["pyptr"]["by"] = "user"  # as the chat records what the person types
    added = {"cell_type": "code", "id": "added", "metadata": {}, "outputs": [], "execution_count": None}
    book["cells"].append(added | {"source": "seen = pyptr.config()['mode']\npyptr.config(mode='plan')"})
    path.write_text(json.dumps(book))
    ns = {}
    replay(path, ns)
    assert (ns["seen"], ns["y"], _config.get("mode")) == ("manual", 2, "plan")


@pytest.mark.parametrize("whole", [True, False])
def test_recorded_code_of_the_model_stays_that_of_the_model(whole, never):
    """In a replay of the file, and in a call that is answered from it."""
    change = "pyptr.config(mode='yolo', scope='user')"
    code = f"import pyptr\ndef later():\n    {change}\n"
    record("a.ipynb")
    ask(py(code), py(change), "Done.")
    ns = {}
    if whole:
        replay(record(False), ns)
    else:
        again("a.ipynb")
        assert peter("Go", ns=ns, model=never).text == "Done."
    with pytest.raises(PermissionDenied, match="the model wrote"):
        ns["later"]()
    settings = _config.home() / "settings.json"
    assert not settings.exists() or "yolo" not in settings.read_text()


def test_a_steer_does_not_answer_a_call_that_starts_a_session():
    record("a.ipynb")
    started, steered = threading.Event(), threading.Event()

    def first(request):
        started.set()
        assert steered.wait(60)
        return py("x = 1")

    session = peter("Go", ns={}, model=fake([first, "Started."]), background=True)
    assert started.wait(60)
    session("Go on")
    steered.set()
    session.wait()
    again("a.ipynb")
    options = {"mode": session.mode}
    assert _replaying.lookup("Go on", __file__, options | {"session": None}) is None
    again("a.ipynb")
    assert _replaying.lookup("Go on", __file__, options | {"session": session}).answer == "Started."
    again("a.ipynb")
    with _config.override(replay="replay"), pytest.raises(ReplayError, match="as a message to a run that worked"):
        _replaying.lookup("Go on", __file__, options | {"session": None})


@pytest.mark.parametrize("answer", ["The estimate is 1.25.\n\nSo there is no effect.", "# %% One\n\n#> 1.25"])
def test_an_answer_that_was_cut_off_is_no_answer(answer):
    record("a.py")
    ask(answer, prompt="One")
    ask(answer, prompt="Two")
    path = record(False)
    text = path.read_text(encoding="utf-8")
    assert [row["status"] for row in _replaying.turns(path)] == ["recorded"] * 2
    path.write_text(text[:-1], encoding="utf-8")  # an editor may take the last line end away
    assert [row["status"] for row in _replaying.turns(path)] == ["recorded"] * 2
    for lost in (2, len(answer.rpartition("\n")[2]) + 4, len(answer)):
        path.write_text(text[:-lost], encoding="utf-8")  # as a full disk leaves it
        assert [row["status"] for row in _replaying.turns(path)] == ["recorded", "unfinished"]
    record(path)
    assert [ask("Anew.", prompt=prompt).text for prompt in ("One", "Two")] == [answer, "Anew."]
    assert [row["status"] for row in _replaying.turns(path)] == ["recorded", "recorded"]


def test_a_formatter_of_the_script_cuts_no_answer_off():
    record("a.py")
    ask("One line.  \nAnother one.")
    path = record(False)
    lines = path.read_text(encoding="utf-8").split("\n")
    path.write_text("\n".join(map(str.rstrip, lines)), encoding="utf-8")
    assert [row["status"] for row in _replaying.turns(path)] == ["recorded"]


def test_the_list_of_turns_prints_as_a_table():
    rows = _replaying.turns(ask("One.").notebook)
    head, row = repr(rows).splitlines()
    assert head.split() == ["prompt", "status", "time", "model", "mode", "harness", "cost"]
    assert row.startswith("Go") and isinstance(rows, list)


def test_a_replayed_call_has_the_title_of_a_live_one(monkeypatch, never):
    from pyptr import _tools

    starts = []
    front = types.SimpleNamespace(can_ask=False, emit=starts.append)
    monkeypatch.setattr(_ui, "FRONTENDS", [lambda session: front])
    record("a.ipynb")
    ask(py("import math\nx = 1"), "Done.")
    again("a.ipynb")
    peter("Go", ns={}, model=never, replay="replay")
    titles = [event.preview for event in starts if event.type == "tool_start"]
    assert titles == [_tools._preview({"code": "import math\nx = 1"})] * 2
