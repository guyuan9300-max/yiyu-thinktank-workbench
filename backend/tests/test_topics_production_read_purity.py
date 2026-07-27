from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main  # noqa: E402
from app.main import create_app  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


def _bind_organization_workspace(client: TestClient) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": "情报读取纯度测试",
            "cloudApiUrl": "https://topics-read-purity.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id="org_topics_read_purity",
        online=False,
    )
    return sandbox_id


def test_normal_topic_reads_never_import_repository_demo_payload(
    tmp_path: Path,
    monkeypatch,
) -> None:
    demo_path = tmp_path / ".yiyu-sync" / "intelligence-demo.json"
    demo_path.parent.mkdir(parents=True)
    monkeypatch.setattr(app_main, "INTELLIGENCE_DEMO_SYNC_PATH", demo_path)
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id = _bind_organization_workspace(client)
        demo_path.write_text(
            json.dumps(
                {
                    "kind": "yiyu-intelligence-demo-sync",
                    "tables": {
                        "topic_radars": [
                            {
                                "id": "radar_demo_must_not_import",
                                "sandbox_id": sandbox_id,
                                "title": "禁止导入的演示雷达",
                                "prompt": "DEMO_PAYLOAD_MUST_NOT_REACH_DATABASE",
                                "time_range": "7_days",
                                "preferred_sources_json": "[]",
                                "created_at": "2026-07-24T00:00:00Z",
                            }
                        ],
                        "intelligence_profiles": [
                            {
                                "id": "profile_demo_must_not_import",
                                "scope_type": "client",
                                "scope_id": "demo_client",
                                "title": "禁止导入的演示画像",
                                "created_at": "2026-07-24T00:00:00Z",
                                "updated_at": "2026-07-24T00:00:00Z",
                            }
                        ],
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        topics_response = client.get("/api/v1/topics")
        profiles_response = client.get("/api/v1/intelligence/profiles")

        assert topics_response.status_code == 200, topics_response.text
        assert profiles_response.status_code == 200, profiles_response.text
        assert all(item["id"] != "radar_demo_must_not_import" for item in topics_response.json()["radars"])
        assert all(item["id"] != "profile_demo_must_not_import" for item in profiles_response.json())

        db = client.app.state.app_state.db
        assert db.fetchone(
            "SELECT COUNT(*) AS count FROM topic_radars WHERE id='radar_demo_must_not_import'"
        )["count"] == 0
        assert db.fetchone(
            "SELECT COUNT(*) AS count FROM intelligence_profiles WHERE id='profile_demo_must_not_import'"
        )["count"] == 0
