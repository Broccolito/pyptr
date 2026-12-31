---
title: "Changelog"
description: "What changed in each release of pyptr."
---

# Changelog

## 0.1.0

The first version. pyptr is the Python counterpart of the R package
[gptr](https://github.com/Broccolito/gptr): the same ideas and features, built from Python's own means.
It contains:

### The agent and your objects

- `peter()` runs a coding agent in the running Python process. It works on the objects already in memory
  and returns a `Session` with the answer, the result as a Python object, and the names it made. Calling
  the session, or `session | "..."`, adds a turn; `fork()`, `rewind()`, `steer()` and `cancel()` control it.
- Calls can stream events, run in the background or be awaited, and `returns=` checks the type of the result.
- Long conversations are summarized before the model's window is full, and the recording keeps all of them.
  `budget=` and `max_turns=` limit a run.
- Sub-agents share your objects: teams of named agents, one agent per element with `parallel=`, and
  different tasks at once with `pyptr.parallel()`.
- Inside its code the agent has helpers for files, search, shell commands, background programs, SQL on data
  frames, figures and apps. `peter.app()` serves a Shiny for Python or other ASGI app on the live objects.

### Typed decisions

- A decision model answers one question per input: yes or no, one of your `choices=`, or a score on
  `levels=`, each with a probability. A list or a pandas or polars column gives as many answers, and
  `min_confidence=` leaves uncertain ones open.
- Decisions come from hosted Jev, a local Clef model through Ollama, or a chat model with `emulate:`.
  Answers are cached in the project, so that the same question about the same input is asked once.

### Recordings that run again

- Every session is recorded as a Jupyter notebook, and `pyptr.record()` writes to a notebook, a percent script
  or a Quarto document that you choose.
- `pyptr.replay()` runs the recorded code without a model, `pyptr.export()` writes a plain script, and a
  script that calls `peter()` is answered from its recording when it runs again.
- `until=` and `/goal` repeat work until a condition holds, `/loop` until a round has nothing left to do, and
  `pyptr.improve()` revises a document in rounds and keeps the best version.

### Harnesses and coaching

- `pyptr.tailor()` fixes arguments, rules and guidance in a harness that is called like `peter`, and that
  saves to one YAML file.
- `pyptr.coach()` runs your task in separate processes, lets models propose better guidance, and keeps it only
  when a new run passes pyptr's checks and yours. The result can be coached again.

### Models, setup and permissions

- Anthropic, OpenAI, Google, DeepSeek, Mistral, xAI, Groq, Cerebras, Together, Fireworks, OpenRouter, Azure
  and Amazon Bedrock; Ollama, LM Studio, llama.cpp and vLLM; other servers with an OpenAI-compatible API; and
  an existing Claude Code or Codex login. `pyptr.setup()` connects each of them.
- Five permission modes, `plan`, `manual`, `edits`, `auto` (the default) and `yolo`, with rules of your own.
  Remote providers need your consent, known secrets are replaced in what is sent and recorded, and
  changes can be undone within stated limits.

### Where you work

- A chat in the terminal, with `peter()` or the `pyptr` command, and `%peter` and `%%peter` in Jupyter.
- When standard output is not a terminal (`> file`, `| tee log`), the lines of a run go to standard error and questions
  go to the terminal, so the file holds only what the script prints.
- MCP in both directions: Peter calls the tools of MCP servers as Python functions, and `pyptr.serve()` lets
  Claude Code, Codex and Biorouter work on your live objects through `pyptr mcp`.
- Skills, agent files and plugins, and decorators for tools, hooks, commands, providers and describers.

### What is public

Public are the names in `pyptr.__all__`, the members of `peter`, and what the reference pages describe, with the files
they describe. Names that begin with an underscore, the modules `pyptr._*`, and attributes that the reference does not
list are internal and can change in any release.

### Known limits

- The permission check is advisory and not a sandbox.
- Code of agents runs one call at a time in a process, also in a team; only the requests to models overlap.
- Tests run on Linux and macOS. Windows has not been tested.
