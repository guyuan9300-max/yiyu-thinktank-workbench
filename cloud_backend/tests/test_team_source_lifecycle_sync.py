from __future__ import annotations

import json
import hashlib
import sqlite3
from typing import Any, Callable

from app.services.team_source_lifecycle_sync import (
    apply_team_source_sync_batch,
    ensure_team_source_sync_schema,
)


ORG_ID = "org-lifecycle"
SANDBOX_ID = "sandbox-lifecycle"
CLOUD_ID = "cloud-lifecycle"
DOCUMENT_KEY = "v2-doc-1"


class _Db:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        self.conn.execute(query, params)
        self.conn.commit()

    def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self.conn.execute(query, params).fetchone()

    def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(query, params).fetchall())

    def run_in_transaction(self, callback: Callable[[sqlite3.Connection], Any], mode: str = "IMMEDIATE") -> Any:
        self.conn.execute(f"BEGIN {mode}")
        try:
            result = callback(self.conn)
            self.conn.commit()
            return result
        except Exception:
            self.conn.rollback()
            raise


def _payload(
    *,
    status: str,
    lifecycle_version: int,
    action: str,
    body: str | None,
    source_states: list[dict[str, Any]] | None = None,
    membership_revision: int = 1,
) -> dict[str, Any]:
    states = source_states or [
        {
            "sourceId": "source-a",
            "status": status,
            "lifecycleVersion": lifecycle_version,
        }
    ]
    member_ids = sorted(str(state["sourceId"]) for state in states)
    return {
        "sourceId": "source-a",
        "clientId": "client-lifecycle",
        "orgId": ORG_ID,
        "documentKey": DOCUMENT_KEY,
        "status": status,
        "lifecycleVersion": lifecycle_version,
        "projectionAction": action,
        "closureReason": "queued_source_no_longer_active" if action == "close" else None,
        "sourceStates": states,
        "membershipRevision": membership_revision,
        "membershipCount": len(member_ids),
        "membershipHash": hashlib.sha256(
            json.dumps(member_ids, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest(),
        "v2Document": (
            {
                "id": DOCUMENT_KEY,
                "fileName": "示例仁慈基金会.md",
                "markdownContent": body,
            }
            if body is not None
            else None
        ),
    }


def _apply(db: _Db, item: dict[str, Any]) -> dict[str, Any]:
    return apply_team_source_sync_batch(
        db,
        organization_id=ORG_ID,
        sandbox_id=SANDBOX_ID,
        cloud_instance_id=CLOUD_ID,
        items=[item],
    )


def test_repeated_tombstone_is_idempotent_and_keeps_body_removed() -> None:
    db = _Db()
    ensure_team_source_sync_schema(db)
    first = _apply(
        db,
        _payload(status="active", lifecycle_version=1, action="upsert", body="旧正文"),
    )
    tombstone = _payload(
        status="revoked",
        lifecycle_version=2,
        action="close",
        body=None,
    )
    closed = _apply(db, tombstone)
    replay = _apply(db, tombstone)

    assert len(first["accepted"]) == 1
    assert len(closed["accepted"]) == 1
    assert replay["accepted"] == []
    assert replay["duplicates"] == [
        {"sourceId": "source-a", "teamDocId": DOCUMENT_KEY}
    ]
    source_rows = db.fetchall("SELECT * FROM team_source_lifecycle_mirror")
    assert len(source_rows) == 1
    assert source_rows[0]["status"] == "revoked"
    assert source_rows[0]["lifecycle_version"] == 2
    projection = db.fetchone(
        "SELECT * FROM team_document_projection_mirror WHERE document_key=?",
        (DOCUMENT_KEY,),
    )
    assert projection is not None
    assert projection["projection_status"] == "closed"
    assert projection["document_payload_json"] is None
    assert json.loads(projection["lifecycle_vector_json"]) == {"source-a": 2}


def test_old_active_generation_cannot_revive_newer_remote_tombstone() -> None:
    db = _Db()
    ensure_team_source_sync_schema(db)
    _apply(
        db,
        _payload(status="active", lifecycle_version=1, action="upsert", body="旧正文"),
    )
    _apply(
        db,
        _payload(status="revoked", lifecycle_version=2, action="close", body=None),
    )

    stale = _apply(
        db,
        _payload(
            status="active",
            lifecycle_version=1,
            action="upsert",
            body="迟到的旧正文，不得复活",
        ),
    )

    assert stale["accepted"] == []
    assert stale["duplicates"] == [
        {"sourceId": "source-a", "teamDocId": DOCUMENT_KEY}
    ]
    source = db.fetchone(
        "SELECT status, lifecycle_version FROM team_source_lifecycle_mirror "
        "WHERE source_id='source-a'"
    )
    assert source is not None
    assert (source["status"], source["lifecycle_version"]) == ("revoked", 2)
    projection = db.fetchone(
        "SELECT projection_status, document_payload_json "
        "FROM team_document_projection_mirror WHERE document_key=?",
        (DOCUMENT_KEY,),
    )
    assert projection is not None
    assert projection["projection_status"] == "closed"
    assert projection["document_payload_json"] is None


def test_active_metadata_only_source_remains_compatible_without_fake_body() -> None:
    db = _Db()
    ensure_team_source_sync_schema(db)

    result = _apply(
        db,
        _payload(status="active", lifecycle_version=1, action="upsert", body=None),
    )

    assert result["accepted"] == [
        {"sourceId": "source-a", "teamDocId": DOCUMENT_KEY}
    ]
    projection = db.fetchone(
        "SELECT projection_status, document_payload_json "
        "FROM team_document_projection_mirror WHERE document_key=?",
        (DOCUMENT_KEY,),
    )
    assert projection is not None
    assert projection["projection_status"] == "active"
    assert projection["document_payload_json"] is None


def test_protocol_rejects_unknown_status_and_envelope_vector_mismatch() -> None:
    db = _Db()
    ensure_team_source_sync_schema(db)

    illegal = _payload(
        status="zombie",
        lifecycle_version=1,
        action="close",
        body=None,
    )
    mismatch = _payload(
        status="active",
        lifecycle_version=1,
        action="upsert",
        body="正文",
    )
    mismatch["sourceStates"][0]["lifecycleVersion"] = 2

    illegal_result = _apply(db, illegal)
    mismatch_result = _apply(db, mismatch)

    assert illegal_result["accepted"] == []
    assert illegal_result["rejected"][0]["reason"] == "unsupported source status"
    assert mismatch_result["accepted"] == []
    assert mismatch_result["rejected"][0]["reason"] == (
        "item lifecycle envelope must match its sourceStates entry"
    )


def test_protocol_rejects_a_vector_that_omits_a_known_document_member() -> None:
    db = _Db()
    ensure_team_source_sync_schema(db)
    two_sources = [
        {"sourceId": "source-a", "status": "active", "lifecycleVersion": 1},
        {"sourceId": "source-b", "status": "active", "lifecycleVersion": 1},
    ]
    first = _payload(
        status="active",
        lifecycle_version=1,
        action="upsert",
        body="正文",
        source_states=two_sources,
    )
    assert _apply(db, first)["accepted"]

    incomplete = _payload(
        status="active",
        lifecycle_version=2,
        action="upsert",
        body="遗漏 source-b 的正文",
        source_states=[
            {"sourceId": "source-a", "status": "active", "lifecycleVersion": 2}
        ],
        membership_revision=2,
    )
    result = _apply(db, incomplete)

    assert result["accepted"] == []
    assert result["duplicates"] == []
    assert result["rejected"][0]["reason"] == "sourceStates omits a known document member"
