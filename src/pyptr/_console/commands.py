"""The slash commands. `fn(chat, args)` does the work; a text it returns is shown."""

from __future__ import annotations

import json
import textwrap
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from .. import _config, _gate, _prompt, _registry, _store, _text
from .._errors import ConfigError, PyptrError
from .._gateway import peter
from .._registry import Command
from .._types import Block, Image, Message, Text, Tool, ToolCall, Usage, to_json
from .._undo import SAMPLED_TEXT, RewindReport
from .grammar import counted, known, uncounted
from .markdown import WIDTH

if TYPE_CHECKING:
    from .._session import Session
    from .._text import Listing
    from .chat import Chat

_COMMANDS: dict[str, Command] = {}
_ALIASES = {"exit": "quit", "q": "quit", "new": "clear", "cost": "usage"}
_ITEMS = 10  # listed before an undo
_INPUT = {
    "text": "a prompt for the session",
    "!code": "run Python in the session; Peter sees it with the next prompt",
    "!!code": "the same, not shown to Peter",
    "```py ... ```": "Python in a block, as with !",
    '""" ... """': "a prompt of several lines",
    "line \\": "go on in the next line",
    "@file @object": "point Peter to a file, or attach an object",
    "$skill": "name a skill to use",
}
_KEYS = {
    "enter": "send; while Peter works, he reads it before his next step",
    "tab": "complete after / @ $ peter.; while Peter works, queue a prompt",
    "esc enter": "a new line",
    "up": "earlier prompts; while Peter works, take back the last one",
    "ctrl-o": "show the last tool call in full",
    "ctrl-c": "stop the run and keep the draft; twice at an empty prompt, leave",
    "ctrl-d": "leave",
}


def _command(name: str, help: str) -> Callable[[Callable[[Chat, str], Any]], Callable[[Chat, str], Any]]:
    def add(fn: Callable[[Chat, str], Any]) -> Callable[[Chat, str], Any]:
        _COMMANDS[name] = Command(name, fn, help)
        return fn

    return add


def _all() -> dict[str, Command]:
    """The commands of the chat, those added with `pyptr.command()`, and the prompt templates."""
    from .._session import optional

    templates = optional("_skills", "templates")
    prompts = {name: _sends(template) for name, template in (templates() if templates else {}).items()}
    return {**prompts, **_registry.commands(), **_COMMANDS}


def _sends(template: Any) -> Command:
    about = " ".join(filter(None, [template.description, template.hint]))
    return Command(template.name, lambda chat, args: {"prompt": template.expand(args)}, about)


def names() -> list[str]:
    """The names of all commands, for completion."""
    return sorted(_all())


def _named(chat: Chat, name: str) -> Command | None:
    """The command with this name. When there is none, the person is told."""
    commands = _all()
    if (found := commands.get(_ALIASES.get(name, name))) is None:
        near = _text.closest(name, [*commands, *_ALIASES])
        chat.renderer.error(f"Unknown command /{name}. {f'Did you mean /{near}? ' if near else ''}/help lists them.")
    return found


def command(chat: Chat, name: str, args: str) -> None:
    """Run a command, and send the prompt it gives, if any."""
    if (found := _named(chat, name)) is None:
        return
    answer = found.fn(chat, args)
    if isinstance(answer, Mapping):
        chat.prompt(str(answer["prompt"]))
    elif answer is not None:
        chat.print(answer)


# ---------------------------------------------------------------- help and leaving


@_command("help", "Commands, input and keys; /help <name> for one command")
def _help(chat: Chat, args: str) -> str | None:
    if args:
        found = _named(chat, args.lstrip("/"))
        return f"/{found.name}  {found.help}" if found else None
    commands = _all()
    listed = {f"/{name}": commands[name].help for name in [*_COMMANDS, *sorted(commands.keys() - _COMMANDS.keys())]}
    return "\n\n".join(
        f"{title}\n{_table(chat, rows)}" for title, rows in (("Commands", listed), ("Input", _INPUT), ("Keys", _KEYS))
    )


def _table(chat: Chat, rows: Mapping[str, Any]) -> str:
    """Names and what belongs to them, in two columns. A long text goes on in its own column."""
    wide, width = max(map(len, rows), default=0), min(chat.term.width() - 2, WIDTH)
    fill = textwrap.TextWrapper(max(width, 1), break_long_words=False, break_on_hyphens=False)
    fill.subsequent_indent = " " * min(wide + 4, width // 2)
    table = []
    for name, value in rows.items():
        fill.initial_indent = f"  {name:<{wide}}  "  # so that a path stays beside its name, however long it is
        table.append(fill.fill(str(value)) or fill.initial_indent)
    return "\n".join(table)


@_command("quit", "Leave the chat; the session is returned")
def _quit(chat: Chat, args: str) -> None:
    chat.left = True


# ---------------------------------------------------------------- model, mode and rules


@_command("model", "Show the model, or change it: /model opus")
def _model(chat: Chat, args: str) -> str:
    from .._providers import models, resolve

    if not args:
        lines = [f"Model: {chat.model()}"]
        with suppress(PyptrError):  # no model, or the program does not answer
            route = chat.session.route
            provider = (route if isinstance(route, tuple) else resolve(route))[0]
            if getattr(provider, "runs_tools", False):  # Claude Code and Codex know their models
                lines += ["", _table(chat, {model.ref: model.name for model in models(provider.name)})]
        return "\n".join(lines)
    model = resolve(args)[1]
    if model.kind == "decision":
        raise ConfigError(f"{model.ref} answers one question about data and cannot chat. Name a chat model.")
    chat.session.configure({"model": args})
    return f"Model: {model.ref} (from the next prompt)"


@_command("mode", "Show or change the mode: plan, manual, edits, auto, yolo")
def _mode(chat: Chat, args: str) -> str:
    if not args:
        return f"Mode: {chat.session.mode}"
    if args not in _gate.MODES:
        return f"Unknown mode {args!r}: use plan, manual, edits, auto or yolo."
    chat.session.mode = args
    if args == "yolo":
        from .chat import YOLO_TEXT

        return YOLO_TEXT
    return f"Mode: {args} (from the next prompt)"


@_command("plan", "Plan first and change nothing; with a text, plan that")
def _plan(chat: Chat, args: str) -> Any:
    shown = _mode(chat, "plan")
    return {"prompt": args} if args else shown


@_command("permissions", "Show the rules; /permissions allow write(out/**)")
def _permissions(chat: Chat, args: str) -> Any:
    action, _, rule = args.partition(" ")
    before = _gate.permissions()
    if not args:
        return before
    if action not in ("allow", "ask", "deny", "remove") or not rule.strip():
        return "Usage: /permissions [allow|ask|deny|remove <rule>]"
    now = _gate.permissions(**{action: rule}, scope="session")
    if action == "remove" and now == before:
        return f"There is no rule {rule.strip()} for this process.\n{now}"
    done = "Removed" if action == "remove" else f"Added {action} rule"
    return f"{done} {rule.strip()} for this process."


@_command("setup", "Set up a provider or a default model: /setup openai")
def _setup(chat: Chat, args: str) -> None:
    chat.setup(args or None)


@_command("tools", "The tools of the model, and the members of peter for its code")
def _tools(chat: Chat, args: str) -> str:
    return f"Tools: {', '.join(_tools_of(chat))}\nMembers of peter: {', '.join(dir(peter))}"


def _tools_of(chat: Chat) -> dict[str, Tool]:
    from .._tools import for_run

    run: Any = SimpleNamespace(session=chat.session, ui=chat.renderer)
    return for_run(run)


# ---------------------------------------------------------------- undo


def _prompt_of(session: Session, turn: int) -> str:
    """The prompt of a turn. The blocks with context come before it."""
    return _last_text(session.messages[session._starts[turn - 1]])


def _last_text(message: Message) -> str:
    return next((block.text for block in reversed(message.content) if isinstance(block, Text)), "")


def _back(chat: Chat, keep: int, *, code: bool = True, talk: bool = True) -> str | None:
    """Keep this many turns and undo the later ones. What to say about it, or None when nothing was undone."""
    session, places = chat.session, chat.session.checkpoints.places
    session.check_free()
    points = [point for point in session.checkpoints.list() if places[point["id"]] > session._starts[keep]]
    if lost := [item for point in points if code for item in point["lost"]]:
        chat.print("\n".join(["Some items cannot be restored:", *(f"  {item}" for item in lost[:_ITEMS])]))
        if chat.ask("Undo the rest?", ["undo", "cancel"]) != "undo":
            return None
    report = session.rewind(keep, conversation=talk, workspace=code)
    return _said("Undone", report) if talk or report.checkpoints or report.not_restored else None


def _said(done: str, report: RewindReport) -> str:
    """What to say about it: what was not put back, or else where a change by the person may have been missed."""
    unsure = [f"{item}: {how}" for item, how in report.restored.items() if SAMPLED_TEXT in how]
    return f"{done}, in part:\n{report}" if report.not_restored else "\n".join([f"{done}.", *unsure])


@_command("undo", "Undo the last turn: objects, files and conversation")
def _undo(chat: Chat, args: str) -> str:
    turn = chat.session.turns
    if not turn:
        return "Nothing to undo."
    prompt = " ".join(_prompt_of(chat.session, turn).split())
    said = _back(chat, turn - 1)
    return f"{said}\nThe prompt was: {prompt}" if said else "Nothing was undone."


@_command("retry", "Undo the last turn and send its prompt again")
def _retry(chat: Chat, args: str) -> str | None:
    session, turn = chat.session, chat.session.turns
    if not turn:
        return "There is no answer to retry."
    asked = session.messages[session._starts[turn - 1]]
    if not (said := _back(chat, turn - 1)):
        return "Nothing was undone."
    if said != "Undone.":
        chat.print(said)
    session.state["ran"] = session.state.get("told", {}).get(turn, []) + session.state.get("ran", [])
    chat.prompt(_last_text(asked), [block for block in asked.content if isinstance(block, Image)])
    return None


@_command("redo", "Take back the last undo")
def _redo(chat: Chat, args: str) -> str:
    chat.session.check_free()
    if not chat.session._undone:
        return "Nothing to redo."
    return _said("Done again", chat.session.redo())


@_command("rewind", "Keep turns 1 to k: /rewind 2; alone, choose the turn")
def _rewind(chat: Chat, args: str) -> str:
    session, turns = chat.session, chat.session.turns
    if not turns:
        return "Nothing to rewind."
    if args:
        if not args.isdecimal() or int(args) >= turns:
            return f"Give the number of turns to keep, from 0 to {turns - 1}."
        kept, what = int(args), "both"
    else:
        rows = [
            f"Keep turns 1 to {k}: {_text.middle(' '.join(_prompt_of(session, k).split()), 20)[0]}"
            for k in range(1, turns)
        ]
        options = ["Before turn 1", *rows]
        answer = chat.ask("Go back to which point?", options)
        if answer not in options:
            return "Nothing was undone."
        kept = options.index(answer)
        what = chat.ask("What goes back?", ["both", "conversation", "code", "never mind"])
        if what not in ("both", "conversation", "code"):
            return "Nothing was undone."
    return _back(chat, kept, code=what != "conversation", talk=what != "code") or "Nothing was undone."


@_command("checkpoints", "The calls that can be undone, and what each changed")
def _checkpoints(chat: Chat, args: str) -> str:
    from .render import some

    rows = {}
    for point in chat.session.checkpoints.list():
        lost = f" · cannot be restored: {some(point['lost'], _ITEMS)}" if point["lost"] else ""
        changed = some([*point["objects"], *point["files"]], _ITEMS) or "nothing"
        rows[f"{point['id']}  turn {point['turn']}"] = f"{changed}{lost}"
    return (
        f"{_table(chat, rows)}\n\n/undo takes back the last turn, /rewind k those after turn k."
        if rows
        else "None yet."
    )


# ---------------------------------------------------------------- the session


@_command("compact", "Summarize the older part of the conversation now; /compact <what to keep>")
def _compact(chat: Chat, args: str) -> str | None:
    if not chat.session.messages:
        return "There is nothing to compact yet."
    chat.term.state = "compacting"
    chat.session.compact(*filter(None, [args]))
    return None


@_command("context", "What fills the context: tokens by part")
def _context(chat: Chat, args: str) -> str:
    from .._compact import estimate
    from .render import context_left

    session = chat.session
    if not session.messages:
        return "No request yet."
    specs = json.dumps([to_json(tool.spec) for tool in _tools_of(chat).values()], default=str)
    sizes = Counter({"system prompt": _text.tokens(_prompt.system_prompt(session)), "tools": _text.tokens(specs)})
    for message in _prompt.visible(session.messages):
        for block in message.content:
            sizes[_kind_of(block, message)] += estimate(replace(message, content=[block]))
    rows = {name: f"{size:>9,}" for name, size in [*sizes.items(), ("total (est.)", sizes.total())]}
    if (left := context_left(session)) is not None:
        rows["context left"] = f"{left:>9.0%}"
    elif isinstance(session.route, tuple) and getattr(session.route[0], "runs_tools", False):
        rows["not counted"] = f"what {session.route[0].name} adds: it keeps the conversation itself"
    return _table(chat, rows)


def _kind_of(block: Block, message: Message) -> str:
    """The part of the context that a block belongs to."""
    if isinstance(block, Image):
        return "images"
    if message.role != "user":
        return "tool results" if message.role == "tool" else "tool calls" if isinstance(block, ToolCall) else "answers"
    if isinstance(block, Text) and block.text != _last_text(message):  # a block that pyptr put before the prompt
        return (_prompt.tag_of(block.text) or "other").replace("_", " ")
    return "summary" if message.meta.get("kind") == "summary" else "prompts"


@_command("env", "The objects of the session; /env fit for names with fit in them")
def _env(chat: Chat, args: str) -> str:
    from .._workspace import workspace_block

    block = workspace_block({name: x for name, x in chat.session.ns.copy().items() if args in name}, budget=2000)
    return "\n".join(block.split("\n")[1:-1])


@_command("status", "The session, its model, mode and files")
def _status(chat: Chat, args: str) -> str:
    from .render import context_left

    session = chat.session
    left = context_left(session)
    rows = {
        "session": f"{session.id} ({session.status}, {counted(session.turns, 'turn')})",
        "model": chat.model(),
        "mode": session.mode,
        "context left": "unknown" if left is None else f"{left:.0%}",
        "notebook": session.notebook or "none",
        "session file": session.file or "none",
    }
    return _table(chat, rows)


@_command("usage", "Requests, tokens and cost, by model")
def _usage(chat: Chat, args: str) -> str:
    rows = list(chat.session.usage)
    models: dict[str, list[Usage]] = {}
    for row in rows:
        models.setdefault(f"{row.provider}/{row.model}", []).append(row)
    if len(models) != 1:
        models["total"] = rows
    return _table(chat, {name: _spent(of_model) for name, of_model in models.items()})


def _spent(rows: list[Usage]) -> str:
    sizes = {key: [getattr(row, key) for row in rows] for key in _store.COUNTS[:-1]}
    counts = [
        f"{known(of, _text.count)} {key.replace('_', ' ')}" for key, of in sizes.items() if any(x != 0 for x in of)
    ]
    cost = known([row.cost for row in rows], _text.money)
    said = [counted(len(rows), "request"), f"tokens: {', '.join(counts) or 0}", cost, uncounted(rows)]
    return " · ".join(filter(None, said))


@_command("sessions", "The recorded sessions of this project")
def _sessions(chat: Chat, args: str) -> str:
    rows = {row["id"]: _session_row(row) for row in _store.sessions()[:20]}
    return f"{_table(chat, rows)}\n\n/resume <id> goes on with one." if rows else "No recorded sessions."


def _session_row(row: Mapping[str, Any]) -> str:
    turns = "? turns" if row["turns"] is None else counted(row["turns"], "turn")
    updated = datetime.fromisoformat(row["updated"]).astimezone()  # the time of the person's clock
    return f"{updated:%Y-%m-%d %H:%M}  {turns}  {row['title']}"


@_command("resume", "Go on with an earlier session: /resume <id>")
def _resume(chat: Chat, args: str) -> str:
    if not args:
        rows = [row for row in _store.sessions() if row["id"] != chat.session.id][:20]
        if not rows:
            return "No other recorded sessions."
        options = [f"{row['id']}  {_session_row(row)}" for row in rows]
        answer = chat.ask("Which session?", options)
        args = rows[options.index(answer)]["id"] if answer in options else answer
        if not args:
            return "Nothing was changed."
    chat.begin(_store.resume(args, ns=chat.session.ns))
    return f"Resumed {chat.session.id} ({counted(chat.session.turns, 'turn')}). Objects of that session may be gone."


@_command("fork", "Go on in a copy of the session")
def _fork(chat: Chat, args: str) -> str:
    before = chat.session.id
    chat.begin(chat.session.fork())
    return f"Forked {before} into {chat.session.id}; new names stay in the fork."


@_command("clear", "Start a new conversation; the objects stay (also /new)")
def _clear(chat: Chat, args: str) -> str:
    from .._session import ONE_CALL, new_session

    old = chat.session
    settings = {key: value for key, value in old.settings.items() if key not in ONE_CALL}
    session = new_session(ns=old.ns, model=old.route, mode=old.mode, **settings)
    session.home = old.home
    chat.begin(session)
    return "New conversation. Your objects are kept."


@_command("calls", "Show the last tool calls in full: /calls 3")
def _calls(chat: Chat, args: str) -> str | None:
    if args and (not args.isdecimal() or int(args) < 1):
        return "Use /calls [n], with n a number above 0."
    rows = chat.renderer.whole(int(args or 1))
    if not rows:
        return "No tool call yet."
    chat.renderer._put("call", rows)
    return None


# ---------------------------------------------------------------- other parts of pyptr


@_command("mcp", "List the MCP servers; /mcp serve lets other agents in")
def _mcp(chat: Chat, args: str) -> str:
    from .. import _mcp as servers

    if args == "serve":
        from .._mcp.server import serve

        mode = "auto" if chat.session.mode == "yolo" else chat.session.mode  # nobody is asked there
        return f"{serve(ns=chat.session.ns, mode=mode)!r}\nThe chat goes on; served code runs while no answer does."
    return repr(servers.mcp(args or None))


@_command("plugins", "List the plugins and what became of them")
def _plugins(chat: Chat, args: str) -> str:
    from .._plugins import plugins

    return repr(plugins())


@_command("skills", "List the skills")
def _skills(chat: Chat, args: str) -> str:
    from .._skills import skills

    return _listed(chat, skills())


@_command("agents", "List the sub-agents that Peter can start")
def _agents(chat: Chat, args: str) -> str:
    from .._team import agents

    return _listed(chat, agents())


def _listed(chat: Chat, rows: Listing) -> str:
    table = _table(chat, {row["name"]: textwrap.shorten(row["description"], 70, placeholder="…") for row in rows})
    return "\n".join(filter(None, [table, rows.footer])) or "None."


def _rounds(chat: Chat, kind: str, prompt: str) -> str | None:
    if not prompt:
        return f"Usage: /{kind} <{'condition' if kind == 'goal' else 'prompt'}>."
    from .._loops import run_loop

    if chat.ready():
        options = {"max_turns": _config.get("max_turns_console"), **chat.first, "session": chat.session}
        run_loop(kind, prompt, until=None, options=options)
    return None


@_command("goal", "Work in rounds until a judge says the goal is met")
def _goal(chat: Chat, args: str) -> str | None:
    return _rounds(chat, "goal", args)


@_command("loop", "Repeat a prompt in rounds until nothing is left to do")
def _loop(chat: Chat, args: str) -> str | None:
    return _rounds(chat, "loop", args)


@_command(
    "doc",
    "Show the file the session records into, also record into another file, or stop that other file: /doc [file | off]",
)
def _doc(chat: Chat, args: str) -> str:
    from .._notebook import record

    if args:
        record(False if args == "off" else args)
    file = record() or chat.session.notebook
    return f"Recording into {file}." if file else "Not recording."


@_command("export", "Write the code that ran as a script: /export work.py")
def _export(chat: Chat, args: str) -> str:
    from .._notebook import export

    return f"Wrote {export(chat.session, args or None)}."
