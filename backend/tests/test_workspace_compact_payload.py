from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app


def make_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    return client


def create_workspace_client(client: TestClient) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "工作台紧凑载荷测试",
            "alias": "",
            "domain": "测试",
            "type": "内部",
            "intro": "只验证载荷边界",
            "stage": "active",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def seed_large_chat_and_completed_run(client: TestClient, client_id: str) -> tuple[str, str]:
    db = client.app.state.app_state.db
    thread_id = "thread_compact_payload"
    user_message_id = "message_compact_user"
    assistant_message_id = "message_compact_assistant"
    run_id = "analysis_compact_completed"
    created_at = "2026-07-19T08:00:00"
    huge_retrieval = json.dumps(
        {
            "answerTruthContract": {"version": "v1", "verdict": "accepted", "failureReason": None},
            "strictSourceScope": {"status": "not_applicable"},
            "diagnosticPayload": "证" * 40_000,
        },
        ensure_ascii=False,
    )
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
        (thread_id, client_id, "紧凑载荷验证", created_at, created_at),
    )
    for message_id, role, content, retrieval_summary in (
        (user_message_id, "user", "请保持完整业务问题", "{}"),
        (assistant_message_id, "assistant", "这是必须保留并可导出的完整回答。", huge_retrieval),
    ):
        db.execute(
            """
            INSERT INTO chat_messages(
                id, thread_id, role, content, structured_data_json, model_route, llm_invoked,
                provider_used, answer_mode, evidence_status, failure_reason, timing_json,
                retrieval_summary_json, evidence_json, status, created_at
            ) VALUES(?, ?, ?, ?, NULL, 'test-route', 1, 'test-provider',
                     'grounded_answer', 'sufficient', NULL, '{}', ?, '[]', 'success', ?)
            """,
            (message_id, thread_id, role, content, retrieval_summary, created_at),
        )
    db.execute(
        """
        INSERT INTO client_analysis_runs(
            id, client_id, thread_id, user_message_id, assistant_message_id, question,
            status, phase, progress, progress_floor, progress_ceiling, stage_label, elapsed_ms,
            evidence_summary_json, long_answer, structured_summary_json, long_answer_status,
            summary_status, answer_mode, llm_invoked, provider_used, failure_reason, timing_json,
            created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, '请保持完整业务问题', 'completed', 'completed',
                 100, 100, 100, '已完成', 321,
                 ?, ?, '{}', 'ready', 'ready', 'grounded_answer', 1,
                 'test-provider', NULL, '{}', ?, ?)
        """,
        (
            run_id,
            client_id,
            thread_id,
            user_message_id,
            assistant_message_id,
            json.dumps({"summaryText": "据" * 40_000}, ensure_ascii=False),
            "答" * 40_000,
            created_at,
            created_at,
        ),
    )
    return thread_id, assistant_message_id


def test_compact_workspace_defers_heavy_evidence_without_losing_conversation(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    client_id = create_workspace_client(client)
    thread_id, assistant_message_id = seed_large_chat_and_completed_run(client, client_id)

    full_response = client.get(f"/api/v1/clients/{client_id}/workspace")
    traced_sql: list[str] = []
    client.app.state.app_state.db.conn.set_trace_callback(traced_sql.append)
    try:
        compact_response = client.get(f"/api/v1/clients/{client_id}/workspace?compactPayload=true")
    finally:
        client.app.state.app_state.db.conn.set_trace_callback(None)

    assert full_response.status_code == 200, full_response.text
    assert compact_response.status_code == 200, compact_response.text
    full = full_response.json()
    compact = compact_response.json()

    full_message = next(item for item in full["recentMessages"] if item["id"] == assistant_message_id)
    compact_message = next(item for item in compact["recentMessages"] if item["id"] == assistant_message_id)
    assert len(full_message["retrievalSummary"]["diagnosticPayload"]) == 40_000
    assert compact_message["retrievalSummary"] == {}
    assert compact_message["evidence"] == []
    assert compact_message["content"] == full_message["content"]
    assert compact_message["threadId"] == thread_id
    assert compact_message["role"] == "assistant"
    assert compact_message["payloadProjection"] == "summary"
    assert full_message["payloadProjection"] == "full"
    for message in (full_message, compact_message):
        assert message["status"] == "success"
        assert message["evidenceStatus"] == "sufficient"
        assert message["llmInvoked"] is True

    assert len(full["analysisRuns"][0]["evidenceSummary"]["summaryText"]) == 40_000
    assert compact["analysisRuns"][0]["evidenceSummary"]["summaryText"] == ""
    assert compact["analysisRuns"][0]["longAnswer"] is None
    assert compact["analysisRuns"][0]["assistantMessage"] is None
    assert compact["analysisRuns"][0]["status"] == "completed"
    assert compact["analysisRuns"][0]["threadId"] == thread_id

    detail = client.get(f"/api/v1/clients/{client_id}/workspace/chat/threads/{thread_id}")
    assert detail.status_code == 200, detail.text
    detail_message = next(item for item in detail.json()["messages"] if item["id"] == assistant_message_id)
    assert len(detail_message["retrievalSummary"]["diagnosticPayload"]) == 40_000
    assert detail_message["payloadProjection"] == "full"
    assert detail_message["status"] == "success"
    assert detail_message["evidenceStatus"] == "sufficient"
    assert detail_message["llmInvoked"] is True

    assert len(compact_response.content) < len(full_response.content) / 4

    compact_message_sql = next(sql for sql in traced_sql if "FROM chat_messages m" in sql)
    assert "m.*" not in compact_message_sql
    assert "json_extract(m.retrieval_summary_json" in compact_message_sql
    assert "SELECT m.retrieval_summary_json" not in compact_message_sql
    assert "evidence_json" not in compact_message_sql
    compact_analysis_sql = next(
        sql
        for sql in traced_sql
        if "FROM client_analysis_runs" in sql and "ORDER BY updated_at DESC LIMIT 12" in sql
    )
    assert "SELECT *" not in compact_analysis_sql
    assert "long_answer," not in compact_analysis_sql
    assert "evidence_summary_json" not in compact_analysis_sql


def test_compact_workspace_truth_rejection_is_safe_and_minimal(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    client_id = create_workspace_client(client)
    _, assistant_message_id = seed_large_chat_and_completed_run(client, client_id)
    client.app.state.app_state.db.execute(
        """
        UPDATE chat_messages
        SET content = ?, answer_mode = 'grounded_fallback', failure_reason = ?,
            retrieval_summary_json = ?
        WHERE id = ?
        """,
        (
            "历史错误正文：2026 年确认试点。",
            # This is the real legacy shape: the generic column only says the
            # answer needs a retry; the canonical truth reason lives in JSON.
            "needs_retry",
            json.dumps(
                {
                    "answerQuality": {
                        "grade": "fail",
                        "reason": "unsupported_source_assertion",
                        "unsupportedSourceAssertions": ["2026年"],
                    },
                    "diagnosticPayload": "绝不能进入紧凑接口" * 10_000,
                },
                ensure_ascii=False,
            ),
            assistant_message_id,
        ),
    )

    response = client.get(f"/api/v1/clients/{client_id}/workspace?compactPayload=true")

    assert response.status_code == 200, response.text
    message = next(item for item in response.json()["recentMessages"] if item["id"] == assistant_message_id)
    assert "2026" not in message["content"]
    assert message["status"] == "failed"
    assert message["evidenceStatus"] == "none"
    assert message["llmInvoked"] is False
    assert message["failureReason"] == "unsupported_source_assertion"
    assert message["retrievalSummary"] == {
        "failureReason": "unsupported_source_assertion",
        "answerUsability": {
            "deliveryCompleted": True,
            "qualityStatus": "rejected",
            "failureReason": "unsupported_source_assertion",
            "usableForDisplay": False,
            "usableForDerivative": False,
            "publicProjectionMode": "safe_failure",
        },
    }
    assert "diagnosticPayload" not in response.text


def test_compact_workspace_truth_rejection_extracts_only_scalar_reason_from_huge_legacy_json(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    client_id = create_workspace_client(client)
    _, assistant_message_id = seed_large_chat_and_completed_run(client, client_id)
    client.app.state.app_state.db.execute(
        """
        UPDATE chat_messages
        SET content = '历史错误正文：2026 年确认试点。',
            answer_mode = 'grounded_fallback', failure_reason = 'needs_retry',
            retrieval_summary_json = ?
        WHERE id = ?
        """,
        (
            json.dumps(
                {
                    "answerQuality": {
                        "reason": "unsupported_source_assertion",
                        "unsupportedSourceAssertions": ["2026年"],
                    },
                    "diagnosticPayload": "绝不能搬进 Python 或接口" * 100_000,
                },
                ensure_ascii=False,
            ),
            assistant_message_id,
        ),
    )
    traced_sql: list[str] = []
    client.app.state.app_state.db.conn.set_trace_callback(traced_sql.append)
    try:
        response = client.get(f"/api/v1/clients/{client_id}/workspace?compactPayload=true")
    finally:
        client.app.state.app_state.db.conn.set_trace_callback(None)

    assert response.status_code == 200, response.text
    assert "diagnosticPayload" not in response.text
    message = next(item for item in response.json()["recentMessages"] if item["id"] == assistant_message_id)
    assert "2026" not in message["content"]
    assert message["failureReason"] == "unsupported_source_assertion"
    assert message["retrievalSummary"]["answerUsability"]["usableForDisplay"] is False
    compact_message_sql = next(sql for sql in traced_sql if "FROM chat_messages m" in sql)
    assert "json_extract(m.retrieval_summary_json" in compact_message_sql
    assert "SELECT m.retrieval_summary_json" not in compact_message_sql


def test_legacy_deliverable_without_truth_contract_fails_closed_in_full_compact_and_actions(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    client_id = create_workspace_client(client)
    thread_id, assistant_message_id = seed_large_chat_and_completed_run(client, client_id)
    unsafe_content = "历史未复核正文：混入另一个项目的预算与人物。"
    client.app.state.app_state.db.execute(
        """
        UPDATE chat_messages
        SET content = ?, answer_mode = 'grounded_answer', failure_reason = NULL,
            structured_data_json = ?, evidence_json = ?, retrieval_summary_json = ?
        WHERE id = ?
        """,
        (
            unsafe_content,
            json.dumps(
                {
                    "content": unsafe_content,
                    "judgment": "不应公开",
                    "analysis": unsafe_content,
                    "actions": "创建错误任务",
                    "timeline": "立即",
                },
                ensure_ascii=False,
            ),
            json.dumps([{"title": "错误证据", "snippet": unsafe_content}], ensure_ascii=False),
            json.dumps(
                {
                    # This mirrors the real historical failure shape: optimistic
                    # legacy grades, but no v1 contract and no strict scope.
                    "answerQuality": {"grade": "pass", "reason": "model_self_grade"},
                    "workspaceAnswerFinalization": {"qualityStatus": "ready"},
                    "workspaceAnswerExperience": {
                        "actionCards": [{"actionType": "create_task", "title": "错误动作"}],
                    },
                    "diagnosticPayload": "不能进入 compact" * 20_000,
                },
                ensure_ascii=False,
            ),
            assistant_message_id,
        ),
    )

    full = client.get(f"/api/v1/clients/{client_id}/workspace")
    compact = client.get(f"/api/v1/clients/{client_id}/workspace?compactPayload=true")
    detail = client.get(f"/api/v1/clients/{client_id}/workspace/chat/threads/{thread_id}")
    action = client.post(
        f"/api/v1/workspace-answer-action-cards/{assistant_message_id}/create-task",
    )

    assert full.status_code == 200, full.text
    assert compact.status_code == 200, compact.text
    assert detail.status_code == 200, detail.text
    for payload in (full.json(), compact.json()):
        message = next(item for item in payload["recentMessages"] if item["id"] == assistant_message_id)
        assert unsafe_content not in message["content"]
        assert message["status"] == "failed"
        assert message["evidenceStatus"] == "none"
        assert message["llmInvoked"] is False
        assert message["failureReason"] == "legacy_answer_unreviewed"
        assert message["evidence"] == []
        assert message["retrievalSummary"]["answerUsability"]["usableForDerivative"] is False
    detail_message = next(item for item in detail.json()["messages"] if item["id"] == assistant_message_id)
    assert unsafe_content not in detail_message["content"]
    assert detail_message["status"] == "failed"
    assert detail_message["evidenceStatus"] == "none"
    assert detail_message["llmInvoked"] is False
    assert detail_message["structuredData"]["actions"] == "请补充能够确认该信息的原始资料后重试。"
    assert detail_message["evidence"] == []
    assert detail_message["retrievalSummary"]["actionSuggestions"] == []
    assert detail_message["retrievalSummary"]["proposalDrafts"] == []
    assert action.status_code == 409, action.text
    assert action.json()["detail"]["code"] == "legacy_answer_unreviewed"

    stored = client.app.state.app_state.db.fetchone(
        """SELECT content, status, evidence_status, llm_invoked,
                  evidence_json, retrieval_summary_json
           FROM chat_messages WHERE id = ?""",
        (assistant_message_id,),
    )
    assert stored is not None
    assert str(stored["content"]) == unsafe_content
    assert str(stored["status"]) == "success"
    assert str(stored["evidence_status"]) == "sufficient"
    assert int(stored["llm_invoked"]) == 1
    assert "错误证据" in str(stored["evidence_json"])
    assert "answerTruthContract" not in str(stored["retrieval_summary_json"])


def test_system_failure_keeps_original_prompt_but_remains_non_derivable(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    client_id = create_workspace_client(client)
    _, assistant_message_id = seed_large_chat_and_completed_run(client, client_id)
    system_prompt = "本轮模型没有成功完成回答，请稍后重试。"
    client.app.state.app_state.db.execute(
        """
        UPDATE chat_messages
        SET content = ?, answer_mode = 'system_failure', failure_reason = 'llm_generation_failed',
            retrieval_summary_json = ?
        WHERE id = ?
        """,
        (
            system_prompt,
            json.dumps(
                {
                    "answerTruthContract": {
                        "version": "v1",
                        "verdict": "unavailable",
                        "failureReason": "llm_generation_failed",
                    },
                    "strictSourceScope": {"status": "not_applicable"},
                }
            ),
            assistant_message_id,
        ),
    )

    full = client.get(f"/api/v1/clients/{client_id}/workspace")
    compact = client.get(f"/api/v1/clients/{client_id}/workspace?compactPayload=true")
    action = client.post(
        f"/api/v1/workspace-answer-action-cards/{assistant_message_id}/create-task",
    )

    assert full.status_code == 200, full.text
    assert compact.status_code == 200, compact.text
    for payload in (full.json(), compact.json()):
        message = next(item for item in payload["recentMessages"] if item["id"] == assistant_message_id)
        assert message["content"] == system_prompt
        assert message["answerMode"] == "system_failure"
        assert message["failureReason"] == "llm_generation_failed"
        assert message["retrievalSummary"].get("answerUsability", {}).get("usableForDerivative", False) is False
    assert action.status_code == 409, action.text
    assert action.json()["detail"]["code"] == "llm_generation_failed"
