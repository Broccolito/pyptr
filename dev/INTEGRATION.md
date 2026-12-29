# Integration ledger

Decisions and loose ends for the integration steps (M1 after wave B, final after wave C). Unit reports are in
`dev/reports/`; `python3 dev/needs.py <unit>` lists what built units need from a unit. Tick a line when done.

## Decided by the orchestrator

- [x] Timeouts: `_http` uses the `first_byte_timeout` setting until the first byte and `idle_timeout` after it when the
      caller passes no `timeout`; a local model that loads slowly must not fail at 120 s. (A1 has the settings, A4 ignores them.)
  M1: done in `stream_bytes()`; the default of `first_byte_timeout` is 600 s, because a cold local model may need minutes.
- [ ] Catalogue: `dev/catalog.py` imports from models.dev directly, and the shipped file is refreshed so the current
      models are listed (claude-opus-5-6, claude-sonnet-5-6, claude-fable-5-2 and their Bedrock ids are missing).
      Review the xai row (`supports_reasoning_effort`).
- [ ] One reply accumulator: `anthropic.py` and `openai.py` each have a Reply, an argument parser, an id cleaner and a
      schema instruction. Merge into one private module of `_providers`.
- [ ] Thread context: the evaluator's `Thread.start` patch carries the context (capture and gate) into threads. If the
      gate also wraps threads at `_thread.start_*` audit events, keep one mechanism only.
  M1: open: there are two. `_evaluate` patches `Thread.start`, and `_gate._gate_thread` replaces the `run` of each thread started under the gate. To simplify later.
- [x] `_typed` is the one dispatch for `describe` and `preimage`; remove any second copy.
  M1: checked: both `_describe` and `_undo` import it; there is no second copy.
- [x] `_http._explain` and `_providers._offline` are used by adapters: make them public names.
  M1: `_http.explain`, `_providers.offline`.
- [x] `peter.sh` waits in short polls so a stop reaches it on any thread (prototype 18).
  M1: it polls every 1 to 50 ms already.
- [x] `data/COPYRIGHTS`: add notices for anything derived (gitleaks patterns, emulation prompt) or confirm none.
  M1: notices added for pi, gitleaks and system-one-adapter-python.
- [ ] `dev/PARITY.md` from the `parity_lines` of every report, plus: random state is shared with the user (no isolation).
- [x] `_lane.in_agent()` follows a context variable, so threads started by agent code are marked (done 2026-12-28).
- [x] `_http.stream_bytes` reports reply headers (an `on_headers` callback); `_mcp/client.py` then drops its use of `_http._prepare` and `_http._unreachable`. `proc._spawn` and `proc._kill` become public names.
  M1: done; `_mcp/client.py` lost `_opening()`. `proc.spawn`, `proc.kill`; the old names stay as aliases until `_coach.py` uses the new ones.
- [x] The shared httpx2 client is closed at exit (ResourceWarning lines at the end of a test run).
  M1: `atexit`.
- [x] `mcp.import` default gains `gptr`; `_providers._credential` drops its `except ImportError` guard around `_auth`.
  M1: done.
- [ ] Timeouts of a silent server: retryable for System 1 batches (brief 07) or final (now)? Decide with a live run.
- [ ] Sizes over budget, to revisit in the simplification pass: A1 1299/900, C5 1136/900, C7 1297/800, C4 819/700.
- [ ] Test server fixture shared through `tests/conftest.py` instead of one test file importing another.
  M1: open: eight test files have a handler of their own; `test_bedrock.py` and `test_google.py` import the fixture of another file.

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

- [x] `_providers._status` and `_setup._signed_in` look for the CLIs only on PATH: use `claude_code.CLAUDE.find()` and
  `codex.CODEX.find()`. `_providers.models("claude-code")` and `models("codex")` should call the adapter's `models()`.
  M1: `_providers.cli_command(record)` calls `find()` of the adapter; `models("claude-code")` asks the CLI.
- [x] Make public (used across units): `proc._kill`, `_auth._open_browser`, `_workspace._place`; move
  `_mcp.namespace.Listing` to a shared module if a third user appears. `claude_code.py` imports `_start` and `_delta` of
  `anthropic.py`: make them public there or share them.
  M1: `proc.kill`, `proc.spawn`, `_auth.open_browser`, `_workspace.place`, `anthropic.start_block`, `anthropic.block_delta`, `_registry.matches`. `Listing` stays: two users.
- [x] `pyptr.jobs()` lists and stops apps through `_app.artifacts()`; after a rewind that restores `artifact.json`, say
  that the earlier version is not relaunched (or relaunch it).
  M1: `_store.jobs(kill=False)`; the rewind report says that a running app is still the later version.
- [ ] The `app` extra: decide whether it includes `playwright` (now only `shiny`). B2: one prompt line when shiny is
  installed, with `_app._root()`.
  M1: the prompt line is there (`_app.artifacts_dir()`); the extra is for the maintainer.
- [ ] `peter.ret()` on a CLI route: a turn ended by a tool is not resumed and has unknown usage, so every `returns=` run
  there starts a new CLI conversation next time. Check live; reading the CLI's result after the interrupt may recover it.
- [ ] Live checks the CLI routes still need (none was run): a Codex tool call over the loopback server, that Codex cannot
  run a command or change a file, `claude --resume` across processes, Claude's cost total across a resume.
- [ ] Sizes over budget: C3 968/800, C13 555/400. Test time of C3 about 27 s under load.
- [x] An app launched by a person outside a run that needs an approval is refused (nobody to ask): give it the plain
  terminal `Ask`.
  M1: done, through `_ui.pick(None)`.

## From A3 (gate and undo), hardened 28 Dec

- [ ] Size: `_gate.py` and `_undo.py` are 2,354 code lines against a budget of 1,400. The tester's 24 fixes added about
  400. The simplification pass must decide scope here (candidates: shell-cell and SQL reading, the per-library undo
  branches), with the hardening tests as the safety net.
- [x] `tests/test_tools_output.py` and `tests/test_tools_proc.py` still replace `pyptr._gate` with a stand-in: remove the
  stand-ins and run against the real gate. `test_interrupt_kills_the_tree` failed 4 of 12 repeats under load.
  M1: removed; the interrupt test waits up to 60 s for the shell to start (its helper gave up after 10 s under load).
- [ ] Not run anywhere: the Linux branches (FICLONE, /proc) beyond CI's test run, Windows, `test_undo.py` on 3.12 and
  3.14, torch (not in `.venv`; passed a scratch probe with torch 2.16).
- [ ] State in the docs (security page): the gate prevents accidents and is not a sandbox; child Python processes are not
  gated inside; compiled writers (HDF5, parquet) raise no audit event; `a.resize(n)` on a numpy array needs
  `refcheck=False` during a call because undo holds a reference; very deep expressions (about 150 chained calls) are
  refused.
- [x] `_lane._marked` is used by the gate and the evaluator: make it public (`_lane.marked`).
  M1: `_lane.marked`.

## From the documentation units D1 to D3 (28 Dec)

- [x] Docstrings: 60 or so use the heading `Example:`; the documentation parser (griffe, Google style) knows only
  `Examples:`. Replace mechanically across `src/pyptr` before the reference pages take docstrings. The contract's rule 1
  now says `Examples:`.
  M1: done in the built units.
- [ ] `README.md` carries a status note under its heading (under construction, not on PyPI). Remove it with the first
  release. README and the home page describe the finished library: check every statement against the finished code
  (setup, record, replay, export, serve, the three plugin install lines, the chat, coach).
- [ ] `pyptr.__all__` must match the reference lists exactly; reference pages use the private path in `:::` lines unless
  lazy exports resolve (test it). A version bump also changes `CITATION.cff` and the top heading of `docs/changelog.md`.
- [ ] Pages: set the repository's Pages source to GitHub Actions and start `docs.yml` by hand once the guides are
  written. Check the action versions in `docs.yml` (upload-pages-artifact, deploy-pages) online. Bound `zensical` in
  `pyproject.toml` (0.1.x is pinned only by `uv.lock`).
- [ ] Home figures are CSS backgrounds in `brand.css`: no alternative text and no replay when they come into view. Use
  `img` elements with the alt text of `docs/assets/figures/README.md`. The seven article figures are not placed yet.
- [ ] When `from pyptr import peter` works: run `tests/test_cheatsheet.py` (it then executes every row) and
  `python dev/cheatsheet.py pdf`; nothing notices a PDF older than the page.
  M1: every row that needs no late unit runs. The PDF was not printed again: the page did not change.
- [x] `peter.help()` with no argument reads `src/pyptr/data/agent.md` (one copy; B3's spec names `data/prompts/help.md`).
  M1: `members.SHEET`.
- [ ] A test leaves `profile_default/` (an IPython profile) in the repository root: find it (likely
  `tests/test_evaluate.py`, which sets `IPYTHONDIR` to the working directory) and make it use a temporary folder.
  M1: open: not there after the runs of M1, but the cause was not found. The tests of the built units that start IPython set IPYTHONDIR or run under the temporary HOME of `isolated`.

## Security finding, 28 Dec: secret files could be read without a question

Found by the cheat-sheet tester and confirmed by the orchestrator in an ordinary project: in auto mode the gate allowed
reading `.env` and key files through every route (read tool, grep, `open`, `cat`), and in every mode it treated files
under `~/.ssh` as level 0 reads, although `POLICY_TEXT` says every mode but yolo asks before reading a secret. Only the
environment-variable case was implemented and tested. Fix and two independent test passes: workflow
`wf_ffe26098-2ff` (script `pyptr-gate-secret-reads`). The comprehensive review must re-check this rule on Linux.

## From A2 (evaluator, workspace, describe), hardened 28 Dec

- [x] CI on Ubuntu with Python 3.14 failed `test_nothing_is_held_afterwards` at `b.resize(20)`: from 3.14 on numpy 2.6
  refuses `resize()` in plain Python too (checked without pyptr on 3.14 and 3.15). The test's version guard was wrong.
- [ ] Behaviour to confirm with the maintainer or state in the docs: agent code has its own pyplot figure table.
  `plt.gcf()` does not find the person's open figures; `plt.close("all")` and `matplotlib.use()` in agent code leave the
  person's figures and backend alone; a figure object is still reachable by its name. B2: one prompt line for this.
  M1: the prompt line is there.
- [x] B3: `EvalResult.output` and `outputs` are not redacted: redact before storing; streamed text goes through
  `_redact.Redactor`.
  M1: `Store.append()` redacts every text it writes; streamed text goes through `Redactor`. The objects in memory keep the raw text.
- [ ] Limits for the docs (execution page): compiled code and blocking calls off the main thread cannot be stopped; a
  SIGURG handler installed by agent code disables the timeout for that call; `os.fork()` in agent code continues as a
  second copy of the session; `raise KeyboardInterrupt` in agent code counts as the person's Ctrl-C; no timeout applies
  while figures are drawn at the end of a call; free-threaded Python: a stop can land inside an import.
- [ ] Sizes over budget: A2 1,434/1,100.
- [ ] `profile_default/` appeared once in the repository root at 22:00 PST (an IPython profile). The A2 tests do not
  recreate it; watch for it after the full suite and after the Jupyter unit's tests.
  M1: see above.

## From the kernel units B1 to B3 (28 Dec)

- [x] BLOCKER (`_lane.py`): sub-agents that run code deadlock when agent code starts them from another thread
  (`ThreadPoolExecutor().submit(peter, "sub")`) or after an `await` in a `peter.aio()` run: `agent_code()` waits for
  `EXEC_LOCK`, which the outer agent code holds. B1's implementer cured both cases in a scratch patch with a context
  variable holding the lock to take (default `EXEC_LOCK`; `agent_code()` takes it, sets a new `RLock` for what runs
  inside, resets it after; `person()` sets it back to `EXEC_LOCK`). Decide the rule, implement it in `_lane.py`, and add
  the tests that would hang today (with a watchdog). Check Jupyter cells that await.
  M1: rule in the docstring of `_lane.py`: sub-agents of a call take turns inside it, on whatever thread or task they start; a background session takes the outer lane, except while agent code waits for it. `_lane.Turns`; 21 cases in `tests/test_session.py`, each under a watchdog.
- [x] `_workspace.environment_block()` looks up installed package versions for each new session (about 60% of a
  one-answer call): cache per process.
  M1: cached until a folder of `sys.path` changes.
- [x] `_app._root()` creates `.pyptr/sessions` when only the path is wanted (a prompt preview leaves a folder behind):
  offer the path without creating it.
  M1: `_app.artifacts_dir(create=False)`, `_config.sessions_dir(create=True)`.
- [x] `_gate.mode_text` always says that actions needing approval are refused; with `noninteractive_ask="stop"` the run
  ends instead.
  M1: `STOP_MODE_TEXT`.
- [x] `tests/test_session.py::test_nothing_is_left_behind` failed once after `test_loop` and `test_gateway` (order
  dependence or a session briefly held): find the cause.
  M1: in 2 of 200 runs a finished session lived about 10 ms longer and was then freed, so nothing leaks. Probably the evaluator's watcher thread (not proven). The test now waits.
- [x] B3: streamed output holds a second print for 0.05 s until the next print or the end (a "starting step 2" line can
  stay hidden during a long computation): flush on a timer or drop the hold. `_tools/__init__.py` uses `files._pairs`.
  M1: a timer sends what is held after 0.05 s. `files.edit_pairs` is public.
- [x] B2: a reply that ends in a refusal is asked for once more (brief 03 says no); text inside data could imitate a
  pyptr block in `<attached>` (escape it); the checkpoint's file list covers the file tools only.
  M1: a refused summary is not asked for again; no text can hold the end tag of its own block. The file list stays as it is.
- [ ] Sizes over budget: B1 1,887/1,700, B3 806/700. B2 is within budget (613/800).
- [ ] Speed targets not shown under load: dispatch overhead median 0.65 ms (target 0.3), turn overhead 1.1 to 1.5 ms wall.
  Measure on a quiet machine in the optimization pass.

## From B1's hardening (28 Dec, late)

- [x] `pyptr.jobs()` has no owner and no signature (contract section 4 names A5 and B1): define it (background sessions,
  background programs of `peter.bg`, served apps; list and stop) or drop the name.
  M1: defined in `_store.py`.
- [x] A waiting background session holds the execution lane, so a foreground run blocks until its question is answered;
  a background child of agent code asks through its parent's front end also after the parent's run ended; `peter.aio()`
  shows nothing while it runs; `stream` and `aio` ignore `background=` and `run=`; `quiet=True` does not silence System 1
  questions. Decide each or state it in the docs.
  M1: decided: a question of a background session is now announced on the screen of the caller, with "Call its wait()"; `stream()` and `aio()` refuse `background=` and `run=`. For the docs: code that waits for an approval in the middle of a call holds the lane, `aio()` shows nothing while it runs, `quiet=True` does not silence consent questions of System 1.
- [x] `session.error` keeps its traceback, and so the caller's frames, alive: drop the traceback's frames when the run
  settles (`traceback.clear_frames`) unless post-mortem debugging needs them.
  M1: kept: `%debug` and `sys.last_exc` need the frames, and only the sessions a person still refers to, and `last()`, are held.
- [x] A session file counts as this project's by the cwd its header states: a forged file with the right path brings its
  mode and system prompt. Resume should never adopt a looser mode than the current one without asking.
  M1: a resumed session takes the stricter of its own mode and the `mode` setting.
- [x] 700-deep tool arguments end the run with a ProviderError (RecursionError) on the fake provider: trace it.
  M1: only the fake provider: it copies its script with `copy.deepcopy`. The kernel itself ran them; the real adapters were not tried with such depth.
- [x] B2's tests (`test_prompt`, `test_compact`: 6 tests) fail once `_skills` and `_team` exist, because their catalog
  blocks enter the prompt: the tests must stub or expect them.
  M1: they run without the catalogs of late units.
- [ ] Size: B1 1,977/1,700 after hardening.

## From M1 (28 Dec)

- [ ] Public names of late units: add one line each to `_PUBLIC` in `src/pyptr/__init__.py` when the unit is accepted.
  C6 `replay` (`_replaying:replay`), `record`, `export`, `recordings` (`_notebook:...`); C8 `serve` (`_mcp.server:serve`); C11 `parallel`,
  `agent`, `agents`, `Team` (`_team:...`), `skills` (`_skills:skills`), `plugins` (`_plugins:plugins`); C12 `tailor`,
  `Harness` (`_harness:...`), `coach` (`_coach:coach`). For `%load_ext pyptr` also `load_ipython_extension`
  (`_jupyter:load_ipython_extension`), which must stay out of `__all__`. The skips in `test_northstar.py`,
  `test_docs.py` and `test_cheatsheet.py` end by themselves (`unbuilt()` in `tests/conftest.py`).
- [ ] After C12 is in: drop the aliases `proc._spawn` and `proc._kill`.
- [ ] The kernel loads late modules only through `_session.optional()` (the attribute or None) and `_session.attempt()`
  (its result or None). A module that fails to import, or a function that raises, gives one RuntimeWarning and is left
  out. Late modules should raise only what the person must see, and only where they are called by name.
- [ ] What listeners, hooks and front ends print during agent code goes to the person (`_evaluate.aside()` around
  `Session.emit()`). `tool_output` may arrive on a timer thread: front ends must accept `emit()` from any thread.
- [ ] A request cancelled before the reply's headers arrive leaves its reader thread waiting for up to
  `first_byte_timeout`: httpx2 gives no socket to shut down before that. It is a daemon thread and holds one connection.
- [ ] Run the tests with SIGINT at its default. A shell starts `command &` with SIGINT ignored, and then the four tests
  that press Ctrl-C fail (`test_mcp_client`, `test_system1`, `test_tools_proc`, `test_tools_python`): not a defect.
- [ ] `test_the_printed_sheet_fits`: under heavy load Chrome did not end within 80 s once and 40 s once; other runs took 3 s. A time
  limit and one retry in `run_chrome()` of `dev/cheatsheet.py` would settle it.
- [ ] `import pyptr` gives type checkers `Any` for each name. A `TYPE_CHECKING` block of imports would give them the
  types, at the price of a second list: decide.
