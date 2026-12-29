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

## Now running and next steps (written 01:45 PST, 29 Dec; replace this section at each milestone)

Pushed and green in CI (78f083e, all six jobs, 4,566 tests): every unit A1 to A5, B1 to B3, C1 to C13, the docs
scaffold D1 to D3, the secret-file read rule, milestone M1 and the six late units. `dev/PARITY.md` holds the audit
against gptr (606 rows, 173 verified gaps; regenerate with `python3 dev/parity.py`, which reads `parity_lines` from
the reports).

Not committed yet, in the working tree:

- M1's tester changes to kernel files are STAGED in the git index as they were before the kernel lanes started
  (`_config.py`, `_lane.py`, `_session.py`, `_tools/proc.py`, `tests/conftest.py`, `tests/test_northstar.py`,
  `tests/test_session.py`, `dev/INTEGRATION.md`), together with `dev/cheatsheet.py` (Chrome hang fixed) and
  `dev/units/docs-guides.json`. Do not unstage them. To commit only one other file use `git commit --only <path>`.
- Everything else modified belongs to lanes that are running.

Workflows of the orchestrating session (transcripts under the session's `subagents/workflows/<run id>/`; save reports
with `python3 dev/reports.py <that folder>`; build script
`workflows/scripts/pyptr-build-units-wf_97303381-4a6.js`, args `{units: [{id, title, spec}]}`):

1. `wf_5869cecd-290` parity lanes P1 to P8 (spec `dev/units/parity.json`). Most are hardened; P2 (gate) was still
   implementing at 01:45.
2. `wf_1f1d1120-248` kernel lanes K1, K2, K3 (spec `dev/units/kernel-parity.json`; launched 01:25).
3. Live first contact is DONE (workflow `wf_ae38e16e-445`): all five routes work after fixes; 41 defects found, 36
   with patches (unified diffs against 78f083e inside `dev/reports/live-<route>.json`, staged in the index; the
   gateway address is replaced by `gateway.example.edu` there). The battery is `dev/live/battery.py` (16 tasks;
   `--model fake` passes offline). Battery, final runs: GPT-5.6 luna/terra/sol 16/16, Bedrock Opus 4.8 16/16 and
   Haiku 4.5 15/16, Claude Code Haiku 5.5 and Opus 5.5 16/16, Codex gpt-6.2-sol 16/16 and gpt-6-luna 15/16.
   M3 applies the patches. For the security page: pyptr sends names and descriptions of skills found under the home
   folder; the codex program sends the person's global AGENTS.md; the claude program adds the account's e-mail.

When 1 and 2 have ended: save reports; `python3 dev/parity.py`; write the M3 spec (one integrator, one tester):
apply what the lanes list under needs_from_others (`python3 dev/needs.py <ids or words>`), apply the live patches,
whole suite, ruff, mypy, wheel installed in a fresh environment, `dev/CONTRACT.md` brought in line with the code
(contract_changes of every report since B1). Commit and push only a tree whose whole suite passed (check a tree
without touching the working tree: `git write-tree`, `git archive <tree> | tar -x -C <scratch>`, then
`PYTHONPATH=src <repo>/.venv/bin/python -m pytest` there).

Documentation lanes G1 to G9 are running since 02:20 PST in workflow `wf_71e7b04c-62a` (spec
`dev/units/docs-guides.json`): every guide and reference page, worked use cases under `docs/examples/`, the
changelog, `llms.txt`, `SECURITY.md`. K1's implementation is in the working tree (91 public names, the `pyptr`
command; whole suite 5,021 tests with 8 failing at joins that M3 settles). The M3 spec is `dev/units/m3.json`:
launch it with the build workflow when `wf_1f1d1120-248` (K lanes) and `wf_ae38e16e-445` (live) have ended and the
live result is saved as `dev/reports/live-*.json`. The parity lanes P1 to P8 are done (100 items closed, 29 need the
kernel, 6 left with a reason); their files cannot be committed without the kernel lanes' (they use the new names).

After that, in order: battery rerun on every route with the final code; hands-on tests in a real terminal (tmux), in
JupyterLab and Notebook in a browser, and in an IDE, with screenshots; simplification and optimization pass (units
over budget; Python-native speed-ups measured, not assumed); one comprehensive review with adversarial verification
and one fix round (re-check the secret rule on Linux); visual check of site, cheat sheet and logo; Pages deploy
(the maintainer must set the Pages source to GitHub Actions); release notes; README status note removed at release.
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
