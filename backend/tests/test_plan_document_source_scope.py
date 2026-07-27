from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest


BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.context_source_scope import (
    ContextSourceScopeError,
    load_model_documents_for_scope,
    resolve_context_source_scope,
)
from app.services.plan_executor import _prepare_documents_generate_context, _step_to_subtask


class _Db:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    def execute(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params)

    def fetchone(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params).fetchall()


def _seed_db() -> _Db:
    db = _Db()
    db.conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE sandboxes (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            identity_state TEXT NOT NULL
        );
        CREATE TABLE clients (
            id TEXT PRIMARY KEY,
            sandbox_id TEXT NOT NULL,
            name TEXT NOT NULL
        );
        CREATE TABLE event_lines (
            id TEXT PRIMARY KEY,
            sandbox_id TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            primary_client_id TEXT NOT NULL,
            status TEXT NOT NULL
        );
        CREATE TABLE project_modules (
            id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL
        );
        CREATE TABLE documents (
            id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            title TEXT NOT NULL,
            kind TEXT NOT NULL,
            canonical_kind TEXT NOT NULL,
            excerpt TEXT NOT NULL,
            created_at TEXT NOT NULL,
            document_family_id TEXT NOT NULL DEFAULT '',
            origin_id TEXT NOT NULL DEFAULT '',
            source_entity_id TEXT NOT NULL DEFAULT '',
            lifecycle_status TEXT NOT NULL DEFAULT 'active',
            is_searchable INTEGER NOT NULL DEFAULT 1,
            content_domain TEXT NOT NULL DEFAULT 'work'
        );
        CREATE TABLE source_registry (
            source_id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            project_id TEXT,
            org_id TEXT,
            sandbox_id TEXT NOT NULL,
            raw_reference TEXT,
            status TEXT NOT NULL
        );
        """
    )
    db.execute("INSERT INTO settings(key, value) VALUES ('active_sandbox_id', 'sandbox-a')")
    db.conn.executemany(
        "INSERT INTO sandboxes(id, kind, status, organization_id, identity_state) VALUES (?, 'organization', 'active', ?, 'verified')",
        [("sandbox-a", "org-a"), ("sandbox-b", "org-b")],
    )
    db.conn.executemany(
        "INSERT INTO clients(id, sandbox_id, name) VALUES (?, ?, ?)",
        [("client-a", "sandbox-a", "合成客户甲"), ("client-b", "sandbox-b", "合成客户乙")],
    )
    db.conn.executemany(
        """INSERT INTO event_lines(
               id, sandbox_id, organization_id, primary_client_id, status
           ) VALUES (?, ?, ?, ?, 'active')""",
        [
            ("event-a", "sandbox-a", "org-a", "client-a"),
            ("event-b", "sandbox-a", "org-a", "client-a"),
            ("event-foreign", "sandbox-b", "org-b", "client-b"),
        ],
    )
    db.conn.executemany(
        """INSERT INTO documents(
               id, client_id, title, kind, canonical_kind, excerpt, created_at
           ) VALUES (?, ?, ?, 'raw_file', 'raw_file', ?, '2026-01-01')""",
        [
            ("doc-a", "client-a", "合成项目甲资料", "甲" * 120),
            ("doc-b", "client-a", "合成项目乙资料", "乙" * 120),
            ("doc-unmapped", "client-a", "合成未映射资料", "空" * 120),
            ("doc-foreign", "client-b", "合成外部资料", "外" * 120),
        ],
    )
    db.conn.executemany(
        """INSERT INTO source_registry(
               source_id, client_id, project_id, org_id, sandbox_id, raw_reference, status
           ) VALUES (?, ?, ?, ?, ?, ?, 'active')""",
        [
            ("src-a", "client-a", "event-a", "org-a", "sandbox-a", "doc-a"),
            ("src-b", "client-a", "event-b", "org-a", "sandbox-a", "doc-b"),
            ("src-foreign", "client-b", "event-foreign", "org-b", "sandbox-b", "doc-foreign"),
        ],
    )
    return db


def _strict_scope(document_ids: list[str], project_id: str = "event-a") -> dict:
    return {
        "selection_mode": "strict",
        "selected_document_ids": document_ids,
        "project": {"type": "event_line", "id": project_id},
    }


def test_plan_step_keeps_frontend_scope_for_the_real_document_consumer() -> None:
    source_scope = _strict_scope(["doc-a"])
    subtask = _step_to_subtask(
        {
            "module": "documents.generate",
            "action": "写一份合成报告",
            "expected_result": "合成报告",
            "source_scope": source_scope,
        },
        0,
        {"client_id": "client-a", "event_line_id": "event-a"},
    )

    assert subtask["payload"]["source_scope"] == source_scope
    assert subtask["payload"]["project_id"] == "event-a"


def test_strict_selected_document_resolves_to_same_project_org_and_sandbox() -> None:
    resolved = resolve_context_source_scope(
        _seed_db(),
        client_id="client-a",
        raw_scope=_strict_scope(["doc-a"]),
    )
    documents, receipt = load_model_documents_for_scope(_seed_db(), resolved)

    assert resolved.source_ids == ["src-a"]
    assert [item["id"] for item in documents] == ["doc-a"]
    assert receipt["model_visible_document_ids"] == ["doc-a"]
    assert receipt["model_visible_source_ids"] == ["src-a"]
    assert "excerpt" not in receipt


def test_documents_generate_context_uses_only_resolved_inputs_and_returns_receipt() -> None:
    pack, user_docs, intel_docs, receipt = _prepare_documents_generate_context(
        _seed_db(),
        client_id="client-a",
        action="写一份合成报告",
        payload={"source_scope": _strict_scope(["doc-a"]), "project_id": "event-a"},
        plan={"event_line_id": "event-a", "plan_title": "合成计划"},
        task_type="workbench_qa",
    )

    assert pack.project_id == "event-a"
    assert [item["id"] for item in user_docs] == ["doc-a"]
    assert intel_docs == []
    assert receipt["model_visible_document_ids"] == ["doc-a"]
    assert receipt["model_visible_source_ids"] == ["src-a"]
    assert "excerpt" not in receipt


def test_documents_generate_context_parses_public_typed_project_and_selected_documents() -> None:
    pack, user_docs, intel_docs, receipt = _prepare_documents_generate_context(
        _seed_db(),
        client_id="client-a",
        action="写一份合成报告",
        payload={
            "project": {"type": "event_line", "id": "event-a"},
            "selected_document_ids": ["doc-a"],
        },
        plan={},
        task_type="workbench_qa",
    )

    assert pack.project_id == "event-a"
    assert [item["id"] for item in user_docs] == ["doc-a"]
    assert intel_docs == []
    assert receipt["project"] == {"type": "event_line", "id": "event-a"}
    assert receipt["selection_mode"] == "strict"
    assert receipt["model_visible_document_ids"] == ["doc-a"]


def test_documents_generate_context_keeps_automatic_mode_when_selection_is_absent() -> None:
    pack, user_docs, intel_docs, receipt = _prepare_documents_generate_context(
        _seed_db(),
        client_id="client-a",
        action="自动读取项目资料生成报告",
        payload={"projectId": "event-a"},
        plan={},
        task_type="workbench_qa",
    )

    assert pack.project_id == "event-a"
    assert [item["id"] for item in user_docs] == ["doc-a"]
    assert intel_docs == []
    assert receipt["project"] == {"type": "event_line", "id": "event-a"}
    assert receipt["selection_mode"] == "automatic"
    assert receipt["selected_document_ids"] == []


def test_plan_project_and_scope_project_must_be_identical() -> None:
    with pytest.raises(ContextSourceScopeError) as exc_info:
        _prepare_documents_generate_context(
            _seed_db(),
            client_id="client-a",
            action="写一份合成报告",
            payload={"source_scope": _strict_scope(["doc-b"], project_id="event-b")},
            plan={"event_line_id": "event-a", "plan_title": "合成计划"},
            task_type="workbench_qa",
        )

    assert exc_info.value.receipt["rejected"][0]["reason"] == "plan_project_mismatch"


def test_strict_scope_never_falls_back_when_document_has_no_source_mapping() -> None:
    with pytest.raises(ContextSourceScopeError) as exc_info:
        resolve_context_source_scope(
            _seed_db(),
            client_id="client-a",
            raw_scope=_strict_scope(["doc-unmapped"]),
        )

    assert exc_info.value.receipt["scope_resolved"] is False
    assert exc_info.value.receipt["rejected"][0]["reason"] == "source_mapping_missing"


def test_same_client_other_project_document_is_rejected() -> None:
    with pytest.raises(ContextSourceScopeError) as exc_info:
        resolve_context_source_scope(
            _seed_db(),
            client_id="client-a",
            raw_scope=_strict_scope(["doc-b"], project_id="event-a"),
        )

    assert exc_info.value.receipt["rejected"][0]["reason"] == "project_mismatch"


def test_client_outside_active_sandbox_fails_closed() -> None:
    with pytest.raises(ContextSourceScopeError) as exc_info:
        resolve_context_source_scope(
            _seed_db(),
            client_id="client-b",
            raw_scope=_strict_scope(["doc-foreign"], project_id="event-foreign"),
        )

    assert exc_info.value.receipt["rejected"][0]["reason"] == "client_sandbox_mismatch"


def test_unverified_organization_identity_fails_closed_before_source_query() -> None:
    db = _seed_db()
    db.execute("UPDATE sandboxes SET identity_state = 'unverified' WHERE id = 'sandbox-a'")

    with pytest.raises(ContextSourceScopeError) as exc_info:
        resolve_context_source_scope(
            db,
            client_id="client-a",
            raw_scope=_strict_scope(["doc-a"]),
        )

    assert exc_info.value.receipt["rejected"][0]["reason"] == "organization_identity_unverified"


def test_automatic_scope_never_uses_same_reference_from_another_client() -> None:
    db = _seed_db()
    db.execute(
        "UPDATE source_registry SET raw_reference = 'shared-reference' WHERE source_id = 'src-a'"
    )
    db.execute(
        "UPDATE documents SET origin_id = 'shared-reference' WHERE id = 'doc-foreign'"
    )
    db.execute(
        "UPDATE documents SET origin_id = 'shared-reference' WHERE id = 'doc-a'"
    )

    resolved = resolve_context_source_scope(
        db,
        client_id="client-a",
        raw_scope={
            "selection_mode": "automatic",
            "project": {"type": "event_line", "id": "event-a"},
        },
    )
    documents, receipt = load_model_documents_for_scope(db, resolved)

    assert [item["id"] for item in documents] == ["doc-a"]
    assert receipt["model_visible_document_ids"] == ["doc-a"]
    assert "doc-foreign" not in receipt["model_visible_document_ids"]


def test_automatic_scope_rejects_reference_that_only_maps_to_another_client() -> None:
    db = _seed_db()
    db.execute(
        "UPDATE source_registry SET raw_reference = 'foreign-only' WHERE source_id = 'src-a'"
    )
    db.execute(
        "UPDATE documents SET origin_id = 'foreign-only' WHERE id = 'doc-foreign'"
    )

    with pytest.raises(ContextSourceScopeError) as exc_info:
        resolve_context_source_scope(
            db,
            client_id="client-a",
            raw_scope={
                "selection_mode": "automatic",
                "project": {"type": "event_line", "id": "event-a"},
            },
        )

    assert exc_info.value.receipt["rejected"] == [
        {"object_id": "src-a", "reason": "document_client_mismatch"}
    ]


def test_automatic_scope_rejects_ambiguous_documents_within_same_client() -> None:
    db = _seed_db()
    db.execute(
        "UPDATE source_registry SET raw_reference = 'ambiguous' WHERE source_id = 'src-a'"
    )
    db.execute("UPDATE documents SET origin_id = 'ambiguous' WHERE id = 'doc-a'")
    db.execute("UPDATE documents SET origin_id = 'ambiguous' WHERE id = 'doc-unmapped'")

    with pytest.raises(ContextSourceScopeError) as exc_info:
        resolve_context_source_scope(
            db,
            client_id="client-a",
            raw_scope={
                "selection_mode": "automatic",
                "project": {"type": "event_line", "id": "event-a"},
            },
        )

    assert exc_info.value.receipt["rejected"] == [
        {"object_id": "src-a", "reason": "document_mapping_ambiguous"}
    ]


def test_model_load_rechecks_document_ownership_after_scope_resolution() -> None:
    db = _seed_db()
    resolved = resolve_context_source_scope(
        db,
        client_id="client-a",
        raw_scope=_strict_scope(["doc-a"]),
    )
    db.execute("UPDATE documents SET client_id = 'client-b' WHERE id = 'doc-a'")

    with pytest.raises(ContextSourceScopeError) as exc_info:
        load_model_documents_for_scope(db, resolved)

    assert exc_info.value.receipt["rejected"] == [
        {"object_id": "doc-a", "reason": "document_client_mismatch_at_load"}
    ]


def test_model_load_rechecks_source_mapping_after_scope_resolution() -> None:
    db = _seed_db()
    resolved = resolve_context_source_scope(
        db,
        client_id="client-a",
        raw_scope=_strict_scope(["doc-a"]),
    )
    db.execute("UPDATE source_registry SET raw_reference = 'doc-b' WHERE source_id = 'src-a'")

    with pytest.raises(ContextSourceScopeError) as exc_info:
        load_model_documents_for_scope(db, resolved)

    assert exc_info.value.receipt["rejected"] == [
        {"object_id": "doc-a", "reason": "source_mapping_changed_at_load"}
    ]


def test_model_load_rejects_revoked_sibling_added_after_scope_resolution() -> None:
    """A resolved receipt is not a bearer token after lineage membership changes."""
    db = _seed_db()
    resolved = resolve_context_source_scope(
        db,
        client_id="client-a",
        raw_scope=_strict_scope(["doc-a"]),
    )
    db.execute(
        """INSERT INTO source_registry(
               source_id, client_id, project_id, org_id, sandbox_id, raw_reference, status
           ) VALUES ('src-a-revoked-late', 'client-a', 'event-a', 'org-a',
                     'sandbox-a', 'doc-a', 'revoked')"""
    )

    with pytest.raises(ContextSourceScopeError) as exc_info:
        load_model_documents_for_scope(db, resolved)

    assert exc_info.value.receipt["rejected"] == [
        {"object_id": "doc-a", "reason": "source_mapping_changed_at_load"}
    ]


def test_model_load_rejects_scope_after_active_workspace_switch() -> None:
    db = _seed_db()
    resolved = resolve_context_source_scope(
        db,
        client_id="client-a",
        raw_scope=_strict_scope(["doc-a"]),
    )
    db.execute("UPDATE settings SET value = 'sandbox-b' WHERE key = 'active_sandbox_id'")

    with pytest.raises(ContextSourceScopeError) as exc_info:
        load_model_documents_for_scope(db, resolved)

    assert exc_info.value.receipt["rejected"] == [
        {"object_id": "sandbox-b", "reason": "active_sandbox_changed_at_load"}
    ]


def test_model_load_rejects_organization_that_lost_verification() -> None:
    db = _seed_db()
    resolved = resolve_context_source_scope(
        db,
        client_id="client-a",
        raw_scope=_strict_scope(["doc-a"]),
    )
    db.execute("UPDATE sandboxes SET identity_state = 'unverified' WHERE id = 'sandbox-a'")

    with pytest.raises(ContextSourceScopeError) as exc_info:
        load_model_documents_for_scope(db, resolved)

    assert exc_info.value.receipt["rejected"] == [
        {"object_id": "sandbox-a", "reason": "organization_identity_unverified_at_load"}
    ]


def test_model_load_rechecks_client_and_project_ownership() -> None:
    db = _seed_db()
    resolved = resolve_context_source_scope(
        db,
        client_id="client-a",
        raw_scope=_strict_scope(["doc-a"]),
    )
    db.execute("UPDATE event_lines SET primary_client_id = 'client-b' WHERE id = 'event-a'")

    with pytest.raises(ContextSourceScopeError) as exc_info:
        load_model_documents_for_scope(db, resolved)

    assert exc_info.value.receipt["rejected"] == [
        {"object_id": "event-a", "reason": "project_client_mismatch"}
    ]


def test_strict_empty_selection_is_not_treated_as_automatic() -> None:
    with pytest.raises(ContextSourceScopeError) as exc_info:
        resolve_context_source_scope(
            _seed_db(),
            client_id="client-a",
            raw_scope=_strict_scope([]),
        )

    assert exc_info.value.receipt["rejected"][0]["reason"] == "strict_selection_empty"
