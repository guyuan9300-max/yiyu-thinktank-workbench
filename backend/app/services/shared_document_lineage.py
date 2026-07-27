"""Shared-report eligibility for document-derived event-line activities.

``event_line_activities`` is only a projection.  A document activity is trusted
for shared output only while its stable source-registry lineage and the current
document records still agree on one explicit public workspace scope.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Iterable

from app.db import Database
from app.services.judgment_projection_authority import (
    current_judgment_projection_predicate,
)


@dataclass(frozen=True)
class SharedDocumentLineage:
    source_registry_id: str
    v2_document_id: str
    document_id: str
    client_id: str
    sandbox_id: str
    organization_id: str
    viewer_user_id: str


_SELECT_SHARED_LINEAGE = f"""
    SELECT
        sr.source_id AS source_registry_id,
        vd.id AS v2_document_id,
        d.id AS document_id,
        c.id AS client_id,
        s.id AS sandbox_id,
        COALESCE(s.organization_id, '') AS organization_id,
        vd.owner_user_id AS viewer_user_id
    FROM source_registry sr
    JOIN v2_documents vd
      ON vd.id = sr.raw_reference
    JOIN documents d
      ON d.id = vd.document_id
     AND d.client_id = vd.client_id
    JOIN clients c
      ON c.id = vd.client_id
     AND c.id = sr.client_id
    JOIN sandboxes s
      ON s.id = c.sandbox_id
    WHERE sr.status = 'active'
      AND s.status = 'active'
      AND sr.client_id = ?
      AND sr.sandbox_id = ?
      AND sr.org_id = ?
      AND c.sandbox_id = ?
      AND COALESCE(s.organization_id, '') = ?
      AND vd.organization_id = ?
      AND d.organization_id = ?
      AND sr.visibility_scope = 'project_public'
      AND vd.visibility_scope = 'project_public'
      AND d.visibility_scope = 'project_public'
      AND vd.content_domain = 'work'
      AND d.content_domain = 'work'
      AND vd.lifecycle_status = 'active'
      AND d.lifecycle_status = 'active'
      AND vd.is_searchable = 1
      AND d.is_searchable = 1
      AND {current_judgment_projection_predicate("vd")}
      AND (
            (s.kind = 'local' AND COALESCE(s.organization_id, '') = '')
         OR (s.kind = 'organization' AND COALESCE(s.organization_id, '') != '')
      )
      AND COALESCE(sr.user_id, '') != ''
      AND sr.user_id = sr.source_owner
      AND vd.owner_user_id = sr.user_id
      AND d.owner_user_id = sr.user_id
"""


def _scope_params(
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
) -> tuple[str, ...] | None:
    client = str(client_id or "").strip()
    sandbox = str(sandbox_id or "").strip()
    organization = str(organization_id or "").strip()
    # A local workspace intentionally has no organization id.  Its non-empty
    # sandbox is the tenant boundary; the shared-lineage query below still
    # requires every physical layer to agree on the same empty organization.
    if not client or not sandbox:
        return None
    return (
        client,
        sandbox,
        organization,
        sandbox,
        organization,
        organization,
        organization,
    )


def _to_lineage(row: sqlite3.Row | None) -> SharedDocumentLineage | None:
    if row is None:
        return None
    return SharedDocumentLineage(
        source_registry_id=str(row["source_registry_id"]),
        v2_document_id=str(row["v2_document_id"]),
        document_id=str(row["document_id"]),
        client_id=str(row["client_id"]),
        sandbox_id=str(row["sandbox_id"]),
        organization_id=str(row["organization_id"]),
        viewer_user_id=str(row["viewer_user_id"]),
    )


def resolve_shared_document_lineage_for_fanout(
    db: Database,
    *,
    client_id: str,
    v2_document_id: str,
    document_id: str,
    viewer_user_id: str,
    raise_on_error: bool = False,
) -> SharedDocumentLineage | None:
    """Resolve the current public lineage before creating a shared projection.

    The caller only knows the client/document ids.  Workspace scope is derived
    from the client, then every lineage layer must agree exactly.  Missing
    source-registry or legacy scope therefore fails closed.
    """
    client = str(client_id or "").strip()
    v2_document = str(v2_document_id or "").strip()
    document = str(document_id or "").strip()
    viewer = str(viewer_user_id or "").strip()
    if not client or not v2_document or not document or not viewer:
        return None
    try:
        scope_row = db.fetchone(
            """
            SELECT c.sandbox_id, s.organization_id, s.kind
            FROM clients c
            JOIN sandboxes s ON s.id = c.sandbox_id
            WHERE c.id = ?
              AND COALESCE(c.sandbox_id, '') != ''
              AND s.status = 'active'
              AND (
                    (s.kind = 'local' AND COALESCE(s.organization_id, '') = '')
                 OR (s.kind = 'organization' AND COALESCE(s.organization_id, '') != '')
              )
            """,
            (client,),
        )
        if scope_row is None:
            return None
        scope_params = _scope_params(
            client_id=client,
            sandbox_id=str(scope_row["sandbox_id"] or ""),
            organization_id=str(scope_row["organization_id"] or ""),
        )
        if scope_params is None:
            return None
        row = db.fetchone(
            _SELECT_SHARED_LINEAGE
            + """
              AND sr.raw_reference = ?
              AND vd.id = ?
              AND d.id = ?
              AND sr.user_id = ?
            ORDER BY sr.updated_at DESC, sr.source_id DESC
            LIMIT 1
            """,
            scope_params + (v2_document, v2_document, document, viewer),
        )
    except sqlite3.DatabaseError:
        if raise_on_error:
            raise
        return None
    return _to_lineage(row)


def eligible_shared_document_source_ids(
    db: Database,
    *,
    source_registry_ids: Iterable[str],
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    raise_on_error: bool = False,
) -> set[str]:
    """Return source ids whose *current* lineage remains shareable.

    Read-only consumers normally fail closed to an empty set. Projection
    rebuilds that would persist lifecycle changes must opt into strict mode so
    a database error rolls the transaction back instead of being mistaken for
    a real authorization revocation.
    """
    source_ids = sorted(
        {
            str(value or "").strip()
            for value in source_registry_ids
            if str(value or "").strip()
        }
    )
    scope_params = _scope_params(
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    if not source_ids or scope_params is None:
        return set()

    eligible: set[str] = set()
    # Keep below SQLite's common 999-variable limit (7 scope params + ids).
    for offset in range(0, len(source_ids), 900):
        batch = source_ids[offset:offset + 900]
        placeholders = ", ".join("?" for _ in batch)
        try:
            rows = db.fetchall(
                _SELECT_SHARED_LINEAGE
                + f" AND sr.source_id IN ({placeholders})",
                scope_params + tuple(batch),
            )
        except sqlite3.DatabaseError:
            if raise_on_error:
                raise
            return set()
        eligible.update(str(row["source_registry_id"]) for row in rows)
    return eligible


def eligible_shared_document_reference_ids(
    db: Database,
    *,
    reference_ids: Iterable[str],
    client_id: str,
    sandbox_id: str,
    organization_id: str,
) -> set[str]:
    """Return every stable document reference whose lineage is shareable.

    Retrieval and derived tables do not consistently expose the same physical
    identifier: callers may hold the source-registry id, the v2 document id, or
    the legacy document id.  Shared outputs may accept any of those identifiers
    only after the *current* source-registry/v2/legacy lineage passes the same
    public workspace gate.
    """
    references = sorted(
        {
            str(value or "").strip()
            for value in reference_ids
            if str(value or "").strip()
        }
    )
    scope_params = _scope_params(
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    if not references or scope_params is None:
        return set()

    eligible: set[str] = set()
    # Seven scope values plus three copies of each candidate stay safely below
    # SQLite's common 999-variable limit.
    for offset in range(0, len(references), 300):
        batch = references[offset:offset + 300]
        placeholders = ", ".join("?" for _ in batch)
        try:
            rows = db.fetchall(
                _SELECT_SHARED_LINEAGE
                + f"""
                  AND (
                       sr.source_id IN ({placeholders})
                    OR vd.id IN ({placeholders})
                    OR d.id IN ({placeholders})
                  )
                """,
                scope_params + tuple(batch) + tuple(batch) + tuple(batch),
            )
        except sqlite3.DatabaseError:
            return set()
        for row in rows:
            eligible.update(
                {
                    str(row["source_registry_id"]),
                    str(row["v2_document_id"]),
                    str(row["document_id"]),
                }
            )
    return eligible
