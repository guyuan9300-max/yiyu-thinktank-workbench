from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import app.main as app_main
from app.main import create_app
from app.models import (
    AnswerMaterialRecord,
    AnswerPlanRecord,
    AiStructuredResponse,
    ContextQualityRecord,
    DataCenterKernelResultRecord,
    DataCenterScopeRecord,
    EvidenceItem,
    GroundedAnswerResult,
    PageContextPackRecord,
    RetrievalTraceRecord,
    RouteDecisionRecord,
)
from app.services.data_center_quality import validate_answer_quality
from app.services.answer_layer import build_answer_material
from app.services.evidence_selector import select_answer_evidence_with_trace
from app.services.workspace_answer_finalizer import finalize_workspace_answer
from app.services.workspace_answer_safety import (
    project_workspace_answer_public_payload,
    resolve_workspace_answer_usability,
)
from app.services.workspace_data_center_adapter import (
    build_consultant_synthesis_material_pack,
    build_open_workspace_answer_context,
)
from app.services.grounded_answer_truth import requires_exhaustive_evidence_coverage


def _evidence(
    *,
    item_id: str,
    title: str,
    excerpt: str,
    score: float,
    document_id: str,
    family_id: str,
    canonical_kind: str,
) -> EvidenceItem:
    return EvidenceItem(
        id=item_id,
        title=title,
        excerpt=excerpt,
        sourceType="knowledge_chunk",
        documentId=document_id,
        documentFamilyId=family_id,
        canonicalKind=canonical_kind,
        path=f"/test/{title}.md",
        score=score,
        retrievalStage="raw_chunk",
    )


def test_strict_file_grounding_rejects_year_absent_from_source() -> None:
    source = _evidence(
        item_id="raw-1",
        title="weekly_review.txt",
        excerpt="回顾 5 月初的补充协议，当时金额是 300 万。",
        score=0.9,
        document_id="doc-raw",
        family_id="family-weekly-review",
        canonical_kind="raw_file",
    )
    report = validate_answer_quality(
        prompt="请只根据已导入的 weekly_review.txt 回答；资料没有写的请明确说没有写。",
        content="资料显示，2026 年 5 月初签过补充协议，金额为 300 万。",
        answer_plan=AnswerPlanRecord(intent="general"),
        evidence=[source],
        answer_material=AnswerMaterialRecord(evidenceHighlights=[source]),
    )

    assert report["grade"] == "fail"
    assert report["reason"] == "unsupported_source_assertion"
    assert report["unsupportedSourceAssertions"] == ["2026年"]

    finalization = finalize_workspace_answer(
        content="资料显示，2026 年 5 月初签过补充协议，金额为 300 万。",
        answer_mode="grounded_answer",
        failure_reason=None,
        fallback_presentation_mode="full_answer",
        kernel_result=None,
        answer_quality=report,
        selected_evidence_count=1,
    )
    assert finalization.userVisibleQualityStatus == "needs_retry"
    assert finalization.shouldShowRetryBanner is True
    assert finalization.fallbackPresentationMode == "compact_user_answer"
    assert "2026" not in finalization.content
    assert "没有写年份" in finalization.content


def test_strict_file_grounding_accepts_year_when_source_contains_it() -> None:
    source = _evidence(
        item_id="raw-1",
        title="weekly_review.txt",
        excerpt="回顾 2026 年 5 月初的补充协议，当时金额是 300 万。",
        score=0.9,
        document_id="doc-raw",
        family_id="family-weekly-review",
        canonical_kind="raw_file",
    )
    report = validate_answer_quality(
        prompt="请只根据已导入的 weekly_review.txt 回答。",
        content="资料显示，2026 年 5 月初签过补充协议。",
        answer_plan=AnswerPlanRecord(intent="general"),
        evidence=[source],
        answer_material=AnswerMaterialRecord(evidenceHighlights=[source]),
    )

    assert report["grade"] == "pass"
    assert report["unsupportedSourceAssertions"] == []


def test_year_in_file_name_does_not_authorize_year_absent_from_source_text() -> None:
    source = _evidence(
        item_id="raw-1",
        title="weekly_review_2026.txt",
        excerpt="回顾 5 月初的补充协议，当时金额是 300 万。",
        score=0.9,
        document_id="doc-raw",
        family_id="family-weekly-review",
        canonical_kind="raw_file",
    )

    report = validate_answer_quality(
        prompt="请只根据已导入的 weekly_review_2026.txt 回答。",
        content="资料显示，2026 年 5 月初签过补充协议。",
        answer_plan=AnswerPlanRecord(intent="general"),
        evidence=[source],
        answer_material=AnswerMaterialRecord(evidenceHighlights=[source]),
    )

    assert report["grade"] == "fail"
    assert report["unsupportedSourceAssertions"] == ["2026年"]


def test_non_strict_prompt_keeps_one_slot_per_derived_document() -> None:
    family_id = "family-weekly-review"
    derived_first = _evidence(
        item_id="derived-1",
        title="client_overview_组织介绍",
        excerpt="派生判断片段一：客户正推进六个月试点。",
        score=0.99,
        document_id="doc-client-overview",
        family_id=family_id,
        canonical_kind="client_overview",
    )
    derived_second = _evidence(
        item_id="derived-2",
        title="client_overview_组织介绍",
        excerpt="派生判断片段二：预算口径尚未最终确定。",
        score=0.98,
        document_id="doc-client-overview",
        family_id=family_id,
        canonical_kind="client_overview",
    )
    raw = _evidence(
        item_id="raw-1",
        title="weekly_review.txt",
        excerpt="客户确认六个月试点，口头预算不超过三十万。",
        score=0.8,
        document_id="doc-raw",
        family_id=family_id,
        canonical_kind="raw_file",
    )

    result = select_answer_evidence_with_trace(
        prompt="请结合现有资料说明试点和预算。",
        intent="general",
        route_decision=RouteDecisionRecord(
            intent="general",
            retrievalMode="hybrid",
            dataSources=["raw_docs", "document_cards"],
        ),
        evidence=[derived_first, derived_second, raw],
        page_context=PageContextPackRecord(
            page="workspace_chat",
            scopeType="client",
            scopeId="client-test",
            clientId="client-test",
        ),
    )

    assert any(item.canonicalKind == "raw_file" for item in result.selected)
    assert sum(item.canonicalKind == "client_overview" for item in result.selected) == 1
    selected_derived_ids = {
        trace.title + ":" + str(trace.score)
        for trace in result.decision_trace
        if trace.sourceFinalDecision == "selected" and trace.title.startswith("client_overview")
    }
    assert len(selected_derived_ids) == 1


def test_strict_imported_file_prompt_excludes_derived_document_from_visible_evidence() -> None:
    raw = _evidence(
        item_id="raw-1",
        title="weekly_review.txt",
        excerpt="客户确认六个月试点，会议记录只写到 5 月初。",
        score=0.8,
        document_id="doc-raw",
        family_id="family-weekly-review",
        canonical_kind="raw_file",
    )
    derived = _evidence(
        item_id="derived-1",
        title="client_overview_组织介绍",
        excerpt="派生内容声称会议发生在某个具体年份。",
        score=0.99,
        document_id="doc-client-overview",
        family_id="family-weekly-review",
        canonical_kind="client_overview",
    )

    result = select_answer_evidence_with_trace(
        prompt="请只根据已导入的 weekly_review.txt 回答，资料没有写的请说没有写。",
        intent="general",
        route_decision=RouteDecisionRecord(
            intent="general",
            retrievalMode="hybrid",
            dataSources=["raw_docs", "document_cards"],
        ),
        evidence=[derived, raw],
        page_context=PageContextPackRecord(
            page="workspace_chat",
            scopeType="client",
            scopeId="client-test",
            clientId="client-test",
        ),
    )

    assert [item.id for item in result.selected] == ["raw-1"]
    assert all(item.canonicalKind == "raw_file" for item in result.selected)


def test_distinct_raw_chunks_from_same_original_file_remain_available() -> None:
    raw_first = _evidence(
        item_id="raw-1",
        title="weekly_review.txt",
        excerpt="客户确认六个月试点。",
        score=0.8,
        document_id="doc-raw",
        family_id="family-weekly-review",
        canonical_kind="raw_file",
    )
    raw_second = _evidence(
        item_id="raw-2",
        title="weekly_review.txt",
        excerpt="口头预算上限为三十万。",
        score=0.79,
        document_id="doc-raw",
        family_id="family-weekly-review",
        canonical_kind="raw_file",
    )

    result = select_answer_evidence_with_trace(
        prompt="请只根据 weekly_review.txt 说明试点和预算。",
        intent="general",
        route_decision=RouteDecisionRecord(
            intent="general",
            retrievalMode="hybrid",
            dataSources=["raw_docs"],
        ),
        evidence=[raw_first, raw_second],
        page_context=PageContextPackRecord(
            page="workspace_chat",
            scopeType="client",
            scopeId="client-test",
            clientId="client-test",
        ),
    )

    assert [item.id for item in result.selected] == ["raw-1", "raw-2"]


def test_exhaustive_prompt_survives_selector_and_answer_material_top_n_boundaries() -> None:
    prompt = "请对比全部版本并指出所有矛盾。"
    evidence = [
        _evidence(
            item_id=f"full-pool-{index}",
            title=f"版本 {index}",
            excerpt=f"版本 {index} 的独立事实。",
            score=float(100 - index),
            document_id=f"doc-full-pool-{index}",
            family_id="family-full-pool",
            canonical_kind="raw_file",
        )
        for index in range(1, 31)
    ]
    route = RouteDecisionRecord(intent="general", retrievalMode="hybrid", dataSources=["raw_docs"])
    page_context = PageContextPackRecord(
        page="workspace_chat",
        scopeType="client",
        scopeId="client-full-pool",
        clientId="client-full-pool",
    )

    selected = select_answer_evidence_with_trace(
        prompt=prompt,
        intent="general",
        route_decision=route,
        evidence=evidence,
        page_context=page_context,
    )
    material = build_answer_material(
        prompt=prompt,
        page_context=page_context,
        route_decision=route,
        retrieval_evidence=selected.selected,
        answer_plan=AnswerPlanRecord(intent="general", maxEvidenceItems=24),
    )

    assert len(selected.selected) == 30
    assert len(selected.decision_trace) == 30
    assert len(material.evidenceHighlights) == 30
    assert material.evidenceHighlights[-1].id == "full-pool-30"


def test_ordinary_version_compare_and_integrity_prompts_keep_normal_selection_budget() -> None:
    evidence = [
        _evidence(
            item_id=f"ordinary-{index}",
            title=f"资料 {index}",
            excerpt=f"资料 {index} 的内容。",
            score=float(1000 - index),
            document_id=f"doc-ordinary-{index}",
            family_id="family-ordinary",
            canonical_kind="raw_file",
        )
        for index in range(1000)
    ]
    route = RouteDecisionRecord(intent="general", retrievalMode="hybrid", dataSources=["raw_docs"])
    page_context = PageContextPackRecord(
        page="workspace_chat",
        scopeType="client",
        scopeId="client-ordinary",
        clientId="client-ordinary",
    )

    for prompt in ("当前软件版本号是什么？", "请对比A方案和B方案。", "完整性校验规则是什么？"):
        result = select_answer_evidence_with_trace(
            prompt=prompt,
            intent="general",
            route_decision=route,
            evidence=evidence,
            page_context=page_context,
        )
        assert len(result.selected) == 24
        assert len(result.decision_trace) == 24


def test_selector_quarantines_identity_conflict_before_top_n_can_hide_it() -> None:
    raw = _evidence(
        item_id="late-conflict-raw",
        title="高分原文",
        excerpt="原文预算30万。",
        score=100.0,
        document_id="doc-conflict-late",
        family_id="family-conflict-late",
        canonical_kind="raw_file",
    )
    fillers = [
        _evidence(
            item_id=f"late-filler-{index}",
            title=f"填充证据 {index}",
            excerpt=f"填充事实 {index}。",
            score=float(99 - index),
            document_id=f"doc-late-filler-{index}",
            family_id="family-fillers",
            canonical_kind="raw_file",
        )
        for index in range(23)
    ]
    derived = _evidence(
        item_id="late-conflict-derived",
        title="低分衍生判断",
        excerpt="AI预算50万。",
        score=-100.0,
        document_id="doc-conflict-late",
        family_id="family-conflict-late",
        canonical_kind="system_derived",
    )
    route = RouteDecisionRecord(intent="general", retrievalMode="hybrid", dataSources=["raw_docs"])
    page_context = PageContextPackRecord(
        page="workspace_chat",
        scopeType="client",
        scopeId="client-late-conflict",
        clientId="client-late-conflict",
    )

    result = select_answer_evidence_with_trace(
        prompt="请根据资料判断。",
        intent="general",
        route_decision=route,
        evidence=[raw, *fillers, derived],
        page_context=page_context,
    )

    assert "doc-conflict-late" in result.identity_conflict_document_ids
    assert all(item.documentId != "doc-conflict-late" for item in result.selected)


def test_selector_does_not_deduplicate_away_an_identity_conflict() -> None:
    raw = _evidence(
        item_id="dedup-conflict-raw",
        title="同一资料",
        excerpt="完全相同的文本。",
        score=10.0,
        document_id="doc-dedup-conflict",
        family_id="family-dedup-conflict",
        canonical_kind="raw_file",
    )
    derived = raw.model_copy(
        update={"id": "dedup-conflict-derived", "canonicalKind": "system_derived"}
    )
    route = RouteDecisionRecord(intent="general", retrievalMode="hybrid", dataSources=["raw_docs"])
    page_context = PageContextPackRecord(
        page="workspace_chat",
        scopeType="client",
        scopeId="client-dedup-conflict",
        clientId="client-dedup-conflict",
    )

    result = select_answer_evidence_with_trace(
        prompt="请比较全部版本。",
        intent="general",
        route_decision=route,
        evidence=[raw, derived],
        page_context=page_context,
    )

    assert result.selected == []
    assert result.identity_conflict_document_ids == ["doc-dedup-conflict"]


def test_neg_truth_001_exact_document_id_allowlist_does_not_widen_to_other_raw_or_derived() -> None:
    named = _evidence(
        item_id="named", title="weekly_review.txt", excerpt="目标事实", score=0.6,
        document_id="doc-named", family_id="family-1", canonical_kind="raw_file",
    )
    other_raw = _evidence(
        item_id="other", title="other.txt", excerpt="同样的目标事实", score=0.99,
        document_id="doc-other", family_id="family-2", canonical_kind="raw_file",
    )
    derived = _evidence(
        item_id="derived", title="weekly_review.txt", excerpt="同样的目标事实", score=1.0,
        document_id="doc-derived", family_id="family-1", canonical_kind="client_overview",
    )
    result = select_answer_evidence_with_trace(
        prompt="请只根据《weekly_review.txt》回答。",
        intent="general",
        route_decision=RouteDecisionRecord(intent="general", retrievalMode="hybrid", dataSources=["raw_docs"]),
        evidence=[derived, other_raw, named],
        page_context=PageContextPackRecord(page="workspace_chat", scopeType="client", scopeId="c", clientId="c"),
    )
    assert [item.documentId for item in result.selected] == ["doc-named"]


def test_neg_truth_002_ambiguous_exact_filename_fails_closed() -> None:
    first = _evidence(
        item_id="a", title="weekly_review.txt", excerpt="A", score=0.9,
        document_id="doc-a", family_id="family-a", canonical_kind="raw_file",
    )
    second = _evidence(
        item_id="b", title="weekly_review.txt", excerpt="B", score=0.8,
        document_id="doc-b", family_id="family-b", canonical_kind="raw_file",
    )
    result = select_answer_evidence_with_trace(
        prompt="请只根据《weekly_review.txt》回答。",
        intent="general",
        route_decision=RouteDecisionRecord(intent="general", retrievalMode="hybrid", dataSources=["raw_docs"]),
        evidence=[first, second],
        page_context=PageContextPackRecord(page="workspace_chat", scopeType="client", scopeId="c", clientId="c"),
    )
    assert result.selected == []


def test_neg_truth_006_missing_exact_filename_fails_closed() -> None:
    unrelated = _evidence(
        item_id="other", title="other.txt", excerpt="不相关资料", score=1.0,
        document_id="doc-other", family_id="family-other", canonical_kind="raw_file",
    )
    result = select_answer_evidence_with_trace(
        prompt="请只根据《weekly_review.txt》回答。",
        intent="general",
        route_decision=RouteDecisionRecord(intent="general", retrievalMode="hybrid", dataSources=["raw_docs"]),
        evidence=[unrelated],
        page_context=PageContextPackRecord(page="workspace_chat", scopeType="client", scopeId="c", clientId="c"),
    )
    assert result.selected == []


def test_neg_truth_003_009_010_public_projection_sanitizes_all_derivative_fields() -> None:
    projected = project_workspace_answer_public_payload(
        role="assistant",
        status="success",
        content="错误年份是 2026 年",
        structured_data={"content": "2026", "judgment": "2026", "analysis": "2026", "actions": "建任务", "timeline": "2026"},
        evidence=[{"id": "e", "title": "派生资料", "excerpt": "2026", "sourceType": "document"}],
        retrieval_summary={
            "answerQuality": {"grade": "fail", "reason": "unsupported_source_assertion", "unsupportedSourceAssertions": ["2026年"]},
            "answerMaterial": {"directAnswerSeed": "2026"},
            "answerPresentation": {"sections": [{"content": "2026"}]},
            "workspaceAnswerExperience": {"directAnswer": "2026", "actionCards": [{"actionType": "create_task"}]},
            "actionSuggestions": [{"title": "基于2026建任务"}],
            "proposalDrafts": [{"title": "2026提案"}],
        },
        answer_mode="grounded_fallback",
        failure_reason="unsupported_source_assertion",
        evidence_status="sufficient",
        llm_invoked=True,
    )
    serialized = json.dumps(projected, ensure_ascii=False, default=str)
    assert "2026" not in serialized
    assert projected["evidence"] == []
    assert projected["status"] == "failed"
    assert projected["evidenceStatus"] == "none"
    assert projected["llmInvoked"] is False
    assert projected["failureReason"] == "unsupported_source_assertion"
    usability = projected["answerUsability"]
    assert usability.delivery_completed is True
    assert usability.usable_for_derivative is False


def test_accepted_truth_contract_preserves_legacy_top_level_success_signals() -> None:
    projected = project_workspace_answer_public_payload(
        role="assistant",
        status="success",
        content="这是经过真值门接受的回答。",
        structured_data=None,
        evidence=[],
        retrieval_summary={
            "answerTruthContract": {
                "version": "v1",
                "verdict": "accepted",
                "failureReason": None,
            },
            "strictSourceScope": {"status": "not_applicable"},
        },
        answer_mode="grounded_answer",
        failure_reason=None,
        evidence_status="sufficient",
        llm_invoked=True,
    )

    assert projected["status"] == "success"
    assert projected["evidenceStatus"] == "sufficient"
    assert projected["llmInvoked"] is True
    usability = projected["answerUsability"]
    assert usability.usable_for_display is True
    assert usability.usable_for_derivative is True


def test_document_ai_action_cannot_restore_rejected_internal_official_text(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_runtime_client(tmp_path)
    try:
        client_id = _create_runtime_client_record(client)
        endpoint = next(
            route.endpoint
            for route in client.app.routes
            if getattr(route, "path", "") == "/api/v1/clients/{client_id}/documents/ai-action"
        )
        closure = dict(zip(endpoint.__code__.co_freevars, endpoint.__closure__ or ()))
        resolver_cell = closure["resolve_chat_answer_data_center_primary"]

        def rejected_inline_result(**kwargs):  # type: ignore[no-untyped-def]
            return GroundedAnswerResult(
                content="当前原始资料没有写年份，系统已撤回本轮正文。",
                structured=AiStructuredResponse(
                    content="当前原始资料没有写年份，系统已撤回本轮正文。",
                    judgment="本轮回答未通过真值检查。",
                    analysis="未采用。",
                    actions="请补充资料。",
                    timeline="补充后重试。",
                ),
                answer_mode="grounded_fallback",
                evidence_status="insufficient",
                failure_reason="unsupported_source_assertion",
                evidence=[{"title": "错误证据", "excerpt": "2026 年", "documentId": "doc-bad"}],
                retrieval_summary={
                    "answerQuality": {
                        "grade": "fail",
                        "reason": "unsupported_source_assertion",
                    },
                    "answerUsability": {
                        "qualityStatus": "rejected",
                        "failureReason": "unsupported_source_assertion",
                    },
                },
                # Simulate a malformed/legacy internal side channel.  The
                # public document editor must never prefer it after rejection.
                state_answer_sections={"official": "错误年份：2026 年确认试点。"},
            )

        monkeypatch.setattr(resolver_cell, "cell_contents", rejected_inline_result)
        response = client.post(
            f"/api/v1/clients/{client_id}/documents/ai-action",
            json={
                "action": "expand",
                "content": "已有文档",
                "selectionText": "已有文档",
                "userRequest": "扩写",
            },
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert "2026" not in payload["content"]
        assert "撤回" in payload["content"]
        assert payload["sources"] == []
    finally:
        client.__exit__(None, None, None)


def _make_runtime_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    return client


def _create_runtime_client_record(client: TestClient) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "回答真值门测试客户",
            "alias": "回答真值门测试客户",
            "domain": "公益",
            "type": "内部陪伴",
            "intro": "用于验证真实工作台回答路径",
            "stage": "推进中",
        },
    )
    assert response.status_code == 200
    return str(response.json()["id"])


def _insert_runtime_row_if_columns_exist(client: TestClient, table: str, values: dict[str, object]) -> None:
    db = client.app.state.app_state.db
    columns = [str(row["name"]) for row in db.fetchall(f"PRAGMA table_info({table})")]
    payload = {key: value for key, value in values.items() if key in columns}
    assert payload, table
    placeholders = ", ".join(["?"] * len(payload))
    db.execute(
        f"INSERT OR REPLACE INTO {table} ({', '.join(payload)}) VALUES ({placeholders})",
        tuple(payload.values()),
    )


def _seed_runtime_active_queryable_document(client: TestClient, client_id: str) -> None:
    """Create a physically queryable source chain for the strict runtime fixture."""
    db = client.app.state.app_state.db
    client_row = db.fetchone(
        """
        SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
        FROM clients c
        LEFT JOIN sandboxes s ON s.id = c.sandbox_id
        WHERE c.id = ?
        """,
        (client_id,),
    )
    assert client_row is not None
    now = "2026-07-22T00:00:00Z"
    organization_id = str(client_row["organization_id"] or "")
    sandbox_id = str(client_row["sandbox_id"] or "sbx_runtime_test")
    content_hash = "hash-runtime-weekly-review"

    _insert_runtime_row_if_columns_exist(
        client,
        "documents",
        {
            "id": "doc-runtime-raw",
            "client_id": client_id,
            "folder_id": None,
            "title": "weekly_review.txt",
            "path": "/test/weekly_review.txt",
            "original_source_path": "/test/weekly_review.txt",
            "kind": "txt",
            "source": "upload",
            "excerpt": "客户确认六个月试点。会议记录只写到 5 月初，没有写年份。",
            "tags_json": "[]",
            "created_at": now,
            "document_family_id": "family-runtime-weekly-review",
            "canonical_kind": "raw_file",
            "origin_type": "file_import",
            "origin_id": "src-runtime-weekly-review",
            "is_searchable": 1,
            "organization_id": organization_id,
            "department_ids_json": "[]",
            "owner_user_id": "user-runtime-test",
            "visibility_scope": "project_public",
            "content_domain": "work",
            "lifecycle_status": "active",
            "content_search_eligible": 1,
            "content_search_reason": "active_queryable_fixture",
            "document_role": "source_material",
        },
    )
    _insert_runtime_row_if_columns_exist(
        client,
        "v2_documents",
        {
            "id": "v2doc-runtime-raw",
            "client_id": client_id,
            "document_id": "doc-runtime-raw",
            "original_path": "/test/weekly_review.txt",
            "managed_path": "/test/weekly_review.txt",
            "file_name": "weekly_review.txt",
            "kind": "txt",
            "material_layer": "evidence",
            "visible_category": "会议纪要",
            "secondary_category": "周复盘",
            "parse_status": "ready",
            "preview_text": "客户确认六个月试点。会议记录只写到 5 月初，没有写年份。",
            "doc_index_text": "客户确认六个月试点。会议记录只写到 5 月初，没有写年份。",
            "content_hash": content_hash,
            "markdown_content": "客户确认六个月试点。会议记录只写到 5 月初，没有写年份。",
            "classification_confidence": 1.0,
            "section_count": 1,
            "chunk_count": 1,
            "imported_at": now,
            "updated_at": now,
            "document_family_id": "family-runtime-weekly-review",
            "canonical_kind": "raw_file",
            "origin_type": "file_import",
            "origin_id": "src-runtime-weekly-review",
            "is_searchable": 1,
            "organization_id": organization_id,
            "department_ids_json": "[]",
            "owner_user_id": "user-runtime-test",
            "visibility_scope": "project_public",
            "content_domain": "work",
            "lifecycle_status": "active",
            "content_search_eligible": 1,
            "content_search_reason": "active_queryable_fixture",
        },
    )
    _insert_runtime_row_if_columns_exist(
        client,
        "knowledge_documents",
        {
            "id": "kd-runtime-raw",
            "client_id": client_id,
            "document_id": "doc-runtime-raw",
            "doc_uid": "v2doc-runtime-raw",
            "original_path": "/test/weekly_review.txt",
            "kind": "txt",
            "primary_category": "会议纪要",
            "secondary_category": "周复盘",
            "classification_confidence": 1.0,
            "needs_review": 0,
            "dedup_status": "unique",
            "vector_status": "chunk_indexed",
            "version": 1,
            "binary_hash": content_hash,
            "normalized_hash": content_hash,
            "created_at": now,
            "updated_at": now,
            "lifecycle_status": "current",
            "version_chain_id": "chain-runtime-weekly-review",
            "version_number": 1,
        },
    )
    _insert_runtime_row_if_columns_exist(
        client,
        "v2_sections",
        {
            "id": "sec-runtime-raw-1",
            "v2_document_id": "v2doc-runtime-raw",
            "section_index": 0,
            "title": "正文",
            "content": "客户确认六个月试点。会议记录只写到 5 月初，没有写年份。",
            "searchable_text": "客户确认六个月试点。会议记录只写到 5 月初，没有写年份。",
            "char_count": 29,
            "created_at": now,
        },
    )
    _insert_runtime_row_if_columns_exist(
        client,
        "v2_chunks",
        {
            "id": "chk-runtime-raw-1",
            "v2_document_id": "v2doc-runtime-raw",
            "v2_section_id": "sec-runtime-raw-1",
            "chunk_index": 0,
            "section_label": "正文",
            "content": "客户确认六个月试点。会议记录只写到 5 月初，没有写年份。",
            "searchable_text": "客户确认六个月试点。会议记录只写到 5 月初，没有写年份。",
            "char_count": 29,
            "created_at": now,
            "entity_ids_json": "[]",
            "semantic_type": "meeting_note",
            "semantic_confidence": 1.0,
        },
    )
    _insert_runtime_row_if_columns_exist(
        client,
        "source_registry",
        {
            "source_id": "src-runtime-weekly-review",
            "source_type": "workbench_file",
            "source_channel": "workbench_upload",
            "source_owner": "user-runtime-test",
            "client_id": client_id,
            "org_id": organization_id,
            "sandbox_id": sandbox_id,
            "source_time": now,
            "capture_time": now,
            "visibility_scope": "org",
            "content_hash": content_hash,
            "version_id": "v1",
            "source_role": "source_material",
            "initial_confidence": 1.0,
            "raw_reference": "v2doc-runtime-raw",
            "status": "active",
            "created_at": now,
            "updated_at": now,
            "lifecycle_version": 1,
        },
    )
    _insert_runtime_row_if_columns_exist(
        client,
        "legacy_document_authority_allowlist",
        {
            "document_id": "doc-runtime-raw",
            "client_id": client_id,
            "contract_version": "legacy-active-queryable-v1",
            "reason": "strict runtime fixture with explicit active source chain",
            "approved_by": "test-fixture",
            "approved_at": now,
        },
    )


def _runtime_kernel_result(
    client_id: str,
    prompt: str,
    *,
    include_upstream_contamination: bool = True,
) -> DataCenterKernelResultRecord:
    route = RouteDecisionRecord(
        intent="general",
        routeMode="state_first",
        dataSources=["raw_docs"],
        retrievalMode="hybrid",
        shouldUseRawEvidence=True,
        confidence=0.9,
        routeReason="grounded_truth_runtime_test",
    )
    source = _evidence(
        item_id="raw-runtime-1",
        title="weekly_review.txt",
        excerpt="客户确认六个月试点。会议记录只写到 5 月初，没有写年份。",
        score=3.0,
        document_id="doc-runtime-raw",
        family_id="family-runtime-weekly-review",
        canonical_kind="raw_file",
    )
    if not include_upstream_contamination:
        source = source.model_copy(
            # The successful retry runs after the physical source chain is
            # seeded. Runtime publication now requires all four identities; a
            # lone display id is intentionally quarantined.
            update={
                "knowledgeDocumentId": "kd-runtime-raw",
                "v2DocumentId": "v2doc-runtime-raw",
                "chunkId": "chk-runtime-raw-1",
            }
        )
    evidence_highlights = [source]
    if include_upstream_contamination:
        unallowed_source = _evidence(
            item_id="raw-runtime-unallowed",
            title="other_notes.txt",
            excerpt="DO_NOT_LEAK_UNALLOWED_EVIDENCE_OMEGA",
            score=9.0,
            document_id="doc-runtime-unallowed",
            family_id="family-runtime-unallowed",
            canonical_kind="raw_file",
        )
        evidence_highlights.append(unallowed_source)
    quality = ContextQualityRecord(
        stateObjectCount=0,
        evidenceCardCount=1,
        rawEvidenceCount=1,
        contextQuality="usable",
        canUseAnalysisFirst=True,
    )
    scope = DataCenterScopeRecord(
        page="workspace_chat",
        scopeType="client",
        scopeId=client_id,
        clientId=client_id,
    )
    page_context = PageContextPackRecord(
        page="workspace_chat",
        scopeType="client",
        scopeId=client_id,
        clientId=client_id,
        intent="general",
        rawEvidence=[source.model_dump(mode="json")],
        sourceSummary={"rawEvidence": 1},
        quality=quality,
    )
    return DataCenterKernelResultRecord(
        scope=scope,
        pageContext=page_context,
        routeDecision=route,
        retrievalTrace=RetrievalTraceRecord(
            routeDecision=route,
            mergedHitCount=1,
            rawChunkHitCount=1,
            readingPassCount=1,
            selectedDocumentFamilyCount=1,
            selectedCanonicalKinds=["raw_file"],
            latencyMs={"totalMs": 1.0},
        ),
        answerPlan=AnswerPlanRecord(intent="general"),
        answerMaterial=AnswerMaterialRecord(
            directAnswerSeed="客户确认六个月试点；记录只写到 5 月初。",
            keyFacts=["客户确认六个月试点", "记录只写到 5 月初"],
            # Deliberately include an upstream-contaminated evidence item.  The
            # final strict model boundary must enforce strictSourceScope again.
            evidenceHighlights=evidence_highlights,
            sourceLabels=["weekly_review.txt"],
        ),
        quality=quality,
        # 上游种子阶段即使自评为 pass，最终生成正文仍必须重新过确定性真值门。
        debug={
            "answerQuality": {"grade": "pass", "reason": "model_self_grade"},
            "strictSourceScope": {
                "requestedFilenames": ["weekly_review.txt"],
                "workingDocumentIds": [],
                "documentIds": ["doc-runtime-raw"],
                "status": "resolved",
            },
        },
    )


def test_model_context_keeps_raw_and_ai_derived_objects_separate_even_in_one_family() -> None:
    prompt = "请分析预算于扩张建议。"
    raw = _evidence(
        item_id="raw-family-rci",
        title="示例仁慈原始会议纪要",
        excerpt="原始记录：预算30万。",
        score=3.0,
        document_id="doc-rci-raw",
        family_id="family-rci",
        canonical_kind="raw_file",
    )
    derived = _evidence(
        item_id="derived-family-rci",
        title="系统衍生战略概览",
        excerpt="AI推断：建议全国扩张。",
        score=2.0,
        document_id="doc-rci-derived",
        family_id="family-rci",
        canonical_kind="system_derived",
    )
    kernel = _runtime_kernel_result("client-rci", prompt).model_copy(
        update={
            "answerMaterial": AnswerMaterialRecord(
                evidenceHighlights=[raw, derived],
                sourceLabels=[raw.title, derived.title],
            )
        }
    )

    context = build_open_workspace_answer_context(
        prompt=prompt,
        kernel_result=kernel,
        workspace_snapshot=None,
    )

    assert context.count("[文档 ") == 2
    assert "标题：示例仁慈原始会议纪要\n文档类型：raw_file" in context
    assert "标题：系统衍生战略概览\n文档类型：system_derived" in context


def test_model_context_does_not_drop_the_fourth_contradictory_version_before_reasoning() -> None:
    prompt = "请对比全部预算版本并指出矛盾。"
    statements = [
        ("v1", "预算30万。"),
        ("v2", "预算50万。"),
        ("board", "董事会决定取消预算。"),
        ("finance", "财务复核结论：预算待定。"),
    ]
    evidence = [
        _evidence(
            item_id=f"budget-{suffix}",
            title=f"预算版本 {suffix}",
            excerpt=excerpt,
            score=4.0 - index,
            document_id=f"doc-budget-{suffix}",
            family_id="family-budget",
            canonical_kind="raw_file",
        )
        for index, (suffix, excerpt) in enumerate(statements)
    ]
    kernel = _runtime_kernel_result("client-budget", prompt).model_copy(
        update={
            "answerMaterial": AnswerMaterialRecord(
                evidenceHighlights=evidence,
                sourceLabels=[item.title for item in evidence],
            )
        }
    )

    context = build_open_workspace_answer_context(
        prompt=prompt,
        kernel_result=kernel,
        workspace_snapshot=None,
    )

    assert context.count("[文档 ") == 4
    assert "预算30万" in context
    assert "预算50万" in context
    assert "取消预算" in context
    assert "预算待定" in context


def test_model_context_keeps_four_contradictory_chunks_from_one_document() -> None:
    prompt = "请对比全部预算版本并指出矛盾。"
    statements = ["预算30万。", "预算50万。", "董事会决定取消预算。", "财务复核结论：预算待定。"]
    evidence = [
        _evidence(
            item_id=f"same-doc-{index}",
            title="预算变更记录",
            excerpt=excerpt,
            score=4.0 - index,
            document_id="doc-budget-history",
            family_id="family-budget",
            canonical_kind="raw_file",
        )
        for index, excerpt in enumerate(statements)
    ]
    kernel = _runtime_kernel_result("client-budget-chunks", prompt).model_copy(
        update={"answerMaterial": AnswerMaterialRecord(evidenceHighlights=evidence)}
    )

    context = build_open_workspace_answer_context(prompt=prompt, kernel_result=kernel, workspace_snapshot=None)

    assert context.count("[文档 ") == 1
    assert context.count("片段 ") == 4
    assert "预算待定" in context


def test_model_context_does_not_drop_thirteenth_document_counterevidence() -> None:
    prompt = "请对比全部资料并指出矛盾。"
    evidence = [
        _evidence(
            item_id=f"document-{index}",
            title=f"资料 {index}",
            excerpt="常规事实。" if index < 13 else "第十三份关键反证：项目已经终止。",
            score=float(20 - index),
            document_id=f"doc-{index}",
            family_id="family-all",
            canonical_kind="raw_file",
        )
        for index in range(1, 14)
    ]
    kernel = _runtime_kernel_result("client-thirteen", prompt).model_copy(
        update={"answerMaterial": AnswerMaterialRecord(evidenceHighlights=evidence)}
    )

    context = build_open_workspace_answer_context(prompt=prompt, kernel_result=kernel, workspace_snapshot=None)

    assert context.count("[文档 ") == 13
    assert "第十三份关键反证" in context


def test_model_context_does_not_drop_twenty_fifth_segment_counterevidence() -> None:
    prompt = "请比较全部版本和矛盾。"
    evidence: list[EvidenceItem] = []
    for document_index in range(1, 10):
        for chunk_index in range(1, 4):
            ordinal = (document_index - 1) * 3 + chunk_index
            excerpt = (
                f"常规记录第 {ordinal} 条。"
                if ordinal != 25
                else "第二十五个关键反证：负责人已撤回承诺。"
            )
            evidence.append(
                _evidence(
                    item_id=f"segment-{ordinal}",
                    title=f"版本资料 {document_index}",
                    excerpt=excerpt,
                    score=float(40 - ordinal),
                    document_id=f"doc-version-{document_index}",
                    family_id="family-versions",
                    canonical_kind="raw_file",
                )
            )
    kernel = _runtime_kernel_result("client-twenty-five", prompt).model_copy(
        update={"answerMaterial": AnswerMaterialRecord(evidenceHighlights=evidence)}
    )

    context = build_open_workspace_answer_context(prompt=prompt, kernel_result=kernel, workspace_snapshot=None)

    assert context.count("片段 ") == 27
    assert "第二十五个关键反证" in context


def test_consultant_synthesis_does_not_restore_a_hidden_top_twenty_four_limit() -> None:
    prompt = "请比较全部版本和所有矛盾。"
    evidence = [
        _evidence(
            item_id=f"consultant-{index}",
            title=f"顾问资料 {index}",
            excerpt=(
                f"常规顾问材料第 {index} 条。"
                if index != 25
                else "顾问链第二十五个关键反证：董事会已经撤回批准。"
            ),
            score=float(40 - index),
            document_id=f"doc-consultant-{index}",
            family_id="family-consultant",
            canonical_kind="raw_file",
        )
        for index in range(1, 28)
    ]
    kernel = _runtime_kernel_result("client-consultant", prompt).model_copy(
        update={"answerMaterial": AnswerMaterialRecord(evidenceHighlights=evidence)}
    )

    pack = build_consultant_synthesis_material_pack(
        prompt=prompt,
        kernel_result=kernel,
        workspace_snapshot=None,
        max_chars=100000,
    )

    assert "顾问链第二十五个关键反证" in pack.content
    assert pack.source_counts["evidenceHighlights"] == 27
    assert pack.incomplete_coverage is False


def test_consultant_synthesis_exhaustive_request_includes_all_workspace_conflicts() -> None:
    prompt = "请比较全部资料并指出所有矛盾。"
    conflicts = [
        {
            "id": f"conflict-{index}",
            "title": f"矛盾 {index}",
            "summary": (
                f"常规冲突第 {index} 条。"
                if index != 25
                else "第二十五条关键矛盾：董事会撤回了原批准。"
            ),
            "conflictType": "version",
            "resolutionStatus": "draft",
        }
        for index in range(1, 28)
    ]
    workspace = SimpleNamespace(
        client=SimpleNamespace(
            name="测试客户",
            alias="",
            type="",
            stage="",
            intro="",
            lastActivityAt=None,
        ),
        dnaModules=[],
        latestJudgments=[],
        meetings=[],
        relatedTasks=[],
        projectModules=[],
        projectFlows=[],
        goals=[],
        latestConflicts=conflicts,
        latestOpenQuestions=[],
        documents=[],
    )

    pack = build_consultant_synthesis_material_pack(
        prompt=prompt,
        kernel_result=_runtime_kernel_result("client-conflicts", prompt),
        workspace_snapshot=workspace,
        max_chars=100000,
    )

    assert pack.source_counts["workspaceConflicts"] == 27
    assert "第二十五条关键矛盾" in pack.content
    assert pack.incomplete_coverage is False


def test_consultant_synthesis_keeps_distinct_conflict_identity_and_evidence_lineage() -> None:
    conflicts = [
        {
            "id": f"conflict-same-{index}",
            "clientId": "client-conflict-lineage",
            "title": "同一摘要",
            "summary": "董事会批准状态存在冲突。",
            "conflictType": "version",
            "resolutionStatus": "draft",
            "severity": "high" if index == 25 else "medium",
            "evidenceIds": [f"evidence-same-{index}"],
            "updatedAt": f"2026-07-{index:02d}T00:00:00Z",
        }
        for index in range(1, 28)
    ]
    workspace = SimpleNamespace(
        client=SimpleNamespace(name="测试客户", alias="", type="", stage="", intro="", summary="", lastActivityAt=None),
        dnaModules=[],
        latestJudgments=[],
        meetings=[],
        relatedTasks=[],
        projectModules=[],
        projectFlows=[],
        goals=[],
        latestConflicts=conflicts,
        latestOpenQuestions=[],
        documents=[],
    )

    pack = build_consultant_synthesis_material_pack(
        prompt="请比较全部资料并指出所有矛盾。",
        kernel_result=_runtime_kernel_result("client-conflict-lineage", "请比较全部资料并指出所有矛盾。"),
        workspace_snapshot=workspace,
        max_chars=100000,
    )

    assert pack.source_counts["workspaceConflicts"] == 27
    assert "conflict-same-25" in pack.content
    assert "evidence-same-25" in pack.content
    assert pack.incomplete_coverage is False


def test_consultant_synthesis_dna_clipping_preserves_each_file_tail_and_reports_incomplete() -> None:
    dna_modules = [
        SimpleNamespace(
            hasDocument=True,
            title=f"DNA 模块 {index}",
            moduleKey=module_key,
            sourceKind="manual",
            updatedAt="2026-07-20T00:00:00Z",
            normalizedText=(f"模块{index}开头" + "甲" * 6000 + f"DNA_TAIL_MARKER_{index}"),
            markdownContent="",
            summary="",
        )
        for index, module_key in enumerate(
            ("organization_intro", "business_intro", "team_intro", "market_intro"),
            start=1,
        )
    ]
    workspace = SimpleNamespace(
        client=SimpleNamespace(name="测试客户", alias="", type="", stage="", intro="", summary="", lastActivityAt=None),
        dnaModules=dna_modules,
        latestJudgments=[],
        meetings=[],
        relatedTasks=[],
        projectModules=[],
        projectFlows=[],
        goals=[],
        latestConflicts=[],
        latestOpenQuestions=[],
        documents=[],
    )

    pack = build_consultant_synthesis_material_pack(
        prompt="请全面分析客户战略。",
        kernel_result=_runtime_kernel_result("client-dna-tail", "请全面分析客户战略。"),
        workspace_snapshot=workspace,
        max_chars=100000,
    )

    assert all(f"DNA_TAIL_MARKER_{index}" in pack.content for index in range(1, 5))
    assert "incompleteCoverage=true" in pack.content
    assert pack.incomplete_coverage is True
    assert pack.coverage_omissions["clientDnaTool"] >= 1


def test_exhaustive_classifier_does_not_confuse_ownership_with_all_evidence() -> None:
    assert requires_exhaustive_evidence_coverage("这个任务的所有者是谁？") is False
    assert requires_exhaustive_evidence_coverage("请解释所有权规则。") is False
    assert requires_exhaustive_evidence_coverage("请核对所有资料。") is True


def test_quality_gate_rejects_complete_claim_against_incomplete_receipt() -> None:
    report = validate_answer_quality(
        prompt="请比较全部资料。",
        content="我已经完整比较全部资料，确认没有任何遗漏。",
        answer_plan=AnswerPlanRecord(intent="general"),
        evidence=[],
        answer_material=AnswerMaterialRecord(),
        incomplete_coverage=True,
    )

    assert report["grade"] == "fail"
    assert report["reason"] == "false_complete_coverage_claim"
    assert report["falseCompleteCoverageClaim"] is True


def test_model_context_quarantines_same_document_identity_kind_conflict() -> None:
    prompt = "请根据资料判断。"
    raw = _evidence(
        item_id="identity-raw",
        title="同编号原文",
        excerpt="原文声称预算30万。",
        score=3.0,
        document_id="doc-contaminated",
        family_id="family-contaminated",
        canonical_kind="raw_file",
    )
    derived = _evidence(
        item_id="identity-derived",
        title="同编号衍生判断",
        excerpt="AI声称预算50万。",
        score=2.0,
        document_id="doc-contaminated",
        family_id="family-contaminated",
        canonical_kind="system_derived",
    )
    kernel = _runtime_kernel_result("client-identity", prompt).model_copy(
        update={"answerMaterial": AnswerMaterialRecord(evidenceHighlights=[raw, derived])}
    )

    context = build_open_workspace_answer_context(prompt=prompt, kernel_result=kernel, workspace_snapshot=None)

    assert "证据身份冲突" in context
    assert "doc-contaminated" in context
    assert "原文声称预算30万" not in context
    assert "AI声称预算50万" not in context


def test_model_context_reports_incomplete_coverage_before_character_truncation() -> None:
    prompt = "请对比全部版本和矛盾。"
    evidence = [
        _evidence(
            item_id=f"long-{index}",
            title=f"长资料 {index}",
            excerpt=(f"版本 {index}：" + "内容" * 120),
            score=3.0,
            document_id=f"doc-long-{index}",
            family_id="family-long",
            canonical_kind="raw_file",
        )
        for index in range(1, 5)
    ]
    kernel = _runtime_kernel_result("client-long", prompt).model_copy(
        update={"answerMaterial": AnswerMaterialRecord(evidenceHighlights=evidence)}
    )

    context = build_open_workspace_answer_context(
        prompt=prompt,
        kernel_result=kernel,
        workspace_snapshot=None,
        max_chars=700,
    )

    assert len(context) <= 700
    assert "证据覆盖不完整" in context
    assert "不得声称已比较全部" in context


def test_strict_model_context_fails_closed_when_authoritative_scope_is_missing() -> None:
    prompt = "请只根据已导入的 weekly_review.txt 回答。"
    contaminated = _runtime_kernel_result("client-strict", prompt).model_copy(
        update={"debug": {"answerQuality": {"grade": "pass"}}}
    )

    context = build_open_workspace_answer_context(
        prompt=prompt,
        kernel_result=contaminated,
        workspace_snapshot=None,
    )

    assert "DO_NOT_LEAK_UNALLOWED_EVIDENCE_OMEGA" not in context
    assert "客户确认六个月试点" not in context
    assert "当前没有可用的已允许原文片段" in context


def test_workspace_runtime_path_does_not_let_prior_pass_mask_unsupported_year(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_runtime_client(tmp_path)
    try:
        client_id = _create_runtime_client_record(client)
        # The strict full-text model boundary now requires the same physical
        # active/queryable source chain as production.  Seed that authority
        # here so this test reaches the truth gate it is intended to exercise;
        # tests for missing authority cover the fail-closed branch separately.
        _seed_runtime_active_queryable_document(client, client_id)
        workspace_sentinel = "DO_NOT_LEAK_WORKSPACE_OMEGA"
        client.app.state.app_state.db.execute(
            "UPDATE clients SET name = ?, intro = ? WHERE id = ?",
            (workspace_sentinel, workspace_sentinel, client_id),
        )
        # 先建立标准目录，再放入不可被读取链改写的哨兵值。严格资料成功路径
        # 也不能为了构造工作台背景而扫描、补建或修复这些无关目录。
        assert client.get(f"/api/v1/clients/{client_id}/workspace").status_code == 200
        client.app.state.app_state.db.execute(
            "UPDATE client_folders SET file_count = 999, last_scanned_at = 'STRICT_SUCCESS_SENTINEL' "
            "WHERE client_id = ?",
            (client_id,),
        )
        folders_before = [
            tuple(row)
            for row in client.app.state.app_state.db.fetchall(
                "SELECT id, file_count, last_scanned_at FROM client_folders WHERE client_id = ? ORDER BY id",
                (client_id,),
            )
        ]
        submissions: list[tuple[object, tuple[object, ...]]] = []

        class RecordingExecutor:
            def submit(self, fn, *args):  # type: ignore[no-untyped-def]
                submissions.append((fn, args))
                return object()

            def shutdown(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
                return None

        client.app.state.app_state.chat_answer_executor = RecordingExecutor()

        def fake_kernel(db, *, data_dir, request, trusted_access_context, ai_service):  # type: ignore[no-untyped-def]
            return _runtime_kernel_result(client_id, request.prompt)

        def fake_route(*args, **kwargs):  # type: ignore[no-untyped-def]
            return _runtime_kernel_result(client_id, "").routeDecision

        generation_inputs: list[dict[str, str]] = []

        def fake_generation(*args, **kwargs):  # type: ignore[no-untyped-def]
            generation_inputs.append(
                {
                    "prompt": str(args[0]),
                    "system": str(args[1]),
                    "openContext": str(args[2]),
                    "strategicPack": str(kwargs.get("strategic_pack") or ""),
                    "writingSkill": str(kwargs.get("writing_skill_md") or ""),
                }
            )
            return AiStructuredResponse(
                content="资料显示，客户在 2026 年 5 月初确认六个月试点。",
                judgment="已回答",
                analysis="基于 weekly_review.txt",
                actions="",
                timeline="",
            )

        monkeypatch.setattr(app_main, "resolve_data_center_kernel", fake_kernel)
        monkeypatch.setattr(app_main, "route_page_query", fake_route)
        monkeypatch.setattr(client.app.state.app_state.ai, "generate_raw_evidence_response", fake_generation)
        # Every normal workspace enrichment lane gets a distinct sentinel.  A
        # strict file request must reach the model without any of them.
        monkeypatch.setattr(
            app_main,
            "build_dna_tool_context_from_workspace",
            lambda *args, **kwargs: "DO_NOT_LEAK_DNA_OMEGA",
        )
        monkeypatch.setattr(
            app_main,
            "build_strategic_pack",
            lambda *args, **kwargs: "DO_NOT_LEAK_STRATEGIC_OMEGA",
        )
        monkeypatch.setattr(
            app_main,
            "build_client_resource_index",
            lambda *args, **kwargs: "DO_NOT_LEAK_RESOURCE_INDEX_OMEGA",
        )
        monkeypatch.setattr(
            app_main,
            "_build_structured_fields_pack",
            lambda *args, **kwargs: "DO_NOT_LEAK_STRUCTURED_FIELDS_OMEGA",
        )
        monkeypatch.setattr(
            app_main,
            "load_thread_context_pack",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("strict source request must not load thread memory")
            ),
        )
        from app.services import glossary_attributes_pack, workspace_data_center_adapter

        monkeypatch.setattr(
            glossary_attributes_pack,
            "build_verified_attributes_pack",
            lambda *args, **kwargs: "DO_NOT_LEAK_VERIFIED_ATTRIBUTES_OMEGA",
        )
        monkeypatch.setattr(
            workspace_data_center_adapter,
            "build_workspace_background_pack",
            lambda *args, **kwargs: "DO_NOT_LEAK_BACKGROUND_PACK_OMEGA",
        )
        monkeypatch.setattr(
            workspace_data_center_adapter,
            "build_dna_tool_context_from_workspace",
            lambda *args, **kwargs: "DO_NOT_LEAK_ADAPTER_DNA_OMEGA",
        )

        start_response = client.post(
            f"/api/v1/clients/{client_id}/workspace/chat/start",
            json={"prompt": "请只根据已导入的 weekly_review.txt 回答；资料没有写的请明确说没有写。"},
        )
        assert start_response.status_code == 200
        start_payload = start_response.json()
        assert len(submissions) == 1
        background_fn, background_args = submissions[0]
        background_fn(*background_args)
        assert len(generation_inputs) == 1
        serialized_generation_input = json.dumps(generation_inputs[0], ensure_ascii=False)
        assert "weekly_review.txt" in serialized_generation_input
        assert "客户确认六个月试点" in generation_inputs[0]["openContext"]
        assert "【已允许原始文件全文阅读包】" in generation_inputs[0]["openContext"]
        assert generation_inputs[0]["strategicPack"] == ""
        assert generation_inputs[0]["writingSkill"] == ""
        assert "DO_NOT_LEAK_" not in serialized_generation_input
        assert "背景包" not in generation_inputs[0]["system"]
        assert "【客户】" not in generation_inputs[0]["openContext"]
        assert "【客户背景包】" not in generation_inputs[0]["openContext"]
        folders_after = [
            tuple(row)
            for row in client.app.state.app_state.db.fetchall(
                "SELECT id, file_count, last_scanned_at FROM client_folders WHERE client_id = ? ORDER BY id",
                (client_id,),
            )
        ]
        assert folders_after == folders_before

        assistant_id = str(start_payload["assistantMessage"]["id"])
        stored_audit = client.app.state.app_state.db.fetchone(
            "SELECT retrieval_summary_json FROM chat_messages WHERE id = ?",
            (assistant_id,),
        )
        assert stored_audit is not None
        stored_audit_summary = json.loads(str(stored_audit["retrieval_summary_json"]))
        assert stored_audit_summary["answerTruthContract"] == {
            "version": "v1",
            "verdict": "rejected",
            "failureReason": "unsupported_source_assertion",
        }
        assert stored_audit_summary["strictSourceScope"]["status"] == "resolved"
        stored_audit_summary["diagnosticPayload"] = {"raw": "2026"}
        stored_audit_summary["futureUnknownField"] = "未来字段也不能带出 2026"
        client.app.state.app_state.db.execute(
            "UPDATE chat_messages SET retrieval_summary_json = ? WHERE id = ?",
            (json.dumps(stored_audit_summary, ensure_ascii=False), assistant_id),
        )
        response = client.get(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{assistant_id}",
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["answerMode"] == "grounded_fallback"
        assert payload["failureReason"] == "unsupported_source_assertion"
        assert payload["retrievalSummary"]["answerQuality"]["grade"] == "fail"
        assert payload["retrievalSummary"]["answerQuality"]["reason"] == "unsupported_source_assertion"
        assert payload["retrievalSummary"]["answerQuality"]["unsupportedSourceAssertionCount"] == 1
        assert "unsupportedSourceAssertions" not in payload["retrievalSummary"]["answerQuality"]
        assert payload["retrievalSummary"]["workspaceAnswerFinalization"]["shouldShowRetryBanner"] is True
        # 真值门不能只挂一个警告条：被拒绝的模型正文必须从普通用户可见的
        # HTTP/持久化投影中撤回，机器审计原因则继续保留在 retrievalSummary。
        assert "2026" not in payload["content"]
        assert "2026" not in json.dumps(payload["structuredData"], ensure_ascii=False)
        assert "没有写年份" in payload["content"]
        for projection_key in ("workspaceAnswerFinalization", "answerPresentation", "workspaceAnswerExperience"):
            assert "2026" not in json.dumps(
                payload["retrievalSummary"][projection_key],
                ensure_ascii=False,
            )
        assert payload["fallbackPresentationMode"] == "compact_user_answer"
        assert payload["evidence"] == []
        assert payload["retrievalSummary"]["answerUsability"] == {
            "deliveryCompleted": True,
            "qualityStatus": "rejected",
            "failureReason": "unsupported_source_assertion",
            "usableForDisplay": False,
            "usableForDerivative": False,
            "publicProjectionMode": "safe_failure",
        }
        assert payload["retrievalSummary"]["suggestedFollowups"] == []
        assert payload["retrievalSummary"]["threadMemoryUpdateMode"] == "skipped_truth_rejected"
        assert "diagnosticPayload" not in payload["retrievalSummary"]
        assert "futureUnknownField" not in payload["retrievalSummary"]

        persisted = client.app.state.app_state.db.fetchone(
            "SELECT content, structured_data_json, retrieval_summary_json FROM chat_messages WHERE id = ?",
            (assistant_id,),
        )
        assert persisted is not None
        assert "2026" not in str(persisted["content"])
        assert "2026" not in str(persisted["structured_data_json"])
        # 审计层仍准确记录被拒绝的硬事实，便于定位模型越界原因。
        assert "unsupported_source_assertion" in str(persisted["retrieval_summary_json"])
        assert "2026" in str(persisted["retrieval_summary_json"])

        # NEG-TRUTH-009/010: simulate an old unsafe row. Full and compact APIs
        # must project it safely without rewriting the historical audit row.
        client.app.state.app_state.db.execute(
            "UPDATE chat_messages SET content = ?, structured_data_json = ? WHERE id = ?",
            (
                "历史错误正文：2026 年确认试点。",
                json.dumps({"content": "2026", "judgment": "2026", "analysis": "2026", "actions": "建任务", "timeline": "2026"}),
                assistant_id,
            ),
        )
        full_projection = client.get(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{assistant_id}",
        )
        assert full_projection.status_code == 200
        full_payload = full_projection.json()
        assert "2026" not in full_payload["content"]
        assert "2026" not in json.dumps(full_payload["structuredData"], ensure_ascii=False)
        assert "2026" not in json.dumps(full_payload["retrievalSummary"]["workspaceAnswerExperience"], ensure_ascii=False)
        compact_projection = client.get(
            f"/api/v1/clients/{client_id}/workspace?compactPayload=true",
        )
        assert compact_projection.status_code == 200
        compact_message = next(
            item for item in compact_projection.json()["recentMessages"] if item["id"] == assistant_id
        )
        assert "2026" not in compact_message["content"]
        assert compact_message["retrievalSummary"] == {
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
        historical_row = client.app.state.app_state.db.fetchone(
            "SELECT content FROM chat_messages WHERE id = ?",
            (assistant_id,),
        )
        assert historical_row is not None
        assert "2026" in str(historical_row["content"])

        # NEG-TRUTH-012/013/014: delivery finished, quality rejected, and no
        # derivative endpoint may write a memory/export/action/judgment object.
        answer_run = client.app.state.app_state.db.fetchone(
            "SELECT status, failure_reason FROM answer_runs WHERE thread_id = ? ORDER BY created_at DESC LIMIT 1",
            (payload["threadId"],),
        )
        assert answer_run is not None
        assert str(answer_run["status"]) == "failed"
        assert str(answer_run["failure_reason"]) == "unsupported_source_assertion"
        analysis_run = client.app.state.app_state.db.fetchone(
            """
            SELECT status, phase, stage_label, long_answer, structured_summary_json,
                   long_answer_status, summary_status, failure_reason
            FROM client_analysis_runs
            WHERE assistant_message_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (assistant_id,),
        )
        assert analysis_run is not None
        assert str(analysis_run["status"]) == "completed"
        assert str(analysis_run["phase"]) == "completed"
        assert str(analysis_run["stage_label"]) == "回答已拒绝（请求已结束）"
        assert analysis_run["long_answer"] is None
        assert json.loads(str(analysis_run["structured_summary_json"])) == {}
        assert str(analysis_run["long_answer_status"]) == "failed"
        assert str(analysis_run["summary_status"]) == "failed"
        assert str(analysis_run["failure_reason"]) == "unsupported_source_assertion"

        guarded_tables = (
            "knowledge_surrogates",
            "documents",
            "tasks",
            "judgment_versions",
            "data_center_proposal_drafts",
        )
        before_counts = {
            table: int(client.app.state.app_state.db.fetchone(f"SELECT COUNT(*) AS count FROM {table}")["count"])
            for table in guarded_tables
        }
        feishu_sync_calls: list[str] = []
        export_endpoint = next(
            route.endpoint
            for route in client.app.routes
            if getattr(route, "path", "") == "/api/v1/clients/{client_id}/knowledge/export-answer"
        )
        export_closure = dict(zip(export_endpoint.__code__.co_freevars, export_endpoint.__closure__ or ()))
        feishu_sync_cell = export_closure["_auto_sync_document_to_feishu_docx"]
        monkeypatch.setattr(
            feishu_sync_cell,
            "cell_contents",
            lambda **kwargs: feishu_sync_calls.append(str(kwargs.get("document_id") or "called")),
        )

        guarded_requests = [
            ("post", f"/api/v1/clients/{client_id}/knowledge/vectorize-answer", {"messageId": assistant_id}),
            ("post", f"/api/v1/clients/{client_id}/knowledge/export-answer", {"messageId": assistant_id}),
            ("post", f"/api/v1/workspace-answer-action-cards/{assistant_id}/create-proposal", None),
            ("post", f"/api/v1/workspace-answer-action-cards/{assistant_id}/request-evidence", None),
            ("post", f"/api/v1/workspace-answer-action-cards/{assistant_id}/create-task", None),
            ("post", f"/api/v1/workspace-answer/{assistant_id}/promote-to-judgment", {}),
        ]
        for method, url, body in guarded_requests:
            blocked = client.request(method, url, json=body)
            assert blocked.status_code == 409, (url, blocked.text)
            assert blocked.json()["detail"]["code"] == "unsupported_source_assertion"
        after_counts = {
            table: int(client.app.state.app_state.db.fetchone(f"SELECT COUNT(*) AS count FROM {table}")["count"])
            for table in guarded_tables
        }
        assert after_counts == before_counts
        assert feishu_sync_calls == []

        # NEG-TRUTH-015: a later correct retry becomes usable on its own, but
        # must never revive or wash the prior rejected answer.
        _seed_runtime_active_queryable_document(client, client_id)
        monkeypatch.setattr(
            app_main,
            "resolve_data_center_kernel",
            lambda db, *, data_dir, request, trusted_access_context, ai_service: _runtime_kernel_result(
                client_id,
                request.prompt,
                include_upstream_contamination=False,
            ),
        )
        monkeypatch.setattr(
            app_main,
            "route_page_query",
            lambda *args, **kwargs: _runtime_kernel_result(
                client_id,
                "",
                include_upstream_contamination=False,
            ).routeDecision,
        )
        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_raw_evidence_response",
            lambda *args, **kwargs: AiStructuredResponse(
                content="资料显示，客户确认六个月试点；会议记录只写到 5 月初，没有写具体年份。",
                judgment="原始资料只支持试点方向与月份范围。",
                analysis="未补写资料中没有的具体年份。",
                actions="按原始资料准备后续材料。",
                timeline="5 月初。",
            ),
        )
        retry_start = client.post(
            f"/api/v1/clients/{client_id}/workspace/chat/start",
            json={"prompt": "请只根据已导入的 weekly_review.txt 回答；资料没有写的请明确说没有写。"},
        )
        assert retry_start.status_code == 200
        assert len(submissions) == 2
        retry_background_fn, retry_background_args = submissions[1]
        retry_background_fn(*retry_background_args)
        retry_assistant_id = str(retry_start.json()["assistantMessage"]["id"])
        retry_response = client.get(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{retry_assistant_id}",
        )
        assert retry_response.status_code == 200
        retry_payload = retry_response.json()
        assert retry_payload["answerMode"] == "grounded_answer"
        assert retry_payload["retrievalSummary"]["answerUsability"]["usableForDerivative"] is True
        retry_stored = client.app.state.app_state.db.fetchone(
            "SELECT retrieval_summary_json FROM chat_messages WHERE id = ?",
            (retry_assistant_id,),
        )
        assert retry_stored is not None
        retry_summary = json.loads(str(retry_stored["retrieval_summary_json"]))
        assert retry_summary["answerTruthContract"] == {
            "version": "v1",
            "verdict": "accepted",
            "failureReason": None,
        }
        assert retry_summary["strictSourceScope"]["status"] == "resolved"

        prior_after_retry = client.get(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{assistant_id}",
        )
        assert prior_after_retry.status_code == 200
        prior_payload = prior_after_retry.json()
        assert prior_payload["failureReason"] == "unsupported_source_assertion"
        assert prior_payload["retrievalSummary"]["answerUsability"]["usableForDerivative"] is False
        assert "2026" not in prior_payload["content"]
    finally:
        client.__exit__(None, None, None)


def test_neg_truth_008_strict_question_without_review_inputs_fails_closed(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_runtime_client(tmp_path)
    try:
        client_id = _create_runtime_client_record(client)
        _seed_runtime_active_queryable_document(client, client_id)
        submissions: list[tuple[object, tuple[object, ...]]] = []

        class RecordingExecutor:
            def submit(self, fn, *args):  # type: ignore[no-untyped-def]
                submissions.append((fn, args))
                return object()

            def shutdown(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
                return None

        client.app.state.app_state.chat_answer_executor = RecordingExecutor()

        def missing_review_kernel(db, *, data_dir, request, trusted_access_context, ai_service):  # type: ignore[no-untyped-def]
            return _runtime_kernel_result(client_id, request.prompt).model_copy(
                update={"answerPlan": None, "answerMaterial": None},
            )

        monkeypatch.setattr(app_main, "resolve_data_center_kernel", missing_review_kernel)
        monkeypatch.setattr(
            app_main,
            "route_page_query",
            lambda *args, **kwargs: _runtime_kernel_result(client_id, "").routeDecision,
        )
        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_raw_evidence_response",
            lambda *args, **kwargs: AiStructuredResponse(
                content="这是一段没有经过回答计划和回答材料审查的正文。",
                judgment="不应采用",
                analysis="缺少审查输入",
                actions="",
                timeline="",
            ),
        )

        start_response = client.post(
            f"/api/v1/clients/{client_id}/workspace/chat/start",
            json={"prompt": "请只根据已导入的 weekly_review.txt 回答。"},
        )
        assert start_response.status_code == 200
        assert len(submissions) == 1
        background_fn, background_args = submissions[0]
        background_fn(*background_args)
        assistant_id = str(start_response.json()["assistantMessage"]["id"])

        response = client.get(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{assistant_id}",
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["failureReason"] == "strict_source_review_unavailable"
        assert payload["retrievalSummary"]["answerUsability"]["qualityStatus"] == "rejected"
        assert payload["retrievalSummary"]["answerUsability"]["usableForDerivative"] is False
        assert "没有经过回答计划" not in payload["content"]
    finally:
        client.__exit__(None, None, None)


def test_workspace_strict_preflight_failure_stops_before_context_route_and_model(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_runtime_client(tmp_path)
    try:
        client_id = _create_runtime_client_record(client)
        client.app.state.app_state.db.execute(
            "UPDATE clients SET name = ?, intro = ? WHERE id = ?",
            ("DO_NOT_LEAK_CLIENT_NAME_OMEGA", "DO_NOT_LEAK_CLIENT_INTRO_OMEGA", client_id),
        )
        workspace_response = client.get(f"/api/v1/clients/{client_id}/workspace")
        assert workspace_response.status_code == 200
        client.app.state.app_state.db.execute(
            "UPDATE client_folders SET file_count = 999, last_scanned_at = 'STRICT_GATE_SENTINEL' WHERE client_id = ?",
            (client_id,),
        )
        folders_before = [
            dict(row)
            for row in client.app.state.app_state.db.fetchall(
                "SELECT id, file_count, last_scanned_at FROM client_folders WHERE client_id = ? ORDER BY id",
                (client_id,),
            )
        ]
        assert folders_before
        submissions: list[tuple[object, tuple[object, ...]]] = []

        class RecordingExecutor:
            def submit(self, fn, *args):  # type: ignore[no-untyped-def]
                submissions.append((fn, args))
                return object()

            def shutdown(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
                return None

        client.app.state.app_state.chat_answer_executor = RecordingExecutor()

        def safe_failure_kernel(  # type: ignore[no-untyped-def]
            db,
            *,
            data_dir,
            request,
            trusted_access_context,
            ai_service,
        ):
            assert trusted_access_context.sandbox_id
            assert trusted_access_context.viewer_user_id
            assert trusted_access_context.role == "admin"
            return DataCenterKernelResultRecord(
                scope=request.scope,
                pageContext=PageContextPackRecord(
                    page=request.scope.page,
                    scopeType=request.scope.scopeType,
                    scopeId=request.scope.scopeId,
                    clientId=request.scope.clientId,
                    missingContext=["strict_source_not_found"],
                ),
                debug={
                    "safeFailure": True,
                    "failureReason": "strict_source_not_found",
                    "strictSourceScope": {
                        "requestedFilenames": ["not_exists_omega.txt"],
                        "workingDocumentIds": [],
                        "documentIds": [],
                        "status": "not_found",
                    },
                },
            )

        monkeypatch.setattr(app_main, "resolve_data_center_kernel", safe_failure_kernel)
        monkeypatch.setattr(
            app_main,
            "build_client_page_context_pack",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("strict preflight failure must not rebuild client context")
            ),
        )
        monkeypatch.setattr(
            app_main,
            "route_page_query",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("strict preflight failure must not route after rejection")
            ),
        )
        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_raw_evidence_response",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("strict preflight failure must not invoke the model")
            ),
        )

        start_response = client.post(
            f"/api/v1/clients/{client_id}/workspace/chat/start",
            json={"prompt": "请只根据 not_exists_omega.txt 回答：预算是多少？"},
        )
        assert start_response.status_code == 200
        assert len(submissions) == 1
        background_fn, background_args = submissions[0]
        background_fn(*background_args)
        assistant_id = str(start_response.json()["assistantMessage"]["id"])

        response = client.get(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{assistant_id}",
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "failed"
        assert payload["failureReason"] == "strict_source_not_found"
        assert payload["llmInvoked"] is False
        assert payload["evidenceStatus"] == "none"
        assert payload["evidence"] == []
        assert payload["retrievalSummary"]["answerTruthContract"] == {
            "version": "v1",
            "verdict": "rejected",
            "failureReason": "strict_source_not_found",
        }
        assert payload["retrievalSummary"]["answerUsability"]["usableForDerivative"] is False
        assert payload["retrievalSummary"]["strictSourceScope"]["status"] == "not_found"
        assert "未读取其他客户背景" in payload["content"]
        assert "DO_NOT_LEAK_CLIENT" not in json.dumps(payload, ensure_ascii=False)

        run_row = client.app.state.app_state.db.fetchone(
            "SELECT status, phase, llm_invoked, failure_reason, long_answer FROM client_analysis_runs WHERE assistant_message_id = ?",
            (assistant_id,),
        )
        assert run_row is not None
        assert str(run_row["status"]) == "completed"
        assert str(run_row["phase"]) == "completed"
        assert int(run_row["llm_invoked"]) == 0
        assert str(run_row["failure_reason"]) == "strict_source_not_found"
        assert run_row["long_answer"] is None
        folders_after = [
            dict(row)
            for row in client.app.state.app_state.db.fetchall(
                "SELECT id, file_count, last_scanned_at FROM client_folders WHERE client_id = ? ORDER BY id",
                (client_id,),
            )
        ]
        assert folders_after == folders_before
    finally:
        client.__exit__(None, None, None)
