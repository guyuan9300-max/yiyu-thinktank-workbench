"""Fail-closed request boundary for data-gap compensation.

This module intentionally distinguishes a caller supplied *scope claim* from a
server-issued authority receipt.  It can prove that the claim matches the
current client/sandbox/organization rows, but it must not promote that claim to
write authority until the trusted issuer and the physical receipt columns have
been installed by a reviewed migration.

Keeping this boundary pure and read-only lets the HTTP route reject unsafe
legacy calls without performing request-time DDL or inventing a JSON side
channel for lifecycle and ACL metadata.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Mapping, Protocol


CONTRACT_VERSION = "DATA-GAP-COMPENSATION-SCOPE-v0.2"
CAPABILITY_ID = "data-gaps.compensate"
ACTION_ID = "data_gap_compensate"
ACTION_POLICY_VERSION = "DATA-GAP-ACTION-ACL-POLICY-v0.1"
AUTHORIZED_DATA_GAP_ROLES = frozenset({
    "owner",
    "admin",
    "ceo",
    "local_owner",
    "organization_admin",
    "org_admin",
    "data_steward",
})


class _DbLike(Protocol):
    def fetchone(self, sql: str, params: tuple = ...) -> Any: ...
    def fetchall(self, sql: str, params: tuple = ...) -> Any: ...


class DataGapCompensationContractError(ValueError):
    """Stable fail-closed error exposed by the compensation boundary."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SourceExpectation:
    source_id: str
    lifecycle_version: int
    content_hash: str


@dataclass(frozen=True)
class CandidateSourceBinding:
    candidate_item_id: str
    source_id: str


@dataclass(frozen=True)
class DataGapScopeClaim:
    contract_version: str
    issuer_version: str
    authority_receipt_id: str
    authority_receipt_version: str
    authority_signature: str
    sandbox_id: str
    organization_id: str
    client_id: str
    project_id: str
    actor_id: str
    capability_id: str
    allowed_source_ids: tuple[str, ...]
    expected_sources: tuple[SourceExpectation, ...]
    acl_generation: str
    knowledge_cutoff: str
    request_generation: int


@dataclass(frozen=True)
class DataGapCompensationRequest:
    scope_claim: DataGapScopeClaim
    candidate_item_ids: tuple[str, ...]
    candidate_source_bindings: tuple[CandidateSourceBinding, ...]
    request_content_hash: str


@dataclass(frozen=True)
class FrozenSourceAuthority:
    """One current source row captured from the authoritative registry."""

    source_id: str
    lifecycle_status: str
    lifecycle_version: int
    content_hash: str
    capture_time: str


@dataclass(frozen=True)
class FrozenCandidateAuthority:
    """Current candidate -> canonical document -> source lineage."""

    candidate_item_id: str
    document_id: str
    document_lifecycle_status: str
    document_is_searchable: int
    document_origin_type: str
    document_origin_id: str
    source_id: str
    source_raw_reference: str


@dataclass(frozen=True)
class FrozenDataGapActionPolicyReceipt:
    """Current database-backed grant for exactly one privileged action."""

    policy_version: str
    policy_receipt_id: str
    action_id: str
    capability_id: str
    authority_receipt_id: str
    authority_receipt_version: str
    organization_id: str
    sandbox_id: str
    actor_id: str
    actor_role: str
    membership_status: str
    grant_status: str
    acl_generation: str
    request_generation: int


@dataclass(frozen=True)
class FrozenDataGapAuthorityReceipt:
    """Immutable write-window snapshot; this is not a trusted signature receipt."""

    authority_receipt_id: str
    authority_receipt_version: str
    organization_id: str
    sandbox_id: str
    client_id: str
    project_id: str
    actor_id: str
    acl_generation: str
    knowledge_cutoff: str
    membership_status: str
    actor_role: str
    action_policy: FrozenDataGapActionPolicyReceipt | None
    sources: tuple[FrozenSourceAuthority, ...]
    candidates: tuple[FrozenCandidateAuthority, ...]


@dataclass(frozen=True)
class DataGapExecutionContext:
    """Server-derived immutable values that must be rechecked in the write transaction."""

    path_client_id: str
    authenticated_actor_id: str
    active_sandbox_id: str
    idempotency_key: str


def create_data_gap_execution_context(
    *,
    path_client_id: str,
    authenticated_actor_id: str,
    active_sandbox_id: str,
    idempotency_key: str,
) -> DataGapExecutionContext:
    return DataGapExecutionContext(
        path_client_id=_nonempty_text(path_client_id, "path_client_id"),
        authenticated_actor_id=_nonempty_text(authenticated_actor_id, "authenticated_actor_id"),
        active_sandbox_id=_nonempty_text(active_sandbox_id, "active_sandbox_id"),
        idempotency_key=_nonempty_text(idempotency_key, "idempotency_key"),
    )


_REQUEST_KEYS = {"scope_receipt", "candidate_item_ids", "candidate_source_bindings"}
_SCOPE_KEYS = {
    "contract_version",
    "issuer_version",
    "authority_receipt_id",
    "authority_receipt_version",
    "authority_signature",
    "sandbox_id",
    "organization_id",
    "client_id",
    "project_id",
    "actor_id",
    "capability_id",
    "allowed_source_ids",
    "expected_sources",
    "acl_generation",
    "knowledge_cutoff",
    "request_generation",
}
_SOURCE_EXPECTATION_KEYS = {"source_id", "lifecycle_version", "content_hash"}
_CANDIDATE_BINDING_KEYS = {"candidate_item_id", "source_id"}


def _nonempty_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DataGapCompensationContractError(
            "INVALID_SCOPE_RECEIPT", f"{field} must be a non-empty string"
        )
    return value.strip()


def _stable_ids(value: Any, field: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise DataGapCompensationContractError(
            "INVALID_SCOPE_RECEIPT", f"{field} must be a list of stable ids"
        )
    normalized = tuple(item.strip() for item in value)
    if len(set(normalized)) != len(normalized):
        raise DataGapCompensationContractError(
            "INVALID_SCOPE_RECEIPT", f"{field} contains duplicate ids"
        )
    if not allow_empty and not normalized:
        raise DataGapCompensationContractError(
            "INVALID_SCOPE_RECEIPT", f"{field} must not be empty"
        )
    return normalized


def _parse_cutoff(value: Any) -> str:
    text = _nonempty_text(value, "knowledge_cutoff")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise DataGapCompensationContractError(
            "INVALID_SCOPE_RECEIPT", "knowledge_cutoff must be an ISO-8601 timestamp"
        ) from exc
    if parsed.tzinfo is None:
        raise DataGapCompensationContractError(
            "INVALID_SCOPE_RECEIPT", "knowledge_cutoff must include a timezone"
        )
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_source_expectations(value: Any) -> tuple[SourceExpectation, ...]:
    if not isinstance(value, list) or not value:
        raise DataGapCompensationContractError(
            "INVALID_SCOPE_RECEIPT", "expected_sources must be a non-empty list"
        )
    expectations: list[SourceExpectation] = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) != _SOURCE_EXPECTATION_KEYS:
            raise DataGapCompensationContractError(
                "INVALID_SCOPE_RECEIPT", "expected source fields do not match the frozen contract"
            )
        version = item.get("lifecycle_version")
        if isinstance(version, bool) or not isinstance(version, int) or version <= 0:
            raise DataGapCompensationContractError(
                "INVALID_SCOPE_RECEIPT", "source lifecycle_version must be a positive integer"
            )
        expectations.append(
            SourceExpectation(
                source_id=_nonempty_text(item.get("source_id"), "source_id"),
                lifecycle_version=version,
                content_hash=_nonempty_text(item.get("content_hash"), "content_hash"),
            )
        )
    source_ids = [item.source_id for item in expectations]
    if len(set(source_ids)) != len(source_ids):
        raise DataGapCompensationContractError(
            "INVALID_SCOPE_RECEIPT", "expected_sources contains duplicate source ids"
        )
    return tuple(expectations)


def _parse_candidate_source_bindings(value: Any) -> tuple[CandidateSourceBinding, ...]:
    if not isinstance(value, list):
        raise DataGapCompensationContractError(
            "INVALID_COMPENSATION_REQUEST", "candidate_source_bindings must be a list"
        )
    bindings: list[CandidateSourceBinding] = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) != _CANDIDATE_BINDING_KEYS:
            raise DataGapCompensationContractError(
                "INVALID_COMPENSATION_REQUEST",
                "candidate source binding fields do not match the frozen contract",
            )
        bindings.append(
            CandidateSourceBinding(
                candidate_item_id=_nonempty_text(
                    item.get("candidate_item_id"), "candidate_item_id"
                ),
                source_id=_nonempty_text(item.get("source_id"), "source_id"),
            )
        )
    candidate_ids = [item.candidate_item_id for item in bindings]
    if len(set(candidate_ids)) != len(candidate_ids):
        raise DataGapCompensationContractError(
            "INVALID_COMPENSATION_REQUEST", "candidate_source_bindings contains duplicate candidates"
        )
    return tuple(bindings)


def parse_data_gap_compensation_request(payload: Any) -> DataGapCompensationRequest:
    """Parse the complete input tree; unknown or malformed fields are rejected."""

    if not isinstance(payload, Mapping) or set(payload) != _REQUEST_KEYS:
        raise DataGapCompensationContractError(
            "INVALID_COMPENSATION_REQUEST", "request fields do not match the frozen contract"
        )
    raw_scope = payload.get("scope_receipt")
    if not isinstance(raw_scope, Mapping) or set(raw_scope) != _SCOPE_KEYS:
        raise DataGapCompensationContractError(
            "INVALID_SCOPE_RECEIPT", "scope receipt fields do not match the frozen contract"
        )
    contract_version = _nonempty_text(raw_scope.get("contract_version"), "contract_version")
    if contract_version != CONTRACT_VERSION:
        raise DataGapCompensationContractError(
            "UNSUPPORTED_SCOPE_CONTRACT", "scope receipt contract version is not supported"
        )
    capability_id = _nonempty_text(raw_scope.get("capability_id"), "capability_id")
    if capability_id != CAPABILITY_ID:
        raise DataGapCompensationContractError(
            "CAPABILITY_SCOPE_MISMATCH", "scope receipt capability is not data-gap compensation"
        )
    generation = raw_scope.get("request_generation")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation <= 0:
        raise DataGapCompensationContractError(
            "INVALID_SCOPE_RECEIPT", "request_generation must be a positive integer"
        )
    project_value = raw_scope.get("project_id")
    if project_value is not None and not isinstance(project_value, str):
        raise DataGapCompensationContractError(
            "INVALID_SCOPE_RECEIPT", "project_id must be a string"
        )
    allowed_source_ids = _stable_ids(
        raw_scope.get("allowed_source_ids"), "allowed_source_ids"
    )
    expected_sources = _parse_source_expectations(raw_scope.get("expected_sources"))
    if {item.source_id for item in expected_sources} != set(allowed_source_ids):
        raise DataGapCompensationContractError(
            "SOURCE_EXPECTATION_SCOPE_MISMATCH",
            "expected source versions and hashes must exactly cover allowed_source_ids",
        )
    scope = DataGapScopeClaim(
        contract_version=contract_version,
        issuer_version=_nonempty_text(raw_scope.get("issuer_version"), "issuer_version"),
        authority_receipt_id=_nonempty_text(raw_scope.get("authority_receipt_id"), "authority_receipt_id"),
        authority_receipt_version=_nonempty_text(
            raw_scope.get("authority_receipt_version"), "authority_receipt_version"
        ),
        authority_signature=_nonempty_text(raw_scope.get("authority_signature"), "authority_signature"),
        sandbox_id=_nonempty_text(raw_scope.get("sandbox_id"), "sandbox_id"),
        organization_id=_nonempty_text(raw_scope.get("organization_id"), "organization_id"),
        client_id=_nonempty_text(raw_scope.get("client_id"), "client_id"),
        project_id=str(project_value or "").strip(),
        actor_id=_nonempty_text(raw_scope.get("actor_id"), "actor_id"),
        capability_id=capability_id,
        allowed_source_ids=allowed_source_ids,
        expected_sources=expected_sources,
        acl_generation=_nonempty_text(raw_scope.get("acl_generation"), "acl_generation"),
        knowledge_cutoff=_parse_cutoff(raw_scope.get("knowledge_cutoff")),
        request_generation=generation,
    )
    candidate_ids = _stable_ids(payload.get("candidate_item_ids"), "candidate_item_ids", allow_empty=True)
    candidate_source_bindings = _parse_candidate_source_bindings(
        payload.get("candidate_source_bindings")
    )
    if {item.candidate_item_id for item in candidate_source_bindings} != set(candidate_ids):
        raise DataGapCompensationContractError(
            "CANDIDATE_SOURCE_BINDING_MISSING",
            "candidate source bindings must exactly cover candidate_item_ids",
        )
    if any(item.source_id not in set(allowed_source_ids) for item in candidate_source_bindings):
        raise DataGapCompensationContractError(
            "CANDIDATE_SOURCE_SCOPE_MISMATCH",
            "every candidate must bind to an allowed source id",
        )
    canonical = {
        "scope_receipt": {
            "contract_version": scope.contract_version,
            "issuer_version": scope.issuer_version,
            "authority_receipt_id": scope.authority_receipt_id,
            "authority_receipt_version": scope.authority_receipt_version,
            "authority_signature": scope.authority_signature,
            "sandbox_id": scope.sandbox_id,
            "organization_id": scope.organization_id,
            "client_id": scope.client_id,
            "project_id": scope.project_id,
            "actor_id": scope.actor_id,
            "capability_id": scope.capability_id,
            "allowed_source_ids": list(scope.allowed_source_ids),
            "expected_sources": [
                {
                    "source_id": item.source_id,
                    "lifecycle_version": item.lifecycle_version,
                    "content_hash": item.content_hash,
                }
                for item in scope.expected_sources
            ],
            "acl_generation": scope.acl_generation,
            "knowledge_cutoff": scope.knowledge_cutoff,
            "request_generation": scope.request_generation,
        },
        "candidate_item_ids": list(candidate_ids),
        "candidate_source_bindings": [
            {
                "candidate_item_id": item.candidate_item_id,
                "source_id": item.source_id,
            }
            for item in candidate_source_bindings
        ],
    }
    content_hash = hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return DataGapCompensationRequest(
        scope_claim=scope,
        candidate_item_ids=candidate_ids,
        candidate_source_bindings=candidate_source_bindings,
        request_content_hash=content_hash,
    )


def validate_current_scope_claim(
    db: _DbLike,
    request: DataGapCompensationRequest,
    *,
    path_client_id: str,
    authenticated_actor_id: str,
    active_sandbox_id: str,
) -> FrozenDataGapAuthorityReceipt:
    """Verify ownership and return a frozen snapshot, never a signing receipt."""

    scope = request.scope_claim
    if scope.client_id != str(path_client_id or "").strip():
        raise DataGapCompensationContractError(
            "CLIENT_SCOPE_MISMATCH", "path client and scope receipt client differ"
        )
    if scope.actor_id != str(authenticated_actor_id or "").strip():
        raise DataGapCompensationContractError(
            "ACTOR_SCOPE_MISMATCH", "authenticated actor and scope receipt actor differ"
        )
    if scope.sandbox_id != str(active_sandbox_id or "").strip():
        raise DataGapCompensationContractError(
            "SANDBOX_SCOPE_MISMATCH", "scope receipt is not for the active sandbox"
        )
    try:
        client = db.fetchone(
            "SELECT id, sandbox_id FROM clients WHERE id=?",
            (scope.client_id,),
        )
    except Exception as exc:
        raise DataGapCompensationContractError(
            "CLIENT_AUTHORITY_SCHEMA_UNREADY",
            "client ownership authority is unavailable",
        ) from exc
    if not client or str(dict(client).get("sandbox_id") or "").strip() != scope.sandbox_id:
        raise DataGapCompensationContractError(
            "CLIENT_SCOPE_UNPROVEN", "client ownership does not match the scope receipt"
        )
    try:
        sandbox = db.fetchone(
            "SELECT id, organization_id FROM sandboxes WHERE id=?",
            (scope.sandbox_id,),
        )
    except Exception as exc:
        raise DataGapCompensationContractError(
            "ORGANIZATION_AUTHORITY_SCHEMA_UNREADY",
            "sandbox organization authority is unavailable",
        ) from exc
    if not sandbox or str(dict(sandbox).get("organization_id") or "").strip() != scope.organization_id:
        raise DataGapCompensationContractError(
            "ORGANIZATION_SCOPE_UNPROVEN", "sandbox organization does not match the scope receipt"
        )
    if scope.project_id:
        try:
            project = db.fetchone(
                """SELECT id FROM event_lines
                     WHERE id=? AND primary_client_id=? AND sandbox_id=?
                       AND organization_id=? AND status='active'""",
                (scope.project_id, scope.client_id, scope.sandbox_id, scope.organization_id),
            )
        except Exception as exc:
            raise DataGapCompensationContractError(
                "EVENT_LINE_AUTHORITY_SCHEMA_UNREADY",
                "event-line relationship authority is unavailable",
            ) from exc
        if not project:
            raise DataGapCompensationContractError(
                "PROJECT_SCOPE_UNPROVEN", "event-line relationship does not match the scope receipt"
            )

    placeholders = ",".join("?" for _ in scope.allowed_source_ids)
    try:
        rows = db.fetchall(
            f"""SELECT source_id, status, lifecycle_version, content_hash, capture_time
                  FROM source_registry
                 WHERE source_id IN ({placeholders})
                   AND client_id=? AND org_id=? AND sandbox_id=?""",
            (*scope.allowed_source_ids, scope.client_id, scope.organization_id, scope.sandbox_id),
        )
    except Exception as exc:
        raise DataGapCompensationContractError(
            "SOURCE_AUTHORITY_SCHEMA_UNREADY",
            "source lifecycle authority is unavailable",
        ) from exc
    grouped_rows: dict[str, list[dict[str, Any]]] = {}
    for raw_row in rows:
        row = dict(raw_row)
        grouped_rows.setdefault(str(row.get("source_id") or ""), []).append(row)
    ambiguous = [source_id for source_id, matches in grouped_rows.items() if len(matches) != 1]
    if ambiguous:
        raise DataGapCompensationContractError(
            "SOURCE_AUTHORITY_AMBIGUOUS",
            "one or more source ids resolve to multiple authority rows",
        )
    by_id = {source_id: matches[0] for source_id, matches in grouped_rows.items()}
    if set(by_id) != set(scope.allowed_source_ids):
        raise DataGapCompensationContractError(
            "SOURCE_SCOPE_UNPROVEN", "one or more allowed sources are outside the current scope"
        )
    cutoff = datetime.fromisoformat(scope.knowledge_cutoff.replace("Z", "+00:00"))
    expectations = {item.source_id: item for item in scope.expected_sources}
    for source_id in scope.allowed_source_ids:
        row = by_id[source_id]
        expectation = expectations[source_id]
        if str(row.get("status") or "").strip() != "active":
            raise DataGapCompensationContractError(
                "SOURCE_NOT_ACTIVE", f"source {source_id} is not active"
            )
        try:
            lifecycle_version = int(row.get("lifecycle_version"))
        except (TypeError, ValueError) as exc:
            raise DataGapCompensationContractError(
                "SOURCE_LIFECYCLE_UNPROVEN", f"source {source_id} has no lifecycle version"
            ) from exc
        if lifecycle_version <= 0:
            raise DataGapCompensationContractError(
                "SOURCE_LIFECYCLE_UNPROVEN", f"source {source_id} has no lifecycle version"
            )
        if lifecycle_version != expectation.lifecycle_version:
            raise DataGapCompensationContractError(
                "SOURCE_LIFECYCLE_VERSION_CHANGED",
                f"source {source_id} lifecycle version changed after the request was issued",
            )
        content_hash = str(row.get("content_hash") or "").strip()
        if not content_hash:
            raise DataGapCompensationContractError(
                "SOURCE_CONTENT_HASH_UNPROVEN", f"source {source_id} has no content hash"
            )
        if content_hash != expectation.content_hash:
            raise DataGapCompensationContractError(
                "SOURCE_CONTENT_HASH_CHANGED",
                f"source {source_id} content changed after the request was issued",
            )
        captured = str(row.get("capture_time") or "").strip()
        try:
            captured_at = datetime.fromisoformat(captured.replace("Z", "+00:00"))
        except ValueError as exc:
            raise DataGapCompensationContractError(
                "SOURCE_TIME_UNPROVEN", f"source {source_id} has no valid capture time"
            ) from exc
        if captured_at.tzinfo is None or captured_at.astimezone(timezone.utc) > cutoff:
            raise DataGapCompensationContractError(
                "SOURCE_AFTER_KNOWLEDGE_CUTOFF", f"source {source_id} is newer than the request cutoff"
            )

    return FrozenDataGapAuthorityReceipt(
        authority_receipt_id=scope.authority_receipt_id,
        authority_receipt_version=scope.authority_receipt_version,
        organization_id=scope.organization_id,
        sandbox_id=scope.sandbox_id,
        client_id=scope.client_id,
        project_id=scope.project_id,
        actor_id=scope.actor_id,
        acl_generation=scope.acl_generation,
        knowledge_cutoff=scope.knowledge_cutoff,
        membership_status="",
        actor_role="",
        action_policy=None,
        sources=tuple(
            FrozenSourceAuthority(
                source_id=source_id,
                lifecycle_status=str(by_id[source_id]["status"]),
                lifecycle_version=int(by_id[source_id]["lifecycle_version"]),
                content_hash=str(by_id[source_id]["content_hash"]),
                capture_time=str(by_id[source_id]["capture_time"]),
            )
            for source_id in sorted(scope.allowed_source_ids)
        ),
        candidates=(),
    )


def capture_current_write_authority(
    db: _DbLike,
    request: DataGapCompensationRequest,
    *,
    path_client_id: str,
    authenticated_actor_id: str,
    active_sandbox_id: str,
) -> FrozenDataGapAuthorityReceipt:
    """Capture current actor authority and the complete candidate lineage.

    This is deliberately stricter than the route-level scope validator.  If
    the reviewed membership authority is not physically present, candidate
    writes fail closed while the formal HTTP route remains locked at 503.
    """

    base = validate_current_scope_claim(
        db,
        request,
        path_client_id=path_client_id,
        authenticated_actor_id=authenticated_actor_id,
        active_sandbox_id=active_sandbox_id,
    )
    scope = request.scope_claim
    try:
        membership = db.fetchone(
            """SELECT membership_status, role, acl_generation
                 FROM organization_memberships
                WHERE actor_id=? AND organization_id=? AND sandbox_id=?""",
            (scope.actor_id, scope.organization_id, scope.sandbox_id),
        )
    except Exception as exc:
        raise DataGapCompensationContractError(
            "ACTOR_AUTHORITY_SCHEMA_UNREADY",
            "current actor membership authority is unavailable",
        ) from exc
    if not membership or str(dict(membership).get("membership_status") or "").strip() != "active":
        raise DataGapCompensationContractError(
            "ACTOR_MEMBERSHIP_UNPROVEN",
            "the actor has no active membership in the current organization and sandbox",
        )
    membership_row = dict(membership)
    actor_role = str(membership_row.get("role") or "").strip()
    if not actor_role:
        raise DataGapCompensationContractError(
            "ACTOR_ROLE_UNPROVEN", "the actor has no current authority role"
        )
    if actor_role not in AUTHORIZED_DATA_GAP_ROLES:
        raise DataGapCompensationContractError(
            "ACTOR_ROLE_FORBIDDEN",
            "the current database role is not permitted to compensate data gaps",
        )
    current_acl_generation = str(membership_row.get("acl_generation") or "").strip()
    if current_acl_generation != scope.acl_generation:
        raise DataGapCompensationContractError(
            "ACL_GENERATION_CHANGED",
            "the actor authority generation changed after the request was issued",
        )

    try:
        grant_rows = db.fetchall(
            """SELECT capability_id, action_id, grant_status, actor_role,
                      acl_generation, request_generation, authority_receipt_id,
                      authority_receipt_version
                 FROM organization_capability_grants
                WHERE actor_id=? AND organization_id=? AND sandbox_id=? AND action_id=?""",
            (scope.actor_id, scope.organization_id, scope.sandbox_id, ACTION_ID),
        )
    except Exception as exc:
        raise DataGapCompensationContractError(
            "ACTION_POLICY_SCHEMA_UNREADY",
            "the reviewed action-level capability authority is unavailable",
        ) from exc
    grants = [dict(row) for row in grant_rows]
    if not grants:
        raise DataGapCompensationContractError(
            "ACTION_POLICY_UNPROVEN",
            "no action-level capability grant proves this compensation request",
        )
    if len(grants) != 1:
        raise DataGapCompensationContractError(
            "ACTION_POLICY_AMBIGUOUS",
            "more than one action-level capability grant matches this actor and scope",
        )
    grant = grants[0]
    if str(grant.get("grant_status") or "").strip() != "active":
        raise DataGapCompensationContractError(
            "ACTION_CAPABILITY_REVOKED",
            "the action-level compensation capability is not active",
        )
    if str(grant.get("capability_id") or "").strip() != CAPABILITY_ID:
        raise DataGapCompensationContractError(
            "CAPABILITY_SCOPE_MISMATCH",
            "the active action grant does not authorize data-gap compensation",
        )
    if str(grant.get("actor_role") or "").strip() != actor_role:
        raise DataGapCompensationContractError(
            "ACTION_POLICY_ROLE_CHANGED",
            "the action grant role no longer matches current membership authority",
        )
    grant_acl_generation = str(grant.get("acl_generation") or "").strip()
    grant_request_generation = grant.get("request_generation")
    if (
        grant_acl_generation != current_acl_generation
        or isinstance(grant_request_generation, bool)
        or not isinstance(grant_request_generation, int)
        or grant_request_generation != scope.request_generation
    ):
        raise DataGapCompensationContractError(
            "ACTION_POLICY_GENERATION_CHANGED",
            "the action grant generation no longer matches the frozen request",
        )
    if (
        str(grant.get("action_id") or "").strip() != ACTION_ID
        or str(grant.get("authority_receipt_id") or "").strip() != scope.authority_receipt_id
        or str(grant.get("authority_receipt_version") or "").strip()
        != scope.authority_receipt_version
    ):
        raise DataGapCompensationContractError(
            "ACTION_POLICY_AUTHORITY_CHANGED",
            "the action grant is bound to another authority receipt or version",
        )
    policy_material = {
        "policy_version": ACTION_POLICY_VERSION,
        "action_id": ACTION_ID,
        "capability_id": CAPABILITY_ID,
        "authority_receipt_id": scope.authority_receipt_id,
        "authority_receipt_version": scope.authority_receipt_version,
        "organization_id": scope.organization_id,
        "sandbox_id": scope.sandbox_id,
        "actor_id": scope.actor_id,
        "actor_role": actor_role,
        "membership_status": "active",
        "grant_status": "active",
        "acl_generation": current_acl_generation,
        "request_generation": scope.request_generation,
    }
    action_policy = FrozenDataGapActionPolicyReceipt(
        policy_receipt_id="dgapr_" + hashlib.sha256(
            json.dumps(policy_material, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        **policy_material,
    )

    placeholders = ",".join("?" for _ in request.candidate_item_ids)
    try:
        rows = db.fetchall(
            f"""SELECT candidate.id AS candidate_item_id,
                       candidate.client_id AS candidate_client_id,
                       candidate.scope_type AS candidate_scope_type,
                       candidate.scope_id AS candidate_scope_id,
                       candidate.data_center_ingest_event_id AS document_id,
                       document.client_id AS document_client_id,
                       document.origin_type AS document_origin_type,
                       document.origin_id AS document_origin_id,
                       document.lifecycle_status AS document_lifecycle_status,
                       document.is_searchable AS document_is_searchable,
                       source.source_id AS source_id,
                       source.raw_reference AS source_raw_reference
                  FROM intelligence_candidate_items AS candidate
                  LEFT JOIN documents AS document
                    ON document.id=candidate.data_center_ingest_event_id
                  LEFT JOIN source_registry AS source
                    ON source.raw_reference=('v2doc_' || document.id)
                 WHERE candidate.id IN ({placeholders})""",
            request.candidate_item_ids,
        )
    except Exception as exc:
        raise DataGapCompensationContractError(
            "CANDIDATE_LINEAGE_SCHEMA_UNREADY",
            "candidate document and source authority is unavailable",
        ) from exc

    grouped: dict[str, list[dict[str, Any]]] = {}
    for raw_row in rows:
        row = dict(raw_row)
        grouped.setdefault(str(row.get("candidate_item_id") or ""), []).append(row)
    bindings = {
        item.candidate_item_id: item.source_id for item in request.candidate_source_bindings
    }
    frozen_candidates: list[FrozenCandidateAuthority] = []
    for candidate_id in request.candidate_item_ids:
        matches = grouped.get(candidate_id, [])
        if len(matches) != 1:
            raise DataGapCompensationContractError(
                "CANDIDATE_LINEAGE_UNPROVEN",
                f"candidate {candidate_id} does not resolve to one authoritative lineage",
            )
        row = matches[0]
        document_id = str(row.get("document_id") or "").strip()
        expected_raw_reference = f"v2doc_{document_id}"
        if (
            str(row.get("candidate_client_id") or "").strip() != scope.client_id
            or str(row.get("candidate_scope_type") or "").strip() != "client"
            or str(row.get("candidate_scope_id") or "").strip() != scope.client_id
            or str(row.get("document_client_id") or "").strip() != scope.client_id
            or str(row.get("document_origin_type") or "").strip() != "intelligence_candidate"
            or str(row.get("document_origin_id") or "").strip() != candidate_id
            or str(row.get("document_lifecycle_status") or "").strip() != "active"
            or int(row.get("document_is_searchable") or 0) != 1
            or str(row.get("source_id") or "").strip() != bindings[candidate_id]
            or str(row.get("source_raw_reference") or "").strip() != expected_raw_reference
        ):
            raise DataGapCompensationContractError(
                "CANDIDATE_LINEAGE_UNPROVEN",
                f"candidate {candidate_id} is not backed by one active searchable document and source",
            )
        frozen_candidates.append(FrozenCandidateAuthority(
            candidate_item_id=candidate_id,
            document_id=document_id,
            document_lifecycle_status="active",
            document_is_searchable=1,
            document_origin_type="intelligence_candidate",
            document_origin_id=candidate_id,
            source_id=bindings[candidate_id],
            source_raw_reference=expected_raw_reference,
        ))

    return FrozenDataGapAuthorityReceipt(
        authority_receipt_id=base.authority_receipt_id,
        authority_receipt_version=base.authority_receipt_version,
        organization_id=base.organization_id,
        sandbox_id=base.sandbox_id,
        client_id=base.client_id,
        project_id=base.project_id,
        actor_id=base.actor_id,
        acl_generation=current_acl_generation,
        knowledge_cutoff=base.knowledge_cutoff,
        membership_status="active",
        actor_role=actor_role,
        action_policy=action_policy,
        sources=base.sources,
        candidates=tuple(frozen_candidates),
    )


_REQUIRED_IDEMPOTENCY_COLUMNS = {
    "key", "sandbox_id", "organization_id", "client_id", "project_id",
    "action", "request_hash", "contract_version", "state", "agent_run_id",
    "result_json", "completed_at",
}
_REQUIRED_EVIDENCE_COLUMNS = {
    "id", "source_registry_id", "source_lifecycle_version", "organization_id",
    "sandbox_id", "acl_generation", "knowledge_cutoff", "content_hash",
    "authority_receipt_id", "authority_receipt_version", "action_policy_receipt_id",
    "action_policy_version", "status",
}
_REQUIRED_ACTION_GRANT_COLUMNS = {
    "actor_id", "organization_id", "sandbox_id", "capability_id", "action_id",
    "grant_status", "actor_role", "acl_generation", "request_generation",
    "authority_receipt_id", "authority_receipt_version",
}


def missing_physical_prerequisites(db: _DbLike) -> tuple[str, ...]:
    """Return missing reviewed-migration prerequisites without mutating schema."""

    missing: list[str] = []
    for table, required in (
        ("idempotency_keys_v25", _REQUIRED_IDEMPOTENCY_COLUMNS),
        ("external_evidence_cards", _REQUIRED_EVIDENCE_COLUMNS),
        ("organization_capability_grants", _REQUIRED_ACTION_GRANT_COLUMNS),
    ):
        try:
            rows = db.fetchall(f"PRAGMA table_info({table})")
            columns = {str(dict(row).get("name") or "") for row in rows}
        except Exception:
            columns = set()
        for column in sorted(required - columns):
            missing.append(f"{table}.{column}")
    return tuple(missing)
