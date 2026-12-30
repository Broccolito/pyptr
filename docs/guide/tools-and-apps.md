---
title: "Tools and apps"
description: "Inspect objects, run programs, build and reopen apps."
---

# Tools and apps

An agent has few tools, because Python is the main one. This page shows what the agent works with, how you add a
function of your own, and how an analysis becomes an app that runs on your live objects.

| Tool of the model | What it does |
|---|---|
| `python` | Runs code in your Python session, on your objects, and shows the output and the changed names. |
| `read` | Reads a file or an image. |
| `edit` | Replaces exact text in a file. |
| `write` | Writes a file. |
| `ask` | Asks you one to four questions: `questions=[{"question": "Which arm?", "options": ["A", "B"]}]`, where `options` can be left out. The model has it only where a person can answer. |

Everything else is a helper of `peter` that the agent's code calls: `peter.sh()` runs a program, `peter.sql()` a query,
`peter.app()` serves an app. Each tool description costs tokens in every request, while a helper costs only when it
is used, and its result is a Python object that the next line can filter. The helpers work in your own code too, as
all examples on this page do. [Inside agent code](../reference/agent-code.md) lists them.

## Inspect objects, files and output

`peter.describe()` gives the short description that the model gets of an object: its type, size, columns, ranges and
missing values, within a [token budget](tokens.md#object-descriptions). The model learns what a table is without the table being sent.

```python
import pandas as pd
import pyptr
from pyptr import peter

counts = pd.DataFrame({
    "gene": ["TP53", "EGFR", "MYC", "KRAS"],
    "control": [12.0, 30.5, 8.1, None],
    "treated": [25.0, 29.0, 19.4, 3.3],
})
print(peter.describe(counts))
```

```text
DataFrame 4 x 3, 243 B
  gene str: 4 distinct, such as 'TP53', 'EGFR', 'MYC'
  control float64: 8.1 to 30.5, median 12, 25% missing
  treated float64: 3.3 to 29, median 22.2
   gene  control  treated
0  TP53     12.0     25.0
1  EGFR     30.5     29.0
2   MYC      8.1     19.4
```

`peter.write()`, `peter.read()` and `peter.edit()` handle text files, and `peter.find()`, `peter.grep()` and
`peter.ls()` look for them. An edit names the exact text that it replaces, so it fails, and changes nothing, when the
file is not what the model believed.

```python
peter.write("qc/filter.py", "MIN_COUNT = 10\nMIN_SAMPLES = 2\n")
peter.edit("qc/filter.py", [{"oldText": "COUNT = 10", "newText": "COUNT = 5"}])
hit = peter.grep("MIN_COUNT", glob="*.py")[0]
hit.file, hit.line, hit.text
```

```text
('qc/filter.py', 1, 'MIN_COUNT = 5')
```

An output longer than about 4,000 tokens reaches the model as its beginning and end, with a line that names the
rest. `peter.out("ID")` gives the full text, so the agent can search it instead of running the code again. Figures that
the code draws are shown to the model as images; `peter.plot(path="volcano.png")` also saves the current one.

`peter.search("words")` finds a helper, a function of pyptr, a skill or an MCP tool by what it does, and
`peter.help("sh")` prints one in full.

## Shell commands and scripts

`peter.sh()` runs a program and waits for it. Give a list for one program with exactly these arguments, or a string to
use the shell with its pipes and wildcards. Prefer the list: a file name with a space or a `;` stays a file name.

```python
from pathlib import Path

Path("count.py").write_text("import sys\nprint(sys.stdin.read().count('>'))\n")
fasta = ">seq1\nACGT\n>seq2\nGGCA\n"
result = peter.sh(["python", "count.py"], input=fasta, timeout=60)
result.ok, int(result.stdout)
```

```text
(True, 2)
```

A program that fails does not raise, because its message is what the agent needs: look at `ok`, `code` and
`stderr`. `python` is the interpreter of your Python session. After `timeout` seconds the program and all it started are
stopped. Environment variables that hold keys are not passed on. When a program needs one, give it with
`env={"NAME": value}`.

## Background programs

An aligner or a simulation should not hold up the conversation. `peter.bg()` starts it and returns a job with `status`,
`output()`, `write()`, `wait()` and `kill()`. `wait(until=...)` returns as soon as the output matches a pattern, which is
how to wait for a server to be ready.

```python
Path("simulate.py").write_text("""\
import time
print("ready", flush=True)
time.sleep(0.2)
print("mean 0.52")
""")
job = peter.bg(["python", "simulate.py"], name="simulation")
job.wait(timeout=60, until="ready")
job.wait(timeout=60)
job.status, job.code, job.output().splitlines()[-1]
```

```text
('done', 0, 'mean 0.52')
```

Programs run side by side, on all your cores, unlike [sub-agents](teams.md), whose code takes turns. `pyptr.jobs()`
lists them with the background sessions and apps.

## SQL and R

`peter.sql()` queries the data frames of your Python session by their names. DuckDB runs the query, so a join or a window
function over a large table is one readable statement, and the result is a data frame again. It needs the package
`duckdb`.

```python
peter.sql("""
    SELECT gene, round(treated / control, 2) AS ratio
    FROM counts WHERE control > 10 ORDER BY ratio DESC
""")
```

```text
   gene  ratio
0  TP53   2.08
1  EGFR   0.95
```

A second argument names a database, `peter.sql("SELECT * FROM samples", "lab.sqlite")`. The file is opened for reading
unless the statement changes something, and SQLite files need no extra package.

R runs as a program. Exchange tables as files, and keep the R code in a script that you can read again.

```python no-run
counts.to_csv("counts.csv", index=False)
peter.write("test.R", """\
counts = read.csv("counts.csv")
cat(t.test(counts$control, counts$treated, paired = TRUE)$p.value)
""")
float(peter.sh(["Rscript", "--vanilla", "test.R"]).stdout)
```

To work on live R objects instead, use [gptr](https://broccolito.github.io/gptr/), the R package that pyptr follows.

## Add a tool of your own

`@pyptr.tool` gives the model one of your functions. Do it when a step has one right way in your lab, such as a
normalization or a query to the sample database: the model then calls your code instead of writing its own version. The
type hints become the arguments and the docstring tells the model what the function does.

```python
import math


@pyptr.tool(readonly=True)
def fold_change(treated: float, control: float, pseudocount: float = 1.0) -> float:
    """Log2 fold change of two counts, as this lab reports it.

    Args:
        treated: Count in the treated sample.
        control: Count in the control sample.
        pseudocount: Added to both counts.
    """
    return math.log2((treated + pseudocount) / (control + pseudocount))


model = pyptr.fake([
    {"name": "fold_change", "args": {"treated": 31, "control": 7}},
    "The gene is up fourfold.",
])
session = peter("How strong is the change from 7 to 31 counts?", model=model)
session.messages[2].text
```

```text
'2.0'
```

The function is also a helper of `peter`, so the code of the agent can call it as `peter.<name>()`. With
`model_facing=False` it is only that: it costs no tokens in each request, and its arguments may be any objects, such as
a data frame. `readonly=True` says that it changes nothing, so it also runs in `plan` and `manual` mode
without a question. pyptr believes you.

`tools=` chooses the tools of a call. Names keep only those, `"-write"` leaves one out and `"+name"` adds one:

```python
model = pyptr.fake("Four genes.")
peter("Summarize counts.", counts, tools=["python", "fold_change"], model=model)
[tool.name for tool in model.requests[0].tools]
```

```text
['python', 'fold_change']
```

This says what the model is offered. It is no protection by itself, since code in `python` can write a file too;
[modes and permissions](security.md#modes) decide what may run. [Extending pyptr](extending.md#a-tool) has everything a
tool can return and the other kinds of extension, and [MCP](mcp.md) connects tools that others wrote.

## Build a versioned app

An interactive view is often the best end of an analysis: a cut-off to move, a sample to pick. `peter.app()` serves a
[Shiny for Python](https://shiny.posit.co/py/) app from your Python process, on the objects themselves, so there is no
export and no second copy of the data. It needs the [extra](../index.md#installation) `pyptr[app]`.

Ask for an app in words and the agent writes the file, serves it and reads the result of the checks:

```python no-run
peter("Build an app to browse counts, with a slider for the smallest one.", counts)
```

What it does, you can do by hand. The file is `.pyptr/artifacts/<id>/app.py`. It assigns `app` and uses your objects by
their names.

```python
source = """\
from shiny import App, render, ui

app_ui = ui.page_fluid(
    ui.h3("Counts"),
    ui.input_slider("least", "Smallest treated count", 0, 30, 5),
    ui.output_data_frame("table"),
)


def server(input, output, session):
    @render.data_frame
    def table():
        return counts[counts.treated >= input.least()]


app = App(app_ui, server)
"""
peter.write(".pyptr/artifacts/counts/app.py", source)
first = peter.app("counts", title="Counts by gene", launch=False)
change = {"oldText": "0, 30, 5", "newText": "0, 30, 10"}
peter.edit(".pyptr/artifacts/counts/app.py", [change])
second = peter.app("counts", launch=False)
print(second)
```

```text
artifact  counts  ->  .pyptr/artifacts/counts/app.py   (v002, stopped)
checks: parse ok | launch skipped | http skipped | session skipped
```

Each call keeps the file as a new version, so an edit that went wrong costs nothing. `launch=False` stops there. Without
it the app is served, and opened in your browser when you are there:

```python no-run
peter.app("counts")
```

```text
artifact  counts  ->  http://127.0.0.1:56195/?pyptr_token=...   (v003, running in background)
checks: parse ok | launch ok | http ok | session ok
screenshot: .pyptr/artifacts/counts/run/screenshot-v003.png
```

<figure markdown="span">
  ![Diagram: two versions of an app file, each served in turn from the Python session](../assets/figures/app-versions.svg#only-light)
  ![Diagram: two versions of an app file, each served in turn from the Python session](../assets/figures/app-versions.svg#dark)
  <figcaption markdown="span">Each `peter.app()` call keeps `app.py` as a new version and serves it on 127.0.0.1 from the same Python process, on the objects themselves. The second call replaces the running app; v001 stays on disk.</figcaption>
</figure>

The four checks tell the agent whether its app works: the file parses, the app starts, the page answers, and a browser
session shows no errors. The last one and the screenshot need Playwright (`pip install playwright`), which uses the
Chrome or Edge you have, or its own browser after `playwright install chromium`. Without it that check is skipped. An
error in the app stands in `errors`, and the agent reads it and repairs the file.

Two other forms need no `app.py`. A file `page.html` in the same folder is served as it is, for a report. An app object,
`peter.app("counts", app)`, can be a Shiny app or any other ASGI application; it is served without a version,
because there is no file to keep.

## Inspect, reopen and stop apps

`pyptr.artifacts()` lists the apps of the project, also those from earlier days, and with an id gives one of them.

```python
found = pyptr.artifacts("counts")
found.version, found.running, found.title
```

```text
(2, False, 'Counts by gene')
```

```python no-run
pyptr.artifacts("counts", open=True)     # serve it and show it in the browser
pyptr.artifacts("counts", version=1)     # serve an earlier version
pyptr.artifacts("counts", stop=True)     # stop it
```

A version keeps copies of the objects that the app uses, up to 200 MB. An app from last month therefore shows last
month's data in a new Python process, not whatever `counts` means today. An object that is too large, or in which
pyptr finds a key, is not kept, and the result says so. The folder is outside your code, so copy `app.py` to your
project when the app is to stay.

`pyptr.artifacts(open=True)` reopens only versions of apps that pyptr made on this computer and that are unchanged. An
app that came with a clone is refused until you run its `app.py` yourself with `peter.app()`.

## Limits

- **What a program does is not checked.** The permission rules see the command that agent code starts, not what the
  program then does. See [Security and privacy](security.md).
- **Undo does not reach databases, programs or the network.** A row that `peter.sql()` deleted in a database file is
  gone.
- **A program in the background ends with Python**, and so does an app. Neither survives a restart of the notebook
  kernel.
- **An app shares the process with your code.** It sees an object while you or an agent change it, and a computation in
  the app takes time from your Python session. A request that hangs cannot be killed, only left behind.
- **One Shiny app at a time.** Shiny keeps one reactive state for the whole process, so a second app is refused while
  one runs. The error says how to stop the first: `pyptr.artifacts("counts", stop=True)`.
- **An app is for you, on this computer.** It listens on 127.0.0.1 behind a token in the address. To publish one, deploy
  `app.py` with a hosting service and load the data in the file.
- **The browser check loads the page once.** It does not press buttons, so an error behind an input shows only when
  you use it.
- **Data of old versions is kept** until you delete the folder in `.pyptr/artifacts/`. The search for keys in it does
  not look into table columns.
- `os.chdir()`, `exit()` and starting a server in `app.py` are refused, because the app runs inside your process.
