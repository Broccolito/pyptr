"""Put back the objects that agent code changed.

undo = Undo(tree, ns)      # before the call: keeps the bindings, copies what the code can change in place
...
undo.done(ns)              # after it: keeps only what did change
undo.names, undo.changed   # {name: (old, new)} assigned or deleted; names whose object changed in place
undo.missed                # {name: why it cannot be undone}
undo.swap(ns)              # undo; again: redo
"""

import ast
import builtins
import collections
import functools
import sys
import types
from collections import namedtuple
from operator import is_

from typed import typed
from workspace import MISSING, used_names

BUDGET = 1_000_000_000  # bytes copied for the names a call can change
CHEAP = 16_000_000  # bytes copied for the names it only reads


# How to save one object. size: bytes copied, or what takes as long. copy: its content. put: content back into the same object.
# same: whether the object still has this content. parts: the objects in the content.
How = namedtuple("How", "size copy put same parts", defaults=[lambda content: ()])


def _items_size(x):
    return 4000 + 64 * len(x)


def _same_items(x, old):
    return len(x) == len(old) and all(map(is_, x, old))


def _put_items(x, old):
    x[:] = old


def _dict_put(x, old):
    base = collections.OrderedDict if isinstance(x, collections.OrderedDict) else dict
    base.clear(x)
    base.update(x, old)


def _dict_same(x, old):
    return _same_items(x, old) and _same_items(x.values(), old.values())


def _set_put(x, old):
    x.clear()
    x.update(old)


def _slots(cls):
    named = [vars(c).get("__slots__", ()) for c in cls.__mro__]
    return {s for names in named for s in ((names,) if isinstance(names, str) else names)} - {"__dict__", "__weakref__"}


def _fields(x):
    return dict(getattr(x, "__dict__", {})) | {s: getattr(x, s) for s in _slots(type(x)) if hasattr(x, s)}


def _put_fields(x, old):
    for name in _fields(x).keys() - old.keys():
        object.__delattr__(x, name)
    slots = _slots(type(x))
    for name, value in old.items():
        if name in slots:
            object.__setattr__(x, name, value)  # also where the class is frozen
        else:
            vars(x)[name] = value


def _object(x):
    if isinstance(x, collections.abc.Iterator) or not (hasattr(x, "__dict__") or hasattr(type(x), "__slots__")):
        return "its content cannot be copied"
    return How(
        lambda x: _items_size(_fields(x)), _fields, _put_fields, lambda x, old: _dict_same(_fields(x), old), dict.values
    )


@typed
def how(x):
    """The How of an object, None for one that never changes, or a text that says why it cannot be saved."""
    return _object(x)


def _register(classes, way):
    how.register(*classes)(way if isinstance(way, types.FunctionType) else lambda x: way)


_register(
    [type(None), bool, int, float, complex, str, bytes, range, slice, type, frozenset, "types.GenericAlias", "enum.Enum",
     types.FunctionType, types.BuiltinFunctionType, types.MethodType, "functools.partial", "datetime.date", "datetime.time",
     "datetime.timedelta", "datetime.tzinfo", "decimal.Decimal", "fractions.Fraction", "pathlib.PurePath", "re.Pattern", "re.Match",
     "weakref.ReferenceType", "numpy.generic", "numpy.dtype", "numpy.ufunc", "pandas.Index", "pandas.Timestamp", "pandas.Timedelta",
     "polars.LazyFrame", "polars.Expr", "pyarrow.Table", "pyarrow.Array", "pyarrow.ChunkedArray", "torch.dtype", "torch.device"],
    None,
)  # fmt: skip
_register([tuple], How(lambda x: 0, None, None, None, iter))
_register(
    [list, collections.deque], How(_items_size, list, lambda x, old: (x.clear(), x.extend(old)), _same_items, iter)
)
_register([bytearray, "array.array"], How(len, lambda x: x[:], _put_items, lambda x, old: x == old))
_register([dict], How(_items_size, dict.copy, _dict_put, _dict_same, dict.values))
_register([set], How(_items_size, set.copy, _set_put, lambda x, old: x == old))
_register(
    [types.ModuleType],
    How(lambda x: _items_size(vars(x)), lambda x: dict(vars(x)), _put_fields, lambda x, old: _dict_same(vars(x), old)),
)


@how.register("numpy.ndarray")
def _array(x):
    import numpy

    def same(x, old):
        if (x.shape, x.dtype) != (old.shape, old.dtype):
            return False
        x, old = numpy.atleast_1d(x), numpy.atleast_1d(old)
        try:
            x, old = (numpy.ravel(a, "K").view("u1") for a in (x, old))  # bytes: NaN equals itself, and it is fast
        except (TypeError, ValueError):
            return bool((x == old).all())
        return all(numpy.array_equal(x[i : i + 2**20], old[i : i + 2**20]) for i in range(0, len(x), 2**20))

    def put(x, old):
        if x.shape != old.shape:
            x.resize(old.shape, refcheck=False)
        x[...] = old

    return How(lambda x: x.nbytes, lambda x: x.copy(order="K"), put, same) if x.flags.writeable else None


@how.register("numpy.Generator")
def _rng(x):
    return How(
        lambda x: 0,
        lambda x: x.bit_generator.state,
        lambda x, old: setattr(x.bit_generator, "state", old),
        lambda x, old: repr(x.bit_generator.state) == repr(old),
    )


@how.register("torch.Tensor")
def _tensor(x):
    import torch

    def put(x, old):
        with torch.no_grad():
            x.data = old if x.shape != old.shape else x.data.copy_(old)

    return How(lambda x: x.element_size() * x.nelement(), lambda x: x.detach().clone(), put, torch.equal)


@how.register("pandas.DataFrame", "pandas.Series")
def _pandas(x):
    import pandas

    lazy = int(pandas.__version__.partition(".")[0]) >= 3 or pandas.options.mode.copy_on_write is True

    def same(x, old):
        old, attrs = old["_mgr"], old["_attrs"]
        return (
            x.attrs == attrs
            and len(x._mgr.blocks) == len(old.blocks)
            and all(a.is_(b) and a.names == b.names for a, b in zip(x._mgr.axes, old.axes, strict=True))
            and (
                all(a.refs is b.refs for a, b in zip(x._mgr.blocks, old.blocks, strict=True))
                if lazy
                else x._mgr.equals(old)
            )
        )

    size = (lambda x: 0) if lazy else lambda x: int(x.memory_usage().sum() if x.ndim == 2 else x.memory_usage())
    return How(size, lambda x: dict(vars(x.copy(deep=not lazy))), _put_fields, same)


@how.register("polars.DataFrame", "polars.Series")
def _polars(x):
    def same(x, old):
        return x.equals(x._from_pydf(old["_df"]) if "_df" in old else x._from_pyseries(old["_s"]))

    # copying is free, comparing is not
    return How(lambda x: x.estimated_size() // 8, lambda x: dict(vars(x.clone())), _put_fields, same)


# What code can change

# These change their receiver and arguments, also in the packages below
METHODS = frozenset(
    """append appendleft extend extendleft insert pop popleft popitem remove clear sort reverse rotate update setdefault
    add discard difference_update intersection_update symmetric_difference_update move_to_end subtract fill itemset
    partition put resize setflags setfield byteswap shuffle at drop_in_place insert_column replace_column fit partial_fit
    fit_transform fit_predict set_params""".split()
)
FUNCTIONS = frozenset(
    """place put putmask copyto fill_diagonal shuffle setattr delattr setitem delitem heappush heappop heapify heapreplace
    heappushpop insort insort_left insort_right""".split()
)
# Everything else in these does not. Any other call may.
QUIET = sys.stdlib_module_names | frozenset(
    """numpy pandas polars pyarrow scipy matplotlib seaborn plotly altair duckdb sklearn statsmodels networkx sympy PIL
    requests httpx IPython""".split()
)
_CODE = types.ModuleType, types.FunctionType, types.BuiltinFunctionType, type
_NEW = ast.BinOp, ast.UnaryOp, ast.Compare, ast.Lambda, ast.JoinedStr  # expressions that make a new object


class _Reader:
    """The names whose objects the code reads, and those whose objects it can change in place."""

    def __init__(self, tree, ns):
        self.ns, self.known = ns, collections.ChainMap({}, ns, vars(builtins))
        self.objects = {}  # label: object. A label is a name, or a path through modules such as plt.rcParams
        self.read, self.written, aliases = set(), set(), []
        for node in ast.walk(tree):
            match node:
                case ast.Name(ctx=ast.Load()):
                    self.read.add(self.label(node)[0])
                case ast.Attribute(ctx=ast.Load()):
                    self.read.add(self.label(node)[0])
                case ast.Attribute() | ast.Subscript(ctx=ast.Store() | ast.Del()):  # x.a = 1, x[0] = 1, del x[0]
                    label = self.label(node.value)[0]
                    self.written |= {label} if label else self.roots(node.value)
                case ast.Assign():
                    aliases += [(target, node.value) for target in node.targets]
                case ast.AugAssign():
                    self.written |= self.roots(node.target)
                case ast.NamedExpr() | ast.AnnAssign():
                    aliases.append((node.target, node.value))
                case ast.For() | ast.AsyncFor() | ast.comprehension():
                    aliases.append((node.target, node.iter))
                case ast.withitem():
                    aliases.append((node.optional_vars, node.context_expr))
                case ast.Import() | ast.ImportFrom():
                    self.imported(node)
                case ast.Call():
                    self.called(node)
        links = [
            (name.id, self.roots(value))
            for target, value in aliases
            if target and value
            for name in ast.walk(target)
            if isinstance(name, ast.Name)
        ]
        size = -1
        while size != len(self.written):  # what is done to `y` after `y = x[1:]` is done to `x`
            size = len(self.written)
            self.written.update(*(roots for name, roots in links if name in self.written))

    def label(self, node):
        """(label, object, whether the expression is that object) of what an expression starts from.

        `df` for df.loc[0, "a"], `plt.rcParams` for plt.rcParams["x"]: a path through modules is followed.
        """
        path = []
        while isinstance(node, ast.Attribute | ast.Subscript | ast.Starred | ast.Await):
            path.append(getattr(node, "attr", None))
            node = node.value
        if not isinstance(node, ast.Name):
            return None, None, False
        label, x = node.id, self.known.get(node.id, MISSING)
        while path and isinstance(x, types.ModuleType) and path[-1] in vars(x):
            name = path.pop()
            label, x = f"{label}.{name}", vars(x)[name]
        self.objects[label] = x
        return label, x, not path

    def roots(self, node):
        """The labels of the objects that the value of an expression may be, hold or share memory with."""
        found, todo = set(), [node]
        while todo:
            node = todo.pop()
            label, x, _ = self.label(node)
            if label and not isinstance(x, _CODE):
                found.add(label)
            elif not label and not isinstance(node, _NEW):
                todo += ast.iter_child_nodes(node)
        return found

    def imported(self, node):
        for a in node.names:
            if isinstance(node, ast.ImportFrom):
                x = getattr(sys.modules.get(node.module or ""), a.name, None) or types.ModuleType(node.module or "")
            else:
                name = a.name if a.asname else _package(a.name)
                x = sys.modules.get(name) or types.ModuleType(name)
            self.known[a.asname or _package(a.name)] = x

    def called(self, node):
        """A call can change its receiver and its arguments, unless it is known not to."""
        _, x, exact = self.label(node.func)
        if not self.harmless(node.func, x, exact):
            self.written |= self.roots(node)
        if exact and isinstance(x, types.FunctionType) and x.__module__ == self.ns.get("__name__"):
            for name in used_names([x], x.__globals__):
                self.objects[name] = x.__globals__[name]
                self.written.add(name)
        for k in node.keywords:
            if k.arg == "inplace" and getattr(k.value, "value", True):
                self.written |= self.roots(node.func)
            elif k.arg == "out":
                self.written |= self.roots(k.value)

    def harmless(self, func, x, exact):
        name = getattr(func, "attr", getattr(func, "id", "_"))
        if name.endswith("_") or x is MISSING:  # torch marks methods that work in place with _
            return False
        if isinstance(x, types.ModuleType):  # a function of a module that is not imported yet
            return name not in FUNCTIONS and _package(x.__name__) in QUIET
        if exact:  # a function
            home = getattr(x, "__module__", None) or type(x).__module__
            return name not in FUNCTIONS and _package(home) in QUIET
        home = _package(type(x).__module__)  # a method of `x` or of something in it
        return name not in METHODS and (name in _known_methods() or home in QUIET and home != "builtins")


def _package(module):
    return module.partition(".")[0]


def _known_methods():
    loaded = [vars(sys.modules[m]) for m in ("numpy", "pandas", "polars") if m in sys.modules]
    classes = [m[c] for m in loaded for c in ("ndarray", "DataFrame", "Series") if c in m]
    return _methods(str, dict, list, set, tuple, *classes)


@functools.cache
def _methods(*classes):
    return frozenset().union(*map(dir, classes))


# One call

_FIXED = frozenset({int, float, str, bool, type(None), bytes, complex})


class Saved:
    __slots__ = "content", "how", "labels", "x"

    def __init__(self, x, way, label):
        self.x, self.how, self.content, self.labels = x, way, way.copy(x), {label}

    def swap(self):
        now = self.how.copy(self.x)
        self.how.put(self.x, self.content)
        self.content = now


def _visible(ns):
    return {k: v for k, v in ns.items() if not k.startswith("__")}


class Undo:
    def __init__(self, code, ns, budget=BUDGET, cheap=CHEAP):
        self.before, self.saved, self.missed, self.names, self.changed = _visible(ns), {}, {}, {}, set()
        code = _Reader(ast.parse(code) if isinstance(code, str) else code, ns)
        self.left = budget
        for label in sorted(code.written):
            self._save(label, code.objects.get(label, MISSING), self.missed)
        self.left = min(cheap, self.left)
        for label in sorted(code.read - code.written - {None}):
            self._save(label, code.objects[label], {})

    def _save(self, label, x, missed):
        if x is MISSING or label not in self.before and "." not in label:
            return
        if isinstance(x, types.ModuleType) and missed is not self.missed:
            return
        todo, mine = [x], []
        while todo:
            x = todo.pop()
            if id(x) in self.saved:
                self.saved[id(x)].labels.add(label)
                continue
            way = how(x)
            if way is None:
                continue
            if isinstance(way, str):
                missed.setdefault(label, f"{type(x).__name__}: {way}")
                continue
            size = way.size(x)
            if size > self.left:
                missed[label] = (
                    f"too large to copy ({size / 1e6:,.0f} MB)"
                    if not mine
                    else f"holds more than {len(mine):,} objects"
                )
                for key in mine:  # all of it or nothing
                    del self.saved[key]
                return
            self.left -= size
            content = x
            if way.copy:
                self.saved[id(x)] = saved = Saved(x, way, label)
                mine.append(id(x))
                content = saved.content
            todo += [p for p in way.parts(content) if type(p) not in _FIXED]

    def done(self, ns):
        """After the call: forget what did not change."""
        after = _visible(ns)
        self.names = {
            k: (self.before.get(k, MISSING), after.get(k, MISSING))
            for k in [*self.before, *(after.keys() - self.before.keys())]
        }
        self.names = {k: v for k, v in self.names.items() if v[0] is not v[1]}
        self.saved = [s for s in self.saved.values() if not s.how.same(s.x, s.content)]
        self.changed = set().union(*(s.labels for s in self.saved)) - self.names.keys()
        del self.before
        return self

    def swap(self, ns):
        """Undo, or redo. Returns the names that were assigned again since, which stay as they are."""
        for saved in self.saved:
            saved.swap()
        kept = {k for k, (_, new) in self.names.items() if ns.get(k, MISSING) is not new}
        for name in self.names.keys() - kept:
            old, new = self.names[name]
            if old is MISSING:
                ns.pop(name, None)
            else:
                ns[name] = old
            self.names[name] = new, old
        return kept
