"""The names agent code sees, and where its assignments go."""

import ctypes
import sys

MISSING = object()


class Layer:
    """A namespace on top of another: reads see the parent's objects, assignments stay here.

    `ns` is a plain dict that holds the parent's names too. A dict subclass with __missing__, or a merged
    __builtins__, would avoid that copy (2 us per 1,000 names), but breaks class bodies, `"x" in globals()` and
    cloudpickle, and makes every global lookup slower.
    """

    def __init__(self, parent, own=()):
        self.parent, self.base = parent, {}
        self.ns = dict(own)
        self.refresh()

    def own(self):
        return {k: v for k, v in self.ns.items() if self.base.get(k, MISSING) is not v}

    def refresh(self):
        """Before each call: take over what changed in the parent."""
        own, self.base = self.own(), dict(self.parent)
        for name in self.ns.keys() - self.base.keys() - own.keys():
            del self.ns[name]
        self.ns.update(self.base | own)

    def trim(self):
        """At the end of a sub-agent: let go of the parent's objects, except those its functions use."""
        own = self.own()
        keep = used_names(own.values(), self.ns) | {"__name__", "__builtins__"}
        for name in self.ns.keys() - own.keys() - keep:
            del self.ns[name]
        self.base = {k: v for k, v in self.base.items() if k in self.ns}


def used_names(values, ns):
    """The global names that functions and classes among `values` use, and those that these use."""
    names, todo = set(), list(values)
    while todo:
        x = todo.pop()
        if isinstance(x, type) and x.__module__ == ns.get("__name__"):
            todo += vars(x).values()
        code = getattr(getattr(x, "__func__", x), "__code__", None)
        codes = [code] if code else []
        while codes:
            code = codes.pop()
            new = {n for n in code.co_names if n in ns} - names
            names |= new
            todo += [ns[n] for n in new]
            codes += [c for c in code.co_consts if hasattr(c, "co_names")]
    return names


def of_frame(frame):
    """The namespace of a caller: its globals, or, inside a function, a layer that holds its variables."""
    if frame.f_locals is frame.f_globals:
        return frame.f_globals
    return Layer(frame.f_globals, frame.f_locals)


def write_back(frame, before, ns):
    """Give the variables of a running function the values that agent code assigned."""
    code = frame.f_code
    names = {*code.co_varnames, *code.co_cellvars, *code.co_freevars}
    new = {n: ns[n] for n in names if n in ns and ns[n] is not before.get(n, MISSING)}
    frame.f_locals.update(new)
    if sys.version_info < (3, 13):  # before PEP 667 f_locals was a copy
        ctypes.pythonapi.PyFrame_LocalsToFast(ctypes.py_object(frame), ctypes.c_int(0))
    return new
