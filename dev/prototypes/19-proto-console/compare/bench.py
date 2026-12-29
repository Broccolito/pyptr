"""Measures the variants: python compare/bench.py. Every write() of the program is one possible picture."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).parent
sys.path[:0] = [str(HERE.parent), str(HERE)]
WORDS = ["the", "quick", "**brown**", "fox", "jumps", "over", "the", "lazy", "dog", "and", "keeps", "running"]


class Tap(io.RawIOBase):
    """A terminal stream that records each write()."""

    def __init__(self) -> None:
        self.fd, self.log = os.dup(1), []

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return self.fd

    def write(self, data: bytes) -> int:
        data = bytes(data)
        self.log.append((time.time(), data.decode("utf-8", "surrogateescape")))
        done = 0
        while done < len(data):
            done += os.write(self.fd, data[done:])
        return done


def child(name: str, report: str) -> None:
    import variants
    tap = Tap()
    cpu = time.process_time()
    term = variants.VARIANTS[name](io.TextIOWrapper(io.BufferedWriter(tap, 1 << 20), "utf-8", write_through=False))
    while term.typed() != "my draft":
        time.sleep(0.01)
    term.write("BEGIN\n")
    begin, cpu = time.time(), time.process_time()
    for n in range(20):
        line = ""
        for word in WORDS:
            line += word + " "
            term.write("", line[-70:])
            time.sleep(0.01)
        term.write(f"row {n}\n", "")
    for n in range(20, 2020):
        term.write(f"row {n}\n")
    cpu = time.process_time() - cpu
    time.sleep(1)
    term.close()
    Path(report).write_text(json.dumps({"begin": begin, "cpu": cpu, "log": tap.log}))


def measure(name: str) -> dict[str, object]:
    import pyte
    from ptyterm import Term
    report = tempfile.mktemp()
    with Term([sys.executable, __file__, name, report]) as t:
        t.pump(0.5)
        t.wait("peter>").send("my draft")
        t.exit_status(300)
        rows = [r for r in t.transcript.split("\n") if r.startswith("row ")]
    data = json.loads(Path(report).read_text())
    os.unlink(report)
    screen = pyte.Screen(80, 24)
    stream = pyte.Stream(screen)
    without, twice, frames, size, started = 0, 0, 0, 0, False
    log = data["log"][:-3]  # closing
    for _, text in log:
        stream.feed(text.replace("\n", "\r\n"))
        started = started or "BEGIN" in "\n".join(screen.display)
        if started:
            shown = sum("my draft" in row for row in screen.display)
            frames, size = frames + 1, size + len(text.encode())
            without, twice = without + (shown == 0), twice + (shown > 1)
    return {"variant": name, "writes": frames, "kB": round(size / 1e3), "without the draft": without,
            "draft twice": twice, "rows kept": len(set(rows)), "rows printed twice": len(rows) - len(set(rows)),
            "in order": rows == sorted(rows, key=lambda r: int(r[4:])),
            "live words shown": any("jumps" in text for _, text in log), "cpu s": round(data["cpu"], 2)}


if __name__ == "__main__":
    if len(sys.argv) > 1:
        child(*sys.argv[1:])
    else:
        for name in ("chosen", "patch_stdout", "rich_live", "by_hand"):
            print(measure(name), flush=True)
