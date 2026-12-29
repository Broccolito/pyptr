"""The chat: reads what the person types and does it, on the thread that opened it."""

from __future__ import annotations

import builtins
import codecs
import contextlib
import os
import select
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from .. import _config, _lane, _registry, _store, _text
from .._describe import shape_of, size_text
from .._errors import MaxTurns, SetupError
from .._redact import redact
from .grammar import choices, mentions, parse
from .markdown import PLAN, Text, clean, render
from .render import Renderer, save_images

if TYPE_CHECKING:
    from .._session import Session
    from .._types import Image

RAN_TOKENS = 300
RAN_TEXT = "The user ran this Python code in the session (output as #> lines):"
SKILLS_TEXT = "The user names these skills. Read them before you start: {}"
GO_TEXT = "Go ahead."
YOLO_TEXT = (
    "Mode yolo: actions run without approval, also installing packages and changing files anywhere. You are still asked "
    "before a secret goes over the network or the project is deleted. The gate reads code; it is not a sandbox."
)
_AT_WORK = "running", "waiting"
_MODES = {"a": "auto", "e": "edits", "m": "manual"}


# ---------------------------------------------------------------- output


class Printed:
    """What code prints, in any pieces: whole rows go to the transcript, the rest is the row in progress."""

    def __init__(self, write: Callable[[str, str], None]) -> None:
        self.write, self.tail = write, ""
        self._lock = threading.RLock()  # threads print at once, and a signal handler may print in the middle

    def add(self, text: str) -> None:
        with self._lock:
            *rows, self.tail = (self.tail + text).split("\n")
            self.write("".join(self._row(row) + "\n" for row in rows), self._row(self.tail) if self.tail else "")

    def end(self) -> None:
        if self.tail:
            self.add("\n")

    @staticmethod
    def _row(row: str) -> str:  # a progress bar writes its row again after a carriage return
        from .._tools.output import clean as printed

        return ("    " + clean(printed(row.rstrip("\r").rpartition("\r")[2]))).rstrip()


@contextmanager
def captured(term: Any) -> Iterator[None]:
    """Lines written to descriptors 1 and 2, by C code, a child or another thread, go to the transcript."""
    saved = [os.dup(fd) for fd in (0, 1, 2)]
    out, into = os.pipe()
    null = os.open(os.devnull, os.O_RDONLY)
    lock, done = threading.Lock(), False
    shown = ""  # of the row in progress, when it is from here
    row = Printed(lambda rows, live: put(redact(rows), redact(live)))
    decode = codecs.getincrementaldecoder("utf-8")("replace").decode

    def put(rows: str, live: str) -> None:
        nonlocal shown
        before, shown = shown, live
        term.write(rows, live or ("" if term.live == before else term.live))

    def take() -> bool:
        """Read what is there. False when nothing is, or at the end."""
        nonlocal done
        with lock:
            if done or not _ready(out, 0):
                return False
            if data := os.read(out, 65536):
                row.add(decode(data))
            else:
                done = True
            return not done

    def pump() -> None:
        while not done:
            _ready(out, None)
            take()
        row.end()
        os.close(out)

    def drain() -> None:
        _flush()
        if sys.platform == "win32":  # nothing says whether a pipe is empty
            return
        end = time.monotonic() + 0.5  # a child may go on writing
        while take() and time.monotonic() < end:
            pass

    _flush()
    reader = threading.Thread(target=pump, name="pyptr-output", daemon=True)
    reader.start()
    try:
        for fd, new in enumerate((null, into, into)):
            os.dup2(new, fd)
        os.close(null)
        os.close(into)
        term.drain = drain
        yield
    finally:
        _flush()
        for fd, old in enumerate(saved):
            os.dup2(old, fd)
            os.close(old)
        reader.join(1)  # a child that still runs may hold the other end


def _ready(fd: int, timeout: float | None) -> bool:
    if sys.platform == "win32":  # select() takes only sockets there
        return True
    return bool(select.select([fd], [], [], timeout)[0])


def _flush() -> None:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()


@contextmanager
def debugging(term: Any) -> Iterator[None]:
    """While open, `breakpoint()` in the person's own code borrows the terminal. The agent's code has no debugger."""
    import pdb

    class Debugger(pdb.Pdb):
        def interaction(self, *args: Any, **kwargs: Any) -> None:
            with term.released():
                super().interaction(*args, **kwargs)

    def stop(*args: Any, **kwargs: Any) -> Any:
        if _lane.in_agent() or not term.person or os.name == "nt":
            return sys.breakpointhook(*args, **kwargs)
        keys, screen = open("/dev/tty"), open("/dev/tty", "w")  # noqa: SIM115  # open until the debugger ends
        return Debugger(nosigint=True, stdin=keys, stdout=screen).set_trace(sys._getframe(1))

    before, builtins.breakpoint = builtins.breakpoint, stop
    try:
        yield
    finally:
        builtins.breakpoint = before


# ---------------------------------------------------------------- what the model is told


def _ran(session: Session) -> str | None:
    """The prompt block about the code the person ran since the last prompt, the newest first when room is short."""
    kept: list[str] = []
    ran, left = session.state.pop("ran", []), RAN_TOKENS
    session.state.setdefault("told", {})[session.turns + 1] = ran  # for /retry
    for code, output in reversed(ran):
        note = "> " + code.strip("\n").replace("\n", "\n  ")
        if output.strip():
            note += "\n#> " + output.strip("\n").replace("\n", "\n#> ")
        note, cut = _text.middle(note, max(left, 0))
        if cut and kept:
            break
        kept.insert(0, note.rstrip("\n"))
        left -= _text.tokens(note)
    earlier = [f"({len(ran) - len(kept)} earlier omitted)"] if len(ran) > len(kept) else []
    return "\n".join([RAN_TEXT, *earlier, *kept]) if ran else None


def _wanted(session: Session) -> str | None:
    names = session.state.pop("wanted", [])
    return SKILLS_TEXT.format(", ".join(f"skill:{name}/SKILL.md" for name in names)) if names else None


def skills() -> list[str]:
    """The names of the skills that Peter can use."""
    from .._session import optional

    listing = optional("_skills", "skills")
    rows = listing() if listing else []
    return [str(row["name"] if isinstance(row, Mapping) else getattr(row, "name", row)) for row in rows]


# ---------------------------------------------------------------- the chat


class Chat:
    """One open chat. Commands added with `pyptr.command()` get it as their first argument.

    Attributes:
        session: The session that the next prompt goes to.
        term: The input line and the transcript; `term.released()` lends the terminal to other code.
    """

    def __init__(self, session: Session, *, plain: bool = False) -> None:
        from .commands import names

        self.session = session
        self.term: Any
        if plain or os.name == "nt" or not _is_terminal() or os.environ.get("TERM", "dumb") == "dumb":
            from .plain import Plain

            self.term = Plain()
        else:
            from .complete import TriggerCompleter
            from .composer import Composer, SafeHistory

            completer = TriggerCompleter(lambda: self.session.ns, names, skills)
            self.term = Composer(completer, SafeHistory(str(_config.home() / "history")))
        self.renderer = Renderer(self.term)
        self.term.more = self.renderer.whole
        _registry.prompt_block("user_ran", _ran, when="turn")
        _registry.prompt_block("user_skills", _wanted, when="turn")
        self.left = False  # /quit
        self._off: Callable[[], None] = lambda: None
        self.begin()

    def begin(self, session: Session | None = None) -> None:
        """Start with a session, or change to another one."""
        from .._session import ONE_CALL

        self._off()
        session = self.session if session is None else session
        self.session = session
        self._off = session.on("run_start", lambda event: self._started())
        self.unrecorded: list[dict[str, Any]] = []  # code of the person, until the session has a file
        self.first = {key: session.settings[key] for key in ONE_CALL if key in session.settings}  # for one prompt

    # ---- what a command uses

    def print(self, *values: Any) -> None:
        """Write values to the transcript."""
        self.renderer.say(" ".join(map(str, values)), "default")

    def ask(self, question: str, options: list[str] | None = None) -> str:
        """Ask the person. The answer is one of the options, or other words."""
        from .._types import Question

        return self.renderer.ask([Question(question, options or [])])[0]

    # ---- the loop

    def run(self) -> Session | None:
        with self.term, captured(self.term), debugging(self.term):
            self.term.label = self._label()
            self._work(self._welcome)
            while not self.left:
                self.term.label = self._label()
                if (text := self.term.read(self._idle)) is None:
                    break
                if text:
                    self.renderer.kind = "person"
                    self._work(self.take, text)
                    self.term.write("\n")
            at_work = [
                f"{row['kind']} {row['name'] or row['id']}" for row in _store.jobs() if row["status"] in _AT_WORK
            ]
            if at_work:
                self.renderer.say(f"still running: {', '.join(at_work)} · pyptr.jobs() lists them")
        return self.session if self.session.turns else None

    def _label(self) -> str:
        return "peter> " if self.session.mode == "auto" else f"peter[{self.session.mode}]> "

    def _work(self, do: Callable[..., Any], *args: Any) -> None:
        """Do something that Ctrl-C can stop, and show what goes wrong."""
        renderer, renderer.ended = self.renderer, False
        try:
            try:
                with self.term.working():
                    do(*args)
            finally:
                self.term.drain()
        except KeyboardInterrupt:
            if not renderer.ended:
                renderer.say("stopped")
        except (Exception, SystemExit) as error:  # a command may be the entry point of a program
            if not isinstance(error, MaxTurns):
                self.term.keep()
            renderer.error(redact(str(error) or type(error).__name__))

    def take(self, text: str) -> None:
        """Do what one input says."""
        from .commands import command

        entry = parse(text)
        if entry.kind == "command":
            command(self, entry.text, entry.args)
        elif not entry.text.strip():
            return
        elif entry.kind == "prompt":
            self.prompt(entry.text)
        else:
            self.execute(entry.text, told=entry.kind == "code")

    def _idle(self) -> None:
        """Answer what background sessions ask, and run the code of agents that work in this session."""
        for session in list(_store.live.values()):
            if session.status == "waiting" and session.parent is None and not session._questions.empty():
                self.renderer.say(f"background session {session.id} is {session.reason}")
                self._work(session.wait, 0)
                self.term.write("\n")
        if (server := sys.modules.get("pyptr._mcp.server")) and server._jobs:
            self.term.state = "another agent works"
            self._work(server.drain)  # so that Ctrl-C stops it

    def _welcome(self) -> None:
        import pyptr

        session, model = self.session, self.model()
        root = _config.project_root()
        parts = [
            f"pyptr {pyptr.__version__}",
            model,
            *([session.mode] if session.mode != "auto" else []),
            ".pyptr/ found" if root and (root / ".pyptr").is_dir() else "no .pyptr/",
        ]
        rows = [" · ".join(parts)]
        names = [name for name, x in session.ns.items() if name[:1] != "_" and not isinstance(x, _HIDDEN)]
        if names := [name for name in names if name not in ("peter", "In", "Out")]:  # of IPython
            rows.append(f"objects: {', '.join(names[:6])}" + (f" (+ {len(names) - 6} more)" if len(names) > 6 else ""))
        rows.append("/help lists commands · tab completes after / @ $ · ctrl-c twice leaves")
        if session.mode == "yolo":
            rows += ["", YOLO_TEXT]
        self.renderer.say("\n".join(rows))
        self.term.write("\n")
        if self.term.person:
            self.ready()

    # ---- the model

    def model(self) -> str:
        """The model of the next request."""
        from .._providers import resolve

        route = self.session.route
        try:
            return (route if isinstance(route, tuple) else resolve(route))[1].ref
        except SetupError:
            return "no model"

    def ready(self) -> bool:
        """Whether there is a model. When none is set up, the person is asked to do it now."""
        from .._providers import resolve

        if isinstance(self.session.route, tuple):
            return True
        try:
            resolve(self.session.route)
        except SetupError:
            if self.session.route is not None or not self.term.person:
                raise
            return self.setup()
        return True

    def setup(self, what: str | None = None) -> bool:
        """`pyptr.setup()` with the questions of the chat."""
        from .._setup import setup
        from .._tools.members import AskThrough

        result = setup(what, ask=AskThrough(self.renderer))
        self.renderer.say(result.message if result else f"{result.message} /setup starts it again.")
        return bool(result)

    # ---- a prompt

    def prompt(self, text: str, images: Sequence[Image] = ()) -> None:
        """Send a prompt, and offer to carry out a plan."""
        from .._gateway import undone
        from .._session import Input

        session = self.session
        if session.status in ("running", "waiting"):  # in the background
            session.steer(text)
            self.renderer.say(f"sent to {session.id}, which runs in the background")
            return
        self.term.state = "thinking"  # at once, and what is typed from here on steers
        if not self.ready():
            return
        self._attach(text)
        runs = session.runs
        before = session.configure({"max_turns": _config.get("max_turns_console"), **self.first})
        try:
            with undone(session, before):
                session.put(Input("prompt", text, list(images)))
                session.go()
        finally:
            if session.runs > runs:
                self.first = {}
        planned = session.mode == "plan" and session.status == "done" and PLAN[0] in session.text
        if planned and self.term.person and not self.term.queued():
            self._after_plan()

    def _after_plan(self) -> None:
        width = self.term.width()
        question = render(Text("? Carry out the plan?", "bold"), width)
        keys = "[a]uto · [e]dits · [m]anual · [k]eep planning, or say what to change"
        self.renderer.kind = "question"
        text = self.term.ask("\n" + question + render(Text(keys), width, 4))
        choice = choices(text, [*_MODES.values(), "keep planning"])
        if choice in _MODES.values():
            self.session.mode = choice
            self.prompt(GO_TEXT)
        elif choice and choice != "keep planning":
            self.prompt(choice)

    def _attach(self, text: str) -> None:
        """Say what each `@name` and `$name` stands for, and hand over the objects."""
        session, said = self.session, []
        attached: dict[str, Any] = {}
        wanted: list[str] = []
        for mark, name in mentions(text):
            root, path = name.partition(".")[0], os.path.expanduser(name)
            if mark == "$":
                if name in skills():
                    wanted.append(name)
                    said.append(f"$ {name} (skill)")
            elif os.path.isdir(path):
                said.append(f"@ {name} (folder)")
            elif os.path.isfile(path):
                said.append(f"@ {name} ({size_text(os.path.getsize(path))})")
            elif root in session.ns:
                x = attached[root] = session.ns[root]
                said.append(f"@ {root} ({', '.join(filter(None, [type(x).__name__, shape_of(x)]))})")
            else:
                said.append(f"@ {name} not found, sent as text")
        if said:
            self.renderer.say("\n".join(said))
        session.state["wanted"] = wanted
        if attached:
            session.state["attached"] = attached

    # ---- the person's own code

    def execute(self, code: str, *, told: bool = True) -> None:
        """Run the person's code in the namespace of the session, as at the Python prompt."""
        from .._evaluate import evaluate
        from .._types import EvalResult, to_json

        session, renderer = self.session, self.renderer
        printed = Printed(lambda rows, live: renderer._put("output", rows, live))
        self.term.state = "python"
        interrupt = None
        try:
            result = evaluate(code, session.ns, on_output=printed.add)
        except KeyboardInterrupt as error:
            if not isinstance(getattr(error, "result", None), EvalResult):
                raise
            interrupt, result = error, error.result  # type: ignore[attr-defined]
        printed.end()
        for path in save_images(session, result.images):
            renderer.say(f"  figure  {path}", kind="output")
        if told:
            session.state["ran"] = [*session.state.get("ran", []), (redact(code), redact(result.output))][-20:]
        entry = {
            "type": "code",
            "turn": session.turns,
            "by": "user",
            "code": code,
            "status": result.status,
            "output": result.output,
            "outputs": result.outputs,
            "images": len(result.images),
            "changes": to_json(result.changes),
            "elapsed": round(result.elapsed, 3),
            "record": True,
        }
        self.unrecorded.append(entry)
        if session.messages:  # else the first prompt makes the file
            self._record()
        if interrupt:
            raise interrupt

    def _started(self) -> None:
        """A run begins: what the person ran before it is recorded first."""
        self.session._undone.clear()
        self._record()

    def _record(self) -> None:
        names = set(self.session._names)
        for entry in self.unrecorded:
            self.session.append(entry)
        self.session._names = names  # `session.objects` are those of the agent
        self.unrecorded.clear()


_HIDDEN = (type(sys), type, type(lambda: 0), type(len))  # modules, classes and functions are not listed as objects


def _is_terminal() -> bool:
    try:
        return os.isatty(0) and os.isatty(1)
    except OSError:
        return False
