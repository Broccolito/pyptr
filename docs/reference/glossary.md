---
title: "Glossary"
description: "What the words of this documentation mean: session, turn, run, model request, recording, trust and the others."
---

# Glossary

Each word has one meaning in these pages and in pyptr's messages.

## A conversation

- **Python session:** your running Python process with its objects: a script, a prompt in the terminal or the kernel of a
  notebook. In settings and rules, `scope="session"` means this process.
- **Namespace:** the names of your Python session and the objects behind them. Agent code reads and assigns them.
- **Session:** one conversation with a model and what came out of it. `peter()` returns it as a
  [`Session`](ask-peter.md#session).
- **Call:** one use of `peter()`, or of a session, in your code.
- **Turn:** a prompt and all that follows until its answer. A call adds one turn; a loop such as `until=` adds one for
  each round.
- **Run:** the work on a prompt, from its start until the agent answers or is stopped. `session.status` tells how it
  ended. `budget={"runs": 5}` counts the rounds of a loop.
- **Model request:** what is sent to the model once, with its reply. A turn usually takes several. The limits named
  `turns` count model requests: `max_turns=10`, `budget={"turns": 5}` and `session.step(1)`.
- **Tool call:** a reply that asks pyptr to do something instead of giving an answer, nearly always to run Python code.
- **Agent code:** the Python that the agent writes and pyptr runs in your Python session.
- **Chat:** the conversation at the prompt `peter>`, which `peter()` opens without a prompt and the command `pyptr` opens
  from a shell. See [Console](../guide/console.md).

## Agents

- **Agent:** a model that works on your objects with tools. The one that `peter()` runs is Peter. An
  [agent file](../guide/skills-plugins.md#agent-files) or `pyptr.agent()` describes others.
- **Sub-agent:** an agent that another session starts. It has a session of its own, reads the names of its parent, keeps
  its own assignments, and has at most the permissions of its parent.
- **Team:** the session of several sub-agents that work on one call, with `agents=`, `parallel=` or `pyptr.parallel()`.
- **Member:** one sub-agent of a team.
- **Harness:** `peter()` with parts that you fixed: arguments, guidance and hard rules. You call it like `peter()`. See
  [Harnesses and coaching](../guide/harnesses.md).
- **Skill:** a text file with the procedure for one kind of task, which the agent reads when a task calls for it.
- **Plugin:** a folder or a Python package that carries skills, agent files, prompt templates, MCP servers and Python code
  to other projects. See [Skills and plugins](../guide/skills-plugins.md).
- **Tool and helper:** a tool is what the model can call by name, such as `python`. A helper is a function that agent code
  calls on `peter`, such as `peter.sh()`.
- **App and artifact:** an app is what `peter.app()` serves on your live objects. The artifact is the folder with its
  file, versions and data, which `pyptr.artifacts()` lists.

## Decisions

- **System 1 and System 2:** the two roles of a model. In System 1 a decision model answers one question about each input
  with a value. In System 2 an agent works in turns, with tools.
- **Decision model:** a model for System 1, such as Jev or Clef.
- **Chat model:** a model for System 2, which converses and calls tools.
- **Decision:** one answer of a decision model: a yes or no, a label or a score, with its probability. See
  [Typed decisions](../guide/system-one.md).

## Permissions

- **Permission check:** what judges each action of agent code. A **rule** is a pattern in your settings, and a **policy**
  a Python function of yours; both can decide before the mode does.
- **Permission mode:** how much runs without asking you. When nobody can answer, what would ask is refused.
    - `plan` runs what only reads the project or assigns new names, and refuses the rest. The answer is a plan.
    - `manual` runs the same and asks before anything else.
    - `edits` is `manual`, and the tools `write` and `edit` may change files of the project.
    - `auto`, the default, runs everything except critical actions.
    - `yolo` also reads secrets and changes configuration without asking. It still asks before the other critical
      actions.
- **Critical action:** an action that `auto` asks about, because it is hard to take back or touches what pyptr protects:
    - deleting the project, your home folder, a protected file or a file outside the project that the run did not make;
    - leaving the project folder, clearing the namespace, and disk and power commands;
    - connecting to the network after using a secret;
    - reading a secret;
    - changing configuration: the files that configure Python, Git, the shell, ssh or pyptr, and the variables that say
      where a model provider and its key are.
- **Secret:** a variable or a file whose name says that it holds a key or a password, such as `OPENAI_API_KEY` or `.env`.
- **Trust:** your statement that the files of a project may instruct the model, change settings and start programs. You
  give it for a project, with `pyptr.trust()`.
- **Consent:** your statement that prompts and descriptions of your objects may go to a provider. You give it once for
  each provider.

[Security and privacy](../guide/security.md) has the exact rules.

## Files

- **Project:** the nearest folder upwards that has `.pyptr`, `.git` or `pyproject.toml`, else the working folder. Its
  settings and recordings are in its folder `.pyptr/`.
- **Home folder:** the folder of your user account. It is never a project. Your own settings and keys are in its folder
  `~/.pyptr/`.
- **Recording:** the notebook, script or Quarto file that holds the prompts, the code that ran, its output and the
  answers.
- **Replay:** running the code of a recording again without asking a model.
- **Export:** writing the code of a recording as a plain Python script.
