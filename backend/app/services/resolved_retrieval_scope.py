"""Server-owned retrieval boundary for every data-highway read channel.

Request identifiers are untrusted claims.  Callers must first resolve the
current workspace session and every authoritative business relation, then pass
that frozen snapshot here.  This module is deliberately pure: it does not
query task tables, mutate schemas, or guess whether a legacy project id means
an event line or a project module.

The resulting immutable receipt is intended to be consumed unchanged by SQL,
FTS and vector retrieval.  A CLARIFY/DENY result always carries empty
allowlists, so downstream code cannot silently fall back to the whole client.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from typing import Literal


Decision = Literal["PASS", "CLARIFY", "DENY"]
ScopeMode = Literal["CLIENT_SHARED", "OBJECT_NARROWED", "AS_OF"]

CONTRACT_VERSION = "resolved-retrieval-scope-v1"
RESOLVER_VERSION = "1.0"
_PROJECT_KINDS = {"event_line", "project_module"}


def _tuple(values: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    return tuple(sorted({str(value or "").strip() for value in (values or ()) if str(value or "").strip()}))


@dataclass(frozen=True, order=True)
class TypedScopeRef:
    kind: str
    id: str

    def normalized(self) -> "TypedScopeRef":
        return TypedScopeRef(kind=str(self.kind or "").strip(), id=str(self.id or "").strip())


@dataclass(frozen=True)
class ScopeAuthoritySnapshot:
    sandbox_id: str
    organization_id: str
    viewer_user_id: str
    authority_hash: str
    authoritative_client_id: str
    authoritative_root_ref: TypedScopeRef
    authorized_project_refs: tuple[TypedScopeRef, ...] = ()
    authorized_person_entity_ids: tuple[str, ...] = ()
    authorized_source_ids: tuple[str, ...] = ()
    authorized_document_ids: tuple[str, ...] = ()
    authorized_v2_document_ids: tuple[str, ...] = ()
    authorized_chunk_ids: tuple[str, ...] = ()
    authorized_fact_ids: tuple[str, ...] = ()
    authorized_event_line_ids: tuple[str, ...] = ()
    authorized_story_snapshot_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScopeResolutionRequest:
    surface: str
    operation: str
    scope_mode: ScopeMode
    declared_client_id: str
    requested_root_ref: TypedScopeRef | None = None
    requested_project_ref: TypedScopeRef | None = None
    ambiguous_project_id: str = ""
    requested_person_entity_ids: tuple[str, ...] = ()
    requested_person_names: tuple[str, ...] = ()
    selected_document_ids: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ResolvedRetrievalScope:
    contract_version: str
    resolver_version: str
    decision: Decision
    reason_code: str
    surface: str
    operation: str
    scope_mode: ScopeMode
    sandbox_id: str
    organization_id: str
    viewer_user_id: str
    client_id: str
    authority_hash: str
    root_ref: TypedScopeRef | None
    project_ref: TypedScopeRef | None
    person_entity_ids: tuple[str, ...]
    source_ids: tuple[str, ...]
    document_ids: tuple[str, ...]
    v2_document_ids: tuple[str, ...]
    chunk_ids: tuple[str, ...]
    fact_ids: tuple[str, ...]
    event_line_ids: tuple[str, ...]
    story_snapshot_ids: tuple[str, ...]
    scope_hash: str
    client_wide_fallback_used: bool = False


def _empty_result(
    request: ScopeResolutionRequest,
    *,
    decision: Decision,
    reason_code: str,
    authority: ScopeAuthoritySnapshot | None,
) -> ResolvedRetrievalScope:
    return ResolvedRetrievalScope(
        contract_version=CONTRACT_VERSION,
        resolver_version=RESOLVER_VERSION,
        decision=decision,
        reason_code=reason_code,
        surface=str(request.surface or "").strip(),
        operation=str(request.operation or "").strip(),
        scope_mode=request.scope_mode,
        sandbox_id=str(authority.sandbox_id or "").strip() if authority else "",
        organization_id=str(authority.organization_id or "").strip() if authority else "",
        viewer_user_id=str(authority.viewer_user_id or "").strip() if authority else "",
        client_id=str(authority.authoritative_client_id or "").strip() if authority else "",
        authority_hash=str(authority.authority_hash or "").strip() if authority else "",
        root_ref=None,
        project_ref=None,
        person_entity_ids=(),
        source_ids=(),
        document_ids=(),
        v2_document_ids=(),
        chunk_ids=(),
        fact_ids=(),
        event_line_ids=(),
        story_snapshot_ids=(),
        scope_hash="",
        client_wide_fallback_used=False,
    )


def _scope_hash(payload: dict[str, object]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def resolve_retrieval_scope(
    *,
    request: ScopeResolutionRequest,
    authority: ScopeAuthoritySnapshot | None,
) -> ResolvedRetrievalScope:
    """Resolve an immutable receipt without widening any ambiguous request."""

    if authority is None:
        return _empty_result(request, decision="DENY", reason_code="NO_SERVER_SESSION", authority=None)

    required_workspace = (
        authority.sandbox_id,
        authority.organization_id,
        authority.viewer_user_id,
        authority.authority_hash,
        authority.authoritative_client_id,
        authority.authoritative_root_ref.kind,
        authority.authoritative_root_ref.id,
    )
    if any(not str(value or "").strip() for value in required_workspace):
        return _empty_result(request, decision="DENY", reason_code="INCOMPLETE_AUTHORITY_SNAPSHOT", authority=authority)

    client_id = str(authority.authoritative_client_id).strip()
    if str(request.declared_client_id or "").strip() != client_id:
        return _empty_result(request, decision="DENY", reason_code="CLIENT_AUTHORITY_MISMATCH", authority=authority)

    authoritative_root = authority.authoritative_root_ref.normalized()
    requested_root = request.requested_root_ref.normalized() if request.requested_root_ref else None
    if requested_root is not None and requested_root != authoritative_root:
        return _empty_result(request, decision="DENY", reason_code="TYPED_RESOURCE_MISMATCH", authority=authority)

    ambiguous_project_id = str(request.ambiguous_project_id or "").strip()
    if ambiguous_project_id and request.requested_project_ref is None:
        return _empty_result(request, decision="CLARIFY", reason_code="TYPED_PROJECT_REF_REQUIRED", authority=authority)

    project_ref = request.requested_project_ref.normalized() if request.requested_project_ref else None
    authorized_projects = tuple(sorted({ref.normalized() for ref in authority.authorized_project_refs}))
    if project_ref is not None:
        if project_ref.kind not in _PROJECT_KINDS or not project_ref.id:
            return _empty_result(request, decision="CLARIFY", reason_code="TYPED_PROJECT_REF_REQUIRED", authority=authority)
        if project_ref not in authorized_projects:
            return _empty_result(request, decision="DENY", reason_code="TYPED_RESOURCE_MISMATCH", authority=authority)

    requested_person_ids = _tuple(request.requested_person_entity_ids)
    requested_person_names = _tuple(request.requested_person_names)
    if requested_person_names and not requested_person_ids:
        return _empty_result(request, decision="CLARIFY", reason_code="PERSON_STABLE_ID_REQUIRED", authority=authority)
    authorized_person_ids = set(_tuple(authority.authorized_person_entity_ids))
    if any(person_id not in authorized_person_ids for person_id in requested_person_ids):
        return _empty_result(request, decision="DENY", reason_code="PERSON_NOT_AUTHORIZED", authority=authority)

    authorized_documents = _tuple(authority.authorized_document_ids)
    if request.selected_document_ids is not None:
        selected_documents = _tuple(request.selected_document_ids)
        if not selected_documents:
            return _empty_result(request, decision="DENY", reason_code="EMPTY_EXPLICIT_ALLOWLIST", authority=authority)
        if any(document_id not in set(authorized_documents) for document_id in selected_documents):
            return _empty_result(request, decision="DENY", reason_code="DOCUMENT_NOT_AUTHORIZED", authority=authority)
        document_ids = selected_documents
    else:
        document_ids = authorized_documents

    if not document_ids:
        return _empty_result(request, decision="DENY", reason_code="EMPTY_RESOLVED_ALLOWLIST", authority=authority)

    normalized = {
        "contract_version": CONTRACT_VERSION,
        "resolver_version": RESOLVER_VERSION,
        "surface": str(request.surface or "").strip(),
        "operation": str(request.operation or "").strip(),
        "scope_mode": request.scope_mode,
        "sandbox_id": str(authority.sandbox_id).strip(),
        "organization_id": str(authority.organization_id).strip(),
        "viewer_user_id": str(authority.viewer_user_id).strip(),
        "client_id": client_id,
        "authority_hash": str(authority.authority_hash).strip(),
        "root_ref": asdict(authoritative_root),
        "project_ref": asdict(project_ref) if project_ref else None,
        "person_entity_ids": requested_person_ids,
        "source_ids": _tuple(authority.authorized_source_ids),
        "document_ids": document_ids,
        "v2_document_ids": _tuple(authority.authorized_v2_document_ids),
        "chunk_ids": _tuple(authority.authorized_chunk_ids),
        "fact_ids": _tuple(authority.authorized_fact_ids),
        "event_line_ids": _tuple(authority.authorized_event_line_ids),
        "story_snapshot_ids": _tuple(authority.authorized_story_snapshot_ids),
    }
    return ResolvedRetrievalScope(
        **normalized,
        decision="PASS",
        reason_code="AUTHORIZED",
        scope_hash=_scope_hash(normalized),
        client_wide_fallback_used=False,
    )


def scope_receipt_is_valid(
    receipt: ResolvedRetrievalScope,
    *,
    current_authority_hash: str,
) -> bool:
    if receipt.decision != "PASS" or not receipt.scope_hash:
        return False
    return bool(str(current_authority_hash or "").strip()) and receipt.authority_hash == str(current_authority_hash).strip()


def build_retrieval_channel_contract(
    receipt: ResolvedRetrievalScope,
) -> dict[str, dict[str, object]]:
    """Bind SQL, FTS and vector reads to the same tuple object and receipt."""

    allowed_document_ids = receipt.document_ids if receipt.decision == "PASS" else ()
    common = {
        "allowed_document_ids": allowed_document_ids,
        "scope_hash": receipt.scope_hash,
        "deny_on_empty": True,
    }
    return {channel: dict(common) for channel in ("sql", "fts", "vector")}
