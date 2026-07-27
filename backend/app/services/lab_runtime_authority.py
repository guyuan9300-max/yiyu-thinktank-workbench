"""隔离实验室的服务器权威身份与编号分配器。

这里解决的不是“编号好不好看”，而是让每一条实验数据都能机械证明：

1. 它来自哪一次获批实验；
2. 它落在哪个物理数据目录；
3. 它绑定了哪份用户授权、候选回执、程序蓝图和构建版本；
4. 它没有在绑定缺失时偷偷退回真实/共享默认值。

生产模式保持原编号格式。实验模式则必须先验证 Electron 主进程签发的不可变
运行绑定回执；任何字段、哈希、目录或权限不一致都失败关闭。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Mapping
from uuid import uuid4


LAB_BINDING_KIND = "yiyu.lifecycle-lab-authority-binding.v1"
LAB_BINDING_ENV = "YIYU_LAB_RUNTIME_BINDING_PATH"
LAB_BINDING_SHA_ENV = "YIYU_LAB_RUNTIME_BINDING_SHA256"
EXTERNAL_MODELS_DISABLED_ENV = "YIYU_DISABLE_EXTERNAL_MODELS"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_NAMESPACE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
_LAB_HTTP_REQUEST_MODE: ContextVar[str] = ContextVar(
    "yiyu_lab_http_request_mode",
    default="unscoped",
)
# Keep the connection object itself so Python cannot recycle its ``id`` and
# accidentally inherit another connection's bootstrap posture.  The handful
# of LAB connections live for the process lifetime, so this intentionally
# small registry is preferable to a seal that can silently reopen.
_LAB_SQLITE_AUTHORIZER_STATES: dict[
    int, tuple[sqlite3.Connection, dict[str, bool | int]]
] = {}
_LAB_BACKEND_PROOF_SECRET: bytes | None = None
_LAB_BACKEND_PROOF_LOCK = threading.Lock()


class LabAuthorityError(RuntimeError):
    """实验权威链缺失或矛盾时的失败关闭错误。"""


def _lab_backend_proof_secret() -> bytes:
    """Read the one-time process secret from the supervisor pipe exactly once."""
    global _LAB_BACKEND_PROOF_SECRET
    if _LAB_BACKEND_PROOF_SECRET is not None:
        return _LAB_BACKEND_PROOF_SECRET
    if os.environ.get("YIYU_LAB_BACKEND_PROOF_STDIN") != "1":
        raise LabAuthorityError("实验后端没有受管进程证明管道")
    with _LAB_BACKEND_PROOF_LOCK:
        if _LAB_BACKEND_PROOF_SECRET is None:
            secret_hex = sys.stdin.readline(129).strip().lower()
            if not _HEX64.fullmatch(secret_hex):
                raise LabAuthorityError("实验后端进程证明秘密无效")
            _LAB_BACKEND_PROOF_SECRET = bytes.fromhex(secret_hex)
    return _LAB_BACKEND_PROOF_SECRET


def lab_backend_process_proof(
    challenge: str | None,
    *,
    backend_port: int,
    data_dir: str,
    schema_version: int,
    feature_flags: tuple[str, ...],
) -> dict[str, object] | None:
    """Sign a fresh supervisor challenge without exposing the pipe secret."""
    authority = load_lab_runtime_authority()
    if authority is None:
        return None
    normalized_challenge = str(challenge or "").strip().lower()
    if not _HEX64.fullmatch(normalized_challenge):
        raise LabAuthorityError("实验后端健康挑战无效")
    generation_id = str(
        os.environ.get("YIYU_LAB_BACKEND_SPAWN_GENERATION_ID", "")
    ).strip().lower()
    if not re.fullmatch(r"[0-9a-f-]{36}", generation_id):
        raise LabAuthorityError("实验后端启动代次无效")
    if not isinstance(backend_port, int) or isinstance(backend_port, bool) or not 1024 <= backend_port <= 65535:
        raise LabAuthorityError("实验后端监听端口无效")
    if not data_dir or not Path(data_dir).is_absolute():
        raise LabAuthorityError("实验后端数据目录无效")
    if not isinstance(schema_version, int) or schema_version <= 0:
        raise LabAuthorityError("实验后端结构版本无效")
    if not feature_flags or any(not isinstance(item, str) or not item for item in feature_flags):
        raise LabAuthorityError("实验后端能力集合无效")
    server_pid = os.getpid()
    feature_set_sha256 = hashlib.sha256(
        "\n".join(sorted(feature_flags)).encode("utf-8")
    ).hexdigest()
    canonical = "\n".join((
        "yiyu.lab-backend-proof.v1",
        normalized_challenge,
        authority.experiment_id,
        authority.run_namespace,
        authority.runtime_run_id,
        authority.binding_sha256,
        generation_id,
        str(server_pid),
        str(backend_port),
        data_dir,
        str(schema_version),
        feature_set_sha256,
    ))
    signature = hmac.new(
        _lab_backend_proof_secret(),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "labServerPid": server_pid,
        "labSpawnGenerationId": generation_id,
        "labProofChallenge": normalized_challenge,
        "labProcessProof": signature,
        "labBackendPort": backend_port,
        "labFeatureSetSha256": feature_set_sha256,
    }


@dataclass(frozen=True)
class LabRuntimeAuthority:
    experiment_id: str
    run_namespace: str
    runtime_run_id: str
    workbench_data_dir: str
    cloud_data_dir: str
    evidence_dir: str
    synthetic_fixture_root: str
    synthetic_fixture_manifest_path: str
    synthetic_fixture_manifest_sha256: str
    supervisor_lease_path: str
    supervisor_lease_token_sha256: str
    external_models_enabled: bool
    locked_domains: tuple[str, ...]
    binding_sha256: str

    @property
    def namespace_token(self) -> str:
        runtime_token = re.sub(
            r"[^a-z0-9]+", "_", self.runtime_run_id.lower()
        ).strip("_")[:8]
        if not runtime_token:
            raise LabAuthorityError("实验运行编号无法形成稳定命名空间")
        return f"{self.run_namespace}_{runtime_token}"


def _canonical_directory(value: str, field: str) -> str:
    if not value or not Path(value).is_absolute():
        raise LabAuthorityError(f"{field} 必须是绝对路径")
    try:
        return str(Path(value).resolve(strict=True))
    except OSError as exc:
        raise LabAuthorityError(f"{field} 不存在或不可读取") from exc


def _canonical_isolated_lab_directory(value: str, field: str) -> str:
    """Resolve one LAB root while rejecting symlinked and shared locations."""

    candidate = Path(value)
    if not value or not candidate.is_absolute():
        raise LabAuthorityError(f"{field} 必须是绝对路径")
    try:
        current = candidate
        while True:
            if current.is_symlink():
                raise LabAuthorityError(f"{field} 及其祖先不得包含软链接")
            if current.parent == current:
                break
            current = current.parent
    except OSError as exc:
        raise LabAuthorityError(f"{field} 无法完成软链接检查") from exc
    resolved = Path(_canonical_directory(value, field))
    forbidden = (
        Path.home() / "Library/Application Support/YiyuThinkTankWorkbench",
        Path.home() / ".openclaw/workspace/yiyu-0.28.3-repair",
    )
    for shared_root in forbidden:
        shared = shared_root.resolve(strict=False)
        if resolved == shared or shared in resolved.parents:
            raise LabAuthorityError(f"{field} 命中共享开发或真实用户目录")
    return str(resolved)


def _assert_pairwise_isolated_lab_roots(
    roots: Mapping[str, str],
) -> None:
    items = [(name, Path(value)) for name, value in roots.items()]
    for index, (left_name, left) in enumerate(items):
        for right_name, right in items[index + 1 :]:
            if left == right or left in right.parents or right in left.parents:
                raise LabAuthorityError(
                    f"{left_name} 与 {right_name} 必须两两独立且不得互为祖先"
                )


def _read_binding(path_value: str, expected_sha256: str) -> tuple[dict[str, object], str]:
    if not path_value or not Path(path_value).is_absolute():
        raise LabAuthorityError("实验模式缺少绝对路径运行绑定回执")
    binding_path = Path(path_value)
    try:
        metadata = binding_path.lstat()
    except OSError as exc:
        raise LabAuthorityError("实验运行绑定回执不存在") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise LabAuthorityError("实验运行绑定回执必须是普通文件且不得为软链接")
    if metadata.st_mode & 0o222:
        raise LabAuthorityError("实验运行绑定回执必须只读不可变")
    raw = binding_path.read_bytes()
    actual_sha256 = hashlib.sha256(raw).hexdigest()
    if not _HEX64.fullmatch(expected_sha256 or "") or actual_sha256 != expected_sha256:
        raise LabAuthorityError("实验运行绑定回执与外部权威指纹不一致")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LabAuthorityError("实验运行绑定回执不是有效 JSON") from exc
    if not isinstance(payload, dict):
        raise LabAuthorityError("实验运行绑定回执根对象类型无效")
    return payload, actual_sha256


def _require_exact_keys(payload: dict[str, object]) -> None:
    expected = {
        "schemaVersion",
        "kind",
        "experimentId",
        "runNamespace",
        "runtimeRunId",
        "runtimeManifestSha256",
        "authorizationPermitSha256",
        "programManifestSha256",
        "candidateGoReceiptSha256",
        "userAuthorizationReceiptSha256",
        "riskPolicySha256",
        "buildReceiptDigest",
        "workbenchDataDir",
        "cloudDataDir",
        "evidenceDir",
        "syntheticFixtureRoot",
        "syntheticFixtureManifestPath",
        "syntheticFixtureManifestSha256",
        "supervisorLeasePath",
        "supervisorLeaseTokenSha256",
        "rendererPort",
        "backendPort",
        "cloudBackendPort",
        "allowedTier",
        "allowedChain",
        "remoteWritesEnabled",
        "externalModelsEnabled",
        "lockedDomains",
        "issuedAt",
    }
    if set(payload) != expected:
        raise LabAuthorityError("实验运行绑定回执字段集合不属于固定 v1 合同")


def load_lab_runtime_authority(
    env: Mapping[str, str] | None = None,
) -> LabRuntimeAuthority | None:
    values = env or os.environ
    if str(values.get("YIYU_LAB_MODE", "")).strip() != "1":
        return None
    payload, binding_sha256 = _read_binding(
        str(values.get(LAB_BINDING_ENV, "")).strip(),
        str(values.get(LAB_BINDING_SHA_ENV, "")).strip(),
    )
    _require_exact_keys(payload)
    if payload.get("schemaVersion") != 1 or payload.get("kind") != LAB_BINDING_KIND:
        raise LabAuthorityError("实验运行绑定回执版本或类型无效")
    experiment_id = str(payload.get("experimentId") or "").strip()
    run_namespace = str(payload.get("runNamespace") or "").strip()
    runtime_run_id = str(payload.get("runtimeRunId") or "").strip()
    if not experiment_id or not _NAMESPACE.fullmatch(run_namespace):
        raise LabAuthorityError("实验编号或运行命名空间无效")
    expected_namespace = re.sub(r"[^a-z0-9]+", "_", experiment_id.lower()).strip("_")
    if run_namespace != expected_namespace:
        raise LabAuthorityError("运行命名空间没有由实验编号规范化派生")
    if not re.fullmatch(r"[0-9a-fA-F-]{32,36}", runtime_run_id):
        raise LabAuthorityError("底层运行编号无效")
    for field in (
        "runtimeManifestSha256",
        "authorizationPermitSha256",
        "programManifestSha256",
        "candidateGoReceiptSha256",
        "userAuthorizationReceiptSha256",
        "riskPolicySha256",
        "buildReceiptDigest",
    ):
        if not _HEX64.fullmatch(str(payload.get(field) or "")):
            raise LabAuthorityError(f"实验运行绑定回执 {field} 不是有效 SHA-256")
    workbench_data_dir = _canonical_isolated_lab_directory(
        str(payload.get("workbenchDataDir") or ""), "workbenchDataDir"
    )
    cloud_data_dir = _canonical_isolated_lab_directory(
        str(payload.get("cloudDataDir") or ""), "cloudDataDir"
    )
    evidence_dir = _canonical_isolated_lab_directory(
        str(payload.get("evidenceDir") or ""), "evidenceDir"
    )
    synthetic_fixture_root = _canonical_isolated_lab_directory(
        str(payload.get("syntheticFixtureRoot") or ""),
        "syntheticFixtureRoot",
    )
    _assert_pairwise_isolated_lab_roots(
        {
            "workbenchDataDir": workbench_data_dir,
            "cloudDataDir": cloud_data_dir,
            "evidenceDir": evidence_dir,
            "syntheticFixtureRoot": synthetic_fixture_root,
        }
    )
    synthetic_fixture_manifest_path = str(payload.get("syntheticFixtureManifestPath") or "").strip()
    if not Path(synthetic_fixture_manifest_path).is_absolute():
        raise LabAuthorityError("syntheticFixtureManifestPath 必须是绝对路径")
    if not _HEX64.fullmatch(str(payload.get("syntheticFixtureManifestSha256") or "")):
        raise LabAuthorityError("syntheticFixtureManifestSha256 不是有效 SHA-256")
    supervisor_lease_path = str(payload.get("supervisorLeasePath") or "").strip()
    if not Path(supervisor_lease_path).is_absolute():
        raise LabAuthorityError("supervisorLeasePath 必须是绝对路径")
    if not _HEX64.fullmatch(str(payload.get("supervisorLeaseTokenSha256") or "")):
        raise LabAuthorityError("supervisorLeaseTokenSha256 不是有效 SHA-256")
    expected_workbench = _canonical_directory(str(values.get("YIYU_WORKBENCH_DATA_DIR", "")), "YIYU_WORKBENCH_DATA_DIR")
    expected_cloud = _canonical_directory(str(values.get("YIYU_CLOUD_DATA_DIR", "")), "YIYU_CLOUD_DATA_DIR")
    expected_evidence = _canonical_directory(str(values.get("YIYU_LAB_EVIDENCE_DIR", "")), "YIYU_LAB_EVIDENCE_DIR")
    if workbench_data_dir != expected_workbench or cloud_data_dir != expected_cloud:
        raise LabAuthorityError("实验运行绑定回执与后端物理数据目录不一致")
    if evidence_dir != expected_evidence:
        raise LabAuthorityError("实验运行绑定回执与证据目录不一致")
    try:
        Path(supervisor_lease_path).resolve(strict=False).relative_to(Path(evidence_dir))
    except ValueError as exc:
        raise LabAuthorityError("实验室总监督租约必须位于证据目录内") from exc
    if payload.get("remoteWritesEnabled") is not False:
        raise LabAuthorityError("隔离实验室禁止远端写入")
    if payload.get("externalModelsEnabled") is not False:
        raise LabAuthorityError("本候选实验禁止外部模型")
    ports = [payload.get("rendererPort"), payload.get("backendPort"), payload.get("cloudBackendPort")]
    if any(not isinstance(port, int) or isinstance(port, bool) or port < 1024 or port > 65535 for port in ports):
        raise LabAuthorityError("实验运行绑定回执端口无效")
    if len(set(ports)) != 3:
        raise LabAuthorityError("实验运行绑定回执端口必须互不相同")
    if payload.get("allowedTier") != "T1" or payload.get("allowedChain") != "CHAIN-P0-DOC-QA-001":
        raise LabAuthorityError("实验运行绑定回执越出已批准的 T1 文档链")
    issued_at = payload.get("issuedAt")
    if not isinstance(issued_at, str):
        raise LabAuthorityError("实验运行绑定回执签发时间无效")
    try:
        datetime.fromisoformat(issued_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise LabAuthorityError("实验运行绑定回执签发时间无效") from exc
    locked_domains_raw = payload.get("lockedDomains")
    if not isinstance(locked_domains_raw, list) or not all(
        isinstance(item, str) and item.strip() for item in locked_domains_raw
    ):
        raise LabAuthorityError("实验运行绑定回执 lockedDomains 无效")
    required_locked = {
        "tasks",
        "task_collaborators",
        "task_lists",
        "task_tags",
        "task_settings",
        "task_views",
        "plans",
        "calendar",
        "event_lines",
    }
    locked_domains = tuple(sorted(set(locked_domains_raw)))
    if not required_locked.issubset(locked_domains):
        raise LabAuthorityError("实验运行绑定回执没有锁定全部禁止业务域")
    authority = LabRuntimeAuthority(
        experiment_id=experiment_id,
        run_namespace=run_namespace,
        runtime_run_id=runtime_run_id,
        workbench_data_dir=workbench_data_dir,
        cloud_data_dir=cloud_data_dir,
        evidence_dir=evidence_dir,
        synthetic_fixture_root=synthetic_fixture_root,
        synthetic_fixture_manifest_path=synthetic_fixture_manifest_path,
        synthetic_fixture_manifest_sha256=str(payload["syntheticFixtureManifestSha256"]),
        supervisor_lease_path=supervisor_lease_path,
        supervisor_lease_token_sha256=str(payload["supervisorLeaseTokenSha256"]),
        external_models_enabled=False,
        locked_domains=locked_domains,
        binding_sha256=binding_sha256,
    )
    # The fixture allow-list is authority, not a late optional import filter.
    # Validate every listed file before the application opens its database.
    _load_verified_fixture_manifest(authority, verify_all_files=True)
    return authority


def require_lab_runtime_authority(env: Mapping[str, str] | None = None) -> LabRuntimeAuthority:
    authority = load_lab_runtime_authority(env)
    if authority is None:
        raise LabAuthorityError("当前不是已验证的隔离实验运行")
    return authority


def authority_id(prefix: str, *, random_length: int = 10) -> str:
    """生产保持旧格式；实验编号携带服务器已验证的运行命名空间。"""
    normalized_prefix = re.sub(r"[^a-z0-9]+", "_", prefix.lower()).strip("_")
    if not normalized_prefix:
        raise ValueError("ID prefix must not be empty")
    authority = load_lab_runtime_authority()
    suffix = uuid4().hex[:random_length]
    if authority is None:
        return f"{normalized_prefix}_{suffix}"
    return f"{normalized_prefix}_{authority.namespace_token}_{suffix}"


def lab_fixed_authority_id(prefix: str, suffix: str) -> str:
    authority = require_lab_runtime_authority()
    normalized_suffix = re.sub(r"[^a-z0-9]+", "_", suffix.lower()).strip("_")
    if not normalized_suffix:
        raise ValueError("ID suffix must not be empty")
    return f"{prefix}_{authority.namespace_token}_{normalized_suffix}"


def external_models_are_allowed() -> bool:
    # Manual, unsigned functional previews still need a fail-closed way to
    # guarantee that no stored provider credentials or inherited settings can
    # reach an external model.  This switch can only remove capability; it
    # cannot override a verified lab authority or enable a provider.
    if str(os.environ.get(EXTERNAL_MODELS_DISABLED_ENV, "")).strip() == "1":
        return False
    authority = load_lab_runtime_authority()
    return True if authority is None else authority.external_models_enabled


def require_external_models_allowed() -> None:
    """Hard stop at every model transport, independent of stored settings."""
    if not external_models_are_allowed():
        raise LabAuthorityError("本隔离实验已由服务器权威禁止外部大模型调用")


def assert_lab_domain_write_allowed(domain: str) -> None:
    """Reject writes to domains outside the explicitly approved T1 chain."""
    authority = load_lab_runtime_authority()
    if authority is None:
        return
    normalized = re.sub(r"[^a-z0-9_]+", "_", str(domain).lower()).strip("_")
    if normalized in authority.locked_domains:
        raise LabAuthorityError(f"本次 T1 隔离实验已锁定业务域：{normalized}")


def assert_lab_route_mutation_allowed(
    method: str,
    path: str,
    *,
    authority: LabRuntimeAuthority | None = None,
) -> None:
    """Only the explicitly approved T1 document chain may mutate in a lab."""
    current = authority or load_lab_runtime_authority()
    if current is None:
        return
    normalized_method = str(method or "").upper()
    normalized_path = str(path or "").rstrip("/") or "/"
    if normalized_method == "POST" and normalized_path == "/api/v1/imports":
        return
    client_match = re.fullmatch(
        r"/api/v1/clients/([^/]+)/workspace/chat(?:/start)?",
        normalized_path,
    )
    if normalized_method == "POST" and client_match:
        assert_lab_scoped_authority_id(
            client_match.group(1),
            "client",
            authority=current,
        )
        return
    lifecycle_match = re.fullmatch(
        r"/api/v1/clients/([^/]+)/documents/([^/]+)(/restore)?",
        normalized_path,
    )
    if lifecycle_match and (
        (normalized_method == "DELETE" and lifecycle_match.group(3) is None)
        or (normalized_method == "POST" and lifecycle_match.group(3) == "/restore")
    ):
        assert_lab_scoped_authority_id(
            lifecycle_match.group(1),
            "client",
            authority=current,
        )
        assert_lab_scoped_authority_id(
            lifecycle_match.group(2),
            "doc",
            authority=current,
        )
        return
    raise LabAuthorityError(
        "本次 T1 隔离实验只开放资料导入、问答、撤销和恢复写入口"
    )


def _lab_table_is_locked(table_name: str) -> bool:
    normalized = str(table_name or "").strip().lower()
    return (
        normalized == "tasks"
        or normalized.startswith("task_")
        or normalized == "plans"
        or normalized.startswith("plan_")
        or normalized.startswith("calendar_")
        or normalized == "event_lines"
        or normalized.startswith("event_line_")
    )


def install_lab_sqlite_write_authorizer(connection: sqlite3.Connection) -> bool:
    """Add a transaction-level guard below routes, services and workers."""
    if load_lab_runtime_authority() is None:
        return False
    existing = _LAB_SQLITE_AUTHORIZER_STATES.get(id(connection))
    if existing is not None:
        if existing[0] is not connection:
            raise LabAuthorityError("实验数据库连接身份发生冲突")
        return True
    authorizer_state = {
        "schema_sealed": False,
        "schema_mutation_actions_seen": 0,
        "schema_mutation_actions_allowed": 0,
        "schema_mutation_actions_denied": 0,
    }
    _LAB_SQLITE_AUTHORIZER_STATES[id(connection)] = (connection, authorizer_state)
    write_actions = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
    schema_or_attachment_actions = {
        getattr(sqlite3, name)
        for name in (
            "SQLITE_CREATE_INDEX",
            "SQLITE_CREATE_TABLE",
            "SQLITE_CREATE_TEMP_INDEX",
            "SQLITE_CREATE_TEMP_TABLE",
            "SQLITE_CREATE_TEMP_TRIGGER",
            "SQLITE_CREATE_TEMP_VIEW",
            "SQLITE_CREATE_TRIGGER",
            "SQLITE_CREATE_VIEW",
            "SQLITE_CREATE_VTABLE",
            "SQLITE_DROP_INDEX",
            "SQLITE_DROP_TABLE",
            "SQLITE_DROP_TEMP_INDEX",
            "SQLITE_DROP_TEMP_TABLE",
            "SQLITE_DROP_TEMP_TRIGGER",
            "SQLITE_DROP_TEMP_VIEW",
            "SQLITE_DROP_TRIGGER",
            "SQLITE_DROP_VIEW",
            "SQLITE_DROP_VTABLE",
            "SQLITE_ALTER_TABLE",
            "SQLITE_ANALYZE",
            "SQLITE_REINDEX",
            "SQLITE_ATTACH",
            "SQLITE_DETACH",
        )
        if hasattr(sqlite3, name)
    }
    write_only_pragmas = {
        "incremental_vacuum",
        "journal_mode",
        "journal_size_limit",
        "locking_mode",
        "max_page_count",
        "optimize",
        "page_size",
        "shrink_memory",
        "wal_autocheckpoint",
        "wal_checkpoint",
    }
    read_only_pragmas_with_arguments = {
        "foreign_key_list",
        "index_info",
        "index_list",
        "index_xinfo",
        "integrity_check",
        "quick_check",
        "table_info",
        "table_xinfo",
    }

    def _authorizer(
        action_code: int,
        arg1: str | None,
        arg2: str | None,
        _database_name: str | None,
        _trigger_name: str | None,
    ) -> int:
        # T1 permits schema construction only during the trusted, unscoped
        # application bootstrap.  HTTP requests can never mutate structure;
        # once create_app seals the connection, background work cannot either.
        if action_code in schema_or_attachment_actions:
            authorizer_state["schema_mutation_actions_seen"] += 1
            if authorizer_state["schema_sealed"] or _LAB_HTTP_REQUEST_MODE.get() != "unscoped":
                authorizer_state["schema_mutation_actions_denied"] += 1
                return sqlite3.SQLITE_DENY
            authorizer_state["schema_mutation_actions_allowed"] += 1
        if action_code == sqlite3.SQLITE_PRAGMA:
            pragma_name = str(arg1 or "").strip().lower()
            pragma_is_mutating = (
                pragma_name in write_only_pragmas
                or (
                    arg2 is not None
                    and pragma_name not in read_only_pragmas_with_arguments
                )
            )
            if pragma_is_mutating:
                authorizer_state["schema_mutation_actions_seen"] += 1
                if authorizer_state["schema_sealed"] or _LAB_HTTP_REQUEST_MODE.get() != "unscoped":
                    authorizer_state["schema_mutation_actions_denied"] += 1
                    return sqlite3.SQLITE_DENY
                authorizer_state["schema_mutation_actions_allowed"] += 1
        if action_code in write_actions:
            if _LAB_HTTP_REQUEST_MODE.get() == "read_only":
                return sqlite3.SQLITE_DENY
            if _lab_table_is_locked(str(arg1 or "")):
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    connection.set_authorizer(_authorizer)
    return True


def seal_lab_sqlite_schema_mutations(connection: sqlite3.Connection) -> bool:
    """Irreversibly close the trusted LAB schema-bootstrap window."""
    if load_lab_runtime_authority() is None:
        return False
    registered = _LAB_SQLITE_AUTHORIZER_STATES.get(id(connection))
    if registered is None or registered[0] is not connection:
        raise LabAuthorityError("实验数据库尚未安装结构写入守门器")
    registered[1]["schema_sealed"] = True
    return True


def lab_sqlite_schema_authorizer_receipt(
    connection: sqlite3.Connection,
) -> dict[str, object]:
    """Return server-owned counters proving the live DDL gate posture."""

    if load_lab_runtime_authority() is None:
        raise LabAuthorityError("当前不是已验证的隔离实验运行")
    registered = _LAB_SQLITE_AUTHORIZER_STATES.get(id(connection))
    if registered is None or registered[0] is not connection:
        raise LabAuthorityError("实验数据库尚未安装结构写入守门器")
    state = registered[1]
    return {
        "schemaSealed": bool(state["schema_sealed"]),
        "schemaMutationActionsSeen": int(state["schema_mutation_actions_seen"]),
        "schemaMutationActionsAllowed": int(
            state["schema_mutation_actions_allowed"]
        ),
        "schemaMutationActionsDenied": int(state["schema_mutation_actions_denied"]),
    }


def enter_lab_http_request(
    method: str,
    *,
    authority: LabRuntimeAuthority | None = None,
) -> Token[str] | None:
    """Bind a request-level write posture below endpoint implementation.

    GET/HEAD/OPTIONS must be observational.  If a legacy read endpoint hides a
    cache refresh, sync pull or projection mutation, SQLite rejects it instead
    of silently teaching the new architecture that reads may write.
    """
    if (authority or load_lab_runtime_authority()) is None:
        return None
    normalized_method = str(method or "").upper()
    mode = "read_only" if normalized_method in {"GET", "HEAD", "OPTIONS"} else "t1_mutation"
    return _LAB_HTTP_REQUEST_MODE.set(mode)


def exit_lab_http_request(token: Token[str] | None) -> None:
    if token is not None:
        _LAB_HTTP_REQUEST_MODE.reset(token)


def assert_lab_scoped_authority_id(
    value: str,
    prefix: str,
    *,
    authority: LabRuntimeAuthority | None = None,
) -> None:
    """Require a business identifier to carry the current verified run scope."""
    current = authority or load_lab_runtime_authority()
    if current is None:
        return
    normalized_prefix = re.sub(r"[^a-z0-9]+", "_", str(prefix).lower()).strip("_")
    expected = f"{normalized_prefix}_{current.namespace_token}_"
    if not str(value or "").startswith(expected):
        raise LabAuthorityError(
            f"隔离实验拒绝不属于本次运行命名空间的 {normalized_prefix} 编号"
        )


def assert_lab_supervisor_lease(
    authority: LabRuntimeAuthority | None = None,
    *,
    max_age_seconds: float = 5.0,
) -> None:
    """拒绝脱离总监督进程的孤儿后端继续提供服务。"""
    current = authority or load_lab_runtime_authority()
    if current is None:
        return
    lease_path = Path(current.supervisor_lease_path)
    try:
        metadata = lease_path.lstat()
        raw = lease_path.read_bytes()
    except OSError as exc:
        raise LabAuthorityError("实验室总监督租约不存在") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise LabAuthorityError("实验室总监督租约必须是普通文件且不得为软链接")
    try:
        lease = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LabAuthorityError("实验室总监督租约不是有效 JSON") from exc
    if not isinstance(lease, dict) or set(lease) != {"schemaVersion", "token", "updatedAtMs", "supervisorPid"}:
        raise LabAuthorityError("实验室总监督租约字段集合无效")
    if lease.get("schemaVersion") != 1 or not isinstance(lease.get("token"), str):
        raise LabAuthorityError("实验室总监督租约内容无效")
    token_sha = hashlib.sha256(str(lease["token"]).encode("utf-8")).hexdigest()
    if token_sha != current.supervisor_lease_token_sha256:
        raise LabAuthorityError("实验室总监督租约令牌与运行绑定不一致")
    updated_at_ms = lease.get("updatedAtMs")
    if not isinstance(updated_at_ms, int) or updated_at_ms <= 0:
        raise LabAuthorityError("实验室总监督租约时间无效")
    now_seconds = time.time()
    updated_at_seconds = updated_at_ms / 1000.0
    if updated_at_seconds > now_seconds + 2.0:
        raise LabAuthorityError("实验室总监督租约时间来自未来，拒绝伪造续租")
    age_seconds = now_seconds - updated_at_seconds
    if age_seconds > max_age_seconds:
        raise LabAuthorityError("实验室总监督租约已过期，拒绝孤儿后端继续服务")
    supervisor_pid = lease.get("supervisorPid")
    if (
        not isinstance(supervisor_pid, int)
        or isinstance(supervisor_pid, bool)
        or supervisor_pid <= 1
        or not _is_current_or_ancestor_process(supervisor_pid)
    ):
        raise LabAuthorityError("实验室总监督进程不是当前后端的存活祖先进程")


def _is_current_or_ancestor_process(expected_pid: int, *, max_depth: int = 16) -> bool:
    """Prove that the lease writer still owns this process tree."""
    current_pid = os.getpid()
    if expected_pid == current_pid:
        return True
    if os.name == "nt":
        try:
            os.kill(expected_pid, 0)
        except OSError:
            return False
        return True
    for _ in range(max_depth):
        if current_pid <= 1:
            return False
        try:
            result = subprocess.run(
                ["ps", "-o", "ppid=", "-p", str(current_pid)],
                check=True,
                capture_output=True,
                text=True,
                timeout=1,
            )
            parent_pid = int(result.stdout.strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        if parent_pid == expected_pid:
            return True
        if parent_pid == current_pid:
            return False
        current_pid = parent_pid
    return False


def _load_verified_fixture_manifest(
    authority: LabRuntimeAuthority,
    *,
    verify_all_files: bool,
) -> dict[str, tuple[str, int]]:
    manifest_path = Path(authority.synthetic_fixture_manifest_path)
    try:
        metadata = manifest_path.lstat()
        raw = manifest_path.read_bytes()
    except OSError as exc:
        raise LabAuthorityError("合成资料清单不存在") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o222:
        raise LabAuthorityError("合成资料清单必须是只读普通文件且不得为软链接")
    if hashlib.sha256(raw).hexdigest() != authority.synthetic_fixture_manifest_sha256:
        raise LabAuthorityError("合成资料清单与运行绑定指纹不一致")
    root = Path(authority.synthetic_fixture_root).resolve(strict=True)
    try:
        manifest_path.resolve(strict=True).relative_to(root)
    except ValueError as exc:
        raise LabAuthorityError("合成资料清单必须位于合成资料根目录内") from exc
    try:
        manifest = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LabAuthorityError("合成资料清单不是有效 JSON") from exc
    if not isinstance(manifest, dict) or set(manifest) != {"schemaVersion", "kind", "files"}:
        raise LabAuthorityError("合成资料清单字段集合无效")
    if manifest.get("schemaVersion") != 1 or manifest.get("kind") != "yiyu.synthetic-fixture-manifest.v1":
        raise LabAuthorityError("合成资料清单版本无效")
    files = manifest.get("files")
    if not isinstance(files, list):
        raise LabAuthorityError("合成资料清单文件列表无效")
    allowed: dict[str, tuple[str, int]] = {}
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"relativePath", "sha256", "size"}:
            raise LabAuthorityError("合成资料清单条目字段集合无效")
        rel = entry.get("relativePath")
        digest = entry.get("sha256")
        size = entry.get("size")
        if (
            not isinstance(rel, str)
            or not rel
            or rel.startswith("/")
            or ".." in Path(rel).parts
            or not isinstance(digest, str)
            or not _HEX64.fullmatch(digest)
            or not isinstance(size, int)
            or size < 0
        ):
            raise LabAuthorityError("合成资料清单条目内容无效")
        if rel in allowed:
            raise LabAuthorityError("合成资料清单包含重复路径")
        allowed[rel] = (digest, size)
        if verify_all_files:
            # Inspect the lexical path before resolving it.  Calling resolve()
            # first would follow a symlink and make the later lstat() check
            # inspect the target instead of the forbidden link itself.
            lexical_path = root / rel
            try:
                lexical_meta = lexical_path.lstat()
            except OSError as exc:
                raise LabAuthorityError("合成资料清单列出的文件不存在") from exc
            if stat.S_ISLNK(lexical_meta.st_mode) or not stat.S_ISREG(lexical_meta.st_mode):
                raise LabAuthorityError("合成资料必须是普通文件且不得为软链接")
            listed_path = lexical_path.resolve(strict=True)
            try:
                listed_path.relative_to(root)
            except ValueError as exc:
                raise LabAuthorityError("合成资料清单包含越界路径") from exc
            listed_content = listed_path.read_bytes()
            if len(listed_content) != size or hashlib.sha256(listed_content).hexdigest() != digest:
                raise LabAuthorityError("合成资料内容与签名清单不一致")
    return allowed


def assert_lab_fixture_path_allowed(candidate_path: str) -> str:
    """实验模式只允许读取签名清单内的纯合成资料。"""
    authority = require_lab_runtime_authority()
    allowed = _load_verified_fixture_manifest(authority, verify_all_files=False)
    lexical_target = Path(candidate_path)
    try:
        lexical_meta = lexical_target.lstat()
    except OSError as exc:
        raise LabAuthorityError("实验室指定的合成资料不存在") from exc
    if stat.S_ISLNK(lexical_meta.st_mode) or not stat.S_ISREG(lexical_meta.st_mode):
        raise LabAuthorityError("合成资料必须是普通文件且不得为软链接")
    target = lexical_target.resolve(strict=True)
    root = Path(authority.synthetic_fixture_root).resolve(strict=True)
    try:
        relative = target.relative_to(root).as_posix()
    except ValueError as exc:
        raise LabAuthorityError("实验室拒绝读取合成资料根目录以外的文件") from exc
    if relative not in allowed:
        raise LabAuthorityError("实验室拒绝读取未列入签名清单的文件")
    expected_digest, expected_size = allowed[relative]
    content = target.read_bytes()
    if len(content) != expected_size or hashlib.sha256(content).hexdigest() != expected_digest:
        raise LabAuthorityError("合成资料内容与签名清单不一致")
    return str(target)


def assert_lab_import_request_allowed(
    *,
    client_id: str,
    mode: str,
    paths: list[str],
) -> list[str]:
    """Validate the complete T1 import boundary before any business mutation."""
    if load_lab_runtime_authority() is None:
        return [str(item) for item in paths]
    assert_lab_scoped_authority_id(client_id, "client")
    if str(mode or "").strip().lower() == "folder":
        raise LabAuthorityError("本次 T1 隔离实验禁止目录扫描导入")
    if not paths:
        raise LabAuthorityError("本次 T1 隔离实验没有收到合成资料路径")
    return [assert_lab_fixture_path_allowed(str(item)) for item in paths]


def stage_verified_lab_import_paths(
    *,
    client_id: str,
    mode: str,
    paths: list[str],
    stage_id: str | None = None,
) -> list[str]:
    """Copy verified fixture bytes to immutable managed paths before import.

    Opening the fixture with ``O_NOFOLLOW`` and copying from that already-open
    descriptor closes the check/use replacement window.  Downstream code must
    consume only the returned paths.
    """
    authority = load_lab_runtime_authority()
    if authority is None:
        return [str(item) for item in paths]
    import_role_by_stage = {
        "DOCQA-LC-S02-IMPORT-V1": "v1",
        "DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2": "v2",
    }
    expected_role = import_role_by_stage.get(str(stage_id or ""))
    if expected_role is None:
        raise LabAuthorityError("实验导入缺少服务器冻结的 V1/V2 阶段")
    if len(paths) != 1:
        raise LabAuthorityError("每个实验导入阶段必须且只能提交一份资料")
    verified_paths = assert_lab_import_request_allowed(
        client_id=client_id,
        mode=mode,
        paths=paths,
    )
    allowed = _load_verified_fixture_manifest(authority, verify_all_files=False)
    fixture_root = Path(authority.synthetic_fixture_root).resolve(strict=True)
    role_entries = [
        (relative, digest, size)
        for relative, (digest, size) in allowed.items()
        if Path(relative).parts
        and Path(relative).parts[0] == expected_role
    ]
    if len(role_entries) != 1:
        raise LabAuthorityError("签名清单中的阶段资料角色不是唯一值")
    expected_relative, expected_digest, expected_size = role_entries[0]
    source = Path(verified_paths[0])
    expected_source = (fixture_root / expected_relative).resolve(strict=True)
    if source != expected_source:
        raise LabAuthorityError("当前阶段提交的资料与签名清单角色不匹配")

    # Read and verify the complete source through one no-follow descriptor
    # before creating even the managed staging directory.  This keeps every
    # rejected request at zero filesystem/business mutation.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        source_fd = os.open(source, flags)
    except OSError as exc:
        raise LabAuthorityError("无法安全打开合成资料") from exc
    try:
        metadata = os.fstat(source_fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise LabAuthorityError("合成资料必须是普通文件")
        chunks: list[bytes] = []
        digest = hashlib.sha256()
        total_size = 0
        while True:
            chunk = os.read(source_fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
            digest.update(chunk)
            total_size += len(chunk)
    finally:
        os.close(source_fd)
    if total_size != expected_size or digest.hexdigest() != expected_digest:
        raise LabAuthorityError("合成资料在校验与固化之间发生变化")

    staging_root = Path(authority.workbench_data_dir) / "lab-authorized-staging"
    staging_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest_dir = staging_root / expected_digest
    try:
        digest_dir.mkdir(mode=0o700, exist_ok=False)
    except FileExistsError:
        digest_dir_metadata = digest_dir.lstat()
        if stat.S_ISLNK(digest_dir_metadata.st_mode) or not stat.S_ISDIR(
            digest_dir_metadata.st_mode
        ):
            raise LabAuthorityError("隔离实验受管副本目录类型无效")
    destination = digest_dir / source.name
    destination_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        destination_fd = os.open(destination, destination_flags, 0o400)
    except FileExistsError:
        try:
            existing_fd = os.open(destination, flags)
        except OSError as exc:
            raise LabAuthorityError("无法安全复验隔离实验受管副本") from exc
        try:
            existing_metadata = os.fstat(existing_fd)
            existing_digest = hashlib.sha256()
            existing_size = 0
            while True:
                existing_chunk = os.read(existing_fd, 1024 * 1024)
                if not existing_chunk:
                    break
                existing_digest.update(existing_chunk)
                existing_size += len(existing_chunk)
        finally:
            os.close(existing_fd)
        if not stat.S_ISREG(existing_metadata.st_mode) or (
            existing_size != expected_size
            or existing_digest.hexdigest() != expected_digest
        ):
            raise LabAuthorityError("隔离实验受管副本与签名资料不一致")
    else:
        try:
            for chunk in chunks:
                view = memoryview(chunk)
                while view:
                    written = os.write(destination_fd, view)
                    if written <= 0:
                        raise LabAuthorityError("隔离实验受管副本写入不完整")
                    view = view[written:]
            os.fsync(destination_fd)
        finally:
            os.close(destination_fd)
        destination.chmod(0o400)
    return [str(destination.resolve(strict=True))]
