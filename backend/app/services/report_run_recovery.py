"""Crash recovery for report section drafting.

FastAPI ``BackgroundTasks`` live only in the backend process.  If that process
exits while a section is ``drafting``, no worker survives to write a terminal
state.  On the next process start we therefore fail only those interrupted
sections and their parent runs.  Completed sections and not-yet-started
``pending`` sections remain intact so the user can retry without losing useful
work.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.db import Database


INTERRUPTED_REPORT_ERROR = "报告章节生成因后台进程中断而停止，请重试未完成章节。"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def recover_interrupted_report_runs(db: Database) -> int:
    """Atomically fail report runs stranded in a process-local drafting state.

    Returns the number of parent report runs recovered.  Repeated calls are
    idempotent because only ``drafting`` rows are eligible.
    """

    timestamp = _now_iso()

    def _recover(conn: Any) -> int:
        run_rows = conn.execute(
            """
            SELECT DISTINCT r.id
            FROM report_runs AS r
            JOIN report_section_runs AS s ON s.report_run_id = r.id
            WHERE r.status = 'drafting'
              AND s.status = 'drafting'
            ORDER BY r.id
            """
        ).fetchall()
        run_ids = [str(row["id"]) for row in run_rows]
        if not run_ids:
            return 0

        placeholders = ",".join("?" for _ in run_ids)
        conn.execute(
            f"""
            UPDATE report_section_runs
               SET status = 'failed',
                   error_message = ?,
                   finished_at = ?
             WHERE status = 'drafting'
               AND report_run_id IN ({placeholders})
            """,
            (INTERRUPTED_REPORT_ERROR, timestamp, *run_ids),
        )
        conn.execute(
            f"""
            UPDATE report_runs
               SET status = 'failed',
                   error_message = ?,
                   updated_at = ?
             WHERE status = 'drafting'
               AND id IN ({placeholders})
            """,
            (INTERRUPTED_REPORT_ERROR, timestamp, *run_ids),
        )
        return len(run_ids)

    return int(db.run_in_transaction(_recover, mode="IMMEDIATE"))
