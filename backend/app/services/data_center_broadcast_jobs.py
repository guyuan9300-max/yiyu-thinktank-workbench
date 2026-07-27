"""Durable transport contract for data-center derived-memory broadcasts.

This module deliberately reuses ``knowledge_jobs`` and ``knowledge_job_events``.
It is not another business-data authority: the payload is only an immutable
scope/input envelope plus mutable lease/checkpoint transport state.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any


CONTRACT_VERSION = "yiyu.data-center-broadcast-job.v1"
JOB_TYPE_PREFIX = "data_center_broadcast_"
ALLOWED_BRANCHES = ("portrait", "narrative", "thoughts", "verify")
_RECOVERABLE_STATUSES = frozenset({"pending", "running", "failed"})
_TERMINAL_STATUSES = frozenset({"completed", "canceled"})
_SCOPE_FIELDS = frozenset(
    {
        "organization_id",
        "sandbox_id",
        "project_id",
        "client_id",
        "input_version",
        "source_scope",
    }
)
_TRANSPORT_FIELDS = frozenset(
    {"leaseOwner", "leaseExpiresAt", "fencingToken", "checkpoint", "attempt"}
)
_ENVELOPE_FIELDS = frozenset(
    {"contractVersion", "rootJobId", "idempotencyKey", "branch", "scope", "transport"}
)
# ``phase`` is progress, not input identity.  Lease, fencing, and retry counters
# already live beside the checkpoint in ``transport``.  Every other checkpoint
# field is frozen on first registration, including source ids/versions/hashes,
# entity versions, and any nested input identity.
_MUTABLE_CHECKPOINT_FIELDS = frozenset({"phase"})
_CHECKPOINT_PHASES = frozenset({"registered", "startup-replay", "completed"})


class InvalidBroadcastJob(RuntimeError):
    """The durable row cannot be proven to be one frozen broadcast intent."""


class BroadcastJobIdentityConflict(InvalidBroadcastJob):
    """A replay tried to reuse one durable job for different frozen inputs."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _hash(*parts: str) -> str:
    raw = "\x1f".join(parts).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _validate_checkpoint_json(value: Any, *, path: str = "checkpoint") -> None:
    """Reject values whose canonical JSON identity would be ambiguous."""

    if isinstance(value, dict):
        for key, nested in value.items():
            if not isinstance(key, str):
                raise InvalidBroadcastJob(f"invalid {path}: object keys must be strings")
            _validate_checkpoint_json(nested, path=f"{path}.{key}")
        return
    if isinstance(value, list):
        for index, nested in enumerate(value):
            _validate_checkpoint_json(nested, path=f"{path}[{index}]")
        return
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    raise InvalidBroadcastJob(f"invalid {path}: value is not canonical JSON")


def _strict_json_loads(raw: str, *, field: str) -> Any:
    """Decode standards-compliant JSON and reject NaN/Infinity constants."""

    def reject_constant(value: str) -> None:
        raise InvalidBroadcastJob(f"invalid {field}: non-finite number {value}")

    try:
        decoded = json.loads(str(raw or ""), parse_constant=reject_constant)
    except InvalidBroadcastJob:
        raise
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise InvalidBroadcastJob(f"invalid {field}") from exc
    _validate_checkpoint_json(decoded, path=field)
    return decoded


def _validate_checkpoint_phase(checkpoint: dict[str, Any]) -> None:
    if "phase" not in checkpoint:
        return
    phase = checkpoint["phase"]
    if not isinstance(phase, str) or phase not in _CHECKPOINT_PHASES:
        raise InvalidBroadcastJob("invalid checkpoint.phase")


def _canonical_checkpoint_identity(checkpoint: dict[str, Any] | None) -> str:
    """Return the exact immutable checkpoint identity as canonical JSON.

    Object-key order is ignored, array order is preserved, and only the
    top-level ``phase`` field is excluded.  This keeps startup/completion replay
    compatible without allowing source or entity dependencies to drift.
    """

    frozen = dict(checkpoint or {})
    _validate_checkpoint_json(frozen)
    _validate_checkpoint_phase(frozen)
    immutable = {
        key: value
        for key, value in frozen.items()
        if key not in _MUTABLE_CHECKPOINT_FIELDS
    }
    return json.dumps(
        immutable,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def checkpoint_identity_hash(checkpoint: dict[str, Any] | None) -> str:
    """Stable v1 hash for the checkpoint's frozen input/dependency identity."""

    return _hash(CONTRACT_VERSION, _canonical_checkpoint_identity(checkpoint))


def _assert_same_checkpoint_identity(
    previous: dict[str, Any] | None,
    requested: dict[str, Any] | None,
) -> None:
    previous_identity = _canonical_checkpoint_identity(previous)
    requested_identity = _canonical_checkpoint_identity(requested)
    if previous_identity != requested_identity:
        raise BroadcastJobIdentityConflict(
            "broadcast job identity collision: checkpoint "
            f"{checkpoint_identity_hash(previous)} != {checkpoint_identity_hash(requested)}"
        )


@dataclass(frozen=True)
class BroadcastScope:
    organization_id: str
    sandbox_id: str
    project_id: str
    client_id: str
    input_version: str
    source_scope: str

    @property
    def throttle_key(self) -> str:
        return _hash(*asdict(self).values())


@dataclass(frozen=True)
class LeaseClaim:
    job_id: str
    lease_owner: str
    fencing_token: int
    checkpoint: dict[str, Any]


@dataclass(frozen=True)
class RecoverableBroadcastJob:
    job_id: str
    branch: str
    scope: BroadcastScope
    status: str
    expected_fencing_token: int
    checkpoint: dict[str, Any]
    updated_at: datetime


@dataclass(frozen=True)
class BroadcastRecoveryScan:
    candidates: tuple[RecoverableBroadcastJob, ...]
    invalid: tuple[tuple[str, str], ...]


def supports_durable_jobs(db: Any, client_id: str) -> bool:
    """Return true only for the production Database shape and an existing client.

    Small protocol fakes used by lifecycle tests intentionally stay on the
    in-process path.  A real Database with an unknown client is also rejected
    from durable writes so a transport helper can never create business owners.
    """

    if not all(hasattr(db, name) for name in ("db_path", "fetchone", "run_in_transaction")):
        return False
    return db.fetchone("SELECT id FROM clients WHERE id = ?", (client_id,)) is not None


def resolve_scope(
    db: Any,
    *,
    client_id: str,
    source_scope: str,
    organization_id: str | None,
    sandbox_id: str | None,
    project_id: str | None,
    input_version: str,
) -> BroadcastScope:
    row = db.fetchone(
        """
        SELECT c.sandbox_id,
               COALESCE(s.organization_id, '') AS organization_id,
               COALESCE(s.status, 'active') AS sandbox_status
        FROM clients c
        LEFT JOIN sandboxes s ON s.id = c.sandbox_id
        WHERE c.id = ?
        """,
        (client_id,),
    )
    if row is None:
        raise PermissionError("broadcast client does not exist")
    actual_sandbox = str(row["sandbox_id"] or "")
    actual_org = str(row["organization_id"] or "")
    requested_sandbox = str(sandbox_id or actual_sandbox)
    requested_org = str(organization_id or actual_org)
    if sandbox_id is not None and requested_sandbox != actual_sandbox:
        raise PermissionError("broadcast sandbox does not own client")
    if organization_id is not None and requested_org != actual_org:
        raise PermissionError("broadcast organization does not own sandbox")
    if actual_sandbox and str(row["sandbox_status"] or "") != "active":
        raise PermissionError("broadcast sandbox is not active")
    return BroadcastScope(
        organization_id=requested_org,
        sandbox_id=requested_sandbox,
        project_id=str(project_id or ""),
        client_id=client_id,
        input_version=str(input_version),
        source_scope=source_scope,
    )


def operation_identity(
    scope: BroadcastScope,
    *,
    job_id: str | None,
    idempotency_key: str | None,
) -> tuple[str, str]:
    frozen = json.dumps(asdict(scope), ensure_ascii=False, sort_keys=True)
    key = str(idempotency_key or _hash(CONTRACT_VERSION, frozen))
    root = str(job_id or f"dcb_{_hash(CONTRACT_VERSION, key, frozen)[:40]}")
    return root, key


def branch_job_id(root_job_id: str, branch: str) -> str:
    return f"{root_job_id}_{branch}_{_hash(root_job_id, branch)[:12]}"


def _parse_timestamp(value: str, *, field: str) -> datetime:
    raw = str(value or "").strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidBroadcastJob(f"invalid {field}") from exc
    if parsed.tzinfo is None:
        raise InvalidBroadcastJob(f"invalid {field}: timezone required")
    return parsed.astimezone(timezone.utc)


def decode_job_envelope(
    *,
    job_id: str,
    row_client_id: str,
    row_sandbox_id: str,
    row_job_type: str,
    row_status: str,
    payload_json: str,
    row_updated_at: str,
) -> RecoverableBroadcastJob:
    """Strictly bind a persisted row to the immutable v1 broadcast envelope.

    Recovery executes AI and HTTP side effects.  It must therefore reject any
    row whose job id, branch, scope, or database owner has drifted instead of
    guessing intent from a subset of fields.
    """

    payload = _strict_json_loads(str(payload_json or ""), field="payload_json")
    if not isinstance(payload, dict):
        raise InvalidBroadcastJob("invalid payload object")
    if frozenset(payload) != _ENVELOPE_FIELDS:
        raise InvalidBroadcastJob("invalid payload fields")
    if payload.get("contractVersion") != CONTRACT_VERSION:
        raise InvalidBroadcastJob("invalid contractVersion")

    root_job_id = payload.get("rootJobId")
    idempotency_key = payload.get("idempotencyKey")
    branch = payload.get("branch")
    if not isinstance(root_job_id, str) or not root_job_id:
        raise InvalidBroadcastJob("invalid rootJobId")
    if not isinstance(idempotency_key, str) or not idempotency_key:
        raise InvalidBroadcastJob("invalid idempotencyKey")
    if not isinstance(branch, str) or branch not in ALLOWED_BRANCHES:
        raise InvalidBroadcastJob("invalid branch")
    if str(row_job_type or "") != f"{JOB_TYPE_PREFIX}{branch}_v1":
        raise InvalidBroadcastJob("branch does not match job_type")
    if str(job_id or "") != branch_job_id(root_job_id, branch):
        raise InvalidBroadcastJob("branch job identity mismatch")

    raw_scope = payload.get("scope")
    if not isinstance(raw_scope, dict) or frozenset(raw_scope) != _SCOPE_FIELDS:
        raise InvalidBroadcastJob("invalid scope fields")
    if any(not isinstance(raw_scope[field], str) for field in _SCOPE_FIELDS):
        raise InvalidBroadcastJob("invalid scope value")
    scope = BroadcastScope(**{field: raw_scope[field] for field in _SCOPE_FIELDS})
    if not scope.client_id or not scope.input_version or not scope.source_scope:
        raise InvalidBroadcastJob("incomplete scope")
    if scope.client_id != str(row_client_id or ""):
        raise InvalidBroadcastJob("scope client does not match row owner")
    if scope.sandbox_id != str(row_sandbox_id or ""):
        raise InvalidBroadcastJob("scope sandbox does not match row owner")

    status = str(row_status or "")
    if status not in _RECOVERABLE_STATUSES | _TERMINAL_STATUSES:
        raise InvalidBroadcastJob("invalid status")
    raw_transport = payload.get("transport")
    if not isinstance(raw_transport, dict) or frozenset(raw_transport) != _TRANSPORT_FIELDS:
        raise InvalidBroadcastJob("invalid transport fields")
    if not isinstance(raw_transport.get("leaseOwner"), str):
        raise InvalidBroadcastJob("invalid leaseOwner")
    if not isinstance(raw_transport.get("leaseExpiresAt"), str):
        raise InvalidBroadcastJob("invalid leaseExpiresAt")
    fence = raw_transport.get("fencingToken")
    attempt = raw_transport.get("attempt")
    if (
        isinstance(fence, bool)
        or not isinstance(fence, int)
        or fence < 0
        or isinstance(attempt, bool)
        or not isinstance(attempt, int)
        or attempt < 0
    ):
        raise InvalidBroadcastJob("invalid transport counters")
    checkpoint = raw_transport.get("checkpoint")
    if not isinstance(checkpoint, dict):
        raise InvalidBroadcastJob("invalid checkpoint")
    _canonical_checkpoint_identity(checkpoint)

    return RecoverableBroadcastJob(
        job_id=str(job_id),
        branch=branch,
        scope=scope,
        status=status,
        expected_fencing_token=fence,
        checkpoint=dict(checkpoint),
        updated_at=_parse_timestamp(row_updated_at, field="updated_at"),
    )


def scan_recoverable_jobs(
    db: Any,
    *,
    now: datetime | None = None,
    failed_retry_after_seconds: float = 30.0,
    limit: int = 100,
    authorized_sandbox_id: str | None = None,
    authorized_organization_id: str | None = None,
) -> BroadcastRecoveryScan:
    """Return only work that a restarted process may safely try to claim.

    The scan is advisory; ``claim_job`` remains the authoritative IMMEDIATE
    transaction and fencing gate.  This separation makes two startup workers a
    safe race: at most one can obtain the next fencing token.
    """

    scan_time = (now or _now()).astimezone(timezone.utc)
    retry_delay = timedelta(seconds=max(0.0, failed_retry_after_seconds))
    normalized_sandbox_id = str(authorized_sandbox_id or "").strip()
    normalized_organization_id = str(authorized_organization_id or "").strip()
    rows = db.fetchall(
        """
        SELECT j.id, j.client_id, COALESCE(j.sandbox_id, '') AS sandbox_id,
               j.job_type, j.status, j.payload_json, j.updated_at
          FROM knowledge_jobs j
          JOIN sandboxes s
            ON s.id = COALESCE(j.sandbox_id, '')
           AND s.status = 'active'
         WHERE j.job_type LIKE ?
           AND j.status IN ('pending', 'running', 'failed')
           AND (? = '' OR j.sandbox_id = ?)
           AND (? = '' OR COALESCE(s.organization_id, '') = ?)
         ORDER BY j.created_at ASC, j.id ASC
         LIMIT ?
        """,
        (
            f"{JOB_TYPE_PREFIX}%",
            normalized_sandbox_id,
            normalized_sandbox_id,
            normalized_organization_id,
            normalized_organization_id,
            max(1, int(limit)),
        ),
    )
    candidates: list[RecoverableBroadcastJob] = []
    invalid: list[tuple[str, str]] = []
    for row in rows:
        row_id = str(row["id"] or "")
        try:
            candidate = decode_job_envelope(
                job_id=row_id,
                row_client_id=str(row["client_id"] or ""),
                row_sandbox_id=str(row["sandbox_id"] or ""),
                row_job_type=str(row["job_type"] or ""),
                row_status=str(row["status"] or ""),
                payload_json=str(row["payload_json"] or ""),
                row_updated_at=str(row["updated_at"] or ""),
            )
            if (
                normalized_sandbox_id
                and candidate.scope.sandbox_id != normalized_sandbox_id
            ):
                raise InvalidBroadcastJob(
                    "recoverable job escaped authorized sandbox filter"
                )
            if (
                normalized_organization_id
                and candidate.scope.organization_id != normalized_organization_id
            ):
                raise InvalidBroadcastJob(
                    "recoverable job escaped authorized organization filter"
                )
            payload = _strict_json_loads(
                str(row["payload_json"] or "{}"), field="payload_json"
            )
            transport = dict(payload["transport"])
            if candidate.status == "failed":
                if candidate.updated_at + retry_delay > scan_time:
                    continue
            elif candidate.status == "running":
                expiry = _parse_timestamp(
                    str(transport.get("leaseExpiresAt") or ""),
                    field="leaseExpiresAt",
                )
                if expiry > scan_time:
                    continue
                if _process_is_alive(_owner_pid(str(transport.get("leaseOwner") or ""))):
                    continue
            candidates.append(candidate)
        except InvalidBroadcastJob as exc:
            invalid.append((row_id, str(exc)))
    return BroadcastRecoveryScan(tuple(candidates), tuple(invalid))


def list_recoverable_jobs(
    db: Any,
    *,
    now: datetime | None = None,
    failed_retry_after_seconds: float = 30.0,
    limit: int = 100,
    authorized_sandbox_id: str | None = None,
    authorized_organization_id: str | None = None,
) -> list[RecoverableBroadcastJob]:
    return list(
        scan_recoverable_jobs(
            db,
            now=now,
            failed_retry_after_seconds=failed_retry_after_seconds,
            limit=limit,
            authorized_sandbox_id=authorized_sandbox_id,
            authorized_organization_id=authorized_organization_id,
        ).candidates
    )


def ensure_job(
    conn: Any,
    *,
    job_id: str,
    root_job_id: str,
    idempotency_key: str,
    branch: str,
    scope: BroadcastScope,
    checkpoint: dict[str, Any] | None,
) -> None:
    if branch not in ALLOWED_BRANCHES:
        raise ValueError("unsupported broadcast branch")
    requested_checkpoint = dict(checkpoint or {})
    # Validate before either persistence or replay comparison.  A durable job
    # identity must never depend on Python-only values or non-finite numbers.
    _canonical_checkpoint_identity(requested_checkpoint)
    envelope = {
        "contractVersion": CONTRACT_VERSION,
        "rootJobId": root_job_id,
        "idempotencyKey": idempotency_key,
        "branch": branch,
        "scope": asdict(scope),
        "transport": {
            "leaseOwner": "",
            "leaseExpiresAt": "",
            "fencingToken": 0,
            "checkpoint": requested_checkpoint,
            "attempt": 0,
        },
    }
    existing = conn.execute(
        "SELECT payload_json FROM knowledge_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    if existing is not None:
        try:
            previous = _strict_json_loads(
                str(existing["payload_json"] or "{}"), field="existing payload_json"
            )
        except InvalidBroadcastJob as exc:
            raise InvalidBroadcastJob("invalid existing broadcast payload") from exc
        if not isinstance(previous, dict):
            raise InvalidBroadcastJob("invalid existing broadcast payload")
        for field in ("contractVersion", "rootJobId", "idempotencyKey", "branch", "scope"):
            if previous.get(field) != envelope[field]:
                raise BroadcastJobIdentityConflict(
                    f"broadcast job identity collision: {field}"
                )
        previous_transport = previous.get("transport")
        if not isinstance(previous_transport, dict):
            raise InvalidBroadcastJob("invalid existing broadcast transport")
        previous_checkpoint = previous_transport.get("checkpoint")
        if not isinstance(previous_checkpoint, dict):
            raise InvalidBroadcastJob("invalid existing broadcast checkpoint")
        _assert_same_checkpoint_identity(previous_checkpoint, requested_checkpoint)
        return
    now = _iso(_now())
    conn.execute(
        """
        INSERT INTO knowledge_jobs(
            id, client_id, sandbox_id, job_type, status, payload_json,
            total_items, processed_items, last_error, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'pending', ?, 1, 0, '', ?, ?)
        """,
        (
            job_id,
            scope.client_id,
            scope.sandbox_id or None,
            f"{JOB_TYPE_PREFIX}{branch}_v1",
            json.dumps(envelope, ensure_ascii=False, sort_keys=True),
            now,
            now,
        ),
    )


def _owner_pid(owner: str) -> int | None:
    try:
        prefix, raw_pid, _nonce = owner.split(":", 2)
        return int(raw_pid) if prefix == "pid" else None
    except (TypeError, ValueError):
        return None


def _process_is_alive(pid: int | None) -> bool:
    if pid is None:
        # A lease owner without a verifiable local PID may be a production
        # logical owner (document-activation / knowledge-job).  Once its
        # durable lease has expired it must be reclaimable; treating an
        # unparseable owner as immortal strands the job forever.
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def claim_job(
    db: Any,
    *,
    job_id: str,
    lease_owner: str,
    lease_seconds: float = 600.0,
    expected_fencing_token: int | None = None,
    expected_branch: str | None = None,
    expected_scope: BroadcastScope | None = None,
) -> LeaseClaim | None:
    now = _now()

    def claim(conn: Any) -> LeaseClaim | None:
        row = conn.execute(
            """
            SELECT id, client_id, COALESCE(sandbox_id, '') AS sandbox_id,
                   job_type, status, payload_json, updated_at
              FROM knowledge_jobs
             WHERE id = ?
            """,
            (job_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("broadcast job was not durably registered")
        decoded = decode_job_envelope(
            job_id=str(row["id"] or ""),
            row_client_id=str(row["client_id"] or ""),
            row_sandbox_id=str(row["sandbox_id"] or ""),
            row_job_type=str(row["job_type"] or ""),
            row_status=str(row["status"] or ""),
            payload_json=str(row["payload_json"] or ""),
            row_updated_at=str(row["updated_at"] or ""),
        )
        if expected_branch is not None and decoded.branch != expected_branch:
            raise InvalidBroadcastJob("claimed branch does not match execution target")
        if expected_scope is not None and decoded.scope != expected_scope:
            raise InvalidBroadcastJob("claimed scope does not match execution target")
        if str(row["status"]) in {"completed", "canceled"}:
            return None
        payload = _strict_json_loads(
            str(row["payload_json"] or "{}"), field="payload_json"
        )
        transport = dict(payload.get("transport") or {})
        current_fence = int(transport.get("fencingToken") or 0)
        if expected_fencing_token is not None and expected_fencing_token != current_fence:
            raise RuntimeError("stale broadcast fencing token")
        if str(row["status"]) == "running":
            expiry_text = str(transport.get("leaseExpiresAt") or "")
            try:
                expired = datetime.fromisoformat(expiry_text) <= now
            except ValueError:
                expired = False
            old_owner = str(transport.get("leaseOwner") or "")
            if not expired or _process_is_alive(_owner_pid(old_owner)):
                return None
        next_fence = current_fence + 1
        transport.update(
            {
                "leaseOwner": lease_owner,
                "leaseExpiresAt": _iso(now + timedelta(seconds=max(1.0, lease_seconds))),
                "fencingToken": next_fence,
                "attempt": int(transport.get("attempt") or 0) + 1,
            }
        )
        payload["transport"] = transport
        conn.execute(
            """
            UPDATE knowledge_jobs
            SET status = 'running', payload_json = ?, started_at = COALESCE(started_at, ?),
                finished_at = NULL, last_error = '', updated_at = ?
            WHERE id = ?
            """,
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), _iso(now), _iso(now), job_id),
        )
        return LeaseClaim(
            job_id=job_id,
            lease_owner=lease_owner,
            fencing_token=next_fence,
            checkpoint=dict(transport.get("checkpoint") or {}),
        )

    return db.run_in_transaction(claim, mode="IMMEDIATE")


def assert_scope_still_authorized(db: Any, scope: BroadcastScope) -> None:
    current = resolve_scope(
        db,
        client_id=scope.client_id,
        source_scope=scope.source_scope,
        organization_id=scope.organization_id or None,
        sandbox_id=scope.sandbox_id or None,
        project_id=scope.project_id or None,
        input_version=scope.input_version,
    )
    if current != scope:
        raise PermissionError("broadcast frozen scope no longer matches authority")


def assert_checkpoint_source_still_authorized(
    db: Any,
    checkpoint: dict[str, Any] | None,
) -> None:
    """Fail closed when a delayed derivative no longer owns its exact source."""

    frozen = dict(checkpoint or {})
    source_id = str(frozen.get("sourceRegistryId") or "").strip()
    if not source_id:
        return
    document_id = str(frozen.get("documentId") or "").strip()
    v2_document_id = str(frozen.get("v2DocumentId") or "").strip()
    knowledge_document_id = str(frozen.get("knowledgeDocumentId") or "").strip()
    row = db.fetchone(
        """
        SELECT 1
          FROM source_registry sr
          JOIN documents d
            ON d.id=? AND d.client_id=sr.client_id
           AND d.lifecycle_status='active' AND d.is_searchable=1
          JOIN v2_documents vd
            ON vd.id=? AND vd.document_id=d.id AND vd.client_id=d.client_id
           AND vd.lifecycle_status='active' AND vd.is_searchable=1
          JOIN knowledge_documents kd
            ON kd.id=? AND kd.document_id=d.id AND kd.client_id=d.client_id
           AND kd.lifecycle_status='current'
         WHERE sr.source_id=? AND sr.client_id=? AND sr.status='active'
           AND sr.lifecycle_version=? AND sr.content_hash=?
        """,
        (
            document_id,
            v2_document_id,
            knowledge_document_id,
            source_id,
            str(frozen.get("clientId") or ""),
            int(frozen.get("sourceLifecycleVersion") or 0),
            str(frozen.get("sourceContentHash") or ""),
        ),
    )
    if row is None:
        raise PermissionError("broadcast exact source is no longer authoritative")


def cancel_checkpoint_source_jobs_in_transaction(
    conn: Any,
    *,
    source_registry_id: str,
    reason: str,
) -> int:
    """Cancel every unfinished durable derivative bound to one source receipt."""

    source_id = str(source_registry_id or "").strip()
    if not source_id:
        return 0
    # Lifecycle commands also run against upgraded legacy/minimal databases.
    # A missing optional job ledger must not abort the authoritative revoke
    # transaction.  Check the exact table explicitly and keep every other SQL
    # failure visible instead of broadly swallowing database errors.
    table_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_jobs'"
    ).fetchone()
    if table_exists is None:
        return 0
    rows = conn.execute(
        """
        SELECT id, payload_json
          FROM knowledge_jobs
         WHERE job_type LIKE ? AND status IN ('pending', 'running', 'failed')
        """,
        (f"{JOB_TYPE_PREFIX}%",),
    ).fetchall()
    cancelled = 0
    now = _iso(_now())
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"] or "{}"))
            checkpoint = dict((payload.get("transport") or {}).get("checkpoint") or {})
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if str(checkpoint.get("sourceRegistryId") or "") != source_id:
            continue
        cancelled += int(
            conn.execute(
                """
                UPDATE knowledge_jobs
                   SET status='canceled', last_error=?, finished_at=?, updated_at=?
                 WHERE id=? AND status IN ('pending', 'running', 'failed')
                """,
                (str(reason or "source_authority_changed")[:500], now, now, str(row["id"])),
            ).rowcount
        )
    return cancelled


def _finish(
    db: Any,
    *,
    claim: LeaseClaim,
    status: str,
    error: str,
    checkpoint: dict[str, Any] | None,
) -> bool:
    now = _now()

    def finish(conn: Any) -> bool:
        row = conn.execute(
            "SELECT status, payload_json FROM knowledge_jobs WHERE id = ?", (claim.job_id,)
        ).fetchone()
        if row is None or str(row["status"]) != "running":
            return False
        payload = json.loads(str(row["payload_json"] or "{}"))
        transport = dict(payload.get("transport") or {})
        if (
            str(transport.get("leaseOwner") or "") != claim.lease_owner
            or int(transport.get("fencingToken") or 0) != claim.fencing_token
        ):
            return False
        if checkpoint is not None:
            current_checkpoint = transport.get("checkpoint")
            if not isinstance(current_checkpoint, dict):
                raise InvalidBroadcastJob("invalid existing broadcast checkpoint")
            _assert_same_checkpoint_identity(current_checkpoint, checkpoint)
            transport["checkpoint"] = dict(checkpoint)
        transport["leaseExpiresAt"] = ""
        payload["transport"] = transport
        event_id = f"dcbe_{_hash(claim.job_id, str(claim.fencing_token), status)[:40]}"
        conn.execute(
            """
            INSERT OR IGNORE INTO knowledge_job_events(
                id, job_id, level, message, detail_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                claim.job_id,
                "error" if status == "failed" else "info",
                f"broadcast branch {status}",
                json.dumps(
                    {
                        "contractVersion": CONTRACT_VERSION,
                        "leaseOwner": claim.lease_owner,
                        "fencingToken": claim.fencing_token,
                        "checkpoint": transport.get("checkpoint") or {},
                        "error": error[:500],
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                _iso(now),
            ),
        )
        conn.execute(
            """
            UPDATE knowledge_jobs
            SET status = ?, payload_json = ?, processed_items = ?, last_error = ?,
                finished_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                status,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                1 if status == "completed" else 0,
                error[:500],
                _iso(now),
                _iso(now),
                claim.job_id,
            ),
        )
        return True

    return bool(db.run_in_transaction(finish, mode="IMMEDIATE"))


def complete_job(
    db: Any,
    claim: LeaseClaim,
    *,
    checkpoint: dict[str, Any] | None = None,
) -> bool:
    return _finish(db, claim=claim, status="completed", error="", checkpoint=checkpoint)


def fail_job(db: Any, claim: LeaseClaim, error: BaseException) -> bool:
    return _finish(
        db,
        claim=claim,
        status="failed",
        error=f"{error.__class__.__name__}: {error}",
        checkpoint=None,
    )
