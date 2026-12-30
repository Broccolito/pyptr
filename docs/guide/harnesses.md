---
title: "Harnesses and coaching"
description: "Build your own peter and let it improve itself on your task."
---

# Harnesses and coaching

`peter()` wraps a language model in instructions, tools, permission checks, budgets and undo. That
wrapping is called a *harness*. A harness of your own helps when you give Peter the same kind of task
again and again: it fixes the arguments you always pass, says what to know about your data, asks for a
check before the agent stops, and holds hard rules for the task.

Two functions make one, and both return a harness that you call exactly like `peter()`:

- `pyptr.tailor()` builds a harness from parts you write. It calls no model and returns at once.
- `pyptr.coach()` improves a harness on your task. Models propose new guidance from runs of the task,
  and code keeps a proposal only when a new run passes the checks. It takes minutes with a real model.

The model itself never changes. What improves is text and rules that you can read, edit and share.

The examples run offline: `pyptr.fake()` is a scripted model that stands for a
[configured one](models.md).

## Tailor a harness by hand

This survey codes a missing age as -9. A harness can carry that knowledge, protect the raw data and ask
for the result to be saved:

```python
import pandas as pd
import pyptr
from pyptr import peter

survey_peter = pyptr.tailor(
    peter,
    mode="auto",
    note="An age of -9 means missing. Leave it out of every summary, "
    "and report how many.",
    skills=[
        {
            "name": "survey-codes",
            "description": "How this survey codes sites and missing values.",
            "text": "Sites A and B are clinics, C is a mobile unit. "
            "Count the -9 codes per site first.",
        }
    ],
    review="Read the saved table again and compare it with the task.",
    rules={
        "never": [{"rule": "write(data/raw/**)", "why": "The raw data are read-only."}],
        "require": [
            {
                "id": "save-table",
                "any": "python(fn:to_csv)",
                "text": "Save the final table with to_csv().",
            }
        ],
    },
)
survey_peter
```

```text
<Harness e6f099eac315>
fixed: mode='auto'
your rules: 1 never, 1 require
coaching: note of 79 characters; skills survey-codes; review once
```

Each part has its own job:

| Part | What it does | Limits |
|---|---|---|
| Fixed arguments | Options of `peter()` for every call: `mode`, `model`, `tools`, `budget`, `system` and the rest | Not the prompt or the session |
| `note` | Guidance in the system prompt of every call | 8,000 characters |
| `skills` | Guides that the agent opens when it needs them; the prompt holds only name and description. A name instead of a dict loads an installed [skill](skills-plugins.md). | 64 KiB together |
| `review` | A text that is sent when the agent is about to finish, so that it looks again | 2,000 characters, one or two rounds |
| `rules` | Your hard rules, below | 8 `never`, 4 `require` |

### Rules

A `never` rule refuses a matching action in every mode, `yolo` included, and in every sub-agent. The
agent reads the refusal with your reason. It uses the [permission rules](security.md): `write(data/raw/**)`
for files, `python(fn:NAME)` for functions, `python(category:net)` for a kind of action, `sh(git push*)`,
`sql(DROP)`, `net(HOST)` or `mcp(SERVER.TOOL)`. A rule about files looks at the real path when the file is
opened, so a path that the code computes does not slip past it, except for files that compiled code opens
(Polars, PyArrow, DuckDB, HDF5, and pandas when it writes Parquet) and what another program writes: see
[What the check cannot see](security.md#not-a-sandbox). A rule about a function reads the code before it
runs, and misses a function whose name the code puts together from pieces.

```python
import os


def runs(code):
    return {"name": "python", "args": {"code": code}}


os.makedirs("data/raw")
careless = pyptr.fake(
    [
        runs("open('data/ra' + 'w/survey.csv', 'w').write('age')"),
        "I could not write there.",
    ]
)
survey_peter("Overwrite the raw file.", mode="yolo", model=careless)
print(os.listdir("data/raw"))
refusal = careless.requests[1].messages[-1].text  # what the agent reads
print("The raw data are read-only." in refusal)
```

```text
[]
True
```

A `require` rule names something that must happen before the agent finishes. Give `any`, one or more
`python(...)` rules, or `made`, which is `"plot"` or `"file:results/**"`; `contains` adds a text that the
code must hold. When the agent is about to finish without it, pyptr sends `text`. Name a method alone,
as in `python(fn:to_csv)`, and it counts on any object. A requirement cannot be an action that deletes or
starts a program.

Reminders and reviews together are sent at most twice in one run. None is sent in a call with `returns=`,
or once you, the mode or one of your rules has refused an action. A run that still lacks a requirement ends
with a notice that names its `id`. Treat `require` as a reminder and a report, not as proof that the
step was done well.

### Call and change it

Call it with a prompt and data, as you would call `peter()`:

```python
survey = pd.DataFrame(
    {"site": ["A", "A", "B", "B", "C"], "age": [34, -9, 51, 45, 62]}
)

model = pyptr.fake(
    [
        runs("ages = survey[survey.age != -9].groupby('site').age.mean()\nages"),
        "Mean ages: A 34, B 48, C 62. One age is missing.",
        runs("ages.to_csv('ages.csv')\npd.read_csv('ages.csv')"),
        "Saved in ages.csv; the table matches the task.",
    ]
)
session = survey_peter("Tabulate the mean age by site.", survey, model=model)
print(session.text)
print(model.requests[2].messages[-1].text)
ages.to_dict()
```

```text
Saved in ages.csv; the table matches the task.
Extension harness sent this note (not from the user): Save the final table with to_csv().

Read the saved table again and compare it with the task.
{'A': 34.0, 'B': 48.0, 'C': 62.0}
```

The agent stopped after its first answer; the harness reminded it of the missing file and asked for the
review, and only then the run ended.

Everything else is as with `peter()`: the session it returns, pipes from it, `ns=`, `pyptr.last()` and
recording. An argument of the call wins over a fixed one, except that `tools`, `skills` and `plugins` add
to it. `survey_peter(session, "...")` goes on with a session, also one that plain `peter` started.
`survey_peter.stream()` and `survey_peter.aio()` match those of `peter`.

A harness is read-only. Read it with `.args`, `.rules`, `.coaching`, `.history` and `.id`, and make a new
one to change it. What you do not name stays:

```python
quick_peter = pyptr.tailor(survey_peter, mode="edits", review="", skills=[])
quick_peter
```

```text
<Harness 9481f20fef74>
fixed: mode='edits'
your rules: 1 never, 1 require
coaching: note of 79 characters
```

`None` drops a fixed argument, as in `mode=None`; `note=""`, `review=""`, `skills=[]` and `rules={}` drop
their part.

## Coach Peter on your task

You know the pitfalls of your data only after an agent has met them. `pyptr.coach()` turns that around:
it runs your task, lets a model study the run and write the guidance, and tests the guidance on a new run.
Code, not a model, decides whether it is kept.

One call with the default settings has five steps:

1. **Try.** The starting harness does your task once.
2. **Propose.** Two coaches read that run. One looks at how the agent worked: steps, tools, checks. The
   other adds what an expert in the subject knows. They only write guidance; they have no tools.
3. **Probe.** Each proposal that changes something does the task once.
4. **Compose.** A third coach compares the runs and keeps the changes that visibly helped.
5. **Final try.** The composed guidance does the task once more, and code compares it with the start.

<figure markdown="span">
![Flow diagram: one pyptr.coach() call](../assets/figures/coach-loop.svg#only-light)
![Flow diagram: one pyptr.coach() call](../assets/figures/coach-loop.svg#dark)
<figcaption>One coaching call. Two coaches read the first run and propose coaching, each proposal does the task once, the composer keeps what visibly helped, and code decides whether the final run's coaching is kept. The result is a harness, so it can be coached again.</figcaption>
</figure>

Here the scripted agent averages the -9 codes until its instructions mention them, and the scripted coach
notices. The four runs of the task are real: each starts a Python process of its own.

```python
import json

survey = pd.DataFrame({"age": [34, 51, -9, 28, 45, -9, 62, 39]})
want = survey.age[survey.age > 0].mean()


def agent(request):
    if request.messages[-1].role == "tool":
        return "The mean age is in mean_age."
    ages = "survey.age[survey.age != -9]" if "-9 means" in request.system else "survey.age"
    return runs(f"mean_age = float({ages}.mean())")


coaches = pyptr.fake(
    json.dumps(
        {
            "note": "An age of -9 means missing. Leave it out of every summary.",
            "notes": "start1 averaged the -9 codes, so its mean is too low.",
        }
    )
)

start = pyptr.tailor(peter, mode="auto", model=pyptr.fake(agent))
mean_peter = pyptr.coach(
    "Store the mean age as mean_age.",
    survey,
    harness=start,
    check=lambda run: abs(run.objects["mean_age"] - want) < 0.01,
    coach=coaches,
)
for run in mean_peter.history[-1]["runs"]:
    print(run["label"], run["score"])
print(mean_peter.history[-1]["decision"], "-", mean_peter.history[-1]["reason"])
print(mean_peter.coaching["note"])
```

```text
start1 0.0
procedure1-run 1.0
domain1-run 1.0
final1 1.0
kept - final1 scored 1, before 0
An age of -9 means missing. Leave it out of every summary.
```

The new harness carries the guidance to the next data set:

```python
survey = pd.DataFrame({"age": [40, -9, 50]})
mean_peter("Store the mean age as mean_age.", survey)
mean_age
```

```text
45.0
```

With real models, only the models differ. Without `coach=`, the model of the harness also coaches:

```python no-run
mean_peter = pyptr.coach(
    "Store the mean age as mean_age.",
    survey,
    harness=pyptr.tailor(peter, mode="auto", model="sonnet"),
    check=lambda run: abs(run.objects["mean_age"] - want) < 0.01,
    coach="opus",
    budget={"cost": 2},
)
```

### Write a check

`check=` is where you say what a good result is. Use a small data set whose answer you know. The function
gets one finished run and answers `True`, `False` or a number, more being better:

| In the check | What it is |
|---|---|
| `run.objects["name"]` | What the run made, by name. NumPy arrays and pandas tables arrive as they were (extension types change, see [Limits](#limits)); other objects arrive as their description. |
| `run.value` | What the agent returned with `peter.ret()` |
| `run.text` | The answer |
| `run.files["ages.csv"]` | The text of a file that the run wrote, or its size |
| `run.turns`, `run.risk`, `run.refused` | How many model requests it took, its riskiest action from 0 to 4, and what was refused |

The function runs in your own process, and no coach sees it. A check that raises an error counts as not
passed. A number tells good from better, which `True` cannot: when every starting run passes a yes or no
check and the harness has no coaching yet, there is nothing to improve and no coach is asked. When it has
coaching, coaches may still shorten it. `check=` can also be a sentence, which a
[System 1 model](system-one.md) judges.

Without `check=` a call can only see that a run finished and delivered something, and new guidance that
does as much is kept. pyptr says so before it starts.

### Why a change must pass

A model that writes instructions for a model can sound right and make things worse. So a revision is kept
only when its final run

- finished, and met every `require` rule;
- delivered every kind of result that the starting runs did: a value, objects, files or text;
- took no riskier action than the starting runs, or none above level 2, which is a change inside the
  run's own folder;
- scored higher than the best starting run, or, when the check says only `True` or `False`, passed more
  often than the starting runs did; or did as well with shorter guidance.

Otherwise you get the harness you started from. Either way `.history` has a new entry with every run, its
score, the coaches' notes, the decision and the reason, so a harness tells how it came to be. The kept
guidance is printed in full.

Kept means that one run passed your check on this data. Runs differ by chance, and the best of `k`
attempts looks better than it is. So it does not show that the harness is better on new data: nobody has
measured that. Read the guidance before you rely on it or share it. A model wrote it,
and it can hold facts from your data.

### Coach the result again

The result is a harness, so the next call can start from it, on the same task or on the next one:

```python no-run
trend_peter = pyptr.coach(
    "Store the slope of age on year as slope.",
    survey_years,
    harness=mean_peter,
    check=lambda run: abs(run.objects["slope"] - 0.31) < 0.01,
)
```

This is recursive self-improvement in a narrow sense: only guidance and coaching rules change, and only
when code finds a run that passes. Each call must fit the new task and may shorten or replace what an
earlier one wrote, so keep a file of each version. `rounds=3` repeats the steps within one call, each
time from the best harness so far.

To protect a part, name it in `keep=`: with `keep=["rules", "review"]` the coaches change only the note and
the skills. Your own `rules` and the fixed arguments are never changed. Coaches write coaching rules of
their own, in `.coaching["rules"]`, which can only refuse or remind, as yours do.

### Parallel or sequential

`k` sets how many attempts a round makes, from 1 to 5, and `strategy` how they relate:

- `"parallel"`, the default: `k` pairs of coaches work at once, and `k` composers each see their own
  pair's proposals and runs.
- `"sequential"`: the attempts run one after another. Each starts from the guidance composed before it and
  sees everything that was tried.

Code takes the best final run, and the shorter guidance when two score the same. `focus=` changes what the
coaches look at: `"procedure"`, `"domain"`, or your own words, such as
`focus=["procedure", "units and conversions"]`. Only the procedure coach may propose rules.

### Cost

| | Default call | In general |
|---|---|---|
| Runs of your task | up to 4 | `k`, and up to `k * (1 + number of focuses)` for each round |
| Requests to the coach | about 3 | `k * (1 + number of focuses)` for each round |

A coach whose reply cannot be used gets one more try. pyptr prints the count before it starts and asks once
for consent to send data to each provider. `budget={"cost": 2}` limits the whole call; a budget fixed in
the harness limits each run. Runs that go on side by side can each use what is left, so a call can end a
little above its limit. A run is stopped after an hour. Ctrl-C ends the call and returns the best harness
so far.

### Where the runs happen

Every run is a Python process of its own, in an empty temporary folder, with copies of the objects you
pass and of the tools, hooks, policies and providers that you added to pyptr. It cannot change your
Python session. It does not see the rest of your namespace or your project folder, so pass data as objects and
install what the task needs first. Of a project you [trust](configuration.md#trust-a-project) it gets the instruction files,
skills and plugins.

Nobody can approve anything there. A run that needs an approval ends as blocked, so most tasks need
`mode="auto"` in the harness. A fence also refuses writing outside the run's folder, installing packages
and starting shells or interpreters. Of the programs in a shell command, only those that just read or copy may
name a path outside that folder.

The sessions of the runs and the replies of the coaches are kept in `.pyptr/sessions/`, in the folder that
`.history[-1]["sessions"]` names. Open `final1.ipynb` there to see what the kept run did.

## Coach on a Claude Code or Codex plan

Coaching also works with a signed-in Claude Code or Codex. Name the route for the runs, the coaches or
both:

```python no-run
plan_peter = pyptr.coach(
    "Store the mean age as mean_age.",
    survey,
    harness=pyptr.tailor(peter, mode="auto", model="claude-code"),
    check=lambda run: abs(run.objects["mean_age"] - want) < 0.01,
    coach="codex",
)
```

At most two sessions of a plan run at once. They use the plan's 5-hour and weekly limits, which your other
use shares, and pyptr estimates the tokens of the whole call after the starting runs. When a limit is
reached, or the plan starts to charge paid credits, the call starts nothing new and returns the best
harness so far with the decision `stopped`.

## Save and share

A harness is one YAML file that people can read, review and keep in Git:

```python
path = survey_peter.save("survey.harness.yaml")
print(path.read_text())
```

```text
pyptr: 0.1.0
args:
  mode: auto
rules:
  never:
  - rule: write(data/raw/**)
    why: The raw data are read-only.
  require:
  - id: save-table
    any:
    - python(fn:to_csv)
    text: Save the final table with to_csv().
coaching:
  note: An age of -9 means missing. Leave it out of every summary, and report how many.
  skills:
  - name: survey-codes
    description: How this survey codes sites and missing values.
    text: Sites A and B are clinics, C is a mobile unit. Count the -9 codes per site first.
  review:
    text: Read the saved table again and compare it with the task.
    rounds: 1
  rules: null
```

`pyptr.tailor()` takes the path and gives back the same harness, with its history:

```python
pyptr.tailor("survey.harness.yaml").id == survey_peter.id
```

```text
True
```

A file cannot hold an object such as a function, a tool or a provider among the fixed arguments; the error
says how to save without it. Name models and tools by text when a harness is to be shared.

Treat a harness from somebody else like a script from them: it changes what the agent is told. A file
inside a project is loaded only when you [trust](configuration.md#trust-a-project) the project, unless this Python process
wrote it. Loading shows the fixed arguments that load code or loosen checks, such as `plugins`, `system` or
`mode="yolo"`. `.id` stands for the content, so two people can tell whether they use the same harness.

## Safety

- A harness runs on `peter`, with its permission checks, secret guards, budgets and undo. Its rules reach
  every sub-agent.
- Rules and coaching never loosen a check. A `never` rule only refuses, and any refusal wins. Only your own
  fixed arguments, such as `mode="yolo"` or `plugins`, can loosen checks or load code.
- Coaches have no tools: they read the runs and write text. Guidance is checked whenever a harness is made,
  loaded or called: hidden characters, pyptr's own tags and imitated user messages are refused.
- The agent cannot build, load or coach a harness from its own code unless you approve it.
- A separate process is not a sandbox. The fence is a policy inside the run, and a run in `auto` mode can
  still use the network. A path that a shell command computes, or that stands inside the program text of
  `sed`, [is not seen](security.md#not-a-sandbox).

## Record coaching

Calls of a harness and of `pyptr.coach()` are [recorded](replay.md#harness-and-coaching-calls) like calls
of `peter()`. Put `pyptr.record("coaching.ipynb")` at the top of the script: the first run coaches, and
every later run gets the same harness back at once, with no model, no key and no new process.

A recording of `coach()` holds the guidance, the scores and the notes, not your data, your check or the
transcripts. A call that was stopped is not recorded.

## Limits

- How much coaching helps, on which tasks and with which `k`, has not been measured. Compare the harness
  with plain `peter` on data that it was not coached on.
- A `never` rule about a function reads code, and code can hide a call. Protect files with `write(...)`,
  which sees the real path, except where [compiled code or another program](security.md#not-a-sandbox)
  writes. Make data that must not change read-only in the file system as well.
- Objects of your own classes reach a run when pickle, or pyptr for things defined in a notebook, can send
  them. An open connection or a lock cannot be sent, and the error names it. This holds for every
  tool, hook, policy and provider that you added, also for one that the task does not use.
- pandas extension types change on the way back: `Int64` with missing values arrives as floats, categories as
  their plain values, and times with a time zone as their description.
- A value of more than 100,000 items, where each cell of a text column counts, arrives as its description. When
  all results of a run together are over about 12 MB, the largest arrive only as `(too large)`. Return a small
  result to check.
- The key of the runs' provider is in the environment of each run, because the run needs it. Sub-agents on
  another provider work only with a key that [setup](models.md) stored.
- The `.id` holds only the name of a function among the fixed arguments: a tool whose body you edit gives
  the same id, and recorded answers still match.

See [`tailor`, `coach` and `Harness`](../reference/harnesses.md) for every argument.
