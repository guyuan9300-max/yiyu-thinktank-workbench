from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path

from fastapi.testclient import TestClient
import app.main as app_main

from app.main import create_app
from app.services.sandbox_registry import ensure_organization_sandbox_for_session
from tests.verified_workspace import bind_verified_organization_identity


def make_client(tmp_path: Path) -> TestClient:
    os.environ["YIYU_FEEDBACK_CENTRAL_BASE_URL"] = ""
    app = create_app(tmp_path / "data")
    return TestClient(app)


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.content = b"{}"
        self.text = ""

    def json(self):
        return self._payload


def test_local_feedback_queues_without_cloud_and_redacts_logs(tmp_path: Path):
    fake_openai_token = "sk-" + ("TESTONLY" * 3)
    client = make_client(tmp_path)
    client.post(
        "/api/v1/system/client-error",
        json={
            "level": "error",
            "message": f"login failed for 13800138000 api_key=abcdef1234567890 Bearer eyJabc.def.ghi {fake_openai_token} volc_12345678901234567890",
            "route": "#/settings",
        },
    )

    res = client.post(
        "/api/v1/software-feedback",
        data={
            "category": "bug",
            "severity": "high",
            "title": "检查更新没有结果",
            "description": "点了以后一直转圈",
            "appVersion": "0.24.0",
            "platform": "darwin/arm64",
            "pageRoute": "settings/about/feedback",
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["queued"] is True
    record = body["record"]
    assert record["queued"] is True
    assert record["title"] == "检查更新没有结果"

    listed = client.get("/api/v1/software-feedback")
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    assert len(items) == 1
    log_excerpt = items[0]["logExcerpt"]
    assert "13800138000" not in log_excerpt
    assert "abcdef1234567890" not in log_excerpt
    assert fake_openai_token not in log_excerpt
    assert "volc_12345678901234567890" not in log_excerpt
    assert "<PHONE>" in log_excerpt
    assert "<TOKEN>" in log_excerpt


def test_local_feedback_queues_screenshot_and_rejects_bad_file(tmp_path: Path):
    client = make_client(tmp_path)

    ok = client.post(
        "/api/v1/software-feedback",
        data={
            "category": "suggestion",
            "severity": "low",
            "title": "希望增加批量导出",
        },
        files={"screenshot": ("feedback.png", BytesIO(b"png bytes"), "image/png")},
    )
    assert ok.status_code == 200, ok.text
    record = ok.json()["record"]
    assert record["queued"] is True
    assert record["screenshotPath"]

    bad = client.post(
        "/api/v1/software-feedback",
        data={
            "category": "bug",
            "severity": "medium",
            "title": "错误截图类型",
        },
        files={"screenshot": ("feedback.txt", BytesIO(b"text"), "text/plain")},
    )
    assert bad.status_code == 415


def test_local_feedback_reaches_central_without_org_cloud(tmp_path: Path, monkeypatch):
    os.environ["YIYU_FEEDBACK_CENTRAL_BASE_URL"] = "https://central.example.test"

    def fake_post(url, **kwargs):
        assert url == "https://central.example.test/api/v1/feedback"
        payload = kwargs["json"]
        headers = kwargs["headers"]
        assert payload["feedbackClientId"].startswith("fbc_")
        assert "feedbackClientToken" not in payload
        assert headers["X-Yiyu-Feedback-Client-Id"] == payload["feedbackClientId"]
        assert headers["X-Yiyu-Feedback-Client-Token"].startswith("fbt_")
        assert payload["localFeedbackId"].startswith("lfb_")
        assert payload["orgCode"] == "org_demo"
        assert payload["organizationId"] == "org_demo"
        assert payload["organizationName"] == "演示组织"
        return FakeResponse({"id": "central_fb_1", **payload})

    monkeypatch.setattr(app_main.httpx, "post", fake_post)
    client = TestClient(create_app(tmp_path / "data-central"))
    db = client.app.state.app_state.db
    organization = ensure_organization_sandbox_for_session(
        db,
        organization_id="org_demo",
        organization_name="演示组织",
        cloud_api_url="https://org-demo.example.test",
        cloud_instance_id="cli-org-demo",
    )
    bind_verified_organization_identity(
        client,
        organization.id,
        organization_id="org_demo",
        organization_name="演示组织",
        cloud_instance_id="cli-org-demo",
        user_id="user_demo",
        full_name="演示成员",
        primary_role="employee",
        online=False,
    )

    res = client.post(
        "/api/v1/software-feedback",
        data={
            "category": "bug",
            "severity": "medium",
            "title": "未加入组织也能提交",
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["queued"] is False
    assert body["record"]["id"] == "central_fb_1"


def test_manual_feedback_retry_bypasses_attempt_cap_and_reaches_same_central_record(
    tmp_path: Path,
    monkeypatch,
):
    os.environ["YIYU_FEEDBACK_CENTRAL_BASE_URL"] = "https://central.example.test"
    attempts = 0

    def flaky_post(url, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("synthetic central outage")
        payload = kwargs["json"]
        return FakeResponse({"id": "central_fb_retry_1", **payload})

    monkeypatch.setattr(app_main.httpx, "post", flaky_post)
    client = TestClient(create_app(tmp_path / "data-retry"))

    created = client.post(
        "/api/v1/software-feedback",
        data={
            "category": "bug",
            "severity": "critical",
            "title": "失败后手动重试",
        },
    )
    assert created.status_code == 200, created.text
    assert created.json()["queued"] is True
    outbox_id = created.json()["record"]["localOutboxId"]
    client.app.state.app_state.db.execute(
        "UPDATE software_feedback_outbox SET attempts = 10, central_attempts = 10 WHERE id = ?",
        (outbox_id,),
    )

    retried = client.post(f"/api/v1/software-feedback/{outbox_id}/retry")
    assert retried.status_code == 200, retried.text
    assert retried.json()["queued"] is False
    assert retried.json()["record"]["centralFeedbackId"] == "central_fb_retry_1"
    assert retried.json()["record"]["status"] == "submitted"
    row = client.app.state.app_state.db.fetchone(
        "SELECT status, central_status, attempts, central_attempts FROM software_feedback_outbox WHERE id = ?",
        (outbox_id,),
    )
    assert row["status"] == "sent"
    assert row["central_status"] == "sent"
    assert row["attempts"] == 11
    assert row["central_attempts"] == 11
