"""Auditable DOU-08 receipts for weekly-review multi-stage generation.

This module deliberately does not call a model and does not write business data.
It converts the already-authorised weekly-review evidence pack into a hash-only
source manifest, evaluates the structural quality of one generation stage, and
records the result through the shared Doubao receipt service.

The runtime carrier below is intentionally an attribute on a ``dict`` subclass,
not a serialised evidence field.  That lets the real generation functions carry
their frozen database/access authority without leaking a connection object into
prompt fingerprints, caches, logs or API responses.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from app.services.data_center_access import DataCenterAccessContext, normalize_access_context
from app.services.doubao_stage_receipts import content_hash, record_doubao_stage_run


DOU08_STAGE_ID = "DOU-08"
DOU08_TEMPLATE_VERSION = "weekly-review-multistage-v1"

EVENT_CLASSIFICATION = "weekly_event_classification"
MAINLINE_SYNTHESIS = "weekly_mainline_synthesis"
OVERVIEW_NARRATIVE = "weekly_overview_narrative"

PROMPT_VERSIONS = {
    EVENT_CLASSIFICATION: "weekly-event-review-v1",
    MAINLINE_SYNTHESIS: "weekly-mainline-v1",
    OVERVIEW_NARRATIVE: "weekly-overview-v1",
}


class WeeklyReviewReceiptContractError(ValueError):
    """Raised when a DOU-08 receipt cannot prove its scope or source boundary."""


@dataclass(frozen=True)
class WeeklyReviewStageAssessment:
    quality_gate_status: str
    quality_gate: dict[str, Any]
    output_hash: str


@dataclass(frozen=True)
class WeeklyReviewReceiptRuntime:
    db: Any
    access_context: DataCenterAccessContext
    verified_local_sandbox: bool = False
    client_id: str = ""
    parent_run_id: str = ""


class WeeklyReviewEvidencePack(dict[str, Any]):
    """A normal evidence dictionary with a non-serialised receipt authority."""

    def __init__(
        self,
        value: Mapping[str, Any],
        *,
        receipt_runtime: WeeklyReviewReceiptRuntime | None = None,
        receipt_required: bool = False,
    ) -> None:
        super().__init__(value)
        self.receipt_runtime = receipt_runtime
        self.receipt_required = bool(receipt_required)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _stable_source(
    *,
    source_type: str,
    source_id: Any,
    value: Mapping[str, Any],
    source_version: Any = "",
    lifecycle_version: Any = "",
) -> dict[str, str] | None:
    stable_id = _text(source_id)
    if not stable_id:
        return None
    return {
        "source_type": source_type,
        "source_id": stable_id,
        "source_version": _text(source_version),
        "lifecycle_version": _text(lifecycle_version),
        "content_hash": content_hash(dict(value)),
    }


def _append_source(target: list[dict[str, str]], source: dict[str, str] | None) -> None:
    if source is not None:
        target.append(source)


def _dedupe_sources(sources: list[dict[str, str]]) -> list[dict[str, str]]:
    deduped: dict[tuple[str, str, str, str], dict[str, str]] = {}
    for source in sources:
        key = (
            source["source_type"],
            source["source_id"],
            source["source_version"],
            source["lifecycle_version"],
        )
        deduped[key] = source
    return [deduped[key] for key in sorted(deduped)]


def _require_scope(
    access_context: DataCenterAccessContext | Mapping[str, Any] | None,
    *,
    verified_local_sandbox: bool = False,
) -> DataCenterAccessContext:
    context = normalize_access_context(access_context)
    missing = []
    if not _text(context.sandbox_id):
        missing.append("sandbox_id")
    if not _text(context.organization_id) and not verified_local_sandbox:
        missing.append("organization_id")
    if not _text(context.viewer_user_id):
        missing.append("viewer_user_id")
    if missing:
        raise WeeklyReviewReceiptContractError(
            "weekly review receipt requires complete access scope: " + ", ".join(missing)
        )
    return context


def build_weekly_review_source_manifest(
    evidence_pack: Mapping[str, Any],
    *,
    access_context: DataCenterAccessContext | Mapping[str, Any] | None,
    verified_local_sandbox: bool = False,
) -> list[dict[str, str]]:
    """Return stable IDs and hashes only; never persist prompt/evidence text."""

    context = _require_scope(
        access_context,
        verified_local_sandbox=verified_local_sandbox,
    )
    material_pack = _dict(evidence_pack.get("materialPack"))
    sources: list[dict[str, str]] = []

    permission_shape = {
        "sandboxId": context.sandbox_id,
        "organizationId": context.organization_id,
        "viewerUserId": context.viewer_user_id,
        "role": context.role,
        "departmentIds": sorted(context.department_ids),
        "includePersonal": context.include_personal,
        "includeInactive": context.include_inactive,
        "tenantBoundary": "local_sandbox" if verified_local_sandbox else "organization",
    }
    permission_hash = content_hash(permission_shape)
    _append_source(
        sources,
        _stable_source(
            source_type="permission_scope",
            source_id=f"scope_{permission_hash[:24]}",
            source_version="1",
            value=permission_shape,
        ),
    )

    pack_fingerprint = _text(
        material_pack.get("packFingerprint")
        or _dict(evidence_pack.get("evidenceMeta")).get("materialPackFingerprint")
    )
    if pack_fingerprint:
        _append_source(
            sources,
            _stable_source(
                source_type="weekly_material_pack",
                source_id=f"week:{_text(evidence_pack.get('weekLabel')) or 'unknown'}",
                source_version=pack_fingerprint,
                value={"packFingerprint": pack_fingerprint},
            ),
        )

    for client in _list(material_pack.get("clients")):
        if isinstance(client, dict):
            _append_source(
                sources,
                _stable_source(
                    source_type="client",
                    source_id=client.get("clientId") or client.get("id"),
                    source_version=client.get("updatedAt"),
                    value=client,
                ),
            )

    for task in _list(material_pack.get("tasks")) or _list(evidence_pack.get("tasks")):
        if isinstance(task, dict):
            _append_source(
                sources,
                _stable_source(
                    source_type="task",
                    source_id=task.get("taskId"),
                    source_version=task.get("updatedAt") or task.get("reviewedAt"),
                    value=task,
                ),
            )

    for review in _list(material_pack.get("reviewEntries")):
        if isinstance(review, dict):
            _append_source(
                sources,
                _stable_source(
                    source_type="weekly_review_entry",
                    source_id=review.get("entryId") or review.get("id"),
                    source_version=review.get("updatedAt") or review.get("reviewedAt"),
                    value=review,
                ),
            )

    for event_line in _list(material_pack.get("eventLines")):
        if isinstance(event_line, dict):
            _append_source(
                sources,
                _stable_source(
                    source_type="event_line",
                    source_id=event_line.get("eventLineId") or event_line.get("id"),
                    source_version=event_line.get("updatedAt"),
                    value=event_line,
                ),
            )

    for document in _list(material_pack.get("documents")):
        if isinstance(document, dict):
            _append_source(
                sources,
                _stable_source(
                    source_type="document",
                    source_id=document.get("documentId") or document.get("id"),
                    source_version=document.get("version") or document.get("updatedAt"),
                    lifecycle_version=document.get("lifecycleVersion"),
                    value=document,
                ),
            )

    for attachment in _list(material_pack.get("attachments")) or _list(evidence_pack.get("attachments")):
        if isinstance(attachment, dict):
            _append_source(
                sources,
                _stable_source(
                    source_type="attachment",
                    source_id=attachment.get("attachmentId") or attachment.get("id"),
                    source_version=attachment.get("documentUpdatedAt") or attachment.get("createdAt"),
                    value=attachment,
                ),
            )

    for story in _list(evidence_pack.get("storyWebByLine")):
        if isinstance(story, dict):
            story_id = story.get("eventLineId") or story.get("lineId") or story.get("id")
            _append_source(
                sources,
                _stable_source(
                    source_type="story_snapshot",
                    source_id=story_id,
                    source_version=story.get("updatedAt") or story.get("snapshotVersion"),
                    value=story,
                ),
            )

    manifest = _dedupe_sources(sources)
    if len(manifest) <= 1:
        raise WeeklyReviewReceiptContractError(
            "weekly review receipt has access scope but no authoritative business source"
        )
    return manifest


def weekly_review_project_ids(evidence_pack: Mapping[str, Any]) -> list[str]:
    project_ids: set[str] = set()
    for task in _list(evidence_pack.get("tasks")):
        if not isinstance(task, dict):
            continue
        project = _dict(task.get("projectContext"))
        for key in ("projectModuleId", "projectFlowId"):
            value = _text(project.get(key))
            if value:
                project_ids.add(value)
    return sorted(project_ids)


def _verified_runtime_scope(
    db: Any,
    access_context: DataCenterAccessContext | Mapping[str, Any] | None,
) -> tuple[DataCenterAccessContext, bool]:
    """Prove the tenant boundary against the database before carrying it."""

    context = normalize_access_context(access_context)
    if not _text(context.sandbox_id) or not _text(context.viewer_user_id):
        return _require_scope(context), False
    row = db.fetchone(
        "SELECT kind, status, organization_id FROM sandboxes WHERE id=?",
        (context.sandbox_id,),
    )
    if row is None or _text(row["status"]).lower() != "active":
        raise WeeklyReviewReceiptContractError(
            "weekly review receipt requires one active persisted sandbox"
        )
    sandbox_kind = _text(row["kind"]).lower()
    persisted_org = _text(row["organization_id"])
    if context.organization_id:
        if persisted_org != context.organization_id:
            raise WeeklyReviewReceiptContractError(
                "weekly review receipt organization does not match its persisted sandbox"
            )
        return _require_scope(context), False
    if sandbox_kind != "local" or persisted_org:
        return _require_scope(context), False
    return _require_scope(context, verified_local_sandbox=True), True


def attach_weekly_review_receipt_runtime(
    evidence_pack: Mapping[str, Any],
    *,
    db: Any,
    access_context: DataCenterAccessContext | Mapping[str, Any] | None,
    client_id: str = "",
    parent_run_id: str = "",
) -> WeeklyReviewEvidencePack:
    """Freeze production receipt authority without serialising it into evidence."""

    context, verified_local = _verified_runtime_scope(db, access_context)
    runtime = WeeklyReviewReceiptRuntime(
        db=db,
        access_context=context,
        verified_local_sandbox=verified_local,
        client_id=_text(client_id),
        parent_run_id=_text(parent_run_id),
    )
    return WeeklyReviewEvidencePack(
        evidence_pack,
        receipt_runtime=runtime,
        receipt_required=True,
    )


def weekly_review_receipt_runtime(
    evidence_pack: Mapping[str, Any] | None,
) -> WeeklyReviewReceiptRuntime | None:
    if evidence_pack is None:
        return None
    runtime = getattr(evidence_pack, "receipt_runtime", None)
    if isinstance(runtime, WeeklyReviewReceiptRuntime):
        return runtime
    if bool(getattr(evidence_pack, "receipt_required", False)):
        raise WeeklyReviewReceiptContractError(
            "weekly review production evidence lost its frozen receipt authority"
        )
    return None


def _output_dict(output: Any) -> dict[str, Any]:
    if hasattr(output, "model_dump"):
        value = output.model_dump(mode="json")
        return value if isinstance(value, dict) else {}
    return output if isinstance(output, dict) else {}


def assess_weekly_review_stage(
    substage: str,
    *,
    evidence_pack: Mapping[str, Any],
    output: Any,
) -> WeeklyReviewStageAssessment:
    if substage not in PROMPT_VERSIONS:
        raise WeeklyReviewReceiptContractError(f"unknown DOU-08 substage: {substage}")

    output_dict = _output_dict(output)
    current_task_ids = {
        _text(item.get("taskId"))
        for item in _list(evidence_pack.get("tasks"))
        if isinstance(item, dict) and _text(item.get("taskId"))
    }
    background_task_ids = {
        _text(item.get("taskId"))
        for item in _list(evidence_pack.get("backgroundTasks"))
        if isinstance(item, dict) and _text(item.get("taskId"))
    }
    boundary_disjoint = current_task_ids.isdisjoint(background_task_ids)
    gate: dict[str, Any] = {
        "substage": substage,
        "current_task_count": len(current_task_ids),
        "background_task_count": len(background_task_ids),
        "current_background_boundary_disjoint": boundary_disjoint,
        "stable_project_scope_count": len(weekly_review_project_ids(evidence_pack)),
        "output_is_structured": bool(output_dict),
        "model_cannot_mint_confirmed_fact": True,
        "runtime_model_acceptance_proved": False,
    }
    critical_ok = bool(output_dict) and boundary_disjoint and bool(current_task_ids)
    citation_attribution = False

    if substage == EVENT_CLASSIFICATION:
        cards = _list(output_dict.get("cards"))
        emitted_ids: list[str] = []
        for card in cards:
            if isinstance(card, dict):
                emitted_ids.extend(_text(value) for value in _list(card.get("taskIds")) if _text(value))
        exact_coverage = (
            bool(cards)
            and set(emitted_ids) == current_task_ids
            and len(emitted_ids) == len(set(emitted_ids))
        )
        gate.update(
            {
                "output_card_count": len(cards),
                "exact_task_coverage": exact_coverage,
                "grouping_has_stable_task_ids": bool(emitted_ids),
            }
        )
        critical_ok = critical_ok and exact_coverage
        citation_attribution = exact_coverage
    elif substage == MAINLINE_SYNTHESIS:
        mainlines = _list(output_dict.get("mainlines"))
        within_limit = 0 < len(mainlines) <= 6
        gate.update(
            {
                "output_mainline_count": len(mainlines),
                "within_six_mainline_limit": within_limit,
                # The current response schema has no taskIds/sourceIds per mainline.
                "mainline_has_stable_source_attribution": False,
            }
        )
        critical_ok = critical_ok and within_limit and bool(_text(output_dict.get("summaryText")))
    else:
        required = ("headline", "needsAttention", "onTrack", "blockerSummary", "nextWeekHint", "nextWeekFocus")
        complete_shape = all(key in output_dict for key in required)
        gate.update(
            {
                "overview_schema_complete": complete_shape,
                # The current response schema emits prose without citation/source IDs.
                "overview_has_stable_source_attribution": False,
            }
        )
        critical_ok = critical_ok and complete_shape

    gate["stable_output_attribution"] = citation_attribution
    if not critical_ok:
        quality_status = "failed"
    elif citation_attribution:
        quality_status = "passed"
    else:
        quality_status = "partial"
    return WeeklyReviewStageAssessment(
        quality_gate_status=quality_status,
        quality_gate=gate,
        output_hash=content_hash(output_dict),
    )


def record_weekly_review_stage_receipt(
    db: Any,
    *,
    substage: str,
    week_label: str,
    evidence_pack: Mapping[str, Any],
    output: Any,
    access_context: DataCenterAccessContext | Mapping[str, Any] | None,
    ai_service: Any | None = None,
    provider: str = "",
    model_name: str = "",
    model_snapshot: str = "",
    client_id: str = "",
    status: str = "completed",
    error_code: str = "",
    error_message: str = "",
    parent_run_id: str = "",
    prompt_payload: Mapping[str, Any] | None = None,
    started_monotonic: float | None = None,
    verified_local_sandbox: bool = False,
) -> str:
    """Record one DOU-08 substage without persisting prompt/evidence/output text."""

    context = _require_scope(
        access_context,
        verified_local_sandbox=verified_local_sandbox,
    )
    manifest = build_weekly_review_source_manifest(
        evidence_pack,
        access_context=context,
        verified_local_sandbox=verified_local_sandbox,
    )
    if prompt_payload:
        prompt_version = PROMPT_VERSIONS.get(substage, "")
        manifest.append(
            {
                "source_type": "prompt_invocation",
                "source_id": f"{substage}:{prompt_version}",
                "source_version": prompt_version,
                "lifecycle_version": "",
                "content_hash": content_hash(dict(prompt_payload)),
            }
        )
        manifest = _dedupe_sources(manifest)
    assessment = assess_weekly_review_stage(substage, evidence_pack=evidence_pack, output=output)
    if status == "completed" and assessment.quality_gate_status == "failed":
        raise WeeklyReviewReceiptContractError(
            f"cannot record completed {substage}: structural quality gate failed"
        )
    receipt_status = status
    if receipt_status == "completed" and assessment.quality_gate_status == "partial":
        # 中文架构意图：结构完整但无法逐条追到稳定来源时，只能是“部分完成”，
        # 绝不能因为前台文字已经生成就把回执写成完整成功。
        receipt_status = "partial"
    return record_doubao_stage_run(
        db,
        stage_id=DOU08_STAGE_ID,
        prompt_version=PROMPT_VERSIONS[substage],
        template_version=DOU08_TEMPLATE_VERSION,
        ai_service=ai_service,
        provider=provider,
        model_name=model_name,
        model_snapshot=model_snapshot,
        sandbox_id=context.sandbox_id,
        organization_id=context.organization_id,
        client_id=client_id,
        project_ids=weekly_review_project_ids(evidence_pack),
        time_scope={"weekLabel": _text(week_label)},
        input_sources=manifest,
        output_hash=assessment.output_hash,
        quality_gate_status=assessment.quality_gate_status,
        quality_gate=assessment.quality_gate,
        write_action="none",
        write_status="not_applicable",
        status=receipt_status,
        error_code=error_code,
        error_message=error_message,
        parent_run_id=parent_run_id,
        started_monotonic=started_monotonic,
    )


def record_weekly_review_runtime_stage(
    evidence_pack: Mapping[str, Any],
    *,
    substage: str,
    week_label: str,
    output: Any,
    ai_service: Any | None,
    status: str,
    error_code: str = "",
    error_message: str = "",
    prompt_payload: Mapping[str, Any] | None = None,
    started_monotonic: float | None = None,
) -> str | None:
    """Persist a production receipt or raise; never downgrade failure to a log."""

    # 中文禁止边界：这里只允许把稳定编号、版本、范围与内容哈希写入通用回执表；
    # 不得回写任务、事实、故事或模型正文，也不得用一条成功日志代替持久化回执。
    runtime = weekly_review_receipt_runtime(evidence_pack)
    if runtime is None:
        # Isolated legacy callers may still construct a plain dict.  Production
        # packs built by ``build_weekly_mainline_evidence_pack`` are marked
        # receipt-required and can never take this compatibility branch.
        return None
    return record_weekly_review_stage_receipt(
        runtime.db,
        substage=substage,
        week_label=week_label,
        evidence_pack=evidence_pack,
        output=output,
        access_context=runtime.access_context,
        ai_service=ai_service,
        client_id=runtime.client_id,
        status=status,
        error_code=error_code,
        error_message=error_message,
        parent_run_id=runtime.parent_run_id,
        prompt_payload=prompt_payload,
        started_monotonic=started_monotonic,
        verified_local_sandbox=runtime.verified_local_sandbox,
    )
