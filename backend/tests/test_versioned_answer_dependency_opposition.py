from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app
from app.services.derived_projection_access import (
    SOURCE_GROUNDED_PURPOSE,
    authorize_derived_projection,
    chat_message_projection_dependency,
    replace_projection_dependencies_in_transaction,
)
from app.services.kernel_primary_rollout import collect_kernel_primary_rollout_metrics
from app.services.source_registry_store import register_source
from app.services.workspace_thread_memory import load_thread_context_pack


NOW = "2026-07-20T12:00:00Z"
OWNER_ID = "versioned-answer-owner"
SECRET = "P0-SECRET-v1-answer-must-disappear"

CHAT_MESSAGE_PROJECTION = "chat_message"
ANALYSIS_RUN_PROJECTION = "client_analysis_run"
CHAT_THREAD_PROJECTION = "chat_thread"
THREAD_MEMORY_PROJECTION = "chat_thread_memory_pack"
ANSWER_RUN_PROJECTION = "answer_run"


def _make_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    return client


def _create_workspace_client(client: TestClient) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "版本化回答依赖反对测试",
            "alias": "",
            "domain": "测试",
            "type": "内部",
            "intro": "只验证回答派生依赖",
            "stage": "active",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _seed_document_source(db, client_id: str) -> tuple[str, str, str]:
    scope = db.fetchone(
        """
        SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
        FROM clients c JOIN sandboxes s ON s.id = c.sandbox_id
        WHERE c.id = ?
        """,
        (client_id,),
    )
    assert scope is not None
    sandbox_id = str(scope["sandbox_id"])
    organization_id = str(scope["organization_id"] or "")
    document_id = "versioned-answer-document"
    v2_document_id = "versioned-answer-v2-document"
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            organization_id, owner_user_id, source_entity_type, source_entity_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, 'v1 secret source', '/tmp/versioned-answer.md', 'md', 'upload', ?,
                 '[]', ?, ?, ?, 'document', ?, 'project_public', 'work', 'active', 1)
        """,
        (document_id, client_id, SECRET, NOW, organization_id, OWNER_ID, document_id),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, imported_at, updated_at, organization_id,
            owner_user_id, source_entity_type, source_entity_id, visibility_scope,
            content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, ?, '/tmp/versioned-answer.md', '/tmp/versioned-answer.md',
                 'versioned-answer.md', 'md', 'ready', ?, ?, ?, ?, ?, 'document', ?,
                 'project_public', 'work', 'active', 1)
        """,
        (
            v2_document_id,
            client_id,
            document_id,
            SECRET,
            NOW,
            NOW,
            organization_id,
            OWNER_ID,
            document_id,
        ),
    )
    source_id = register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner=OWNER_ID,
        client_id=client_id,
        user_id=OWNER_ID,
        org_id=organization_id,
        sandbox_id=sandbox_id,
        visibility_scope="project_public",
        content=SECRET,
        source_role="file",
        raw_reference=v2_document_id,
        strict_4_required=False,
    )
    assert db.scalar(
        "SELECT lifecycle_version FROM source_registry WHERE source_id = ?",
        (source_id,),
    ) == 1
    return source_id, sandbox_id, organization_id


def _save_exact_dependency(
    db,
    *,
    projection_type: str,
    projection_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    source_id: str,
) -> None:
    entity_dependencies = ()
    authorization_purpose = ""
    if projection_type == CHAT_MESSAGE_PROJECTION:
        prompt = db.fetchone(
            """
            SELECT m.id
              FROM chat_messages m
              JOIN chat_threads t ON t.id = m.thread_id
             WHERE t.client_id = ?
               AND m.role = 'user'
             ORDER BY m.created_at DESC, m.id DESC
             LIMIT 1
            """,
            (client_id,),
        )
        assert prompt is not None
        entity_dependencies = (
            chat_message_projection_dependency(
                db,
                message_id=str(prompt["id"]),
                client_id=client_id,
            ),
        )
        authorization_purpose = SOURCE_GROUNDED_PURPOSE
    db.run_in_transaction(
        lambda connection: replace_projection_dependencies_in_transaction(
            db,
            connection,
            projection_type=projection_type,
            projection_id=projection_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            authorized_at=NOW,
            source_dependencies=(source_id,),
            authorization_purpose=authorization_purpose,
            entity_dependencies=entity_dependencies,
        )
    )


def _seed_v1_answer(client: TestClient, client_id: str) -> dict[str, str]:
    db = client.app.state.app_state.db
    source_id, sandbox_id, organization_id = _seed_document_source(db, client_id)
    ids = {
        "thread": "versioned-answer-thread",
        "user_message": "versioned-answer-user-message",
        "assistant_message": "versioned-answer-assistant-message",
        "analysis_run": "versioned-answer-analysis-run",
        "answer_run": "versioned-answer-answer-run",
        "source": source_id,
    }
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
        (ids["thread"], client_id, "版本化回答", NOW, NOW),
    )
    for message_id, role, content in (
        (ids["user_message"], "user", "请根据 v1 来源回答"),
        (ids["assistant_message"], "assistant", SECRET),
    ):
        db.execute(
            """
            INSERT INTO chat_messages(
                id, thread_id, role, content, evidence_json, status, created_at
            ) VALUES(?, ?, ?, ?, '[]', 'success', ?)
            """,
            (message_id, ids["thread"], role, content, NOW),
        )
    db.execute(
        """
        INSERT INTO client_analysis_runs(
            id, client_id, thread_id, user_message_id, assistant_message_id, question,
            status, phase, progress, progress_floor, progress_ceiling, stage_label,
            elapsed_ms, evidence_summary_json, long_answer, structured_summary_json,
            long_answer_status, summary_status, answer_mode, llm_invoked, provider_used,
            failure_reason, timing_json, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, '请根据 v1 来源回答', 'completed', 'completed',
                 100, 100, 100, '已完成', 1, '{}', ?, '{}', 'ready', 'ready',
                 'grounded_answer', 1, 'test-provider', NULL, '{}', ?, ?)
        """,
        (
            ids["analysis_run"],
            client_id,
            ids["thread"],
            ids["user_message"],
            ids["assistant_message"],
            SECRET,
            NOW,
            NOW,
        ),
    )
    db.execute(
        """
        INSERT INTO answer_runs(
            id, client_id, thread_id, prompt, status, coverage_score, retrieval_json,
            created_at
        ) VALUES(?, ?, ?, '请根据 v1 来源回答', 'completed', 1, ?, ?)
        """,
        (ids["answer_run"], client_id, ids["thread"], json.dumps({"answer": SECRET}), NOW),
    )
    db.execute(
        """
        INSERT INTO chat_thread_memory_packs(
            client_id, thread_id, version, context_pack_json, updated_at, created_at
        ) VALUES(?, ?, 'thread_context_pack_v1', ?, ?, ?)
        """,
        (
            client_id,
            ids["thread"],
            json.dumps(
                {
                    "version": "thread_context_pack_v1",
                    "clientId": client_id,
                    "threadId": ids["thread"],
                    "threadSummary": SECRET,
                    "turns": [],
                },
                ensure_ascii=False,
            ),
            NOW,
            NOW,
        ),
    )
    for projection_type, projection_id in (
        (CHAT_MESSAGE_PROJECTION, ids["assistant_message"]),
        (ANALYSIS_RUN_PROJECTION, ids["analysis_run"]),
        (CHAT_THREAD_PROJECTION, ids["thread"]),
        (THREAD_MEMORY_PROJECTION, ids["thread"]),
        (ANSWER_RUN_PROJECTION, ids["answer_run"]),
    ):
        _save_exact_dependency(
            db,
            projection_type=projection_type,
            projection_id=projection_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            source_id=source_id,
        )
        assert authorize_derived_projection(
            db,
            projection_type=projection_type,
            projection_id=projection_id,
            client_id=client_id,
        ).allowed
    return ids


def _public_reads(client: TestClient, client_id: str, ids: dict[str, str]):
    return {
        "message": client.get(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{ids['assistant_message']}"
        ),
        "analysis_run": client.get(
            f"/api/v1/clients/{client_id}/analysis-runs/{ids['analysis_run']}"
        ),
        "thread_detail": client.get(
            f"/api/v1/clients/{client_id}/workspace/chat/threads/{ids['thread']}"
        ),
    }


def _assert_secret_absent(responses) -> None:
    leaks: list[str] = []
    for surface, response in responses.items():
        assert response.status_code in {200, 404, 410}, (surface, response.text)
        if SECRET in response.text:
            leaks.append(surface)
    assert not leaks, f"public surfaces leaked revoked v1 answer text: {', '.join(leaks)}"


def test_revoked_v2_source_removes_v1_answer_from_all_public_reads(
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_workspace_client(client)
    ids = _seed_v1_answer(client, client_id)
    db = client.app.state.app_state.db

    baseline = _public_reads(client, client_id, ids)
    assert all(response.status_code == 200 for response in baseline.values())
    assert all(SECRET in response.text for response in baseline.values())

    db.execute(
        """
        UPDATE source_registry
        SET status = 'revoked', lifecycle_version = lifecycle_version + 1, updated_at = ?
        WHERE source_id = ?
        """,
        ("2026-07-20T12:10:00Z", ids["source"]),
    )
    assert db.scalar(
        "SELECT lifecycle_version FROM source_registry WHERE source_id = ?",
        (ids["source"],),
    ) == 2
    _assert_secret_absent(_public_reads(client, client_id, ids))


def test_revoked_source_is_filtered_from_workspace_summary_and_thread_list(
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_workspace_client(client)
    ids = _seed_v1_answer(client, client_id)
    db = client.app.state.app_state.db

    baseline_workspace = client.get(f"/api/v1/clients/{client_id}/workspace")
    assert baseline_workspace.status_code == 200, baseline_workspace.text
    assert SECRET in baseline_workspace.text
    baseline_thread = client.get(
        f"/api/v1/clients/{client_id}/workspace/chat/threads/{ids['thread']}"
    )
    assert baseline_thread.status_code == 200, baseline_thread.text
    assert SECRET in baseline_thread.text

    db.execute(
        """
        UPDATE source_registry
        SET status = 'revoked', lifecycle_version = lifecycle_version + 1, updated_at = ?
        WHERE source_id = ?
        """,
        ("2026-07-20T12:10:00Z", ids["source"]),
    )

    workspace = client.get(f"/api/v1/clients/{client_id}/workspace")
    assert workspace.status_code == 200, workspace.text
    assert SECRET not in workspace.text
    thread = client.get(
        f"/api/v1/clients/{client_id}/workspace/chat/threads/{ids['thread']}"
    )
    assert thread.status_code == 410, thread.text
    assert SECRET not in thread.text


def test_revoked_source_is_filtered_from_rollout_quality_metrics(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_workspace_client(client)
    ids = _seed_v1_answer(client, client_id)
    db = client.app.state.app_state.db

    before = collect_kernel_primary_rollout_metrics(db, client_ids=[client_id])
    assert before["totalMessages"] == 1

    db.execute(
        """
        UPDATE source_registry
        SET status = 'revoked', lifecycle_version = lifecycle_version + 1, updated_at = ?
        WHERE source_id = ?
        """,
        ("2026-07-20T12:10:00Z", ids["source"]),
    )

    after = collect_kernel_primary_rollout_metrics(db, client_ids=[client_id])
    assert after["totalMessages"] == 0


def test_restored_v3_source_does_not_republish_v1_answer_via_aba(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_workspace_client(client)
    ids = _seed_v1_answer(client, client_id)
    db = client.app.state.app_state.db
    db.execute(
        """
        UPDATE source_registry
        SET status = 'revoked', lifecycle_version = lifecycle_version + 1, updated_at = ?
        WHERE source_id = ?
        """,
        ("2026-07-20T12:10:00Z", ids["source"]),
    )
    db.execute(
        """
        UPDATE source_registry
        SET status = 'active', lifecycle_version = lifecycle_version + 1, updated_at = ?
        WHERE source_id = ?
        """,
        ("2026-07-20T12:20:00Z", ids["source"]),
    )
    assert db.scalar(
        "SELECT lifecycle_version FROM source_registry WHERE source_id = ?",
        (ids["source"],),
    ) == 3
    for projection_type, projection_id in (
        (CHAT_MESSAGE_PROJECTION, ids["assistant_message"]),
        (ANALYSIS_RUN_PROJECTION, ids["analysis_run"]),
        (CHAT_THREAD_PROJECTION, ids["thread"]),
    ):
        authorization = authorize_derived_projection(
            db,
            projection_type=projection_type,
            projection_id=projection_id,
            client_id=client_id,
        )
        assert authorization.allowed is False
        assert authorization.reason == "source_lifecycle_version_changed"
    _assert_secret_absent(_public_reads(client, client_id, ids))


def test_answer_run_and_thread_memory_without_exact_dependency_fail_closed(
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_workspace_client(client)
    ids = _seed_v1_answer(client, client_id)
    db = client.app.state.app_state.db
    for projection_type, projection_id in (
        (ANSWER_RUN_PROJECTION, ids["answer_run"]),
        (THREAD_MEMORY_PROJECTION, ids["thread"]),
    ):
        db.execute(
            """
            DELETE FROM derived_projection_source_dependencies
            WHERE projection_type = ? AND projection_id = ?
            """,
            (projection_type, projection_id),
        )
        authorization = authorize_derived_projection(
            db,
            projection_type=projection_type,
            projection_id=projection_id,
            client_id=client_id,
        )
        assert authorization.allowed is False
        assert authorization.reason == "legacy_projection_unverified"

    memory = load_thread_context_pack(db, client_id, ids["thread"], bootstrap=False)
    assert SECRET not in memory.threadSummary
