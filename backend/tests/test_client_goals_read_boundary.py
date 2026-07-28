from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

import app.main as app_main
from app.main import create_app


def test_client_goals_read_does_not_construct_full_workspace(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = create_app(tmp_path / "data")
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/clients",
            json={
                "name": "目标轻量读取客户",
                "alias": "",
                "domain": "测试",
                "type": "内部",
                "intro": "验证目标读取不加载资料库",
                "stage": "active",
            },
        )
        assert created.status_code == 200, created.text
        client_id = str(created.json()["id"])
        app.state.app_state.db.execute(
            """
            INSERT INTO goal_records(
                id, client_id, title, quarter, progress, owner_name,
                created_at, updated_at
            ) VALUES(
                'goal_lightweight_read', ?, '只读取目标事实', '2026-Q3',
                25, '测试负责人', '2026-07-28T00:00:00',
                '2026-07-28T00:00:00'
            )
            """,
            (client_id,),
        )

        def fail_if_workspace_documents_are_loaded(*args, **kwargs):
            raise AssertionError("goals endpoint constructed the full client workspace")

        monkeypatch.setattr(
            app_main,
            "fetch_document_cards",
            fail_if_workspace_documents_are_loaded,
        )

        response = client.get(f"/api/v1/clients/{client_id}/goals")

    assert response.status_code == 200, response.text
    assert response.json() == [
        {
            "id": "goal_lightweight_read",
            "clientId": client_id,
            "title": "只读取目标事实",
            "quarter": "2026-Q3",
            "progress": 25,
            "ownerName": "测试负责人",
        }
    ]
