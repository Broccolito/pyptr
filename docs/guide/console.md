---
title: "Console"
description: "Chat in the terminal, steer a running answer and approve changes."
---

# Console

`peter()` without a prompt opens a chat in the terminal, on the objects of your Python session. You ask in
ordinary words, run your own lines of Python between the prompts, and go on typing while the agent works.
What the agent makes is a Python object that you still have when you leave the chat.

A chat suits work whose next step depends on the last result: a first look at a table, a fit that needs a
second try, a figure that you adjust in words. For a fixed task, `peter("...")` in a script says the same in
one line and can be run again.

## Open the chat

```python no-run
from pyptr import peter

session = peter()
```

The chat uses the names of the place where you call it, and the configured model. `peter()` takes the
options of any other call, so `peter(model="opus", mode="plan")` opens a chat with that model and mode.
Without a model that is ready, the chat opens the [setup](models.md) first. Leaving with `/exit` returns the
session, or `None` when you sent no prompt.

An existing session opens with `session()`, and the conversation goes on. From a shell, the command
[`pyptr`](../reference/cli.md) opens the same chat with an empty namespace, in which the agent loads the data
itself; its objects end with the command.

To try the chat without a key, give it a scripted model. These are six doses of a compound and the percentage
of cells that survived, and a script that holds what a model would reply:

```python
import numpy as np
import pandas as pd
import pyptr
from pyptr import peter

cells = pd.DataFrame({
    "dose": [0.1, 0.3, 1, 3, 10, 30],
    "viability": [98, 95, 84, 62, 33, 14],
})

fit = """
x = np.log10(cells.dose)
slope, intercept = np.polyfit(x, cells.viability, 1)
ic50 = 10 ** ((50 - intercept) / slope)
print(f"IC50 {ic50:.2f}")
"""
model = pyptr.fake([
    {"name": "python", "args": {"code": fit}},
    "Viability falls by **36 points** per tenfold dose. "
    "The IC50, read from the straight line, is in `ic50`.",
    "You rounded `ic50`; it is 4.3.",
])
```

```python no-run
session = peter(model=model)
```

```text
  pyptr 0.1.0 · fake/scripted · no .pyptr/
  objects: cells, fit, model
  /help lists commands · tab completes after / @ $ · ctrl-c twice leaves

peter> Fit viability on log10 dose in @cells and store the IC50.

  @ cells (DataFrame, 6 x 2)

  ▎ python  x = np.log10(cells.dose) · + x, slope, intercept, ic50 · 0.1 s
    IC50 4.33

  Viability falls by 36 points per tenfold dose. The IC50, read from the
  straight line, is in ic50.

  done · fake/scripted · 2 requests · 2.7k tokens · 99% context left

peter> !round(ic50, 1)

    np.float64(4.3)

peter> What did I just run?

  You rounded ic50; it is 4.3.

  done · fake/scripted · 1 request · 1.4k tokens · 99% context left

peter> /exit

  session sd69895a8b6 · /resume sd69895a8b6 goes on with it
```

Back in Python, `ic50` and `slope` are yours, and `session` holds the conversation.

The first lines name the version, the model, the mode when it is not `auto`, and up to six of your objects.
What you type starts at the left edge, and everything the chat writes is indented. An answer ends with a
status line: how it ended, the model, the requests, the tokens, the cost, and the share of the context that is
left before older turns are [summarized](tokens.md#compaction).

The prompt is `peter> ` in the default `auto` mode and names any other mode, as in `peter[manual]> `.

## Prompts, objects and your own Python

A line is a prompt unless it starts with one of these marks:

| Input | What it does |
|---|---|
| `text` | Sends a prompt. |
| `!code` | Runs your own Python on the same objects. Peter sees the code and its output with the next prompt. |
| `!!code` | The same, and Peter is not told. |
| ```` ```python ... ``` ```` | Runs a block of Python, as `!` does. With text below the block, all of it is a prompt. |
| `""" ... """` | Sends a prompt of several lines. |
| `line \` | Goes on in the next line. |
| `/command` | Runs a [command](#commands). |

Inside a prompt, a mark in front of a name points to something:

| Mark | What it does |
|---|---|
| `@cells` | Attaches the object `cells`. |
| `@notes.md`, `@"my notes.md"`, `@raw/` | Names a file or a folder. Peter reads it with its own tools, so nothing of it is sent before that. |
| `$name` | Tells Peter to read this [skill](skills-plugins.md) before it starts. |

A name that is both a file and an object means the file. Under the prompt the chat says what each mark stands
for, and when an `@name` was not found.

Your own Python is there for what you can write faster than you can describe. It runs at once, costs no tokens
and works on the same objects. Because the agent is told what you ran, you can fix a value by hand and refer to
it in the next prompt:

```text
peter> !cells.loc[cells.dose == 30, "viability"] = 12

peter> I corrected the last reading. Fit the curve again.
```

The note to the agent holds at most about 300 tokens, the newest code first. `!!` keeps code out of that note
only: the agent still sees the objects, and the [recording](replay.md) keeps the code. Your own code passes no
permission check, so read what you paste.

A block that is not complete, such as a `for` line, goes on in the next row, and an empty line ends it.
Escape then Enter starts a new row in any input. A pasted text of many lines stays one input. `breakpoint()` in
your own functions opens the debugger, and the chat goes on after it.

**Completion** opens with Tab, and only after a mark: commands after `/`, objects and files after `@`, skills
after `$`, helpers after `peter.`, and Python on a line that starts with `!`. In plain words
Tab offers nothing.

```text
peter> Compare @cells.do
 cells.dose
 cells.dot
```

Up recalls earlier prompts, also those of earlier chats. They are kept in `~/.pyptr/history`, which only you can
read, without the secrets pyptr knows.

## Commands

`/help` lists the commands, and `/help undo` describes one. A mistyped name gets the nearest one as a suggestion.

| Command | Effect |
|---|---|
| **Model and permissions** | |
| `/model [name]` | Shows the model, or changes it from the next prompt on. The conversation stays. |
| `/mode [name]` | Shows the [mode](configuration.md#modes), or changes it: `plan`, `manual`, `edits`, `auto`, `yolo`. |
| `/plan [prompt]` | Changes to plan mode, and plans the prompt. |
| `/permissions [rule]` | Shows your rules, or adds one for this process, such as `allow write(out/**)`. The words are `allow`, `ask`, `deny` and `remove`. |
| `/setup [name]` | Sets up a provider or a default model: `/setup openai`. |
| **Look** | |
| `/status` | The session, its model, mode and context left, and the paths of its files. |
| `/usage`, `/cost` | Requests, tokens and cost, by model. |
| `/context` | What fills the context: estimated tokens by part. |
| `/env [text]` | Your objects with type and size, or only those with this text in the name. |
| `/calls [n]` | The last tool calls in full, up to 20. |
| `/tools` | The model's tools, and what its code can call on `peter`. |
| `/checkpoints` | The calls that can be undone, and what each changed. |
| **Go back** | |
| `/undo` | Undoes the last turn: objects, files and conversation. |
| `/redo` | Takes back the last undo. |
| `/retry` | Undoes the last turn and sends its prompt again. |
| `/rewind [k]` | Keeps turns 1 to `k`. Alone, it asks for the turn, and whether to take back the conversation, the code or both. |
| **Conversation** | |
| `/compact [focus]` | Summarizes the older turns now. The focus says what the summary has to keep. |
| `/clear`, `/new` | Starts a new conversation. Objects, model and mode stay. |
| `/fork` | Goes on in a copy of the session. New names stay in the copy. |
| `/sessions` | The recorded sessions of this project. |
| `/resume [id]` | Goes on with one of them. Alone, it lets you choose. |
| `/goal <condition>` | Works in rounds until a judge, a separate request, finds the condition met. |
| `/loop <prompt>` | Repeats the prompt until a round has nothing left to do. |
| `/doc [file \| off]` | Shows the file the session records into, also records into another file, or stops that other file. |
| `/export [file.py]` | Writes the code that ran as a plain script. |
| **Parts of pyptr** | |
| `/skills`, `/agents`, `/plugins`, `/mcp` | What Peter can use. |
| `/mcp serve` | Lets [other agents](mcp.md#serve-your-session) work in your Python session. Their code runs while no answer does. |
| `/quit`, `/exit`, `/q` | Leaves the chat. |

`/goal` and `/loop` stop after five rounds unless your budget says otherwise, or a number such as
`/loop 3x tidy one file`; see [Goals and loops](replay.md#goals-and-loops-in-words-goal-and-loop). Prompt templates
are commands too: `/explain` and `/review` come with pyptr, and [your own](skills-plugins.md) appear in `/help`. A command in
Python is a function with [`@pyptr.command`](extending.md#commands-and-prompt-blocks).

## Follow the tool calls

An agent whose work you cannot follow is hard to trust, and one that prints everything is hard to read. Each
call therefore takes one row: the tool, the first line of the code, how many more lines there are, what changed
and how long it took. `+` marks new names, `~` changed ones and `-` removed ones. Below it are up to five rows of
output, up to twelve of a change to a file, or the error. A figure is saved beside the recording, and its path
is shown. Before your first prompt, and in a chat that is not recorded, it goes to a temporary folder that is deleted
when Python ends. The rows of a [team](teams.md) that you start yourself begin with the name of the member, whose
answer follows in one piece. For a team that Peter's code starts, the rows below the running call say which members have
started and ended.

Ctrl-O or `/calls` shows the last call in full, all its code and output, and `/calls 3` the last three:

```text
peter> /calls

  ▎ python  x = np.log10(cells.dose) · + x, slope, intercept, ic50 · 0.1 s
    x = np.log10(cells.dose)
    slope, intercept = np.polyfit(x, cells.viability, 1)
    ic50 = 10 ** ((50 - intercept) / slope)
    print(f"IC50 {ic50:.2f}")
    ───
    IC50 4.33
```

To see every call in full as it ends, and the reasoning of models that show it, set
`pyptr.config(verbose="all", scope="user")`.

The rows are for you. What the model gets of an output has its own limit; see
[Tool output](tokens.md#tool-output).

## Approve changes

In `auto` mode the agent's code runs without asking, except for [critical actions](configuration.md#modes). In `manual`
mode you decide about every call that is not known only to read or to assign new names. That is the mode for data
you cannot easily get back. Here the agent wants to add a column, save the table and delete a folder:

```text
peter[manual]> Add the logit of viability to @cells, save it, and tidy up.

  @ cells (DataFrame, 6 x 2)

  ▎ python  cells['logit'] = np.log(cells.viability / (100 - cells.viability))
    changes cells['logit']
    manual mode asks before code that is not known to be read-only · mutating
  ? Allow python?
    y yes · n no, or n and what to do instead
  › y

  ▎ python  cells['logit'] = np.log(cells.viability / (100 - … · ~ cells · 0.0 s

  ▎ python  cells.to_csv('cells.csv', index=False)
    manual mode asks before code that is not known to be read-only · mutating
  ? Allow python?
    y yes · a always (session) · p always (project) · n no, or n and what to do
    instead
    a and p allow write(./cells.csv)
  › a
    allowed write(./cells.csv) for this session

  ▎ python  cells.to_csv('cells.csv', index=False) · 0.0 s

  ▎ python  import shutil  (+1 more line)
    import shutil
    shutil.rmtree('raw')
    shutil.rmtree('raw')
    manual mode asks before code that is not known to be read-only · dangerous
  ? Allow python?
    y yes · a always (session) · p always (project) · n no, or n and what to do
    instead
    a and p allow python(fn:shutil.rmtree)
  › n raw/ holds the plate reader files, leave it

  ▎ python  import shutil  (+1 more line) · not run · you denied it · 0.0 s

  The column is in cells and in cells.csv. I left raw/ as it was.
```

A question shows the code, what it would do, why you are asked, and the [risk](security.md#ask-about-a-piece-of-code) in
a word.

| Answer | Effect |
|---|---|
| `y` | Allows this call. |
| `a` | Allows it, and adds the rule that is shown for this Python process. |
| `p` | Allows it, and adds the rule for this project. In a project that you do not [trust](configuration.md#trust-a-project) it holds for this process only. |
| `n` | Refuses it. The agent is told and goes on. |
| `n` and a text | Refuses it, and the text tells the agent what to do instead. |
| `?` | Shows all of a long piece of code. |

`a` and `p` are missing when no rule can describe the action. Any other answer is asked again, and after five of
them the call is refused. A question of a sub-agent names it, and a session in the background brings its question
to the chat. [Security and privacy](security.md#the-permission-policy) has the exact policy of each mode. The check
guards against accidents; it is not a sandbox.

### Plan first

`/plan` is for a task where the approach matters more than the code. The agent may only read, and compute with
names that are thrown away after each call. It ends with a plan, which you read before anything has changed:

```text
peter> /plan How should I estimate the IC50 of @cells?

  @ cells (DataFrame, 6 x 2)

  ▎ python  cells.viability.is_monotonic_decreasing · 0.0 s
    True

  1. Fit a two-parameter logistic curve to cells by least squares.
  2. Store the IC50 as ic50 and the residuals as res.
  3. Check that the residuals show no trend with dose.

  The plan is kept in
  .pyptr/plans/2026-12-29-1-fit-a-two-parameter-logistic-curve-to.md.

  done · fake/scripted · 2 requests · 2.9k tokens · 99% context left

  ? Carry out the plan?
    [y]es, in auto · [a]uto · [e]dits · [m]anual · [k]eep planning, or say what
    to change
  ›
```

`a`, `e` and `m` carry it out in that mode, which then stays. `y` or `yes` does so in the mode that the chat had before
plan mode, or in `manual` when it was opened or resumed in plan mode; the question names it. `k` or `n` keeps plan mode,
and a sentence sends the agent back to the plan. A command or one line of `!` code does what it does at the prompt. The
plan is also kept as a file, for your notes or a colleague. Editing that file does not change what the agent does.

### Questions from Peter

When a choice changes the result, the agent can ask you. Answer with a number, with the first letters of an option
or in your own words:

```text
  ? Which model for the curve?
     1  straight line on log dose
     2  two-parameter logistic
     3  both, and compare them
    A number or your own words
  › 3
    both, and compare them
```

What was understood is shown below your answer when it differs from what you typed. `y`, `yes`, `n`, `no`, `ok` and
`none` are taken as your own words unless an option is exactly that.

The answer goes to the model, so type no secret there.

## Type while Peter works

The input line stays yours while an answer runs. A row above it says what the agent is doing, for how long, and what
it has used:

```text
peter> Bootstrap the IC50 of @cells.

  @ cells (DataFrame, 6 x 2)

  ▎ python  ic50s = []  (+4 more lines)
▌ python 2s · 1.4k tokens   enter steer · tab follow-up · ctrl-c stop
peter> Report the median, not the mean.
```

- **Enter steers.** The agent reads the text before its next step, when the code that runs now has ended. Nothing is
  interrupted and nothing is lost, so a correction costs less than stopping and starting again.
- **Tab queues a follow-up.** It becomes the next prompt, after the answer.

What you send appears at once, as `steer>` or `next>`. Here the first text went with Enter and the second with Tab:

```text
steer> Report the median, not the mean.
next> Write a caption for it.
  ▎ python  ic50s = []  (+4 more lines) · + ic50s, s, b, a · 12.1 s

  The median IC50 of the resamples is 4.5.

  done · fake/scripted · 2 requests · 2.7k tokens · 99% context left

peter> Write a caption for it.
```

Up, on an empty line, takes back the last text that Peter has not read, so that you can edit it. A steer that comes too
late becomes the next prompt. Lines that start with `/` or `!` always wait for the end of the answer.

A question waits until you have not typed for a second, or for three seconds when there is a draft. What you typed before
it appeared is never its answer, and the draft is there again afterwards.

With a [Claude Code or Codex login](models.md#claude-code-and-codex-logins), that program runs the whole answer, so
Enter queues a follow-up too, as Tab does.

## Undo and go back

`/undo` takes back a whole turn: the names the agent made or changed, the files it wrote, and the prompt and the answer. A
prompt that went the wrong way then leaves no trace in the data or in the conversation:

```text
peter> /undo

  Undone.
  The prompt was: Fit viability on log10 dose in @cells and store the IC50.

peter> /redo

  Done again.
```

`/undo` again goes one turn further, and `/redo` comes back the same way until you send a prompt. `/rewind` goes
back several turns at once, and can take back only the code or only the conversation. When something cannot be
restored, the chat names it and asks before it undoes the rest; it also asks before it puts back a file outside the
project. Your own `!` code is not undone and stays in the [recording](replay.md); a replay goes on when it fails without
what was undone. [What can be undone](execution.md#what-can-be-undone) has the details.

## Stop and leave

| Key | Effect |
|---|---|
| Ctrl-C while Peter works | Stops the run. The session and your draft stay; what was queued goes to the history, where Up finds it. |
| Ctrl-C at a draft | Clears it into the history. |
| Ctrl-C twice or Ctrl-D at an empty line, `/quit` | Leaves the chat. |
| Ctrl-Z | Suspends Python, as in any terminal program. |

After a stop, the next prompt goes on from what was done:

```text
  ▎ python  import time; time.sleep(60) · stopped · 1.9 s

  stopped · the session is kept · fake/scripted · 1 request · 1.3k tokens · 99%
  context left

peter> a draft that stays
```

When you leave, the chat names the background sessions and programs that still run, and the id with which `/resume` goes
on with a recorded session. The session is recorded in `.pyptr/sessions/` as a notebook that you can
[replay](replay.md). In a later chat the conversation goes on, but the objects of the earlier process are gone; [replay
the notebook](replay.md#come-back-after-a-restart) to make them again.

## A terminal without an input line

On Windows, and where `TERM` is `dumb`, as in some editors, the chat reads line by line. Prompts, commands, `!` and
approvals work the same. There is no completion and no steering: what you type during an answer is the next prompt, and
`/calls` takes the place of Ctrl-O.

The chat needs a person. When the input is a pipe or a file, `peter()` raises `NobodyToAsk`; give the prompt in the call,
or [pipe it to `pyptr`](../reference/cli.md#pyptr). When only the output of a script goes to a file or a pipe, as in
`python analysis.py > out.txt`, the file holds what the script prints: the progress goes to standard error, and a
question to the terminal.

## Limits

- **A run cannot be paused** in the terminal. It can be steered or stopped; the stop button of [Jupyter](jupyter.md) can
  pause it.
- **A single call cannot be steered.** `peter("...")` at the Python prompt shows the same rows and asks the same
  questions, but the terminal has no input line until it returns. Ctrl-C stops it and raises `KeyboardInterrupt`, with
  the session in `pyptr.last()`.
- **A prompt ends after 200 model requests.** The setting `max_turns_console` changes that, and `Go on` continues.
- **Compiled code stops late.** Ctrl-C takes effect when the code returns to Python.
- **The context left is an estimate**, and is unknown for Claude Code and Codex, which keep the conversation themselves.
- **Code after `!` cannot read the keyboard.** `input()` raises `EOFError` there; write the value into the code, or leave
  the chat to run it.
- **`/redo` works until the next prompt.** From then on, what was undone cannot be brought back.
- **`@name` attaches a description** of an object with some of its values, not the object. The agent's code works on
  the object itself.
- The line-by-line chat has not been run on [Windows](getting-started.md#limits).
