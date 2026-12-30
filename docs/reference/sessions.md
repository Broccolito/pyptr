---
title: "Sessions"
description: "Steer, fork, undo and combine sessions."
---

# Sessions

A [`Session`](ask-peter.md#session) can be paused, steered, forked and undone, several can work together, and an
earlier one can be opened again. [What can be undone](../guide/execution.md#what-can-be-undone) tells the limits of
`rewind()`.

A session has more names than this page and [Ask Peter](ask-peter.md) list. They are interfaces inside pyptr: do not call
them; they can change in any release.

- `Session.stream`: Run the next turn and yield its events.
- `Session.aio`: Run the next turn, for `await`.
- `Session.step`: Let a session make a number of model requests, then pause.
- `Session.wait`: Wait until a background session settles.
- `Session.steer`: Send a message to a running session.
- `Session.cancel`: Stop a running session.
- `Session.fork`: Start a second session from the same history.
- `Session.rewind`: Undo the last call or whole turns: restore objects and files, move the conversation back.
- `Session.redo`: Take the last rewind back.
- `Session.compact`: Summarize earlier turns to free context.
- `Session.on`: Call a function on a session's events.
- `parallel`: Run several calls together and return them as a team.
- `Team`: A session whose members are sessions.
- `last`: The most recent session of this process.
- `sessions`: List stored and live sessions.
- `resume`: Continue a stored session.
- `wait`: Wait for several sessions.
- `jobs`: List or stop background sessions, programs and apps.
- `usage`: Tokens and cost.

## Run and wait

A session has one of these states. `status` holds it, and `reason` says why it ended so. With `done`, `reason` is
empty or says how a loop ended.

| Status | Meaning |
|---|---|
| `idle` | Built with `run=False`, paused by `step()`, or rewound. |
| `running` | The model or its code is at work. |
| `waiting` | A background session has a question. `wait()` answers it. |
| `done` | The model has finished. |
| `error` | The run failed, for example because the model could not be reached. |
| `blocked` | An approval was needed that nobody could give, and `noninteractive_ask` is `"stop"`. |
| `budget`, `max_turns` | A limit of the call was reached. |
| `aborted` | `cancel()` or Ctrl-C stopped it. |
| `interrupted` | Resumed from a run that never ended, such as after a crash. |

`value` is the value of the last call that asked for one with `returns=`. Such a call starts with `value` None, so a
value you read after it is its own.

::: pyptr._session.Session.stream
    options: { heading: "Session.stream", toc_label: "Session.stream", heading_level: 3 }

::: pyptr._session.Session.aio
    options: { heading: "Session.aio", toc_label: "Session.aio", heading_level: 3 }

`await session.aio("...")` goes on with a session. `peter.stream()` is for synchronous code: in a web service, call
it and read it inside one worker thread. The guide has [an example](../guide/teams.md#async-calls).

::: pyptr._session.Session.step
    options: { heading: "Session.step", toc_label: "Session.step", heading_level: 3 }

::: pyptr._session.Session.wait
    options: { heading: "Session.wait", toc_label: "Session.wait", heading_level: 3 }

In async code, `await session` waits in the same way and leaves the event loop free.

::: pyptr._session.wait
    options: { heading: "wait", toc_label: "wait", heading_level: 3 }

::: pyptr._session.Session.steer
    options: { heading: "Session.steer", toc_label: "Session.steer", heading_level: 3 }

Calling a running session, `session("...")`, steers it too.

::: pyptr._session.Session.cancel
    options: { heading: "Session.cancel", toc_label: "Session.cancel", heading_level: 3 }

::: pyptr._session.Session.on
    options: { heading: "Session.on", toc_label: "Session.on", heading_level: 3 }

The [events](../guide/extending.md#a-hook) are the same as for `pyptr.hook()`; the guide lists them with what each
carries.

## Branch and undo

::: pyptr._session.Session.fork
    options: { heading: "Session.fork", toc_label: "Session.fork", heading_level: 3 }

::: pyptr._session.Session.rewind
    options: { heading: "Session.rewind", toc_label: "Session.rewind", heading_level: 3 }

::: pyptr._session.Session.redo
    options: { heading: "Session.redo", toc_label: "Session.redo", heading_level: 3 }

::: pyptr._session.Session.compact
    options: { heading: "Session.compact", toc_label: "Session.compact", heading_level: 3 }

## Work together

[Teams and background work](../guide/teams.md) shows when to use which.

::: pyptr._team.parallel
    options: { heading_level: 3 }

::: pyptr._team.Team
    options: { heading_level: 3, members: false }

## Find sessions and jobs

::: pyptr._store.last
    options: { heading_level: 3 }

::: pyptr._store.sessions
    options: { heading_level: 3 }

::: pyptr._store.resume
    options: { heading_level: 3, docstring_options: { returns_multiple_items: false, returns_named_value: false } }

::: pyptr._store.jobs
    options: { heading_level: 3 }

::: pyptr._store.usage
    options: { heading_level: 3, docstring_options: { returns_multiple_items: false, returns_named_value: false } }
