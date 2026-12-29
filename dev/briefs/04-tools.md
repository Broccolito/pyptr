# Port brief 04: tools, peter members, shell, jobs, bridges, output caps

Sources: gptr `R/tool-*.R`, `R/bridge-*.R`, `R/proc-*.R`, `R/utils-text.R`, `R/eval-format.R`, contract 7.10 and 9.
`file:N` below means `gptr/R/file`. Code wins over the contract (the live read/r schema texts differ from contract 9.2; the ones here are from the code).

## 1. What the user sees

### 1.1 Model-facing (direct) tools

| Tool | When declared | Verdict |
|---|---|---|
| `python` (gptr `r`) | always | keep |
| `read`, `edit`, `write` | standard preset (`readonly`: `read` + `python` only) | keep |
| `ask` | a person can answer, or manual mode without one (tool-ask.R:105) | keep |
| `grep`, `find`, `ls` | `extended` preset only; otherwise methods of `peter` | keep, same spec serves both |

Array order: `read`, `python`, `edit`, `write`, `ask`, `grep`, `find`, `ls`, plugin tools by name, MCP tools by name. All run sequentially. A name the session did not offer gets `Tool <name> not found` before hooks and permission (D-248).

### 1.2 `peter.*` members (callable from model code and by the user)

| Member (Python) | gptr signature and default | Returns (printed form) | Gate level | Verdict |
|---|---|---|---|---|
| `read(path, offset=None, limit=None)` | tool-namespace.R `member_read` | `Lines` (list of str) | 0 project, 1 outside, 2 protected | keep |
| `write(path, content)` | | path, shows nothing | 2 project, 3 outside | keep |
| `edit(path, edits, replace_all=False)` | edits: list of dicts, or one patch string | `Patch` | as write | keep |
| `grep(pattern, path=".", glob=None, ignore_case=False, fixed=False, context=0, limit=100, output="content"\|"files"\|"count", sort="path"\|"count"\|"mtime")` | also accepts `ignoreCase`, `literal` | `Matches`; `files`: `Files`; `count`: rows (file, n). `sort` applies to files/count | 0 (1 outside) | keep |
| `find(pattern, path=".", sort="path"\|"mtime"\|"size"\|"relevance", type="file"\|"dir"\|"any", limit=1000)` | | `Files` | 0/1 | keep |
| `ls(path=".", sort="name"\|"mtime"\|"size", long=False)` | `limit` accepted | `Files` | 0/1 | keep |
| `out(id, stream="stdout"\|"stderr", lines=None)` | 1-based line numbers | stored full text | 0 | keep (the truncation notice names it) |
| `help(name, budget=800, source=False)` | name: member, `ns/name`, `server/tool`, topic | text | 0 | simplify: render signature + docstring; `inspect.getsource` for source; drop `package=` and R help |
| `search(words, limit=8)` | BM25 over API, members, plugins, MCP tools, skills | rows name, kind, signature, score | 0 | keep |
| `describe(x, budget=150)` | budget >= 20 | text | 0 | keep (describer brief owns the content) |
| `plot(which=None, width=1000, height=700)` | attaches current figure, stored plot number, or omitted image id to the running result | None | 0 | keep (matplotlib) |
| `sh(cmd, input=None, wd=".", timeout=120, env=None, merge=False, check=False, max_tokens=None)` | | `Cmd` | command classifier | keep |
| `script(path, args=(), interpreter=None, **sh_opts)` | | `Cmd` | 3 | drop: `sh([sys.executable, path])` or `sh([path])` covers it; record in PARITY.md |
| `bg(cmd, name=None, stdin=False, merge=True)` | | `Job` | max(3, classifier) | keep |
| `jobs(kill=False)` | | table id, name, pid, status, seconds, cmd | 0 (kill 3) | keep |
| `sql(query, name=None, con=None, n=10)` | | rows/DataFrame; prints size + n rows | select 0, drop 3 | keep |
| `py(code, name, max_rows)` | Python from R | | | drop: the host is Python. Replaced by `r` |
| `knit(engine, code)` | knitr engines | | | drop: `sh`, `sql`, `r` cover it; PARITY.md |
| `r(code, name=None)` | new in DESIGN D5 (counterpart of `py`) | `RResult` | 3 | keep |
| `app`, `mcp`, `ret`, `compact`, `peter("...")` | other briefs | | | keep |

Shell members are never model-facing tools: a top-level call named `sh`, `bg`, ... is refused (`peter$sh() is an R function, not a tool: call it inside r code (there is no shell tool).`). In Python: simply never declare them; the unknown-tool error covers it.

Non-R extras: `pyptr.jobs(kill=False)` (gptr `gptr_jobs`) lists every job of the process: `id, kind (session|bg|artifact|mcp_serve|worker|cli), name, pid, status, started`; a stopped one reads `stopped` (artifact, bg, mcp_serve) or `aborted`, never `error` (proc-supervise.R, job_status). keep.

User calls run directly. Model-code calls go through the nested-call gate with their actual arguments (deny/ask rules apply to the real command, D-251/nested-1). With D7's audit hook this is automatic for files and processes.

### 1.3 Settings (utils-options.R:10-40)

| gptr option | Default | pyptr |
|---|---|---|
| `r_output_tokens` | 4000 | `output_tokens` (python result) |
| `r_max_images` | 3 | keep |
| `helper_output_tokens` | 1500 | keep |
| `read_max_tokens` | 12000 | keep |
| `r_timeout` | 3600 (only when nobody can answer) | keep |
| `out_keep` | 20 | constant |
| `spill_days` | 7 | constant |
| `plot width/height/res` | 768/512/120 | constants |
| `stdin_timeout` 60, `supervise`, `max_nested_calls` 20 | | keep `max_nested_calls`; drop the rest |

## 2. Mechanism

### 2.1 Schemas and texts, verbatim

Keep these byte for byte (Pi's strings, MIT, plus gptr's two changes):

```json
{"name":"read","description":"Read the contents of a file. Supports text files and images (jpg, png, gif, webp, bmp). Images are sent as attachments. For text files, output is truncated to 2000 lines or 50KB (whichever is hit first). Use offset/limit for large files. When you need the full file, continue with offset until complete.","input_schema":{"type":"object","required":["path"],"properties":{"path":{"type":"string","description":"File path, or literal skill:<name>/<path> (no directory prefix)."},"offset":{"type":"number","description":"First line (1-indexed)"},"limit":{"type":"number","description":"Maximum lines"}}}}
{"name":"edit","description":"Edit a single file using exact text replacement. Every edits[].oldText must match a unique, non-overlapping region of the original file. If two changes affect the same block or nearby lines, merge them into one edit instead of emitting overlapping edits. Do not include large unchanged regions just to connect distant changes.","input_schema":{"type":"object","required":["path","edits"],"properties":{"path":{"type":"string","description":"Path to the file to edit (relative or absolute)"},"edits":{"type":"array","items":{"type":"object","required":["oldText","newText"],"properties":{"oldText":{"type":"string","description":"Exact text for one targeted replacement. It must be unique in the original file and must not overlap with any other edits[].oldText in the same call."},"newText":{"type":"string","description":"Replacement text for this targeted edit."}}},"description":"One or more targeted replacements. Each edit is matched against the original file, not incrementally. Do not include overlapping or nested edits. If two changes touch the same block or nearby lines, merge them into one edit instead."}}}}
{"name":"write","description":"Write content to a file. Creates the file if it doesn't exist, overwrites if it does. Automatically creates parent directories.","input_schema":{"type":"object","required":["path","content"],"properties":{"path":{"type":"string","description":"Path to the file to write (relative or absolute)"},"content":{"type":"string","description":"Content to write to the file"}}}}
{"name":"ask","description":"Ask the user one to four questions and wait for the answers, when a decision changes the result and cannot be inferred. The user may always type their own answer. Not for permission to run code: the harness asks for that itself. Answers are visible to the model; use gptr_login(..., scope = \"session\") for credentials.","input_schema":{"type":"object","required":["questions"],"properties":{"questions":{"type":"array","maxItems":4,"items":{"type":"object","required":["id","question"],"properties":{"id":{"type":"string"},"question":{"type":"string"},"type":{"enum":["single","multi","text"]},"options":{"type":"array","maxItems":9,"items":{"type":"string"}},"default":{"type":"string"}}}}}}}
{"name":"grep","description":"Search file contents for a pattern. Returns matching lines with file paths and line numbers. Respects .gitignore. Output is truncated to 100 matches or 50KB (whichever is hit first). Long lines are truncated to 500 chars.","input_schema":{"type":"object","required":["pattern"],"properties":{"pattern":{"type":"string","description":"Search pattern (regex or literal string)"},"path":{"type":"string","description":"Directory or file to search (default: current directory)"},"glob":{"type":"string","description":"Filter files by glob pattern, e.g. '*.ts' or '**/*.spec.ts'"},"ignoreCase":{"type":"boolean","description":"Case-insensitive search (default: false)"},"literal":{"type":"boolean","description":"Treat pattern as literal string instead of regex (default: false)"},"context":{"type":"number","description":"Number of lines to show before and after each match (default: 0)"},"limit":{"type":"number","description":"Maximum number of matches to return (default: 100)"}}}}
{"name":"find","description":"Search for files by glob pattern. Returns matching file paths relative to the search directory. Respects .gitignore. Output is truncated to 1000 results or 50KB (whichever is hit first).","input_schema":{"type":"object","required":["pattern"],"properties":{"pattern":{"type":"string","description":"Glob pattern to match files, e.g. '*.ts', '**/*.json', or 'src/**/*.spec.ts'"},"path":{"type":"string","description":"Directory to search in (default: current directory)"},"limit":{"type":"number","description":"Maximum number of results (default: 1000)"}}}}
{"name":"ls","description":"List directory contents. Returns entries sorted alphabetically, with '/' suffix for directories. Includes dotfiles. Output is truncated to 500 entries or 50KB (whichever is hit first).","input_schema":{"type":"object","properties":{"path":{"type":"string","description":"Directory to list (default: current directory)"},"limit":{"type":"number","description":"Maximum number of entries to return (default: 500)"}}}}
```

`ask` description: replace `gptr_login(..., scope = "session")` with the pyptr setup call.

Execution tool, gptr's text (tool-r.R:8-33), then the pyptr adaptation:

```json
{"name":"r","description":"Run R code in the user's live R session. Objects persist between calls and belong to the user. Returns printed output, messages, warnings, errors with a traceback, and plots as images. Execution stops at the first error. Output beyond about 4000 tokens keeps the first 40% and last 60% and names a peter$out(id) handle for the rest. To set up MCP servers, skills or settings in gptr itself, or find its APIs, use peter$search(\"words\") and peter$help(\"gptr\") inside r; peter$help(\"gptr::name\") gives docs, source = TRUE its definition.","input_schema":{"type":"object","required":["code"],"properties":{"code":{"type":"string","description":"R code to evaluate. May contain several expressions."},"record":{"type":"boolean","description":"Record this code in the user's document (default true). Use false for throwaway inspection."},"note":{"type":"string","description":"One-line decision or rationale, recorded as a '## Decision:' comment."},"timeout":{"type":"number","description":"Seconds; best effort. Default 3600."}}}}
```

Schema variants (frozen at session start): `record`, `note` only when a recording document is bound; `timeout` only when no human can answer. In pyptr recording is on by default (D12), so `record`/`note` are normally present.

pyptr `python` description (proposed): "Run Python code in the user's live Python process. Objects persist between calls and belong to the user. Returns printed output, the last expression's value, warnings, errors with a traceback, and figures as images. Execution stops at the first error. Output beyond about 4000 tokens keeps the first 40% and last 60% and names a peter.out(id) handle for the rest. To set up MCP servers, skills or settings in pyptr itself, or find its APIs, use peter.search(\"words\") and peter.help(\"pyptr\") inside python."

Snippet (the `<tools>` line): "Run Python in the user's live process (objects persist; figures come back as images)". Read/edit/write snippets: "Read file contents", "Make precise file edits with exact text replacement, including multiple disjoint edits in one call", "Create or overwrite files", grep "Search file contents for patterns (respects .gitignore)", find "Find files by glob pattern (respects .gitignore)", ls "List directory contents".

Guidelines (`<rules>` bullets), adapted; drop the two R-only ones ("Use = ... |>", recycling/sweep):
- Use python to inspect and compute on objects in the live session; never reload or recompute data that is already in memory
- In python, assign results to names and print compact summaries (shape, head(), peter.describe(x)) rather than whole objects
- Keep object names/arguments; replace inputs on request
- Use read to examine files instead of open().read() in python.
- Use edit for precise changes (edits[].oldText must match exactly)
- When changing multiple separate locations in one file, use one edit call with multiple entries in edits[] instead of multiple edit calls
- Each edits[].oldText is matched against the original file, not after earlier edits are applied. Do not emit overlapping or nested edits. Merge nearby changes into one edit.
- Keep edits[].oldText as small as possible while still being unique in the file. Do not pad with large unchanged regions.
- Use write only for new files or complete rewrites.

Session prompt fragments (order 10, 20, 30, 40), gptr verbatim with `$` -> `.`:
- "- Helpers are R functions on the peter object and return R values: peter$grep(pattern, path), peter$find(pattern, path, sort), peter$ls(path), peter$describe(x). peter$search(\"words\") and peter$help(name) find more."
- "- Long output is cut to its head and tail; the notice names peter$out(id) for the rest." plus, when a document is bound: " Use peter$out(), peter$help(), peter$search() and peter$plot() only with record = false."
- "- There is no shell tool. Run programs from R: peter$sh(c(\"git\", \"status\")) (argv, no shell) or peter$sh(\"cmd | filter\"); peter$script(path); peter$bg(cmd) for long jobs. Assign results and print only what you need."
- "- Other languages: peter$py(code); peter$sql(query, name = df); peter$knit(engine, code)."
- Plugin section header: "Plugin functions are R functions called inside r. They return R values; assign and summarise them before printing. peter$search(\"words\") finds more and peter$help(\"<ns>/<name>\") shows a full schema." Then one line per member `peter.<ns>.<name>(<arg>: <type>, <arg>?: <type>)  # <first sentence>`, <= 1500 tokens, trimming descriptions from the end.

Add for pyptr (lesson 3.9): "- os.system() and subprocess output is not captured; run programs with peter.sh()."

### 2.2 `read` (tool-read.R)

Path resolution for all file tools (tool-walk.R `resolve_tool_path`): Unicode spaces (U+00A0, U+2000-200A, U+202F, U+205F, U+3000) -> space; strip one leading `@`; decode `file://` URLs; Windows only: `/c/...`, `/mnt/c/...`, `/cygdrive/c/...` -> `C:/...`; expand `~` only as `~`, `~/`, `~\`; join to cwd; normalise lexically.
If the path does not exist, try macOS screenshot variants: U+202F before AM/PM, NFD form, `'` -> U+2019, NFD+U+2019.
`skill:<name>/<path>`: inside that skill's directory only (absolute or `..` refused); a skill with inline text has only `SKILL.md`.

Order: errors, empty, image, binary, text.
- Errors: `ENOENT: no such file or directory, access '<p>'`, `EISDIR: illegal operation on a directory, read '<p>'`, `EACCES: permission denied, access '<p>'`.
- Empty: `[File is empty: <path>]`.
- Image by magic bytes (first 4100), never extension: JPEG `FF D8 FF` (reject 4th byte F7); PNG signature + IHDR, reject animated (`acTL` before `IDAT`); `GIF87a`/`GIF89a`; `RIFF....WEBP`; `BM` only with a plausible DIB header (size 0 or >=26, pixel offset >= 14+dib and < size, dib 12 or 40..124, planes 1, bpp in 1,4,8,16,24,32). Text `Read image file [<mime>]` plus the image block. Inline unchanged if png/jpeg/gif/webp, both sides <= 2000 px and base64 < 4.5 MiB; else resize/convert (PNG, then JPEG q85, 70, 55, 40; keep smallest). Notes: `[Image omitted: <mime> is <size>, WxH px; install ... ]`, `[Image omitted: could not be converted to a supported inline image format.]`, `[Image omitted: could not be resized below the inline image size limit.]`, `[Image converted from <a> to <b>.]`, `[Image: original %dx%d, displayed at %dx%d. Multiply coordinates by %.2f to map to original image.]`.
- Binary: a NUL anywhere (UTF-16/32 with BOM exempt). `[Binary file: <path> (<size>). Not shown as text. Load it with the python tool, e.g. <hint>.]` Never deserialise for a preview. Hints (Python): pkl `pickle.load() (only for trusted files)`, parquet `pandas.read_parquet()`, feather `pandas.read_feather()`, xlsx/xls `pandas.read_excel()`, sav `pandas.read_spss()`, dta `pandas.read_stata()`, npy/npz `numpy.load()`, h5 `h5py.File()`, rds `peter.r("readRDS(...)")`, pdf `pypdf`, zip `zipfile.ZipFile().namelist()`, gz `gzip.open()`, else `open(path, "rb")`.
- Decoding: BOM (UTF-8, UTF-32LE/BE, UTF-16LE/BE, in that test order), else valid UTF-8, else CP1252 then latin-1 when invalid bytes outnumber half the high bytes (`n_bad*2 > n_high-n_bad`), else UTF-8 with U+FFFD. Notices `[Decoded from <enc>]`, `[File is not valid UTF-8; invalid bytes shown as U+FFFD]`. CR of CRLF is not shown.
- Lines: a final newline ends the last line (D-248). No line numbers in output.
- Caps, in order: `limit` (default 2001), 2000 lines / 51200 bytes keeping only whole lines, then the 12000-token cap (direct tool only; the member value has no token cap).
- Notices appended after a blank line:
  - `[Showing lines S-E of T[ (50.0KB limit)| (12000 token limit)]. Use offset=E+1 to continue.]`
  - `[N more lines in file. Use offset=E+1 to continue.]` (user limit)
  - first line too long: `[Line S is <size>, exceeds the <50.0KB|12000 token> limit; showing its first <size>. Use the r tool (for example substr()) to see the rest.]` (say "the python tool (for example slicing)")
  - `Offset N is beyond end of file (T lines total)` (error; never scientific notation)
- Sizes print as `512B`, `50.0KB`, `3.0MB`.
- Large files: gptr keeps a raw newline index above 16 MiB (sparse, every 10000 lines, cached above 20 MiB), decides encoding on the first 64 KB, refuses UTF-16/32 there, keeps at most 102400 bytes of a window. Python: just stream `for line in f` in binary with `itertools.islice` and count lines; no index cache.
- Member print: within the member budget, then `[... N more lines not printed; index the value or use offset/limit]`, blank line, notices.

### 2.3 `edit` (tool-edit.R)

Arguments accepted (`edit_normalize_args`): list of edits; a JSON string; one edit dict; `oldText`/`old_text`, `newText`/`new_text`; per-edit `replaceAll`/`replace_all`; direct tool also top-level `oldText`/`newText`. A string that names a file is never read as JSON.

Algorithm (`apply_edits`):
1. Decode (no BOM); LF view of file (CRLF read as LF, lone CR stays a byte); normalise CRLF/CR in edit texts.
2. Exact non-overlapping occurrences, left to right, against the ORIGINAL.
3. If any edit has none, match all in fuzzy space: per line NFKC, strip trailing whitespace (incl. U+FEFF), quotes U+2018-201B -> `'`, U+201C-201F -> `"`, dashes U+2010-2015 and U+2212 -> `-`, U+00A0, U+2002-200A, U+202F, U+205F, U+3000 -> space.
4. Uniqueness counted in fuzzy space even for exact matches.
5. Only the matched spans are replaced, mapped back to original offsets; all other bytes kept (D-248). newText takes the file's line ending (CRLF if the first ending is CRLF).
6. All or nothing; then atomic write keeping mode, encoding, BOM. Text unrepresentable in the encoding fails before any write.

Errors (edits count from 1; `n==1` form / multi form):
- `oldText must not be empty in P.` / `edits[i].oldText must not be empty in P.`
- `Could not find the exact text in P. The old text must match exactly including all whitespace and newlines.` / `Could not find edits[i] in P. The oldText must match exactly including all whitespace and newlines.`
- `Found K occurrences of the text in P. The text must be unique. Please provide more context to make it unique.` / `Found K occurrences of edits[i] in P. Each oldText must be unique. Please provide more context to make it unique.`
- `edits[i] and edits[j] overlap in P. Merge them into one edit or target disjoint regions.`
- `No changes made to P. The replacement produced identical content. This might indicate an issue with special characters or the text not existing as expected.` / `No changes made to P. The replacements produced identical content.`
- `Edit tool input is invalid. edits must contain at least one replacement.`
- `Edit tool input is invalid. edits[i] has no oldText or newText (it has: a, b). Use list(list(oldText = "...", newText = "...")).` (show Python form)
- `Edit tool input is invalid. edits[i].<field> must be a string.`
- `Could not edit file: P. Error code: ENOENT|EISDIR|EACCES.`, `Could not edit file: P. It is a binary file.`

Result text: `Successfully replaced N block(s) in P.`. Only when something deviated, add `[reason; reason]` and a unified diff (context 3, <= 400 tokens, `[diff truncated: N more lines]`). Reasons: `matched after whitespace, quote or dash normalisation`, `the touched lines were rewritten in normalised form`, `line endings written as CRLF`, `file re-encoded as <enc>`, `invalid UTF-8 bytes kept`.
`Patch` value: path, message, diff, n_edits, fuzzy, reasons; prints message (+ reasons and diff only when fuzzy).

Codex patch envelope (accepted as `edits`, or as the sole newText/oldText with the other empty):
```
*** Begin Patch
*** Add File: path          (every content line starts "+")
*** Delete File: path
*** Update File: path
*** Move to: newpath        (optional)
@@ anything
 context / -removed / +added  (empty line = empty context)
*** End of File             (ignored)
*** End Patch
```
Each hunk becomes one edit (context+removed -> context+added). A hunk with no old lines is invalid; a removal-only hunk also removes one line ending (after, or before at EOF without newline). Errors start `Invalid patch: ...`. Refuse two operations on one file (compare resolved, case-folded on case-insensitive filesystems), Add of an existing file, Delete/Move of/to a directory. Compute everything first, then write. A move removes the old name (the link, not its target) unless it is the same file under another spelling (then rename). Result: `Applied patch: N file(s) changed.` then `A p` / `M p[ -> new]` / `D p`.

### 2.4 `write` (tool-write.R)

Resolve symlink to its target (dangling/loop: `Cannot write through the symbolic link 'P': it names no file (a dangling link or a loop).`); directory: `EISDIR: illegal operation on a directory, open 'P'`; read-only target: `EACCES: permission denied, open 'P'` (check before rename). Existing text file (sample first 1 MiB, cut back to a whole character): keep encoding, BOM, dominant line ending; a file with no line ending, a binary or unreadable file: content as given. Create parents; atomic replace; new file mode `0666 & ~umask`, existing mode kept. Direct result: `Successfully wrote to <path as given>`.

### 2.5 `ask` (tool-ask.R)

Validation errors returned as `Invalid ask call: <msg>`: `` `questions` must be a non-empty array ``, `at most 4 questions per call`, ``every question needs a unique non-empty `id` ``, `question 'id' has an unknown type`, `question 'id' needs at least 2 options`, `question 'id' has more than 9 options`. Type defaults to `single` with options, else `text`.
Console: title, numbered options, hint `Choose a number[, or type your own answer][; Enter = <default>]` (`numbers separated by commas` for multi); 5 attempts. Text questions add `/skip skips this question; /cancel dismisses the questions.` Jupyter: `input()`.
Result: `The user answered:` then `- id: a, b` / `(typed) x` / `(skipped)` / `(no answer)`.
Dismissed: `The user dismissed the questions without answering. Do not guess silently: either stop and summarise what you need, or proceed with clearly stated assumptions.`
No one to answer (only reachable with permissions off): `No one can answer questions in this run, so the question was not asked and the run stops. Questions: q1 | q2`, ends the run. In normal non-interactive manual mode the gate stops the run `blocked` before execute. A sub-agent's first question is prefixed `sub-agent <name> asks: `.

### 2.6 Walker, glob, ignore, grep, find, ls

Walker (tool-walk.R): breadth-first, never follows links, max 500000 entries. Always pruned (beats `!` negations): `.git/ node_modules/ .Rproj.user/ renv/library/ renv/staging/ renv/sandbox/ packrat/lib*/ packrat/src/ .venv/ __pycache__/ .ipynb_checkpoints/ .quarto/` (add `.pyptr/cache/`, `.mypy_cache/`, `.ruff_cache/`, `venv/`). Ignore files: `.git/info/exclude`, then `.gitignore`, `.ignore`, `.gptrignore` (-> `.pyptrignore`), later wins, ancestors up to the git root, then deeper directories. git semantics: negation, leading/inner `/` anchors, trailing `/` = dirs only, `**`, last match wins; case-insensitive on case-insensitive filesystems (detect without writing).
Glob (`glob_to_regex`): `*` and `?` do not cross `/`; whole-segment `**` does; `{a,b}` when balanced; `[...]` git rules with POSIX classes. Pattern without `/`: basename at any depth; with `/`: prefixed `**/`; leading `/`: anchored at root. Invalid: `` `glob` is not a valid glob: G. ``

grep: walks with hidden files included; `glob` is a comma list (not split inside braces), `!x` excludes; files > 20 MB skipped; binary (NUL) skipped; UTF-16/CP1252 decoded; per-line match; stop at limit. Order: path case-insensitive (mtime newest first for `sort="mtime"`). Bad regex: `regex parse error: <why> (pattern: P)`; missing: `Path not found: <abs>`.
Line cap 500 chars, window placed around the first match (start = match - 100), `...` prefix and `... [truncated]` suffix.
Format: `file:N: text`; context `file-N- text`; `--` between non-adjacent blocks when context > 0; 50 KB cap; then `\n\n[a. b]` with any of: `100 matches limit reached. Use limit=200 for more, or refine pattern`; `50.0KB limit reached`; `Some lines truncated to 500 chars. Use read tool to see full lines`; `N file(s) larger than 20MB skipped`; `The pattern was too expensive on some lines; results may be incomplete`. Empty: `No matches found`.
find: glob is smart-case (ignore case when pattern has no uppercase); `**`, `*`, `**/*` match all. `relevance` takes a name query: class 1 exact basename or stem, 2 prefix, 3 substring, 4 subsequence (glob chars stripped), then path. Direct tool uses type any, output relative paths with `/` after directories; notices `1000 results limit reached. Use limit=2000 for more, or refine pattern`; empty `No files found matching pattern`.
ls: dotfiles included, no ignore rules, unstatable entries dropped, sorted case-insensitively (size desc, mtime newest), `/` after directories; errors `Path not found:`, `Not a directory:`; empty `(empty directory)`; `500 entries limit reached. Use limit=1000 for more`. `long=True` prints `%8s  %Y-%m-%d %H:%M  path`.
Member prints: same lines within budget, then `[N more lines not printed; subset the value. ...]`; empty `(no files)`.

### 2.7 Output caps, store and spill (utils-text.R, utils-tokens.R, eval-format.R)

Token estimate = ascii_chars/cpt + 0.848*CJK + 0.35*other, cpt: prose 4.36, code 3.24, output 2.13, str 2.01, csv 1.57, json 2.90, error 2.98, describe 2.39.
Python result: all event lines -> `truncate_output(budget=max(200, 4000 - image_tokens))`; empty -> `[no output]`. Budget halves (min 200) when context is above half the compaction threshold.
Truncation: if over budget, lines > 400 chars are split into 400-char pieces; all lines go to the out store and a spill file; keep head 40% / tail 60% by binary search on line count; notice `[... N lines omitted; all: peter$out("<id>")]`.
Views that do not store (`view_lines`): long line -> first 400 + ` ...[+N chars]`, line count unchanged (D-348).
Member print budget: 1500, and inside the python tool at most `floor(0.6 * (4000 - tokens already printed by members in this call))`.
Out store: per session (plus one process store), last 20 entries, id `o` + 6 hex, streams stdout/stderr. `out()` looks session, process, then `.gptr/cache/tmp/gptr-output-<id>.txt` (stdout only; redacted; pruned after 7 days). Errors: `There is no stored output with id '<id>'.`; ids must match `^[A-Za-z0-9_-]+$`.
Terminal cleanup: strip CSI `\x1b\[[0-?]*[ -/]*[@-~]` and OSC, keep the last `\r` frame of each line (split, not regex: `[^\n\r]*\r` is quadratic).
Python result tail lines (eval-format.R): `[plot N attached]`, `[plot N not attached: peter.plot(N)]` / `[plots a-b not attached: peter.plot(k)]`, `[N plots not rendered]`, object change lines `+ name class shape` / `~ name` / `- name` (max 12, `(+ N more object changes)`), `[working directory changed: a -> b]`, `[environment variables changed: ...]`, `[interrupted by the user after %.1f s; side effects may have occurred]`, `[status: <s>; K of N top-level expressions completed; T.TTs]` (`blocked`/`parse_error`: `nothing was evaluated`). Images beyond 3 from `plot`/`read`: `[N image(s) from peter.plot() or peter.read() not attached: at most 3 per python call]`.
`record=false` is overridden to true when the code changed the user's objects (IC-48); plan mode forces false.

### 2.8 `sh`, `bg`, jobs (bridge-sh.R, proc-spawn.R)

Command resolution (`bridge_resolve`): list with len > 1 -> argv, no shell. A single string runs directly when it is "simple" (words split on space/tab, quotes group; none of `][|&;<>()$``*?{}!\` or newline outside quotes, no `$`, backquote or backslash in double quotes, no leading `~`/`#`, no `NAME=` prefix, quotes closed) and the program exists and is not `.cmd/.bat`; else shell: `/bin/sh -c`; Windows Git Bash (`%ProgramFiles%\Git\bin\bash.exe` etc., never `System32\bash.exe`), else `pwsh`/`powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand <b64 utf-16le>`, else `cmd /d /v:on /s /c` with `chcp 65001`. Batch files refuse args with `% ^ & | < > " ! CR LF` (CVE-2024-24576).
Execution: stdin = null device unless `input` (str lines joined with `\n` + final newline, bytes as is, DataFrame as CSV); stdout/stderr to temp files (no pipe deadlock); wait with timeout; 64 MiB cap (kill; keep 40% head/60% tail + `[output exceeded 64 MB; process tree killed]`); kill the whole tree on timeout, error or Ctrl-C. UTF-8 decode, CP fallback, CRLF -> LF.
Child env ("helper", auth-childenv.R): inherit, but DROP secret-named variables and variables containing a registered secret; SET `NO_COLOR=1 TERM=dumb PAGER=cat GIT_PAGER=cat GIT_TERMINAL_PROMPT=0 PYTHONIOENCODING=utf-8 PYTHONUNBUFFERED=1`. `env`: a dict sets values; names passed without value pass that variable through (this counts as reading a secret: level 3 and secret guard).
`Cmd` fields: cmd, status (None on timeout), ok (exit 0 and not timed out), stdout, stderr, elapsed, timed_out, id. `str(x)` for code: gptr's `as.character` gives stdout. View: stdout head 40%, `[stderr]` within max(200, 25% of budget) head 20%, then `[exit N]` or `[timed out after Ns; process tree killed; for long jobs use peter$bg()]`; omission `[... N lines omitted; all: peter$out("id"[, "stderr"])]`; `(no output)`. `check=True` raises: `peter$sh() timed out after T s: <label>` + `The process tree was killed; run long jobs with peter$bg().`, or `peter$sh() exited with status N: <label>` + last 20 stderr lines.
Errors: `` `cmd` must name a program or hold a command line. ``, `The directory given as `wd` does not exist.`, `Program not found: <name>.`, `Could not start <name>: <why>.`
Labels: one line, redacted BEFORE cutting at 50 chars. Each call emits event `bridge_call{bridge, id, cmd(<=500, redacted), level, status, seconds, bytes_out, bytes_err, spill, digest}`; digest `#> sh git status: exit 0, 6 lines[, 2 stderr]` (newlines removed) goes into the recording.

`Job`: id `j` + 6 hex, cmd, name (default program basename), pid; output to `<tmp>/pyptr-jobs/<id>.out[.err]`.
- `read(stream="stdout", n=None)`: new complete lines since last read (partial last line waits while running), last n if given; footer `[<id> <status>, <s>s]`. Take status before reading so a `done` read is complete. stderr of a merged job: `This job merges stderr into stdout (merge = TRUE); read stdout.`
- `wait(timeout=inf, until=None)`: until exit, regex in a new complete stdout line, or timeout; returns `read()`.
- `write(text)`: each line + `\n`; errors `This job was started without stdin = TRUE.`, `Job <id> has exited and cannot read input.`
- `kill()`: tree kill -> status `stopped`. `status()`: running | done | error | stopped.
- Seconds stop at process end. All jobs are killed at interpreter exit. repr `<job id name pid status>`. Start digest `bg <name> <id> started: <label>`.
gptr also has tree markers (env var `GPTR_PROC_<16 hex>=YES`, a record file per child, orphan sweep on load, pid reuse checked by create time) and a custom Windows stdin writer. Drop both (see 4).

### 2.9 `sql` and the other-language bridge (bridge-lang.R)

Query (returns rows) when, after leading comments, it starts with `SELECT|WITH|VALUES|SHOW|DESCRIBE|EXPLAIN|PRAGMA|TABLE|FROM|SUMMARIZE` (word boundary, case-insensitive); else execute, value = rows_affected. Sources: `name=` data frames registered in an in-memory DuckDB (`Pass either name (data frames) or con (a DB connection), not both.`), `con=`, else the single connection found in the namespace (`Several DBI connections are in scope (a, b); pass con =.`, `No DBI connection is in scope; pass con = or name = (data frames).`). Print `# 25 rows x 2 cols` (or `# N rows affected`), first n rows, `# ... K more rows (all rows are in the value)`.
`py` behaviour to mirror in `r`: persistent interpreter across calls, last value shown, objects passed by name, captured stdout/stderr, errors reported in the result (`[python error]`, last 2 source lines) rather than raised, `.value` converts on demand, never downloads or provisions an interpreter.

### 2.10 `search` and `help` (tool-namespace.R)

Tokeniser: split camelCase, lower, split on non-alphanumerics, drop `a an and are as at be by for from in is it of on or that the this to with`, stem (`ies`->`y`; `ches|shes|sses|xes|zes` drop 2; trailing `s` unless `ss`, len>3). BM25 k1=1.2, b=0.75, idf=ln(1+(N-f+0.5)/(f+0.5)), ties keep order, score>0 only. Document per tool: name, name with `_` as space, description, schema property names and descriptions, namespace. API docs fill only the slots other kinds leave free (D-330). Lazy plugins are searched from declarations without importing them.

## 3. Lessons (do not repeat)

1. Name only offered tools: an undeclared but registered tool must not be callable directly (D-248).
2. A trailing newline is not an extra line. Edit errors and schema-validation errors must number edits the same way (D-248 chose R's 1-based; in pyptr use 0-based `edits[0]` in both).
3. Validate edit fields strictly: a misspelled `old/new` once read as empty strings and deleted text (D-248).
4. Fuzzy edit must change only the matched span, not rewrite whole lines (D-248).
5. NUL anywhere means binary, including past the first 8000 bytes and in BOM UTF-8 (D-048, D-053). Sample cuts must fall on character boundaries or UTF-8 is misread as CP1252 (D-051).
6. A new file gets umask mode, not the 0600 used for the harness's own state; never rename over a read-only file or a symlink (D-051).
7. Patches: one operation per file, never delete the file a case-only move just wrote, delete the link not its target, no wildcard expansion in removal (D-053).
8. Any grep shortcut must never drop a file the per-line matcher would match; report every skip and incomplete result, in empty results too (D-057).
9. Child processes must not read the user's terminal, and their fd-level output bypasses language-level capture, so the model never sees it (D-253 R16). Say "use peter.sh()".
10. CRLF from Windows children: normalise before redacting and matching; a registered multi-line secret must match both forms (D-019).
11. Kill the whole tree and wait briefly for it; Windows termination is asynchronous (D-019, D-180).
12. A job's clock stops when the process ends, not at the first look (FIX-23).
13. Never put agent-chosen text (job names, errors) into a one-line digest without removing newlines; recorded files may execute it.
14. A shell command is gated as run in its `wd` (`rm -rf build` with wd outside the project is level 4) and computed commands are re-checked at run time with the real argv (D-251, FIX-27).
15. Handing a secret to a child through `env` is a secret read (FIX-32).
16. Never deserialise data files to preview them.
17. Optional-library loading must not change the user's RNG, env or options.
18. Truncation must keep something: split very long lines, never cut inside a character, report the right limit name (D-048, D-348).
19. Newest plan (stateful): after compaction the agent finds history with the ordinary `read`/`grep` on the named history file, without asking; no new tool. Agent may call `peter.compact()`. Files written by file tools are not rebuilt by replay; name them.
20. Shrink plan: gptr's gate special cases for shell text, archive extraction and lexers grew without bound. pyptr relies on the audit hook plus a short rule list; do not port classifiers per option.

## 4. Python version

Disappears: processx wrappers, Windows stdin writer, orphan-sweep records, `gptr_member` closure surgery and frame walking (`contextvars` instead), `missing()` handling, S3 print methods, encoding marking, copy-safety rules, Myers/patience diff (`difflib.unified_diff`), sparse line index, BMP/JPEG header parsing beyond sniffing (Pillow when present), `script`, `knit`, `py`.

Modules and signatures (under `src/pyptr/tools/`):

```python
# paths.py
def resolve_path(path: str, cwd: str | None = None) -> Path
def walk(root: Path, *, hidden=False, gitignore=True, limit=500_000) -> Iterator[Entry]  # own ignore rules
def glob_regex(glob: str) -> re.Pattern       # glob.translate is 3.13+, write the ~40 lines
# read.py
class Lines(list[str]): path; offset; total; truncated; encoding; notices   # __repr__ = budgeted
def decode(data: bytes) -> tuple[str, str, bool]        # text, encoding, bom
def read(path, offset=None, limit=None) -> Lines
def read_tool(path, offset=None, limit=None) -> ToolResult
# edit.py
@dataclass class Patch: path; message; diff; n_edits; fuzzy; reasons
def edit(path, edits, replace_all=False) -> Patch
def apply_patch(envelope: str, root: Path) -> Patch
def write(path, content: str) -> str          # returns path; __repr__ empty (return a str subclass or None)
# search.py
class Matches(list[Match])  # Match(file, line, text), .to_pandas()
class Files(list[FileInfo])
def grep(...)->Matches | Files; def find(...)->Files; def ls(...)->Files
# ask.py
def ask(questions: list[dict]) -> str
# output.py
def estimate_tokens(s: str, kind="output") -> int
def truncate(text: str, budget: int, head=0.4) -> tuple[str, str | None]   # text, out id
class OutStore: put(stdout, stderr=None) -> str; get(id, stream, lines) -> list[str]
# shell.py
@dataclass class Cmd: cmd; status; ok; stdout; stderr; elapsed; timed_out; id  # __str__ = stdout
def sh(cmd: str | Sequence[str], *, input=None, wd=".", timeout=120, env=None, merge=False, check=False, max_tokens=None) -> Cmd
class Job: id; cmd; name; pid; read(); wait(); write(); kill(); status()
def bg(cmd, *, name=None, stdin=False, merge=True) -> Job
def jobs(kill=False) -> list[JobInfo]
# bridges.py
def sql(query: str, name: Mapping[str, Any] | None = None, con=None, n=10) -> Any
def r(code: str, name: Mapping[str, Any] | None = None) -> RResult
```

How:
- Members are plain functions on the `peter` object, decorated with `@pyptr.tool` (D22): schema from signature, the same function serves direct and nested calls. `print(x)` and last-expression display use `__str__`/`__repr__`, both budgeted; `_repr_pretty_` not needed. Return real values (`list` subclasses), no rows as DataFrame unless asked.
- Current session, printed-token count, attached images: one `ContextVar` holding a small per-call record.
- Decoding: `data.decode("utf-8", "surrogateescape")` keeps invalid bytes byte for byte through edit; show them as U+FFFD. `open(..., newline="")` to preserve line endings.
- Fuzzy edit: build the normalised string while recording, for every output character, its source index (normalise per base character plus combining marks); map match spans back directly. No fallback rewrite path.
- Atomic write: `tempfile.NamedTemporaryFile(dir=parent, delete=False)`, chmod, `os.replace` on `os.path.realpath`.
- grep: `re` per line (`str.__contains__` for fixed case-sensitive). No prefilter. `re` has no match limit: a pathological pattern blocks until Ctrl-C.
- Shell: `subprocess.Popen(..., start_new_session=True)` + `os.killpg` (Windows: `CREATE_NEW_PROCESS_GROUP` + `taskkill /F /T /PID`); redirect to temp files; `atexit` kills live jobs. Use `shutil.which`; `python`/`python3` in a command means `sys.executable`.
- sql: `duckdb` optional; with no `name`/`con`, register namespace DataFrames whose identifiers occur in the query, else find the one object with `.execute` and `.cursor` (sqlite3, duckdb) or a SQLAlchemy engine.
- r: `rpy2` if installed (persistent, `name=` converts by name); otherwise a long-lived `Rscript` child is extra code, so raise `peter.r() needs rpy2 (pip install rpy2)`. Set `R_HOME` only from an existing R.
- Images: sniff mime by magic (stdlib); resize with Pillow only when importable, else the omit note.
- Estimated size for this brief: about 1,700 code lines (read 250, edit+patch 280, write 50, ask 80, walk/glob/ignore 220, grep/find/ls 200, output/store 120, sh/bg/jobs 260, sql/r 100, search/help/registry 150).

## 5. Tests worth porting

| Behaviour | Input | Expected |
|---|---|---|
| read verbatim | file `a\nb\n` | `a\nb`, total 2 |
| read caps | 3000 short lines | first 2000 + `[Showing lines 1-2000 of 3000. Use offset=2001 to continue.]` |
| read user limit | 10 lines, offset=2, limit=3 | lines 2-4 + `[6 more lines in file. Use offset=5 to continue.]` |
| beyond EOF | offset=100000 on 3 lines | error `Offset 100000 is beyond end of file (3 lines total)` |
| long first line | one 200 KB line | prefix + notice naming the limit that cut |
| BOM/CP1252/UTF-16 | bytes | decoded, `[Decoded from ...]` |
| late NUL | NUL at byte 20000 | binary notice |
| image by magic | PNG named `x.txt` | image block |
| edit basic | `x = 1` -> `x = 2` | message `Successfully replaced 1 block(s) in p.`, no diff in text |
| edit against original | edits a->b, b->c | both applied to original, not chained |
| duplicate | oldText occurs twice | `Found 2 occurrences...`, file unchanged |
| fuzzy | curly quotes, trailing spaces in file, plain oldText | matches, other bytes identical, reasons + diff |
| CRLF round trip | CRLF+BOM file | endings and BOM preserved byte for byte |
| all or nothing | second edit missing | nothing written |
| bad field | `{"old":..,"new":..}` | error naming missing and present fields |
| patch | add+update+move+delete | `A/M/D` lines; duplicate file refused; nothing written on any failure |
| case-only move | `A.txt` -> `a.txt` | file kept, new spelling |
| write conventions | existing CRLF, write LF content | CRLF |
| write mode/link | new file; symlink; read-only target | umask mode; writes through link; EACCES |
| ask | options `["a","b"]`, answer `2` / `zzz` / empty with default | `- id: b` / `(typed) zzz` / default |
| ask validation | 5 questions; 1 option | the two messages |
| gitignore | nested files, `!` negation, `node_modules` negated | negation works, pruned dir never returns |
| glob | `*.py` any depth; `src/**/*.py`; `/a` anchored | as 2.6 |
| grep | context=1 with adjacent hits | merged block, `--` between separate blocks |
| grep limit | 150 hits | 100 + limit note; `limit=200` |
| grep long line | 2000 chars, match at 1500 | window contains match, `... [truncated]` |
| find relevance | files `plot.py`, `plot_utils.py`, `my_plot.py`, `p_l_o_t.py`, query `plot` | that order |
| truncation | 10000 lines, budget 4000 | head ~40%, notice with id, tail; `peter.out(id)` returns all; spill file exists and is redacted |
| sh argv | `["echo", "a; rm"]` | one argument, no shell |
| sh direct vs shell | `echo hi` / `echo hi \| wc -l` | direct / `/bin/sh -c` |
| sh timeout | `sleep 10 & sleep 10`, timeout=1 | ok False, status None, tree dead |
| sh check | `exit 3`, check=True | raises with status 3 and stderr tail |
| sh input | DataFrame piped to `cat` | CSV |
| sh env | a `*_API_KEY` set in parent | absent in child |
| bg | prints two lines slowly; `wait(until="ready")` | returns once the complete line arrived; second `read()` empty |
| bg stdin/kill | `cat` with stdin=True | echo back; kill -> `stopped`; seconds frozen |
| sql | `SELECT` over a namespace DataFrame; `drop table` | rows; gate level 3 |
| search | query `read file` | `read` first; stop words ignored |
