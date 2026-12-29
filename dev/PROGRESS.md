# pyptr build log and resume notes

Read this first when resuming. Then `dev/DESIGN.md` and `dev/CONTRACT.md` (the contract wins).

## What the maintainer asked for (2026-12-28)

1. `pyptr` ("py peter", lower case): gptr rebuilt natively in Python, in `~/Desktop/pyptr`, public repository
   `Broccolito/pyptr`, Apache 2.0, a Python library. Same ideas: in-memory sessions, System 1 and System 2,
   recursive self-improvement, replayable sessions with Jupyter notebooks as the default record. Stateful,
   Python-native, with Python-native optimizations.
2. Every detailed aspect of gptr replicated, including MCP client support and `serve` (pyptr as an MCP server,
   for use and for setup).
3. Comprehensive testing on many coding models; by hand in a real terminal, in Jupyter Notebook and in the GUI
   (interface and experience); then one comprehensive code review.
4. Documentation like gptr's: tasks, reasons, use cases, examples, cheat sheets for users and for agents, on a
   Python-native documentation site.
5. Logo: gptr's mark, no hexagon, no text in the mark, more compact, hue slightly towards Python; the name sits
   beside it as pandas and SciPy do. Done: `docs/assets/`, made by `dev/logo/make.py`.
6. Keep GitHub in sync periodically. Parallelize with subagents and workflows.
7. Models: Fable 5.2 plans and orchestrates (this session); Opus 5.6 implements, tests and verifies
   (`model: 'opus'` on every such agent).

## Working rules

- Commit as Wanjun Gu <wanjun.gu@ucsf.edu> (repo config set). End commit messages with
  `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`. Run `sh dev/scrub.sh` before every commit
  (removes machine paths). Push after each milestone. Agents never commit or push.
- gptr (`~/Desktop/gptr`) is read-only. Never read or print `.secrets`. Live model calls only in the live-test phase.
- Scratch space: the session scratchpad. Dev environment: `uv sync` in the repo (`.venv`, Python 3.13);
  run things with `uv run`.
- Weekly plan usage was 33% at 20:30 PST on 28 Dec with the reset at 06:00 PST on 29 Dec. Check `get_usage` at each milestone;
  start nothing new above 93%.
- Health check every 10 to 20 minutes while agents run: idle time, pending calls, stray processes.

## Decisions taken outside DESIGN.md

- Unit reports are copied from workflow journals with `python3 dev/reports.py <workflow transcript dir>` into
  `dev/reports/<stage>-<unit>.json` (needs_from_others, contract_changes, parity_lines, concerns). Later units
  and the integrator read them. Print only the one-line summaries in the orchestrating session.
- Key order: an environment variable wins over a key stored by `setup()`; `setup()` says when a variable wins.
- The machine runs other heavy jobs (load above 200); timing tests must not use tight wall-clock limits.

- Python 3.12 or later (prototype 17: 3.11 has no audit event for a new thread).
- Gate: static pass asks once per call in manual and edits, the hook enforces real operations (contract R6); file undo is a journal of links, clones and bounded copies (R8).
- Units that need only A1, A4, A5 are built early, beside the prototypes (C1, C2, C4, C5, C7).
- HTTP library `httpx2>=2.12` (verified on PyPI: pydantic/httpx2). Build backend `uv_build`.
- Documentation site: Zensical + mkdocstrings-python + markdown-exec (brief 21); fallback Great Docs.
- Logo colours: gold `#d9a53a` (System 1), blue `#4f81b6` (System 2); contract R21 is the palette.
- Live-test routes on this machine: Bedrock (AWS key pair in gptr's `.secrets/llm-passwords.env`, names
  `AWS_ACCESS_KEY`, `AWS_SECRET_KEY`, `AWS_REGION`, and an `API_KEY` of unknown provider), Jev key
  (`.secrets/jev-key.env`), Claude Code login, Codex login (ChatGPT). Ollama runs but has no model.

## State

| Step | State |
|---|---|
| Study gptr: 16 briefs, research brief 21 | done (`dev/briefs/`) |
| Prototypes 17 gate, 18 evaluator, 19 console, 20 Jupyter | done: briefs 17 to 20 written, code in `dev/prototypes/`, decisions folded into the contract (R2, R6, R8, R10, R15, R20, R21) |
| Design, contract, `_types.py`, `_errors.py`, `tests/conftest.py`, pyproject, repository | done, pushed |
| Wave A (A1 base, A2 evaluate, A3 gate and undo, A4 providers core, A5 file and process tools) | all built, hardened, pushed; secret-file read rule fixed (1d756f5), CI green |
| Early C units that need only A1, A4, A5: C1, C2, C4, C5, C7 | built, hardened, pushed (1,222 tests with wave A); loose ends in `dev/INTEGRATION.md` |
| Wave B (B1 loop, session, gateway; B2 prompt, compaction; B3 tools surface) | built, hardened, committed (45160f5) |
| Milestone M1: north-star examples of brief 15 pass offline on the fake provider | integrating in workflow `wf_7ad9dddd-6ab` |
| Rest of wave C | all built and hardened; C3 and C13 pushed; C6, C8, C9, C10, C11, C12 wait for M1's commit |
| Integration: `__init__.py` exports, `cli.py`, `dev/PARITY.md`, full suite, ruff, mypy, import time | after C |
| Optimization pass (import time, per-call overhead, evaluator and undo cost) | after integration |
| Live matrix: Bedrock models, Claude Code, Codex, Jev, an Ollama model if one is pulled | then |
| By hand: terminal (tmux), Jupyter (JupyterLab in Chrome), GUI (Positron or VS Code notebook), screenshots reviewed | then |
| Comprehensive review (several lenses, adversarial verify) and one fix round | then |
| Docs site, guides, examples, user and agent cheat sheets, README, llms.txt | scaffold D1, cheat sheet D2, figures D3 built, hardened, pushed; guides and reference pages after M1 |
| CI (GitHub Actions: test matrix, lint, docs deploy), release notes | `ci.yml` green on Ubuntu 3.12 to 3.15 and macOS 3.13 (commit b911631); docs deploy and release notes last |

## Now running and next steps (written 23:15 PST, 28 Dec; replace this section at each milestone)

Workflows of the orchestrating session (transcripts under the session's `subagents/workflows/<run id>/`; save reports
with `python3 dev/reports.py <that folder>`):

1. `wf_7ad9dddd-6ab` M1 integration (spec `dev/units/m1.json`; launched 23:22 PST, 28 Dec; integrate, then an
   independent tester). The kernel B1 to B3 is built, hardened and committed (45160f5): 529 of 535 kernel tests pass
   locally; the 6 failures in `test_prompt` and `test_compact` appear only while the late units' `_skills` and `_team`
   modules exist (their catalog blocks enter the prompt). When M1 ends: save reports, read contract_changes and
   needs_from_others, run the whole suite, ruff and mypy, commit everything it touched, fold changes into the contract.
2. The secret-file read rule is fixed, tested by two more engineers and committed (1d756f5; CI green on all jobs).
   Its limits and open decisions are in `dev/reports/secret-fix.json`, `secret-routes.json`, `secret-noise.json`: copy
   them into `dev/INTEGRATION.md` and the security page once M1 has stopped editing the ledger.
3. Late units C6, C8, C9, C10, C11, C12 are built and hardened (workflow `wf_ba1fbbd7-bed`, reports saved). Their files
   are uncommitted because they rest on kernel changes M1 is making: commit them together with M1 after one full run.
4. `wf_9381d35c-71e` parity audit (script `pyptr-parity-audit`; launched 00:24 PST, 29 Dec): ten areas of gptr against
   pyptr, read-only, each gap verified by a second engineer. When it ends: render `dev/PARITY.md` from the journal
   (rows per area, verified gaps), and put the real gaps into the M2 spec.

M2 (to write as `dev/units/m2.json` once M1's report is in; it must not run while M1's tester edits kernel files):
exports of the late units and `load_ipython_extension`; `cli.py` and `__main__.py` (`pyptr`, `pyptr mcp`,
`pyptr setup`); the kernel hooks the late units ask for under needs_from_others in their harden reports
(`_plugins.prepare` in `Run.__init__` and `_prompt.preview`, `_jupyter.chat` from `_gateway._chat`, `_ui.pick(None)`
and `ChildUI.secret`, `budget.runs` and `record_outputs` in `_config`, `done` on the code entry, replay of team calls,
the `harness` option and its place in the replay key, a public rewind/redo for the console, the stop press before a
call's code in `_evaluate`); remote images in model Markdown (`_notebook.defang`); `.pyptr/skills` and
`.pyptr/prompts` as protected places; `uv run dev/plugins.py` and the marketplace files; the verified parity gaps.

Then, in order: M2 final integration (exports of the late units, `cli.py`, `dev/PARITY.md`, catalogue refresh from
models.dev, the rest of `dev/INTEGRATION.md`, full suite, wheel); simplification and optimization pass (units over
budget are listed in the ledger); live tests across models; hands-on tests in a terminal, Jupyter and an IDE; one
comprehensive review and one fix round; guides and reference pages; Pages deploy; release notes.

Machine notes: free disk about 31 GB, swap near its 49 GB cap from other work on the machine; weekly plan usage 48% at
23:15 PST, reset 06:00 PST on 29 Dec. Never stash or reset the working tree while agents run: their files are
uncommitted. Commit only finished units; a push cancels the CI run before it.

## How each build unit is run

The generic workflow script is `dev/build-workflow.js` (the live copy is the session's `workflows/scripts/pyptr-build-units-wf_97303381-4a6.js`; re-invoke it with `scriptPath` and `args.units`, each `{id, title, spec}` where `spec` is a file in `dev/units/` holding the unit's `files, tests, budget, read, what`). Per unit a pipeline: implement (`model: 'opus'`), then an independent tester
(`model: 'opus'`) that reads the contract and the brief, writes tests that try to break the unit, fixes what it
finds and reports. Prompt for both: read `dev/DESIGN.md`, `dev/CONTRACT.md`, `src/pyptr/_types.py`,
`src/pyptr/_errors.py`, the unit's brief(s) and prototype; own files only; rules of contract section 5; report
as the schema asks. Units and their briefs:

| Unit | Briefs | Line budget |
|---|---|---|
| A1 base | 09 (settings, trust, consent, redaction, child env), 14 (registry, hooks), 01 | 900 |
| A2 evaluate | 01, 18 + `dev/prototypes/18-proto-eval` | 1100 |
| A3 gate, undo | 08, 02, 17 + `dev/prototypes/17-proto-gate` | 1400 |
| A4 providers core | 05 | 900 |
| A5 tools base | 04 | 1100 |
| B1 loop, session, gateway, ui | 01, 02, 15 | 1700 |
| B2 prompt, compaction | 03 | 800 |
| B3 tools surface | 04, 01 | 700 |
| C1 anthropic, bedrock | 05 | 800 |
| C2 openai, google | 05 | 1000 |
| C3 claude-code, codex | 06 | 800 |
| C4 system 1 | 07 | 700 |
| C5 setup, auth | 09 | 900 |
| C6 notebook, replay, loops | 12, 11 (/goal, /loop) | 1000 |
| C7 MCP client | 10 | 800 |
| C8 MCP server, bridge, plugins | 10 | 900 |
| C9 console | 11, 19 + prototype | 1500 |
| C10 Jupyter | 20 + prototype | 500 |
| C11 teams, skills, plugins | 14 | 1200 |
| C12 tailor, coach | 13 | 1000 |
| C13 artifacts | 16 | 400 |
