"""The task battery that checks live models, here with scripted replies: its tasks can be passed."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


@pytest.mark.timeout(900)
def test_every_task_passes_with_the_right_replies(tmp_path):
    out = tmp_path / "records.json"
    run = [sys.executable, "dev/live/battery.py", "--model", "fake", "--out", str(out)]
    home = os.environ | {"HOME": str(tmp_path), "PYPTR_HOME": str(tmp_path / "pyptr")}
    done = subprocess.run(run, cwd=ROOT, env=home, capture_output=True, text=True, timeout=890)
    assert done.returncode == 0, done.stdout + done.stderr
    records = json.loads(out.read_text())
    assert len(records) > 10 and all(record["passed"] for record in records), done.stdout
