# Prototype 19: the terminal chat (D4, D23, R15)

Code: `dev/prototypes/19-proto-console/`. Start C9 from it.

| File | Lines | Goes to |
|---|---|---|
| `composer.py` | 444 | `_console/`: the input line, the queue, questions, Ctrl-C |
| `markdown.py` | 139 | `_console/`: Markdown to finished rows while it streams |
| `complete.py` | 55 | `_console/`: completion after a trigger |
| `plain.py` | 72 | `_console/`: the same methods for pipes and `TERM=dumb` |
| `chat.py` | 191 | not kept: scripted agent. Keep `Printed`, `captured()` and the `Debugger` (about 65 lines) |
| `ptyterm.py` | 180 | `tests/`: drives a program in a pseudo-terminal (`Term`) or in tmux (`Tmux`) and reads the screen |
| `test_console.py` | 269 | `tests/`: 38 end-to-end tests |
| `compare/` | 388 | not kept: the three alternatives and the measurements |

Measured on 28 Dec 2026, macOS 26 arm64, load average 90 to 280, so times are pessimistic.

| 38 tests on | result |
|---|---|
| macOS, Python 3.12, 3.13, 3.15, 3.14 free-threaded | 38 pass on each |
| macOS, Python 3.11 | 38 pass |
| macOS, Python 3.11, prompt_toolkit 3.0.41, rich 13.7.0 | 36 pass; the other 2 need IPython, which was not installed there |
| Debian 12 in Docker, Python 3.11.2, tmux 3.3a | 38 pass |

**Not tested:** Windows, where it cannot work as written (`Vt100Input`, `os.killpg`, SIGTSTP); graphical terminals
(iTerm, Terminal.app, VS Code) by eye; a terminal that does not re-wrap rows on resize; `peter()` from a thread that is not
the main one; a history file on disk.

## Verdict

One prompt_toolkit application on its own thread, not full screen, for the whole chat. The main thread runs the agent and
never touches the terminal: it hands over finished rows and one unfinished row. All of D23 and R15 works this way.

What the design must know:

1. **The chat owns the terminal; nothing else may write to it.** While the chat is open, descriptors 1 and 2 are a pipe whose
   rows go above the input line, and 0 is `/dev/null`. The composer keeps its own copies of the real descriptors.
2. **Ctrl-C needs three things**: a flag, a signal, and the signal again if it had no effect (section 3).
3. **A compiled call that keeps the GIL freezes the input line** until it returns. Typed keys are kept. Free-threaded
   Python has no freeze. No design that shares the process can avoid it.

## 1. Why prompt_toolkit

20 streamed rows and a burst of 2,000 rows, 80x24, with a draft on the input line (`compare/bench.py`). A "frame" is one
write to the terminal.

| | writes | kB | frames without the draft | rows kept | shows the row being written | CPU s |
|---|---|---|---|---|---|---|
| **chosen: application on a thread** | 142 | 16 | **0** | 2020 | yes | 0.16 |
| prompt_toolkit `patch_stdout()` | 93 | 20 | **62** | 2020 | no | 0.04 |
| `rich.live` | 4,280 | 295 | 0 | 2020 | yes | 0.58 |
| written by hand | 2,259 | 184 | 0 | 2020 | yes | 0.04 |

Five resizes in tmux during a streamed answer (`compare/resize.py`). Each count should be 1.

| | copies of the draft | status rows | copies of the unfinished row |
|---|---|---|---|
| **chosen** | 1 | 1 | 1 |
| `patch_stdout()` | 3 | none | none |
| `rich.live` | 1 | 1 | 4 |
| written by hand | 1 | 2 | 4, and one finished row lost |

- `patch_stdout()` flickers (the draft disappears in 62 frames) and holds text back until a line ends.
- `rich.live` has no input at all. It still needs an editor, and it redraws everything for each word.
- By hand is small only while it does little: no completion, history, multi-line movement, undo or search.
- The chosen one also passed 150 random resizes (idle and streaming) and eight more runs of the five with no copy left
  behind. One of the runs did show the draft twice. I could not reproduce it and do not know the cause.

## 2. The mechanism

```python
with Composer(completer, history) as term:      # everything below is called on the main thread
    while (text := term.read()) is not None:    # the next prompt; echoes it as "peter> ..."
        try:
            with term.working():                # Enter steers, Tab queues, Ctrl-C interrupts
                term.state = "responding"       # the status row
                term.write(rows, live=row)      # finished rows, and the row still being written
                term.steers()                   # at each step boundary: what the person sent
                term.ask(question, secret=False)
                if term.interrupted: raise KeyboardInterrupt      # after each step, see section 3
        except KeyboardInterrupt: ...
    # term.width(); term.released(): a debugger or an editor borrows the terminal
```

**A frame is one write.** `before_render` erases the bottom rows, writes the finished rows, and prompt_toolkit draws the rest.
The output holds all of it and sends it once, inside a synchronized update (`ESC[?2026h` ... `l`).

```python
def _before(self, app):
    self._out.held = True
    if (size := self._out.get_size()) != self._size:
        self._erase_reflowed(size.columns); self._size = size
    if self.rows:                                # a deque the main thread appends to
        app.renderer.erase()
        while self.rows: self._out.write_raw(self.rows.popleft())
```

**Markdown streams by source line.** A finished line gives rows that never change. The unfinished line is redrawn as `live`.
Rows are the same however the text is cut into deltas (checked with 200 random cuts). A table is shown raw until it ends.

**A question never takes typed text.** It has its own buffer and opens only after 1 s without typing (3 s when the draft has
text). The draft is hidden, then comes back. The status row says `question waiting`, then `draft kept`.

**Plain mode** has the same methods, so the chat has one code path. No escape codes, no threads. What was typed before a question goes
to the next prompt. End of input at a question stops the run.

## 3. Ctrl-C

Raw mode makes Ctrl-C a key, so the key binding must do what the terminal would do.

```python
@keys.add("c-c")                                 # on the composer thread
    left = take(self._steers) + take(self._next) # shown as "kept in history"; anything sent later is the next prompt
    self.interrupted = True
    os.killpg(os.getpgrp(), signal.SIGINT)       # this process and its foreground children
    event.app.create_background_task(self._insist(self._since))      # again every 0.1 s until the handler has run

def _sigint(self, *_):                           # SIGINT handler, main thread
    if self.busy and time.monotonic() > self._stopped + 1:
        self._stopped, self.interrupted = time.monotonic(), True
        raise KeyboardInterrupt
```

- **Send it again.** A signal that lands after Python's last check and before a system call starts does not end that call.
  `time.sleep(60)` then sleeps for 60 s. Aimed at that moment, 76 of 15,000 sleeps were missed on 3.13 and 73 on 3.14
  free-threaded; with the second signal, none on either. `_evaluate` already repeats its own signal.
- **It works with `_evaluate` as built** (3.13 and 3.14 free-threaded): its `_CtrlC` calls this handler. A loop, a sleep and a
  child process stopped within 0.04 s, and 25 stops at the very start of a run all worked. Pass `on_output=Printed(term).add`.
- **The flag** is for code that catches `KeyboardInterrupt`, and for `os.system()`, during which Python ignores SIGINT.
- **One interrupt per second**, else a double press lands in the cleanup of the first. The count starts again with each run.
- **Take the queue in the key binding**, not on the main thread. My first version emptied it on the main thread, and a message
  sent just as the run stopped could be neither run nor shown. In 720 sends within 12 ms of Ctrl-C, none was lost.

A compiled call that does not check for signals ends first, and only then the run stops.

## 4. Speed

Key to screen, median / worst in ms (`compare/latency.py`).

| while the agent runs | 3.13 | 3.14 free-threaded | 3.11 |
|---|---|---|---|
| nothing (idle) | 1.4 / 25 | 1.2 / 28 | 1.1 / 21 |
| `time.sleep` | 1.1 / 21 | 1.7 / 22 | 1.0 / 22 |
| a pure Python loop | 16 / 100 | 1.8 / 21 | 24 / 180 |
| one long call that keeps the GIL | worst 5,657 | 1.7 / 19 | worst 4,521 |

- Idle: 0.01 s of CPU in 30 s and nothing written, with the size checked every 0.2 s.
- 20,000 printed lines arrive complete and in order. A paste of 3,000 lines shows in 0.07 s.
- Import: 116 to 155 ms of CPU for prompt_toolkit, rich, markdown-it and pygments (about 365 ms free-threaded). Import them
  only when a chat or a terminal rendering starts.

## 5. Traps

Each was seen, unless marked.

**Threads and prompt_toolkit**
- Its default session is one object for all threads, IPython's too. Use `create_app_session(input, output)` in the thread.
- `run_coroutine_threadsafe()` uses the caller's context, where no application runs, so `in_terminal()` silently does nothing
  and two readers share the keyboard. Submit through `app.context.copy().run(...)`.
- Do not call `app.invalidate()` from the main thread: a KeyboardInterrupt inside it can stop all later redraws (read in the
  source, not seen). Use `loop.call_soon_threadsafe(app.invalidate)`.
- asyncio's default exception handler prints to stderr, which is the agent's output here. Set your own.
- An `Output` you build yourself ignores `NO_COLOR` unless given `ColorDepth.from_env()`.
- A redraw asked for from gated code runs outside the gate (checked with a `ContextVar`: 0 of 12 frames).

**Terminal**
- SIGWINCH reaches only the main thread, and readline's handler cannot be put back afterwards. Poll the size.
- After a resize, prompt_toolkit erases with the old geometry and leaves copies. `_erase_reflowed()` counts re-wrapped rows. In a
  terminal that does not re-wrap it may erase a few rows too many (not tested).
- tmux copies the screen into its history when it is cleared from the top left corner. `erase_down()` avoids that.
- **Ask the composer for the width, not descriptor 1.** That is the pipe, so the answer is always 80. I made this mistake, and
  words were cut at 50 columns.
- On Linux the process may stop a moment after `killpg(SIGTSTP)` returns. Wait 0.1 s before the terminal goes raw again.

**Capture**
- Output comes in pieces: `print("a")` is two writes. Rows must be joined first (`Printed`), or every line gets a blank one.
- Writes to descriptor 1 from C code can come out before or after Python's own output of the same call (seen with `_evaluate`),
  once even after the `done` row: another thread reads the pipe. Drain it at the end of each call.
- A stopped answer must still call `stream.finish()`, or its last unfinished line disappears.
- Clean everything typed or printed (`clean()`): a pasted escape code would otherwise run when it is echoed.

**Other**
- `os.fork()` in agent code warns from Python 3.12 on, because the chat has threads. `multiprocessing` with `fork` worked on Linux.
- `pdb`: borrow the terminal at each stop (`Debugger.interaction`), open `/dev/tty`, and pass `nosigint=True`.
- `enter` in the completion menu accepts the entry; it does not send.
- Tests: on macOS close the master side before `waitpid()`, or it hangs. Wait for the cursor's row (`at()`), not for text anywhere.

## 6. Works from

The `python` REPL (3.13+ and the older one), `python -m asyncio`, IPython (normal and `--simple-prompt`), the command line, and
inside a running event loop. Also with `nest_asyncio` applied before or during the chat, and with a uvloop policy. After `/exit` the
host prompt works as before and sees the objects the chat made. Ctrl-Z, a shell command and `fg` keep the draft.

Family emoji, flags, combining accents and Hangul keep the cursor in the right column. 40x5 and 30x3 screens are usable.

## 7. What to change

In DESIGN.md:
- **D4, D23**: name the composer thread, and say that the chat owns the terminal (Verdict, point 1).
- **D6**: capture works per context for Python output. The chat also needs capture by descriptor, open from entry to exit.
- **D23**: the colours are those of R21. Its `#6c8ebf` has contrast 3.4 on white; R21's `#4f81b6` has 4.1 on white and 5.2 on black.
- Say that Windows gets the plain mode, or give it to somebody as a task.

In CONTRACT.md:
- **R21 has no colour for errors and gold cannot be text on white** (contrast 2.2). The prototype uses gptr's `#b85450` for
  errors and `#878787` for hints. Either allow these two or say what replaces them.
- **R14**: questions from several sessions need one lock. `Composer.ask()` handles one at a time.
- `real_stdout()` during a chat must be the chat's transcript, never descriptor 1.
- **Triggers**: C9 asks for `/`, `@` and `peter.`; the prototype has `/`, `@`, `$` and `!`. gptr's `@obj$` becomes `@obj.`, so `$` is
  free; I used it for skills. `peter.` is one more line in `triggered()`.
- `input()` in agent code: the prototype asks the person, the contract raises EOFError. The contract's rule is simpler. If it
  stays, `ask` and `released()` are needed only for approvals, `getpass`-like secrets, editors and `breakpoint()`.
- Add `pyte` to the test dependencies.

Not built: gptr's pause menu (R15 drops it), a history file, folding of long output, slash commands.

One slip: a redirect of mine created an empty file `x` in the gptr folder. I removed it, and `git status` there is unchanged.
