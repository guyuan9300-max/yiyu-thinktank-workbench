from __future__ import annotations

import sys
import sqlite3
from pathlib import Path
from typing import Any

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.services import source_registry_store, team_sync_executor  # noqa: E402


@pytest.fixture(autouse=True)
def _business_logic_tests_use_a_prevalidated_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recording fake below is not a SQLite schema-inspection double.

    Runtime structure verification has its own real-SQLite suite.  These tests
    stay focused on organization/sandbox query scoping.
    """

    monkeypatch.setattr(team_sync_executor, "require_team_sync_schema", lambda _db: None)


class _RecordingDb:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.fetchall_calls: list[tuple[str, tuple[Any, ...]]] = []
        self.execute_calls: list[tuple[str, tuple[Any, ...]]] = []

    def fetchall(
        self,
        query: str,
        params: tuple[Any, ...] = (),
    ) -> list[dict[str, Any]]:
        self.fetchall_calls.append((query, params))
        return self.rows

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        self.execute_calls.append((query, params))


class _SqliteDb:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    def executescript(self, sql: str) -> None:
        self.conn.executescript(sql)

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        self.conn.execute(query, params)

    def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(query, params).fetchall())

    def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self.conn.execute(query, params).fetchone()


def _normalized_sql(query: str) -> str:
    return " ".join(query.split())


def test_run_team_sync_once_selects_only_captured_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _RecordingDb([{"source_id": "source-a"}])
    monkeypatch.setattr(
        team_sync_executor,
        "_build_sync_payload",
        lambda *_args, **_kwargs: {"sourceId": "source-a", "orgId": "org-a"},
    )
    posted: list[dict[str, Any]] = []

    def cloud_request(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        posted.extend(kwargs["json_body"]["items"])
        return {
            "accepted": [{"sourceId": "source-a", "teamDocId": "team-a"}],
            "duplicates": [],
            "rejected": [],
        }

    result = team_sync_executor.run_team_sync_once(
        db,
        cloud_request,
        organization_id="org-a",
        sandbox_id="sandbox-a",
        cloud_instance_id="cloud-a",
        batch_size=20,
    )

    select_query, select_params = next(
        (query, params)
        for query, params in db.fetchall_calls
        if "FROM team_sync_state" in query
    )
    assert "organization_id = ?" in _normalized_sql(select_query)
    assert select_params == (
        team_sync_executor.MAX_ATTEMPTS,
        "org-a",
        "sandbox-a",
        "cloud-a",
        20,
    )
    assert posted == [{"sourceId": "source-a", "orgId": "org-a"}]
    assert result["count"] == 1
    update_queries = [
        _normalized_sql(query)
        for query, _params in db.execute_calls
        if "UPDATE team_sync_state" in query and "WHERE source_id = ?" in query
    ]
    assert update_queries
    assert all("organization_id = ?" in query for query in update_queries)
    assert all("sandbox_id = ?" in query for query in update_queries)
    assert all("cloud_instance_id = ?" in query for query in update_queries)


def test_enqueue_and_stats_are_filtered_to_captured_organization() -> None:
    enqueue_db = _RecordingDb(
        [
            {
                "source_id": "source-a",
                "client_id": "client-a",
                "organization_id": "org-a",
                "sandbox_id": "sandbox-a",
                "cloud_instance_id": "cloud-a",
                "content_hash": "hash-a",
            }
        ]
    )
    result = team_sync_executor.enqueue_all_unsynced(
        enqueue_db,
        organization_id="org-a",
        sandbox_id="sandbox-a",
        cloud_instance_id="cloud-a",
    )
    enqueue_query, enqueue_params = next(
        (query, params)
        for query, params in enqueue_db.fetchall_calls
        if "FROM source_registry" in query
    )
    assert "sr.org_id = ?" in _normalized_sql(enqueue_query)
    assert "sr.sandbox_id = ?" in _normalized_sql(enqueue_query)
    assert "sr.cloud_instance_id = ?" in _normalized_sql(enqueue_query)
    assert enqueue_params == (
        "sandbox-a",
        "cloud-a",
        "org-a",
        "org-a",
        "sandbox-a",
        "cloud-a",
    )
    assert result == {"inserted": 1, "total_scanned": 1}

    stats_db = _RecordingDb([{"status": "pending", "n": 2}])
    stats = team_sync_executor.get_sync_stats(
        stats_db,
        organization_id="org-a",
        sandbox_id="sandbox-a",
        cloud_instance_id="cloud-a",
    )
    stats_query, stats_params = next(
        (query, params)
        for query, params in stats_db.fetchall_calls
        if "GROUP BY status" in query
    )
    assert "organization_id = ?" in _normalized_sql(stats_query)
    assert "sandbox_id = ?" in _normalized_sql(stats_query)
    assert "cloud_instance_id = ?" in _normalized_sql(stats_query)
    assert stats_params == ("org-a", "sandbox-a", "cloud-a")
    assert stats == {"pending": 2, "synced": 0, "failed": 0, "total": 2}


def test_retry_failed_syncs_is_scope_bound_and_rebinds_current_lifecycle() -> None:
    db = _RecordingDb(
        [
            {
                "source_id": "source-a",
                "lifecycle_version": 7,
            }
        ]
    )

    result = team_sync_executor.retry_failed_syncs(
        db,
        organization_id="org-a",
        sandbox_id="sandbox-a",
        cloud_instance_id="cloud-a",
    )

    select_query, select_params = next(
        (query, params)
        for query, params in db.fetchall_calls
        if "FROM team_sync_state" in query
    )
    normalized_select = _normalized_sql(select_query)
    assert "tss.status='failed'" in normalized_select
    assert "tss.enqueued_lifecycle_version !=" in normalized_select
    assert "tss.organization_id=?" in normalized_select
    assert "tss.sandbox_id=?" in normalized_select
    assert "tss.cloud_instance_id=?" in normalized_select
    assert select_params == ("org-a", "sandbox-a", "cloud-a")

    update_query, update_params = next(
        (query, params)
        for query, params in db.execute_calls
        if "UPDATE team_sync_state" in query
    )
    normalized_update = _normalized_sql(update_query)
    assert "status='pending'" in normalized_update
    assert "attempts=0" in normalized_update
    assert "enqueued_lifecycle_version=?" in normalized_update
    assert "organization_id=?" in normalized_update
    assert "sandbox_id=?" in normalized_update
    assert "cloud_instance_id=?" in normalized_update
    assert update_params[0] == 7
    assert update_params[2:] == (
        "source-a",
        7,
        "org-a",
        "sandbox-a",
        "cloud-a",
    )
    assert result == {"retried": 1}


def test_activate_enqueue_binds_the_current_source_generation() -> None:
    db = _SqliteDb()
    db.executescript(
        """
        CREATE TABLE source_registry(
            source_id TEXT PRIMARY KEY,
            client_id TEXT,
            org_id TEXT,
            sandbox_id TEXT,
            cloud_instance_id TEXT,
            content_hash TEXT,
            visibility_scope TEXT,
            status TEXT,
            lifecycle_version INTEGER NOT NULL
        );
        CREATE TABLE team_sync_state(
            source_id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            cloud_instance_id TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL,
            last_error TEXT NOT NULL,
            cloud_team_doc_id TEXT,
            enqueued_lifecycle_version INTEGER NOT NULL,
            synced_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO source_registry VALUES(
            'source-a', 'client-a', 'org-a', 'sandbox-a', 'cloud-a',
            'hash-a', 'org', 'active', 2
        );
        INSERT INTO team_sync_state VALUES(
            'source-a', 'client-a', 'org-a', 'sandbox-a', 'cloud-a',
            'hash-a', 'synced', 1, '', 'team-a', 1,
            '2026-07-25T00:00:00+00:00',
            '2026-07-25T00:00:00+00:00',
            '2026-07-25T00:00:00+00:00'
        );
        """
    )

    assert source_registry_store.enqueue_active_source_sync_in_transaction(
        db.conn,
        source_id="source-a",
    )
    row = db.fetchone(
        "SELECT status, attempts, last_error, synced_at, "
        "enqueued_lifecycle_version FROM team_sync_state WHERE source_id='source-a'"
    )
    assert dict(row) == {
        "status": "pending",
        "attempts": 0,
        "last_error": "",
        "synced_at": None,
        "enqueued_lifecycle_version": 2,
    }


@pytest.mark.parametrize(
    ("operation", "missing_field"),
    [
        (
            lambda db: team_sync_executor.enqueue_all_unsynced(
                db,
                organization_id="",
                sandbox_id="sandbox-a",
                cloud_instance_id="cloud-a",
            ),
            "organization_id",
        ),
        (
            lambda db: team_sync_executor.get_sync_stats(
                db,
                organization_id="org-a",
                sandbox_id=" ",
                cloud_instance_id="cloud-a",
            ),
            "sandbox_id",
        ),
        (
            lambda db: team_sync_executor.run_team_sync_once(
                db,
                lambda *_args, **_kwargs: {},
                organization_id="org-a",
                sandbox_id="sandbox-a",
                cloud_instance_id="",
            ),
            "cloud_instance_id",
        ),
        (
            lambda db: team_sync_executor.retry_failed_syncs(
                db,
                organization_id="org-a",
                sandbox_id="",
                cloud_instance_id="cloud-a",
            ),
            "sandbox_id",
        ),
    ],
)
def test_team_sync_operations_fail_closed_without_full_scope(
    operation: Any,
    missing_field: str,
) -> None:
    with pytest.raises(ValueError, match=missing_field):
        operation(_RecordingDb([]))


def test_team_sync_does_not_post_empty_or_cross_org_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for payload in (None, {"sourceId": "source-a", "orgId": "org-b"}):
        db = _RecordingDb([{"source_id": "source-a"}])
        monkeypatch.setattr(
            team_sync_executor,
            "_build_sync_payload",
            lambda *_args, _payload=payload, **_kwargs: _payload,
        )

        def should_not_post(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise AssertionError("invalid or empty payload batch must not be posted")

        result = team_sync_executor.run_team_sync_once(
            db,
            should_not_post,
            organization_id="org-a",
            sandbox_id="sandbox-a",
            cloud_instance_id="cloud-a",
        )

        assert result == {"status": "no_valid_payloads", "count": 0, "invalid": 1}
        invalid_updates = [
            (_normalized_sql(query), params)
            for query, params in db.execute_calls
            if "invalid_team_sync_payload" in params
        ]
        assert len(invalid_updates) == 1
        assert "organization_id = ?" in invalid_updates[0][0]
        assert "sandbox_id = ?" in invalid_updates[0][0]
        assert "cloud_instance_id = ?" in invalid_updates[0][0]
        assert invalid_updates[0][1][-3:] == ("org-a", "sandbox-a", "cloud-a")


def test_real_database_select_post_update_and_document_join_stay_in_one_org() -> None:
    db = _SqliteDb()
    db.executescript(
        """
        CREATE TABLE source_registry (
            source_id TEXT PRIMARY KEY,
            source_type TEXT NOT NULL,
            source_channel TEXT NOT NULL,
            source_owner TEXT,
            client_id TEXT,
            user_id TEXT,
            org_id TEXT,
            sandbox_id TEXT NOT NULL DEFAULT '',
            cloud_instance_id TEXT NOT NULL DEFAULT '',
            source_time TEXT,
            capture_time TEXT NOT NULL,
            visibility_scope TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            version_id TEXT,
            source_role TEXT,
            initial_confidence REAL,
            raw_reference TEXT,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE v2_documents (
            id TEXT PRIMARY KEY,
            document_id TEXT,
            file_name TEXT,
            kind TEXT,
            content_hash TEXT,
            preview_text TEXT,
            markdown_content TEXT,
            section_count INTEGER,
            chunk_count INTEGER,
            parse_status TEXT,
            organization_id TEXT,
            owner_user_id TEXT,
            department_id TEXT,
            department_ids_json TEXT,
            visibility_scope TEXT,
            content_domain TEXT,
            lifecycle_status TEXT,
            imported_at TEXT,
            updated_at TEXT
        );
        """
    )
    now = "2026-07-16T00:00:00+00:00"
    source_values = (
        "manual",
        "upload",
        "owner",
        "client",
        "user",
        now,
        now,
        "org",
        "v1",
        "member",
        1.0,
        "shared-doc",
        "active",
        now,
        now,
    )
    for source_id, org_id, sandbox_id, cloud_instance_id, content_hash in (
        ("source-a", "org-a", "sandbox-a", "cloud-a", "hash-a"),
        ("source-b", "org-b", "sandbox-b", "cloud-b", "hash-b"),
    ):
        db.execute(
            """
            INSERT INTO source_registry(
                source_id, source_type, source_channel, source_owner, client_id,
                user_id, org_id, sandbox_id, cloud_instance_id,
                source_time, capture_time, visibility_scope,
                content_hash, version_id, source_role, initial_confidence,
                raw_reference, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source_id,
                *source_values[:5],
                org_id,
                sandbox_id,
                cloud_instance_id,
                *source_values[5:8],
                content_hash,
                *source_values[8:],
            ),
        )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, document_id, file_name, kind, content_hash, preview_text,
            markdown_content, section_count, chunk_count, parse_status,
            organization_id, owner_user_id, department_id, department_ids_json,
            visibility_scope, content_domain, lifecycle_status, imported_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "shared-doc", "doc-b", "org-b.md", "markdown", "doc-hash-b",
            "B preview", "B secret body", 1, 1, "ready", "org-b", "user-b",
            "dept-b", "[]", "org", "knowledge", "active", now, now,
        ),
    )
    team_sync_executor.ensure_team_sync_schema(db)
    for source_id, org_id, sandbox_id, cloud_instance_id, content_hash in (
        ("source-a", "org-a", "sandbox-a", "cloud-a", "hash-a"),
        ("source-b", "org-b", "sandbox-b", "cloud-b", "hash-b"),
    ):
        db.execute(
            """
            INSERT INTO team_sync_state(
                source_id, client_id, organization_id, sandbox_id, cloud_instance_id, content_hash,
                status, attempts, last_error, created_at, updated_at
            ) VALUES (?, 'client', ?, ?, ?, ?, 'pending', 0, '', ?, ?)
            """,
            (source_id, org_id, sandbox_id, cloud_instance_id, content_hash, now, now),
        )

    posted: list[dict[str, Any]] = []

    def cloud_request(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        posted.extend(kwargs["json_body"]["items"])
        return {
            "accepted": [{"sourceId": "source-a", "teamDocId": "team-a"}],
            "duplicates": [],
            "rejected": [],
        }

    result = team_sync_executor.run_team_sync_once(
        db,
        cloud_request,
        organization_id="org-a",
        sandbox_id="sandbox-a",
        cloud_instance_id="cloud-a",
    )

    assert result["count"] == 1
    assert [item["sourceId"] for item in posted] == ["source-a"]
    assert posted[0]["v2Document"] is None
    states = {
        row["source_id"]: row["status"]
        for row in db.fetchall("SELECT source_id, status FROM team_sync_state")
    }
    assert states == {"source-a": "synced", "source-b": "pending"}


def test_same_org_different_sandbox_and_cloud_instance_do_not_share_queue_post_or_stats() -> None:
    db = _SqliteDb()
    db.executescript(
        """
        CREATE TABLE sandboxes (
            id TEXT PRIMARY KEY,
            cloud_instance_id TEXT NOT NULL,
            organization_id TEXT
        );
        CREATE TABLE clients (
            id TEXT PRIMARY KEY,
            sandbox_id TEXT NOT NULL
        );
        CREATE TABLE v2_documents (
            id TEXT PRIMARY KEY,
            document_id TEXT,
            file_name TEXT,
            kind TEXT,
            content_hash TEXT,
            preview_text TEXT,
            markdown_content TEXT,
            section_count INTEGER,
            chunk_count INTEGER,
            parse_status TEXT,
            organization_id TEXT,
            owner_user_id TEXT,
            department_id TEXT,
            department_ids_json TEXT,
            visibility_scope TEXT,
            content_domain TEXT,
            lifecycle_status TEXT,
            imported_at TEXT,
            updated_at TEXT
        );
        INSERT INTO sandboxes(id, cloud_instance_id, organization_id)
        VALUES
            ('sandbox-a', 'cloud-a', 'shared-org'),
            ('sandbox-b', 'cloud-b', 'shared-org');
        INSERT INTO clients(id, sandbox_id)
        VALUES
            ('client-a', 'sandbox-a'),
            ('client-b', 'sandbox-b');
        """
    )
    source_registry_store.ensure_schema(db)
    team_sync_executor.ensure_team_sync_schema(db)

    source_a = source_registry_store.register_source(
        db,
        source_type="manual",
        source_channel="test",
        client_id="client-a",
        org_id="shared-org",
        sandbox_id="sandbox-a",
        cloud_instance_id="cloud-a",
        content="A",
    )
    source_b = source_registry_store.register_source(
        db,
        source_type="manual",
        source_channel="test",
        client_id="client-b",
        org_id="shared-org",
        sandbox_id="sandbox-b",
        cloud_instance_id="cloud-b",
        content="B",
    )

    posted: list[dict[str, Any]] = []

    def cloud_request(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        posted.extend(kwargs["json_body"]["items"])
        return {
            "accepted": [{"sourceId": source_a, "teamDocId": "team-a"}],
            "duplicates": [],
            "rejected": [],
        }

    result = team_sync_executor.run_team_sync_once(
        db,
        cloud_request,
        organization_id="shared-org",
        sandbox_id="sandbox-a",
        cloud_instance_id="cloud-a",
    )

    assert result["count"] == 1
    assert [item["sourceId"] for item in posted] == [source_a]
    states = {
        row["source_id"]: (row["sandbox_id"], row["cloud_instance_id"], row["status"])
        for row in db.fetchall(
            "SELECT source_id, sandbox_id, cloud_instance_id, status FROM team_sync_state"
        )
    }
    assert states == {
        source_a: ("sandbox-a", "cloud-a", "synced"),
        source_b: ("sandbox-b", "cloud-b", "pending"),
    }
    assert team_sync_executor.get_sync_stats(
        db,
        organization_id="shared-org",
        sandbox_id="sandbox-a",
        cloud_instance_id="cloud-a",
    ) == {"pending": 0, "synced": 1, "failed": 0, "total": 1}
    assert team_sync_executor.get_sync_stats(
        db,
        organization_id="shared-org",
        sandbox_id="sandbox-b",
        cloud_instance_id="cloud-b",
    ) == {"pending": 1, "synced": 0, "failed": 0, "total": 1}


def test_legacy_scope_columns_are_added_and_backfilled_only_from_client_ownership() -> None:
    db = _SqliteDb()
    db.executescript(
        """
        CREATE TABLE sandboxes (
            id TEXT PRIMARY KEY,
            cloud_instance_id TEXT NOT NULL,
            organization_id TEXT
        );
        CREATE TABLE clients (
            id TEXT PRIMARY KEY,
            sandbox_id TEXT NOT NULL
        );
        CREATE TABLE source_registry (
            source_id TEXT PRIMARY KEY,
            source_type TEXT NOT NULL,
            source_channel TEXT NOT NULL,
            source_owner TEXT,
            client_id TEXT,
            project_id TEXT,
            user_id TEXT,
            org_id TEXT,
            source_time TEXT,
            capture_time TEXT NOT NULL,
            visibility_scope TEXT NOT NULL DEFAULT 'org',
            content_hash TEXT NOT NULL,
            version_id TEXT,
            prev_version_id TEXT,
            source_role TEXT,
            initial_confidence REAL,
            raw_reference TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE team_sync_state (
            source_id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            cloud_team_doc_id TEXT,
            synced_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO sandboxes(id, cloud_instance_id, organization_id)
        VALUES
            ('sandbox-a', 'cloud-a', 'shared-org'),
            ('sandbox-b', 'cloud-b', 'shared-org');
        INSERT INTO clients(id, sandbox_id)
        VALUES ('client-a', 'sandbox-a');
        INSERT INTO source_registry(
            source_id, source_type, source_channel, client_id, org_id,
            capture_time, visibility_scope, content_hash, status, created_at, updated_at
        ) VALUES
            ('owned-source', 'manual', 'test', 'client-a', 'shared-org',
             '2026-07-16T00:00:00Z', 'org', 'hash-a', 'active',
             '2026-07-16T00:00:00Z', '2026-07-16T00:00:00Z'),
            ('unowned-source', 'manual', 'test', 'missing-client', 'shared-org',
             '2026-07-16T00:00:00Z', 'org', 'hash-b', 'active',
             '2026-07-16T00:00:00Z', '2026-07-16T00:00:00Z');
        INSERT INTO team_sync_state(
            source_id, client_id, organization_id, content_hash,
            status, attempts, last_error, created_at, updated_at
        ) VALUES
            ('owned-source', 'client-a', 'shared-org', 'hash-a',
             'pending', 0, '', '2026-07-16T00:00:00Z', '2026-07-16T00:00:00Z'),
            ('unowned-source', 'missing-client', 'shared-org', 'hash-b',
             'pending', 0, '', '2026-07-16T00:00:00Z', '2026-07-16T00:00:00Z');
        """
    )

    source_registry_store.ensure_schema(db)
    team_sync_executor.ensure_team_sync_schema(db)

    source_columns = {
        row["name"] for row in db.fetchall("PRAGMA table_info(source_registry)")
    }
    state_columns = {
        row["name"] for row in db.fetchall("PRAGMA table_info(team_sync_state)")
    }
    assert {"sandbox_id", "cloud_instance_id"} <= source_columns
    assert {"sandbox_id", "cloud_instance_id"} <= state_columns

    source_scopes = {
        row["source_id"]: (row["sandbox_id"], row["cloud_instance_id"])
        for row in db.fetchall(
            "SELECT source_id, sandbox_id, cloud_instance_id FROM source_registry"
        )
    }
    state_scopes = {
        row["source_id"]: (row["sandbox_id"], row["cloud_instance_id"])
        for row in db.fetchall(
            "SELECT source_id, sandbox_id, cloud_instance_id FROM team_sync_state"
        )
    }
    assert source_scopes == {
        "owned-source": ("sandbox-a", "cloud-a"),
        "unowned-source": ("", ""),
    }
    assert state_scopes == source_scopes
