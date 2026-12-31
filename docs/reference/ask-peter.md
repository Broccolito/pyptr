---
title: "Ask Peter"
description: "The call, the session it returns and the notebook magics."
---

# Ask Peter

One call does the work: `peter(prompt, *objects, **options)`. A chat model takes it as a task, works in
turns with tools and returns a [`Session`](#session). A decision model, or an option that only a decision
model understands, takes it as one question about each input and returns values. The guides
[Getting started](../guide/getting-started.md) and [Typed decisions](../guide/system-one.md) show both.

- `peter`: Run an agent on live objects, or ask a typed question; with no prompt, open the chat.
- `peter.stream`: Run an agent and yield its events.
- `peter.aio`: Run an agent from async code.
- `Session`: One conversation: its text, value, objects, status and usage; call it for the next turn.
- `%peter`: Ask in one line of a notebook.
- `%%peter`: Ask with a whole notebook cell.

## The call

::: pyptr._gateway.Peter.__call__
    options:
      heading: "peter"
      toc_label: "peter"
      heading_level: 3

### What a call returns

| Call | Returns |
|---|---|
| `peter("...", x)` | The `Session`, when its run has ended. |
| `peter()` | The session of the chat when you leave it, or `None` when you asked nothing. |
| `peter("...", background=True)` | The `Session` at once, running. |
| `peter("...", run=False)` | The `Session`, idle, with the prompt waiting. |
| `peter("...", agents="reviewer")` | The `Session` of that one agent. |
| `peter("...", agents=["a", "b"])` or `parallel=4` | A [`Team`](sessions.md#work-together), a session whose members are sessions. |
| `peter("...", until=...)`, `peter("/goal ...")`, `peter("/loop ...")` | The `Session`, after its last round. |
| `peter("...", x, model="jev")` or `returns=bool` | One [`Decision`](results.md#typed-answers): a yes or no, a choice or a score. |
| the same with a list, tuple or array | `Decisions`, one per element, in order. |
| the same with a pandas or polars object | A Series of that library with one answer per row. |

### Objects

The first text among the unnamed arguments is the prompt, and the others are the objects, so
`cohort.pipe(peter, "Summarize this cohort.")` works too. The model is told the name each object has in your
code. An expression without a name of its own gets one, `cohort_head` for `cohort.head()` and `data` when nothing
better is known, and a keyword gives the name: `peter("Compare the arms.", trial=result.frame)`. A keyword that is
almost an option, such as `modle=`, raises `TypeError`. A later release can add options, and a keyword of that name is
then the option. An object given by position is always data.

The agent works on the objects themselves. At the top level of a module, script or notebook, the names it
assigns become yours. In a function, only the variables the function already has are rebound; all names the
agent made are in `session.objects`. A background run (`background=True`) writes nothing back: its names are
in `session.objects`.

### Options by kind of call

- **System 1 questions** take `model`, `choices`, `levels`, `threshold`, `min_confidence`, `uncertain`, `returns`,
  `images`, `budget`, `replay`, `quiet` and `session`. `name` and `context` are taken as inputs of the question. Any
  other option raises `ConfigError`, because no agent runs that could follow it.
- **One named agent** (`agents="name"`) takes all options but `session`, `until` and `run`.
- **Teams** (`agents=` with several, `parallel=`) also refuse `background`.
- **Stream and async calls** (`peter.stream`, `peter.aio`) refuse `background`, `run`, `agents`, `parallel` and
  `until`.
- **Later turns of a session** keep `model`, `mode`, `tools`, `skills`, `thinking` and `context` until you change them.
  A `context` given to a call wins over a later `pyptr.config(context=...)`. It is not stored with the session: after
  `pyptr.resume()` the setting counts again. `budget`, `max_turns`, `timeout`, `returns`, `quiet` and `replay` hold for
  one call. `system` and `record` are for a new session only.

### Runs that do not end well

A run that ends as `error`, `blocked`, `budget` or `max_turns` raises the matching
[exception](results.md#errors), and its `.session` holds what was done until then. After Ctrl-C the session is `aborted`
and `KeyboardInterrupt` goes on to your code. A reply that was stopped is no answer: `session.text` stays the last finished one, or
empty, and what had arrived is in `session.messages`.

## Events and async

::: pyptr._gateway.Peter.stream
    options:
      heading: "peter.stream"
      toc_label: "peter.stream"
      heading_level: 3

::: pyptr._gateway.Peter.aio
    options:
      heading: "peter.aio"
      toc_label: "peter.aio"
      heading_level: 3

## The session { #session }

::: pyptr._session.Session
    options:
      heading: "Session"
      toc_label: "Session"
      heading_level: 3
      members: [text, objects, plan, turns, mode, cost, file, notebook, __call__]

`repr(session)` is one line with the status, turns, tokens, cost and model, and `str(session)` is the answer. When the
last turn did not end well, `str(session)` begins with that line, and an answer below it is from an earlier turn.
`session | "next prompt"` is `session("next prompt")`. A session has no truth value, so `if session:` raises
`TypeError`: ask a System 1 question when code has to decide. The methods that steer, fork and undo are under
[Sessions](sessions.md).

## Notebook magics

`%load_ext pyptr` registers both.

```ipython
%peter Which rows of trial look wrong?
```

```ipython
%%peter model="opus", mode="plan"
Compare a linear model with a mixed one.
```

`%peter` takes the rest of the line as the prompt. `%%peter` takes the cell, and its first line holds options of
`peter()`, written as in Python. Both go on with the session that ran last in the notebook;
`%%peter session=None` starts a new one, and so do `agents=` and `parallel=`. See [Jupyter](../guide/jupyter.md).
