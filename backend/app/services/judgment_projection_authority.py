"""Shared read-time authority gate for materialized judgment documents.

``judgment_versions`` is the business authority. Every document, chunk,
source receipt, narrative, and vector record derived from it is only a
projection. A projection can remain physically present after the judgment is
invalidated, so consumers must recheck authority at read time.
"""

from __future__ import annotations

import re
from collections.abc import Mapping


_SQL_ALIAS = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def resolve_judgment_projection_identity(
    projection: Mapping[str, object],
    document: Mapping[str, object] | None = None,
) -> tuple[bool, str]:
    """Identify judgment lineage even when a legacy projection wears raw labels."""

    document = document or {}

    def _text(value: object) -> str:
        return str(value or "").strip()

    is_judgment_projection = any(
        (
            _text(projection.get("canonical_kind")) == "judgment_doc",
            _text(projection.get("origin_type")) == "judgment_version",
            _text(projection.get("source_entity_type")) == "judgment_version",
            _text(document.get("canonical_kind")) == "judgment_doc",
            _text(document.get("origin_type")) == "judgment_version",
            _text(document.get("source_entity_type")) == "judgment_version",
        )
    )
    if not is_judgment_projection:
        return False, ""

    judgment_id = _text(projection.get("source_entity_id")) or _text(
        document.get("source_entity_id")
    )
    if not judgment_id and _text(projection.get("origin_type")) == "judgment_version":
        judgment_id = _text(projection.get("origin_id"))
    if not judgment_id and _text(document.get("origin_type")) == "judgment_version":
        judgment_id = _text(document.get("origin_id"))
    return True, judgment_id


def current_judgment_version_predicate(judgment_alias: str = "j") -> str:
    """Return the one shared definition of a currently usable judgment row."""

    if not _SQL_ALIAS.fullmatch(judgment_alias):
        raise ValueError("invalid judgment version SQL alias")
    return f"""
        COALESCE({judgment_alias}.invalidated_by, '') = ''
        AND COALESCE({judgment_alias}.status, 'draft')
            NOT IN ('rejected', 'superseded')
    """


def current_context_pack_predicate(context_alias: str = "cp") -> str:
    """Return the shared definition of a context pack eligible for reuse.

    Context packs do not have a business ``status`` column, but an invalidated
    pack is still historical evidence and must never be silently revived by a
    matching snapshot hash.
    """

    if not _SQL_ALIAS.fullmatch(context_alias):
        raise ValueError("invalid context pack SQL alias")
    return f"COALESCE({context_alias}.invalidated_by, '') = ''"


def current_judgment_projection_predicate(v2_alias: str = "vd") -> str:
    """Return the fail-closed SQL predicate for one ``v2_documents`` alias."""

    if not _SQL_ALIAS.fullmatch(v2_alias):
        raise ValueError("invalid v2 document SQL alias")
    document_alias = f"{v2_alias}_judgment_document"
    projection_marker = f"""
        (
            {v2_alias}.canonical_kind = 'judgment_doc'
            OR {v2_alias}.origin_type = 'judgment_version'
            OR {v2_alias}.source_entity_type = 'judgment_version'
            OR EXISTS (
                SELECT 1
                  FROM documents {document_alias}
                 WHERE {document_alias}.id = {v2_alias}.document_id
                   AND {document_alias}.client_id = {v2_alias}.client_id
                   AND (
                        {document_alias}.canonical_kind = 'judgment_doc'
                        OR {document_alias}.origin_type = 'judgment_version'
                        OR {document_alias}.source_entity_type = 'judgment_version'
                   )
            )
        )
    """
    judgment_id = f"""
        COALESCE(
            NULLIF({v2_alias}.source_entity_id, ''),
            (
                SELECT NULLIF({document_alias}.source_entity_id, '')
                  FROM documents {document_alias}
                 WHERE {document_alias}.id = {v2_alias}.document_id
                   AND {document_alias}.client_id = {v2_alias}.client_id
                 LIMIT 1
            ),
            CASE WHEN {v2_alias}.origin_type = 'judgment_version'
                 THEN NULLIF({v2_alias}.origin_id, '') END,
            (
                SELECT CASE WHEN {document_alias}.origin_type = 'judgment_version'
                            THEN NULLIF({document_alias}.origin_id, '') END
                  FROM documents {document_alias}
                 WHERE {document_alias}.id = {v2_alias}.document_id
                   AND {document_alias}.client_id = {v2_alias}.client_id
                 LIMIT 1
            )
        )
    """
    return f"""
        NOT (
          {projection_marker}
          AND NOT EXISTS (
            SELECT 1 FROM judgment_versions current_judgment
             WHERE current_judgment.id = {judgment_id}
               AND current_judgment.client_id = {v2_alias}.client_id
               AND {current_judgment_version_predicate('current_judgment')}
          )
        )
    """


def current_judgment_document_predicate(document_alias: str = "d") -> str:
    """Reject a document when any of its V2 projections is a stale judgment.

    Some legacy judgment documents were incorrectly labelled as raw files.  A
    caller that only inspects ``documents.canonical_kind`` would therefore
    leak stale generated material into user-facing file lists.  Reuse the V2
    lineage authority here so every document surface makes the same decision.
    Documents without a V2 projection retain their existing compatibility
    behaviour; lifecycle and ordinary workspace visibility remain separate
    gates owned by their respective services.
    """

    if not _SQL_ALIAS.fullmatch(document_alias):
        raise ValueError("invalid document SQL alias")
    v2_alias = f"{document_alias}_judgment_v2"
    return f"""
        NOT EXISTS (
            SELECT 1
              FROM v2_documents {v2_alias}
             WHERE {v2_alias}.document_id = {document_alias}.id
               AND {v2_alias}.client_id = {document_alias}.client_id
               AND NOT ({current_judgment_projection_predicate(v2_alias)})
        )
    """


def current_judgment_source_receipt_predicate(
    source_alias: str = "sr",
) -> str:
    """Reject an active receipt whose referenced judgment is no longer current.

    Source receipts and atomic facts are projections.  Their physical
    ``status='active'`` cannot overrule a later invalidation in
    ``judgment_versions``.  Non-judgment receipts pass unchanged; a receipt
    that points at a judgment V2 document only passes when that document still
    resolves to the current business authority.
    """

    if not _SQL_ALIAS.fullmatch(source_alias):
        raise ValueError("invalid source receipt SQL alias")
    v2_alias = f"{source_alias}_judgment_v2"
    return f"""
        NOT EXISTS (
            SELECT 1
              FROM v2_documents {v2_alias}
             WHERE {v2_alias}.id = {source_alias}.raw_reference
               AND {v2_alias}.client_id = {source_alias}.client_id
               AND NOT ({current_judgment_projection_predicate(v2_alias)})
        )
    """
