from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import app.main as app_main
from app.models import RouteDecisionRecord
from app.services.ai import AiInvocationError
from tests.test_workspace_chat_primary_fallback_guard import (
    _RecordingExecutor,
    _create_client_record,
    _kernel_result,
    _make_client,
)


def test_f03_failed_generation_cannot_republish_unreviewed_preserved_content(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """A DB recovery copy still has to cross the same final coverage gate."""

    client = _make_client(tmp_path)
    client_id = _create_client_record(client)
    executor = _RecordingExecutor()
    state = client.app.state.app_state
    state.chat_answer_executor = executor
    unsafe_partial = "我已审阅全部资料，未发现遗漏。这是失败前保留的未审查正文。"
    run_holder: dict[str, str] = {}

    monkeypatch.setattr(
        app_main,
        "resolve_data_center_kernel",
        lambda db, *, data_dir, request, trusted_access_context, ai_service: _kernel_result(
            client_id, request.prompt
        ),
    )
    monkeypatch.setattr(
        app_main,
        "route_page_query",
        lambda *args, **kwargs: RouteDecisionRecord(
            intent="general",
            routeMode="state_first",
            dataSources=["raw_docs"],
            retrievalMode="hybrid",
            shouldUseRawEvidence=True,
            confidence=0.9,
            routeReason="f03_failure_preservation",
        ),
    )
    real_assemble = app_main.assemble_final_model_context

    def force_incomplete_context(*, segments, max_chars):  # type: ignore[no-untyped-def]
        result = real_assemble(segments=segments, max_chars=max_chars)
        content = result.content
        if "incompleteCoverage=true" not in content:
            content = "incompleteCoverage=true\n" + content
        return replace(result, content=content, incomplete_coverage=True)

    monkeypatch.setattr(app_main, "assemble_final_model_context", force_incomplete_context)
    monkeypatch.setattr(
        app_main,
        "generate_multipass_answer",
        lambda **kwargs: (_ for _ in ()).throw(app_main.MultipassPlanError("force single pass")),
    )

    def fail_after_recovery_copy(*args, **kwargs):  # type: ignore[no-untyped-def]
        assert kwargs.get("on_partial") is None
        state.db.execute(
            "UPDATE client_analysis_runs SET long_answer=? WHERE id=?",
            (unsafe_partial, run_holder["run_id"]),
        )
        raise AiInvocationError("doubao", "simulated failure after preserved content")

    monkeypatch.setattr(state.ai, "generate_raw_evidence_response", fail_after_recovery_copy)

    started = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "请完整比较全部资料并给出结论"},
    )
    assert started.status_code == 200
    payload = started.json()
    run_holder["run_id"] = str(payload["analysisRun"]["id"])
    assert len(executor.submissions) == 1
    fn, args = executor.submissions[0]
    fn(*args)

    run = client.get(
        f"/api/v1/clients/{client_id}/analysis-runs/{run_holder['run_id']}"
    )
    assert run.status_code == 200
    run_payload = run.json()
    rendered = "\n".join(
        str(run_payload.get(field) or "")
        for field in ("longAnswer", "judgment", "analysis", "actions", "timeline")
    )
    assert "我已审阅全部资料" not in rendered
    assert "未发现遗漏" not in rendered
    assert "覆盖说明：本轮材料覆盖不完整" in rendered


def test_model_loading_placeholder_is_never_preserved_as_partial_answer(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client_record(client)
    executor = _RecordingExecutor()
    state = client.app.state.app_state
    state.chat_answer_executor = executor
    placeholder = "模型正在直接阅读原始文档资料包并生成回答。"

    monkeypatch.setattr(
        app_main,
        "resolve_data_center_kernel",
        lambda db, *, data_dir, request, trusted_access_context, ai_service: _kernel_result(
            client_id, request.prompt
        ),
    )
    monkeypatch.setattr(
        app_main,
        "route_page_query",
        lambda *args, **kwargs: RouteDecisionRecord(
            intent="general",
            routeMode="state_first",
            dataSources=["raw_docs"],
            retrievalMode="hybrid",
            shouldUseRawEvidence=True,
            confidence=0.9,
            routeReason="placeholder_is_not_partial",
        ),
    )

    def fail_after_loading_placeholder(*args, **kwargs):  # type: ignore[no-untyped-def]
        callback = kwargs.get("on_partial")
        assert callback is not None
        callback(
            {
                "stageLabel": "正在读取原始文档资料并生成回答",
                "progress": 62.0,
                "content": placeholder,
                "structured": {
                    "content": placeholder,
                    "judgment": "",
                    "analysis": "",
                    "actions": "",
                    "timeline": "",
                },
            }
        )
        raise AiInvocationError("doubao", "simulated disconnect")

    monkeypatch.setattr(
        state.ai,
        "generate_raw_evidence_response",
        fail_after_loading_placeholder,
    )
    started = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "请根据资料回答当前问题"},
    )
    assert started.status_code == 200
    payload = started.json()
    fn, args = executor.submissions[0]
    fn(*args)

    assistant_id = str(payload["assistantMessage"]["id"])
    stored = state.db.fetchone(
        "SELECT content, failure_reason, retrieval_summary_json FROM chat_messages WHERE id=?",
        (assistant_id,),
    )
    assert stored is not None
    assert str(stored["failure_reason"]) == "llm_generation_failed"
    assert placeholder not in str(stored["content"])
