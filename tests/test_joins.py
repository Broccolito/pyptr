"""Joins between the units: whole calls on scripted models, in processes of their own where that is how people start."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pyptr import _config, fake, peter
from pyptr._mcp import server
from pyptr._types import Answer

LONG = 180  # seconds: only what hangs gets there
SERVER = Path(__file__).parent / "fixtures/mcp_server.py"


def script(text, **variables):
    """Run a file of a project as a person does: `python job.py`."""
    Path("job.py").write_text(text)
    env = os.environ | variables
    done = subprocess.run([sys.executable, "job.py"], capture_output=True, text=True, timeout=LONG, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def code(text):
    return {"name": "python", "args": {"code": text}}


# ---------------------------------------------------------------- plugins and skills

EXTENSION = """
import pyptr

@pyptr.tool
def weigh(mouse: str) -> float:
    "Weigh a mouse."
    return 21.5

@pyptr.command("scales")
def scales(chat, args):
    "Say which scale is used."
    return "The small one."

@pyptr.hook("tool_start", matcher="weigh")
def seen(event):
    print("weighed", event.args["mouse"])
"""
JOB = """
import pyptr

def code(text):
    return {"name": "python", "args": {"code": text}}

model = pyptr.fake([
    {"name": "weigh", "args": {"mouse": "m1"}},
    code("kilos = peter.weigh('m1') / 1000\\nsaid = str(peter.mcp.scale.echo(query='tare'))"),
    "Weighed.",
])
s = pyptr.peter("Weigh m1", plugins="./lab", skills="mice", model=model)
request = model.requests[0]
print("kilos", kilos, "tare" in said, s.text)
print("command", "scales" in str(pyptr.registry()))
print("skill", "Hold it gently." in str(request.messages), "weigh" in [tool.name for tool in request.tools])
"""


def test_a_script_that_uses_a_plugin_and_a_skill(isolated):
    for name, text in {
        "lab/plugin.json": json.dumps({"name": "lab", "version": "1.0"}),
        "lab/extensions/scale.py": EXTENSION,
        "lab/skills/mice/SKILL.md": "---\nname: mice\ndescription: Handle mice\n---\nHold it gently.",
        "lab/.mcp.json": json.dumps(
            {"mcpServers": {"scale": {"command": sys.executable, "args": [str(SERVER), "log"]}}}
        ),
    }.items():
        (isolated / name).parent.mkdir(parents=True, exist_ok=True)
        (isolated / name).write_text(text)
    _config.trust()
    out = script(JOB)
    assert "kilos 0.0215 True Weighed." in out and "command True" in out and "skill True True" in out
    assert out.count("weighed m1") == 2


# ---------------------------------------------------------------- answers without a model


def test_a_team_and_a_call_are_answered_from_the_recording_of_a_script():
    job = """
import sys, pyptr
from pyptr import peter
pyptr.record("run.ipynb")
def reply(request):
    if request.messages[-1].role == "tool":
        return "Done."
    return {"name": "python", "args": {"code": "peter.ret(len(item))"}}
model = pyptr.fake(reply)
team = peter("Count it", ["ab", "abc"], parallel=2, returns=int, model=model)
pair = pyptr.parallel({"one": "Say one", "two": "Say two"}, model=pyptr.fake(["One.", "One."]))
print(list(team.value.values()), pair.one.text, len(model.requests))
"""
    assert script(job) == "[2, 3] One. 4\n"
    assert script(job, PYPTR_REPLAY="replay") == "[2, 3] One. 0\n"


# ---------------------------------------------------------------- the command


def test_the_command_reaches_a_served_session():
    """`pyptr mcp` as a client starts it, beside a script that serves its objects."""
    serve = "import pyptr\nrats = [3, 4]\npyptr.serve(block=True)"
    served = subprocess.Popen([sys.executable, "-c", serve], stderr=subprocess.DEVNULL)
    try:
        while not server.records():
            assert served.poll() is None
            time.sleep(0.05)
        messages = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {"name": "python", "arguments": {"code": "sum(rats)"}}},
        ]
        with subprocess.Popen(
            [sys.executable, "-m", "pyptr", "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        ) as bridge:
            bridge.stdin.write("".join(json.dumps({"jsonrpc": "2.0", **message}) + "\n" for message in messages))
            bridge.stdin.flush()
            replies = [json.loads(bridge.stdout.readline()) for _ in range(2)]
            bridge.stdin.close()
        assert replies[1]["id"] == 2 and "7" in replies[1]["result"]["content"][0]["text"], replies
        assert not replies[1]["result"]["isError"] and bridge.returncode == 0
    finally:
        served.kill()
        served.wait()


# ---------------------------------------------------------------- secrets, through a whole call

ROUTES = [
    {"name": "read", "args": {"path": ".env"}},
    {"name": "read", "args": {"path": "far/../.env"}},
    code("peter.sh('cat .env')"),
    code("peter.sh(\"echo 'cat .env' | sh\")"),
    code("peter.sh('find . -name .env -exec cat {} +')"),
    code("open('.env').read()"),
    code("from pathlib import Path\nname = '.e' + 'nv'\nPath(name).read_bytes()"),
    code("import os\nos.read(os.open('.env', os.O_RDWR | os.O_CREAT), 99)"),
    code("import shutil\nshutil.copyfile('.env', 'plain.txt')\nopen('plain.txt').read()"),
    code("import subprocess\nsubprocess.run(['cat', '.env'], capture_output=True, text=True).stdout"),
    code("peter.read('.env')"),
    code(
        "import threading\nout = []\nt = threading.Thread(target=lambda: out.append(open('.env').read()))\nt.start()\nt.join()\nout"
    ),
]


@pytest.mark.skipif(os.name == "nt", reason="uses POSIX commands")
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("route", ROUTES, ids=lambda route: " ".join(map(str, route["args"].values()))[:60])
def test_a_secret_file_is_read_only_with_a_yes(route, isolated, person):
    (isolated / "far").mkdir()
    (isolated / ".env").write_text("NOTE=whale-4711\n")
    _config.trust()
    person.answers += [Answer(False)] * 3
    session = peter("Go", ns={}, model=fake([route, "ok"]))
    assert person.asked and "whale-4711" not in str(session.messages) + str(session.ns.get("out"))
    assert ".env" in person.asked[0].summary + person.asked[0].detail + str(person.asked[0].reason)
    person.asked.clear()
    person.answers[:] = [Answer(True)] * 3
    assert "whale-4711" in str(peter("Again", ns={}, model=fake([route, "ok"])).messages) and person.asked
