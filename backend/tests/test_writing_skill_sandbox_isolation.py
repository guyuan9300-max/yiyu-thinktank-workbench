from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.sandbox_registry import ensure_organization_sandbox_for_session


def _create_skill(client: TestClient, name: str) -> dict[str, object]:
    response = client.post(
        "/api/v1/writing-skills",
        json={
            "name": name,
            "description": "隔离测试",
            "distilledMd": "## 风格特征\n- 只使用合成事实。",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_custom_writing_skills_are_isolated_by_active_sandbox(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        org_a = ensure_organization_sandbox_for_session(
            db,
            organization_id="org-writing-a",
            organization_name="写作组织 A",
            cloud_api_url="https://writing-a.example.test",
            cloud_instance_id="cloud-writing-a",
        )
        org_b = ensure_organization_sandbox_for_session(
            db,
            organization_id="org-writing-b",
            organization_name="写作组织 B",
            cloud_api_url="https://writing-b.example.test",
            cloud_instance_id="cloud-writing-b",
        )

        assert client.post(f"/api/v1/workspaces/{org_a.id}/activate").status_code == 200
        skill_a = _create_skill(client, "组织 A 风格")
        list_a = client.get("/api/v1/writing-skills")
        assert list_a.status_code == 200
        assert {item["name"] for item in list_a.json()} == {"罗永浩风格", "组织 A 风格"}

        assert client.post(f"/api/v1/workspaces/{org_b.id}/activate").status_code == 200
        list_b = client.get("/api/v1/writing-skills")
        assert list_b.status_code == 200
        assert {item["name"] for item in list_b.json()} == {"罗永浩风格"}
        forbidden_update = client.put(
            f"/api/v1/writing-skills/{skill_a['id']}",
            json={"name": "越权改名"},
        )
        forbidden_delete = client.delete(f"/api/v1/writing-skills/{skill_a['id']}")
        assert forbidden_update.status_code == 404
        assert forbidden_delete.status_code == 404

        _create_skill(client, "组织 B 风格")
        rows = db.fetchall(
            "SELECT name, sandbox_id FROM writing_skills WHERE is_builtin = 0 ORDER BY name"
        )
        assert [(row["name"], row["sandbox_id"]) for row in rows] == [
            ("组织 A 风格", org_a.id),
            ("组织 B 风格", org_b.id),
        ]
