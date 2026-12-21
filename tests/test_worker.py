"""Tests for the cancelable single-flight OperationRunner."""

from __future__ import annotations

import threading
import time

import pytest

from core.worker import (
    OperationCancelled,
    OperationResult,
    OperationRunner,
    ProgressEvent,
    WorkerBusyError,
    WorkerStuckError,
)


def wait_until(predicate, timeout=1.0, interval=0.002):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


@pytest.fixture(autouse=True)
def _no_live_worker_threads():
    yield
    wait_until(
        lambda: not any(
            thread.name.startswith("rom-agent-worker-") and thread.is_alive()
            for thread in threading.enumerate()
        ),
        timeout=0.5,
    )
    live = [
        thread
        for thread in threading.enumerate()
        if thread.name.startswith("rom-agent-worker-") and thread.is_alive()
    ]
    assert not live, "worker threads still alive: {}".format(live)


def test_slow_operation_emits_progress_and_cancels_via_on_tick():
    events = []
    ticks = 0

    def work(emit, cancel):
        index = 0
        while not cancel.is_set():
            emit("progress", {"index": index})
            index += 1
            cancel.wait(0.002)
        return "finished-anyway"

    def on_tick():
        nonlocal ticks
        ticks += 1
        return ticks >= 3

    runner = OperationRunner(tick_s=0.005, render_interval_s=0.02)
    try:
        result = runner.run("slow", work, on_event=events.append, on_tick=on_tick)
    finally:
        runner.close(0.5)

    assert isinstance(result, OperationResult)
    assert result.status == "cancelled"
    assert result.cancelled is True
    assert result.value is None
    assert result.error is None
    assert ticks >= 3
    assert events
    assert all(isinstance(event, ProgressEvent) for event in events)
    assert all(event.op_id == result.op_id for event in events)
    assert all(event.stage == "progress" for event in events)
    assert runner.busy is False


def test_cancel_method_stops_operation_from_on_event():
    events = []
    runner = OperationRunner(tick_s=0.005, render_interval_s=0.02)

    def work(emit, cancel):
        while not cancel.is_set():
            emit("download", {"bytes": 1})
            cancel.wait(0.002)
        raise OperationCancelled("stopped")

    def on_event(event):
        events.append(event)
        runner.cancel()

    try:
        result = runner.run("download", work, on_event=on_event)
    finally:
        runner.close(0.5)

    assert result.status == "cancelled"
    assert result.cancelled is True
    assert events
    assert all(event.op_id == result.op_id for event in events)


def test_cancel_method_from_another_thread_stops_operation():
    started = threading.Event()
    runner = OperationRunner(tick_s=0.005, render_interval_s=0.02)

    def work(emit, cancel):
        started.set()
        while not cancel.is_set():
            cancel.wait(0.002)
        return "done"

    canceller = threading.Thread(
        target=lambda: (started.wait(1.0), runner.cancel()), daemon=True
    )
    canceller.start()
    try:
        result = runner.run("external-cancel", work)
    finally:
        canceller.join(1.0)
        runner.close(0.5)

    assert result.status == "cancelled"
    assert result.cancelled is True


def test_operation_cancelled_exception_returns_cancelled():
    def work(emit, cancel):
        raise OperationCancelled("user cancelled")

    runner = OperationRunner(tick_s=0.005, render_interval_s=0.02)
    try:
        result = runner.run("cancelled", work)
    finally:
        runner.close(0.5)

    assert result.status == "cancelled"
    assert result.cancelled is True
    assert result.error is None
    assert result.value is None


def test_exception_returns_error_with_captured_exception():
    failure = ValueError("boom")

    def work(emit, cancel):
        raise failure

    runner = OperationRunner(tick_s=0.005, render_interval_s=0.02)
    try:
        result = runner.run("failing", work)
    finally:
        runner.close(0.5)

    assert result.status == "error"
    assert result.cancelled is False
    assert result.error is failure
    assert result.value is None


def test_base_exception_is_captured_without_excepthook_noise():
    hook_calls = []
    old_hook = threading.excepthook

    def hook(args):
        hook_calls.append(args)

    threading.excepthook = hook
    runner = OperationRunner(tick_s=0.005, render_interval_s=0.02)
    try:
        def work(emit, cancel):
            raise SystemExit(7)

        result = runner.run("system-exit", work)
    finally:
        threading.excepthook = old_hook
        runner.close(0.5)

    assert result.status == "error"
    assert isinstance(result.error, SystemExit)
    assert result.error.code == 7
    assert hook_calls == []


def test_ten_thousand_emissions_are_bounded_and_drop_oldest():
    max_events = 8
    first_seen = threading.Event()
    burst_done = threading.Event()
    events = []

    def work(emit, cancel):
        emit("progress", {"index": 0})
        assert first_seen.wait(2.0)
        for index in range(1, 10000):
            emit("progress", {"index": index})
        burst_done.set()
        return "ok"

    def on_event(event):
        events.append(event)
        if event.payload["index"] == 0:
            first_seen.set()
            assert burst_done.wait(2.0)

    runner = OperationRunner(
        max_events=max_events, tick_s=0.005, render_interval_s=0.02
    )
    try:
        result = runner.run("burst", work, on_event=on_event)
    finally:
        runner.close(0.5)

    assert result.status == "ok"
    assert result.value == "ok"
    indices = [event.payload["index"] for event in events]
    assert indices[0] == 0
    # While the main thread was blocked, the queue kept only the newest events.
    assert indices[1:] == list(range(10000 - max_events, 10000))
    assert len(events) <= max_events + 1
    assert 1 not in indices
    assert indices[-1] == 9999


def test_worker_busy_error_while_previous_thread_is_alive():
    release = threading.Event()
    started = threading.Event()
    ticks = 0

    def stubborn(emit, cancel):
        started.set()
        while not release.is_set():
            release.wait(0.005)
        return "late"

    def on_tick():
        nonlocal ticks
        ticks += 1
        return ticks >= 2

    runner = OperationRunner(
        tick_s=0.005, render_interval_s=0.02, join_grace_s=0.02
    )
    try:
        with pytest.raises(WorkerStuckError):
            runner.run("stubborn", stubborn, on_tick=on_tick)
        assert started.is_set()
        assert runner.busy is True
        with pytest.raises(WorkerBusyError):
            runner.run("second", lambda emit, cancel: "never")
    finally:
        release.set()
        assert wait_until(lambda: not runner.busy, 1.0)
        runner.close(0.5)


def test_new_operation_after_finish_gets_new_op_id_and_thread_name():
    runner = OperationRunner(tick_s=0.005, render_interval_s=0.02)
    info = {}

    def first_work(emit, cancel):
        thread = threading.current_thread()
        info["name"] = thread.name
        info["daemon"] = thread.daemon
        info["ident"] = thread.ident
        return 1

    try:
        first = runner.run("alpha", first_work)
        second = runner.run("beta", lambda emit, cancel: 2)
    finally:
        runner.close(0.5)

    assert first.status == "ok"
    assert first.value == 1
    assert second.status == "ok"
    assert second.value == 2
    assert first.op_id != second.op_id
    assert info["name"] == "rom-agent-worker-alpha"
    assert info["daemon"] is True
    assert info["ident"] != threading.get_ident()
    assert runner.busy is False


def test_old_operation_events_do_not_reach_new_operation():
    release = threading.Event()
    emitted_late = threading.Event()
    ticks = 0

    def stubborn(emit, cancel):
        emit("progress", {"op": 1})
        while not release.is_set():
            release.wait(0.005)
        emit("late", {"op": 1})
        emitted_late.set()
        return "late"

    def on_tick():
        nonlocal ticks
        ticks += 1
        return ticks >= 2

    runner = OperationRunner(
        max_events=8, tick_s=0.005, render_interval_s=0.02, join_grace_s=0.02
    )
    op1_events = []
    try:
        with pytest.raises(WorkerStuckError):
            runner.run("op1", stubborn, on_event=op1_events.append, on_tick=on_tick)
        assert runner.busy is True
    finally:
        release.set()
        assert emitted_late.wait(1.0)
        assert wait_until(lambda: not runner.busy, 1.0)

    assert all(event.payload["op"] == 1 for event in op1_events)

    op2_events = []
    try:
        result2 = runner.run(
            "op2",
            lambda emit, cancel: (emit("progress", {"op": 2}), "ok")[1],
            on_event=op2_events.append,
        )
    finally:
        runner.close(0.5)

    assert result2.status == "ok"
    assert op2_events
    assert all(event.op_id == result2.op_id for event in op2_events)
    assert all(event.payload["op"] == 2 for event in op2_events)
    assert all(event.stage != "late" for event in op2_events)


def test_callbacks_run_on_main_thread_never_on_worker():
    main_ident = threading.get_ident()
    seen = {"event": [], "tick": [], "render": [], "worker": None}
    ticks = 0

    def work(emit, cancel):
        seen["worker"] = threading.get_ident()
        emit("progress", {"value": 1})
        deadline = time.monotonic() + 1.0
        while not cancel.is_set() and time.monotonic() < deadline:
            cancel.wait(0.002)
        return "done"

    def on_event(event):
        seen["event"].append(threading.get_ident())

    def on_tick():
        nonlocal ticks
        ticks += 1
        seen["tick"].append(threading.get_ident())
        return ticks >= 2

    def on_render():
        seen["render"].append(threading.get_ident())

    runner = OperationRunner(
        tick_s=0.003, render_interval_s=0.002, join_grace_s=0.1
    )
    try:
        result = runner.run(
            "threads",
            work,
            on_event=on_event,
            on_tick=on_tick,
            on_render=on_render,
        )
    finally:
        runner.close(0.5)

    assert result.status == "cancelled"
    assert seen["event"]
    assert seen["tick"]
    assert seen["render"]
    assert seen["worker"] != main_ident
    for key in ("event", "tick", "render"):
        assert all(ident == main_ident for ident in seen[key])


class FakeClock:
    def __init__(self):
        self._now = 0.0
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            return self._now

    def advance(self, delta):
        with self._lock:
            self._now += delta


def test_on_render_respects_render_interval_with_fake_clock():
    clock = FakeClock()
    ack = threading.Event()
    render_times = []

    def work(emit, cancel):
        for index in range(50):
            ack.clear()
            emit("progress", {"index": index})
            if not ack.wait(1.0):
                break
        return "ok"

    def on_event(event):
        ack.set()
        clock.advance(0.02)

    def on_render():
        render_times.append(clock())

    runner = OperationRunner(
        tick_s=0.01,
        render_interval_s=0.15,
        clock=clock,
    )
    try:
        result = runner.run("render", work, on_event=on_event, on_render=on_render)
    finally:
        runner.close(0.5)

    assert result.status == "ok"
    assert len(render_times) >= 3
    assert render_times[0] >= 0.15
    for earlier, later in zip(render_times, render_times[1:]):
        assert later - earlier >= 0.15


def test_stuck_worker_raises_and_remains_busy_until_thread_dies():
    release = threading.Event()
    started = threading.Event()
    ticks = 0

    def stubborn(emit, cancel):
        started.set()
        while not release.is_set():
            release.wait(0.005)
        return "late"

    def on_tick():
        nonlocal ticks
        ticks += 1
        return ticks >= 2

    runner = OperationRunner(
        tick_s=0.005, render_interval_s=0.02, join_grace_s=0.02
    )
    try:
        start = time.monotonic()
        with pytest.raises(WorkerStuckError):
            runner.run("stubborn", stubborn, on_tick=on_tick)
        assert time.monotonic() - start < 1.0
        assert started.is_set()
        assert runner.busy is True

        # close() is bounded and still rejects new operations.
        assert runner.close(timeout_s=0.02) is False
        assert runner.busy is True
        with pytest.raises(WorkerBusyError):
            runner.run("closed", lambda emit, cancel: "never")
    finally:
        release.set()
        assert wait_until(lambda: not runner.busy, 1.0)
        assert runner.close(timeout_s=0.5) is True


def test_wait_returns_none_when_idle_and_result_after_completion():
    runner = OperationRunner(tick_s=0.005, join_grace_s=0.02)
    assert runner.wait(0.05) is None

    release = threading.Event()
    ticks = 0

    def stubborn(emit, cancel):
        while not release.is_set():
            release.wait(0.005)
        return "late"

    def on_tick():
        nonlocal ticks
        ticks += 1
        return ticks >= 2

    try:
        with pytest.raises(WorkerStuckError):
            runner.run("waitable", stubborn, on_tick=on_tick)
        start = time.monotonic()
        # Grace already expired: wait must not hang even without a timeout.
        assert runner.wait() is None
        assert time.monotonic() - start < 0.5
    finally:
        release.set()

    result = runner.wait(timeout_s=1.0)
    assert result is not None
    assert result.status == "cancelled"
    assert result.cancelled is True
    runner.close(0.5)


def test_close_cancels_joins_thread_and_rejects_new_operations():
    started = threading.Event()
    closed_result = {}
    runner = OperationRunner(tick_s=0.005, render_interval_s=0.02)

    def work(emit, cancel):
        started.set()
        while not cancel.is_set():
            cancel.wait(0.002)
        return "done"

    def on_tick():
        if not started.is_set():
            return False
        closed_result["value"] = runner.close(timeout_s=0.5)
        return True

    result = runner.run("closable", work, on_tick=on_tick)

    assert result.status == "cancelled"
    assert closed_result["value"] is True
    assert runner.busy is False
    with pytest.raises(WorkerBusyError):
        runner.run("after-close", lambda emit, cancel: "never")


def test_close_when_idle_rejects_new_operations():
    runner = OperationRunner(tick_s=0.005, render_interval_s=0.02)
    assert runner.close(timeout_s=0.1) is True
    assert runner.busy is False
    with pytest.raises(WorkerBusyError):
        runner.run("never", lambda emit, cancel: "never")


def test_emit_copies_dict_payload_shallowly():
    events = []

    def work(emit, cancel):
        payload = {"value": 1}
        emit("progress", payload)
        payload["value"] = 2
        payload["extra"] = True
        return "ok"

    runner = OperationRunner(tick_s=0.005, render_interval_s=0.02)
    try:
        result = runner.run("payload", work, on_event=events.append)
    finally:
        runner.close(0.5)

    assert result.status == "ok"
    assert len(events) == 1
    assert events[0].stage == "progress"
    assert events[0].payload == {"value": 1}
    assert events[0].op_id == result.op_id
