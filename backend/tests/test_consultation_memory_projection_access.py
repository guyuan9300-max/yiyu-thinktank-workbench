from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app import main as app_main
from app.db import Database
from app.services import document_materialization_receipts
from app.services.data_center_access import DataCenterAccessContext
from app.services.memory_foundation import read_authorized_client_memory_fact_rows
from app.services.sandbox_registry import (
    activate_sandbox,
    ensure_organization_sandbox_for_session,
    set_sandbox_setting,
)


NOW = "2026-07-20T12:00:00+00:00"
CLIENT_ID = "client-consultation-projection"
SANDBOX_ID = "sandbox-consultation-projection"
ORGANIZATION_ID = "org-consultation-projection"
VIEWER_ID = "user-consultation-requester"


class _PayloadResponse:
    headers: dict[str, str] = {}

    def __init__(self, payload: object, *, status_code: int = 200) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)
        self.content = self.text.encode("utf-8")

    def json(self) -> object:
        return self._payload


def _seed_workspace(db: Database) -> None:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, organization_name,
            created_at, updated_at
        ) VALUES(?, 'organization', '咨询投影测试沙箱', 'active', ?, '咨询投影测试组织', ?, ?)
        """,
        (SANDBOX_ID, ORGANIZATION_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '咨询投影测试客户', '', '', '', '', 'active', ?, ?)
        """,
        (CLIENT_ID, SANDBOX_ID, NOW, NOW),
    )


def _insert_fact(
    db: Database,
    fact_id: str,
    marker: str,
    *,
    sandbox_id: str = SANDBOX_ID,
    organization_id: str = ORGANIZATION_ID,
    owner_user_id: str = VIEWER_ID,
    visibility_scope: str = "project_public",
    lifecycle_status: str = "active",
) -> None:
    db.execute(
        """
        INSERT INTO memory_facts(
            id, scope_type, scope_id, sandbox_id, organization_id,
            department_id, department_ids_json, owner_user_id,
            source_entity_type, source_entity_id, visibility_scope,
            content_domain, lifecycle_status, fact_key, fact_value,
            source_type, source_id, confidence, freshness,
            evidence_refs_json, created_at, updated_at
        ) VALUES(
            ?, 'client', ?, ?, ?, '', '[]', ?, '', '', ?,
            'work', ?, 'consultation-test', ?, 'conversation', ?, 0.9, 1.0,
            '[]', ?, ?
        )
        """,
        (
            fact_id,
            CLIENT_ID,
            sandbox_id,
            organization_id,
            owner_user_id,
            visibility_scope,
            lifecycle_status,
            marker,
            fact_id,
            NOW,
            NOW,
        ),
    )


def _context(**overrides: str) -> DataCenterAccessContext:
    return DataCenterAccessContext(
        sandbox_id=overrides.get("sandbox_id", SANDBOX_ID),
        organization_id=overrides.get("organization_id", ORGANIZATION_ID),
        viewer_user_id=overrides.get("viewer_user_id", VIEWER_ID),
        role="employee",
        include_personal=False,
        include_inactive=False,
    )


def test_consultation_projection_excludes_inactive_foreign_and_private_memory_facts(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    _insert_fact(db, "fact-authorized", "允许进入咨询沉淀")
    _insert_fact(db, "fact-inactive", "非激活不得进入", lifecycle_status="inactive")
    _insert_fact(db, "fact-foreign-sandbox", "其他沙箱不得进入", sandbox_id="sandbox-other")
    _insert_fact(db, "fact-foreign-org", "其他组织不得进入", organization_id="org-other")
    _insert_fact(db, "fact-foreign-owner", "其他所有者不得进入", owner_user_id="user-other")
    _insert_fact(db, "fact-private", "私密事实不得进入", visibility_scope="private")

    rows = read_authorized_client_memory_fact_rows(db, CLIENT_ID, _context(), limit=20)

    assert [str(row["id"]) for row in rows] == ["fact-authorized"]
    assert [str(row["fact_value"]) for row in rows] == ["允许进入咨询沉淀"]


def test_consultation_projection_fails_closed_when_client_workspace_does_not_match(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    _insert_fact(db, "fact-authorized", "不应跨组织出现")

    assert read_authorized_client_memory_fact_rows(
        db,
        CLIENT_ID,
        _context(organization_id="org-other"),
        limit=20,
    ) == []


@pytest.mark.parametrize("receipt_failure", [False, True], ids=["committed", "receipt_rollback"])
def test_process_pending_consultation_writes_only_authorized_memory_to_markdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    receipt_failure: bool,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    state.ai = None

    cloud_url = "https://consultation-projection.example.test"
    workspace = ensure_organization_sandbox_for_session(
        state.db,
        organization_id=ORGANIZATION_ID,
        organization_name="咨询投影测试组织",
        cloud_api_url=cloud_url,
        cloud_instance_id="cloud-consultation-projection",
    )
    sandbox_id = workspace.id
    session_user = {
        "id": VIEWER_ID,
        "organizationId": ORGANIZATION_ID,
        "organizationName": "咨询投影测试组织",
        "email": "consultation-projection@example.test",
        "fullName": "咨询发起人",
        "primaryRole": "employee",
        "accountStatus": "approved",
        "membershipStatus": "approved",
    }
    set_sandbox_setting(state.db, sandbox_id, "cloud_access_token", "test-token")
    set_sandbox_setting(state.db, sandbox_id, "cloud_refresh_token", "test-refresh")
    set_sandbox_setting(
        state.db,
        sandbox_id,
        "cloud_session_user",
        json.dumps(session_user, ensure_ascii=False),
    )
    set_sandbox_setting(
        state.db,
        sandbox_id,
        "cloud_session_user_snapshot",
        json.dumps(session_user, ensure_ascii=False),
    )
    activate_sandbox(state.db, sandbox_id)
    state.db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '咨询投影端到端客户', '', '', '', '', 'active', ?, ?)
        """,
        (CLIENT_ID, sandbox_id, NOW, NOW),
    )

    markers = {
        "authorized": "允许进入最终咨询文档",
        "inactive": "非激活出现在最终文档即失败",
        "sandbox": "其他沙箱出现在最终文档即失败",
        "organization": "其他组织出现在最终文档即失败",
        "owner": "其他所有者出现在最终文档即失败",
        "private": "私密事实出现在最终文档即失败",
    }
    _insert_fact(
        state.db,
        "endpoint-authorized",
        markers["authorized"],
        sandbox_id=sandbox_id,
    )
    _insert_fact(
        state.db,
        "endpoint-inactive",
        markers["inactive"],
        sandbox_id=sandbox_id,
        lifecycle_status="inactive",
    )
    _insert_fact(
        state.db,
        "endpoint-foreign-sandbox",
        markers["sandbox"],
        sandbox_id="sandbox-other",
    )
    _insert_fact(
        state.db,
        "endpoint-foreign-organization",
        markers["organization"],
        sandbox_id=sandbox_id,
        organization_id="org-other",
    )
    _insert_fact(
        state.db,
        "endpoint-foreign-owner",
        markers["owner"],
        sandbox_id=sandbox_id,
        owner_user_id="user-other",
    )
    _insert_fact(
        state.db,
        "endpoint-private",
        markers["private"],
        sandbox_id=sandbox_id,
        visibility_scope="private",
    )

    request_payload: dict[str, Any] = {
        "id": "consultation-request-projection",
        "answerId": "consultation-answer-projection",
        "organizationId": ORGANIZATION_ID,
        "target": "vector_memory",
        "status": "pending",
        "requestedByUserId": VIEWER_ID,
        "requestedByName": "咨询发起人",
        "clientId": CLIENT_ID,
        "clientName": "咨询投影端到端客户",
        "question": "请结合授权事实给出建议",
        "answer": "这是咨询答案正文。",
        "createdAt": NOW,
        "updatedAt": NOW,
    }

    def fake_http_request(method: str, url: str, **kwargs: Any) -> _PayloadResponse:
        assert url.startswith(cloud_url)
        path = url.removeprefix(cloud_url)
        if method == "GET" and path == "/api/v1/auth/me":
            return _PayloadResponse(session_user)
        if method == "GET" and path == "/api/v1/consultation/knowledge-requests":
            return _PayloadResponse([request_payload])
        if method == "GET" and path == "/api/v1/link-import-requests":
            return _PayloadResponse([])
        if method == "POST" and path == "/api/v1/consultation/knowledge-requests/consultation-request-projection/status":
            body = kwargs.get("json")
            assert isinstance(body, dict)
            return _PayloadResponse(
                {
                    **request_payload,
                    "status": body["status"],
                    "errorMessage": body.get("errorMessage") or None,
                    "localDocumentId": body.get("localDocumentId"),
                    "localDocumentPath": body.get("localDocumentPath"),
                    "completedAt": NOW if body["status"] == "completed" else None,
                    "updatedAt": NOW,
                }
            )
        raise AssertionError(f"unexpected cloud request: {method} {path}")

    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)
    if receipt_failure:
        def fail_materialization_receipt(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("forced materialization receipt failure")

        monkeypatch.setattr(
            document_materialization_receipts,
            "publish_document_materialization_receipt",
            fail_materialization_receipt,
        )

    response = TestClient(app).post(
        "/api/v1/consultation/knowledge-requests/process-pending"
    )

    assert response.status_code == 200, response.text
    if receipt_failure:
        assert response.json()["completedCount"] == 0
        assert response.json()["failedCount"] == 1
        for table_name in (
            "documents",
            "v2_documents",
            "knowledge_documents",
            "source_registry",
            "document_materialization_receipts",
        ):
            count = state.db.scalar(
                f"SELECT COUNT(*) FROM {table_name} WHERE client_id = ?",
                (CLIENT_ID,),
            )
            assert count == 0, table_name
        failed_root = state.data_dir / "client_workspace" / CLIENT_ID / "_failed_generated"
        assert len(list(failed_root.glob("*.md"))) == 1
        return

    assert response.json()["completedCount"] == 1
    row = state.db.fetchone(
        """
        SELECT id, path, organization_id, owner_user_id, visibility_scope
        FROM documents
        WHERE client_id = ? AND source = 'consultation_knowledge_memory'
        ORDER BY created_at DESC
        LIMIT 1
    """,
        (CLIENT_ID,),
    )
    assert row is not None
    assert str(row["organization_id"]) == ORGANIZATION_ID
    assert str(row["owner_user_id"]) == VIEWER_ID
    assert str(row["visibility_scope"]) == "project_public"
    assert state.db.scalar(
        "SELECT COUNT(*) FROM document_materialization_receipts WHERE client_id = ? AND document_id = ?",
        (CLIENT_ID, str(row["id"])),
    ) == 1
    markdown = Path(str(row["path"])).read_text(encoding="utf-8")
    assert markers["authorized"] in markdown
    for forbidden_key in ("inactive", "sandbox", "organization", "owner", "private"):
        assert markers[forbidden_key] not in markdown
