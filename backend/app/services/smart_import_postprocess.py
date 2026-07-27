"""Durable, idempotent SmartImport file-identity post-processing.

The SmartImport authority commit and this enrichment step deliberately have
different lifecycles.  A committed import must never be reported as fully
complete when file identity / contract extraction is still pending.  We reuse
``knowledge_jobs`` as the existing durable operation ledger; no new authority
table or schema is introduced.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
from typing import Any

JOB_TYPE = "smart_import_postprocess"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class SmartImportPostprocessResult:
    complete: bool
    status: str
    job_id: str | None
    identified_files: int
    parsed_contracts: int
    file_identities: list[dict[str, Any]]
    contract_structures: list[dict[str, Any]]
    error: str | None = None

    def as_stats(self) -> dict[str, Any]:
        return {
            "r4_file_identities_added": self.identified_files,
            "r4_contracts_parsed": self.parsed_contracts,
            "r4_file_identities": self.file_identities,
            "r4_contract_structures": self.contract_structures,
            "postprocess_status": self.status,
            "postprocess_job_id": self.job_id,
            "postprocess_error": self.error,
        }


def _job_id(*, sandbox_id: str, session_id: str) -> str:
    digest = hashlib.sha256(f"{sandbox_id}:{session_id}".encode("utf-8")).hexdigest()[:24]
    return f"kjob_sipost_{digest}"


def _table_columns(db: Any, table: str) -> set[str]:
    return {str(row["name"]) for row in db.fetchall(f"PRAGMA table_info({table})")}


def _session_documents(db: Any, *, session_id: str, client_id: str) -> list[dict[str, Any]]:
    """Load session documents without assuming optional legacy columns exist."""

    v2_columns = _table_columns(db, "v2_documents")
    document_columns = _table_columns(db, "documents")
    title_parts = []
    if "title" in v2_columns:
        title_parts.append("NULLIF(vd.title, '')")
    if "file_name" in v2_columns:
        title_parts.append("NULLIF(vd.file_name, '')")
    if "title" in document_columns:
        title_parts.append("NULLIF(d.title, '')")
    title_sql = f"COALESCE({', '.join(title_parts)}, '')" if title_parts else "''"

    session_clauses: list[str] = []
    params: list[Any] = [client_id]
    if "import_story_session_id" in document_columns:
        session_clauses.append("d.import_story_session_id = ?")
        params.append(session_id)
    if "import_session_id" in v2_columns:
        session_clauses.append("vd.import_session_id = ?")
        params.append(session_id)
    if not session_clauses:
        return []

    rows = db.fetchall(
        f"""
        SELECT vd.id, vd.client_id, {title_sql} AS title,
               COALESCE(
                   (SELECT vc.content
                      FROM v2_chunks vc
                     WHERE vc.v2_document_id = vd.id
                     ORDER BY vc.chunk_index ASC
                     LIMIT 1),
                   ''
               ) AS content
          FROM v2_documents vd
          JOIN documents d ON d.id = vd.document_id
         WHERE vd.client_id = ?
           AND ({' OR '.join(session_clauses)})
         ORDER BY vd.imported_at ASC, vd.id ASC
        """,
        tuple(params),
    )
    return [dict(row) for row in rows]


def _load_job(db: Any, job_id: str, *, client_id: str, sandbox_id: str) -> dict[str, Any] | None:
    row = db.fetchone(
        """
        SELECT * FROM knowledge_jobs
         WHERE id=? AND client_id=? AND COALESCE(sandbox_id, '')=? AND job_type=?
        """,
        (job_id, client_id, sandbox_id, JOB_TYPE),
    )
    return dict(row) if row else None


def _ensure_job(
    db: Any,
    *,
    job_id: str,
    client_id: str,
    sandbox_id: str,
    session_id: str,
    expected_documents: int,
) -> None:
    now = now_iso()
    payload = json.dumps(
        {
            "sessionId": session_id,
            "expectedDocuments": max(0, int(expected_documents)),
            "operation": "file_identity_and_contract_structure",
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    existing = _load_job(db, job_id, client_id=client_id, sandbox_id=sandbox_id)
    if existing is None:
        db.execute(
            """
            INSERT INTO knowledge_jobs(
                id, client_id, sandbox_id, job_type, status, payload_json,
                total_items, processed_items, last_error, created_at,
                started_at, finished_at, updated_at
            ) VALUES(?, ?, ?, ?, 'queued', ?, ?, 0, NULL, ?, NULL, NULL, ?)
            """,
            (
                job_id,
                client_id,
                sandbox_id,
                JOB_TYPE,
                payload,
                max(0, int(expected_documents)),
                now,
                now,
            ),
        )
        return
    if str(existing.get("status") or "") != "completed":
        db.execute(
            """
            UPDATE knowledge_jobs
               SET status='queued', payload_json=?, total_items=?, updated_at=?
             WHERE id=? AND client_id=? AND COALESCE(sandbox_id, '')=? AND job_type=?
            """,
            (
                payload,
                max(0, int(expected_documents)),
                now,
                job_id,
                client_id,
                sandbox_id,
                JOB_TYPE,
            ),
        )


def _mark_job(
    db: Any,
    *,
    job_id: str,
    client_id: str,
    sandbox_id: str,
    status: str,
    processed_items: int,
    error: str | None = None,
) -> None:
    now = now_iso()
    started_at = now if status == "running" else None
    finished_at = now if status == "completed" else None
    db.execute(
        """
        UPDATE knowledge_jobs
           SET status=?, processed_items=?, last_error=?,
               started_at=COALESCE(started_at, ?), finished_at=?, updated_at=?
         WHERE id=? AND client_id=? AND COALESCE(sandbox_id, '')=? AND job_type=?
        """,
        (
            status,
            max(0, int(processed_items)),
            (error or "")[:500] or None,
            started_at,
            finished_at,
            now,
            job_id,
            client_id,
            sandbox_id,
            JOB_TYPE,
        ),
    )


def _identity_detail(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "file_name": row.get("file_name"),
        "file_type": row.get("file_type"),
        "file_role": row.get("file_role"),
        "project_name": row.get("project_name"),
        "version": row.get("version"),
        "is_authoritative": bool(row.get("is_authoritative")),
        "confidence": row.get("confidence"),
    }


def _contract_detail(row: dict[str, Any], *, file_name: str) -> dict[str, Any]:
    responsibilities = row.get("responsibilities")
    if responsibilities is None:
        raw = row.get("responsibilities_json") or "{}"
        try:
            responsibilities = json.loads(str(raw))
        except (TypeError, ValueError):
            responsibilities = {}
    return {
        "id": row.get("id"),
        "file_name": file_name,
        "party_a": row.get("party_a"),
        "party_b": row.get("party_b"),
        "project_name": row.get("project_name"),
        "amount": row.get("amount"),
        "signed_at": row.get("signed_at"),
        "effective_period": row.get("effective_period"),
        "version": row.get("version"),
        "responsibilities": responsibilities,
    }


def run_smart_import_postprocess(
    db: Any,
    *,
    session_id: str,
    client_id: str,
    sandbox_id: str,
    expected_documents: int,
) -> SmartImportPostprocessResult:
    """Run or replay the durable enrichment operation for one imported session."""

    documents = _session_documents(db, session_id=session_id, client_id=client_id)
    job_id = _job_id(sandbox_id=sandbox_id, session_id=session_id)
    existing_job = _load_job(db, job_id, client_id=client_id, sandbox_id=sandbox_id)
    persisted_expected = 0
    if existing_job:
        try:
            persisted_payload = json.loads(str(existing_job.get("payload_json") or "{}"))
            persisted_expected = int(persisted_payload.get("expectedDocuments") or 0)
        except (TypeError, ValueError, json.JSONDecodeError):
            persisted_expected = 0
    expected_documents = max(
        int(expected_documents or 0),
        persisted_expected,
        len(documents),
    )
    if expected_documents == 0:
        return SmartImportPostprocessResult(
            complete=True,
            status="not_required",
            job_id=None,
            identified_files=0,
            parsed_contracts=0,
            file_identities=[],
            contract_structures=[],
        )

    # Keep the legacy compatibility contract of the old inline post-process:
    # once an import needs identity work, its known identity tables exist even
    # while document projection is still catching up.  This reuses the existing
    # schema bootstrap; it does not introduce a new table or migration.
    from app.services import file_identity_classifier as classifier

    classifier.ensure_file_identity_schema(db)
    _ensure_job(
        db,
        job_id=job_id,
        client_id=client_id,
        sandbox_id=sandbox_id,
        session_id=session_id,
        expected_documents=expected_documents,
    )
    if len(documents) < expected_documents:
        message = f"等待文件解析完成（{len(documents)}/{expected_documents}）"
        _mark_job(
            db,
            job_id=job_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            status="queued",
            processed_items=len(documents),
            error=message,
        )
        return SmartImportPostprocessResult(
            complete=False,
            status="queued",
            job_id=job_id,
            identified_files=0,
            parsed_contracts=0,
            file_identities=[],
            contract_structures=[],
            error=message,
        )

    _mark_job(
        db,
        job_id=job_id,
        client_id=client_id,
        sandbox_id=sandbox_id,
        status="running",
        processed_items=0,
    )
    identities: list[dict[str, Any]] = []
    contracts: list[dict[str, Any]] = []
    processed = 0
    try:
        for document in documents:
            identity_row = db.fetchone(
                """
                SELECT * FROM file_identities
                 WHERE client_id=? AND v2_document_id=?
                 ORDER BY classified_at DESC, id DESC LIMIT 1
                """,
                (client_id, document["id"]),
            )
            if identity_row:
                identity_detail = _identity_detail(dict(identity_row))
            else:
                identity = classifier.classify_file_identity(
                    str(document.get("title") or ""),
                    str(document.get("content") or "")[:3000],
                    use_llm=True,
                )
                identity_id = classifier.record_file_identity(
                    db,
                    identity,
                    client_id=client_id,
                    v2_document_id=str(document["id"]),
                )
                identity_detail = {
                    "id": identity_id,
                    "file_name": identity.file_name,
                    "file_type": identity.file_type,
                    "file_role": identity.file_role,
                    "project_name": identity.project_name,
                    "version": identity.version,
                    "is_authoritative": identity.is_authoritative,
                    "confidence": identity.confidence,
                }
            identities.append(identity_detail)

            if identity_detail.get("file_type") in ("contract", "supplementary_agreement"):
                contract_row = db.fetchone(
                    """
                    SELECT * FROM contract_structures
                     WHERE client_id=? AND file_identity_id=?
                     ORDER BY parsed_at DESC, id DESC LIMIT 1
                    """,
                    (client_id, identity_detail["id"]),
                )
                if contract_row:
                    contract_detail = _contract_detail(
                        dict(contract_row),
                        file_name=str(identity_detail.get("file_name") or ""),
                    )
                else:
                    contract = classifier.parse_contract_structure(
                        str(document.get("title") or ""),
                        str(document.get("content") or "")[:5000],
                        use_llm=True,
                    )
                    if contract is None:
                        raise RuntimeError("合同结构尚未成功解析")
                    contract_id = classifier.record_contract_structure(
                        db,
                        contract,
                        client_id=client_id,
                        file_identity_id=str(identity_detail["id"]),
                    )
                    contract_detail = _contract_detail(
                        {"id": contract_id, **asdict(contract)},
                        file_name=str(identity_detail.get("file_name") or ""),
                    )
                contracts.append(contract_detail)
            processed += 1

        _mark_job(
            db,
            job_id=job_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            status="completed",
            processed_items=processed,
        )
        return SmartImportPostprocessResult(
            complete=True,
            status="completed",
            job_id=job_id,
            identified_files=len(identities),
            parsed_contracts=len(contracts),
            file_identities=identities,
            contract_structures=contracts,
        )
    except Exception as exc:  # noqa: BLE001 - operation must remain retryable
        message = f"{type(exc).__name__}: {str(exc)}"[:500]
        _mark_job(
            db,
            job_id=job_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            status="queued",
            processed_items=processed,
            error=message,
        )
        return SmartImportPostprocessResult(
            complete=False,
            status="queued",
            job_id=job_id,
            identified_files=len(identities),
            parsed_contracts=len(contracts),
            file_identities=identities,
            contract_structures=contracts,
            error=message,
        )
