"""Authorized fact and risk readers for consultation document generation.

``atomic_facts`` and ``risk_signals`` are derived tables, not authority.  A
consultation document may reuse their text only while every derived row can be
traced back to a currently authorized source in the exact client workspace.
Rows without a stable source fail closed; ``client_id`` alone is not lineage.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.db import Database
from app.services.data_center_access import DataCenterAccessContext, build_document_access_where
from app.services.judgment_projection_authority import (
    current_judgment_projection_predicate,
)


_SQLITE_BATCH_SIZE = 300
_PRIVATE_VISIBILITY_SCOPES = ("personal", "private", "self", "user")


def _text(value: object) -> str:
    return str(value or "").strip()


def _table_columns(db: Database, table_name: str) -> set[str]:
    try:
        return {_text(row["name"]) for row in db.fetchall(f"PRAGMA table_info({table_name})")}
    except Exception:
        return set()


def _client_scope_matches(
    db: Database,
    *,
    client_id: str,
    access_context: DataCenterAccessContext,
) -> bool:
    client = _text(client_id)
    sandbox = _text(access_context.sandbox_id)
    viewer = _text(access_context.viewer_user_id)
    if not client or not sandbox or not viewer:
        return False
    try:
        row = db.fetchone(
            """
            SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
            FROM clients c
            JOIN sandboxes s ON s.id = c.sandbox_id
            WHERE c.id = ?
              AND s.status = 'active'
              AND (
                    (s.kind = 'local' AND COALESCE(s.organization_id, '') = '')
                 OR (s.kind = 'organization' AND COALESCE(s.organization_id, '') != '')
              )
            """,
            (client,),
        )
    except Exception:
        return False
    return bool(
        row is not None
        and _text(row["sandbox_id"]) == sandbox
        and _text(row["organization_id"]) == _text(access_context.organization_id)
    )


def _eligible_atomic_source_references(
    db: Database,
    *,
    client_id: str,
    access_context: DataCenterAccessContext,
) -> tuple[set[str], tuple[str, ...]]:
    """Return authorized source references and available lineage columns."""
    columns = _table_columns(db, "atomic_facts")
    lineage_columns = tuple(
        column
        for column in ("source_registry_id", "source_v2_document_id")
        if column in columns
    )
    if not lineage_columns:
        return set(), ()

    expressions = ", ".join(lineage_columns)
    present = " OR ".join(f"COALESCE({column}, '') != ''" for column in lineage_columns)
    try:
        rows = db.fetchall(
            f"""
            SELECT {expressions}
            FROM atomic_facts
            WHERE client_id = ?
              AND status = 'active'
              AND COALESCE(validity_status, 'current') = 'current'
              AND COALESCE(superseded_by_id, '') = ''
              AND ({present})
            """,
            (client_id,),
        )
    except Exception:
        return set(), lineage_columns

    references = {
        _text(row[column])
        for row in rows
        for column in lineage_columns
        if _text(row[column])
    }
    if not references:
        return set(), lineage_columns
    return (
        _eligible_consultation_document_references(
            db,
            reference_ids=references,
            client_id=client_id,
            access_context=access_context,
        ),
        lineage_columns,
    )


def _eligible_consultation_document_references(
    db: Database,
    *,
    reference_ids: set[str],
    client_id: str,
    access_context: DataCenterAccessContext,
) -> set[str]:
    """Resolve source/document ids through the consultation viewer's policy.

    Unlike a globally shared report, an organization consultation may use an
    organization-visible document.  The document must still pass the common
    data-center access rule for the actual viewer, and its source registry row
    must remain active in the exact sandbox and organization.
    """
    if not reference_ids:
        return set()
    access = build_document_access_where("vd", "d", access_context)
    eligible: set[str] = set()
    references = sorted(reference_ids)
    private_placeholders = ", ".join("?" for _ in _PRIVATE_VISIBILITY_SCOPES)
    for offset in range(0, len(references), _SQLITE_BATCH_SIZE):
        batch = references[offset : offset + _SQLITE_BATCH_SIZE]
        placeholders = ", ".join("?" for _ in batch)
        try:
            rows = db.fetchall(
                f"""
                SELECT
                    sr.source_id AS source_registry_id,
                    vd.id AS v2_document_id,
                    d.id AS document_id
                FROM source_registry sr
                JOIN v2_documents vd
                  ON vd.id = sr.raw_reference
                 AND vd.client_id = sr.client_id
                JOIN documents d
                  ON d.id = vd.document_id
                 AND d.client_id = vd.client_id
                WHERE sr.status = 'active'
                  AND sr.client_id = ?
                  AND sr.sandbox_id = ?
                  AND COALESCE(sr.org_id, '') = ?
                  AND LOWER(COALESCE(sr.visibility_scope, '')) NOT IN ({private_placeholders})
                  AND vd.client_id = ?
                  AND COALESCE(vd.lifecycle_status, 'active') = 'active'
                  AND COALESCE(vd.is_searchable, 1) = 1
                  AND COALESCE(d.lifecycle_status, 'active') = 'active'
                  AND COALESCE(d.is_searchable, 1) = 1
                  AND {current_judgment_projection_predicate("vd")}
                  AND {access.sql}
                  AND (
                       sr.source_id IN ({placeholders})
                    OR vd.id IN ({placeholders})
                    OR d.id IN ({placeholders})
                  )
                """,
                (
                    client_id,
                    access_context.sandbox_id,
                    access_context.organization_id,
                    *_PRIVATE_VISIBILITY_SCOPES,
                    client_id,
                    *access.params,
                    *batch,
                    *batch,
                    *batch,
                ),
            )
        except Exception:
            return set()
        for row in rows:
            eligible.update(
                {
                    _text(row["source_registry_id"]),
                    _text(row["v2_document_id"]),
                    _text(row["document_id"]),
                }
            )
    return {value for value in eligible if value}


def _lineage_sql(lineage_columns: Sequence[str], values: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    placeholders = ", ".join("?" for _ in values)
    # If a future schema exposes both stable ids, every populated id must agree
    # with current lineage.  Accepting either one would let conflicting metadata
    # smuggle a row through an otherwise valid source id.
    any_present = " OR ".join(
        f"COALESCE(af.{column}, '') != ''" for column in lineage_columns
    )
    all_eligible = " AND ".join(
        f"(COALESCE(af.{column}, '') = '' OR af.{column} IN ({placeholders}))"
        for column in lineage_columns
    )
    return f"(({any_present}) AND ({all_eligible}))", tuple(values) * len(lineage_columns)


def _atomic_sort_key(row: Any) -> tuple[float, str, str]:
    try:
        confidence = float(row["confidence"] or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    return confidence, _text(row["updated_at"]), _text(row["id"])


def _read_atomic_rows(
    db: Database,
    *,
    client_id: str,
    eligible_references: set[str],
    lineage_columns: Sequence[str],
    keywords: Sequence[str],
    limit: int,
) -> list[object]:
    rows_by_id: dict[str, object] = {}
    keyword_values = tuple(_text(item) for item in keywords if _text(item))
    for offset in range(0, len(eligible_references), _SQLITE_BATCH_SIZE):
        batch = sorted(eligible_references)[offset : offset + _SQLITE_BATCH_SIZE]
        lineage_clause, lineage_params = _lineage_sql(lineage_columns, batch)
        keyword_clause = ""
        keyword_params: tuple[str, ...] = ()
        if keyword_values:
            keyword_clause = " AND (" + " OR ".join(
                "(af.subject_text LIKE ? OR af.attribute LIKE ? OR af.value_text LIKE ?)"
                for _ in keyword_values
            ) + ")"
            keyword_params = tuple(
                value
                for keyword in keyword_values
                for value in (f"%{keyword}%", f"%{keyword}%", f"%{keyword}%")
            )
        try:
            rows = db.fetchall(
                f"""
                SELECT af.*
                FROM atomic_facts af
                WHERE af.client_id = ?
                  AND af.status = 'active'
                  AND LOWER(TRIM(COALESCE(af.verification_status, '')))
                      IN ('verified', 'user_confirmed')
                  AND COALESCE(af.validity_status, 'current') = 'current'
                  AND COALESCE(af.superseded_by_id, '') = ''
                  AND {lineage_clause}
                  {keyword_clause}
                ORDER BY af.confidence DESC, af.updated_at DESC, af.id DESC
                LIMIT ?
                """,
                (client_id, *lineage_params, *keyword_params, limit),
            )
        except Exception:
            return []
        for row in rows:
            rows_by_id[_text(row["id"])] = row
    return sorted(rows_by_id.values(), key=_atomic_sort_key, reverse=True)[:limit]


def read_authorized_consultation_atomic_facts(
    db: Database,
    *,
    client_id: str,
    access_context: DataCenterAccessContext,
    keywords: Sequence[str] = (),
    limit: int = 3,
) -> list[object]:
    """Read document-derived facts that still have current public lineage."""
    safe_limit = max(0, int(limit))
    if safe_limit == 0 or not _client_scope_matches(
        db,
        client_id=client_id,
        access_context=access_context,
    ):
        return []
    eligible, lineage_columns = _eligible_atomic_source_references(
        db,
        client_id=client_id,
        access_context=access_context,
    )
    if not eligible or not lineage_columns:
        return []
    matched = _read_atomic_rows(
        db,
        client_id=client_id,
        eligible_references=eligible,
        lineage_columns=lineage_columns,
        keywords=keywords,
        limit=safe_limit,
    )
    if matched or not keywords:
        return matched
    return _read_atomic_rows(
        db,
        client_id=client_id,
        eligible_references=eligible,
        lineage_columns=lineage_columns,
        keywords=(),
        limit=safe_limit,
    )


def _risk_sort_key(row: Any) -> tuple[str, str, str]:
    return _text(row["captured_at"]), _text(row["updated_at"]), _text(row["id"])


def read_authorized_consultation_risk_signals(
    db: Database,
    *,
    client_id: str,
    access_context: DataCenterAccessContext,
    limit: int = 3,
) -> list[object]:
    """Read risks only when they inherit an authorized atomic-fact lineage.

    Other ``source_type`` values currently have no proven adapter back to an
    authoritative source, so they deliberately fail closed.
    """
    safe_limit = max(0, int(limit))
    if safe_limit == 0 or not _client_scope_matches(
        db,
        client_id=client_id,
        access_context=access_context,
    ):
        return []
    eligible, lineage_columns = _eligible_atomic_source_references(
        db,
        client_id=client_id,
        access_context=access_context,
    )
    if not eligible or not lineage_columns:
        return []

    rows_by_id: dict[str, object] = {}
    eligible_values = sorted(eligible)
    for offset in range(0, len(eligible_values), _SQLITE_BATCH_SIZE):
        batch = eligible_values[offset : offset + _SQLITE_BATCH_SIZE]
        lineage_clause, lineage_params = _lineage_sql(lineage_columns, batch)
        try:
            rows = db.fetchall(
                f"""
                SELECT rs.*
                FROM risk_signals rs
                JOIN atomic_facts af
                  ON af.id = rs.source_id
                 AND af.client_id = rs.client_id
                WHERE rs.client_id = ?
                  AND rs.status = 'active'
                  AND LOWER(TRIM(rs.source_type)) = 'atomic_fact'
                  AND af.status = 'active'
                  AND LOWER(TRIM(COALESCE(af.verification_status, '')))
                      IN ('verified', 'user_confirmed')
                  AND COALESCE(af.validity_status, 'current') = 'current'
                  AND COALESCE(af.superseded_by_id, '') = ''
                  AND {lineage_clause}
                ORDER BY rs.captured_at DESC, rs.updated_at DESC, rs.id DESC
                LIMIT ?
                """,
                (client_id, *lineage_params, safe_limit),
            )
        except Exception:
            return []
        for row in rows:
            rows_by_id[_text(row["id"])] = row
    return sorted(rows_by_id.values(), key=_risk_sort_key, reverse=True)[:safe_limit]
