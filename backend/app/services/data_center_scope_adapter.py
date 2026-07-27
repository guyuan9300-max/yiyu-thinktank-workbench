"""Read-only adapter from the live workspace to ResolvedRetrievalScope inputs.

The pure scope contract deliberately accepts only server-derived authority.
This adapter is the sole production bridge: it verifies the client/sandbox
relationship and enumerates the exact documents already allowed by the
existing data-center access policy.  It never materializes documents, repairs
metadata, or widens an object scope to the whole client.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json

from app.db import Database
from app.models import DataCenterRequestRecord
from app.services.active_queryable_authority import (
    ActiveQueryableError,
    require_active_queryable_document,
)
from app.services.data_center_access import DataCenterAccessContext, build_document_access_where
from app.services.resolved_retrieval_scope import (
    ScopeAuthoritySnapshot,
    ScopeResolutionRequest,
    TypedScopeRef,
)


_LOCAL_SANDBOX_COMPAT_PREFIX = "compat-local-sandbox:"
_CLIENT_SHARED_SCOPE_TYPES = {"client", "strategic_cockpit"}


@dataclass(frozen=True)
class RetrievalScopeResolutionInput:
    request: ScopeResolutionRequest
    authority: ScopeAuthoritySnapshot | None
    compatibility_mode: str = ""
    adapter_failure_reason: str = ""


def _text(value: object) -> str:
    return str(value or "").strip()


def _authority_hash(payload: dict[str, object]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _scope_refs(request: DataCenterRequestRecord) -> tuple[str, TypedScopeRef, TypedScopeRef | None]:
    scope_type = _text(request.scope.scopeType)
    scope_id = _text(request.scope.scopeId)
    client_id = _text(request.scope.clientId)
    if scope_type in _CLIENT_SHARED_SCOPE_TYPES:
        return "CLIENT_SHARED", TypedScopeRef(kind="client", id=client_id), None
    root_ref = TypedScopeRef(kind=scope_type, id=scope_id)
    project_ref = root_ref if scope_type in {"event_line", "project_module"} else None
    return "OBJECT_NARROWED", root_ref, project_ref


def _resolution_request(
    request: DataCenterRequestRecord,
    *,
    selected_document_ids: tuple[str, ...] | None,
) -> ScopeResolutionRequest:
    scope_mode, root_ref, project_ref = _scope_refs(request)
    return ScopeResolutionRequest(
        surface=_text(request.scope.page),
        operation=_text(request.mode),
        scope_mode=scope_mode,  # type: ignore[arg-type]
        declared_client_id=_text(request.scope.clientId),
        requested_root_ref=root_ref,
        requested_project_ref=project_ref,
        selected_document_ids=selected_document_ids,
    )


def _resolve_organization_boundary(
    db: Database,
    access_context: DataCenterAccessContext,
) -> tuple[str, str, str]:
    """Return organization id, compatibility mode and a failure reason."""

    sandbox_id = _text(access_context.sandbox_id)
    organization_id = _text(access_context.organization_id)
    row = db.fetchone(
        "SELECT kind, status, organization_id, identity_state FROM sandboxes WHERE id = ?",
        (sandbox_id,),
    )
    sandbox = dict(row) if row is not None else {}
    sandbox_kind = _text(sandbox.get("kind"))
    sandbox_org = _text(sandbox.get("organization_id"))

    if sandbox and _text(sandbox.get("status")) != "active":
        return "", "", "SANDBOX_NOT_ACTIVE"
    if organization_id:
        if sandbox_org and sandbox_org != organization_id:
            return "", "", "ORGANIZATION_SANDBOX_MISMATCH"
        if sandbox_kind == "organization" and _text(sandbox.get("identity_state")) != "verified":
            return "", "", "ORGANIZATION_IDENTITY_UNVERIFIED"
        return organization_id, "", ""
    if sandbox_org:
        if sandbox_kind == "organization" and _text(sandbox.get("identity_state")) != "verified":
            return "", "", "ORGANIZATION_IDENTITY_UNVERIFIED"
        return sandbox_org, "derived-from-sandbox", ""
    if sandbox_kind == "local" or sandbox_id == "sbx_local_default":
        marker = f"{_LOCAL_SANDBOX_COMPAT_PREFIX}{sandbox_id}"
        return marker, "local-sandbox-without-organization", ""
    return "", "", "ORGANIZATION_AUTHORITY_MISSING"


def _authorized_document_rows(
    db: Database,
    *,
    client_id: str,
    root_ref: TypedScopeRef,
    scope_mode: str,
    access_context: DataCenterAccessContext,
) -> list[dict[str, object]]:
    access = build_document_access_where("vd", "d", access_context)
    object_sql = ""
    object_params: tuple[str, ...] = ()
    if scope_mode == "OBJECT_NARROWED":
        # Object pages must prove a stable object-to-document edge.  A missing
        # edge is an empty allowlist, never permission to read the whole client.
        object_sql = (
            "AND COALESCE(NULLIF(vd.source_entity_type, ''), NULLIF(d.source_entity_type, ''), '') = ? "
            "AND COALESCE(NULLIF(vd.source_entity_id, ''), NULLIF(d.source_entity_id, ''), '') = ?"
        )
        object_params = (root_ref.kind, root_ref.id)
    rows = db.fetchall(
        f"""
        SELECT d.id AS document_id, vd.id AS v2_document_id
        FROM v2_documents vd
        JOIN documents d ON d.id = vd.document_id AND d.client_id = vd.client_id
        LEFT JOIN knowledge_documents kd
          ON kd.document_id = vd.document_id AND kd.client_id = vd.client_id
        WHERE vd.client_id = ?
          AND vd.material_layer IN ('evidence', 'external_media_transcript')
          AND vd.parse_status IN ('ready', 'partial_ready')
          AND COALESCE(vd.is_searchable, 1) = 1
          AND COALESCE(d.is_searchable, 1) = 1
          AND COALESCE(NULLIF(vd.lifecycle_status, ''), 'active') = 'active'
          AND COALESCE(NULLIF(d.lifecycle_status, ''), 'active') = 'active'
          AND COALESCE(kd.lifecycle_status, 'current') = 'current'
          AND {access.sql}
          {object_sql}
        ORDER BY d.id, vd.id
        """,
        (client_id, *access.params, *object_params),
    )
    # Access policy decides which objects the viewer may see.  The shared
    # active-queryable receipt separately proves that each visible document is
    # complete, current and backed by an active source.  Never let a weak
    # parse-only row enter the retrieval authority snapshot.
    actor_scope = {
        "client_id": client_id,
        "organization_id": _text(access_context.organization_id),
        "sandbox_id": _text(access_context.sandbox_id),
        "actor_id": _text(access_context.viewer_user_id) or "system:data-center-read",
    }
    authorized: list[dict[str, object]] = []
    for row in rows:
        item = dict(row)
        document_id = _text(item.get("document_id"))
        if not document_id:
            continue
        try:
            receipt = require_active_queryable_document(
                db,
                actor_scope=actor_scope,
                client_id=client_id,
                document_id=document_id,
            )
        except ActiveQueryableError:
            continue
        item["v2_document_id"] = receipt.v2_document_id
        authorized.append(item)
    return authorized


def build_retrieval_scope_resolution_input(
    db: Database,
    *,
    request: DataCenterRequestRecord,
    access_context: DataCenterAccessContext,
    selected_document_ids: tuple[str, ...] | None = None,
) -> RetrievalScopeResolutionInput:
    """Build one frozen resolver input without reading document contents."""

    resolution_request = _resolution_request(
        request,
        selected_document_ids=selected_document_ids,
    )
    client_id = _text(request.scope.clientId)
    sandbox_id = _text(access_context.sandbox_id)
    viewer_user_id = _text(access_context.viewer_user_id)
    if not client_id or not sandbox_id or not viewer_user_id:
        return RetrievalScopeResolutionInput(
            request=resolution_request,
            authority=None,
            adapter_failure_reason="INCOMPLETE_ACCESS_CONTEXT",
        )

    client_row = db.fetchone(
        "SELECT id, sandbox_id, updated_at FROM clients WHERE id = ?",
        (client_id,),
    )
    if client_row is None:
        return RetrievalScopeResolutionInput(
            request=resolution_request,
            authority=None,
            adapter_failure_reason="CLIENT_NOT_FOUND",
        )
    client = dict(client_row)
    if _text(client.get("sandbox_id")) != sandbox_id:
        return RetrievalScopeResolutionInput(
            request=resolution_request,
            authority=None,
            adapter_failure_reason="CLIENT_SANDBOX_MISMATCH",
        )

    organization_id, compatibility_mode, organization_failure = _resolve_organization_boundary(db, access_context)
    if organization_failure:
        return RetrievalScopeResolutionInput(
            request=resolution_request,
            authority=None,
            adapter_failure_reason=organization_failure,
        )

    scope_mode, root_ref, project_ref = _scope_refs(request)
    document_rows = _authorized_document_rows(
        db,
        client_id=client_id,
        root_ref=root_ref,
        scope_mode=scope_mode,
        access_context=access_context,
    )
    document_ids = tuple(sorted({_text(row.get("document_id")) for row in document_rows if _text(row.get("document_id"))}))
    v2_document_ids = tuple(
        sorted({_text(row.get("v2_document_id")) for row in document_rows if _text(row.get("v2_document_id"))})
    )
    authority_payload: dict[str, object] = {
        "sandbox_id": sandbox_id,
        "organization_id": organization_id,
        "viewer_user_id": viewer_user_id,
        "role": _text(access_context.role),
        "department_ids": tuple(sorted(access_context.department_ids)),
        "include_personal": bool(access_context.include_personal),
        "include_inactive": bool(access_context.include_inactive),
        "client_id": client_id,
        "client_updated_at": _text(client.get("updated_at")),
        "root_ref": {"kind": root_ref.kind, "id": root_ref.id},
        "document_ids": document_ids,
        "v2_document_ids": v2_document_ids,
        "compatibility_mode": compatibility_mode,
    }
    authority = ScopeAuthoritySnapshot(
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        viewer_user_id=viewer_user_id,
        authority_hash=_authority_hash(authority_payload),
        authoritative_client_id=client_id,
        authoritative_root_ref=root_ref,
        authorized_project_refs=(project_ref,) if project_ref is not None else (),
        authorized_document_ids=document_ids,
        authorized_v2_document_ids=v2_document_ids,
    )
    return RetrievalScopeResolutionInput(
        request=resolution_request,
        authority=authority,
        compatibility_mode=compatibility_mode,
    )
