# pyptr interface contract

Authority, highest first: this file, `dev/DESIGN.md`, the brief of the unit (`dev/briefs/`). A brief is
normative for the behaviour of its area (texts, limits, wire formats, lessons) wherever this file is silent.
`src/pyptr/_types.py` and `src/pyptr/_errors.py` are part of the contract: import from them, do not redefine.

## 1. Resolutions

These settle the conflicts the briefs raised against DESIGN.md.

| # | Topic | Rule |
|---|---|---|
| R1 | One lane | Agent code runs one call at a time per process (`_lane.EXEC_LOCK`), on the thread that runs the session's loop: the caller's thread for a foreground run, the session's own thread for `background=True`. Model requests of parallel sessions run concurrently; their tool calls are marshalled to the coordinating thread through a `Lane`. Nothing claims parallel execution of agent code. |
| R2 | Namespace | The namespace is the globals of the first calling frame outside pyptr, the standard library and installed packages. From a function: a flat session dict seeded with that frame's globals then locals; after each run, the function's existing variables that were rebound are written back (`f_locals`; `PyFrame_LocalsToFast` on 3.12), also after `await peter.aio(...)`, and names the function does not have stay in `session.objects`. A background run writes nothing back: its names are in `session.objects`. Module globals are never rebound from a function call. A sub-agent gets a `Layer`: a flat copy of the parent's names plus its own, refreshed before each call. `ns=` overrides everything. `peter` is put into the namespace only when the name is free. |
| R3 | Context objects | Positional arguments after the prompt are context objects; the model is told their names, found by identity in the namespace, else from the call-site source, else `data`, `data2`. Unknown keyword arguments are context objects under that name; a keyword within edit distance 2 of an option raises `TypeError` naming the option. No `{name}` interpolation: f-strings do it. A str or bytes object whose name looks like a secret (`api_key`, `password`, `token`) is described to the model as `[a secret]`; code can still use it. A later release can add options to `peter()`; an object given by position is never taken for an option. |
| R4 | Result | `peter("...")` returns a `Session`. `repr(session)` is one status line; `str(session)` is the answer; when the last turn did not end well, it is that line and then the older answer, if there is one, and a notebook cell shows the same. `bool(session)` raises `TypeError`. `session.value` is the object last passed to `peter.ret()`, by reference. A call with `returns=` starts with `value` None, so a value you read after it is its own. `session.objects` maps the names the agent added or rebound to the live objects. A run that ends in `error`, `blocked`, `budget` or `max_turns` raises the matching exception with `.session` attached; Ctrl-C settles the run as `aborted`, then `KeyboardInterrupt` propagates in scripts and the console returns to its prompt. |
| R5 | Limits | No default token or cost limit. `max_turns` (model requests per run) is 50, 200 for a console prompt; nested `peter()` calls per evaluation 20; sub-agent depth 1 (setting, at most 2); 8 active sub-agents. |
| R6 | Gate | Two layers, both in `_gate`. Before a call: a static `ast` pass applies the refusals (exit, stdin, debugger), user rules, the secret and environment-dump checks, the compiled writers the hook cannot see (pandas `to_parquet`, pyarrow, polars, h5py, duckdb: a short list), and the mode: in `manual` and `edits` code that is not on the read-only list is shown and asked once, and that yes covers what the code then does, except what `auto` would ask about too; `plan` runs read-only code and assignments to new names in a throwaway `dict(ns)` and refuses the rest. During a call: one `sys.addaudithook` hook, installed on first need and idle outside agent code, bound through a `_lane.Mark` and carried into the threads the code starts, applies the path, process and network policy to the real operation and asks or refuses there (a question names the operation and its line). A read of an environment variable has no audit event: while agent code runs, the item read of `os.environ` is redirected, and a read of a secret-looking name by code outside installed packages is judged like the read of a secret file. A membership test and a copy of the whole environment are not such a read. pyptr's own work inside a call runs under `trusted()`, which is not gated; agent code that this work calls back (a listener, a tool, a `__str__`) stays gated by the call: the nearest frame of pyptr or of agent code decides. A refusal raises `Denied` (a `BaseException`; in a forked `multiprocessing` worker `PermissionDenied`, which the pool hands on, while any other forked child ends with status 126), is appended to `guard.notes` and is reported in the tool result even when the code caught it; lines before the refused one have run. With nobody to ask, a call that would ask is refused with its reason and the run continues (`noninteractive_ask="deny"`, default; `"stop"` ends the run as `blocked`). The gate is advisory: compiled extensions, child and worker processes and sub-interpreters can write without an audit event; the docs say so. Agent code is compiled under the file name `<peter-N>`; the gate finds the agent's line by that prefix. |
| R7 | Rules | Rule grammar: `python(fn:NAME)`, `python(category:NAME)`, `sh(GLOB)`, `sql(KEYWORD)`, `read(PATH_GLOB)`, `write(PATH_GLOB)`, `net(HOST_GLOB)`, `mcp(SERVER.TOOL)`, `level<=N`. A PATH_GLOB knows `*`, `**` and `?`; a rule whose path holds `{` or `[` is refused. Lists `deny`, `ask`, `allow`; deny wins. Risk levels 0 (read) to 4 (critical). |
| R8 | Undo | Per python call: a shallow copy of the namespace dict (restores rebinding and deletion), a pre-image of each mutable object the code names (registered copiers by type, within `undo.capture_max` per object and `undo.memory` in total), and a journal of files: the old content of each file the hook or the file tools see changed (first touch per path; a hard link for a deleted or replaced file, a clone or a bounded copy for one edited in place; renames as moves; secrets never kept), plus the files named in the code for compiled writers and commands, and all that is in a folder a command names, up to 1,000 files per command (the home folder and the temporary folder are not opened). A bounded stat scan of the project is taken when the first process starts or a compiled writer is named, and again after the call, and names files that changed or appeared outside the hook; a new one is removed by an undo only when the command or the code of a compiled writer names it, or when it is in a folder that the call made. A rewind never removes or replaces what may be the only copy of a file: while a file of the call, or of a later one, cannot be put back, the new files of the call and what it wrote over with possibly that content stay and are named, also with `force=True`; so does a new file that is older than the call. The new files of a call and of earlier calls also stay after a command that names the home folder, the temporary folder, a folder above the project or more than 1,000 files outside it, and after any command or compiled writer when the list of the project was incomplete or there is no project. While a file stays because somebody changed it since, a file that the call made or wrote over, and that now has its old size, stays too and is named; an archive, or a copy made by an earlier call, is not recognized. A command that only looks does not count: the gate knows each program of it as only reading or making a folder, and each file that it writes to has a name known before it runs. A file changed by a command that names only the whole project counts as changed since. A file counts as changed by the call when its mode, size or modification time differs. With a kept copy it also does when its inode or time of change moved, or it was changed less than 10 ms before it was kept, and its bytes differ from the copy; at most `undo.capture_max` is read for that in one call. Without a copy it also does when its inode and time of change both moved; a look-alike written into the file in place is not seen. Whether somebody changed a file since the call is judged by mode, size and modification time alone. The journal of a running call is written down line by line, so that the kept files are known after the process was killed; such files count as changed since, and are put back with `force=True`. Undo is conservative: a file changed since the call is left alone and named. A moved file goes back also when its old folder is gone, and never over another file; when it comes back with a change that undo has no copy for, it is named under its old name. Everything that cannot be restored is named with its reason. A working folder that the call changed is changed back; environment variables and package options that it changed are named and not restored. `session.rewind()`, `/undo`, `/redo`. |
| R9 | System 1 values | One input gives a `Decision` scalar: `Yes`/`No` (an `int` subclass), `Choice` (`str` subclass; with an Enum or a Literal the answer is the label and `.member` the member or value, and the answer is not equal to the member) or `Score` (`float` subclass), each with `.prob`, `.probs`, `.confidence`. `str()` of a yes or no is True or False and of a score its number; `repr()` adds the probability. No usable answer gives `NoAnswer`, whose `bool()` raises `NoAnswerError`. A list, tuple or array gives `Decisions` (a list subclass with `.prob`, `.to_numpy()`, `.to_pandas()`, `.to_polars()`). A pandas or polars Series or DataFrame gives a Series of the same library aligned to its index (nullable boolean, categorical or float), so `df[answers]` works; `pyptr.prob(x)` returns the probabilities for all three. Emulation through a chat model is opt-in (`emulate:` prefix) and marked uncalibrated. Answers are cached per element under `.pyptr/cache/s1/`. After 20 failures in a row that are not about an input nothing more is sent: the inputs without an answer are `NoAnswer`, with one warning. An error is raised only when every input failed, or for HTTP 401, 402 or 404. With `model` omitted, `choices=`, `levels=`, `threshold=`, `min_confidence=`, `uncertain=` or `returns=` of `bool`, `Enum` or `Literal` select the configured System 1 model. |
| R10 | Recording | Every top-level session writes `.pyptr/sessions/<UTC time>_<id>.jsonl` (the source for resume; its header holds `format: 1`) and beside it `<same>.ipynb`, appended cell by cell (a checked constant tail; a file an editor saved is reloaded and replaced atomically) and never regenerated. Model text is defanged before it reaches a notebook, live or recorded: raw HTML outside code is escaped with a real Markdown parser (`_notebook.defang`, markdown-it-py), because a notebook runs scripts found in Markdown outputs. Outputs of code are recorded without what a front end could run or fetch: JavaScript and SVG parts are left out, Markdown parts are defanged like model text, and an HTML part is kept only when it is a plain table or marked text (`_notebook._PLAIN_HTML`; the whole text must match). The import line is written before the first cell that uses `peter`, not at the top. `.pyptr/.gitignore` holds `*`. When the working directory is the home directory or not writable, both go to a per-process temporary directory removed at exit. No question is asked. Code of plan mode, and code with `record=False` that changed no object, is only in the `.jsonl` file, unless it returned a value with `peter.ret()`. The notebook is self-sufficient: prompts and answers are Markdown cells, executed code is code cells with outputs, failed code is tagged `raises-exception`, refused and undone code is Markdown (a person's own `!` code is not undone: after an undo it stays a code cell, tagged `raises-exception`, because it may need what is gone; an undo by turns also finds the cells from before a resume, while an undo of only some calls of such a turn, or of a single call after an undo of only the conversation, leaves their cells as they are, as docs/guide/replay.md says), sub-agent code is kept in cell metadata. A session that began with replayed turns gets the cells of those turns from the recording when its own file is opened. |
| R11 | Replay | `pyptr.replay(file)` runs a recording's code in order in the current namespace with no model call. A script or notebook with `peter()` calls replays them when `replay="replay"` (argument, `PYPTR_REPLAY`, or `pyptr.record(path)` bound to an existing recording); the key is the prompt hash plus its ordinal in the script run or notebook cell. `peter.aio()` is answered like `peter()`. `peter.stream()` and a session built with `run=False` are not answered from a recording. Modes `auto` (replay when a fresh recording exists, else live), `replay` (never call a model; error when missing), `live`, `off`. `pyptr.record(path)` writes the recording where you say (`.ipynb`, `.py` percent format, `.qmd`); `pyptr.export(src, dst)` writes a plain script. pyptr does not write agent code into the script you are running (gptr does); `dev/PARITY.md` records it. |
| R12 | Compaction | Starts at `min(0.6 * window, 200000)` tokens (`compact_at=[0.6, 200000]`; unknown window counts as 200,000; reserve capped at half the window), again only after 20% regrowth, and once on a provider overflow error. Never on the Claude Code or Codex routes. The summary is appended; the originals stay in the jsonl. The environment note names the notebook file and tells the model to search it. `peter.compact()` and `/compact` start one. |
| R13 | Sub-agents | `peter("...")` inside agent code starts a child session: the running model, mode never looser, namespace `dict(parent_ns)` (reads the parent's objects, writes its own names), result `child.text`, `child.value`, `child.objects`. `pyptr.parallel(items, ...)` takes prompts, unstarted sessions (`peter(..., run=False)`) or a dict of them and returns a `Team` (a `Session` whose `members` map names to sessions). `peter(prompt, xs, parallel=n)` fans one list-like object over n children. `agents=` names a team from agent definitions. |
| R14 | Background | `background=True` returns the running session; its loop and code run on its own thread under the lane lock. It cannot prompt: an approval sets status `waiting` until `session.wait()` or the console answers. Ctrl-C does not reach it; `session.cancel()` does. |
| R15 | Keys | Console: Enter sends, or steers while a run is active; Tab queues a follow-up; Ctrl-C aborts the run and keeps the draft, and exits the console at an empty idle prompt on the second press. No pause menu in the console. Text typed before a question is never taken as its answer. Completion opens only after a trigger: `/` commands, `@` files and objects, `$` skills, `peter.` members. The chat owns the terminal while it is open (one prompt_toolkit application on its own thread; the agent stays on the main thread); on Windows and on dumb terminals the plain mode is used. Questions from several sessions are asked one at a time. Jupyter: the stop button pauses and opens a box (Enter continues, text steers, `stop` ends); a second press, or nobody to ask, ends the run and the queued cells; in VS Code the first press ends the run. `%peter text` from a subshell console steers a running cell. |
| R16 | Plan mode | `mode="plan"` and `/plan`. After a plan the console offers `[y]es, in <mode> / [a]uto / [e]dits / [m]anual / [k]eep planning`. `y` or `yes` means the mode that the chat had before plan mode, or `manual` when it was opened or resumed in plan mode; the question names it. The mode that is chosen at the question counts as the chat's mode from then on, also for a next plan in the same run. `n` or `no` keeps planning. A command or `!` code typed at the question does what it does at the prompt; other words go to the model as a change of the plan. No implicit hand-off to the next call: `session("Go ahead.", mode="auto")`. |
| R17 | Model routes | Adapters: `anthropic`, `openai-responses` (Azure included), `openai-chat` (every OpenAI-compatible endpoint, Ollama included), `google`, `bedrock` (Converse with SigV4, and bearer keys), `claude-code`, `codex`, `fake`. Providers, aliases, defaults and prices are data (`data/providers.json`, `data/models.json.gz`), never matched in code. Ollama is local-only by default. Codex runs with its own shell off and a read-only sandbox so the gate, undo and recording see every action. |
| R18 | Consent and trust | First use of a remote provider needs the person's consent, stored in user settings only; `setup()` asks it; with nobody to ask the call fails with the line that records it (`pyptr setup <provider> --ack`). A project's instruction files, settings, MCP file, skills, agents, plugins and `.env` are used only after `pyptr.trust()`; an untrusted project can only tighten settings. Model code cannot change configuration, consent, trust or credentials. |
| R19 | Files | User: `~/.pyptr/` (or `$PYPTR_HOME`): `settings.json`, `auth.json` (0600), `trust.json`, `mcp.json`, `artifacts.json` (digests of the app versions made here), `AGENTS.md`, `SYSTEM.md`, `skills/`, `agents/`, `prompts/`, `plugins/`, `history` (of the chat), `serve/serve-<pid>.json` (0600), `cache/`. Project: `.pyptr/`: `settings.json`, `PETER.md`, `SYSTEM.md`, `mcp.json`, `.env`, `skills/`, `agents/`, `prompts/`, `plugins/`, `sessions/`, `plans/`, `cache/`, `artifacts/`. Instruction files read: in each folder the first of `AGENTS.override.md`, `AGENTS.md` and `CLAUDE.md`, then `CLAUDE.local.md`; and `.pyptr/PETER.md`. Skills and agents are also discovered in `.claude/`, `.codex/` and `.agents/`. Settings are JSON. |
| R20 | MCP server | `pyptr.serve()` starts an HTTP server thread on loopback with a bearer token (requests with an `Origin` header are refused) and writes the discovery record. `pyptr mcp` is the stdio server: it attaches to the one served session of this project, or lists several, or runs its own namespace when none is served; every result names the session it ran in. Tools: `status`, `inspect` (read-only), `python`, `history`, `sessions`, `steer`, `setup_guide`. No tool takes a key, an address or consent, and none calls a model. Its gate never prompts: what would ask is refused with what the person can do. Served code runs on the main thread when it is idle (kernel loop, IPython prompt loop, the plain prompt's input hook, or `serve(block=True)` in a script), with output captured; when the session is busy for 5 s the call is refused and never runs late. `status`, `history` and `steer` answer at once from the server thread. |
| R21 | Palette | Ink `#1c1e22`, cream `#f3f1ec`, System 1 gold `#d9a53a`, System 2 blue `#4f81b6` (dark surfaces: `#efede7`, `#e0b04a`, `#6a9bd0`), text accent on white `#3b6894`, errors `#b85450` (gptr's red), hints `#878787`. Gold is for marks, bars and dark surfaces, never text on a light background (contrast 2.2). Console, cheat sheet, figures and logo use only these; `NO_COLOR` is honoured. |
| R22 | Module names | Implementation modules are private (`_name.py`, `_pkg/`), so no module shares a name with a public function. `pyptr/__init__.py` exports lazily (PEP 562). `import pyptr` imports nothing outside the standard library. |
| R23 | Dropped | gptr features with no counterpart are listed in `dev/PARITY.md` with the reason: bare-identifier arguments, `{name}` interpolation, code written into the running script, `peter$script`, `peter$knit`, the worker backend, Chrome ownership code, value copies, R-specific copy-safety. Each unit adds its own lines to its report; the integrator writes the file. |

## 2. Layout and build units

```
src/pyptr/
  __init__.py      lazy exports (integrator)          _types.py _errors.py   contract (frozen)
  _config.py _registry.py _redact.py _text.py _lane.py                      A1
  _evaluate.py _workspace.py _describe.py _typed.py                          A2
  _gate.py _undo.py data/readonly.txt data/risk.json                         A3
  _providers/__init__.py _http.py _catalog.py fake.py _usage.py              A4
  data/providers.json data/models.json.gz                                    A4
  _tools/files.py search.py proc.py output.py                                A5
  _loop.py _session.py _store.py _gateway.py _ui.py                          B1
  _prompt.py _compact.py data/prompts/                                       B2
  _tools/__init__.py python.py members.py                                    B3
  _providers/anthropic.py bedrock.py                                         C1
  _providers/openai.py google.py                                             C2
  _providers/claude_code.py codex.py _cli.py                                 C3
  _system1.py                                                                C4
  _setup.py _auth.py                                                         C5
  _notebook.py _replaying.py _loops.py                                       C6
  _mcp/client.py config.py namespace.py                                      C7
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

What a unit offers to the others, and the public functions (marked in section 4), as the code has them: exact
signatures, one line of behaviour each. A property is written as a field. `_types.py` and `_errors.py` are part of the
contract too; import them. What else a module has is no promise to the others, also where one of them uses it.

### `_errors`, beside the errors

```python
def warn(text: str, category: type[Warning] = UserWarning) -> None  # A warning at the line of the person's code that called pyptr
def outside(tb: TracebackType | None) -> TracebackType | None  # The traceback without pyptr's frames and those of a library that pyptr called
```

### A1 `_config`, `_registry`, `_redact`, `_text`, `_lane`

```python
# _config
DEFAULTS: dict[str, Any]
def write_file(path: Path, text: str, *, private: bool = False) -> None  # Replace a file in one step
@contextmanager def writing(path: Path) -> Iterator[None]  # Turn an OSError into a ConfigError that names the file which cannot be written
@contextmanager def locked(path: Path, *, timeout: float = 10) -> Iterator[None]  # Hold `<path>.lock` against other processes and threads
def read_object(path: Path) -> dict[str, Any]  # The JSON object in a file, {} when there is no file or it is blank
def update_object(path: Path, change: Callable[[dict[str, Any]], None], *, private: bool = True) -> str  # Change the JSON object in a file under its lock and return the text written
def user_home(path: str | Path = '~') -> Path  # The user's home folder, or a path that starts there
def home() -> Path  # The user's pyptr folder: $PYPTR_HOME, else ~/.pyptr
def project_root(start: Path | None = None) -> Path | None  # The project a folder belongs to; a marker that another user put into a folder everybody may write does not count
def project_dir(*, create: bool = False) -> Path | None  # `<project>/.pyptr`, which may not exist yet, or None without a project or when another user put it into a folder everybody may write
def sessions_dir(*, create: bool = True) -> Path  # The folder for session files, created if needed
def temporary() -> Path  # A folder of this process, removed when Python ends
def layers(key: str) -> list[tuple[str, Any]]  # The values of one setting that count, as (layer, value), strongest first
def get(key: str) -> Any  # The value of a setting now
def check_files() -> None  # Raise ConfigError when a settings file of the user or the project cannot be read or holds a value that is not valid
@contextmanager def override(**settings: Any) -> Iterator[None]  # Settings for one call: the strongest layer, in this context only
AGENT_ENV = 'PYPTR_AGENT'
def refuse_agent(what: str, why: str = "it changes pyptr's configuration", *, stored: bool = True) -> None  # Raise PermissionDenied for code that the agent wrote, and for what is `stored` also in a program that it started
def config(*, scope: str = 'session', **changes: Any) -> Mapping[str, Any]  # Show or change the settings
def trust_state(root: Path | None = None) -> tuple[bool | None, list[str]]  # What the person decided about a project, and the files that changed since
def trusted(root: Path | None = None) -> bool  # Whether the project's own settings, instructions, plugins and servers may be used
def trust(path: str | Path | None = None, *, revoke: bool = False, check: bool = False) -> bool | None  # Trust a project: use its settings, instructions, skills, agents, plugins, MCP servers and `.env`
def consent(provider: str) -> bool  # Whether the person allowed sending prompts and session context to this provider
def set_consent(provider: str, ok: bool = True) -> None  # Store the person's consent for a provider in the user settings, or take it back
def can_ask() -> bool  # Whether a person can answer a question now: a terminal, or a notebook whose client allows input
# _registry
class Command:  # A `/name` of the console
    name: str; fn: Callable[[Any, str], Any]; help: str
def add(kind: str, name: str, value: Any, source: str, fn: Any = None) -> bool  # Add or replace
@contextmanager def loading(source: str) -> Iterator[list[str]]  # Everything added inside belongs to `source`
def agents() -> dict[str, tuple[Any, str]]  # The agents that code defined, with their sources, by name
def signature(fn: Any) -> inspect.Signature  # The signature, also when an annotation has no value
# Give the model a function as a tool:
def tool(fn: Callable[..., Any] | None = None, *, name: str | None = None, description: str | None = None, schema: dict[str, Any] | None = None,
        model_facing: bool = True, readonly: bool = False) -> Any
def tools() -> dict[str, Tool]  # All registered tools by name
def helpers() -> list[str]  # A line for each tool that only code can call: `peter.count_rows(table, limit=10) Count the rows of a table.`
def hook(event: str, fn: Callable[[Event], Any] | None = None, *, matcher: Matcher = None) -> Any  # Run a function when something happens in any session
def emit(event: Event, listeners: Iterable[Callable[[Event], Any]] = ()) -> list[dict[str, Any]]  # Call listeners, then hooks in the order they were added, and return the dicts they gave back
def members() -> dict[str, Callable[[], Any]]  # The factories of the added members of `peter`, by name
def command(name: str, fn: Callable[[Any, str], Any] | None = None, *, help: str = '') -> Any  # Add a console command
def commands() -> dict[str, Command]  # The added console commands by name
def provider(name: str, factory: Callable[[], Any] | None = None, **meta: Any) -> Any  # Add a model provider
def router(name: str, fn: Callable[[Any], str | None] | None = None) -> Any  # Add a model that lets a function choose the real one for each request
def prompt_block(name: str, fn: Callable[[Any], str | None] | None = None, *, when: str = 'first') -> Any  # Tell the model something in every session
def prompt_blocks(when: str) -> list[tuple[str, Callable[[Any], str | None]]]  # The added prompt blocks for one place, in the order they were added
def policy(fn: Callable[[Any], Any]) -> Callable[[Any], Any]  # Add a permission policy, asked before the mode and the rules
def policies() -> list[Callable[[Any], Any]]  # The added policies in the order they were added
def listing(*, remove: Any = None) -> list[dict[str, str]]  # Everything that was added to pyptr, and the way to take something away again
# _redact
def is_secret_name(name: str) -> bool  # Whether a variable with this name usually holds a secret: `OPENAI_API_KEY` does, `TOKEN_FILE` does not
def secret_text(name: str, value: object) -> bool  # Whether a value is a text under a name that usually holds a secret
def register_secret(name: str, value: str) -> None  # Have `redact()` replace this value, and its encoded spellings, from now on
def for_child() -> bytes  # The known values, for the standard input of a child process that must redact them too
def from_parent(data: bytes) -> None  # Register what the parent process wrote with `for_child()`
def known_count() -> int  # How many values are known; it grows when one is added
def redact[T](x: T) -> T  # Take secrets out of a text, or out of all texts in lists, tuples and dicts
class Redactor:  # Redacts a text that arrives in pieces
    def feed(self, chunk: str) -> str  # Add a piece and return the text that is safe to show
    def flush(self) -> str  # Return the rest at the end of the text
def scrub(path: str | Path | None = None, *, write: bool = False) -> list[str]  # Find secrets that reached a file, such as a session recorded before a key was known
def child_env(extra: Mapping[str, str] | None = None, *, keep: Iterable[str] = ()) -> dict[str, str]  # The environment for a child process: this one without variables that are or contain a secret
# _text
def tokens(text: str) -> int  # Estimate how many tokens a text costs, from its mix of characters
def middle(text: str, budget: int, *, head: float = 0.4) -> tuple[str, bool]  # Shorten a text to a token budget by leaving out its middle
def json_in(text: str) -> Any  # The JSON object in a text, from its first `{` to its last `}`. ValueError when there is none
def count(n: int | None) -> str  # A count for people: 950, 1.2k, 3.4M, or "unknown"
def money(x: float | None) -> str  # An amount in US dollars, or "unknown"
def closest(word: str, options: Iterable[str], *, distance: int = 2) -> str | None  # The option a misspelled word most likely means, or None
class Listing(list[dict[str, Any]]):  # Rows as dicts. Prints as a table that aims at 95 characters a row: a time to the minute, a cost with four digits, the widest column cut first, a name whole up to 40, and without `file`, `path` and `created`; the dicts hold all in full
    footer: str  # A line below the table
# _lane
CODE_PREFIX = '<peter-'
PERSON_PREFIX = '<cell-'
def fork_safe[L: (threading.Lock, threading.RLock)](lock: L) -> L  # The lock itself. In a forked process it is free when a thread held it that did not come along
EXEC_LOCK = fork_safe(threading.RLock())
class Turns:  # The lock that agent code of one place waits for. It changes while other agent code waits for that place
    def acquire(self) -> threading.RLock
    @contextmanager def use(self) -> Iterator[None]  # Agent code that starts inside the block waits for this
    @contextmanager def inside(self) -> Iterator[Callable[[], bool]]  # The agent code around this block waits for the session with these turns, which goes on inside its call
turns: contextvars.ContextVar[Turns]
class Mark[T]:  # A context variable that holds for the thread too, when code there runs in a context made empty
    def get(self) -> T
    @contextmanager def use(self, value: T) -> Iterator[None]
def in_agent() -> bool  # True while agent code is running in this context: on this thread, or on a thread that agent code started
def by_agent() -> bool  # True when code that the agent wrote asks: while agent code runs, and when a frame of agent code is nearer on the stack than the frame that entered person()
def marked(agent: bool) -> AbstractContextManager[None]  # Mark what runs in the block as agent code, or as not
@contextmanager def agent_code() -> Iterator[None]  # Hold the lane and mark this thread as running agent code
def person() -> AbstractContextManager[None]  # Mark this thread as acting for the person, from the calling function inwards, e.g. to store the answer to a question asked during agent code
class Lane:  # Runs calls from any thread on the thread that created the lane
    def call(self, fn: Callable[[], T]) -> T  # Run `fn` on the owner thread and return its value or raise its exception
    def pump(self, done: Callable[[], bool]) -> None  # Serve queued calls until `done()` is true
```

- `DEFAULTS` holds every setting under a flat dotted key. A setting comes from the call, else the session, the trusted
  project, the user, the default. An untrusted project can only make settings stricter.
- `config()`, `trust()`, `set_consent()`, setup, login, `record()`, `serve()`, every public addition to the registry and
  `registry(remove=)` raise `PermissionDenied` when `by_agent()` is true: while agent code runs, when pyptr calls a
  function of the agent back, and when such a function runs later. So do `Session.on("permission_request")` and a looser
  `Session.mode`. What is stored is also refused in a program that agent code started (it carries `PYPTR_AGENT=1`).
  `setup(what)` with nothing but the name asks the person instead.
- `in_agent()` follows a `Mark`, also into threads that agent code starts and into empty contexts, in which Shiny runs
  the code of an app; session threads start with `contextvars.copy_context().run`.
- Agent code runs one call at a time. Sub-agents of a call take turns inside it, on whatever thread they start; a
  background session takes the outer lane, except while agent code waits for it.
- A hook is `fn(event) -> dict | None`. On `tool_start` it answers `{"decision": "block", "reason": ...}` or
  `{"args": {...}}`; on `input`, `{"decision": "block", ...}` or `{"text": ...}`; on `permission_request`, `allow` or
  `block`; on `tool_end` it may give another result. Any decision other than `allow` blocks. A hook that fails on
  `tool_start` or `input` blocks too; any other failure becomes a `notice`. `emit()` itself never raises.
- A policy gets each `Op` and returns `{"action": "allow" | "ask" | "deny", "reason": ...}` or None. One that fails denies.
- Redact before truncating.
- `scrub()`: in a JSON file only strings change, each by itself. Files in `sessions/undo` are reported and never
  changed. A path that cannot be read is a ConfigError. A file is replaced under `_notebook._alone(file)`, which
  `Store.append()` and the session notebook hold when they write.

### A2 `_evaluate`, `_workspace`, `_describe`, `_typed`

```python
# _evaluate
# Run code in a namespace and return what it showed, as a notebook cell would:
def evaluate(code: str, ns: dict[str, Any], *, timeout: float | None = None, cancel: threading.Event | None = None,
        on_output: Callable[[str], None] | None = None, loop: Any = None, prefix: str = '<peter-') -> EvalResult
def real_stdout() -> TextIO  # The person's own standard output, also while agent code runs
def result_text(result: EvalResult, *, budget: int) -> str  # What the model reads about a call: the output, then how the code ended and which names and settings changed
# _workspace
def caller_frame() -> FrameType  # The first calling frame outside pyptr, the standard library and installed packages
def place(filename: str) -> str  # Whose code a file is: pyptr, library or user
def has_locals(frame: FrameType) -> bool  # Whether a frame has variables of its own beside its globals: a function, a class body, exec() with locals
def of_frame(frame: FrameType) -> dict[str, Any]  # The namespace of a caller: its globals, or in a function a flat dict of the globals, then the variables
def write_back(frame: FrameType, before: Mapping[str, Any], ns: Mapping[str, Any]) -> dict[str, Any]  # Give the variables of a running function the values that agent code assigned
class Layer:  # The namespace of a sub-agent: it reads the parent's names, and its assignments stay here
    def own(self) -> dict[str, Any]  # The names assigned here
    def refresh(self) -> None  # Before each call: take over what changed in the parent
    def trim(self) -> None  # At the end: let go of the parent's objects, except those that functions defined here use
class Snapshot:  # The names of a namespace, each with its id, its class and a cheap signature, and the settings of the process
def snapshot(ns: Mapping[str, Any]) -> Snapshot  # Take a snapshot of the public names that are not modules
def diff(before: Snapshot, after: Snapshot) -> Difference  # The names added, changed (rebound, or the same object with another signature) and removed, and the settings
def listed(names: Iterable[str], most: int = 12) -> str  # "a, b, c and 5 more"
def workspace_block(ns: Mapping[str, Any], *, budget: int = 600, focus: Iterable[str] = ()) -> str  # The `<workspace>` block: the names in `focus`, then the largest objects, then the rest as counts by type
def environment_block(*lines: str) -> str  # The `<environment>` block: date, working directory, front end, Python, and the installed data packages
def shell() -> Any  # The running IPython shell, or None
def mark() -> int  # The place in the person's history to give to `user_ran` later: after the cell that runs now
def user_ran(since: Any) -> list[str]  # The statements the person ran since a mark, one line each and without secrets, except those that call `peter`
# _describe
@typed def shape_of(x: Any, /) -> str  # The shape or length of an object in a few characters, or "" when it has none that is cheap to know
def nbytes(obj: Any, *, most: int = 10000) -> int | None  # The memory an object takes with what it holds, in bytes, or None when it is not cheap to know
def size_text(n: int | None) -> str  # A size for people: 812 B, about 3.4 MB when it is an estimate, or "" when it is not known
@typed def describe(obj: Any, /, *, budget: int = 150) -> str  # Describe an object in a few lines: class, shape, size, columns, keys or fields, and typical values
def named(name: str, x: object, *, budget: int) -> str  # An object described beside its name. A text whose name looks like a secret stays hidden
def describer[F: Callable[..., Any]](*classes: type | str) -> Callable[[F], F]  # Register a describer for classes, given themselves or as "package.Class"
class InOrder(reprlib.Repr):  # Dicts in their own order, where reprlib sorts them. Of a large set some items, sorted
# _typed
class Typed[**P, R](Protocol):  # What `typed` makes
    def register[F: Callable[..., Any]](self, *classes: type | str) -> Callable[[F], F]
    def find(self, cls: type) -> Callable[..., R]
def typed[**P, R](default: Callable[P, R]) -> Typed[P, R]  # Make `default` a function that dispatches on the class of its first argument
```

- `evaluate()` raises nothing except KeyboardInterrupt, whose `.result` has what ran. It goes statement by statement,
  stops at the first error and shows the last expression as Jupyter does. Top-level `await` works. Figures come back as
  PNG images. It neither gates nor takes the lane: the caller does. A stop is repeated until the code has stopped, and
  a Ctrl-C ends the run also when the code caught it.
- Only output written in the context of the call is captured, also from threads it starts; `input()` raises EOFError;
  `!cmd` runs as a captured program. Agent code is compiled as `<peter-N>`, by which the gate finds its lines and
  `by_agent()` knows who wrote a function. Code of the person that pyptr runs for them, typed in the chat or run by
  `replay()` from a script, a notebook or a cell that they added, is compiled as `<cell-N>`. Both are compiled with
  `optimize=0`: their assert statements also run under `python -O`.
- `EvalResult.outputs` are nbformat outputs in order, `output` is their text. `result_text()` redacts and caps.
- `describe` and `preimage` are `typed` functions: `.register(cls or "package.Class")`. A describer that fails is
  replaced by the default.
- `snapshot()` keeps no reference to data. `Layer` is a sub-agent's namespace: a flat copy that is refreshed.

### A3 `_gate`, `_undo`

```python
# _gate
MODES = ('plan', 'manual', 'edits', 'auto', 'yolo')
POLICY_TEXT
MODES_TEXT: str
class Verdict:  # What happens with a call: it runs, a person is asked, or it is refused
    action: Literal['allow', 'ask', 'deny']; reason: str; level: int; summary: str; rule: str | None
class Op:  # One operation
    kind: Kind; target: str; detail: str
def table() -> dict[str, Any]  # Commands and functions with their risk, from data/risk.json
class Rules(list[Rule]):  # Permission rules
def rules(*, scope: str | None = None) -> Rules  # The permission rules in force, or those of one settings layer. ConfigError when a settings file cannot be read or holds a value that is not valid, or a text that is no rule
# Show or change the permission rules:
def permissions(*, allow: str | Iterable[str] | None = None, ask: str | Iterable[str] | None = None, deny: str | Iterable[str] | None = None,
        remove: str | Iterable[str] | None = None, scope: str = 'project') -> Rules
def secret_file(path: str) -> bool  # Whether a file with this path usually holds keys
def is_inside(path: str, folders: Iterable[str]) -> bool
def real_path(path: str, *, link: bool = False) -> str  # The real path. With `link` the last part keeps its name, as when it is deleted
def expanded(cwd: str, word: str) -> str  # A word of a command with the values of its variables. The `$PWD` of a shell is the folder it runs in, not Python's
class Guard:  # The gate of one run
    mode: str; root: Path | None; rules: Rules; ask: Callable[[Approval], Answer] | None; on_write: Callable[..., None] | None
    on_spawn: Callable[[str, str], None] | None; emit: Callable[..., list[dict[str, Any]]] | None; notes: list[str]; spawned: bool; waited: float
    blocked: str  # what nobody could say yes to, when `noninteractive_ask` is "stop"
    places: Folders
def parse(code: str) -> ast.Module | None  # The syntax tree, which nobody may change
@contextmanager def without_warnings() -> Iterator[None]  # Parsing says nothing; one thread at a time changes Python's warning filters
def read_code(code: str, guard: Guard, ns: Mapping[str, Any]) -> Reading | None  # What the code does as far as its text says
def check_code(code: str, guard: Guard, ns: Mapping[str, Any]) -> Verdict  # Judge code before it runs: what is refused, your rules, secrets, and whether the mode asks about it
def check_tool(name: str, args: Mapping[str, Any], guard: Guard, *, level: int | None = None) -> Verdict  # Judge a tool call or a `peter.<name>()` call from agent code
def decide(verdict: Verdict, guard: Guard, *, tool: str, detail: str = '') -> str | None  # Ask the person when the verdict says so
@contextmanager def armed(guard: Guard) -> Iterator[None]  # Watch what this thread, and the threads it starts, do inside the block, and ask or refuse at that moment
@contextmanager def trusted(guard: Guard | None = None) -> Iterator[None]  # pyptr's own file, process and network work is not gated; code of the agent that it calls back is, by the running call or else by a call of guard
def in_call[T](fn: Callable[..., T]) -> Callable[..., T]  # A function that agent code hands to pyptr for later stays gated by that call; outside agent code the function itself
def read_variable(name: str) -> None  # Agent code read an environment variable: judge a secret name like a secret file that is read
def risk(code: str, *, kind: str = 'python', ns: Mapping[str, Any] | None = None) -> Risk  # How far code reaches, read from its text
def mode_text(mode: str, *, can_ask: bool) -> str  # The <mode> block that tells the model what runs, what asks and what is refused
# _undo
@typed def preimage(obj: Any, /) -> Callable[[], None] | None  # Keep the content of an object as it is now, so that undo can put it back
class RewindReport:  # What a rewind or a redo did, by item ("object df", "file out.csv")
    restored: dict[str, str]; not_restored: dict[str, str]; checkpoints: list[int]
    def add(self, item: str, how: str = '', *, why: str = '') -> None  # Each item is reported once, by its last outcome
class Checkpoints:  # The undo history of one session
    def before(self, ns: dict[str, Any], code: str | None, *, label: str, turn: int) -> int  # Start a checkpoint before a call
    def save_file(self, path: Path, *, going: bool = False, to: Path | None = None) -> None  # Keep the old content of a file before its first change in this checkpoint
    def save_command(self, command: str, folder: str) -> None  # A process is about to start: keep the files its command names, and list the project to see what changes
    def after(self, ns: dict[str, Any], *, changes: Changes | None = None, spawned: bool = False) -> list[str]  # End the checkpoint
    def keep(self, folder: Path) -> None  # Keep the files in this folder, also after the session ends, and take up what is there already
    def put(self, places: Mapping[int, int]) -> None  # Say where calls stand in the conversation from now on, also in what a later process reads
    def rewind(self, ns: dict[str, Any], to: int | None = None, *, force: bool = False, preview: bool = False, confirm: Callable[[str], bool] | None = None, report: RewindReport | None = None) -> RewindReport  # Put back the names, objects and files
    def redo(self, ns: dict[str, Any], *, confirm: Callable[[str], bool] | None = None, report: RewindReport | None = None) -> RewindReport  # Take back the last rewind, as long as nothing else ran since
    def list(self) -> list[dict[str, Any]]  # The calls that can be undone, oldest first
@contextmanager def whole() -> Iterator[None]  # A Ctrl-C waits until the block has ended
```

- One python call goes `check_code`, `decide(verdict, guard, tool="python", detail=code)`, `Checkpoints.before`,
  `armed(guard)`, `evaluate`, `Checkpoints.after(ns, changes=result.changes, spawned=guard.spawned)`. In plan mode it
  runs in `dict(ns)`.
- A `write` rule that denies or asks also speaks about deleting or moving a folder above what it names. Patterns in
  a command (`rm -r dat*`) are looked up.
- `guard.notes` go to the model also when the status is ok, because agent code can catch `Denied`.
- `guard.ask` is called while output is captured, so front ends write to `real_stdout()`. `guard.waited` is the time
  questions took; it is left out of the time of a call.
- A question goes to the hooks of `permission_request` first, then to the person. With nobody there the call is refused,
  or with `noninteractive_ask="stop"` the run ends as `blocked`.
- The gate prevents accidents and is no sandbox. A secret file is known by its name. Not seen: what a started program
  opens by itself (`grep -r`, `tar .`), and file names that go through a pipe or a shell variable (`xargs cat`,
  `F=.env; cat $F`). Text that a shell reads (`sh -c`, `echo '...' | sh`, `sh <<< '...'`, here-documents) is judged.
- `Checkpoints.keep(folder)` keeps file copies for later processes; objects are kept in memory only.

### A4 `_providers`, `_usage`

```python
# _providers
class ProviderRecord:  # One provider as an adapter sees it
    name: str; api: str; label: str; base_url: str | None; env: tuple[str, ...]; local: bool; default_model: str | None; extra: dict[str, Any]
registered: dict[str, _Registered]
def register(name: str, factory: Callable[[], Provider], *, env: str | Sequence[str] = (), base_url: str | None = None, local: bool = False) -> None  # Add a provider, or replace the one of that name
def record(name: str) -> ProviderRecord  # The record of a provider, with settings and endpoint variables applied
def key_for(provider: str) -> str | None  # The API key of a provider: its environment variables in order, then the one `pyptr.setup()` stored
def key_origin(rec: ProviderRecord, url: str | None) -> str  # What a key used at an address belongs to: the origin, or the provider when one key serves all its regions
def status(rec: ProviderRecord) -> tuple[bool, str]  # Whether a provider can be used, and what makes it so or what to do
def resolve(ref: str | Provider | None = None, *, kind: str = 'chat', ready: bool = True) -> tuple[Provider, ModelInfo, str | None]  # The provider, the model and the thinking level a model reference names
def providers(*, check: bool = False) -> list[dict[str, Any]]  # Every provider and whether it can be used, as a `Listing`
def models(provider: str | None = None, *, kind: str | None = None, refresh: bool = False) -> list[ModelInfo]  # The models pyptr knows. The list prints as a table of its first 40
def offline(rec: ProviderRecord) -> list[ModelInfo]  # The declared and catalog models of a provider, each id once
def names() -> list[str]
# _providers._catalog
def aliases() -> dict[str, str]  # Short names to refs: `sonnet` is `anthropic/claude-sonnet-5-6`
def facts(model: ModelInfo) -> dict[str, Any]  # What is known of a model beyond ModelInfo, as the text at the top of this file says. {} when unlisted
def level(model: ModelInfo, wanted: str | None) -> str | None  # The thinking level to send: the wanted one if the model takes it, else the next higher, else the next lower
def rates(model: ModelInfo, prompt: int = 0) -> tuple[float | None, ...]  # USD per million tokens for a prompt of that size: input, output, cache read, cache write
# _providers._http
def client() -> httpx2.Client  # The shared client
def send(method: str, url: str, *, headers: Mapping[str, str] | None = None, json: Any = None, timeout: float = 30) -> httpx2.Response  # One request with the whole reply in memory
# Send a request and yield the (event, data) pairs of its server-sent event stream:
def stream_sse(method: str, url: str, *, headers: Mapping[str, str], json: Any, cancel: threading.Event, timeout: float | None = None) -> Iterator[tuple[str, str]]
# The raw chunks of a streamed reply; as `stream_sse()` otherwise:
def stream_bytes(method: str, url: str, *, headers: Mapping[str, str], json: Any, cancel: threading.Event, timeout: float | None = None,
        on_headers: Callable[[Mapping[str, str]], None] | None = None) -> Iterator[bytes]
# Call `fn`, again after a wait when it fails with a retryable ProviderError, up to `max_attempts` times in all:
def with_retries[T](fn: Callable[[], T], *, cancel: threading.Event, on_retry: Callable[[int, float, ProviderError], None] | None = None) -> T
def retryable(text: str) -> bool  # Whether an error a provider reports inside a stream (its type, code and message) may pass by itself
def failed(request: Request, error: Exception, content: Sequence[Block] = (), *, usage: Usage | None = None) -> Message  # The closing message of a stream that broke off: `aborted` when the run was cancelled, else `error`
def explain(raw: str) -> tuple[str, str]  # The error type and text of the body shapes providers use
# _providers.fake
def fake(script: Any = None, *, name: str = 'fake', kind: str = 'chat') -> Fake  # A provider that answers from a script instead of a model
class Fake:  # What `fake()` returns
    def models(self) -> list[ModelInfo]
    def stream(self, request: Request) -> Iterator[Delta | Message]  # Answer one request, in pieces as a real provider does
    def decide(self, state: dict[str, Any], question: dict[str, Any]) -> dict[str, Any]  # Answer one System 1 question as the reply body of a System 1 server
# _usage
class Ledger:  # The model requests of a session, one row each
    def __iter__(self) -> Iterator[Usage]
    def __len__(self) -> int
    def add(self, usage: Usage) -> None  # Record one request here and in every parent
    def totals(self) -> Usage  # The sum of all rows
    def check(self, budget: Mapping[str, float] | None) -> None  # Raise BudgetExceeded when a limit is reached
def price(usage: Usage, model: ModelInfo, *, hour_write: int = 0) -> float | None  # USD cost of one request, or None when a count or a price it needs is unknown
def of_reply(reply: Message, model: ModelInfo) -> Usage | None  # What a reply used, with the provider, the model and the cost; unknown counts when it has content but tells none, None for a failed or empty reply without counts
```

- `resolve()` takes `"sonnet"`, `"anthropic/claude-sonnet-5-5"`, `"openai/gpt-x:high"` (`:level` is the thinking), a
  provider, or None for the default. Callers check `model.kind`. A `SetupError` names the fix; `ready=False` skips the
  check for a key, which a recorded or cached answer does not need. Consent is asked by B1 (`_loop.consent`).
- An adapter is `Adapter(record)`, found by `record.api` in `ADAPTERS`; making one sends nothing. `stream(request)`
  yields `Delta`s and ends with one `Message`; a failure is a message with `stop_reason` "error" (`_http.failed`).
  Tool calls run only when `stop_reason` is "tool_use".
- `_http` is the only module that imports httpx2. Without `timeout=` a stream waits `first_byte_timeout`, then
  `idle_timeout`. `with_retries()` tries again only before the first delta.
- The failed `Message` of an HTTP adapter carries `meta["retryable"]`: False when `with_retries()` gave up, else the flag
  of the error that cut the reply. The loop repeats a request at most twice, and only when the flag is True, or, without
  the flag, when `retryable(text)` says so. `status_error()` obeys the header `x-should-retry`.
- A value that pyptr does not know never discards what arrived. An unknown block, event, delta or usage field is
  skipped. An unknown stop reason counts as a normal end (as `length` where the provider says that the reply is
  incomplete), and the person gets a notice with the provider's word. A missing stop reason means that the reply is
  incomplete. Once the stop reason is there, a connection that breaks or falls silent does not undo the reply.
- An HTTP adapter gives each `ToolCall` a name of at most 64 characters from `[A-Za-z0-9_-]` (others become `_`) and an
  id that no earlier call of the request has.
- `status(record)` says whether a provider is ready and why. `key_for()` looks in the environment, then in
  `_auth.stored_key()`; a key goes only to the address it belongs to.
- `Ledger(parent)` adds to the parent too. An unknown cost stays None and never trips a cost budget.

### A5 `_tools.files`, `search`, `proc`, `output`

```python
# _tools.files
READ_TEXT: str
READ_SCHEMA: dict[str, Any]
EDIT_TEXT: str
EDIT_SCHEMA: dict[str, Any]
WRITE_TEXT: str
WRITE_SCHEMA: dict[str, Any]
def resolve(path: str | os.PathLike[str]) -> Path  # The absolute path a model or a person means
def read(path: str | os.PathLike[str], *, offset: int | None = None, limit: int | None = None) -> ToolResult  # Read a text file, an image or a notebook
def edit(path: str | os.PathLike[str], edits: Sequence[Mapping[str, str]]) -> ToolResult  # Replace pieces of a text file, all of them or none
def write(path: str | os.PathLike[str], content: str) -> ToolResult  # Write a text file, creating its folders
def accepted_image(image: Image) -> Image | Text  # An image as providers accept it, whatever type a tool gave it, or a line in its place
# _tools.search
def grep(pattern: str, path: str | os.PathLike[str] = '.', *, glob: str | None = None, ignore_case: bool = False, context: int = 0, limit: int = 100) -> Matches  # Find text in files: search their contents, one line at a time, for a regular expression; a notebook is searched as `read` shows it
def find(pattern: str, path: str | os.PathLike[str] = '.', *, limit: int = 1000) -> Files  # Find files by glob
def ls(path: str | os.PathLike[str] = '.', *, limit: int = 500) -> Listing  # List a folder, hidden and ignored names included
# _tools.proc
def sh(cmd: Command, *, timeout: float | None = None, cwd: str | os.PathLike[str] | None = None, input: str | None = None, env: Mapping[str, str] | None = None) -> ShResult  # Run a program and wait for it
def spawn(cmd: Command, cwd: Any, env: Mapping[str, str] | None, **streams: Any) -> subprocess.Popen[bytes]  # Start a program in a process group of its own, away from the terminal
def kill(process: subprocess.Popen[bytes]) -> None  # Kill a program and what it started, and wait briefly until it is gone
def bg(cmd: Command, *, name: str | None = None, cwd: str | os.PathLike[str] | None = None, stdin: bool = False) -> Job  # Start a program in the background
def jobs() -> list[Job]  # The background jobs of this process, oldest first
# _tools.output
def clean(text: str) -> str  # Terminal output as it would look: no color codes, and only the last state of a progress bar
def cap(text: str, budget: int) -> str  # Shorten text to a token budget, keeping its start and end
def out(id: str) -> str  # The full text behind a shortened output
```

- `read`, `edit` and `write` return failures as `ToolResult(is_error=True)`; the others raise built-in exceptions.
- They do not gate themselves: B3 calls them under `trusted()` after its own check. A `Job` that agent code holds passes
  the gate when it is written to or killed.
- `cap()` keeps the full text under an id and names `peter.out(id)`.

### B1 `_gateway`, `_session`, `_loop`, `_store`, `_ui`

```python
# _gateway
OPTIONS
class Peter:  # Runs an agent in this Python session
    # Give the model a task on the objects of this Python session, or ask it one question about data:
    def __call__(self, /, prompt: Any = None, *data: Any, model: Any = None,
            mode: Literal['plan', 'manual', 'edits', 'auto', 'yolo'] | None = None, session: Session | None = None,
            ns: dict[str, Any] | None = None, tools: Any = None, skills: Any = None, plugins: Any = None, agents: Any = None,
            parallel: int | None = None, returns: Any = None, choices: Any = None, levels: Any = None, threshold: float | None = None,
            min_confidence: float | None = None, uncertain: Any = None, budget: Mapping[str, float] | None = None, until: Any = None,
            replay: str | None = None, background: bool = False, run: bool = True,
            thinking: Literal['off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'] | None = None, max_turns: int | None = None,
            context: str | None = None, system: str | None = None, images: Any = None, timeout: float | None = None, quiet: bool | None = None,
            name: str | None = None, record: bool | None = None, **named_data: Any) -> Any
    def stream(self, /, prompt: Any, *data: Any, **options: Any) -> Iterator[Event]  # Like `peter()`, but gives the events while the run goes on
    def aio(self, /, prompt: Any, *data: Any, **options: Any) -> Coroutine[Any, Any, Any]  # Like `peter()`, for `await`
peter = Peter()
def split(options: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]  # The objects given by name, and the options
@contextmanager def undone(session: Session, back: Callable[[], None]) -> Iterator[None]  # Take the call back when the session did not begin to run
class Call:  # The arguments of one call, sorted
    def run(self) -> Any  # What `peter()` returns for the call
    def events(self) -> Iterator[Event]  # What `peter.stream()` returns for the call
    def aio(self) -> Coroutine[Any, Any, Any]  # What `peter.aio()` returns for the call
    def is_question(self) -> bool  # Whether a System 1 model answers: one is named, or an option only it understands is given
    @contextmanager def asking(self) -> Iterator[dict[str, Any]]  # The arguments of `decide()`, with the setting `replay`
    def start(self) -> Any  # Do what the call asks for: the chat, a team, a loop, a replay, or a run of a session
    def namespace(self) -> dict[str, Any]
    def home(self) -> CodeType | None  # The function that the session works for, if a function made the call without `ns=`
    def labelled(self) -> dict[str, Any]  # The objects given to the call, by the names the model is told
    def build(self) -> tuple[Session, Callable[[], None]]  # The session with the prompt queued and the options set, and a function that takes all of it back
def typed(text: str | None, **options: Any) -> Any  # `peter(text)` for what a person typed at a prompt of pyptr: there /goal and /loop are commands
def bind(ns: dict[str, Any], objects: Mapping[str, Any]) -> dict[str, bool]  # Make the objects reachable by name
# _session
def optional(module: str, name: str) -> Any  # A function of a module that may not be there, or None
def attempt(module: str, name: str, *args: Any) -> Any  # What such a function gives, or None
class Input:  # Something that waits to be sent to the model
    kind: str; text: str; images: list[Image]; name: str; secret: bool
class Session:  # A conversation with a model that works on live Python objects
    id: str; kind: str; name: str | None; parent: Session | None; children: list[Session]; ns: dict[str, Any]
    status: str  # idle, running, waiting, done, error, aborted, blocked, budget, max_turns, interrupted
    reason: str | None; error: BaseException | None; messages: list[Message]; value: Any; usage: Ledger; checkpoints: Checkpoints
    settings: dict[str, Any]  # what the calls fixed for it
    state: dict[str, Any]  # for other units, keyed by unit name
    @classmethod def restored(cls, stored: _store.Stored, ns: dict[str, Any]) -> Session  # A session as its file tells it
    model: str  # The model it uses, read-only. `session("...", model=...)` changes it
    mode: str  # plan, manual, edits, auto or yolo
    turns: int  # How many prompts the model was given
    text: str  # The last answer without the tags around a plan, or an empty text
    plan: str | None  # The last plan that the model proposed in the mode plan, or None
    objects: dict[str, Any]  # The objects that the model's code made or changed, by name, as they are now
    cost: float | None  # USD so far, with sub-agents
    root: Session  # The session that a person started
    file: Path | None  # The file it is recorded in, or None
    notebook: Path | None  # The notebook it is recorded in, or None
    def __call__(self, prompt: str | None = None, *data: Any, **options: Any) -> Any  # Go on with the conversation
    def __or__(self, prompt: str) -> Session
    def stream(self, prompt: str, *data: Any, **options: Any) -> Iterator[Event]  # Like calling the session, but gives the events while it runs
    def aio(self, prompt: str, *data: Any, **options: Any) -> Coroutine[Any, Any, Any]  # Like calling the session, for `await`
    def step(self, turns: int = 1) -> Session  # Run at most this many model requests, then pause
    def wait(self, timeout: float | None = None) -> Session  # Wait until the session has ended, whichever thread runs it, and answer what a background session asks meanwhile. ConfigError on the thread that runs it
    def check(self) -> None  # Raise the error the last run ended with, if any
    def steer(self, text: str, *, follow_up: bool = False) -> None  # Send the model a message while it works, from any thread
    def put(self, item: Input) -> None  # Queue a message for the model, without the secrets in it
    def take(self, *, idle: bool) -> list[Input]  # The messages to send now: all but follow-ups, or one follow-up when the model has nothing else to do
    def cancel(self) -> None  # Stop the run, from any thread
    def fork(self, at: int | None = None, *, share: bool = False) -> Session  # A new session with a copy of this conversation. One that agent code makes counts as a new sub-agent, and the running session is its parent when it has none. A fork of a sub-agent reads the names of the caller, as the sub-agent does
    # Undo calls or whole turns of the model: names, objects, files, and what it remembers of them:
    def rewind(self, turn: int | None = None, *, to: int | None = None, conversation: bool = True, workspace: bool = True, force: bool = False,
            preview: bool = False) -> RewindReport
    def redo(self) -> RewindReport  # Take back the last `rewind()`, as long as the session has not run since
    def compact(self, focus: str | None = None) -> None  # Replace the older part of the conversation by a summary now, or after the current step of a running session
    def on(self, event: str, fn: Callable[[Event], Any], *, matcher: Any = None) -> Callable[[], None]  # Call `fn(event)` whenever something happens in this session. ConfigError for an async function, as with hook()
    def emit(self, type: str, **data: Any) -> list[dict[str, Any]]  # Tell the listeners, the hooks and the front end
    def append(self, entry: dict[str, Any]) -> None  # Record something in the session's file
    def open(self) -> None  # Start the session's file, once
    def facts(self) -> tuple[str, str | None, str]  # The model, its thinking level and the mode
    def use(self, model: Any) -> None  # Take a model: a name, a provider, None for the default, or what `_providers.resolve()` returned
    def configure(self, options: Mapping[str, Any]) -> Callable[[], None]  # Apply the options of a call
    def check_free(self) -> None  # ConfigError while the session runs, or when another process went on with it
    def answered(self) -> bool  # Whether the model has answered all it was given; a summary is no question
    def has_work(self) -> bool  # Whether something is queued, or the last answer is missing
    def front_end(self) -> UI
    def go(self, *, steps: int | None = None, background: bool = False, loop: Any = None) -> Session  # Run what is queued
    def follow(self, turn: Session) -> Session  # Take over a turn that was replayed from a recording as the next one of this conversation
    def events(self) -> Iterator[Event]  # Run what is queued and give the events
@contextmanager def working_for(frame: FrameType, ns: dict[str, Any]) -> Iterator[None]  # The variables of a function go into the namespace, and what is assigned there meanwhile comes back
def stricter(mode: str, other: str) -> str
def is_answer(message: Message) -> bool  # Whether the model had finished with this message
# A session that has not started:
def new_session(*, ns: dict[str, Any], model: str | Provider | tuple[Provider, ModelInfo, str | None] | None = None, mode: str | None = None,
        parent: Session | None = None, kind: str = 'chat', **settings: Any) -> Session
def wait(sessions: Iterable[Session], timeout: float | None = None) -> list[Session]  # Wait for several sessions
# _loop
def current_run() -> Run | None  # The run whose code is being executed here, or None
def run(session: Session, ui: UI | None = None) -> Iterator[Event]  # Run what is queued in a session and give the events
# Run one tool call in a session as if its model had made it: gate, undo, recording and hooks are the same:
def run_call(session: Session, call: ToolCall, note: str, *, timeout: float | None = None, cancel: threading.Event | None = None,
        mode: str | None = None) -> ToolResult
class Run:  # One run of a session: from a prompt to the model's last answer
    session: Session; ui: UI; lane: Lane; cancel: threading.Event; guard: Guard; tools: dict[str, Tool]; budget: Mapping[str, float] | None
    provider: Provider; model: ModelInfo; thinking: str | None; turn: int; most: int; call_id: str | None  # the call that runs now
    returned: bool  # `peter.ret()` was called
    rows: list[Usage]  # The model requests of this run, with those of sub-agents and System 1
    def show(self, event: Event) -> None  # Pass an event on: at once to the front end, and to whoever reads `events()`
    @contextmanager def active(self) -> Iterator[None]  # This is the current run inside the block
    def begin(self) -> None  # Take the session
    def events(self) -> Generator[Event, None, None]  # The run
    def compact(self, focus: str | None = None) -> None  # Compact the conversation outside a run
def consent(provider: Provider, model: ModelInfo, ui: UI) -> None  # Make sure the person allowed sending data to a provider, and ask them once if they can answer
# _store
spent = Ledger()
live: weakref.WeakValueDictionary[str, Session]
def now() -> str
class Store:  # The file of one session
    def append(self, entry: Mapping[str, Any]) -> dict[str, Any]  # Write an entry and return it as written: with an id, the id before it and the time, and without secrets
    def is_behind(self) -> bool  # Whether another process has written to the file since, or did between two entries of this one
def clean(value: Any) -> Any  # The value without secrets
def read(path: Path) -> Stored  # Rebuild a session. ConfigError for a file whose header has a format greater than 1. Unknown fields of a message or of usage are ignored
def sessions(*, project: bool = True) -> list[dict[str, Any]]  # The sessions of this project, the last used first
def jobs(*, kill: bool = False) -> list[dict[str, Any]]  # What was started in the background of this Python process: sessions, programs and apps
def remember(session: Session) -> None  # Note the session that `last()` returns
def last() -> Session | None  # The session that ran last in this Python process, or None
def resume(which: str | Path | None = None, *, ns: dict[str, Any] | None = None) -> Session  # Go on with an earlier session
def find(which: str | Path | None) -> Path  # The file of a session, by its id, the start of it or a path
def usage(session: Session | None = None) -> dict[str, Any]  # The model requests of a session, with those of its sub-agents, or of this whole Python process
# _ui
def pick(session: Session | None) -> UI  # The front end for a run that starts here
def safe(text: str) -> str  # Text of a model or a tool made safe to show: control, format and surrogate characters appear as <U+XXXX>; newline, tab, U+200C and U+200D stay
class QuietUI:  # Shows nothing and asks nothing
    def emit(self, event: Event) -> None
    def approve(self, request: Approval) -> Answer
    def ask(self, questions: list[Question]) -> list[str]
class ScriptUI(QuietUI):  # The front end of a script that nobody watches: it shows nothing, and a warning becomes a Python warning
    def emit(self, event: Event) -> None
class ChildUI(QuietUI):  # The front end of a sub-agent: its questions go to the person of its parent. It shows nothing but how the members of a team start and end, as output of the call that waits for them
    def emit(self, event: Event) -> None
    def approve(self, request: Approval) -> Answer
    def ask(self, questions: list[Question]) -> list[str]
class PlainUI:  # Lines of text: the answer while it arrives, one line for each tool call, and questions on the terminal
    def __init__(self, *, can_ask: bool = True, aside: bool = False) -> None  # With `aside` the lines go to standard error
    def emit(self, event: Event) -> None
    def approve(self, request: Approval) -> Answer
    def ask(self, questions: list[Question]) -> list[str]
```

- `rewind(turn)` counts turns: 2 keeps two, -1 undoes the last, None undoes the last call that changed something. `to=`
  is a checkpoint id. A rewind of the conversation alone leaves the calls done; they count to the turn before. A
  value given by a turn that is cut goes with it, in `rewind()` and in `fork(at)`; `redo()` brings it back.
- A session cannot be copied or pickled: `copy.copy`, `copy.deepcopy` and `pickle` raise TypeError.
- `dir(session)` lists only the names for the person; the interfaces inside pyptr are left out.
- `Run.__init__` settles trust, resolves the route, loads plugins and collects tools; `events()` settles exactly once.
  `emit()` may come from any thread. A listener or hook that prints during agent code writes to the person.
- A call goes to: `_system1.decide` for a System 1 model or argument; the chat (`_console.run`, in a kernel cell
  `_jupyter.chat`) without a prompt; `_team.run_team` for `agents=` or `parallel=`; `_loops.run_loop` for `until=` or a
  literal `/goal` or `/loop`; `_replaying` when a recording answers; else a run of a session.
- Late modules that a session can do without are loaded through `_session.optional()` and `attempt()`, which give None
  and one warning when a module fails. What a person names (a team, a loop, a replay, the chat, `/mcp serve`, the
  listings) is imported plainly, so its errors reach the person.
- The session file is append-only jsonl: `header`, `message`, `code`, `file`, `model`, `mode`, `compact`, `rewind`, `redo`,
  `value`, `settle`, each with `id`, `parent` and `ts`. Other units may add types. Only the `header` entry creates the
  file. When the file is gone later, the session is no longer recorded and the person is told. The usage of a turn is in
  `settle`. A `settle` with `copied` only says how the session stands after a rewind or a redo; the notebook leaves it
  out. A `rewind` entry also has `turn`: the number of turns that are left. A redo writes its `redo` entry first and
  then the messages it brings back, with `copied` "redo": the notebook has their cells already.
- `_ui.pick()` takes the first front end that fits: notebook, chat or rendered call, plain lines, script (warnings
  only), quiet.

### B2 `_prompt`, `_compact`

```python
# _prompt
def system_prompt(session: Session) -> str  # The system prompt of a session: built once, then the same bytes for every request
def may_start(session: Session) -> bool  # Whether a session may start sub-agents: `subagents.max_depth` says how deep they go
def first_blocks(run: Run) -> list[Text]  # What the first message starts with, and the message that replaces the conversation after a compaction
def turn_blocks(run: Run) -> list[Text]  # What every prompt starts with, the first one after `first_blocks`: only what the model does not know yet
def tag(kind: str, text: str | None, /, **attributes: object) -> str | None
def within(lines: Iterable[str], budget: float) -> Iterator[str]  # The first lines that fit in a token budget
def instructions(*, own: bool = True) -> str | None  # The instruction files as blocks: the person's and, in a trusted project, the project's down to the working directory
def request(run: Run) -> Request  # The request for the provider: the system prompt, the tools, and the conversation as the model sees it
def visible(messages: Sequence[Message]) -> list[Message]
def preview(prompt: str | None = None, *data: Any, **options: Any) -> str  # The full text that a new `peter()` call would send
# _compact
def due(run: Run) -> bool  # Whether to compact before the next request: at `compact_at`, and then only after the context grew by a fifth
def limit(model: ModelInfo) -> float  # The context size, in tokens, at which compaction starts
def estimate(message: Message) -> int  # About how many tokens a message costs
def compact(run: Run, *, reason: str = 'auto', focus: str | None = None) -> None  # Replace the older part of the conversation by a summary
```

- The system prompt is built once, stored in the header and sent byte for byte. The history is append-only: thinking
  blocks go back unchanged, calls without an answer get one. A reply that failed is left out. Of a reply that was
  stopped, the text stays, followed by `[Stopped here, before the answer was complete.]`; its reasoning and calls are
  left out. A secret value that becomes known later is taken out of the system prompt and of the messages once, before
  the next request; the reasoning written until then is left out where the service checks its signature.
- `prompt_block(when=)`: `system`, `first` or `turn`.
- Compaction starts at `compact_at` and never runs on a route that keeps its own history.

### B3 `_tools`

```python
# _tools
def for_run(run: Run) -> dict[str, Tool]  # The tools the model gets in a run, by name: the built-in ones, the registered ones, then those of MCP servers
def fit(x: Any, schema: Any, where: str) -> Any  # The value as its JSON Schema wants it
def checked_args(tool: Tool, args: Any) -> dict[str, Any]
def dispatch(run: Run, call: ToolCall) -> ToolResult  # Run one call of the model and return what it reads
def detail(name: str, args: Mapping[str, Any]) -> str  # What the person sees when asked about a call
def gated[T](name: str, args: Mapping[str, Any], fn: Callable[[], T], *, level: int | None = None, summary: str = '') -> T  # Run a member of `peter`: at once for a person, and like a tool call when agent code calls it
# _tools.python
def run(ctx: Run, *, code: str, record: bool = True, timeout: float | None = None) -> ToolResult  # Run code that the gate has passed
# _tools.members
class AskThrough:  # The questions of `setup()` through the front end of a run
    can_prompt: bool
    def confirm(self, q: str, default: bool = False) -> bool
    def secret(self, q: str) -> str | None  # A front end that owns the screen has a `secret(question)` of its own
    def text(self, q: str, options: Sequence[str] = ()) -> str | None
    def choose(self, title: str, options: Sequence[str]) -> int | None
class Members:  # The helpers behind `peter.<name>`
    mcp: Any  # The MCP servers and their tools: `peter.mcp.<server>.<tool>(...)`
    app: Any  # Serve an app on the live objects
```

- `dispatch()` never raises: find the tool, check the arguments, `tool_start` hooks, gate, checkpoint, execute on the lane
  inside `agent_code()` and `armed()`, checkpoint notes, `tool_end` hooks, redact, cap, record.
- `peter.<name>`: app, bg, compact, describe, edit, find, grep, help, jobs, ls, mcp, out, plot, read, ret, search, setup,
  sh, sql, write, and registered tools. Agent code passes the gate through `gated()`; a person's own call runs at once.
- `for_run()` gives python, read, edit, write, `ask` when a person can answer, and registered and direct MCP tools.
- Texts the model reads live in `data/` or in constants named `*_TEXT`.

### C1 to C3: adapters and CLI routes

- `claude-code` and `codex` have `runs_tools = True`: during `stream()` they call `request.options["call_tool"](ToolCall)`
  on the calling thread and yield whole `Message`s before the final one. `options["notice"]` takes a text for the person.
  The CLI's own tools are off. `request.session_id` names the conversation the CLI keeps.
- They tell usage per step where the CLI does; a count that only the last message has is that of the whole turn, and the
  unknown ones before it count 0. Compaction does not run there.

### C4 `_system1`

```python
# _system1
class Decision:  # One answer of a System 1 model
    prob: float | None; probs: Mapping[Any, float]; confidence: float | None; meta: Mapping[str, Any]
class NoAnswer(Decision):  # No usable answer: the request failed, or the confidence is below `min_confidence`
    reason: str
class Decisions(list[Any]):  # The answers to one question about several inputs, in their order
    _kind: str; options: list[str]; meta: Mapping[str, Any]
    prob: list[float | None]  # The `prob` of every answer
    def to_numpy(self) -> Any  # The plain values as an array: bool, object (labels) or float
    def to_polars(self) -> Any  # The plain values as a polars Series: Boolean, Enum or Float64
def prob(x: Any, what: Literal['prob', 'confidence', 'probs'] = 'prob') -> Any  # The probabilities of System 1 answers
cache = Cache()
# Ask a System 1 model one question about each input:
def decide(question: str, data: tuple[Any, ...], named: Mapping[str, Any], *, model: Any, choices: Any, levels: Any, threshold: float | None,
        min_confidence: float | None, uncertain: Any, returns: Any, session: Session | None, images: Iterable[Image] | None = None,
        allow: Callable[[Provider, ModelInfo], None] | None = None) -> Any
```

- `YesNo(int)`, `Choice(str)` and `Score(float)` are the values; all are `Decision`s. `NoAnswer` has a `reason`.
- `decide()` looks in the cache first, then checks consent (`allow` asks the person). It emits one `decision` event.
- A cached answer needs no key, no consent and no network. The files hold neither question nor input.

### C5 `_auth`, `_setup`

```python
# _auth
def known(*, keyring: bool = False) -> None  # Let redaction know every stored credential, also those that this process has not used; those in the system's keyring only when asked
def lookup(key: str) -> dict[str, Any] | None  # The record of a credential with its secret, read anew each time; None when there is none or it is unreadable
def unreadable() -> str  # Why `auth.json` cannot be read and what to do, '' when it can
PLAIN_TEXT = 'This address is not encrypted: what is sent to it, a key included, can be read on the way.'
def unencrypted(url: str | None) -> bool  # Whether an address is http to another computer
def shown(url: str | None) -> str  # An address without user, password, query and fragment; '' for none or a malformed one
def typed(answer: str | None) -> str  # An answer without outer blanks; '' for a blank one or `/skip`. None and `/cancel` raise Dismissed
def stored_key(provider: str) -> str | None  # The key of a provider that is not in the environment
CHILD_KEY = 'PYPTR_CHILD_KEY'
def key_pair(rec: ProviderRecord) -> dict[str, str]  # The variables that sign requests to Bedrock: the id, the secret and a session token if there is one
def child_keys(provider: str) -> dict[str, str]  # The environment variables with the key of a provider, for a run in another process and another folder
# The bearer token for an MCP HTTP server:
def oauth_token(key: str, resource: str, *, challenge: str | None = None, scopes: Sequence[str] = (), client_id: str | None = None,
        callback_port: int | None = None, interactive: bool = False) -> str | None
# _setup
class Ask(Protocol):  # Asks the person
    can_prompt: bool  # Whether a person can answer
    def confirm(self, q: str, default: bool = False) -> bool  # A yes or no question
    def secret(self, q: str) -> str | None  # An answer that is not shown while it is typed
    def text(self, q: str) -> str | None  # A line of text
    def choose(self, title: str, options: Sequence[str]) -> int | None  # The index of the chosen option, from 0
class Terminal:  # Asks on the terminal, or in a notebook's input box
    can_prompt: bool
    def confirm(self, q: str, default: bool = False) -> bool
    def secret(self, q: str) -> str | None
    def text(self, q: str) -> str | None
    def choose(self, title: str, options: Sequence[str]) -> int | None
@contextmanager def screen() -> Iterator[TextIO | None]  # The terminal where a person types, when standard output goes elsewhere: nobody sees a question in a file
# Set up a provider, the default chat model or the System 1 model:
def setup(what: str | None = None, *, key: str | os.PathLike[str] | None = None, url: str | None = None, ack: bool = False, scope: str = 'user',
        ask: Ask | None = None) -> SetupResult
def checked(rec: ProviderRecord) -> tuple[bool, str]  # Whether a provider that is set up takes its key, or its CLI is signed in, and what says so
def login(provider: str, *, method: str = 'auto', scope: str = 'user', slot: str | None = None, ask: Ask | None = None) -> LoginResult  # Store a credential for a provider or an MCP server
def logout(provider: str) -> bool  # Remove the stored credential of a provider, and the consent to send data to it
def load_env(path: str | os.PathLike[str] = '.env', *, aliases: Mapping[str, str | Sequence[str]] | None = None, set_env: bool = True, override: bool = False, quiet: bool = False) -> EnvReport  # Load the variables of a `.env` file
```

- `_auth` and `_redact` are the only modules that hold secret values. `scope` is user, session or keyring.
- `child_keys(provider)` is for a run in another process: keys of the environment, of the project's `.env` and of this
  process; a provider without a variable gets its key under `CHILD_KEY`.
- `login("mcp:<server>")` signs in to an MCP server. `logout()` also takes back the consent.

### C6 `_notebook`, `_replaying`, `_loops`

```python
# _notebook
def defang(text: str) -> str  # Model text that is safe in a notebook: its HTML is shown, not run, and images from the network become links
def fence(text: str, language: str = '') -> str  # A code block that stays closed whatever the text holds
def recorder(session: Session) -> Callable[[dict[str, Any]], None] | None  # What writes the notebook of a session: a function that gets each entry of its file, without secrets
def record(path: str | os.PathLike[str] | Literal[False] | None = None) -> Path | None  # Also record the sessions of this Python process in a file you choose
def bound() -> Path | None  # The file of `record()`
def recordings() -> list[Path]  # The notebooks of the sessions of this project, newest first
def export(src: str | os.PathLike[str] | Session, dst: str | os.PathLike[str] | None = None, *, format: str = 'python') -> Path  # Write a recording as a Python script: what ran and was not undone, in order. ConfigError when `dst` ends in .ipynb or .qmd
# _replaying
def lookup(prompt: str, frame_key: str, options: Mapping[str, Any] | None = None) -> Recording | None  # The recorded turn for a call: by its prompt, and by how many calls with that prompt came before
def play(recording: Recording, ns: dict[str, Any]) -> Session  # Run the code of a recorded turn
def answered(session: Any) -> bool  # Answer a prepared session from a recording: one agent, or a team with its members, whose prompts wait in them
def unfinished(bad: Mapping[str, str], size: int) -> str  # Why a team did not finish: `bad` has the status of each member that did not
def replay(path: str | os.PathLike[str], ns: dict[str, Any] | None = None, *, live: bool = False, model: Any = None) -> ReplayResult  # Run a recording again: its code, in order, in your namespace, without asking a model
def turns(path: str | os.PathLike[str] | None = None) -> list[dict[str, Any]]  # List the prompts in a recording, without running anything
# _loops
def run_loop(kind: str, prompt: str, *, until: Any = None, options: Mapping[str, Any]) -> Session  # Send a prompt in rounds, each a turn of one session
def improve(path: str | os.PathLike[str], prompt: str, *, until: Any = None, budget: Mapping[str, float] | None = None, **options: Any) -> Session  # Have the agent improve a script or notebook in rounds, and keep the best version
```

- A recorded turn is found by its prompt, its place among equal prompts, and the harness id and system prompt. A plan
  does not answer a call in another mode, nor the other way round.
- `replay` is auto, replay, live or off. `answered()` does the same for a team that waits to start. The `options` of
  `lookup()` may hold `session`: when it is None, a recorded steer does not answer the call.
- A notebook whose `metadata.pyptr.format` is greater than 1 raises ConfigError, for reading and for adding to it.

### C7, C8 `_mcp`

```python
# _mcp.client
def known_tools(spec: ServerSpec, *, fresh: bool = False) -> list[dict[str, Any]] | None  # The tools of a server without asking it; None when it was never asked
def forget(name: str, spec: ServerSpec | None = None) -> None  # Close a server's connection
# _mcp.config
@contextmanager def ours() -> Iterator[None]  # pyptr's own file, process and network work, which the gate leaves alone also while agent code runs
def load() -> dict[str, ServerSpec]  # Every configured server by name
def expand(text: str, unset: list[str] | None = None) -> str  # Fill in `${NAME}`, `${env:NAME}` and `${NAME:-default}`, `${userHome}` and `${workspaceFolder}`. The names without a value go into `unset`
# Add an MCP server to pyptr's configuration:
def mcp_add(name: str, command: str | None = None, args: Iterable[str] = (), *, url: str | None = None, env: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None, exposure: str = 'python', timeout: float = TIMEOUT, scope: str = 'user') -> ServerSpec
def mcp_remove(name: str, *, scope: str = 'user') -> bool  # Remove an MCP server from pyptr's configuration and close its connection
def current(name: str) -> ServerSpec  # A usable server by name
# _mcp.namespace
def python_name(name: str) -> str  # A server, tool or argument name as a Python name: `max-results` is `max_results`, `class` is `class_`
def make_tool(spec: ServerSpec, tool: Mapping[str, Any], label: str) -> Callable[..., Any]  # A tool as a Python function with the arguments of its schema
def namespace() -> McpNamespace  # What `peter.mcp` is
def mcp(server: str | None = None, *, tools: bool = False, refresh: bool = False) -> Listing  # List the MCP servers of pyptr and of the other agents on this computer, or their tools
def catalog(budget: int = 1500) -> str | None  # The part of the prompt that lists the MCP tools, or None without servers
def direct_tools() -> list[Tool]  # The tools with exposure "direct", which the model gets as tools of their own
# _mcp.server
# Let other agents on this computer work in this Python session, on the objects in memory:
def serve(tools: Iterable[str] | None = None, *, ns: dict[str, Any] | None = None, port: int | None = None, stop: bool = False, mode: str | None = None,
        block: bool = False, label: str | None = None) -> ServerHandle | None
# _mcp.bridge
def main(argv: list[str] | None = None) -> int  # Run the server on the standard streams until the client closes them
```

- MCP tools are `peter.mcp.<server>.<tool>()` and pass the gate as `mcp__<server>__<tool>`; with `exposure="direct"` the
  model gets them as tools. When two direct tools would share that name, the ones it does not spell exactly get a name
  with a hash.
- The server's calls run through `_loop.run_call()` on the main thread when it is free. Its gate never asks.

### C9, C10 `_console`, `_jupyter`

```python
# _console
def run(session: Session | None = None, *, stdin: bool = False) -> Session | None  # Open the chat, and return when the person leaves it
def ui(session: Session) -> UI | None  # The front end for a call: that of the open chat, or a rendering of this one call when a terminal shows it
# _console.grammar
def approval(text: str, rule: str | None) -> Answer | None  # The answer to an approval question, or None when the text is not one
def choices(text: str, options: list[str], *, multi: bool = False) -> str  # An answer in the words of the options, given by number or by how they start. Else the text itself
def counted(n: int, what: str) -> str  # A number of things: 1 line, 2 lines
def spent(rows: Sequence[Usage]) -> str  # Tokens and cost. What is unknown is said to be; a cost of zero is left out
def elapsed(seconds: float) -> str  # How long something took: 3.1 s, 1m 05s
# _console.plain
class Boxed(Inline):  # The console of Positron: output that can be drawn over, and an input box
# _console.render
class Renderer:  # Shows what happens in a run and asks the person
# _jupyter
class NotebookUI(PlainUI):  # Shows one run in a cell
class Stopped(KeyboardInterrupt):  # The person ended the run
def ui(session: Session) -> NotebookUI | None  # The front end for a call that runs in a cell of an ipykernel notebook, else None
def shown(session: Session) -> bool  # Whether the cell that runs now already showed the session's answer while it arrived
def chat(session: Session) -> Session | None  # `peter()` in a cell: one question after the other in the input box, until an empty one or /exit
def go_on_with(session: Session) -> None  # The next `%peter` goes on with this session: the person resumed it, or its last turn comes from a recording
def load_ipython_extension(ipython: Any) -> None  # Register `%peter` and `%%peter`
```

- A front end has `can_ask`, `emit(event)`, `approve(request)` and `ask(questions)`, and may have `secret(question)`. Events
  of a team's members have `data["member"]`.

### C11 `_team`, `_skills`, `_plugins`

```python
# _team
def agent(name: str | None = None, **definition: Any) -> Agent  # Define an agent for `peter(..., agents=...)`, or fetch a defined one by its name
def agents() -> Listing  # List the agents that `peter(..., agents="name")` can start
class Team(Session):  # Sub-agents that worked at the same time
    members: dict[str, Session]; chances: dict[str, _Chance]
    def __contains__(self, item: object) -> bool  # Whether it is the name of a member, or a member
    def apart(self, name: str, fn: Callable[[], Any]) -> Any  # Call `fn` with the random numbers of a member
    def steer(self, text: str, *, follow_up: bool = False) -> None  # Send a message to every member that works
    text: str
    value: Any
    objects: dict[str, Any]
def run_team(prompt: str, data: Mapping[str, Any], *, agents: Any, parallel: int | None, options: Mapping[str, Any]) -> Session  # Do `peter(prompt, ..., agents=..., parallel=...)`
def parallel(items: Mapping[str, str | Session] | Iterable[str | Session], *, max_active: int | None = None, on_error: str = 'return', **options: Any) -> Team  # Run different tasks at the same time, each by a sub-agent of its own
# _skills
def places(kind: str) -> Iterator[Place]  # Where "skills", "agents" or "prompts" are found
def skills() -> Listing  # List the skills: folders with a SKILL.md, which tell the model how to do one kind of work
def resolve(ref: str) -> Path | None  # The file that `skill:<name>/<path>` stands for, or None
def names(given: Any) -> list[str]  # What `skills=` holds, as a list
def templates() -> dict[str, Template]  # The prompt templates by name: Markdown files in `.pyptr/prompts`, `~/.pyptr/prompts` and plugins
# _plugins
def known() -> list[_Plugin]  # The plugins that can be found, without running any of their code
def files(path: Path) -> list[Path]  # The files of a plugin that pyptr runs or reads as configuration
def prepare(session: Session) -> list[str]  # Load the plugins and check the skills of a session, before its tools are collected
def load(wanted: Iterable[str] = ()) -> None  # Load what is not loaded yet, for the whole process: plugins that are found, those of the setting, and `wanted`
def plugins() -> Listing  # List the plugins: installed packages, and folders in `.pyptr/plugins` and `~/.pyptr/plugins`
```

- A member runs on its own thread; its tool calls run on the team's. `peter(prompt, xs, parallel=n)` gives each element to
  a member as `item`. `steer()` on a team reaches the members that work.
- `prepare(session)` loads plugins and checks `skills=` and `plugins=` before a run and before `preview()`.

### C12 `_harness`, `_coach`

```python
# _harness
class Harness:  # `peter` with fixed arguments, your rules and coaching
    id: str
    args: dict[str, Any]
    rules: dict[str, Any] | None
    history: list[dict[str, Any]]
    def __call__(self, /, prompt: Any = None, *data: Any, **options: Any) -> Any  # Do what `peter()` does, with the fixed arguments added
    def stream(self, /, prompt: Any, *data: Any, **options: Any) -> Iterator[Event]  # Like `peter.stream()`: the events while the run goes on
    def aio(self, /, prompt: Any, *data: Any, **options: Any) -> Coroutine[Any, Any, Any]  # Like `peter.aio()`: for `await`
    def save(self, path: str | os.PathLike[str]) -> Path  # Write the harness to one YAML file that people can read
# Build a harness: `peter` with fixed arguments, your own hard rules and coaching:
def tailor(x: Any = peter, *, rules: Mapping[str, Any] | None = None, note: str | None = None, skills: Any = None,
        review: str | Mapping[str, Any] | None = None, coaching: Mapping[str, Any] | None = None, dir: str | os.PathLike[str] | None = None,
        **fixed: Any) -> Harness
# _coach
# Run a task, have a model improve the coaching of the harness, and keep the change only when it scores better:
def coach(*objects_and_prompt: Any, harness: Any = peter, check: Callable[[Trial], Any] | str | None = None, coach: Any = None, k: int = 1,
        strategy: str = 'parallel', focus: str | Sequence[str] = ('procedure', 'domain'), rounds: int = 1, budget: Mapping[str, float] | None = None,
        keep: str | Sequence[str] | None = None, **named_data: Any) -> Harness
```

- A harness is `peter` with fixed arguments, rules and coaching. Its `id` changes with its content and is part of the key
  of a recording. Coaching runs are child processes with `child_env()` and `child_keys()` of their provider; they get the
  known secret values on standard input (`_redact.for_child()`, `from_parent()`) and redact as this process does.

### C13 `_app`

```python
# _app
# Serve an app on the live objects of this session, check it, and return its address:
def app(id: str, app: Any = None, *, title: str | None = None, port: int | None = None, open: bool | None = None, stop: bool = False,
        launch: bool = True) -> Artifact
def artifacts(id: str | None = None, *, open: bool = False, stop: bool = False, version: int | None = None) -> Any  # List the apps made with `peter.app()`, or open, stop or go back to a version of one
```

- `peter.app` serves an ASGI app on the live objects from a thread of this process and passes the gate by itself. Shiny
  has one reactive state for a process, so one Shiny app runs at a time.
- A version keeps its `app.py` or `page.html` and not the objects: it runs on the objects that the session has when it
  is opened. When its start or the checks of its page meet a name that is not defined, the report has the hint "Load the
  objects, for example by replaying the notebook, then open it again." A name that is missing only inside a Shiny output
  is met by the check in a browser. Only versions that pyptr made on this computer and that are unchanged are opened:
  `~/.pyptr/artifacts.json` holds the digests of (id, version number, text of the file).

## 4. Public API

`pyptr.__all__`, with the owner. Session methods are in section 3. Public are those that the reference
pages list; the others are interfaces between units and can change.

| Name | Owner | Name | Owner |
|---|---|---|---|
| `peter`, `Session`, `last`, `sessions`, `resume`, `wait`, `usage` | B1 | `setup`, `login`, `logout`, `load_env` | C5 |
| `config`, `trust`, `registry` | A1 | `providers`, `models`, `fake` | A4 |
| `tool`, `hook`, `command`, `provider`, `router`, `prompt_block`, `policy`, `describer` | A1, A2 | `permissions`, `risk`, `preimage` | A3 |
| `describe` | A2 | `redact`, `scrub` | A1 |
| `prompt` | B2 | `jobs` | A5, B1 |
| `prob`, `Decision`, `Decisions`, `NoAnswer`, `cache` | C4 | `record`, `replay`, `export`, `recordings`, `turns`, `improve` | C6 |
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
7. Never read, print, log or store a secret value outside `_redact` and `_auth`. Child processes get `child_env()`; one
   that calls a model or records a session also gets `for_child()`.
8. Unknown numbers stay `None` and print as `unknown`, never 0.
9. Tests: pytest, offline, deterministic, under 20 s for your files, in `tests/test_<module>.py`. Use the fake
   provider. `tests/conftest.py` gives every test a temporary `PYPTR_HOME` and working directory, removes
   provider keys from the environment and blocks sockets other than loopback. Port the behaviours your brief lists.
10. Edit only your own files. Do not edit `pyproject.toml`, `_types.py`, `_errors.py`, `__init__.py` or another
    unit's module: put what you need from them in your report. Do not commit, push or install packages.
11. Your report says: files written, code lines, tests passing, what you could not do, what you need from other
    units, and the lines for `dev/PARITY.md`.
