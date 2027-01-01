---
title: "Execution model"
description: "What one turn does, and where objects live."
---

# Execution model

Peter runs inside your Python process. The model itself runs elsewhere, at a provider or in Ollama, and
never touches your objects: it asks for Python code to be run, pyptr runs that code on your objects, and
the model reads what came back. This page follows one turn and says what is shared, what is
copied, what is sent and what is kept.

## One turn

<figure markdown="span">
![Sequence diagram: one turn between the Python session and the model](../assets/figures/one-turn.svg#only-light)
![Sequence diagram: one turn between the Python session and the model](../assets/figures/one-turn.svg#dark)
<figcaption>One turn, read from the top. The model receives the prompt and a description of your objects and
asks for a tool; the call passes the permission check, its Python code runs on the objects in your session, and
the result goes back with the next request, until the model answers.</figcaption>
</figure>

A call to `peter()` is one turn of a session. Within it, each request to the model carries the
conversation so far, and each reply is either an answer or a request for tools:

1. pyptr sends your prompt, a short description of your objects, and the list of tools.
2. The model asks for a tool, nearly always `python` with some code.
3. The [permission check](security.md) reads the code. It may run it, ask you, or refuse.
4. The code runs in your process, and its output goes back to the model.
5. Steps 2 to 4 repeat until the model answers without asking for a tool.

The model has one general tool because Python is already a good interface to data. A model that writes
`cars.groupby("cyl").mpg.mean()` needs no special tool for grouping, and the code it wrote is a record
that you can read and [run again](replay.md).

The examples on this page run without a key. `scripted()` stands in for a model: it asks for the code it
was given, then says "Done." The code runs exactly as a real model's would. With a real model, leave
`model=` out and write a prompt that says what you want.

```python
import pandas as pd

import pyptr
from pyptr import peter


def scripted(*codes):
    """A model that runs these pieces of code, one per request."""
    calls = [{"name": "python", "args": {"code": code}} for code in codes]
    return pyptr.fake([*calls, "Done."])


def seen(session):
    """What the model read after its code had run."""
    results = [m.text for m in session.messages if m.role == "tool"]
    return "\n".join(results)


cars = pd.DataFrame(
    {"wt": [2.6, 2.9, 3.4, 3.6, 4.1], "mpg": [21.0, 22.8, 18.7, 14.3, 13.3]}
)

session = peter(
    "How strongly does weight relate to mileage?",
    cars,
    model=scripted("r = cars.wt.corr(cars.mpg)\nprint(round(r, 2))"),
)
print(seen(session))
print(session.text)
```

```text
-0.91
[Names added: r]
Done.
```

## Where objects live

Agent code runs in the namespace of the caller. At the top level of a script, a module, the interpreter
or a notebook, that is your own namespace: the model used `cars` by its name, and `r` is now an ordinary
variable of yours. No file was written, no table was serialized, and a frame of 20 GB would have been
used just as directly.

```python
print(round(r**2, 2))
```

```text
0.82
```

These are the same objects, not copies. A fitted model, an open database connection or a large array
stays usable between turns, and an object the agent makes is the one you would have made at the prompt,
with the same class and the same size. The cost of this is that a change in place is a change to your
data. [Undo](#what-can-be-undone) covers the common cases, and `mode="plan"` or `mode="manual"` keeps
you in control of the rest.

```python
address = id(cars)
code = "cars['kml'] = cars.mpg * 0.425"
session = peter("Add kilometers per liter.", cars, model=scripted(code))
print(seen(session))
print(id(cars) == address, "kml" in cars)
```

```text
[Names changed: cars]
True True
```

### Inside a function

A function that calls `peter()` keeps its scope, so an analysis helper has no hidden effects on the
module around it. The code reads the function's variables and the module's. A variable that the function
already has is rebound when the agent assigns it; a new name is not added to the function, and a module
variable is never rebound. Everything the agent assigned is in `session.objects`.
With `background=True` the function goes on meanwhile, so its variables are not rebound; read `session.objects`.

```python
total = "of the module"


def summarize(values):
    total = 0
    code = "total = sum(values)\nmean = total / len(values)"
    session = peter("Sum the values.", model=scripted(code))
    return total, session.objects


print(summarize([2, 4, 9]))
print(total)
```

```text
(15, {'mean': 5.0, 'total': 15})
of the module
```

### In a namespace of its own

`ns=` takes a dict to run in instead. Use it to keep a trial analysis apart from your variables, or to give
the agent only the objects it needs. The dict is the only thing kept apart: the process, the files and the
objects you put in it are still shared.

```python
trial = {"cars": cars.copy()}
peter("Drop the heavy cars.", ns=trial, model=scripted("cars = cars[cars.wt < 3.5]"))
len(trial["cars"]), len(cars)
```

```text
(3, 5)
```

A sub-agent, a [team member](teams.md) and a fork read the names of their parent and keep their own
assignments. There is only one of each object, so one that a sub-agent or a fork changes in place changes
for everybody. In a team, whose members work side by side, pyptr [refuses such
changes](teams.md#what-each-member-sees).

## What the model is shown

The model sees text about your objects, never the objects. A short description is enough to write
correct code, it costs few tokens, and most of your data stays where it is. The first request of a session
describes:

- the objects you passed, in up to 150 tokens each by default: class, shape, size, columns with their
  types and ranges, and the first rows;
- the other objects of the namespace: name, class, shape and size of the twelve largest, and a count of the
  rest by class; names that begin with `_` are left out;
- the date, platform, working directory and installed packages, the skills, agents and MCP tools it may use, and
  your instruction files.

`pyptr.describe()` returns the text for one object, and [Token efficiency](tokens.md#object-descriptions) says how it is
made:

```python
print(pyptr.describe(cars[["wt", "mpg"]]))
```

```text
DataFrame 5 x 2, 212 B
  wt float64: 2.6 to 4.1, median 3.4
  mpg float64: 13.3 to 22.8, median 18.7
    wt   mpg
0  2.6  21.0
1  2.9  22.8
2  3.4  18.7
```

Later prompts carry only what changed since: names that were added, changed or removed and, in a notebook or at the
Python prompt, the statements you ran yourself in between. Anything else the model learns by running code, so a value
that the code prints is a value you send. `pyptr.prompt("...", cars)` shows a whole first request without sending it,
and [Security and privacy](security.md#data-sent-to-providers) lists what leaves your computer.

Two settings say less. `context="names"` gives only the names of objects, and `context="none"` leaves them
out altogether, those you passed included. The rest of the request stays, and code can still use and print the
objects.

### Sizes and samples

A description never changes an object and does not scan all of a large one, and pyptr sends no query for it. An object
in a list or a table can be shown by its own `repr()`. A collection of a package that pyptr does not know, which may have
to load its rows for that, is shown by its class name only; but pandas prints the first three rows of a `DataFrame`
itself, such a collection included. A range that comes from a sample says "about", and so does a size that was estimated.
A view is reported with the size of what it shows and not of the memory behind it:

```python
import numpy as np

signal = np.zeros((1000, 1000))
window = signal[:10]
print(pyptr.describe(signal).splitlines()[0])
print(pyptr.describe(window).splitlines()[0])
```

```text
ndarray 1,000 x 1,000, 8.0 MB, float64
ndarray 10 x 1,000, 80 KB, float64
```

## How results come back

The result of a call is what a notebook cell would show, followed by what the call did to your objects.

| The code | The model reads |
|---|---|
| prints, logs, warns, or starts a program that prints | the text, in the order it came |
| ends in an expression | its value; a final `;` hides it |
| raises | the traceback from the agent's own code on, and how many statements had run |
| draws with matplotlib | each figure as an image, at most 3 per call; `peter.plot(4)` shows the next |
| returns more than about 4,000 tokens | its start and its end, and the call that reads all of it |
| adds, changes or removes names | one line that lists them |
| changes the folder, environment variables, or options of pandas, NumPy or matplotlib | one line for each |

Statements run in order and stop at the first error, as in a cell. What ran before stays, which the model is
told, so that it can go on from there and not start again:

```python
session = peter(
    "Compare the horsepower of heavy cars.",
    model=scripted("heavy = cars[cars.wt > 3]\npower = heavy['hp']\npower.mean()"),
)
print("\n".join(seen(session).splitlines()[-3:]))
```

```text
KeyError: 'hp'
[Error; 1 of 3 statements completed.]
[Names added: heavy (DataFrame 3 x 3)]
```

A syntax error runs nothing. An error in agent code does not raise in yours: the model reads it and usually
corrects itself. `peter()` raises when the run itself cannot go on, such as when a
[budget](tokens.md#budgets) is spent.

Figures are drawn off screen and closed when the call ends. Your own open figures and your matplotlib
backend are left alone. An image larger than providers accept (2,000 pixels a side, about 3.5 MB) is made
smaller for the model with Pillow, and left out with a note when Pillow is not installed. The recording keeps
the original.

`session.value` carries an object back to you: the agent calls `peter.ret(x)`, and you get `x` itself, not a
description of it. With [`returns=`](#ask-for-a-type) you can ask for a type.

```python
code = "peter.ret(np.polyfit(cars.wt, cars.mpg, 1))"
fit = peter("Fit a line and return it.", model=scripted(code)).value
fit.round(2)
```

```text
array([-6.36, 39.12])
```

### Ask for a type

`returns=` names the type that `session.value` must have, so that code after the call can rely on it. `peter.ret()`
checks the value and refuses one that does not fit; the model reads the reason and tries again.

```python
from typing import TypedDict


class Line(TypedDict):
    slope: float
    intercept: float


code = """
slope, intercept = np.polyfit(cars.wt, cars.mpg, 1).round(2).tolist()
peter.ret({"slope": slope, "intercept": intercept})
"""
session = peter("Fit mpg on wt.", cars, model=scripted(code), returns=Line)
session.value
```

```text
{'slope': -6.36, 'intercept': 39.12}
```

A type is a class such as `float` or `pd.DataFrame`, a container with its elements such as `list[str]`, a union, a
`Literal`, a `TypedDict` or a dataclass. The value is checked, never converted. A model that gives no fitting value is
reminded once. The run then ends as usual with a warning and `session.value` is `None`, so test for that before you go on.

`value` is the object last passed to `peter.ret()`. A call with `returns=` starts with `value` None, so a value you read
after it is its own.

## What the session retains

| Interface | Holds |
|---|---|
| your variables | the live objects, changed or created by the agent |
| `session.objects` | the names the agent assigned, with their objects |
| `session.value` | the object the agent returned with `peter.ret()` |
| `session.text`, `session.messages` | the answer, and the whole conversation |
| `session.status` | `done`, or what ended the run, such as `aborted`, `blocked` or `error` |
| `session.usage` | one row per model request, with tokens and cost |
| `session.checkpoints` | what is needed to undo recent calls |
| `session.file` | the conversation as JSON lines, in `.pyptr/sessions/` |
| `session.notebook` | the prompts, code and outputs as a notebook |

The two files are written as the session goes, and the values of variables are in neither. That is on
purpose: a table can be large or private, and a stored copy says nothing about where it came from. What is kept
is the code, so an analysis can be [replayed](replay.md) on the same inputs and give the same objects without a
model. `pyptr.resume()` brings back the conversation of an earlier session. To have the objects as well, [replay
its notebook](replay.md#come-back-after-a-restart), or save what was expensive to compute.

## Interruption and time limits

Ctrl-C stops the model or the code, whichever is running. The stop button of a notebook [pauses the run
first](jupyter.md#pause-steer-or-stop) and lets you continue, steer or stop. A stop waits until a hook or the
display has finished with a piece of output; a second Ctrl-C does not wait. After a stop the session is `aborted`
and `KeyboardInterrupt` reaches your code. Names that were already assigned stay, the call can be undone, and
`pyptr.last()` returns the session, which you can call again to go on. Shown or printed, it begins with a line that says
how the turn ended; an answer below that line is from an earlier turn.

`timeout=60` limits each piece of agent code to 60 seconds. Without it there is no limit while you are there
to press Ctrl-C, and one hour when nobody is. Code that takes longer belongs in a program of its own, which
`peter.bg()` starts and follows while the conversation goes on.

## What can be undone

`session.rewind()` takes back the last call that changed something, and `session.rewind(-1)` the last turn.
Before each call pyptr keeps the old bindings of names, copies the objects the code may change in place,
and keeps the files it writes. It copies nothing else, so a call that only reads costs almost nothing.

```python
code = "cars['mpg'] = cars.mpg.astype(int)\ndone = True"
session = peter("Convert mileage to integers.", cars, model=scripted(code))
print(session.rewind(preview=True))
session.rewind()
print(cars.mpg.tolist(), "done" in globals())
```

```text
object cars: would be restored
object done: would be removed
[21.0, 22.8, 18.7, 14.3, 13.3] False
```

`session.redo()` takes the rewind back. A change you made after the call is a conflict: the report names it and your
version stays, unless you pass `force=True`. This holds for objects that the call made, too. A change deep inside such a
new object, such as in a dict within a dict, is not noticed. Of a large one, such as a column above 1 MB or a list of
more than 1,000 items, only a sample is compared, so one changed value can be missed: the report says so, and
`session.redo()` brings that version back. Of a file, only the size, the time and the mode are compared. After a rewind
that left something, call `session.redo()` first and then `session.rewind(force=True)`. When Python was killed during a
call, the resumed session still has the old content of its files: `session.rewind(-1, force=True)` puts it back.

In a function, `rewind()` and `redo()` also change the function's variables when that function calls them. A variable
that the agent gave its first value cannot be removed, and the report says so.

Undo covers lists, dicts, sets, NumPy arrays, pandas and polars objects, torch tensors, instances of ordinary
classes, and files up to 100 MB. If the code changed the working folder, a rewind changes back to the old one. Undo does
not cover the following, and the report or the approval question names the ones it can see:

- an object larger than 100 MB that is changed in place, unless the setting `undo.capture_max` allows it;
- sparse torch tensors;
- iterators, open files, connections and other objects whose state is in compiled code: an iterator that was used up or
  a file that was read stays moved on, and the report may not name it;
- new files that appeared in the project while a command or compiled code ran, unless the command names them or the new
  folder that they are in: they are named and not removed, because another program may have made them. So after
  `mv raw archive`, where `archive` was there before, a rewind brings `raw` back and `archive/raw` stays too;
- new files that Python code makes in the temporary folder or in a cache folder such as `~/.cache`: they stay, and the
  report does not name them;
- an existing database file that is changed, or that a command deletes or moves, and files that may hold secrets: they
  are not put back;
- the other names of a file that has several (hard links): when the code writes through one name, the old content does
  not come back under the others, and the report may not name them;
- files that a command changes without naming them or their folder (the home folder and the temporary folder do not
  count), and what comes after the first 1,000 files of the folders that it names; the report may not name them in a
  project of more than 5,000 files, nor, as with a database, when the new content has the size and the time of the old;
- files that compiled code (Polars, PyArrow, DuckDB, HDF5) or another program writes outside the project, unless their path
  stands in the code of the call; the report does not name them;
- environment variables, package options and the random state;
- what happened outside: a request that was sent, a commit that was pushed, a program that runs.

A rewind does not delete what may be the only copy of a file. When a call lost a file that undo cannot put back, the
files that this call and earlier ones made stay, also with `force=True`, and so do those they wrote over with what may
be its content. When a file stays because you changed it after the call, a file that the call made or wrote over, and
that only now has its old size, stays too; an archive of it, or a copy that an earlier call made, is not recognized. The
new files of a call and of earlier calls also stay when undo cannot tell whether a file was lost: after a command that
names the home folder, the temporary folder, a folder above the project (as `cd .. && make` does) or more than 1,000
files outside it, and after any command or compiled code in a project of more than 5,000 files or in a session without a
project, such as one started in the home folder. A command that only looks, such as `ls .. > files.txt`, takes nothing
away and does not count. A new file that is older than the call stays too, because it came from elsewhere. The report
says `kept` for each of them: look into it, then move or delete it yourself.

A folder that a command names is put back as it was, also where another program changed a file in it during the call. A
command that only names the whole project, such as `ruff format .`, is different: the files that it changed stay, and
`session.redo()` and then `session.rewind(force=True)` puts them back.

Undo holds a reference to the arrays that a call may change, so NumPy refuses `a.resize(n)` in agent code.
`a.resize(n, refcheck=False)` and `np.resize(a, n)` work.

The last 20 turns are kept, in up to 1 GB of memory. The last call is always kept, also when it holds more: an
object that the agent deletes stays in memory until its next call that changes something. Teach undo about a class of your own with
[`pyptr.preimage`](extending.md#undo-for-your-own-objects). Undo is a convenience. Version control and backups remain
the safety net.

## Threads, async and permissions

One piece of agent code runs at a time in a process. Your objects have no locks, and two agents that change one
table at the same moment would leave it in a state that neither intended. What takes the time is waiting for
models, and that does run at once: sessions started with `parallel=`, `agents=` or `background=True` overlap
their requests and take turns with their code. For heavy computation, let the code use threads, processes with
functions from a `.py` file, or programs started with `peter.bg()`. Unless Python forks, another process cannot
run a function that was defined in the session, and a `multiprocessing.Pool` given one never returns. Each worker
process then also imports your script, so a script needs `if __name__ == "__main__":`; without it the code gets an
error that says so.

- **Threads that the code starts** print into the same result and pass the same permission check.
- **`await` at the top level** of agent code works, as in a notebook. Where an event loop runs already, as in Jupyter,
  such code runs on another thread, so an object bound to its thread, such as a `sqlite3` connection, needs a call
  without `await`.
- **`await peter.aio(...)`** calls Peter from async code and leaves your event loop free.
- **`background=True`** returns at once. When the run needs an approval, its status is `waiting` until
  `session.wait()` shows you the question.

```python
code = """
import asyncio

async def load(sample):
    await asyncio.sleep(0)
    return sample * 2

await asyncio.gather(load(1), load(2))
"""
print(seen(peter("Load both samples.", model=scripted(code))).splitlines()[0])
```

```text
[2, 4]
```

A sub-agent has at most the permissions of its parent, and its questions come to you with its name. See
[Security and privacy](security.md) for what each mode asks.

## In a notebook

In Jupyter the namespace is that of the kernel, so every cell sees what the agent made. The answer appears
while it is written, questions appear in the cell's input box, and the stop button pauses the run. A cell
that a kernel runs without a person, as `nbconvert` does, has nobody to ask. `clear_output()` in agent code does
nothing, and an update of a display handle replaces the earlier output. See [Jupyter](jupyter.md).

## Limits

- **It is your process.** Code that exhausts memory or crashes a compiled extension takes your
  Python session with it. Save what you cannot afford to lose.
- **Compiled code cannot be stopped halfway.** Ctrl-C and time limits act when it returns to Python.
- **Some output is not captured:** text that a C library or `os.write()` sends to the terminal, and what
  processes started by `multiprocessing` print.
- **A change of your own code can count as the agent's.** What another thread of yours
  changes while the agent's code runs can be listed in `session.objects` too.
- **A change can go unnoticed.** Arrays above 1 MB are compared by a sample, and of a list or a dict only
  which items it holds. A single value changed by a helper function deep inside may not be reported to the model.
- **The random state is yours.** Agent code that draws random numbers moves it, also in a sub-agent. Only members of
  a team or of `pyptr.parallel()` draw from states of their own. Set a seed where a result depends on it.
- **Memory is what Python needs.** pyptr copies no table to show it to the agent, but a sort or a merge makes a new
  one, and undo holds the old content of what changed.
- **Some calls get a little slower.** After the agent has run code once, Python reports some operations to pyptr
  until the process ends. That costs about 0.1 microseconds each; `copy.deepcopy()` of many small objects can take
  twice as long. A command that may change files and names a folder, such as `pytest -q tests`, first copies up to 1,000
  of its files for undo: about a third of a second for 1,000 files.
- **A fork of the process** (`os.fork()`) inside agent code goes on as a second copy of your Python session, as it
  would in your own code.
