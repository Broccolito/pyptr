# Port brief 16: artifacts (`peter.app`) and the documentation system

Source: gptr (read-only). Paths are relative to `gptr/`. "D-n" without "gptr" means pyptr DESIGN.md.
Code wins over specs. Contents: Part A artifacts, Part B documentation.

# Part A. Artifacts

## A1. What the user sees

An artifact is an app the agent builds from objects in the session, versioned on disk and served on 127.0.0.1.

| Surface | gptr semantics | pyptr |
|---|---|---|
| `peter$app(id, data=character(), title=NULL, kind="shiny", check=TRUE, launch=NULL)` (artifact-app.R:1736, 1788) | check, snapshot, new immutable version, optionally launch | keep: `peter.app(id, app=None, *, title=None, check=True, launch=None)`; `data` and `kind` drop (A4) |
| `id` | `^[a-z0-9][a-z0-9-]{0,62}$`, not a Windows device name (con, prn, aux, nul, com1-9, lpt1-9) (artifact-app.R:20) | keep |
| `launch=NULL` | launches only when a person is at the console; else the handle says why | keep (also in Jupyter = person present) |
| `gptr_artifacts(id=NULL, open=FALSE, stop=FALSE, version=NULL)` (artifact-registry.R:396) | list all; or handle; open (relaunches a stopped one); stop; relaunch an old version and make it current | keep: `pyptr.artifacts(id=None, *, open=False, stop=False, version=None)` |
| Listing columns | `id, title, version, status, url, pid, bytes, path` | keep, without `pid` (no child process) |
| Status | `running`, `stopped` (never started, or stopped on request), `failed` | keep |
| Kinds `shiny`, `html` | html = `page.html` in a wrapper, data as `window.GPTR_DATA.<name>` | simplify: any ASGI app (Shiny for Python, Starlette, FastAPI) or a `page.html` path served statically; data for html is fetched from the app, not injected |
| Registry kind `artifact_type`, checkpointer | plugin artifact types; `/undo` restores current version and running state (artifact-app.R:1633-1690) | drop the plugin kind (any ASGI app covers it); keep undo: restore `current` and relaunch if it was running |
| Job table | row kind `artifact`, id `artifact:<id>`; `pyptr.jobs(kill=True)` stops it | keep |
| Options | `gptr.artifact_max_bytes` 5e8 | drop (no snapshot) |
| Events | `artifact_start(id,url,version)`, `artifact_stop(id,url,version,reason)`; reasons `user, relaunch, jobs, rewind, unload` | keep |

Handle (contract 5.10; artifact-app.R:136-190): `id, title, kind, version:int, url|None, path, status, checks{parse,launch,http,session: True|False|None, messages:list[str]}, screenshot: path|None, session: id|None`. Printed form, verbatim layout:

```
artifact  <id>  ->  <url>   (running in background)
checks: parse ok | launch ok | http ok | session FAILED
  <message lines>
screenshot: <relative path>
```
Not running: the URL slot shows the working file's relative path and the status word. `checks:` is omitted when all four are None; None prints `skipped`. The console prints the first line on `artifact_start`, held until the running tool ends (console-render.R:1566; brief 11).

### Messages (verbatim; `peter$app` -> `peter.app`, `gptr` -> `pyptr`)
| When | Text |
|---|---|
| bad id | "`id` must be 1-63 lower-case letters, digits or '-', start with a letter or a digit, and not be a Windows device name (con, aux, nul, prn, com1-com9, lpt1-lpt9)." |
| static check | "Artifact <id> failed its static checks:\n- <msg>..." |
| no file | "there is no app.R: write <path> first" (pyptr: `app.py`) |
| launch | "Artifact <id> did not start (stage launch): <reason>.\nLast lines of <log>:\n<tail>" |
| http | "Artifact <id> v002 failed at stage http: it answered HTTP 500." |
| reasons | "the app process exited", "it did not publish a port within 30 s", "it did not answer within 30 s", "it answered HTTP <n>" |
| not launched | "not launched: nobody is at an interactive console, so v001 was saved without starting it; pass launch = TRUE to start and check it now, or gptr_artifacts(\"<id>\", open = TRUE) later" |
| temp workspace (once) | "Artifact <id> is in a temporary workspace (<full path>) that is deleted when R exits; run gptr_init() to keep artifacts." |
| no browser | "HTTP-only check: <why>; the page was not rendered" |
| session | "output error in <output id>: <msg>", "JavaScript error: <msg>", "the Shiny session disconnected: the server function failed", "the Shiny session did not connect within 20 s", "The screenshot could not be captured: <err>", "server log: <line>", "server log warning: <line>" |
| unknown id | "`id` does not name an existing artifact; see gptr_artifacts()." |
| flags | "`open`, `stop` and `version` need an artifact `id`."; "`stop = TRUE` cannot be combined with `open` or `version`." |

### Agent-facing text (verbatim)
Tool description (artifact-app.R:1833): "Launch the Shiny app written in <artifacts>/<id>/app.R as a new immutable version, with the session objects named in data snapshotted into it; returns the URL, the validation checks and a screenshot." Parameter descriptions: id "Artifact id: lower-case letters, digits and '-'."; data "Names of session objects the app uses by name."; title "Short title."; check "Run the static and session checks."; launch "Start the app and run the launch, HTTP and session checks (default: only when a person is at the console; pass TRUE in a script to validate)." Risk level 3 (process).

Prompt section `artifacts` (only when Shiny is installed; order 600, budget 150 tokens) (artifact-app.R:1858):
> For an interactive view (filters, drill-down, dashboards) build a Shiny app, not HTML/JS: write app.R in <artifacts>/<id>/ (the directory is named in <environment>), one file ending in shinyApp(ui, server) that uses the objects listed in data by name, then launch it in r with peter$app("<id>", data = c("obj")). Read the shiny-bslib skill first. Revise app.R with edit and call peter$app() again; check the returned screenshot and errors before saying it is done.

pyptr text: "For an interactive view (filters, drill-down, dashboards) build a Shiny for Python app: write app.py in <artifacts>/<id>/ (named in <environment>), one file that assigns `app = App(app_ui, server)` and uses session objects by name, then run peter.app(\"<id>\") in python. Read the shiny skill first. Revise app.py with edit and call peter.app() again; check the returned screenshot and errors before saying it is done."
(Brief 03 keeps one line for this; either is fine, but the directory must be named as a full path when temporary.)

## A2. Mechanism

### Files (contract 11.6)
```
<root>/artifacts/<id>/app.R            working copy, model-written, committed
<root>/artifacts/<id>/artifact.json    committed
<root>/artifacts/<id>/vNNN/app.R       immutable copy (v001, v002, ...)
<root>/artifacts/<id>/vNNN/data/001.rds  snapshots (ignored)
<root>/artifacts/<id>/run/{run.json,port,app-vNNN.log,screenshot-vNNN.png}  (ignored)
```
`artifact.json`: `{id, title, kind, versions:[{n, created, app_sha, data:[{name,file,class,dim,bytes}], session, checks:{parse,launch,http,session}, kind}], current:int, port:int|null, created, updated}`; times ISO 8601 UTC with milliseconds `...Z`; written atomically; unknown keys kept; NA is `null` (artifact-app.R:60-104). `.gitignore` lines: `artifacts/*/v*/data/`, `artifacts/*/run/`. Version number = 1 + highest existing `vNNN`; `mkdir` is the lock (artifact-app.R:396). A call that fails before the build finishes removes its version dir; a version that fails to launch stays, with its checks. An unreadable `artifact.json` (merge conflict) is named in the listing footer `# artifact.json not readable (skipped): a, b`, not an error.

### Sequence of `app()` (artifact-app.R:1736)
1. validate args; 2. if `check`: static check, abort on failure; 3. claim version; copy working file; 4. append version record, set `current`; 5. announce temp workspace; 6. if not launching, return handle with the "not launched" message; 7. stop the previous instance; start; 8. poll HTTP until 200 (30 s); 9. browser check if `check`; 10. store checks, emit `artifact_start`, open the viewer/browser only when a person is present; return handle; attach the screenshot PNG as an image block to the running tool result.

### Static check (never executes the file) (artifact-app.R:200-360)
- parses and is not empty ("app.R does not parse: ..."); last top-level expression is `shinyApp(...)`.
- forbidden calls: `setwd runApp runGadget runExample shinyAppDir install.packages remove.packages update.packages install_github install_cran install_local install_version pkg_install q quit`. Message: "remove the call(s) to X: the app runs in its own process and version directory".
- packages used but not installed: "package(s) not installed: X".
- literal file reads outside the snapshot, and any secret-file read (level 3): refused.

pyptr (`ast`): file parses; a module-level name `app` is bound (Core) or the file imports `shiny.express` (Express); forbidden: `os.chdir`, `run_app`, `uvicorn.run`, `.run()` on the app, `subprocess` calls of `pip`/`uv`, `exit`, `quit`, `sys.exit`; imports must resolve with `importlib.util.find_spec`; secret files through the gate's own rule. The read-outside-snapshot rule disappears (live process).

### Serving (artifact-app.R:540-640, 1090-1250)
gptr: a supervised child R with a secret-free environment, 127.0.0.1 only, previous port then 20 random candidates in 49152-65535 (no user RNG), parent watchdog, a per-launch 128-bit token (32 hex) required on the page request (`?gptr_token=`; else 403 "Forbidden: open this artifact with the URL that gptr printed.\n") and on every session. Relaunch = stop + new token, so the URL changes. Child output goes through redaction into `run/app-vNNN.log` (complete lines only, so a secret is never split).

pyptr (D-25): a daemon thread running uvicorn on the live objects.
```python
server = uvicorn.Server(uvicorn.Config(Guard(app, token), host="127.0.0.1", port=0, log_config=None))
t = threading.Thread(target=server.run, daemon=True); t.start()
# wait until server.started (or thread dead) ; port:
server.servers[0].sockets[0].getsockname()[1]
server.should_exit = True; t.join(3); if alive: server.force_exit = True
```
Facts (uvicorn server.py): off the main thread `capture_signals` installs no handlers; `started` is set after listeners exist; `servers` exists only after startup. Shiny for Python `App` is an ASGI callable (`App.__init__(ui, server, static_assets=None, ..., debug=False)`); `shiny.express.wrap_express_app(path: Path) -> App`; `requires-python >=3.11`; its dependencies already include `uvicorn`, `starlette`, `websockets`. So `pyptr[app] = ["shiny"]` is enough for serving and for the browser check.

Load the file with `exec(compile(src, path, "exec"), ns)` where `ns` is a new dict layered on a shallow copy of the session namespace (app globals never leak back into the user's). `launch` stage failure = exception from exec; its traceback is the log tail.

`Guard` (pure ASGI middleware, ~25 lines): scopes `http` and `websocket` need the token as query `pyptr_token` or cookie `pyptr_<port>`; a good query sets `Set-Cookie: pyptr_<port>=<t>; HttpOnly; SameSite=Strict; Path=/`; reject a websocket whose `Origin` is not this server; `secrets.token_hex(16)`; compare with `secrets.compare_digest`. This replaces gptr's two hooks, covers assets, and works for any ASGI app.

Logs: capture `logging` records and uncaught ASGI exceptions of the app thread into the redacted log. Do not redirect `sys.stdout` globally (it is the user's process).

### Browser check (artifact-app.R:560-1085)
Numbers: viewport 1000x700 (about 900 image tokens), timeout 20 s, idle = connected and not busy and nothing recalculating for 5 consecutive polls (~0.1 s each). Result `session`: True = connected, no output/JS/server-log errors; False otherwise; None = could not run (HTTP-only). A failed screenshot is a message; it does not change `ok`. Server log: errors are lines matching `^(Warning: Error in|Error)`; keep the last 10 unique errors and warnings, 30-line tail. pyptr: records at level ERROR/WARNING.

The page scripts are the same because Shiny for Python ships the same JS client (verify once live):
```js
(function(){var s = window.Shiny && Shiny.shinyapp; return JSON.stringify({
connected: !!(s && s.isConnected && s.isConnected()),
busy: document.documentElement.classList.contains('shiny-busy'),
recalculating: document.querySelectorAll('.recalculating').length,
disconnected: !!document.getElementById('shiny-disconnected-overlay')});})()

JSON.stringify(Array.from(document.querySelectorAll('.shiny-output-error:not(.shiny-output-error-validation)')).map(function(e){return {id: e.id, message: e.textContent.trim()};}))
```
For a non-Shiny app the idle test is the load event plus no console errors.

Chrome without new dependencies: launch `chrome --headless --remote-debugging-port=0 --user-data-dir=<tempdir> --use-mock-keychain --no-first-run`; read the line `DevTools listening on ws://127.0.0.1:<port>/devtools/browser/<id>` from stderr (10 s deadline); over `websockets`: `Target.createTarget`, `Target.attachToTarget{flatten:true}`, `Emulation.setDeviceMetricsOverride`, `Runtime.enable`, `Page.enable`, `Page.navigate`, wait `Page.loadEventFired` (subscribe before navigating), collect `Runtime.exceptionThrown` and `Runtime.consoleAPICalled` (type `error`), `Runtime.evaluate{returnByValue:true}`, `Page.captureScreenshot{format:"png"}`. One browser per check, `kill` and remove the temp dir in `finally`: gptr's 500-line cached-owner machinery disappears. Find Chrome: `PYPTR_CHROME`, `shutil.which` of `google-chrome chromium chromium-browser chrome msedge`, `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`, `%ProgramFiles%\Google\Chrome\Application\chrome.exe`.

## A3. Lessons (rules)

| Rule | From |
|---|---|
| DevTools port is 0 (system chosen), never a random pick (Windows excluded ranges leave Chrome alive with no endpoint) | gptr D-230 |
| macOS headless Chrome needs `--use-mock-keychain` or navigation hangs without a keychain (CI, isolated HOME) | artifact-app.R:873 |
| Chrome helper processes outlive the parent and write into the profile: kill the whole process group (`start_new_session=True`), give 2 s, then SIGKILL, then delete the profile | gptr D-271, D-233 |
| A skipped launch must say why and how to start it, or models think it failed and build a second version | gptr finding 56 |
| In a temporary workspace, give the model the full path and say it will be deleted, or it cites a relative path that does not exist | gptr finding 48 |
| Give the user the new URL after each relaunch (token changes); say so in the skill | skill shiny-bslib |
| Assign the handle first, then print/return it (`a = peter.app(...)`) | skill shiny-bslib |
| Register the load-event wait before navigating | report 17 |
| `validate(need())` messages are not errors | artifact-app.R:577 |
| A requested stop reads `stopped`, never `failed` | gptr IC-60 |
| `check=None` results must print `skipped`, and docs must say a skipped browser check proves nothing | vignette |
| A missing dependency is reported before any file is written, with the install line `pip install "pyptr[app]"` | artifact-app.R:1110 |

gptr's plan is to shrink this (dev/progress/shrink-plan.md: plans A3, DOC-1, "browser stage" removal of 590 lines undecided). pyptr keeps the screenshot because D-25 promises it; keep it under 100 lines.

## A4. Python version

```python
# app.py, target 300-350 lines
@dataclass
class Artifact:            # handle; __str__ prints the block in A1; _repr_html_ links the url
    id: str; title: str; kind: str; version: int; url: str | None; path: Path
    status: str; checks: Checks; screenshot: Path | None; session: str | None
    def open(self): ...
    def stop(self): ...
def app(id, app=None, *, title=None, check=True, launch=None) -> Artifact   # peter.app
def artifacts(id=None, *, open=False, stop=False, version=None)             # pyptr.artifacts
def _static_check(source) -> list[str]
def _serve(obj, token) -> Running          # uvicorn thread
def _browse(url, size=(1000, 700), timeout=20) -> BrowserResult
```
`app=None` (the agent's path): `<root>/artifacts/<id>/app.py` is versioned. `app=<ASGI object>` (user's path): served as is, no version copy, no static check, `version=0`. Disappears: data snapshot and size cap, child process, environment scrubbing, port candidates, watchdog, orphan sweep, run.json ownership, port file.

What the thread design costs (must be handled, see design conflicts):
- App callbacks run on the server thread. The gate (D-7) is active only while agent code runs, so set the gate's context variable in the server thread in "nobody to ask" mode (asks become refusals) for agent-written apps.
- The app reads objects the agent may be changing; document it, no locks.
- A blocked callback cannot be killed; `stop` sets `should_exit`, then `force_exit`, then reports it.
- The app ends with the process; scripts that launch print that.

Bundled skill `shiny` (rewrite of `shiny-bslib`, `disable-model-invocation` false), frontmatter `name: shiny`, `description: "Build Shiny for Python apps with sidebar layouts, cards and value boxes for artifacts."` Rules to carry: one file `app.py` with `app = App(app_ui, server)`; session objects are globals by name, never read files, `os.chdir`, `run_app` or install; show only the rows and columns needed; `ui.page_sidebar(ui.sidebar(...), ..., title=..., fillable=False)` (bslib's filling layout imposes a desktop minimum width); KPIs `ui.value_box` in `ui.layout_columns(..., fill=False)`; each chart or table in `ui.card(ui.card_header(...), ..., full_screen=True)`, never nested; plot height bounded (`height="300px"`); wide tables in `ui.div(class_="table-responsive", tabindex="0", role="region", aria_label=...)`; check at 320, 768, 1440 px and 200% zoom; `input_numeric` for exact thresholds; filter once in a `@reactive.calc`; `req()` for empty input, `validate(need())` for empty results; no custom CSS/JS; fix with `edit` and call `peter.app` until no check reads FAILED. Example: title "Markers", one `input_text("gene","Gene")`, one value box, one table card.

## A5. Tests worth porting

| Input | Expected |
|---|---|
| `peter.app("Bad_ID")`, `"con"`, `"a"*64` | ValueError with the id message; nothing written |
| no `app.py` | "there is no app.py: write ... first" |
| `app.py` with syntax error / without `app` / with `os.chdir("/")` | static failure, no `v001` directory |
| two calls with `launch=False` | `v001`, `v002`, `current=2`, `v001` unchanged; checks `parse ok`, others skipped |
| no person, `launch=None` | status stopped, the "not launched" message |
| valid app, `launch=True` | URL `http://127.0.0.1:<port>/?pyptr_token=<32 hex>`; GET without token 403; websocket without cookie refused; with it 200 |
| app raising at import | launch stage error carrying the traceback tail; `checks.launch=False` recorded |
| server function raising | `session=False`, message names it; screenshot still returned |
| `validate(need(False, "x"))` | `session=True` |
| no Chrome | `session=None`, message "HTTP-only check: ..." |
| relaunch | old server stopped, new URL; `artifacts(id, version=1)` sets `current=1` |
| `stop=True` | status `stopped`; port closed; `jobs()` row gone |
| registered secret printed by the app | redacted in the log |
| `/undo` after a new version | previous `current` restored and relaunched |
| app callback deletes a file outside the project (agent-written) | refused |

# Part B. Documentation

## B1. What exists in gptr, and tone

| Piece | Source | pyptr |
|---|---|---|
| README (rendered from README.Rmd) | README.Rmd | keep: `README.md`, hand written, examples tested |
| 16 articles (`vignettes/*.Rmd.orig`, precomputed offline) | _pkgdown.yml:129-167 | keep, 17 pages (B3) |
| Reference grouped by task | _pkgdown.yml:52-128 | keep (B4) |
| Cheat sheet HTML + 2-page PDF | pkgdown/assets/cheatsheet.html, dev/release/cheatsheet-pdf.R | keep (B5) |
| Animated line figures (4 home, 14 article) | pkgdown/assets/figures, vignettes/figures | keep, fewer (B7) |
| 36 s launch video, light and dark | pkgdown/extra.js | drop (no asset to port) |
| llms.txt, sitemap, search, OpenGraph card, JSON-LD, light/dark switch | pkgdown, templates/head.html | keep (generator native) |
| Help topics `?gptr_security ?gptr_egress ?gptr_options ?gptr-background` | man/ | pages |
| Agent-carried documents | B8 | keep |
| `inst/CITATION` | | `CITATION.cff` |
| `dev/release/check-docs.R`, `check-examples.R` (audit every export; offline examples) | | one pytest file (B9) |

Voice (maintainer's standing rules, keep verbatim in `docs/CONTRIBUTING` or dev notes):
- Technical, concise, plain, minimal but informative; must not sound AI-written. No emojis, badges walls, ornament or `<details>` blocks.
- Every front-facing description says pyptr is a coding agent of its own, like Claude Code or Codex, living inside Python, with the model the user chooses (hosted, private, local), MCP servers and its own permission and privacy settings. Never "a set of MCP tools".
- Four equal pillars: live objects; System 1 and System 2; replayable sessions (stated with conviction: plain files the user owns, rerunnable by anyone, no server or store; claim no federation protocol); recursive self-improvement (limited to coaching; do not overclaim).
- Name: "a grammar for Peter" hinted once, never as a disclaimer; wherever the Peters appear name both Peter Naur and Peter Cathcart Wason. Not GPT or an OpenAI product.
- Say what the permission system is not ("advisory, not a sandbox"), and what data reaches providers, wherever it matters.
- README: description and setup only, two or three short examples; longer ones in guides.

## B2. README outline (gptr's, translated)

Heading `pyptr` with the mark floated right (`<picture>` with dark source, width 120) -> one paragraph -> four bold-led bullets -> Installation (`pip install pyptr`, extras) -> Connect a model (three routes: key via `pyptr.setup("anthropic")`; existing CLI login then `peter()`; local Ollama) with the consent note for unattended runs -> Run an analysis (below) + table "returned object | contents" (`session`, `session.text`, `session.value`, the new variable) + permission paragraph -> Record and replay -> Return typed decisions -> A peter of your own (`tailor`, `coach`, save/load) -> Work from Claude Code, Codex or Biorouter (`pyptr.serve()`, three install lines) -> Learn more (links, cheat sheet) -> Why Peter? -> License and acknowledgments (Apache-2.0; inspired by Mario Zechner's pi; tool descriptions, edit guidelines, prompt templates from pi, model catalog from models.dev, secret patterns from gitleaks, System 1 emulation prompt from TypeSafe AI's system-one-adapter-python, all MIT; no affiliation with model vendors).

```python
from pyptr import peter
session = peter("Fit mpg on wt in cars and store the model as fit.", cars)
session("Store the residuals of fit as res. Which cars have the largest?")   # or  session | "..."
session.text
fit
```

## B3. Guides (navigation sections as gptr's)

Every guide: a one-line `description` (used in the index and llms.txt), an opening paragraph saying what the feature is, a runnable offline example first where possible, then live recipes marked as not run, then limits, then links. Offline examples use the scripted fake provider (`pyptr.fake([...])`; a step is a reply string or `{"tool": "python", "input": {"code": ...}}`; a function `(state, question) -> probability|dict|list` for System 1. Names per CONTRACT.md).

| Section / page (gptr source) | Purpose and description | Outline | Main examples |
|---|---|---|---|
| Get started / `getting-started` | "Install pyptr, run a first agent call offline, then connect Claude, OpenAI, Gemini or Ollama." | A first call; Try it offline; Follow-up turns; Stopping instead of guessing; In the chat; Connecting a real model; Where to go next | fake fits `fit` in a dict namespace; `session.text/.value/.turns`; `session.fork()`; manual mode raises a `PermissionError` subclass carrying `.session` |
| Get started / `why-peter` | "The name pyptr, Peter Naur and Peter Wason, and System 1 and System 2." | Naur: readable programs (ALGOL 60 report, BNF, with John Backus; doi 10.1145/366193.366201); Wason: examine the reasoning (with Jonathan St. B. T. Evans, "Dual processes in reasoning?", doi 10.1016/0010-0277(74)90017-1; an explanation can be a justification); Two ideas in one workflow (software roles, no claim about cognition) | none |
| Ask Peter / `models` | "Connect Claude, OpenAI, Gemini, OpenAI-compatible or local Ollama models, or a Claude Code or Codex login." | Choose and connect (API, Azure/Bedrock, subscription CLIs, local); Work with a session; Calls in functions and scripts | `pyptr.setup`, `providers()`, `models("sonnet")`; table route / env variable / example reference |
| Ask Peter / `system-one` | "Classify text or table rows with an LLM: yes/no answers, labels and scores, one per input, with probabilities." | Decisions and probabilities; Structured inputs and batch shape; Uncertainty in filters and loops; Choices and scores; Provenance and caching; System 1 routes or judges System 2; Jev, local Clef, emulation | three abstracts (trial, cohort, pilot: 0.94/0.07/0.55), `min_confidence=0.8`, `.prob`, Series index kept |
| Ask Peter / `console` | "Chat in the terminal, steer a running answer and approve changes." | Prompts, objects and your own Python; Commands (table); Follow tool calls; Approve changes; Type while Peter works; Pause and leave | `!code`, `!!code`, `@name`, `"""` |
| Ask Peter / `jupyter` (new; D-24) | "Peter in notebooks: magics, streaming, approvals, rich results." | Load; `%peter`/`%%peter`; approvals; sessions in cells; recording a notebook | |
| Ask Peter / `configuration` | "Settings, scopes and precedence; environment variables and credentials." | Scope and precedence (session, project `.pyptr/settings.json`, user); Settings by purpose (table setting/default); Environment and credentials; Find a key that reached a file; Modes | |
| Build workflows / `replay` (script-as-history) | "Record agent calls and their executed Python, replay without model calls, export a script." | Program in natural language; The session notebook; Record to a chosen file; Inspect and replay; .ipynb, percent .py, .qmd; Improvement loops `until=`; `/goal` `/loop`; Harness and coaching calls; Export; Limits | `pyptr.record("analysis.ipynb")`, `pyptr.replay(...)`, `live=True`, `export()` |
| Build / `teams` | "Sub-agents, teams, fan-outs, background work, usage." | Team of roles; models; fan-out; decision leaves; `pyptr.parallel`; async; background; budgets and usage | |
| Build / `harnesses` (tailor-and-coach) | "Build your own peter and let it improve itself on your task." | Tailor by hand; Call and change; Coach; Coach again; Parallel or sequential; On a Claude Code or Codex plan; Save and share; Safety; Recording | survey with ages `-9`, `write(data/raw/**)` never-rule, `check=lambda r: ...` |
| Build / `tools-and-apps` | "Inspect objects, run programs, build and reopen apps." | Inspect objects, files, output (helper table with signatures); Shell and scripts; Background programs; SQL and R; Build a versioned app; Inspect, reopen, stop | `survey = pd.DataFrame({"group":["A","B"],"value":[2,5]})` table app |
| Extend / `skills-plugins` | "Skills, prompt templates, agent files and plugins." | Find and use; Write a skill; Skills and rules in a harness; Templates and project instructions; Agent files; Package a plugin (`pyptr.plugins` entry point); Trust and precedence | |
| Extend / `mcp` | "Use MCP servers as Python functions, or serve your live session to Claude Code, Codex, Biorouter." | List then connect; Register; Call as functions; Authenticate; Serve; discovery; `pyptr mcp` | |
| Extend / `extending` | "Add a tool, hook, command, provider or describer with a decorator." | Tool; Gate rule; Hook; Command and prompt section; Other kinds; Plugins | `@pyptr.tool def area(r: float) -> float` |
| Understand / `execution` | "What one model turn does, and where objects live." | One turn; namespaces (D-3); what the session retains; threads, permissions | |
| Understand / `tokens` | "Budgets, caches and descriptions that keep context small." | Inspect the prompt; descriptions; usage; budgets; compaction (60% / 200,000); three caches; reducing context | |
| Understand / `security` (gptr help topics) | "Modes, the exact gate rules, what data is sent, secrets, undo limits." | The policy list the code implements (D-8); egress and consent; secrets and redaction; what cannot be undone; not a sandbox | |

Plus: home (README), `reference/`, `cheatsheet`, `changelog`, `PARITY` link.

## B4. Reference organisation (gptr groups -> pyptr)

API from docstrings; every public name appears in exactly one group (test it).

| Group | pyptr names |
|---|---|
| Ask Peter | `peter`, `Session`, `%peter`/`%%peter`, CLI `pyptr` |
| Harnesses and coaching | `tailor`, `coach`, `Harness` |
| Setup and status | `setup`, `init`, `config`, `env`, `trust`, `login`, `logout`, `providers`, `models`, `permissions`, `scrub` |
| Discovery and MCP | `skills`, `agents`, `plugins`, `mcp`, `mcp_add`, `mcp_remove`, `serve` |
| Recording and apps | `record`, `replay`, `export`, `blocks`, `cache`, `artifacts`, `Artifact` |
| Sessions | `Session.wait/steer/cancel/fork/step/rewind`, `parallel`, `sessions`, `last`, `jobs`, `usage` |
| Results | decision value types, `describe`, `risk`, `prompt`, `redact` |
| Inside agent code | `peter.sh bg jobs grep find ls read write edit describe sql r mcp app ret compact help search out` |
| Extension API | `tool hook command provider describer register fake`, spec classes |
| CLI | `pyptr`, `pyptr setup`, `pyptr mcp` |

Each page: one-sentence summary, signature, arguments, returns, raises, a short offline example; "Security considerations" where code runs or data leaves.

## B5. Cheat sheet

Two landscape US Letter pages, four columns each, HTML (`docs/cheatsheet.html`, self-contained, no framework) and a PDF printed by headless Chrome: `chrome --headless=new --disable-gpu --no-pdf-header-footer --user-data-dir=<tmp> --print-to-pdf=<out> file://<page>` (copy the logo next to the page first). Screen shows a top bar: `pyptr` home link, Reference, Guides, spacer, "Download PDF", light/dark button (same localStorage key as the site; default light; all storage access in try/catch).

### Content
Title `Agents in your Python session with pyptr :: CHEATSHEET`; subtitle: "`peter()` runs language model agents in your running Python process, on objects already in memory. pyptr reads as a grammar for Peter, after Peter Naur and Peter Cathcart Wason. ..." Footer: `pyptr <version> · Apache License 2.0 ... <site url> · Updated YYYY-MM` on both pages.

| Page, column | Panels (rows are `code` + one-line meaning) |
|---|---|
| 1.1 | How it works (diagram: "Python process" box with names -> "prompt + context" -> "model" box; "Python code to run" back; caption: Python uses full objects; models see descriptions, previews and tool output, including data values) with `describe(df)` and context-off row. Set up: `pip install pyptr`, `pyptr.setup()`, `providers()/models("gpt")`, default model, `init()`, `trust()`, consent |
| 1.2 | Try it offline (fake, 1 block). Ask Peter from Python: call with data, `.text/.value/.turns`, `budget=`. One session, many turns (diagram of three calls on one bar; follow-up, model change, `fork()`, `last()`) |
| 1.3 | The console: input syntax table (`text`, `!code`, `!!code`, fenced, `"""`, trailing `\`, `@file`, `@name`, `{expr}`), slash command table (`/help /model /mode /status /cost /env /tools /calls /compact /clear /resume /fork /doc /skills /mcp /<name> /permissions /undo /redo /retry /goal /loop /rewind /setup /exit`), While an answer runs (Enter steers, Tab queues, Ctrl-C; approvals `[y] [a] [p] [n text]`) |
| 1.4 | System 1 and System 2 (diagram: red/yellow short bar "typed decision -> True 'lung' 1.88, one per input + probabilities"; blue block "agent with tools -> Session"), decision rows (`"jev"`, `choices=`, `levels=`, `min_confidence=`, judge a session), System 2 rows (thinking) |
| 2.1 | Models and providers (model reference diagram `"anthropic/claude-sonnet-5-5:high"` = provider / model id / thinking; aliases sonnet opus haiku gpt flash jev claude_code codex; route -> env variable table). Permissions and trust (mode table: plan read only; manual classified changes ask; edits also project file edits; auto default, critical acts and secret reads ask; yolo broad with critical and secret guards; rules; rewind; undo limits; "Advisory, not a sandbox") |
| 2.2 | Record, replay and export (diagram record -> peter() -> replay; offline sequence). Jupyter rows. Learn more (`peter.search`, `peter.help`) |
| 2.3 | Tools, files and apps (helpers; `artifacts()`). Skills, plugins and MCP (`skills()`, `skills=`, `plugins=`, `mcp_add`, `peter.mcp.server.tool()`, `serve()`, `@pyptr.tool`) |
| 2.4 | Teams, fan-outs, background (team dict, fan-out `parallel=`, `background=True` + `wait()`, `await`, `usage(by="agent")`). Tailor and coach (tailor with note; never-rule; call like peter; coach with check; save/load; write as folder) |

The signatures come from CONTRACT.md; every code row runs in a test against the fake provider (templates and external services marked `data-kind` and skipped).

### Visual design (cheatsheet.html `<style>`, gptr values with the pyptr palette)
- Variables: `--ink #1c1e22; --paper #fff; --cream #f3f1ec; --muted #4a4e55; --rule #d8d4ca; --accent; --fast; --deep; --sans "Helvetica Neue",Helvetica,Arial,sans-serif; --mono ui-monospace,"SF Mono",Menlo,Consolas,"Liberation Mono",monospace; --gap 12px; --fig 1`. Dark: `--ink #efede7; --paper #1c1e22; --cream #26292e; --muted #a8a59d; --rule #3b3e44`. gptr: `--accent #40628f, --fast #b85450, --deep #6c8ebf` (dark accent and deep `#7d9dcb`). pyptr logo: `--fast #d9a53a, --deep #4f81b6` (dark `#e0b04a`, `#6a9bd0`); text accent must be darker (B6).
- Body 14px/1.45. `h1` 300 2.2em, the word CHEATSHEET bold 0.6em, .05em tracking. `h2` 600 1.2em accent colour with 1.5px ink rule below. `h3`/`th` 600 0.8em uppercase .07em. Code rows are `dl`: `dt` monospace 0.9em `white-space:pre`, `dd` muted. Tables: 1px `--rule` top borders, first column nowrap. Header logo 64px wide.
- Layout: `.sheet` max 1480px; columns `3 340px` gap 32px; >=1460px grid of 4; <=700px one column; <=359px `dt` wraps. Diagrams inline SVG, max 360px; classes `.box` (cream fill, ink 1px), `.edge`, `.s1`, `.s2`; arrow marker 8x8.
- Print: `@page {size: 11in 8.5in; margin: 0}`; body 8pt/13.33px; `--gap 6.67px; --fig 1.11`; sheet 11x8.5in, padding .25in .3in .22in, `overflow:hidden; break-after:page`; 4 columns gap .16in; `print-color-adjust: exact`; `break-inside: avoid` on rows.
- Script (~20 lines): bold the called function name (depth 0, or `peter`/`pyptr.` names), mute `# comments`; theme toggle.
- No gradients, icons, badges or decorative shapes; every shape carries meaning.
- PDF test: exactly 2 pages, nothing clipped (`overflow:hidden` hides overflow silently, so compare each column's scrollHeight).

## B6. Logo

gptr (`man/figures/logo.svg`, viewBox 0 0 439 508; PNG 518x600, 2x 1036x1200, small 120x139; favicon = same file):
- hexagon `M219.5 9 L430 130.5 L430 377.5 L219.5 499 L9 377.5 L9 130.5 Z`, fill `#f3f1ec`, stroke `#1c1e22` 16 round join
- chevron polyline `124,174 180,224 124,274`, stroke ink 24, linecap square, miter join
- System 1 bar `x=208 y=224 16x50` `#b85450`; System 2 block `x=240 y=174 72x100` `#6c8ebf`
- name `gptr` at (219.5,385), IBM Plex Mono 600 66px; dark: fill `#1c1e22`, ink `#efede7`, blue `#7d9dcb`
- OpenGraph card 1200x630: cream ground, mark left, two monospace lines "LLM agents in your / live R session" and the site URL.
- The SVGs embed large C2PA metadata blobs: strip when reusing.

pyptr assets already in `pyptr/docs/assets/` (use them; do not redraw):
- `logo.svg`, viewBox `0 0 189 140`: polyline `20,20 72,70 20,120` stroke `#1c1e22` 26 square/miter; bar `x=99 y=70 16x50` `#d9a53a`; block `x=127 y=20 60x100` `#4f81b6`. `logo-dark.svg`: ink `#efede7`, `#e0b04a`, `#6a9bd0`. PNGs 378x280.
- `logo-wordmark(.-dark).svg`, viewBox `0 0 526 144`: same mark plus outlined monospace glyph paths of `pyptr` (x=231 step 58.14, baseline 120, scale .0969), so no font is needed. PNGs 1052x288.
- `favicon.svg`, viewBox `0 0 208 208`, `translate(9.5,34)` of the mark; dark mode via `prefers-color-scheme` recolours the chevron only.
- Missing: `social-card.png` 1200x630 (same layout as gptr's: mark left, "LLM agents in your / live Python session", URL; the name may appear here since the mark has none).

Contrast (computed): `#d9a53a` on white 2.2:1 and `#4f81b6` on white 4.1:1, so neither is body-text colour. Text/link accent `#3b6894` (5.9:1 on white, 5.2:1 on cream); yellow text if ever needed `#8a6414` (5.4 / 4.8). Dark values on `#1c1e22` pass (8.3, 5.7).

## B7. Figures

gptr style (vignettes/figures/*.svg): standalone SVG `viewBox 0 0 240 H` shown at 1.8x; colours as CSS variables; `:target` (`#dark` URL fragment) selects dark; thin 1px ink lines, round caps; IBM Plex Mono 8px for code, system sans 8.5px titles, 7.5px muted notes; stroke-draw animation 0.7 s steps delayed 0.8 s, off under `prefers-reduced-motion`; each has meaningful alt text and a caption. Home figures 360x162, replayed once when 60% visible.
pyptr: 4 home figures (live objects: two calls, `fit` then `res` persist; agents vs decisions: three inputs -> True False True; record: call -> notebook cell -> replay without model; coach: harness -> run -> check -> keep -> next) and only these article figures: fork, decision threshold, settings layers, MCP two ways, app versions, coach loop, one turn. Hand-written SVG, no plotting dependency.

## B8. What an agent carries

| Carrier | gptr | pyptr |
|---|---|---|
| System prompt sections | frozen, short; artifacts 150 tokens; directory paths in `<environment>` | brief 03 |
| Tool descriptions | `r, read, edit, write, ask` | brief 04 |
| Self-discovery | `peter$search(words, limit=8)`, `peter$help(name, budget=800, source=FALSE)`; `help("gptr")` lists functions and topics; loaded on demand, not in every prompt (man/peter.Rd "Finding APIs") | `peter.help()` = agent cheat sheet; `peter.help("pyptr")` lists API and topics; `peter.help("mcp")` returns the guide page; `source=True` uses `inspect` without executing |
| Skills (`inst/gptr/skills`) | `shiny-bslib`; `gptr-orchestration` (user-invoked only: one sub-agent, team, fan-out, parallel calls, decisions in control flow, suggesting harnesses, limits); `high-performance-r` (ground rules, decision table, recipes, pitfalls, install only after yes; references single-cell, parallel) | `shiny`, `pyptr-orchestration`, `high-performance-python` (polars, pyarrow, duckdb, numpy; same outline) |
| Agent files | `explorer` (read-only, max 8 turns), `reviewer` (statistics/repro review, 12) | same |
| Prompt templates | `/explain`, `/review` (`$ARGUMENTS`, `$1`, `${2:-default}`) | same |
| Project instructions | `.gptr/vignette.Rmd` template: title "Project instructions"; comment "read as instructions, nothing executed; keep it short; reuse a file with `@AGENTS.md` on its own line"; headings Data, Conventions, Do not | `.pyptr/instructions.ipynb` or `.md` per brief 03/12 |
| External agents | MCP bridge skill `gptr-live-r`; server guide for setup: ask the user for consent, never read the key, run one setup command (setup-plan.md) | `pyptr mcp` tools `guide`, `status`; skill `pyptr-live-python` |

Agent cheat sheet (`src/pyptr/data/agent.md`, also copied to the site; budget 800 tokens, test it): the call forms (`peter("task", x)`, follow-up, `model=`, `returns=`, `choices=`); helper signatures one per line; sub-agents and `pyptr.parallel`; `peter.ret`, `peter.compact`, `peter.app`; `peter.mcp.<server>.<tool>`; searching the own session notebook after compaction; "set up a provider: `pyptr.setup(name)`; never ask for or print a key"; where to read more (`peter.help(topic)`).

## B9. Site generator, llms.txt, checks

Generator: D-29 leaves the choice to brief 21 (not written at this time). Requirement list for it: API from docstrings; grouped navigation as B3/B4; light default with dark switch; client search; sitemap; OpenGraph; static custom page (cheatsheet); GitHub Pages; runs without keys. MkDocs + `mkdocstrings[python]` meets these; check Material for MkDocs' maintenance status before choosing it.

Site details to keep: canonical URL; JSON-LD `SoftwareSourceCode` (name, description, version, url, codeRepository, programmingLanguage Python, license apache.org/licenses/LICENSE-2.0, author Wanjun Gu with ORCID 0000-0002-7342-7000, keywords large language models, AI agents, Model Context Protocol, reproducible research); wide tables and code blocks focusable and scrollable; inline code up to 32 chars does not wrap. Code colouring in logo colours (strings blue, keywords/numbers accent, comments muted).

`llms.txt`: gptr's is the rendered home page (title + logo, intro, bold bullets, install, first session with outputs, real model, local, "Learn more" table task/guide, why) followed by `# Package index` (every reference entry with one line, grouped) and `# Articles` (grouped), links to `.md` twins. pyptr: build script writes `llms.txt` (that structure) and `llms-full.txt` is not needed. Generate at deploy; never commit it: gptr's committed `docs/llms.txt` still says the default mode is `manual` and calls itself the 1.0 development version.

Checks (one `tests/test_docs.py`, replaces precompute.R/check-docs.R): every ```` ```python ```` block in README and guides runs offline per page in one namespace with fake provider, temp HOME and cwd, unless fenced ```` ```python no-run ````; following ```` ```text ```` blocks match output; every public name is in the reference and has a docstring with an example; no broken internal links; version and default mode in README, cheat sheet and llms.txt come from the code; agent sheet within budget; cheat sheet rows parse.

Lessons for docs: a cheat-sheet review against the running code found many real defects (approval did not show the change, secret prompt echoed, denial text misattributed; gptr D-248..D-252): review the sheet by executing it. Examples must never write to the user's home or call the network. Say "no sandbox" consistently. Docs must change in the same commit as defaults.
