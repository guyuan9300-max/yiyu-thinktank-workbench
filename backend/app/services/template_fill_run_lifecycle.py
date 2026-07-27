"""Terminal-safe state transitions for template-fill background runs.

Every worker owns only the transition from an active state.  Timeout,
shutdown recovery, cancellation, and worker completion therefore race through
one compare-and-set instead of overwriting each other by last-write-wins.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any


ACTIVE_TEMPLATE_FILL_STATUSES = ("queued", "running")

_MUTABLE_COLUMNS = frozenset(
    {
        "status",
        "phase",
        "progress",
        "stage_label",
        "elapsed_ms",
        "field_count",
        "processed_count",
        "filled_count",
        "missing_count",
        "current_field_label",
        "evidence_titles_json",
        "fields_json",
        "output_path",
        "error_message",
        "updated_at",
    }
)


def _parse_version(value: object) -> datetime:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("template-fill updated_at must be a non-empty ISO timestamp")
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("template-fill updated_at must be an ISO timestamp") from exc


def _strictly_newer_version(candidate: object, current: str) -> str:
    """Return a timestamp later than ``current``, even after clock rollback."""

    current_dt = _parse_version(current)
    candidate_dt = _parse_version(candidate)
    if candidate_dt.timestamp() > current_dt.timestamp():
        return str(candidate)

    # Keep the same timezone representation as the stored version so timeout
    # readers interpret the logical tick consistently.  A wall-clock rollback
    # must never make a live run look artificially old.
    now_dt = datetime.now(tz=current_dt.tzinfo) if current_dt.tzinfo is not None else datetime.now()
    logical_tick = current_dt + timedelta(microseconds=1)
    return max(now_dt, logical_tick, key=lambda value: value.timestamp()).isoformat(
        timespec="microseconds"
    )


def cas_update_template_fill_run(
    db: Any,
    run_id: str,
    updates: Mapping[str, object],
    *,
    expected_statuses: Sequence[str] = ACTIVE_TEMPLATE_FILL_STATUSES,
) -> bool:
    """Apply one transition only while the run is still owned by this worker.

    ``updated_at`` is the row version.  The status predicate is the terminal
    fence: once a timeout/recovery/failure wins, a late worker cannot publish a
    completed status, fields, or output path.
    """

    run_key = str(run_id or "").strip()
    statuses = tuple(dict.fromkeys(str(item).strip() for item in expected_statuses if str(item).strip()))
    if not run_key or not statuses:
        return False
    unknown = set(updates) - _MUTABLE_COLUMNS
    if unknown:
        raise ValueError(f"unsupported template-fill run columns: {sorted(unknown)}")
    if not updates:
        return False

    def transition(conn: Any) -> bool:
        row = conn.execute(
            "SELECT status, updated_at FROM client_template_fill_runs WHERE id = ?",
            (run_key,),
        ).fetchone()
        if row is None or str(row["status"] or "") not in statuses:
            return False

        next_updates = dict(updates)
        current_version = str(row["updated_at"] or "")
        candidate_version = next_updates.get(
            "updated_at", datetime.now().isoformat(timespec="microseconds")
        )
        next_updates["updated_at"] = _strictly_newer_version(
            candidate_version, current_version
        )

        assignments = ", ".join(f"{column} = ?" for column in next_updates)
        status_placeholders = ", ".join("?" for _ in statuses)
        cursor = conn.execute(
            f"""
            UPDATE client_template_fill_runs
            SET {assignments}
            WHERE id = ?
              AND updated_at = ?
              AND status IN ({status_placeholders})
            """,
            (*next_updates.values(), run_key, current_version, *statuses),
        )
        return cursor.rowcount == 1

    return bool(db.run_in_transaction(transition, mode="IMMEDIATE"))


def fail_active_template_fill_runs(
    db: Any,
    *,
    updated_at: str,
    stage_label: str,
    error_message: str,
) -> list[str]:
    """Fail and scrub every orphaned active run exactly once after restart."""

    rows = db.fetchall(
        """
        SELECT id
        FROM client_template_fill_runs
        WHERE status IN ('queued', 'running')
        ORDER BY created_at ASC
        """
    )
    failed: list[str] = []
    for row in rows:
        run_id = str(row["id"])
        if cas_update_template_fill_run(
            db,
            run_id,
            {
                "status": "failed",
                "phase": "failed",
                "progress": 0.0,
                "stage_label": stage_label,
                "field_count": 0,
                "processed_count": 0,
                "filled_count": 0,
                "missing_count": 0,
                "current_field_label": None,
                "evidence_titles_json": "[]",
                "fields_json": "[]",
                "output_path": None,
                "error_message": error_message,
                "updated_at": updated_at,
            },
        ):
            failed.append(run_id)
    return failed
