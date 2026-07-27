from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import lab_runtime_authority as lab_authority_module

from app.services.lab_runtime_authority import (
    EXTERNAL_MODELS_DISABLED_ENV,
    LAB_BINDING_ENV,
    LAB_BINDING_KIND,
    LAB_BINDING_SHA_ENV,
    LabAuthorityError,
    assert_lab_domain_write_allowed,
    assert_lab_fixture_path_allowed,
    assert_lab_import_request_allowed,
    assert_lab_route_mutation_allowed,
    assert_lab_scoped_authority_id,
    assert_lab_supervisor_lease,
    authority_id,
    enter_lab_http_request,
    exit_lab_http_request,
    external_models_are_allowed,
    install_lab_sqlite_write_authorizer,
    lab_sqlite_schema_authorizer_receipt,
    lab_backend_process_proof,
    load_lab_runtime_authority,
    require_external_models_allowed,
    seal_lab_sqlite_schema_mutations,
    stage_verified_lab_import_paths,
)
from app.services.lab_database_template import (
    TEMPLATE_DATABASE_RELATIVE_PATH,
    TEMPLATE_IDENTITY_RELATIVE_PATH,
    build_schema_only_database_template,
)


REQUIRED_LOCKED_DOMAINS = [
    "tasks",
    "task_collaborators",
    "task_lists",
    "task_tags",
    "task_settings",
    "task_views",
    "plans",
    "calendar",
    "event_lines",
]


def test_lab_backend_process_proof_matches_cross_runtime_golden_vector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        lab_authority_module,
        "load_lab_runtime_authority",
        lambda: SimpleNamespace(
            experiment_id="cycle004-run002",
            run_namespace="cycle004_run002",
            runtime_run_id="12345678-1234-1234-1234-123456789abc",
            binding_sha256="a" * 64,
        ),
    )
    monkeypatch.setenv("YIYU_LAB_BACKEND_PROOF_STDIN", "1")
    monkeypatch.setenv(
        "YIYU_LAB_BACKEND_SPAWN_GENERATION_ID",
        "87654321-4321-4321-4321-cba987654321",
    )
    monkeypatch.setattr(lab_authority_module, "_LAB_BACKEND_PROOF_SECRET", None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{'c' * 64}\n"))
    monkeypatch.setattr(os, "getpid", lambda: 43210)

    receipt = lab_backend_process_proof(
        "b" * 64,
        backend_port=47943,
        data_dir="/private/tmp/yiyu-cycle004-run002",
        schema_version=20260720,
        feature_flags=(
            "chat.general-answer",
            "knowledge.vectorize-answer",
            "task-projection-v1",
        ),
    )

    assert receipt == {
        "labServerPid": 43210,
        "labSpawnGenerationId": "87654321-4321-4321-4321-cba987654321",
        "labProofChallenge": "b" * 64,
        "labProcessProof": "e2c33efc61160ef138da738733a69e28a7b4a6ce7ad72081834a79172b4f502f",
        "labBackendPort": 47943,
        "labFeatureSetSha256": "8e1a87605673647a9a075c74cc66e44a634277da2e64671b54d02ae2c7bec758",
    }


def _binding_payload(
    workbench_dir: Path,
    cloud_dir: Path,
    evidence_dir: Path,
    synthetic_fixture_root: Path,
    *,
    experiment_id: str = "cycle004-run002",
) -> dict[str, object]:
    run_namespace = re.sub(r"[^a-z0-9]+", "_", experiment_id.lower()).strip("_")
    return {
        "schemaVersion": 1,
        "kind": LAB_BINDING_KIND,
        "experimentId": experiment_id,
        "runNamespace": run_namespace,
        "runtimeRunId": "12345678-1234-1234-1234-123456789abc",
        "runtimeManifestSha256": "1" * 64,
        "authorizationPermitSha256": "2" * 64,
        "programManifestSha256": "3" * 64,
        "candidateGoReceiptSha256": "4" * 64,
        "userAuthorizationReceiptSha256": "5" * 64,
        "riskPolicySha256": "6" * 64,
        "buildReceiptDigest": "7" * 64,
        "workbenchDataDir": str(workbench_dir.resolve()),
        "cloudDataDir": str(cloud_dir.resolve()),
        "evidenceDir": str(evidence_dir.resolve()),
        "syntheticFixtureRoot": str(synthetic_fixture_root.resolve()),
        "syntheticFixtureManifestPath": str(
            (synthetic_fixture_root / "manifest.json").resolve()
        ),
        "syntheticFixtureManifestSha256": "8" * 64,
        "supervisorLeasePath": str((evidence_dir / "supervisor-lease.json").resolve()),
        "supervisorLeaseTokenSha256": "9" * 64,
        "rendererPort": 4188,
        "backendPort": 47943,
        "cloudBackendPort": 47944,
        "allowedTier": "T1",
        "allowedChain": "CHAIN-P0-DOC-QA-001",
        "remoteWritesEnabled": False,
        "externalModelsEnabled": False,
        "lockedDomains": REQUIRED_LOCKED_DOMAINS,
        "issuedAt": "2026-07-22T00:00:00+08:00",
    }


def _write_binding(
    tmp_path: Path,
    *,
    payload_mutator=None,
    experiment_id: str = "cycle004-run002",
    readonly: bool = True,
) -> tuple[dict[str, str], Path, dict[str, object]]:
    workbench_dir = tmp_path / "workbench"
    cloud_dir = tmp_path / "cloud"
    evidence_dir = tmp_path / "evidence"
    synthetic_fixture_root = tmp_path / "synthetic-fixtures"
    workbench_dir.mkdir(parents=True)
    cloud_dir.mkdir(parents=True)
    evidence_dir.mkdir(parents=True)
    synthetic_fixture_root.mkdir(parents=True)
    fixture_v1_dir = synthetic_fixture_root / "v1"
    fixture_v2_dir = synthetic_fixture_root / "v2"
    fixture_v1_dir.mkdir()
    fixture_v2_dir.mkdir()
    fixture_path = fixture_v1_dir / "synthetic-client-brief.txt"
    fixture_v2_path = fixture_v2_dir / fixture_path.name
    fixture_raw = "纯合成客户资料：甲项目，所有人物和日期均为虚构。\n".encode("utf-8")
    fixture_v2_raw = "纯合成客户资料：甲项目第二版，内容已经变化。\n".encode("utf-8")
    fixture_path.write_bytes(fixture_raw)
    fixture_v2_path.write_bytes(fixture_v2_raw)
    fixture_manifest = {
        "schemaVersion": 1,
        "kind": "yiyu.synthetic-fixture-manifest.v1",
        "files": [
            {
                "relativePath": "v1/synthetic-client-brief.txt",
                "sha256": hashlib.sha256(fixture_raw).hexdigest(),
                "size": len(fixture_raw),
            },
            {
                "relativePath": "v2/synthetic-client-brief.txt",
                "sha256": hashlib.sha256(fixture_v2_raw).hexdigest(),
                "size": len(fixture_v2_raw),
            },
        ],
    }
    fixture_manifest_raw = (
        json.dumps(fixture_manifest, ensure_ascii=False, sort_keys=True) + "\n"
    ).encode("utf-8")
    fixture_manifest_path = synthetic_fixture_root / "manifest.json"
    fixture_manifest_path.write_bytes(fixture_manifest_raw)
    fixture_manifest_path.chmod(0o444)
    payload = _binding_payload(
        workbench_dir,
        cloud_dir,
        evidence_dir,
        synthetic_fixture_root,
        experiment_id=experiment_id,
    )
    payload["syntheticFixtureManifestSha256"] = hashlib.sha256(
        fixture_manifest_raw
    ).hexdigest()
    if payload_mutator is not None:
        payload_mutator(payload)
    raw = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode()
    binding_path = tmp_path / "lab-authority-binding.json"
    binding_path.write_bytes(raw)
    binding_path.chmod(0o444 if readonly else 0o644)
    env = {
        "YIYU_LAB_MODE": "1",
        LAB_BINDING_ENV: str(binding_path.resolve()),
        LAB_BINDING_SHA_ENV: hashlib.sha256(raw).hexdigest(),
        "YIYU_WORKBENCH_DATA_DIR": str(workbench_dir.resolve()),
        "YIYU_CLOUD_DATA_DIR": str(cloud_dir.resolve()),
        "YIYU_LAB_EVIDENCE_DIR": str(evidence_dir.resolve()),
    }
    return env, binding_path, payload


def _install_env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def test_production_id_format_remains_legacy_compatible(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("YIYU_LAB_MODE", raising=False)
    monkeypatch.delenv(LAB_BINDING_ENV, raising=False)
    monkeypatch.delenv(LAB_BINDING_SHA_ENV, raising=False)

    generated = authority_id("Client")

    assert re.fullmatch(r"client_[0-9a-f]{10}", generated)


def test_process_external_model_kill_switch_only_removes_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("YIYU_LAB_MODE", raising=False)
    monkeypatch.delenv(LAB_BINDING_ENV, raising=False)
    monkeypatch.delenv(LAB_BINDING_SHA_ENV, raising=False)
    monkeypatch.delenv(EXTERNAL_MODELS_DISABLED_ENV, raising=False)

    assert external_models_are_allowed() is True

    monkeypatch.setenv(EXTERNAL_MODELS_DISABLED_ENV, "1")
    assert external_models_are_allowed() is False
    with pytest.raises(LabAuthorityError, match="禁止外部大模型"):
        require_external_models_allowed()


def test_lab_mode_without_binding_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YIYU_LAB_MODE", "1")
    monkeypatch.delenv(LAB_BINDING_ENV, raising=False)
    monkeypatch.delenv(LAB_BINDING_SHA_ENV, raising=False)

    with pytest.raises(LabAuthorityError, match="缺少绝对路径"):
        authority_id("client")


def test_valid_readonly_binding_namespaces_generated_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _, _ = _write_binding(tmp_path)
    _install_env(monkeypatch, env)

    authority = load_lab_runtime_authority()
    generated = authority_id("Client")

    assert authority is not None
    assert authority.run_namespace == "cycle004_run002"
    assert re.fullmatch(r"client_cycle004_run002_12345678_[0-9a-f]{10}", generated)
    assert_lab_scoped_authority_id(generated, "client")
    with pytest.raises(LabAuthorityError, match="不属于本次运行命名空间"):
        assert_lab_scoped_authority_id("client_legacy_or_other_run", "client")


def test_writable_binding_is_rejected(tmp_path: Path) -> None:
    env, _, _ = _write_binding(tmp_path, readonly=False)

    with pytest.raises(LabAuthorityError, match="只读不可变"):
        load_lab_runtime_authority(env)


def test_lab_roots_must_be_pairwise_disjoint_before_database_open(
    tmp_path: Path,
) -> None:
    def overlap(payload: dict[str, object]) -> None:
        payload["evidenceDir"] = payload["workbenchDataDir"]

    env, _, _ = _write_binding(tmp_path, payload_mutator=overlap)
    env["YIYU_LAB_EVIDENCE_DIR"] = env["YIYU_WORKBENCH_DATA_DIR"]
    with pytest.raises(LabAuthorityError, match="两两独立"):
        load_lab_runtime_authority(env)


def test_lab_root_symlink_is_rejected_before_database_open(
    tmp_path: Path,
) -> None:
    env, binding_path, payload = _write_binding(tmp_path)
    real_evidence = Path(str(payload["evidenceDir"]))
    linked_evidence = tmp_path / "linked-evidence"
    linked_evidence.symlink_to(real_evidence, target_is_directory=True)
    payload["evidenceDir"] = str(linked_evidence)
    payload["supervisorLeasePath"] = str(linked_evidence / "supervisor-lease.json")
    raw = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode()
    binding_path.chmod(0o644)
    binding_path.write_bytes(raw)
    binding_path.chmod(0o444)
    env[LAB_BINDING_SHA_ENV] = hashlib.sha256(raw).hexdigest()
    env["YIYU_LAB_EVIDENCE_DIR"] = str(linked_evidence)
    with pytest.raises(LabAuthorityError, match="软链接"):
        load_lab_runtime_authority(env)


def test_symlink_binding_is_rejected(tmp_path: Path) -> None:
    env, binding_path, _ = _write_binding(tmp_path)
    symlink_path = tmp_path / "binding-link.json"
    symlink_path.symlink_to(binding_path)
    env[LAB_BINDING_ENV] = str(symlink_path)

    with pytest.raises(LabAuthorityError, match="不得为软链接"):
        load_lab_runtime_authority(env)


def test_binding_content_tampering_is_rejected(tmp_path: Path) -> None:
    env, binding_path, payload = _write_binding(tmp_path)
    original_sha256 = env[LAB_BINDING_SHA_ENV]
    binding_path.chmod(0o644)
    payload["issuedAt"] = "2026-07-22T00:00:01+08:00"
    binding_path.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    binding_path.chmod(0o444)
    env[LAB_BINDING_SHA_ENV] = original_sha256

    with pytest.raises(LabAuthorityError, match="外部权威指纹不一致"):
        load_lab_runtime_authority(env)


def test_binding_directory_mismatch_is_rejected(tmp_path: Path) -> None:
    env, _, _ = _write_binding(tmp_path)
    unexpected_dir = tmp_path / "unexpected-workbench"
    unexpected_dir.mkdir()
    env["YIYU_WORKBENCH_DATA_DIR"] = str(unexpected_dir.resolve())

    with pytest.raises(LabAuthorityError, match="物理数据目录不一致"):
        load_lab_runtime_authority(env)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda payload: payload.__setitem__("undeclaredField", True), "字段集合"),
        (lambda payload: payload.__setitem__("externalModelsEnabled", True), "禁止外部模型"),
        (
            lambda payload: payload.__setitem__(
                "lockedDomains",
                [item for item in REQUIRED_LOCKED_DOMAINS if item != "event_lines"],
            ),
            "没有锁定全部禁止业务域",
        ),
    ],
    ids=["extra-field", "external-model-enabled", "missing-locked-domain"],
)
def test_invalid_binding_contracts_fail_closed(
    tmp_path: Path,
    mutation,
    message: str,
) -> None:
    env, _, _ = _write_binding(tmp_path, payload_mutator=mutation)

    with pytest.raises(LabAuthorityError, match=message):
        load_lab_runtime_authority(env)


def test_two_runs_generate_distinct_namespaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_env, _, _ = _write_binding(
        tmp_path / "first",
        experiment_id="cycle004-run002",
    )
    second_env, _, _ = _write_binding(
        tmp_path / "second",
        experiment_id="cycle004-run003",
    )

    _install_env(monkeypatch, first_env)
    first_id = authority_id("doc")
    _install_env(monkeypatch, second_env)
    second_id = authority_id("doc")

    assert re.fullmatch(r"doc_cycle004_run002_12345678_[0-9a-f]{10}", first_id)
    assert re.fullmatch(r"doc_cycle004_run003_12345678_[0-9a-f]{10}", second_id)
    assert first_id != second_id


def test_fixture_gate_allows_only_listed_immutable_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _, payload = _write_binding(tmp_path)
    _install_env(monkeypatch, env)

    allowed = Path(str(payload["syntheticFixtureRoot"])) / "v1" / "synthetic-client-brief.txt"
    outside = tmp_path / "real-user-file.txt"
    outside.write_text("不得读取", encoding="utf-8")

    assert assert_lab_fixture_path_allowed(str(allowed)) == str(allowed.resolve())
    with pytest.raises(LabAuthorityError, match="根目录以外"):
        assert_lab_fixture_path_allowed(str(outside))

    client_id = authority_id("client")
    assert assert_lab_import_request_allowed(
        client_id=client_id,
        mode="file",
        paths=[str(allowed)],
    ) == [str(allowed.resolve())]
    with pytest.raises(LabAuthorityError, match="禁止目录扫描"):
        assert_lab_import_request_allowed(
            client_id=client_id,
            mode="folder",
            paths=[str(Path(str(payload["syntheticFixtureRoot"])))],
        )
    with pytest.raises(LabAuthorityError, match="不属于本次运行命名空间"):
        assert_lab_import_request_allowed(
            client_id="client_other_scope",
            mode="file",
            paths=[str(allowed)],
        )


def test_fixture_tampering_blocks_authority_before_database_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _, payload = _write_binding(tmp_path)
    fixture = Path(str(payload["syntheticFixtureRoot"])) / "v1" / "synthetic-client-brief.txt"
    fixture.write_text("内容已被替换", encoding="utf-8")
    _install_env(monkeypatch, env)

    with pytest.raises(LabAuthorityError, match="内容与签名清单不一致"):
        load_lab_runtime_authority()


def test_fixture_symlink_is_rejected_before_database_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _, payload = _write_binding(tmp_path)
    fixture = Path(str(payload["syntheticFixtureRoot"])) / "v1" / "synthetic-client-brief.txt"
    real_target = tmp_path / "outside-synthetic-target.txt"
    real_target.write_bytes(fixture.read_bytes())
    fixture.unlink()
    fixture.symlink_to(real_target)
    _install_env(monkeypatch, env)

    with pytest.raises(LabAuthorityError, match="不得为软链接"):
        load_lab_runtime_authority()


def test_duplicate_runtime_ports_are_rejected(tmp_path: Path) -> None:
    env, _, _ = _write_binding(
        tmp_path,
        payload_mutator=lambda payload: payload.__setitem__("cloudBackendPort", 47943),
    )

    with pytest.raises(LabAuthorityError, match="端口必须互不相同"):
        load_lab_runtime_authority(env)


def test_supervisor_lease_and_locked_domain_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _, payload = _write_binding(tmp_path)
    token = "lab-supervisor-token"
    payload["supervisorLeaseTokenSha256"] = hashlib.sha256(token.encode()).hexdigest()
    raw = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode()
    binding_path = Path(env[LAB_BINDING_ENV])
    binding_path.chmod(0o644)
    binding_path.write_bytes(raw)
    binding_path.chmod(0o444)
    env[LAB_BINDING_SHA_ENV] = hashlib.sha256(raw).hexdigest()
    lease_path = Path(str(payload["supervisorLeasePath"]))
    lease_path.write_text(json.dumps({
        "schemaVersion": 1,
        "token": token,
        "updatedAtMs": int(time.time() * 1000),
        "supervisorPid": os.getpid(),
    }), encoding="utf-8")
    _install_env(monkeypatch, env)

    assert_lab_supervisor_lease()
    with pytest.raises(LabAuthorityError, match="锁定业务域"):
        assert_lab_domain_write_allowed("tasks")
    with pytest.raises(LabAuthorityError, match="禁止外部大模型"):
        require_external_models_allowed()


def test_positive_route_gate_and_sqlite_floor_block_unapproved_domains(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _, _ = _write_binding(tmp_path)
    _install_env(monkeypatch, env)
    client_id = authority_id("client")
    document_id = authority_id("doc")

    assert_lab_route_mutation_allowed("POST", "/api/v1/imports")
    assert_lab_route_mutation_allowed(
        "POST", f"/api/v1/clients/{client_id}/workspace/chat"
    )
    assert_lab_route_mutation_allowed(
        "DELETE", f"/api/v1/clients/{client_id}/documents/{document_id}"
    )
    with pytest.raises(LabAuthorityError, match="只开放资料导入"):
        assert_lab_route_mutation_allowed("POST", "/api/v1/tasks")
    with pytest.raises(LabAuthorityError, match="只开放资料导入"):
        assert_lab_route_mutation_allowed("POST", "/api/v1/sandboxes")

    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE tasks(id TEXT); CREATE TABLE documents(id TEXT);"
    )
    assert install_lab_sqlite_write_authorizer(connection) is True
    assert lab_sqlite_schema_authorizer_receipt(connection) == {
        "schemaSealed": False,
        "schemaMutationActionsSeen": 0,
        "schemaMutationActionsAllowed": 0,
        "schemaMutationActionsDenied": 0,
    }
    connection.execute("INSERT INTO documents(id) VALUES('doc-ok')")
    with pytest.raises(sqlite3.DatabaseError):
        connection.execute("INSERT INTO tasks(id) VALUES('task-blocked')")
    read_token = enter_lab_http_request("GET")
    try:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("INSERT INTO documents(id) VALUES('hidden-get-write')")
    finally:
        exit_lab_http_request(read_token)


def test_sqlite_floor_blocks_schema_attachment_and_write_pragmas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _, _ = _write_binding(tmp_path)
    _install_env(monkeypatch, env)
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE documents(id TEXT)")
    assert install_lab_sqlite_write_authorizer(connection) is True

    # Trusted application bootstrap may finish its declared schema, but an HTTP
    # request cannot use that temporary window.
    connection.execute("CREATE TABLE bootstrap_only(id TEXT)")
    read_token = enter_lab_http_request("GET")
    try:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("CREATE TABLE hidden_get_schema_write(id TEXT)")
    finally:
        exit_lab_http_request(read_token)

    assert seal_lab_sqlite_schema_mutations(connection) is True
    sealed_before_opposition = lab_sqlite_schema_authorizer_receipt(connection)
    assert sealed_before_opposition["schemaSealed"] is True
    assert sealed_before_opposition["schemaMutationActionsSeen"] >= 1
    assert sealed_before_opposition["schemaMutationActionsAllowed"] == 1
    assert sealed_before_opposition["schemaMutationActionsDenied"] >= 0
    # Read-only pragmas remain observational, while every schema/attachment or
    # write-style pragma is irreversibly blocked after bootstrap is sealed.
    assert isinstance(connection.execute("PRAGMA user_version").fetchone()[0], int)
    for statement in (
        "CREATE TABLE hidden_schema_write(id TEXT)",
        "PRAGMA user_version=42",
        "PRAGMA optimize",
        f"ATTACH DATABASE '{tmp_path / 'attached.db'}' AS foreign_db",
    ):
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute(statement)

    read_token = enter_lab_http_request("GET")
    try:
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute("DROP TABLE documents")
    finally:
        exit_lab_http_request(read_token)
    final_receipt = lab_sqlite_schema_authorizer_receipt(connection)
    assert final_receipt["schemaMutationActionsSeen"] > sealed_before_opposition[
        "schemaMutationActionsSeen"
    ]
    assert final_receipt["schemaMutationActionsDenied"] > sealed_before_opposition[
        "schemaMutationActionsDenied"
    ]
    assert final_receipt["schemaMutationActionsAllowed"] == 1
    connection.close()


def test_staged_fixture_is_immutable_snapshot_of_verified_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _, payload = _write_binding(tmp_path)
    _install_env(monkeypatch, env)
    client_id = authority_id("client")
    source = Path(str(payload["syntheticFixtureRoot"])) / "v1" / "synthetic-client-brief.txt"
    expected = source.read_bytes()

    [staged_value] = stage_verified_lab_import_paths(
        client_id=client_id,
        mode="file",
        paths=[str(source)],
        stage_id="DOCQA-LC-S02-IMPORT-V1",
    )
    staged = Path(staged_value)
    source.write_text("源文件在固化之后发生变化", encoding="utf-8")

    assert staged.read_bytes() == expected
    assert staged.stat().st_mode & 0o222 == 0


@pytest.mark.parametrize(
    ("stage_id", "selected_roles"),
    [
        ("DOCQA-LC-S02-IMPORT-V1", ("v2",)),
        ("DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2", ("v1",)),
        ("DOCQA-LC-S02-IMPORT-V1", ("v1", "v2")),
        ("DOCQA-LC-S02-IMPORT-V1", ("v1", "v1")),
    ],
)
def test_stage_import_role_is_exact_and_rejections_create_no_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage_id: str,
    selected_roles: tuple[str, ...],
) -> None:
    env, _, payload = _write_binding(tmp_path)
    _install_env(monkeypatch, env)
    fixture_root = Path(str(payload["syntheticFixtureRoot"]))
    selected = [
        str(fixture_root / role / "synthetic-client-brief.txt")
        for role in selected_roles
    ]

    with pytest.raises(LabAuthorityError):
        stage_verified_lab_import_paths(
            client_id=authority_id("client"),
            mode="file",
            paths=selected,
            stage_id=stage_id,
        )

    assert not (
        Path(str(payload["workbenchDataDir"])) / "lab-authorized-staging"
    ).exists()


def test_stage_import_rejects_digest_drift_before_any_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _, payload = _write_binding(tmp_path)
    _install_env(monkeypatch, env)
    source = (
        Path(str(payload["syntheticFixtureRoot"]))
        / "v1"
        / "synthetic-client-brief.txt"
    )
    source.write_text("签名之后发生变化", encoding="utf-8")

    with pytest.raises(LabAuthorityError, match="内容与签名清单不一致"):
        stage_verified_lab_import_paths(
            client_id=authority_id("client"),
            mode="file",
            paths=[str(source)],
            stage_id="DOCQA-LC-S02-IMPORT-V1",
        )

    assert not (
        Path(str(payload["workbenchDataDir"])) / "lab-authorized-staging"
    ).exists()


def test_stage_import_rejects_symlink_before_any_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _, payload = _write_binding(tmp_path)
    _install_env(monkeypatch, env)
    source = (
        Path(str(payload["syntheticFixtureRoot"]))
        / "v1"
        / "synthetic-client-brief.txt"
    )
    target = tmp_path / "replacement.txt"
    target.write_bytes(source.read_bytes())
    source.unlink()
    source.symlink_to(target)

    with pytest.raises(LabAuthorityError, match="不得为软链接"):
        stage_verified_lab_import_paths(
            client_id=authority_id("client"),
            mode="file",
            paths=[str(source)],
            stage_id="DOCQA-LC-S02-IMPORT-V1",
        )

    assert not (
        Path(str(payload["workbenchDataDir"])) / "lab-authorized-staging"
    ).exists()


def test_lab_manifest_outside_fixture_root_is_rejected_before_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside_manifest = tmp_path / "outside-manifest.json"

    def move_manifest_outside(payload: dict[str, object]) -> None:
        original = Path(str(payload["syntheticFixtureManifestPath"]))
        raw = original.read_bytes()
        outside_manifest.write_bytes(raw)
        outside_manifest.chmod(0o444)
        payload["syntheticFixtureManifestPath"] = str(
            outside_manifest.resolve()
        )
        payload["syntheticFixtureManifestSha256"] = hashlib.sha256(
            raw
        ).hexdigest()

    env, _, payload = _write_binding(
        tmp_path,
        payload_mutator=move_manifest_outside,
    )
    _install_env(monkeypatch, env)

    with pytest.raises(LabAuthorityError, match="必须位于合成资料根目录内"):
        load_lab_runtime_authority()

    assert not (
        Path(str(payload["workbenchDataDir"])) / "lab-authorized-staging"
    ).exists()


def test_import_route_consumes_server_context_before_staging_or_db_write() -> None:
    main_source = (
        Path(__file__).parents[1] / "app" / "main.py"
    ).read_text(encoding="utf-8")
    route_start = main_source.index(
        '@app.post("/api/v1/imports", response_model=list[ImportRecord])'
    )
    route_end = main_source.index(
        '@app.get("/api/v1/clients/{client_id}/documents/{document_id}/reading-preview"',
        route_start,
    )
    route = main_source[route_start:route_end]

    consume_index = route.index("docqa_import_action_authority.consume(")
    stage_index = route.index("stage_verified_lab_import_paths(")
    schema_index = route.index("require_import_activation_attempt_schema(")
    assert consume_index < stage_index < schema_index


def test_future_or_unrelated_supervisor_lease_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _, payload = _write_binding(tmp_path)
    token = "lab-supervisor-token"
    payload["supervisorLeaseTokenSha256"] = hashlib.sha256(token.encode()).hexdigest()
    raw = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode()
    binding_path = Path(env[LAB_BINDING_ENV])
    binding_path.chmod(0o644)
    binding_path.write_bytes(raw)
    binding_path.chmod(0o444)
    env[LAB_BINDING_SHA_ENV] = hashlib.sha256(raw).hexdigest()
    lease_path = Path(str(payload["supervisorLeasePath"]))
    _install_env(monkeypatch, env)

    lease_path.write_text(json.dumps({
        "schemaVersion": 1,
        "token": token,
        "updatedAtMs": int((time.time() + 60) * 1000),
        "supervisorPid": os.getpid(),
    }), encoding="utf-8")
    with pytest.raises(LabAuthorityError, match="来自未来"):
        assert_lab_supervisor_lease()

    lease_path.write_text(json.dumps({
        "schemaVersion": 1,
        "token": token,
        "updatedAtMs": int(time.time() * 1000),
        "supervisorPid": 999_999_999,
    }), encoding="utf-8")
    with pytest.raises(LabAuthorityError, match="不是当前后端的存活祖先进程"):
        assert_lab_supervisor_lease()


def test_clean_lab_startup_seeds_only_verified_synthetic_identity(
    tmp_path: Path,
) -> None:
    env, _, payload = _write_binding(
        tmp_path,
        experiment_id="cycle004-run004",
    )
    template_receipt = build_schema_only_database_template(
        tmp_path / "schema-template"
    )
    fixture_root = Path(str(payload["syntheticFixtureRoot"]))
    fixture_database_dir = fixture_root / "database"
    shutil.copytree(
        Path(template_receipt["databasePath"]).parent,
        fixture_database_dir,
        copy_function=shutil.copyfile,
    )
    fixture_database_path = fixture_root / TEMPLATE_DATABASE_RELATIVE_PATH
    fixture_identity_path = fixture_root / TEMPLATE_IDENTITY_RELATIVE_PATH
    fixture_database_path.chmod(0o444)
    fixture_identity_path.chmod(0o444)
    fixture_manifest_path = Path(str(payload["syntheticFixtureManifestPath"]))
    fixture_manifest_path.chmod(0o644)
    fixture_manifest = json.loads(fixture_manifest_path.read_text(encoding="utf-8"))
    for relative_path, target in (
        (TEMPLATE_DATABASE_RELATIVE_PATH, fixture_database_path),
        (TEMPLATE_IDENTITY_RELATIVE_PATH, fixture_identity_path),
    ):
        raw_fixture = target.read_bytes()
        fixture_manifest["files"].append(
            {
                "relativePath": relative_path,
                "sha256": hashlib.sha256(raw_fixture).hexdigest(),
                "size": len(raw_fixture),
            }
        )
    fixture_manifest_raw = (
        json.dumps(fixture_manifest, ensure_ascii=False, sort_keys=True) + "\n"
    ).encode("utf-8")
    fixture_manifest_path.write_bytes(fixture_manifest_raw)
    fixture_manifest_path.chmod(0o444)
    payload["syntheticFixtureManifestSha256"] = hashlib.sha256(
        fixture_manifest_raw
    ).hexdigest()
    workbench_database_path = Path(str(payload["workbenchDataDir"])) / "app.db"
    shutil.copyfile(fixture_database_path, workbench_database_path)
    workbench_database_path.chmod(0o600)
    env.update(
        {
            "YIYU_LAB_DATABASE_TEMPLATE_SHA256": hashlib.sha256(
                fixture_database_path.read_bytes()
            ).hexdigest(),
            "YIYU_LAB_DATABASE_TEMPLATE_SIZE": str(
                fixture_database_path.stat().st_size
            ),
            "YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_PATH": str(
                fixture_identity_path.resolve()
            ),
            "YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_SHA256": hashlib.sha256(
                fixture_identity_path.read_bytes()
            ).hexdigest(),
        }
    )
    token = "clean-start-supervisor-token"
    payload["supervisorLeaseTokenSha256"] = hashlib.sha256(token.encode()).hexdigest()
    raw = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode()
    binding_path = Path(env[LAB_BINDING_ENV])
    binding_path.chmod(0o644)
    binding_path.write_bytes(raw)
    binding_path.chmod(0o444)
    env[LAB_BINDING_SHA_ENV] = hashlib.sha256(raw).hexdigest()
    lease_path = Path(str(payload["supervisorLeasePath"]))
    lease_path.write_text(json.dumps({
        "schemaVersion": 1,
        "token": token,
        "updatedAtMs": int(time.time() * 1000),
        "supervisorPid": os.getpid(),
    }), encoding="utf-8")
    child_env = os.environ.copy()
    child_env.update(env)
    child_env.update({
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "YIYU_BACKEND_RUNTIME_MODE": "dev",
        "YIYU_BACKEND_URL": "http://127.0.0.1:47943",
        "YIYU_LAB_BACKEND_PROOF_STDIN": "1",
        "YIYU_LAB_BACKEND_SPAWN_GENERATION_ID": "12345678-aaaa-bbbb-cccc-123456789abc",
        "YIYU_SECRET_STORE_NAMESPACE": "cycle004-run002-clean-start",
    })
    challenge = "d" * 64
    proof_secret = "e" * 64
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json; import app.main; "
                "from fastapi.testclient import TestClient; "
                "c=TestClient(app.main.app); "
                f"r=c.get('/api/v1/system/health', headers={{'X-Yiyu-Lab-Challenge':'{challenge}'}}); "
                "d=c.get('/api/v1/lab/database-startup-schema-receipt'); "
                "print('LAB_HEALTH='+json.dumps(r.json(), sort_keys=True)); "
                "print('LAB_DATABASE_STARTUP='+json.dumps(d.json(), sort_keys=True))"
            ),
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=child_env,
        capture_output=True,
        input=f"{proof_secret}\n",
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    health_line = next(
        line for line in result.stdout.splitlines() if line.startswith("LAB_HEALTH=")
    )
    health = json.loads(health_line.removeprefix("LAB_HEALTH="))
    database_startup_line = next(
        line
        for line in result.stdout.splitlines()
        if line.startswith("LAB_DATABASE_STARTUP=")
    )
    database_startup = json.loads(
        database_startup_line.removeprefix("LAB_DATABASE_STARTUP=")
    )
    assert health["labProofChallenge"] == challenge
    assert health["labSpawnGenerationId"] == "12345678-aaaa-bbbb-cccc-123456789abc"
    assert health["labBackendPort"] == 47943
    assert re.fullmatch(r"[0-9a-f]{64}", health["labProcessProof"])
    proof_message = "\n".join((
        "yiyu.lab-backend-proof.v1",
        challenge,
        health["labExperimentId"],
        health["labRunNamespace"],
        health["labRuntimeRunId"],
        health["labRuntimeBindingSha256"],
        health["labSpawnGenerationId"],
        str(health["labServerPid"]),
        str(health["labBackendPort"]),
        health["dataDir"],
        str(health["backendSchemaVersion"]),
        health["labFeatureSetSha256"],
    ))
    assert health["labProcessProof"] == hmac.new(
        bytes.fromhex(proof_secret),
        proof_message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert database_startup["kind"] == (
        "yiyu.run004-database-startup-schema-receipt.v1"
    )
    assert database_startup["experimentId"] == "cycle004-run004"
    assert database_startup["templateSchemaDigest"] == database_startup[
        "runtimeSchemaDigest"
    ]
    assert database_startup["schemaAuthorizer"] == {
        "schemaSealed": True,
        "schemaMutationActionsSeen": 0,
        "schemaMutationActionsAllowed": 0,
        "schemaMutationActionsDenied": 0,
    }
    assert database_startup["runtimeOpenedVerifyOnly"] is True
    assert database_startup["migrationBackupCreated"] is False
    assert (
        Path(str(payload["evidenceDir"]))
        / "lab-database-startup-schema-receipt.json"
    ).stat().st_mode & 0o222 == 0

    db_path = Path(str(payload["workbenchDataDir"])) / "app.db"
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    namespace = "cycle004_run004_12345678"
    try:
        sandboxes = connection.execute(
            "SELECT id, organization_id, local_identity_id, cloud_api_url FROM sandboxes"
        ).fetchall()
        operators = connection.execute("SELECT id, name FROM operators").fetchall()
        clients = connection.execute(
            "SELECT id, sandbox_id, type FROM clients"
        ).fetchall()
        assert [dict(row) for row in sandboxes] == [{
            "id": f"sbx_{namespace}_workbench",
            "organization_id": f"org_{namespace}_authority",
            "local_identity_id": f"person_{namespace}_operator",
            "cloud_api_url": "",
        }]
        assert [dict(row) for row in operators] == [{
            "id": f"person_{namespace}_operator",
            "name": "合成测试角色甲",
        }]
        assert [dict(row) for row in clients] == [{
            "id": f"client_{namespace}_fixture",
            "sandbox_id": f"sbx_{namespace}_workbench",
            "type": "synthetic",
        }]
        for table in ("tasks", "task_lists", "task_tags", "task_settings", "event_lines"):
            count = connection.execute(f"SELECT COUNT(1) FROM {table}").fetchone()[0]
            assert count == 0
        ai_settings = dict(connection.execute(
            "SELECT key, value FROM settings WHERE key IN "
            "('ai_provider', 'ai_base_url', 'ai_model')"
        ).fetchall())
        assert ai_settings == {
            "ai_provider": "mock",
            "ai_base_url": "",
            "ai_model": "mock",
        }
    finally:
        connection.close()
