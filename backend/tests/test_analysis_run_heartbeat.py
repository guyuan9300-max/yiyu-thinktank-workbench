from __future__ import annotations

import time

from app.services.analysis_run_heartbeat import analysis_run_heartbeat


class _RecordingDb:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def execute(self, sql: str, params: tuple[object, ...]) -> None:
        self.calls.append((sql, params))


def test_live_generation_renews_only_owned_running_phase() -> None:
    db = _RecordingDb()
    ticks = iter(f"2026-07-27T00:00:0{index}" for index in range(20))

    with analysis_run_heartbeat(
        db,
        run_id="analysis_live",
        now_factory=lambda: next(ticks),
        interval_seconds=0.01,
    ) as heartbeat:
        time.sleep(0.045)

    count_after_exit = len(db.calls)
    time.sleep(0.025)
    assert count_after_exit >= 4
    assert len(db.calls) == count_after_exit, "退出模型调用后必须停止续租"
    assert heartbeat.heartbeat_count == count_after_exit
    for sql, params in db.calls:
        assert "status IN ('queued', 'running')" in sql
        assert "phase = 'generating_long_answer'" in sql
        assert params[1] == "analysis_live"


def test_inline_generation_without_run_id_does_not_start_heartbeat() -> None:
    db = _RecordingDb()

    with analysis_run_heartbeat(
        db,
        run_id=None,
        now_factory=lambda: "2026-07-27T00:00:00",
        interval_seconds=0.01,
    ) as heartbeat:
        time.sleep(0.02)

    assert heartbeat.heartbeat_count == 0
    assert db.calls == []
