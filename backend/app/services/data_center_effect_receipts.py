"""Durable exactly-once receipts for data-center derivative effects.

The receipt is deliberately narrower than the broadcast scheduler.  It gives
every derivative stage one stable local identity, binds writes to the current
``knowledge_jobs`` lease/fencing token, and lets callers commit their business
rows and the ``applied`` transition in the same IMMEDIATE transaction.

This module never guesses authorization.  A stale lease, drifted scope, or an
invalidated source checkpoint fails closed before a receipt may change.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from app.services import data_center_broadcast_jobs as broadcast_jobs


class EffectReceiptError(RuntimeError):
    """Base class for effect receipt contract failures."""


class EffectReceiptConflictError(EffectReceiptError):
    """The same durable identity was reused for different input."""


class EffectReceiptAuthorityError(EffectReceiptError):
    """The caller no longer owns the current lease/source authority."""


class EffectReceiptStateError(EffectReceiptError):
    """The persisted receipt is malformed or cannot make the transition."""


@dataclass(frozen=True)
class EffectReceipt:
    job_id: str
    stage: str
    branch_type: str
    client_id: str
    sandbox_id: str
    organization_id: str
    request_hash: str
    input_fingerprint: str
    fencing_token: int
    status: str
    prepared_payload: Any
    result: Any
    created_at: str
    updated_at: str
    applied_at: str


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _required(value: Any, field: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{field} is required")
    return normalized


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("receipt payload must be JSON serializable") from exc


def _decode_json(raw: Any, field: str) -> Any:
    try:
        return json.loads(str(raw or "null"))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise EffectReceiptStateError(f"invalid {field}") from exc


def _row_to_receipt(row: Any) -> EffectReceipt:
    status = str(row["status"] or "")
    if status not in {"prepared", "applied"}:
        raise EffectReceiptStateError("invalid receipt status")
    return EffectReceipt(
        job_id=str(row["job_id"]),
        stage=str(row["stage"]),
        branch_type=str(row["branch_type"]),
        client_id=str(row["client_id"]),
        sandbox_id=str(row["sandbox_id"] or ""),
        organization_id=str(row["organization_id"] or ""),
        request_hash=str(row["request_hash"]),
        input_fingerprint=str(row["input_fingerprint"]),
        fencing_token=int(row["fencing_token"]),
        status=status,
        prepared_payload=_decode_json(row["prepared_payload_json"], "prepared_payload_json"),
        result=_decode_json(row["result_json"], "result_json"),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        applied_at=str(row["applied_at"] or ""),
    )


class _ConnectionView:
    """Read-only adapter for the shared exact-source authority predicate."""

    def __init__(self, conn: Any):
        self._conn = conn

    def fetchone(self, query: str, params: tuple = ()) -> Any:
        return self._conn.execute(query, params).fetchone()

    def fetchall(self, query: str, params: tuple = ()) -> list[Any]:
        return self._conn.execute(query, params).fetchall()


def _read_job_and_assert_authority(
    conn: Any,
    *,
    claim: broadcast_jobs.LeaseClaim,
) -> tuple[broadcast_jobs.RecoverableBroadcastJob, Mapping[str, Any]]:
    row = conn.execute(
        """
        SELECT id, client_id, sandbox_id, job_type, status, payload_json, updated_at
          FROM knowledge_jobs
         WHERE id=?
        """,
        (claim.job_id,),
    ).fetchone()
    if row is None:
        raise EffectReceiptAuthorityError("broadcast lease job no longer exists")
    try:
        envelope = broadcast_jobs.decode_job_envelope(
            job_id=str(row["id"]),
            row_client_id=str(row["client_id"] or ""),
            row_sandbox_id=str(row["sandbox_id"] or ""),
            row_job_type=str(row["job_type"] or ""),
            row_status=str(row["status"] or ""),
            payload_json=str(row["payload_json"] or ""),
            row_updated_at=str(row["updated_at"] or ""),
        )
    except Exception as exc:
        raise EffectReceiptAuthorityError("broadcast lease envelope is invalid") from exc
    if envelope.status != "running":
        raise EffectReceiptAuthorityError("broadcast lease is not running")
    payload = _decode_json(row["payload_json"], "job payload_json")
    transport = payload.get("transport") if isinstance(payload, dict) else None
    if not isinstance(transport, dict):
        raise EffectReceiptAuthorityError("broadcast lease transport is invalid")
    if (
        str(transport.get("leaseOwner") or "") != claim.lease_owner
        or int(transport.get("fencingToken") or 0) != claim.fencing_token
    ):
        raise EffectReceiptAuthorityError("broadcast lease owner or fencing token is stale")
    lease_expires_at = str(transport.get("leaseExpiresAt") or "").strip()
    try:
        lease_expired = datetime.fromisoformat(lease_expires_at) <= datetime.now(timezone.utc)
    except ValueError as exc:
        raise EffectReceiptAuthorityError("broadcast lease expiry is invalid") from exc
    if not lease_expires_at or lease_expired:
        raise EffectReceiptAuthorityError("broadcast lease has expired")
    try:
        broadcast_jobs.assert_scope_still_authorized(_ConnectionView(conn), envelope.scope)
        broadcast_jobs.assert_checkpoint_source_still_authorized(
            _ConnectionView(conn),
            dict(transport.get("checkpoint") or {}),
        )
    except Exception as exc:
        raise EffectReceiptAuthorityError("broadcast scope or source authority is revoked or stale") from exc
    return envelope, payload


def _assert_receipt_identity(
    receipt: EffectReceipt,
    *,
    branch_type: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    request_hash: str,
    input_fingerprint: str,
) -> None:
    if receipt.request_hash != request_hash:
        raise EffectReceiptConflictError("effect receipt request hash conflict")
    expected = (
        branch_type,
        client_id,
        sandbox_id,
        organization_id,
        input_fingerprint,
    )
    actual = (
        receipt.branch_type,
        receipt.client_id,
        receipt.sandbox_id,
        receipt.organization_id,
        receipt.input_fingerprint,
    )
    if actual != expected:
        raise EffectReceiptConflictError("effect receipt immutable identity conflict")


def read_receipt_in_transaction(conn: Any, job_id: str, stage: str) -> EffectReceipt | None:
    row = conn.execute(
        """
        SELECT job_id, stage, branch_type, client_id, sandbox_id, organization_id,
               request_hash, input_fingerprint, fencing_token, status,
               prepared_payload_json, result_json, created_at, updated_at, applied_at
          FROM data_center_effect_receipts
         WHERE job_id=? AND stage=?
        """,
        (_required(job_id, "job_id"), _required(stage, "stage")),
    ).fetchone()
    return _row_to_receipt(row) if row is not None else None


def read_receipt(db: Any, job_id: str, stage: str) -> EffectReceipt | None:
    return db.run_in_transaction(
        lambda conn: read_receipt_in_transaction(conn, job_id, stage),
        mode="DEFERRED",
    )


def assert_claim_authority(
    db: Any,
    *,
    claim: broadcast_jobs.LeaseClaim,
    branch_type: str | None = None,
    client_id: str | None = None,
) -> broadcast_jobs.RecoverableBroadcastJob:
    """Return the frozen job only while ``claim`` still owns its exact lease.

    HTTP callbacks use this before any model or remote side effect.  A caller
    cannot turn knowledge-job identifiers from a request body into authority:
    the running row, owner, fencing token, expiry, scope, and checkpoint source
    are all re-read under one deferred transaction.
    """

    def _assert(conn: Any) -> broadcast_jobs.RecoverableBroadcastJob:
        envelope, _payload = _read_job_and_assert_authority(conn, claim=claim)
        if branch_type is not None and envelope.branch != str(branch_type):
            raise EffectReceiptAuthorityError(
                "broadcast lease branch does not match callback"
            )
        if client_id is not None and envelope.scope.client_id != str(client_id):
            raise EffectReceiptAuthorityError(
                "broadcast lease client does not match callback"
            )
        return envelope

    return db.run_in_transaction(_assert, mode="DEFERRED")


def prepare_receipt_in_transaction(
    conn: Any,
    *,
    claim: broadcast_jobs.LeaseClaim,
    stage: str,
    branch_type: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    request_hash: str,
    input_fingerprint: str,
    prepared_payload: Any,
) -> EffectReceipt:
    stage = _required(stage, "stage")
    branch_type = _required(branch_type, "branch_type")
    client_id = _required(client_id, "client_id")
    sandbox_id = str(sandbox_id or "").strip()
    organization_id = str(organization_id or "").strip()
    request_hash = _required(request_hash, "request_hash")
    input_fingerprint = _required(input_fingerprint, "input_fingerprint")
    prepared_payload_json = _canonical_json(prepared_payload)

    # Idempotent replay must be able to reuse an already prepared/applied
    # receipt even after the owning job has finished.  This is a read of an
    # immutable durable identity, not new authority to create or apply an
    # effect.  Keep the fencing-token check here so a stale previous lease
    # cannot borrow a receipt prepared by a newer lease.
    existing = read_receipt_in_transaction(conn, claim.job_id, stage)
    if existing is not None:
        if existing.fencing_token != claim.fencing_token:
            raise EffectReceiptAuthorityError(
                "effect receipt fencing token does not match claim"
            )
        _assert_receipt_identity(
            existing,
            branch_type=branch_type,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            request_hash=request_hash,
            input_fingerprint=input_fingerprint,
        )
        return existing

    envelope, _payload = _read_job_and_assert_authority(conn, claim=claim)
    if envelope.branch != branch_type:
        raise EffectReceiptAuthorityError("broadcast lease branch does not match receipt")
    if (
        envelope.scope.client_id != client_id
        or envelope.scope.sandbox_id != sandbox_id
        or envelope.scope.organization_id != organization_id
    ):
        raise EffectReceiptAuthorityError("broadcast lease scope does not match receipt")

    now = _iso_now()
    conn.execute(
        """
        INSERT INTO data_center_effect_receipts(
            job_id, stage, branch_type, client_id, sandbox_id, organization_id,
            request_hash, input_fingerprint, fencing_token, status,
            prepared_payload_json, result_json, created_at, updated_at, applied_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'prepared', ?, 'null', ?, ?, '')
        """,
        (
            claim.job_id,
            stage,
            branch_type,
            client_id,
            sandbox_id,
            organization_id,
            request_hash,
            input_fingerprint,
            claim.fencing_token,
            prepared_payload_json,
            now,
            now,
        ),
    )
    receipt = read_receipt_in_transaction(conn, claim.job_id, stage)
    if receipt is None:  # pragma: no cover - defensive database invariant
        raise EffectReceiptStateError("prepared receipt was not persisted")
    return receipt


def prepare_receipt(db: Any, **kwargs: Any) -> EffectReceipt:
    return db.run_in_transaction(
        lambda conn: prepare_receipt_in_transaction(conn, **kwargs),
        mode="IMMEDIATE",
    )


def mark_applied_in_transaction(
    conn: Any,
    *,
    claim: broadcast_jobs.LeaseClaim,
    stage: str,
    request_hash: str,
    result: Any,
) -> EffectReceipt:
    stage = _required(stage, "stage")
    request_hash = _required(request_hash, "request_hash")
    result_json = _canonical_json(result)
    envelope, _payload = _read_job_and_assert_authority(conn, claim=claim)

    receipt = read_receipt_in_transaction(conn, claim.job_id, stage)
    if receipt is None:
        raise EffectReceiptStateError("effect receipt must be prepared before apply")
    if receipt.request_hash != request_hash:
        raise EffectReceiptConflictError("effect receipt request hash conflict")
    if (
        receipt.branch_type != envelope.branch
        or receipt.client_id != envelope.scope.client_id
        or receipt.sandbox_id != envelope.scope.sandbox_id
        or receipt.organization_id != envelope.scope.organization_id
    ):
        raise EffectReceiptStateError("effect receipt scope no longer matches durable job")
    if receipt.status == "applied":
        return receipt
    now = _iso_now()
    updated = conn.execute(
        """
        UPDATE data_center_effect_receipts
           SET status='applied', fencing_token=?, result_json=?, applied_at=?, updated_at=?
         WHERE job_id=? AND stage=? AND status='prepared' AND request_hash=?
        """,
        (
            claim.fencing_token,
            result_json,
            now,
            now,
            claim.job_id,
            stage,
            request_hash,
        ),
    )
    if int(updated.rowcount or 0) != 1:
        raise EffectReceiptStateError("effect receipt apply transition lost")
    applied = read_receipt_in_transaction(conn, claim.job_id, stage)
    if applied is None:  # pragma: no cover - defensive database invariant
        raise EffectReceiptStateError("applied receipt was not persisted")
    return applied


def mark_applied(db: Any, **kwargs: Any) -> EffectReceipt:
    return db.run_in_transaction(
        lambda conn: mark_applied_in_transaction(conn, **kwargs),
        mode="IMMEDIATE",
    )


__all__ = [
    "EffectReceipt",
    "EffectReceiptAuthorityError",
    "EffectReceiptConflictError",
    "EffectReceiptError",
    "EffectReceiptStateError",
    "assert_claim_authority",
    "mark_applied",
    "mark_applied_in_transaction",
    "prepare_receipt",
    "prepare_receipt_in_transaction",
    "read_receipt",
    "read_receipt_in_transaction",
]
