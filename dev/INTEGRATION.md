# Integration ledger

Decisions and loose ends for the integration steps (M1 after wave B, final after wave C). Unit reports are in
`dev/reports/`; `python3 dev/needs.py <unit>` lists what built units need from a unit. Tick a line when done.

## Decided by the orchestrator

- [ ] Timeouts: `_http` uses the `first_byte_timeout` setting until the first byte and `idle_timeout` after it when the
      caller passes no `timeout`; a local model that loads slowly must not fail at 120 s. (A1 has the settings, A4 ignores them.)
- [ ] Catalogue: `dev/catalog.py` imports from models.dev directly, and the shipped file is refreshed so the current
      models are listed (claude-opus-5-6, claude-sonnet-5-6, claude-fable-5-2 and their Bedrock ids are missing).
      Review the xai row (`supports_reasoning_effort`).
- [ ] One reply accumulator: `anthropic.py` and `openai.py` each have a Reply, an argument parser, an id cleaner and a
      schema instruction. Merge into one private module of `_providers`.
- [ ] Thread context: the evaluator's `Thread.start` patch carries the context (capture and gate) into threads. If the
      gate also wraps threads at `_thread.start_*` audit events, keep one mechanism only.
- [ ] `_typed` is the one dispatch for `describe` and `preimage`; remove any second copy.
- [ ] `_http._explain` and `_providers._offline` are used by adapters: make them public names.
- [ ] `peter.sh` waits in short polls so a stop reaches it on any thread (prototype 18).
- [ ] `data/COPYRIGHTS`: add notices for anything derived (gitleaks patterns, emulation prompt) or confirm none.
- [ ] `dev/PARITY.md` from the `parity_lines` of every report, plus: random state is shared with the user (no isolation).
- [x] `_lane.in_agent()` follows a context variable, so threads started by agent code are marked (done 2026-12-28).
- [ ] `_http.stream_bytes` reports reply headers (an `on_headers` callback); `_mcp/client.py` then drops its use of `_http._prepare` and `_http._unreachable`. `proc._spawn` and `proc._kill` become public names.
- [ ] The shared httpx2 client is closed at exit (ResourceWarning lines at the end of a test run).
- [ ] `mcp.import` default gains `gptr`; `_providers._credential` drops its `except ImportError` guard around `_auth`.
- [ ] Timeouts of a silent server: retryable for System 1 batches (brief 07) or final (now)? Decide with a live run.
- [ ] Sizes over budget, to revisit in the simplification pass: A1 1299/900, C5 1136/900, C7 1297/800, C4 819/700.
- [ ] Test server fixture shared through `tests/conftest.py` instead of one test file importing another.

## Rules for the kernel that came from adapters (B1, B2 read these through `needs.py`)

- Run tool calls only when `stop_reason == "tool_use"`.
- History is append-only; Thinking blocks (also empty ones) and `Message.meta["phase"]` go back unchanged.
- Turns that ended in error or aborted are left out of requests.
- Overflow is recognised from `Message.error` text; `request.session_id` is always set.

## Continuous integration (added 28 Dec)

- `.github/workflows/ci.yml`: tests on Ubuntu with Python 3.12 to 3.15 and on macOS with 3.13, ruff and mypy. Green at
  commit b911631 (1,223 tests). Its first run found one Linux-only defect: the edit tool's diff had uneven context, which
  GNU patch reads as an anchor to the start or end of the file. Fixed in `_tools/files.py::_diff`.
- [ ] Windows: not tested anywhere yet. The console prototype cannot work there as written (`Vt100Input`, `os.killpg`,
  SIGTSTP), so the chat uses the plain mode. Add a Windows job after integration, find what fails (signals, hard links,
  process groups, paths), then either fix or state the limits in the docs. Until then the classifier says OS Independent:
  correct it if Windows is not supported.
- [ ] Docs job (`.github/workflows/docs.yml`, unit D1) deploys only when started by hand until the guides are written.

## From C3 (CLI routes) and C13 (artifacts), 28 Dec

- [ ] `_providers._status` and `_setup._signed_in` look for the CLIs only on PATH: use `claude_code.CLAUDE.find()` and
  `codex.CODEX.find()`. `_providers.models("claude-code")` and `models("codex")` should call the adapter's `models()`.
- [ ] Make public (used across units): `proc._kill`, `_auth._open_browser`, `_workspace._place`; move
  `_mcp.namespace.Listing` to a shared module if a third user appears. `claude_code.py` imports `_start` and `_delta` of
  `anthropic.py`: make them public there or share them.
- [ ] `pyptr.jobs()` lists and stops apps through `_app.artifacts()`; after a rewind that restores `artifact.json`, say
  that the earlier version is not relaunched (or relaunch it).
- [ ] The `app` extra: decide whether it includes `playwright` (now only `shiny`). B2: one prompt line when shiny is
  installed, with `_app._root()`.
- [ ] `peter.ret()` on a CLI route: a turn ended by a tool is not resumed and has unknown usage, so every `returns=` run
  there starts a new CLI conversation next time. Check live; reading the CLI's result after the interrupt may recover it.
- [ ] Live checks the CLI routes still need (none was run): a Codex tool call over the loopback server, that Codex cannot
  run a command or change a file, `claude --resume` across processes, Claude's cost total across a resume.
- [ ] Sizes over budget: C3 968/800, C13 555/400. Test time of C3 about 27 s under load.
- [ ] An app launched by a person outside a run that needs an approval is refused (nobody to ask): give it the plain
  terminal `Ask`.

## From A3 (gate and undo), hardened 28 Dec

- [ ] Size: `_gate.py` and `_undo.py` are 2,354 code lines against a budget of 1,400. The tester's 24 fixes added about
  400. The simplification pass must decide scope here (candidates: shell-cell and SQL reading, the per-library undo
  branches), with the hardening tests as the safety net.
- [ ] `tests/test_tools_output.py` and `tests/test_tools_proc.py` still replace `pyptr._gate` with a stand-in: remove the
  stand-ins and run against the real gate. `test_interrupt_kills_the_tree` failed 4 of 12 repeats under load.
- [ ] Not run anywhere: the Linux branches (FICLONE, /proc) beyond CI's test run, Windows, `test_undo.py` on 3.12 and
  3.14, torch (not in `.venv`; passed a scratch probe with torch 2.16).
- [ ] State in the docs (security page): the gate prevents accidents and is not a sandbox; child Python processes are not
  gated inside; compiled writers (HDF5, parquet) raise no audit event; `a.resize(n)` on a numpy array needs
  `refcheck=False` during a call because undo holds a reference; very deep expressions (about 150 chained calls) are
  refused.
- [ ] `_lane._marked` is used by the gate and the evaluator: make it public (`_lane.marked`).
