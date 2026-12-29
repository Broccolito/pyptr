"""How long a typed key takes to appear while the calling thread is busy: python compare/latency.py"""

from __future__ import annotations

import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
sys.path[:0] = [str(HERE.parent)]
from ptyterm import CTRL_C, CTRL_U, ENTER, Term  # noqa: E402

CASES = {
    "idle prompt": "",
    "time.sleep": "!import time; time.sleep(100)",
    "pure Python loop": "!while True: pass",
    "a C call that keeps the GIL": "!import time; time.sleep(0.5); sum(range(200_000_000))",
}


def key_delays(t: Term, seconds: float) -> list[float]:
    delays, end, n = [], time.monotonic() + seconds, 0
    while time.monotonic() < end:
        n += 1
        key, before = "abcdefghij"[n % 10], len(t.raw)
        start = time.perf_counter()
        t.send(key)
        while key.encode() not in t.raw[before:]:
            if not t._read(20):
                raise TimeoutError(t.transcript)
        delays.append(1000 * (time.perf_counter() - start))
        t.pump(0.03)
    return delays


if __name__ == "__main__":
    gil = getattr(sys, "_is_gil_enabled", lambda: True)()
    print(sys.version.split()[0], "with the GIL" if gil else "free-threaded")
    with Term([sys.executable, str(HERE.parent / "chat.py")]) as t:
        t.wait("peter>")
        for name, code in CASES.items():
            if code:
                t.send(code, ENTER).wait("▌")
            delays = key_delays(t, 2)
            t.send(CTRL_U)
            start = time.perf_counter()
            if code:
                t.send(CTRL_C).wait("▌", gone=True, timeout=60)
            stop = 1000 * (time.perf_counter() - start)
            print(f"{name:28} median {statistics.median(delays):6.1f} ms   worst {max(delays):7.1f} ms"
                  + (f"   Ctrl-C to prompt {stop:6.0f} ms" if code else ""), flush=True)
            t.pump(0.5)
