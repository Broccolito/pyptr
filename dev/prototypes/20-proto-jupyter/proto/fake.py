"""A scripted agent and a tiny evaluator: enough to exercise the notebook front end. Not for reuse."""

import ast
import base64
import io
import sys
import time
import traceback
from dataclasses import dataclass, field

from IPython import get_ipython
from IPython.utils.capture import capture_output


@dataclass
class Text:
    delta: str


@dataclass
class Call:
    code: str


@dataclass
class Result:
    code: str
    seconds: float
    outputs: list = field(default_factory=list)  # nbformat outputs
    failed: bool = False
    refused: bool = False


def figures():
    """Open figures as PNG, closed afterwards: ipykernel shows every open figure again when the cell ends."""
    plt = sys.modules.get("matplotlib.pyplot")
    for number in plt.get_fignums() if plt else ():
        figure, file = plt.figure(number), io.BytesIO()
        figure.savefig(file, format="png", bbox_inches="tight")
        plt.close(figure)
        yield {"image/png": base64.b64encode(file.getvalue()).decode(), "text/plain": "<Figure>"}


def rich(value):
    data, _ = get_ipython().display_formatter.format(value)
    return data


def run(code, ns):
    """Run code in `ns` and return nbformat outputs, as a notebook cell would show them."""
    start, error, value = time.monotonic(), None, None
    with capture_output() as caught:
        try:
            tree = ast.parse(code)
            last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
            exec(compile(tree, "<peter>", "exec"), ns)
            if last:
                value = eval(compile(ast.Expression(last.value), "<peter>", "eval"), ns)
        except Exception as e:
            error = e
    outputs = [
        {"output_type": "stream", "name": n, "text": t.splitlines(True)}
        for n, t in (("stdout", caught.stdout), ("stderr", caught.stderr))
        if t
    ]
    outputs += [{"output_type": "display_data", "data": o.data, "metadata": o.metadata or {}} for o in caught.outputs]
    if value is not None:
        outputs.append({"output_type": "execute_result", "data": rich(value), "metadata": {}})
        if hasattr(value, "savefig"):
            sys.modules["matplotlib.pyplot"].close(value)  # shown as the value, so not again as an open figure
    outputs += [{"output_type": "display_data", "data": d, "metadata": {}} for d in figures()]
    if error:
        frames = traceback.format_exception_only(error)
        outputs.append(
            {
                "output_type": "error",
                "ename": type(error).__name__,
                "evalue": str(error),
                "traceback": [f.rstrip() for f in frames],
            }
        )
    return Result(code, time.monotonic() - start, outputs, failed=error is not None)


SCRIPT = [
    "I will load the **measurements** and look at them first.\n\n| column | meaning |\n|---|---|\n| `dose` | mg per kg |\n| `response` | a.u. |\n",
    (
        "code",
        "import pandas as pd\ndf = pd.DataFrame({'dose': [1, 2, 4, 8], 'response': [2.1, 3.9, 8.2, 15.8]})\nprint(df.shape)\ndf",
    ),
    "The relation looks linear: $response \\approx 2 \\cdot dose$. One check, then a plot.\n",
    ("code", "df['wrong_column'].mean()"),
    ("code", "slope = (df.dose * df.response).sum() / (df.dose ** 2).sum()\nslope"),
    (
        "code",
        "import matplotlib.pyplot as plt\nfig, ax = plt.subplots(figsize=(4, 2.6))\nax.scatter(df.dose, df.response)\nax.plot(df.dose, slope * df.dose)\n_ = ax.set(xlabel='dose', ylabel='response')",
    ),
    ("ask", "import os\nos.remove('scratch.csv')", "Delete scratch.csv?"),
    "The slope is about **1.98** response units per mg/kg.\n\n```python\nresponse = slope * dose\n```\n\n- fitted through the origin\n- `df` and `slope` are in your session\n",
]


def agent(ns, ask, inbox, script=None, tokens_per_second=60):
    """Yield events as the real loop would. `ask(code, question)` returns text or None; `inbox` holds steers."""
    for step in script or SCRIPT:
        while inbox:
            yield Text(f"\n*Taken into account: {inbox.pop(0)}*\n\n")
        if isinstance(step, str):
            for word in step.split(" "):
                time.sleep(1 / tokens_per_second)
                yield Text(word + " ")
        elif step[0] == "code":
            yield Call(step[1])
            yield run(step[1], ns)
        else:
            yield Call(step[1])
            answer = ask(step[1], step[2])
            if answer in ("y", "yes"):
                yield run(step[1], ns)
            else:
                yield Result(step[1], 0.0, refused=True)
                yield Text(
                    f"\nNot deleted ({'nobody can answer here' if answer is None else 'you said ' + (answer or 'no')}).\n\n"
                )
