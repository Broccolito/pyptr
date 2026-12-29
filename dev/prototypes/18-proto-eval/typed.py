"""functools.singledispatch, but a class can be registered by name before its package is imported."""

import functools
import weakref


def typed(default):
    """
    @typed
    def describe(x): ...
    @describe.register("pandas.DataFrame")      # package and class, wherever in the package it is defined
    def _(x): ...
    """
    table, found = {}, weakref.WeakKeyDictionary()

    def find(cls):
        try:
            return found[cls]
        except KeyError:
            keys = (k for c in cls.__mro__ for k in (c, f"{c.__module__}".partition(".")[0] + "." + c.__name__))
            found[cls] = next((table[k] for k in keys if k in table), default)
            return found[cls]

    def register(*classes):
        def add(function):
            table.update(dict.fromkeys(classes, function))
            found.clear()
            return function

        return add

    @functools.wraps(default)
    def call(x, *args, **kwargs):
        return find(type(x))(x, *args, **kwargs)

    call.register, call.find = register, find
    return call
