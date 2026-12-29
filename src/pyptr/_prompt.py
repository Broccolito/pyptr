"""What the model is told: the system prompt, the context blocks before a prompt, and the request itself."""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import itertools
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from . import _config, _gate, _registry, _text, _workspace
from ._describe import describe, shape_of, size_text
from ._describe import nbytes as _nbytes
from ._errors import PyptrError
from ._redact import redact
from ._types import Image, Message, ModelInfo, Request, Text, Thinking, ToolSpec

if TYPE_CHECKING:
    from ._loop import Run
    from ._session import Session

FILE_BYTES = 65_536  # of one instruction file, with what it includes
INSTRUCTION_TOKENS = 16_000
MANY_TOKENS = 6_000  # of instructions: the person is told
INCLUDE_DEPTH = 5
CHANGES_TOKENS = 300
ATTACHED_TOKENS = 1200
ATTACHED_MOST = 20

DECIDE_TEXT = (
    '  peter(question, xs, model="{}") asks a decision model for one typed answer per element of xs: yes or no, or '
    "with choices=[...] a label, or with levels=[...] a score; each has .prob"
)
APP_TEXT = (
    "  peter.app(id, app) serves a Shiny or ASGI app on live objects and returns a screenshot and its errors; the file "
    "of an app is {}/<id>/app.py"
)
HISTORY_TEXT = "History: {} (earlier sessions beside it)"
RESUMED_TEXT = "This session was resumed, forked or rewound: objects mentioned above may be gone or different now."
REMAKE_TEXT = "The code in the History file shows how they were made."
UNTRUSTED_TEXT = "The project's instructions ({}) were not sent: the project is not trusted. pyptr.trust() allows them."
MANY_TEXT = "The project's instructions are about {} tokens, which every request carries."
NO_RESULT_TEXT = "No result was recorded. The call may not have run, or only in part."
NO_IMAGE_TEXT = "(image omitted: this model does not accept images)"


# ---------------------------------------------------------------- system prompt


def system_prompt(session: Session) -> str:
    """The system prompt of a session: built once, then the same bytes for every request.

    It is kept in `session.state["prompt"]["system"]`. A resumed session puts the text of its header there.
    """
    state = memory(session)
    if "system" not in state:
        with _gate.trusted():
            parts = [_core(), *_registered(session, "system")]
        if added := session.settings.get("system"):
            parts.append(str(added))
        state["system"] = redact("\n\n".join(parts))
    return state["system"]


def _core() -> str:
    """The shipped text, with a line for each helper that works here."""
    from ._providers import resolve

    more = []
    with contextlib.suppress(PyptrError):  # no decision model is set up
        _, model, _ = resolve(kind="decision")
        more.append(DECIDE_TEXT.format(_config.get("system1") or model.ref))
    if importlib.util.find_spec("shiny"):
        from ._app import artifacts_dir

        more.append(APP_TEXT.format(artifacts_dir()))
    lines = [line for line in _shipped().split("\n") if line != "{more}" or more]
    return "\n".join(lines).replace("{more}", "\n".join(more)).replace("{modes}", _gate.MODES_TEXT)


@functools.cache
def _shipped() -> str:
    return (Path(__file__).parent / "data/prompts/system.md").read_text("utf-8").strip()


# ---------------------------------------------------------------- blocks


def first_blocks(run: Run) -> list[Text]:
    """What the first message starts with, and the message that replaces the conversation after a compaction.

    The project's instructions come first, in one block of their own, so that a provider can cache them.
    """
    session = run.session
    with _gate.trusted():
        blocks = [
            _instructions(session),
            _workspace.environment_block(*_history(session)),
            _catalog(session, "skills", "_skills", session),
            _catalog(session, "agents", "_team", session),
            _catalog(session, "mcp", "_mcp", _config.get("mcp.budget")),
            _names(session, focus=session.state.get("attached", ())),
            _mode(run),
            *_registered(session, "first"),
        ]
    _settle(session)
    return as_blocks(blocks)


def turn_blocks(run: Run) -> list[Text]:
    """What every prompt starts with, the first one after `first_blocks`: only what the model does not know yet.

    `session.state["attached"]` holds the objects passed to the call by name; it is emptied here.
    """
    session, state = run.session, memory(run.session)
    blocks: list[str | None] = []
    known = {_kind(text): text for message in visible(session.messages) for text in _sent(message)}  # the last of each
    with _gate.trusted():
        if "seen" not in state or len(session.messages) < state["at"]:
            history = _history(session)
            note = f"{RESUMED_TEXT} {REMAKE_TEXT}" if history else RESUMED_TEXT
            blocks += [_workspace.environment_block(*history, note), _names(session)]
        else:
            blocks.append(_changes(session, state))
        repeated = _registered(session, "turn")
        if session.messages:  # else first_blocks gave the mode
            repeated.insert(0, _mode(run))
        blocks += [block for block in repeated if redact(block) != known.get(_kind(block))]
        blocks.append(_attached(session, session.state.pop("attached", {})))
    _settle(session)
    return as_blocks(blocks)


def memory(session: Session) -> dict[str, Any]:
    """What this module keeps for a session."""
    return session.state.setdefault("prompt", {})


def _settle(session: Session) -> None:
    """Take the namespace as known. Repeated when a run ends, so the agent's own changes are not reported to it."""
    state = memory(session)
    state["seen"], state["mark"] = _workspace.snapshot(session.ns), _workspace.mark()
    state["at"] = len(session.messages)
    if not state.get("listening"):
        state["listening"] = True
        session.on("run_end", lambda event: _settle(session))


def as_blocks(blocks: Iterable[str | None]) -> list[Text]:
    return [Text(redact(block)) for block in blocks if block]


def _sent(message: Message) -> list[str]:
    return [block.text for block in message.content if isinstance(block, Text)] if message.role == "user" else []


def _kind(text: str) -> str | None:
    """The tag that a block starts with."""
    found = re.match(r"<([\w-]+)", text)
    return found and found[1]


def tag(kind: str, text: str | None, /, **attributes: object) -> str | None:
    if not text or not text.strip():
        return None
    given = "".join(f' {key}="{str(value).replace(chr(34), "&quot;")}"' for key, value in attributes.items())
    end = f"</{kind}>"  # text that holds it could go on as a block of its own
    return f"<{kind}{given}>\n{text.strip().replace(end, '<' + chr(92) + end[1:])}\n{end}"


def _registered(session: Session, when: str) -> list[str]:
    """The blocks that plugins and the person added."""
    made = [_made(session, re.sub(r"[^\w-]+", "_", name), fn, session) for name, fn in _registry.prompt_blocks(when)]
    return [block for block in made if block]


def _catalog(session: Session, kind: str, module: str, argument: Any) -> str | None:
    """The catalog of a module that may not be there."""
    from ._session import optional

    catalog = optional(module, "catalog")
    return catalog and _made(session, kind, catalog, argument)


def _made(session: Session, kind: str, fn: Callable[[Any], str | None], argument: Any) -> str | None:
    """A block that other code writes. One that fails is left out, and the person is told."""
    try:
        return tag(kind, fn(argument))
    except Exception as error:
        notice(session, f'The prompt block "{kind}" was left out: {type(error).__name__}: {error}', level="warn")
        return None


def notice(session: Session, text: str, level: str = "info") -> None:
    session.emit("notice", text=redact(text), level=level)


def _mode(run: Run) -> str:
    return _gate.mode_text(run.guard.mode, can_ask=run.ui.can_ask)


def _history(session: Session) -> list[str]:
    path = recording(session)
    return [HISTORY_TEXT.format(path)] if path else []


def recording(session: Session) -> Path | None:
    """The file of this session that the agent can search, as a full path."""
    path = session.notebook or session.file
    return path and Path(path).absolute()


# ---------------------------------------------------------------- the namespace


def _detail(session: Session) -> str:
    """How much is said about objects: summary, names or none."""
    return session.settings.get("context") or _config.get("context")


def _names(session: Session, focus: Iterable[str] = ()) -> str | None:
    detail = _detail(session)
    if detail == "none":
        return None
    if detail == "summary":
        return _workspace.workspace_block(session.ns, focus=focus)
    names = _workspace.snapshot(session.ns).rows
    lines = list(within(names, 600))
    more = f", (+ {len(names) - len(lines)} more)" if len(lines) < len(names) else ""
    return tag("workspace", ", ".join(lines) + more or "(no objects)", objects=len(names))


def _changes(session: Session, state: Mapping[str, Any]) -> str | None:
    """What the person did to the namespace since the last run, and the statements they ran."""
    detail = _detail(session)
    if detail == "none":
        return None
    changes = _workspace.diff(state["seen"], _workspace.snapshot(session.ns))
    full = detail == "summary"
    lines = [f"+ {_row(session.ns, name) if full else name}" for name in changes.added]
    lines += [f"~ {_row(session.ns, name) if full else name}" for name in changes.modified]
    lines += [f"- {name}" for name in changes.removed]
    lines += [f"user ran: {line}" for line in _workspace.user_ran(state["mark"])] if full else []
    shown = list(within(lines, CHANGES_TOKENS))
    if len(shown) < len(lines):
        shown.append(f"(+ {len(lines) - len(shown)} more changes)")
    return tag("workspace_changes", "\n".join(shown))


def _row(ns: Mapping[str, Any], name: str) -> str:
    x = ns.get(name)  # a thread may have removed it
    try:
        about = shape_of(x), "" if callable(x) else size_text(_nbytes(x))
    except Exception:  # the object's own code
        about = "", ""
    return "  ".join(filter(None, (name, type(x).__name__, *about)))


def within(lines: Iterable[str], budget: float) -> Iterator[str]:
    """The first lines that fit in a token budget."""
    for line in lines:
        budget -= _text.tokens(line) + 1
        if budget < 0:
            return
        yield line


def _attached(session: Session, objects: Mapping[str, Any]) -> str | None:
    """The objects passed to the call, described."""
    detail = _detail(session)
    if not objects or detail == "none":
        return None
    shown = dict(itertools.islice(objects.items(), ATTACHED_MOST))
    each = min(150, ATTACHED_TOKENS // len(shown))
    lines = [f"{name}: {describe(x, budget=each)}" if detail == "summary" else name for name, x in shown.items()]
    if len(objects) > len(shown):
        lines.append(f"(+ {len(objects) - len(shown)} more: {', '.join(within(list(objects)[len(shown) :], 100))})")
    return tag("attached", "\n".join(lines), name=", ".join(shown))


# ---------------------------------------------------------------- instruction files


def _instructions(session: Session) -> str | None:
    """The person's instruction file and, in a trusted project, the project's: from the root to the working directory."""
    root = _config.project_root()
    files = [(path, None, str(path)) for path in _first_of(_config.home())]
    project: list[tuple[Path, Path | None, str]] = []
    if root is not None:
        root = Path(os.path.realpath(root))
        for path in _project_files(root):
            if _allowed(os.path.realpath(path), root):
                project.append((path, root, path.relative_to(root).as_posix()))
        if project and not _config.trusted(root):
            if _config.trust_state(root)[0] is None and not session.messages:
                notice(session, UNTRUSTED_TEXT.format(", ".join(label for *_, label in project)))
            project = []
    seen: set[str] = set()
    texts = [(label, _read(path, inside, seen)) for path, inside, label in [*files, *project]]
    blocks: list[str] = []
    left = INSTRUCTION_TOKENS
    for label, text in reversed(texts):  # the last file counts most, so it is cut last
        text, cut = _start(text, left)
        left -= _text.tokens(text)
        if block := tag("project_instructions", text + ("\n[... the rest is left out]" if cut else ""), path=label):
            blocks.insert(0, block)
    if (used := INSTRUCTION_TOKENS - left) > MANY_TOKENS and not session.messages:
        notice(session, MANY_TEXT.format(f"{used:,}"))
    return "\n\n".join(blocks) or None


def _first_of(folder: Path) -> list[Path]:
    """The instruction file of a folder: AGENTS.md, else CLAUDE.md."""
    return [path for name in ("AGENTS.md", "CLAUDE.md") if os.path.isfile(path := folder / name)][:1]


def _project_files(root: Path) -> list[Path]:
    folders = [root]
    with contextlib.suppress(OSError, ValueError):  # the working directory is gone, or outside
        for part in Path(os.path.realpath(".")).relative_to(root).parts:
            folders.append(folders[-1] / part)
    own = root / ".pyptr" / "PETER.md"
    return [*(path for folder in folders for path in _first_of(folder)), *([own] if os.path.isfile(own) else [])]


def _read(path: Path, inside: Path | None, seen: set[str], depth: int = 0) -> str:
    """An instruction file. A line `@file` is replaced by that file, each file once.

    Args:
        path: The file.
        inside: The folder that included files must be in, or None for the person's own file.
        seen: The files read so far, by real path.
        depth: How many files include this one.
    """
    real = os.path.realpath(path)
    if real in seen:
        return ""
    seen.add(real)
    try:
        with open(path, "rb") as file:
            raw = file.read(FILE_BYTES + 1)
    except OSError:
        return ""
    text = raw[:FILE_BYTES].decode("utf-8-sig", "ignore").replace("\r\n", "\n")
    head, end, rest = text.rpartition("-->")  # a comment that never ends would make the search slow
    text = re.sub(r"<!--.*?-->", "", head + end, flags=re.DOTALL) + rest

    def include(match: re.Match[str]) -> str:
        target = path.parent / os.path.expanduser(match[1])
        found = os.path.realpath(target)
        if depth == INCLUDE_DEPTH or not _allowed(found, inside) or not os.path.isfile(found):
            return match[0]
        return _read(target, inside, seen, depth + 1)

    text = re.sub(r"^@([^\s\0]+)[ \t]*$", include, text, flags=re.MULTILINE)
    if len(raw) > FILE_BYTES or len(text.encode()) > FILE_BYTES:
        text = text.encode()[:FILE_BYTES].decode("utf-8", "ignore")
        text = (
            text[: text.rfind("\n") if "\n" in text else None]
            + "\n[... the rest of the file is left out: it is over 64 KiB]"
        )
    return text


def _allowed(real: str, inside: Path | None) -> bool:
    """Whether a file may be sent: not one that holds keys, and for a project only a file of the project."""
    if inside is not None:
        if not Path(real).is_relative_to(inside):
            return False
        real = os.path.relpath(real, inside)
    return not _gate.secret_file(real)


def _start(text: str, budget: int) -> tuple[str, bool]:
    """The lines from the start that fit, and whether any are left out."""
    if _text.tokens(text) <= budget:
        return text, False
    return "\n".join(within(text.split("\n"), budget)), True


# ---------------------------------------------------------------- the request


def request(run: Run) -> Request:
    """The request for the provider: the system prompt, the tools, and the conversation as the model sees it."""
    session = run.session
    return Request(
        model=run.model,
        system=system_prompt(session),
        messages=sendable(session.messages, positions(session.messages), run, run.model),
        tools=specs(run, run.model),
        thinking=run.thinking,
        cancel=run.cancel,
        session_id=session.id,
    )


def specs(run: Run, model: ModelInfo) -> list[ToolSpec]:
    return [tool.spec for tool in run.tools.values()] if model.tools else []


def positions(messages: Sequence[Message]) -> list[int]:
    """Where the messages are that the model sees: all, or the last summary, what it kept and what came after."""
    summaries = [i for i, message in enumerate(messages) if message.meta.get("kind") == "summary"]
    if not summaries:
        return list(range(len(messages)))
    kept = range(messages[summaries[-1]].meta["first_kept"], len(messages))
    return [summaries[-1], *(i for i in kept if i not in summaries)]


def visible(messages: Sequence[Message]) -> list[Message]:
    return [messages[i] for i in positions(messages)]


def sendable(messages: Sequence[Message], at: Sequence[int], run: Run, model: ModelInfo) -> list[Message]:
    """The messages at these positions in the form every provider accepts. The session's own are not changed.

    Replies that failed are left out. A tool call without a result gets one. Images are dropped for a model that
    takes none, and reasoning where the service would refuse it.
    """
    sealed = _sealed(run, model, at)
    out: list[Message] = []
    waiting: dict[str, str] = {}  # calls without a result: id and tool

    def close() -> None:
        for id, name in waiting.items():
            out.append(Message("tool", [Text(NO_RESULT_TEXT)], tool_call_id=id, tool_name=name, is_error=True))
        waiting.clear()

    for i in at:
        message = messages[i]
        if message.role == "tool":
            if waiting.pop(message.tool_call_id or "", None) is None:
                continue  # its call was left out
        else:
            close()
        if message.role == "assistant":
            if message.stop_reason in ("error", "aborted"):
                continue
            waiting.update((call.id, call.name) for call in message.tool_calls)
        content = message.content
        if i < sealed:
            content = [block for block in content if not isinstance(block, Thinking)]
        if not model.images:
            content = [Text(NO_IMAGE_TEXT) if isinstance(block, Image) else block for block in content]
        if content or message.role == "tool":
            out.append(message if content == message.content else replace(message, content=content))
    close()
    return out


def _sealed(run: Run, model: ModelInfo, at: Sequence[int]) -> int:
    """The position up to which reasoning is left out.

    Anthropic's models refuse their own reasoning when the tools or the messages before it are not the same as when
    they wrote it. Another model than the run's gets none.
    """
    messages, state, tools = run.session.messages, memory(run.session), specs(run, run.model)
    if state.get("tools") != tools:
        state["tools"], state["sealed"] = tools, len(messages)
    state["sealed"] = min(state["sealed"], len(messages))  # a rewind took messages away
    if model is not run.model:
        return len(messages)
    if getattr(getattr(run.provider, "record", None), "api", None) not in ("anthropic", "bedrock"):
        return 0
    summary = at[0] if at and messages[at[0]].meta.get("kind") == "summary" else 0
    return max(summary, state["sealed"])


# ---------------------------------------------------------------- preview


def preview(prompt: str | None = None, *data: Any, **options: Any) -> str:
    """The full text that a new `peter()` call would send. No model is called and nothing is recorded.

    Args:
        prompt: The prompt, if any.
        *data: Context objects, as in `peter()`.
        **options: Options of `peter()`, and context objects by name.

    Returns:
        The system prompt, the tools and the first message, each with its size in tokens (an estimate).

    Examples:
        >>> print(pyptr.prompt("Fit a model", df))
    """
    import inspect
    import json

    from . import _tools
    from ._gateway import Peter

    ns = options.pop("ns", None)
    if ns is None:
        ns = _workspace.of_frame(_workspace.caller_frame())
    known = inspect.signature(Peter.__call__).parameters
    named = {name: options.pop(name) for name in list(options) if name not in known}
    names = _workspace.snapshot(ns).rows
    given = {next((n for n in names if ns[n] is x), f"data{i if i > 1 else ''}"): x for i, x in enumerate(data, 1)}
    try:
        from ._providers import resolve

        provider, model, _ = resolve(options.get("model"))
    except PyptrError:  # not set up yet
        provider, model = None, ModelInfo("unknown", "unknown")
    notices: list[str] = []
    session: Any = SimpleNamespace(
        id="",
        ns=ns,
        messages=[],
        settings=options,
        state={"attached": given | named},
        parent=None,
        file=None,
        notebook=None,
        on=lambda *args, **kwargs: None,
        emit=lambda type, **event: notices.append(event.get("text", "")),
    )
    with _config.override(mode=options.get("mode")):  # checks the name
        mode = _config.get("mode")
    run: Any = SimpleNamespace(
        session=session,
        ui=SimpleNamespace(can_ask=_config.can_ask()),
        guard=SimpleNamespace(mode=mode),
        provider=provider,
        model=model,
    )
    tools = "\n\n".join(
        f"{tool.name}: {tool.description}\n{json.dumps(tool.schema, ensure_ascii=False)}"
        for tool in _tools.for_run(run).values()
    )
    system = system_prompt(session)
    blocks = [block.text for block in [*first_blocks(run), *turn_blocks(run)]]
    message = "\n\n".join([*blocks, *([redact(prompt)] if prompt else [])])
    parts = [("System", system), ("Tools", tools), ("First message", message)]
    if notices:
        parts.append(("Notices to you, not sent", "\n".join(notices)))
    return "\n\n".join(f"# {title} ({_text.tokens(text):,} tokens)\n\n{text}" for title, text in parts)
