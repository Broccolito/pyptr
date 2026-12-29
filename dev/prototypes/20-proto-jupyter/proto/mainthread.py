"""Run a function on the main thread while the prompt or kernel is idle."""

import ctypes
import queue
import signal
import sys
import threading
from concurrent.futures import Future, TimeoutError

_waiting = queue.SimpleQueue()


class Busy(RuntimeError):
    """The main thread did not become idle in time; the function was not run and never will be."""


def drain():
    """Run what is waiting. Called on the main thread by whoever owns the idle moment."""
    while True:
        try:
            job = _waiting.get_nowait()
        except queue.Empty:
            return
        job()


def connect():
    """Find this session's idle moment. Returns a thread-safe `wake()`. Call on the main thread."""
    shell = sys.modules["IPython"].get_ipython() if "IPython" in sys.modules else None
    if shell is not None and hasattr(shell, "kernel"):  # Jupyter: the kernel's own event loop
        loop = shell.kernel.io_loop.asyncio_loop
        return lambda: loop.call_soon_threadsafe(drain)
    if getattr(shell, "pt_app", None) is not None:  # IPython terminal: a loop that lives only at the prompt

        def wake():
            app = shell.pt_app.app
            if app.is_running and app.loop is not None:
                app.loop.call_soon_threadsafe(drain)

        return _polled(wake)
    if hasattr(sys, "ps1") or sys.flags.interactive:  # plain python: called about every 0.1 s at the prompt
        hook = ctypes.CFUNCTYPE(ctypes.c_int)(lambda: drain() or 0)
        ctypes.c_void_p.in_dll(ctypes.pythonapi, "PyOS_InputHook").value = ctypes.cast(hook, ctypes.c_void_p).value
        connect.hook = hook  # keep the callback alive
        return lambda: None
    return lambda: None  # a script: `serve(block=True)` calls drain()


def _polled(wake):
    wake.poll = True
    return wake


def call(wake, function, wait=5.0, limit=280.0):
    """Run `function` on the main thread and return its value. For server threads."""
    future = Future()

    def job():
        if future.set_running_or_notify_cancel():
            before = signal.signal(signal.SIGINT, signal.default_int_handler)  # the stop button works here too
            try:
                future.set_result(function())
            except BaseException as error:
                future.set_exception(error)
            finally:
                signal.signal(signal.SIGINT, before)

    _waiting.put(job)
    step = 0.1 if getattr(wake, "poll", False) else wait
    waited = 0.0
    while waited < wait:
        wake()
        try:
            return future.result(step)
        except TimeoutError:
            if future.running() or future.done():
                break
            waited += step
    if future.cancel():
        raise Busy("the session is busy; nothing was run")
    try:
        return future.result(limit)
    except TimeoutError:
        signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
        return future.result(5)
