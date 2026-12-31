"""The chat in the terminal, and what a single call shows there."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .._session import Session
    from .._types import UI
    from .chat import Chat

_open: Chat | None = None


def run(session: Session | None = None, *, stdin: bool = False) -> Session | None:
    """Open the chat, and return when the person leaves it.

    Args:
        session: The session to go on with. None starts one on the caller's namespace.
        stdin: Read lines from standard input also when it is a terminal, without an input line of its own.

    Returns:
        The session, or None when no prompt was sent.

    Raises:
        ConfigError: A chat is open already.
    """
    global _open
    from .._errors import ConfigError

    if _open is not None:
        raise ConfigError("The chat is already open.")
    from .._gateway import peter
    from .._session import new_session
    from .._workspace import caller_frame, of_frame
    from .chat import Chat

    if session is None:
        session = new_session(ns=of_frame(caller_frame()))
        session.ns.setdefault("peter", peter)
    _open = Chat(session, plain=stdin)
    try:
        return _open.run()
    finally:
        _open = None


def ui(session: Session) -> UI | None:
    """The front end for a call: that of the open chat, or a rendering of this one call when a terminal shows it."""
    if _open is not None:
        return _open.renderer
    from .. import _config
    from .._evaluate import real_stdout

    person, verbose = _config.can_ask(), _config.get("verbose")
    if not (person if verbose is None else verbose) or not draws() or not real_stdout().isatty():
        return None
    from .plain import Inline
    from .render import Renderer

    return Renderer(Inline(), can_ask=person, how="")  # after the call the keys are those of Python


def draws() -> bool:
    """Whether rows can be drawn again in the terminal. Windows and dumb terminals get plain lines."""
    return os.name != "nt" and os.environ.get("TERM", "dumb") != "dumb"
