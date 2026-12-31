"""The tools the model sees, and the one path every call takes: arguments, hooks, gate, undo, run, record."""

from __future__ import annotations

import functools
import itertools
import json
import os
import re
import reprlib
import shlex
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import _config, _gate, _lane, _redact, _registry, _text
from .._errors import Cancelled, ConfigError, Denied, PermissionDenied
from .._types import EvalResult, Image, Question, Text, Tool, ToolCall, ToolResult
from . import files, output

if TYPE_CHECKING:
    from .._loop import Run
    from .._session import Session

_ROOM = 500  # tokens for the notes on top of a result that was already cut
_DIFF_TOKENS = 4000  # of a diff that is recorded
_START = 10_000  # characters of an argument, which can be large, that are looked at to show it in a line

BLOCKED_TEXT = "Tool execution was blocked: {}"
ABORTED_TEXT = "Tool call not executed: the run was aborted."
NOT_RUN_TEXT = "Interrupted before the tool ran; the call was not executed."
WAITING_TEXT = "[waiting for the code of session {}]\n"
INTERRUPTED_TEXT = "Interrupted after {:.1f} s; side effects may have occurred."
DISMISSED_TEXT = (
    "The user dismissed the questions without answering. Do not guess silently: either stop and summarize what you "
    "need, or proceed with clearly stated assumptions."
)
NOBODY_TEXT = "No one can answer questions in this run. State your assumptions and go on, or report what you need."

_numbers = itertools.count(1)
_working: list[Session] = []  # whose calls run now, outermost first


class _Refused(Exception):
    """The call does not run; the message is for the model."""


# ---------------------------------------------------------------- the tools


def _described(name: str, fn: Callable[..., Any], *, readonly: bool = False) -> Tool:
    """A tool whose file in `data/prompts` holds the description, then the schema as a JSON block."""
    file = Path(__file__).parents[1] / "data" / "prompts" / f"tool-{name}.md"
    text, _, schema = file.read_text(encoding="utf-8").partition("```json\n")
    return Tool(name, text.strip(), json.loads(schema.partition("```")[0]), fn, readonly=readonly)


@functools.cache
def _builtin() -> tuple[Tool, ...]:
    from . import python

    return (
        _described("python", python.run),
        Tool("read", files.READ_TEXT, files.READ_SCHEMA, lambda run, **args: read_file(**args), readonly=True),
        Tool("edit", files.EDIT_TEXT, files.EDIT_SCHEMA, functools.partial(_file_tool, "edit", files.edit)),
        Tool("write", files.WRITE_TEXT, files.WRITE_SCHEMA, functools.partial(_file_tool, "write", files.write)),
        _described("ask", _ask, readonly=True),
    )


def for_run(run: Run) -> dict[str, Tool]:
    """The tools the model gets in a run, by name: the built-in ones, the registered ones, then those of MCP servers.

    The session's `tools` setting selects: names and `Tool` records keep only these. `+name` adds one to the usual
    tools, also one that is registered for code only, and `-name` leaves one out.

    Raises:
        ConfigError: The setting names a tool that does not exist.
    """
    from .. import _mcp

    with _gate.trusted():
        tools = {tool.name: tool for tool in _builtin() if tool.name != "ask" or run.ui.can_ask}
        tools |= {name: tool for name, tool in _registry.tools().items() if tool.model_facing}
        tools |= {tool.name: tool for tool in _mcp.direct_tools()}
    wanted = run.session.settings.get("tools")
    return tools if wanted is None else _chosen(tools, [wanted] if isinstance(wanted, str | Tool) else wanted)


def _chosen(tools: dict[str, Tool], wanted: Iterable[Any]) -> dict[str, Tool]:
    wanted = list(wanted)
    added = {tool.name: tool for tool in wanted if isinstance(tool, Tool)}
    known = tools | {name: tool for name, tool in _registry.tools().items() if name not in tools} | added
    names = [getattr(x, "__name__", str(x)) for x in wanted if not isinstance(x, Tool)]  # or a registered function
    signed: dict[str, set[str]] = {"": set(), "+": set(), "-": set()}
    for name in names:
        sign = name[0] if name.startswith(("+", "-")) else ""
        name = name[len(sign) :]
        if name not in known and name != "ask":  # there is no `ask` while nobody can answer
            near = _text.closest(name, known)
            hint = f'Did you mean "{near}"?' if near else f"Tools: {', '.join(known)}."
            raise ConfigError(f'There is no tool "{name}".', hint=hint)
        signed[sign].add(name)
    kept = (signed[""] or (tools.keys() if names else set())) - signed["-"] | signed["+"]
    return {name: tool for name, tool in known.items() if name in kept or name in added}


def read_file(path: str, *, offset: int | None = None, limit: int | None = None) -> ToolResult:
    """`files.read`, which also finds the files of skills: `skill:<name>/<path>`."""
    if not str(path).startswith("skill:"):
        return files.read(path, offset=offset, limit=limit)
    from .._session import attempt

    found = attempt("_skills", "resolve", path)
    if found is None:
        return ToolResult.of(f"There is no file {path}.", is_error=True)
    return files.read(found, offset=offset, limit=limit)


def saved(run: Run | None, op: str, path: str, change: Callable[[], ToolResult]) -> ToolResult:
    """Change a file. In a run its old content is kept for undo, and the change is recorded."""
    if run is None:
        return change()
    session, real = run.session, os.path.realpath(files.resolve(path))
    if run.guard.on_write:
        run.guard.on_write(Path(real), going=True)  # it is replaced as a whole
    result = change()
    if not result.is_error:
        if _gate.secret_file(real) and result.details.pop("diff", ""):  # it shows lines that nobody may have read
            result.content = [Text(result.text.partition("\n")[0])]
        diff = _text.middle(result.details.get("diff", ""), _DIFF_TOKENS)[0]
        place = {"turn": session.turns, "call": run.call_id}
        session.append({"type": "file", **place, "op": op, "path": result.details["path"], "diff": diff})
    return result


def _file_tool(op: str, fn: Callable[..., ToolResult], run: Run, path: str, **args: Any) -> ToolResult:
    session = run.session
    session.checkpoints.before(session.ns, None, label=f"{op} {path}", turn=session.turns)
    try:
        result = saved(run, op, path, lambda: fn(path, **args))
    finally:
        notes = session.checkpoints.after(session.ns)
    result.content += [Text(note) for note in notes]
    return result


def _ask(run: Run, questions: list[dict[str, Any]]) -> ToolResult:
    if not run.ui.can_ask:
        return ToolResult.of(NOBODY_TEXT, is_error=True)
    asked = [Question(q["question"], q.get("options", []), q.get("multi", False)) for q in questions]
    answers = run.ui.ask(asked)
    if not any(answers):
        return ToolResult.of(DISMISSED_TEXT)
    pairs = itertools.zip_longest(asked, answers[: len(asked)])
    lines = [f"- {q.question}\n  {answer or '(no answer)'}" for q, answer in pairs]
    return ToolResult.of("\n".join(["The user answered:", *lines]))


# ---------------------------------------------------------------- arguments

_KINDS: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "number": (int, float),
    "integer": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
    "null": (type(None),),
}


def _is(x: Any, kind: Any) -> bool:
    if isinstance(x, bool) and kind != "boolean":
        return False
    whole = kind != "integer" or not isinstance(x, float) or x.is_integer()
    return whole and isinstance(x, _KINDS.get(kind, (object,)))


def _mended(x: Any, kind: str) -> Any:
    """What a model meant when it sent JSON as a string, or one item in place of a list."""
    if isinstance(x, str) and kind != "string":
        with suppress(ValueError, RecursionError):
            x = json.loads(x.lower() if kind == "boolean" else x)
    return [x] if kind == "array" and not isinstance(x, list | None) else x


def fit(x: Any, schema: Any, where: str) -> Any:
    """The value as its JSON Schema wants it. ValueError says what is wrong with which argument."""
    if not isinstance(schema, dict):  # `true` is a schema too
        return x
    if options := schema.get("anyOf") or schema.get("oneOf"):
        problems = []
        for option in sorted(options, key=lambda option: not (isinstance(option, dict) and _is(x, option.get("type")))):
            try:
                return fit(x, option, where)
            except ValueError as error:
                problems.append(str(error))
        raise ValueError(" or ".join(dict.fromkeys(problems)))
    kinds = schema.get("type") or []
    kinds = [kinds] if isinstance(kinds, str) else kinds
    if kinds and not any(_is(x, kind) for kind in kinds):
        given, x = x, _mended(x, kinds[0])
        if not any(_is(x, kind) for kind in kinds):
            what = where or "the value"
            raise ValueError(f"{what} must be of type {' or '.join(kinds)}, not {_short(given)}")
    if "integer" in kinds and isinstance(x, float) and "number" not in kinds:
        x = int(x)
    if "enum" in schema and x not in schema["enum"]:
        raise ValueError(f"{where} must be one of {json.dumps(schema['enum'])}, not {_short(x)}")
    if isinstance(x, list):
        least, most = schema.get("minItems", 0), schema.get("maxItems", len(x))
        if not least <= len(x) <= most:
            limit = f"at least {least}" if len(x) < least else f"at most {most}"
            raise ValueError(f"{where} must have {limit} item(s), not {len(x)}")
        return [fit(item, schema.get("items"), f"{where}[{i}]") for i, item in enumerate(x)]
    if isinstance(x, dict) and isinstance(properties := schema.get("properties"), dict):
        return _fit_object(x, schema, properties, where)
    return x


def _fit_object(x: dict[str, Any], schema: Mapping[str, Any], properties: Mapping[str, Any], where: str) -> Any:
    prefix, required = f"{where}." if where else "", schema.get("required", ())
    if missing := [name for name in required if name not in x]:
        raise ValueError(f"{prefix}{missing[0]} is missing")
    fitted = {}
    for name, value in x.items():
        if name not in properties and schema.get("additionalProperties") is False:
            raise ValueError(f"there is no argument {prefix}{name}; the arguments are {', '.join(properties)}")
        try:
            fitted[name] = fit(value, properties.get(name), prefix + name)
        except ValueError:
            if value is not None or name in required:  # None stands for an argument that was left out
                raise
    return fitted


def _json(x: Any, indent: int | None = None, most: int | None = None) -> str:
    """As JSON, or as Python shows it when agent code gave something that JSON cannot hold.

    `most`: how many pieces, such as numbers and commas, are made of data that can be large.
    """
    try:
        pieces = json.JSONEncoder(ensure_ascii=False, indent=indent, default=repr).iterencode(x)
        return "".join(itertools.islice(pieces, most))
    except Exception:
        return reprlib.repr(x)


def _short(x: Any) -> str:
    text = _redact.redact(_json(x, most=1000)[:_START])
    return text if len(text) <= 60 else text[:57] + "..."


def checked_args(tool: Tool, args: Any) -> dict[str, Any]:
    schema = tool.schema
    if tool.source == "builtin":
        schema = schema | {"additionalProperties": False}
        if tool.name == "edit":  # files.edit takes more forms and says better what is wrong with them
            schema["properties"] = schema["properties"] | {"edits": {}}
    fitted = fit(args, schema | {"type": "object"}, "")
    return fitted if fitted is not args else dict(args)


# ---------------------------------------------------------------- one call


def dispatch(run: Run, call: ToolCall) -> ToolResult:
    """Run one call of the model and return what it reads. Every failure is a result.

    Raises:
        KeyboardInterrupt: The person pressed Ctrl-C. Its attribute `result` is the ToolResult, and everything is
            recorded.
    """
    tool = run.tools.get(call.name)
    if tool is None:
        known = ", ".join(run.tools) or "none"
        return ToolResult.of(f"Tool {call.name} not found. Available: {known}.", is_error=True)
    outer, run.call_id = run.call_id, call.id
    try:
        with _gate.trusted(run.guard):
            return _dispatch(run, tool, call)
    except Exception as error:  # the schema, the error or the result of somebody's tool or hook is itself broken
        return ToolResult.of(f"{tool.name} failed with {type(error).__name__}.", is_error=True)
    finally:
        run.call_id = outer


def _dispatch(run: Run, tool: Tool, call: ToolCall) -> ToolResult:
    from . import python

    name, invalid = tool.name, f"Invalid arguments for {tool.name}: "
    if call.error:
        return ToolResult.of(invalid + call.error, is_error=True)
    try:
        args = checked_args(tool, call.args)
    except ValueError as error:
        return ToolResult.of(f"{invalid}{error}.", is_error=True)
    begun, ran, refused = _clock(run), False, False
    interrupt: KeyboardInterrupt | None = None
    try:
        given, why = _start(run, call.id, name, args, _preview(args))
        if why:
            raise _Refused(BLOCKED_TEXT.format(why))
        try:
            args = checked_args(tool, given)  # as the hooks left them
        except ValueError as error:
            raise _Refused(f"{invalid}{error}.") from None
        if tool.fn is python.run:
            verdict = _gate.check_code(args["code"], run.guard, run.session.ns)
        else:
            verdict = _gate.check_tool(name, args, run.guard, level=0 if tool.readonly else None)
        if refusal := _refusal(verdict, run.guard, name, args):
            raise _Refused(refusal)
        if run.cancel.is_set():
            raise _Refused(ABORTED_TEXT)
        ran = True
        result = _registry.as_result(_execute(run, tool, args))
        refused = result.details.get("status") == "blocked"
    except _Refused as error:
        result, refused = ToolResult.of(str(error), is_error=True), True
    except (KeyboardInterrupt, Cancelled) as error:
        interrupt = error if isinstance(error, KeyboardInterrupt) else None
        found = getattr(error, "result", None)
        text = INTERRUPTED_TEXT.format(_clock(run) - begun) if ran else NOT_RUN_TEXT
        result = found if isinstance(found, ToolResult) else _stopped(text)
    except (Exception, SystemExit, Denied) as error:
        result = ToolResult.of(f"{type(error).__name__}: {error}", is_error=True)
    result = _redacted(result)
    if (patched := _end(run, call.id, name, result, begun, refused)) is not result:
        result = _redacted(patched)
    most = (files.MAX_TOKENS if name == "read" else _config.get("result.tokens")) + _ROOM
    result.content = [
        Text(output.cap(b.text, most)) if isinstance(b, Text) else files.accepted_image(b) for b in result.content
    ]
    result.terminate |= bool(run.guard.blocked)
    if tool.fn is python.run and refused and not ran:
        python.append(run, args.get("code", ""), EvalResult("blocked", result.text))
    if interrupt:
        interrupt.result = result  # type: ignore[attr-defined]
        raise interrupt
    return result


def _stopped(text: str) -> ToolResult:
    return ToolResult.of(text, is_error=True, status="interrupt")


def _clock(run: Run) -> float:
    """Seconds, without those in which the person was asked."""
    return time.perf_counter() - run.guard.waited


def _start(run: Run, id: str, name: str, args: dict[str, Any], preview: str) -> tuple[dict[str, Any], str]:
    """Announce a call. Returns the arguments as the hooks want them, and why one of them stops it."""
    for answer in run.session.emit("tool_start", id=id, name=name, args=args, preview=preview):
        if answer.get("decision", "allow") != "allow":
            return args, str(answer.get("reason") or "a hook refused it")
        args = answer.get("args", args)
    return args, ""


def _end(run: Run, id: str, name: str, result: ToolResult, begun: float, refused: bool = False) -> ToolResult:
    """Announce the end of a call. Returns the result, or what a hook puts in its place."""
    elapsed = _clock(run) - begun
    for answer in run.session.emit("tool_end", id=id, name=name, result=result, elapsed=elapsed, refused=refused):
        result = answer.get("result", result)
    return result


def _preview(args: Mapping[str, Any]) -> str:
    """One line that tells what a call does, without secrets."""
    first = args.get("path") or args.get("code") or next(iter(args.values()), "")
    if "questions" in args:
        with suppress(LookupError, TypeError):
            first = args["questions"][0]["question"]
    text = (_redact.redact(first[:_START]) if isinstance(first, str) else _short(first)).strip()
    # an import or a comment tells little about code
    telling = re.search(r"^(?![\s#)]|import |from ).+", text, re.MULTILINE) if "code" in args else None
    line = telling[0] if telling else text.partition("\n")[0]
    return line if len(line) <= 100 else line[:97] + "..."


def _refusal(verdict: _gate.Verdict, guard: _gate.Guard, name: str, args: Mapping[str, Any]) -> str | None:
    """What is against a call, after asking the person where that is needed."""
    if verdict.action == "allow":
        return None
    return _gate.decide(verdict, guard, tool=name, detail=detail(name, args))


def detail(name: str, args: Mapping[str, Any]) -> str:
    """What the person sees when asked about a call."""
    if name in ("python", "write"):
        return str(args.get("code" if name == "python" else "content", ""))
    if name == "edit":
        with suppress(Exception):  # wrong edits are the tool's to report
            pairs = files.edit_pairs(args["edits"])
            sides = [[*("-" + x for x in old.split("\n")), *("+" + x for x in new.split("\n"))] for old, new in pairs]
            return "\n@@\n".join("\n".join(lines) for lines in sides)
    return _json(args, indent=2)


def _execute(run: Run, tool: Tool, args: dict[str, Any]) -> Any:
    if tool.fn is _ask:  # the person may take long: other sessions go on meanwhile
        return _ask(run, **args)

    begun = False

    def work() -> Any:
        nonlocal begun
        if (other := _ahead(run.session)) is not None:
            run.session.emit("tool_output", id=run.call_id, text=WAITING_TEXT.format(other.id))
        with _lane.agent_code(), _gate.trusted():  # the lane may be another thread
            begun = True
            _working.append(run.session)
            try:
                return tool.fn(run, **args)
            finally:
                _working.remove(run.session)

    try:
        return run.lane.call(work)
    except (KeyboardInterrupt, Cancelled) as error:
        if not begun:
            error.result = _stopped(NOT_RUN_TEXT)  # type: ignore[union-attr]
        raise


def _ahead(session: Session) -> Session | None:
    """The session whose code this one has to wait for, or None."""
    lock = _lane.turns.get()._locks[-1]
    for busy in [lock, *_lane._left.get(lock, ())]:  # also what a stopped call left running
        if not busy.acquire(blocking=False):
            break
        busy.release()
    else:
        return None
    around = session.parent
    above = []
    while around is not None:  # their calls wait for this one
        above.append(around)
        around = around.parent
    return next((other for other in list(_working) if other not in above), None)


def _redacted(result: ToolResult) -> ToolResult:
    """The result as one text without secrets, then its images."""
    text = "\n".join(block.text for block in result.content if isinstance(block, Text))
    images = [block for block in result.content if isinstance(block, Image)]
    texts = [Text(_redact.redact(text) if text.strip() else "[no output]")] if text.strip() or not images else []
    return replace(result, content=[*texts, *images])


# ---------------------------------------------------------------- calls made by agent code


def active_run() -> Run | None:
    """The run whose code is calling, or None for a person."""
    if not _lane.in_agent():
        return None
    from .._loop import current_run

    return current_run()


def gated[T](
    name: str, args: Mapping[str, Any], fn: Callable[[], T], *, level: int | None = None, summary: str = ""
) -> T:
    """Run a member of `peter`: at once for a person, and like a tool call when agent code calls it.

    Args:
        name: The member or `mcp__<server>__<tool>`, as rules and hooks see it.
        args: Its arguments. When this is the dict that `fn` reads, a hook can change them.
        fn: Does the work. It runs on this thread, and the gate does not watch it.
        level: How much it matters, 0 to 4, for a name the gate does not know.
        summary: One line for the person, in place of the arguments.

    Raises:
        PermissionDenied: A hook, a rule, the mode or the person refuses. The message is for the model.
    """
    if not _lane.in_agent():
        return fn()
    run = active_run()
    if run is None:  # code of a run that is over, or of none: nobody is there to ask
        guard = _gate.Guard(_config.get("mode"), _config.project_root(), _gate.rules(), None)
        with _gate.trusted():
            _permit(guard, name, args, level, summary)
            return fn()
    id, begun = f"{run.call_id}/{next(_numbers)}", _clock(run)
    with _gate.trusted():
        given, why = _start(run, id, name, args, _redact.redact(summary) or _preview(args))  # type: ignore[arg-type]
        refused = True
        try:
            if why:
                raise PermissionDenied(BLOCKED_TEXT.format(why))
            if given is not args and isinstance(args, dict):
                args.clear()
                args.update(given)
            _permit(run.guard, name, given, level, summary)
            refused = False
            value = fn()
        except BaseException as error:
            if refused and isinstance(error, PermissionDenied):
                run.guard.notes.append(str(error))  # the code may hide it
            text = _redact.redact(str(error) or type(error).__name__)
            _end(run, id, name, ToolResult.of(text, is_error=True), begun, refused)
            raise
        result = ToolResult(value=value)
        patched: Any = _end(run, id, name, result, begun)
    return value if patched is result else patched.text if patched.value is None else patched.value


def _permit(guard: _gate.Guard, name: str, args: Mapping[str, Any], level: int | None, summary: str) -> None:
    judged = args
    if name in ("sh", "bg") and args.get("input"):
        line = args["cmd"] if isinstance(args["cmd"], str) else shlex.join(map(str, args["cmd"]))
        if re.search(rf"(?<![\w.-])({'|'.join(_gate.table()['shells'])})(?![\w.-])", line):  # it runs what it reads
            judged = {**args, "cmd": f"{line}\n{args['input']}"}
    verdict = _gate.check_tool(name, judged, guard, level=level)
    verdict.summary = summary or verdict.summary
    if refusal := _refusal(verdict, guard, name, args):
        raise PermissionDenied(refusal.removesuffix(_gate.BEFORE_TEXT))  # lines before it did run
