# Port brief 01: agent loop, evaluator, workspace, budgets, retries, queues, background

Source: gptr `R/` (file:line below are into that folder). Where this brief and DESIGN.md disagree, see section 6. "r tool" in gptr is the `python` tool in pyptr. K = keep, S = simplify, D = drop.

## 1. What the user sees

### 1.1 Run lifecycle and statuses

| Feature | Semantics | Mark |
|---|---|---|
| `peter("task", obj, ...)` | runs to settlement on the calling thread, returns the session | K |
| `session.status` | `idle`, `running`, `waiting` (background needs a person), `aborted`, `error`, `max_turns`, `blocked` (approval needed, nobody can answer), `budget` (agent-run.R:1655) | K |
| raise on failure | a foreground call ending `error`/`blocked`/`budget`/`max_turns` raises, with `.session` attached (gptr-gateway.R:1299). `aborted` does not raise (Ctrl-C re-raises KeyboardInterrupt) | K |
| `session.turns` | counts prompts, not model requests | K |
| `.run=False` | build the session with the prompt queued as a follow-up; no model call | K |
| `max_turns` | cap on model requests per run: 50 for `peter()`, 200 per console prompt, per-call override (utils-options.R:13; console-repl.R:740). Not replaced by `budget` | K |
| busy | calling run on a running session by any path other than steer raises "session <id> is running; steer it ... or wait for it" | K |
| nested `peter()` inside agent code | at most 20 per python call (team/fan-out counts as one): "too many peter() calls in one evaluation (limit 20, ...)" (agent-run.R:1070) | K |

Errors by status: `ProviderError` ("The model call failed: <msg>"), `PermissionError` subclass, `BudgetError` (kind tokens/cost/turns; "The run stopped at its <kind> budget."), `MaxTurnsError` ("The run stopped after its maximum number of turns (N)."). Stored `session.reason`: "the run stopped after N turns".

### 1.2 Session verbs

| gptr | Semantics | pyptr | Mark |
|---|---|---|---|
| `s \|> peter("x")` while running | queued as a steer; idle session: new turn | `s("x")` / `s \| "x"` | K |
| `gptr_steer(s, text, as=c("steer","follow_up"))` | steer: delivered after the current tool results. Follow-up: when the agent would otherwise stop. Idle: taken by the next run. Text redacted; blank refused; returns s at once. Queue not persisted | `s.steer(text)`, `s.follow_up(text)` | K |
| `gptr_step(s, turns=1)` | start queued input, pump until n turns ended or settled; a paused generator is the natural form | `s.step(turns=1)` | S: run n turns then stop (no hidden later progress) |
| `gptr_wait(x, timeout=Inf)` | start idle sessions with queued input (check all before starting any), wait until none running/waiting; timeout returns without error and does not cancel; single session raises its terminal error | `s.wait(timeout=None)`, `await s`, `pyptr.wait([...])` | K |
| `gptr_cancel(x)` | abort runs: cancel requests, kill child processes and child sessions, record partial answer as `aborted`, move queue to `dropped`; idle untouched | `s.cancel()` | K |
| `gptr_on(s, event, handler, matcher=None)` | session-scoped listener; returns a remover | `s.on(event, fn, matcher=None)` | K |
| `gptr_return(x)` in agent code | designate the run's result: `session.value` is the newest designated in any turn, `session.values` lists by turn, `ret(None)` clears; outside a run returns x and notes once "only designates a value while an agent runs" | `peter.ret(x)` | K. S: store the reference (R's copy-below-2MB/by-name/box rules, session-object.R:687, disappear; keep the event record `{turn,name,class,bytes}` only) |
| `.opts$returns` = JSON schema | final answer (or the single code fence it is) parsed, validated, becomes value; mismatch is the notice "the final answer does not match `returns`: ..." (agent-run.R:651) | `returns=` (D11 also checks `ret()`) | K |
| `gptr_jobs(kill=False)` | table id, kind (`session`,`bg`,`artifact`,`mcp_serve`,`worker`,`cli`), name, pid, status, started; kill stops all; a stopped job reads `stopped`/`aborted`, never `error`; children killed at exit (proc-supervise.R:470-600) | `peter.jobs(kill=False)` | K |
| `gptr_usage(x, by="session"\|"agent"\|"model"\|"route", detail=False)` | group, requests, input, output, cache_read, cache_write, cost + totals; unknown stays None (never 0); footer "1.2k tokens in + 1 request of unknown tokens, $1.2000 + 1 request of unknown cost"; detail = per request and prompt component token estimate with `cached` flag | `pyptr.usage(...)` -> rows/DataFrame-able | K; S: detail ledger may go (shrink-plan row 291) |

### 1.3 Budgets (D15 overrides: no default token/cost limit)

- `budget={"tokens":, "cost":, "turns":, "runs":}` per call, or config `budget`. `turns` counts model requests (retries, sub-agents included). `runs` only for `until`/goal/loop. Old default 2e6 tokens/$5 is gone (stateful-plan.md "Spending limits").
- Charged to the run, its outer runs, ancestors and a shared team/fan-out pool (one budget per top-level call). A child's own budget applies to its share.
- Token check uses used + estimated next input > limit; cost and turns use used >= limit. Checked before every request, so the last reply can exceed.
- Interactive: asks `<reason>.` with choices "Extend it by the same amount" / "Stop the run" (default stop); sub-agent prefix "sub-agent <name>: ". Reasons: "the next request (~N tokens) would exceed the tokens budget of this call (B; used U)" or "the <kind> budget of this call (B) is reached (used U)".
- `budget_near` once per kind at 80%. A per-call cost limit on an unpriced model says once: "The cost budget of this call ($X) is not enforced: <model> has no prices, so its cost is unknown; tokens and turns limits still apply." K.

### 1.4 Ctrl-C, pause menu, type-ahead

- Ctrl-C during a run opens (terminal, IDE, interactive only) `? Paused` with keys `s steer`, `f follow-up`, `c continue` (also empty Enter), `a abort`, `b background` (foreground only). `s`/`f` read at `steer> ` / `next> `. Other text is kept in history, not sent ("not a key"). A second Ctrl-C aborts. Continue must leave the work as if never paused. Where no menu: Ctrl-C aborts, keeps
  the partial session, re-raises. (console-interrupt.R:14-330). K.
- While an answer runs in the chat: Enter = steer, Tab = follow-up (`type_ahead` setting swaps); drafts starting `/` or `!` are always follow-ups; live row counts `1 steer queued`, `1 follow-up queued`, `2 queued`; Up on empty draft takes back the newest undelivered message; after abort/error nothing queued is sent (goes to input history). Detail belongs to the console brief.

### 1.5 Background (experimental in gptr)

`peter(..., background=True)` returns a running session; pipe in = steer; `wait`, `cancel`, `jobs`. A background run never asks at an idle prompt: nothing runs, status `waiting`, `reason` "waiting for approval|an answer: <summary>", notice "Background session <id> is waiting for approval: ..."; `wait()` continues and asks then. Other notices: "Background sessions are experimental." (once),
"Background session <id> changed a, b and 3 more in your workspace.", "background session '<first prompt, 40 chars>' done|<status · reason>". K (threads, D16); drop the `later` timer, idle ticks, `background_tools` option and the front-end support matrix.

### 1.6 Settings (utils-options.R:8-35; only those of this area)

| Setting | Default | Mark |
|---|---|---|
| max_turns / max_turns_console | 50 / 200 | K |
| max_nested_calls | 20 | K |
| r_timeout (seconds, only when no human can answer) | 3600 (with a human: none) | K as `timeout` |
| r_output_tokens / r_max_images / helper_output_tokens | 4000 / 3 / 1500 | K constants |
| plot_width, height, res | 768, 512, 120 | S: constants |
| out_keep / spill_days | 20 / 7 | S: constants |
| compact_at | gptr now [0.6, 200000]: earliest of share of window and tokens; inf = never | K (D14) |
| max_retry_delay / max_attempts | 60 s / 4 | K |
| connect / first_byte / idle timeout | 20 / 120 / 90 s; no total stream timeout | K |
| noninteractive_ask | "stop" (else "deny": tell model and go on) | K |
| context (per call) | `summary` (default) / `names` / `none` workspace context | K |
| protect_size, value_copy_max, values_max_bytes, check_prefix, value/undo details | - | protect_size: gate brief; value_* D |

### 1.7 Model-facing members of this area

`peter.describe(x, budget=150, level=None)`, `peter.plot(which=None, width=1000, height=700)` (attach current or stored plot k, or an omitted image id, to the running result), `peter.out(id, stream="stdout"|"stderr", lines=None)` (full text of a truncated result), `peter.ret(x)`, `peter.compact()` (new, stateful-plan), `peter.jobs()`. All but ret/jobs are
read-only, never recorded in the replay notebook. K all (D5 lists neither `out` nor `plot`).

## 2. Mechanism

### 2.1 The loop (agent-loop.R:14-205) -- write it as two plain nested loops in a generator

```
steer = take_all(steer_q)                       # poll at start
while True:                                     # outer
    more = True
    while more or steer:                        # inner: one iteration = one turn
        if turns == max_turns: return "max_turns"
        deliver(pending operator notes + steer); turns += 1
        msg = request()                         # retries inside, section 2.6
        if msg.stop_reason in (error, aborted): finish_turn; return msg.stop_reason
        calls = tool calls of msg
        results, terminate = run_tools(calls) if calls else ([], False)
        more = bool(calls) and not terminate
        decision = finish_turn(msg, results); emit turn_end   # may end or add messages
        if decision ends: return reason
        if turns == max_turns: return "max_turns" if more or decision continues else "stop"
        steer = decision.messages + take_all(steer_q)
    follow = take_one(follow_q)                 # only when it would stop
    if not follow: return "stop"
    steer = follow
```
Rules: every queued steer is delivered at the next boundary, in order; one follow-up at a time; never dequeue when the cap forbids another request (stays queued). `terminate` only if all results of the batch set it.

finish_turn (agent-run.R:1134-1165): blocked -> end `blocked`; abort flag -> `aborted`; reply with `stop_reason == "length"`, no calls, blank text -> once, append operator reminder "Your previous response hit the output token limit before producing any reply or tool call. Keep reasoning brief and output your reply or tool call now.", twice -> error "The model hit its output token limit before
producing a reply or tool call."; other `length` replies -> notice "The reply stopped at the model's output limit, so it may be incomplete."

### 2.2 Run start, settle, abort

Start (agent-run.R:962-1010): refuse running session; status running; freeze prompt on first run (`session_start` reason `new`/`resume`/`fork`/`child`/`replay`; blocks returned by handlers go into the first user message before its text, after context blocks); `agent_start`, `turn_start`; append input. Without input (step/wait): take the older of queue heads (follow-up first if older than the first
steer), else any steer, else any follow-up; else continue if the last non-failed message is not a final answer; else error "nothing to run: no input, an empty queue and a finished answer". A startup exception settles the run as `error` (or aborts on KeyboardInterrupt) and re-raises.

Settle (agent-run.R:1647-1712), must run exactly once and never be skipped: map reason to status (`stop`->`idle`); persist last answer text (not for error/aborted), `returns` value; a persistence failure turns `idle` into `error`; clear the run from the session; `agent_end{status, reason, usage rows of this run, turns}`. Unexpected exception -> status error, "internal error in the run: <msg>".

Abort (agent-run.R:1771-1840): set flag+reason (`interrupt`, `user`, `plugin`, `waiting`); cancel request; abort child sessions recursively; if a reply was streaming, append the partial assistant message with `stop_reason="aborted"`, `error_message="aborted (<reason>)"` and its usage (unknown fields None, cost unknown; counted once per request id); queue -> `dropped`.

A second turn switching model/thinking requested during a run applies at the next request boundary.

### 2.3 Events (names are public: hooks and listeners)

`{type, session, run, agent("main"), turn, ts, ...}`: `session_start(reason)`, `agent_start`, `turn_start`, `message_start(role)`, `message_update(index, kind=text|thinking|toolcall, delta)` (delta only, redacted with a hold-back), `message_end(role, message)`, `before_request(provider, model, request_id, tokens_est)`, `usage(row)`, `retry_start(attempt, delay, class)`, `retry_end(attempt, ok)`,
`tool_execution_start(tool_call_id, tool_name, input)`, `tool_execution_update(..., text)`, `tool_execution_end(tool_call_id, tool_name, is_error, elapsed, details{fields}, refused)`, `turn_end(message, results)`, `queue_update(op=add|take|withdraw, which, text, source, steer, follow_up)`, `budget_near|budget_exceeded(kind, budget, used, estimate)`, `agent_end`. Hooks that
answer: `tool_call` -> `{decision: block|modify, reason, input}`; `tool_result` -> patch any of content/details/is_error; `permission_request` -> allow/deny; `input` -> handled/replaced text; `request_params` -> patch only the adapter's declared non-prefix fields.

### 2.4 Queue items and their message texts (agent-run.R queue_item_message; session-object.R:927)

Item `{text, blocks, source, t}`; user sources `pipe|pause_menu|repl|api_user`, plus `extension|agent`.

| Case | Message |
|---|---|
| user steer after the run's first request | operator message "The user sent this message while you were working: <text>" (keep origin text) |
| user steer before any request, or follow-up | plain user message |
| extension | user role: "Extension <name> sent this note (not from the user): <text>" |
| agent report | user role block `<agent_report from="name">` |

Steer attachments: text blocks only. Model code may not steer its own session tree (PermissionError "model code cannot send steering messages to its own session tree") except the first follow-up of a never-run session.

### 2.5 Tool dispatch (agent-dispatch.R)

Per call, in source order: lookup among tools *declared to the model* -> validate args (JSON Schema) -> `tool_call` hooks -> gate (policy, ask) -> checkpoint before -> execute -> checkpoint after -> `tool_result` hooks -> redact + truncate to the tool's output budget -> append `tool_result` message -> emit end. Never raises: every failure is an error result. Exact texts:

- `Tool <name> not found`
- `Invalid arguments for <name>: <errors; ...>`; unparsable JSON: "the arguments are not valid JSON"
- reply stopped by `length`/`refusal`: every call unrun: "Tool call not executed: the response stopped (length) before the call was complete."
- "Tool execution was blocked: <why>"; "Tool call not executed: the run was aborted (user)."
- denial: `Permission denied: <reason>. Explain what you need or choose another approach. Nothing in this call ran.`; with the person's text: `The user declined this call and said: "<text>". This is the user's own instruction: do that instead; any call it needs is approved separately.`
- interrupt: "Interrupted before the tool ran; the call was not executed." or "Interrupted after 1.2 s; side effects may have occurred." (record it, then let KeyboardInterrupt continue)
- unstorable result: "The result of <name> cannot be recorded in the transcript: <why>"
- calls left unanswered in history get a synthetic result at request build: "No result provided", or "interrupted after N s; side effects may have occurred" after an aborted turn (provider-transform.R:366). Required: providers reject orphaned tool calls.

Non-interactive ask (`noninteractive_ask="stop"`): status `blocked`, result "Permission denied: approval is needed and no one can answer in this run. The run stops here.", stored error "The run stopped: `<tool>` needs approval and no one can answer in this run. <how>"; for `ask`: "The run stopped: the model asked a question and no one can answer in this run: q1 | q2". `how`: `Mode "x" comes from
<source>. Allow it with mode="auto", a permission rule, or run interactively.`

**Nested calls** (member calls made by agent code, e.g. `peter.sh`): same gate as a tool call, events and ids `<outer id>/<k>`, at most 20 recorded per outer call as `{tool, summary[:60], is_error, level}` in the result details; an error raises inside the agent's code. With D7 (audit hook) the static "listed level" bookkeeping (agent-dispatch.R:520-560) disappears.

Python tool schema: `code` (required, string); `record` (bool, "Record this code in the user's document (default true). Use false for throwaway inspection.") and `note` (string, one-line decision recorded as a comment) when a recording is bound; `timeout` (number) only when no human can answer. `record=false` is forced back to true if the code changed objects (tool-r.R). Description to adapt
(tool-r.R:7-16): "Run R code in the user's live R session. Objects persist between calls and belong to the user. Returns printed output, messages, warnings, errors with a traceback, and plots as images. Execution stops at the first error. Output beyond about 4000 tokens keeps the first 40% and last 60% and names a peter$out(id) handle for the rest. To set up MCP servers, skills or settings in gptr
itself, or find its APIs, use peter$search(\"words\") and peter$help(\"gptr\") inside r; ..." Guidelines: inspect and compute on live objects, never reload data already in memory; assign results and print compact summaries, not whole objects; keep object names/arguments, replace inputs only on request. Snippet: "Run R code in the user's live session (objects persist; plots come back as images)".

### 2.6 Retries and overflow (three layers)

1. **Transport** (http-retry.R:168-235), up to 4 attempts, delay = server `retry-after` else `0.5*2^(min(n,5)-1) * (1 - 0.25*random)` s. Connect timeout and network errors retry; idle-stream timeout does not; 3xx never followed; 401/403 `auth` no; 429 with code `enforced_spend_limit_reached` `spend_cap` no; 408/409/429/5xx retry, but `retry-after` > 60 s fails
   at once. No retry once any content of the reply was delivered.
2. **Agent** (agent-run.R:run_retryable): at most 2 more, waits 2 s then 4 s, resend the same request, only if not overflow, class not in {spend_cap, auth, retry_after, redirect, billing, context_overflow, no_key, not_available, untrusted, invalid_argument, invalid_spec, missing_package, process, plan_limit, cli_check, model_refused}; classes overloaded/rate_limit/network/timeout_* and
   status 408/409/429/529/>=500 retry unless the text matches non-retryable; else text must match retryable. The wait is interruptible.
3. **Overflow**: compact once, resend; a second overflow ends "the context is still too large after one compaction and retry: <msg>". Also a `stop` reply whose reported input > window schedules compaction before the next request.

Error class from status when unnamed: 401/403 auth, 429 rate_limit, >=500 overloaded.

Regexes (case-insensitive, `re`; from Pi, MIT -- keep the attribution) (agent-run.R:264-300):

```python
OVERFLOW = [r"prompt (?:is )?too long", r"request_too_large", r"input is too long for requested model",
 r"exceeds the context window",
 r"exceeds (?:the )?(?:model'?s )?maximum context length(?: of [\d,]+ tokens?|\s*\([\d,]+\))",
 r"input token count.*exceeds the maximum", r"maximum prompt length is \d+",
 r"reduce the length of the messages", r"maximum context length is \d+ tokens",
 r"exceeds (?:the )?maximum allowed input length of [\d,]+ tokens?",
 r"input \(\d+ tokens\) is longer than the model'?s context length \(\d+ tokens\)",
 r"exceeds the limit of \d+", r"exceeds the available context size", r"greater than the context length",
 r"context window exceeds limit", r"exceeded model token limit",
 r"too large for model with \d+ maximum context length",
 r"prompt has [\d,]+ tokens?, but the configured context size is [\d,]+ tokens?",
 r"model_context_window_exceeded", r"prompt too long; exceeded (?:max )?context length",
 r"range of input length should be", r"context[_ ]length[_ ]exceeded", r"too many tokens",
 r"token limit exceeded"]
NOT_OVERFLOW = [r"^(Throttling error|Service unavailable):", r"rate limit", r"too many requests"]
BODYLESS_CEREBRAS = r"^4(?:00|13)\s*(?:status code)?\s*\(no body\)"   # provider cerebras only
NON_RETRYABLE = (r"GoUsageLimitError|FreeUsageLimitError|Monthly usage limit reached|available balance|"
 r"insufficient_quota|out of budget|quota exceeded|billing|subscription_sharing_usage_limit_exceeded|"
 r"hit (?:the session|your(?! rate)[^\n]{0,40}?) limit\b")
RETRYABLE = (r"overloaded|currently experiencing high demand|rate.?limit|too many requests|"
 r"(?<![0-9])(?:429|500|502|503|504|520|524)(?![0-9])|service.?unavailable|server.?error|"
 r"internal.?error|provider.?returned.?error|exceeded request buffer limit while retrying upstream|"
 r"network.?error|connection.?error|connection.?refused|connection.?lost|other side closed|fetch failed|"
 r"getaddrinfo|ENOTFOUND|EAI_AGAIN|upstream.?connect|reset before headers|socket hang up|"
 r"socket connection was closed|timed? out|timeout|terminated|websocket.?closed|websocket.?error|"
 r"ended without|stream ended before message_stop|stream ended before a terminal response event|"
 r"http2 request did not get a response|retry delay|you can retry your request|try your request again|"
 r"please retry your request|ResourceExhausted|subscription_sharing_usage_unavailable|"
 r"subscription_sharing_user_unavailable|could not resolve host|failed to connect|recv failure|"
 r"send failure|ssl connect error|transfer closed with|empty reply from server")
```
`is_overflow`: error class context_overflow, or error text matches OVERFLOW and not NOT_OVERFLOW, or (usage reported, not estimated) `stop` with input+cache_read > window, or `length` with output==0 and input >= 0.99*window.

### 2.7 Usage rows, context estimate, compaction trigger

Row: request_id, session, agent, parent_id, provider, model, route, input, output, cache_read, cache_write_5m, cache_write_1h, reasoning, images, cost, tier, stop_reason, started, seconds, estimated, multiplier. Added to the session and every ancestor (dedupe by request_id); stored in the session log so resume keeps totals. No reported counts: estimate (`estimated=True`), except a rejected
or never-sent request (status>=400 / connect failure, no content) which is 0/0. Unknown is None.

Context size = last provider-reported total (input+output+cache) of a successful reply + m * estimate of what followed; else m * estimate of everything. `m` = EWMA of reported/estimated: `m = exp(0.5*ln m + 0.5*ln clamp(reported/est, .5, 3))`, only when est>=150; priors anthropic 1.35, google 1.10, else 1.0 (utils-tokens.R:est_multiplier).

Trigger (stateful-plan.md wins): at the request boundary, not during a retry, once: tokens >= min(0.6*window, 200000, room rule); unknown window counts 200000. Room rule (prompt-compact.R:25): `min(window - min(max(30000,.10w), .25w), window - max(16384, mo + 2*4000))`, `mo = min(max_output, w/2)`. Request max_tokens = that `mo`, else 16384. After a threshold compaction wait
for +20% of the threshold before the next. No idle "cold" rule. Never on CLI routes.

Images per request: drop oldest (all copies) while count > model's max_images or total > 32 MB; replace with `[image omitted: peter$plot("<first 8 hex of sha256 of data>")]` and remember the choice on the session path so the prefix stays stable.

Token estimate (utils-tokens.R): `ceil(ascii/cpt + 0.848*cjk + 0.35*other_nonascii)`, cpt: prose 4.36, code 3.24, r_output 2.13, str 2.01, csv 1.57, json 2.90, error 2.98, describe 2.39. Images: anthropic `ceil(w/28)*ceil(h/28)` after scaling long edge <=1568 and shrinking 1% steps until <=1568; openai `ceil(ceil(w/32)*ceil(h/32)*1.2)`; google 1120.

Each request also carries a small context block, appended only when it changes (agent-run.R run_identity): `Current request in gptr/Peter (R): requested/resolved "p/m" via "api". Prior completed response_model: "x"|not reported. Current response metadata may arrive after generation; console footers show it when supplied. Configuration does not verify backend identity. ...` (prompt brief owns).

### 2.8 Evaluator (eval-core.R)

Contract: run code in the namespace, statement by statement, stop at first error, return `EvalResult(status, events, n_done, n_total, changes, elapsed, images, assigned, outputs[per stmt], interrupted_after)`; status `ok|error|timeout|interrupt|blocked|parse_error` (D: `denied` from gate); events `source|output|message|warning|error|interrupt|plot` in true order. **Never keeps the value.**
Parse error / blocked: nothing evaluated. Output consecutive writes merge. Show the last expression (Jupyter rule, D6). Restore on every exit path everything the evaluator changed; report what the *code* changed (cwd, env var names, sys.path), never values.

While a person watches and depth is 0, output is also echoed live in the console margin (column 4, redacted, at most 5 rows per call then `(+N more lines)`); sub-agent output is not echoed; warnings show as `Warning: <text>` when they happen.

Traceback: only the agent's frames (after the evaluator frame), at most 20 (first 5, `... N frames omitted ...`, last 15), 120 chars per line.

Guard before running (eval-guard.R) refuses what would end, pause or hang the user's process. Message: "Not run: the code calls or refers to quit(), which would end, pause or hang the user's R session. Nothing was evaluated. Use the ask tool to talk to the user."; "Not run: the code reads standard input,
which would hang the user's R session. Nothing was evaluated."; "Not run: the code contains the marker [secret:NAME]. Read the value with Sys.getenv(\"NAME\") instead. Nothing was evaluated." Keep the `[secret:` literal check (the model copying a redaction marker into code).

Time limit: only when no human can answer (else none): "Timed out after %gs (limit set by the harness)." / "... before expression i of n." / "... during expression i of n (exceeded limit before returning)." Interrupt: event "Interrupted by the user." with seconds.

Plots: each finished figure is one `plot` event after the text printed before it; PNG 768x512@120; attach the first `min(3, floor(0.6*budget/image_tokens))`, store the others' paths for `peter.plot(k)`; at most 50 rendered. With no display never pop windows or write stray files; with a person, their own windows still show. Calls served to CLI routes also draw on the user's display.

RNG: gptr gives each session its own random stream and restores the user's state (eval-core.R rng_swap): agent code never advances or reseeds the user's RNG.

### 2.9 Model text of a result (eval-format.R, utils-text.R:48)

Lines: cleaned output (strip ANSI/OSC, keep last `\r` frame per line); `Warning in <call>: ...`; `Error in <call>: <msg>  [expression at line N]` then `Traceback (outermost first):`; `[interrupted by the user after %.1f s; side effects may have occurred]`; `[plot k attached]`; then tail: `[plot k not attached: peter$plot(k)]` (or `plots a-b ... peter$plot(k)`), `[N plots not
rendered]`, object lines (max 12, then `(+ n more object changes)`), `[working directory changed: a -> b]`, `[options changed: ..]`, `[environment variables changed: ..]`, `[attached: ..]`, and when not ok `[status: blocked|parse_error; nothing was evaluated]` or `[status: error; 1 of 3 top-level expressions completed; 0.12s]`. Empty: `[no output]`. Object lines: `+ name <DataFrame 10 x 3>`,
`~ name <list> modified` (+ ` (in the source workspace)` for overlay), `- name removed`.

Truncation: budget = 4000 tokens minus image tokens (min 200); halved (min 200) when the session is above half the compaction threshold (not on CLI routes). Lines > 400 chars are split first. Keep head 40% / tail 60% of the kept lines around `[... N lines omitted; all: peter$out("<id>")]`; full text goes to the session store (last 20, ids `o`+6) and a redacted spill file.

Member results printed inside a call share a budget: min(1500, 0.6 * what remains of 4000); printed head/tail 40/60 with `[... N lines not printed; index the value, e.g. x[a:b]]`.

Result details kept in the transcript: code, record, note, status, n_done, n_total, objects{added,modified,removed}, plots, warnings, error, changes, elapsed, out_id, spill, outputs (per successful recorded statement: first 12 non-empty lines of 76 chars, plus total count), nested, value (name passed to ret), plot_files. `is_error = status != "ok"`.

### 2.10 Workspace context (env-snapshot.R, env-history.R)

Snapshot row per name: name, kind (value|promise|active), identity (address), class, shape, fingerprint, bytes, about(estimate). Never triggers computation. Skips RNG/last-value names. Diff: added = new names; removed = gone; modified = identity or fingerprint changed, or the name is a static assignment target of the code (subscript/attribute assignment, in-place calls, `for` targets,
augmented assign; names assigned only inside function bodies count only via `global`).

Blocks (all before/in user messages):

| Block | When | Budget | Content |
|---|---|---|---|
| `<workspace env="globalenv" objects="n">` | first message | 600 | at most 12 lines `name  class  shape  size` aligned, largest first, ties by name, then `(+ n smaller objects: use ls())`; `(no objects)`; `names` mode: comma list; overlay adds "Reads fall through to globalenv; assignments stay here." |
| `<workspace_changes>` | each later turn, if any | 300 | `+ name class shape size`, `~ name`, `- name`, `user ran: <expr>`, `(+ n more changes)` |
| `<attached name="a, b">` | context objects of a call | 1200; 150 each, min 60 | description per object, prefixed `label: ` when several |
| `<skill_content name="..">` | `skills=` | 10000; 5000 each | bodies |

Format `<kind k="v">\nbody\n</kind>` with `"` escaped as `&quot;` (provider-message.R:91). The baseline is retaken at `agent_end` (so the agent's own changes are not reported back as the user's) and after a rewind; a prompt preview changes nothing. `user ran:` = the user's successful top-level statements since
the last request, last 20, one line <=120 chars, excluding any containing `peter()`/coach/harness calls.

Sizes shown: `3 KB`, `1.2 MB`, `about 3.4 GB` (estimated). Counts with thousands separators.

### 2.11 Descriptions (env-describe.R)

`describe(obj, budget)`: build levels (1 = header only, richer after) and return the richest that fits (estimate class describe); else level 1 cut with `  ... (n more lines)` or ` ...`. A failing describer falls back to the default, a failing default to `<?> (describe failed: <msg>)`. Header `<class> shape, size`.

| Type | Levels |
|---|---|
| vector/list of scalars | header; stats line: numeric min/median/max + NA%; str `n unique, e.g. "a", "b"` (40 chars); bool `k TRUE`; category top 3; date range. Sample 1e5 evenly spaced, then "[sample of N]" and `~`/`>=` |
| DataFrame | header (+key); `col:dbl col:str`; `$ col <type> stats` (first 60 columns, then "... and n more columns: ..."); plus first 3 rows of 12 columns |
| 2-D array | header; dtype, row/col names; corner 3x5 |
| sparse matrix | `r x c sparse, n non-zero (x%)`, size |
| dict/nested list | header; keys (20); tree depth 2/3/4, 8 children each, `key: <type> shape = scalar` |
| object | header; fields (30), methods (30) -- never call properties |
| function | `function(a, b=1); n lines`; first 8 source lines |
| fitted model | formula/estimator, n, fit statistic, coefficients |
| session | `<Session> kind, model, status, n turns, $cost`; children |
| lazy/remote (connection, Arrow dataset) | schema only; "tables are not listed (no I/O)" |
| AnnData / plot figure | dims, obs/var columns / layers, data shape |

### 2.12 Environment probe (env-probe.R; prompt section `<r_env>`, frozen, <= 450 tokens)

At most four lines: `R <ver>, <platform>, UTF-8 locale; N cores (use <= N-1 workers); RAM G GB`; `Installed: cat: pkg ver, ...; cat: ...`; `Installed but NOT loadable (do not library() them): p (missing dependency d)`; `Not installed (ask before installing; ...): ...`. Computed without importing anything. Workers: 2 under CI checks.

## 3. Lessons (do not repeat)

1. One settle path, exactly once; late stream callbacks must not revive a settled run; failed or partial replies never execute tools (D-242, P06).
2. Check the abort flag before each stream chunk, each event and the end of body; otherwise an aborted stream ends `stop` or `error` (D-254). Also re-check after every hook: a hook may abort.
3. A refusal before the run starts must leave the queued call in place; with several sessions, check all before starting any (gptr-sdk.R sdk_check).
4. Every tool call needs a result, also after abort, error or interrupt. Append the result and mark it recorded as one uninterruptible step, or a second Ctrl-C records it twice or not at all.
5. An unencodable tool result fails the call, not the run; a store error ends the run.
6. Never swallow KeyboardInterrupt inside the dispatcher: record, re-raise, let the pause policy decide.
7. Budgets: compare only known parts (lower bound), unknown is not zero; never fail closed on unpriced models (D-025). Estimates prove nothing about overflow.
8. Aborted requests are still billed: record their usage once.
9. Describing/snapshotting must never copy, pin, force or load: no stored references to user objects (only numbers/strings), no properties, no `__repr__` of huge objects, no `len` without try, no importing a library to describe (check `sys.modules`), no I/O, no lazy evaluation.
10. Snapshot cost is per request: cache size per object version; invalidate after code that may edit in place (D-357); budget walks (10,000 parts, sample strings); a 1,000-object workspace once cost 285 ms per call. Build the table once (quadratic bug).
11. Names and output may be invalid UTF-8/surrogates: encode with `errors="backslashreplace"` everywhere.
12. A bare `q` is a variable, not quit (D-436): guard only calls/references of the real builtin, and let user definitions shadow (D-037). The guard itself must never raise on any parseable input.
13. Code that failed may have left objects; say so and replay it as a failure (stateful-plan).
14. After restart the agent must be told its objects may be gone (stateful-plan).
15. A long/`timeout=` expression cannot be preempted inside C code: report "exceeded limit before returning", and point to `peter.sh(timeout=)` for hard limits.
16. Waiting sessions need a user message on resume, or the model reads the stale denial as final (D-252). With threads that block on the question (section 4) the problem disappears.
17. A steer on CLI routes is only read after the CLI's answer: say "(after the CLI's answer)" (D-205).
18. No automatic compaction and no context-pressure halving on CLI routes (D-202).

## 4. Python version

**Disappears:** reactor/later and FIFO, loop state machine, copy-safety rules (R1-R8, tracemem), frame walking (`run_current` -> `contextvars.ContextVar[Run]`), sinks and device hooks as such, RNG kind dance, `gptr_shim` (put `peter` into the namespace only if absent; else inject via builtins fallback),
task-callback machinery, `later` support matrix, S3 dispatch (-> `singledispatch`), rbind'd usage frames (-> list of dataclasses).

```python
# loop.py
def run_loop(run: Run) -> Iterator[Event]: ...       # section 2.1; settle in try/finally
class Run: id; session; model; mode; max_turns; budget; cancel: threading.Event; queues; turn
def abort(run, reason="user") -> None
# tools
def dispatch(run, call: ToolCall) -> Iterator[Event]  # returns ToolResult via StopIteration value
# evaluate.py
def evaluate(code: str, ns: dict, *, timeout: float|None=None, echo: bool=False,
             budget_tokens: int=4000, rng: RngState|None=None) -> EvalResult
def format_result(res: EvalResult, budget: int) -> tuple[str, list[Image], str|None]
# workspace.py / describe.py
def snapshot(ns: Mapping, *, sizes=True) -> dict[str, Row]
def diff(old, new, assigned=frozenset()) -> Diff
@functools.singledispatch
def describe(obj, budget=150, level=None) -> list[str]   # pyptr.describer registers
# session.py
Session.steer/follow_up/step/wait/cancel/on/__await__
```

Evaluator recipe (top-level await, linecache traceback and SIGALRM tried on 3.15):
- `tree = ast.parse(code, f"<peter-{n}>")`; put `code.splitlines(True)` into `linecache.cache[name]` (functions defined by the agent keep readable tracebacks and `inspect.getsource`); unique name per call.
- Compile each top statement (`ast.Module([node], [])`), the last one as `ast.Expression` if it is an expression, with `flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT`. Coroutine code (`co_flags & inspect.CO_COROUTINE`): run on ONE persistent event loop (not `asyncio.run`, which closes loops that user clients are bound to); if a loop already runs on this thread (Jupyter), use a persistent loop
  thread and `run_coroutine_threadsafe` with copied context.
- Trailing `;` hides the value: decide with `tokenize` (a `.endswith(";")` test is fooled by comments).
- Show value through `repr`/rich `_repr_*_` captured, capped before building huge strings (`reprlib` or type-aware summaries for big containers); set `ns["_"]` only in IPython.
- stdout/stderr: install a process-wide proxy stream once, lazily, routing by ContextVar to the current capture; `redirect_stdout` is global and mixes sub-agent threads and the user's own prints. Also capture logging handlers bound to the old stream, and fd-level output of subprocesses/C only via `peter.sh`.
- Warnings: `catch_warnings` is not thread safe on GIL builds; hook `warnings.showwarning` once and route by ContextVar.
- Errors: `except BaseException`: `SystemExit` -> error result (never exit), `KeyboardInterrupt` -> status interrupt and re-raise, `RecursionError` fine. Traceback: drop frames until the first whose filename starts `<peter-`; keep later library frames; `traceback.format_exception` gives carets.
- Guard (static + runtime): builtins `exit quit breakpoint input help` (bare), `sys.exit`, `os._exit`, `os.abort`, `os.kill(os.getpid())`, `pdb/ipdb.set_trace`, `code.interact`, `IPython.embed`, `getpass`, `sys.stdin.read*`, `signal.alarm`. At runtime: `sys.stdin` -> object that raises, `sys.breakpointhook` raises, `input` replaced via context-aware wrapper, `PAGER=cat`. Only `os._exit`
  style calls truly need the static check.
- Timeout: main thread on POSIX `signal.setitimer` (interrupts `time.sleep`; raise a BaseException subclass so `except Exception` cannot eat it); other threads/Windows `PyThreadState_SetAsyncExc` (only between bytecodes; does not interrupt a blocking call).
- Plots: if `matplotlib.pyplot` is in `sys.modules`, diff `plt.get_fignums()`/figure revisions around each statement and wrap `plt.show`; `savefig` to PNG; close only figures the agent created and only when no human backend. Same hook point for rich reprs/`display()` (IPython display publisher). Set `MPLBACKEND=Agg` only if nothing imported and no human.
- RNG: save/restore `random.getstate()` and, if imported, `numpy.random.get_state()`; keep the agent's states on the session (seeded from sha256 of session id). Cheap; global `default_rng` objects in the user's namespace are theirs.

Workspace: fingerprint = `(type, shape/len, cheap content probe)`: ndarray/Series/DataFrame hash of ~64 sampled elements + dtypes; containers hash of ids of first/last items; custom objects `vars(obj)` ids. `id` can be reused after free, so compare the whole row. Static targets from `ast` (Assign, AugAssign, AnnAssign, Delete, For, With, NamedExpr, subscript/attribute roots, `inplace=True`,
and mutator methods append/extend/insert/pop/update/add/remove/sort/clear/fill). Skip dunders, modules, IPython `In/Out/_i*`. Size: `nbytes`, `memory_usage(index=True, deep=False)` + sampled object strings, `sys.getsizeof` walk with a seen set, budget 10,000 parts then sample. `user ran:` from IPython `post_run_cell` (or `In`), else new `readline` history items; nothing in scripts.

Probe: `importlib.metadata` / `importlib.util.find_spec`, `os.cpu_count()`, RAM via `os.sysconf`. Proposed list: numpy pandas polars pyarrow duckdb scipy scikit-learn statsmodels matplotlib seaborn plotly torch jax xarray dask joblib anndata scanpy requests.

Loop and threads:
- httpx streaming with `timeout=httpx.Timeout(connect=20, read=90)` (first byte 120); cancel by setting the event and closing the response; retry waits use `cancel.wait(delay)`.
- Ctrl-C/pause menu: a SIGINT *handler* that shows the menu and returns (execution resumes exactly); raising `KeyboardInterrupt` would kill the generator, so raise only on abort or a second press. Install only during a foreground run, on the main thread, and restore.
- Sub-agents/background: `threading.Thread(daemon=True)` with `contextvars.copy_context()`; a session lock guards queues, usage and store appends (usage propagates to ancestors). An approval in a background thread sets `waiting` and blocks on a queue that `wait()` (main thread) answers: no parking, abort, or resume text needed. At exit, cancel and join briefly so logs are not cut mid-line.
- `peter.stream()` yields events; `aio` wraps a thread.

Rough size: loop+run+retry+overflow 450, dispatch 200, evaluate+guard+capture 400, format+truncate 150, workspace+diff+history 250, describe+size 400, budget+usage+tokens 220, queues+background+jobs 180: about 2,250 code lines.

## 5. Tests worth porting (fake provider, offline)

| Behaviour | Input -> expected |
|---|---|
| plain turn | reply text -> status idle, turns 1, events order agent_start, turn_start, message_*, turn_end, agent_end |
| tool turn | call python `x = 2`, then "done" -> `x` in namespace; 2 requests |
| steer | steer queued during a tool -> next request contains "The user sent this message while you were working: ..." |
| steer at end | steer arrives as the reply without calls ends -> one more request |
| follow-up | queued two -> delivered one per would-stop, in order |
| cap | max_turns=1 with a tool call -> status max_turns, queued steer still queued |
| length | empty `length` reply -> one reminder; twice -> error. Non-empty `length` -> notice, idle |
| truncated calls | stop_reason length with a tool call -> not executed, exact text |
| unknown tool / bad JSON | -> error result, run continues |
| orphan call | abort mid tool -> next request has a synthetic result |
| retry | 529 then 529 then ok -> 2 retries, delays 2, 4; 401 -> none; "insufficient_quota" 429 -> none; retry-after 3600 -> fails at once |
| overflow | "prompt is too long" -> one compaction, one resend; twice -> error text "still too large" |
| budget tokens | budget below next estimate -> status budget, no request sent; extend answer doubles |
| budget unpriced | cost budget, model without price -> runs, one notice |
| child charging | sub-agent usage counted in root once |
| abort partial | cancel mid-stream -> partial assistant `aborted`, queue in `dropped`, status aborted |
| eval stops | `a=1\n1/0\nb=2` -> n_done 1 of 3, `a` bound, no `b`, traceback only agent frames, `[status: error; 1 of 3 ...]` |
| eval display | `1+1` -> "2"; `1+1;` and `1+1;  # c` -> none; `x=5` -> object line `+ x <int ...>` |
| order | `print("a"); warnings.warn("w"); print("b")` -> events keep order |
| parse error | -> "nothing was evaluated" |
| guard | `quit()`, `input()`, `sys.exit(1)`, `breakpoint()` refused; `q = 1; q` and `df.q` run |
| SystemExit from library | error result, process alive |
| timeout | no human, timeout 0.2, `time.sleep(3)` -> status timeout, `except Exception` cannot swallow |
| interrupt | KeyboardInterrupt in code -> recorded "Interrupted after ...", re-raised, streams restored |
| restoration | after any exit: sys.stdout/stdin, hooks, cwd-unchanged report, user's random state identical |
| threads | two parallel sessions printing -> no cross-captured output |
| await | `x = await f()` works twice with one client object; also inside a running loop |
| truncation | 10,000 lines -> head/tail 40/60, notice with id, `peter.out(id)` returns all |
| plots | 5 figures -> 3 attached, "[plots 4-5 not attached: peter$plot(k)]" |
| diff | df.loc assignment, `lst.append`, `del y` -> modified, modified, removed; property/generator untouched |
| workspace block | 20 objects -> 12 lines largest first + "(+ 8 smaller objects: use ls())"; second turn shows only user's edits |
| describe | every row of 2.11 within budget; raising `__len__`/`__repr__` -> no exception |
| background | ask in background -> waiting; wait() asks, then completes; cancel -> aborted |
| ret | `peter.ret(df)` -> `s.value is df`; later turn without ret keeps it; outside run returns arg |
| nested cap | 21 `peter()` calls in one eval -> error on the 21st |

## 6. Points where DESIGN.md needs a decision

See the list returned with this brief: live input vs D4 (input thread; raw mode turns Ctrl-C into a key, so it must interrupt the main thread; Jupyter cannot steer a foreground run); pause/resume needs a signal handler, not KeyboardInterrupt; D3 merged dict loses `global` writes and closure semantics (write
rebound names back to real globals, clear the dict after); D5 lacks `peter.out`/`peter.plot`/search; `max_turns`, `.run=False`, step/steer/cancel/on/usage/jobs, budget-extension prompt, RNG isolation and thread-safe capture are not mentioned.
