---
title: "Sessions"
description: "Steer, fork, undo and combine sessions."
---

# Sessions

Steer, fork, undo and combine sessions.

- `Session.stream`: Run the next turn and yield its events.
- `Session.step`: Advance a session by a number of model turns.
- `Session.wait`: Wait until a background session settles.
- `Session.steer`: Send a message to a running session.
- `Session.cancel`: Stop a running session.
- `Session.fork`: Start a second session from the same history.
- `Session.rewind`: Undo turns: restore objects and files, move the conversation back.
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
