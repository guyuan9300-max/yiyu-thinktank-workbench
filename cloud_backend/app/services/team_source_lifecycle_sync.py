"""Apply local source lifecycle snapshots to the cloud document projection.

The source generation vector is authoritative.  A lower generation can never
overwrite a higher one, and a close action wins over an upsert at the same
vector.  This keeps delayed retries from reviving a document after revocation.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Callable


SOURCE_STATUSES = {"active", "revoked", "superseded", "purged"}
TERMINAL_SOURCE_STATUSES = SOURCE_STATUSES - {"active"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_scope(
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
) -> tuple[str, str, str]:
    scope = tuple(
        str(value or "").strip()
        for value in (organization_id, sandbox_id, cloud_instance_id)
    )
    if not all(scope):
        raise ValueError("organization_id, sandbox_id and cloud_instance_id are required")
    return scope  # type: ignore[return-value]


def ensure_team_source_sync_schema(db: Any) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS team_source_lifecycle_mirror (
            organization_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            cloud_instance_id TEXT NOT NULL,
            document_key TEXT NOT NULL,
            source_id TEXT NOT NULL,
            status TEXT NOT NULL,
            lifecycle_version INTEGER NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(
                organization_id, sandbox_id, cloud_instance_id,
                document_key, source_id
            )
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS team_document_projection_mirror (
            organization_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            cloud_instance_id TEXT NOT NULL,
            document_key TEXT NOT NULL,
            client_id TEXT NOT NULL DEFAULT '',
            projection_status TEXT NOT NULL,
            lifecycle_vector_json TEXT NOT NULL,
            document_payload_json TEXT,
            closure_reason TEXT,
            membership_revision INTEGER NOT NULL DEFAULT 1,
            membership_hash TEXT NOT NULL DEFAULT '',
            membership_count INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(
                organization_id, sandbox_id, cloud_instance_id, document_key
            )
        )
        """
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_team_source_lifecycle_document "
        "ON team_source_lifecycle_mirror("
        "organization_id, sandbox_id, cloud_instance_id, document_key)"
    )
    columns = {
        str(row["name"] if hasattr(row, "keys") else row[1])
        for row in db.fetchall("PRAGMA table_info(team_document_projection_mirror)")
    }
    for name, definition in (
        ("client_id", "TEXT NOT NULL DEFAULT ''"),
        ("membership_revision", "INTEGER NOT NULL DEFAULT 1"),
        ("membership_hash", "TEXT NOT NULL DEFAULT ''"),
        ("membership_count", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in columns:
            db.execute(
                f"ALTER TABLE team_document_projection_mirror "
                f"ADD COLUMN {name} {definition}"
            )


def ensure_team_sync_scope_binding_schema(db: Any) -> None:
    """Server-owned allow-list; request payloads can never create bindings."""
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS team_sync_scope_bindings (
            organization_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            cloud_instance_id TEXT NOT NULL,
            status TEXT NOT NULL,
            PRIMARY KEY(organization_id, sandbox_id, cloud_instance_id)
        )
        """
    )


def _scope_binding_is_active(conn: Any, scope: tuple[str, str, str]) -> bool:
    return conn.execute(
        """
        SELECT 1 FROM team_sync_scope_bindings
         WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
           AND status='active'
        """,
        scope,
    ).fetchone() is not None


def team_sync_scope_binding_is_active(
    db: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
) -> bool:
    scope = _require_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    ensure_team_sync_scope_binding_schema(db)
    return db.fetchone(
        """
        SELECT 1 FROM team_sync_scope_bindings
         WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
           AND status='active'
        """,
        scope,
    ) is not None


def ensure_team_derivative_lineage_schema(db: Any) -> None:
    """Canonical dependency edges for legacy/derived cloud projections.

    A row in an old mirror table is deliberately unusable unless it has a
    complete, server-verified edge set here.  Historical rows therefore enter
    the compatibility window as ``legacy_unverified`` instead of being guessed
    back onto a source by title, path, or client supplied sourceId.
    """
    ensure_team_source_sync_schema(db)
    ensure_team_sync_scope_binding_schema(db)
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS team_derivative_lineage (
            organization_id TEXT NOT NULL,
            sandbox_id TEXT NOT NULL,
            cloud_instance_id TEXT NOT NULL,
            derivative_kind TEXT NOT NULL,
            derivative_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            snapshot_version INTEGER NOT NULL,
            snapshot_hash TEXT NOT NULL,
            document_key TEXT NOT NULL,
            membership_revision INTEGER NOT NULL,
            membership_hash TEXT NOT NULL,
            lifecycle_vector_json TEXT NOT NULL,
            lifecycle_vector_hash TEXT NOT NULL,
            verified_at TEXT NOT NULL,
            PRIMARY KEY(
                organization_id, sandbox_id, cloud_instance_id,
                derivative_kind, derivative_id, document_key
            )
        )
        """
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_team_derivative_lineage_lookup "
        "ON team_derivative_lineage(organization_id, client_id, "
        "derivative_kind, derivative_id)"
    )


def _vector_hash(vector_json: str) -> str:
    return hashlib.sha256(vector_json.encode("utf-8")).hexdigest()


def validate_derivative_dependencies(
    conn: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
    client_id: str,
    dependencies: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Validate a complete derivative dependency set against cloud authority."""
    scope = _require_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    normalized_client_id = str(client_id or "").strip()
    if not normalized_client_id:
        raise ValueError("client_id is required")
    if not dependencies:
        raise ValueError("derived projection requires at least one document dependency")
    if not _scope_binding_is_active(conn, scope):
        raise ValueError("sandbox is not bound to this organization and cloud instance")
    client = conn.execute(
        "SELECT 1 FROM clients WHERE id=? AND organization_id=?",
        (normalized_client_id, scope[0]),
    ).fetchone()
    if client is None:
        raise ValueError("client does not belong to the authenticated organization")

    verified: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in dependencies:
        if not isinstance(raw, dict):
            raise ValueError("each document dependency must be an object")
        document_key = str(raw.get("documentKey") or "").strip()
        if not document_key or document_key in seen:
            raise ValueError("document dependencies must contain unique documentKey values")
        seen.add(document_key)
        row = conn.execute(
            """
            SELECT client_id, projection_status, document_payload_json,
                   membership_revision, membership_hash, lifecycle_vector_json
              FROM team_document_projection_mirror
             WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
               AND document_key=?
            """,
            (*scope, document_key),
        ).fetchone()
        if row is None:
            raise ValueError("document dependency is missing from the authoritative projection")
        if str(row["client_id"] or "") != normalized_client_id:
            raise ValueError("document dependency belongs to a different client")
        if str(row["projection_status"]) != "active" or row["document_payload_json"] is None:
            raise ValueError("document dependency is closed")
        vector_json = str(row["lifecycle_vector_json"])
        expected = {
            "membershipRevision": int(row["membership_revision"]),
            "membershipHash": str(row["membership_hash"]),
            "lifecycleVectorHash": _vector_hash(vector_json),
        }
        try:
            incoming_revision = int(raw.get("membershipRevision"))
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid document dependency membershipRevision") from exc
        if (
            incoming_revision != expected["membershipRevision"]
            or str(raw.get("membershipHash") or "") != expected["membershipHash"]
            or str(raw.get("lifecycleVectorHash") or "")
            != expected["lifecycleVectorHash"]
        ):
            raise ValueError("document dependency proof is stale or incomplete")
        verified.append(
            {
                "documentKey": document_key,
                **expected,
                "lifecycleVectorJson": vector_json,
            }
        )
    return verified


def replace_derivative_lineage(
    conn: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
    derivative_kind: str,
    derivative_id: str,
    client_id: str,
    snapshot_version: int,
    snapshot_hash: str,
    dependencies: list[dict[str, Any]],
    verified_at: str,
) -> None:
    scope = _require_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    key = (*scope, str(derivative_kind), str(derivative_id))
    conn.execute(
        """
        DELETE FROM team_derivative_lineage
         WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
           AND derivative_kind=? AND derivative_id=?
        """,
        key,
    )
    for dependency in dependencies:
        conn.execute(
            """
            INSERT INTO team_derivative_lineage(
                organization_id, sandbox_id, cloud_instance_id,
                derivative_kind, derivative_id, client_id,
                snapshot_version, snapshot_hash, document_key,
                membership_revision, membership_hash, lifecycle_vector_json,
                lifecycle_vector_hash, verified_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                *key,
                client_id,
                int(snapshot_version),
                snapshot_hash,
                dependency["documentKey"],
                dependency["membershipRevision"],
                dependency["membershipHash"],
                dependency["lifecycleVectorJson"],
                dependency["lifecycleVectorHash"],
                verified_at,
            ),
        )


def derivative_lineage_is_active(
    db: Any,
    *,
    organization_id: str,
    derivative_kind: str,
    derivative_id: str,
    client_id: str,
    snapshot_version: int,
    snapshot_hash: str,
    sandbox_id: str | None = None,
    cloud_instance_id: str | None = None,
) -> bool:
    """Read-time guard: every recorded dependency must still be exact+active."""
    ensure_team_derivative_lineage_schema(db)
    rows = db.fetchall(
        """
        SELECT dl.*, p.client_id AS projection_client_id,
               p.projection_status, p.document_payload_json,
               p.membership_revision AS current_membership_revision,
               p.membership_hash AS current_membership_hash,
               p.lifecycle_vector_json AS current_lifecycle_vector_json,
               b.status AS binding_status
          FROM team_derivative_lineage dl
          LEFT JOIN team_document_projection_mirror p
            ON p.organization_id=dl.organization_id
           AND p.sandbox_id=dl.sandbox_id
           AND p.cloud_instance_id=dl.cloud_instance_id
           AND p.document_key=dl.document_key
          LEFT JOIN team_sync_scope_bindings b
            ON b.organization_id=dl.organization_id
           AND b.sandbox_id=dl.sandbox_id
           AND b.cloud_instance_id=dl.cloud_instance_id
         WHERE dl.organization_id=? AND dl.derivative_kind=?
           AND dl.derivative_id=? AND dl.client_id=?
           AND dl.snapshot_version=? AND dl.snapshot_hash=?
        """,
        (
            organization_id,
            derivative_kind,
            derivative_id,
            client_id,
            int(snapshot_version),
            snapshot_hash,
        ),
    )
    if not rows:
        return False
    scopes = {
        (str(row["sandbox_id"]), str(row["cloud_instance_id"])) for row in rows
    }
    if len(scopes) != 1:
        return False
    if sandbox_id is not None or cloud_instance_id is not None:
        if not sandbox_id or not cloud_instance_id:
            return False
        if scopes != {(str(sandbox_id), str(cloud_instance_id))}:
            return False
    for row in rows:
        current_vector = str(row["current_lifecycle_vector_json"] or "")
        if (
            str(row["binding_status"] or "") != "active"
            or str(row["projection_client_id"] or "") != client_id
            or str(row["projection_status"] or "") != "active"
            or row["document_payload_json"] is None
            or int(row["current_membership_revision"] or 0)
            != int(row["membership_revision"])
            or str(row["current_membership_hash"] or "") != str(row["membership_hash"])
            or current_vector != str(row["lifecycle_vector_json"])
            or _vector_hash(current_vector) != str(row["lifecycle_vector_hash"])
        ):
            return False
    return True


def load_team_document_projection(
    db: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
    document_key: str,
) -> dict[str, Any] | None:
    """Return the lifecycle-gated projection, including a closed marker."""
    scope = _require_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    key = str(document_key or "").strip()
    if not key:
        raise ValueError("document_key is required")
    ensure_team_source_sync_schema(db)
    row = db.fetchone(
        """
        SELECT projection_status, document_payload_json, closure_reason
          FROM team_document_projection_mirror
         WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
           AND document_key=?
        """,
        (*scope, key),
    )
    if row is None:
        return None
    status = str(row["projection_status"])
    return {
        "documentKey": key,
        "projectionStatus": status,
        "closureReason": row["closure_reason"],
        "v2Document": (
            json.loads(str(row["document_payload_json"]))
            if status == "active" and row["document_payload_json"] is not None
            else None
        ),
    }


def search_team_document_projections(
    db: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
    query: str,
) -> list[dict[str, Any]]:
    """Search only lifecycle-active bodies; closed rows are not candidates."""
    scope = _require_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    ensure_team_source_sync_schema(db)
    needle = str(query or "").casefold()
    rows = db.fetchall(
        """
        SELECT document_key, document_payload_json
          FROM team_document_projection_mirror
         WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
           AND projection_status='active' AND document_payload_json IS NOT NULL
         ORDER BY document_key
        """,
        scope,
    )
    results: list[dict[str, Any]] = []
    for row in rows:
        serialized = str(row["document_payload_json"])
        if needle and needle not in serialized.casefold():
            continue
        results.append(
            {
                "documentKey": str(row["document_key"]),
                "v2Document": json.loads(serialized),
            }
        )
    return results


def _parse_item(
    item: Any,
    *,
    organization_id: str,
) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError("item must be an object")
    source_id = str(item.get("sourceId") or "").strip()
    client_id = str(item.get("clientId") or "").strip()
    document_key = str(item.get("documentKey") or "").strip()
    item_org_id = str(item.get("orgId") or "").strip()
    action = str(item.get("projectionAction") or "").strip()
    item_status = str(item.get("status") or "").strip()
    try:
        item_lifecycle_version = int(item.get("lifecycleVersion"))
    except (TypeError, ValueError) as exc:
        raise ValueError("lifecycleVersion must be a positive integer") from exc
    if not source_id or not client_id or not document_key:
        raise ValueError("sourceId, clientId and documentKey are required")
    if item_org_id != organization_id:
        raise ValueError("item organization does not match authenticated scope")
    if action not in {"upsert", "close"}:
        raise ValueError("projectionAction must be upsert or close")
    if item_status not in SOURCE_STATUSES:
        raise ValueError("unsupported source status")
    if item_lifecycle_version < 1:
        raise ValueError("lifecycleVersion must be a positive integer")
    raw_states = item.get("sourceStates")
    if not isinstance(raw_states, list) or not raw_states:
        raise ValueError("sourceStates must contain the complete document source vector")

    states: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_state in raw_states:
        if not isinstance(raw_state, dict):
            raise ValueError("each source state must be an object")
        state_source_id = str(raw_state.get("sourceId") or "").strip()
        status = str(raw_state.get("status") or "").strip()
        try:
            lifecycle_version = int(raw_state.get("lifecycleVersion"))
        except (TypeError, ValueError) as exc:
            raise ValueError("lifecycleVersion must be a positive integer") from exc
        if status not in SOURCE_STATUSES:
            raise ValueError("unsupported source status")
        if not state_source_id or lifecycle_version < 1:
            raise ValueError("invalid source lifecycle state")
        if state_source_id in seen:
            raise ValueError("sourceStates contains a duplicate sourceId")
        seen.add(state_source_id)
        states.append(
            {
                "sourceId": state_source_id,
                "status": status,
                "lifecycleVersion": lifecycle_version,
            }
        )
    if source_id not in seen:
        raise ValueError("sourceStates must include the queued source")
    envelope_state = next(
        state for state in states if state["sourceId"] == source_id
    )
    if (
        envelope_state["status"] != item_status
        or envelope_state["lifecycleVersion"] != item_lifecycle_version
    ):
        raise ValueError("item lifecycle envelope must match its sourceStates entry")
    try:
        membership_revision = int(item.get("membershipRevision"))
        membership_count = int(item.get("membershipCount"))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid document membership metadata") from exc
    membership_hash = str(item.get("membershipHash") or "").strip()
    canonical_members = json.dumps(
        sorted(seen), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    expected_hash = hashlib.sha256(canonical_members).hexdigest()
    if (
        membership_revision < 1
        or membership_count != len(seen)
        or membership_hash != expected_hash
    ):
        raise ValueError("document membership metadata does not match sourceStates")
    has_terminal = any(
        state["status"] in TERMINAL_SOURCE_STATUSES for state in states
    )
    closure_reason = str(item.get("closureReason") or "").strip() or None
    if action == "upsert" and has_terminal:
        raise ValueError("terminal source vector cannot upsert a projection")
    if action == "close" and not closure_reason:
        raise ValueError("close projection requires closureReason")
    document_payload = item.get("v2Document")
    if document_payload is not None and not isinstance(document_payload, dict):
        raise ValueError("v2Document must be an object or null")
    return {
        "sourceId": source_id,
        "clientId": client_id,
        "documentKey": document_key,
        "projectionAction": action,
        "closureReason": closure_reason,
        "sourceStates": states,
        "membershipRevision": membership_revision,
        "membershipHash": membership_hash,
        "membershipCount": membership_count,
        "v2Document": document_payload if action == "upsert" else None,
    }


def _apply_one(
    conn: Any,
    *,
    scope: tuple[str, str, str],
    item: dict[str, Any],
    now: str,
) -> bool:
    organization_id, sandbox_id, cloud_instance_id = scope
    document_key = item["documentKey"]
    scope_document = (
        organization_id,
        sandbox_id,
        cloud_instance_id,
        document_key,
    )
    before_rows = conn.execute(
        """
        SELECT source_id, status, lifecycle_version
          FROM team_source_lifecycle_mirror
         WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
           AND document_key=?
        """,
        scope_document,
    ).fetchall()
    before = {
        str(row["source_id"]): {
            "status": str(row["status"]),
            "lifecycleVersion": int(row["lifecycle_version"]),
        }
        for row in before_rows
    }
    incoming = {
        state["sourceId"]: state
        for state in item["sourceStates"]
    }
    missing_members = set(before) - set(incoming)
    if missing_members:
        raise ValueError("sourceStates omits a known document member")
    projection = conn.execute(
        """
        SELECT client_id, projection_status, lifecycle_vector_json, document_payload_json,
               closure_reason, membership_revision, membership_hash,
               membership_count
          FROM team_document_projection_mirror
         WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
           AND document_key=?
        """,
        scope_document,
    ).fetchone()
    if (
        projection is not None
        and str(projection["client_id"] or "")
        and str(projection["client_id"]) != item["clientId"]
    ):
        raise ValueError("document client binding cannot change")
    if projection is not None and str(projection["membership_hash"] or ""):
        prior_hash = str(projection["membership_hash"])
        prior_revision = int(projection["membership_revision"])
        incoming_hash = str(item["membershipHash"])
        incoming_revision = int(item["membershipRevision"])
        if incoming_hash == prior_hash and incoming_revision != prior_revision:
            raise ValueError("membership revision changed without member change")
        if incoming_hash != prior_hash and incoming_revision <= prior_revision:
            raise ValueError("changed membership requires a newer revision")
    stale = any(
        source_id not in incoming
        or int(incoming[source_id]["lifecycleVersion"])
        < int(current["lifecycleVersion"])
        for source_id, current in before.items()
    )
    state_changed = False
    for source_id, state in incoming.items():
        current = before.get(source_id)
        incoming_version = int(state["lifecycleVersion"])
        incoming_status = str(state["status"])
        if current is None:
            conn.execute(
                """
                INSERT INTO team_source_lifecycle_mirror(
                    organization_id, sandbox_id, cloud_instance_id, document_key,
                    source_id, status, lifecycle_version, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*scope_document, source_id, incoming_status, incoming_version, now),
            )
            state_changed = True
            continue
        current_version = int(current["lifecycleVersion"])
        current_status = str(current["status"])
        should_update = incoming_version > current_version
        if incoming_version == current_version:
            # At one generation, terminal state dominates active state.
            should_update = current_status == "active" and incoming_status != "active"
        if should_update:
            conn.execute(
                """
                UPDATE team_source_lifecycle_mirror
                   SET status=?, lifecycle_version=?, updated_at=?
                 WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
                   AND document_key=? AND source_id=?
                """,
                (
                    incoming_status,
                    incoming_version,
                    now,
                    *scope_document,
                    source_id,
                ),
            )
            state_changed = True

    current_rows = conn.execute(
        """
        SELECT source_id, status, lifecycle_version
          FROM team_source_lifecycle_mirror
         WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
           AND document_key=?
         ORDER BY source_id
        """,
        scope_document,
    ).fetchall()
    current_vector = {
        str(row["source_id"]): int(row["lifecycle_version"])
        for row in current_rows
    }
    vector_json = json.dumps(current_vector, ensure_ascii=False, sort_keys=True)
    has_terminal_source = any(str(row["status"]) != "active" for row in current_rows)
    prior_status = str(projection["projection_status"]) if projection else ""
    prior_client_id = str(projection["client_id"] or "") if projection else ""
    prior_vector = str(projection["lifecycle_vector_json"]) if projection else ""
    prior_payload = projection["document_payload_json"] if projection else None
    prior_reason = projection["closure_reason"] if projection else None

    if has_terminal_source:
        target_status = "closed"
        target_payload = None
        target_reason = (
            prior_reason
            if prior_status == "closed"
            and prior_vector == vector_json
            and prior_reason
            else item["closureReason"] or "source_lifecycle_terminal"
        )
    elif item["projectionAction"] == "close" and not stale:
        target_status = "closed"
        target_payload = None
        target_reason = item["closureReason"] or "sender_closed_projection"
    elif item["projectionAction"] == "upsert" and not stale:
        # A close at the same vector is final. Reopening requires a strictly
        # newer source generation, never merely a delayed equal snapshot.
        # The sole exception is a sender-declared queue-generation mismatch:
        # that close is a fail-safe transport state, not a source revocation.
        # A subsequent complete active vector at the current generation may
        # therefore repair it without weakening real revoke/delete closure.
        same_closed_vector = prior_status == "closed" and prior_vector == vector_json
        recoverable_queue_generation_close = (
            same_closed_vector
            and prior_reason == "lifecycle_version_changed_after_enqueue"
        )
        if same_closed_vector and not recoverable_queue_generation_close:
            target_status = prior_status
            target_payload = prior_payload
            target_reason = prior_reason
        else:
            target_status = "active"
            target_payload = (
                json.dumps(item["v2Document"], ensure_ascii=False, sort_keys=True)
                if item["v2Document"] is not None
                else None
            )
            target_reason = None
    else:
        target_status = prior_status
        target_payload = prior_payload
        target_reason = prior_reason

    projection_changed = (
        projection is None
        or prior_client_id != item["clientId"]
        or prior_status != target_status
        or prior_vector != vector_json
        or prior_payload != target_payload
        or prior_reason != target_reason
        or int(projection["membership_revision"] if projection else 0)
        != int(item["membershipRevision"])
        or str(projection["membership_hash"] if projection else "")
        != str(item["membershipHash"])
        or int(projection["membership_count"] if projection else 0)
        != int(item["membershipCount"])
    )
    if projection is None:
        conn.execute(
            """
            INSERT INTO team_document_projection_mirror(
                organization_id, sandbox_id, cloud_instance_id, document_key,
                client_id, projection_status, lifecycle_vector_json, document_payload_json,
                closure_reason, membership_revision, membership_hash,
                membership_count, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                *scope_document,
                item["clientId"],
                target_status,
                vector_json,
                target_payload,
                target_reason,
                item["membershipRevision"],
                item["membershipHash"],
                item["membershipCount"],
                now,
            ),
        )
    elif projection_changed:
        conn.execute(
            """
            UPDATE team_document_projection_mirror
                   SET client_id=?, projection_status=?, lifecycle_vector_json=?,
                   document_payload_json=?, closure_reason=?,
                   membership_revision=?, membership_hash=?, membership_count=?,
                   updated_at=?
             WHERE organization_id=? AND sandbox_id=? AND cloud_instance_id=?
               AND document_key=?
            """,
            (
                item["clientId"],
                target_status,
                vector_json,
                target_payload,
                target_reason,
                item["membershipRevision"],
                item["membershipHash"],
                item["membershipCount"],
                now,
                *scope_document,
            ),
        )
    return state_changed or projection_changed


def apply_team_source_sync_batch(
    db: Any,
    *,
    organization_id: str,
    sandbox_id: str,
    cloud_instance_id: str,
    items: list[Any],
    require_scope_binding: bool = False,
) -> dict[str, list[dict[str, str]]]:
    """Atomically merge a batch and return the sender-compatible receipt."""
    scope = _require_scope(
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        cloud_instance_id=cloud_instance_id,
    )
    ensure_team_source_sync_schema(db)
    if require_scope_binding:
        ensure_team_sync_scope_binding_schema(db)
    accepted: list[dict[str, str]] = []
    duplicates: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    parsed: list[dict[str, Any]] = []
    for raw_item in items:
        try:
            parsed.append(_parse_item(raw_item, organization_id=scope[0]))
        except ValueError as exc:
            source_id = raw_item.get("sourceId") if isinstance(raw_item, dict) else ""
            rejected.append({"sourceId": str(source_id or ""), "reason": str(exc)})

    def apply(conn: Any) -> None:
        if require_scope_binding and not _scope_binding_is_active(conn, scope):
            raise ValueError("sandbox is not bound to this organization and cloud instance")
        now = _now_iso()
        for item in parsed:
            receipt = {
                "sourceId": item["sourceId"],
                "teamDocId": item["documentKey"],
            }
            try:
                if _apply_one(conn, scope=scope, item=item, now=now):
                    accepted.append(receipt)
                else:
                    duplicates.append(receipt)
            except ValueError as exc:
                rejected.append({"sourceId": item["sourceId"], "reason": str(exc)})

    if parsed:
        runner: Callable[..., Any] | None = getattr(db, "run_in_transaction", None)
        if not callable(runner):
            raise RuntimeError("remote source sync requires run_in_transaction")
        runner(apply, mode="IMMEDIATE")
    return {
        "accepted": accepted,
        "duplicates": duplicates,
        "rejected": rejected,
    }


__all__ = [
    "apply_team_source_sync_batch",
    "derivative_lineage_is_active",
    "ensure_team_derivative_lineage_schema",
    "ensure_team_source_sync_schema",
    "ensure_team_sync_scope_binding_schema",
    "load_team_document_projection",
    "replace_derivative_lineage",
    "search_team_document_projections",
    "team_sync_scope_binding_is_active",
    "validate_derivative_dependencies",
]
