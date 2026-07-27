"""Resolve one model run's document/source boundary without widening it.

This is deliberately a read-only adapter around the existing schema.  It does
not invent lineage: a selected document must be provably linked to an active
``source_registry`` row inside the active client/project/org/sandbox boundary.
Receipts contain identifiers and decisions only, never document bodies.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from app.services.document_source_authority import resolve_document_authority


class _DbLike(Protocol):
    def fetchone(self, sql: str, params: tuple = ...) -> Any: ...
    def fetchall(self, sql: str, params: tuple = ...) -> Any: ...


class ContextSourceScopeError(ValueError):
    """A deterministic, model-safe scope rejection with a traceable receipt."""

    def __init__(self, message: str, receipt: dict) -> None:
        super().__init__(message)
        self.receipt = receipt


@dataclass
class ResolvedContextSourceScope:
    client_id: str
    organization_id: str
    sandbox_id: str
    project_type: str
    project_id: str
    selection_mode: str
    selected_document_ids: list[str]
    source_ids: list[str]
    document_ids: list[str]
    document_source_ids: dict[str, list[str]] = field(default_factory=dict)
    authority_fingerprints: dict[str, tuple] = field(default_factory=dict)
    receipt: dict = field(default_factory=dict)


_MODE_ALIASES = {
    "automatic": "automatic",
    "auto": "automatic",
    "自动选择": "automatic",
    "preferred": "preferred",
    "prefer_selected": "preferred",
    "优先所选": "preferred",
    "strict": "strict",
    "strict_selected": "strict",
    "严格仅所选": "strict",
}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _unique(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    return list(dict.fromkeys(_text(value) for value in values if _text(value)))


def _columns(db: _DbLike, table: str) -> set[str]:
    try:
        return {_text(dict(row).get("name")) for row in db.fetchall(f"PRAGMA table_info({table})")}
    except Exception:
        return set()


def _base_receipt(
    *, client_id: str, selection_mode: str, selected_document_ids: list[str],
) -> dict:
    return {
        "contract_version": "context-source-scope-v1",
        "scope_resolved": False,
        "client_id": client_id,
        "organization_id": "",
        "sandbox_id": "",
        "project": {"type": "", "id": ""},
        "selection_mode": selection_mode,
        "selected_document_ids": selected_document_ids,
        "resolved_source_ids": [],
        "accepted": [],
        "excluded": [],
        "rejected": [],
    }


def _raise(receipt: dict, reason: str, *, object_id: str = "") -> None:
    item = {"object_id": object_id, "reason": reason}
    receipt["rejected"] = [item]
    raise ContextSourceScopeError(f"取材范围校验失败: {reason}", receipt)


def _source_rows_for_scope(
    db: _DbLike, *, client_id: str, project_id: str,
    organization_id: str, sandbox_id: str,
) -> list[dict]:
    predicates = [
        "client_id = ?", "sandbox_id = ?", "status = 'active'",
    ]
    params: list[str] = [client_id, sandbox_id]
    if organization_id:
        predicates.append("org_id = ?")
        params.append(organization_id)
    if project_id:
        predicates.append("project_id = ?")
        params.append(project_id)
    rows = db.fetchall(
        "SELECT source_id, client_id, project_id, org_id, sandbox_id, raw_reference, status "
        "FROM source_registry WHERE " + " AND ".join(predicates) + " ORDER BY source_id",
        tuple(params),
    )
    return [dict(row) for row in rows]


def _document_row(db: _DbLike, document_id: str) -> dict | None:
    columns = _columns(db, "documents")
    optional = [
        name for name in (
            "path", "original_source_path", "document_family_id", "origin_id",
            "source_entity_id", "lifecycle_status", "is_searchable", "content_domain",
        ) if name in columns
    ]
    selected = ["id", "client_id", "title", "kind", "canonical_kind", "excerpt", "created_at"]
    selected.extend(optional)
    row = db.fetchone(
        f"SELECT {', '.join(selected)} FROM documents WHERE id = ?",
        (document_id,),
    )
    return dict(row) if row else None


def _document_references(document: dict) -> list[str]:
    return list(dict.fromkeys(
        _text(document.get(key))
        for key in (
            "id", "path", "original_source_path", "document_family_id", "origin_id",
            "source_entity_id",
        )
        if _text(document.get(key))
    ))


def _document_scope_rejection(document: dict, *, client_id: str) -> str:
    if _text(document.get("client_id")) != client_id:
        return "document_client_mismatch"
    if "lifecycle_status" in document and _text(document.get("lifecycle_status")) != "active":
        return "document_inactive"
    if "is_searchable" in document and int(document.get("is_searchable") or 0) != 1:
        return "document_not_searchable"
    if "content_domain" in document and _text(document.get("content_domain")) != "work":
        return "document_domain_mismatch"
    return ""


def _document_for_scoped_reference(
    db: _DbLike, reference: str, *, client_id: str,
) -> tuple[str, str]:
    """Resolve one source reference without relying on global row order.

    A legacy raw reference is not globally unique.  Only an active, searchable
    work document owned by the current client may be used, and more than one
    such document is an ambiguity rather than permission to choose arbitrarily.
    """
    if not reference:
        return "", "document_mapping_missing"
    columns = _columns(db, "documents")
    searchable = [
        name for name in (
            "id", "path", "original_source_path", "document_family_id", "origin_id",
            "source_entity_id",
        ) if name in columns
    ]
    if not searchable:
        searchable = ["id"]
    rows = db.fetchall(
        "SELECT id FROM documents WHERE " + " OR ".join(f"{name} = ?" for name in searchable)
        + " ORDER BY id",
        tuple(reference for _ in searchable),
    )
    candidates = [
        document
        for row in rows
        if (document := _document_row(db, _text(dict(row).get("id")))) is not None
    ]
    if not candidates:
        return "", "document_mapping_missing"
    accepted = [
        document for document in candidates
        if not _document_scope_rejection(document, client_id=client_id)
    ]
    if len(accepted) == 1:
        return _text(accepted[0].get("id")), ""
    if len(accepted) > 1:
        return "", "document_mapping_ambiguous"
    reasons = [
        _document_scope_rejection(document, client_id=client_id)
        for document in candidates
    ]
    return "", next((reason for reason in reasons if reason), "document_mapping_missing")


def _validate_project(
    db: _DbLike, *, receipt: dict, project_type: str, project_id: str,
    client_id: str, organization_id: str, sandbox_id: str,
) -> None:
    if not project_type or not project_id:
        _raise(receipt, "project_missing", object_id=project_id)
    if project_type == "event_line":
        row = db.fetchone(
            "SELECT id, sandbox_id, organization_id, primary_client_id, status "
            "FROM event_lines WHERE id = ?",
            (project_id,),
        )
        if not row:
            _raise(receipt, "project_not_found", object_id=project_id)
        project = dict(row)
        if _text(project.get("status")) != "active":
            _raise(receipt, "project_inactive", object_id=project_id)
        if _text(project.get("primary_client_id")) != client_id:
            _raise(receipt, "project_client_mismatch", object_id=project_id)
        if _text(project.get("sandbox_id")) != sandbox_id:
            _raise(receipt, "project_sandbox_mismatch", object_id=project_id)
        if organization_id and _text(project.get("organization_id")) != organization_id:
            _raise(receipt, "project_organization_mismatch", object_id=project_id)
        return
    if project_type == "project_module":
        row = db.fetchone("SELECT id, client_id FROM project_modules WHERE id = ?", (project_id,))
        if not row:
            _raise(receipt, "project_not_found", object_id=project_id)
        if _text(dict(row).get("client_id")) != client_id:
            _raise(receipt, "project_client_mismatch", object_id=project_id)
        return
    _raise(receipt, "project_type_unsupported", object_id=project_type)


def resolve_context_source_scope(
    db: _DbLike, *, client_id: str, raw_scope: dict | None,
) -> ResolvedContextSourceScope:
    """Validate front-end semantics and resolve them to active source IDs."""
    raw_scope = raw_scope or {}
    raw_mode = _text(raw_scope.get("selection_mode") or raw_scope.get("mode") or "automatic")
    selection_mode = _MODE_ALIASES.get(raw_mode)
    selected_document_ids = _unique(
        raw_scope.get("selected_document_ids")
        or raw_scope.get("selectedDocumentIds")
        or raw_scope.get("working_document_ids")
        or raw_scope.get("workingDocumentIds")
    )
    receipt = _base_receipt(
        client_id=client_id,
        selection_mode=selection_mode or raw_mode,
        selected_document_ids=selected_document_ids,
    )
    if not client_id:
        _raise(receipt, "client_missing")
    if not selection_mode:
        _raise(receipt, "selection_mode_unsupported", object_id=raw_mode)

    active_row = db.fetchone("SELECT value FROM settings WHERE key = 'active_sandbox_id'")
    sandbox_id = _text(dict(active_row).get("value")) if active_row else ""
    if not sandbox_id:
        _raise(receipt, "active_sandbox_missing")
    receipt["sandbox_id"] = sandbox_id

    sandbox_row = db.fetchone(
        "SELECT id, kind, status, organization_id, identity_state FROM sandboxes WHERE id = ?",
        (sandbox_id,),
    )
    if not sandbox_row or _text(dict(sandbox_row).get("status")) != "active":
        _raise(receipt, "active_sandbox_invalid", object_id=sandbox_id)
    sandbox = dict(sandbox_row)
    organization_id = _text(sandbox.get("organization_id"))
    receipt["organization_id"] = organization_id
    if _text(sandbox.get("kind")) == "organization":
        if not organization_id:
            _raise(receipt, "organization_missing", object_id=sandbox_id)
        if _text(sandbox.get("identity_state")) != "verified":
            _raise(receipt, "organization_identity_unverified", object_id=sandbox_id)

    client_row = db.fetchone("SELECT id, sandbox_id FROM clients WHERE id = ?", (client_id,))
    if not client_row:
        _raise(receipt, "client_not_found", object_id=client_id)
    if _text(dict(client_row).get("sandbox_id")) != sandbox_id:
        _raise(receipt, "client_sandbox_mismatch", object_id=client_id)

    project_raw = raw_scope.get("project") if isinstance(raw_scope.get("project"), dict) else {}
    project_type = _text(project_raw.get("type") or raw_scope.get("project_type"))
    project_id = _text(project_raw.get("id") or raw_scope.get("project_id"))
    receipt["project"] = {"type": project_type, "id": project_id}
    _validate_project(
        db, receipt=receipt, project_type=project_type, project_id=project_id,
        client_id=client_id, organization_id=organization_id, sandbox_id=sandbox_id,
    )
    if selection_mode == "strict" and not selected_document_ids:
        _raise(receipt, "strict_selection_empty")

    scoped_sources = _source_rows_for_scope(
        db, client_id=client_id, project_id=project_id,
        organization_id=organization_id, sandbox_id=sandbox_id,
    )
    selected_source_ids: list[str] = []
    document_source_ids: dict[str, list[str]] = {}
    authority_fingerprints: dict[str, tuple] = {}
    document_ids: list[str] = []

    for document_id in selected_document_ids:
        document = _document_row(db, document_id)
        if not document:
            _raise(receipt, "document_not_found", object_id=document_id)
        rejection = _document_scope_rejection(document, client_id=client_id)
        if rejection:
            _raise(receipt, rejection, object_id=document_id)

        authority = resolve_document_authority(
            db,
            document_id=document_id,
            client_id=client_id,
            project_ids={project_id},
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            relation_proven=True,
            require_source=True,
        )
        if not authority.accepted:
            _raise(receipt, authority.reason, object_id=document_id)

        references = set(_document_references(document))
        all_rows = [
            dict(row) for row in db.fetchall(
                "SELECT source_id, client_id, project_id, org_id, sandbox_id, raw_reference, status "
                "FROM source_registry WHERE raw_reference IN ("
                + ",".join("?" for _ in references) + ")",
                tuple(references),
            )
        ] if references else []
        matching = [row for row in scoped_sources if _text(row.get("raw_reference")) in references]
        if not matching:
            same_identity = [
                row for row in all_rows
                if _text(row.get("client_id")) == client_id
                and _text(row.get("sandbox_id")) == sandbox_id
                and (not organization_id or _text(row.get("org_id")) == organization_id)
                and _text(row.get("status")) == "active"
            ]
            reason = "project_mismatch" if same_identity else "source_mapping_missing"
            _raise(receipt, reason, object_id=document_id)
        source_ids = list(authority.source_ids)
        selected_source_ids.extend(source_ids)
        document_source_ids[document_id] = source_ids
        authority_fingerprints[document_id] = authority.fingerprint
        document_ids.append(document_id)
        receipt["accepted"].append({"document_id": document_id, "source_ids": source_ids})

    if selection_mode != "strict":
        for source in scoped_sources:
            source_id = _text(source.get("source_id"))
            document_id, rejection = _document_for_scoped_reference(
                db,
                _text(source.get("raw_reference")),
                client_id=client_id,
            )
            if not document_id:
                if rejection == "document_mapping_missing":
                    receipt["excluded"].append({"source_id": source_id, "reason": rejection})
                    continue
                _raise(receipt, rejection, object_id=source_id)
            authority = resolve_document_authority(
                db,
                document_id=document_id,
                client_id=client_id,
                project_ids={project_id},
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                relation_proven=True,
                require_source=True,
            )
            if not authority.accepted:
                _raise(receipt, authority.reason, object_id=document_id)
            if document_id not in document_ids:
                document_ids.append(document_id)
            document_source_ids[document_id] = list(authority.source_ids)
            authority_fingerprints[document_id] = authority.fingerprint

    source_ids = list(dict.fromkeys(
        selected_source_ids if selection_mode == "strict"
        else [_text(row.get("source_id")) for row in scoped_sources]
    ))
    receipt["scope_resolved"] = True
    receipt["resolved_source_ids"] = source_ids
    return ResolvedContextSourceScope(
        client_id=client_id,
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        project_type=project_type,
        project_id=project_id,
        selection_mode=selection_mode,
        selected_document_ids=selected_document_ids,
        source_ids=source_ids,
        document_ids=document_ids,
        document_source_ids=document_source_ids,
        authority_fingerprints=authority_fingerprints,
        receipt=receipt,
    )


def load_model_documents_for_scope(
    db: _DbLike, resolved: ResolvedContextSourceScope,
) -> tuple[list[dict], dict]:
    """Load exactly the resolved model inputs and finalize the source receipt."""
    documents: list[dict] = []
    excluded = list(resolved.receipt.get("excluded") or [])
    receipt = dict(resolved.receipt)
    receipt["excluded"] = excluded

    # Resolution and model loading are separate trust boundaries.  The user may
    # switch workspaces (or an organization may lose verification) while files
    # are being parsed, so the model must validate the *current* authority
    # instead of accepting the earlier receipt as a reusable bearer token.
    active_row = db.fetchone("SELECT value FROM settings WHERE key = 'active_sandbox_id'")
    active_sandbox_id = _text(dict(active_row).get("value")) if active_row else ""
    if active_sandbox_id != resolved.sandbox_id:
        _raise(receipt, "active_sandbox_changed_at_load", object_id=active_sandbox_id)

    sandbox_row = db.fetchone(
        "SELECT id, kind, status, organization_id, identity_state FROM sandboxes WHERE id = ?",
        (resolved.sandbox_id,),
    )
    if not sandbox_row or _text(dict(sandbox_row).get("status")) != "active":
        _raise(receipt, "active_sandbox_invalid_at_load", object_id=resolved.sandbox_id)
    sandbox = dict(sandbox_row)
    if _text(sandbox.get("organization_id")) != resolved.organization_id:
        _raise(receipt, "organization_changed_at_load", object_id=resolved.sandbox_id)
    if (
        _text(sandbox.get("kind")) == "organization"
        and _text(sandbox.get("identity_state")) != "verified"
    ):
        _raise(receipt, "organization_identity_unverified_at_load", object_id=resolved.sandbox_id)

    client_row = db.fetchone("SELECT id, sandbox_id FROM clients WHERE id = ?", (resolved.client_id,))
    if not client_row:
        _raise(receipt, "client_not_found_at_load", object_id=resolved.client_id)
    if _text(dict(client_row).get("sandbox_id")) != resolved.sandbox_id:
        _raise(receipt, "client_sandbox_changed_at_load", object_id=resolved.client_id)

    _validate_project(
        db,
        receipt=receipt,
        project_type=resolved.project_type,
        project_id=resolved.project_id,
        client_id=resolved.client_id,
        organization_id=resolved.organization_id,
        sandbox_id=resolved.sandbox_id,
    )

    current_sources = {
        _text(row.get("source_id")): row
        for row in _source_rows_for_scope(
            db,
            client_id=resolved.client_id,
            project_id=resolved.project_id,
            organization_id=resolved.organization_id,
            sandbox_id=resolved.sandbox_id,
        )
    }
    for document_id in resolved.document_ids:
        document = _document_row(db, document_id)
        if not document:
            excluded.append({"document_id": document_id, "reason": "document_missing_at_load"})
            continue
        rejection = _document_scope_rejection(document, client_id=resolved.client_id)
        if rejection:
            _raise(receipt, f"{rejection}_at_load", object_id=document_id)
        authority = resolve_document_authority(
            db,
            document_id=document_id,
            client_id=resolved.client_id,
            project_ids={resolved.project_id},
            sandbox_id=resolved.sandbox_id,
            organization_id=resolved.organization_id,
            relation_proven=True,
            require_source=True,
        )
        if not authority.accepted:
            if authority.reason.startswith("document_"):
                _raise(receipt, f"{authority.reason}_at_load", object_id=document_id)
            _raise(receipt, "source_mapping_changed_at_load", object_id=document_id)
        if authority.fingerprint != resolved.authority_fingerprints.get(document_id):
            _raise(receipt, "source_mapping_changed_at_load", object_id=document_id)
        references = set(_document_references(document))
        expected_source_ids = list(resolved.document_source_ids.get(document_id) or [])
        source_mapping_is_current = bool(expected_source_ids) and all(
            source_id in current_sources
            and _text(current_sources[source_id].get("raw_reference")) in references
            for source_id in expected_source_ids
        )
        if not source_mapping_is_current:
            _raise(receipt, "source_mapping_changed_at_load", object_id=document_id)
        excerpt = _text(document.get("excerpt"))
        if len(excerpt) <= 80:
            excluded.append({"document_id": document_id, "reason": "model_text_insufficient"})
            continue
        document["_source_ids"] = expected_source_ids
        documents.append(document)

    visible_document_ids = [_text(item.get("id")) for item in documents]
    visible_source_ids = list(dict.fromkeys(
        source_id
        for item in documents
        for source_id in item.get("_source_ids", [])
    ))
    receipt["model_visible_document_ids"] = visible_document_ids
    receipt["model_visible_source_ids"] = visible_source_ids
    if resolved.selection_mode == "strict" and set(visible_document_ids) != set(resolved.selected_document_ids):
        _raise(receipt, "strict_model_input_incomplete")
    return documents, receipt
