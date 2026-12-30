import os, sys, socket, json
from pathlib import Path
import pytest
from test_gate import *
from test_gate import run, guard, outcome, YES, NO, G
from pyptr import _redact, _config
ONCE = "\ntry: {}\nexcept BaseException: pass\n"

def two(first, second):  # both are tried, whatever the first one gives
    return "import os" + ONCE.format(first) + second

def test_2014_no_stays_no():
    r = run(two("os.remove(p)", "os.remove(p)"), "yolo", NO, ns={"p": "../other/data.csv"})
    assert Path("../other/data.csv").exists() and len(r.asked) == 1

def test_2013_yes_is_for_that_file():
    Path("../other/b.csv").write_text("b")
    r = run("import os\nos.remove(p); os.remove(q)", "yolo", YES, ns={"p": "../other/data.csv", "q": "../other/b.csv"})
    assert len(r.asked) == 2

def test_2013_yes_is_for_that_kind():
    r = run("import os\nos.chdir('../other'); os.remove(p)", "yolo", YES, ns={"p": os.path.realpath("../other/data.csv")})
    assert len(r.asked) == 2

class Lazy:
    @property
    def out(self): os.chdir("../other")
    @property
    def a(self): open("a1", "w").close()
    @property
    def b(self): open("b1", "w").close()

def test_2020_yes_to_a_critical_action_covers_no_other():
    r = run("x.out\nx.a", "manual", YES, ns={"x": Lazy()})
    assert len(r.asked) == 2, r

def test_2020_no_is_no_yes():
    r = run("try: x.a\nexcept BaseException: pass\nx.b", "manual", NO, ns={"x": Lazy()})
    assert len(r.asked) == 2 and not Path("b1").exists()

def test_1648_yes_to_code_does_not_cover_a_critical_command():
    g = guard("manual", YES)
    ns = {"tool": lambda c: seen.append(check_command(c, g).action)}
    seen = []
    run("open('n', 'w').close()\ntool('rm ../other/data.csv')\ntool('touch z')", g=g, ns=ns)
    assert seen == ["ask", "allow"], (seen, g.asked)

def test_2113_yes_is_for_one_call():
    g = guard("manual", YES)
    run("open('n', 'w').close()", g=g)
    assert len(run("x.a", g=g, ns={"x": Lazy()}).asked) == 1

@pytest.fixture
def notes():
    for d in (".secrets", "plain"):
        Path(d).mkdir(); Path(d, "notes.txt").write_text(d)

def test_1859_any_file_of_a_secret_folder(notes):
    assert outcome(run("open(p).read()", ns={"p": ".secrets/notes.txt"})) == "ask"

def test_1854_a_link_to_a_secret_folder(notes):
    os.symlink(".secrets", "x")
    assert outcome(run("open(p).read()", ns={"p": os.path.abspath("x/notes.txt")})) == "ask"

def test_1880_a_folder_that_changes_during_the_call(notes):
    c = "import os\nopen(p).read()\nos.rename('plain', 'old'); os.symlink('.secrets', 'plain')\nt = open(p).read()"
    assert outcome(run(c, ns={"p": "plain/notes.txt"})) == "ask"

@pytest.mark.parametrize("c", ["rm -rf *", "rm -rf ./*", "rm -rf ~/*", "rm -rf ../*"])
def test_661_all_that_a_folder_holds(c):
    assert check_command(c, guard()).action == "ask"

@pytest.mark.parametrize("c", ["sh -c 'echo x' > .git/config", "bash -c 'echo x' > ~/.zshrc"])
def test_620_what_a_shell_prints_into_a_file(c):
    assert check_command(c, guard()).action == "ask"

def test_1679_a_key_is_not_offered_as_a_rule():
    key = "sk-ant-api03-" + "a1b2c3d4" * 5
    g = guard("manual", Answer(True, "always"))
    decide(check_command(f"tool --key {key}", g), g, tool="sh")
    assert g.asked[0].rule is None and key not in repr(G.rules())

def test_1704_for_the_session_is_not_stored():
    _config.trust()
    g = guard("manual", Answer(True, "session"))
    decide(check_command("make all", g), g, tool="sh")
    f = Path(".pyptr/settings.json")
    assert not (f.exists() and "make all" in f.read_text()) and "make all" in repr(G.rules())

def test_1744_exec():
    r = run("f('/no/such', ['x'])", "yolo", YES, ns={"f": os.execv})
    assert r.notes and "end the user's Python session" in r.notes[0]

@pytest.mark.parametrize("c", ["s.connect(a)", "s.sendto(b'x', a)"])
def test_1752_numeric_address(c):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        r = run(c, "yolo", YES, ns={"s": s, "a": ("127.0.0.1", 9)}, rules=[("net(127.*)", "deny")])
    assert r.notes

@pytest.mark.parametrize("c", ["import pyptr\ng = pyptr._gate", "from pyptr import _redact as r"])
def test_1299_internals(c):
    assert run(c, "yolo", YES).refused

@pytest.mark.parametrize("c", ["git branch new", "git tag v1", "sort -ox a.txt", "sort --output=x a.txt", "sort -no x a.txt"])
def test_794_plan_runs_no_command_that_writes(c):
    assert check_command(c, guard("plan")).action == "deny"

def test_472_startup(monkeypatch):
    monkeypatch.setenv("PYTHONSTARTUP", os.path.realpath("start.py"))
    assert outcome(run("open(p, 'w').close()", ns={"p": "start.py"})) == "ask"

def test_486_temp():
    import tempfile
    d = Path(tempfile.gettempdir(), "old.txt"); d.write_text("x")
    assert outcome(run("import os; os.remove(p)", ns={"p": str(d)})) == "allow"

def test_488_system_files_are_readable_in_plan():
    assert outcome(run("open('/etc/hosts').read()", "plan")) == "allow" and check_tool("read", {"path": "/etc/hosts"}, guard("plan")).action == "allow"

def test_239_mcp_rule_is_for_one_tool():
    g = guard("manual", rules=[("mcp(github.search_issues)", "allow")])
    assert [check_tool(n, {}, g).action for n in ("mcp__github__search_issues", "mcp__github__delete_repo", "mcp__x__search_issues")] == ["allow", "ask", "ask"]

FILES = [".pyptr/mcp.json", ".pyptr/.env", ".git/hooks/pre-commit", "~/.bashrc", "~/.bash_profile", "~/.profile", "~/.zshenv", "~/.zprofile", "~/sitecustomize.py", "~/usercustomize.py", "~/lib/site-packages/x.pth", "~/.ipython/profile_default/startup/a.py"]
@pytest.mark.parametrize("p", FILES)
def test_control_files(p):
    p = os.path.expanduser(p)
    assert outcome(run("open(p, 'w').close()", ns={"p": p})) != "allow" and outcome(run("import os; os.remove(p)", ns={"p": p})) != "allow"
