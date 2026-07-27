from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.db import Database
from app.services.document_llm_extractor import DocumentLLMExtractor
from app.services.ingest_pipeline import IngestPipeline
from tests.test_import_batch_derivation import NOW, _register, _seed_batch


def _extractor(db: Database) -> DocumentLLMExtractor:
    return DocumentLLMExtractor(
        db,
        None,
        ingest_pipeline=IngestPipeline(
            db,
            ai=None,
            v25_auto_derive=False,
            v25_auto_conflict=False,
        ),
    )


def test_dou03_records_stable_scope_and_defers_missing_required_axis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "dou03-scope.db")
    _seed_batch(db, document_count=1)
    _register(db)
    db.execute(
        """
        INSERT INTO project_modules(
            id, client_id, name, alias, goal, description,
            deliverables_json, keywords_json, created_at, updated_at
        ) VALUES(?, ?, ?, ?, '', '', '[]', '[]', ?, ?)
        """,
        ("project-heart", "client-a", "心桥计划", "心桥", NOW, NOW),
    )
    extractor = _extractor(db)
    monkeypatch.setattr(
        extractor,
        "_call_llm",
        lambda **_kwargs: {
            "extracted_facts": [
                {
                    "subject_text": "心桥计划",
                    "attribute": "阶段判断",
                    "value_text": "需要先完成教师培训",
                    "content_role": "quote",
                    "evidence_text": "张真说，心桥计划需要先完成教师培训。",
                    "speaker_person_id": "张真",
                    "project_reference": "心桥计划",
                    "project_scope_required": True,
                    "confidence": 0.82,
                },
                {
                    "subject_text": "心桥计划",
                    "attribute": "下一步",
                    "value_text": "启动试点",
                    "content_role": "plan",
                    "evidence_text": "下一步启动试点。",
                    "project_reference": "心桥计划",
                    "project_scope_required": True,
                    "confidence": 0.78,
                },
                {
                    "subject_text": "示例仁慈基金会",
                    "attribute": "对外提交",
                    "value_text": "完成阶段报告",
                    "content_role": "commitment",
                    "evidence_text": "张真承诺在 7 月 30 日前完成阶段报告。",
                    "speaker_person_id": "张真",
                    "time_anchor": "2026-07-30",
                    "confidence": 0.86,
                },
            ],
            "skipped_general_count": 0,
            "extraction_summary": "一条可写，一条待澄清时间",
        },
    )

    result = extractor.extract_from_document(
        v2_document_id="v2doc-1",
        ai_session_id="dou03-scope-test",
        client_id_override="client-a",
        authoritative_source_registry_id="source-1",
        authoritative_source_lifecycle_version=1,
        authoritative_source_content_hash="source-content-1",
        authority_write_guard=lambda: None,
    )

    assert result.facts_written == 2
    assert result.facts_deferred_clarification == 1
    assert result.scope_quality["clarification_counts"]["missing_time"] == 1
    facts = db.fetchall(
        "SELECT verification_status, content_role, speaker_entity_id FROM atomic_facts"
    )
    assert {fact["content_role"] for fact in facts} == {"quote", "commitment"}
    assert all(fact["verification_status"] == "unverified" for fact in facts)
    assert all(str(fact["speaker_entity_id"] or "") for fact in facts)

    receipt = db.fetchone(
        "SELECT * FROM doubao_stage_run_receipts "
        "WHERE stage_id='DOU-03-factual-extraction' ORDER BY created_at DESC LIMIT 1"
    )
    assert receipt is not None
    assert receipt["status"] == "partial"
    assert receipt["quality_gate_status"] == "clarification_needed"
    assert json.loads(receipt["project_scope_json"]) == ["project-heart"]
    person_ids = json.loads(receipt["person_scope_json"])
    assert len(person_ids) == 1
    sources = json.loads(receipt["input_sources_json"])
    assert sources == [
        {
            "content_hash": "source-content-1",
            "lifecycle_version": "1",
            "source_id": "source-1",
            "source_type": "authoritative_document",
            "source_version": "1",
        }
    ]
    quality = json.loads(receipt["quality_gate_json"])
    assert quality["confirmed_fact_count"] == 0
    assert quality["candidate_commitment_count"] == 1
    assert quality["business_commitment_write_count"] == 0
    assert quality["transactional_receipt"] is True
    db.conn.close()


def test_dou03_missing_source_version_rolls_back_candidate_fact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "dou03-missing-source-version.db")
    _seed_batch(db, document_count=1)
    db.execute("UPDATE v2_documents SET content_hash='' WHERE id='v2doc-1'")
    extractor = _extractor(db)
    monkeypatch.setattr(
        extractor,
        "_call_llm",
        lambda **_kwargs: {
            "extracted_facts": [
                {
                    "subject_text": "示例仁慈基金会",
                    "attribute": "机构性质",
                    "value_text": "公益基金会",
                    "content_role": "fact",
                    "evidence_text": "示例仁慈基金会是一家公益基金会。",
                    "confidence": 0.9,
                }
            ],
            "skipped_general_count": 0,
            "extraction_summary": "一条候选事实",
        },
    )

    result = extractor.extract_from_document(
        v2_document_id="v2doc-1",
        ai_session_id="dou03-no-source-version",
        client_id_override="client-a",
    )

    assert result.facts_written == 0
    assert result.fact_ids == []
    assert db.scalar("SELECT COUNT(1) FROM atomic_facts") == 0
    receipt = db.fetchone(
        "SELECT status, quality_gate_status, write_status "
        "FROM doubao_stage_run_receipts "
        "WHERE stage_id='DOU-03-factual-extraction' ORDER BY created_at DESC LIMIT 1"
    )
    assert receipt is not None
    assert receipt["status"] == "failed"
    assert receipt["quality_gate_status"] == "failed"
    assert receipt["write_status"] == "rolled_back"
    db.conn.close()
