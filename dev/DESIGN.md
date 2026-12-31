# pyptr design

pyptr is gptr for Python: a coding agent that lives inside your running Python process and works on
the objects already in memory. Same ideas and user-facing features as gptr, rebuilt from Python's own
mechanisms. It is not a line-by-line translation.

Status: draft 1 (decisions D1-D26). `dev/briefs/` holds what each part of gptr does and what was learned;
`dev/CONTRACT.md` (next) fixes the interfaces.

## Pillars (equal weight, same as gptr)

1. **Live objects.** The agent runs code in the caller's namespace. Data is loaded once.
2. **System 1 and System 2.** Typed decision models return Python values; conversational agents return a session.
3. **Replayable sessions.** Every session is recorded as a Jupyter notebook you can open, run again and search.
4. **Recursive self-improvement.** A harness is coached on your task, kept only when checks pass, and can be coached again.

## Rules

- Simplicity first. The smallest design that gives the feature. One general rule over many special cases.
  No redundant code, options, wrappers, comments or text.
  Target: at most 30,000 code lines for everything. This is guidance, and the maintainer may adjust it.
- Every gptr feature a user can see has a counterpart, or a line in `dev/PARITY.md` saying why not.
- Python 3.12 or later (3.11 has no audit event for a new thread, so the gate could not follow threads there; prototype 17). Typed (`py.typed`), `ruff` clean, `mypy` clean on the public API.
- Runtime dependencies: `httpx2`, `prompt_toolkit`, `rich`, `pyyaml`, `markdown-it-py` (which `rich` installs anyway; used to make model text safe in notebooks). Nothing else without a recorded reason.
  Extras: `pyptr[jupyter]`, `pyptr[app]`, `pyptr[keyring]`. No LLM framework or vendor SDK, and no `mcp` SDK.
- `import pyptr` is fast (under 50 ms) and has no side effect: no files, network, threads, hooks or patches.
- Tests are offline, through a scripted fake provider. Live tests run only with `PYPTR_LIVE_TESTS=1`.
- Text the user reads is minimal, plain and specific.
- Never print, log or commit keys.

## Decisions

| # | Topic | Decision |
|---|---|---|
| D1 | Entry point | `from pyptr import peter`. `peter("task", df, model=...)` runs and returns a `Session`. `peter()` opens the chat. `pyptr` on the command line opens the chat with a fresh namespace. |
| D2 | Pipe | `peter("a") \| "b" \| "c"` adds turns to the same session (`Session.__or__`). `session("b", model=...)` is the same with options. Forking is explicit: `session.fork()`. |
| D3 | Namespace | The caller's globals (module, REPL, IPython `user_ns`). Called inside a function: one merged dict of globals and locals; changed locals are written back through PEP 667 `f_locals` on 3.13+, and are always in `session.objects`. `ns=` overrides. |
| D4 | Loop | Synchronous generator of events on the calling thread, so agent code runs where the user's code runs and Ctrl-C works. `peter.stream()` yields the events; `await peter.aio(...)` runs it for async callers; events are not iterated asynchronously. |
| D5 | Model-facing tools | `python`, `read`, `edit`, `write`, and `ask` when a person can answer. Everything else is a method of the `peter` object used inside `python`: `peter.sh`, `bg`, `jobs`, `grep`, `find`, `ls`, `describe`, `sql`, `mcp.<server>.<tool>`, `app`, `ret`, `compact`, `help`, and `peter("...")` for sub-agents. |
| D6 | Evaluator | Own evaluator: `ast` parse, statements run in order, last expression shown (Jupyter's rule), stdout, stderr, warnings, figures and rich reprs captured, traceback cut to the agent's frames, source registered with `linecache`. IPython input transforms (`%`, `!`) when IPython is loaded. Top-level `await` works. |
| D7 | Gate | Runtime first: one `sys.addaudithook` hook, active only while agent code runs, sees the real operation (open for writing, remove, rename, rmtree, Popen, chdir, connect, input) with its real path or argv, however the code spelled it. It allows, asks or refuses at that moment. A small static `ast` pass gives the approval preview, the manual-mode read-only list and the few things audit events miss. |
| D8 | Modes | `auto` (default), `manual`, `edits`, `plan`, `yolo`, with user rules `py:`, `sh:`, `path:`. The policy is a short list in the docs, and the code implements exactly that list. Advisory, not a sandbox. |
| D9 | Undo | Names rebound: old reference restored, free. In-place changes: a pre-image per touched object through `functools.singledispatch` (pandas copy-on-write views, numpy copy, shallow containers), inside a size budget; what cannot be undone is named. Files: the audit hook saves the old content before the first write. |
| D10 | System 1 | `peter(question, x, model="jev")`, local Clef through Ollama, or any chat model with `emulate:`. One input gives one value: an `int` that is truthy or falsy, a `str` choice, or a `float` score, each with `.prob`. A list, array or Series gives a sequence of them that converts to NumPy and pandas and keeps the index. `choices=` accepts a list, `Enum` or `Literal`. |
| D11 | Typed results | `returns=` takes a type. System 1 picks its decision kind from it; for an agent it checks the object passed to `peter.ret()`. |
| D12 | Recording | Session events go to `.pyptr/sessions/<time>_<id>.jsonl` (source of truth) and `.pyptr/sessions/<time>_<id>.ipynb` (written from it as it goes): prompts and answers as Markdown cells, executed code as code cells with outputs, failed code tagged `raises-exception`, refused or undone code of the model not runnable. On by default; no question asked. In the home folder sessions stay in the temp directory. |
| D13 | Replay | `pyptr.replay("x.ipynb")` runs the recorded code in the current namespace with no model call. A script or notebook that contains `peter()` calls can be replayed too: calls are answered from the recording by prompt and order. `live=True` asks the model again. `pyptr.export()` writes a plain `.py`. `pyptr.record("analysis.ipynb")` picks the file (`.ipynb`, `.py` percent format, `.qmd`). |
| D14 | Compaction | At 60% of the window or 200,000 tokens, whichever is first (`compact_at`). The recording is never shortened; the prompt names the file and the agent searches it. The agent can call `peter.compact()`. |
| D15 | Limits | No default token or dollar limit. `budget=` sets one. |
| D16 | Sub-agents | Threads in the same process, sharing objects by reference: a child sees the parent's names and writes to its own layer; results come back as objects, not text. `pyptr.parallel([...])`, `peter(..., background=True)`, `session.wait()`, `await session`. |
| D17 | Self-improvement | `pyptr.tailor(peter, mode=, rules=, note=, skills=, review=)` returns a `Harness` called like `peter`. `pyptr.coach(task, data, harness=, check=)` runs the task in separate processes, revises the coaching, keeps a revision only when it passes. Harnesses save to one readable file and can be coached again. |
| D18 | Providers | Own adapters over `httpx2` with streaming, tools, images, thinking, caching, usage and cost: Anthropic, OpenAI Responses, OpenAI-compatible chat, Google, Bedrock, Azure, Ollama, and every gateway gptr lists. Claude Code and Codex subscription routes. |
| D19 | MCP client | stdio and streamable HTTP, OAuth, configuration found in the usual files of other agents. Tools are Python functions: `peter.mcp.github.search_issues(query=...)`. |
| D20 | MCP server | `pyptr.serve()` serves the live session over HTTP on localhost with a token. `pyptr mcp` is the stdio server for Claude Code, Codex, Biorouter and others: it joins a served session, or keeps its own namespace when there is none. Tools cover use (run Python, describe, read the history, ask Peter) and setup (status, guide, provider setup without ever seeing a key). |
| D21 | Setup | `pyptr.setup()`, `/setup`, `pyptr setup`: one function for every provider and for both kinds of default model, as in gptr's `setup-plan.md`. |
| D22 | Extension | Decorators: `@pyptr.tool`, `@pyptr.hook`, `@pyptr.command`, `@pyptr.provider`, `@pyptr.describer`. Tool schemas come from the signature and docstring. Packages ship plugins through the `pyptr.plugins` entry point. Built-ins use the same calls. Skills are `SKILL.md` folders; agents are Markdown files. |
| D23 | Console | Codex style: input line at the bottom, stays live while the agent works; Enter steers, Tab queues; no boxes or ornaments; gptr's glyphs and palette (ink #1c1e22, cream #f3f1ec, red #b85450 for System 1, blue #6c8ebf for System 2). |
| D24 | Jupyter | `%%peter` and `%peter` magics, `peter()` and `peter("...")` in cells, streamed Markdown output, tool calls folded, approvals through the kernel's input box, `session` shown richly. |
| D25 | Artifacts | `peter.app(id, app)` serves a Shiny for Python app (or any ASGI app) from a thread of the same process, on the live objects, and returns a screenshot and its errors. |
| D26 | Documentation | Site, guides, reference, examples and cheat sheets organised like gptr's, for people and for agents (`llms.txt`, an agent cheat sheet shipped in the package and shown by `peter.help()`). |
| D27 | Name | The library is `pyptr`, all lower case everywhere, read "py peter". The agent is Peter; the call is `peter()`. "A grammar for Peter" and both Peters (Naur and Wason) are credited as in gptr. It is not GPT. |
| D28 | Logo | gptr's mark without the hexagon (that shape stands for R packages) and without the name inside it, more compact, its colours moved slightly towards Python's blue and yellow. Same elements and meaning: the `>` prompt, the short System 1 bar, the tall System 2 block. The name sits beside the mark in a separate horizontal lockup, as pandas and SciPy do. |
| D29 | Docs site | A Python-native generator, with the API reference taken from docstrings, on GitHub Pages. The generator is chosen in `dev/briefs/21-python-state.md`. |

## Layout

```
src/pyptr/
  __init__.py  gateway.py  session.py  store.py  loop.py  types.py  config.py  events.py
  evaluate.py  workspace.py  describe.py  undo.py  gate.py  redact.py
  prompt.py    compact.py   tools/      system1.py
  providers/   auth.py      setup.py    mcp/
  notebook.py  replay.py    harness.py  coach.py  team.py  skills.py  plugins.py  app.py
  console/     jupyter.py   cli.py      data/
```
