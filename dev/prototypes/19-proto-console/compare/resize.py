"""What each variant leaves behind when a real terminal is resized: python compare/resize.py"""

from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
sys.path[:0] = [str(HERE.parent)]
from ptyterm import Tmux  # noqa: E402

for name in ("chosen", "patch_stdout", "rich_live", "by_hand"):
    with Tmux([sys.executable, str(HERE / "variants.py"), name], 100, 20) as t:
        t.wait("peter>").send("-l", "DRAFT that is long enough to wrap in a narrow terminal, 中文 and more words")
        t.wait("more words")
        for cols, rows in ((60, 20), (40, 12), (110, 30), (50, 15), (100, 20)):
            t.resize(cols, rows)
            time.sleep(0.8)
        t.wait("row 19")
        text = t.transcript
        rows_kept = sum(any(line.startswith(f"row {n}") for line in text.split("\n")) for n in range(20))
        print(f"{name:13} drafts {text.count('DRAFT')}   status rows {text.count('▌')}   rows kept {rows_kept}/20"
              f"   live rows {text.count('a row still')}   (each should be 1)", flush=True)
