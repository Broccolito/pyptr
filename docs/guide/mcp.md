---
title: "MCP"
description: "Use MCP servers as Python functions, or serve your Python session to Claude Code, Codex, Biorouter."
---

# MCP

The [Model Context Protocol](https://modelcontextprotocol.io) (MCP) is how agents and tools of different makers talk to each
other. pyptr speaks it in both directions:

- **Peter uses MCP servers.** A database, a literature search or an instrument that offers an MCP server becomes a set of Python
  functions in your Python session, and their results are Python objects.
- **Other agents use your Python session.** Claude Code, Codex or Biorouter runs its Python on the objects that you have in memory, instead
  of loading everything again in a script.

<figure markdown="span">
  ![Diagram: pyptr calls an MCP server, and another agent calls pyptr through pyptr mcp](../assets/figures/mcp-two-ways.svg#only-light){ width="468" }
  ![Diagram: pyptr calls an MCP server, and another agent calls pyptr through pyptr mcp](../assets/figures/mcp-two-ways.svg#dark){ width="468" }
  <figcaption markdown="span">Peter calls the tools of an MCP server as Python functions and gets Python values. Another agent starts `pyptr mcp`, which runs its code on the objects of the session you serve with `pyptr.serve()` and returns text and images.</figcaption>
</figure>

## List first, connect when needed

`pyptr.mcp()` lists the servers that pyptr knows. If you have set some up in another agent, they are there already:

```python no-run
import pyptr
pyptr.mcp()
```

```text
name     source               transport  era  status      tools  exposure  tokens  trusted
catalog  pyptr:user           http            configured         python            no
plates   codex:user           stdio           configured         python            no
docs     claude-code:project  stdio           untrusted          python            no
pyptr.mcp(tools=True) lists tools; pyptr.mcp_add() adds a server to pyptr's mcp.json.
```

pyptr reads the configuration of Claude Code, Claude Desktop, Codex, Cursor, VS Code, Pi and gptr, and never writes to it. The
setting `mcp.import` says whose files count. A server that several of them name appears once, and one whose name is taken gets a prefix, such as
`cursor_catalog`. Servers in the files of a project wait until you [trust](configuration.md#trust-a-project) it.

Listing starts nothing, because each server is a program or a remote service, and most tasks need none of them. pyptr connects to a server at its first
use, or when you ask what it offers with `pyptr.mcp("catalog", tools=True)`. It keeps the answer; `refresh=True` asks again. It ends the programs it
started when Python ends.

## Register a server

`pyptr.mcp_add()` adds a server to pyptr's own `~/.pyptr/mcp.json`. A local server is a command, and a remote one an address:

```python no-run
pyptr.mcp_add("files", "npx", ["-y", "@modelcontextprotocol/server-filesystem", "."])
pyptr.mcp_add(
    "catalog",
    url="https://catalog.example.org/mcp",
    headers={"Authorization": "Bearer ${CATALOG_TOKEN}"},
)
```

A key never goes into the file. Write the name of an environment variable, as above; pyptr refuses a value that looks like a
secret. `${VAR:-default}`, `${workspaceFolder}` and `${userHome}` work too. `scope="project"` writes `.pyptr/mcp.json` in the project
instead, for a server that belongs to the analysis. [Let Git take the file](skills-plugins.md#share-through-git), and your colleagues get it with the
repository and decide about trust themselves. `pyptr.mcp_remove("files")` takes a server away, with `scope="project"` one of the project.

The file has the format that Claude Code and others use, so you can also copy an entry from the documentation of a server:

```json
{
  "mcpServers": {
    "catalog": {
      "url": "https://catalog.example.org/mcp",
      "headers": {"Authorization": "Bearer ${CATALOG_TOKEN}"}
    }
  }
}
```

## Call tools as Python functions

Many agents send each result of a tool back through the model. With a table of 5,000 rows that costs 5,000 rows of tokens, and
the model has to copy what it needs. In pyptr a tool is a function, `peter.mcp.<server>.<tool>()`. Its result stays in Python, where code
filters it, and the model reads only what the code prints.

The example needs a server, so here is a small one, which stands for a gene database:

```python
import sys
from pathlib import Path

import pyptr
from pyptr import peter

Path("panel_server.py").write_text('''\
import json
import sys

GENES = [
    {"symbol": "EPAS1", "chromosome": 2},
    {"symbol": "EGLN1", "chromosome": 1},
    {"symbol": "MTOR", "chromosome": 1},
]
TOOL = {
    "name": "find-genes",
    "description": "Find the genes of the panel on a chromosome.",
    "inputSchema": {
        "type": "object",
        "properties": {"chromosome": {"type": "integer"}},
        "required": ["chromosome"],
    },
}
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "initialize":
        result = {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "panel", "version": "1.0"},
        }
    elif message["method"] == "tools/list":
        result = {"tools": [TOOL]}
    elif message["method"] == "tools/call":
        wanted = message["params"]["arguments"]["chromosome"]
        found = [gene for gene in GENES if gene["chromosome"] == wanted]
        result = {
            "content": [{"type": "text", "text": json.dumps(found)}],
            "structuredContent": {"genes": found},
        }
    else:
        continue
    reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
    print(json.dumps(reply), flush=True)
''')

panel = pyptr.mcp_add("panel", sys.executable, ["panel_server.py"])
for tool in pyptr.mcp("panel", tools=True):
    print(tool["signature"])
```

```text
find_genes(chromosome: int)  # Find the genes of the panel on a chromosome.
```

You can call it yourself:

```python
import pandas as pd

pd.DataFrame(peter.mcp.panel.find_genes(chromosome=1)["genes"])
```

```text
  symbol  chromosome
0  EGLN1           1
1   MTOR           1
```

Peter does the same in its code, here to select columns of a table that the server never sees:

```python
expression = pd.DataFrame({
    "EPAS1": [8.1, 7.7], "EGLN1": [5.0, 5.4], "HBB": [0.2, 0.1], "MTOR": [6.6, 6.1],
})

model = pyptr.fake([
    {"name": "python", "args": {"code": (
        "found = peter.mcp.panel.find_genes(chromosome=1)['genes']\n"
        "expression[[g['symbol'] for g in found]].mean().round(2).to_dict()"
    )}},
    "On chromosome 1, EGLN1 averages 5.2 and MTOR 6.35.",
])
session = peter("Mean expression of the genes on chromosome 1?", expression, model=model)
print(model.requests[1].messages[-1].text.splitlines()[0])
```

```text
{'EGLN1': 5.2, 'MTOR': 6.35}
```

- Names become Python names: `find-genes` is `find_genes`, and an argument `max-results` is `max_results`. `help(peter.mcp.panel.find_genes)` shows
  the description.
- A result is the structured value if the server sends one, and otherwise its text. Pictures that come with it are in `.images`, and pictures alone
  are a list. Audio and other binary data comes as bytes in `.files`, and the text names its place, such as
  `[audio audio/wav: .files[0]]`. The text beside a structured value is then in `.text`. A list or a number that comes with
  pictures or files is the `"result"` of a dict that has them. A failure raises `pyptr.McpError`.
- A table, an array, a date or a path as an argument is sent as JSON.
- What a server says about its tools, and what it returns, is data from outside. Peter is told so, but a model can still be
  misled by it. Connect servers that you would also install software from.

### What the model is told

A server can have a hundred tools, and their schemas would fill the prompt of every request. `exposure` chooses how much of them the
model sees:

| `exposure=` | The model sees | For |
|---|---|---|
| `"python"` (default) | a line per tool, up to 1,500 tokens in all (setting `mcp.budget`) | most servers |
| `"direct"` | each tool with its schema, next to `python` and `read` | a few tools with small results, or models that write poor code |
| `"deferred"` | the name of the server; `peter.search()` finds the tools | servers with very many tools |
| `"hidden"` | nothing, and nobody can call them | a server or a tool that is not to be used |

With `"direct"`, alternatives at the top of a tool's schema (`anyOf`, `oneOf`, `allOf`) are not sent to the model, because providers refuse
them; the server still checks the arguments.

In `mcp.json`, `"toolExposure": {"delete-*": "hidden"}` beside the command chooses for single tools. A later
`pyptr.mcp_add()` for the same server keeps it. Until a server has been used or listed once, the model
sees only its name, so list its tools after you add it.

Servers from the files of other agents can be called, but the model is not told about them until you add them with `pyptr.mcp_add()`.

### What a tool may do

pyptr cannot see what a server does with a call, so it goes by the [mode](configuration.md#modes): `auto` runs it, `manual` and `edits` ask, and `plan`
refuses. A rule names a server and a tool:

```python
pyptr.permissions(
    deny="mcp(panel.delete*)", ask="mcp(panel.submit*)", scope="session"
)
```

```text
deny  mcp(panel.delete*)  [session]
ask   mcp(panel.submit*)  [session]
```

Many servers mark tools as read-only. pyptr believes this only with `"trusted": true` for the server in your own `~/.pyptr/mcp.json`. Once its
tools have been listed, a trusted read-only tool runs in `plan` and `manual` too, also in Python code that otherwise only reads. When you are asked
about another tool, it is shown as dangerous, or as mutating if a trusted server says that it destroys nothing.

[Hooks](extending.md#a-hook) see every call under the name `mcp__panel__find-genes`.

[Discovery and MCP](../reference/discovery.md) lists the functions of this page with all their arguments.

## Authenticate

For a remote server, sign in once:

```python no-run
pyptr.login("mcp:catalog")
```

It opens the server's page in your browser, or asks for a key if the server has no such page. The browser sign-in needs an
`https` address. For a server on `http` in your own network use `pyptr.login("mcp:catalog", method="key")`; the question says
that the address is not encrypted. The token is kept in
`~/.pyptr/auth.json`, readable only by you, or with `scope="keyring"` in the credential store of your system, and is renewed when it expires. `pyptr.logout("mcp:catalog")`
removes it. Signing in needs a person, so do it before you start a script on a cluster.

A local server usually reads its key from an environment variable. It gets none of your keys unless you name them in the configuration, `env={"NCBI_KEY": "${NCBI_KEY}"}`. Set the variable in the
shell, or load it from a file with [`pyptr.load_env()`](configuration.md#environment-and-credentials). A variable that is not set becomes an empty text; if the
server then stops, does not start or refuses the sign-in (401), the error names the variable.
`pyptr.login("mcp:entrez", slot="NCBI_KEY")` stores it for you instead.

If a server does not start or does not answer in time, the error shows the last it wrote. Once it runs, `pyptr.mcp("catalog")` also shows the end of its log.

## Serve your session

An agent such as Claude Code normally works in a shell. For an analysis this means that it writes a script and loads the data anew, and that nothing it
computes is in your Python session. With one call you let it work in the Python session you have open:

```python no-run
pyptr.serve()
```

```text
<pyptr server http://127.0.0.1:58456/mcp | mode auto; other agents reach it through `pyptr mcp`>
```

You go on working. The agent's code runs while your prompt or kernel is idle, on the main thread, and the names it creates
are yours. The example [Let another agent work on your live objects](../examples/mcp-live-session.md) shows a whole exchange. In the pyptr [chat](console.md), `/mcp serve`
serves the objects of the chat, in its mode.

The agent gets seven tools:

| Tool | Does |
|---|---|
| `inspect` | lists your objects, describes some by name, or runs code that only reads |
| `python` | runs code in your Python session and returns its output and figures |
| `status` | tells the mode, the folder and what is running, with the last error at your prompt |
| `history` | shows turns of any session recorded in this project, and searches one of them |
| `sessions` | lists the Python sessions that are served |
| `steer` | sends a note to Peter while it works, marked as coming from another agent |
| `setup_guide` | explains how to connect a model to pyptr, without a key passing through the agent |

`pyptr.serve(tools=["status", "inspect"])` offers only some. Nothing is printed at your prompt while the agent works. What it
did is recorded like a session of Peter: `pyptr.last()` returns it, and its
[notebook](replay.md) holds the code, and `pyptr.export(pyptr.last().notebook, "analysis.py")` writes a script of it.

### What the agent may do

The same permission check as for Peter judges each call, in the mode of `pyptr.serve(mode=...)`:

| Mode | The agent's code |
|---|---|
| `"plan"` | runs if it only reads or assigns new names, which are thrown away |
| `"manual"` | the same, and keeps the new names; it cannot change your objects or files |
| `"edits"` | may also change files of the project with `peter.edit()` and `peter.write()` |
| `"auto"` | runs, except for [critical actions](configuration.md#modes) such as deleting files outside the project |

Without `mode=` the server uses your configured mode. There is no `"yolo"` here; a configured `yolo` becomes `auto`. Nobody is asked while an agent of another program works, so what would need your approval is refused, and the agent is told to
ask you. You can run it yourself, or allow it with a rule such as `pyptr.permissions(allow="write(results/**)", scope="session")`. Calling `serve()` again with another mode
restarts the server with that mode; without `mode=` it keeps the one it has.

`steer` reaches Peter only when Peter's mode is not looser than the server's. Otherwise the agent is told to ask you.

The server ends with `pyptr.serve(stop=True)`, or with Python:

```python
server = pyptr.serve(mode="manual", label="expression study")
print(server.mode, server.url.startswith("http://127.0.0.1:"))
server.stop()
```

```text
manual True
```

A script has no idle prompt. There, `pyptr.serve(block=True)` waits and serves until you press Ctrl-C or stop the server.

### Connect an agent

Each agent starts the small program `pyptr mcp`, which finds the Python session that you serve. Install it once.

--8<-- "README.md:status"

**Claude Code**, as a plugin with a skill that explains when to use it, or only the server:

```bash
claude plugin marketplace add team-peter/pyptr && claude plugin install pyptr@pyptr
```

```bash
claude mcp add --scope user pyptr -- pyptr mcp
```

**Codex**, in the same two ways:

```bash
codex plugin marketplace add team-peter/pyptr && codex plugin add pyptr@pyptr
```

```bash
codex mcp add pyptr -- pyptr mcp
```

`codex exec` cannot ask you, so it cancels the tool `python`. For such runs use the second way and add
`default_tools_approval_mode = "approve"` to `[mcp_servers.pyptr]` in `~/.codex/config.toml`. Codex then never asks about
these tools; pyptr's own check still judges each call.

**Biorouter**, with the file `pyptr.brxt` from the [release page](https://github.com/team-peter/pyptr/releases):

```bash
biorouter extension install pyptr.brxt
```

**Claude Desktop, Cursor and others** have a file with MCP servers, such as `claude_desktop_config.json` or `~/.cursor/mcp.json`. Add:

```json
{
  "mcpServers": {
    "pyptr": {"command": "pyptr", "args": ["mcp"]}
  }
}
```

VS Code calls the list `servers` in `.vscode/mcp.json`; the entry is the same.

The plugins start pyptr with `uvx`, so they need [uv](https://docs.astral.sh/uv/) and no installed pyptr. The other forms need the command `pyptr` where the agent looks for
programs. If pyptr is in a virtual environment, or the agent is a desktop app, give the full path that `which pyptr` prints.

Then start the agent in the folder of your project and ask it something that you can check, such as "What is in my Python session?"

### Let local agents find the session

`pyptr.serve()` writes a small file, `~/.pyptr/serve/serve-<pid>.json`, with the address, the project folder, the label, the mode and a token. `pyptr mcp` reads it, so you never copy
an address or a token. The server listens on this computer only, and answers nothing without the token. The file is readable only
by you and disappears with the server. Treat it like a password: whoever can read it can run Python as you.

`pyptr mcp` works in the Python session that is served from the same project. If there are several, the agent gets the list and has to ask you which one; labels help. If
there is none, it says how you can serve one, and works in a Python process of its own until then. It never moves
to another Python session unasked. If the session runs a newer pyptr that this `pyptr mcp` cannot reach, the agent is told
so: update the plugin.

If the agent is started outside your project, as desktop apps are, set the variable `PYPTR_PROJECT_ROOT` in its configuration to the project folder, or serve only one
Python session.

## Limits

- The permission check is a guard against mistakes and not a sandbox. Everything the agent reads goes to the provider of its model, under the terms
  of that agent. The setting `context` does not limit it: `inspect` gives values and first rows, `status` the last error at your prompt, and `history`
  the turns of every session recorded in the project. `inspect` hides a text under a name like `api_key` when it is asked for by name; code that
  names it still shows it, and so does a key inside a dict. To offer less, serve with `pyptr.serve(tools=[...])`.
- `inspect` runs code that the check takes for read-only. It reads the code, and unusual forms can slip through, for example
  `next(it)`, which moves your iterator on, or `df.sort_values("a", **{"inplace": True})`, which sorts your table. The modes `plan`, `manual` and `edits` rest on it too.
- Code runs for up to 280 seconds, or as long as the agent asks, at most an hour. If you stop the agent, code that it has already sent
  runs on until it ends or you press Ctrl-C in your Python session. While your own code runs, a call waits five seconds and is then refused; it is
  never run later.
- As a client, pyptr uses the tools of a server. It has no resources, prompts, sampling or questions of the server to you, and does not
  connect to servers that offer only the old HTTP+SSE transport; the list calls them `unsupported (sse)`.
- A server may end its reply to a call early and expect the client to ask for the rest. pyptr does not do that: the call
  fails, and the error says that the tool may have run.
- A key written as an argument of a server's command, as in `--token ...`, is not known to redaction. Put it into `env`.
- After you change the entry of a server, a key that you stored for it has to be stored again.
- Signing in is tested against a simulated server. Services differ, so try it before you depend on it.
