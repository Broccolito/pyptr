"""Drive a real kernel with jupyter_client and log every message."""

import json
import sys
import time

from jupyter_client.manager import start_new_kernel


class Kernel:
    def __init__(self, **kw):
        self.manager, self.client = start_new_kernel(startup_timeout=180, **kw)
        self.log = []

    def run(self, code, answers=(), stdin=True, during=None, timeout=600):
        """Execute one cell. Returns (reply, iopub messages). `during(msg, t)` may act while it runs."""
        answers, start = list(answers), time.monotonic()
        request = self.client.execute(code, allow_stdin=stdin)
        seen = []
        while time.monotonic() - start < timeout:
            if during:
                during(seen, time.monotonic() - start)
            if stdin and answers and self.client.stdin_channel.msg_ready():
                ask = self.client.get_stdin_msg()
                seen.append(ask)
                self.client.input(answers.pop(0))
            if self.client.iopub_channel.msg_ready():
                msg = self.client.get_iopub_msg()
                if msg["parent_header"].get("msg_id") != request:
                    self.log.append(msg)
                    continue
                seen.append(msg)
                if msg["msg_type"] == "status" and msg["content"]["execution_state"] == "idle":
                    break
            else:
                time.sleep(0.002)
        reply = self.client.get_shell_msg(timeout=10)
        while reply["parent_header"].get("msg_id") != request:
            reply = self.client.get_shell_msg(timeout=10)
        return reply, seen

    def close(self):
        self.client.stop_channels()
        self.manager.shutdown_kernel(now=True)


def size(msg):
    return len(json.dumps(msg["content"], default=str))


def summary(seen):
    kinds = {}
    for m in seen:
        n, b = kinds.get(m["msg_type"], (0, 0))
        kinds[m["msg_type"]] = (n + 1, b + size(m))
    return kinds
