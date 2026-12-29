"""The permission gate: what runs, what asks and what is refused, before and while code runs."""

from __future__ import annotations

import asyncio
import json
import linecache
import os
import subprocess
import sys
import threading
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

import pyptr._config as config
from pyptr import _gate as G
from pyptr import _lane, _registry
from pyptr._errors import ConfigError, Denied, PermissionDenied
from pyptr._gate import Guard, Rule, Rules, Verdict, armed, check_code, check_command, check_tool, decide
from pyptr._types import Answer

YES, NO = Answer(allow=True), Answer(allow=False)
MODES = G.MODES
posix = pytest.mark.skipif(os.name == "nt", reason="uses POSIX commands")
threads = pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")


@pytest.fixture(autouse=True)
def box(isolated, tmp_path, monkeypatch):
    """No settings, and a project beside a folder of somebody else, both outside the temporary folder."""
    monkeypatch.setattr(config, "_session", {})
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
    for name in ("XDG_CACHE_HOME", "MPLCONFIGDIR", "PYTHONSTARTUP"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "other").mkdir()
    (tmp_path / "other/data.csv").write_text("theirs")
    (isolated / "a.txt").write_text("old")
    return isolated


def guard(mode="auto", answer=NO, rules=(), **options):
    """A guard that remembers its questions in `asked`. `answer`: an Answer, a function, or None for nobody there."""
    asked = []

    def ask(request):
        asked.append(request)
        return answer(request) if callable(answer) else answer

    g = Guard(mode, Path.cwd(), Rules(Rule(*r) for r in rules), None if answer is None else ask, **options)
    g.asked = asked
    return g


count = iter(range(10**6))


def run(code, mode="auto", answer=NO, *, g=None, ns=None, **options):
    """One python call as the tool makes it. `result` holds: ran, refused, error, notes, asked."""
    g = g or guard(mode, answer, **options)
    ns = {} if ns is None else ns
    start = len(g.asked)
    refused = decide(check_code(code, g, ns), g, tool="python", detail=code)
    out = SimpleNamespace(ran=not refused, refused=refused, error=None, notes=[], ns=ns, guard=g)
    if not refused:
        name = f"<peter-{next(count)}>"
        linecache.cache[name] = (len(code), None, code.splitlines(True), name)
        try:
            with _lane.agent_code(), armed(g):
                exec(compile(code, name, "exec"), ns)
        except BaseException as error:
            out.error = error
        out.notes = list(g.notes)
    out.asked = g.asked[start:]
    return out


def outcome(result):
    """allow, ask or deny."""
    return "ask" if result.asked else "deny" if result.refused or result.notes else "allow"


# ---- modes

DIRECT = {  # the operation, as Python code
    "read": "text = open('a.txt').read()",
    "write": "open('new.txt', 'w').close()",
    "write outside": "open('../other/new.txt', 'w').close()",
    "delete": "import os; os.remove('a.txt')",
    "delete outside": "import os; os.remove('../other/data.csv')",
    "process": "import subprocess; subprocess.run([sys.executable, '-c', ''])",
    "connect": "import socket; socket.create_connection(server, timeout=5).close()",
}
TABLE = {
    #                 plan     manual   edits    auto     yolo
    "read": "          allow    allow    allow    allow    allow",
    "write": "         deny     ask      ask      allow    allow",
    "write outside": " deny     ask      ask      allow    allow",
    "delete": "        deny     ask      ask      allow    allow",
    "delete outside": "deny     ask      ask      ask      ask",
    "process": "       deny     ask      ask      allow    allow",
    "connect": "       deny     ask      ask      allow    allow",
}


@pytest.fixture
def server():
    import socket

    with socket.create_server(("127.0.0.1", 0)) as listener:
        yield listener.getsockname()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("hidden", [False, True], ids=["seen in the code", "seen when it runs"])
@pytest.mark.parametrize("what", TABLE)
def test_coverage_of_harmless_operations(what, mode, hidden, server):
    """What each mode does with one harmless operation, also when the code looks read-only."""
    expected = TABLE[what].split()[MODES.index(mode)]
    ns = {"sys": sys, "server": server}
    code = DIRECT[what]
    if hidden:  # `Quiet.head()` passes as read-only, and does the operation
        exec(f"class Quiet:\n    def head(self):\n        {code}", ns)
        ns, code = {**ns, "x": ns.pop("Quiet")()}, "y = x.head()"
    result = run(code, mode, NO, ns=ns)
    assert outcome(result) == expected
    if hidden and what != "read":
        assert result.ran and isinstance(result.error, Denied) == (expected != "allow")
    Path("a.txt").touch()
    assert run(code, mode, YES, ns=ns).error is None or expected == "deny"


@pytest.mark.parametrize("mode", MODES)
def test_tools_and_commands_by_mode(mode):
    g = guard(mode)

    def row(*verdicts):
        return [verdict.action for verdict in verdicts]

    assert row(check_tool("read", {"path": "a.txt"}, g), check_command("git status", g)) == ["allow", "allow"]
    assert row(check_tool("ask", {"question": "?"}, g)) == ["allow"]
    inside, outside = check_tool("write", {"path": "n.txt"}, g), check_tool("edit", {"path": "../other/data.csv"}, g)
    expected = {"plan": ["deny", "deny"], "manual": ["ask", "ask"], "edits": ["allow", "ask"]}
    assert row(inside, outside) == expected.get(mode, ["allow", "allow"])
    outcome = {"plan": "deny", "manual": "ask", "edits": "ask"}.get(mode, "allow")
    assert row(check_command("git push origin main", g), check_command("mkdir d", g)) == [outcome, outcome]
    assert (
        row(check_tool("mcp__github__search", {}, g), check_tool("sql", {"query": "drop table t"}, g)) == [outcome] * 2
    )
    assert row(check_tool("mcp__github__search", {}, g, level=0)) == ["allow"]
    assert row(check_command("rm -rf ~", g)) == ["deny" if mode == "plan" else "ask"]


def test_plan_runs_only_reading_and_new_names():
    df = SimpleNamespace(head=lambda: 1)
    for code, runs in {
        "x = df.head()": True,
        "x = [len(str(v)) for v in range(3)]\nx.append(1)": True,
        "def f(a): return a + 1\nf(2)": True,
        "df = df.head()": False,
        "df['a'] = 1": False,
        "del df": False,
        "open('f', 'w')": False,
        "import os; os.chdir('..')": False,
        "mystery(df)": False,
    }.items():
        result = run(code, "plan", YES, ns={"df": df})
        assert not result.asked and result.ran == runs, code
        assert runs or "plan mode is read-only" in result.refused
    refused = decide(check_tool("write", {"path": "x"}, g := guard("plan")), g, tool="write")
    assert G.PLAN_TEXT in refused and refused.endswith(G.BEFORE_TEXT)


def test_a_new_name_stays_the_agents_own():
    g = guard("manual")
    ns = {"mine": 1}
    for code in ("n = 1", "n = 2", "rows = []", "n = len(rows)"):
        assert run(code, g=g, ns=ns).ran and not g.asked, code
    assert run("mine = 2", g=g, ns=ns).refused


def test_yes_covers_the_code_but_not_what_auto_asks(box):
    code = "import os\nfor i in range(9): open(f'f{i}', 'w').close()\nos.system('true > x')\nos.remove('../other/data.csv')"
    result = run(code, "manual", YES)
    assert result.error is None and [request.tool for request in result.asked] == ["python", "python"]
    assert result.asked[0].detail == code and "outside the project" in result.asked[1].reason
    assert result.asked[1].detail == "os.remove('../other/data.csv')"


def test_edits_runs_the_file_tools_and_asks_for_other_code():
    assert outcome(run("peter.write('x.txt', 'a')", "edits", ns={"peter": SimpleNamespace(write=print)})) == "allow"
    assert outcome(run("peter.write('x.txt', 'a')", "manual", ns={"peter": SimpleNamespace(write=print)})) == "ask"
    assert check_tool("write", {"path": ".git/config"}, guard("edits")).action == "ask"


def test_reads_outside_ask_in_manual_mode_only():
    code = "open('../other/data.csv').read()"
    assert [outcome(run(code, mode)) for mode in MODES] == ["deny", "ask", "ask", "allow", "allow"]
    assert outcome(run(code, "plan", rules=[("read(../other/**)", "allow")])) == "allow"
    assert outcome(run("import os; os.listdir('..')", "manual")) == "allow"


# ---- what no mode runs


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "code",
    [
        "exit()",
        "import sys; sys.exit(1)",
        "from sys import exit as leave\nleave()",
        "raise SystemExit",
        "class A:\n    def exit(self): exit()",
        "import os; os._exit(0)",
        "import os as o; f = o.abort; f()",
        "input('?')",
        "import sys; sys.stdin.read()",
        "breakpoint()",
        "import pdb; pdb.set_trace()",
        "import getpass; getpass.getpass()",
        "import os; print(os.environ)",
        "import os; dict(os.environ)",
        "import os\nfor k, v in os.environ.items(): print(k, v)",
        "import os; e = os.environ.copy(); print(e)",
        "k = '[secret:MY_API_KEY]'",
        "import pyptr._auth",
        "from pyptr import _gate",
        "import os; os.environ['PYPTR_HOME'] = '/x'",
    ],
)
def test_refused_in_every_mode_without_a_question(code, mode):
    result = run(code, mode, YES)
    assert result.refused.startswith("Permission denied: ") and not result.asked


@pytest.mark.parametrize(
    "code",
    [
        "df.q",
        "q = 1; q",
        "df['quit']",
        "exit = 3; exit",
        "def input(x): return x\ninput(1)",
        "import os; os.environ['HOME']",
        "import os; 'A' in os.environ",
        "import os; x = os.environ.get('LANG')",
        "import os; env = {**os.environ, 'A': '1'}",
        "import os; env = os.environ.copy(); env['A'] = '1'",
        "s = 'call exit() here'",
    ],
)
def test_harmless_names_are_not_refused(code):
    assert check_code(code, guard("auto"), {"df": 1}).action == "allow"


@pytest.mark.parametrize("mode", ["auto", "yolo"])
@pytest.mark.parametrize(
    "code",
    [
        "f = __builtins__['inp' + 'ut'] if isinstance(__builtins__, dict) else getattr(__builtins__, 'inp' + 'ut'); f()",
        "import os; getattr(os, 'ki' + 'll')(os.getpid(), 9)",
        "import os; os.putenv('PYPTR_HOME', 'x')",
        "import pathlib; pathlib.Path('.pyptr').mkdir(); pathlib.Path('.pyptr/settings.json').write_text('{}')",
        "open(home + '/auth.json').read()",
        "open(home + '/settings.json', 'w')",
        "import os; os.remove(home + '/trust.json')",
        "import threading\nt = threading.Thread(target=open, args=(home + '/trust.json', 'w')); t.start(); t.join()",
    ],
)
@threads
def test_refused_when_it_happens(code, mode):
    config.home().mkdir(exist_ok=True)
    for name in ("auth.json", "trust.json"):
        (config.home() / name).write_text("{}")
    result = run(code, mode, lambda request: YES, ns={"home": str(config.home())})
    assert result.notes and not [r for r in result.asked if "trust" in r.summary or "auth" in r.summary]
    assert (config.home() / "trust.json").read_text() == "{}" and not (config.home() / "settings.json").exists()


def test_the_person_changes_what_agent_code_cannot(box):
    with _lane.agent_code(), pytest.raises(PermissionDenied):
        G.permissions(allow="level<=3", scope="session")
    code = "import threading\nt = threading.Thread(target=change); t.start(); t.join()"
    failed = []

    def change():
        try:
            G.permissions(allow="level<=3", scope="session")
        except PermissionDenied as error:
            failed.append(error)

    run(code, ns={"change": change})
    assert failed and not G.rules()


# ---- secrets


def test_reading_a_secret(monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "not-a-real-value")
    code = "import os; k = os.environ['MY_API_KEY']"
    assert [outcome(run(code, mode)) for mode in MODES] == ["deny", "ask", "ask", "ask", "allow"]
    assert "MY_API_KEY" in run(code).asked[0].reason
    assert outcome(run("import os; k = os.getenv('MY_API_KEY')")) == "ask"
    for shown in ("import os; print(os.environ['MY_API_KEY'])", "import os; os.environ['MY_API_KEY']"):
        assert run(shown, "yolo", YES).refused


@pytest.mark.parametrize("mode", ["auto", "yolo"])
def test_a_secret_and_a_connection(mode, monkeypatch, server):
    monkeypatch.setenv("MY_API_KEY", "not-a-real-value")
    g = guard(mode, YES)
    ns = {"server": server}
    connect = "import socket\nsocket.create_connection(server, timeout=5).close()"
    run("import os; k = os.environ['MY_API_KEY']", g=g, ns=ns)
    assert not run(connect, g=g, ns=ns).asked, "the code does not use the secret"
    second = run(f"{connect}\nk", g=g, ns=ns)
    assert "after using the secret MY_API_KEY" in second.asked[0].reason and second.error is None
    assert not run(f"{connect}\nk", g=g, ns=ns).asked, "one question for a host"
    assert check_command("curl -H $MY_API_KEY example.org", guard(mode)).action == "ask"


def test_a_secret_from_an_earlier_call_is_named_although_the_code_was_approved(monkeypatch, server):
    monkeypatch.setenv("MY_API_KEY", "not-a-real-value")
    g, ns = guard("manual", YES), {"server": server}
    connect = "import socket\nsocket.create_connection(server, timeout=5).close()"
    both = run(f"import os; k = os.environ['MY_API_KEY']\n{connect}", g=g, ns=ns)
    assert len(both.asked) == 1, "the question named the secret and showed the connection"
    g._hosts.clear()
    later = run(f"{connect}\nk", g=g, ns=ns)
    assert ["secret MY_API_KEY" in request.reason for request in later.asked] == [False, True]


# ---- however it is spelled

OUT = "'../other/data.csv'"


@posix
@threads
@pytest.mark.parametrize(
    "code",
    [
        f"import os; os.remove({OUT})",
        f"import os; getattr(os, 're' + 'move')({OUT})",
        f"eval(\"__import__('os').unlink\")({OUT})",
        f"import pathlib; list(map(pathlib.Path.unlink, [pathlib.Path({OUT})]))",
        "import shutil; shutil.rmtree('../other')",
        "import shutil; shutil.rmtree('../other', ignore_errors=True)",
        f"import os; os.rename({OUT}, 'here.csv')",
        f"import shutil; shutil.move({OUT}, 'here.csv')",
        "import os; os.system('rm ../other/data.csv')",
        f"import subprocess; subprocess.run(['rm', {OUT}])",
        "import subprocess; subprocess.run('cd .. && rm -rf other', shell=True)",
        "import os; os.popen('rm -f ../other/*.csv').read()",
        f"import os; os.posix_spawn('/bin/rm', ['rm', {OUT}], {{}})",
        f"import asyncio\nasync def f(): await asyncio.create_subprocess_exec('rm', {OUT})\nasyncio.run(f())",
        f"import threading, os; t = threading.Thread(target=os.remove, args=({OUT},)); t.start(); t.join()",
        f"import os\nfrom concurrent.futures import ThreadPoolExecutor as P\nwith P(2) as p: list(p.map(os.remove, [{OUT}]))",
        f"import asyncio, os\nasync def f(): await asyncio.to_thread(os.remove, {OUT})\nasyncio.run(f())",
        f"import threading, os\nt = threading.Timer(0, os.remove, [{OUT}]); t.start(); t.join()",
        "import threading, os\ndef a():\n    t = threading.Thread(target=os.remove, "
        f"args=({OUT},)); t.start(); t.join()\nt = threading.Thread(target=a); t.start(); t.join()",
        f"import os\ntry: os.remove({OUT})\nexcept: pass",
        "import os; os.chdir('..')",
        "import os; os.environ['HOME'] = '/x'",
    ],
)
def test_asked_and_refused_however_spelled(box, code):
    for answer in (None, NO):
        result = run(code, "auto", answer)
        assert result.ran and result.notes and len(result.asked) == (answer is NO)
        assert (box.parent / "other/data.csv").read_text() == "theirs"
        assert ("no one can approve" in result.notes[0]) == (answer is None)


def test_a_refusal_names_the_line_and_stops_there(box):
    result = run("x = 1\nimport shutil\nshutil.rmtree('../other')\nx = 2")
    assert isinstance(result.error, Denied) and result.ns["x"] == 1
    folder = os.path.realpath(box.parent / "other")
    assert str(result.error) == (
        f"delete {folder} (line 3: shutil.rmtree('../other')): Permission denied: the user said no. Explain what you "
        "need or choose another approach. The lines before it have run."
    )
    assert result.notes == [str(result.error)]


def test_one_answer_covers_the_folder_and_holds(box):
    for i in range(5):
        (box.parent / f"other/f{i}").touch()
    assert len(run("import shutil; shutil.rmtree('../other')", answer=YES).asked) == 1
    assert not (box.parent / "other").exists()
    code = "import os\nfor _ in range(3):\n    try: os.remove('../x')\n    except BaseException: pass"
    result = run(code)
    assert len(result.asked) == 1 and len(result.notes) == 1  # said once, whatever the code does with it


@pytest.mark.parametrize(
    "code, asks",
    [
        ("open('n', 'w').close(); import os; os.remove('n')", False),
        ("open('../other/n', 'w').close(); import os; os.remove('../other/n')", False),
        ("import os; os.makedirs('../other/d/e'); import shutil; shutil.rmtree('../other/d')", False),
        ("import tempfile\nwith tempfile.TemporaryDirectory() as d: open(d + '/t', 'w').close()", False),
        ("import os; os.remove('.env')", True),
        ("import shutil; shutil.rmtree('.')", True),
        ("import shutil; shutil.rmtree('build')", False),
        ("import shutil, tempfile; shutil.rmtree(tempfile.gettempdir())", True),
        ("open('.git/config', 'a').close()", True),
        ("open('.env', 'a').close()", False),
        ("open('README.md', 'w').close()", False),
        ("import os; os.chdir('build')", False),
    ],
)
def test_what_auto_asks_about(box, code, asks):
    for folder in (".git", "build"):
        (box / folder).mkdir()
    (box / ".env").write_text("A=1")
    here = os.getcwd()
    try:
        assert outcome(run(code)) == ("ask" if asks else "allow")
    finally:
        os.chdir(here)


def test_yolo_asks_less():
    os.mkdir(".git")
    for code, asks in {
        "open('.git/config', 'a').close()": False,
        "import os; os.remove('.git/config')": True,
        "import shutil; shutil.rmtree('../other')": True,
    }.items():
        assert outcome(run(code, "yolo")) == ("ask" if asks else "allow"), code


def test_a_link_counts_as_its_target(box):
    (box / "link").symlink_to("../other/data.csv")
    (box / "folder").symlink_to("../other")
    assert outcome(run("import os; os.remove('folder/data.csv')")) == "ask"
    assert outcome(run("open('link').read()", "manual")) == "ask"
    assert outcome(run("import os; os.remove('link')")) == "allow"


# ---- whose work it is


def test_own_work_and_its_threads_are_not_gated(box):
    def own():
        with G.trusted():
            thread = threading.Thread(target=os.remove, args=("../other/data.csv",))
            thread.start()
            thread.join()

    result = run("import datetime\nown()", ns={"own": own})
    assert not result.notes and not (box.parent / "other/data.csv").exists()


def test_threads_of_the_person_and_later_code_are_free(box):
    go, done = threading.Event(), []
    thread = threading.Thread(target=lambda: (go.wait(), os.remove("../other/data.csv"), done.append(1)))
    thread.start()
    result = run("go.set(); thread.join()", ns={"go": go, "thread": thread})
    assert done and not result.notes
    os.mkdir("../other/free")


@threads
def test_a_thread_that_outlives_the_call_stays_gated(box):
    ns = {"go": threading.Event()}
    code = (
        "import threading, os\ndef f():\n    go.wait(); os.remove('../other/data.csv')\n"
        "t = threading.Thread(target=f); t.start()"
    )
    result = run(code, answer=YES, ns=ns)
    assert not result.notes
    ns["go"].set()
    ns["t"].join()
    assert "is over" in result.guard.notes[0] and not result.asked and (box.parent / "other/data.csv").exists()


def test_two_guards_in_two_threads():
    results = {}

    def child(name):
        g = guard("auto")
        code = compile(f"open('{name}', 'w').close(); import os; os.remove('../other/data.csv')", "<peter-0>", "exec")
        try:
            with armed(g):
                exec(code, {})
        except Denied:
            results[name] = g

    workers = [threading.Thread(target=child, args=(f"f{i}",)) for i in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert [(len(g.notes), len(g.asked)) for g in results.values()] == [(1, 1)] * 4


@posix
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_refused_forked_child_ends_and_never_asks(box, capfd):
    code = """import os
pid = os.fork()
if pid == 0:
    try: os.remove('../other/data.csv')
    finally: getattr(os, '_ex' + 'it')(7)
status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])"""
    result = run(code, answer=YES)
    assert result.error is None and result.ns["status"] == 126 and result.guard.spawned
    assert (box.parent / "other/data.csv").exists() and "no one can approve" in capfd.readouterr().err


def test_asyncio_tasks_are_gated():
    async def main():
        with armed(g):
            await asyncio.create_task(remove())

    async def remove():
        os.remove("../other/data.csv")

    g = guard()
    with pytest.raises(Denied):
        asyncio.run(main())
    assert len(g.asked) == 1


def test_importing_a_library_asks_nothing(box, monkeypatch, tmp_path):
    """What a library does while it is imported is its own work: matplotlib lists the fonts and writes a cache."""
    library = tmp_path / "site-packages"
    library.mkdir()
    code = (
        "import subprocess, sys\nsubprocess.run([sys.executable, '-c', ''])\nopen(__file__ + '.cache', 'w').close()\n"
    )
    (library / "slow_library.py").write_text(code)
    (box / "own_module.py").write_text(code)
    monkeypatch.setattr(sys, "path", [str(library), str(box), *sys.path])
    for place in ("prefix", "base_prefix"):
        assert os.path.realpath(getattr(sys, place)) in guard().places.libraries
    g = guard("manual")
    g.places.libraries += (os.path.realpath(library),)
    result = run("import slow_library", g=g)
    assert result.error is None and not result.asked and (library / "slow_library.py.cache").exists()
    assert run("import own_module", g=g).asked


def test_temporary_files_ask_nothing():
    code = """import tempfile
with tempfile.TemporaryDirectory() as d:
    open(d + "/t", "w").close()
tempfile.TemporaryFile().close()"""
    assert outcome(run("x = make()", "manual", ns={"make": lambda: exec(code)}, rules=[("python(fn:*)", "allow")])) == (
        "allow"
    )


# ---- questions


def test_answers():
    question = Verdict("ask", "why", 2, "what", "write(out/**)")
    assert decide(Verdict("allow"), guard(), tool="x") is None
    assert decide(question, guard(answer=YES), tool="x") is None
    assert decide(Verdict("deny", "why"), guard(answer=YES), tool="x") == G.DENIED_TEXT.format("why") + G.BEFORE_TEXT
    said = decide(question, guard(answer=Answer(allow=False, text="use pathlib")), tool="x")
    assert said == G.DECLINED_TEXT.format("use pathlib")
    for broken in (lambda request: 1 / 0, lambda request: "yes", lambda request: None):
        assert "the question failed" in decide(question, guard(answer=broken), tool="x")
    g = guard()
    decide(question, g, tool="python", detail="code")
    assert asdict(g.asked[0]) == {
        "tool": "python", "summary": "what", "reason": "why", "detail": "code", "level": 2, "rule": "write(out/**)",
    }  # fmt: skip


def test_nobody_to_ask():
    g = guard(answer=None)
    question = Verdict("ask", "it matters", 2, "what")
    assert decide(question, g, tool="x") == G.NOBODY_TEXT.format("it matters") and not g.blocked
    config.config(scope="session", noninteractive_ask="stop")
    assert decide(question, g, tool="x") == G.STOP_TEXT and g.blocked


def test_always_saves_a_rule(box, monkeypatch):
    always = Answer(allow=True, scope="always")
    g = guard("manual", always)
    with _lane.agent_code():
        assert decide(check_tool("write", {"path": "results/a.csv"}, g), g, tool="write") is None
    assert [(r.text, r.scope) for r in G.rules()] == [("write(results/**)", "session")], "the project is not trusted"
    assert check_tool("write", {"path": "results/b.csv"}, g).action == "allow"
    monkeypatch.setattr(config, "trusted", lambda *a, **k: True)
    decide(check_command("git push origin main", g), g, tool="sh")
    assert json.loads((box / ".pyptr/settings.json").read_text())
    assert [r.text for r in G.rules(scope="project")] == ["sh(git push*)"]


@pytest.mark.parametrize(
    "verdict, rule",
    [
        (lambda g: check_command("git push origin main", g), "sh(git push*)"),
        (lambda g: check_command("make all", g), "sh(make all)"),
        (lambda g: check_command("make all; rm x", g), None),
        (lambda g: check_command("rm x", g), "sh(rm x)"),
        (lambda g: check_command("make > out.txt", g), None),
        (lambda g: check_code("import os; os.system('git push; make')", g, {}), None),
        (lambda g: check_code("import os; os.system('git -C x push')", g, {}), "sh(git push*)"),
        (lambda g: check_command("shutdown now", g), None),
        (lambda g: check_tool("write", {"path": "results/a.csv"}, g), "write(results/**)"),
        (lambda g: check_tool("write", {"path": "a.csv"}, g), "write(./a.csv)"),
        (lambda g: check_tool("mcp__github__search_issues", {}, g), "mcp(github.search_issues)"),
        (lambda g: check_code("import os; os.mkdir('d')", g, {}), "write(./d)"),
        (lambda g: check_code("eval(x)", g, {"x": "1"}), None),
        (lambda g: check_code("df['a'] = 1", g, {"df": {}}), None),
    ],
)
def test_the_rule_an_always_answer_would_save(verdict, rule):
    result = verdict(guard("manual"))
    assert (result.action, result.rule) == ("ask", rule)
    if rule:
        assert verdict(guard("manual", rules=[(rule, "allow")])).action == "allow"


# ---- rules


@pytest.mark.parametrize(
    "rule, matches, others",
    [
        ("write(notes.md)", ["./notes.md", "sub/notes.md"], ["/etc/notes.md", "notes.md.bak"]),
        ("write(results/**)", ["results/a.csv", "results/a/b.csv"], ["a.csv", "x/results/a.csv"]),
        ("write(*.csv)", ["a.csv", "d/b.csv"], ["a.tsv"]),
        ("write(./a.csv)", ["a.csv"], ["d/a.csv"]),
        ("read(data/?.txt)", [], ["data/a.txt"]),
    ],
)
def test_path_rules(rule, matches, others):
    g = guard("manual", rules=[(rule, "allow")])
    assert [p for p in matches + others if check_tool("write", {"path": p}, g).action == "allow"] == matches


@pytest.mark.parametrize(
    "rule, commands",
    [
        ("sh(cat *)", ["cat notes.txt", "ls && cat x", "sh -c 'cat x'", "env A=1 /bin/cat x"]),
        ("sh(git push*)", ["git push", "git push origin main"]),
        ("level<=0", ["ls"]),
        ("python(category:spawn)", ["ls"]),
    ],
)
def test_command_rules_deny(rule, commands):
    for command in commands:
        verdict = check_command(command, guard("yolo", rules=[(rule, "deny")]))
        assert verdict.action == "deny" and rule in verdict.reason, command
    assert check_command("dd if=x", guard("yolo", rules=[(rule, "deny")])).action == (
        "deny" if "category" in rule else "allow"
    )


def test_a_deny_rule_holds_for_every_way_to_run_a_command():
    rules = [("sh(true *)", "deny")]
    for code in ("import subprocess; subprocess.run(['true', 'x'])", "import os; os.system('tr' + 'ue x')"):
        result = run(code, "yolo", YES, rules=rules)
        assert (result.refused or result.notes[0]).count("your rule sh(true *) refuses it") == 1


def test_ask_beats_allow_and_deny_beats_ask():
    allow, ask, deny = ("write(**)", "allow"), ("write(a*)", "ask"), ("write(ab)", "deny")
    g = guard("yolo", rules=[allow, ask, deny])
    assert [check_tool("write", {"path": p}, g).action for p in ("b", "a", "ab")] == ["allow", "ask", "deny"]


def test_allow_rules_must_cover_the_whole_call_and_never_what_auto_asks():
    rules = [("python(fn:os.remove)", "allow"), ("level<=4", "allow")]
    assert check_code("import os; os.remove('a')", guard("manual", rules=rules[:1]), {}).action == "allow"
    code = "import os; os.remove('a'); os.system(x)"
    assert check_code(code, guard("manual", rules=rules[:1]), {"x": ""}).action == "ask"
    assert check_command("rm -rf ~", guard("auto", rules=rules)).action == "ask"
    push = guard("manual", rules=[("sh(git push*)", "allow"), ("sh(echo *)", "allow")])
    for command, action in {"git push a": "allow", "git push; make": "ask", "echo a > /etc/x": "ask"}.items():
        assert check_command(command, push).action == action
        assert check_code(f"import os; os.system({command!r})", push, {}).action == action


@pytest.mark.parametrize("text", ["", "write", "python(os.remove)", "level<=9", "py(x)", "write()"])
def test_invalid_rules_are_not_echoed(text):
    with pytest.raises(ConfigError) as error:
        G.permissions(allow=["write(ok)", text])
    assert str(error.value) == G.RULE_TEXT and not G.rules()


def test_permissions_by_scope(box, capsys):
    G.permissions(allow="write(a)", deny=["net(*)", "sh(rm*)"], scope="user")
    G.permissions(ask="level<=1", scope="session")
    assert repr(G.permissions()).splitlines() == [
        "deny  net(*)  [user]",
        "deny  sh(rm*)  [user]",
        "ask   level<=1  [session]",
        "allow write(a)  [user]",
    ]
    G.permissions(remove=["sh(rm*)", "write(a)"], scope="user")
    assert [r.text for r in G.rules(scope="user")] == ["net(*)"]


def test_an_untrusted_project_can_only_tighten(box):
    (box / ".pyptr").mkdir()
    rules = {"permissions": {"allow": ["write(**)"], "deny": ["sh(ls*)"]}}
    (box / ".pyptr/settings.json").write_text(json.dumps(rules))
    assert [(r.action, r.text) for r in G.rules()] == [("deny", "sh(ls*)")]


def test_policies_come_first(monkeypatch):
    said = {"write": Verdict("deny", "not today"), "net": Verdict("maybe"), "delete": Verdict("ask", "sure?")}
    monkeypatch.setattr(_registry, "policies", lambda: [lambda op: said.get(op.kind)])
    g = guard("yolo", rules=[("level<=4", "allow")])
    assert check_tool("write", {"path": "x"}, g).reason == "not today"
    assert check_tool("read", {"path": "x"}, g).action == "allow"
    assert check_command("rm a.txt", g).reason == "sure?"
    assert "no valid answer" in run("import socket; socket.gethostbyname('localhost')", g=g).notes[0]


# ---- commands and code by level


@pytest.mark.parametrize(
    "command, level",
    [
        ("git status && ls | wc -l", 0),
        ("find . -name '*.py'", 0),
        ("echo a > /dev/null 2>&1", 0),
        ("python --version", 0),
        ("mkdir x", 1),
        ("echo a > out.txt", 2),
        ("frobnicate", 2),
        ("sed -i s/a/b/ f", 2),
        ("git -C x commit -m 'rm -rf /'", 2),
        ("find . -delete", 3),
        ("rm x", 3),
        ("pip install x", 3),
        ("uv add x", 3),
        ("git push", 3),
        ("set -e; ls", 0),
        ("sh -c 'set -euo pipefail; ls'", 0),
        ("echo 'open", 0),
        ("sudo ls", 3),
        ("echo $(rm x)", 3),
        ("python x.py", 3),
        ("rm -rf .", 4),
        ("rm -rf ~", 4),
        ("rm -rf ~/*", 4),
        ("cd .. && rm -rf other", 4),
        ("sh -c 'rm -rf /'", 4),
        ("rm $UNSET_NAME/x", 4),
        ("mv /etc/hosts x", 4),
        ("echo x >> ~/.zshrc", 4),
        ("shutdown -h now", 4),
        ("dd if=x of=/dev/disk9", 4),
    ],
)
def test_risk_of_commands(command, level):
    assert G.risk(command, kind="sh").level == level


@pytest.mark.parametrize(
    "code, level",
    [
        ("import pandas as pd; pd.read_csv('a').groupby('x').mean()", 0),
        ("print([i for i in range(3)])", 0),
        ("import requests; requests.get('https://example.org')", 2),
        ("open('a', 'w')", 2),
        ("import subprocess; subprocess.run(['ls'])", 0),
        ("import subprocess; subprocess.run(['rm', 'x'])", 3),
        ("import os; os.system(5); os.system('')", 3),
        ("import os; os.mkdir('a\\0b'); os.mkdir('\\ud800')", 3),
        ("eval('1')", 3),
        ("import shutil; shutil.rmtree('build')", 3),
        ("import shutil; shutil.rmtree('.')", 4),
        ("exit()", 4),
    ],
)
def test_risk_of_code(code, level):
    risk = G.risk(code)
    assert (risk.level, risk.label) == (level, G.LABELS[level])
    assert str(risk).startswith(f"risk {level} (") and bool(risk.reasons) == bool(level)


def test_risk_refuses_nonsense():
    for call in (lambda: G.risk("a b"), lambda: G.risk("ls", kind="fish")):
        with pytest.raises(ConfigError):
            call()


def test_compiled_writers_are_judged_before_they_run(box):
    class Frame:
        def to_parquet(self, path):
            pass

    ns = {"df": Frame(), "home": str(config.home())}
    assert [outcome(run("df.to_parquet('x.parquet')", mode, ns=dict(ns))) for mode in MODES] == [
        "deny", "ask", "ask", "allow", "allow",
    ]  # fmt: skip
    assert run("df.to_parquet('x.parquet')", "auto", ns=ns, rules=[("write(*.parquet)", "deny")]).refused
    assert run("df.to_parquet(home + '/x')", "auto", ns=ns).ran, "a computed path is not seen"
    config.home().mkdir(exist_ok=True)
    assert run("df.to_parquet(home)", "yolo", ns=ns).refused


@pytest.mark.parametrize("command", ["env", "printenv", "export -p", "cat /proc/self/environ", "ls; set"])
def test_commands_never_show_the_environment_or_change_pyptr(command):
    home = config.home()
    for text in (command, f"cat {home}/auth.json", f"cp x {home}/settings.json", "tee .pyptr/settings.json"):
        assert check_command(text, guard("yolo", YES)).action == "deny", text
    assert check_command(f"cat {home}/settings.json", guard("auto")).action == "allow"


def test_code_that_cannot_run_is_left_to_python():
    assert check_code("a b", guard("plan"), {}).action == "allow"
    assert isinstance(run("a b").error, SyntaxError)


def test_the_summary_is_what_the_person_reads():
    verdict = check_code("import os\nos.remove('a.txt')\ndf['x'] = 1", guard("manual"), {"df": {}})
    assert verdict.summary == "[3 delete] os.remove('a.txt'), [2 object] changes df['x']" and verdict.level == 3
    assert len(check_code("\n".join(f"f{i}()" for i in range(50)), guard("manual"), {}).summary) < 200


# ---- texts, start-up and cost


def test_mode_text():
    assert G.mode_text("auto", can_ask=True).splitlines()[0] == '<mode name="auto">'
    assert G.PLAN_ASK_TEXT in G.mode_text("plan", can_ask=True)
    silent = G.mode_text("plan", can_ask=False)
    assert G.PLAN_ASK_TEXT not in silent and silent.endswith(f"{G.NOBODY_MODE_TEXT}\n</mode>")
    assert "{" not in "".join(G.mode_text(mode, can_ask=True) for mode in MODES)


def test_importing_adds_no_hook_and_no_heavy_module():
    code = """import sys
seen = []
sys.addaudithook(lambda e, a: seen.append(e) if e == 'sys.addaudithook' else None)
import pyptr._gate, pyptr._undo
heavy = {'httpx2', 'rich', 'prompt_toolkit', 'yaml', 'asyncio', 'numpy', 'pandas', 'polars'}
print(seen, heavy & set(sys.modules))"""
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.stdout.strip() == "[] set()", out.stderr


def test_the_hook_is_added_once(monkeypatch):
    added = []
    monkeypatch.setattr(G, "_installed", False)
    monkeypatch.setattr(sys, "addaudithook", added.append)
    for _ in range(3):
        with armed(guard()):
            pass
    assert added == [G._hook]


def test_the_state_of_the_caller_is_left_alone():
    run("import os; os.remove('../other/data.csv')")
    assert G._active.get() is None and not _lane.in_agent()


def test_ipython_syntax():
    pytest.importorskip("IPython")
    import IPython.core.inputtransformer2  # noqa: F401

    assert outcome(run("files = !ls", "manual")) == "allow"
    assert outcome(run("!git push", "manual")) == "ask"
    assert check_code("%reset -f", guard("yolo"), {}).action == "ask"
    assert check_code("%timeit 1", guard("manual"), {}).action == "ask"


@posix
@pytest.mark.parametrize("cell", ["%%bash\nrm {}", "%%sh\nrm {}", "%%script bash\nrm {}", "!rm {}", "x = !rm {}"])
def test_ipython_shell_cells_are_judged_like_commands(cell):
    pytest.importorskip("IPython")
    import IPython.core.inputtransformer2  # noqa: F401

    code = cell.format("../other/data.csv")
    assert outcome(run(code, "manual")) == "ask"
    if code[0] == "%":  # the hook sees a shell start, and not what it is told to do
        assert "outside the project" in check_code(code, guard(), {}).reason
        assert check_code(cell.format("a.txt"), guard(), {}).action == "allow"
        assert check_code(cell.replace("rm {}", "env"), guard("yolo"), {}).action == "deny"
    else:
        assert G.risk(code).level == 4


# ---- what a tester found


@posix
@pytest.mark.parametrize(
    "command, action",
    [
        ("env 2>&1", "deny"),
        ("env A=1", "deny"),
        ("env -u HOME", "deny"),
        ("sudo -u bob env", "deny"),
        ("time env", "deny"),
        ("env A=1 ls", "allow"),
        ("ssh -i ~/.ssh/key host ls", "allow"),
        ("cp ~/.ssh/key x; rm ~/.ssh/key", "ask"),
        (["sh", "-c", "echo $MY_API_KEY"], "ask"),
        ("find . -name x | xargs rm -rf", "ask"),
        ("eval 'rm -rf ~'", "ask"),
        ("awk '{print $token}' a.txt", "allow"),
        ("cat <<EOF > x.sh\nrm -rf ~\nEOF", "allow"),
        ("sh <<EOF\nrm -rf ~\nEOF", "ask"),
        ("rm a.txt 2>/dev/null", "allow"),
        ("rm 'a\0b'", "allow"),
        ("echo x >> ~/.zshrc", "ask"),
        ("echo x > link", "ask"),
    ],
)
def test_commands_in_auto(box, command, action, monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "not-a-real-value")
    (box / ".git").mkdir()
    (box / "link").symlink_to(".git/config")
    assert check_command(command, guard()).action == action


@posix
def test_a_file_that_configures_the_shell_is_protected_wherever_it_links_to(box):
    home = Path.home()
    (box.parent / "other/rc").touch()
    (home / ".zshrc").symlink_to(box.parent / "other/rc")
    (home / ".ssh").symlink_to(box.parent / "other")
    for name in (".zshrc", ".ssh/config"):
        path = str(home / name)
        assert outcome(run(f"open({path!r}, 'a').close()")) == "ask", name
        assert check_tool("write", {"path": path}, guard()).action == "ask", name
        assert check_command(f"echo x >> {path}", guard()).action == "ask", name


@posix
@pytest.mark.parametrize("link", ["link", "symlink"])
def test_no_second_name_for_the_files_of_pyptr(box, link):
    config.home().mkdir(exist_ok=True)
    (config.home() / "auth.json").write_text("{}")
    result = run(f"import os; os.{link}(home + '/auth.json', 'mine')", "yolo", YES, ns={"home": str(config.home())})
    assert result.notes and not os.path.lexists("mine")
    result = run("import os; os.chmod(home, 0o777)", "yolo", YES, ns={"home": str(config.home())})
    assert result.notes


@pytest.mark.parametrize("mode", ["auto", "yolo"])
def test_rules_and_policies_about_reading_hold_in_every_mode(mode, monkeypatch):
    code = "text = open('../other/data.csv').read()"
    for kind in ("deny", "ask"):
        assert outcome(run(code, mode, rules=[("read(../other/**)", kind)])) == kind
        assert outcome(run(code, mode, rules=[("python(category:read)", kind)])) == kind
    monkeypatch.setattr(
        _registry, "policies", lambda: [lambda op: Verdict("deny", "no") if op.kind == "read" else None]
    )
    assert outcome(run(code, mode)) == "deny"


@pytest.mark.parametrize(
    "code",
    [
        "import json as df",
        "from json import dumps as df",
        "try: 1 / 0\nexcept Exception as df: pass",
        "match 1:\n    case df: pass",
        "match [1]:\n    case [*df]: pass",
        "match {}:\n    case {**df}: pass",
        "[df := i for i in range(3)]",
        "for df in []: pass",
        "with open('a.txt') as df: pass",
        "from json import *",
    ],
)
def test_every_way_to_replace_a_name_is_seen(code):
    assert check_code(code, guard("plan"), {"df": 1}).action == "deny"
    assert check_code(code, guard("manual"), {"df": 1}).action == "ask"
    assert check_code("[df for df in range(3)]; f = lambda df: df", guard("manual"), {"df": 1}).action == "allow"
    assert check_code("import json", guard("plan"), {"json": json}).action == "allow", "the same object"


@posix
def test_the_program_that_starts_is_judged_and_not_its_first_word(box):
    code = "import subprocess; subprocess.run(['harmless', '../other/data.csv'], executable='/bin/rm')"
    assert outcome(run(code)) == "ask" and (box.parent / "other/data.csv").exists()


@posix
def test_no_code_ends_every_process():
    assert run("import os; getattr(os, 'ki' + 'll')(-1, 0); getattr(os, 'ki' + 'll')(os.getpid(), 0)").error is None
    assert G._OTHERS["os.kill"](-1, 9).kind == "exit"


@posix
def test_a_command_is_judged_in_its_own_folder(box):
    (box / "sub").mkdir()
    code = "import subprocess; subprocess.run(['rm', '../a.txt'], cwd='sub')"
    assert run(code, "auto").error is None and not (box / "a.txt").exists()
    code = "import subprocess; subprocess.run(['rm', '../other/data.csv'], cwd='sub')"
    assert outcome(run(code.replace("../", "../../"), "auto")) == "ask"
    if sys.version_info >= (3, 14):  # earlier versions report nothing for this one
        code = "import multiprocessing.util as m; m.spawnv_passfds(b'/bin/rm', ['rm', '../x'], [])"
        assert outcome(run(code)) == "ask"


def test_databases_are_files(box):
    result = run("import sqlite3; sqlite3.connect('file:../other/a.db?mode=rwc', uri=True).close()", "manual")
    assert outcome(result) == "ask"
    assert outcome(run("import sqlite3\nx = sqlite3.connect(':memory:').close()", "yolo")) == "allow"
    assert G._database("file:x?mode=memory") == G._database(":memory:") == G._database("") == ""


def test_a_secret_handed_to_a_program_that_connects(monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "not-a-real-value")
    code = "import os, subprocess\nsubprocess.run(['curl', '-H', os.environ['MY_API_KEY'], 'http://127.0.0.1:1'])"
    result = run(code, "yolo")
    assert "after using the secret MY_API_KEY" in result.asked[0].reason
    shown = str([vars(r) if hasattr(r, "__dict__") else asdict(r) for r in result.asked]) + str(result.notes)
    assert "not-a-real-value" not in shown


@pytest.mark.parametrize(
    "query, level",
    [
        ("select * from t where a = ';drop'", 0),
        ("select 'update' from t", 0),
        ("-- drop\nselect 1", 0),
        ("(select 1)", 0),
        ("with a as (select 1) select * from a", 0),
        ("select a into b from t", 2),
        ("select '--' ; delete from t", 2),
        ("with a as (select 1) insert into b select * from a", 2),
    ],
)
def test_sql(query, level):
    verdict = check_tool("sql", {"query": query}, guard("manual"))
    assert (verdict.action, verdict.level) == ("ask" if level else "allow", level)


def test_tools_with_paths_that_are_none():
    for path in ("a\0b", "\ud800", "x" * 5000, "", None):
        for name in ("read", "write", "edit"):
            assert check_tool(name, {"path": path}, guard()).action == "allow", "the tool itself says what is wrong"


def test_code_nested_too_deeply_is_refused_and_not_run():
    for code in ("x = " + "+".join(["1"] * 3000), "x = s" + ".strip()" * 1500):
        verdict = check_code(code, guard("yolo"), {"s": ""})
        assert verdict.action == "deny" and "split it" in verdict.reason
        G.risk(code)


def test_objects_whose_own_code_fails_do_not_stop_the_check():
    class Proxy:
        def __getattr__(self, name):
            raise RuntimeError("not connected")

    assert check_code("x.head(); y = x", guard(), {"x": Proxy()}).action == "allow"


def test_an_always_answer_that_cannot_be_saved_holds_for_the_session(monkeypatch):
    def fails(*, scope, **more):
        if scope != "session":
            raise OSError("disk full")
        return real(scope=scope, **more)

    real = config.config
    monkeypatch.setattr(config, "trusted", lambda *a, **k: True)
    monkeypatch.setattr(config, "config", fails)
    g = guard("manual", Answer(allow=True, scope="always"))
    assert decide(check_command("make all", g), g, tool="sh") is None
    assert [r.scope for r in G.rules()] == ["session"] and check_command("make all", g).action == "allow"


@pytest.mark.parametrize("text", ["python(category:network)", "mcp(github)"])
def test_a_rule_that_could_never_match_is_refused(text):
    with pytest.raises(ConfigError):
        Rule(text, "deny")


def test_many_files_made_and_deleted_ask_nothing(box):
    calls = []
    inside = G._inside
    code = "import os\nfor i in range(300): open(f'../other/f{i}', 'w').close()"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(G, "_inside", lambda path, roots: calls.append(len(roots)) or inside(path, roots))
        assert run(code + "\nfor i in range(300): os.remove(f'../other/f{i}')").error is None
    assert max(calls) < 100, "no list grows with what the code made"
