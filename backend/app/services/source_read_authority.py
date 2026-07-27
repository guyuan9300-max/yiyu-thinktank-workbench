"""Canonical source selection shared by every document read receipt.

Lifecycle commands intentionally see every active historical row so revoke and
restore can converge them all.  Readers instead need one deterministic receipt
per identical source slot.  Keeping that distinction here prevents each
feature from inventing its own duplicate-source policy.
"""

from __future__ import annotations

from typing import Any, Iterable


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


def _source_sort_key(
    row: dict[str, Any],
    target: Any,
    preferred_source_ids: frozenset[str],
) -> tuple[int, int, str, str]:
    source_id = str(row.get("source_id") or getattr(target, "source_id", "") or "").strip()
    return (
        0 if source_id in preferred_source_ids else 1,
        -int(row.get("lifecycle_version") or getattr(target, "lifecycle_version", 0) or 0),
        str(row.get("capture_time") or "").strip(),
        source_id,
    )


def _is_derived_document_source(row: dict[str, Any]) -> bool:
    return (
        str(row.get("source_type") or "").strip() == "client_internal_doc"
        or str(row.get("source_role") or "").strip() == "client_internal"
        or str(row.get("source_channel") or "").strip() == "smart_file_import"
    )


def _is_file_document_source(row: dict[str, Any]) -> bool:
    if _is_derived_document_source(row):
        return False
    return (
        str(row.get("source_role") or "").strip() == "file"
        or str(row.get("source_type") or "").strip()
        in {"file_import", "link_material_import", "client_official_doc"}
        or str(row.get("source_channel") or "").strip()
        in {"local_workspace", "object_storage", "cloud_workspace"}
    )


def _is_canonical_judgment_source(row: dict[str, Any]) -> bool:
    return (
        str(row.get("source_type") or "").strip() == "ai_inference"
        and str(row.get("source_channel") or "").strip() == "canonical_judgment_doc"
        and str(row.get("source_role") or "").strip() == "generated"
    )


def _is_primary_document_source(row: dict[str, Any]) -> bool:
    return not _is_derived_document_source(row) and (
        _is_file_document_source(row) or _is_canonical_judgment_source(row)
    )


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
    items: list[tuple[Any, dict[str, Any]]], meta: dict[str, Any]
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
            (target, row) for target, row in items if _is_primary_document_source(row)
        ]
    file_items = [
        (target, row) for target, row in items if _is_file_document_source(row)
    ]
    if file_items:
        return file_items
    return [(target, row) for target, row in items if _is_primary_document_source(row)]


def _collapse_exact_source_targets(
    items: list[tuple[Any, dict[str, Any]]],
    *,
    preferred_source_ids: frozenset[str],
) -> list[Any]:
    best_by_key: dict[tuple[str, ...], Any] = {}
    best_sort_by_key: dict[tuple[str, ...], tuple[int, int, str, str]] = {}
    for target, row in items:
        key = _source_identity_key(row)
        sort_key = _source_sort_key(row, target, preferred_source_ids)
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


def canonicalize_source_targets(
    db: Any,
    targets: Iterable[Any],
    *,
    preferred_source_ids: Iterable[str] = (),
) -> list[Any]:
    preferred_ids = frozenset(
        str(source_id or "").strip()
        for source_id in preferred_source_ids
        if str(source_id or "").strip()
    )
    ordered_targets = list(targets)
    source_ids = [
        str(getattr(target, "source_id", "") or "").strip()
        for target in ordered_targets
        if str(getattr(target, "source_id", "") or "").strip()
    ]
    # A fully compensated import keeps its source tombstone for audit, but that
    # failed attempt is not an authoritative version in the readable family.
    # Never trust ``source_registry_id`` alone here: a malformed/unrelated
    # attempt could otherwise hide a genuinely revoked source.  Exclusion is
    # allowed only when the immutable attempt, ownership ledger, scope, source
    # fingerprint and closed projections all describe the same compensation.
    if source_ids:
        placeholders = ",".join("?" for _ in source_ids)
        try:
            compensated_rows = db.fetchall(
                f"""
                SELECT DISTINCT a.source_registry_id
                  FROM import_activation_attempts a
                  JOIN import_document_ownership o
                    ON o.import_id=a.import_id
                   AND o.document_id=a.document_id
                   AND o.client_id=a.client_id
                   AND o.state='compensated'
                  JOIN source_registry sr
                    ON sr.source_id=a.source_registry_id
                   AND sr.client_id=a.client_id
                   AND sr.org_id=a.organization_id
                   AND sr.sandbox_id=a.sandbox_id
                   AND sr.content_hash=a.source_content_hash
                   AND sr.status!='active'
                   AND (
                        sr.raw_reference=a.v2_document_id
                        OR (
                            COALESCE(a.v2_document_id, '')=''
                            AND sr.raw_reference=('v2doc_' || a.document_id)
                        )
                   )
                  LEFT JOIN documents d ON d.id=a.document_id
                  LEFT JOIN v2_documents vd ON vd.id=a.v2_document_id
                  LEFT JOIN knowledge_documents kd ON kd.id=a.knowledge_document_id
                 WHERE a.source_registry_id IN ({placeholders})
                   AND a.state='compensated'
                   AND COALESCE(a.compensated_at, '')!=''
                   AND (
                        d.id IS NULL
                        OR (
                            d.client_id=a.client_id
                            AND COALESCE(d.lifecycle_status, '')!='active'
                            AND COALESCE(d.is_searchable, 0)=0
                        )
                   )
                   AND (
                        vd.id IS NULL
                        OR (
                            vd.document_id=a.document_id
                            AND vd.client_id=a.client_id
                            AND COALESCE(vd.lifecycle_status, '') NOT IN ('active', 'preparing')
                            AND COALESCE(vd.is_searchable, 0)=0
                        )
                   )
                   AND (
                        kd.id IS NULL
                        OR (
                            kd.document_id=a.document_id
                            AND kd.client_id=a.client_id
                            AND COALESCE(kd.lifecycle_status, '') NOT IN ('current', 'preparing')
                            AND COALESCE(kd.vector_status, '')!='chunk_indexed'
                        )
                   )
                """,
                tuple(source_ids),
            )
        except Exception:
            compensated_rows = []
        compensated_source_ids = {
            str(row["source_registry_id"] or "").strip()
            for row in compensated_rows
            if str(row["source_registry_id"] or "").strip()
        }
        if compensated_source_ids:
            ordered_targets = [
                target
                for target in ordered_targets
                if str(getattr(target, "source_id", "") or "").strip()
                not in compensated_source_ids
            ]
            source_ids = [
                str(getattr(target, "source_id", "") or "").strip()
                for target in ordered_targets
                if str(getattr(target, "source_id", "") or "").strip()
            ]
    if len(source_ids) <= 1:
        return ordered_targets
    placeholders = ",".join("?" for _ in source_ids)
    try:
        rows = db.fetchall(
            f"""
            SELECT source_id, source_type, source_channel, client_id, project_id,
                   user_id, org_id, sandbox_id, cloud_instance_id, raw_reference,
                   content_hash, version_id, prev_version_id, source_role,
                   lifecycle_version, capture_time
              FROM source_registry
             WHERE source_id IN ({placeholders})
            """,
            tuple(source_ids),
        )
    except Exception:
        return ordered_targets
    row_by_id = {str(row["source_id"] or "").strip(): dict(row) for row in rows}
    raw_references = {
        str(row.get("raw_reference") or "").strip()
        for row in row_by_id.values()
        if str(row.get("raw_reference") or "").strip().startswith("v2doc_")
    }
    v2_meta_by_id: dict[str, dict[str, Any]] = {}
    if raw_references:
        meta_placeholders = ",".join("?" for _ in raw_references)
        try:
            meta_rows = db.fetchall(
                f"""
                SELECT id, canonical_kind, origin_type, source_entity_type,
                       source_entity_id, kind
                  FROM v2_documents
                 WHERE id IN ({meta_placeholders})
                """,
                tuple(sorted(raw_references)),
            )
            v2_meta_by_id = {
                str(row["id"] or "").strip(): dict(row) for row in meta_rows
            }
        except Exception:
            v2_meta_by_id = {}
    passthrough: list[Any] = []
    exact_items: list[tuple[Any, dict[str, Any]]] = []
    v2_items_by_reference: dict[str, list[tuple[Any, dict[str, Any]]]] = {}
    for target in ordered_targets:
        source_id = str(getattr(target, "source_id", "") or "").strip()
        row = row_by_id.get(source_id)
        if not row:
            passthrough.append(target)
            continue
        raw_reference = str(row.get("raw_reference") or "").strip()
        if raw_reference.startswith("v2doc_"):
            v2_items_by_reference.setdefault(raw_reference, []).append((target, row))
        else:
            exact_items.append((target, row))
    selected: list[Any] = []
    selected.extend(
        _collapse_exact_source_targets(
            exact_items,
            preferred_source_ids=preferred_ids,
        )
    )
    for raw_reference, items in v2_items_by_reference.items():
        primary_items = _preferred_v2_source_items(
            items, v2_meta_by_id.get(raw_reference, {})
        )
        selected.extend(
            _collapse_exact_source_targets(
                primary_items or items,
                preferred_source_ids=preferred_ids,
            )
        )
    selected_ids = {
        str(getattr(target, "source_id", "") or "").strip() for target in selected
    }
    return [
        target
        for target in ordered_targets
        if str(getattr(target, "source_id", "") or "").strip() in selected_ids
    ] + passthrough


__all__ = ["canonicalize_source_targets"]
