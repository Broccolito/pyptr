"""Only enough of describe() to test the choice by class name: one line for a value."""

from typed import typed


@typed
def describe(x):
    shape = getattr(x, "shape", None) or (len(x) if hasattr(x, "__len__") else "")
    return f"{type(x).__name__} {shape}".strip()


@describe.register("pandas.DataFrame")
def _(x):
    return f"DataFrame {len(x):,} x {x.shape[1]}: " + ", ".join(f"{c} {t}" for c, t in x.dtypes.items())


@describe.register("numpy.ndarray")
def _(x):
    return f"ndarray {x.dtype} " + " x ".join(map(str, x.shape))


@describe.register("torch.Tensor")
def _(x):
    return f"Tensor {x.dtype} {tuple(x.shape)} on {x.device}"
