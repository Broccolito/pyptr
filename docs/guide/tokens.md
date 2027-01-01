---
title: "Token efficiency"
description: "Budgets, caches and descriptions that keep context small."
---

# Token efficiency

A model reads everything again with every request: the instructions, the tools and the whole conversation so far.
Tokens cost money and time, and a crowded context makes answers worse. pyptr keeps the requests small by one rule: the
data and the computation stay in Python, and the model gets descriptions.

An object of 4 GB stays in your process across all turns. The model is told its type, shape, columns and a few values
in about 100 tokens, writes code that runs on the whole object, and reads what the code prints. Nothing is exported,
uploaded or loaded again.

| What a request carries | Size, about | Changes |
|---|---|---|
| System prompt | 700 tokens | never within a session |
| Tool definitions | 890 in a script, 1,150 where you can be asked (the `ask` tool) | never, unless you change `tools=` |
| First message: environment, skills, agents, objects, mode, your prompt | 600 to 800 | never |
| Later prompts | your text, and what changed since | added at the end |
| Code and its output | 4,000 at most for one output | added at the end |
| Your project's instruction files | what you wrote | read again only after a compaction |

The sizes are pyptr's own estimates for a small project in December 2026. The examples use a scripted model, so their
request counts are real and their prices are zero.

## Inspect the prompt

`pyptr.prompt()` takes the arguments of a `peter()` call and returns the full text that the call would send, without
sending it. Use it to see what a provider would learn about an object, or why a request is large:

```python
import numpy as np
import pandas as pd
import pyptr
from pyptr import peter

rng = np.random.default_rng(1)
names = [f"G{i:05d}" for i in range(20_000)]
genes = pd.DataFrame({"gene": names, "count": rng.poisson(40, 20_000)})

view = pyptr.prompt("Which genes are outliers?", genes)
[line.split(" (")[0] for line in view.splitlines() if line.startswith("# ")]
```

```text
['# System', '# Tools', '# First message']
```

Each heading gives the size of its part. `print(view)` shows, for example:

```text
# System (712 tokens)
You are Peter, an agent inside the user's live Python session. ...

# Tools (885 tokens)
python: Run Python code in the user's live Python process. ...

# First message (701 tokens)
<environment> ... </environment>
<skills> ... </skills>
<agents> ... </agents>
<workspace objects="2"> ... </workspace>
<mode name="auto"> ... </mode>
<attached name="genes"> ... </attached>

Which genes are outliers?
```

The system prompt is short because the model knows Python. It has no manual of helper functions: the agent finds one
with `peter.search()` and reads it with `peter.help()` when it needs it. MCP tools and skills are one line each for
the same reason, within 1,500 tokens (`mcp.budget`, `skills.budget`).

In the chat, `/context` shows the size of each part of the conversation, and how much of the window is left.

## What each turn adds

The system prompt and the tools are fixed when a session starts, and messages are only added at the end. Every request
therefore begins with the bytes of the one before, which is what lets a provider answer from its prompt cache:

```python
steps = [
    {
        "name": "python",
        "args": {"code": "top = genes.nlargest(3, 'count')\nlen(top)"},
    },
    "The three genes with the highest counts are in `top`.",
    {
        "name": "python",
        "args": {"code": "median = float(genes['count'].median())\nmedian"},
    },
    "The median count is 40.",
]
model = pyptr.fake(steps)
session = peter(
    "Store the three genes with the highest counts as top.", genes, model=model
)
session("What is the median count?")

sent = model.requests
print([len(request.messages) for request in sent])
pairs = zip(sent, sent[1:])
print(all(b.messages[: len(a.messages)] == a.messages for a, b in pairs))
print(len({request.system for request in sent}), "system prompt")
```

```text
[1, 3, 5, 7]
True
1 system prompt
```

The first message describes your namespace. After that pyptr reports only differences: names you added, changed or
removed between two turns, and the statements you ran in IPython. If nothing changed, nothing is added. What the
agent's own code creates is named in the output of that code:

```python
print(session.messages[2].text)
```

```text
3
[Names added: top (DataFrame 3 x 2)]
```

<figure markdown="span">
  ![Diagram: three requests to a model; each repeats the one before and adds a piece at its end](../assets/figures/growing-prompt.svg#only-light)
  ![Diagram: three requests to a model; each repeats the one before and adds a piece at its end](../assets/figures/growing-prompt.svg#dark)
  <figcaption markdown="span">Each request repeats the one before and adds to its end, so the provider can read the repeated part from its cache.</figcaption>
</figure>

## Object descriptions

`pyptr.describe()` is what the model reads in place of an object. It says what a person would look at first: the type,
the shape, the size, the columns with their ranges, and the first rows.

```python
description = pyptr.describe(genes)
print(description)
print(
    len(genes.to_csv(index=False)) // len(description),
    "times shorter than the table as text",
)
```

```text
DataFrame 20,000 x 2, 440 KB
  gene str: at least 1,000 distinct, such as 'G00000', 'G00020', 'G00040'
  count int64: about 24 to 63, median 39
     gene  count
0  G00000     40
1  G00001     36
2  G00002     47
947 times shorter than the table as text
```

A description takes about 150 tokens at most. `budget=` sets another limit, and a table with 2,000 columns gives the
first names and a count of the rest. Large objects are sampled, never scanned: a range that starts with "about" comes
from 1,000 evenly spaced values. This keeps the call fast on any object, and it means that a rare value or a single
missing cell can be absent from the description. The agent is expected to check with code.

pandas, polars, NumPy, PyArrow, SciPy sparse, xarray, AnnData, PyTorch, h5py, DuckDB, statsmodels and matplotlib objects
have descriptions of their own. For a class of yours, the fields are listed; `pyptr.describer` registers a better
text, as in [Extending pyptr](extending.md).

Descriptions contain values. They go to the provider with the prompt, so read them before you work with sensitive
data, and see [Security and privacy](security.md#data-sent-to-providers) for who receives what. A [typed decision](system-one.md) is different: it
sends the inputs themselves.

## Tool output

What the agent's code prints is the part of the context that grows, so pyptr limits it. One output gives the model at
most 4,000 tokens (`result.tokens`): the first 40% and the last 60%, because errors and totals stand at the end. The
full text stays in Python, and the last line says how to get it:

```python
note = "the wound heals well and the patient reports no new complaints"
notes = [f"Visit {i}: {note}" for i in range(1000)]
show = {"name": "python", "args": {"code": "print('\\n'.join(notes))"}}
session = peter("Read the notes.", notes, model=pyptr.fake([show, "Read."]))

shown, full = session.messages[2].text, "\n".join(notes)
print(f"{len(shown) / len(full):.0%} of the text was sent")
print(shown.splitlines()[-1])
```

```text
23% of the text was sent
[Output shortened. All 1000 lines: peter.out("oafa1d3dd")]
```

The agent reads on with `peter.out(id)`, or better, computes what it needs. Halfway to the limit of
[compaction](#compaction), long outputs get half the space. A call returns at most three figures (`result.images`),
scaled to 1,568 pixels (`result.image_side`).

An agent that reads a thousand notes one screen at a time pays for them again with every later request. Two ways avoid
that: a [decision model](system-one.md#system-1-routes-or-judges-system-2) judges each note once and returns values,
and a [sub-agent](teams.md) reads them in a context of its own and hands back an answer and objects.

## Usage

`pyptr.usage()` counts the requests of this Python process, and `pyptr.usage(session)` those of one session, its
sub-agents and the typed decisions its code asked for. The numbers come from the provider, not from an estimate:

```python
used = pyptr.usage(session)
print(used["requests"], list(used))
```

```text
2 ['requests', 'input', 'output', 'cache_read', 'cache_write', 'cost', 'models']
```

| Field | Meaning |
|---|---|
| `requests` | model requests, those of sub-agents and decisions included |
| `input` | input tokens at the full price |
| `cache_read`, `cache_write` | input tokens read from and written to the provider's cache |
| `output` | output tokens, with the model's reasoning |
| `cost` | US dollars at the prices in pyptr's [model list](models.md#the-model-list) |
| `models` | the same numbers for each model |

An unknown number is `None`, never 0: a total with one unknown part is unknown. Where the numbers are shown as text, in
the closing row and in `/usage`, the known part is given as `at least 13.8k tokens`, with the number of requests that are
not counted. A model on your own computer costs 0. A
Codex login and a remote server of your own have no price, so their cost is `None`. For a Claude Code login the cost is
the program's estimate at API prices, not what your plan charges. `session.cost` is the cost alone, the printed session
shows tokens and cost, and `/usage` shows them in the chat. To find what makes a session expensive, compare `cache_read`
with `input`: in a long session most tokens should be cache reads.

## Budgets

A run has no token or cost limit unless you set one, because a limit you did not choose would stop long work without a
reason. It stops after 50 model requests (`max_turns`, 200 in the terminal chat). Set a budget for unattended work, and
before a task whose size you cannot judge:

```python
try:
    model = pyptr.fake([show, "Read."])
    peter("Read the notes.", notes, model=model, budget={"turns": 1})
except pyptr.BudgetExceeded as error:
    print(error)
    partial = error.session

partial.status, partial("Go on.").text
```

```text
The run stopped at its turns budget: 1 of 1 used.
To go on, raise it: budget={"turns": ...}.
('budget', 'Read.')
```

`budget=` takes `tokens`, `cost` in US dollars and `turns`, which are model requests, for one call.
`pyptr.config(budget={"cost": 2}, scope="user")` sets one for every call. Sub-agents and typed decisions count toward
the budget of the run that started them, so starting more of them does not raise the limit.

pyptr checks the budget before each request, against what was used so far. The request that crosses the limit is
therefore still made and paid for, and so are those under way beside it: a batch of decisions has up to eight. A cost
that is unknown cannot stop a run; pyptr says so when it starts, and `tokens` and `turns` still work. Set a spending
limit with the provider if the amount must hold.

The run stops with its work kept: `error.session` has the conversation and the objects, and calling it goes on.

## Compaction

A conversation that grows without end becomes slow and expensive, and at last too long for the model. At 60% of the
model's window, or at 200,000 tokens if that comes first, pyptr asks the model for a summary of the older part and goes
on with the summary in its place. With a window of a million tokens the limit is therefore 200,000. 60% leaves room for
the next steps, and models work better before their window is nearly full. A small window, such as 32,000 tokens, is
compacted at half, so that the reply fits.

This session reads the notes until it reaches a limit of 30,000 tokens, set low to show it:

```python
def reply(request):
    last = request.messages[-1]
    if last.role == "tool":
        return "Read."
    if "<compaction_request>" in last.text:
        return "## Goal\n- Read the visit notes, which are in `notes`."
    return show


reader = pyptr.fake(reply)
pyptr.config(compact_at=30_000)
session = peter("Read the notes.", notes, model=reader)
session.on(
    "compact",
    lambda event: print("compacted:", event.tokens_after < event.tokens_before),
)
for _ in range(9):
    session("Read them again.")
pyptr.config(compact_at=None)

print(len(session.messages) > len(reader.requests[-1].messages), len(notes))
```

```text
compacted: True
True 1000
```

What the model sees afterwards is the environment, the objects as they are now, the summary, your own messages (the
first and the newest, within 2,000 tokens), the files that were read and changed, and the newest part of the
conversation unchanged: 20,000 tokens, or a tenth of the window if that is less. Three things are not touched:

- **Your objects.** They are in Python, not in the conversation.
- **The recording.** The session notebook keeps every message, with the code and its output. The summary names the
  notebook, and the agent searches it when it needs a detail.
- **`session.messages`**, which holds the full list.

You can choose when a session is compacted, and what the summary keeps:

| To | Use |
|---|---|
| compact now | `session.compact()`, or `/compact` in the chat |
| say what must be kept | `session.compact("the exclusion criteria")`, or `/compact the exclusion criteria` |
| let the agent do it between two parts of a task | `peter.compact()` in its code |
| change the limit | `pyptr.config(compact_at=0.5)` for a share, `150_000` for tokens, or a list of both |
| compact only when the model refuses a request as too long | `compact_at=float("inf")` in `pyptr.config()` |
| have a cheaper model write the summary | `small_model="haiku"` in `pyptr.config()` |

A summary is one more request, and it can leave out a detail that matters later. Put decisions that must last in an
object, a file or the project's instructions. If the summary fails, pyptr says so and the conversation goes on as it
was.

## Three caches

| Cache | What it saves | What it needs | Look at |
|---|---|---|---|
| Prompt cache of the provider | reading the start of a request again | the same bytes as in the request before | `cache_read` in `pyptr.usage()` |
| Answers of decision models | asking the same question about the same input | the same model, question and input | `pyptr.cache.info()` |
| The recording | the whole model, for a session that ran before | the code's data, files and packages | `pyptr.replay()` |

**The prompt cache** matters most in a long session. A run of 20 requests that starts at 2,200 tokens and adds 500 with
each step sends 139,000 input tokens, and 127,300 of them repeat the request before. Anthropic, OpenAI and Google charge
a tenth of the input price or less for tokens read from their cache; other providers can charge more, and Anthropic
charges extra for writing to it. pyptr marks the places to cache for Anthropic and Bedrock, and sends OpenAI a key for
each session. Whether a hit occurs is the provider's decision: there is a minimum size, and entries expire after minutes
to an hour.

Changing the model or `tools=` in the middle of a session, and compaction, start a new prefix.
Choose them at the start, or accept one uncached request.

**The answers of decision models** are kept for each input: see [Provenance and
caching](system-one.md#provenance-and-caching).

**The recording** needs no tokens at all. `pyptr.replay()` runs the recorded code without a model, so a finished
analysis can be run again by anyone who has the data. See [Record, replay and export](replay.md).

## Reduce context

The defaults suit most work. When a session is still too large or too expensive, in the order of what usually helps:

1. **Ask for small results.** "Return the ten largest residuals" costs less than "show me the residuals".
2. **Keep one session for one line of work, and start another for a new question.** The objects are there in both.
3. **Shorten the project's instructions.** Every request carries them, and the chat and the notebook tell you above 6,000 tokens.
4. **Say less about the namespace** with `context=`. `"names"` lists the names without types and values, and `"none"`
   leaves the objects out. The code can still use them.
5. **Offer fewer tools.** `tools=["python"]` saves about 600 tokens in each request.

What each value of `context=` tells the model about `genes`:

```python
def says(context):
    text = pyptr.prompt("Find the mean count.", genes, context=context)
    return [word for word in ("genes", "int64", "G00000") if word in text]


{context: says(context) for context in ("summary", "names", "none")}
```

```text
{'summary': ['genes', 'int64', 'G00000'], 'names': ['genes'], 'none': []}
```

`context="none"` is not a privacy setting: the prompt, the instructions, the environment and all output of the code
still go to the provider.

## Limits

- Token sizes in `pyptr.prompt()`, `/context` and the compaction limit are estimates from the characters of a text.
  The provider's own count, in `pyptr.usage()`, can differ.
- `pyptr.usage()` gives totals and one row per model. It does not say which tool or message used the tokens.
- Claude Code and Codex logins keep the conversation themselves. pyptr does not compact it, and does not know all that
  the program adds to a request.
- The list of files in a summary has those that the `read`, `edit` and `write` tools touched, not files that Python
  code changed.
- When the older part of a conversation is one message too long to summarize, the summary holds only your messages,
  the files and the objects.
- A budget is a stopping rule, not a reservation: the requests under way when it is reached are paid for.
- When a reply fails before its first word (of text, of thinking or of the input of a tool call) and pyptr asks for it
  again, the failed one has no row in `pyptr.usage()` and does not count toward a budget, even if the provider bills it.

[Configuration](configuration.md) lists the settings named here, and [Results and inspection](../reference/results.md)
the functions.
