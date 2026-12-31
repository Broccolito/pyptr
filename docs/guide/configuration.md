---
title: "Configuration"
description: "Settings, scopes and precedence; environment variables and credentials."
---

# Configuration

pyptr works without any configuration beyond a [model](models.md). This page covers what you can change,
where each choice is kept, and what a project that you downloaded may decide for you: very little, until
you trust it. [Setup and status](../reference/setup.md) lists the functions with all their arguments.

## Scope and precedence

A setting can come from several places:

<figure markdown="span">
  ![Diagram: settings layers, from the call argument over the session, the project file and the user file down to the defaults](../assets/figures/settings-layers.svg#only-light){ width="432" }
  ![Diagram: settings layers, from the call argument over the session, the project file and the user file down to the defaults](../assets/figures/settings-layers.svg#dark){ width="432" }
  <figcaption markdown="span">The strongest layer that sets a value wins: the call, then `pyptr.config()` for this Python session, the project's `.pyptr/settings.json`, your `~/.pyptr/settings.json` and the defaults. Until you trust a project, its file can only make settings stricter.</figcaption>
</figure>

The layers match how long a choice should last. Your usual model belongs to you, the budget of a study
to its project, and a lower turn limit for one experiment to this Python session.

`pyptr.config()` changes settings. Without a `scope` the change lasts until Python ends:

```python
import pyptr
from pyptr import peter

pyptr.config(max_turns=30, budget={"cost": 2})
settings = pyptr.config()
settings["max_turns"], settings.sources["max_turns"], settings.sources["mode"]
```

```text
(30, 'session', 'default')
```

`pyptr.config()` alone prints every setting with its value and the layer it came from. Start there when
pyptr does something you did not expect. After a change, only the settings you changed are printed; the returned value
still holds all of them.

| `scope=` | Kept in | For |
|---|---|---|
| `"session"` | this Python process | trying something out |
| `"project"` | `.pyptr/settings.json` in the project | choices that belong to one analysis |
| `"user"` | `~/.pyptr/settings.json` | your own habits, in every project |

Arguments of a call are stronger still: `peter("...", mode="plan", budget={"cost": 0.5})` holds for that
call. A few choices last as long as the [session](models.md#work-with-a-session) that the call starts,
such as its model and mode.

A dictionary changes only the names it contains. `None` removes your value, so that the next layer counts
again. A misspelled name or a wrong value is an error, and then nothing is changed:

```python
pyptr.config(max_turns=None)
try:
    pyptr.config(max_turn=30)
except pyptr.ConfigError as error:
    print(error)
```

```text
Unknown setting "max_turn".
Did you mean "max_turns"?
```

The files are plain JSON and may be edited by hand. Names with a dot can be nested:

```json
{
  "model": "anthropic/claude-sonnet-5-6",
  "budget": {"cost": 2},
  "undo": {"turns": 50}
}
```

A file that cannot be read, or that holds a value pyptr refuses for a setting it knows, stops the next run with a
`ConfigError` that names the file, because a rule in it would otherwise be lost. A name that pyptr does not know only
gives a warning.

Only you change settings. If code that the model wrote calls `pyptr.config()`, `pyptr.trust()`,
`pyptr.login()` or `pyptr.load_env()`, it gets a `PermissionDenied`, in every mode.
[Security](security.md#what-the-agent-can-never-change) names the two cases that are not refused.

### Trust a project

The project is the nearest folder upwards that has `.pyptr`, `.git` or `pyproject.toml`, else the
working directory. A marker that another user put into a folder everybody may write, such as `/tmp`, does not count. Your
home folder is never a project. The files of a project can instruct the model, start programs as MCP servers and change
settings. That is what you want in your own repository, and a risk in one you have just cloned. So pyptr reads them only
after you trust the project:

```python
pyptr.config(max_turns=10, mode="manual", scope="project")  # with a warning
before = pyptr.config()["max_turns"], pyptr.config()["mode"]

pyptr.trust()
before, pyptr.config()["max_turns"]
```

```text
((50, 'manual'), 10)
```

Before you trusted it, the project could lower the mode to `manual`, because that is stricter, but
its turn limit was ignored. With somebody at the keyboard, pyptr asks about trust at the first prompt in
a project that has such files.

Trust covers instructions (`AGENTS.md`, `CLAUDE.md`, `.pyptr/PETER.md`), settings, skills, agents, plugins,
MCP servers and `.env`. It ends when a file that can change settings, start a program or run code is added,
changed or deleted, for example by `git pull`; pyptr then names the file and asks again. In `.pyptr/` these
are `settings.json`, `mcp.json`, `SYSTEM.md`, `.env`, `agents/` and `plugins/`, and in the project its `.env`
and the MCP files of other agents, such as `.mcp.json`. A plugin that the project's settings name in another
folder of the project ends trust when its code (`extensions/*.py` or the one file), `plugin.json`,
`.mcp.json` or another file that `mcpServers` in `plugin.json` names changes. A change to `AGENTS.md`,
`PETER.md`, a skill or a prompt template does not end trust, so look at those after you pull. What you change
through pyptr, as with `pyptr.config()` or `pyptr.permissions()`, keeps it. `pyptr.trust(check=True)` tells the state without changing it, and
`pyptr.trust(revoke=True)` ends it.

Even a trusted project cannot do three things: set the mode `yolo`, allow Ollama's remote models, or send
a provider's requests to another address without a question of its own.

`pyptr.setup("project")` prepares a project of your own. It makes `.pyptr/` with a `PETER.md` for
instructions and folders for skills and agents, and offers to trust it. Git ignores the rest of `.pyptr/`,
where the recorded sessions are.

### Consent

pyptr asks once per provider whether prompts and session context may go there, and keeps the answer in
your user settings. A project cannot give that consent, and a script without it stops:

```text
Sending prompts and session context to OpenAI has not been allowed yet.
To allow it, run in a terminal: pyptr setup openai --ack
```

To take it back: `pyptr.config(consent={"openai": False}, scope="user")`. Local models need no consent.

The setting `context` limits what a request says about your objects: `"summary"` describes them, `"names"` only
names them, and `"none"` leaves them out. It does not limit your prompt or what the agent's code prints.
[Security and privacy](security.md#data-sent-to-providers) lists who receives what, and how to look before you send.

### Where files are

| In `.pyptr/` of the project | Holds | In Git |
|---|---|---|
| `PETER.md`, `skills/`, `agents/` | instructions, skills and agents | yes, after `pyptr.setup("project")` |
| `settings.json`, `mcp.json`, `prompts/`, `plugins/`, `SYSTEM.md` | what you configure for the project | if you [add them](skills-plugins.md#share-through-git) |
| `sessions/` | each session as `.ipynb` and `.jsonl`, long outputs, and copies for undo | no |
| `plans/`, `artifacts/`, `cache/` | proposed plans, versions of apps, stored answers of typed decisions | no |
| `.env` | keys for this project | never |

`~/.pyptr/` holds your own `settings.json`, `mcp.json`, `AGENTS.md`, `SYSTEM.md`, `skills/`, `agents/`, `prompts/` and
`plugins/`, which count in every project, and what only pyptr writes: `auth.json` with your keys, `trust.json`, the
history of the chat, the served sessions and a cache. The environment variable `PYPTR_HOME` names another folder.

## Settings by purpose

Names with a dot belong to a group: `pyptr.config(undo={"turns": 50})`.

### Models

| Setting | Default | Meaning |
|---|---|---|
| `model` | none | The [chat model](models.md#name-a-model) for calls that name none. `setup()` writes it. |
| `small_model` | none | A cheaper model that summarizes long sessions. Unset, the session's own model does it. |
| `system1` | none | The model for [typed decisions](system-one.md). |
| `providers` | `{}` | Addresses, key variables, headers and models of [your own servers](models.md#a-server-of-your-own). |
| `cli_path` | `{}` | Where the `claude` and `codex` commands are, if not on your `PATH`. |

### What a run may do

| Setting | Default | Meaning |
|---|---|---|
| `mode` | `"auto"` | The [permission mode](#modes): `plan`, `manual`, `edits`, `auto` or `yolo`. |
| `permissions.allow`, `.ask`, `.deny` | `[]` | Your rules. `pyptr.permissions()` is easier. |
| `noninteractive_ask` | `"deny"` | With nobody to ask, refuse the action and go on, or `"stop"` the run. |
| `interactive` | none | Whether somebody can answer. Unset, pyptr finds out from the terminal or the notebook. |
| `budget` | `{}` | Limits per call for `cost`, `tokens`, `turns` and `runs`, the rounds of `until=`. |
| `max_turns` | `50` | Model requests per call. |
| `max_turns_console` | `200` | The same for a prompt in the terminal chat. |
| `max_nested_calls` | `20` | `peter()` calls to an agent that one piece of agent code may make. Typed decisions do not count. |
| `subagents.max_depth` | `1` | How deep agents may start agents: 0, 1 or 2. |
| `subagents.max_active` | `8` | Sub-agents at work at one time. |

### What the model sees

| Setting | Default | Meaning |
|---|---|---|
| `context` | `"summary"` | What is told about your objects: `summary`, `names` or `none`. |
| `prompt_secrets` | `"redact"` | A key in your prompt is replaced by its name, or `"ask"`: also ask before the prompt is sent. |
| `compact_at` | `[0.6, 200000]` | When older turns are summarized: a share of the context window or a number of tokens, whichever comes first. |
| `result.tokens` | `4000` | Output of one tool call that the model gets. |
| `result.images` | `3` | Figures of one tool call that the model gets. |
| `result.image_side` | `1568` | Longest side of a figure, in pixels. |

### Undo, recordings and display

| Setting | Default | Meaning |
|---|---|---|
| `undo.turns` | `20` | Turns that can be undone. |
| `undo.memory` | `1000000000` | Bytes of memory for copies of objects, 1 GB. |
| `undo.capture_max` | `100000000` | Most bytes copied for one changed object, and for the files of one call, 100 MB. |
| `record` | `true` | Keep each session as a notebook in `.pyptr/sessions/`. |
| `record_outputs` | `200` | Lines of each output kept in the notebook. |
| `cache_commit` | `false` | Let Git take the stored answers of typed decisions. |
| `replay` | `"auto"` | When a [recorded answer](replay.md) is used: `auto`, `replay`, `live` or `off`. |
| `quiet` | `false` | Show nothing and ask nothing. |
| `verbose` | none | Show progress: always, never, or `"all"` for the reasoning too. Unset, only when somebody is there. |

### Skills, plugins and MCP

| Setting | Default | Meaning |
|---|---|---|
| `skills.paths` | `[]` | More folders with [skills](skills-plugins.md). |
| `skills.budget` | `1500` | Tokens for the list of skills in the prompt. |
| `plugins` | `[]` | More plugin folders. `"-name"` turns a plugin off. |
| `mcp.exposure` | `"python"` | How the model reaches [MCP](mcp.md) tools: `python`, `direct`, `deferred` or `hidden`. |
| `mcp.budget` | `1500` | Tokens for the list of MCP tools in the prompt. |
| `mcp.import` | seven agents | Whose MCP servers are found: `claude-code`, `claude-desktop`, `codex`, `cursor`, `vscode`, `pi`, `gptr`. |

### Requests

| Setting | Default | Meaning |
|---|---|---|
| `connect_timeout` | `20` | Seconds to reach a server. |
| `first_byte_timeout` | `600` | Seconds until a reply starts. |
| `idle_timeout` | `300` | Seconds of silence within a reply. |
| `max_attempts` | `4` | Tries of a request that fails for a passing reason before its reply begins. A reply that breaks off later is asked for again up to two times. |
| `max_retry_delay` | `60` | Longest wait between two tries, in seconds. A server that asks for more ends the call. |
| `s1_max_active` | `8` | Typed decisions asked at one time. |
| `s1_max_elements` | `10000` | Most inputs of one typed decision. |
| `wire_log` | `false` | Write requests and replies to `~/.pyptr/cache/wire.jsonl`, with known secrets replaced. For debugging: it holds your prompts. |

If a slow model ends with "went silent", raise `first_byte_timeout` or `idle_timeout`.

## Environment and credentials

These environment variables change pyptr itself:

| Variable | Meaning |
|---|---|
| `PYPTR_HOME` | Your pyptr folder, in place of `~/.pyptr`. |
| `PYPTR_PROJECT_ROOT` | The project folder, in place of the search. |
| `PYPTR_REPLAY` | The setting `replay` for this process, as in `PYPTR_REPLAY=replay python analysis.py`. |

API keys come from the [variables of the providers](models.md#api-providers) or from `pyptr.setup()`, which
keeps them in `~/.pyptr/auth.json`, readable only by you. With `scope="keyring"` a key goes into the
credential store of your system (it needs the [extra](../index.md#installation) `pyptr[keyring]`), and with `scope="session"` it is not written
anywhere. `pyptr.logout("openai")` removes a stored key; it cannot remove one from your environment.

Never put a key into a script, a notebook or a settings file, where it will be shared with the analysis.
If a lab keeps its keys in a `.env` file, load it:

```python
import os
import tempfile
from pathlib import Path

shared = Path(tempfile.mkdtemp())   # stands for a folder outside the project
(shared / "lab.env").write_text("DEMO_SERVICE_TOKEN=demo-not-a-real-token-4821\n")

report = pyptr.load_env(shared / "lab.env", set_env=False)
[variable.name for variable in report.variables], "DEMO_SERVICE_TOKEN" in os.environ
```

```text
(['DEMO_SERVICE_TOKEN'], False)
```

The report prints the names with a short fingerprint of each value, never a value. By default the
variables are also set for Python and the programs it starts; `set_env=False` gives them to pyptr alone.
A variable that is already set keeps its value unless you pass `override=True`. A file inside a project is
read only when you trust the project, and pyptr finds `.pyptr/.env` and `.env` of a trusted project
by itself.

Known secrets do not reach the model. pyptr replaces them by their names in prompts, tool output and
recorded sessions:

```python
print(pyptr.redact("curl -H 'X-Token: demo-not-a-real-token-4821' example.org"))
```

```text
curl -H 'X-Token: [secret:DEMO_SERVICE_TOKEN]' example.org
```

### Find a key that reached a file

pyptr can only replace a secret it knows: one in the environment, one that `setup()` stored, one that this
Python process has loaded or used, or a text in the form of a common key. A log or a session written before the key was loaded may still
hold it. `pyptr.scrub()` searches what pyptr keeps for the project, or a file or folder you name, and reports
the names and counts. The file of `pyptr.record()` that is in use is searched too. Name earlier recordings and exported
scripts yourself: `pyptr.scrub("analysis.ipynb")`.

```python
log = Path("notes.log")
log.write_text("connected with demo-not-a-real-token-4821\n")

pyptr.scrub(log)
```

```text
['notes.log: DEMO_SERVICE_TOKEN (1)']
```

`write=True` replaces what was found:

```python
pyptr.scrub(log, write=True)
print(log.read_text())
```

```text
connected with [secret:DEMO_SERVICE_TOKEN]
```

Run it before you share a folder of sessions. The copies for undo in `.pyptr/sessions/undo` are your own files: they
are reported and stay as they are. Remove that folder, and with it the undo, before you share the sessions. If a key did
leave your computer, replacing the text is not enough: revoke the key with its provider. [Security and privacy](security.md#secrets-and-redaction) says how pyptr keeps keys
out of prompts and files, and what it cannot recognize.

## Modes

The mode decides what runs without asking you. `auto` is the default, since an agent that asks about
each step teaches you to answer without reading; it stops you only for actions that are hard to take back.

| Mode | Runs without asking | Use it to |
|---|---|---|
| `plan` | what only reads the project or assigns new names; the rest is refused | get a plan before anything changes |
| `manual` | what only reads the project or assigns new names | watch each step on data you cannot replace |
| `edits` | the same, and the `write` and `edit` tools inside the project | work on code in a Git repository |
| `auto` | everything but critical actions | do an analysis |
| `yolo` | also reading secrets and changing configuration; the other critical actions still ask | work in a container that you can throw away |

A critical action is hard to take back or touches what pyptr protects: deleting the project or files outside it
that the run did not make, leaving the project folder, clearing the namespace, connecting after using a secret,
reading a secret, and changing the files that configure Python, Git, the shell or pyptr.
[Security and privacy](security.md#modes) has the exact table. Some things are
refused in every mode: ending Python, showing a secret, and changing pyptr's settings or trust.

In `plan` mode the agent's attempt to write a file is refused:

```python
write = pyptr.fake([
    {"name": "python", "args": {"code": "open('fit.txt', 'w').write('slope 1.76')"}},
    "Plan: write the slope to fit.txt.",
])
peter("Save the slope.", mode="plan", model=write)
Path("fit.txt").exists()
```

```text
False
```

A common way to work is to ask for a plan, read it, and go on in the same session:
`plan = peter("...", mode="plan")`, then `plan("Go ahead.", mode="auto")`.

Rules refine a mode. They name an action and a pattern, and `deny` beats `ask`, which beats `allow`. In a
study with raw data that must never change:

```python
pyptr.permissions(
    allow="write(results/**)",
    ask="sh(git push*)",
    deny="write(data/raw/**)",
    scope="session",
)
```

```text
deny  write(data/raw/**)  [session]
ask   sh(git push*)  [session]
allow write(results/**)  [session]
```

Without `scope`, rules go into the project's settings, so that they stay with the data; `allow` rules count there
only while you trust the project. A rule can also name a Python function, `python(fn:os.remove)`, a host,
`net(*.example.org)`, or an MCP tool, `mcp(github.search_issues)`. [Security and
privacy](security.md#your-own-rules) lists every kind of rule and shows how to ask what a piece of code would do.

## Limits

- Modes and rules are a guard against mistakes, not a sandbox. Compiled code and programs that Python
  starts are judged by what the call says, not by what they do. For code you do not trust, use a container.
- Secrets are recognized by the names of environment variables and files and by typical forms of keys. A password in
  `config.yml`, in a file with a harmless name or in a Python variable is not noticed.
- `pyptr.scrub()` reads UTF-8 text. It passes over other files, over files inside a folder that it cannot read, and over
  `.env` files, where keys belong. In JSON files it looks at texts, not at numbers.
- `login()` stores a key without testing it; `setup()` has the provider check it first.
- pyptr makes the folder `.pyptr/` wherever you first record a session, also in a folder that has no
  project files. In your home folder, and in a project that cannot be written (with a warning), sessions go to a
  temporary folder that is removed when Python ends.
- On a file system without file locks, as some clusters have, two processes that change the same settings file at the
  same moment can lose one of the two changes.
