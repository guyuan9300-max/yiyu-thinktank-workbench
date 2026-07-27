from __future__ import annotations

from pathlib import Path

from app.db import Database
from app.models import (
    DataCenterSearchResultRecord,
    EvidenceItem,
    PageContextPackRecord,
    RetrievalModelSettingsRecord,
    RetrievalTraceRecord,
    RouteDecisionRecord,
    normalize_retrieval_stage,
)
from app.services.data_center_access import DataCenterAccessContext
from app.services.evidence_identity_resolver import (
    EvidenceIdentityResolutionError,
    resolve_active_evidence_identity,
)
from app.services.evidence_quality import classify_evidence_quality
from app.services.grounded_answer_truth import StrictSourceScope, resolve_strict_source_scope
from app.services.knowledge_v2 import (
    CitationMatch,
    backfill_client_document_family_metadata,
    materialize_workspace_native_documents,
    retrieve_knowledge_bundle,
)
from app.services.resolved_retrieval_scope import ResolvedRetrievalScope


def _uses_data_source(route_decision: RouteDecisionRecord, *candidates: str) -> bool:
    enabled = {str(item or "").strip() for item in route_decision.dataSources}
    return any(candidate in enabled for candidate in candidates)


def _workspace_chat_requires_reading_pack_v2(
    *,
    client_id: str | None,
    page_context: PageContextPackRecord,
    route_decision: RouteDecisionRecord,
) -> bool:
    if page_context.page != "workspace_chat":
        return False
    if page_context.scopeType != "client" or not client_id:
        return False
    if route_decision.intent == "official_judgment_registry":
        return False
    if route_decision.retrievalMode not in {"hybrid", "raw_only"}:
        return False
    return True


def _dict_value(item: dict[str, object], *keys: str) -> object | None:
    for key in keys:
        if key in item and item.get(key) is not None:
            return item.get(key)
    return None


def _string_value(item: dict[str, object], *keys: str) -> str | None:
    value = _dict_value(item, *keys)
    text = str(value or "").strip()
    return text or None


def _float_value(item: dict[str, object], *keys: str) -> float | None:
    value = _dict_value(item, *keys)
    try:
        if value is None or str(value).strip() == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _list_value(item: dict[str, object], *keys: str) -> list[str]:
    value = _dict_value(item, *keys)
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for entry in value:
        text = str(entry or "").strip()
        if text:
            result.append(text)
    return result


_AUTHORITATIVE_ENTITY_TYPE_BY_SOURCE_TYPE = {
    "meeting_note": "meeting",
    "task_attachment": "task",
}


def _server_authoritative_entity_identity(
    item: dict[str, object], *, source_type: str
) -> tuple[str | None, str | None]:
    """Adapt a server-built state row to a typed entity identity.

    This deliberately ignores caller-supplied ``sourceEntityType`` and accepts
    only source kinds whose page-context collectors already read stable database
    rows.  Candidate judgments and topic clusters therefore remain unverified
    evidence and cannot acquire publication authority by copying an id-shaped
    string into a document slot.
    """

    entity_type = _AUTHORITATIVE_ENTITY_TYPE_BY_SOURCE_TYPE.get(source_type)
    if entity_type is None:
        return None, None
    if entity_type == "meeting":
        entity_id = _string_value(item, "id", "meetingId", "meeting_id")
    elif entity_type == "task":
        entity_id = _string_value(item, "id", "taskId", "task_id")
    return (entity_type, entity_id) if entity_id else (None, None)


def _to_evidence_item(index: int, item: dict[str, object], *, prefix: str, source_type: str, stage: str) -> EvidenceItem:
    document_id = _string_value(item, "documentId", "document_id")
    knowledge_document_id = _string_value(
        item, "knowledgeDocumentId", "knowledge_document_id"
    )
    v2_document_id = _string_value(item, "v2DocumentId", "v2_document_id")
    chunk_id = _string_value(item, "chunkId", "chunk_id", "v2ChunkId", "v2_chunk_id")
    slots = (document_id, knowledge_document_id, v2_document_id, chunk_id)
    has_complete_document_identity = source_type == "knowledge_chunk" and all(slots)
    if not has_complete_document_identity:
        document_id = knowledge_document_id = v2_document_id = chunk_id = None
    source_entity_type, source_entity_id = _server_authoritative_entity_identity(
        item, source_type=source_type
    )
    return EvidenceItem(
        id=f"{prefix}_{index}",
        title=str(item.get("title") or "资料"),
        excerpt=str(item.get("excerpt") or item.get("summary") or item.get("normalized_claim") or ""),
        sourceType=source_type,
        documentId=document_id,
        knowledgeDocumentId=knowledge_document_id,
        v2DocumentId=v2_document_id,
        chunkId=chunk_id,
        sourceEntityType=source_entity_type,
        sourceEntityId=source_entity_id,
        path=(str(item.get("path") or item.get("sourceUrl") or "") or None)
        if has_complete_document_identity
        else None,
        originalPath=(str(item.get("originalPath") or item.get("original_path") or "") or None)
        if has_complete_document_identity
        else None,
        managedPath=(str(item.get("managedPath") or item.get("managed_path") or "") or None)
        if has_complete_document_identity
        else None,
        markdownPath=(str(item.get("markdownPath") or item.get("markdown_path") or "") or None)
        if has_complete_document_identity
        else None,
        openableKind=str(item.get("openableKind") or item.get("openable_kind") or "") or None,
        sourceAvailability=str(item.get("sourceAvailability") or item.get("source_availability") or "") or None,
        originalAvailable=bool(item.get("originalAvailable") if item.get("originalAvailable") is not None else item.get("original_available")) if (
            item.get("originalAvailable") is not None or item.get("original_available") is not None
        ) else None,
        machineReadableAvailable=bool(item.get("machineReadableAvailable") if item.get("machineReadableAvailable") is not None else item.get("machine_readable_available")) if (
            item.get("machineReadableAvailable") is not None or item.get("machine_readable_available") is not None
        ) else None,
        openOriginalDisabledReason=(
            str(item.get("openOriginalDisabledReason") or item.get("open_original_disabled_reason") or "")
            or None
        ) if has_complete_document_identity else "资料关系尚未完成",
        displayPath=_string_value(item, "displayPath", "display_path"),
        virtualOptimizedPath=_string_value(item, "virtualOptimizedPath", "virtual_optimized_path"),
        pathOptimizationStatus=_string_value(item, "pathOptimizationStatus", "path_optimization_status"),
        pathOptimizationConfidence=_float_value(item, "pathOptimizationConfidence", "path_optimization_confidence"),
        purpose=_string_value(item, "purpose"),
        audience=_string_value(item, "audience"),
        projectContext=_string_value(item, "projectContext", "project_context"),
        keyTopics=_list_value(item, "keyTopics", "key_topics"),
        goodQuestions=_list_value(item, "goodQuestions", "good_questions"),
        riskNotes=_string_value(item, "riskNotes", "risk_notes"),
        score=float(item.get("score") or 0.0) if item.get("score") is not None else None,
        sectionLabel=str(item.get("sectionLabel") or "") or None,
        retrievalStage=normalize_retrieval_stage(item.get("sourceStage") or stage),
        # 迭代 1：把上游字典里的创建时间/类型透传给 EvidenceItem，
        # 让 evidence_quality 做真实时间衰减。
        createdAt=_string_value(item, "createdAt", "created_at"),
        docType=_string_value(item, "docType", "doc_type", "kind"),
    )


def _citation_to_evidence_item(
    db: Database,
    *,
    client_id: str,
    access_context: DataCenterAccessContext,
    index: int,
    item: CitationMatch,
) -> EvidenceItem:
    identity = resolve_active_evidence_identity(
        db,
        client_id=client_id,
        actor_scope=access_context,
        chunk_id=item.chunk_id,
    )
    return EvidenceItem(
        id=f"bundle_{index}",
        title=str(item.title or "资料"),
        excerpt=str(item.excerpt or ""),
        sourceType="knowledge_chunk",
        documentId=identity.document_id,
        knowledgeDocumentId=identity.knowledge_document_id,
        v2DocumentId=identity.v2_document_id,
        chunkId=identity.chunk_id,
        documentFamilyId=str(item.document_family_id or "") or None,
        canonicalKind=str(item.canonical_kind or "") or None,
        originType=str(item.origin_type or "") or None,
        originId=str(item.origin_id or "") or None,
        isSearchable=item.is_searchable,
        # Renderer access is always mediated by DQA authorized-content; no
        # filesystem path crosses this publication boundary.
        path=None,
        originalPath=None,
        managedPath=None,
        markdownPath=None,
        openableKind=str(item.openable_kind or "") or None,
        sourceAvailability=str(item.source_availability or "") or None,
        originalAvailable=item.original_available,
        machineReadableAvailable=item.machine_readable_available,
        openOriginalDisabledReason=str(item.open_original_disabled_reason or "") or None,
        displayPath=str(item.display_path or "") or None,
        virtualOptimizedPath=str(item.virtual_optimized_path or "") or None,
        pathOptimizationStatus=str(item.path_optimization_status or "") or None,
        pathOptimizationConfidence=item.path_optimization_confidence,
        purpose=str(item.purpose or "") or None,
        audience=str(item.audience or "") or None,
        projectContext=str(item.project_context or "") or None,
        keyTopics=list(item.key_topics or []),
        goodQuestions=list(item.good_questions or []),
        riskNotes=str(item.risk_notes or "") or None,
        score=float(item.score or 0.0),
        sectionLabel=str(item.section_label or "") or None,
        retrievalStage=normalize_retrieval_stage(item.source_stage),
    )


def _authorized_citation_items(
    db: Database,
    *,
    client_id: str,
    access_context: DataCenterAccessContext,
    citations: list[CitationMatch],
    strict_boundary: bool,
    required_document_ids: frozenset[str] | None = None,
) -> tuple[list[EvidenceItem], list[str]]:
    """Resolve document citations independently so one bad sibling cannot widen scope."""

    items: list[EvidenceItem] = []
    exclusion_reasons: list[str] = []
    for index, citation in enumerate(citations, start=1):
        try:
            items.append(
                _citation_to_evidence_item(
                    db,
                    client_id=client_id,
                    access_context=access_context,
                    index=index,
                    item=citation,
                )
            )
        except EvidenceIdentityResolutionError as exc:
            exclusion_reasons.append(str(exc.code or "identity_resolution_failed"))
    if strict_boundary:
        required_ids = frozenset(required_document_ids or ())
        resolved_ids = {
            str(item.documentId or "").strip()
            for item in items
            if str(item.documentId or "").strip()
        }
        # A strict retrieval may contain an unanchored duplicate summary beside
        # a real v2 chunk from the same exact document.  The duplicate cannot
        # become a citation, but it must not poison the authorized sibling.
        # Fail closed unless every exact document in the strict receipt still
        # has at least one fully resolved citation identity.
        if not required_ids or not required_ids.issubset(resolved_ids):
            raise EvidenceIdentityResolutionError(
                exclusion_reasons[0]
                if exclusion_reasons
                else "strict_evidence_identity_incomplete"
            )
    return items, exclusion_reasons


def _dedupe_items(items: list[EvidenceItem], *, limit: int = 120) -> list[EvidenceItem]:
    deduped: list[EvidenceItem] = []
    seen: set[str] = set()
    for item in items:
        key = f"{item.documentId or ''}:{item.path or ''}:{(item.excerpt or '')[:120]}"
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
        if len(deduped) >= limit:
            break
    return deduped


def build_data_center_retrieval_items(
    db: Database,
    *,
    data_dir: Path,
    client_id: str | None,
    prompt: str,
    page_context: PageContextPackRecord,
    route_decision: RouteDecisionRecord,
    settings: RetrievalModelSettingsRecord,
    access_context: DataCenterAccessContext | dict[str, object] | None = None,
    source_scope_mode: str = "auto",
    working_document_ids: list[str] | None = None,
    resolved_scope: ResolvedRetrievalScope | None = None,
) -> tuple[list[EvidenceItem], RetrievalTraceRecord | None, StrictSourceScope]:
    strict_source_scope = resolve_strict_source_scope(
        db,
        client_id=client_id,
        prompt=prompt,
        working_document_ids=working_document_ids,
        source_scope_mode=source_scope_mode,
        access_context=access_context,
    )
    if strict_source_scope.applies_boundary and strict_source_scope.status != "resolved":
        return [], page_context.retrievalTrace, strict_source_scope
    if resolved_scope is not None and resolved_scope.decision != "PASS":
        raise ValueError("resolved retrieval scope must be PASS before retrieval")
    if resolved_scope is None and not strict_source_scope.applies_boundary:
        raise ValueError("resolved document allowlist is required for ordinary retrieval")
    is_client_scope = page_context.scopeType == "client"
    base_items: list[EvidenceItem] = []
    is_official_registry = route_decision.intent == "official_judgment_registry"
    include_raw_docs = _uses_data_source(route_decision, "raw_docs")
    include_document_cards = _uses_data_source(route_decision, "document_cards")
    include_meetings = _uses_data_source(route_decision, "meetings")
    include_tasks = _uses_data_source(route_decision, "tasks")
    include_state_pool = _uses_data_source(route_decision, "state_pool")
    include_judgments = _uses_data_source(route_decision, "judgments", "judgment_registry")
    workspace_chat_requires_v2 = _workspace_chat_requires_reading_pack_v2(
        client_id=client_id,
        page_context=page_context,
        route_decision=route_decision,
    )
    use_reading_pack_v2 = bool(client_id) and strict_source_scope.applies_boundary or (
        workspace_chat_requires_v2
        or is_client_scope
        and not is_official_registry
        and bool(client_id)
        and route_decision.retrievalMode in {"hybrid", "raw_only"}
        and (include_raw_docs or include_document_cards)
    )
    # P2.14 FREEZE(answer-shaping-retrieval-caps): 下面这组 base evidence 裁剪参数
    # 仍然属于“回答塑形半层”的历史限制，仅允许非 workspace/chat 主回答路径继续使用：
    # raw[:40] / cards[:30] / docs[:30] / meetings[:15] / tasks[:20] / judgments[:20] / themeClusters[:20] / merged limit=120。
    # P2.16 REMOVE(raw-document-pack-retrieval-fallback): workspace/chat 主回答不得再回落到这组旧 raw_document_pack 输入。
    if not use_reading_pack_v2 and not workspace_chat_requires_v2 and not is_official_registry and include_raw_docs:
        for index, item in enumerate(page_context.rawEvidence[:40], start=1):
            if isinstance(item, dict):
                base_items.append(_to_evidence_item(index, item, prefix="raw", source_type="knowledge_chunk", stage="raw_chunk"))
    if not use_reading_pack_v2 and not workspace_chat_requires_v2 and not is_official_registry and include_document_cards:
        for index, item in enumerate(page_context.evidenceCards[:30], start=1):
            if isinstance(item, dict):
                base_items.append(_to_evidence_item(index, item, prefix="card", source_type="evidence_card", stage="surrogate"))
    if not use_reading_pack_v2 and not workspace_chat_requires_v2 and not is_official_registry and (include_raw_docs or include_document_cards):
        for index, item in enumerate(page_context.relatedDocuments[:30], start=1):
            if isinstance(item, dict):
                base_items.append(_to_evidence_item(index, item, prefix="doc", source_type="knowledge_document", stage="master_index"))
    if include_meetings:
        for index, item in enumerate(page_context.relatedMeetings[:15], start=1):
            if isinstance(item, dict):
                base_items.append(_to_evidence_item(index, item, prefix="meeting", source_type="meeting_note", stage="state_pool"))
    if include_tasks:
        for index, item in enumerate(page_context.relatedTasks[:20], start=1):
            if isinstance(item, dict):
                base_items.append(_to_evidence_item(index, item, prefix="task", source_type="task_attachment", stage="state_pool"))
    if include_judgments or include_state_pool:
        for index, item in enumerate(page_context.officialJudgments[:20], start=1):
            if not isinstance(item, dict):
                continue
            base_items.append(
                _to_evidence_item(
                    index,
                    {
                        "id": item.get("id") or item.get("judgmentId") or f"official_{index}",
                        "title": item.get("title") or item.get("topic") or "正式判断",
                        "excerpt": item.get("summary") or item.get("statement") or item.get("rationale") or "",
                        "sourceType": "official_judgment",
                        "score": item.get("score") or 0.88,
                        "sectionLabel": item.get("sectionLabel") or "official_layer",
                        "sourceStage": "state_pool",
                    },
                    prefix="official",
                    source_type="official_judgment",
                    stage="state_pool",
                )
            )
        for index, item in enumerate(page_context.candidateJudgments[:20], start=1):
            if not isinstance(item, dict):
                continue
            base_items.append(
                _to_evidence_item(
                    index,
                    {
                        "id": item.get("id") or item.get("judgmentId") or f"candidate_{index}",
                        "title": item.get("title") or item.get("topic") or "候选判断",
                        "excerpt": item.get("summary") or item.get("statement") or item.get("rationale") or "",
                        "sourceType": "candidate_judgment",
                        "score": item.get("score") or 0.52,
                        "sectionLabel": item.get("sectionLabel") or "candidate_layer",
                        "sourceStage": "state_pool",
                    },
                    prefix="candidate",
                    source_type="candidate_judgment",
                    stage="state_pool",
                )
            )
    if include_state_pool:
        for index, item in enumerate(page_context.themeClusters[:20], start=1):
            if not isinstance(item, dict):
                continue
            base_items.append(
                _to_evidence_item(
                    index,
                    {
                        "id": item.get("id") or item.get("topicId") or f"topic_{index}",
                        "title": item.get("title") or item.get("topic") or "主题线索",
                        "excerpt": item.get("summary") or item.get("insight") or item.get("description") or "",
                        "sourceType": "topic_candidate",
                        "score": item.get("score") or 0.5,
                        "sectionLabel": item.get("sectionLabel") or "topic_radar",
                        "sourceStage": "state_pool",
                    },
                    prefix="topic",
                    source_type="topic_candidate",
                    stage="state_pool",
                )
            )

    bundle_items: list[EvidenceItem] = []
    bundle_summary: dict[str, object] = {}
    if use_reading_pack_v2 and client_id:
        # Index maintenance is an auto-scope concern.  A strict request must be
        # observational until its exact allowlist is proven; otherwise even a
        # missing-file failure can mutate folders/documents before the gate.
        if not strict_source_scope.applies_boundary:
            backfill_client_document_family_metadata(db, client_id)
            materialize_workspace_native_documents(db, data_dir=data_dir, client_id=client_id)
        strict_source_scope = resolve_strict_source_scope(
            db,
            client_id=client_id,
            prompt=prompt,
            working_document_ids=working_document_ids,
            source_scope_mode=source_scope_mode,
            access_context=access_context,
        )
        if strict_source_scope.applies_boundary and strict_source_scope.status != "resolved":
            return [], page_context.retrievalTrace, strict_source_scope
        if resolved_scope is not None:
            allowed_document_ids = resolved_scope.document_ids
            if not allowed_document_ids:
                raise ValueError("resolved document allowlist must not be empty")
            if strict_source_scope.applies_boundary and frozenset(allowed_document_ids) != strict_source_scope.document_ids:
                raise ValueError("strict source scope no longer matches the resolved receipt")
        else:
            # Compatibility for the pre-existing direct strict-source entry:
            # the strict resolver already produced an exact hard allowlist.
            allowed_document_ids = tuple(sorted(strict_source_scope.document_ids))
        bundle = retrieve_knowledge_bundle(
            db,
            data_dir,
            client_id,
            prompt,
            access_context=access_context,
            priority_document_ids=working_document_ids,
            allowed_document_ids=allowed_document_ids,
        )
        bundle_summary = bundle.retrieval_summary if isinstance(bundle.retrieval_summary, dict) else {}
        bundle_summary["strictSourceScope"] = strict_source_scope.as_dict()
        # Ordinary cross-library retrieval may return state/event annotations
        # beside raw document chunks.  Those annotations do not have a
        # v2_chunks anchor and therefore cannot be published as document
        # citations.  Exclude only the invalid item and keep valid siblings;
        # strict attached-file mode remains fail-closed because every item must
        # belong to the exact allowlist.
        bundle_items, identity_exclusion_reasons = _authorized_citation_items(
            db,
            client_id=client_id,
            access_context=access_context,
            citations=list(bundle.citations),
            strict_boundary=strict_source_scope.applies_boundary,
            required_document_ids=(
                strict_source_scope.document_ids
                if strict_source_scope.applies_boundary
                else None
            ),
        )
        if identity_exclusion_reasons:
            bundle_summary["identityExcludedCount"] = len(identity_exclusion_reasons)
            bundle_summary["identityExclusionReasons"] = list(
                dict.fromkeys(identity_exclusion_reasons)
            )[:8]

    # P2.14 FREEZE(answer-shaping-merged-evidence-limit): 合并后的 evidence pool 当前仍只保留前 120 条。
    merged_limit = 160 if use_reading_pack_v2 else 120
    merged_items = _dedupe_items(
        bundle_items if strict_source_scope.applies_boundary else [*bundle_items, *base_items],
        limit=merged_limit,
    )
    lexical_hits = len(base_items)
    vector_hits = len(bundle_items)
    raw_chunk_hits = sum(1 for item in merged_items if item.retrievalStage == "raw_chunk")
    rerank_hits = sum(1 for item in merged_items if classify_evidence_quality(item).qualityScore > 0.2)

    trace = page_context.retrievalTrace
    if trace is not None:
        trace = trace.model_copy(
            update={
                "routeDecision": route_decision,
                "embeddingProvider": settings.embeddingProvider,
                "embeddingModel": settings.embeddingModel,
                "embeddingDimension": settings.embeddingDimension,
                "lexicalHitCount": lexical_hits,
                "vectorHitCount": vector_hits,
                "mergedHitCount": len(merged_items),
                "rerankHitCount": rerank_hits,
                "rawChunkHitCount": raw_chunk_hits,
                "readingPassCount": int(bundle_summary.get("readingPassCount") or trace.readingPassCount or 1),
                "selectedDocumentFamilyCount": int(bundle_summary.get("selectedDocumentFamilyCount") or trace.selectedDocumentFamilyCount or 0),
                "selectedCanonicalKinds": [
                    str(item)
                    for item in bundle_summary.get("selectedCanonicalKinds", trace.selectedCanonicalKinds or [])
                    if str(item).strip()
                ],
                "softwareMaterialIncluded": bool(bundle_summary.get("softwareMaterialIncluded", trace.softwareMaterialIncluded)),
                "workingDocumentIds": [
                    str(item)
                    for item in bundle_summary.get("workingDocumentIds", trace.workingDocumentIds or [])
                    if str(item).strip()
                ],
                "workingDocumentHitCount": int(bundle_summary.get("workingDocumentHitCount") or trace.workingDocumentHitCount or 0),
                "identityExcludedCount": int(bundle_summary.get("identityExcludedCount") or 0),
                "identityExclusionReasons": [
                    str(item)
                    for item in bundle_summary.get("identityExclusionReasons", [])
                    if str(item).strip()
                ][:8],
            }
        )
    return merged_items, trace, strict_source_scope


def run_data_center_search(
    *,
    query: str,
    route_decision: RouteDecisionRecord,
    retrieval_trace: RetrievalTraceRecord | None,
    answer_plan,
    hits,
    selected_hits,
    missing_context: list[str],
    suggested_followups: list[str],
) -> DataCenterSearchResultRecord:
    return DataCenterSearchResultRecord(
        query=query,
        routeDecision=route_decision,
        retrievalTrace=retrieval_trace,
        answerPlan=answer_plan,
        hits=hits,
        selectedHits=selected_hits,
        missingContext=missing_context,
        suggestedFollowups=suggested_followups,
    )
