"""工作台无文档回答的反绕行合同。

“没有文档”不等于“没有输入”。正常轻量回答必须绑定用户问题版本；真正的模型失败
通知可以使用空回执，但永远不能被伪装成可派生业务回答。全部用例只使用临时数据库。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import to_json
from app.main import create_app
from app.services.derived_projection_access import (
    CHAT_MESSAGE,
    ENTITY_GROUNDED_PURPOSE,
    FAILURE_NOTICE_PURPOSE,
    ProjectionDependency,
    SOURCE_FREE_PURPOSE,
    authorize_derived_projection,
    chat_message_projection_dependency,
    replace_projection_dependencies_in_transaction,
    resolve_projection_entity_dependencies,
)
from app.services.data_center_search import _to_evidence_item
from app.services.workspace_answer_source_authority import (
    SOURCE_EVIDENCE_INVALIDATED,
    workspace_answer_message_source_failure,
)
from app.services.workspace_answer_safety import resolve_workspace_answer_usability


NOW = "2026-07-21T00:00:00Z"


def _seed_messages(tmp_path: Path, *, answer_mode: str) -> tuple[TestClient, dict[str, str]]:
    client = TestClient(create_app(tmp_path / "data"))
    client.__enter__()
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "无文档回答权威测试",
            "alias": "",
            "domain": "测试",
            "type": "内部",
            "intro": "验证空回执不能绕行",
            "stage": "active",
        },
    )
    assert response.status_code == 200, response.text
    client_id = str(response.json()["id"])
    ids = {
        "client": client_id,
        "thread": "empty-dependency-thread",
        "user": "empty-dependency-user",
        "assistant": "empty-dependency-assistant",
    }
    db = client.app.state.app_state.db
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, '测试', ?, ?)",
        (ids["thread"], client_id, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO chat_messages(id, thread_id, role, content, evidence_json, status, created_at)
        VALUES(?, ?, 'user', '请只根据这句话回答', '[]', 'success', ?)
        """,
        (ids["user"], ids["thread"], NOW),
    )
    summary = {
        "answerTruthContract": {
            "version": "v1",
            "verdict": "accepted" if answer_mode != "system_failure" else "unavailable",
            "failureReason": None if answer_mode != "system_failure" else "llm_generation_failed",
        },
        "strictSourceScope": {"status": "not_applicable"},
    }
    db.execute(
        """
        INSERT INTO chat_messages(
            id, thread_id, role, content, answer_mode, evidence_status,
            failure_reason, retrieval_summary_json, evidence_json, status, created_at
        ) VALUES(?, ?, 'assistant', ?, ?, 'none', ?, ?, '[]', 'success', ?)
        """,
        (
            ids["assistant"],
            ids["thread"],
            "正常回答" if answer_mode != "system_failure" else "模型生成失败",
            answer_mode,
            None if answer_mode != "system_failure" else "llm_generation_failed",
            to_json(summary),
            NOW,
        ),
    )
    return client, ids


def _scope(db, client_id: str) -> tuple[str, str]:
    row = db.fetchone(
        """
        SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
          FROM clients c JOIN sandboxes s ON s.id = c.sandbox_id
         WHERE c.id = ?
        """,
        (client_id,),
    )
    assert row is not None
    return str(row["sandbox_id"]), str(row["organization_id"] or "")


def _save(db, ids: dict[str, str], *, purpose: str, with_prompt: bool) -> None:
    sandbox_id, organization_id = _scope(db, ids["client"])
    dependencies = (
        (
            chat_message_projection_dependency(
                db, message_id=ids["user"], client_id=ids["client"]
            ),
        )
        if with_prompt
        else ()
    )
    db.run_in_transaction(
        lambda conn: replace_projection_dependencies_in_transaction(
            db,
            conn,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            authorized_at=NOW,
            source_dependencies=(),
            authorization_purpose=purpose,
            entity_dependencies=dependencies,
        )
    )


def test_source_free_business_answer_requires_exact_user_prompt(tmp_path: Path) -> None:
    client, ids = _seed_messages(tmp_path, answer_mode="general_answer")
    try:
        db = client.app.state.app_state.db
        with pytest.raises(ValueError, match="user prompt dependency"):
            _save(db, ids, purpose=SOURCE_FREE_PURPOSE, with_prompt=False)

        _save(db, ids, purpose=SOURCE_FREE_PURPOSE, with_prompt=True)
        assert workspace_answer_message_source_failure(
            db, message_id=ids["assistant"], expected_client_id=ids["client"]
        ) is None

        db.execute(
            "UPDATE chat_messages SET content='问题已被篡改' WHERE id=?",
            (ids["user"],),
        )
        authorization = authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
        )
        assert authorization.allowed is False
        assert authorization.reason == "entity_dependency_changed"
    finally:
        client.__exit__(None, None, None)


def test_failure_empty_receipt_cannot_authorize_normal_answer(tmp_path: Path) -> None:
    client, ids = _seed_messages(tmp_path, answer_mode="general_answer")
    try:
        db = client.app.state.app_state.db
        _save(db, ids, purpose=FAILURE_NOTICE_PURPOSE, with_prompt=False)
        assert workspace_answer_message_source_failure(
            db, message_id=ids["assistant"], expected_client_id=ids["client"]
        ) == SOURCE_EVIDENCE_INVALIDATED
    finally:
        client.__exit__(None, None, None)


def test_real_failure_notice_may_persist_but_has_no_derivative_authority(tmp_path: Path) -> None:
    client, ids = _seed_messages(tmp_path, answer_mode="system_failure")
    try:
        db = client.app.state.app_state.db
        _save(db, ids, purpose=FAILURE_NOTICE_PURPOSE, with_prompt=False)
        authorization = authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
        )
        assert authorization.allowed is True
        assert authorization.authorization_purpose == FAILURE_NOTICE_PURPOSE
        assert workspace_answer_message_source_failure(
            db, message_id=ids["assistant"], expected_client_id=ids["client"]
        ) is None
        usability = resolve_workspace_answer_usability(
            role="assistant",
            status="success",
            answer_mode="system_failure",
            failure_reason="llm_generation_failed",
            retrieval_summary={},
        )
        assert usability.usable_for_derivative is False
    finally:
        client.__exit__(None, None, None)


def test_server_entity_adapter_ignores_payload_identity_spoofing() -> None:
    meeting = _to_evidence_item(
        1,
        {
            "id": "meeting_real",
            "sourceEntityType": "task",
            "sourceEntityId": "task_attacker_selected",
            "title": "会议纪要",
        },
        prefix="meeting",
        source_type="meeting_note",
        stage="state_pool",
    )
    assert meeting.sourceEntityType == "meeting"
    assert meeting.sourceEntityId == "meeting_real"

    candidate = _to_evidence_item(
        1,
        {
            "id": "candidate_topic",
            "sourceEntityType": "meeting",
            "sourceEntityId": "meeting_real",
            "title": "候选主题",
        },
        prefix="candidate",
        source_type="evidence_card",
        stage="state_pool",
    )
    assert candidate.sourceEntityType is None
    assert candidate.sourceEntityId is None


def test_event_line_answer_fails_closed_after_archive(tmp_path: Path) -> None:
    client, ids = _seed_messages(tmp_path, answer_mode="general_answer")
    try:
        db = client.app.state.app_state.db
        sandbox_id, organization_id = _scope(db, ids["client"])
        db.execute(
            """
            INSERT INTO event_lines(
                id, sandbox_id, organization_id, name, kind, status,
                primary_client_id, created_at, updated_at
            ) VALUES('event_active', ?, ?, '正式事件线', 'custom', 'active', ?, ?, ?)
            """,
            (sandbox_id, organization_id, ids["client"], NOW, NOW),
        )
        prompt = chat_message_projection_dependency(
            db, message_id=ids["user"], client_id=ids["client"]
        )
        entity = resolve_projection_entity_dependencies(
            db,
            dependency_refs=(("event_line", "event_active"),),
            client_id=ids["client"],
            sandbox_id=sandbox_id,
            organization_id=organization_id,
        )[0]
        db.run_in_transaction(
            lambda conn: replace_projection_dependencies_in_transaction(
                db,
                conn,
                projection_type=CHAT_MESSAGE,
                projection_id=ids["assistant"],
                client_id=ids["client"],
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                authorized_at=NOW,
                source_dependencies=(),
                authorization_purpose=ENTITY_GROUNDED_PURPOSE,
                entity_dependencies=(prompt, entity),
            )
        )
        assert authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
        ).allowed is True

        db.execute(
            "UPDATE event_lines SET status='archived', updated_at=? WHERE id='event_active'",
            ("2026-07-21T01:00:00Z",),
        )
        authorization = authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
        )
        assert authorization.allowed is False
        assert authorization.reason == "entity_dependency_changed"
    finally:
        client.__exit__(None, None, None)


def test_judgment_dependency_remains_closed_without_transitive_authority(tmp_path: Path) -> None:
    client, ids = _seed_messages(tmp_path, answer_mode="general_answer")
    try:
        db = client.app.state.app_state.db
        sandbox_id, organization_id = _scope(db, ids["client"])
        prompt = chat_message_projection_dependency(
            db, message_id=ids["user"], client_id=ids["client"]
        )
        with pytest.raises(ValueError, match="unsupported entity dependency"):
            db.run_in_transaction(
                lambda conn: replace_projection_dependencies_in_transaction(
                    db,
                    conn,
                    projection_type=CHAT_MESSAGE,
                    projection_id=ids["assistant"],
                    client_id=ids["client"],
                    sandbox_id=sandbox_id,
                    organization_id=organization_id,
                    authorized_at=NOW,
                    source_dependencies=(),
                    authorization_purpose=ENTITY_GROUNDED_PURPOSE,
                    entity_dependencies=(
                        prompt,
                        ProjectionDependency("judgment_version", "judgment_fake", "v1"),
                    ),
                )
            )
    finally:
        client.__exit__(None, None, None)
