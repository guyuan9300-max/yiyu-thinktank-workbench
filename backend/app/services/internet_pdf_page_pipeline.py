"""Durable, page-safe execution lane for internet PDF extraction.

``knowledge_jobs`` and ``knowledge_job_events`` remain the only execution
authority.  ``internet_pdf_page_artifacts`` is a rebuildable OCR derivative:
one deterministic row per source-version/page.  A page row and the job
checkpoint are committed in the same ``BEGIN IMMEDIATE`` transaction.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable


CONTRACT_VERSION = "yiyu.internet-pdf-page-pipeline.v1"
JOB_TYPE = "internet_pdf_page_ocr_v1"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _run_transaction(db: Any, callback: Callable[[Any], Any]) -> Any:
    runner = getattr(db, "run_in_transaction")
    try:
        return runner(callback, mode="IMMEDIATE")
    except TypeError as exc:
        if "mode" not in str(exc):
            raise
        return runner(callback)


@dataclass(frozen=True)
class PdfJobScope:
    v2_document_id: str
    document_id: str
    client_id: str
    sandbox_id: str
    organization_id: str
    source_path: str
    snapshot_path: str
    source_version: str
    total_pages: int


@dataclass(frozen=True)
class PdfJobClaim:
    job_id: str
    lease_owner: str
    fencing_token: int
    checkpoint: dict[str, Any]


@dataclass(frozen=True)
class PageDraft:
    content: str
    error: str = ""


@dataclass(frozen=True)
class PageRunResult:
    job_id: str
    last_committed_page: int
    stopped: bool
    artifact_ids: tuple[str, ...]
    failed_page: int | None = None
    failure_reason: str = ""


def ensure_pipeline_schema(db: Any) -> None:
    """Install the isolated-candidate tables used by this lane.

    The first two ``CREATE`` statements are compatibility scaffolding for
    disposable tests.  A normal Yiyu database already owns those tables.
    This function is never run against the user's live database by this task.
    """

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge_jobs (
            id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            sandbox_id TEXT,
            job_type TEXT NOT NULL,
            status TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            total_items INTEGER NOT NULL DEFAULT 0,
            processed_items INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge_job_events (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            level TEXT NOT NULL,
            message TEXT NOT NULL,
            detail_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY(job_id) REFERENCES knowledge_jobs(id) ON DELETE CASCADE
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS internet_pdf_page_artifacts (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            v2_document_id TEXT NOT NULL,
            page_number INTEGER NOT NULL CHECK(page_number > 0),
            source_version TEXT NOT NULL,
            artifact_status TEXT NOT NULL CHECK(artifact_status IN ('ready','empty','failed')),
            content TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL,
            error TEXT NOT NULL DEFAULT '',
            committed_fencing_token INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(job_id, page_number),
            FOREIGN KEY(job_id) REFERENCES knowledge_jobs(id) ON DELETE CASCADE
        )
        """
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_internet_pdf_page_artifacts_job_page
        ON internet_pdf_page_artifacts(job_id, page_number)
        """
    )
    columns = {
        str(row["name"])
        for row in db.fetchall("PRAGMA table_info(knowledge_jobs)")
    }
    if "sandbox_id" not in columns:
        db.execute("ALTER TABLE knowledge_jobs ADD COLUMN sandbox_id TEXT")


def ensure_pdf_job(
    db: Any,
    *,
    v2_document_id: str,
    document_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    source_path: Path,
    snapshot_path: Path,
    source_version: str,
    total_pages: int,
) -> str:
    ensure_pipeline_schema(db)
    normalized_path = str(source_path.expanduser().resolve(strict=False))
    normalized_snapshot = str(snapshot_path.expanduser().resolve(strict=False))
    normalized_sandbox = str(sandbox_id or "").strip()
    if not normalized_sandbox:
        raise RuntimeError("internet PDF job requires a persisted sandbox scope")
    scope = PdfJobScope(
        v2_document_id=str(v2_document_id),
        document_id=str(document_id),
        client_id=str(client_id),
        sandbox_id=normalized_sandbox,
        organization_id=str(organization_id or "").strip(),
        source_path=normalized_path,
        snapshot_path=normalized_snapshot,
        source_version=str(source_version),
        total_pages=max(1, int(total_pages)),
    )
    scope_json = asdict(scope)
    job_id = f"pdfocr_{_digest(CONTRACT_VERSION, json.dumps(scope_json, sort_keys=True))[:40]}"

    def register(conn: Any) -> str:
        existing = conn.execute(
            "SELECT job_type, payload_json FROM knowledge_jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        if existing is not None:
            payload = json.loads(str(existing["payload_json"] or "{}"))
            if str(existing["job_type"]) != JOB_TYPE or payload.get("scope") != scope_json:
                raise RuntimeError("internet PDF job identity collision")
            return job_id
        now = _iso(_utc_now())
        payload = {
            "contractVersion": CONTRACT_VERSION,
            "scope": scope_json,
            "transport": {
                "leaseOwner": "",
                "leaseExpiresAt": "",
                "leaseDurationSeconds": 0.0,
                "fencingToken": 0,
                "attempt": 0,
                "checkpoint": {"lastCommittedPage": 0},
            },
        }
        conn.execute(
            """
            INSERT INTO knowledge_jobs(
                id, client_id, sandbox_id, job_type, status, payload_json, total_items,
                processed_items, last_error, created_at, updated_at
            ) VALUES(?, ?, ?, ?, 'queued', ?, ?, 0, '', ?, ?)
            """,
            (
                job_id,
                scope.client_id,
                scope.sandbox_id,
                JOB_TYPE,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                scope.total_pages,
                now,
                now,
            ),
        )
        return job_id

    return str(_run_transaction(db, register))


def _owner_pid(owner: str) -> int | None:
    try:
        prefix, raw_pid, _nonce = owner.split(":", 2)
        return int(raw_pid) if prefix == "pid" else None
    except (TypeError, ValueError):
        return None


def _owner_is_alive(owner: str) -> bool:
    pid = _owner_pid(owner)
    if pid is None:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def claim_pdf_job(
    db: Any,
    *,
    job_id: str,
    lease_owner: str,
    lease_seconds: float = 600.0,
    now: datetime | None = None,
) -> PdfJobClaim | None:
    claim_time = now or _utc_now()
    duration = max(1.0, float(lease_seconds))

    def claim(conn: Any) -> PdfJobClaim | None:
        row = conn.execute(
            "SELECT status, payload_json FROM knowledge_jobs WHERE id=? AND job_type=?",
            (job_id, JOB_TYPE),
        ).fetchone()
        if row is None:
            raise RuntimeError("internet PDF job is not registered")
        status = str(row["status"] or "")
        if status == "completed":
            return None
        if status not in {"queued", "running", "failed"}:
            raise RuntimeError(f"invalid public internet PDF job status: {status}")
        payload = json.loads(str(row["payload_json"] or "{}"))
        transport = dict(payload.get("transport") or {})
        current_owner = str(transport.get("leaseOwner") or "")
        current_fence = int(transport.get("fencingToken") or 0)
        if status == "running":
            try:
                expired = datetime.fromisoformat(
                    str(transport.get("leaseExpiresAt") or "")
                ) <= claim_time
            except ValueError:
                expired = False
            if not expired or _owner_is_alive(current_owner):
                return None
        next_fence = current_fence + 1
        transport.update(
            {
                "leaseOwner": str(lease_owner),
                "leaseExpiresAt": _iso(claim_time + timedelta(seconds=duration)),
                "leaseDurationSeconds": duration,
                "fencingToken": next_fence,
                "attempt": int(transport.get("attempt") or 0) + 1,
            }
        )
        payload["transport"] = transport
        now_text = _iso(claim_time)
        conn.execute(
            """
            UPDATE knowledge_jobs
            SET status='running', payload_json=?,
                started_at=COALESCE(started_at, ?), finished_at=NULL,
                last_error='', updated_at=?
            WHERE id=?
            """,
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), now_text, now_text, job_id),
        )
        return PdfJobClaim(
            job_id=job_id,
            lease_owner=str(lease_owner),
            fencing_token=next_fence,
            checkpoint=dict(transport.get("checkpoint") or {}),
        )

    return _run_transaction(db, claim)


def _active_payload(conn: Any, claim: PdfJobClaim) -> tuple[dict[str, Any], dict[str, Any]] | None:
    row = conn.execute(
        "SELECT status, payload_json FROM knowledge_jobs WHERE id=? AND job_type=?",
        (claim.job_id, JOB_TYPE),
    ).fetchone()
    if row is None or str(row["status"] or "") != "running":
        return None
    payload = json.loads(str(row["payload_json"] or "{}"))
    transport = dict(payload.get("transport") or {})
    if (
        str(transport.get("leaseOwner") or "") != claim.lease_owner
        or int(transport.get("fencingToken") or 0) != claim.fencing_token
    ):
        return None
    return payload, transport


def artifact_id_for_page(job_id: str, page_number: int, source_version: str) -> str:
    return f"pdfpage_{_digest(CONTRACT_VERSION, job_id, source_version, str(page_number))[:40]}"


def commit_page_artifact(
    db: Any,
    claim: PdfJobClaim,
    *,
    page_number: int,
    draft: PageDraft,
    now: datetime | None = None,
) -> str | None:
    commit_time = now or _utc_now()
    page = int(page_number)

    def commit(conn: Any) -> str | None:
        active = _active_payload(conn, claim)
        if active is None:
            return None
        payload, transport = active
        checkpoint = dict(transport.get("checkpoint") or {})
        last_page = int(checkpoint.get("lastCommittedPage") or 0)
        scope = dict(payload.get("scope") or {})
        source_version = str(scope.get("source_version") or "")
        artifact_id = artifact_id_for_page(claim.job_id, page, source_version)
        content = str(draft.content or "")
        error = str(draft.error or "")[:1000]
        artifact_status = "failed" if error else ("ready" if content else "empty")
        if artifact_status == "failed" and not error:
            error = "PDF page extraction failed without a reason"
        content_hash = _digest(source_version, str(page), content, error)

        if page <= last_page:
            existing = conn.execute(
                "SELECT content_hash FROM internet_pdf_page_artifacts WHERE id=?",
                (artifact_id,),
            ).fetchone()
            if existing is None or str(existing["content_hash"] or "") != content_hash:
                raise RuntimeError("committed PDF page artifact differs from retry")
            return artifact_id
        if page != last_page + 1:
            raise RuntimeError(
                f"out-of-order PDF page commit: expected {last_page + 1}, got {page}"
            )
        existing = conn.execute(
            "SELECT content_hash, artifact_status FROM internet_pdf_page_artifacts WHERE id=?",
            (artifact_id,),
        ).fetchone()
        if (
            existing is not None
            and str(existing["artifact_status"] or "") != "failed"
            and str(existing["content_hash"] or "") != content_hash
        ):
            raise RuntimeError("deterministic PDF page artifact collision")
        now_text = _iso(commit_time)
        if existing is None:
            conn.execute(
                """
                INSERT INTO internet_pdf_page_artifacts(
                    id, job_id, v2_document_id, page_number, source_version,
                    artifact_status, content, content_hash, error,
                    committed_fencing_token, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    claim.job_id,
                    str(scope.get("v2_document_id") or ""),
                    page,
                    source_version,
                    artifact_status,
                    content,
                    content_hash,
                    error,
                    claim.fencing_token,
                    now_text,
                    now_text,
                ),
            )
        elif str(existing["artifact_status"] or "") == "failed":
            conn.execute(
                """
                UPDATE internet_pdf_page_artifacts
                   SET artifact_status=?, content=?, content_hash=?, error=?,
                       committed_fencing_token=?, updated_at=?
                 WHERE id=?
                """,
                (
                    artifact_status,
                    content,
                    content_hash,
                    error,
                    claim.fencing_token,
                    now_text,
                    artifact_id,
                ),
            )
        if artifact_status == "failed":
            transport["leaseOwner"] = ""
            transport["leaseExpiresAt"] = ""
            payload["transport"] = transport
            conn.execute(
                """
                UPDATE knowledge_jobs
                   SET status='failed', payload_json=?, last_error=?, updated_at=?
                 WHERE id=?
                """,
                (
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    error,
                    now_text,
                    claim.job_id,
                ),
            )
            event_id = f"pdfpageevt_{_digest(claim.job_id, str(page), 'failed', str(claim.fencing_token))[:40]}"
            conn.execute(
                """
                INSERT OR IGNORE INTO knowledge_job_events(
                    id, job_id, level, message, detail_json, created_at
                ) VALUES(?, ?, 'error', 'internet pdf page failed', ?, ?)
                """,
                (
                    event_id,
                    claim.job_id,
                    json.dumps(
                        {
                            "artifactId": artifact_id,
                            "pageNumber": page,
                            "reason": error,
                            "fencingToken": claim.fencing_token,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    now_text,
                ),
            )
            return artifact_id
        checkpoint["lastCommittedPage"] = page
        checkpoint["lastArtifactId"] = artifact_id
        transport["checkpoint"] = checkpoint
        duration = max(1.0, float(transport.get("leaseDurationSeconds") or 600.0))
        renewed_expiry = commit_time + timedelta(seconds=duration)
        try:
            current_expiry = datetime.fromisoformat(
                str(transport.get("leaseExpiresAt") or "")
            )
        except ValueError:
            current_expiry = renewed_expiry
        # A wall-clock correction must never shorten a live lease. The fencing
        # token remains the write authority; this only keeps its expiry monotonic.
        transport["leaseExpiresAt"] = _iso(max(current_expiry, renewed_expiry))
        payload["transport"] = transport
        conn.execute(
            "UPDATE knowledge_jobs SET payload_json=?, processed_items=?, updated_at=? WHERE id=?",
            (
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                page,
                now_text,
                claim.job_id,
            ),
        )
        event_id = f"pdfpageevt_{_digest(claim.job_id, str(page), artifact_status)[:40]}"
        conn.execute(
            """
            INSERT OR IGNORE INTO knowledge_job_events(
                id, job_id, level, message, detail_json, created_at
            ) VALUES(?, ?, 'info', 'internet pdf page committed', ?, ?)
            """,
            (
                event_id,
                claim.job_id,
                json.dumps(
                    {
                        "artifactId": artifact_id,
                        "pageNumber": page,
                        "artifactStatus": artifact_status,
                        "fencingToken": claim.fencing_token,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now_text,
            ),
        )
        return artifact_id

    return _run_transaction(db, commit)


def pause_pdf_job(db: Any, claim: PdfJobClaim, *, reason: str) -> bool:
    now = _utc_now()

    def pause(conn: Any) -> bool:
        active = _active_payload(conn, claim)
        if active is None:
            return False
        payload, transport = active
        transport["leaseOwner"] = ""
        transport["leaseExpiresAt"] = ""
        payload["transport"] = transport
        now_text = _iso(now)
        conn.execute(
            """
            UPDATE knowledge_jobs
            SET status='queued', payload_json=?, last_error=?, updated_at=?
            WHERE id=?
            """,
            (
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                str(reason)[:500],
                now_text,
                claim.job_id,
            ),
        )
        event_id = f"pdfpause_{_digest(claim.job_id, str(claim.fencing_token))[:40]}"
        conn.execute(
            """
            INSERT OR IGNORE INTO knowledge_job_events(
                id, job_id, level, message, detail_json, created_at
            ) VALUES(?, ?, 'info', 'internet pdf paused at safe page boundary', ?, ?)
            """,
            (
                event_id,
                claim.job_id,
                json.dumps(
                    {
                        "reason": str(reason),
                        "fencingToken": claim.fencing_token,
                        "checkpoint": transport.get("checkpoint") or {},
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now_text,
            ),
        )
        return True

    return bool(_run_transaction(db, pause))


def fail_pdf_job(db: Any, claim: PdfJobClaim, *, reason: str) -> bool:
    """Release a live lease into a retryable failed state with an explicit reason."""
    now = _utc_now()
    normalized_reason = str(reason or "internet PDF job failed without a reason")[:1000]

    def fail(conn: Any) -> bool:
        active = _active_payload(conn, claim)
        if active is None:
            return False
        payload, transport = active
        transport["leaseOwner"] = ""
        transport["leaseExpiresAt"] = ""
        payload["transport"] = transport
        now_text = _iso(now)
        conn.execute(
            """
            UPDATE knowledge_jobs
               SET status='failed', payload_json=?, last_error=?, updated_at=?
             WHERE id=?
            """,
            (
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                normalized_reason,
                now_text,
                claim.job_id,
            ),
        )
        event_id = f"pdffail_{_digest(claim.job_id, str(claim.fencing_token))[:40]}"
        conn.execute(
            """
            INSERT OR IGNORE INTO knowledge_job_events(
                id, job_id, level, message, detail_json, created_at
            ) VALUES(?, ?, 'error', 'internet pdf failed', ?, ?)
            """,
            (
                event_id,
                claim.job_id,
                json.dumps(
                    {
                        "reason": normalized_reason,
                        "fencingToken": claim.fencing_token,
                        "checkpoint": transport.get("checkpoint") or {},
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now_text,
            ),
        )
        return True

    return bool(_run_transaction(db, fail))


def complete_pdf_job(db: Any, claim: PdfJobClaim) -> bool:
    now = _utc_now()

    def complete(conn: Any) -> bool:
        active = _active_payload(conn, claim)
        if active is None:
            return False
        payload, transport = active
        scope = dict(payload.get("scope") or {})
        checkpoint = dict(transport.get("checkpoint") or {})
        total_pages = int(scope.get("total_pages") or 0)
        if int(checkpoint.get("lastCommittedPage") or 0) < total_pages:
            return False
        accepted = conn.execute(
            """
            SELECT COUNT(*) AS count
              FROM internet_pdf_page_artifacts
             WHERE job_id=? AND artifact_status IN ('ready', 'empty')
            """,
            (claim.job_id,),
        ).fetchone()
        if int(accepted["count"] or 0) != total_pages:
            return False
        transport["leaseOwner"] = ""
        transport["leaseExpiresAt"] = ""
        payload["transport"] = transport
        now_text = _iso(now)
        event_id = f"pdfdone_{_digest(claim.job_id)[:40]}"
        conn.execute(
            """
            INSERT OR IGNORE INTO knowledge_job_events(
                id, job_id, level, message, detail_json, created_at
            ) VALUES(?, ?, 'info', 'internet pdf completed', ?, ?)
            """,
            (
                event_id,
                claim.job_id,
                json.dumps(
                    {
                        "fencingToken": claim.fencing_token,
                        "checkpoint": checkpoint,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                now_text,
            ),
        )
        conn.execute(
            """
            UPDATE knowledge_jobs
            SET status='completed', payload_json=?, processed_items=?,
                last_error='', finished_at=?, updated_at=?
            WHERE id=?
            """,
            (
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                total_pages,
                now_text,
                now_text,
                claim.job_id,
            ),
        )
        return True

    return bool(_run_transaction(db, complete))


def load_page_artifacts(db: Any, *, job_id: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in db.fetchall(
            """
            SELECT id, page_number, artifact_status, content, content_hash, error
            FROM internet_pdf_page_artifacts
            WHERE job_id=?
            ORDER BY page_number ASC
            """,
            (job_id,),
        )
    ]


def recover_expired_dead_pdf_jobs(
    db: Any,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Release only expired leases whose persisted PID is no longer alive."""
    ensure_pipeline_schema(db)
    recovery_time = now or _utc_now()

    def recover(conn: Any) -> list[dict[str, Any]]:
        rows = conn.execute(
            """SELECT id, payload_json FROM knowledge_jobs
               WHERE job_type=? AND status='running'""",
            (JOB_TYPE,),
        ).fetchall()
        recovered: list[dict[str, Any]] = []
        for row in rows:
            payload = json.loads(str(row["payload_json"] or "{}"))
            transport = dict(payload.get("transport") or {})
            owner = str(transport.get("leaseOwner") or "")
            try:
                expired = datetime.fromisoformat(
                    str(transport.get("leaseExpiresAt") or "")
                ) <= recovery_time
            except ValueError:
                expired = False
            if not expired or _owner_is_alive(owner):
                continue
            transport["leaseOwner"] = ""
            transport["leaseExpiresAt"] = ""
            payload["transport"] = transport
            now_text = _iso(recovery_time)
            conn.execute(
                """UPDATE knowledge_jobs
                   SET status='queued', payload_json=?, last_error=?, updated_at=?
                   WHERE id=? AND status='running'""",
                (
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    "expired dead PDF lease recovered",
                    now_text,
                    str(row["id"]),
                ),
            )
            event_id = f"pdfrecover_{_digest(str(row['id']), str(transport.get('fencingToken') or 0))[:40]}"
            conn.execute(
                """INSERT OR IGNORE INTO knowledge_job_events(
                       id, job_id, level, message, detail_json, created_at
                   ) VALUES(?, ?, 'warning', 'expired dead internet pdf lease recovered', ?, ?)""",
                (
                    event_id,
                    str(row["id"]),
                    json.dumps(
                        {
                            "expiredOwner": owner,
                            "fencingToken": int(transport.get("fencingToken") or 0),
                            "checkpoint": transport.get("checkpoint") or {},
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    now_text,
                ),
            )
            recovered_scope = dict(payload.get("scope") or {})
            recovered_scope["_job_id"] = str(row["id"])
            recovered.append(recovered_scope)
        return recovered

    return list(_run_transaction(db, recover))


def run_pdf_pages(
    db: Any,
    claim: PdfJobClaim,
    *,
    total_pages: int,
    process_page: Callable[[int], PageDraft],
    verify_source: Callable[[], None] | None = None,
    stop_event: Any | None = None,
    after_page_commit: Callable[[int, str], None] | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> PageRunResult:
    last_page = int(claim.checkpoint.get("lastCommittedPage") or 0)
    artifact_ids: list[str] = []
    if stop_event is not None and stop_event.is_set():
        pause_pdf_job(db, claim, reason="shutdown requested before next page")
        return PageRunResult(claim.job_id, last_page, True, ())

    for page_number in range(last_page + 1, max(1, int(total_pages)) + 1):
        try:
            if verify_source is not None:
                verify_source()
            draft = process_page(page_number)
            if stop_event is not None and stop_event.is_set():
                if not pause_pdf_job(
                    db,
                    claim,
                    reason="shutdown requested before current page commit",
                ):
                    raise RuntimeError("internet PDF lease lost before safe shutdown pause")
                return PageRunResult(
                    claim.job_id,
                    last_page,
                    True,
                    tuple(artifact_ids),
                )
            if verify_source is not None:
                verify_source()
        except Exception as exc:  # noqa: BLE001 - the failure is persisted below
            draft = PageDraft(
                content="",
                error=f"{type(exc).__name__}: {exc}"[:1000],
            )
        artifact_id = commit_page_artifact(
            db,
            claim,
            page_number=page_number,
            draft=draft,
            now=clock(),
        )
        if artifact_id is None:
            raise RuntimeError("internet PDF page lease lost before commit")
        artifact_ids.append(artifact_id)
        if draft.error:
            return PageRunResult(
                claim.job_id,
                last_page,
                False,
                tuple(artifact_ids),
                failed_page=page_number,
                failure_reason=str(draft.error),
            )
        last_page = page_number
        if after_page_commit is not None:
            after_page_commit(page_number, artifact_id)
        if stop_event is not None and stop_event.is_set():
            if not pause_pdf_job(db, claim, reason="shutdown requested after page commit"):
                raise RuntimeError("internet PDF lease lost before safe shutdown pause")
            return PageRunResult(
                claim.job_id,
                last_page,
                True,
                tuple(artifact_ids),
            )
    return PageRunResult(
        claim.job_id,
        last_page,
        False,
        tuple(artifact_ids),
    )
