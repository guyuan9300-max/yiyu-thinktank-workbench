from __future__ import annotations

import sys
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.db import Database
from app.services import knowledge_base as knowledge_base_module
from app.services.glossary_attributes_pack import build_verified_attributes_pack
from app.services.knowledge_base import retrieve_knowledge_bundle
from app.services.local_model_optimizer import _claim_next_task, _load_document_context
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID, ensure_sandbox_registry
from app.services.source_lifecycle import ensure_schema as ensure_source_lifecycle_schema
from app.services.task_context_brief_engine import build_task_context_brief_material_pack


NOW = "2026-07-20T12:00:00+00:00"
CLIENT_ID = "client_revoked_projection"
EVENT_LINE_ID = "event_line_revoked_projection"
TASK_ID = "task_revoked_projection"
SOURCE_ID = "src_revoked_projection"
SECRET_SUMMARY = "已撤销资料中的预算结论，不得继续进入任务 AI 上下文。"
SECRET_GLOSSARY_VALUE = "已撤销资料中的年度预算为九千万元"
SECRET_ATOMIC_ACTIVITY = "已撤销原子事实生成的项目风险，不得进入任务 AI 上下文。"
SECRET_MASTER_TOKEN = "REVOKEDMASTER7731"
SECRET_LOCAL_MODEL_TEXT = "REVOKEDLOCALMODEL8842 是已撤销资料的正文。"
CONTENT_HASH = "fixture-content-hash"


def _seed_document_activity(db: Database) -> None:
    ensure_sandbox_registry(db)
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '撤销投影合同客户', '', '测试', '机构', '', 'active', ?, ?)
        """,
        (CLIENT_ID, DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO task_lists(id, name, color, sort_order, is_default)
        VALUES('list_revoked_projection', '默认', '#5B7BFE', 0, 1)
        """
    )
    db.execute(
        """
        INSERT INTO event_lines(
            id, name, kind, status, primary_client_id, primary_client_name,
            created_at, updated_at
        ) VALUES(?, '撤销投影合同项目', 'project_line', 'active', ?,
                 '撤销投影合同客户', ?, ?)
        """,
        (EVENT_LINE_ID, CLIENT_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO tasks(
            id, title, description, status, priority, list_id, creator_id,
            owner_name, progress_status, ddl, duration_minutes, scope_mode,
            client_id, event_line_id, source_type, tags_json, tag_ids_json,
            created_at, updated_at
        ) VALUES(?, '检查已撤销资料', '', 'todo', 'normal',
                 'list_revoked_projection', 'fixture_user', '测试用户', 'todo',
                 '', 60, 'COLLAB_SHARED', ?, ?, 'manual', '[]', '[]', ?, ?)
        """,
        (TASK_ID, CLIENT_ID, EVENT_LINE_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, source_owner, client_id,
            capture_time, visibility_scope, content_hash, source_role,
            raw_reference, status, org_id, sandbox_id,
            user_id, created_at, updated_at
        ) VALUES(?, 'file_import', 'local_workspace', 'fixture_user', ?, ?,
                 'project_public', ?, 'file', 'v2doc_fixture',
                 'active', '', ?, 'fixture_user', ?, ?)
        """,
        (SOURCE_ID, CLIENT_ID, NOW, CONTENT_HASH, DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO event_line_activities(
            id, event_line_id, source_type, source_id, happened_at,
            actor_name, title, summary, metadata_json, is_key, created_at
        ) VALUES('activity_revoked_projection', ?, 'document_ingest', ?, ?,
                 'AI', '从资料生成的项目活动', ?, '{}', 0, ?)
        """,
        (EVENT_LINE_ID, SOURCE_ID, NOW, SECRET_SUMMARY, NOW),
    )
    _seed_searchable_document_projection(
        db,
        db.db_path.parent / "authoritative-source.md",
    )


def _seed_searchable_document_projection(db: Database, source_path: Path) -> None:
    source_path.write_text(
        f"{SECRET_MASTER_TOKEN}\n{SECRET_LOCAL_MODEL_TEXT}",
        encoding="utf-8",
    )
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, original_source_path, kind, source,
            excerpt, tags_json, created_at, is_searchable, lifecycle_status,
            content_search_eligible, owner_user_id
        ) VALUES('doc_fixture', ?, '撤销检索合同资料', ?, ?, 'md',
                 'file_import', ?, '[]', ?, 1, 'active', 1, 'fixture_user')
        """,
        (CLIENT_ID, str(source_path), str(source_path), SECRET_LOCAL_MODEL_TEXT, NOW),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path,
            markdown_path, file_name, kind, parse_status, preview_text,
            doc_index_text, content_hash, markdown_content,
            classification_confidence, section_count, chunk_count,
            imported_at, updated_at, is_searchable, lifecycle_status,
            content_search_eligible, owner_user_id
        ) VALUES('v2doc_fixture', ?, 'doc_fixture', ?, ?, ?, '撤销资料.md',
                 'md', 'ready', ?, ?, ?, ?, 1.0, 1, 1,
                 ?, ?, 1, 'active', 1, 'fixture_user')
        """,
        (
            CLIENT_ID,
            str(source_path),
            str(source_path),
            str(source_path),
            SECRET_LOCAL_MODEL_TEXT,
            SECRET_MASTER_TOKEN,
            CONTENT_HASH,
            SECRET_LOCAL_MODEL_TEXT,
            NOW,
            NOW,
        ),
    )
    db.execute(
        """
        INSERT INTO knowledge_documents(
            id, client_id, document_id, doc_uid, original_path,
            import_source_path, current_human_path, human_folder_category,
            reclassified_at, reclass_reason, reclass_confidence,
            normalized_path, kind, primary_category, secondary_category,
            classification_confidence, needs_review, dedup_status,
            vector_status, binary_hash, normalized_hash, created_at, updated_at,
            lifecycle_status, version_chain_id, version_number
        ) VALUES('kd_fixture', ?, 'doc_fixture', 'doc_uid_fixture', ?, ?, ?,
                 '客户原始资料', ?, '合同测试', 1.0, ?, 'md',
                 '客户原始资料', '', 1.0, 0, 'unique', 'chunk_indexed',
                 ?, ?, ?, ?,
                 'current', 'kd_fixture', 1)
        """,
        (
            CLIENT_ID,
            str(source_path),
            str(source_path),
            str(source_path),
            NOW,
            str(source_path),
            CONTENT_HASH,
            CONTENT_HASH,
            NOW,
            NOW,
        ),
    )
    # This legacy fixture predates activation-outbox receipts.  Mark the
    # complete document family as explicitly reconciled so the active half of
    # the revoke/read contract is meaningful under the unified authority gate.
    db.execute(
        """
        INSERT INTO legacy_document_authority_allowlist(
            document_id, client_id, contract_version, reason,
            approved_by, approved_at
        ) VALUES('doc_fixture', ?, 'legacy-active-queryable-v1',
                 'test_fixture_reconciled', 'test-suite', ?)
        """,
        (CLIENT_ID, NOW),
    )
    db.execute(
        """
        INSERT INTO v2_sections(
            id, v2_document_id, section_index, title, content,
            searchable_text, char_count, created_at
        ) VALUES('v2section_fixture', 'v2doc_fixture', 0, '合同测试', ?, ?, ?, ?)
        """,
        (SECRET_LOCAL_MODEL_TEXT, SECRET_LOCAL_MODEL_TEXT, len(SECRET_LOCAL_MODEL_TEXT), NOW),
    )
    db.execute(
        """
        INSERT INTO v2_chunks(
            id, v2_document_id, v2_section_id, chunk_index, section_label,
            content, searchable_text, char_count, created_at
        ) VALUES('v2chunk_fixture', 'v2doc_fixture', 'v2section_fixture', 0,
                 '合同测试', ?, ?, ?, ?)
        """,
        (SECRET_LOCAL_MODEL_TEXT, SECRET_LOCAL_MODEL_TEXT, len(SECRET_LOCAL_MODEL_TEXT), NOW),
    )
    db.execute(
        """
        INSERT INTO document_cards(
            id, knowledge_document_id, title, one_line_summary, summary_200,
            keywords_json, tags_json, entities_json, created_at, updated_at
        ) VALUES('card_fixture', 'kd_fixture', '撤销检索卡', ?, ?,
                 '[]', '[]', '[]', ?, ?)
        """,
        (SECRET_MASTER_TOKEN, SECRET_MASTER_TOKEN, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO document_chunks(
            id, knowledge_document_id, chunk_index, section_label, content,
            token_count, created_at
        ) VALUES('chunk_fixture', 'kd_fixture', 0, '合同测试', ?, 8, ?)
        """,
        (f"{SECRET_MASTER_TOKEN} {SECRET_LOCAL_MODEL_TEXT}", NOW),
    )
    db.execute(
        """
        INSERT INTO knowledge_surrogates(
            id, knowledge_document_id, client_id, source_type, title,
            folder_category, surrogate_md_path, overview_summary,
            retrieval_summary, document_role, core_questions_json,
            query_hints_json, distinct_findings_json, entities_json,
            time_markers_json, source_links_json, created_at, updated_at
        ) VALUES('surrogate_fixture', 'kd_fixture', ?, 'v2_instant',
                 '撤销检索资料', '客户原始资料', ?, ?, ?, 'evidence',
                 '[]', '[]', '[]', '[]', '[]', '[]', ?, ?)
        """,
        (
            CLIENT_ID,
            str(source_path),
            SECRET_MASTER_TOKEN,
            SECRET_MASTER_TOKEN,
            NOW,
            NOW,
        ),
    )
    db.execute(
        """
        INSERT INTO knowledge_master_index(
            id, client_id, surrogate_id, title, folder_category,
            document_role, retrieval_summary, searchable_text, source_path,
            surrogate_md_path, updated_at
        ) VALUES('master_fixture', ?, 'surrogate_fixture', '撤销检索资料',
                 '客户原始资料', 'evidence', ?, ?, ?, ?, ?)
        """,
        (
            CLIENT_ID,
            SECRET_MASTER_TOKEN,
            SECRET_MASTER_TOKEN,
            str(source_path),
            str(source_path),
            NOW,
        ),
    )


def test_revoked_document_activity_never_enters_task_ai_context(tmp_path: Path) -> None:
    """A revoked source invalidates its readable timeline projection immediately."""

    db = Database(tmp_path / "isolated-revoked-projection.db")
    _seed_document_activity(db)

    before = build_task_context_brief_material_pack(db, TASK_ID)
    assert SECRET_SUMMARY in {
        str(item.get("summary") or "")
        for item in before["eventLineActivities"]
    }

    db.execute(
        """
        UPDATE source_registry
           SET status='revoked', lifecycle_version=lifecycle_version + 1,
               updated_at=?
         WHERE source_id=?
        """,
        ("2026-07-20T12:05:00+00:00", SOURCE_ID),
    )

    after = build_task_context_brief_material_pack(db, TASK_ID)
    assert SECRET_SUMMARY not in {
        str(item.get("summary") or "")
        for item in after["eventLineActivities"]
    }


def test_verified_ai_derived_glossary_loses_authority_with_revoked_source(
    tmp_path: Path,
) -> None:
    """Verification does not silently replace the source authorization contract."""

    db = Database(tmp_path / "isolated-revoked-glossary.db")
    _seed_document_activity(db)
    db.execute(
        """
        INSERT INTO client_glossary(
            id, client_id, term, normalized_term, definition, aliases_json,
            category, created_at, updated_at
        ) VALUES('term_revoked_projection', ?, '年度预算', '年度预算', '', '[]',
                 '财务', ?, ?)
        """,
        (CLIENT_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO glossary_attributes(
            id, client_id, term_id, attribute_name, value_category, value_text,
            value_unit, scope, source_type, source_doc_id, source_evidence,
            confidence, verification_status, verified_by, verified_at,
            rejection_note, created_at, updated_at
        ) VALUES('attr_revoked_projection', ?, 'term_revoked_projection',
                 '预算金额', 'currency', ?, '元', '机构年度', 'ai_inferred',
                 'v2doc_fixture', '由待撤销文件抽取', 0.99, 'verified',
                 'fixture_user', ?, '', ?, ?)
        """,
        (CLIENT_ID, SECRET_GLOSSARY_VALUE, NOW, NOW, NOW),
    )

    before = build_verified_attributes_pack(db, CLIENT_ID)
    assert SECRET_GLOSSARY_VALUE in before

    db.execute(
        """
        UPDATE source_registry
           SET status='revoked', lifecycle_version=lifecycle_version + 1,
               updated_at=?
         WHERE source_id=?
        """,
        ("2026-07-20T12:05:00+00:00", SOURCE_ID),
    )

    after = build_verified_attributes_pack(db, CLIENT_ID)
    assert SECRET_GLOSSARY_VALUE not in after


def test_revoked_atomic_fact_activity_never_enters_task_ai_context(
    tmp_path: Path,
) -> None:
    """A stale activity must traverse atomic_fact -> source before being read."""

    db = Database(tmp_path / "isolated-revoked-atomic-activity.db")
    ensure_source_lifecycle_schema(db)
    _seed_document_activity(db)
    db.execute(
        "DELETE FROM event_line_activities WHERE id='activity_revoked_projection'"
    )
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, source_registry_id, evidence_text,
            status, created_at, updated_at
        ) VALUES('fact_revoked_projection', ?, '项目', '风险', '预算来源已失效',
                 '预算来源已失效', 0.95, 'v2doc_fixture', ?, '由待撤销文件抽取',
                 'active', ?, ?)
        """,
        (CLIENT_ID, SOURCE_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO event_line_activities(
            id, event_line_id, source_type, source_id, happened_at,
            actor_name, title, summary, metadata_json, is_key, created_at
        ) VALUES('activity_revoked_atomic_fact', ?, 'atomic_fact',
                 'fact_revoked_projection', ?, 'AI', '从事实生成的活动', ?,
                 '{}', 0, ?)
        """,
        (EVENT_LINE_ID, NOW, SECRET_ATOMIC_ACTIVITY, NOW),
    )

    before = build_task_context_brief_material_pack(db, TASK_ID)
    assert SECRET_ATOMIC_ACTIVITY in {
        str(item.get("summary") or "")
        for item in before["eventLineActivities"]
    }

    db.execute(
        """
        UPDATE source_registry
           SET status='revoked', lifecycle_version=lifecycle_version + 1,
               updated_at=?
         WHERE source_id=?
        """,
        ("2026-07-20T12:05:00+00:00", SOURCE_ID),
    )
    db.execute(
        """
        UPDATE atomic_facts
           SET status_before_source_revoke=status,
               status='source_revoked',
               source_revoked_by_command_id='fixture_revoke'
         WHERE id='fact_revoked_projection'
        """
    )

    after = build_task_context_brief_material_pack(db, TASK_ID)
    assert SECRET_ATOMIC_ACTIVITY not in {
        str(item.get("summary") or "")
        for item in after["eventLineActivities"]
    }


def test_revoked_document_never_reenters_ai_through_master_index(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The master/surrogate/chunk highway must obey the same source revocation."""

    db = Database(tmp_path / "isolated-revoked-master-index.db")
    ensure_source_lifecycle_schema(db)
    _seed_document_activity(db)
    monkeypatch.setattr(
        knowledge_base_module,
        "search_master_index_qdrant",
        lambda *args, **kwargs: {},
    )
    monkeypatch.setattr(
        knowledge_base_module,
        "search_raw_chunks_qdrant",
        lambda *args, **kwargs: {},
    )

    before = retrieve_knowledge_bundle(db, tmp_path, CLIENT_ID, SECRET_MASTER_TOKEN)
    assert SECRET_MASTER_TOKEN in before.context_text

    db.execute(
        """
        UPDATE source_registry
           SET status='revoked', lifecycle_version=lifecycle_version + 1,
               updated_at=?
         WHERE source_id=?
        """,
        ("2026-07-20T12:05:00+00:00", SOURCE_ID),
    )
    db.execute(
        """
        UPDATE documents
           SET lifecycle_status='revoked', is_searchable=0
         WHERE id='doc_fixture'
        """
    )
    db.execute(
        """
        UPDATE v2_documents
           SET lifecycle_status='revoked', is_searchable=0
         WHERE id='v2doc_fixture'
        """
    )

    after = retrieve_knowledge_bundle(db, tmp_path, CLIENT_ID, SECRET_MASTER_TOKEN)
    assert SECRET_MASTER_TOKEN not in after.context_text
    assert not after.citations


def test_revoked_document_local_model_task_is_neither_claimed_nor_loaded(
    tmp_path: Path,
) -> None:
    """Queued AI work must revalidate source authority before claim and load."""

    db = Database(tmp_path / "isolated-revoked-local-model-task.db")
    ensure_source_lifecycle_schema(db)
    _seed_document_activity(db)
    db.execute(
        """
        INSERT INTO local_model_tasks(
            id, sandbox_id, task_type, client_id, knowledge_document_id, status, priority,
            input_hash, payload_json, created_at, updated_at
        ) VALUES('local_task_revoked_fixture', ?, 'card_rewrite', ?, 'kd_fixture',
                 'queued', 100, 'revoked-input-hash', '{}', ?, ?)
        """,
        (DEFAULT_LOCAL_SANDBOX_ID, CLIENT_ID, NOW, NOW),
    )
    db.execute(
        """
        UPDATE source_registry
           SET status='revoked', lifecycle_version=lifecycle_version + 1,
               updated_at=?
         WHERE source_id=?
        """,
        ("2026-07-20T12:05:00+00:00", SOURCE_ID),
    )
    db.execute(
        """
        UPDATE documents
           SET lifecycle_status='revoked', is_searchable=0
         WHERE id='doc_fixture'
        """
    )
    db.execute(
        """
        UPDATE v2_documents
           SET lifecycle_status='revoked', is_searchable=0
         WHERE id='v2doc_fixture'
        """
    )

    claimed = _claim_next_task(
        db,
        "isolated-fixture-worker",
        DEFAULT_LOCAL_SANDBOX_ID,
    )
    try:
        loaded = _load_document_context(
            db,
            "kd_fixture",
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        )
    except RuntimeError:
        loaded = {}
    observed_violations = {
        "revoked_task_was_claimed": claimed is not None,
        "revoked_text_was_loaded": SECRET_LOCAL_MODEL_TEXT
        in str(loaded.get("markdown_content") or loaded.get("raw_text") or ""),
    }
    assert observed_violations == {
        "revoked_task_was_claimed": False,
        "revoked_text_was_loaded": False,
    }
