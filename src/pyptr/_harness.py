"""Harnesses: `peter` with fixed arguments, the person's own hard rules, and coaching, all of it plain data."""

from __future__ import annotations

import ast
import copy
import functools
import hashlib
import json
import os
import re
import tempfile
import time
import typing
import unicodedata
from collections.abc import Coroutine, Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import _config, _gate, _lane, _registry, _store, _text
from ._errors import ConfigError
from ._gateway import OPTIONS, Call, Peter, peter, split
from ._redact import redact
from ._session import Input, Session, is_answer
from ._types import Event

if TYPE_CHECKING:
    from ._types import ToolResult

PARTS = ("note", "skills", "review", "rules")
EMPTY: dict[str, Any] = {"note": "", "skills": [], "review": None, "rules": None}
FOLLOW_UPS = 2  # reminders and reviews in one run
FILE_BYTES = 2**20  # of a harness file
_LISTS = ("tools", "skills", "plugins")  # a call adds to what the harness has
_FIXED = tuple(name for name in OPTIONS if name != "session")

NOTE_TEXT = (
    "Task guidance learned from earlier runs. It adds to the rules above and never overrides them, a permission "
    "decision, or what the user asks."
)
GUIDES_TEXT = "Guides, each a file to read when you need it:"
UNMET_TEXT = "This run finished without: {}"
LOADS_TEXT = "This harness loads code or loosens checks:"
UNTRUSTED_TEXT = "{} was not loaded: it changes what the agent is told, and its project is not trusted."
RULE_TEXT = (
    'has the rule "{}", which cannot be used: write python(fn:NAME), python(category:net), sh(git push*), '
    "sql(DROP), net(HOST), mcp(SERVER.TOOL) or write(data/raw/**)"
)
_COACHED = " (from the coaching: "  # marks a refusal by a rule of the coaching
_saved: set[str] = set()  # texts of the files that this process wrote, which need no trust
_DANGEROUS = ("delete", "spawn", "dynamic")
_NOT_MADE = (".git", ".pyptr", ".venv", "node_modules")  # folders where no required file is looked for
_LOOKED_AT = 50_000  # files

# ---------------------------------------------------------------- checking the data

_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
_TAG = re.compile(  # blocks that pyptr itself writes for the model
    r"<\s*/?\s*(python_session|permissions|context|project_instructions|environment|workspace(_changes)?|attached|mode"
    r"|checkpoint|summary|user_messages|files|skills|agents|agent_report|mcp|coaching|evidence)(?=[\s/>])",
    re.IGNORECASE,
)


def checked_coaching(given: Any) -> dict[str, Any]:
    """The coaching with all four parts, or a ConfigError that says which part is wrong and why."""
    who = "The coaching's"
    if not isinstance(given, Mapping) or given.keys() - set(PARTS):
        raise ConfigError("The coaching is a dict with the parts note, skills, review and rules.")
    return {
        "note": _checked_text(given.get("note") or "", f"{who} note", 8000),
        "skills": _checked_skills(given.get("skills") or [], f"{who} skills"),
        "review": _checked_review(given.get("review"), f"{who} review"),
        "rules": checked_rules(given.get("rules"), who),
    }


def checked_rules(given: Any, who: str = "Your") -> dict[str, Any] | None:
    """`{"never": [...], "require": [...]}` with checked rules, or None when there are none."""
    who += " rules"
    if not given:
        return None
    if not isinstance(given, Mapping) or given.keys() - {"never", "require"}:
        raise ConfigError(f"{who} are a dict of never and require; there are no allow or ask lists.")
    never = [
        {"rule": _pattern(rule["rule"], who), "why": _checked_text(rule["why"], who, 300)}
        for rule in _rows(given.get("never"), f"{who}, never,", ("rule", "why"), most=8)
    ]
    require = [
        _requirement(rule, who)
        for rule in _rows(given.get("require"), f"{who}, require,", ("id", "text"), ("any", "made", "contains"), most=4)
    ]
    if len({rule["id"] for rule in require}) < len(require):
        raise ConfigError(f"{who} need a different id for each requirement.")
    return {"never": never, "require": require} if never or require else None


def _requirement(rule: Mapping[str, Any], who: str) -> dict[str, Any]:
    if not isinstance(rule["id"], str) or len(rule["id"]) > 200 or not _NAME.fullmatch(rule["id"]):
        raise ConfigError(f"{who} need ids of lower-case letters, digits and hyphens.")
    if ("any" in rule) == ("made" in rule):
        raise ConfigError(f"{who} need either any or made in a requirement.")
    found: dict[str, Any] = {"id": rule["id"]}
    if "any" in rule:
        patterns = [rule["any"]] if isinstance(rule["any"], str) else rule["any"]
        if not isinstance(patterns, list | tuple) or not patterns:
            raise ConfigError(f"{who} need any as a list of rules such as python(fn:NAME).")
        found["any"] = [_pattern(pattern, who, require=True) for pattern in patterns]
    else:
        made = _checked_text(rule["made"], who, 200)
        kind, _, glob = made.partition(":")
        if made != "plot" and (kind != "file" or not glob or re.search(r"^[~/]|^\w:|\\|(^|/)\.\.(/|$)", glob)):
            raise ConfigError(f'{who} need made as "plot" or "file:<glob inside the project>".')
        found["made"] = made
    if "contains" in rule:
        found["contains"] = _checked_text(rule["contains"], who, 100)
    return {**found, "text": _checked_text(rule["text"], who, 500)}


def _pattern(given: Any, who: str, *, require: bool = False) -> str:
    """A permission rule. One that is required must not lead the agent to delete, start programs or run text as code."""
    text = _checked_text(given, who, 200).strip()
    try:
        rule = _gate.Rule(text, "deny")
    except ConfigError:
        rule = None
    if rule is None or text.startswith("level"):
        raise ConfigError(f"{who} {RULE_TEXT.format(text)}.")
    if require:
        kinds = _gate.table()["kinds"]
        risky = [_gate.Row(3, kind, names=(name,)) for name, kind in kinds.items() if kind in _DANGEROUS]
        risky += [_gate.Row(4, kind) for kind in ("secret", "clear", "exit", "stdin")]
        if not text.startswith("python(") or any(rule.matches(row, None) for row in risky):
            raise ConfigError(
                f"{who} require {text}, but a requirement can only be python(fn:NAME) or python(category:NAME) "
                "that deletes nothing and starts no program."
            )
    return text


def _checked_skills(given: Any, who: str) -> list[dict[str, str]]:
    found = []
    for skill in _rows(given, who, ("name", "description", "text")):
        if not isinstance(skill["name"], str) or not _NAME.fullmatch(skill["name"]) or len(skill["name"]) > 64:
            raise ConfigError(f"{who} need names of lower-case letters, digits and hyphens.")
        description = _checked_text(skill["description"], who, 1024)
        found.append(
            {"name": skill["name"], "description": description, "text": _checked_text(skill["text"], who, 65_536)}
        )
    if len({skill["name"] for skill in found}) < len(found):
        raise ConfigError(f"{who} need different names.")
    if sum(len(text.encode()) for skill in found for text in skill.values()) > 65_536:
        raise ConfigError(f"{who} are longer than 64 KiB together.")
    return found


def _checked_review(given: Any, who: str) -> dict[str, Any] | None:
    review = {"text": given} if isinstance(given, str) else given or {"text": ""}
    if not isinstance(review, Mapping) or "text" not in review or review.keys() - {"text", "rounds"}:
        raise ConfigError(f"{who} is a text, or a dict of text and rounds.")
    text, rounds = _checked_text(review["text"], who, 2000), review.get("rounds", 1)
    if type(rounds) is not int or not 0 <= rounds <= 2:
        raise ConfigError(f"{who} needs rounds of 0, 1 or 2.")
    return {"text": text, "rounds": rounds} if text.strip() and rounds else None


def _rows(given: Any, who: str, needed: tuple[str, ...], may: tuple[str, ...] = (), *, most: int = 1000) -> list[Any]:
    """A list of dicts with these fields. A field of None counts as left out."""
    if not isinstance(given or [], list | tuple) or len(given or []) > most:
        raise ConfigError(f"{who} need a list" + (f" of at most {most}." if most < 1000 else "."))
    rows = []
    for row in given or []:
        row = {key: value for key, value in row.items() if value is not None} if isinstance(row, Mapping) else {}
        if set(needed) - row.keys() or row.keys() - {*needed, *may}:
            more = f", and may have {', '.join(may)}" if may else ""
            raise ConfigError(f"{who} need dicts with {', '.join(needed)}{more}.")
        rows.append(row)
    return rows


def _checked_text(given: Any, who: str, most: int) -> str:
    """A text that a person can review: nothing hidden in it, and nothing that passes for a message of pyptr."""
    from ._loop import EXTENSION_TEXT, STEER_TEXT

    if not isinstance(given, str):
        raise ConfigError(f"{who} must be text, not {type(given).__name__}.")
    if len(given) > most:
        raise ConfigError(f"{who} is longer than {most:,} characters.")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in set(given) - {"\n", "\t"}):
        raise ConfigError(f"{who} contains control, bidirectional or zero-width characters.")
    if tag := _TAG.search(given):
        raise ConfigError(f"{who} contains {tag[0]}>, a tag that pyptr itself uses.")
    messages = (STEER_TEXT.partition("{")[0], EXTENSION_TEXT.partition("{}")[2].partition("{")[0])
    if any(message.strip().lower() in given.lower() for message in messages):
        raise ConfigError(f"{who} imitates pyptr's wording for a message from the user or an extension.")
    return redact(given)


def _plain(x: Any) -> bool:
    """Whether a file can hold it."""
    if isinstance(x, Mapping):
        return all(isinstance(key, str) and _plain(value) for key, value in x.items())
    return all(map(_plain, x)) if isinstance(x, list | tuple) else type(x) in (str, int, float, bool, type(None))


def _copied(args: Mapping[str, Any]) -> dict[str, Any]:
    return {key: copy.deepcopy(value) if _plain(value) else value for key, value in args.items()}


def label(x: Any) -> str:
    """A fixed argument in one line, without secrets."""
    name = getattr(x, "__qualname__", None) or getattr(x, "name", None) or type(x).__name__
    return _text.middle(redact(repr(x) if _plain(x) else f"<{name}>"), 40)[0]


def _named(x: Any) -> Any:
    """What stands for a fixed argument in the id: plain values, and of others the name, also inside a container."""
    if _plain(x):
        return x
    if isinstance(x, Mapping):
        return {str(key): _named(value) for key, value in x.items()}
    if isinstance(x, list | tuple):
        return [_named(value) for value in x]
    if isinstance(x, set | frozenset):
        return sorted(json.dumps(_named(value), sort_keys=True) for value in x)
    return re.sub(r" at 0x\w+", "", repr(x)) if typing.get_origin(x) else label(x)


def checked_args(given: Mapping[str, Any]) -> dict[str, Any]:
    for name in given:
        if name not in _FIXED:
            near = _text.closest(name, _FIXED)
            raise TypeError(
                f"A harness fixes options of peter() other than the prompt and the session, not {name!r}."
                + (f" Did you mean {near!r}?" if near else "")
            )
    return dict(given)


def merged(fixed: Mapping[str, Any], given: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments of a call over the fixed ones. Tools, skills and plugins add up; None drops a fixed value."""
    both = {**fixed, **given}
    for key in _LISTS:
        if fixed.get(key) is not None and given.get(key) is not None:
            both[key] = [*_listed(fixed[key]), *_listed(given[key])]
    return {key: value for key, value in both.items() if value is not None}


def _listed(x: Any) -> list[Any]:
    return list(x) if isinstance(x, list | tuple | set) else [x]


# ---------------------------------------------------------------- the harness


class Harness:
    """`peter` with fixed arguments, your rules and coaching. `tailor()` and `coach()` return one; call it like `peter`.

    It is read-only: `tailor(h, ...)` makes a new one.

    Attributes:
        id: Twelve characters that stand for its content.
        args: The fixed arguments.
        rules: Your rules: a dict of `never` and `require`, or None.
        coaching: A dict of `note`, `skills`, `review` and `rules`.
        history: One dict for each time it was coached: what was tried, the scores, what was decided and why.

    Examples:
        >>> careful = pyptr.tailor(mode="manual", note="Report units.")
        >>> careful("Describe cars", cars).text
    """

    id: str
    _args: dict[str, Any]
    _rules: dict[str, Any] | None
    _coaching: dict[str, Any]
    _history: list[dict[str, Any]]
    _deny: list[_gate.Rule]
    _require: list[dict[str, Any]]

    def __init__(
        self,
        args: Mapping[str, Any],
        rules: dict[str, Any] | None,
        coaching: dict[str, Any],
        history: Iterable[dict[str, Any]] = (),
    ) -> None:
        content = json.dumps([_named(args), rules, coaching], sort_keys=True)
        parts = [part or {} for part in (rules, coaching["rules"])]
        deny = [
            _deny_rule(rule["rule"], f"{mark}{rule['why']})")
            for part, mark in zip(parts, (" (", _COACHED), strict=True)
            for rule in part.get("never", ())
        ]
        vars(self).update(  # it cannot be changed in the usual way
            id=hashlib.sha256(content.encode()).hexdigest()[:12],
            _args=_copied(args),
            _rules=rules,
            _coaching=coaching,
            _history=list(history),
            _deny=deny,
            _require=[rule for part in parts for rule in part.get("require", ())],
        )

    @property
    def args(self) -> dict[str, Any]:
        """A copy of the fixed arguments."""
        return _copied(self._args)

    @property
    def rules(self) -> dict[str, Any] | None:
        """A copy of your rules, `never` and `require`, or None."""
        return copy.deepcopy(self._rules)

    @property
    def coaching(self) -> dict[str, Any]:
        """A copy of the coaching: `note`, `skills`, `review` and `rules`."""
        return copy.deepcopy(self._coaching)

    @property
    def history(self) -> list[dict[str, Any]]:
        """A copy of what `coach()` did, one entry per round: the decision, the reason and the runs."""
        return copy.deepcopy(self._history)

    def __setattr__(self, name: str, value: Any = None) -> None:
        raise AttributeError("A harness is read-only. Make a new one: pyptr.tailor(h, ...).")

    __delattr__ = __setattr__

    def __reduce__(self) -> tuple[Any, ...]:  # to copy it, or send it to another process
        return Harness, (self._args, self._rules, self._coaching, self._history)

    def __repr__(self) -> str:
        coaching, rules = self._coaching, self._rules
        review = coaching["review"]
        parts = [
            *([f"note of {len(coaching['note'])} characters"] if coaching["note"] else []),
            *([f"skills {', '.join(skill['name'] for skill in coaching['skills'])}"] if coaching["skills"] else []),
            *([f"review {'once' if review['rounds'] == 1 else 'twice'}"] if review else []),
            *([f"rules: {_count(coaching['rules'])}"] if coaching["rules"] else []),
        ]
        lines = [
            f"<Harness {self.id}>",
            f"fixed: {', '.join(f'{key}={label(value)}' for key, value in self._args.items()) or 'none'}",
            f"your rules: {_count(rules) if rules else 'none'}",
            f"coaching: {'; '.join(parts) or 'none'}",
        ]
        if self._history:
            last = self._history[-1]
            how = label(f"{last.get('decision')}: {last.get('reason')}")
            lines.append(f"coached: {len(self._history)} time(s), last {how}")
        return "\n".join(lines)

    # ---- calling it

    def __call__(self, /, prompt: Any = None, *data: Any, **options: Any) -> Any:
        """Do what `peter()` does, with the fixed arguments added. An argument of the call wins over a fixed one.

        Args:
            prompt: What to do.
            *data: Objects the model should look at.
            **options: Options of `peter()`, and objects by name. `tools`, `skills` and `plugins` add to the fixed ones.

        Returns:
            The session, or for a System 1 model the answers.

        Raises:
            PyptrError: As with `peter()`.
        """
        return self._call(prompt, data, options).run()

    def stream(self, /, prompt: Any, *data: Any, **options: Any) -> Iterator[Event]:
        """Like `peter.stream()`: the events while the run goes on."""
        return self._call(prompt, data, options).events()

    def aio(self, /, prompt: Any, *data: Any, **options: Any) -> Coroutine[Any, Any, Any]:
        """Like `peter.aio()`: for `await`."""
        return self._call(prompt, data, options).aio()

    def _call(self, prompt: Any, data: tuple[Any, ...], options: Mapping[str, Any]) -> Call:
        named = split(options)[0]
        given = merged(self._args, {key: value for key, value in options.items() if key not in named})
        session = prompt if isinstance(prompt, Session) else given.get("session")
        ours = session is not None and getattr(session.settings.get("harness"), "id", "") == self.id
        if ours:
            given.pop("system", None)  # the session has it
        call = Call(prompt, data, named, {**given, "harness": self})
        if session is not None and not ours:
            session.check_free()
            session.state.get("prompt", {}).pop("system", None)  # it is written again, with this coaching
        install()
        return call

    # ---- files

    def save(self, path: str | os.PathLike[str]) -> Path:
        """Write the harness to one YAML file that people can read. `tailor(path)` loads it.

        Args:
            path: The file, such as "survey.harness.yaml".

        Returns:
            The path.

        Raises:
            ConfigError: A fixed argument is an object, such as a function, that a file cannot hold.
        """
        if objects := [name for name, value in self._args.items() if not _plain(value)]:
            raise ConfigError(
                f"A file cannot hold {', '.join(objects)}: it is not text, a number or a list of them.",
                hint=f"Save it without: pyptr.tailor(h, {objects[0]}=None).save(...), and give it again after loading.",
            )
        from . import __version__

        parts = {"args": self._args, "rules": self._rules, "coaching": self._coaching, "history": self._history}
        path = Path(path).expanduser()
        text = as_yaml(_store.clean({"pyptr": __version__, **{key: part for key, part in parts.items() if part}}))
        _config.write_file(path, text)
        _saved.add(text)
        return path


def _deny_rule(pattern: str, why: str) -> _gate.Rule:
    """A deny rule that also says why, since the gate puts its text in the refusal."""
    rule = _gate.Rule(pattern, "deny", "harness")
    object.__setattr__(rule, "text", pattern + why)
    return rule


def _count(rules: Mapping[str, Any]) -> str:
    return f"{len(rules['never'])} never, {len(rules['require'])} require"


def as_yaml(data: Any) -> str:
    import yaml

    class Dumper(yaml.SafeDumper):
        def ignore_aliases(self, data: Any) -> bool:
            return True

    def text(dumper: Any, value: str) -> Any:
        style = '"' if "\x85" in value else "|" if "\n" in value else None  # YAML reads a bare \x85 as \n
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)

    Dumper.add_representer(str, text)
    return yaml.dump(data, Dumper=Dumper, allow_unicode=True, sort_keys=False, width=100)


def _load(path: Path) -> Harness:
    import yaml

    from . import __version__

    path = path.expanduser().resolve()
    try:
        with open(path, encoding="utf-8") as file:
            text = file.read(FILE_BYTES + 1)
        root = _config.project_root(path.parent)
        project = root and any((root / mark).exists() for mark in (".pyptr", ".git", "pyproject.toml"))
        if project and text not in _saved and not _config.trusted(root):
            raise ConfigError(UNTRUSTED_TEXT.format(path), hint=f'If you trust it: pyptr.trust("{root}")')
        # an alias can make a small file endless, and `save()` writes none
        ours = len(text) <= FILE_BYTES and not any(isinstance(event, yaml.AliasEvent) for event in yaml.parse(text))
        given = yaml.safe_load(text) if ours else None
    except (yaml.YAMLError, ValueError, RecursionError) as error:
        raise ConfigError(f"{path} is not a harness file: {type(error).__name__}.") from None
    if not isinstance(given, dict) or "pyptr" not in given:
        raise ConfigError(f"{path} is not a harness file.")
    parts = ("args", "rules", "coaching", "history")
    if unknown := sorted(map(str, given.keys() - {"pyptr", *parts})):
        raise ConfigError(
            f"{path} has parts that pyptr {__version__} does not know: {', '.join(unknown)[:200]}.",
            hint=f"It was written by pyptr {str(given['pyptr'])[:20]}. Update pyptr if that is newer, or correct "
            "the names.",
        )
    args, rules, coaching, history = (given.get(part) for part in parts)
    if not isinstance(args or {}, dict) or not (_plain([args, history]) and isinstance(history or [], list)):
        raise ConfigError(f"{path} is not a harness file: args or history are not plain data.")
    if not all(isinstance(entry, dict) for entry in history or []):
        raise ConfigError(f"{path} is not a harness file: history is not a list of dicts.")
    return Harness(checked_args(args or {}), checked_rules(rules), checked_coaching(coaching or {}), history or [])


def made(x: Any) -> Harness:
    """The harness that `x` is, holds or stands for: `peter`, a harness, or the path of its file."""
    if isinstance(x, Harness):
        return x
    if isinstance(x, Peter):
        return Harness({}, None, EMPTY)
    if isinstance(x, str | os.PathLike):
        return _load(Path(x))
    raise TypeError(f"A harness starts from peter, another harness or its file, not from {type(x).__name__}.")


def tailor(
    x: Any = peter,
    *,
    rules: Mapping[str, Any] | None = None,
    note: str | None = None,
    skills: Any = None,
    review: str | Mapping[str, Any] | None = None,
    coaching: Mapping[str, Any] | None = None,
    dir: str | os.PathLike[str] | None = None,
    **fixed: Any,
) -> Harness:
    """Build a harness: `peter` with fixed arguments, your own hard rules and coaching. No model is called.

    What is not given stays as it is in `x`. Rules and coaching never loosen a permission check.

    Args:
        x: `peter`, a harness, or the path of a harness file.
        rules: Your rules, in place of those of `x`; `{}` drops them. `{"never": [{"rule": "write(data/raw/**)",
            "why": "..."}]}` refuses in every mode, also in sub-agents. `{"require": [{"id": "plot", "made": "plot",
            "text": "Plot the fit."}]}` sends the text when the agent is about to finish without it. A requirement has
            `any`, a list of rules such as `python(fn:describe)`, or `made`, which is `plot` or `file:<glob>`, and may
            have `contains`, a text that the code must hold.
        note: Guidance added to the system prompt. "" drops it.
        skills: Guides for the agent, each a dict of `name`, `description` and `text`, in place of those of `x`; it
            reads one when it needs it. A name is a skill that you have installed, as in `peter(skills=)`. `[]` drops all.
        review: A text that is sent when the agent is about to finish, or a dict of `text` and `rounds` (1 or 2).
        coaching: A dict of `note`, `skills`, `review` and `rules`, in place of the whole coaching of `x`.
        dir: A folder to save it in as well, as `harness.yaml`.
        **fixed: Options of `peter()` for every call, such as `mode`, `model` or `tools`. None drops one.

    Returns:
        The harness. Call it like `peter`; `h.save(path)` writes it to a file.

    Raises:
        ConfigError: The rules or the coaching are not valid, or the file is one of a project that is not trusted.
        TypeError: An option does not exist or cannot be fixed.

    Examples:
        >>> h = pyptr.tailor(mode="auto", note="Report units.")
        >>> raw = {"rule": "write(data/raw/**)", "why": "Raw data stays as it is."}
        >>> h = pyptr.tailor(h, rules={"never": [raw]})
        >>> h("Describe cars", cars)
    """
    from ._tools import gated

    def make() -> Harness:
        base = made(x)
        parts = checked_coaching(base._coaching if coaching is None else coaching)
        given = [] if skills is None else _listed(skills)
        guides = [skill for skill in given if isinstance(skill, Mapping)]
        names = [skill for skill in given if not isinstance(skill, Mapping)]
        if names or skills == []:
            fixed["skills"] = names or None
        change = {
            "note": note,
            "review": review,
            "skills": None if skills is None or (names and not guides) else guides,
        }
        if change := {key: value for key, value in change.items() if value is not None}:
            parts = checked_coaching(parts | change)
        own = base._rules if rules is None else checked_rules(rules)
        found = Harness(merged(base._args, checked_args(fixed)), own, parts, base._history)
        warn(found)
        if dir is not None:
            found.save(Path(dir) / "harness.yaml")
        return found

    return gated("tailor", {"x": x, **fixed}, make, level=4, summary="make a harness for peter")


def warn(harness: Harness) -> None:
    """Tell the person which fixed arguments they may not expect in a harness that somebody gave them."""
    args = harness._args
    shown = [
        f"  {key} = {label(value)}"
        for key, value in args.items()
        if key in ("plugins", "system") or (key, value) == ("mode", "yolo") or not _plain(value)
    ]
    if shown:
        tell("\n".join([LOADS_TEXT, *shown]))


def tell(text: str) -> None:
    """Show a line where a run that starts here would show its own."""
    from . import _ui

    _ui.pick(None).emit(Event("notice", data={"text": redact(text), "level": "info"}))


# ---------------------------------------------------------------- in the sessions


def install() -> None:
    """Have the sessions of harnesses follow their rules and coaching. For other sessions this does nothing."""
    with _lane.person():  # these are pyptr's own, also when code of the model calls a harness
        _registry.hook("run_start", _begin)
        _registry.hook("tool_start", _before)
        _registry.hook("tool_end", _after)
        _registry.hook("turn_end", _finish)
        _registry.hook("run_end", _end)
        _registry.prompt_block("coaching", _guidance, when="system")


def _session(event: Event) -> tuple[Session | None, Harness | None]:
    session = _store.live.get(event.session)
    return session, None if session is None else _of(session)


def _of(session: Session) -> Harness | None:
    """The harness of a session. The members of a team do the task of the call, so they have that of the team."""
    if session.parent is not None and session.parent.kind == "team":
        session = session.parent
    return session.settings.get("harness")


def _guidance(session: Any) -> str | None:
    """The note, and where the guides are."""
    harness = _of(session)
    if harness is None or not (harness._coaching["note"] or harness._coaching["skills"]):
        return None
    lines = [NOTE_TEXT, *filter(None, [harness._coaching["note"]])]
    if skills := harness._coaching["skills"]:
        folder = _guides(json.dumps(skills))
        lines += [GUIDES_TEXT, *(f"- {s['name']}: {s['description']} ({folder / s['name']}.md)" for s in skills)]
    return "\n".join(lines)


@functools.cache
def _scratch() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="pyptr-guides-", ignore_cleanup_errors=True)


@functools.lru_cache(maxsize=32)
def _guides(skills: str) -> Path:
    """The folder with these guides as files, until Python ends."""
    folder = Path(tempfile.mkdtemp(dir=_scratch().name))
    for skill in json.loads(skills):
        (folder / f"{skill['name']}.md").write_text(skill["text"], encoding="utf-8")
    return folder


def _denied(session: Session | None) -> Iterator[_gate.Rule]:
    """The never-rules for a session: those of its harness, and of the sessions that started it."""
    while session is not None:
        if harness := session.settings.get("harness"):
            yield from harness._deny
        session = session.parent


def _begin(event: Event) -> None:
    session, harness = _session(event)
    if session is None or session._run is None:
        return
    session._run.guard.rules += _denied(session)
    if harness:
        old = session.state.get("harness", {})
        if old.get("id") != harness.id:
            session.append({"type": "harness", "value": harness.id})
        elif not session._queue:  # a run that was paused goes on
            return
        state = {"id": harness.id, "since": int(time.time()), "calls": {}, "met": set()}
        session.state["harness"] = state | {"sent": 0, "refused": False, "unmet": []}


def _before(event: Event) -> dict[str, Any] | None:
    """The gate sees what may do harm. A rule can also name a function that only reads, so those are looked at here."""
    session, harness = _session(event)
    if session is None or session._run is None:
        return None
    if harness and "/" not in event.id:  # not a call by the code of another
        session.state["harness"]["calls"][event.id] = event.args
    named = [rule for rule in _denied(session) if rule.text.startswith("python(fn:")]
    if named and event.name == "python":
        for row in _called(event.args["code"], session):
            for rule in named:
                if rule.matches(row, session._run.guard.root):
                    return {"decision": "block", "reason": f"your rule {rule.text} refuses it"}
    return None


def _called(code: str, session: Session) -> list[_gate.Row]:
    """Every function that code calls, by its full name, and what the gate says about the code."""
    guard = session._run.guard  # type: ignore[union-attr]
    reading, tree = _gate.read_code(code, guard, session.ns), _gate.parse(code)
    if reading is None or tree is None:
        return []
    names = [reading._name(node.func)[0] for node in ast.walk(tree) if isinstance(node, ast.Call)]
    return [*reading.rows, *(_gate.Row(0, "call", names=(name,)) for name in names if name)]


def _after(event: Event) -> None:
    """Note which requirements a call has met. A refusal by a person, the mode or their rules ends the reminders."""
    session, harness = _session(event)
    if session is None or harness is None:
        return
    state, result = session.state["harness"], event.result
    args = state["calls"].pop(event.id, None)
    if event.refused:
        state["refused"] |= _COACHED not in result.text
    elif args is not None and not result.is_error:
        met = (n for n, rule in enumerate(harness._require) if _meets(rule, event.name, args, result, session))
        state["met"].update(met)


def _meets(rule: Mapping[str, Any], name: str, args: Mapping[str, Any], result: ToolResult, session: Session) -> bool:
    if rule.get("contains", "") not in "\n".join(map(str, args.values())):
        return False
    if "made" in rule:  # a file is looked for at the end
        return rule["made"] != "plot" or bool(getattr(result.value, "images", None))
    if name != "python":
        return False
    rules = [_gate.Rule(pattern, "allow") for pattern in rule["any"]]
    return any(wanted.matches(row, None) for row in _called(args["code"], session) for wanted in rules)


def _unmet(session: Session, harness: Harness) -> list[dict[str, Any]]:
    state = session.state["harness"]
    return [
        rule
        for n, rule in enumerate(harness._require)
        if n not in state["met"]
        or (rule.get("made", "").startswith("file:") and not _written(rule["made"][5:], state["since"]))
    ]


def _written(glob: str, since: float) -> bool:
    """Whether a file of the project that fits was written since then. In a huge folder only a part is looked at."""
    root = os.path.realpath(_config.project_root() or ".")
    wanted, seen = _gate.Rule(f"write({glob})", "allow"), 0
    top = os.path.normpath(os.path.join(root, os.path.dirname(re.split(r"[*?]", glob)[0])))
    for folder, folders, names in os.walk(top):
        folders[:] = [name for name in folders if name not in _NOT_MADE]
        seen += len(names) + 1
        for path in (os.path.join(folder, name) for name in names):
            fits = wanted.matches(_gate.Row(0, "write", path), Path(root)) and os.path.isfile(path)
            if fits and os.path.getmtime(path) >= since:
                return True
        if seen > _LOOKED_AT:
            break
    return False


def _finish(event: Event) -> None:
    """The agent is about to finish: name what is missing and ask for the review, twice at most in one run."""
    session, harness = _session(event)
    if session is None or harness is None or session._run is None:
        return
    state, run, review = session.state["harness"], session._run, harness._coaching["review"]
    last = session.messages[-1]
    if not is_answer(last) or last.stop_reason != "stop" or session._queue:
        return
    if state["sent"] >= FOLLOW_UPS or state["refused"] or "returns" in session.settings or run.turn >= run.most:
        return
    texts = [rule["text"] for rule in _unmet(session, harness)]
    texts += [review["text"]] if review and state["sent"] < review["rounds"] else []
    try:
        run._check()  # with a budget that is used up, one more request would turn an answer into a failure
    except Exception:
        return
    if texts:
        state["sent"] += 1
        session.put(Input("extension", "\n\n".join(texts), name="harness"))


def _end(event: Event) -> None:
    session, harness = _session(event)
    if session is None or harness is None:
        return
    unmet = session.state["harness"]["unmet"] = [rule["id"] for rule in _unmet(session, harness)]
    if unmet and event.status == "done":
        session.append({"type": "unmet", "value": unmet})
        session.emit("notice", text=UNMET_TEXT.format(", ".join(unmet)), level="warn")
