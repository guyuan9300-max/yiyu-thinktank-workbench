from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app  # noqa: E402
from app.services import meeting_minute_processor  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


def _make_client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False)


def _create_workspace(client: TestClient, suffix: str) -> tuple[str, str]:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": f"会议纪要作用域-{suffix}",
            "cloudApiUrl": f"https://meeting-{suffix}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    organization_id = f"org_meeting_{suffix}"
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=organization_id,
        user_id=f"user_meeting_{suffix}",
        online=False,
    )
    return sandbox_id, organization_id


def _activate_workspace(client: TestClient, sandbox_id: str) -> None:
    response = client.post(f"/api/v1/workspaces/{sandbox_id}/activate")
    assert response.status_code == 200, response.text


def _create_client_record(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "会议纪要作用域测试",
            "type": "公益组织",
            "intro": "验证会议纪要只向可信工作区写入",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _disable_llm(monkeypatch) -> None:
    monkeypatch.setattr(meeting_minute_processor, "_call_ollama", lambda _prompt: "{}")


def _agent_run_count(db, client_id: str) -> int:
    exists = int(
        db.scalar(
            "SELECT COUNT(1) FROM sqlite_master WHERE type = 'table' AND name = 'agent_run_log'"
        )
        or 0
    )
    if not exists:
        return 0
    return int(db.scalar("SELECT COUNT(1) FROM agent_run_log WHERE client_id = ?", (client_id,)) or 0)


def test_meeting_minute_creates_scoped_public_main_line(tmp_path: Path, monkeypatch) -> None:
    with _make_client(tmp_path) as client:
        _disable_llm(monkeypatch)
        sandbox_id, organization_id = _create_workspace(client, "normal")
        client_id = _create_client_record(client, "正常归属客户")

        response = client.post(
            "/api/v1/meeting-minutes/process",
            json={"client_id": client_id, "meeting_text": "本次会议确认继续推进试点。"},
        )

        assert response.status_code == 200, response.text
        row = client.app.state.app_state.db.fetchone(
            "SELECT * FROM event_lines WHERE primary_client_id = ?",
            (client_id,),
        )
        assert row is not None
        assert str(row["sandbox_id"]) == sandbox_id
        assert str(row["organization_id"]) == organization_id
        assert str(row["visibility_scope"]) == "project_public"
        assert response.json()["event_line_activities_added"] >= 1


def test_meeting_minute_rejects_cross_sandbox_client_without_writes(tmp_path: Path, monkeypatch) -> None:
    with _make_client(tmp_path) as client:
        _disable_llm(monkeypatch)
        sandbox_a, _ = _create_workspace(client, "a")
        _create_client_record(client, "A 沙箱客户")
        _create_workspace(client, "b")
        client_b = _create_client_record(client, "B 沙箱客户")
        _activate_workspace(client, sandbox_a)

        response = client.post(
            "/api/v1/meeting-minutes/process",
            json={"client_id": client_b, "meeting_text": "不应跨沙箱处理。"},
        )

        assert response.status_code == 404, response.text
        db = client.app.state.app_state.db
        assert db.scalar("SELECT COUNT(1) FROM event_lines WHERE primary_client_id = ?", (client_b,)) == 0
        assert _agent_run_count(db, client_b) == 0


def test_meeting_minute_rejects_client_without_provable_sandbox(tmp_path: Path, monkeypatch) -> None:
    with _make_client(tmp_path) as client:
        _disable_llm(monkeypatch)
        _create_workspace(client, "missing")
        db = client.app.state.app_state.db
        orphan_client_id = "client_without_workspace_scope"
        db.execute(
            """
            INSERT INTO clients(
                id, sandbox_id, name, alias, domain, type, intro, stage, color, created_at, updated_at
            ) VALUES(?, '', '缺少归属客户', '', '测试', '公益组织', '无可证明沙箱', 'active', '#5B7BFE', ?, ?)
            """,
            (orphan_client_id, "2026-07-19T00:00:00Z", "2026-07-19T00:00:00Z"),
        )
        # The database compatibility layer may backfill a blank sandbox on
        # legacy inserts.  Pointing at a non-existent sandbox models a truly
        # unprovable client ownership row after that compatibility window.
        db.execute(
            "UPDATE clients SET sandbox_id = 'missing_workspace_scope' WHERE id = ?",
            (orphan_client_id,),
        )

        response = client.post(
            "/api/v1/meeting-minutes/process",
            json={"client_id": orphan_client_id, "meeting_text": "不应为无归属客户造主线。"},
        )

        assert response.status_code == 404, response.text
        assert db.scalar("SELECT COUNT(1) FROM event_lines WHERE primary_client_id = ?", (orphan_client_id,)) == 0
        assert _agent_run_count(db, orphan_client_id) == 0
