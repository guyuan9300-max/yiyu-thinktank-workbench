"""隔离实验室文档问答阶段权威回执的只读组合根。

本模块只接受冻结的阶段编号和请求编号。客户、沙箱、组织、操作者、
文档、版本、证据和服务器状态全部由已验证实验运行与同一个
``BEGIN DEFERRED`` 数据库快照推导，禁止由浏览器提交或暗示。

当前仅开放服务器可以从持久化权威状态独立证明的阶段。提问接收、回答
成功和引用打开分别裁决，不能把前一步的成功冒充后一步完成。其余浏览器
动作在获得持久化动作关联回执前一律 fail closed，不能把“看起来发生过”
冒充为阶段完成。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Mapping

from app.services.docqa_action_authority_ledger import DocQaActionLedgerError
from app.services.active_queryable_authority import (
    ActiveQueryableError,
    require_active_queryable_document,
)
from app.services.docqa_stage_authority_receipt import (
    CHAIN_ID,
    RUN_ID,
    DocQaStageAuthorityError,
    DocQaStageAuthorityRequest,
    IssuedDocQaStageAuthorityResponse,
    capture_docqa_stage_authority_snapshot,
    issue_docqa_stage_authority_response,
    require_bound_lab_backend_port,
)
from app.services.document_authority_receipt import (
    DocumentAuthorityError,
    require_document_authority_receipt,
)
from app.services.lab_runtime_authority import (
    LabAuthorityError,
    LabRuntimeAuthority,
    assert_lab_supervisor_lease,
    require_lab_runtime_authority,
)
from app.services.working_document_authority import (
    canonical_lifecycle_versions_sha256,
)


V1_CONTENT_SHA256 = (
    "adb70d0c1ea7126bd5edd493e74e6662a16978bf44f519db7358f68d1d02883f"
)
V2_CONTENT_SHA256 = (
    "b38365748cc114833057ae885fb38e04bd9a101b9a0b9dd236f5eb61a4a4cda5"
)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_STABLE_REF_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{5,191}$")
_ACTION_LEDGER_CHAIN_ID = "cycle004-run004-docqa-lifecycle"

_SUPPORTED_STAGES: dict[str, tuple[str, int | None, int | None]] = {
    "DOCQA-LC-S01-OPEN-CLIENT": ("CLIENT_OPEN", None, None),
    "DOCQA-LC-S02-IMPORT-V1": ("IMPORT_V1_COMMAND", None, None),
    "DOCQA-LC-S03-WAIT-V1-ACTIVE": ("V1_ACTIVATION", 1, 1),
    "DOCQA-LC-S04-OPEN-V1-ORIGINAL": ("V1_ORIGINAL_OPEN", 1, 1),
    "DOCQA-LC-S05-ATTACH-V1": ("V1_ATTACH", 1, 1),
    "DOCQA-LC-S06-SEND-V1-QUESTION": ("V1_QUESTION_COMMAND", 1, 1),
    "DOCQA-LC-S07-VERIFY-V1-ANSWER": ("V1_ANSWER", 1, 1),
    "DOCQA-LC-S08-OPEN-V1-CITATION": ("V1_CITATION_OPEN", 1, 1),
    "DOCQA-LC-S09-REQUEST-V1-REVOKE": ("V1_REVOKE_REQUEST", 1, 1),
    "DOCQA-LC-S10-CONFIRM-V1-REVOKE": ("V1_REVOKE_COMMAND", 1, 2),
    "DOCQA-LC-S11-VERIFY-OLD-CITATION-DISABLED": (
        "V1_REVOKED_CITATION",
        1,
        2,
    ),
    "DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1": ("V1_TRASH_LOCATE", 1, 2),
    "DOCQA-LC-S13-RESTORE-V1": ("V1_RESTORE_COMMAND", 1, 2),
    "DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE": (
        "V1_RESTORED_ACTIVATION",
        1,
        3,
    ),
    "DOCQA-LC-S15-ATTACH-RESTORED-V1": ("V1_RESTORED_ATTACH", 1, 3),
    "DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION": (
        "V1_RESTORED_QUESTION",
        1,
        3,
    ),
    "DOCQA-LC-S17-VERIFY-RESTORED-V1-ANSWER": (
        "V1_RESTORED_ANSWER",
        1,
        3,
    ),
    "DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION": (
        "V1_RESTORED_CITATION_OPEN",
        1,
        3,
    ),
    "DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL": (
        "V1_RESTORED_ORIGINAL_OPEN",
        1,
        3,
    ),
    "DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2": (
        "IMPORT_V2_COMMAND",
        2,
        1,
    ),
    "DOCQA-LC-S21-WAIT-V2-ACTIVE": ("V2_ACTIVATION", 2, 1),
    "DOCQA-LC-S22-ATTACH-V2": ("V2_ATTACH", 2, 1),
    "DOCQA-LC-S23-SEND-V2-QUESTION": ("V2_QUESTION", 2, 1),
    "DOCQA-LC-S24-VERIFY-V2-ANSWER": ("V2_ANSWER", 2, 1),
    "DOCQA-LC-S25-OPEN-V2-CITATION": ("V2_CITATION_OPEN", 2, 1),
    "DOCQA-LC-S26-OPEN-V2-ORIGINAL": ("V2_ORIGINAL_OPEN", 2, 1),
}
_KNOWN_STAGE_IDS = frozenset(
    f"DOCQA-LC-S{index:02d}-{suffix}"
    for index, suffix in (
        (1, "OPEN-CLIENT"),
        (2, "IMPORT-V1"),
        (3, "WAIT-V1-ACTIVE"),
        (4, "OPEN-V1-ORIGINAL"),
        (5, "ATTACH-V1"),
        (6, "SEND-V1-QUESTION"),
        (7, "VERIFY-V1-ANSWER"),
        (8, "OPEN-V1-CITATION"),
        (9, "REQUEST-V1-REVOKE"),
        (10, "CONFIRM-V1-REVOKE"),
        (11, "VERIFY-OLD-CITATION-DISABLED"),
        (12, "OPEN-TRASH-AND-LOCATE-V1"),
        (13, "RESTORE-V1"),
        (14, "WAIT-RESTORED-V1-ACTIVE"),
        (15, "ATTACH-RESTORED-V1"),
        (16, "SEND-RESTORED-V1-QUESTION"),
        (17, "VERIFY-RESTORED-V1-ANSWER"),
        (18, "OPEN-RESTORED-V1-CITATION"),
        (19, "OPEN-RESTORED-V1-ORIGINAL"),
        (20, "IMPORT-SAME-NAME-CHANGED-V2"),
        (21, "WAIT-V2-ACTIVE"),
        (22, "ATTACH-V2"),
        (23, "SEND-V2-QUESTION"),
        (24, "VERIFY-V2-ANSWER"),
        (25, "OPEN-V2-CITATION"),
        (26, "OPEN-V2-ORIGINAL"),
    )
)
_ATTACH_REF_KEYS = frozenset(
    {"document_id", "scope_hash", "authority_hash", "source_versions_hash"}
)


class DocQaStageAuthorityResolutionError(RuntimeError):
    """阶段状态不能由服务器权威安全证明。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _reject(code: str, message: str) -> None:
    raise DocQaStageAuthorityResolutionError(code, message)


def validate_docqa_stage_authority_http_request(
    *,
    query_items: list[tuple[str, str]],
    body: bytes,
) -> str:
    """Accept only one request correlation ID and no caller-supplied state."""

    if body:
        _reject(
            "DOCQA_STAGE_HTTP_INPUT_INVALID",
            "阶段权威读取禁止请求正文",
        )
    if len(query_items) != 1 or query_items[0][0] != "requestId":
        _reject(
            "DOCQA_STAGE_HTTP_INPUT_INVALID",
            "阶段权威读取只接受一个 requestId",
        )
    request_id = query_items[0][1]
    if not _REQUEST_ID.fullmatch(request_id):
        _reject(
            "DOCQA_STAGE_REQUEST_ID_INVALID",
            "请求编号不符合冻结格式",
        )
    return request_id


def _text(value: object) -> str:
    return str(value or "").strip()


def _row_value(row: Mapping[str, object] | Any, key: str) -> object:
    if isinstance(row, Mapping):
        return row.get(key)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def _fixed_ids(authority: LabRuntimeAuthority) -> tuple[str, str, str, str]:
    namespace = authority.namespace_token
    return (
        f"client_{namespace}_fixture",
        f"sbx_{namespace}_workbench",
        f"org_{namespace}_authority",
        f"person_{namespace}_operator",
    )


def _require_fixture_manifest(authority: LabRuntimeAuthority) -> None:
    path = Path(authority.synthetic_fixture_manifest_path)
    if not path.is_absolute() or not path.is_file():
        _reject(
            "DOCQA_STAGE_FIXTURE_AUTHORITY_INVALID",
            "合成资料清单不是已绑定的普通文件",
        )
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_FIXTURE_AUTHORITY_INVALID",
            "无法读取合成资料清单",
        ) from exc
    if hashlib.sha256(raw).hexdigest() != authority.synthetic_fixture_manifest_sha256:
        _reject(
            "DOCQA_STAGE_FIXTURE_AUTHORITY_INVALID",
            "合成资料清单摘要已漂移",
        )
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_FIXTURE_AUTHORITY_INVALID",
            "合成资料清单不是有效 JSON",
        ) from exc
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"schemaVersion", "kind", "files"}
        or manifest.get("schemaVersion") != 1
        or manifest.get("kind") != "yiyu.synthetic-fixture-manifest.v1"
        or not isinstance(manifest.get("files"), list)
    ):
        _reject(
            "DOCQA_STAGE_FIXTURE_AUTHORITY_INVALID",
            "合成资料清单字段不符合冻结合同",
        )
    digest_counts = {V1_CONTENT_SHA256: 0, V2_CONTENT_SHA256: 0}
    for index, item in enumerate(manifest["files"]):
        if (
            not isinstance(item, dict)
            or set(item) != {"relativePath", "sha256", "size"}
            or not _text(item.get("relativePath"))
            or not _HEX64.fullmatch(_text(item.get("sha256")))
            or isinstance(item.get("size"), bool)
            or not isinstance(item.get("size"), int)
            or item["size"] < 1
        ):
            _reject(
                "DOCQA_STAGE_FIXTURE_AUTHORITY_INVALID",
                f"合成资料清单第 {index + 1} 项无效",
            )
        digest = _text(item["sha256"])
        if digest in digest_counts:
            digest_counts[digest] += 1
    if any(count != 1 for count in digest_counts.values()):
        _reject(
            "DOCQA_STAGE_FIXTURE_AUTHORITY_INVALID",
            "V1/V2 合成资料摘要必须各出现且只出现一次",
        )


def _resolve_client_open_state(
    db: Any,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    rows = db.fetchall(
        """
        SELECT
            c.id AS client_id,
            c.sandbox_id AS client_sandbox_id,
            c.type AS client_type,
            c.stage AS client_stage,
            s.id AS sandbox_id,
            s.kind AS sandbox_kind,
            s.status AS sandbox_status,
            s.organization_id AS organization_id,
            s.local_identity_id AS local_identity_id
        FROM clients c
        JOIN sandboxes s ON s.id = c.sandbox_id
        WHERE c.id = ? AND c.sandbox_id = ? AND s.id = ?
        """,
        (client_id, sandbox_id, sandbox_id),
    )
    if len(rows) != 1:
        _reject(
            "DOCQA_STAGE_SCOPE_NOT_AUTHORITATIVE",
            "固定实验客户与沙箱没有唯一权威记录",
        )
    row = rows[0]
    expected = {
        "client_id": client_id,
        "client_sandbox_id": sandbox_id,
        "client_type": "synthetic",
        "client_stage": "active",
        "sandbox_id": sandbox_id,
        "sandbox_kind": "organization",
        "sandbox_status": "active",
        "organization_id": organization_id,
        "local_identity_id": actor_id,
    }
    if any(_row_value(row, key) != value for key, value in expected.items()):
        _reject(
            "DOCQA_STAGE_SCOPE_NOT_AUTHORITATIVE",
            "固定实验客户、组织、沙箱或操作者不一致",
        )
    return {
        "answerMessageId": None,
        "commandId": None,
        "document": None,
        "facts": {
            "receiptKind": "CLIENT_OPEN",
            "scopeResolved": True,
            "clientVisible": True,
        },
    }


def _require_v1_import_action_exchange(
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> tuple[dict[str, object], str]:
    """Resolve one server-captured S02 exchange and its exact import ID."""

    if action_ledger is None:
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "S02/S03 必须绑定服务器动作账本",
        )
    try:
        # Recompute every persisted receipt hash before trusting the selected
        # exchange.  Merely checking that response_sha256 "looks like" a hash
        # would let a post-hoc digest edit survive.
        action_ledger.verify_chain(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
        )
        exchange = action_ledger.read_api_exchange(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
            api_request_id,
        )
    except (DocQaActionLedgerError, sqlite3.DatabaseError, OSError, ValueError) as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "服务器动作账本不可验证",
        ) from exc
    if not isinstance(exchange, Mapping):
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "服务器动作账本没有该请求",
        )

    expected = {
        "stage_id": "DOCQA-LC-S02-IMPORT-V1",
        "sequence_no": 2,
        "api_request_id": api_request_id,
        "method": "POST",
        "canonical_path": "/api/v1/imports",
        "sandbox_id": sandbox_id,
        "organization_id": organization_id,
        "client_id": client_id,
        "actor_id": actor_id,
        "outcome": "accepted",
    }
    status_code = _row_value(exchange, "status_code")
    if (
        any(_row_value(exchange, key) != value for key, value in expected.items())
        or isinstance(status_code, bool)
        or not isinstance(status_code, int)
        or status_code < 200
        or status_code >= 300
        or not _text(_row_value(exchange, "ui_action_id"))
        or not _HEX64.fullmatch(_text(_row_value(exchange, "request_sha256")))
        or not _HEX64.fullmatch(_text(_row_value(exchange, "response_sha256")))
        or not _HEX64.fullmatch(_text(_row_value(exchange, "receipt_hash")))
    ):
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "导入动作与冻结方法、路径、范围或成功回执不一致",
        )

    try:
        authority_refs = json.loads(
            _text(_row_value(exchange, "authority_refs_json"))
        )
    except json.JSONDecodeError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "动作账本的业务权威引用无效",
        ) from exc
    if (
        not isinstance(authority_refs, dict)
        or set(authority_refs) != {"import_id"}
        or not _REQUEST_ID.fullmatch(_text(authority_refs.get("import_id")))
    ):
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "动作账本没有唯一、稳定的导入编号",
        )
    return dict(exchange), _text(authority_refs["import_id"])


def _resolve_v1_import_command_state(
    *,
    import_id: str,
) -> dict[str, object]:
    """S02 means accepted command only; it never claims final import success."""

    return {
        "answerMessageId": None,
        "commandId": import_id,
        "document": None,
        "facts": {
            "receiptKind": "IMPORT_V1_COMMAND",
            "commandAccepted": True,
            "fixturePayloadSha256": V1_CONTENT_SHA256,
            "dedupSkipped": False,
            "importedCountClaimedAsFinal": False,
            "processedCountClaimedAsFinal": False,
        },
    }


def _resolve_activation_state(
    db: Any,
    *,
    receipt_kind: str,
    version: int,
    required_lifecycle_version: int,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
    required_import_id: str | None = None,
) -> dict[str, object]:
    expected_hash = V1_CONTENT_SHA256 if version == 1 else V2_CONTENT_SHA256
    attempts = db.fetchall(
        """
        SELECT
            attempt.attempt_id,
            attempt.import_id,
            attempt.client_id,
            attempt.document_id,
            attempt.organization_id,
            attempt.sandbox_id,
            attempt.actor_id,
            attempt.generation,
            attempt.state,
            attempt.source_registry_id,
            attempt.v2_document_id,
            attempt.knowledge_document_id,
            attempt.source_content_hash
        FROM import_activation_attempts attempt
        WHERE attempt.client_id = ?
          AND attempt.organization_id = ?
          AND attempt.sandbox_id = ?
          AND attempt.source_content_hash = ?
          AND attempt.state = 'committed'
          AND (? IS NULL OR attempt.import_id = ?)
        ORDER BY attempt.generation, attempt.attempt_id
        """,
        (
            client_id,
            organization_id,
            sandbox_id,
            expected_hash,
            required_import_id,
            required_import_id,
        ),
    )
    if len(attempts) != 1:
        _reject(
            "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS",
            "合成资料没有唯一、已提交的激活尝试",
        )
    attempt = attempts[0]
    expected_slots = {
        "client_id": client_id,
        "organization_id": organization_id,
        "sandbox_id": sandbox_id,
        "actor_id": actor_id,
        "state": "committed",
        "source_content_hash": expected_hash,
    }
    if required_import_id is not None:
        expected_slots["import_id"] = required_import_id
    if any(_row_value(attempt, key) != value for key, value in expected_slots.items()):
        _reject(
            "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS",
            "激活尝试未精确绑定固定身份与合成资料",
        )
    for key in (
        "attempt_id",
        "document_id",
        "source_registry_id",
        "v2_document_id",
        "knowledge_document_id",
    ):
        if not _text(_row_value(attempt, key)):
            _reject(
                "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS",
                "激活尝试缺少稳定编号",
            )
    generation = _row_value(attempt, "generation")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        _reject(
            "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS",
            "激活尝试代次无效",
        )

    v2_document_id = _text(_row_value(attempt, "v2_document_id"))
    chunks = db.fetchall(
        """
        SELECT id
        FROM v2_chunks
        WHERE v2_document_id = ?
        ORDER BY id
        """,
        (v2_document_id,),
    )
    if len(chunks) != 1 or not _text(_row_value(chunks[0], "id")):
        _reject(
            "DOCQA_STAGE_EVIDENCE_AMBIGUOUS",
            "阶段验证要求合成资料存在且只存在一个权威证据块",
        )
    evidence_id = _text(_row_value(chunks[0], "id"))
    document_id = _text(_row_value(attempt, "document_id"))
    try:
        receipt = require_document_authority_receipt(
            db,
            actor_scope={
                "actor_id": actor_id,
                "organization_id": organization_id,
                "sandbox_id": sandbox_id,
                "client_id": client_id,
            },
            scope_kind="organization",
            client_id=client_id,
            document_id=document_id,
            purpose="document_qa",
            representation="evidence_chunk",
            evidence_id=evidence_id,
            expected_version_number=version,
        )
    except DocumentAuthorityError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "当前资料不能产生文档问答权威回执",
        ) from exc

    receipt_expected = {
        "clientId": client_id,
        "organizationId": organization_id,
        "sandboxId": sandbox_id,
        "actorId": actor_id,
        "documentId": document_id,
        "evidenceId": evidence_id,
        "v2DocumentId": v2_document_id,
        "knowledgeDocumentId": _text(
            _row_value(attempt, "knowledge_document_id")
        ),
        "sourceId": _text(_row_value(attempt, "source_registry_id")),
        "sourceContentSha256": expected_hash,
        "versionNumber": version,
        "activationAttemptId": _text(_row_value(attempt, "attempt_id")),
        "activationGeneration": generation,
        "decision": "allow",
        "reasonCode": "ACTIVE_QUERYABLE",
        "lifecycle": "ACTIVE",
        "versionState": "CURRENT",
        "queryable": True,
        "semanticReady": True,
    }
    if any(getattr(receipt, key, None) != value for key, value in receipt_expected.items()):
        _reject(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "资料回执与激活尝试、版本或可查询状态不一致",
        )
    if not _text(getattr(receipt, "versionFamilyId", None)):
        _reject(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "资料回执缺少版本家族编号",
        )
    chunk_count = getattr(receipt, "chunkCount", None)
    if (
        isinstance(chunk_count, bool)
        or not isinstance(chunk_count, int)
        or chunk_count < 1
    ):
        _reject(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "资料回执没有非空向量投影",
        )
    lifecycle_version = getattr(receipt, "lifecycleVersion", None)
    if lifecycle_version != required_lifecycle_version:
        _reject(
            "DOCQA_STAGE_LIFECYCLE_GENERATION_MISMATCH",
            "生命周期代次不能冒充另一个阶段检查点",
        )
    predecessor = getattr(receipt, "predecessorDocumentId", None)
    if version == 1 and predecessor is not None:
        _reject(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "V1 不得绑定前身文档",
        )
    if version == 2 and not _text(predecessor):
        _reject(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "V2 必须绑定 V1 前身文档",
        )

    return {
        "answerMessageId": None,
        "commandId": required_import_id,
        "document": {
            "contentSha256": expected_hash,
            "documentId": document_id,
            "evidenceId": evidence_id,
            "lifecycle": "ACTIVE",
            "lifecycleVersion": lifecycle_version,
            "predecessorDocumentId": predecessor,
            "queryable": True,
            "sourceId": _text(getattr(receipt, "sourceId", None)),
            "versionFamilyId": _text(getattr(receipt, "versionFamilyId", None)),
            "versionNumber": version,
            "versionState": "CURRENT",
        },
        "facts": {
            "receiptKind": receipt_kind,
            "activationState": "committed",
            "vectorProjectionState": "ready_nonempty",
            "projectionCount": chunk_count,
            "readyEmpty": False,
            "jobCompletedOnly": False,
        },
    }


def _resolve_v1_lifecycle_projection(
    db: Any,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> tuple[Mapping[str, object], str]:
    """Read the V1 identity and every lifecycle-sensitive projection once.

    The import activation row supplies the immutable stable IDs.  The joined
    projection is deliberately keyed by every one of those IDs, so a similarly
    named document or a row from another scope can never satisfy this proof.
    """

    attempts = db.fetchall(
        """
        SELECT attempt_id, import_id, client_id, document_id, organization_id,
               sandbox_id, actor_id, generation, state, source_registry_id,
               v2_document_id, knowledge_document_id, source_content_hash
          FROM import_activation_attempts attempt
         WHERE attempt.client_id=?
           AND attempt.organization_id=?
           AND attempt.sandbox_id=?
           AND attempt.source_content_hash=?
           AND attempt.state='committed'
         ORDER BY attempt.generation, attempt.attempt_id
        """,
        (client_id, organization_id, sandbox_id, V1_CONTENT_SHA256),
    )
    if len(attempts) != 1:
        _reject(
            "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS",
            "V1 生命周期没有唯一的已提交激活身份",
        )
    attempt = attempts[0]
    expected_attempt = {
        "client_id": client_id,
        "organization_id": organization_id,
        "sandbox_id": sandbox_id,
        "actor_id": actor_id,
        "state": "committed",
        "source_content_hash": V1_CONTENT_SHA256,
    }
    if any(_row_value(attempt, key) != value for key, value in expected_attempt.items()):
        _reject(
            "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS",
            "V1 生命周期身份与固定实验范围不一致",
        )
    stable_ids = {
        key: _text(_row_value(attempt, key))
        for key in (
            "document_id",
            "source_registry_id",
            "v2_document_id",
            "knowledge_document_id",
        )
    }
    if any(not _STABLE_REF_ID.fullmatch(value) for value in stable_ids.values()):
        _reject(
            "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS",
            "V1 生命周期身份缺少稳定编号",
        )
    chunks = db.fetchall(
        "SELECT id FROM v2_chunks WHERE v2_document_id=? ORDER BY id",
        (stable_ids["v2_document_id"],),
    )
    if len(chunks) != 1 or not _STABLE_REF_ID.fullmatch(
        _text(_row_value(chunks[0], "id"))
    ):
        _reject(
            "DOCQA_STAGE_EVIDENCE_AMBIGUOUS",
            "V1 生命周期没有唯一证据块",
        )
    rows = db.fetchall(
        """
        /* DOCQA_V1_LIFECYCLE_PROJECTION */
        SELECT sr.source_id, sr.org_id, sr.sandbox_id,
               sr.client_id AS source_client_id, sr.content_hash,
               sr.status AS source_status, sr.lifecycle_version,
               sr.last_lifecycle_command_id, sr.retention_until,
               d.id AS document_id, d.client_id AS document_client_id,
               d.lifecycle_status AS document_status,
               COALESCE(d.is_searchable, 0) AS document_searchable,
               vd.id AS v2_document_id, vd.document_id AS v2_document_document_id,
               vd.client_id AS v2_client_id,
               vd.lifecycle_status AS v2_status,
               COALESCE(vd.is_searchable, 0) AS v2_searchable,
               kd.id AS knowledge_document_id,
               kd.document_id AS knowledge_document_document_id,
               kd.client_id AS knowledge_client_id,
               kd.lifecycle_status AS knowledge_status,
               kd.vector_status, kd.version_chain_id AS version_family_id,
               kd.version_number
          FROM source_registry sr
          JOIN documents d ON d.id=?
          JOIN v2_documents vd ON vd.id=? AND vd.document_id=d.id
          JOIN knowledge_documents kd ON kd.id=? AND kd.document_id=d.id
         WHERE sr.source_id=?
           AND sr.org_id=? AND sr.sandbox_id=? AND sr.client_id=?
        """,
        (
            stable_ids["document_id"],
            stable_ids["v2_document_id"],
            stable_ids["knowledge_document_id"],
            stable_ids["source_registry_id"],
            organization_id,
            sandbox_id,
            client_id,
        ),
    )
    if len(rows) != 1:
        _reject(
            "DOCQA_STAGE_LIFECYCLE_PROJECTION_INVALID",
            "V1 来源与文档投影没有唯一一致记录",
        )
    row = rows[0]
    expected_projection = {
        "source_id": stable_ids["source_registry_id"],
        "org_id": organization_id,
        "sandbox_id": sandbox_id,
        "source_client_id": client_id,
        "content_hash": V1_CONTENT_SHA256,
        "document_id": stable_ids["document_id"],
        "document_client_id": client_id,
        "v2_document_id": stable_ids["v2_document_id"],
        "v2_document_document_id": stable_ids["document_id"],
        "v2_client_id": client_id,
        "knowledge_document_id": stable_ids["knowledge_document_id"],
        "knowledge_document_document_id": stable_ids["document_id"],
        "knowledge_client_id": client_id,
        "knowledge_status": "current",
        "vector_status": "chunk_indexed",
        "version_number": 1,
    }
    if (
        any(_row_value(row, key) != value for key, value in expected_projection.items())
        or not _STABLE_REF_ID.fullmatch(_text(_row_value(row, "version_family_id")))
    ):
        _reject(
            "DOCQA_STAGE_LIFECYCLE_PROJECTION_INVALID",
            "V1 来源、范围、版本或向量投影发生分叉",
        )
    return row, _text(_row_value(chunks[0], "id"))


def _lifecycle_document(
    projection: Mapping[str, object],
    *,
    evidence_id: str,
    lifecycle: str,
    lifecycle_version: int,
    queryable: bool,
) -> dict[str, object]:
    return {
        "contentSha256": V1_CONTENT_SHA256,
        "documentId": _text(_row_value(projection, "document_id")),
        "evidenceId": evidence_id,
        "lifecycle": lifecycle,
        "lifecycleVersion": lifecycle_version,
        "predecessorDocumentId": None,
        "queryable": queryable,
        "sourceId": _text(_row_value(projection, "source_id")),
        "versionFamilyId": _text(_row_value(projection, "version_family_id")),
        "versionNumber": 1,
        "versionState": "CURRENT",
    }


def _resolve_lifecycle_command(
    db: Any,
    *,
    projection: Mapping[str, object],
    command_type: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> tuple[str, str | None]:
    """Prove the current lifecycle generation from command, target and effects."""

    command_id = _text(_row_value(projection, "last_lifecycle_command_id"))
    if not _STABLE_REF_ID.fullmatch(command_id):
        _reject(
            "DOCQA_STAGE_LIFECYCLE_COMMAND_INVALID",
            "来源没有绑定稳定的最后生命周期命令",
        )
    commands = db.fetchall(
        """
        /* DOCQA_LIFECYCLE_COMMAND */
        SELECT command_id, command_type, target_kind, target_id, actor_id,
               organization_id, sandbox_id, client_id, request_hash, reason,
               state, receipt_json, error_code, completed_at
          FROM source_lifecycle_commands
         WHERE command_id=?
        """,
        (command_id,),
    )
    if len(commands) != 1:
        _reject(
            "DOCQA_STAGE_LIFECYCLE_COMMAND_INVALID",
            "生命周期命令没有唯一权威记录",
        )
    command = commands[0]
    document_id = _text(_row_value(projection, "document_id"))
    expected_target_kind = "document" if command_type == "revoke" else "revoke_command"
    expected = {
        "command_id": command_id,
        "command_type": command_type,
        "target_kind": expected_target_kind,
        "actor_id": actor_id,
        "organization_id": organization_id,
        "sandbox_id": sandbox_id,
        "client_id": client_id,
        "state": "completed",
    }
    if (
        any(_row_value(command, key) != value for key, value in expected.items())
        or not _HEX64.fullmatch(_text(_row_value(command, "request_hash")))
        or not _text(_row_value(command, "reason"))
        or _row_value(command, "error_code") not in (None, "")
        or not _text(_row_value(command, "completed_at"))
    ):
        _reject(
            "DOCQA_STAGE_LIFECYCLE_COMMAND_INVALID",
            "生命周期命令类型、范围、操作者或完成状态不一致",
        )
    linked_revoke_id: str | None = None
    if command_type == "revoke":
        if _text(_row_value(command, "target_id")) != document_id:
            _reject(
                "DOCQA_STAGE_LIFECYCLE_COMMAND_INVALID",
                "撤销命令没有绑定固定 V1 文档",
            )
        expected_version, prior_status = 1, "active"
    else:
        linked_revoke_id = _text(_row_value(command, "target_id"))
        if not _STABLE_REF_ID.fullmatch(linked_revoke_id):
            _reject(
                "DOCQA_STAGE_LIFECYCLE_COMMAND_INVALID",
                "恢复命令没有绑定前序撤销命令",
            )
        prior = db.fetchall(
            """
            /* DOCQA_LINKED_REVOKE_COMMAND */
            SELECT command_id, command_type, target_kind, target_id, actor_id,
                   organization_id, sandbox_id, client_id, state
              FROM source_lifecycle_commands
             WHERE command_id=?
            """,
            (linked_revoke_id,),
        )
        expected_prior = {
            "command_id": linked_revoke_id,
            "command_type": "revoke",
            "target_kind": "document",
            "target_id": document_id,
            "actor_id": actor_id,
            "organization_id": organization_id,
            "sandbox_id": sandbox_id,
            "client_id": client_id,
            "state": "completed",
        }
        if len(prior) != 1 or any(
            _row_value(prior[0], key) != value
            for key, value in expected_prior.items()
        ):
            _reject(
                "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
                "恢复命令不能唯一追溯到同一 V1 的已完成撤销命令",
            )
        expected_version, prior_status = 2, "revoked"
    targets = db.fetchall(
        """
        /* DOCQA_LIFECYCLE_COMMAND_TARGET */
        SELECT command_id, source_id, target_kind, target_id,
               expected_lifecycle_version, prior_status
          FROM source_lifecycle_command_targets
         WHERE command_id=?
         ORDER BY source_id
        """,
        (command_id,),
    )
    expected_target = {
        "command_id": command_id,
        "source_id": _text(_row_value(projection, "source_id")),
        "target_kind": expected_target_kind,
        "target_id": document_id if command_type == "revoke" else linked_revoke_id,
        "expected_lifecycle_version": expected_version,
        "prior_status": prior_status,
    }
    if len(targets) != 1 or any(
        _row_value(targets[0], key) != value for key, value in expected_target.items()
    ):
        _reject(
            "DOCQA_STAGE_LIFECYCLE_COMMAND_INVALID",
            "生命周期命令目标、来源或前序代次不一致",
        )
    effects = db.fetchall(
        """
        /* DOCQA_LIFECYCLE_COMMAND_EFFECTS */
        SELECT effect_id, command_id, effect_type, effect_key, state,
               attempts, detail_json, last_error, completed_at
          FROM source_lifecycle_effects
         WHERE command_id=?
         ORDER BY effect_id
        """,
        (command_id,),
    )
    expected_effect_type = "file_move" if command_type == "revoke" else "restore_file_move"
    if not effects:
        _reject(
            "DOCQA_STAGE_LIFECYCLE_COMMAND_INVALID",
            "生命周期命令缺少持久化文件移动回执",
        )
    for effect in effects:
        try:
            detail = json.loads(_text(_row_value(effect, "detail_json")))
        except json.JSONDecodeError:
            detail = None
        if (
            _row_value(effect, "command_id") != command_id
            or _row_value(effect, "effect_type") != expected_effect_type
            or not _STABLE_REF_ID.fullmatch(_text(_row_value(effect, "effect_id")))
            or not _text(_row_value(effect, "effect_key"))
            or _row_value(effect, "state") != "completed"
            or _row_value(effect, "last_error") not in (None, "")
            or not _text(_row_value(effect, "completed_at"))
            or not isinstance(detail, dict)
        ):
            _reject(
                "DOCQA_STAGE_LIFECYCLE_COMMAND_INVALID",
                "生命周期文件移动回执不完整或未完成",
            )
    try:
        receipt = json.loads(_text(_row_value(command, "receipt_json")))
    except json.JSONDecodeError:
        receipt = None
    if (
        not isinstance(receipt, dict)
        or receipt.get("command_id") != command_id
        or receipt.get("command_type") != command_type
        or receipt.get("state") != "completed"
        or receipt.get("source_ids") != [_text(_row_value(projection, "source_id"))]
    ):
        _reject(
            "DOCQA_STAGE_LIFECYCLE_COMMAND_INVALID",
            "生命周期冻结回执与命令或来源不一致",
        )
    return command_id, linked_revoke_id


def _parse_authority_refs(
    exchange: Mapping[str, object],
    *,
    required_keys: frozenset[str],
) -> dict[str, str]:
    try:
        payload = json.loads(_text(_row_value(exchange, "authority_refs_json")))
    except json.JSONDecodeError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "动作账本的业务权威引用无效",
        ) from exc
    if not isinstance(payload, dict) or set(payload) != required_keys:
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "动作账本没有冻结合同要求的唯一权威编号集合",
        )
    normalized = {key: _text(value) for key, value in payload.items()}
    if any(not _STABLE_REF_ID.fullmatch(value) for value in normalized.values()):
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "动作账本含无效的业务权威编号",
        )
    return normalized


def _require_action_exchange(
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    stage_id: str,
    sequence_no: int,
    method: str,
    canonical_paths: frozenset[str],
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
    required_ref_keys: frozenset[str],
) -> tuple[dict[str, object], dict[str, str]]:
    if action_ledger is None:
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            f"{stage_id} 必须绑定服务器动作账本",
        )
    try:
        # A syntactically valid digest is not evidence that the persisted
        # exchange still matches the server response.  Recompute the whole
        # hash chain before consuming any stage-specific authority refs.
        action_ledger.verify_chain(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
        )
        exchange = action_ledger.read_api_exchange(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
            api_request_id,
        )
    except (DocQaActionLedgerError, sqlite3.DatabaseError, OSError, ValueError) as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "服务器动作账本不可验证",
        ) from exc
    if not isinstance(exchange, Mapping):
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "服务器动作账本没有该请求",
        )
    expected = {
        "stage_id": stage_id,
        "sequence_no": sequence_no,
        "api_request_id": api_request_id,
        "method": method,
        "sandbox_id": sandbox_id,
        "organization_id": organization_id,
        "client_id": client_id,
        "actor_id": actor_id,
        "outcome": "accepted",
    }
    status_code = _row_value(exchange, "status_code")
    if (
        any(_row_value(exchange, key) != value for key, value in expected.items())
        or (
            canonical_paths
            and _text(_row_value(exchange, "canonical_path")) not in canonical_paths
        )
        or isinstance(status_code, bool)
        or not isinstance(status_code, int)
        or status_code < 200
        or status_code >= 300
        or not _text(_row_value(exchange, "ui_action_id"))
        or not _HEX64.fullmatch(_text(_row_value(exchange, "request_sha256")))
        or not _HEX64.fullmatch(_text(_row_value(exchange, "response_sha256")))
        or not _HEX64.fullmatch(_text(_row_value(exchange, "receipt_hash")))
    ):
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "动作与冻结阶段、方法、路径、范围或响应摘要不一致",
        )
    return dict(exchange), _parse_authority_refs(
        exchange,
        required_keys=required_ref_keys,
    )


def _require_receipt_matches_document(
    receipt: object,
    *,
    document: Mapping[str, object],
    purpose: str,
    representation: str,
    answer_message_id: str | None = None,
    citation_id: str | None = None,
) -> None:
    expected = {
        "purpose": purpose,
        "representation": representation,
        "decision": "allow",
        "reasonCode": "ACTIVE_QUERYABLE",
        "documentId": document["documentId"],
        "evidenceId": (
            document["evidenceId"] if representation == "evidence_chunk" else None
        ),
        "sourceId": document["sourceId"],
        "sourceContentSha256": document["contentSha256"],
        "versionFamilyId": document["versionFamilyId"],
        "versionNumber": document["versionNumber"],
        "lifecycle": "ACTIVE",
        "lifecycleVersion": document["lifecycleVersion"],
        "versionState": "CURRENT",
        "queryable": True,
        "answerMessageId": answer_message_id,
        "citationId": citation_id,
    }
    if any(getattr(receipt, key, None) != value for key, value in expected.items()):
        _reject(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "动作读取资格与当前权威资料、回答或引用不一致",
        )


def _resolve_original_open_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    exchange, refs = _require_action_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id="DOCQA-LC-S04-OPEN-V1-ORIGINAL",
        sequence_no=4,
        method="GET",
        canonical_paths=frozenset(),
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
        required_ref_keys=frozenset({"document_id"}),
    )
    document_id = refs["document_id"]
    expected_path = (
        f"/api/v1/clients/{client_id}/documents/{document_id}/authorized-content"
    )
    if _text(_row_value(exchange, "canonical_path")) != expected_path:
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "原文动作没有绑定权威文档路径",
        )
    state = _resolve_activation_state(
        db,
        receipt_kind="V1_ORIGINAL_OPEN",
        version=1,
        required_lifecycle_version=1,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document = state["document"]
    assert isinstance(document, Mapping)
    if document["documentId"] != document_id:
        _reject(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "前台打开的不是当前 V1 权威文档",
        )
    try:
        receipt = require_document_authority_receipt(
            db,
            actor_scope={
                "actor_id": actor_id,
                "organization_id": organization_id,
                "sandbox_id": sandbox_id,
                "client_id": client_id,
            },
            scope_kind="organization",
            client_id=client_id,
            document_id=document_id,
            purpose="original_open",
            representation="original_bytes",
            expected_version_number=1,
        )
    except DocumentAuthorityError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "当前 V1 不能产生原文读取权威回执",
        ) from exc
    _require_receipt_matches_document(
        receipt,
        document=document,
        purpose="original_open",
        representation="original_bytes",
    )
    state["facts"].update(
        {
            "receiptKind": "V1_ORIGINAL_OPEN",
            "originalOpenEligible": True,
            "actionResponseSha256": _text(exchange["response_sha256"]),
        }
    )
    return state


_QUESTION_REF_KEYS = frozenset(
    {
        "document_id",
        "thread_id",
        "user_message_id",
        "answer_message_id",
        "analysis_run_id",
    }
)


def _require_v1_question_exchange(
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> tuple[dict[str, object], dict[str, str]]:
    return _require_action_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id="DOCQA-LC-S06-SEND-V1-QUESTION",
        sequence_no=6,
        method="POST",
        canonical_paths=frozenset(
            {f"/api/v1/clients/{client_id}/workspace/chat/start"}
        ),
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
        required_ref_keys=_QUESTION_REF_KEYS,
    )


def _resolve_question_rows(
    db: Any,
    *,
    refs: Mapping[str, str],
    client_id: str,
) -> tuple[Mapping[str, object], Mapping[str, object], Mapping[str, object]]:
    rows = db.fetchall(
        """
        SELECT
            run.id AS analysis_run_id,
            run.client_id,
            run.thread_id,
            run.user_message_id,
            run.assistant_message_id,
            run.question,
            run.status AS analysis_status,
            run.long_answer_status,
            user.role AS user_role,
            user.content AS user_content,
            user.status AS user_status,
            assistant.role AS answer_role,
            assistant.content AS answer_content,
            assistant.status AS answer_status,
            assistant.evidence_json,
            assistant.retrieval_summary_json
        FROM client_analysis_runs run
        JOIN chat_threads thread
          ON thread.id = run.thread_id AND thread.client_id = run.client_id
        JOIN chat_messages user
          ON user.id = run.user_message_id AND user.thread_id = run.thread_id
        JOIN chat_messages assistant
          ON assistant.id = run.assistant_message_id
         AND assistant.thread_id = run.thread_id
        WHERE run.id = ?
          AND run.client_id = ?
          AND run.thread_id = ?
          AND run.user_message_id = ?
          AND run.assistant_message_id = ?
        """,
        (
            refs["analysis_run_id"],
            client_id,
            refs["thread_id"],
            refs["user_message_id"],
            refs["answer_message_id"],
        ),
    )
    if len(rows) != 1:
        _reject(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "聊天动作没有唯一绑定的提问、回答和分析运行",
        )
    row = rows[0]
    expected = {
        "analysis_run_id": refs["analysis_run_id"],
        "client_id": client_id,
        "thread_id": refs["thread_id"],
        "user_message_id": refs["user_message_id"],
        "assistant_message_id": refs["answer_message_id"],
        "user_role": "user",
        "user_status": "success",
        "answer_role": "assistant",
    }
    if (
        any(_row_value(row, key) != value for key, value in expected.items())
        or not _text(_row_value(row, "question"))
        or _text(_row_value(row, "question"))
        != _text(_row_value(row, "user_content"))
    ):
        _reject(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "聊天动作的身份、范围或提问正文发生错配",
        )
    try:
        retrieval = json.loads(_text(_row_value(row, "retrieval_summary_json")) or "{}")
    except json.JSONDecodeError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "聊天动作的资料授权回执格式无效",
        ) from exc
    if not isinstance(retrieval, dict):
        _reject(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "聊天动作缺少资料授权回执",
        )
    working = retrieval.get("workingDocumentReceipt")
    if (
        not isinstance(working, dict)
        or working.get("decision") != "accepted"
        or working.get("executionAllowed") is not True
        or working.get("requestedIds") != [refs["document_id"]]
        or working.get("acceptedIds") != [refs["document_id"]]
        or working.get("rejectedItems") != []
    ):
        _reject(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "提问没有绑定唯一、已授权的 V1 工作资料",
        )
    return row, retrieval, working


def _require_lab_model_boundary(
    retrieval: Mapping[str, object],
    *,
    authority: LabRuntimeAuthority,
    refs: Mapping[str, str],
    client_id: str,
    sandbox_id: str,
    organization_id: str,
) -> dict[str, object]:
    boundary = retrieval.get("labModelBoundary")
    if not isinstance(boundary, dict):
        _reject(
            "DOCQA_STAGE_MODEL_BOUNDARY_NOT_AUTHORITATIVE",
            "回答缺少已接入运行链的模型输入清单和精确请求封印",
        )
    expected = {
        "contractVersion": "yiyu.run004-lab-model-boundary-receipt.v1",
        "runtimeRunId": authority.runtime_run_id,
        "projectionId": refs["answer_message_id"],
        "transport": "IN_PROCESS_DETERMINISTIC_EXACT_BYTES",
        "externalModelsEnabled": False,
    }
    if any(boundary.get(key) != value for key, value in expected.items()):
        _reject(
            "DOCQA_STAGE_MODEL_BOUNDARY_NOT_AUTHORITATIVE",
            "回答的模型边界回执与当前运行、投影或零外部模型策略不一致",
        )
    if boundary.get("scope") != {
        "clientId": client_id,
        "sandboxId": sandbox_id,
        "organizationId": organization_id,
    }:
        _reject(
            "DOCQA_STAGE_MODEL_BOUNDARY_NOT_AUTHORITATIVE",
            "回答的模型输入清单越过当前客户、沙箱或组织范围",
        )
    manifest_receipt = boundary.get("inputManifest")
    provider_binding = boundary.get("providerCallBinding")
    provider_request = boundary.get("providerRequest")
    provider_attempt = boundary.get("providerAttempt")
    if not all(
        isinstance(item, dict)
        for item in (
            manifest_receipt,
            provider_binding,
            provider_request,
            provider_attempt,
        )
    ):
        _reject(
            "DOCQA_STAGE_MODEL_BOUNDARY_NOT_AUTHORITATIVE",
            "回答的模型输入、请求或真实响应观察回执不完整",
        )
    assert isinstance(manifest_receipt, dict)
    assert isinstance(provider_binding, dict)
    assert isinstance(provider_request, dict)
    assert isinstance(provider_attempt, dict)
    manifest = manifest_receipt.get("manifest")
    manifest_sha = _text(manifest_receipt.get("manifestSha256"))
    if (
        not isinstance(manifest, dict)
        or manifest.get("contractVersion") != "PROJECTION-INPUT-MANIFEST-RECEIPT-v3"
        or manifest.get("projectionId") != refs["answer_message_id"]
        or manifest.get("purpose") != "source_grounded_answer"
        or manifest.get("scope") != boundary["scope"]
        or manifest.get("readyForProvider") is not True
        or not _HEX64.fullmatch(manifest_sha)
    ):
        _reject(
            "DOCQA_STAGE_MODEL_BOUNDARY_NOT_AUTHORITATIVE",
            "回答的 v3 输入清单没有绑定当前来源回答",
        )
    prompt_meta = manifest.get("prompt")
    if (
        not isinstance(prompt_meta, dict)
        or prompt_meta.get("messageId") != refs["user_message_id"]
        or not _HEX64.fullmatch(_text(prompt_meta.get("messageVersion")))
    ):
        _reject(
            "DOCQA_STAGE_MODEL_BOUNDARY_NOT_AUTHORITATIVE",
            "回答的 v3 输入清单没有绑定唯一用户问题版本",
        )
    request_hash = _text(provider_request.get("requestReceiptSha256"))
    wire_hash = _text(provider_request.get("wireSha256"))
    attempt_hash = _text(provider_attempt.get("attemptReceiptSha256"))
    if (
        provider_binding.get("manifestSha256") != manifest_sha
        or provider_binding.get("exactRequestSha256") != wire_hash
        or provider_request.get("providerProfileId") != "run004-local-deterministic"
        or provider_request.get("model") != "run004-deterministic-grounded-answer-v1"
        or provider_attempt.get("requestReceiptSha256") != request_hash
        or provider_attempt.get("wireSha256") != wire_hash
        or provider_attempt.get("outcome") != "complete"
        or provider_attempt.get("streamTerminalState") != "complete"
        or not all(
            _HEX64.fullmatch(value)
            for value in (request_hash, wire_hash, attempt_hash)
        )
    ):
        _reject(
            "DOCQA_STAGE_MODEL_BOUNDARY_NOT_AUTHORITATIVE",
            "回答的精确请求、响应观察和输入清单不能互相复算",
        )
    return {
        "manifestSha256": manifest_sha,
        "requestReceiptSha256": request_hash,
        "attemptReceiptSha256": attempt_hash,
        "wireSha256": wire_hash,
    }


def _resolve_v1_question_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    exchange, refs = _require_v1_question_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    activation = _resolve_activation_state(
        db,
        receipt_kind="V1_QUESTION_COMMAND",
        version=1,
        required_lifecycle_version=1,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document = activation["document"]
    assert isinstance(document, Mapping)
    if document["documentId"] != refs["document_id"]:
        _reject(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "提问绑定的不是当前 V1 权威文档",
        )
    row, _, _ = _resolve_question_rows(db, refs=refs, client_id=client_id)
    analysis_status = _text(_row_value(row, "analysis_status"))
    if analysis_status not in {"queued", "running", "completed"}:
        _reject(
            "DOCQA_STAGE_QUESTION_NOT_ACCEPTED",
            "提问没有进入可执行的服务器状态",
        )
    return {
        "answerMessageId": refs["answer_message_id"],
        "commandId": refs["analysis_run_id"],
        "document": document,
        "facts": {
            "receiptKind": "V1_QUESTION_COMMAND",
            "questionAccepted": True,
            "answerSuccessClaimed": False,
            "analysisStatus": analysis_status,
            "threadId": refs["thread_id"],
            "userMessageId": refs["user_message_id"],
            "actionResponseSha256": _text(exchange["response_sha256"]),
        },
    }


def _parse_answer_citations(
    row: Mapping[str, object] | Any,
) -> list[dict[str, object]]:
    try:
        evidence = json.loads(_text(_row_value(row, "evidence_json")))
    except json.JSONDecodeError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "回答引用清单格式无效",
        ) from exc
    if not isinstance(evidence, list) or not evidence:
        _reject(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "回答没有任何权威引用",
        )
    citations = [item for item in evidence if isinstance(item, dict)]
    if len(citations) != len(evidence):
        _reject(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "回答引用清单含畸形项目",
        )
    return citations


def _resolve_v1_answer_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    exchange, refs = _require_v1_question_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    activation = _resolve_activation_state(
        db,
        receipt_kind="V1_ANSWER",
        version=1,
        required_lifecycle_version=1,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document = activation["document"]
    assert isinstance(document, Mapping)
    if document["documentId"] != refs["document_id"]:
        _reject(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "回答绑定的不是当前 V1 权威文档",
        )
    row, retrieval, _ = _resolve_question_rows(db, refs=refs, client_id=client_id)
    if (
        _row_value(row, "analysis_status") != "completed"
        or _row_value(row, "long_answer_status") != "ready"
        or _row_value(row, "answer_status") != "success"
        or not _text(_row_value(row, "answer_content"))
    ):
        _reject(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "提问已接收不能冒充非空回答成功",
        )
    citations = _parse_answer_citations(row)
    model_boundary = _require_lab_model_boundary(
        retrieval,
        authority=authority,
        refs=refs,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    evidence_id = _text(document["evidenceId"])
    matches = [
        item
        for item in citations
        if _text(item.get("documentId")) == refs["document_id"]
        and _text(item.get("chunkId")) == evidence_id
        and _STABLE_REF_ID.fullmatch(_text(item.get("id")))
    ]
    if len(matches) != 1:
        _reject(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "回答没有唯一引用当前 V1 权威证据",
        )
    citation_id = _text(matches[0]["id"])
    try:
        receipt = require_document_authority_receipt(
            db,
            actor_scope={
                "actor_id": actor_id,
                "organization_id": organization_id,
                "sandbox_id": sandbox_id,
                "client_id": client_id,
            },
            scope_kind="organization",
            client_id=client_id,
            document_id=refs["document_id"],
            purpose="citation",
            representation="evidence_chunk",
            evidence_id=evidence_id,
            answer_message_id=refs["answer_message_id"],
            citation_id=citation_id,
            expected_version_number=1,
        )
    except DocumentAuthorityError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "回答引用不能产生权威资料回执",
        ) from exc
    _require_receipt_matches_document(
        receipt,
        document=document,
        purpose="citation",
        representation="evidence_chunk",
        answer_message_id=refs["answer_message_id"],
        citation_id=citation_id,
    )
    return {
        "answerMessageId": refs["answer_message_id"],
        "commandId": refs["analysis_run_id"],
        "document": document,
        "facts": {
            "receiptKind": "V1_ANSWER",
            "answerPublished": True,
            "answerNonEmpty": True,
            "citationCount": len(citations),
            "citationId": citation_id,
            "questionApiRequestId": api_request_id,
            "questionResponseSha256": _text(exchange["response_sha256"]),
            "modelBoundary": model_boundary,
        },
    }


_CITATION_REF_KEYS = frozenset(
    {"document_id", "answer_message_id", "citation_id", "evidence_id"}
)


def _find_v1_question_request_for_answer(
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    answer_message_id: str,
) -> str:
    if action_ledger is None:
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "引用动作缺少前序问题动作账本",
        )
    try:
        chain = action_ledger.read_chain(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
        )
        action_ledger.verify_chain(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
        )
    except (DocQaActionLedgerError, sqlite3.DatabaseError, OSError, ValueError) as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "引用动作的前序动作链不可验证",
        ) from exc
    matches: list[str] = []
    for exchange in chain:
        if _row_value(exchange, "stage_id") != "DOCQA-LC-S06-SEND-V1-QUESTION":
            continue
        try:
            refs = _parse_authority_refs(
                exchange,
                required_keys=_QUESTION_REF_KEYS,
            )
        except DocQaStageAuthorityResolutionError:
            continue
        if refs["answer_message_id"] == answer_message_id:
            matches.append(_text(_row_value(exchange, "api_request_id")))
    if len(matches) != 1 or not _REQUEST_ID.fullmatch(matches[0]):
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "引用不能唯一追溯到前序问题动作",
        )
    return matches[0]


def _resolve_v1_citation_open_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    exchange, refs = _require_action_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id="DOCQA-LC-S08-OPEN-V1-CITATION",
        sequence_no=8,
        method="GET",
        canonical_paths=frozenset(),
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
        required_ref_keys=_CITATION_REF_KEYS,
    )
    expected_path = (
        f"/api/v1/clients/{client_id}/documents/{refs['document_id']}"
        "/authorized-content"
    )
    if _text(_row_value(exchange, "canonical_path")) != expected_path:
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "引用打开动作没有绑定精确文档路径",
        )
    question_request_id = _find_v1_question_request_for_answer(
        action_ledger=action_ledger,
        authority=authority,
        answer_message_id=refs["answer_message_id"],
    )
    answer = _resolve_v1_answer_state(
        db,
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=question_request_id,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document = answer["document"]
    facts = answer["facts"]
    assert isinstance(document, Mapping) and isinstance(facts, Mapping)
    if (
        refs["document_id"] != document["documentId"]
        or refs["evidence_id"] != document["evidenceId"]
        or refs["answer_message_id"] != answer["answerMessageId"]
        or refs["citation_id"] != facts["citationId"]
    ):
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "打开的引用与前序权威回答不一致",
        )
    try:
        receipt = require_document_authority_receipt(
            db,
            actor_scope={
                "actor_id": actor_id,
                "organization_id": organization_id,
                "sandbox_id": sandbox_id,
                "client_id": client_id,
            },
            scope_kind="organization",
            client_id=client_id,
            document_id=refs["document_id"],
            purpose="citation",
            representation="evidence_chunk",
            evidence_id=refs["evidence_id"],
            answer_message_id=refs["answer_message_id"],
            citation_id=refs["citation_id"],
            expected_version_number=1,
        )
    except DocumentAuthorityError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "当前引用不能产生读取权威回执",
        ) from exc
    _require_receipt_matches_document(
        receipt,
        document=document,
        purpose="citation",
        representation="evidence_chunk",
        answer_message_id=refs["answer_message_id"],
        citation_id=refs["citation_id"],
    )
    return {
        "answerMessageId": refs["answer_message_id"],
        "commandId": question_request_id,
        "document": document,
        "facts": {
            "receiptKind": "V1_CITATION_OPEN",
            "citationOpenEligible": True,
            "citationId": refs["citation_id"],
            "questionApiRequestId": question_request_id,
            "actionResponseSha256": _text(exchange["response_sha256"]),
        },
    }


def _require_lifecycle_projection_state(
    projection: Mapping[str, object],
    *,
    source_status: str,
    lifecycle_version: int,
    searchable: int,
) -> None:
    expected = {
        "source_status": source_status,
        "lifecycle_version": lifecycle_version,
        "document_status": source_status,
        "document_searchable": searchable,
        "v2_status": source_status,
        "v2_searchable": searchable,
    }
    if any(_row_value(projection, key) != value for key, value in expected.items()):
        _reject(
            "DOCQA_STAGE_LIFECYCLE_PROJECTION_INVALID",
            "来源、文档和二代投影的生命周期或可查询状态不一致",
        )


def _require_lifecycle_action(
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    stage_id: str,
    sequence_no: int,
    method: str,
    path: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    exchange, _ = _require_action_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id=stage_id,
        sequence_no=sequence_no,
        method=method,
        canonical_paths=frozenset({path}),
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
        required_ref_keys=frozenset(),
    )
    return exchange


def _resolve_v1_revoke_request_state(
    db: Any,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    state = _resolve_activation_state(
        db,
        receipt_kind="V1_REVOKE_REQUEST",
        version=1,
        required_lifecycle_version=1,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document = state["document"]
    assert isinstance(document, Mapping)
    state["facts"] = {
        "receiptKind": "V1_REVOKE_REQUEST",
        "preflightEligible": True,
        "targetSourceId": document["sourceId"],
    }
    return state


def _resolve_v1_revoke_command_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    projection, evidence_id = _resolve_v1_lifecycle_projection(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document_id = _text(_row_value(projection, "document_id"))
    _require_lifecycle_action(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id="DOCQA-LC-S10-CONFIRM-V1-REVOKE",
        sequence_no=10,
        method="DELETE",
        path=f"/api/v1/clients/{client_id}/documents/{document_id}",
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    _require_lifecycle_projection_state(
        projection,
        source_status="revoked",
        lifecycle_version=2,
        searchable=0,
    )
    command_id, _ = _resolve_lifecycle_command(
        db,
        projection=projection,
        command_type="revoke",
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    return {
        "answerMessageId": None,
        "commandId": command_id,
        "document": _lifecycle_document(
            projection,
            evidence_id=evidence_id,
            lifecycle="REVOKED",
            lifecycle_version=2,
            queryable=False,
        ),
        "facts": {
            "receiptKind": "V1_REVOKE_COMMAND",
            "lifecycleCommandId": command_id,
            "sourceQueryable": False,
            "documentsQueryable": False,
            "v2Queryable": False,
            "knowledgeQueryable": False,
            "vectorQueryable": False,
        },
    }


def _find_prior_v1_citation_exchange(
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> tuple[dict[str, object], dict[str, str]]:
    if action_ledger is None:
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "撤销后的引用检查缺少前序引用动作链",
        )
    try:
        chain = action_ledger.read_chain(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
        )
        action_ledger.verify_chain(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
        )
    except (DocQaActionLedgerError, sqlite3.DatabaseError, OSError, ValueError) as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "撤销后的引用检查无法验证前序动作链",
        ) from exc
    request_ids = [
        _text(_row_value(exchange, "api_request_id"))
        for exchange in chain
        if _row_value(exchange, "stage_id") == "DOCQA-LC-S08-OPEN-V1-CITATION"
    ]
    if len(request_ids) != 1 or not _REQUEST_ID.fullmatch(request_ids[0]):
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "撤销后的引用不能唯一追溯到 S08",
        )
    return _require_action_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=request_ids[0],
        stage_id="DOCQA-LC-S08-OPEN-V1-CITATION",
        sequence_no=8,
        method="GET",
        canonical_paths=frozenset(),
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
        required_ref_keys=_CITATION_REF_KEYS,
    )


def _resolve_v1_revoked_citation_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    causal_api_request_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    revoked = _resolve_v1_revoke_command_state(
        db,
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=causal_api_request_id,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    _, refs = _find_prior_v1_citation_exchange(
        action_ledger=action_ledger,
        authority=authority,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document = revoked["document"]
    assert isinstance(document, Mapping)
    if (
        refs["document_id"] != document["documentId"]
        or refs["evidence_id"] != document["evidenceId"]
    ):
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "被禁用的旧引用与撤销的 V1 文档不一致",
        )
    return {
        "answerMessageId": refs["answer_message_id"],
        "commandId": revoked["commandId"],
        "document": document,
        "facts": {
            "receiptKind": "V1_REVOKED_CITATION",
            "citationDisabled": True,
            "disabledReason": "SOURCE_REVOKED",
            "sourceQueryable": False,
            "documentsQueryable": False,
            "v2Queryable": False,
            "knowledgeQueryable": False,
            "vectorQueryable": False,
        },
    }


def _resolve_v1_trash_locate_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    projection, evidence_id = _resolve_v1_lifecycle_projection(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    _require_lifecycle_action(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id="DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1",
        sequence_no=12,
        method="GET",
        path=f"/api/v1/clients/{client_id}/documents/recoverable",
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    _require_lifecycle_projection_state(
        projection,
        source_status="revoked",
        lifecycle_version=2,
        searchable=0,
    )
    command_id, _ = _resolve_lifecycle_command(
        db,
        projection=projection,
        command_type="revoke",
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    if not _text(_row_value(projection, "retention_until")):
        _reject(
            "DOCQA_STAGE_LIFECYCLE_PROJECTION_INVALID",
            "暂存区文档缺少可恢复保留期限",
        )
    return {
        "answerMessageId": None,
        "commandId": command_id,
        "document": _lifecycle_document(
            projection,
            evidence_id=evidence_id,
            lifecycle="REVOKED",
            lifecycle_version=2,
            queryable=False,
        ),
        "facts": {
            "receiptKind": "V1_TRASH_LOCATE",
            "trashedDocumentLocated": True,
            "trashLifecycle": "REVOKED",
        },
    }


def _resolve_v1_restore_command_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    projection, evidence_id = _resolve_v1_lifecycle_projection(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document_id = _text(_row_value(projection, "document_id"))
    _require_lifecycle_action(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id="DOCQA-LC-S13-RESTORE-V1",
        sequence_no=13,
        method="POST",
        path=f"/api/v1/clients/{client_id}/documents/{document_id}/restore",
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    _require_lifecycle_projection_state(
        projection,
        source_status="active",
        lifecycle_version=3,
        searchable=1,
    )
    command_id, _ = _resolve_lifecycle_command(
        db,
        projection=projection,
        command_type="restore",
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    # S13 records the exact revoked generation that the restore command consumed.
    document = _lifecycle_document(
        projection,
        evidence_id=evidence_id,
        lifecycle="REVOKED",
        lifecycle_version=2,
        queryable=False,
    )
    return {
        "answerMessageId": None,
        "commandId": command_id,
        "document": document,
        "facts": {
            "receiptKind": "V1_RESTORE_COMMAND",
            "restoreSubmitted": True,
            "commandAccepted": True,
            "targetDocumentId": document_id,
        },
    }


def _resolve_v1_restored_activation_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    causal_api_request_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    restore = _resolve_v1_restore_command_state(
        db,
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=causal_api_request_id,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    state = _resolve_activation_state(
        db,
        receipt_kind="V1_RESTORED_ACTIVATION",
        version=1,
        required_lifecycle_version=3,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    restored_document = restore["document"]
    active_document = state["document"]
    assert isinstance(restored_document, Mapping) and isinstance(active_document, Mapping)
    for key in (
        "documentId",
        "evidenceId",
        "sourceId",
        "contentSha256",
        "versionFamilyId",
        "versionNumber",
    ):
        if restored_document[key] != active_document[key]:
            _reject(
                "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
                "S14 激活文档与 S13 恢复目标不是同一稳定身份",
            )
    state["commandId"] = restore["commandId"]
    return state


def _require_versioned_import_action_exchange(
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    stage_id: str,
    sequence_no: int,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> tuple[dict[str, object], str]:
    exchange, refs = _require_action_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id=stage_id,
        sequence_no=sequence_no,
        method="POST",
        canonical_paths=frozenset({"/api/v1/imports"}),
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
        required_ref_keys=frozenset({"import_id"}),
    )
    return exchange, refs["import_id"]


def _resolve_v2_import_command_state(
    db: Any,
    *,
    import_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    """S20 is an accepted changed-content command, never final success."""

    attempts = db.fetchall(
        """
        SELECT document_id, client_id, organization_id, sandbox_id, actor_id,
               state, source_content_hash
          FROM import_activation_attempts
         WHERE client_id=? AND organization_id=? AND sandbox_id=?
           AND source_content_hash=? AND state='committed'
         ORDER BY generation, attempt_id
        """,
        (client_id, organization_id, sandbox_id, V1_CONTENT_SHA256),
    )
    if len(attempts) != 1:
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "S20 不能唯一确定恢复后 V1 的稳定前身编号",
        )
    predecessor = attempts[0]
    expected = {
        "client_id": client_id,
        "organization_id": organization_id,
        "sandbox_id": sandbox_id,
        "actor_id": actor_id,
        "state": "committed",
        "source_content_hash": V1_CONTENT_SHA256,
    }
    predecessor_id = _text(_row_value(predecessor, "document_id"))
    if (
        any(_row_value(predecessor, key) != value for key, value in expected.items())
        or not _STABLE_REF_ID.fullmatch(predecessor_id)
    ):
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "S20 的 V1 前身身份或固定实验范围不一致",
        )
    return {
        "answerMessageId": None,
        "commandId": import_id,
        "document": None,
        "facts": {
            "receiptKind": "IMPORT_V2_COMMAND",
            "commandAccepted": True,
            "fixturePayloadSha256": V2_CONTENT_SHA256,
            "dedupSkipped": False,
            "importedCountClaimedAsFinal": False,
            "processedCountClaimedAsFinal": False,
            # This is the frozen V1 stable identity expected by S21.  S21
            # independently re-resolves it from the committed activation row.
            "predecessorDocumentId": predecessor_id,
        },
    }


def _require_v2_predecessor_identity(
    db: Any,
    *,
    document: Mapping[str, object],
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> tuple[str, str]:
    """Bind V2 to the one committed restored-V1 stable identity.

    The document-authority service proves that the predecessor is in the same
    version family and is no longer current.  This resolver additionally ties
    that predecessor back to the exact synthetic V1 activation identity.  A
    same-name row, a revoked unrelated source, or a dedup merge therefore
    cannot stand in for the V1 used earlier in this chain.
    """

    attempts = db.fetchall(
        """
        SELECT attempt_id, import_id, client_id, document_id, organization_id,
               sandbox_id, actor_id, state, source_registry_id, v2_document_id,
               knowledge_document_id, source_content_hash
          FROM import_activation_attempts
         WHERE client_id=? AND organization_id=? AND sandbox_id=?
           AND source_content_hash=? AND state='committed'
         ORDER BY generation, attempt_id
        """,
        (client_id, organization_id, sandbox_id, V1_CONTENT_SHA256),
    )
    if len(attempts) != 1:
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "V2 没有唯一可追溯的 V1 激活前身",
        )
    predecessor = attempts[0]
    expected = {
        "client_id": client_id,
        "organization_id": organization_id,
        "sandbox_id": sandbox_id,
        "actor_id": actor_id,
        "state": "committed",
        "source_content_hash": V1_CONTENT_SHA256,
        "document_id": document["predecessorDocumentId"],
    }
    if any(_row_value(predecessor, key) != value for key, value in expected.items()):
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "V2 前身不是恢复后链路中的同一个 V1 稳定身份",
        )
    predecessor_id = _text(_row_value(predecessor, "document_id"))
    current_attempts = db.fetchall(
        """
        SELECT attempt_id, import_id, client_id, document_id, organization_id, sandbox_id,
               actor_id, state, source_registry_id, v2_document_id,
               knowledge_document_id, source_content_hash
          FROM import_activation_attempts
         WHERE client_id=? AND organization_id=? AND sandbox_id=?
           AND source_content_hash=? AND state='committed'
         ORDER BY generation, attempt_id
        """,
        (client_id, organization_id, sandbox_id, V2_CONTENT_SHA256),
    )
    if len(current_attempts) != 1:
        _reject(
            "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS",
            "V2 没有唯一已提交的独立激活身份",
        )
    current = current_attempts[0]
    current_expected = {
        "client_id": client_id,
        "organization_id": organization_id,
        "sandbox_id": sandbox_id,
        "actor_id": actor_id,
        "state": "committed",
        "source_content_hash": V2_CONTENT_SHA256,
        "document_id": document["documentId"],
        "source_registry_id": document["sourceId"],
    }
    if any(_row_value(current, key) != value for key, value in current_expected.items()):
        _reject(
            "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS",
            "V2 当前权威回执与已提交激活身份不一致",
        )
    current_import_id = _text(_row_value(current, "import_id"))
    if (
        not _STABLE_REF_ID.fullmatch(predecessor_id)
        or not _STABLE_REF_ID.fullmatch(current_import_id)
        or predecessor_id == document["documentId"]
        or any(
            _text(_row_value(predecessor, key))
            == _text(_row_value(current, key))
            for key in (
                "source_registry_id",
                "v2_document_id",
                "knowledge_document_id",
            )
        )
    ):
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "V2 被同名去重吞并，或与 V1 复用了不应复用的版本身份",
        )
    return predecessor_id, current_import_id


def _require_v2_import_action_in_chain(
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    import_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> str:
    """Prove that a V2 consumer descends from the exact S20 command.

    S21 is a read-only activation observation, so later consumers cannot rely
    on a mutable "latest V2" lookup alone.  They must be able to replay the
    unique persisted S20 command whose stable import ID produced the current
    activation attempt.
    """

    if action_ledger is None:
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "V2 消费链缺少 S20 导入动作账本",
        )
    try:
        action_ledger.verify_chain(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
        )
        chain = action_ledger.read_chain(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
        )
    except (DocQaActionLedgerError, sqlite3.DatabaseError, OSError, ValueError) as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "V2 的 S20 导入动作链不可验证",
        ) from exc
    candidates: list[str] = []
    for exchange in chain:
        if _row_value(exchange, "stage_id") != (
            "DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2"
        ):
            continue
        try:
            refs = _parse_authority_refs(
                exchange,
                required_keys=frozenset({"import_id"}),
            )
        except DocQaStageAuthorityResolutionError:
            continue
        if refs["import_id"] == import_id:
            candidates.append(_text(_row_value(exchange, "api_request_id")))
    if len(candidates) != 1 or not _REQUEST_ID.fullmatch(candidates[0]):
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "当前 V2 激活不能唯一追溯到相同导入编号的 S20 动作",
        )
    _, resolved_import_id = _require_versioned_import_action_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=candidates[0],
        stage_id="DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2",
        sequence_no=20,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    if resolved_import_id != import_id:
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "当前 V2 激活与 S20 的稳定导入编号不一致",
        )
    return candidates[0]


def _resolve_versioned_original_open_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    stage_id: str,
    sequence_no: int,
    receipt_kind: str,
    version: int,
    lifecycle_version: int,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    exchange, refs = _require_action_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id=stage_id,
        sequence_no=sequence_no,
        method="GET",
        canonical_paths=frozenset(),
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
        required_ref_keys=frozenset({"document_id"}),
    )
    expected_path = (
        f"/api/v1/clients/{client_id}/documents/{refs['document_id']}"
        "/authorized-content"
    )
    if _text(_row_value(exchange, "canonical_path")) != expected_path:
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "原文打开动作没有绑定精确文档路径",
        )
    state = _resolve_activation_state(
        db,
        receipt_kind=receipt_kind,
        version=version,
        required_lifecycle_version=lifecycle_version,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document = state["document"]
    assert isinstance(document, Mapping)
    if document["documentId"] != refs["document_id"]:
        _reject(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "前台打开的原文与当前权威版本不是同一稳定身份",
        )
    if version == 2:
        _, import_id = _require_v2_predecessor_identity(
            db,
            document=document,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            actor_id=actor_id,
        )
        _require_v2_import_action_in_chain(
            action_ledger=action_ledger,
            authority=authority,
            import_id=import_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            actor_id=actor_id,
        )
    try:
        receipt = require_document_authority_receipt(
            db,
            actor_scope={
                "actor_id": actor_id,
                "organization_id": organization_id,
                "sandbox_id": sandbox_id,
                "client_id": client_id,
            },
            scope_kind="organization",
            client_id=client_id,
            document_id=refs["document_id"],
            purpose="original_open",
            representation="original_bytes",
            expected_version_number=version,
        )
    except DocumentAuthorityError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "当前版本不能产生原文读取权威回执",
        ) from exc
    _require_receipt_matches_document(
        receipt,
        document=document,
        purpose="original_open",
        representation="original_bytes",
    )
    state["facts"] = {
        "receiptKind": receipt_kind,
        "opened": True,
        "openedDocumentId": document["documentId"],
        "openedContentSha256": document["contentSha256"],
    }
    return state


def _require_versioned_question_exchange(
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    stage_id: str,
    sequence_no: int,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> tuple[dict[str, object], dict[str, str]]:
    return _require_action_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id=stage_id,
        sequence_no=sequence_no,
        method="POST",
        canonical_paths=frozenset(
            {f"/api/v1/clients/{client_id}/workspace/chat/start"}
        ),
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
        required_ref_keys=_QUESTION_REF_KEYS,
    )


def _resolve_versioned_question_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    stage_id: str,
    sequence_no: int,
    receipt_kind: str,
    version: int,
    lifecycle_version: int,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    exchange, refs = _require_versioned_question_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id=stage_id,
        sequence_no=sequence_no,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    activation = _resolve_activation_state(
        db,
        receipt_kind=receipt_kind,
        version=version,
        required_lifecycle_version=lifecycle_version,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document = activation["document"]
    assert isinstance(document, Mapping)
    if document["documentId"] != refs["document_id"]:
        _reject(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "提问绑定的不是当前权威文档版本",
        )
    if version == 2:
        _, import_id = _require_v2_predecessor_identity(
            db,
            document=document,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            actor_id=actor_id,
        )
        _require_v2_import_action_in_chain(
            action_ledger=action_ledger,
            authority=authority,
            import_id=import_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            actor_id=actor_id,
        )
    row, retrieval, _ = _resolve_question_rows(db, refs=refs, client_id=client_id)
    analysis_status = _text(_row_value(row, "analysis_status"))
    if analysis_status not in {"queued", "running", "completed"}:
        _reject(
            "DOCQA_STAGE_QUESTION_NOT_ACCEPTED",
            "提问没有进入可执行的服务器状态",
        )
    return {
        "answerMessageId": refs["answer_message_id"],
        "commandId": refs["analysis_run_id"],
        "document": document,
        "facts": {
            "receiptKind": receipt_kind,
            "chatRequestAccepted": True,
            "workingDocumentAccepted": True,
            "externalModelUsed": False,
        },
    }


def _resolve_versioned_attach_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    stage_id: str,
    sequence_no: int,
    receipt_kind: str,
    version: int,
    lifecycle_version: int,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    """Bind a visible attachment to one persisted server authorization receipt."""

    _, refs = _require_action_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id=stage_id,
        sequence_no=sequence_no,
        method="POST",
        canonical_paths=frozenset(
            {
                f"/api/v1/clients/{client_id}/workspace/"
                "working-documents/authorize"
            }
        ),
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
        required_ref_keys=_ATTACH_REF_KEYS,
    )
    if (
        not _HEX64.fullmatch(refs["scope_hash"])
        or not _HEX64.fullmatch(refs["authority_hash"])
        or not _HEX64.fullmatch(refs["source_versions_hash"])
    ):
        _reject(
            "DOCQA_STAGE_WORKING_DOCUMENT_NOT_AUTHORIZED",
            "工作资料授权回执的范围、权威摘要或生命周期不一致",
        )
    activation = _resolve_activation_state(
        db,
        receipt_kind=receipt_kind,
        version=version,
        required_lifecycle_version=lifecycle_version,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document = activation["document"]
    assert isinstance(document, Mapping)
    if document["documentId"] != refs["document_id"]:
        _reject(
            "DOCQA_STAGE_WORKING_DOCUMENT_NOT_AUTHORIZED",
            "前台加入的不是当前生命周期中的唯一权威文档",
        )
    try:
        active_receipt = require_active_queryable_document(
            db,
            actor_scope={
                "actor_id": actor_id,
                "organization_id": organization_id,
                "sandbox_id": sandbox_id,
                "client_id": client_id,
            },
            client_id=client_id,
            document_id=refs["document_id"],
            expected_version_number=version,
        )
        current_source_versions_hash = canonical_lifecycle_versions_sha256(
            active_receipt.source_versions
        )
    except (ActiveQueryableError, TypeError, ValueError) as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_WORKING_DOCUMENT_NOT_AUTHORIZED",
            "当前资料不能重建唯一的来源生命周期授权回执",
        ) from exc
    if current_source_versions_hash != refs["source_versions_hash"]:
        _reject(
            "DOCQA_STAGE_WORKING_DOCUMENT_NOT_AUTHORIZED",
            "工作资料授权后的来源生命周期已经变化",
        )
    if version == 2:
        _, import_id = _require_v2_predecessor_identity(
            db,
            document=document,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            actor_id=actor_id,
        )
        _require_v2_import_action_in_chain(
            action_ledger=action_ledger,
            authority=authority,
            import_id=import_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            actor_id=actor_id,
        )
    return {
        "answerMessageId": None,
        "commandId": api_request_id,
        "document": document,
        "facts": {
            "receiptKind": receipt_kind,
            "workingDocumentAccepted": True,
            "acceptedDocumentId": document["documentId"],
        },
    }


def _resolve_versioned_answer_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    question_stage_id: str,
    question_sequence_no: int,
    receipt_kind: str,
    version: int,
    lifecycle_version: int,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    question = _resolve_versioned_question_state(
        db,
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id=question_stage_id,
        sequence_no=question_sequence_no,
        receipt_kind=receipt_kind,
        version=version,
        lifecycle_version=lifecycle_version,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    exchange, refs = _require_versioned_question_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id=question_stage_id,
        sequence_no=question_sequence_no,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document = question["document"]
    assert isinstance(document, Mapping)
    row, retrieval, _ = _resolve_question_rows(db, refs=refs, client_id=client_id)
    if (
        _row_value(row, "analysis_status") != "completed"
        or _row_value(row, "long_answer_status") != "ready"
        or _row_value(row, "answer_status") != "success"
        or not _text(_row_value(row, "answer_content"))
    ):
        _reject(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "已接收提问不能冒充非空回答成功",
        )
    citations = _parse_answer_citations(row)
    model_boundary = _require_lab_model_boundary(
        retrieval,
        authority=authority,
        refs=refs,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    evidence_id = _text(document["evidenceId"])
    matches = [
        item
        for item in citations
        if _text(item.get("documentId")) == refs["document_id"]
        and _text(item.get("chunkId")) == evidence_id
        and _STABLE_REF_ID.fullmatch(_text(item.get("id")))
    ]
    if len(matches) != 1:
        _reject(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "回答没有唯一引用当前权威版本，或仍指向前代",
        )
    if version == 2:
        predecessor_id = _text(document["predecessorDocumentId"])
        if any(
            _text(item.get("documentId")) == predecessor_id for item in citations
        ):
            _reject(
                "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
                "V2 回答仍引用 V1 前代，禁止冒充当前版本回答",
            )
    citation_id = _text(matches[0]["id"])
    try:
        receipt = require_document_authority_receipt(
            db,
            actor_scope={
                "actor_id": actor_id,
                "organization_id": organization_id,
                "sandbox_id": sandbox_id,
                "client_id": client_id,
            },
            scope_kind="organization",
            client_id=client_id,
            document_id=refs["document_id"],
            purpose="citation",
            representation="evidence_chunk",
            evidence_id=evidence_id,
            answer_message_id=refs["answer_message_id"],
            citation_id=citation_id,
            expected_version_number=version,
        )
    except DocumentAuthorityError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE",
            "回答引用不能产生当前版本权威回执",
        ) from exc
    _require_receipt_matches_document(
        receipt,
        document=document,
        purpose="citation",
        representation="evidence_chunk",
        answer_message_id=refs["answer_message_id"],
        citation_id=citation_id,
    )
    return {
        "answerMessageId": refs["answer_message_id"],
        "commandId": refs["analysis_run_id"],
        "document": document,
        "facts": {
            "receiptKind": receipt_kind,
            "answerState": "final",
            "answerMessageId": refs["answer_message_id"],
            "citedDocumentId": document["documentId"],
            "citedEvidenceId": document["evidenceId"],
            "citedSourceId": document["sourceId"],
            "modelBoundary": model_boundary,
        },
    }


def _find_versioned_question_request_for_answer(
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    answer_message_id: str,
    question_stage_id: str,
) -> str:
    if action_ledger is None:
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "引用动作缺少前序问题动作账本",
        )
    try:
        chain = action_ledger.read_chain(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
        )
        action_ledger.verify_chain(
            authority.runtime_run_id,
            _ACTION_LEDGER_CHAIN_ID,
        )
    except (DocQaActionLedgerError, sqlite3.DatabaseError, OSError, ValueError) as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "引用动作的前序动作链不可验证",
        ) from exc
    matches: list[str] = []
    for exchange in chain:
        if _row_value(exchange, "stage_id") != question_stage_id:
            continue
        try:
            refs = _parse_authority_refs(exchange, required_keys=_QUESTION_REF_KEYS)
        except DocQaStageAuthorityResolutionError:
            continue
        if refs["answer_message_id"] == answer_message_id:
            matches.append(_text(_row_value(exchange, "api_request_id")))
    if len(matches) != 1 or not _REQUEST_ID.fullmatch(matches[0]):
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "引用不能唯一追溯到相同版本的前序问题动作",
        )
    return matches[0]


def _resolve_versioned_citation_open_state(
    db: Any,
    *,
    action_ledger: Any,
    authority: LabRuntimeAuthority,
    api_request_id: str,
    stage_id: str,
    sequence_no: int,
    question_stage_id: str,
    question_sequence_no: int,
    answer_receipt_kind: str,
    receipt_kind: str,
    version: int,
    lifecycle_version: int,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    actor_id: str,
) -> dict[str, object]:
    exchange, refs = _require_action_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=api_request_id,
        stage_id=stage_id,
        sequence_no=sequence_no,
        method="GET",
        canonical_paths=frozenset(),
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
        required_ref_keys=_CITATION_REF_KEYS,
    )
    expected_path = (
        f"/api/v1/clients/{client_id}/documents/{refs['document_id']}"
        "/authorized-content"
    )
    if _text(_row_value(exchange, "canonical_path")) != expected_path:
        _reject(
            "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE",
            "引用打开动作没有绑定精确文档路径",
        )
    question_request_id = _find_versioned_question_request_for_answer(
        action_ledger=action_ledger,
        authority=authority,
        answer_message_id=refs["answer_message_id"],
        question_stage_id=question_stage_id,
    )
    answer = _resolve_versioned_answer_state(
        db,
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=question_request_id,
        question_stage_id=question_stage_id,
        question_sequence_no=question_sequence_no,
        receipt_kind=answer_receipt_kind,
        version=version,
        lifecycle_version=lifecycle_version,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    document = answer["document"]
    assert isinstance(document, Mapping)
    _, question_refs = _require_versioned_question_exchange(
        action_ledger=action_ledger,
        authority=authority,
        api_request_id=question_request_id,
        stage_id=question_stage_id,
        sequence_no=question_sequence_no,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_id=actor_id,
    )
    question_row, _, _ = _resolve_question_rows(
        db,
        refs=question_refs,
        client_id=client_id,
    )
    matching_citation_ids = [
        _text(item.get("id"))
        for item in _parse_answer_citations(question_row)
        if _text(item.get("documentId")) == document["documentId"]
        and _text(item.get("chunkId")) == document["evidenceId"]
    ]
    if (
        refs["document_id"] != document["documentId"]
        or refs["evidence_id"] != document["evidenceId"]
        or refs["answer_message_id"] != answer["answerMessageId"]
        or matching_citation_ids != [refs["citation_id"]]
    ):
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "打开的引用与相同版本的前序权威回答不一致",
        )
    if version == 2 and refs["document_id"] == document["predecessorDocumentId"]:
        _reject(
            "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
            "V2 引用仍指向 V1 前代",
        )
    try:
        receipt = require_document_authority_receipt(
            db,
            actor_scope={
                "actor_id": actor_id,
                "organization_id": organization_id,
                "sandbox_id": sandbox_id,
                "client_id": client_id,
            },
            scope_kind="organization",
            client_id=client_id,
            document_id=refs["document_id"],
            purpose="citation",
            representation="evidence_chunk",
            evidence_id=refs["evidence_id"],
            answer_message_id=refs["answer_message_id"],
            citation_id=refs["citation_id"],
            expected_version_number=version,
        )
    except DocumentAuthorityError as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            "当前引用不能产生读取权威回执",
        ) from exc
    _require_receipt_matches_document(
        receipt,
        document=document,
        purpose="citation",
        representation="evidence_chunk",
        answer_message_id=refs["answer_message_id"],
        citation_id=refs["citation_id"],
    )
    return {
        "answerMessageId": refs["answer_message_id"],
        "commandId": question_request_id,
        "document": document,
        "facts": {
            "receiptKind": receipt_kind,
            "opened": True,
            "openedDocumentId": document["documentId"],
            "openedEvidenceId": document["evidenceId"],
            "openedSourceId": document["sourceId"],
            "openedContentSha256": document["contentSha256"],
            **({"predecessorMatched": False} if version == 2 else {}),
        },
    }


def resolve_docqa_stage_authority_response(
    db: Any,
    *,
    stage_id: str,
    api_request_id: str,
    causal_api_request_id: str | None = None,
    action_ledger: Any = None,
) -> IssuedDocQaStageAuthorityResponse:
    """Resolve and issue one exact stage response without business writes."""

    if os.environ.get("YIYU_LAB_MODE") != "1":
        _reject(
            "DOCQA_STAGE_ROUTE_NOT_AVAILABLE",
            "阶段权威路由只存在于一次性隔离实验室",
        )
    if not _REQUEST_ID.fullmatch(str(api_request_id or "")):
        _reject(
            "DOCQA_STAGE_REQUEST_ID_INVALID",
            "请求编号不符合冻结格式",
        )
    if causal_api_request_id is not None and not _REQUEST_ID.fullmatch(
        str(causal_api_request_id or "")
    ):
        _reject(
            "DOCQA_STAGE_REQUEST_ID_INVALID",
            "前序因果请求编号不符合冻结格式",
        )
    if stage_id not in _KNOWN_STAGE_IDS:
        _reject(
            "DOCQA_STAGE_ID_INVALID",
            "阶段编号不属于冻结的 26 阶段文档问答主链",
        )
    stage_contract = _SUPPORTED_STAGES.get(stage_id)
    if stage_contract is None:
        _reject(
            "DOCQA_STAGE_NOT_SERVER_PROVABLE",
            "该浏览器动作尚无持久化关联回执，服务器禁止推测为已完成",
        )

    try:
        authority = require_lab_runtime_authority()
        assert_lab_supervisor_lease(authority)
        if authority.external_models_enabled:
            _reject(
                "DOCQA_STAGE_EXTERNAL_MODEL_NOT_DISABLED",
                "本次隔离验证要求外部模型保持关闭",
            )
        backend_port = require_bound_lab_backend_port(authority)
    except DocQaStageAuthorityResolutionError:
        raise
    except (LabAuthorityError, DocQaStageAuthorityError) as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_LAB_AUTHORITY_INVALID",
            "隔离实验运行权威或租约无效",
        ) from exc

    _require_fixture_manifest(authority)
    client_id, sandbox_id, organization_id, actor_id = _fixed_ids(authority)
    receipt_kind, version, required_lifecycle_version = stage_contract

    def resolve_in_snapshot(_connection: object):
        action_exchange: dict[str, object] | None = None
        required_import_id: str | None = None
        if receipt_kind in {"IMPORT_V1_COMMAND", "V1_ACTIVATION"}:
            action_api_request_id = api_request_id
            if receipt_kind == "V1_ACTIVATION":
                if (
                    causal_api_request_id is None
                    or causal_api_request_id == api_request_id
                ):
                    _reject(
                        "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
                        "激活观察阶段必须显式绑定不同的 S02 服务器请求编号",
                    )
                action_api_request_id = causal_api_request_id
            action_exchange, required_import_id = _require_v1_import_action_exchange(
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=action_api_request_id,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind in {"IMPORT_V2_COMMAND", "V2_ACTIVATION"}:
            action_api_request_id = api_request_id
            if receipt_kind == "V2_ACTIVATION":
                if (
                    causal_api_request_id is None
                    or causal_api_request_id == api_request_id
                ):
                    # Keep error precedence deterministic: a replayed document
                    # generation is invalid even when the caller also omitted
                    # the S20 causal request.  This read-only check never
                    # permits activation; after it passes we still fail closed
                    # on the missing predecessor action below.
                    _resolve_activation_state(
                        db,
                        receipt_kind=receipt_kind,
                        version=2,
                        required_lifecycle_version=1,
                        client_id=client_id,
                        sandbox_id=sandbox_id,
                        organization_id=organization_id,
                        actor_id=actor_id,
                    )
                    _reject(
                        "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
                        "S21 必须显式绑定不同的 S20 服务器请求编号",
                    )
                action_api_request_id = causal_api_request_id
            action_exchange, required_import_id = (
                _require_versioned_import_action_exchange(
                    action_ledger=action_ledger,
                    authority=authority,
                    api_request_id=action_api_request_id,
                    stage_id="DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2",
                    sequence_no=20,
                    client_id=client_id,
                    sandbox_id=sandbox_id,
                    organization_id=organization_id,
                    actor_id=actor_id,
                )
            )
        if receipt_kind == "IMPORT_V1_COMMAND":
            assert action_exchange is not None and required_import_id is not None
            state = _resolve_v1_import_command_state(
                import_id=required_import_id,
            )
        elif receipt_kind == "IMPORT_V2_COMMAND":
            assert action_exchange is not None and required_import_id is not None
            state = _resolve_v2_import_command_state(
                db,
                import_id=required_import_id,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_ORIGINAL_OPEN":
            state = _resolve_original_open_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_ATTACH":
            state = _resolve_versioned_attach_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                stage_id="DOCQA-LC-S05-ATTACH-V1",
                sequence_no=5,
                receipt_kind=receipt_kind,
                version=1,
                lifecycle_version=1,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_QUESTION_COMMAND":
            state = _resolve_v1_question_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_ANSWER":
            if (
                causal_api_request_id is None
                or causal_api_request_id == api_request_id
            ):
                _reject(
                    "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
                    "回答观察阶段必须显式绑定不同的 S06 服务器请求编号",
                )
            state = _resolve_v1_answer_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=causal_api_request_id,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_CITATION_OPEN":
            state = _resolve_v1_citation_open_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_REVOKE_REQUEST":
            state = _resolve_v1_revoke_request_state(
                db,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_REVOKE_COMMAND":
            state = _resolve_v1_revoke_command_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_REVOKED_CITATION":
            if (
                causal_api_request_id is None
                or causal_api_request_id == api_request_id
            ):
                _reject(
                    "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
                    "S11 必须显式绑定不同的 S10 撤销请求编号",
                )
            state = _resolve_v1_revoked_citation_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                causal_api_request_id=causal_api_request_id,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_TRASH_LOCATE":
            state = _resolve_v1_trash_locate_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_RESTORE_COMMAND":
            state = _resolve_v1_restore_command_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_RESTORED_ACTIVATION":
            if (
                causal_api_request_id is None
                or causal_api_request_id == api_request_id
            ):
                _reject(
                    "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
                    "S14 必须显式绑定不同的 S13 恢复请求编号",
                )
            state = _resolve_v1_restored_activation_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                causal_api_request_id=causal_api_request_id,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_RESTORED_ATTACH":
            state = _resolve_versioned_attach_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                stage_id="DOCQA-LC-S15-ATTACH-RESTORED-V1",
                sequence_no=15,
                receipt_kind=receipt_kind,
                version=1,
                lifecycle_version=3,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_RESTORED_QUESTION":
            state = _resolve_versioned_question_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                stage_id="DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION",
                sequence_no=16,
                receipt_kind=receipt_kind,
                version=1,
                lifecycle_version=3,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_RESTORED_ANSWER":
            if (
                causal_api_request_id is None
                or causal_api_request_id == api_request_id
            ):
                _reject(
                    "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
                    "S17 必须显式绑定不同的 S16 服务器请求编号",
                )
            state = _resolve_versioned_answer_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=causal_api_request_id,
                question_stage_id="DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION",
                question_sequence_no=16,
                receipt_kind=receipt_kind,
                version=1,
                lifecycle_version=3,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_RESTORED_CITATION_OPEN":
            state = _resolve_versioned_citation_open_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                stage_id="DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION",
                sequence_no=18,
                question_stage_id="DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION",
                question_sequence_no=16,
                answer_receipt_kind="V1_RESTORED_ANSWER",
                receipt_kind=receipt_kind,
                version=1,
                lifecycle_version=3,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V1_RESTORED_ORIGINAL_OPEN":
            state = _resolve_versioned_original_open_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                stage_id="DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL",
                sequence_no=19,
                receipt_kind=receipt_kind,
                version=1,
                lifecycle_version=3,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V2_QUESTION":
            state = _resolve_versioned_question_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                stage_id="DOCQA-LC-S23-SEND-V2-QUESTION",
                sequence_no=23,
                receipt_kind=receipt_kind,
                version=2,
                lifecycle_version=1,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V2_ATTACH":
            state = _resolve_versioned_attach_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                stage_id="DOCQA-LC-S22-ATTACH-V2",
                sequence_no=22,
                receipt_kind=receipt_kind,
                version=2,
                lifecycle_version=1,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V2_ANSWER":
            if (
                causal_api_request_id is None
                or causal_api_request_id == api_request_id
            ):
                _reject(
                    "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
                    "S24 必须显式绑定不同的 S23 服务器请求编号",
                )
            state = _resolve_versioned_answer_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=causal_api_request_id,
                question_stage_id="DOCQA-LC-S23-SEND-V2-QUESTION",
                question_sequence_no=23,
                receipt_kind=receipt_kind,
                version=2,
                lifecycle_version=1,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V2_CITATION_OPEN":
            state = _resolve_versioned_citation_open_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                stage_id="DOCQA-LC-S25-OPEN-V2-CITATION",
                sequence_no=25,
                question_stage_id="DOCQA-LC-S23-SEND-V2-QUESTION",
                question_sequence_no=23,
                answer_receipt_kind="V2_ANSWER",
                receipt_kind=receipt_kind,
                version=2,
                lifecycle_version=1,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V2_ORIGINAL_OPEN":
            state = _resolve_versioned_original_open_state(
                db,
                action_ledger=action_ledger,
                authority=authority,
                api_request_id=api_request_id,
                stage_id="DOCQA-LC-S26-OPEN-V2-ORIGINAL",
                sequence_no=26,
                receipt_kind=receipt_kind,
                version=2,
                lifecycle_version=1,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif receipt_kind == "V2_ACTIVATION":
            assert required_import_id is not None
            state = _resolve_activation_state(
                db,
                receipt_kind=receipt_kind,
                version=2,
                required_lifecycle_version=1,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
                required_import_id=required_import_id,
            )
            document = state["document"]
            assert isinstance(document, Mapping)
            _require_v2_predecessor_identity(
                db,
                document=document,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        elif version is None:
            state = _resolve_client_open_state(
                db,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
            )
        else:
            assert required_lifecycle_version is not None
            state = _resolve_activation_state(
                db,
                receipt_kind=receipt_kind,
                version=version,
                required_lifecycle_version=required_lifecycle_version,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                actor_id=actor_id,
                required_import_id=required_import_id,
            )
        request = DocQaStageAuthorityRequest(
            run_id=RUN_ID,
            chain_id=CHAIN_ID,
            stage_id=stage_id,
            receipt_kind=receipt_kind,
            client_id=client_id,
            sandbox_id=sandbox_id,
            api_request_id=api_request_id,
            backend_port=backend_port,
        )
        snapshot = capture_docqa_stage_authority_snapshot(
            request=request,
            server_state=state,
        )
        return snapshot, state

    try:
        snapshot, state = db.run_in_transaction(
            resolve_in_snapshot,
            mode="DEFERRED",
        )
        return issue_docqa_stage_authority_response(
            snapshot=snapshot,
            api_result={
                "stageId": stage_id,
                "requestId": api_request_id,
                "receiptKind": receipt_kind,
                "outcome": state,
            },
        )
    except DocQaStageAuthorityResolutionError:
        raise
    except (DocQaStageAuthorityError, DocumentAuthorityError, sqlite3.DatabaseError) as exc:
        raise DocQaStageAuthorityResolutionError(
            "DOCQA_STAGE_AUTHORITY_RECONCILIATION_FAILED",
            "阶段状态与权威回执无法一致冻结",
        ) from exc
