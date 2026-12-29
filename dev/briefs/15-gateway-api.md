# Port brief 15: the `peter()` gateway and the public API

Sources (read-only, gptr 1.5.0): `R/gptr-gateway.R` (GW), `R/gptr-capture.R` (CAP), `R/gptr-sdk.R` (SDK),
`R/session-object.R` (SO), `NAMESPACE`, `man/`, `dev/spec/02-north-star-examples.md`, `dev/progress/{setup,stateful,shrink}-plan.md`.
Read with `dev/DESIGN.md` (D-numbers). Marks: **keep**, **simplify**, **drop**. "Owner" = subsystem described by another brief.

## 1. What the user sees

### 1.1 The one call
gptr: `peter(..., model, mode, skills, plugins, extensions, tools, agents, parallel, choices, levels, threshold = 0.5,
min_confidence, uncertain, prompt, envir = parent.frame(), background = FALSE, budget, until, replay, .opts = list(),
.run = TRUE, .stdin = FALSE)` (GW:130-200).

| What goes in | Exact semantics | Mark / Python |
|---|---|---|
| leading session | only the first unnamed argument, if it is a session, is the continuation target; a *named* session is context (CAP select_prompt) | keep |
| prompt | `prompt=` wins; else first unnamed string literal; else first unnamed length-1 string value. Two literals: second is context + warning "peter() got two unnamed strings: the first is the prompt, the second is context. Name the prompt (prompt = \"...\") to make this explicit." | simplify: first positional `str`; second str is context + same warning |
| context objects | all other arguments. Label = argument name, else variable name, else the expression (max 60 chars, 57 + "..."), else `..i`. The model sees a budgeted description, the object stays in memory | keep |
| empty argument `peter("x", , y)` | refused | drop (SyntaxError in Python) |
| `model` | name/alias (`sonnet`), `provider/id[:thinking]`, `router:<name>`, a provider or router object, None = configured default. A provider named alone = its first/default model. A call made by agent code uses the running session's model | keep (strings only) |
| `mode` | exactly `plan`, `manual`, `edits`, `auto`, `yolo`; default setting else `auto`. An explicit mode changes a continued session; an inherited one only tightens (nested calls never looser) | keep |
| `skills`, `plugins` | names to preload/enable for this session. `_`, `.`, `-` and case are equivalent in names (`name_norm`), exact name wins, ambiguity is an error. `plugins="-builtin:mcp"` / `"+..."` are process-wide registry filters, announced once | keep |
| `extensions` | names, factories, file paths | simplify: names, callables, paths |
| `tools` | names, `"+name"`/`"-name"`, one preset (`minimal`, `standard`, `readonly`, `extended`), tool objects. A bare name adds. Unknown name: error naming the closest preset/tool (edit distance <= 2). Two presets: error. On a running conversation `"-x"` only informs "Tools cannot be removed from a running conversation (-x); start a new session to drop them." | keep |
| `agents` | dict/list of named sub-agent definitions: a team (order of routes below). Names unique identifiers, not session members | keep (owner: team) |
| `parallel=n` | fan one list-like context object (list, 1-D array/Series, DataFrame rows) over n concurrent children; each gets `.x` = `{key: element}`; keys = element names when unique else positions. Exactly one list-like item; `context="none"` refused | keep; name the bound variable `x_item` or `_x` (`.x` is not a Python name) |
| `choices`, `levels`, `threshold`, `min_confidence`, `uncertain` | System 1 only. `choices` >= 2 unique non-empty labels (mapping form: keys labels, values descriptions); `levels` >= 2 strings; `threshold` strictly in (0,1); `min_confidence` in [0,1]; `uncertain` = None/True/False/"stop"/callable(state, answer). A chat model **refuses** them ("`choices` shapes a System 1 decision; model X is conversational, so peter() would start a conversation and ignore it. Use a decision model (...) or drop the argument.") unless `threshold` is 0.5 | keep (owner: system1; D10, D11). Also `returns=` |
| `parallel`/`agents` with a decision model | refused | keep |
| `envir` | where code evaluates and objects persist | keep as `ns=` (D3) |
| `background=True` | return the running session at once (experimental) | keep (D16), threads |
| `budget` | dict of `tokens`, `cost`, `turns` (model requests, retries and children included; not `session.turns`), `runs` (loop rounds, >= 1, default 5). Unknown keys error. Unpriced models make cost unknown: say once the cost limit is not enforced | keep; **default none** (D15, stateful-plan; code still has tokens 2e6 / cost 5) |
| `until` | expression making a call in a document an improvement loop (rounds edit the code above the call, re-run, evaluate; with `a >= b` the left side is the score; keep only improvements; stop at True, `runs`, 2 rounds without gain, or unchanged file). Needs mode auto/yolo | keep: `str` (score = left side via `ast`) or zero-argument callable (boolean only). Owner: loops/docs |
| `replay` | `auto`, `replay`, `live`, `record` | keep (D13; `live=True` = `replay="live"`; prefer one name, `replay=`) |
| `.opts` | `thinking` (this and later turns), `max_turns`, `context` (`summary`/`names`/`none`), `record`, `interpolate`, `timeout`, `output="factor"`, `system`, `preset`, `returns` (JSON Schema), `max_active`, `backend`, `frontend`, `images`, `seed`, `system1_images`, plus `<plugin>={field: v}`. `providers`, `egress`, `safety` refused per call | simplify: flatten the useful ones to keywords (`thinking`, `max_turns`, `context`, `preset`, `system`, `images`, `timeout`, `backend`); `opts={}` only for plugin namespaces; drop `record`, `interpolate`, `output`, `seed`, `frontend`, `system1_images` (use `images=`) |
| `.run=False` | build the session with the prompt queued; started by `gptr_step`/`gptr_wait`; egress and replay checked now, key and provider at start | keep as `run=False` |
| `.stdin=True` | console reads piped stdin | keep as `stdin=True` |
| `/goal X`, `/loop X` prompt | only when the prompt was written literally in the call (`^/(goal\|loop)(\s\|$)`, loop_rule in doc-loop.R); computed text is sent as is. `/goal`: after each round a tool-less judge request says met / not met / impossible; `/loop`: repeat until a round calls no tool (document: file unchanged). <= `budget.runs` (5). Refused: empty text, leading duration (`/loop 5m`), with `until` | keep; literal = the call-site AST node is `ast.Constant` (or typed at the console) |
| `{name}` interpolation in literal prompts | names bound to scalars/short vectors (1-50 values, joined ", ", cut at 1000 chars), `{{` `}}` literal; regex `\{\{\|\}\}\|\{[.A-Za-z][.A-Za-z0-9_]*\}` (CAP interpolate_prompt); echoed "Interpolated prompt: ..." | **drop**: f-strings are Python's own; braces in prompts stay untouched |
| bare identifiers (`model = sonnet`, `mode = plan`, `skills = c(a, b)`, `-ask`, `!!x`, `I(x)`, alias-shadow notice "`x` was read as ... write !!x") | R non-standard evaluation | **drop**: strings. Nearly all of CAP (mask, `ident_*`, copy-safety rules R2-R4) disappears |

### 1.2 Errors and warnings about the arguments
* `peter()` with no prompt and nobody to answer: `noninteractive`, "peter() without a prompt starts the interactive console and needs a human." / "In scripts pass a prompt, peter(\"...\"); to drive the console from piped input use peter(.stdin = TRUE)." **keep**.
* Named context whose name abbreviates an argument (len >= 2) and whose value fits it (`mo="plan"`): warn "`mo =` is attached as a context object, not read as `model =` or `mode =`. Name the argument in full, or rename the object if it is context." Same for `backend`, `objects`, `export` with str values ("it is an agent() option"). **keep** (simplify: `difflib.get_close_matches` against parameter and agent-option names, only for str/list/dict values).
* A conversation refuses System 1 args; an unknown model name is reported as unknown (with suggestions) before anything else (D-322).

### 1.3 What comes back
* Agent work: the session. In gptr it is returned invisibly when the answer was already streamed.
* System 1: typed values (owner: system1), never a session.
* Terminal statuses raise, with the session attached as `.session` (GW gateway_signal):

| status | exception (gptr class) | message |
|---|---|---|
| `error` | `ProviderError` (`gptr_error_provider`: provider, model, status, request_id, error_type) | "The model call failed: <msg>" / "The session is attached as $session and is gptr_last()." |
| `blocked` | `PermissionDenied` (`gptr_error_permission`; `NoninteractiveError` when `ask` has nobody) | "The run stopped because an action needs approval and nobody can answer: <reason>" / "Allow it with mode = auto, a rule such as ..., or run interactively." |
| `budget` | `BudgetError(kind, budget, used)` (`gptr_error_budget_<kind>`) | "The run stopped at its <kind> budget." |
| `max_turns` | `MaxTurnsError` | "The run stopped after its maximum number of turns (N)." |

Other statuses: `idle`, `running`, `waiting` (background needs approval), `aborted`, `interrupted`. Default max turns 50 per programmatic run, 200 per console prompt.

* A call refused before its run (unknown model, missing key, disabled provider, no egress consent, replay mode, unknown skill/plugin/tool, image to a text model, declined secret) records **nothing**: no turn, no model/mode switch, previous `last()` kept, no `.session` (D-251).
* Team/fan-out: takes the first non-idle child's status and error; `reason` = "k of n sub-agents did not finish: a (error), ..."; raises only when **no** member ended idle.
* Ctrl-C: aborts the run, partial turn recorded as aborted; session still reachable by `last()`.

### 1.4 The session object (SO:6-10, 305-475)
Read-only; assignment error: "sessions are read-only: `x` cannot be assigned; change a session only through peter() and the gptr_*() verbs".

| member | content |
|---|---|
| `text` | last final answer. Team without its own answer: children joined as `### <name> (<model>)` headings, "(ended with status <s>)" first when not idle. Fan-out: mapping name -> text |
| `value` | newest object designated with `peter.ret()` in any turn (a turn designating none keeps it); team/fan-out: dict of child values until it has its own |
| `values` | table by turn: turn, mode (`name`/`copy`/`box`), name, class, bytes |
| `usage`, `cost` | per-request rows; `cost` is None/NaN when any request's cost is unknown |
| `history` | = `summary(s)`: turn, role, preview (60 chars), tools, tokens; shows last 8 ("# Last 8 of N recorded messages (k omitted)") |
| `messages`, `turns`, `model`, `mode`, `status`, `reason`, `id` (`s` + 10 chars), `kind` (chat, team, fanout, child, replayed), `file` | |
| `envir` | kept namespace; None for a call inside a function (R) -> Python `ns`/`objects` (D3) |
| `children`, `ext`, `plan`, `last_rewind`, `editor_text`, child names | `s.name`, `s[i]`, `s["name"]` |

**Printing** (SO:478-527): display text (terminal control characters escaped), then one grey footer
`idle · anthropic/claude-sonnet-5-5 · 2 turns · 1.2k tokens · $0.0042 · s1a2b3c4d5` ("." instead of "·" without UTF-8).
Unknown: `unknown tokens`, `unknown cost`, `$0.0123 + 1 request of unknown cost`, never 0. A replayed session reads `replayed`.
Counts: `<1000` plain, else `1.2k`, `3.4M` (utils-tokens.R:137-155). `as.character(s)` = text. Jupyter: same text as Markdown.
Verbosity 0 silent, 1 progress on stderr, 2 streamed, 3 debug; default 0 in notebooks-being-rendered/tests, 2 with a person, else 1. **keep**.

### 1.5 Pipe, steer, continue
* `s |> peter("x")` adds a turn to the **same** session (reference semantics); `model=` switches provider mid-conversation; forking only with `gptr_fork`.
* If the session is running or waiting, the text is queued as a **steer** (returns at once). Steer: delivered at the next step boundary as "The user sent this message while you were working: <text>"; follow-up: after the run ends. Blank text refused.
* A continuation evaluates in: explicit `envir` > the session's kept workspace > the caller. A context symbol that is not the same object there is an error: "`x` is not visible from the environment this session evaluates in." A session born in a function says once that later turns cannot see earlier objects.
* `peter(session)` with no prompt opens the console on it.

### 1.6 Session verbs and process functions
| gptr | semantics that matter | Python (keep unless said) |
|---|---|---|
| `gptr_step(s, turns=1)` | start queued input; pump until `turns` model turns end or settled; `Inf` all; nothing queued = no-op; terminal status raises | `s.step(turns=1)` |
| `gptr_wait(x, timeout=Inf)` | session or list; all sessions checked before any starts; timeout keeps them running, raises nothing; a `waiting` one is continued and asks; single session raises its status | `s.wait(timeout)`, `pyptr.wait([..])`, `await s` |
| `gptr_steer(s, text, as="steer"\|"follow_up")` | enqueue, secrets redacted | `s.steer(text, follow_up=False)` |
| `gptr_cancel(x)` | abort run(s), status `aborted`, queue -> dropped; idle untouched | `s.cancel()` |
| `gptr_on(s, event, handler, matcher=None)` | session hook `handler(event, ctx)`; returns remover; forks do not copy | `off = s.on(event, fn, matcher=None)` |
| `gptr_return(x)` | from agent code, sets `value`; objects < 2 MiB copied, larger kept by name; 64 MiB of copies per session; outside a run returns x with one notice | `peter.ret(x)` (keep by reference, no copies: simplify) |
| `gptr_fork(s, at=None, envir="overlay"\|"shared")` | new idle session, history cut at last closed turn, turn k, 0, or entry id; reads source objects, writes stay local (in-place mutation is shared) | `s.fork(at=None, share=False)` |
| `gptr_last()` | most recent top-level session of the process, held strongly | `pyptr.last()` |
| `gptr_sessions(project=True)` | id, file, created, updated, turns, model, status, title(60), live | `pyptr.sessions()` |
| `gptr_resume(x=None, envir, block, child)` | None = newest stored; id, path or detached object; returns live object if present; status `idle` or `interrupted`; objects not restored (tell the model and user; stateful-plan) | `pyptr.resume(x=None, ns=None)`; drop `block`, `child` |
| `gptr_rewind` / `gptr_checkpoints` | undo turns (owner: undo, D9) | `s.rewind(turn=-1, to=None, restore="all", force=False, preview=False)`, `s.checkpoints(all=False)` |
| `gptr_parallel(a=peter(...), b=..., max_active=8, on_error="return"\|"stop")` | each inner call is built, not run; all run together; returns a team session; member names must not equal accessors (`plan`!) | `pyptr.parallel({"a": peter(..., run=False), ...})` or list (D16); explicit `run=False`, no hidden deferral |
| `gptr_jobs(kill=False)` | table id, kind (session, bg, artifact, mcp_serve, worker, cli), name, pid, status, started | `pyptr.jobs()` / `peter.jobs` |

Agent code calling `steer`/`cancel` (another session)/`on`/`fork`/`resume`/`rewind`/`config` needs a person's approval (except yolo). **keep**.

### 1.7 Behaviour around calls
* **Nested calls** (agent code calls `peter("..")`): a `child` session with the running model, mode tightened only, depth <= 1 (setting, max 2; 20 calls per evaluation). Without `envir` it reads the caller's objects and writes to its own layer (`res.envir`). **keep**.
* **Plan hand-off**: a `plan` run's proposed plan goes once to the next top-level call from the same environment within 1 h, another mode (discarded by an intervening call, loop or run); interactively asks "Execute the plan?" `[a]uto / [e]dits / [m]anual / [k]eep planning`, then says "send Go ahead. to run the plan". shrink-plan (proposal, unapproved) recommends removing the implicit hand-off. **Recommend: keep the menu, drop the hand-off** (to run a plan: `s("Go ahead.", mode="auto")`); record in PARITY.
* **Secrets in the prompt**: redacted with a notice; setting `prompt_secrets="ask"` asks first; "no" sends nothing. **keep**.
* **Consent** (first use of a provider) and project **trust** question once per process. Owner: setup/gate. setup-plan: with no ready model the first `peter()` opens `setup()`.
* `print(peter)`: `<peter gateway> peter("prompt", objects..., model =, mode =) runs an agent in this session` / `members: peter$<tab> (...)`. `peter.x = ...` is refused ("`peter` is read-only. Add members by registering a tool: ..."). **keep** (`__repr__`, `__setattr__`, `__dir__` lists members).
* Console `/` commands (owner: console): undo redo rewind checkpoints help exit quit q model mode plan tools calls env compact cost context status clear resume fork doc skills skill mcp permissions retry goal loop rows, plus `/setup`.

### 1.8 Newest maintainer decisions (2026-12-28) that change behaviour
`gptr_setup()` is the one setup function (setup-plan; D21); a saved System 1 model is used by `peter(q, x, choices=...)` without `model=`; errors name the fix ("No key for OpenAI. Run gptr_setup(\"openai\")."). Sessions recorded by default, compaction at 60% / 200,000 (`compact_at`, `peter$compact()`), no default budget (stateful-plan).

## 2. Mechanism

Sequence (GW:130-330, 1100-1240):
1. Capture: for each argument keep `(name, value, call-site expression)`; select target, prompt, context; validate value arguments; resolve identifiers; build a *call record* `{id, prompt, template, literal, session, context[], ns, ids{model,mode,skills,plugins,extensions,tools,agents}, args, doc, loop}`. It is released on every exit (never keep the caller's frame); held only while a `run=False` or background run is alive.
2. Inside a run, `mode = tighter(call.mode, run.mode)`.
3. Routes, lowest order first; the first whose `match` is true handles it (a route may pass; a failing `match` is skipped with a diagnostic): loop(5: `until` or literal `/goal` `/loop`) -> classifier(10: decision model) -> team(15: agents) -> fanout(16: parallel) -> nested(20: inside a run, no session, prompt) -> console(30: no prompt, person or stdin) -> document(50: the call sits in a history document: replay or record) -> continue(60: session + prompt) -> new(70: prompt). Model type (`classifier`/`chat`/`router`) is resolved without network.
4. Default runner: check namespace visibility -> (new top-level) trust question -> register call-level specs for the session -> **all checks** (tools names, preset, egress consent, replay guard, provider enabled, key, images, skills, prompt secrets); on failure or interrupt undo every registration/filter and restore `last` -> apply model/thinking/mode/tool changes to a continued session -> `input` hook (`{"action": "handled"}` stops; `"transform"` replaces text) -> context blocks + prompt + images as one user message -> `run=False`: queue and remember run options; `background`: start and register; else run in the foreground, then raise for terminal status.
5. Routers (IC-69): model `router:<name>` is asked before every request `route(request{prompt,messages,state,previous,reason,session})` -> ref or `{model, thinking, state}`; 2 s timeout; on error fall back to the default model.

Data structure of a session: id, kind, parent_id, status, reason, model, thinking, mode, preset, entries (append-only tree with `parent_id`, `leaf`), turns, last_text, values[], queue{steer, follow_up}, usage, children{name: session}, plan (SO session_new). Queued/pending options are dropped when a run settles.

Settings layers (`gptr_config`): defaults < user `settings.json` < project `.gptr/settings.json` (untrusted: may only tighten) < user-level project file < options < this process. `.scope` `session`/`project`/`user`; `None` = project if `.gptr/` exists else session; returns previous values; `None` value removes. Core keys: model, small_model, system1, mode, preset, tools, permissions, context, record, replay, transcript, plugins, filters, skills, mcp, subagents, output_tokens, plot, budget, cache, compactor, compact_at, checkpoint, undo, doc, cache_commit, ui, frontend, type_ahead, compact_calls, store, evaluator, providers (gptr-config.R:40-100). `egress` only at user scope; `yolo` and Ollama `local_only=False` only user/session.

## 3. Lessons (rules)
1. A refused or interrupted call leaves no trace: check everything before recording, undo registrations (D-251).
2. A named argument that looks like a misspelt parameter warns but stays context (D-251, D-322).
3. Report an unknown model as unknown, not as "conversational" (D-322).
4. One function prepares a pending run; starting it re-checks consent/replay under the safety settings of the *start*; `wait` on several checks all before starting any (D-123).
5. `.run=False` needs no key; key and provider checked at start (D-251).
6. Never let a session or call record pin the caller's frame or large objects (IC-41, R2/R4).
7. Unknown usage/cost is unknown, never 0, in every sum and footer (D-021, IC-74).
8. A steer replayed from a recording is consumed only when the call returned before its run ended; an equal later text is the script's own (D-255).
9. Call-level `thinking` without `model=` must switch the session's level (D-251).
10. Model ids may contain `:`; try the whole id before splitting off a thinking suffix (IC-74, D-114).
11. Secrets are redacted before hooks see the prompt and before queueing.
12. `choices` must be unique by label (D-102); an option taking one string must not accept a list.
13. Notices that repeat (yolo, filters, shadowing) print once per process.
14. A decision-only model is never handed to a conversational route (D-113/114).

## 4. Python version

```python
class Peter:                                   # the single object `peter`
    def __call__(self, *args, prompt=None, model=None, mode=None, skills=None, plugins=None,
                 extensions=None, tools=None, agents=None, parallel=None, choices=None, levels=None,
                 threshold=0.5, min_confidence=None, uncertain=None, returns=None, ns=None,
                 background=False, budget=None, until=None, replay=None, run=True, stdin=False,
                 thinking=None, max_turns=None, context=None, preset=None, system=None,
                 images=None, timeout=None, opts=None, **named): ...   # Session | Decision/Choice/Score
    def stream(self, *args, **kw) -> Iterator[Event]: ...            # D4
    async def aio(self, *args, **kw): ...
    def ret(self, x): ...                                            # plus sh, read, grep, ... (D5)

class Session:
    def __call__(self, prompt, *context, **kw) -> "Session"          # = peter(self, prompt, ...)
    def __or__(self, prompt: str) -> "Session"                       # self(prompt)
    def __bool__(self): raise TypeError(...)                         # see 4.3
    def __str__(self): return self.text or ""
    fork/step/wait/steer/cancel/on/rewind/checkpoints; __await__
    text, value, values, usage, cost, history, messages, model, mode, status, reason, id, kind,
    file, turns, ns, objects, children, ext, plan, last_rewind, editor_text   # read-only properties
```

### 4.1 Capture
* **Namespace (D3):** walk `sys._getframe()` outward past frames from pyptr, the standard library and installed packages. Without this, `df.pipe(peter, "q")` would take pandas' module globals. `ns=` overrides. IPython: a cell frame's globals are `user_ns`. Module/REPL: use `f_globals` itself. Function frame: `dict(f_globals) | f_locals`; after the run write back rebound/new global names to `f_globals`, rebound locals via `f_locals` (3.13+), and keep all new names in `session.objects`; the session must not keep the merged dict (it pins locals).
* **Labels:** (1) AST of the call source (`frame.f_code.co_positions()` at `f_lasti` + `linecache`): `Name` -> the name, else `ast.unparse` cut to 60; (2) else names in the namespace bound to the identical object (`is`), if exactly one; (3) else `arg1`. Keyword context uses its keyword. Context objects not reachable by name are bound in the run namespace under their label (unless the label is taken by another object: then suffix).
* **Literal prompt** (for `/goal`, `/loop`, document location): the AST node is `ast.Constant`.
* **pandas `pipe` passes a shallow copy** (`common.pipe(self.copy(deep=False), ...)`, pandas 3.1 `core/generic.py`), so identity lookup fails and the agent would get a copy. When the call-site AST is `X.pipe(peter, ...)` with `X` a name, use the namespace object `X` itself, labelled `X`.
* Positional order stays free, so `df.pipe(peter, "q")` is the data-first pipe. `df | session` cannot work (pandas claims `|`): document `.pipe`.
* A context object named like a parameter (`model`, `mode`, `tools`) is passed positionally; `model=<not str/Provider>` raises TypeError saying so.

### 4.2 Disappears
`.DollarNames`, `$<-`/`[[<-`, classed closure, `substitute`/promises, `...elt`, identifier masks, `!!`/`I()`, magrittr mask unwrapping, `dot_sites` for forwarded dots, address-based copy checks, `later` pumping (threads), condition classes (exceptions), S3 `Ops`/`format`/`str` methods (dunders), R options (settings).
Routes need no public registry kind: an ordered tuple of `(match, run)` in `gateway.py`; a plugin can wrap via hooks. Estimated size: gateway.py ~350, capture ~120, session accessors/printing ~180.

### 4.3 Python-only traps
* `Session.__bool__` raises: `while peter("Is it ok?", x):` without a decision model would otherwise loop forever (R errors on `if (session)`).
* REPL/notebook would print the answer twice (streamed, then echoed repr): if the text was streamed to this output, `__repr__`/`_repr_markdown_` show only the footer once; a later `s` shows text + footer. Never print from library code in non-verbose mode.
* A kernel already runs an event loop: the sync call must work there; `await` in agent code needs its own handling (D6).
* Background runs execute agent code in another thread on the shared namespace: no prompts from that thread (status `waiting` until `wait()`), Ctrl-C reaches only the main thread, the audit hook must know the thread's run.
* Submodule names must not equal public attributes: importing `pyptr.replay` overwrites the function `pyptr.replay` with the module. Name modules differently (`_replay.py`, `_setup.py`, `mcp/` vs `pyptr.mcp()`, ...).
* Exceptions: `PyptrError` base; `InvalidArgument(ValueError)`, `ProviderError`, `PermissionDenied(PermissionError)`, `NoninteractiveError`, `BudgetError`, `MaxTurnsError`, `NoKeyError`, `UnknownModel`, `NotAvailable`, `UnknownMember(AttributeError)`, `ReadOnly(AttributeError)`, `SessionBusy`. Warnings: `PyptrWarning`. Notices via `logging`-free console line, silenced by `quiet`.

## 5. North-star examples in Python

```python
# 1 live session
from pyptr import peter
import pyptr, scanpy as sc
adata = sc.read_h5ad("pbmc_3M.h5ad")     # once
peter()                                  # chat; `!adata.shape` runs Python; /mode auto; /exit

# 2 programmable call
res = peter("Fit a mixed model of weight on diet with a random intercept per mouse, "
            "and report the diet effect.", mice)
res; res.value; res.usage
mice.pipe(peter, "Which columns have missing values, and how should I impute them?")

# 3 one session, steered
s = (peter("Load data/counts.csv and normalise the counts")
     | "Run a PCA; how many components explain 80% of variance?")
s("Plot PC1 against PC2 coloured by batch", model="opus")
qc = peter("Run QC on adata and flag low-quality cells", adata)
qc("Use 15% mitochondrial reads as the cut-off instead of 20%"); qc.value
qc.fork()("Try a 10% cut-off as well")

# 4 System 1 in control flow
if peter("Is this abstract about a randomised controlled trial?", abstract, model="jev"):
    included.append(pid)
is_rct = peter("Is this abstract about a randomised controlled trial?", abstracts, model="jev")
is_rct.prob                              # keeps the Series index
tissue = peter("Which tissue does this sample description refer to?", samples.description,
               model="jev", choices=["liver", "lung", "brain", "other"])
while not peter("Is the residual plot acceptable?", diagnostics(fit), model="jev"):
    fit = refine(fit)

# 5 System 1 routing System 2
for task in tasks:
    hard = peter("Is this task subtle enough to need the strongest model?", task, model="jev")
    peter("Do this task.", task, model="opus" if hard else "haiku", mode="auto")

# 6 sub-agents
reviews = peter("Review analysis.py for statistical errors.", agents={
    "stats": pyptr.agent(model="opus", skills="statistics"),
    "code": pyptr.agent(model="codex"),
    "biology": pyptr.agent(model="gemini", skills="single-cell")})
reviews.stats; reviews.code; reviews.biology
summaries = peter("Summarise this cohort", cohorts, parallel=4)

# 7 recording and replay
pyptr.record("analysis.ipynb")           # sessions are recorded anyway under .pyptr/sessions/
pyptr.replay("analysis.ipynb")           # no model call
peter("...", replay="live")

# 8 artifacts
peter("Build me an explorer for the marker table with a gene search box and a volcano plot", markers)

# 9 setup
pyptr.setup()                            # or pyptr.setup("openai")
pyptr.init(); pyptr.config(model="sonnet", mode="manual")
pyptr.env("~/keys/jev-key.env"); pyptr.providers(); pyptr.models("claude")
peter("Refactor utils.py", model="claude-code"); peter("Refactor utils.py", model="codex")

# 10 skills, plugins, MCP
peter("Annotate these clusters", adata, skills=["single-cell", "plotting"])
peter("Find trials for this indication", indication, plugins="clinical-trials")
pyptr.mcp.servers()                      # also reads Claude Code and Codex configs

# 11 a whole workflow
prep = (peter("Normalise adata, find variable genes and run PCA", adata)
        | "Regress out percent_mito while scaling" | "Keep 30 PCs; say if the elbow suggests fewer")
sc.pp.neighbors(adata, n_pcs=30); sc.tl.leiden(adata, resolution=0.8)
for cl in adata.obs.leiden.cat.categories:
    top = ", ".join(marker_names(adata, cl)[:10])
    cell = peter("Which immune cell type do these marker genes indicate?", top, model="jev",
                 choices=["T cell", "B cell", "NK cell", "monocyte", "dendritic cell", "platelet", "unclear"])
    if cell == "unclear":
        peter(f"Cluster {cl} has ambiguous markers ({top}). Investigate and propose a label.", adata) \
            | "Prefer canonical markers from the literature; explain your choice"

# 12 modes
plan = peter("Clean up the data directory", mode="plan")
plan("Go ahead with that plan", mode="auto")

# 13 one local Ollama server (no cloud key, no hosted fallback)
s = peter("Summarize the variables already in my session", model="ollama/qwen3:1.7b")
route = peter("Which kind of work is requested?", request, model="ollama/clef-flash",
              choices=["analysis", "plot", "other"])
if peter("Does this request require numerical analysis?", request, model="ollama/clef-flash"):
    s("Perform the analysis using the existing objects")
```

## 6. Parity table: every export (NAMESPACE)

`P` = `peter`, `m` = module `pyptr`. All keep unless marked. Owners implement behaviour.

| gptr | pyptr |
|---|---|
| peter | `from pyptr import peter` |
| gptr_step / gptr_wait / gptr_steer / gptr_cancel / gptr_on | `Session.step/wait/steer/cancel/on`; `m.wait(list)` |
| gptr_return | `P.ret(x)` |
| gptr_fork / gptr_last / gptr_sessions / gptr_resume | `Session.fork`; `m.last/sessions/resume` |
| gptr_rewind / gptr_checkpoints | `Session.rewind/checkpoints` |
| gptr_parallel | `m.parallel` |
| gptr_jobs | `m.jobs` (and `P.jobs`) |
| gptr_usage(x, by=session\|agent\|model\|route, detail) | `m.usage(x=None, by="session", detail=False)` |
| gptr_config | `m.config(**kw, scope=None)` (`scope=` avoids R's `.scope`) |
| gptr_init(path, instructions, gitignore) | `m.init(path=".")` |
| gptr_trust(path, trust) | `m.trust(path=".", trust=None)` |
| gptr_permissions(allow, ask, deny, remove, scope) | `m.permissions(...)` (D8 `py:`, `sh:`, `path:`) |
| gptr_risk(code, envir, root) | `m.risk(code, ns=None)` (simplify with D7) |
| gptr_env / gptr_login / gptr_logout | `m.env(path=".env")`, `m.login(provider)`, `m.logout` ; `m.setup` (new, setup-plan) |
| gptr_providers / gptr_models | `m.providers(check=False)`, `m.models(query, provider, refresh)` |
| gptr_redact / gptr_scrub | `m.redact(x)`, `m.scrub(paths, dry_run=True)` |
| gptr_cache(action, kind) | `m.cache(action="info", kind="all")` |
| gptr_egress (help page only) | docs page "what is sent" |
| gptr_doc / gptr_blocks / gptr_source / gptr_export | `m.record(file)`, `m.blocks(file)` (simplify: notebook cell metadata), `m.replay(file, ns, echo, model)`, `m.export(file, to)` (D13) |
| gptr_artifacts(id, open, stop, version) | `m.artifacts(...)`; `P.app` (D25) |
| gptr_mcp / gptr_mcp_add / gptr_mcp_remove / gptr_mcp_serve | `m.mcp.servers/add/remove`, `m.serve(...)`, CLI `pyptr mcp` (D19, D20) |
| gptr_skills / gptr_agents / gptr_plugins / gptr_reload | `m.skills()`, `m.agents()`, `m.plugins()`, `m.reload()` |
| gptr_agent | `m.agent(name=None, description, model, tools, skills, system, backend, preset, max_turns, mode, objects, export, returns, file)` |
| gptr_tailor(x, ..., rules, coaching, dir) / gptr_coach(..., harness, check, coach, k, strategy, focus, surface) | `m.tailor` / `m.coach` (D17) |
| gptr_prob(x, what=prob\|confidence\|probabilities) | `.prob`, `.confidence`, `.probabilities` (D10) |
| gptr_prompt(x, preset, tokens) | `m.prompt(x=None, preset=None)` |
| gptr_tool / gptr_hook / gptr_command / gptr_provider | `@m.tool`, `@m.hook`, `@m.command`, `@m.provider` (D22) |
| gptr_tool_result(text, images, details, is_error, value) | `m.ToolResult` dataclass |
| gptr_describe (generic + 15 methods) | `m.describer` (`singledispatch`): DataFrame, ndarray, sparse, list/dict, module/namespace, function, AnnData, Arrow table, dataset, DB connection, Session, model fit, matplotlib figure, default |
| gptr_preimage (default, data.table) | `singledispatch` pre-image (D9) |
| gptr_fake_provider(script, name, type) | `m.fake_provider(script, name="fake", type="chat")` |
| gptr_register / gptr_spec / gptr_registry | `m.register(obj)` (returns remover), `m.registry(kind, diagnostics)`; drop `spec()`: plain dataclasses |
| gptr_adapter | `m.adapter` (protocol class: build/parse or stream/classify) |
| gptr_router / gptr_policy | `@m.router(name, timeout=2)`, `@m.policy(name)` (decisions deny > ask_human > ask > modify > allow) |
| gptr_context_block / gptr_prompt_section | `@m.context_block(...)`, `m.prompt_section(...)` (or one `@m.hook` on prompt build: decide in CONTRACT) |
| gptr_backend | drop unless teams need a public backend API (threads + CLI are built in); PARITY line |
| gptr_api / gptr_check | simplify: `m.__version__`; `m.check(obj_or_plugin)` conformance test |

### S3 methods

| gptr | Python |
|---|---|
| `$ [[ $<- [[<-` for gateway, ns, session, harness, ctx, extension api, py | `__getattr__`, `__getitem__`, `__setattr__` raising |
| `.DollarNames`, `names` (gateway, ns, session) | `__dir__` |
| gptr_s1: Ops, Math, Summary, c, rep, rev, sort, unique, `[`, `[[`, as.logical/double/character/data.frame, format, print | value and sequence classes: `__bool__ __eq__ __float__`, sequence protocol, `__array__`, `.to_pandas()` (owner system1) |
| session: print, format, as.character, summary, str, knit_print; session_summary: print, as.data.frame | `__repr__`, `__str__`, `_repr_markdown_`, `history` table with `.to_pandas()` |
| print/format for api, artifact, bridge_text, check, cmd, config, ctx, diagnostics, env_report, files, gateway, harness, job, lines, listing, matches, mcp_config/handle/snippet, member, ns, patch, prompt_view, py, registry, risk, secret, spec, sql, text, tool_result | one `__repr__` per class; listings = one `Table(list[dict])` class with `__repr__`/`_repr_html_`/`to_pandas`; secrets repr as `<secret name>`, never the value |
| as_state (data.frame, default, session) | `singledispatch` in system1 |
| gptr_describe.*, gptr_preimage.* | above |

### Options (utils-options.R:12-40). No second system in pyptr: each is a `config()` key or dropped.

| gptr.* (default) | pyptr |
|---|---|
| quiet F, verbose, interactive, ui, history T | `quiet`, `verbose`, `interactive`, `ui`; drop history option |
| model, mode, preset, system1, small_model, replay, record ("ask"), project_root | same keys (`replay` also `PYPTR_REPLAY`, root `PYPTR_PROJECT_ROOT`) |
| interpolate T, env_export T, deprecations | drop |
| value_copy_max, values_max_bytes | drop (values held by reference) |
| max_turns 50, max_turns_console 200, max_nested_calls 20 | keep |
| max_active 8, subagents.max_active 8, .max_cli 4, .max_workers, .max_tasks 8, .max_depth 1, child_text_max 51200 | keep `max_active`, `subagents.{max_active,max_cli,max_tasks,max_depth}`; drop workers |
| connect_timeout 20, first_byte_timeout 120, idle_timeout 90, max_retry_delay 60, max_attempts 4, wire_log F | keep (owner providers) |
| supervise, stdin_timeout 60, cli_path, cli_turn_timeout 3600 | keep `cli_path`, `cli_turn_timeout`; drop others |
| r_timeout 3600, r_output_tokens 4000, r_max_images 3, helper_output_tokens 1500, read_max_tokens 12000, out_keep 20, spill_days 7 | `py_timeout`, `py_output_tokens`, `py_max_images`, one output cap, `read_max_tokens`; drop out_keep/spill_days if unused |
| plot_width 768, plot_height 512, plot_res 120 | `plot` |
| noninteractive_ask "stop", critical_guard T, secret_guard T, unsafe_no_permissions F, protect_size 1e8 | keep the first three; `yolo` covers unsafe; snapshot at run start so agent code cannot change them |
| plan_handoff T | drop with the hand-off |
| background_tools "idle" | drop (threads) |
| compact_at 200000, compact_cold_min, cache_ttl, cache_gap, check_prefix | `compact_at` default `(0.6, 200000)`; drop cold_min; `cache_ttl` |
| undo.capture_max 1e8, .memory 1e9, .disk 2e9, .turns 20, checkpoint "on", checkpoint_{disk_bytes,days,turns,track_file_max,track_total,capture_max,scan_budget,scan_timeout,rng,close_devices} | `undo.{memory,disk,turns}`, `checkpoint` (owner undo); drop scan knobs |
| redact_min_chars 8, redact_patterns T, stream_hold_max 4096, prompt_secrets "redact" | keep min_chars, prompt_secrets |
| s1_max_active 8, s1_rounds 3, s1_state_max 2000, s1_max_elements 10000 | keep (owner system1) |
| doc_output_lines 12, doc_source_frames T, skills_budget 1500, mcp_budget 1500, mcp_timeout 60, mcp_probe_timeout 5, mcp_debug F, artifact_max_bytes 5e8 | `doc.output_lines`, `skills.budget`, `mcp.budget`, `mcp_timeout`; drop rest |

## 7. Tests worth porting (fake provider, offline)

| # | Input | Expected |
|---|---|---|
| 1 | `peter("a", mice)`; `mice.pipe(peter, "a")` | label `mice` in both, the object is `mice` itself (not pandas' shallow copy); namespace is the caller's, not pandas' |
| 2 | `peter("a", x=df)`, `peter("a", df.head())` | labels `x`, `df.head()` |
| 3 | `peter(s, "b")`, `s("b")`, `s \| "b"` | same object, turns 2; model switch appends a model-change entry |
| 4 | `peter("first", "second")` | prompt "first", "second" context, warning |
| 5 | `peter(mo="plan", prompt="x")`; `export="fit"` | warns, stays context |
| 6 | `peter()` non-interactive | NoninteractiveError naming `stdin=True` |
| 7 | chat model with `choices=` / `threshold=0.6` | InvalidArgument; `threshold=0.5` accepted |
| 8 | unknown model + `choices` | UnknownModel with suggestions |
| 9 | `tools="raed"` | error names `read`; no turn recorded, `last()` unchanged |
| 10 | missing key on continuation with `model=` | NoKeyError; session model, mode, tools unchanged |
| 11 | interrupt before the turn starts | registrations undone |
| 12 | provider error | ProviderError with `.session is last()` |
| 13 | `budget={"turns": 1}`, `max_turns=1` with tool loop | BudgetError / MaxTurnsError; `session.turns == 1` |
| 14 | `run=False`; `step()`; `step()` | first runs one turn, second no-op; no key needed to build |
| 15 | `wait([a, b])` where b cannot run | raises, neither starts |
| 16 | `wait(timeout=0.1)` on hanging provider, then `cancel()` | returns, then status `aborted` |
| 17 | `steer(s, "x", follow_up=True)` while idle queued | delivered when the agent would stop; blank refused |
| 18 | tool code `s2 = peter("sub")` | child, same model, mode <= parent; parent namespace unchanged by child's new names |
| 19 | tool code piping into its own session | steer after the tool result |
| 20 | prompt containing a key | sent redacted + notice; `prompt_secrets="ask"` + no => nothing sent |
| 21 | `peter.ret(obj)` in a turn, next turn none | `value is obj` both times; outside a run returns x |
| 22 | unpriced model | footer "unknown cost", `cost` None |
| 23 | `bool(session)` | TypeError |
| 24 | `peter("/goal x")` vs `p = "/goal x"; peter(p)` | loop vs plain prompt |
| 25 | `parallel=4` over a 3-key dict / two lists | children named by key; error |
| 26 | `s.text = "x"`, `peter.foo = 1` | ReadOnly |
| 27 | call inside a function that rebinds a module global | the global changes; new names in `s.objects` |
| 28 | `import pyptr; pyptr.replay` after anything imported the replay module | still callable |
