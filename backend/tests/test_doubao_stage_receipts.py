from __future__ import annotations

import json
import time
from types import SimpleNamespace

from app.db import Database
from app.services.doubao_stage_receipts import (
    content_hash,
    record_doubao_stage_run,
)
from app.services.intelligence_query_strategy import generate_query_plan
from app.services.workspace_thread_memory import update_thread_context_after_answer


NOW = "2026-07-21T00:00:00+00:00"


class _ReadyAi:
    def get_health(self) -> SimpleNamespace:
        return SimpleNamespace(
            provider="doubao",
            model="doubao-test-model",
            fingerprint="snapshot-a",
            ready=True,
        )

    def _qwen_generate(self, *_args, **_kwargs) -> dict:
        return {
            "queries": [
                {
                    "query_text": "测试机构A 年度报告",
                    "mission_key": "",
                    "intent": "evaluation",
                    "priority": 90,
                    "source_priority": ["search_engine"],
                    "expected_signal": "年度进展",
                }
            ]
        }


def _seed_scope(db: Database) -> None:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, organization_name,
            created_at, updated_at
        ) VALUES('sbx-receipt', 'organization', '隔离回执测试', 'active',
                 'org-receipt', '隔离组织', ?, ?)
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES('client-receipt', 'sbx-receipt', '测试机构A', '', '', '', '',
                 'active', ?, ?)
        """,
        (NOW, NOW),
    )


def test_receipt_has_complete_contract_without_storing_prompt_or_output(tmp_path) -> None:
    db = Database(tmp_path / "receipt-contract.db")
    _seed_scope(db)
    secret_prompt = "不得持久化的完整指令"
    secret_output = "不得持久化的模型正文"

    run_id = record_doubao_stage_run(
        db,
        stage_id="DOU-03",
        prompt_version="fact-extractor-v9",
        template_version="atomic-fact-v2",
        ai_service=_ReadyAi(),
        client_id="client-receipt",
        project_ids=["project-b", "project-a"],
        person_ids=["person-a"],
        time_scope={"from": "2026-01-01", "to": "2026-06-30"},
        input_sources=[
            {
                "source_type": "document",
                "source_id": "doc-a",
                "source_version": "2",
                "lifecycle_version": "7",
                "content_hash": content_hash(secret_prompt),
            }
        ],
        output=secret_output,
        quality_gate_status="passed",
        quality_gate={"evidence_coverage": 1.0},
        write_action="insert_fact_candidates",
        write_status="committed",
        write_receipt={"fact_ids": ["fact-a"]},
        status="completed",
        started_monotonic=time.perf_counter(),
    )

    row = db.fetchone("SELECT * FROM doubao_stage_run_receipts WHERE run_id=?", (run_id,))
    assert row is not None
    assert row["stage_id"] == "DOU-03"
    assert row["provider"] == "doubao"
    assert row["model_name"] == "doubao-test-model"
    assert row["sandbox_id"] == "sbx-receipt"
    assert row["organization_id"] == "org-receipt"
    assert json.loads(row["project_scope_json"]) == ["project-a", "project-b"]
    assert row["output_hash"] == content_hash(secret_output)
    assert row["input_tokens"] is None
    assert row["cost_amount"] is None
    serialized = "|".join("" if value is None else str(value) for value in tuple(row))
    assert secret_prompt not in serialized
    assert secret_output not in serialized


def test_query_strategy_records_llm_and_fallback_paths(tmp_path) -> None:
    db = Database(tmp_path / "query-strategy.db")
    _seed_scope(db)

    llm_result = generate_query_plan(db, _ReadyAi(), client_id="client-receipt")
    fallback_result = generate_query_plan(
        db,
        _ReadyAi(),
        client_id="client-receipt",
        force_fallback=True,
    )

    assert llm_result["path"] == "hybrid"
    assert fallback_result["path"] == "fallback"
    rows = db.fetchall(
        "SELECT * FROM doubao_stage_run_receipts WHERE stage_id='DOU-07' ORDER BY created_at"
    )
    assert len(rows) == 2
    assert {row["status"] for row in rows} == {"completed", "fallback"}
    assert all(row["client_id"] == "client-receipt" for row in rows)
    assert all(row["input_manifest_hash"] for row in rows)
    assert json.loads(rows[0]["quality_gate_json"])["query_count"] > 0


def test_thread_memory_receipt_preserves_confirmation_boundary(tmp_path) -> None:
    db = Database(tmp_path / "thread-memory.db")
    _seed_scope(db)
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
        ("thread-a", "client-receipt", "隔离线程", NOW, NOW),
    )

    saved, path = update_thread_context_after_answer(
        db,
        ai_service=_ReadyAi(),
        client_id="client-receipt",
        thread_id="thread-a",
        prompt="继续分析这个项目",
        answer_content="AI 推断：应该扩大试点。",
        retrieval_summary={"answerUsedEvidenceIds": ["evidence-a"]},
        answer_mode="normal",
        timestamp=NOW,
        allow_model=False,
    )

    assert path == "fallback"
    assert saved.confirmedJudgments == []
    row = db.fetchone(
        "SELECT * FROM doubao_stage_run_receipts WHERE stage_id='DOU-11' ORDER BY created_at DESC LIMIT 1"
    )
    assert row is not None
    assert row["write_action"] == "upsert_thread_memory_pack"
    assert row["write_status"] == "committed"
    assert row["status"] == "fallback"
    gate = json.loads(row["quality_gate_json"])
    assert gate["model_cannot_mint_confirmation"] is True
    assert gate["evidence_anchor_count"] == 1
