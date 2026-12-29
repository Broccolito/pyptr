# Port brief 05: providers, adapters, models and the catalogue

Source: gptr (R). `file:line` refers to `gptr/R/` unless a path is given.
Out of scope (other briefs): System 1 wire protocols (`typesafe-system-one`, `ollama-system-one`, emulation),
Claude Code / Codex subscription routes, egress-consent UI, `setup()`, secret vault, `.env` parsing.
Their touch points are named here.

## 1. What the user sees

### 1.1 Built-in providers (provider-registry.R:12-95)

| id | wire api | base URL | key variables | keep |
|---|---|---|---|---|
| anthropic | anthropic-messages | `https://api.anthropic.com` | ANTHROPIC_API_KEY (also ANTHROPIC_AUTH_TOKEN, see 2.3) | keep |
| openai | openai-responses | `https://api.openai.com/v1` | OPENAI_API_KEY | keep |
| google | google-generative-ai | `https://generativelanguage.googleapis.com/v1beta` | GEMINI_API_KEY, GOOGLE_API_KEY | keep |
| openrouter | openai-completions | `https://openrouter.ai/api/v1` | OPENROUTER_API_KEY (or browser sign-in) | keep |
| groq | openai-completions | `https://api.groq.com/openai/v1` | GROQ_API_KEY | keep |
| deepseek | openai-completions | `https://api.deepseek.com` | DEEPSEEK_API_KEY | keep |
| mistral | openai-completions | `https://api.mistral.ai/v1` | MISTRAL_API_KEY | keep |
| together | openai-completions | `https://api.together.ai/v1` | TOGETHER_API_KEY | keep |
| xai | openai-completions | `https://api.x.ai/v1` | XAI_API_KEY | keep |
| cerebras | openai-completions | `https://api.cerebras.ai/v1` | CEREBRAS_API_KEY | keep |
| fireworks | openai-completions | `https://api.fireworks.ai/inference/v1` | FIREWORKS_API_KEY | keep |
| ollama | openai-completions | `http://127.0.0.1:11434/v1` | none; local; native model discovery | keep |
| lmstudio | openai-completions | `http://localhost:1234/v1` | none; local | keep |
| llamacpp | openai-completions | `http://127.0.0.1:8080/v1` | none; local | keep |
| vllm | openai-completions | `http://localhost:8000/v1` | VLLM_API_KEY optional; local | keep |
| azure | openai-completions | `{AZURE_OPENAI_ENDPOINT}/openai/v1` | AZURE_OPENAI_API_KEY | keep |
| bedrock | openai-completions | `https://bedrock-runtime.{region}.amazonaws.com/openai/v1`, region = AWS_REGION, AWS_DEFAULT_REGION, else `us-east-1` | AWS_BEARER_TOKEN_BEDROCK | keep |
| typesafe | typesafe-system-one | `https://api.typesafe.ai/v1/` | TYPESAFE_API_KEY | keep (System 1 brief; also gateways `openrouter-jev`, `vercel-jev`) |
| claude-cli, codex | CLI | - | the CLI's own login | keep (CLI brief) |

`bedrock-converse` (native ConverseStream + SigV4) has **no built-in record**: users register one with
`base_url`, `auth="AWS_SECRET_ACCESS_KEY"`, `region`. Keep the adapter, same rule.

### 1.2 Functions (names proposed for pyptr)

| gptr | pyptr | semantics | mark |
|---|---|---|---|
| `gptr_models(query=NULL, provider=NULL, refresh=FALSE)` (catalog-models.R:1823) | `pyptr.models(query=None, provider=None, refresh=False)` | query is a case-insensitive regex (literal if invalid) or alias, over ref, name, aliases; the alias/ref target sorts first, then by provider, ref. Offline unless `refresh`. `refresh` without provider downloads models.dev (ETag); with provider asks that provider's model list. Columns: ref, provider, name, context, max_output, input_price, output_price (USD per million, today's row), reasoning (None unknown), aliases, status, availability (`unknown`/`advertised`/`unlisted`, `+ (stale)`), checked_at. Footer: catalogue date, count, listing failures. | keep |
| `gptr_providers(check=FALSE, check_login=FALSE)` (provider-registry.R:1560) | `pyptr.providers(check=False)` | columns id, type, api, credential (`NAME #fp6`, never the value), source, status, default_model, egress (`ack`/`needed`), version. status: `ready`, `no key`, `no base url`, `invalid base url`, `disabled`, `error`, CLI-reported; `check=True` makes one unauthenticated GET `<base>/models` (anthropic `/v1/models`), 2 s, one attempt: `reachable (HTTP n)` / `unreachable`. One broken row never breaks the listing. Listing has no side effects. | keep; fold `check_login` into `check` for CLI rows |
| `gptr_provider(id, api, base_url, auth, models, compat, type="chat"/"classifier"/"cli", headers, discover, status, aliases, local, offline, rate)` | `pyptr.Provider(...)`, registered by `@pyptr.provider` or `pyptr.register()` | id `^[a-z0-9][a-z0-9-]*$`. `auth` = env-var names or a callable. Declared model keys: id, context, max_output, reasoning, thinking_levels, thinking_effort, thinking_budget{min,max}, input, tool_call, structured_output, temperature, owner, prices. **A declared model needs `tool_call=True` to get tools.** | keep; drop `rate` (header-driven limiting is enough) |
| `gptr_usage(x=NULL, by="session"/"agent"/"model"/"route", detail=FALSE)` | `pyptr.usage(x=None, by="session", detail=False)` | requests, input, output, cache_read, cache_write, cost; children included, each request once. Unknown stays None (never 0); a total containing unknown is unknown; footer "1.2k tokens in + 1 request of unknown tokens". | keep (`detail` ledger belongs to prompt brief) |
| `gptr_login(provider, method="auto"/"oauth"/"key", scope="user"/"session"/"keyring")`, `gptr_logout` | `pyptr.login/logout` | OpenRouter browser PKCE returns a permanent API key (2.3); otherwise hidden key entry. | keep, sharing code with `setup()` |
| `gptr_fake_provider(script, name="fake", type="chat")` | `pyptr.fake(script, name="fake", type="chat")` | section 2.10 | keep |
| `model=` argument, `/model [ref]`, `thinking=` | same | section 1.3 | keep |

### 1.3 Model references (catalog-models.R:600-850)

Accepted: `provider/id[:level]`, alias, unqualified id, a provider name alone, a Provider object (its first model).
Levels (ordered): `off, minimal, low, medium, high, xhigh, max`.

Aliases (catalogue data, never code): `sonnet`/`opus`/`haiku` = newest of families `claude-sonnet`/`claude-opus`/`claude-haiku`
at anthropic; `gemini` = family `gemini`, `flash` = `gemini-flash` (google); `gpt` = `gpt-sol` (openai);
`jev` = `typesafe/jev-latest`; `claude_code` = `claude-cli/default`; `codex` = `codex/default`.
Defaults: anthropic `claude-sonnet-5-5` (small `claude-haiku-5-5`); openai `gpt-6.2-sol` (small `gpt-6-luna`);
google `gemini-4-hydrogen` (small `gemini-3.5-flash-lite`); typesafe system1 `jev-latest`.

Messages (keep the wording shape):
- `Unknown model reference 'x'. Did you mean: a, b, c?` (+ `Run models(provider="p", refresh=True) ...`)
- `The model reference 'x' is listed by several providers; name one as provider/id.`
- `The model alias 'x' names no model in this catalog; ...` / `points to T, but its provider P is not registered.`
- write-in (once per ref): `<ref> is not in the model catalog; it is sent to <pid> as written, with tool calls, text input, no thinking level and unknown limits and price.`
- clamp (once per ref+level): `<ref> has no thinking level "xhigh"; using "high".`
- no tools (once): `<ref> is not declared to support tool calls, so ... sends it no tools ... declare it with tool_call = True`
- no key: gptr `No credential found for provider p. Set X or Y ...`; new wording (setup-plan): `No key for OpenAI. Run pyptr.setup("openai").`

Default model when none is named (catalog-models.R:935): setting `model` > first provider in `defaults` order
(anthropic, openai, google) that is enabled and has a key > claude CLI > codex CLI > none (interactive: open setup).
small: setting `small_model` > provider's small default > chat model. system1: setting > typesafe if keyed > a discovered local classifier.

### 1.4 Settings and knobs

| key | default | meaning | mark |
|---|---|---|---|
| `providers.<id>.base_url / headers / models / enabled / rate` | - | overrides; headers merged by name | keep all but rate |
| `egress.<id> = "ack"` | - | consent to send context; exempt: offline providers, local providers on loopback | keep |
| connect / first_byte / idle timeout | 20 / 120 / 90 s | (utils-options.R:14-20) high-effort reasoning may need idle 300 | simplify: connect 20, idle 120 |
| max_attempts | 4 | transport attempts per request | keep, constant |
| max_retry_delay | 60 s | longer retry-after fails at once, naming the delay | keep, constant |
| max_active | 8 | concurrent transfers | drop (thread pool bounds it) |
| cache_ttl `gap`/`5m`/`1h`, cache_gap 240 s | gap | Anthropic tail TTL | simplify: keep the gap rule, no option |
| AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_DEPLOYMENT_NAME_MAP=`model=deployment,m2=d2` | - | Azure | keep |
| gptr_opt `max_tokens` | `min(max_output, context/2)`, else 16384 (prompt-compact.R:9-20) | per request | keep |

## 2. Mechanism

### 2.1 Data model (provider-message.R; keep these exact JSON names, sessions use them)

Roles `user`, `assistant`, `tool_result` (JSON `toolResult`), `operator` (mid-conversation instruction by the harness).
Blocks: `text{text,signature}`, `thinking{thinking,signature,redacted,data,origin{api,provider,model}}`,
`image{data(base64),mime,source,width,height}`, `tool_call{id,name,arguments,raw_arguments,thought_signature}`,
`opaque{provider,api,model,json}` (provider item replayed byte for byte), `context{kind,attrs,text,anchor}`
(text = `<kind a="v">\n...\n</kind>`). Assistant also: api, provider, model, response_id, response_model, usage,
stop_reason, error_message, raw_stop_reason, route (`api`/`plan-cli`/`system-one`/`emulated`), request_id, timestamp(ms).
Stop reasons: `stop, length, tool_use, aborted, error, refusal, pause`.
JSON names: `textSignature, thinkingSignature, mimeType, toolCall, thoughtSignature, toolCallId, toolName, isError,
stopReason` (`toolUse` for tool_use), `usage{input,output,cacheRead,cacheWrite,cacheWrite1h,reasoning,totalTokens,cost{input,output,cacheRead,cacheWrite,total}}`; extra fields under key `gptr` (use `pyptr`). Unknown JSON fields are preserved.

### 2.2 Stream events (provider-events.R, anthropic.R:30-330)

`start{api,provider,model,response_id}` exactly once and first; `text_start/delta/end`, `thinking_*`,
`toolcall_start{index,id,name}/delta{delta}/end{block}`; then exactly one terminal `done{reason,message,usage}` or
`error{reason:"error"|"aborted",message(partial),error{class,status,request_id,retry_after}}`.
Deltas only, never a cumulative message per event. Empty deltas dropped. Opaque blocks are never streamed.
After `start` an adapter never raises: every failure becomes the `error` event.
`done` rules: close open blocks; no stop reason -> network error "The stream ended without a stop reason.";
`stop` with tool calls becomes `tool_use`. Tool arguments not parsing to an object -> `{}` and keep `raw_arguments`.
Missing id -> `call_<n>`; missing name -> `unknown_tool`.

### 2.3 Credentials and endpoint (provider-registry.R:300-650)

- Base URL: settings `providers.<id>.base_url` > record > env template (value without trailing `/`; if it already ends with the template suffix, e.g. `/openai/v1`, use as is).
- Credential order: `auth` callable > secret vault > credential store (`auth.json`) > environment variable.
- A credential is **bound to the origin** (scheme+host+port) where first used/stored; a changed base URL requires a new key. Redirects are never followed. CR/LF in header values refused.
- Anthropic refuses `sk-ant-oat...` (subscription OAuth) tokens in ANTHROPIC_API_KEY: "... holds a Claude subscription OAuth token, which the API provider refuses; use an API key, or model = "claude_code"".
- OpenRouter PKCE (auth-oauth.R:469, 612-625): open `https://openrouter.ai/auth?callback_url=<127.0.0.1 loopback>/callback/<random>&code_challenge=<S256>&code_challenge_method=S256`, wait 300 s, POST `https://openrouter.ai/api/v1/auth/keys` `{code, code_verifier, code_challenge_method:"S256"}` -> `{key}`.
- Key check (setup): GET the model list; 401/403 means do not save.

### 2.4 Request flow

`model gate (optional hook) -> refuse classifier for chat ("... decision-only (classifier) model") -> adapter -> provider enabled -> preflight (Ollama) -> credential -> build() -> HTTP -> splitter -> normaliser.push() -> finish()`.
Refusals raise before anything starts; later failures end the stream with an `error` event.
Context given to adapters: `system{t0,t1}` (frozen core, project part), `tools_json` (frozen, Anthropic shape
`{name,description,input_schema}`), `messages`, `cache_plan{anchors,tail_ttl,key}`,
`params{max_tokens,thinking,effort,tool_choice="auto",returns(schema),temperature}`, session_id, request_id.

**Hand-off before build** (provider-transform.R): same model = provider, api and id all equal. Same model keeps
signatures, redacted and opaque blocks. Other model: thinking becomes plain text (dropped if redacted, empty, or
target `reasoning_replay=False`), signatures/foreign opaque/thought_signature dropped, tool ids rewritten and their
results remapped: anthropic/bedrock/google `[^A-Za-z0-9_-]->_`, max 64; completions `call|item` -> `call_item`, max 40
(longer: `call[:31]_sha8`), openai ids cut at 40; responses `call|item`, parts max 64, strip trailing `_`, foreign item
= `fc_`+sha256[:12]; Mistral exactly 9 alphanumerics (keep if already 9, else sha256[:9], re-hash `id:n` on collision).
Collisions get `call_<hash24>`. No image input: replace each run of images by `(image omitted: model does not support images)` / `(tool image omitted: model does not support images)`.
Also project: skip assistant turns with stop `error`/`aborted`; every tool call gets a result (`No result provided`,
or `interrupted after X s; side effects may have occurred`); operator messages wait until pending results are in.

In every adapter the in-request image note is `(image omitted: this model does not accept images)`.
`temperature` is sent only if model data says `temperature is True` and (not reasoning or thinking == off).
`returns` without native structured output appends (anthropic.R `adp_returns_instruction`):
`When your work is complete, reply with only a JSON value that matches this JSON Schema, with no other text and no code fence: <schema>`
Forced tool_choice only if model cap `forced_tool_choice` (else adapter's), never with `returns`.
Record headers never override adapter or auth headers (case-insensitive); `anthropic-beta` token lists are joined.

### 2.5 anthropic-messages (provider-anthropic.R:1050-1355)

`POST {base}/v1/messages`. Headers: `content-type: application/json`, `accept: text/event-stream`,
`anthropic-version: 2026-10-21`, `x-api-key: K` (or, when the key is ANTHROPIC_AUTH_TOKEN, `authorization: Bearer K`
plus beta `oauth-2025-04-20`), `anthropic-beta: <csv>` if any. (Model listing uses version `2023-06-01`.)

Body order: `model, max_tokens, stream:true, cache_control:{type:"ephemeral"[,ttl:"1h"]}` (tail), `thinking,
output_config, tool_choice, service_tier, metadata, tools, system[{type:"text",text,cache_control?}], messages`.
Cache markers `{type:"ephemeral",ttl:"1h"}` on t0 system block and on the anchored project context block (or on t1 if
there is no project block). Never send temperature/top_p/top_k.
Thinking: not reasoning -> nothing. level `off` -> `{type:"disabled"}` only if `off` in thinking_levels, else omit.
Named levels -> `{type:"adaptive", display:"summarized" if a human watches else "omitted"}` +
`output_config.effort=level` (effort omitted when level unset). Budget model (`thinking_budget` set and
`thinking_effort` not True) -> `{type:"enabled",budget_tokens}`, beta `interleaved-thinking-2025-05-14`;
budgets minimal 1024, low 2048, medium 8192, higher 16384, clamped to model min/max;
`max_tokens=min(max(asked,budget+1024),cap)`, `budget=min(budget,max(1024,max_tokens-1024))`; if budget >= max_tokens send no thinking.
tool_choice: `{type:"none"}`, `{type:"any"}`, `{type:"tool",name}`; forced only with thinking off/disabled.
Native `returns` (model `structured_output`): `output_config.format={type:"json_schema",schema}`.
Messages: user parts text/context/image `{type:"image",source:{type:"base64",media_type,data}}`; assistant
`{type:"thinking",thinking,signature}` / `{type:"redacted_thinking",data}` / `{type:"tool_use",id,name,input}` /
opaque JSON verbatim; unsigned thinking -> text; skip blank text. Consecutive tool results form **one** user message
of `{type:"tool_result",tool_use_id,content,is_error?}`; image-only result is prefixed by `(see attached image)`.
Consecutive operator messages form one message: role `system` only when model cap `mid_system`, previous is user and
next is assistant or end; else `user`. With system role, added tools go as
`{type:"tool_addition",tool:{type:"tool_definition",definition:{name,description,input_schema}}}` + beta `inline-tools-2026-09-15`.

SSE: `message_start{message{id,model,usage}}`, `content_block_start{index,content_block{type:text|thinking(signature)|
redacted_thinking(data)|tool_use(id,name)|other}}` (other = opaque, its `input` filled from deltas),
`content_block_delta{delta: text_delta.text | thinking_delta.thinking | signature_delta.signature | input_json_delta.partial_json}`,
`content_block_stop`, `message_delta{delta{stop_reason,stop_details.explanation}, usage}`, `message_stop`, `error{error{type,message}}`, `ping` ignored.
Stop: end_turn/stop_sequence->stop; max_tokens/model_context_window_exceeded->length; tool_use; pause_turn->pause;
refusal (message = explanation or "The model declined to answer."); other->error `Provider stopped with: X`.
Usage: `input_tokens, output_tokens, cache_read_input_tokens, cache_creation{ephemeral_5m_input_tokens,
ephemeral_1h_input_tokens}` else `cache_creation_input_tokens` (all 5m), `output_tokens_details.thinking_tokens`.
Values are cumulative (replace; null keeps the earlier). input excludes cache.
Errors (type -> class, status, retry): overloaded_error/529/y; api_error overloaded/500/y; timeout_error/504/y;
rate_limit_error rate_limit/429/y; authentication_error 401, permission_error 403 (auth)/n; billing 402, not_found 404,
request_too_large 413, invalid_request 400/n. `details.error_code=="enforced_spend_limit_reached"` -> spend_cap, never retry.

### 2.6 openai-completions (provider-openai-completions.R)

Compat flags (defaults): supports_store T, supports_developer_role T, supports_usage_in_streaming T,
supports_finish_reason T, supports_strict_mode F, supports_tool_choice T, max_tokens_field `max_completion_tokens`,
requires_tool_result_name F, requires_assistant_after_tool_result F, requires_thinking_as_text F,
requires_reasoning_content F, thinking_format `openai`, think_tags F, cache_control_format `none`,
session_affinity `none`, tool_id `default`, auth_header `authorization`, deployment_model F.
Detection: base URL matches `cerebras\.ai|api\.x\.ai|together\.(ai|xyz)|deepseek\.com|api\.z\.ai|moonshot|nvidia\.com|chutes\.ai`,
or local, or openrouter -> store=F, developer=F; local/openrouter -> `max_tokens`; openrouter -> thinking_format
`openrouter`, session_affinity, and `cache_control_format="anthropic"` only if the model has a cache-write price.
Per provider overrides (in the record only): openrouter `max_tokens`; groq tool_result_name F; deepseek thinking
`deepseek`, max_tokens, requires_reasoning_content, store F, developer F; mistral tool_id alnum9, store F, developer F,
max_tokens; together thinking `together`, max_tokens, store F, developer F, think_tags T; xai/cerebras/fireworks store F,
developer F; ollama supports_tool_choice F; azure auth_header `api-key`, deployment_model; openai `explicit_cache_mode` T (responses).

`POST {base}/chat/completions`; `authorization: Bearer K` or `api-key: K`; openrouter `x-session-id: <session>`,
record headers `HTTP-Referer`, `X-OpenRouter-Title` (use pyptr's URL and name).
Body: `model(deployment), stream, stream_options{include_usage:true}, store:false, max_tokens|max_completion_tokens,
temperature, thinking fields, tool_choice("none"|"required"|{type:"function",function{name}}), service_tier, metadata, user,
tools[{type:"function",function{name,description,parameters[,strict:false]}}], messages`.
History has tool calls but no tools for a tool-capable model -> send `"tools":[]`. No tool_choice without tools.
Messages: system = t0+"\n\n"+t1, role `developer` if reasoning and supported else `system` (two cached text parts,
`cache_control` on the last, when cache format anthropic). User: string, or parts text/`image_url{url:"data:<mime>;base64,..."}`.
Assistant: `content` string (null if only tool calls), `tool_calls[{id,type:"function",function{name,arguments(JSON string)}}]`,
thinking replayed (same model) in the field it came in (`reasoning_content|reasoning|reasoning_text`), else
`reasoning_content:""` when required and model reasons; `reasoning_details` verbatim. Tool: `{role:"tool",tool_call_id,content[,name]}`
(`(no tool output)` / `(see attached image)`); images follow as one user message `Attached image(s) from tool result:`.
Bridge assistant text when required: `I have processed the tool results.` Operator -> user.
Thinking (only if reasoning and level set; none = level off and `off` listed):
openrouter `reasoning:{max_tokens:budget}` (budget model) or `{effort: level|"none"}`; deepseek
`thinking:{type:enabled|disabled}` + `reasoning_effort`; together `reasoning:{enabled}`; zai
`thinking:{type:enabled,clear_thinking:false}`; qwen `enable_thinking`; qwen-chat-template
`chat_template_kwargs:{enable_thinking,preserve_thinking:true}`; openai default `reasoning_effort: level|"none"` unless `thinking_effort` is False.

Stream: `data: {id,model,choices[{delta{content,reasoning_content|reasoning|reasoning_text,reasoning_details,tool_calls[{index,id,function{name,arguments}}]},finish_reason,usage?}],usage}`, ends `data: [DONE]`.
- Tool calls keyed by `index`, else `id`; a new id on a known index is a new call (some servers number all 0). Object-valued arguments are re-serialised.
- `content` may be a list: `{type:"thinking",thinking:[{text}]|str}` (Mistral) or `{text}`.
- think_tags: streaming `<think>...</think>` splitter holding back partial tags across chunks.
- reasoning_details: merge consecutive `reasoning.text`/`reasoning.summary` of same type+index (no conflicting id), others verbatim; one opaque block.
- finish: stop|end->stop, length, tool_calls|function_call->tool_use, else error `Provider finish_reason: x`; none -> network error (unless supports_finish_reason False).
- Error chunk `{error:{message,type,code}}` or string: type/code matches `spend_limit|usage_limit|credit_balance|insufficient_quota` -> spend_cap; 429 or `rate_limit|slow_down` retry; >=500 or `overload|server_error|unavailable` retry; code is a status only if a whole number 100..599.
- Usage: `prompt_tokens, completion_tokens, prompt_tokens_details.{cached_tokens,cache_write_tokens}` (also `prompt_cache_hit_tokens`, `cached_tokens`), `completion_tokens_details.reasoning_tokens`. input = max(0, prompt - cached - written).

### 2.7 openai-responses (provider-openai-responses.R), stateless

`POST {base}/responses`, `authorization: Bearer` (or `api-key`), `x-client-request-id`.
Body: `model, store:false, stream:true, prompt_cache_key(<=64), prompt_cache_options{mode:"implicit"}` (explicit mode),
`reasoning{effort,summary:"auto"}, include:["reasoning.encrypted_content"]` (level off and listed: `reasoning:{effort:"none"}`, no include),
`max_output_tokens(>=16), temperature, tool_choice("none"|"required"|{type:"function",name}), service_tier, metadata, safety_identifier,
tools[{type:"function",name,description,parameters,strict:false}], input`.
Input: system = `{role:"developer",content:[{type:"input_text",text,prompt_cache_breakpoint?{mode:"explicit"}}]}` for t0, t1
(breakpoint on anchored project block too); user parts `input_text`, `{type:"input_image",detail:"auto",image_url:data-URL}`;
assistant (same model) reasoning items verbatim (keys type,id,summary,encrypted_content,content), messages
`{type:"message",role:"assistant",id,phase?,status:"completed",content:[{type:"output_text",text,annotations:[]}]}` where
id/phase come from text signature `{"v":1,"id":..,"phase":..}`; else `{role:"assistant",content:text}`; calls
`{type:"function_call",id(fc_, same model),call_id,name,arguments}`; results `{type:"function_call_output",call_id,output:str|[input_text,input_image]}`;
operator `{role:"developer",content}` + `{type:"additional_tools",role:"developer",tools}`. Block id stored as `call_id|fc_id`.
Events: `response.created|in_progress|queued`, `response.output_item.added/done{output_index,item{type:reasoning|message|function_call,..}}`,
`response.reasoning_summary_part.added` (summary_index>0 -> "\n\n"), `response.reasoning_summary_text.delta|reasoning_text.delta`,
`response.output_text.delta|refusal.delta`, `response.function_call_arguments.delta/done`, `response.completed|incomplete|failed`, `error`.
Items are found by item_id then output_index. Final `response.output` backfills missing items and `encrypted_content`.
Stop: completed->stop; incomplete+`max_output_tokens`->length; else error `Response <status>: <reason>`.
Codes: rate_limit_exceeded|slow_down retry; server_error|server_is_overloaded|overloaded retry; spend pattern -> spend_cap.
Usage as 2.6 with `input_tokens/output_tokens` and `_tokens_details`.

### 2.8 google-generative-ai (provider-google.R)

`POST {base}/models/{id}:streamGenerateContent?alt=sse`, key only in `x-goog-api-key` (never URL).
Body: `systemInstruction{parts:[{text}]}, tools:[{functionDeclarations:[{name,description,parametersJsonSchema}]}]`
(strip `$schema,$id,$comment`), `toolConfig{functionCallingConfig{mode:NONE|ANY|AUTO[,allowedFunctionNames]}},
generationConfig{maxOutputTokens,temperature,thinkingConfig}, labels, serviceTier, contents`.
thinkingConfig: levels model: unset `{includeThoughts:true}`; level `{includeThoughts:true,thinkingLevel:"HIGH"}`;
off -> lowest listed level. Budget model: off `{thinkingBudget:0}`; else `{includeThoughts:true,thinkingBudget: budget or -1}`.
Contents: roles `user`/`model`; parts `{text}`, `{inlineData{mimeType,data}}`, `{thought:true,text}`,
`{functionCall{name,args,id},thoughtSignature?}`, `{functionResponse{name,response{output|error},id,parts?}}`.
Signatures replayed only to same model and only if valid base64 with len%4==0. Tool images: `functionResponse.parts`
on level models, else a following user content `Tool result image:`.
Stream: `{responseId,modelVersion,candidates[{content{parts},finishReason,finishMessage}],usageMetadata{promptTokenCount,
cachedContentTokenCount,candidatesTokenCount,thoughtsTokenCount},promptFeedback{blockReason},error{status,code,message}}`.
Calls arrive whole; missing/duplicate id -> `<name>_<responseId12>_<n>`. STOP->stop, MAX_TOKENS->length, else error.
input=prompt-cached, output=candidates+thoughts, reasoning=thoughts. RESOURCE_EXHAUSTED/429 rate_limit retry;
UNAVAILABLE|INTERNAL|>=500 retry; UNAUTHENTICATED|PERMISSION_DENIED auth.

### 2.9 bedrock-converse (provider-bedrock.R)

`POST {base}/model/{url-encoded id}/converse-stream`, SigV4 service `bedrock`, region from the record.
Body: `inferenceConfig{maxTokens,temperature}, additionalModelRequestFields{thinking,output_config}` (only if model
`owner=="anthropic"`, same values as 2.5; else notice once), `system[{text}], toolConfig{tools:[{toolSpec{name,description,inputSchema{json}}}]}, messages[{role,content}]`.
Adjacent same-role messages merge. Blocks `{text}`, `{image{format(png|jpeg|..),source{bytes:b64}}}`,
`{toolUse{toolUseId,name,input}}`, `{toolResult{toolUseId,content,status:"error"?}}`, `{reasoningContent{reasoningText{text,signature}|redactedContent}}`.
With no tools to send, past calls/results become text `[tool call NAME {json}]`, `[tool result of NAME]`.
SigV4: headers signed = host, x-amz-date `%Y%m%dT%H%M%SZ`, x-amz-content-sha256, x-amz-security-token (if any); canonical URI = the
sent path percent-encoded **once more** (keep `/`); scope `date/region/bedrock/aws4_request`; key chain `"AWS4"+secret -> date -> region -> service -> "aws4_request"`; `authorization: AWS4-HMAC-SHA256 Credential=K/scope, SignedHeaders=a;b, Signature=hex`. Sign every attempt. Env: AWS_ACCESS_KEY_ID (a secret), AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN.
Frames: u32 total, u32 header_len, u32 prelude CRC32, headers (u8 namelen, name, u8 type; type 7 = u16 len + string), payload, u32 message CRC32.
Events (`:message-type` event, `:event-type`): messageStart, contentBlockStart{start.toolUse{toolUseId,name}}, contentBlockDelta{contentBlockIndex,delta{text|toolUse.input|reasoningContent{text,signature,redactedContent}}}, contentBlockStop, messageStop{stopReason} (guardrail_intervened/content_filtered -> refusal; else as 2.5), metadata{usage{inputTokens,outputTokens,cacheReadInputTokens,cacheWriteInputTokens}} (terminal).
Exceptions (`:exception-type`): throttlingException 429, serviceUnavailable 503, internalServer 500, modelStreamError 424 retry; validation 400 no.

### 2.10 Fake provider (provider-fake.R)

Script: list of replies (request n gets `script[min(n,len)]`) or callable(request). Request: n, model, system, tools
(names), messages, last_user, last_results, params. Reply: str, or dict with text, thinking, signature, tool+input+id,
tools[list of name/input], stop, error+status+after (fail after N text deltas), overflow, hang, json, delay, gap, chunk,
usage. Offline, zero price, context 200000, max_output 8192, tools and images. Classifier script: probability / vector / {error,status}.

### 2.11 SSE, retry, rate limits (http-sse.R, http-retry.R, provider-registry.R:1020-1110)

- SSE: split on `\n`, `\r\n`, `\r` over **bytes**, strip a UTF-8 BOM, events end at blank line, `data:` lines join with `\n`, `:` comments ignored; at EOF an unterminated event is delivered only if its data is valid JSON. A 2xx body with no event and not starting `:` -> `The provider's reply is not an event stream: <first 200 chars>`.
- Retry only while **nothing was emitted as a delta**; then same spec after backoff `0.5*2^(min(n,5)-1)` s, reduced by up to 25% jitter. In-stream retryable errors use the same path.
- Retry statuses 408, 409, 429, 5xx; network errors and connect timeouts. Never: 401/403, 3xx, spend cap, idle/first-byte timeout, retry-after > 60 s (`...the server asked to wait N s (retry-after), above max_retry_delay = 60 s`).
- Delay from `retry-after-ms`, else `retry-after` (seconds or HTTP date).
- Error body shapes to read: `{error:{type|status,message,code,details.error_code}}`, `{error:"str"}`, `{detail:{error_type|type,message|msg}}`, `{detail:[{loc,msg}]}`, `{detail:"str"}`, `{message,error_type}`. Message `HTTP <status> <type>: <text>`, redacted, max 500 chars.
- Proactive limiter per provider (shared by threads): headers `anthropic-ratelimit-{requests,tokens,input-tokens,output-tokens}-{remaining,reset}` (reset RFC3339), `x-ratelimit-{remaining,reset}-{requests,tokens}` (reset `6m0s`, `120ms`), retry-after; wait instead of sending into a known zero (default reset 60 s).
- Agent level (agent-run.R:317,1410): context overflow -> compact once and retry; else transient errors retried twice (2 s, 4 s). Non-retryable text: `GoUsageLimitError|FreeUsageLimitError|Monthly usage limit reached|available balance|insufficient_quota|out of budget|quota exceeded|billing|subscription_sharing_usage_limit_exceeded|hit (?:the session|your(?! rate)[^\n]{0,40}?) limit\b`. Retryable text: `overloaded|currently experiencing high demand|rate.?limit|too many requests|(?<![0-9])(?:429|500|502|503|504|520|524)(?![0-9])|service.?unavailable|server.?error|internal.?error|provider.?returned.?error` plus network texts.
- Overflow regexes (agent-run.R:173-189, case-insensitive; copy): `prompt (?:is )?too long|request_too_large|input is too long for requested model|exceeds the context window|exceeds (?:the )?(?:model'?s )?maximum context length(?: of [\d,]+ tokens?|\s*\([\d,]+\))|input token count.*exceeds the maximum|maximum prompt length is \d+|reduce the length of the messages|maximum context length is \d+ tokens|exceeds (?:the )?maximum allowed input length of [\d,]+ tokens?|input \(\d+ tokens\) is longer than the model'?s context length \(\d+ tokens\)|exceeds the limit of \d+|exceeds the available context size|greater than the context length|context window exceeds limit|exceeded model token limit|too large for model with \d+ maximum context length|prompt has [\d,]+ tokens?, but the configured context size is [\d,]+ tokens?|model_context_window_exceeded|prompt too long; exceeded (?:max )?context length|range of input length should be|context[_ ]length[_ ]exceeded|too many tokens|token limit exceeded`; exclude `^(Throttling error|Service unavailable):|rate limit|too many requests`; cerebras `^4(?:00|13)\s*(?:status code)?\s*\(no body\)`. Silent overflow: stop with input+cache_read > window, or length with 0 output and input >= 99% window (never on estimated usage).

### 2.12 Cache plan (prompt-cache.R:192-250)

anchors by api: anthropic/openrouter `[t0, project if present else t1]`; openai `[t0, t1, project]`; others none.
Tail TTL `5m`; once a gap > 240 s occurs between requests, `1h` for the rest of the session. key = `pyptr:`+sha256(project root)[:12].
Frozen prefix (tools_json, system, past messages) must serialise to identical bytes every turn.

### 2.13 Usage and cost (provider-usage.R)

Fields input, output, cache_read, cache_write_5m, cache_write_1h, reasoning, images, total, cost{input,output,cache_read,cache_write,total}, estimated.
Rules: field omitted in a reported usage = 0; null/invalid = unknown; no usage at all = all unknown. Zero price or zero tokens = known 0 cost.
Price rows `{from:"YYYY-MM-DD", tier:"default"|">Nk"|"<=Nk", input, output, cache_read?, cache_write_5m?, cache_write_1h?}` per million.
Select: latest `from <= today`, then highest exceeded `>Nk` threshold by prompt = input+cache_read+writes, else default; unknown prompt size only if all tiers price alike.
Missing cache rates: read = 0.1x input, write5m = 1.25x, write1h = 2x.

### 2.14 Catalogue (catalog-models.R; inst/extdata/models.json.gz, 704 models, 24 KB gzipped, 350 KB JSON)

File: `{schema_version:1, converter:3, generated, source:"models.dev (MIT)", providers{id:{api,base_url,env[],compat,local,capabilities}}, models[], overrides{providers,models[]}, aliases{name:{provider,family}|{ref}}, defaults{pid:{model,small,system1}}}`.
Model: `provider,id,name,family,release_date,context,max_output,reasoning,thinking_levels,thinking_effort,thinking_budget,input,tool_call,structured_output,temperature,prices,status(active|preview|deprecated),owner,type("classifier"),api,capabilities{mid_system,tool_addition,images_in_results,forced_tool_choice},cache_min`.
Copy the shipped file, but regenerate with a ~80-line script (rename source note). Reviewed overrides worth keeping: opus/sonnet-5-5, fable-5-1: cache_min 512, mid_system, forced_tool_choice False; haiku-4-5 cache_min 4096; gemini-3.8-flash cache_min 4096; typesafe jev rows; ollama `clef`, `clef-flash` classifier rows.

Refresh: GET `https://models.dev/api.json` (If-None-Match) and `https://models.dev/models.json?type=decision`; 30 s, 64 MB; written atomically to user cache; cache used only if same converter and newer than snapshot; reviewed data always from the shipped file.
models.dev ids: same names except `together`->`togetherai`, `fireworks`->`fireworks-ai`, `bedrock`->`amazon-bedrock`.
Conversion (catalog-models.R:89-170): skip unless `tool_call`, text output, not deprecated (beta/alpha->preview); `limit.context/output`; `modalities.input` in text/image/pdf; `reasoning_options[]`: `effort{values}` (levels = those, plus off if "none" or a `toggle`), `budget_tokens{min,max}`; no effort list -> off..high; cost `input,output,cache_read,cache_write`, `tiers[{tier{type:"context",size}}]` -> `>Nk`; legacy `context_over_200k` only when no tiers; duplicate tiers dropped; `owner` = prefix of `canonical_model_id`. One bad entry is skipped, never fails the load.
Merge order (later wins; capabilities merge): base < overrides < provider records < registered models < user settings < discovery.
Resolution order: exact ref (case-insensitive) > `provider/rest`: exact id, normalised id (lower, `.`/`_` -> `-`), alias with that provider prefix, else write-in > alias > unqualified id (several providers: the one with a key, else the owner's, else ambiguous) > provider name (first declared model, else default). `:level` suffix is stripped only if the whole string did not match and the suffix is a level (`ollama/name:tag` keeps working). Alias pick: non-deprecated, prefer active, newest release_date, then shortest id. Suggestions only (never resolve): family newest, substring, edit distance (`difflib`). Write-in: tool_call = remote non-classifier, text only, no thinking.
Clamp level: requested, then higher levels, then lower, else off.

### 2.15 Model listing and Ollama discovery

Listing (provider-registry.R:104-290): anthropic `/v1/models?limit=1000` (`after_id`, `has_more`,`last_id`; fields `display_name,max_input_tokens,max_tokens,capabilities{thinking,image_input,pdf_input,effort{...supported}},lifecycle`); google `/models?pageSize=1000` (`pageToken/nextPageToken`, `models[].name` minus `models/`, `inputTokenLimit,outputTokenLimit,thinking,supportedGenerationMethods` must include generateContent); LM Studio `/api/v1/models` (`key,type=="llm",loaded_instances[].config.context_length,max_context_length,capabilities`); others `/models` `data[]` (context: `context_length|max_context_length|limits.max_context_length|max_model_len|context_window|meta.n_ctx_train`; `supported_parameters`; `architecture.input/output_modalities`; `reasoning.supported_efforts`). Limits 4 pages, 4 s total, 1 s each, 8 MB, 4096 models, repeated cursor = failure. Sparse records never erase catalogue facts or guess limits. Cached 5 min per (endpoint, headers, key fingerprint); failures cached and keep old rows.
Ollama (catalog-models.R:1361-1560): GET `/api/version`, GET `/api/tags` (`models[].name,digest,details`), POST `/api/show {model}` (`capabilities[] completion|tools|vision|thinking|decision, parameters (regex `^\s*num_ctx\s+(\d+)`), model_info["*.context_length"], thinking.values, remote_host, remote_model`). 1 s per request. context = min(num_ctx, trained) only when num_ctx configured, else unknown. local = loopback and not remote/cloud; local price 0. Cloud tag = `(:|-)cloud$`. **Local-only is the default**: non-loopback, cloud or remote models are refused before any data is sent: `Local-only Ollama inference refused <ref>: <why>. ... never falls back to a cloud route`; only a human setting relaxes it. Never start a server or pull a model (`ollama pull x` is suggested). Decisions need Ollama >= 0.35.1.

## 3. Lessons (rules; DEVIATIONS ids)

1. Unknown is not zero: usage, cost, tokens, context (D-015, 021, 022, 025).
2. Never retry after a delta was delivered; if unsure whether something was delivered, do not retry (D-012).
3. Stop/error/code fields from servers are untrusted types: a non-string is an error, never coerced (D-022, 027, 031, 034).
4. Adapters never raise after start; a malformed part is ignored or ends in one error event (D-026, 034).
5. Headers come from the *resolved* (session-scoped) provider record; merge case-insensitively; records never replace auth (D-023).
6. Budget thinking with no room: send none rather than an invalid request (D-023).
7. tool_call False: send no tools and no tool_choice, but still send history (D-029, 032, 035).
8. Match no model names in code; request shape comes from model data (D-393). Never run a similar model for an unknown name (D-392).
9. A context tier must yield one price row; a converter change must invalidate caches, including the ETag (D-250).
10. max_output often equals the window: cap output at window/2 (D-250).
11. A provider alias with no model is an error, not a fuzzy match; typos in saved `model` settings warn at write time (D-250).
12. Ollama evidence is in memory: prepare the selected model automatically before the first request of every process (D-250).
13. Listing must not spawn CLIs or block a run; CLI discovery only on explicit refresh, full model ids never moving aliases (D-325, 326).
14. Check abort before each stream unit and at end of body, so an abort never ends as `stop` (D-254).
15. Plan usage limits, spend caps and quota errors are final (D-282, 033).
16. Accumulate deltas in lists and join once (linear).

## 4. Python version

Files: `providers/{__init__(registry, Provider, stream),base(Normaliser, helpers),anthropic,openai_chat,openai_responses,google,bedrock,fake,ollama(discovery)}.py`, `http.py` (client, SSE, retry, limiter), `catalog.py`, `usage.py`, `messages.py`, `data/models.json.gz`.

```python
@dataclass(frozen=True)
class Provider: id; api; base_url=None; auth: tuple[str,...]|Callable|None=None; models=(); compat={}; headers={}; type="chat"; aliases=(); local=False; offline=False; discover=None
@dataclass
class Model: ref, provider, id, name, api, type, context:int|None, max_output, reasoning, thinking_levels, thinking_effort, thinking_budget, input, tool_call, structured_output, temperature, prices, capabilities, status, owner, cache_min, locality
class Adapter(Protocol):
    api: str
    def build(self, model, ctx: Context, opts) -> Request           # url, headers, content: bytes, sign=None
    def events(self, response: httpx.Response, model) -> Iterator[Event]   # a plain generator
def stream(model, ctx, *, signal=None) -> Iterator[Event]           # owns retries, returns message in the done event
def resolve(ref: str | Provider, *, strict=True) -> Model
def models(query=None, provider=None, refresh=False) -> Table
def providers(check=False) -> Table
def cost(usage, model, when=None) -> Cost                           # fields float|None
```
- A normaliser is one generator over decoded SSE objects holding local block state; `try/except` around it emits the single error event. No push/finish/fail objects, no callbacks.
- `httpx.Client` shared per process; `client.stream("POST", ..., timeout=httpx.Timeout(120, connect=20))`, `follow_redirects=False`. Split SSE on `resp.iter_bytes()` yourself with `bytes.splitlines` (httpx `iter_lines` also breaks on U+2028, corrupting JSON).
- Ctrl-C: KeyboardInterrupt closes the response (context manager) and yields `aborted`. Sub-agent threads check an `threading.Event` per chunk; close the response from the canceller.
- Retries: a `for attempt in range(4)` loop around one request, flag `committed`. Limiter: dict per provider + lock + `Event.wait`.
- SigV4: `hmac`, `hashlib`; CRC: `zlib.crc32`; dates: `email.utils`, `datetime.fromisoformat`; suggestions: `difflib`.
- Messages: dataclasses with `to_json/from_json` using the 2.1 names. Serialise requests with `json.dumps(separators=(",",":"), ensure_ascii=False)`; dicts keep order, so no verbatim-JSON splicing (parse opaque `json` with `json.loads` and re-dump; insertion order is kept) and no per-session serialisation memo.
- Tool schemas from signatures; argument validation ~60 lines: object/array/string/number/integer/boolean/null, enum, required, additionalProperties; lenient (integral float -> int, scalar -> one-item array); errors like `'a.b' must be integer, not str of length 1.`, `missing required property 'x'.`, `unknown property 'x'.` (json-schema.R).
- Argument preview while streaming: a ~40-line closer (close string/brackets, drop dangling token), throttled 0.1 s; final parse `json.loads(s, strict=False)` (raw control characters) plus doubling invalid backslash escapes (json-partial.R).
- Disappears: reactor/pump, curl handles, splitter objects, adp_buffer, process_jsonl glue (CLI brief), check_adapter()/conformance service (golden tests instead), adapter capability lists used only by tests, `http_ndjson`, per-provider static rate, usage row validation.
- Budget: about 2,500 code lines.

## 5. Tests worth porting (offline, fake server or recorded SSE)

| Behaviour | Input -> expected |
|---|---|
| Chunking invariance | each adapter fixture fed whole, 1 byte at a time, random sizes -> identical events and message; copy `tests/testthat/fixtures/sse/<api>/*` with `.events.json`/`.message.json` goldens |
| Event order | exactly one start first, one terminal last |
| Truncation | stream cut before message_stop / finish_reason / response.completed -> one error(network) with partial |
| Retry | 529 then 200 -> success; overload before first delta retried; after a delta not retried; `retry-after: 2` honoured; `3600` fails at once; spend-cap 429 never retried; at most 4 attempts |
| Usage | no usage -> None and cost None; `cache_creation_input_tokens` -> 5m write; null keeps earlier value; Gemini input = prompt - cached |
| Cost | tiers `>200k` chosen by prompt size; future `from` ignored; unknown cache rate defaults 0.1/1.25/2 |
| Anthropic body | 1h markers on t0 and project block; off with no "off" level -> no thinking; budget model, max_tokens 1000 -> no thinking; forced tool_choice not sent when unsupported; prefix bytes identical across turns |
| Replay | signed thinking/reasoning items verbatim to same model; none of them to another provider; foreign ids normalised and results follow; Mistral ids 9 chars, collisions distinct |
| Images | text-only model gets the omission note; OpenAI chat tool images follow as a user message |
| Headers | record cannot override x-api-key; anthropic-beta tokens joined; key never in URL, log or error text |
| Completions | `<think>` split across chunks; two calls with index 0 and different ids stay two; object arguments re-serialised; error code "abc" is not a status |
| Responses | items found by item_id; encrypted_content backfilled from completed; incomplete/max_output_tokens -> length |
| Resolve | `sonnet` -> newest claude-sonnet; `openai` -> default; `claude-sonnet-5.5` = `-5-5`; unknown `anthropic/zzz` written in with one notice; `gpt-99` alone -> error with suggestions; `ollama/x:latest` not read as thinking level; `opus:max` kept or clamped with notice |
| Hand-off | orphan tool call gets "No result provided"; failed turns dropped |
| Listing | providers() never registers or prints a key; one bad setting marks only its row; 401 with check -> reachable |
| Credentials | base URL changed after key bound -> refused; redirect refused; sk-ant-oat refused |
| Ollama | non-loopback or `:cloud` refused under local-only before any POST of content; version < 0.35.1 refuses decisions |
| Bedrock | SigV4 known vector; frame CRC mismatch -> error; no tools -> history calls as text |
| Performance | 40,000 deltas in linear time |
