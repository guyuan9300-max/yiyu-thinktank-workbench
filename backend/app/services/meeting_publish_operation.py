from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from app.db import Database


_SETTING_PREFIX = "operation_receipt:meeting_publish:"
_LEASE_TTL = timedelta(minutes=10)
_COMPLETED_RETENTION = timedelta(days=90)
_MAX_RECEIPT_BYTES = 64 * 1024
_MAX_BRIDGE_RECEIPTS = 1000


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _receipt_json(value: dict[str, Any]) -> str:
    payload = _canonical_json(value)
    if len(payload.encode("utf-8")) > _MAX_RECEIPT_BYTES:
        raise ValueError("meeting_publish_receipt_too_large")
    return payload


def _decode_receipt(raw: object) -> dict[str, Any]:
    payload = str(raw or "")
    if len(payload.encode("utf-8")) > _MAX_RECEIPT_BYTES:
        raise RuntimeError("meeting_publish_receipt_too_large")
    try:
        receipt = json.loads(payload)
    except Exception as exc:
        raise RuntimeError("meeting_publish_receipt_corrupted") from exc
    if not isinstance(receipt, dict):
        raise RuntimeError("meeting_publish_receipt_corrupted")
    return receipt


def _scope_key_token(value: object) -> str:
    return hashlib.sha256(str(value or "").strip().encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class MeetingPublishPlan:
    operation_id: str
    snapshot_hash: str
    snapshot: dict[str, Any]

    @property
    def receipt_key(self) -> str:
        # Compatibility-window bridge only.  The key is visibly partitioned by
        # hashed sandbox/org/client/meeting scopes so a generic settings scan
        # cannot silently mix business domains.  It is not a future authority
        # schema; see the migration exit conditions in the M4 evidence report.
        scope = self.snapshot
        return (
            f"{_SETTING_PREFIX}"
            f"{_scope_key_token(scope.get('sandbox_id'))}:"
            f"{_scope_key_token(scope.get('organization_id'))}:"
            f"{_scope_key_token(scope.get('client_id'))}:"
            f"{_scope_key_token(scope.get('meeting_id'))}:"
            f"{self.operation_id}"
        )


@dataclass(frozen=True)
class MeetingPublishExecution:
    plan: MeetingPublishPlan
    owner_id: str
    fencing_token: int
    already_completed: bool = False


def build_meeting_publish_plan(
    *,
    sandbox_id: str,
    organization_id: str,
    client_id: str,
    meeting_id: str,
    meeting_title: str,
    action_items: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
    event_line_ids: list[str],
    source_revision: str = "",
) -> MeetingPublishPlan:
    """Freeze one existing meeting revision without defining a new meeting schema.

    The legacy meeting table has no revision id.  Action/decision stable ids are
    therefore the least ambiguous compatibility identity available today.  A
    re-extraction creates new child ids and consequently a new operation.
    """

    normalized_actions = [
        {
            "id": str(item.get("id") or "").strip(),
            "title": str(item.get("title") or "").strip(),
            "owner_name": str(item.get("owner_name") or "").strip(),
            "due_date": str(item.get("due_date") or "").strip(),
        }
        for item in action_items
    ]
    normalized_decisions = [
        {
            "id": str(item.get("id") or "").strip(),
            "summary": str(item.get("summary") or "").strip(),
        }
        for item in decisions
    ]
    if any(not item["id"] or not item["title"] for item in normalized_actions):
        raise ValueError("meeting_publish_action_identity_missing")
    if len({item["id"] for item in normalized_actions}) != len(normalized_actions):
        raise ValueError("meeting_publish_action_identity_duplicated")
    if any(not item["id"] for item in normalized_decisions):
        raise ValueError("meeting_publish_decision_identity_missing")
    if len({item["id"] for item in normalized_decisions}) != len(normalized_decisions):
        raise ValueError("meeting_publish_decision_identity_duplicated")

    normalized_source_revision = str(source_revision or "").strip()
    if not normalized_source_revision:
        # Compatibility for callers that can only publish the legacy empty
        # source shape.  HTTP publishing always supplies the content-derived
        # revision; a non-empty legacy source must never use this fallback.
        empty_source_payload = _canonical_json(
            {
                "namespace": "meeting-source-v1",
                "values": [str(meeting_id or "").strip(), "", "", []],
            }
        )
        normalized_source_revision = "rev-" + hashlib.sha256(
            empty_source_payload.encode("utf-8")
        ).hexdigest()

    snapshot = {
        "operation_type": "meeting.publish",
        "sandbox_id": str(sandbox_id or "").strip(),
        "organization_id": str(organization_id or "").strip(),
        "client_id": str(client_id or "").strip(),
        "meeting_id": str(meeting_id or "").strip(),
        "meeting_title": str(meeting_title or "").strip(),
        "source_revision": normalized_source_revision,
        "action_items": normalized_actions,
        "decisions": normalized_decisions,
        "event_line_ids": sorted({str(value).strip() for value in event_line_ids if str(value).strip()}),
    }
    if (
        not snapshot["sandbox_id"]
        or not snapshot["client_id"]
        or not snapshot["meeting_id"]
        or not snapshot["meeting_title"]
    ):
        raise ValueError("meeting_publish_scope_missing")
    snapshot_payload = _canonical_json(snapshot)
    if len(snapshot_payload.encode("utf-8")) > _MAX_RECEIPT_BYTES // 2:
        raise ValueError("meeting_publish_snapshot_too_large")
    snapshot_hash = hashlib.sha256(snapshot_payload.encode("utf-8")).hexdigest()
    operation_id = f"meeting_publish_{snapshot_hash[:32]}"
    return MeetingPublishPlan(operation_id=operation_id, snapshot_hash=snapshot_hash, snapshot=snapshot)


def _load_receipt(db: Database, plan: MeetingPublishPlan) -> dict[str, Any] | None:
    raw = db.get_setting(plan.receipt_key, "")
    if not raw:
        return None
    receipt = _decode_receipt(raw)
    if str(receipt.get("snapshot_hash") or "") != plan.snapshot_hash:
        raise RuntimeError("meeting_publish_receipt_scope_mismatch")
    return receipt


def _lease_deadline() -> str:
    return (datetime.now(timezone.utc) + _LEASE_TTL).isoformat()


def _lease_is_active(receipt: dict[str, Any]) -> bool:
    lease = receipt.get("lease")
    if not isinstance(lease, dict):
        return False
    try:
        return datetime.fromisoformat(str(lease.get("expires_at") or "")) > datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return False


def _assert_execution_owner(receipt: dict[str, Any], execution: MeetingPublishExecution) -> None:
    lease = receipt.get("lease")
    if not isinstance(lease, dict):
        raise RuntimeError("meeting_publish_lease_missing")
    if (
        str(lease.get("owner_id") or "") != execution.owner_id
        or int(lease.get("fencing_token") or 0) != execution.fencing_token
    ):
        raise RuntimeError("meeting_publish_fence_lost")


def _prune_completed_bridge_receipts(conn, *, current_key: str) -> None:
    """Bound the temporary settings bridge without deleting resumable work."""

    cutoff = datetime.now(timezone.utc) - _COMPLETED_RETENTION
    rows = conn.execute(
        "SELECT key, value FROM settings WHERE key LIKE ?",
        (f"{_SETTING_PREFIX}%",),
    ).fetchall()
    for row in rows:
        key = str(row["key"] or "")
        if key == current_key:
            continue
        try:
            receipt = _decode_receipt(row["value"])
            completed_at = datetime.fromisoformat(str(receipt.get("completed_at") or ""))
        except (AttributeError, TypeError, ValueError, RuntimeError, json.JSONDecodeError):
            continue
        if str(receipt.get("status") or "") == "completed" and completed_at < cutoff:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    remaining = int(
        conn.execute(
            "SELECT COUNT(*) FROM settings WHERE key LIKE ?",
            (f"{_SETTING_PREFIX}%",),
        ).fetchone()[0]
        or 0
    )
    current_exists = conn.execute(
        "SELECT 1 FROM settings WHERE key = ?",
        (current_key,),
    ).fetchone()
    if not current_exists and remaining >= _MAX_BRIDGE_RECEIPTS:
        raise RuntimeError("meeting_publish_bridge_capacity_exceeded")


def begin_or_resume_meeting_publish(
    db: Database,
    plan: MeetingPublishPlan,
    *,
    owner_id: str,
) -> MeetingPublishExecution:
    normalized_owner_id = str(owner_id or "").strip()
    if not normalized_owner_id:
        raise ValueError("meeting_publish_owner_missing")

    def _begin(conn) -> MeetingPublishExecution:
        now = _now_iso()
        _prune_completed_bridge_receipts(conn, current_key=plan.receipt_key)
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (plan.receipt_key,)).fetchone()
        if row:
            receipt = _decode_receipt(row["value"])
            if str(receipt.get("snapshot_hash") or "") != plan.snapshot_hash:
                raise RuntimeError("meeting_publish_receipt_scope_mismatch")
            if str(receipt.get("status") or "") == "completed":
                lease = receipt.get("lease") if isinstance(receipt.get("lease"), dict) else {}
                return MeetingPublishExecution(
                    plan=plan,
                    owner_id=normalized_owner_id,
                    fencing_token=int(lease.get("fencing_token") or 0),
                    already_completed=True,
                )
            if str(receipt.get("status") or "") == "running" and _lease_is_active(receipt):
                raise RuntimeError("meeting_publish_operation_busy")
            previous_lease = receipt.get("lease") if isinstance(receipt.get("lease"), dict) else {}
            fencing_token = int(previous_lease.get("fencing_token") or 0) + 1
            receipt["status"] = "running"
            receipt["attempts"] = int(receipt.get("attempts") or 0) + 1
            receipt["last_error"] = ""
            receipt["updated_at"] = now
        else:
            fencing_token = 1
            receipt = {
                "operation_id": plan.operation_id,
                "operation_type": "meeting.publish",
                "snapshot_hash": plan.snapshot_hash,
                "snapshot": plan.snapshot,
                "status": "running",
                "attempts": 1,
                "effects": {},
                "last_error": "",
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
            }
        receipt["lease"] = {
            "owner_id": normalized_owner_id,
            "fencing_token": fencing_token,
            "expires_at": _lease_deadline(),
        }
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (plan.receipt_key, _receipt_json(receipt)),
        )
        return MeetingPublishExecution(
            plan=plan,
            owner_id=normalized_owner_id,
            fencing_token=fencing_token,
        )

    return db.run_in_transaction(_begin, mode="IMMEDIATE")


def apply_meeting_publish_effect_once(
    db: Database,
    execution: MeetingPublishExecution,
    *,
    effect_key: str,
    callback: Callable[[], dict[str, Any] | None],
    authorize_callback: Callable[[], None] | None = None,
) -> dict[str, Any]:
    plan = execution.plan
    normalized_key = str(effect_key or "").strip()
    if not normalized_key:
        raise ValueError("meeting_publish_effect_key_missing")

    def _apply(conn) -> dict[str, Any]:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (plan.receipt_key,)).fetchone()
        if not row:
            raise RuntimeError("meeting_publish_receipt_missing")
        receipt = _decode_receipt(row["value"])
        if str(receipt.get("snapshot_hash") or "") != plan.snapshot_hash:
            raise RuntimeError("meeting_publish_receipt_scope_mismatch")
        _assert_execution_owner(receipt, execution)
        effects = receipt.setdefault("effects", {})
        existing = effects.get(normalized_key)
        if isinstance(existing, dict) and existing.get("status") == "completed":
            result = existing.get("result")
            return result if isinstance(result, dict) else {}
        if authorize_callback is not None:
            authorize_callback()
        result = callback() or {}
        if not isinstance(result, dict):
            raise TypeError("meeting_publish_effect_result_must_be_dict")
        # Some legacy projection helpers call sqlite executescript, which may
        # commit and release the original write lock.  Re-read the receipt and
        # fence again before acknowledging the effect.
        latest_row = conn.execute("SELECT value FROM settings WHERE key = ?", (plan.receipt_key,)).fetchone()
        if not latest_row:
            raise RuntimeError("meeting_publish_receipt_missing")
        receipt = _decode_receipt(latest_row["value"])
        _assert_execution_owner(receipt, execution)
        effects = receipt.setdefault("effects", {})
        existing = effects.get(normalized_key)
        if isinstance(existing, dict) and existing.get("status") == "completed":
            existing_result = existing.get("result")
            return existing_result if isinstance(existing_result, dict) else {}
        now = _now_iso()
        effects[normalized_key] = {"status": "completed", "result": result, "completed_at": now}
        receipt["status"] = "running"
        receipt["updated_at"] = now
        receipt["lease"]["expires_at"] = _lease_deadline()
        conn.execute("UPDATE settings SET value = ? WHERE key = ?", (_receipt_json(receipt), plan.receipt_key))
        return result

    try:
        return db.run_in_transaction(_apply, mode="IMMEDIATE")
    except Exception as exc:
        mark_meeting_publish_failed(db, execution, error=str(exc))
        raise


def mark_meeting_publish_failed(
    db: Database,
    execution: MeetingPublishExecution,
    *,
    error: str,
) -> None:
    plan = execution.plan

    def _mark(conn) -> None:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (plan.receipt_key,)).fetchone()
        if not row:
            return
        receipt = _decode_receipt(row["value"])
        if str(receipt.get("status") or "") == "completed":
            return
        try:
            _assert_execution_owner(receipt, execution)
        except RuntimeError:
            return
        now = _now_iso()
        receipt["status"] = "failed"
        receipt["last_error"] = str(error or "")[:1000]
        receipt["updated_at"] = now
        receipt["lease"]["expires_at"] = now
        conn.execute("UPDATE settings SET value = ? WHERE key = ?", (_receipt_json(receipt), plan.receipt_key))

    db.run_in_transaction(_mark, mode="IMMEDIATE")


def complete_meeting_publish(db: Database, execution: MeetingPublishExecution) -> None:
    plan = execution.plan

    def _complete(conn) -> None:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (plan.receipt_key,)).fetchone()
        if not row:
            raise RuntimeError("meeting_publish_receipt_missing")
        receipt = _decode_receipt(row["value"])
        _assert_execution_owner(receipt, execution)
        now = _now_iso()
        receipt["status"] = "completed"
        receipt["last_error"] = ""
        receipt["updated_at"] = now
        receipt["completed_at"] = now
        receipt["lease"]["expires_at"] = now
        conn.execute("UPDATE settings SET value = ? WHERE key = ?", (_receipt_json(receipt), plan.receipt_key))

    db.run_in_transaction(_complete, mode="IMMEDIATE")


def meeting_publish_receipt(db: Database, plan: MeetingPublishPlan) -> dict[str, Any] | None:
    return _load_receipt(db, plan)


def has_completed_meeting_publish_for_other_revision(
    db: Database,
    plan: MeetingPublishPlan,
) -> bool:
    """Fail closed when a meeting already has a completed, different publish revision.

    The compatibility data model cannot express retract/supersede yet.  Until that
    contract exists, a newly extracted revision must not silently coexist with
    still-active tasks, evidence, growth signals and event-line activities.
    """

    expected = plan.snapshot
    rows = db.fetchall(
        "SELECT value FROM settings WHERE key LIKE ?",
        (f"{_SETTING_PREFIX}%",),
    )
    scope_fields = ("sandbox_id", "organization_id", "client_id", "meeting_id")
    for row in rows:
        try:
            receipt = _decode_receipt(row["value"])
        except RuntimeError:
            continue
        snapshot = receipt.get("snapshot")
        if not isinstance(snapshot, dict):
            continue
        if any(str(snapshot.get(field) or "") != str(expected.get(field) or "") for field in scope_fields):
            continue
        if str(receipt.get("status") or "") != "completed":
            continue
        if str(receipt.get("snapshot_hash") or "") != plan.snapshot_hash:
            return True
    return False
