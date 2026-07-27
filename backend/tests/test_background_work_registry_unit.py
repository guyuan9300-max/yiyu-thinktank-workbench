from __future__ import annotations

import threading
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor

from app.services.background_work_registry import BackgroundWorkRegistry


def test_registry_signals_and_joins_a_cooperative_worker() -> None:
    registry = BackgroundWorkRegistry()
    entered = threading.Event()

    def worker(stop_event: threading.Event) -> None:
        entered.set()
        stop_event.wait(timeout=5.0)

    registry.start_thread("cooperative-worker", worker)
    assert entered.wait(timeout=1.0)
    assert registry.alive_thread_names() == ["cooperative-worker"]

    registry.stop_and_join(join_timeout_seconds=1.0)

    assert registry.alive_thread_names() == []
    assert registry.snapshot()["cooperative-worker"]["status"] == "stopped"


def test_registry_waits_for_running_executor_work_and_cancels_pending_work() -> None:
    registry = BackgroundWorkRegistry()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="registry-test")
    registry.register_executor("answers", executor)
    running = threading.Event()
    release = threading.Event()
    pending_ran = threading.Event()

    def running_job() -> None:
        running.set()
        release.wait(timeout=5.0)

    first = executor.submit(running_job)
    second = executor.submit(pending_ran.set)
    assert running.wait(timeout=1.0)

    shutdown_done = threading.Event()
    shutdown_thread = threading.Thread(
        target=lambda: (
            registry.stop_and_join(join_timeout_seconds=1.0),
            shutdown_done.set(),
        )
    )
    shutdown_thread.start()
    time.sleep(0.05)
    assert not shutdown_done.is_set()

    release.set()
    shutdown_thread.join(timeout=1.0)

    assert shutdown_done.is_set()
    assert first.done()
    assert second.cancelled()
    assert not pending_ran.is_set()
    assert registry.snapshot()["answers"]["status"] == "stopped"


def test_registry_refuses_new_work_after_shutdown_begins() -> None:
    registry = BackgroundWorkRegistry()
    registry.stop_and_join(join_timeout_seconds=0.1)

    try:
        registry.start_thread("late-worker", lambda _stop: None)
    except RuntimeError as exc:
        assert "shutting down" in str(exc)
    else:  # pragma: no cover - defensive assertion
        raise AssertionError("registry accepted work after shutdown")


def test_executor_replacement_cannot_escape_concurrent_shutdown() -> None:
    registry = BackgroundWorkRegistry()
    old_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="old-pool")
    new_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="new-pool")
    registry.register_executor("answers", old_executor)
    old_running = threading.Event()
    release_old = threading.Event()

    def old_job() -> None:
        old_running.set()
        release_old.wait(timeout=5.0)

    old_executor.submit(old_job)
    assert old_running.wait(timeout=1.0)

    replacement_done = threading.Event()
    replacement_errors: list[BaseException] = []

    def replace() -> None:
        try:
            registry.replace_executor("answers", new_executor)
        except BaseException as exc:  # pragma: no cover - diagnostic capture
            replacement_errors.append(exc)
        finally:
            replacement_done.set()

    replacing = threading.Thread(target=replace, name="replace-executor")
    replacing.start()
    time.sleep(0.05)
    assert not replacement_done.is_set()

    shutdown_done = threading.Event()
    shutting_down = threading.Thread(
        target=lambda: (
            registry.stop_and_join(join_timeout_seconds=1.0),
            shutdown_done.set(),
        ),
        name="shutdown-registry",
    )
    shutting_down.start()
    time.sleep(0.05)

    release_old.set()
    replacing.join(timeout=1.0)
    shutting_down.join(timeout=1.0)

    assert replacement_done.is_set()
    assert shutdown_done.is_set()
    assert len(replacement_errors) == 1
    assert isinstance(replacement_errors[0], RuntimeError)
    assert "shutting down" in str(replacement_errors[0])
    assert registry.snapshot()["answers"]["status"] == "stopped"
    try:
        new_executor.submit(lambda: None)
    except RuntimeError:
        pass
    else:  # pragma: no cover - defensive assertion
        raise AssertionError("replacement executor escaped concurrent shutdown")


def test_shutdown_cancels_queued_future_before_joining_waiting_worker() -> None:
    registry = BackgroundWorkRegistry()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dependency-pool")
    registry.register_executor("dependency-pool", executor)
    executor_busy = threading.Event()
    release_running = threading.Event()
    worker_released = threading.Event()

    def running_job() -> None:
        executor_busy.set()
        release_running.wait(timeout=5.0)

    executor.submit(running_job)
    assert executor_busy.wait(timeout=1.0)
    queued = executor.submit(lambda: None)

    def waiting_worker(_stop_event: threading.Event) -> None:
        try:
            queued.result(timeout=5.0)
        except CancelledError:
            worker_released.set()

    registry.start_thread("future-waiter", waiting_worker)
    try:
        shutdown_error: list[BaseException] = []

        def shutdown() -> None:
            try:
                registry.stop_and_join(join_timeout_seconds=0.5)
            except BaseException as exc:  # pragma: no cover - diagnostic capture
                shutdown_error.append(exc)

        shutdown_thread = threading.Thread(target=shutdown, name="dependency-shutdown")
        shutdown_thread.start()
        assert worker_released.wait(timeout=0.3)
        release_running.set()
        shutdown_thread.join(timeout=1.0)

        assert shutdown_error == []
        assert not shutdown_thread.is_alive()
        assert queued.cancelled()
    finally:
        release_running.set()
