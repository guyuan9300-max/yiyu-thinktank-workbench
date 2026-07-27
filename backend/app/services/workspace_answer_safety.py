"""工作台回答的公开展示与派生使用安全门。

本模块回答的是“这条已经生成的回答现在还能否展示、导出或继续派生”，不会自行解析
文档来源版本。精确来源编号、生命周期版本和 ABA 撤销/恢复防护由
``workspace_answer_source_authority.py`` 裁决；本模块消费其结果，再结合回答真值、质量
和交付状态形成最终公开决定。未来维护者不得把两层合并成页面布尔值，也不得只因为
来源重新 active 就让旧回答复活。

维护导航见 ``docs/益语智库数据库高速公路-中文维护导航.md``；三类回答回执与失败通知
合同见 ``test_workspace_answer_empty_dependency_authority.py``、
``test_workspace_chat_primary_fallback_guard.py`` 和
``test_chat_message_snapshot_derivative_opposition.py``。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any


TRUTH_REJECTION_REASONS = frozenset(
    {
        "legacy_answer_unreviewed",
        "answer_truth_rejected",
        "answer_truth_unavailable",
        "unsupported_source_assertion",
        "identity_role_evidence_insufficient",
        "source_evidence_invalidated",
        "strict_source_scope_missing",
        "strict_source_not_found",
        "strict_source_ambiguous",
        "strict_source_missing_stable_id",
        "strict_source_working_document_mismatch",
        "strict_source_review_unavailable",
    }
)

ANSWER_TRUTH_CONTRACT_VERSION = "v1"
DELIVERABLE_ANSWER_MODES = frozenset(
    {
        "grounded_answer",
        "grounded_fallback",
        "low_confidence_answer",
        "general_answer",
    }
)
_ACCEPTED_STRICT_SOURCE_SCOPE_STATUSES = frozenset({"not_applicable", "resolved"})


@dataclass(frozen=True)
class WorkspaceAnswerUsability:
    """One authoritative decision for every public/derivative consumer."""

    delivery_completed: bool
    quality_status: str
    failure_reason: str | None
    usable_for_display: bool
    usable_for_derivative: bool
    public_projection_mode: str

    def as_public_dict(self) -> dict[str, object]:
        return {
            "deliveryCompleted": self.delivery_completed,
            "qualityStatus": self.quality_status,
            "failureReason": self.failure_reason,
            "usableForDisplay": self.usable_for_display,
            "usableForDerivative": self.usable_for_derivative,
            "publicProjectionMode": self.public_projection_mode,
        }


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def truth_rejection_reason(
    *,
    failure_reason: str | None = None,
    answer_quality: dict[str, object] | None = None,
    retrieval_summary: dict[str, object] | None = None,
) -> str | None:
    summary = _mapping(retrieval_summary)
    quality = _mapping(answer_quality) or _mapping(summary.get("answerQuality"))
    finalization = _mapping(summary.get("workspaceAnswerFinalization"))
    usability = _mapping(summary.get("answerUsability"))
    contract = _mapping(summary.get("answerTruthContract"))
    candidates = (
        contract.get("failureReason"),
        quality.get("reason"),
        usability.get("failureReason"),
        finalization.get("failureReason"),
        failure_reason,
    )
    for candidate in candidates:
        normalized = str(candidate or "").strip()
        if normalized in TRUTH_REJECTION_REASONS:
            return normalized
    return None


def build_answer_truth_contract(
    *,
    role: str = "assistant",
    status: str = "success",
    answer_mode: str | None = None,
    failure_reason: str | None = None,
    answer_quality: dict[str, object] | None = None,
    retrieval_summary: dict[str, object] | None = None,
) -> dict[str, object]:
    """Mint the v1 verdict at the authoritative generation boundary.

    Historical rows must never infer acceptance from a legacy ``answerQuality``
    grade.  Only the writer is allowed to mint an accepted contract.
    """

    reason = truth_rejection_reason(
        failure_reason=failure_reason,
        answer_quality=answer_quality,
        retrieval_summary=retrieval_summary,
    )
    mode = str(answer_mode or "").strip()
    completed = str(status or "").strip().lower() != "loading"
    if str(role or "") != "assistant":
        verdict = "unavailable"
    elif reason:
        verdict = "rejected"
    elif not completed or mode == "system_failure":
        verdict = "unavailable"
    else:
        verdict = "accepted"
    return {
        "version": ANSWER_TRUTH_CONTRACT_VERSION,
        "verdict": verdict,
        "failureReason": reason or (str(failure_reason or "").strip() or None),
    }


def _has_supported_accepted_contract(summary: dict[str, object]) -> bool:
    contract = _mapping(summary.get("answerTruthContract"))
    scope = _mapping(summary.get("strictSourceScope"))
    return (
        str(contract.get("version") or "").strip() == ANSWER_TRUTH_CONTRACT_VERSION
        and str(contract.get("verdict") or "").strip() == "accepted"
        and str(scope.get("status") or "").strip() in _ACCEPTED_STRICT_SOURCE_SCOPE_STATUSES
    )


def _supported_contract_verdict(summary: dict[str, object]) -> str | None:
    contract = _mapping(summary.get("answerTruthContract"))
    if str(contract.get("version") or "").strip() != ANSWER_TRUTH_CONTRACT_VERSION:
        return None
    verdict = str(contract.get("verdict") or "").strip()
    return verdict if verdict in {"accepted", "rejected", "unavailable"} else None


def resolve_workspace_answer_usability(
    *,
    role: str = "assistant",
    status: str = "success",
    answer_mode: str | None = None,
    failure_reason: str | None = None,
    answer_quality: dict[str, object] | None = None,
    retrieval_summary: dict[str, object] | None = None,
) -> WorkspaceAnswerUsability:
    if str(role or "") != "assistant":
        return WorkspaceAnswerUsability(
            delivery_completed=str(status or "") != "loading",
            quality_status="not_applicable",
            failure_reason=None,
            usable_for_display=True,
            usable_for_derivative=True,
            public_projection_mode="original",
        )

    summary = _mapping(retrieval_summary)
    reason = truth_rejection_reason(
        failure_reason=failure_reason,
        answer_quality=answer_quality,
        retrieval_summary=summary,
    )
    delivery_completed = str(status or "").strip().lower() != "loading"
    if reason:
        return WorkspaceAnswerUsability(
            delivery_completed=delivery_completed,
            quality_status="rejected",
            failure_reason=reason,
            usable_for_display=False,
            usable_for_derivative=False,
            public_projection_mode="safe_failure",
        )

    mode = str(answer_mode or "").strip()
    if not delivery_completed:
        return WorkspaceAnswerUsability(
            delivery_completed=False,
            quality_status="unavailable",
            failure_reason=str(failure_reason or "").strip() or None,
            usable_for_display=False,
            usable_for_derivative=False,
            public_projection_mode="safe_failure",
        )
    # System failures keep their original user-facing diagnostic.  They are
    # already non-derivable and do not masquerade as an accepted answer.
    if mode == "system_failure":
        return WorkspaceAnswerUsability(
            delivery_completed=True,
            quality_status="unavailable",
            failure_reason=str(failure_reason or "").strip() or None,
            usable_for_display=False,
            usable_for_derivative=False,
            public_projection_mode="safe_failure",
        )
    # A deliverable assistant answer is usable only when the authoritative
    # writer persisted the v1 contract and a valid strict-source scope.  This
    # fail-closes historical answers without rewriting their stored content.
    if mode in DELIVERABLE_ANSWER_MODES and not _has_supported_accepted_contract(summary):
        contract_verdict = _supported_contract_verdict(summary)
        contract_reason = (
            "answer_truth_rejected"
            if contract_verdict == "rejected"
            else "answer_truth_unavailable"
            if contract_verdict == "unavailable"
            else "legacy_answer_unreviewed"
        )
        return WorkspaceAnswerUsability(
            delivery_completed=True,
            quality_status="rejected",
            failure_reason=contract_reason,
            usable_for_display=False,
            usable_for_derivative=False,
            public_projection_mode="safe_failure",
        )

    usable = delivery_completed and mode != "system_failure"
    return WorkspaceAnswerUsability(
        delivery_completed=delivery_completed,
        quality_status="usable" if usable else "unavailable",
        failure_reason=str(failure_reason or "").strip() or None,
        usable_for_display=usable,
        usable_for_derivative=usable,
        public_projection_mode="original" if usable else "safe_failure",
    )


def unsupported_source_safe_content(answer_quality: dict[str, object] | None) -> str:
    unsupported = (answer_quality or {}).get("unsupportedSourceAssertions")
    assertions = unsupported if isinstance(unsupported, list) else []
    if any(str(item).strip().endswith("年") for item in assertions):
        boundary = "当前原始资料没有写年份，因此无法确认具体年份。"
    else:
        boundary = "当前原始资料不足以支持回答中的具体信息。"
    return f"{boundary}系统已撤回本轮未被原始资料支持的正文；请补充对应的原始资料后重试。"


def safe_failure_content(reason: str, answer_quality: dict[str, object] | None) -> str:
    if reason == "identity_role_evidence_insufficient":
        return (
            "当前资料不足以直接确认该人物与创始人、负责人等机构角色的绑定关系。"
            "系统没有调用模型猜测身份；请补充机构介绍、年报、注册资料或明确署名的原文后重试。"
        )
    if reason == "legacy_answer_unreviewed":
        return (
            "这是一条历史回答，生成时尚未记录可验证的回答真值合同。"
            "系统已暂时撤回原正文；请重新提问，由当前资料边界重新核对后生成。"
        )
    if reason == "answer_truth_unavailable":
        return "这次回答没有完成可验证的真值检查，系统未公开原正文。请重新提问后再试。"
    if reason == "answer_truth_rejected":
        return "这次回答未通过真值合同检查，系统已撤回原正文。请补充资料或重新提问。"
    if reason == "source_evidence_invalidated":
        return "这条回答引用的资料已被撤销、移出当前范围或由新版本替代。系统已撤回旧正文和引用；请依据当前有效资料重新生成。"
    if reason == "strict_source_scope_missing":
        return "你要求只依据指定资料回答，但当前没有明确选中任何资料。系统未读取其他客户背景，也没有调用模型；请选择资料后重试。"
    if reason == "strict_source_not_found":
        return "你指定的资料在当前客户和组织范围内不存在或不可访问。系统未读取其他客户背景，也没有调用模型；请核对资料名称后重试。"
    if reason == "strict_source_ambiguous":
        return "你指定的资料名称对应多份文件，系统无法安全判断应使用哪一份。系统未读取其他客户背景，也没有调用模型；请明确选择具体文件后重试。"
    if reason in {"strict_source_missing_stable_id", "strict_source_working_document_mismatch"}:
        return "指定资料与当前选中的稳定文件标识不一致。系统未读取其他客户背景，也没有调用模型；请重新选择资料后重试。"
    if reason == "strict_source_review_unavailable":
        return "当前无法完成指定资料范围核验。系统未读取其他客户背景，也没有调用模型；请稍后重试。"
    return unsupported_source_safe_content(answer_quality)


def safe_structured_answer(content: str) -> dict[str, str]:
    return {
        "content": content,
        "judgment": "本轮回答未通过原始资料真值检查，不能作为判断采用。",
        "analysis": "系统已撤回未被原始资料支持的模型正文。",
        "actions": "请补充能够确认该信息的原始资料后重试。",
        "timeline": "补齐原始资料后可立即重试。",
    }


def _safe_answer_quality(summary: dict[str, object], reason: str) -> dict[str, object]:
    quality = _mapping(summary.get("answerQuality"))
    unsupported = quality.get("unsupportedSourceAssertions")
    count = len(unsupported) if isinstance(unsupported, list) else 0
    # Exact rejected prose/assertions remain in the stored audit payload.  The
    # ordinary message API only publishes the reason and count.
    return {
        "grade": "fail",
        "reason": reason,
        "hasDirectAnswer": False,
        "unsupportedSourceAssertionCount": count,
    }


def project_workspace_answer_public_payload(
    *,
    role: str,
    status: str,
    content: str,
    structured_data: dict[str, object] | None,
    evidence: list[dict[str, object]] | None,
    retrieval_summary: dict[str, object] | None,
    answer_mode: str | None,
    failure_reason: str | None,
    fallback_presentation_mode: str | None = None,
    evidence_status: str | None = None,
    llm_invoked: bool = False,
) -> dict[str, object]:
    """Build the sole ordinary-user projection for new and historical rows.

    This is read-only: callers may project legacy rows safely without rewriting
    or migrating the stored database.
    """

    summary = deepcopy(retrieval_summary or {})
    usability = resolve_workspace_answer_usability(
        role=role,
        status=status,
        answer_mode=answer_mode,
        failure_reason=failure_reason,
        retrieval_summary=summary,
    )
    # Only truth rejection uses the redacted public projection below.  Other
    # failures (for example an unavailable model or a recovered stale run)
    # keep their existing system-failure message and machine reason.
    if usability.quality_status != "rejected" or not usability.failure_reason:
        summary["answerUsability"] = usability.as_public_dict()
        return {
            "status": status,
            "evidenceStatus": evidence_status,
            "llmInvoked": bool(llm_invoked),
            "content": str(content or ""),
            "structuredData": deepcopy(structured_data),
            "evidence": deepcopy(evidence or []),
            "retrievalSummary": summary,
            "answerMode": answer_mode,
            "failureReason": failure_reason,
            "fallbackPresentationMode": fallback_presentation_mode,
            "answerUsability": usability,
        }

    stored_quality = _mapping(summary.get("answerQuality"))
    stored_contract = _mapping(summary.get("answerTruthContract"))
    stored_scope = _mapping(summary.get("strictSourceScope"))
    reason = usability.failure_reason
    safe_content = safe_failure_content(reason, stored_quality)
    safe_structured = safe_structured_answer(safe_content)
    safe_finalization = {
        "content": safe_content,
        "answerMode": "grounded_fallback",
        "failureReason": reason,
        "fallbackPresentationMode": "compact_user_answer",
        "userVisibleQualityStatus": "needs_retry",
        "shouldShowRetryBanner": True,
        "qualityGrade": "fail",
        "internalGenerationStatus": "truth_rejected",
        "notes": ["truth_rejected_public_projection"],
    }
    safe_presentation = {"sections": [{"title": "回答未采用", "content": safe_content}]}
    safe_experience = {
        "status": "needs_retry",
        "headline": "本轮没有形成可靠答案",
        "userMessage": safe_content,
        "directAnswer": safe_content,
        "keyPoints": [],
        "evidenceChips": [],
        "boundaryNotes": ["本轮模型正文未通过原始资料真值检查。"],
        "nextActions": [],
        "trustSignals": [],
        "actionCards": [],
        "answerMaterial": {},
    }
    # Fail closed: never start a rejected public payload from a copy of the
    # private audit summary. Unknown/future diagnostic fields may contain the
    # exact unsupported prose, so only this explicit allowlist is publishable.
    summary = {
        "answerQuality": _safe_answer_quality(summary, reason),
        "answerTruthContract": {
            "version": str(stored_contract.get("version") or ANSWER_TRUTH_CONTRACT_VERSION),
            "verdict": "rejected",
            "failureReason": reason,
        },
        "strictSourceScope": {
            "requestedFilenames": [
                str(item)
                for item in stored_scope.get("requestedFilenames", [])
                if str(item).strip()
            ] if isinstance(stored_scope.get("requestedFilenames"), list) else [],
            "workingDocumentIds": [
                str(item)
                for item in stored_scope.get("workingDocumentIds", [])
                if str(item).strip()
            ] if isinstance(stored_scope.get("workingDocumentIds"), list) else [],
            "documentIds": [
                str(item)
                for item in stored_scope.get("documentIds", [])
                if str(item).strip()
            ] if isinstance(stored_scope.get("documentIds"), list) else [],
            "status": str(stored_scope.get("status") or "review_unavailable"),
        },
        "failureReason": reason,
        "fallbackPresentationMode": "compact_user_answer",
        "workspaceAnswerFinalization": safe_finalization,
        "answerPresentation": safe_presentation,
        "workspaceAnswerExperience": safe_experience,
        "answerMaterial": {},
        "actionSuggestions": [],
        "proposalDrafts": [],
        "suggestedFollowups": [],
        "followupGenerationMode": "skipped_truth_rejected",
        "threadMemoryUpdateMode": "skipped_truth_rejected",
        "answerUsability": usability.as_public_dict(),
    }
    return {
        # These are public usability signals, not a rewrite of the stored
        # execution audit.  A withdrawn answer must not look successful to a
        # consumer that has not yet adopted the nested truth contract.
        "status": "failed",
        "evidenceStatus": "none",
        "llmInvoked": False,
        "content": safe_content,
        "structuredData": safe_structured,
        "evidence": [],
        "retrievalSummary": summary,
        "answerMode": "grounded_fallback",
        "failureReason": reason,
        "fallbackPresentationMode": "compact_user_answer",
        "answerUsability": usability,
    }
