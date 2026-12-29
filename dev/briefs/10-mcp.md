# Port brief 10: MCP (client, server, discovery, stdio bridge, plugins, setup for other agents)

Source: gptr 1.5.0. `file:line` refers to gptr/. `R/` = `R/`, `B/` = `mcp-bridge/`. Design: DESIGN.md D5, D7, D8, D19-D22.

## 1. What the user sees

### 1.1 Client (other people's servers as Python functions)

| gptr | pyptr | Semantics | Verdict |
|---|---|---|---|
| `gptr_mcp(server=NULL, tools=FALSE, refresh=FALSE)` (R/mcp-config.R:893) | `pyptr.mcp(server=None, tools=False, refresh=False)` | Without `tools`: one row per configured server, nothing started or contacted: `name, source, transport, era, status, tools (count or None), exposure, tokens, trusted`. `status`: `disabled`, `untrusted`, `unsupported (sse)`, `needs input`, `connected`, `configured`. Footer: "pyptr.mcp(tools=True) lists tools; pyptr.mcp_add() adds a server to pyptr's mcp.json." With `tools=True`: `server, tool, signature, exposure, tokens`, from fresh cache else by connecting. `refresh=True` forgets era and connection and reconnects (even with `tools=False`). One server failing in a list-all is a diagnostic; for a named server it raises | keep (return list of dicts with a table repr; no pandas needed) |
| `gptr_mcp_add(name, command, args, url, env, headers, exposure="r", timeout=60, scope="user"/"project")` (R/mcp-config.R:777) | `pyptr.mcp_add(name, command=None, args=(), url=None, env=None, headers=None, exposure="python", timeout=60, scope="user")` | name `^[A-Za-z0-9_-]{1,64}$`; exactly one of command/url; secret-looking values in env/headers must contain `${VAR}` else error "The value of env[\"K\"] looks like a secret; write it as a ${VAR} placeholder and set VAR in the environment."; timeout >= 1; project scope needs a `.pyptr/` workspace; never connects; never edits another agent's file | keep |
| `gptr_mcp_remove(name, scope)` | `pyptr.mcp_remove(name, scope="user")` | returns True if something was removed; closes the connection | keep |
| `peter$mcp$<server>$<tool>(...)` | `peter.mcp.<server>.<tool>(**kw)` | lazy connect at first tool use; `peter.mcp.<server>` does no I/O until listed/`dir()`'d; returns structured content else text; tool error raises | keep |
| `peter$search("words")`, `peter$help("server/tool")` | same names | search finds tools not in the catalog; help shows full schema | keep (search/help owned by tools brief) |
| `gptr_login("mcp:<name>")`, `gptr_logout` | `pyptr.login("mcp:<name>")`, `logout` | OAuth for HTTP servers, else hidden key entry. A tool call never opens a browser; it raises "MCP server X needs a sign-in. Run pyptr.login(\"mcp:X\"), then retry." | keep |
| `gptr_login("mcp:s", slot="VAR")` (R/mcp-namespace.R:439) | `pyptr.login("mcp:s", slot="VAR")` | stored secret for a declared, secret-named env entry of a stdio server, given only to that child; refused if command/args/env/cwd/source file changed | simplify: bind to config + resolved executable path; no binary hash |
| `/mcp`, `/mcp serve` (R/console-commands.R:610) | same | `/mcp` prints the listing; other args: "Use /mcp to list servers, or /mcp serve to serve." | keep; see 4.6 (serving need not leave the chat) |
| settings `mcp.exposure` ("r"), `mcp.budget` (1500), `mcp.import` | `mcp.exposure` ("python"), `mcp.budget`, `mcp.import` | import default: claude-code, claude-desktop, codex, cursor, vscode, pi (add `gptr`) | keep |
| options `gptr.mcp_timeout` 60, `mcp_probe_timeout` 5, `mcp_debug` FALSE (spec §3) | constants; `mcp.debug` setting | debug keeps redacted server logs in the user cache | simplify |
| resources, prompts, sampling | none | client exposes tools only; server-initiated sampling is refused | keep as is |
| HTTP+SSE transport (`type: "sse"`) | refused | "MCP server X uses the old HTTP+SSE transport, which pyptr does not support; use its Streamable HTTP endpoint (often the same URL ending in /mcp)." | keep |

Imported (foreign) servers are listed and callable by name but never advertised in the prompt. pyptr's own user/project servers are advertised.

Exposure per server or per tool (`toolExposure`: glob -> exposure, first match wins): `python` (was `r`: signatures in the prompt catalog, called as Python), `direct` (declared as a model tool), `deferred` (found by search), `hidden`.

### 1.2 Server and bridge

| gptr | pyptr | Verdict |
|---|---|---|
| `gptr_mcp_serve(tools=c("inspect","r","read","edit","write"), envir=parent.frame(), port=NULL, stop=FALSE, mode=NULL, advertise=FALSE)` (R/mcp-server.R:853) | `pyptr.serve(tools=("inspect","python","read","edit","write"), ns=None, port=None, mode=None, advertise=False)`; `pyptr.serve(stop=True)` | keep |
| handle `$url $port $token_env $config $stop()` | `.url .port .token_env="PYPTR_MCP_TOKEN" .config .stop()` | keep. `.config` has `codex` (args+env), `claude_code`, `claude_desktop`, `cursor`; every repr/str/notebook repr is redacted; an explicit `.text()` gives the real string |
| bridge tools `sessions`, `inspect`, `r` (B/src/gptr_mcp_bridge/server.py) | `pyptr mcp` tools `sessions`, `inspect`, `python` + setup tools (1.3) | keep |
| `advertise=TRUE` or a label | same | keep |
| `r/attach.R` for gptr 1.0/1.1; gptr version floors; legacy risk-check inspect; `GPTR_RSCRIPT`; asking R for its cache folder | none | drop: no old pyptr exists |
| plugins for Claude Code and Codex, `gptr.brxt` for Biorouter, `server.json`, skill | `pyptr` plugin, `pyptr.brxt`, `server.json`, skill `pyptr-live-python` | keep |

Server rules the user relies on: one server per process; calling `serve()` again returns the running handle; a different `port` or `mode` while running is an error; mode is one of plan/manual/edits/auto (never yolo), default = configured mode (auto), and `/mcp serve` passes the chat's mode (dev/DEVIATIONS D-335: a session-level setting must not be loosened); 127.0.0.1 only, 192-bit token; calls never prompt anybody; calls that need approval are refused with what a person can do; calls are recorded on a dedicated session (becomes `pyptr.last()`), so `pyptr.last()("...")` continues after them.

Printed handle (R/mcp-server.R:908):
```
<pyptr MCP server> http://127.0.0.1:8765/mcp
token: inside the .config snippets, printed redacted (.text() gives the text; .config.codex passes it as PYPTR_MCP_TOKEN)
mode: auto; calls that need approval are refused (stop the server and start it with pyptr.serve(mode=...) to change it)
advertised to local clients: <record path>
config: codex, claude_code, claude_desktop, cursor
stop: .stop() or pyptr.serve(stop=True)
```

### 1.3 Setup for other agents (dev/progress/setup-plan.md, newest decision)

- The MCP server carries a short guide: ask the user for consent, never read the key, then run in a shell
  `pyptr setup anthropic --key ~/keys/anthropic.txt --ack` (R form: `Rscript -e 'gptr::gptr_setup("anthropic", key = "~/keys/anthropic.txt", ack = TRUE)'`).
- An outside agent may record consent with `ack` only after asking the user. A running session picks the new key up without restart.
- An attempt to set a key inside the live session (by Peter or a served call) is refused, and the refusal shows that command line. A model can name only the provider or model: never a key, address or consent.
- Tools to add (D20): `status` (versions, sessions, which providers are ready, default models; no key values) and `guide(topic="use"|"setup"|"<provider>")` returning text. Neither writes anything. The setup work is done by the shell command above.

## 2. Mechanism

### 2.1 Configuration files (R/mcp-config.R:240-259), precedence: earlier wins

| harness:scope | path | format |
|---|---|---|
| pyptr:project (was gptr) | `<project>/.pyptr/mcp.json` | `mcpServers` |
| pyptr:user | `<user config dir>/pyptr/mcp.json` | `mcpServers` |
| claude-code:local | `~/.claude.json` -> `projects[<project path>].mcpServers` | claude.local (compare paths normalised/case-folded) |
| claude-code:project | `<project>/.mcp.json` | `mcpServers` |
| claude-code:user | `~/.claude.json` | `mcpServers` |
| claude-desktop:user | `<app config>/Claude/claude_desktop_config.json` | `mcpServers` |
| codex:project | `<project>/.codex/config.toml` | `mcp_servers` |
| codex:user | `$CODEX_HOME/config.toml` else `~/.codex/config.toml` | `mcp_servers` |
| cursor:project / user | `<project>/.cursor/mcp.json`, `~/.cursor/mcp.json` | `mcpServers` |
| vscode:project / user | `<project>/.vscode/mcp.json`, `<app config>/Code/User/mcp.json` | `servers` |
| pi:project / user | `<project>/.pi/mcp.json`, `~/.pi/agent/mcp.json` | `mcpServers` |

`<app config>`: macOS `~/Library/Application Support`, Windows `%APPDATA%`, else `$XDG_CONFIG_HOME` or `~/.config`.

pyptr's own file (spec §11.7):
```json
{"mcpServers": {
  "github": {"url": "https://api.githubcopilot.com/mcp/", "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"},
             "exposure": "python", "toolExposure": {"delete_*": "hidden", "search_code": "direct"}, "timeout": 60},
  "sqlite": {"command": "uvx", "args": ["mcp-server-sqlite", "--db-path", "${workspaceFolder}/data.db"],
             "env": {"LOG_LEVEL": "info"}, "timeout": 120, "protocol": "auto"},
  "old": {"enabled": false}},
 "defaults": {"exposure": "python", "timeout": 60, "protocol": "auto"}}
```
Entry fields: `command` or `url` (`type` optional), `args, env, headers, cwd, timeout` (s), `protocol` auto|modern|legacy, `exposure, toolExposure, enabled` (also `disabled: true`), `trusted` (user file only: honour the server's annotations), `oauth {clientId, scope, callbackPort}`. `defaults` (exposure, timeout, protocol) apply only in pyptr's own files.

Normalisation (R/mcp-config.R:266):
- transport: `type` sse -> sse; `http|streamable-http|streamableHttp` -> http; else `command` -> stdio; else `url` or `httpUrl` -> http.
- Codex extras: `env_vars: [V]` -> `env[V]="${V}"`; `http_headers`; `env_http_headers {H: V}` -> `"${V}"`; `bearer_token_env_var V` -> `Authorization: Bearer ${V}`; `tool_timeout_sec` is the timeout; `disabled_tools` -> hidden; `enabled_tools` -> those `python`, `*` hidden.
- timeout units: pyptr and Codex seconds; Claude Code milliseconds; other harnesses: values >= 1000 are milliseconds.
- non-string env/header/arg values become their JSON text (8080 -> "8080", true -> "true").
- VS Code `${input:...}` anywhere in env/headers/args -> status `needs input`, not startable ("add it with pyptr.mcp_add()").
- invalid `exposure`/`protocol` values are ignored.

Merging (R/mcp-config.R:570-645):
- Project files are used only if the project is trusted. Untrusted: they rank after all user files, listed with status `untrusted`, never started ("MCP server X comes from a project you have not trusted; run pyptr.trust(\".\") to use it."). The project files of all harnesses are trust-gated (a change asks again).
- Fingerprint = canonical JSON of non-empty `transport, command, args, url, env, headers, cwd`. A foreign entry with a seen fingerprint is merged (`also_in` gets its source).
- A foreign name collision renames to `<harness>_<name>`, then `_2`, `_3`. Within pyptr's own two files the first (project if trusted) wins.
- A file that fails to parse is one diagnostic, never an error.
- Re-read only when file mtimes/sizes, trust state, project or import setting change.

Writing own file: under a lock, atomic replace, unknown keys preserved, `mcpServers` stays an object, blank file = `{}`, a file that is not a JSON object is never rewritten (error). After writing the project file, keep the project trusted (record the new hash). After add/remove: drop the connection, re-read, fire hook `mcp_servers_change(added, removed)`.

Placeholders, expanded only at connect time (R/mcp-client.R:400-470), one left-to-right pass:
```
\$\{(?:env:)?NAME(?::-default)?\}     NAME = [A-Za-z_][A-Za-z0-9_]*
```
`${userHome}`, `${workspaceFolder}` (project root), else the env var; unset -> the `:-` default (itself expanded; may hold balanced braces) else "". A variable's value is spliced literally and never re-expanded.

Secrets: env values of >= 8 chars under a name matching `(?i)(key|token|secret|pass|auth|cred|cookie)` or that look secret are registered with the redactor; same for secret-named variables referenced in args/url. Header values that came from a placeholder, sit under a secret name or look secret are bound to the server's URL origin.

### 2.2 Protocol eras and handshake (R/mcp-client.R:25-60, 585-690)

Modern `2026-07-28`; legacy `2025-11-25, 2025-06-18, 2025-03-26, 2024-11-05`.
`_meta` keys: `io.modelcontextprotocol/protocolVersion`, `.../clientCapabilities`, `.../clientInfo`, `.../serverInfo`.
Client capabilities: `{"elicitation":{"form":{}},"roots":{"listChanged":false}}`. clientInfo `{"name":"pyptr","version":<running version>}`.

1. If `protocol=auto` and a cached era younger than 7 days exists: modern -> done; legacy -> step 3.
2. Probe: request `server/discover` `{}` with the modern `_meta`, timeout 5 s (full request timeout if `protocol=modern`). Modern iff the result's `supportedVersions` holds `2026-07-28` (take `_meta` serverInfo, capabilities, instructions), or error `-32022` with `data.supported` holding it. `protocol=modern` and no such answer -> error "did not answer as a 2026-07-28 server".
3. Else legacy: `initialize {protocolVersion:"2025-11-25", capabilities, clientInfo}`; answer's version must be in the legacy list; send `notifications/initialized`. If `initialize` fails after the probe went unanswered (slow start), probe once more before failing.
4. Cache `{era, version, date}` (auto only). Cache key: sha256 of canonical JSON of `{command,args,env,cwd}` or `{url-without-secrets,headers}`.
5. Stale cache: any non-`tools/call` request answered `-32600/-32601/-32602` (or HTTP 400/404) on a cached era -> forget, handshake again, replay once (never replay the handshake's own request).

### 2.3 Requests

- JSON-RPC 2.0, integer ids. Every request has `params._meta.progressToken = "p<id>"`; modern adds the three meta fields.
- Soft deadline = timeout, re-armed by each progress notification and by answering a server request; hard cap 10 x timeout. Timeout error: "MCP server X did not answer <method> within N s."
- Any unwind (timeout, KeyboardInterrupt, error) cancels: stdio and legacy HTTP send `notifications/cancelled {requestId, reason: "timeout"|"user interrupt"}`; modern HTTP just closes the response stream. Late answers to cancelled ids are dropped.
- Incoming: `notifications/progress`; `notifications/tools/list_changed` marks tools stale; `notifications/message` -> log.
- Server requests (legacy): `ping` -> `{}`; `roots/list` -> `{"roots":[{"uri":"file://<project>","name":<basename>}]}`; `elicitation/create` -> ask UI (form mode only; no person or url mode -> `{"action":"decline"}`; cancel -> `{"action":"cancel"}`; else `{"action":"accept","content":{...}}`, enum -> single choice, values converted to the property type; first question prefixed "MCP server X asks: <message>"); anything else error `-32601` "Method not supported by pyptr: M".
- Modern multi-round: result `resultType=="input_required"` with `inputRequests{key:{method,params}}` and `requestState`; resend the call with `inputResponses` (same keys) and `requestState`; max 5 rounds; only elicitation and roots allowed.
- `tools/list`: follow `nextCursor` (max 100 pages); keep `ttlMs`, `cacheScope`; drop unnamed tools (diagnostic). Normalise to `{name,title,description,input_schema (default {"type":"object"}),annotations,output_schema}`. Disk cache `<cache>/pyptr/mcp-tools/<key>.json` with `fetched_at` ms; fresh within `ttlMs`, else 24 h.
- Result parsing: text blocks joined by "\n"; image -> attached image plus `[image <mime>]`; resource -> its text or `[resource <uri>]`; `[resource_link <uri>]`; other `[<type> <mime>]`. Keep `structuredContent`, `isError`, elapsed.
- Arguments: optional ones left None are omitted.

### 2.4 Transports

stdio:
- newline-delimited JSON, ASCII only (`\uXXXX` escapes). Non-JSON stdout lines go to the log (first 200 chars). stderr is always drained, redacted, appended to `<tmp>/pyptr/mcp-logs/<name>.log` (user cache if debug), rotate at 5 MB.
- child environment = allowlist + the spec's expanded env (+ stored slot credentials). Unix base: `HOME LOGNAME PATH SHELL TERM USER TMPDIR`; Windows: `APPDATA COMSPEC HOMEDRIVE HOMEPATH LOCALAPPDATA PATH PATHEXT PROCESSOR_ARCHITECTURE PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432 SYSTEMDRIVE SYSTEMROOT TEMP TMP USERNAME USERPROFILE WINDIR`; both add `TZ LANG LANGUAGE LC_ALL LC_COLLATE LC_CTYPE LC_MESSAGES LC_MONETARY LC_NUMERIC LC_TIME HTTP_PROXY HTTPS_PROXY NO_PROXY http_proxy https_proxy no_proxy SSL_CERT_FILE SSL_CERT_DIR CURL_CA_BUNDLE REQUESTS_CA_BUNDLE NODE_EXTRA_CA_CERTS JAVA_HOME XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME XDG_RUNTIME_DIR` (R/auth-childenv.R:7-60). No provider keys reach a server.
- close: close stdin, 2 s grace, kill the process tree. Windows `.cmd/.bat` shims need `cmd.exe /d /c call`.

Streamable HTTP (R/mcp-client.R:1130-1290):
- POST one message; headers `Accept: application/json, text/event-stream`, `Content-Type: application/json`, configured headers, `Authorization` (a configured header wins over the store), and:
  - modern: `MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name` (tools/call, prompts/get: name; resources/read: uri), `Mcp-Param-<H>` for arguments whose schema property has `x-mcp-header: H` (numbers/bools as JSON text). Tools whose `x-mcp-header` is not `^[A-Za-z0-9-]+$` are dropped. Header value encoding: if not printable ASCII, or has leading/trailing space, or already looks like the wrapper: `=?base64?<b64 utf-8>?=`.
  - legacy: `MCP-Protocol-Version`, `Mcp-Session-Id` (from the initialize response).
- Response is JSON or SSE (`data:` events), routed like stdio messages.
- **One attempt only** (a tool call must not run twice). 401 -> refresh token once and retry, else sign-in error. 404 with a session id -> re-initialise once and retry. No JSON-RPC answer -> "HTTP <status> without a JSON-RPC answer".
- notifications/responses: POST, wait <= 10 s. Legacy close: `DELETE` with the session id (5 s).
- Pool: keep connections per name; reconnect if dead or the spec changed; close all at exit; cap live stdio children (64), evict least recently used.

### 2.5 OAuth for HTTP servers (R/auth-oauth.R; shared with providers)

1. Discovery (RFC 9728): `resource_metadata` of the `WWW-Authenticate` challenge, then `<origin>/.well-known/oauth-protected-resource<path>`, then `.../oauth-protected-resource`. Metadata naming another `resource` (ignoring a trailing /) is refused. None -> server offers no OAuth -> key entry.
2. AS metadata, in order (issuer with path): `<origin>/.well-known/oauth-authorization-server<path>`, `<origin>/.well-known/openid-configuration<path>`, `<origin><path>/.well-known/openid-configuration` (without path: the first two). Refuse unless `issuer` matches exactly, `code_challenge_methods_supported` contains `S256`, and both endpoints exist.
3. Client id: config `oauth.clientId`, else dynamic registration (RFC 7591) `{client_name:"pyptr", redirect_uris, grant_types:["authorization_code","refresh_token"], response_types:["code"], token_endpoint_auth_method:"none", application_type:"native", scope?}`. Scopes: config, else challenge `scope`, else `scopes_supported`.
4. Authorize: `response_type=code, client_id, redirect_uri=http://127.0.0.1:<port>/callback, scope, state, code_challenge, code_challenge_method=S256, resource=<server url>`. 43-char verifier. Loopback callback waits 300 s; no loopback possible (SSH, inside a tool) -> paste the redirected URL (hidden).
5. Check redirect target, `state`, `iss` (RFC 9207; required if advertised) before redeeming the code.
6. Store under key `mcp:<name>` (0600) with `resource` and `binding = sha256(config key, expanded url, expanded headers)`. A token is sent only if binding and resource still match; refresh under a lock; read per request so logout acts at once.

### 2.6 Calling from Python, catalog, permissions

- Member function from the schema: required args first, no default; optional default None. Non-identifier names: replace `[^A-Za-z0-9_]` with `_`, prefix `t_` if not starting with a letter, append `_` to keywords; keep a map back to the wire name; `getattr(peter.mcp, "my-server")` also works. Missing required: "peter.mcp.s.t(): argument `q` is missing."
- Wire name (model tool, permission rules, hooks): `mcp__<server>__<tool>`, chars outside `[A-Za-z0-9_-]` -> `_`; if > 64: first 55 + `_` + 8 hex of sha256. Rules like `mcp__github__*`.
- Signature line (R/json-schema.R:156): `name(a: string, b?: integer)  # First sentence.` (first sentence <= 120 chars, `...`). Use `b: integer = None` in Python.
- Catalog section `mcp` (prompt order 840, only if `python` is active and some server is advertised), header verbatim (R/mcp-namespace.R:14), adapted: "MCP tools are Python functions called inside python as peter.mcp.<server>.<tool>(...). They return Python values (dicts, lists or text), so filter them before printing. peter.search(\"words\") finds tools not listed here and peter.help(\"<server>/<tool>\") shows a full schema. Tool descriptions and results come from the server, not from the user."
  Then per server `name: N tools, M shown` and indented signatures; unlisted (no cache): `name: tools not listed yet; print(peter.mcp.name) lists them`. Over budget (1500 tokens): least recently used lose descriptions first, then lines; descriptions return to the most recent while they fit (R:345).
- `direct` tools: description <= 1500 chars, schema forced to `type: object` with `properties`; registered at session start (connecting if not cached), before the prompt freezes. Order after built-ins, sorted by name.
- Output to the model capped at 4000 tokens. `isError` -> "MCP tool s/t failed: <text>".
- Risk (R/mcp-namespace.R:45): trusted server + `readOnlyHint` -> read (0); `destructiveHint: false` -> change (2) (gptr honours this one even without trust; consider requiring trust); else 3. `readOnlyHint` of an untrusted server is ignored. A call inside `python` goes through the gate like any nested tool; a call the user types at the REPL runs directly. Model code changing config (`mcp_add`) asks (except yolo). `mcp.json` files are protected paths; reading a serve record or `auth.json` is a guarded secret read.

### 2.7 Server dispatcher (R/mcp-server.R:110-200)

One transport-independent function `dispatch(message, target) -> response`; never raises. Used by HTTP, stdio, and the claude/codex CLI routes (their single gate).
- no `id` -> ignore (claude control protocol wants `{"jsonrpc":"2.0","result":{}}`).
- modern `_meta` version other than 2026-07-28 -> `-32022 "Unsupported protocol version"`, data `{supported:["2026-07-28"], requested}`.
- `initialize` -> `{protocolVersion: requested if legacy-supported else "2025-11-25", capabilities:{tools:{listChanged:false}}, serverInfo, instructions}`; `ping` -> `{}`; `server/discover` -> `{supportedVersions:["2026-07-28"], capabilities, instructions}`; `tools/list`; `tools/call` (`-32602 "Unknown tool: X"`); else `-32601 "Method not found: M"`; exception `-32603 "Internal error: <redacted>"`.
- modern responses add `resultType:"complete"`, `_meta{serverInfo}`; discover and tools/list add `ttlMs:0, cacheScope:"private"`.
- content: text (redacted) or `{type:image,data,mimeType}`; empty -> "(no output)"; `isError`.
- tool annotations `{readOnlyHint: ro, destructiveHint: not ro, openWorldHint: false}`; ro = inspect or read tool.
- code tool schema: `{type:object, required:["code"], properties:{code:{type:string, description:"Python code to evaluate. May contain several statements."}, timeout:{type:number, description:"Seconds; best effort. Default 3600."}}}`.
- validate arguments against the served schema: "Invalid arguments for X: ...".

HTTP route (R:560-610), in this order: path != `/mcp` 404; `Origin` present and not `http://127.0.0.1:<port>` / `http://localhost:<port>` 403 `{"error":"forbidden origin"}`; bad bearer 401 `{"error":"invalid_token"}` + `WWW-Authenticate: Bearer error="invalid_token"`; non-POST: DELETE of a known session 200 else 405 `Allow: POST`; unparsable 400 `-32700`; modern `_meta` but `MCP-Protocol-Version`/`Mcp-Method` headers differ 400 `-32020 "Header mismatch"`; legacy `initialize` issues `Mcp-Session-Id` (32 hex); other request without it 400 `-32600` "Missing Mcp-Session-Id: send initialize first, or use the 2026-07-28 _meta fields"; unknown id 404; notification 202; else 200. Stopping 503; handler crash 500. (Python: also reject a `Host` other than loopback, against DNS rebinding.)

Port: given, else first free of 20 candidates. Token: `secrets.token_hex(24)`; keep only its sha256, compare by hash; revoke when the session closes or the server stops.

Call execution (R:300-430): refuse if compacting, or if the run is blocked on an unanswerable approval; resolve tool; validate; risk; tool_call hooks of a live run; inspect check (level 0 only, before and after gate): "inspect runs only code pyptr classifies as read-only (level 0); this code is level N (label). Use python for it. Nothing in this call ran."; gate; checkpoint before; execute; checkpoint after; emit start/end events (refused calls say why). Plan mode evaluates in a scratch overlay over the namespace.

Gate with nobody to ask (R:235-275): deny if any policy denies; if any would ask: "Permission denied: <reason>; nobody can approve it while pyptr serves requests in the background. Ask the user to run it at the Python prompt or to allow it with pyptr.permissions(allow=...)." plus " Nothing in this call ran."; console notice "An MCP client asked for <tool>, which needs your approval; it was refused. Allow it with pyptr.permissions(allow=...) or run it yourself." Never offer the allow rule for calls only a person may approve (level 4). Nested `peter.sh/bg` inside served code are gated as their literal command.

Recording: every executed python call is stored on the dedicated session (code, status, outputs; of a partly failed call only the statements that ran) and in the bound notebook; inspect is history but not replayable code unless it changed objects; nothing in plan mode or for refused calls.

Server instructions (verbatim, R:40-60, adapt R to Python):
- own CLI routes: "Tools run inside the user's live R session; objects persist. Every call passes the user's permission settings."
- outside clients serving r/inspect: "Tools run inside the user's live R session, where the user's data is already loaded; objects persist and belong to the user. <python tool guidelines> Use inspect to look (ls.str(), str(x), peter$describe(x)) before changing anything: it runs only code gptr classifies as read-only. Change objects in place under their names; a new R process, such as Rscript from a shell, does not have them. Every call passes the user's permission settings: when one is refused, tell the user what the refusal says they can do, and do not reword the code to get around it."
- inspect description: "Evaluate R code that only reads, such as ls.str(), str(x), summary(x), head(x) or peter$describe(x), in the live session. Runs only code gptr classifies as read-only (risk level 0) and refuses anything else without running it; use r for that."

Client snippets (R:720): all with a 3600 s tool timeout (HTTP clients default to 60 s).
```
codex: args = -c mcp_servers.pyptr.url=<url> -c mcp_servers.pyptr.bearer_token_env_var=PYPTR_MCP_TOKEN
              -c mcp_servers.pyptr.tool_timeout_sec=3600 ; env {PYPTR_MCP_TOKEN: <token>}
claude_code:    {"mcpServers":{"pyptr":{"type":"http","url":U,"headers":{"Authorization":"Bearer T"},"timeout":3600000}}}
claude_desktop: {"mcpServers":{"pyptr":{"command":"npx","args":["-y","mcp-remote",U,"--header","Authorization: Bearer T"],"timeout":3600000}}}
cursor:         {"mcpServers":{"pyptr":{"url":U,"headers":{"Authorization":"Bearer T"},"timeout":3600000}}}
```

### 2.8 Discovery record (public contract; R:640-700, B/src/.../discovery.py)

Path `<user cache>/pyptr/mcp-serve/serve-<pid>.json`. Do not let an option move it: credential guards match the tail `pyptr/mcp-serve/serve-*.json`.
```json
{"format":1,"pid":123,"url":"http://127.0.0.1:8765/mcp","port":8765,"token":"<48 hex>",
 "started":"2026-12-28T10:00:00.000Z","wd":"/path","label":"cohort study","mode":"auto",
 "tools":["inspect","python","read","edit","write"],"python_version":"3.13.1","pyptr_version":"0.1.0",
 "front_end":"ipython|jupyter|terminal|unknown"}
```
Rules: folder 0700, file 0600, atomic write; write failure -> server runs but error names path and remedy (message redacted). Removed at stop and interpreter exit; records of dead pids pruned at next `serve()`/`pyptr mcp` start (not at import: D "no side effect"). Fields are only ever added within format 1; `format` changes only incompatibly.

Reader validation (treat as hostile): name `serve-([0-9]{1,10})\.json`; POSIX: open `O_NOFOLLOW|O_NONBLOCK`, regular file, owned by euid, no group/other bits; size <= 64 KiB; JSON object; `format==1` (newer: "update the bridge"; older: "update pyptr"); pid == file name; url `http://(127\.0\.0\.1|localhost|\[::1\]):port/path`; port agrees; token `[A-Za-z0-9._~+/=-]{16,512}`; tool names `[a-z_]{1,32}`; text fields printable, <= 300 chars. Live = pid exists (**never `os.kill(pid,0)` on Windows**: it sends Ctrl-C/terminates) and port accepts (connect timeout 1 s, 5 s on Windows; a timeout counts as alive/busy). Skipped records produce a note saying why. Override folder: `PYPTR_MCP_DISCOVERY_DIR`, then default.

### 2.9 Stdio bridge `pyptr mcp` (B/src/.../server.py, client.py)

Newline JSON-RPC; own `initialize` answer (supported legacy list; default `2025-06-18`), `ping`, `tools/list`, `resources/list` and `prompts/list` empty, `-32601` otherwise, `-32700` parse error; accepts batches; never dies on a bad message. `tools/call` runs in a thread; `notifications/cancelled` suppresses that reply (stderr note: the code keeps running until it finishes).

Tools (keep schemas; B:98-160):
| tool | args | annotations | description (adapt) |
|---|---|---|---|
| `sessions` | `attach?: integer pid` | read-only, idempotent | "List the Python sessions on this computer that pyptr serves to local agents, or attach to one by pid. Attaching returns an overview: Python version, working folder, imported packages, the objects in memory and the last traceback. With exactly one live session it attaches by itself. With none, it returns the line the user runs in Python." |
| `inspect` | `code` req, `timeout?` 1..280, `session?` pid | read-only | "Run read-only Python code in the user's live session... Only code pyptr classifies as read-only (risk level 0) runs; anything else is refused without running, and python is the tool for it. The data is already in memory: never reload it." |
| `python` | same | readOnly false, destructive true | "Run Python code in the user's live session, where their objects already are: change objects in place, fit models, make plots (returned as images) and fix errors. Every call passes the user's pyptr permission settings, which may refuse it; relay a refusal instead of rewording the code. Do not start Python from the shell for this work: a new process does not have the user's objects." |

INSTRUCTIONS (B:57-77, keep nearly verbatim, adapted): "These tools work inside a Python session the user already has open, with their data loaded. Objects persist and belong to the user. Work in the session the user has open: call sessions first, and if several are listed, ask the user which one unless they named it: do not choose one yourself by its folder or label, and never mix objects across sessions. Use inspect to look before computing; never reload or recompute data that is already in memory; assign results to names and print compact summaries, not whole objects. Use python only for changes, and change objects in place under their existing names. pyptr's permission settings decide every call: when a call is refused, tell the user the line the refusal names, once, and do not reword the code to get around it. When fixing an error needs a choice only the user can make, ask one precise question instead of guessing, and never overwrite a different existing object as a stand-in. Do not run Python through the shell for work on these objects. Keep each call under four minutes; when a call times out, the session may still be running it, so do not run it again: check with inspect, and tell the user they can stop it with Ctrl-C. Each call that runs is recorded in the session's history and notebook, so do not also write that work to a script unless asked."

Session choice (never switch silently):
- explicit `session` pid must be live, else list the live ones;
- else the attached pid; if it died, refuse and ask, even if one other is live;
- else exactly one live -> attach; none -> setup line; several -> list + "Stop and ask the user which session to work in, naming each by its label and folder, unless the user already named one. Do not choose by folder, label or what the objects look like, and do not look for data files instead. Then call sessions with attach and that pid. Never mix objects across sessions."
- with >= 2 live, prefix each result `[Python session "label", pid N]`.
- session row: `"label", pid N, folder W, Python V, pyptr V, mode M, front_end, since T  [attached]`.
- none found: "No Python session is serving pyptr ... Ask the user to run this at the prompt of the session they want to work in: `import pyptr; pyptr.serve(advertise=True, mode=\"auto\")`, then call sessions again." + mode explanation + "do not start Python yourself, because a new process does not have the user's objects" + folders searched + notes. (D20 adds: use the bridge's own namespace instead; the result must say so and say it has none of the user's objects.)

Forwarding: constants TIMEOUT 280 s, ANSWER_MARGIN 12 s, overview 60 s; client tool timeout 300 s must exceed 292. One lock per pid (waiter gets "Another call ... is still running... Nothing in this call ran"). Use `http.client` (no proxies, no redirects, loopback only), connect timeout 5 s, response cap 64 MB, legacy initialize + `tools/list` check before every call. Error kinds `refused unreachable unauthorized not_found http timeout closed protocol unavailable rpc`, each with `ran` yes/no. Retry once only for refused/unauthorized/not_found (nothing ran; re-read record for the same pid). Timeout after sending: "did not answer within N s. It may still be running this code... do not run it again. Check with a quick inspect... For long jobs start them in the background (peter.bg()) and poll." Timeout before sending: "probably busy... No code was sent."

Attach header: "Attached to Python session <row>." + "Mode M: <note>". Mode notes (B:167-183): auto "changes run without asking; pyptr still refuses level-4 actions (deleting the project or files outside it, its own configuration...) and reads of registered secrets." manual "only code pyptr knows to be read-only runs... if the user wants changes, they restart the server with mode=\"auto\"." edits "read-only code and file changes inside the project or temp folder run; everything else is refused..." plan "code that only reads runs in a scratch namespace and nothing it creates is kept." Overview code prints version, cwd, imported packages, object summaries (describe), last traceback.

### 2.10 Plugin packaging

Layout (folder `mcp-bridge/`): `.claude-plugin/plugin.json`, `.codex-plugin/plugin.json`, `skills/<name>/SKILL.md`, `server.py` + `server.py.lock`, `manifest.json`, `pyproject.toml` + `uv.lock`, `server.json`, `assets/icon.png`, `README.md`, `LICENSE`, `NOTICE`. Repository root: `.claude-plugin/marketplace.json`, `.agents/plugins/marketplace.json` (Codex).

```json
// .claude-plugin/plugin.json: name, version, description, author{name}, homepage, repository, license "Apache-2.0",
//   keywords, icon "./assets/icon.png", privacyPolicyUrl, supportUrl,
"mcpServers":{"pyptr":{"command":"uv","args":["run","--locked","--script","${CLAUDE_PLUGIN_ROOT}/server.py"]}}
// .codex-plugin/plugin.json: same head, "skills":"./skills/",
"interface":{"displayName","shortDescription","longDescription","developerName","category":"Data & Analytics",
  "capabilities":["Interactive","Read","Write"],"websiteURL","privacyPolicyURL","defaultPrompt":[3 prompts],"composerIcon","logo"},
"mcpServers":{"pyptr":{"command":"uv","args":["run","--locked","--script","server.py"],"cwd":".",
  "env_vars":["PYPTR_MCP_DISCOVERY_DIR","XDG_CACHE_HOME"],"startup_timeout_sec":60,"tool_timeout_sec":300}}
// root .claude-plugin/marketplace.json
{"name":"pyptr","owner":{"name":"Wanjun Gu"},"description":"...","plugins":[{"name":"pyptr","source":"./mcp-bridge","description":"...","version":"X.Y.Z","category":"development"}]}
// root .agents/plugins/marketplace.json
{"name":"pyptr","interface":{"displayName":"pyptr"},"plugins":[{"name":"pyptr","source":{"source":"local","path":"./mcp-bridge"},"policy":{"installation":"AVAILABLE","authentication":"ON_USE"},"category":"Data & Analytics"}]}
// manifest.json (Biorouter .brxt)
{"name":"pyptr","display_name":"pyptr","description":"...","version":"X.Y.Z","entry_point":"pyptr","repository":"...","tools_count":N,"env_vars":[],"skills":[{"name":"pyptr-live-python","description":"..."}]}
// server.json (MCP Registry)
{"$schema":"https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json","name":"io.github.Broccolito/pyptr","title":"pyptr","description":"...","repository":{"url":"https://github.com/Broccolito/pyptr","source":"github","subfolder":"mcp-bridge"},"websiteUrl":"...","version":"X.Y.Z","packages":[{"registryType":"pypi","identifier":"pyptr","version":"X.Y.Z","transport":{"type":"stdio"}}]}
```
README holds `<!-- mcp-name: io.github.Broccolito/pyptr -->`. Claude's plugin directory requires `uv run --locked` (uv >= 0.5.23).

`.brxt` = zip started by Biorouter as `uv run --directory <install dir> pyptr`. Build deterministically (B/scripts/build_brxt.py): explicit allowlist, sorted paths, timestamp 2020-01-01, `create_system=3`, mode 0644, CRLF->LF, DEFLATE 9, write `SHA256SUMS`. Checks: one version across manifest, pyproject, `__init__`, README "Current version: **X.Y.Z**", both plugin.json, marketplace entry, server.json; name `[a-z][a-z0-9]*(-[a-z0-9]+)*`; bundled skills == manifest skills, frontmatter names itself, description on one line; tools count and read-only/destructive annotations match the server; no symlinks or hidden paths; upgrades never remove a skill path or change name/repository/entry point. One version for library and bridge; it moves only when the maintainer says so.

Install lines: `claude plugin marketplace add Broccolito/pyptr && claude plugin install pyptr@pyptr` (tools `mcp__plugin_pyptr_pyptr__python`); `codex plugin marketplace add Broccolito/pyptr && codex plugin add pyptr@pyptr` (new thread; `codex exec` refuses `python` without approval settings); `biorouter extension install pyptr.brxt` (tools `pyptr__python`).

Skill `SKILL.md` (B/skills/gptr-live-r, frontmatter name, description, license; 10 rules): 1 find the session, never start Python, never mix; 2 look first (inspect), never print whole large objects or person-level records unasked; 3 never reload; 4 change in place, keep names, copy irreplaceable objects first; 5 fix from traceback on a small slice then rerun the user's call, ask when the choice is theirs; 6 verify and report object changes; 7 relay refusals once, do not reword or retry; 8 calls under 4 min, do not rerun after timeout, background long work; 9 calls are already recorded; 10 do not call `peter()` from the tool (it starts a second agent with its own model).

README must state: what runs, what is read, what is sent (tool results go to the client's model provider), no telemetry, troubleshooting (no sessions; uv not on PATH for GUI apps; timeouts; refusals), limits (loopback only; Ctrl-C to stop; not a security boundary).

## 3. Lessons (rules, from DEVIATIONS.md / fixes.md / NEWS.md)

1. Read config fields by exact key; `env_vars` must never be read as `env` (D-167).
2. Never overwrite a config file that is not a JSON object; blank = empty (D-167).
3. An untrusted project entry must not shadow a user server; one failing server must not abort a listing (D-167).
4. Project MCP files of all harnesses are trust-gated; our own write keeps trust (D-299).
5. Merge by non-empty fields so `"env": {}` equals none; never lose an entry on name collision (D-299).
6. Placeholders expand once (D-090). Tool argument names must not collide with the runner's variables (D-172).
7. A tool spec is rebuilt when its server config or schema changes (D-172).
8. Unanswered probe is not proof of legacy: slow (Windows) start; re-probe after a refused initialize (D-165, CI-90). Answering elicitation re-arms the deadline; cancel from one `finally`, including during the initial send.
9. Tool-list cache keys include env/cwd or headers (D-299).
10. Server: reading a discovery record is a secret read; token never in reprs, `str`, notebooks or logs (NEWS 1.1/1.2).
11. Report the running version, not the installed one, in serverInfo and the record (NEWS 1.5.0).
12. `/mcp serve` uses the chat's mode without writing global settings (D-335).
13. Served calls get the same gate, checkpoints, recording, events and secret guard as agent calls; nested shell calls are gated as commands.
14. Waiting on a child process must not deadlock the server that the child calls back into; a served tool must not run inside another's wait.
15. Stdin pipes: write whole messages without blocking the reader (drain stdout/stderr concurrently).
16. Tell the user when a server "cannot answer now" instead of letting the client time out silently.
17. The bridge never picks a session on its own and never reruns code that may have run.

## 4. Python version

### 4.1 What disappears
TOML reader (~250 lines) -> `tomllib`; JSON ASCII/bignum writer -> `json.dumps` (ensure_ascii default, `allow_nan=False`); schema coercion (~100) -> `default=` hook (`.item()`, `.tolist()`, DataFrame `to_dict("records")`, datetime `isoformat`, set -> list; anything else TypeError); reactor pumping -> threads and `queue`; weak refs, seed preservation, httpuv/later/openssl, CRAN special cases, idle-prompt-only serving, `attach.R`, `discovery.probe_r`, R string quoting, legacy inspect. `Rscript` command mapping: drop (use PATH).

### 4.2 Files and budget (`src/pyptr/mcp/`)
`config.py` ~230, `client.py` ~480 (conn, stdio, http, era), `namespace.py` ~180 (members, catalog), `server.py` ~300 (dispatch, HTTP, record), `bridge.py` ~230 (stdio, discovery read, forwarding, setup tools), `__init__.py` ~20. About 1450, plus ~200 MCP-relevant OAuth lines in `auth.py`, plus ~150 build script outside `src`.

### 4.3 Signatures
```python
# config.py
@dataclass(frozen=True)
class ServerSpec: name: str; transport: str|None; command: str|None=None; args: tuple=(); env: Mapping={}; headers: Mapping={}
    cwd: str|None=None; url: str|None=None; timeout: float=60; protocol: str="auto"; exposure: str|None=None
    tool_exposure: Mapping={}; enabled: bool=True; trusted: bool=False; oauth: Mapping|None=None
    source: str=""; path: str=""; also_in: tuple=(); needs_input: bool=False; startable: bool=True
def sources(project) -> list[tuple[str, str, Path, str]]
def load(project=None) -> dict[str, ServerSpec]
def expand(value: str, project) -> str
def mcp_add(name, command=None, args=(), url=None, env=None, headers=None, exposure="python", timeout=60, scope="user") -> ServerSpec
def mcp_remove(name, scope="user") -> bool
# client.py
def connect(spec) -> Connection
class Connection:                      # .era .version .instructions .alive
    def request(method, params=None, *, timeout=None, on_progress=None) -> dict
    def tools(refresh=False) -> list[dict]
    def call(tool, arguments, *, timeout=None) -> Result   # content, structured, is_error, text, images, elapsed
    def close()
# namespace.py
class McpNamespace: __getattr__/__getitem__/__dir__/__repr__      # ServerNamespace likewise
def make_tool(spec, tool) -> Callable          # __signature__ (inspect.Signature), __doc__, __name__
def catalog(specs, budget=1500) -> str|None
# server.py
def serve(tools=DEFAULT, ns=None, port=None, stop=False, mode=None, advertise=False) -> ServerHandle|None
def dispatch(message: dict, target: Target) -> dict
# bridge.py
def main(argv=None) -> int                     # `pyptr mcp`
def scan(dirs) -> tuple[list[Record], list[str]]
```
`pyptr.mcp` is both a function (listing) and the package name `pyptr.mcp`: name the package `pyptr/_mcp/` or export the function from it as a callable module attribute; do not let one shadow the other.

### 4.4 Client threading
Synchronous API. stdio: `subprocess.Popen(..., start_new_session=True)` with one reader thread per pipe feeding a `queue.Queue`; the caller waits in 0.1 s slices (Ctrl-C works on every OS). HTTP: `httpx.stream`, read timeout = hard deadline; SSE split by blank lines. `atexit` closes connections; no thread or process before first use. A lock per connection (sub-agent threads share it).

### 4.5 Server
`http.server.ThreadingHTTPServer(("127.0.0.1", port))` in a daemon thread. No `mcp` SDK, no asyncio.

### 4.6 Where served code runs (decide in CONTRACT.md)
R could only serve at an idle prompt. Python can run served calls on the server thread while the REPL or a Jupyter kernel is idle or busy. Required:
- one re-entrant session lock taken by every code evaluation (agent loop, served call), so calls are serialised; a waiting client gets a clear "busy" message;
- stdout/stderr capture must be per thread (proxy `sys.stdout`), never `contextlib.redirect_stdout`, or the user's prints leak to the client;
- the audit-hook gate must be keyed by a `ContextVar`/thread id so the user's own code and the server's own sockets are not gated;
- matplotlib: capture with the Agg canvas; cwd, `warnings` and `pyplot` state are process-global;
- timeout is best effort (`PyThreadState_SetAsyncExc`; cannot stop a C call); document "Ctrl-C does not reach served code", or offer a main-thread mode (`pyptr.serve(block=True)` pumping a queue), which `pyptr serve` scripts need anyway to stay alive;
- thread-bound objects (sqlite3, GUI) raise off the main thread; say so in the error.

### 4.7 inspect in Python
Python has no reliable static read-only test: attribute access, `repr`, operators and comprehensions can run user code. Use the manual-mode allowlist (D7: names, literals, attribute reads, subscripts, known pure builtins and `.head()/.describe()/.info()`-like methods, no assignment, no call of user functions) plus the audit hook refusing every write/process/network event while it runs. State that it is advisory. Evaluate in a scratch overlay so bindings do not persist.

## 5. Tests worth porting (offline; a fixture stdio server and fixture HTTP server, both eras)

Config
- `${A}` set to "${B}" expands to literal "${B}"; `${UNSET:-${workspaceFolder}/d.db}` -> project path; unbalanced `{` default stays; `${env:HOME}`, `${userHome}`.
- Codex TOML with `env_vars=["K"]`, `bearer_token_env_var="T"`, `tool_timeout_sec=90`, `enabled_tools=["a"]` -> env K `${K}`, header `Bearer ${T}`, timeout 90, `{a: python, *: hidden}`.
- claude-code `timeout: 30000` -> 30 s; cursor 30000 -> 30 s; cursor 45 -> 45 s; pyptr 45 -> 45 s.
- identical server in cursor and codex -> one entry with `also_in`; `env:{}` still merges; same name different command -> `codex_name`, then `_2`.
- untrusted project: project entries `startable=False`, listed `untrusted`, user entry of same name wins.
- `mcp_add` rejects name "a b", both command and url, literal `sk-...` value; blank mcp.json ok; `[1]` file never rewritten; unknown keys preserved.
- broken JSON in one source -> diagnostic, others load.

Client
- modern fixture: found by probe, no `initialize` sent; legacy fixture: probe error then initialize + initialized notification.
- cached era stale in both directions over both transports -> one re-probe, call succeeds; `tools/call` errors never trigger it.
- probe answered late then `initialize` refused -> probed again; `protocol: modern` waits full timeout.
- progress keeps a 1 s timeout call alive for 3 s; no progress -> timeout and `notifications/cancelled` recorded by the server; Ctrl-C likewise.
- elicitation accept/decline (no person) and time waiting does not time out; `roots/list` answered; `sampling/createMessage` gets -32601; 6th `input_required` errors.
- pagination; unnamed tool dropped; list_changed refreshes; bad `x-mcp-header` drops tool (modern HTTP only); non-ASCII header value base64.
- stderr with a token is redacted in the log; log rotates at 5 MB; non-JSON stdout ignored.
- child env contains no `ANTHROPIC_API_KEY`; contains declared env.
- HTTP 401 -> one refresh retry then sign-in error naming `pyptr.login("mcp:x")`; 404 with session -> re-initialise once; a tool call is POSTed exactly once on 500.
- OAuth: wrong issuer, no S256, wrong state, wrong iss, other `resource` all refused.

Namespace
- tool with args `tool`, `server`, `class`, `max-results` callable; missing required raises; None omitted.
- `peter.mcp.github` does no I/O; `dir()` connects; hidden tool -> AttributeError listing available.
- wire name of a 100-char tool is 64 chars and stable. Foreign server absent from the prompt but callable; budget trimming drops least recently used descriptions first.

Server
- each HTTP status of 2.7 (404, 403 origin `http://evil`, 401, 405, 400 parse/-32020/-32600, 404 session, 202 notification).
- both eras: initialize, discover, list, call; unknown tool -32602; unsupported modern version -32022.
- `python` call `x = 1` changes the served namespace; object persists across calls; `inspect` of `x = 2` refused and `x` unchanged; `inspect` of `df.head()` allowed.
- manual mode: write refused with the "nobody can approve" text and a console notice; plan mode: nothing persists; secret read refused; `open(record_path)` refused in auto.
- second `serve()` returns same handle; other port/mode errors; stop revokes token (401) and removes the record.
- record mode 0600 in 0700 dir; handle and snippets reprs contain no token.
- served call recorded on the dedicated session and notebook; refused and plan calls not.

Bridge
- reader rejects: symlink, 0644, other owner, pid != name, `http://example.com`, format 2, 65 KiB; dead pid and closed port skipped with a note; never signals on Windows.
- one live session auto-attaches; two -> asks; attached dies with one other live -> refuses to switch.
- timeout after send -> "do not run it again", no retry; 401 before run -> re-read record, one retry.
- stdio: parse error -32700, cancelled request gets no reply, `--version`.
- build: two builds give identical bytes; a version mismatch refuses; tool annotations checked.
