from __future__ import annotations

import sys
from pathlib import Path

import pytest


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.services.data_center_access import DataCenterAccessContext
from app.services.knowledge_v2 import fanout_document_to_event_lines
from app.services.narrative_collector import collect_client_fact_bundle
from app.services.report_context_builder import build_report_prompt_context
from app.services.shared_document_lineage import (
    eligible_shared_document_reference_ids,
)
from app.services.source_registry_store import register_source


NOW = "2026-07-19T10:00:00"
CLIENT_ID = "client-lineage"
SANDBOX_ID = "sandbox-lineage"
ORGANIZATION_ID = "org-lineage"
OWNER_ID = "user-lineage-owner"
DOCUMENT_ID = "document-lineage"
V2_DOCUMENT_ID = "v2-document-lineage"


def _seed_workspace(db: Database) -> None:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, organization_name,
            created_at, updated_at
        ) VALUES(?, 'organization', '血缘测试沙箱', 'active', ?, '血缘测试组织', ?, ?)
        """,
        (SANDBOX_ID, ORGANIZATION_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '血缘测试客户', '血缘客户', '公益', '机构', '测试', '执行中', ?, ?)
        """,
        (CLIENT_ID, SANDBOX_ID, NOW, NOW),
    )


def _seed_document(
    db: Database,
    *,
    visibility_scope: str = "project_public",
    content_domain: str = "work",
) -> str:
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            organization_id, owner_user_id, visibility_scope, content_domain,
            lifecycle_status, is_searchable
        ) VALUES(?, ?, '伙伴甲与项目乙材料', '/tmp/lineage.md', 'md', 'upload',
                 '伙伴甲和项目乙', '[]', ?, ?, ?, ?, ?, 'active', 1)
        """,
        (
            DOCUMENT_ID,
            CLIENT_ID,
            NOW,
            ORGANIZATION_ID,
            OWNER_ID,
            visibility_scope,
            content_domain,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, imported_at, updated_at, organization_id, owner_user_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, ?, '/tmp/lineage.md', '/tmp/lineage.md', '伙伴甲与项目乙材料.md',
                 'md', 'parsed', ?, ?, ?, ?, ?, ?, 'active', 1)
        """,
        (
            V2_DOCUMENT_ID,
            CLIENT_ID,
            DOCUMENT_ID,
            NOW,
            NOW,
            ORGANIZATION_ID,
            OWNER_ID,
            visibility_scope,
            content_domain,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_sections(
            id, v2_document_id, section_index, title, content, searchable_text,
            char_count, created_at
        ) VALUES('section-lineage', ?, 0, '正文', '伙伴甲和项目乙', '伙伴甲 项目乙', 8, ?)
        """,
        (V2_DOCUMENT_ID, NOW),
    )
    db.execute(
        """
        INSERT INTO v2_chunks(
            id, v2_document_id, v2_section_id, chunk_index, content,
            searchable_text, char_count, created_at
        ) VALUES('chunk-lineage', ?, 'section-lineage', 0, '伙伴甲和项目乙',
                 '伙伴甲 项目乙', 8, ?)
        """,
        (V2_DOCUMENT_ID, NOW),
    )
    for index, (normalized_name, display_name) in enumerate(
        (("伙伴甲", "伙伴甲"), ("项目乙", "项目乙")),
        start=1,
    ):
        entity_id = f"entity-lineage-{index}"
        db.execute(
            """
            INSERT INTO entities(
                id, client_id, entity_type, normalized_name, display_name,
                first_seen_at, last_seen_at, status, created_at, updated_at
            ) VALUES(?, ?, 'project', ?, ?, ?, ?, 'active', ?, ?)
            """,
            (entity_id, CLIENT_ID, normalized_name, display_name, NOW, NOW, NOW, NOW),
        )
        db.execute(
            """
            INSERT INTO entity_mentions(
                id, entity_id, v2_document_id, v2_chunk_id, mention_text,
                confidence, created_at
            ) VALUES(?, ?, ?, 'chunk-lineage', ?, 1.0, ?)
            """,
            (f"mention-lineage-{index}", entity_id, V2_DOCUMENT_ID, display_name, NOW),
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
        content="lineage-content-hash",
        raw_reference=V2_DOCUMENT_ID,
        strict_4_required=False,
    )


def _insert_event_line(
    db: Database,
    event_line_id: str = "event-lineage-public",
    *,
    sandbox_id: str = SANDBOX_ID,
    organization_id: str = ORGANIZATION_ID,
    visibility_scope: str = "project_public",
) -> None:
    db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, status, summary, intent,
            primary_client_id, primary_client_name, visibility_scope,
            created_at, updated_at
        ) VALUES(?, ?, ?, '伙伴合作主线', 'active', '伙伴甲推动项目乙',
                 '跟进项目乙', ?, '血缘测试客户', ?, ?, ?)
        """,
        (
            event_line_id,
            sandbox_id,
            organization_id,
            CLIENT_ID,
            visibility_scope,
            NOW,
            NOW,
        ),
    )


def _fanout(db: Database, *, viewer_user_id: str = OWNER_ID) -> int:
    return fanout_document_to_event_lines(
        db,
        client_id=CLIENT_ID,
        v2_document_id=V2_DOCUMENT_ID,
        document_id=DOCUMENT_ID,
        file_name="伙伴甲与项目乙材料.md",
        created_at=NOW,
        viewer_user_id=viewer_user_id,
    )


def _build_context(db: Database, event_line_id: str = "event-lineage-public"):
    return build_report_prompt_context(
        db,
        client_id=CLIENT_ID,
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
        event_line_id=event_line_id,
    )


def test_public_document_fanout_uses_stable_lineage_and_enters_report(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)
    _insert_event_line(db)

    assert _fanout(db) == 1
    activity = db.fetchone(
        "SELECT source_id, metadata_json FROM event_line_activities WHERE event_line_id = ?",
        ("event-lineage-public",),
    )
    assert activity is not None
    assert str(activity["source_id"]) == source_registry_id
    assert source_registry_id in str(activity["metadata_json"])

    context = _build_context(db)
    assert context.total_activities == 1
    assert [entry["source_type"] for entry in context.entries] == ["document_ingest"]


@pytest.mark.parametrize(
    ("visibility_scope", "content_domain"),
    [
        ("private", "work"),
        ("personal", "work"),
        ("project_public", "private"),
        ("project_public", "personal"),
    ],
)
def test_private_or_personal_document_never_fans_out(
    tmp_path: Path,
    visibility_scope: str,
    content_domain: str,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    _seed_document(
        db,
        visibility_scope=visibility_scope,
        content_domain=content_domain,
    )
    _insert_event_line(db)

    assert _fanout(db) == 0
    assert db.fetchone("SELECT id FROM event_line_activities") is None


@pytest.mark.parametrize(
    ("column", "value"),
    [("sandbox_id", "sandbox-other"), ("org_id", "org-other")],
)
def test_source_registry_cross_workspace_scope_fails_closed(
    tmp_path: Path,
    column: str,
    value: str,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)
    _insert_event_line(db)
    db.execute(
        f"UPDATE source_registry SET {column} = ? WHERE source_id = ?",
        (value, source_registry_id),
    )

    assert _fanout(db) == 0


def test_fanout_without_verified_source_viewer_fails_closed(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    _seed_document(db)
    _insert_event_line(db)

    assert _fanout(db, viewer_user_id="") == 0


def test_event_line_must_match_exact_sandbox_org_and_public_scope(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    _seed_document(db)
    _insert_event_line(db, "event-cross-sandbox", sandbox_id="sandbox-other")
    _insert_event_line(db, "event-cross-org", organization_id="org-other")
    _insert_event_line(db, "event-private", visibility_scope="private")

    assert _fanout(db) == 0
    assert db.fetchone("SELECT id FROM event_line_activities") is None


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("v2_documents", "visibility_scope", "private"),
        ("documents", "lifecycle_status", "deleted"),
        ("source_registry", "status", "revoked"),
    ],
)
def test_report_rechecks_current_lineage_after_revoke_or_delete(
    tmp_path: Path,
    table: str,
    column: str,
    value: str,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)
    _insert_event_line(db)
    assert _fanout(db) == 1
    assert _build_context(db).total_activities == 1

    where_column = "source_id" if table == "source_registry" else "id"
    row_id = source_registry_id if table == "source_registry" else (
        V2_DOCUMENT_ID if table == "v2_documents" else DOCUMENT_ID
    )
    db.execute(
        f"UPDATE {table} SET {column} = ? WHERE {where_column} = ?",
        (value, row_id),
    )

    context = _build_context(db)
    assert context.total_activities == 0
    assert context.entries == ()


def test_legacy_v2_activity_and_missing_scope_are_not_trusted(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)
    _insert_event_line(db)
    db.execute(
        """
        INSERT INTO event_line_activities(
            id, event_line_id, source_type, source_id, happened_at, actor_name,
            title, summary, created_at
        ) VALUES('activity-legacy-v2', 'event-lineage-public', 'document_ingest', ?, ?,
                 'AI', '旧无血缘活动', '旧活动中的私有文件名', ?)
        """,
        (V2_DOCUMENT_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO event_line_activities(
            id, event_line_id, source_type, source_id, happened_at, actor_name,
            title, summary, created_at
        ) VALUES('activity-manual', 'event-lineage-public', 'manual_note', 'manual-1', ?,
                 '用户', '人工活动', '正常项目活动', ?)
        """,
        (NOW, NOW),
    )
    db.execute(
        "UPDATE source_registry SET sandbox_id = '' WHERE source_id = ?",
        (source_registry_id,),
    )

    assert _fanout(db) == 0
    context = _build_context(db)
    assert context.total_activities == 1
    assert [entry["id"] for entry in context.entries] == ["activity-manual"]


def test_shared_reference_gate_accepts_all_three_stable_document_ids(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)

    eligible = eligible_shared_document_reference_ids(
        db,
        reference_ids=(source_registry_id, V2_DOCUMENT_ID, DOCUMENT_ID, "unknown"),
        client_id=CLIENT_ID,
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
    )

    assert eligible == {source_registry_id, V2_DOCUMENT_ID, DOCUMENT_ID}


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("v2_documents", "visibility_scope", "private"),
        ("documents", "lifecycle_status", "deleted"),
        ("source_registry", "status", "revoked"),
        ("source_registry", "sandbox_id", "sandbox-other"),
    ],
)
def test_shared_reference_gate_rechecks_current_lineage(
    tmp_path: Path,
    table: str,
    column: str,
    value: str,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)
    where_column = "source_id" if table == "source_registry" else "id"
    row_id = source_registry_id if table == "source_registry" else (
        V2_DOCUMENT_ID if table == "v2_documents" else DOCUMENT_ID
    )
    db.execute(
        f"UPDATE {table} SET {column} = ? WHERE {where_column} = ?",
        (value, row_id),
    )

    assert eligible_shared_document_reference_ids(
        db,
        reference_ids=(source_registry_id, V2_DOCUMENT_ID, DOCUMENT_ID),
        client_id=CLIENT_ID,
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
    ) == set()


def test_shared_narrative_bundle_reauthorizes_document_derived_layers(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_registry_id = _seed_document(db)
    _insert_event_line(db)
    assert _fanout(db) == 1

    db.execute(
        """
        INSERT INTO entities(
            id, client_id, entity_type, normalized_name, display_name,
            mention_count, confidence, first_seen_at, last_seen_at, status,
            created_at, updated_at
        ) VALUES('entity-public-person', ?, 'person', '公开人物甲', '公开人物甲',
                 2, 1.0, ?, ?, 'active', ?, ?)
        """,
        (CLIENT_ID, NOW, NOW, NOW, NOW),
    )
    for suffix in ("a", "b"):
        db.execute(
            """
            INSERT INTO entity_mentions(
                id, entity_id, v2_document_id, v2_chunk_id, mention_text,
                confidence, created_at
            ) VALUES(?, 'entity-public-person', ?, 'chunk-lineage', '公开人物甲', 1.0, ?)
            """,
            (f"mention-public-person-{suffix}", V2_DOCUMENT_ID, NOW),
        )
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, status, created_at, updated_at,
            verification_status, validity_status
        ) VALUES('fact-public', ?, '公开项目', '预算', '公开预算111111',
                 '公开预算111111', 0.99, ?, 'active', ?, ?, 'verified', 'current')
        """,
        (CLIENT_ID, V2_DOCUMENT_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO client_strategic_profiles(
            client_id, industry, pain_points, updated_at
        ) VALUES(?, '未证明画像秘密', 'HONEY_UNLINEAGED_PROFILE', ?)
        """,
        (CLIENT_ID, NOW),
    )
    db.execute(
        """
        INSERT INTO client_glossary(
            id, client_id, term, normalized_term, definition, created_at, updated_at
        ) VALUES('glossary-unlineaged', ?, 'HONEY_UNLINEAGED_GLOSSARY',
                 'honey_unlineaged_glossary', '未证明来源', ?, ?)
        """,
        (CLIENT_ID, NOW, NOW),
    )
    context = DataCenterAccessContext(
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
        viewer_user_id=OWNER_ID,
        role="employee",
    )

    bundle = collect_client_fact_bundle(
        db,
        CLIENT_ID,
        viewer_user_id=OWNER_ID,
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
        access_context=context,
    )
    assert [person.name for person in bundle.persons] == ["公开人物甲"]
    assert any(
        fact.value == "公开预算111111"
        for facts in bundle.atomic_facts_by_attribute.values()
        for fact in facts
    )
    assert [document.id for document in bundle.documents] == [V2_DOCUMENT_ID]
    assert [activity.source_id for activity in bundle.activities] == [source_registry_id]
    assert bundle.profile is None
    assert bundle.glossary == []

    db.execute(
        "UPDATE source_registry SET status = 'revoked' WHERE source_id = ?",
        (source_registry_id,),
    )
    revoked_bundle = collect_client_fact_bundle(
        db,
        CLIENT_ID,
        viewer_user_id=OWNER_ID,
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
        access_context=context,
    )
    assert revoked_bundle.persons == []
    assert revoked_bundle.atomic_facts_by_attribute == {}
    assert revoked_bundle.documents == []
    assert revoked_bundle.activities == []
