from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db import Database
from app.models import ClarificationAnswerPayload
from app.services.chat_message_reverse_ingester import ingest_chat_message
from app.services.company_brain_context_builder import build_company_brain_context
from app.services.memory_foundation import (
    answer_clarification_record,
    get_client_notebook_response,
    refresh_organization_notebook_snapshot,
)
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID, ensure_sandbox_registry
from app.services.workspace_data_center_adapter import build_strategic_pack
from app.models import AiStructuredResponse, ChatMessageRecord, EvidenceItem


NOW = "2026-07-20T00:00:00+00:00"
USER_ID = "opposition_chat_user"


def _db(path: Path) -> Database:
    db = Database(path)
    ensure_sandbox_registry(db)
    return db


def _client(db: Database, client_id: str = "client_a") -> None:
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES(?, ?, ?, '', '公益', '陪伴', '', '推进中', ?, ?)
        """,
        (client_id, DEFAULT_LOCAL_SANDBOX_ID, f"测试客户 {client_id}", NOW, NOW),
    )


def _message(db: Database, *, message_id: str, content: str) -> None:
    thread_id = f"thread_{message_id}"
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, 'client_a', ?, ?, ?)",
        (thread_id, "反对审查", NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO chat_messages(id, thread_id, role, content, evidence_json, status, created_at)
        VALUES(?, ?, 'user', ?, '[]', 'success', ?)
        """,
        (message_id, thread_id, content, NOW),
    )


@pytest.mark.parametrize(
    ("content", "context_field"),
    [
        ("我会在下周完成项目复盘材料", "commitments"),
        ("我担心服务质量可能出问题", "risks"),
    ],
)
def test_revoked_chat_source_removes_business_projection_from_ai_context(
    tmp_path: Path,
    content: str,
    context_field: str,
) -> None:
    db = _db(tmp_path / f"revoked_{context_field}.db")
    _client(db)
    message_id = f"msg_revoked_{context_field}"
    _message(db, message_id=message_id, content=content)

    _, action = ingest_chat_message(
        db,
        client_id="client_a",
        message_id=message_id,
        content=content,
        user_id=USER_ID,
    )
    before = build_company_brain_context(
        db,
        client_id="client_a",
        include={context_field: True},
    )
    assert getattr(before, context_field)

    db.execute(
        "UPDATE source_registry SET status = 'revoked' WHERE source_id = ?",
        (action["source_registry_id"],),
    )
    after = build_company_brain_context(
        db,
        client_id="client_a",
        include={context_field: True},
    )
    assert getattr(after, context_field) == []


def test_revoked_candidate_cannot_be_answered_into_formal_memory(tmp_path: Path) -> None:
    db = _db(tmp_path / "revoked_candidate_answer.db")
    _client(db)
    content = "项目目前共有30个服务点"
    message_id = "msg_revoked_candidate_answer"
    _message(db, message_id=message_id, content=content)

    _, action = ingest_chat_message(
        db,
        client_id="client_a",
        message_id=message_id,
        content=content,
        user_id=USER_ID,
    )
    db.execute(
        "UPDATE source_registry SET status = 'revoked' WHERE source_id = ?",
        (action["source_registry_id"],),
    )

    with pytest.raises(ValueError, match="revoked|source"):
        answer_clarification_record(
            db,
            action["candidate_clarification_id"],
            ClarificationAnswerPayload(answer="确认属实"),
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            organization_id="",
            actor_id=USER_ID,
            authorized_write_targets=["client:client_a"],
            expected_record_version=1,
        )
    assert int(db.scalar("SELECT COUNT(*) FROM memory_facts") or 0) == 0


def test_confirm_phrase_promotes_original_candidate_not_the_phrase(tmp_path: Path) -> None:
    db = _db(tmp_path / "candidate_confirm.db")
    _client(db)
    content = "纠正一下，项目目前共有31个服务点"
    _message(db, message_id="msg_candidate_confirm", content=content)
    _, action = ingest_chat_message(
        db,
        client_id="client_a",
        message_id="msg_candidate_confirm",
        content=content,
        user_id=USER_ID,
    )

    record = answer_clarification_record(
        db,
        action["candidate_clarification_id"],
        ClarificationAnswerPayload(answer="确认属实"),
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        actor_id=USER_ID,
        authorized_write_targets=["client:client_a"],
        expected_record_version=1,
    )

    assert record.status == "answered"
    assert record.answerText == content
    fact_row = db.fetchone("SELECT fact_value FROM memory_facts")
    assert fact_row is not None and fact_row["fact_value"] == content

    refresh_organization_notebook_snapshot(db, "client_a")
    notebook = get_client_notebook_response(db, "client_a").organizationNotebookSnapshot
    assert notebook is not None and content in notebook.recentFacts
    workspace = SimpleNamespace(
        client=SimpleNamespace(
            name="测试客户",
            alias="",
            type="陪伴",
            stage="推进中",
            intro="",
            lastActivityAt="",
        ),
        notebookSummary=notebook,
        dnaModules=[],
        latestJudgments=[],
        projectModules=[],
        projectFlows=[],
        documents=[],
        recentMessages=[],
    )
    assert content in build_strategic_pack(workspace)


def test_unadopted_assistant_answer_never_becomes_strategic_source() -> None:
    stale_value = "撤销来源中的预算上限47万元，负责人林舟"
    workspace = SimpleNamespace(
        client=SimpleNamespace(
            name="测试客户",
            alias="",
            type="陪伴",
            stage="推进中",
            intro="",
            lastActivityAt="",
        ),
        notebookSummary=None,
        dnaModules=[],
        latestJudgments=[],
        projectModules=[],
        projectFlows=[],
        documents=[],
        recentMessages=[
            ChatMessageRecord(
                id="msg_unadopted_answer",
                threadId="thread_unadopted_answer",
                role="assistant",
                content=stale_value,
                createdAt=NOW,
                status="success",
                answerMode="grounded_answer",
                evidenceStatus="sufficient",
                structuredData=AiStructuredResponse(
                    content=stale_value,
                    judgment=stale_value,
                    analysis=stale_value,
                    actions="",
                    timeline="",
                ),
                evidence=[
                    EvidenceItem(
                        id="bundle_stale",
                        title="已经撤销的资料.md",
                        sourceType="knowledge_chunk",
                        excerpt=stale_value,
                        documentId="doc_revoked",
                    )
                ],
            )
        ],
    )

    assert stale_value not in build_strategic_pack(workspace)


def test_dismiss_candidate_resolves_without_writing_memory(tmp_path: Path) -> None:
    db = _db(tmp_path / "candidate_dismiss.db")
    _client(db)
    content = "项目目前共30个服务点"
    _message(db, message_id="msg_candidate_dismiss", content=content)
    _, action = ingest_chat_message(
        db,
        client_id="client_a",
        message_id="msg_candidate_dismiss",
        content=content,
        user_id=USER_ID,
    )

    record = answer_clarification_record(
        db,
        action["candidate_clarification_id"],
        ClarificationAnswerPayload(decision="dismiss"),
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        actor_id=USER_ID,
        authorized_write_targets=["client:client_a"],
        expected_record_version=1,
    )

    assert record.status == "dismissed"
    assert record.resolvedFactIds == []
    assert int(db.scalar("SELECT COUNT(*) FROM memory_facts") or 0) == 0


def test_uncertain_commitment_clarification_is_restart_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "uncertain_commitment_restart.db"
    db = _db(db_path)
    _client(db)
    content = "我会在下周完成项目复盘材料，但具体日期不确定，需要核实"
    message_id = "msg_uncertain_commitment"
    _message(db, message_id=message_id, content=content)

    ingest_chat_message(
        db, client_id="client_a", message_id=message_id, content=content, user_id=USER_ID
    )
    ingest_chat_message(
        db, client_id="client_a", message_id=message_id, content=content, user_id=USER_ID
    )
    db.conn.close()

    restarted = _db(db_path)
    ingest_chat_message(
        restarted,
        client_id="client_a",
        message_id=message_id,
        content=content,
        user_id=USER_ID,
    )
    assert int(
        restarted.scalar(
            """
            SELECT COUNT(*) FROM clarification_records
             WHERE scope_type = 'client' AND scope_id = 'client_a'
               AND slot_key = 'chat_uncertainty/msg_unce'
            """
        )
        or 0
    ) == 1
