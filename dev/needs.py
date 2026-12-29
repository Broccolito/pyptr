"""Print what built units need from one unit: python3 dev/needs.py B1 [more ids]. Reads dev/reports/harden-*.json."""
import json
import re
import sys
from pathlib import Path

wanted = sys.argv[1:] or ["Integrator"]
for path in sorted(Path(__file__).parent.glob("reports/harden-*.json")):
    source = path.stem.removeprefix("harden-")
    for line in json.loads(path.read_text()).get("needs_from_others") or []:
        head = line.split(":", 1)[0]
        ids = set(re.findall(r"[ABC]\d+|Integrator|integrator", head))
        ranges = re.findall(r"([ABC])(\d+)\s*(?:-|to)\s*[ABC]?(\d+)", head)
        for letter, lo, hi in ranges:
            ids |= {f"{letter}{n}" for n in range(int(lo), int(hi) + 1)}
        if any(w in ids or w.lower() in {i.lower() for i in ids} for w in wanted):
            print(f"[from {source}] {line}\n")
