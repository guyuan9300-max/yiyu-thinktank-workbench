from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db import Database
from app.services.analysis_context import build_task_page_context_pack
from app.services.context_source_scope import ContextSourceScopeError
from app.services.data_center_access import DataCenterAccessContext
from app.services.plan_executor import _prepare_documents_generate_context
from app.services.typed_document_scope import resolve_typed_document_allowlist
from app.services.weekly_review_material_pack import build_weekly_review_material_pack


SANDBOX_ID = "sandbox-revocation-opposition"
CLIENT_ID = "client-revocation-opposition"
EVENT_LINE_ID = "event-revocation-opposition"
TASK_ID = "task-revocation-opposition"
DOCUMENT_ID = "document-revocation-opposition"


def _seed_typed_workspace(tmp_path: Path, *, include_revoked_source: bool = True) -> Database:
    db = Database(tmp_path / "typed-scope-opposition.db")
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES(?, ?, '撤销反对审查客户', '撤销反对审查客户', '公益', '陪伴',
                 '只用于临时红测', '推进中', '2026-05-01T00:00:00', '2026-05-01T00:00:00')
        """,
        (CLIENT_ID, SANDBOX_ID),
    )
    db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, kind, status, business_category, stage,
            summary, intent, current_blocker, recent_decision, next_step, evidence_count,
            owner_id, owner_name, primary_client_id, primary_client_name,
            primary_department_id, primary_department_name, participant_ids_json,
            created_at, updated_at, sync_status, cloud_id, cloud_payload_json,
            last_synced_at, last_cloud_version, pending_sync_action, last_sync_error,
            visibility_scope
        ) VALUES(?, ?, '', '撤销反对审查项目', 'project_line', 'active', NULL, '交付中',
                 '项目摘要', '项目意图', '', '', '', 0, 'user-opposition', '反对审查员',
                 ?, '撤销反对审查客户', '', '', '[]',
                 '2026-05-01T00:00:00', '2026-05-01T00:00:00', 'local', NULL, '',
                 '', '', '', '', 'project_public')
        """,
        (EVENT_LINE_ID, SANDBOX_ID, CLIENT_ID),
    )
    db.execute(
        "INSERT OR IGNORE INTO task_lists(id, name, color, sort_order, is_default) "
        "VALUES('list-revocation-opposition', '默认', '#5B7BFE', 0, 1)"
    )
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority, list_id,
            creator_id, owner_id, owner_name, progress_status, ddl, due_date,
            duration_minutes, scope_mode, event_line_id, business_category,
            current_blocker, next_action, recent_decision, evidence_count,
            source_type, source_id, tags_json, tag_ids_json, created_at, updated_at,
            last_synced_at, last_cloud_version, pending_sync_action, last_sync_error, client_id
        ) VALUES(?, ?, '', '撤销反对审查任务', '检查撤销来源不能进入模型', 'done',
                 'normal', 'list-revocation-opposition', 'user-opposition', 'user-opposition',
                 '反对审查员', 'done', '', '2026-04-28', 60, 'COLLAB_SHARED', ?, NULL,
                 '', '', '', 0, 'manual', NULL, '[]', '[]',
                 '2026-04-01T00:00:00', '2026-05-01T00:00:00', '', '', '', '', ?)
        """,
        (TASK_ID, SANDBOX_ID, EVENT_LINE_ID, CLIENT_ID),
    )
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            source_entity_type, source_entity_id, organization_id, owner_user_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, '同文档二代来源一条已撤销', '/tmp/revocation-opposition.txt',
                 'txt', 'file', ?, '[]', '2026-05-01T00:00:00', 'event_line', ?, '',
                 'user-opposition', 'project_public', 'work', 'active', 1)
        """,
        (DOCUMENT_ID, CLIENT_ID, "这是会被送进模型的撤销反例正文。" * 12, EVENT_LINE_ID),
    )
    source_states = [("source-revocation-active", "active")]
    if include_revoked_source:
        source_states.append(("source-revocation-revoked", "revoked"))
    for source_id, status in source_states:
        db.execute(
            """
            INSERT INTO source_registry(
                source_id, source_type, source_channel, client_id, project_id, org_id,
                sandbox_id, capture_time, visibility_scope, content_hash, raw_reference,
                status, created_at, updated_at
            ) VALUES(?, 'file', 'frontend_import', ?, ?, '', ?,
                     '2026-05-01T00:00:00', 'project_public', ?, ?, ?,
                     '2026-05-01T00:00:00', '2026-05-01T00:00:00')
            """,
            (source_id, CLIENT_ID, EVENT_LINE_ID, SANDBOX_ID, source_id, DOCUMENT_ID, status),
        )
    return db


@pytest.mark.parametrize(
    ("document_update", "source_update"),
    [
        ("organization_id = 'org-foreign'", "org_id = 'org-foreign'"),
        ("visibility_scope = 'private', owner_user_id = 'user-foreign'", "org_id = ''"),
        ("organization_id = ''", "sandbox_id = 'sandbox-foreign'"),
    ],
    ids=["foreign-organization", "private-other-owner", "foreign-sandbox"],
)
def test_typed_allowlist_fails_closed_for_scope_and_visibility_boundaries(
    tmp_path: Path,
    document_update: str,
    source_update: str,
) -> None:
    db = _seed_typed_workspace(tmp_path, include_revoked_source=False)
    db.execute(f"UPDATE documents SET {document_update} WHERE id = ?", (DOCUMENT_ID,))
    db.execute(
        f"UPDATE source_registry SET {source_update} WHERE raw_reference = ?",
        (DOCUMENT_ID,),
    )

    allowed = resolve_typed_document_allowlist(
        db,
        client_id=CLIENT_ID,
        event_line_ids={EVENT_LINE_ID},
        task_ids={TASK_ID},
        as_of=date(2026, 5, 3),
    )

    assert DOCUMENT_ID not in allowed


def test_typed_allowlist_honors_as_of_for_legacy_and_v2_timestamps(tmp_path: Path) -> None:
    db = _seed_typed_workspace(tmp_path, include_revoked_source=False)
    db.execute(
        "UPDATE documents SET created_at = '2026-05-10T00:00:00' WHERE id = ?",
        (DOCUMENT_ID,),
    )

    assert DOCUMENT_ID not in resolve_typed_document_allowlist(
        db,
        client_id=CLIENT_ID,
        event_line_ids={EVENT_LINE_ID},
        task_ids={TASK_ID},
        as_of=date(2026, 5, 3),
    )


def test_typed_allowlist_rejects_invalidated_judgment_projection(tmp_path: Path) -> None:
    db = _seed_typed_workspace(tmp_path, include_revoked_source=False)
    db.execute(
        """
        INSERT INTO judgment_versions(
            id, client_id, target_type, target_id, topic, version, status, summary,
            evidence_ids_json, risk_level, confidence, created_at, updated_at,
            authority_level, invalidated_by, stale_reason
        ) VALUES('judgment-invalidated', ?, 'client', ?, '失效判断', 1,
                 'awaiting_review', '这条判断已失效', '[]', 'medium', 'high',
                 '2026-05-01T00:00:00', '2026-05-02T00:00:00', 'candidate',
                 'judgment-replacement', 'superseded_by_newer_judgment')
        """,
        (CLIENT_ID, CLIENT_ID),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, doc_index_text, imported_at, updated_at,
            canonical_kind, origin_type, origin_id, source_entity_type, source_entity_id,
            lifecycle_status, is_searchable, content_domain, organization_id,
            owner_user_id, visibility_scope
        ) VALUES('v2-invalidated-judgment', ?, ?, '/tmp/revocation-opposition.txt',
                 '/tmp/revocation-opposition.txt', '失效判断.txt', 'txt', 'parsed',
                 '这条判断投影仍物理存在', '', '2026-05-01T00:00:00',
                 '2026-05-02T00:00:00', 'judgment_doc', 'judgment_version',
                 'judgment-invalidated', 'event_line', ?, 'active', 1, 'work', '',
                 'user-opposition', 'project_public')
        """,
        (CLIENT_ID, DOCUMENT_ID, EVENT_LINE_ID),
    )

    allowed = resolve_typed_document_allowlist(
        db,
        client_id=CLIENT_ID,
        event_line_ids={EVENT_LINE_ID},
        task_ids={TASK_ID},
        as_of=date(2026, 5, 3),
    )

    assert DOCUMENT_ID not in allowed


def test_typed_allowlist_closes_document_when_any_second_generation_source_is_revoked(
    tmp_path: Path,
) -> None:
    db = _seed_typed_workspace(tmp_path)

    allowed = resolve_typed_document_allowlist(
        db,
        client_id=CLIENT_ID,
        event_line_ids={EVENT_LINE_ID},
        task_ids={TASK_ID},
        as_of=date(2026, 5, 3),
    )

    assert DOCUMENT_ID not in allowed


def test_task_ai_real_entry_does_not_offer_revoked_sibling_document_to_retrieval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _seed_typed_workspace(tmp_path)
    captured: list[str] = []

    monkeypatch.setattr(
        "app.services.analysis_context.fetch_document_cards",
        lambda *_args, **_kwargs: [{"documentId": DOCUMENT_ID, "title": "撤销来源诱饵"}],
    )

    def fake_retrieve(*_args, **kwargs):
        captured.extend(kwargs.get("allowed_document_ids") or [])
        return SimpleNamespace(citations=[], coverage={})

    monkeypatch.setattr("app.services.analysis_context.retrieve_knowledge_bundle", fake_retrieve)

    pack = build_task_page_context_pack(
        db,
        data_dir=tmp_path,
        task_id=TASK_ID,
        prompt="请根据原始资料给出下一步",
        include_raw_evidence=True,
    )
    payload = pack.model_dump(mode="json")

    assert DOCUMENT_ID not in captured
    assert DOCUMENT_ID not in payload["contextPack"]["documentScopeReceipt"]["allowedDocumentIds"]


def test_weekly_review_real_entry_does_not_offer_revoked_sibling_document_to_retrieval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _seed_typed_workspace(tmp_path)
    captured: list[str] = []

    def fake_retrieve(*_args, **kwargs):
        captured.extend(kwargs.get("allowed_document_ids") or [])
        return SimpleNamespace(citations=[])

    monkeypatch.setattr(
        "app.services.weekly_review_material_pack.retrieve_knowledge_bundle",
        fake_retrieve,
    )
    pack = build_weekly_review_material_pack(
        db=db,
        data_dir=tmp_path,
        access_context=DataCenterAccessContext(
            sandbox_id=SANDBOX_ID,
            organization_id="local-device",
            viewer_user_id="user-opposition",
            role="employee",
        ),
        week_label="2026-W18",
        task_ids=[TASK_ID],
    )

    assert DOCUMENT_ID not in captured
    receipts = pack["materialBoundary"]["documentScopeReceipts"]
    assert all(DOCUMENT_ID not in item["allowedDocumentIds"] for item in receipts)


class _GenerateDb:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    def execute(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params)

    def fetchone(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params).fetchall()


def _seed_documents_generate_db() -> _GenerateDb:
    db = _GenerateDb()
    db.conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE sandboxes (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
            organization_id TEXT NOT NULL, identity_state TEXT NOT NULL
        );
        CREATE TABLE clients (id TEXT PRIMARY KEY, sandbox_id TEXT NOT NULL, name TEXT NOT NULL);
        CREATE TABLE event_lines (
            id TEXT PRIMARY KEY, sandbox_id TEXT NOT NULL, organization_id TEXT NOT NULL,
            primary_client_id TEXT NOT NULL, status TEXT NOT NULL
        );
        CREATE TABLE project_modules (id TEXT PRIMARY KEY, client_id TEXT NOT NULL);
        CREATE TABLE documents (
            id TEXT PRIMARY KEY, client_id TEXT NOT NULL, title TEXT NOT NULL,
            kind TEXT NOT NULL, canonical_kind TEXT NOT NULL, excerpt TEXT NOT NULL,
            created_at TEXT NOT NULL, document_family_id TEXT NOT NULL DEFAULT '',
            origin_id TEXT NOT NULL DEFAULT '', source_entity_id TEXT NOT NULL DEFAULT '',
            lifecycle_status TEXT NOT NULL DEFAULT 'active',
            is_searchable INTEGER NOT NULL DEFAULT 1,
            content_domain TEXT NOT NULL DEFAULT 'work'
        );
        CREATE TABLE source_registry (
            source_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, project_id TEXT,
            org_id TEXT, sandbox_id TEXT NOT NULL, raw_reference TEXT, status TEXT NOT NULL
        );
        INSERT INTO settings(key, value) VALUES('active_sandbox_id', 'sandbox-a');
        INSERT INTO sandboxes(id, kind, status, organization_id, identity_state)
            VALUES('sandbox-a', 'organization', 'active', 'org-a', 'verified');
        INSERT INTO clients(id, sandbox_id, name) VALUES('client-a', 'sandbox-a', '客户甲');
        INSERT INTO event_lines(id, sandbox_id, organization_id, primary_client_id, status)
            VALUES('event-a', 'sandbox-a', 'org-a', 'client-a', 'active');
        INSERT INTO documents(id, client_id, title, kind, canonical_kind, excerpt, created_at)
            VALUES('doc-a', 'client-a', '来源已撤销的文档', 'raw_file', 'raw_file',
                   '这段正文长度足够进入大模型上下文。这段正文长度足够进入大模型上下文。这段正文长度足够进入大模型上下文。这段正文长度足够进入大模型上下文。这段正文长度足够进入大模型上下文。这段正文长度足够进入大模型上下文。这段正文长度足够进入大模型上下文。这段正文长度足够进入大模型上下文。',
                   '2026-05-01');
        INSERT INTO source_registry(
            source_id, client_id, project_id, org_id, sandbox_id, raw_reference, status
        ) VALUES
            ('source-active', 'client-a', 'event-a', 'org-a', 'sandbox-a', 'doc-a', 'active'),
            ('source-revoked', 'client-a', 'event-a', 'org-a', 'sandbox-a', 'doc-a', 'revoked');
        """
    )
    return db


def test_documents_generate_strict_entry_rejects_revoked_sibling_source() -> None:
    with pytest.raises(ContextSourceScopeError):
        _prepare_documents_generate_context(
            _seed_documents_generate_db(),
            client_id="client-a",
            action="严格只用所选材料写报告",
            payload={
                "source_scope": {
                    "selection_mode": "strict",
                    "selected_document_ids": ["doc-a"],
                    "project": {"type": "event_line", "id": "event-a"},
                },
                "project_id": "event-a",
            },
            plan={"event_line_id": "event-a", "plan_title": "撤销反对审查"},
            task_type="workbench_qa",
        )
