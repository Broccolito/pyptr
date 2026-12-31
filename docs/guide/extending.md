---
title: "Extending pyptr"
description: "Add a tool, hook, command, permission policy, provider, describer or undo copier with a decorator."
---

# Extending pyptr

You extend pyptr with ordinary Python functions and a decorator. There are no configuration files to write
and no separate process: an extension runs in your Python session, so it reaches the same live objects
as your own code and as Peter's.

Choose by what you want to change:

| You want | Use |
|---|---|
| to give Peter a procedure of your lab | [`pyptr.tool`](#a-tool) |
| to refuse or allow what a rule cannot express | [`pyptr.policy`](#a-policy) |
| to watch, log, change or stop the steps of a run | [`pyptr.hook`](#a-hook) |
| to tell the model something in every session | [`pyptr.prompt_block`](#commands-and-prompt-blocks) |
| a slash command in the chat | [`pyptr.command`](#commands-and-prompt-blocks) |
| to say how objects of your class look | [`pyptr.describer`](#describe-your-own-objects) |
| undo for objects that pyptr cannot copy | [`pyptr.preimage`](#undo-for-your-own-objects) |
| a model that pyptr does not know, or a choice between models | [`pyptr.provider`, `pyptr.router`](#models) |

Text needs no code at all: put knowledge into a [skill](skills-plugins.md#write-a-skill) and standing
instructions into [`AGENTS.md`](skills-plugins.md#project-instructions).

The examples run without a model. `pyptr.fake()` gives the replies you script, and `model.requests` holds
what a real model would have received. Test your own extensions in the same way.

## A tool

A tool is a function that the model calls by name. Write one when a calculation has to be done your way
every time. A model can write Python for a dilution, but it will choose a rounding or a unit of its own;
a tool is the same tested code on every call.

```python
from typing import Literal

import pyptr
from pyptr import peter

@pyptr.tool(readonly=True)
def dilution(
    stock: float, target: float, volume: float = 100, unit: Literal["uL", "mL"] = "uL"
) -> str:
    """Work out how much stock solution to pipette.

    Args:
        stock: Concentration of the stock, in mM.
        target: Concentration wanted, in mM.
        volume: Final volume.
        unit: Unit of the volume.
    """
    if target > stock:
        raise ValueError(f"The target ({target} mM) is above the stock ({stock} mM).")
    return f"{target / stock * volume:.1f} {unit} of stock, made up to {volume:g} {unit}"

model = pyptr.fake([
    {"name": "dilution", "args": {"stock": 50, "target": 2}},
    "Pipette 4 uL of stock and fill up to 100 uL.",
])
session = peter("How do I get 100 uL at 2 mM from the 50 mM stock?", model=model)
print(model.requests[1].messages[-1].text)
session.text
```

```text
4.0 uL of stock, made up to 100 uL
'Pipette 4 uL of stock and fill up to 100 uL.'
```

The signature is the whole declaration. pyptr makes the schema from the type hints and takes the text for the
model from the docstring, in Google style. A missing docstring is an error, because the model would have
to guess. Write it for a reader who knows nothing about your lab: what the tool does, when to use it, and the
units.

```python
spec = next(tool for tool in model.requests[0].tools if tool.name == "dilution")
print(spec.description)
print(spec.schema["properties"]["stock"])
print(spec.schema["required"])
```

```text
Work out how much stock solution to pipette.
{'type': 'number', 'description': 'Concentration of the stock, in mM.'}
['stock', 'target']
```

- Arguments can be `str`, `int`, `float`, `bool`, `list`, `dict`, `Literal`, an `Enum`, and unions of these.
  pyptr checks them before your function runs, and tells the model what is wrong.
- An exception goes to the model as text, so say in it what to do instead.
- `readonly=True` declares that the tool changes nothing. It then also runs in the
  [modes](configuration.md#modes) `plan` and `manual`. Other tools are asked about there, or refused.
- The function stays an ordinary function: `dilution(50, 2)` works in your own code. The model's code can call it
  too, as a helper of `peter`.

### Give text to the model and an object to Python

The model needs a line; your analysis needs the table. A `ToolResult` holds both: `content` goes to the model, and
`value` is what a caller in Python gets. A first parameter named `ctx` is not shown to the model. It gives access
to the running session, and `ctx.session.ns` holds your variables:

```python
import pandas as pd

wells = pd.DataFrame({"well": ["A1", "A2", "A3", "A4"], "od": [0.11, 0.12, 1.90, 0.10]})

@pyptr.tool(readonly=True)
def outliers(ctx, table: str, column: str) -> pyptr.ToolResult:
    """Find the rows of a table that lie far from the median (over 5 MAD).

    Args:
        table: Name of a DataFrame in the session.
        column: A numeric column.
    """
    data = ctx.session.ns[table]
    distance = (data[column] - data[column].median()).abs()
    found = data[distance > 5 * distance.median()]
    text = f"{len(found)} of {len(data)} rows: {found.to_dict('list')}"
    return pyptr.ToolResult([pyptr.Text(text)], value=found)

model = pyptr.fake([
    {"name": "outliers", "args": {"table": "wells", "column": "od"}},
    "Well A3 is an outlier.",
])
session = peter("Is any well off?", wells, model=model)
model.requests[1].messages[-1].text
```

```text
"1 of 4 rows: {'well': ['A3'], 'od': [1.9]}"
```

### A function for the model's code only

Tools that the model calls directly take JSON, so a DataFrame cannot be an argument. With `model_facing=False`
the function is instead a helper of `peter` for the code that the model writes. It then takes any object, and
costs one line of the prompt instead of a schema:

```python
@pyptr.tool(model_facing=False, readonly=True)
def cpm(counts: pd.DataFrame) -> pd.DataFrame:
    """Scale each sample to counts per million, as in our pipeline."""
    return counts / counts.sum() * 1e6

model = pyptr.fake("Ready.")
peter("Normalize the counts.", model=model)
prompt = model.requests[0].system
line = next(line for line in prompt.splitlines() if "cpm" in line)
print(line.partition(".")[2])
```

```text
cpm(counts)  Scale each sample to counts per million, as in our pipeline.
```

### Tools for one call

`tools=` chooses the tools of a call. Names, or the registered functions themselves, are the complete list; `"-write"`
takes one away, and `"+cpm"` gives the model a tool that is otherwise for code only:

```python
model = pyptr.fake("Done.")
for tools in (["python", dilution], ["-write", "-edit"]):
    peter("How much stock do I need?", model=model, tools=tools)
    print([tool.name for tool in model.requests[-1].tools])
```

```text
['python', 'dilution']
['python', 'read', 'dilution', 'outliers']
```

A tool that no other call should see is a [`pyptr.Tool`](../reference/extension.md#tools-and-their-results) record in this
list, which is not registered at all.

Fewer tools make a shorter prompt and a more predictable agent. They are not a safety boundary: `python` can
write files too, and [permissions](#a-policy) decide about that.

## A policy

Every action passes the permission check: file reads and writes, deletions, programs, network connections, also
when they happen deep inside a library. Most needs are a pattern, and a
[rule](configuration.md#modes) says that in one line: `pyptr.permissions(deny="write(data/raw/**)")`. Write a policy when the
decision takes code, for example because it depends on the file's age, a table of approvals or the state
of your analysis.

A policy is called with each operation. It returns `None` for no opinion, or an `action` (`"allow"`, `"ask"` or
`"deny"`) with a `reason` that the model reads. This one keeps raw data as they are once a run is marked as complete:

```python
from pathlib import Path

raw = Path("data/run7")
raw.mkdir(parents=True)
(raw / "plate1.csv").write_text("well,od\nA1,0.11\n")
(raw / "COMPLETE").touch()

@pyptr.policy
def keep_complete_runs(op):
    if op.kind not in ("write", "delete"):
        return None
    if Path(op.target).with_name("COMPLETE").exists():
        return {"action": "deny", "reason": "The run is complete. Write to results/."}

model = pyptr.fake([
    {"name": "python", "args": {"code": "import os\nos.remove('data/run7/plate1.csv')"}},
    "I left the file in place, because the run is complete.",
])
peter("Remove plate 1.", model=model, mode="yolo")
(raw / "plate1.csv").exists()
```

```text
True
```

`op.kind` is one of `read`, `write`, `delete`, `spawn` (a program), `net`, `chdir`, `env`, `sql` and `tool`. `op.target` is what it
concerns: a real path, a command, a host with its port, an environment variable, a query, or the name of the tool.

A denial holds in every mode, also in `yolo` as above. An `"allow"` saves a question in `manual` and `edits`, but it never
lifts a built-in refusal, a deny or ask rule, or the question before a critical action. A policy that fails, or that
answers something else, counts as a denial: a guard that is broken must not let things pass.

Policies run on every file that is opened, so keep them quick. They hold for the actions of agents, not for your
own code.

```python
pyptr.registry(remove=keep_complete_runs)
```

## A hook

A hook is a function that pyptr calls when something happens in a session. Use one for what must happen every time and
should not depend on the model remembering it: a log of what ran, a check of the arguments, a message when a
long job ends.

```python
log = []

@pyptr.hook("tool_end")
def keep_log(event):
    log.append((event.turn, event.name, "refused" if event.refused else "ran"))

@pyptr.hook("tool_start", matcher="write")
def only_results(event):
    if not event.args["path"].startswith("results/"):
        return {"decision": "block", "reason": "Write only below results/."}

model = pyptr.fake([
    {"name": "write", "args": {"path": "notes.md", "content": "A3 is high.\n"}},
    {"name": "write", "args": {"path": "results/notes.md", "content": "A3 is high.\n"}},
    "The note is in results/notes.md.",
])
peter("Save a note about A3.", model=model)
log
```

```text
[(1, 'write', 'refused'), (1, 'write', 'ran')]
```

The model read the reason and chose another path. `matcher=` is a glob on the tool's name, such as `"mcp__*"`, or a
function of the event. The same function can be added with several matchers.

| Event | When, and what it carries |
|---|---|
| `session_start`, `run_start`, `turn_start` | something begins; `reason` for a session |
| `input` | before a message goes to the model: `text`, `kind` |
| `request` | before a model request: `provider`, `model`, `tokens_est` |
| `text`, `thinking` | a piece of the reply arrives: `delta` |
| `message`, `usage`, `retry` | a reply is complete; its tokens; a request is tried again |
| `tool_start` | before a tool call: `name`, `args`, `preview` |
| `permission_request` | an action needs your approval: `tool`, `summary`, `reason`, `level` |
| `tool_output` | a running tool prints: `text` |
| `tool_end` | after a tool call: `name`, `result`, `elapsed`, `refused` |
| `turn_end`, `run_end` | something ends; `status` and `reason` for a run |
| `decision` | a [decision model](system-one.md) answered a question of the agent: `question`, `answers` |
| `queue`, `notice`, `compact`, `budget` | a message waits; a notice; the context was summarized; a limit is reached |

Four events take an answer:

| Event | Return | Effect |
|---|---|---|
| `tool_start` | `{"decision": "block", "reason": "..."}` | stops the call |
| `tool_start` | `{"args": {...}}` | changes its arguments |
| `tool_end` | `{"result": "..."}` | replaces what the model gets |
| `input` | `{"decision": "block", "reason": "..."}` | sends nothing; `peter()` raises `pyptr.PermissionDenied` |
| `input` | `{"text": "..."}` | sends this text instead |
| `permission_request` | `{"decision": "allow"}` or `{"decision": "deny", "reason": "..."}` | answers in your place, but cannot allow a critical action |

A hook on `tool_start` or `input` that fails stops what it was asked about, for the same reason as a broken policy. Any
other failure is reported once, and the run goes on.

A hook sees tool calls. What code does *inside* the `python` tool, such as writing a file, is
seen by a [policy](#a-policy), not by a hook on `write`.

To watch a single session, use its `on()`, which returns a function that ends it:

```python
pyptr.registry(remove=keep_log)
pyptr.registry(remove=only_results)

session = peter("Fit the model.", model=pyptr.fake("Fitted."), run=False)
tokens = []
stop = session.on("usage", lambda event: tokens.append(event.usage.output))
session.step()
stop()
len(tokens)
```

```text
1
```

## Commands and prompt blocks

A command adds a word with a slash to the [chat](console.md). It gets the chat and the text after its name. Return text to
show it, or `{"prompt": "..."}` to send it to the model. The first line of the docstring is its help:

```python
@pyptr.command("rows")
def rows(console, args):
    """Show the size of a table: /rows wells"""
    return f"{args}: {len(console.session.ns[args])} rows"

@pyptr.command("qc")
def qc(console, args):
    """Check a table: /qc wells"""
    return {"prompt": f"Check {args} for missing values and duplicates. Change nothing."}
```

In the chat:

```text
peter> /rows wells

  wells: 4 rows
```

If a command only sends text, a [prompt template](skills-plugins.md#prompt-templates) does it without code. The built-in
commands keep their names.

A prompt block tells the model something that your code knows and that changes, such as the state of an instrument or the
version of a reference. For fixed text, `AGENTS.md` is simpler.

```python
reference = {"build": "GRCh38", "release": 112}

@pyptr.prompt_block("reference")
def reference_note(session):
    return f"Gene coordinates are {reference['build']}, Ensembl {reference['release']}."

model = pyptr.fake("ok")
peter("Where is EPAS1?", model=model)
blocks = model.requests[0].messages[0].content
print(next(block.text for block in blocks if "<reference>" in block.text))
```

```text
<reference>
Gene coordinates are GRCh38, Ensembl 112.
</reference>
```

`when=` says where it goes. `"first"`, the default, is once with the first message; `"turn"` is with each prompt whose text differs from
the last; `"system"` is in the system prompt. Text that changes belongs in `"turn"`: the system prompt is written once
per session and stays, so that the provider does not have to read the whole conversation again. A function that returns `None` adds nothing.

## Describe your own objects

When you pass an object, the model gets a short description of it, not its data. pyptr describes tables, arrays,
AnnData, fitted models and plain classes by itself. For a class of your own it can only list fields, while you know what
matters. A describer returns that:

```python
import numpy as np

class Spectrum:
    def __init__(self, sample, mz, intensity):
        self.sample, self.mz, self.intensity = sample, np.array(mz), np.array(intensity)

@pyptr.describer(Spectrum)
def describe_spectrum(x):
    base = x.mz[x.intensity.argmax()]
    span = f"m/z {x.mz.min():g} to {x.mz.max():g}"
    return f"Spectrum of {x.sample}: {len(x.mz)} peaks, {span}, base peak at {base:g}"

plasma = Spectrum("plasma 1", [100.1, 250.2, 399.9], [5, 90, 12])
print(pyptr.describe(plasma))
```

```text
Spectrum of plasma 1: 3 peaks, m/z 100.1 to 399.9, base peak at 250.2
```

Put the important facts first, because the text is cut to a token budget; a second parameter named `budget` receives it. Do
not compute over all of a large object: this runs with each prompt. The name of the class as text,
`@pyptr.describer("pyteomics.Spectrum")`, avoids importing the package. If your function fails, pyptr falls back to its own
description.

## Undo for your own objects

[Rewinding](execution.md#what-can-be-undone) a session puts changed objects back. pyptr copies lists, dicts, arrays, tables and plain classes before
code changes them. It cannot copy an object whose content lives in compiled code or in an open file. For these, register a
copier with `pyptr.preimage`, whose name means the content before a change. It is a function that returns another function, which
restores the state:

```python
class Buffer:
    """Stands for an object of a compiled library."""

    def __init__(self, values):
        self._memory = memoryview(bytearray(values))

    def set(self, index, value):
        self._memory[index] = value

    def values(self):
        return self._memory.tolist()

@pyptr.preimage.register(Buffer)
def copy_buffer(x):
    before = bytes(x._memory)

    def restore():
        x._memory[:] = before

    return restore

frame = Buffer([1, 2, 3])
model = pyptr.fake([{"name": "python", "args": {"code": "frame.set(0, 9)"}}, "Set."])
session = peter("Set the first value to 9.", frame, model=model)
changed = frame.values()
session.rewind()
changed, frame.values()
```

```text
([9, 2, 3], [1, 2, 3])
```

Without the copier, the buffer keeps the 9, and the report of `rewind()` says that it may have changed. Return `None` for an object that
cannot be copied or never changes.

## Models

A provider is a class with a `name`, a list of `models()` and a `stream()` that yields the reply. Most services need none:
[`pyptr.setup()`](models.md#a-server-of-your-own) connects anything that speaks the OpenAI chat protocol. Write one for a
model that runs inside Python or behind a protocol of its own:

```python
def generate(prompt):  # stands for a model that you have loaded in this process
    return f"({len(prompt.split())} words read) The note describes a fever."

@pyptr.provider("ward", local=True)
class Ward:
    name = "ward"

    def models(self):
        return [pyptr.ModelInfo("ward", "notes", context_window=8_000, local=True)]

    def stream(self, request):
        text = generate(request.messages[-1].content[-1].text)
        yield pyptr.Delta("text", text)
        yield pyptr.Message(
            "assistant", [pyptr.Text(text)],
            provider="ward", model="notes", stop_reason="stop",
        )

peter("Summarize: 39.2 degrees since Monday.", model="ward/notes").text
```

```text
'(5 words read) The note describes a fever.'
```

`stream()` yields any number of `Delta` pieces, then exactly one `Message`. It does not raise when the model fails; it
yields a message with `stop_reason="error"` and the reason in `error`.

A router is a model name behind which your function picks the real model for each request. This one keeps
conversations that mention patients on this computer:

```python
# stands for a remote provider
cloud = pyptr.fake("From the cloud model.", name="cloud")
pyptr.provider("cloud", lambda: cloud, local=True)

@pyptr.router("private-first")
def private_first(request):
    text = " ".join(message.text for message in request.messages)
    return "ward/notes" if "patient" in text.lower() else "cloud/scripted"

print(peter("Explain a t-test.", model="private-first").text)
print(peter("Summarize the patient note.", model="private-first").text)
```

```text
From the cloud model.
(4 words read) The note describes a fever.
```

The function gets the whole request, so it can also count messages or read `request.tools`. If it returns `None` or fails,
the default model answers. When the choice
protects data, as here, make sure that the default is a model that may see them. A word list is a help, not a guarantee.
Each change of model within a session gives up the [prompt cache](tokens.md#three-caches), so few switches are cheaper
than many.

`local=True` in `ModelInfo` says that this model sends nothing off the computer; without it pyptr asks for consent. The
`local=True` of the provider itself says that it runs on this computer and needs no key. For a provider with neither, a
script gives consent with `pyptr.setup("NAME", ack=True)`.

## See and remove what was added

`pyptr.registry()` lists every addition with its kind, name and source: `user`, `builtin`, or the plugin that brought it.

```python
added = [item for item in pyptr.registry() if item["source"] == "user"]
[item["name"] for item in added if item["kind"] == "tool"]
```

```text
['dilution', 'outliers', 'cpm']
```

`pyptr.registry(remove=dilution)` takes one away, by the function or by its name. What a plugin brought under that name
comes back in a new Python process. This takes away all of your own:

```python
for item in added:
    pyptr.registry(remove=item["name"])
```

Running the cell of a notebook again
replaces the earlier version, so you can work on an extension while you use it.

An extension lasts as long as the Python process. To have it in every session, or to give it to your group, move the code into a file
and make it a [plugin](skills-plugins.md#package-a-plugin); the code stays the same.

## Limits

- Extensions are your code with your rights. They run in your process, without the permission check and without a time
  limit, and a slow hook or policy slows every step.
- Code that the model writes cannot add, change or remove a tool, hook, command, policy, prompt block, provider or router.
  It is told to ask you. A describer or an undo copier is not refused.
- `readonly=True` is your word. pyptr does not check it.
- Tools, hooks, policies, commands and prompt blocks are plain functions. An `async def` is refused.
- A command cannot have the name of one of the chat's own, and a tool with `model_facing=False` not that of a
  `peter.<name>` that is there already. In a plugin such an entry is left out, and pyptr says so.
- [Coaching](harnesses.md) runs in processes of its own. An addition that holds an open connection or a lock cannot be sent there and
  stops it, until you remove the addition or move it into a module.
- `ctx` is `None` when a function is called outside a run. Beyond `ctx.session`, its attributes are not a stable
  interface.
- A router cannot choose a Claude Code or Codex login, or another router. If your default model is such a login and the
  function gives no model, the request fails.
- [`pyptr.registry()`](../reference/extension.md) does not list describers and undo copiers, and cannot remove them.
