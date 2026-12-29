"""Artifacts: `peter.app()` serves an app on the live objects of the session, from a thread of this process."""

from __future__ import annotations

import ast
import atexit
import contextlib
import hashlib
import html
import http.client
import importlib.util
import io
import itertools
import logging
import os
import pickle
import pickletools
import re
import secrets
import socket
import symtable
import sys
import textwrap
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import FunctionType, ModuleType
from typing import Any, overload
from urllib.parse import parse_qs, urlsplit

from . import _config, _describe, _gate, _lane, _text, _ui, _workspace
from ._errors import ConfigError, Denied, PermissionDenied, PyptrError, SetupError
from ._redact import child_env, is_secret_name, redact

START_LIMIT = 30  # seconds until the server is up, and until it answers
PAGE_LIMIT = 20  # seconds for the page to load, and then to become idle
STOP_LIMIT = 5  # seconds for the requests that are running
PAGE_SIZE = (1000, 700)
ERROR_LIMIT = 10
ERROR_TOKENS = 500
KEEP_LIMIT = 200_000_000  # bytes of the objects kept with one version
LOST_TEXT = "{} is not kept with this version ({}): opened again, the app uses what the session has then."
INSTALL_TEXT = 'pip install "pyptr[app]"'
ID_TEXT = (
    "`id` must be 1-63 lower-case letters, digits or '-', start with a letter or a digit, and not be a Windows device "
    "name (con, aux, nul, prn, com1-com9, lpt1-lpt9)."
)
_ID = re.compile(r"(?!(con|prn|aux|nul|com[1-9]|lpt[1-9])$)[a-z0-9][a-z0-9-]{0,62}")
_CHECKS = ("parse", "launch", "http", "session")
ONE_SHINY_TEXT = (
    "Shiny can run one app at a time in a Python process, and {0} is running. To stop it: "
    'pyptr.artifacts("{0}", stop=True)'
)
_running: dict[str, Artifact] = {}
_shiny: Artifact | None = None  # the last Shiny app
_replacing = threading.Lock()
_serving = _lane.Mark("pyptr_serving", False)  # on the threads of the servers


@dataclass(eq=False)
class Artifact:
    """An app that `peter.app()` serves. Prints as its address, its version and what its checks found.

    `url` is None when the app is not running. `version` is 0 for an app object, which has no file. `errors` holds
    what the checks found and what requests raise later, the last ten of them. `screenshot` is the picture of the page, if one was
    taken. `checks` maps parse, launch, http and session to True, False, or None for a check that did not run.
    """

    id: str
    title: str
    version: int
    path: Path | None = None
    url: str | None = None
    checks: dict[str, bool | None] = field(default_factory=lambda: dict.fromkeys(_CHECKS))
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    screenshot: Path | None = None
    _server: Any = field(default=None, repr=False)
    _thread: threading.Thread | None = field(default=None, repr=False)

    @property
    def running(self) -> bool:
        return self.url is not None and self._thread is not None and self._thread.is_alive()

    @property
    def _name(self) -> str:
        return f"Artifact {self.id}" + f" v{self.version:03d}" * bool(self.version)

    def stop(self) -> None:
        """Stop the server."""
        _allowed(self.id, "stop", self._close)

    def _close(self) -> None:
        if self._thread and self._thread.is_alive():
            self._server.should_exit = True
            self._thread.join(STOP_LIMIT)
            if self._thread.is_alive():
                self.notes.append("A request is still running; the server ends when it does.")
        self.url = None
        if _running.get(self.id) is self:
            del _running[self.id]

    def _error(self, text: str) -> None:
        if (text := _clean(text)) not in self.errors:
            self.errors.append(text)
            del self.errors[:-ERROR_LIMIT]

    def __str__(self) -> str:
        where = (self.url if self.running else None) or (_shown(self.path) if self.path else "")
        version = f"v{self.version:03d}, " if self.version else ""
        lines = [
            f"artifact  {self.id}  ->  {where}   ({version}{'running in background' if self.running else 'stopped'})"
        ]
        if any(value is not None for value in self.checks.values()):
            words = {True: "ok", False: "FAILED", None: "skipped"}
            lines.append("checks: " + " | ".join(f"{name} {words[value]}" for name, value in self.checks.items()))
        lines += [textwrap.indent(text, "  ") for text in (*self.errors, *self.notes)]
        if self.screenshot:
            lines.append(f"screenshot: {_shown(self.screenshot)}")
        return "\n".join(lines)

    __repr__ = __str__

    def _repr_html_(self) -> str:
        text = html.escape(str(self))
        if self.url:
            url = html.escape(self.url)
            text = text.replace(url, f'<a href="{url}" target="_blank">{url}</a>', 1)
        return f"<pre>{text}</pre>"

    def _repr_png_(self) -> bytes | None:
        """The screenshot. The evaluator hands it to the model as an image."""
        return self.screenshot.read_bytes() if self.screenshot and self.screenshot.exists() else None


# ---------------------------------------------------------------- public


def app(
    id: str,
    app: Any = None,
    *,
    title: str | None = None,
    port: int | None = None,
    open: bool | None = None,
    stop: bool = False,
    launch: bool = True,
) -> Artifact:
    """Serve an app on the live objects of this session, check it, and return its address. This is `peter.app`.

    The app runs in a thread of this process and listens on 127.0.0.1 only; the address carries a token. Calling it
    again with the same `id` replaces the running app. The app ends with the process.

    Args:
        id: Lower-case letters, digits and '-'.
        app: A Shiny for Python app or any ASGI application. Without it, the file `app.py` in
            `.pyptr/artifacts/<id>/` is kept as a new version and served. That file assigns `app = App(app_ui,
            server)` and uses the session's objects by name, as they are when it starts. Copies of those objects
            are kept with the version, up to 200 MB, so that `pyptr.artifacts()` can serve it again as it was, also
            in a new Python process. A file `page.html` is served as it is when there is no `app.py`.
        title: A short title for the listing.
        port: The port. The default is a free one.
        open: Open the app in the browser. The default is to do so when a person is here.
        stop: Stop the app instead.
        launch: False only keeps the file as a new version, without serving it.

    Returns:
        An `Artifact` with `url`, `errors`, `screenshot` and `stop()`. With Playwright and a browser the page is
        loaded and its picture taken; otherwise only the address is requested.

    Raises:
        SetupError: The packages that serve apps are not installed.
        ConfigError: There is no `app.py`, or it fails the static checks.
        PyptrError: The app did not start.

    Examples:
        >>> peter.app("markers", App(app_ui, server)).url
    """
    _check_id(id)
    if stop:
        return artifacts(id, stop=True)
    if app is not None and not launch:
        raise ValueError("`launch=False` keeps a version of a file; an app object has none.")
    ns = _workspace.of_frame(_workspace.caller_frame())
    return _allowed(id, "serve", lambda: _publish(id, app, title, ns, port, open, launch))


@overload
def artifacts(id: None = None) -> list[dict[str, Any]]: ...
@overload
def artifacts(id: str, *, open: bool = False, stop: bool = False, version: int | None = None) -> Artifact: ...
def artifacts(id: str | None = None, *, open: bool = False, stop: bool = False, version: int | None = None) -> Any:
    """List the apps made with `peter.app()`, or open, stop or go back to a version of one.

    Args:
        id: The app. Without it, all apps of the project and of this process are listed.
        open: Open it in the browser. An app that is not running is started again from its current version.
        stop: Stop it.
        version: Serve this version, with the objects kept with it, and make it the current one.

    Returns:
        One dict per app (id, title, url, version, running), which prints as a table, or the `Artifact` of `id`.

    Raises:
        ValueError: There is no such app or version, or the arguments do not go together.

    Examples:
        >>> pyptr.artifacts("markers", version=2)
    """
    if id is None:
        if open or stop or version is not None:
            raise ValueError("`open`, `stop` and `version` need an artifact `id`.")
        return _listing()
    _check_id(id)
    if stop and (open or version is not None):
        raise ValueError("`stop=True` cannot be combined with `open` or `version`.")
    artifact = _find(id)
    if stop:
        artifact.stop()
    elif version is not None or (open and not artifact.running):
        ns = _workspace.of_frame(_workspace.caller_frame())
        number = artifact.version if version is None else version
        artifact = _allowed(id, "serve", lambda: _publish_file(id, None, ns, None, open, number))
    elif open:
        _allowed(id, "open", lambda: _open_page(artifact))
    return artifact


def _check_id(id: str) -> None:
    if not isinstance(id, str) or not _ID.fullmatch(id):
        raise ValueError(ID_TEXT)


def _allowed[T](id: str, what: str, fn: Callable[[], T]) -> T:
    """Run it: at once for a person, through the gate from agent code."""
    from . import _tools

    tools: Any = _tools
    return tools.gated("app", {"id": id, "action": what}, fn, level=2, summary=f"{what} the app {id} on this computer")


# ---------------------------------------------------------------- files


def artifacts_dir(*, create: bool = False) -> Path:
    """`.pyptr/artifacts` of the project, or in the temporary folder that sessions use without a project."""
    sessions = _config.sessions_dir(create=create)
    return (sessions.parent if sessions.name == "sessions" else sessions) / "artifacts"


def _shown(path: Path) -> str:
    with contextlib.suppress(OSError, ValueError):
        return str(path.relative_to(Path.cwd()))
    return str(path)


def _file(folder: Path) -> Path:
    page = folder / "page.html"
    return page if page.is_file() and not (folder / "app.py").is_file() else folder / "app.py"


def _find(id: str) -> Artifact:
    if id in _running:
        return _running[id]
    folder = artifacts_dir() / id
    stored = _config.read_object(folder / "artifact.json")
    if not stored:
        raise ValueError("`id` does not name an existing artifact; see pyptr.artifacts().")
    try:
        row = _version(id, stored, stored["current"])
        return Artifact(id, stored["title"], row["n"], _file(folder), checks=dict(row["checks"]))
    except (KeyError, TypeError):
        raise ConfigError(f"{folder / 'artifact.json'} is damaged. Run peter.app({id!r}) to make a version.") from None


def _version(id: str, stored: Mapping[str, Any], number: int) -> dict[str, Any]:
    for row in stored.get("versions", ()):
        if row["n"] == number:
            return row
    raise ValueError(f"Artifact {id} has no version {number}.")


def _listing() -> list[dict[str, Any]]:
    from ._mcp.namespace import Listing

    found, unreadable = dict(_running), []
    for file in artifacts_dir().glob("*/artifact.json"):
        id = file.parent.name
        try:
            found.setdefault(id, _find(id))
        except (ConfigError, ValueError):
            unreadable.append(id)
    rows = Listing(
        {"id": a.id, "title": a.title, "url": a.url if a.running else None, "version": a.version, "running": a.running}
        for _, a in sorted(found.items())
    )
    if unreadable:
        rows.footer = f"# artifact.json not readable (skipped): {', '.join(sorted(unreadable))}"
    return rows


def _store(artifact: Artifact, keep: Callable[[Path], None] | None = None, **facts: Any) -> None:
    """Write the version, its checks and `facts` to artifact.json. `keep` lets undo save the file first."""
    assert artifact.path
    file = artifact.path.with_name("artifact.json")
    now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def change(stored: dict[str, Any]) -> None:
        stored.setdefault("id", artifact.id)
        stored.setdefault("created", now)
        versions = stored.setdefault("versions", [])
        if all(row["n"] != artifact.version for row in versions):
            versions.append({"n": artifact.version, "created": now})
        _version(artifact.id, stored, artifact.version).update(checks=artifact.checks, **facts)
        stored.update(title=artifact.title, current=artifact.version, updated=now)

    if keep:
        keep(file)
    _config.update_object(file, change, private=False)


def _claim(folder: Path) -> int:
    """A new version folder. Creating it is the lock."""
    number = max((int(p.name[1:]) for p in folder.glob("v*") if p.name[1:].isdigit()), default=0) + 1
    while True:
        try:
            (folder / f"v{number:03d}").mkdir()
            return number
        except FileExistsError:
            number += 1


# ---------------------------------------------------------------- the objects of a version


class _Pickler(pickle.Pickler):
    """Writes objects that another Python process can load."""

    def reducer_override(self, obj: Any) -> Any:
        if isinstance(obj, ModuleType):
            return importlib.import_module, (obj.__name__,)
        if isinstance(obj, type | FunctionType) and obj.__module__ == "__main__":
            raise pickle.PicklingError(f"{obj.__qualname__} is defined in the session; define it in app.py")
        return NotImplemented


class _TooLarge(Exception):
    pass


class _Bounded(io.BytesIO):
    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit

    def write(self, data: Any) -> int:
        if self.tell() + memoryview(data).nbytes > self.limit:
            raise _TooLarge
        return super().write(data)


def _from_session(source: str) -> set[str]:
    """The names that an app file reads and has not bound itself by then. A function reads when the file has run."""
    bound: set[str] = set()
    found: set[str] = set()
    later: set[str] = set()
    for statement in ast.parse(source).body:
        tables, reads = [symtable.symtable(ast.unparse(statement), "app.py", "exec")], set()
        bound_here = {s.get_name() for s in tables[0].get_symbols() if s.is_assigned() or s.is_imported()}
        for table in tables:
            reads |= {s.get_name() for s in table.get_symbols() if s.is_referenced() and s.is_global()}
            tables += table.get_children()
        if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef):
            later |= reads
        else:
            found |= reads - bound
        bound |= bound_here
    return found | later - bound


def _keep(
    source: str, ns: Mapping[str, Any], folder: Path, guard: _gate.Guard
) -> tuple[dict[str, str], dict[str, str]]:
    """Save the objects that an app file takes from the session, each content once for all versions.

    Returns:
        Their files by name, and why the others are not kept.
    """
    files, lost, left = {}, {}, KEEP_LIMIT
    for name in sorted(name for name in _from_session(source) & ns.keys() if name != "app" and name[:2] != "__"):
        buffer = _Bounded(left)
        try:
            with _gate.armed(guard):  # objects may bring their own code for this
                if (_describe.nbytes(ns[name]) or 0) > left:  # known without a copy
                    raise _TooLarge
                _Pickler(buffer, 5).dump(ns[name])
            data = buffer.getvalue()
            if is_secret_name(name) or _holds_secret(data):
                raise ValueError("it holds a secret")
        except _TooLarge:
            lost[name] = f"a version keeps at most {_describe.size_text(KEEP_LIMIT)}"
            continue
        except (Exception, Denied) as error:  # objects fail in every way
            lost[name] = _clean(_first_line(error) or type(error).__name__)
            continue
        left -= len(data)
        file = folder / f"{hashlib.sha256(data).hexdigest()[:32]}.pickle"
        if not file.exists():
            file.parent.mkdir(exist_ok=True)
            if guard.on_write:
                guard.on_write(file)
            part = file.with_suffix(f".{os.getpid()}")
            part.write_bytes(data)
            part.replace(file)
        files[name] = file.name
    return files, lost


def _holds_secret(data: bytes) -> bool:
    """Whether one of the first texts in an object, such as a client or its settings, is a key."""
    parts = itertools.islice(pickletools.genops(data), 1_000_000)
    text = "\n".join(str(value) for _, value, _ in parts if isinstance(value, str))
    return redact(text) != text


# ---------------------------------------------------------------- the static check


def _static_check(source: str) -> list[str]:
    """What is wrong with an app file, found without running it."""
    try:
        tree = ast.parse(source)
        table = symtable.symtable(source, "app.py", "exec")
    except (SyntaxError, ValueError) as error:
        return [f"app.py does not parse: {error}"]
    if not tree.body:
        return ["app.py is empty"]
    problems = []
    if not any(s.get_name() == "app" and (s.is_assigned() or s.is_imported()) for s in table.get_symbols()):
        problems.append("app.py must assign `app`, as in app = App(app_ui, server)")
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    if stray := sorted({name for node in calls if _is_forbidden(name := ast.unparse(node.func), node)}):
        problems.append(f"remove the call(s) to {', '.join(stray)}: the app runs inside the user's Python process")
    if missing := sorted(set(_missing(tree))):
        problems.append(f"package(s) not installed: {', '.join(missing)}" + f" ({INSTALL_TEXT})" * ("shiny" in missing))
    return problems


def _is_forbidden(name: str, node: ast.Call) -> bool:
    if name.startswith("subprocess.") or name == "os.system":
        words = " ".join(str(part.value) for part in ast.walk(node) if isinstance(part, ast.Constant))
        return bool(re.search(r"\b(pip|uv)\b", words))
    last = name.rpartition(".")[2]
    return last in ("chdir", "run_app") or name in ("uvicorn.run", "app.run", "exit", "quit", "sys.exit", "os._exit")


def _missing(tree: ast.Module) -> Iterator[str]:
    """Imported packages that are not installed, except those imported inside `try`."""
    tried = {id(node) for block in ast.walk(tree) if isinstance(block, ast.Try) for node in ast.walk(block)}
    for node in ast.walk(tree):
        if id(node) in tried:
            continue
        names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else []
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names = [node.module]
        for name in (name.partition(".")[0] for name in names):
            with contextlib.suppress(ValueError):  # a loaded module without a spec
                if importlib.util.find_spec(name) is None:
                    yield name


# ---------------------------------------------------------------- launch


def _publish(
    id: str, app: Any, title: str | None, ns: dict[str, Any], port: int | None, open: bool | None, launch: bool
) -> Artifact:
    if launch and importlib.util.find_spec("uvicorn") is None:
        raise SetupError("Serving an app needs packages that are not installed.", hint=INSTALL_TEXT)
    if app is not None:
        if not callable(app):
            kind = type(app).__name__
            raise TypeError(f"`app` must be an ASGI application such as shiny.App(app_ui, server), not {kind}.")
        guard = _guard() if _lane.in_agent() else None
        return _launch(Artifact(id, title or id, 0), guard, lambda: app, port, open)
    return _publish_file(id, title, ns, port, open, launch=launch)


def _publish_file(
    id: str,
    title: str | None,
    ns: dict[str, Any],
    port: int | None,
    open: bool | None,
    version: int | None = None,
    launch: bool = True,
) -> Artifact:
    """Serve app.py or page.html as a new version, or a version that was kept."""
    folder = artifacts_dir(create=True) / id
    stored = _config.read_object(folder / "artifact.json")
    row = {} if version is None else _version(id, stored, version)
    path = _file(folder / f"v{row['n']:03d}" if row else folder)
    if not path.is_file():
        raise ConfigError(f"Artifact {id}: there is no app.py: write {path} first.")
    source = _source(id, path)
    code = source if path.name == "app.py" else ""
    guard = _guard(code, ns)
    artifact = Artifact(id, title or stored.get("title") or id, version or _claim(folder), folder / path.name)
    data, lost = row.get("data", {}), row.get("lost", {})
    if version is None:
        path = folder / f"v{artifact.version:03d}" / path.name  # runs from the copy, so that errors quote its lines
        if guard.on_write:
            guard.on_write(path)
        _config.write_file(path, source)
        data, lost = _keep(code, ns, folder / "data", guard)
    artifact.notes += [LOST_TEXT.format(name, why) for name, why in lost.items()]
    artifact.checks["parse"] = True
    _store(artifact, guard.on_write, data=data, lost=lost)
    if folder.parent.parent.name != ".pyptr":
        artifact.notes.append(
            f"Artifact {id} is in a temporary folder ({folder}) that is deleted when Python exits; work in a project "
            "folder to keep artifacts."
        )
    if not launch:
        return artifact

    def load() -> Any:
        if not code:
            return _page(source)
        kept = {name: pickle.loads((folder / "data" / file).read_bytes()) for name, file in row.get("data", {}).items()}
        return _load(path, source, {**ns, **kept})

    return _launch(artifact, guard, load, port, open)


def _page(text: str) -> Any:
    """A web application that is one HTML page."""

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            found = scope["path"] == "/"
            headers = [(b"content-type", b"text/html; charset=utf-8")]
            await send({"type": "http.response.start", "status": 200 if found else 404, "headers": headers})
            await send({"type": "http.response.body", "body": text.encode() if found else b""})

    return serve


def _source(id: str, path: Path) -> str:
    """The text of a page, or of an app file that passes the static check."""
    if path.name != "app.py":
        return path.read_text("utf-8", "replace")
    try:
        source = importlib.util.decode_source(path.read_bytes())
        problems = _static_check(source)
    except (SyntaxError, ValueError) as error:
        problems = [f"app.py does not parse: {error}"]
    if problems:
        raise ConfigError(f"Artifact {id} failed its static checks:\n" + "\n".join(f"- {text}" for text in problems))
    return source


def _run() -> Any:
    """The run whose code is calling, or None for a person."""
    if not _lane.in_agent():
        return None
    from ._loop import current_run

    return current_run()


def _guard(source: str = "", ns: Mapping[str, Any] | None = None) -> _gate.Guard:
    """The gate for an app the agent wrote. Launching it was the approval its mode asks for."""
    run = _run()
    if run:
        base = run.guard
    else:
        ui = _ui.pick(None)  # a person, whom the terminal can ask
        ask = ui.approve if ui.can_ask else None
        base = _gate.Guard(_config.get("mode"), _config.project_root(), _gate.rules(), ask)
    mode = "yolo" if base.mode == "yolo" else "auto"
    guard = _gate.Guard(mode, base.root, base.rules, base.ask, on_write=base.on_write)
    refusal = _gate.decide(_gate.check_code(source, guard, ns or {}), guard, tool="python", detail=source)
    if refusal:
        raise PermissionDenied(refusal)
    return guard


def _load(path: Path, source: str, ns: Mapping[str, Any]) -> Any:
    """Run an app file on a copy of the session's names, so that its own names stay out of the session."""
    module = ModuleType("pyptr_app")
    names = vars(module)
    names |= {name: value for name, value in ns.items() if name != "app" and not name.startswith("__")}
    names["__file__"] = str(path)
    if "matplotlib" in source:  # before a request imports it, so that _draw_off_screen() finds it
        with contextlib.suppress(ImportError):
            importlib.import_module("matplotlib.pyplot")
    sys.modules[module.__name__] = module  # where dataclasses look up the names in annotations
    try:
        exec(compile(source, str(path), "exec", dont_inherit=True), names)
    finally:
        sys.modules.pop(module.__name__, None)
    if not callable(found := names.get("app")):
        raise TypeError(f"`app` is not an ASGI application such as App(app_ui, server) but {type(found).__name__}")
    return found


def _launch(
    artifact: Artifact, guard: _gate.Guard | None, load: Callable[[], Any], port: int | None, open: bool | None
) -> Artifact:
    """Load the app, stop the one it replaces, serve it and check it."""
    artifact.checks["launch"] = False
    try:
        with _gate.armed(guard) if guard else contextlib.nullcontext():
            found = load()
            if guard:
                guard.ask = guard.on_write = None  # the server's thread stays gated, with nobody to ask
            with _replacing:
                if old := _running.get(artifact.id):
                    old._close()
                _serve(artifact, found, port)
    except (Exception, SystemExit, Denied) as error:
        if artifact.version:
            _store(artifact)
        why = _clean(str(error) if isinstance(error, PyptrError) else explain(error))
        raise PyptrError(f"{artifact._name} did not start (stage launch): {why}") from None
    artifact.checks["launch"] = True
    _check(artifact)
    if artifact.version:
        _store(artifact)
    if run := _run():
        run.session.emit("notice", text=str(artifact).partition("\n")[0], level="info")
    if open or (open is None and _config.can_ask()):
        _open_page(artifact)
    return artifact


def _open_page(artifact: Artifact) -> None:
    from ._auth import open_browser

    open_browser(artifact.url or "")


def explain(error: BaseException) -> str:
    """The error, and the lines of the user's or the agent's code it came through."""
    frames = [f for f in traceback.extract_tb(error.__traceback__) if _workspace.place(f.filename) == "user"]
    lines = [f"  {os.path.basename(f.filename)}, line {f.lineno}, in {f.name}: {f.line}" for f in frames[-5:]]
    return "\n".join(["".join(traceback.format_exception_only(error)).strip(), *lines])


def _clean(text: str) -> str:
    return _text.middle(redact(text), ERROR_TOKENS)[0]


def _serve(artifact: Artifact, app: Any, port: int | None) -> None:
    """Start the server's thread and wait until it is up."""
    global _shiny
    import uvicorn

    if (shiny := sys.modules.get("shiny")) and isinstance(app, shiny.App):
        if _shiny and _shiny._thread and _shiny._thread.is_alive():
            raise PyptrError(ONE_SHINY_TEXT.format(_shiny.id))
        _shiny = artifact
    listener = socket.create_server(("127.0.0.1", port or 0))
    port = listener.getsockname()[1]
    door = _Door(app, port, artifact._error)
    config = uvicorn.Config(door, log_config=None, access_log=False, server_header=False, timeout_graceful_shutdown=2)
    logging.getLogger("uvicorn.error").addFilter(_is_not_ours)
    server = artifact._server = uvicorn.Server(config)
    thread = artifact._thread = threading.Thread(
        target=_serve_forever, args=(server, listener), name=f"pyptr-app-{artifact.id}", daemon=True
    )
    try:
        thread.start()
        until = time.monotonic() + START_LIMIT
        while not server.started:
            if not thread.is_alive():
                raise PyptrError(door.startup or "the server ended")
            if time.monotonic() > until:
                raise PyptrError(f"it did not start within {START_LIMIT} s")
            time.sleep(0.02)
    except BaseException:
        server.should_exit = True
        raise
    artifact.url = f"http://127.0.0.1:{port}/?pyptr_token={door.token}"
    _running[artifact.id] = artifact
    atexit.unregister(_stop_all)
    atexit.register(_stop_all)


def _serve_forever(server: Any, listener: socket.socket) -> None:
    with _serving.use(True), listener, contextlib.suppress(SystemExit):  # how uvicorn ends when the app does not start
        server.run([listener])


def _is_not_ours(record: logging.LogRecord) -> bool:
    """Keeps uvicorn's tracebacks out of the person's terminal: `errors` has them, shortened and without secrets."""
    return not _serving.get()


def _draw_off_screen() -> None:
    """Give apps the Agg backend, whatever the person's is: a window cannot open on the thread of a server."""
    pyplot: Any = sys.modules.get("matplotlib.pyplot")
    if not hasattr(pyplot, "_get_backend_mod") or hasattr(pyplot, "_pyptr_app"):
        return
    from matplotlib.backends import backend_agg

    persons = pyplot._get_backend_mod
    pyplot._get_backend_mod = lambda: backend_agg if _serving.get() else persons()
    pyplot._pyptr_app = True


def _stop_all() -> None:
    for artifact in list(_running.values()):
        artifact._close()


class _Door:
    """ASGI middleware: admits requests that carry the token of this launch, and reports what the app raises."""

    def __init__(self, app: Any, port: int, report: Callable[[str], None]) -> None:
        self.app, self.report = app, report
        self.token = secrets.token_hex(16)
        self.cookie = f"pyptr_{port}={self.token}"
        self.startup = ""  # why the app failed to start

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "lifespan":
            by_address = self._has_token(scope)
            if not (by_address or self._has_cookie(scope)) or not self._is_own_page(scope):
                await self._refuse(scope, send)
                return
            if by_address:
                send = self._with_cookie(send)
        _draw_off_screen()
        try:
            await self.app(scope, receive, send)
        except (Exception, Denied) as error:
            if scope["type"] == "lifespan":
                self.startup = explain(error)
            else:
                self.report(explain(error))
            raise

    def _has_token(self, scope: Any) -> bool:
        given = parse_qs(scope["query_string"].decode("latin-1")).get("pyptr_token", [""])[0]
        return secrets.compare_digest(given.encode(), self.token.encode())

    def _has_cookie(self, scope: Any) -> bool:
        given = [part.strip() for name, value in scope["headers"] if name == b"cookie" for part in value.split(b";")]
        return any(secrets.compare_digest(part, self.cookie.encode()) for part in given)

    @staticmethod
    def _is_own_page(scope: Any) -> bool:
        """Whether a page of this server asks. Browsers send the cookie for pages on other local ports too."""
        headers = dict(scope["headers"])
        origin = headers.get(b"origin")
        return origin is None or origin.partition(b"://")[2] == headers.get(b"host")

    async def _refuse(self, scope: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4403})  # before the accept, so the answer is HTTP 403
            return
        headers = [(b"content-type", b"text/plain; charset=utf-8")]
        await send({"type": "http.response.start", "status": 403, "headers": headers})
        await send(
            {"type": "http.response.body", "body": b"Forbidden: open this artifact with the URL that pyptr printed.\n"}
        )

    def _with_cookie(self, send: Any) -> Any:
        cookie = (b"set-cookie", f"{self.cookie}; HttpOnly; SameSite=Strict; Path=/".encode())

        async def wrapped(message: Any) -> None:
            if message["type"] in ("http.response.start", "websocket.accept"):
                message = {**message, "headers": [*message.get("headers", ()), cookie]}
            await send(message)

        return wrapped


# ---------------------------------------------------------------- the checks of a running app

# True once Shiny has been connected and idle for five looks in a row, or has disconnected.
_IDLE_JS = """() => {
  if (!window.Shiny || document.getElementById('shiny-disconnected-overlay')) return true;
  const app = Shiny.shinyapp, busy = document.documentElement.classList.contains('shiny-busy');
  const idle = app && app.isConnected() && !busy && !document.querySelector('.recalculating');
  window.pyptrIdle = idle ? (window.pyptrIdle || 0) + 1 : 0;
  return window.pyptrIdle >= 5;
}"""
_STATE_JS = """() => ({
  connected: !window.Shiny || !!(Shiny.shinyapp && Shiny.shinyapp.isConnected()),
  disconnected: !!document.getElementById('shiny-disconnected-overlay'),
  outputs: Array.from(document.querySelectorAll('.shiny-output-error:not(.shiny-output-error-validation)'))
    .map(e => [e.id, e.textContent.trim()]),
})"""


def _check(artifact: Artifact) -> None:
    """Request the page, then load it in a browser. On a thread, where no event loop runs and a stop is noticed."""
    done = threading.Event()
    threading.Thread(target=_look, args=(artifact, done), name="pyptr-app-check", daemon=True).start()
    until = time.monotonic() + START_LIMIT + 5 * PAGE_LIMIT
    while not done.wait(0.1):
        if time.monotonic() > until:
            artifact.notes.append("The check of the page did not end; the app may still work.")
            return


def _look(artifact: Artifact, done: threading.Event) -> None:
    url = artifact.url or ""
    try:
        why = _request(url)
        artifact.checks["http"] = not why
        if why:
            artifact.errors.insert(0, f"{artifact._name} failed at stage http: {why}.")
        else:
            _browse(artifact, url, done)
    except Exception as error:
        if not done.is_set():
            artifact.notes.append(f"HTTP-only check: {_first_line(error)}; the page was not rendered")
    finally:
        done.set()


def _first_line(error: BaseException) -> str:
    return str(error).strip().partition("\n")[0]


def _request(url: str) -> str:
    """Why the app does not answer, or an empty text."""
    parts = urlsplit(url)
    connection = http.client.HTTPConnection("127.0.0.1", parts.port, timeout=START_LIMIT)
    try:
        connection.request("GET", f"/?{parts.query}")
        status = connection.getresponse().status
        return f"it answered HTTP {status}" if status >= 400 else ""
    except TimeoutError:
        return f"it did not answer within {START_LIMIT} s"
    except (OSError, http.client.HTTPException) as error:
        return f"it did not answer ({type(error).__name__})"
    finally:
        connection.close()


def _browse(artifact: Artifact, url: str, done: threading.Event) -> None:
    """Load the page in a headless browser, collect its errors and take a picture."""
    try:
        from playwright.sync_api import TimeoutError as Slow
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise PyptrError('Playwright is not installed (pip install "playwright")') from None
    report = artifact._error

    def failed(request: Any) -> None:
        if request.failure != "net::ERR_ABORTED":  # given up by the page itself
            report(f"request failed: {request.url.partition('?')[0]}")

    def replied(reply: Any) -> None:
        address = reply.url.partition("?")[0]
        if reply.status >= 400 and not address.endswith("/favicon.ico"):
            report(f"HTTP {reply.status}: {address}")

    def logged(message: Any) -> None:
        if message.type == "error" and not message.text.startswith("Failed to load resource"):  # replied() tells it
            report(f"JavaScript error: {message.text}")

    with sync_playwright() as playwright:
        browser = _browser(playwright)
        if browser is None:
            raise PyptrError("Playwright found no browser (playwright install chromium)")
        page = browser.new_page(viewport={"width": PAGE_SIZE[0], "height": PAGE_SIZE[1]})
        page.set_default_timeout(PAGE_LIMIT * 1000)
        page.on("pageerror", lambda error: report(f"JavaScript error: {error}"))
        page.on("console", logged)
        page.on("requestfailed", failed)
        page.on("response", replied)
        idle = False
        try:
            try:
                page.goto(url)
                page.wait_for_function(_IDLE_JS, polling=100)
                idle = True
            except Slow:
                artifact.notes.append(f"The page was still loading or busy after {PAGE_LIMIT} s.")
            state = page.wait_for_function(_STATE_JS).json_value()  # evaluate() would wait for ever on a hung page
            for name, text in state["outputs"]:
                report(f"output error in {name}: {text}")
            if state["disconnected"]:
                report("the Shiny session disconnected: the server function failed")
            elif not state["connected"]:
                report(f"the Shiny session did not connect within {PAGE_LIMIT} s")
            file = artifacts_dir() / artifact.id / "run" / f"screenshot-v{artifact.version:03d}.png"
            file.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=file)
            artifact.screenshot = file
        except Exception as error:
            artifact.notes.append(f"The screenshot could not be captured: {_first_line(error)}")
        artifact.checks["session"] = False if artifact.errors else idle or None
        done.set()  # closing the browser can take half a minute
        browser.close()


def _browser(playwright: Any) -> Any:
    """Playwright's own Chromium, else the Chrome or Edge on this computer, else None."""
    from playwright.sync_api import Error

    for channel in (None, "chrome", "msedge"):
        with contextlib.suppress(Error):
            return playwright.chromium.launch(channel=channel, env=child_env(), timeout=PAGE_LIMIT * 1000)
    return None
