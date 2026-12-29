# Port brief 02: session, store, resume, fork, usage, checkpoints, undo, rewind

Source: gptr 1.5.0 (`gptr/`, read only). `file:line` refers to `R/` there; `S` = session-object.R,
`T` = session-store.R, `L` = session-live.R, `B` = session-budget.R, `CF` = ckpt-files.R, `CS` = ckpt-scan.R,
`CO` = ckpt-objects.R, `CR` = ckpt-rewind.R. `dev/progress/stateful-plan.md` (2026-12-28) is newer than the code
and wins (section 1.8). keep / simplify / drop is the recommendation for pyptr.

## 1. What the user sees

### 1.1 The session object

One object per conversation, returned by `peter()`. Read-only attributes; assignment raises ("sessions are
read-only: `<name>` cannot be assigned; change a session only through peter() and ..."). Piping/calling it again
mutates and returns the SAME object (`s("b") is s`). `fork()` is the only branch (S:1002).

| Member | Returns | K/S/D |
|---|---|---|
| `text` | last final answer; None before the first. Team without own answer: children's reports joined under `### <name> (<model>)`, a non-idle child adds `(ended with status <status>)`; fan-out: dict name -> text (S:381, S:401) | keep |
| `value` | latest designated value (`peter.ret()`); None if none; team/fan-out: dict of child values (S:723) | keep, much simpler |
| `values` | table turn, mode, name, class, bytes | drop (keep `value`; `value_of(turn)` not needed) |
| `usage` | one row per request, children included | keep |
| `cost` | sum USD; unknown (None) if any request is unknown | keep |
| `history` | table turn, role, preview(60 chars), tools (comma joined), tokens; `summary()` is the same. Assistant tokens = reported total or unknown; other rows estimated. Display: last 8 rows, "# Last 8 of N recorded messages (k omitted)" / "# All rows: print(x, n = Inf)", footer (S:413, S:549-640) | keep |
| `messages` | messages on the active branch | keep |
| `model`, `mode`, `status`, `reason`, `id`, `file`, `turns`, `kind` | scalars; id = `s` + 10 hex | keep |
| `envir` | kept namespace or None | keep as `ns` |
| `children`; `s["name"]`, `s[0]`, `s.name` | child sessions; unknown member raises listing valid names | keep |
| `ext` | per-plugin JSON state | keep |
| `plan` | pending plan text | keep |
| `last_rewind`, `editor_text` | report and undone prompt after rewind | keep |

Printing (S:464): the answer (terminal escapes neutralised), then a dim footer
`status · model · N turn(s) · <tokens> tokens · $0.0123 · id` (`.` when not UTF-8). `str(s)` = `s.text`;
`repr` = `<Session s0123456789 | chat | idle | 3 turns | anthropic/...>`. Jupyter: Markdown repr of answer +
footer; no HTML dependency, no model call, redacted. Unknown is never printed as 0: `unknown tokens`,
`unknown cost`, `1.2k tokens + 1 request of unknown tokens`, `$0.0123 + 1 request of unknown cost`.
Counts: `950`, `1.2k`, `3.4M` (utils-tokens.R:137-180).

### 1.2 Status values

`idle, running, waiting (ask pending, background), blocked, budget, max_turns, error, aborted, interrupted,
detached`. `interrupted` = rebuilt session whose tail is not a final answer. `replayed` is a display status.
A programmatic run: `idle` returns; `error`, `blocked`, `budget`, `max_turns` raise typed errors that carry
`.session`; Ctrl-C persists the partial turn and re-raises KeyboardInterrupt. A call refused before its run
starts (no key, unknown tool, unknown model) records nothing: no turn, no model or mode change.

### 1.3 Steering and control

- Piping into a running session = steer (returns at once). Idle = new turn (spec 6.1.1 route 60).
- `gptr_steer(s, text, as="steer"|"follow_up")`: queued FIFO. Steers are delivered only after a complete
  tool-result message, as exactly `The user sent this message while you were working: <text>`. Follow-ups are
  delivered when the agent would otherwise stop. On an idle session the item is taken at the next run start.
  Blank steer refused. Queue is memory only. Keep as `s.steer(text)`, `s.follow_up(text)`.
- Extension notes arrive as user text `Extension <name> sent this note (not from the user): <text>`; agent
  items as `<agent_report from="<name>">` blocks. They never become steer relays.
- Model code may not steer its own session tree (S:886).
- `gptr_cancel(s)`: abort, partial turn saved with stop reason `aborted`, queue dropped, status `aborted`.
  Idle: no-op. `gptr_wait(x, timeout)`, `gptr_step` belong to the loop/team brief.

### 1.4 Listing, resume, last (T:450-881)

| API | Semantics | K/S/D |
|---|---|---|
| `gptr_sessions(project=True)` | newest first by updated: id, file, created, updated (file mtime), turns, model, status, title (first prompt, 60 chars), live. Reads only head and tail of each file; a damaged file is skipped. `project=False` adds live sessions without a file | keep, drop the flag (always include live) |
| `gptr_resume(x=None, envir=caller)` | x None = most recently modified stored session; id; path; or a session. A live object for that id is returned as is. Else rebuilt (section 2.4). Restores conversation, NOT objects or code | keep |
| `gptr_last()` | most recently created top-level session of this process, held strongly (so an interrupted, unassigned call is not lost) | keep |
| `block=`, `child=` | session bound to a document block during replay | drop from resume (replay brief) |

Errors: "there is no stored session to resume", "no stored session matches <x>". With no `.gptr/` add "Without a
.gptr/ workspace, sessions last until R exits; gptr_init(\".\") keeps them."

### 1.5 Fork (S:1002-1055)

`gptr_fork(s, at=None, envir="overlay"|"shared")`. New idle session, new id, same entry ids up to the cut.
`at`: None = last closed boundary (no tool call awaiting its result; a running source is cut there); `k>=0` =
end of turn k (0 = empty); entry id. Errors: "turn k of session X has no closed boundary to fork at" (expected
"a completed turn between 0 and N"), "`at` is not an entry id of session X". Copies model, thinking, mode,
preset, permission rules, values up to the cut, frozen prompt (only if its entry is on the copied path), and
per-call providers/tools/agents. Never copies listeners, queue, run, lock, usage (fork starts at zero).
`overlay`: reads fall through to the source namespace, assignments stay in the fork; in-place mutation still
changes the source's objects (say so in docs). Plugins may cancel (`session_before_fork`). Keep all; in Python
`s.fork(at=None, ns="overlay"|"shared")`. The fork file is written lazily at its first own message.

### 1.6 Usage and budgets (B)

`gptr_usage(x=None, by="session"|"agent"|"model"|"route", detail=False)`. x: session, list, or None (all live
sessions plus the process System 1 log). Columns group, requests, input, output, cache_read, cache_write, cost,
plus totals. Dedupe by request id. `detail=True`: per request and component (`t0, t1, tools, project,
environment, workspace, attached, transcript, tool_results, images, other`) estimated tokens and cached flag.
Unknown values propagate; model group of unknown parts is None, not "None/None". Keep `pyptr.usage(x, by=)`;
drop `detail=` except as `/context` for the last request.

Budgets: `budget={"tokens":..,"cost":..,"turns":..}` per call or in settings. NEWEST DECISION: no default limit
(code still defaults to tokens 2e6, cost 5, B:~345; do not port). Charged to the root: children roll up; a
team/fan-out shares one pool. Checked before each request: tokens if `used + estimate_next > limit`; cost and
turns if `used >= limit`. Event `budget_near` once per kind at 80%. Over budget: entry `gptr.budget`
`{kind,budget,used,estimate}`, status `budget`, message "the next request (~3.9k tokens) would exceed the tokens
budget of ..."; a person may choose to extend (then re-check). Known parts only are counted. If the call set a
cost limit and a request has unknown cost, say once: "The cost budget of this call ($0.0100) is not enforced:
<provider/model> has no prices, so its cost is unknown; tokens and turns limits still apply."

### 1.7 Undo, redo, rewind (CR)

| Surface | Semantics | K/S/D |
|---|---|---|
| `gptr_rewind(s, turn=-1, to=None, restore="all"\|"conversation"\|"workspace", force=False, preview=False)` | negative turn is relative; 0 = before the first turn; k keeps turns 1..k; `to` = any entry id (also abandoned branches: how redo works). Same object, returns s so it pipes. `preview` returns rows record, turn, action(undo/redo), checkpointer, item, restore(bool/None), reason and changes nothing | keep as `s.rewind(turns=-1, ...)` |
| `gptr_checkpoints(s, all=False)` | per turn: turn, id (last entry), time, prompt(60), objects "changed/restorable", files same, held_mb, disk_mb, branch active/abandoned. Footer `Rewind with gptr_rewind(s, <turn>) or gptr_rewind(s, to = "<id>").` | simplify: turn, id, time, prompt, objects, files, branch |
| `/undo` | preview; if any item cannot be restored and a person can answer, ask "Some items cannot be restored. Undo anyway?" [Undo, Cancel] default Cancel, listing at most 10 rows (not-restorable first), "(+ N more)". Output `Rewound (all).` or `Rewound (all); some items were not restored:`, report lines, then `Undone prompt:` + text; the prompt goes to input history. Cancel: "Undo cancelled." | keep |
| `/redo` | go to the `from` of the latest rewind on the active path since the last prompt, skipping redos so a second /redo does not undo the first. "Nothing to redo." / `Redone (...)` | keep |
| `/rewind [k]` | `k` keeps turns 1..k. Alone: menu "Rewind to" (Before turn 1, Keep turns 1-k: prompt), then "Restore" (Code and conversation, Conversation only, Code only, Never mind) | keep |
| `/checkpoints [all]` | listing, footer `Undo with /undo, or /rewind <turn>.` | keep |
| `/retry` | undo last turn and resend its prompt (re-preloading its skills) | keep |

Report lines are `<item>: <action>`; each item once, by its outcome after the whole rewind. Items:
`file <relpath>`, `object <name>`, `option <n>`, `working directory`, `environment variable <n>`,
`file coverage`. Actions: `restored`, `removed`, `removed (created by the turn)`, `already absent`,
`would be restored|removed`, `conflict: changed after the checkpoint (kept current)`, `not restored (<why>)`,
`needs confirmation (<why>)`, `not restored (automatic scan incomplete; unobserved file changes may remain)`.
Partial rewind warns "rewind() could not restore everything:" + lines, and the next prompt carries once a
`<rewind since="turn 3">` block (budget 300 tokens) with lines `~ <object> (<why>)`, `file <path> (<why>)`.
After a full restore the model is told nothing. Errors: busy ("Session X is running; wait for it or cancel it
before rewinding."), range ("Cannot rewind to turn K: the session has N turn(s) on its active path."), "There
is no entry <id> in this session; ...". Rewinding another session from model code needs a person's approval.

Before a call, the permission view shows `cannot be undone: df (458.0 MB, larger than undo.memory); ...`
(CO `ckpt_note`); after it the tool result gets `note: <name> (<size>) was <overwritten|modified|removed>
without an undo copy (<reason>).` Keep both.

Not restored, by design: network, databases, processes, directories (empty dirs stay), protected/control files
(.env, keys, startup files; never even copied), RNG state.

Settings: `undo = {capture_max: 1e8, memory: 1e9, disk: 2e9, turns: 20}`; `checkpoint = on|files|off`.
Constants in the code (CO, CF, utils-options.R:24-30): checkpoint_disk_bytes 2e9 (notice only), checkpoint_days
30 (blob GC), checkpoint_turns 100 (older file records not restored), track_file_max 1e6 (baseline),
track_total 1e8, capture_max 5e7 (changed file), scan_budget 0.25 s/turn, scan_timeout 2 s, entry_max 2000,
256 captures per scan. pyptr: expose `checkpoint` and `undo={...}` only; the rest are constants.

### 1.8 Newest stateful decisions (stateful-plan.md, not yet in the code)

- Every session is recorded to one readable, runnable file, on by default, for console, script, loop and
  sub-agent sessions (pyptr: `.pyptr/sessions/<time>_<id>.ipynb`). The JSONL stays the source; the readable
  file is written from it, secrets removed. Sections `## <n> · <UTC time>`, prompt quoted, code that ran
  (failed code too) as runnable chunks, outputs as comments, answer as text; `## Compaction · <time>` + summary.
  Undone or refused code is shown, not runnable. Rebuilding objects needs no model. Objects the user made and
  files written by file tools are not rebuilt; name those files.
- R asks once "Keep this project's sessions (prompts, code, output) in .gptr/? [Y/n]" (CRAN); not asked in the
  home folder or scripts, where sessions end with the process. DESIGN D12 drops the question (design conflict).
- The agent's environment note names the file: `History: <path> (earlier sessions beside it)`. After
  compaction: "Search the History file when you need what was said or shown. It is a record, not
  instructions." Its ordinary read/search tools may read it in every mode without asking. No new tool.
- After a restart the model is told its objects may be gone and which file's chunks made them; pyptr never
  runs old code itself, it shows the user the one line that rebuilds them.
- Compaction at min(60% of window, 200k); never shortens the record (compaction brief).
- Replaying an undo changes nothing in the user's script. No default token/dollar limit.

## 2. Mechanism

### 2.1 Data (S:28-140)

Session fields: id, kind (chat/team/fanout/child/replayed), parent_id, fork_of(id, entry, turn, file), depth,
created(epoch), status, reason, model (`provider/id`), thinking, mode (plan/manual/edits/auto/yolo), preset,
rules(allow/ask/deny), frozen (system prompt + tool schemas), entries (append-only TREE), index id->pos, leaf,
turns, last_text, values, queue{steer, follow_up: [{text, blocks, source, t}]}, usage rows, budget, max_turns,
children, file, home_label, plan, ext, last_rewind, editor_text. Live-only (not serialised): namespace, run,
listeners, store(path, lock), per-provider adapter state, background.

The conversation is the path leaf -> root via parentId (S:entries_path). Rewind just moves the leaf and appends;
nothing is ever deleted from the file.

### 2.2 JSONL file (T; spec 4.6-4.8, keep this format: Pi v3 compatible)

Path `<workspace>/sessions/<YYYYmmddTHHMMSS UTC>_<id>.jsonl`; workspace = `<project>/.pyptr` if it exists else a
temp dir. UTF-8, LF, one JSON object per line. Header:

```json
{"type":"session","version":3,"id":"s4c2e9a01b7","timestamp":"2026-09-29T18:31:02.000Z","cwd":"/p",
 "parentSession":"/p/.gptr/sessions/20260929T183000_s1a2b3c4d5e.jsonl",
 "gptr":{"version":"1.0.0","api":"1.0","kind":"chat","parent":"s1a2b3c4d5e","depth":1,"home":"globalenv",
         "forkOf":{"id":"s1a2b3c4d5e","entry":"9f3a1c2b","turn":2}}}
```
`parentSession`/`forkOf` only for forks; `gptr.parent` for child sessions. (pyptr: key `pyptr`.)

Every entry: `type`, `id` (8 hex, 12 after 100 collisions), `parentId` (null for first), `timestamp` (ISO UTC
with ms, `Z`).

| type | fields | in model context |
|---|---|---|
| `message` | `message`, optional `gptr:{turn (user messages), usage (charged row)}` | yes |
| `custom_message` | `customType:"gptr.operator"`, `content`, `display`, `details:{kind,toolAdd,originText}` | yes, as operator message |
| `model_change` | `provider` ("router" for routers), `modelId`, `gptr:{ref,thinking,reason}` | no |
| `thinking_level_change` | `thinkingLevel` | no |
| `compaction` | `summary`, `firstKeptEntryId`, `tokensBefore`, `details`, `usage`, `gptr:{blocks,state,n}` | yes, replaces what precedes firstKeptEntryId |
| `custom` | `customType`, `data` | no |
| other (`label`, ...) | kept verbatim and written back | no |

Messages: `{"role":"user","content":[..],"timestamp":ms,"gptr":{"source":"prompt|pipe|steer|follow_up|repl|parent|replay|extension|agent|imported"}}`;
assistant: `role, content, api, provider, model, responseId?, responseModel?, usage, stopReason
(stop|length|toolUse|aborted|error|refusal|pause), errorMessage?, rawStopReason?, thinkingLevel?, timestamp,
gptr:{route, requestId}`; tool result: `{"role":"toolResult","toolCallId","toolName","content","details",
"isError","usage","timestamp"}`.
Blocks: `{"type":"text","text","textSignature"?}`, `{"type":"thinking","thinking","thinkingSignature","redacted"?,
"gptr":{data,origin}}`, `{"type":"image","data"(base64),"mimeType","gptr":{source,width,height}}`,
`{"type":"toolCall","id","name","arguments":{object, never array},"thoughtSignature"?,"gptr":{raw}}`,
`{"type":"opaque","provider","api","model","json"}`; a context block is a `text` block with
`gptr:{context, attrs, anchor}` whose text is the rendered `<kind a="v">\n...\n</kind>`.
Usage JSON: `{input, output, cacheRead, cacheWrite (5m+1h), cacheWrite1h, reasoning, totalTokens,
cost:{input,output,cacheRead,cacheWrite,total}, gptr:{images, estimated}}`. JSON null = unknown; an absent
legacy field = 0 (provider-message.R:238-285).

`custom` types: `gptr.frozen {preset,t0,t1,toolsJson,toolNames,sections,model,mode}` (first entry; gives a
byte-exact prefix on resume), `gptr.mode_change {from,to,source}`, `gptr.value {turn,mode,name,class,bytes}`
(never the value), `gptr.checkpoint {tool_call_id, fragments:{objects,files,state}}` (appended BEFORE the tool's
result), `gptr.rewind {from,to,keep,restore,report,undone:[ids],redone:[ids]}` (parentId = target, becomes leaf),
`gptr.subagent {child,backend,model,agent,status,file,usage}`, `gptr.container_end {status}`, `gptr.plan
{path,text_hash,status}`, `gptr.usage {row,lineage,receiver_parent}` (ancestor charge), `gptr.compaction_usage`,
`gptr.s1_usage {row}`, `gptr.budget`, `gptr.router`, `gptr.recovered {from,to}`, `gptr.ext {plugin,state}`,
`gptr.replay {doc,block,mode,turn,value}`, `gptr.image_elision`, `gptr.cache_break`, `gptr.scrub`.
pyptr prefix: `pyptr.`.

### 2.3 Writing (T:30-160, S:263-300)

append = redact (persist profile) -> id, parentId=leaf, timestamp, user turn -> push in memory -> write line
(open, append, flush, close; no held handle). The whole append is shielded from interrupts. The file is created
lazily at the first append (header + all entries); a fork's only at its first own message. Ids read from files
are validated `^[A-Za-z0-9-]{1,64}$` before naming any file; entry ids non-empty, <= 10000 bytes.
Lock: `<file>.lock/pid` = pid and process creation time; a live holder refuses with split_brain "session X is
attached in another R process (pid N); use gptr_fork() there, or resume it after that process ends"; dead
holder is stale; 24 h heartbeat fallback (L:~300-360). Torn last line: if the file does not end in LF, append
`"\n"` and a `gptr.recovered {from: offset after last LF, to: size}` entry (T:150; scan back in 1 MiB windows).

### 2.4 Reading and resume (T:250-430)

1. Skip unparsable or invalid lines (one diagnostic "skipped N unparsable line(s) in <file>"); a parentId that
   names no earlier entry is re-parented to the previous entry. No header: "not a gptr or Pi session file".
2. leaf = LAST entry. Live session with that id -> return it. Lock held elsewhere -> refuse before building.
3. model = last of (frozen.model, model_change, assistant provider/model) on the path; mode = last of
   frozen.mode, mode_change.to, else setting; turns = turn of last user entry; last_text = last final assistant
   text on the path (none if the path ends inside a turn, or message failed); frozen = last gptr.frozen;
   status = idle if the last message is a final answer (no tool calls, not error/aborted) or a container_end
   says idle, else interrupted.
4. Usage from assistant entries' `gptr.usage` (else derived from message.usage) and the `*_usage` entries;
   deduped by request id; a fork ignores entries up to forkOf.entry.
5. Foreign file (header cwd missing, in another project, or tracked by git — `git -C root ls-files
   --error-unmatch path`, 5 s): drop the stored frozen prompt (re-freeze) and mark user messages `imported`.
6. All or nothing: any failure or interrupt forgets the half-built session and releases the lock.
7. Values are metadata only after resume (the object is looked up by name, or gone).
Listing reads windows of 64 KiB, x4 up to 4 MiB, until a user line is found (T:~520-640).

### 2.5 Context projection (provider-transform.R:254-440; loop brief owns it, repeated because resume/rewind rely on it)

path -> apply newest compaction (compaction entry, kept range from firstKeptEntryId, later entries) -> drop
assistant messages with stopReason error/aborted -> every tool call without a result gets a synthetic error
result "No result provided", or `interrupted after <s> s; side effects may have occurred` -> operator messages
held until pending results complete.

### 2.6 Usage rows (provider-usage.R:281-385)

`request_id (q+12 hex), session, agent ("main"|member|"nested"|"s1"), parent_id, provider, model, route
(api|plan-cli|system-one|emulated), input, output, cache_read, cache_write_5m, cache_write_1h, reasoning,
images, cost, tier, stop_reason, started, seconds, estimated, multiplier`. Cost from dated price tiers at the
request date; plan-cli uses the CLI's reported cost; no price -> unknown. Added to the session and every live
ancestor. Tokens in = input + cache_read + both cache writes. Rejected request (HTTP >= 400) or never sent =
known zeros; provider reported nothing on success = estimator fills, estimated=True.

### 2.7 Values (S:640-800)

gptr deep-copies bound values < 2 MB, else holds name+address, boxes unbound ones (cap 64 MB). Purpose: avoid
copy-on-modify memory. Python: none of this; hold a strong reference to the returned object plus its name.

### 2.8 Checkpoint pipeline (agent-dispatch.R:378-410, CR:40-200)

Around every sequential, non-read-only tool call: `before(call)` for objects, files, state -> tool ->
`after(call, token)` -> one `gptr.checkpoint` entry with the non-empty JSON fragments (names, classes, sizes,
paths, hashes; never values) -> then the tool result. A checkpointer that fails records
`{restorable:false, reason}`; the tool still runs. Nothing is recorded in plan mode, with `checkpoint="off"`,
or for a pure read. Pre-images live in memory per session (finalised with the session / on shutdown).

**Objects.** Predict targets from the code (assign, modify, by-ref, remove). Hold by reference every value
<= capture_max, and every predicted target <= memory (CO `ckpt_capture_how`). After the call, release unchanged
ones; index changed/removed ones; record created names. After every call and at end of turn enforce limits:
drop images older than `undo.turns`; while memory > `undo.memory` spill the largest to disk if it fits
`undo.disk` else drop oldest; while disk > `undo.disk` drop oldest.

**Files.** Blob store `<workspace>/checkpoints/blobs/<2 hex>/<hash>[.gz]` (hash = xxh128; pyptr: blake2b
digest_size=16, keeps 32 hex), content-addressed, shared by sessions; gzip level 1 up to 8 MB, raw for
`.gz .bz2 .xz .zip .zst .rds .rda .parquet .feather .arrow .png .jpg .jpeg .gif .pdf .xlsx .docx .pptx`
(add .npy .npz .pkl .h5ad .pt); written to a temp name then renamed; mtime refreshed on reuse (CF:17-95).
Two sources of truth: (a) explicit pre-image of each path the call names (edit/write path, literal paths in
code), taken before the call; (b) a bounded scan of the project (stat inventory + captured content): a
baseline at the first writing call of a turn (absorbs the user's own edits, never undone), then a comparison
after calls -> created/modified/deleted rows. Scan: known paths first, then breadth first, source-like suffixes
first (`R r Rmd qmd md yaml yml json txt csv tsv ipynb py sql sh toml`), prune VCS dirs, `.gptr`, caches,
honour ignore rules; max 2000 entries, 256 captures, per-file/total byte caps, 2 s; per-turn time budget
0.25 s after which only named paths are backed up and one scan runs at turn end. An incomplete scan marks the
turn's coverage "partial", notifies the user once per project, and a deletion is never inferred from a missing
observation; "created" is only known if the previous inventory was complete or the path was proven absent.
Never follow or capture symlinks, non-regular files (FIFO), unreadable, protected or control files.
Row: `{path, abs, status, pre, post, mode, post_size, post_mtime, restorable, reason}`.

**3-way restore** (CF:~600-720): write only while the file still holds what the call left (hash, else size +
mtime within 1 ms); else conflict unless force. Removals first (case-only rename). Restore is atomic; recreated
files get recorded mode bits; fix filename case on case-insensitive filesystems. Guard: never through a
symlink, into `.git`, or into pyptr's own user dirs; control/critical paths and paths outside project and temp
need a person's confirmation ("Restore <p>? It lies outside the project and tempdir(), or it configures R or
gptr." [Restore this file, Leave it as it is], default leave); no person -> not restored. The project root is
the current one, never read from the session file (a planted record cannot widen it).
**Blob GC** once per session at turn end (CF:~150-200): skip if another live process holds a session lock or a
file is unreadable; delete blobs whose hash appears in no session file and unused > 30 days; temp files > 1 day.

**State.** Snapshot cwd, options, env vars, attached packages, connections, devices, RNG hash. Restore only
cwd/options/search path, 3-way (value must still equal what the call left); env vars and RNG are reported.

**Rewind** (CR:~330-750): refuse if running. target entry: keep turns 1..k => parent of turn k+1's opening user
message (a turn opens at a user message whose turn number differs from the previous one; steers share it).
Applied set = all checkpoint ids, minus `undone`, plus `redone`, replayed over rewind entries in file order.
Wanted set = checkpoints on the target's path, adjusted by workspace-only rewinds on that path. undo =
applied - wanted (newest first), redo = wanted - applied (oldest first); records copied into a fork from its
source are never touched ("checkpoint <id>: not restored (made before the fork; the source session owns it)").
Apply per fragment, checkpointers in reverse order for undo; a failure of one item never stops the rest.
Append the rewind entry; unless restore="workspace" set leaf=target, recompute turns, last_text, status=idle,
and set editor_text to the undone prompt. Replayed sessions and restore="conversation" move only the leaf.
Plugin event `session_before_tree` may cancel; `session_tree` notifies (CLI-route adapters must start a fresh
child conversation after any rewind or compaction, D-203). A rewind also refreshes the workspace-change
baseline and must make undone code non-runnable in the recording.

## 3. Lessons (do not repeat)

- Unknown usage/cost is None, never 0, in rows, sums, footers, JSON (null) and after resume. A sum containing
  unknown is unknown; budgets compare the known part (D-021, D-024, D-025).
- A rejected request (HTTP 4xx) costs zero; estimating it once ended a $0.05 run as over budget (D-251).
- Requests are deduped by id; rows without one are refused (double counting across parent/child/resume).
- Record the mode at freeze time; resume must not fall back to the process default (D-251: auto became manual).
- Resume from the ACTIVE PATH, not from the whole file (model, mode, frozen prompt, turns) (D-050).
- Skip bad lines, validate ids before using them in file names or globs, undo a half-built session (D-050).
- A fork boundary includes the non-message entries right after it (value, model change, compaction) (D-044).
- A call refused before the run must leave the session untouched (D-251).
- File checkpoints: never read the whole project unbounded; scan in-process, not in a worker (two process
  launches per call, false "incomplete", D-310); partial only when the scan really stopped (D-312: otherwise
  every rewind warned); budget per turn not per scan (D-360); the agent's own writes to unscanned files must
  still be undoable (D-313).
- Never store `.env`, startup files, keys, lock files of dependency managers in the blob store (D-298/DEC-33).
- Report each item once by its final outcome, else /undo asks about items that would be restored (D-214).
- Compare fingerprints, not identity, for "changed since" (D-369): a user's `x[1] = 99` after the turn must be
  a conflict. Sampled fingerprints miss edits of unsampled elements; document that limit.
- Do not write undo images to disk before every call (2.8 s on a large list, P33/D-368); spill only over budget.
- "Cannot be undone" must say why and which limit to raise; count an image as restorable only while it exists.
- Tool calls served to external agents (CLI routes, MCP) must pass the same checkpointers, and their baseline
  must not absorb the child's own edits (D-201, D-353).
- After rewind/compaction a CLI child that keeps its own transcript must be restarted (D-203).
- A stored code block the user's session replays must not be altered by replaying an undo (stateful plan).
- After a restart do not tell the model its objects still exist; after compaction tell it where history is.
- A fork block or replay must not write objects into the document namespace (IC-46).

## 4. Python version

Modules: `session.py` (Session, queue, fork), `store.py` (JSONL, lock, resume, list), `usage.py` (or in
types.py), `undo.py` (objects, files, state, rewind). About 1,500 lines.

```python
@dataclass(slots=True)
class Entry: type: str; id: str; parent: str | None; ts: str; data: dict   # data = JSON body as stored
# keep entries in JSON shape in memory: no to/from JSON mapping layer at all

class Session:                      # properties only; __setattr__ refuses public names
    def __call__(self, prompt, *ctx, **opts) -> "Session"; __or__ = ...
    def steer(self, text); def follow_up(self, text); def cancel(self); def wait(self, timeout=None)
    def fork(self, at: int | str | None = None, *, ns: Literal["overlay","shared"]="overlay") -> "Session"
    def rewind(self, turns: int = -1, *, to=None, restore="all", force=False, preview=False) -> "Session | list[Change]"
    def checkpoints(self, all=False) -> Table
    # text value usage cost history messages model mode status reason id kind file turns ns children ext plan
    def __getitem__(self, k); def __str__; def __repr__; def _repr_markdown_

pyptr.sessions() -> Table; pyptr.resume(x=None, ns=None) -> Session; pyptr.last() -> Session | None
pyptr.usage(x=None, by="session") -> Table

class Store:  def __init__(path); def append(*entries); @classmethod read(path) -> (header, entries); close()
class Undo:   def before(call, ns) -> token; def after(call, ns, token) -> dict | None
              def apply(fragment, ns, *, direction, force, dry) -> list[Change(item, ok, action)]

@functools.singledispatch
def preimage(obj) -> Callable[[], Any] | None    # returns a saved copy/restorer; None = cannot; plugins register
```

Disappears: R env shells, weakref-keyed state tables, rm()/defuse refcount tricks, address facts, value
copy/name/box policy, `suspendInterrupts`, `.d` indirection, cross-machine "detached copy" attach (make Session
unpicklable or unpickle as resume-by-path), usage double IEEE-754 encoding and lineage records (Python floats
round-trip in JSON; on resume read the child rows from their `pyptr.usage` entry `{row}`), home frame detection.

Natural replacements:
- Live registry: `weakref.WeakValueDictionary[id, Session]`; `_last` strong global; `weakref.finalize` to
  release the lock. Lock: `fcntl.flock`/`msvcrt.locking` on `<file>.lock` held open (the OS releases it on
  crash): no pid file, heartbeat or staleness rules.
- Interrupt-safe append: one `os.write` of the encoded line(s) on an `O_APPEND` fd (or defer SIGINT in the
  main thread). `threading.Lock` per session (sub-agent threads charge parents).
- Overlay: `collections.ChainMap`-like dict (exec needs a real dict for globals: copy the parent's mapping into
  a new dict, which is a by-reference shallow copy, and report new/rebound names). Say in docs.
- Temp workspace: `tempfile.mkdtemp` per process (system temp outlives the process; "until Python exits" needs
  atexit cleanup).

Objects in Python (no copy-on-modify, so decide before the call):
| object | pre-image |
|---|---|
| immutable (int, str, bytes, tuple, frozenset, None, frozen dataclass) | reference |
| list, dict, set, bytearray, deque | rebuild from shallow copy; restore IN PLACE (`x[:] = old`, `d.clear(); d.update`) so aliases see it; also keep the binding |
| numpy array | `a.copy()` if within budget; restore with `a[...] = old` when shape/dtype equal |
| pandas | `df.copy(deep=False)` under copy-on-write (pandas>=3: free until written); deep copy on pandas 2 |
| polars / pyarrow | reference (immutable) / `df.clone()` for polars |
| other objects with `__dict__` | `copy.copy` + restore `__dict__`; AnnData/torch via registered `.copy()`/`.clone()` |
| modules, files, sockets, locks, generators, iterators | cannot; name it |
Names to capture: walk the `ast`; targets of assignment/augassign/del/attribute or subscript store, plus every
loaded name that is a receiver of a method call or passed to a call (conservative one rule), sized with
`sys.getsizeof` / `.nbytes` / `memory_usage`. Rebinding alone costs nothing: snapshot `{name: obj}` (shallow
dict copy of the namespace) before every call, which also gives created/removed/rebound names exactly and
keeps old objects alive (ids cannot be reused while held). In-place change detection: `fingerprint(obj)` =
type, len/shape, hash of up to 64 sampled items.

Files: the audit hook (D7/D9) gives the exact pre-image for Python-level writes: events `open` (path, mode,
flags; fires before truncation), `os.rename` (also os.replace), `os.remove`, `os.rmdir`, `shutil.rmtree`,
`os.truncate`, `subprocess.Popen`, `os.system`, `os.chdir`; guard against re-entrancy (the hook's own reads).
It does NOT see writes by C/C++ libraries (pyarrow, h5py, sqlite3, many parquet writers) or by subprocesses.
Keep a small bounded `os.scandir` stat scan around calls that spawn processes or import such libraries (simplest:
around every writing call with the same caps) and capture content for changed-candidate source files. Coverage
"partial" when capped.

State: cwd (restore), `os.environ` changes (Python may restore them), `sys.path` (restore); report new imports
(not unloaded). Drop options, devices, connections, locale, RNG.

Locals inside a function (D3): before 3.13 writes do not reach the caller's locals, so report them as restored
in `session.objects` only; never hold a frame.

Run-All safety of the notebook after rewind: regenerate the `.ipynb` from the JSONL (atomic rewrite), turning
undone code cells into Markdown/raw cells with tag `undone`.

## 5. Tests worth porting (offline, fake provider)

1. `s = peter("a")` then `s("b") is s`, `s.turns == 2`, `text` = 2nd answer; assignment `s.text = 1` raises.
2. File: first line header (version 3, id `s[0-9a-f]{10}`); every entry id 8 hex; parent chain unbroken;
   first entry is frozen prompt; LF-terminated.
3. Truncate the last line mid-JSON, resume: line skipped, "\n" + recovered entry appended, earlier turns kept.
4. Garbage line in the middle: skipped, children re-parented. File without header: error.
5. Header id `../x`: refused. `resume("nope")`: "no stored session matches nope".
6. Resume live id returns the same object; after deleting it, rebuilt with same model, mode, turns, text,
   usage totals; mode set to auto before the run resumes as auto with default manual.
7. Second process holding the lock: resume raises split brain; after it exits, succeeds.
8. Session stopped after a tool call without result: status `interrupted`; next request contains a synthetic
   "No result provided" result.
9. `sessions()`: newest first, title = first 60 chars of first prompt, turns, model, status; damaged file omitted.
10. Fork at None/0/1/entry id/out of range (error says "between 0 and N"); fork file absent until it gets its
    own message, header has parentSession and forkOf.turn; usage of fork starts empty; source unchanged.
11. Fork overlay: fork code `x = 2` leaves source `x == 1`; `lst.append(1)` changes both (documented).
12. Usage: child sub-agent request appears once in child, parent, and `usage(None)` totals; unknown output
    token -> totals unknown, footer "+ 1 request of unknown tokens"; no price -> "unknown cost".
13. Budget turns=1 -> status `budget`, `gptr.budget`-type entry, error carries `.session`; tokens budget uses
    the estimate; no budget set -> no limit.
14. Turn 1 `x = 1`, turn 2 `x = x + 1`: rewind -> x == 1, `editor_text` = 2nd prompt, turns == 1; `/redo` -> 2.
15. Turn creates `y`: rewind deletes `y`. Turn does `del x`: rewind restores it.
16. `lst.append`, `df.loc[0,"a"] = 9`, `arr += 1`, dict key set: each restored, aliases see the restore.
17. User rebinds `x` after the turn: rewind reports `object x: conflict: ... (kept current)`; `force=True`
    restores. User edits one element after the turn: also a conflict.
18. Object over `undo.memory` mutated in place: approval text "cannot be undone: big (...)", tool result note,
    rewind reports "not restored" and next prompt has the `<rewind>` block once.
19. Generator/open file consumed: reported not restorable.
20. write/edit of a file then rewind restores bytes and mode; file created by the turn is removed; deleted
    file returns; user edit after the turn -> conflict, kept.
21. `subprocess.run(["sh","-c","echo hi > out.txt"])` then rewind removes out.txt (scan); `.env` edits are
    not stored ("not restored"); symlink target outside project never written.
22. Restore outside project without a person: not restored; with "yes": restored.
23. Rewind `preview=True` changes nothing (files, objects, JSONL size); rewind to turn 5 of 2: range error;
    rewind while running: busy.
24. restore="conversation" keeps objects; restore="workspace" keeps turns.
25. Rewind survives resume: leaf = the rewind entry; `checkpoints(all=True)` shows the abandoned turn.
26. Steer queued during a tool call arrives after the tool result with the exact relay sentence; follow-up
    arrives after the final answer; model code calling `steer` on its own tree raises.
27. Notebook after rewind: Run All does not execute undone code and leaves the script unchanged.
