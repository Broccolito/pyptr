from __future__ import annotations

import contextlib
import contextvars
import gc
import sys
import threading
import time
import weakref

import pytest

from pyptr import _lane
from pyptr._errors import Cancelled
from pyptr._lane import EXEC_LOCK, Lane, agent_code, current, in_agent, person, use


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

    again = []
    thread = start(lambda: (time.sleep(0.05), again.append(lane.call(lambda: 7))))
    lane.pump(lambda: bool(again))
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


def test_current_lane():
    assert current().call(lambda: 5) == 5
    lane = Lane()
    with use(lane):
        assert current() is lane
    assert current() is not lane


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
        thread = start(other)
        time.sleep(0.05)
        order.append("first")
        raise ValueError
    thread.join(5)
    assert order == ["first", "other"]
    assert EXEC_LOCK.acquire(blocking=False)
    EXEC_LOCK.release()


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
    assert _lane._running.get() is None
