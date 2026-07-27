from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.db import Database
from app.services.chat_message_reverse_ingester import (
    ChatReverseIngestError,
    ingest_chat_message,
)
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID, ensure_sandbox_registry
from app.services.source_envelope import SourceEnvelopeError


NOW = "2026-07-20T00:00:00+00:00"
USER_ID = "user_chat_gate"


def _db(path: Path) -> Database:
    db = Database(path)
    ensure_sandbox_registry(db)
    return db


def _client(db: Database, client_id: str) -> None:
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES(?, ?, ?, '', '公益', '陪伴', '', '推进中', ?, ?)
        """,
        (client_id, DEFAULT_LOCAL_SANDBOX_ID, f"测试客户 {client_id}", NOW, NOW),
    )


def _message(
    db: Database,
    *,
    client_id: str,
    message_id: str,
    content: str,
    role: str = "user",
) -> None:
    thread_id = f"thread_{message_id}"
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
        (thread_id, client_id, "聊天反向沉淀闸门", NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO chat_messages(
            id, thread_id, role, content, evidence_json, status, created_at
        ) VALUES(?, ?, ?, ?, '[]', 'success', ?)
        """,
        (message_id, thread_id, role, content, NOW),
    )


def _count(db: Database, table: str, *, message_id: str | None = None) -> int:
    allowed = {
        "atomic_facts", "memory_facts", "clarification_records",
        "commitments", "risk_signals", "source_registry",
    }
    assert table in allowed
    if table == "source_registry" and message_id:
        return int(
            db.scalar(
                "SELECT COUNT(*) FROM source_registry WHERE raw_reference = ?",
                (message_id,),
            )
            or 0
        )
    return int(db.scalar(f"SELECT COUNT(*) FROM {table}") or 0)


def _force_registration_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(*_args, **_kwargs):
        raise RuntimeError("injected source registry outage")

    monkeypatch.setattr("app.services.source_registry_store.register_source", _raise)


def test_static_gate_forbids_chat_extraction_from_writing_atomic_facts() -> None:
    source_path = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "services"
        / "chat_message_reverse_ingester.py"
    )
    source = source_path.read_text(encoding="utf-8")

    assert "INSERT INTO atomic_facts" not in source
    assert "_write_simple_atomic_fact" not in source
    assert '"promotion_policy": "user_confirmation_required"' in source


@pytest.mark.parametrize(
    ("content", "expected_intent"),
    [
        ("项目目前共有30个服务点", "factual_assertion"),
        ("我觉得这个项目应该不急于扩张", "judgment"),
        ("纠正一下，项目目前共有31个服务点", "correction"),
    ],
)
def test_fact_like_user_messages_only_queue_pending_candidates(
    tmp_path: Path,
    content: str,
    expected_intent: str,
) -> None:
    db = _db(tmp_path / f"{expected_intent}.db")
    _client(db, "client_a")
    message_id = f"msg_{expected_intent}"
    _message(db, client_id="client_a", message_id=message_id, content=content)

    classified, action = ingest_chat_message(
        db,
        client_id="client_a",
        message_id=message_id,
        content=content,
        user_id=USER_ID,
    )

    assert classified.intent == expected_intent
    assert action["written_fact_ids"] == []
    assert action["candidate_status"] == "pending"
    assert action["promotion_policy"] == "user_confirmation_required"
    assert _count(db, "atomic_facts") == 0
    assert _count(db, "memory_facts") == 0
    assert _count(db, "clarification_records") == 1
    assert _count(db, "source_registry", message_id=message_id) == 1
    record = db.fetchone(
        "SELECT status, producer_context_json FROM clarification_records WHERE id = ?",
        (action["candidate_clarification_id"],),
    )
    assert record is not None and record["status"] == "pending"
    context = json.loads(record["producer_context_json"])
    assert context["source_registry_id"] == action["source_registry_id"]
    assert context["promotion_policy"] == "user_confirmation_required"


def test_assistant_answer_cannot_be_reingested_as_user_authority(tmp_path: Path) -> None:
    db = _db(tmp_path / "assistant.db")
    _client(db, "client_a")
    content = "AI回答：项目目前共有30个服务点"
    _message(
        db,
        client_id="client_a",
        message_id="msg_assistant",
        content=content,
        role="assistant",
    )

    with pytest.raises(ChatReverseIngestError, match="not a user message"):
        ingest_chat_message(
            db,
            client_id="client_a",
            message_id="msg_assistant",
            content=content,
            user_id=USER_ID,
        )

    assert _count(db, "atomic_facts") == 0
    assert _count(db, "memory_facts") == 0
    assert _count(db, "clarification_records") == 0
    assert _count(db, "source_registry", message_id="msg_assistant") == 0


@pytest.mark.parametrize(
    ("content", "side_effect_table"),
    [
        ("项目目前共有30个服务点", "clarification_records"),
        ("我会在下周完成项目复盘材料", "commitments"),
        ("我担心服务质量可能出问题", "risk_signals"),
    ],
)
def test_source_registration_failure_has_zero_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: str,
    side_effect_table: str,
) -> None:
    db = _db(tmp_path / f"failure_{side_effect_table}.db")
    _client(db, "client_a")
    message_id = f"msg_failure_{side_effect_table}"
    _message(db, client_id="client_a", message_id=message_id, content=content)
    _force_registration_failure(monkeypatch)

    with pytest.raises(SourceEnvelopeError):
        ingest_chat_message(
            db,
            client_id="client_a",
            message_id=message_id,
            content=content,
            user_id=USER_ID,
        )

    assert _count(db, side_effect_table) == 0
    assert _count(db, "atomic_facts") == 0
    assert _count(db, "memory_facts") == 0
    assert _count(db, "source_registry", message_id=message_id) == 0


def test_candidate_failure_rolls_back_its_source_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path / "candidate_rollback.db")
    _client(db, "client_a")
    content = "项目目前共有30个服务点"
    message_id = "msg_candidate_rollback"
    _message(db, client_id="client_a", message_id=message_id, content=content)

    def _raise(*_args, **_kwargs):
        raise RuntimeError("injected candidate write failure")

    monkeypatch.setattr(
        "app.services.chat_message_reverse_ingester.create_system_clarification_record",
        _raise,
    )
    with pytest.raises(RuntimeError, match="candidate write failure"):
        ingest_chat_message(
            db,
            client_id="client_a",
            message_id=message_id,
            content=content,
            user_id=USER_ID,
        )

    assert _count(db, "clarification_records") == 0
    assert _count(db, "source_registry", message_id=message_id) == 0


def test_cross_client_and_revoked_workspace_fail_before_any_write(tmp_path: Path) -> None:
    db = _db(tmp_path / "scope.db")
    _client(db, "client_a")
    _client(db, "client_b")
    content = "项目目前共有30个服务点"
    _message(db, client_id="client_a", message_id="msg_scope", content=content)

    with pytest.raises(ChatReverseIngestError, match="another client"):
        ingest_chat_message(
            db,
            client_id="client_b",
            message_id="msg_scope",
            content=content,
            user_id=USER_ID,
        )
    assert _count(db, "clarification_records") == 0
    assert _count(db, "source_registry", message_id="msg_scope") == 0

    db.execute(
        "UPDATE sandboxes SET status = 'archived' WHERE id = ?",
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )
    with pytest.raises(ChatReverseIngestError, match="missing or revoked"):
        ingest_chat_message(
            db,
            client_id="client_a",
            message_id="msg_scope",
            content=content,
            user_id=USER_ID,
        )
    assert _count(db, "clarification_records") == 0
    assert _count(db, "source_registry", message_id="msg_scope") == 0


def test_pending_candidate_is_idempotent_across_restart_and_revocation(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "candidate_restart.db"
    db = _db(db_path)
    _client(db, "client_a")
    content = "项目目前共有30个服务点"
    message_id = "msg_candidate_restart"
    _message(db, client_id="client_a", message_id=message_id, content=content)

    _, first = ingest_chat_message(
        db, client_id="client_a", message_id=message_id, content=content, user_id=USER_ID
    )
    _, second = ingest_chat_message(
        db, client_id="client_a", message_id=message_id, content=content, user_id=USER_ID
    )
    assert second["candidate_clarification_id"] == first["candidate_clarification_id"]
    assert second["source_registry_id"] == first["source_registry_id"]
    assert _count(db, "clarification_records") == 1
    assert _count(db, "source_registry", message_id=message_id) == 1
    assert _count(db, "atomic_facts") == _count(db, "memory_facts") == 0
    db.conn.close()

    restarted = _db(db_path)
    _, after_restart = ingest_chat_message(
        restarted,
        client_id="client_a",
        message_id=message_id,
        content=content,
        user_id=USER_ID,
    )
    assert after_restart["candidate_clarification_id"] == first["candidate_clarification_id"]
    assert _count(restarted, "clarification_records") == 1
    assert _count(restarted, "source_registry", message_id=message_id) == 1
    assert _count(restarted, "atomic_facts") == _count(restarted, "memory_facts") == 0

    restarted.execute(
        "UPDATE source_registry SET status = 'revoked' WHERE source_id = ?",
        (first["source_registry_id"],),
    )
    with pytest.raises(ChatReverseIngestError, match="revoked"):
        ingest_chat_message(
            restarted,
            client_id="client_a",
            message_id=message_id,
            content=content,
            user_id=USER_ID,
        )
    assert _count(restarted, "clarification_records") == 1
    assert _count(restarted, "source_registry", message_id=message_id) == 1
    assert _count(restarted, "atomic_facts") == _count(restarted, "memory_facts") == 0


@pytest.mark.parametrize(
    ("content", "table", "action_key"),
    [
        ("我会在下周完成项目复盘材料", "commitments", "commitment_id"),
        ("我担心服务质量可能出问题", "risk_signals", "risk_id"),
    ],
)
def test_commitment_and_risk_are_source_bound_idempotent_and_revocation_closed(
    tmp_path: Path,
    content: str,
    table: str,
    action_key: str,
) -> None:
    db_path = tmp_path / f"{table}_restart.db"
    db = _db(db_path)
    _client(db, "client_a")
    message_id = f"msg_{table}_restart"
    _message(db, client_id="client_a", message_id=message_id, content=content)

    _, first = ingest_chat_message(
        db, client_id="client_a", message_id=message_id, content=content, user_id=USER_ID
    )
    _, second = ingest_chat_message(
        db, client_id="client_a", message_id=message_id, content=content, user_id=USER_ID
    )
    assert second[action_key] == first[action_key]
    assert second["source_registry_id"] == first["source_registry_id"]
    assert _count(db, table) == 1
    assert _count(db, "source_registry", message_id=message_id) == 1
    linked = db.fetchone(
        f"""
        SELECT b.source_type, b.source_id, sr.source_id AS receipt_id, sr.status
          FROM {table} b
          JOIN source_registry sr ON sr.raw_reference = b.source_id
         WHERE b.id = ? AND sr.source_id = ?
        """,
        (first[action_key], first["source_registry_id"]),
    )
    assert linked is not None
    assert linked["source_type"] == "chat_message"
    assert linked["source_id"] == message_id
    assert linked["status"] == "active"
    db.conn.close()

    restarted = _db(db_path)
    _, after_restart = ingest_chat_message(
        restarted,
        client_id="client_a",
        message_id=message_id,
        content=content,
        user_id=USER_ID,
    )
    assert after_restart[action_key] == first[action_key]
    assert _count(restarted, table) == 1
    assert _count(restarted, "source_registry", message_id=message_id) == 1

    restarted.execute(
        "UPDATE source_registry SET status = 'revoked' WHERE source_id = ?",
        (first["source_registry_id"],),
    )
    with pytest.raises(ChatReverseIngestError, match="no active source receipt"):
        ingest_chat_message(
            restarted,
            client_id="client_a",
            message_id=message_id,
            content=content,
            user_id=USER_ID,
        )
    assert _count(restarted, table) == 1
    assert _count(restarted, "source_registry", message_id=message_id) == 1
