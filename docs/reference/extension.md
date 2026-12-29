---
title: "Extension API"
description: "Decorators that add to pyptr, and the records they use."
---

# Extension API

Decorators that add to pyptr, and the records they use.

- `tool`: Add a tool from a function.
- `hook`: Run a function on an event.
- `command`: Add a slash command to the chat.
- `provider`: Add a model provider.
- `describer`: Describe a type of object to the model.
- `policy`: Decide on operations before the permission rules do.
- `preimage`: Tell undo how to copy a type of object.
- `registry`: List what has been added and by whom.
- `fake`: A scripted model for tests and examples.
- `Tool`: A registered tool.
- `ToolSpec`: A tool as the model sees it.
- `ToolCall`: A tool call of the model.
- `ToolResult`: What a tool gives back.
- `Event`: Something that happened in a session.
- `Message`: One message of a conversation.
- `Text`: A text block of a message.
- `Image`: An image block of a message.
- `Thinking`: A reasoning block of a message.
- `Usage`: Token counts and cost of one model request.
- `ModelInfo`: One model of a provider: its limits and prices.
- `Request`: One model request.
- `Delta`: A streamed piece of a reply.
- `Provider`: The protocol of a model provider.
- `EvalResult`: The result of running code.
- `Changes`: Names that code added, changed or removed.
- `Approval`: A question to the person before an action runs.
- `Answer`: The person's answer to an approval.
- `Question`: A question of the agent to the person.
- `UI`: The protocol of a front end.
