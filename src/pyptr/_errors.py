"""pyptr's exceptions. Every message says what happened and how to fix it."""

from __future__ import annotations

import os
import warnings
from types import TracebackType
from typing import Any


def warn(text: str, category: type[Warning] = UserWarning) -> None:
    """A warning at the line of the person's code that called pyptr."""
    warnings.warn(text, category, stacklevel=2, skip_file_prefixes=(os.path.dirname(__file__),))


def outside(tb: TracebackType | None) -> TracebackType | None:
    """The traceback without pyptr's frames and those of a library that pyptr called: the message says what to do."""
    from ._workspace import place

    frames, inside, kept = [], False, None
    while tb:
        kind = place(tb.tb_frame.f_code.co_filename)
        inside = kind == "pyptr" or (inside and kind == "library")
        if not inside:
            frames.append(tb)
        tb = tb.tb_next
    for each in reversed(frames):
        kept = TracebackType(kept, each.tb_frame, each.tb_lasti, each.tb_lineno)
    return kept


class PyptrError(Exception):
    """Base of pyptr's own errors. A wrong argument can also raise TypeError or ValueError, and a missing file
    FileNotFoundError, as in Python. `session` is the session it happened in, if any. A pickled or copied error has no
    session."""

    session: Any = None

    def __init__(self, message: str, *, hint: str | None = None, session: Any = None) -> None:
        super().__init__(message if hint is None else f"{message}\n{hint}")
        self.message = message
        self.hint = hint
        self.session = session

    def _render_traceback_(self) -> list[str]:
        """What IPython and Jupyter show."""
        from ._workspace import shell

        lines: list[str] = shell().InteractiveTB.structured_traceback(type(self), self, outside(self.__traceback__))
        return lines

    def __reduce__(self) -> tuple[Any, ...]:
        return _rebuilt, (type(self), self.args, {**vars(self), "session": None})


def _rebuilt(cls: type[PyptrError], args: tuple[Any, ...], state: dict[str, Any]) -> PyptrError:
    """The error without a call of `__init__`, which wants other arguments than `args`."""
    error = cls.__new__(cls, *args)
    vars(error).update(state)
    return error


class ConfigError(PyptrError):
    """A setting, argument or file is wrong."""


class SetupError(ConfigError):
    """No usable model: a key, a login or consent is missing."""


class ProviderError(PyptrError):
    """The model call failed."""

    def __init__(
        self,
        message: str,
        *,
        provider: str = "",
        model: str = "",
        status: int | None = None,
        request_id: str | None = None,
        retryable: bool = False,
        **kw: Any,
    ) -> None:
        super().__init__(message, **kw)
        self.provider, self.model, self.status = provider, model, status
        self.request_id, self.retryable = request_id, retryable


class PermissionDenied(PyptrError):
    """An action needed approval and did not get it."""


class NobodyToAsk(PermissionDenied):
    """An approval or an answer was needed and no person can answer in this run."""


class BudgetExceeded(PyptrError):
    """The run reached a limit of `budget=`. `kind` is `tokens`, `cost` or `turns`, `limit` the limit and `used` what
    was used."""

    def __init__(self, message: str, *, kind: str, limit: float, used: float, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.kind, self.limit, self.used = kind, limit, used


class MaxTurns(PyptrError):
    """The run reached its maximum number of model requests."""


class ReplayError(PyptrError):
    """A recording is missing, stale or does not match the call."""


class NoAnswerError(PyptrError):
    """A decision model gave no usable answer and the value was used as if it had.

    With `uncertain="stop"`, `answers` holds all the answers and `index` the list of positions of the uncertain ones.
    """


class McpError(PyptrError):
    """An MCP server failed or refused."""


class Denied(BaseException):
    """Raised inside agent code when an operation is refused. Not an Exception, so that agent code cannot swallow it by
    accident."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Cancelled(BaseException):
    """Raised inside agent code when the run is cancelled or a call times out."""
