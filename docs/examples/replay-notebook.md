---
title: "Hand over an analysis that runs without a model"
description: "Record agent calls in a notebook beside your data; a colleague replays the code in an empty session, with no model, key or account."
---

# Hand over an analysis that runs without a model

You fitted a dose-response curve with an agent and want a colleague to check it, now or in three years.
What they need is the code that ran, in order, with the prompts that asked for it. pyptr records that
in a notebook as you work. Replaying it runs the Python and asks no model, so it needs no key and no
account, and it gives the numbers again as far as the code and its packages do.

The example runs offline: `pyptr.fake()` replies from a script in the place of a model.

## Choose the file, then work

The measurements are in `plate.csv`: the signal at six concentrations, in nM.

```python
from pathlib import Path

import pyptr
from pyptr import peter

Path("plate.csv").write_text("""conc,signal
1,4.1
3,9.8
10,27.5
30,55.2
100,81.9
300,94.0
""")
pyptr.record("ec50.ipynb")
```

`pyptr.record()` names the notebook. Every session goes into `.pyptr/sessions/` anyway; this one is a
file that you keep and share.

```python
def run(code):
    return {"name": "python", "args": {"code": code}}

model = pyptr.fake([
    run("""
import numpy as np
import pandas as pd

plate = pd.read_csv("plate.csv")
share = plate.signal / 100
logit = np.log(share / (1 - share))
hill, intercept = np.polyfit(np.log10(plate.conc), logit / np.log(10), 1)
ec50 = float(10 ** (-intercept / hill))
print(f"EC50 {ec50:.1f} nM, Hill slope {hill:.2f}")
"""),
    "The EC50 is about 23 nM and the Hill slope is close to 1.",
    run("""
fitted = 100 / (1 + (ec50 / plate.conc) ** hill)
plate["residual"] = (plate.signal - fitted).round(1)
"""),
    "No residual is larger than 2 percent of the signal range.",
])

session = peter("Estimate the EC50 in plate.csv; 100 is the full signal.", model=model)
session("Add the residuals to plate. Does any concentration stand out?")
print(round(ec50, 1))
plate
```

```text
23.4
   conc  signal  residual
0     1     4.1       0.5
1     3     9.8      -0.7
2    10    27.5      -1.7
3    30    55.2      -1.3
4   100    81.9      -0.1
5   300    94.0       0.5
```

## Look at the recording

`pyptr.turns()` lists the prompts without running anything:

```python
for turn in pyptr.turns("ec50.ipynb"):
    print(turn["status"], "|", turn["prompt"])
```

```text
recorded | Estimate the EC50 in plate.csv; 100 is the full signal.
recorded | Add the residuals to plate. Does any concentration stand out?
```

Open `ec50.ipynb` in Jupyter to read it: a Markdown cell for each prompt and answer, and a code cell with
its output for each piece of code. It is a plain file, so it goes into Git with the data. A code
cell that you add between them runs in its place when you replay.

## The colleague replays it

The colleague has `ec50.ipynb`, `plate.csv`, pandas and pyptr. An empty namespace stands for their new
Python session here; in a real one `pyptr.replay("ec50.ipynb")` is enough.

```python
theirs = {}
result = pyptr.replay("ec50.ipynb", ns=theirs)
print(result)
theirs["ec50"] == ec50
```

```text
ec50.ipynb: 2 replayed
Objects: plate, share, logit, hill, intercept, ec50, fitted
True
```

The objects are there to work with, not only the numbers in a report. With a second plate in the same
format, the same recording becomes a pipeline:

```python
Path("plate.csv").write_text("""conc,signal
1,1.2
3,3.4
10,10.6
30,26.1
100,54.0
300,78.8
""")
second = {}
pyptr.replay("ec50.ipynb", ns=second)
print(round(second["ec50"], 1))
```

```text
83.5
```

The answer of the model is not updated: "about 23 nM" stays in the notebook as what was said about the
first plate. Read the numbers from the objects, not from the old text.

## A script for those without pyptr

```python
print(pyptr.export("ec50.ipynb", "ec50.py").read_text())
```

```text
# The Python code of ec50.ipynb, written by pyptr.

# Estimate the EC50 in plate.csv; 100 is the full signal.

import numpy as np
import pandas as pd

plate = pd.read_csv("plate.csv")
share = plate.signal / 100
logit = np.log(share / (1 - share))
hill, intercept = np.polyfit(np.log10(plate.conc), logit / np.log(10), 1)
ec50 = float(10 ** (-intercept / hill))
print(f"EC50 {ec50:.1f} nM, Hill slope {hill:.2f}")

# Add the residuals to plate. Does any concentration stand out?

fitted = 100 / (1 + (ec50 / plate.conc) ** hill)
plate["residual"] = (plate.signal - fitted).round(1)
```

Code that used a helper, such as `peter.ret()` or `peter.sql()`, keeps it, and that script imports pyptr.

## With a real model

Leave out `model=`. The first run asks the model and records it. When the same script or notebook runs
again, each unchanged call is answered from the recording, so a run from top to bottom costs nothing until
you change a prompt.

```python no-run
pyptr.record("ec50.ipynb")
session = peter("Estimate the EC50 in plate.csv; 100 is the full signal.")
session("Add the residuals to plate. Does any concentration stand out?")
```

Things to try next:

- `pyptr.replay("ec50.ipynb", live=True)` asks the model each prompt again. Comparing the two EC50s shows
  how much the result depends on the model.
- `pyptr.replay("report.ipynb")` for a notebook of your own that calls `peter()`: its calls are answered
  from the recording.
- Record to `ec50.py` or `ec50.qmd` when you prefer a script or a Quarto document to a notebook.

## What a replay does not promise

- The code runs with everything it does, such as writing files and starting programs, and without
  asking. Read a notebook from someone else before you replay it, as you would any script.
- Objects that you made yourself outside the notebook are not in it. Here everything starts from
  `plate.csv`; when a call uses an object from your Python session, make it in a cell or load it from a file.
- Versions of packages and the state of the outside world are not recorded. Keep a lock file beside the
  notebook, and set seeds in the code.

[Record, replay and export](../guide/replay.md) covers the file formats and the other ways to replay.
