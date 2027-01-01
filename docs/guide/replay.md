---
title: "Record, replay and export"
description: "Record agent calls and their executed Python, replay without model calls, export a script."
---

# Record, replay and export

pyptr records every session as a Jupyter notebook: your prompts, the Python code that ran, its output
and the answers. The recording is a program. Anyone with the data and the packages can run it again
and get the same objects, with no model, no key, no account and no server.

This is what makes a model-assisted analysis reproducible. A model asked twice may write different
code; the code that produced your result does not change once it is recorded. A reader can check each
step, change one, and run the rest.

<figure markdown="span">
![The prompt of a peter() call and the Python code the model returns become cells of the notebook analysis.ipynb; a later replay runs that code in a Python session with no model call.](../assets/figures/point-record.svg#only-light){ width="420" }
![The prompt of a peter() call and the Python code the model returns become cells of the notebook analysis.ipynb; a later replay runs that code in a Python session with no model call.](../assets/figures/point-record.svg#dark){ width="420" }
<figcaption>A call is recorded as notebook cells: its prompt and the Python code that ran. Replay runs the code again without a model.</figcaption>
</figure>

The examples on this page run offline. `pyptr.fake()` is a scripted model: its list holds the code and
the answers that a real model would write. With a [configured model](models.md), leave out `model=`.

## Program in natural language

Write one prompt for each step of the analysis. The agent's code runs in your namespace, so each step can
use the objects of the steps before it, and so can your own Python between them.

Six mice were weighed at the start of a feeding study and after eight weeks:

```python
import pandas as pd
import pyptr
from pyptr import peter

pd.DataFrame(
    {
        "diet": ["chow", "chow", "chow", "rich", "rich", "rich"],
        "start": [18.0, 18.4, 17.9, 18.2, 18.1, 18.5],
        "week8": [24.0, 24.8, 23.5, 30.2, 29.3, 31.3],
    }
).to_csv("growth.csv", index=False)


def runs(code):
    return {"name": "python", "args": {"code": code}}


script = [
    runs(
        "import pandas as pd\n\n"
        "growth = pd.read_csv('growth.csv')\n"
        "growth['gain'] = (growth.week8 - growth.start) / 8"
    ),
    "growth has six mice; gain is in grams per week.",
    runs(
        "means = growth.groupby('diet').gain.mean()\n"
        "effect = float(means['rich'] - means['chow'])\n"
        "means"
    ),
    "Mice on the rich diet gained 0.75 g a week more.",
]
model = pyptr.fake(script)

load = "Load growth.csv as growth and add gain, the weekly gain in grams."
compare = "Compare the mean gain of the diets; store the difference as effect."
session = peter(load, model=model) | compare
print(session.text)
round(effect, 2)
```

```text
Mice on the rich diet gained 0.75 g a week more.
0.75
```

`growth`, `means` and `effect` are ordinary objects in your namespace. The pipe `|` sends the next prompt
to the same session; `session("...", model=...)` does the same with options. Calls inside functions and
loops are recorded in the same way, each as a turn of its own session.

Ask for the data to be loaded in the first prompt, from a path relative to the project, when the
recording is to stand alone: an object that you made yourself is not in it.

## The session notebook

Nothing had to be switched on. The session above is already a notebook in the project's
`.pyptr/sessions/` folder, named by its time and id, and `session.notebook` is its path:

```python
import json


def show(path):
    for cell in json.loads(path.read_text())["cells"]:
        kind = cell["metadata"]["pyptr"]["kind"]
        source = "".join(cell["source"])
        source = source.rpartition(" UTC\n\n")[2]  # without the heading
        print(f"[{cell['cell_type']}: {kind}]\n{source}\n")


show(session.notebook)
```

```text
[markdown: prompt]
> Load growth.csv as growth and add gain, the weekly gain in grams.

[code: code]
import pandas as pd

growth = pd.read_csv('growth.csv')
growth['gain'] = (growth.week8 - growth.start) / 8

[markdown: answer]
growth has six mice; gain is in grams per week.

[markdown: prompt]
> Compare the mean gain of the diets; store the difference as effect.

[code: code]
means = growth.groupby('diet').gain.mean()
effect = float(means['rich'] - means['chow'])
means

[markdown: answer]
Mice on the rich diet gained 0.75 g a week more.
```

The file is written while the session runs, one cell at a time. Open it in Jupyter or VS Code and run
all its cells: the code is plain Python and does not need pyptr, unless the agent's code or your own called
`peter`. Jupyter hides folders whose name begins with a dot, so start it on the file itself, as in
`jupyter lab .pyptr/sessions/<name>.ipynb`, or record into a file of your own with
`pyptr.record("name.ipynb")`. Both editors look for a relative path such as `growth.csv` beside the
notebook: when the code reads one, first copy the notebook to the folder where Python ran.

| What happened | In the notebook |
|---|---|
| Code ran | A code cell with its output, tables and figures. Texts keep at most 200 lines (`record_outputs`). Plain HTML tables stay; scripts, SVG and other HTML of an output are left out, and its text stays. |
| Code failed | A code cell tagged `raises-exception`, so that running all cells goes on, as the session did. |
| Code was refused, stopped or not valid Python | Text. It never runs again; the statements that finished before a stop do. |
| Code ran or was refused in plan mode, or the agent marked it as a throwaway look and it changed no object, and it returned no value | Nothing. It is only in the `.jsonl` file of the session. |
| You steered the agent or queued a follow-up | Text, at the point where the agent read it. |
| A file tool wrote or edited a file | A note with its path from the project folder and, for an edit, the difference. A replay does not repeat it. |
| A sub-agent worked | One text cell with its prompt and answer. Its code is kept in the cell's metadata. |
| You undid a turn | Its cells become text marked "Undone" and no longer run. A redo brings them back. After a `pyptr.resume()`, a `session.rewind()` of only some calls of an earlier turn leaves their cells as they are: a replay runs those calls again. Your own `!` code stays a code cell, tagged `raises-exception`, because it may need what is gone. |
| You undid only the conversation | Its cells stay, because the code stays done. An undo by turns still finds them, as `session.rewind(0)` does. A `session.rewind()` of a single such call, also with `to=`, does not: a replay runs that call again. |
| You ran code with `!` in the chat | A code cell. |
| The conversation was compacted | The summary. The cells above it stay: a recording is never shortened. |

Known secrets are replaced before anything is written, HTML in a model's text is shown and not run,
images that a model links from the network become plain links, and an output of code is recorded without
scripts, SVG or HTML that could run or fetch something. The conversation itself is kept beside the
notebook as a `.jsonl` file, which `pyptr.resume()` reads.

A recording names your model, the times, the calling script and the prompts of sub-agents, and it holds whatever the
code printed, and the text of errors, which can name folders of this computer. Read it before you share it, and share
the `.ipynb`, not the `.jsonl` of a session, which holds the full path of your folder and facts about your computer.

`pyptr.sessions()` lists the sessions with the start of their first prompt. The name that `peter(..., name="growth")`
gives a session is in `repr(session)` and, while it runs in the background, in `pyptr.jobs()`, not in that list.
`pyptr.recordings()` lists the notebooks of the project, newest first. The agent can search them too:
it knows where its own notebook is, so it finds details that a [compaction](tokens.md) left out.

The folder is ignored by Git, unless the project's own `.pyptr/.gitignore` says otherwise. In your home
folder, which is never a project, sessions are kept in a temporary folder that is removed when Python
ends. Record to a file of your choice, as in the next section, to keep an analysis with your project. To
record nothing, use `peter(..., record=False)` for one new session or `pyptr.config(record=False)`.

## Record to a chosen file

`pyptr.record("growth.ipynb")` also records every following session in that file, until
`pyptr.record(False)`. Put it at the top of a script:

```python
pyptr.record("growth.ipynb")
first = pyptr.fake(script)
session = peter(load, model=first) | compare
len(first.requests)
```

```text
4
```

The file must be new or an earlier pyptr recording. pyptr does not write into the script you run or the
notebook you have open: your document stays as you wrote it, and the agent's code is in the file beside
it.

The chosen file also answers calls. When the script runs again, each call finds its recorded turn, runs
that code on your objects and returns the recorded answer. Here a second `record()` stands for the
second run of the script:

```python
pyptr.record("growth.ipynb")
again = pyptr.fake(script)
del growth, means, effect
session = peter(load, model=again) | compare
print(len(again.requests), "model requests;", session.text)
round(effect, 2)
```

```text
0 model requests; Mice on the rich diet gained 0.75 g a week more.
0.75
```

So you can rerun a script while you work on its last step, and only the new step asks a model.

### What makes a recorded answer match

A call is answered from the recording when three things are the same:

- **The prompt.** Spaces at the ends of lines do not count. The finished text of an f-string counts, so
  a changed value in it is a changed prompt.
- **How often the same prompt came before** in this run of the script or notebook cell. A loop that asks
  the same thing three times gets its three turns, in order.
- **The instructions of the call:** its [harness](harnesses.md), its `system=` text and the sub-agents
  of a team with theirs. A new version of a harness is asked again.

A changed prompt asks the model again. The new turn takes the place of the old one in the file, whose
code becomes text marked "Replaced by a later run". The turns after it still replay, even when they
used what it made: pass `replay="live"` to a call that has to be asked again too. In a `.py` recording, a last
answer that is shorter than it was written counts as cut off, and the call asks the model again.

The model and the data are not compared, and of the mode only whether it is `plan`: a recorded plan does not answer a
call that should do the work, nor the reverse. With changed data the recorded code runs on the new
values, and the answer is still the text about the old ones. Read results from objects, not from
`session.text`, when the data may change.

### Replay modes

| Mode | What a call does |
|---|---|
| `"auto"` | Uses the turn in the file of `pyptr.record()`; asks the model when there is none. The default. |
| `"replay"` | Never asks a model. A call without a recorded turn raises `ReplayError`. |
| `"live"` or `"off"` | Asks the model, and records the new turn in place of the old one. |

For [typed decisions](system-one.md) only `"live"` asks again; with `"off"` their cached answers are still used.

Set the mode for one call with `replay=`, for a Python session with `pyptr.config(replay=...)`, or for a
run from the shell:

```bash
PYPTR_REPLAY=replay python analysis.py
```

This proves that the script needs no model. In this mode a script that never called `pyptr.record()` is
answered too, from the sessions it recorded in this project. Without a chosen file, `"auto"` always asks:
the same words typed twice at a prompt are two requests.

## Inspect and replay

`pyptr.turns()` lists the prompts of a recording without running anything. Each row has the prompt, its
status (`recorded`, `undone` or `unfinished`), time, model, mode, harness and cost:

```python
pyptr.record(False)
for row in pyptr.turns("growth.ipynb"):
    print(row["status"], "|", row["prompt"])
```

```text
recorded | Load growth.csv as growth and add gain, the weekly gain in grams.
recorded | Compare the mean gain of the diets; store the difference as effect.
```

`pyptr.replay()` runs the recorded code in order, in your namespace or in the one you give:

```python
fresh = {}
result = pyptr.replay("growth.ipynb", ns=fresh)
print(result)
fresh["effect"] == effect
```

```text
growth.ipynb: 2 replayed
Objects: growth, means, effect
True
```

`result.objects` holds what the code made and `result.rows` what was done with each prompt: `replayed`,
`skipped` because it was undone or was done by a team, or `ran` with a model. A replay stops with a `ReplayError` when code
fails that did not fail in the recording, usually because an input is missing.

- **Your own cells.** Cells that you add to a recording run with the rest, in their place. Edit a
  recorded cell, and the edited code is what runs.
- **Scripts and notebooks with `peter()` calls.** `pyptr.replay("analysis.py")` runs the whole file and
  answers its calls from recordings.
- **Another model.** `pyptr.replay("growth.ipynb", live=True, model="opus")` sends each recorded prompt
  again and runs the new code. Compare its objects with the recorded ones to see how much a result
  depends on the model. Without `model=` each prompt goes to the model it was recorded with. The mode is
  never less strict than your usual one, since the file may be somebody else's.

### Come back after a restart

When Python ends, its objects are gone. The conversation and the code are in `.pyptr/sessions/`, so three calls bring
an analysis back the next day:

```python no-run
import pyptr

pyptr.sessions()  # the sessions of this project, the newest first
session = pyptr.resume()  # the newest; or an id from the list
pyptr.replay(session.notebook)  # make its objects again
session("Now add the confidence interval.")
```

The list prints as a table that shortens long values and leaves out `file` and `created`. Each row is a dictionary with
all of them in full: `pyptr.sessions()[0]["file"]`.

`pyptr.resume()` restores what the model remembers, not the objects: `session.objects` is empty until the code has run
again. Load the data that you made yourself before the replay. Peter is told which objects are there now, and the next
turn goes into the same notebook. In the chat, `/sessions` lists them and `/resume` goes on with one.

### Give an analysis to a reader

A reader needs the recording, the input files and the package versions. To make that enough:

1. Load every input in a recorded prompt or in a cell that you add at the top, with relative paths.
2. Ask for a seed wherever random numbers are drawn. The code runs again, so unseeded draws differ.
3. Replay it once in an empty namespace, as above, and compare the objects.
4. Read it before you share it. Outputs hold values from your data, and a traceback may hold full paths.
5. Commit it with the lock file or `requirements.txt` of the project.

The reader runs all cells in Jupyter, or calls `pyptr.replay()`. If you also share the script that made
the calls, `PYPTR_REPLAY=replay python analysis.py` runs it from the recording.

## Notebooks, percent scripts and Quarto

The ending of the file chooses the format. All three can be replayed, exported and continued.

| File | What it is | Failed code | Code that must not run again |
|---|---|---|---|
| `.ipynb` | A Jupyter notebook with outputs and figures | Tagged `raises-exception` | Text |
| `.py` | A script with `# %%` cells, for VS Code, Spyder or plain `python` | Inside `contextlib.suppress()` | Commented with `#~` |
| `.qmd` | A Quarto document; `quarto render` runs its code and makes the outputs | `#| error: true` | A plain code block |

A `.py` recording is the easiest to review in a pull request. Outputs follow the code as `#>` comments,
at most 12 lines each, and each cell's first line holds what pyptr needs to find it again:

```text
# %% [markdown] pyptr={"kind": "prompt", "prompt": "Compare the mean ...", "turn": 2, ...}
# ## 2 · 2026-12-29 10:19 UTC
#
# > Compare the mean gain of the diets; store the difference as effect.

# %% pyptr={"id": "75a3630e", "kind": "code", "session": "s910e44df84", "turn": 2}
means = growth.groupby('diet').gain.mean()
effect = float(means['rich'] - means['chow'])
means
#> diet
#> chow    0.7500
#> rich    1.5000
```

A Quarto recording is a document that you can render. After `pyptr.record("growth.qmd")` and your prompts, each prompt is
a quotation, the code is a cell and the answer is text:

```bash
quarto render growth.qmd
```

Quarto runs the code again, so the data files must be there. The file has to be new, because pyptr does not write into a
document of yours. Keep the text of a report in a document of its own, and copy the cells that it needs.

In Jupyter, call `peter()` in the cells of your own notebook and record to another file. The calls of a
cell are found again when you edit the cell around them, so rerunning the notebook, also with
`jupyter nbconvert --execute`, asks no model for what is recorded. Nobody can answer a question in such
an unattended run. Replaying recorded code asks nothing; when a prompt is new, an action that needs approval
is refused, which in the default `auto` mode means only critical ones.

## Improvement loops: `until`

Some work is done when a number is good enough. `until=` repeats a prompt, as turns of one session,
until a condition holds:

```python
import numpy as np

dose = np.array([0.1, 0.3, 1, 3, 10, 30])
response = np.array([2, 5, 19, 52, 83, 95])

fit = (
    "saturation = {top} * dose / (dose + {half})\n"
    "r2 = float(np.corrcoef(saturation, response)[0, 1] ** 2)"
)
curve = pyptr.fake(
    [
        runs("import numpy as np\n" + fit.format(top=100, half=0.5)),
        "A half-saturating dose of 0.5 is too low.",
        runs(fit.format(top=100, half=2.7)),
        "A half-saturating dose of 2.7 fits.",
    ]
)
session = peter(
    "Fit a saturation curve of response on dose; store the squared correlation as r2.",
    dose,
    response,
    model=curve,
    until="r2 > 0.99",
    budget={"runs": 4},
)
print(session.turns, "rounds;", session.text, r2 > 0.99)
```

```text
2 rounds; A half-saturating dose of 2.7 fits. True
```

| `until=` | Who decides |
|---|---|
| A comparison such as `"r2 > 0.99"`, or several with `and`, `or` and `not` | Python, from the names in your namespace. When it holds already, no model is asked. |
| A function of the session, such as `lambda s: s.value is not None` | Your code. |
| Any other sentence | A judge, as for `/goal`: one request to the session's model. Its reason opens the next round, and a verdict of impossible ends the loop. |

Use a comparison or a function wherever you can: code does not talk itself into a result. The loop stops
when the condition holds or after five rounds; `budget={"runs": n}` sets another number, and the other
limits of `budget` count for the whole loop. Check `r2`, not only that the call returned: a loop that
runs out of rounds returns its session too. After a loop, `session.reason` says how it ended, for example
`the condition is met after 2 rounds.`

A target invites overfitting. Score on data that the agent is told not to touch, and look at the final
code, not only at the number.

### Improve a script in scored rounds

`pyptr.improve()` applies the same idea to a document. Each round the agent edits the file, and pyptr
runs it from start to end. With a comparison in `until=` its left side is the score, to be raised for
`>` and lowered for `<`: a round that fails or does not improve it is undone, and the best version is
written back. The document itself must compute the value: a version that no longer gives the name a value is
undone. Several comparisons have no score: every version that runs is kept.

```python
from pathlib import Path

Path("calibration.py").write_text(
    """import numpy as np

dose = np.array([0.1, 0.3, 1, 3, 10, 30])
response = np.array([2, 5, 19, 52, 83, 95])
x = dose
degree = 1
fitted = np.polyval(np.polyfit(x, response, degree), x)
r2 = float(1 - (response - fitted).var() / response.var())
"""
)


def edits(old, new):
    change = {"oldText": old, "newText": new}
    return {"name": "edit", "args": {"path": "calibration.py", "edits": [change]}}


editor = pyptr.fake(
    [
        edits("degree = 1", "degree = 0"),
        "I tried a constant.",
        edits("x = dose", "x = np.log(dose)"),
        "The response is closer to linear in the logarithm of the dose.",
        edits("degree = 1", "degree = 3"),
        "A cubic follows the flat ends.",
    ]
)
session = pyptr.improve(
    "calibration.py",
    "Raise the R squared of the calibration curve. Keep the data.",
    until="r2 >= 0.99",
    model=editor,
)
print(session.turns, "rounds; r2 =", round(r2, 3))
print(Path("calibration.py").read_text().split("\n")[4:6])
```

```text
3 rounds; r2 = 0.996
['x = np.log(dose)', 'degree = 3']
```

While it runs, the terminal shows one line for each round:

```text
improve(calibration.py): Round 1 of 5: r2 = 0; undone.
improve(calibration.py): Round 2 of 5: r2 = 0.9483; kept.
improve(calibration.py): Round 3 of 5: r2 = 0.9963; kept.
improve(calibration.py): the condition holds; r2 = 0.9963.
```

Six points and four coefficients show the mechanics, not a good calibration: with real data, compute the
score on a validation set. The loop also stops after two undone rounds in a row, or when a round leaves
the file unchanged. pyptr remembers how a loop ended. Running the call again on the unchanged file runs the
file and asks no model, unless a comparison that held no longer does, as with new data; `replay="live"` goes
on in any case.

The document can be a `.py`, `.ipynb` or `.qmd` file, but not the one that makes the call. Statements
that use `peter` or `pyptr` are left out when it runs. So is the exit at the end of a script:
`sys.exit(main())` runs as `main()`. Its code passes the same permission check as
other agent code, and only the document is written back: another file that a round changed stays changed.
A notebook that is kept loses the outputs from the first changed cell on, since they are those of the old
code. Run it again to see the new ones.

## Goals and loops in words: `/goal` and `/loop`

When a target is easier to say than to compute, start the prompt with `/goal`:

```python no-run
peter("/goal describe every column of growth and state its unit", growth)
peter("/loop 3x tidy the figures: readable labels, one palette, no overplotting")
```

After each round of a goal, a judge reads the answer and the tool results and says whether the goal is
met, not met or impossible. The judge is one request to the session's model, without tools and outside
the conversation. Its reason opens the next round, and each verdict is a cell of the recording, so a
replay asks no judge. `/loop` has no judge: it repeats the prompt until a round calls no tool, which is
how the agent says that nothing is left to do. A goal also ends after such a round, met or not, since the
agent may need an answer from you.

Both run at most five rounds. `budget={"runs": n}` changes that, and so does a number after `/loop`, as
in `3x`. In the chat you can type them at the prompt and steer or stop a round.

The command must stand in the call itself, as a string or an f-string. In a prompt that arrives through a
variable it is ordinary text, and pyptr warns, so text from your data never starts a loop.

The judge sees only what is said or printed. A verdict of a model is not a proof; prefer `until=` with a
comparison when there is a number to compare.

## Harness and coaching calls

A call of a [harness](harnesses.md) is recorded like a call of `peter()`, with the harness's id. When its
rules, coaching or fixed arguments change, the id changes and the call is asked again.

`pyptr.coach()` is recorded too, as one turn whose answer is the new coaching and how it was scored. On
replay you get the same harness back, with no model and no trial run, so a script that coaches a harness
and then uses it replays as a whole. The recorded turn is found by the prompt and the starting harness:
after you change `check=`, the data or the number of rounds, pass `replay="live"` to coach again.

## Export a script

`pyptr.export()` writes what ran, and was not undone, as a plain script with the prompts as comments:

```python
print(pyptr.export("growth.ipynb", "growth_steps.py").read_text())
```

```text
# The Python code of growth.ipynb, written by pyptr.

# Load growth.csv as growth and add gain, the weekly gain in grams.

import pandas as pd

growth = pd.read_csv('growth.csv')
growth['gain'] = (growth.week8 - growth.start) / 8

# Compare the mean gain of the diets; store the difference as effect.

means = growth.groupby('diet').gain.mean()
effect = float(means['rich'] - means['chow'])
means
```

The source can also be a session. An existing file is never overwritten. Code that is not plain Python,
such as a `%` magic or a top-level `await`, is an error that names the turn.

`format="peter"` turns the recording around: the prompts become `peter()` calls and the old code becomes
comments. Use it to make a script from a chat, then record it, and it can be replayed:

```python
print(pyptr.export("growth.ipynb", "growth_prompts.py", format="peter").read_text())
```

```text
# The prompts of growth.ipynb, written by pyptr.

from pyptr import peter

session1 = peter(
    'Load growth.csv as growth and add gain, the weekly gain in grams.',
    model='fake/scripted',
    mode='auto',
)

# import pandas as pd
#
# growth = pd.read_csv('growth.csv')
# growth['gain'] = (growth.week8 - growth.start) / 8

session1 = session1(
    'Compare the mean gain of the diets; store the difference as effect.',
)

# means = growth.groupby('diet').gain.mean()
# effect = float(means['rich'] - means['chow'])
# means
```

In the chat, `/doc growth.ipynb` records to a file and `/export` writes the script. A summary in
words is another task. Ask for it in the same session, in a mode that changes nothing:

```python no-run
session("Summarize for a reader: question, data, steps, result, open points.", mode="plan")
print(session.text)
```

It is model text, so check it against the notebook. The mode stays for the next turns; give `mode="auto"` to work on.

## Limits

- **A replay repeats side effects.** It writes files, starts programs and calls the network as the
  recorded code did, without a permission check. Read a recording from somebody else before you run it,
  as you would read their script.
- **The agent can change a recording.** In `auto` the agent may change any file of the project, your scripts and
  recordings included. A replay or a later run executes what is in them without the permission check, so look at the
  diff first.
- **`peter.stream()` and `run=False`** are never answered from a recording. With `replay="replay"` they raise
  `ReplayError`; otherwise they ask the model.
- **`peter()` in your own `!` code.** `pyptr.replay()` of the recording stops at that cell with a `ReplayError`: the call
  was recorded as a session of its own. Delete the cell to replay the rest.
- **`rewind(-1)` after a replayed turn** takes the turn out of the conversation. The objects and files that its code
  made or changed stay, and the report says so.
- **Not in a recording:** objects you made yourself, files written with the file tools, package
  versions, environment variables and external data. A replay checks none of them.
- **Same code is not same bits.** Unseeded random numbers, clocks, thread scheduling and new package
  versions can change a result.
- **Calls that you delete from a script stay in the file.** So do later rounds of a loop that now needs
  fewer. `pyptr.replay()` and `pyptr.export()` of that file still include them; record to a new file for
  a clean copy.
- **A changed prompt in an interrupted run.** If a run asks a new prompt and stops before it reaches the
  next old one, that old turn may be asked again.
- **Notebook front ends without cell ids.** There a changed prompt adds a turn, and the old code stays
  runnable.
- **`replay(live=True)` of a recording** refuses one that holds calls of a harness or a team. Run the
  script that made the calls instead.
- **A team in a recording** is skipped by `pyptr.replay()` of the recording, with a warning: the code of its
  members runs only from the script or notebook that made the call.
- **Exports of loops, teams and harness calls** with `format="peter"` are plain prompts.
- **System 1 answers** come from the cache in `.pyptr/cache/`, not from the recording. The recording does
  not show that a decision model was asked. A reader without that cache needs a model for them; keep the
  answers in an object or a file if they matter.

See [`record`, `replay`, `turns` and `export`](../reference/recording.md) for every argument, and
[Sessions](../reference/sessions.md) for stored sessions.
