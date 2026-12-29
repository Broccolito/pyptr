---
title: "Have an analysis reviewed from several angles"
description: "Three sub-agents check the same live objects, for design, data and code, and return findings that you sort as a table."
---

# Have an analysis reviewed from several angles

A reviewer who looks for everything tends to report the first thing they find. Sub-agents with one
narrow job each are easier to steer and to check: one reads the design, one the data, one the code.
They work at the same time, on the objects in your Python session, so each can recompute a number instead of
arguing about it.

The example runs offline. Each reviewer gets a scripted model from `pyptr.fake()`; the code in the
scripts runs on the real objects.

## The analysis

A treatment effect on cell size, from three images of each of four animals, compared with a t statistic
that treats every image as independent.

```python
from pathlib import Path

import pandas as pd
import pyptr
from pyptr import peter

cells = pd.DataFrame({
    "animal": ["a1"] * 3 + ["a2"] * 3 + ["a3"] * 3 + ["a4"] * 3,
    "group": ["control"] * 6 + ["treated"] * 6,
    "area": [101, 103, 102, 118, 117, 119, 121, 122, 120, 133, 131, 134],
})
cells = pd.concat([cells, cells.tail(1)], ignore_index=True)  # one image came twice

Path("analysis.py").write_text("""\
groups = cells.groupby("group").area
gap = groups.mean()["treated"] - groups.mean()["control"]
error = (groups.var(ddof=0) / groups.count()).sum() ** 0.5
t = gap / error
""")
exec(Path("analysis.py").read_text())
print(round(gap, 1), round(t, 1))
```

```text
17.9 4.5
```

## Three reviewers

`pyptr.agent()` describes a reviewer: its instructions, its model and what it may do. In the mode `plan`
code that changes something is refused, so a review cannot alter what it reviews. The names that such
code assigns are discarded, and what it gives to `peter.ret()` is kept.

```python
def run(code):
    return {"name": "python", "args": {"code": code}}

design = pyptr.fake([
    run("""
animals = cells.groupby(["group", "animal"]).area.mean().groupby("group")
spread = (animals.var() / animals.count()).sum() ** 0.5
fair = animals.mean().diff().iloc[-1] / spread
peter.ret([{"severity": 3,
            "finding": f"images depend on each other: per animal, t is {fair:.1f}"}])
"""),
    "The unit of the experiment is the animal, and there are two in each group.",
])
data = pyptr.fake([
    run("""
twice = cells[cells.duplicated()]
peter.ret([{"severity": 2, "finding": f"row {i} repeats an image"}
           for i in twice.index])
"""),
    "One row is in the table twice.",
])
code = pyptr.fake([
    run("""
lines = [n for n, text in enumerate(open("analysis.py"), 1) if "ddof=0" in text]
peter.ret([{"severity": 1, "finding": f"line {n} divides by n, not n - 1"}
           for n in lines])
"""),
    "The variance is that of a population, which makes t too large.",
])

def reviewer(job, model):
    return pyptr.agent(system=f"You check only the {job}.", model=model, mode="plan")

team = peter(
    "Review analysis.py, which computed t from cells. "
    "Return a list of dicts with severity and finding.",
    cells, returns=list, agents={
        "design": reviewer("design: units, independence, choice of test", design),
        "data": reviewer("data: duplicates, units, missing values", data),
        "code": reviewer("code, against what it claims to compute", code),
    },
)
print(team.text)
```

```text
### design (fake/scripted)
The unit of the experiment is the animal, and there are two in each group.

### data (fake/scripted)
One row is in the table twice.

### code (fake/scripted)
The variance is that of a population, which makes t too large.
```

## Sort the findings

`team.value` holds the result of each reviewer under its name, as Python objects:

```python
rows = [{"by": name, **row} for name, found in team.value.items() for row in found]
findings = pd.DataFrame(rows).sort_values("severity", ascending=False)
for row in findings.itertuples():
    print(row.severity, row.by, "-", row.finding)
```

```text
3 design - images depend on each other: per animal, t is 1.7
2 data - row 12 repeats an image
1 code - line 3 divides by n, not n - 1
```

The t of the script is more than twice the one that respects the design. Each finding names a number or a
line that you can check, which is worth more than a confident paragraph.

## Decide and go on

The team is a session too. A further prompt goes to one agent that has read the three reports:

```python
team("Correct the analysis for all of it. Store t as t_fixed.", model=pyptr.fake([
    run("""
per_animal = cells.drop_duplicates().groupby(["group", "animal"]).area.mean()
groups = per_animal.groupby("group")
error = (groups.var() / groups.count()).sum() ** 0.5
t_fixed = float(groups.mean().diff().iloc[-1] / error)
"""),
    "Corrected: one mean per animal, no repeated image, and the sample variance.",
]))
print(round(t_fixed, 1))
```

```text
1.7
```

## With a real model

Different models make different mistakes, so give the roles to different ones:

```python no-run
team = peter("Review analysis.py for errors that change the conclusion.", cells,
             budget={"cost": 2}, agents={
    "design": reviewer("design: units, independence, choice of test", "opus"),
    "code": reviewer("code, against what it claims to compute", "codex"),
    "biology": reviewer("biology: are these cell sizes plausible", "gemini"),
})
```

Things to try next:

- `agents="reviewer"` uses the reviewer that comes with pyptr, and a Markdown file in `.pyptr/agents/`
  keeps one of your own; `pyptr.agents()` lists them.
- `peter("Check this cohort for implausible values.", cohorts, parallel=4)` gives every element of a list
  to an agent of its own, four at a time.
- Give the same review to two models and read only what one of them found.

Agreement between reviewers is not proof: models share blind spots. The reviewers also share your
objects. In a team pyptr refuses the usual ways of changing them in place, in every mode, but it finds
those by reading the code and can miss one. Their code runs one call at a time, while the models answer
side by side. [Teams and background work](../guide/teams.md) has the details.
