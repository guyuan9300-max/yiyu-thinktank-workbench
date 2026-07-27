"""F-04 RED：聊天启动前必须重新授权用户选中的工作资料。

这些测试只定义安全合同，不修改生产实现。当前实现会把
``workingDocumentIds`` 原样交给后台，并且先写入聊天消息与分析任务；因此本文件
在 F-04 第二施工片实现前应当保持 RED。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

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


def _make_client(tmp_path: Path) -> tuple[TestClient, RecordingExecutor]:
    client = TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False)
    client.__enter__()
    executor = RecordingExecutor()
    client.app.state.app_state.chat_answer_executor = executor
    return client, executor


def _create_customer(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": name,
            "domain": "公益",
            "type": "内部陪伴",
            "intro": "F-04 工作资料重新授权回执合同测试",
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
    raise AssertionError(f"资料导入任务未结束：{latest}")


def _import_searchable_document(
    client: TestClient,
    tmp_path: Path,
    client_id: str,
    marker: str,
    *,
    content: str | None = None,
) -> str:
    source = tmp_path / f"{marker}.md"
    source.write_text(
        content
        or f"# {marker}\n\n这是 {marker} 的唯一事实，用于重新授权回执合同测试。",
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
    assert document_id, "搜索结果必须先提供稳定资料编号"
    return document_id


def _side_effect_counts(client: TestClient, client_id: str) -> tuple[int, int]:
    db = client.app.state.app_state.db
    message_count = int(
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
    run_count = int(
        db.scalar(
            "SELECT COUNT(*) FROM client_analysis_runs WHERE client_id = ?",
            (client_id,),
        )
        or 0
    )
    return message_count, run_count


def _receipt_from_response(response: Any) -> dict[str, Any] | None:
    body = response.json()
    if isinstance(body.get("workingDocumentReceipt"), dict):
        return body["workingDocumentReceipt"]
    detail = body.get("detail")
    if isinstance(detail, dict) and isinstance(detail.get("workingDocumentReceipt"), dict):
        return detail["workingDocumentReceipt"]
    return None


def _receipt_value(candidate: object, key: str) -> object:
    if isinstance(candidate, dict):
        return candidate.get(key)
    return getattr(candidate, key, None)


def _assert_rejected_without_side_effects(
    client: TestClient,
    *,
    client_id: str,
    response: Any,
    before: tuple[int, int],
) -> dict[str, Any]:
    after = _side_effect_counts(client, client_id)
    assert response.status_code == 409 and after == before, (
        "工作资料只要有一项未通过服务器重新授权，就必须整单拒绝，"
        "且不能先插入 chat_messages 或 client_analysis_runs；"
        f"实际状态码={response.status_code}，写入前={before}，写入后={after}，响应={response.text}"
    )
    receipt = _receipt_from_response(response)
    assert receipt is not None, "拒绝也必须返回中文可解释的工作资料回执"
    assert receipt.get("decision") == "rejected"
    assert receipt.get("executionAllowed") is False
    return receipt


def test_valid_search_document_returns_server_receipt_and_frozen_enqueue(
    tmp_path: Path,
) -> None:
    """全接收时，前台 ID、服务器回执和后台精确白名单必须是同一集合。"""

    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 合法资料客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, "F04合法资料")

    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "只根据选中的资料回答", "workingDocumentIds": [document_id]},
    )
    assert response.status_code == 200, response.text
    receipt = _receipt_from_response(response)
    assert receipt is not None, "ChatStartResponse 缺少 workingDocumentReceipt"
    assert receipt.get("decision") == "accepted"
    assert receipt.get("executionAllowed") is True
    assert receipt.get("requestedIds") == [document_id]
    assert receipt.get("acceptedIds") == [document_id]
    assert receipt.get("rejectedItems") == []
    assert len(str(receipt.get("scopeHash") or "")) >= 32
    assert len(str(receipt.get("authorityHash") or "")) >= 32
    lifecycle_versions = receipt.get("lifecycleVersions")
    assert isinstance(lifecycle_versions, dict) and lifecycle_versions, (
        "回执必须冻结来源 lifecycle_version，或提供等价的再次授权代次"
    )

    assert len(executor.submissions) == 1
    _, args = executor.submissions[0]
    submitted_lists = {
        tuple(str(item) for item in candidate)
        for candidate in args
        if isinstance(candidate, (list, tuple))
    }
    submitted_receipts = [
        candidate
        for candidate in args
        if _receipt_value(candidate, "scopeHash") == receipt["scopeHash"]
        and _receipt_value(candidate, "authorityHash") == receipt["authorityHash"]
    ]
    assert (document_id,) in submitted_lists, "后台任务必须只收到服务器接收后的精确资料白名单"
    assert submitted_receipts, "后台任务必须收到与 ChatStartResponse 相同的服务器授权回执"
    persisted_receipt = (
        response.json().get("assistantMessage", {}).get("retrievalSummary", {}).get("workingDocumentReceipt")
    )
    assert isinstance(persisted_receipt, dict), "助手消息必须持久化本轮资料授权回执，便于审计真正使用边界"
    assert persisted_receipt.get("authorityHash") == receipt["authorityHash"]


def test_historical_duplicate_source_receipts_are_canonicalized_for_working_document(
    tmp_path: Path,
) -> None:
    """同一原件的历史重复来源不能让工作台回执暴露双权威。"""

    client, _executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 历史重复来源客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, "F04历史重复来源资料")
    db = client.app.state.app_state.db
    v2_row = db.fetchone(
        "SELECT id FROM v2_documents WHERE client_id = ? AND document_id = ?",
        (client_id, document_id),
    )
    assert v2_row is not None
    raw_reference = str(v2_row["id"])
    source_row = db.fetchone(
        "SELECT * FROM source_registry WHERE client_id = ? AND raw_reference = ? AND status = 'active'",
        (client_id, raw_reference),
    )
    assert source_row is not None
    duplicate = dict(source_row)
    duplicate["source_id"] = f"{duplicate['source_id']}_dup"
    duplicate["capture_time"] = "2026-07-20T23:59:59+00:00"
    duplicate["created_at"] = "2026-07-20T23:59:59+00:00"
    duplicate["updated_at"] = "2026-07-20T23:59:59+00:00"
    columns = list(duplicate)
    placeholders = ",".join("?" for _ in columns)
    db.execute(
        f"INSERT INTO source_registry({','.join(columns)}) VALUES({placeholders})",
        tuple(duplicate[column] for column in columns),
    )
    assert int(
        db.scalar(
            """
            SELECT COUNT(*) FROM source_registry
             WHERE client_id = ? AND raw_reference = ? AND status = 'active'
            """,
            (client_id, raw_reference),
        )
        or 0
    ) == 2

    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "只根据选中的资料回答", "workingDocumentIds": [document_id]},
    )
    assert response.status_code == 200, response.text
    receipt = _receipt_from_response(response)
    assert receipt is not None
    lifecycle_versions = receipt.get("lifecycleVersions")
    assert isinstance(lifecycle_versions, dict)
    assert len(lifecycle_versions) == 1
    assert duplicate["source_id"] not in lifecycle_versions


def test_mixed_valid_cross_client_and_unknown_ids_are_rejected_atomically(
    tmp_path: Path,
) -> None:
    """合法项不能掩盖跨客户项和不存在项，也不能被部分静默执行。"""

    client, executor = _make_client(tmp_path)
    client_a = _create_customer(client, "F04 客户甲")
    client_b = _create_customer(client, "F04 客户乙")
    own_id = _import_searchable_document(client, tmp_path, client_a, "F04甲资料")
    foreign_id = _import_searchable_document(client, tmp_path, client_b, "F04乙资料")
    missing_id = "doc_f04_missing_stable_id"
    requested = [own_id, foreign_id, missing_id]
    before = _side_effect_counts(client, client_a)

    response = client.post(
        f"/api/v1/clients/{client_a}/workspace/chat/start",
        json={"prompt": "混合资料不能部分执行", "workingDocumentIds": requested},
    )
    receipt = _assert_rejected_without_side_effects(
        client,
        client_id=client_a,
        response=response,
        before=before,
    )
    assert receipt.get("requestedIds") == requested
    assert receipt.get("acceptedIds") == [own_id]
    rejected = {
        str(item.get("requestedId") or ""): str(item.get("reasonCode") or "")
        for item in receipt.get("rejectedItems") or []
        if isinstance(item, dict)
    }
    assert rejected.get(foreign_id) in {"DOCUMENT_NOT_AUTHORIZED", "DOCUMENT_CLIENT_MISMATCH"}
    assert rejected.get(missing_id) in {"DOCUMENT_NOT_AUTHORIZED", "DOCUMENT_NOT_FOUND"}
    assert executor.submissions == [], "整单拒绝后禁止派发后台生成"


def test_blank_stable_id_is_rejected_before_chat_writes(tmp_path: Path) -> None:
    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 缺编号客户")
    before = _side_effect_counts(client, client_id)

    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "空编号不能进入后台", "workingDocumentIds": ["   "]},
    )
    receipt = _assert_rejected_without_side_effects(
        client,
        client_id=client_id,
        response=response,
        before=before,
    )
    rejected = receipt.get("rejectedItems") or []
    assert rejected and rejected[0].get("reasonCode") == "STABLE_DOCUMENT_ID_REQUIRED"
    assert executor.submissions == []


@pytest.mark.parametrize(
    ("mutation", "allowed_reason_codes"),
    [
        ("not_searchable", {"DOCUMENT_NOT_SEARCHABLE", "DOCUMENT_NOT_AUTHORIZED"}),
        ("document_revoked", {"DOCUMENT_REVOKED", "DOCUMENT_NOT_AUTHORIZED"}),
        ("source_revoked", {"SOURCE_REVOKED", "DOCUMENT_NOT_AUTHORIZED"}),
    ],
)
def test_revoked_or_unsearchable_document_is_rejected_before_chat_writes(
    tmp_path: Path,
    mutation: str,
    allowed_reason_codes: set[str],
) -> None:
    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, f"F04 {mutation} 客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, f"F04_{mutation}")
    db = client.app.state.app_state.db

    if mutation == "not_searchable":
        db.execute("UPDATE documents SET is_searchable = 0 WHERE id = ?", (document_id,))
    elif mutation == "document_revoked":
        db.execute("UPDATE documents SET lifecycle_status = 'revoked' WHERE id = ?", (document_id,))
    else:
        v2_rows = db.fetchall(
            "SELECT id FROM v2_documents WHERE client_id = ? AND document_id = ?",
            (client_id, document_id),
        )
        references = [document_id, *(str(row["id"]) for row in v2_rows)]
        placeholders = ",".join("?" for _ in references)
        source_count = int(
            db.scalar(
                f"SELECT COUNT(*) FROM source_registry WHERE client_id = ? AND raw_reference IN ({placeholders})",
                (client_id, *references),
            )
            or 0
        )
        assert source_count > 0, "导入资料必须登记来源通行证，才能验证来源单独撤销"
        db.execute(
            f"""
            UPDATE source_registry
               SET status = 'revoked', lifecycle_version = lifecycle_version + 1
             WHERE client_id = ? AND raw_reference IN ({placeholders})
            """,
            (client_id, *references),
        )

    before = _side_effect_counts(client, client_id)
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "失效资料不能进入回答", "workingDocumentIds": [document_id]},
    )
    receipt = _assert_rejected_without_side_effects(
        client,
        client_id=client_id,
        response=response,
        before=before,
    )
    rejected = receipt.get("rejectedItems") or []
    assert rejected and rejected[0].get("reasonCode") in allowed_reason_codes
    assert executor.submissions == []


def test_cross_sandbox_and_organization_scope_is_rejected_before_chat_writes(
    tmp_path: Path,
) -> None:
    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 跨组织客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, "F04跨组织资料")
    db = client.app.state.app_state.db
    timestamp = "2026-07-20T12:00:00+08:00"
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, organization_name,
            identity_state, created_at, updated_at
        ) VALUES(?, 'organization', ?, 'active', ?, ?, 'verified', ?, ?)
        """,
        ("sbx_f04_other", "F04 其他组织", "org_f04_other", "F04 其他组织", timestamp, timestamp),
    )
    db.execute(
        "UPDATE clients SET sandbox_id = ?, updated_at = ? WHERE id = ?",
        ("sbx_f04_other", timestamp, client_id),
    )
    before = _side_effect_counts(client, client_id)

    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "跨范围资料不能回答", "workingDocumentIds": [document_id]},
    )
    receipt = _assert_rejected_without_side_effects(
        client,
        client_id=client_id,
        response=response,
        before=before,
    )
    rejected = receipt.get("rejectedItems") or []
    assert rejected and rejected[0].get("reasonCode") in {
        "WORKSPACE_SCOPE_MISMATCH",
        "DOCUMENT_NOT_AUTHORIZED",
    }
    assert executor.submissions == []


def test_lifecycle_change_after_start_invalidates_queued_receipt_before_retrieval(
    tmp_path: Path,
) -> None:
    """授权和后台读取之间发生撤销时，旧回执不得继续读取任何资料。"""

    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 并发撤销客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, "F04并发撤销资料")
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "并发撤销后不能检索", "workingDocumentIds": [document_id]},
    )
    assert response.status_code == 200, response.text
    receipt = _receipt_from_response(response)
    assert receipt is not None, "并发安全需要服务器回执作为后台再次核验的依据"
    assert len(executor.submissions) == 1

    db = client.app.state.app_state.db
    v2_rows = db.fetchall(
        "SELECT id FROM v2_documents WHERE client_id = ? AND document_id = ?",
        (client_id, document_id),
    )
    references = [document_id, *(str(row["id"]) for row in v2_rows)]
    placeholders = ",".join("?" for _ in references)
    db.execute(
        f"""
        UPDATE source_registry
           SET status = 'revoked', lifecycle_version = lifecycle_version + 1
         WHERE client_id = ? AND raw_reference IN ({placeholders})
        """,
        (client_id, *references),
    )
    db.execute(
        "UPDATE documents SET lifecycle_status = 'revoked', is_searchable = 0 WHERE id = ?",
        (document_id,),
    )
    db.execute(
        "UPDATE v2_documents SET lifecycle_status = 'revoked', is_searchable = 0 WHERE document_id = ?",
        (document_id,),
    )

    fn, args = executor.submissions[0]
    assert callable(fn)
    fn(*args)

    assistant_id = str(response.json()["assistantMessage"]["id"])
    run_id = str(response.json()["analysisRun"]["id"])
    assistant = client.get(
        f"/api/v1/clients/{client_id}/workspace/chat/messages/{assistant_id}"
    )
    assert assistant.status_code == 200, assistant.text
    assert assistant.json().get("status") == "failed"
    assert assistant.json().get("failureReason") == "working_document_authority_changed"
    run = client.get(f"/api/v1/clients/{client_id}/analysis-runs/{run_id}")
    assert run.status_code == 200, run.text
    assert run.json().get("status") == "failed"
    assert run.json().get("failureReason") == "working_document_authority_changed"


def test_lifecycle_change_during_generation_discards_late_answer_before_publish(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """模型读取后才撤销时，迟到的正文也不得覆盖安全拒绝。"""

    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 生成期间撤销客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, "F04生成期间撤销资料")
    db = client.app.state.app_state.db
    generated_secret = "这是撤销后绝对不得公开的迟到模型正文"
    generation_calls = 0

    def revoke_during_generation(*_args: object, **_kwargs: object) -> AiStructuredResponse:
        nonlocal generation_calls
        generation_calls += 1
        v2_rows = db.fetchall(
            "SELECT id FROM v2_documents WHERE client_id = ? AND document_id = ?",
            (client_id, document_id),
        )
        references = [document_id, *(str(row["id"]) for row in v2_rows)]
        placeholders = ",".join("?" for _ in references)
        db.execute(
            f"""
            UPDATE source_registry
               SET status = 'revoked', lifecycle_version = lifecycle_version + 1
             WHERE client_id = ? AND raw_reference IN ({placeholders})
            """,
            (client_id, *references),
        )
        db.execute(
            "UPDATE documents SET lifecycle_status = 'revoked', is_searchable = 0 WHERE id = ?",
            (document_id,),
        )
        db.execute(
            "UPDATE v2_documents SET lifecycle_status = 'revoked', is_searchable = 0 WHERE document_id = ?",
            (document_id,),
        )
        return AiStructuredResponse(
            content=generated_secret,
            judgment=generated_secret,
            analysis=generated_secret,
            actions=generated_secret,
            timeline=generated_secret,
        )

    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_raw_evidence_response",
        revoke_during_generation,
    )
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "只根据选中资料回答", "workingDocumentIds": [document_id]},
    )
    assert response.status_code == 200, response.text
    assert len(executor.submissions) == 1

    fn, args = executor.submissions[0]
    assert callable(fn)
    fn(*args)

    assistant_id = str(response.json()["assistantMessage"]["id"])
    assistant = client.get(
        f"/api/v1/clients/{client_id}/workspace/chat/messages/{assistant_id}"
    )
    assert assistant.status_code == 200, assistant.text
    payload = assistant.json()
    assert generation_calls == 1, "必须真的进入模型生成，才能覆盖 TOCTOU 窗口"
    assert payload["status"] == "failed"
    assert payload["failureReason"] == "working_document_authority_changed"
    assert payload["llmInvoked"] is True, "审计层必须保留已发生的模型成本"
    assert payload["evidence"] == []
    assert generated_secret not in payload["content"]
    assert payload["retrievalSummary"]["authorityChangedPhase"] == "before_publish"
    assert payload["retrievalSummary"]["generationDiscarded"] is True
    assert int(db.scalar("SELECT COUNT(*) FROM answer_runs WHERE prompt = ?", ("只根据选中资料回答",)) or 0) == 0

    run_id = str(response.json()["analysisRun"]["id"])
    run = client.get(f"/api/v1/clients/{client_id}/analysis-runs/{run_id}")
    assert run.status_code == 200, run.text
    assert run.json()["status"] == "failed"
    assert run.json()["failureReason"] == "working_document_authority_changed"


def test_stale_terminal_decision_cannot_be_overwritten_by_late_model_result(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """收口器已经签发终态后，迟到模型正文必须整单丢弃。"""

    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 迟到模型终态客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, "F04迟到模型资料")
    db = client.app.state.app_state.db
    terminal_content = "后台回答任务中断或超时，已自动收口。"
    late_secret = "LATE_MODEL_RESULT_MUST_NEVER_OVERWRITE_TERMINAL"
    assistant_id = ""
    run_id = ""

    def finish_after_terminal(*_args: object, **_kwargs: object) -> AiStructuredResponse:
        assert assistant_id and run_id
        db.execute(
            """
            UPDATE chat_messages
               SET content=?, status='success', answer_mode='system_failure',
                   evidence_status='none', failure_reason='analysis_run_stale_recovered',
                   retrieval_summary_json=?
             WHERE id=?
            """,
            (
                terminal_content,
                json.dumps(
                    {
                        "phase": "failed",
                        "answerTruthContract": {
                            "version": "v1",
                            "verdict": "unavailable",
                            "failureReason": "analysis_run_stale_recovered",
                        },
                    },
                    ensure_ascii=False,
                ),
                assistant_id,
            ),
        )
        db.execute(
            """
            UPDATE client_analysis_runs
               SET status='failed', phase='failed',
                   failure_reason='analysis_run_stale_recovered'
             WHERE id=?
            """,
            (run_id,),
        )
        return AiStructuredResponse(
            content=late_secret,
            judgment=late_secret,
            analysis=late_secret,
            actions=late_secret,
            timeline=late_secret,
        )

    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_raw_evidence_response",
        finish_after_terminal,
    )
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "只根据选中资料回答", "workingDocumentIds": [document_id]},
    )
    assert response.status_code == 200, response.text
    assistant_id = str(response.json()["assistantMessage"]["id"])
    run_id = str(response.json()["analysisRun"]["id"])

    fn, args = executor.submissions[0]
    assert callable(fn)
    fn(*args)

    stored = db.fetchone(
        "SELECT content, status, answer_mode, failure_reason FROM chat_messages WHERE id=?",
        (assistant_id,),
    )
    assert stored is not None
    assert str(stored["content"]) == terminal_content
    assert str(stored["status"]) == "success"
    assert str(stored["answer_mode"]) == "system_failure"
    assert str(stored["failure_reason"]) == "analysis_run_stale_recovered"
    assert late_secret not in str(stored["content"])
    assert int(
        db.scalar(
            "SELECT COUNT(*) FROM answer_runs WHERE prompt='只根据选中资料回答'"
        )
        or 0
    ) == 0


def test_successful_answer_preserves_the_published_working_document_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The final answer must retain the same authority receipt that passed publish."""

    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 最终回执客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, "F04最终回执资料")
    generated = "这份回答只使用通过服务器核验的 F04 最终回执资料。"

    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_raw_evidence_response",
        lambda *_args, **_kwargs: AiStructuredResponse(
            content=generated,
            judgment=generated,
            analysis=generated,
            actions=generated,
            timeline=generated,
        ),
    )
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "只根据选中资料回答", "workingDocumentIds": [document_id]},
    )
    assert response.status_code == 200, response.text
    start_receipt = response.json()["workingDocumentReceipt"]
    assert len(executor.submissions) == 1

    fn, args = executor.submissions[0]
    assert callable(fn)
    fn(*args)

    assistant_id = str(response.json()["assistantMessage"]["id"])
    assistant = client.get(
        f"/api/v1/clients/{client_id}/workspace/chat/messages/{assistant_id}"
    )
    assert assistant.status_code == 200, assistant.text
    payload = assistant.json()
    assert payload["status"] == "success"
    final_receipt = payload["retrievalSummary"].get("workingDocumentReceipt")
    assert isinstance(final_receipt, dict), (
        "最终回答不能在写回结果摘要时丢失已通过发布核验的资料授权回执"
    )
    assert final_receipt["acceptedIds"] == [document_id]
    assert final_receipt["scopeHash"] == start_receipt["scopeHash"]
    assert final_receipt["authorityHash"] == start_receipt["authorityHash"]
    assert final_receipt["lifecycleVersions"] == start_receipt["lifecycleVersions"]


def test_explicit_working_document_sends_authorized_full_text_not_only_top_hits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """点击引用后的严格问答必须把所选文件全文送到最终模型边界。"""

    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 严格全文阅读客户")
    selected_tail = "SELECTED_FILE_PAGE_9_UNIQUE_TAIL"
    decoy_secret = "UNSELECTED_FILE_MUST_NOT_REACH_MODEL"
    selected_content = "\n\n".join(
        [
            "# 严格全文阅读资料",
            "<!-- page: 1 -->\n第一页是检索容易命中的工作坊介绍。",
            "<!-- page: 4 -->\n第一天下午模块：团队共创。",
            "<!-- page: 6 -->\n第二天上午模块：机制设计。",
            f"<!-- page: 9 -->\n第二天下午模块：行动收口。{selected_tail}",
        ]
    )
    selected_id = _import_searchable_document(
        client,
        tmp_path,
        client_id,
        "F04严格全文资料",
        content=selected_content,
    )
    _import_searchable_document(
        client,
        tmp_path,
        client_id,
        "F04未选资料",
        content=f"# 未选资料\n\n{decoy_secret}",
    )
    captured_contexts: list[str] = []

    def capture_full_text(
        _prompt: str,
        _system_instruction: str,
        raw_evidence_pack: str,
        **_kwargs: object,
    ) -> AiStructuredResponse:
        captured_contexts.append(raw_evidence_pack)
        answer = (
            "1. 第一天上午：工作坊介绍（第1页）。\n"
            "2. 第一天下午：团队共创（第4页）。\n"
            "3. 第二天上午：机制设计（第6页）。\n"
            "4. 第二天下午：行动收口（第9页）。"
        )
        return AiStructuredResponse(
            content=answer,
            judgment=answer,
            analysis=answer,
            actions=answer,
            timeline=answer,
        )

    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_raw_evidence_response",
        capture_full_text,
    )
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={
            "prompt": (
                "请只依据当前已引用的文件回答：四个半天模块依次是什么？"
                "每项注明主要内容，并在每项后标注该文件中的页码；"
                "如果资料未明确就说未明确，不要补充常识。"
            ),
            "workingDocumentIds": [selected_id],
        },
    )
    assert response.status_code == 200, response.text
    assert len(executor.submissions) == 1
    fn, args = executor.submissions[0]
    assert callable(fn)
    fn(*args)

    assert len(captured_contexts) == 1
    model_context = captured_contexts[0]
    assert selected_tail in model_context, "所选文件第 9 页必须进入最终模型输入"
    assert "<!-- page: 6 -->" in model_context
    assert decoy_secret not in model_context, "未选文件不得泄漏到严格全文阅读包"

    assistant_id = str(response.json()["assistantMessage"]["id"])
    assistant = client.get(
        f"/api/v1/clients/{client_id}/workspace/chat/messages/{assistant_id}"
    )
    assert assistant.status_code == 200, assistant.text
    stored_row = client.app.state.app_state.db.fetchone(
        "SELECT retrieval_summary_json FROM chat_messages WHERE id=?",
        (assistant_id,),
    )
    assert stored_row is not None
    summary = json.loads(str(stored_row["retrieval_summary_json"] or "{}"))
    assert summary["materialPackProfile"] == "strict_working_document_fulltext_v1"
    assert summary["strictReadingPackDocumentIds"] == [selected_id]
    assert summary["strictReadingPackIncompleteCoverage"] is False
    assert int(summary["readingPassCount"]) >= 1


def test_working_document_authorize_endpoint_accepts_active_document_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """附件选择只冻结服务器回执，不调用模型，也不创建聊天或分析任务。"""

    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 附件只读授权客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, "F04附件授权资料")
    before = _side_effect_counts(client, client_id)

    def forbidden_model_call(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("附件只读授权端点禁止调用模型")

    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_raw_evidence_response",
        forbidden_model_call,
    )
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/working-documents/authorize",
        json={"workingDocumentIds": [document_id]},
    )

    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt["decision"] == "accepted"
    assert receipt["executionAllowed"] is True
    assert receipt["requestedIds"] == [document_id]
    assert receipt["acceptedIds"] == [document_id]
    assert receipt["rejectedItems"] == []
    assert receipt["lifecycleVersions"]
    assert document_id not in receipt["lifecycleVersions"]
    assert all(
        str(source_id).startswith("src_")
        for source_id in receipt["lifecycleVersions"]
    )
    assert _side_effect_counts(client, client_id) == before
    assert executor.submissions == []


def test_working_document_authorize_endpoint_rejects_revoked_document_read_only(
    tmp_path: Path,
) -> None:
    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 附件撤销客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, "F04附件撤销资料")
    db = client.app.state.app_state.db
    v2_rows = db.fetchall(
        "SELECT id FROM v2_documents WHERE client_id = ? AND document_id = ?",
        (client_id, document_id),
    )
    references = [document_id, *(str(row["id"]) for row in v2_rows)]
    placeholders = ",".join("?" for _ in references)
    db.execute(
        f"""
        UPDATE source_registry
           SET status = 'revoked', lifecycle_version = lifecycle_version + 1
         WHERE client_id = ? AND raw_reference IN ({placeholders})
        """,
        (client_id, *references),
    )
    before = _side_effect_counts(client, client_id)

    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/working-documents/authorize",
        json={"workingDocumentIds": [document_id]},
    )

    receipt = _assert_rejected_without_side_effects(
        client,
        client_id=client_id,
        response=response,
        before=before,
    )
    assert receipt["requestedIds"] == [document_id]
    assert receipt["acceptedIds"] == []
    assert receipt["rejectedItems"][0]["reasonCode"] in {
        "SOURCE_REVOKED",
        "DOCUMENT_NOT_AUTHORIZED",
    }
    assert executor.submissions == []


def test_working_document_authorize_endpoint_rejects_scope_mismatch_read_only(
    tmp_path: Path,
) -> None:
    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 附件跨范围客户")
    document_id = _import_searchable_document(client, tmp_path, client_id, "F04附件跨范围资料")
    db = client.app.state.app_state.db
    timestamp = "2026-07-23T12:00:00+08:00"
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, organization_name,
            identity_state, created_at, updated_at
        ) VALUES(?, 'organization', ?, 'active', ?, ?, 'verified', ?, ?)
        """,
        (
            "sbx_f04_attach_other",
            "F04 附件其他组织",
            "org_f04_attach_other",
            "F04 附件其他组织",
            timestamp,
            timestamp,
        ),
    )
    db.execute(
        "UPDATE clients SET sandbox_id = ?, updated_at = ? WHERE id = ?",
        ("sbx_f04_attach_other", timestamp, client_id),
    )
    before = _side_effect_counts(client, client_id)

    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/working-documents/authorize",
        json={"workingDocumentIds": [document_id]},
    )

    receipt = _assert_rejected_without_side_effects(
        client,
        client_id=client_id,
        response=response,
        before=before,
    )
    assert receipt["rejectedItems"][0]["reasonCode"] in {
        "WORKSPACE_SCOPE_MISMATCH",
        "DOCUMENT_NOT_AUTHORIZED",
    }
    assert executor.submissions == []


def test_working_document_authorize_endpoint_rejects_extra_fields_before_handler(
    tmp_path: Path,
) -> None:
    client, executor = _make_client(tmp_path)
    client_id = _create_customer(client, "F04 附件严格请求客户")
    before = _side_effect_counts(client, client_id)

    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/working-documents/authorize",
        json={
            "workingDocumentIds": [],
            "prompt": "该字段不属于只读授权请求",
        },
    )

    assert response.status_code == 422, response.text
    assert _side_effect_counts(client, client_id) == before
    assert executor.submissions == []
