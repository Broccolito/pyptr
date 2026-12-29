---
title: "Explore a data set in a live Python session"
description: "Look at a table with an agent, repair a unit error, fit a slope per group, and go on with the objects in your own code."
---

# Explore a data set in a live Python session

You have a table of body weights in memory and want to know whether it is sound, what it says, and to
have the fitted numbers at hand afterwards. A chat window needs a file and gives back text. Here the
agent works on the data frame that you already loaded, and what it makes stays there as Python
objects.

The example runs offline. `pyptr.fake()` takes the place of the model and replies from a script, so
that the page gives the same result each time; the code in the script is what a model could write.
pyptr runs that code, checks it and records it as it does with a real model.

## The data

Four mice on two diets, weighed at three ages. One weight was entered in kilograms.

```python
import numpy as np
import pandas as pd
import pyptr
from pyptr import peter

mice = pd.DataFrame({
    "mouse": np.repeat(["m1", "m2", "m3", "m4"], 3),
    "diet": np.repeat(["chow", "high fat"], 6),
    "week": [0, 4, 8] * 4,
    "weight": [20.1, 22.0, 24.2, 19.8, 0.0219, 23.7,
               20.3, 25.1, 30.4, 19.9, 24.6, 29.8],
})
```

pyptr does not send the whole table. The model gets a short description, which you can read before you
send anything:

```python
print(pyptr.describe(mice))
```

```text
DataFrame 12 x 4, 612 B
  mouse str: 4 distinct, such as 'm1', 'm2', 'm3'
  diet str: 'chow', 'high fat'
  week int64: 0 to 8, median 4
  weight float64: 0.0219 to 30.4, median 22.85
  mouse  diet  week  weight
0    m1  chow     0    20.1
1    m1  chow     4    22.0
2    m1  chow     8    24.2
```

## Ask a first question

The script below holds the replies for the whole page: a dictionary is a call of the `python` tool,
and a string is an answer.

```python
def run(code):
    return {"name": "python", "args": {"code": code}}

model = pyptr.fake([
    run("mice.nsmallest(3, 'weight')"),
    "Mouse m2 in week 4 weighs 0.0219: that one was entered in kg.",
    run("""
clean = mice.copy()
clean["weight"] = clean.weight.where(clean.weight > 1, clean.weight * 1000)
slopes = {}
for diet, d in clean.groupby("diet"):
    slopes[diet] = round(float(np.polyfit(d.week, d.weight, 1)[0]), 3)
peter.ret(slopes)
"""),
    "In grams now, in clean. On high fat the mice gain 2.5 times as much per week.",
])

session = peter("Is anything wrong with the weights in mice?", mice, model=model)
print(session.text)
```

```text
Mouse m2 in week 4 weighs 0.0219: that one was entered in kg.
```

## Continue, and keep the results

Calling the session adds a turn: the agent still knows what it found.

```python
session("Repair it in a copy called clean, and fit the weekly gain for each diet.")
session.value
```

```text
{'chow': 0.5, 'high fat': 1.25}
```

`session.value` is the object that the agent chose as its result, with `peter.ret()`. The names that
its code assigned are ordinary variables of your Python session now, and the original table is as it was:

```python
print(clean.loc[4, "weight"], mice.loc[4, "weight"])
print(sorted(session.objects))
```

```text
21.9 0.0219
['clean', 'd', 'diet', 'slopes']
```

So the next step can be yours. No text has to be parsed, and nothing is loaded twice:

```python
gain = clean.pivot(index="mouse", columns="week", values="weight")
gain[8] - gain[0]
```

```text
mouse
m1     4.1
m2     3.9
m3    10.1
m4     9.9
dtype: float64
```

## Try an alternative without losing the first

Would the slope change if the suspect row were dropped instead? `session.fork()` starts a second
conversation from the same point. It reads the names of the first and keeps its own assignments to
itself; an object that it changes in place changes for both.

```python
other = session.fork()
other("Drop the row instead of repairing it, and fit again.", model=pyptr.fake([
    run("""
clean = mice[mice.weight > 1]
slopes = {}
for diet, d in clean.groupby("diet"):
    slopes[diet] = round(float(np.polyfit(d.week, d.weight, 1)[0]), 3)
peter.ret(slopes)
"""),
    "The slope for chow stays the same: a point in the middle does not tilt a line.",
]))
print(session.turns, other.turns)
print(len(clean), len(other.objects["clean"]))
pd.DataFrame({"repaired": session.value, "dropped": other.value})
```

```text
2 3
12 11
          repaired  dropped
chow          0.50     0.50
high fat      1.25     1.25
```

Both sessions are recorded as notebooks in `.pyptr/sessions/`, with the prompts, the code that ran and
its output. `session.notebook` is the path.

## With a real model

Leave out `model=`, or name one, after [connecting it](../guide/models.md). The prompts stay the same:

```python no-run
session = peter("Is anything wrong with the weights in mice?", mice, model="opus")
session("Repair it in a copy called clean, and fit the weekly gain for each diet.")
session("Do the diets differ by more than the mice do?")
```

Things to try next:

- Ask for a figure: `session("Plot weight against week, one line per mouse, colored by diet.")`. The
  agent sees the figure it drew and can correct it.
- Ask a cheaper model to do the routine turns, and a stronger one the hard turn: `model=` can differ in
  every turn.
- Call `session.rewind(-1)` when a turn went wrong. It takes back the names and, within limits, the
  changes in place.

Two things to keep in mind. The description and the output of the code go to the provider, and they can
hold values from your data; see [Security and privacy](../guide/security.md). And a model can overlook
a second unit error as easily as you can: the check on `clean` is still yours.
