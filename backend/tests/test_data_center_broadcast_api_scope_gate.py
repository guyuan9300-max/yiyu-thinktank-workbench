from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app  # noqa: E402
from app.services import data_center_broadcast  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


def _create_workspace(client: TestClient, name: str, *, verified: bool = True) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": name,
            "cloudApiUrl": f"https://{name}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    if verified:
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id=f"org_{name.replace('-', '_')}",
            online=False,
        )
    return sandbox_id


def _create_client(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "broadcast-api-scope-gate",
            "type": "公益组织",
            "intro": "广播入口作用域动态负向测试",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _activate_workspace(client: TestClient, sandbox_id: str) -> None:
    response = client.post(f"/api/v1/workspaces/{sandbox_id}/activate")
    assert response.status_code == 200, response.text


def _manual_payload(client_id: str) -> dict[str, object]:
    return {
        "clientId": client_id,
        "syncNarrative": False,
        "syncThoughts": False,
        "syncPortrait": True,
        "syncSelfVerify": False,
    }


def test_known_client_in_another_sandbox_cannot_start_broadcast(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_a = _create_workspace(client, "broadcast-a")
        client_a = _create_client(client, "当前空间客户")
        _create_workspace(client, "broadcast-b")
        client_b = _create_client(client, "另一个空间客户")
        _activate_workspace(client, sandbox_a)

        response = client.post(
            "/api/v1/system/broadcast-data-changed",
            json=_manual_payload(client_b),
        )

        assert response.status_code in {403, 404}, response.text
        db = client.app.state.app_state.db
        assert db.fetchone(
            "SELECT id FROM knowledge_jobs WHERE client_id = ?",
            (client_b,),
        ) is None
        assert db.fetchone(
            "SELECT id FROM knowledge_jobs WHERE client_id = ?",
            (client_a,),
        ) is None


@pytest.mark.parametrize(
    ("field", "forged_value"),
    [
        ("scope", "forged-source"),
        ("organizationId", "org-forged"),
        ("sandboxId", "sandbox-forged"),
        ("projectId", "project-forged"),
        ("inputVersion", "version-forged"),
        ("jobId", "job-forged"),
        ("idempotencyKey", "idempotency-forged"),
    ],
)
def test_caller_cannot_forge_persisted_broadcast_identity(
    field: str,
    forged_value: str,
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, f"forged-{field.lower()}")
        client_id = _create_client(client, f"伪造字段-{field}")
        payload = _manual_payload(client_id)
        payload[field] = forged_value

        response = client.post("/api/v1/system/broadcast-data-changed", json=payload)

        assert response.status_code == 400, response.text
        assert forged_value not in response.text
        assert client.app.state.app_state.db.fetchone(
            "SELECT id FROM knowledge_jobs WHERE client_id = ?",
            (client_id,),
        ) is None


def test_unverified_organization_cannot_start_broadcast(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "broadcast-unverified", verified=False)
        client_id = _create_client(client, "未验证组织客户")

        response = client.post(
            "/api/v1/system/broadcast-data-changed",
            json=_manual_payload(client_id),
        )

        assert response.status_code == 403, response.text
        assert client.app.state.app_state.db.fetchone(
            "SELECT id FROM knowledge_jobs WHERE client_id = ?",
            (client_id,),
        ) is None


def test_server_freezes_active_workspace_scope_and_canonical_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(data_center_broadcast, "_bg_portrait_build", lambda *_args: None)
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id = _create_workspace(client, "broadcast-frozen")
        client_id = _create_client(client, "作用域冻结客户")

        response = client.post(
            "/api/v1/system/broadcast-data-changed",
            json=_manual_payload(client_id),
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert str(body["job_id"]).startswith("dcb_")
        row = client.app.state.app_state.db.fetchone(
            """
            SELECT client_id, sandbox_id, payload_json
              FROM knowledge_jobs
             WHERE client_id = ?
               AND job_type = 'data_center_broadcast_portrait_v1'
            """,
            (client_id,),
        )
        assert row is not None
        envelope = json.loads(str(row["payload_json"]))
        frozen_scope = envelope["scope"]
        assert str(row["client_id"]) == client_id
        assert str(row["sandbox_id"]) == sandbox_id
        assert frozen_scope == {
            "client_id": client_id,
            "input_version": frozen_scope["input_version"],
            "organization_id": "org_broadcast_frozen",
            "project_id": "",
            "sandbox_id": sandbox_id,
            "source_scope": "manual_admin",
        }
        assert str(frozen_scope["input_version"]).startswith("manual:")
        assert envelope["rootJobId"] == body["job_id"]
        assert envelope["idempotencyKey"] == body["idempotency_key"]
