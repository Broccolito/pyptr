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
| Comprehensive review: 22 lenses, a critic, 8 more lenses, every finding checked | done (`dev/reports/review.json`): 437 confirmed (22 blockers, 235 should, 180 nice), 5 refuted |
| Rulings on what changes the public surface, the scope or the gate's promises | 157 done (`dev/reports/rulings.json`); the four questions for the maintainer are answered |
| ONE fix round | first pass done; second pass stopped at its start on the maintainer's word (below) |
| CI (GitHub Actions: test matrix, lint, docs deploy), release notes | `ci.yml` green on Ubuntu 3.12 to 3.15 and macOS 3.13 (`10ec353`); docs deploy and release notes last |

## Stopped work and next steps (written 17:50 PST, 29 Dec; replace this section at each milestone)

origin/main is `ab4a2bd` (code as in `10ec353`). Local commits after it hold only dev/ files. The whole fix round is
in the working tree, UNCOMMITTED. A snapshot of the tree after the first pass is the commit under the local ref
`refs/backup/pass1` (made with a temporary index; `git diff HEAD refs/backup/pass1` shows it; not pushed).

Done: the first pass of the fix round (`wf_99bb1e16-978`, 146 agents): 27 lanes, 56 batches; 696 items fixed, 59
already settled, 28 waiting on another lane, 11 left with a reason; the independent testers judged 742 changes right,
44 partly right, 11 regressions, 9 not fixed, and corrected 75 small things themselves; 17 batches went back to an
engineer once. Everything is in `dev/reports/fix-round.json`. The source grew from 26,811 to about 29,500 code lines.

The maintainer decided on 29 Dec (in `dev/reports/rulings.json` under these ids): SIMPLE-7 app versions keep no
pickled copy of the objects; SIMPLE-23 the target is at most 30,000 code lines, as guidance; PKG-0 0.1.0 goes to PyPI
before any announcement (the upload is the maintainer's step); PKG-9 private vulnerability reporting is switched on
(done) and SECURITY.md also names the maintainer's address.

STOPPED: the second pass (`wf_95641044-726`) was stopped at 17:31 PST on 29 Dec on the maintainer's word, 13 minutes
after its start. Nothing runs. Ask the maintainer before starting it again.
- Engineers finished, not yet tested (11 lanes): F1b F2b F3a F3d F4a F4b F4c F6a F6b F7 F9b; their reports are in
  `dev/reports/fix-round-second-partial.json`.
- Engineers cut off in the middle (13 lanes), whose files may hold half of a change: F1a F2a F3b F3c F5 F8a F8b F9a
  F10a F10b F10c F11 F13. The same file lists the files changed since the first pass, by lane.
- No tester finished; documents, contract, integrator, verification and sweeps never started.
- The tree at the stop is the commit under the local ref `refs/backup/pass2-stopped`. Checked then: every file
  compiles, `ruff check src tests` is clean, `import pyptr` works, 51 tests of the public surface pass.

The second pass, to run again as a new run with all 24 lanes (script `pyptr-fix-round-second-wf_1c72aecf-99b.js`):
every engineer first reads `git diff refs/backup/pass1 -- <its files>` to see what the earlier engineer did.
1. per lane (lists in `dev/reports/fix-items2/<lane>.json`, 175 entries): what testers left open, new defects,
   requests between lanes, and the late list (24 rulings of the second review round, 23 promises without a test from
   lens X8 with ready tests in `dev/reports/x8/`, the four decisions above); engineer, tester, one repair;
2. the documents (four engineers in turn over 181 entries, then a checker) and the contract (two engineers over 114
   entries plus `fix-items/F0.json`, then a checker), side by side;
3. one integrator: cross-lane needs, whole suite on Python 3.13 and 3.12 in a copy of the tree, ruff, format, mypy,
   strict docs build, leftovers, line count;
4. verification, all at once: whole suite again on macOS (also with the files in reverse order, import time, the
   offline battery), whole suite on Linux in Docker (image python:3.12), a reader of the seams between lanes, and
   three sweeps that repeat the original reproduction of all 27 blockers.
To rebuild the lists: `python3 dev/fixes.py lanes`, then
`python3 dev/fixes.py second <transcript dir of wf_99bb1e16-978> <scratchpad>/fixround/needs`.

Then: read the verifiers' and sweeps' results; anything still there goes to one more targeted repair; my own
run of the whole suite in a clean copy on both Pythons, IN THE FOREGROUND; commit (the round as one commit, reports
separately), push, watch CI to green. CI on `ab4a2bd` was red by three flaky tests (a time limit in
`test_the_catalogue_is_quick`, a leftover of another test in `test_no_file_stays_open`, the example of
`docs/guide/harnesses.md`); all three were given to their lanes.

After that, in order:

1. Final checks: battery rerun on every live route with the final code (`dev/live/battery.py`, routes and key aliases
   as in `dev/reports/live-*.json`), a short hands-on smoke of terminal and JupyterLab, visual check of the site, cheat
   sheet and logo.
2. Release preparation: Pages deploy (the maintainer must set the Pages source to GitHub Actions), release notes,
   README status note, repository topics. Publishing 0.1.0 to PyPI is the maintainer's step, before any announcement.

For the maintainer (nothing of it blocks the work): `dev/reports/ledger-ask.json` (19 questions) and the end of
`dev/INTEGRATION.md`.

Machine notes (17:25 PST, 29 Dec): free disk swings between 30 and 100 GB with the paging of all work on the machine;
weekly plan usage was 27% at 12:00. Never stash or reset the working tree while agents run. A Python 3.12
environment on this source is at `<scratchpad>/fix/venv312`. Health check: `python3 <scratchpad>/bin/health.py <run id>`.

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
