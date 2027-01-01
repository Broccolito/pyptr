"""What `peter.<name>` is: the helpers for the agent's code, which a person can call too."""

from __future__ import annotations

import functools
import glob
import inspect
import json
import keyword
import math
import numbers
import os
import re
import sys
import types
import typing
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import _config, _describe, _gate, _lane, _redact, _registry, _text, _workspace
from .._errors import PermissionDenied, PyptrError
from .._types import Image, Question, Tool, ToolResult
from . import _permit, active_run, files, gated, output, proc, read_file, saved
from .search import Lines, find, grep, ls

if TYPE_CHECKING:
    from .._loop import Run

SHEET = Path(__file__).parents[1] / "data" / "agent.md"  # what `peter.help()` shows
NO_FIGURE_TEXT = (
    "There is no open figure. Figures made in an earlier call are closed: show one by its name, or draw it again."
)
DATA_TEXT = """Data: what leaves this computer and is sent to a provider.

pyptr itself reports nothing to anyone.
A chat model gets your prompt and the conversation, the project's instruction files, the date, platform, working directory and packages, the names, types, sizes and some values of the objects in the session, what the code prints and the text of its errors, a number it returns with peter.ret(), the parts of files that are read, and figures. Whole objects are not sent, but whatever is printed is.
A System 1 model gets each input itself, such as the whole text or row.
An MCP server or a web service gets what the code sends it.

pyptr.prompt("...", x) shows what a call would send, without sending it. context="names" or context="none" says less about the objects. Known secrets are replaced by [secret:NAME]; a copy that code changed, such as a reversed one, is not recognized. A provider is used only after you agreed to it once. A model in Ollama keeps all of it on this computer, unless the provider's local_only was turned off.

Sessions are kept in .pyptr/sessions with the output that was printed, in plain text. record=False turns that off."""
SECURITY_TEXT = """Security: what the permission check does and does not cover. In this order:

{policy}

It prevents accidents and is not a sandbox. It does not see what compiled code does, such as a library that writes HDF5 or Parquet, nor what another program does once it runs, a second Python included. Run work you do not trust in a container.

pyptr.permissions() shows and changes the rules, pyptr.risk(code) judges a piece of code, session.rewind() takes back changes to objects and files."""
SETTINGS_TEXT = """Settings: those in force and where each comes from. A person changes one with pyptr.config(name=value), for good with scope="user" or scope="project"; a group takes a dict, as in undo={{"turns": 5}}.

{settings}"""
_TOPICS = {"data": DATA_TEXT, "security": SECURITY_TEXT, "settings": SETTINGS_TEXT}  # of `help`
# the public methods of Session
METHODS = ("stream", "aio", "step", "wait", "steer", "cancel", "fork", "rewind", "redo", "compact", "on")


# ---------------------------------------------------------------- results


class Page(str):
    """A text that prints as it is, also as the last value of a cell."""

    __slots__ = ()

    def __repr__(self) -> str:
        return str(self)


class FileResult(ToolResult):
    """What `read`, `edit` and `write` give back. Prints as the text; `value` is a file's text without notices."""

    __slots__ = ()

    def __str__(self) -> str:
        return self.text

    __repr__ = __str__

    def _repr_mimebundle_(self, include: Any = None, exclude: Any = None) -> dict[str, Any]:
        return {block.media_type: block.data for block in self.content if isinstance(block, Image)}


def _file_result(result: ToolResult) -> FileResult:
    if result.is_error:
        raise PyptrError(result.text)
    return FileResult(result.content, value=result.value, details=result.details)


class Found(Lines):
    """What `search` found: a list of calls, best first, each with one sentence."""

    empty = "Nothing found."


# ---------------------------------------------------------------- files


def read(path: str, *, offset: int | None = None, limit: int | None = None) -> FileResult:
    """Read a text file, an image, a notebook, or a file of a skill (`skill:<name>/<path>`).

    Args:
        path: The file.
        offset: First line, counted from 1.
        limit: Most lines to return. At most 2000 lines, 50 KB or 12,000 tokens come back in one call.

    Returns:
        A result that prints as the text, with a notice when there is more. `.value` is the text shown,
        without the notices and the last line break. To change a file use `peter.edit()`.

    Raises:
        PyptrError: The file cannot be read.

    Examples:
        >>> peter.read("analysis.py", offset=10, limit=5)
    """
    return _file_result(read_file(path, offset=offset, limit=limit))


def edit(path: str, edits: Sequence[dict[str, str]]) -> FileResult:
    """Replace pieces of a text file, all of them or none.

    Args:
        path: The file.
        edits: Dicts with `oldText`, which must occur once in the file, and `newText`. All are matched against the
            file as it was.

    Returns:
        A result that prints as one line. `.details["diff"]` is the change.

    Raises:
        PyptrError: A text was not found, occurs twice, or the file cannot be written. The file is unchanged.

    Examples:
        >>> peter.edit("model.py", [{"oldText": "lr = 0.1", "newText": "lr = 0.01"}])
    """
    return _file_result(saved(active_run(), "edit", path, lambda: files.edit(path, edits)))


def write(path: str, content: str) -> FileResult:
    """Write a text file, creating its folders.

    Args:
        path: The file.
        content: Its whole new content.

    Returns:
        A result that prints as one line.

    Raises:
        PyptrError: The file cannot be written.

    Examples:
        >>> peter.write("results/notes.md", "# Notes")
    """
    return _file_result(saved(active_run(), "write", path, lambda: files.write(path, content)))


# ---------------------------------------------------------------- objects


def describe(obj: Any, *, budget: int = 150) -> str:
    """A short text about any object: its type, size and content.

    Args:
        obj: The object.
        budget: Tokens, about.

    Examples:
        >>> peter.describe(df)
    """
    return Page(_describe.describe(obj, budget=budget))


def out(id: str) -> str:
    """The full text behind a shortened output.

    Args:
        id: The id in the notice of the shortened output.

    Raises:
        LookupError: Nothing is stored under this id.

    Examples:
        >>> peter.out("o1a2b3c4").splitlines()[200:260]
    """
    return Page(output.out(id))


def plot(figure: Any = None, path: str | os.PathLike[str] | None = None) -> Any:
    """The current matplotlib figure, to look at. As the last line of the code it is shown as an image.

    Args:
        figure: Another figure, or something drawn on one, such as axes. A number is a figure of the last call that
            made more than were attached: 4 is its fourth.
        path: Also save it to this file. One given by number is kept as a PNG or JPEG image and saved as that.

    Returns:
        The figure. For a number its image, or None outside a run.

    Raises:
        PyptrError: There is no open figure, or none with that number, or its image does not fit the file name.

    Examples:
        >>> peter.plot(path="volcano.png")
    """
    if isinstance(figure, numbers.Integral):
        return _stored(int(figure), path)
    if figure is None:
        pyplot = sys.modules.get("matplotlib.pyplot")
        if pyplot is None or not pyplot.get_fignums():
            raise PyptrError(NO_FIGURE_TEXT)
        figure = pyplot.gcf()
    figure = getattr(figure, "figure", figure)
    if path is not None:
        figure.savefig(files.resolve(path), bbox_inches="tight")
    return figure


def _stored(number: int, path: str | os.PathLike[str] | None) -> Image | None:
    run = active_run()
    if run is None:
        return None
    images = run.session.state.get("figures", [])
    if not 0 < number <= len(images):
        many = f"The last call with figures left out made {len(images)}." if images else "No figure was left out."
        raise PyptrError(f"There is no stored figure {number}. {many}")
    image = images[number - 1]
    if path is not None:
        ending = Path(path).suffix.lower().replace("jpg", "jpeg")
        if ending != (wanted := image.media_type.replace("image/", ".")):
            raise PyptrError(f"Figure {number} is kept as an image: save it as {wanted}, or draw it again.")
        files.resolve(path).write_bytes(image.data)
    return image


replayed: ContextVar[list[Any] | None] = ContextVar("pyptr_replayed", default=None)  # what replayed code gives back


def ret(value: Any) -> Any:
    """Give the caller of `peter()` an object: it becomes `session.value`, the object itself and not a copy.

    Args:
        value: Any object. When the caller asked for a type with `returns=`, it has to match.

    Returns:
        Nothing in a run. Outside one, as in a replay, the value.

    Raises:
        TypeError: The value is not what the caller asked for.

    Examples:
        >>> peter.ret(model)
    """
    run = active_run()
    if run is None:
        if (kept := replayed.get()) is not None:
            kept.append(value)
        return value
    wanted = run.session.settings.get("returns")
    if wanted is not None and (problem := _mismatch(value, wanted, "the value")):
        run.session.state["unmet"] = problem  # for the notice of a run that ends without a value
        raise TypeError(f"peter.ret(): the caller asked for {_name_of(wanted)}, but {problem}.")
    run.session.value, run.session._valued = value, len(run.session.messages)
    run.session.state.pop("unmet", None)
    name = next((name for name, x in list(run.session.ns.items()) if x is value and name[0] != "_"), None)
    run.session.append({"type": "value", "name": name, "class": type(value).__name__})
    said = f"{type(value).__name__} {_describe.shape_of(value)}".rstrip()
    # A model that has not seen the value makes one up in its answer. Only a number is shown: a text can be private.
    number = isinstance(value, numbers.Number) or type(value).__name__ in ("bool", "bool_")  # NumPy's are none
    told = _describe.describe(value, budget=40) if number else "<"
    if not re.search(r"^<|\n|cannot be described", told):  # too many digits, or only its size and methods
        said = told
    elif value is not None:
        said += ". If you have not printed it, you have not seen it: print it before you say what it holds"
    run.guard.notes.append(f"[Value returned to the caller: {said}]")
    return None


def _name_of(hint: Any) -> str:
    return hint.__name__ if isinstance(hint, type) and not typing.get_args(hint) else str(hint).replace("typing.", "")


_NUMBERS: dict[Any, type] = {int: numbers.Integral, float: numbers.Real, complex: numbers.Complex}  # NumPy's too


def _mismatch(x: Any, hint: Any, what: str) -> str:
    """Why a value is not of a type, or an empty text. A type that cannot be checked fits."""
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if origin in (typing.Annotated, typing.Required, typing.NotRequired):
        return _mismatch(x, args[0], what)
    if origin in (typing.Union, types.UnionType):
        problems = [_mismatch(x, arg, what) for arg in args]
        return "" if "" in problems else f"{what} is of type {type(x).__name__}"
    if origin is typing.Literal:
        return "" if x in args else f"{what} is {_text.middle(repr(x), 30)[0]}"
    if typing.is_typeddict(hint):
        if not isinstance(x, dict):
            return f"{what} is of type {type(x).__name__}, not dict"
        fields = typing.get_type_hints(hint, include_extras=True)
        needed = {k for k in hint.__required_keys__ if typing.get_origin(fields[k]) is not typing.NotRequired}
        if missing := sorted(needed - x.keys()):
            return f"{what} has no {', '.join(missing)}"
        return next((p for k, v in x.items() if k in fields and (p := _mismatch(v, fields[k], f"{what}[{k!r}]"))), "")
    cls = type(None) if hint is None else origin or hint
    if not isinstance(cls, type):
        return ""
    with suppress(TypeError):  # such as Any and most protocols
        if not isinstance(x, _NUMBERS.get(cls, cls)):
            same = ", a new class with the same name" if type(x).__name__ == cls.__name__ else ""
            return f"{what} is of type {type(x).__name__}{same}"
    if isinstance(x, dict) and len(args) == 2:
        pairs = ((f"{what}[{k!r}]", k, v) for k, v in x.items())
        return next(
            (p for at, k, v in pairs if (p := _mismatch(k, args[0], f"the key {k!r}") or _mismatch(v, args[1], at))), ""
        )
    if isinstance(x, list | tuple | set | frozenset) and args:
        fixed = isinstance(x, tuple) and args[-1] is not ...
        if fixed and len(x) != len(args):
            return f"{what} has {len(x)} items"
        each = args if fixed else [args[0]] * len(x)
        items = enumerate(zip(x, each, strict=True))
        return next((p for i, (item, arg) in items if (p := _mismatch(item, arg, f"{what}[{i}]"))), "")
    return ""


# ---------------------------------------------------------------- SQL


def sql(query: str, source: Any = None, **tables: Any) -> Any:
    """Run SQL on data frames by their names, or on a database. DuckDB runs it, SQLite for its own files.

    Args:
        query: The query. Names of pandas, polars and Arrow tables in it are the tables of this session.
        source: A database file, opened for reading only unless the query changes something, or an open connection.
            The tables are then those of the database.
        **tables: More tables, by the names they have in the query.

    Returns:
        The rows as a pandas or polars frame, whichever is in use, else as a list of dicts. A second column `v` is
        named `v_1`. For a statement of SQLite that gives no rows, the number of rows it changed.

    Raises:
        PyptrError: DuckDB is needed and not installed.
        FileNotFoundError: The database does not exist.

    Examples:
        >>> peter.sql("SELECT species, avg(mass) FROM birds GROUP BY species")
    """
    nobody = _gate.Guard("auto", None, _gate.Rules(), None)
    reads = _gate.check_tool("sql", {"query": query}, nobody).level == 0
    path = files.resolve(source) if isinstance(source, str | os.PathLike) else None
    run = active_run()
    checked = _checked(run, query, path, reads) if run else []
    if source is not None and path is None:
        return _rows(source.execute(query), {})
    if source is None:
        ns = _workspace.of_frame(_workspace.caller_frame())
        names = dict.fromkeys(re.findall(r"[^\W\d]\w*", query))
        tables = {name: ns[name] for name in names if name in ns and _is_table(ns[name])} | tables
    with closing(_database(path, reads)) as connection:
        if hasattr(connection, "register"):
            if run:  # however the query spells it, DuckDB opens no other file
                missing = [file for file in checked if not os.path.lexists(file)]  # it may become a folder
                for setting, paths in (("allowed_paths", checked), ("allowed_directories", missing)):
                    quoted = ", ".join("'" + path.replace("'", "''") + "'" for path in paths)
                    connection.execute(f"SET {setting} = [{quoted}]")
                connection.execute("SET enable_external_access = false")
            for name, frame in tables.items():
                connection.register(name, frame)
        rows = _rows(connection.execute(query), tables)
        connection.commit()
        return rows


def _checked(run: Run, query: str, source: Path | None, reads: bool) -> list[str]:
    """The files that a query names, after the gate passed each: DuckDB opens them where it does not see it."""
    texts = [a.replace("''", "'") or b for a, b in re.findall(r"""'((?:[^']|'')+)'|"([^"]+)\"""", query)]
    named = [str(files.resolve(text)) for text in texts if re.search(r"[./\\]", text)]
    paths = [str(source)] if source else []
    for pattern in named:
        paths += glob.glob(pattern, recursive=True, include_hidden=True) or [pattern]
    for path in paths:
        for tool in ("read",) if reads else ("read", "write"):
            _permit(run.guard, tool, {"path": path}, None, "")
        real = os.path.realpath(path)
        if not reads and run.guard.on_write:
            run.guard.on_write(Path(real))
        for folder, name in (os.path.split(path), os.path.split(real)):  # and what DuckDB writes beside it
            named += [os.path.join(folder, x) for x in (name, f"{name}.wal", f"tmp_{name}")]
    return named


def _is_table(x: Any) -> bool:
    kinds = ("DataFrame", "LazyFrame", "Table")
    return any(
        c.__name__ in kinds and c.__module__.partition(".")[0] in ("pandas", "polars", "pyarrow")
        for c in type(x).__mro__
    )


def _database(path: Path | None, reads: bool) -> Any:
    if path and not path.exists() and reads:
        raise FileNotFoundError(f"There is no database {path}.")
    if path:
        lite = path.suffix in (".db", ".sqlite", ".sqlite3")
        with suppress(OSError), open(path, "rb") as f:
            lite = f.read(16) == b"SQLite format 3\0"
        if lite:
            import sqlite3

            return sqlite3.connect(f"{path.as_uri()}?mode={'ro' if reads else 'rwc'}", uri=True)
    try:
        import duckdb
    except ImportError:
        raise PyptrError("peter.sql() needs DuckDB for this.", hint="Install it: pip install duckdb") from None
    return duckdb.connect(str(path), read_only=reads) if path else duckdb.connect(":memory:")


def _rows(cursor: Any, frames: dict[str, Any]) -> Any:
    """The result in the library of the tables, or in the one that is loaded."""
    if cursor.description is None:
        return cursor.rowcount if cursor.rowcount >= 0 else None
    names: dict[str, None] = {}  # each once, as DuckDB's df() makes them
    for column in cursor.description:
        name, n = column[0], 0
        while name in names:
            name, n = f"{column[0]}_{n + 1}", n + 1
        names[name] = None
    pandas, polars = sys.modules.get("pandas"), sys.modules.get("polars")
    if polars and (pandas is None or any(type(x).__module__.startswith("polars") for x in frames.values())):
        return polars.DataFrame(cursor.fetchall(), schema=list(names), orient="row", infer_schema_length=None)
    if pandas:
        return cursor.df() if hasattr(cursor, "df") else pandas.DataFrame(cursor.fetchall(), columns=list(names))
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


# ---------------------------------------------------------------- the session and its setup


def compact() -> None:
    """Summarize the older part of the conversation now, to make room. The recording keeps all of it.

    Examples:
        >>> peter.compact()
    """
    run = active_run()
    if run is not None:
        from .. import _compact

        _compact.compact(run, reason="agent")
        return
    from .. import _store

    if (session := _store.last()) is None:
        raise PyptrError("There is no session to compact.")
    session.compact()


def setup(what: str | None = None) -> Any:
    """Set up a provider or a default model. The user is asked for what is missing, such as a key, and enters it unseen.

    Args:
        what: A provider ("openai") or a model ("sonnet", "jev").

    Raises:
        PermissionDenied: The user does not want it.
        SetupError: Nobody can answer, or the provider refused the key.

    Examples:
        >>> peter.setup("openai")
    """
    from .. import _setup

    run = active_run()
    if run is None or not run.ui.can_ask:
        return _setup.setup(what)
    ask = AskThrough(run.ui)
    with _gate.trusted():
        if not ask.confirm(f"The agent wants to set up {_redact.redact(what or 'a provider')}. Go on?"):
            raise PermissionDenied("The user does not want to set this up now.")
        with _lane.person():
            return _setup.setup(what, ask=ask)


class AskThrough:
    """The questions of `setup()` through the front end of a run."""

    def __init__(self, ui: Any) -> None:
        self.ui = ui

    @property
    def can_prompt(self) -> bool:
        return bool(self.ui.can_ask)

    def confirm(self, q: str, default: bool = False) -> bool:
        return (self.text(q, ["yes", "no"]) or "").strip().lower() in ("y", "yes")

    def secret(self, q: str) -> str | None:
        """A front end that owns the screen has a `secret(question)` of its own."""
        from .. import _setup

        return getattr(self.ui, "secret", _setup.Terminal().secret)(q)

    def text(self, q: str, options: Sequence[str] = ()) -> str | None:
        answers = self.ui.ask([Question(q, list(options))])
        return answers[0] if answers else None

    def choose(self, title: str, options: Sequence[str]) -> int | None:
        from .._auth import typed
        from .._console.grammar import choices
        from .._setup import _named

        answer = self.text(title, options)
        while (answer := choices(typed(answer or ""), list(options))) and answer not in options:
            if (at := _named(answer, options)) is not None:
                return at
            # a long list would push this line off the screen
            answer = self.text(
                f"{answer!r} is none of these. A name, or a number from 1 to {len(options)}; blank cancels:"
            )
        return options.index(answer) if answer else None


# ---------------------------------------------------------------- finding things

_STOP = re.compile(r"an?|and|are|as|at|be|by|for|from|in|is|it|of|on|or|that|the|this|to|with")


def search(words: str, limit: int = 8) -> Found:
    """Find members of `peter`, functions of pyptr, methods of a session, tools, skills and MCP tools by words.

    Args:
        words: What it is about, such as "mcp server".
        limit: Most results.

    Returns:
        A list of calls, best first. `peter.help(name)` has the whole text of each.

    Examples:
        >>> peter.search("run a program in the background")
    """
    entries = list(_entries())
    names = [call.partition("(")[0].removeprefix("peter.mcp.") for call, _ in entries]
    docs = [Counter(_words(f"{name} " * 3 + text)) for name, (_, text) in zip(names, entries, strict=True)]
    mean = sum(doc.total() for doc in docs) / len(docs)
    scores = [0.0] * len(docs)
    for word in set(_words(words)):  # BM25
        having = sum(word in doc for doc in docs)
        weight = math.log(1 + (len(docs) - having + 0.5) / (having + 0.5))
        for i, doc in enumerate(docs):
            scores[i] += weight * doc[word] * 2.2 / (doc[word] + 0.3 + 0.9 * doc.total() / mean)
    best = sorted((i for i, score in enumerate(scores) if score), key=lambda i: -scores[i])[:limit]
    return Found(f"{entries[i][0]}  # {_sentence(entries[i][1])}" for i in best)


def _words(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text).lower())
    return [re.sub(r"(?<=\w\w[^s])s$", "", re.sub(r"ies$", "y", word)) for word in words if not _STOP.fullmatch(word)]


def _sentence(text: str) -> str:
    text = re.split(r"(?<=[.!?])\s", " ".join(text.split()), maxsplit=1)[0]
    return text if len(text) <= 120 else text[:117] + "..."


def _entries() -> Iterator[tuple[str, str]]:
    """The call and the text of everything that `search` looks through."""
    import pyptr

    from .._gateway import peter
    from .._mcp.namespace import _names_of, _visible, make_tool, namespace
    from .._session import attempt

    for name, text in _TOPICS.items():
        yield f'peter.help("{name}")', text.partition("\n")[0]
    added = _registry.members()
    for name in dir(peter):
        if name in added:  # not made for a search
            yield f"peter.{name}", inspect.getdoc(added[name]) or ""
        else:
            yield _entry(f"peter.{name}", getattr(peter, name))
    for label, method in _methods().items():
        yield _entry(label, method)
    for name in getattr(pyptr, "__all__", ()):
        if name != "peter" and (found := getattr(pyptr, name, None)) is not None:
            yield _entry(f"pyptr.{name}", found)
    for row in attempt("_skills", "skills") or ():
        yield f'peter.read("skill:{row["name"]}/SKILL.md")', f"{row['name']}. {row['description']}"
    servers = namespace()._found()
    for server, label in _names_of(servers).items():
        tools = _visible(servers[server]) or []
        names = _names_of(tool["name"] for tool in tools)
        for tool in tools:
            found = make_tool(servers[server], tool, f"peter.mcp.{label}.{names[tool['name']]}")
            yield _entry(found.__qualname__, found)[0], tool["description"]


def _methods() -> dict[str, Any]:
    """The public methods of a session, bound so that `self` is not shown."""
    from .._session import Session

    return {f"session.{name}": getattr(Session, name).__get__(Session) for name in METHODS}


def _entry(label: str, x: Any) -> tuple[str, str]:
    """How to call something, without type annotations, and its docstring."""
    if callable(x):
        with suppress(TypeError, ValueError):
            signature, empty = _registry.signature(x), inspect.Parameter.empty
            parameters = [p.replace(annotation=empty) for p in signature.parameters.values()]
            label += str(signature.replace(parameters=parameters, return_annotation=empty))
    return label, inspect.getdoc(x) or ""


def help(name: str | None = None) -> str:
    """How to use a function of `peter` or pyptr, a method of a session, an added tool, a skill or an MCP tool.

    Args:
        name: `"sql"`, `"pyptr.setup"`, `"session.rewind"`, `"skill:<name>/SKILL.md"` or `"<server>/<tool>"`;
            `"security"`, `"data"` (what is sent to a provider) or `"settings"`. Without it, an overview of all that
            `peter` can do.

    Raises:
        LookupError: There is nothing of that name.

    Examples:
        >>> peter.help("sh")
    """
    if name in (None, "peter", "pyptr"):
        return Page(SHEET.read_text(encoding="utf-8"))
    if name in _TOPICS:
        policy = "\n".join(f"- {line}" for line in _gate.POLICY_TEXT)
        return Page(_TOPICS[name].format(policy=policy, settings=_config.config()))
    if name.startswith("skill:"):
        return Page(read(name))
    short = re.sub(r"^(peter|pyptr)\.", "", name.removesuffix("()"))
    if match := re.fullmatch(r"([^/]+)/(.+)|mcp\.(\w+)\.(\w+)", short):
        from .. import _mcp

        server, tool = match[1] or match[3], match[2] or match[4]
        found = _mcp.namespace()[server][tool]
        call, text = _entry(found.__qualname__, found)
        return Page(f"{call}\n\n{text}\n\nSchema: {json.dumps(found.schema, ensure_ascii=False)}")
    import pyptr

    from .._gateway import peter

    if short in dir(peter) and not name.startswith("pyptr."):
        call, text = _entry(f"peter.{short}", getattr(peter, short))
    elif method := _methods().get(short.replace("Session.", "session.")):
        call, text = _entry(f"session.{method.__name__}", method)
    elif short in getattr(pyptr, "__all__", ()):
        call, text = _entry(f"pyptr.{short}", getattr(pyptr, short))
    else:
        near = _text.closest(short, dir(peter))
        hint = f"Did you mean {near}?" if near else 'Try peter.search("words").'
        raise LookupError(f"There is nothing called {name}. {hint}")
    return Page(f"{call}\n\n{text}")


# ---------------------------------------------------------------- peter.<name>


def _member(fn: Callable[..., Any]) -> Any:
    """A function as a member: called at once by a person, and through the gate by agent code."""
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def call(*args: Any, **kwargs: Any) -> Any:
        if not _lane.in_agent():
            return fn(*args, **kwargs)
        given = dict(signature.bind(*args, **kwargs).arguments)
        given |= given.pop("tables", {})
        return gated(fn.__name__, given, lambda: fn(**given))

    return staticmethod(call)


class Members:
    """The helpers behind `peter.<name>`. Registered tools are members too.

    `describe`, `plot`, `ret` and `setup` do not pass the gate by themselves: the first three do nothing it could
    refuse, and `setup` asks the person itself.
    """

    sh = _member(proc.sh)
    bg = _member(proc.bg)
    jobs = _member(proc.jobs)
    grep = _member(grep)
    find = _member(find)
    ls = _member(ls)
    read = _member(read)
    edit = _member(edit)
    write = _member(write)
    sql = _member(sql)
    out = _member(out)
    search = _member(search)
    help = _member(help)
    compact = _member(compact)
    describe = staticmethod(describe)
    plot = staticmethod(plot)
    ret = staticmethod(ret)
    setup = staticmethod(setup)

    @property
    def mcp(self) -> Any:
        """The MCP servers and their tools: `peter.mcp.<server>.<tool>(...)`."""
        from .. import _mcp

        return _mcp.namespace()

    @property
    def app(self) -> Any:
        """Serve an app on the live objects."""
        from .. import _app

        return _app.app

    def __getattr__(self, name: str) -> Any:
        tool = _registry.tools().get(name)
        if tool is None:
            near = _text.closest(name, dir(self))
            raise AttributeError(f"peter has no {name}." + (f" Did you mean {near}?" if near else ""))
        return _tool_member(tool)

    def __dir__(self) -> list[str]:
        return [name for name in [*vars(Members), *_registry.tools()] if not name.startswith("_")]


def _tool_member(tool: Tool) -> Callable[..., Any]:
    """A registered tool as a Python function with the arguments of its schema."""
    properties, required = tool.schema.get("properties") or {}, tool.schema.get("required") or ()
    kind = inspect.Parameter.POSITIONAL_OR_KEYWORD
    names = [name for name in properties if name.isidentifier() and not keyword.iskeyword(name)]
    names.sort(key=lambda name: name not in required)
    defaults = {name: x.get("default") if isinstance(x, dict) else None for name, x in properties.items()}
    defaults |= dict.fromkeys(required, inspect.Parameter.empty)
    signature = inspect.Signature([inspect.Parameter(name, kind, default=defaults[name]) for name in names])

    def call(*args: Any, **kwargs: Any) -> Any:
        given = dict(signature.bind(*args, **kwargs).arguments)
        result = gated(tool.name, given, lambda: tool.fn(active_run(), **given))
        if not isinstance(result, ToolResult):
            return result
        if result.is_error:
            raise PyptrError(result.text)
        if result.value is not None:
            return result.value
        shows = any(isinstance(block, Image) for block in result.content)
        return FileResult(result.content, details=result.details) if shows else Page(result.text)

    call.__name__ = call.__qualname__ = tool.name
    call.__doc__ = tool.description
    call.__dict__["__signature__"] = signature
    return call
