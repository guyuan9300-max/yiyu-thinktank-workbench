"""Workspace-scoped mirror for the cloud narrative clarification aggregate.

The cloud remains authoritative for organization workspaces.  The local mirror
exists so the exact clarifications consumed by local narrative generation can
be sealed into the projection input manifest and inspected after restart.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterable
from uuid import uuid4

from app.db import Database
from app.services.narrative_collector import ClarificationFact, ClientFactBundle


ALLOWED_DIMENSIONS = {
    "essence",
    "cooperation",
    "business_intro",
    "people",
    "timeline",
    "next_steps",
    "history",
    "commitments",
    "risks",
    "next",
}
ALLOWED_STATUSES = {"pending", "applied", "discarded"}


def _text(value: object, limit: int = 2000) -> str:
    return str(value or "").strip()[:limit]


def normalize_clarification_record(
    raw: object,
    *,
    client_id: str,
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    clarification_id = _text(raw.get("id"), 160)
    dimension = _text(raw.get("dimension"), 80)
    answer = _text(raw.get("answer"), 6000)
    status = _text(raw.get("status"), 40) or "pending"
    if (
        not clarification_id
        or dimension not in ALLOWED_DIMENSIONS
        or not answer
        or status not in ALLOWED_STATUSES
    ):
        return None
    based_on_rev_raw = raw.get("basedOnRev")
    resulted_in_rev_raw = raw.get("resultedInRev")
    try:
        based_on_rev = int(based_on_rev_raw or 0)
    except (TypeError, ValueError):
        based_on_rev = 0
    try:
        resulted_in_rev = (
            int(resulted_in_rev_raw)
            if resulted_in_rev_raw is not None
            else None
        )
    except (TypeError, ValueError):
        resulted_in_rev = None
    return {
        "id": clarification_id,
        "clientId": client_id,
        "basedOnRev": based_on_rev,
        "dimension": dimension,
        "question": _text(raw.get("question"), 1000),
        "askedBy": _text(raw.get("askedBy"), 160) or "ai",
        "answer": answer,
        "answeredByUserId": _text(raw.get("answeredByUserId"), 200) or None,
        "answeredByDisplayName": _text(
            raw.get("answeredByDisplayName"), 200
        ),
        "answeredAt": _text(raw.get("answeredAt"), 80),
        "resultedInRev": resulted_in_rev,
        "status": status,
    }


def normalize_clarification_collection(
    raw_records: Iterable[object],
    *,
    client_id: str,
) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for raw in raw_records:
        normalized = normalize_clarification_record(raw, client_id=client_id)
        if normalized is not None:
            by_id[normalized["id"]] = normalized
    return sorted(
        by_id.values(),
        key=lambda item: (
            str(item.get("answeredAt") or ""),
            str(item.get("id") or ""),
        ),
    )


def load_clarification_mirror(
    db: Database,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
) -> list[dict[str, Any]]:
    row = db.fetchone(
        """
        SELECT m.clarifications_json
        FROM client_narrative_local_mirror m
        JOIN clients c ON c.id = m.client_id
        JOIN sandboxes s ON s.id = c.sandbox_id
        WHERE m.client_id = ?
          AND COALESCE(c.sandbox_id, '') = ?
          AND COALESCE(s.organization_id, '') = ?
        """,
        (client_id, sandbox_id, organization_id),
    )
    if row is None:
        return []
    try:
        parsed = json.loads(str(row["clarifications_json"] or "[]"))
    except (TypeError, json.JSONDecodeError):
        parsed = []
    return normalize_clarification_collection(
        parsed if isinstance(parsed, list) else [],
        client_id=client_id,
    )


def save_clarification_mirror(
    db: Database,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    records: Iterable[object],
    synced_at: str | None = None,
) -> list[dict[str, Any]]:
    normalized = normalize_clarification_collection(records, client_id=client_id)
    timestamp = synced_at or datetime.now(timezone.utc).isoformat()

    def _write(conn: Any) -> None:
        owner = conn.execute(
            """
            SELECT c.id
            FROM clients c
            JOIN sandboxes s ON s.id = c.sandbox_id
            WHERE c.id = ?
              AND COALESCE(c.sandbox_id, '') = ?
              AND COALESCE(s.organization_id, '') = ?
              AND s.status = 'active'
            """,
            (client_id, sandbox_id, organization_id),
        ).fetchone()
        if owner is None:
            raise ValueError("Narrative clarification client is not in workspace")
        existing = conn.execute(
            """
            SELECT 1
            FROM client_narrative_local_mirror
            WHERE client_id = ?
            """,
            (client_id,),
        ).fetchone()
        # An authoritative empty cloud collection is meaningful, but creating
        # an otherwise blank narrative row for it would make failed/aborted
        # generation look like a materialized projection.  Keep the absence
        # explicit until either a clarification or a narrative actually exists.
        if not normalized and existing is None:
            return
        conn.execute(
            """
            INSERT INTO client_narrative_local_mirror(
                client_id, clarifications_json, clarifications_synced_at
            )
            VALUES(?, ?, ?)
            ON CONFLICT(client_id) DO UPDATE SET
                clarifications_json = excluded.clarifications_json,
                clarifications_synced_at = excluded.clarifications_synced_at
            """,
            (
                client_id,
                json.dumps(normalized, ensure_ascii=False),
                timestamp,
            ),
        )

    db.run_in_transaction(_write)
    return normalized


def merge_clarification_into_mirror(
    db: Database,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    record: object,
) -> dict[str, Any]:
    normalized = normalize_clarification_record(record, client_id=client_id)
    if normalized is None:
        raise ValueError("Narrative clarification receipt is invalid")
    current = load_clarification_mirror(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    saved = save_clarification_mirror(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        records=[*current, normalized],
    )
    return next(item for item in saved if item["id"] == normalized["id"])


def create_local_clarification(
    db: Database,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    dimension: str,
    question: str,
    answer: str,
    answered_by_user_id: str,
    answered_by_display_name: str,
    based_on_rev: int,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    return merge_clarification_into_mirror(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        record={
            "id": f"local_nclar_{uuid4().hex}",
            "clientId": client_id,
            "basedOnRev": based_on_rev,
            "dimension": dimension,
            "question": question,
            "askedBy": "user",
            "answer": answer,
            "answeredByUserId": answered_by_user_id or None,
            "answeredByDisplayName": answered_by_display_name,
            "answeredAt": now,
            "resultedInRev": None,
            "status": "pending",
        },
    )


def attach_mirrored_clarifications(
    db: Database,
    bundle: ClientFactBundle,
    *,
    sandbox_id: str,
    organization_id: str,
) -> list[dict[str, Any]]:
    records = load_clarification_mirror(
        db,
        client_id=bundle.client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    pending_facts = getattr(bundle, "pending_clarifications", None)
    if not isinstance(pending_facts, list):
        pending_facts = []
        setattr(bundle, "pending_clarifications", pending_facts)
    else:
        pending_facts.clear()
    applied_facts = getattr(bundle, "applied_clarifications", None)
    if not isinstance(applied_facts, list):
        applied_facts = []
        setattr(bundle, "applied_clarifications", applied_facts)
    else:
        applied_facts.clear()
    for record in records:
        if record["status"] == "discarded":
            continue
        fact = ClarificationFact(
            dimension=str(record["dimension"]),
            answer=str(record["answer"]),
            answered_by=(
                str(record["answeredByDisplayName"])
                or str(record["answeredByUserId"] or "")
                or "当前用户"
            ),
            answered_at=str(record["answeredAt"]),
        )
        if record["status"] == "pending":
            pending_facts.append(fact)
        else:
            applied_facts.append(fact)
    return records


def mark_pending_clarifications_applied(
    db: Database,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    resulted_in_rev: int,
) -> list[dict[str, Any]]:
    current = load_clarification_mirror(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
    )
    updated = [
        {
            **record,
            "status": "applied",
            "resultedInRev": resulted_in_rev,
        }
        if record["status"] == "pending"
        else record
        for record in current
    ]
    return save_clarification_mirror(
        db,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        records=updated,
    )
