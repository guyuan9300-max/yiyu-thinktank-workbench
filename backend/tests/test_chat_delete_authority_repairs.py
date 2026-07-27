from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app, now_iso
from app.services.chat_delete_command import (
    ChatDeleteActorScope,
    ChatDeleteUnauthorized,
    delete_chat_message_pair as apply_chat_delete,
)
from app.services.historical_material_resolver import ensure_resolver_schema
from app.services.sandbox_registry import set_sandbox_setting
from app.services.source_envelope import SourceEnvelope, register_source_envelope
from tests.verified_workspace import bind_verified_organization_identity


def _make_client(data_dir: Path) -> TestClient:
    return TestClient(create_app(data_dir), raise_server_exceptions=False)


def _bootstrap(client: TestClient, suffix: str) -> tuple[str, str, str, str, str]:
    workspace = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": f"聊天删除 {suffix}",
            "cloudApiUrl": f"https://chat-delete-{suffix}.example.test",
        },
    )
    assert workspace.status_code == 200, workspace.text
    sandbox_id = str(workspace.json()["activeSandboxId"])
    org_id = f"org_chat_delete_{suffix}"
    actor_id = f"actor_chat_delete_{suffix}"
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=org_id,
        user_id=actor_id,
        online=False,
    )
    created = client.post(
        "/api/v1/clients",
        json={
            "name": f"聊天删除客户 {suffix}",
            "alias": "",
            "domain": "chat-delete-command",
            "type": "公益组织",
            "intro": "一次性测试",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert created.status_code == 200, created.text
    client_id = str(created.json()["id"])
    thread_id = f"thread_chat_delete_{suffix}"
    user_id = f"message_user_chat_delete_{suffix}"
    assistant_id = f"message_assistant_chat_delete_{suffix}"
    db = client.app.state.app_state.db
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
        (thread_id, client_id, suffix, "2026-07-20T03:00:00Z", "2026-07-20T03:00:01Z"),
    )
    for message_id, role, created_at in (
        (user_id, "user", "2026-07-20T03:00:00Z"),
        (assistant_id, "assistant", "2026-07-20T03:00:01Z"),
    ):
        db.execute(
            """
            INSERT INTO chat_messages(id, thread_id, role, content, evidence_json, status, created_at)
            VALUES(?, ?, ?, ?, '[]', 'success', ?)
            """,
            (message_id, thread_id, role, f"{role}-{suffix}", created_at),
        )
    db.execute(
        """
        INSERT INTO chat_thread_memory_packs(
            client_id, thread_id, version, context_pack_json, updated_at, created_at
        ) VALUES(?, ?, 'v1', '{"summary":"secret"}', ?, ?)
        """,
        (client_id, thread_id, now_iso(), now_iso()),
    )
    return sandbox_id, org_id, client_id, thread_id, user_id


def test_local_draft_chat_delete_uses_active_operator_and_survives_replay(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "local-draft") as client:
        created = client.post(
            "/api/v1/clients",
            json={
                "name": "本机草稿聊天删除客户",
                "alias": "",
                "domain": "chat-delete-local",
                "type": "公益组织",
                "intro": "一次性测试",
                "stage": "active",
                "color": "#5B7BFE",
            },
        )
        assert created.status_code == 200, created.text
        client_id = str(created.json()["id"])
        db = client.app.state.app_state.db
        timestamp = now_iso()
        db.execute(
            """
            INSERT INTO chat_threads(id, client_id, title, created_at, updated_at)
            VALUES('thread_chat_delete_local', ?, '本机删除', ?, ?)
            """,
            (client_id, timestamp, timestamp),
        )
        for message_id, role in (
            ("message_user_chat_delete_local", "user"),
            ("message_assistant_chat_delete_local", "assistant"),
        ):
            db.execute(
                """
                INSERT INTO chat_messages(
                    id, thread_id, role, content, evidence_json, status, created_at
                ) VALUES(?, 'thread_chat_delete_local', ?, ?, '[]', 'success', ?)
                """,
                (message_id, role, f"{role}-local", timestamp),
            )

        first = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/message_user_chat_delete_local"
        )
        assert first.status_code == 200, first.text
        assert first.json()["threadDeleted"] is True
        assert set(first.json()["deletedIds"]) == {
            "message_user_chat_delete_local",
            "message_assistant_chat_delete_local",
        }
        receipt_row = db.fetchone(
            """
            SELECT detail_json
            FROM activity_logs
            WHERE action='workspace.chat.delete_message_pair'
              AND entity_id='message_user_chat_delete_local'
            """
        )
        assert receipt_row is not None
        receipt = json.loads(str(receipt_row["detail_json"]))
        assert (
            receipt["workspaceKind"],
            receipt["sandboxId"],
            receipt["organizationId"],
            receipt["actorId"],
        ) == ("local", "sbx_local_default", "", "op_qh")

        replay = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/message_user_chat_delete_local"
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["alreadyDeleted"] is True


def test_chat_delete_receipt_survives_process_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "restart"
    with _make_client(data_dir) as client:
        _, _, client_id, _, user_id = _bootstrap(client, "restart")
        first = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        assert first.status_code == 200, first.text

    with _make_client(data_dir) as restarted:
        replay = restarted.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["alreadyDeleted"] is True


def test_chat_delete_rejects_unversioned_or_entity_mismatched_audit_receipt(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "forged-receipt") as client:
        sandbox_id, org_id, client_id, _, _ = _bootstrap(client, "forged_receipt")
        missing_id = "message_never_deleted"
        detail = {
            "receiptVersion": "chat-delete-v1",
            "receiptState": "committed",
            "requestMessageId": missing_id,
            "clientId": client_id,
            "threadId": "thread_fake",
            "deletedIds": [missing_id],
            "threadDeleted": True,
            "sandboxId": sandbox_id,
            "organizationId": org_id,
            "actorId": "actor_chat_delete_forged_receipt",
            "reverseIngest": {},
        }
        client.app.state.app_state.db.execute(
            """
            INSERT INTO activity_logs(
                id, actor_name, action, entity_type, entity_id, detail_json, created_at
            ) VALUES('log_forged_chat_delete', '伪造',
                     'workspace.chat.delete_message_pair', 'chat_message',
                     'different_entity_id', ?, ?)
            """,
            (json.dumps(detail, ensure_ascii=False), now_iso()),
        )

        response = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{missing_id}"
        )
        assert response.status_code == 404


def test_chat_delete_accepts_current_volatile_online_session(tmp_path: Path) -> None:
    with _make_client(tmp_path / "volatile-session") as client:
        sandbox_id, org_id, client_id, _, user_id = _bootstrap(
            client,
            "volatile_session",
        )
        state = client.app.state.app_state
        actor_id = "actor_chat_delete_volatile_session"
        session_user = {
            "id": actor_id,
            "organizationId": org_id,
            "organizationName": "临时在线组织",
            "email": f"{actor_id}@example.test",
            "fullName": "临时在线成员",
            "primaryRole": "employee",
            "accountStatus": "approved",
            "membershipStatus": "approved",
        }
        for key in (
            "cloud_access_token",
            "cloud_refresh_token",
            "cloud_session_user",
            "cloud_session_user_snapshot",
            "cloud_offline_local_access",
        ):
            set_sandbox_setting(state.db, sandbox_id, key, "")
        state.volatile_cloud_sessions[sandbox_id] = {
            "cloud_access_token": "volatile-only-token",
            "cloud_session_user": json.dumps(session_user, ensure_ascii=False),
        }

        response = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        assert response.status_code == 200, response.text


def test_chat_delete_uses_explicit_analysis_run_pair_when_answers_interleave(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "explicit-pair") as client:
        _, _, client_id, _, _ = _bootstrap(client, "explicit_pair")
        db = client.app.state.app_state.db
        thread_id = "thread_explicit_interleaved"
        db.execute(
            "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
            (thread_id, client_id, "交错回答", "2026-07-20T04:00:00Z", "2026-07-20T04:00:04Z"),
        )
        messages = (
            ("explicit_u1", "user", "2026-07-20T04:00:00Z"),
            ("explicit_u2", "user", "2026-07-20T04:00:01Z"),
            ("explicit_a2", "assistant", "2026-07-20T04:00:02Z"),
            ("explicit_a1", "assistant", "2026-07-20T04:00:03Z"),
        )
        for message_id, role, created_at in messages:
            db.execute(
                """
                INSERT INTO chat_messages(
                    id, thread_id, role, content, evidence_json, status, created_at
                ) VALUES(?, ?, ?, ?, '[]', 'success', ?)
                """,
                (message_id, thread_id, role, message_id, created_at),
            )
        for run_id, user_id, assistant_id in (
            ("run_explicit_1", "explicit_u1", "explicit_a1"),
            ("run_explicit_2", "explicit_u2", "explicit_a2"),
        ):
            db.execute(
                """
                INSERT INTO client_analysis_runs(
                    id, client_id, thread_id, user_message_id, assistant_message_id,
                    question, status, phase, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, '测试', 'completed', 'completed', ?, ?)
                """,
                (run_id, client_id, thread_id, user_id, assistant_id, now_iso(), now_iso()),
            )

        first = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/explicit_u1"
        )
        assert first.status_code == 200, first.text
        remaining = {
            str(row["id"])
            for row in db.fetchall(
                "SELECT id FROM chat_messages WHERE thread_id=?",
                (thread_id,),
            )
        }
        assert remaining == {"explicit_u2", "explicit_a2"}

        second = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/explicit_a2"
        )
        assert second.status_code == 200, second.text
        assert db.scalar(
            "SELECT COUNT(*) FROM chat_messages WHERE thread_id=?",
            (thread_id,),
        ) == 0


def test_chat_delete_fails_closed_for_ambiguous_legacy_multiturn_thread(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "ambiguous-legacy") as client:
        _, _, client_id, _, _ = _bootstrap(client, "ambiguous_legacy")
        db = client.app.state.app_state.db
        thread_id = "thread_ambiguous_legacy"
        db.execute(
            "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
            (thread_id, client_id, "无显式配对", now_iso(), now_iso()),
        )
        for index, role in enumerate(("user", "user", "assistant", "assistant")):
            db.execute(
                """
                INSERT INTO chat_messages(
                    id, thread_id, role, content, evidence_json, status, created_at
                ) VALUES(?, ?, ?, ?, '[]', 'success', ?)
                """,
                (
                    f"ambiguous_{index}",
                    thread_id,
                    role,
                    role,
                    f"2026-07-20T05:00:0{index}Z",
                ),
            )

        response = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/ambiguous_0"
        )
        assert response.status_code == 409
        assert db.scalar(
            "SELECT COUNT(*) FROM chat_messages WHERE thread_id=?",
            (thread_id,),
        ) == 4


def test_chat_delete_revokes_direct_reverse_ingest_in_same_audit_receipt(tmp_path: Path) -> None:
    with _make_client(tmp_path / "reverse") as client:
        sandbox_id, org_id, client_id, _, user_id = _bootstrap(client, "reverse")
        db = client.app.state.app_state.db
        sandbox = db.fetchone(
            "SELECT cloud_instance_id FROM sandboxes WHERE id=?",
            (sandbox_id,),
        )
        source_id = register_source_envelope(
            db,
            SourceEnvelope(
                source_type="oral_claim",
                source_channel="workspace_chat",
                source_owner="actor_chat_delete_reverse",
                client_id=client_id,
                user_id="actor_chat_delete_reverse",
                org_id=org_id,
                sandbox_id=sandbox_id,
                cloud_instance_id=str(sandbox["cloud_instance_id"]),
                visibility_scope="client",
                content="聊天来源",
                source_role="user_oral",
                raw_reference=user_id,
            ),
        )
        timestamp = now_iso()
        db.execute(
            """
            INSERT INTO commitments(
                id, client_id, committer, recipient, commitment_type, content,
                deadline, status, related_term_ids_json, source_type, source_id,
                fulfilled_at, created_at, updated_at
            ) VALUES('commit_chat_delete', ?, '用户', '客户', 'verbal', '承诺', NULL,
                     'pending', '[]', 'chat_message', ?, NULL, ?, ?)
            """,
            (client_id, user_id, timestamp, timestamp),
        )
        db.execute(
            """
            INSERT INTO risk_signals(
                id, client_id, signal_kind, title, description, severity,
                related_term_ids_json, source_type, source_id, captured_at,
                status, resolution_note, created_at, updated_at
            ) VALUES('risk_chat_delete', ?, 'user_voiced_risk', '风险', '风险',
                     'medium', '[]', 'chat_message', ?, ?, 'active', '', ?, ?)
            """,
            (client_id, user_id, timestamp, timestamp, timestamp),
        )
        db.execute(
            """
            INSERT INTO clarification_records(
                id, sandbox_id, organization_id, scope_type, scope_id, slot_key,
                question, status, answer_text, write_scope_json,
                producer_context_json, write_target_schema_version,
                resolved_fact_ids_json, created_by_user_id, answered_by_user_id,
                record_version, idempotency_key, reusable, created_at, answered_at, updated_at
            ) VALUES('clar_chat_delete', ?, ?, 'client', ?, ?, '确认？', 'pending',
                     NULL, '[]', ?, 1, '[]', ?, '', 1, '', 0, ?, NULL, ?)
            """,
            (
                sandbox_id,
                org_id,
                client_id,
                f"chat_candidate/{user_id}",
                json.dumps(
                    {
                        "source": "chat_message_reverse_ingester",
                        "message_id": user_id,
                        "source_registry_id": source_id,
                    },
                    ensure_ascii=False,
                ),
                "actor_chat_delete_reverse",
                timestamp,
                timestamp,
            ),
        )
        ensure_resolver_schema(db)
        db.execute(
            """
            INSERT INTO historical_reference_links(
                id, client_id, source_doc_type, source_doc_id, ref_text, ref_type,
                target_table, target_id, match_score, match_reasons_json,
                needs_clarification, clarification_id, resolved_at
            ) VALUES('hrl_chat_delete', ?, 'chat', ?, '上次', 'previous', NULL,
                     NULL, NULL, '[]', 0, NULL, ?)
            """,
            (client_id, user_id, timestamp),
        )

        response = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        assert response.status_code == 200, response.text
        source_row = db.fetchone(
            "SELECT status FROM source_registry WHERE source_id=?",
            (source_id,),
        )
        assert source_row is not None and str(source_row["status"]) == "revoked"
        assert db.scalar("SELECT COUNT(*) FROM commitments WHERE id='commit_chat_delete'") == 0
        assert db.scalar("SELECT COUNT(*) FROM risk_signals WHERE id='risk_chat_delete'") == 0
        assert db.scalar("SELECT COUNT(*) FROM clarification_records WHERE id='clar_chat_delete'") == 0
        assert db.scalar("SELECT COUNT(*) FROM historical_reference_links WHERE id='hrl_chat_delete'") == 0
        audit = db.fetchone(
            """
            SELECT detail_json FROM activity_logs
             WHERE action='workspace.chat.delete_message_pair' AND entity_id=?
            """,
            (user_id,),
        )
        detail = json.loads(str(audit["detail_json"]))
        assert detail["sandboxId"] == sandbox_id
        assert detail["organizationId"] == org_id
        assert detail["reverseIngest"] == {
            "sourcesRevoked": 1,
            "commitmentsDeleted": 1,
            "risksDeleted": 1,
            "clarificationsDeleted": 1,
            "clarificationsRetained": 0,
            "memoryFactsInactivated": 0,
            "historicalLinksDeleted": 1,
        }


def test_chat_delete_revocation_must_advance_source_lifecycle_version(
    tmp_path: Path,
) -> None:
    """红测：任何 active→revoked 生产入口都必须推进单调来源代次。"""

    with _make_client(tmp_path / "lifecycle-version") as client:
        sandbox_id, org_id, client_id, _, user_id = _bootstrap(
            client,
            "lifecycle_version",
        )
        db = client.app.state.app_state.db
        sandbox = db.fetchone(
            "SELECT cloud_instance_id FROM sandboxes WHERE id=?",
            (sandbox_id,),
        )
        source_id = register_source_envelope(
            db,
            SourceEnvelope(
                source_type="oral_claim",
                source_channel="workspace_chat",
                source_owner="actor_chat_delete_lifecycle_version",
                client_id=client_id,
                user_id="actor_chat_delete_lifecycle_version",
                org_id=org_id,
                sandbox_id=sandbox_id,
                cloud_instance_id=str(sandbox["cloud_instance_id"]),
                visibility_scope="client",
                content="必须推进代次的聊天来源",
                source_role="user_oral",
                raw_reference=user_id,
            ),
        )
        before = db.fetchone(
            "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
            (source_id,),
        )

        response = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        assert response.status_code == 200, response.text
        first_after = db.fetchone(
            "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
            (source_id,),
        )
        replay = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        replay_after = db.fetchone(
            "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
            (source_id,),
        )

        assert str(before["status"]) == "active"
        assert str(first_after["status"]) == "revoked"
        assert replay.status_code == 200, replay.text
        assert replay.json()["alreadyDeleted"] is True
        assert tuple(replay_after) == tuple(first_after)
        assert int(first_after["lifecycle_version"]) == int(before["lifecycle_version"]) + 1


def test_chat_delete_revocation_unauthorized_attempt_keeps_source_version(
    tmp_path: Path,
) -> None:
    """事务内身份复核失败时，来源状态与代次都必须保持不变。"""

    with _make_client(tmp_path / "lifecycle-unauthorized") as client:
        sandbox_id, org_id, client_id, thread_id, user_id = _bootstrap(
            client,
            "lifecycle_unauthorized",
        )
        db = client.app.state.app_state.db
        sandbox = db.fetchone(
            "SELECT cloud_instance_id FROM sandboxes WHERE id=?",
            (sandbox_id,),
        )
        source_id = register_source_envelope(
            db,
            SourceEnvelope(
                source_type="oral_claim",
                source_channel="workspace_chat",
                source_owner="actor_chat_delete_lifecycle_unauthorized",
                client_id=client_id,
                user_id="actor_chat_delete_lifecycle_unauthorized",
                org_id=org_id,
                sandbox_id=sandbox_id,
                cloud_instance_id=str(sandbox["cloud_instance_id"]),
                visibility_scope="client",
                content="越权失败不能改变的聊天来源",
                source_role="user_oral",
                raw_reference=user_id,
            ),
        )
        before = db.fetchone(
            "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
            (source_id,),
        )

        with pytest.raises(ChatDeleteUnauthorized):
            apply_chat_delete(
                db,
                client_id=client_id,
                message_id=user_id,
                scope=ChatDeleteActorScope(
                    sandbox_id=sandbox_id,
                    organization_id=org_id,
                    actor_id="revoked_actor",
                    actor_name="已撤权成员",
                ),
                actor_revalidator=lambda _scope: False,
                audit_id="log_chat_delete_lifecycle_unauthorized",
                timestamp=now_iso(),
            )

        after = db.fetchone(
            "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
            (source_id,),
        )
        assert tuple(after) == tuple(before)
        assert db.scalar(
            "SELECT COUNT(*) FROM chat_messages WHERE thread_id=?",
            (thread_id,),
        ) == 2


def test_chat_delete_retains_answered_clarification_lineage_and_inactivates_fact(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "answered-lineage") as client:
        sandbox_id, org_id, client_id, _, user_id = _bootstrap(
            client,
            "answered_lineage",
        )
        db = client.app.state.app_state.db
        timestamp = now_iso()
        producer_context = json.dumps(
            {
                "source": "chat_message_reverse_ingester",
                "message_id": user_id,
            },
            ensure_ascii=False,
        )
        db.execute(
            """
            INSERT INTO clarification_records(
                id, sandbox_id, organization_id, scope_type, scope_id, slot_key,
                question, status, answer_text, write_scope_json,
                producer_context_json, write_target_schema_version,
                resolved_fact_ids_json, created_by_user_id, answered_by_user_id,
                record_version, idempotency_key, reusable, created_at, answered_at, updated_at
            ) VALUES('clar_answered_chat_delete', ?, ?, 'client', ?, 'confirmed_name',
                     '确认？', 'answered', '已确认', '[]', ?, 1,
                     '["fact_answered_chat_delete"]', ?, ?, 2, '', 0, ?, ?, ?)
            """,
            (
                sandbox_id,
                org_id,
                client_id,
                producer_context,
                "actor_chat_delete_answered_lineage",
                "actor_chat_delete_answered_lineage",
                timestamp,
                timestamp,
                timestamp,
            ),
        )
        db.execute(
            """
            INSERT INTO memory_facts(
                id, scope_type, scope_id, sandbox_id, organization_id,
                fact_key, fact_value, source_type, source_id, confidence,
                freshness, evidence_refs_json, created_at, updated_at,
                lifecycle_status
            ) VALUES('fact_answered_chat_delete', 'client', ?, ?, ?,
                     'confirmed_name', '已确认', 'clarification',
                     'clar_answered_chat_delete:test', 0.82, 1.0,
                     '["clarification:clar_answered_chat_delete"]', ?, ?, 'active')
            """,
            (client_id, sandbox_id, org_id, timestamp, timestamp),
        )

        response = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        assert response.status_code == 200, response.text
        clarification = db.fetchone(
            "SELECT status, producer_context_json FROM clarification_records WHERE id='clar_answered_chat_delete'"
        )
        assert clarification is not None
        assert str(clarification["status"]) == "answered"
        retained_context = json.loads(str(clarification["producer_context_json"]))
        assert retained_context["source_revoked_reason"] == "chat_message_deleted"
        fact = db.fetchone(
            "SELECT lifecycle_status, valid_to FROM memory_facts WHERE id='fact_answered_chat_delete'"
        )
        assert fact is not None
        assert str(fact["lifecycle_status"]) == "inactive"
        assert str(fact["valid_to"] or "")
        detail = json.loads(
            str(
                db.fetchone(
                    "SELECT detail_json FROM activity_logs WHERE action='workspace.chat.delete_message_pair' AND entity_id=?",
                    (user_id,),
                )["detail_json"]
            )
        )
        assert detail["reverseIngest"]["clarificationsRetained"] == 1
        assert detail["reverseIngest"]["memoryFactsInactivated"] == 1


def test_chat_delete_rolls_back_if_audit_write_fails(tmp_path: Path, monkeypatch) -> None:
    with _make_client(tmp_path / "audit-failure") as client:
        sandbox_id, org_id, client_id, thread_id, user_id = _bootstrap(
            client,
            "audit_failure",
        )
        db = client.app.state.app_state.db
        sandbox = db.fetchone(
            "SELECT cloud_instance_id FROM sandboxes WHERE id=?",
            (sandbox_id,),
        )
        source_id = register_source_envelope(
            db,
            SourceEnvelope(
                source_type="oral_claim",
                source_channel="workspace_chat",
                source_owner="actor_chat_delete_audit_failure",
                client_id=client_id,
                user_id="actor_chat_delete_audit_failure",
                org_id=org_id,
                sandbox_id=sandbox_id,
                cloud_instance_id=str(sandbox["cloud_instance_id"]),
                visibility_scope="client",
                content="必须随事务回滚的聊天来源",
                source_role="user_oral",
                raw_reference=user_id,
            ),
        )
        before_source_version = int(
            db.scalar(
                "SELECT lifecycle_version FROM source_registry WHERE source_id=?",
                (source_id,),
            )
        )
        timestamp = now_iso()
        db.execute(
            """
            INSERT INTO commitments(
                id, client_id, committer, recipient, commitment_type, content,
                deadline, status, related_term_ids_json, source_type, source_id,
                fulfilled_at, created_at, updated_at
            ) VALUES('commit_chat_delete_rollback', ?, '用户', '客户', 'verbal',
                     '不能部分删除', NULL, 'pending', '[]', 'chat_message', ?,
                     NULL, ?, ?)
            """,
            (client_id, user_id, timestamp, timestamp),
        )
        original_execute = db.execute

        def _fail_audit(query: str, params: tuple = ()):
            if "INSERT INTO activity_logs" in query:
                raise RuntimeError("injected audit failure")
            return original_execute(query, params)

        monkeypatch.setattr(db, "execute", _fail_audit)
        response = client.delete(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{user_id}"
        )
        assert response.status_code >= 500
        assert db.scalar("SELECT COUNT(*) FROM chat_messages WHERE thread_id=?", (thread_id,)) == 2
        assert db.scalar("SELECT COUNT(*) FROM chat_thread_memory_packs WHERE thread_id=?", (thread_id,)) == 1
        assert db.scalar("SELECT COUNT(*) FROM chat_threads WHERE id=?", (thread_id,)) == 1
        source_row = db.fetchone(
            "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
            (source_id,),
        )
        assert source_row is not None and str(source_row["status"]) == "active"
        assert int(source_row["lifecycle_version"]) == before_source_version
        assert db.scalar(
            "SELECT COUNT(*) FROM commitments WHERE id='commit_chat_delete_rollback'"
        ) == 1
