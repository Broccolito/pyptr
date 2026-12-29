---
title: "Why Peter?"
description: "The name pyptr, Peter Naur and Peter Wason, and System 1 and System 2."
---

# Why Peter?

**pyptr is the Python library; Peter is your agent inside Python.** Ask Peter with `peter()` to work
with your live objects. A conversational model returns a session; a typed decision model returns
values that ordinary Python code can use. Read pyptr as "py peter": a grammar for Peter in Python, the
counterpart of [gptr](https://broccolito.github.io/gptr/) in R, which took the g from ggplot2's grammar
of graphics. The name honors two Peters, Peter Naur for readable programs and Peter Cathcart Wason for
the study of reasoning.

## Peter Naur: make the program readable

Peter Naur was a Danish computer scientist and a central contributor to ALGOL 60. He edited its
language report, which used the syntax notation now known as **Backus-Naur Form** to describe how
programs are constructed. This was collaborative work, including John Backus; Naur helped make the
language's definition precise and readable. The
[revised ALGOL 60 report](https://doi.org/10.1145/366193.366201) records this collaborative work and
shows the notation in use.

For pyptr, the connection is practical: an analysis should leave code you can read, inspect and run.
Peter works inside Python, and the session notebook keeps the Python code an agent executed beside
the prompt that requested it. Recording preserves work for review; replay still depends on the code's
inputs, packages and side effects.

## Peter Cathcart Wason: examine the reasoning

Peter Cathcart Wason studied human reasoning. With Jonathan St. B. T. Evans, he proposed a
dual-process account in
["Dual processes in reasoning?"](https://doi.org/10.1016/0010-0277(74)90017-1). Their study
distinguished processes behind people's responses from the conscious reasons people gave for them. An
explanation could be a justification rather than an accurate account of how a response arose.

That influence suggests a useful discipline for model-assisted analysis: examine the result and the
evidence, as well as the explanation.

## Two ideas in one workflow

pyptr uses **System 1** for typed yes/no decisions, choices and scores with probabilities, and
**System 2** for conversational agents that produce text and request tools. These are software roles
inspired by reasoning research; they do not establish that models reproduce human cognition or that
Wason introduced those labels.

<style>[data-md-color-scheme="default"] img[src$=".svg#dark"] { display: none }</style>
<figure markdown="span">
![A prompt goes to a System 2 agent, which calls tools and returns a Session; three inputs go to a System 1 decision model, which returns True, False and True with the probabilities 0.97, 0.08 and 0.93.](../assets/figures/point-agents.svg#only-light)
![A prompt goes to a System 2 agent, which calls tools and returns a Session; three inputs go to a System 1 decision model, which returns True, False and True with the probabilities 0.97, 0.08 and 0.93.](../assets/figures/point-agents.svg#dark)
<figcaption>An agent works with tools and returns a session. A decision model returns one Python value per
input, each with its probability of yes.</figcaption>
</figure>

Use [typed decisions](system-one.md) to screen or route inputs, keeping uncertainty visible. Use
[agent sessions](models.md) to inspect objects and carry out requested Python work.
[Coach the agent](harnesses.md) on your own task: code, not a model, keeps a revision only when a new
run passes its checks and any of yours. Keep useful work in a [readable session notebook](replay.md),
and verify the calculations and outputs before relying on a model-generated explanation.
