"""pyptr's exceptions. Every message says what happened and how to fix it."""

from __future__ import annotations

from typing import Any


class PyptrError(Exception):
    """Base of every error pyptr raises. `session` is the session it happened in, if any."""

    session: Any = None

    def __init__(self, message: str, *, hint: str | None = None, session: Any = None) -> None:
        super().__init__(message if hint is None else f"{message}\n{hint}")
        self.message = message
        self.hint = hint
        self.session = session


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
    """Raised inside agent code when the gate refuses an operation. Not an Exception, so agent code
    cannot swallow it by accident; the evaluator reports it."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Cancelled(BaseException):
    """Raised inside agent code when the run is cancelled or a call times out."""
