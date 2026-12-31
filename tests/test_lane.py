from __future__ import annotations

import contextlib
import contextvars
import gc
import os
import signal
import subprocess
import sys
import threading
import time
import weakref

import pytest

from pyptr import _lane
from pyptr._errors import Cancelled
from pyptr._lane import EXEC_LOCK, Lane, agent_code, by_agent, in_agent, person


def start(fn):
    thread = threading.Thread(target=fn, daemon=True)
    thread.start()
    return thread


def test_owner_calls_directly():
    lane = Lane()
    assert lane.call(threading.get_ident) == threading.get_ident()
    with pytest.raises(ZeroDivisionError):
        lane.call(lambda: 1 / 0)


def test_calls_from_threads_run_on_the_owner_one_at_a_time():
    lane, results, ran_on, active = Lane(), {}, set(), []

    def job(i):
        ran_on.add(threading.get_ident())
        active.append(i)
        assert len(active) == 1
        time.sleep(0.002)
        active.pop()
        return i * i

    def worker(i):
        results[i] = [lane.call(lambda: job(i)) for _ in range(3)]

    threads = [start(lambda i=i: worker(i)) for i in range(8)]
    lane.pump(lambda: not any(t.is_alive() for t in threads))
    assert results == {i: [i * i] * 3 for i in range(8)}
    assert ran_on == {threading.get_ident()}


def test_exceptions_travel_back_and_the_pump_goes_on():
    lane, seen = Lane(), []

    def worker():
        for error in (ValueError("a"), SystemExit(3), Cancelled("c")):

            def fail(error=error):
                raise error

            try:
                lane.call(fail)
            except BaseException as exc:
                seen.append(exc is error)
        seen.append(lane.call(lambda: "still here"))

    thread = start(worker)
    lane.pump(lambda: not thread.is_alive())
    assert seen == [True, True, True, "still here"]


class Stopped(KeyboardInterrupt): ...


def test_interrupt_leaves_the_pump_and_cancels_every_caller():
    lane, seen = Lane(), []
    ready = threading.Barrier(4)

    def interrupted():
        ready.wait()

        def fail():
            time.sleep(0.05)  # the others queue up meanwhile
            raise Stopped

        try:
            lane.call(fail)
        except KeyboardInterrupt:
            seen.append("interrupt")

    def waiting():
        ready.wait()
        time.sleep(0.02)
        try:
            lane.call(lambda: seen.append("ran"))
        except Cancelled:
            seen.append("cancelled")

    threads = [start(interrupted), start(waiting), start(waiting)]
    ready.wait()
    with pytest.raises(Stopped):  # a front end may have an interrupt of its own
        lane.pump(lambda: False)
    for thread in threads:
        thread.join(5)
    assert sorted(seen) == ["cancelled", "cancelled", "interrupt"]

    late = start(waiting_result := lambda: seen.append(_outcome(lane)))
    late.join(5)
    assert seen[-1] == "cancelled" and waiting_result

    again, pumping = [], threading.Event()
    thread = start(lambda: (pumping.wait(), again.append(lane.call(lambda: 7))))
    lane.pump(lambda: pumping.set() or bool(again))
    thread.join(5)
    assert again == [7]


def _outcome(lane):
    try:
        return lane.call(lambda: "ran")
    except Cancelled:
        return "cancelled"


def test_a_call_whose_caller_gave_up_does_not_run_later(monkeypatch):
    lane, ran = Lane(), []
    call = _lane._Call(lambda: ran.append("abandoned"))
    monkeypatch.setattr(call.done, "wait", lambda timeout: (_ for _ in ()).throw(KeyboardInterrupt))
    monkeypatch.setattr(_lane, "_Call", lambda fn: call)

    def worker():
        with contextlib.suppress(KeyboardInterrupt):
            lane.call(lambda: None)

    start(worker).join()
    monkeypatch.undo()
    thread = start(lambda: lane.call(lambda: ran.append("next")))
    lane.pump(lambda: not thread.is_alive())
    assert ran == ["next"] and not lane._waiting


def test_an_interrupt_between_two_steps_of_the_pump_loses_no_call(monkeypatch):
    lane, seen = Lane(), []

    def interrupted(self):  # as when Ctrl-C arrives after a call left the queue and before it ran
        raise KeyboardInterrupt

    monkeypatch.setattr(_lane._Call, "run", interrupted)
    thread = start(lambda: seen.append(_outcome(lane)))
    with pytest.raises(KeyboardInterrupt):
        lane.pump(lambda: False)
    thread.join(5)
    assert seen == ["cancelled"]


def test_a_call_may_pump_for_others():
    lane, seen = Lane(), []

    def outer():
        inner = start(lambda: seen.append(lane.call(lambda: "inner")))
        lane.pump(lambda: not inner.is_alive())
        return "outer"

    thread = start(lambda: seen.append(lane.call(outer)))
    lane.pump(lambda: not thread.is_alive())
    assert seen == ["inner", "outer"]


def test_a_call_ends_when_the_owner_thread_has_ended():
    made = []
    start(lambda: made.append(Lane())).join()
    with pytest.raises(Cancelled):
        made[0].call(lambda: 1)


def test_only_the_owner_pumps():
    lane, seen = Lane(), []

    def worker():
        try:
            lane.pump(lambda: True)
        except RuntimeError:
            seen.append("refused")

    start(worker).join()
    assert seen == ["refused"]


def test_a_call_sees_the_callers_context_variables():
    variable = contextvars.ContextVar("v", default="owner")
    lane, seen = Lane(), []

    def worker():
        variable.set("worker")
        seen.append(lane.call(variable.get))

    thread = start(worker)
    lane.pump(lambda: not thread.is_alive())
    assert seen == ["worker"] and variable.get() == "owner"


def test_agent_code_marks_only_this_thread_and_nests():
    seen = []
    assert not in_agent()
    with agent_code():
        assert in_agent()
        start(lambda: seen.append(in_agent())).join()
        with person():
            assert not in_agent()
            with agent_code():
                assert in_agent()
            assert not in_agent()
        assert in_agent()
        lane = Lane()
        thread = start(lambda: seen.append(lane.call(in_agent)))
        lane.pump(lambda: not thread.is_alive())
    assert not in_agent()
    inherits = bool(getattr(sys.flags, "thread_inherit_context", False))  # free-threaded 3.14+
    assert seen == [inherits, False]


def written(code, **names):
    """The function `f` of code that the agent wrote, as it is after the call that defined it."""
    exec(compile(code, f"{_lane.CODE_PREFIX}1>", "exec"), names)
    return names["f"]


def test_who_asks():
    def for_the_person(fn):
        with person():
            return fn()

    assert not by_agent() and not for_the_person(by_agent)
    with agent_code():
        assert by_agent() and not for_the_person(by_agent)
        assert for_the_person(written("def f(): return by_agent()", by_agent=by_agent))
    assert written("def f(): return by_agent()", by_agent=by_agent)()  # it runs after its call
    assert not written("def f(): return act(by_agent)", act=for_the_person, by_agent=by_agent)()
    assert for_the_person(written("def f(): return by_agent()", by_agent=by_agent))  # it is called back


def test_the_agent_asks_again_inside_a_function_that_acts_for_the_person():
    seen = []

    def setup(what):
        seen.append(by_agent())
        with person():
            seen.append(by_agent())
            what()

    setup(written("def f(): setup(lambda: None)", setup=setup))
    assert seen == [False, False, True, False]


def test_a_call_of_another_thread_is_not_the_agents_while_the_owner_waits_in_agent_code():
    lane, seen = Lane(), []
    thread = threading.Thread(target=lambda: seen.append(lane.call(by_agent)))
    written("def f(): start(); pump(done)", start=thread.start, pump=lane.pump, done=lambda: not thread.is_alive())()
    assert seen == [False]


def test_a_thread_started_in_a_copy_of_the_context_is_marked():
    seen = []
    with agent_code():
        context = contextvars.copy_context()
        start(lambda: seen.append(context.run(in_agent))).join()
    assert seen == [True]


def test_agent_code_excludes_other_threads_and_is_released_after_an_error():
    order = []

    def other():
        with agent_code():
            order.append("other")

    with pytest.raises(ValueError), agent_code():
        thread = start(lambda: contextvars.Context().run(other))  # as if it had nothing to do with the agent
        time.sleep(0.05)
        order.append("first")
        raise ValueError
    thread.join(5)
    assert order == ["first", "other"]
    assert EXEC_LOCK.acquire(blocking=False)
    EXEC_LOCK.release()


def test_the_next_code_waits_for_what_an_ended_call_left_running():
    """Lent code of a session goes on when the call that waits for it is stopped, and so does what it lent itself."""
    order, begun, over = [], threading.Event(), threading.Event()
    session, deeper = _lane.Turns(EXEC_LOCK), _lane.Turns(EXEC_LOCK)

    def last():
        with deeper.use(), agent_code():
            begun.set()
            over.wait(5)
            order.append("left")

    def middle():
        with session.use(), agent_code(), deeper.inside():
            threads.append(start(last))
            begun.wait(5)

    def next_code():
        with agent_code():
            order.append("next")

    threads = []
    with pytest.raises(KeyboardInterrupt), agent_code(), session.inside():
        threads.append(start(middle))
        assert begun.wait(5)
        raise KeyboardInterrupt
    threads.append(start(next_code))
    time.sleep(0.05)
    assert not order  # the call ended at once, and the next one waits
    over.set()
    for thread in threads:
        thread.join(5)
    assert order == ["left", "next"] and not _lane._left
    assert EXEC_LOCK.acquire(blocking=False)
    EXEC_LOCK.release()


@pytest.mark.parametrize("stop", ["timeout", "interrupt"])
def test_agent_code_waits_for_code_of_a_session_that_a_stopped_call_waited_for(stop):
    from pyptr._gateway import peter
    from pyptr._providers.fake import fake

    order, begun, waits, over = [], threading.Event(), threading.Event(), threading.Event()
    ns = {"order": order, "begun": begun, "over": over, "stop": lambda: signal.raise_signal(signal.SIGINT)}

    def side(request):
        waits.wait(5)
        work = "begun.set()\nover.wait(5)\norder.append('side')"
        return "ok" if request.messages[-1].role == "tool" else {"name": "python", "args": {"code": work}}

    def reply(request):
        if request.messages[-1].role == "tool":
            return "ok"
        work = "waits.set()\nif stopped: Thread(target=lambda: (begun.wait(5), stop())).start()\njob.wait()"
        return {"name": "python", "args": {"code": work, "timeout": 1}}

    ns |= {"waits": waits, "Thread": threading.Thread, "stopped": stop == "interrupt"}
    ns["job"] = job = peter("side", ns=ns, model=fake(side), background=True)
    with contextlib.suppress(KeyboardInterrupt):
        peter("go", ns=ns, model=fake(reply))
    assert begun.is_set() and not order
    threading.Timer(0.2, over.set).start()
    peter("next", ns=ns, model=fake([{"name": "python", "args": {"code": "order.append('next')"}}, "ok"]))
    assert order == ["side", "next"] and job.wait().status == "done"


def test_a_failed_call_keeps_no_reference_to_the_callers_data():
    class Data:
        pass

    lane, refs = Lane(), []

    def worker():
        data = Data()
        refs.append(weakref.ref(data))

        def fail():
            raise ValueError(str(data))

        with contextlib.suppress(ValueError):
            lane.call(fail)

    gc.disable()
    try:
        thread = start(worker)
        lane.pump(lambda: not thread.is_alive())
        thread.join()
        assert refs[0]() is None
    finally:
        gc.enable()


FORK = pytest.mark.skipif(not hasattr(os, "fork"), reason="no fork")
FORKED = """
import os, signal, sys, threading
signal.alarm(20)  # ends a process that waits forever
os.register_at_fork(after_in_child=lambda: signal.alarm(20))  # before pyptr, whose own hook may be what waits
from pyptr import _lane
{body}
"""


def forked(body):
    done = subprocess.run([sys.executable, "-c", FORKED.format(body=body)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


@FORK
def test_a_forked_process_does_not_wait_for_agent_code_of_a_thread_it_does_not_have():
    out = forked("""
inside, over = threading.Event(), threading.Event()
module_lock = _lane.fork_safe(threading.Lock())
def background():
    with _lane.agent_code(), module_lock:
        inside.set()
        over.wait()
thread = threading.Thread(target=background)
thread.start()
inside.wait()
if not (pid := os.fork()):
    assert not _lane._agent._threads
    with _lane.agent_code(), module_lock:
        print("ran", flush=True)
    os._exit(0)
code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
over.set()
thread.join()
sys.exit(code)
""")
    assert out == "ran\n"


@FORK
def test_agent_code_that_forks_goes_on_in_both_processes():
    out = forked("""
with _lane.agent_code():
    pid = os.fork()
    assert _lane.in_agent()
assert not _lane.in_agent() and _lane.EXEC_LOCK.acquire(blocking=False)
if pid:
    sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
print("child")
""")
    assert out == "child\n"
