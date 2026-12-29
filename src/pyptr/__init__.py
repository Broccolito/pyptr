"""pyptr: a coding agent that lives inside your Python session.

Everything public is imported on first use, so that `import pyptr` costs almost nothing.
"""

from importlib import import_module
from operator import attrgetter
from typing import Any

__version__ = "0.1.0"

_PUBLIC = {  # name: "module:attribute"
    "peter": "_gateway:peter",
    "Session": "_session:Session",
    "last": "_store:last",
    "sessions": "_store:sessions",
    "resume": "_store:resume",
    "wait": "_session:wait",
    "jobs": "_store:jobs",
    "usage": "_store:usage",
    "setup": "_setup:setup",
    "login": "_setup:login",
    "logout": "_setup:logout",
    "load_env": "_setup:load_env",
    "config": "_config:config",
    "trust": "_config:trust",
    "providers": "_providers:providers",
    "models": "_providers:models",
    "permissions": "_gate:permissions",
    "risk": "_gate:risk",
    "redact": "_redact:redact",
    "scrub": "_redact:scrub",
    "tool": "_registry:tool",
    "hook": "_registry:hook",
    "command": "_registry:command",
    "provider": "_registry:provider",
    "policy": "_registry:policy",
    "prompt_block": "_registry:prompt_block",
    "router": "_registry:router",
    "registry": "_registry:listing",
    "describer": "_describe:describe.register",
    "preimage": "_undo:preimage",
    "fake": "_providers.fake:fake",
    "describe": "_describe:describe",
    "prompt": "_prompt:preview",
    "prob": "_system1:prob",
    "Decision": "_system1:Decision",
    "Decisions": "_system1:Decisions",
    "NoAnswer": "_system1:NoAnswer",
    "cache": "_system1:cache",
    "mcp": "_mcp:mcp",
    "mcp_add": "_mcp:mcp_add",
    "mcp_remove": "_mcp:mcp_remove",
    "serve": "_mcp.server:serve",
    "artifacts": "_app:artifacts",
    "record": "_notebook:record",
    "export": "_notebook:export",
    "recordings": "_notebook:recordings",
    "replay": "_replaying:replay",
    "turns": "_replaying:turns",
    "improve": "_loops:improve",
    "parallel": "_team:parallel",
    "agent": "_team:agent",
    "agents": "_team:agents",
    "Team": "_team:Team",
    "skills": "_skills:skills",
    "plugins": "_plugins:plugins",
    "tailor": "_harness:tailor",
    "Harness": "_harness:Harness",
    "coach": "_coach:coach",
    **{
        name: f"_errors:{name}"
        for name in (
            *("PyptrError", "ConfigError", "SetupError", "ProviderError", "PermissionDenied", "NobodyToAsk"),
            *("BudgetExceeded", "MaxTurns", "ReplayError", "NoAnswerError", "McpError", "Denied", "Cancelled"),
        )
    },
    **{
        name: f"_types:{name}"
        for name in (
            *("Text", "Image", "Thinking", "ToolCall", "Usage", "Message", "ToolSpec", "ModelInfo", "Request"),
            *("Delta", "Provider", "ToolResult", "Tool", "Changes", "EvalResult", "Event", "Approval", "Answer"),
            *("Question", "UI"),
        )
    },
}

__all__ = list(_PUBLIC)

_PUBLIC["load_ipython_extension"] = "_jupyter:load_ipython_extension"  # only for `%load_ext pyptr`


def __getattr__(name: str) -> Any:
    if name not in _PUBLIC:
        raise AttributeError(f"module 'pyptr' has no attribute {name!r}")
    module, _, attribute = _PUBLIC[name].partition(":")
    found = globals()[name] = attrgetter(attribute)(import_module(f"pyptr.{module}"))
    return found


def __dir__() -> list[str]:
    return list({*globals(), *__all__})
