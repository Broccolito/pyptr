"""Dispatch on the class of the first argument, where a class can be registered by name before its package is imported."""

from __future__ import annotations

import functools
import weakref
from collections.abc import Callable
from typing import Any, Protocol


class Typed[**P, R](Protocol):
    """What `typed` makes."""

    __wrapped__: Callable[P, R]

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R: ...

    def register[F: Callable[..., Any]](self, *classes: type | str) -> Callable[[F], F]: ...

    def find(self, cls: type) -> Callable[..., R]: ...


def typed[**P, R](default: Callable[P, R]) -> Typed[P, R]:
    """Make `default` a function that dispatches on the class of its first argument.

    Like `functools.singledispatch`, but `register` also takes names, so a method for a pandas or
    numpy class costs no import. A name is the top package and the class name, wherever in the
    package the class is defined: `"pandas.DataFrame"`, `"numpy.ndarray"`. Subclasses inherit.

    Args:
        default: The function used when no registered class matches.

    Returns:
        The dispatching function, with `register(*classes_or_names)` and `find(cls)`.

    Examples:
        >>> @typed
        ... def describe(x): return type(x).__name__
        >>> @describe.register("pandas.DataFrame", dict)
        ... def _(x): return "table"
        >>> describe({})
        'table'
    """
    table: dict[Any, Callable[..., Any]] = {}
    found: weakref.WeakKeyDictionary[type, Callable[..., Any]] = weakref.WeakKeyDictionary()

    def find(cls: type) -> Callable[..., Any]:
        try:
            return found[cls]
        except KeyError:
            keys = (k for c in cls.__mro__ for k in (c, c.__module__.partition(".")[0] + "." + c.__name__))
            found[cls] = next((table[k] for k in keys if k in table), default)
            return found[cls]

    def register(*classes: type | str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def add(function: Callable[..., Any]) -> Callable[..., Any]:
            table.update(dict.fromkeys(classes, function))
            found.clear()
            return function

        return add

    @functools.wraps(default)
    def call(x: Any, /, *args: Any, **kwargs: Any) -> Any:
        return find(type(x))(x, *args, **kwargs)

    made: Any = call
    made.register, made.find = register, find
    return made
