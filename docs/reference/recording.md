---
title: "Recording and apps"
description: "Record, replay and export sessions; manage caches and apps."
---

# Recording and apps

Record, replay and export sessions; manage caches and apps. Every session is recorded as a notebook in
`.pyptr/sessions/` without any of these calls. The guide [Record, replay and export](../guide/replay.md)
shows them together.

## Record and look

- `record`: Record to a file you choose.
- `recordings`: List the recordings of this project.
- `turns`: List the prompts in a recording, with status, model and cost.

::: pyptr._notebook.record
    options:
      heading_level: 3

To record nothing, use `peter(..., record=False)` for one new session or `pyptr.config(record=False)`.

::: pyptr._notebook.recordings
    options:
      heading_level: 3

::: pyptr._replaying.turns
    options:
      heading_level: 3
      docstring_options:
        returns_multiple_items: false

## Replay and export

- `replay`: Run a recording again without a model call.
- `export`: Write the recorded code as a plain script.

::: pyptr._replaying.replay
    options:
      heading_level: 3

Whether a `peter()` call in your script uses its recorded answer is the setting `replay`: `"auto"`,
`"replay"`, `"live"` or `"off"`. Set it with `replay=` in the call, with `pyptr.config()`, or in the
environment variable `PYPTR_REPLAY`. See [Replay modes](../guide/replay.md#replay-modes).

::: pyptr._replaying.ReplayResult
    options:
      heading_level: 3
      show_signature: false

::: pyptr._notebook.export
    options:
      heading_level: 3

## Improve a document

- `improve`: Have the agent improve a script or notebook in rounds, and keep the best version.

::: pyptr._loops.improve
    options:
      heading_level: 3

## Cache of typed decisions

- `cache`: Inspect, prune or clear the cache of typed decisions.

`pyptr.cache` is one object with three methods. The [typed decisions](../guide/system-one.md) of a project
are kept in `.pyptr/cache/s1/`, one small file for each input, so the same question about the same input is
asked once. A file holds the answer, not the question or the input. Outside a project the answers stay in
memory.

::: pyptr._system1.Cache.info
    options:
      heading: cache.info
      toc_label: cache.info
      heading_level: 3

::: pyptr._system1.Cache.prune
    options:
      heading: cache.prune
      toc_label: cache.prune
      heading_level: 3

::: pyptr._system1.Cache.clear
    options:
      heading: cache.clear
      toc_label: cache.clear
      heading_level: 3

## Apps

- `artifacts`: List, open and stop the apps an agent built.

Agent code makes an app with [`peter.app()`](agent-code.md#apps-and-mcp-servers); see the guide
[Tools and apps](../guide/tools-and-apps.md). An app and its versions stay in `.pyptr/artifacts/`, so one that is not running can be
opened again later.

::: pyptr._app.artifacts
    options:
      overloads_only: true
      heading_level: 3

::: pyptr._app.Artifact
    options:
      heading_level: 3
      show_signature: false
      members: false

`running` says whether it is served now.

::: pyptr._app.Artifact.stop
    options:
      heading: Artifact.stop
      toc_label: Artifact.stop
      heading_level: 3
