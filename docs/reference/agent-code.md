---
title: "Inside agent code"
description: "Helpers of the peter object, for agent code and for your own."
---

# Inside agent code

`peter` is a function and also a small toolbox. The code that the agent writes uses it to run programs, search
files, query tables and hand results back, and you can call the same helpers in your own code, so a recorded
analysis runs again without a model. Your calls run at once, with no
question and no undo. Calls from agent code pass the [permission check](../guide/security.md) first, and their changes
to files can be [undone](../guide/execution.md#what-can-be-undone) within its limits.

Results are ordinary Python values that print compactly: a list of matches, an object with the output of a
program, a data frame. Agent code can filter them before it prints, which keeps the conversation short.

The helpers are members of `peter`, and `peter.search("words")` finds them. A tool added with
[`pyptr.tool`](extension.md#tools-hooks-and-commands) becomes a member too. The examples share this small project:

```python
import pandas as pd

from pyptr import peter

peter.write("src/model.py", "rate = 0.1\nsteps = 200\n")
```

```text
Successfully wrote 23 bytes to src/model.py
```

## Programs

- `peter.sh`: Run a shell command.
- `peter.bg`: Start a program in the background.
- `peter.jobs`: List background programs, read their output or stop them.

A command is a string for the shell or a list of arguments. A list is safer when an argument comes from data,
because nothing in it is interpreted. `python` is your running Python, and so is
`pip` when it is installed there.

::: pyptr._tools.proc.sh
    options: { heading: "peter.sh", toc_label: "peter.sh", heading_level: 3 }

The result prints as the output, then standard error, then the exit code if it is not 0.

| Attribute | Holds |
|---|---|
| `stdout`, `stderr` | the two streams as text |
| `code` | the exit code; `None` when the program was stopped by `timeout` |
| `ok` | whether the exit code is 0 |
| `elapsed` | seconds |

```python
result = peter.sh("echo 3 samples; echo 1 skipped >&2; exit 2")
print(result)
result.ok, result.stdout
```

```text
3 samples
[stderr]
1 skipped
[exit 2]
(False, '3 samples\n')
```

::: pyptr._tools.proc.bg
    options: { heading: "peter.bg", toc_label: "peter.bg", heading_level: 3 }

Use it for a server, a long simulation or a download, while the conversation goes on. The job has:

| Member | Does |
|---|---|
| `status` | `running`, `done`, `error` (an exit code other than 0) or `stopped` |
| `code`, `seconds` | the exit code, `None` while it runs; how long it has run |
| `output(lines=None)` | what it wrote so far, standard error included; with a number, only the last lines |
| `wait(timeout=None, until=None)` | waits for the end, or until a regular expression appears in the output |
| `write(text)` | sends text to a job started with `stdin=True`; end a line with `\n` |
| `kill()` | stops it and what it started |

```python
code = "print('fold 1 of 5'); print('fold 2 of 5')"
job = peter.bg(["python", "-c", code], name="folds")
job.wait(60)
job.status, job.output(1)
```

```text
('done', 'fold 2 of 5\n')
```

::: pyptr._tools.proc.jobs
    options: { heading: "peter.jobs", toc_label: "peter.jobs", heading_level: 3 }

[`pyptr.jobs()`](sessions.md#find-sessions-and-jobs) lists background sessions and apps as well.

## Files

- `peter.grep`: Search file contents.
- `peter.find`: Find files by name.
- `peter.ls`: List a folder.
- `peter.read`: Read a file or an image.
- `peter.edit`: Replace text in a file.
- `peter.write`: Write a file.

They return the same results on every platform, without a `grep` or `find` program. Relative paths start at
the working folder.

::: pyptr._tools.search.grep
    options: { heading: "peter.grep", toc_label: "peter.grep", heading_level: 3 }

```python
matches = peter.grep(r"\bsteps\b", glob="*.py")
print(matches)
matches[0].file, matches[0].line
```

```text
src/model.py:2: steps = 200
('src/model.py', 2)
```

::: pyptr._tools.search.find
    options: { heading: "peter.find", toc_label: "peter.find", heading_level: 3 }

::: pyptr._tools.search.ls
    options: { heading: "peter.ls", toc_label: "peter.ls", heading_level: 3 }

::: pyptr._tools.members.read
    options: { heading: "peter.read", toc_label: "peter.read", heading_level: 3 }

For data, use the reader that suits it, such as `pd.read_csv()`: this helper is for text the model has to see.

::: pyptr._tools.members.edit
    options: { heading: "peter.edit", toc_label: "peter.edit", heading_level: 3 }

An edit names the text it replaces, so it fails when the file is not what the agent believed it to be.

```python
edits = [{"oldText": "rate = 0.1", "newText": "rate = 0.01"}]
change = peter.edit("src/model.py", edits)
print(change.details["diff"])
```

```text
--- src/model.py
+++ src/model.py
@@ -1,2 +1,2 @@
-rate = 0.1
+rate = 0.01
 steps = 200
```

::: pyptr._tools.members.write
    options: { heading: "peter.write", toc_label: "peter.write", heading_level: 3 }

## Objects and tables

- `peter.describe`: Describe an object within a token budget.
- `peter.sql`: Query tables in memory or a database file.
- `peter.plot`: Show the current figure to the model.
- `peter.out`: Read the rest of an output that was cut.

::: pyptr._tools.members.describe
    options: { heading: "peter.describe", toc_label: "peter.describe", heading_level: 3 }

This is the text the model gets for an object you pass. It is [`pyptr.describe`](results.md#what-a-model-is-told) with a result that
prints as it is.

::: pyptr._tools.members.sql
    options: { heading: "peter.sql", toc_label: "peter.sql", heading_level: 3, docstring_options: { returns_multiple_items: false } }

Tables are found by their variable names and are read where they are, without a copy to disk. A name that
is not a variable can be given as a keyword.

```python
birds = pd.DataFrame({"species": ["wren", "wren", "jay"], "mass": [9.1, 10.3, 85.0]})
peter.sql("SELECT species, avg(mass) AS mass FROM birds GROUP BY species ORDER BY 2")
```

```text
  species  mass
0    wren   9.7
1     jay  85.0
```

A query on data frames needs DuckDB; a SQLite file does not. Changes to a database file cannot be undone.

::: pyptr._tools.members.plot
    options: { heading: "peter.plot", toc_label: "peter.plot", heading_level: 3 }

Figures are shown to the model by themselves when code draws them. Call this to look at a figure
again, to save it, or to see one beyond the first three of a call.

::: pyptr._tools.members.out
    options: { heading: "peter.out", toc_label: "peter.out", heading_level: 3 }

The notice of a shortened output names the id, as in `peter.out("o1a2b3c4")`. Print a slice of it, not all.

## Apps and MCP servers

- `peter.app`: Build, serve and reopen an app on live objects.
- `peter.mcp`: Call the tools of MCP servers.

::: pyptr._app.app
    options: { heading: "peter.app", toc_label: "peter.app", heading_level: 3, docstring_options: { returns_multiple_items: false } }

See [Tools and apps](../guide/tools-and-apps.md) for a whole app.

### peter.mcp { .doc-heading }

`peter.mcp.<server>.<tool>(...)` calls a tool of a configured MCP server and returns a Python value: a dict or a
list when the server sends structured data, else text. Arguments are given by name. Characters that Python
does not allow in a name become `_`, so the tool `search-issues` is `search_issues`; `peter.mcp["server"]["tool"]`
takes the names as they are. A server starts when one of its tools is first used. A tool that fails raises
[`pyptr.McpError`](results.md#errors).

`peter.search("words")` finds tools by what they do, `peter.help("server/tool")` shows the arguments, and
[MCP](../guide/mcp.md) explains how to add a server.

## Help, results and the session

- `peter.search`: Find helpers, skills and MCP tools by words.
- `peter.help`: Show the help of a name, or the agent cheat sheet.
- `peter.ret`: Set the session's value.
- `peter.compact`: Summarize earlier turns to free context.
- `peter.setup`: Ask the person to set up a provider or a default model.

::: pyptr._tools.members.search
    options: { heading: "peter.search", toc_label: "peter.search", heading_level: 3 }

```python
for call in peter.search("run a program in the background", limit=1):
    print(call)
```

```text
peter.bg(cmd, *, name=None, cwd=None, stdin=False)  # Start a program in the background.
```

::: pyptr._tools.members.help
    options: { heading: "peter.help", toc_label: "peter.help", heading_level: 3 }

`peter.help("security")` prints the permission policy, `peter.help("data")` says what is sent to a provider, and
`peter.help("settings")` lists the settings in force. They are for you as much as for the agent.

::: pyptr._tools.members.ret
    options: { heading: "peter.ret", toc_label: "peter.ret", heading_level: 3 }

A result returned this way needs no parsing: a fitted model, a figure or a frame arrives as it is in
`session.value`. Outside a run the call gives its argument back, so a recorded cell runs unchanged.

::: pyptr._tools.members.compact
    options: { heading: "peter.compact", toc_label: "peter.compact", heading_level: 3 }

pyptr compacts a long conversation by itself. The agent can call this when it has finished one part of a task and
the details no longer matter.

::: pyptr._tools.members.setup
    options: { heading: "peter.setup", toc_label: "peter.setup", heading_level: 3 }

The agent can only name what it needs. The questions come to you, and a key you type does not reach the model.
In your own code [`pyptr.setup`](setup.md#connect-a-model) does the same.
