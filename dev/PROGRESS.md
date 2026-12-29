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
| Integration: `__init__.py` exports, `cli.py`, `dev/PARITY.md`, full suite, ruff, mypy, import time | done (`158a90a`) |
| Documentation rulings (233 edits, glossary, agent cheat sheet) | done (`0e1f9d6`) |
| Simplification and speed pass, 11 lanes | done (`f1d02f5`); the line goal was not reached, see `dev/reports/harden-O*.json` |
| Live matrix: Bedrock models, Claude Code, Codex, the institution's endpoint, Jev | done once (`dev/reports/live-*.json`); rerun on the final code after the fix round |
| By hand: terminal (tmux), JupyterLab, jupyter console, IPython, nbconvert, VS Code, Positron, command line, MCP, undo | done: 8 lanes, each reviewed (`dev/reports/hands-on.json`, patches in `dev/reports/hands-on/`, 143 pictures in `.cache/hands-on-shots/`, not in Git) |
| Comprehensive review: 22 lenses, a critic, 8 more lenses, every finding checked | done but for lens X8 (`dev/reports/review.json`): 414 confirmed (22 blockers, 217 should, 175 nice), 3 refuted |
| Rulings on what changes the public surface, the scope or the gate's promises | 133 done (`dev/reports/rulings.json`): 63 do, 40 do differently, 26 leave, 4 for the maintainer; 24 of the second round running |
| ONE fix round | running (below) |
| CI (GitHub Actions: test matrix, lint, docs deploy), release notes | `ci.yml` green on Ubuntu 3.12 to 3.15 and macOS 3.13 (`10ec353`); docs deploy and release notes last |

## Now running and next steps (written 12:00 PST, 29 Dec; replace this section at each milestone)

origin/main is `ab4a2bd`: code as in `10ec353` (all six CI jobs and the docs build green), plus the reports and work
lists of the fix round. From here on src/, tests/ and docs/ are being edited by the fix round; nothing of it is
committed yet.

Running:

1. `wf_99bb1e16-978` the fix round (script `pyptr-fix-round-wf_4c05d920-217.js` in the session's workflow scripts).
   27 lanes by file (`LANES` in `dev/fixes.py`; files, test files and batches of each lane in
   `dev/reports/fix-items/lanes.json`), 56 batches, 794 item slots. Each batch: an engineer (test first, own files
   only), then an independent tester who repeats every reproduction and runs the lane tests on Python 3.13 and 3.12;
   what the tester leaves open goes back to an engineer once and is checked again. All in the one checkout, nothing
   committed by agents. Requests between lanes are JSON files under `<scratchpad>/fixround/needs/<lane>/`.
   Not in this workflow: lane F0 (contract, design and parity documents; `fix-items/F0.json`), the late list
   (`fix-items/late.json`) and the four items for the maintainer (`fix-items/ask.json`).
2. `wf_dcd93c40-4d3` the review: only lens X8 (do the core security and state tests notice a broken promise) and its
   check are left.
3. `wf_d585637a-dbd` rulings for 24 findings of the second round (ids in `dev/reports/late-ids.json`).

When 2 and 3 end: `python3 dev/fixes.py collect <review dir> <hands-on dir>`; add the late rulings to
`dev/reports/rulings.json` (take `rule:R5`, `rule:R6` and the editor's changes from the journal, as was done for the
first 133); `python3 dev/fixes.py lanes` (the lane lists do not move: late ids and lens X8 go to `late.json`).

When the fix round ends, a second workflow:
- per lane, what is left: requests of other lanes still in `<scratchpad>/fixround/needs/<lane>/` (not in `done/`),
  `needs_from_others` of the reports, the testers' `new_defects` and still open points, and the late list split by
  lane; engineer then tester as before;
- F12 with the `docs_requests` of all code lanes; F0 with their `contract_changes`, CONTRACT section 3 and PARITY;
- one integrator: whole suite on Python 3.13 and 3.12 in clean copies, IN THE FOREGROUND, one process, ruff, format,
  mypy, strict docs build; then an independent verifier.
Then my own clean-copy run on both Pythons, commit, push, CI green.

Rules in every brief: stop processes by PID only; tests in the foreground; offline; never the real system credential
store (`scope="keyring"`); never stash, reset, add or commit; items in `ask.json` are not changed.

After that, in order:

1. Final checks: a whole-suite run in shuffled order, battery rerun on every live route with the final code
   (`dev/live/battery.py`, routes and key aliases as in `dev/reports/live-*.json`), a short hands-on smoke of terminal
   and JupyterLab, visual check of the site, cheat sheet and logo, re-check of the secret rule on Linux.
2. Release preparation: Pages deploy (the maintainer must set the Pages source to GitHub Actions), release notes,
   README status note removed, repository topics. Publishing to PyPI stays the maintainer's step.

For the maintainer (nothing of it blocks the work): `dev/reports/fix-items/ask.json` (4: pickled copies of
`peter.app()` versions; the code line target, 27,000 against 15,000 in DESIGN.md; publishing 0.1.0 to PyPI before any
announcement because the plugin files already name the package; switching on private vulnerability reporting),
`dev/reports/ledger-ask.json` (19), and the end of `dev/INTEGRATION.md`.

Machine notes (12:00 PST, 29 Dec): free disk about 55 to 95 GB, load 50 to 80 from all work on the machine; weekly
plan usage was 8% at 09:25. Never stash or reset the working tree while agents run: their files are uncommitted.
Commit only finished units; a push cancels the CI run before it. A Python 3.12 environment on this source is at
`<scratchpad>/fix/venv312`.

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
