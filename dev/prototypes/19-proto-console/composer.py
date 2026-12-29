"""The chat's input line. It stays editable while the agent works on the calling thread.

`Composer` runs one prompt_toolkit application on its own thread for the whole chat. The calling
thread hands it finished rows with `write()` and reads messages with `read()` and `steers()`.
`Plain` has the same methods for pipes and TERM=dumb.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import threading
import time
from collections import deque
from collections.abc import Callable, Coroutine, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from queue import SimpleQueue
from typing import Any, TypeVar

from complete import triggered
from markdown import DIM, clean, render
from prompt_toolkit.application import Application, create_app_session, in_terminal, run_in_terminal
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer
from prompt_toolkit.filters import Condition, has_completions, has_focus
from prompt_toolkit.formatted_text import ANSI, StyleAndTextTuples
from prompt_toolkit.history import History, InMemoryHistory
from prompt_toolkit.input.vt100 import Vt100Input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.layout import (
    BufferControl,
    ConditionalContainer,
    Dimension,
    FormattedTextControl,
    HSplit,
    Layout,
    VerticalAlign,
    Window,
)
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import ConditionalProcessor, PasswordProcessor
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.styles import Style
from rich.text import Text

T = TypeVar("T")
STYLE = Style.from_dict({
    "state": "#4f81b6", "hint": "#878787", "label": "bold",
    "completion-menu": "bg:default #878787", "completion-menu.completion.current": "bg:default bold noreverse",
    "scrollbar.background": "bg:default", "scrollbar.button": "bg:default",
})


def clock(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m}m {s:02d}s" if m else f"{s}s"


def take(queue: deque[T]) -> list[T]:
    """Empty a queue that another thread may use at the same time: each message goes to one of them."""
    taken = []
    with contextlib.suppress(IndexError):
        while True:
            taken.append(queue.popleft())
    return taken


class FrameOutput(Vt100_Output):
    """Writes each frame in one piece, so the terminal never shows a half-drawn one."""

    held = False

    def flush(self) -> None:
        if not self.held and self._buffer:
            self._buffer = ["\x1b[?2026h", *self._buffer, "\x1b[?2026l"]
            super().flush()

    def erase_down(self) -> None:
        # tmux copies the screen to its history when it is cleared from the top left corner.
        self.write_raw("\x1b[K\x1b7\x1b[B\x1b[J\x1b8")


class Composer:
    def __init__(self, completer: Completer | None = None, history: History | None = None) -> None:
        self.rows: deque[str] = deque()      # finished rows, waiting to go above the input line
        self.live = ""                       # the row still being written
        self.state = ""                      # what Peter is doing
        self.label = "peter> "
        self.busy = self.interrupted = False
        self._since = self._typed = self._stopped = 0.0
        self._steers: deque[tuple[float, str]] = deque()
        self._next: deque[tuple[float, str]] = deque()
        self._wake: SimpleQueue[None] = SimpleQueue()
        self._answer: asyncio.Future[str] | None = None
        self._waiting = self._closed = self._leaving = False
        self.draft = Buffer(completer=completer, history=history or InMemoryHistory(), multiline=True,
                            on_text_changed=lambda _: self._touch())
        self.reply = Buffer(multiline=False)
        # Own descriptors: the evaluator points 0, 1 and 2 elsewhere while agent code runs.
        self._tty = open(os.dup(0)), open(os.dup(1), "w")
        self.app = self._application()

    # ---- the calling thread ------------------------------------------------------------------

    def __enter__(self) -> Composer:
        self._thread = threading.Thread(target=self._run, name="pyptr-composer", daemon=True)
        self._ready = threading.Event()
        self._thread.start()
        self._ready.wait()
        self._caller = threading.get_ident()
        self._main = threading.current_thread() is threading.main_thread()
        if self._main:
            self._old_handler = signal.signal(signal.SIGINT, self._sigint)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._main:
            signal.signal(signal.SIGINT, self._old_handler)
        self._loop.call_soon_threadsafe(self.app.exit)
        self._thread.join()
        for f in self._tty:
            f.close()

    def write(self, rows: str = "", live: str = "") -> None:
        """Put finished rows above the input line, and show `live` as the row still being written."""
        if rows:
            self.rows.append(rows if rows.endswith("\n") else rows + "\n")
        self.live = live
        self._redraw()

    def width(self) -> int:
        """Columns of the terminal. Descriptor 1 cannot tell: it is the capture's pipe."""
        return self._out.get_size().columns

    def read(self) -> str | None:
        """The next prompt. None when the person leaves."""
        self.busy = False
        while self._steers:  # sent after the last step boundary
            self._next.appendleft(self._steers.pop())
        while not self._next:
            if self._closed:
                return None
            self._wake.get()
        text = self._next.popleft()[1]
        self.write(self._echo("peter> ", text))
        return text

    def steers(self) -> list[str]:
        """Messages for the agent since the last step boundary."""
        return [text for _, text in take(self._steers)]

    @contextmanager
    def working(self) -> Iterator[None]:
        """While open, Enter steers, Tab queues and Ctrl-C interrupts the calling thread."""
        self._since, self._stopped, self.interrupted, self.busy = time.monotonic(), 0.0, False, True
        try:
            yield
        finally:
            self.busy = False
            self.write()

    def ask(self, question: str, secret: bool = False) -> str:
        """Show a question and return the typed answer. Text typed before it appears is never the answer."""
        future = self._submit(self._ask(question, secret))
        try:
            return future.result()
        except BaseException:
            future.cancel()
            raise

    @contextmanager
    def released(self) -> Iterator[None]:
        """Give the terminal to other code (a debugger, an editor); the draft comes back after it."""
        gone, back = threading.Event(), asyncio.Event()

        async def release() -> None:
            async with in_terminal(render_cli_done=True):
                gone.set()
                await back.wait()

        future = self._submit(release())
        try:
            gone.wait()
            yield
        finally:
            self._loop.call_soon_threadsafe(back.set)
            future.result()

    def _sigint(self, *_: object) -> None:
        # A second Ctrl-C within a second would land in the cleanup of the first.
        if self.busy and time.monotonic() > self._stopped + 1:
            self._stopped, self.interrupted = time.monotonic(), True
            raise KeyboardInterrupt

    def _redraw(self) -> None:
        # Not app.invalidate(): a KeyboardInterrupt inside it leaves the application believing that a redraw is due.
        with contextlib.suppress(RuntimeError):  # the terminal went away
            self._loop.call_soon_threadsafe(self.app.invalidate)

    def _submit(self, coroutine: Coroutine[Any, Any, T]) -> Future[T]:
        # In the application's context: prompt_toolkit finds the running application there.
        assert self.app.context
        return self.app.context.copy().run(asyncio.run_coroutine_threadsafe, coroutine, self._loop)

    # ---- the composer thread -----------------------------------------------------------------

    def _run(self) -> None:
        async def main() -> None:
            self._loop = asyncio.get_running_loop()
            # The default handler prints to stderr, which is the agent's output while its code runs.
            self._loop.set_exception_handler(lambda _, context: self.write(f"input line: {context.get('exception')!r}"))
            await self.app.run_async(pre_run=self._started, handle_sigint=False, set_exception_handler=False)

        try:
            with create_app_session(self.app.input, self.app.output):
                asyncio.run(main())
        except EOFError:  # the terminal went away
            pass
        finally:
            self._ready.set()
            self._leave()

    def _started(self) -> None:
        self.app.create_background_task(self._tick())
        self._ready.set()

    def _application(self) -> Application[None]:
        stdin, stdout = self._tty
        out = Vt100_Output.from_pty(stdout, term=os.environ.get("TERM"))
        out = self._out = FrameOutput(stdout, out.get_size, term=out.term, enable_cpr=False,
                                      default_color_depth=ColorDepth.from_env())
        self._size = out.get_size()
        busy, asking = Condition(lambda: self.busy), Condition(lambda: self._answer is not None)
        secret = ConditionalProcessor(PasswordProcessor(), asking & Condition(lambda: self._secret))

        def line(buffer: Buffer, label: Callable[[], str]) -> Window:
            return Window(BufferControl(buffer, input_processors=[secret]), wrap_lines=True, dont_extend_height=True,
                          height=lambda: Dimension(max=max(1, self._size.rows // 2)),
                          get_line_prefix=lambda row, wrap: [
                              ("class:label", label() if row == wrap == 0 else " " * len(label()))])

        app: Application[None] = Application(
            layout=Layout(HSplit([
                ConditionalContainer(Window(FormattedTextControl(self._live), dont_extend_height=True),
                                     Condition(lambda: bool(self.live))),
                ConditionalContainer(Window(FormattedTextControl(self._status), height=1), busy),
                ConditionalContainer(line(self.reply, lambda: "  › "), asking),
                ConditionalContainer(line(self.draft, lambda: self.label), ~asking),
                CompletionsMenu(max_height=8),
            ], align=VerticalAlign.TOP), focused_element=self.draft),
            key_bindings=self._keys(), style=STYLE, erase_when_done=True, input=Vt100Input(stdin), output=out,
            min_redraw_interval=0.02, terminal_size_polling_interval=None,
            before_render=self._before, after_render=self._after,
        )
        return app

    async def _tick(self) -> None:
        """Redraw for the clock and for a new terminal size."""
        # SIGWINCH reaches the main thread only, and readline's handler for it cannot be put back.
        shown = None
        while True:
            now = self._out.get_size(), self.busy and int(time.monotonic() - self._since)
            if now != shown:
                shown = now
                self.app.invalidate()
            await asyncio.sleep(0.2)

    async def _insist(self, run: float) -> None:
        """Send the signal again: one that lands just before a system call does not end that call."""
        while self._main:
            await asyncio.sleep(0.1)
            if not self.busy or self._since != run or self._stopped:
                break
            signal.pthread_kill(self._caller, signal.SIGINT)

    def _before(self, app: Application[None]) -> None:
        self._out.held = True
        if (size := self._out.get_size()) != self._size:
            self._erase_reflowed(size.columns)
            self._size = size
        if self.rows:
            app.renderer.erase()
            while self.rows:
                self._out.write_raw(self.rows.popleft())

    def _erase_reflowed(self, columns: int) -> None:
        """Erase the bottom rows after a resize. The terminal has wrapped those wider than it is now."""
        if screen := self.app.renderer.last_rendered_screen:
            cursor = screen.get_cursor_position(self.app.layout.current_window)
            widths = [max((x + c.width for x, c in screen.data_buffer[y].items() if c.char != " "), default=1)
                      for y in range(cursor.y)]
            up = sum((w - 1) // columns + 1 for w in widths) + cursor.x // columns
            self._out.write_raw("\r" + f"\x1b[{up}A" * bool(up))
            self._out.erase_down()
            self.app.renderer.reset()

    def _after(self, app: Application[None]) -> None:
        self._out.held = False
        self._out.flush()

    def _live(self) -> ANSI:
        return ANSI("\n".join(self.live.split("\n")[-max(1, self._out.get_size().rows - 6):]))

    def _status(self) -> StyleAndTextTuples:
        counts = [f"{len(q)} {kind} queued" for q, kind in ((self._steers, "steer"), (self._next, "follow-up")) if q]
        words = [f"{self.state} {clock(time.monotonic() - self._since)}", *counts]
        if self._answer:
            hint = "draft kept" if self.draft.text else ""
        elif self._waiting:
            hint = "question waiting"
        elif self.draft.text.startswith(("/", "!")):
            hint = "runs after this answer"
        else:
            hint = "enter steer · tab follow-up · ctrl-c stop"
        return [("class:state", "▌ "), ("", " · ".join(words)), ("class:hint", "   " + hint)]

    def _touch(self) -> None:
        self._typed, self._leaving = time.monotonic(), False

    def _echo(self, label: str, text: str) -> str:
        return label + clean(text).replace("\n", "\n" + " " * len(label))

    async def _ask(self, question: str, secret: bool) -> str:
        self._waiting, self._secret = True, secret
        try:
            while (left := self._typed + (3 if self.draft.text else 1) - time.monotonic()) > 0:
                await asyncio.sleep(left)
            self._answer = self._loop.create_future()
            self.reply.reset()
            self.app.layout.focus(self.reply)
            self.write(question)
            answer = await self._answer
            self.write(self._echo("  › ", "•••" if secret else answer))
            return answer
        finally:
            self._waiting, self._answer = False, None
            self.app.layout.focus(self.draft)
            self.app.invalidate()

    def _send(self, steer: bool) -> None:
        text = self.draft.text.strip()
        if not text:
            return
        self.draft.append_to_history()
        self.draft.reset()
        steer = steer and self.busy and not text.startswith(("/", "!"))
        (self._steers if steer else self._next).append((time.monotonic(), text))
        if self.busy:
            self.write(self._echo("steer> " if steer else "next> ", text), self.live)
        self._wake.put(None)

    def _keys(self) -> KeyBindings:
        keys = KeyBindings()
        drafting = has_focus(self.draft)
        busy = Condition(lambda: self.busy)
        trigger = Condition(lambda: triggered(self.draft.document.text_before_cursor) is not None)
        queued = Condition(lambda: self.busy and not self.draft.text and bool(self._steers or self._next))

        @keys.add("enter", filter=drafting)
        def _(event: KeyPressEvent) -> None:
            if self.draft.complete_state and self.draft.complete_state.current_completion:
                self.draft.complete_state = None
            elif self.draft.text.endswith("\\"):
                self.draft.delete_before_cursor()
                self.draft.insert_text("\n")
            else:
                self._send(steer=True)

        @keys.add("escape", "enter", filter=drafting)
        def _(event: KeyPressEvent) -> None:
            self.draft.insert_text("\n")

        @keys.add("tab", filter=drafting & ~trigger & busy)
        def _(event: KeyPressEvent) -> None:
            self._send(steer=False)

        @keys.add("tab", filter=drafting & ~trigger & ~busy)
        def _(event: KeyPressEvent) -> None:
            pass

        @keys.add("tab", filter=drafting & trigger & ~has_completions)
        def _(event: KeyPressEvent) -> None:
            if triggered(self.draft.document.text_before_cursor) == ("!", ""):
                self.draft.insert_text("    ")
            else:
                self.draft.start_completion(insert_common_part=True)

        @keys.add("up", filter=drafting & queued)
        def _(event: KeyPressEvent) -> None:
            try:
                text = max((q for q in (self._steers, self._next) if q), key=lambda q: q[-1][0]).pop()[1]
            except (ValueError, IndexError):  # delivered just now
                return
            self.draft.text = text
            self.draft.cursor_position = len(text)
            self.write(render(Text(clean(f"↳ taken back · {text}"), DIM)), self.live)

        @keys.add("enter", filter=~drafting)
        def _(event: KeyPressEvent) -> None:
            if self._answer and not self._answer.done():
                self._answer.set_result(self.reply.text.strip())

        @keys.add("c-c")
        def _(event: KeyPressEvent) -> None:
            if self.busy:
                # Here, on the thread that sends: what is sent after this key is the next prompt.
                if left := " · ".join(text for _, text in sorted(take(self._steers) + take(self._next))):
                    self.write(render(Text(clean(f"↳ kept in history ↑ · {left}"), DIM)), self.live)
                # As the terminal would: this process and its foreground children. The flag is for code
                # that catches KeyboardInterrupt, and for os.system(), which ignores the signal here.
                self.interrupted = True
                os.killpg(os.getpgrp(), signal.SIGINT)
                event.app.create_background_task(self._insist(self._since))
            elif self.draft.text:
                self.draft.append_to_history()
                self.draft.reset()
            elif self._leaving:
                self._leave()
            else:
                self.write(render(Text("ctrl-c again leaves · /exit", DIM)))
                self._leaving = True

        @keys.add("c-z")
        def _(event: KeyPressEvent) -> None:
            def stop() -> None:
                os.killpg(os.getpgrp(), signal.SIGTSTP)
                time.sleep(0.1)  # the stop may come after killpg() returns; the terminal must not be raw by then

            run_in_terminal(stop)

        @keys.add("c-d", filter=drafting & ~busy & Condition(lambda: not self.draft.text))
        def _(event: KeyPressEvent) -> None:
            self._leave()

        return keys

    def _leave(self) -> None:
        self._closed = True
        self._wake.put(None)
