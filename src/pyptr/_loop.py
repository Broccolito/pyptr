"""The agent loop: ask the model, run the tools it calls, and go on until it is done."""

from __future__ import annotations

import contextvars
import inspect
import itertools
import math
import re
import threading
from collections import deque
from collections.abc import Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Any

from . import _config, _gate, _lane, _plugins, _prompt, _providers, _redact, _store, _text, _tools
from ._errors import (
    BudgetExceeded,
    Cancelled,
    ConfigError,
    MaxTurns,
    PermissionDenied,
    ProviderError,
    PyptrError,
    ReplayError,
    SetupError,
)
from ._providers import _catalog
from ._providers._http import retryable
from ._session import Input, Session, is_answer, stricter
from ._types import (
    Block,
    Delta,
    Event,
    Message,
    ModelInfo,
    Provider,
    Question,
    Text,
    Thinking,
    ToolCall,
    ToolResult,
    Usage,
)
from ._usage import Ledger, price

if TYPE_CHECKING:
    from ._types import UI

RETRIES = 2  # of a request that failed for a passing reason, after those of the adapter
STEER_TEXT = "The user sent this message while you were working: {}"
EXTENSION_TEXT = "Extension {} sent this note (not from the user): {}"
REMINDER_TEXT = (
    "Your previous response hit the output token limit before producing any reply or tool call. Keep reasoning brief "
    "and output your reply or tool call now."
)
RETURN_TEXT = "When you are done, pass the result to peter.ret(x). It has to be of this type: {}."
RETURN_AGAIN_TEXT = "No result was passed to peter.ret(). Pass it now; it has to be of this type: {}."
UNRUN_TEXT = "Tool call not executed: the response stopped ({}) before the call was complete."
CUT_TEXT = "The reply stopped at the model's output limit, so it may be incomplete."
SECRET_TEXT = "A secret in the prompt was replaced by its name before it was sent."
SECRET_ASK = "The prompt holds a secret. Send it with the secret replaced by its name?"
UNPRICED_TEXT = (
    "The cost budget of this call ({}) is not enforced: {} has no prices, so its cost is unknown; tokens and turns "
    "limits still apply."
)
UNLISTED_TEXT = "{} is not in pyptr's list of models: its limits and prices are not known."
LEVEL_TEXT = "{} has no thinking level {}: {}."
UNMET_TEXT = "The model gave no value of the type {}, so session.value has none."
PLAN_TEXT = "The plan is kept in {}."
UNTHOUGHT_TEXT = "The thinking level is not sent: pyptr can set it on Bedrock only for models made by Anthropic."

# Texts by which providers say that a request is too long. From Pi (MIT license), https://github.com/badlogic/pi-mono
_TOO_LONG = re.compile(
    r"prompt (?:is )?too long|request_too_large|input is too long for requested model|exceeds the context window|"
    r"exceeds (?:the )?(?:model'?s )?maximum context length|input token count.*exceeds the maximum|"
    r"maximum prompt length is \d+|reduce the length of the messages|maximum context length is \d+ tokens|"
    r"exceeds (?:the )?maximum allowed input length of [\d,]+ tokens?|longer than the model'?s context length|"
    r"exceeds the limit of \d+|exceeds the available context size|greater than the context length|"
    r"context window exceeds limit|exceeded model token limit|too large for model with \d+ maximum context length|"
    r"but the configured context size is [\d,]+ tokens?|model_context_window_exceeded|"
    r"range of input length should be|context[_ ]length[_ ]exceeded|too many tokens|token limit exceeded",
    re.IGNORECASE,
)
_REFUSED = re.compile(r"HTTP 40[13]\b")
_NO_MODEL = re.compile(r"HTTP 404\b|\bmodel\b.*(?:identifier is invalid|not found|does not exist)", re.IGNORECASE)
_NOT_TOO_LONG = re.compile(r"^(?:Throttling error|Service unavailable):|rate limit|too many requests", re.IGNORECASE)

_current: contextvars.ContextVar[Run | None] = contextvars.ContextVar("pyptr_run", default=None)


def current_run() -> Run | None:
    """The run whose code is being executed here, or None."""
    return _current.get()


def run(session: Session, ui: UI | None = None) -> Iterator[Event]:
    """Run what is queued in a session and give the events. It ends with "run_end", and raises only for Ctrl-C.

    Args:
        session: The session.
        ui: The front end. The default is the one that fits where Python runs.

    Raises:
        PyptrError: The run could not start; nothing was recorded.
    """
    return Run(session, ui).events()


class _NoModel:
    """The provider of a run in which no model is asked."""

    name = "mcp"


def run_call(
    session: Session,
    call: ToolCall,
    note: str,
    *,
    timeout: float | None = None,
    cancel: threading.Event | None = None,
    mode: str | None = None,
) -> ToolResult:
    """Run one tool call in a session as if its model had made it: gate, undo, recording and hooks are the same.

    No model is asked, and no person.

    Args:
        session: The session. It must not run.
        call: The call.
        note: What the model of a later prompt reads before such calls: where they come from.
        timeout: Seconds that code may run. The recorded call does not have it.
        cancel: Set it from another thread to stop the call.
        mode: The mode for this call alone, such as "plan".

    Returns:
        The result, which is an error when the call failed, was refused or was stopped with Ctrl-C.
    """
    from ._ui import QuietUI

    with _config.override(noninteractive_ask="deny", replay="off"):
        about: Any = _NoModel(), ModelInfo("mcp", "client", images=True, local=True), None
        run = Run(session, QuietUI(), route=about)
        run.cancel = cancel or run.cancel
        session.claim(run)
        session.status, session.reason = "running", None
        try:
            _store.remember(session)
            session.open()
            session.emit("run_start")
            messages = session.messages
            if not messages or is_answer(messages[-1]):  # what a later prompt to this session builds on
                with run.active():
                    blocks = [*(() if messages else _prompt.first_blocks(run)), *_prompt.turn_blocks(run)]
                session._starts.append(len(messages))
                run._add(Message("user", [*blocks, Text(note)], meta={"kind": "operator"}))
            session.checkpoints.position = len(messages)
            run._add(Message("assistant", [call], "mcp", "client", stop_reason="tool_use"))
            run.guard.mode = mode or run.guard.mode
            timed = call if timeout is None else replace(call, args={**call.args, "timeout": timeout})
            try:
                result = run._call(timed)
            except KeyboardInterrupt as stop:  # it ends this call and nothing else
                found = getattr(stop, "result", None)
                result = found if isinstance(found, ToolResult) else ToolResult.of("Interrupted.", is_error=True)
            run._answer_call(call, result)
        finally:
            run._settle("done", None)
    return result


class _Stopped(Exception):
    """`cancel()` was called."""


class Run:
    """One run of a session: from a prompt to the model's last answer.

    Making one checks all that can be checked before anything is recorded or sent: the model, its key, the consent, the
    tools and the options.
    """

    def __init__(
        self,
        session: Session,
        ui: UI | None = None,
        *,
        steps: int | None = None,
        loop: Any = None,
        route: tuple[Provider, ModelInfo, str | None] | None = None,
    ) -> None:
        session.check_free()
        settings = session.settings
        self.session, self.steps, self.loop = session, steps, loop
        self.ui = ui or session.front_end()
        self.lane = _lane.Lane()
        self.cancel = threading.Event()
        self.turn = 0  # model requests so far
        self.nested = 0  # calls of peter() by the code that runs now
        self.call_id: str | None = None
        self.compact_soon = False
        self.focus: str | None = None  # what that summary must keep
        self.told = ""  # the mode that the model knows
        self.returned = False  # peter.ret() was called
        self.new: deque[Event] = deque()
        self._notices: list[str] = []
        outer = current_run() if _lane.in_agent() else None
        if outer is None and (settings.get("replay") or _config.get("replay")) == "replay":
            raise ReplayError("This call has no recorded answer to replay.", hint='To ask the model: replay="live".')
        self._notices += _prompt.settle_trust(session, self.ui)
        self.provider, self.model, self.thinking = route or self._route()
        consent(self.provider, self.model, self.ui)
        self.budget: Mapping[str, float] | None = _config.get("budget") | (settings.get("budget") or {}) or None
        Ledger().check(dict.fromkeys(self.budget or (), math.inf))  # the names
        self._since = len(session.usage.rows)
        self.most = settings.get("max_turns") or _config.get("max_turns")
        self.guard: _gate.Guard = _gate.Guard(
            stricter(session.mode, outer.guard.mode) if outer else session.mode,  # code gets no looser mode this way
            _config.project_root(),
            _gate.rules(),
            self.ui.approve if self.ui.can_ask else None,
            on_write=session.checkpoints.save_file,
            on_spawn=session.checkpoints.save_command,
            emit=session.emit,
        )
        with self.active():
            self._notices += _plugins.prepare(session)
            self.tools = _tools.for_run(self)
        self._check_input()

    # ---- before it starts

    def _route(self) -> tuple[Provider, ModelInfo, str | None]:
        route, ui = self.session.route, self.ui
        if not isinstance(route, tuple):
            try:
                route = _providers.resolve(route)
            except SetupError:
                if route is not None or not ui.can_ask or self.session.parent is not None or _lane.in_agent():
                    raise
                from ._setup import setup
                from ._tools.members import AskThrough

                if not setup(ask=AskThrough(ui)):
                    raise
                route = _providers.resolve()
            self._about(route[0], route[1])
        provider, model, thinking = route
        if model.kind == "decision":
            raise ConfigError(
                f"{model.ref} is a decision model: it answers one question about data and cannot chat.",
                hint='Give the data after the question, or name a chat model: model="sonnet".',
            )
        named = self.session.route.rpartition(":")[2].lower() if isinstance(self.session.route, str) else ""
        if wanted := self.session.settings.get("thinking") or (named if named in _catalog.LEVELS else None):
            thinking = _catalog.level(model, wanted)
            if thinking != wanted != "off" and self.session.state.get("level") != (model.ref, wanted):
                self.session.state["level"] = model.ref, wanted
                self._notices.append(LEVEL_TEXT.format(model.ref, wanted, f"{thinking or 'none'} is sent"))
        api = getattr(getattr(provider, "record", None), "api", None)
        if thinking and api == "bedrock" and _catalog.facts(model).get("owner") != "anthropic":
            self._notices.append(UNTHOUGHT_TEXT)
        return provider, model, thinking

    def _about(self, provider: Provider, model: ModelInfo) -> None:
        if getattr(provider, "runs_tools", False):  # it keeps to the limits itself
            return
        if not model.local and not _catalog.facts(model) and model.context_window is None:
            self._notices.append(UNLISTED_TEXT.format(model.ref))

    def _check_input(self) -> None:
        limit = (self.budget or {}).get("cost")
        if limit is not None and self.model.price_in is None:
            self._notices.append(UNPRICED_TEXT.format(_text.money(limit), self.model.ref))
        waiting = list(self.session._queue)
        if any(item.images for item in waiting) and not self.model.images:
            raise ConfigError(f"{self.model.ref} does not take images.")
        secret = any(item.secret for item in waiting)
        if secret and _config.get("prompt_secrets") == "ask" and not (self.ui.can_ask and yes(self.ui, SECRET_ASK)):
            raise PermissionDenied("Nothing was sent: the prompt holds a secret.")
        if secret:
            self._notices.append(SECRET_TEXT)

    # ---- the run

    @property
    def rows(self) -> list[Usage]:
        """The model requests of this run, with those of sub-agents and System 1."""
        return self.session.usage.rows[self._since :]

    def show(self, event: Event) -> None:
        """Pass an event on: at once to the front end, and to whoever reads `events()`."""
        with suppress(Exception):  # a front end that fails does not stop the work
            self.ui.emit(event)
        self.new.append(event)

    @contextmanager
    def active(self) -> Iterator[None]:
        """This is the current run inside the block."""
        token = _current.set(self)
        try:
            with _lane.use(self.lane):
                yield
        finally:
            _current.reset(token)

    def begin(self) -> None:
        """Take the session. From here on everything is recorded."""
        session = self.session
        if not session._queue and (not session.messages or is_answer(session.messages[-1])):
            raise ConfigError("There is nothing to run: give a prompt.")
        session.claim(self)
        session.runs += 1
        session.use((self.provider, self.model, self.thinking))
        session.status, session.reason, session.error = "running", None, None
        if session.parent is None:
            _store.remember(session)
        elif session not in session.parent.children:
            session.parent.children.append(session)
        session.open()
        old, new = session.told, session.facts()
        if old and old[:2] != new[:2]:
            session.append({"type": "model", "value": self.model.ref, "thinking": self.thinking})
        if old and old[2] != new[2]:
            session.append({"type": "mode", "value": session.mode})
        session.told = new
        if session.begun:
            reason, session.begun = session.begun, ""
            session.emit("session_start", reason=reason)
        session.emit("run_start")
        for text in self._notices:
            session.emit("notice", text=text, level="info")

    def events(self) -> Generator[Event, None, None]:
        """The run. Its generator has to be read to the end, or closed."""
        session = self.session
        status: str = "aborted"
        reason: str | None = "interrupted"
        error: Exception | None = None
        interrupt: BaseException | None = None
        try:
            self.begin()
            status, reason = (yield from self._work()), None
        except (KeyboardInterrupt, Cancelled) as stop:
            if isinstance(stop, Cancelled) and self.cancel.is_set():
                reason = "cancelled"
            else:
                interrupt = stop
        except _Stopped:
            reason = "cancelled"
        except Exception as stop:
            if session._run is not self:
                raise
            kinds = {BudgetExceeded: "budget", MaxTurns: "max_turns", PermissionDenied: "blocked"}
            error, status = stop, next((name for kind, name in kinds.items() if isinstance(stop, kind)), "error")
            reason = _redact.redact(getattr(stop, "message", "") or f"{type(stop).__name__}: {stop}")
            with suppress(AttributeError):
                stop.session = session  # type: ignore[attr-defined]
            if isinstance(stop, BudgetExceeded):
                session.emit("budget", kind=stop.kind, limit=stop.limit, used=stop.used)
        finally:  # also when the generator is closed
            if session._run is self:
                session.error = error
                self._settle(status, reason)
        if interrupt is not None:
            raise interrupt.with_traceback(None)  # where it hit inside pyptr is of no use to the person
        yield from self._news()

    def _settle(self, status: str, reason: str | None) -> None:
        session = self.session
        session.status, session.reason = status, reason
        for item in list(session._queue) if status == "aborted" else ():
            session._queue.remove(item)
            session.emit("queue", op="drop", kind=item.kind, text=item.text)
        if session.layer:
            session.layer.trim()
        rows = session.usage.rows
        about = {"status": status, "reason": reason, "turn": session.turns, "model": session.model}
        try:
            if session.root._opened:  # not when that is what failed
                session.append({"type": "settle", **about, "usage": rows[session.billed :]})
            session.billed = len(rows)
            session.emit("run_end", status=status, reason=reason)
        finally:
            session._run, session.used = None, _store.now()

    def _news(self) -> Iterator[Event]:
        while self.new:
            yield self.new.popleft()

    def _work(self) -> Generator[Event, None, str]:
        """Prompt after prompt, step after step, until there is nothing left to do. Returns the status."""
        session = self.session
        self._deliver(session.take(idle=True))
        yield from self._news()
        more, reminded = True, False  # whether the model has to be asked
        while True:
            if not more:
                if "returns" in session.settings and not self.returned and not reminded:
                    reminded = more = True
                    self._remind(RETURN_AGAIN_TEXT.format(_type_name(session.settings["returns"])))
                elif not session._queue:
                    self._close()
                    return "done"
            self._check()
            if self.turn >= self.most:
                raise self._enough()
            if self.steps is not None and self.turn >= self.steps:
                return "idle"
            if self.turn:  # nothing leaves the queue when no more may be sent
                if self.told != self.guard.mode:  # it changed since the prompt
                    self._remind(_prompt.mode_block(self))
                self._deliver(session.take(idle=not more))
            self.told = self.guard.mode
            reply = yield from self._answer()
            more = yield from self._act(reply)
            session.emit("turn_end")
            yield from self._news()

    def _close(self) -> None:
        """At the end of the work: say that the wanted value is missing, and keep a plan."""
        session = self.session
        if "returns" in session.settings and not self.returned:
            text = UNMET_TEXT.format(_type_name(session.settings["returns"]))
            if why := session.state.pop("unmet", None):
                text += f" What it gave last does not fit: {why}."
            session.emit("notice", text=_redact.redact(text), level="warn")
        if self.guard.mode == "plan" and session._store and "<proposed_plan>" in session.text and session.plan:
            self._keep(_redact.redact(session.plan) + "\n")

    def _keep(self, plan: str) -> None:
        """Write a plan to `.pyptr/plans`, once."""
        text = plan.encode("utf-8", "replace")
        name = re.sub(r"[^a-z0-9]+", "-", re.sub(r"^\W*(goal|plan)\W+", "", plan.lower()))[:40].strip("-") or "plan"
        with suppress(OSError):
            if (folder := _config.project_dir(create=True)) is None:
                return
            (folder / "plans").mkdir(exist_ok=True)
            for n in itertools.count(1):
                path = folder / "plans" / f"{date.today()}-{name}{f'-{n}' if n > 1 else ''}.md"
                if not path.exists():
                    path.write_bytes(text)
                    self.session.emit("notice", text=PLAN_TEXT.format(path), level="info")
                if path.read_bytes() == text:
                    return

    def _enough(self) -> MaxTurns:
        text = f"The run stopped after its maximum number of turns ({self.most})."
        return MaxTurns(text, hint='To go on: session("Go on"). To allow more: max_turns=...')

    def _check(self) -> None:
        """Stop when the person wants it, or when this run or one above it has used its budget."""
        if self.cancel.is_set():
            raise _Stopped
        above: Run | None = self
        while above is not None:
            ledger = Ledger()
            ledger.rows = above.rows
            ledger.check(above.budget)
            above = None if above.session.parent is None else above.session.parent._run

    # ---- what the model is told

    def _deliver(self, items: Iterable[Input]) -> None:
        """Append queued messages to the conversation. The first of a run and every follow-up start a turn."""
        session = self.session
        for n, item in enumerate(items):
            if item.kind != "agent_report":
                self._pass(item)
            content: list[Block] = []
            working = self.turn > 0 and item.kind != "follow_up"
            if not working and n == 0:
                if not session.messages:
                    content += _prompt.first_blocks(self)
                content += _prompt.turn_blocks(self)
                session._starts.append(len(session.messages))
                if "returns" in session.settings:
                    content.append(Text(RETURN_TEXT.format(_with_fields(session.settings["returns"]))))
            content += [Text(_worded(item, working)), *item.images]
            self._add(Message("user", content, meta={"kind": item.kind}))

    def _pass(self, item: Input) -> None:
        """Let hooks change what is about to be sent, or stop it."""
        for answer in self.session.emit("input", text=item.text, kind=item.kind):
            if answer.get("decision", "allow") != "allow":
                raise PermissionDenied(f"Nothing was sent: {answer.get('reason') or 'a hook refused it'}")
            item.text = _redact.redact(str(answer.get("text", item.text)))

    def _remind(self, text: str) -> None:
        self._add(Message("user", [Text(text)], meta={"kind": "operator"}))

    def _add(self, message: Message) -> None:
        self.session.messages.append(message)
        self.session.append({"type": "message", "turn": self.session.turns, "message": message})

    # ---- one request

    def _answer(self) -> Generator[Event, None, Message]:
        """The model's next message. Failures that may pass are tried again."""
        from . import _compact

        failures, compacted, reminded = 0, False, False
        while True:
            self._check()
            if self.compact_soon or _compact.due(self):
                reason, focus = "agent" if self.compact_soon else "auto", self.focus
                self.compact_soon, self.focus = False, None
                with self.active():
                    _compact.compact(self, reason=reason, focus=focus)
                yield from self._news()
            reply = yield from self._ask()
            text = reply.error or ""
            if reply.stop_reason == "aborted":
                raise _Stopped
            too_long = _TOO_LONG.search(text) and not _NOT_TOO_LONG.search(text)
            if too_long and reply.stop_reason in ("error", "length"):
                size = len(self.session.messages)
                if not compacted:
                    with self.active():
                        _compact.compact(self, reason="overflow")
                if compacted or len(self.session.messages) == size:
                    after = " after one compaction and retry" if compacted else ""
                    raise self._failure(f"the context is still too large{after}: {text}")
                compacted = True
                self.session.emit("retry", attempt=1, delay=0.0, reason=text)
            elif reply.stop_reason == "error":
                if failures == RETRIES or not retryable(text):
                    raise self._failure(text)
                failures += 1
                delay = 2.0**failures
                self.session.emit("retry", attempt=failures, delay=delay, reason=text)
                yield from self._news()
                self.cancel.wait(delay)
            elif reply.stop_reason == "length" and not reply.text.strip() and not reply.tool_calls:
                if reminded:
                    raise ProviderError("The model hit its output token limit before producing a reply or tool call.")
                reminded = True
                self._remind(REMINDER_TEXT)
            else:
                return reply
            yield from self._news()

    def _failure(self, text: str) -> ProviderError:
        text, name, hint = _redact.redact(text), self.provider.name, None
        if _REFUSED.match(text):
            hint = f'The key is wrong or may not use {self.model.ref}. To set another: pyptr.setup("{name}")'
        elif _NO_MODEL.search(text):
            hint = f'Check the name {self.model.ref}: pyptr.models("{name}") lists the models that pyptr knows.'
        return ProviderError(f"The model call failed: {text}", provider=name, model=self.model.id, hint=hint)

    def _ask(self) -> Generator[Event, None, Message]:
        """Send one request and append what comes back.

        A route that runs the tools itself gives a message for each step: every one is appended and counts as a turn.
        """
        session = self.session
        self.turn += 1
        session.emit("turn_start")
        begun = session.checkpoints.position = len(session.messages)
        with self.active():
            request = _prompt.request(self)
        ran: list[tuple[ToolCall, ToolResult]] = []  # by a route that runs the tools itself

        def call_tool(call: ToolCall) -> ToolResult:
            try:
                result = self._call(call)
            except KeyboardInterrupt as error:
                if isinstance(found := getattr(error, "result", None), ToolResult):
                    ran.append((call, found))
                raise
            ran.append((call, result))
            return result

        request.options |= {
            "call_tool": call_tool,
            "notice": lambda text: session.emit("notice", text=_redact.redact(text), level="info"),
            "on_retry": lambda attempt, delay, error: session.emit(
                "retry", attempt=attempt, delay=delay, reason=_redact.redact(str(error))
            ),
        }
        last = next((m.usage for m in reversed(session.messages) if m.usage), None)
        session.emit(
            "request", provider=self.provider.name, model=self.model.id, tokens_est=last.total if last else None
        )
        yield from self._news()
        shown = _Shown(session)
        reply: Message | None = None
        stepped = False  # the results of a step were appended, and the reply goes on
        stream = self.provider.stream(request)
        try:
            for item in stream:
                if stepped and not (isinstance(item, Message) and item.role == "tool"):
                    self._check()
                    if self.turn >= self.most:
                        raise self._enough()
                    self.turn += 1
                    stepped = False
                if isinstance(item, Delta):
                    shown.add(item)
                else:
                    shown.end()
                    shown.partial = []
                    self._receive(item)
                    reply = item if item.role == "assistant" else reply
                    stepped = item.role == "tool"
                yield from self._news()
        except (KeyboardInterrupt, Cancelled, GeneratorExit):
            told = session.messages[begun:]  # the route had no chance to pass on the rest
            known = {call.id for message in told for call in message.tool_calls}
            answered = {message.tool_call_id for message in told}
            if calls := [call for call, _ in ran if call.id not in known]:
                content = [*shown.partial, *calls]
                self._receive(Message("assistant", content, self.model.provider, self.model.id, stop_reason="tool_use"))
            elif shown.partial:
                self._receive(self._broken("aborted", "aborted (interrupted)", shown.partial))
            for call, result in ran:
                if call.id not in answered:
                    self._answer_call(call, result)
            raise
        except (PyptrError, _Stopped):
            raise
        except Exception as error:  # the provider itself is faulty
            reply = self._broken("error", f"{type(error).__name__}: {error}", shown.partial)
            self._receive(reply)
        finally:
            shown.end()
            if close := getattr(stream, "close", None):
                close()
        if reply is None:
            reply = self._broken("error", "the reply ended without a message", shown.partial)
            self._receive(reply)
        if reply.usage:  # what such a route tells at its end only counts for all its steps
            for usage in filter(None, (message.usage for message in session.messages[begun:-1])):
                for name in ("input", "output", "cache_read", "cache_write", "cost"):
                    if getattr(usage, name) is None and getattr(reply.usage, name) is not None:
                        setattr(usage, name, 0)
        yield from self._news()
        return reply

    def _broken(self, stop: str, error: str, partial: list[Block]) -> Message:
        return Message("assistant", partial, self.model.provider, self.model.id, stop_reason=stop, error=error)

    def _receive(self, message: Message) -> None:
        """Append a message of the provider, and count what it cost."""
        if message.role == "assistant":
            usage = message.usage
            if usage is None and (message.stop_reason != "error" and message.content):  # it may be billed: unknown
                usage = Usage(provider=self.model.provider, model=self.model.id)
            if usage is not None:
                usage = message.usage = replace(
                    usage, provider=usage.provider or self.model.provider, model=usage.model or self.model.id
                )
                if usage.cost is None:
                    usage.cost = price(usage, self.model)
                self.session.usage.add(usage)
        self._add(message)
        if message.role == "assistant":
            self.session.emit("message", message=message)
            if message.usage:
                self.session.emit("usage", usage=message.usage)

    # ---- the tools

    def _act(self, reply: Message) -> Generator[Event, None, bool]:
        """Run the calls of a reply. Returns whether the model has to be asked again."""
        calls, stop = reply.tool_calls, reply.stop_reason
        if getattr(self.provider, "runs_tools", False):
            calls = []  # they ran while it answered
        elif stop == "length" and reply.text.strip() and not calls:
            self.session.emit("notice", text=CUT_TEXT, level="warn")
        if stop == "refusal":
            text = _redact.redact(f": {reply.error}" if reply.error else ".")
            self.session.emit("notice", text=f"The model declined to answer{text}", level="warn")
        results: list[ToolResult] = []
        for call in calls:
            if stop == "tool_use":
                try:
                    result = self._call(call)
                except KeyboardInterrupt as error:
                    if isinstance(found := getattr(error, "result", None), ToolResult):
                        self._answer_call(call, found)
                    raise
            else:
                result = ToolResult.of(UNRUN_TEXT.format(stop), is_error=True)
            self._answer_call(call, result)
            results.append(result)
            yield from self._news()
        if self.guard.blocked:
            raise PermissionDenied(
                "The run stopped because an action needs approval and nobody can answer.",
                hint=f"It is {self.guard.blocked}. Run it where a person can answer, allow it with "
                'pyptr.permissions(), or use mode="auto".',
            )
        return bool(results) and stop != "refusal" and not all(result.terminate for result in results)

    def _call(self, call: ToolCall) -> ToolResult:
        self.nested = 0
        if self.session.layer:
            self.session.layer.refresh()
        with self.active():
            return _tools.dispatch(self, call)

    def _answer_call(self, call: ToolCall, result: ToolResult) -> None:
        content: list[Block] = list(result.content)
        self._add(Message("tool", content, tool_call_id=call.id, tool_name=call.name, is_error=result.is_error))

    # ---- without a prompt

    def compact(self, focus: str | None = None) -> None:
        """Compact the conversation outside a run."""
        from . import _compact

        session, status = self.session, self.session.status
        session._run = self
        try:
            with self.active(), _gate.trusted():
                _compact.compact(self, reason="user", focus=focus)
        finally:
            session._run, session.status = None, status


class _Shown:
    """What the reader sees of a reply while it arrives: without secrets, also where one comes in pieces."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.partial: list[Block] = []
        self.at: tuple[str, int] | None = None
        self.redactor = _redact.Redactor()

    def add(self, delta: Delta) -> None:
        if delta.kind == "tool":
            return
        if self.at != (delta.kind, delta.index):
            self.end()
            self.at = delta.kind, delta.index
            self.partial.append(Text("") if delta.kind == "text" else Thinking())
        self.partial[-1].text += delta.text  # type: ignore[union-attr]
        self._send(self.redactor.feed(delta.text))

    def end(self) -> None:
        self._send(self.redactor.flush())
        self.at = None

    def _send(self, text: str) -> None:
        if text and self.at:
            self.session.emit(self.at[0], delta=text)


def _worded(item: Input, working: bool) -> str:
    """A queued message as the model reads it."""
    if item.kind == "extension":
        return EXTENSION_TEXT.format(item.name, item.text)
    if item.kind == "agent_report":
        return f'<agent_report from="{item.name}">\n{item.text}\n</agent_report>'
    return STEER_TEXT.format(item.text) if working else item.text


def _type_name(kind: Any) -> str:
    return kind.__name__ if isinstance(kind, type) else str(kind)


def _with_fields(kind: Any) -> str:
    """A type as the model is told it: a record with its fields, which the name alone does not give."""
    if isinstance(kind, type) and any(hasattr(kind, x) for x in ("__dataclass_fields__", "_fields", "model_fields")):
        with suppress(ValueError, TypeError):
            return f"the user's class {kind.__name__}{inspect.signature(kind)}".removesuffix(" -> None")
    return _type_name(kind)


# ---------------------------------------------------------------- consent


def consent(provider: Provider, model: ModelInfo, ui: UI) -> None:
    """Make sure the person allowed sending data to a provider, and ask them once if they can answer.

    Raises:
        SetupError: They did not. The message says how to allow it.
    """
    name = provider.name
    if model.local or _config.consent(name):
        return
    label = name
    with suppress(PyptrError):
        label = _providers.record(name).label
    if not ui.can_ask:
        raise SetupError(
            f"Sending prompts and session context to {label} has not been allowed yet.",
            hint=f"To allow it, run in a terminal: pyptr setup {name} --ack",
        )
    if not yes(ui, f"Prompts and session context will go to {label}. Allow this from now on?"):
        raise SetupError(f"Nothing was sent to {label}: you did not allow it.")
    with _gate.trusted(), _lane.person():
        _config.set_consent(name)


def yes(ui: UI, question: str) -> bool:
    answers = ui.ask([Question(question, ["yes", "no"])])
    return bool(answers) and answers[0].strip().lower() in ("y", "yes")
