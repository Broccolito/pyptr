# Port brief 09: setup, credentials, .env, OAuth, settings, trust, egress, options

Source: gptr (R). Paths below are `R/...` unless stated; `file:line` points at the function.
"Planned" = `dev/progress/setup-plan.md` / `stateful-plan.md` (2026-12-28): the maintainer's newest
decisions, **not yet in the R code**; they win. `dev/progress/shrink-plan.md` is an unapproved proposal.
Marks: **K** keep, **S** simplify, **D** drop.

## 1. What the user sees

### 1.1 `setup()` (planned; D21). One call for every provider and both default models

| You want | Python | chat |
|---|---|---|
| Choose from a list | `pyptr.setup()` | `/setup` |
| Set up a provider | `pyptr.setup("openai")` | `/setup openai` |
| Default chat model | `pyptr.setup("openai/gpt-6.2-sol")` | `/setup openai/gpt-6.2-sol` |
| System 1 model | `pyptr.setup("jev")` | `/setup jev` |
| Local System 1 | `pyptr.setup("ollama/clef-flash")` | same |
| Chat model as System 1 | `pyptr.setup("emulate:anthropic/claude-haiku-5-5")` | same |
| Key in a file | `pyptr.setup("openai", key="~/keys/openai.txt")` | type the path at the key prompt |
| From a script | `pyptr.setup("azure", key="~/keys/azure.txt", url="https://lab.openai.azure.com", ack=True)` | |

The first `peter()` opens the list by itself when no model is ready; if one is ready it just starts.

Transcript (Azure):
```
Prompts and session context will go to Azure OpenAI. Allow this from now on? y
Azure OpenAI endpoint: https://lab.openai.azure.com
Azure OpenAI API key (or the path of a file that holds it): ********
Stored on this computer.
Deployment name (blank skips): gpt-6
Default chat model: azure/gpt-6
```

| Provider | Asks for |
|---|---|
| Anthropic, OpenAI, Google, Groq, DeepSeek, Mistral, Together, xAI, Cerebras, Fireworks | API key |
| OpenRouter | browser sign-in, or API key |
| Azure OpenAI | endpoint, API key, deployment name |
| Amazon Bedrock | AWS region (blank: `us-east-1`), API key |
| Other OpenAI-compatible (vLLM included) | address, API key if it has one |
| Ollama, LM Studio, llama.cpp | nothing; pick an installed model |
| Claude Code, Codex | nothing; check signed in, else name the login command |
| TypeSafe (Jev), Jev on OpenRouter, Jev on Vercel | API key |

Rules (all **K**):
- Key typed hidden. Then verified by the provider's model list (free). **A refused key is not saved; the previous key stays.**
- `key=` accepts a path to a file holding the key, or the key itself (help text says it then stays in shell/REPL history).
- When the model says "set up OpenAI", Peter calls `peter.setup("openai")`; the user approves once and answers the same questions. **The model may pass only the provider/model name, never `key`, `url` or `ack`.**
- Outside agents (MCP server guide): ask the user for consent, never read the key, run `pyptr setup anthropic --key ~/keys/anthropic.txt --ack`. A running session picks the new key up without restart (so re-read the store on use). Setting a key inside a live session from another agent is refused, and the refusal shows this command line.
- A saved System 1 model is used by `peter(question, x, choices=...)` without `model=`.
- Errors name the fix: `No key for OpenAI. Run pyptr.setup("openai").`
- Where input cannot be hidden, ask for a key-file path. (Python: `getpass` works in terminals; Jupyter `getpass` also hides input, so this fallback is only for a truly non-interactive stdin.)

### 1.2 Other public functions

| gptr | Meaning | Python | Mark |
|---|---|---|---|
| `gptr_login(provider, method=auto/oauth/key, scope=user/session/keyring, slot=NULL)` | store a credential for a provider or `"mcp:<server>"` | `pyptr.login(...)` | **K** (shares code with setup). Returns True, or a falsy status `skipped`/`cancelled` |
| `gptr_logout(provider)` | remove stored credential (and `mcp:x:env:*` slots), forget access token; True if removed | `pyptr.logout` | **K** |
| `gptr_env(path=".env", aliases, set_env=True, override=False, quiet=False)` | load a .env; report names + fingerprints, never values | `pyptr.load_env(...)` | **K** (guides stop advertising it) |
| `gptr_config(..., .scope)` | read effective settings with source layer; set keys in one scope | `pyptr.config(...)` | **K** |
| `gptr_trust(path=".", trust=NULL)` | read (True/False/None) or record project trust | `pyptr.trust(path, trust=None)` | **K** |
| `gptr_init(path, instructions, gitignore)` | create `.gptr/` | `pyptr.init(path)` | **S**: sessions are on by default (D12); init only adds settings + instructions template |
| `gptr_providers(check=False, check_login=False)` | table: id, type, api, credential (`NAME #fp`), source, status, default_model, egress, version[, login] | `pyptr.providers()` | **K**, drop `source`/`version` columns if small |
| `gptr_redact(x, profile)`, `gptr_scrub(paths, dry_run=True, error=False)` | redact text; find/rewrite secrets already in files | `pyptr.redact`, `pyptr.scrub` | **K** |

`gptr_login` exact behaviour (auth-oauth.R:780): needs a person (else `noninteractive` error). Before input, show destination and storage; for key entry blank or `/skip` skips, `/cancel`, Ctrl-C cancels (the words are matched case-insensitively and never stored as a key). Ctrl-D counts as blank. Prompt: `"<what>\nDestination: <url>\nStorage: <where>.\nEntering the credential authorizes this destination and storage. Leave blank or type /skip to skip; type /cancel, dismiss or interrupt to cancel."` Browser flows first offer `Continue to sign in / Skip / Cancel`. Storage names: `auth.json on this computer`, `this Python process only (no credential file)`, `the native OS credential store, through keyring`, `its existing keyring item (auth.json keeps the reference)`. Result message: `Stored the credential for <key> in <store>.` or `Skipped|Cancelled: no credential was stored for <key>.` Model code may call neither login nor logout.

Console commands touching this area: `/setup` (planned), `/model [ref]`, `/mode [plan|manual|edits|auto|yolo]`, `/permissions [<verb> <rule>]` (verbs allow, ask, deny, remove; this session), `/doc [path]`, `/status`, `/compact`. There is no `/login`, `/trust`, `/config`.

Old first-run chooser (console-repl.R:1283: menu Codex CLI / Claude Code CLI / manual instructions, saves `model` at user scope) is **D**: `setup()` replaces it.

`gptr_init` side behaviours: without `path`, asks `Create .gptr/ in <root>?` (errors if nobody can answer); creates `skills/ agents/ prompts/`, `settings.json` = `{"version": 1}`, instructions file (`vignette.Rmd` template with headings "Data", "Conventions", "Do not"; "text only, nothing here is executed"; a line `@AGENTS.md` includes that file), `.gitignore` (lines: `sessions/ cache/s2/ cache/tmp/ checkpoints/ artifacts/*/v*/data/ artifacts/*/run/ locks/ *.lock/ settings.local.json transcripts/`); never overwrites; then asks the trust question. `.Rbuildignore` handling is **D**.

## 2. Mechanism

### 2.1 Providers and credential variables (provider-registry.R:12; s1-client.R:820)

| id | wire api | base URL | key variable(s), in order | notes |
|---|---|---|---|---|
| anthropic | anthropic-messages | https://api.anthropic.com | ANTHROPIC_API_KEY | refuses `sk-ant-oat...` tokens |
| openai | openai-responses | https://api.openai.com/v1 | OPENAI_API_KEY | |
| google | google-generative-ai | https://generativelanguage.googleapis.com/v1beta | GEMINI_API_KEY, GOOGLE_API_KEY | |
| openrouter | openai-completions | https://openrouter.ai/api/v1 | OPENROUTER_API_KEY | extra headers `HTTP-Referer`, `X-OpenRouter-Title` |
| groq | openai-completions | https://api.groq.com/openai/v1 | GROQ_API_KEY | |
| deepseek | openai-completions | https://api.deepseek.com | DEEPSEEK_API_KEY | |
| mistral | openai-completions | https://api.mistral.ai/v1 | MISTRAL_API_KEY | |
| together | openai-completions | https://api.together.ai/v1 | TOGETHER_API_KEY | |
| xai | openai-completions | https://api.x.ai/v1 | XAI_API_KEY | |
| cerebras | openai-completions | https://api.cerebras.ai/v1 | CEREBRAS_API_KEY | |
| fireworks | openai-completions | https://api.fireworks.ai/inference/v1 | FIREWORKS_API_KEY | |
| ollama | openai-completions | http://127.0.0.1:11434/v1 | none | local |
| lmstudio | openai-completions | http://localhost:1234/v1 | none | local |
| llamacpp | openai-completions | http://127.0.0.1:8080/v1 | none | local |
| vllm | openai-completions | http://localhost:8000/v1 | VLLM_API_KEY (optional) | local |
| azure | openai-completions | env `AZURE_OPENAI_ENDPOINT` → `{value}/openai/v1` (not doubled if already suffixed) | AZURE_OPENAI_API_KEY | header `api-key`; model = deployment name |
| bedrock | openai-completions | `https://bedrock-runtime.{region}.amazonaws.com/openai/v1`; region = AWS_REGION, AWS_DEFAULT_REGION, else `us-east-1` | AWS_BEARER_TOKEN_BEDROCK | SigV4 variant: AWS_SECRET_ACCESS_KEY + AWS_ACCESS_KEY_ID [+ AWS_SESSION_TOKEN], never from the store |
| typesafe | typesafe-system-one | https://api.typesafe.ai/v1/ | TYPESAFE_API_KEY | classifier |
| openrouter-jev | typesafe-system-one | https://openrouter.ai/api/v1/ | OPENROUTER_API_KEY | classifier, model `typesafe/jev-1.13` |
| vercel-jev | typesafe-system-one | https://ai-gateway.vercel.sh/typesafe/v1/ | AI_GATEWAY_API_KEY | classifier, model `typesafe-ai/jev` |
| claude-cli, codex | CLI | — | their own login | |

Base URL: setting `providers.<id>.base_url` > record > env template (provider-registry.R:393). Azure with no URL: "Provider azure has no valid base URL: set AZURE_OPENAI_ENDPOINT ... or providers$azure$base_url".

Key verification / listing requests (provider-registry.R `provider_models`): Anthropic `GET /v1/models?limit=1000`, headers `x-api-key`, `anthropic-version: 2023-06-01`; Google `GET /models?pageSize=1000`, `x-goog-api-key`; Azure `GET /models`, `api-key`; all others `GET /models`, `Authorization: Bearer`; LM Studio `/api/v1/models`. Max 4 pages, 4 s total, 8 MiB. Listings on some gateways are public (OpenRouter), so a 200 does not prove the key: use an authenticated endpoint there (e.g. `GET /api/v1/key`, verify before relying). TypeSafe gateways have no TypeSafe listing.

Status strings: `ready`, `no key`, `no base url`, `invalid base url`, `disabled`, `error`, `reachable (HTTP n)`, `unreachable`. `check=True` probes `<base>/models` without credentials, 2 s, one attempt. Listing only *reads* credentials (never registers/binds); one broken provider marks its row, never the whole table.

Claude/Codex login check (cli-common.R:251): first confirm from `--help` that the subcommand exists (else an old CLI treats words as a chat prompt); then `claude auth status` (JSON `{"loggedIn": true}` + exit 0 = signed in; `false` + exit 1 = not) or `codex login status` (exit 0 and a line starting `Logged in using ` = signed in; exit 1 and line `Not logged in` = not). 3 s timeout each; anything else `unknown`. Never show raw output. Login commands to name: `claude auth login`, `codex login`.

### 2.2 Default model resolution (catalog-models.R:935)

- chat: setting `model` → first of anthropic, openai, google with a key and not disabled → its reviewed default → `claude-cli/default` if CLI available → `codex/default` → error.
- system1: setting `system1` → typesafe if key → a verified local decision model already discovered.
- small: `small_model` → the chat provider's `small` default → the chat model.
- Defaults (catalog data, not code): anthropic `claude-sonnet-5-5` / small `claude-haiku-5-5`; openai `gpt-6.2-sol` / `gpt-6-luna`; google `gemini-4-hydrogen` / `gemini-3.5-flash-lite`; typesafe system1 `jev-latest`.
- Aliases: `sonnet opus haiku` (anthropic families), `gemini flash` (google), `gpt` (openai gpt-sol), `jev`→`typesafe/jev-latest`, `claude_code`→`claude-cli/default`, `codex`→`codex/default`. A provider named alone means its reviewed default.
- Saving an unknown model ref is allowed with a warning that names the undo call.

### 2.3 Credential resolution order (provider-registry.R:514)

1. provider's `auth` function (plugin) → 2. vault (registered handles, includes trusted .env) → 3. credential store (session record, then auth.json/keyring) → 4. environment variable (registered for redaction and bound to the provider origin at first use). Anthropic skips an env var whose value starts `sk-ant-oat` and, if nothing else, errors: `<VAR> holds a Claude subscription OAuth token (sk-ant-oat...), which the API provider refuses; use an API key, or model = "claude_code" for the subscription CLI.`
No key error: `No credential found for provider <id>. Set <VARS> or store one with login()` (class no_key, fields provider, variables).

**Trap:** session start registers every secret-named env var in the vault (step 2) under its variable name, so in practice an exported key beats a key saved by `login`/`setup` (the user sets a new key and the old env one is still sent). pyptr should order by intent: explicit session login > stored login/setup > project .env > environment, and `setup` should say when an env var is being overridden.

**Origin binding** (auth-secrets.R:293): each secret is bound to `scheme://host:port` (https/wss→443, http/ws→80; host lower-cased). Materialising it for another origin raises `The credential NAME is bound to X and is never sent to Y.` HTTP never follows redirects (`follow_redirects=False`). A stored record with `endpoint_hash` (sha256 of the configured endpoint) that no longer matches is ignored → must log in again.

### 2.4 Credential store (auth-store.R; contract §11.8)

`<user config dir>/auth.json`, one JSON object keyed by provider id, `mcp:<server>` or `mcp:<server>:env:<SLOT>`:
```json
{"anthropic":  {"type":"api_key","keyring":{"service":"pyptr","username":"anthropic"}},
 "openrouter": {"type":"api_key","key":"...","resource":"https://openrouter.ai/api/v1","endpoint_hash":"<sha256>"},
 "mcp:github": {"type":"oauth","issuer":"...","client_id":"...","token_endpoint":"...","expires":1759100000000,
                "resource":"https://api.example.com/mcp","scope":"...","binding":"<sha256>",
                "keyring":{"service":"pyptr","username":"mcp:github","field":"refresh"}},
 "mcp:srv:env:SERVICE_TOKEN": {"type":"env","key":"...","slot":"SERVICE_TOKEN","binding":"<sha256>","resource":"https://<sha256>.stdio.invalid"}}
```
- Secret fields: `key refresh access access_token refresh_token id_token token client_secret`. `access, access_token, id_token` are never written (memory only).
- File 0600, dir 0700 (Windows: profile ACL). umask 077 before creating anything. Write = temp file (0600) + atomic rename, under a lock.
- Lock: `mkdir <path>.lock/` with file `pid` = "pid creation_time"; 50 tries × 100 ms; stale if older than 30 s or holder dead/pid reused; unreadable pid file or vanished lock is NOT stale. Error "locked by another process; try again".
- `scope="session"` records live only in memory and shadow stored ones until logout/exit.
- `scope="keyring"` requires a native backend (macOS Keychain, Windows Credential Locker, Secret Service); never fall back silently to file/env backends; only a reference goes to auth.json. keyring service name = package name.
- A malformed auth.json is an error on write and on explicit read, but lookups fail soft (session credentials still work).
- Never read other tools' credential files.

### 2.5 .env (auth-dotenv.R:93, :192)

Parser: reject NUL bytes (binary); strip UTF-8 BOM; CP1252 fallback; CRLF/CR → LF; skip blank and `#` lines; strip leading `export `; line regex `^([A-Za-z_][A-Za-z0-9_.-]*)[ \t]*=(.*)$` (other lines → `bad_lines` numbers). Value: `\s+#...` after `=` means empty; quoted `"` or `'` may span lines; closing regex `"`: `^((?:[^"\\]|\\.)*)"[ \t]*(#.*)?$`, `'`: `^([^']*)'[ \t]*(#.*)?$`; double quotes decode `\n \r \t \" \\ \$` (others kept); unquoted: ` #` starts a comment (`a#b` is data), trailing blanks trimmed.

Aliases: built-in `TYPESAFE_API_KEY ← jev-key, JEV_KEY, JEV_API_KEY, TYPESAFE_KEY`; plugins may add. Match on canonical form `upper(re.sub('[^A-Za-z0-9]','_',name))`. A line spelled exactly as the canonical name wins over an alias; otherwise the last wins; losers marked `duplicate`.

Load: register secrets (all variables except those with a non-secret suffix) in the vault; export canonical names to `os.environ` unless `set_env=False`; do not override set vars unless `override`. A key-like variable (`(API_?KEY|APIKEY|TOKEN)$`) whose value has whitespace, control or non-ASCII is refused (`skipped`, reported as bad line). Reloading a file deactivates its previous values (still redacted). Report columns: name (as spelled), variable, secret, fingerprint (`sha256[:6]`), action (`set registered skipped duplicate`), bad_lines. Message: `Loaded N variable(s) from <file>: VAR #abc123 (from jev-key) [skipped], ...`.

Automatic discovery: **only trusted projects**, files `<root>/.pyptr/.env` then `<root>/.env` (first wins), registered in memory, **never exported**; one notice per file version listing names and fingerprints.

### 2.6 Secrets and redaction (auth-secrets.R, auth-redact.R; may be shared with a redaction brief)

```
secret_name_re  = (API_?KEY|ACCESS_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|PRIVATE_?KEY|COOKIE|(^|_)PAT$|(^|_)KEY$)
nonsecret_suffix= (_(FILE|PATH|DIR|HOME|URL|URI|HOST|PORT|USER|USERNAME|MODEL|REGION|LEVEL|SOCK)|(?<!KEY)_ID)$
nonsecret_names = SSH_AUTH_SOCK GPG_AGENT_INFO XAUTHORITY PWD OLDPWD
```
- A handle type (`Secret(name, fp, origin)`, repr `<secret NAME #fp>`, str `[secret:NAME]`) is what flows around; values live only in one vault dict.
- At session start register every secret-looking env var (len ≥ 8) and passwords inside `*_PROXY` URLs.
- Redact literal values plus derived forms: URL-encoded, JSON-escaped, base64 at the 3 offsets (values ≥12 chars; std and urlsafe), LF form of CRLF values; minimum 8 chars; longest first. Marker `[secret:NAME]`; never rewrite inside a known marker.
- Then pattern rules (marker names):

| name | pattern (Python `re` compatible) |
|---|---|
| private-key | `-----BEGIN[ A-Z0-9_-]{0,100}PRIVATE KEY(?: BLOCK)?-----[\s\S]*?-----END[ A-Z0-9_-]{0,100}PRIVATE KEY(?: BLOCK)?-----` |
| anthropic-key | `(?<![A-Za-z0-9_-])sk-ant-[a-z]{2,8}[0-9]{2}-[A-Za-z0-9_-]{16,}` |
| api-key | `(?<![A-Za-z0-9_-])sk-(?:proj-\|svcacct-\|admin-\|or-v1-)?[A-Za-z0-9_-]{20,}` |
| google-api-key | `(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])` |
| github-token | `(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,}\|github_pat_[A-Za-z0-9_]{22,})` |
| slack-token | `(?<![A-Za-z0-9])(?:xox[abpers]-[A-Za-z0-9-]{10,}\|xapp-[0-9]-[A-Za-z0-9-]{10,})` |
| hf-token | `(?<![A-Za-z0-9_])hf_[A-Za-z0-9]{30,}` |
| aws-access-key | `(?<![A-Z0-9])(?:AKIA\|ASIA)[A-Z2-7]{16}(?![A-Z0-9])` |
| jwt | `(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*` |
| auth-header | `(\b(?:[Bb]earer\|BEARER\|Basic\|BASIC)[ \t]+)(?:(?=[A-Za-z._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{16,}\|[A-Za-z0-9._~+/=-]+\[secret:[^\]]+\][A-Za-z0-9._~+/=-]*\|\[secret:[^\]]+\][A-Za-z0-9._~+/=-]+)` → `\1[secret:auth-header]` |
| url-password | `(\b[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@\[]+:)[^/\s@\[]{3,}(@)` → `\1[secret:url-password]\2` |
| named-secret (files and model context only) | `(?<![A-Za-z0-9_])([A-Z][A-Z0-9_]*(?:API_?KEY\|ACCESS_?KEY\|SECRET\|TOKEN\|PASSWORD\|PASSWD\|PASSPHRASE\|CREDENTIALS?\|PRIVATE_?KEY)[A-Z0-9_]*)([ \t]*[=:][ \t]*\|[ \t]{2,})(["']?)(?=[A-Za-z._~+/=-]*[0-9])([A-Za-z0-9._~+/=-]{12,})` → `\1\2\3[secret:\1]` |

(`\|` above is table escaping; use `|`.) Sinks: session files, notebooks, caches, wire logs, console stream, prompts, System 1 inputs, child output. Streaming holds back a tail that could be part of a secret (trailing token run, `Bearer `, partial URL userinfo/PEM header, prefix of a known literal); past 4096 held chars it **fails closed**. History code: a string literal equal to a secret is rewritten to `os.environ["NAME"]` and the cell flagged "needs secrets that are not recorded". Opaque replay fields (thinking signatures, image data) are never altered. Late registration of a value already in a live session warns: rotate it and run scrub.

Secret-read guard (asks even in auto): reading a registered secret env var; dumping the environment; reading `.env`, `.env.*`, `*.env`, `auth.json`, the MCP server discovery file (`serve-<pid>.json`), or a file loaded by load_env; sending any of those over the network (asks even in yolo).

### 2.7 Child-process environments (auth-childenv.R:40) **K, smaller**

Profiles: `mcp` (allowlist), `helper`/shell (inherit minus secret-named and secret-containing vars; set `NO_COLOR=1 TERM=dumb PAGER=cat GIT_PAGER=cat GIT_TERMINAL_PROMPT=0 PYTHONIOENCODING=utf-8 PYTHONUNBUFFERED=1`), `cli-claude` (inherit; keep CLAUDE_CODE_OAUTH_TOKEN, CLAUDE_CONFIG_DIR, CLAUDE_SECURESTORAGE_CONFIG_DIR, CLAUDE_CODE_GIT_BASH_PATH; drop `^(CLAUDECODE$|CLAUDE_CODE_|CLAUDE_AGENT_SDK_|CLAUDE_PID$)`; remove billing vars ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, ANTHROPIC_PROFILE, ANTHROPIC_BASE_URL, ANTHROPIC_FEDERATION_RULE_ID, ANTHROPIC_ORGANIZATION_ID, CLAUDE_CODE_USE_BEDROCK/VERTEX/FOUNDRY, with one notice "Removed X from the environment the claude CLI runs in"), `cli-codex` (keep CODEX_HOME; drop `^(CODEX_MANAGED_|CODEX_SANDBOX)`; billing OPENAI_API_KEY, CODEX_API_KEY, CODEX_ACCESS_TOKEN, OPENAI_BASE_URL), `artifact`/app (inherit minus secrets). POSIX allowlist base: `HOME LOGNAME PATH SHELL TERM USER TMPDIR` plus `TZ LANG LANGUAGE LC_* HTTP(S)_PROXY NO_PROXY (both cases) SSL_CERT_FILE SSL_CERT_DIR CURL_CA_BUNDLE REQUESTS_CA_BUNDLE NODE_EXTRA_CA_CERTS JAVA_HOME XDG_*`; Windows: `APPDATA COMSPEC HOMEDRIVE HOMEPATH LOCALAPPDATA PATH PATHEXT PROCESSOR_ARCHITECTURE PROGRAMDATA PROGRAMFILES* SYSTEMDRIVE SYSTEMROOT TEMP TMP USERNAME USERPROFILE WINDIR`. Passing a provider's key to a worker is explicit and origin-checked. R startup-file machinery is **D**.

### 2.8 OAuth (auth-oauth.R)

Only two users: OpenRouter (provider) and MCP HTTP servers.
- **OpenRouter PKCE** (returns a permanent key): open `https://openrouter.ai/auth?callback_url=<uri>&code_challenge=<S256>&code_challenge_method=S256`; callback path `/callback/<16 hex random>` (no state, so only the full redirect URL with that path is accepted, also when pasted); then `POST https://openrouter.ai/api/v1/auth/keys` JSON `{"code","code_verifier","code_challenge_method":"S256"}` → `{"key": ...}`. Store as api_key.
- **MCP**: discovery (RFC 9728): `resource_metadata` from the `WWW-Authenticate` challenge, then `<origin>/.well-known/oauth-protected-resource<path>`, then `<origin>/.well-known/oauth-protected-resource`; needs `authorization_servers`; a `resource` field that differs (ignoring a trailing slash) from the URL asked → refuse. AS metadata: for an issuer with path try `/.well-known/oauth-authorization-server<path>`, `/.well-known/openid-configuration<path>`, `<path>/.well-known/openid-configuration`; else the two root URLs. Refuse if `issuer` differs, `code_challenge_methods_supported` missing or without `S256`, or endpoints missing. Scopes: configured + challenge `scope`, else `scopes_supported`.
- Dynamic registration (RFC 7591): `{"client_name":"pyptr","redirect_uris":[uri],"grant_types":["authorization_code","refresh_token"],"response_types":["code"],"token_endpoint_auth_method":"none","application_type":"native"[,"scope"]}`; no registration endpoint → configured clientId, else ask.
- Authorize: `response_type=code client_id redirect_uri scope state(16 random bytes hex) code_challenge code_challenge_method=S256 resource` (RFC 8707), appended with `?` or `&`. Verifier = base64url(32 random bytes), no padding.
- Listener on 127.0.0.1 only (configured `callbackPort` else a free port); path `/callback`; 404 other paths/methods, 409 second hit, 400 wrong state; page "Signed in. You can close this page and return to Python."; wait 300 s. If it cannot run (or inside a tool call), the user pastes the final address through hidden input. No hidden input → refuse *before* opening the browser.
- Redirect checks: scheme/host/port/path equal; `error` → "declined"; `state` equal; `iss` equal if present, required if `authorization_response_iss_parameter_supported`; `code` non-empty. Query split at the first `=`.
- Token: POST form `grant_type=authorization_code code redirect_uri code_verifier client_id resource`. Expiry = now + (expires_in or 3600) − 300 s (ms). Use if >60 s left. Refresh: `grant_type=refresh_token refresh_token client_id resource`, timeout 20 s (< the 30 s stale lock), under a per-key lock, **re-reading the store inside the lock** (rotating refresh tokens). 30 s HTTP timeouts, one attempt, no redirects.
- A record is used only for its `resource` origin and server `binding`. An MCP tool needing sign-in fails naming `pyptr.login("mcp:<name>")`; never opens a browser by itself.

### 2.9 Settings (gptr-config.R:33, :924)

Scopes: `session` (in-process), `project` (`.pyptr/settings.json`), `user` (`<config>/settings.json`), plus `user_project` (`<config>/projects/<sha256(path key of root)[:16]>.json`, holds that project's "always allow" rules and record consent; lives outside the tree so it cannot arrive by clone). Default write scope: project if `.pyptr/` exists else session. Layers low→high: defaults < user < project < user_project (permissions only) < options < session < call arguments. **Drop the options layer** (R artefact).

Merge: objects merge recursively; arrays/scalars replace; explicit `null` in a file is a value (disables `compact_at`); `config(k=None)` removes the key from that scope. Dotted keys (`budget.cost`) resolve inside objects. A writer re-reads the file under the lock, refuses to rewrite a non-object file, preserves unknown keys; readers treat a bad file as empty with a diagnostic. Unknown key → error. Setter returns previous values of that scope.

| key | default (R code) | notes for pyptr |
|---|---|---|
| version | 1 | K |
| model, small_model, system1 | null | K (`system1` may be `emulate:<ref>`) |
| mode | "auto" | choices plan<manual<edits<auto<yolo |
| preset | "standard" | minimal, readonly, extended |
| tools | {} | enable, disable, presets{model glob: preset} |
| permissions | {} | allow, ask, deny |
| context | "summary" | none<names<summary |
| record | "ask" (off<ask<auto) | S: planned/D12 = on |
| replay | "auto" | auto, replay, live, record |
| transcript | "ask" | D (one recording system) |
| plugins, filters | [] | filters `-builtin:x`, `-plugin:x`, `-<kind>:<name>`, `+` undoes |
| skills | {budget:1500, paths?} | |
| mcp | {exposure:"r", budget:1500, import:[claude-code,claude-desktop,codex,cursor,vscode,pi]} | exposure values r/direct/deferred/hidden (r→python) |
| subagents | {max_depth:1,max_active:8,max_workers:null,max_cli:4,max_tasks:8} | S |
| output_tokens | null | D (unused) |
| plot | {width:768,height:512,res:120} | K |
| budget | {tokens:2000000,cost:5,turns:null} | **planned: no default limit** |
| cache | {ttl:"gap"} | gap, 5m, 1h |
| compactor | "checkpoint" | |
| compact_at | 200000 | **planned: [0.6, 200000]**: ≤1 = window share, >1 tokens, earliest wins, inf = never |
| checkpoint | "on" | on, files, off |
| undo | {capture_max:1e8,memory:1e9,disk:2e9,turns:20} | |
| doc | {outputs:true, output_lines:12} | |
| cache_commit | {s1:true,s2:false} | |
| ui, frontend | null | S/D |
| type_ahead | "steer" | steer, follow_up |
| compact_calls | true | |
| store, evaluator | "jsonl", "r" | D (plugin seams) |
| providers | {} | {id:{base_url,models,headers,enabled,local_only}}; written only as a whole object |
| egress | {} | {id:"ack"}; **user scope only** |

`config()` display: `key  value  [layer]`, value redacted and cut to 60 chars.

Safety rules of the layers (**K**):
- Untrusted project: may only *tighten* mode/context/record, add deny/ask rules, set `local_only=true`; everything else ignored (writing it warns: "Saved to ... but not applied while this project is not trusted").
- Trusted project: all keys; `mode` may be anything except `yolo`; context/record still only tighten; `permissions.allow` honoured but never loosens plan or pre-approves level-4 actions.
- A project `providers.<id>.base_url` (where credentials go) needs trust **and** a one-time confirmation: `The settings of the project <root> send provider <id> requests, with its credentials, to <url>. Use this base URL?` recorded in trust.json.
- `local_only=false` (Ollama default true = only local models) only from user or session scope.
- Model code calling config/trust/init/login/logout/setup during a run is refused unless a person approved that call.
- Safety settings are snapshotted at run start and inherited by sub-agents.

### 2.10 Trust (gptr-config.R:433-700)

Project root: override (`PYPTR_PROJECT_ROOT`), else nearest ancestor with `.pyptr/`, `.git`, or (Python) `pyproject.toml`, else cwd. (R markers: `.gptr, DESCRIPTION, .git, *.Rproj, _quarto.yml`.)

Gated (fingerprinted) files: `.pyptr/{settings.json,mcp.json,SYSTEM.md,APPEND_SYSTEM.md}`, `.mcp.json`, `.codex/config.toml`, `.cursor/mcp.json`, `.vscode/mcp.json`, `.pi/mcp.json`, `.pyptr/.env`, `.env`, every file under `.pyptr/{extensions,plugins,agents}`. Trust is also *asked* when only instructions/skills exist: `AGENTS.md AGENTS.override.md CLAUDE.md CLAUDE.local.md`, instructions file, `.pyptr/{skills,prompts,agents} .agents/skills .claude/skills .claude/agents .codex/agents .pi/agents`, relative `skills.paths`.

Fingerprint = sha256 of canonical JSON `{relative path: sha256(file) | "unreadable"}` sorted. `trust.json`:
```json
{"version":1,"projects":{"<path key>":{"trusted":true,"date":"2026-09-29","fingerprint":"<sha256>","files":{...},"base_url_confirmed":{"openai":"https://..."}}}}
```
Path key = resolved absolute path, casefolded on macOS/Windows. Resolution once per process and fingerprint: recorded yes (fingerprint matches) → plugin hook `project_trust` answering yes/no → ask `Trust this project (its settings, skills, prompt templates, agent files, extensions and MCP servers)? [y/N]` (+ ` Changed since you last trusted it: <files>.`) → untrusted with one notice `Project resources in <root> were not loaded because the project is not trusted. Use pyptr.trust(".", True) to trust it.` A recorded "no" stands until trust() changes it. `trust()` read returns None if the files changed since trusted. pyptr's own write of a gated file keeps trust only if nothing else changed and the bytes are exactly what it wrote. Never cache a settings file changed < 2 s ago.

### 2.11 Egress acknowledgement (gptr-config.R:1161-1300)

Before the first prompt/context/System-1 input/model listing goes to a provider: allowed if `egress.<id>=="ack"` in **user** settings, or provider is offline (fake), or local with a loopback endpoint (Ollama only while local_only is on). Otherwise ask once (only if a person can answer), record on yes; on no raise `egress` error `Not sent: sending session context to <id> at <origin> was declined.` / `Answer y when asked again to allow it, or choose another model.`; if nobody can answer: `pyptr has not been told that it may send session context to <id> at <origin>.` + reason + the exact command that records it. Provider id must match `^[a-z0-9][a-z0-9-]*$`.

Question text (code): `gptr sends your prompts to <id> (<origin>) together with automatic context: the workspace listing (object names, classes and sizes), the objects you added, changed or removed and the R expressions you ran since the previous prompt (with the output of !code lines in peter()'s console), a description of the R environment, project instructions and descriptions of the objects you attach, and the inputs of System 1 questions (each vector element or data frame row). Allow this for <id> from now on?` Variants: sub-agent started by code names `The agent's code starts a sub-agent on <id>, ...`; `context="none"`: says prompts, tool results, environment description and instructions still go; model listing: "no prompt is sent. Allowing it also lets ...". **Planned (S)**: `Prompts and session context will go to <Name>. Allow this from now on? y`. `ack=True` in setup records it (for scripts/agents).

### 2.12 Who can be asked (utils-options.R:396-440, :700-752)

`can_prompt` (every question, consent, approval) vs `has_human` (streaming, verbosity only). R: interactive and not knitting/testing; Jupyter only if the client allows stdin (`allow_stdin=false` in nbconvert/papermill → ask nothing, one notice; a readline there hangs forever). Python: `sys.stdin.isatty()` (or REPL), or ipykernel `kernel._allow_stdin`; False under pytest; override setting `interactive`. Verbosity: 0 silent, 1 progress to stderr, 2 streamed console, 3 debug; default 2 with a human else 1. Yes/no: `<q> [y/N] `, `y`/`yes`, empty = default, unanswerable = default. Ignore an answer that was typed before the question appeared (type-ahead).

### 2.13 Every option (utils-options.R:9) — default, verdict

Python has no `options()`: keep the K ones as settings keys; the rest become module constants.

| option(s) = default | verdict |
|---|---|
| quiet=False, verbose=auto, interactive=auto, project_root=None | K (env `PYPTR_QUIET/…` optional; `PYPTR_PROJECT_ROOT`) |
| model, mode, preset, system1, small_model, replay, record | D as options (settings) |
| noninteractive_ask="stop" (or "deny": return denial to model) | K setting |
| critical_guard=True, secret_guard=True, unsafe_no_permissions=False, protect_size=1e8 | S: constants/gate brief; unsafe flag only from outside a run |
| max_turns=50, max_turns_console=200, max_nested_calls=20 | K (args/constants) |
| max_active=8, subagents.max_active=8, max_cli=4, max_workers=min(4,cores−1), max_tasks=8, max_depth=1 (≤2), s1_max_active=8 | S |
| connect_timeout=20, first_byte_timeout=120, idle_timeout=90, max_retry_delay=60, max_attempts=4, stdin_timeout=60, cli_turn_timeout=3600, cli_path=None, wire_log=False, supervise | keep first five + cli_path, wire_log; D supervise |
| r_timeout=3600, r_output_tokens=4000, r_max_images=3, helper_output_tokens=1500, read_max_tokens=12000, plot_width=768, plot_height=512, plot_res=120, out_keep=20, spill_days=7, child_text_max=51200 | constants (rename r_→python_) |
| value_copy_max=2097152, values_max_bytes=67108864 | D (references are free in Python) |
| compact_at=200000, compact_cold_min=100000 (planned: removed), cache_ttl="gap", cache_gap=240, check_prefix="event" | settings / constants |
| undo.capture_max=1e8, undo.memory=1e9, undo.disk=2e9, undo.turns=20, checkpoint="on", checkpoint_disk_bytes=2e9, checkpoint_days=30, checkpoint_turns=100, checkpoint_track_file_max=1e6, checkpoint_track_total=1e8, checkpoint_capture_max=5e7, checkpoint_scan_budget=0.25, checkpoint_scan_timeout=2 | S (undo brief); checkpoint_rng, checkpoint_close_devices D/S |
| redact_min_chars=8, redact_patterns=True, stream_hold_max=4096, env_export=True, prompt_secrets="redact" ("ask") | constants; prompt_secrets K |
| interpolate=True, history=True, deprecations="warn", plan_handoff=True, background_tools="idle", ui=None | interpolate per gateway brief; history = REPL history; rest S/D |
| s1_rounds=3, s1_state_max=2000, s1_max_elements=10000, doc_output_lines=12, doc_source_frames=True, skills_budget=1500, mcp_budget=1500, mcp_timeout=60, mcp_probe_timeout=5, mcp_debug=False, artifact_max_bytes=5e8 | constants |

Env vars read: `GPTR_REPLAY` (→`PYPTR_REPLAY`, below the call's `replay=`; "replay" proves no model calls), `GPTR_PROJECT_ROOT`, provider keys, endpoint/region vars, `GPTR_LIVE_TESTS` (→`PYPTR_LIVE_TESTS=1`), internal `GPTR_WORKER, GPTR_SUBAGENT_DEPTH, GPTR_MCP_TOKEN`. Replay precedence: argument > option > env > setting > "auto"; replay mode refuses any request to a non-offline provider, local servers included.

Yolo notice (once per process): "Mode yolo: actions run without approval, ... A person is still asked before deleting files outside the project or protected files (.git, .env, keys), the project or home directory, moving the working directory out of the project, ... and sending a secret over the network."

Protected path classes (utils-paths.R:500), needed because settings are a control surface: **control** (level 4): `.pyptr/settings*.json`, `.pyptr/mcp.json`, `.pyptr/{extensions,plugins,agents}/`, `.pyptr/SYSTEM.md|APPEND_SYSTEM.md`, `.git/hooks`, `.git/config`, the user config dir (R profiles → `sitecustomize.py`, `usercustomize.py`, `.pth`, IPython startup); **protected** (3): `.git/`, `.env*`, `*.env`, `.ssh .aws .codex .claude .gnupg .secrets` dirs, `.netrc`, lock files; **instructions** (3): `AGENTS.md CLAUDE.md`, instructions file, `.pyptr/skills|prompts`. Judge both the lexical and the symlink-resolved path; take the stricter; classify below the project root (the project may itself sit under `.claude/`).

## 3. Lessons (rules)

1. Validate settings values on load; `providers.<id>` must be an object, `local_only` a bool; non-bool counts as strict (D-091, D-094).
2. Never rewrite a JSON file you could not parse; merge into the raw object so untouched keys keep types (D-091).
3. Gate *both* `.env` files; hash unreadable files as "unreadable"; show which files changed; store the fingerprint the human actually saw; own writes carry trust only on exact bytes (D-092).
4. Egress is judged on the *effective endpoint* of the record used, not a `local` flag; ack under the provider's own id (aliases resolved); hints must not erase earlier acks; ask only if the run can prompt, else fail closed (D-099, D-114).
5. `providers`/`egress` are written as whole objects; plugins cannot redefine them (D-094, D-108).
6. A choice setting takes one value; refuse bad filters before writing anything (D-108).
7. Credential entry: `/skip`/`/cancel` were once stored as keys; every outcome prints one message (never the value) so the model also knows; refuse before opening a browser if hidden input is impossible; don't leave the new secret in auth.json beside a keyring item (D-317).
8. Session-scope logins must reach worker processes (via provider resolution, origin check intact); remembered ones are re-read by the child (D-315).
9. Don't bind stored MCP credentials to cwd or expanded environment, only to config-as-written + executable hash (D-316).
10. Malformed auth.json must not stop unrelated servers; logout resolves a configured name before a cached alias (D-318).
11. A key set by agent code must be registered before that cell's output is shown; redact System 1 inputs too (D-174).
12. Send children only the secrets they need (those present in shipped data, registered redaction-only); never all keys; secret-scan failure fails closed (D-295).
13. `AWS_ACCESS_KEY_ID` is a secret despite `_ID` (D-193).
14. Streaming redaction fails closed at the hold limit (D-010). A secret_name regex that matched `[secret:…]` markers: a rule must never match its own marker (D-150).
15. Tests must blank *every* host variable matching the secret regex and redirect HOME/config dirs; a fixed list leaked host keys into CI (HANDOFF CI-99).
16. A saved System 1 model was ignored unless `model=` was passed; fix (setup-plan).
17. Review finding: default settings left console sessions unrecorded and projects without `.gptr/` lost history (stateful-plan).

## 4. Python version

Modules: `config.py` (paths, atomic write, lock, layers, trust, egress), `auth.py` (vault, store, dotenv, oauth, child env), `setup.py` (setup/login/providers), `redact.py`. Target ≈1,300 code lines together.

- User dir: `PYPTR_HOME` if set, else `%APPDATA%\pyptr`, `~/Library/Application Support/pyptr`, or `$XDG_CONFIG_HOME|~/.config/pyptr` (stdlib, no platformdirs).
- Atomic write: `tempfile.mkstemp(dir=)` (0600) + `os.replace`; `fsync` for auth/trust. Lock: the mkdir lock (portable) as a context manager.
- Hidden input: `getpass.getpass` (terminal and ipykernel). Randomness/PKCE: `secrets`, `hashlib`, `base64.urlsafe_b64encode` (no openssl dependency). Listener: `http.server.HTTPServer(("127.0.0.1", 0))` + `handle_request` with timeout (no httpuv, nested-pump rules disappear). Browser: `webbrowser.open` only when a human is present. keyring: extra; accept only `keyring.backends.{macOS,Windows,SecretService}`.
- R-only machinery that disappears: tty/stty/readline handling, front_end detection (beyond Jupyter vs terminal), RNG/seed preservation, `.Rprofile/.Renviron` neutralisation (but do strip `PYTHONSTARTUP`, and beware `.pth`/`sitecustomize` as control files), `gptr_options` layer, S3 registration, UNC/8.3 quirks (use `pathlib.resolve`), classifying R `Sys.getenv` calls (the gate brief: **`os.environ` reads raise no audit event**, so secret-env guard needs the AST pass; redaction is the backstop).
- Import must not scan env or read files: discover secrets when the first session starts.

```python
def setup(what: str | None = None, *, key: str | os.PathLike | None = None, url: str | None = None,
          ack: bool = False, scope: Literal["user","session"] = "user") -> SetupResult
def login(provider: str, method="auto", scope="user", slot: str | None = None) -> LoginResult  # bool(result)
def logout(provider: str) -> bool
def load_env(path=".env", *, aliases: dict[str, list[str]] | None = None,
             set_env=True, override=False, quiet=False) -> EnvReport
def config(*, scope: str | None = None, **changes) -> Settings | dict   # no kwargs: effective view with .sources
def trust(path=".", trusted: bool | None = None) -> bool | None
def providers(check=False, check_login=False) -> list[ProviderRow]       # rich repr

@dataclass(frozen=True)
class Secret: name: str; fp: str; origin: str | None   # value only via vault.value(secret, origin)
class Vault: register(value, name, source, origin=None) -> Secret; lookup(name); value(s, origin); redact(text, profile)
class Store: get(key); set(key, record, scope); remove(key)
class Settings: get(dotted); write(scope, patch); sources
class Ask(Protocol): can_prompt: bool; confirm(q, default=False); secret(q) -> str | None; choose(title, options) -> int | None
```
Data-drive setup: one table `id -> (display name, asks: tuple of "key"|"url"|"region"|"deployment"|"model"|"cli", default model)`; a new provider is a row, not code. `setup`, `login`, `/setup`, `pyptr setup` and the MCP setup tool all call the same function; the model-facing `peter.setup` accepts only `what`.

## 5. Tests worth porting (offline; temp `PYPTR_HOME`; all host secret vars removed)

| behaviour | input | expected |
|---|---|---|
| dotenv basics | `export A="x\ny" # c`, `B=a#b`, `C= #x`, `D='q'` over 2 lines, BOM+CRLF | `x<nl>y`, `a#b`, empty, multi-line kept |
| alias | `jev-key=example-123456789` | `TYPESAFE_API_KEY` set, report name `jev-key`; exact `TYPESAFE_API_KEY` line beats it |
| bad key value | `OPENAI_API_KEY=ab cd` | skipped, line in bad_lines, not exported |
| no override | var already set | action `skipped` |
| report has no values | any | value substring absent from repr/logs |
| redaction forms | registered `s3cr3t-value-123456`; its URL, JSON, base64 forms | all `[secret:NAME]`; `[secret:NAME]` unchanged on 2nd pass |
| pattern | `Authorization: Bearer abcdef0123456789abcdef`; `postgres://u:hunter2x@db/x` | auth-header / url-password markers; `Bearer token` (no digit) untouched |
| stream split | secret cut into 1-char chunks | never emitted raw; >4096 held → error, nothing emitted |
| origin binding | secret bound to api.openai.com used for http://evil | error, not sent |
| base_url change | stored record endpoint_hash mismatch | credential ignored → no_key |
| store | set key; inspect | mode 0600, dir 0700; `access` absent from file; corrupt file → write refused, bytes unchanged |
| lock | dead pid lock; fresh lock without pid | broken; waited, not broken |
| resolution order | env var + stored key + session login | session > stored > .env > env (fix of the R trap, 2.3) |
| anthropic oauth token | `ANTHROPIC_API_KEY=sk-ant-oat01-…` | refused with CLI hint |
| setup refused key | listing returns 401 | nothing saved, old key intact |
| setup success | fake listing 200, ack | stored, egress ack, default model saved at user scope |
| setup by model | `peter.setup("openai", key=...)` in a run | refused |
| egress | no ack, nobody to ask | egress error naming the command; no HTTP request made |
| egress local | ollama loopback, local_only on / off / remote URL | exempt / asks / asks |
| layers | user `cost=2`, session `cost=1, turns=10`, call `turns=5` | tokens default, cost 1, turns 5; sources correct |
| untrusted project | settings `mode=yolo, model=x, permissions.allow, deny` | only deny applies; setter warns |
| trusted project | `mode=manual` / `mode=yolo` | applies / ignored |
| trust lapse | trust, then edit `.pyptr/mcp.json` | `trust()` → None; question names the file |
| own write | pyptr writes settings in trusted project | stays trusted; plus a concurrent other edit → lapses |
| base_url | trusted project sets one, non-interactive | ignored with one notice |
| providers scope | `config(providers={"ollama":{"local_only":False}}, scope="project")` | error; `egress` outside user scope → error |
| login words | hidden input `/SKIP`, `/cancel`, `""` | status skipped / cancelled / skipped; nothing stored |
| oauth metadata | no S256; wrong issuer; other `resource` | refused |
| redirect | wrong state; missing iss when promised; other port; pasted query without state (OpenRouter) | refused |
| PKCE | RFC 7636 appendix B verifier | known challenge |
| refresh | two processes, rotating token | token redeemed once |
| child env | env has `OPENAI_API_KEY`, `FOO=<that value>` | both absent in shell child; MCP child only allowlist + configured |
| cli login | fake claude JSON loggedIn true/false; old CLI without `auth` in help | signed in / not signed in / unknown, no `auth status` run |
| jupyter | `allow_stdin=False` | no input() call; default/deny |
| replay | `PYPTR_REPLAY=replay`, unrecorded call to ollama | error, no network |
