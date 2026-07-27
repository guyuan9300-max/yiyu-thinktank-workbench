from __future__ import annotations

import json
import hashlib
import os
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.lab_database_template import (
    LabDatabaseTemplateError,
    TEMPLATE_DATABASE_RELATIVE_PATH,
    TEMPLATE_IDENTITY_RELATIVE_PATH,
    build_schema_only_database_template,
    verify_schema_only_database_template,
)
from app import database_guard
from app import db as db_module
from app.services import lab_runtime_authority
from app.services.lab_runtime_authority import LabAuthorityError


def _make_writable(path: Path) -> None:
    os.chmod(path, 0o600)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_schema_only_template_builds_frozen_empty_database(tmp_path: Path) -> None:
    receipt = build_schema_only_database_template(tmp_path / "template")

    assert receipt["status"] == "PASS_SCHEMA_ONLY_TEMPLATE"
    assert receipt["businessRowCount"] == 0
    assert receipt["bootstrapRowCount"] > 0
    assert receipt["databaseSchemaVersion"] > 0
    assert len(receipt["schemaDigest"]) == 64
    assert Path(receipt["databasePath"]).stat().st_mode & 0o222 == 0
    assert Path(receipt["identityPath"]).stat().st_mode & 0o222 == 0
    assert not Path(f'{receipt["databasePath"]}-wal').exists()
    assert not Path(f'{receipt["databasePath"]}-shm').exists()


def test_template_database_byte_tamper_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "template"
    build_schema_only_database_template(root)
    database_path = root / TEMPLATE_DATABASE_RELATIVE_PATH
    _make_writable(database_path)
    with database_path.open("ab") as handle:
        handle.write(b"tamper")
    os.chmod(database_path, 0o444)

    with pytest.raises((LabDatabaseTemplateError, sqlite3.DatabaseError)):
        verify_schema_only_database_template(root)


def test_template_schema_drift_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "template"
    build_schema_only_database_template(root)
    database_path = root / TEMPLATE_DATABASE_RELATIVE_PATH
    _make_writable(database_path)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("DROP TABLE vector_projection_receipts")
        connection.commit()
    finally:
        connection.close()
    os.chmod(database_path, 0o444)

    with pytest.raises(LabDatabaseTemplateError, match="模板身份|Schema"):
        verify_schema_only_database_template(root)


def test_template_business_seed_is_rejected_even_if_identity_is_rewritten(
    tmp_path: Path,
) -> None:
    root = tmp_path / "template"
    build_schema_only_database_template(root)
    database_path = root / TEMPLATE_DATABASE_RELATIVE_PATH
    identity_path = root / TEMPLATE_IDENTITY_RELATIVE_PATH
    _make_writable(database_path)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("INSERT INTO settings(key, value) VALUES('bad', 'seed')")
        connection.commit()
    finally:
        connection.close()
    os.chmod(database_path, 0o444)
    _make_writable(identity_path)
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    identity_path.write_text(json.dumps(identity), encoding="utf-8")
    os.chmod(identity_path, 0o444)

    with pytest.raises(LabDatabaseTemplateError, match="业务行"):
        verify_schema_only_database_template(root)


def test_template_sidecar_and_symlink_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "template"
    build_schema_only_database_template(root)
    database_path = root / TEMPLATE_DATABASE_RELATIVE_PATH
    Path(f"{database_path}-wal").write_bytes(b"unexpected")
    with pytest.raises(LabDatabaseTemplateError, match="sidecar"):
        verify_schema_only_database_template(root)
    Path(f"{database_path}-wal").unlink()

    original = tmp_path / "original.db"
    shutil.copyfile(database_path, original)
    database_path.unlink()
    database_path.symlink_to(original)
    with pytest.raises(LabDatabaseTemplateError, match="软链接"):
        verify_schema_only_database_template(root)


def test_live_guard_opens_exact_copy_without_schema_or_byte_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template_root = tmp_path / "fixture"
    receipt = build_schema_only_database_template(template_root)
    workbench = tmp_path / "workbench"
    workbench.mkdir()
    installed = workbench / "app.db"
    shutil.copyfile(receipt["databasePath"], installed)
    installed.chmod(0o600)
    before = _digest(installed)

    authority = SimpleNamespace(
        workbench_data_dir=str(workbench.resolve()),
        synthetic_fixture_root=str(template_root.resolve()),
    )
    monkeypatch.setattr(
        lab_runtime_authority,
        "require_lab_runtime_authority",
        lambda: authority,
    )

    ddl_actions = {
        getattr(sqlite3, name)
        for name in (
            "SQLITE_CREATE_INDEX",
            "SQLITE_CREATE_TABLE",
            "SQLITE_CREATE_TRIGGER",
            "SQLITE_CREATE_VIEW",
            "SQLITE_DROP_INDEX",
            "SQLITE_DROP_TABLE",
            "SQLITE_DROP_TRIGGER",
            "SQLITE_DROP_VIEW",
            "SQLITE_ALTER_TABLE",
        )
        if hasattr(sqlite3, name)
    }

    def install_guard(connection: sqlite3.Connection) -> bool:
        connection.set_authorizer(
            lambda action, *_args: (
                sqlite3.SQLITE_DENY if action in ddl_actions else sqlite3.SQLITE_OK
            )
        )
        return True

    monkeypatch.setattr(db_module, "install_lab_sqlite_write_authorizer", install_guard)
    monkeypatch.setattr(db_module, "seal_lab_sqlite_schema_mutations", lambda _conn: True)
    monkeypatch.setattr(
        lab_runtime_authority,
        "seal_lab_sqlite_schema_mutations",
        lambda _conn: True,
    )
    monkeypatch.setenv(
        "YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_PATH",
        receipt["identityPath"],
    )
    monkeypatch.setenv(
        "YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_SHA256",
        receipt["identitySha256"],
    )
    monkeypatch.setenv("YIYU_LAB_DATABASE_TEMPLATE_SHA256", before)

    database, backup = database_guard.open_frozen_lab_database(workbench)
    try:
        assert backup is None
        assert database.conn.total_changes == 0
        with pytest.raises(sqlite3.DatabaseError):
            database.conn.execute("CREATE TABLE forbidden_live_ddl(id TEXT)")
    finally:
        database.conn.close()
    assert _digest(installed) == before
    assert not (workbench / "backups").exists()


def test_live_guard_rejects_installed_database_drift_before_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template_root = tmp_path / "fixture"
    receipt = build_schema_only_database_template(template_root)
    workbench = tmp_path / "workbench"
    workbench.mkdir()
    installed = workbench / "app.db"
    shutil.copyfile(receipt["databasePath"], installed)
    with installed.open("ab") as handle:
        handle.write(b"drift")
    authority = SimpleNamespace(
        workbench_data_dir=str(workbench.resolve()),
        synthetic_fixture_root=str(template_root.resolve()),
    )
    monkeypatch.setattr(
        lab_runtime_authority,
        "require_lab_runtime_authority",
        lambda: authority,
    )
    monkeypatch.setenv(
        "YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_PATH",
        receipt["identityPath"],
    )
    monkeypatch.setenv(
        "YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_SHA256",
        receipt["identitySha256"],
    )
    monkeypatch.setenv(
        "YIYU_LAB_DATABASE_TEMPLATE_SHA256",
        receipt["databaseSha256"],
    )

    with pytest.raises((LabAuthorityError, LabDatabaseTemplateError, sqlite3.DatabaseError)):
        database_guard.open_frozen_lab_database(workbench)
