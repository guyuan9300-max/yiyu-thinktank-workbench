from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.data_gap_compensation_contract import CAPABILITY_ID, CONTRACT_VERSION
from app.services.sandbox_registry import get_active_sandbox_id


def test_data_gap_compensation_is_advertised_as_blocked_and_header_is_required(tmp_path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        registry = client.get("/api/v1/tool-registry")
        assert registry.status_code == 200, registry.text
        tool = next(
            item for item in registry.json()["tools"]
            if item["tool_name"] == "data_gaps.compensate"
        )
        assert tool["status"] == "blocked"
        assert "required" in tool["input_schema"]["Idempotency-Key"]
        assert tool["writes_to"] == []

        created = client.post(
            "/api/v1/clients",
            json={
                "name": "必填请求头测试客户",
                "alias": "请求头测试",
                "domain": "架构验证",
                "type": "client",
                "intro": "仅用于隔离负向测试",
                "stage": "active",
            },
        )
        assert created.status_code == 200, created.text
        response = client.post(
            f"/api/v1/clients/{created.json()['id']}/data-gaps/compensate",
            json={},
            headers={"X-Actor-Type": "human", "X-Actor-Id": "user-a"},
        )
        assert response.status_code == 422


def test_compensation_route_requires_full_scope_but_never_writes_without_authority_schema(
    tmp_path,
) -> None:
    """The public route must reject before any legacy gap/evidence write occurs."""

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        state = client.app.state.app_state
        db = state.db
        sandbox_id = get_active_sandbox_id(db)
        db.execute(
            "UPDATE sandboxes SET organization_id=? WHERE id=?",
            ("org-compensation-test", sandbox_id),
        )
        created_client = client.post(
            "/api/v1/clients",
            json={
                "name": "补证隔离测试客户",
                "alias": "补证测试",
                "domain": "架构验证",
                "type": "client",
                "intro": "仅用于隔离负向测试",
                "stage": "active",
            },
        )
        assert created_client.status_code == 200, created_client.text
        client_id = str(created_client.json()["id"])
        source_id = "src-compensation-authority-test"
        db.execute(
            """
            INSERT INTO source_registry(
                source_id, source_type, source_channel, client_id, org_id, sandbox_id,
                capture_time, visibility_scope, content_hash, status,
                lifecycle_version, created_at, updated_at
            ) VALUES(
                ?, 'file', 'workspace', ?, ?, ?,
                '2026-07-22T07:00:00Z', 'org', 'isolated-content-hash', 'active',
                1, '2026-07-22T07:00:00Z', '2026-07-22T07:00:00Z'
            )
            """,
            (source_id, client_id, "org-compensation-test", sandbox_id),
        )
        before_gaps = int(db.scalar("SELECT COUNT(*) FROM data_gaps") or 0)
        before_cards = int(db.scalar("SELECT COUNT(*) FROM external_evidence_cards") or 0)

        payload = {
            "scope_receipt": {
                "contract_version": CONTRACT_VERSION,
                "issuer_version": "issuer-not-yet-trusted",
                "authority_receipt_id": "scope-receipt-isolated-test",
                "authority_receipt_version": "authority-v1",
                "authority_signature": "caller-content-digest-is-not-authority",
                "sandbox_id": sandbox_id,
                "organization_id": "org-compensation-test",
                "client_id": client_id,
                "project_id": "",
                "actor_id": "user-compensation-test",
                "capability_id": CAPABILITY_ID,
                "allowed_source_ids": [source_id],
                "expected_sources": [
                    {
                        "source_id": source_id,
                        "lifecycle_version": 1,
                        "content_hash": "isolated-content-hash",
                    }
                ],
                "acl_generation": "acl-isolated-1",
                "knowledge_cutoff": "2026-07-22T08:00:00Z",
                "request_generation": 1,
            },
            "candidate_item_ids": ["candidate-isolated-test"],
            "candidate_source_bindings": [
                {
                    "candidate_item_id": "candidate-isolated-test",
                    "source_id": source_id,
                }
            ],
        }
        response = client.post(
            f"/api/v1/clients/{client_id}/data-gaps/compensate",
            json=payload,
            headers={
                "X-Actor-Type": "human",
                "X-Actor-Id": "user-compensation-test",
                "Idempotency-Key": "isolated-compensation-key",
            },
        )

        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "DATA_GAP_AUTHORITY_SCHEMA_UNREADY"
        assert int(db.scalar("SELECT COUNT(*) FROM data_gaps") or 0) == before_gaps
        assert int(db.scalar("SELECT COUNT(*) FROM external_evidence_cards") or 0) == before_cards


def test_compensation_route_rejects_legacy_body_before_business_write(tmp_path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        created_client = client.post(
            "/api/v1/clients",
            json={
                "name": "旧请求隔离测试客户",
                "alias": "旧请求测试",
                "domain": "架构验证",
                "type": "client",
                "intro": "仅用于隔离负向测试",
                "stage": "active",
            },
        )
        assert created_client.status_code == 200, created_client.text
        client_id = str(created_client.json()["id"])
        response = client.post(
            f"/api/v1/clients/{client_id}/data-gaps/compensate",
            json={},
            headers={
                "X-Actor-Type": "human",
                "X-Actor-Id": "user-legacy",
                "Idempotency-Key": "legacy-key",
            },
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "INVALID_COMPENSATION_REQUEST"
