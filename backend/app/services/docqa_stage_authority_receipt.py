"""隔离实验室的文档问答前台阶段权威回执候选实现。

本模块只负责把“服务器已经裁决的阶段状态”和“即将返回的 API 结果”
机械核对后封装为一个一次性回执。它不注册路由、不访问或修改数据库，
也不把浏览器自报、名称猜测或 HTTP 200 当作权威。

真正接入运行态前，组合根必须先从同一只读数据库快照构造
``server_state``。本模块刻意不提供从任意 HTTP JSON 直接签发回执的入口。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
from threading import RLock
from typing import Any, Mapping
from urllib.parse import urlparse

from app.services.lab_runtime_authority import (
    LAB_BINDING_ENV,
    LAB_BINDING_SHA_ENV,
    LabRuntimeAuthority,
    lab_backend_process_proof,
    require_lab_runtime_authority,
)


RECEIPT_KIND = "yiyu.docqa-stage-authority-receipt.v2"
SCHEMA_VERSION = 2
RUN_ID = "cycle004-run004"
CHAIN_ID = "CHAIN-P0-DOC-QA-001"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PROCESS_PROOF_KEYS = frozenset(
    {
        "labBackendPort",
        "labFeatureSetSha256",
        "labProcessProof",
        "labProofChallenge",
        "labServerPid",
        "labSpawnGenerationId",
    }
)
_PROCESS_FEATURE_FLAGS = (
    "docqa_stage_authority_receipt_v2",
    "external_models_disabled",
    "server_state_api_result_reconciliation",
)

_STAGES: dict[str, tuple[str, str]] = {
    "DOCQA-LC-S01-OPEN-CLIENT": ("CLIENT_OPEN", "none"),
    "DOCQA-LC-S02-IMPORT-V1": ("IMPORT_V1_COMMAND", "none"),
    "DOCQA-LC-S03-WAIT-V1-ACTIVE": ("V1_ACTIVATION", "active"),
    "DOCQA-LC-S04-OPEN-V1-ORIGINAL": ("V1_ORIGINAL_OPEN", "active"),
    "DOCQA-LC-S05-ATTACH-V1": ("V1_ATTACH", "active"),
    "DOCQA-LC-S06-SEND-V1-QUESTION": ("V1_QUESTION", "active"),
    "DOCQA-LC-S07-VERIFY-V1-ANSWER": ("V1_ANSWER", "active"),
    "DOCQA-LC-S08-OPEN-V1-CITATION": ("V1_CITATION_OPEN", "active"),
    "DOCQA-LC-S09-REQUEST-V1-REVOKE": ("V1_REVOKE_REQUEST", "active"),
    "DOCQA-LC-S10-CONFIRM-V1-REVOKE": ("V1_REVOKE_COMMAND", "revoked"),
    "DOCQA-LC-S11-VERIFY-OLD-CITATION-DISABLED": (
        "V1_REVOKED_CITATION",
        "revoked",
    ),
    "DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1": ("V1_TRASH_LOCATE", "revoked"),
    "DOCQA-LC-S13-RESTORE-V1": ("V1_RESTORE_COMMAND", "revoked"),
    "DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE": (
        "V1_RESTORED_ACTIVATION",
        "active",
    ),
    "DOCQA-LC-S15-ATTACH-RESTORED-V1": ("V1_RESTORED_ATTACH", "active"),
    "DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION": (
        "V1_RESTORED_QUESTION",
        "active",
    ),
    "DOCQA-LC-S17-VERIFY-RESTORED-V1-ANSWER": (
        "V1_RESTORED_ANSWER",
        "active",
    ),
    "DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION": (
        "V1_RESTORED_CITATION_OPEN",
        "active",
    ),
    "DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL": (
        "V1_RESTORED_ORIGINAL_OPEN",
        "active",
    ),
    "DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2": ("IMPORT_V2_COMMAND", "none"),
    "DOCQA-LC-S21-WAIT-V2-ACTIVE": ("V2_ACTIVATION", "active"),
    "DOCQA-LC-S22-ATTACH-V2": ("V2_ATTACH", "active"),
    "DOCQA-LC-S23-SEND-V2-QUESTION": ("V2_QUESTION", "active"),
    "DOCQA-LC-S24-VERIFY-V2-ANSWER": ("V2_ANSWER", "active"),
    "DOCQA-LC-S25-OPEN-V2-CITATION": ("V2_CITATION_OPEN", "active"),
    "DOCQA-LC-S26-OPEN-V2-ORIGINAL": ("V2_ORIGINAL_OPEN", "active"),
}

_STATE_KEYS = frozenset({"answerMessageId", "commandId", "document", "facts"})
_DOCUMENT_KEYS = frozenset(
    {
        "contentSha256",
        "documentId",
        "evidenceId",
        "lifecycle",
        "lifecycleVersion",
        "predecessorDocumentId",
        "queryable",
        "sourceId",
        "versionFamilyId",
        "versionNumber",
        "versionState",
    }
)
_API_KEYS = frozenset({"stageId", "requestId", "receiptKind", "outcome"})

_FACT_KEYS: dict[str, frozenset[str]] = {
    "CLIENT_OPEN": frozenset({"receiptKind", "scopeResolved", "clientVisible"}),
    "IMPORT_V1_COMMAND": frozenset(
        {
            "receiptKind",
            "commandAccepted",
            "fixturePayloadSha256",
            "dedupSkipped",
            "importedCountClaimedAsFinal",
            "processedCountClaimedAsFinal",
        }
    ),
    "IMPORT_V2_COMMAND": frozenset(
        {
            "receiptKind",
            "commandAccepted",
            "fixturePayloadSha256",
            "dedupSkipped",
            "importedCountClaimedAsFinal",
            "processedCountClaimedAsFinal",
            "predecessorDocumentId",
        }
    ),
    "V1_ACTIVATION": frozenset(
        {
            "receiptKind",
            "activationState",
            "vectorProjectionState",
            "projectionCount",
            "readyEmpty",
            "jobCompletedOnly",
        }
    ),
    "V1_RESTORED_ACTIVATION": frozenset(
        {
            "receiptKind",
            "activationState",
            "vectorProjectionState",
            "projectionCount",
            "readyEmpty",
            "jobCompletedOnly",
        }
    ),
    "V2_ACTIVATION": frozenset(
        {
            "receiptKind",
            "activationState",
            "vectorProjectionState",
            "projectionCount",
            "readyEmpty",
            "jobCompletedOnly",
        }
    ),
    "V1_ORIGINAL_OPEN": frozenset(
        {"receiptKind", "opened", "openedDocumentId", "openedContentSha256"}
    ),
    "V1_RESTORED_ORIGINAL_OPEN": frozenset(
        {"receiptKind", "opened", "openedDocumentId", "openedContentSha256"}
    ),
    "V2_ORIGINAL_OPEN": frozenset(
        {"receiptKind", "opened", "openedDocumentId", "openedContentSha256"}
    ),
    "V1_ATTACH": frozenset(
        {"receiptKind", "workingDocumentAccepted", "acceptedDocumentId"}
    ),
    "V1_RESTORED_ATTACH": frozenset(
        {"receiptKind", "workingDocumentAccepted", "acceptedDocumentId"}
    ),
    "V2_ATTACH": frozenset(
        {"receiptKind", "workingDocumentAccepted", "acceptedDocumentId"}
    ),
    "V1_QUESTION": frozenset(
        {
            "receiptKind",
            "chatRequestAccepted",
            "workingDocumentAccepted",
            "externalModelUsed",
        }
    ),
    "V1_RESTORED_QUESTION": frozenset(
        {
            "receiptKind",
            "chatRequestAccepted",
            "workingDocumentAccepted",
            "externalModelUsed",
        }
    ),
    "V2_QUESTION": frozenset(
        {
            "receiptKind",
            "chatRequestAccepted",
            "workingDocumentAccepted",
            "externalModelUsed",
        }
    ),
    "V1_ANSWER": frozenset(
        {
            "receiptKind",
            "answerState",
            "answerMessageId",
            "citedDocumentId",
            "citedEvidenceId",
            "citedSourceId",
        }
    ),
    "V1_RESTORED_ANSWER": frozenset(
        {
            "receiptKind",
            "answerState",
            "answerMessageId",
            "citedDocumentId",
            "citedEvidenceId",
            "citedSourceId",
        }
    ),
    "V2_ANSWER": frozenset(
        {
            "receiptKind",
            "answerState",
            "answerMessageId",
            "citedDocumentId",
            "citedEvidenceId",
            "citedSourceId",
        }
    ),
    "V1_CITATION_OPEN": frozenset(
        {
            "receiptKind",
            "opened",
            "openedDocumentId",
            "openedEvidenceId",
            "openedSourceId",
            "openedContentSha256",
        }
    ),
    "V1_RESTORED_CITATION_OPEN": frozenset(
        {
            "receiptKind",
            "opened",
            "openedDocumentId",
            "openedEvidenceId",
            "openedSourceId",
            "openedContentSha256",
        }
    ),
    "V2_CITATION_OPEN": frozenset(
        {
            "receiptKind",
            "opened",
            "openedDocumentId",
            "openedEvidenceId",
            "openedSourceId",
            "openedContentSha256",
            "predecessorMatched",
        }
    ),
    "V1_REVOKE_REQUEST": frozenset(
        {"receiptKind", "preflightEligible", "targetSourceId"}
    ),
    "V1_REVOKE_COMMAND": frozenset(
        {
            "receiptKind",
            "lifecycleCommandId",
            "sourceQueryable",
            "documentsQueryable",
            "v2Queryable",
            "knowledgeQueryable",
            "vectorQueryable",
        }
    ),
    "V1_REVOKED_CITATION": frozenset(
        {
            "receiptKind",
            "citationDisabled",
            "disabledReason",
            "sourceQueryable",
            "documentsQueryable",
            "v2Queryable",
            "knowledgeQueryable",
            "vectorQueryable",
        }
    ),
    "V1_TRASH_LOCATE": frozenset(
        {"receiptKind", "trashedDocumentLocated", "trashLifecycle"}
    ),
    "V1_RESTORE_COMMAND": frozenset(
        {
            "receiptKind",
            "restoreSubmitted",
            "commandAccepted",
            "targetDocumentId",
        }
    ),
}


class DocQaStageAuthorityError(RuntimeError):
    """阶段权威回执不能安全签发。"""


@dataclass(frozen=True)
class DocQaStageAuthorityRequest:
    run_id: str
    chain_id: str
    stage_id: str
    receipt_kind: str
    client_id: str
    sandbox_id: str
    api_request_id: str
    backend_port: int


@dataclass(frozen=True)
class IssuedDocQaStageAuthorityResponse:
    receipt: dict[str, Any]
    response_body_raw: bytes
    response_sha256: str


class _DocQaStageAuthoritySnapshot:
    __slots__ = ()


@dataclass(frozen=True)
class _SnapshotRecord:
    request: DocQaStageAuthorityRequest
    authority: LabRuntimeAuthority
    server_state: dict[str, Any]
    server_state_sha256: str


_SNAPSHOT_LOCK = RLock()
_SNAPSHOTS: dict[int, tuple[_DocQaStageAuthoritySnapshot, _SnapshotRecord, bool]] = {}


def _canonical_bytes(value: object, label: str) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise DocQaStageAuthorityError(f"{label} 不是可冻结的 JSON 数据") from exc


def _frozen_json(value: object, label: str) -> Any:
    raw = _canonical_bytes(value, label)
    return json.loads(raw.decode("utf-8"))


def _exact_keys(value: Mapping[str, object], expected: frozenset[str], label: str) -> None:
    actual = frozenset(value)
    if actual != expected:
        extra = sorted(actual - expected)
        missing = sorted(expected - actual)
        raise DocQaStageAuthorityError(
            f"{label} 字段不符合冻结合同；未声明字段={extra}，缺失字段={missing}"
        )


def _mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise DocQaStageAuthorityError(f"{label} 必须是对象")
    return value


def _nonempty(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DocQaStageAuthorityError(f"{label} 必须是非空文本")
    return value.strip()


def _positive_integer(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise DocQaStageAuthorityError(f"{label} 必须是正整数")
    return value


def _require_false(value: object, label: str) -> None:
    if value is not False:
        raise DocQaStageAuthorityError(f"{label} 必须由服务器证明为否")


def require_bound_lab_backend_port(authority: LabRuntimeAuthority) -> int:
    """把请求端口精确绑定到已验证运行环境的不可变回执。"""

    binding_path_raw = _nonempty(
        os.environ.get(LAB_BINDING_ENV),
        "实验室运行绑定文件",
    )
    binding_sha = _nonempty(
        os.environ.get(LAB_BINDING_SHA_ENV),
        "实验室运行绑定摘要",
    )
    if binding_sha != authority.binding_sha256 or not _HEX64.fullmatch(binding_sha):
        raise DocQaStageAuthorityError("运行绑定摘要与已验证隔离权威不一致")

    binding_path = Path(binding_path_raw)
    if not binding_path.is_absolute() or not binding_path.is_file():
        raise DocQaStageAuthorityError("运行绑定文件必须是绝对路径下的普通文件")
    try:
        binding_raw = binding_path.read_bytes()
    except OSError as exc:
        raise DocQaStageAuthorityError("无法读取运行绑定文件") from exc
    if hashlib.sha256(binding_raw).hexdigest() != binding_sha:
        raise DocQaStageAuthorityError("运行绑定文件摘要发生漂移")
    try:
        binding = json.loads(binding_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DocQaStageAuthorityError("运行绑定文件不是有效 JSON") from exc
    if not isinstance(binding, dict):
        raise DocQaStageAuthorityError("运行绑定文件必须是对象")
    binding_port = binding.get("backendPort")
    if (
        isinstance(binding_port, bool)
        or not isinstance(binding_port, int)
        or not 1024 <= binding_port <= 65535
    ):
        raise DocQaStageAuthorityError("运行绑定文件中的后端端口无效")

    backend_url = _nonempty(os.environ.get("YIYU_BACKEND_URL"), "隔离后端地址")
    parsed = urlparse(backend_url)
    try:
        url_port = parsed.port
    except ValueError as exc:
        raise DocQaStageAuthorityError("隔离后端地址中的端口无效") from exc
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.params
        or parsed.query
        or parsed.fragment
        or url_port != binding_port
    ):
        raise DocQaStageAuthorityError("隔离后端地址未精确绑定运行回执")
    return binding_port


# Keep the original private seam for the already-frozen receipt opposition
# suite. Runtime composition roots import the explicit public name above.
_require_bound_backend_port = require_bound_lab_backend_port


def _validate_request(
    request: DocQaStageAuthorityRequest,
    authority: LabRuntimeAuthority,
) -> tuple[str, str]:
    if request.run_id != RUN_ID or request.chain_id != CHAIN_ID:
        raise DocQaStageAuthorityError("运行编号或文档问答主链不属于冻结实验")
    stage_contract = _STAGES.get(request.stage_id)
    if stage_contract is None:
        raise DocQaStageAuthorityError("阶段编号不属于冻结的 26 阶段主链")
    expected_kind, lifecycle_mode = stage_contract
    if request.receipt_kind != expected_kind:
        raise DocQaStageAuthorityError("阶段类型与冻结阶段不一致")
    _nonempty(request.api_request_id, "API 请求编号")
    if (
        isinstance(request.backend_port, bool)
        or not isinstance(request.backend_port, int)
        or not 1024 <= request.backend_port <= 65535
    ):
        raise DocQaStageAuthorityError("隔离后端端口无效")
    if request.backend_port != _require_bound_backend_port(authority):
        raise DocQaStageAuthorityError("请求端口不属于已验证隔离后端")

    expected_client_id = f"client_{authority.namespace_token}_fixture"
    expected_sandbox_id = f"sbx_{authority.namespace_token}_workbench"
    if request.client_id != expected_client_id:
        raise DocQaStageAuthorityError("客户编号不是本次实验室固定客户")
    if request.sandbox_id != expected_sandbox_id:
        raise DocQaStageAuthorityError("沙箱编号不是本次实验室固定沙箱")
    if authority.external_models_enabled:
        raise DocQaStageAuthorityError("本实验要求外部模型保持关闭")
    return expected_kind, lifecycle_mode


def _validate_document(
    value: object,
    *,
    lifecycle_mode: str,
    receipt_kind: str,
) -> dict[str, Any] | None:
    if lifecycle_mode == "none":
        if value is not None:
            raise DocQaStageAuthorityError("服务器产生稳定编号前不得预填文档")
        return None

    document = _mapping(value, "document")
    _exact_keys(document, _DOCUMENT_KEYS, "document")
    normalized = dict(document)
    for key in ("documentId", "sourceId", "versionFamilyId"):
        _nonempty(normalized.get(key), f"document.{key}")
    content_hash = _nonempty(normalized.get("contentSha256"), "document.contentSha256")
    if not _HEX64.fullmatch(content_hash):
        raise DocQaStageAuthorityError("document.contentSha256 不是 SHA-256")
    lifecycle_version = _positive_integer(
        normalized.get("lifecycleVersion"),
        "document.lifecycleVersion",
    )
    version_number = _positive_integer(
        normalized.get("versionNumber"),
        "document.versionNumber",
    )
    _nonempty(normalized.get("evidenceId"), "document.evidenceId")
    if normalized.get("predecessorDocumentId") is not None:
        _nonempty(
            normalized.get("predecessorDocumentId"),
            "document.predecessorDocumentId",
        )
    predecessor = normalized.get("predecessorDocumentId")
    if receipt_kind.startswith("V1_"):
        if version_number != 1 or predecessor is not None:
            raise DocQaStageAuthorityError("V1 必须是版本 1 且没有前身文档")
    elif receipt_kind.startswith("V2_"):
        if version_number != 2 or predecessor is None:
            raise DocQaStageAuthorityError("V2 必须是版本 2 且绑定 V1 前身文档")
    if lifecycle_mode == "revoked" and lifecycle_version < 2:
        raise DocQaStageAuthorityError("撤销后的生命周期版本必须递增")
    if receipt_kind.startswith("V1_RESTORED_") and lifecycle_version < 3:
        raise DocQaStageAuthorityError("恢复后的生命周期版本必须再次递增")

    lifecycle = normalized.get("lifecycle")
    queryable = normalized.get("queryable")
    version_state = normalized.get("versionState")
    if lifecycle_mode == "active":
        if lifecycle != "ACTIVE" or queryable is not True or version_state != "CURRENT":
            raise DocQaStageAuthorityError(
                "active 阶段必须同时满足来源 ACTIVE、版本 CURRENT、可查询"
            )
    elif lifecycle_mode == "revoked":
        if lifecycle != "REVOKED" or queryable is not False:
            raise DocQaStageAuthorityError(
                "revoked 阶段必须同时满足来源 REVOKED、不可查询"
            )
    return normalized


def _validate_facts(
    receipt_kind: str,
    facts_value: object,
    *,
    document: dict[str, Any] | None,
    answer_message_id: object,
    command_id: object,
) -> dict[str, Any]:
    facts = _mapping(facts_value, "facts")
    expected_keys = _FACT_KEYS[receipt_kind]
    _exact_keys(facts, expected_keys, "facts")
    normalized = dict(facts)
    if normalized.get("receiptKind") != receipt_kind:
        raise DocQaStageAuthorityError("facts.receiptKind 与冻结阶段不一致")

    if receipt_kind == "CLIENT_OPEN":
        if normalized["scopeResolved"] is not True or normalized["clientVisible"] is not True:
            raise DocQaStageAuthorityError("客户打开没有证明隔离范围和可见性")
    elif receipt_kind in {"IMPORT_V1_COMMAND", "IMPORT_V2_COMMAND"}:
        _nonempty(command_id, "commandId")
        if (
            normalized["commandAccepted"] is not True
            or normalized["dedupSkipped"] is not False
            or normalized["importedCountClaimedAsFinal"] is not False
            or normalized["processedCountClaimedAsFinal"] is not False
        ):
            raise DocQaStageAuthorityError("导入不能由去重跳过或处理计数冒充成功")
        if not _HEX64.fullmatch(
            _nonempty(normalized["fixturePayloadSha256"], "fixturePayloadSha256")
        ):
            raise DocQaStageAuthorityError("导入内容摘要不是 SHA-256")
        if receipt_kind == "IMPORT_V2_COMMAND":
            _nonempty(normalized["predecessorDocumentId"], "predecessorDocumentId")
    elif receipt_kind.endswith("ACTIVATION"):
        if (
            normalized["activationState"] != "committed"
            or normalized["vectorProjectionState"] != "ready_nonempty"
            or normalized["readyEmpty"] is not False
            or normalized["jobCompletedOnly"] is not False
        ):
            raise DocQaStageAuthorityError("激活未证明已提交且向量投影非空")
        _positive_integer(normalized["projectionCount"], "projectionCount")
    elif receipt_kind.endswith("ORIGINAL_OPEN"):
        if (
            normalized["opened"] is not True
            or normalized["openedDocumentId"] != document["documentId"]
            or normalized["openedContentSha256"] != document["contentSha256"]
        ):
            raise DocQaStageAuthorityError("原文打开未绑定权威文档和内容摘要")
    elif receipt_kind.endswith("ATTACH"):
        if (
            normalized["workingDocumentAccepted"] is not True
            or normalized["acceptedDocumentId"] != document["documentId"]
        ):
            raise DocQaStageAuthorityError("附件选择未绑定权威文档")
    elif receipt_kind.endswith("QUESTION"):
        if (
            normalized["chatRequestAccepted"] is not True
            or normalized["workingDocumentAccepted"] is not True
            or normalized["externalModelUsed"] is not False
        ):
            raise DocQaStageAuthorityError("问题提交未证明资料有效且外部模型关闭")
    elif receipt_kind.endswith("ANSWER"):
        answer_id = _nonempty(answer_message_id, "answerMessageId")
        if (
            normalized["answerState"] != "final"
            or normalized["answerMessageId"] != answer_id
            or normalized["citedDocumentId"] != document["documentId"]
            or normalized["citedEvidenceId"] != document["evidenceId"]
            or normalized["citedSourceId"] != document["sourceId"]
        ):
            raise DocQaStageAuthorityError("回答未绑定最终消息和权威来源")
    elif receipt_kind.endswith("CITATION_OPEN"):
        _nonempty(answer_message_id, "answerMessageId")
        if (
            normalized["opened"] is not True
            or normalized["openedDocumentId"] != document["documentId"]
            or normalized["openedEvidenceId"] != document["evidenceId"]
            or normalized["openedSourceId"] != document["sourceId"]
            or normalized["openedContentSha256"] != document["contentSha256"]
        ):
            raise DocQaStageAuthorityError("引用打开未绑定权威来源和内容摘要")
        if receipt_kind == "V2_CITATION_OPEN" and normalized["predecessorMatched"] is not False:
            raise DocQaStageAuthorityError("V2 引用不得命中 V1 前身")
    elif receipt_kind == "V1_REVOKE_REQUEST":
        if (
            normalized["preflightEligible"] is not True
            or normalized["targetSourceId"] != document["sourceId"]
        ):
            raise DocQaStageAuthorityError("撤销预检未绑定同一来源")
    elif receipt_kind == "V1_REVOKE_COMMAND":
        command = _nonempty(command_id, "commandId")
        if normalized["lifecycleCommandId"] != command:
            raise DocQaStageAuthorityError("撤销命令回执不一致")
        for key in (
            "sourceQueryable",
            "documentsQueryable",
            "v2Queryable",
            "knowledgeQueryable",
            "vectorQueryable",
        ):
            _require_false(normalized[key], key)
    elif receipt_kind == "V1_REVOKED_CITATION":
        _nonempty(answer_message_id, "answerMessageId")
        if normalized["citationDisabled"] is not True:
            raise DocQaStageAuthorityError("撤销后的旧引用仍未禁用")
        _nonempty(normalized["disabledReason"], "disabledReason")
        for key in (
            "sourceQueryable",
            "documentsQueryable",
            "v2Queryable",
            "knowledgeQueryable",
            "vectorQueryable",
        ):
            _require_false(normalized[key], key)
    elif receipt_kind == "V1_TRASH_LOCATE":
        if (
            normalized["trashedDocumentLocated"] is not True
            or normalized["trashLifecycle"] != "REVOKED"
        ):
            raise DocQaStageAuthorityError("暂存区未精确定位撤销文档")
    elif receipt_kind == "V1_RESTORE_COMMAND":
        _nonempty(command_id, "commandId")
        if (
            normalized["restoreSubmitted"] is not True
            or normalized["commandAccepted"] is not True
            or normalized["targetDocumentId"] != document["documentId"]
        ):
            raise DocQaStageAuthorityError("恢复命令未绑定撤销文档")
    else:  # pragma: no cover - stage table and fact table are frozen together
        raise DocQaStageAuthorityError("阶段没有服务器强证据规则")
    return normalized


def _validate_server_state(
    server_state: object,
    *,
    receipt_kind: str,
    lifecycle_mode: str,
) -> dict[str, Any]:
    state = _mapping(server_state, "server_state")
    _exact_keys(state, _STATE_KEYS, "server_state")
    answer_message_id = state.get("answerMessageId")
    command_id = state.get("commandId")
    if answer_message_id is not None:
        _nonempty(answer_message_id, "answerMessageId")
    if command_id is not None:
        _nonempty(command_id, "commandId")
    document = _validate_document(
        state.get("document"),
        lifecycle_mode=lifecycle_mode,
        receipt_kind=receipt_kind,
    )
    facts = _validate_facts(
        receipt_kind,
        state.get("facts"),
        document=document,
        answer_message_id=answer_message_id,
        command_id=command_id,
    )
    return {
        "answerMessageId": answer_message_id,
        "commandId": command_id,
        "document": document,
        "facts": facts,
    }


def capture_docqa_stage_authority_snapshot(
    *,
    request: DocQaStageAuthorityRequest,
    server_state: Mapping[str, object],
) -> _DocQaStageAuthoritySnapshot:
    """Capture one immutable, one-shot server-side authority decision.

    ``server_state`` is an internal composition-root input, never a request body.
    The runtime integration remains NO-GO until the composition root derives this
    object from one authoritative read snapshot.
    """

    try:
        authority = require_lab_runtime_authority()
    except Exception as exc:
        raise DocQaStageAuthorityError("缺少已验证的隔离实验权威") from exc
    receipt_kind, lifecycle_mode = _validate_request(request, authority)
    normalized_state = _validate_server_state(
        server_state,
        receipt_kind=receipt_kind,
        lifecycle_mode=lifecycle_mode,
    )
    frozen_state = _frozen_json(normalized_state, "server_state")
    state_hash = hashlib.sha256(
        _canonical_bytes(frozen_state, "server_state")
    ).hexdigest()
    snapshot = _DocQaStageAuthoritySnapshot()
    record = _SnapshotRecord(
        request=request,
        authority=authority,
        server_state=frozen_state,
        server_state_sha256=state_hash,
    )
    with _SNAPSHOT_LOCK:
        _SNAPSHOTS[id(snapshot)] = (snapshot, record, False)
    return snapshot


def issue_docqa_stage_authority_response(
    *,
    snapshot: _DocQaStageAuthoritySnapshot,
    api_result: Mapping[str, object],
) -> IssuedDocQaStageAuthorityResponse:
    """Consume a captured snapshot and build the exact response bytes once."""

    with _SNAPSHOT_LOCK:
        entry = _SNAPSHOTS.get(id(snapshot))
        if entry is None or entry[0] is not snapshot:
            raise DocQaStageAuthorityError("输入不是服务器捕获的阶段权威快照")
        _, record, consumed = entry
        if consumed:
            raise DocQaStageAuthorityError("阶段权威快照已消费，禁止重放")

        result = _mapping(api_result, "api_result")
        _exact_keys(result, _API_KEYS, "api_result")
        request = record.request
        if (
            result.get("stageId") != request.stage_id
            or result.get("requestId") != request.api_request_id
            or result.get("receiptKind") != request.receipt_kind
        ):
            raise DocQaStageAuthorityError("API 结果与阶段请求绑定不一致")
        result_outcome = _frozen_json(result.get("outcome"), "api_result.outcome")
        if _canonical_bytes(
            result_outcome,
            "api_result.outcome",
        ) != _canonical_bytes(record.server_state, "server_state"):
            raise DocQaStageAuthorityError("API 结果与服务器权威状态不一致")

        frozen_result = _frozen_json(result, "api_result")
        api_hash = hashlib.sha256(
            _canonical_bytes(frozen_result, "api_result")
        ).hexdigest()
        proof_challenge = hashlib.sha256(
            _canonical_bytes(
                {
                    "apiResultSha256": api_hash,
                    "authorityInputSha256": record.server_state_sha256,
                    "chainId": request.chain_id,
                    "clientId": request.client_id,
                    "labRuntimeBindingSha256": record.authority.binding_sha256,
                    "requestId": request.api_request_id,
                    "runId": request.run_id,
                    "sandboxId": request.sandbox_id,
                    "stageId": request.stage_id,
                },
                "process proof challenge",
            )
        ).hexdigest()
        try:
            process_proof_raw = lab_backend_process_proof(
                proof_challenge,
                backend_port=request.backend_port,
                data_dir=record.authority.workbench_data_dir,
                schema_version=SCHEMA_VERSION,
                feature_flags=_PROCESS_FEATURE_FLAGS,
            )
        except Exception as exc:
            raise DocQaStageAuthorityError("实验后端进程证明签发失败") from exc
        process_proof = _mapping(process_proof_raw, "实验后端进程证明")
        _exact_keys(process_proof, _PROCESS_PROOF_KEYS, "实验后端进程证明")
        expected_feature_hash = hashlib.sha256(
            "\n".join(sorted(_PROCESS_FEATURE_FLAGS)).encode("utf-8")
        ).hexdigest()
        if (
            process_proof.get("labProofChallenge") != proof_challenge
            or process_proof.get("labBackendPort") != request.backend_port
            or _positive_integer(process_proof.get("labServerPid"), "labServerPid") < 1
            or not re.fullmatch(
                r"[0-9a-f-]{36}",
                _nonempty(
                    process_proof.get("labSpawnGenerationId"),
                    "labSpawnGenerationId",
                ),
            )
            or not _HEX64.fullmatch(
                _nonempty(process_proof.get("labProcessProof"), "labProcessProof")
            )
            or process_proof.get("labFeatureSetSha256") != expected_feature_hash
        ):
            raise DocQaStageAuthorityError("实验后端进程证明与本阶段不一致")
        facts = dict(record.server_state["facts"])
        facts.update(
            {
                "apiResultSha256": api_hash,
                "authorityInputSha256": record.server_state_sha256,
                "labRuntimeBindingSha256": record.authority.binding_sha256,
                "labRuntimeRunId": record.authority.runtime_run_id,
                "labBackendPort": process_proof["labBackendPort"],
                "labFeatureSetSha256": process_proof["labFeatureSetSha256"],
                "labProcessProof": process_proof["labProcessProof"],
                "labProofChallenge": process_proof["labProofChallenge"],
                "labServerPid": process_proof["labServerPid"],
                "labSpawnGenerationId": process_proof["labSpawnGenerationId"],
            }
        )
        document = record.server_state["document"]
        authority_version = (
            document["lifecycleVersion"] if document is not None else 1
        )
        receipt_seed = {
            "apiResultSha256": api_hash,
            "authorityInputSha256": record.server_state_sha256,
            "chainId": request.chain_id,
            "clientId": request.client_id,
            "labRuntimeBindingSha256": record.authority.binding_sha256,
            "requestId": request.api_request_id,
            "runId": request.run_id,
            "sandboxId": request.sandbox_id,
            "stageId": request.stage_id,
        }
        receipt_id = "docqa_stage_" + hashlib.sha256(
            _canonical_bytes(receipt_seed, "receipt seed")
        ).hexdigest()[:24]
        receipt: dict[str, Any] = {
            "answerMessageId": record.server_state["answerMessageId"],
            "authorityVersion": authority_version,
            "chainId": request.chain_id,
            "clientId": request.client_id,
            "commandId": record.server_state["commandId"],
            "decision": "ALLOW",
            "document": document,
            "facts": facts,
            "kind": RECEIPT_KIND,
            "receiptId": receipt_id,
            "runId": request.run_id,
            "sandboxId": request.sandbox_id,
            "schemaVersion": SCHEMA_VERSION,
            "serverAuthoritative": True,
            "stageId": request.stage_id,
        }
        body = {
            "authorityReceipt": receipt,
            "requestId": request.api_request_id,
            "result": frozen_result,
        }
        response_body_raw = _canonical_bytes(body, "response body")
        response_sha256 = hashlib.sha256(response_body_raw).hexdigest()
        _SNAPSHOTS[id(snapshot)] = (snapshot, record, True)

    return IssuedDocQaStageAuthorityResponse(
        receipt=_frozen_json(receipt, "receipt"),
        response_body_raw=response_body_raw,
        response_sha256=response_sha256,
    )
