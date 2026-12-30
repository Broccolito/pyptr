---
title: "Command line"
description: "The pyptr command: the chat, one answer in a pipe, setup, models, providers and MCP."
---

# Command line

The package installs one command, `pyptr`. It opens the chat without Python code around it, answers a prompt from a pipe, and does
the setup where you have a shell and no Python session. `python -m pyptr` is the same command; with several Python installations it
says which one is used.

- `pyptr`: Open the chat with a fresh namespace, or answer a prompt from standard input.
- `pyptr setup`: Set up a provider, a default model or the project folder.
- `pyptr models`: List the models.
- `pyptr providers`: List the providers and which are ready.
- `pyptr mcp`: Run the MCP server that other agents start.

`pyptr --version` prints the version, and `--help` works after every command.

## `pyptr`

In a terminal, `pyptr` opens the [chat](../guide/console.md) in the current folder. There are no objects yet: ask Peter to load a
file, or load it yourself with `!cells = pd.read_csv("cells.csv")` after `!import pandas as pd`. Modules in the folder can be
imported, as with `python`. The objects end with the command, and the [recording](../guide/replay.md) in `.pyptr/sessions/` stays.

With a prompt on standard input, it runs that prompt, prints the answer and ends. This makes it a part of a shell script:

```bash
echo "Describe cells.csv in one sentence." | pyptr
```

```text
Six doses; viability falls from 98 to 14.
```

Only the answer goes to standard output. The model and the mode are those of your [settings](../guide/configuration.md). Nobody can
answer a question here, so an action that would ask is refused and the run goes on. A longer job with limits of its own is better
written as a [Python script](../examples/unattended.md).

### `--json`

```bash
echo "Describe cells.csv in one sentence." | pyptr --json
```

This prints every [event](extension.md#messages-and-events) of the run as a line of JSON while it happens, for a program that follows the work:

```json
{"type": "run_end", "session": "se1cf99c43c", "turn": 1, "data": {"status": "done", "reason": null}, "ts": 1798540370.732915}
```

| Field | Holds |
|---|---|
| `type` | What happened: `text`, `tool_start`, `tool_end`, `usage`, `run_end` and others. |
| `session`, `turn` | Which session, and which of its prompts. |
| `data` | What belongs to this type, such as `delta` for `text`, or `name` and `args` for `tool_start`. Left out when it is empty. |
| `ts` | The time, in seconds since 1970. |

## `pyptr setup`

```text
pyptr setup [--key FILE] [--url ADDRESS] [--ack] [provider]
```

This is [`pyptr.setup()`](setup.md#connect-a-model) in the shell. Alone, it shows the list of providers and asks for what is missing. The
word after it can be a provider, a model that becomes the default, `mcp:` and the name of an [MCP server](../guide/mcp.md#authenticate)
to sign in to, or `project`, which makes the `.pyptr` folder of the current project.

| Option | Meaning |
|---|---|
| `--key FILE` | The file that holds the API key. The key itself is never an argument, because arguments stay in the shell history. |
| `--url ADDRESS` | The address of the provider, or the AWS region. |
| `--ack` | You allow sending prompts and session context to this provider. |

On a server or in a container, where nobody can answer, give all of it:

```bash
pyptr setup anthropic --key ~/keys/anthropic.txt --ack
```

If something is missing there, the command changes nothing and says what to run.

## `pyptr models`

```text
pyptr models [--refresh] [provider]
```

It lists the models by the full names that `model=` and `/model` take, one per line. A word limits the list to a provider, or to names
that contain it. `--refresh` fetches the lists from the providers anew.

```bash
pyptr models clef
```

```text
ollama/clef
ollama/clef-flash
```

No match prints a line on standard error and ends with [code 1](#exit-codes).

## `pyptr providers`

```text
pyptr providers [--check]
```

It lists each provider, whether it is ready, and what is missing otherwise. `--check` also asks each one whether it accepts your key.

## `pyptr mcp`

Claude Code, Codex and other agents start this command to work in a Python session that you opened to them with `pyptr.serve()`.
Without such a session it works in a Python process of its own, which has none of your objects. It speaks MCP on standard input and
output, so it does nothing useful when you type it yourself. [MCP](../guide/mcp.md) shows how to
register it.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | It worked. |
| 1 | It did not work: no model, an unfinished setup, an error of the provider. Errors go to standard error. |
| 2 | The words were wrong, or there was no prompt on standard input. |
| 130 | Stopped with Ctrl-C. |
