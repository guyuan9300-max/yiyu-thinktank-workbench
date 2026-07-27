"""Lease-like heartbeat for a live external model generation.

The stale-run reaper is allowed to close abandoned work quickly.  A healthy
provider call can legitimately spend longer than that threshold without
streaming tokens, so the worker must renew its own authoritative ``updated_at``
while it still owns the synchronous model call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from threading import Event, Thread
from typing import Any, Callable


logger = logging.getLogger(__name__)


@dataclass
class AnalysisRunHeartbeat:
    db: Any
    run_id: str
    now_factory: Callable[[], str]
    interval_seconds: float = 15.0
    heartbeat_count: int = 0
    _stop: Event = field(default_factory=Event, init=False, repr=False)
    _thread: Thread | None = field(default=None, init=False, repr=False)

    def _beat(self) -> None:
        normalized_run_id = str(self.run_id or "").strip()
        if not normalized_run_id:
            return
        self.db.execute(
            """
            UPDATE client_analysis_runs
               SET updated_at = ?
             WHERE id = ?
               AND status IN ('queued', 'running')
               AND phase = 'generating_long_answer'
            """,
            (self.now_factory(), normalized_run_id),
        )
        self.heartbeat_count += 1

    def _loop(self) -> None:
        while not self._stop.wait(timeout=max(0.01, float(self.interval_seconds))):
            try:
                self._beat()
            except Exception as exc:  # noqa: BLE001
                # A heartbeat must never replace the real generation result.
                # If the DB remains unavailable, the normal stale/restart
                # recovery still owns the eventual terminal decision.
                logger.warning(
                    "[analysis-run-heartbeat] run=%s failed: %s",
                    self.run_id,
                    exc,
                )

    def __enter__(self) -> "AnalysisRunHeartbeat":
        if not str(self.run_id or "").strip():
            return self
        self._beat()
        self._thread = Thread(
            target=self._loop,
            name=f"analysis-run-heartbeat-{self.run_id}",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


def analysis_run_heartbeat(
    db: Any,
    *,
    run_id: str | None,
    now_factory: Callable[[], str],
    interval_seconds: float = 15.0,
) -> AnalysisRunHeartbeat:
    return AnalysisRunHeartbeat(
        db=db,
        run_id=str(run_id or "").strip(),
        now_factory=now_factory,
        interval_seconds=interval_seconds,
    )
