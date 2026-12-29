---
title: "Extension API"
description: "Decorators that add to pyptr, and the records they use."
---

# Extension API

Decorators that add tools, hooks, policies, commands, prompt sections and models to pyptr, and the records
that these functions receive and return. The guide [Extending pyptr](../guide/extending.md) shows each of them
at work.

Every decorator returns your function unchanged and registers it for this Python process, or for as long as the
[plugin](../guide/skills-plugins.md#package-a-plugin) that contains it is loaded. Code that the model writes cannot
use them.

## Tools, hooks and commands

- `tool`: Add a tool from a function.
- `hook`: Run a function on an event.
- `policy`: Decide on operations before the permission rules do.
- `command`: Add a slash command to the chat.
- `prompt_block`: Tell the model something in every session.
- `registry`: List what has been added and by whom.

::: pyptr._registry.tool
    options:
      heading_level: 3

::: pyptr._registry.hook
    options:
      heading_level: 3

The [events](../guide/extending.md#a-hook) are listed in the guide. An unknown name is refused with the list.

::: pyptr._registry.policy
    options:
      heading_level: 3

Raising `pyptr.PermissionDenied` with the reason also denies. The operation has three attributes: `kind`, `target` and
`detail`. A policy that fails, or gives anything else, denies.

| `op.kind` | `op.target` |
|---|---|
| `read`, `write`, `delete`, `chdir` | the real path |
| `spawn` | the command |
| `net` | `host:port` |
| `env` | the variable that is set |
| `sql` | the start of the statement |
| `tool` | the name of the tool, before it runs |

::: pyptr._registry.command
    options:
      heading_level: 3

`fn` may also return: a text is shown, and `{"prompt": "..."}` is sent to the model.

::: pyptr._registry.prompt_block
    options:
      heading_level: 3

### registry { .doc-heading }

```python no-run
pyptr.registry(remove=None)
```

::: pyptr._registry.listing
    options:
      show_root_heading: false
      show_root_toc_entry: false

## Objects

- `describer`: Describe a type of object to the model.
- `preimage`: Tell undo how to copy a type of object.

### describer { .doc-heading }

```python no-run
pyptr.describer(*classes)
```

Register a function that describes objects of one or more classes. Give each class itself, or its package and name as
text, such as `"anndata.AnnData"`, which imports nothing. The function takes the object, and the number of tokens if it has
a parameter `budget`, and returns text. Its first lines matter most, because the text is cut to the budget. If it fails, pyptr uses its own description. See
[`pyptr.describe`](results.md#what-a-model-is-told) for the result and
[Describe your own objects](../guide/extending.md#describe-your-own-objects) for an example.

::: pyptr._undo.preimage
    options:
      heading_level: 3
      docstring_options:
        returns_multiple_items: false

## Models

- `provider`: Add a model provider.
- `router`: Let a function choose the model of each request.
- `fake`: A scripted model for tests and examples.
- `Provider`: The protocol of a model provider.
- `ModelInfo`: One model of a provider: its limits and prices.
- `Request`: One model request.
- `Delta`: A streamed piece of a reply.

::: pyptr._registry.provider
    options:
      heading_level: 3

::: pyptr._registry.router
    options:
      heading_level: 3

::: pyptr._providers.fake.fake
    options:
      heading_level: 3

::: pyptr._types.Provider
    options:
      heading_level: 3
      members: [models, stream]
      show_bases: false

::: pyptr._types.ModelInfo
    options:
      heading_level: 3
      merge_init_into_class: true

Prices are in US dollars per million tokens. `ref` is the name for `model=`, such as `"lab/llama-70b"`.

::: pyptr._types.Request
    options:
      heading_level: 3
      merge_init_into_class: true

::: pyptr._types.Delta
    options:
      heading_level: 3
      merge_init_into_class: true

## Tools and their results

- `Tool`: A registered tool.
- `ToolResult`: What a tool gives back.
- `ToolSpec`: A tool as the model sees it.
- `ToolCall`: A tool call of the model.
- `EvalResult`: The result of running code.
- `Changes`: Names that code added, changed or removed.

::: pyptr._types.Tool
    options:
      heading_level: 3
      merge_init_into_class: true

`pyptr.tool` makes one from your function. Make one yourself for a single call, with the schema and a function whose first
argument is the context:

```python
import pyptr
from pyptr import peter

panel = pyptr.Tool(
    "panel",
    "Look up the sequencing panel of a gene.",
    {
        "type": "object",
        "properties": {"gene": {"type": "string"}},
        "required": ["gene"],
    },
    lambda ctx, gene: {"EPAS1": "panel 3"}.get(gene, "no panel"),
)
model = pyptr.fake([{"name": "panel", "args": {"gene": "EPAS1"}}, "Panel 3."])
peter("Which panel has EPAS1?", model=model, tools=["python", panel]).text
```

```text
'Panel 3.'
```

::: pyptr._types.ToolResult
    options:
      heading_level: 3
      merge_init_into_class: true

`content` is a list of `Text` and `Image` blocks. `value` is what `peter.<name>()` returns to Python code. `details` are for
hooks on `tool_end` and are not sent. `terminate=True` ends the run after this call.

::: pyptr._types.ToolSpec
    options:
      heading_level: 3
      merge_init_into_class: true

::: pyptr._types.ToolCall
    options:
      heading_level: 3
      merge_init_into_class: true

One request of the model to run a tool, a block of an assistant message. `id` connects it with its result. `error` says why the
arguments could not be read.

::: pyptr._types.EvalResult
    options:
      heading_level: 3
      merge_init_into_class: true

What a piece of code did. In a hook on `tool_end`, `event.result.value` is one for the tool `python`. `output` holds what the code
printed, its last value and a traceback, in order; `value` is the last value itself, and `error` the exception. `n_done` of
`n_total` statements finished.

::: pyptr._types.Changes
    options:
      heading_level: 3
      merge_init_into_class: true

## Messages and events

- `Message`: One message of a conversation.
- `Text`: A text block of a message.
- `Image`: An image block of a message.
- `Thinking`: A reasoning block of a message.
- `Usage`: Token counts and cost of one model request.
- `Event`: Something that happened in a session.

::: pyptr._types.Message
    options:
      heading_level: 3
      merge_init_into_class: true

One message of a conversation. `role` is `"user"`, `"assistant"` or `"tool"`, and `content` a list of blocks. `text` joins the text blocks and `tool_calls` lists the
calls. A tool message has `tool_call_id`, `tool_name` and `is_error`; an assistant message has `stop_reason` and `usage`.

::: pyptr._types.Text
    options:
      heading_level: 3
      merge_init_into_class: true

Text that the model reads or writes.

::: pyptr._types.Image
    options:
      heading_level: 3
      merge_init_into_class: true

An image that the model sees. `data` are the bytes of the file, and `media_type` says what they are.

::: pyptr._types.Thinking
    options:
      heading_level: 3
      merge_init_into_class: true

::: pyptr._types.Usage
    options:
      heading_level: 3
      merge_init_into_class: true

`cost` is an estimate in US dollars.

::: pyptr._types.Event
    options:
      heading_level: 3
      merge_init_into_class: true

The entries of `data` are also attributes: `event.name` is `event.data["name"]`.

## Asking the person

The chat and the notebook front end get these records when a person has to decide, and answer with them. pyptr chooses the front end;
there is no function to add one.

- `UI`: The protocol of a front end.
- `Approval`: A question to the person before an action runs.
- `Answer`: The person's answer to an approval.
- `Question`: A question of the agent to the person.

::: pyptr._types.UI
    options:
      heading_level: 3
      members: [emit, approve, ask]
      show_bases: false

::: pyptr._types.Approval
    options:
      heading_level: 3
      merge_init_into_class: true

`summary` says in one line what will happen, `reason` why it needs a person, and `detail` is the code or the diff. `level` is the
[risk](results.md#what-code-would-do), from 0 to 4, and `rule` the rule that the answer `"always"` would save.

::: pyptr._types.Answer
    options:
      heading_level: 3
      merge_init_into_class: true

What the person decided; `allow` is the yes or no. `scope` says how long the answer counts: `"once"`, for this `"session"`, or `"always"`, as a rule of the project. `text` is what the
person says to the model instead of a plain no.

::: pyptr._types.Question
    options:
      heading_level: 3
      merge_init_into_class: true

A question of the agent. The front end returns one text per question. With `multi`, several of the `options` may be chosen.
