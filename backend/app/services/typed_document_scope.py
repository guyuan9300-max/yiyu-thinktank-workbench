"""Stable document allowlists for typed business scopes.

Text, titles, and client membership are intentionally absent from the scope
contract.  A document is admitted only through a persisted event-line, source
registry project, or task-attachment relation.
"""

from __future__ import annotations

from datetime import date

from app.db import Database
from app.services.document_source_authority import resolve_document_authority


def resolve_typed_document_allowlist(
    db: Database,
    *,
    client_id: str,
    event_line_ids: set[str],
    task_ids: set[str],
    as_of: date,
    viewer_user_id: str = "",
    include_personal: bool = False,
) -> list[str]:
    """Return authorized ``documents.id`` values for one typed scope."""

    if not client_id or (not event_line_ids and not task_ids):
        return []

    client = db.fetchone("SELECT id, sandbox_id FROM clients WHERE id = ?", (client_id,))
    if not client:
        return []
    sandbox_id = str(dict(client).get("sandbox_id") or "").strip()
    if not sandbox_id:
        return []

    # Resolve ownership from persisted typed objects before looking at any
    # document.  Requested identifiers are an intersection, never a grant.
    project_ids = set(event_line_ids)
    organization_ids: set[str] = set()
    if event_line_ids:
        placeholders = ",".join("?" for _ in event_line_ids)
        event_rows = [
            dict(row) for row in db.fetchall(
                "SELECT id, sandbox_id, organization_id, primary_client_id, status "
                f"FROM event_lines WHERE id IN ({placeholders})",
                tuple(sorted(event_line_ids)),
            )
        ]
        if len(event_rows) != len(event_line_ids):
            return []
        for row in event_rows:
            if (
                str(row.get("status") or "").strip() != "active"
                or str(row.get("primary_client_id") or "").strip() != client_id
                or str(row.get("sandbox_id") or "").strip() != sandbox_id
            ):
                return []
            organization_id_value = str(row.get("organization_id") or "").strip()
            if organization_id_value:
                organization_ids.add(organization_id_value)
    if task_ids:
        placeholders = ",".join("?" for _ in task_ids)
        task_rows = [
            dict(row) for row in db.fetchall(
                "SELECT id, client_id, sandbox_id, organization_id, event_line_id "
                f"FROM tasks WHERE id IN ({placeholders})",
                tuple(sorted(task_ids)),
            )
        ]
        if len(task_rows) != len(task_ids):
            return []
        for row in task_rows:
            if (
                str(row.get("client_id") or "").strip() != client_id
                or str(row.get("sandbox_id") or "").strip() != sandbox_id
            ):
                return []
            organization_id_value = str(row.get("organization_id") or "").strip()
            if organization_id_value:
                organization_ids.add(organization_id_value)
            if str(row.get("event_line_id") or "").strip():
                project_ids.add(str(row.get("event_line_id") or "").strip())
    if len(organization_ids) > 1:
        return []
    organization_id = next(iter(organization_ids), "")
    relation_clauses: list[str] = []
    relation_params: list[str] = []
    if event_line_ids:
        placeholders = ",".join("?" for _ in event_line_ids)
        relation_clauses.extend(
            [
                f"(d.source_entity_type = 'event_line' AND d.source_entity_id IN ({placeholders}))",
                f"(vd.source_entity_type = 'event_line' AND vd.source_entity_id IN ({placeholders}))",
                f"EXISTS (SELECT 1 FROM source_registry sr WHERE sr.client_id = d.client_id "
                f"AND sr.project_id IN ({placeholders}) AND sr.status = 'active' "
                "AND sr.raw_reference IN (d.id, d.path, d.original_source_path, vd.id, vd.document_id))",
            ]
        )
        ordered_event_line_ids = sorted(event_line_ids)
        relation_params.extend(ordered_event_line_ids * 3)
    if task_ids:
        placeholders = ",".join("?" for _ in task_ids)
        relation_clauses.append(
            f"EXISTS (SELECT 1 FROM task_attachments ta WHERE ta.task_id IN ({placeholders}) "
            "AND ta.document_id = d.id)"
        )
        relation_params.extend(sorted(task_ids))
    rows = db.fetchall(
        """
        SELECT DISTINCT d.id
        FROM documents d
        LEFT JOIN v2_documents vd
          ON vd.document_id = d.id AND vd.client_id = d.client_id
        WHERE d.client_id = ?
          AND COALESCE(d.is_searchable, 1) = 1
          AND COALESCE(d.lifecycle_status, 'active') = 'active'
          AND date(COALESCE(NULLIF(d.created_at, ''), NULLIF(vd.imported_at, ''))) <= date(?)
          AND (vd.id IS NULL OR NULLIF(vd.imported_at, '') IS NULL OR date(vd.imported_at) <= date(?))
          AND (
        """
        + " OR ".join(relation_clauses)
        + ") ORDER BY d.id",
        tuple([client_id, str(as_of), str(as_of), *relation_params]),
    )
    allowed: list[str] = []
    for row in rows:
        document_id = str(row["id"] or "").strip()
        if not document_id:
            continue
        decision = resolve_document_authority(
            db,
            document_id=document_id,
            client_id=client_id,
            project_ids=project_ids,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            as_of=as_of,
            viewer_user_id=viewer_user_id,
            include_personal=include_personal,
            relation_proven=True,
            require_source=False,
            # The only source-less compatibility is an already persisted
            # event-line/task relation represented by the candidate query.
            allow_legacy_without_source=True,
        )
        if decision.accepted:
            allowed.append(document_id)
    return allowed
