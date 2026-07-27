from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
from docx import Document
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import DataCenterProposalDraftRecord
from app.services.business_command_gate import (
    BusinessActorAuthority,
    BusinessCommandCapability,
    BusinessCommandIntent,
    BusinessResourceAuthority,
    CommandDecisionCode,
    evaluate_business_command,
)
from app.services.business_scope import DirectIdParentProof, WorkspaceScope
from app.services.data_center_proposal import create_data_center_proposal_draft, get_data_center_proposal_draft
from app.services.sandbox_registry import set_sandbox_setting
from tests.verified_workspace import bind_verified_organization_identity


def _make_client(data_dir: Path) -> TestClient:
    return TestClient(create_app(data_dir), raise_server_exceptions=False)


def _workspace(client: TestClient, name: str, *, user_id: str = "user_owner") -> tuple[str, str]:
    response = client.post(
        "/api/v1/workspaces",
        json={"kind": "organization", "name": name, "cloudApiUrl": f"https://{name}.example.test"},
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    organization_id = f"org_{name.replace('-', '_')}"
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=organization_id,
        user_id=user_id,
        online=False,
    )
    return sandbox_id, organization_id


def _client_record(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "business-command-gate",
            "type": "公益组织",
            "intro": "统一写命令门真实 HTTP 合同",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _proposal(client: TestClient, client_id: str, *, source_refs: list[str] | None = None):
    return create_data_center_proposal_draft(
        client.app.state.app_state.db,
        scope_type="client",
        scope_id=client_id,
        client_id=client_id,
        page="workspace_chat",
        source_prompt="http-gate-test",
        draft=DataCenterProposalDraftRecord(
            kind="context_refresh",
            title=f"统一命令门草稿-{uuid4().hex[:8]}",
            summary="先重新核权，再采纳",
            rationale="避免旧编号成为长期通行证",
            sourceRefs=source_refs or [],
        ),
    )


def _seed_document(
    client: TestClient,
    tmp_path: Path,
    client_id: str,
    *,
    owner_user_id: str = "user_owner",
) -> tuple[str, Path]:
    document_id = f"doc_{uuid4().hex}"
    path = tmp_path / f"{document_id}.docx"
    document = Document()
    document.add_paragraph("旧版本正文")
    document.save(path)
    state = client.app.state.app_state
    scope_row = state.db.fetchone(
        "SELECT s.organization_id FROM clients c JOIN sandboxes s ON s.id = c.sandbox_id WHERE c.id = ?",
        (client_id,),
    )
    organization_id = str(scope_row["organization_id"] if scope_row else "")
    state.db.execute(
        """
        INSERT INTO documents(
            id, client_id, folder_id, title, path, original_source_path, kind, source,
            excerpt, tags_json, created_at, organization_id, owner_user_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, NULL, ?, ?, ?, 'docx', 'file', ?, '[]', datetime('now'), ?, ?,
                 'project_public', 'work', 'active', 1)
        """,
        (
            document_id,
            client_id,
            "命令门文档",
            str(path),
            str(path),
            "旧版本正文",
            organization_id,
            owner_user_id,
        ),
    )
    return document_id, path


def _headers(client_id: str, revision: str) -> dict[str, str]:
    return {"X-Yiyu-Client-Id": client_id, "If-Match": revision}


def _rebind_role(client: TestClient, sandbox_id: str, organization_id: str, role: str) -> None:
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=organization_id,
        user_id="user_owner",
        primary_role=role,
        online=False,
    )


def _revoke_actor(client: TestClient, sandbox_id: str, organization_id: str) -> None:
    state = client.app.state.app_state
    revoked = {
        "id": "user_owner",
        "organizationId": organization_id,
        "organizationName": organization_id,
        "email": "user_owner@example.test",
        "fullName": "已撤权用户",
        "primaryRole": "employee",
        "accountStatus": "disabled",
        "membershipStatus": "rejected",
    }
    serialized = json.dumps(revoked, ensure_ascii=False)
    set_sandbox_setting(state.db, sandbox_id, "cloud_session_user", serialized)
    set_sandbox_setting(state.db, sandbox_id, "cloud_session_user_snapshot", serialized)


def test_business_command_gate_denies_every_authority_dimension() -> None:
    active = WorkspaceScope("sandbox-a", "org-a")
    parent = DirectIdParentProof(active, "client", "client-a", True, True)
    actor = BusinessActorAuthority(
        user_id="user-a",
        role="employee",
        account_active=True,
        membership_active=True,
        capabilities=frozenset({BusinessCommandCapability.PROPOSAL_REVIEW}),
    )
    resource = BusinessResourceAuthority(
        scope=active,
        parent_proof=parent,
        client_id="client-a",
        lifecycle_active=True,
        source_revalidated=True,
        actual_revision="rev-1",
    )
    allowed = evaluate_business_command(
        active_scope=active,
        actor=actor,
        resource=resource,
        intent=BusinessCommandIntent(
            capability=BusinessCommandCapability.PROPOSAL_REVIEW,
            mutating=True,
            expected_client_id="client-a",
            expected_revision="rev-1",
        ),
    )
    assert allowed.allowed is True

    cases = [
        (BusinessActorAuthority("", "employee", True, True, actor.capabilities), resource, CommandDecisionCode.DENY_ACTOR_REQUIRED),
        (BusinessActorAuthority("user-a", "viewer", True, True, frozenset()), resource, CommandDecisionCode.DENY_CAPABILITY),
        (actor, BusinessResourceAuthority(**{**resource.__dict__, "source_revalidated": False}), CommandDecisionCode.DENY_SOURCE_REVALIDATION),
        (actor, BusinessResourceAuthority(**{**resource.__dict__, "scope": WorkspaceScope("sandbox-b", "org-a")}), CommandDecisionCode.DENY_SCOPE),
    ]
    for denied_actor, denied_resource, expected_code in cases:
        decision = evaluate_business_command(
            active_scope=active,
            actor=denied_actor,
            resource=denied_resource,
            intent=BusinessCommandIntent(
                capability=BusinessCommandCapability.PROPOSAL_REVIEW,
                mutating=True,
                expected_client_id="client-a",
                expected_revision="rev-1",
            ),
        )
        assert decision.allowed is False
        assert decision.code is expected_code

    for expected_client, expected_revision, code in (
        ("client-b", "rev-1", CommandDecisionCode.DENY_STALE_CLIENT),
        ("client-a", "", CommandDecisionCode.DENY_EXPECTED_REVISION_REQUIRED),
        ("client-a", "rev-old", CommandDecisionCode.DENY_REVISION_CONFLICT),
    ):
        decision = evaluate_business_command(
            active_scope=active,
            actor=actor,
            resource=resource,
            intent=BusinessCommandIntent(
                capability=BusinessCommandCapability.PROPOSAL_REVIEW,
                mutating=True,
                expected_client_id=expected_client,
                expected_revision=expected_revision,
            ),
        )
        assert decision.allowed is False
        assert decision.code is code


def test_proposal_mutation_revalidates_scope_actor_source_client_and_revision(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        sandbox_id, organization_id = _workspace(client, "proposal-gate")
        client_id = _client_record(client, "提案命令门客户")
        draft = _proposal(client, client_id)
        assert draft.revision
        endpoint = f"/api/v1/data-center/proposal-drafts/{draft.id}/mark-reviewed"

        assert client.post(endpoint, json={"note": "缺版本"}, headers={"X-Yiyu-Client-Id": client_id}).status_code == 409
        assert client.post(endpoint, json={"note": "旧版本"}, headers=_headers(client_id, "rev-stale")).status_code == 409

        other_client = _client_record(client, "切换后的另一个客户")
        assert client.post(endpoint, json={"note": "旧客户窗口"}, headers=_headers(other_client, draft.revision)).status_code == 409

        _rebind_role(client, sandbox_id, organization_id, "viewer")
        assert client.post(endpoint, json={"note": "错误查看者"}, headers=_headers(client_id, draft.revision)).status_code in {401, 403}
        _rebind_role(client, sandbox_id, organization_id, "employee")
        _revoke_actor(client, sandbox_id, organization_id)
        assert client.post(endpoint, json={"note": "撤权后的旧编号"}, headers=_headers(client_id, draft.revision)).status_code == 403

        denied_draft = get_data_center_proposal_draft(client.app.state.app_state.db, draft_id=draft.id)
        assert denied_draft is not None
        assert denied_draft.status == "draft"
        assert denied_draft.revision == draft.revision

        _rebind_role(client, sandbox_id, organization_id, "employee")
        success = client.post(endpoint, json={"note": "通过统一命令门"}, headers=_headers(client_id, draft.revision))
        assert success.status_code == 200, success.text
        assert success.json()["status"] == "reviewed"
        assert success.json()["revision"] != draft.revision

        source_id = f"source_{uuid4().hex}"
        source_draft = _proposal(client, client_id, source_refs=[source_id])
        state = client.app.state.app_state
        state.db.execute(
            """
            INSERT INTO source_registry(
                source_id, source_type, source_channel, client_id, org_id, sandbox_id,
                capture_time, visibility_scope, content_hash, status, created_at, updated_at
            ) VALUES(?, 'file', 'workspace', ?, ?, ?, datetime('now'), 'org', ?,
                     'superseded', datetime('now'), datetime('now'))
            """,
            (source_id, client_id, organization_id, sandbox_id, uuid4().hex),
        )
        source_denied = client.post(
            f"/api/v1/data-center/proposal-drafts/{source_draft.id}/reject",
            json={"reason": "来源已失效"},
            headers=_headers(client_id, source_draft.revision),
        )
        assert source_denied.status_code == 409, source_denied.text
        unchanged_source_draft = get_data_center_proposal_draft(state.db, draft_id=source_draft.id)
        assert unchanged_source_draft is not None
        assert unchanged_source_draft.status == "draft"
        assert unchanged_source_draft.revision == source_draft.revision

        foreign_draft = _proposal(client, client_id)
        _workspace(client, "proposal-foreign", user_id="user_foreign")
        cross = client.post(
            f"/api/v1/data-center/proposal-drafts/{foreign_draft.id}/reject",
            json={"reason": "跨沙箱"},
            headers=_headers(client_id, foreign_draft.revision),
        )
        assert cross.status_code == 404, cross.text
        unchanged_foreign_draft = get_data_center_proposal_draft(state.db, draft_id=foreign_draft.id)
        assert unchanged_foreign_draft is not None
        assert unchanged_foreign_draft.status == "draft"
        assert unchanged_foreign_draft.revision == foreign_draft.revision


def test_document_original_read_and_overwrite_use_same_gate_and_stable_revision(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    with _make_client(data_dir) as client:
        sandbox_id, organization_id = _workspace(client, "document-gate")
        client_id = _client_record(client, "文档命令门客户")
        document_id, path = _seed_document(client, tmp_path, client_id)

        opened = client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        )
        assert opened.status_code == 200, opened.text
        revision = str(opened.json()["revision"])
        assert opened.json()["clientId"] == client_id

        endpoint = f"/api/v1/documents/{document_id}/content"
        assert client.patch(endpoint, json={"title": "新标题", "content": "新正文"}, headers={"X-Yiyu-Client-Id": client_id}).status_code == 409
        assert client.patch(endpoint, json={"title": "新标题", "content": "新正文"}, headers=_headers(client_id, "rev-old")).status_code == 409
        other_client = _client_record(client, "文档切换后的客户")
        wrong_client_read = client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": other_client},
        )
        assert wrong_client_read.status_code == 409
        assert client.patch(endpoint, json={"title": "新标题", "content": "新正文"}, headers=_headers(other_client, revision)).status_code == 409
        assert "旧版本正文" in "\n".join(p.text for p in Document(path).paragraphs)

        _rebind_role(client, sandbox_id, organization_id, "viewer")
        assert client.patch(endpoint, json={"title": "新标题", "content": "新正文"}, headers=_headers(client_id, revision)).status_code in {401, 403}
        assert "旧版本正文" in "\n".join(p.text for p in Document(path).paragraphs)
        _rebind_role(client, sandbox_id, organization_id, "employee")
        success = client.patch(
            endpoint,
            json={"title": "经过命令门的新标题", "content": "经过命令门的新正文"},
            headers=_headers(client_id, revision),
        )
        assert success.status_code == 200, success.text
        assert success.json()["revision"] != revision
        assert "经过命令门的新正文" in "\n".join(p.text for p in Document(path).paragraphs)

        state = client.app.state.app_state
        state.db.execute("UPDATE documents SET lifecycle_status = 'revoked' WHERE id = ?", (document_id,))
        assert client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        ).status_code == 409

        state.db.execute("UPDATE documents SET lifecycle_status = 'active' WHERE id = ?", (document_id,))
        stable = client.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        )
        assert stable.status_code == 200
        stable_revision = str(stable.json()["revision"])

    with _make_client(data_dir) as restarted:
        reopened = restarted.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        )
        assert reopened.status_code == 200, reopened.text
        assert reopened.json()["revision"] == stable_revision
        saved = restarted.patch(
            f"/api/v1/documents/{document_id}/content",
            json={"title": "重启后保存", "content": "重启后仍按版本保存"},
            headers=_headers(client_id, stable_revision),
        )
        assert saved.status_code == 200, saved.text

        _workspace(restarted, "document-foreign", user_id="user_foreign")
        assert restarted.get(
            f"/api/v1/documents/{document_id}/text",
            headers={"X-Yiyu-Client-Id": client_id},
        ).status_code == 404


def test_proposal_adoption_revalidates_the_pre_restart_revision(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    with _make_client(data_dir) as client:
        _workspace(client, "proposal-restart")
        client_id = _client_record(client, "重启后的提案客户")
        draft = _proposal(client, client_id)
        revision = str(draft.revision or "")
        assert revision

    with _make_client(data_dir) as restarted:
        endpoint = f"/api/v1/data-center/proposal-drafts/{draft.id}/promote"
        without_revision = restarted.post(
            endpoint,
            json={"promoteTo": "proposal_record", "createdBy": "user_owner", "note": "重启后采纳"},
            headers={"X-Yiyu-Client-Id": client_id},
        )
        assert without_revision.status_code == 409, without_revision.text
        adopted = restarted.post(
            endpoint,
            json={"promoteTo": "proposal_record", "createdBy": "user_owner", "note": "重启后采纳"},
            headers=_headers(client_id, revision),
        )
        assert adopted.status_code == 200, adopted.text
        assert adopted.json()["draft"]["status"] == "promoted"
        assert adopted.json()["draft"]["revision"] != revision
