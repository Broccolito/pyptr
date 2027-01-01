# pyptr build log and resume notes

Read this first when resuming. Then `dev/DESIGN.md` and `dev/CONTRACT.md` (the contract wins).

## What the maintainer asked for (2026-12-28)

1. `pyptr` ("py peter", lower case): gptr rebuilt natively in Python, in `~/Desktop/pyptr`, public repository
   `team-peter/pyptr`, Apache 2.0, a Python library. Same ideas: in-memory sessions, System 1 and System 2,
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
- Live-test routes: Bedrock, an OpenAI-compatible gateway, TypeSafe (System 1), and the logins of Claude Code and Codex. Keys come from local files that are
  named only in the local handoff.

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
| ONE fix round | done (`3babf58`), with the repairs that followed it on 30 and 31 Dec |
| CI (GitHub Actions: test matrix, lint, docs deploy), release notes | `ci.yml` green on Ubuntu 3.12 to 3.15 and macOS 3.13 (`10ec353`); docs deploy done; release notes ready |

## Where it stands and next steps (written 22:47 PST, 31 Dec; replace this section at each milestone)

- Everything for 0.1.0 is on `main`. After the one fix round (`3babf58`) came repairs of what its verifiers found, each tested by somebody
  else than its engineer (the testers made the last small corrections themselves), a second sweep of the last nine blockers, hands-on checks of the terminal and of JupyterLab, and five independent looks
  at the result: guides against code (two), all repairs together (about 8,000 random sessions), a clean install from the wheel, and speed against
  the code before. What those found was repaired and checked again, with several ten thousand random commands and sessions. Reports: `dev/reports/fix-round-second.json`.
- Whole suite in a clean copy: 7,051 passed on macOS with Python 3.13 and 3.12 (an earlier state of the day also with the test files in reverse order),
  and GitHub runs it on Linux with 3.12 to 3.15; ruff, mypy, docs check and build are clean. Source: 30,109 code lines, 109 over the guide of 30,000.
- Live, with the code of `af72125` and `8ca2f30`: Claude Code 32 of 32 tasks, Codex 32 of 32, System 1 16 of 16; through the gateway OpenAI Responses
  32 of 32, Bedrock 32 of 32, OpenAI chat 28 of 32, and its four failed tasks pass since the repair. A long real session on each. Two faults came out of the
  gateway and are repaired: an address of one's own in chat form refused `max_tokens` for GPT-5 models (System 1 with `emulate:` and compaction), and
  models made up the content of a returned dict, list, table or text in their answer (27 of 60 answers of gpt-5.6-luna; 0 of 156 since the note of `peter.ret()` says
  that it was not seen; `session.value` was always right).
- Known and not fixed: `dev/reports/ledger.json`, 103 entries, all rated nice. It is the work list for after the release.
- The documentation site, https://team-peter.github.io/pyptr/, follows `main`.
- On 1 January 2027 pyptr and gptr moved from the maintainer's own account to the organization `team-peter` (Team Peter). GitHub redirects the old
  repository addresses; small pages in the maintainer's site repository redirect each old documentation page. Reports in `dev/` keep the old addresses.

Next: the maintainer publishes 0.1.0 (a protected `pypi` environment, a pending trusted publisher on PyPI, a rule for `v*` tags, then the tag and
`release.yml`), before any announcement. The release commit empties the status section of `README.md`; `release.yml` refuses a tag before that.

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
