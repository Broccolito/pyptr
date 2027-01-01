---
title: "Getting started"
description: "Install pyptr, run a first agent call offline, then connect Claude, OpenAI, Gemini or Ollama."
---

# Getting started

pyptr is a coding agent, like Claude Code or Codex, that lives inside your Python session. You give
`peter()` a task in words and the objects it is about. The agent writes Python and runs it there,
on those objects, and what it makes is yours to inspect, reuse or change.

A table of several gigabytes is therefore loaded once and stays where it is. Your code and the agent's
use the same table, while the model receives descriptions, previews and the output of the code, all
limited in size. These can include values from your data; [Security and
privacy](security.md#data-sent-to-providers) says what is sent.

This page takes one small analysis, the standard curve of a protein assay, from the installation to a
notebook that anyone can run again. It works without a key: a scripted model stands in for a real one.

## Install

pyptr needs Python 3.12 or later.

--8<-- "README.md:status"

The released version installs from PyPI:

```bash
pip install pyptr
```

The [home page](../index.md#installation) lists the optional extras. The examples use pandas and NumPy, which pyptr
does not install: `pip install pandas` brings both.

`pip uninstall pyptr` removes the program. Your keys and settings stay in `~/.pyptr`, and the recordings and settings of
a project in its `.pyptr/`; delete those folders to remove them. A key that you stored with `scope="keyring"` is in the
credential store of your system: remove it with `pyptr.logout("<provider>")` before you uninstall.

## Connecting a real model

To follow this page offline, skip to [the first call](#a-first-call). To use a real model, run the setup
once:

```python no-run
import pyptr

pyptr.setup()
```

It shows a list of providers and asks only for what is missing: your consent, because prompts and
descriptions of your data leave the computer, and the key, which stays hidden while you type. Here the
answer was 1, for Anthropic:

```text
Name or number (blank cancels): 1
Prompts and session context will go to Anthropic. Allow this from now on? [y/N] y
Anthropic API key (or the path of a file that holds it):
Anthropic is ready. The key is in auth.json on this computer.
Default chat model: anthropic/claude-sonnet-5-6
```

The provider checks the key before it is saved, which costs nothing. If the provider cannot be reached, the key is
saved unchecked and pyptr says so. The default model is saved too, so
later Python sessions need no setup. There are three kinds of route:

| Route | Setup |
|---|---|
| An API key | `pyptr.setup("openai")`, or another provider of the list |
| Your Claude Code or Codex login | Sign in to that program in a terminal, then `pyptr.setup("claude-code")` or `pyptr.setup("codex")` |
| A model on this computer | Start Ollama, `ollama pull` a chat model that supports tool calls, then `pyptr.setup("ollama/qwen3:1.7b")` |

Without a default model, pyptr takes the first route it finds: a key for Anthropic, OpenAI or Google,
then an installed Claude Code, then Codex. It still asks for your consent first.

[Models](models.md) covers every route, and setup from a shell script, where nobody can answer.

## A first call

A plate reader measured the absorbance of five known concentrations. The task is to fit the standard
curve:

```python no-run
task = "Fit absorbance on conc in assay. Keep the slope and intercept."
session = peter(task, assay)
```

### Try it offline

`pyptr.fake()` is a scripted model. Its list holds the code and the answers a real model would write, in
order; it does not read the prompt. Everything else is real: the code runs in your Python session, passes the
permission check and is recorded.

```python
import pandas as pd
import pyptr
from pyptr import peter

assay = pd.DataFrame({
    "conc": [0, 2, 4, 6, 8],  # mg/L
    "absorbance": [0.02, 0.21, 0.39, 0.61, 0.80],
})


def runs(code):
    """A reply in which the model runs this code."""
    return {"name": "python", "args": {"code": code}}


fit_code = """
import numpy as np
slope, intercept = np.polyfit(assay.conc, assay.absorbance, 1)
peter.ret(round(float(slope), 3))
"""
model = pyptr.fake([
    runs(fit_code),
    "Absorbance rises by 0.098 per mg/L.",
    runs("unknown['conc'] = ((unknown.absorbance - intercept) / slope).round(2)"),
    "The concentrations are in the new column conc of unknown.",
    "Linear.",
])

task = "Fit absorbance on conc in assay. Keep the slope and intercept."
session = peter(task, assay, model=model)
session.text
```

```text
'Absorbance rises by 0.098 per mg/L.'
```

In a terminal you see the work while it goes on: the code the agent runs, the names it adds, the answer,
and what the call used.

```text
  ▎ python  import numpy as np  (+2 more lines) · + slope, intercept · 0.0 s

  Absorbance rises by 0.098 per mg/L.

  done · fake/scripted · 2 requests · 2.6k tokens · 99% context left
```

The objects the agent made are now in your Python session, like any you made yourself:

```python
print(round(slope, 3), round(intercept, 3))
```

```text
0.098 0.014
```

`peter()` returns a `Session`, the conversation so far. It is not only a text, because the next step
needs the objects as well:

| Attribute | What it holds |
|---|---|
| `session.text` | the last answer |
| `session.value` | the object the agent chose to return with `peter.ret()`, here `0.098` |
| `session.objects` | the objects its code made or changed, by name |
| `session.status` | `done`, or why the run stopped |
| `session.cost`, `pyptr.usage(session)` | the cost in US dollars, and the requests and tokens |
| `session.notebook` | the path of the [recording](#record-and-replay) |

```python
print(session.value, session.status, list(session.objects))
```

```text
0.098 done ['intercept', 'slope']
```

### The words for this

What you just made is one **call**. It added one **turn**, a prompt and all that follows until its answer, to a
**session**, the conversation that `peter()` returns. The work inside the turn is a **run**. It took two **model
requests**: the first reply was a **tool call**, which asked pyptr to run a piece of **agent code**, and the second
was the answer. Limits that are named `turns`, such as `max_turns=10` and `budget={"turns": 5}`, count model
requests.

Your running Python process with its objects is the *Python session*, to tell the two apart. Its names are the
**namespace**, which agent code shares. How much the agent may do without asking you is the **mode**. The
[glossary](../reference/glossary.md) has these and the other words of this documentation.

## Follow-up turns

Pipe the next prompt into the session. It goes on with the same conversation, the same model and the
same objects, so nothing is fitted or loaded twice. Two samples of unknown concentration come from your
own code; the agent sees the new table and uses the curve it made before:

```python
unknown = pd.DataFrame({"sample": ["A", "B"], "absorbance": [0.30, 0.55]})

session = session | "What are the concentrations of the samples in unknown?"
unknown
```

```text
  sample  absorbance  conc
0      A        0.30  2.92
1      B        0.55  5.47
```

`session("...")` does the same as the pipe and takes options. A new `model=` or `mode=` stays in force for
the turns after it.

The agent added the column to `unknown` itself, not to a copy. `session.rewind(-1)` would take that turn
back: pyptr keeps what it needs to undo the last turns, and names what it could not restore.

To try something without changing the conversation, fork it. The fork starts with the same history and
reads the same names, and what it assigns stays with it:

```python
branch = session.fork()
branch = branch | "Is the curve linear? Answer in one word."
print(branch.text, session.turns, branch.turns)
```

```text
Linear. 2 3
```

[Teams and background work](teams.md#pipes-and-forks) says what a fork shares and what it keeps.

## A first decision

Some questions need one answer per input rather than a conversation. A decision model gives a yes or no,
a label or a score, each with its probability, and `if` and `for` can use it. pyptr calls these models
System 1 and the agent System 2.

Here the question is which plate notes report a problem, so that those plates can be left out. A scripted
function answers in place of the model:

```python
notes = [
    "Air bubble in well B3, reading unstable.",
    "Plate read at 595 nm, no remarks.",
]


def scripted(state, question):
    return 0.96 if "bubble" in str(state) else 0.04


judge = pyptr.fake(scripted, kind="decision")
problem = peter("Does this note report a problem with the plate?", notes, model=judge)
print([note for note, yes in zip(notes, problem) if yes])
print(problem.prob)
```

```text
['Air bubble in well B3, reading unstable.']
[0.96, 0.04]
```

`problem.prob` is the model's probability of yes for each note, not the chance that the answer is right.
With a real decision model, run `pyptr.setup("jev")` once and write `model="jev"`.
[Typed decisions](system-one.md) covers labels, scores, uncertain answers and models that run on your own
computer.

## Stopping instead of guessing

The default mode is `auto`: code runs without asking, except for [critical
actions](configuration.md#modes), such as deleting the project or reading a secret. In `manual` mode the agent asks before any code that does more
than read and assign new names. In a terminal the question looks like this; `n` followed by a few words
tells the agent what to do instead:

```text
  ▎ python  assay['g_per_l'] = assay.conc / 1000
    changes assay['g_per_l']
    manual mode asks before code that is not known to be read-only · mutating
  ? Allow python?
    y yes · n no, or n and what to do instead
```

In a job on a cluster nobody can answer. Then nothing is assumed: the action is refused, the agent is
told why, and it goes on without it or reports what it needs. `quiet=True` gives the same situation in
an interactive session:

```python
task = "Add the concentration in g/L to assay."
script = [
    runs("assay['g_per_l'] = assay.conc / 1000"),
    "I could not add the column: changing assay needs your approval.",
]
report = peter(task, assay, model=pyptr.fake(script), mode="manual", quiet=True)
print(report.text)
print(list(assay.columns))
```

```text
I could not add the column: changing assay needs your approval.
['conc', 'absorbance']
```

To have such a run end with an error instead, set `noninteractive_ask` to `"stop"`. The error carries
the session:

```python
pyptr.config(noninteractive_ask="stop")
try:
    peter(task, assay, model=pyptr.fake(script), mode="manual", quiet=True)
except pyptr.PermissionDenied as error:
    print(error.session.status)
finally:
    pyptr.config(noninteractive_ask=None)  # back to the default
```

```text
blocked
```

`plan` mode only reads and proposes. [Configuration](configuration.md#modes) compares the five modes and shows how
to choose one for good, and [Security and privacy](security.md) has the whole policy. Instructions, skills and
plugins that come with a project are used only after you [trust it](configuration.md#trust-a-project).

## Record and replay

A model that is asked twice may write different code. For a result that others can check, what counts is
the code that ran. pyptr therefore records every session as a Jupyter notebook, without being asked, in
`.pyptr/sessions/` of your project: each prompt, the code with its output, and the answer.
`session.notebook` is its path, and `pyptr.recordings()` lists all of them. Jupyter hides folders whose name
begins with a dot: start it on the file itself, or record into a file of your own.

To keep a recording beside your analysis, name the file before you start:

```python
pyptr.record("curve.ipynb")

task = "Fit absorbance on conc in assay. Keep the slope and intercept."
again = pyptr.fake([runs(fit_code), "Absorbance rises by 0.098 per mg/L."])
peter(task, assay, model=again)

pyptr.record(False)  # stop writing to this file
```

`curve.ipynb` is an ordinary notebook. Open it in Jupyter, review it, put it under version control or
send it to a colleague.

`pyptr.replay()` runs the recorded code again, in order, in your Python session:

```python
del slope, intercept

print(pyptr.replay("curve.ipynb"))
print(round(slope, 3))
```

```text
curve.ipynb: 1 replayed
Objects: slope, intercept
0.098
```

No model is asked, so a replay needs no key, no account and no network. It does need what the code used:
the packages, the files, and the objects you made yourself. In a new Python session, make `assay` first
and then replay:

```python no-run
import pandas as pd
import pyptr

assay = pd.read_csv("assay.csv")
pyptr.replay("curve.ipynb")
```

[Record, replay and export](replay.md) continues from here: scripts whose `peter()` calls are answered
from the recording, asking the model again with `live=True`, and `pyptr.export()`, which writes a plain
Python script.

## In the chat

Without a prompt, `peter()` opens a chat in the terminal, on the objects of your Python session. Calling a
session opens the chat on that conversation, and `/exit` returns to Python with that session:

```python no-run
session = peter()  # a new conversation
session = session()  # or go on with this one
```

```text
  pyptr 0.1.0 · fake/scripted · .pyptr/ found
  objects: assay, fit_code, model, task, session, unknown (+ 9 more)
  /help lists commands · tab completes after / @ $ · ctrl-c twice leaves

peter> !slope

    np.float64(0.098)

peter> Is the curve linear?
```

A line that starts with `!` is Python you run yourself, and `@assay` attaches an object to a prompt. While
the agent works you can go on typing: Enter sends the text to it before its next step, and Ctrl-C stops
the run. From a shell, `pyptr` opens the same chat with an empty namespace. [Console](console.md) covers
the commands and keys.

## In a notebook

The same calls work in a Jupyter cell. Approvals and the questions of `pyptr.setup()` appear in the input
box under the cell. The output shows each piece of code as a line you can unfold, then the answer as
formatted text, then the line with requests and tokens. Later cells use `slope` as they would any object.

The magics save the quotes: the prompt is the rest of the line, or the whole cell, and each one goes on
with the conversation of the notebook.

```ipython
%load_ext pyptr
%peter Fit absorbance on conc in assay. Keep the slope and intercept.
```

Recording and replay work as in the terminal, `pyptr.replay(pyptr.last().notebook)` included. See
[Jupyter](jupyter.md).

## Limits

- A model can write wrong code that runs without an error. Read the code and check the result; the
  recorded notebook makes that possible, not unnecessary.
- The scripted answers on this page show the interface. They say nothing about how well a model does
  the task.
- The permission check guards against accidents. It is not a sandbox, and agent code runs with your
  rights.
- A recording holds what the agent ran, not what you typed between the calls, and a replay repeats the side
  effects of the code, such as writing files, without asking.
- `pyptr.resume()` brings back the conversation of an earlier Python session, not its objects. [Replay
  the notebook](replay.md#come-back-after-a-restart) to get those.
- In your home folder, sessions are kept in a temporary folder that is removed when Python ends. Start
  Python in the folder of your project, or name a file with `pyptr.record()`.
- pyptr's tests run on Linux with Python 3.12 to 3.15 and on macOS with Python 3.13. Windows has not been tested.
  Free-threaded builds of Python are not supported: a stopped call can block later imports.

## Where to go next

- [Execution model](execution.md): where objects live, what the model sees, what can be undone.
- [Models](models.md): connect a route, name models, use sessions in functions and scripts.
- [Configuration](configuration.md): settings, modes and trust.
- [Console](console.md) and [Jupyter](jupyter.md): the two places to work with the agent.
- [Typed decisions](system-one.md): yes or no, labels and scores inside `if`, `for` and pandas.
- [Tools and apps](tools-and-apps.md): your own functions as tools, and apps on live objects.
- [Record, replay and export](replay.md): analyses that others can run again.
- [Harnesses and coaching](harnesses.md): your own peter, improved on your own task.
- [Token efficiency](tokens.md) and [Security and privacy](security.md): keep requests small, and see what each
  provider receives.
