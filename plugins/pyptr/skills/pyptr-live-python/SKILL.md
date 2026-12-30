---
name: pyptr-live-python
description: Work in the user's live Python session through pyptr. Use when the user refers to objects, data, models or errors in a Python session they have open (Jupyter, IPython or a terminal), asks to analyze, plot or fix something there without reloading, or wants help setting up pyptr.
license: Apache-2.0
---

# Working in a live Python session

The user's data is already loaded in a Python session they have open. pyptr's tools reach that session: `sessions`,
`status`, `inspect`, `python`, `history`, `steer` and `setup_guide` (hosts put a prefix before these names). Objects
persist between calls and belong to the user.

1. **Find the session.** Every result begins with the session it came from. When it says that the process is pyptr's
   own, it has none of the user's objects: give the user the line it names and wait until they have run it. When several
   sessions are listed, ask which one to use and pass its number as `session`. Never mix objects of two sessions.
2. **Look first.** Call `inspect` without arguments for a list of the objects, then with names for their type, size and
   columns, or with code that only reads, such as `df.groupby("g").size()`. Use `python` only for the rest. Never print
   a whole large object, and never print records of single people unless the user asks for them.
3. **Never reload.** Do not read a file again whose data is in memory, and do not run Python in a shell for this work: a
   new process has none of the objects. If something is not in the session, say so and ask.
4. **Change in place, and little.** Keep the names of objects, columns and arguments. Before you overwrite data, say
   what will change; keep a copy of what cannot be made again.
5. **Fix errors at the cause.** `status` shows the last error at the user's prompt. Reproduce it on a small slice, fix
   it, then run the user's own call again. When only the user can decide, ask one precise question.
6. **Verify.** Check each change with `inspect` or an assertion, and report the names that pyptr says have changed.
7. **Refusals.** The user's permission settings decide. Tell the user once what the refusal says they can do. Do not
   reword the code to get around it.
8. **Long work.** Keep each call under four minutes. When a call times out or its answer is lost, check with `status` or
   `inspect` before you run anything again. The user can stop code with Ctrl-C or the stop button.
9. **Recording.** pyptr records each `python` call in the session's history, which `history` reads. Do not also write
   the work to a script unless the user asks for one.
10. **pyptr itself.** Do not call `peter()` in the code: it starts a second agent on the user's account. `steer` sends a
    note to the user's own agent while it runs. To set up a model provider, call `setup_guide` and follow it: ask for
    consent, and never read or ask for a key.
