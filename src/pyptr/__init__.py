"""pyptr: a coding agent that lives inside your Python session.

Everything public is imported on first use, so that `import pyptr` costs almost nothing.
"""

from importlib import import_module
from operator import attrgetter
from typing import Any

__version__ = "0.1.0"

_PUBLIC = {  # name: "module:attribute"
    **{
        name: f"{module}:{name}"
        for module, names in {
            "_gateway": "peter",
            "_session": "Session wait",
            "_store": "last sessions resume jobs usage",
            "_setup": "setup login logout load_env",
            "_config": "config trust",
            "_providers": "providers models",
            "_providers.fake": "fake",
            "_gate": "permissions risk",
            "_undo": "preimage",
            "_redact": "redact scrub",
            "_registry": "tool hook command provider policy prompt_block router",
            "_describe": "describe",
            "_system1": "prob Decision Decisions NoAnswer cache",
            "_mcp": "mcp mcp_add mcp_remove",
            "_mcp.server": "serve",
            "_app": "artifacts",
            "_notebook": "record export recordings",
            "_replaying": "replay turns",
            "_loops": "improve",
            "_team": "parallel agent agents Team",
            "_skills": "skills",
            "_plugins": "plugins",
            "_harness": "tailor Harness",
            "_coach": "coach",
            "_errors": "PyptrError ConfigError SetupError ProviderError PermissionDenied NobodyToAsk BudgetExceeded "
            "MaxTurns ReplayError NoAnswerError McpError Denied Cancelled",
            "_types": "Text Image Thinking ToolCall Usage Message ToolSpec ModelInfo Request Delta Provider ToolResult "
            "Tool Changes EvalResult Event Approval Answer Question UI",
        }.items()
        for name in names.split()
    },
    "registry": "_registry:listing",
    "describer": "_describe:describe.register",
    "prompt": "_prompt:preview",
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
