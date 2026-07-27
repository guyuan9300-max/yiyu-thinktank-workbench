"""数据中心广播第二轮反对组：L1 原子性与批次账本红门。"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

import pytest

from app.services import data_center_broadcast as broadcast
from app.db import Database
from app.services.background_work_registry import BackgroundWorkRegistry


class _TransactionalProbe:
    """只模拟本红门需要的 Database 自动提交/事务回滚语义。"""

    def __init__(self) -> None:
        self.effects: list[str] = []
        self._staged: list[str] | None = None

    def execute(self, label: str, _params: tuple[Any, ...] = ()) -> None:
        if self._staged is None:
            self.effects.append(label)
        else:
            self._staged.append(label)

    def run_in_transaction(self, callback: Callable[[object], Any]) -> Any:
        assert self._staged is None
        self._staged = []
        try:
            result = callback(object())
        except BaseException:
            self._staged = None
            raise
        else:
            self.effects.extend(self._staged)
            self._staged = None
            return result


def test_l1_failure_must_abort_all_derived_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L1 不成立时，任何 L2/L3 都不能开始，更不能返回“已排队”。"""

    broadcast.reset_throttle()
    branch_ran = threading.Event()
    monkeypatch.setattr(
        broadcast,
        "_enqueue_analysis_job",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("analysis-l1-failed")),
    )
    monkeypatch.setattr(
        broadcast,
        "_bg_portrait_build",
        lambda *_args: branch_ran.set(),
    )
    registry = BackgroundWorkRegistry()
    dispatcher = broadcast.DataCenterBroadcastDispatcher(registry, max_workers=1)
    db = _TransactionalProbe()
    try:
        with pytest.raises(RuntimeError, match="analysis-l1-failed"):
            broadcast.broadcast_data_changed(
                db,
                object(),
                dispatcher=dispatcher,
                client_id="l1-abort-client",
                scope="second-opposition",
                sync_portrait=True,
                sync_narrative=False,
                sync_thoughts=False,
                sync_self_verify=False,
            )
        assert not branch_ran.wait(timeout=0.05)
        assert dispatcher.snapshot() == {}
        assert not any(
            key[0] == "l1-abort-client" for key in broadcast._THROTTLE_STATE
        ), "L1 失败后 throttle 仍会吞掉下一次真实变更"
    finally:
        registry.stop_and_join(join_timeout_seconds=1.0)


def test_two_l1_writes_must_rollback_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """analysis 已写、stale 再失败时，两者必须一起回滚。"""

    db = _TransactionalProbe()

    def write_analysis(target: _TransactionalProbe, *_args: Any) -> None:
        target.execute("analysis")

    def fail_after_stale(target: _TransactionalProbe, *_args: Any) -> None:
        target.execute("narrative_stale")
        raise RuntimeError("stale-l1-failed")

    monkeypatch.setattr(broadcast, "_enqueue_analysis_job", write_analysis)
    monkeypatch.setattr(broadcast, "_mark_narrative_stale", fail_after_stale)
    registry = BackgroundWorkRegistry()
    dispatcher = broadcast.DataCenterBroadcastDispatcher(registry, max_workers=1)
    try:
        with pytest.raises(RuntimeError, match="stale-l1-failed"):
            broadcast.broadcast_data_changed(
                db,
                object(),
                dispatcher=dispatcher,
                client_id="l1-atomic-client",
                scope="second-opposition",
                sync_portrait=False,
                sync_narrative=True,
                sync_thoughts=False,
                sync_self_verify=False,
            )
        assert db.effects == [], f"L1 留下了半成功副作用: {db.effects!r}"
        assert dispatcher.snapshot() == {}
    finally:
        registry.stop_and_join(join_timeout_seconds=1.0)


def test_two_l1_writes_rollback_on_real_database_wrapper(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """用生产 Database 的自动提交语义复核：第二写失败不得留下第一写。"""

    db = Database(tmp_path / "l1-atomic.db")

    def write_analysis(target: Database, *_args: Any) -> None:
        target.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            ("second_opposition_analysis", "written"),
        )

    def fail_after_stale(target: Database, *_args: Any) -> None:
        target.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            ("second_opposition_stale", "written"),
        )
        raise RuntimeError("real-db-stale-failed")

    monkeypatch.setattr(broadcast, "_enqueue_analysis_job", write_analysis)
    monkeypatch.setattr(broadcast, "_mark_narrative_stale", fail_after_stale)
    registry = BackgroundWorkRegistry()
    dispatcher = broadcast.DataCenterBroadcastDispatcher(registry, max_workers=1)
    try:
        with pytest.raises(RuntimeError, match="real-db-stale-failed"):
            broadcast.broadcast_data_changed(
                db,
                object(),
                dispatcher=dispatcher,
                client_id="real-l1-atomic-client",
                scope="second-opposition",
                sync_portrait=False,
                sync_narrative=True,
                sync_thoughts=False,
                sync_self_verify=False,
            )
        rows = db.fetchall(
            "SELECT key FROM settings WHERE key LIKE 'second_opposition_%'"
        )
        assert rows == []
        assert not db.conn.in_transaction
    finally:
        registry.stop_and_join(join_timeout_seconds=1.0)
        db.conn.close()


def test_l1_process_control_exception_also_rolls_back_real_transaction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """shutdown/中断类 BaseException 也不能遗留一个待后续误提交的事务。"""

    db = Database(tmp_path / "l1-baseexception.db")

    def write_then_interrupt(target: Database, *_args: Any) -> None:
        target.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            ("second_opposition_interrupt", "written"),
        )
        raise KeyboardInterrupt("second-opposition-interrupt")

    monkeypatch.setattr(broadcast, "_enqueue_analysis_job", write_then_interrupt)
    registry = BackgroundWorkRegistry()
    dispatcher = broadcast.DataCenterBroadcastDispatcher(registry, max_workers=1)
    try:
        with pytest.raises(KeyboardInterrupt, match="second-opposition-interrupt"):
            broadcast.broadcast_data_changed(
                db,
                object(),
                dispatcher=dispatcher,
                client_id="real-l1-interrupt-client",
                scope="second-opposition",
                sync_portrait=False,
                sync_narrative=False,
                sync_thoughts=False,
                sync_self_verify=False,
            )
        rows = db.fetchall(
            "SELECT key FROM settings WHERE key = 'second_opposition_interrupt'"
        )
        assert rows == []
        assert not db.conn.in_transaction
    finally:
        registry.stop_and_join(join_timeout_seconds=1.0)
        if db.conn.in_transaction:
            db.conn.rollback()
        db.conn.close()


def test_empty_derived_batch_still_commits_l1_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没有派生支线不是错误：仍应经过 shutdown fence 完成同步主线。"""

    db = _TransactionalProbe()
    monkeypatch.setattr(
        broadcast,
        "_enqueue_analysis_job",
        lambda target, *_args: target.execute("analysis"),
    )
    registry = BackgroundWorkRegistry()
    dispatcher = broadcast.DataCenterBroadcastDispatcher(registry, max_workers=1)
    try:
        result = broadcast.broadcast_data_changed(
            db,
            object(),
            dispatcher=dispatcher,
            client_id="empty-derived-client",
            scope="second-opposition",
            sync_portrait=False,
            sync_narrative=False,
            sync_thoughts=False,
            sync_self_verify=False,
        )
        assert db.effects == ["analysis"]
        assert result["triggered"] == ["analysis_job_enqueued"]
        assert dispatcher.snapshot() == {}
    finally:
        registry.stop_and_join(join_timeout_seconds=1.0)


def test_aborted_batch_never_appears_completed_in_dispatcher_ledger() -> None:
    """start gate 拒绝时，wrapper 返回不能制造 completed 假成功。"""

    registry = BackgroundWorkRegistry()
    dispatcher = broadcast.DataCenterBroadcastDispatcher(registry, max_workers=1)
    ran = threading.Event()
    try:
        with pytest.raises(RuntimeError, match="before-start-failed"):
            dispatcher.submit_batch(
                [("portrait", "abort-client", ran.set, ())],
                before_start=lambda: (_ for _ in ()).throw(
                    RuntimeError("before-start-failed")
                ),
            )
        assert not ran.wait(timeout=0.05)
        assert dispatcher.snapshot() == {}
    finally:
        registry.stop_and_join(join_timeout_seconds=1.0)
