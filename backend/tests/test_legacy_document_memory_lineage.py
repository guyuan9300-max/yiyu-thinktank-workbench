from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.services import memory_foundation
from app.services.digital_asset_narrative import build_digital_asset_narrative_context
from app.services.memory_foundation import (
    get_client_notebook_response,
    record_imported_document_writeback,
)
from app.services.source_registry_store import register_source


NOW = "2026-07-20T10:00:00"
CLIENT_ID = "client-memory-lineage"
SANDBOX_ID = "sandbox-memory-lineage"
ORGANIZATION_ID = "org-memory-lineage"
OWNER_ID = "user-memory-owner"
DEPARTMENT_ID = "department-memory"
DOCUMENT_ID = "document-memory-lineage"
V2_DOCUMENT_ID = "v2-document-memory-lineage"
SUMMARY_TOKEN = "青石计划将在九月完成三地伙伴联合评估"


def _seed_workspace(db: Database) -> None:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, organization_name,
            created_at, updated_at
        ) VALUES(?, 'organization', '记忆血缘测试沙箱', 'active', ?, '记忆血缘测试组织', ?, ?)
        """,
        (SANDBOX_ID, ORGANIZATION_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '记忆血缘测试客户', '记忆客户', '公益', '机构', '客户背景', '执行中', ?, ?)
        """,
        (CLIENT_ID, SANDBOX_ID, NOW, NOW),
    )


def _seed_document(db: Database, *, visibility_scope: str = "project_public") -> str:
    department_ids_json = f'["{DEPARTMENT_ID}"]'
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            organization_id, department_id, department_ids_json, owner_user_id,
            source_entity_type, source_entity_id, visibility_scope, content_domain,
            lifecycle_status, is_searchable
        ) VALUES(?, ?, '青石计划评估材料', '/tmp/memory-lineage.md', 'md', 'upload',
                 ?, '[]', ?, ?, ?, ?, ?, 'document', ?, ?, 'work', 'active', 1)
        """,
        (
            DOCUMENT_ID,
            CLIENT_ID,
            SUMMARY_TOKEN,
            NOW,
            ORGANIZATION_ID,
            DEPARTMENT_ID,
            department_ids_json,
            OWNER_ID,
            DOCUMENT_ID,
            visibility_scope,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, imported_at, updated_at,
            organization_id, department_id, department_ids_json, owner_user_id,
            source_entity_type, source_entity_id, visibility_scope, content_domain,
            lifecycle_status, is_searchable
        ) VALUES(?, ?, ?, '/tmp/memory-lineage.md', '/tmp/memory-lineage.md',
                 '青石计划评估材料.md', 'md', 'ready', ?, ?, ?, ?, ?, ?, ?,
                 'document', ?, ?, 'work', 'active', 1)
        """,
        (
            V2_DOCUMENT_ID,
            CLIENT_ID,
            DOCUMENT_ID,
            SUMMARY_TOKEN,
            NOW,
            NOW,
            ORGANIZATION_ID,
            DEPARTMENT_ID,
            department_ids_json,
            OWNER_ID,
            DOCUMENT_ID,
            visibility_scope,
        ),
    )
    return register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner=OWNER_ID,
        client_id=CLIENT_ID,
        user_id=OWNER_ID,
        org_id=ORGANIZATION_ID,
        visibility_scope=visibility_scope,
        content="legacy-memory-lineage-content",
        source_role="file",
        raw_reference=V2_DOCUMENT_ID,
        strict_4_required=False,
    )


def _prepared() -> dict[str, object]:
    return {
        "knowledge_document_id": V2_DOCUMENT_ID,
        "summary": SUMMARY_TOKEN,
        "primary_category": "项目与业务",
        "material_layer": "evidence",
        "classification_confidence": 0.88,
        "needs_review": False,
    }


def _write_summary(db: Database) -> None:
    record_imported_document_writeback(
        db,
        client_id=CLIENT_ID,
        document_id=DOCUMENT_ID,
        title="青石计划评估材料",
        prepared=_prepared(),
    )


def _register_new_source_version(db: Database, *, content: str) -> str:
    source_registry_id = register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner=OWNER_ID,
        client_id=CLIENT_ID,
        user_id=OWNER_ID,
        org_id=ORGANIZATION_ID,
        visibility_scope="project_public",
        content=content,
        source_role="file",
        raw_reference=V2_DOCUMENT_ID,
        strict_4_required=False,
    )
    db.execute(
        "UPDATE source_registry SET updated_at = ? WHERE source_id = ?",
        ("2099-07-20T12:00:00", source_registry_id),
    )
    return source_registry_id


def _fact_row(db: Database):
    return db.fetchone(
        """
        SELECT *
        FROM memory_facts
        WHERE scope_type = 'client' AND scope_id = ? AND source_type = 'document'
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (CLIENT_ID,),
    )


def test_active_public_document_writes_exact_stable_lineage_and_enters_notebook(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)

    _write_summary(db)

    row = _fact_row(db)
    assert row is not None
    assert str(row["source_id"]) == source_registry_id
    assert str(row["sandbox_id"]) == SANDBOX_ID
    assert str(row["organization_id"]) == ORGANIZATION_ID
    assert str(row["department_id"]) == DEPARTMENT_ID
    assert str(row["department_ids_json"]) == f'["{DEPARTMENT_ID}"]'
    assert str(row["owner_user_id"]) == OWNER_ID
    assert str(row["source_entity_type"]) == "document"
    assert str(row["source_entity_id"]) == DOCUMENT_ID
    assert str(row["visibility_scope"]) == "project_public"
    assert str(row["content_domain"]) == "work"
    assert str(row["lifecycle_status"]) == "active"
    assert source_registry_id in str(row["evidence_refs_json"])
    assert V2_DOCUMENT_ID in str(row["evidence_refs_json"])

    response = get_client_notebook_response(db, CLIENT_ID)
    assert response.organizationNotebookSnapshot is not None
    assert any(SUMMARY_TOKEN in item for item in response.organizationNotebookSnapshot.recentFacts)
    assert any(SUMMARY_TOKEN in item.factValue for item in response.keyFacts)


@pytest.mark.parametrize("revocation_mode", ["source_revoked", "document_deleted"])
def test_revoked_or_deleted_source_is_removed_on_rebuild_but_audit_fact_remains(
    tmp_path: Path,
    revocation_mode: str,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)
    _write_summary(db)

    if revocation_mode == "source_revoked":
        db.execute(
            "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
            ("2026-07-20T11:00:00", source_registry_id),
        )
    else:
        db.execute("DELETE FROM v2_documents WHERE id = ?", (V2_DOCUMENT_ID,))
        db.execute("DELETE FROM documents WHERE id = ?", (DOCUMENT_ID,))

    response = get_client_notebook_response(db, CLIENT_ID)
    assert response.organizationNotebookSnapshot is not None
    assert all(SUMMARY_TOKEN not in item for item in response.organizationNotebookSnapshot.recentFacts)
    assert all(SUMMARY_TOKEN not in item.factValue for item in response.keyFacts)

    audit_row = _fact_row(db)
    assert audit_row is not None
    assert str(audit_row["source_id"]) == source_registry_id
    assert str(audit_row["lifecycle_status"]) == "inactive"
    assert str(audit_row["valid_to"] or "")


@pytest.mark.parametrize(
    ("column", "tampered_value"),
    [
        ("sandbox_id", "sandbox-other"),
        ("organization_id", "org-other"),
        ("department_id", "department-other"),
        ("department_ids_json", '["department-other"]'),
        ("owner_user_id", "user-other"),
        ("source_entity_id", "document-other"),
        ("visibility_scope", "private"),
        ("content_domain", "personal"),
    ],
)
def test_tampered_fact_scope_fails_closed_and_is_retained_as_inactive_audit(
    tmp_path: Path,
    column: str,
    tampered_value: str,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    _seed_document(db)
    _write_summary(db)
    row = _fact_row(db)
    assert row is not None
    db.execute(f"UPDATE memory_facts SET {column} = ? WHERE id = ?", (tampered_value, str(row["id"])))

    response = get_client_notebook_response(db, CLIENT_ID)
    assert response.organizationNotebookSnapshot is not None
    assert all(SUMMARY_TOKEN not in item for item in response.organizationNotebookSnapshot.recentFacts)
    assert all(SUMMARY_TOKEN not in item.factValue for item in response.keyFacts)
    audit_row = _fact_row(db)
    assert audit_row is not None
    assert str(audit_row["lifecycle_status"]) == "inactive"


def test_repeated_import_reuses_stable_fact_instead_of_forking_parallel_memory(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)

    _write_summary(db)
    _write_summary(db)

    rows = db.fetchall(
        """
        SELECT *
        FROM memory_facts
        WHERE scope_type = 'client' AND scope_id = ? AND source_type = 'document'
        """,
        (CLIENT_ID,),
    )
    assert len(rows) == 1
    assert str(rows[0]["source_id"]) == source_registry_id
    assert str(rows[0]["lifecycle_status"]) == "active"
    response = get_client_notebook_response(db, CLIENT_ID)
    assert response.organizationNotebookSnapshot is not None
    assert sum(SUMMARY_TOKEN in item for item in response.organizationNotebookSnapshot.recentFacts) == 1


def test_legacy_unscoped_document_fact_is_quarantined_but_retained_for_audit(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    _seed_document(db)
    _write_summary(db)
    row = _fact_row(db)
    assert row is not None
    db.execute(
        """
        UPDATE memory_facts
        SET source_id = '', sandbox_id = '', organization_id = '', owner_user_id = '',
            source_entity_type = '', source_entity_id = ''
        WHERE id = ?
        """,
        (str(row["id"]),),
    )

    response = get_client_notebook_response(db, CLIENT_ID)

    assert response.organizationNotebookSnapshot is not None
    assert all(SUMMARY_TOKEN not in item for item in response.organizationNotebookSnapshot.recentFacts)
    audit_row = _fact_row(db)
    assert audit_row is not None
    assert str(audit_row["lifecycle_status"]) == "inactive"
    assert str(audit_row["valid_to"] or "")


def test_private_document_never_creates_shared_client_memory(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    _seed_document(db, visibility_scope="private")

    _write_summary(db)

    assert _fact_row(db) is None
    response = get_client_notebook_response(db, CLIENT_ID)
    assert response.organizationNotebookSnapshot is not None
    assert all(SUMMARY_TOKEN not in item for item in response.organizationNotebookSnapshot.recentFacts)
    assert all(SUMMARY_TOKEN not in item.factValue for item in response.keyFacts)


def test_reclassification_to_needs_review_inactivates_previous_summary_without_deleting_it(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)
    _write_summary(db)

    needs_review = _prepared()
    needs_review["needs_review"] = True
    record_imported_document_writeback(
        db,
        client_id=CLIENT_ID,
        document_id=DOCUMENT_ID,
        title="青石计划评估材料",
        prepared=needs_review,
    )

    response = get_client_notebook_response(db, CLIENT_ID)
    assert response.organizationNotebookSnapshot is not None
    assert all(SUMMARY_TOKEN not in item for item in response.organizationNotebookSnapshot.recentFacts)
    audit_row = _fact_row(db)
    assert audit_row is not None
    assert str(audit_row["source_id"]) == source_registry_id
    assert str(audit_row["lifecycle_status"]) == "inactive"
    assert str(audit_row["valid_to"] or "")


def test_revoke_between_batch_authorization_and_metadata_read_cannot_reenter_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)
    _write_summary(db)

    original_eligibility = memory_foundation.eligible_shared_document_source_ids
    eligibility_calls = 0

    def revoke_after_first_authorization(*args, **kwargs):
        nonlocal eligibility_calls
        result = original_eligibility(*args, **kwargs)
        eligibility_calls += 1
        if eligibility_calls == 1:
            db.execute(
                "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
                ("2026-07-20T11:30:00", source_registry_id),
            )
        return result

    monkeypatch.setattr(
        memory_foundation,
        "eligible_shared_document_source_ids",
        revoke_after_first_authorization,
    )

    response = get_client_notebook_response(db, CLIENT_ID)

    assert eligibility_calls >= 2
    assert response.organizationNotebookSnapshot is not None
    assert all(SUMMARY_TOKEN not in item for item in response.organizationNotebookSnapshot.recentFacts)
    assert all(SUMMARY_TOKEN not in item.factValue for item in response.keyFacts)
    audit_row = _fact_row(db)
    assert audit_row is not None
    assert str(audit_row["lifecycle_status"]) == "inactive"
    assert str(audit_row["valid_to"] or "")


def test_lineage_database_error_rolls_back_without_false_lifecycle_revocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    _seed_document(db)
    _write_summary(db)

    original_eligibility = memory_foundation.eligible_shared_document_source_ids
    eligibility_calls = 0

    def fail_second_strict_authorization(*args, **kwargs):
        nonlocal eligibility_calls
        assert kwargs.get("raise_on_error") is True
        eligibility_calls += 1
        if eligibility_calls == 2:
            raise sqlite3.OperationalError("simulated lineage query failure")
        return original_eligibility(*args, **kwargs)

    monkeypatch.setattr(
        memory_foundation,
        "eligible_shared_document_source_ids",
        fail_second_strict_authorization,
    )

    with pytest.raises(sqlite3.OperationalError, match="simulated lineage query failure"):
        get_client_notebook_response(db, CLIENT_ID)

    audit_row = _fact_row(db)
    assert audit_row is not None
    assert str(audit_row["lifecycle_status"]) == "active"
    assert not str(audit_row["valid_to"] or "")


def test_writeback_lineage_resolve_error_preserves_previous_active_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    original_source_id = _seed_document(db)
    _write_summary(db)

    def fail_strict_resolve(*args, **kwargs):
        assert kwargs.get("raise_on_error") is True
        raise sqlite3.OperationalError("simulated resolve failure")

    monkeypatch.setattr(
        memory_foundation,
        "resolve_shared_document_lineage_for_fanout",
        fail_strict_resolve,
    )

    with pytest.raises(sqlite3.OperationalError, match="simulated resolve failure"):
        record_imported_document_writeback(
            db,
            client_id=CLIENT_ID,
            document_id=DOCUMENT_ID,
            title="青石计划评估材料",
            prepared=_prepared(),
        )

    audit_row = _fact_row(db)
    assert audit_row is not None
    assert str(audit_row["source_id"]) == original_source_id
    assert str(audit_row["lifecycle_status"]) == "active"
    assert not str(audit_row["valid_to"] or "")


def test_second_source_import_failure_rolls_back_new_fact_and_preserves_single_active_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    original_source_id = _seed_document(db)
    _write_summary(db)
    new_source_id = _register_new_source_version(db, content="second-source-version")
    assert new_source_id != original_source_id
    updated = _prepared()
    updated["summary"] = "青石计划第二版摘要增加了年度资源统筹结论"

    original_execute = db.execute

    def fail_before_old_version_deactivation(query: str, params: tuple = ()) -> None:
        if "AND id != ?" in query and "UPDATE memory_facts" in query:
            raise RuntimeError("simulated replacement interruption")
        original_execute(query, params)

    monkeypatch.setattr(db, "execute", fail_before_old_version_deactivation)

    with pytest.raises(RuntimeError, match="simulated replacement interruption"):
        record_imported_document_writeback(
            db,
            client_id=CLIENT_ID,
            document_id=DOCUMENT_ID,
            title="青石计划评估材料",
            prepared=updated,
        )

    rows = db.fetchall(
        """
        SELECT source_id, lifecycle_status, fact_value
        FROM memory_facts
        WHERE scope_type = 'client' AND scope_id = ? AND source_type = 'document'
        """,
        (CLIENT_ID,),
    )
    assert len(rows) == 1
    assert str(rows[0]["source_id"]) == original_source_id
    assert str(rows[0]["lifecycle_status"]) == "active"
    assert SUMMARY_TOKEN in str(rows[0]["fact_value"])


def test_successful_new_source_import_keeps_one_active_and_one_inactive_audit_version(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    original_source_id = _seed_document(db)
    _write_summary(db)
    new_source_id = _register_new_source_version(db, content="successful-second-source-version")
    updated_summary = "青石计划第二版摘要增加了年度资源统筹结论"
    updated = _prepared()
    updated["summary"] = updated_summary

    record_imported_document_writeback(
        db,
        client_id=CLIENT_ID,
        document_id=DOCUMENT_ID,
        title="青石计划评估材料",
        prepared=updated,
    )

    rows = db.fetchall(
        """
        SELECT source_id, lifecycle_status, valid_to, fact_value
        FROM memory_facts
        WHERE scope_type = 'client' AND scope_id = ? AND source_type = 'document'
        ORDER BY lifecycle_status ASC
        """,
        (CLIENT_ID,),
    )
    assert len(rows) == 2
    by_source = {str(row["source_id"]): row for row in rows}
    assert str(by_source[new_source_id]["lifecycle_status"]) == "active"
    assert updated_summary in str(by_source[new_source_id]["fact_value"])
    assert str(by_source[original_source_id]["lifecycle_status"]) == "inactive"
    assert str(by_source[original_source_id]["valid_to"] or "")


def test_digital_asset_narrative_reauthorizes_notebook_before_reading_snapshot(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)
    _write_summary(db)

    active_context = build_digital_asset_narrative_context(db, CLIENT_ID)
    active_notebook = active_context["priority"]["organizationNotebook"]
    assert SUMMARY_TOKEN in str(active_notebook.get("recent_facts_json") or "")

    db.execute(
        "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
        ("2026-07-20T12:00:00", source_registry_id),
    )

    revoked_context = build_digital_asset_narrative_context(db, CLIENT_ID)
    revoked_notebook = revoked_context["priority"]["organizationNotebook"]
    assert SUMMARY_TOKEN not in str(revoked_notebook)
    audit_row = _fact_row(db)
    assert audit_row is not None
    assert str(audit_row["lifecycle_status"]) == "inactive"
