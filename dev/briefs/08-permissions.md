# Port brief 08: permissions, gate, rules, risk, approval, plan mode, secrets, redaction

Sources are in `gptr/` (read-only). `file:line` refers to `R/` unless a path is given. Newest decisions: `dev/progress/shrink-plan.md` section 2 and appendix A (2026-12-28). Its decisions still await the maintainer; this brief adopts its recommended answers for pyptr and marks each with **[rec]**.

One sentence: every tool call passes one gate that allows, denies or asks; the mode and the user's rules decide; it is advisory, not a sandbox; secrets never reach a file, a screen or a model unredacted.

## 1. What the user sees

### 1.1 Modes (`session-object.R:9`; default `auto`, D-396)

Order, strictest first: `plan < manual < edits < auto < yolo`. Keep all five.

| Mode | Runs without asking | Otherwise |
|---|---|---|
| `plan` | known read-only code; assignments to **new** names (discarded) | refused, never asked (**[rec]** C5: also refuses config/control changes) |
| `manual` | only calls whose every function and program is on the read-only list; `ask` tool | ask |
| `edits` | manual, plus `write`/`edit` inside project or temp (**[rec]** C6: shell `cp/mv/mkdir/touch` no longer auto-approved) | ask |
| `auto` | everything except the ask list (1.2) | ask |
| `yolo` | auto, plus pyptr's own configuration calls, control-file writes, secret reads | still asks: ask-list items a, d, secret-to-network; deny/ask rules apply (`D-190`) |

- `yolo` is chosen only by a person (`mode=`, `/mode`, user or session settings). Project settings and model code cannot. Project settings may only tighten the mode (a trusted project's `mode` excepted).
- Sub-agents, nested `peter()` calls and CLI-route runs take the stricter of parent and child (`agent-run.R:88`).
- Changing mode mid-run takes effect at once; the model gets a new `<mode>` block after the current tool results (`session-object.R:857-890`). A `gptr.mode_change {from,to,source}` entry is recorded.

### 1.2 The ask list in `auto` (shrink-plan appendix A, lines 321-335) — this is the short policy D8 wants

1. Never (refused in every mode, no question): quit the process; read the keyboard or stdin (`input()`, `sys.stdin`, `breakpoint()`, pdb).
2. Always (yolo too): sending a registered secret's value over the network asks a person.
3. Auto runs everything except these, which ask a person:
   a. deleting the project, home, a drive or top-level directory, the temp directory itself, or a file outside project and temp (**[rec]** C4: keep asking; a file created by this same run may be deleted without asking);
   b. writing or deleting a control file (2.3);
   c. changing pyptr or its credentials: pyptr config/permissions/trust/setup/MCP-add/plugin calls, control environment variables, starting coach/tailor/rewind, killing jobs;
   d. changing directory out of project and temp; clearing the whole namespace; disk and power commands;
   e. reading a registered secret, pyptr's credential store (`auth.json`), a serve token (`serve-<pid>.json`) or a file `pyptr.env()` loaded, or dumping the environment.
4. Manual runs a call only if every function and program in it is read-only; asks for the rest.
5. Edits adds `write`/`edit` inside project or temp.
6. Plan adds assignments to new names; everything else refused.
7. Your deny, ask, allow rules apply first; deny wins.
8. Limits (document them): 3.6.

### 1.3 Risk levels (`perm-classify.R:12`; spec 03 6.8.1)

`0 read-only, 1 local, 2 mutating, 3 dangerous, 4 critical`. Keep; used by rules (`level<=n`), prompts, MCP.

| Level | Python meaning |
|---|---|
| 0 | known read-only: reads inside project, pure functions |
| 1 | new names; reads outside project; unknown function call; write/delete in temp |
| 2 | overwrite objects; file write in project; network read; mutate an object |
| 3 | delete in project or of a computed path; process; install; dynamic code; write outside project; secret read |
| 4 | the ask list 3a-3d, secret-to-network |

Public: `pyptr.risk(code) -> Risk` (gptr `gptr_risk(code, envir, root)`, `perm-classify.R:2042`). Never runs code. `format()`: `risk 3 (dangerous)`, then `  [3] file_delete  shutil.rmtree(d) [path: workspace]`, then `  creates: a, b` (`:2199`). Invalid code: `invalid Python code: <msg>`.

### 1.4 Rules (`perm-rules.R`) — keep

`pyptr.permissions(allow=None, ask=None, deny=None, remove=None, scope="session")` returns rows `rule, list, scope, source`; with no change arguments it only lists (level 0, **[rec]** M2).

| Rule | Meaning |
|---|---|
| `tool` / `tool(*)` | every call of the tool; `*` any tool; trailing `*` on the name (`mcp__github__*`) |
| `read\|write\|edit\|grep\|find\|ls(glob)` | path glob (gitignore style) |
| `py(level<=n)` | call level at most n (n 0..4) |
| `py(fn:os.remove,pandas.DataFrame.to_csv)` | functions |
| `py(category:network,process)` | categories |
| `sh:<command glob>` | `py(sh:git push*)`; also used for any subprocess the hook sees |
| `py(sql:select,insert)` | first keyword of SQL in `peter.sql` |
| `py(secret:NAME,...)` | the only rule that pre-approves a guarded secret read |

gptr writes `r(...)`; pyptr uses `py(...)` (the tool is `python`; accept `python(...)` as the same). D8's `py:`, `sh:`, `path:` = these spec prefixes; bare path globs sit on the path tools.

Messages: `Invalid permission rule: expected a rule such as write(results/**), py(fn:os.remove) or py(level<=1).` (never echo the rule).

Scopes: `session` = this process; `project` = `<user config>/projects/<sha256(root)[:16]>.json` (personal, never inside the tree); `user` = `<user config>/settings.json`. Also read `.pyptr/settings.json` (untrusted project: only deny and ask; trusted: all three). Shape: `{"permissions":{"allow":[],"ask":[],"deny":[]}}`. **Drop** the legacy `settings.local.json` handling (no legacy in pyptr).

### 1.5 Console commands (`console-commands.R:16-37, 320-345, 634-655`) — keep

- `/mode [plan|manual|edits|auto|yolo]` — `Mode: auto`; `Mode: plan (from the next turn)`; before first prompt `(used from the first prompt)`; `Unknown mode 'x': use plan, manual, edits, auto or yolo.`
- `/plan` = `/mode plan`.
- `/permissions [allow|ask|deny|remove <rule>]` — lists, or changes session scope: `Added deny rule X for this R session.` (say "Python session"), `Removed X.`, usage `Use /permissions allow|ask|deny|remove <rule>, e.g. /permissions allow py(fn:os.remove).`
- Prompt is `peter> ` in auto, `peter[manual]> ` otherwise; banner names the mode only when not auto.
- Entering yolo, once per process (`utils-options.R:62-72`, adapt): `Mode yolo: actions run without approval, including package installs, writes anywhere and pyptr's own configuration functions. A person is still asked before deleting files outside the project or protected files (.git, .env, keys), the project or home directory, moving the working directory out of the project, clearing the namespace, and sending a secret over the network. The gate reads and watches the code; it is not a sandbox.`

### 1.6 Approval prompt (`console-ui.R:231-300, 604-660`) — keep; one view

Printed order (indent 2; CLI/Jupyter):
1. Call line `  ▎ python  <first line> (+N more lines)` (omit if just printed; red bar, bold tool).
2. For `write`/`edit`: at most 12 diff rows from the input alone (never read the file): `-` old, `+` new, `@@` between edits.
3. `    flagged: [3 file_delete] shutil.rmtree('build')` highest level first, at most 5, then `(+N more; ? shows all)`.
4. For "needs a person" tier: `    asks even in auto mode: <reason>`.
5. `  ? Allow python?` (sub-agent: `  ? sub-agent alpha: allow python?`).
6. Keys: `    y yes · a always (session) · p always (project) · n no · ? more`; answer after `  › ` (ASCII `  >> `), Enter required.

| Answer | Effect |
|---|---|
| `y`, `yes` | allow |
| `a`, `always` / `p`, `project` | allow and add the suggested rule (session / project); prints `    allowed py(fn:x) for this session` |
| `n`, `no`, `n <text>`, `no, <text>` | deny; text is feedback (regex `^no?[,.;:!]*(\s\|$)`) |
| `?` | details: code (<=40 rows), all flagged calls with paths and path class, "cannot be undone" note, the rule `a` would add |
| Ctrl-C / EOF | abort the run |
| other | re-ask; after 5 invalid: deny, reason `no valid answer was given at the approval prompt` |

`a`/`p` offered only when a rule is suggested; else typing them prints `a and p are not offered: <why>` (`level-4 and control actions are approved one call at a time` / `no rule covers these calls` / the ask rule's reason + `; an always rule would not stop it`). Never treat a blank line or pre-typed input as an answer: drain type-ahead first; a pasted block is not an answer (`a pasted block is not an answer`). Escape C0/C1 (not tab), `U+061C, U+200B-200F, U+202A-202E, U+2060-2069, U+FEFF` as `<U+XXXX>` everywhere a request is shown. **Drop** RStudio dialog backend and `?`-only extras; **keep** backends `console`, `none`, `scripted` (tests) and add Jupyter (kernel `input()`).

### 1.7 Denial texts (model-facing, `agent-dispatch.R:842-857`) — keep verbatim

- `Permission denied: <reason>. Explain what you need or choose another approach.` Pre-run refusals append `Nothing in this call ran.`
- With the person's text: `The user declined this call and said: "<text>". This is the user's own instruction: do that instead; any call it needs is approved separately.`
- Abort: reason `the user aborted the run`, then `The run stops here.`
- Nobody to ask (**[rec]** C2: always deny and continue; **drop** `noninteractive_ask="stop"`, status `blocked`): `Permission denied: <why>; no one can approve this action in this run. Choose an approach that needs no approval, or report what you need.` + first 6 lines of the formatted risk.

### 1.8 Mode prompt blocks (`prompt-text.R:125-171`; fix the C12 wording)

- general: `The permission mode, stated in the latest <mode> block, decides what needs the user's approval: plan (read-only), manual (everything not known to be read-only), edits (Python code and changes outside the project) or auto (only critical actions). The harness asks for approval itself; if an action is denied, do not work around it: say what you need and why.`
- plan: `Plan mode is on: read-only. Explore with read and python (peter.grep, peter.find, peter.ls); only code known to be read-only runs, and you may assign only new names, which are discarded. File writes are refused. Use the ask tool when an open choice would change the plan. End your answer with one <proposed_plan> block: goal, numbered steps naming the functions and objects involved, files that will change, and how the result will be checked. Nothing runs until the user approves or switches mode.`
- manual: `Manual mode is on: the user approves each action that changes a file or an object. Group related changes into one call so there is one approval, and say in one line what the call will change.`
- edits: `Edits mode is on: file edits inside the project are applied without asking; code that changes objects, and anything outside the project, still needs approval.`
- auto/yolo: `Auto mode is on: actions run without approval, except critical ones such as deleting the project. Keep going until the task is done; ask only if the request is ambiguous.`
- nobody to ask: `No one can answer questions or approvals in this run, so actions that need approval are refused. State your assumptions instead of asking.`

Never name a tool the run does not have (C10): no "use the ask tool" unless `ask` is declared.

### 1.9 Plan mode flow (`perm-plan.R`)

| Feature | Decision |
|---|---|
| read-only gate + throwaway namespace | keep |
| `<proposed_plan>…</proposed_plan>` from a final answer with no tool calls (last block wins) | keep |
| saved to `<workspace>/plans/YYYY-MM-DD-<slug>.md` (redacted; `-2`,`-3` when taken); `session.plan` | keep |
| menu `Execute the plan?` choices `auto, edits, manual, keep planning`; hint `Execute: [a]uto / [e]dits / [m]anual / [k]eep planning`; only when a person can answer, top-level foreground | keep; then run `Go ahead.` or print `Session <id> is in mode <m>: send Go ahead. to run the plan.` |
| hidden hand-off to the next `peter()` call (address keyed, 1 h, loop detection) | **drop** (**[rec]** gate-03; `session("Go ahead.")` carries the plan) |
| add `edit`/`write` tools to a read-only preset on execute | simplify: declare tools from the start; the gate refuses |

Slug: first non-empty line, strip `goal:`/`plan:`, lowercase, non-alnum runs to `-`, 40 chars, trim `-`, else `plan`.

### 1.10 Secrets (user features; `auth-*.R`, man/gptr_security.Rd "Secrets")

- Keys are held in a private vault; files, logs, errors, questions and model context show `[secret:NAME]`.
- `pyptr.env(path=".env", aliases=None, set_env=True, override=False, quiet=False)`: own dotenv parser (BOM, CRLF, `export`, quotes, multiline, ` #` comments, hyphenated names); register **every** value; export canonical names; return names and fingerprints only; print `VARIABLE #fingerprint` per entry, never a value. Built-in alias `TYPESAFE_API_KEY = (jev-key, JEV_KEY, JEV_API_KEY, TYPESAFE_KEY)`. Keep.
- At session start register secret-looking environment variables and proxy-URL passwords; a **trusted** project's `.env` files are registered (not exported). Keep.
- `pyptr.redact(x, profile="persist")`, profiles `persist, stream, context, code, user_data`. Keep.
- `pyptr.scrub(paths=None, dry_run=True, error=False)`: report `file, secret, count`; with `dry_run=False` rewrite (append-only session files get a `scrub` entry); `error=True` raises when found. Keep (shrink-plan lists report-only as an open product call).
- A key registered after it already reached a live session warns: `NAME was registered after it had reached N live session(s) (M occurrence(s)). What was already sent to a model cannot be withdrawn: rotate the key, and run pyptr.scrub() to find and clean files that captured it.`
- Model-driven setup (setup-plan.md): the model may name only provider/model; never a key, address or consent; a person approves once. `ask` answers are visible to the model: credentials go through `pyptr.login`.

**Dropped options** (one general rule instead): `protect_size` and its policy (asks only in edits/manual, which ask anyway); `critical_guard`, `secret_guard` switches; the computed-`system()` refusal and D-262 (the hook sees the real argv; **[rec]** C7); `unsafe_no_permissions` -> keep one user-only `permissions=False` for disposable sandboxes only if the maintainer wants it (recommend drop: `yolo` exists).

## 2. Mechanism (gptr), what to carry over

### 2.1 Gate order (`agent-dispatch.R:589-775`; spec 6.8.2)

1. Classify the final input once (tool's `risk(input)`, else `python` classifier, else 0 for read-only tools, 2 otherwise). Missing/invalid level or a failing classifier = **3**, never lower (`:868-890`, D-030).
2. Every policy answers `allow|deny|ask|ask_human|modify` or nothing. Combine `deny > ask_human > ask > modify > allow`. A raising policy denies. No mode policy active -> `ask` (fail closed).
3. `modify`: reclassify and re-run once; a second modify -> deny `a policy modified the call twice`.
4. `ask` only: `permission_request` hooks (first decision; a System 1 reviewer plugin may answer). `ask_human` (level 4, secrets, control, first use of a CLI route, egress consent): only a person; a hook's allow is ignored.
5. UI with a person, else deny. A failing dialog or malformed answer is a denial (`console-ui.R:56-75`).
6. UI receives the **redacted** request: `{tool, tool_call_id, input, summary(<=20 code lines), risk, reason, suggested_rule, no_rule, undo_note, session, turn, nested, tier, agent}`; answer `{decision: allow|deny|abort, remember: session|project|None, feedback, reason}`. A remembered rule is **recomputed** from the call; the UI payload is never trusted (`perm-gate.R:185-200`).

Built-in policies (`perm-gate.R`, plugins use the same registry): `mode`, `rules`, `critical_guard`, `secret_guard`, `plan`; they cannot be removed or replaced (IC-53). Safety settings (mode, ui, can_prompt) are **snapshotted at run start**; model code cannot loosen them mid-run.

Control calls from model code (`permissions`, `config`, `trust`, `register`, hooks, `mcp add`, `env`, `setup`, `rewind`, `coach`, `tailor`) need an approval **and** a one-shot token: the approval grants one token per flagged control function; the function consumes it, else raises `PermissionError`: `<fn>() is refused from model code during a run unless a person approves it` (`perm-rules.R:323-335`, `agent-dispatch.R:780-795`). Tokens are cleared when the call ends.

Nested calls (`peter.sh`, `peter.write`, ... inside `python`; `agent-dispatch.R:420-520`): deny and ask rules meet the **actual** input first, whatever its level; then run without a second prompt only if the member's own level is not above the outer call's approved level and it reads no new secret; else full gate. Recorded in `details.nested` (<=20).

### 2.2 Rule matching (`perm-rules.R:24-250`)

- Parse: `^([A-Za-z0-9_.*-]+)(?:\((.*)\))?\Z`; spec empty or `*` = any; `^level\s*<=\s*[0-4]$`; `^(fn|category|sh|sql|secret):(.*)$` (tool must be `py` or `*`; comma lists except `sh`); secret names `^[A-Za-z_][A-Za-z0-9_]*$`; otherwise a path glob (only path tools or `*`, no parentheses or `word:`).
- **deny/ask match when ANY flagged row matches** (level 0 included); **allow matches only when EVERY row of level >=1 is covered** (D-267). `fn:` never matches unflagged read-only functions.
- Allow rules never loosen plan and never pre-approve level 4 / `ask_human`.
- Path glob: `**/` any directories, `**` anything, `*` within a segment, `?` one char, rest literal; anchored `\A...\Z`; a glob without `/` = file name at any depth **inside the project** (prefix `(?![/~])(?:.*/)?`), so `write(notes.md)` never allows `/etc/notes.md`. Match against: relative path inside project, `~/...` in home, `//abs/path` elsewhere. Unparsable stored rules are skipped.
- `sh:` glob: only `*` special; a trailing ` *` also matches the bare command (`( .*)?`); matched against the command as written; case-insensitive on macOS/Windows (D-294). `git -C d push` is not matched by `git push*`.
- Suggested rule (`rule_suggest`, `:194-228`): none for level 4, control, `ask`, dynamic code, shell/SQL mixed with other calls. Path tool: `write(dir/**)` inside project, the file itself at root or outside. All shell rows with one common 2-word head: `py(sh:git push*)`. All SQL: `py(sql:select,...)`. Secret read with names: `py(secret:A,B)`. Else `py(fn:a,b)`; no rows and level<=1: `py(level<=1)`; other tool: its name.

### 2.3 Path classes (`utils-paths.R:447-540`)

Order (first wins): `control, critical, protected, instructions, workspace, temp, outside`; also `url` (`^(https?|ftps?|s3|gs)://`), `wildcard` (`*?`), `unknown`. Classify **both** the lexical path and the symlink-resolved path and take the guarded one; lowercase on macOS/Windows; inside the project, match patterns against the part **below the root** (a project may sit under `.claude/worktrees`). Drive-relative `D:x` = outside.

| Class | Python version |
|---|---|
| control | `.pyptr/settings*.json`, `.pyptr/mcp.json`, `.pyptr/{extensions,plugins,agents}/`, `.pyptr/{system,append_system}.md`, `.git/hooks/`, `.git/config`, `sitecustomize.py`, `usercustomize.py`, `*.pth` in site-packages, `$PYTHONSTARTUP`, `~/.ipython/profile_*/startup/`, pyptr's user config dir (gptr also: `.Rprofile`, `.Renviron`, Makevars) |
| critical | `/`, drive root, home, project root, temp dir itself |
| protected | `.git/`, `.env`, `.env.*`, `*.env`, `.secrets/ .ssh/ .codex/ .claude/ .aws/ .gnupg/`, `.netrc`, `uv.lock`, `poetry.lock` (gptr: `renv.lock`) |
| instructions | `AGENTS.md`, `CLAUDE.md`, `.pyptr/vignette.*`, `.pyptr/{skills,prompts}/` |

Level by class (`perm-classify.R:248-254`):

| op | 4 | 3 | 2 | 1 | 0 |
|---|---|---|---|---|---|
| read | | | url, protected | outside, critical, unknown, wildcard | rest |
| delete | critical, control, protected, outside | rest | | temp | console |
| write | control, critical | outside, protected, instructions, other | workspace | temp | console |

- Delete only: the path is also critical if it is root/home or an ancestor, or a top-level directory; control if it is an ancestor of the config dir (`risk_wipe_class`, `:260-279`).
- A directory **written into** takes the class of a file inside it (**[rec]** C1); a directory written or deleted whole is control if a guarded child would be (`settings.json, config, hooks`).
- `console` = `/dev/null, /dev/stdout, /dev/stderr, /dev/tty, nul, -` (level 0). `$HOME`/`~`/`file://` expanded.
- `write`/`edit` tool risk (`tool-namespace.R:1465-1540`): workspace/temp 2, control/critical 4, else 3; a patch's "Delete File" of a critical/control/protected/outside path is 4. Read tool: workspace/instructions 0, protected/critical/control 2, else 1; search tools capped at 1.
- A failure to resolve home/config must never downgrade a class (NEWS 1.3.0 security fix).

### 2.4 Commands (argv and shell strings)

Data: `inst/extdata/risk-commands.csv` (`command,subcommand,level,category,note`; ~470 rows). **Copy it** and drop R rows. Content rule: read programs (`cat ls grep rg find head tail wc sed awk jq sort git status/log/diff/show/...`) 0; `curl wget http` 2 network (`git clone/fetch/pull/ls-remote/submodule` 2); `git push` 3, `git clean/prune` 3; `env printenv set export` 2 secret; `rm rmdir del unlink` 3 file_delete (critical targets 4); `cp mv tee touch ln chmod` 2 file_write (target class decides), `mkdir` 1; interpreters and build tools 3 process (`--version/--help` read); `<pkg-manager> add|install|remove|update|upgrade|sync|uninstall|ci` 3 install; `sudo/ssh/scp/nc/ftp` 3; `shutdown reboot halt poweroff mkfs fdisk diskutil diskpart format` 4. Unknown program = 3. Wrappers to strip: `time nice nohup command builtin noglob stdbuf exec timeout env sudo doas su xargs`. Shell operators split commands: `; && || & newline ( ` backquote, pipes, redirects (`> >>` = write of target); `cd X &&` changes the directory for later words; `sh -c S`, `find -exec`, `$(...)` are read recursively. **[rec]** gate-01: level by program row only (no per-option allowlists, the 130-line `risk_cmd_reads` goes), plus one rule: a word or option value naming a control file = 4. SQL (`peter.sql`): first keyword: `SELECT VALUES SHOW DESCRIBE EXPLAIN SUMMARIZE TABLE FROM` 0 (`WITH` 0 unless it contains INSERT/UPDATE/DELETE/MERGE; `INTO` -> 2); `INSERT UPDATE DELETE MERGE UPSERT REPLACE` 2; `CREATE TEMP` 1, `CREATE FUNCTION/TRIGGER/EXTENSION` 3, other CREATE 2; anything else 3. No lexer.

### 2.5 Evaluator guard (`eval-guard.R`)

Refused before anything runs, every mode, never asked. R list: `q quit browser debug readline menu select.list file.choose askYesNo edit ... setTimeLimit closeAllConnections`, stdin reads, literal `[secret:` markers. Reason texts (keep shape):
- `Not run: the code calls or refers to <f>(), which would end, pause or hang the user's Python session. Nothing was evaluated.`
- `Not run: the code reads standard input, which would hang the user's Python session. Nothing was evaluated.`
- `Not run: the code contains the marker [secret:NAME]. Read the value with os.environ["NAME"] instead. Nothing was evaluated.` (A `[secret:` that opens no complete marker is refused too.) In the gate's denial drop `Not run: ` and ` Nothing was evaluated.` and append `Nothing in this call ran.` (D-267). Refer only to real references: a bare name `q`/`exit` as data is not a call (plan-1 bug: column `q` refused).

### 2.6 Secrets and redaction

Vault: `id = NAME#sha256(value)[:6]` (+`-n` on collision) -> value; metadata `name, source, active, origin` (credential bound to an origin URL). Names: 1-200 chars, none of `[ ] whitespace " ' \ { }`.

```
secret_name_re      = (API_?KEY|ACCESS_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|PRIVATE_?KEY|COOKIE|(^|_)PAT$|(^|_)KEY$)
nonsecret_suffix_re = (_(FILE|PATH|DIR|HOME|URL|URI|HOST|PORT|USER|USERNAME|MODEL|REGION|LEVEL|SOCK)|(?<!KEY)_ID)$
nonsecret names     = SSH_AUTH_SOCK GPG_AGENT_INFO XAUTHORITY PWD OLDPWD
   (apply to name upper-cased with non-alnum -> _)
marker_re           = \[secret:[^\]\[\s"'\\{}]{1,200}\]
env_name_re         = (?:\$env:|\$\{?|%|\benv:|\bprintenv\s+|environb?\s*\[\s*b?['"]|environb?\.get\s*\(\s*b?['"]|getenv\s*\(\s*['"])([A-Za-z_][A-Za-z0-9_]*)
secret_path_re      = (^|[/\\])([^/\\]*\.env(\.[A-Za-z0-9_-]+)?|\.Renviron|\.netrc|_netrc|\.pgpass|auth\.json|\.credentials\.json|credentials(\.json)?|id_(rsa|dsa|ecdsa|ed25519)|[^/\\]+\.(pem|key|p12|pfx))$|(^|[/\\])(\.ssh|\.aws|\.codex|\.claude|\.gnupg|\.docker|\.kube|gcloud)([/\\]|$)|/proc/(self|[0-9]+)/environ
network programs    = curl wget http https invoke-webrequest iwr nc ncat netcat ssh scp sftp ftp rsync telnet socat aws gsutil gcloud az gh rclone s3cmd mail sendmail mutt
env dumps           = bare env|printenv|set|export -p|declare -p; /proc/*/environ; os.environ used whole (copy, dict(), iteration, print)
```
Guard (asks) = registered-name read, env dump, vault access (pyptr internals), auth.json, serve-<pid>.json, loaded dotenv file (**[rec]** C3 a1+a2; gptr today guards every `.env`). Unregistered secret-looking reads are level 3, no ask. `secret_to_network` = secret source (read, dump, taint, secret passed in a child's `env=`) **and** a network sink (network function, or a process naming a network program) -> level 4, ask_human, yolo included. Names assigned from a secret are **tainted** and remembered across calls of the session (`perm-gate.R:213-220`). If the secret scan itself fails on parsable code: level 4 (D-295).

Value forms redacted (`secret_variants`, `auth-secrets.R:125`): value; URL-encoded (reserved too); JSON-escaped; and if len>=12, for o in 0,1,2: `b64("A"*o + v)` with first 4 chars dropped when o>0 and last 4 dropped, plus its `-_` form; LF form of CRLF values. Keep forms >= 8 chars (`redact_min_chars`). Replace longest first; never replace inside an already complete **known** marker.

Pattern rules (profiles: all = stream, code, context, persist; "text" = context, persist), each with a literal anchor for a fast pre-check; replacement `[secret:<marker>]` (copy verbatim; fine in Python `re`):

```
# name [anchors] (marker if not the name; replacement if not [secret:marker]), then the pattern
private-key  [PRIVATE KEY]
  -----BEGIN[ A-Z0-9_-]{0,100}PRIVATE KEY(?: BLOCK)?-----[\s\S]*?-----END[ A-Z0-9_-]{0,100}PRIVATE KEY(?: BLOCK)?-----
anthropic-key  [sk-ant-]
  (?<![A-Za-z0-9_-])sk-ant-[a-z]{2,8}[0-9]{2}-[A-Za-z0-9_-]{16,}
openai-key (api-key)  [sk-]
  (?<![A-Za-z0-9_-])sk-(?:proj-|svcacct-|admin-|or-v1-)?[A-Za-z0-9_-]{20,}
google-api-key  [AIza]
  (?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])
github-token  [ghp_ gho_ ghu_ ghs_ ghr_ github_pat_]
  (?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})
slack-token  [xox xapp-]
  (?<![A-Za-z0-9])(?:xox[abpers]-[A-Za-z0-9-]{10,}|xapp-[0-9]-[A-Za-z0-9-]{10,})
huggingface-token (hf-token)  [hf_]
  (?<![A-Za-z0-9_])hf_[A-Za-z0-9]{30,}
aws-access-key  [AKIA ASIA]
  (?<![A-Z0-9])(?:AKIA|ASIA)[A-Z2-7]{16}(?![A-Z0-9])
jwt  [eyJ]
  (?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*
auth-header, repl \1[secret:auth-header]  [Bearer bearer BEARER Basic BASIC]
  (\b(?:[Bb]earer|BEARER|Basic|BASIC)[ \t]+)(?:(?=[A-Za-z._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{16,}|[A-Za-z0-9._~+/=-]+\[secret:[^\]]+\][A-Za-z0-9._~+/=-]*|\[secret:[^\]]+\][A-Za-z0-9._~+/=-]+)
url-password, repl \1[secret:url-password]\2  [://]
  (\b[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@\[]+:)[^/\s@\[]{3,}(@)
named-secret (text only), repl \1\2\3[secret:\1]  [KEY TOKEN SECRET PASSW PASSPHRASE CREDENTIAL]
  (?<![A-Za-z0-9_])([A-Z][A-Z0-9_]*(?:API_?KEY|ACCESS_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASSPHRASE|CREDENTIALS?|PRIVATE_?KEY)[A-Z0-9_]*)([ \t]*[=:][ \t]*|[ \t]{2,})(["']?)(?=[A-Za-z._~+/=-]*[0-9])([A-Za-z0-9._~+/=-]{12,})
```

Third-party notice: rule shapes are gitleaks-derived (MIT). `user_data` = values only. `code` = first rewrite string literals equal to a registered value to `os.environ["NAME"]` (use `ast` positions; only env-name-like NAMEs). Structural redaction of dicts: keys matching `(?:^|[-_])(api[-_]?key|secret|token|password|passwd|credential|authorization|cookie)(?:$|[-_])` (split camelCase first) are blanked `[secret:<key>]`. Never modify opaque replay fields (`signature`, `thought_signature`, `encrypted_content`, redacted-thinking `data`, image `data`) but do redact same-named keys in tool inputs/outputs/headers/env. Non-UTF-8: match bytewise, never raise.

Streaming (`auth-redact.R:410-540`): hold back from the earliest of: trailing token run `[A-Za-z0-9._~+/=-]+$`; a preceding `Bearer|Basic|UPPER_NAME[:=]` (look back 64); `scheme://user...` tail; partial PEM header; unterminated PEM; a prefix of a literal containing non-token chars or of a marker; a rule match that crosses the cut. Emit redacted text with the previous raw char as look-behind context. Cap 4096 held chars: beyond it **fail closed** (raise, emit nothing more; D-010).

Child environments (`auth-childenv.R`): MCP servers and workers get an allowlist (`PATH HOME LOGNAME SHELL TERM USER TMPDIR`, locale, proxy, CA and XDG vars; Windows equivalents); CLI routes inherit but drop secret-named or secret-containing variables and billing variables (`ANTHROPIC_API_KEY`, ... with a notice). `peter.sh(env=)` is the only explicit hand-over and is gated.

Sinks to redact (same function everywhere): session jsonl, notebook, caches, spill files, wire logs, child output, console under-call output, errors, permission requests, System 1 question and inputs (D-174), MCP results. After each `python` call register new secret-looking env vars **before** formatting its output (D-174).

## 3. Python version

### 3.1 What disappears

`eval_guard`'s walker subtleties, the 1,800-row R function table, working-directory tracking, path folding, literal scan, per-option allowlists, Python-code lexing (`risk_python`), one-shot knit/RStudio/dialog paths, computed-command refusal, `protect_size`, plan hand-off, blocked-run machinery. The audit hook gives real paths and argv.

### 3.2 Modules and signatures (`gate.py`, `redact.py`)

```python
Mode = Literal["plan", "manual", "edits", "auto", "yolo"]

@dataclass(frozen=True)
class Op:            # one flagged operation, from the ast pass or the audit hook
    category: str    # read file_write file_delete object_write network process install dynamic secret control session critical interactive
    level: int
    fn: str          # "os.remove", "sh", "pandas.DataFrame.to_csv"
    target: str = "" # path, argv line, host
    path_class: str | None = None

@dataclass(frozen=True)
class Risk:  level: int; ops: tuple[Op, ...]; assigned: frozenset[str]; secrets: frozenset[str]

def path_class(path: str | bytes | os.PathLike, root: Path, op: str = "read") -> str
def command_ops(argv: Sequence[str] | str, cwd: Path, root: Path) -> list[Op]
def risk(code: str, ns: Mapping | None = None, root: Path | None = None) -> Risk   # pure ast
def decide(tool: str, input: dict, risk: Risk, g: "Grant") -> Decision             # mode table + rules

@contextmanager
def watch(grant: Grant) -> Iterator[Report]   # arms the hook on this thread for one call
@contextmanager
def trusted() -> Iterator[None]               # pyptr's own writes/network: not gated

class Denied(BaseException): ...              # so `except Exception` cannot swallow it
def permissions(allow=None, ask=None, deny=None, remove=None, scope="session") -> Rules
def redact(x, profile="persist"); def scrub(paths=None, dry_run=True, error=False)
class Redactor:  def push(self, chunk: str) -> str; def flush(self) -> str
```
Policies for plugins: `@pyptr.hook("permission_request")` and a `policy(call, ctx) -> Decision | None` record; built-ins not removable. `Grant` = `{mode, rules, root, temp, approved_level, approved_ops, secrets, ask_cb, created: set[Path]}`, snapshotted at run start.

### 3.3 Sequence for a `python` call

1. `ast.parse` + `risk()`. Hard refusals (2.5) -> deny. Plan/manual/edits, deny rules, ask rules, literal level-4: decide **before** running (so no half-run); approval puts the listed ops and level into the grant.
2. Run inside `watch(grant)`. Each audit event -> `Op` -> if covered by grant/mode/rules: continue; else ask on the spot (same prompt, call line + the real path/argv) or raise `Denied`. A denied (category, target) stays denied for the call without re-asking.
3. After the call, any denial is reported in the tool result even if the code caught `BaseException`; say that earlier statements did run. `auto` therefore asks only when 3a-3e happen; `manual` asks once up front.

### 3.4 Audit hook rules (verified on 3.11, 3.13, 3.15 on macOS)

- Install once, lazily, at first run (import has no side effect). It cannot be removed: first line returns when no frame is active. Use a thread-local re-entrancy flag (the gate's own file reads and the prompt fire events).
- Active for the calling thread **and** threads started during the call (snapshot `threading.enumerate()` idents at entry; anything else not in the snapshot and not a pyptr thread counts). `threading.local` alone misses agent-spawned threads. `os.fork`ed children must deny without prompting (`os.register_at_fork`).
- Raising in the hook stops the operation (tested: file survives `os.remove`).
- `open` args `(path, mode, flags)`: write if `flags & (O_WRONLY|O_RDWR|O_APPEND|O_CREAT|O_TRUNC)` (`os.open` gives `mode=None`); `path` may be an int fd (skip) or bytes. Exempt `__pycache__/*.pyc`; treat user cache dirs (`~/.cache`, `~/Library/Caches`, `$XDG_CACHE_HOME`, `~/.matplotlib`) as temp, or libraries prompt.
- Ignore reads except guarded secret files (imports would flood).
- `os.remove/rmdir/rename/...` carry a `dir_fd` (-1 = none). `shutil.rmtree` emits its own event first, then `os.remove('f', 4)` relative to fds: judge `shutil.rmtree` and resolve other `dir_fd`s (`fcntl.F_GETPATH` on macOS, `/proc/self/fd` on Linux).
- Keep a `created` set (opens of non-existing paths, mkdir): deleting those is at most level 3.
- Record the pre-image for undo at the same event (D9).

### 3.5 Policy -> audit event or static ast (the required list)

| Policy item | Run time (audit event) | Static `ast` only |
|---|---|---|
| file write | `open` (flags), `os.truncate`, `os.chmod/chown/utime/chflags`, `os.link/symlink`, `os.mkdir`, `shutil.copyfile/copytree/move/make_archive/unpack_archive`, `tempfile.mkstemp/mkdtemp`, `sqlite3.connect` (path only) | writes inside C/Rust libs: pyarrow parquet, polars, duckdb, h5py, sqlite statements: flag `to_parquet/write_parquet/sink_*/h5py.File/duckdb.connect` with their path |
| delete | `os.remove` (also unlink), `os.rmdir`, `shutil.rmtree`, `os.rename` (source of a move/replace) | same libs' deletes |
| process | `subprocess.Popen` (executable, argv, cwd, env), `os.system`, `os.posix_spawn`, `os.exec`, `os.fork`, `os.spawn`/`os.startfile` (Windows), `webbrowser.open`, `_posixsubprocess.fork_exec` (ignore, duplicate) | what the child then does |
| network | `socket.connect`, `socket.sendto`, `socket.sendmsg`, `socket.bind` (server), `socket.getaddrinfo`, `urllib.Request`, `http.client.connect`, `ftplib.*`, `smtplib.*` | send over an already open connection |
| secret file read | `open` path against secret rules | |
| env dump / secret env read | **none** (`os.getenv`, `os.environ` reads are silent) | required: `os.environ[...]`, `.get`, `getenv`, `dict(os.environ)`, `.copy()`, iteration |
| env write (control vars) | `os.putenv`, `os.unsetenv` | |
| secret to network | connect event + grant's "secret was read" flag | source/sink flow, taint |
| chdir out | `os.chdir` (real path) | |
| quit | `os.kill`, `os.killpg`, `os.exec`, `signal.pthread_kill` | `exit quit sys.exit os._exit os.abort signal.raise_signal raise SystemExit` (**no events**) |
| stdin / pause | `builtins.input`, `builtins.input/result`, `builtins.breakpoint`, `open('/dev/tty')` | `sys.stdin.*`, `pdb`, `getpass` |
| dynamic / escape | `ctypes.dlopen/dlsym/call_function`, `sys.addaudithook`, `sys.settrace/setprofile`, `gc.get_objects`, `pickle.find_class`, `import` | `eval exec compile getattr(__builtins__)` -> category dynamic, level 3 |
| namespace: rebind, in-place mutation, clear all | **none** (`setattr`/item writes unaudited for normal objects) | assignment targets, subscript/attribute assignment, augmented assign, `del`, mutating methods (`append extend update pop remove clear sort reverse insert setdefault add discard`, `inplace=True`), `globals().clear()` |
| pyptr config changes | only if they write a file | names of control functions + one-shot token inside the function |

### 3.6 Limits to document

Not a sandbox. Invisible: C/Rust extension I/O, child processes' own actions (incl. `multiprocessing` workers), code reaching the OS through ctypes after `dlopen`, data sent on an existing socket, deliberate tampering with pyptr's in-process state. CLI routes (Claude Code, Codex): their own shell bypasses the gate (C8): disable it (`--disable shell_tool`, read-only sandbox) so `python/edit/write` are the only executors.

### 3.7 Read-only list for manual and plan (keep it short and in the docs)

Syntax, literals, comprehensions, indexing, attribute reads; `import`; builtins `len max min sum sorted reversed enumerate zip range list dict set tuple str int float bool round abs any all isinstance type dir repr format print hasattr getattr(literal) id hash iter next map filter help`; common non-mutating methods (`head tail describe info mean median groupby agg value_counts unique nunique shape dtypes columns items keys values get split join strip count index startswith`); `open(..., "r")`, `Path.read_text/exists/glob/iterdir`, `os.listdir/path.*/getcwd`, `pandas.read_*` of local project paths, `peter.read/grep/find/ls/describe/help` and `peter.sh` with a level-0 argv. Everything else = unknown call, level 1. Plan additionally: every assignment target is a new name, run in `dict(ns)` (discarded), and the hook refuses all writes, deletes, processes, network and chdir.

### 3.8 Idle gate (MCP serve, background)

No run or no one to ask (`mcp-server.R:190-218`): run the policies; anything not `allow` is denied, reason `<reason>; nobody can approve it while pyptr serves requests in the background. Run it yourself if you want it.` (non-person tier adds `or to allow it with pyptr.permissions(allow=...)`), plus a console notice. `/mcp serve` uses the chat's current mode (D-335). Plan-mode serve runs read-only code in a throwaway namespace (D-351). Served calls bind the final risk (D-358).

## 4. Lessons (rules a new implementation must keep)

1. Errors never lower a gate: unreadable risk = 3; failed secret scan = 4; bad UI answer = deny; no mode = ask (D-030, D-295; HOME warning downgraded every path in 1.0-1.2).
2. The docs, prompt and refusal texts must state exactly what the code does (C1, C5, C12); refusal texts name only tools that exist (C10); one gate for one operation, whatever its spelling or route (C3, C6, C11).
3. Do not punish the transparent form while the opaque one passes (C4): decide on the real operation (audit hook).
4. Writing into a directory is classed by the files, not as "writing the directory" (C1: `unzip` in project root asked even in yolo).
5. False positives cost more than they guard: a column named `q`; `git commit -m 'rm -rf ~'`; argument-free config reads needing approval (C13, M2, plan-1 fix).
6. Unattended: deny with a reason and let the model choose another route; do not kill the run (C2).
7. Classify once per final input; reclassify after any hook or policy changes the input (D-358/359).
8. Never suggest a rule for dynamic code or a mixed command; offer `a`/`p` only with a rule (D-159, D-222).
9. Deny/ask match any part, allow must cover all (D-267).
10. Never ask a person to approve code that cannot run (D-269).
11. Redact before every sink, including System 1 egress and keys set during the same call (D-174); streaming fails closed (D-010); never alter provider signatures.
12. Re-runs of model code (loops, goal) are gated as the model's code (D-422).
13. Keep the gate cheap and small: gptr's classifier reached 2,700 lines and was cut; the target is a rule list.

## 5. Tests worth porting (offline; `scripted` UI; tmp project with `monkeypatch` HOME)

Paths and levels
- `path_class`: `.pyptr/settings.json`, `.git/config` -> control; `.git/x`, `.env`, `prod.env`, `~/.ssh/id_rsa`, `uv.lock` -> protected; `x.env.csv` -> workspace; `AGENTS.md` -> instructions; `.`/`~`/`/` -> critical; `/tmp/x` (when not the temp dir) -> outside; symlink inside project to outside -> the guarded class of the target.
- With HOME pointing at a missing folder the classes are unchanged.
- Writing into project root is level 2; `rmtree(".")`, `rmtree("~")`, `rm -rf .` are 4; delete in project 3; temp 1.

Modes (auto unless said)
- write `out.csv` in project: allow; `os.remove("/tmp/elsewhere")`: ask; same file created earlier in the run: allow.
- `p = os.path.join("..","x"); os.remove(p)`: asks with the real path (runtime).
- `shutil.rmtree("build")` allow in auto; manual asks before running; edits asks.
- `subprocess.run(["rm","-rf", str(Path.home())])`: ask_human in auto and yolo; `git status` manual allow; `git push` manual ask; computed command allowed in auto and seen by `sh:` deny.
- yolo: write `.pyptr/settings.json` allow; delete `.env` ask; permissions change from model code allowed.
- plan: `x = df.head()` (new x) allow and `x` absent afterwards; `df = df.head()` deny; `df["a"] = 1` deny; `open("f","w")` deny; `write` tool deny with `plan mode is read-only: describe this change in your plan instead of performing it`; nothing is ever asked.
- edits: `write` in project allow, outside ask; `os.mkdir("d")` via python ask.
- no one to answer + level 4: result is the denial text, run continues.
- `exit()`, `os._exit(0)`, `input()`, `sys.stdin.read()`: refused in every mode, no question; `df.q` / column `"q"` / a variable named `q` not refused.

Hook
- `try: os.remove(x) except Exception: pass` still blocked, and the result reports it.
- a thread started by agent code is gated; pyptr's session writes and provider calls are not; after the call the hook is inert (user code is never asked).
- denied `os.remove` leaves the file; second identical attempt is not re-asked.

Rules
- deny `py(sh:cat *)` blocks `peter.sh("cat notes.txt")`, `subprocess.run(["cat","f"])` and a computed command.
- allow `write(notes.md)` allows `./notes.md`, `sub/notes.md`, not `/etc/notes.md`; `write(results/**)`.
- allow `py(fn:os.remove)` does not cover a call that also runs a process; never covers level 4.
- ask rule beats allow rule, question offers no `a`; deny beats all; yolo still honours deny.
- invalid rule raises without echoing it; untrusted `.pyptr/settings.json` allow rules ignored, deny applied.
- suggested rules: `git push origin main` -> `py(sh:git push*)`; write `results/a.csv` -> `write(results/**)`; level 4 -> none.

UI
- answers `y`, `a` (rule stored, second identical call not asked), `n use pathlib` (model sees the "declined and said" text), `?` then `y`, five junk answers -> deny, Ctrl-C -> abort; control chars shown as `<U+202E>`.

Secrets
- `pyptr.env` file `jev-key=example-not-a-real-key-123` registers `TYPESAFE_API_KEY`; report has no value.
- `redact("Authorization: Bearer abcdef0123456789abcdef")` -> `Authorization: Bearer [secret:auth-header]`; `postgres://analyst:hunter2x@db.example.test/prod` -> password replaced; `TOKEN_PATH`, `AWS_REGION` not secret.
- URL-encoded, JSON-escaped and base64 (all three offsets) forms of a registered value are redacted; idempotent.
- streaming: any split of a text containing a key yields the same output as whole-text redaction; over-cap raises and emits no prefix.
- `os.environ["MY_API_KEY"]` in auto asks; `py(secret:MY_API_KEY)` allows; `dict(os.environ)` asks; secret read then `httpx.post` asks even in yolo and across two calls (taint).
- a key set and printed in one call never appears in the result.
- code profile: `k = "<value>"` recorded as `k = os.environ["NAME"]`.

Plan
- final answer with `<proposed_plan>` writes `plans/<date>-<slug>.md`, sets `session.plan`, offers the menu once; "keep planning" leaves mode; choosing `edits` sets the mode.

## Estimated size

`gate.py` about 750 lines (policy and rules 220, paths 100, commands 130, ast pass 180, hook 120), `redact.py` about 280, approval view and plan capture about 130 (in console/session). Total about 1,150 code lines, against gptr's ~6,500 for the same files.
