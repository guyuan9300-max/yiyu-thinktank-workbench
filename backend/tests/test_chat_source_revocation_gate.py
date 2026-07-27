from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.db import Database
from app.models import ClarificationAnswerPayload
from app.services.chat_message_reverse_ingester import ingest_chat_message
from app.services.company_brain_context_builder import build_company_brain_context
from app.services.memory_foundation import answer_clarification_record
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID, ensure_sandbox_registry


NOW = "2026-07-20T00:00:00+00:00"
USER_ID = "chat_source_gate_user"


def _db(path: Path) -> Database:
    db = Database(path)
    ensure_sandbox_registry(db)
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES('client_gate', ?, '来源闸门客户', '', '公益', '陪伴', '', '推进中', ?, ?)
        """,
        (DEFAULT_LOCAL_SANDBOX_ID, NOW, NOW),
    )
    return db


def _message(db: Database, *, message_id: str, content: str) -> None:
    thread_id = f"thread_{message_id}"
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, 'client_gate', '来源闸门', ?, ?)",
        (thread_id, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO chat_messages(id, thread_id, role, content, evidence_json, status, created_at)
        VALUES(?, ?, 'user', ?, '[]', 'success', ?)
        """,
        (message_id, thread_id, content, NOW),
    )


@pytest.mark.parametrize(
    ("content", "field"),
    [
        ("我会在下周完成项目复盘材料", "commitments"),
        ("我担心服务质量可能出问题", "risks"),
    ],
)
def test_revoked_chat_business_projection_is_not_ai_context(
    tmp_path: Path, content: str, field: str
) -> None:
    db = _db(tmp_path / f"revoked_{field}.db")
    message_id = f"msg_{field}"
    _message(db, message_id=message_id, content=content)
    _, action = ingest_chat_message(
        db,
        client_id="client_gate",
        message_id=message_id,
        content=content,
        user_id=USER_ID,
    )
    assert getattr(
        build_company_brain_context(
            db, client_id="client_gate", include={field: True}
        ),
        field,
    )

    db.execute(
        "UPDATE source_registry SET status = 'revoked' WHERE source_id = ?",
        (action["source_registry_id"],),
    )
    assert getattr(
        build_company_brain_context(
            db, client_id="client_gate", include={field: True}
        ),
        field,
    ) == []


def test_legacy_non_chat_business_projection_remains_readable(tmp_path: Path) -> None:
    db = _db(tmp_path / "legacy_compatibility.db")
    db.execute(
        """
        INSERT INTO commitments(
            id, client_id, committer, recipient, commitment_type, content, deadline,
            status, related_term_ids_json, source_type, source_id, fulfilled_at,
            created_at, updated_at
        ) VALUES('legacy_commitment', 'client_gate', '顾问', '客户', 'delivery',
                 '旧版人工承诺', NULL, 'pending', '[]', 'legacy_manual', '', NULL, ?, ?)
        """,
        (NOW, NOW),
    )
    pack = build_company_brain_context(
        db, client_id="client_gate", include={"commitments": True}
    )
    assert [row["id"] for row in pack.commitments] == ["legacy_commitment"]


def test_revoked_chat_candidate_cannot_promote(tmp_path: Path) -> None:
    db = _db(tmp_path / "candidate_promotion.db")
    content = "项目目前共有30个服务点"
    _message(db, message_id="msg_fact", content=content)
    _, action = ingest_chat_message(
        db,
        client_id="client_gate",
        message_id="msg_fact",
        content=content,
        user_id=USER_ID,
    )
    db.execute(
        "UPDATE source_registry SET status = 'revoked' WHERE source_id = ?",
        (action["source_registry_id"],),
    )
    with pytest.raises(ValueError, match="source|revoked"):
        answer_clarification_record(
            db,
            action["candidate_clarification_id"],
            ClarificationAnswerPayload(answer="确认属实"),
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            organization_id="",
            actor_id=USER_ID,
            authorized_write_targets=["client:client_gate"],
            expected_record_version=1,
        )
    assert int(db.scalar("SELECT COUNT(*) FROM memory_facts") or 0) == 0


def test_uncertain_commitment_reuses_one_record_across_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "uncertain_restart.db"
    content = "我会在下周完成项目复盘材料，但具体日期不确定，需要核实"
    message_id = "msg_uncertain_commitment"
    db = _db(db_path)
    _message(db, message_id=message_id, content=content)
    first = ingest_chat_message(
        db, client_id="client_gate", message_id=message_id, content=content, user_id=USER_ID
    )[1]["clarification_id"]
    second = ingest_chat_message(
        db, client_id="client_gate", message_id=message_id, content=content, user_id=USER_ID
    )[1]["clarification_id"]
    db.conn.close()

    restarted = Database(db_path)
    ensure_sandbox_registry(restarted)
    third = ingest_chat_message(
        restarted,
        client_id="client_gate",
        message_id=message_id,
        content=content,
        user_id=USER_ID,
    )[1]["clarification_id"]
    assert first == second == third
    assert int(
        restarted.scalar(
            """
            SELECT COUNT(*) FROM clarification_records
             WHERE scope_type = 'client' AND scope_id = 'client_gate'
               AND slot_key = 'chat_uncertainty/msg_unce'
            """
        )
        or 0
    ) == 1


def test_uncertain_commitment_prefix_collision_does_not_merge_messages(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path / "prefix_collision.db")
    messages = [
        ("msg_same_alpha", "我会在下周完成甲项目复盘，但具体日期不确定"),
        ("msg_same_beta", "我会在下周完成乙项目复盘，但具体日期不确定"),
    ]
    clarification_ids: list[str] = []
    for message_id, content in messages:
        _message(db, message_id=message_id, content=content)
        action = ingest_chat_message(
            db,
            client_id="client_gate",
            message_id=message_id,
            content=content,
            user_id=USER_ID,
        )[1]
        clarification_ids.append(action["clarification_id"])

    assert len(set(clarification_ids)) == 2
    rows = db.fetchall(
        """
        SELECT producer_context_json FROM clarification_records
         WHERE scope_type = 'client' AND scope_id = 'client_gate'
           AND slot_key = 'chat_uncertainty/msg_same'
        """
    )
    assert len(rows) == 2
    recorded_message_ids = {
        str(json.loads(str(row["producer_context_json"]))["message_id"])
        for row in rows
    }
    assert recorded_message_ids == {message_id for message_id, _ in messages}
