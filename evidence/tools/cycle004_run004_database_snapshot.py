#!/usr/bin/env python3
"""Produce a deterministic, query-only SQLite evidence snapshot for run004.

The observer invokes this helper immediately before and after every UI stage.
It opens the live candidate database through SQLite's read-only URI, enables
query_only, denies all mutation opcodes with an authorizer, and emits only
canonical JSON to stdout.  Long document/chat content is represented by a
length and SHA-256 so the evidence stays bounded while remaining comparable.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
from pathlib import Path
from typing import Any


KIND = "yiyu.run004-stage-database-snapshot.v1"
STAGE_PATTERN = re.compile(r"^DOCQA-LC-S\d{2}-[A-Z0-9-]+$")
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9._:@/-]{3,256}$")
MAX_ROWS_PER_TABLE = 2_000

TABLES = (
    "sandboxes",
    "operators",
    "clients",
    "documents",
    "imports",
    "document_materialization_receipts",
    "knowledge_documents",
    "knowledge_document_versions",
    "document_cards",
    "document_chunks",
    "document_catalog_index",
    "v2_documents",
    "v2_sections",
    "v2_chunks",
    "knowledge_surrogates",
    "knowledge_master_index",
    "logical_file_mappings",
    "knowledge_jobs",
    "knowledge_job_events",
    "source_registry",
    "answer_runs",
    "answer_citations",
    "client_analysis_runs",
    "chat_threads",
    "chat_messages",
    "derived_projection_source_dependencies",
    "document_recycle_bin",
    "source_lifecycle_commands",
    "source_lifecycle_command_targets",
    "source_lifecycle_effects",
    "vector_projection_scopes",
    "vector_projection_jobs",
    "vector_projection_receipts",
)

CONTENT_COLUMN_MARKERS = (
    "content",
    "text",
    "excerpt",
    "prompt",
    "summary",
    "json",
    "payload",
    "error",
    "path",
    "reference",
)

MUTATION_ACTIONS = {
    sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_UPDATE,
    sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_CREATE_INDEX,
    sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_CREATE_TEMP_INDEX,
    sqlite3.SQLITE_CREATE_TEMP_TABLE,
    sqlite3.SQLITE_CREATE_TEMP_TRIGGER,
    sqlite3.SQLITE_CREATE_TEMP_VIEW,
    sqlite3.SQLITE_CREATE_TRIGGER,
    sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_DROP_INDEX,
    sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_DROP_TEMP_INDEX,
    sqlite3.SQLITE_DROP_TEMP_TABLE,
    sqlite3.SQLITE_DROP_TEMP_TRIGGER,
    sqlite3.SQLITE_DROP_TEMP_VIEW,
    sqlite3.SQLITE_DROP_TRIGGER,
    sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_ALTER_TABLE,
    sqlite3.SQLITE_REINDEX,
    sqlite3.SQLITE_ANALYZE,
    sqlite3.SQLITE_ATTACH,
    sqlite3.SQLITE_DETACH,
}


def canonical_bytes(value: object) -> bytes:
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_token(value: str, label: str) -> str:
    if not TOKEN_PATTERN.fullmatch(value):
        raise ValueError(f"{label}格式无效")
    return value


def normalize_value(column: str, value: Any) -> Any:
    if value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, bytes):
        return {"kind": "blob", "size": len(value), "sha256": sha256_bytes(value)}
    text = str(value)
    lowered = column.lower()
    if len(text) > 160 or any(marker in lowered for marker in CONTENT_COLUMN_MARKERS):
        raw = text.encode("utf-8")
        return {"kind": "text", "size": len(raw), "sha256": sha256_bytes(raw)}
    return text


def table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        is not None
    )


def snapshot_table(connection: sqlite3.Connection, table: str) -> dict[str, Any]:
    quoted = table.replace('"', '""')
    columns = [
        str(row["name"])
        for row in connection.execute(f'PRAGMA table_info("{quoted}")').fetchall()
    ]
    count = int(
        connection.execute(f'SELECT COUNT(1) AS count FROM "{quoted}"').fetchone()[0]
    )
    if count > MAX_ROWS_PER_TABLE:
        raise RuntimeError(f"{table}行数超过证据上限：{count}")
    rows = []
    for row in connection.execute(f'SELECT * FROM "{quoted}"').fetchall():
        normalized = {
            column: normalize_value(column, row[column]) for column in columns
        }
        rows.append(normalized)
    rows.sort(
        key=lambda item: json.dumps(
            item, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    )
    payload = {"columns": columns, "count": count, "rows": rows}
    payload["logicalDigest"] = sha256_bytes(canonical_bytes(payload))
    return payload


def orphan_check(
    connection: sqlite3.Connection,
    check_id: str,
    sql: str,
) -> dict[str, Any]:
    count = int(connection.execute(sql).fetchone()[0])
    return {"checkId": check_id, "violationCount": count, "passed": count == 0}


def consistency_checks(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    candidates = (
        (
            "documents-client",
            """SELECT COUNT(1) FROM documents d
               LEFT JOIN clients c ON c.id=d.client_id WHERE c.id IS NULL""",
        ),
        (
            "v2-document-document",
            """SELECT COUNT(1) FROM v2_documents v
               LEFT JOIN documents d ON d.id=v.document_id
               WHERE d.id IS NULL OR d.client_id<>v.client_id""",
        ),
        (
            "knowledge-document-document",
            """SELECT COUNT(1) FROM knowledge_documents k
               LEFT JOIN documents d ON d.id=k.document_id
               WHERE d.id IS NULL OR d.client_id<>k.client_id""",
        ),
        (
            "knowledge-version-parent",
            """SELECT COUNT(1) FROM knowledge_document_versions v
               LEFT JOIN knowledge_documents k ON k.id=v.knowledge_document_id
               WHERE k.id IS NULL""",
        ),
        (
            "document-chunk-parent",
            """SELECT COUNT(1) FROM document_chunks c
               LEFT JOIN knowledge_documents k ON k.id=c.knowledge_document_id
               WHERE k.id IS NULL""",
        ),
        (
            "catalog-index-parent",
            """SELECT COUNT(1) FROM document_catalog_index i
               LEFT JOIN knowledge_documents k ON k.id=i.knowledge_document_id
               WHERE k.id IS NULL""",
        ),
        (
            "v2-section-parent",
            """SELECT COUNT(1) FROM v2_sections s
               LEFT JOIN v2_documents v ON v.id=s.v2_document_id WHERE v.id IS NULL""",
        ),
        (
            "v2-chunk-parents",
            """SELECT COUNT(1) FROM v2_chunks c
               LEFT JOIN v2_documents v ON v.id=c.v2_document_id
               LEFT JOIN v2_sections s ON s.id=c.v2_section_id
               WHERE v.id IS NULL OR s.id IS NULL OR s.v2_document_id<>c.v2_document_id""",
        ),
        (
            "source-version-predecessor",
            """SELECT COUNT(1) FROM source_registry s
               LEFT JOIN source_registry p ON p.source_id=s.prev_version_id
               WHERE COALESCE(s.prev_version_id,'')<>'' AND p.source_id IS NULL""",
        ),
        (
            "answer-run-thread",
            """SELECT COUNT(1) FROM answer_runs a
               LEFT JOIN chat_threads t ON t.id=a.thread_id
               WHERE t.id IS NULL OR t.client_id<>a.client_id""",
        ),
        (
            "answer-citation-parents",
            """SELECT COUNT(1) FROM answer_citations c
               LEFT JOIN answer_runs a ON a.id=c.answer_run_id
               LEFT JOIN knowledge_documents k ON k.id=c.knowledge_document_id
               LEFT JOIN document_chunks d ON d.id=c.chunk_id
               WHERE a.id IS NULL OR k.id IS NULL
                  OR (c.chunk_id IS NOT NULL AND d.id IS NULL)
                  OR (d.id IS NOT NULL AND d.knowledge_document_id<>c.knowledge_document_id)""",
        ),
        (
            "materialization-lineage",
            """SELECT COUNT(1) FROM document_materialization_receipts r
               LEFT JOIN documents d ON d.id=r.document_id
               LEFT JOIN v2_documents v ON v.id=r.v2_document_id
               LEFT JOIN knowledge_documents k ON k.id=r.knowledge_document_id
               LEFT JOIN source_registry s ON s.source_id=r.source_registry_id
               WHERE d.id IS NULL OR v.id IS NULL OR k.id IS NULL OR s.source_id IS NULL
                  OR d.client_id<>r.client_id OR v.client_id<>r.client_id
                  OR k.client_id<>r.client_id OR COALESCE(s.client_id,'')<>r.client_id""",
        ),
        (
            "vector-receipt-document",
            """SELECT COUNT(1) FROM vector_projection_receipts r
               LEFT JOIN v2_documents v ON v.id=r.v2_document_id
               WHERE v.id IS NULL OR v.client_id<>r.client_id
                  OR v.content_hash<>r.content_hash""",
        ),
        (
            "active-source-has-materialization",
            """SELECT COUNT(1) FROM source_registry s
               LEFT JOIN document_materialization_receipts r
                 ON r.source_registry_id=s.source_id AND r.state='committed'
               WHERE s.source_type='workbench_file' AND s.status='active'
                 AND r.receipt_id IS NULL""",
        ),
    )
    checks = [orphan_check(connection, check_id, sql) for check_id, sql in candidates]
    failures = [item["checkId"] for item in checks if not item["passed"]]
    if failures:
        raise RuntimeError("数据库一致性查询失败：" + ",".join(failures))
    return checks


def file_identity(path: Path) -> dict[str, Any] | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError(f"数据库文件或 sidecar 类型非法：{path}")
    return {
        "path": str(path),
        "device": metadata.st_dev,
        "inode": metadata.st_ino,
        "size": metadata.st_size,
        "sha256": sha256_file(path),
    }


def create_snapshot(args: argparse.Namespace) -> dict[str, Any]:
    database_path = Path(args.database).resolve(strict=True)
    metadata = database_path.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise ValueError("database必须是普通文件且不得为软链接")
    if args.phase not in {"before", "after"}:
        raise ValueError("phase只能是before或after")
    if not STAGE_PATTERN.fullmatch(args.stage_id):
        raise ValueError("stage-id不属于冻结DOCQA链")
    request_id = validate_token(args.request_id, "request-id")
    client_id = validate_token(args.client_id, "client-id")
    sandbox_id = validate_token(args.sandbox_id, "sandbox-id")
    run_id = validate_token(args.run_id, "run-id")
    scope_id = validate_token(args.scope_id, "scope-id")

    # A frozen offline template has no WAL/SHM and can be opened immutable.
    # A live LAB database must not use immutable because committed rows may
    # still reside in its WAL; mode=ro then reads the existing sidecars.
    has_live_sidecar = Path(f"{database_path}-wal").exists() or Path(
        f"{database_path}-shm"
    ).exists()
    uri = (
        f"{database_path.as_uri()}?mode=ro"
        if has_live_sidecar
        else f"{database_path.as_uri()}?mode=ro&immutable=1"
    )
    connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        denied = 0

        def authorizer(
            action: int,
            _arg1: str | None,
            _arg2: str | None,
            _database: str | None,
            _trigger: str | None,
        ) -> int:
            nonlocal denied
            if action in MUTATION_ACTIONS:
                denied += 1
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection.set_authorizer(authorizer)
        mutation_probe_denied = False
        try:
            connection.execute(
                "CREATE TABLE run004_query_only_probe(value TEXT)"
            ).fetchall()
        except sqlite3.DatabaseError:
            mutation_probe_denied = True
        if not mutation_probe_denied or denied < 1:
            raise RuntimeError("数据库只读变更探针没有被拒绝")

        quick_check = [str(row[0]) for row in connection.execute("PRAGMA quick_check")]
        if quick_check != ["ok"]:
            raise RuntimeError(f"数据库quick_check失败：{quick_check}")
        foreign_keys = [
            [row[index] for index in range(len(row))]
            for row in connection.execute("PRAGMA foreign_key_check")
        ]
        if foreign_keys:
            raise RuntimeError(f"数据库存在外键违规：{len(foreign_keys)}")
        present = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        missing = sorted(set(TABLES) - present)
        if missing:
            raise RuntimeError("数据库缺少run004证据表：" + ",".join(missing))

        tables = {table: snapshot_table(connection, table) for table in TABLES}
        def distinct_scope_values(
            column: str,
            *,
            root_table: str,
        ) -> list[str]:
            values: set[str] = set()
            for table in TABLES:
                columns = {
                    str(item["name"])
                    for item in connection.execute(
                        f'PRAGMA table_info("{table}")'
                    ).fetchall()
                }
                selected_column = "id" if table == root_table else column
                if selected_column not in columns:
                    continue
                quoted_table = table.replace('"', '""')
                quoted_column = selected_column.replace('"', '""')
                values.update(
                    str(row[0])
                    for row in connection.execute(
                        f'SELECT DISTINCT "{quoted_column}" '
                        f'FROM "{quoted_table}" '
                        f'WHERE COALESCE("{quoted_column}",\'\')<>\'\''
                    ).fetchall()
                )
            return sorted(values)

        scoped_client_ids = distinct_scope_values(
            "client_id",
            root_table="clients",
        )
        scoped_sandbox_ids = distinct_scope_values(
            "sandbox_id",
            root_table="sandboxes",
        )
        if any(value != client_id for value in scoped_client_ids):
            raise RuntimeError(f"发现跨客户数据：{scoped_client_ids}")
        if any(value != sandbox_id for value in scoped_sandbox_ids):
            raise RuntimeError(f"发现跨sandbox数据：{scoped_sandbox_ids}")
        checks = consistency_checks(connection)
        logical_payload = {"tables": tables, "checks": checks}
        return {
            "schemaVersion": 1,
            "kind": KIND,
            "runId": run_id,
            "scopeId": scope_id,
            "stageId": args.stage_id,
            "phase": args.phase,
            "requestId": request_id,
            "queryOnly": True,
            "mutationProbeDenied": True,
            "authorizerMutationActionsDenied": denied,
            "databasePath": str(database_path),
            "databaseFiles": {
                "main": file_identity(database_path),
                "wal": file_identity(Path(f"{database_path}-wal")),
                "shm": file_identity(Path(f"{database_path}-shm")),
            },
            "sqlite": {
                "libraryVersion": sqlite3.sqlite_version,
                "userVersion": int(
                    connection.execute("PRAGMA user_version").fetchone()[0]
                ),
                "schemaVersion": int(
                    connection.execute("PRAGMA schema_version").fetchone()[0]
                ),
                "dataVersion": int(
                    connection.execute("PRAGMA data_version").fetchone()[0]
                ),
                "quickCheck": quick_check,
                "foreignKeyViolations": 0,
            },
            "scope": {
                "clientId": client_id,
                "sandboxId": sandbox_id,
                "observedClientIds": scoped_client_ids,
                "observedSandboxIds": scoped_sandbox_ids,
            },
            "tables": tables,
            "consistencyChecks": checks,
            "logicalDigest": sha256_bytes(canonical_bytes(logical_payload)),
        }
    finally:
        connection.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", required=True)
    parser.add_argument("--stage-id", required=True)
    parser.add_argument("--phase", required=True)
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--sandbox-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--scope-id", required=True)
    return parser.parse_args()


if __name__ == "__main__":
    os.umask(0o077)
    print(canonical_bytes(create_snapshot(parse_args())).decode("utf-8"), end="")
