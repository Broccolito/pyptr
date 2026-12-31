---
title: "Teams and background work"
description: "Sub-agents, teams, fan-outs, background work, usage."
---

# Teams and background work

A sub-agent is a session of its own that another call starts: it has its own conversation and model, and
it works on the live objects of your Python session. This page covers several of them at once, sessions that
run while you do something else, and the ways to branch, stop and limit them.

Split work when the parts do not need each other: reviews from different angles, one fit per site, one
reading per document. A task whose steps build on each other is better in one session, where the model
remembers the step before.

The examples run offline. `pyptr.fake()` plays the model from a script, and the code in the scripts runs on
the real objects. Leave `model=` out, or name a real one, to use them with a model.

```python
import pandas as pd
import pyptr
from pyptr import peter


def run(code):
    return {"name": "python", "args": {"code": code}}


trial = pd.DataFrame({
    "site": ["north"] * 3 + ["south"] * 3 + ["west"] * 3,
    "dose": [0, 5, 10, 0, 5, 10, 0, 5, 10],
    "response": [1.0, 2.1, 2.9, 1.2, 1.9, 3.3, 0.9, 9.0, 3.1],
})
```

## A team of named roles

`agents=` gives the same task to several sub-agents at once. A reader with one narrow job looks closer than
one who is asked for everything, and since each has the objects, it can recompute a number instead of arguing
about it.

```python
stats = pyptr.fake([
    run("peter.ret(round(float(trial.dose.corr(trial.response)), 2))"),
    "Dose and response correlate weakly.",
])
quality = pyptr.fake([
    run("peter.ret(trial.index[trial.response > 5].tolist())"),
    "One response is far from the others.",
])

team = peter(
    "Review this dose-response table.",
    trial,
    agents={
        "stats": {"system": "Judge the statistics.", "model": stats},
        "quality": {"system": "Look for impossible values.", "model": quality},
    },
)
print(team.text)
team.value
```

```text
### stats (fake/scripted)
Dose and response correlate weakly.

### quality (fake/scripted)
One response is far from the others.
{'stats': 0.36, 'quality': [7]}
```

The result is a [`Team`](../reference/sessions.md#work-together), a session whose members are sessions.
`team["stats"]` and `team[0]` are the first member, `team.members` is the dictionary of all, and `team.value`
holds what each gave to `peter.ret()`. A report is what a model wrote, so check it against the value or the object
behind it. To have the findings put together, call the team: a model that has read the reports of the members answers.

```python
editor = pyptr.fake("Row 7 is probably a typing error. It hides a dose effect.")
team("Combine these into one conclusion.", model=editor)
team.text
```

```text
'Row 7 is probably a typing error. It hides a dose effect.'
```

### Agents by name

`agents=` also takes names, `agents=["explorer", "reviewer"]`. These two are built in, and both may only read.
Your own are Markdown files in `.pyptr/agents/`, or in `~/.pyptr/agents/` for all projects. Save one there when a
role is worth keeping under version control with the analysis.

```text
---
name: table-qc
description: Checks a table before an analysis.
model: opus
mode: plan
tools: python, read
max_turns: 10
returns:
  ok: bool
  problems: list[str]
---
Report missing values, duplicated rows and impossible numbers.
```

`name` and `description` are required, and the text below the front matter is the instruction. [Agent
files](skills-plugins.md#agent-files) lists the other fields and the folders. `pyptr.agents()` lists what there is, and
a project's files count once you [trust it](configuration.md#trust-a-project).

`pyptr.agent()` makes the same thing in code, from a file or from nothing:

```python
units = pyptr.fake("The units agree.")
checker = pyptr.agent(system="Check the units.", mode="plan", model=units)
session = peter("Check trial.", agents=checker)
type(session).__name__, session.mode, session.text
```

```text
('Session', 'plan', 'The units agree.')
```

A single agent gives a plain `Session`, not a team. An agent's own options win over those of the call, with
one exception: its mode is never looser than the mode of the call.

## Choose models

Each member can have its own model, so an expensive one can judge what cheap ones produced, and a second
vendor can check the first. `pyptr.models("opus")` searches the names, and
[Models](models.md) explains them, including the Claude Code and Codex logins.

```python no-run
peter(
    "Is the mixed model appropriate for this design?",
    trial,
    agents={
        "claude": {"model": "opus"},
        "gpt": {"model": "openai/gpt-6.2-sol"},
        "local": {"model": "ollama/qwen3"},
    },
)
```

## Fan out over inputs

`parallel=` gives the prompt to one sub-agent per element of a list, a dictionary or a table, that many at a
time and at most eight. Use it when each element needs steps of its own, such as a fit with diagnostics. In the code
of a sub-agent the element is `item`. Exactly one object of the call may be such a collection; the others go to every
sub-agent.

```python
fitter = pyptr.fake(lambda request: (
    run("""
import numpy as np
slope, intercept = np.polyfit(item.dose, item.response, 1)
peter.ret(round(float(slope), 2))
""")
    if request.messages[-1].role == "user"
    else "Fitted."
))
sites = dict(list(trial.groupby("site")))
slopes = peter("Fit response on dose.", sites, parallel=3, model=fitter)
slopes.value
```

```text
{'north': 0.19, 'south': 0.21, 'west': 0.22}
```

The members are named by the keys of a dictionary or the index of a table when these are texts, else by position
from `"1"`. A DataFrame is split into rows, and each `item` is a table of one row.

`parallel=` starts one paid agent for each element or row, so give a large table a `budget=`. Once it is used up, the
elements that wait are not started.

### What each member sees

- **Its own conversation.** A member gets the prompt, its instructions and a description of the objects. It
  does not see your earlier session or the other members, so put what it must know into the prompt.
- **Your objects, not copies.** Nothing is sent or duplicated for a large table.
- **Its own assignments.** A name that a member assigns stays with it, in `member.objects`. Bring results back with
  `peter.ret()`, which fills `value`. In a team of two or more, code that would change a shared object in place is
  refused, in every mode, and the member is told to work on a copy. Only its own `item` of `parallel=` may be changed.
  A single sub-agent, also one that a member starts, a team of one and a fork are not refused: what they change in
  place changes for you too.
- **One call at a time.** Members wait for their models side by side, but only one piece of agent code runs
  at a moment, so two of them never touch an object together. A fan-out saves the time of the models, not that of
  long computations. For those, let the agent start programs with
  [`peter.bg()`](tools-and-apps.md#background-programs).

```python
"slope" in slopes["west"].objects, "slope" in globals()
```

```text
(True, False)
```

A member that does not finish does not stop the others. The team then has the `status` of the first such member,
such as `error` or `max_turns`, `reason` names all of them, and the results of the rest are there. Only when no
member finishes does the call raise. Ctrl-C stops the whole team.

## Decision leaves

For one question per element, with an answer that code uses, a sub-agent is too much. A
[System 1 question](system-one.md) sends only the input and gets back a value with its probability. It answers
equal inputs once and works on up to eight at a time.

```python
notes = pd.Series([
    "Fever and cough for three days.",
    "Routine blood pressure check.",
    "Cough and chest pain at night.",
])
triage = pyptr.fake(
    lambda state, question: 0.95 if "ough" in state["input"] else 0.04,
    kind="decision",
)
cough = peter("Does the note report a cough?", notes, model=triage)
notes[cough].tolist()
```

```text
['Fever and cough for three days.', 'Cough and chest pain at night.']
```

Combine the two: let cheap decisions choose the few elements that deserve an agent. In your code, that is an
`if` or a filter as above. An agent can do the same in its own code, since `peter()` works there too, and what
those calls use counts for the session that made them.

## Independent calls with `pyptr.parallel()`

`agents=` and `parallel=` give one prompt to many. `pyptr.parallel()` runs different tasks and returns a team as
well. An item is a prompt, or a session made with `run=False`, which can have objects, a model and limits of its
own.

```python
both = pyptr.parallel(
    {
        "design": "Describe the design of trial.",
        "north": peter(
            "Is the response linear?",
            sites["north"],
            run=False,
            max_turns=5,
            model=pyptr.fake("Yes."),
        ),
    },
    model=pyptr.fake("Three doses at three sites."),
)
both["design"].text, both["north"].text
```

```text
('Three doses at three sites.', 'Yes.')
```

`max_active=` lowers how many work at a time, and `on_error="stop"` raises the error of the first member that
failed.

## Async calls

`peter.aio()` is `peter()` for async code: it leaves the event loop free while it waits. Use it in a web service
or next to other downloads.

```python
import asyncio


async def main():
    first, second = await asyncio.gather(
        peter.aio("Name the design.", trial, model=pyptr.fake("A dose series.")),
        peter.aio("Name the unit.", trial, model=pyptr.fake("The site.")),
    )
    return first.text, second.text


asyncio.run(main())
```

```text
('A dose series.', 'The site.')
```

`await session.aio("...")` goes on with a session. Calling the session itself would stop the loop until the answer
is there.

```python
async def twice():
    session = await peter.aio("Name the design.", trial, model=pyptr.fake(["A dose series.", "The site."]))
    await session.aio("Name the unit.")
    return session.turns, session.text


asyncio.run(twice())
```

```text
(2, 'The site.')
```

A notebook already runs a loop, so write `await peter.aio(...)` in a cell. `peter.stream()` is for synchronous
code: in a web service, call it and read it inside one worker thread.

## Follow a run event by event

`peter.stream()` runs the same task and yields its events while it works. Use it for a progress display of your own,
a web page or a log:

```python
highest = pyptr.fake([run("top = trial.response.max()"), "The highest response is 9.0."])
for event in peter.stream("What is the highest response?", trial, model=highest):
    if event.type == "tool_start":
        print("runs:", event.args["code"])
    elif event.type == "text":
        print(event.delta, end="")
    elif event.type == "run_end":
        print(f"\n{event.status}")
```

```text
runs: top = trial.response.max()
The highest response is 9.0.
done
```

[Extending pyptr](extending.md#a-hook) lists the events. Leaving the loop early stops the run, and `pyptr.last()` is its
session. A team, `parallel=`, `until=` and `background=True` cannot be streamed.

The events of a tool call come together when the call has ended. To hear them at once, build the session with
`run=False` and listen with `session.on("tool_start", fn)` and `session.on("tool_output", fn)`.

While an answer streams, a stretch of more than 4,096 letters, digits and ASCII signs without a space or line break is
shown as `[...]`, because a key could be in it. `session.text` has the whole answer, with secrets replaced.

## Background work

`background=True` returns the session at once, and you keep the prompt. What the agent assigns appears in your
Python session when its code runs. In a function, a background run writes nothing back to the function's variables: its
names are in `session.objects`.

```python
means = pyptr.fake([
    run("dose_means = trial.groupby('dose').response.mean()"),
    "Done.",
])
job = peter("Compute the mean response per dose.", trial, background=True, model=means)
job.wait()
job.status, dose_means.round(2).to_dict()
```

```text
('done', {0: 1.03, 5: 4.33, 10: 3.1})
```

While it runs, `job.objects` holds what its code has made so far, and `pyptr.jobs()` lists sessions, programs and
apps in the background. `job.wait(timeout=60)` stops waiting after a minute and leaves the job running, and so does
Ctrl-C.
`pyptr.wait([a, b])` waits for several and raises for none of them, so read each `status`.

When the agent needs an approval, the status becomes `waiting` and a notice says so. Nothing happens until you
call `job.wait()`, which asks you. A request from a member of a team names the member.

### Steer, listen and cancel

Calling a running session, or `job.steer("...")`, sends a message that the model reads before its next step.
With `follow_up=True` the message waits until the run has ended. `job.cancel()` stops the run. What it did stays,
and `job("Go on")` continues.

```python no-run
job = peter("Compare the models by cross-validation.", trial, background=True)
job.steer("Leave site west out.")
job.steer("Then write the methods sentence.", follow_up=True)
job.cancel()
```

A session made with `run=False` does nothing until you say so. `step()` lets it make one model request and pause,
so you can look at the code and its result before the next one.

```python
steps = pyptr.fake([
    run("center = trial.response.mean()"),
    run("center = trial.response.median()"),
    "The median is 2.1.",
])
careful = peter("Summarize the responses.", trial, run=False, model=steps)
careful.on("tool_end", lambda event: print("ran:", event.data["name"]))
careful.step()
print(careful.status, round(center, 2))
careful.steer("Use the median, one value is wrong.")
careful.wait()
center
```

```text
ran: python
idle 2.82
ran: python
np.float64(2.1)
```

`session.on()` calls your function for an [event](../reference/sessions.md#run-and-wait), here after each tool
call. Use it to log a long run or to notify you when it ends.

## Pipes and forks

A pipe adds a turn, so an analysis reads from left to right. A fork starts a second session from the same
history. Use it to try an alternative while the first line stays as it is.

<figure markdown="span">
  ![Diagram: a session with two turns and a fork that takes its own turn](../assets/figures/pipe-fork.svg#only-light)
  ![Diagram: a session with two turns and a fork that takes its own turn](../assets/figures/pipe-fork.svg#dark)
  <figcaption markdown="span">Each prompt piped into a session adds a turn to it. `session.fork()` starts a second session that reads the names of the first and keeps its own assignments; an object changed in place changes for both.</figcaption>
</figure>

```python
drop = pyptr.fake([run("clean = trial[trial.response < 5]"), "Done."])
ranks = pyptr.fake([run("clean = trial.rank(numeric_only=True)"), "Done."])

line = peter("Drop the outlier into clean.", trial, model=drop)
other = line.fork()
other("Keep it, and take ranks instead.", model=ranks)
line | "Say how many rows are left."
len(clean), len(other.objects["clean"]), line.turns, other.turns
```

```text
(8, 9, 2, 2)
```

The agent of the fork made its own `clean`, and yours is still the first one. `fork(at=1)` starts from the end
of turn 1, and `share=True` lets the fork assign your names. A fork that agent code makes is a sub-agent of the session
that runs the code, so it counts for the limits and the usage of that session.

To go back instead of sideways, use `rewind(-1)`. It restores the objects and files that the last turn changed and
takes the turn out of the conversation; `rewind()` without a number undoes only the last call that changed something.
A rewind also restores the objects that sub-agents changed in place during the call. For a team that you started, rewind
its members, as in `team.members["a"].rewind(-1)`.
`preview=True` just tells what would happen, and `redo()` takes the rewind back.

```python
means = pyptr.fake([run("clean = clean.mean(numeric_only=True)"), "Done."])
line("Overwrite clean with its means.", model=means)
print(len(clean), line.rewind(-1, preview=True).restored)
line.rewind(-1)
len(clean), line.turns
```

```text
2 {'object clean': 'would be restored'}
(8, 2)
```

[Execution model](execution.md#what-can-be-undone) says what undo can and cannot restore.

## Budgets and usage

A budget stops a run that takes more than the task is worth. [Token
efficiency](tokens.md#budgets) explains `budget=`. A team shares one budget. For a limit per member, give an agent `max_turns`, also in model requests, or pass
sessions with a `budget` of their own to `pyptr.parallel()`.

```python
again = pyptr.fake(run("trial.shape"))
limited = pyptr.parallel(
    {
        "short": peter("Check trial.", run=False, budget={"turns": 2}, model=again),
        "normal": peter("Check trial.", run=False, model=pyptr.fake("Nine rows.")),
    }
)
print(limited["short"].status, limited["normal"].status)
print(limited["short"].reason)
```

```text
budget done
The run stopped at its turns budget: 2 of 2 used.
```

`pyptr.usage(team)` adds up the team and its members, `pyptr.usage()` everything in this Python process.

```python
used = pyptr.usage(team)
sorted(used), used["requests"]
```

```text
(['cache_read', 'cache_write', 'cost', 'input', 'models', 'output', 'requests'], 5)
```

A single run over its budget raises `BudgetExceeded`, and the exception's `session` holds what was done. Three
settings limit sub-agents in general: `subagents.max_active` (8 at a time), `subagents.max_depth` (1, so sub-agents
start none of their own) and `max_nested_calls` (20 sub-agent calls in one piece of agent code; System 1 questions do
not count). See [Configuration](configuration.md).

To let several sessions work on one task and keep what helped, use [coaching](harnesses.md). A team's sessions are
[recorded](replay.md) like any other.

## Limits

- **In-place changes are refused by reading the code.** An object changed through another name, by a method that
  pyptr does not know, or inside a function of yours is not noticed. Keep a member that must not change anything
  in `mode="plan"`.
- **A budget is checked between model requests.** The request that crosses the line is still paid for, and a team
  can pass its budget by the requests that were under way.
- **`cancel()` cannot interrupt a call that blocks**, such as `time.sleep()` or a long computation in compiled code,
  in a background session. The run ends when that call returns.
- **`cancel()` acts only on a session that runs.** A member of a team that still waits for its turn starts all the
  same; cancel the team instead.
- **Your own code does not wait for a background job.** Only agent code takes turns, so do not change an object
  that a running job works on.
- **A background job whose code stops halfway for an approval holds up other agent code.** Answer it with
  `job.wait()` before you start another run. If you have started one already, Ctrl-C gives the prompt back.
- **A message sent just as a run ends** may arrive too late. It then waits for your next call.
- **`peter.aio()` shows nothing while it works.** Use `peter.stream()`, or listen with `run=False` and `session.on()`.
- **The report of a member to a continuing team is cut** at 2,000 tokens, and all reports together at 20,000. Keep long
  results as values or objects.
- **Random numbers of a member repeat when you run the script again**, if it sets a seed before the call. The
  exception is a member that is the first to import NumPy, so import it yourself.
- Background sessions, programs and apps end with the Python process.
