# Brief 21: state of the Python ecosystem (checked 2026-12-28)

Versions and dates come from the PyPI JSON API (`https://pypi.org/pypi/<name>/json`) unless another
source is given. "Tested" means run here; "read" means taken from a page and not tested.

## Decisions to take

1. Docs site: **Zensical + mkdocstrings-python** (+ markdown-exec). Fallback: Great Docs.
2. Keep Python **>=3.11** for now. Plan to move to 3.12 when 3.11 ends (2027-10).
3. Replace `httpx` with **`httpx2>=2.12`**.
4. MCP client and server speak **2026-07-28 and the older handshake** (dual era).
5. Build with **uv_build**, publish with PyPI trusted publishing through `pypa/gh-action-pypi-publish`.
6. Ship `.claude-plugin/` and a Codex plugin from one repository, both starting `uvx pyptr mcp`
   (but see the environment problem in section g).
7. The name `pyptr` returned 404 on PyPI and on conda-forge today. A 404 does not reserve it: a
   pending publisher does not either. Publish a first release early.
   ([pending publishers](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/))

## a. Documentation generator

| Tool | Version (date) | State | Notes |
|---|---|---|---|
| Zensical | 0.1.8 (2026-12-24), 9 releases since 2026-11-05 | Beta, very active, MIT | By the Material team. mkdocstrings, markdown-exec, mkdocs-jupyter, llmstxt, search built in ([plugin list](https://zensical.org/docs/compatibility/mkdocs/plugins/)). No arbitrary MkDocs plugins; a Python module API is still on the [roadmap](https://zensical.org/roadmap/) |
| Great Docs (Posit) | 0.18.0 (2026-12-07) | Beta, very active | Closest to pkgdown ([site](https://posit-dev.github.io/great-docs/)). Needs Quarto, a separate non-Python program. Pins `griffe~=2.1.0` |
| Sphinx | 9.2.0 (2026-10-21), needs Python >=3.13 | Stable | pydata theme 0.26.0 active; furo last released 2025-12; sphinx-autodoc2 last released 2023-11; myst-nb 1.4.0 (2026-03) |
| MkDocs + Material | mkdocs 1.6.1 (2024-08); material 9.8.3, classified "Inactive" | Avoid | Material ends 2027-05-05 ([home](https://squidfunk.github.io/mkdocs-material/)). MkDocs had a 2026 maintainer dispute and a fork, ProperDocs ([account](https://fpgmaas.com/blog/collapse-of-mkdocs/)) |
| mkdocstrings / -python | 1.0.8 / 2.0.12 (2026-12-21) | Maintained | griffe 2.5.0 |
| quartodoc | 0.11.1 (2025-06) | Stalled | Great Docs is its successor |
| pdoc | 16.0.0 (2025-10) | Stable, small | API reference only in practice: no guide site or notebooks. Not built here |

### Tested: one tiny package built three ways (Python 3.14, scratch directory)

| Requirement | Zensical | Great Docs | Sphinx + pydata + myst-nb |
|---|---|---|---|
| Guide pages | yes | yes (`.qmd`) | yes |
| API from Google docstrings | yes | yes, auto-discovered exports | built (autodoc + napoleon) |
| Executed examples | yes (markdown-exec) | yes (Quarto cells) | yes (myst-nb) |
| Raw static cheat sheet | yes, file in `docs/` copied, linked from nav | yes (`layout: raw`) | yes (`html_extra_path`) |
| llms.txt / llms-full.txt | yes, sections listed by hand | yes, automatic, plus `.md` pages and `skill.md` | not built in (`sphinx-llms-txt` is classified Inactive) |
| Search / dark mode / palette | `search.json`, palette toggle, extra CSS | yes, [theming](https://posit-dev.github.io/great-docs/user-guide/theming.md) | theme has both |
| Extra install | none | Quarto | none |
| Build of the tiny site | 3 s | 100-124 s | 42 s |

Timings were taken with a load average above 300, so only the large gap means anything. No browser
rendering check was done. Sphinx was built without llms.txt or custom colours.

**Pick Zensical.** It is installed with pip alone, was by far the fastest, reads docstrings, has
llms.txt, copies a hand-written cheat sheet page unchanged, and keeps content in plain Markdown, so a
later move is cheap. Risks: version 0.1.x (pin it); llms.txt needs a page list; "Copy as Markdown"
and search are the theme's; its theme loads Google Fonts by default (turn off or choose local fonts).
Great Docs is the better pkgdown imitation (automatic llms.txt, skills page, example checks) but
requires Quarto, which works against "Python-native".

Minimal configuration that worked (`zensical.toml`):

```toml
[project]
site_name = "pyptr"
nav = [{"Home" = "index.md"}, {"Guide" = "guide/start.md"}, {"Reference" = "reference.md"},
       {"Cheat sheet" = "cheatsheet.html"}]
extra_css = ["assets/brand.css"]
[[project.theme.palette]]
scheme = "default"
primary = "custom"
toggle = { icon = "lucide/sun", name = "Dark" }
[[project.theme.palette]]
scheme = "slate"
primary = "custom"
toggle = { icon = "lucide/moon", name = "Light" }
[project.plugins.mkdocstrings.handlers.python]
paths = ["src"]
options = { docstring_style = "google" }
[project.plugins.llmstxt]
full_output = "llms-full.txt"
sections = { Guide = ["guide/*.md"], Reference = ["reference.md"] }
[project.markdown_extensions.pymdownx.superfences]
custom_fences = [{ name = "python", class = "python", validator = "markdown_exec.validator",
                   format = "markdown_exec.formatter" }]
```

Docs examples must run offline: use the fake provider in executed blocks.

## b. Python versions

| Version | Released | End of life | Note |
|---|---|---|---|
| 3.11 | 2022-10 | 2027-10-31 | security fixes only; 3.11.18 |
| 3.12 | 2023-10 | 2028-10-31 | |
| 3.13 | 2024-10 | 2029-10-31 | |
| 3.14 | 2025-10 | 2030-10-31 | 3.14.11 |
| 3.15 | 2026-10-09 | 2031-10-31 | 3.15.3 |

Source: [endoflife.date](https://endoflife.date/python), [PEP 790](https://peps.python.org/pep-0790/).
3.10 ended 2026-10. [SPEC 0](https://scientific-python.org/specs/spec-0000/) recommends the
scientific stack drop 3.12 in Q4 2026, so 3.11 is already past its window there: numpy 2.6.0
(2026-12-28) needs >=3.12 and Sphinx 9.2 >=3.13. pandas 3.1.2, ipython 9.19.1, ipykernel 7.4.0,
httpx2, zensical and marimo 0.26.1 still accept 3.11.

**3.11 is confirmed as a workable minimum**: pyptr's runtime dependencies support it and numpy and
pandas are optional to it. Cost: CI on five versions, and 3.11 users get an older numpy.

## c. Dependencies

| Package | Current | Status |
|---|---|---|
| httpx | 0.29.0 (2026-11-26); 1.0.dev6 (2026-08-31) | Alive but slow: 0.29.0 was the first stable release since 2024-12 ([changelog](https://github.com/encode/httpx/blob/master/CHANGELOG.md)) |
| httpx2 | 2.18.4 (2026-12-28), 32 releases in 2026 | Pydantic's maintained continuation ([repo](https://github.com/pydantic/httpx2)). `anthropic` 2.25, `openai` 3.76, `mcp` 2.4, `huggingface_hub` 2.8, `pydantic-ai-slim` depend on it |
| httpxyz | 0.42.1 (2026-09) | Classified "Inactive". Do not use |
| niquests | 3.21.6 (2026-12) | Maintained, different dependency stack |
| urllib3 | 2.8.1 (2026-12) | Maintained; sync only, SSE parsing by hand |
| prompt_toolkit | 3.0.53 (2026-07) | Stable, slow cadence; IPython pins `<3.1` |
| rich | 15.0.0 (2026-04) | Stable |
| pyyaml | 6.0.5 (2026-12) | Has free-threaded wheels |
| ipython / ipykernel | 9.19.1 / 7.4.0 | both >=3.11 |
| pandas / numpy | 3.1.2 / 2.6.0 | free-threaded wheels |

**Use `httpx2>=2.12`.** Same API, already present in most environments that hold an LLM library, so
usually no added weight. [OSV](https://osv.dev) lists five httpx2 advisories published 2026-09
(SOCKS WebSocket without TLS, unbounded decompression, quadratic SSE line buffering, two header
problems), all fixed by 2.12.0; the SSE one matters for an agent that streams. OSV lists no open
advisory for httpx 0.29; a GitHub issue claims one (CVE-2026-142228), not confirmed here.

**pandas copy-on-write** is the default and only mode in pandas 3
([guide](https://pandas.pydata.org/docs/user_guide/copy_on_write.html),
[3.0 notes](https://pandas.pydata.org/docs/whatsnew/v3.0.0.html)). A shallow copy is then a cheap,
safe undo pre-image. In pandas 2.x with copy-on-write off it is not: check the version or deep copy.
NumPy views of a DataFrame are read-only under copy-on-write. Plain numpy arrays need a real copy.

**ipykernel 7** added subshells and runs shell messages on a separate thread; widget comm callbacks
may run off the main thread, which broke pyplot users
([JupyterLab PR 20819](https://github.com/jupyterlab/jupyterlab/pull/20819),
[changelog](https://github.com/ipython/ipykernel/blob/main/CHANGELOG.md)). 7.4.0 adds a thread-local
parent header (PR 1546), which is how output from sub-agent threads can be routed to the right cell.

**Import time.** `import httpx2`, `prompt_toolkit`, `rich.markdown` and even `asyncio` each took well
over 50 ms here (heavily loaded machine, so upper bounds). `import pyptr` must import none of them.
3.15 adds `lazy import` ([PEP 810](https://peps.python.org/pep-0810/)); with a 3.11 floor use imports
inside functions or a module `__getattr__`.

## d. Free-threaded Python and sub-agent threads

- 3.14 made the free-threaded build officially supported, not default
  ([PEP 779](https://peps.python.org/pep-0779/), [3.14 notes](https://docs.python.org/3.14/whatsnew/3.14.html)).
  It is a separate binary (`python3.14t`, `python3.15t`). Making it the default is undecided.
- 3.15 adds a stable ABI for free-threaded extensions (PEP 803) and the official macOS installer
  installs free-threading support by default ([3.15 notes](https://docs.python.org/3.15/whatsnew/3.15.html)).
- Single-thread cost: about 1% (macOS arm64) to 8% (x86-64 Linux)
  ([HOWTO](https://docs.python.org/3.15/howto/free-threading-python.html)).
- Same HOWTO: dict/list/set keep internal locks but use your own locks; sharing an iterator is unsafe;
  reading `f_locals` of a frame running in another thread may crash; importing an unmarked C extension
  turns the GIL back on with a warning.
- Defaults differ by build: free-threaded threads **inherit** the caller's `contextvars` context and
  use context-aware warning filters; the normal build does **neither**.

For pyptr:

- On the normal build sub-agents overlap only while waiting (model calls, subprocesses, GIL-releasing
  numpy/pandas work). That is enough for the common case. Say "parallel Python" only for `t` builds.
- Start every worker with `contextvars.copy_context().run(...)`. If the gate or output capture is
  keyed on a `ContextVar`, a thread that the agent's own code starts is otherwise unguarded on the
  normal build. Treat the audit hook as process-wide and decide what an unknown thread gets.
- Process-global and not per-thread: `sys.stdout`/`redirect_stdout`, `os.chdir`, `os.environ`,
  `warnings.catch_warnings` (normal build), pyplot's current figure. Route stdout once through a
  proxy that dispatches by context; give sub-agents a `cwd` value instead of `chdir`.
- `sys.addaudithook` cannot be removed; install once, on first use, not at import.
- Snapshot the caller's `f_locals` on the calling thread before starting workers.

## e. Packaging

- **Backend.** `uv_build>=0.14.0,<0.15` (uv 0.14.0, 2026-12-17): pure Python, `src/` layout, data files
  inside the module ([docs](https://docs.astral.sh/uv/concepts/build-backend/)). hatchling 1.33.0 is
  the choice if a build hook is ever needed. pyptr needs none.
- **License (PEP 639).** `license = "Apache-2.0"`, `license-files = ["LICENSE", "NOTICE"]`; no
  `License ::` classifiers, which are deprecated
  ([spec](https://packaging.python.org/en/latest/specifications/pyproject-toml/)). The three demo
  packages built and installed with this form.
- **Trusted publishing.** Register a pending publisher, publish from a tagged GitHub Actions job with
  `id-token: write` and a protected environment. No API token.
- **Attestations.** `pypa/gh-action-pypi-publish` produces them by default under trusted publishing.
  `uv publish` uploads existing ones but does not generate them
  ([uv guide](https://docs.astral.sh/uv/guides/package/),
  [PyPI](https://docs.pypi.org/attestations/producing-attestations/)). pip does not verify them.
- **conda-forge.** After the first PyPI release: `grayskull pypi --use-v1-format --strict-conda-forge
  pyptr`, then a PR to staged-recipes, `noarch: python`
  ([docs](https://conda-forge.org/docs/maintainer/adding_pkgs/)). Check that `httpx2` is on
  conda-forge first (not checked).

## f. MCP

Current revision: **2026-07-28** ([changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog)).
It is a break from 2025-11-25.

| Area | What changed |
|---|---|
| Core | Stateless. No `initialize`; each request carries `io.modelcontextprotocol/protocolVersion` and `clientCapabilities` (and should carry `clientInfo`) in `_meta`. Servers **must** implement `server/discover` |
| Results | `resultType` required (`complete`, `input_required`); `ttlMs` and `cacheScope` on list, read and discover results |
| Server-to-client | No server requests. A server returns `InputRequiredResult` with `inputRequests` and `requestState`; the client retries with `inputResponses` and a new id ([MRTR](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr)). `requestState` is untrusted and must be HMAC-protected if it matters |
| HTTP | One POST endpoint. No `Mcp-Session-Id`, no GET stream, no `Last-Event-ID`. Headers `MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`. Closing the stream cancels. Server **must** reject a bad `Origin` (403) and should bind 127.0.0.1 |
| stdio | Newline JSON-RPC; cancel with `notifications/cancelled`; probe with `server/discover`, fall back to `initialize` |
| Notifications | `subscriptions/listen` replaces GET and `resources/subscribe` |
| Removed | `ping`, `logging/setLevel`, roots list-changed |
| Deprecated | roots, sampling, logging, HTTP+SSE, dynamic client registration ([registry](https://modelcontextprotocol.io/specification/2026-07-28/deprecated)) |
| Elicitation | `form` (flat schema; never for secrets) and `url` mode (required for secrets). `-32042` and the completion notification are gone |
| Tasks | Now the extension `io.modelcontextprotocol/tasks`: server may answer `tools/call` with `resultType: "task"`; poll `tasks/get`, answer with `tasks/update`, `tasks/cancel`; no `tasks/list` ([overview](https://modelcontextprotocol.io/extensions/tasks/overview)) |
| Auth (HTTP) | OAuth 2.1; Protected Resource Metadata (RFC 9728); `resource` parameter (RFC 8707) always; validate `iss` (RFC 9207); **Client ID Metadata Documents** preferred, DCR deprecated (send `application_type`); store credentials per issuer; step-up asks for the union of scopes ([spec](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)). stdio should not use OAuth |
| Errors | Unsupported version `-32022` with `supported`; header mismatch `-32020`; missing capability `-32021` |

Client must support: both eras on both transports; SSE and JSON responses; `server/discover` probe;
MRTR with form and URL elicitation; unknown fields; absent `resultType` as complete; OAuth as above.
Tasks: worthwhile, because long tool calls are common. Do not add roots or sampling.

Server must support: `server/discover`, `tools/list` in a stable order with `ttlMs`/`cacheScope`,
`tools/call`, both eras (hosts differ: Claude Code v2.1.323+ speaks 2026-07-28; Codex docs still
describe `initialize`), Origin check and token on HTTP. A Python namespace is cross-call state: the
spec now wants explicit handles passed as arguments, so `pyptr mcp` should return a session or
namespace id when it serves more than one. Approvals go out as MRTR elicitation (modern) or
`elicitation/create` (legacy).

The official `mcp` SDK 2.4.1 pulls pydantic, starlette, uvicorn, jsonschema and more, so writing the
protocol by hand (D19, D20) is right for the dependency rule. Estimate (not measured): 1,800-2,500
lines for dual-era client, server and OAuth, 12-17% of the 15k budget. Test it against the official
SDK and the conformance suite as dev dependencies.

## g. Claude Code and Codex

**Claude Code** ([MCP](https://code.claude.com/docs/en/mcp), [plugin reference](https://code.claude.com/docs/en/plugins-reference),
[marketplaces](https://code.claude.com/docs/en/plugins/create-marketplace)):

```
claude mcp add pyptr -- uvx pyptr mcp
```

`.claude-plugin/plugin.json` (name, version, description), `.mcp.json` at the plugin root,
`skills/`, and `.claude-plugin/marketplace.json` (`name`, `owner`, `plugins[{name, source}]`):

```json
{"mcpServers": {"pyptr": {"command": "uvx", "args": ["pyptr", "mcp"]}}}
```

**Codex** ([MCP](https://developers.openai.com/codex/mcp), [plugins](https://developers.openai.com/plugins/build/plugins)):
`codex mcp add pyptr -- uvx pyptr mcp`, or in `~/.codex/config.toml`:

```toml
[mcp_servers.pyptr]
command = "uvx"
args = ["pyptr", "mcp"]
startup_timeout_sec = 60
tool_timeout_sec = 600
```

The portable Codex plugin is now a root `plugin.json` plus `mcp.json` (entries carry `type`,
schema `agent-plugins.org`); `.codex-plugin/plugin.json` remains a fallback. A repository
marketplace is `.agents/plugins/marketplace.json`, and Codex also reads
`.claude-plugin/marketplace.json`. Not installed or tested here.

Limits that shape the server:

- Codex: start-up 10 s and tool call 60 s by default. A first `uvx` download can exceed 10 s, and
  an agent run will exceed 60 s. Start fast, return long work as a task or a job id.
- Codex uses the server `instructions`; keep the first 512 characters self-contained.
- Claude Code: a call over 2 minutes moves to the background; output limit 25,000 tokens and text
  over 50,000 characters is saved to a file; instructions and descriptions cut at 4,096 characters.
- **Environment:** `uvx pyptr mcp` runs in an isolated environment without the user's pandas or
  project code, and without extras. When no served session is joined, document
  `uv run --with pyptr pyptr mcp` in the project (or `<project>/.venv/bin/python -m pyptr mcp`) and
  have `pyptr setup` write that path. The `status` tool should report which interpreter is in use.
- Pin the version in plugin files (`uvx pyptr@X.Y.Z mcp`) so a release is what was tested.

## h. Similar tools and what to learn

| Tool | Version | Lesson |
|---|---|---|
| marimo / marimo pair | 0.26.1 | Closest idea. Their [write-up](https://marimo.io/blog/notebooks-as-a-tool-for-agents): fixed read-only MCP tools and editing files beside a running kernel failed; giving the agent Python in the live kernel worked. Exploration in a scratchpad does not change the notebook; accepted changes are applied as a checked transaction; the agent reads `help()` of the live API instead of a long skill |
| Jupyter AI | 3.3.0; magics now separate (`jupyter-ai-magic-commands` 0.0.4) | [Feedback thread](https://github.com/jupyterlab/jupyter-ai/issues/1618): empty chat after upgrade, hard local-model setup, a ~1,100-entry model picker, ignored admin allow-lists. Praised: one declarative setting for a custom endpoint, readable code. [Tracker](https://github.com/jupyterlab/jupyter-ai/issues) has Windows and console failures |
| smolagents / CodeAct | | Keeping variables between steps saves tokens and improves plans; in-process execution is not a sandbox ([guide](https://www.pandastack.ai/blog/how-to-give-a-smolagents-agent-a-code-execution-sandbox/), secondary; [paper](https://arxiv.org/html/2603.01209v1)) |
| pydantic-ai | 2.85.0, 186 releases in 2026 | Praised for typed outputs and ergonomics; complaints: awkward low-level API, fast churn ([HN](https://news.ycombinator.com/item?id=45056306), 2025) |
| chatlas | 0.24.0 | Posit's chat library; no useful user feedback found. It now needs both `httpx` and `httpx2` |

Take for pyptr: say plainly that it runs in your process and is not a sandbox; setup must end in a
working call, with a short model list and local models first class; replay and recording answer the
notebook-state complaint; keep the public object self-describing (`peter.help()`); separate the
agent's scratch work from what gets recorded as replayable cells.

Limits of this section: little first-hand user feedback was found, much of it secondary.

## Where DESIGN.md needs a change

1. **D-deps (`httpx`)**: use `httpx2>=2.12`.
2. **D6 top-level await**: in Jupyter a loop is already running in the calling thread, so
   `asyncio.run` fails there while `peter()` blocks it. Agent `await` needs a second loop (other
   thread, and then not "on the calling thread") or an async path (`await peter.aio(...)`). Say which.
3. **D6/D16 threads**: process-global capture, cwd, env, warnings, pyplot; contexts not inherited on
   the normal build (gate can be skipped by a thread); see section d.
4. **D3**: PEP 667 writes back existing locals only; a name newly created by agent code never becomes
   a local of the calling function. State this.
5. **D9**: the cheap pandas pre-image holds only under copy-on-write (pandas 3).
6. **D16**: true parallel Python only on free-threaded builds; word the claim accordingly.
7. **D19/D20**: specify dual era, `server/discover`, MRTR, Origin check, CIMD (needs a static
   client metadata JSON on an HTTPS URL: the docs site can host it), tasks or job ids.
8. **D20/D21**: `uvx` isolation and Codex's 10 s / 60 s limits.
9. **D24**: with ipykernel 7, check that `input()` approvals and output from sub-agent threads reach
   the right cell (not tested here).
10. **Rules, 50 ms import**: no top-level import of httpx2, rich, prompt_toolkit or asyncio.
11. **D29**: Zensical + mkdocstrings-python.

## Not verified

Rendering in a browser; installing either plugin in a host; ipykernel behaviour; PyPI acceptance of
the name; conda-forge availability of `httpx2`; the MCP conformance suite; Claude Code's and Codex's
behaviour with a hand-written server.
