"""A coding agent that lives inside your Python session.

- `pyptr.setup()` connects a model.
- `pyptr.peter("Fit a curve to df")` gives Peter a task, and `pyptr.peter()` opens the chat.
- `pyptr.config()` shows the settings.

The guide: https://broccolito.github.io/pyptr/
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

__version__ = "0.1.0"

_PUBLIC = {  # name: "module:attribute", imported on first use: `import pyptr` costs almost nothing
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
            "_describe": "describe describer",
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
    "prompt": "_prompt:preview",
}

__all__ = list(_PUBLIC)

_PUBLIC["load_ipython_extension"] = "_jupyter:load_ipython_extension"  # only for `%load_ext pyptr`


if TYPE_CHECKING:  # what a type checker and an editor see: the names of _PUBLIC with their types
    from ._app import artifacts as artifacts
    from ._coach import coach as coach
    from ._config import config as config
    from ._config import trust as trust
    from ._describe import describe as describe
    from ._describe import describer as describer
    from ._errors import BudgetExceeded as BudgetExceeded
    from ._errors import Cancelled as Cancelled
    from ._errors import ConfigError as ConfigError
    from ._errors import Denied as Denied
    from ._errors import MaxTurns as MaxTurns
    from ._errors import McpError as McpError
    from ._errors import NoAnswerError as NoAnswerError
    from ._errors import NobodyToAsk as NobodyToAsk
    from ._errors import PermissionDenied as PermissionDenied
    from ._errors import ProviderError as ProviderError
    from ._errors import PyptrError as PyptrError
    from ._errors import ReplayError as ReplayError
    from ._errors import SetupError as SetupError
    from ._gate import permissions as permissions
    from ._gate import risk as risk
    from ._gateway import peter as peter
    from ._harness import Harness as Harness
    from ._harness import tailor as tailor
    from ._jupyter import load_ipython_extension as load_ipython_extension
    from ._loops import improve as improve
    from ._mcp import mcp as mcp
    from ._mcp import mcp_add as mcp_add
    from ._mcp import mcp_remove as mcp_remove
    from ._mcp.server import serve as serve
    from ._notebook import export as export
    from ._notebook import record as record
    from ._notebook import recordings as recordings
    from ._plugins import plugins as plugins
    from ._prompt import preview as _preview
    from ._providers import models as models
    from ._providers import providers as providers
    from ._providers.fake import fake as fake
    from ._redact import redact as redact
    from ._redact import scrub as scrub
    from ._registry import command as command
    from ._registry import hook as hook
    from ._registry import listing as _listing
    from ._registry import policy as policy
    from ._registry import prompt_block as prompt_block
    from ._registry import provider as provider
    from ._registry import router as router
    from ._registry import tool as tool
    from ._replaying import replay as replay
    from ._replaying import turns as turns
    from ._session import Session as Session
    from ._session import wait as wait
    from ._setup import load_env as load_env
    from ._setup import login as login
    from ._setup import logout as logout
    from ._setup import setup as setup
    from ._skills import skills as skills
    from ._store import jobs as jobs
    from ._store import last as last
    from ._store import resume as resume
    from ._store import sessions as sessions
    from ._store import usage as usage
    from ._system1 import Decision as Decision
    from ._system1 import Decisions as Decisions
    from ._system1 import NoAnswer as NoAnswer
    from ._system1 import cache as cache
    from ._system1 import prob as prob
    from ._team import Team as Team
    from ._team import agent as agent
    from ._team import agents as agents
    from ._team import parallel as parallel
    from ._types import UI as UI
    from ._types import Answer as Answer
    from ._types import Approval as Approval
    from ._types import Changes as Changes
    from ._types import Delta as Delta
    from ._types import EvalResult as EvalResult
    from ._types import Event as Event
    from ._types import Image as Image
    from ._types import Message as Message
    from ._types import ModelInfo as ModelInfo
    from ._types import Provider as Provider
    from ._types import Question as Question
    from ._types import Request as Request
    from ._types import Text as Text
    from ._types import Thinking as Thinking
    from ._types import Tool as Tool
    from ._types import ToolCall as ToolCall
    from ._types import ToolResult as ToolResult
    from ._types import ToolSpec as ToolSpec
    from ._types import Usage as Usage
    from ._undo import preimage as preimage

    prompt = _preview
    registry = _listing
else:

    def __getattr__(name: str) -> Any:
        if name not in _PUBLIC:
            raise AttributeError(f"module 'pyptr' has no attribute {name!r}")
        module, _, attribute = _PUBLIC[name].partition(":")
        found = globals()[name] = getattr(import_module(f"pyptr.{module}"), attribute)
        return found


def __dir__() -> list[str]:
    return list({*globals(), *__all__})
