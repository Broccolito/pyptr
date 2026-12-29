"""The slash commands. `fn(chat, args)` does the work; a text it returns is shown."""

from __future__ import annotations

import textwrap
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from .. import _config, _gate, _registry, _store, _text
from .._errors import ConfigError
from .._gateway import _part
from .._registry import Command
from .._undo import RewindReport

if TYPE_CHECKING:
    from .._mcp.namespace import Listing
    from .._session import Session
    from .chat import Chat

_COMMANDS: dict[str, Command] = {}
_ALIASES = {"exit": "quit", "q": "quit", "new": "clear", "cost": "usage"}
_ITEMS = 10  # listed before an undo
_ACTING = "python", "edit", "write"  # the tools whose calls can be undone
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


def command(chat: Chat, name: str, args: str) -> None:
    """Run a command, and send the prompt it gives, if any."""
    found = _all().get(_ALIASES.get(name, name))
    if found is None:
        near = _text.closest(name, [*_all(), *_ALIASES])
        chat.renderer.error(f"Unknown command /{name}. {f'Did you mean /{near}? ' if near else ''}/help lists them.")
        return
    answer = found.fn(chat, args)
    if isinstance(answer, Mapping):
        chat.prompt(str(answer["prompt"]))
    elif answer is not None:
        chat.print(answer)


# ---------------------------------------------------------------- help and leaving


@_command("help", "Commands, input and keys; /help <name> for one command")
def _help(chat: Chat, args: str) -> str:
    commands = _all()
    if args:
        name = args.lstrip("/")
        found = commands.get(_ALIASES.get(name, name))
        return f"/{found.name}  {found.help}" if found else f"No command /{name}."
    listed = {f"/{name}": commands[name].help for name in [*_COMMANDS, *sorted(commands.keys() - _COMMANDS.keys())]}
    return "\n\n".join(
        f"{title}\n{_table(rows)}" for title, rows in (("Commands", listed), ("Input", _INPUT), ("Keys", _KEYS))
    )


def _table(rows: Mapping[str, Any]) -> str:
    wide = max(map(len, rows), default=0)
    return "\n".join(f"  {name:<{wide}}  {value}" for name, value in rows.items())


@_command("quit", "Leave the chat; the session is returned")
def _quit(chat: Chat, args: str) -> None:
    chat.left = True


# ---------------------------------------------------------------- model, mode and rules


@_command("model", "Show the model, or change it: /model opus")
def _model(chat: Chat, args: str) -> str:
    from .._providers import resolve

    if not args:
        return f"Model: {chat.model()}"
    model = resolve(args)[1]
    if model.kind == "decision":
        raise ConfigError(f"{model.ref} answers one question about data and cannot chat. Name a chat model.")
    first = chat.first
    chat.session.configure({"model": args})
    chat.first = first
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
    if not args:
        return _gate.permissions()
    if action not in ("allow", "ask", "deny", "remove") or not rule.strip():
        return "Usage: /permissions [allow|ask|deny|remove <rule>]"
    _gate.permissions(**{action: rule}, scope="session")
    done = "Removed" if action == "remove" else f"Added {action} rule"
    return f"{done} {rule.strip()} for this process."


@_command("setup", "Set up a provider or a default model: /setup openai")
def _setup(chat: Chat, args: str) -> None:
    chat.setup(args or None)


# ---------------------------------------------------------------- undo


def _prompt_of(session: Session, turn: int) -> str:
    """The prompt of a turn, on one line. The blocks with context come before it."""
    texts = [b.text for b in session.messages[session._starts[turn - 1]].content if hasattr(b, "text")]
    return " ".join(texts[-1].split()) if texts else ""


def _back(chat: Chat, turn: int, *, code: bool = True, talk: bool = True) -> RewindReport | None:
    """Go back to before a turn. None when the person thinks better of it."""
    session, places = chat.session, chat.session.checkpoints.places
    session.check_free()
    messages, starts, before = list(session.messages), list(session._starts), dict(places)
    cut = starts[turn - 1]
    # With those whose undo copy was dropped: the report names them.
    gone = messages[cut:]
    calls = [id for id, place in places.items() if place > cut] if code else []
    points = [point for point in session.checkpoints.list() if point["id"] in calls]
    if lost := [item for point in points for item in point["lost"]]:
        chat.print("\n".join(["Some items cannot be restored:", *(f"  {item}" for item in lost[:_ITEMS])]))
        if chat.ask("Undo the rest?", ["undo", "cancel"]) != "undo":
            return None
    if talk:
        report = session.rewind(min(calls)) if calls else RewindReport()
        _store.cut_to(cut, session.messages, session._starts)
        session.append({"type": "rewind", "to": None, "messages": cut, "restored": {}, "not_restored": {}})
        session.status, session.reason, session.error = "idle", None, None
        chat.undone.append((bool(report.checkpoints), gone, [start for start in starts if start >= cut], before))
        if not code:  # these calls stay done: they belong to what is before the cut now
            places.update({id: cut for id, place in places.items() if place > cut})
    else:
        with _gate.trusted():
            report = session.checkpoints.rewind(session.ns, min(calls)) if calls else RewindReport()
        chat.undone.append((bool(report.checkpoints), [], [], before))
    if code and not calls and any(m.tool_name in _ACTING and not m.is_error for m in gone):
        report.add("objects and files", why="an earlier process or session made these calls")
    return report


def _said(report: RewindReport) -> str:
    return f"Undone, in part:\n{report}" if report.not_restored else "Undone."


@_command("undo", "Undo the last turn: objects, files and conversation")
def _undo(chat: Chat, args: str) -> str:
    turn = chat.session.turns
    if not turn:
        return "Nothing to undo."
    prompt = _prompt_of(chat.session, turn)
    report = _back(chat, turn)
    return "Nothing was undone." if report is None else f"{_said(report)}\nThe prompt was: {prompt}"


@_command("redo", "Take back the last undo")
def _redo(chat: Chat, args: str) -> str:
    session = chat.session
    session.check_free()
    if not chat.undone:
        return "Nothing to redo."
    calls, messages, starts, places = chat.undone.pop()
    session.checkpoints.places.update(places)
    report = RewindReport()
    if calls:
        with _gate.trusted():
            report = session.checkpoints.redo(session.ns)
    session._starts += starts
    for at, message in enumerate(messages, len(session.messages)):
        turn = sum(start <= at for start in session._starts)
        session.messages.append(message)
        session.append({"type": "message", "turn": turn, "message": message, "copied": True})
    return f"Done again, in part:\n{report}" if report.not_restored else "Done again."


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
        rows = [f"Keep turns 1 to {k}: {_text.middle(_prompt_of(session, k), 20)[0]}" for k in range(1, turns)]
        options = ["Before turn 1", *rows]
        answer = chat.ask("Go back to which point?", options)
        if answer not in options:
            return "Nothing was undone."
        kept = options.index(answer)
        what = chat.ask("What goes back?", ["both", "conversation", "code", "never mind"])
        if what not in ("both", "conversation", "code"):
            return "Nothing was undone."
    report = _back(chat, kept + 1, code=what != "conversation", talk=what != "code")
    return "Nothing was undone." if report is None else _said(report)


# ---------------------------------------------------------------- the session


@_command("compact", "Summarise the older part of the conversation now")
def _compact(chat: Chat, args: str) -> str | None:
    if not chat.session.messages:
        return "There is nothing to compact yet."
    chat.term.state = "compacting"
    chat.session.compact()
    return None


@_command("status", "The session, its model, mode and files")
def _status(chat: Chat, args: str) -> str:
    from .render import context_left

    session = chat.session
    left = context_left(session)
    rows = {
        "session": f"{session.id} ({session.status}, {session.turns} turn{'s' * (session.turns != 1)})",
        "model": chat.model(),
        "mode": session.mode,
        "context left": "unknown" if left is None else f"{left:.0%}",
        "notebook": session.notebook or "none",
        "session file": session.file or "none",
    }
    return _table(rows)


@_command("usage", "Requests, tokens and cost, by model")
def _usage(chat: Chat, args: str) -> str:
    total = _store.usage(chat.session)
    rows = {**total["models"], "total": total}
    return _table({name: _spent(row) for name, row in rows.items()})


def _spent(row: Mapping[str, Any]) -> str:
    counts = ", ".join(f"{_text.count(row[key])} {key.replace('_', ' ')}" for key in _store._COUNTS[:-1])
    n = row["requests"]
    return f"{n} request{'s' * (n != 1)} · tokens: {counts} · {_text.money(row['cost'])}"


@_command("sessions", "The recorded sessions of this project")
def _sessions(chat: Chat, args: str) -> str:
    rows = {row["id"]: _session_row(row) for row in _store.sessions()[:20]}
    return f"{_table(rows)}\n\n/resume <id> goes on with one." if rows else "No recorded sessions."


def _session_row(row: Mapping[str, Any]) -> str:
    turns = "?" if row["turns"] is None else row["turns"]
    return f"{str(row['updated'])[:16].replace('T', ' ')}  {turns} turn{'s' * (turns != 1)}  {row['title']}"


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
    turns = chat.session.turns
    return f"Resumed {chat.session.id} ({turns} turn{'s' * (turns != 1)}). Objects of that session may be gone."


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
        serve = _part("_mcp.server", "serve", "Serving a session")
        return f"{serve(ns=chat.session.ns)!r}\nThe chat goes on; served code runs while no answer does."
    return repr(servers.mcp(args or None))


@_command("skills", "List the skills")
def _skills(chat: Chat, args: str) -> str:
    return _listed(_part("_skills", "skills", "The list of skills")())


@_command("agents", "List the sub-agents that Peter can start")
def _agents(chat: Chat, args: str) -> str:
    return _listed(_part("_team", "agents", "The list of agents")())


def _listed(rows: Listing) -> str:
    table = _table({row["name"]: textwrap.shorten(row["description"], 70, placeholder="…") for row in rows})
    return "\n".join(filter(None, [table, rows.footer])) or "None."


def _rounds(chat: Chat, kind: str, prompt: str) -> str | None:
    if not prompt:
        return f"Usage: /{kind} <{'condition' if kind == 'goal' else 'prompt'}>."
    run_loop = _part("_loops", "run_loop", f"/{kind}")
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


@_command("doc", "Show the recording, or record into a file: /doc work.ipynb")
def _doc(chat: Chat, args: str) -> str:
    if args:
        _part("_notebook", "record", "Recording into a file")(args)
        return f"Recording into {args}."
    return f"Notebook: {chat.session.notebook or 'none'}\nSession file: {chat.session.file or 'none'}"


@_command("export", "Write the code that ran as a script: /export work.py")
def _export(chat: Chat, args: str) -> str:
    return f"Wrote {_part('_notebook', 'export', 'Exporting a script')(chat.session, args or None)}."
