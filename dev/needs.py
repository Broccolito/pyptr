"""Print what built units need from one unit: python3 dev/needs.py B1 [more ids]. Reads each unit's latest report in dev/reports/."""
import json
import re
import sys
from pathlib import Path

wanted = sys.argv[1:] or ["Integrator"]
reports = {p.stem.split("-", 1)[1]: p for stage in ("impl", "harden") for p in Path(__file__).parent.glob(f"reports/{stage}-*.json")}
for source, path in sorted(reports.items()):
    for line in json.loads(path.read_text()).get("needs_from_others") or []:
        head = line.split(":", 1)[0]
        ids = set(re.findall(r"[ABCD]\d+", head))
        low = head.lower()
        ids |= {"Integrator"} if "integrat" in low else set()
        ids |= {"C9", "C10"} if "front end" in low else set()
        ids |= set(wanted) if "all units" in low else set()
        ranges = re.findall(r"([ABC])(\d+)\s*(?:-|to)\s*[ABC]?(\d+)", head)
        for letter, lo, hi in ranges:
            ids |= {f"{letter}{n}" for n in range(int(lo), int(hi) + 1)}
        if any(w in ids or w.lower() in {i.lower() for i in ids} for w in wanted):
            print(f"[from {source}] {line}\n")
