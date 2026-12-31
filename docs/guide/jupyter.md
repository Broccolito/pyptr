---
title: "Jupyter"
description: "Peter in notebooks: magics, streaming, approvals, rich results."
---

# Jupyter

In a notebook the agent works in the kernel, on the variables of your cells. A table that you loaded in cell 2 is
there for the agent in cell 5, and what it makes there is there for you in cell 6. Nothing is exported in between, and
the notebook stays an ordinary one: cells of yours, cells that ask Peter, and the results of both.

pyptr uses only what every IPython kernel has: the output of the cell, its input box and the stop button. So there is no
extension to install in JupyterLab, VS Code or Positron, and the same cells are meant to work in all of them.
[Limits](#limits) says where they have been tried.

--8<-- "README.md:status"

The released version installs from PyPI:

```bash
pip install "pyptr[jupyter]"
```

The extra adds `ipykernel`. A kernel that already runs notebooks needs only pyptr without the extra. `pyptr.setup()` in a
cell [connects a model](models.md); its questions appear under the cell, and a key stays hidden while you type it.

## Load the magics

`peter("...")` works in any cell. Two magics save the quotes, and keep one conversation through the notebook:

```ipython
%load_ext pyptr
```

- `%peter` takes the rest of the line as the prompt.
- `%%peter` takes the whole cell, and its first line holds options.

To load them in every notebook, add `pyptr` to `c.InteractiveShellApp.extensions` in your IPython configuration.

## Ask with `%peter` and `%%peter`

A cell magic suits a prompt that is text and not code: several lines, quotes, braces. This example works without a key,
with a scripted model in the place of a real one. The data are six doses of a compound and the percentage of cells that
survived:

```python
import numpy as np
import pandas as pd
import pyptr

cells = pd.DataFrame({
    "dose": [0.1, 0.3, 1, 3, 10, 30],
    "viability": [98, 95, 84, 62, 33, 14],
})

fit = """
x = np.log10(cells.dose)
slope, intercept = np.polyfit(x, cells.viability, 1)
ic50 = 10 ** ((50 - intercept) / slope)
print(f"IC50 {ic50:.2f}")
"""
logit = "cells['logit'] = np.log(cells.viability / (100 - cells.viability))"
model = pyptr.fake([
    {"name": "python", "args": {"code": fit}},
    "Viability falls by **36 points** per tenfold dose. The IC50 is in `ic50`.",
    "4.3 is inside the tested range, 0.1 to 30.",
    {"name": "python", "args": {"code": logit}},
    "I added the column `logit`.",
])
```

```ipython
%%peter model=model
Fit viability on log10 dose in cells.
Store the IC50 as ic50.
```

The next cells use the result, and go on with the conversation:

```ipython
round(ic50, 2)
```

```text
np.float64(4.33)
```

```ipython
%peter Is the IC50 inside the tested range?
```

Both magics go on with the session that ran last in a cell, also when `peter(...)` started it. The first line of
`%%peter` takes the options of [`peter()`](../reference/ask-peter.md), written as in Python and evaluated in the notebook:

| First line | Effect |
|---|---|
| `%%peter mode="manual"` | Asks before changes, from this turn on. |
| `%%peter model="opus"` | Goes on with another model. |
| `%%peter budget={"cost": 0.50}` | Stops this call once it has cost 0.50 US dollars. |
| `%%peter session=None` | Starts a new conversation. |
| `%%peter agents=["explorer", "reviewer"]` | Asks a [team](teams.md), which is a new session. |

A model and a mode stay with the conversation; the budget holds for the one call. The prompt is taken as you typed it, so
`{n}` and `$x` are not replaced by variables. Name an object in the prompt, or attach it with `peter("...", cells)`, which
also sends a description of it.

### What the cell shows

The output grows while the agent works: the answer as formatted text, and each call as one line that you can unfold.

```text
▸ python · x = np.log10(cells.dose) · 0.0 s

Viability falls by 36 points per tenfold dose. The IC50 is in ic50.

done · fake/scripted · 2 requests · 2.7k tokens
```

Unfolded, a call shows its code, its output and what the model was told about new names:

```text
x = np.log10(cells.dose)
slope, intercept = np.polyfit(x, cells.viability, 1)
ic50 = 10 ** ((50 - intercept) / slope)
print(f"IC50 {ic50:.2f}")

IC50 4.33
[Names added: x (Series 6), slope, intercept, ic50]
```

The code is folded because a notebook is read more often than it is run. It is there when you want to check it, and a
printout or a reviewer sees the answer first. Figures are not folded: each appears once, below the call that drew it. While a
call runs, its line says `running`, and afterwards it can say `refused`, `failed` or `stopped`.

## Approve changes

An approval appears in the cell that asked for it. The call unfolds, says why it needs you, and the input box waits:

```ipython
%%peter mode="manual"
Add the logit of viability to cells.
```

```text
▾ python · changes cells['logit'] · waiting for you
  cells['logit'] = np.log(cells.viability / (100 - cells.viability))

It needs your approval: manual mode asks before code that is not known to be read-only.

Allow it? y yes · n no, or n and what to do instead:
```

The answers are those of the [console](console.md#approve-changes): `y`, `a` for this Python process, `p` for the project, `n`, or
`n` and a text that tells the agent what to do instead. An empty answer means no. A question that the agent asks you comes
in the same box, with numbered options; answer with a number or in your own words.

A run without a person has nobody to ask. With `jupyter nbconvert --execute` or papermill, what needs approval is refused,
and the agent goes on without it. [Unattended runs](security.md#run-unattended) shows how to allow beforehand what such a run
needs.

## Pause, steer or stop

The stop button pauses the agent instead of throwing its work away. The code that runs waits where it is, and the cell asks:

```text
Paused. Enter continues, text steers, stop ends the run:
```

| Answer | Effect |
|---|---|
| Enter | The code and the agent go on. |
| A text, such as `only the top doses` | It goes on with your text, which it reads before its next step. |
| `stop`, or the stop button again | The run ends. The session is kept, and the next `%peter` goes on from there. |

After a stop the queued cells do not run, as after any interrupted cell. A stopped cell assigns nothing: after
`session = peter(...)`, `session` is still what it was before, and `pyptr.last()` is the stopped session.

A kernel runs one cell at a time, so another cell cannot reach the agent while it works. With ipykernel 7, JupyterLab has a
second way in. Before you start the run, choose *New Subshell Console for Notebook* in the right-click menu of a cell. A
`%peter` line in that console steers the running agent, and nothing is interrupted:

```ipython
%peter Use the median.
```

The running cell shows it as `↳ Use the median.`

## Sessions in cells

`peter("...")` returns the [session](../reference/sessions.md), and so does a magic in an assignment: `session = %peter Go on.`
`pyptr.last()` is the session that ran last. Its attributes hold what the cells need:

```ipython
session = pyptr.last()
print(session.turns, list(session.objects))
```

```text
3 ['cells', 'ic50', 'intercept', 'slope', 'x']
```

- A session as the last line of a cell shows its answer as formatted text. In the cell that has just streamed the answer, it
  is not shown a second time.
- `print(session)` prints the answer as text. After a turn that did not end well, both forms begin with a line that says
  how it ended, and an answer below that line is from an earlier turn.
- `peter("...", quiet=True)` shows nothing while it works, for a call inside a loop or a function.
- `peter("...", background=True)` returns at once, and the kernel is free for your next cells. `session.wait()` waits for the
  answer. See [Background work](teams.md#background-work).
- `await peter.aio("...")` runs in the loop of the notebook, so several calls can share one cell. It shows nothing while it
  works.

After a restart of the kernel, `pyptr.resume()` brings back the conversation, and the next `%peter` goes on with it. The objects are
gone until your cells, or a [replay](replay.md), make them again. Without `pyptr.resume()`, `%peter` starts a new conversation with your
default model.

### A chat in one cell

`peter()` alone, or `%peter` without text, asks in the input box again and again, for quick questions that need no cell of
their own. An empty answer or `/exit` ends it and returns the session. VS Code and a notebook in Positron ask in a box at the
top of the window, so there the cell shows each question as `you> ...`, with secrets replaced by their names.

`%peter` goes on with the current conversation, `peter()` starts a new one. The box takes prompts, `/goal` and `/loop`. The
other commands of the [console](console.md#commands) do not exist here, and would go to Peter as a prompt. What they do is in
Python:

| In the console | In a notebook |
|---|---|
| `/undo`, `/rewind 1` | `session.rewind(-1)`, `session.rewind(1)` |
| `/redo` | `session.redo()` |
| `/compact` | `session.compact()` |
| `/usage` | `pyptr.usage(session)` |
| `/model`, `/mode` | options of `%%peter` |
| `!code` | a cell |

## Positron's console

In the Python console of Positron, `peter("...")` shows the rows of the [terminal](console.md#follow-the-tool-calls), and its
questions and `peter()`, the chat, use the console's own input line. What the agent makes is in the Variables pane, which is
updated when the call or the chat ends, and its figures are also in the Plots pane. The stop button ends the run; it does not pause it.

## Record a notebook

pyptr records every session as a notebook of its own in `.pyptr/sessions/`, with the prompts, the code that ran, its output and
its figures. Your notebook keeps your question and the answer; the recording keeps how the answer was made.
Jupyter hides folders whose name begins with a dot. To open a recording there, start Jupyter on the file itself, or record
into a file of your own, as below.

To make your notebook reproducible, choose the file at the top:

```python no-run
import pyptr

pyptr.record("analysis-record.ipynb")
```

From then on, running a cell again replays it: the recorded code runs again on your data, the calls, the new figures and the recorded
answer are shown, the last line says `replayed from a recording`, and no model is asked. *Restart Kernel and Run All Cells* then repeats the analysis without a key and without cost, also for a colleague who has
both files. A cell whose prompt you changed asks the model. `%%peter replay="live"` asks again on purpose.

The objects are computed anew and the words are not. If the data has changed since, `ic50` is the new value while the answer above it
still states the old one; ask again with `replay="live"`.

Record to another file than the notebook you have open. The editor would overwrite the recording, so pyptr refuses that file. Without
`pyptr.record()`, a cell that you run again asks the model again.

[Record, replay and export](replay.md) covers replaying a file with `pyptr.replay()`, exporting it as a script, and rerunning a
notebook with `nbconvert`.

## Limits

- **There is no plan menu.** With `mode="plan"` the plan appears in the cell, and `pyptr.last().plan` holds it. To carry it out, go on with
  `%%peter mode="auto"` and a prompt such as `Go ahead.`
- **Long runs share their last output.** After about 40 blocks, the rest of a cell's output is drawn in one block, whose start is
  left out when it grows too long. Figures that come later stand below it, so with many figures the answer is above the
  last ones.
- **A reloaded browser page** shows what had arrived until then. The run goes on in the kernel; `pyptr.last()` has the answer.
- **HTML that the agent's code displays is not drawn,** because it can hold scripts: the call shows only a line for the
  object. Put the object on the last line of a cell of your own to see it.
- **`nbconvert` leaves out what you typed into the input box.** For a page to share, ask in `%%peter` cells.
- **A run started in the subshell console** cannot be paused with the stop button.
- **Two notebooks are two processes.** They share the project's settings and recordings, but no objects. When both run one
  session, its file keeps what both did. The one that was overtaken is told so, and its next run is refused:
  `pyptr.resume(id)` goes on from the file, `session.fork()` from its own part.
- **`jupyter console` shows the rows of the terminal.** It cannot redraw an output, so a line of the answer comes when it is
  finished, and a call when it has ended.
- **In VS Code, the first press of the stop button ends the run** instead of pausing it.
- **In a Positron notebook,** a press of the stop button right after you answered in the input box can be lost; press it
  again.
- **An input box that was open at a stop can stay,** in JupyterLab below a `peter(...)` cell and in a Positron notebook,
  where Escape closes it. What you type there is ignored.
- This page was tried by hand on macOS with ipykernel 7 in JupyterLab 4, Jupyter Notebook 7, `jupyter console` and VS Code 1.151,
  and in Positron 2025.11, whose kernel is ipykernel 6. Colab and JupyterHub have not been tried yet.
