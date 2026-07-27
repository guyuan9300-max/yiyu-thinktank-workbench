"""Server-owned authorization receipt for explicit workspace chat documents.

The frontend only proposes stable ``documents.id`` values.  This service
reuses the data-center scope resolver and the unified source lifecycle gate to
turn that proposal into one immutable, fail-closed receipt.  It does not
create a parallel ownership model and it never reads document contents.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable, Mapping

from app.models import (
    DataCenterRequestRecord,
    WorkingDocumentReceipt,
    WorkingDocumentRejectedItem,
)
from app.services.data_center_access import DataCenterAccessContext
from app.services.data_center_scope_adapter import build_retrieval_scope_resolution_input
from app.services.active_queryable_authority import (
    ActiveQueryableError,
    require_active_queryable_document,
)
from app.services.resolved_retrieval_scope import resolve_retrieval_scope
from app.services.source_read_authority import (
    canonicalize_source_targets as canonicalize_source_targets_shared,
)
from app.services.source_lifecycle import (
    SourceLifecycleError,
    load_authorized_active_source_versions,
    resolve_document_source_targets,
)


_REASON_MESSAGES = {
    "STABLE_DOCUMENT_ID_REQUIRED": "有一项没有稳定资料编号，无法安全确认是哪份资料，已停止本次回答。",
    "DOCUMENT_NOT_AUTHORIZED": "这份资料当前不属于本客户可使用的资料范围，已停止本次回答。",
    "WORKSPACE_SCOPE_MISMATCH": "当前客户、组织或沙箱与工作台范围不一致，已停止本次回答。",
    "DOCUMENT_NOT_SEARCHABLE": "这份资料当前不可检索，已停止本次回答。",
    "DOCUMENT_REVOKED": "这份资料已经撤销或失效，已停止本次回答。",
    "SOURCE_REVOKED": "这份资料的原始来源已经撤销或失效，已停止本次回答。",
    "SOURCE_LINEAGE_INCOMPLETE": "这份资料缺少可核验的原始来源链，已停止本次回答。",
}
_STABLE_SOURCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{5,191}$")


def canonical_lifecycle_versions_sha256(
    lifecycle_versions: Mapping[str, int],
) -> str:
    """Hash the complete authoritative source lifecycle map.

    ``WorkingDocumentReceipt.lifecycleVersions`` is deliberately keyed by
    stable source IDs, not document IDs.  Attachment evidence stores only this
    canonical digest; the stage resolver must recompute it from the current
    active/queryable receipt inside the same database snapshot.
    """

    if not isinstance(lifecycle_versions, Mapping) or not lifecycle_versions:
        raise ValueError("source lifecycle versions must be a non-empty mapping")
    normalized: dict[str, int] = {}
    for raw_source_id, raw_version in lifecycle_versions.items():
        if (
            not isinstance(raw_source_id, str)
            or not _STABLE_SOURCE_ID.fullmatch(raw_source_id)
            or isinstance(raw_version, bool)
            or not isinstance(raw_version, int)
            or raw_version <= 0
        ):
            raise ValueError("source lifecycle versions contain an invalid entry")
        normalized[raw_source_id] = raw_version
    payload = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ordered_ids(values: Iterable[object]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = str(value or "").strip()
        if normalized in seen:
            continue
        seen.add(normalized)
        ordered.append(normalized)
    return ordered


def _rejected(requested_id: str, reason_code: str) -> WorkingDocumentRejectedItem:
    return WorkingDocumentRejectedItem(
        requestedId=requested_id,
        reasonCode=reason_code,
        messageZh=_REASON_MESSAGES[reason_code],
    )


def _active_queryable_rejection_reason(code: str) -> str:
    """Translate the shared read gate into the stable workspace UI vocabulary.

    The workspace must consume the same active/queryable receipt as search,
    candidate generation and citations.  It may simplify the explanation for
    the page, but it must never re-implement or weaken the authority decision.
    """

    normalized = str(code or "").strip()
    if "source_inactive" in normalized or "source_not_active" in normalized:
        return "SOURCE_REVOKED"
    if normalized in {
        "active_queryable_document_inactive",
        "active_queryable_content_ineligible",
        "active_queryable_parse_inactive",
        "active_queryable_content_projection_mismatch",
        "active_queryable_parse_not_ready",
        "active_queryable_content_missing",
    }:
        return "DOCUMENT_NOT_SEARCHABLE"
    if normalized in {
        "active_queryable_import_receipt_missing",
        "active_queryable_file_receipt_infrastructure_missing",
        "active_queryable_source_receipt_incomplete",
    }:
        return "SOURCE_LINEAGE_INCOMPLETE"
    return "DOCUMENT_NOT_AUTHORIZED"


def _empty_scope_hash(authority_hash: str) -> str:
    payload = json.dumps(
        {"authorityHash": authority_hash, "documentIds": []},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _source_identity_key(row: dict[str, Any]) -> tuple[str, ...]:
    return (
        str(row.get("source_type") or "").strip(),
        str(row.get("source_channel") or "").strip(),
        str(row.get("source_role") or "").strip(),
        str(row.get("client_id") or "").strip(),
        str(row.get("project_id") or "").strip(),
        str(row.get("user_id") or "").strip(),
        str(row.get("org_id") or "").strip(),
        str(row.get("sandbox_id") or "").strip(),
        str(row.get("cloud_instance_id") or "").strip(),
        str(row.get("raw_reference") or "").strip(),
        str(row.get("content_hash") or "").strip(),
        str(row.get("version_id") or "").strip(),
        str(row.get("prev_version_id") or "").strip(),
    )


def _source_sort_key(row: dict[str, Any], target: Any) -> tuple[int, str, str]:
    return (
        -int(row.get("lifecycle_version") or getattr(target, "lifecycle_version", 0) or 0),
        str(row.get("capture_time") or "").strip(),
        str(row.get("source_id") or getattr(target, "source_id", "") or "").strip(),
    )


def _is_derived_document_source(row: dict[str, Any]) -> bool:
    source_type = str(row.get("source_type") or "").strip()
    source_role = str(row.get("source_role") or "").strip()
    source_channel = str(row.get("source_channel") or "").strip()
    return (
        source_type == "client_internal_doc"
        or source_role == "client_internal"
        or source_channel == "smart_file_import"
    )


def _is_file_document_source(row: dict[str, Any]) -> bool:
    source_type = str(row.get("source_type") or "").strip()
    source_role = str(row.get("source_role") or "").strip()
    source_channel = str(row.get("source_channel") or "").strip()
    if _is_derived_document_source(row):
        return False
    return (
        source_role == "file"
        or source_type in {"file_import", "link_material_import", "client_official_doc"}
        or source_channel in {"local_workspace", "object_storage", "cloud_workspace"}
    )


def _is_canonical_judgment_source(row: dict[str, Any]) -> bool:
    return (
        str(row.get("source_type") or "").strip() == "ai_inference"
        and str(row.get("source_channel") or "").strip() == "canonical_judgment_doc"
        and str(row.get("source_role") or "").strip() == "generated"
    )


def _is_primary_document_source(row: dict[str, Any]) -> bool:
    if _is_derived_document_source(row):
        return False
    return _is_file_document_source(row) or _is_canonical_judgment_source(row)


def _is_judgment_v2_document(meta: dict[str, Any]) -> bool:
    values = {
        str(meta.get("canonical_kind") or "").strip(),
        str(meta.get("origin_type") or "").strip(),
        str(meta.get("source_entity_type") or "").strip(),
        str(meta.get("kind") or "").strip(),
    }
    return bool(
        values
        & {
            "judgment_doc",
            "canonical_judgment_doc",
            "judgment_version",
            "ai_inference",
        }
    )


def _preferred_v2_source_items(
    items: list[tuple[Any, dict[str, Any]]],
    meta: dict[str, Any],
) -> list[tuple[Any, dict[str, Any]]]:
    if _is_judgment_v2_document(meta):
        judgment_items = [
            (target, row)
            for target, row in items
            if _is_canonical_judgment_source(row)
        ]
        if judgment_items:
            return judgment_items
        return [
            (target, row)
            for target, row in items
            if _is_primary_document_source(row)
        ]

    file_items = [
        (target, row)
        for target, row in items
        if _is_file_document_source(row)
    ]
    if file_items:
        return file_items
    return [
        (target, row)
        for target, row in items
        if _is_primary_document_source(row)
    ]


def _collapse_exact_source_targets(items: list[tuple[Any, dict[str, Any]]]) -> list[Any]:
    best_by_key: dict[tuple[str, ...], Any] = {}
    best_sort_by_key: dict[tuple[str, ...], tuple[int, str, str]] = {}
    for target, row in items:
        key = _source_identity_key(row)
        sort_key = _source_sort_key(row, target)
        if key not in best_by_key or sort_key < best_sort_by_key[key]:
            best_by_key[key] = target
            best_sort_by_key[key] = sort_key
    selected_ids = {
        str(getattr(target, "source_id", "") or "").strip()
        for target in best_by_key.values()
    }
    return [
        target
        for target, _row in items
        if str(getattr(target, "source_id", "") or "").strip() in selected_ids
    ]


def canonicalize_source_targets(db: Any, targets: Iterable[Any]) -> list[Any]:
    """Collapse historical duplicate active receipts without weakening revoke paths.

    The lifecycle service intentionally returns every active receipt so delete
    and restore operations can converge on all historical rows.  A workspace
    read receipt is different: it must freeze one server-owned source version
    for each identical source slot, otherwise the frontend and answer pipeline
    observe a split authority for the same original material.
    """

    return canonicalize_source_targets_shared(db, targets)


def authorize_working_documents(
    db: Any,
    *,
    client_id: str,
    requested_ids: Iterable[object],
    access_context: DataCenterAccessContext,
    actor_scope: dict[str, str],
) -> WorkingDocumentReceipt:
    """Authorize the complete explicit selection without partial execution."""

    requested = _ordered_ids(requested_ids)
    request = DataCenterRequestRecord(
        scope={
            "page": "workspace_chat",
            "scopeType": "client",
            "scopeId": client_id,
            "clientId": client_id,
        },
        prompt="工作资料服务器重新授权",
        mode="answer",
        workingDocumentIds=[item for item in requested if item],
    )
    resolution_input = build_retrieval_scope_resolution_input(
        db,
        request=request,
        access_context=access_context,
        selected_document_ids=None,
    )
    authority = resolution_input.authority
    rejected_items: list[WorkingDocumentRejectedItem] = []
    accepted_ids: list[str] = []
    lifecycle_versions: dict[str, int] = {}

    if authority is None:
        for document_id in requested:
            reason = "STABLE_DOCUMENT_ID_REQUIRED" if not document_id else "WORKSPACE_SCOPE_MISMATCH"
            rejected_items.append(_rejected(document_id, reason))
        # A chat request with no selected documents still needs a valid client
        # workspace.  Returning a rejection here prevents a direct-id bypass.
        if not requested:
            rejected_items.append(_rejected("", "WORKSPACE_SCOPE_MISMATCH"))
        return WorkingDocumentReceipt(
            decision="rejected",
            executionAllowed=False,
            requestedIds=requested,
            acceptedIds=[],
            rejectedItems=rejected_items,
        )

    authorized_ids = set(authority.authorized_document_ids)
    for document_id in requested:
        if not document_id:
            rejected_items.append(_rejected(document_id, "STABLE_DOCUMENT_ID_REQUIRED"))
            continue
        if document_id not in authorized_ids:
            rejected_items.append(_rejected(document_id, "DOCUMENT_NOT_AUTHORIZED"))
            continue
        try:
            active_receipt = require_active_queryable_document(
                db,
                actor_scope=actor_scope,
                client_id=client_id,
                document_id=document_id,
            )
            versions = dict(active_receipt.source_versions)
        except ActiveQueryableError as exc:
            rejected_items.append(
                _rejected(document_id, _active_queryable_rejection_reason(exc.code))
            )
            continue
        except SourceLifecycleError as exc:
            if exc.code in {"source_lineage_incomplete", "source_lifecycle_schema_missing"}:
                reason = "SOURCE_LINEAGE_INCOMPLETE"
            elif exc.code == "source_not_active":
                reason = "SOURCE_REVOKED"
            else:
                reason = "DOCUMENT_NOT_AUTHORIZED"
            rejected_items.append(_rejected(document_id, reason))
            continue
        accepted_ids.append(document_id)
        lifecycle_versions.update(versions)

    scope_hash = _empty_scope_hash(authority.authority_hash)
    if accepted_ids:
        selected_input = build_retrieval_scope_resolution_input(
            db,
            request=request,
            access_context=access_context,
            selected_document_ids=tuple(accepted_ids),
        )
        resolved = resolve_retrieval_scope(
            request=selected_input.request,
            authority=selected_input.authority,
        )
        if resolved.decision != "PASS":
            accepted_ids = []
            lifecycle_versions = {}
            rejected_items = [
                _rejected(document_id, "DOCUMENT_NOT_AUTHORIZED")
                for document_id in requested
            ]
            scope_hash = ""
        else:
            scope_hash = resolved.scope_hash

    rejected = bool(rejected_items)
    return WorkingDocumentReceipt(
        decision="rejected" if rejected else "accepted",
        executionAllowed=not rejected,
        requestedIds=requested,
        acceptedIds=accepted_ids,
        rejectedItems=rejected_items,
        scopeHash=scope_hash,
        authorityHash=authority.authority_hash,
        lifecycleVersions=lifecycle_versions,
    )


def receipt_matches_current(
    previous: WorkingDocumentReceipt,
    current: WorkingDocumentReceipt,
) -> bool:
    """Compare the server-frozen selection immediately before retrieval."""

    return bool(
        previous.decision == "accepted"
        and current.decision == "accepted"
        and previous.executionAllowed
        and current.executionAllowed
        and previous.requestedIds == current.requestedIds
        and previous.acceptedIds == current.acceptedIds
        and previous.scopeHash == current.scopeHash
        and previous.authorityHash == current.authorityHash
        and previous.lifecycleVersions == current.lifecycleVersions
    )
