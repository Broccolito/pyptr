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

## Now running and next steps (written 02:55 PST, 29 Dec; replace this section at each milestone)

Pushed and green in CI (78f083e, all six jobs, 4,566 tests): every unit A1 to A5, B1 to B3, C1 to C13, the docs
scaffold D1 to D3, the secret-file read rule, milestone M1 and the six late units. `dev/PARITY.md` holds the audit
against gptr (606 rows, 173 verified gaps; regenerate with `python3 dev/parity.py`, which reads `parity_lines` from
the reports).

Not committed yet, in the working tree (about 180 files; nothing of it can be committed in parts, because the parity
lanes use names that the kernel lanes added):

- Parity lanes P1 to P8 (done and hardened: 100 items closed, 29 needed the kernel, 6 left with a reason).
- Kernel lanes K1 to K3 (done and hardened: 91 public names, `pyptr` command, plugin hook, rewind by turn and redo).
- The git index holds an OLDER staged state of some kernel files plus reports and specs. Before the big commit run
  `git add -A` after checking `git status` for scratch files, then verify the index tree in a clean copy.
- Live first contact (done): 41 defects, 36 with patches as unified diffs against 78f083e inside
  `dev/reports/live-<route>.json` (gateway address replaced by `gateway.example.edu`). Battery: `dev/live/battery.py`
  (16 tasks; `--model fake` passes offline). Final runs: GPT-5.6 luna/terra/sol 16/16, Bedrock Opus 4.8 16/16 and
  Haiku 4.5 15/16, Claude Code Haiku 5.5 and Opus 5.5 16/16, Codex gpt-6.2-sol 16/16 and gpt-6-luna 15/16.
  For the security page: pyptr sends names and descriptions of skills found under the home folder; the codex program
  sends the person's global AGENTS.md; the claude program adds the account's e-mail.

Workflows of the orchestrating session (transcripts under the session's `subagents/workflows/<run id>/`; save reports
with `python3 dev/reports.py <that folder>`; build script
`workflows/scripts/pyptr-build-units-wf_97303381-4a6.js`, args `{units: [{id, title, spec}]}`):

1. `wf_8272202c-98a` M3, the final integration (spec `dev/units/m3.json`; launched 02:52): joins the lanes, applies
   the live patches, whole suite, contract brought in line, wheel in a fresh environment. Then its tester.
2. Documentation lanes G1 to G9 are DONE (38 pages, about 60,000 words; strict build clean; `tests/test_docs.py`
   99 passed after the `:::` lines were left out of the public-name check). Their checkers found defects in the
   code while running the pages: these are the `needs_from_others` of `dev/reports/harden-G*.json` and go into the
   one fix round after the review (print them with `python3 dev/needs.py`).
3. `wf_a67f471e-695` visual check of the built site (launched 03:35): five lanes (site frame, logo and cheat sheet;
   guides a; guides b; reference; examples and agent-facing files), each with an independent second look, plus one
   reader who compares the whole with gptr's documentation. They edit docs/ only.

When 1 has ended (3 may still run; it touches only docs/): save the reports, scrub them, `python3 dev/parity.py`, `git add -A` (check for scratch files),
verify the index tree in a clean copy with the whole suite, ruff, ruff format --check and mypy, commit, push, watch
CI until green.

After that, in order (specs are written and staged; each step starts from the commit of the step before):

1. In parallel, from the M3 commit:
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
