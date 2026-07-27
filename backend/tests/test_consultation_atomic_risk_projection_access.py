from __future__ import annotations

import sys
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app import main as app_main
from app.db import Database
from app.services.consultation_context_access import (
    read_authorized_consultation_atomic_facts,
    read_authorized_consultation_risk_signals,
)
from app.services.data_center_access import DataCenterAccessContext
from app.services.source_registry_store import register_source
from app.services.sandbox_registry import (
    activate_sandbox,
    ensure_organization_sandbox_for_session,
    set_sandbox_setting,
)
from tests.test_narrative_mirror_reauthorization import _seed_public_document


NOW = "2026-07-20T12:00:00+00:00"
CLIENT_ID = "client-consultation-authority"
SANDBOX_ID = "sandbox-consultation-authority"
ORGANIZATION_ID = "org-consultation-authority"
VIEWER_ID = "user-consultation-authority"


def _seed_workspace(db: Database) -> None:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, cloud_instance_id, organization_id,
            organization_name, created_at, updated_at
        ) VALUES(?, 'organization', '咨询来源授权测试', 'active', 'cloud-consultation',
                 ?, '咨询来源授权组织', ?, ?)
        """,
        (SANDBOX_ID, ORGANIZATION_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '咨询来源授权客户', '', '', '', '', 'active', ?, ?)
        """,
        (CLIENT_ID, SANDBOX_ID, NOW, NOW),
    )


def _seed_document_source(db: Database, suffix: str) -> tuple[str, str]:
    document_id = f"document-{suffix}"
    v2_document_id = f"v2-document-{suffix}"
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            organization_id, owner_user_id, source_entity_type, source_entity_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, ?, ?, 'md', 'upload', ?, '[]', ?, ?, ?, 'document', ?,
                 'project_public', 'work', 'active', 1)
        """,
        (
            document_id,
            CLIENT_ID,
            suffix,
            f"/tmp/{suffix}.md",
            suffix,
            NOW,
            ORGANIZATION_ID,
            VIEWER_ID,
            document_id,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, imported_at, updated_at, organization_id,
            owner_user_id, source_entity_type, source_entity_id, visibility_scope,
            content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, ?, ?, ?, ?, 'md', 'ready', ?, ?, ?, ?, ?, 'document', ?,
                 'project_public', 'work', 'active', 1)
        """,
        (
            v2_document_id,
            CLIENT_ID,
            document_id,
            f"/tmp/{suffix}.md",
            f"/tmp/{suffix}.md",
            f"{suffix}.md",
            suffix,
            NOW,
            NOW,
            ORGANIZATION_ID,
            VIEWER_ID,
            document_id,
        ),
    )
    source_id = register_source(
        db,
        source_type="workbench_file",
        source_channel="workbench_upload",
        source_owner=VIEWER_ID,
        client_id=CLIENT_ID,
        user_id=VIEWER_ID,
        org_id=ORGANIZATION_ID,
        sandbox_id=SANDBOX_ID,
        cloud_instance_id="cloud-consultation",
        visibility_scope="project_public",
        content=suffix,
        source_role="client_official",
        raw_reference=v2_document_id,
        strict_4_required=False,
    )
    return source_id, v2_document_id


def _seed_atomic_fact(db: Database, fact_id: str, marker: str, source_id: str | None) -> None:
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, evidence_text, verification_status,
            status, created_at, updated_at
        ) VALUES(?, ?, '客户', '特征', ?, ?, 0.9, ?, ?, 'verified', 'active', ?, ?)
        """,
        (fact_id, CLIENT_ID, marker, marker, source_id, marker, NOW, NOW),
    )


def _set_fact_registry_source(db: Database, fact_id: str, source_registry_id: str) -> None:
    columns = {str(row["name"]) for row in db.fetchall("PRAGMA table_info(atomic_facts)")}
    if "source_registry_id" not in columns:
        db.execute("ALTER TABLE atomic_facts ADD COLUMN source_registry_id TEXT")
    db.execute(
        "UPDATE atomic_facts SET source_registry_id = ? WHERE id = ?",
        (source_registry_id, fact_id),
    )


def _seed_risk(
    db: Database,
    risk_id: str,
    marker: str,
    *,
    source_type: str,
    source_id: str,
) -> None:
    db.execute(
        """
        INSERT INTO risk_signals(
            id, client_id, signal_kind, title, description, severity,
            source_type, source_id, captured_at, status, created_at, updated_at
        ) VALUES(?, ?, 'consultation-test', ?, ?, 'high', ?, ?, ?, 'active', ?, ?)
        """,
        (risk_id, CLIENT_ID, marker, marker, source_type, source_id, NOW, NOW, NOW),
    )


def _access(**overrides: str) -> DataCenterAccessContext:
    return DataCenterAccessContext(
        sandbox_id=overrides.get("sandbox_id", SANDBOX_ID),
        organization_id=overrides.get("organization_id", ORGANIZATION_ID),
        viewer_user_id=overrides.get("viewer_user_id", VIEWER_ID),
        role="employee",
    )


def _markers(rows: list[object], key: str) -> list[str]:
    return [str(row[key]) for row in rows]  # type: ignore[index]


class _PayloadResponse:
    headers: dict[str, str] = {}

    def __init__(self, payload: object) -> None:
        self.status_code = 200
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)
        self.content = self.text.encode("utf-8")

    def json(self) -> object:
        return self._payload


def test_consultation_atomic_and_risk_readers_require_current_authority_and_exact_scope(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "app.db")
    _seed_workspace(db)
    source_ok, document_ok = _seed_document_source(db, "授权来源")
    # Consultation may use a non-private organization source when the shared
    # document itself is visible to this exact viewer.
    db.execute(
        "UPDATE source_registry SET visibility_scope = 'org' WHERE source_id = ?",
        (source_ok,),
    )
    source_wrong_sandbox, document_wrong_sandbox = _seed_document_source(db, "跨沙箱来源")
    source_wrong_org, document_wrong_org = _seed_document_source(db, "跨组织来源")
    source_private, document_private = _seed_document_source(db, "私密来源")
    db.execute(
        "UPDATE source_registry SET sandbox_id = 'sandbox-other' WHERE source_id = ?",
        (source_wrong_sandbox,),
    )
    db.execute(
        "UPDATE source_registry SET org_id = 'org-other' WHERE source_id = ?",
        (source_wrong_org,),
    )
    db.execute(
        "UPDATE source_registry SET visibility_scope = 'private' WHERE source_id = ?",
        (source_private,),
    )

    _seed_atomic_fact(db, "fact-authorized", "授权事实", document_ok)
    _seed_atomic_fact(db, "fact-no-source", "无来源生成事实", None)
    _seed_atomic_fact(db, "fact-wrong-sandbox", "跨沙箱事实", document_wrong_sandbox)
    _seed_atomic_fact(db, "fact-wrong-org", "跨组织事实", document_wrong_org)
    _seed_atomic_fact(db, "fact-private-source", "私密来源事实", document_private)
    _set_fact_registry_source(db, "fact-authorized", source_ok)
    _set_fact_registry_source(db, "fact-wrong-sandbox", source_wrong_sandbox)
    _set_fact_registry_source(db, "fact-wrong-org", source_wrong_org)
    _set_fact_registry_source(db, "fact-private-source", source_private)
    _seed_risk(
        db,
        "risk-authorized",
        "授权风险",
        source_type="atomic_fact",
        source_id="fact-authorized",
    )
    _seed_risk(
        db,
        "risk-no-source",
        "无来源事实风险",
        source_type="atomic_fact",
        source_id="fact-no-source",
    )
    _seed_risk(
        db,
        "risk-unsupported-adapter",
        "未知来源类型风险",
        source_type="manual",
        source_id="manual-object",
    )

    facts = read_authorized_consultation_atomic_facts(
        db,
        client_id=CLIENT_ID,
        access_context=_access(),
        limit=20,
    )
    risks = read_authorized_consultation_risk_signals(
        db,
        client_id=CLIENT_ID,
        access_context=_access(),
        limit=20,
    )
    assert _markers(facts, "value_text") == ["授权事实"]
    assert _markers(risks, "title") == ["授权风险"]
    assert read_authorized_consultation_atomic_facts(
        db,
        client_id=CLIENT_ID,
        access_context=_access(sandbox_id="sandbox-other"),
        limit=20,
    ) == []
    assert read_authorized_consultation_risk_signals(
        db,
        client_id=CLIENT_ID,
        access_context=_access(organization_id="org-other"),
        limit=20,
    ) == []
    assert read_authorized_consultation_atomic_facts(
        db,
        client_id=CLIENT_ID,
        access_context=_access(viewer_user_id="user-other"),
        limit=20,
    ) == []

    db.execute(
        "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
        (NOW, source_ok),
    )
    assert read_authorized_consultation_atomic_facts(
        db,
        client_id=CLIENT_ID,
        access_context=_access(),
        limit=20,
    ) == []
    assert read_authorized_consultation_risk_signals(
        db,
        client_id=CLIENT_ID,
        access_context=_access(),
        limit=20,
    ) == []
    db.conn.close()

    restarted = Database(tmp_path / "app.db")
    assert read_authorized_consultation_atomic_facts(
        restarted,
        client_id=CLIENT_ID,
        access_context=_access(),
        limit=20,
    ) == []
    assert read_authorized_consultation_risk_signals(
        restarted,
        client_id=CLIENT_ID,
        access_context=_access(),
        limit=20,
    ) == []
    restarted.conn.close()


def test_process_pending_consultation_reauthorizes_atomic_facts_and_risks_now_and_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    data_dir = tmp_path / "data"
    app = app_main.create_app(data_dir)
    state = app.state.app_state
    state.ai = None
    cloud_url = "https://consultation-authority.example.test"
    workspace = ensure_organization_sandbox_for_session(
        state.db,
        organization_id=ORGANIZATION_ID,
        organization_name="咨询来源授权组织",
        cloud_api_url=cloud_url,
        cloud_instance_id="cloud-consultation-authority",
    )
    session_user = {
        "id": VIEWER_ID,
        "organizationId": ORGANIZATION_ID,
        "organizationName": "咨询来源授权组织",
        "email": "consultation-authority@example.test",
        "fullName": "咨询来源审查人",
        "primaryRole": "employee",
        "accountStatus": "approved",
        "membershipStatus": "approved",
    }
    set_sandbox_setting(state.db, workspace.id, "cloud_access_token", "test-token")
    set_sandbox_setting(state.db, workspace.id, "cloud_refresh_token", "test-refresh")
    set_sandbox_setting(
        state.db,
        workspace.id,
        "cloud_session_user",
        json.dumps(session_user, ensure_ascii=False),
    )
    set_sandbox_setting(
        state.db,
        workspace.id,
        "cloud_session_user_snapshot",
        json.dumps(session_user, ensure_ascii=False),
    )
    activate_sandbox(state.db, workspace.id)
    state.db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '咨询来源端到端客户', '', '', '', '', 'active', ?, ?)
        """,
        (CLIENT_ID, workspace.id, NOW, NOW),
    )

    active_request: dict[str, object] = {}
    completed_paths: list[str] = []

    def set_request(request_id: str) -> None:
        active_request.clear()
        active_request.update(
            {
                "id": request_id,
                "answerId": f"answer-{request_id}",
                "organizationId": ORGANIZATION_ID,
                "target": "vector_memory",
                "status": "pending",
                "requestedByUserId": VIEWER_ID,
                "requestedByName": "咨询来源审查人",
                "clientId": CLIENT_ID,
                "clientName": "咨询来源端到端客户",
                "question": "请结合授权事实和风险给出建议",
                "answer": "这是咨询答案正文。",
                "createdAt": NOW,
                "updatedAt": NOW,
            }
        )

    def fake_http_request(method: str, url: str, **kwargs: object) -> _PayloadResponse:
        assert url.startswith(cloud_url)
        path = url.removeprefix(cloud_url)
        if method == "GET" and path == "/api/v1/auth/me":
            return _PayloadResponse(session_user)
        if method == "GET" and path == "/api/v1/consultation/knowledge-requests":
            return _PayloadResponse([dict(active_request)])
        if method == "GET" and path == "/api/v1/link-import-requests":
            return _PayloadResponse([])
        if method == "POST" and path.endswith("/status"):
            body = kwargs.get("json")
            assert isinstance(body, dict)
            if body.get("status") == "completed":
                completed_paths.append(str(body.get("localDocumentPath") or ""))
            return _PayloadResponse(
                {
                    **active_request,
                    "status": body.get("status"),
                    "errorMessage": body.get("errorMessage"),
                    "localDocumentId": body.get("localDocumentId"),
                    "localDocumentPath": body.get("localDocumentPath"),
                    "completedAt": NOW if body.get("status") == "completed" else None,
                    "updatedAt": NOW,
                }
            )
        raise AssertionError(f"unexpected cloud request: {method} {path}")

    monkeypatch.setattr(app_main.httpx, "request", fake_http_request)

    with TestClient(app, raise_server_exceptions=False) as client:
        source_id = _seed_public_document(
            client,
            client_id=CLIENT_ID,
            sandbox_id=workspace.id,
            organization_id=ORGANIZATION_ID,
            owner_user_id=VIEWER_ID,
        )
        _seed_atomic_fact(
            state.db,
            "fact-endpoint-authorized",
            "授权事实进入咨询文档",
            "v2-document-narrative-revoke",
        )
        _set_fact_registry_source(state.db, "fact-endpoint-authorized", source_id)
        _seed_atomic_fact(
            state.db,
            "fact-endpoint-no-source",
            "无来源事实不得进入咨询文档",
            None,
        )
        _seed_risk(
            state.db,
            "risk-endpoint-authorized",
            "授权风险进入咨询文档",
            source_type="atomic_fact",
            source_id="fact-endpoint-authorized",
        )
        _seed_risk(
            state.db,
            "risk-endpoint-no-source",
            "无来源风险不得进入咨询文档",
            source_type="atomic_fact",
            source_id="fact-endpoint-no-source",
        )

        set_request("consultation-authority-before-revoke")
        response = client.post("/api/v1/consultation/knowledge-requests/process-pending")
        assert response.status_code == 200, response.text
        before_revoke = Path(completed_paths[-1]).read_text(encoding="utf-8")
        assert "授权事实进入咨询文档" in before_revoke
        assert "授权风险进入咨询文档" in before_revoke
        assert "无来源事实不得进入咨询文档" not in before_revoke
        assert "无来源风险不得进入咨询文档" not in before_revoke

        state.db.execute(
            "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
            (NOW, source_id),
        )
        set_request("consultation-authority-current-process")
        response = client.post("/api/v1/consultation/knowledge-requests/process-pending")
        assert response.status_code == 200, response.text
        current_process = Path(completed_paths[-1]).read_text(encoding="utf-8")
        assert "授权事实进入咨询文档" not in current_process
        assert "授权风险进入咨询文档" not in current_process

    restarted_app = app_main.create_app(data_dir)
    restarted_app.state.app_state.ai = None
    set_request("consultation-authority-after-restart")
    with TestClient(restarted_app, raise_server_exceptions=False) as restarted:
        response = restarted.post("/api/v1/consultation/knowledge-requests/process-pending")
        assert response.status_code == 200, response.text
        after_restart = Path(completed_paths[-1]).read_text(encoding="utf-8")
        assert "授权事实进入咨询文档" not in after_restart
        assert "授权风险进入咨询文档" not in after_restart
