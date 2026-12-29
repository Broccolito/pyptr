---
name: shiny-python
description: "Build Shiny for Python apps on live objects with peter.app(): sidebar layouts, cards, value boxes, readable plots and tables, keyboard access."
license: Apache-2.0
---

# Shiny for Python apps

Write `.pyptr/artifacts/<id>/app.py` (id: lower-case letters, digits, `-`), then run `a = peter.app("<id>")` in python and print `a`. Each call keeps a new version and serves it at a new address with a token: give the user the address of the last one. When a check says FAILED, `a.errors` has a line, or the screenshot looks wrong, change the file with edit (not a rewrite) and call `peter.app("<id>")` again.

## Rules for app.py

- One file that assigns `app = App(app_ui, server)`. The objects of the session are there under their names, as they are when the app starts. Read no files, and never call `run_app()` or install packages.
- Keep the data small: make the table that the app shows first, and check it with `peter.describe(x)`.
- Start a dashboard with `ui.page_sidebar(ui.sidebar(...), ..., title=..., fillable=False)`. With `fillable=False` the main area can shrink beside an open sidebar.
- Put inputs in the sidebar, key figures in `ui.value_box()` inside `ui.layout_columns(..., fill=False)`, and each plot or table in a `ui.card(ui.card_header(...), ..., full_screen=True)`. Nest no cards or pages.
- Filter once, in a `@reactive.calc`, and use its result in every output.
- Handle the empty cases: `req(input.gene())` waits for an input, and a filter that leaves no row gets a sentence that says so.
- Plots: `ui.output_plot("p", height="300px")` and a `@render.plot` that returns a matplotlib figure. Use plotly only if it is installed.
- Write no CSS or JavaScript of your own.

## Reading and keyboard

- Give every input a visible label and every plot an `alt` text: `@render.plot(alt="Expression by cell type")`.
- Show tables with `render.DataGrid(df, height="400px")`: they scroll in their own area, and the keyboard reaches the rows.
- Use `ui.input_numeric()` for an exact threshold, and a slider for a value that is found by eye.
- Never let colour alone carry the meaning: label the groups, or use markers too.
- Cards have to fit at 320, 768 and 1440 pixels. `ui.layout_columns(..., col_widths={"sm": 12, "lg": 6})` stacks them on a small screen.

## Example

```python
from shiny import App, reactive, render, ui

app_ui = ui.page_sidebar(
    ui.sidebar(ui.input_text("gene", "Gene")),
    ui.layout_columns(ui.value_box("Markers shown", ui.output_text("n")), fill=False),
    ui.card(ui.card_header("Top markers"), ui.output_ui("none"), ui.output_data_frame("top"), full_screen=True),
    title="Markers",
    fillable=False,
)


def server(input, output, session):
    @reactive.calc
    def shown():
        return markers[markers["gene"].str.contains(input.gene(), case=False, regex=False)]

    @render.text
    def n():
        return str(len(shown()))

    @render.ui
    def none():
        return None if len(shown()) else "No marker matches the search."

    @render.data_frame
    def top():
        return render.DataGrid(shown().head(20), height="400px")


app = App(app_ui, server)
```

For a page without a server, write `page.html` in the same folder instead.
