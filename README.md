# pyptr <picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Broccolito/pyptr/main/docs/assets/logo-dark.svg"/><img src="https://raw.githubusercontent.com/Broccolito/pyptr/main/docs/assets/logo.svg" align="right" width="120" height="89" alt="pyptr logo"/></picture>
<!-- mcp-name: io.github.Broccolito/pyptr -->

<!-- --8<-- [start:intro] -->
pyptr is a coding agent, like Claude Code or Codex, that lives inside your Python session. It works
with the model you choose (Claude, OpenAI, Gemini, a private OpenAI-compatible endpoint, a local
Ollama model, or a Claude Code or Codex login) and the MCP servers you add, under its own permission
and privacy settings. The agent analyzes objects already in memory and creates Python objects that you
can inspect, reuse or modify.
<!-- --8<-- [end:intro] -->

<!-- --8<-- [start:points] -->
- **Work with live Python objects.** Continue an analysis across prompts using the same data and
  intermediate results.
- **Use agents or typed decisions.** Conversational models return an agent session; decision models
  return yes/no answers, labels or scores, with probabilities, that `if` and `for` can use.
- **Keep a record you can rerun.** Every session is a Jupyter notebook that you own. Anyone with the
  data and packages can run it again, with no server, no account and no model.
- **Improve the agent on your own task.** Models revise the agent's instructions from runs of your
  task; pyptr keeps only revisions that pass its checks and any of yours, round after round.
<!-- --8<-- [end:points] -->

The documentation is at <https://broccolito.github.io/pyptr/>.

<!-- --8<-- [start:body] -->
## Installation

pyptr requires Python 3.12 or later and has no compiled code. It is tested on Linux and macOS; Windows has not been
tested.

<!-- --8<-- [start:status] -->
pyptr 0.1.0 is not on PyPI yet. Until its first release, install it from the repository, with an extra in
square brackets if you want one:

```bash
pip install "pyptr @ git+https://github.com/Broccolito/pyptr"
pip install "pyptr[jupyter] @ git+https://github.com/Broccolito/pyptr"
```

The plugins for Claude Code and Codex and the Biorouter extension come with the release. Until then,
register the command `pyptr mcp` in the agent, for example with `claude mcp add --scope user pyptr -- pyptr mcp`.
<!-- --8<-- [end:status] -->

The released version installs from PyPI:

```bash
pip install pyptr
```

Optional extras: `pyptr[jupyter]` for work in notebooks, `pyptr[app]` for apps on your live objects,
`pyptr[images]` for large images, and `pyptr[keyring]` to keep keys in the system's credential store.
The examples use pandas, which pyptr does not install: `pip install pandas`.

## Connect a model

Choose one of the following routes before running the examples. No key yet? The first example of
[Getting started](https://broccolito.github.io/pyptr/guide/getting-started/) runs offline.

**API key.** Name a provider. pyptr asks for your consent and for the key, hidden while you type, has the
provider check the key, and saves it with the default model. If the provider cannot be reached, the key
is saved unchecked and pyptr says so:

```python no-run
import pyptr

pyptr.setup("anthropic")
```

**Existing CLI login.** Install and sign in to Claude Code or Codex outside Python, then name it:

```python no-run
pyptr.setup("claude-code")  # or "codex"
```

**Local Ollama model.** Start Ollama and install a chat model that supports tool calls, then name it:

```bash
ollama pull qwen3:1.7b
```

```python no-run
pyptr.setup("ollama/qwen3:1.7b")
```

pyptr does not install Ollama or download models. A workflow remains local only when every model and
tool it uses is local.

`pyptr.setup()` without a name shows the list of providers. If you skip the setup, `peter()` takes the
first route it finds: a key for Anthropic, OpenAI or Google, then an installed Claude Code or Codex.

pyptr asks for your consent before the first use of a remote provider, because prompts, project
instructions, descriptions and previews of your objects, and tool output go to it. For unattended runs,
give consent beforehand from the shell:

```bash
pyptr setup anthropic --key ~/keys/anthropic.txt --ack
```

See [Models](https://broccolito.github.io/pyptr/guide/models/) for every route and
[Security and privacy](https://broccolito.github.io/pyptr/guide/security/) for what each provider
receives.

## Run an analysis

With a model configured, ask for a task and continue the same agent session:

```python no-run
import pandas as pd
from pyptr import peter

cars = pd.DataFrame(
    {"wt": [2.6, 2.9, 3.4, 3.6, 4.1], "mpg": [21.0, 22.8, 18.7, 14.3, 13.3]}
)
session = peter("Fit mpg on wt in cars and store the model as fit.", cars)
session("Store the residuals of fit as res. Which cars have the largest?")
session.text
fit
```

The second call adds a turn to the same conversation and reuses `fit`. `session | "..."` does the same.
Without a prompt, `peter()` opens a chat on the same objects; `/exit` returns to Python.

The returned objects have different roles:

| Object | What it contains |
|---|---|
| `session` | The agent conversation, status and usage |
| `session.text` | The latest text answer |
| `session.value` | The Python object the agent chose as its result, if any |
| `fit` | The fitted model, available in your namespace |

Agent code runs in your Python process. Python computes on the full objects, while the model receives
size-limited descriptions, previews and tool output that may include data values.

In the default `auto` mode, agent code runs without asking, except critical actions, such as deleting files
outside the project or reading a secret, which ask for your approval. `manual` asks before anything that does
more than read the project and assign new names, and `yolo` asks least; choose one with
`pyptr.config(mode="manual", scope="user")` or `/mode` in the chat. Agent code that tries to change pyptr's
own settings is refused in every mode. The check is advisory and is not a sandbox; see
[Security and privacy](https://broccolito.github.io/pyptr/guide/security/).

`session.rewind(-1)` takes the last turn back, with the objects and files that it changed, and names what it could not
restore. A run stops after 50 model requests, 200 in the chat. Its cost has no limit unless you set one, in US dollars:
`peter("...", budget={"cost": 2})`.

## Record and replay an analysis

pyptr records every session as a notebook in `.pyptr/sessions/`: your prompts, the answers, and the code
that ran with its outputs. To keep one beside your analysis, choose the file first:

```python no-run
pyptr.record("analysis.ipynb")
session = peter("Fit mpg on wt in cars and store the model as fit.", cars)
session("Summarize the residuals in fit.")
```

The recording is a plain file that you review, version and share like any other notebook. In a new Python
session, make `cars` again as above and replay the recorded code:

```python no-run
import pyptr

pyptr.replay("analysis.ipynb")
```

Replay makes no model call. It executes the recorded Python code, including its side effects, and
requires that code's input files and packages, and the objects that you made yourself, such as `cars`.
`live=True` asks the model again, and `pyptr.export("analysis.ipynb", "analysis.py")` writes a plain
script. See [Record, replay and export](https://broccolito.github.io/pyptr/guide/replay/).

## Return typed decisions

A decision model returns one answer per input: yes or no, a label selected with `choices`, or a score
defined by `levels`. This example uses hosted Jev, which `pyptr.setup("jev")` connects:

```python no-run
abstracts = [
    "We randomized 200 adults to drug or placebo.",
    "We followed 5000 nurses for 20 years.",
]
is_rct = peter("Is this a randomized trial?", abstracts, model="jev")
[text for text, yes in zip(abstracts, is_rct) if yes]
pyptr.prob(is_rct)
```

`pyptr.prob()` returns the model's probability of yes for each abstract. It does not establish the
probability that a classification is correct.

Local Clef models provide typed decisions through Ollama. pyptr calls typed decision models **System 1**
and conversational agents **System 2**. See
[Typed decisions](https://broccolito.github.io/pyptr/guide/system-one/) for scores, uncertainty and
calibration.

## A peter of your own

`pyptr.tailor()` builds a harness, which you call exactly like `peter()`, with fixed arguments, your own
hard rules and coaching (a note, skills, a review). `pyptr.coach()` improves the coaching by running
your task in separate Python processes and keeps a change only when the new run passes pyptr's checks
and your `check`. When a harness without coaching already passes a yes-or-no check, there is nothing to
improve, and it stays as it is. Rules and coaching never loosen permission checks. A `pyptr.coach()` call
runs your task several times and takes minutes.

Use data whose answer you know. Here -9 stands for a missing age, which the prompt does not say:

```python no-run
survey = pd.DataFrame({"age": [34, 51, -9, 28, 45, -9, 62, 39]})
survey_peter = pyptr.coach(
    "Store the mean age as mean_age.",
    survey,
    harness=pyptr.tailor(peter, mode="auto"),
    check=lambda run: abs(run.objects["mean_age"] - 43.17) < 0.01,
)
new_survey = pd.DataFrame({"age": [40, -9, 50]})
survey_peter("Store the mean age as mean_age.", new_survey)
```

The result is a harness too, so `pyptr.coach(..., harness=survey_peter)` coaches it again on your next
task: recursive self-improvement, limited to the coaching. `survey_peter.save("survey.yaml")` writes the
harness to one readable file. See [Harnesses and coaching](https://broccolito.github.io/pyptr/guide/harnesses/).

## Work from Claude Code, Codex or Biorouter

Serve your Python session, and Claude Code, Codex or Biorouter work in it through pyptr, on the same objects,
while your prompt or notebook is idle:

```python no-run
pyptr.serve()
```

Then install pyptr's plugin in Claude Code or Codex, or its extension in Biorouter, `pyptr.brxt` from the
[latest release](https://github.com/Broccolito/pyptr/releases/latest). They need [uv](https://docs.astral.sh/uv/).
They come with a release; before the first one, use the command under [Installation](#installation).

```bash
claude plugin marketplace add Broccolito/pyptr && claude plugin install pyptr@pyptr
codex plugin marketplace add Broccolito/pyptr && codex plugin add pyptr@pyptr
biorouter extension install pyptr.brxt
```

Start the agent in the folder of your project and ask it, for example, what is in your Python session.

Every call passes your permission settings, and pyptr records the code that runs. What would need your
approval is refused, so with `pyptr.serve(mode="manual")` the other agent can read your objects and add
new ones, but not change them. See [MCP](https://broccolito.github.io/pyptr/guide/mcp/).

## Learn more

Start with [Getting started](https://broccolito.github.io/pyptr/guide/getting-started/); its examples
run offline with a scripted model.

| To | Read |
|---|---|
| Build your own peter and improve it on your task | [Harnesses and coaching](https://broccolito.github.io/pyptr/guide/harnesses/) |
| Chat, use commands and steer a running agent | [Console](https://broccolito.github.io/pyptr/guide/console/) |
| Work in notebooks | [Jupyter](https://broccolito.github.io/pyptr/guide/jupyter/) |
| Set defaults, scopes and permissions | [Configuration](https://broccolito.github.io/pyptr/guide/configuration/) |
| Call MCP servers, or serve your Python session | [MCP](https://broccolito.github.io/pyptr/guide/mcp/) |
| Look up a function | [Reference](https://broccolito.github.io/pyptr/reference/ask-peter/) and [cheat sheet](https://broccolito.github.io/pyptr/cheatsheet.html) |
| Give an agent the essentials | [Cheat sheet for agents](https://broccolito.github.io/pyptr/agent-sheet/) and [llms.txt](https://broccolito.github.io/pyptr/llms.txt) |

## Why Peter?

pyptr reads "py peter": a grammar for Peter, your agent in Python. The name honors two Peters. Peter
Naur edited the ALGOL 60 report, which defined the language's syntax in a readable grammar notation now
called Backus-Naur Form; in that spirit, pyptr records sessions as runnable documents. Peter Cathcart
Wason studied human reasoning, and his dual-process account with Jonathan Evans inspires pyptr's
System 1 and System 2, names for software roles that imply nothing about human cognition. See
[Why Peter?](https://broccolito.github.io/pyptr/guide/why-peter/) for the history and sources.

## License and acknowledgments

pyptr is licensed under the Apache License 2.0. Third-party notices are in
[NOTICE](https://github.com/Broccolito/pyptr/blob/main/NOTICE) and
[COPYRIGHTS](https://github.com/Broccolito/pyptr/blob/main/src/pyptr/data/COPYRIGHTS). pyptr is the Python
counterpart of the R package [gptr](https://github.com/Broccolito/gptr).

pyptr was inspired by Mario Zechner's 'pi' coding agent. The tool descriptions, edit guidelines and
prompt-template grammar are derived from 'pi', the model catalog from models.dev and the secret patterns
from gitleaks, and the System 1 emulation prompt follows TypeSafe AI's system-one-adapter-python. All
four are MIT-licensed. Anthropic, OpenAI, Google, TypeSafe AI, Ollama and the vendors of the command-line
tools are third-party services; pyptr is not affiliated with or endorsed by them.
<!-- --8<-- [end:body] -->
