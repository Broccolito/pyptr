---
title: "Harnesses and coaching"
description: "Build your own peter and improve it on your task."
---

# Harnesses and coaching

Build your own peter and improve it on your task. A harness is `peter` with fixed arguments, your rules and
coaching; you call it like `peter`. The guide [Harnesses and coaching](../guide/harnesses.md) shows how to
write one, coach it and share it.

## Make a harness

- `tailor`: Build a harness: peter with fixed arguments, rules and coaching.
- `coach`: Run a task, revise the coaching and keep a revision only when it passes the checks.

::: pyptr._harness.tailor
    options:
      heading_level: 3

::: pyptr._coach.coach
    options:
      heading_level: 3

The default of `focus` is `("procedure", "domain")`.

The function in `check=` is called with each run that finished and met every `require` rule. The run has these
attributes:

| Attribute | What it holds |
|---|---|
| `value` | What the agent returned with `peter.ret()`, or `None` |
| `objects` | What the run made, by name: plain data, NumPy arrays and pandas tables as they were (extension types change, see the [Limits](../guide/harnesses.md#limits) of the guide), other objects as their description |
| `text` | The answer |
| `files` | The files that the run wrote, by path: their text, or their size |
| `turns`, `usage` | How many model requests it took, and what each used |
| `risk`, `refused` | The riskiest action, from 0 to 4, and what was refused |
| `label`, `transcript` | Its name, such as `final1`, and its conversation as text |

## The harness

- `Harness`: What `tailor()` and `coach()` return; call it like peter.

::: pyptr._harness.Harness
    options:
      heading_level: 3
      show_signature: false
      members: false

It has the call forms of `peter`: `h("a prompt", data, ...)`, `h(session, "more")` to go on with a session,
`h.stream()` for its events and `h.aio()` for asynchronous code.

::: pyptr._harness.Harness.save
    options:
      heading: Harness.save
      toc_label: Harness.save
      heading_level: 3
