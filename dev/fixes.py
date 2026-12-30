"""The review, the hands-on round and the rulings, turned into one list of work per fix lane.

python3 dev/fixes.py collect <review transcript dir> [<hands-on transcript dir>]   writes dev/reports/review.json, hands-on.json
python3 dev/fixes.py lanes                                                         writes dev/reports/fix-items/<lane>.json
python3 dev/fixes.py second <fix round transcript dir> <folder of requests between lanes>   writes dev/reports/fix-round.json, fix-items2/

Ids and lenses listed in dev/reports/late-ids.json go to fix-items/late.json, whatever their files: what was ruled or found
after the lanes had begun, so that the lists of the lanes do not move.

A finding has the id <lens>-<position>, for example SEC1-3. A lane owns files; a finding goes to the lane of the first
file its `where` names. Rulings (dev/reports/rulings.json, by id) decide the findings that change the public surface,
drop something or concern what the gate promises: do, do_differently, leave or ask_maintainer.
"""

import json
import re
import sys
from collections import Counter
from pathlib import Path

DEV = Path(__file__).parent
REPORTS = DEV / "reports"

LANES = {
    "F1a": ["_evaluate.py", "_workspace.py"],
    "F1b": ["_describe.py", "_text.py", "_typed.py"],
    "F2a": ["_gate.py", "data/risk.json", "data/readonly.txt"],
    "F2b": ["_undo.py"],
    "F3a": ["_loop.py"],
    "F3b": ["_session.py"],
    "F3c": ["_gateway.py", "_usage.py", "_types.py", "_errors.py"],
    "F3d": ["_store.py", "_ui.py", "_lane.py", "pyptr/__init__.py", "cli.py", "__main__.py"],
    "F4a": ["_config.py"],
    "F4b": [
        "_prompt.py",
        "_compact.py",
        "_redact.py",
        "data/prompts/compact.md",
        "data/prompts/system.md",
        "data/prompts/tool-ask.md",
        "data/prompts/tool-python.md",
    ],
    "F4c": ["_setup.py", "_auth.py"],
    "F5": ["_tools/"],
    "F6a": ["openai.py", "anthropic.py", "bedrock.py", "google.py", "fake.py"],
    "F6b": ["_providers/__init__.py", "_http.py", "_catalog.py", "models.json.gz", "providers.json", "_providers/"],
    "F7": ["_cli.py", "claude_code.py", "codex.py", "_system1.py"],
    "F8a": ["_notebook.py", "_replaying.py"],
    "F8b": ["_loops.py", "_harness.py", "_coach.py", "_child.py", "data/prompts/"],
    "F9a": ["_console/"],
    "F9b": ["_jupyter.py"],
    "F10a": ["_mcp/client.py", "_mcp/namespace.py", "_mcp/config.py"],
    "F10b": ["_app.py"],
    "F10c": ["_mcp/server.py", "_mcp/bridge.py", "_mcp/__init__.py", "_mcp/"],
    "F11": ["_team.py", "_skills.py", "_plugins.py", "_registry.py", "data/agents/", "data/skills/"],
    "F12": [
        "docs/",
        "README.md",
        "SECURITY.md",
        "data/agent.md",
        "zensical.toml",
        "dev/docs.py",
        "dev/figures.py",
        "dev/cheatsheet.py",
    ],
    "F13": [
        "pyproject.toml",
        "uv.lock",
        ".github/",
        "tests/",
        "LICENSE",
        "NOTICE",
        "dev/",
        "plugins/",
        ".claude-plugin/",
        ".agents/",
        "data/COPYRIGHTS",
        "py.typed",
        ".gitignore",
        "CITATION.cff",
    ],
    "F0": ["dev/CONTRACT.md", "dev/DESIGN.md", "dev/PARITY.md"],  # the integrator
}
SHARED_TESTS = {
    "docs": "F12",
    "figures": "F12",
    "cheatsheet": "F12",
    "members": "F5",
    "providers": "F6b",
}  # others: F13


ASSIGN = {  # items whose place names no file
    "H1-friction1": ["F9a", "F3c"],
    "H1-friction2": ["F3a"],
    "H1-friction5": ["F9a"],
    "H1-friction6": ["F9a"],
    "H2-friction15": ["F5"],
    "H3-friction9": ["F9b"],
    "H5-friction6": ["F4c"],
    "H6-friction7": ["F6b"],
    "H6-friction8": ["F3a"],
    "H6-friction9": ["F2a", "F3a"],
    "H7-friction12": ["F4b"],
    "H8-new1": ["F2b"],
    "L-31": ["F13"],
}


def _lane_of(path: str) -> str | None:
    """The lane of one path: a test file by the module it tests, a file by its name, then by its folder."""
    if test := re.search(r"tests/test_(\w+)\.py$", path):
        name = test[1]
        first, _, rest = name.partition("_")
        if first in SHARED_TESTS:
            return SHARED_TESTS[first]
        for wanted in (
            (f"_{name}.py", f"{name}.py", f"_{first}/{rest}.py"),
            (f"_{first}.py", f"{first}.py", f"_{first}/"),
        ):
            for key, names in LANES.items():
                if any(n in wanted for n in names):
                    return key
        return "F13"
    inner = path.startswith("dev/")  # a prototype or a report named like a module is not that module
    files = [
        (len(n), key)
        for key, names in LANES.items()
        for n in names
        if not n.endswith("/") and path.endswith(n) and n.startswith("dev/") >= inner
    ]
    folders = [(len(n), key) for key, names in LANES.items() for n in names if n.endswith("/") and n in path]
    return max(files)[1] if files else max(folders)[1] if folders else None


def lane(where: str) -> str:
    """The lane of the first file that a place names; F0 (the integrator) when it names none."""
    found = (_lane_of(path.rstrip(".")) for path in re.findall(r"[\w./-]+", where))
    return next((key for key in found if key), "F0")


def patched(item: dict[str, object]) -> set[str]:
    """The lanes of the files that the patches of a hands-on item change. Sets the patch paths to their copies here."""
    found = set()
    for field in ("patch_file", "review_patch_file"):
        if name := str(item.get(field) or ""):
            item[field] = name = re.sub(r"^scratch/hands/([\w-]+)/patches/", r"dev/reports/hands-on/\1/", name)
            path = REPORTS.parent.parent / name
            for line in path.read_text(errors="replace").splitlines() if path.is_file() else ():
                if line.startswith("+++ ") and (key := _lane_of(line[4:].split("\t")[0].strip().removeprefix("b/"))):
                    found.add(key)
    return found


def place(item: dict[str, object]) -> set[str]:
    changed = patched(item)
    return set(ASSIGN.get(str(item["id"]), ())) or changed or {lane(str(item.get("where") or ""))}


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


def put(path: Path, text: str) -> None:
    """Write a file in one step, so that an agent reading it never sees half of it."""
    part = path.with_name(path.name + ".part")
    part.write_text(text)
    part.replace(path)


def scrub(text: str) -> str:
    for pattern, new in (
        (r"/Users/[A-Za-z0-9_]+/Desktop/gptr/?", "gptr/"),
        (r"/Users/[A-Za-z0-9_]+/Desktop/pyptr/?", ""),
        (r"/private/tmp/claude-[0-9]+/s/[0-9]+/scratchpad/?", "scratch/"),
        (r"/private/var/folders/[A-Za-z0-9_/]+/T/?", "tmp/"),
        (r"/Users/[A-Za-z0-9_]+/", "~/"),
        (r"-Users-[A-Za-z0-9_]+-", "-"),  # a home folder inside a folder name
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
        lenses.append(
            found | {"lens": name, "check_notes": (checked or {}).get("notes", "") if isinstance(checked, dict) else ""}
        )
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
        rows = [
            {"lane": k[4:], "report": v, "review": got.get(f"refute:{k[4:]}")}
            for k, v in got.items()
            if k.startswith("use:")
        ]
        (REPORTS / "hands-on.json").write_text(scrub(json.dumps(rows, indent=1, ensure_ascii=False)))
        print(len(rows), "hands-on lanes;", sum(1 for r in rows if r["review"]), "reviewed")


def lanes() -> None:
    review = json.loads((REPORTS / "review.json").read_text())
    rulings = (
        {r["id"]: r for r in json.loads((REPORTS / "rulings.json").read_text())}
        if (REPORTS / "rulings.json").exists()
        else {}
    )
    late = set(json.loads((REPORTS / "late-ids.json").read_text())) if (REPORTS / "late-ids.json").exists() else set()
    items: dict[str, list[dict[str, object]]] = {key: [] for key in [*LANES, "late"]}
    left, ask = [], []
    for found in review["lenses"]:
        for f in found["findings"]:
            ruling = rulings.get(f["id"], {})
            decision = ruling.get("decision", "do")
            if f["verdict"] == "refuted" or decision == "leave":
                left.append(
                    {"id": f["id"], "title": f["title"], "why": ruling.get("why") or "refuted by the independent check"}
                )
                continue
            if decision == "ask_maintainer":
                ask.append(
                    {"id": f["id"], "title": f["title"], "question": ruling.get("question") or ruling.get("why", "")}
                )
                continue
            item = {
                k: f[k]
                for k in (
                    "id",
                    "severity",
                    "kind",
                    "title",
                    "where",
                    "evidence",
                    "fix",
                    "verdict",
                    "check",
                    "better_fix",
                )
            }
            if ruling:
                item |= {"ruling": ruling.get("how", ""), "ruling_why": ruling.get("why", "")}
                item["ruling_files"] = ruling.get("files", [])
            if f["id"] in late or found["lens"] in late:  # ruled or found after the lanes had begun: one late list
                items["late"].append(item)
                continue
            for key in {lane(f["where"]), *(lane(w) for w in ruling.get("files", []))}:
                items[key].append(item)
    hands = json.loads((REPORTS / "hands-on.json").read_text()) if (REPORTS / "hands-on.json").exists() else []
    for row in hands:
        verdicts = (row["review"] or {}).get("defects") or []
        checked = {d["title"]: d for d in verdicts}
        for i, d in enumerate((row["report"] or {}).get("defects") or []):
            v = checked.get(d["title"]) or (verdicts[i] if i < len(verdicts) else {})  # the reviewer keeps the order
            if d.get("whose") not in ("pyptr", "docs") or v.get("verdict") in ("refuted", "not a defect"):
                continue
            item = {
                "id": f"{row['lane']}-{i}",
                "severity": v.get("severity", d["severity"]),
                "kind": "hands-on",
                "title": d["title"],
            }
            item |= {
                "where": d.get("where", ""),
                "evidence": d.get("how_to_see", "") + " " + d["root_cause"],
                "fix": "apply the patch",
            }
            item |= {
                "verdict": v.get("verdict", "unverified"),
                "check": v.get("note", ""),
                "patch_file": d.get("patch_file", ""),
                "patch_ok": v.get("patch_ok"),
                "review_patch_file": v.get("patch_file", ""),
            }
            for key in place(item):
                items[key].append(item)
        for i, d in enumerate((row["review"] or {}).get("new_defects") or []):
            item = {
                "id": f"{row['lane']}-new{i}",
                "severity": d["severity"],
                "kind": "hands-on",
                "title": d["title"],
                "where": d.get("where", ""),
            }
            item |= {"evidence": d["evidence"], "patch_file": d.get("patch_file", ""), "verdict": "confirmed"}
            for key in place(item):
                items[key].append(item)
        for i, d in enumerate((row["review"] or {}).get("friction") or []):
            if d.get("verdict") == "change":
                item = {
                    "id": f"{row['lane']}-friction{i}",
                    "severity": d.get("rank", "nice"),
                    "kind": "friction",
                    "title": d["what"],
                    "where": d.get("change", ""),
                }
                item |= {"evidence": d["what"], "fix": d.get("change", ""), "verdict": "confirmed"}
                for key in place(item):
                    items[key].append(item)
    ledger = json.loads((REPORTS / "ledger.json").read_text()) if (REPORTS / "ledger.json").exists() else []
    for i, entry in enumerate(ledger):
        item = {
            "id": f"L-{i}",
            "severity": entry.get("severity", "should"),
            "kind": "ledger",
            "title": entry["title"],
            "where": entry.get("where", ""),
        }
        item |= {
            "evidence": entry.get("evidence", ""),
            "fix": entry.get("fix", ""),
            "verdict": "open before the review",
        }
        for key in place(item):
            items[key].append(item)
    folder = REPORTS / "fix-items"
    folder.mkdir(exist_ok=True)
    order = {"blocker": 0, "should": 1, "nice": 2}
    for key, rows in items.items():
        rows.sort(key=lambda r: order.get(str(r["severity"]), 3))
        put(folder / f"{key}.json", json.dumps(rows, indent=1, ensure_ascii=False))
        print(key, len(rows), {s: sum(1 for r in rows if r["severity"] == s) for s in order})
    put(folder / "left.json", json.dumps(left, indent=1, ensure_ascii=False))
    put(folder / "ask.json", json.dumps(ask, indent=1, ensure_ascii=False))
    print("left", len(left), "| for the maintainer", len(ask))


NOT_RIGHT = ("not_fixed", "partly", "regression", "ruling_not_followed", "left_is_wrong", "too_complex")


def second(folder: Path, needs: Path) -> None:
    """Collect the fix round, and write the lists of the pass after it into dev/reports/fix-items2/.

    A lane's second list holds: batches that gave no report, what its testers left open, the defects that testers
    met outside their batch, the requests of other lanes that nobody dealt with, and its part of the late list.
    F12 gets the document requests of all lanes, F0 their contract changes.
    """
    got = results(folder)
    plan = json.loads((REPORTS / "fix-items" / "lanes.json").read_text())
    todo: dict[str, list[dict[str, object]]] = {key: [] for key in LANES}
    whole, tally = [], Counter()
    for row in plan:
        key = row["id"]
        for k, ids in enumerate(row["batches"], 1):
            fix, test = got.get(f"fix:{key}.{k}"), got.get(f"test:{key}.{k}")
            repair, recheck = got.get(f"repair:{key}.{k}"), got.get(f"recheck:{key}.{k}")
            whole.append(
                {"lane": key, "batch": k, "ids": ids, "fix": fix, "test": test, "repair": repair, "recheck": recheck}
            )
            if not isinstance(fix, dict):
                todo[key].append(
                    {"kind": "not started", "ids": ids, "what": "This batch gave no report: do it from the work list."}
                )
                tally["batches without a report"] += 1
                continue
            for item in fix["items"]:
                tally[item["status"]] += 1
            last = recheck if isinstance(recheck, dict) else test
            if not isinstance(last, dict):
                todo[key].append(
                    {"kind": "not tested", "ids": ids, "what": "No tester reported on this batch: test it."}
                )
                tally["batches without a tester"] += 1
                continue
            said = {o["id"] for o in last.get("open") or []}
            for o in last.get("open") or []:
                todo[key].append({"kind": "open", "unverified_repair": bool(repair) and not recheck} | o)
            for v in last.get("items") or []:
                if v["verdict"] in NOT_RIGHT and not v.get("fixed_by_me") and v["id"] not in said:
                    todo[key].append({"kind": "open", "id": v["id"], "wrong": v["verdict"], "how_to_see": v["how"]})
            for report in (test, recheck):
                for d in (report or {}).get("new_defects") or []:
                    todo[lane(d.get("where", ""))].append({"kind": "new", "found_by": f"the tester of {key}.{k}"} | d)
            for report in (fix, repair):
                for d in (report or {}).get("docs_requests") or []:
                    todo["F12"].append({"kind": "docs", "from": key} | d)
                for d in (report or {}).get("contract_changes") or []:
                    todo["F0"].append({"kind": "contract", "from": key} | d)
    for file in sorted(needs.glob("*/*.json")):
        try:
            todo[file.parent.name if file.parent.name in todo else "F0"].append(
                {"kind": "need"} | json.loads(file.read_text())
            )
        except ValueError:
            todo["F0"].append({"kind": "need", "what": file.read_text(errors="replace"), "file": str(file)})
    refused = [json.loads(f.read_text()) | {"to": f.parent.parent.name} for f in sorted(needs.glob("*/refused/*.json"))]
    late = REPORTS / "fix-items" / "late.json"
    for item in json.loads(late.read_text()) if late.exists() else []:
        for key in place(item) | {lane(str(w)) for w in item.get("ruling_files") or []}:
            todo[key].append(item | {"kind": "late", "was": item["kind"]})
    for rows in todo.values():
        tally["second pass"] += len(rows)
    (REPORTS / "fix-round.json").write_text(
        scrub(json.dumps({"batches": whole, "refused": refused}, indent=1, ensure_ascii=False))
    )
    out = REPORTS / "fix-items2"
    out.mkdir(exist_ok=True)
    for key, rows in todo.items():
        (out / f"{key}.json").write_text(scrub(json.dumps(rows, indent=1, ensure_ascii=False)))
        print(key, len(rows), dict(Counter(str(r["kind"]) for r in rows)))
    print(dict(tally), "| refused requests", len(refused))


if __name__ == "__main__":
    if sys.argv[1:2] == ["second"]:
        second(Path(sys.argv[2]), Path(sys.argv[3]))
    elif sys.argv[1:2] == ["collect"]:
        collect(Path(sys.argv[2]), Path(sys.argv[3]) if len(sys.argv) > 3 else None)
    elif sys.argv[1:2] == ["lanes"]:
        lanes()
    else:
        sys.exit(__doc__)
