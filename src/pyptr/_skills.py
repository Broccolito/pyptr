"""Skills and prompt templates: Markdown files with front matter, and the places where such files are found."""

from __future__ import annotations

import operator
import os
import re
import time
from collections import deque
from collections.abc import Iterable, Iterator
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from . import _config, _registry, _text
from ._errors import ConfigError
from ._gate import secret_file
from ._lane import in_agent, person
from ._text import Listing

if TYPE_CHECKING:
    from ._session import Session

FILE_BYTES = 1_000_000  # of a Markdown file; a larger one is no skill
HEAD_CHARS = 16_384  # of its front matter
DESCRIPTION_CHARS = 1024
LINE_CHARS = 160  # of a description in the prompt
PINNED_TOKENS = 10_000  # of the skills that a call loads
SKILL_TOKENS = 5000  # of one of them

CATALOG_TEXT = (
    "Skills hold specialized instructions. When a task matches a skill's description, read its SKILL.md with the read "
    "tool before starting; paths inside it are relative to the skill (read skill:<name>/<path>)."
)
MORE_TEXT = '({} more skills: peter.search("words") finds them)'
FILES_TEXT = "Files of this skill: read skill:{}/<path>."
CUT_TEXT = "[... the rest is left out: read skill:{}/SKILL.md]"
UNTRUSTED_TEXT = "Files of this project are used only when it is trusted: pyptr.trust()."
EXPLAIN_TEXT = (
    "Explain ${ARGUMENTS:-the last code or answer of this session} for someone who knows Python but not this project. "
    "Inspect it in the live session first (type(), .shape, .head(), peter.describe()) instead of guessing, keep the "
    "explanation short, and point out anything surprising or risky."
)
REVIEW_TEXT = (
    "Review ${1:-the last code or answer of this session} for ${2:-correctness, statistical validity and "
    "reproducibility}. Read the code and inspect the objects it uses in the live session before judging; change "
    "nothing. List the problems in order of importance, each with the line or object it concerns and a concrete fix, "
    "then say briefly what you checked and found sound."
)

_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
_SKIPPED = {"node_modules", "__pycache__", "venv", "site-packages", "renv"}
_used: dict[str, float] = {}  # when a skill was last read or loaded


# ---------------------------------------------------------------- files with front matter


class Page(NamedTuple):
    """A Markdown file: its front matter, the text after it, and why the front matter cannot be used."""

    meta: dict[str, Any]
    body: str
    problem: str | None = None

    def word(self, *keys: str) -> str:
        """The text under the first of these keys that has one."""
        found = (self.meta.get(key) for key in keys)
        return next((value.strip() for value in found if isinstance(value, str) and value.strip()), "")


def words(value: Any) -> list[str] | None:
    """A list in front matter, also when it is written as `a, b`. None for anything else."""
    if isinstance(value, str):
        return [word for word in re.split(r"[,\s]+", value) if word]
    if isinstance(value, list) and all(isinstance(word, str) for word in value):
        return [word.strip() for word in value if word.strip()]
    return None


def page(path: Path) -> Page:
    """Read a Markdown file. It never raises: a file that cannot be read has a `problem`."""
    try:
        found = os.stat(path)
        if found.st_size > FILE_BYTES:
            return Page({}, "", "it is over 1 MB")
        return _page(str(path), found.st_mtime_ns, found.st_size)
    except (OSError, ValueError) as error:
        return Page({}, "", f"it cannot be read: {error}")


@lru_cache(maxsize=1000)
def _page(path: str, changed: int, size: int) -> Page:
    """The file, read again only when its time or size is another one."""
    return parse(Path(path).read_text(encoding="utf-8-sig", errors="replace"))


def parse(text: str) -> Page:
    """Separate the front matter from the text. Values stay texts, as they are written."""
    lines = text.split("\n")
    ends = (n for n, line in enumerate(lines) if n and line.rstrip() == "---")
    if not lines or lines[0].rstrip() != "---" or not (end := next(ends, 0)):
        return Page({}, text.strip())
    head, body = "\n".join(lines[1:end]), "\n".join(lines[end + 1 :]).strip()
    if len(head) > HEAD_CHARS:
        return Page({}, body, "its front matter is over 16 KB")
    if head.count("[") + head.count("{") > 500:  # nested ones take the parser half a minute
        return Page({}, body, "its front matter is not valid YAML: too many brackets")
    import yaml

    # `description: Use it: always` is not YAML, but common
    quoted = re.sub(
        r"^([\w-]+):[ \t]+([^\"'|>\[{ \t].*:.*)$",
        lambda found: f"{found[1]}: '{found[2].rstrip().replace(chr(39), chr(39) * 2)}'",
        head,
        flags=re.MULTILINE,
    )
    problem = None
    for source in (head, quoted):
        try:
            if source.count("*") + source.count("!") > 4:  # the marks of aliases and tags, also found in plain text
                marks = [token for token in yaml.scan(source) if isinstance(token, yaml.AliasToken | yaml.TagToken)]
                if len(marks) > 4:  # nothing here needs them, and nested ones can grow without end
                    return Page({}, body, "its front matter has too many aliases or tags")
            meta = yaml.load(source, Loader=yaml.BaseLoader)
            return Page(meta if isinstance(meta, dict) else {}, body)
        except (yaml.YAMLError, RecursionError, ValueError) as error:
            problem = problem or f"its front matter is not valid YAML: {' '.join(str(error).split())[:200]}"
    return Page({}, body, problem)


# ---------------------------------------------------------------- places


class Place(NamedTuple):
    """A folder to look in, or a file."""

    path: Path
    source: str  # project, user, plugin:<name>, builtin
    usable: bool = True  # False in a project that is not trusted
    prefix: str = ""  # of the names of templates


def places(kind: str) -> Iterator[Place]:
    """Where "skills", "agents" or "prompts" are found. What comes first wins.

    That is the project, from the working directory up, then the person's folders, plugins, and what pyptr brings.
    """
    from . import _plugins

    homes = (".agents", ".claude", ".codex") if kind != "prompts" else ()
    root = _config.project_root()
    trusted = root is not None and _config.trusted(root)
    source = "project" if trusted else "project (untrusted)"
    if root is not None:
        here = Path.cwd()
        for folder in [x for x in (here, *here.parents) if x.is_relative_to(root)] or [root]:
            for name in (".pyptr", *homes):
                yield Place(folder / name / kind, source, trusted)
    paths = [Path(os.path.expanduser(path)) for path in (_config.get("skills.paths") if kind == "skills" else ())]
    for path in paths:
        if not path.is_absolute() and root is not None:
            yield Place(root / path, source, trusted)
    yield Place(_config.home() / kind, "user")
    yield from (Place(_config.user_home() / name / kind, "user") for name in homes)
    yield from (Place(path, "user") for path in paths if path.is_absolute())
    yield from _plugins.folders(kind)
    if kind != "prompts":  # data/prompts holds pyptr's own texts
        yield Place(Path(__file__).parent / "data" / kind, "builtin")


def markdown(place: Place, *, deep: bool) -> list[Path]:
    """The Markdown files of a place by name, with those in subfolders when `deep`."""
    try:
        if os.path.isfile(place.path):
            return [place.path]
        return sorted(path for path in place.path.glob("**/*.md" if deep else "*.md") if os.path.isfile(path))
    except OSError:
        return []


# ---------------------------------------------------------------- skills


class Skill(NamedTuple):
    name: str
    description: str
    folder: Path
    source: str
    usable: bool
    visible: bool  # False: only a person loads it, with skills=


def _walk(top: Path) -> Iterator[tuple[Path, str]]:
    """The folders below `top`, itself included, that hold a SKILL.md, each with its real path."""
    waiting, seen = deque([(str(top), "", 0)]), set[str]()
    while waiting and len(seen) < 2000:
        folder, real, depth = waiting.popleft()
        with suppress(OSError, ValueError):
            real = real or os.path.realpath(folder)
            if real in seen:  # a link in a circle
                continue
            seen.add(real)
            if os.path.isfile(os.path.join(folder, "SKILL.md")):
                yield Path(folder), real
            elif depth < 4:
                with os.scandir(folder) as entries:
                    below = sorted((x for x in entries if os.path.isdir(x.path)), key=operator.attrgetter("name"))
                for x in below:
                    if not x.name.startswith(".") and x.name not in _SKIPPED:
                        linked = x.is_symlink() or x.is_junction()
                        waiting.append((x.path, "" if linked else os.path.join(real, x.name), depth + 1))


def _skill(folder: Path, place: Place) -> Skill | str:
    """The skill in a folder, or what is wrong with it."""
    found = page(folder / "SKILL.md")
    if found.problem:
        return found.problem
    if not (description := found.word("description")):
        return "it has no description"
    name = found.word("name") or folder.name
    if not _NAME.fullmatch(name):
        return f"{name!r} is no name for a skill: use lower-case letters, digits and -"
    if when := found.word("when_to_use", "when-to-use"):
        description = f"{description} {when}"
    visible = found.word("disable-model-invocation").lower() != "true"
    description = " ".join(description.split())[:DESCRIPTION_CHARS]
    return Skill(name, description, folder, place.source, place.usable, visible)


def _found() -> tuple[list[Skill], list[str]]:
    """The skills by name, and what is wrong with other SKILL.md files. One of an untrusted project hides none."""
    skills: dict[tuple[str, bool], Skill] = {}
    problems, seen = [], set[tuple[str, bool]]()
    for place in places("skills"):
        for folder, real in _walk(place.path):
            if (real, place.usable) in seen:
                continue
            seen.add((real, place.usable))
            skill = _skill(folder, place)
            if isinstance(skill, str):
                problems.append(f"Not used: {folder / 'SKILL.md'}: {skill}")
            else:
                skills.setdefault((skill.name, skill.usable), skill)
    return sorted(skills.values(), key=lambda skill: skill.name), problems


def _usable() -> dict[str, Skill]:
    return {skill.name: skill for skill in _found()[0] if skill.usable}


def skills() -> Listing:
    """List the skills: folders with a SKILL.md, which tell the model how to do one kind of work.

    They are found in `skills/` below `.pyptr`, `.agents`, `.claude` and `.codex`, in the project and in the home
    folder, in the folders of the setting `skills.paths`, in plugins and in pyptr. The model sees their descriptions
    and reads the one it needs; `peter(..., skills="name")` loads one at once. `allowed-tools` in a skill grants nothing.

    Returns:
        One dict per skill: `name`, `description`, `source`, `path`, `tokens`, and `visible` (the model is told about
        it). It prints as a table, with the files that were left out and why.

    Examples:
        >>> pyptr.skills()
    """
    found, problems = _found()
    if in_agent():  # the model gets only what it may use
        found = [skill for skill in found if skill.usable and skill.visible]
    rows = Listing()
    for skill in found:
        about = {"name": skill.name, "description": skill.description, "source": skill.source}
        size = _text.tokens(page(skill.folder / "SKILL.md").body)
        rows.append({**about, "path": str(skill.folder), "tokens": size, "visible": skill.visible and skill.usable})
    rows.footer = footer(problems, untrusted=not all(skill.usable for skill in found))
    return rows


def footer(problems: list[str], *, untrusted: bool) -> str:
    """What a listing says below its table."""
    return "\n".join([*([UNTRUSTED_TEXT] if untrusted else []), *problems])


def catalog(session: Session) -> str | None:
    """The block of the prompt that lists the skills, within the setting `skills.budget`.

    Over the budget, the skills used longest ago lose their descriptions first, then their lines.
    """
    shown = [skill for skill in _found()[0] if skill.usable and skill.visible]
    if not shown:
        return None
    lines = {}
    for skill in shown:
        text = skill.description
        text = text if len(text) <= LINE_CHARS else text[: LINE_CHARS - 3] + "..."
        lines[skill.name] = f"- {skill.name}: {text} [skill:{skill.name}/SKILL.md]"
    oldest_first = sorted(lines, key=lambda name: _used.get(name, 0.0))
    left = _config.get("skills.budget") - _text.tokens(CATALOG_TEXT) - sum(_text.tokens(x) + 1 for x in lines.values())
    if left < 0:
        left -= _text.tokens(MORE_TEXT)
    for name in oldest_first:
        if left < 0:
            short = f"- {name} [skill:{name}/SKILL.md]"
            left += _text.tokens(lines[name]) - _text.tokens(short)
            lines[name] = short
    for name in oldest_first:
        if left < 0:
            left += _text.tokens(lines.pop(name)) + 1
    more = [MORE_TEXT.format(len(shown) - len(lines))] if len(lines) < len(shown) else []
    return "\n".join([CATALOG_TEXT, *lines.values(), *more])


def resolve(ref: str) -> Path | None:
    """The file that `skill:<name>/<path>` stands for, or None. A file outside the skill, or one with keys, is none."""
    name, _, path = str(ref).removeprefix("skill:").partition("/")
    skill = _usable().get(name)
    if skill is None:
        return None
    try:
        folder = os.path.realpath(skill.folder)
        file = Path(os.path.realpath(os.path.join(folder, path or "SKILL.md")))
        if not file.is_relative_to(folder) or not os.path.isfile(file) or secret_file(os.path.relpath(file, folder)):
            return None
    except (OSError, ValueError):
        return None
    if file.name == "SKILL.md":
        _used[name] = time.monotonic()
    return file


# ---------------------------------------------------------------- skills= on a call


def names(given: Any) -> list[str]:
    """What `skills=` holds, as a list."""
    return [given] if isinstance(given, str) else list(given or ())


def pin(session: Session) -> None:
    """Check the skills that a call loads, and see to it that the next prompt has them.

    Raises:
        ConfigError: There is no such skill, or its project is not trusted.
    """
    if not (wanted := names(session.settings.get("skills"))):
        return
    found = _found()[0]
    usable = [skill.name for skill in found if skill.usable]
    for name in wanted:
        if name not in usable:
            known = any(skill.name == name for skill in found)
            hint = UNTRUSTED_TEXT if known else _in_failed(name) or near(name, usable)
            raise ConfigError(f'There is no skill "{name}".', hint=hint)
    with person():  # code of the model adds nothing, but may load a skill for its sub-agent
        _registry.prompt_block("skill_content", _pinned, when="turn")


def _in_failed(name: str) -> str | None:
    """A hint that names the plugin which has the skill and did not load."""
    from . import _plugins

    for plugin in _plugins.known():
        if plugin.error and not plugin.blocked and plugin.path:
            # one whose manifest cannot be used has no list of folders
            tops = [path for kind, path, _ in plugin.folders if kind == "skills"] or [plugin.path / "skills"]
            if any(folder.name == name for top in tops for folder, _ in _walk(top)):
                return f"The plugin {plugin.name} has it but did not load: {plugin.error}"
    return None


def near(name: str, options: Iterable[str]) -> str:
    """A hint that names the closest option, or all."""
    options = list(options)
    found = _text.closest(name, options)
    return f'Did you mean "{found}"?' if found else f"There are: {', '.join(options) or 'none'}."


def _pinned(session: Session) -> str | None:
    """The text of the skills that the session loads, each cut to as many lines as one of several may have."""
    from ._prompt import within

    wanted, usable = names(session.settings.get("skills")), _usable()
    parts = []
    for name in wanted:
        if skill := usable.get(name):
            _used[name] = time.monotonic()
            text = f"[skill: {name}]\n{page(skill.folder / 'SKILL.md').body}"
            budget = max(200, min(SKILL_TOKENS, PINNED_TOKENS // len(wanted)))
            if _text.tokens(text) > budget:
                text = "\n".join([*within(text.split("\n"), budget), CUT_TEXT.format(name)])
            parts.append(f"{text}\n\n{FILES_TEXT.format(name)}")
    return "\n\n".join(parts) or None


# ---------------------------------------------------------------- prompt templates


# The grammar of Pi (MIT license), https://github.com/badlogic/pi-mono, and Claude Code's $ARGUMENTS[N].
_SLOT = re.compile(
    r"\$\{(\d+|ARGUMENTS|@):-([^}]*)\}|\$\{@:(\d+)(?::(\d+))?\}|\$ARGUMENTS\[(\d+)\]|\$(ARGUMENTS|@|\d+)", re.ASCII
)
_QUOTED = re.compile(r"\"([^\"]*)\"?|'([^']*)'?|([^\s\"']+)", re.ASCII)
_WORD = re.compile(r"(?:\"[^\"]*\"?|'[^']*'?|[^\s\"'])+", re.ASCII)


class Template(NamedTuple):
    """A prompt that `/name arguments` sends in the console."""

    name: str
    description: str
    hint: str  # what the arguments are
    text: str
    source: str

    def expand(self, args: str = "") -> str:
        """The prompt with the arguments in their places. What an argument or a default holds is not expanded again.

        `$1` is the first argument, `$ARGUMENTS` or `$@` all of them, `${2:-text}` one with a default, `${@:2}` those
        from the second on, `${@:2:3}` three of these, and `$ARGUMENTS[0]` counts from 0. Quotes keep words together.
        """
        words = ["".join(map("".join, _QUOTED.findall(word))) for word in _WORD.findall(args)]
        words = [word for word in words if word]

        def number(digits: str) -> int:
            return int(digits[:9])

        def pick(key: str) -> str:
            if not key.isdigit():
                return " ".join(words)
            return words[n - 1] if 0 < (n := number(key)) <= len(words) else ""

        def fill(slot: re.Match[str]) -> str:
            with_default, default, start, length, index, plain = slot.groups()
            if with_default:
                return pick(with_default) or default
            if start:
                first = max(number(start), 1) - 1
                return " ".join(words[first : first + number(length) if length else None])
            return pick(str(number(index) + 1) if index else plain)

        return _SLOT.sub(fill, self.text)


def templates() -> dict[str, Template]:
    """The prompt templates by name: Markdown files in `.pyptr/prompts`, `~/.pyptr/prompts` and plugins."""
    found: dict[str, Template] = {}
    for place in places("prompts"):
        for path in markdown(place, deep=False) if place.usable else ():
            text, name = page(path), place.prefix + path.stem
            if text.problem or not text.body or re.search(r"\s", name):
                continue
            first = text.body.split("\n", 1)[0]
            about = text.word("description") or (first if len(first) <= 60 else first[:60] + "...")
            found.setdefault(name, Template(name, about, text.word("argument-hint"), text.body, place.source))
    for name, about, hint, body in (
        ("explain", "Explain an object, a function or a piece of code", "[object, function or file]", EXPLAIN_TEXT),
        ("review", "Review code or an analysis", "[file or object] [focus]", REVIEW_TEXT),
    ):
        found.setdefault(name, Template(name, about, hint, body, "builtin"))
    return found
