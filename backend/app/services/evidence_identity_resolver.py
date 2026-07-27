"""Canonical read-only resolver for published evidence identity.

Legacy retrieval objects have historically overloaded a field named
``knowledge_document_id`` with more than one entity type.  This module never
uses that field.  A real ``v2_chunks.id`` is the sole anchor; database
relationships plus the shared active/queryable gate yield the four stable id
slots consumed by every clickable citation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from app.services.active_queryable_authority import (
    ActiveQueryableError,
    require_active_queryable_document,
)


class EvidenceIdentityResolutionError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class EvidenceIdentity:
    document_id: str
    knowledge_document_id: str
    v2_document_id: str
    chunk_id: str


def _active_queryable_actor_scope(actor_scope: Any, *, client_id: str) -> dict[str, str]:
    """Adapt a frozen data-center context to the lifecycle authority contract.

    ``DataCenterAccessContext`` deliberately calls the authenticated principal
    ``viewer_user_id`` while the lifecycle gate calls it ``actor_id``.  Passing
    either object through directly silently drops the identity and turns a
    valid read into ``missing_scope``.  The adapter is server-side only and
    never reads an actor id from an evidence/search payload.
    """

    def _value(*names: str) -> str:
        for name in names:
            if isinstance(actor_scope, Mapping):
                value = actor_scope.get(name)
            else:
                value = getattr(actor_scope, name, None)
            normalized = str(value or "").strip()
            if normalized:
                return normalized
        return ""

    sandbox_id = _value("sandbox_id", "sandboxId")
    return {
        "actor_id": _value("actor_id", "actorId", "viewer_user_id", "viewerUserId")
        or "server:data-center-read",
        "organization_id": _value("organization_id", "organizationId"),
        "sandbox_id": sandbox_id,
        "client_id": str(client_id or "").strip(),
    }


def resolve_active_evidence_identity(
    db: Any,
    *,
    client_id: str,
    actor_scope: Any,
    chunk_id: str | None,
) -> EvidenceIdentity:
    """Resolve one active/queryable evidence chunk without prefix guessing."""

    normalized_chunk_id = str(chunk_id or "").strip()
    normalized_client_id = str(client_id or "").strip()
    if not normalized_chunk_id or not normalized_client_id:
        raise EvidenceIdentityResolutionError("evidence_identity_anchor_missing")
    rows = db.fetchall(
        """
        SELECT chunk.id AS chunk_id,
               v2.id AS v2_document_id,
               document.id AS document_id
          FROM v2_chunks chunk
          JOIN v2_documents v2 ON v2.id=chunk.v2_document_id
          JOIN documents document
            ON document.id=v2.document_id AND document.client_id=v2.client_id
         WHERE chunk.id=? AND v2.client_id=?
        """,
        (normalized_chunk_id, normalized_client_id),
    )
    if len(rows) != 1:
        raise EvidenceIdentityResolutionError("evidence_identity_chain_ambiguous")
    row = rows[0]
    document_id = str(row["document_id"] or "").strip()
    v2_document_id = str(row["v2_document_id"] or "").strip()
    try:
        authority = require_active_queryable_document(
            db,
            actor_scope=_active_queryable_actor_scope(
                actor_scope,
                client_id=normalized_client_id,
            ),
            client_id=normalized_client_id,
            document_id=document_id,
            # Identity publication is also used by exact lexical fallback.
            # Vector readiness is a retrieval-strategy capability, not part of
            # the document/chunk lineage identity.  DQA purpose gates perform
            # their own semantic requirement where that purpose needs it.
            require_semantic=False,
            require_files_published=True,
        )
    except ActiveQueryableError as exc:
        raise EvidenceIdentityResolutionError(exc.code) from exc
    if authority.v2_document_id != v2_document_id:
        raise EvidenceIdentityResolutionError("evidence_identity_v2_mismatch")
    identity = EvidenceIdentity(
        document_id=document_id,
        knowledge_document_id=authority.knowledge_document_id,
        v2_document_id=v2_document_id,
        chunk_id=normalized_chunk_id,
    )
    values = tuple(identity.__dict__.values())
    if any(not value for value in values) or len(set(values)) != 4:
        raise EvidenceIdentityResolutionError("evidence_identity_slot_collision")
    return identity
