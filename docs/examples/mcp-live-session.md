---
title: "Let another agent work on your live objects"
description: "Serve a Python session over MCP, so that Claude Code, Codex or Biorouter analyzes the data you have loaded instead of loading it again."
---

# Let another agent work on your live objects

You have a cohort in a notebook that took minutes to load and clean, and Claude Code open in a terminal
for the project's files. Left alone, it writes a script that loads the cohort again, without the
cleaning. `pyptr.serve()` lets it work in your Python session instead: it sees the objects you have,
and what it computes appears in your notebook.

This page plays the other agent with a few lines of Python, so that it runs offline and shows what is
said between the two. With a real agent you write none of that.

## Your side

```python
import json
import threading
import urllib.request

import pandas as pd
import pyptr

cohort = pd.DataFrame({
    "patient": ["p1", "p2", "p3", "p4", "p5"],
    "arm": ["drug", "placebo", "drug", "placebo", "drug"],
    "change": [-9.0, -2.0, -11.5, None, -7.5],
})
cohort = cohort.dropna(subset=["change"])  # the cleaning that exists only here

server = pyptr.serve(mode="auto")
```

In a terminal, IPython or Jupyter that is all, and you go on working: the calls run while your prompt
or kernel is idle. The server listens on this computer only and asks for a token. You never copy it:
the other agent starts the small program `pyptr mcp`, which finds the server and its token.

## The other agent's side

Install pyptr's plugin once, and start the agent in the same project folder. For Claude Code, with
[uv](https://docs.astral.sh/uv/) installed:

```bash
claude plugin marketplace add Broccolito/pyptr
claude plugin install pyptr@pyptr
```

[Connect an agent](../guide/mcp.md#connect-an-agent) has the commands for Codex, Biorouter and others, and says what to use before the first release.
Then ask in the agent's own chat, for example "Compare the arms in my cohort". It finds seven tools, of
which `inspect` and `python` do the work. The stand-in below calls them as an MCP client does:

```python
def call(tool, **arguments):
    params = {"name": tool, "arguments": arguments}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    request = urllib.request.Request(server.url, json.dumps(message).encode())
    request.add_header("Authorization", f"Bearer {server.token}")
    with urllib.request.urlopen(request) as reply:
        text = json.load(reply)["result"]["content"][0]["text"]
    return text.partition("\n")[2]  # the first line names the session

compute = "effect = cohort.groupby('arm').change.mean()\neffect"
delete = "import shutil\nshutil.rmtree('/usr/local/lab-archive')"
said = []

def other_agent():
    try:
        said.append(call("inspect", names=["cohort"]))
        said.append(call("python", code=compute))
        said.append(call("python", code=delete))
    finally:
        server.stop()

threading.Thread(target=other_agent).start()
pyptr.serve(block=True)  # a script has no prompt that is idle, so it waits here
print(said[0], said[1], said[2].splitlines()[-1].partition(" Tell")[0], sep="\n---\n")
```

```text
cohort: DataFrame 4 x 3, 157 B
index: 0 to 4, median 1.5
  patient str: 4 distinct, such as 'p1', 'p2', 'p3'
  arm str: 'drug', 'placebo'
  change float64: -11.5 to -2, median -8.25
  patient      arm  change
0      p1     drug    -9.0
1      p2  placebo    -2.0
2      p3     drug   -11.5
---
arm
drug      -9.333333
placebo   -2.000000
Name: change, dtype: float64
[Names added: effect (Series 2)]
---
Nobody can approve it while pyptr serves other agents.
```

The first answer is a description of the live table: four patients, since the cleaning has happened.
The second ran in your Python session. The third was refused, because deleting files outside the project needs
an approval, and nobody is asked while another agent works.

## What you have afterwards

`effect` is a variable of your Python session now:

```python
effect.round(2).to_dict()
```

```text
{'drug': -9.33, 'placebo': -2.0}
```

The code is recorded like that of your own agent. `pyptr.last()` is the session of these calls, and its
notebook replays without the agent:

```python
theirs = pyptr.last()
for message in theirs.messages:
    for step in message.tool_calls:
        print(step.args["code"].splitlines()[-1])
```

```text
effect
shutil.rmtree('/usr/local/lab-archive')
```

## Choose how much it may do

`mode=` decides for all calls; without it your configured mode applies, and a configured `yolo` becomes `auto`. A
second `pyptr.serve(mode="plan")` starts the server again in that mode.

With `plan` the other agent can run only what is on the read-only list. With `manual` it can also keep new names,
but not change your objects or files. With `auto` it runs everything except [critical actions](../guide/configuration.md#modes).
[What the agent may do](../guide/mcp.md#what-the-agent-may-do) has all the modes, and the rule that allows one thing
more.

## With a real agent

Start with a look and a question that you can check:

- "Inspect my Python session. What is in cohort, and what looks odd?"
- "Fit the model in analysis.py on the cohort I have loaded, and store it as fit." Then look at `fit`
  yourself.
- With a chat model configured, ask Peter in the same Python session to continue:
  `peter("Explain what effect shows", effect)`.

Keep in mind that the output of each call goes to the other agent and so to its provider, and that the
permission check is advisory and not a sandbox. When several Python sessions of a project are served, give each
a `label=`, such as `pyptr.serve(label="cohort study")`, so that you and the agent can tell them apart.
[MCP](../guide/mcp.md) describes the other direction too: Peter using the tools of MCP servers.
