from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import Database
from app.services.report_run_recovery import (
    INTERRUPTED_REPORT_ERROR,
    recover_interrupted_report_runs,
)


def _seed_run(
    db: Database,
    run_id: str,
    *,
    run_status: str = "drafting",
    section_statuses: tuple[str, ...] = ("done", "drafting", "pending"),
) -> None:
    db.execute(
        """
        INSERT INTO report_runs
            (id, client_id, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (run_id, f"client-{run_id}", run_status, "2026-07-24T00:00:00Z", "2026-07-24T00:00:00Z"),
    )
    for idx, status in enumerate(section_statuses):
        db.execute(
            """
            INSERT INTO report_section_runs
                (id, report_run_id, section_idx, plan_json, content_json, status)
            VALUES (?, ?, ?, '{}', ?, ?)
            """,
            (
                f"{run_id}-section-{idx}",
                run_id,
                idx,
                '{"markdown":"already done"}' if status == "done" else None,
                status,
            ),
        )


def _section_rows(db: Database, run_id: str) -> list[dict[str, object]]:
    return [
        dict(row)
        for row in db.fetchall(
            """
            SELECT section_idx, status, content_json, error_message, finished_at
            FROM report_section_runs
            WHERE report_run_id = ?
            ORDER BY section_idx
            """,
            (run_id,),
        )
    ]


def test_recovery_fails_only_interrupted_sections_and_preserves_completed_work(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "app.db")
    try:
        _seed_run(db, "report-mixed")

        assert recover_interrupted_report_runs(db) == 1

        run = db.fetchone(
            "SELECT status, error_message FROM report_runs WHERE id = ?",
            ("report-mixed",),
        )
        assert run is not None
        assert run["status"] == "failed"
        assert run["error_message"] == INTERRUPTED_REPORT_ERROR
        sections = _section_rows(db, "report-mixed")
        assert [row["status"] for row in sections] == ["done", "failed", "pending"]
        assert sections[0]["content_json"] == '{"markdown":"already done"}'
        assert sections[1]["error_message"] == INTERRUPTED_REPORT_ERROR
        assert sections[1]["finished_at"]
        assert sections[2]["error_message"] is None

        assert recover_interrupted_report_runs(db) == 0
        assert _section_rows(db, "report-mixed") == sections
    finally:
        db.conn.close()


def test_drafting_parent_with_no_drafting_section_is_waiting_for_render(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "app.db")
    try:
        _seed_run(
            db,
            "report-ready-to-render",
            section_statuses=("done", "done"),
        )

        assert recover_interrupted_report_runs(db) == 0
        run = db.fetchone(
            "SELECT status, error_message FROM report_runs WHERE id = ?",
            ("report-ready-to-render",),
        )
        assert run is not None
        assert run["status"] == "drafting"
        assert run["error_message"] is None
    finally:
        db.conn.close()


def test_recovery_rolls_back_section_changes_when_parent_update_fails(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "app.db")
    try:
        _seed_run(db, "report-rollback", section_statuses=("drafting",))
        db.execute(
            """
            CREATE TRIGGER abort_report_recovery
            BEFORE UPDATE OF status ON report_runs
            WHEN NEW.id = 'report-rollback' AND NEW.status = 'failed'
            BEGIN
              SELECT RAISE(ABORT, 'injected report recovery failure');
            END
            """
        )

        with pytest.raises(sqlite3.IntegrityError, match="injected report recovery failure"):
            recover_interrupted_report_runs(db)

        run = db.fetchone(
            "SELECT status, error_message FROM report_runs WHERE id = ?",
            ("report-rollback",),
        )
        assert run is not None
        assert run["status"] == "drafting"
        assert run["error_message"] is None
        section = _section_rows(db, "report-rollback")[0]
        assert section["status"] == "drafting"
        assert section["error_message"] is None
        assert section["finished_at"] is None
    finally:
        db.conn.close()
