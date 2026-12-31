---
title: "Turn a result into an app"
description: "An agent builds a Shiny app on the table in memory, keeps each version, and you serve it to yourself without exporting anything."
---

# Turn a result into an app

A table of differential expression is finished, and the question in every meeting is where to put the
cut-off. An app with two inputs answers that better than ten versions of a table. `peter.app()` serves
a [Shiny for Python](https://shiny.posit.co/py/) app from a thread of your own Python process, on the
objects themselves: there is no export, no second copy of the data to keep in step and no server to
set up.

It needs the [extra](../index.md#installation) `pyptr[app]`. The example runs offline: `pyptr.fake()` replies from a script in
the place of a model.

## The result

```python
import pandas as pd
import pyptr
from pyptr import peter

genes = pd.DataFrame({
    "gene": ["HBB", "EPAS1", "VEGFA", "ACTB", "EGLN1", "CA9"],
    "log2fc": [0.2, 1.9, 2.4, -0.1, -1.3, 3.1],
    "padj": [0.61, 0.004, 0.0002, 0.93, 0.03, 0.00001],
})
```

## Ask for the app

The agent writes one file and starts it. This is the whole exchange, with the file that the model wrote
in the middle:

```python
first = '''
from shiny import App, reactive, render, ui

app_ui = ui.page_sidebar(
    ui.sidebar(
        ui.input_numeric("fold", "Least change (log2)", 1, step=0.5),
        ui.input_numeric("padj", "Largest adjusted p", 0.05, step=0.01),
    ),
    ui.value_box("Genes kept", ui.output_text("n")),
    ui.card(ui.card_header("Genes"), ui.output_data_frame("table")),
    title="Differential expression",
    fillable=False,
)

def server(input, output, session):
    @reactive.calc
    def kept():
        large = genes.log2fc.abs() >= input.fold()
        return genes[large & (genes.padj <= input.padj())]

    @render.text
    def n():
        return f"{len(kept())} of {len(genes)}"

    @render.data_frame
    def table():
        return render.DataGrid(kept().sort_values("padj"))

app = App(app_ui, server)
'''
file = ".pyptr/artifacts/genes/app.py"
code = "page = peter.app('genes')\npeter.ret(page)\npage"
serve = {"name": "python", "args": {"code": code}}
model = pyptr.fake([
    {"name": "write", "args": {"path": file, "content": first}},
    serve,
    "The app is running. Its address is in the result.",
])
session = peter("Build an app on genes, an input per cut-off.", genes, model=model)
app = session.value
print(app.version, app.running, app.checks["launch"], app.errors)
```

```text
1 True True []
```

The last line of the agent's code shows `page`, so the model reads what the checks of the app found, too.
`app.url` is the address, and in a Python session with a person the page opens in the browser. The address holds
a token and answers on this computer only.

The file has no line that loads data. `genes` is the object that had this name in your Python session when the app
started.

## Change it, and go back

A follow-up edits the file and serves it again. Every call of `peter.app()` keeps the file as a new
version:

```python
change = {"oldText": 'adjusted p", 0.05', "newText": 'adjusted p", 0.01'}
session("Start with a cut-off of 0.01 for p.", model=pyptr.fake([
    {"name": "edit", "args": {"path": file, "edits": [change]}},
    serve,
    "Done: version 2 starts at 0.01.",
]))
print("version", session.value.version, "runs:", session.value.running)
print("version", app.version, "runs:", app.running)
```

```text
version 2 runs: True
version 1 runs: False
```

The meeting preferred the first one:

```python
app = pyptr.artifacts("genes", version=1)
print(app.version, app.running)
```

```text
1 True
```

Each version keeps its file, not the objects. To bring the app back tomorrow in a new Python process, load `genes`
first, for example by replaying the notebook, then run `pyptr.artifacts("genes", open=True)`. Stop it when you
are done; it also ends with the process:

```python
app.stop()
[(row["id"], row["version"], row["running"]) for row in pyptr.artifacts()]
```

```text
[('genes', 1, False)]
```

## With a real model

```python no-run
session = peter("Build an app on genes: a volcano plot, an input for each cut-off, "
                "and a table of the genes kept.", genes)
session("Label the ten genes with the smallest p in the plot.")
```

When Playwright and a browser are installed, pyptr loads the page, takes a picture of it and shows both the
picture and the errors to the model, which can then repair what it sees. Without them only the start and
the address are checked, so look at the page yourself.

Things to try next:

- Any ASGI application works: `peter.app("genes", my_app)` serves an object that you made, without versions.
- Ask for a fixed page, such as a report with its data in it: the agent writes `page.html` in the folder of a
  new app, and `peter.app()` serves it as it is.
- Record the session with `pyptr.record()`, so that the notebook shows how the app came about.

## Limits

- The app runs in your process: a slow computation in it competes with your own, and an app that changes an
  object changes yours.
- It is for you and this computer. To give an app to others, deploy the file with Shiny's own tools, and
  have it load the data that it finds in your Python session here.
- A version keeps the file of the app and not its data: a new Python process needs the objects again.

[Tools and apps](../guide/tools-and-apps.md) has the details of versions and checks.
