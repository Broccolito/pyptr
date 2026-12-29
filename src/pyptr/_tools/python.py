"""The `python` tool: agent code in the session's namespace, with undo, a recording and figures."""

from __future__ import annotations

import math
import threading
import time
from typing import TYPE_CHECKING

from .. import _gate, _redact
from .._types import Changes, EvalResult, Text, ToolResult, to_json

if TYPE_CHECKING:
    from .._loop import Run

IMAGES = 3  # figures of one call that the model gets
UNATTENDED_SECONDS = 3600.0  # after which code is stopped when nobody is there to do it
_PAUSE = 0.05  # seconds between two pieces of streamed output


def run(ctx: Run, *, code: str, record: bool = True, timeout: float | None = None) -> ToolResult:
    """Run code that the gate has passed. A Ctrl-C is raised again, with the ToolResult as its `result`."""
    from .. import _evaluate
    from . import RESULT_TOKENS

    session, guard = ctx.session, ctx.guard
    plan = guard.mode == "plan"
    ns = dict(session.ns) if plan else session.ns  # what a plan assigns is thrown away
    asked = timeout if timeout and 0 < timeout < math.inf else session.settings.get("timeout")
    limit = asked or (None if ctx.ui.can_ask else UNATTENDED_SECONDS)
    loop = getattr(ctx, "loop", None)  # of a caller that awaits
    stream = _Stream(ctx)
    interrupt: KeyboardInterrupt | None = None
    if not plan:
        session.checkpoints.before(ns, code, label=code.strip().partition("\n")[0][:80], turn=session.turns)
    try:
        with _gate.armed(guard):
            result = _evaluate.evaluate(code, ns, timeout=limit, cancel=ctx.cancel, on_output=stream.write, loop=loop)
    except KeyboardInterrupt as error:
        interrupt, result = error, getattr(error, "result", None) or EvalResult("interrupt")
    if plan:
        result.changes = Changes()
    lost = [] if plan else session.checkpoints.after(ns, spawned=guard.spawned)
    stream.close()

    text = _evaluate.result_text(result, budget=RESULT_TOKENS)
    notes = [note for note in guard.notes if note not in text]
    shown = result.images[:IMAGES] if ctx.model.images else []
    if left := len(result.images) - len(shown):
        why = f"at most {IMAGES} per call" if ctx.model.images else "this model does not take images"
        notes.append(f"[{left} of {len(result.images)} figures not attached: {why}.]")
    answer = ToolResult(
        [Text("\n".join([text, *notes, *lost])), *shown],
        is_error=result.status != "ok",
        value=result,
        details={"status": result.status, "changes": result.changes},
    )
    append(ctx, code, result, record=record)
    if interrupt:
        interrupt.result = answer  # type: ignore[attr-defined]
        raise interrupt
    return answer


def append(ctx: Run, code: str, result: EvalResult, *, record: bool = True) -> None:
    """Append the call to the session. Code that changed the person's objects is always recorded."""
    ctx.session.append(
        {
            "type": "code",
            "turn": ctx.session.turns,
            "call": ctx.call_id,
            "code": code,
            "status": result.status,
            "output": result.output,
            "outputs": result.outputs,
            "images": len(result.images),
            "changes": to_json(result.changes),
            "elapsed": round(result.elapsed, 3),
            "record": ctx.guard.mode != "plan" and (record or bool(result.changes)),
        }
    )


class _Stream:
    """Sends output to the front ends while the code runs: secrets removed, and not for every small write."""

    def __init__(self, ctx: Run) -> None:
        self.ctx, self.id = ctx, ctx.call_id
        self.redactor = _redact.Redactor()
        self.held: list[str] = []
        self.sent = 0.0
        self.late: threading.Timer | None = None  # sends what was held when no more comes
        self.lock = threading.RLock()  # threads of the code may write too

    def write(self, text: str) -> None:
        with self.lock:
            self.held.append(text)
            left = _PAUSE - (time.monotonic() - self.sent)
            if left <= 0:
                self._send(self._ready())
            elif self.late is None:
                self.late = threading.Timer(left, self._send_late)
                self.late.daemon = True
                with _gate.trusted():
                    self.late.start()

    def _send_late(self) -> None:
        with self.lock:
            if self.late:
                self.late = None
                self._send(self._ready())

    def close(self) -> None:
        with self.lock:
            if self.late:
                self.late.cancel()
                self.late = None
            self._send(self._ready() + self.redactor.flush())

    def _ready(self) -> str:
        text = self.redactor.feed("".join(self.held))
        self.held.clear()
        return text

    def _send(self, text: str) -> None:
        self.sent = time.monotonic()
        if text:
            with _gate.trusted():
                self.ctx.session.emit("tool_output", id=self.id, text=text)
