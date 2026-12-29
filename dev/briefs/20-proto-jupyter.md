# Prototype 20: Jupyter front end, notebook recording, serving from a live session

Covers D12, D20 and D24 (contract units C6 `_notebook`, C8 `_mcp/server`, C10 `_jupyter`).
Code: `dev/prototypes/20-proto-jupyter/proto/` (reusable) and `drive/` (the checks that produced every result below).
`fake.py` is a scripted agent and is not meant for reuse.

| File | Lines | Becomes |
|---|---|---|
| `cell.py` | 160 | `_jupyter.py`: live display, folds, `ask()`, stop button, `defang()` |
| `magics.py` | 124 | `_jupyter.py`: magics, event renderer, chat in a cell |
| `notebook.py` | 78 | `_notebook.py`: append-only `.ipynb` writer |
| `mainthread.py` | 75 | `_lane.py` or `_mcp/server.py`: idle main thread |
| `server.py` | 117 | `_mcp/server.py`: only the thread and dispatch pattern is of interest |

Tested with JupyterLab 4.7.0 in headless Chrome (real server, real clicks, screenshots looked at), ipykernel 7.4.0 on
Python 3.13 and ipykernel 6.29.5 with IPython 8.39 on 3.11; terminals through a pty on 3.11, 3.13 (new and basic REPL),
3.15.3 free-threaded, and IPython 9.19; nbclient 0.11, nbformat 5.11, nbconvert 7.18. VS Code 1.151 was not driven: its
Markdown renderer module was loaded in Chrome, and the rest was read in the source of its Jupyter extension 2025.9.1.
The machine had a load average of 200 to 400, so times are upper bounds.

## 1. Results

| Question | Answer |
|---|---|
| Stream Markdown into the cell | Works. One `display_id` per block, updated at most 10 times a second |
| Saved size | 11 outputs, 5.2 kB of text plus a 17 kB figure, for 4 text blocks, 5 tool calls, 1 question. No update history |
| Folded tool calls | `<details>` inside `text/markdown` renders in JupyterLab, nbconvert HTML and VS Code's renderer |
| Light and dark | Correct in both with no colour of our own |
| Approvals | Kernel input box, with our own `ask()`, not `input()` (trap 1) |
| Nobody to ask (a client without input, as nbconvert and nbclient) | `ask()` returns None at once; the run goes on unattended |
| Stop button | First press pauses and asks; second press ends the run and the queued cells |
| Steer while the cell runs | Pause box: sound. Subshell console: sound, but only if opened before. The rest: section 3 |
| Figures shown once | Yes for open figure, `plt.show()`, `fig` as last value, two figures; none again in the next cell |
| Notebook without nbformat | Valid, and byte-identical to `nbformat.writes()` plus a newline |
| Run it again | nbclient: 5.6 s, same outputs. JupyterLab "Restart Kernel and Run All Cells": same outputs, goes past the tagged error |
| Served code on the main thread, idle | Medians: kernel 0.3 to 0.8 ms, IPython terminal 0.5 to 5 ms, plain Python about 100 ms |
| Served code while busy | Not run. Waits 5 s, then says busy, and is never run later |

## 2. Recommended Jupyter front end

**Blocks.** Text and tool calls alternate, each in its own display. Only the last one is updated.
A single display for the whole run closes every fold the person opened, 10 times a second.
JupyterLab hides everything after 50 outputs, so after 40 blocks the rest shares one display
(60 texts and 60 calls: 40 outputs, 142 updates, 0.7 MB sent).

**Fold.** Title `python · <first code line> · 1.9s`, or `· failed · 0.0s`, `· refused`, `· waiting for you` (then open, so the
person sees the code they approve). Body: code fence, `---`, output fence. Blank lines around each part make it Markdown
everywhere. A fence must be longer than any run of backticks inside. The title is HTML-escaped.

**Cost.** An 11 kB answer at 80 words a second sends 3.3 MB in 33 s because each update carries the whole block twice
(`text/markdown` and `text/plain`). Sending `text/plain` only when the block closes halves it. One update takes 0.5 ms.

**Model text must be defanged. This is a security rule, not polish.** JupyterLab runs `<script>` and `onerror` found in the `text/markdown`
output of a cell the person has just run (and again after save and reload on the same server). The test script made a request to the
Jupyter server from the page, with no click. Such a script can use the kernel API to run code past the gate, so text injected into a
model's answer would be enough. VS Code's renderer (trusted workspace) and nbconvert run it too. nbconvert's `sanitize_html` also removes our
folds. Only an untrusted file, received from someone else, is cleaned by JupyterLab.
`defang()` parses the text with `markdown-it-py` (installed by `rich`, the grammar VS Code uses) and escapes `<` when raw HTML is found
outside code. It stopped all of the above in JupyterLab, nbconvert and VS Code's renderer. A first version with a regular expression had
at least 56 bypasses in 300,000 random texts; the parser had none in 60,000. Use it for live cells and for recorded Markdown cells.
`javascript:` links need no rule: JupyterLab opens them in a new tab without effect, and VS Code's renderer does not make them links.
Never show the `text/html` of a tool result live, for the same reason; the prototype shows text and PNG only.

**Magics.** `%peter question` and `%%peter [options]`. The option line is Python: `%%peter model="opus", mode="plan"` is evaluated as
`dict(...)`, so there is no second option syntax. Both continue the notebook's session. Register with `@no_var_expand`, or IPython
rewrites `{x}` and `$x` in the question. `%load_ext pyptr` calls `load_ipython_extension`; `import pyptr` stays free of side effects.
`%peter text` while a run goes on steers it (only a subshell console can do that).

**`peter()` in a cell** is a loop of `ask("you>")`; an empty answer leaves. While a box is open JupyterLab refuses to run other cells and
says so in a dialog.

**Session as the last line.** `peter("...")` ends most cells, so its repr would show the answer twice. `_ipython_display_` shows nothing in the
cell that streamed it (compare `execution_count`), and the answer in any other cell.

**Asking.** The load-bearing part of `ask()`:

```python
request = session.send(socket, "input_request", content, kernel.get_parent(), ident=kernel._parent_ident["shell"])
while True:
    socket.poll(100)                       # short, so that the stop button works on every system
    reply = session.recv(socket)[1]
    if reply and reply["parent_header"].get("msg_id") in (None, request["header"]["msg_id"]):
        return reply["content"]["value"].strip("\x04\n ")
```

It works from inside a `sys.addaudithook` hook (D7), tested with `os.remove`: refused and allowed.

**Stop button.** A SIGINT handler installed for the run. First press: `ask("Paused. Enter continues, text steers, stop ends the run:")`
inside the handler; when it returns, the interrupted code goes on (a 10 s loop paused, took a steer, and finished in 10.6 s).
Second press, or nobody to ask: `KeyboardInterrupt`. The renderer raises `Stopped(KeyboardInterrupt)` whose `_render_traceback_`
returns `["stopped"]`: no traceback, and Run All stops, which it would not if the cell ended normally.
The handler may take no lock and must not draw: it only asks and appends to the inbox.

## 3. Steering while the kernel is busy

| Channel | Result | Verdict |
|---|---|---|
| Stop button, then a box | Works in the middle of text or of running code | **Use it.** No JavaScript, no dependency, no second connection |
| JupyterLab "New Subshell Console for Notebook" | 0.1 s. A console opened during the run hangs until the cell ends | Free with the `%peter` rule. Document "open it first". ipykernel 7 only |
| Input box kept open all the time | Delivers. But JupyterLab refuses every other cell, and goes on refusing after the run has ended | Rejected |
| ipywidgets text field | Arrived after 10.3 s, when the cell ended. JupyterLab 4.7 ships with comms over subshells disabled | Rejected |
| HTML form that posts to a local port | 0.1 s on one machine. On a hub or remote kernel the browser's localhost is another machine | Rejected |
| Control channel | No front end offers it to the person | Rejected |
| Served session | `steer` answered within 3 ms by the server thread while the cell ran | Comes with `pyptr.serve()`, if D20 lists the tool |

**VS Code** cannot pause: it offers to restart the kernel when a cell outlives the stop button by 10 s. There the first press ends the
run. The session keeps what was done, so the next `%%peter` cell is the steer. Detect it with
`get_parent()["metadata"]["cellId"].startswith("vscode-notebook-cell:")`. Tested with a forged message, not in VS Code itself.

## 4. Session notebook

- **Append, do not rewrite.** The file ends in a constant tail (`],"metadata":...}`). Seek to it, check it, write `,cell` + tail in one call.
  0.4 ms per cell at any size (300 cells, 30 MB). Reading and rewriting took 7 ms at 2 MB, 131 ms at 10 MB, 160 to 300 ms at 30 MB.
- **If the tail differs, an editor saved the file.** Load it, append, `os.replace`. The person's edit survived in the test.
- **Open in JupyterLab while it grows:** nothing changes on screen, and saving shows "File Changed" with Reload from Disk or Overwrite.
  Overwrite drops the cells added since; the jsonl still has them.
- Byte identity needs `indent=1, sort_keys=True, ensure_ascii=False`, `text/*` and SVG split into lines, base64 as one string.
- Number the code cells (`execution_count` 1, 2, ...). Null looks like "never run".
- `raises-exception` is honoured by nbclient, JupyterLab, and (in its source) VS Code.
- Write the evaluator's outputs once as nbformat output dicts. The fold, the notebook and the text for the model all derive from them.
- Put `from pyptr import peter` right before the first cell that uses the name `peter`, not at the top. Then a recording of plain
  analysis code runs on a machine without pyptr. (Not built: the prototype always writes the import.)

## 5. Running served code on the main thread

Always the main thread. It is where the person's objects were made (sqlite3, GUI and some native objects refuse other threads), and
the only thread the stop button reaches. `_lane.Lane` has `call` and `pump`; what it lacks is who pumps when no run is active.

| Front end | Idle moment | Mechanism |
|---|---|---|
| Jupyter kernel | its event loop is free between cells | `kernel.io_loop.asyncio_loop.call_soon_threadsafe(drain)` |
| IPython terminal | the prompt's own loop, alive only at the prompt | `shell.pt_app.app.loop.call_soon_threadsafe(drain)` if `app.is_running` |
| plain Python | the prompt calls `PyOS_InputHook` about every 0.1 s | set it through `ctypes`; no measurable CPU in 30 s |
| script | none | `pyptr.serve(block=True)` calls `drain()` in a loop (not built) |

In every terminal a half-typed line survived a served call, and Ctrl-C at the prompt still worked afterwards.

```python
_waiting.put(job); wake()
while not started.wait(0.1) and time.monotonic() < end:
    wake()
if future.cancel():            # atomic: either it has started, or it never will
    raise Busy("the session is busy; nothing was run")
```

- **Busy:** refuse. Running in the server thread would change objects under the person's code. `status`, `history` and `steer` need no
  main thread and answer at once (1 to 3 ms).
- **Kernel cell that awaits:** the loop is free, so served code runs in the middle of that cell (1 ms). Accept, and document.
- **Time limit:** `signal.pthread_kill(main, SIGINT)`; a sleeping call ended at 1.00 s for a 1 s limit. Windows needs
  `_thread.interrupt_main()` (written, not tested).
- **Stop button during served code:** set `signal.default_int_handler` around it. The kernel ignores SIGINT when idle.
- **Output must be captured.** An uncaptured `print` from a client appeared in the person's last run cell.
- **`asyncio.run()` in served code** fails in the kernel and in IPython (a loop is running there) and works in plain Python. The helper
  thread of brief 18 is needed here too.
- A server on localhost must check a token and refuse any request with an `Origin` header: a web page can reach the port.

## 6. Traps

1. **A dead input box can approve something else.** After an interrupt JupyterLab keeps the box, and ipykernel's `input()` accepts any
   reply. Text typed in an old box answered the next question. Fixed by checking the request id; confirmed in JupyterLab: "y" in the old box
   left the new question open.
2. **Removing the dead box** needs `clear_output()`, which also clears what the person's code printed in that cell. Do it only for `%%peter`,
   which owns its cell. Elsewhere the box stays, without effect.
3. **Empty answer means no.** VS Code sends "" for Escape.
4. **A stop during a question** must end the run, not open a second question.
5. **Cells with top-level `await`:** ipykernel's handler cannot stop synchronous code (stop at 1 s, ended at 5.4 s). Ours can (1.0 s).
6. **The stop button signals the whole process group.** A child started normally died (-2); with `start_new_session=True` it lived.
   MCP servers and background jobs need it.
7. **Reloading the browser** during a run: the run goes on, JupyterLab stops showing it, the session has everything. An open question is lost
   and the kernel waits; the stop button frees it.
8. **Open figures are drawn again** when the cell ends, so close each after capture. A figure returned as the last value would show twice.
9. **Subshell cells** run outside the main thread: no signal handler, no stop button.
10. **Cell ids:** JupyterLab sends the id stored in the file. VS Code sends a URI that contains the file path, not the file's cell id.
    Use it to count within one run of a cell, never store it in a recording.
11. After a cell the kernel still reports that input is allowed (read in its source), so a gate for served calls must be told that nobody can answer.

## 7. What DESIGN.md and CONTRACT.md should change

- **D24:** add the pause box, "`%peter` during a run steers", "the first stop ends the run in VS Code", and "a session shows nothing in the cell
  that streamed it".
- **R15 (no pause menu)** should say it is about the console. In Jupyter the pause is the only steering path that always works.
- **D20, R20:** say that served code runs on the main thread when idle, is refused after 5 s when busy, and never runs late. Add the
  `steer` tool, or say why not. Give `_lane` the idle wake of section 5.
- **D24, D7:** model text is defanged before it reaches a notebook, live or recorded. Add it to the security page and the test list.
- **D12, R10:** append with a checked tail; import line only where `peter` is used.
- **Dependencies:** pyptr now uses `markdown-it-py` directly. Record it; `rich` already installs it.
- **`docs`:** three facts for people: open the subshell console first, choose Reload from Disk for a growing session notebook, and stop
  the cell after a browser reload.

## 8. Not tested

VS Code itself, Colab, JupyterHub, Notebook 7, Windows, Linux, real-time collaboration, `%gui` event loops, and plain Python with an open
matplotlib window (it uses the same input hook; the last one to set it wins).

## 9. Run the checks

```sh
cd dev/prototypes/20-proto-jupyter && export S=<scratch folder with a venv `v313`, and folders work, shots, jp/*> && . drive/env.sh
cd drive && python check_cell.py && python check_serve.py && python check_notebook.py
python check_repl.py python -q          # also: ipython --no-banner
sh lab.sh start; python lab_run.py; python lab_stop.py; python lab_orphan.py; python lab_replay.py; sh lab.sh stop
```

The venv needs `jupyterlab ipykernel nbclient nbformat nbconvert playwright pandas matplotlib rich httpx`; Playwright uses the installed Chrome.
