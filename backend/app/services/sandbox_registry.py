from __future__ import annotations

import json
import hashlib
import re
from datetime import datetime, timezone
from sqlite3 import Row
from typing import Any
from uuid import uuid4

from app.db import Database
from app.models import SandboxLocalDraftSummary, SandboxWorkspaceRecord, SandboxWorkspacesResponse
from app.services.lab_runtime_authority import (
    LabAuthorityError,
    lab_fixed_authority_id,
    load_lab_runtime_authority,
)


ACTIVE_SANDBOX_SETTING_KEY = "active_sandbox_id"
DEFAULT_LOCAL_SANDBOX_ID = "sbx_local_default"
LOCAL_DRAFT_MIGRATION_SETTING_KEY = "local_draft_migrated_to_sandbox_id"
CLOUD_SANDBOX_SETTING_KEYS = (
    "cloud_api_url",
    "cloud_access_token",
    "cloud_refresh_token",
    "cloud_session_user",
)
CLOUD_SESSION_SNAPSHOT_KEY = "cloud_session_user_snapshot"
CLOUD_OFFLINE_LOCAL_ACCESS_KEY = "cloud_offline_local_access"


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat(timespec="seconds")


def _safe_slug(value: str, fallback: str) -> str:
    normalized = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip())
    normalized = re.sub(r"_+", "_", normalized).strip("_")
    return (normalized or fallback)[:80]


def _normalize_cloud_api_url(value: str | None) -> str:
    return (value or "").strip().rstrip("/")


def _cloud_id_suffix(cloud_api_url: str) -> str:
    normalized = _normalize_cloud_api_url(cloud_api_url)
    if not normalized:
        return "no_cloud"
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:10]


def _load_json_object(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def build_cloud_offline_local_access_marker(
    *,
    sandbox_id: str,
    organization_id: str,
    cloud_instance_id: str,
    cloud_api_url: str,
    user_id: str,
) -> str:
    """Bind local-only fallback permission to one verified cloud workspace."""
    marker = {
        "version": 1,
        "sandboxId": str(sandbox_id or "").strip(),
        "organizationId": str(organization_id or "").strip(),
        "cloudInstanceId": str(cloud_instance_id or "").strip(),
        "cloudApiUrl": _normalize_cloud_api_url(cloud_api_url),
        "userId": str(user_id or "").strip(),
    }
    if not all(marker.values()):
        return ""
    return json.dumps(marker, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def cloud_offline_local_access_matches(
    raw_marker: str | None,
    *,
    sandbox_id: str,
    organization_id: str,
    cloud_instance_id: str,
    cloud_api_url: str,
    user_id: str,
) -> bool:
    marker = _load_json_object(raw_marker)
    expected = {
        "sandboxId": str(sandbox_id or "").strip(),
        "organizationId": str(organization_id or "").strip(),
        "cloudInstanceId": str(cloud_instance_id or "").strip(),
        "cloudApiUrl": _normalize_cloud_api_url(cloud_api_url),
        "userId": str(user_id or "").strip(),
    }
    return bool(
        marker.get("version") == 1
        and all(expected.values())
        and all(str(marker.get(key) or "").strip() == value for key, value in expected.items())
    )


def _session_organization_id(raw: str | None) -> str:
    return str(_load_json_object(raw).get("organizationId") or "").strip()


def _write_session_snapshot_if_present(conn: Any, sandbox_id: str, raw_session: str | None) -> None:
    if _load_json_object(raw_session):
        _write_sandbox_setting_to_conn(conn, sandbox_id, CLOUD_SESSION_SNAPSHOT_KEY, raw_session or "")


def _sandbox_cloud_url_from_conn(conn: Any, sandbox_id: str, fallback: str = "") -> str:
    row = conn.execute(
        "SELECT value FROM sandbox_settings WHERE sandbox_id = ? AND key = 'cloud_api_url'",
        (sandbox_id,),
    ).fetchone()
    if row:
        return _normalize_cloud_api_url(str(row["value"] if isinstance(row, Row) else row[0] or ""))
    return _normalize_cloud_api_url(fallback)


def _cloud_session_user(db: Database) -> dict[str, Any]:
    return _load_json_object(db.get_setting("cloud_session_user", ""))


def _default_sandbox_values(db: Database, now: str) -> dict[str, Any]:
    session_user = _cloud_session_user(db)
    organization_id = str(session_user.get("organizationId") or "").strip()
    organization_name = str(session_user.get("organizationName") or "").strip()
    cloud_api_url = _normalize_cloud_api_url(db.get_setting("cloud_api_url", ""))
    if organization_id:
        safe_org = _safe_slug(organization_id, "legacy_org")
        display_name = organization_name or "组织工作空间"
        return {
            "id": f"sbx_org_{safe_org}",
            "kind": "organization",
            "name": display_name,
            "status": "active",
            "cloud_api_url": cloud_api_url,
            "cloud_instance_id": "",
            "organization_id": organization_id,
            "organization_name": organization_name or None,
            "identity_state": "unverified",
            "identity_verified_at": None,
            "identity_error": "",
            "local_identity_id": None,
            "is_legacy_default": 1,
            "metadata_json": json.dumps({"createdBy": "stage1_legacy_bootstrap"}, ensure_ascii=False),
            "created_at": now,
            "updated_at": now,
            "last_active_at": now,
        }
    return {
        "id": DEFAULT_LOCAL_SANDBOX_ID,
        "kind": "local",
        "name": "未连接组织的本机草稿",
        "status": "active",
        "cloud_api_url": "",
        "cloud_instance_id": "",
        "organization_id": None,
        "organization_name": None,
        "identity_state": "unverified",
        "identity_verified_at": None,
        "identity_error": "",
        "local_identity_id": db.get_setting("local_session_user_id", "").strip() or None,
        "is_legacy_default": 1,
        "metadata_json": json.dumps({"createdBy": "stage1_legacy_bootstrap"}, ensure_ascii=False),
        "created_at": now,
        "updated_at": now,
        "last_active_at": now,
    }


def _default_local_sandbox_values(db: Database, now: str, *, is_legacy_default: bool = False) -> dict[str, Any]:
    return {
        "id": DEFAULT_LOCAL_SANDBOX_ID,
        "kind": "local",
        "name": "未连接组织的本机草稿",
        "status": "active",
        "cloud_api_url": "",
        "cloud_instance_id": "",
        "organization_id": None,
        "organization_name": None,
        "identity_state": "unverified",
        "identity_verified_at": None,
        "identity_error": "",
        "local_identity_id": db.get_setting("local_session_user_id", "").strip() or None,
        "is_legacy_default": 1 if is_legacy_default else 0,
        "metadata_json": json.dumps({"createdBy": "stage7_local_workspace"}, ensure_ascii=False),
        "created_at": now,
        "updated_at": now,
        "last_active_at": now if is_legacy_default else None,
    }


def _insert_sandbox(conn: Any, values: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, cloud_api_url, cloud_instance_id, organization_id, organization_name,
            identity_state, identity_verified_at, identity_error,
            local_identity_id, is_legacy_default, metadata_json, created_at, updated_at, last_active_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO NOTHING
        """,
        (
            values["id"],
            values["kind"],
            values["name"],
            values["status"],
            values["cloud_api_url"],
            values.get("cloud_instance_id", ""),
            values["organization_id"],
            values["organization_name"],
            values.get("identity_state", "unverified"),
            values.get("identity_verified_at"),
            values.get("identity_error", ""),
            values["local_identity_id"],
            values["is_legacy_default"],
            values["metadata_json"],
            values["created_at"],
            values["updated_at"],
            values["last_active_at"],
        ),
    )


def _write_sandbox_setting_to_conn(conn: Any, sandbox_id: str, key: str, value: str) -> None:
    now = _now_iso()
    conn.execute(
        """
        INSERT INTO sandbox_settings(sandbox_id, key, value, updated_at)
        VALUES(?, ?, ?, ?)
        ON CONFLICT(sandbox_id, key) DO UPDATE SET
            value = excluded.value,
            updated_at = excluded.updated_at
        """,
        (sandbox_id, key, value or "", now),
    )
    if key == "cloud_api_url":
        conn.execute(
            "UPDATE sandboxes SET cloud_api_url = ?, updated_at = ? WHERE id = ?",
            (value or "", now, sandbox_id),
        )


def _copy_legacy_cloud_settings_if_needed(conn: Any, sandbox_id: str) -> None:
    sandbox_row = conn.execute(
        "SELECT kind, cloud_api_url, organization_id, is_legacy_default FROM sandboxes WHERE id = ?",
        (sandbox_id,),
    ).fetchone()
    if not sandbox_row:
        return
    kind = str(sandbox_row["kind"] if isinstance(sandbox_row, Row) else sandbox_row[0] or "")
    if kind != "organization":
        return
    sandbox_cloud_api_url = _sandbox_cloud_url_from_conn(
        conn,
        sandbox_id,
        str(sandbox_row["cloud_api_url"] if isinstance(sandbox_row, Row) else sandbox_row[1] or ""),
    )
    sandbox_organization_id = str(
        sandbox_row["organization_id"] if isinstance(sandbox_row, Row) else sandbox_row[2] or ""
    ).strip()
    is_legacy_default = bool(
        sandbox_row
        and int((sandbox_row["is_legacy_default"] if isinstance(sandbox_row, Row) else sandbox_row[3]) or 0)
    )
    legacy_session_row = conn.execute("SELECT value FROM settings WHERE key = 'cloud_session_user'").fetchone()
    legacy_session_raw = (
        str(legacy_session_row["value"] if isinstance(legacy_session_row, Row) else legacy_session_row[0])
        if legacy_session_row
        else ""
    )
    legacy_organization_id = _session_organization_id(legacy_session_raw)
    legacy_cloud_row = conn.execute("SELECT value FROM settings WHERE key = 'cloud_api_url'").fetchone()
    legacy_cloud_api_url = _normalize_cloud_api_url(
        str(legacy_cloud_row["value"] if isinstance(legacy_cloud_row, Row) else legacy_cloud_row[0])
        if legacy_cloud_row
        else ""
    )
    legacy_matches_sandbox = bool(
        legacy_organization_id
        and sandbox_organization_id
        and legacy_organization_id == sandbox_organization_id
        and (not sandbox_cloud_api_url or not legacy_cloud_api_url or legacy_cloud_api_url == sandbox_cloud_api_url)
    )
    existing_session_row = conn.execute(
        "SELECT value FROM sandbox_settings WHERE sandbox_id = ? AND key = 'cloud_session_user'",
        (sandbox_id,),
    ).fetchone()
    existing_session_raw = (
        str(existing_session_row["value"] if isinstance(existing_session_row, Row) else existing_session_row[0])
        if existing_session_row
        else ""
    )
    existing_organization_id = _session_organization_id(existing_session_raw)
    if existing_organization_id and sandbox_organization_id and existing_organization_id != sandbox_organization_id:
        if legacy_matches_sandbox:
            for key in CLOUD_SANDBOX_SETTING_KEYS:
                legacy_row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
                legacy_value = str(legacy_row["value"] if isinstance(legacy_row, Row) else legacy_row[0]) if legacy_row else ""
                _write_sandbox_setting_to_conn(conn, sandbox_id, key, legacy_value)
                if key == "cloud_session_user":
                    _write_session_snapshot_if_present(conn, sandbox_id, legacy_value)
        else:
            _write_session_snapshot_if_present(conn, sandbox_id, existing_session_raw)
            for key in (
                "cloud_access_token",
                "cloud_refresh_token",
                "cloud_session_user",
                CLOUD_OFFLINE_LOCAL_ACCESS_KEY,
            ):
                _write_sandbox_setting_to_conn(conn, sandbox_id, key, "")
        return
    if not is_legacy_default and not legacy_matches_sandbox:
        return
    row = conn.execute(
        "SELECT COUNT(1) AS count FROM sandbox_settings WHERE sandbox_id = ? AND key IN (?, ?, ?, ?)",
        (sandbox_id, *CLOUD_SANDBOX_SETTING_KEYS),
    ).fetchone()
    existing_count = int((row["count"] if isinstance(row, Row) else row[0]) or 0) if row else 0
    if existing_count > 0 and not legacy_matches_sandbox:
        return
    if existing_count > 0 and existing_organization_id == sandbox_organization_id:
        return
    if not legacy_matches_sandbox:
        return
    for key in CLOUD_SANDBOX_SETTING_KEYS:
        legacy_row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        legacy_value = str(legacy_row["value"] if isinstance(legacy_row, Row) else legacy_row[0]) if legacy_row else ""
        _write_sandbox_setting_to_conn(conn, sandbox_id, key, legacy_value)
        if key == "cloud_session_user":
            _write_session_snapshot_if_present(conn, sandbox_id, legacy_value)


def _conn_has_column(conn: Any, table: str, column: str) -> bool:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except Exception:
        return False
    for row in rows:
        name = row["name"] if isinstance(row, Row) else row[1]
        if str(name) == column:
            return True
    return False


def _ensure_business_data_sandbox_scope(db: Database, sandbox_id: str) -> None:
    """Backfill Stage 5 root business data into the active/default workspace.

    This is intentionally narrow: it only stamps root business tables that now
    carry sandbox_id. Documents continue to inherit visibility through clients.
    """

    normalized_sandbox_id = (sandbox_id or DEFAULT_LOCAL_SANDBOX_ID).strip() or DEFAULT_LOCAL_SANDBOX_ID

    def _txn(conn: Any) -> None:
        for table in ("clients", "tasks", "task_lists", "task_tags"):
            if not _conn_has_column(conn, table, "sandbox_id"):
                continue
            conn.execute(
                f"UPDATE {table} SET sandbox_id = ? WHERE COALESCE(sandbox_id, '') = ''",
                (normalized_sandbox_id,),
            )

    db.run_in_transaction(_txn)


def _table_has_column(conn: Any, table: str, column: str) -> bool:
    return _conn_has_column(conn, table, column)


def _local_draft_counts_from_conn(conn: Any) -> dict[str, int]:
    counts: dict[str, int] = {
        "clients": 0,
        "tasks": 0,
        "taskLists": 0,
        "taskTags": 0,
        "documents": 0,
        "experienceQuotes": 0,
    }
    for table, key in (
        ("clients", "clients"),
        ("tasks", "tasks"),
        ("task_lists", "taskLists"),
        ("task_tags", "taskTags"),
        ("exp_wall_quotes", "experienceQuotes"),
    ):
        if _table_has_column(conn, table, "sandbox_id"):
            row = conn.execute(
                f"SELECT COUNT(1) AS count FROM {table} WHERE sandbox_id = ?",
                (DEFAULT_LOCAL_SANDBOX_ID,),
            ).fetchone()
            counts[key] = int((row["count"] if isinstance(row, Row) else row[0]) or 0) if row else 0
    if _table_has_column(conn, "clients", "sandbox_id"):
        row = conn.execute(
            """
            SELECT COUNT(1) AS count
              FROM documents d
              JOIN clients c ON c.id = d.client_id
             WHERE c.sandbox_id = ?
            """,
            (DEFAULT_LOCAL_SANDBOX_ID,),
        ).fetchone()
        counts["documents"] = int((row["count"] if isinstance(row, Row) else row[0]) or 0) if row else 0
    return counts


def _counts_have_data(counts: dict[str, int]) -> bool:
    return any(int(value or 0) > 0 for value in counts.values())


def _best_organization_target_from_conn(conn: Any, active_id: str = "") -> str:
    if active_id:
        row = conn.execute(
            "SELECT id FROM sandboxes WHERE id = ? AND kind = 'organization' AND status = 'active'",
            (active_id,),
        ).fetchone()
        if row:
            return str(row["id"] if isinstance(row, Row) else row[0])
    row = conn.execute(
        """
        SELECT id FROM sandboxes
         WHERE kind = 'organization' AND status = 'active'
         ORDER BY COALESCE(last_active_at, created_at) DESC, created_at ASC
         LIMIT 1
        """
    ).fetchone()
    return str(row["id"] if isinstance(row, Row) else row[0]) if row else ""


def _merge_local_metadata(raw: str | None, patch: dict[str, Any]) -> str:
    metadata = _load_json_object(raw)
    metadata.update(patch)
    return json.dumps(metadata, ensure_ascii=False)


def _archive_identity_mismatched_workspaces(conn: Any, now: str, *, active_id: str = "") -> None:
    rows = conn.execute(
        """
        SELECT *
        FROM sandboxes
        WHERE kind = 'organization'
          AND status = 'active'
        """
    ).fetchall()
    duplicate_groups: dict[tuple[str, str], list[Row]] = {}
    for row in rows:
        sandbox_id = str(row["id"] if isinstance(row, Row) else row[0])
        organization_id = str(row["organization_id"] or "").strip()
        session_row = conn.execute(
            """
            SELECT value
            FROM sandbox_settings
            WHERE sandbox_id = ?
              AND key = 'cloud_session_user'
            """,
            (sandbox_id,),
        ).fetchone()
        session_raw = str(session_row["value"] if isinstance(session_row, Row) else session_row[0]) if session_row else ""
        session_organization_id = _session_organization_id(session_raw)
        if organization_id and session_organization_id and organization_id != session_organization_id:
            _write_session_snapshot_if_present(conn, sandbox_id, session_raw)
            metadata_json = _merge_local_metadata(
                str(row["metadata_json"] or "{}"),
                {
                    "archivedReason": "identity_mismatch",
                    "archivedAt": now,
                    "expectedOrganizationId": organization_id,
                    "sessionOrganizationId": session_organization_id,
                },
            )
            status_sql = "" if sandbox_id == active_id else "status = 'archived',"
            conn.execute(
                f"""
                UPDATE sandboxes
                   SET {status_sql}
                       identity_state = 'mismatch',
                       identity_error = ?,
                       metadata_json = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (
                    "云会话组织与工作空间身份不一致，请重新登录该组织。",
                    metadata_json,
                    now,
                    sandbox_id,
                ),
            )
            for key in (
                "cloud_access_token",
                "cloud_refresh_token",
                "cloud_session_user",
                CLOUD_OFFLINE_LOCAL_ACCESS_KEY,
            ):
                _write_sandbox_setting_to_conn(conn, sandbox_id, key, "")
            continue
        cloud_instance_id = str(row["cloud_instance_id"] or "").strip()
        if cloud_instance_id and organization_id:
            duplicate_groups.setdefault((cloud_instance_id, organization_id), []).append(row)

    for (_cloud_instance_id, _organization_id), group in duplicate_groups.items():
        if len(group) <= 1:
            continue

        def keep_rank(item: Row) -> tuple[bool, str, str]:
            identity_state = str(item["identity_state"] or "")
            last_active_at = str(item["last_active_at"] or "")
            created_at = str(item["created_at"] or "")
            return (identity_state == "verified", last_active_at or created_at, created_at)

        keep = sorted(group, key=keep_rank, reverse=True)[0]
        keep_id = str(keep["id"])
        for row in group:
            sandbox_id = str(row["id"])
            if sandbox_id == keep_id:
                continue
            metadata_json = _merge_local_metadata(
                str(row["metadata_json"] or "{}"),
                {
                    "archivedReason": "duplicate_cloud_identity",
                    "archivedAt": now,
                    "keptSandboxId": keep_id,
                },
            )
            conn.execute(
                """
                UPDATE sandboxes
                   SET status = 'archived',
                       identity_state = 'mismatch',
                       identity_error = ?,
                       metadata_json = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                ("同一云实例与组织已存在另一个工作空间，已归档重复项。", metadata_json, now, sandbox_id),
            )


def _archive_superseded_unverified_org_shells(
    conn: Any,
    now: str,
    *,
    keep_sandbox_id: str,
    organization_id: str,
    cloud_instance_id: str,
) -> None:
    """Hide legacy organization shells once a verified identity exists.

    Old clients could create an organization-named shell before a cloud login
    succeeded. Keeping those rows visible creates entries such as "Star + Yiyu
    cloud URL". We archive an unverified sibling when it has no session, or when
    its endpoint is already owned by another verified cloud identity. Local rows
    and business data remain untouched for rollback instead of being guessed into
    the verified workspace.
    """

    if not keep_sandbox_id or not organization_id or not cloud_instance_id:
        return
    candidates = conn.execute(
        """
        SELECT *
          FROM sandboxes
         WHERE kind = 'organization'
           AND status = 'active'
           AND organization_id = ?
           AND id <> ?
           AND COALESCE(cloud_instance_id, '') = ''
        """,
        (organization_id, keep_sandbox_id),
    ).fetchall()
    for row in candidates:
        sandbox_id = str(row["id"])
        setting_rows = conn.execute(
            """
            SELECT key, value
              FROM sandbox_settings
             WHERE sandbox_id = ?
               AND key IN ('cloud_access_token', 'cloud_refresh_token', 'cloud_session_user')
            """,
            (sandbox_id,),
        ).fetchall()
        live_settings = {
            str(item["key"]): str(item["value"] or "").strip()
            for item in setting_rows
        }
        has_saved_session = any(
            live_settings.get(key)
            for key in ("cloud_access_token", "cloud_refresh_token", "cloud_session_user")
        )
        candidate_cloud_url = _normalize_cloud_api_url(str(row["cloud_api_url"] or ""))
        verified_endpoint_owner = None
        if candidate_cloud_url:
            verified_endpoint_owner = conn.execute(
                """
                SELECT id, cloud_instance_id
                  FROM sandboxes
                 WHERE kind = 'organization'
                   AND status = 'active'
                   AND id NOT IN (?, ?)
                   AND cloud_api_url = ?
                   AND COALESCE(cloud_instance_id, '') != ''
                   AND cloud_instance_id != ?
                 LIMIT 1
                """,
                (sandbox_id, keep_sandbox_id, candidate_cloud_url, cloud_instance_id),
            ).fetchone()
        if has_saved_session and verified_endpoint_owner is None:
            continue
        archived_reason = (
            "superseded_conflicting_cloud_endpoint"
            if verified_endpoint_owner is not None
            else "superseded_unverified_org_shell"
        )
        metadata_json = _merge_local_metadata(
            str(row["metadata_json"] or "{}"),
            {
                "archivedReason": archived_reason,
                "archivedAt": now,
                "keptSandboxId": keep_sandbox_id,
                "verifiedCloudInstanceId": cloud_instance_id,
                "conflictingEndpointOwnerSandboxId": (
                    str(verified_endpoint_owner["id"])
                    if verified_endpoint_owner is not None
                    else None
                ),
            },
        )
        conn.execute(
            """
            UPDATE sandboxes
               SET status = 'archived',
                   identity_state = 'mismatch',
                   identity_error = ?,
                   metadata_json = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            ("已由完成身份验证的组织工作空间取代。", metadata_json, now, sandbox_id),
        )


def _organization_target_allows_local_draft_migration(conn: Any, target_sandbox_id: str) -> bool:
    """Require a verified, approved, identity-bound offline grant before moving local data."""
    target = conn.execute(
        """
        SELECT id, status, organization_id, cloud_instance_id, cloud_api_url, identity_state
          FROM sandboxes
         WHERE id = ? AND kind = 'organization'
        """,
        (target_sandbox_id,),
    ).fetchone()
    if not target or str(target["status"] or "") != "active" or str(target["identity_state"] or "") != "verified":
        return False
    organization_id = str(target["organization_id"] or "").strip()
    cloud_instance_id = str(target["cloud_instance_id"] or "").strip()
    cloud_api_url = _sandbox_cloud_url_from_conn(
        conn,
        target_sandbox_id,
        str(target["cloud_api_url"] or ""),
    )

    def _setting(key: str) -> str:
        row = conn.execute(
            "SELECT value FROM sandbox_settings WHERE sandbox_id = ? AND key = ?",
            (target_sandbox_id, key),
        ).fetchone()
        return str(row["value"] if isinstance(row, Row) else row[0] or "") if row else ""

    session_snapshot = _load_json_object(_setting(CLOUD_SESSION_SNAPSHOT_KEY))
    user_id = str(session_snapshot.get("id") or "").strip()
    return bool(
        organization_id
        and cloud_instance_id
        and cloud_api_url
        and user_id
        and str(session_snapshot.get("organizationId") or "").strip() == organization_id
        and str(session_snapshot.get("accountStatus") or "").strip().lower() == "approved"
        and str(session_snapshot.get("membershipStatus") or "").strip().lower() == "approved"
        and cloud_offline_local_access_matches(
            _setting(CLOUD_OFFLINE_LOCAL_ACCESS_KEY),
            sandbox_id=target_sandbox_id,
            organization_id=organization_id,
            cloud_instance_id=cloud_instance_id,
            cloud_api_url=cloud_api_url,
            user_id=user_id,
        )
    )


def migrate_local_draft_to_organization_if_possible(
    db: Database,
    target_sandbox_id: str | None = None,
    *,
    require_authorized_target: bool = False,
) -> dict[str, Any]:
    """Move visible draft data out of the old local workspace when an org exists.

    The local row is kept as an internal historical container for rollback and
    no-org draft compatibility, but it is no longer a user-manageable workspace.
    """

    now = _now_iso()

    def _txn(conn: Any) -> dict[str, Any]:
        active_row = conn.execute("SELECT value FROM settings WHERE key = ?", (ACTIVE_SANDBOX_SETTING_KEY,)).fetchone()
        active_id = str(active_row["value"] if isinstance(active_row, Row) else active_row[0]).strip() if active_row else ""
        target_id = (target_sandbox_id or "").strip() or _best_organization_target_from_conn(conn, active_id)
        local_row = conn.execute("SELECT * FROM sandboxes WHERE id = ?", (DEFAULT_LOCAL_SANDBOX_ID,)).fetchone()
        counts = _local_draft_counts_from_conn(conn)
        has_data = _counts_have_data(counts)
        if not local_row:
            return {"migrated": False, "reason": "no_local_draft", "counts": counts}
        if not target_id:
            metadata_json = _merge_local_metadata(
                str(local_row["metadata_json"] or "{}"),
                {"internalDraft": True, "hiddenFromWorkspaceList": True, "updatedAt": now},
            )
            conn.execute(
                "UPDATE sandboxes SET name = ?, metadata_json = ?, updated_at = ? WHERE id = ?",
                ("未连接组织的本机草稿", metadata_json, now, DEFAULT_LOCAL_SANDBOX_ID),
            )
            return {"migrated": False, "reason": "no_organization_target", "counts": counts}
        target = conn.execute(
            "SELECT id FROM sandboxes WHERE id = ? AND kind = 'organization' AND status = 'active'",
            (target_id,),
        ).fetchone()
        if not target:
            return {"migrated": False, "reason": "invalid_organization_target", "counts": counts}
        if require_authorized_target and not _organization_target_allows_local_draft_migration(conn, target_id):
            return {"migrated": False, "reason": "organization_target_not_authorized", "counts": counts}

        if has_data:
            local_task_list_ids: set[str] = set()
            if _table_has_column(conn, "tasks", "sandbox_id"):
                for row in conn.execute(
                    """
                    SELECT DISTINCT list_id FROM tasks
                     WHERE sandbox_id = ?
                       AND list_id IS NOT NULL
                       AND list_id != ''
                    """,
                    (DEFAULT_LOCAL_SANDBOX_ID,),
                ).fetchall():
                    raw = row["list_id"] if isinstance(row, Row) else row[0]
                    if raw:
                        local_task_list_ids.add(str(raw))
            if _table_has_column(conn, "clients", "sandbox_id"):
                conn.execute("UPDATE clients SET sandbox_id = ? WHERE sandbox_id = ?", (target_id, DEFAULT_LOCAL_SANDBOX_ID))
            if _table_has_column(conn, "tasks", "sandbox_id"):
                conn.execute("UPDATE tasks SET sandbox_id = ? WHERE sandbox_id = ?", (target_id, DEFAULT_LOCAL_SANDBOX_ID))
            if _table_has_column(conn, "task_lists", "sandbox_id"):
                id_placeholders = ",".join(["?"] * len(local_task_list_ids))
                id_filter = f" OR id IN ({id_placeholders})" if id_placeholders else ""
                conn.execute(
                    f"""
                    UPDATE task_lists
                       SET sandbox_id = ?
                     WHERE sandbox_id = ?
                       AND (
                            name NOT IN ('收集箱', '健身', '约会', '吃饭', '学习')
                            {id_filter}
                       )
                    """,
                    (target_id, DEFAULT_LOCAL_SANDBOX_ID, *sorted(local_task_list_ids)),
                )
            if _table_has_column(conn, "task_tags", "sandbox_id"):
                conn.execute(
                    """
                    UPDATE task_tags
                       SET sandbox_id = ?
                     WHERE sandbox_id = ?
                       AND name NOT IN (
                           SELECT target.name
                             FROM task_tags target
                            WHERE target.sandbox_id = ?
                       )
                    """,
                    (target_id, DEFAULT_LOCAL_SANDBOX_ID, target_id),
                )
            if _table_has_column(conn, "exp_wall_quotes", "sandbox_id"):
                conn.execute("UPDATE exp_wall_quotes SET sandbox_id = ? WHERE sandbox_id = ?", (target_id, DEFAULT_LOCAL_SANDBOX_ID))
            if _table_has_column(conn, "exp_wall_reactions", "sandbox_id"):
                conn.execute("UPDATE exp_wall_reactions SET sandbox_id = ? WHERE sandbox_id = ?", (target_id, DEFAULT_LOCAL_SANDBOX_ID))
            for table in (
                "handbook_entries",
                "growth_signal_events",
                "growth_evidence_records",
                "growth_validation_events",
                "xp_ledger",
                "badge_unlock_records",
                "learning_recommendations",
            ):
                if _table_has_column(conn, table, "sandbox_id"):
                    conn.execute(
                        f"UPDATE {table} SET sandbox_id = ? WHERE sandbox_id = ?",
                        (target_id, DEFAULT_LOCAL_SANDBOX_ID),
                    )

        metadata_json = _merge_local_metadata(
            str(local_row["metadata_json"] or "{}"),
            {
                "internalDraft": True,
                "hiddenFromWorkspaceList": True,
                "migrated": bool(has_data),
                "migratedToSandboxId": target_id,
                "migratedAt": now,
                "migrationCounts": counts,
            },
        )
        conn.execute(
            """
            UPDATE sandboxes
               SET status = 'archived',
                   name = ?,
                   metadata_json = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            ("本机历史草稿（已归档）", metadata_json, now, DEFAULT_LOCAL_SANDBOX_ID),
        )
        conn.execute(
            """
            INSERT INTO settings(key, value)
            VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (LOCAL_DRAFT_MIGRATION_SETTING_KEY, target_id),
        )
        if active_id == DEFAULT_LOCAL_SANDBOX_ID:
            conn.execute(
                """
                INSERT INTO settings(key, value)
                VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (ACTIVE_SANDBOX_SETTING_KEY, target_id),
            )
            conn.execute("UPDATE sandboxes SET last_active_at = ?, updated_at = ? WHERE id = ?", (now, now, target_id))
        return {"migrated": bool(has_data), "targetSandboxId": target_id, "counts": counts}

    return dict(db.run_in_transaction(_txn))


def get_local_draft_summary(db: Database, active_id: str | None = None) -> SandboxLocalDraftSummary:
    def _txn(conn: Any) -> SandboxLocalDraftSummary:
        local_row = conn.execute("SELECT * FROM sandboxes WHERE id = ?", (DEFAULT_LOCAL_SANDBOX_ID,)).fetchone()
        if not local_row:
            return SandboxLocalDraftSummary()
        counts = _local_draft_counts_from_conn(conn)
        metadata = _load_json_object(str(local_row["metadata_json"] or "{}"))
        return SandboxLocalDraftSummary(
            available=True,
            active=(active_id or "") == DEFAULT_LOCAL_SANDBOX_ID,
            hasData=_counts_have_data(counts),
            migrated=bool(metadata.get("migrated")),
            migratedToSandboxId=str(metadata.get("migratedToSandboxId") or "") or None,
            migratedAt=str(metadata.get("migratedAt") or "") or None,
            clients=counts["clients"],
            tasks=counts["tasks"],
            taskLists=counts["taskLists"],
            taskTags=counts["taskTags"],
            documents=counts["documents"],
            experienceQuotes=counts["experienceQuotes"],
        )

    return db.run_in_transaction(_txn, mode="DEFERRED")


def ensure_sandbox_registry(db: Database) -> str:
    """Ensure the workspace shell exists without migrating business data."""

    now = _now_iso()
    lab_authority = load_lab_runtime_authority()
    if lab_authority is not None:
        sandbox_id = lab_fixed_authority_id("sbx", "workbench")
        organization_id = lab_fixed_authority_id("org", "authority")
        operator_identity_id = lab_fixed_authority_id("person", "operator")
        metadata = json.dumps(
            {
                "createdBy": "verified_lab_binding",
                "experimentId": lab_authority.experiment_id,
                "bindingSha256": lab_authority.binding_sha256,
                "authorityState": "experiment_binding_verified_not_cloud_identity",
            },
            ensure_ascii=False,
            sort_keys=True,
        )

        def _lab_txn(conn: Any) -> str:
            rows = conn.execute("SELECT * FROM sandboxes ORDER BY id").fetchall()
            if not rows:
                _insert_sandbox(
                    conn,
                    {
                        "id": sandbox_id,
                        "kind": "organization",
                        "name": "合成隔离工作空间",
                        "status": "active",
                        "cloud_api_url": "",
                        "cloud_instance_id": "",
                        "organization_id": organization_id,
                        "organization_name": "合成隔离组织",
                        "identity_state": "unverified",
                        "identity_verified_at": None,
                        "identity_error": "",
                        "local_identity_id": operator_identity_id,
                        "is_legacy_default": 0,
                        "metadata_json": metadata,
                        "created_at": now,
                        "updated_at": now,
                        "last_active_at": now,
                    },
                )
                rows = conn.execute("SELECT * FROM sandboxes ORDER BY id").fetchall()
            if len(rows) != 1:
                raise RuntimeError("隔离实验室只能存在一个由运行绑定创建的合成沙箱")
            row = rows[0]
            expected = {
                "id": sandbox_id,
                "kind": "organization",
                "status": "active",
                "organization_id": organization_id,
                "local_identity_id": operator_identity_id,
                "cloud_api_url": "",
                "metadata_json": metadata,
            }
            for field, expected_value in expected.items():
                if str(row[field] or "") != str(expected_value or ""):
                    raise RuntimeError(f"隔离实验沙箱 {field} 与权威绑定不一致")
            conn.execute(
                """
                INSERT INTO settings(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (ACTIVE_SANDBOX_SETTING_KEY, sandbox_id),
            )
            return sandbox_id

        return str(db.run_in_transaction(_lab_txn))

    default_values = _default_sandbox_values(db, now)

    def _txn(conn: Any) -> str:
        count_row = conn.execute("SELECT COUNT(1) FROM sandboxes").fetchone()
        sandbox_count = int(count_row[0] or 0) if count_row else 0
        if sandbox_count == 0:
            _insert_sandbox(conn, default_values)
        local_row = conn.execute("SELECT id, local_identity_id FROM sandboxes WHERE id = ?", (DEFAULT_LOCAL_SANDBOX_ID,)).fetchone()
        if not local_row:
            _insert_sandbox(
                conn,
                _default_local_sandbox_values(
                    db,
                    now,
                    is_legacy_default=default_values["id"] == DEFAULT_LOCAL_SANDBOX_ID,
                ),
            )
        else:
            legacy_local_identity_id = db.get_setting("local_session_user_id", "").strip()
            existing_raw = local_row["local_identity_id"] if isinstance(local_row, Row) else local_row[1]
            existing_local_identity_id = str(existing_raw or "").strip()
            if legacy_local_identity_id and not existing_local_identity_id:
                conn.execute(
                    "UPDATE sandboxes SET local_identity_id = ?, updated_at = ? WHERE id = ?",
                    (legacy_local_identity_id, now, DEFAULT_LOCAL_SANDBOX_ID),
                )

        active_row = conn.execute("SELECT value FROM settings WHERE key = ?", (ACTIVE_SANDBOX_SETTING_KEY,)).fetchone()
        active_id = str(active_row["value"] if isinstance(active_row, Row) else active_row[0]).strip() if active_row else ""
        _archive_identity_mismatched_workspaces(conn, now, active_id=active_id)
        if active_id:
            exists = conn.execute(
                "SELECT id FROM sandboxes WHERE id = ? AND status = 'active'",
                (active_id,),
            ).fetchone()
            if exists:
                conn.execute("UPDATE sandboxes SET last_active_at = ?, updated_at = ? WHERE id = ?", (now, now, active_id))
                _copy_legacy_cloud_settings_if_needed(conn, active_id)
                return active_id

        fallback = conn.execute(
            """
            SELECT id FROM sandboxes
            WHERE status = 'active'
            ORDER BY
              CASE WHEN kind = 'organization' THEN 0 ELSE 1 END,
              COALESCE(last_active_at, created_at) DESC,
              created_at ASC
            LIMIT 1
            """
        ).fetchone()
        fallback_id = str(fallback["id"] if isinstance(fallback, Row) else fallback[0]) if fallback else default_values["id"]
        conn.execute(
            """
            INSERT INTO settings(key, value)
            VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (ACTIVE_SANDBOX_SETTING_KEY, fallback_id),
        )
        conn.execute("UPDATE sandboxes SET last_active_at = ?, updated_at = ? WHERE id = ?", (now, now, fallback_id))
        _copy_legacy_cloud_settings_if_needed(conn, fallback_id)
        return fallback_id

    active_id = str(db.run_in_transaction(_txn))
    migration_result = migrate_local_draft_to_organization_if_possible(
        db,
        require_authorized_target=True,
    )
    if migration_result.get("targetSandboxId") and active_id == DEFAULT_LOCAL_SANDBOX_ID:
        active_id = str(migration_result["targetSandboxId"])
    if active_id == DEFAULT_LOCAL_SANDBOX_ID:
        target_id = ""
        def _target_txn(conn: Any) -> str:
            return _best_organization_target_from_conn(conn, "")
        target_id = str(db.run_in_transaction(_target_txn, mode="DEFERRED") or "")
        if target_id:
            activate_sandbox(db, target_id)
            active_id = target_id
    _ensure_business_data_sandbox_scope(db, active_id)
    return active_id


def _workspace_runtime_status(
    *,
    kind: str,
    has_cloud_url: bool,
    has_token: bool,
    has_complete_cloud_identity: bool,
    has_verified_offline_snapshot: bool,
    identity_state: str,
    identity_error: str,
    organization_name: str,
    workspace_name: str,
) -> tuple[str, str, bool]:
    display_name = organization_name or workspace_name or "当前组织"
    if kind != "organization":
        return "local_draft", "未连接组织，当前可先在本机草稿中使用。", False
    if identity_state == "mismatch":
        return (
            "identity_error",
            identity_error or f"{display_name} 的组织身份与本地工作空间不一致，请重新登录该组织。",
            False,
        )
    if not has_cloud_url:
        return "needs_login", f"{display_name} 尚未配置组织云端地址。", True
    if identity_state == "unverified":
        return "needs_login", f"{display_name} 的登录身份尚未完成验证，请重新登录后继续。", True
    if not has_token and has_verified_offline_snapshot:
        return (
            "sync_degraded",
            f"{display_name} 的云端登录已过期，本地数据可继续使用；重新登录后恢复同步。",
            True,
        )
    if identity_state == "error":
        return "sync_degraded", identity_error or f"{display_name} 暂时无法完成云端身份验证，已停止后台同步。", False
    if identity_state != "verified" or not has_complete_cloud_identity:
        return "needs_login", f"{display_name} 的云端身份信息不完整，请重新登录后继续。", True
    if not has_token:
        return "needs_login", f"{display_name} 需要重新登录后才能继续同步组织云数据。", True
    return "ready", f"已进入 {display_name} 工作空间。", False


def _record_from_row(db: Database, row: Row) -> SandboxWorkspaceRecord:
    sandbox_id = str(row["id"])

    def _setting(key: str, default: str = "") -> str:
        setting_row = db.fetchone(
            "SELECT value FROM sandbox_settings WHERE sandbox_id = ? AND key = ?",
            (sandbox_id, key),
        )
        return str(setting_row["value"]) if setting_row else default

    cloud_api_url = _setting("cloud_api_url", str(row["cloud_api_url"] or ""))
    access_token = _setting("cloud_access_token")
    refresh_token = _setting("cloud_refresh_token")
    raw_session_user = _setting("cloud_session_user")
    session_user = _load_json_object(raw_session_user)
    session_snapshot = _load_json_object(_setting(CLOUD_SESSION_SNAPSHOT_KEY)) or session_user
    offline_access_marker = _setting(CLOUD_OFFLINE_LOCAL_ACCESS_KEY)
    organization_id = str(row["organization_id"]) if row["organization_id"] else None
    session_organization_id = str(session_user.get("organizationId") or "").strip()
    session_user_id = str(session_user.get("id") or "").strip()
    session_mismatches_workspace = bool(organization_id and session_organization_id and session_organization_id != organization_id)
    if session_mismatches_workspace:
        session_user = {}
        access_token = ""
        refresh_token = ""
    has_cloud_url = bool((cloud_api_url or "").strip())
    has_token = bool(access_token or refresh_token)
    if not has_cloud_url:
        connection_status = "not_configured"
    elif has_token:
        connection_status = "connected"
    else:
        connection_status = "needs_login"
    kind = str(row["kind"])
    name = str(row["name"])
    organization_name = str(row["organization_name"]) if row["organization_name"] else ""
    identity_state = str(row["identity_state"] or "unverified") if "identity_state" in row.keys() else "unverified"
    identity_error = str(row["identity_error"] or "") if "identity_error" in row.keys() else ""
    if session_mismatches_workspace and identity_state not in {"mismatch", "error"}:
        identity_state = "mismatch"
        identity_error = identity_error or "本地保存的登录信息属于其他组织，请重新登录当前组织。"
    snapshot_organization_id = str(session_snapshot.get("organizationId") or "").strip()
    snapshot_user_id = str(session_snapshot.get("id") or "").strip()
    cloud_instance_id = str(row["cloud_instance_id"] or "") if "cloud_instance_id" in row.keys() else ""
    has_complete_cloud_identity = bool(
        organization_id
        and cloud_instance_id
        and session_user_id
        and session_organization_id == organization_id
    )
    has_verified_offline_snapshot = bool(
        kind == "organization"
        and str(row["status"] or "") == "active"
        and identity_state == "verified"
        and organization_id
        and snapshot_organization_id == organization_id
        and snapshot_user_id
        and str(session_snapshot.get("accountStatus") or "") == "approved"
        and str(session_snapshot.get("membershipStatus") or "") == "approved"
        and cloud_offline_local_access_matches(
            offline_access_marker,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            cloud_instance_id=cloud_instance_id,
            cloud_api_url=cloud_api_url,
            user_id=snapshot_user_id,
        )
    )
    runtime_status, status_message, requires_login = _workspace_runtime_status(
        kind=kind,
        has_cloud_url=has_cloud_url,
        has_token=has_token,
        has_complete_cloud_identity=has_complete_cloud_identity,
        has_verified_offline_snapshot=has_verified_offline_snapshot,
        identity_state=identity_state,
        identity_error=identity_error,
        organization_name=organization_name,
        workspace_name=name,
    )
    return SandboxWorkspaceRecord(
        id=sandbox_id,
        kind=kind,  # type: ignore[arg-type]
        name=name,
        status=str(row["status"]),  # type: ignore[arg-type]
        cloudApiUrl=cloud_api_url,
        cloudConnected=has_token,
        cloudConnectionStatus=connection_status,  # type: ignore[arg-type]
        cloudNeedsLogin=connection_status == "needs_login",
        cloudInstanceId=cloud_instance_id,
        identityState=identity_state,  # type: ignore[arg-type]
        identityVerifiedAt=str(row["identity_verified_at"]) if "identity_verified_at" in row.keys() and row["identity_verified_at"] else None,
        identityError=identity_error,
        runtimeStatus=runtime_status,  # type: ignore[arg-type]
        statusMessage=status_message,
        requiresLogin=requires_login,
        sessionSnapshot=session_snapshot,
        cloudUserFullName=str(session_user.get("fullName") or "") or None,
        cloudUserEmail=str(session_user.get("email") or "") or None,
        organizationId=organization_id,
        organizationName=organization_name or None,
        localIdentityId=str(row["local_identity_id"]) if row["local_identity_id"] else None,
        isLegacyDefault=bool(row["is_legacy_default"]),
        metadata=_load_json_object(row["metadata_json"]),
        createdAt=str(row["created_at"]),
        updatedAt=str(row["updated_at"]),
        lastActiveAt=str(row["last_active_at"]) if row["last_active_at"] else None,
    )


def list_sandboxes(db: Database) -> list[SandboxWorkspaceRecord]:
    ensure_sandbox_registry(db)
    rows = db.fetchall(
        """
        SELECT * FROM sandboxes
        WHERE kind = 'organization'
          AND status = 'active'
        ORDER BY COALESCE(last_active_at, created_at) DESC, created_at ASC
        """
    )
    return [_record_from_row(db, row) for row in rows]


def get_active_sandbox(db: Database) -> SandboxWorkspaceRecord:
    active_id = ensure_sandbox_registry(db)
    row = db.fetchone("SELECT * FROM sandboxes WHERE id = ?", (active_id,))
    if row:
        return _record_from_row(db, row)
    ensure_sandbox_registry(db)
    row = db.fetchone("SELECT * FROM sandboxes WHERE id = ?", (db.get_setting(ACTIVE_SANDBOX_SETTING_KEY, ""),))
    if not row:
        raise RuntimeError("active sandbox not found after registry repair")
    return _record_from_row(db, row)


def build_workspaces_response(db: Database) -> SandboxWorkspacesResponse:
    active_id = ensure_sandbox_registry(db)
    return SandboxWorkspacesResponse(
        activeSandboxId=active_id,
        workspaces=list_sandboxes(db),
        localDraftSummary=get_local_draft_summary(db, active_id),
    )


def get_sandbox_setting(db: Database, sandbox_id: str, key: str, default: str = "") -> str:
    ensure_sandbox_registry(db)
    row = db.fetchone(
        "SELECT value FROM sandbox_settings WHERE sandbox_id = ? AND key = ?",
        (sandbox_id, key),
    )
    return str(row["value"]) if row else default


def set_sandbox_setting(db: Database, sandbox_id: str, key: str, value: str) -> None:
    ensure_sandbox_registry(db)

    def _txn(conn: Any) -> None:
        exists = conn.execute(
            """
            SELECT id FROM sandboxes
             WHERE id = ?
               AND (
                    (kind = 'organization' AND status = 'active')
                    OR id = ?
               )
            """,
            (sandbox_id, DEFAULT_LOCAL_SANDBOX_ID),
        ).fetchone()
        if not exists:
            raise ValueError("工作空间不存在")
        _write_sandbox_setting_to_conn(conn, sandbox_id, key, value or "")

    db.run_in_transaction(_txn)


def _ensure_visible_organization_sandbox(conn: Any, sandbox_id: str) -> None:
    exists = conn.execute(
        "SELECT id FROM sandboxes WHERE id = ? AND kind = 'organization' AND status = 'active'",
        (sandbox_id,),
    ).fetchone()
    if not exists:
        raise ValueError("工作空间不存在")


def _ensure_any_internal_sandbox(conn: Any, sandbox_id: str) -> None:
    exists = conn.execute(
        """
        SELECT id FROM sandboxes
        WHERE id = ?
           AND (
                (kind = 'organization' AND status = 'active')
                OR id = ?
           )
        """,
            (sandbox_id, DEFAULT_LOCAL_SANDBOX_ID),
        ).fetchone()
    if not exists:
        raise ValueError("工作空间不存在")


def get_sandbox_kind(db: Database, sandbox_id: str) -> str:
    ensure_sandbox_registry(db)
    row = db.fetchone("SELECT kind FROM sandboxes WHERE id = ?", (sandbox_id,))
    return str(row["kind"]) if row else ""


def get_sandbox_local_identity_id(db: Database, sandbox_id: str) -> str:
    ensure_sandbox_registry(db)
    row = db.fetchone("SELECT local_identity_id FROM sandboxes WHERE id = ?", (sandbox_id,))
    return str(row["local_identity_id"] or "") if row else ""


def set_sandbox_local_identity_id(db: Database, sandbox_id: str, identity_id: str | None) -> None:
    ensure_sandbox_registry(db)
    now = _now_iso()

    def _txn(conn: Any) -> None:
        row = conn.execute("SELECT kind FROM sandboxes WHERE id = ?", (sandbox_id,)).fetchone()
        if not row:
            raise ValueError("工作空间不存在")
        kind = str(row["kind"] if isinstance(row, Row) else row[0])
        if kind != "local":
            raise ValueError("本机草稿身份只能绑定到内部本机草稿容器")
        conn.execute(
            "UPDATE sandboxes SET local_identity_id = ?, updated_at = ? WHERE id = ?",
            ((identity_id or "").strip() or None, now, sandbox_id),
        )

    db.run_in_transaction(_txn)


def get_active_sandbox_id(db: Database) -> str:
    return ensure_sandbox_registry(db)


def get_active_sandbox_setting(db: Database, key: str, default: str = "") -> str:
    return get_sandbox_setting(db, ensure_sandbox_registry(db), key, default)


def set_active_sandbox_setting(db: Database, key: str, value: str) -> None:
    set_sandbox_setting(db, ensure_sandbox_registry(db), key, value)


def clear_active_cloud_session(db: Database) -> None:
    sandbox_id = ensure_sandbox_registry(db)
    for key in (
        "cloud_access_token",
        "cloud_refresh_token",
        "cloud_session_user",
        CLOUD_OFFLINE_LOCAL_ACCESS_KEY,
    ):
        set_sandbox_setting(db, sandbox_id, key, "")


def activate_sandbox(db: Database, sandbox_id: str) -> SandboxWorkspaceRecord:
    if load_lab_runtime_authority() is not None:
        raise LabAuthorityError("隔离实验运行中禁止切换工作空间")
    now = _now_iso()

    def _txn(conn: Any) -> None:
        exists = conn.execute(
            "SELECT id FROM sandboxes WHERE id = ? AND kind = 'organization' AND status = 'active'",
            (sandbox_id,),
        ).fetchone()
        if not exists:
            raise ValueError("工作空间不存在")
        conn.execute(
            """
            INSERT INTO settings(key, value)
            VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (ACTIVE_SANDBOX_SETTING_KEY, sandbox_id),
        )
        conn.execute("UPDATE sandboxes SET last_active_at = ?, updated_at = ? WHERE id = ?", (now, now, sandbox_id))
        _copy_legacy_cloud_settings_if_needed(conn, sandbox_id)

    db.run_in_transaction(_txn)
    return get_active_sandbox(db)


def create_sandbox(db: Database, *, kind: str, name: str, cloud_api_url: str = "") -> SandboxWorkspaceRecord:
    if load_lab_runtime_authority() is not None:
        raise LabAuthorityError("隔离实验运行中禁止创建工作空间")
    now = _now_iso()
    if kind == "local":
        raise ValueError("本机草稿不是可创建或切换的工作空间")
    normalized_kind = "organization"
    normalized_name = name.strip() or "组织工作空间"
    sandbox_id = f"sbx_{normalized_kind}_{_safe_slug(normalized_name, 'workspace')}_{uuid4().hex[:8]}"

    def _txn(conn: Any) -> None:
        _insert_sandbox(
            conn,
            {
                "id": sandbox_id,
                "kind": normalized_kind,
                "name": normalized_name,
                "status": "active",
                "cloud_api_url": _normalize_cloud_api_url(cloud_api_url),
                "cloud_instance_id": "",
                "organization_id": None,
                "organization_name": None,
                "identity_state": "unverified",
                "identity_verified_at": None,
                "identity_error": "",
                "local_identity_id": None,
                "is_legacy_default": 0,
                "metadata_json": json.dumps({"createdBy": "stage2_workspace_manager"}, ensure_ascii=False),
                "created_at": now,
                "updated_at": now,
                "last_active_at": None,
            },
        )
        normalized_cloud_api_url = _normalize_cloud_api_url(cloud_api_url)
        if normalized_cloud_api_url:
            _write_sandbox_setting_to_conn(conn, sandbox_id, "cloud_api_url", normalized_cloud_api_url)

    db.run_in_transaction(_txn)
    row = db.fetchone("SELECT * FROM sandboxes WHERE id = ?", (sandbox_id,))
    if not row:
        raise RuntimeError("workspace creation failed")
    return _record_from_row(db, row)


def update_sandbox(db: Database, sandbox_id: str, *, name: str | None = None, cloud_api_url: str | None = None) -> SandboxWorkspaceRecord:
    if load_lab_runtime_authority() is not None:
        raise LabAuthorityError("隔离实验运行中禁止修改工作空间或云端地址")
    now = _now_iso()

    def _txn(conn: Any) -> None:
        _ensure_visible_organization_sandbox(conn, sandbox_id)
        if name is not None:
            normalized_name = name.strip()
            if not normalized_name:
                raise ValueError("工作空间名称不能为空")
            conn.execute("UPDATE sandboxes SET name = ?, updated_at = ? WHERE id = ?", (normalized_name, now, sandbox_id))
        if cloud_api_url is not None:
            current_cloud_api_url = _sandbox_cloud_url_from_conn(conn, sandbox_id)
            next_cloud_api_url = _normalize_cloud_api_url(cloud_api_url)
            _write_sandbox_setting_to_conn(conn, sandbox_id, "cloud_api_url", next_cloud_api_url)
            if next_cloud_api_url != current_cloud_api_url:
                for key in (
                    "cloud_access_token",
                    "cloud_refresh_token",
                    "cloud_session_user",
                    CLOUD_OFFLINE_LOCAL_ACCESS_KEY,
                ):
                    _write_sandbox_setting_to_conn(conn, sandbox_id, key, "")
                conn.execute(
                    """
                    UPDATE sandboxes
                       SET cloud_api_url = ?, cloud_instance_id = '',
                           identity_state = 'unverified', identity_verified_at = NULL,
                           identity_error = '', updated_at = ?
                     WHERE id = ?
                    """,
                    (next_cloud_api_url, now, sandbox_id),
                )

    db.run_in_transaction(_txn)
    row = db.fetchone("SELECT * FROM sandboxes WHERE id = ?", (sandbox_id,))
    if not row:
        raise RuntimeError("workspace update failed")
    return _record_from_row(db, row)


def ensure_organization_sandbox_for_session(
    db: Database,
    *,
    organization_id: str,
    organization_name: str = "",
    cloud_api_url: str = "",
    cloud_instance_id: str = "",
    defer_local_draft_migration: bool = False,
) -> SandboxWorkspaceRecord:
    normalized_org_id = organization_id.strip()
    if not normalized_org_id:
        raise ValueError("organization_id is required")
    safe_org = _safe_slug(normalized_org_id, "org")
    legacy_sandbox_id = f"sbx_org_{safe_org}"
    normalized_cloud_api_url = _normalize_cloud_api_url(cloud_api_url)
    normalized_cloud_instance_id = cloud_instance_id.strip()
    now = _now_iso()
    display_name = organization_name.strip() or "组织工作空间"

    def _txn(conn: Any) -> str:
        sandbox_id = ""
        preferred_same_org_id = ""
        if normalized_cloud_instance_id:
            identity_row = conn.execute(
                """
                SELECT id
                  FROM sandboxes
                 WHERE kind = 'organization'
                   AND status = 'active'
                   AND cloud_instance_id = ?
                   AND organization_id = ?
                 ORDER BY last_active_at DESC, created_at ASC
                 LIMIT 1
                """,
                (normalized_cloud_instance_id, normalized_org_id),
            ).fetchone()
            if identity_row:
                sandbox_id = str(identity_row["id"] if isinstance(identity_row, Row) else identity_row[0])
        rows = conn.execute(
            """
            SELECT id, cloud_api_url, cloud_instance_id FROM sandboxes
             WHERE kind = 'organization' AND organization_id = ?
               AND status = 'active'
             ORDER BY is_legacy_default DESC, created_at ASC
            """,
            (normalized_org_id,),
        ).fetchall()
        if not sandbox_id:
            for candidate in rows:
                candidate_id = str(candidate["id"] if isinstance(candidate, Row) else candidate[0])
                candidate_cloud_row = conn.execute(
                    "SELECT value FROM sandbox_settings WHERE sandbox_id = ? AND key = 'cloud_api_url'",
                    (candidate_id,),
                ).fetchone()
                if candidate_cloud_row:
                    candidate_cloud = str(
                        candidate_cloud_row["value"] if isinstance(candidate_cloud_row, Row) else candidate_cloud_row[0]
                    )
                else:
                    candidate_cloud = str(candidate["cloud_api_url"] if isinstance(candidate, Row) else candidate[1] or "")
                candidate_instance = str(candidate["cloud_instance_id"] if isinstance(candidate, Row) else candidate[2] or "").strip()
                # cloud_instance_id + organization_id is the identity. URL
                # matching is only a legacy repair path, not a way to merge two
                # already-identified cloud deployments.
                if (
                    normalized_cloud_api_url
                    and _normalize_cloud_api_url(candidate_cloud) == normalized_cloud_api_url
                    and (not normalized_cloud_instance_id or not candidate_instance)
                ):
                    sandbox_id = candidate_id
                    break
                if not normalized_cloud_instance_id and not preferred_same_org_id:
                    candidate_session_row = conn.execute(
                        "SELECT value FROM sandbox_settings WHERE sandbox_id = ? AND key = 'cloud_session_user'",
                        (candidate_id,),
                    ).fetchone()
                    candidate_session = str(
                        candidate_session_row["value"] if isinstance(candidate_session_row, Row) else candidate_session_row[0]
                    ) if candidate_session_row else ""
                    candidate_session_org = _session_organization_id(candidate_session)
                    if candidate_session_org == normalized_org_id:
                        preferred_same_org_id = candidate_id

        if not sandbox_id:
            # If this organization already has a visible workspace with a valid
            # matching session, keep reusing it instead of creating a second
            # workspace under a possibly stale active cloud URL.
            sandbox_id = preferred_same_org_id

        if not sandbox_id:
            legacy_row = conn.execute("SELECT id FROM sandboxes WHERE id = ?", (legacy_sandbox_id,)).fetchone()
            sandbox_id = (
                legacy_sandbox_id
                if not legacy_row
                else f"{legacy_sandbox_id}_{_cloud_id_suffix(normalized_cloud_api_url)}"
            )

        row = conn.execute("SELECT id FROM sandboxes WHERE id = ?", (sandbox_id,)).fetchone()
        values = {
            "id": sandbox_id,
            "kind": "organization",
            "name": display_name,
            "status": "active",
            "cloud_api_url": normalized_cloud_api_url,
            "cloud_instance_id": normalized_cloud_instance_id,
            "organization_id": normalized_org_id,
            "organization_name": organization_name.strip() or None,
            "identity_state": "verified" if normalized_cloud_instance_id else "unverified",
            "identity_verified_at": now if normalized_cloud_instance_id else None,
            "identity_error": "",
            "local_identity_id": None,
            "is_legacy_default": 0,
            "metadata_json": json.dumps({"createdBy": "stage2_cloud_login"}, ensure_ascii=False),
            "created_at": now,
            "updated_at": now,
            "last_active_at": now,
        }
        if not row:
            _insert_sandbox(conn, values)
        else:
            conn.execute(
                """
                UPDATE sandboxes
                   SET kind = 'organization',
                       name = ?,
                       organization_id = ?,
                       organization_name = ?,
                       cloud_api_url = ?,
                       cloud_instance_id = CASE WHEN ? != '' THEN ? ELSE cloud_instance_id END,
                       identity_state = CASE WHEN ? != '' THEN 'verified' ELSE identity_state END,
                       identity_verified_at = CASE WHEN ? != '' THEN ? ELSE identity_verified_at END,
                       identity_error = CASE WHEN ? != '' THEN '' ELSE identity_error END,
                       updated_at = ?,
                       last_active_at = ?
                 WHERE id = ?
                """,
                (
                    display_name,
                    normalized_org_id,
                    organization_name.strip() or None,
                    normalized_cloud_api_url,
                    normalized_cloud_instance_id,
                    normalized_cloud_instance_id,
                    normalized_cloud_instance_id,
                    normalized_cloud_instance_id,
                    now,
                    normalized_cloud_instance_id,
                    now,
                    now,
                    sandbox_id,
                ),
            )
        if normalized_cloud_api_url:
            _write_sandbox_setting_to_conn(conn, sandbox_id, "cloud_api_url", normalized_cloud_api_url)
        conn.execute(
            """
            INSERT INTO settings(key, value)
            VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (ACTIVE_SANDBOX_SETTING_KEY, sandbox_id),
        )
        _archive_superseded_unverified_org_shells(
            conn,
            now,
            keep_sandbox_id=sandbox_id,
            organization_id=normalized_org_id,
            cloud_instance_id=normalized_cloud_instance_id,
        )
        return sandbox_id

    activated_id = str(db.run_in_transaction(_txn))
    if defer_local_draft_migration:
        row = db.fetchone("SELECT * FROM sandboxes WHERE id = ?", (activated_id,))
        if not row:
            raise RuntimeError("organization workspace activation failed")
        return _record_from_row(db, row)
    return get_active_sandbox(db)
