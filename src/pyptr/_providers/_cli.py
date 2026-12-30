"""What the Claude Code and Codex routes share: finding the program, its process, one turn, and what it is told."""

from __future__ import annotations

import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, ClassVar

from .. import __version__, _config
from .._errors import ProviderError, PyptrError, SetupError, warn
from .._gate import trusted
from .._redact import child_env, known_count, redact
from .._tools import proc
from .._types import Delta, Image, Message, ModelInfo, Request, Text, ToolCall, ToolSpec, Usage
from . import ProviderRecord, _http
from .anthropic import b64, schema_text

SERVER = "pyptr"  # the name the CLI knows pyptr's tools under
TURN_SECONDS = 3600.0  # for one turn, without the time pyptr's own tools take
LISTING_SECONDS = 15.0
LISTING_LASTS = 600.0
CUT = 2000  # characters of a tool result in a history told as text
CREDITS_TEXT = "Claude Code now draws on the paid usage credits of your plan."
LIMIT = re.compile(
    r"hit (?:the session|your(?! rate)[^\n]{0,40}?) limit\b|hit your usage limit|out of credits|spend cap|"
    r"paid usage credits|reached a usage limit of your plan",  # the last one is pyptr's own
    re.I,
)
NO_MODEL = re.compile(r"\bmodel\b[^\n]{0,80}\b(?:not (?:supported|found|exist)|may not exist|does not exist)", re.I)
SIGN_IN = re.compile(
    r"not (?:logged|signed) in|run /login|codex login|401 unauthorized|invalid authentication|"
    r"oauth (?:token|session) (?:has )?(?:expired|revoked)",
    re.I,
)
HISTORY_TEXT = "The conversation so far (earlier turns ran on another model or in an earlier CLI process):"

Line = dict[str, Any]
Steps = Generator[Delta | Message, None, Message]


@dataclass(frozen=True)
class Cli:
    """One of the two programs."""

    command: str
    label: str
    install: str
    login: str
    enclosing: re.Pattern[str]  # variables of a CLI pyptr itself may run in
    keep: tuple[str, ...]  # variables the CLI needs although they look like secrets or like the ones above
    billing: re.Pattern[str]  # variables that switch it to paid API use or another account
    notice: str

    def find(self) -> list[str]:
        """The command: from the `cli_path` setting, else on PATH, else where installers put it.

        A program started from the Dock has a short PATH, so the usual folders are searched too.

        Raises:
            SetupError: It is not installed.
        """
        if chosen := _config.get("cli_path").get(self.command):
            first, *rest = [chosen] if isinstance(chosen, str) else chosen
            found = shutil.which(os.path.expanduser(first))
            problem = f"The {self.command} command set in cli_path does not exist: {first}."
        else:
            path, rest = _search_path(), []
            native = proc.WINDOWS and shutil.which(f"{self.command}.exe", path=path)
            found = native or shutil.which(self.command, path=path)
            problem = f"{self.label} is not installed: there is no {self.command} command."
        if not found:
            raise SetupError(problem, hint=self.install)
        if found.lower().endswith((".cmd", ".bat")):  # cmd.exe would read the arguments again
            behind = next(Path(found).parent.glob(f"node_modules/@openai/**/{self.command}.exe"), None)
            if behind is None:
                raise SetupError(f"pyptr does not run {found}, which is a batch file.", hint=self.install)
            found = str(behind)
        return [found, *rest]

    def environment(self) -> dict[str, str]:
        """The variables the CLI gets: no secrets but its own, and none that would bill an API key."""
        env = {
            name: value
            for name, value in child_env(keep=self.keep).items()
            if name in self.keep or not (self.billing.match(name) or self.enclosing.match(name))
        }
        return env | {"PATH": _search_path()}  # a CLI installed by npm looks for `node`


def _search_path() -> str:
    """PATH and the folders installers use."""
    usual = ["~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "~/.npm-global/bin", "~/.claude/local"]
    if proc.WINDOWS:
        usual = ["~/.local/bin", r"%LOCALAPPDATA%\Microsoft\WinGet\Links", r"%APPDATA%\npm"]
    folders = [os.path.expanduser(os.path.expandvars(folder)) for folder in usual]
    return os.pathsep.join([os.environ.get("PATH", os.defpath), *folders])


# ---------------------------------------------------------------- the process


class Child:
    """A process that writes one JSON object per line. Its lines arrive in `inbox`, then None."""

    def __init__(
        self, command: Sequence[str], env: Mapping[str, str], inbox: queue.SimpleQueue[Any] | None = None
    ) -> None:
        self.inbox: queue.SimpleQueue[Any] = inbox or queue.SimpleQueue()
        self.errors = tempfile.TemporaryFile()  # noqa: SIM115
        outbox: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        group: dict[str, Any] = {"creationflags": 0x08000200} if proc.WINDOWS else {"start_new_session": True}
        pipe = subprocess.PIPE
        try:
            process = subprocess.Popen(command, env=env, stdin=pipe, stdout=pipe, stderr=self.errors, **group)
        except BaseException:
            self.errors.close()
            raise
        self.process, self.outbox = process, outbox
        # also runs when Python exits; the CLI has a session of its own and would go on
        self.kill = weakref.finalize(self, _end, process, outbox, self.errors, os.getpid())
        # writing has its own thread, so that a CLI that reads nothing cannot hold up a stop
        for work in ((_read, process.stdout, self.inbox), (_write, process.stdin, outbox)):
            threading.Thread(target=work[0], args=work[1:], name="pyptr-cli", daemon=True).start()

    def send(self, item: Line | str | None) -> None:
        """Send an object as a line, a text as it is, or None to close the input."""
        if isinstance(item, dict):
            item = json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n"
        self.outbox.put(None if item is None else item.encode("utf-8", "replace"))

    def finish(self) -> None:
        """Close the input and give the process time to save its session."""
        self.send(None)
        with suppress(subprocess.TimeoutExpired):
            self.process.wait(5)

    def last_words(self) -> str:
        """The end of what it wrote to standard error."""
        self.errors.seek(max(0, self.errors.seek(0, os.SEEK_END) - 4000))
        return redact(self.errors.read().decode("utf-8", "replace")).strip()[-1000:]


def _read(stdout: IO[bytes], inbox: queue.SimpleQueue[Any]) -> None:
    try:
        with stdout:
            for line in stdout:
                with suppress(ValueError, RecursionError):
                    if isinstance(item := json.loads(line), dict):
                        inbox.put(item)
    finally:
        inbox.put(None)


def _write(stdin: IO[bytes], outbox: queue.SimpleQueue[bytes | None]) -> None:
    with suppress(OSError), stdin:
        while (data := outbox.get()) is not None:
            stdin.write(data)
            stdin.flush()


def _end(
    process: subprocess.Popen[bytes], outbox: queue.SimpleQueue[bytes | None], errors: IO[bytes], owner: int
) -> None:
    if os.getpid() == owner and process.poll() is None:  # a forked copy of this process does not own it
        proc.kill(process)
    outbox.put(None)
    errors.close()


def ask(command: Sequence[str], env: Mapping[str, str], first: Line, heard: Callable[[Line, Child], bool]) -> bool:
    """Start a CLI, send a line and pass on its lines until `heard` returns True. False when it does not come."""
    until = time.monotonic() + LISTING_SECONDS
    child = Child(command, env)
    try:
        child.send(first)
        while (left := until - time.monotonic()) > 0:
            with suppress(queue.Empty):
                line = child.inbox.get(timeout=min(left, 0.1))
                if line is None:
                    return False
                if heard(line, child):
                    return True
        return False
    finally:
        child.kill()


# ---------------------------------------------------------------- what the CLI is told


def transcript(messages: Sequence[Message]) -> str:
    """Messages as text, for a CLI that has not seen them."""
    parts = []
    for message in messages:
        pieces = []
        for block in message.content:
            if isinstance(block, Text):
                pieces.append(block.text)
            elif isinstance(block, Image):
                pieces.append("[image omitted]")
            elif isinstance(block, ToolCall):
                pieces.append(f"[called tool {block.name}]")
        text = "\n".join(piece for piece in pieces if piece.strip())
        if message.role == "tool":
            label = f"Tool result ({message.tool_name})"
            text = text if len(text) <= CUT else text[:CUT] + " [...]"
        elif message.role == "assistant":
            label = "Assistant"
        else:
            label = "User" if message.meta.get("kind", "prompt") in ("prompt", "steer", "follow_up") else "Note"
        if text:
            parts.append(f"{label}: {text}")
    return "\n\n".join(parts)


@dataclass(frozen=True)
class Kept:
    """The conversation a CLI holds: its id, the messages it covers, the totals it had reported, and how many secrets
    were known before its last turn."""

    id: str
    seen: list[int]
    totals: Any
    known: int

    def covers(self, messages: Sequence[Message], provider: str) -> bool:
        """Whether the messages go on from this conversation. After an undo or a compaction they do not, nor when a
        secret became known since: the CLI may hold it, and only the session's messages lose it."""
        n = len(self.seen)
        return (
            self.known == known_count()
            and prints(messages[:n]) == self.seen
            and any(m.role == "assistant" and m.provider == provider for m in messages[n:])
        )


def prints(messages: Sequence[Message]) -> list[int]:
    return [hash((m.role, m.text, tuple(call.id for call in m.tool_calls))) for m in messages]


# ---------------------------------------------------------------- tools


def rpc(message: Line, result: Any) -> Line:
    return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}


def answer(message: Line, tools: Sequence[ToolSpec]) -> Line:
    """The reply to an MCP request other than a tool call."""
    method = message.get("method")
    if method == "initialize":
        version = (message.get("params") or {}).get("protocolVersion") or "2025-06-18"
        about = {"name": SERVER, "version": __version__}
        return rpc(message, {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": about})
    if method == "tools/list":
        listed = [{"name": t.name, "description": t.description, "inputSchema": t.schema} for t in tools]
        return rpc(message, {"tools": listed})
    if method == "ping":
        return rpc(message, {})
    problem = {"code": -32601, "message": f"Method not found: {method}"}
    return {"jsonrpc": "2.0", "id": message.get("id"), "error": problem}


# ---------------------------------------------------------------- one turn


class Lost(ProviderError):
    """The CLI no longer has the conversation it was asked to resume."""


class Turn:
    """One prompt and everything the CLI does until its answer is complete."""

    def __init__(self, cli: Cli, request: Request, before: Kept | None) -> None:
        self.cli, self.request, self.before = cli, request, before
        self.child: Child | None = None
        self.folder: tempfile.TemporaryDirectory[str] | None = None
        self.id: str | None = None  # of the CLI's conversation; known as soon as it has begun
        self.totals: Any = None
        self.usage: Usage | None = None
        self.model = request.model.id
        self.resets = ""  # when a plan limit that was reported ends
        self.said = ""  # an error the CLI reported but may recover from
        self.ended = False  # the CLI has said that the turn is over
        self.stopped = False  # a tool asked for the end of the run
        self.deadline = time.monotonic() + TURN_SECONDS

    # each CLI's own
    def start(self, command: list[str], env: dict[str, str]) -> Child:
        raise NotImplementedError

    def read(self) -> Steps:
        raise NotImplementedError

    def held(self) -> Iterator[Message]:
        """Whole messages that were not passed on when the turn broke off."""
        return iter(())

    def partial(self) -> list[Any]:
        """The blocks of an answer that broke off."""
        raise NotImplementedError

    def interrupt(self, child: Child) -> None:
        """Ask the CLI to stop, before it is killed."""

    def run(self) -> Iterator[Delta | Message]:
        try:
            with trusted():
                command = self.cli.find()
                self.tell(self.cli.notice)
                if removed := [name for name in os.environ if self.cli.billing.match(name)]:
                    self.tell(
                        f"Removed {', '.join(removed)} from the environment {self.cli.label} runs in, not from "
                        "Python's: these variables switch it to API billing or to another account."
                    )
                self.folder = tempfile.TemporaryDirectory(prefix="pyptr-cli-")
                try:
                    self.child = self.start(command, self.cli.environment())
                except OSError as error:
                    raise SetupError(f"{self.cli.label} cannot be started: {error}", hint=self.cli.install) from None
            yield (yield from self.read())  # now: a CLI may take seconds to end
            if self.ended:
                self.child.finish()
        finally:
            with trusted():
                self.close()

    def close(self) -> None:
        try:
            if self.child and not self.ended and self.child.process.poll() is None:
                self.interrupt(self.child)
        finally:
            if self.child:
                self.child.kill()
            if self.folder:
                self.folder.cleanup()

    def events(self) -> Iterator[Any]:
        """What arrives, until the run is cancelled, the time is over or the process ends."""
        assert self.child
        while True:
            try:
                item = self.child.inbox.get(timeout=0.1)
            except queue.Empty:
                item = ()
            if self.request.cancel.is_set():
                raise ProviderError("The request was cancelled.")
            if time.monotonic() > self.deadline:
                raise ProviderError(
                    f"The turn of {self.cli.label} is out of budget: it ran past the limit of {TURN_SECONDS:.0f} s."
                )
            if item is None:
                raise self._died(self.child)
            if item:
                yield item

    def _died(self, child: Child) -> PyptrError:
        with suppress(subprocess.TimeoutExpired):
            child.process.wait(1)
        words = self.said or child.last_words()
        if self.before and self.id is None:
            return Lost(words)
        ending = f"it ended before its answer was complete (exit code {child.process.returncode})."
        return self.problem(f"{ending} {words}".strip(), hint=f"If this happens again, update {self.cli.label}.")

    def problem(self, text: str, *, status: Any = None, hint: str | None = None) -> PyptrError:
        """The error for what the CLI reported."""
        text = redact(text)
        if self.resets or LIMIT.search(text):
            again = f" It resets at {self.resets}." if self.resets else ""
            return ProviderError(f"{self.cli.label} reached a usage limit of your plan: {text}{again}")
        if status == 401 or SIGN_IN.search(text):
            return SetupError(
                f"{self.cli.label} is not signed in: {text}", hint=f"Run this in a terminal: {self.cli.login}"
            )
        if status == 404 or NO_MODEL.search(text):  # what a CLI says names its own options
            model = self.request.model
            text = f"it does not offer the model {model.id} to you."
            hint = f'pyptr.models("{model.provider}") lists those it offers.'
        return ProviderError(f"{self.cli.label} reported an error: {text}", hint=hint)

    def foreign(self, what: str) -> ProviderError:
        return ProviderError(
            f"{self.cli.label} {what} by itself, outside pyptr's permissions, undo and recording, "
            "so pyptr stopped the turn."
        )

    def tool(self, call: ToolCall) -> tuple[Message, Line]:
        """Run a tool call of the model through the session. Returns its message and the MCP result."""
        begun = time.monotonic()
        result = self.request.options["call_tool"](call)
        self.deadline += time.monotonic() - begun
        self.stopped = self.stopped or result.terminate
        ran = Message("tool", list(result.content), tool_call_id=call.id, tool_name=call.name, is_error=result.is_error)
        content = [
            {"type": "image", "data": b64(block.data), "mimeType": block.media_type}
            if isinstance(block, Image)
            else {"type": "text", "text": block.text}
            for block in result.content
            if isinstance(block, Image) or block.text.strip()  # the model's API refuses blank text
        ]
        return ran, {"content": content or [{"type": "text", "text": "(no output)"}], "isError": result.is_error}

    def message(self, content: list[Any], stop: str) -> Message:
        model = self.request.model
        return Message("assistant", content, model.provider, model.id, stop_reason=stop, usage=self.usage)

    def prompt(self) -> list[str | Image]:
        """What the CLI is told: the part of the conversation it has not seen, then the new input."""
        messages, name = self.request.messages, self.request.model.provider
        answers = [i for i, m in enumerate(messages) if m.role == "assistant"]
        new = answers[-1] + 1 if answers else 0
        # After a stop the results are of the past: next to a prompt, the model takes it for more of their text.
        if messages and messages[-1].role != "tool":
            new = max((i + 1 for i in range(new, len(messages)) if messages[i].role == "tool"), default=new)
        seen = max(i for i in answers if messages[i].provider == name) + 1 if self.before else 0
        parts: list[str | Image] = []
        if history := transcript(messages[seen:new]):
            parts.append(f"<conversation_history>\n{HISTORY_TEXT}\n\n{history}\n</conversation_history>")
        for message in messages[new:]:
            if message.role == "tool":
                parts.append(transcript([message]))
            else:
                parts += [b if isinstance(b, Image) else b.text for b in message.content if isinstance(b, Text | Image)]
        parts = [part for part in parts if isinstance(part, Image) or part.strip()]
        if self.request.schema is not None:
            parts.append(schema_text(self.request.schema))
        return parts or ["(no new input)"]

    def effort(self) -> str | None:
        """The effort to ask for. Neither CLI can be told not to think, so `off` is its lowest."""
        level = self.request.thinking
        return "low" if level in ("off", "minimal") else level

    def tell(self, text: str) -> None:
        """Tell the person something, once per process."""
        if text not in _told:
            _told.add(text)
            (self.request.options.get("notice") or warn)(text)


_told: set[str] = set()
_kept: dict[tuple[str, str], Kept] = {}  # by provider and session
_listings: dict[tuple[str, ...], tuple[float, list[ModelInfo]]] = {}


class Route:
    """A provider that runs the person's own CLI. The CLI runs the model; pyptr runs the tools."""

    runs_tools = True
    cli: ClassVar[Cli]
    turn: ClassVar[type[Turn]]

    def __init__(self, record: ProviderRecord) -> None:
        self.name, self.record = record.name, record

    def stream(self, request: Request) -> Iterator[Delta | Message]:
        """One turn. After whole messages for each step with tool calls comes the final one.

        Raises:
            SetupError: The CLI is not installed, not signed in, or would bill an API key.
        """
        key = self.name, request.session_id
        before = _kept.pop(key, None)  # a turn that breaks off leaves the CLI's memory unlike the session's
        if before and not before.covers(request.messages, self.name):
            before = None
        known = known_count()
        while True:
            turn = self.turn(self.cli, request, before)
            try:
                yield from turn.run()
                if request.session_id and turn.ended and turn.id:
                    _kept[key] = Kept(turn.id, prints(request.messages), turn.totals, known)
            except Lost:
                before = None
                continue
            except ProviderError as error:
                problem = error
            except PyptrError:
                raise
            except Exception as error:  # the CLI decides what is in a line
                problem = ProviderError(redact(f"The output of {self.cli.label} is not usable: {error!r}")[:500])
            else:
                return
            yield from turn.held()
            yield _http.failed(request, problem, turn.partial(), usage=turn.usage)
            return

    def models(self) -> list[ModelInfo]:
        """The models the CLI lists, its default first. No model is called.

        Raises:
            SetupError: The CLI is not installed.
            ProviderError: It gives no list.
        """
        command = self.cli.find()
        known = _listings.get(tuple(command))
        if known is None or time.monotonic() - known[0] > LISTING_LASTS:
            try:
                with trusted():
                    rows, default = self.listing(command)
            except (OSError, LookupError, TypeError, AttributeError):
                rows, default = [], None
            if not rows:  # its output is not shown: it names the account
                raise ProviderError(f"{self.cli.label} did not list its models.")
            name = f"Default ({default})" if default else "Default"
            first = ModelInfo(self.name, "default", name, images=True, thinking=True)
            known = _listings[tuple(command)] = time.monotonic(), [first, *rows]
        return list(known[1])

    def listing(self, command: list[str]) -> tuple[list[ModelInfo], str | None]:
        """The CLI's models and the id of its default."""
        raise NotImplementedError


def count(value: Any) -> int | None:
    """A token count a CLI reported, or None."""
    return value if type(value) is int and value >= 0 else None


def new_id() -> str:
    return f"call_{secrets.token_hex(12)}"
