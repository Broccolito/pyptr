---
title: "Changelog"
description: "What changed in each release of pyptr."
---

# Changelog

## 0.1.0

The first version. pyptr is the Python counterpart of the R package
[gptr](https://github.com/Broccolito/gptr): the same ideas, built from Python's own means. It needs
Python 3.12 or later and has no compiled code. It contains:

### The agent and your objects

- `peter()` runs a coding agent in the running Python process. It works on the objects already in memory
  and returns a `Session` with the answer, the result as a Python object, and the names it made. Calling
  the session, or `session | "..."`, adds a turn; `fork()`, `rewind()`, `steer()` and `cancel()` control it.
- Calls can stream events, run in the background or be awaited, and `returns=` checks the type of the result.
- Long conversations are summarized before the model's window is full, and the recording keeps all of them.
  A run stops after 50 model requests, 200 in the terminal chat, unless `max_turns=` says otherwise, and `budget=` limits
  its cost or tokens. There is no cost limit by default.
- Sub-agents share your objects: teams of named agents, one agent per element with `parallel=`, and
  different tasks at once with `pyptr.parallel()`.
- Inside its code the agent has helpers for files, search, shell commands, background programs, SQL on data
  frames, figures and apps. `peter.app()` serves a Shiny for Python or other ASGI app on the live objects.

### Typed decisions

- A decision model answers one question per input: yes or no, one of your `choices=`, or a score on
  `levels=`, each with a probability. A list or a pandas or polars column gives one answer per element, a data
  frame one per row, and `min_confidence=` leaves uncertain ones open.
- Decisions come from hosted Jev, a local Clef model through Ollama, or a chat model with `emulate:`.
  Answers are cached in the project, so that the same question about the same input is asked once.

### Recordings that run again

- Every session is recorded as a Jupyter notebook, and `pyptr.record()` writes to a notebook, a percent script
  or a Quarto document that you choose.
- `pyptr.replay()` runs the recorded code without a model, and `pyptr.export()` writes a plain script. A script that
  names its recording with `pyptr.record()` gets the answers from it when it runs again.
- `pyptr.resume()` goes on with the conversation of an earlier Python session, and a replay of its notebook makes the
  objects again.
- `until=` and `/goal` repeat work until a condition holds, `/loop` until a round has nothing left to do, and
  `pyptr.improve()` revises a document in rounds and keeps the best version. Each stops after five rounds unless you
  set another number.

### Harnesses and coaching

- `pyptr.tailor()` fixes arguments, rules and guidance in a harness that is called like `peter`, and that
  saves to one YAML file.
- `pyptr.coach()` runs your task in separate processes, lets models propose better guidance, and keeps it only
  when a new run passes pyptr's checks and the `check=` you give. The result can be coached again.

### Models, setup and permissions

- Anthropic, OpenAI, Google, DeepSeek, Mistral, xAI, Groq, Cerebras, Together, Fireworks, OpenRouter, Azure
  and Amazon Bedrock; Ollama, LM Studio, llama.cpp and vLLM; other servers with an OpenAI-compatible API; and
  an existing Claude Code or Codex login. `pyptr.setup()` connects each of them, and `pyptr.fake()` is a scripted
  model for tests and examples without a key.
- Five permission modes, `plan`, `manual`, `edits`, `auto` (the default) and `yolo`, with rules of your own.
  Changes to objects and files can be undone within stated limits.
- A remote provider needs your consent, `pyptr.prompt()` shows what pyptr would send, and known secrets are replaced in
  what is sent and recorded.
- The instructions, skills, plugins and MCP servers of a project are used only after `pyptr.trust()`. Until then its
  settings can only make pyptr stricter.

### Where you work

- A chat in the terminal, with `peter()` or the `pyptr` command, and `%peter` and `%%peter` in Jupyter.
- In a script that you start in a terminal and whose output goes to a file or a pipe, the lines of a run go to standard
  error and questions go to the terminal, so the file holds only what the script prints.
- MCP in both directions: Peter calls the tools of MCP servers as Python functions, and `pyptr.serve()` lets
  Claude Code, Codex, Biorouter and other agents work on your live objects through `pyptr mcp`. There is a plugin for
  Claude Code and Codex, and an extension for Biorouter.
- Skills, agent files and plugins, and decorators for tools, hooks, permission policies, chat commands, prompt blocks,
  providers, routers, describers and undo copiers.

### What is public

Public are the names in `pyptr.__all__`, the members of `peter`, and what the reference pages describe, with the files
they describe. Names that begin with an underscore, the modules `pyptr._*`, and attributes that the reference does not
list are internal and can change in any release.

### Known limits

- The permission check is advisory and not a sandbox.
- Code of agents runs one call at a time in a process, also in a team; only the requests to models overlap.
- Real models have been tried on these routes: Jev, Claude Code, Codex, and OpenAI and Bedrock models behind a gateway.
  The others are tested against simulated servers.
- Tests run on Linux with Python 3.12 to 3.15 and on macOS with Python 3.13. Windows has not been tested.
