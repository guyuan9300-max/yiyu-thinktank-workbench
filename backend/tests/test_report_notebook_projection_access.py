from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.services.derived_projection_access import (
    ORGANIZATION_NOTEBOOK_SNAPSHOT,
    authorize_derived_projection,
)
from app.services.memory_foundation import refresh_organization_notebook_snapshot
from app.services.report_context_builder import build_report_prompt_context


NOW = "2026-07-20T10:00:00"
SANDBOX_ID = "sandbox-report-projection"
ORGANIZATION_ID = "org-report-projection"
CLIENT_ID = "client-report-projection"


def _seed_workspace(db: Database) -> None:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, organization_name,
            created_at, updated_at
        ) VALUES(?, 'organization', '报告投影沙箱', 'active', ?, '报告投影组织', ?, ?)
        """,
        (SANDBOX_ID, ORGANIZATION_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '报告投影客户', '报告客户', '公益', '机构',
                 '这是经过授权的组织背景', '执行中', ?, ?)
        """,
        (CLIENT_ID, SANDBOX_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO project_modules(
            id, client_id, name, owner_name, created_at, updated_at
        ) VALUES('module-report-1', ?, '伙伴拓展', '负责人甲', ?, ?)
        """,
        (CLIENT_ID, NOW, NOW),
    )


def _build(db: Database):
    return build_report_prompt_context(
        db,
        client_id=CLIENT_ID,
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
    )


def test_report_read_is_read_only_and_new_input_invalidates_old_snapshot(tmp_path: Path) -> None:
    db = Database(tmp_path / "report-projection.db")
    _seed_workspace(db)
    snapshot = refresh_organization_notebook_snapshot(db, CLIENT_ID)
    assert snapshot is not None
    assert authorize_derived_projection(
        db,
        projection_type=ORGANIZATION_NOTEBOOK_SNAPSHOT,
        projection_id=snapshot.id,
        client_id=CLIENT_ID,
    ).allowed

    statements: list[str] = []
    db.conn.set_trace_callback(statements.append)
    context = _build(db)
    db.conn.set_trace_callback(None)
    assert context.org_intro == "这是经过授权的组织背景"
    assert context.org_business_modules == ("伙伴拓展",)
    forbidden = ("BEGIN IMMEDIATE", "INSERT ", "UPDATE ", "DELETE ", "REPLACE ")
    assert not any(
        statement.lstrip().upper().startswith(forbidden)
        for statement in statements
    )

    db.execute(
        """
        UPDATE project_modules
        SET name = '伙伴拓展（已变更）', updated_at = '2026-07-20T10:30:00'
        WHERE id = 'module-report-1'
        """
    )
    version_mismatch = _build(db)
    assert version_mismatch.org_intro == ""
    assert version_mismatch.org_business_modules == ()

    rebuilt = refresh_organization_notebook_snapshot(db, CLIENT_ID)
    assert rebuilt is not None
    assert _build(db).org_business_modules == ("伙伴拓展（已变更）",)

    # A newly inserted row was not part of the old row-level set.  The
    # collection fingerprint must still detect the membership change.
    db.execute(
        """
        INSERT INTO project_modules(
            id, client_id, name, owner_name, created_at, updated_at
        ) VALUES('module-report-2', ?, '新加入的业务模块', '负责人乙', ?, ?)
        """,
        (CLIENT_ID, "2026-07-20T11:00:00", "2026-07-20T11:00:00"),
    )
    stale = _build(db)
    assert stale.org_intro == ""
    assert stale.org_business_modules == ()


def test_report_omits_legacy_snapshot_without_dependency_receipt(tmp_path: Path) -> None:
    db = Database(tmp_path / "legacy-report-projection.db")
    _seed_workspace(db)
    snapshot = refresh_organization_notebook_snapshot(db, CLIENT_ID)
    assert snapshot is not None
    db.execute(
        """
        DELETE FROM derived_projection_source_dependencies
        WHERE projection_type = ? AND projection_id = ?
        """,
        (ORGANIZATION_NOTEBOOK_SNAPSHOT, snapshot.id),
    )

    context = _build(db)
    assert context.org_intro == ""
    assert context.org_business_modules == ()


def test_report_read_does_not_wait_for_unrelated_immediate_writer(tmp_path: Path) -> None:
    db_path = tmp_path / "report-writer-contention.db"
    db = Database(db_path)
    _seed_workspace(db)
    snapshot = refresh_organization_notebook_snapshot(db, CLIENT_ID)
    assert snapshot is not None

    writer = sqlite3.connect(db_path, isolation_level=None)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO settings(key, value) VALUES('hold-report-writer', '1')"
        )

        started = time.perf_counter()
        context = _build(db)
        elapsed_ms = (time.perf_counter() - started) * 1000

        assert context.org_intro == "这是经过授权的组织背景"
        assert elapsed_ms < 500, f"只读报告被写锁阻塞 {elapsed_ms:.1f}ms"
    finally:
        writer.rollback()
        writer.close()
