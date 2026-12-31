---
title: "Results and inspection"
description: "Decision values, descriptions, risk, and the errors pyptr raises."
---

# Results and inspection

What a typed decision returns, what a model is told about your objects, how far a piece of code
reaches, and the errors pyptr raises. The guides [Typed decisions](../guide/system-one.md) and
[Token efficiency](../guide/tokens.md) use most of these on small examples.

## Typed answers

A decision model gives a `Decision` for one input and `Decisions` for a list. For a pandas or polars
input it gives a Series of plain values, whose probabilities `pyptr.prob()` returns.

- `Decision`: One typed answer: a yes or no, a choice or a score, with its probability.
- `Decisions`: One answer per input, in order.
- `NoAnswer`: A decision the model did not give.
- `prob`: The probabilities of typed answers.

A `Decision` is also an ordinary Python value, and the question decides which:

| Question | The answer is also | `.prob` | Keys of `.probs` |
|---|---|---|---|
| yes or no | an `int`: 1 or 0 | P(yes) | `False`, `True` |
| `choices=` | a `str`: the label | P(the chosen label) | the labels |
| `levels=` | a `float`: the expected level, from 0 | the confidence | the levels |

```python
import pyptr
from pyptr import peter

judge = pyptr.fake({"liver": 0.05, "lung": 0.91, "brain": 0.04}, kind="decision")
tissue = peter(
    "Which tissue?",
    "Right lower lobe",
    model=judge,
    choices=["liver", "lung", "brain"],
)

tissue == "lung", tissue.prob, tissue.probs["liver"]
```

```text
(True, 0.91, 0.05)
```

::: pyptr._system1.Decision
    options:
      heading_level: 3

A choice made from an `Enum` or a `Literal` also has `.member`, the value its label stands for. The answer itself is the
label, so compare `.member`.

`str()` of a yes or no is `True` or `False`, and of a score its number. `repr()` adds the probability or the confidence.

::: pyptr._system1.Decisions
    options:
      heading_level: 3

::: pyptr._system1.NoAnswer
    options:
      heading_level: 3

Using it as true or false raises `NoAnswerError`, so a missing answer is never read as no. Test for it
with `isinstance(answer, pyptr.NoAnswer)`. In a pandas or polars Series it is a missing value.

::: pyptr._system1.prob
    options:
      heading_level: 3

## What a model is told

- `describe`: The description of an object that a model receives.
- `prompt`: Show what a call would send, without sending it.
- `redact`: Replace known secrets in a text.

::: pyptr._describe.describe
    options:
      heading_level: 3

### prompt { .doc-heading }

```python no-run
pyptr.prompt(prompt=None, *data, **options)
```

::: pyptr._prompt.preview
    options:
      show_root_heading: false
      show_root_toc_entry: false

::: pyptr._redact.redact
    options:
      heading_level: 3

pyptr applies it to what it sends to a provider and to what it writes in a recording. Text that does
not look like a key, and is not the value of one that pyptr knows, stays as it is.

## What code would do

- `risk`: Classify the risk of Python code without running it.

::: pyptr._gate.risk
    options:
      heading_level: 3

The levels are 0 read-only, 1 local, 2 mutating, 3 dangerous and 4 critical. pyptr reads the text of
the code; your mode and rules decide what then asks. See [Security and privacy](../guide/security.md).

## Errors

Every error says what happened and how to go on. An error that ended a run carries the session, with the
objects and the conversation up to that point, so a script can look at it or continue it. A pickled or copied
error has no session.

A reply that was cut at the model's output limit, and a refusal by the model, are no errors: the session ends with status
`done` and a warning. Code can test `session.messages[-1].stop_reason`, which is then `"length"` or `"refusal"`.

- `PyptrError`: Base of pyptr's own errors. A wrong argument can also raise `TypeError` or `ValueError`, and a missing
  file `FileNotFoundError`, as in Python.
- `ConfigError`: A setting, argument or file is wrong.
- `SetupError`: No usable model: a key, a login or consent is missing.
- `ProviderError`: The model call failed.
- `PermissionDenied`: An action needed approval and did not get it.
- `NobodyToAsk`: An approval or answer was needed and nobody can give it in this run.
- `BudgetExceeded`: The run reached its budget.
- `MaxTurns`: The run reached its maximum number of model requests.
- `ReplayError`: A recording is missing, stale or does not match the call.
- `NoAnswerError`: A missing decision was used as an answer.
- `McpError`: An MCP server failed or refused.
- `Denied`: Raised inside agent code when an operation is refused.
- `Cancelled`: Raised inside agent code when the run is stopped or a call times out.

```python
steps = [
    {"name": "python", "args": {"code": "n = len(samples)"}},
    "There are 3 samples.",
]
samples = ["s1", "s2", "s3"]

try:
    session = peter(
        "Count the samples as n.",
        samples,
        model=pyptr.fake(steps),
        budget={"turns": 1},
    )
except pyptr.BudgetExceeded as error:
    session = error.session
    print(session.status, error.kind, error.used, "of", error.limit)

n, session("Go on.").text
```

```text
budget turns 1 of 1
(3, 'There are 3 samples.')
```

`SetupError` is a `ConfigError`, and `NobodyToAsk` is a `PermissionDenied`: catching the wider one
catches both. A misspelled option of `peter()` is a `TypeError`. `Denied` and `Cancelled` are for code that
runs inside a session, and are not `Exception`s, so that a broad `except Exception` in the agent's code
does not hide a refusal or a stop.

::: pyptr._errors.PyptrError
    options:
      heading_level: 3
      show_signature: false

`.message` is the text without the hint, and `.hint` says how to go on, or is `None`.

::: pyptr._errors.ConfigError
    options:
      heading_level: 3
      show_signature: false

::: pyptr._errors.SetupError
    options:
      heading_level: 3
      show_signature: false

::: pyptr._errors.ProviderError
    options:
      heading_level: 3
      show_signature: false

It names the `.provider` and the `.model`. For a typed decision, `.status` is the HTTP status when the
server gave one.

::: pyptr._errors.PermissionDenied
    options:
      heading_level: 3
      show_signature: false

A refusal inside a run normally goes to the model as text, and the run goes on. The error reaches your
code when you ask for something that is refused, or with the setting `noninteractive_ask="stop"`.

::: pyptr._errors.NobodyToAsk
    options:
      heading_level: 3
      show_signature: false

::: pyptr._errors.BudgetExceeded
    options:
      heading_level: 3
      show_signature: false

::: pyptr._errors.MaxTurns
    options:
      heading_level: 3
      show_signature: false

The limit is the setting `max_turns`, 50 by default, or `max_turns=` of the call.

::: pyptr._errors.ReplayError
    options:
      heading_level: 3
      show_signature: false

::: pyptr._errors.NoAnswerError
    options:
      heading_level: 3
      show_signature: false

With `uncertain="stop"` it has `.answers`, all the answers of the call, and `.index`, the positions of the
uncertain ones.

::: pyptr._errors.McpError
    options:
      heading_level: 3
      show_signature: false

::: pyptr._errors.Denied
    options:
      heading_level: 3
      show_signature: false

::: pyptr._errors.Cancelled
    options:
      heading_level: 3
      show_signature: false
