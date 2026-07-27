"""RED gates for wiring ResolvedRetrievalScope into the production read path.

These tests deliberately exercise the existing kernel/search entry points.  They
do not accept the pure DTO/contract as proof that the production chain is
scoped.  The tests stay read-only and replace every downstream side effect with
spies so a failure identifies ordering or fail-closed behavior, not fixture I/O.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db import Database
from app.models import (
    DataCenterCandidateChainRecord,
    DataCenterRequestRecord,
    DataCenterScopeRecord,
    PageContextPackRecord,
    RetrievalModelSettingsRecord,
    RouteDecisionRecord,
)
from app.services import data_center_kernel as kernel_module
from app.services import data_center_search as search_module
from app.services.data_center_access import DataCenterAccessContext
from app.services.grounded_answer_truth import StrictSourceScope
from app.services.resolved_retrieval_scope import (
    CONTRACT_VERSION,
    RESOLVER_VERSION,
    ResolvedRetrievalScope,
    TypedScopeRef,
)


pytestmark = pytest.mark.integration


def _access_context() -> DataCenterAccessContext:
    return DataCenterAccessContext(
        sandbox_id="sandbox-red",
        organization_id="organization-red",
        viewer_user_id="viewer-red",
        role="admin",
    )


def _request(*, shadow: bool = False, persist_quality: bool = False) -> DataCenterRequestRecord:
    return DataCenterRequestRecord(
        scope=DataCenterScopeRecord(
            page="workspace_chat",
            scopeType="client",
            scopeId="client-red",
            clientId="client-red",
        ),
        prompt="请根据当前允许的资料回答",
        mode="answer",
        includeRawEvidence=True,
        shadow=shadow,
        persistQuality=persist_quality,
    )


def _receipt(decision: str) -> ResolvedRetrievalScope:
    passed = decision == "PASS"
    return ResolvedRetrievalScope(
        contract_version=CONTRACT_VERSION,
        resolver_version=RESOLVER_VERSION,
        decision=decision,  # type: ignore[arg-type]
        reason_code="AUTHORIZED" if passed else f"RED_{decision}",
        surface="workspace_chat",
        operation="answer",
        scope_mode="CLIENT_SHARED",
        sandbox_id="sandbox-red",
        organization_id="organization-red",
        viewer_user_id="viewer-red",
        client_id="client-red",
        authority_hash="authority-red",
        root_ref=TypedScopeRef(kind="client", id="client-red") if passed else None,
        project_ref=None,
        person_entity_ids=(),
        source_ids=("source-red",) if passed else (),
        document_ids=("document-red",) if passed else (),
        v2_document_ids=("v2-document-red",) if passed else (),
        chunk_ids=("chunk-red",) if passed else (),
        fact_ids=("fact-red",) if passed else (),
        event_line_ids=(),
        story_snapshot_ids=("story-red",) if passed else (),
        scope_hash="scope-red" if passed else "",
        client_wide_fallback_used=False,
    )


def _non_boundary_scope() -> StrictSourceScope:
    return StrictSourceScope((), (), frozenset(), "not_applicable")


def _install_kernel_spies(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> list[object]:
    retrieval_scopes: list[object] = []
    route = RouteDecisionRecord(
        intent="general",
        retrievalMode="hybrid",
        dataSources=["raw_docs"],
        shouldUseRawEvidence=True,
    )

    monkeypatch.setattr(
        kernel_module,
        "resolve_strict_source_scope",
        lambda *args, **kwargs: _non_boundary_scope(),
    )
    monkeypatch.setattr(
        kernel_module,
        "get_retrieval_model_settings",
        lambda *args, **kwargs: RetrievalModelSettingsRecord(),
    )

    def build_page_context(*args, **kwargs):
        calls.append("page_context")
        return PageContextPackRecord(
            page="workspace_chat",
            scopeType="client",
            scopeId="client-red",
            clientId="client-red",
        )

    def route_query(*args, **kwargs):
        calls.append("llm_or_router" if kwargs.get("ai_service") is not None else "rules_router")
        return route

    def retrieve(*args, **kwargs):
        calls.append("retrieval")
        retrieval_scopes.append(kwargs.get("resolved_scope"))
        return [], None, _non_boundary_scope()

    def compute_chain(*args, **kwargs):
        calls.append("answer_chain")
        return DataCenterCandidateChainRecord(routeDecision=kwargs["route_decision"])

    def quality_write(*args, **kwargs):
        calls.append("quality_writeback")
        return []

    def shadow_write(*args, **kwargs):
        calls.append("shadow_writeback")
        return None

    monkeypatch.setattr(kernel_module, "_build_page_context", build_page_context)
    monkeypatch.setattr(kernel_module, "_route_with_settings", route_query)
    monkeypatch.setattr(kernel_module, "build_data_center_retrieval_items", retrieve)
    monkeypatch.setattr(kernel_module, "compute_data_center_candidate_chain", compute_chain)
    monkeypatch.setattr(kernel_module, "persist_evidence_quality_annotations_for_items", quality_write)
    monkeypatch.setattr(kernel_module, "create_data_center_shadow_run", shadow_write)
    return retrieval_scopes


def test_kernel_resolves_one_receipt_before_context_retrieval_or_llm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """用户旅程：任何真实回答都先拿到唯一通行证，再触碰下游材料。"""

    calls: list[str] = []
    retrieval_scopes = _install_kernel_spies(monkeypatch, calls)
    receipt = _receipt("PASS")

    def resolve_scope(*args, **kwargs):
        calls.append("scope_resolver")
        return receipt

    # The production hook does not exist yet.  raising=False lets this RED test
    # prove non-consumption instead of failing merely because an import is absent.
    monkeypatch.setattr(kernel_module, "resolve_retrieval_scope", resolve_scope, raising=False)

    kernel_module.resolve_data_center_kernel(
        Database(tmp_path / "app.db"),
        data_dir=tmp_path,
        request=_request(),
        trusted_access_context=_access_context(),
        ai_service=object(),
    )

    assert calls.count("scope_resolver") == 1, (
        "生产 kernel 必须且只能解析一次 ResolvedRetrievalScope；"
        f"实际调用顺序为 {calls}"
    )
    resolver_index = calls.index("scope_resolver")
    for downstream in ("page_context", "rules_router", "llm_or_router", "retrieval", "answer_chain"):
        assert resolver_index < calls.index(downstream), (
            f"{downstream} 在范围通行证之前执行，实际调用顺序为 {calls}"
        )
    assert retrieval_scopes == [receipt, receipt]
    assert retrieval_scopes[0] is retrieval_scopes[1], "baseline/candidate 必须共享同一冻结回执对象"
    assert retrieval_scopes[0].document_ids is retrieval_scopes[1].document_ids


def test_normal_workspace_retrieval_rejects_missing_document_allowlist_before_bundle_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """用户旅程：普通问答也不能用 None 把范围静默扩大到整个客户。"""

    observed_allowlists: list[object] = []
    monkeypatch.setattr(
        search_module,
        "resolve_strict_source_scope",
        lambda *args, **kwargs: _non_boundary_scope(),
    )
    monkeypatch.setattr(search_module, "backfill_client_document_family_metadata", lambda *args, **kwargs: None)
    monkeypatch.setattr(search_module, "materialize_workspace_native_documents", lambda *args, **kwargs: None)

    def bundle_read(*args, **kwargs):
        observed_allowlists.append(kwargs.get("allowed_document_ids"))
        return SimpleNamespace(citations=[], retrieval_summary={})

    monkeypatch.setattr(search_module, "retrieve_knowledge_bundle", bundle_read)
    page_context = PageContextPackRecord(
        page="workspace_chat",
        scopeType="client",
        scopeId="client-red",
        clientId="client-red",
    )
    route = RouteDecisionRecord(
        intent="general",
        retrievalMode="hybrid",
        dataSources=["raw_docs"],
        shouldUseRawEvidence=True,
    )

    try:
        search_module.build_data_center_retrieval_items(
            Database(tmp_path / "app.db"),
            data_dir=tmp_path,
            client_id="client-red",
            prompt="请概括当前项目",
            page_context=page_context,
            route_decision=route,
            settings=RetrievalModelSettingsRecord(),
            access_context=_access_context(),
        )
    except ValueError:
        pass
    else:
        pytest.fail(
            "普通模式缺少已解析文档白名单时必须在读取前直接失败；"
            f"当前 retrieve_knowledge_bundle 收到 {observed_allowlists}"
        )

    assert observed_allowlists == [], "fail-closed 必须发生在资料检索函数被调用之前"


@pytest.mark.parametrize("decision", ["DENY", "CLARIFY"])
def test_non_pass_receipt_short_circuits_every_downstream_and_writeback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    decision: str,
) -> None:
    """用户旅程：拒绝/待澄清时，系统不能先读资料、问模型或留下衍生数据。"""

    calls: list[str] = []
    _install_kernel_spies(monkeypatch, calls)

    def resolve_scope(*args, **kwargs):
        calls.append("scope_resolver")
        return _receipt(decision)

    monkeypatch.setattr(kernel_module, "resolve_retrieval_scope", resolve_scope, raising=False)

    kernel_module.resolve_data_center_kernel(
        Database(tmp_path / f"{decision.lower()}.db"),
        data_dir=tmp_path,
        request=_request(shadow=True, persist_quality=True),
        trusted_access_context=_access_context(),
        ai_service=object(),
    )

    counts = Counter(calls)
    observed = {
        "scope_resolver": counts["scope_resolver"],
        **{
            name: counts[name]
            for name in (
                "page_context",
                "rules_router",
                "llm_or_router",
                "retrieval",
                "answer_chain",
                "quality_writeback",
                "shadow_writeback",
            )
        },
    }
    expected = {
        "scope_resolver": 1,
        "page_context": 0,
        "rules_router": 0,
        "llm_or_router": 0,
        "retrieval": 0,
        "answer_chain": 0,
        "quality_writeback": 0,
        "shadow_writeback": 0,
    }
    assert observed == expected, (
        f"{decision} 回执必须在任何下游动作前被解析并立即短路；"
        f"实际计数={observed}，调用顺序={calls}"
    )
