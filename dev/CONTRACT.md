# pyptr interface contract

Authority, highest first: this file, `dev/DESIGN.md`, the brief of the unit (`dev/briefs/`). A brief is
normative for the behaviour of its area (texts, limits, wire formats, lessons) wherever this file is silent.
`src/pyptr/_types.py` and `src/pyptr/_errors.py` are part of the contract: import from them, do not redefine.

## 1. Resolutions

These settle the conflicts the briefs raised against DESIGN.md.

| # | Topic | Rule |
|---|---|---|
| R1 | One lane | Agent code runs one call at a time per process (`_lane.EXEC_LOCK`), on the thread that runs the session's loop: the caller's thread for a foreground run, the session's own thread for `background=True`. Model requests of parallel sessions run concurrently; their tool calls are marshalled to the coordinating thread through a `Lane`. Nothing claims parallel execution of agent code. |
| R2 | Namespace | The namespace is the globals of the first calling frame outside pyptr, the standard library and installed packages. From a function: a flat session dict seeded with that frame's globals then locals; after each run, the function's existing variables that were rebound are written back (`f_locals`; `PyFrame_LocalsToFast` on 3.12), and names the function does not have stay in `session.objects`. Module globals are never rebound from a function call. A sub-agent gets a `Layer`: a flat copy of the parent's names plus its own, refreshed before each call. `ns=` overrides everything. `peter` is put into the namespace only when the name is free. |
| R3 | Context objects | Positional arguments after the prompt are context objects; the model is told their names, found by identity in the namespace, else from the call-site source, else `data`, `data2`. Unknown keyword arguments are context objects under that name; a keyword within edit distance 2 of an option raises `TypeError` naming the option. No `{name}` interpolation: f-strings do it. |
| R4 | Result | `peter("...")` returns a `Session`. `repr(session)` is one status line; `str(session)` is the answer. `bool(session)` raises `TypeError`. `session.value` is the object passed to `peter.ret()`, by reference. `session.objects` maps the names the agent added or rebound to the live objects. A run that ends in `error`, `blocked`, `budget` or `max_turns` raises the matching exception with `.session` attached; Ctrl-C settles the run as `aborted`, then `KeyboardInterrupt` propagates in scripts and the console returns to its prompt. |
| R5 | Limits | No default token or cost limit. `max_turns` (model requests per run) is 50, 200 for a console prompt; nested `peter()` calls per evaluation 20; sub-agent depth 1 (setting, at most 2); 8 active sub-agents. |
| R6 | Gate | Two layers, both in `_gate`. Before a call: a static `ast` pass applies the refusals (exit, stdin, debugger), user rules, the secret and environment-dump checks, the compiled writers the hook cannot see (pandas `to_parquet`, pyarrow, polars, h5py, duckdb: a short list), and the mode: in `manual` and `edits` code that is not on the read-only list is shown and asked once, and that yes covers what the code then does, except what `auto` would ask about too; `plan` runs read-only code and assignments to new names in a throwaway `dict(ns)` and refuses the rest. During a call: one `sys.addaudithook` hook, installed on first need and idle outside agent code, bound through a `ContextVar` and carried into the threads the code starts, applies the path, process and network policy to the real operation and asks or refuses there (a question names the operation and its line). A refusal raises `Denied` (a `BaseException`), is appended to `guard.notes` and is reported in the tool result even when the code caught it; lines before the refused one have run. With nobody to ask, a call that would ask is refused with its reason and the run continues (`noninteractive_ask="deny"`, default; `"stop"` ends the run as `blocked`). The gate is advisory: compiled extensions, child and worker processes and sub-interpreters can write without an audit event; the docs say so. Agent code is compiled under the file name `<peter-N>`; the gate finds the agent's line by that prefix. |
| R7 | Rules | Rule grammar: `python(fn:NAME)`, `python(category:NAME)`, `sh(GLOB)`, `sql(KEYWORD)`, `read(PATH_GLOB)`, `write(PATH_GLOB)`, `net(HOST_GLOB)`, `mcp(SERVER.TOOL)`, `level<=N`. Lists `deny`, `ask`, `allow`; deny wins. Risk levels 0 (read) to 4 (critical). |
| R8 | Undo | Per python call: a shallow copy of the namespace dict (restores rebinding and deletion), a pre-image of each mutable object the code names (registered copiers by type, within `undo.capture_max` per object and `undo.memory` in total), and a journal of files: the old content of each file the hook or the file tools see changed (first touch per path; a hard link for a deleted or replaced file, a clone or a bounded copy for one edited in place; renames as moves; secrets never kept), plus the files named in the code for compiled writers and commands. A bounded stat scan of the project is taken when the first process starts or a compiled writer is named, and again after the call, and names files that changed outside the hook. Undo is conservative: a file changed since the call is left alone and named. Everything that cannot be restored is named with its reason. `session.rewind()`, `/undo`, `/redo`. |
| R9 | System 1 values | One input gives a `Decision` scalar: `Yes`/`No` (an `int` subclass), `Choice` (`str` subclass) or `Score` (`float` subclass), each with `.prob`, `.probs`, `.confidence`. No usable answer gives `NoAnswer`, whose `bool()` raises `NoAnswerError`. A list, tuple or array gives `Decisions` (a list subclass with `.prob`, `.to_numpy()`, `.to_pandas()`). A pandas or polars Series or DataFrame gives a Series of the same library aligned to its index (nullable boolean, categorical or float), so `df[answers]` works; `pyptr.prob(x)` returns the probabilities for all three. Emulation through a chat model is opt-in (`emulate:` prefix) and marked uncalibrated. Answers are cached per element under `.pyptr/cache/s1/`. With `model` omitted, `choices=`, `levels=`, `threshold=`, `min_confidence=`, `uncertain=` or `returns=` of `bool`, `Enum` or `Literal` select the configured System 1 model. |
| R10 | Recording | Every top-level session writes `.pyptr/sessions/<UTC time>_<id>.jsonl` (the source for resume) and beside it `<same>.ipynb`, appended cell by cell (a checked constant tail; a file an editor saved is reloaded and replaced atomically) and never regenerated. Model text is defanged before it reaches a notebook, live or recorded: raw HTML outside code is escaped with a real Markdown parser (`_notebook.defang`, markdown-it-py), because a notebook runs scripts found in Markdown outputs. The import line is written before the first cell that uses `peter`, not at the top. `.pyptr/.gitignore` holds `*`. When the working directory is the home directory or not writable, both go to a per-process temporary directory removed at exit. No question is asked. The notebook is self-sufficient: prompts and answers are Markdown cells, executed code is code cells with outputs, failed code is tagged `raises-exception`, refused and undone code is Markdown, sub-agent code is kept in cell metadata. |
| R11 | Replay | `pyptr.replay(file)` runs a recording's code in order in the current namespace with no model call. A script or notebook with `peter()` calls replays them when `replay="replay"` (argument, `PYPTR_REPLAY`, or `pyptr.record(path)` bound to an existing recording); the key is the prompt hash plus its ordinal in the script run or notebook cell. Modes `auto` (replay when a fresh recording exists, else live), `replay` (never call a model; error when missing), `live`, `off`. `pyptr.record(path)` writes the recording where you say (`.ipynb`, `.py` percent format, `.qmd`); `pyptr.export(src, dst)` writes a plain script. pyptr does not write agent code into the script you are running (gptr does); `dev/PARITY.md` records it. |
| R12 | Compaction | Starts at `min(0.6 * window, 200000)` tokens (`compact_at=[0.6, 200000]`; unknown window counts as 200,000; reserve capped at half the window), again only after 20% regrowth, and once on a provider overflow error. Never on the Claude Code or Codex routes. The summary is appended; the originals stay in the jsonl. The environment note names the notebook file and tells the model to search it. `peter.compact()` and `/compact` start one. |
| R13 | Sub-agents | `peter("...")` inside agent code starts a child session: the running model, mode never looser, namespace `dict(parent_ns)` (reads the parent's objects, writes its own names), result `child.text`, `child.value`, `child.objects`. `pyptr.parallel(items, ...)` takes prompts, unstarted sessions (`peter(..., run=False)`) or a dict of them and returns a `Team` (a `Session` whose `members` map names to sessions). `peter(prompt, xs, parallel=n)` fans one list-like object over n children. `agents=` names a team from agent definitions. |
| R14 | Background | `background=True` returns the running session; its loop and code run on its own thread under the lane lock. It cannot prompt: an approval sets status `waiting` until `session.wait()` or the console answers. Ctrl-C does not reach it; `session.cancel()` does. |
| R15 | Keys | Console: Enter sends, or steers while a run is active; Tab queues a follow-up; Ctrl-C aborts the run and keeps the draft, and exits the console at an empty idle prompt on the second press. No pause menu in the console. Text typed before a question is never taken as its answer. Completion opens only after a trigger: `/` commands, `@` files and objects, `$` skills, `peter.` members. The chat owns the terminal while it is open (one prompt_toolkit application on its own thread; the agent stays on the main thread); on Windows and on dumb terminals the plain mode is used. Questions from several sessions are asked one at a time. Jupyter: the stop button pauses and opens a box (Enter continues, text steers, `stop` ends); a second press, or nobody to ask, ends the run and the queued cells; in VS Code the first press ends the run. `%peter text` from a subshell console steers a running cell. |
| R16 | Plan mode | `mode="plan"` and `/plan`. After a plan the console offers `[a]uto / [e]dits / [m]anual / [k]eep planning`. No implicit hand-off to the next call: `session("Go ahead.", mode="auto")`. |
| R17 | Model routes | Adapters: `anthropic`, `openai-responses`, `openai-chat` (every OpenAI-compatible endpoint, Ollama and Azure included), `google`, `bedrock` (Converse with SigV4, and bearer keys), `claude-code`, `codex`, `fake`. Providers, aliases, defaults and prices are data (`data/models.json`), never matched in code. Ollama is local-only by default. Codex runs with its own shell off and a read-only sandbox so the gate, undo and recording see every action. |
| R18 | Consent and trust | First use of a remote provider needs the person's consent, stored in user settings only; `setup()` asks it; with nobody to ask the call fails with the line that records it (`pyptr setup <provider> --ack`). A project's instruction files, settings, MCP file, skills, agents, plugins and `.env` are used only after `pyptr.trust()`; an untrusted project can only tighten settings. Model code cannot change configuration, consent, trust or credentials. |
| R19 | Files | User: `~/.pyptr/` (or `$PYPTR_HOME`): `settings.json`, `auth.json` (0600), `trust.json`, `mcp.json`, `skills/`, `agents/`, `plugins/`, `serve/serve-<pid>.json` (0600), `cache/`. Project: `.pyptr/`: `settings.json`, `PETER.md`, `mcp.json`, `skills/`, `agents/`, `sessions/`, `cache/`, `artifacts/`. Instruction files read: `AGENTS.md`, `CLAUDE.md`, `.pyptr/PETER.md`. Skills and agents are also discovered in `.claude/`, `.codex/` and `.agents/`. Settings are JSON. |
| R20 | MCP server | `pyptr.serve()` starts an HTTP server thread on loopback with a bearer token (requests with an `Origin` header are refused) and writes the discovery record. `pyptr mcp` is the stdio server: it attaches to the one served session of this project, or lists several, or runs its own namespace when none is served; every result names the session it ran in. Tools: `status`, `inspect` (read-only), `python`, `history`, `sessions`, `steer`, `setup_guide`. No tool takes a key, an address or consent, and none calls a model. Its gate never prompts: what would ask is refused with what the person can do. Served code runs on the main thread when it is idle (kernel loop, IPython prompt loop, the plain prompt's input hook, or `serve(block=True)` in a script), with output captured; when the session is busy for 5 s the call is refused and never runs late. `status`, `history` and `steer` answer at once from the server thread. |
| R21 | Palette | Ink `#1c1e22`, cream `#f3f1ec`, System 1 gold `#d9a53a`, System 2 blue `#4f81b6` (dark surfaces: `#efede7`, `#e0b04a`, `#6a9bd0`), text accent on white `#3b6894`, errors `#b85450` (gptr's red), hints `#878787`. Gold is for marks, bars and dark surfaces, never text on a light background (contrast 2.2). Console, cheat sheet, figures and logo use only these; `NO_COLOR` is honoured. |
| R22 | Module names | Implementation modules are private (`_name.py`, `_pkg/`), so no module shares a name with a public function. `pyptr/__init__.py` exports lazily (PEP 562). `import pyptr` imports nothing outside the standard library. |
| R23 | Dropped | gptr features with no counterpart are listed in `dev/PARITY.md` with the reason: bare-identifier arguments, `{name}` interpolation, code written into the running script, `peter$script`, `peter$knit`, the worker backend, Chrome ownership code, value copies, R-specific copy-safety. Each unit adds its own lines to its report; the integrator writes the file. |

## 2. Layout and build units

```
src/pyptr/
  __init__.py      lazy exports (integrator)          _types.py _errors.py   contract (frozen)
  _config.py _registry.py _redact.py _text.py _lane.py                      A1
  _evaluate.py _workspace.py _describe.py                                    A2
  _gate.py _undo.py data/readonly.txt data/risk.json                         A3
  _providers/__init__.py _http.py fake.py _usage.py data/models.json(.gz)    A4
  _tools/files.py search.py proc.py output.py                                A5
  _loop.py _session.py _store.py _gateway.py _ui.py                          B1
  _prompt.py _compact.py data/prompts/                                       B2
  _tools/__init__.py python.py members.py                                    B3
  _providers/anthropic.py bedrock.py                                         C1
  _providers/openai.py google.py                                             C2
  _providers/claude_code.py codex.py                                         C3
  _system1.py                                                                C4
  _setup.py _auth.py                                                         C5
  _notebook.py _replaying.py _loops.py                                       C6
  _mcp/client.py config.py                                                   C7
  _mcp/server.py bridge.py  plugins/ (Claude Code, Codex, Biorouter)         C8
  _console/                                                                  C9
  _jupyter.py                                                                C10
  _team.py _skills.py _plugins.py data/skills/ data/agents/                  C11
  _harness.py _coach.py _child.py                                            C12
  _app.py                                                                    C13
  cli.py  py.typed                                                           integrator
tests/  conftest.py (B1 extends), test_<module>.py per unit
```

Waves: A1-A5 together; then B1-B3 together; then integration to milestone M1 (the north-star examples of
brief 15 run offline on the fake provider); then C1-C13 together.

## 3. Interfaces between units

Signatures are exact. Private helpers are the owner's business.

### A1 `_config`, `_registry`, `_redact`, `_text`, `_lane`

```python
# _config
DEFAULTS: dict[str, Any]                     # every setting and its default (brief 09 section 2.13 and R5, R12)
def home() -> Path                            # ~/.pyptr or $PYPTR_HOME; created on first write only
def project_root(start: Path | None = None) -> Path | None   # nearest parent with .pyptr, .git or pyproject.toml; None in the home directory
def project_dir(*, create: bool = False) -> Path | None      # <root>/.pyptr, with .gitignore "*" when created
def sessions_dir() -> Path                    # R10
def get(key: str) -> Any                      # call > session > project (if trusted) > user > DEFAULTS
def override(**settings: Any) -> ContextManager[None]         # per-call layer (contextvar)
def config(*, scope: str = "session", **changes: Any) -> Mapping[str, Any]   # public pyptr.config; scope session|project|user
def trusted(root: Path | None = None) -> bool
def trust(path: str | Path | None = None, *, revoke: bool = False) -> None   # public
def consent(provider: str) -> bool
def set_consent(provider: str, ok: bool = True) -> None
def can_ask() -> bool                         # a person can answer a question now (tty, or a kernel that allows stdin)
def in_agent() -> bool                        # True while agent code is running on this thread (set by _lane)

# _registry: one registry for everything that can be added
def tool(fn=None, *, name=None, description=None, schema=None, model_facing=True, readonly=False)  # public decorator; schema from signature and docstring
def add_tool(tool: Tool) -> None
def tools() -> dict[str, Tool]
def member(name: str, factory: Callable[[], Any]) -> None     # adds peter.<name>; factory is called on first use
def members() -> dict[str, Callable[[], Any]]
def hook(event: str, fn=None, *, matcher=None)                 # public decorator; fn(event: Event) -> dict | None
def emit(event: Event, listeners: Iterable[Callable] = ()) -> list[dict]   # never raises; a failing hook becomes a notice
def command(name: str, fn=None, *, help: str = "")             # public; fn(console, args: str) -> None
def commands() -> dict[str, Command]
def provider(name: str, factory=None, **meta)                   # public; forwards to _providers.register
def prompt_block(name: str, fn, *, when: str = "first")        # fn(session) -> str | None; when: system | first | turn
def prompt_blocks(when: str) -> list[tuple[str, Callable]]
def policy(fn)                                                  # public; fn(op: Op) -> Verdict | None, consulted by the gate first
def policies() -> list[Callable]
def listing() -> list[dict[str, str]]                           # public pyptr.registry(): kind, name, source

# _redact
def register_secret(name: str, value: str) -> None
def redact(text: str) -> str                  # public; known secret values and key patterns become [secret:NAME]
def scrub(path: str | Path, *, write: bool = False) -> list[str]   # public
def is_secret_name(name: str) -> bool
def child_env(extra: Mapping[str, str] | None = None, *, keep: Iterable[str] = ()) -> dict[str, str]

# _text
def tokens(text: str) -> int                  # estimate
def middle(text: str, budget: int, *, head: float = 0.4) -> tuple[str, bool]   # keep head 40% and tail 60% of a token budget
def count(n: int | None) -> str               # 950, 1.2k, 3.4M, "unknown"
def money(x: float | None) -> str
def closest(word: str, options: Iterable[str], *, distance: int = 2) -> str | None

# _lane
EXEC_LOCK: threading.RLock
class Lane:
    def call(self, fn: Callable[[], T]) -> T              # run fn on the owner thread; from the owner thread, directly
    def pump(self, done: Callable[[], bool]) -> None      # owner thread: serve queued calls until done()
def current() -> Lane                                      # the lane of the running session, else a direct lane
def agent_code() -> ContextManager[None]                   # holds EXEC_LOCK and marks the thread as running agent code
```

Built. Additions (signatures as implemented; `dev/reports/harden-A1.json` has the rest):

```python
# _lane
def person() -> ContextManager[None]            # a person's own answer is being stored: config, trust and consent are allowed inside it
def use(lane: Lane) -> ContextManager[None]     # B1 sets the running lane
def in_agent() -> bool
# _config   (DEFAULTS uses flat dotted keys: "undo.turns"; compact_at is always a list)
def layers(key: str) -> list[tuple[str, Any]]   # (layer, value) for list settings such as permissions.allow; do not change the lists
def trust_state(root: Path | None = None) -> tuple[bool | None, list[str]]   # None: never asked; False: the person said no
def write_file(path: Path, text: str, *, private: bool = False) -> None      # atomic
def locked(path: Path, *, timeout: float = 10) -> ContextManager[None]       # not reentrant
def read_object(path: Path) -> dict[str, Any]
def update_object(path: Path, change: Callable[[dict[str, Any]], None], *, private: bool = True) -> str
# _redact
class Redactor: feed(chunk: str) -> str; flush() -> str      # for streamed text
# _registry
def loading(source: str) -> ContextManager[None]               # records the source; rolls back registry entries on failure
@dataclass
class Command: name: str; fn: Callable; help: str = ""
```

Rules that follow: config(), trust(), set_consent() and public registry additions raise `PermissionDenied` while
agent code runs on the thread. Session threads start with `contextvars.copy_context().run`. A `tool_start` hook
answers `{"decision": "block", "reason": ...}` or `{"args": {...}}`; any decision other than `allow` blocks.
Redact before truncating. `sessions_dir()` creates the folder; listing code uses `project_dir() / "sessions"`.

### A2 `_evaluate`, `_workspace`, `_describe` (and `_typed`, contract code)

```python
# _typed (written; shared by A2 and A3)
def typed(default) -> Callable                  # dispatch on the first argument's class; .register(*classes_or_"package.Class"), .find(cls)
# _evaluate
CODE_PREFIX = "<peter-"                         # agent code is compiled as "<peter-N>"; the gate finds the agent's line by it
def evaluate(code: str, ns: dict, *, timeout: float | None = None, cancel: threading.Event | None = None,
             on_output: Callable[[str], None] | None = None, loop: Any = None) -> EvalResult
# Never raises except KeyboardInterrupt (after filling the result into exc.result). Statement by statement,
# stops at the first error, shows the last expression as Jupyter does, top-level await works (a loop kept per
# thread; inside a running loop a helper thread turns it; `loop=` is the caller's loop for peter.aio), figures made
# by this call come back as PNG images and as nbformat outputs, the traceback starts at the agent's frames.
# Does not gate and does not hold EXEC_LOCK: the caller does. Captures only output written in this call's context:
# sys.stdout, sys.stderr and sys.stdin are proxies routed by a ContextVar while an evaluation runs, and
# threading.Thread.start is patched for that time so a thread started by agent code runs in a copy of the
# starter's context (capture and the gate's ContextVar follow it). input() raises EOFError; `!cmd` runs as a
# captured subprocess. Denied passes through as status "blocked", a stop as "interrupt" or "timeout".
def stop(ns_or_thread: Any = None) -> None      # interrupt the evaluation that is running (signal on the main thread, async exception elsewhere), repeated until the code has stopped: one signal can land between Python's last check and a system call and be lost (prototype 19)
def result_text(result: EvalResult, *, budget: int) -> str      # the one way a python result is printed for the model
def real_stdout() -> TextIO                    # the stream before capture, for front ends
# _workspace
def caller_frame() -> FrameType                # first frame outside pyptr, the standard library and installed packages
def of_frame(frame: FrameType) -> dict[str, Any]               # the frame's globals, or for a function a flat dict of globals then locals
def write_back(frame: FrameType, before: Mapping[str, Any], ns: Mapping[str, Any]) -> dict[str, Any]   # rebinds the function's own variables; returns what it wrote
class Layer:                                    # a sub-agent's namespace: .ns (flat dict), own(), refresh(), trim()
def snapshot(ns: Mapping[str, Any]) -> Snapshot                # cheap, never raises, keeps no reference to data
def diff(before: Snapshot, after: Snapshot) -> Changes
def workspace_block(ns: Mapping[str, Any], *, budget: int = 600, focus: Iterable[str] = ()) -> str
def environment_block(*lines: str) -> str      # Python, platform, working directory, installed packages that matter, then the caller's extra lines; like workspace_block it returns its tags too
def mark() -> int                              # the place in the person's history now, for user_ran
def user_ran(since: Any) -> list[str]          # code the person ran since the mark (IPython history), else []
def add_assigned(changes: Changes, before: Snapshot, body: Any) -> None   # names the code assigns count as modified
# _describe
@typed
def describe(obj: Any, *, budget: int = 150) -> str            # public; pyptr.describer = describe.register (a class or "package.Class")
def nbytes(obj: Any) -> int | None             # honest size without walking data
def shape_of(x: Any) -> str | None; def size_text(n: int | None) -> str
# describe.register wraps each describer: it may take only x, or x and budget, and the default is used when it fails.
# result_text already redacts and caps (through _tools.output.cap): callers do not cap again.
```

`EvalResult.outputs` holds nbformat output dicts in order (stream, execute_result with rich reprs, display_data,
error); `output` is their plain text; B3 stores both in the `code` entry and C6 writes `outputs` into the notebook
unchanged. `preimage` (A3) is a `typed` function too: `pyptr.preimage.register("package.Class")`. `_evaluate` and
`_undo` are imported at the first call, never at `import pyptr`.

The order of one python call (B3): `check_code`, `decide(verdict, guard, tool="python", detail=code)`,
`Checkpoints.before`, `with armed(guard)` (it clears `guard.notes` and `guard.spawned`), `evaluate(..., cancel=)`,
`Checkpoints.after(ns, spawned=guard.spawned)`; in plan mode the code runs in `dict(ns)`. Report `guard.notes` even
when the status is ok (agent code can catch `Denied`). On KeyboardInterrupt read `getattr(exc, "result", None)`.
`on_output`, UI work and every file pyptr itself touches from inside a call run under `_gate.trusted()`;
`guard.ask` is called while output is captured, so front ends write to `real_stdout()`. `RewindReport(restored,
not_restored, checkpoints)`: the two dicts map `object <name>` and `file <path>` to a reason or state.

### A3 `_gate`, `_undo`

```python
MODES = ("plan", "manual", "edits", "auto", "yolo")
@dataclass
class Verdict: action: Literal["allow", "ask", "deny"]; reason: str = ""; level: int = 0; summary: str = ""; rule: str | None = None
@dataclass
class Op: kind: Literal["read", "write", "delete", "spawn", "net", "chdir", "env", "stdin", "exit", "import", "sql"]; target: str; detail: str = ""
@dataclass
class Guard:                                    # one per run
    mode: str; root: Path | None; rules: Rules
    ask: Callable[[Approval], Answer] | None    # None: nobody to ask
    on_write: Callable[..., None] | None = None      # on_write(path, *, going=False, to=None) before the first change to a file (undo): Checkpoints.save_file
    on_spawn: Callable[[str, str], None] | None = None   # (command, folder) before a process starts: Checkpoints.save_command
    blocked: bool = False                       # nobody could answer and noninteractive_ask is "stop": B1 ends the run as blocked
    notes: list[str]                            # refusals and limits to report to the model
    spawned: bool = False                       # a process was started during the call
def check_code(code: str, guard: Guard, ns: Mapping[str, Any]) -> Verdict     # static pass
def check_tool(name: str, args: Mapping[str, Any], guard: Guard, *, level: int | None = None) -> Verdict   # read, edit, write, ask, registered tools, mcp
def check_command(cmd: str | Sequence[str], guard: Guard, *, cwd: str | os.PathLike[str] | None = None) -> Verdict   # peter.sh, peter.bg: called before trusted(), the command then runs under trusted()
MODES_TEXT: str; POLICY_TEXT: str              # the general mode paragraph for the prompt; the printable policy for the docs
def decide(verdict: Verdict, guard: Guard, *, tool: str, detail: str = "") -> str | None   # asks when needed; returns None to go on, or the refusal text
def armed(guard: Guard) -> ContextManager[None]                # audit hook active for this thread and its children
def trusted() -> ContextManager[None]                          # pyptr's own file and network work is not gated
def rules(*, scope: str | None = None) -> Rules
def permissions(*, allow=None, ask=None, deny=None, remove=None, scope="project") -> Rules   # public
def risk(code: str, *, kind: str = "python") -> Risk           # public: level, label, reasons
def mode_text(mode: str, *, can_ask: bool) -> str              # the <mode> block

class Checkpoints:                              # one per session; Checkpoints(store: Path | None = None)
    def before(self, ns: dict, code: str | None, *, label: str, turn: int) -> int      # checkpoint id
    def save_file(self, path: Path, *, going: bool = False, to: Path | None = None) -> None   # keep the old content once per checkpoint
    def save_command(self, command: str, folder: str) -> None
    def after(self, ns: dict, *, spawned: bool = False) -> list[str]                   # notes: what cannot be undone
    def rewind(self, ns: dict, to: int | None = None) -> RewindReport                  # None: one step
    def redo(self, ns: dict) -> RewindReport
    def list(self) -> list[dict[str, Any]]
@typed
def preimage(obj: Any) -> Callable[[], None] | None            # returns a function restoring obj in place, or None; register by class or "package.Class"
```

### A4 `_providers`, `_usage` (built; signatures as implemented)

```python
def register(name: str, factory: Callable[[], Provider], *, env: Sequence[str] = (), base_url: str | None = None, local: bool = False) -> None
def resolve(ref: str | Provider | None = None, *, kind: str = "chat") -> tuple[Provider, ModelInfo, str | None]
# "sonnet", "anthropic/claude-sonnet-5-5", "openai/gpt-x:high" (":level" is thinking); None is the configured default.
# A named model is returned whatever its kind (`kind` only picks the default): callers check `model.kind`.
# Raises SetupError that names the fix: 'No key for OpenAI. Run pyptr.setup("openai").' Does not check consent (B1 does).
def providers() -> list[dict[str, Any]]         # public: name, ready, why, models
def models(provider: str | None = None, *, kind: str | None = None) -> list[ModelInfo]   # public
def key_for(provider: str) -> str | None        # environment first, then _auth.stored_key(provider) (C5); origin-bound
def record(name: str) -> ProviderRecord
@dataclass
class ProviderRecord: name: str; api: str; label: str; base_url: str | None; env: tuple[str, ...]; local: bool; default_model: str | None; extra: dict
# An adapter (C1-C4) is a class built as Adapter(record), with `.name = record.name`, found through
# ADAPTERS = {api: "module:Class"}: anthropic:Anthropic, bedrock:Bedrock, openai:OpenAIResponses, openai:OpenAIChat,
# google:Google, claude_code:ClaudeCode, codex:Codex, and api "system-one" -> _system1:SystemOne. Construction makes
# no request. Wire switches are in record.extra under gptr's names; an absent one means the default of brief 05.
# A decision provider also has decide(state: dict, question: dict) -> dict (reply body of brief 07 section 2.4).
# _providers/fake.py
def fake(script=None, *, name: str = "fake", kind: str = "chat") -> Provider   # public pyptr.fake; import from pyptr._providers.fake
# _providers/_catalog.py
def find(provider: str, id: str) -> ModelInfo | None
def facts(model: ModelInfo) -> dict[str, Any]   # levels, effort, budget, structured, temperature, cache_min, caps; {} when unlisted
def level(model: ModelInfo, wanted: str | None) -> str | None
def rates(model: ModelInfo, prompt: int = 0) -> tuple[float | None, ...]
# _http: the only module that imports httpx2 (MCP, OAuth and setup use it through here)
def client() -> httpx2.Client
def send(method: str, url: str, *, headers: Mapping[str, str] | None = None, json: Any = None, timeout: float = 30) -> httpx2.Response
def stream_sse(method: str, url: str, *, headers: Mapping[str, str], json: Any, cancel: threading.Event,
               timeout: float = 120) -> Iterator[tuple[str, str]]   # (event, data); splits on bytes; raises ProviderError
def stream_bytes(method: str, url: str, *, headers: Mapping[str, str], json: Any, cancel: threading.Event,
                 timeout: float = 120) -> Iterator[bytes]           # json may be bytes (signed bodies go unchanged)
def with_retries(fn: Callable[[], T], *, cancel: threading.Event, on_retry=None) -> T      # only before the first delta
def failed(request: Request, error: Exception, content: Sequence[Block] = (), *, usage: Usage | None = None) -> Message
def retryable(text: str) -> bool
class HttpError(ProviderError): retry_after: float | None
# Adapters call with_retries(lambda: self._events(request), cancel=request.cancel, on_retry=request.options.get("on_retry")),
# catch RecursionError as well as ValueError when parsing streamed JSON, and turn NaN or Infinity in tool arguments
# into an error.
# _usage
class Ledger:                                   # one per session; Ledger(parent) adds to the parent too
    rows: list[Usage]
    def __init__(self, parent: Ledger | None = None) -> None
    def add(self, usage: Usage) -> None
    def totals(self) -> Usage
    def check(self, budget: Mapping[str, float] | None) -> None    # raises BudgetExceeded; an unknown cost never trips a cost budget
def price(usage: Usage, model: ModelInfo, *, hour_write: int = 0) -> float | None
```

B1 owes A4: child ledgers through `Ledger(parent)`; `usage.cost = price(usage, model)` when it is None;
`request.options["on_retry"]` emitting `retry` events; the consent check; a notice when a model is not in the
catalogue (`_catalog.facts(model) == {}`) and, once, when a cost budget is set for a model with no known price.
Full reports of built units: `dev/reports/`.

### A5 `_tools.files`, `search`, `proc`, `output`

Pure functions; the gate and undo are applied by their callers (B3).

```python
def read(path, *, offset: int | None = None, limit: int | None = None) -> ToolResult      # text with no line numbers; images as Image
def edit(path, edits: Sequence[Mapping[str, str]]) -> ToolResult                             # all or nothing; details: diff, first_line
def write(path, content: str) -> ToolResult
def grep(pattern: str, path=".", *, glob: str | None = None, ignore_case=False, context: int = 0, limit: int = 100) -> Matches
def find(pattern: str, path=".", *, limit: int = 1000) -> Files
def ls(path=".", *, limit: int = 500) -> Listing
def walk(root: Path, *, hidden: bool = False) -> Iterator[Path]       # honours .gitignore; searches .pyptr/sessions when named
def sh(cmd: str | Sequence[str], *, timeout: float | None = None, cwd=None, input: str | None = None, env=None) -> ShResult   # stdout, stderr, code; str(result) is the model text
def bg(cmd: str | Sequence[str], *, name: str | None = None, cwd=None) -> Job                # .id, .pid, .status, .output(), .kill()
def jobs() -> list[Job]                                                                      # public pyptr.jobs lists these and sessions
def cap(text: str, budget: int) -> str          # middle-truncates, keeps the full text under an id, appends the notice naming peter.out(id)
def out(id: str) -> str
```

Built. Additions (`dev/reports/harden-A5.json` has the rest):

```python
# files
def resolve(path: str | os.PathLike[str]) -> Path             # the file a tool call will touch; the gate and undo use it
def visible(text: str) -> str                                  # replaces lone surrogates
READ_TEXT, READ_SCHEMA, EDIT_TEXT, EDIT_SCHEMA, WRITE_TEXT, WRITE_SCHEMA   # the model-facing texts and schemas
# output
def clean(text: str) -> str                                    # removes terminal codes and progress-bar frames; cap() does not call it
# search
class Match(NamedTuple): file: str; line: int; column: int; text: str; before: tuple[str, ...]; after: tuple[str, ...]
# proc: ShResult also has .ok, .elapsed, .note (.code is None when killed); Job also has .name, .cmd, .code, .seconds, .wait(timeout)
```

read, edit and write return failures as `ToolResult(is_error=True)`; grep, find, ls, sh and bg raise built-in
exceptions. These functions do their own file work, so B3 calls them under `_gate.trusted()` after its own check
(`out()` included). `cap()` calls `_gate.trusted()` itself. `job.kill()` and `job.output()` run in agent code
and must pass the gate.

### B1 `_loop`, `_session`, `_store`, `_gateway`, `_ui`

```python
class Session:                                  # public
    id: str; kind: str; name: str | None; model: str; mode: str; status: str; reason: str | None
    ns: dict; messages: list[Message]; turns: int; text: str; value: Any; objects: dict[str, Any]
    usage: Ledger; cost: float | None; file: Path | None; notebook: Path | None
    parent: Session | None; children: list[Session]; checkpoints: Checkpoints
    settings: dict[str, Any]                    # per-session overrides (tools, skills, system, thinking, budget ...)
    state: dict[str, Any]                       # for other units (recorder, harness, mcp); keyed by unit name
    def __call__(self, prompt: str | None = None, *data: Any, **options: Any) -> Session
    def __or__(self, prompt: str) -> Session
    def stream(self, prompt: str, *data: Any, **options: Any) -> Iterator[Event]
    def step(self, turns: int = 1) -> Session
    def wait(self, timeout: float | None = None) -> Session
    def steer(self, text: str, *, follow_up: bool = False) -> None
    def cancel(self) -> None
    def fork(self, at: int | None = None, *, share: bool = False) -> Session
    def rewind(self, to: int | None = None) -> RewindReport
    def compact(self) -> None
    def on(self, event: str, fn: Callable[[Event], Any], *, matcher=None) -> Callable[[], None]
    def emit(self, type: str, **data: Any) -> list[dict]      # stamps session and turn, calls listeners, hooks and the UI
    def append(self, entry: dict[str, Any]) -> None            # to the jsonl; other units may add their own entry types
class Run:                                      # one per run of a session
    session: Session; ui: UI; guard: Guard; cancel: threading.Event; lane: Lane
    provider: Provider; model: ModelInfo; thinking: str | None; budget: Mapping[str, float] | None
    turn: int; tools: dict[str, Tool]; call_id: str | None    # the tool call being executed
def current_run() -> Run | None                 # contextvar; set while a run's code executes
def run(session: Session, ui: UI | None = None) -> Iterator[Event]      # the loop; settles exactly once
def new_session(*, ns: dict, model=None, mode=None, parent: Session | None = None, kind: str = "chat", **settings) -> Session
peter: Peter                                    # public singleton
class Peter:
    def __call__(self, prompt=None, *data, model=None, mode=None, session=None, ns=None, tools=None, skills=None,
                 plugins=None, agents=None, parallel=None, returns=None, choices=None, levels=None, threshold=None,
                 min_confidence=None, uncertain=None, budget=None, until=None, replay=None, background=False,
                 run=True, thinking=None, max_turns=None, context=None, system=None, images=None, timeout=None,
                 quiet=None, name=None, **named_data) -> Session | Decision | Decisions
    def stream(self, prompt, *data, **options) -> Iterator[Event]
    async def aio(self, prompt, *data, **options) -> Session
    def __getattr__(self, name) -> Any          # members: _tools.members and _registry.members()
def last() -> Session | None                    # public
def sessions(*, project: bool = True) -> list[dict[str, Any]]   # public
def resume(which: str | Path | None = None, *, ns: dict | None = None) -> Session        # public
def wait(sessions: Iterable[Session], timeout: float | None = None) -> list[Session]     # public
def usage(session: Session | None = None) -> dict[str, Any]     # public
# _store: append-only jsonl. Entry: {"type", "id", "parent", "ts", ...}. Types written by B1:
#   header (id, created, cwd, model, mode, system, kind, parent_session, pyptr)
#   message (turn, message)        code (turn, call, code, status, output, images, changes, elapsed, record)
#   file (turn, call, op, path, diff)   model, mode (value)   compact (summary, first_kept, tokens_before)
#   rewind (to, restored, not_restored) value (name, type)    settle (status, reason, turn)
# _ui
def pick(session: Session) -> UI                # first matching front end: jupyter, console, plain tty, quiet
FRONTENDS: list[Callable[[Session], UI | None]] # C9 and C10 insert theirs at import of their module
class PlainUI: ...                              # streams to real_stdout(); input() approvals on a tty
class QuietUI: ...                              # can_ask False
```

Dispatch of a call (R17 of gptr's design, kept): model named with a decision kind, or a System 1 argument,
goes to `_system1.decide` (C4; until then `SetupError`); `prompt is None` opens the console (C9); `agents=` or
`parallel=` go to `_team` (C11); `until=` and a literal `/goal` or `/loop` prompt go to `_loops` (C6); a
replaying call goes to `_replaying` (C6); everything else builds or continues a session and runs it. B1 calls
these through lazy imports of the named functions below and raises `ConfigError("... is not available")`
when the module is missing.

```python
_system1.decide(question: str, data: tuple, named: dict, *, model, choices, levels, threshold, min_confidence, uncertain, returns, session) -> Decision | Decisions | Any
_console.run(session: Session | None = None, *, stdin: bool = False) -> Session | None
_team.run_team(prompt, data, *, agents, parallel, options) -> Session
_loops.run_loop(kind: str, prompt: str, *, until, options) -> Session
_replaying.lookup(prompt: str, frame_key: str) -> Recording | None ; _replaying.play(recording, ns) -> Session
```

### Hand-offs fixed for units built before B (C1, C2, C4, C5, C7)

```python
# _auth (C5): the credential store and OAuth. The only module besides _redact that holds secret values.
def stored_key(provider: str) -> str | None                    # A4's key_for() calls it; re-reads the store on use
def lookup(key: str) -> dict[str, Any] | None                   # key: provider id, "mcp:<server>", "mcp:<server>:env:<SLOT>"
def store(key: str, record: Mapping[str, Any], *, scope: str = "user") -> None     # scope user | session | keyring
def remove(key: str) -> bool
def oauth_token(key: str, resource: str, *, challenge: str | None = None, scopes: Sequence[str] = (),
                client_id: str | None = None, callback_port: int | None = None, interactive: bool = False) -> str | None
# The bearer token for an MCP HTTP server: from memory, else refreshed from the stored record, else None (sign-in
# needed). interactive=True runs the browser flow; only login() passes it.
# _setup (C5)
def setup(what: str | None = None, *, key=None, url: str | None = None, ack: bool = False, scope: str = "user") -> SetupResult   # public
def login(provider: str, method: str = "auto", scope: str = "user", slot: str | None = None) -> LoginResult   # public; "mcp:<server>" too
def logout(provider: str) -> bool                               # public
def load_env(path=".env", *, aliases=None, set_env: bool = True, override: bool = False, quiet: bool = False) -> EnvReport   # public
class Ask(Protocol): can_prompt: bool; confirm(q, default=False) -> bool; secret(q) -> str | None; text(q) -> str | None; choose(title, options) -> int | None
# setup(), login() take ask: Ask | None = None as a keyword for front ends and tests; the default talks to the terminal.

# _mcp (C7): __init__.py exports lazily
def mcp(server: str | None = None, *, tools: bool = False, refresh: bool = False) -> Listing     # public
def mcp_add(name, command=None, args=(), url=None, env=None, headers=None, exposure="python", timeout=60, scope="user") -> ServerSpec   # public
def mcp_remove(name: str, scope: str = "user") -> bool         # public
def namespace() -> McpNamespace                                 # what peter.mcp returns (B3's Members import it lazily)
def catalog(budget: int = 1500) -> str | None                   # the prompt block (B2 calls it lazily)
def direct_tools() -> list[Tool]                                # tools with exposure "direct" (B3 adds them in for_run)
def close_all() -> None

# _tools (B3): how a member that is not a built-in passes the gate
def gated(name: str, args: Mapping[str, Any], fn: Callable[[], T], *, level: int | None = None, summary: str = "") -> T
# A person's own call runs fn directly. From agent code: tool_start hooks, _gate.check_tool(name, args, guard,
# level=level) and decide (a refusal raises PermissionDenied with the text the model reads), fn under
# _gate.trusted(), tool_end hooks. MCP members call it with name "mcp__<server>__<tool>".
# _gate.check_tool therefore is: check_tool(name, args, guard, *, level: int | None = None) -> Verdict

# _system1 (C4)
class SystemOne:  # Adapter(record) for api "system-one": name, models(), stream() (unsupported: failed message), decide(state, question) -> dict
def decide(question: str, data: tuple, named: dict, *, model, choices, levels, threshold, min_confidence, uncertain, returns, session) -> Decision | Decisions | Any
def prob(x) -> Any                                              # public
cache: Cache                                                    # public pyptr.cache: info(), prune(), clear()
# Decision is the base all scalar answers share (isinstance works); Yes/No values are YesNo(Decision, int),
# Choice(Decision, str), Score(Decision, float); NoAnswer; Decisions(list).
```

Built (C1, C2, C4, C5, C7), as implemented; the reports in `dev/reports/` have the details:

- `_lane.in_agent()` is a context variable: it is true on threads that agent code starts (through the evaluator's
  `Thread.start` patch), so configuration, consent, trust, setup and login are refused there too.
- `setup(what=None, *, key=None, url=None, ack=False, scope="user", ask=None) -> SetupResult` (ready, message,
  provider, model; true when ready); `login(provider, method="auto", scope="user", slot=None, *, ask=None) ->
  LoginResult` (status stored | skipped | cancelled). `_setup.Terminal` is the default `Ask`; `choose()` counts
  from 0 and None means cancelled. Front ends pass their own `Ask` when the model calls `peter.setup(what)`.
- `_auth`: also `key_of(record)`, `storage(key, scope)`, `discover(resource, challenge=, scopes=) -> SignIn | None`,
  `sign_in(key, server, ask, client_id=, callback_port=, scope=) -> str`.
- `_system1`: `SystemOne.decide(state, question, *, model=None, cancel=None)`; `YesNo`, `Choice` (`.member`),
  `Score`, `NoAnswer` (`.reason`) all subclass `Decision`; `Decisions` has `.kind`, `.options`, `.meta`;
  `cache.info()`, `cache.prune(days=90)`, `cache.clear()`. `decide()` checks consent but does not ask: B1 asks
  first. B1 applies `replay=` through `_config.override(replay=...)` and calls `decide()` directly.
- `_mcp/__init__.py` imports its exports eagerly (the function `namespace` and the module of that name would
  otherwise replace each other); nothing heavy is loaded. `_mcp.config.current(name)`, `expand(text)`,
  `_mcp.client.forget(name)`, `known_tools(spec)` are used by `_auth`, `_setup` and B3's search and help.

```python
# hand-offs among B and later units
_evaluate.result_text(result: EvalResult, *, budget: int) -> str      # A2: the one way a python result is printed for the model
_notebook.recorder(session: Session) -> Callable[[dict[str, Any]], None] | None   # C6: B1 calls it once per top-level session when `record` is on and passes every appended entry
_notebook.defang(text: str) -> str                                     # C6: model text made safe for a notebook; C10 uses it for live cells
_skills.catalog(session: Session) -> str | None                        # C11: prompt block, called lazily by B2
_setup.setup(what=None, *, ask=None)                                   # C5: B1 calls it when no model is ready and a person can answer
_team.catalog(session: Session) -> str | None                          # C11: prompt block naming the agents the model may start, called lazily by B2
_skills.resolve(ref: str) -> Path | None                               # C11: the file behind "skill:<name>/<path>", used by B3's read
_jupyter.shown(session: Session) -> bool                               # C10: True when the current cell already streamed this session's answer (Session._ipython_display_ asks it)
_jupyter.load_ipython_extension(ipython) -> None                       # C10: registers %peter and %%peter; exported from pyptr so `%load_ext pyptr` works
```

```python
# routes that run their own loop (C3: claude-code, codex) and front ends (C9, C10)
class ClaudeCode / Codex:  runs_tools = True
# Such an adapter runs the model's tool calls during stream(): it shows request.tools to the CLI (python, read, edit,
# write, ask and the rest, never the CLI's own shell or file tools), calls request.options["call_tool"](ToolCall) ->
# ToolResult for each call on the calling thread, and may yield whole Messages before the final one (an assistant
# message with its tool calls, then each tool result message). B1 sets options["call_tool"] to its dispatcher, appends
# every Message it receives, and treats the last one as the reply. Compaction never runs on these routes (R12).
_console.ui(session: Session) -> UI | None      # C9: the rich terminal renderer for one call when stdout is a terminal, else None
_jupyter.ui(session: Session) -> UI | None      # C10: the notebook renderer when the call runs in an ipykernel cell, else None
# B1's _ui.pick tries _jupyter.ui, then _console.ui (lazy imports, skipped while missing), then PlainUI on a terminal, then QuietUI.
```

Built (C3, C13), as implemented:

- C3: the CLI's own session or thread id is kept in process memory (`_cli._kept`, keyed by provider and
  `request.session_id`), so B1 must always set `request.session_id`. B1 also sets `request.options["notice"]`
  (a function taking a text, which emits a `notice` event) beside `options["call_tool"]`, counts each assistant
  message with tool calls against `max_turns` and closes the generator at the limit (that stops the CLI). A
  `SetupError` may be raised from `stream()` after messages were yielded: settle the run with it. Usage arrives only
  with the final message, so a budget is checked after the CLI turn. `claude_code.CLAUDE.find()` and
  `codex.CODEX.find()` locate the CLIs (PATH and the usual install folders).
- C13: `app(id, app=None, *, title=None, port=None, open=None, stop=False) -> Artifact` calls
  `gated("app", {"id", "action"}, fn, level=2, summary=...)` itself; B3 exposes `peter.app` as `_app.app` directly.
  `artifacts(id=None, *, open=False, stop=False, version=None) -> list[dict[str, Any]] | Artifact` (public).
  `_loop.current_run()` must return the run while a member runs under `gated()`; an agent's app takes root, rules,
  ask and on_write from `run.guard`. `gated()` runs `fn` on the calling thread.

### B2 `_prompt`, `_compact`

```python
def system_prompt(session: Session) -> str      # built once, stored in the header, reused byte for byte
def first_blocks(run: Run) -> list[Text]        # instructions, environment, workspace, mode, registered "first" blocks
def turn_blocks(run: Run) -> list[Text]         # workspace changes, mode when it changed, attached objects, registered "turn" blocks
def request(run: Run) -> Request                # system, messages (orphan calls answered, images dropped for text models), tools
def preview(prompt: str | None = None, *data: Any, **options: Any) -> str   # public pyptr.prompt()
def due(run: Run) -> bool                       # R12
def compact(run: Run, *, reason: str = "auto") -> None        # appends the summary; emits "compact"
```

### B3 `_tools`

```python
def for_run(run: Run) -> dict[str, Tool]        # python, read, edit, write, ask (when ui.can_ask), registered model-facing tools
def dispatch(run: Run, call: ToolCall) -> ToolResult
# Never raises. Order: find tool, validate args, "tool_start" hooks (may block or change args), gate, checkpoint,
# execute through run.lane inside _lane.agent_code() and _gate.armed(run.guard), checkpoint notes, "tool_end"
# hooks (may patch the result), redact, cap. Writes the `code` or `file` entry.
class Members: ...                              # peter.sh, bg, jobs, grep, find, ls, read, edit, write, describe, out,
                                                # search, help, sql, plot, ret, compact; gated like tool calls when
                                                # called from agent code, plain functions when the person calls them
```

Texts the model sees (system prompt, tool descriptions, mode blocks, refusals, notices) live in
`data/prompts/` or as module constants named `*_TEXT`, and change only on purpose. Start from brief 03
(shrink-plan appendix B adapted to Python) and brief 04.

## 4. Public API

`pyptr.__all__`, with the owner. Session methods are in section 3.

| Name | Owner | Name | Owner |
|---|---|---|---|
| `peter`, `Session`, `last`, `sessions`, `resume`, `wait`, `usage` | B1 | `setup`, `login`, `logout`, `load_env` | C5 |
| `config`, `trust`, `registry` | A1 | `providers`, `models`, `fake` | A4 |
| `tool`, `hook`, `command`, `provider`, `policy`, `describer` | A1, A2 | `permissions`, `risk`, `preimage` | A3 |
| `describe` | A2 | `redact`, `scrub` | A1 |
| `prompt` | B2 | `jobs` | A5, B1 |
| `prob`, `Decision`, `Decisions`, `NoAnswer`, `cache` | C4 | `record`, `replay`, `export`, `recordings` | C6 |
| `mcp`, `mcp_add`, `mcp_remove` | C7 | `serve` | C8 |
| `parallel`, `agent`, `agents`, `skills`, `plugins`, `Team` | C11 | `tailor`, `coach`, `Harness` | C12 |
| `artifacts` | C13 | errors of `_errors.py`, records of `_types.py` | contract |

## 5. Rules for every unit

1. Python 3.12 or later (decided after prototype 17). `from __future__ import annotations`. Full type hints. `ruff check`, `ruff format` and
   `mypy` clean on your files. Google-style docstrings on public names (what it does, args, returns, raises, one
   example under the heading `Examples:`, the plural, which is the one the documentation parser knows); one line on
   private ones; no comment that repeats the code.
2. Smallest design that gives the feature. No option, class, wrapper or branch without a user-visible need. No
   backwards compatibility, no placeholders, no dead code. Stay inside your line budget; say so if you cannot.
3. Import heavy modules inside the functions that need them: `httpx2`, `rich`, `prompt_toolkit`, `yaml`, `asyncio`.
   Never import numpy, pandas, polars, matplotlib, torch or IPython unless `sys.modules` already has them.
4. Module import has no side effect. No files, threads, hooks or patches until a session needs them.
5. Text a person reads is short, plain and specific: no exclamation marks, no emoji, no filler, sentence case.
   Errors say what happened and the line that fixes it. Never print: use `session.emit("notice", ...)` or the UI.
6. Text from a model, a file or a tool is never used as a format string or as rich markup.
7. Never read, print, log or store a secret value outside `_redact` and `_auth`. Child processes get `child_env()`.
8. Unknown numbers stay `None` and print as `unknown`, never 0.
9. Tests: pytest, offline, deterministic, under 20 s for your files, in `tests/test_<module>.py`. Use the fake
   provider. `tests/conftest.py` gives every test a temporary `PYPTR_HOME` and working directory, removes
   provider keys from the environment and blocks sockets other than loopback. Port the behaviours your brief lists.
10. Edit only your own files. Do not edit `pyproject.toml`, `_types.py`, `_errors.py`, `__init__.py` or another
    unit's module: put what you need from them in your report. Do not commit, push or install packages.
11. Your report says: files written, code lines, tests passing, what you could not do, what you need from other
    units, and the lines for `dev/PARITY.md`.
