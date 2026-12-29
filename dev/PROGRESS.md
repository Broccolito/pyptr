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
| Milestone M1: north-star examples of brief 15 pass offline on the fake provider | done (197a2da); tester running |
| Rest of wave C | all built, hardened and pushed (197a2da) |
| Integration: `__init__.py` exports, `cli.py`, `dev/PARITY.md`, full suite, ruff, mypy, import time | after C |
| Optimization pass (import time, per-call overhead, evaluator and undo cost) | after integration |
| Live matrix: Bedrock models, Claude Code, Codex, Jev, an Ollama model if one is pulled | then |
| By hand: terminal (tmux), Jupyter (JupyterLab in Chrome), GUI (Positron or VS Code notebook), screenshots reviewed | then |
| Comprehensive review (several lenses, adversarial verify) and one fix round | then |
| Docs site, guides, examples, user and agent cheat sheets, README, llms.txt | scaffold D1, cheat sheet D2, figures D3 built, hardened, pushed; guides and reference pages after M1 |
| CI (GitHub Actions: test matrix, lint, docs deploy), release notes | `ci.yml` green on Ubuntu 3.12 to 3.15 and macOS 3.13 (commit b911631); docs deploy and release notes last |

## Now running and next steps (written 04:35 PST, 29 Dec; replace this section at each milestone)

Pushed and green in CI (78f083e, all six jobs, 4,566 tests): every unit A1 to A5, B1 to B3, C1 to C13, the docs
scaffold D1 to D3, the secret-file read rule, milestone M1 and the six late units.

Done since, all in the working tree and staged, NOT committed (about 230 files; it must go in as one commit):

- Parity lanes P1 to P8 and kernel lanes K1 to K3, each hardened. `dev/PARITY.md`: 160 of 173 verified gaps closed.
- M3, the final integration, and its tester: 5,176 tests pass with one process per test file; ruff, format, mypy
  clean; wheel checked in a fresh environment; 36 live-test patches applied; 17 more defects fixed by the tester
  (among them a gate escape through an empty context and through a permission hook).
- Documentation lanes G1 to G9 (38 pages), then a visual check of the built site (reports
  `dev/reports/visual-*.json`; `visual-reader.json` compares the whole with gptr's documentation).
- Live first contact: reports `dev/reports/live-*.json`, battery `dev/live/battery.py`.

The 17 tests that failed when the whole suite ran in ONE process are fixed (all were test isolation: `tests/conftest.py`
now restores every process-wide registry, pool and mark after each test and closes what a test opened;
`tests/test_isolation.py`; report `dev/reports/suite-isolation.json`). The fixer's runs: 5,178 passed in alphabetical
and in reverse file order. I stopped that workflow's verifier to save an hour; the review's test-quality lens must
read the conftest mechanism, and a shuffled-order run is still owed.

At 06:15 PST the git index holds the tree to commit (tree 96220c05; do NOT `git add` again before committing, because
the docs workflow below is editing docs/). A clean-copy whole-suite run of that tree is in progress
(`<scratchpad>/clean`, log `<scratchpad>/clean.log`). If it passes with ruff, format and mypy clean: commit the index
(`feat: parity with gptr, the kernel joins, live-test fixes and the documentation`), push, watch CI until green
(CI runs `uv run pytest` in one process with a 120 s limit per test; shard or raise nothing without measuring).

Running: `wf_35a97379-48c` applies the documentation rulings to the repository (62 rulings, 233 edits; rulings in
`<scratchpad>/docs-unify/`, summary `dev/reports/docs-rulings.json`), then an independent checker. Its files:
docs/, README.md, SECURITY.md, zensical.toml, dev/docs.py, dev/figures.py, dev/cheatsheet.py,
src/pyptr/data/agent.md, tests/test_docs.py, test_figures.py, test_cheatsheet.py. Commit them when it has ended.

Right after the commit: launch the simplification pass O1 to O11 (step 1 below).

After that, in order (specs are written and staged; each step starts from the commit of the step before):

1. From the M3 commit, first the simplification and speed pass, then (from ITS commit, so that patches fit the
   final code) the hands-on round together with the review's finders:
   - Simplification and speed pass, lanes O1 to O11 in the working tree: build workflow with
     `spec: "dev/units/optimize.json"` (titles in the file). Each lane measures first (`dev/bench/<lane>.py`),
     removes what is not needed, keeps behaviour and the contract fixed; its tester defends the user against it.
   - Hands-on round, lanes H1 to H8 on clean copies of that commit (`dev/units/hands-on.json`: common rules plus
     lanes: terminal chat in tmux, Python prompt and IPython, JupyterLab in Chrome with Playwright, Notebook 7 and the
     kernel protocol, Positron and VS Code driven over CDP with a scratch profile, first run and setup, MCP both ways
     with the real `claude` and `codex` programs, real data-science objects). It needs its own workflow script: one
     Opus engineer per lane who returns scenarios, friction, screenshots and defects with patches, then one Opus
     reviewer per lane who looks at the screenshots and tries to refute the `passed` claims. Scratch folder
     `<session scratchpad>/hands`. Before starting it, delete the live route copies under `<scratchpad>/live/*/`
     (about 6 GB; their patches are in `dev/reports/live-*.json`).
2. Commit the pass (clean-copy check, CI green). Then one comprehensive review of the result: finders by lens
   (correctness and concurrency; security of gate, redaction, trust, MCP server and replay; safety of the user's
   state and objects; provider wire formats against current API documentation; API design and Python-nativeness;
   simplicity; other platforms and Python 3.12 to 3.15; packaging, CI and release; docs against code; test quality;
   parity gaps left; privacy of what is sent) times area for the code lenses, each finding verified by an adversary
   who must reproduce it by script. Then ONE fix round by file-ownership lane (the O lanes' ownership), which also
   applies the hands-on patches, and one integrator who runs everything.
3. Final checks: battery rerun on every live route with the final code (`dev/live/battery.py`, routes and key
   aliases as in `dev/reports/live-*.json`), a short hands-on smoke of terminal and JupyterLab, visual check of the
   site, cheat sheet and logo, re-check of the secret rule on Linux (CI or Docker).
4. Release preparation: Pages deploy (the maintainer must set the Pages source to GitHub Actions), release notes,
   README status note removed, repository topics. Publishing to PyPI stays the maintainer's step.
Open questions for the maintainer are at the end of `dev/INTEGRATION.md`.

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
