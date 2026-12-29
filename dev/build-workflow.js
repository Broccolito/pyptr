export const meta = {
  name: 'pyptr-build-units',
  description: 'Build pyptr units in parallel from spec files: implement each, then an independent tester hardens it',
  phases: [
    { title: 'Implement', detail: 'one engineer per unit', model: 'opus' },
    { title: 'Harden', detail: 'independent tester breaks and fixes each unit', model: 'opus' },
  ],
}
const ROOT = ''
const REPORT = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string' } },
    code_lines: { type: 'integer' },
    tests_passed: { type: 'integer' },
    tests_failed: { type: 'integer' },
    lint_clean: { type: 'boolean' },
    notes: { type: 'string', description: 'at most 200 words: what was built, choices made where the contract was silent' },
    defects_fixed: { type: 'array', items: { type: 'string' } },
    needs_from_others: { type: 'array', items: { type: 'string' } },
    contract_changes: { type: 'array', items: { type: 'string' }, description: 'signatures you had to add or change, exactly' },
    parity_lines: { type: 'array', items: { type: 'string' } },
    concerns: { type: 'array', items: { type: 'string' } },
  },
  required: ['files', 'code_lines', 'tests_passed', 'tests_failed', 'lint_clean', 'notes', 'needs_from_others', 'contract_changes', 'concerns'],
}
const common = u => `You are working on pyptr, the Python counterpart of the R package gptr: a coding agent that lives inside the user's running Python process. Repository: ${ROOT}. The R original is at gptr/ (read-only reference; never open its .secrets folder, never write there).

Your unit is ${u.id}: ${u.title}. Its specification is the entry with "id": "${u.id}" in ${ROOT}/${u.spec} . Print it first:
python3 -c "import json;[print(k.upper()+': '+str(v)+chr(10)) for u in json.load(open('${ROOT}/${u.spec}')) if u['id']=='${u.id}' for k,v in u.items()]"
Its fields are binding: FILES (the only files you may create or edit), TESTS (your test files), BUDGET (code lines without tests; less is better), READ (what to read, after the documents below), WHAT (the scope).

Read first, in this order: dev/DESIGN.md, dev/CONTRACT.md (it wins over everything else; the section for your unit and the hand-off sections are exact), src/pyptr/_types.py, src/pyptr/_errors.py, then what READ lists.

Rules:
- CONTRACT section 3 signatures are exact; section 5 rules apply. Where the contract and a brief disagree the contract wins; where both are silent pick the simplest behaviour and say so in your report. If a signature cannot work, implement the nearest thing that does and list it under contract_changes.
- Units already built are in src/pyptr/ with their reports in dev/reports/: read them as they are and use what they offer; do not copy their code. Other units are being written at the same time by other engineers; their modules may be missing or half done. Code against the contract; in tests stub what you need from them. Never edit a file outside your unit.
- Run everything from the repository root with uv: \`uv run pytest <your test files> -q\`, \`uv run ruff check <files>\`, \`uv run ruff format <files>\`, \`uv run mypy <files>\`. Do not install packages, do not touch pyproject.toml, .venv or git, do not commit.
- The machine is shared and heavily loaded: no tight wall-clock limits in tests; wait for events, not for fixed times. Scratch files only under scratch/${u.id}/ . Stop every process you start.
- No live model or network calls. Never print environment variables that may hold keys.
- This is a library people run on their research data: correctness first, then simplicity, then speed.`
const implement = u => `${common(u)}

Your job: implement the unit and its tests. Finish only when your tests pass, ruff and mypy are clean on your files, and importing your modules pulls in no heavy third-party module (check sys.modules for httpx2, rich, prompt_toolkit, yaml, asyncio, numpy, pandas). Report as the schema asks.`
const harden = (u, r) => `${common(u)}

Your job: you are the independent tester of this unit. Another engineer has just implemented it. Their report: ${JSON.stringify(r)}

1. Read the contract and the briefs before the code, and write down what the unit must do.
2. Read the code. Check every signature the contract gives for this unit and every rule of section 5. Look for: wrong behaviour against the brief, missing features of the scope, unsafe handling of secrets or paths, thread-safety, error paths that raise where the contract says never, slow paths, needless code.
3. Write more tests in the unit's test files that try to break it (edge cases, hostile input, Unicode, threads, large input, failure paths). Run them.
4. Fix every defect you find in the unit's files, simplify what is needlessly complex, delete what is not needed. Keep ruff and mypy clean.
5. Report: defects_fixed (each with the evidence), remaining concerns, exact contract_changes, and the final counts.`

const units = args.units
log(`building ${units.map(u => u.id).join(', ')}`)
const out = await pipeline(
  units,
  u => agent(implement(u), { label: `impl:${u.id}`, phase: 'Implement', model: 'opus', effort: 'high', schema: REPORT }),
  (r, u) => agent(harden(u, r), { label: `harden:${u.id}`, phase: 'Harden', model: 'opus', effort: 'high', schema: REPORT })
    .then(h => ({ id: u.id, lines: h.code_lines, passed: h.tests_passed, failed: h.tests_failed, lint: h.lint_clean })),
)
return out.map((r, i) => r ?? { id: units[i].id, failed: true })