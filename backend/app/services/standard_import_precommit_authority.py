"""Final, non-optional authority proof for every ordinary import worker.

The certified laboratory adds a stronger signed corpus receipt, but ordinary
imports must still re-prove their frozen server-side job, scope, ownership and
staged bytes inside the final activation transaction.  This module is the
shared lower bound: certification may add checks; it may never replace or
silently disable these checks.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise RuntimeError("standard_import_staged_file_unreadable") from exc
    return digest.hexdigest()


def require_standard_import_precommit_authority(
    conn: Any,
    *,
    job_id: str,
    import_id: str,
    client_id: str,
    document_id: str,
    sandbox_id: str,
    organization_id: str,
    payload: Mapping[str, object],
    staged_path: str,
    prepared_raw_file_hash: str,
) -> None:
    """Re-prove the immutable intake envelope immediately before activation."""

    identity = tuple(
        str(value or "").strip()
        for value in (job_id, import_id, client_id, document_id, sandbox_id, staged_path)
    )
    if any(not value for value in identity):
        raise RuntimeError("standard_import_precommit_identity_missing")
    normalized_job, normalized_import, normalized_client, normalized_document, normalized_sandbox, normalized_path = identity
    normalized_org = str(organization_id or "").strip()

    row = conn.execute(
        """
        SELECT j.client_id AS job_client_id, j.sandbox_id AS job_sandbox_id,
               j.job_type, j.status AS job_status, j.payload_json,
               i.client_id AS import_client_id, i.status AS import_status,
               c.sandbox_id AS client_sandbox_id,
               COALESCE(s.organization_id, '') AS sandbox_organization_id,
               s.status AS sandbox_status,
               o.client_id AS ownership_client_id, o.state AS ownership_state,
               o.staged_path, o.content_hash,
               d.client_id AS document_client_id, d.path AS document_path,
               d.lifecycle_status AS document_lifecycle_status
          FROM knowledge_jobs j
          JOIN imports i ON i.id=?
          JOIN clients c ON c.id=?
          JOIN sandboxes s ON s.id=c.sandbox_id
          JOIN import_document_ownership o
            ON o.import_id=i.id AND o.document_id=?
          JOIN documents d ON d.id=o.document_id AND d.client_id=o.client_id
         WHERE j.id=?
        """,
        (normalized_import, normalized_client, normalized_document, normalized_job),
    ).fetchone()
    if row is None:
        raise RuntimeError("standard_import_precommit_receipt_missing")
    if (
        str(row["job_client_id"] or "") != normalized_client
        or str(row["import_client_id"] or "") != normalized_client
        or str(row["ownership_client_id"] or "") != normalized_client
        or str(row["document_client_id"] or "") != normalized_client
        or str(row["job_sandbox_id"] or "") != normalized_sandbox
        or str(row["client_sandbox_id"] or "") != normalized_sandbox
        or str(row["sandbox_organization_id"] or "") != normalized_org
        or str(row["sandbox_status"] or "") != "active"
    ):
        raise RuntimeError("standard_import_precommit_scope_changed")
    if (
        str(row["job_type"] or "") != "ingest_import"
        or str(row["job_status"] or "") != "running"
        or str(row["import_status"] or "") != "processing"
        or str(row["ownership_state"] or "") != "claimed"
        or str(row["document_lifecycle_status"] or "") != "preparing"
    ):
        raise RuntimeError("standard_import_precommit_state_changed")
    if (
        str(row["staged_path"] or "") != normalized_path
        or str(row["document_path"] or "") != normalized_path
    ):
        raise RuntimeError("standard_import_precommit_staged_path_changed")

    try:
        stored_payload = json.loads(str(row["payload_json"] or "{}"))
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("standard_import_precommit_payload_invalid") from exc
    if not isinstance(stored_payload, dict) or stored_payload != dict(payload):
        raise RuntimeError("standard_import_precommit_payload_changed")
    if str(stored_payload.get("importId") or "") != normalized_import:
        raise RuntimeError("standard_import_precommit_import_changed")
    documents = stored_payload.get("documents")
    matches = [
        item
        for item in documents if isinstance(item, dict)
        and str(item.get("documentId") or "") == normalized_document
        and str(item.get("sourcePath") or "") == normalized_path
    ] if isinstance(documents, list) else []
    if len(matches) != 1:
        raise RuntimeError("standard_import_precommit_document_claim_changed")

    frozen_hash = str(row["content_hash"] or "").strip().lower()
    prepared_hash = str(prepared_raw_file_hash or "").strip().lower()
    actual_hash = _sha256(Path(normalized_path)).lower()
    if not frozen_hash or actual_hash != frozen_hash or prepared_hash != frozen_hash:
        raise RuntimeError("standard_import_precommit_staged_hash_changed")


__all__ = ["require_standard_import_precommit_authority"]
