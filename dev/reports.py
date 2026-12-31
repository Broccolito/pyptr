"""Copy unit reports out of a workflow journal: python dev/reports.py <workflow dir> [...]. Prints one line per unit."""

import json
import sys
from pathlib import Path

OUT = Path(__file__).parent / "reports"
for wf in sys.argv[1:]:
    labels = {}
    for line in Path(wf, "journal.jsonl").read_text().splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "started":
            labels[e["key"]] = e["label"]
        elif e.get("type") == "result" and isinstance(e.get("result"), dict):
            name = labels.get(e["key"], "unknown").replace(":", "-")
            r = e["result"]
            (OUT / f"{name}.json").write_text(json.dumps(r, indent=1, ensure_ascii=False))
            print(
                name,
                "lines",
                r.get("code_lines"),
                "pass",
                r.get("tests_passed"),
                "fail",
                r.get("tests_failed"),
                "lint",
                r.get("lint_clean"),
                "needs",
                len(r.get("needs_from_others") or []),
                "contract",
                len(r.get("contract_changes") or []),
                "concerns",
                len(r.get("concerns") or []),
            )
