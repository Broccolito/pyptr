---
title: "Tailor an agent to your lab and coach it"
description: "Your rules and guidance fixed in a harness, coached on your own task until it passes a check that you wrote, and saved to a file for the lab."
---

# Tailor an agent to your lab and coach it

Every lab has rules that no model knows: this instrument writes 0 for "below the detection limit", raw
files are never touched, a result comes with its number of samples. Telling the agent each time works
until someone forgets. A harness is `peter` with your rules and guidance fixed in it. You write the
part that you know, let pyptr coach the rest on a task with a known answer, and give the file to the
others in the lab.

The example runs offline, with functions in the place of the models. The coaching itself is the real
one: it starts separate Python processes and code decides what is kept.

## The task

An ELISA plate reader reports 0 for a value below its detection limit of 0.5 pg/ml. The lab replaces
those by half the limit before it takes logarithms.

```python
import json
import math

import pandas as pd
import pyptr

elisa = pd.DataFrame({
    "sample": ["s1", "s2", "s3", "s4", "s5"],
    "pg_ml": [2.0, 0.0, 8.0, 4.0, 0.0],
})
truth = math.exp(sum(math.log(x) for x in [2.0, 0.25, 8.0, 4.0, 0.25]) / 5)
round(truth, 3)
```

```text
1.32
```

## Tailor what you already know

```python
def agent(request):
    """Stands for the model: without guidance it drops the zeros."""
    if request.messages[-1].role == "tool":
        return "The geometric mean is in gm."
    values = "elisa.pg_ml[elisa.pg_ml > 0]"
    if "half the limit" in request.system:
        values = "elisa.pg_ml.where(elisa.pg_ml > 0, 0.25)"
    code = f"import numpy as np\ngm = float(np.exp(np.log({values}).mean()))"
    return {"name": "python", "args": {"code": code}}

never = [{"rule": "write(data/raw/**)", "why": "Raw data stays as it was measured."}]
lab = pyptr.tailor(model=pyptr.fake([agent]), mode="auto", rules={"never": never})
print("\n".join(repr(lab).splitlines()[1:]))
```

```text
fixed: model=<fake>, mode='auto'
your rules: 1 never, 0 require
coaching: none
```

The two kinds of content differ in force. A *rule* is enforced by code: a write below `data/raw` is
refused in every mode, also when a sub-agent tries it. *Coaching* (a note, skills, a review text) is
guidance that the model reads and may misjudge. You call the harness like `peter`:

```python
lab("What is the geometric mean of elisa? Store it as gm.", elisa)
round(gm, 3)
```

```text
4.0
```

The agent dropped the two low samples, a common choice and here the wrong one: it makes the mean three
times too high.

## Coach it on a task with a known answer

`check=` gets a finished run and says whether it is right. This is the part that only you can write,
and it decides everything: coaching aims at what the check sees.

```python
def right(run):
    return abs(run.objects.get("gm", 0) - truth) < 0.01

def coach(request):
    return json.dumps({
        "note": "A value of 0 is below the detection limit of 0.5 pg/ml.\n"
                "Replace it by half the limit, and keep the sample.",
        "notes": "start1 dropped s2 and s5, although 0 means low, not missing.",
    })

lab = pyptr.coach("What is the geometric mean of elisa? Store it as gm.", elisa,
                  harness=lab, check=right, coach=pyptr.fake([coach]))
print(lab.history[-1]["decision"], "-", lab.history[-1]["reason"])
print(lab.coaching["note"])
```

```text
kept - final1 scored 1, before 0
A value of 0 is below the detection limit of 0.5 pg/ml.
Replace it by half the limit, and keep the sample.
```

The call ran the task as it was, showed the run to two coaches, tried what each proposed, and tried
their merged version once more. The new note is kept because that last run passed your check and the
first did not. Your own rules are never changed by coaching, and every run works on copies in a
temporary folder.

```python
lab("What is the geometric mean of elisa? Store it as gm.", elisa)
round(gm, 3)
```

```text
1.32
```

## Read it, save it, share it

A model wrote the note, so read it before others rely on it. The whole harness is one YAML file. A
scripted model cannot be written to a file, and a name such as `"opus"` can:

```python
path = pyptr.tailor(lab, model="opus").save("elisa.harness.yaml")
print(path.read_text().partition("history:")[0])
```

```text
pyptr: 0.1.0
args:
  model: opus
  mode: auto
rules:
  never:
  - rule: write(data/raw/**)
    why: Raw data stays as it was measured.
  require: []
coaching:
  note: |-
    A value of 0 is below the detection limit of 0.5 pg/ml.
    Replace it by half the limit, and keep the sample.
  skills: []
  review: null
  rules: null
```

A colleague loads it with `pyptr.tailor("elisa.harness.yaml")`. In a project that they have not trusted
yet, pyptr refuses to load it, because the file changes what the agent is told.

## With a real model

```python no-run
text = "Plot the values on a log scale first."
rules = {"never": never, "require": [{"id": "plot", "made": "plot", "text": text}]}
lab = pyptr.tailor(model="sonnet", mode="auto", rules=rules)
lab = pyptr.coach("What is the geometric mean of elisa? Store it as gm.", elisa,
                  harness=lab, check=right, coach="opus", budget={"cost": 5})
```

The entry under `require` is a rule too: when the agent is about to finish without a plot, it is sent the
text. One call of `coach()` runs the task several times and takes minutes. Things to try next:

- Return a number from the check, such as minus the distance to the truth: then pyptr can also tell a
  good run from a better one.
- Coach the result again on the next task, `pyptr.coach(..., harness=lab)`, with `keep="note"` when the
  note should stay as it is.
- Ask the coached harness a task it has never seen. A check that passed once, on one plate, is not proof
  that the coaching helps on another.

[Harnesses and coaching](../guide/harnesses.md) has all options and what happens in each stage.
