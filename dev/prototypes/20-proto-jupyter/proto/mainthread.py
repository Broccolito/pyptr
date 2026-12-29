"""Run a function on the main thread while the prompt or the kernel is idle."""

import _thread
import ctypes
import queue
import signal
import sys
import threading
import time
from concurrent.futures import Future, TimeoutError

_waiting = queue.SimpleQueue()


class Busy(RuntimeError):
    """The main thread did not become idle in time. The function was not run and never will be."""


def drain():
    """Run what is waiting. Only the main thread calls this, at a moment when nothing else runs."""
    while not _waiting.empty():
        _waiting.get()()


def connect():
    """Find this session's idle moment and return `wake()`, which any thread may call. Call on the main thread."""
    shell = sys.modules["IPython"].get_ipython() if "IPython" in sys.modules else None
    if hasattr(shell, "kernel"):  # Jupyter: the kernel's event loop, free between cells
        loop = shell.kernel.io_loop.asyncio_loop
        return lambda: loop.call_soon_threadsafe(drain)
    if getattr(shell, "pt_app", None):  # IPython terminal: an event loop that lives only at the prompt

        def wake():
            app = shell.pt_app.app
            if app.is_running:
                app.loop.call_soon_threadsafe(drain)

        return wake
    if hasattr(sys, "ps1") or sys.flags.interactive:  # plain python calls this hook about every 0.1 s at the prompt
        connect.hook = ctypes.PYFUNCTYPE(ctypes.c_int)(lambda: drain() or 0)  # kept, or it would be freed
        ctypes.c_void_p.in_dll(ctypes.pythonapi, "PyOS_InputHook").value = ctypes.cast(connect.hook, ctypes.c_void_p).value
    return lambda: None  # a script calls drain() itself: `serve(block=True)`


def call(wake, function, wait=5.0, limit=280.0):
    """Run `function` on the main thread and return its value. For server threads."""
    future, started = Future(), threading.Event()

    def job():
        if future.set_running_or_notify_cancel():
            started.set()
            before = signal.signal(signal.SIGINT, signal.default_int_handler)  # the stop button works here too
            try:
                future.set_result(function())
            except BaseException as error:
                future.set_exception(error)
            finally:
                signal.signal(signal.SIGINT, before)

    _waiting.put(job)
    end = time.monotonic() + wait
    wake()
    while not started.wait(0.1) and time.monotonic() < end:
        wake()
    if future.cancel():
        raise Busy("the session is busy; nothing was run")
    try:
        return future.result(limit)
    except TimeoutError:
        if sys.platform == "win32":
            _thread.interrupt_main()
        else:  # also wakes a sleeping system call, which interrupt_main() does not
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
        future.exception(5)
        raise TimeoutError(f"stopped after {limit:g} s") from None
