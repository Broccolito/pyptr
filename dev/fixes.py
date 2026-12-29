"""The review, the hands-on round and the rulings, turned into one list of work per fix lane.

python3 dev/fixes.py collect <review transcript dir> [<hands-on transcript dir>]   writes dev/reports/review.json, hands-on.json
python3 dev/fixes.py lanes                                                         writes dev/reports/fix-items/<lane>.json

A finding has the id <lens>-<position>, for example SEC1-3. A lane owns files; a finding goes to the lane of the first
file its `where` names. Rulings (dev/reports/rulings.json, by id) decide the findings that change the public surface,
drop something or concern what the gate promises: do, do_differently, leave or ask_maintainer.
"""

import json
import re
import sys
from pathlib import Path

DEV = Path(__file__).parent
REPORTS = DEV / "reports"

LANES = {
    "F1": ["_evaluate.py", "_describe.py", "_workspace.py", "_text.py", "_typed.py"],
    "F2": ["_gate.py", "_undo.py", "data/risk.json"],
    "F3": "_session.py _loop.py _gateway.py _store.py _ui.py _lane.py pyptr/__init__.py cli.py __main__.py _types.py _errors.py _usage.py".split(),
    "F4": ["_config.py", "_setup.py", "_auth.py", "_prompt.py", "_compact.py", "_redact.py"],
    "F5": ["_tools/"],
    "F6": "_providers/__init__.py _http.py anthropic.py bedrock.py openai.py google.py _catalog.py fake.py models.json providers.json".split(),
    "F7": ["_cli.py", "claude_code.py", "codex.py", "_system1.py"],
    "F8": ["_notebook.py", "_replaying.py", "_loops.py", "_harness.py", "_coach.py", "_child.py", "data/prompts/"],
    "F9": ["_console/", "_jupyter.py"],
    "F10": ["_mcp/", "_app.py"],
    "F11": ["_team.py", "_skills.py", "_plugins.py", "_registry.py", "data/agents/", "data/skills/"],
    "F12": ["docs/", "README.md", "SECURITY.md", "data/agent.md", "zensical.toml", "dev/docs.py", "dev/figures.py", "dev/cheatsheet.py"],
    "F13": ["pyproject.toml", "uv.lock", ".github/", "tests/conftest.py", "tests/", "LICENSE", "NOTICE", "dev/"],
}


def lane(where: str) -> str:
    """The lane of the first file that a place names; F0 (the integrator) when it names none."""
    hits = [(where.find(name), key) for key, names in LANES.items() for name in names if name in where]
    return min(hits)[1] if hits else "F0"


def results(folder: Path) -> dict[str, object]:
    """What each agent of a workflow returned, by its label."""
    labels, found = {}, {}
    for line in (folder / "journal.jsonl").read_text().splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") == "started":
            labels[entry["key"]] = entry["label"]
        elif entry.get("type") == "result" and entry.get("key") in labels:
            found[labels[entry["key"]]] = entry.get("result") or entry.get("value")
    return found


def scrub(text: str) -> str:
    for pattern, new in (
        (r"/Users/[A-Za-z0-9_]+/Desktop/gptr/?", "gptr/"),
        (r"/Users/[A-Za-z0-9_]+/Desktop/pyptr/?", ""),
        (r"/private/tmp/claude-[0-9]+/s/[0-9]+/scratchpad/?", "scratch/"),
        (r"/private/var/folders/[A-Za-z0-9_/]+/T/?", "tmp/"),
        (r"/Users/[A-Za-z0-9_]+/", "~/"),
    ):
        text = re.sub(pattern, new, text)
    return text


def collect(review: Path, hands: Path | None) -> None:
    got, lenses = results(review), []
    for label, found in got.items():
        if not label.startswith("find:") or not isinstance(found, dict):
            continue
        name = label[5:]
        checked = got.get(f"verify:{name}")
        verdicts = {v["index"]: v for v in (checked or {}).get("verdicts", [])} if isinstance(checked, dict) else {}
        for i, finding in enumerate(found["findings"]):
            v = verdicts.get(i, {})
            finding |= {
                "id": f"{name}-{i}",
                "lane": lane(finding["where"]),
                "verdict": v.get("verdict", "unverified"),
                "severity": v.get("severity", finding["severity"]),
                "check": v.get("evidence", ""),
                "fix_ok": v.get("fix_ok"),
                "better_fix": v.get("better_fix", ""),
            }
        lenses.append(found | {"lens": name, "check_notes": (checked or {}).get("notes", "") if isinstance(checked, dict) else ""})
    out = {"lenses": lenses, "critic": got.get("critic")}
    (REPORTS / "review.json").write_text(scrub(json.dumps(out, indent=1, ensure_ascii=False)))
    count: dict[str, int] = {}
    for found in lenses:
        for finding in found["findings"]:
            key = f"{finding['verdict']}/{finding['severity']}"
            count[key] = count.get(key, 0) + 1
    print(len(lenses), "lenses;", dict(sorted(count.items())))
    if hands:
        got = results(hands)
        rows = [{"lane": k[4:], "report": v, "review": got.get(f"refute:{k[4:]}")} for k, v in got.items() if k.startswith("use:")]
        (REPORTS / "hands-on.json").write_text(scrub(json.dumps(rows, indent=1, ensure_ascii=False)))
        print(len(rows), "hands-on lanes;", sum(1 for r in rows if r["review"]), "reviewed")


def lanes() -> None:
    review = json.loads((REPORTS / "review.json").read_text())
    rulings = {r["id"]: r for r in json.loads((REPORTS / "rulings.json").read_text())} if (REPORTS / "rulings.json").exists() else {}
    items: dict[str, list[dict[str, object]]] = {key: [] for key in [*LANES, "F0"]}
    left, ask = [], []
    for found in review["lenses"]:
        for f in found["findings"]:
            ruling = rulings.get(f["id"], {})
            decision = ruling.get("decision", "do")
            if f["verdict"] == "refuted" or decision == "leave":
                left.append({"id": f["id"], "title": f["title"], "why": ruling.get("why") or "refuted by the independent check"})
                continue
            if decision == "ask_maintainer":
                ask.append({"id": f["id"], "title": f["title"], "question": ruling.get("question") or ruling.get("why", "")})
                continue
            item = {k: f[k] for k in ("id", "severity", "kind", "title", "where", "evidence", "fix", "verdict", "check", "better_fix")}
            if ruling:
                item |= {"ruling": ruling.get("how", ""), "ruling_why": ruling.get("why", "")}
            for key in {lane(f["where"]), *(lane(w) for w in ruling.get("files", []))}:
                items[key].append(item)
    hands = json.loads((REPORTS / "hands-on.json").read_text()) if (REPORTS / "hands-on.json").exists() else []
    for row in hands:
        checked = {d["title"]: d for d in ((row["review"] or {}).get("defects") or [])}
        for i, d in enumerate((row["report"] or {}).get("defects") or []):
            v = checked.get(d["title"], {})
            if d.get("whose") not in ("pyptr", "docs") or v.get("verdict") in ("refuted", "not a defect"):
                continue
            item = {"id": f"{row['lane']}-{i}", "severity": v.get("severity", d["severity"]), "kind": "hands-on", "title": d["title"]}
            item |= {"where": d.get("where", ""), "evidence": d.get("how_to_see", "") + " " + d["root_cause"], "fix": "apply the patch"}
            item |= {"verdict": v.get("verdict", "unverified"), "check": v.get("note", ""), "patch_file": v.get("patch_file") or d.get("patch_file", "")}
            items[lane(str(item["where"]))].append(item)
        for i, d in enumerate((row["review"] or {}).get("new_defects") or []):
            item = {"id": f"{row['lane']}-new{i}", "severity": d["severity"], "kind": "hands-on", "title": d["title"], "where": d.get("where", "")}
            items[lane(str(item["where"]))].append(item | {"evidence": d["evidence"], "patch_file": d.get("patch_file", ""), "verdict": "confirmed"})
        for i, d in enumerate((row["review"] or {}).get("friction") or []):
            if d.get("verdict") == "change":
                item = {"id": f"{row['lane']}-friction{i}", "severity": d.get("rank", "nice"), "kind": "friction", "title": d["what"], "where": d.get("change", "")}
                items[lane(str(item["where"]))].append(item | {"evidence": d["what"], "fix": d.get("change", ""), "verdict": "confirmed"})
    ledger = json.loads((REPORTS / "ledger.json").read_text()) if (REPORTS / "ledger.json").exists() else []
    for i, entry in enumerate(ledger):
        item = {"id": f"L-{i}", "severity": entry.get("severity", "should"), "kind": "ledger", "title": entry["title"], "where": entry.get("where", "")}
        items[lane(str(item["where"]))].append(item | {"evidence": entry.get("evidence", ""), "fix": entry.get("fix", ""), "verdict": "open before the review"})
    folder = REPORTS / "fix-items"
    folder.mkdir(exist_ok=True)
    order = {"blocker": 0, "should": 1, "nice": 2}
    for key, rows in items.items():
        rows.sort(key=lambda r: order.get(str(r["severity"]), 3))
        (folder / f"{key}.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False))
        print(key, len(rows), {s: sum(1 for r in rows if r["severity"] == s) for s in order})
    (folder / "left.json").write_text(json.dumps(left, indent=1, ensure_ascii=False))
    (folder / "ask.json").write_text(json.dumps(ask, indent=1, ensure_ascii=False))
    print("left", len(left), "| for the maintainer", len(ask))


if __name__ == "__main__":
    if sys.argv[1:2] == ["collect"]:
        collect(Path(sys.argv[2]), Path(sys.argv[3]) if len(sys.argv) > 3 else None)
    elif sys.argv[1:2] == ["lanes"]:
        lanes()
    else:
        sys.exit(__doc__)
