"""Build and verify the schema-only SQLite template used by run004.

The template is created outside a live LAB runtime.  A signed synthetic-fixture
manifest later binds its exact bytes.  The supervisor may copy those bytes into
the fresh workbench directory, but the backend must open them in verify-only
mode and seal DDL before any startup data is written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db import BACKEND_SCHEMA_VERSION, Database
from app.services.lab_runtime_authority import (
    LabRuntimeAuthority,
    lab_sqlite_schema_authorizer_receipt,
)
from app.services.runtime_schema_contracts import assert_runtime_schema_contracts


TEMPLATE_DATABASE_RELATIVE_PATH = "database/app.db"
TEMPLATE_IDENTITY_RELATIVE_PATH = "database/template-identity.json"
TEMPLATE_IDENTITY_KIND = "yiyu.run004-schema-only-database-template.v1"


class LabDatabaseTemplateError(RuntimeError):
    """The template or its immutable identity does not satisfy the contract."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_json(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")


def _regular_file(path: Path, label: str, *, readonly: bool = False) -> os.stat_result:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise LabDatabaseTemplateError(f"{label}不存在") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise LabDatabaseTemplateError(f"{label}必须是普通文件且不得为软链接")
    if readonly and metadata.st_mode & 0o222:
        raise LabDatabaseTemplateError(f"{label}必须冻结为只读")
    return metadata


def schema_inventory(connection: sqlite3.Connection) -> dict[str, Any]:
    rows = connection.execute(
        """
        SELECT type, name, tbl_name, COALESCE(sql, '') AS sql
          FROM sqlite_master
         WHERE name NOT LIKE 'sqlite_%'
         ORDER BY type, name, tbl_name, sql
        """
    ).fetchall()
    objects = [
        {
            "type": str(row[0]),
            "name": str(row[1]),
            "tableName": str(row[2]),
            "sql": str(row[3]),
        }
        for row in rows
    ]
    canonical = json.dumps(
        objects,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    counts = {
        kind: sum(1 for item in objects if item["type"] == kind)
        for kind in ("table", "index", "view", "trigger")
    }
    return {
        "schemaDigest": hashlib.sha256(canonical).hexdigest(),
        "schemaObjectCount": len(objects),
        "tableCount": counts["table"],
        "indexCount": counts["index"],
        "viewCount": counts["view"],
        "triggerCount": counts["trigger"],
    }


def _classify_template_rows(connection: sqlite3.Connection) -> dict[str, Any]:
    """Separate SQLite/schema bootstrap rows from user/business rows.

    FTS5 owns several shadow tables and SQLite writes internal rows into them.
    The schema builder also creates three product-level default/config records.
    Those rows are frozen into the template identity but are not organization,
    sandbox, client, document, answer, task, or other business data.
    """

    virtual_table_rows = connection.execute(
        """
        SELECT name
          FROM sqlite_master
         WHERE type = 'table' AND sql LIKE 'CREATE VIRTUAL TABLE%'
         ORDER BY name
        """
    ).fetchall()
    virtual_prefixes = tuple(f"{row[0]}_" for row in virtual_table_rows)
    allowed_bootstrap_tables = {
        "object_storage_settings",
        "speech_model_settings",
        "writing_skills",
    }
    table_rows = connection.execute(
        """
        SELECT name
          FROM sqlite_master
         WHERE type = 'table'
           AND name NOT LIKE 'sqlite_%'
         ORDER BY name
        """
    ).fetchall()
    nonempty: list[tuple[str, int]] = []
    bootstrap_rows: list[dict[str, Any]] = []
    business_row_count = 0
    for (table_name,) in table_rows:
        normalized_table = str(table_name)
        quoted = normalized_table.replace('"', '""')
        count = int(connection.execute(f'SELECT COUNT(1) FROM "{quoted}"').fetchone()[0])
        if not count:
            continue
        is_virtual_or_shadow = normalized_table in {
            row[0] for row in virtual_table_rows
        } or normalized_table.startswith(virtual_prefixes)
        if is_virtual_or_shadow or normalized_table in allowed_bootstrap_tables:
            rows = connection.execute(f'SELECT * FROM "{quoted}"').fetchall()
            bootstrap_rows.append(
                {
                    "table": normalized_table,
                    "rows": [
                        [
                            (
                                {"blobSha256": hashlib.sha256(value).hexdigest(), "size": len(value)}
                                if isinstance(value, bytes)
                                else value
                            )
                            for value in row
                        ]
                        for row in rows
                    ],
                }
            )
            continue
        business_row_count += count
        nonempty.append((normalized_table, count))
    if nonempty:
        preview = ", ".join(f"{name}={count}" for name, count in nonempty[:12])
        raise LabDatabaseTemplateError(f"Schema 模板含业务行：{preview}")
    canonical = json.dumps(
        bootstrap_rows,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return {
        "businessRowCount": business_row_count,
        "bootstrapRowCount": sum(len(item["rows"]) for item in bootstrap_rows),
        "bootstrapRowDigest": hashlib.sha256(canonical).hexdigest(),
    }


def inspect_schema_only_database(database_path: Path) -> dict[str, Any]:
    database_path = database_path.resolve(strict=True)
    metadata = _regular_file(database_path, "模板数据库")
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(f"{database_path}{suffix}").exists():
            raise LabDatabaseTemplateError(f"模板数据库存在未封口 sidecar：{suffix}")
    uri = f"{database_path.as_uri()}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True)
    try:
        quick_check_rows = connection.execute("PRAGMA quick_check").fetchall()
        quick_check = [str(row[0]) for row in quick_check_rows]
        if quick_check != ["ok"]:
            raise LabDatabaseTemplateError(f"模板数据库 quick_check 失败：{quick_check}")
        schema_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if schema_version != BACKEND_SCHEMA_VERSION:
            raise LabDatabaseTemplateError(
                "模板数据库 Schema 版本不匹配："
                f"database={schema_version}, backend={BACKEND_SCHEMA_VERSION}"
            )
        inventory = schema_inventory(connection)
        row_inventory = _classify_template_rows(connection)
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        encoding = str(connection.execute("PRAGMA encoding").fetchone()[0])
    finally:
        connection.close()
    return {
        "databaseSha256": _sha256(database_path),
        "databaseSize": metadata.st_size,
        "databaseSchemaVersion": schema_version,
        "quickCheck": quick_check,
        **row_inventory,
        "pageCount": page_count,
        "pageSize": page_size,
        "encoding": encoding,
        **inventory,
    }


def write_or_read_lab_database_startup_receipt(
    database: Database,
    authority: LabRuntimeAuthority,
) -> dict[str, Any]:
    """Freeze the post-startup proof after ASGI startup hooks have completed."""

    template_root = Path(authority.synthetic_fixture_root).resolve(strict=True)
    template_receipt = verify_schema_only_database_template(template_root)
    identity_path = Path(template_receipt["identityPath"])
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    runtime_schema = schema_inventory(database.conn)
    authorizer = lab_sqlite_schema_authorizer_receipt(database.conn)
    quick_check = [
        str(row[0]) for row in database.conn.execute("PRAGMA quick_check").fetchall()
    ]
    if runtime_schema["schemaDigest"] != template_receipt["schemaDigest"]:
        raise LabDatabaseTemplateError(
            "运行数据库 Schema 摘要与获签模板不一致"
        )
    if quick_check != ["ok"]:
        raise LabDatabaseTemplateError(f"运行数据库 quick_check 失败：{quick_check}")
    if authorizer != {
        "schemaSealed": True,
        "schemaMutationActionsSeen": 0,
        "schemaMutationActionsAllowed": 0,
        "schemaMutationActionsDenied": 0,
    }:
        raise LabDatabaseTemplateError(
            f"候选后端启动期间出现 Schema 写入动作：{authorizer}"
        )
    database_schema_version = int(
        database.conn.execute("PRAGMA user_version").fetchone()[0]
    )
    if database_schema_version != identity["databaseSchemaVersion"]:
        raise LabDatabaseTemplateError("运行数据库 Schema 版本与模板不一致")
    business_counts = {
        table: int(database.conn.execute(f"SELECT COUNT(1) FROM {table}").fetchone()[0])
        for table in (
            "sandboxes",
            "operators",
            "clients",
            "documents",
            "chat_messages",
            "tasks",
            "task_lists",
            "task_tags",
            "task_settings",
            "event_lines",
        )
    }
    expected_identity_sha256 = str(
        os.environ.get("YIYU_LAB_DATABASE_TEMPLATE_IDENTITY_SHA256", "")
    ).strip()
    if expected_identity_sha256 != template_receipt["identitySha256"]:
        raise LabDatabaseTemplateError("运行环境模板身份摘要发生漂移")
    receipt_path = Path(authority.evidence_dir) / "lab-database-startup-schema-receipt.json"
    expected_fixed = {
        "schemaVersion": 1,
        "kind": "yiyu.run004-database-startup-schema-receipt.v1",
        "experimentId": authority.experiment_id,
        "runNamespace": authority.run_namespace,
        "runtimeRunId": authority.runtime_run_id,
        "runtimeBindingSha256": authority.binding_sha256,
        "databasePath": str(database.db_path.resolve(strict=True)),
        "templateDatabaseSha256": template_receipt["databaseSha256"],
        "templateIdentitySha256": template_receipt["identitySha256"],
        "templateSchemaDigest": template_receipt["schemaDigest"],
        "runtimeSchemaDigest": runtime_schema["schemaDigest"],
        "databaseSchemaVersion": database_schema_version,
        "quickCheck": quick_check,
        "schemaAuthorizer": authorizer,
        "runtimeOpenedVerifyOnly": True,
        "migrationBackupCreated": False,
        "businessRowCountsAfterStartup": business_counts,
    }
    if receipt_path.exists():
        _regular_file(receipt_path, "数据库启动回执", readonly=True)
        existing = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not isinstance(existing, dict) or set(existing) != {
            *expected_fixed.keys(),
            "observedAt",
        }:
            raise LabDatabaseTemplateError("数据库启动回执字段集合无效")
        for key, expected in expected_fixed.items():
            if existing.get(key) != expected:
                raise LabDatabaseTemplateError(f"数据库启动回执 {key} 已漂移")
        return existing
    receipt = {
        **expected_fixed,
        "observedAt": datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
    }
    descriptor = os.open(
        receipt_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o400,
    )
    try:
        os.write(descriptor, _canonical_json(receipt))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.chmod(receipt_path, 0o444)
    return receipt


def build_schema_only_database_template(root_value: Path) -> dict[str, Any]:
    root = root_value.resolve(strict=False)
    if root.exists():
        if root.is_symlink() or not root.is_dir():
            raise LabDatabaseTemplateError("模板目标必须是普通目录")
        if any(root.iterdir()):
            raise LabDatabaseTemplateError("模板目标必须不存在或为空")
    else:
        root.mkdir(parents=True, mode=0o700)
    database_path = root / TEMPLATE_DATABASE_RELATIVE_PATH
    identity_path = root / TEMPLATE_IDENTITY_RELATIVE_PATH
    database_path.parent.mkdir(mode=0o700)

    database = Database(database_path)
    try:
        assert_runtime_schema_contracts(database)
        database.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        database.conn.close()
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{database_path}{suffix}")
        if sidecar.exists():
            raise LabDatabaseTemplateError(f"离线建库完成后仍存在 sidecar：{suffix}")

    inspection = inspect_schema_only_database(database_path)
    identity = {
        "createdAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
            "+00:00", "Z"
        ),
        "databaseRelativePath": TEMPLATE_DATABASE_RELATIVE_PATH,
        "schemaWritePolicy": "OFFLINE_BOOTSTRAP_ONLY_RUNTIME_VERIFY_ONLY",
        **inspection,
        "schemaVersion": 1,
        "kind": TEMPLATE_IDENTITY_KIND,
    }
    identity_path.write_bytes(_canonical_json(identity))
    os.chmod(database_path, 0o444)
    os.chmod(identity_path, 0o444)
    return verify_schema_only_database_template(root)


def verify_schema_only_database_template(root_value: Path) -> dict[str, Any]:
    root = root_value.resolve(strict=True)
    if root.is_symlink() or not root.is_dir():
        raise LabDatabaseTemplateError("模板根目录必须是普通目录且不得为软链接")
    database_path = root / TEMPLATE_DATABASE_RELATIVE_PATH
    identity_path = root / TEMPLATE_IDENTITY_RELATIVE_PATH
    _regular_file(database_path, "模板数据库", readonly=True)
    _regular_file(identity_path, "模板身份", readonly=True)
    try:
        identity = json.loads(identity_path.read_bytes())
    except json.JSONDecodeError as exc:
        raise LabDatabaseTemplateError("模板身份不是有效 JSON") from exc
    expected_keys = {
        "businessRowCount",
        "bootstrapRowCount",
        "bootstrapRowDigest",
        "createdAt",
        "databaseRelativePath",
        "databaseSchemaVersion",
        "databaseSha256",
        "databaseSize",
        "encoding",
        "indexCount",
        "kind",
        "pageCount",
        "pageSize",
        "quickCheck",
        "schemaDigest",
        "schemaObjectCount",
        "schemaVersion",
        "schemaWritePolicy",
        "tableCount",
        "triggerCount",
        "viewCount",
    }
    if not isinstance(identity, dict) or set(identity) != expected_keys:
        raise LabDatabaseTemplateError("模板身份字段集合不属于固定 v1 合同")
    if (
        identity.get("kind") != TEMPLATE_IDENTITY_KIND
        or identity.get("databaseRelativePath") != TEMPLATE_DATABASE_RELATIVE_PATH
        or identity.get("schemaWritePolicy")
        != "OFFLINE_BOOTSTRAP_ONLY_RUNTIME_VERIFY_ONLY"
    ):
        raise LabDatabaseTemplateError("模板身份或运行期 Schema 策略无效")
    inspection = inspect_schema_only_database(database_path)
    for key, actual in inspection.items():
        if identity.get(key) != actual:
            raise LabDatabaseTemplateError(f"模板身份 {key} 与数据库实际内容不一致")
    return {
        "status": "PASS_SCHEMA_ONLY_TEMPLATE",
        "root": str(root),
        "databasePath": str(database_path),
        "databaseSha256": inspection["databaseSha256"],
        "identityPath": str(identity_path),
        "identitySha256": _sha256(identity_path),
        "schemaDigest": inspection["schemaDigest"],
        "databaseSchemaVersion": inspection["databaseSchemaVersion"],
        "businessRowCount": inspection["businessRowCount"],
        "bootstrapRowCount": inspection["bootstrapRowCount"],
        "bootstrapRowDigest": inspection["bootstrapRowDigest"],
    }


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("build", "verify"))
    parser.add_argument("root", type=Path)
    arguments = parser.parse_args()
    try:
        result = (
            build_schema_only_database_template(arguments.root)
            if arguments.action == "build"
            else verify_schema_only_database_template(arguments.root)
        )
    except (LabDatabaseTemplateError, OSError, sqlite3.DatabaseError) as exc:
        print(json.dumps({"status": "FAIL", "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
