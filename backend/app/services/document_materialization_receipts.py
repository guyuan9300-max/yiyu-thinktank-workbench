"""Durable publication receipts for non-import document materialization.

Managed batch imports have their own two-phase activation ledger.  System
generated documents and the older direct-ingest route do not belong in that
ledger, but they still need a positive server-side proof before any public
reader may consume them.  This module writes that proof only after the source,
all three document projections and a published text derivative agree.

The read authority never calls ``ensure_schema``: missing infrastructure must
fail closed instead of silently mutating a database during a read.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


CONTRACT_VERSION = "document-materialization-v1"
COMMITTED_STATE = "committed"
MATERIALIZATION_KINDS = {"canonical", "direct"}


class DocumentMaterializationError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def ensure_document_materialization_receipt_schema(db: Any) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS document_materialization_receipts (
            receipt_id TEXT PRIMARY KEY,
            contract_version TEXT NOT NULL,
            materialization_kind TEXT NOT NULL,
            operation_id TEXT NOT NULL DEFAULT '',
            organization_id TEXT NOT NULL DEFAULT '',
            sandbox_id TEXT NOT NULL DEFAULT '',
            client_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            v2_document_id TEXT NOT NULL,
            knowledge_document_id TEXT NOT NULL,
            source_registry_id TEXT NOT NULL,
            source_content_hash TEXT NOT NULL,
            source_lifecycle_version INTEGER NOT NULL,
            projection_content_hash TEXT NOT NULL,
            projection_payload_sha256 TEXT NOT NULL DEFAULT '',
            published_path TEXT NOT NULL,
            published_file_sha256 TEXT NOT NULL,
            published_file_size INTEGER NOT NULL,
            managed_path TEXT NOT NULL,
            managed_file_sha256 TEXT NOT NULL DEFAULT '',
            managed_file_size INTEGER NOT NULL,
            state TEXT NOT NULL,
            created_at TEXT NOT NULL,
            committed_at TEXT NOT NULL,
            CHECK(materialization_kind IN ('canonical', 'direct')),
            CHECK(state IN ('committed', 'revoked')),
            UNIQUE(
                client_id, document_id, source_registry_id,
                source_lifecycle_version, projection_content_hash
            ),
            FOREIGN KEY(document_id) REFERENCES documents(id) ON DELETE CASCADE,
            FOREIGN KEY(v2_document_id) REFERENCES v2_documents(id) ON DELETE CASCADE,
            FOREIGN KEY(knowledge_document_id) REFERENCES knowledge_documents(id) ON DELETE CASCADE,
            FOREIGN KEY(source_registry_id) REFERENCES source_registry(source_id) ON DELETE RESTRICT
        )
        """
    )
    existing_columns = {
        str(row["name"])
        for row in db.fetchall("PRAGMA table_info(document_materialization_receipts)")
    }
    if "projection_payload_sha256" not in existing_columns:
        db.execute(
            "ALTER TABLE document_materialization_receipts "
            "ADD COLUMN projection_payload_sha256 TEXT NOT NULL DEFAULT ''"
        )
    if "managed_file_sha256" not in existing_columns:
        db.execute(
            "ALTER TABLE document_materialization_receipts "
            "ADD COLUMN managed_file_sha256 TEXT NOT NULL DEFAULT ''"
        )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_document_materialization_receipt_current
        ON document_materialization_receipts(client_id, document_id, created_at DESC)
        """
    )


def _reject(code: str, message: str) -> None:
    raise DocumentMaterializationError(code, message)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except Exception as exc:
        raise DocumentMaterializationError(
            "materialization_published_file_unreadable",
            "资料正文发布文件不可读取，不能生成入库回执",
        ) from exc
    return digest.hexdigest()


def projection_payload_sha256(db: Any, v2_document_id: str) -> str:
    """Bind a receipt to the actual ordered section/chunk payload.

    Counts and the document-level hash cannot detect a same-count mutation of
    searchable text.  A length-delimited JSON stream keeps the digest stable
    while covering every field that public retrieval can consume.
    """

    digest = hashlib.sha256()
    queries = (
        (
            "section",
            """
            SELECT section_index, title, content, searchable_text, char_count
              FROM v2_sections
             WHERE v2_document_id=?
             ORDER BY section_index ASC, id ASC
            """,
        ),
        (
            "chunk",
            """
            SELECT chunk_index, v2_section_id, section_label, content,
                   searchable_text, char_count
              FROM v2_chunks
             WHERE v2_document_id=?
             ORDER BY chunk_index ASC, id ASC
            """,
        ),
    )
    for row_kind, query in queries:
        for row in db.fetchall(query, (str(v2_document_id or "").strip(),)):
            payload = json.dumps(
                [row_kind, *list(row)],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            digest.update(len(payload).to_bytes(8, "big"))
            digest.update(payload)
    return digest.hexdigest()


def publish_document_materialization_receipt(
    db: Any,
    *,
    materialization_kind: str,
    client_id: str,
    document_id: str,
    v2_document_id: str,
    knowledge_document_id: str,
    source_registry_id: str,
    published_path: Path,
    operation_id: str = "",
    now: str,
) -> dict[str, Any]:
    """Publish the final positive receipt for a non-import document.

    A crash before this final insert leaves projections fail-closed.  Callers
    must not treat a missing receipt as a legacy compatibility signal.
    """

    normalized_kind = str(materialization_kind or "").strip()
    if normalized_kind not in MATERIALIZATION_KINDS:
        _reject("materialization_kind_invalid", "资料生成类型不属于正式入库主线")
    normalized_client_id = str(client_id or "").strip()
    normalized_document_id = str(document_id or "").strip()
    normalized_v2_id = str(v2_document_id or "").strip()
    normalized_knowledge_id = str(knowledge_document_id or "").strip()
    normalized_source_id = str(source_registry_id or "").strip()
    if not all(
        (
            normalized_client_id,
            normalized_document_id,
            normalized_v2_id,
            normalized_knowledge_id,
            normalized_source_id,
        )
    ):
        _reject("materialization_identity_missing", "资料生成回执缺少稳定身份")

    ensure_document_materialization_receipt_schema(db)
    row = db.fetchone(
        """
        SELECT d.organization_id AS document_org,
               d.path AS document_path,
               d.lifecycle_status AS document_status,
               COALESCE(d.is_searchable, 0) AS document_searchable,
               COALESCE(d.content_search_eligible, 0) AS document_eligible,
               vd.organization_id AS v2_org,
               vd.managed_path,
               vd.markdown_path,
               vd.lifecycle_status AS v2_status,
               vd.parse_status,
               COALESCE(vd.is_searchable, 0) AS v2_searchable,
               COALESCE(vd.content_search_eligible, 0) AS v2_eligible,
               COALESCE(vd.content_hash, '') AS projection_hash,
               COALESCE(vd.section_count, 0) AS section_count,
               COALESCE(vd.chunk_count, 0) AS chunk_count,
               kd.lifecycle_status AS knowledge_status,
               kd.vector_status,
               COALESCE(kd.binary_hash, '') AS binary_hash,
               COALESCE(kd.normalized_hash, '') AS normalized_hash,
               COALESCE(kd.import_batch_id, '') AS import_batch_id,
               sr.client_id AS source_client_id,
               COALESCE(sr.org_id, '') AS source_org,
               COALESCE(sr.sandbox_id, '') AS source_sandbox,
               sr.raw_reference,
               sr.status AS source_status,
               COALESCE(sr.content_hash, '') AS source_hash,
               COALESCE(sr.lifecycle_version, 0) AS source_lifecycle_version,
               COALESCE(c.sandbox_id, '') AS client_sandbox
          FROM documents d
          JOIN clients c ON c.id=d.client_id
          JOIN v2_documents vd
            ON vd.document_id=d.id AND vd.client_id=d.client_id
          JOIN knowledge_documents kd
            ON kd.document_id=d.id AND kd.client_id=d.client_id
          JOIN source_registry sr ON sr.source_id=?
         WHERE d.client_id=? AND d.id=? AND vd.id=? AND kd.id=?
        """,
        (
            normalized_source_id,
            normalized_client_id,
            normalized_document_id,
            normalized_v2_id,
            normalized_knowledge_id,
        ),
    )
    if row is None:
        _reject("materialization_projection_missing", "资料生成投影不完整，不能发布回执")

    projection_hash = str(row["projection_hash"] or "").strip()
    if (
        str(row["document_status"] or "") != "active"
        or int(row["document_searchable"] or 0) != 1
        or int(row["document_eligible"] or 0) != 1
        or str(row["v2_status"] or "") != "active"
        or int(row["v2_searchable"] or 0) != 1
        or int(row["v2_eligible"] or 0) != 1
        or str(row["parse_status"] or "") not in {"ready", "partial_ready"}
        or str(row["knowledge_status"] or "") != "current"
        or str(row["vector_status"] or "") != "chunk_indexed"
        or not projection_hash
        or str(row["binary_hash"] or "") != projection_hash
        or str(row["normalized_hash"] or "") != projection_hash
        or str(row["import_batch_id"] or "").strip()
    ):
        _reject("materialization_projection_not_queryable", "资料生成投影尚未达到可查询状态")
    section_count = int(row["section_count"] or 0)
    chunk_count = int(row["chunk_count"] or 0)
    actual_sections = int(
        db.scalar("SELECT COUNT(1) FROM v2_sections WHERE v2_document_id=?", (normalized_v2_id,))
        or 0
    )
    actual_chunks = int(
        db.scalar("SELECT COUNT(1) FROM v2_chunks WHERE v2_document_id=?", (normalized_v2_id,))
        or 0
    )
    if (
        section_count <= 0
        or chunk_count <= 0
        or section_count != actual_sections
        or chunk_count != actual_chunks
    ):
        _reject("materialization_projection_count_mismatch", "资料目录或正文切块数量不一致")

    source_org = str(row["source_org"] or "").strip()
    source_sandbox = str(row["source_sandbox"] or "").strip()
    if (
        str(row["source_client_id"] or "").strip() != normalized_client_id
        or str(row["raw_reference"] or "").strip() != normalized_v2_id
        or str(row["source_status"] or "").strip() != "active"
        or not str(row["source_hash"] or "").strip()
        or str(row["client_sandbox"] or "").strip() != source_sandbox
        or str(row["document_org"] or "").strip() != source_org
        or str(row["v2_org"] or "").strip() != source_org
    ):
        _reject("materialization_source_scope_mismatch", "资料来源与组织、沙箱或投影归属不一致")

    published = Path(published_path)
    managed = Path(str(row["managed_path"] or row["document_path"] or "").strip())
    expected_published = (
        managed
        if normalized_kind == "canonical"
        else Path(str(row["markdown_path"] or "").strip())
    )
    if not str(expected_published) or published != expected_published:
        _reject("materialization_published_path_mismatch", "资料发布文件与正文投影路径不一致")
    if not managed.is_file():
        _reject("materialization_managed_file_missing", "资料主文件不存在，不能发布回执")
    published_digest = _file_sha256(published)
    published_size = published.stat().st_size
    managed_digest = _file_sha256(managed)
    managed_size = managed.stat().st_size
    projection_payload_digest = projection_payload_sha256(db, normalized_v2_id)

    source_lifecycle_version = int(row["source_lifecycle_version"] or 0)
    if source_lifecycle_version <= 0:
        _reject("materialization_source_version_missing", "资料来源版本不完整")
    identity = "\x1f".join(
        (
            CONTRACT_VERSION,
            normalized_client_id,
            normalized_document_id,
            normalized_source_id,
            str(source_lifecycle_version),
            projection_hash,
        )
    )
    receipt_id = f"dmr_{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]}"
    db.execute(
        """
        INSERT INTO document_materialization_receipts(
            receipt_id, contract_version, materialization_kind, operation_id,
            organization_id, sandbox_id, client_id, document_id,
            v2_document_id, knowledge_document_id, source_registry_id,
            source_content_hash, source_lifecycle_version,
            projection_content_hash, projection_payload_sha256,
            published_path, published_file_sha256, published_file_size,
            managed_path, managed_file_sha256, managed_file_size, state,
            created_at, committed_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(
            client_id, document_id, source_registry_id,
            source_lifecycle_version, projection_content_hash
        ) DO UPDATE SET
            operation_id=excluded.operation_id,
            projection_payload_sha256=excluded.projection_payload_sha256,
            published_path=excluded.published_path,
            published_file_sha256=excluded.published_file_sha256,
            published_file_size=excluded.published_file_size,
            managed_path=excluded.managed_path,
            managed_file_sha256=excluded.managed_file_sha256,
            managed_file_size=excluded.managed_file_size,
            state=excluded.state,
            committed_at=excluded.committed_at
        """,
        (
            receipt_id,
            CONTRACT_VERSION,
            normalized_kind,
            str(operation_id or "").strip(),
            source_org,
            source_sandbox,
            normalized_client_id,
            normalized_document_id,
            normalized_v2_id,
            normalized_knowledge_id,
            normalized_source_id,
            str(row["source_hash"] or "").strip(),
            source_lifecycle_version,
            projection_hash,
            projection_payload_digest,
            str(published),
            published_digest,
            published_size,
            str(managed),
            managed_digest,
            managed_size,
            COMMITTED_STATE,
            str(now or "").strip(),
            str(now or "").strip(),
        ),
    )
    return {
        "receiptId": receipt_id,
        "contractVersion": CONTRACT_VERSION,
        "materializationKind": normalized_kind,
        "clientId": normalized_client_id,
        "documentId": normalized_document_id,
        "v2DocumentId": normalized_v2_id,
        "knowledgeDocumentId": normalized_knowledge_id,
        "sourceRegistryId": normalized_source_id,
        "projectionContentHash": projection_hash,
        "projectionPayloadSha256": projection_payload_digest,
        "state": COMMITTED_STATE,
    }


def published_file_matches_receipt(receipt: Any) -> bool:
    """Cheap exact validation for the published text derivative.

    The derivative is the file from which the searchable projection was
    published.  The potentially large raw attachment is checked for path,
    existence and size separately by the read authority.
    """

    try:
        published = Path(str(receipt["published_path"] or ""))
        managed = Path(str(receipt["managed_path"] or ""))
        if not published.is_file() or not managed.is_file():
            return False
        if published.stat().st_size != int(receipt["published_file_size"] or -1):
            return False
        if managed.stat().st_size != int(receipt["managed_file_size"] or -1):
            return False
        if _file_sha256(published) != str(receipt["published_file_sha256"] or ""):
            return False
        return _file_sha256(managed) == str(receipt["managed_file_sha256"] or "")
    except Exception:
        return False
