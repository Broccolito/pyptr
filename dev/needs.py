"""Print what built units need from one unit: python3 dev/needs.py B1 [more ids or words]. Reads each unit's latest report in dev/reports/.

An id (B1, K2, P3) matches ids named before the first colon of a line; any other word (_gateway, kernel) matches as text there.
"""

import json
import re
import sys
from pathlib import Path

wanted = sys.argv[1:] or ["Integrator"]
reports = {
    p.stem.split("-", 1)[1]: p
    for stage in ("impl", "harden")
    for p in Path(__file__).parent.glob(f"reports/{stage}-*.json")
}
for source, path in sorted(reports.items()):
    for line in json.loads(path.read_text()).get("needs_from_others") or []:
        head = line.split(":", 1)[0]
        ids = set(re.findall(r"[ABCDKMP]\d+", head))
        low = head.lower()
        ids |= {"Integrator"} if "integrat" in low else set()
        ids |= {"C9", "C10"} if "front end" in low else set()
        ids |= set(wanted) if "all units" in low else set()
        ranges = re.findall(r"([ABC])(\d+)\s*(?:-|to)\s*[ABC]?(\d+)", head)
        for letter, lo, hi in ranges:
            ids |= {f"{letter}{n}" for n in range(int(lo), int(hi) + 1)}
        words = [w.lower() for w in wanted if not re.fullmatch(r"[A-Z]\d+", w)]
        if any(w in ids or w.lower() in {i.lower() for i in ids} for w in wanted) or any(w in low for w in words):
            print(f"[from {source}] {line}\n")
