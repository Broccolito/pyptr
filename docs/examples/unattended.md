---
title: "Run an agent in a script at night"
description: "An unattended job with a strict mode, one folder it may write to, a budget, a typed result and a recording of what ran."
---

# Run an agent in a script at night

A sequencer writes a table of its runs every evening, and by morning you want the bad ones listed. No one
is there to approve anything, so the script must say beforehand what the agent may do and what it may
spend, and must end with a clear failure when that is not enough.

The example runs offline: `pyptr.fake()` replies from a script in the place of a model.

## The limits

```python
from pathlib import Path

import pandas as pd
import pyptr
from pyptr import peter

pyptr.config(
    mode="manual",              # changes need approval
    noninteractive_ask="stop",  # a missing approval ends the run, not only that step
    budget={"cost": 0.50, "tokens": 100_000},  # for each call of peter()
    max_turns=10,
)
pyptr.permissions(allow="write(results/**)", scope="session")
pyptr.record("nightly.ipynb")
Path("results").mkdir(exist_ok=True)
```

These settings hold for this Python process. The mode `manual` normally asks a person before each change;
in a script nobody can answer, so what your rules do not allow is not done. That is the reason to choose it
here over the default, `auto`, which would run most code.

## The job

[`returns=`](../guide/execution.md#ask-for-a-type) states the type of the result. `peter.ret()` checks it in the agent's code, so
the script goes on with a list and not with a sentence about one, or with `None` when the model gave no list. Whatever goes wrong is a `PyptrError`:

```python
def nightly(runs, **options):
    """The names of the bad runs, or None when the job did not end well."""
    try:
        session = peter(
            "Write the runs with q30 below 80 to results/low.csv. Return their names.",
            runs, returns=list[str], **options,
        )
    except pyptr.PyptrError as stop:
        print(type(stop).__name__)
        print(stop.message)
        return None
    return session.value
```

## The first night

```python
def run(code):
    return {"name": "python", "args": {"code": code}}

model = pyptr.fake([
    run("""
low = runs[runs.q30 < 80]
low.to_csv("results/low.csv", index=False)
peter.ret(low.run.tolist())
"""),
    "One run is below 80.",
])
monday = pd.DataFrame({"run": ["r1", "r2", "r3"], "q30": [93.1, 71.4, 95.0]})
print(nightly(monday, model=model))
print(Path("results/low.csv").read_text())
```

```text
['r2']
run,q30
r2,71.4
```

The file was written without a question, because the rule allows `results/**`.

## The next night needs no model

The call was recorded in `nightly.ipynb`. When the script starts again the next evening, `peter()` finds
its prompt in the recording and runs the recorded code on the new table, without asking a model. The job then
costs nothing and does the same as the night before, which is what you want from a nightly job. Here
`pyptr.replay()` does that step by itself:

```python
tuesday = {"runs": pd.DataFrame({"run": ["r4", "r5"], "q30": [64.0, 90.2]})}
pyptr.replay("nightly.ipynb", ns=tuesday)
tuesday["low"]
```

```text
  run   q30
0  r4  64.0
```

When the table changes its columns, the recorded code fails and `ReplayError` says so. Look at it, and ask
the model again with `replay="live"`. Use `replay="live"` every night only if the task needs judgment
each time, and expect the results to vary with it.

## When the agent wants more

The model of this night also tidies up:

```python
greedy = pyptr.fake([run("""
import os
os.remove("results/low.csv")
runs.drop(runs[runs.q30 < 80].index, inplace=True)
""")])
print(nightly(monday, model=greedy, replay="live"))
print(len(monday), Path("results/low.csv").exists())
```

```text
NobodyToAsk
The run stopped because an action needs approval and nobody can answer.
None
3 True
```

Your rule covers the file in `results`, but nothing covers a change of `runs`. So none of the code ran, and
the table and the file are as they were. The exception has the session as
`stop.session`, and `stop.session.notebook` is the recording to read in the morning.

A model that never finishes meets the other limit:

```python
endless = pyptr.fake([run("low = runs[runs.q30 < 80]")])
print(nightly(monday, model=endless, replay="live"))
```

```text
MaxTurns
The run stopped after its maximum number of model requests (10).
None
```

## With a real model

Give consent once from the shell, since a script cannot ask you whether data may go to a provider, and
start the script from cron or your scheduler:

```bash
pyptr setup anthropic --key ~/keys/anthropic.txt --ack
python nightly.py
```

Things to try next:

- Run it by hand first with `mode="plan"` and read what it would do. A recorded plan is never run in place of the
  job. Once the job itself is recorded, leave out `pyptr.record()` for such a trial, because the plan would take its
  place in the file and the next night would ask the model again.
- Ask a decision model first, such as `peter("Does this log show a hardware fault?", log, model="jev")`, and
  start the agent only when the answer is yes.
- Add `timeout=600` to the call, so that one piece of code cannot run for longer than ten minutes. The model is
  told, and the budget still applies.
- End the script with an exit code that your scheduler understands: `sys.exit(nightly(runs) is None)`.

## Limits

- Limits are checked between requests. The request that crosses the budget is still paid for.
- A price is unknown for some models, and then a limit in US dollars cannot stop the run; set one in tokens
  as well, as above.
- The permission check reads code and watches what it does. It is advisory, not a sandbox: for code that
  must not reach something, use an account or a container that cannot.

[Security and privacy](../guide/security.md) has the list of what each mode allows.
