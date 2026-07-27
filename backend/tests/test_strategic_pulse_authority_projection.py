from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone

from app.services.client_strategic_pulse import (
    _build_single_client_summary,
    _fetch_current_blockers,
    _fetch_upcoming_todos,
)


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(
        """
        CREATE TABLE event_lines (
            id TEXT PRIMARY KEY,
            name TEXT,
            primary_client_id TEXT,
            next_step TEXT,
            current_blocker TEXT,
            status TEXT,
            closed_at TEXT,
            sandbox_id TEXT,
            organization_id TEXT,
            updated_at TEXT
        );
        CREATE TABLE event_line_activities (
            event_line_id TEXT,
            happened_at TEXT
        );
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            client_id TEXT,
            title TEXT,
            due_date TEXT,
            deadline_at TEXT,
            event_line_id TEXT,
            status TEXT,
            kind TEXT,
            scope_mode TEXT,
            sandbox_id TEXT,
            organization_id TEXT,
            created_at TEXT
        );
        """
    )
    db.executemany(
        """
        INSERT INTO event_lines(
            id, name, primary_client_id, next_step, current_blocker, status,
            closed_at, sandbox_id, organization_id, updated_at
        ) VALUES (?, ?, 'client-a', ?, ?, 'active', NULL, 'sbx-a', 'org-a', ?)
        """,
        [
            ("eline-visible", "可见主线", "完成公开下一步", "等待正式批复", "2026-05-01T00:00:00+00:00"),
            ("eline-hidden", "无权主线", "不得泄露的下一步", "不得泄露的卡点", "2026-05-01T00:00:00+00:00"),
        ],
    )
    db.executemany(
        """
        INSERT INTO tasks(
            id, client_id, title, due_date, deadline_at, event_line_id,
            status, kind, scope_mode, sandbox_id, organization_id
        ) VALUES (?, 'client-a', ?, '2026-07-21', NULL, ?, 'todo', 'task', ?, 'sbx-a', 'org-a')
        """,
        [
            ("task-visible", "已接受任务", "eline-hidden", "COLLAB_SHARED"),
            ("task-pending", "尚未接受的协作任务", "eline-visible", "COLLAB_SHARED"),
            ("task-private", "个人任务", None, "PERSONAL_ONLY"),
        ],
    )
    return db


def _summary_db() -> sqlite3.Connection:
    db = _db()
    db.executescript(
        """
        CREATE TABLE sandboxes (id TEXT PRIMARY KEY, organization_id TEXT, status TEXT);
        CREATE TABLE clients (id TEXT PRIMARY KEY, sandbox_id TEXT);
        CREATE TABLE documents (
            id TEXT PRIMARY KEY, client_id TEXT, created_at TEXT,
            lifecycle_status TEXT, is_searchable INTEGER
        );
        CREATE TABLE v2_documents (
            id TEXT PRIMARY KEY, document_id TEXT, client_id TEXT,
            lifecycle_status TEXT, is_searchable INTEGER
        );
        CREATE TABLE source_registry (
            source_id TEXT PRIMARY KEY, raw_reference TEXT, client_id TEXT,
            status TEXT, sandbox_id TEXT, org_id TEXT
        );
        CREATE TABLE evidence_cards (
            id TEXT PRIMARY KEY, client_id TEXT, source_type TEXT, source_id TEXT,
            document_id TEXT, normalized_claim TEXT, quote TEXT, polarity TEXT,
            time_anchor TEXT, updated_at TEXT
        );
        INSERT INTO sandboxes VALUES ('sbx-a', 'org-a', 'active');
        INSERT INTO clients VALUES ('client-a', 'sbx-a');
        INSERT INTO documents VALUES ('doc-one', 'client-a', '2026-07-20T00:00:00+00:00', 'active', 1);
        INSERT INTO v2_documents VALUES ('v2-one', 'doc-one', 'client-a', 'active', 1);
        INSERT INTO source_registry VALUES ('src-one', 'v2-one', 'client-a', 'active', 'sbx-a', 'org-a');
        INSERT INTO source_registry VALUES ('src-two', 'v2-one', 'client-a', 'active', 'sbx-a', 'org-a');
        """
    )
    return db


def test_strategic_todos_reuse_task_surface_and_event_line_authority() -> None:
    db = _db()

    todos = _fetch_upcoming_todos(
        db,
        "client-a",
        date(2026, 7, 20),
        "sbx-a",
        "org-a",
        allowed_task_ids=frozenset({"task-visible"}),
        allowed_event_line_ids=frozenset({"eline-visible"}),
    )

    task_todo = next(item for item in todos if item.source_task_id == "task-visible")
    assert task_todo.title == "已接受任务"
    assert task_todo.event_line_id is None
    assert task_todo.event_line_name == ""
    assert all(item.source_task_id != "task-pending" for item in todos)
    assert all(item.source_task_id != "task-private" for item in todos)
    assert any(item.source_task_id == "eventline:eline-visible" for item in todos)
    assert all(item.source_task_id != "eventline:eline-hidden" for item in todos)


def test_strategic_blockers_fail_closed_for_unreadable_event_lines() -> None:
    db = _db()

    blockers = _fetch_current_blockers(
        db,
        "client-a",
        datetime(2026, 7, 20, tzinfo=timezone.utc),
        "sbx-a",
        "org-a",
        allowed_event_line_ids=frozenset({"eline-visible"}),
    )

    assert [item.event_line_id for item in blockers] == ["eline-visible"]
    assert blockers[0].reason == "等待正式批复"


def test_client_pulse_counts_authoritative_documents_not_source_receipts() -> None:
    summary = _build_single_client_summary(
        _summary_db(),
        client_id="client-a",
        client_name="测试客户",
        client_stage="推进中",
        week_start=datetime(2026, 7, 13, tzinfo=timezone.utc),
        now=datetime(2026, 7, 20, tzinfo=timezone.utc),
        today=date(2026, 7, 20),
        allowed_task_ids=frozenset(),
        allowed_event_line_ids=frozenset(),
    )

    assert summary["weeklyNewDocumentCount"] == 1
