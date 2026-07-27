from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.services.certified_corpus_import import (
    CERTIFIED_CORPUS_LAB_MODE_ENV,
    CertifiedCorpusError,
    LOCAL_UNASSIGNED_ORGANIZATION,
    bind_certified_corpus_receipt,
    certified_import_claim_exists,
    certified_staging_root,
    rollback_certified_import,
    run_certified_staged_extractor,
    stage_certified_corpus,
    validate_certified_corpus_import,
    verify_certified_worker_authority,
    verify_staged_files,
)


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _manifest(tmp_path: Path) -> tuple[Path, Path, str]:
    from docx import Document
    from openpyxl import Workbook

    root = tmp_path / "示例仁慈"
    (root / "战略").mkdir(parents=True)
    document_path = root / "计划.docx"
    document = Document()
    document.add_heading("示例仁慈计划", level=1)
    document.add_paragraph("未来九十天内容资产增长计划。")
    document.save(document_path)
    workbook_path = root / "战略/复盘.xlsx"
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(["周期", "结论"])
    worksheet.append(["本周", "继续验证事实与判断"])
    workbook.save(workbook_path)
    files = []
    for relative in ("计划.docx", "战略/复盘.xlsx"):
        path = root / relative
        payload = path.read_bytes()
        files.append(
            {
                "relative_path": relative,
                "extension": path.suffix.removeprefix("."),
                "byte_size": len(payload),
                "sha256": _sha256(payload),
            }
        )
    files.sort(key=lambda item: str(item["relative_path"]))
    canonical = "".join(
        f"{item['relative_path']}\0{item['byte_size']}\0{item['sha256']}\n"
        for item in files
    ).encode()
    manifest = {
        "schema_version": "yiyu-certified-frontend-corpus/v1",
        "created_at": "2026-07-21T00:00:00+00:00",
        "source_root": str(root.resolve()),
        "safety": {
            "read_only_scan": True,
            "symlinks_allowed": False,
            "allowed_extensions": ["docx", "xlsx"],
        },
        "expected_file_count": 2,
        "actual_file_count": 2,
        "extension_counts": {"docx": 1, "xlsx": 1},
        "total_bytes": sum(int(item["byte_size"]) for item in files),
        "corpus_sha256": _sha256(canonical),
        "excluded_files": [],
        "files": files,
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return root, manifest_path, _sha256(manifest_path.read_bytes())


def _env(
    manifest_path: Path,
    digest: str,
    *,
    client_id: str = "client_certified",
    sandbox_id: str = "sbx_local_default",
) -> dict[str, str]:
    return {
        CERTIFIED_CORPUS_LAB_MODE_ENV: "1",
        "YIYU_CERTIFIED_CORPUS_MANIFEST": str(manifest_path),
        "YIYU_CERTIFIED_CORPUS_MANIFEST_SHA256": digest,
        "YIYU_CERTIFIED_CORPUS_CLIENT_ID": client_id,
        "YIYU_CERTIFIED_CORPUS_SANDBOX_ID": sandbox_id,
        "YIYU_CERTIFIED_CORPUS_ORGANIZATION_ID": LOCAL_UNASSIGNED_ORGANIZATION,
    }


def _rewrite_manifest(manifest_path: Path, mutate) -> str:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    mutate(manifest)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return _sha256(manifest_path.read_bytes())


def _validate(
    *,
    mode: str,
    paths: list[str],
    environ: dict[str, str],
    client_id: str = "client_certified",
):
    return validate_certified_corpus_import(
        mode=mode,
        paths=paths,
        client_id=client_id,
        sandbox_id="sbx_local_default",
        organization_id="",
        workspace_kind="local",
        environ=environ,
    )


def _stage(tmp_path: Path, receipt, *, import_id: str = "imp_certified"):
    data_dir = tmp_path / "runtime-data"
    data_dir.mkdir(exist_ok=True)
    staged = stage_certified_corpus(
        receipt,
        data_dir=data_dir,
        client_id="client_certified",
        import_id=import_id,
    )
    return staged, certified_staging_root(data_dir, "client_certified", import_id)


def test_guard_is_inert_for_ordinary_imports() -> None:
    assert validate_certified_corpus_import(
        mode="file", paths=["/ordinary/file.docx"], environ={}
    ) is None


def test_exact_frontend_folder_receives_frozen_receipt(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    receipt = _validate(
        mode="folder", paths=[str(root)], environ=_env(manifest_path, digest)
    )
    assert receipt is not None
    assert receipt.file_count == 2
    assert receipt.manifest_sha256 == digest
    assert receipt.source_root == str(root.resolve())


@pytest.mark.parametrize(
    ("mode", "paths", "env_patch", "code"),
    [
        ("folder", None, {CERTIFIED_CORPUS_LAB_MODE_ENV: "0"}, "lab_mode_required"),
        ("file", None, {}, "folder_import_required"),
        ("folder", ["wrong"], {}, "corpus_root_symlink_or_missing"),
        ("folder", None, {"YIYU_CERTIFIED_CORPUS_MANIFEST_SHA256": ""}, "manifest_digest_required"),
    ],
)
def test_guard_fails_closed_on_wrong_lab_request(
    tmp_path: Path,
    mode: str,
    paths: list[str] | None,
    env_patch: dict[str, str],
    code: str,
) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    env = _env(manifest_path, digest)
    env.update(env_patch)
    selected_paths = paths if paths is not None else [str(root)]
    with pytest.raises(CertifiedCorpusError) as error:
        _validate(mode=mode, paths=selected_paths, environ=env)
    assert error.value.code == code


def test_signed_t1_lab_switch_cannot_enable_certified_folder_mode(tmp_path: Path) -> None:
    """The two laboratory contracts must never be interchangeable.

    A signed T1 runtime uses a stronger supervisor/nonce contract and must not
    accidentally authorize the older frozen-folder corpus path.
    """

    root, manifest_path, digest = _manifest(tmp_path)
    env = _env(manifest_path, digest)
    env.pop(CERTIFIED_CORPUS_LAB_MODE_ENV)
    env["YIYU_LAB_MODE"] = "1"
    with pytest.raises(CertifiedCorpusError) as error:
        _validate(mode="folder", paths=[str(root)], environ=env)
    assert error.value.code == "lab_mode_required"


def test_manifest_tamper_is_rejected(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    manifest_path.write_text(manifest_path.read_text() + " ", encoding="utf-8")
    with pytest.raises(CertifiedCorpusError) as error:
        _validate(
            mode="folder", paths=[str(root)], environ=_env(manifest_path, digest)
        )
    assert error.value.code == "manifest_digest_mismatch"


def test_corpus_content_drift_is_rejected(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    (root / "计划.docx").write_bytes(b"changed-after-freeze")
    with pytest.raises(CertifiedCorpusError) as error:
        _validate(
            mode="folder", paths=[str(root)], environ=_env(manifest_path, digest)
        )
    assert error.value.code == "corpus_files_mismatch"


def test_symlink_inside_corpus_is_rejected(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    (root / "shadow.docx").symlink_to(root / "计划.docx")
    with pytest.raises(CertifiedCorpusError) as error:
        _validate(
            mode="folder", paths=[str(root)], environ=_env(manifest_path, digest)
        )
    assert error.value.code == "corpus_symlink"


def test_symlink_selected_as_corpus_root_is_rejected(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    alias = tmp_path / "示例仁慈别名"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(CertifiedCorpusError) as error:
        _validate(
            mode="folder", paths=[str(alias)], environ=_env(manifest_path, digest)
        )
    assert error.value.code == "corpus_root_symlink_or_missing"


def test_symlink_in_ancestor_of_corpus_root_is_rejected(tmp_path: Path) -> None:
    real_parent = tmp_path / "real"
    root, manifest_path, _ = _manifest(real_parent)
    alias_parent = tmp_path / "alias"
    alias_parent.symlink_to(real_parent, target_is_directory=True)
    aliased_root = alias_parent / root.name
    digest = _rewrite_manifest(
        manifest_path,
        lambda manifest: manifest.__setitem__("source_root", str(aliased_root.absolute())),
    )
    with pytest.raises(CertifiedCorpusError) as error:
        _validate(
            mode="folder",
            paths=[str(aliased_root)],
            environ=_env(manifest_path, digest),
        )
    assert error.value.code == "corpus_root_symlink_or_missing"


def test_numeric_string_file_size_is_rejected(tmp_path: Path) -> None:
    root, manifest_path, _ = _manifest(tmp_path)
    digest = _rewrite_manifest(
        manifest_path,
        lambda manifest: manifest["files"][0].__setitem__(
            "byte_size", str(manifest["files"][0]["byte_size"])
        ),
    )
    with pytest.raises(CertifiedCorpusError) as error:
        _validate(mode="folder", paths=[str(root)], environ=_env(manifest_path, digest))
    assert error.value.code == "manifest_file_shape"


def test_office_temporary_file_is_ignored_consistently(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    (root / "~$计划.docx").write_bytes(b"temporary-office-lock")
    receipt = _validate(
        mode="folder", paths=[str(root)], environ=_env(manifest_path, digest)
    )
    assert receipt is not None
    staged, staging_root = _stage(tmp_path, receipt)
    assert {item.relative_path for item in staged} == {"计划.docx", "战略/复盘.xlsx"}
    assert not (staging_root / "~$计划.docx").exists()


def test_full_staging_verification_rejects_unlisted_file(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    receipt = _validate(
        mode="folder", paths=[str(root)], environ=_env(manifest_path, digest)
    )
    assert receipt is not None
    staged, staging_root = _stage(tmp_path, receipt)
    (staging_root / "extra.docx").write_bytes(b"not-in-manifest")
    with pytest.raises(CertifiedCorpusError) as error:
        verify_staged_files(receipt, staged, full=True)
    assert error.value.code == "certified_staging_set_mismatch"


def test_parser_uses_private_copy_and_final_gate_detects_stage_swap(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    receipt = _validate(
        mode="folder", paths=[str(root)], environ=_env(manifest_path, digest)
    )
    assert receipt is not None
    staged, staging_root = _stage(tmp_path, receipt, import_id="imp_private_parse")
    bound = bind_certified_corpus_receipt(
        receipt,
        client_id="client_certified",
        sandbox_id="sbx_local_default",
        organization_id="",
        workspace_kind="local",
        import_id="imp_private_parse",
        staging_root=staging_root,
        staged_files=staged,
    )
    selected = staged[0]
    original = Path(selected.staged_path).read_bytes()

    def replace_stage_while_parsing(private_path: Path) -> bytes:
        assert private_path != Path(selected.staged_path)
        assert private_path.read_bytes() == original
        Path(selected.staged_path).write_bytes(b"attacker-replaced-staged-path")
        return private_path.read_bytes()

    extracted, extracted_hash = run_certified_staged_extractor(
        bound,
        staged_path=selected.staged_path,
        extractor=replace_stage_while_parsing,
    )

    assert extracted == original
    assert extracted_hash == selected.sha256
    with pytest.raises(CertifiedCorpusError) as error:
        verify_staged_files(receipt, staged, full=True)
    assert error.value.code == "certified_staging_set_mismatch"


def test_source_deletion_between_validation_and_staging_fails_closed(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    receipt = _validate(
        mode="folder", paths=[str(root)], environ=_env(manifest_path, digest)
    )
    assert receipt is not None
    (root / "计划.docx").unlink()
    data_dir = tmp_path / "runtime-data"
    data_dir.mkdir()
    staging_root = certified_staging_root(data_dir, "client_certified", "imp_deleted")
    with pytest.raises(CertifiedCorpusError) as error:
        stage_certified_corpus(
            receipt,
            data_dir=data_dir,
            client_id="client_certified",
            import_id="imp_deleted",
        )
    assert error.value.code == "certified_corpus_changed_during_staging"
    assert not staging_root.exists()


def test_source_symlink_swap_between_validation_and_staging_fails_closed(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    receipt = _validate(
        mode="folder", paths=[str(root)], environ=_env(manifest_path, digest)
    )
    assert receipt is not None
    source = root / "计划.docx"
    backup = root / "计划.backup"
    source.replace(backup)
    source.symlink_to(backup)
    data_dir = tmp_path / "runtime-data"
    data_dir.mkdir()
    staging_root = certified_staging_root(data_dir, "client_certified", "imp_symlink")
    with pytest.raises(CertifiedCorpusError) as error:
        stage_certified_corpus(
            receipt,
            data_dir=data_dir,
            client_id="client_certified",
            import_id="imp_symlink",
        )
    assert error.value.code == "certified_corpus_changed_during_staging"
    assert not staging_root.exists()


def test_staging_ancestor_symlink_is_rejected_without_touching_target(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    receipt = _validate(
        mode="folder", paths=[str(root)], environ=_env(manifest_path, digest)
    )
    assert receipt is not None
    data_dir = tmp_path / "runtime-data"
    data_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("do-not-touch", encoding="utf-8")
    (data_dir / "clients").symlink_to(outside, target_is_directory=True)

    with pytest.raises(CertifiedCorpusError) as error:
        stage_certified_corpus(
            receipt,
            data_dir=data_dir,
            client_id="client_certified",
            import_id="imp_symlink_parent",
        )

    assert error.value.code in {
        "certified_staging_ancestor_unsafe",
        "certified_staging_cleanup_unsafe",
    }
    assert sentinel.read_text(encoding="utf-8") == "do-not-touch"
    assert sorted(path.name for path in outside.iterdir()) == ["keep.txt"]


def test_unsafe_scope_component_cannot_escape_private_staging(tmp_path: Path) -> None:
    root, manifest_path, digest = _manifest(tmp_path)
    receipt = _validate(
        mode="folder", paths=[str(root)], environ=_env(manifest_path, digest)
    )
    assert receipt is not None
    data_dir = tmp_path / "runtime-data"
    data_dir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("unchanged", encoding="utf-8")

    with pytest.raises(CertifiedCorpusError) as error:
        stage_certified_corpus(
            receipt,
            data_dir=data_dir,
            client_id="../outside",
            import_id="imp_safe",
        )

    assert error.value.code == "certified_unsafe_scope_component"
    assert outside.read_text(encoding="utf-8") == "unchanged"


def test_http_guard_rejects_before_import_state_or_staged_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_workspace_chat_legacy_value_recovery import (
        _create_client,
        _make_client,
    )

    root, manifest_path, digest = _manifest(tmp_path)
    client = _make_client(tmp_path / "runtime")
    client_id = _create_client(client, "认证语料前置拒绝")
    db = client.app.state.app_state.db
    for key, value in _env(manifest_path, digest, client_id=client_id).items():
        monkeypatch.setenv(key, value)
    (root / "计划.docx").write_bytes(b"changed-before-frontend-import")

    before_imports = int(db.scalar("SELECT COUNT(1) FROM imports") or 0)
    response = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "folder", "paths": [str(root)]},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "corpus_files_mismatch"
    assert int(db.scalar("SELECT COUNT(1) FROM imports") or 0) == before_imports
    assert int(db.scalar("SELECT COUNT(1) FROM source_tree_snapshots") or 0) == 0
    staged_root = client.app.state.app_state.data_dir / "clients" / client_id / "_imports"
    assert not staged_root.exists()


def test_http_import_persists_certified_receipt_and_job_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_workspace_chat_legacy_value_recovery import (
        _create_client,
        _make_client,
    )

    root, manifest_path, digest = _manifest(tmp_path)
    client = _make_client(tmp_path / "runtime")
    client_id = _create_client(client, "认证语料回执绑定")
    for key, value in _env(manifest_path, digest, client_id=client_id).items():
        monkeypatch.setenv(key, value)

    response = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "folder", "paths": [str(root)]},
    )

    assert response.status_code == 200, response.text
    imported = response.json()[0]
    assert imported["queuedCount"] == 2
    db = client.app.state.app_state.db
    snapshot = db.fetchone(
        "SELECT tree_json FROM source_tree_snapshots WHERE import_id = ?",
        (imported["id"],),
    )
    assert snapshot is not None
    receipt = json.loads(str(snapshot["tree_json"]))["certifiedCorpusReceipt"]
    assert receipt["manifestSha256"] == digest
    assert receipt["fileCount"] == 2
    job = db.fetchone("SELECT payload_json FROM knowledge_jobs WHERE id = ?", (imported["jobId"],))
    assert job is not None
    job_receipt = json.loads(str(job["payload_json"]))["certifiedCorpusReceipt"]
    assert job_receipt["corpusSha256"] == receipt["corpusSha256"]


def test_http_guard_rejects_wrong_client_before_any_import_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_workspace_chat_legacy_value_recovery import _create_client, _make_client

    root, manifest_path, digest = _manifest(tmp_path)
    client = _make_client(tmp_path / "runtime")
    client_id = _create_client(client, "认证客户范围拒绝")
    for key, value in _env(manifest_path, digest, client_id="client_not_selected").items():
        monkeypatch.setenv(key, value)
    db = client.app.state.app_state.db
    before_imports = int(db.scalar("SELECT COUNT(1) FROM imports") or 0)
    response = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "folder", "paths": [str(root)]},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "certified_scope_mismatch"
    assert int(db.scalar("SELECT COUNT(1) FROM imports") or 0) == before_imports
    staged_root = client.app.state.app_state.data_dir / "clients" / client_id / "_imports"
    assert not staged_root.exists()


def _create_certified_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from tests.test_workspace_chat_legacy_value_recovery import _create_client, _make_client

    root, manifest_path, digest = _manifest(tmp_path)
    client = _make_client(tmp_path / "runtime")
    client_id = _create_client(client, "认证执行回执")
    env = _env(manifest_path, digest, client_id=client_id)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    response = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "folder", "paths": [str(root)]},
    )
    assert response.status_code == 200, response.text
    imported = response.json()[0]
    db = client.app.state.app_state.db
    job = db.fetchone(
        "SELECT payload_json FROM knowledge_jobs WHERE id = ?", (imported["jobId"],)
    )
    assert job is not None
    payload = json.loads(str(job["payload_json"]))
    return client, client_id, imported, payload, env


def _verify_job(client, client_id: str, imported: dict, payload: dict, env: dict[str, str]):
    return verify_certified_worker_authority(
        client.app.state.app_state.db,
        job_id=imported["jobId"],
        client_id=client_id,
        sandbox_id="sbx_local_default",
        organization_id="",
        workspace_kind="local",
        import_id=imported["id"],
        payload=payload,
        data_dir=client.app.state.app_state.data_dir,
        environ=env,
    )


def test_worker_rejects_missing_certified_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, client_id, imported, payload, env = _create_certified_job(tmp_path, monkeypatch)
    assert _verify_job(client, client_id, imported, payload, env) is not None
    payload.pop("certifiedCorpusReceipt")
    db = client.app.state.app_state.db
    db.execute(
        "UPDATE knowledge_jobs SET payload_json=? WHERE id=?",
        (json.dumps(payload, ensure_ascii=False), imported["jobId"]),
    )
    snapshot = db.fetchone(
        "SELECT tree_json FROM source_tree_snapshots WHERE import_id=?", (imported["id"],)
    )
    assert snapshot is not None
    snapshot_tree = json.loads(str(snapshot["tree_json"]))
    snapshot_tree.pop("certifiedCorpusReceipt")
    snapshot_tree.pop("certifiedSchemaVersion")
    # The independent authority row must stop a certified job from turning
    # into an ordinary one even after every mutable JSON marker is removed.
    db.execute(
        "UPDATE source_tree_snapshots SET tree_json=? WHERE import_id=?",
        (json.dumps(snapshot_tree, ensure_ascii=False), imported["id"]),
    )
    assert certified_import_claim_exists(
        db,
        import_id=imported["id"],
        job_id=imported["jobId"],
        payload=payload,
    )
    with pytest.raises(CertifiedCorpusError) as error:
        _verify_job(client, client_id, imported, payload, env)
    assert error.value.code == "certified_receipt_missing"


def test_worker_rejects_tampered_certified_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, client_id, imported, payload, env = _create_certified_job(tmp_path, monkeypatch)
    payload["certifiedCorpusReceipt"]["totalBytes"] += 1
    client.app.state.app_state.db.execute(
        "UPDATE knowledge_jobs SET payload_json=? WHERE id=?",
        (json.dumps(payload, ensure_ascii=False), imported["jobId"]),
    )
    with pytest.raises(CertifiedCorpusError) as error:
        _verify_job(client, client_id, imported, payload, env)
    assert error.value.code == "certified_receipt_tampered"


def test_worker_final_gate_rejects_staged_byte_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, client_id, imported, payload, env = _create_certified_job(tmp_path, monkeypatch)
    staged_path = str(payload["documents"][0]["sourcePath"])
    Path(staged_path).write_bytes(b"tampered-after-worker-start")
    with pytest.raises(CertifiedCorpusError) as error:
        verify_certified_worker_authority(
            client.app.state.app_state.db,
            job_id=imported["jobId"],
            client_id=client_id,
            sandbox_id="sbx_local_default",
            organization_id="",
            workspace_kind="local",
            import_id=imported["id"],
            payload=payload,
            data_dir=client.app.state.app_state.data_dir,
            current_staged_path=staged_path,
            environ=env,
        )
    assert error.value.code == "certified_staged_file_changed"


def test_build_excerpt_failure_rolls_back_database_and_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    from tests.test_workspace_chat_legacy_value_recovery import (
        _create_client,
        _make_client,
    )

    root, manifest_path, digest = _manifest(tmp_path)
    client = _make_client(tmp_path / "runtime")
    client_id = _create_client(client, "认证快照失败不留半成品")
    for key, value in _env(manifest_path, digest, client_id=client_id).items():
        monkeypatch.setenv(key, value)
    main_module = importlib.import_module("app.main")
    def fail_excerpt(_path: Path) -> str:
        raise RuntimeError("forced_excerpt_failure")

    monkeypatch.setattr(main_module, "build_excerpt", fail_excerpt)
    db = client.app.state.app_state.db
    response = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "folder", "paths": [str(root)]},
    )
    assert response.status_code == 500
    assert int(db.scalar("SELECT COUNT(1) FROM imports") or 0) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM source_tree_snapshots") or 0) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM documents") or 0) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM knowledge_jobs") or 0) == 0
    staged_root = client.app.state.app_state.data_dir / "clients" / client_id / "_imports"
    assert not list(staged_root.rglob("*")) if staged_root.exists() else True


def test_database_failure_rolls_back_import_snapshot_documents_job_and_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.import_activation_attempts as attempts
    from tests.test_workspace_chat_legacy_value_recovery import _create_client, _make_client

    root, manifest_path, digest = _manifest(tmp_path)
    client = _make_client(tmp_path / "runtime")
    client_id = _create_client(client, "认证事务失败不留半成品")
    for key, value in _env(manifest_path, digest, client_id=client_id).items():
        monkeypatch.setenv(key, value)

    def fail_ownership(*_args, **_kwargs) -> None:
        raise RuntimeError("forced_ownership_failure")

    monkeypatch.setattr(attempts, "register_import_document_ownership", fail_ownership)
    db = client.app.state.app_state.db
    response = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "folder", "paths": [str(root)]},
    )
    assert response.status_code == 500
    assert int(db.scalar("SELECT COUNT(1) FROM imports") or 0) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM source_tree_snapshots") or 0) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM documents") or 0) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM knowledge_jobs") or 0) == 0
    staged_root = client.app.state.app_state.data_dir / "clients" / client_id / "_imports"
    assert not list(staged_root.rglob("*")) if staged_root.exists() else True


def test_certified_whole_batch_rollback_removes_every_intake_residual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, client_id, imported, payload, _env_value = _create_certified_job(
        tmp_path, monkeypatch
    )
    db = client.app.state.app_state.db
    document_ids = tuple(str(item["documentId"]) for item in payload["documents"])
    stage_root = Path(str(payload["certifiedCorpusReceipt"]["stageRoot"]))
    assert stage_root.exists()

    rollback_certified_import(
        db,
        import_id=imported["id"],
        job_id=imported["jobId"],
        client_id=client_id,
        sandbox_id="sbx_local_default",
        organization_id="",
        actor_id="test:certified-rollback",
        payload=payload,
        data_dir=client.app.state.app_state.data_dir,
        reason="forced_worker_start_failure",
    )

    placeholders = ",".join("?" for _ in document_ids)
    assert int(db.scalar("SELECT COUNT(1) FROM imports WHERE id=?", (imported["id"],)) or 0) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM knowledge_jobs WHERE id=?", (imported["jobId"],)) or 0) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM source_tree_snapshots WHERE import_id=?", (imported["id"],)) or 0) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM certified_import_authority WHERE import_id=?", (imported["id"],)) or 0) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM import_document_ownership WHERE import_id=?", (imported["id"],)) or 0) == 0
    assert int(db.scalar("SELECT COUNT(1) FROM import_activation_attempts WHERE import_id=?", (imported["id"],)) or 0) == 0
    assert int(db.scalar(f"SELECT COUNT(1) FROM documents WHERE id IN ({placeholders})", document_ids) or 0) == 0
    assert not stage_root.exists()
    recovery = db.fetchone(
        "SELECT state, completed_at FROM certified_import_recovery WHERE import_id=?",
        (imported["id"],),
    )
    assert recovery is not None
    assert str(recovery["state"]) == "completed"
    assert str(recovery["completed_at"] or "")

    # A lost HTTP response must not turn the caller's identical retry into a
    # false scope error after the mutable import/job rows have been removed.
    rollback_certified_import(
        db,
        import_id=imported["id"],
        job_id=imported["jobId"],
        client_id=client_id,
        sandbox_id="sbx_local_default",
        organization_id="",
        actor_id="test:certified-rollback-retry",
        payload=payload,
        data_dir=client.app.state.app_state.data_dir,
        reason="lost_first_response",
    )
    retried = db.fetchone(
        "SELECT state, completed_at FROM certified_import_recovery WHERE import_id=?",
        (imported["id"],),
    )
    assert retried is not None
    assert str(retried["state"] or "") == "completed"
    assert str(retried["completed_at"] or "") == str(recovery["completed_at"] or "")


def test_certified_rollback_fails_closed_when_started_publication_has_no_file_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, client_id, imported, payload, _env_value = _create_certified_job(
        tmp_path, monkeypatch
    )
    db = client.app.state.app_state.db
    document_id = str(payload["documents"][0]["documentId"])
    now = "2026-07-21T00:00:00+00:00"
    db.execute(
        """
        INSERT INTO import_activation_attempts(
            attempt_id, import_id, client_id, document_id, organization_id,
            sandbox_id, generation, state, created_at, updated_at
        ) VALUES(?, ?, ?, ?, '', 'sbx_local_default', 1, 'skipped', ?, ?)
        """,
        (f"att_missing_receipt_{document_id}", imported["id"], client_id, document_id, now, now),
    )

    with pytest.raises(CertifiedCorpusError) as error:
        rollback_certified_import(
            db,
            import_id=imported["id"],
            job_id=imported["jobId"],
            client_id=client_id,
            sandbox_id="sbx_local_default",
            organization_id="",
            actor_id="test:missing-publish-receipt",
            payload=payload,
            data_dir=client.app.state.app_state.data_dir,
            reason="publication_receipt_missing",
        )

    assert error.value.code == "certified_cleanup_receipt_missing"
    assert int(db.scalar("SELECT COUNT(1) FROM imports WHERE id=?", (imported["id"],)) or 0) == 1
    assert int(db.scalar("SELECT COUNT(1) FROM documents WHERE id=?", (document_id,)) or 0) == 1
    recovery = db.fetchone(
        "SELECT state, completed_at FROM certified_import_recovery WHERE import_id=?",
        (imported["id"],),
    )
    assert recovery is not None
    assert str(recovery["state"] or "") == "rollback_pending"
    assert not str(recovery["completed_at"] or "")


def test_certified_rollback_uses_recovery_anchor_when_authority_row_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, client_id, imported, payload, env = _create_certified_job(
        tmp_path, monkeypatch
    )
    db = client.app.state.app_state.db
    db.execute(
        "DELETE FROM certified_import_authority WHERE import_id=?",
        (imported["id"],),
    )
    with pytest.raises(CertifiedCorpusError) as error:
        _verify_job(client, client_id, imported, payload, env)
    assert error.value.code == "certified_authority_missing"

    rollback_certified_import(
        db,
        import_id=imported["id"],
        job_id=imported["jobId"],
        client_id=client_id,
        sandbox_id="sbx_local_default",
        organization_id="",
        actor_id="test:authority-loss",
        payload=payload,
        data_dir=client.app.state.app_state.data_dir,
        reason="certified_authority_missing",
    )

    assert int(db.scalar("SELECT COUNT(1) FROM imports WHERE id=?", (imported["id"],)) or 0) == 0
    recovery = db.fetchone(
        "SELECT state FROM certified_import_recovery WHERE import_id=?",
        (imported["id"],),
    )
    assert recovery is not None
    assert str(recovery["state"] or "") == "completed"


def test_certified_rollback_quarantines_files_already_published_by_first_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.certified_corpus_import as certified_module

    client, client_id, imported, payload, _env_value = _create_certified_job(
        tmp_path, monkeypatch
    )
    db = client.app.state.app_state.db
    data_dir = client.app.state.app_state.data_dir
    document_id = str(payload["documents"][0]["documentId"])
    raw_bytes = b"published-certified-raw"
    compat_bytes = "认证资料卡".encode("utf-8")
    markdown_bytes = "认证正文".encode("utf-8")
    managed_root = data_dir / "clients" / client_id / "published"
    managed_root.mkdir(parents=True, exist_ok=True)
    final_path = managed_root / f"{document_id}.docx"
    compat_path = managed_root / f"{document_id}.card.md"
    markdown_path = managed_root / f"{document_id}.md"
    final_path.write_bytes(raw_bytes)
    compat_path.write_bytes(compat_bytes)
    markdown_path.write_bytes(markdown_bytes)
    now = "2026-07-21T00:00:00+00:00"
    attempt_id = f"att_{document_id}"
    db.execute(
        """
        INSERT INTO import_activation_attempts(
            attempt_id, import_id, client_id, document_id, organization_id,
            sandbox_id, generation, state, created_at, updated_at
        ) VALUES(?, ?, ?, ?, '', 'sbx_local_default', 1, 'skipped', ?, ?)
        """,
        (attempt_id, imported["id"], client_id, document_id, now, now),
    )
    frozen_payload = {
        "finalManagedPath": str(final_path),
        "compatCardPath": str(compat_path),
        "markdownPath": str(markdown_path),
        "rawFileHash": _sha256(raw_bytes),
    }
    db.execute(
        """
        INSERT INTO document_activation_outbox(
            outbox_id, root_event_id, branch, branch_order, attempt_id,
            activation_generation, import_id, organization_id, sandbox_id,
            client_id, project_id, document_id, v2_document_id,
            knowledge_document_id, source_registry_id, source_content_hash,
            source_lifecycle_version, payload_json, state, lease_owner,
            fencing_token, created_at
        ) VALUES(
            'dao_certified_published', 'dae_certified_published',
            'workspace_files_publish', 0, ?, 1, ?, '', 'sbx_local_default',
            ?, '', ?, '', '', '', ?, 1, ?, 'leased', 'publisher-1', 7, ?
        )
        """,
        (
            attempt_id,
            imported["id"],
            client_id,
            document_id,
            _sha256(raw_bytes),
            json.dumps(frozen_payload, ensure_ascii=False),
            now,
        ),
    )

    real_quarantine = certified_module._quarantine_managed_file

    def fail_first_quarantine(**_kwargs):
        raise RuntimeError("simulated_crash_before_file_quarantine")

    monkeypatch.setattr(
        certified_module,
        "_quarantine_managed_file",
        fail_first_quarantine,
    )
    with pytest.raises(RuntimeError, match="simulated_crash"):
        rollback_certified_import(
            db,
            import_id=imported["id"],
            job_id=imported["jobId"],
            client_id=client_id,
            sandbox_id="sbx_local_default",
            organization_id="",
            actor_id="test:published-rollback",
            payload=payload,
            data_dir=data_dir,
            reason="second_document_failed",
        )
    recovery = db.fetchone(
        "SELECT state FROM certified_import_recovery WHERE import_id=?",
        (imported["id"],),
    )
    fenced = db.fetchone(
        "SELECT state, fencing_token FROM document_activation_outbox WHERE outbox_id=?",
        ("dao_certified_published",),
    )
    assert recovery is not None and str(recovery["state"]) == "database_revoked"
    assert fenced is not None and str(fenced["state"]) == "cancelled"
    assert int(fenced["fencing_token"]) == 8
    assert int(db.scalar("SELECT COUNT(1) FROM imports WHERE id=?", (imported["id"],)) or 0) == 1
    assert final_path.exists() and compat_path.exists() and markdown_path.exists()
    monkeypatch.setattr(
        certified_module,
        "_quarantine_managed_file",
        real_quarantine,
    )

    rollback_certified_import(
        db,
        import_id=imported["id"],
        job_id=imported["jobId"],
        client_id=client_id,
        sandbox_id="sbx_local_default",
        organization_id="",
        actor_id="test:published-rollback",
        payload=payload,
        data_dir=data_dir,
        reason="second_document_failed",
    )

    assert not final_path.exists()
    assert not compat_path.exists()
    assert not markdown_path.exists()
    cleanup = db.fetchall(
        "SELECT path_kind, state, quarantine_path FROM certified_import_cleanup_items "
        "WHERE import_id=? ORDER BY path_kind",
        (imported["id"],),
    )
    assert [(str(row["path_kind"]), str(row["state"])) for row in cleanup] == [
        ("compat", "quarantined"),
        ("markdown", "quarantined"),
        ("raw", "quarantined"),
    ]
    assert all(Path(str(row["quarantine_path"])).is_file() for row in cleanup)


@pytest.mark.parametrize(
    ("scope_patch", "code"),
    [
        ({"client_id": "client_other"}, "certified_rollback_scope_mismatch"),
        ({"sandbox_id": "sbx_other"}, "certified_rollback_scope_mismatch"),
        ({"organization_id": "org_other"}, "certified_rollback_scope_mismatch"),
    ],
)
def test_certified_rollback_rejects_wrong_scope_before_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope_patch: dict[str, str],
    code: str,
) -> None:
    client, client_id, imported, payload, _env_value = _create_certified_job(
        tmp_path, monkeypatch
    )
    stage_root = Path(str(payload["certifiedCorpusReceipt"]["stageRoot"]))
    scope = {
        "client_id": client_id,
        "sandbox_id": "sbx_local_default",
        "organization_id": "",
    }
    scope.update(scope_patch)

    with pytest.raises(CertifiedCorpusError) as error:
        rollback_certified_import(
            client.app.state.app_state.db,
            import_id=imported["id"],
            job_id=imported["jobId"],
            actor_id="test:wrong-scope",
            payload=payload,
            data_dir=client.app.state.app_state.data_dir,
            reason="wrong_scope",
            **scope,
        )

    assert error.value.code == code
    assert stage_root.exists()
    assert int(
        client.app.state.app_state.db.scalar(
            "SELECT COUNT(1) FROM imports WHERE id=?", (imported["id"],)
        )
        or 0
    ) == 1
