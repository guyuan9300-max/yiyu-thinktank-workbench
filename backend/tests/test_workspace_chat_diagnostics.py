from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app
from app.services.derived_projection_access import (
    SOURCE_GROUNDED_PURPOSE,
    chat_message_projection_dependency,
    replace_projection_dependencies_in_transaction,
)
from app.services.source_registry_store import register_source
from app.services.workspace_chat_diagnostics import build_workspace_chat_diagnostics


def make_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    return client


def create_test_client_record(client: TestClient, name: str = "诊断证据计数客户") -> str:
    created = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": name,
            "domain": "公益",
            "type": "内部陪伴",
            "intro": "用于 workspace chat diagnostics 测试",
            "stage": "推进中",
        },
    )
    assert created.status_code == 200
    return created.json()["id"]


def seed_assistant_message(
    client: TestClient,
    client_id: str,
    *,
    suffix: str,
    retrieval_summary: dict[str, object],
    evidence: list[dict[str, object]] | None = None,
    answer_mode: str = "grounded_answer",
) -> None:
    db = client.app.state.app_state.db
    thread_id = f"thread_diag_{suffix}"
    user_message_id = f"msg_user_diag_{suffix}"
    assistant_message_id = f"msg_assistant_diag_{suffix}"
    created_at = f"2026-05-03T00:00:{int(suffix):02d}"
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
        (thread_id, client_id, f"诊断线程 {suffix}", created_at, created_at),
    )
    db.execute(
        """
        INSERT INTO chat_messages(
            id, thread_id, role, content, structured_data_json, model_route, llm_invoked, provider_used,
            answer_mode, evidence_status, failure_reason, timing_json, retrieval_summary_json, evidence_json,
            status, created_at
        )
        VALUES(?, ?, 'user', ?, NULL, NULL, 0, NULL, NULL, NULL, NULL, '{}', '{}', '[]', 'success', ?)
        """,
        (user_message_id, thread_id, "测试问题", created_at),
    )
    db.execute(
        """
        INSERT INTO chat_messages(
            id, thread_id, role, content, structured_data_json, model_route, llm_invoked, provider_used,
            answer_mode, evidence_status, failure_reason, timing_json, retrieval_summary_json, evidence_json,
            status, created_at
        )
        VALUES(?, ?, 'assistant', ?, NULL, 'AI · doubao', 1, 'doubao', ?, 'sufficient', NULL, '{}', ?, ?, 'success', ?)
        """,
        (
            assistant_message_id,
            thread_id,
            "诊断回答",
            answer_mode,
            json.dumps(retrieval_summary, ensure_ascii=False),
            json.dumps(evidence or [], ensure_ascii=False),
            created_at,
        ),
    )


def diagnostics_for(client: TestClient, client_id: str) -> dict[str, object]:
    return build_workspace_chat_diagnostics(
        client.app.state.app_state.db,
        data_dir=client.app.state.app_state.data_dir,
        client_id=client_id,
        recent_messages=20,
    )


def test_diagnostics_uses_kernel_selected_evidence_count(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    client_id = create_test_client_record(client)
    seed_assistant_message(
        client,
        client_id,
        suffix="01",
        retrieval_summary={"dataCenterPrimaryEnabled": True, "kernelSelectedEvidenceCount": 5},
        evidence=[],
    )

    result = diagnostics_for(client, client_id)
    retrieval = result["breakdown"]["retrieval"]["details"]  # type: ignore[index]

    assert retrieval["zeroEvidenceCount"] == 0
    assert retrieval["selectedEvidenceCountTotal"] == 5
    assert retrieval["selectedEvidenceCountSources"] == {"kernelSelectedEvidenceCount": 1}


def test_diagnostics_keeps_legacy_selected_evidence_count_compatible(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    client_id = create_test_client_record(client)
    seed_assistant_message(
        client,
        client_id,
        suffix="01",
        retrieval_summary={"selectedEvidenceCount": 4},
        evidence=[],
    )

    retrieval = diagnostics_for(client, client_id)["breakdown"]["retrieval"]["details"]  # type: ignore[index]

    assert retrieval["zeroEvidenceCount"] == 0
    assert retrieval["selectedEvidenceCountTotal"] == 4
    assert retrieval["selectedEvidenceCountSources"] == {"selectedEvidenceCount": 1}


def test_diagnostics_falls_back_to_evidence_json_without_double_counting(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    client_id = create_test_client_record(client)
    seed_assistant_message(
        client,
        client_id,
        suffix="01",
        retrieval_summary={},
        evidence=[
            {"id": "ev1", "title": "证据 1", "excerpt": "正文", "sourceType": "raw_chunk", "matchedTerms": []},
            {"id": "ev2", "title": "证据 2", "excerpt": "正文", "sourceType": "raw_chunk", "matchedTerms": []},
            {"id": "ev3", "title": "证据 3", "excerpt": "正文", "sourceType": "raw_chunk", "matchedTerms": []},
        ],
    )

    retrieval = diagnostics_for(client, client_id)["breakdown"]["retrieval"]["details"]  # type: ignore[index]

    assert retrieval["zeroEvidenceCount"] == 0
    assert retrieval["selectedEvidenceCountTotal"] == 3
    assert retrieval["selectedEvidenceCountSources"] == {"evidence_json": 1}


def test_diagnostics_counts_zero_evidence_once_when_all_sources_empty(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    client_id = create_test_client_record(client)
    seed_assistant_message(
        client,
        client_id,
        suffix="01",
        retrieval_summary={},
        evidence=[],
    )

    retrieval = diagnostics_for(client, client_id)["breakdown"]["retrieval"]["details"]  # type: ignore[index]

    assert retrieval["zeroEvidenceCount"] == 1
    assert retrieval["selectedEvidenceCountTotal"] == 0
    assert retrieval["selectedEvidenceCountSources"] == {"none": 1}


def test_system_failure_with_kernel_evidence_is_not_zero_evidence(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    client_id = create_test_client_record(client)
    seed_assistant_message(
        client,
        client_id,
        suffix="01",
        retrieval_summary={"kernelSelectedEvidenceCount": 2, "dataCenterPrimaryEnabled": True},
        evidence=[],
        answer_mode="system_failure",
    )

    result = diagnostics_for(client, client_id)
    retrieval = result["breakdown"]["retrieval"]["details"]  # type: ignore[index]

    assert retrieval["zeroEvidenceCount"] == 0
    assert retrieval["selectedEvidenceCountTotal"] == 2
    assert result["systemFailureRate"] == 1.0


def test_diagnostics_excludes_revoked_exact_dependency_samples(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    client_id = create_test_client_record(client)
    db = client.app.state.app_state.db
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
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            organization_id, owner_user_id, source_entity_type, source_entity_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable
        ) VALUES('diag-document', ?, '诊断来源', '/tmp/diag.md', 'md', 'upload',
                 '将被撤销的诊断样本来源', '[]', '2026-05-03T00:00:01', ?,
                 'diagnostics-owner', 'document', 'diag-document',
                 'project_public', 'work', 'active', 1)
        """,
        (client_id, organization_id),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, imported_at, updated_at, organization_id,
            owner_user_id, source_entity_type, source_entity_id, visibility_scope,
            content_domain, lifecycle_status, is_searchable
        ) VALUES('diag-v2-document', ?, 'diag-document', '/tmp/diag.md', '/tmp/diag.md',
                 'diag.md', 'md', 'ready', '将被撤销的诊断样本来源',
                 '2026-05-03T00:00:01', '2026-05-03T00:00:01', ?,
                 'diagnostics-owner', 'document', 'diag-document',
                 'project_public', 'work', 'active', 1)
        """,
        (client_id, organization_id),
    )
    source_id = register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner="diagnostics-owner",
        client_id=client_id,
        user_id="diagnostics-owner",
        org_id=organization_id,
        sandbox_id=sandbox_id,
        visibility_scope="project_public",
        content="将被撤销的诊断样本来源",
        source_role="file",
        raw_reference="diag-v2-document",
        strict_4_required=False,
    )
    seed_assistant_message(
        client,
        client_id,
        suffix="01",
        retrieval_summary={"kernelSelectedEvidenceCount": 9},
        evidence=[],
    )
    db.run_in_transaction(
        lambda connection: replace_projection_dependencies_in_transaction(
            db,
            connection,
            projection_type="chat_message",
            projection_id="msg_assistant_diag_01",
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            authorized_at="2026-05-03T00:00:01",
            source_dependencies=(source_id,),
            authorization_purpose=SOURCE_GROUNDED_PURPOSE,
            entity_dependencies=(
                chat_message_projection_dependency(
                    db,
                    message_id="msg_user_diag_01",
                    client_id=client_id,
                ),
            ),
        )
    )
    db.execute(
        """
        UPDATE source_registry
        SET status = 'revoked', lifecycle_version = lifecycle_version + 1
        WHERE source_id = ?
        """,
        (source_id,),
    )

    retrieval = diagnostics_for(client, client_id)["breakdown"]["retrieval"]["details"]  # type: ignore[index]

    assert retrieval["selectedEvidenceCountTotal"] == 0
    assert retrieval["selectedEvidenceCountSources"] == {}
