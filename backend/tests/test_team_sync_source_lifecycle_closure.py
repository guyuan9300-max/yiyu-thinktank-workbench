from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.services import source_lifecycle, source_registry_store, team_sync_executor  # noqa: E402


ORG_ID = "org-lifecycle"
SANDBOX_ID = "sandbox-lifecycle"
CLOUD_ID = "cloud-lifecycle"
CLIENT_ID = "client-lifecycle"
NOW = "2026-07-20T00:00:00+00:00"


class _Db:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        self.conn.execute(query, params)

    def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(query, params).fetchall())

    def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self.conn.execute(query, params).fetchone()


def _make_db() -> _Db:
    db = _Db()
    source_registry_store.ensure_schema(db)
    db.execute(
        "ALTER TABLE source_registry ADD COLUMN lifecycle_version "
        "INTEGER NOT NULL DEFAULT 1"
    )
    db.execute(
        """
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
        )
        """
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, document_id, file_name, kind, content_hash, preview_text,
            markdown_content, section_count, chunk_count, parse_status,
            organization_id, owner_user_id, department_id, department_ids_json,
            visibility_scope, content_domain, lifecycle_status, imported_at, updated_at
        ) VALUES(
            'v2-doc-1', 'doc-1', '示例仁慈基金会.md', 'markdown', 'document-hash', '预览',
            '这是不得被失效来源继续透出的正文', 1, 1, 'ready',
            ?, 'user-1', 'dept-1', '[]', 'org', 'knowledge', 'active', ?, ?
        )
        """,
        (ORG_ID, NOW, NOW),
    )
    db.execute("CREATE TABLE documents (id TEXT PRIMARY KEY)")
    db.execute("INSERT INTO documents(id) VALUES('doc-1')")
    db.execute(
        "CREATE TABLE v2_chunks (id TEXT PRIMARY KEY, v2_document_id TEXT NOT NULL)"
    )
    db.execute(
        "INSERT INTO v2_chunks(id, v2_document_id) VALUES('chunk-1', 'v2-doc-1')"
    )
    team_sync_executor.ensure_team_sync_schema(db)
    return db


def _insert_source(
    db: _Db,
    source_id: str,
    *,
    status: str = "active",
    lifecycle_version: int = 1,
    raw_reference: str = "v2-doc-1",
    source_type: str = "workbench_file",
    source_channel: str = "workbench_upload",
) -> None:
    db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, source_owner,
            client_id, project_id, user_id, org_id, sandbox_id, cloud_instance_id,
            source_time, capture_time, visibility_scope, content_hash, version_id,
            source_role, initial_confidence, raw_reference, status,
            created_at, updated_at, lifecycle_version
        ) VALUES(
            ?, ?, ?, 'user-1',
            ?, 'project-1', 'user-1', ?, ?, ?,
            ?, ?, 'org', ?, 'v1', 'client_official', 0.95,
            ?, ?, ?, ?, ?
        )
        """,
        (
            source_id,
            source_type,
            source_channel,
            CLIENT_ID,
            ORG_ID,
            SANDBOX_ID,
            CLOUD_ID,
            NOW,
            NOW,
            f"hash-{source_id}",
            raw_reference,
            status,
            NOW,
            NOW,
            lifecycle_version,
        ),
    )


def _enqueue(db: _Db) -> None:
    result = team_sync_executor.enqueue_all_unsynced(
        db,
        organization_id=ORG_ID,
        sandbox_id=SANDBOX_ID,
        cloud_instance_id=CLOUD_ID,
    )
    assert result["inserted"] >= 1


def _run_and_capture(db: _Db) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    posted: list[dict[str, Any]] = []

    def cloud_request(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        items = list(kwargs["json_body"]["items"])
        posted.extend(items)
        return {
            "accepted": [
                {"sourceId": item["sourceId"], "teamDocId": item["documentKey"]}
                for item in items
            ],
            "duplicates": [],
            "rejected": [],
        }

    result = team_sync_executor.run_team_sync_once(
        db,
        cloud_request,
        organization_id=ORG_ID,
        sandbox_id=SANDBOX_ID,
        cloud_instance_id=CLOUD_ID,
    )
    return result, posted


def test_enqueue_then_revoke_sends_close_projection_without_document_body() -> None:
    db = _make_db()
    _insert_source(db, "source-a")
    _enqueue(db)

    db.execute(
        "UPDATE source_registry SET status='revoked', lifecycle_version=2 "
        "WHERE source_id='source-a'"
    )

    result, posted = _run_and_capture(db)

    assert result["status"] == "ok"
    assert len(posted) == 1
    assert posted[0]["projectionAction"] == "close"
    assert posted[0]["closureReason"] == "queued_source_no_longer_active"
    assert posted[0]["status"] == "revoked"
    assert posted[0]["lifecycleVersion"] == 2
    assert posted[0]["v2Document"] is None


def test_active_source_generation_change_after_enqueue_fails_closed() -> None:
    db = _make_db()
    _insert_source(db, "source-a")
    _enqueue(db)

    db.execute(
        "UPDATE source_registry SET lifecycle_version=2 WHERE source_id='source-a'"
    )

    _result, posted = _run_and_capture(db)

    assert posted[0]["projectionAction"] == "close"
    assert posted[0]["closureReason"] == "lifecycle_version_changed_after_enqueue"
    assert posted[0]["enqueuedLifecycleVersion"] == 1
    assert posted[0]["lifecycleVersion"] == 2
    assert posted[0]["v2Document"] is None
    queued = db.fetchone(
        "SELECT status, enqueued_lifecycle_version, last_error "
        "FROM team_sync_state WHERE source_id='source-a'"
    )
    assert dict(queued) == {
        "status": "pending",
        "enqueued_lifecycle_version": 2,
        "last_error": "stale_generation_republish_pending",
    }


def test_any_inactive_source_for_same_v2_document_closes_whole_projection() -> None:
    db = _make_db()
    _insert_source(db, "source-a")
    _insert_source(db, "source-b")
    _enqueue(db)

    db.execute(
        "UPDATE source_registry SET status='revoked', lifecycle_version=2 "
        "WHERE source_id='source-b'"
    )

    _result, posted = _run_and_capture(db)

    assert posted
    assert {item["projectionAction"] for item in posted} == {"close"}
    assert {item["documentKey"] for item in posted} == {"v2-doc-1"}
    assert all(item["v2Document"] is None for item in posted)
    for item in posted:
        states = {entry["sourceId"]: entry for entry in item["sourceStates"]}
        assert states["source-a"] == {
            "sourceId": "source-a",
            "status": "active",
            "lifecycleVersion": 1,
        }
        assert states["source-b"] == {
            "sourceId": "source-b",
            "status": "revoked",
            "lifecycleVersion": 2,
        }
        if item["sourceId"] == "source-a":
            assert item["closureReason"] == "related_document_source_inactive"


def test_sender_posts_the_captured_three_part_scope_with_the_batch() -> None:
    db = _make_db()
    _insert_source(db, "source-a")
    _enqueue(db)
    request_body: dict[str, Any] = {}

    def cloud_request(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        request_body.update(kwargs["json_body"])
        return {
            "accepted": [{"sourceId": "source-a", "teamDocId": "v2-doc-1"}],
            "duplicates": [],
            "rejected": [],
        }

    team_sync_executor.run_team_sync_once(
        db,
        cloud_request,
        organization_id=ORG_ID,
        sandbox_id=SANDBOX_ID,
        cloud_instance_id=CLOUD_ID,
    )

    assert request_body["scope"] == {
        "organizationId": ORG_ID,
        "sandboxId": SANDBOX_ID,
        "cloudInstanceId": CLOUD_ID,
    }


def test_worker_hydrates_only_selected_batch_and_pauses_scope_on_cloud_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _make_db()
    _insert_source(db, "source-a")
    _insert_source(db, "source-b")
    _enqueue(db)
    db.execute("DELETE FROM team_source_document_lineage")
    db.execute("DELETE FROM team_document_membership")

    def fail_if_full_refresh_runs(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("background worker must not rebuild all lineage rows")

    monkeypatch.setattr(
        team_sync_executor,
        "refresh_source_document_lineage",
        fail_if_full_refresh_runs,
    )

    class _NotFound(RuntimeError):
        status_code = 404

    def cloud_request(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise _NotFound("unsupported")

    result = team_sync_executor.run_team_sync_once(
        db,
        cloud_request,
        batch_size=1,
        organization_id=ORG_ID,
        sandbox_id=SANDBOX_ID,
        cloud_instance_id=CLOUD_ID,
    )

    assert result["status"] == "cloud_unsupported"
    statuses = db.fetchall(
        "SELECT source_id, status FROM team_sync_state ORDER BY source_id"
    )
    assert [dict(row) for row in statuses] == [
        {"source_id": "source-a", "status": "cloud_unsupported"},
        {"source_id": "source-b", "status": "cloud_unsupported"},
    ]
    assert db.fetchone(
        "SELECT COUNT(*) AS n FROM team_source_document_lineage"
    )["n"] == 1


def test_synced_source_revoke_requeues_close_in_the_same_authoritative_write() -> None:
    db = _make_db()
    _insert_source(db, "source-a")
    _enqueue(db)
    first_result, first_payloads = _run_and_capture(db)
    assert first_result["status"] == "ok"
    assert first_payloads[0]["projectionAction"] == "upsert"
    assert db.fetchone(
        "SELECT status FROM team_sync_state WHERE source_id='source-a'"
    )["status"] == "synced"

    with db.conn:
        changed = source_lifecycle.revoke_active_source_in_transaction(
            db.conn,
            source_id="source-a",
            expected_lifecycle_version=1,
            revoked_at=NOW,
            revoked_by="user-1",
            revoke_reason="opposition_test",
            command_id="command-revoke-after-sync",
        )
        assert changed == 1

    queued = db.fetchone(
        "SELECT status, enqueued_lifecycle_version FROM team_sync_state "
        "WHERE source_id='source-a'"
    )
    assert dict(queued) == {"status": "pending", "enqueued_lifecycle_version": 2}
    second_result, second_payloads = _run_and_capture(db)
    assert second_result["status"] == "ok"
    assert second_payloads[0]["projectionAction"] == "close"
    assert second_payloads[0]["lifecycleVersion"] == 2
    assert second_payloads[0]["v2Document"] is None


def test_canonical_lineage_unifies_v2_legacy_and_chunk_references() -> None:
    db = _make_db()
    _insert_source(db, "source-v2", raw_reference="v2-doc-1")
    _insert_source(db, "source-legacy", raw_reference="doc-1")
    _insert_source(db, "source-chunk", raw_reference="chunk-1")
    _enqueue(db)

    _result, payloads = _run_and_capture(db)

    assert {item["documentKey"] for item in payloads} == {"v2-doc-1"}
    for item in payloads:
        assert {state["sourceId"] for state in item["sourceStates"]} == {
            "source-v2",
            "source-legacy",
            "source-chunk",
        }
        assert item["membershipCount"] == 3
        assert item["membershipRevision"] >= 1
        assert len(item["membershipHash"]) == 64


def test_canonical_lineage_groups_chat_sources_by_stable_message_reference() -> None:
    db = _make_db()
    _insert_source(
        db,
        "source-chat-a",
        raw_reference="message-1",
        source_type="oral_claim",
        source_channel="workspace_chat",
    )
    _insert_source(
        db,
        "source-chat-b",
        raw_reference="message-1",
        source_type="oral_claim",
        source_channel="workspace_chat",
    )
    _enqueue(db)

    _result, payloads = _run_and_capture(db)

    assert {item["documentKey"] for item in payloads} == {"message:message-1"}
    assert all(item["membershipCount"] == 2 for item in payloads)
    assert all(
        {state["sourceId"] for state in item["sourceStates"]}
        == {"source-chat-a", "source-chat-b"}
        for item in payloads
    )


def test_supersede_version_advances_generation_and_reopens_close_outbox() -> None:
    db = _make_db()
    _insert_source(db, "source-old")
    _insert_source(db, "source-new")
    _enqueue(db)
    db.execute(
        "UPDATE team_sync_state SET status='synced', synced_at=? "
        "WHERE source_id='source-old'",
        (NOW,),
    )

    source_registry_store.supersede_version(db, "source-old", "source-new")

    old = db.fetchone(
        "SELECT status, lifecycle_version FROM source_registry "
        "WHERE source_id='source-old'"
    )
    queued = db.fetchone(
        "SELECT status, enqueued_lifecycle_version FROM team_sync_state "
        "WHERE source_id='source-old'"
    )
    new = db.fetchone(
        "SELECT prev_version_id FROM source_registry WHERE source_id='source-new'"
    )
    assert dict(old) == {"status": "superseded", "lifecycle_version": 2}
    assert dict(queued) == {"status": "pending", "enqueued_lifecycle_version": 2}
    assert new["prev_version_id"] == "source-old"
