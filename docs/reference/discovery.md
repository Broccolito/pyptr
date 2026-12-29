---
title: "Discovery and MCP"
description: "Skills, agents, plugins and MCP servers."
---

# Discovery and MCP

Skills, agents, plugins and MCP servers. pyptr finds them in your home folder, in the project and in the
places where other agents keep theirs, so what you wrote for Claude Code or Codex works here too. Files of a
project are used once you [trust](setup.md#settings-trust-and-rules) it.

`skills()`, `agents()`, `plugins()` and `mcp()` return a list with one dictionary per entry, which prints as a
table. When a skill or an agent is missing, print the table: below it are the files that were left out and why.
Listing runs no plugin code, and starts a server only with `mcp(tools=True)`.

## Skills, agents and plugins

- `skills`: List the skills an agent can read.
- `agents`: List the agent definitions.
- `agent`: Define an agent for a team, or fetch a defined one.
- `plugins`: List plugins and what they registered.

See the guides [Skills and plugins](../guide/skills-plugins.md) and [Teams and background work](../guide/teams.md).

```python
import pyptr

[skill["name"] for skill in pyptr.skills()]
```

::: pyptr._skills.skills
    options:
      heading_level: 3
      docstring_options:
        returns_multiple_items: false

::: pyptr._team.agents
    options:
      heading_level: 3
      docstring_options:
        returns_multiple_items: false

::: pyptr._team.agent
    options:
      heading_level: 3

::: pyptr._plugins.plugins
    options:
      heading_level: 3
      docstring_options:
        returns_multiple_items: false

## MCP

- `mcp`: List MCP servers and their tools.
- `mcp_add`: Register an MCP server.
- `mcp_remove`: Remove an MCP server.
- `serve`: Serve the live session to other agents over MCP.

The first three are for servers whose tools your agent calls. `serve()` is the other direction: another agent
works in this Python session. The guide [MCP](../guide/mcp.md) covers both.

::: pyptr._mcp.namespace.mcp
    options:
      heading_level: 3
      docstring_options:
        returns_multiple_items: false

::: pyptr._mcp.config.mcp_add
    options:
      heading_level: 3

The default of `timeout` is 60 seconds.

::: pyptr._mcp.config.mcp_remove
    options:
      heading_level: 3

::: pyptr._mcp.server.serve
    options:
      heading_level: 3
      docstring_options:
        returns_multiple_items: false
