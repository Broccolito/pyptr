---
title: "Skills and plugins"
description: "Skills, prompt templates, project instructions, agent files, and plugins that carry them to other projects."
---

# Skills and plugins

A general model does not know how your lab processes a plate, which columns of a table are unreliable, or
what you expect in a report. pyptr lets you write such knowledge down once, as text files that you can read, review
and keep in Git beside the analysis. A method that lives in a file is applied the same way next month and
by the next person. One that lives in a chat is not.

| File | Holds | Read |
|---|---|---|
| [`AGENTS.md`](#project-instructions) | rules that always apply | at the start of every session |
| [skill](#write-a-skill) | the procedure for one kind of task | when a task matches its description |
| [prompt template](#prompt-templates) | a request that you type often | when you type `/name` in the chat |
| [agent file](#agent-files) | a role with its own instructions, tools and mode | when you or Peter start it |
| [plugin](#package-a-plugin) | all of these, and Python code | in the projects that use it |

The formats are those of Claude Code and Codex, so files that you have work here, and the other way round. The examples below use
`pyptr.fake()`, a scripted model, and show what a real one receives.

## Find and use skills

`pyptr.skills()` lists what is there. Three skills come with pyptr:

```python
import pyptr
from pyptr import peter

for skill in pyptr.skills():
    print(skill["name"], "visible" if skill["visible"] else "by name only")
```

```text
high-performance-python visible
pyptr-orchestration by name only
shiny-python visible
```

| Skill | Helps with |
|---|---|
| `high-performance-python` | large tables and slow code: polars, DuckDB, PyArrow, NumPy, Numba, memory and parallel work; it compares times and results before and after |
| `shiny-python` | apps with `peter.app()`: layout, plots and keyboard access |
| `pyptr-orchestration` | sub-agents, teams, parallel work and decisions in code; it loads only by name, because work with many agents is your choice |

Peter chooses skills on its own. The prompt contains only the name and description of each, about a line, and Peter reads the
rest when the task calls for it. This way many skills cost little. When you know which one is needed, load it with the task:

```python no-run
peter("Speed up the permutation test.", skills="high-performance-python")
```

In the [chat](console.md), `$high-performance-python` anywhere in a message does the same, and `/skills` shows the list. A skill that is
not `visible` is out of Peter's list but loads when you name it.

pyptr looks in these folders. If two skills have the same name, the first one wins:

1. In the working folder, then in each folder above it up to the project: `.pyptr/skills`, `.agents/skills`, `.claude/skills` and
   `.codex/skills`.
2. The same four in your home folder, and the folders of the setting `skills.paths`.
3. Plugins, then the skills that come with pyptr.

Skills of a project count once you [trust it](#trust-and-precedence). [Discovery and MCP](../reference/discovery.md) has
`pyptr.skills()`, `pyptr.agents()` and `pyptr.plugins()` in full.

## Write a skill

A skill is a folder with a file `SKILL.md`: a description, then instructions in Markdown. Longer material goes into further files beside
it, which are read only when needed.

```python
from pathlib import Path

folder = Path(".pyptr/skills/plate-qc")
(folder / "references").mkdir(parents=True)
(folder / "SKILL.md").write_text("""\
---
name: plate-qc
description: Check wells. Use for plate-reader data.
---

1. Subtract the mean of the blank wells (type "blank") from every value.
2. Report wells below 0 or above 2.0 and leave them out. Do not replace them.
3. Use the thresholds in references/limits.md for the coefficient of variation.
""")
(folder / "references/limits.md").write_text("CV within triplicates: at most 15%.\n")

pyptr.trust()
model = pyptr.fake("Wells A1 and B1 are blanks.")
session = peter("Check today's plate.", model=model)
first = "".join(block.text for block in model.requests[0].messages[0].content)
print(next(line for line in first.splitlines() if "plate-qc" in line))
```

```text
- plate-qc: Check wells. Use for plate-reader data. [skill:plate-qc/SKILL.md]
```

That line is all the model knows before it reads the skill, so the description decides whether it does. Say what the skill
is for and when to use it, in the words of the task. In the body, write what a competent colleague from another lab would
not know. Leave out what the model can do anyway.

`skill:<name>/<path>` addresses the files, for Peter and for you:

```python
print(peter.read("skill:plate-qc/references/limits.md"))
```

```text
CV within triplicates: at most 15%.
```

| Field | Meaning |
|---|---|
| `name` | Lower-case letters, digits and `-`. Default: the name of the folder. |
| `description` | Required. The list shows about 160 characters of it. |
| `when_to_use` | Text added to the description. |
| `disable-model-invocation` | If `true`, Peter is not told about it, and you load it by name: for a procedure that Peter should not start alone. |

A skill gives instructions and no rights: `allowed-tools` from other agents has no effect, and code from a skill passes the same
[permission checks](security.md) as any other. A skill with an error does not stop anything; `pyptr.skills()` names the
file and the reason below its list. The descriptions share 1,500 tokens (setting `skills.budget`). Beyond that, the skills used longest
ago lose their descriptions and then their lines, and Peter finds them with `peter.search()`.

If a step must be exact, such as a normalization, put it into a [tool](extending.md#a-tool) and let the skill say when to use it.

## Skills and rules in a harness

A skill is advice. A [harness](harnesses.md) combines advice with rules that code enforces, for a kind of task that you run again
and again:

```python
qc = pyptr.tailor(
    peter,
    skills=["plate-qc"],
    rules={
        "never": [{"rule": "write(data/raw/**)", "why": "Raw plates stay as they are."}],
    },
)
model = pyptr.fake([
    {"name": "write", "args": {"path": "data/raw/plate1.csv", "content": ""}},
    "I kept the raw file and wrote nothing.",
])
session = qc("Clean plate 1.", model=model)
print(Path("data/raw/plate1.csv").exists())
print("Raw plates stay as they are." in model.requests[1].messages[-1].text)
```

```text
False
True
```

`qc` is called like `peter`. [`pyptr.coach()`](harnesses.md#coach-peter-on-your-task) goes one step further: it writes and revises such skills from runs of
your own task, and code decides whether a revision is kept.

## Project instructions

`AGENTS.md` holds what is true for the whole project: what the data are, units, conventions, which files not to touch. Peter reads it
at the start of each session, so keep it to a page and put procedures into skills.

```python
Path("AGENTS.md").write_text("""\
Optical densities are blank-corrected unless a column is called od_raw.
Report effect sizes with 95% confidence intervals.
""")
model = pyptr.fake("Noted.")
session = peter("Compare the two media.", model=model)
blocks = model.requests[0].messages[0].content
print(next(block.text for block in blocks if "AGENTS.md" in block.text))
```

```text
<project_instructions path="AGENTS.md">
Optical densities are blank-corrected unless a column is called od_raw.
Report effect sizes with 95% confidence intervals.
</project_instructions>
```

Your own habits go into `~/.pyptr/AGENTS.md`, which counts in every project. pyptr reads, from the project folder down to the working folder,
the first of `AGENTS.override.md`, `AGENTS.md` and `CLAUDE.md` in each, then `CLAUDE.local.md`, and `.pyptr/PETER.md` for what only
Peter should know. A later file wins where two disagree. A line `@docs/units.md` includes that file. `pyptr.setup("project")`
starts a `PETER.md` for you.

Instructions guide the model but do not bind it. Where a rule must hold, use a
[permission rule or a policy](extending.md#a-policy).

### Change the system prompt

Instructions are enough for most work. Two more ways change the system prompt itself. `system=` adds text to the end of
the system prompt of one new session. A file `.pyptr/SYSTEM.md`, or `~/.pyptr/SYSTEM.md` for all projects, replaces the
text that pyptr ships:

```python
print(pyptr.prompt("Check the plate.", system="Answer in German.").split("# Tools")[0][-20:])
```

```text
Answer in German.
```

| You want | Use |
|---|---|
| facts and conventions of a project | `AGENTS.md` |
| the procedure of one kind of task | a [skill](#write-a-skill) |
| a peter for one repeated task | the note of a [harness](harnesses.md) |
| one instruction for one session | `system=` |
| another agent altogether | `SYSTEM.md` |

pyptr's own text tells the model how to use its helpers, so a `SYSTEM.md` has to say what it needs of that. In the file,
`{modes}` becomes the text about permissions and `{more}` the lines about sub-agents, decision models, apps and your own
helpers. `{names}` becomes what holds for the names in the namespace, and `{reader}` who reads the last message: both
differ for a sub-agent. Tools, project instructions and the permission check stay as they are. A project's file counts while you trust the
project, and a change to it ends that trust.

## Prompt templates

A template is a request with places to fill in, as a Markdown file in `.pyptr/prompts/` or, for all projects, `~/.pyptr/prompts/`. The name of the file
becomes a command of the chat. Two come with pyptr: `/explain` and `/review`.

```text
---
description: Compare two groups of a table
argument-hint: <table> <column> [test]
---
Compare the groups of $1 on $2 with ${3:-a Welch t-test}.
Show the data as points, not only bars, and state the sample sizes.
```

Saved as `.pyptr/prompts/compare.md`, this is `/compare wells od` or `/compare wells od 'a rank test'`:

| Placeholder | Becomes |
|---|---|
| `$1`, `$2` | an argument; quotation marks keep words together |
| `$ARGUMENTS` or `$@` | all of them |
| `${2:-default}` | an argument, or the default if there is none |
| `${@:2}` | all from the second on |

Filling in is plain replacement; nothing in the text is run. In code you need no templates: a Python function that
calls `peter()` does the same.

## Agent files

An agent file describes a specialist that Peter or you can start: instructions of its own, and often fewer tools and a stricter mode.
It works in its own context, so a long search does not fill the main session. Two come with pyptr: `explorer`, which looks around
without changing anything, and `reviewer`, which checks code and statistics.

```python
Path(".pyptr/agents").mkdir()
Path(".pyptr/agents/unit-checker.md").write_text("""\
---
name: unit-checker
description: Checks the units of a table and reports problems.
mode: plan
tools: read, python
max_turns: 8
---
Check that every numeric column has one plausible unit.
Name the rows that do not fit, and the unit that you suspect.
""")
pyptr.trust()

import pandas as pd

mice = pd.DataFrame({"id": [1, 2, 3], "weight": [21.4, 0.0221, 19.8]})
model = pyptr.fake("Row 2 is probably in kilograms: 0.0221 kg is 22.1 g.")
report = peter("Check the weights.", mice, agents="unit-checker", model=model)
print(report.text, report.mode)
```

```text
Row 2 is probably in kilograms: 0.0221 kg is 22.1 g. plan
```

Required are `name` and `description`; the text below is the instruction. Optional are `model`, `tools`, `skills`, `mode`, `max_turns`,
`thinking` and `returns`. The files go into `agents/` in any of the folders where [skills](#find-and-use-skills) are found. `pyptr.agents()` lists them, and
`pyptr.agent()` makes one in code. An agent never gets a looser mode than the session that starts it. [Teams](teams.md)
shows how several work together.

pyptr reads Claude Code's agent files too. It leaves out tools that it does not have and says so in `pyptr.agents()`.

## Package a plugin

A plugin is a folder that carries skills, templates, agents, MCP servers and Python code together. Make one when a second project
or a second person needs them. Every part is optional, but there must be one:

```text
lab/
├── plugin.json          name, version
├── skills/plate-qc/SKILL.md
├── prompts/compare.md   /compare
├── agents/unit-checker.md
├── extensions/tools.py  tools, hooks, policies and more
└── .mcp.json            MCP servers
```

This one has a skill and a [tool](extending.md#a-tool):

```python
import json
import shutil

plugin = Path("lab")
shutil.copytree(".pyptr/skills/plate-qc", plugin / "skills/plate-qc")
(plugin / "extensions").mkdir()
(plugin / "plugin.json").write_text(json.dumps({"name": "lab", "version": "0.1.0"}))
(plugin / "extensions/tools.py").write_text('''\
import pyptr


@pyptr.tool(readonly=True)
def cells_per_ml(od: float, dilution: float = 1) -> str:
    """Estimate the cell density of a culture from its OD600, with our calibration."""
    return f"{od * dilution * 8e8:.1e} cells per mL"
''')

model = pyptr.fake([
    {"name": "cells_per_ml", "args": {"od": 0.45, "dilution": 10}},
    "About 3.6 billion cells per mL.",
])
peter("How dense is the culture? OD 0.45 at 1:10.", model=model, plugins=["./lab"])
print(model.requests[1].messages[-1].text)
[(row["name"], row["version"], row["state"]) for row in pyptr.plugins()]
```

```text
3.6e+09 cells per mL
[('lab', '0.1.0', 'loaded')]
```

A plugin is used when

- it lies in `.pyptr/plugins/` of a trusted project, or in `~/.pyptr/plugins/` for all your projects;
- it is named in `plugins=` or in the setting `plugins`, as a path, or as the name of a plugin that you have installed in Claude Code. A path in
  `plugins=` counts from the working folder, one in the setting from the project folder;
- it is an installed Python package with an entry point. This is the form to publish: `pip install` brings the plugin with its
  dependencies, and pins its version like that of any other package.

```toml
[project.entry-points."pyptr.plugins"]
labtools = "labtools"
```

Here the plugin is the package itself: importing it runs its decorators, and its folders `skills/`, `agents/` and `prompts/` are
found. `labtools = "labtools.peter:register"` calls that function instead, so that nothing is registered for people who
only import the package.

A single Python file is a plugin too. `pyptr.config(plugins=["-labtools"], scope="user")` turns one off, also an installed package. One that is
loaded already is taken back at the next call; an installed package stays until Python ends.

`pyptr.plugins()` lists all of them with what they registered, without running any code of theirs. Code is loaded when the
first session starts. A changed folder or file is loaded again at the next call; a changed package needs a new Python process. If the code fails, everything it had registered is taken back,
the state is `failed` with the error, and everything else goes on.

In `plugin.json` and `.mcp.json`, `${PYPTR_PLUGIN_ROOT}` stands for the folder of the plugin, for example in the command of an MCP
server, and `"pyptr": {"api": ">= 1.0, < 2"}` in `plugin.json` names the versions of the plugin interface that it works with. Commands of a
plugin for Claude Code (`commands/`) appear with its name, as `/lab:fix`. Its hooks are not used, because they are
written for another program.

## Share through Git

The first session puts a `.gitignore` into `.pyptr/` that leaves everything there out of Git, because the recorded sessions
are there too. pyptr writes it again when it is missing or empty, and leaves your own lines alone. `pyptr.setup("project")` opens it for `PETER.md`, `skills/` and `agents/`. For the rest, add lines to
`.pyptr/.gitignore`:

```text
!prompts/
!prompts/**
!plugins/
!plugins/**
!mcp.json
```

`AGENTS.md` and folders such as `.agents/skills` are outside `.pyptr/` and need nothing.

## Trust and precedence

Skills and instructions tell the model what to do, and plugins run code. A repository that you clone could contain either, so pyptr
uses nothing from a project until you have looked at it and called `pyptr.trust()`. Until then, `pyptr.skills()`, `pyptr.agents()` and
`pyptr.plugins()` show what is there, marked as untrusted:

```python
pyptr.trust(revoke=True)
[skill["source"] for skill in pyptr.skills() if skill["name"] == "plate-qc"]
```

```text
['project (untrusted)']
```

```python
pyptr.trust()
[skill["source"] for skill in pyptr.skills() if skill["name"] == "plate-qc"]
```

```text
['project']
```

A changed agent file or plugin in `.pyptr/` ends trust, also when you changed it yourself. A changed skill, template or `AGENTS.md` does not,
nor does an agent file in another folder. A plugin that the project's settings name in another folder of the project ends trust when its code
(`extensions/*.py` or the one file), `plugin.json`, `.mcp.json` or another file that `mcpServers` in `plugin.json` names changes. pyptr names the file at the next call and uses nothing from the project until you have
called `pyptr.trust()` again. [Configuration](configuration.md#trust-a-project) has the full list.

Where names collide, the nearer one wins: the project before your home folder, that before plugins, and those before what
comes with pyptr. A plugin never replaces something that you have registered yourself.

## Limits

- Whether Peter reads a skill or follows it is up to the model. Ask for it with `skills=` when it matters, and use a rule, a
  policy or a tool where it has to be exact.
- A plugin's Python code runs with your rights, like any package that you install. pyptr does not review it and the permission check does not
  hold it back. Trust is your decision about its author.
- When a plugin changes or fails, its tools, hooks and commands are taken back. [Describers and undo
  copiers](extending.md#describe-your-own-objects) that it added stay until Python ends.
- In templates an apostrophe opens a quotation, as in a shell: `/explain why doesn't it merge` loses it. Put such text into double
  quotation marks.
- pyptr has no command that downloads skills or plugins. Use Git, or `pip` for packages.
