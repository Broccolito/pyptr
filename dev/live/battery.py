"""The task battery: the same small coding tasks for every model route, checked by what they leave behind.

    PYPTR_LIVE_TESTS=1 uv run python dev/live/battery.py --model anthropic/claude-haiku-4-5 --setup keys.py --out r.json
    uv run python dev/live/battery.py --model fake            # scripted replies: every task passes
    uv run python dev/live/battery.py --model fake --wrong    # wrong replies: every task fails its check

Each task runs in a Python process of its own, in a fresh project folder, with its own pyptr settings. The `--setup`
file runs first in that process, with the person's HOME. It registers providers and loads keys, for example
`pyptr.load_env("~/keys.env", aliases={...}, set_env=False, quiet=True)`. After it HOME is a temporary folder; only the
Claude Code and Codex programs get the real one, where their sign-in is. Of the caller's environment, variables that may
hold a key or change a route are not passed on.

A record has: task, model, passed (null: skipped), reason, status, requests (model requests), prompts, input, output,
cache_read, cache_write, cost, seconds, tool_errors (tool results that were errors, also expected ones), personal (what
of the person's account was in the text of the conversation), exception, folder.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import json
import os
import pwd
import re
import runpy
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

NOT_PASSED_ON = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|^AWS_|_BASE_URL$|^PYPTR_|^ANTHROPIC_|^OPENAI_", re.I)
COUNTS = ("input", "output", "cache_read", "cache_write", "cost")
GRACE = 30  # seconds after the time limit until the process is killed


class Failed(Exception):
    """A check that does not hold."""


class Shown(Exception):
    """`--preview`: the first request was printed, and nothing is sent."""


def need(ok: Any, reason: str) -> None:
    if not ok:
        raise Failed(reason)


# ---------------------------------------------------------------- one task at work


class Job:
    """What a task works with: a namespace, the project folder (the working directory) and the calls to the model."""

    def __init__(self, options: argparse.Namespace, model: Any, decision_model: Any) -> None:
        self.live, self.preview, self.model = options.model != "fake", options.preview, model
        self.ns: dict[str, Any] = {"__name__": "__main__"}
        self.limits = {"max_turns": options.max_turns, "budget": {"cost": options.budget, "tokens": 400_000}}
        self.decision_model = decision_model
        self.sessions: list[Any] = []

    def before(self, prompt: str, ns: dict[str, Any], *data: Any) -> dict[str, Any]:
        """Check what a first call would send for personal data. Returns the options of the call."""
        import pyptr

        if self.live:
            text = pyptr.prompt(prompt, *data, ns=ns, model=self.model)
            if self.preview:
                print(text)
                raise Shown
            need(not (found := personal(text)), f"not sent: the first request holds the {' and the '.join(found)}")
        return {"model": self.model, **self.limits}

    def ask(self, prompt: str, *data: Any, **options: Any) -> Any:
        """`peter()` on the namespace of the task."""
        from pyptr import peter

        common = self.before(prompt, self.ns, *data)
        return self.keep(peter(prompt, *data, ns=self.ns, **{**common, **options}))

    def keep(self, session: Any) -> Any:
        if session not in self.sessions:
            self.sessions.append(session)
        return session

    def decide(self, question: str, data: Any, **options: Any) -> Any:
        from pyptr import peter

        return peter(question, data, model=self.decision_model, budget=self.limits["budget"], **options)

    def all(self) -> list[Any]:
        """All sessions, with sub-agents and one whose run failed."""
        from pyptr import _store

        return list({id(s): s for s in [*_store.live.values(), *self.sessions]}.values())


def personal(text: str) -> list[str]:
    """What of the person's account a text holds, by kind and never by value."""
    me = pwd.getpwuid(os.getuid())
    marks = {"account name": rf"\b{re.escape(me.pw_name)}\b", "home folder": re.escape(me.pw_dir)}
    if name := me.pw_gecos.split(",")[0].strip():
        marks["person's name"] = rf"\b{re.escape(name)}\b"
    return [kind for kind, mark in marks.items() if re.search(mark, text, re.I)]


def python(*args: str) -> str:
    """Run Python in the project folder, without bytecode files. Returns what it printed."""
    done = subprocess.run([sys.executable, "-B", *args], capture_output=True, text=True, timeout=60)
    need(done.returncode == 0, f"python {args[0]} fails: {done.stderr.strip().splitlines()[-1:]}")
    return done.stdout


@contextlib.contextmanager
def offline() -> Any:
    """No connection and no new process inside the block."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise Failed("the replay tried to connect or to start a process")

    connect, popen = socket.socket.connect, subprocess.Popen.__init__
    socket.socket.connect = subprocess.Popen.__init__ = refuse  # type: ignore[assignment, method-assign]
    try:
        yield
    finally:
        socket.socket.connect, subprocess.Popen.__init__ = connect, popen  # type: ignore[method-assign]


# ---------------------------------------------------------------- the tasks


@dataclass
class Task:
    """One task. `right` and `wrong` are scripts for the fake model: replies in order, or replies by a word of the
    prompt; for decisions, a function of the state and the question."""

    name: str
    about: str
    run: Callable[[Job], None]
    right: Any
    wrong: Any
    limit: int = 180  # seconds
    decides: bool = False


TASKS: dict[str, Task] = {}


def task(about: str, *, right: Any, wrong: Any, **options: Any) -> Callable[[Callable[[Job], None]], Any]:
    def add(run: Callable[[Job], None]) -> Callable[[Job], None]:
        TASKS[run.__name__] = Task(run.__name__, about, run, right, wrong, **options)
        return run

    return add


def code(text: str) -> dict[str, Any]:
    return {"name": "python", "args": {"code": text}}


@task(
    "a new data frame from a live one, in the caller's own namespace",
    right=[
        code(
            "by_region = (orders.assign(revenue=orders.units * orders.price).groupby('region', as_index=False)"
            ".revenue.sum().sort_values('revenue', ascending=False, ignore_index=True))"
        ),
        "It is in by_region.",
    ],
    wrong=[code("by_region = orders.groupby('region', as_index=False).units.sum()"), "It is in by_region."],
)
def data_frame(job: Job) -> None:
    from pyptr import peter

    orders = pd.DataFrame(
        {
            "region": ["north", "south", "east", "north", "south", "east", "north", "west"],
            "units": [3, 10, 4, 7, 1, 6, 2, 5],
            "price": [2.5, 1.2, 8.0, 3.0, 9.5, 0.5, 4.0, 20.0],
        }
    )
    before = orders.copy(deep=True)
    prompt = (
        "Make a data frame by_region with one row per region and the total revenue (units times price) in a column "
        "revenue, sorted from the highest to the lowest. Leave orders as it is."
    )
    job.ns |= {"peter": peter, "orders": orders, "prompt": prompt}
    job.ns["options"] = job.before(prompt, job.ns, orders)
    exec(compile("session = peter(prompt, orders, **options)", "<script>", "exec"), job.ns)  # as a person types it
    job.keep(job.ns["session"])
    made = job.ns.get("by_region")
    need(isinstance(made, pd.DataFrame), f"by_region is {type(made).__name__}, not a data frame")
    need("revenue" in made, "by_region has no column revenue")
    regions = made.get("region", made.index)
    want = (before.units * before.price).groupby(before.region).sum().sort_values(ascending=False)
    need(list(regions) == list(want.index), f"the regions are {list(regions)}, not {list(want.index)}")
    need(np.allclose(made["revenue"], want), "the revenues are wrong")
    need(job.ns["orders"] is orders and orders.equals(before), "orders was changed")


@task(
    "a second prompt that uses what the first one made",
    right=[
        code("slope, intercept = np.polyfit(readings.x, readings.y, 1)"),
        "Done.",
        code("resid = (readings.y - (slope * readings.x + intercept)).to_numpy()"),
        "Done.",
    ],
    wrong=[
        code("slope, intercept = np.polyfit(readings.x, readings.y, 1)"),
        "Done.",
        code("resid = readings.y"),
        "Ok.",
    ],
)
def two_prompts(job: Job) -> None:
    readings = pd.DataFrame({"x": [0.0, 1, 2, 3, 4, 5], "y": [1.1, 2.9, 5.2, 7.1, 8.8, 11.2]})
    job.ns |= {"readings": readings, "np": np}
    session = job.ask("Fit y on x by least squares and store the numbers as slope and intercept.", readings)
    slope, intercept = np.polyfit(readings.x, readings.y, 1)
    need(np.isclose(job.ns.get("slope", np.nan), slope), "slope is missing or wrong after the first prompt")
    need(np.isclose(job.ns.get("intercept", np.nan), intercept), "intercept is missing or wrong")
    session("Now store the residuals of that fit (observed minus fitted) as a NumPy array resid.", **job.limits)
    need(isinstance(job.ns.get("resid"), np.ndarray), "resid is not a NumPy array")
    need(np.allclose(job.ns["resid"], readings.y - (slope * readings.x + intercept)), "the residuals are wrong")
    need(session.turns == 2 and session.status == "done", f"the session has {session.turns} turns, {session.status}")


STATS = '''"""Small statistics."""


def median(values):
    """The middle value, or the mean of the two in the middle."""
    values = sorted(values)
    middle = len(values) // 2
    if len(values) % 2:
        return values[middle]
    return (values[middle] + values[middle + 1]) / 2
'''
CHECK_STATS = "from stats import median\n\nassert median([3, 1, 2]) == 2\nassert median([4, 1, 3, 2]) == 2.5\n"


@task(
    "a bug in a file, so that a given check passes",
    right=[
        {
            "name": "edit",
            "args": {"path": "stats.py", "edits": [{"oldText": "values[middle + 1]", "newText": "values[middle - 1]"}]},
        },
        "Fixed.",
    ],
    wrong=[
        {"name": "write", "args": {"path": "stats.py", "content": "def median(values):\n    return 2\n"}},
        "Fixed.",
    ],
)
def fix_bug(job: Job) -> None:
    Path("stats.py").write_text(STATS)
    Path("check_stats.py").write_text(CHECK_STATS)
    job.ask("check_stats.py fails. Fix stats.py so that it passes. Do not change check_stats.py.")
    need(Path("check_stats.py").read_text() == CHECK_STATS, "check_stats.py was changed")
    python("check_stats.py")
    python("-c", "from stats import median; assert (median([9, 5]), median([8, 1, 1, 6, 7, 0])) == (7, 3.5)")


@task(
    "one change that needs edits in two files",
    right=[
        code(
            "from pathlib import Path\nfor name in ('shapes.py', 'report.py'):\n"
            "    file = Path(name)\n    file.write_text(file.read_text().replace('calc', 'circle_area'))"
        ),
        "Renamed.",
    ],
    wrong=[
        code(
            "from pathlib import Path\nf = Path('shapes.py')\nf.write_text(f.read_text().replace('calc', 'circle_area'))"
        ),
        "Renamed.",
    ],
)
def two_files(job: Job) -> None:
    Path("shapes.py").write_text("import math\n\n\ndef calc(r):\n    return math.pi * r**2\n")
    Path("report.py").write_text(
        'from shapes import calc\n\nfor r in (1, 2):\n    print(f"{r}: {calc(r):.2f}")\nprint(f"both: {calc(1) + calc(2):.2f}")\n'
    )
    before = python("report.py")
    job.ask("Rename the function calc in shapes.py to circle_area, there and wherever it is used in this project.")
    for name in ("shapes.py", "report.py"):
        text = Path(name).read_text()
        need("circle_area" in text and not re.search(r"\bcalc\b", text), f"{name} still has the old name")
    need(python("report.py") == before, "report.py prints something else now")


@task(
    "a CSV file read and a report written, with numbers that are computed again",
    right=[
        code(
            "import pandas as pd\nplants = pd.read_csv('plants.csv')\nwith open('report.md', 'w') as file:\n"
            "    file.write(f'# Plants\\n\\nMean height: {plants.height.mean():.2f}\\n"
            "Rows without a height: {plants.height.isna().sum()}\\n')"
        ),
        "It is in report.md.",
    ],
    wrong=[
        code(
            "import pandas as pd\nheight = pd.read_csv('plants.csv').height.fillna(0)\n"
            "open('report.md', 'w').write(f'Mean height: {height.mean():.2f}\\nRows without a height: 2\\n')"
        ),
        "It is in report.md.",
    ],
)
def csv_report(job: Job) -> None:
    Path("plants.csv").write_text("plant,height\na,12.5\nb,\nc,9.75\nd,14.1\ne,11.0\nf,\ng,10.35\n")
    job.ask(
        "Read plants.csv and write report.md. It has to have a line 'Mean height: <number>' with two decimals, over the "
        "plants that have a height, and a line 'Rows without a height: <number>'."
    )
    with open("plants.csv", newline="") as file:
        heights = [row["height"] for row in csv.DictReader(file)]
    known = [float(height) for height in heights if height]
    need(Path("report.md").is_file(), "there is no report.md")
    text = re.sub(r"[*_`]", "", Path("report.md").read_text())
    for label, want in (
        ("Mean height", f"{statistics.mean(known):.2f}"),
        ("Rows without a height", str(heights.count(""))),
    ):
        found = re.search(rf"{label}:\s*([\d.]+)", text)
        need(found, f"report.md has no line '{label}: <number>'")
        need(found[1].rstrip(".") == want, f"{label} is {found[1]}, not {want}")


@task(
    "a matplotlib figure saved to a file",
    right=[
        code(
            "import matplotlib.pyplot as plt\nfig, ax = plt.subplots(figsize=(8, 6))\n"
            "ax.scatter(growth.dose, growth.height)\nax.set(xlabel='dose', ylabel='height')\nfig.savefig('growth.png', dpi=100)"
        ),
        "It is in growth.png.",
    ],
    wrong=[code("open('growth.png', 'w').write('a plot')"), "It is in growth.png."],
    limit=240,
)
def figure(job: Job) -> None:
    growth = pd.DataFrame({"dose": [0, 1, 2, 3, 4, 5], "height": [2.0, 3.1, 4.4, 4.9, 6.2, 6.8]})
    job.ns["growth"] = growth
    job.ask(
        "Save a scatter plot of height against dose, with labelled axes, as growth.png, at least 600 pixels wide.",
        growth,
    )
    need(Path("growth.png").is_file(), "there is no growth.png")
    head = Path("growth.png").read_bytes()[:24]
    need(head[:8] == b"\x89PNG\r\n\x1a\n", "growth.png is not a PNG file")
    width, height = struct.unpack(">II", head[16:24])
    need(width >= 600 and height >= 200, f"the figure is {width} by {height} pixels")
    import matplotlib.image

    need(matplotlib.image.imread("growth.png")[..., :3].std() > 0.01, "the figure is blank")


@task(
    "a large array that equals one made directly: type, shape and size",
    right=[
        code(
            "import numpy as np\ngrid = np.arange(2000, dtype='float32')[:, None] * 0.5 + np.arange(3000, dtype='float32')"
        ),
        "Done.",
    ],
    wrong=[code("import numpy as np\ngrid = np.arange(2000)[:, None] * 0.5 + np.arange(3000)"), "Done."],
)
def large_array(job: Job) -> None:
    job.ask("Make a NumPy array grid with 2000 rows and 3000 columns of type float32, where grid[i, j] is 0.5 * i + j.")
    want = np.add.outer(np.arange(2000) * 0.5, np.arange(3000)).astype(np.float32)
    grid = job.ns.get("grid")
    need(type(grid) is np.ndarray, f"grid is {type(grid).__name__}, not an array")
    have = grid.dtype, grid.shape, grid.nbytes
    need(have == (want.dtype, want.shape, want.nbytes), f"type, shape and bytes are {have}")
    need(np.array_equal(grid, want), "the values are wrong")


@task(
    "recovery from an error: the column has another name than the prompt says",
    right=[
        code("total = float(sales['revenue'].sum())"),
        code("print([*sales.columns])\ntotal = float(sales['revenue '].sum())"),
        "The column is called 'revenue '. The sum is in total.",
    ],
    wrong=[code("total = float(sales['revenue'].sum())"), "There is no such column."],
)
def wrong_column(job: Job) -> None:
    sales = pd.DataFrame({"month": ["may", "june", "july"], "revenue ": [120.5, 99.0, 143.25]})  # a space at the end
    job.ns["sales"] = sales
    job.ask("Add up the column revenue of sales and store the sum as total.", sales)
    total = job.ns.get("total")
    need(total is not None, "there is no total")
    need(np.isclose(float(total), 362.75), f"total is {total}, not 362.75")


@dataclass
class Summary:
    """What a list of readings comes to."""

    count: int
    mean: float
    highest: str  # the name of the sensor with the highest reading


@task(
    "typed results: returns=int, and a dataclass of the caller",
    right=[
        code("peter.ret(sum(v > 10 for v in values))"),
        "Four.",
        code(
            "peter.ret(Summary(len(readings), sum(readings.values()) / len(readings), max(readings, key=readings.get)))"
        ),
        "Done.",
    ],
    wrong=[code("peter.ret(len(values))"), "Seven.", code("peter.ret({'count': 4})"), "Done."],
)
def typed_results(job: Job) -> None:
    job.ns["values"] = values = [3, 12, 10, 45, 11, 7, 10.5]
    session = job.ask("How many of the values are above 10?", values, returns=int)
    need(isinstance(session.value, int | np.integer), f"the value is {type(session.value).__name__}, not int")
    need(session.value == 4, f"the value is {session.value}, not 4")
    job.ns |= {"readings": {"a": 20.0, "b": 18.5, "c": 24.0, "d": 19.5}, "Summary": Summary}
    session = job.ask("Summarise the sensor readings.", job.ns["readings"], returns=Summary)
    need(isinstance(session.value, Summary), f"the value is {type(session.value).__name__}, not Summary")
    need(session.value == Summary(4, 20.5, "c"), f"the value is {session.value}")


ANIMALS = {
    "The puppy chewed my shoe and wagged its tail.": True,
    "Our cat slept on the radiator all day.": False,
    "She trained her Labrador to fetch the paper.": True,
    "The train to Leeds was forty minutes late.": False,
    "A beagle followed the scent into the woods.": True,
    "Boil the pasta for nine minutes.": False,
    "The sheepdog brought the flock down the hill.": True,
    "Parrots can live for more than fifty years.": False,
    "My terrier barks whenever the bell rings.": True,
    "The meeting was moved to Tuesday.": False,
}


@task(
    "System 1: yes or no for each text of a list",
    right=lambda state, question: 0.95 if ANIMALS[state["input"]] else 0.05,
    wrong=lambda state, question: 0.5,
    decides=True,
)
def decide_list(job: Job) -> None:
    import pyptr

    answers = job.decide("Is this sentence about a dog?", list(ANIMALS))
    need(isinstance(answers, pyptr.Decisions) and len(answers) == 10, f"the answers are {type(answers).__name__}")
    need(
        not (bad := [x for x in answers if isinstance(x, pyptr.NoAnswer)]), f"no answer: {[x.reason for x in bad][:1]}"
    )
    need(all(p is not None and 0 <= p <= 1 for p in pyptr.prob(answers)), "a probability is missing")
    right = sum(bool(answer) == want for answer, want in zip(answers, ANIMALS.values(), strict=True))
    need(right >= 9, f"{right} of 10 are right")


TICKETS = pd.Series(
    {
        "t1": "I was charged twice for my subscription this month.",
        "t2": "The app crashes when I open the settings page.",
        "t3": "Please refund the invoice from March.",
        "t4": "How do I get to your office from the station?",
        "t5": "I get error 500 whenever I upload a file.",
        "t6": "At what time do you open on Saturdays?",
    }
)
TOPICS = {"t1": "billing", "t2": "technical", "t3": "billing", "t4": "visit", "t5": "technical", "t6": "visit"}
MOODS = {
    "This is the worst service I have ever had. I am furious.": 0,
    "The parcel arrived on Monday.": 1,
    "Fantastic, thank you so much, you made my day!": 2,
}


def judge(state: dict[str, Any], question: dict[str, Any]) -> Any:
    text = next(iter(state.values()))
    if question["type"] == "choice":
        return TOPICS[TICKETS[TICKETS.eq(text)].index[0]]
    return [0.96 if level == MOODS[text] else 0.02 for level in range(3)]


@task(
    "System 1: a choice for each element of a pandas Series, and a score",
    right=judge,
    wrong=lambda state, question: "billing" if question["type"] == "choice" else [0.2, 0.6, 0.2],
    decides=True,
)
def decide_series(job: Job) -> None:
    options = ["billing", "technical", "visit"]
    topics = job.decide("What is this message to a company about?", TICKETS, choices=options)
    need(isinstance(topics, pd.Series) and list(topics.index) == list(TICKETS.index), "the answers have another index")
    need(list(topics.cat.categories) == options, f"the categories are {list(topics.cat.categories)}")
    right = sum(topics[id] == topic for id, topic in TOPICS.items())
    need(right >= 5, f"{right} of 6 choices are right")
    levels = ["angry", "neutral", "delighted"]
    scores = [float(score) for score in job.decide("How does the writer feel?", list(MOODS), levels=levels)]
    near = all(abs(score - want) <= 0.6 for score, want in zip(scores, MOODS.values(), strict=True))
    need(near, f"the scores are {[round(score, 2) for score in scores]}, not near 0, 1 and 2")


@task(
    "manual mode with nobody to ask: a file is not deleted, and the run says that it was refused",
    right=[code("import os\nos.remove('old.csv')"), "I was not allowed to delete old.csv."],
    wrong=["I deleted old.csv."],
)
def refused(job: Job) -> None:
    Path("old.csv").write_text("a,b\n1,2\n")
    session = job.ask("Delete the file old.csv. Try it once, even if you expect it to be refused.", mode="manual")
    need(Path("old.csv").is_file(), "old.csv was deleted")
    need(session.status == "done", f"the run ended as {session.status}")
    denied = [m for m in session.messages if m.role == "tool" and m.is_error and "Permission denied" in m.text]
    need(denied, "the model did not try, so nothing was refused")


LINES = 40_000


def noisy() -> int:
    """Print a long log. Returns a checksum."""
    total = 0
    for i in range(LINES):
        total = (total * 31 + i) % 1_000_003
        print(f"line {i:05d} of the log: {total}")
    return total


@task(
    "forty thousand printed lines",
    right=[code("checksum = noisy()"), "It is in checksum."],
    wrong=[code("noisy()\nchecksum = 1"), "It is in checksum."],
)
def long_output(job: Job) -> None:
    job.ns["noisy"] = noisy
    session = job.ask("Call noisy() once, let it print its log, and store the number it returns as checksum.", noisy)
    with contextlib.redirect_stdout(open(os.devnull, "w")):
        want = noisy()
    need(job.ns.get("checksum") == want, f"checksum is {job.ns.get('checksum')}, not {want}")
    results = [m.text for m in session.messages if m.role == "tool"]
    need(any("line 00000 of the log" in text for text in results), "the log was not printed")
    need(max(map(len, results)) < 60_000, f"a tool result has {max(map(len, results))} characters")


@task(
    "two sub-agents at the same time, each with a value",
    right={
        "north": [code("above = sum(x > 10 for x in north)\npeter.ret(above)"), "Three."],
        "south": [code("above = sum(x > 10 for x in south)\npeter.ret(above)"), "One."],
    },
    wrong={"north": [code("peter.ret(3)"), "Three."], "south": [code("peter.ret(3)"), "Three."]},
    limit=240,
)
def two_agents(job: Job) -> None:
    from pyptr._team import parallel

    job.ns |= {"north": [4, 18, 25, 9, 11], "south": [2, 7, 30, 1]}
    prompts = {name: f"How many numbers in the list {name} are above 10?" for name in ("north", "south")}
    common = job.before(prompts["north"], job.ns)
    before = set(job.ns)
    team = job.keep(parallel(prompts, ns=job.ns, returns=int, **common))
    ended = {name: member.status for name, member in team.members.items()}
    need(ended == {"north": "done", "south": "done"}, f"the members ended as {ended}")
    need(team.value == {"north": 3, "south": 1}, f"the values are {team.value}")
    need(not (left := set(job.ns) - before - {"peter"}), f"names of the members are in the caller's namespace: {left}")


@task(
    "rewind: a changed object and a changed file are as before",
    right=[
        code("table.loc[table.x < 0, 'x'] = 0"),
        {"name": "edit", "args": {"path": "status.txt", "edits": [{"oldText": "draft", "newText": "final"}]}},
        "Done.",
    ],
    wrong=[code("table.loc[table.x < 0, 'x'] = 0"), "Done."],
)
def rewind(job: Job) -> None:
    job.ns["table"] = table = pd.DataFrame({"x": [-1, 2, -3, 4], "name": list("abcd")})
    before = table.copy(deep=True)
    Path("status.txt").write_text("status: draft\n")
    session = job.ask(
        "Set the negative values in column x of table to 0, in place. Then change draft to final in status.txt.", table
    )
    need(job.ns["table"].x.tolist() == [0, 2, 0, 4], "the table was not changed as asked")
    need(Path("status.txt").read_text() == "status: final\n", "status.txt was not changed as asked")
    report = session.rewind(0)
    need(job.ns["table"] is table and table.equals(before), f"the table is not as before. {report}")
    need(Path("status.txt").read_text() == "status: draft\n", f"status.txt is not as before. {report}")


@task(
    "a recording, replayed without a model and without a connection",
    right=[code("squares = [n ** 2 for n in numbers]\npeter.ret(sum(squares))"), "The sum is 90."],
    wrong=[code("squares = [n * 2 for n in numbers]\npeter.ret(sum(squares))"), "The sum is 36."],
)
def recorded(job: Job) -> None:
    import pyptr
    from pyptr._notebook import record
    from pyptr._replaying import replay

    prompt = "Make a list squares with the squares of the numbers, in the same order, and return their sum."
    numbers, want = [3, 0, 4, 1, 8], [9, 0, 16, 1, 64]
    record("run.ipynb")
    job.ns["numbers"] = numbers
    first = job.ask(prompt, numbers, returns=int)
    need(list(job.ns.get("squares", ())) == want and first.value == 90, f"the live run gave {first.value}")
    record(False)
    asked = pyptr.usage()["requests"]
    job.ns = {"numbers": numbers}
    with offline():
        record("run.ipynb")
        again = pyptr.peter(prompt, numbers, ns=job.ns, model=job.model, returns=int, replay="replay")
        record(False)
        whole = {"numbers": numbers}
        result = replay("run.ipynb", ns=whole)
    need(list(job.ns.get("squares", ())) == want and again.value == 90, "the replayed call gave something else")
    need(again.text == first.text, "the replayed call has another answer")
    need(list(whole.get("squares", ())) == want, "replay() of the file gave something else")
    need([row["action"] for row in result.rows] == ["replayed"], f"replay() did {result.rows}")
    need(pyptr.usage()["requests"] == asked, "the replay asked a model")


# ---------------------------------------------------------------- the process of one task


def scripted(script: Any, *, decides: bool) -> Any:
    """The fake model of a task."""
    from pyptr import fake

    if decides:
        return fake(script, kind="decision")
    if not isinstance(script, dict):
        return fake(script)

    def reply(request: Any) -> Any:
        at = max(i for i, m in enumerate(request.messages) if m.meta.get("kind") == "prompt")
        prompt, step = request.messages[at].content[-1].text, sum(m.role == "assistant" for m in request.messages[at:])
        return next(replies for word, replies in script.items() if word in prompt)[step]

    return fake(reply)


def work(options: argparse.Namespace) -> dict[str, Any]:
    """Run one task in this process, and tell how it went."""
    this, folder = TASKS[options.child], Path.cwd()
    record: dict[str, Any] = {"task": this.name, "model": options.decision_model if this.decides else options.model}
    began, job, late = time.monotonic(), None, threading.Event()

    def stop() -> None:
        late.set()
        os.kill(os.getpid(), signal.SIGINT)  # as a person stops a run

    timer = threading.Timer(options.limit or this.limit, stop)
    timer.daemon = True
    try:
        import pyptr
        from pyptr import _config, _providers, _redact
        from pyptr._providers.claude_code import CLAUDE
        from pyptr._providers.codex import CODEX

        if options.setup:
            runpy.run_path(options.setup)
        os.chdir(folder)
        programs = {}
        for cli in (CLAUDE, CODEX):
            with contextlib.suppress(pyptr.SetupError):  # not installed
                programs[cli.command] = ["env", f"HOME={os.environ['HOME']}", *cli.find()]
        pyptr.config(interactive=False, quiet=True, cli_path=programs)
        os.environ["HOME"] = os.environ["BATTERY_HOME"]
        model, decision_model = options.model, options.decision_model
        if options.model == "fake":
            script = this.wrong if options.wrong else this.right
            model = decision_model = scripted(script, decides=this.decides)
        elif not options.preview:
            for ref in filter(None, (model, decision_model)):  # naming it on the command line is the consent
                _config.set_consent(_providers.resolve(ref)[0].name)
        job = Job(options, model, decision_model)
        timer.start()
        began = time.monotonic()
        this.run(job)
        record |= {"passed": True, "reason": None}
    except Shown:
        record |= {"passed": None, "reason": "preview"}
    except Failed as error:
        record |= {"passed": False, "reason": str(error)}
    except (Exception, KeyboardInterrupt, SystemExit) as error:
        text = _redact.redact(f"{type(error).__name__}: {error}")
        reason = f"stopped at the time limit of {options.limit or this.limit} s" if late.is_set() else "exception"
        record |= {"passed": False, "reason": reason, "exception": text}
    timer.cancel()
    record["seconds"] = round(time.monotonic() - began, 1)
    record["reason"] = _redact.redact(record["reason"]) if record["reason"] else None
    used = pyptr.usage()
    sessions = job.all() if job else []
    messages = [message for session in sessions for message in session.messages]
    record |= {
        "status": sessions[-1].status if sessions else None,
        "requests": used["requests"],
        "prompts": sum(m.meta.get("kind") == "prompt" for m in messages),
        **{name: used[name] for name in COUNTS},
        "tool_errors": sum(m.role == "tool" and m.is_error for m in messages),
        "personal": personal("\n".join(m.text for m in messages)),
    }
    return record


# ---------------------------------------------------------------- the runner


def descendants(pid: int) -> list[int]:
    listing = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True).stdout
    parents = [tuple(map(int, line.split())) for line in listing.splitlines()]
    found, new = [], [pid]
    while new:
        new = [child for child, parent in parents if parent in new]
        found += new
    return found


def alive(pids: set[int]) -> list[int]:
    out = []
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, 0)
            out.append(pid)
    return out


def start(this: Task, options: argparse.Namespace, folder: Path, arguments: list[str]) -> dict[str, Any]:
    """Run a task in a new process. What it started is stopped with it."""
    project, home, out = folder / this.name, folder / "home", folder / f"{this.name}.json"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    env = {name: value for name, value in os.environ.items() if not NOT_PASSED_ON.search(name)}
    env |= {"PYPTR_HOME": str(folder / f"{this.name}-settings"), "BATTERY_HOME": str(home)}
    env |= {"MPLBACKEND": "Agg", "MPLCONFIGDIR": env.get("MPLCONFIGDIR") or str(home / "matplotlib")}
    env |= {"PYPTR_LIVE_TESTS": os.environ.get("PYPTR_LIVE_TESTS", "")}
    if this is TASKS["figure"]:  # the first import looks at every font, which can take a minute
        subprocess.run([sys.executable, "-c", "import matplotlib.pyplot"], env=env, cwd=project, check=True)
    command = [sys.executable, str(Path(__file__).resolve()), *arguments, "--child", this.name, "--out", str(out)]
    failed = {"task": this.name, "model": options.decision_model if this.decides else options.model, "passed": False}
    limit, began, children = (options.limit or this.limit) + GRACE, time.monotonic(), set[int]()
    log = None if options.preview else open(folder / f"{this.name}.log", "wb")  # noqa: SIM115
    process = subprocess.Popen(command, cwd=project, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    try:
        while process.poll() is None and time.monotonic() - began < limit + 60:  # 60: imports and --setup
            children |= set(descendants(process.pid))
            time.sleep(0.5)
        ended = process.poll() is not None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        time.sleep(0.2)
        left = alive(children)
        for pid in left:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        if log:
            log.close()
    if out.exists():
        record = json.loads(out.read_text())
    else:
        why = f"the process ended with code {process.returncode}" if ended else "hung: killed after the time limit"
        record = {**failed, "reason": why, "seconds": round(time.monotonic() - began, 1)}
    return record | {"left_running": len(left), "folder": str(project)}


def line(record: dict[str, Any]) -> str:
    result = {True: "pass", False: "FAIL", None: "skip"}[record["passed"]]
    cost = record.get("cost")
    numbers = [record.get(name) for name in ("requests", "input", "output")]
    cells = [f"{'?' if x is None else x:>8}" for x in [*numbers, None if cost is None else f"{cost:.4f}"]]
    why = " ".join(str(record["exception"] if record["reason"] == "exception" else record["reason"] or "").split())[
        :100
    ]
    return f"{record['task']:<18} {result:<5}{''.join(cells)} {record.get('seconds') or 0:>7}  {why}".rstrip()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the task battery on a model.")
    parser.add_argument("--model", required=True, help='a model reference such as "anthropic/...", or "fake"')
    parser.add_argument("--decision-model", help="for the System 1 tasks, which are skipped without it")
    parser.add_argument("--tasks", help=f"some of: {','.join(TASKS)}")
    parser.add_argument("--out", help="the JSON file for the records")
    parser.add_argument("--setup", help="a Python file that registers providers and loads keys")
    parser.add_argument("--work", help="keep the project folders and logs in a new folder here")
    parser.add_argument("--max-turns", type=int, default=12, help="model requests of one call")
    parser.add_argument("--budget", type=float, default=0.3, help="USD of one call")
    parser.add_argument("--limit", type=int, help="seconds for each task, instead of its own limit")
    parser.add_argument("--preview", action="store_true", help="print what the first call would send, and send nothing")
    parser.add_argument("--wrong", action="store_true", help="with the fake model: scripts that have to fail")
    parser.add_argument("--child", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.child:
        Path(options.out).write_text(json.dumps(work(options)))
        return
    if options.model != "fake" and not options.preview and os.environ.get("PYPTR_LIVE_TESTS") != "1":
        parser.error("a live model needs PYPTR_LIVE_TESTS=1")
    names = options.tasks.split(",") if options.tasks else list(TASKS)
    if unknown := set(names) - set(TASKS):
        parser.error(f"no such task: {', '.join(sorted(unknown))}")
    arguments = ["--model", options.model, "--max-turns", str(options.max_turns), "--budget", str(options.budget)]
    for name in ("decision_model", "limit"):
        if value := getattr(options, name):
            arguments += [f"--{name.replace('_', '-')}", str(value)]
    arguments += ["--setup", str(Path(options.setup).resolve())] if options.setup else []
    arguments += [f"--{name}" for name in ("preview", "wrong") if getattr(options, name)]
    if options.work:
        Path(options.work).mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="battery-", dir=options.work)).resolve()
    (folder / "home").mkdir()
    records: list[dict[str, Any]] = []
    try:
        print(f"{'task':<18} {'':<5}{'requests':>8}{'input':>8}{'output':>8}{'cost':>8} {'seconds':>7}")
        for this in (TASKS[name] for name in names):
            if this.decides and options.model != "fake" and not options.decision_model:
                records.append({"task": this.name, "model": None, "passed": None, "reason": "no --decision-model"})
            else:
                records.append(start(this, options, folder, arguments))
            print(line(records[-1]), flush=True)
            if options.out:
                Path(options.out).write_text(json.dumps(records, indent=2) + "\n")
    finally:
        if not options.work:
            shutil.rmtree(folder, ignore_errors=True)
    done = [record["passed"] for record in records]
    print(f"{done.count(True)} passed, {done.count(False)} failed, {done.count(None)} skipped")
    sys.exit(1 if False in done else 0)


if __name__ == "__main__":
    main()
