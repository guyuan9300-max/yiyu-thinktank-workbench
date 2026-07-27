from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.db import Database
from app.models import OrganizationNotebookSnapshot
from app.services.data_center_access import DataCenterAccessContext
from app.services.digital_asset_center import (
    _global_formal_memory_count,
    _weekly_formal_client_memory_count,
)
from app.services.local_memory import run_dream_cycle
from app.services.memory_foundation import (
    _sync_reference_scope_facts,
    extract_chat_facts_to_memory,
    get_client_notebook_response,
    read_authorized_client_memory_fact_rows,
    upsert_memory_fact,
)
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID, ensure_sandbox_registry
from app.services.source_registry_store import ensure_schema as ensure_source_registry_schema


NOW = "2026-07-21T00:00:00+00:00"


class _FactExtractingAi:
    def _qwen_generate(self, **_kwargs: object) -> dict[str, object]:
        return {
            "facts": [
                {
                    "fact_key": "服务点数量",
                    "fact_value": "项目已经有三十个服务点",
                    "confidence": 0.91,
                }
            ]
        }


def _db(path: Path) -> Database:
    db = Database(path)
    ensure_sandbox_registry(db)
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES('client_a', ?, '测试客户', '', '公益', '陪伴', '', '推进中', ?, ?)
        """,
        (DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW),
    )
    return db


def _register_cited_source(db: Database) -> str:
    ensure_source_registry_schema(db)
    source_id = "src_cited_project_ledger"
    db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, source_owner,
            client_id, org_id, sandbox_id, source_time, capture_time,
            visibility_scope, content_hash, version_id, raw_reference,
            status, created_at, updated_at
        ) VALUES(?, 'document', 'workspace_upload', 'audit_user',
                 'client_a', '', ?, ?, ?, 'client',
                 'sha256:test-ledger', 'v1', 'v2doc_a', 'active', ?, ?)
        """,
        (source_id, DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW, NOW, NOW),
    )
    return source_id


def _insert_legacy_assistant_fact(db: Database, *, source_id: str = "thread_a") -> str:
    """模拟升级前已经存在的助手结论；修复不得靠删除这些历史行通过。"""

    fact = upsert_memory_fact(
        db,
        scope_type="client",
        scope_id="client_a",
        fact_key="服务点数量",
        fact_value="项目已经有三十个服务点",
        source_type="chat_extraction",
        source_id=source_id,
        confidence=0.91,
    )
    return fact.id


def test_assistant_extraction_cannot_become_formal_memory_without_user_acceptance(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path / "assistant_candidate_gate.db")

    saved = extract_chat_facts_to_memory(
        db,
        _FactExtractingAi(),
        client_id="client_a",
        thread_id="thread_a",
        user_prompt="请根据资料判断项目目前有多少个服务点？",
        assistant_content="根据当前资料中的项目台账，我判断这个项目目前已经稳定运营三十个服务点，并且仍在持续扩展。",
        answer_mode="grounded_answer",
    )

    assert saved == []
    assert int(db.scalar("SELECT COUNT(*) FROM memory_facts") or 0) == 0


def test_chat_fact_has_one_scoped_authority_result_across_all_consumers(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path / "authority_split.db")
    legacy_fact_id = _insert_legacy_assistant_fact(db)

    authorized = read_authorized_client_memory_fact_rows(
        db,
        "client_a",
        DataCenterAccessContext(
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            organization_id="",
            role="organization_admin",
        ),
    )
    notebook = get_client_notebook_response(db, "client_a")

    authorized_ids = [str(row["id"]) for row in authorized]
    notebook_ids = [fact.id for fact in notebook.keyFacts]
    assert authorized_ids == notebook_ids
    assert legacy_fact_id not in authorized_ids
    assert legacy_fact_id not in notebook_ids


def test_revoked_citation_cannot_keep_assistant_conclusion_in_memory_background(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path / "revoked_citation.db")
    source_id = _register_cited_source(db)
    legacy_fact_id = _insert_legacy_assistant_fact(
        db,
        source_id=f"thread_a:{source_id}",
    )

    db.execute(
        "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
        ("2026-07-21T00:05:00+00:00", source_id),
    )
    notebook = get_client_notebook_response(db, "client_a")

    assert all(fact.sourceType != "chat_extraction" for fact in notebook.keyFacts)
    assert legacy_fact_id not in {fact.id for fact in notebook.keyFacts}
    assert db.fetchone("SELECT id FROM memory_facts WHERE id = ?", (legacy_fact_id,)) is not None


def test_formal_memory_rejects_empty_inactive_expired_and_ai_derived_rows(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path / "formal_eligibility.db")
    rows = (
        ("valid", "task", "task_valid", "active", None, None),
        ("empty_source_type", "", "source_empty_type", "active", None, None),
        ("empty_source_id", "task", "", "active", None, None),
        ("inactive", "task", "task_inactive", "inactive", None, None),
        ("future", "task", "task_future", "active", "2099-01-01T00:00:00+00:00", None),
        ("expired", "task", "task_expired", "active", None, "2000-01-01T00:00:00+00:00"),
        ("legacy_assistant", "chat_extraction", "thread_a", "active", None, None),
        ("dream", "dream_cycle", "weekly/2026-W30", "active", None, None),
    )
    for fact_key, source_type, source_id, lifecycle_status, valid_from, valid_to in rows:
        db.execute(
            """
            INSERT INTO memory_facts(
                id, scope_type, scope_id, sandbox_id, fact_key, fact_value,
                source_type, source_id, lifecycle_status, valid_from, valid_to, created_at, updated_at
            ) VALUES(?, 'client', 'client_a', ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
            """,
            (
                f"fact_{fact_key}",
                DEFAULT_LOCAL_SANDBOX_ID,
                fact_key,
                f"value:{fact_key}",
                source_type,
                source_id,
                lifecycle_status,
                valid_from,
                valid_to,
            ),
        )

    notebook = get_client_notebook_response(db, "client_a")
    notebook_ids = {fact.id for fact in notebook.keyFacts}
    assert notebook_ids == {"fact_valid"}
    assert _global_formal_memory_count(db, sandbox_id=DEFAULT_LOCAL_SANDBOX_ID) == 1
    assert _weekly_formal_client_memory_count(db, "client_a") == 1
    assert int(db.scalar("SELECT COUNT(*) FROM memory_facts") or 0) == len(rows)


def test_dream_cycle_keeps_ai_summary_out_of_formal_memory(tmp_path: Path) -> None:
    db = _db(tmp_path / "dream_cycle.db")
    weekly_dir = tmp_path / "runtime" / "memory" / "weekly"
    weekly_dir.mkdir(parents=True)
    weekly_dir.joinpath("2026-W30.md").write_text(
        "# 周复盘\n\n## 需要关注\n" + "• 这是由 AI 汇总但尚未由用户确认的风险判断。\n" * 5
        + "\n## 卡点汇总\n• 仍需要核对原始资料。\n\n## 下周提示\n• 先澄清再进入正式事实。\n",
        encoding="utf-8",
    )

    result = run_dream_cycle(tmp_path / "runtime", db=db)

    assert result["facts_synced"] == 0
    assert int(db.scalar("SELECT COUNT(*) FROM memory_facts WHERE source_type='dream_cycle'") or 0) == 0


@pytest.mark.xfail(
    strict=True,
    reason="P0: 人物/产品以显示名称充当身份，改名后旧身份仍保持 active",
)
def test_reference_rename_reuses_stable_identity_and_closes_old_projection(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path / "reference_rename.db")
    before = OrganizationNotebookSnapshot(
        id="notebook_client_a",
        clientId="client_a",
        keyPeople=["王主任"],
        updatedAt=NOW,
    )
    after = OrganizationNotebookSnapshot(
        id="notebook_client_a",
        clientId="client_a",
        keyPeople=["王晓明"],
        updatedAt=NOW,
    )

    _sync_reference_scope_facts(db, "client_a", before)
    _sync_reference_scope_facts(db, "client_a", after)

    rows = db.fetchall(
        """
        SELECT scope_id, lifecycle_status, evidence_refs_json
        FROM memory_facts
        WHERE scope_type = 'person'
        ORDER BY created_at, id
        """
    )
    active_rows = [
        row
        for row in rows
        if str(row["lifecycle_status"] or "active") == "active"
    ]
    assert len(active_rows) == 1
    evidence_refs = json.loads(str(active_rows[0]["evidence_refs_json"] or "[]"))
    assert any(str(item).startswith("entity:") for item in evidence_refs)
