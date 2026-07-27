"""Single, read-only authority receipt for document consumers.

This module is the narrow bridge between the shared active/queryable gate and
front-stage consumers such as original-file open, document Q&A and citations.
It deliberately performs no repair and no DDL.  Callers must invoke
``require_document_authority_receipt`` inside one ``BEGIN DEFERRED`` snapshot so
scope, lifecycle, version, evidence and published bytes are adjudicated against
the same database view.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
import base64
import mimetypes
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Mapping
from uuid import uuid4

from app.services.active_queryable_authority import (
    ActiveQueryableError,
    current_source_has_completed_restore_receipt,
    require_active_queryable_document,
)
from app.services.derived_projection_access import (
    CHAT_MESSAGE,
    authorize_derived_projection,
)


DocumentAuthorityPurpose = Literal[
    "original_open",
    "document_edit",
    "document_qa",
    "citation",
    "candidate_generation",
    "semantic_search",
    "external_sync",
]
DocumentRepresentation = Literal["original_bytes", "machine_text", "evidence_chunk"]
PURPOSES = frozenset(
    {
        "original_open",
        "document_edit",
        "document_qa",
        "citation",
        "candidate_generation",
        "semantic_search",
        "external_sync",
    }
)
PURPOSE_REPRESENTATIONS: dict[str, frozenset[str]] = {
    "original_open": frozenset({"original_bytes"}),
    "document_edit": frozenset({"machine_text"}),
    "document_qa": frozenset({"evidence_chunk"}),
    "citation": frozenset({"evidence_chunk"}),
    "candidate_generation": frozenset({"machine_text", "evidence_chunk"}),
    "semantic_search": frozenset({"evidence_chunk"}),
    "external_sync": frozenset({"machine_text"}),
}
EVIDENCE_REQUIRED_REPRESENTATIONS = frozenset({"evidence_chunk"})
MAX_AUTHORIZED_ORIGINAL_BYTES = 50 * 1024 * 1024


class DocumentAuthorityError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class DocumentAuthorityReceipt:
    contract: str
    receiptId: str
    generatedAt: str
    knowledgeCutoff: str
    purpose: str
    decision: str
    reasonCode: str
    scopeKind: str
    organizationId: str | None
    sandboxId: str
    actorId: str
    clientId: str
    documentId: str
    evidenceId: str | None
    answerMessageId: str | None
    citationId: str | None
    v2DocumentId: str
    knowledgeDocumentId: str
    versionFamilyId: str
    versionNumber: int
    predecessorDocumentId: str | None
    predecessorSourceId: str | None
    sourceId: str
    lifecycle: str
    lifecycleVersion: int
    versionState: str
    queryable: bool
    representation: str
    sourceContentSha256: str
    representationSha256: str
    sectionCount: int
    chunkCount: int
    activationAttemptId: str
    activationGeneration: int
    materializationReceiptId: str
    materializationKind: str
    semanticReady: bool
    semanticGeneration: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AuthorizedContent:
    representation: str
    encoding: str
    mediaType: str
    fileName: str
    title: str
    kind: str
    revision: str
    byteLength: int
    sha256: str
    body: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AuthorizedDocumentContent:
    contract: str
    receipt: DocumentAuthorityReceipt
    content: AuthorizedContent

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract": self.contract,
            "receipt": self.receipt.to_dict(),
            "content": self.content.to_dict(),
        }


def _reject(code: str, message: str) -> None:
    raise DocumentAuthorityError(code, message)


def _scope_value(scope: Any, key: str) -> str:
    if isinstance(scope, Mapping):
        return str(scope.get(key) or "").strip()
    return str(getattr(scope, key, "") or "").strip()


def _row_text(row: Any, key: str) -> str:
    try:
        return str(row[key] or "").strip()
    except (KeyError, IndexError, TypeError):
        return ""


def _sha256_regular_file(path_text: str) -> str:
    path = Path(str(path_text or "").strip())
    if not path.is_absolute():
        _reject("authority_file_path_invalid", "资料权威原件路径无效")
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise DocumentAuthorityError(
            "authority_file_missing", "资料权威原件不存在或不可读取"
        ) from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        _reject("authority_file_type_invalid", "资料权威原件不是普通文件")
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise DocumentAuthorityError(
            "authority_file_unreadable", "资料权威原件不可读取"
        ) from exc
    return digest.hexdigest()


def _read_regular_file(path_text: str, *, max_bytes: int | None = None) -> bytes:
    path = Path(str(path_text or "").strip())
    if not path.is_absolute():
        _reject("authority_file_path_invalid", "资料权威原件路径无效")
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise DocumentAuthorityError(
            "authority_file_missing", "资料权威原件不存在或不可读取"
        ) from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        _reject("authority_file_type_invalid", "资料权威原件不是普通文件")
    if max_bytes is not None and metadata.st_size > max_bytes:
        _reject("authority_content_too_large", "资料原件超过授权读取大小上限")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise DocumentAuthorityError(
            "authority_file_unreadable", "资料权威原件不可读取"
        ) from exc


def _representation_bytes(
    db: Any,
    *,
    representation: str,
    authoritative_path: str,
    v2_document_id: str,
    evidence_id: str | None,
    max_original_bytes: int | None = None,
) -> bytes:
    if representation == "original_bytes":
        return _read_regular_file(
            authoritative_path,
            max_bytes=max_original_bytes,
        )
    if representation == "machine_text":
        rows = db.fetchall(
            "SELECT markdown_content FROM v2_documents WHERE id=?",
            (v2_document_id,),
        )
        if len(rows) != 1:
            _reject("authority_machine_text_missing", "当前文档缺少唯一机器正文")
        return str(rows[0]["markdown_content"] or "").encode("utf-8")
    if representation == "evidence_chunk":
        rows = db.fetchall(
            "SELECT content FROM v2_chunks WHERE id=? AND v2_document_id=?",
            (str(evidence_id or "").strip(), v2_document_id),
        )
        if len(rows) != 1:
            _reject("authority_evidence_mismatch", "证据不属于当前文档版本")
        return str(rows[0]["content"] or "").encode("utf-8")
    _reject("authority_representation_invalid", "资料内容表示无效")


def _representation_sha256(
    db: Any,
    *,
    representation: str,
    authoritative_path: str,
    v2_document_id: str,
    evidence_id: str | None,
) -> str:
    return hashlib.sha256(
        _representation_bytes(
            db,
            representation=representation,
            authoritative_path=authoritative_path,
            v2_document_id=v2_document_id,
            evidence_id=evidence_id,
        )
    ).hexdigest()


def _require_exact_evidence(
    db: Any,
    *,
    representation: str,
    evidence_id: str,
    v2_document_id: str,
) -> str | None:
    if representation in EVIDENCE_REQUIRED_REPRESENTATIONS:
        if not evidence_id:
            _reject("authority_evidence_required", "问答或引用缺少真实证据编号")
        rows = db.fetchall(
            "SELECT id FROM v2_chunks WHERE id=? AND v2_document_id=?",
            (evidence_id, v2_document_id),
        )
        if len(rows) != 1:
            _reject("authority_evidence_mismatch", "证据不属于当前文档版本")
        return evidence_id
    if evidence_id:
        _reject("authority_evidence_unexpected", "本次用途不接受额外证据编号")
    return None


def _normalized_citation_text(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).strip()


def _require_citation_binding(
    db: Any,
    *,
    purpose: str,
    client_id: str,
    document_id: str,
    answer_message_id: str,
    citation_id: str,
    evidence_id: str | None,
    v2_document_id: str,
    knowledge_document_id: str,
    source_id: str,
) -> None:
    """Bind a citation to the exact published answer and exact raw chunk.

    The UI citation id is deliberately not treated as a chunk id.  It is only
    meaningful together with the immutable assistant message that published
    it.  The persisted citation excerpt must also resolve to the requested raw
    chunk, and the answer's own source snapshot must still authorize the same
    source.  This closes the former "any chunk from the same document" gap.
    """

    normalized_answer_id = str(answer_message_id or "").strip()
    normalized_citation_id = str(citation_id or "").strip()
    if purpose != "citation":
        if normalized_answer_id or normalized_citation_id:
            _reject(
                "authority_citation_binding_unexpected",
                "本次用途不接受回答或引用绑定编号",
            )
        return
    if not normalized_answer_id or not normalized_citation_id:
        _reject(
            "authority_citation_binding_required",
            "引用打开缺少具体回答或引用编号",
        )
    rows = db.fetchall(
        """
        SELECT message.id, message.role, message.status, message.evidence_json
          FROM chat_messages message
          JOIN chat_threads thread ON thread.id=message.thread_id
         WHERE message.id=? AND thread.client_id=?
        """,
        (normalized_answer_id, client_id),
    )
    if len(rows) != 1:
        _reject("authority_answer_binding_missing", "引用所属回答不存在或不属于当前客户")
    message = rows[0]
    if _row_text(message, "role") != "assistant" or _row_text(message, "status") != "success":
        _reject("authority_answer_binding_invalid", "引用所属回答不是已发布的助手回答")
    authorization = authorize_derived_projection(
        db,
        projection_type=CHAT_MESSAGE,
        projection_id=normalized_answer_id,
        client_id=client_id,
    )
    if not authorization.allowed or source_id not in set(authorization.source_registry_ids):
        _reject("authority_answer_source_mismatch", "回答没有绑定当前资料来源的有效快照")
    try:
        evidence_payload = json.loads(_row_text(message, "evidence_json"))
    except json.JSONDecodeError:
        evidence_payload = None
    if not isinstance(evidence_payload, list):
        _reject("authority_answer_evidence_invalid", "回答的引用清单格式无效")
    matching = [
        item
        for item in evidence_payload
        if isinstance(item, dict)
        and str(item.get("id") or "").strip() == normalized_citation_id
    ]
    if len(matching) != 1:
        _reject("authority_citation_binding_ambiguous", "回答内引用编号不能唯一解析")
    citation = matching[0]
    if (
        str(citation.get("sourceType") or "").strip() != "knowledge_chunk"
        or str(citation.get("documentId") or "").strip() != document_id
        or str(citation.get("knowledgeDocumentId") or "").strip()
        != knowledge_document_id
        or str(citation.get("v2DocumentId") or "").strip() != v2_document_id
        or str(citation.get("chunkId") or "").strip()
        != str(evidence_id or "").strip()
    ):
        _reject("authority_citation_document_mismatch", "回答内引用不属于当前知识版本")
    chunk_rows = db.fetchall(
        """
        SELECT content FROM v2_chunks
         WHERE id=? AND v2_document_id=?
        """,
        (str(evidence_id or "").strip(), v2_document_id),
    )
    if len(chunk_rows) != 1:
        _reject("authority_evidence_mismatch", "证据不属于当前文档版本")
    excerpt = _normalized_citation_text(citation.get("excerpt"))
    chunk_content = _normalized_citation_text(chunk_rows[0]["content"])
    if len(excerpt) < 8 or excerpt not in chunk_content:
        _reject("authority_citation_chunk_mismatch", "回答内引用与真实证据切块不一致")


def _require_distinct_identity_slots(**identities: str | None) -> None:
    """Reject stable ids reused across different semantic type slots."""

    normalized = {
        name: str(value or "").strip()
        for name, value in identities.items()
        if str(value or "").strip()
    }
    if len(set(normalized.values())) != len(normalized):
        _reject("authority_identity_slot_collision", "不同类型的稳定编号发生错槽或复用")


def _require_complete_projection_state(
    db: Any,
    *,
    actor_scope: Any,
    client_id: str,
    v2_document_id: str,
    knowledge_document_id: str,
    semantic_generation: int,
    representation: str,
) -> None:
    """A degraded or partial projection may be inspectable, never fully allowed."""

    rows = db.fetchall(
        """
        SELECT vd.parse_status, vd.markdown_content,
               kd.lifecycle_status, kd.vector_status
          FROM v2_documents vd
          JOIN knowledge_documents kd
            ON kd.document_id=vd.document_id AND kd.client_id=vd.client_id
         WHERE vd.id=? AND vd.client_id=? AND kd.id=?
        """,
        (v2_document_id, client_id, knowledge_document_id),
    )
    if len(rows) != 1 or _row_text(rows[0], "lifecycle_status") != "current":
        _reject("authority_projection_not_complete", "资料投影尚未达到完整可用状态")
    if representation == "original_bytes":
        return
    if (
        _row_text(rows[0], "parse_status") != "ready"
        or not _row_text(rows[0], "markdown_content")
    ):
        _reject("authority_machine_text_not_ready", "资料机器正文尚未完整物化")
    if representation == "machine_text":
        return
    if _row_text(rows[0], "vector_status") != "chunk_indexed":
        _reject("authority_projection_not_complete", "资料证据投影尚未达到完整可用状态")
    semantic_rows = db.fetchall(
        """
        SELECT scope.status AS scope_status, receipt.status AS receipt_status
          FROM vector_projection_scopes scope
          JOIN vector_projection_receipts receipt
            ON receipt.organization_id=scope.organization_id
           AND receipt.sandbox_id=scope.sandbox_id
           AND receipt.client_id=scope.client_id
           AND receipt.generation=scope.active_generation
         WHERE scope.organization_id=? AND scope.sandbox_id=?
           AND scope.client_id=? AND scope.active_generation=?
           AND receipt.v2_document_id=?
        """,
        (
            _scope_value(actor_scope, "organization_id"),
            _scope_value(actor_scope, "sandbox_id"),
            client_id,
            semantic_generation,
            v2_document_id,
        ),
    )
    if len(semantic_rows) != 1 or (
        _row_text(semantic_rows[0], "scope_status") != "ready"
        or _row_text(semantic_rows[0], "receipt_status") != "ready"
    ):
        _reject("authority_semantic_projection_degraded", "语义投影处于降级或非完整状态")


def _require_unique_current_version(
    db: Any,
    *,
    actor_scope: Any,
    client_id: str,
    version_family_id: str,
    document_id: str,
    knowledge_document_id: str,
) -> None:
    rows = db.fetchall(
        """
        SELECT kd.id AS knowledge_document_id, kd.document_id
          FROM knowledge_documents kd
          JOIN documents d ON d.id=kd.document_id AND d.client_id=kd.client_id
          JOIN clients c ON c.id=kd.client_id
          JOIN sandboxes s ON s.id=c.sandbox_id
         WHERE kd.client_id=? AND kd.version_chain_id=?
           AND kd.lifecycle_status='current'
           AND COALESCE(d.organization_id, '')=?
           AND c.sandbox_id=?
           AND COALESCE(s.organization_id, '')=?
        """,
        (
            client_id,
            version_family_id,
            _scope_value(actor_scope, "organization_id"),
            _scope_value(actor_scope, "sandbox_id"),
            _scope_value(actor_scope, "organization_id"),
        ),
    )
    identities = {
        (_row_text(row, "knowledge_document_id"), _row_text(row, "document_id"))
        for row in rows
    }
    if identities != {(knowledge_document_id, document_id)}:
        _reject(
            "authority_version_family_current_ambiguous",
            "同一版本家族没有且仅有一个当前知识版本",
        )


def _require_source_and_predecessor(
    db: Any,
    *,
    actor_scope: Any,
    client_id: str,
    v2_document_id: str,
    knowledge_document_id: str,
    version_family_id: str,
    version_number: int,
    source_versions: Mapping[str, int],
) -> tuple[str, int, str | None, str | None]:
    if len(source_versions) != 1:
        _reject("authority_source_ambiguous", "当前文档没有唯一权威主来源")
    source_id, receipt_lifecycle_version = next(iter(source_versions.items()))
    rows = db.fetchall(
        """
        SELECT source_id, client_id, COALESCE(org_id, '') AS org_id,
               COALESCE(sandbox_id, '') AS sandbox_id, raw_reference,
               status, content_hash, COALESCE(lifecycle_version, 0) AS lifecycle_version,
               COALESCE(prev_version_id, '') AS prev_version_id
          FROM source_registry
         WHERE source_id=?
        """,
        (source_id,),
    )
    if len(rows) != 1:
        _reject("authority_source_ambiguous", "当前文档没有唯一权威主来源")
    source = rows[0]
    lifecycle_version = int(source["lifecycle_version"] or 0)
    if (
        _row_text(source, "client_id") != client_id
        or _row_text(source, "org_id") != _scope_value(actor_scope, "organization_id")
        or _row_text(source, "sandbox_id") != _scope_value(actor_scope, "sandbox_id")
        or _row_text(source, "raw_reference") != v2_document_id
        or _row_text(source, "status") != "active"
        or lifecycle_version <= 0
        or lifecycle_version != int(receipt_lifecycle_version or 0)
        or not _row_text(source, "content_hash")
    ):
        _reject("authority_source_mismatch", "资料来源、范围或生命周期版本不一致")

    predecessor_source_id = _row_text(source, "prev_version_id") or None
    if predecessor_source_id is None:
        if version_number != 1:
            _reject("authority_predecessor_missing", "资料版本链缺少精确前代")
        return source_id, lifecycle_version, None, None

    predecessor_rows = db.fetchall(
        """
        SELECT previous.source_id, previous.client_id,
               COALESCE(previous.org_id, '') AS org_id,
               COALESCE(previous.sandbox_id, '') AS sandbox_id,
               previous.raw_reference, previous.status,
               vd.document_id, kd.id AS knowledge_document_id,
               kd.lifecycle_status AS knowledge_status,
               COALESCE(kd.version_chain_id, '') AS version_chain_id,
               COALESCE(kd.version_number, 0) AS version_number
          FROM source_registry previous
          JOIN v2_documents vd
            ON vd.id=previous.raw_reference AND vd.client_id=previous.client_id
          JOIN knowledge_documents kd
            ON kd.document_id=vd.document_id AND kd.client_id=vd.client_id
         WHERE previous.source_id=?
        """,
        (predecessor_source_id,),
    )
    if len(predecessor_rows) != 1:
        _reject("authority_predecessor_ambiguous", "资料前代来源无法唯一解析")
    predecessor = predecessor_rows[0]
    same_identity_overwrite = (
        _row_text(predecessor, "knowledge_document_id")
        == knowledge_document_id
        and _row_text(predecessor, "document_id")
        == str(v2_document_id).removeprefix("v2doc_")
    )
    if same_identity_overwrite:
        # The smart editor intentionally preserves the public document id.
        # Its prior content version therefore has no second documents/kd row;
        # the immutable predecessor source plus its committed materialization
        # receipt are the historical proof.  Do not relax this for imports or
        # rows without a real prior publication receipt.
        prior_receipts = db.fetchall(
            """
            SELECT receipt_id
              FROM document_materialization_receipts
             WHERE client_id=?
               AND document_id=?
               AND v2_document_id=?
               AND knowledge_document_id=?
               AND source_registry_id=?
               AND state='committed'
            """,
            (
                client_id,
                _row_text(predecessor, "document_id"),
                v2_document_id,
                knowledge_document_id,
                predecessor_source_id,
            ),
        )
        if (
            _row_text(predecessor, "client_id") != client_id
            or _row_text(predecessor, "org_id")
            != _scope_value(actor_scope, "organization_id")
            or _row_text(predecessor, "sandbox_id")
            != _scope_value(actor_scope, "sandbox_id")
            or _row_text(predecessor, "status") != "superseded"
            or _row_text(predecessor, "version_chain_id") != version_family_id
            or int(predecessor["version_number"] or 0) != version_number
            or version_number < 2
            or len(prior_receipts) != 1
        ):
            _reject(
                "authority_predecessor_mismatch",
                "同编号资料的前代来源或物化回执不完整",
            )
        return source_id, lifecycle_version, None, predecessor_source_id
    if (
        _row_text(predecessor, "client_id") != client_id
        or _row_text(predecessor, "org_id") != _scope_value(actor_scope, "organization_id")
        or _row_text(predecessor, "sandbox_id") != _scope_value(actor_scope, "sandbox_id")
        or _row_text(predecessor, "status") == "active"
        or _row_text(predecessor, "knowledge_status") == "current"
        or _row_text(predecessor, "version_chain_id") != version_family_id
        or int(predecessor["version_number"] or 0) != version_number - 1
        or _row_text(predecessor, "knowledge_document_id") == knowledge_document_id
    ):
        _reject("authority_predecessor_mismatch", "资料前代与当前版本家族不一致")
    return (
        source_id,
        lifecycle_version,
        _row_text(predecessor, "document_id"),
        predecessor_source_id,
    )


def _require_publication_receipt(
    db: Any,
    *,
    actor_scope: Any,
    client_id: str,
    document_id: str,
    v2_document_id: str,
    knowledge_document_id: str,
    source_id: str,
    lifecycle_version: int,
    activation_attempt_id: str,
    activation_generation: int,
    materialization_receipt_id: str,
) -> tuple[str, str, str, str, int, str]:
    """Return path, file hash, activation id, materialization id/generation/kind."""

    scope_org = _scope_value(actor_scope, "organization_id")
    scope_sandbox = _scope_value(actor_scope, "sandbox_id")
    if activation_attempt_id:
        rows = db.fetchall(
            """
            SELECT outbox_id, attempt_id, activation_generation, organization_id,
                   sandbox_id, client_id, document_id, v2_document_id,
                   knowledge_document_id, source_registry_id, source_content_hash,
                   source_lifecycle_version, payload_json, state
              FROM document_activation_outbox
             WHERE attempt_id=? AND activation_generation=?
               AND branch='workspace_files_publish'
            """,
            (activation_attempt_id, activation_generation),
        )
        if len(rows) != 1:
            _reject("authority_publication_receipt_ambiguous", "资料文件发布回执不唯一")
        receipt = rows[0]
        try:
            payload = json.loads(_row_text(receipt, "payload_json"))
        except json.JSONDecodeError:
            payload = None
        if not isinstance(payload, dict):
            _reject("authority_publication_payload_invalid", "资料文件发布回执内容无效")
        path_text = str(payload.get("finalManagedPath") or "").strip()
        expected_hash = str(payload.get("rawFileHash") or "").strip().lower()
        if (
            _row_text(receipt, "state") != "completed"
            or _row_text(receipt, "organization_id") != scope_org
            or _row_text(receipt, "sandbox_id") != scope_sandbox
            or _row_text(receipt, "client_id") != client_id
            or _row_text(receipt, "document_id") != document_id
            or _row_text(receipt, "v2_document_id") != v2_document_id
            or _row_text(receipt, "knowledge_document_id") != knowledge_document_id
            or _row_text(receipt, "source_registry_id") != source_id
            or _row_text(receipt, "source_content_hash").lower() != expected_hash
            or (
                int(receipt["source_lifecycle_version"] or 0)
                != lifecycle_version
                and not current_source_has_completed_restore_receipt(
                    db,
                    actor_scope=actor_scope,
                    client_id=client_id,
                    document_id=document_id,
                    source_id=source_id,
                    current_lifecycle_version=lifecycle_version,
                )
            )
            or not path_text
            or not expected_hash
        ):
            _reject("authority_publication_receipt_mismatch", "资料文件发布回执与当前权威状态不一致")
        projection = db.fetchone(
            """
            SELECT d.path, vd.managed_path
              FROM documents d JOIN v2_documents vd
                ON vd.document_id=d.id AND vd.client_id=d.client_id
             WHERE d.id=? AND d.client_id=? AND vd.id=?
            """,
            (document_id, client_id, v2_document_id),
        )
        if projection is None or (
            _row_text(projection, "path") != path_text
            or _row_text(projection, "managed_path") != path_text
        ):
            _reject("authority_publication_path_mismatch", "正式原件路径与当前文档投影不一致")
        if _sha256_regular_file(path_text) != expected_hash:
            _reject("authority_publication_hash_mismatch", "正式原件内容与发布回执不一致")
        return (
            path_text,
            expected_hash,
            activation_attempt_id,
            _row_text(receipt, "outbox_id"),
            int(activation_generation),
            "direct",
        )

    if not materialization_receipt_id:
        _reject("authority_materialization_receipt_missing", "资料缺少正式物化回执")
    rows = db.fetchall(
        """
        SELECT * FROM document_materialization_receipts
         WHERE receipt_id=? AND client_id=? AND document_id=?
        """,
        (materialization_receipt_id, client_id, document_id),
    )
    if len(rows) != 1:
        _reject("authority_materialization_receipt_ambiguous", "资料物化回执不唯一")
    receipt = rows[0]
    path_text = _row_text(receipt, "published_path")
    expected_hash = _row_text(receipt, "published_file_sha256").lower()
    kind = _row_text(receipt, "materialization_kind")
    derived_activation_id = _row_text(receipt, "operation_id") or materialization_receipt_id
    if (
        _row_text(receipt, "contract_version") != "document-materialization-v1"
        or _row_text(receipt, "state") != "committed"
        or kind not in {"canonical", "direct"}
        or _row_text(receipt, "organization_id") != scope_org
        or _row_text(receipt, "sandbox_id") != scope_sandbox
        or _row_text(receipt, "v2_document_id") != v2_document_id
        or _row_text(receipt, "knowledge_document_id") != knowledge_document_id
        or _row_text(receipt, "source_registry_id") != source_id
        or (
            int(receipt["source_lifecycle_version"] or 0) != lifecycle_version
            and not current_source_has_completed_restore_receipt(
                db,
                actor_scope=actor_scope,
                client_id=client_id,
                document_id=document_id,
                source_id=source_id,
                current_lifecycle_version=lifecycle_version,
            )
        )
        or not path_text
        or not expected_hash
    ):
        _reject("authority_materialization_receipt_mismatch", "资料物化回执与当前权威状态不一致")
    if _sha256_regular_file(path_text) != expected_hash:
        _reject("authority_materialization_hash_mismatch", "正式原件内容与物化回执不一致")
    return (
        path_text,
        expected_hash,
        derived_activation_id,
        materialization_receipt_id,
        lifecycle_version,
        kind,
    )


def require_document_authority_receipt(
    db: Any,
    *,
    actor_scope: Any,
    scope_kind: str,
    client_id: str,
    document_id: str,
    purpose: DocumentAuthorityPurpose | str,
    representation: DocumentRepresentation | str | None = None,
    evidence_id: str | None = None,
    answer_message_id: str | None = None,
    citation_id: str | None = None,
    expected_version_number: int | None = None,
    now: datetime | None = None,
) -> DocumentAuthorityReceipt:
    """Adjudicate one purpose-specific receipt without mutating any state."""

    normalized_purpose = str(purpose or "").strip()
    normalized_representation = str(representation or "").strip()
    normalized_client_id = str(client_id or "").strip()
    normalized_document_id = str(document_id or "").strip()
    normalized_evidence_id = str(evidence_id or "").strip()
    normalized_answer_message_id = str(answer_message_id or "").strip()
    normalized_citation_id = str(citation_id or "").strip()
    organization_id = _scope_value(actor_scope, "organization_id")
    sandbox_id = _scope_value(actor_scope, "sandbox_id")
    actor_id = _scope_value(actor_scope, "actor_id")
    if normalized_purpose not in PURPOSES:
        _reject("authority_purpose_invalid", "资料读取用途无效")
    if not normalized_representation:
        if normalized_purpose == "candidate_generation":
            normalized_representation = (
                "evidence_chunk" if normalized_evidence_id else "machine_text"
            )
        else:
            normalized_representation = next(iter(PURPOSE_REPRESENTATIONS[normalized_purpose]))
    if normalized_representation not in PURPOSE_REPRESENTATIONS.get(
        normalized_purpose, frozenset()
    ):
        _reject("authority_representation_mismatch", "资料读取用途与内容表示不匹配")
    if not normalized_client_id or not normalized_document_id:
        _reject("authority_identity_missing", "资料权威裁决缺少稳定编号")
    if not sandbox_id or not actor_id:
        _reject("authority_actor_scope_missing", "资料权威裁决缺少服务器身份范围")
    if scope_kind == "organization":
        if not organization_id:
            _reject("authority_organization_missing", "组织工作区缺少稳定组织编号")
        response_organization_id: str | None = organization_id
    elif scope_kind == "local_isolated":
        if organization_id:
            _reject("authority_local_scope_conflict", "隔离实验范围不能绑定组织编号")
        response_organization_id = None
    else:
        _reject("authority_scope_kind_invalid", "资料权威范围类型无效")

    require_semantic = normalized_representation == "evidence_chunk"
    try:
        active = require_active_queryable_document(
            db,
            actor_scope=actor_scope,
            client_id=normalized_client_id,
            document_id=normalized_document_id,
            require_semantic=require_semantic,
            require_files_published=True,
            expected_version_number=expected_version_number,
        )
    except ActiveQueryableError as exc:
        raise DocumentAuthorityError(exc.code, "当前资料不可用于本次读取") from exc

    _require_complete_projection_state(
        db,
        actor_scope=actor_scope,
        client_id=normalized_client_id,
        v2_document_id=active.v2_document_id,
        knowledge_document_id=active.knowledge_document_id,
        semantic_generation=active.semantic_generation,
        representation=normalized_representation,
    )
    _require_unique_current_version(
        db,
        actor_scope=actor_scope,
        client_id=normalized_client_id,
        version_family_id=active.version_chain_id,
        document_id=normalized_document_id,
        knowledge_document_id=active.knowledge_document_id,
    )

    resolved_evidence_id = _require_exact_evidence(
        db,
        representation=normalized_representation,
        evidence_id=normalized_evidence_id,
        v2_document_id=active.v2_document_id,
    )
    source_id, lifecycle_version, predecessor_document_id, predecessor_source_id = (
        _require_source_and_predecessor(
            db,
            actor_scope=actor_scope,
            client_id=normalized_client_id,
            v2_document_id=active.v2_document_id,
            knowledge_document_id=active.knowledge_document_id,
            version_family_id=active.version_chain_id,
            version_number=active.version_number,
            source_versions=active.source_versions,
        )
    )
    _require_distinct_identity_slots(
        client_id=normalized_client_id,
        document_id=normalized_document_id,
        v2_document_id=active.v2_document_id,
        knowledge_document_id=active.knowledge_document_id,
        predecessor_document_id=predecessor_document_id,
        source_id=source_id,
        predecessor_source_id=predecessor_source_id,
        evidence_id=resolved_evidence_id,
        answer_message_id=normalized_answer_message_id,
        citation_id=normalized_citation_id,
    )
    _require_citation_binding(
        db,
        purpose=normalized_purpose,
        client_id=normalized_client_id,
        document_id=normalized_document_id,
        answer_message_id=normalized_answer_message_id,
        citation_id=normalized_citation_id,
        evidence_id=resolved_evidence_id,
        v2_document_id=active.v2_document_id,
        knowledge_document_id=active.knowledge_document_id,
        source_id=source_id,
    )
    (
        authoritative_path,
        content_sha256,
        resolved_activation_attempt_id,
        resolved_materialization_receipt_id,
        resolved_activation_generation,
        resolved_materialization_kind,
    ) = _require_publication_receipt(
        db,
        actor_scope=actor_scope,
        client_id=normalized_client_id,
        document_id=normalized_document_id,
        v2_document_id=active.v2_document_id,
        knowledge_document_id=active.knowledge_document_id,
        source_id=source_id,
        lifecycle_version=lifecycle_version,
        activation_attempt_id=active.activation_attempt_id,
        activation_generation=active.activation_generation,
        materialization_receipt_id=active.materialization_receipt_id,
    )
    timestamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    return DocumentAuthorityReceipt(
        contract="DQA-AUTHORITY-RECEIPT-v1.1",
        receiptId=f"dqar_{uuid4().hex}",
        generatedAt=timestamp,
        knowledgeCutoff=timestamp,
        purpose=normalized_purpose,
        decision="allow",
        reasonCode="ACTIVE_QUERYABLE",
        scopeKind=scope_kind,
        organizationId=response_organization_id,
        sandboxId=sandbox_id,
        actorId=actor_id,
        clientId=normalized_client_id,
        documentId=normalized_document_id,
        evidenceId=resolved_evidence_id,
        answerMessageId=normalized_answer_message_id or None,
        citationId=normalized_citation_id or None,
        v2DocumentId=active.v2_document_id,
        knowledgeDocumentId=active.knowledge_document_id,
        versionFamilyId=active.version_chain_id,
        versionNumber=active.version_number,
        predecessorDocumentId=predecessor_document_id,
        predecessorSourceId=predecessor_source_id,
        sourceId=source_id,
        lifecycle="ACTIVE",
        lifecycleVersion=lifecycle_version,
        versionState="CURRENT",
        queryable=True,
        representation=normalized_representation,
        sourceContentSha256=content_sha256,
        representationSha256=_representation_sha256(
            db,
            representation=normalized_representation,
            authoritative_path=authoritative_path,
            v2_document_id=active.v2_document_id,
            evidence_id=resolved_evidence_id,
        ),
        sectionCount=active.section_count,
        chunkCount=active.chunk_count,
        activationAttemptId=resolved_activation_attempt_id,
        activationGeneration=resolved_activation_generation,
        materializationReceiptId=resolved_materialization_receipt_id,
        materializationKind=resolved_materialization_kind,
        semanticReady=active.semantic_ready,
        semanticGeneration=active.semantic_generation,
    )


def require_authorized_document_content(
    db: Any,
    *,
    actor_scope: Any,
    scope_kind: str,
    client_id: str,
    document_id: str,
    purpose: DocumentAuthorityPurpose | str,
    representation: DocumentRepresentation | str,
    evidence_id: str | None = None,
    answer_message_id: str | None = None,
    citation_id: str | None = None,
    expected_version_number: int | None = None,
    now: datetime | None = None,
) -> AuthorizedDocumentContent:
    """Adjudicate and capture authorized bytes in the caller's one snapshot."""

    receipt = require_document_authority_receipt(
        db,
        actor_scope=actor_scope,
        scope_kind=scope_kind,
        client_id=client_id,
        document_id=document_id,
        purpose=purpose,
        representation=representation,
        evidence_id=evidence_id,
        answer_message_id=answer_message_id,
        citation_id=citation_id,
        expected_version_number=expected_version_number,
        now=now,
    )
    rows = db.fetchall(
        """
        SELECT d.title, d.path, vd.file_name, vd.kind
          FROM documents d
          JOIN v2_documents vd
            ON vd.document_id=d.id AND vd.client_id=d.client_id
         WHERE d.id=? AND d.client_id=? AND vd.id=?
        """,
        (receipt.documentId, receipt.clientId, receipt.v2DocumentId),
    )
    if len(rows) != 1:
        _reject("authority_content_projection_ambiguous", "授权内容投影无法唯一解析")
    row = rows[0]
    authoritative_path = _row_text(row, "path")
    content_bytes = _representation_bytes(
        db,
        representation=receipt.representation,
        authoritative_path=authoritative_path,
        v2_document_id=receipt.v2DocumentId,
        evidence_id=receipt.evidenceId,
        max_original_bytes=(
            MAX_AUTHORIZED_ORIGINAL_BYTES
            if receipt.representation == "original_bytes"
            else None
        ),
    )
    content_sha256 = hashlib.sha256(content_bytes).hexdigest()
    if content_sha256 != receipt.representationSha256:
        _reject("authority_representation_hash_mismatch", "授权内容摘要与权威回执不一致")
    if receipt.representation == "original_bytes" and (
        content_sha256 != receipt.sourceContentSha256
    ):
        _reject("authority_source_content_hash_mismatch", "授权原件摘要与来源摘要不一致")
    if not content_bytes:
        _reject("authority_content_empty", "授权内容为空")

    source_file_name = Path(_row_text(row, "file_name") or authoritative_path).name
    if receipt.representation == "original_bytes":
        encoding = "base64"
        media_type = mimetypes.guess_type(source_file_name)[0] or "application/octet-stream"
        kind = _row_text(row, "kind") or Path(source_file_name).suffix.lstrip(".") or "file"
        body = base64.b64encode(content_bytes).decode("ascii")
    elif receipt.representation == "machine_text":
        encoding = "utf8"
        media_type = "text/markdown; charset=utf-8"
        kind = "md"
        body = content_bytes.decode("utf-8")
    else:
        encoding = "utf8"
        media_type = "text/plain; charset=utf-8"
        kind = "chunk"
        body = content_bytes.decode("utf-8")

    return AuthorizedDocumentContent(
        contract="DQA-AUTHORIZED-CONTENT-v1",
        receipt=receipt,
        content=AuthorizedContent(
            representation=receipt.representation,
            encoding=encoding,
            mediaType=media_type,
            fileName=source_file_name,
            title=_row_text(row, "title") or source_file_name,
            kind=kind,
            revision=str(receipt.versionNumber),
            byteLength=len(content_bytes),
            sha256=content_sha256,
            body=body,
        ),
    )
