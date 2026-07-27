"""App-owned background work lifecycle.

The registry is deliberately small: it gives every long-lived worker one owner,
one stop signal and one join point.  Database shutdown must happen only after
``stop_and_join`` returns successfully.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable


@dataclass
class _ThreadWork:
    name: str
    stop_event: threading.Event
    thread: threading.Thread
    status: str = "starting"
    error: str = ""


@dataclass
class _ExecutorWork:
    name: str
    executor: ThreadPoolExecutor
    status: str = "running"


class BackgroundWorkRegistry:
    """Own threads and executors for exactly one application instance."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._threads: dict[str, _ThreadWork] = {}
        self._executors: dict[str, _ExecutorWork] = {}
        self._retired_executors: list[_ExecutorWork] = []
        self._shutting_down = False

    def start_thread(
        self,
        name: str,
        target: Callable[[threading.Event], None],
        *,
        stop_event: threading.Event | None = None,
        daemon: bool = True,
    ) -> threading.Thread:
        """Start one app-owned cooperative worker.

        ``target`` must periodically observe the supplied event.  Duplicate
        live names are rejected within this app instance; no process-global
        thread enumeration is used.
        """

        worker_stop = stop_event or threading.Event()
        with self._lock:
            if self._shutting_down:
                raise RuntimeError("background work registry is shutting down")
            existing = self._threads.get(name)
            if existing is not None and existing.thread.is_alive():
                raise RuntimeError(f"background worker already running: {name}")

            def run() -> None:
                with self._lock:
                    work = self._threads[name]
                    work.status = "running"
                try:
                    target(worker_stop)
                except BaseException as exc:
                    with self._lock:
                        work = self._threads[name]
                        work.status = "failed"
                        work.error = f"{exc.__class__.__name__}: {exc}"
                    raise
                else:
                    with self._lock:
                        work = self._threads[name]
                        work.status = "stopped"

            thread = threading.Thread(target=run, name=name, daemon=daemon)
            self._threads[name] = _ThreadWork(
                name=name,
                stop_event=worker_stop,
                thread=thread,
            )
            thread.start()
            return thread

    def register_executor(self, name: str, executor: ThreadPoolExecutor) -> None:
        with self._lock:
            if self._shutting_down:
                raise RuntimeError("background work registry is shutting down")
            existing = self._executors.get(name)
            if existing is not None and existing.executor is not executor:
                raise RuntimeError(f"background executor already registered: {name}")
            self._executors[name] = _ExecutorWork(name=name, executor=executor)

    def create_executor(
        self,
        name: str,
        *,
        max_workers: int,
        thread_name_prefix: str | None = None,
    ) -> ThreadPoolExecutor:
        """Create and publish one executor at the same app-owned commit point.

        ``ThreadPoolExecutor`` does not start worker threads until its first
        submission.  Constructing it under the registry lock therefore avoids
        the caller-created/pre-publication gap while keeping the registry small.
        """

        with self._lock:
            if self._shutting_down:
                raise RuntimeError("background work registry is shutting down")
            if name in self._executors:
                raise RuntimeError(f"background executor already registered: {name}")
            executor = ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix=thread_name_prefix or name,
            )
            self._executors[name] = _ExecutorWork(name=name, executor=executor)
            return executor

    def submit_owned(
        self,
        executor_name: str,
        target: Callable[..., object],
        /,
        *args: object,
        **kwargs: object,
    ) -> Future[object]:
        """Atomically fence shutdown and submit work to an owned executor."""

        with self._lock:
            if self._shutting_down:
                raise RuntimeError("background work registry is shutting down")
            work = self._executors.get(executor_name)
            if work is None:
                raise RuntimeError(
                    f"background executor is not registered: {executor_name}"
                )
            if work.status != "running":
                raise RuntimeError(
                    f"background executor is not accepting work: {executor_name}"
                )
            # stop_and_join takes the same lock before it sets the shutdown
            # fence.  Therefore a submission is either accepted here and then
            # drained, or rejected before Executor.submit can run.
            return work.executor.submit(target, *args, **kwargs)

    def submit_owned_batch(
        self,
        executor_name: str,
        targets: list[Callable[[], object]],
        *,
        before_start: Callable[[], None] | None = None,
    ) -> list[Future[object]]:
        """Atomically admit a batch and release it only after sync commit.

        Every submitted runner waits behind one private start gate.  Shutdown
        takes the same registry lock, so it can observe only one of two states:

        * the whole batch and ``before_start`` callback were accepted; or
        * no target was allowed to execute.

        If executor admission or the synchronous callback fails, the abort
        flag is published before the gate opens, queued futures are canceled,
        and already-started wrappers return without calling business targets.
        """

        start_gate = threading.Event()
        abort_batch = threading.Event()
        futures: list[Future[object]] = []

        def gated(target: Callable[[], object]) -> object | None:
            start_gate.wait()
            if abort_batch.is_set():
                return None
            return target()

        with self._lock:
            if self._shutting_down:
                raise RuntimeError("background work registry is shutting down")
            work = self._executors.get(executor_name)
            if work is None:
                raise RuntimeError(
                    f"background executor is not registered: {executor_name}"
                )
            if work.status != "running":
                raise RuntimeError(
                    f"background executor is not accepting work: {executor_name}"
                )
            try:
                for target in targets:
                    futures.append(work.executor.submit(gated, target))
                if before_start is not None:
                    before_start()
            except BaseException:
                abort_batch.set()
                start_gate.set()
                for future in futures:
                    future.cancel()
                raise
            start_gate.set()
        return futures

    def ensure_accepting(self) -> None:
        """Fail before synchronous callers touch DB once shutdown has begun."""

        with self._lock:
            if self._shutting_down:
                raise RuntimeError("background work registry is shutting down")

    def replace_executor(self, name: str, executor: ThreadPoolExecutor) -> None:
        """Drain an existing executor without escaping concurrent shutdown.

        Draining happens outside the registry lock because a pool task may
        itself need registry state while it finishes.  The second locked check
        is the commit point: if shutdown began meanwhile, the caller-created
        replacement is closed here and never becomes unowned work.
        """

        with self._lock:
            if self._shutting_down:
                raise RuntimeError("background work registry is shutting down")
            existing = self._executors.get(name)
            if existing is not None and existing.executor is executor:
                return
            if existing is None:
                self._executors[name] = _ExecutorWork(name=name, executor=executor)
                return
            existing.status = "draining"

        existing.executor.shutdown(wait=True, cancel_futures=True)

        reject_reason = ""
        with self._lock:
            existing.status = "stopped"
            if self._shutting_down:
                reject_reason = "background work registry is shutting down"
            elif self._executors.get(name) is not existing:
                reject_reason = f"background executor changed concurrently: {name}"
            else:
                self._executors[name] = _ExecutorWork(name=name, executor=executor)
                return

        # The replacement was constructed by the caller before this method.
        # Close it on rejection so a failed hand-off cannot leak a live pool.
        executor.shutdown(wait=True, cancel_futures=True)
        raise RuntimeError(reject_reason)

    def replace_executor_nonblocking(self, name: str, executor: ThreadPoolExecutor) -> None:
        """Fence a stuck generation and publish its replacement immediately.

        A timed-out worker cannot be synchronously killed by Python.  Waiting
        for its executor here would turn a health/poll HTTP request into the
        same deadlock.  The old generation remains registry-owned and is fully
        joined during application shutdown; new submissions are routed only to
        the replacement generation.
        """

        old: _ExecutorWork | None
        with self._lock:
            if self._shutting_down:
                raise RuntimeError("background work registry is shutting down")
            old = self._executors.get(name)
            if old is not None and old.executor is executor:
                return
            if old is not None:
                old.status = "retired"
                self._retired_executors.append(old)
            self._executors[name] = _ExecutorWork(name=name, executor=executor)

        if old is not None:
            old.executor.shutdown(wait=False, cancel_futures=True)

    def stop_and_join(self, *, join_timeout_seconds: float | None = None) -> None:
        """Stop accepting work, cancel queued futures and wait for DB users.

        A timeout is useful in tests and diagnostics.  Production callers may
        pass ``None`` to preserve the hard invariant that shutdown never
        returns while an owned worker can still touch the database.
        """

        with self._lock:
            self._shutting_down = True
            threads = list(self._threads.values())
            executors = [*self._executors.values(), *self._retired_executors]
        for work in threads:
            work.stop_event.set()

        # Reject new submissions and cancel queued futures before joining
        # workers.  A cooperative worker may be blocked on a queued future;
        # canceling first lets Future.result() release it instead of creating a
        # deterministic thread -> executor shutdown deadlock.  Running futures
        # are drained after workers have observed their stop signals.
        for work in executors:
            if isinstance(work.executor, ThreadPoolExecutor):
                work.executor.shutdown(wait=False, cancel_futures=True)
                with self._lock:
                    work.status = "draining"

        deadline = (
            None
            if join_timeout_seconds is None
            else time.monotonic() + max(0.0, join_timeout_seconds)
        )
        timed_out: list[str] = []
        for work in threads:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            work.thread.join(timeout=remaining)
            if work.thread.is_alive():
                with self._lock:
                    work.status = "stop_timeout"
                timed_out.append(work.name)

        # The second shutdown is idempotent and waits for already-running work.
        # It is the executor equivalent of joining a thread before DB close.
        for work in executors:
            work.executor.shutdown(wait=True, cancel_futures=True)
            with self._lock:
                work.status = "stopped"

        if timed_out:
            raise RuntimeError(
                "background workers did not stop before database shutdown: "
                + ", ".join(sorted(timed_out))
            )

    def alive_thread_names(self) -> list[str]:
        with self._lock:
            return sorted(
                work.name for work in self._threads.values() if work.thread.is_alive()
            )

    def snapshot(self) -> dict[str, dict[str, str]]:
        with self._lock:
            snapshot = {
                name: {
                    "kind": "thread",
                    "status": work.status,
                    "error": work.error,
                }
                for name, work in self._threads.items()
            }
            snapshot.update(
                {
                    name: {"kind": "executor", "status": work.status, "error": ""}
                    for name, work in self._executors.items()
                }
            )
            return snapshot
