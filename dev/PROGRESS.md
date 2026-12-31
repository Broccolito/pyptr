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
| ONE fix round | done (`3babf58`); three small repairs after it are open (below) |
| CI (GitHub Actions: test matrix, lint, docs deploy), release notes | `ci.yml` green on Ubuntu 3.12 to 3.15 and macOS 3.13 (`10ec353`); docs deploy and release notes last |

## Where it stands and next steps (written 16:45 PST, 30 Dec; replace this section at each milestone)

- The one fix round is finished and on `main` (`3babf58`, `e9e31f0`): two passes over about 900 findings, then documents, contract, one
  integrator and independent verifiers. Whole suite: 6,593 passed on Python 3.13 and 3.12; CI is green on Linux (3.12 to 3.15) and macOS. Reports:
  `dev/reports/fix-round.json` and `dev/reports/fix-round-second.json`. Source: 29,880 code lines.
- The documentation site is online, https://broccolito.github.io/pyptr/, and follows `main`.
- OPEN, in work on the branch `fix-round`, not all tested: three small repairs of what the verifiers found. The first is a blocker: `rewind()` can delete
  files after agent code moved or packed a folder with a shell command. No release before it and SEC1-0 (below) are repaired. The other two: rewind and values of teams; `improve()`,
  the chat with redirected output, and two rules of the redaction that remove too much.

- The last nine blockers were reproduced again: seven are gone, SEC1-0 and SEC1-1 only partly. A word before `cd` (`command cd ../other && rm keep.csv`) still deletes
  outside the project without a question; a `write()` rule misses `cp -t`, and refuses `gunzip -c`, which only reads. This is a fourth small repair, not started.

Next, in order: finish and test the three repairs; make the fourth; what is
not a blocker goes to `dev/reports/ledger.json`; whole suite in a clean copy, push, CI green; battery on every live route; a short check by hand of terminal and
JupyterLab; release notes, README status note, repository topics. Publishing 0.1.0 to PyPI is the maintainer's step, before any announcement.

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
