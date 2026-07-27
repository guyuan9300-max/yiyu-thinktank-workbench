from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app
from app.services.sandbox_registry import (
    activate_sandbox,
    ensure_organization_sandbox_for_session,
    get_active_sandbox,
    set_sandbox_setting,
)
from tests.verified_workspace import bind_verified_organization_identity


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def real_cloud(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """Run the real cloud FastAPI process against its own temporary SQLite DB."""

    repo_root = Path(__file__).resolve().parents[2]
    cloud_root = repo_root / "cloud_backend"
    cloud_data = tmp_path_factory.mktemp("strategic-review-cloud")
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    # This fixture starts the sibling cloud project from the desktop backend's
    # pytest environment. Do not leak the desktop .venv identity into the
    # sibling process.
    env.pop("VIRTUAL_ENV", None)
    env.update(
        {
            "YIYU_CLOUD_DATA_DIR": str(cloud_data),
            "YIYU_CLOUD_BOOTSTRAP_ADMIN_PASSWORD": "Admin123!",
        }
    )
    cloud_python = cloud_root / ".venv" / "bin" / "python3"
    assert cloud_python.exists(), "cloud test environment must be installed before integration tests"
    process = subprocess.Popen(
        [
            str(cloud_python),
            "-m",
            "uvicorn",
            "app.main:create_app",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=cloud_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # A fresh cloud data directory performs the complete schema bootstrap.
        # Start the actual interpreter instead of a package-manager wrapper so
        # readiness and cleanup both refer to the server process itself.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            process.terminate()
            stdout, stderr = process.communicate(timeout=5)
            detail = (stderr or stdout or "no child output")[-2000:]
            raise AssertionError(f"temporary cloud backend did not become ready: {detail}")

        login = httpx.post(
            f"{base_url}/api/v1/auth/login",
            json={"email": "admin@yiyu-system.com", "password": "Admin123!"},
            timeout=5,
            trust_env=False,
        )
        assert login.status_code == 200, login.text
        login_payload = login.json()
        token = str(login_payload["accessToken"])
        user = login_payload["user"]
        headers = {"Authorization": f"Bearer {token}"}
        profile_response = httpx.get(
            f"{base_url}/api/v1/settings/org-model/profile",
            headers=headers,
            timeout=5,
            trust_env=False,
        )
        assert profile_response.status_code == 200, profile_response.text
        profile = profile_response.json()
        profile["organization"]["leaderUserId"] = user["id"]
        profile["organization"]["leaderName"] = user["fullName"]
        saved_profile = httpx.post(
            f"{base_url}/api/v1/settings/org-model/profile",
            headers=headers,
            json=profile,
            timeout=5,
            trust_env=False,
        )
        assert saved_profile.status_code == 200, saved_profile.text
        cloud_instance = httpx.get(
            f"{base_url}/api/v1/cloud-instance",
            timeout=5,
            trust_env=False,
        )
        assert cloud_instance.status_code == 200, cloud_instance.text
        yield {
            "base_url": base_url,
            "token": token,
            "user_id": str(user["id"]),
            "user_name": str(user["fullName"]),
            "organization_id": str(user["organizationId"]),
            "organization_name": str(user["organizationName"]),
            "cloud_instance_id": str(cloud_instance.json()["cloudInstanceId"]),
            "data_dir": str(cloud_data),
        }
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def _open_desktop(tmp_path: Path, cloud: dict[str, str] | None = None) -> TestClient:
    client = TestClient(create_app(tmp_path / "desktop-data"), raise_server_exceptions=False)
    client.__enter__()
    if cloud is not None:
        state = client.app.state.app_state
        workspace = ensure_organization_sandbox_for_session(
            state.db,
            organization_id=cloud["organization_id"],
            organization_name=cloud["organization_name"],
            cloud_api_url=cloud["base_url"],
            cloud_instance_id=cloud["cloud_instance_id"],
        )
        activate_sandbox(state.db, workspace.id)
        bind_verified_organization_identity(
            client,
            workspace.id,
            organization_id=cloud["organization_id"],
            organization_name=cloud["organization_name"],
            cloud_instance_id=cloud["cloud_instance_id"],
            user_id=cloud["user_id"],
            full_name=cloud["user_name"],
            access_token=cloud["token"],
            primary_role="admin",
            online=True,
        )
    return client


def _create_client(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": name,
            "domain": "公益",
            "type": "战略陪伴",
            "intro": "旧意图动态验收临时客户",
            "stage": "推进中",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_task(client: TestClient, *, client_id: str, event_line_id: str, title: str) -> str:
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": title,
            "desc": "以真实任务证据支撑周复盘判断。",
            "priority": "high",
            "listId": "list-0",
            "clientId": client_id,
            "eventLineId": event_line_id,
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _review_payload(week_label: str, task_id: str) -> dict[str, object]:
    return {
        "weekLabel": week_label,
        "taskEntries": [
            {
                "taskId": task_id,
                "note": "本周完成第一次真实推进，仍需要跨部门资源支持。",
                "structuredNote": {
                    "progress": "完成第一轮对接",
                    "completionStatus": "in_progress",
                    "lightweightTag": "资源不够",
                    "supportNeeded": "需要跨部门同事补齐验证材料",
                    "blockerReason": "验证材料尚未齐全",
                    "nextAction": "下周完成第二轮对接",
                },
            }
        ],
        "workFreeNote": "仅记录有事实依据的工作进展。",
    }


def test_ceo_confirm_and_meeting_apply_are_scoped_atomic_and_idempotent(
    tmp_path: Path,
    real_cloud: dict[str, str],
) -> None:
    client = _open_desktop(tmp_path, real_cloud)
    try:
        db = client.app.state.app_state.db
        client_id = _create_client(client, "战略陪伴原子验收客户")
        confirmed = client.post(
            f"/api/v1/clients/{client_id}/strategic-cockpit/confirm",
            json={
                "weekSummary": "本周已完成真实需求对齐",
                "mainContradiction": "验证材料仍不完整",
                "coreBreakthrough": "锁定下一轮联合验证",
                "focusItems": ["补齐材料", "完成联合验证"],
            },
        )
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["headline"]["weekSummary"]["value"] == "本周已完成真实需求对齐"
        authority = db.fetchone(
            "SELECT * FROM strategic_cockpit_snapshots WHERE client_id = ?",
            (client_id,),
        )
        assert authority is not None
        assert str(authority["confirmed_by_user_id"]) == real_cloud["user_id"]

        client_scope = db.fetchone("SELECT sandbox_id FROM clients WHERE id = ?", (client_id,))
        assert client_scope is not None
        home_workspace_id = str(client_scope["sandbox_id"])
        foreign = ensure_organization_sandbox_for_session(
            db,
            organization_id="org_foreign_strategic",
            organization_name="隔离组织",
            cloud_api_url="https://foreign.invalid",
            cloud_instance_id="cli_foreign_strategic",
        )
        bind_verified_organization_identity(
            client,
            foreign.id,
            organization_id="org_foreign_strategic",
            user_id="foreign_ceo",
            primary_role="admin",
            online=False,
        )
        activate_sandbox(db, foreign.id)
        assert client.get(f"/api/v1/clients/{client_id}/strategic-cockpit").status_code == 404
        assert (
            client.post(
                f"/api/v1/clients/{client_id}/strategic-cockpit/confirm",
                json={"weekSummary": "越权覆盖"},
            ).status_code
            == 404
        )
        activate_sandbox(db, home_workspace_id)

        event_line_response = client.post(
            "/api/v1/event-lines",
            json={
                "name": "战略陪伴周推进线",
                "kind": "project_line",
                "primaryClientId": client_id,
                "summary": "围绕本周战略判断持续推进。",
            },
        )
        assert event_line_response.status_code == 200, event_line_response.text
        event_line_id = str(event_line_response.json()["id"])
        pack = client.post(f"/api/v1/clients/{client_id}/strategic-cockpit/meeting-pack")
        assert pack.status_code == 200, pack.text
        meeting_id = str(pack.json()["meeting"]["id"])
        ingested = client.post(
            f"/api/v1/clients/{client_id}/meetings/{meeting_id}/ingest",
            json={
                "transcriptText": "决定：本周聚焦联合验证。\n行动项：项目负责人补齐验证材料。\n风险：合作时间窗口正在缩短。",
                "notes": "会后按决定回填战略驾驶台。",
            },
        )
        assert ingested.status_code == 200, ingested.text
        extracted = client.post(f"/api/v1/clients/{client_id}/meetings/{meeting_id}/extract")
        assert extracted.status_code == 200, extracted.text
        assert extracted.json()["meeting"]["decisions"]

        pre_apply_meeting_fact_count = int(
            db.scalar(
                "SELECT COUNT(1) FROM memory_facts WHERE source_type = 'meeting' AND source_id LIKE ?",
                (f"{meeting_id}:%",),
            )
        )
        pre_apply_client_fact_count = int(
            db.scalar(
                "SELECT COUNT(1) FROM memory_facts WHERE scope_type = 'client' AND scope_id = ? AND source_id LIKE ?",
                (client_id, f"{meeting_id}:%"),
            )
        )
        pre_apply_line_fact_count = int(
            db.scalar(
                "SELECT COUNT(1) FROM memory_facts WHERE scope_type = 'event_line' AND scope_id = ? AND source_id LIKE ?",
                (event_line_id, f"{meeting_id}:%"),
            )
        )

        db.execute(
            """
            CREATE TRIGGER fail_strategic_memory_once
            BEFORE INSERT ON memory_facts
            WHEN NEW.source_type = 'meeting'
            BEGIN
                SELECT RAISE(ABORT, 'injected strategic memory failure');
            END
            """
        )
        failed = client.post(
            f"/api/v1/clients/{client_id}/strategic-cockpit/meeting-pack/{meeting_id}/apply"
        )
        assert failed.status_code == 500
        failed_meeting = db.fetchone("SELECT stage FROM meetings WHERE id = ?", (meeting_id,))
        assert failed_meeting is not None
        assert str(failed_meeting["stage"]) == "extracted"
        before_retry = db.fetchone(
            "SELECT week_summary FROM strategic_cockpit_snapshots WHERE client_id = ?",
            (client_id,),
        )
        assert before_retry is not None
        assert str(before_retry["week_summary"]) == "本周已完成真实需求对齐"
        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM memory_facts WHERE source_type = 'meeting' AND source_id LIKE ?",
                (f"{meeting_id}:%",),
            )
        ) == pre_apply_meeting_fact_count
        db.execute("DROP TRIGGER fail_strategic_memory_once")

        applied = client.post(
            f"/api/v1/clients/{client_id}/strategic-cockpit/meeting-pack/{meeting_id}/apply"
        )
        assert applied.status_code == 200, applied.text
        authoritative_row = db.fetchone(
            "SELECT week_summary, updated_at FROM strategic_cockpit_snapshots WHERE client_id = ?",
            (client_id,),
        )
        assert authoritative_row is not None
        assert "联合验证" in str(authoritative_row["week_summary"])
        published_meeting = db.fetchone("SELECT stage FROM meetings WHERE id = ?", (meeting_id,))
        assert published_meeting is not None
        assert str(published_meeting["stage"]) == "published"
        client_fact_count = int(
            db.scalar(
                "SELECT COUNT(1) FROM memory_facts WHERE scope_type = 'client' AND scope_id = ? AND source_id LIKE ?",
                (client_id, f"{meeting_id}:%"),
            )
        )
        line_fact_count = int(
            db.scalar(
                "SELECT COUNT(1) FROM memory_facts WHERE scope_type = 'event_line' AND scope_id = ? AND source_id LIKE ?",
                (event_line_id, f"{meeting_id}:%"),
            )
        )
        assert client_fact_count > pre_apply_client_fact_count
        assert line_fact_count > pre_apply_line_fact_count
        update_stamp = str(authoritative_row["updated_at"])

        replayed = client.post(
            f"/api/v1/clients/{client_id}/strategic-cockpit/meeting-pack/{meeting_id}/apply"
        )
        assert replayed.status_code == 200, replayed.text
        replayed_authority = db.fetchone(
            "SELECT updated_at FROM strategic_cockpit_snapshots WHERE client_id = ?",
            (client_id,),
        )
        assert replayed_authority is not None
        assert str(replayed_authority["updated_at"]) == update_stamp
        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM memory_facts WHERE scope_type = 'client' AND scope_id = ? AND source_id LIKE ?",
                (client_id, f"{meeting_id}:%"),
            )
        ) == client_fact_count
        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM activity_logs WHERE action = 'strategic_cockpit.apply_meeting_pack' AND entity_id = ?",
                (meeting_id,),
            )
        ) == 1
    finally:
        client.__exit__(None, None, None)


def test_weekly_review_support_trends_clean_evidence_and_submit_settlement(
    tmp_path: Path,
    real_cloud: dict[str, str],
) -> None:
    cloud_headers = {"Authorization": f"Bearer {real_cloud['token']}"}
    cloud_task = httpx.post(
        f"{real_cloud['base_url']}/api/v1/tasks",
        headers=cloud_headers,
        json={
            "title": "真实支持请求联动任务",
            "description": "通过真实云 API 建立支持请求。",
            "priority": "high",
            "listId": "list-0",
        },
        timeout=5,
        trust_env=False,
    )
    assert cloud_task.status_code == 200, cloud_task.text
    cloud_task_id = str(cloud_task.json()["id"])
    support = httpx.post(
        f"{real_cloud['base_url']}/api/v1/support-requests",
        headers=cloud_headers,
        json={
            "taskId": cloud_task_id,
            "targetScope": "organization",
            "targetRefId": real_cloud["organization_id"],
            "requestType": "resource",
            "urgency": "medium",
            "summary": "需要一位同事协助补齐历史验证材料",
        },
        timeout=5,
        trust_env=False,
    )
    assert support.status_code == 200, support.text
    support_id = str(support.json()["id"])

    client = _open_desktop(tmp_path, real_cloud)
    try:
        db = client.app.state.app_state.db
        drill = client.get(
            "/api/v1/reviews/dashboard/drill-target",
            params={"targetType": "support_request", "targetId": support_id},
        )
        assert drill.status_code == 200, drill.text
        assert drill.json()["supportRequests"][0]["id"] == support_id
        assert any(item["id"] == cloud_task_id for item in drill.json()["tasks"])
        set_sandbox_setting(
            db,
            get_active_sandbox(db).id,
            "cloud_access_token",
            "",
        )

        client_id = _create_client(client, "周复盘清洗与趋势验收客户")
        event_line = client.post(
            "/api/v1/event-lines",
            json={
                "name": "向联系人介绍数字化系统",
                "kind": "project_line",
                "primaryClientId": client_id,
                "stage": "关系推进",
                "summary": "执行摘要：示例工作台是战略陪伴者。",
                "intent": '{"prompt":"你将作为深度研究写作综合体"}',
                "currentBlocker": "当前没有特别突出的阻塞，但仍需盯住推进收束。",
                "recentDecision": "最近线索：正文 示例团队传统战略咨询正在收缩。",
                "nextStep": "建议先明确这一阶段的核心事项。",
            },
        )
        assert event_line.status_code == 200, event_line.text
        event_line_id = str(event_line.json()["id"])
        task_id = _create_task(
            client,
            client_id=client_id,
            event_line_id=event_line_id,
            title="向联系人介绍数字化系统",
        )

        first_week = client.post("/api/v1/reviews/weekly", json=_review_payload("2026-W11", task_id))
        assert first_week.status_code == 200, first_week.text
        settled_memory_before_draft = int(
            db.scalar("SELECT COUNT(1) FROM memory_facts WHERE source_type = 'weekly_review'")
        )
        settled_ingest_before_draft = int(
            db.scalar(
                "SELECT COUNT(1) FROM data_center_ingest_events WHERE source_type = 'weekly_review'"
            )
        )

        draft = client.post(
            "/api/v1/reviews/weekly/draft",
            json=_review_payload("2026-W12", task_id),
        )
        assert draft.status_code == 200, draft.text
        assert int(
            db.scalar("SELECT COUNT(1) FROM memory_facts WHERE source_type = 'weekly_review'")
        ) == settled_memory_before_draft
        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM data_center_ingest_events WHERE source_type = 'weekly_review'"
            )
        ) == settled_ingest_before_draft

        submitted = client.post("/api/v1/reviews/weekly", json=_review_payload("2026-W12", task_id))
        assert submitted.status_code == 200, submitted.text
        payload = submitted.json()
        analysis = payload["workAnalysis"]
        assert analysis is not None
        signal_types = {item["signalType"] for item in analysis["trendSignals"]}
        assert "repeat_support_request" in signal_types, json.dumps(
            {"workItems": payload["workItems"], "trendSignals": analysis["trendSignals"]},
            ensure_ascii=False,
        )
        line_summary = next(
            item for item in analysis["eventLineSummaries"] if item["eventLineId"] == event_line_id
        )
        serialized_summary = json.dumps(line_summary, ensure_ascii=False)
        assert '{"prompt"' not in serialized_summary
        assert "执行摘要" not in serialized_summary
        assert "最近线索：" not in serialized_summary
        assert "向联系人介绍数字化系统" in line_summary["whatHappenedThisWeek"]

        evidence_refs = []

        def collect(value: object) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == "evidenceRefs" and isinstance(item, list):
                        evidence_refs.extend(candidate for candidate in item if isinstance(candidate, dict))
                    collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)

        collect(analysis)
        assert any(ref.get("sourceType") == "task" and ref.get("sourceId") == task_id for ref in evidence_refs)
        assert int(
            db.scalar("SELECT COUNT(1) FROM memory_facts WHERE source_type = 'weekly_review'")
        ) > settled_memory_before_draft
        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM data_center_ingest_events WHERE source_type = 'weekly_review'"
            )
        ) > settled_ingest_before_draft
    finally:
        client.__exit__(None, None, None)
