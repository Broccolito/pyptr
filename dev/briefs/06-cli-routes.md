# Port brief 06: Claude Code and Codex subscription routes

Two providers that drive the user's own `claude` or `codex` CLI, so a Claude or ChatGPT plan can run Peter without an API key.
The CLI runs the model loop; pyptr supplies the system prompt, the history, the tools (over MCP) and the gate, and turns the
CLI's event stream into pyptr events. File references are under `gptr/R/` unless a path is given.

Verified on this machine on 2026-12-28 with claude 2.1.337 and codex 0.177.4, with no prompt sent (no model call):
- The claude argv of section 2.2 is accepted; `initialize`, `get_settings` and the `sdk` MCP handshake
  (`initialize` with protocolVersion `2025-11-25`, `notifications/initialized`, `tools/list`) work as written.
- `codex app-server` answers `initialize`, `model/list`, `config/read`. `codex features list` honours `--disable` and `-c`.
- `codex app-server` connects to a localhost streamable-HTTP MCP server with a bearer token from an environment variable and
  lists its tools (protocolVersion `2025-06-18`). A model-driven tool call over that transport is NOT yet verified.

## 1. What the user sees

### 1.1 Names and use

| Item | Exact behaviour | Decision |
|---|---|---|
| `model="claude-cli"`, `"claude-cli/<id>"`, alias `claude_code` | Claude Code route. A provider named alone means `<provider>/default` (cli-common.R:1446) | keep |
| `model="codex"`, `"codex/<id>"`, alias `codex-cli` | Codex route | keep |
| `<route>/default` | The model the user's CLI starts with (claude `get_settings` `applied.model`; codex config `model`, else the `isDefault` model). Unknown: pass no model flag, the CLI chooses, no notice | keep |
| Unlisted id | Passed as written, once per id: `The <cli> CLI does not list the model <id>; gptr passes it to <cli> --model\|-m <id> as written.` (or `The model <id> is not checked against the <cli> CLI's list; ...`) (cli-common.R:567) | keep |
| Fallback default | No API key and no configured model: `claude-cli/default` if that CLI is found, else `codex/default` (catalog-models.R:945-960) | keep |
| `/model` on a CLI route | Prints `The <provider> route lists (any other id: /model <provider>/<id>):` then rows; shows `claude-cli/default (claude-opus-5-5)` in `/model`, `/status`, banner (console-commands.R:258-295) | keep |
| Thinking level | gptr passes none; with `--setting-sources ""`/`--ignore-user-config` the user's effort is lost | improve: `--effort <level>` / `-c model_reasoning_effort="<level>"` when `thinking=` is set |
| Sub-agents | A CLI model always uses a `cli` backend (its own child process) | keep (each sub-agent = own child, D16 threads) |
| Images | claude: input images sent as base64 blocks. codex: none (`[image omitted]`). Tool-result images reach the model through MCP | keep; codex could add `-i FILE` (drop for now) |
| `returns=` | claude: instruction appended to the user line (section 2.2); codex run: no native schema, pyptr validates the reply | keep |

### 1.2 Login, setup, status

- Nothing to configure. `setup("claude-cli"|"codex")` only checks sign-in and names the command: `claude auth login`,
  `codex login` (progress/setup-plan.md table). Peter never reads or stores CLI credentials.
- Login check (cli-common.R:251): run `<cli> --help` (codex: `login --help`) and only if it lists the `auth` / `status`
  command run `claude auth status` / `codex login status`, closed stdin, 3 s each. Result is exactly `signed in`,
  `not signed in` or `unknown`; raw output is never shown (it holds account data).
  claude: JSON; `loggedIn` true and exit 0 = signed in; false and exit 1 = not signed in.
  codex: a line starting `Logged in using ` and exit 0; a line `Not logged in` and exit 1. Anything else = unknown.
  Unknown never means signed out. Signed in may be an API-key login, so it does not prove subscription billing.
- Provider listing (`providers()`) starts no process unless `check=True` or `check_login=True`; columns: status
  (`ready`, `found`, `not found`, `outdated`, `bare by default`, `missing exec flags`, `help unreadable`,
  `version unreadable`, `shim refused`), path, version, default model, plan (rate-limit record).
- First run with no default model (console-repl.R:1270-1345): menu `Welcome to Peter.\nChoose a default model provider.`
  with `Codex CLI`, `Claude Code CLI`, `Manual setup (API or Ollama)`, `Cancel and return to R`; saves `<provider>/default`
  in user settings. In pyptr this is D21's one `setup()`: keep the rows, drop the separate chooser.

### 1.3 One-time notices (verbatim, rename gptr to pyptr; cli-common.R:418)

- claude: `The claude-cli route is experimental: gptr drives your own claude CLI with your own sign-in and is intended for your Claude plan. Check your CLI account and billing; login status alone does not establish subscription access. Anthropic's terms apply. gptr never reads or stores Claude credentials.`
- codex: `The codex route uses your own Codex CLI and its active authentication. A signed-in status can include an API-key login and does not establish subscription billing. Check your CLI account and billing. Codex runs its own shell inside its sandbox, and each turn adds about 19-38K input tokens of Codex's own instructions.`
  (drop the shell sentence if 4.3 is adopted).
- Billing variables removed (auth-childenv.R:236-242): `Removed <NAMES> from the environment the <claude|codex> CLI runs in, not from R's: these variables switch it to API billing or to another account.`

### 1.4 Errors (all `PyptrError` subclasses)

| Class | When | Message core |
|---|---|---|
| `CliMissing` | not found, bad explicit path, batch shim | `The <cli> CLI was not found on PATH or in the usual install locations. <hint> Or set options(...)`; shim: `gptr does not run <path>: cmd.exe re-parses the arguments of a .cmd or .bat shim, and gptr runs only native executables. <hint>` |
| `CliVersion` | claude < 2.0.0, unreadable version/help, missing exec flags | names found and required |
| `Billing` | claude init `apiKeySource` not `none` | `The claude CLI reported apiKeySource <src>: this turn would be billed to an API key instead of your Claude plan, so gptr stopped it. Remove the key from the claude CLI's own settings, or use the anthropic provider for API billing.` |
| `PlanLimit(reason="limit"|"overage", resets_at)` | plan limit; never retried | `The claude CLI ended the turn: it reached a usage limit of your Claude plan: ...` |
| `MaxTurns`, `BudgetCost`, `Auth`, `RateLimit`, `Overloaded`, `Provider`, `Timeout`, `Aborted` | section 2.4/2.6 | `The claude CLI ended the turn: <what>[: <details>].` / `Codex reported an error: <why>` |

Install hints (cli-common.R:32):
- claude: `Install the native claude CLI (macOS and Linux: curl -fsSL https://claude.ai/install.sh | bash; Windows PowerShell: irm https://claude.ai/install.ps1 | iex), then run `claude` once to sign in.`
- codex: `Install the Codex CLI (brew install --cask codex, or npm install -g @openai/codex; Windows PowerShell: irm https://chatgpt.com/codex/install.ps1 | iex), then run `codex login`.`

### 1.5 Options

| gptr option | Default | pyptr |
|---|---|---|
| `gptr.cli_path` `list(claude=, codex=)`; element may be command + prefix args (tests use this) | none | keep as setting `cli_path`; other keys or a directory is an error |
| `gptr.cli_turn_timeout` | 3600 s | keep `cli_turn_timeout` |
| `gptr.max_turns` (codex tool-step cap when no budget) | 50 | keep |
| mode, `budget=` | session | section 2.5 |

## 2. Mechanism

### 2.1 Discovery and probes (cli-common.R:54-415)

1. Order: explicit `cli_path`, then every PATH directory, then known locations. Windows: all native `.exe` anywhere on PATH
   beat shims. Unix: must be executable.
   Unix known: `~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`, `~/.npm-global/bin`, claude also `~/.claude/local`.
   (IDEs and Jupyter started from the macOS dock do not source shell profiles.)
   Windows known: `~\.local\bin`, `%LOCALAPPDATA%\Microsoft\WinGet\Links`, `%APPDATA%\npm`.
2. A `.cmd`/`.bat` claude is refused. A codex `.cmd` npm shim resolves to the vendored exe:
   `<dir>/node_modules/@openai/[codex/node_modules/@openai/]codex-win32-{x64|arm64}/vendor/{x86_64|aarch64}-pc-windows-msvc/bin/codex.exe`.
3. `--version`: first `\d+\.\d+\.\d+`. claude minimum `2.0.0`; codex none. A failed or timed-out run (30 s) is an error and
   is not cached. Cache key = command words + executable mtime, so an update re-probes.
4. Help probe. claude `--help`: if a line naming `--bare` also says "default" and `-p`/`--print`/"print mode" (and not
   "future"/"will become"), `-p` is bare by default (bare never reads the plan login): pass `--no-bare` if the help lists it,
   else refuse. Never pass `--bare`. codex `exec --help`: must list `--json`, `--ignore-user-config`,
   `--skip-git-repo-check`; a `resume` subcommand line enables resume.

### 2.2 Claude route (cli-claude.R)

One long-lived child per session. argv after the executable, in this order (cli-claude.R:84):

```
-p --input-format stream-json --output-format stream-json --verbose --include-partial-messages
--tools "" --strict-mcp-config --setting-sources "" --disable-slash-commands
--mcp-config '{"mcpServers":{"gptr":{"type":"sdk","name":"gptr"}}}'     (gptr writes a file; inline JSON also works)
--permission-prompt-tool stdio --permission-mode default
--allowedTools mcp__gptr__*
--system-prompt-file <file>  [--model <id>]  [--max-turns N] [--max-budget-usd X]  [--no-bare]  [--resume <session_id>]
```

- Server name `gptr` -> `pyptr`; tools are then `mcp__pyptr__python`, `mcp__pyptr__read`, ...
- `--max-turns` = floor(remaining turns), at least 1; `--max-budget-usd` = remaining cost rounded to 4 decimals, at least
  0.01; plain decimal text. No budget, no flag (pyptr D15: the usual case).
- The system file holds the session's frozen system text; it must be identical on every resume.
- cwd = `os.getcwd()`. Environment: section 2.7.
- 2.1.337 `--help` lists `--permission-mode` choices `acceptEdits, auto, bypassPermissions, manual, dontAsk, plan` and
  neither `default`, `--max-turns` nor `--permission-prompt-tool`; all three are still accepted (verified). Re-check on upgrades.

stdin (one JSON object per line):
```
{"type":"control_request","request_id":"req_1_<8hex>","request":{"subtype":"initialize","hooks":null}}   (new child, first)
{"type":"user","message":{"role":"user","content":[<blocks>]},"parent_tool_use_id":null,"session_id":""} (one per turn)
```
Blocks: `{"type":"text","text":...}` or `{"type":"image","source":{"type":"base64","media_type":"image/png","data":...}}`.
Never send an empty or whitespace-only text block; no block at all becomes `(no new input)`.
`returns` adds a last text block: `When your work is complete, reply with only a JSON value that matches this JSON Schema, with no other text and no code fence: <schema json>` (provider-anthropic.R:895).

stdout line types:

| type | Handling |
|---|---|
| `system` subtype `init` | keep `session_id` (for `--resume`) and `model`; `apiKeySource` other than `"none"` -> kill child, `Billing` |
| `system` other (`status`, `thinking_tokens`, `hook_started`) | ignore |
| `stream_event` | `event` is a raw Anthropic SSE object: feed the Anthropic adapter's parser, one parser per `message_start`. Forward only text and thinking (tool_use blocks ran over MCP); re-index blocks across messages; ignore lines with `parent_tool_use_id` set |
| `assistant`, `user` | ignore (duplicates of the stream) |
| `rate_limit_event` | `rate_limit_info`: `status` (`allowed`/`rejected`), `rateLimitType` (`five_hour`,`seven_day`), `resetsAt` (epoch), `unifiedWindows.{five_hour,seven_day}.utilization`, `isUsingOverage`, `overageStatus`, `errorCode`. Informational: a bad field reads as None, never fails the turn |
| `control_request` | answer (below) |
| `control_response` | only used for the interrupt ack |
| `result` | ends the turn (below) |

Control requests from the CLI. Reply shape:
```
{"type":"control_response","response":{"subtype":"success","request_id":"<id>","response":{...}}}
{"type":"control_response","response":{"subtype":"error","request_id":"<id>","error":"<text>"}}
```
- `mcp_message` (`server_name`, `message` = JSON-RPC): reply `response = {"mcp_response": <JSON-RPC response>}`. A
  notification (no `id`) gets `{"jsonrpc":"2.0","result":{}}`. Unknown server: JSON-RPC error -32601 `Server not found`.
  `initialize` and `tools/list` arrive before the first user message, and before the CLI answers the client's own
  `initialize`, so always service control requests while waiting.
- `can_use_tool` (`tool_name`, `input`, `tool_use_id`): `mcp__pyptr__*` -> `{"behavior":"allow","updatedInput":input}`
  (gated once, inside `tools/call`); anything else -> run the gate, `{"behavior":"deny","message":...}` or allow.
- Any other subtype: error `Unsupported control request subtype: <x>`.

`result` line:
```
{"type":"result","subtype":"success","is_error":false,"result":"<final text>","stop_reason":"end_turn","session_id":..,
 "num_turns":2,"total_cost_usd":0.0012,"usage":{"input_tokens","output_tokens","cache_read_input_tokens",
 "cache_creation_input_tokens","cache_creation":{"ephemeral_5m_input_tokens","ephemeral_1h_input_tokens"},
 "output_tokens_details":{"thinking_tokens"}},"terminal_reason":"completed","errors":[..],"api_error_status":429,
 "permission_denials":[..]}
```
- If no text block was streamed, emit `result` as the text.
- Stop reason: `max_tokens`->length, `refusal`->refusal, `pause_turn`->pause, else stop.
- Failed = `is_error` true or `subtype` != `success` (a `success` subtype with `is_error` is a failure). `terminal_reason`
  starting `aborted` = aborted.
- Error class order (cli-claude.R:606-655): aborted; plan limit; subtype `error_max_turns` -> MaxTurns;
  `error_max_budget_usd` -> BudgetCost; status 401/403 Auth; 429 RateLimit; >=500 Overloaded; else Provider. Detail =
  `errors`, else `result` text. `No conversation found` in detail: forget the session id.
- Plan limit (cli-claude.R:592; agent-run.R:192): a `rejected` rate_limit_event in this turn, or text matching
  `hit (?:the session|your(?! rate)[^\n]{0,40}?) limit\b` (ignore case); reset time from the event, else
  `resets? (?:at )?([^\n]+)`.
- Cost: `total_cost_usd` is the CLI session's running total, also across `--resume`. Turn cost = increase since the last
  result; a smaller value counts whole; reset the baseline only when a fresh (non-resumed) CLI session starts. It is a
  plan-equivalent estimate. Missing counts are None, never 0. A bare `cache_creation_input_tokens` = 5-minute writes.
- Usage records carry `route="plan-cli"`.

Child reuse: reuse while alive and the model is the same; a child with budget flags only within one top-level call (flags are
fixed at launch), then restart with `--resume`. A successful turn leaves stdin open.

### 2.3 Codex route (cli-codex.R)

One `codex exec` per turn; prompt on stdin, then close stdin. argv (cli-codex.R:217):

```
new:    exec --json --ignore-user-config --skip-git-repo-check [-m <id>] <route -c> -C <cwd> <mcp -c> --sandbox <mode> -
resume: exec resume <thread_id> --json --ignore-user-config --skip-git-repo-check [-m <id>] <route -c> <mcp -c>
        -c sandbox_mode=<mode> -                      (resume rejects -s and -C)
```

MCP server overrides, gptr (stdio relay):
`-c mcp_servers.gptr.command="<Rscript>" -c mcp_servers.gptr.args=[...] -c mcp_servers.gptr.default_tools_approval_mode="approve"
-c mcp_servers.gptr.required=true -c mcp_servers.gptr.startup_timeout_sec=60 -c mcp_servers.gptr.tool_timeout_sec=3600`.
pyptr: replace `command`/`args` by `mcp_servers.pyptr.url="http://127.0.0.1:<port>/mcp"` and
`mcp_servers.pyptr.bearer_token_env_var="PYPTR_MCP_TOKEN"` (token set only in the child's env). Keep the other four.
`approve` is needed because exec has no one to answer Codex's prompt; pyptr's gate is the authority.

`--ignore-user-config` drops the user's `config.toml`, so re-pass their model provider (cli-codex.R:145): `-c` for
`model_provider`, `openai_base_url`, `model_catalog_json`, and `model_providers={"<id>"={...}}` as one inline TOML table (the id
is quoted in the value because Codex splits override keys at dots). Only these keys of the table may go on a command line:
`name base_url env_key env_key_instructions env_http_headers wire_api requires_openai_auth request_max_retries
stream_max_retries stream_idle_timeout_ms supports_websockets supports_standalone_web_search model_catalog_url capabilities`;
also drop any value with a URL holding `user:password@`. Tell the user once what was left off:
`gptr leaves the <names> of your Codex model provider <id> off the codex command line, where other users of this computer could read them; give a key through env_key or env_http_headers in your Codex config.`
The variables named by `env_key` and `env_http_headers` (matching `^[A-Za-z_]\w*$`) are copied into the child env.
The same `cli_auth_credentials_store` top-level value (`file|keyring|auto|ephemeral`) is needed for keyring logins
(cli-codex.R:283). `codex exec --help` 0.177.4 calls `-c` "Deprecated. Override a legacy configuration key"; it still works.

stdin prompt (cli-codex.R:410):
- new thread: `<gptr_instructions>\n{system}\n</gptr_instructions>\n\n{history}{input}`
- resumed thread: `{unseen history}{input}`

Events (`--json`, one per line):
```
{"type":"thread.started","thread_id":"<uuid>"}
{"type":"turn.started"}
{"type":"item.started","item":{"id":"item_0","type":"command_execution","command":"/bin/zsh -lc 'echo x'","aggregated_output":"","exit_code":null,"status":"in_progress"}}
{"type":"item.started","item":{"id":"item_0","type":"mcp_tool_call","server":"gptr","tool":"r","arguments":{..},"result":null,"error":null,"status":"in_progress"}}
{"type":"item.completed","item":{"id":"item_1","type":"agent_message","text":"pong"}}
{"type":"turn.completed","usage":{"input_tokens":38544,"cached_input_tokens":30208,"cache_write_input_tokens":0,"output_tokens":35,"reasoning_output_tokens":0}}
{"type":"turn.failed","error":{"message":"..."}}      {"type":"error","message":"..."}
```
| Item type | Becomes |
|---|---|
| `agent_message` | a whole text block (end its line; blank line between consecutive ones) |
| `reasoning` | thinking block (rstrip `text`) |
| `error` | a warning, not fatal. `model rerouted: <a> -> <b> (<why>)` sets the reported response model |
| `command_execution`, `file_change` (`changes[].path`), `web_search` (`query`, only known at completion), `collab_tool_call`, other servers' `mcp_tool_call` | informational tool events named `codex_shell`, `codex_file_change`, `codex_web_search`, `codex_agent`, `mcp__<server>__<tool>`; `status` failed/declined or `error` = failed; counted against the turn cap |
| `mcp_tool_call` with our server | counted, not displayed (pyptr reports it where it runs) |

- Show a shell command without its wrapper: `^\S*sh -lc ('([^']*)'|([^\s'"\\]+))$` -> the script.
- `error` events are remembered, not terminal; `turn.failed` or exit without `turn.completed` ends the turn
  (`codex exec exited before completing the turn.[ Its last error: <x>]`). The error text may be a provider's HTTP error
  body as a JSON string: extract `error.message`.
- Plan limit: text matching `hit your usage limit|out of credits|spend cap` (ignore case); reset `try again at ([^.]+)[.]`.
- Usage: `input_tokens` INCLUDES cached and cache-write; record input = total - cached - write (None if negative/unknown).
  Counts are the THREAD's running totals, also on resume: same thread as last -> record differences; new thread -> whole;
  a negative difference is unknown. No cost: unknown (None), never 0.
- Turn cap: Codex has no flag. Count completed tool items; over the cap (remaining budget turns, else max_turns 50) kill:
  `Codex exceeded the turn cap of this run (<n> tool steps), so gptr stopped it.`

### 2.4 History and continuity (cli-common.R:761-835, 1420-1445)

- input = messages after the last assistant message; prior = the rest.
- A reused child, resumed claude session or resumed thread gets only messages after the last assistant message answered by
  this provider (another model may have answered some). A fresh one gets all of prior:
  `<conversation_history>\nThe conversation so far (earlier turns ran on another model or in an earlier CLI process):\n\nUser: ...\n\nAssistant: ...\n\nTool result (<tool>): ...\n</conversation_history>\n\n`
  (labels `User`, `Assistant`, `Harness note`, `Tool result (name)`, `Note`; tool results cut at 2000 chars + ` [...]`;
  tool calls as `[called tool X]`; images `[image omitted]`). claude: the history is an extra first text block.
- Rewind/undo or compaction: kill the child, forget claude session id, codex thread and both usage baselines (else the CLI
  still "remembers" the undone turn).
- claude session id and codex thread are in memory only; a session reloaded from disk replays history. Keep.
- No automatic compaction on CLI routes and never use a `plan-cli` usage as the context size (it sums the CLI's internal
  calls). `/compact` still works and starts a fresh CLI conversation.

### 2.5 Permission mapping

| Mode | claude | codex (gptr) |
|---|---|---|
| plan, manual, edits | argv identical in every mode; every tool call is gated in pyptr | `--sandbox read-only` |
| auto, yolo | same | `--sandbox workspace-write` (never danger-full-access) |

gptr lets Codex keep its own shell; in `workspace-write` that shell edits and deletes outside the gate, so gptr hashes control
files (`.gptr/settings*.json`, `mcp.json`, `SYSTEM.md`, `APPEND_SYSTEM.md`, extensions, plugins, agents, `.git/config`,
`.git/hooks`, R profiles) before and after and warns (cli-codex.R:425-560, about 135 lines), and runs an undo scan.
On Windows it falls back to read-only unless `codex sandbox windows cmd.exe /d /c exit 0` succeeds. See 4.3: pyptr should
not port this.

### 2.6 Tools, gate, interrupt, timeout

- Served tools = the session's frozen tool array (`python, read, edit, write`, `ask` when a person can answer), with the
  same names, descriptions, input schemas as API routes; `python` also gets `timeout` (number). Annotations
  `readOnlyHint`, `destructiveHint` = not read-only, `openWorldHint` false (mcp-server.R:62-85). Result:
  `{"content":[{"type":"text",..}|{"type":"image","data":..,"mimeType":..}],"isError":bool}`, text redacted, empty =
  `(no output)`.
- A served call runs like a loop call: same hooks, gate, approval prompt, undo checkpoint, recording, console row
  (event id `mcp_<id>`), in the session's namespace and mode. Exceptions become error results, never a silent no-answer
  (the CLI would wait until the wall clock).
- After the turn ended or was aborted, a pending `tools/call` is refused (`The gptr turn is over.` /
  `The gptr run was aborted.`), never executed; `can_use_tool` is denied.
- Ctrl-C mid turn, claude: send `{"type":"control_request","request_id":..,"request":{"subtype":"interrupt"}}`, wait up to
  2 s for its `control_response`, close stdin, kill the process tree. codex: kill the tree. A between-turns claude child
  stays alive (unless budgeted) and is closed with the session.
- Wall clock per turn 3600 s: interrupt, kill, `... turn is out of budget: it ran past the per-turn limit of 3600 s` (the
  words "out of budget" make it non-retryable).
- Every turn emits exactly one start and one terminal event (done or error with the partial message). Any internal parsing
  error becomes that error event and kills the child. Wire log: one redacted line at start and end (provider, model,
  `cli:claude`, seconds, event); never prompts or output.
- Steering typed during a CLI turn is delivered after the CLI's answer; the notice says so.

### 2.7 Child environment (auth-childenv.R:44-66, 205-260; auth-secrets.R:13-30)

Start from `os.environ`, drop secret-looking names and any variable whose value contains a registered secret:
name (upper, non-alnum -> `_`) matches
`(API_?KEY|ACCESS_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|PRIVATE_?KEY|COOKIE|(^|_)PAT$|(^|_)KEY$)`
and not `(_(FILE|PATH|DIR|HOME|URL|URI|HOST|PORT|USER|USERNAME|MODEL|REGION|LEVEL|SOCK)|(?<!KEY)_ID)$`, except
`SSH_AUTH_SOCK GPG_AGENT_INFO XAUTHORITY PWD OLDPWD`. Also drop exported shell functions (values starting `()`).

| Profile | Drop regex (ignore case) | Always keep | Billing (removed, with the notice) |
|---|---|---|---|
| claude | `^(CLAUDECODE$\|CLAUDE_CODE_\|CLAUDE_AGENT_SDK_\|CLAUDE_PID$)` | `CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR CLAUDE_SECURESTORAGE_CONFIG_DIR CLAUDE_CODE_GIT_BASH_PATH` | `ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_PROFILE ANTHROPIC_BASE_URL ANTHROPIC_FEDERATION_RULE_ID ANTHROPIC_ORGANIZATION_ID CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX CLAUDE_CODE_USE_FOUNDRY` |
| codex | `^(CODEX_MANAGED_\|CODEX_SANDBOX)` | `CODEX_HOME` | `OPENAI_API_KEY CODEX_API_KEY CODEX_ACCESS_TOKEN OPENAI_BASE_URL` |

This matters doubly when pyptr itself runs inside Claude Code or Codex.

### 2.8 Model listing (cli-claude.R:31; cli-codex.R:20-90; cli-common.R:666-730)

No prompt, no tokens. Child in a temp cwd, 15 s, 4 MB of output, tree killed, stderr never kept; errors say only
`Could not discover models from the <cli> CLI.` Cached per command+mtime (failures too), refreshed by
`models(provider=, refresh=True)`; asked at run start and by `/model` when nothing is cached.

claude argv: `-p --input-format stream-json --output-format stream-json --verbose --no-session-persistence
--strict-mcp-config --mcp-config {"mcpServers":{}} --tools "" --disable-slash-commands` (user settings loaded, so
SessionStart hooks run), env adds `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 CLAUDE_CODE_DISABLE_CLAUDE_MDS=1
CLAUDE_CODE_SKIP_PROMPT_HISTORY=1`. Send `initialize` and `get_settings` control requests.
`initialize.response.models[]`: `value`, `resolvedModel`, `displayName`, `supportsEffort`, `supportsAdaptiveThinking`,
`supportedEffortLevels`. Id = `resolvedModel` else `value`; the row with `value=="default"` is the fallback default, not a
row. Default = `get_settings.response.applied.model` (older CLIs answer with an error: use the fallback). Accept both
`value` and id as listed. The initialize response also holds account data: read only `models`.

codex: `codex app-server`, one JSON object per line:
```
-> {"id":"i","method":"initialize","params":{"clientInfo":{"name":"pyptr","version":"x"}}}
-> {"method":"initialized"}
-> {"id":"l","method":"model/list","params":{}}        (follow result.nextCursor, params {"cursor":..}, max 20 pages)
-> {"id":"c","method":"config/read","params":{}}
<- {"id":"l","result":{"data":[{"id","model","displayName","isDefault","inputModalities":["text","image"],
     "supportedReasoningEfforts":[{"reasoningEffort":"low"}]}],"nextCursor":null}}
<- {"id":"c","result":{"config":{"model","model_provider","model_providers":{},"openai_base_url","model_catalog_json"}}}
```
Unsolicited notifications (with `method`) arrive: ignore. Fallback without a list: `codex debug models` ->
`{"models":[{"slug","visibility":"hide"?,"display_name","input_modalities","supported_reasoning_levels":[{"effort"}],"context_window"}]}`.
Seen 2026-12-28: claude default `claude-opus-5-5`, efforts `low..max`; codex default `gpt-6.3-astra`, efforts add `ultra`,
`persistent`. Never hard-code or pattern-match model names.

### 2.9 Coaching confinement (only if `coach` supports plan routes; cli-common.R:456-547, cli-codex.R:193-372, cli-claude.R:404-490, inst/gptr/codex_hook.R)

- Minimum versions claude 2.1.296, codex 0.157.1 (newer: one-time notice). Never resume; never reuse a child across roles.
- claude adds `--no-session-persistence --permission-prompts none --settings {"autoMemoryEnabled":false}` + the three quiet
  env vars. A coach (not a run): no `--mcp-config`, `--disallowedTools "*"`, `--max-turns 1`.
  Fail the session (kill, discard) if: init `tools` has anything but `mcp__gptr__*` (coach: anything); `mcp_servers` names
  != `["gptr"]` (coach: `[]`); a plugin whose `path` != `builtin`; any `skills`/`slash_commands`; `memory_paths.auto` set;
  any line with `parent_tool_use_id`; a foreign `tool_use`; a success without a passing init; coach `num_turns` != 1; a run's
  non-empty `permission_denials`; `isUsingOverage` or `errorCode=="credits_required"` (PlanLimit overage).
- codex: `exec --json --ephemeral --ignore-user-config --ignore-rules --skip-git-repo-check ... --sandbox read-only` plus
  `--disable` each of `shell_tool unified_exec_tty view_image multi_agent apps plugins tool_suggest image_generation
  memories goals sleep_tool skill_search browser_use computer_use` and `-c` `web_search="disabled"`,
  `tools.experimental_request_user_input.enabled=false`, `agents.enabled=false`, `skills.bundled.enabled=false`,
  `skills.include_instructions=false`, `cloud.skills.enabled=false`, `include_permissions_instructions=false`,
  `include_environment_context=false`, `include_apps_instructions=false`, `history.persistence="none"`; a coach gets
  `--output-schema <file>` (strict: every property required, optional ones nullable, `additionalProperties:false`).
  Hooks: `-c hooks.SessionStart=[{hooks=[{type="command",command="...",timeout=30}]}]` and the same for `PreToolUse`, with
  `--dangerously-bypass-hook-trust`. The hook reads JSON on stdin (`hook_event_name`, `tool_name`), allows only
  `mcp__gptr__*` in a run, else prints
  `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"gptr: only gptr's own tools (mcp__gptr__*) may run here."}}`
  and exits 0 (never exit 2: PowerShell turns it into 1, which does not block). A completed turn counts only if the bypass
  warning item appeared, the hook logged its start, and a coach sent exactly one message with no denial. Preflight: refuse if
  `$CODEX_HOME/hooks.json` exists; `codex features list <switches>` must show each disabled feature `false`, `hooks` `true`.

## 3. Lessons (rules to keep)

1. Run only native executables, never through a shell; empty-string args (`--tools ""`) must survive. (D-093)
2. A failed probe is an error, not a cached "no". (D-095)
3. Unknown usage/cost is None, never 0; a bad field never crashes a turn. (D-015, D-097, D-106)
4. Both CLIs report running totals: record increases. (D-200)
5. Rewind or compaction must start a fresh CLI conversation. (D-203) No auto-compaction on these routes. (D-202)
6. Served calls must go through undo checkpoints; otherwise `/undo` silently keeps the CLI turn's objects. Scan files only
   after a turn that could write. (D-201, D-353)
7. Serve the session's frozen tool array, validate args against the served schema, run `tool_call` hooks first. (D-191)
8. Report calls served to a CLI as normal tool events while they run, also for a nested CLI run inside a tool. (D-192)
9. Stream deltas as they arrive; claude may itself deliver the text after a tool call in one burst (not our bug). (D-204)
10. A late timer or queued call from an earlier turn must not touch the next turn's child: give each turn a token. (D-104)
11. Probe and discover the CLI before the live status row starts, so it never freezes. (D-192) Discover once per CLI
    version, not per run. (D-325, D-390)
12. Aborted runs must still kill the child, or a CLI keeps editing unsupervised. (D-106)
13. No credential or auth command on a command line. (D-392)
14. Tests must never find the real installed CLIs. (IC-65)
15. Plan limits, coaching check failures and refusals are never retried. (D-282)
16. Known gap: a config default model rejected by the account (e.g. a ChatGPT login) fails the turn with Codex's message;
    do not invent a fallback. (HANDOFF 168)

## 4. Python version

### 4.1 Shape (about 650 lines; coaching adds about 200)

```
providers/cli.py        Cli (find/version/probe/login/env), JsonlChild, history text, ClaudeRoute, CodexRoute
providers/cli_models.py discovery (or keep in cli.py)
mcp/server.py           dispatch(message, session) and the localhost HTTP server (shared with D20)
```
```python
@dataclass(frozen=True)
class CliCommand: name: Literal["claude","codex"]; argv: tuple[str, ...]; version: str; resume: bool; extra: tuple[str, ...]
def find_cli(name) -> list[str]                       # settings cli_path, shutil.which over PATH, known dirs
@functools.lru_cache                                  # key: (argv, mtime)
def probe_cli(argv: tuple[str, ...], mtime: float) -> CliCommand
def login_status(name) -> Literal["signed in", "not signed in", "unknown"]
def child_env(name, extra: Mapping[str, str] = {}) -> dict[str, str]
class JsonlChild:                                     # Popen(argv, start_new_session=True, encoding="utf-8", errors="replace")
    def __init__(self, argv, env, cwd): ...           # daemon threads drain stdout -> queue, stderr -> discard
    def send(self, obj: dict | str) -> None
    def lines(self, deadline: float) -> Iterator[dict | None]   # queue.get(timeout=0.1); non-JSON skipped
    def kill(self) -> None                            # os.killpg / CREATE_NEW_PROCESS_GROUP + taskkill
def stream_claude(request, state: CliState) -> Iterator[Event]
def stream_codex(request, state: CliState) -> Iterator[Event]
@dataclass
class CliState: child: JsonlChild | None; session_id: str | None; thread_id: str | None; seen_cost: float; seen_usage: dict
def list_models(name) -> tuple[list[ModelInfo], str | None]   # (rows, default)
```
- The route is a plain generator on the calling thread (D4). claude `mcp_message` is handled inline between lines, so tools
  run on the user's thread, serially, with Ctrl-C: no FIFO, no queue.
- Codex: the HTTP server runs in a thread but must not execute tools there. The handler puts `(message, Future)` on the same
  queue the generator reads; the generator runs `dispatch()` and sets the result. Server: 127.0.0.1, port 0, random token,
  lives for the exec only (or reuse `pyptr.serve()`); reply 202 to notifications, 405 to GET/DELETE. Jupyter's running event
  loop is unaffected.
- `try/except KeyboardInterrupt` around the loop: claude interrupt, 2 s ack, kill; `finally` closes the generator's child on
  abort. `start_new_session=True` keeps the terminal's SIGINT from killing the CLI first.
- `atexit`/`weakref.finalize(session, child.kill)` replaces hooks and the weak child table.
- TOML: `tomllib` reads `$CODEX_HOME/config.toml`. Writing values: `json.dumps(s, ensure_ascii=False)` is a valid TOML basic
  string (escape `\x7f`); arrays likewise; inline tables need `"k"=v`. About 8 lines.
- Vanishes: processx, reactor, tool FIFO, turn timers, Rscript relay and mailbox (cli-codex.R:1010, mcp_relay.R), R hook
  (become `python -I -m pyptr.codex_hook`, only for coaching), short-path quoting, `request_params`/`usage` hooks (the route
  reads mode and budget from the request), coaching child plumbing of roles as globals (pass `role` in the request).

### 4.2 Keep / drop summary

Keep: both routes, `default`, write-in ids, discovery, login check, env scrubbing, billing stop, plan status and limits,
resume and history, claude interrupt, budgets. Simplify: one probe function; `providers()` states reduced to
`ready|found|not found|<reason>`; codex tools over HTTP. Drop: workspace-write sandbox mapping, control-file hashing,
Windows sandbox probe (4.3); wire log unless pyptr has one for API routes.

### 4.3 Recommended: Codex without its own shell

Always `--disable shell_tool --disable unified_exec_tty --sandbox read-only` (plus `web_search="disabled"`, `multi_agent`,
`apps`, `plugins` off). Then `python`, `edit`, `write` are the only executors, every action passes the gate, undo and
recording cover everything, and about 200 lines of sandbox/control-file code never exist. It matches D5 and D7. gptr's own
shrink plan recommends this (progress/shrink-plan.md:75, decision C8, not yet ticked by the maintainer); gptr's coaching
already runs Codex this way and a live test passed (D-274). Before relying on it, one live run must show that no
`command_execution` or `file_change` item can occur; keep a guard that kills the turn if one does (`file_change` comes from a
separate patch tool; read-only blocks its writes).

## 5. Tests worth porting

Use a fake CLI script (`sys.executable fake_cli.py --fake-cli claude --fake-case text ...`, set through `cli_path`) that
answers `--version`, `--help`, `exec --help`, discovery, replays recorded NDJSON, and has directives for sleep, hang, exit,
`mcp` (send an mcp_message), `can_use_tool`, and a codex MCP call. Recordings to copy: `gptr/tests/testthat/fixtures/cli/`
(`claude-{text,tool,limit,apikey,call2,discover-*}.ndjson`, `codex-{call1,text,mcp,messages,progress,discover-*}.jsonl`,
`codex-debug-models.json`). The test suite sets `cli_path` to a missing file by default.

| Input | Expected |
|---|---|
| `find_cli("claude")`, only `claude.cmd` on PATH | CliMissing naming the shim |
| native exe later on PATH than a shim | native wins |
| non-executable file in a known dir | skipped |
| `--version` exits 1 printing `1.2.3` | CliVersion; next call runs it again |
| help says `--bare (default for -p)` without `--no-bare` | CliVersion |
| argv of a claude turn with budget turns 3.7, cost 0.000001, resume `s1` | exact list; `--max-turns 3 --max-budget-usd 0.01 --resume s1` last |
| second turn, same model, no budget | same process, no `initialize`; with budget and a new top-level call: new process with `--resume` |
| claude-tool fixture (`x = mean(big)*2`) | variable set in the caller's namespace; gate asked once; one tool row; reply holds the tool text; no second approval from `can_use_tool` |
| `can_use_tool` for `Bash` | gate consulted; deny message returned |
| init `apiKeySource="ANTHROPIC_API_KEY"` | Billing, process gone |
| env holds `ANTHROPIC_API_KEY`, `CLAUDECODE`, `FOO_TOKEN`, `CLAUDE_CONFIG_DIR` | child sees only `CLAUDE_CONFIG_DIR`; one notice |
| `total_cost_usd` 0.10 then 0.25 on one CLI session, then 0.05 after a lost session | 0.10, 0.15, 0.05 |
| result without usage | counts None, cost None |
| claude-limit fixture | PlanLimit with `resets_at`; not retried |
| result `subtype=success, is_error=true, api_error_status=401` | Auth with the result text |
| hang + Ctrl-C | interrupt line written, no process left, one terminal event `aborted` |
| `cli_turn_timeout=1` with hang | error contains `out of budget`; child killed |
| `tools/call` after the turn's result | refused, nothing evaluated |
| codex argv new / resume | exact lists; resume has no `-C`, no `--sandbox` |
| 200 KB prompt | arrives intact on stdin; no token in argv |
| codex thread resumed: totals 17106/12160/5 then 34231/29056/10 | second turn records input 229, cached 16896, output 5 |
| turn cap 2, third tool item | MaxTurns, killed |
| `turn.failed` carrying `{"error":{"message":"bad model"}}` as a string | `Codex reported an error: bad model` |
| `You've hit your usage limit ... try again at 3:45 PM.` | PlanLimit, `resets_at="3:45 PM"` |
| `config.toml` provider with `experimental_bearer_token`, `env_key="LM_API_KEY"` | token not in argv, one notice, `LM_API_KEY` in child env |
| fake codex calls `python` over HTTP: `live = sum(range(1, 11))` | `live == 55` in the namespace, executed on the main thread, result back to the fake |
| wrong bearer token | 401, nothing executed |
| undo after a CLI turn that changed a list | restored; next turn starts a fresh CLI conversation with history and without the undone prompt |
| switch API model -> claude-cli | first user line has `<conversation_history>`; next turn does not repeat it |
| unlisted model id | passed to `--model`, one notice |
| discovery: CLI times out / lists nothing | sanitized error, no account text, cached |
| login: `{"loggedIn":true,"email":..}` exit 0 | `signed in`, email never appears |
| three concurrent CLI sub-agents | three children, no cross-talk, none left after abort |
