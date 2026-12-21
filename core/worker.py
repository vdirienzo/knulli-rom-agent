"""Cancelable single-flight worker thread for blocking I/O operations.

The worker thread runs only blocking work and never touches the UI.  The main
thread owns every callback: it drains progress events from a bounded queue,
pumps periodic tick/render hooks and enforces the cancellation grace period.
"""

from __future__ import annotations

import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


class OperationCancelled(Exception):
    """Raised by work functions to signal cooperative cancellation."""


class WorkerBusyError(RuntimeError):
    """Raised when an operation cannot start because a worker is still alive."""


class WorkerStuckError(RuntimeError):
    """Raised when a cancelled worker does not stop within the grace period."""


@dataclass(frozen=True)
class ProgressEvent:
    """Progress notification emitted by a worker for one operation."""

    op_id: str
    stage: str
    payload: dict = field(default_factory=dict)


@dataclass(frozen=True)
class OperationResult:
    """Final outcome of an operation run by :class:`OperationRunner`."""

    op_id: str
    status: str
    value: Any = None
    error: Optional[BaseException] = None
    cancelled: bool = False


class _ActiveOperation:
    """Per-operation synchronization state shared by worker and main thread."""

    def __init__(self, op_id: str) -> None:
        self.op_id = op_id
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.result: Optional[OperationResult] = None
        self.thread: Optional[threading.Thread] = None
        self.cancel_time: Optional[float] = None


class OperationRunner:
    """Run at most one cancelable worker thread at a time.

    ``run`` is called from the main thread and blocks there, pumping callbacks
    until the worker finishes.  The worker receives a non-blocking ``emit``
    backed by a bounded queue (oldest events are dropped when full) and a
    ``threading.Event`` that is set when cancellation is requested.
    """

    def __init__(
        self,
        *,
        max_events: int = 64,
        tick_s: float = 0.05,
        render_interval_s: float = 0.15,
        join_grace_s: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_events < 1:
            raise ValueError("max_events must be at least 1")
        if tick_s <= 0:
            raise ValueError("tick_s must be positive")
        if render_interval_s <= 0:
            raise ValueError("render_interval_s must be positive")
        if join_grace_s < 0:
            raise ValueError("join_grace_s must not be negative")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.max_events = int(max_events)
        self.tick_s = float(tick_s)
        self.render_interval_s = float(render_interval_s)
        self.join_grace_s = float(join_grace_s)
        self.clock = clock
        self._lock = threading.Lock()
        self._queue: "queue.Queue[ProgressEvent]" = queue.Queue(maxsize=self.max_events)
        self._active: Optional[_ActiveOperation] = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._seq = 0

    @property
    def busy(self) -> bool:
        """Whether a worker thread is currently alive."""

        with self._lock:
            thread = self._thread
        return thread is not None and thread.is_alive()

    def _mark_cancel(self, active: _ActiveOperation) -> None:
        active.cancel.set()
        if active.cancel_time is None:
            with self._lock:
                if active.cancel_time is None:
                    active.cancel_time = time.monotonic()

    @staticmethod
    def _check_owner(owner: int) -> None:
        if threading.get_ident() != owner:
            raise RuntimeError("OperationRunner callbacks must run on the calling thread")

    def _drain_events(
        self,
        active: _ActiveOperation,
        on_event: Optional[Callable[[ProgressEvent], Any]],
        owner: int,
        limit: Optional[int] = None,
    ) -> None:
        count = 0
        while True:
            if limit is not None and count >= limit:
                return
            try:
                event = self._queue.get_nowait()
            except queue.Empty:
                return
            count += 1
            if event.op_id != active.op_id:
                continue
            if on_event is not None:
                self._check_owner(owner)
                on_event(event)

    def run(
        self,
        kind: str,
        work: Callable[[Callable[[str, dict], None], threading.Event], Any],
        *,
        on_event: Optional[Callable[[ProgressEvent], Any]] = None,
        on_tick: Optional[Callable[[], Any]] = None,
        on_render: Optional[Callable[[], Any]] = None,
    ) -> OperationResult:
        """Run ``work(emit, cancel)`` on a daemon worker and pump the UI.

        Raises :class:`WorkerBusyError` if a previous worker thread is still
        alive or if the runner has been closed.  Raises
        :class:`WorkerStuckError` if a cancelled worker stays alive past
        ``join_grace_s``; the runner then remains busy until that thread dies.
        """

        owner = threading.get_ident()
        with self._lock:
            if self._closed:
                raise WorkerBusyError("operation runner is closed")
            previous = self._thread
            if previous is not None and previous.is_alive():
                raise WorkerBusyError(
                    "worker thread {} is still alive".format(previous.name)
                )
            if previous is not None:
                previous.join(timeout=0.0)
                self._thread = None
            self._seq += 1
            op_id = "op-{}-{}".format(self._seq, uuid.uuid4().hex[:8])
            active = _ActiveOperation(op_id)
            self._active = active

        # Discard events left over from any older operation.
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

        cancel_event = active.cancel
        event_queue = self._queue

        def emit(stage: str, payload: Optional[dict] = None) -> None:
            if payload is None:
                data: dict = {}
            elif isinstance(payload, dict):
                data = dict(payload)
            else:
                try:
                    data = dict(payload)
                except (TypeError, ValueError):
                    data = {"value": payload}
            stage_text = stage if isinstance(stage, str) else str(stage)
            event = ProgressEvent(op_id=op_id, stage=stage_text, payload=data)
            while True:
                try:
                    event_queue.put_nowait(event)
                    return
                except queue.Full:
                    try:
                        event_queue.get_nowait()
                    except queue.Empty:
                        pass

        def target() -> None:
            result: Optional[OperationResult] = None
            try:
                try:
                    value = work(emit, cancel_event)
                except OperationCancelled:
                    result = OperationResult(
                        op_id=op_id, status="cancelled", cancelled=True
                    )
                except BaseException as exc:  # noqa: BLE001 - captured as data
                    if cancel_event.is_set():
                        result = OperationResult(
                            op_id=op_id, status="cancelled", cancelled=True
                        )
                    else:
                        result = OperationResult(
                            op_id=op_id, status="error", error=exc
                        )
                else:
                    if cancel_event.is_set():
                        result = OperationResult(
                            op_id=op_id, status="cancelled", cancelled=True
                        )
                    else:
                        result = OperationResult(
                            op_id=op_id, status="ok", value=value
                        )
            except BaseException as exc:  # noqa: BLE001 - never reach excepthook
                result = OperationResult(op_id=op_id, status="error", error=exc)
            finally:
                if result is None:
                    result = OperationResult(
                        op_id=op_id,
                        status="error",
                        error=RuntimeError("worker terminated without a result"),
                    )
                try:
                    with self._lock:
                        if self._active is active:
                            active.result = result
                finally:
                    active.done.set()

        thread = threading.Thread(
            target=target,
            name="rom-agent-worker-{}".format(kind),
            daemon=True,
        )
        active.thread = thread
        with self._lock:
            self._thread = thread
        try:
            thread.start()
        except BaseException:
            with self._lock:
                if self._active is active:
                    self._active = None
                if self._thread is thread:
                    self._thread = None
            active.done.set()
            raise

        last_tick = self.clock()
        last_render = self.clock()
        wait_s = max(0.001, min(self.tick_s, self.render_interval_s))

        while not active.done.is_set():
            now = self.clock()
            if on_tick is not None and now - last_tick >= self.tick_s:
                last_tick = now
                self._check_owner(owner)
                if on_tick():
                    self._mark_cancel(active)

            now = self.clock()
            if on_render is not None and now - last_render >= self.render_interval_s:
                last_render = now
                self._check_owner(owner)
                on_render()

            if active.done.is_set():
                break

            timeout = wait_s
            if active.cancel.is_set():
                cancel_time = active.cancel_time
                if cancel_time is None:
                    self._mark_cancel(active)
                    cancel_time = active.cancel_time
                remaining = cancel_time + self.join_grace_s - time.monotonic()
                if remaining <= 0:
                    self._drain_events(
                        active, on_event, owner, limit=self.max_events
                    )
                    if active.done.is_set():
                        break
                    if thread.is_alive():
                        raise WorkerStuckError(
                            "worker thread {} did not stop within {}s after cancellation".format(
                                thread.name, self.join_grace_s
                            )
                        )
                    timeout = wait_s
                else:
                    timeout = min(timeout, remaining)

            try:
                event = self._queue.get(timeout=timeout)
            except queue.Empty:
                continue
            if event.op_id == active.op_id and on_event is not None:
                self._check_owner(owner)
                on_event(event)

        if thread.is_alive():
            thread.join(timeout=0.5)

        # Deliver every remaining event for this operation.
        self._drain_events(active, on_event, owner, limit=None)

        now = self.clock()
        if on_tick is not None and now - last_tick >= self.tick_s:
            last_tick = now
            self._check_owner(owner)
            if on_tick():
                self._mark_cancel(active)
        now = self.clock()
        if on_render is not None and now - last_render >= self.render_interval_s:
            last_render = now
            self._check_owner(owner)
            on_render()

        with self._lock:
            result = active.result
            if self._active is active:
                self._active = None
            if self._thread is thread and not thread.is_alive():
                self._thread = None

        if result is None:
            result = OperationResult(
                op_id=op_id,
                status="error",
                error=RuntimeError("worker finished without a result"),
            )
        if active.cancel.is_set() and result.status != "cancelled":
            result = OperationResult(op_id=op_id, status="cancelled", cancelled=True)
        return result

    def cancel(self) -> None:
        """Request cancellation of the active operation, if any."""

        with self._lock:
            active = self._active
        if active is not None:
            self._mark_cancel(active)

    def wait(self, timeout_s: Optional[float] = None) -> Optional[OperationResult]:
        """Wait for the active operation and return its result when available.

        Returns ``None`` if there is no active operation, if ``timeout_s``
        expires first, or if a cancelled worker exceeds ``join_grace_s``.  The
        wait never hangs on a stuck worker once cancellation has been requested.
        """

        with self._lock:
            active = self._active
            thread = self._thread
        if active is None:
            return None

        deadline: Optional[float] = None
        if timeout_s is not None:
            deadline = time.monotonic() + max(0.0, float(timeout_s))

        while True:
            if active.done.is_set():
                if (
                    thread is not None
                    and thread.is_alive()
                    and thread is not threading.current_thread()
                ):
                    thread.join(timeout=0.1)
                return active.result
            if thread is not None and not thread.is_alive():
                return None

            now = time.monotonic()
            wait_until = deadline
            if wait_until is None and active.cancel.is_set():
                cancel_time = active.cancel_time
                if cancel_time is None:
                    self._mark_cancel(active)
                    cancel_time = active.cancel_time
                wait_until = cancel_time + self.join_grace_s
            if wait_until is not None and now >= wait_until:
                if active.done.is_set():
                    continue
                return None

            if wait_until is None:
                step = self.tick_s
            else:
                step = min(max(0.0, wait_until - now), self.tick_s)
            if step <= 0:
                if active.done.is_set():
                    continue
                if wait_until is not None and now >= wait_until:
                    return None
                step = 0.001
            active.done.wait(timeout=step)

    def close(self, timeout_s: float = 2.0) -> bool:
        """Cancel any active operation, wait bounded and reject new runs.

        Returns ``True`` if no worker thread remains alive, ``False`` if a
        stuck thread is still running after ``timeout_s``.
        """

        with self._lock:
            self._closed = True
            active = self._active
            thread = self._thread
        if active is not None:
            self._mark_cancel(active)
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=max(0.0, float(timeout_s)))
        alive = thread is not None and thread.is_alive()
        with self._lock:
            if self._thread is thread and thread is not None and not thread.is_alive():
                self._thread = None
        return not alive
