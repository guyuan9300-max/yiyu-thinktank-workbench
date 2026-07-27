"""Legacy synchronous workspace chat stable-identity regression gates.

These tests deliberately attack the compatibility endpoint's settlement boundary.
They use only per-test databases and never touch shared DEV or user data.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as app_main
from app.main import create_app
from app.models import AiStructuredResponse


pytestmark = pytest.mark.integration


class RecordingExecutor:
    def __init__(self) -> None:
        self.submissions: list[tuple[object, tuple[object, ...]]] = []

    def submit(self, fn: object, *args: object) -> object:
        self.submissions.append((fn, args))
        return object()

    def shutdown(self, *args: object, **kwargs: object) -> None:
        return None


def _make_client(tmp_path: Path) -> TestClient:
    client = TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False)
    client.__enter__()
    return client


def _create_client(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": name,
            "domain": "公益",
            "type": "内部陪伴",
            "intro": "旧同步聊天稳定身份反对测试",
            "stage": "推进中",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _wait_for_knowledge(client: TestClient, client_id: str, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    latest: dict[str, Any] = {}
    while time.time() < deadline:
        response = client.get(f"/api/v1/clients/{client_id}/knowledge/status")
        assert response.status_code == 200, response.text
        latest = response.json()
        if (
            latest.get("pendingJobs") == 0
            and latest.get("runningJobs") == 0
            and latest.get("lastJobStatus") not in {"queued", "running"}
        ):
            return
        time.sleep(0.05)
    raise AssertionError(f"knowledge worker did not settle: {latest}")


def _import_searchable_document(
    client: TestClient,
    tmp_path: Path,
    client_id: str,
    marker: str,
) -> str:
    source = tmp_path / f"{marker}.md"
    source.write_text(
        f"# {marker}\n\n预算需要拆解，并按月同步项目里程碑。{marker}",
        encoding="utf-8",
    )
    imported = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "file", "paths": [str(source)]},
    )
    assert imported.status_code == 200, imported.text
    _wait_for_knowledge(client, client_id)
    searched = client.post(
        f"/api/v1/clients/{client_id}/knowledge/search",
        json={"prompt": marker},
    )
    assert searched.status_code == 200, searched.text
    hits = searched.json().get("hits") or []
    assert hits, searched.text
    document_id = str(hits[0].get("documentId") or "").strip()
    assert document_id
    return document_id


def _successful_answer(*_args: object, **_kwargs: object) -> AiStructuredResponse:
    return AiStructuredResponse(
        content="根据已授权资料，预算需要拆解，并按月同步项目里程碑。",
        judgment="资料支持这一判断。",
        analysis="回答只使用当前客户的已授权资料。",
        actions="补充预算拆解并同步里程碑。",
        timeline="下周开始。",
    )


def _client_counts(client: TestClient, client_id: str) -> tuple[int, int, int]:
    db = client.app.state.app_state.db
    threads = int(db.scalar("SELECT COUNT(*) FROM chat_threads WHERE client_id = ?", (client_id,)) or 0)
    messages = int(
        db.scalar(
            """
            SELECT COUNT(*)
              FROM chat_messages m
              JOIN chat_threads t ON t.id = m.thread_id
             WHERE t.client_id = ?
            """,
            (client_id,),
        )
        or 0
    )
    runs = int(
        db.scalar("SELECT COUNT(*) FROM client_analysis_runs WHERE client_id = ?", (client_id,))
        or 0
    )
    return threads, messages, runs


def _assert_no_active_state(client: TestClient, *, client_id: str, thread_id: str) -> None:
    db = client.app.state.app_state.db
    assert int(
        db.scalar(
            "SELECT COUNT(*) FROM chat_messages WHERE thread_id = ? AND status = 'loading'",
            (thread_id,),
        )
        or 0
    ) == 0
    assert int(
        db.scalar(
            "SELECT COUNT(*) FROM client_analysis_runs WHERE client_id = ? AND status IN ('queued', 'running')",
            (client_id,),
        )
        or 0
    ) == 0


def test_sync_success_preserves_exact_client_thread_user_assistant_and_run_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "同步成功身份客户")
    _import_searchable_document(client, tmp_path, client_id, "同步成功身份资料")
    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_raw_evidence_response",
        _successful_answer,
    )
    prompt = "资料中的预算和项目里程碑是什么？"

    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": prompt},
    )

    assert response.status_code == 200, response.text
    assistant = response.json()
    db = client.app.state.app_state.db
    runs = db.fetchall(
        "SELECT * FROM client_analysis_runs WHERE assistant_message_id = ?",
        (assistant["id"],),
    )
    assert len(runs) == 1
    run = runs[0]
    user = db.fetchone("SELECT * FROM chat_messages WHERE id = ?", (run["user_message_id"],))
    assert user is not None
    assert str(run["client_id"]) == client_id
    assert str(run["thread_id"]) == str(assistant["threadId"])
    assert str(run["assistant_message_id"]) == str(assistant["id"])
    assert str(run["id"]).startswith("analysis_")
    assert str(user["thread_id"]) == str(run["thread_id"])
    assert str(user["role"]) == "user"
    assert str(user["content"]) == prompt
    assert str(run["status"]) == "completed"
    assert str(run["phase"]) == "completed"
    assert assistant["status"] == "success"
    _assert_no_active_state(client, client_id=client_id, thread_id=str(run["thread_id"]))


def test_sync_unexpected_exception_closes_assistant_and_run_terminally(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "同步异常收口客户")

    def explode(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("opposition-test-unexpected-failure")

    monkeypatch.setattr(app_main, "resolve_data_center_kernel", explode)
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "请根据客户资料深入分析预算、项目推进节奏和风险。"},
    )

    assert response.status_code == 200, response.text
    assistant = response.json()
    db = client.app.state.app_state.db
    run = db.fetchone(
        "SELECT * FROM client_analysis_runs WHERE assistant_message_id = ?",
        (assistant["id"],),
    )
    assert run is not None
    assert assistant["status"] != "loading"
    assert str(run["status"]) == "failed"
    assert str(run["phase"]) == "failed"
    assert str(run["failure_reason"] or "")
    _assert_no_active_state(client, client_id=client_id, thread_id=str(run["thread_id"]))


def test_sync_rejected_working_document_has_zero_chat_side_effects(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "同步资料拒绝客户")
    before = _client_counts(client, client_id)

    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "只根据选中资料回答", "workingDocumentIds": ["doc_missing"]},
    )

    assert response.status_code == 409, response.text
    assert _client_counts(client, client_id) == before
    detail = response.json().get("detail") or {}
    receipt = detail.get("workingDocumentReceipt") or {}
    assert receipt.get("decision") == "rejected"
    assert receipt.get("executionAllowed") is False


def test_sync_authority_receipt_change_fails_before_retrieval(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "同步授权竞态客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, "同步授权竞态资料")
    monkeypatch.setattr(app_main, "receipt_matches_current", lambda *_args, **_kwargs: False)

    def must_not_generate(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("changed authority must stop before model generation")

    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_raw_evidence_response",
        must_not_generate,
    )
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "只根据选中资料回答", "workingDocumentIds": [document_id]},
    )

    assert response.status_code == 200, response.text
    assistant = response.json()
    db = client.app.state.app_state.db
    run = db.fetchone(
        "SELECT * FROM client_analysis_runs WHERE assistant_message_id = ?",
        (assistant["id"],),
    )
    assert run is not None
    assert assistant["status"] == "failed"
    assert assistant["failureReason"] == "working_document_authority_changed"
    assert str(run["status"]) == "failed"
    assert str(run["failure_reason"]) == "working_document_authority_changed"
    _assert_no_active_state(client, client_id=client_id, thread_id=str(run["thread_id"]))


def test_mismatched_run_user_identity_fails_closed_without_stranding_active_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "错配运行身份客户")
    executor = RecordingExecutor()
    client.app.state.app_state.chat_answer_executor = executor
    model_snapshot = {
        "profileKey": "online_primary",
        "provider": "openai_compatible",
        "model": "opposition-test-model",
        "modelLabel": "反对测试模型",
        "mode": "cloud",
    }
    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_lightweight_text_response",
        lambda *_args, **_kwargs: "连通性正常。",
    )
    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "resolved_model_snapshot",
        lambda *, task_kind="default": model_snapshot,
    )
    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "last_model_snapshot",
        lambda: model_snapshot,
    )
    started = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "请只回复：连通性正常。", "creativityMode": "creative"},
    )
    assert started.status_code == 200, started.text
    payload = started.json()
    assert len(executor.submissions) == 1
    run_id = str(payload["analysisRun"]["id"])
    assistant_id = str(payload["assistantMessage"]["id"])
    db = client.app.state.app_state.db
    # Test-only corruption: point the run's user identity at the assistant role.
    # The worker must reject the mismatch rather than infer a prompt by time/text.
    db.execute(
        "UPDATE client_analysis_runs SET user_message_id = assistant_message_id WHERE id = ?",
        (run_id,),
    )

    fn, args = executor.submissions[0]
    assert callable(fn)
    fn(*args)

    assistant = db.fetchone("SELECT * FROM chat_messages WHERE id = ?", (assistant_id,))
    run = db.fetchone("SELECT * FROM client_analysis_runs WHERE id = ?", (run_id,))
    assert assistant is not None and run is not None
    assert str(assistant["status"]) != "loading"
    assert str(run["status"]) == "failed"
    assert str(run["phase"]) == "failed"
    assert str(run["failure_reason"] or "")
    _assert_no_active_state(client, client_id=client_id, thread_id=str(run["thread_id"]))
