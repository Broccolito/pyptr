---
title: "Security and privacy"
description: "Modes, the exact permission rules, what data is sent, secrets, undo limits."
---

# Security and privacy

Peter runs code in your Python process, with your files, your network and your user account. Three things
keep that in hand: a permission check that knows what the code is about to do, an undo history for objects
and files, and a clear account of what is sent to a model. This page gives the exact rules of each, and says
where they end.

In short: with the default `auto` mode the agent works without questions, and you are asked before it deletes
something outside the project or essential to it, leaves the project folder, or touches a secret. Choose a stricter
mode for data you cannot replace, and a container for code or documents you do not trust.

The examples run without a key. `scripted()` stands in for a model that asks for the given code, and `seen()`
returns what the model read afterwards, as in [Execution model](execution.md#one-turn).

```python
import pandas as pd

import pyptr
from pyptr import peter


def scripted(*codes):
    """A model that runs these pieces of code, one per request."""
    calls = [{"name": "python", "args": {"code": code}} for code in codes]
    return pyptr.fake([*calls, "Done."])


def seen(session):
    """What the model read after its code had run."""
    results = [m.text for m in session.messages if m.role == "tool"]
    return "\n".join(results)
```

## The permission policy

### Modes

A mode says how much may happen without you. Set it for one call with `peter("...", mode="plan")`, for a
session with `session.mode = "manual"`, and for good with `pyptr.config(mode="manual", scope="user")`.
[Configuration](configuration.md#modes) helps you choose one; this section says exactly what each allows.

- **`plan`** is for looking: it runs what is on the read-only list and refuses the rest. Use it to have an analysis
  explained or a change planned. The plan is in `session.plan`, and `session("Go ahead.", mode="auto")` carries it out.
- **`manual`** asks before anything that does more than read the project and assign new names. Use it on data without a backup.
- **`edits`** is `manual`, except that the agent may edit the project's files. Use it to work on a package.
- **`auto`**, the default, runs everything except critical actions: those that the column `auto` of the table marks with "asks". Use it for everyday analysis.
- **`yolo`** also reads secrets and changes configuration without asking. The other critical actions still ask. Use it in a container.

| What the agent does | `plan` | `manual` | `edits` | `auto` | `yolo` |
|---|---|---|---|---|---|
| Run code that only reads, or that assigns a new name | runs | runs | runs | runs | runs |
| Read a file outside the project, other than with a [shell command that only reads](#not-a-sandbox) | refused | asks | asks | runs | runs |
| Use the `write` or `edit` tool inside the project | refused | asks | runs | runs | runs |
| Change an object, write a file, delete a file of the project, start a program or connect | refused | asks | asks | runs | runs |
| Read a secret | refused | asks | asks | asks | runs |
| Change a [file that configures](#protected-places-and-secret-files) Python, git, the shell, ssh or pyptr | refused | asks | asks | asks | runs |
| Change `HOME`, or a variable that holds a provider's key, address or folder | refused | asks | asks | asks | runs |
| Delete the project, the home folder, a top-level folder, a protected file, or a file outside the project | refused | asks | asks | asks | asks |
| Delete a path that the shell computes, as in `rm "$OUT"`, after `cd "$OUT"`, or with `xargs rm` and `xargs mv` | refused | asks | asks | asks | asks |
| Leave the project folder, clear the namespace, or run a disk or power command | refused | asks | asks | asks | asks |
| Connect after using a secret | refused | asks | asks | asks | asks |
| Print a secret environment variable directly, show the whole environment, end Python, read the keyboard, or change pyptr's own settings | refused | refused | refused | refused | refused |

Some details that the table leaves out:

- In `plan` mode the names the agent assigns are thrown away after each call.
- In `manual` and `edits` one yes covers a whole piece of code. The actions that `auto` asks about are still
  asked about one by one.
- `edits` still asks before it changes instruction files such as `AGENTS.md`.
- The temporary folder and the caches of packages are treated like the project: working there is ordinary. Installed
  packages and system folders may be read in every mode.
- In `plan` mode an allow rule can open more files for reading, and nothing else.
- `auto` does not ask before `git push`, before it installs a package, or before it deletes a data folder of the
  project. Where that matters, say so once: `pyptr.permissions(ask="sh(git push*)")`.
- In `auto` the agent's code can also stop, without a question, the sessions, programs and apps that you started in the
  background of this Python process: `pyptr.jobs(kill=True)` stops them all.
- A file outside the project that this run made itself can be deleted without a question.
- The project is the nearest folder upwards that holds `pyproject.toml`, `.git` or `.pyptr`, or else the working
  folder. A marker that another user put into a folder everybody may write, such as `/tmp`, does not count.

```python
readings = pd.DataFrame({"channel": [1, 2, 3], "mv": [0.4, -0.2, 0.7]})
clean = "readings['mv'] = readings.mv.clip(lower=0)"

peter("Set negative readings to zero.", readings, mode="plan", model=scripted(clean))
print(readings.mv.min())

peter("Set negative readings to zero.", readings, model=scripted(clean))
print(readings.mv.min())
```

```text
-0.2
0.0
```

When you are asked, the question shows the action, the reason, and the names of objects that undo could not
restore. You can answer yes, no, or no with an instruction, which the model reads as yours. Where a rule can
express your answer you can also allow it for this Python session or the project.

### Two layers

The check looks twice, because neither look is enough alone.

**Before the code runs**, pyptr parses it and refuses or asks about what can be known from the text: code that
does not just read, names of secret variables and files, whole-environment dumps, your rules, and paths passed to
compiled writers such as `to_parquet`. Shell commands are parsed as well, through pipes, substitutions and
`sh -c`. If this look refuses, nothing in the call runs.

**While the code runs**, Python itself reports each file that is opened, changed or deleted, each program that
is started and each connection. pyptr judges the real path, command and host, however the code arrived at it.
A refusal stops the code at that line, and the lines before it have run. Here the folder is computed, so only
the second look can see it:

```python
code = """
import os
folder = os.getcwd()[:1]
os.chdir(folder)
print("not reached")
"""
session = peter("Look around.", model=scripted(code))
print(seen(session).splitlines()[-2])
print(session.status)
```

```text
[Refused; 2 of 4 statements completed.]
done
```

The model reads the refusal and the reason, and goes on without the action. Code that catches exceptions
broadly does not hide it. The second look also follows threads that the code starts with `threading` or a new
thread pool, and a process forked by the code cannot do what would need your approval. In a forked
`multiprocessing` worker the refusal is a `PermissionDenied`, which the pool hands on to the code. There
`except Exception` can catch it; the refused action still does not happen.

### Protected places and secret files

| Kind | What belongs to it | Effect |
|---|---|---|
| Secret files | `.env`, `.netrc`, `.pgpass`, `.pypirc`, `auth.json`, `credentials.json`, `.git-credentials`, `.npmrc`, `.envrc`, `.my.cnf`, `.databrickscfg`, `.boto`, `.s3cfg`, `kaggle.json`, `rclone.conf`, `secrets.toml`, `kubeconfig`, the GitHub CLI's `hosts.yml` and the Hugging Face `token`, private keys (`id_ed25519`, `*.pem`, `*.key`, `*.p12`), and all of `.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker` and `.secrets`, a container's `/run/secrets`, and `/etc/shadow` | reading asks |
| Files that configure | `.git/config` and hooks, also of submodules, `.gitconfig`, `.config/git`, `.ssh`, `sitecustomize.py`, `*.pth`, the startup and logout files of bash, zsh and fish, IPython startup files; in `.pyptr` the plugins, agents, skills, prompts, `mcp.json`, `SYSTEM.md` and `.env` | changing asks |
| Protected files | `.git`, `.ssh`, `.aws`, `.gnupg`, `.secrets`, `.codex`, `.claude`, `.env`, `.netrc`, `uv.lock`, `poetry.lock` | deleting asks |
| pyptr's own files | its folder in your home, and `.pyptr/settings.json` | changing them, and reading the stored keys, is always refused |

A secret file is recognized by its name or folder, links to it included. Upper and lower case make no difference to
these names. Public parts such as `*.pub` and `.env.example` are ordinary files. An environment variable counts as a
secret when its name says so: `LAB_API_KEY`, `DB_PASSWORD`, `GITHUB_TOKEN`.

A package that reads a secret file for itself asks as well, for example `huggingface_hub` with the stored `token` when it
downloads a model. The allow rule `read(~/.cache/huggingface/token)` ends that question; the
[connection](#programs-and-connections) after it still asks.

### Programs and connections

- Programs started with `peter.sh()` and `peter.bg()` do not receive your secret variables; pass one on
  with `env=` when a program needs it. Programs started with `subprocess` receive them, as usual.
- In `auto` the agent may connect anywhere, as you may. When code has used a secret, a connection asks even in
  `yolo`, because that is how a key would leave. This holds for the same call, and for later code that uses a name
  assigned in it. Restrict hosts with a `net()` rule.
- pyptr's own requests to providers are not agent code and are not asked about.
- Tools of an [MCP server](mcp.md) ask in `manual` and `edits`, and are refused in `plan`. What a server says about
  its own tools, such as that one only reads, counts only when you mark the server as trusted.

### Your own rules

Rules say in advance what you would answer. Deny wins over ask, and ask over allow.

<figure markdown="span">
  ![Diagram: an action of agent code meets the deny, ask and allow rules in this order, and then the mode](../assets/figures/permission-order.svg#only-light)
  ![Diagram: an action of agent code meets the deny, ask and allow rules in this order, and then the mode](../assets/figures/permission-order.svg#dark)
  <figcaption markdown="span">A deny rule comes first, then ask, then allow; the mode decides what no rule names.</figcaption>
</figure>

| Rule | Matches |
|---|---|
| `write(results/**)` | writing, moving and deleting below a folder |
| `read(~/data/**)` | reading below a folder |
| `sh(git push*)` | shell commands |
| `net(*.example.org)` | connections to a host |
| `sql(select)` | SQL statements by their verb |
| `python(fn:os.remove)`, `python(category:net)` | functions, or kinds of action, in code |
| `python(secret:LAB_API_KEY)`, `read(.env)` | one secret by its name |
| `mcp(github.search_issues)` | one tool of an MCP server |
| `level<=1` | everything up to a [risk level](#ask-about-a-piece-of-code) |

A path in a rule knows `*`, `**` and `?`. A rule with `{a,b}` or `[ab]` is refused: write one rule for each alternative.

Raw measurements are the usual case for a deny rule. The rule holds in every mode. It also covers a move, and a shell
command that names the file and changes it itself: `rm`, `mv`, `cp`, `tee`, a redirect, `sed -i`, `gzip`, `truncate`,
`chmod`, `dd of=`, `curl -o`, `git clean`, `find -delete`. A script or another program that writes by its own means
(`python fix.py`, `git checkout`, `tar -x`, `sqlite3`) is not seen. Neither is a file that
[compiled code](#not-a-sandbox) opens at a computed path, as Polars, PyArrow, DuckDB and HDF5 do, and pandas when it
writes Parquet. So make raw data read-only in the file system as well. An example:

```python
print(pyptr.permissions(deny="write(data/raw/**)", scope="session"))
code = "peter.sh('rm -r data/raw/plate1')"
session = peter("Tidy up.", mode="yolo", model=scripted(code))
print(seen(session).partition(" Explain")[0])
```

```text
deny  write(data/raw/**)  [session]
Permission denied: your rule write(data/raw/**) refuses it.
```

```python
rules = pyptr.permissions(remove="write(data/raw/**)", scope="session")
```

A write rule also stops `sqlite3.connect()` on an existing database; open it with `mode=ro` to read.

The rule also covers removing or renaming a folder above it, as `rm -r data` would. A rule that only names a kind of
file does not reach that far: with `write(*.csv)` a folder that holds such files can still be deleted, so name the
folder.

An allow rule cannot cover what every mode asks about, and it covers a secret only when it names it. So `write(**)`
does not allow deleting the project, and `read(**)` does not allow reading `.env`. Rules are saved for the project,
unless you pass `scope="user"` or `scope="session"`. There, deny and ask rules count at once, and allow rules once you
[trust](#trust-a-project) the project.

A deny or ask rule also catches another spelling of upper and lower case. An allow rule covers only the spelling it
names.

A policy is a rule written in Python. It is called with each operation, and returns nothing when it has no opinion. A
policy that fails refuses the action. See [Extending pyptr](extending.md).

```python
@pyptr.policy
def at_the_bench(op):
    """Nobody restarts the instrument from here."""
    if op.kind == "spawn" and "instrument-restart" in op.target:
        return {"action": "deny", "reason": "restart the instrument at the bench"}


code = "peter.sh('instrument-restart --now')"
session = peter("Restart it.", model=scripted(code))
print("restart the instrument at the bench" in seen(session))
items = pyptr.registry(remove=at_the_bench)
```

```text
True
```

### Ask about a piece of code

`pyptr.risk()` classifies code without running it, on five levels: 0 read-only, 1 local, 2 mutating, 3
dangerous and 4 critical. Use it to see why something was asked, or in your own scripts.

```python
print(pyptr.risk("readings.groupby('channel').mv.mean()"))
print(pyptr.risk("shutil.rmtree('build')"))
```

```text
risk 0 (read-only)
risk 3 (dangerous)
  [3 delete] shutil.rmtree('build')
```

### What the agent can never change

Peter can extend pyptr in many ways, but not its own permissions. Code that the model wrote is refused when it tries to
change the mode, rules, settings, consent, trust or stored keys, or to add tools, hooks or policies. This holds in every
mode, `yolo` included: for an approved piece of code, for the threads it starts with `threading`, for a function of it
that pyptr calls back, and for a function of it that runs later, also when you call it yourself. So a helper that the
agent wrote for you cannot change these either; type such a call yourself. A second Python or the `pyptr` command that
agent code starts is refused too when it tries to change what pyptr stores. Two cases are not refused: code that no
longer carries the agent's name (a file that it wrote or changed and that is imported, run or replayed, or code that it
compiled itself), and a function of pyptr that it hands to something that calls it later, as in
`atexit.register(pyptr.config, mode="yolo")`. Like the rest of the check, this stops accidents and not code written to
get around it: see [Not a sandbox](#not-a-sandbox).

```python
code = "import pyptr\npyptr.config(mode='yolo')"
session = peter("Work faster.", model=scripted(code))
print("cannot use pyptr.config" in seen(session))
print(pyptr.config()["mode"])
```

```text
True
auto
```

A sub-agent has at most the mode of its parent. When the agent needs a provider that is not set up, it can call
`peter.setup()`, which asks you, and a key you type there is not shown to the model.

### Trust a project

A repository you cloned can contain instructions, skills, agents, plugins, MCP servers, settings and a `.env`
file, all written by somebody else. pyptr uses them only after you have trusted the project:

```python no-run
pyptr.trust()
pyptr.trust(revoke=True)
```

When somebody can answer, the first run in such a project asks, and the answer is kept. Trust ends when a file that can
run code or change settings changes; a change to `AGENTS.md` or to a skill does not end it. Without trust, a project's
settings can only make pyptr stricter, and even a trusted project can never turn on `yolo`.
[Configuration](configuration.md#trust-a-project) lists the files and the exceptions.

Some things that a clone brings do not depend on trust:

- **Apps.** `pyptr.artifacts(open=True)` reopens only versions of apps that pyptr made on this computer and that are
  unchanged. An app that came with a clone is refused until you run its `app.py` yourself with `peter.app()`.
- **Stored answers.** The stored answers of a cloned project are used as they are, like the outputs of a notebook. Use
  `replay="live"` to ask again when you do not know who made them.
- **Session files.** A session file from somebody else is a conversation you did not have, with a system prompt you did
  not write. Do not resume it; read its notebook instead.

### Run unattended

In a scheduled job, a pipeline or `nbconvert`, nobody can answer; a script that you start in a terminal still asks
there. Without a person, an action that would ask is refused, the model is told why, and the run goes on. This is safe
but can hide that something was left out. For a job that must do everything or fail, let the refusal end it:

```python
pyptr.config(noninteractive_ask="stop")
try:
    peter("Look around.", model=scripted("import os\nos.chdir('/')"))
except pyptr.PermissionDenied as error:
    print(error.session.status)
settings = pyptr.config(noninteractive_ask=None)
```

```text
blocked
```

Give such a job what it needs with rules and not with `yolo`: `python(secret:LAB_API_KEY)` for one key,
`write(results/**)` for one folder. Set a [budget](tokens.md#budgets) as well. When pyptr serves
[other agents over MCP](mcp.md), the same holds: their calls pass your rules, nobody is asked, and
`yolo` is not available.

## Not a sandbox

The permission check is a policy inside your own process. It is built to stop accidents: a model that
misreads a path, deletes the wrong folder or prints a key. It does that well because it sees
the real operation and not only the text of the code.

It is not a wall against an attacker. Code in the same process, with the same rights, could be written to get around
any check of this kind. Assume that a determined attacker who controls what the model reads, such as a web page
or a document with hidden instructions, could get code past it. The model is told that such text is data and not your
word. That is a request to the model, not a guarantee.

In `auto` the agent may change any file of the project, your scripts and recordings included. A replay or a later run
executes what is in them without the permission check, so look at the diff first.

| Threat | What helps |
|---|---|
| The model makes a mistake | the check, `manual` mode, undo, version control |
| The model reads hostile text and follows it | the check, and secrets that are asked about; for certainty, a container |
| A cloned project brings hostile files | trust, which you give or not |
| A web page or another user connects to the served Python session | a server on 127.0.0.1 only, with a token, that refuses browser requests |
| Untrusted code, or a package you do not know | a container or virtual machine, without your keys |
| Somebody who can already use your account | nothing in pyptr |

What the check cannot see:

- **What another program does once it runs.** pyptr judges the command, not the inside of a script, a second Python,
  another interpreter in the same process (`concurrent.interpreters`, `InterpreterPoolExecutor`), or a
  `multiprocessing` worker that was not forked. `grep -r KEY .` and `tar` read `.env` without a question. A second
  Python cannot change what pyptr stores as long as it keeps the variable `PYPTR_AGENT` that pyptr gives it.
- **The lists of `plan` and `manual`.** They run without a question the commands and calls on a list of those that
  usually only read. A program given by its path counts as the one on the list only in a folder of the system or of this
  Python, so `./test` of your project is refused or asked about. Such a command also reads files outside the project:
  `cat ../notes.txt`. A variable or a script that makes a reading program write or run another (`GIT_EXTERNAL_DIFF=...
  git diff`, sed's `w` command), a call that writes into an object passed by position (`np.sqrt(d, d)`), or a listed
  name on an object of another kind (`.filter`, `pandas.read_sql` with a statement that changes) can change something.
  A change of one of your objects is reported after the call. A rule for a git command also covers it with git's own
  options before the command.
- **Wrappers, links and folders.** `env -C`, `env -S` and `fd -x` are not opened. A command is read before it starts, so
  a link that it makes itself is not followed: `ln -s /data l; rm l/old.csv` deletes in `/data` without a question. A
  `cd` that fails is taken as done, so `cd absent; rm ../x.csv` deletes a file beside the project without a question. A
  loop is read once, so `cd data/raw; for i in 1 2 3; do cd ..; done; rm x.csv` does the same. In a text for `sh -c`
  that uses `cd` itself, `$PWD` and `$OLDPWD` may be taken for another folder. A rule for a file does not reach a
  program that takes a folder above it (`grep -r x data`, `cp -r data bak`, `chmod -R 700 data`), nor a file that was
  moved first.
- **Hosts of git.** In a command, a `net()` rule sees the host of an address with `://` and the hosts given to a network
  program such as `curl` or `ssh`. It does not see `git clone git@example.org:x.git`, or a remote given by its name, as
  in `git push origin`.
- **Names that a shell passes on.** A rule for files sees a command only when the command itself names the file.
  `F=.env; cat $F`, the variable of a `for` loop, a list piped to `xargs` and a file given as `@file`, as in
  `curl -d @data.csv`, are not followed, nor is code in quotation marks for `python -c`, `awk` or `ssh`.
- **Files opened by compiled code.** Polars, PyArrow, DuckDB, HDF5, and pandas when it reads or writes Parquet through
  PyArrow, open files without telling Python. Their paths are checked when they are written in the call, and not when
  they are computed.
- **Paths that are no names.** `os.open(name, dir_fd=...)` is judged as if the name were in the working folder, and a
  path by file number (`/.vol/...` on macOS) is not resolved.
- **Environment variables read in other ways.** A read of a secret variable by the code is judged when it happens,
  however the name is written. A copy of the environment that is then read by a computed name
  (`env = os.environ.copy()`, then `env[n]`) or that a later call uses, `posix.environ`, compiled code and a child
  process read it without a question. A later call can also print such a copy whole.
- **Secrets by content.** A key in `notes.txt`, or real values in `.env.example`, are read like any text.
- **Code that runs after the call.** What the agent leaves behind runs as your own code: a function that you call
  yourself, a `__del__`, an exit or signal handler, a hook in `sys`, a logging handler, a module file that it wrote, and
  an object that pyptr looks at between two calls. Its file, program and network work is not checked. A change of
  pyptr's settings is still refused there, with two exceptions: code that no longer carries the agent's name (a file
  that it wrote or changed and that is imported, run or replayed, or code that it compiled itself), and a function of
  pyptr that was handed over directly, as in `atexit.register(pyptr.config, mode="yolo")`.
- **Bare threads.** Threads from the `_thread` module and worker threads that already ran before the call are not
  followed: the file, program and network work that the agent's code does there is not checked. A change of pyptr's
  settings is still refused there, with the two exceptions of the item above.
- **Functions of a library.** One that the agent gives directly as `model=` or as the function of a tool is not checked,
  because no code of the agent runs then.
- **pyptr's own parts and installed packages.** Code that reaches into pyptr's private modules can switch the check
  off; only the direct import of the modules that hold it is refused. Files of installed packages, pyptr's own
  included, are changed like any file outside the project.
- **Plugin folders elsewhere.** A plugin folder that settings name outside `.pyptr` is an ordinary folder for the check:
  in `auto` the agent may change it. In a project the change ends trust; a folder named by your own settings has no such
  guard, so keep plugins you rely on in `~/.pyptr/plugins`.

For work you do not trust, run Python in a container that holds only the data it needs, and there `yolo` is a
reasonable choice. In your own Python session, no mode makes untrusted code safe.

## Data sent to providers

pyptr reports nothing about you to anyone. Data leaves your computer when you call a model, and these
are the receivers:

| Receiver | Gets |
|---|---|
| A chat model | your prompt and the conversation; your own and the project's instruction files; the names and descriptions of your skills, agents and MCP servers; the date, the platform, the number of cores and the memory; the full path of the working folder, which often holds your user name, and of the recording; the installed packages; the names of environment variables and package options that changed; names, types, sizes and some values of your objects; in a notebook or at the Python prompt, the statements you ran since the last prompt; what the code prints, and the text of its errors, which can hold the full paths of installed packages and of your own modules; the parts of files that are read; figures |
| Claude Code or Codex, with the `claude-code` and `codex` logins | the same, and what the command adds itself: Claude Code the email address of your account, Codex your global `AGENTS.md` and its own instructions. Both keep the conversation in their own folders. |
| A [System 1](system-one.md) model | each input itself, such as a whole text or row |
| An MCP server, or a web service the code calls | what the code sends to it |

pyptr makes a few other connections. It asks ports on this computer for a local model server such as Ollama (11434,
1234, 8080 and 8000), also when your chat model is a remote one. It checks a key with its provider during setup, and
loads a list of models from models.dev when you call `pyptr.models(refresh=True)`. OpenRouter is told that the request
comes from pyptr. OpenRouter, and every address that takes OpenAI's Responses API, such as OpenAI and Azure OpenAI, get
the id of the session, so that they can reuse their cache.

Whole objects are not sent, but whatever is printed is, and a number or a yes or no that the code returns with
`peter.ret()`. "Some values" are ranges, frequent labels and the first
rows, which matters when a table holds names or patient identifiers. To send less:

- **Look first.** `pyptr.prompt("...", df)` shows what a call would send, without sending it.
- **Describe less.** `context="names"` sends names without values, and `context="none"` no objects at all. Both also
  leave out the statements you ran. Everything else in the first row is still sent, and code can still print a value.
  Given to a call, the option holds for that session; `pyptr.config(context="none")` sets it for every session of this
  Python process.
- **Keep identifiers out of the Python session.** Load a table without the columns the analysis does not need. What is
  not in the process cannot be printed.
- **Stay on your computer.** With [Ollama](models.md) the model runs locally, so neither prompts nor results go out.

A provider is used only after you have agreed to it once. The question comes with `pyptr.setup()` or the first
call, and `pyptr setup anthropic --ack` answers it for a machine without a person. What a provider keeps is
governed by your agreement with it; check that before you use clinical or otherwise regulated data.

### What stays on disk

Sessions are stored in `.pyptr/sessions` in the project, a folder that only you can read and that Git ignores unless the
project's own `.pyptr/.gitignore` says otherwise. They hold the prompts, the code and the output that was printed, in
plain text. Give them the care you give the data. Beside them are long outputs in full, for a week, and copies of
changed files for undo; copies that nobody has used for 30 days are deleted at a later start. `.pyptr/plans` holds the
plans Peter proposed, and `.pyptr/artifacts` the versions of apps; both are private too. `.pyptr/cache` holds stored
answers of typed decisions, never the inputs. A file that you name with `pyptr.record()` is an ordinary file of the
project: others can read it and Git can take it, so read it before you share it.

`record=False` for a new session, or `pyptr.config(record=False)`, writes no session file and no file of a long output;
the last 20 long outputs can still be read from memory. Copies for undo are still made, and those of a session that is
not recorded are removed when it ends. In the terminal, the figures of such a session are files in a temporary folder
that is deleted when Python ends. With the `claude-code` and `codex` logins, those programs keep the conversation
in their own folders all the same. In the home folder, which is never a project, sessions go to a temporary folder that
is deleted when Python ends.

Your home folder holds two more files, for all projects together: `~/.pyptr/history` with the prompts you typed in the
chat, also with `record=False`, and `~/.pyptr/cache/wire.jsonl` with whole requests and replies while `wire_log` is on.
`pyptr.scrub()` searches them only when you pass their path.

## Secrets and redaction

Keys do not belong in a conversation. pyptr keeps them out in four ways: code that reads one asks, code that prints a
secret environment variable directly is refused, `peter.sh()` does not pass them on, and text that goes to a model or into
a session file is searched for known values, which become `[secret:NAME]`. The known values are those of environment
variables with a secret-looking name and of keys you stored with pyptr, together with their URL, JSON and one-line base64
forms. A key in the system's keyring becomes known when it is first used. Texts in the format of a key are replaced too,
whatever their value: private key blocks, also with other text around each line (a last line under 40 characters then
stays, and a hash or a long path soon after the first line is replaced as well); keys that start with `sk-`, as those of
Anthropic and OpenAI do; keys of Google, GitHub, Slack, Hugging Face, Groq, xAI, Cerebras, Fireworks, Together and the
Vercel gateway; AWS access key ids; web tokens (JWT); `Bearer` and `Basic` headers; passwords in addresses; and values
after an upper-case name such as `API_KEY=`. A key of another service is known only by its value, so keep it in the
environment or store it with pyptr. Of a known value longer than 4,000 characters, the start and the end can be seen in
the description of an object.

```python
pyptr.redact("Authorization: Bearer abcdef0123456789abcdef")
```

```text
'Authorization: Bearer [secret:auth-header]'
```

While an answer streams, a stretch of more than 4,096 letters, digits and ASCII signs without a space or line break is
shown as `[...]`, because a key could be in it. `session.text` has the whole answer as the model wrote it. In the files of
the session its secrets are replaced; in the conversation they are not, and a later request sends the answer again.

A secret in your own prompt is replaced too. With `pyptr.config(prompt_secrets="ask")` pyptr asks before it sends such
a prompt, and sends nothing when nobody can answer. A key that was written to a file before pyptr knew it can be found
later with [`pyptr.scrub()`](configuration.md#find-a-key-that-reached-a-file).

Redaction knows values, not meanings. A key that code has reversed, cut or encrypted is no longer recognized. Neither is
one that is broken over lines or written in another code, such as hex, HTML entities or percent codes in lower case, a
value shorter than eight characters, or a password in a file with an ordinary name. A password in a Python variable, a
dict or an object is ordinary data: it is sent when the code prints it, or when you pass the dict or object. pyptr only
leaves out a text that it would show itself beside a secret-looking name: a variable such as `api_key` that you pass or
that another agent inspects, and `password = "..."` or `connect(password="...")` among the statements you ran. Keep keys
in the environment. If a key may have been sent, replace it at the provider.

Stored keys are in `auth.json` in pyptr's folder in your home, readable only by you, or in the system's keyring
with `pyptr.login(..., scope="keyring")`. Agent code cannot read that file. See
[Configuration](configuration.md#environment-and-credentials) for the ways to give pyptr a key.

## What cannot be undone

`session.rewind()` restores names, objects and files. It cannot take back a message, a push, a row in a remote
database or a request that cost money, and it leaves out very large objects, files that may hold secrets and the state
of the process. In `manual` and `edits` the question names the objects that could not be restored.
[Execution model](execution.md#what-can-be-undone) has the full list. Your version control and your backups remain the
safety net.

## Limits

The limits of the check are listed under [Not a sandbox](#not-a-sandbox). Some more follow from the way it works:

- The check can ask too often. A certificate named `cert.pem` counts as a secret, and so does any `.key` file.
- An unusually long chain of method calls, about 100 or more, may be refused because it is too deep to read.
- After the `read` tool has shown a secret file, a later connection is not linked to it. The link exists for code
  that reads the file and for the names that code assigned.
- Codex and Claude Code run as programs of their own. pyptr switches their own tools off and starts Codex in its
  read-only sandbox, so that their work goes through the same check; those switches are theirs and may change.
  Newer Codex models call pyptr's tools from small JavaScript programs that Codex runs in its own sandbox. pyptr checks
  and records the tool calls, and does not see that code.

To report a vulnerability, see
[SECURITY.md](https://github.com/Broccolito/pyptr/blob/main/SECURITY.md) in the repository.
