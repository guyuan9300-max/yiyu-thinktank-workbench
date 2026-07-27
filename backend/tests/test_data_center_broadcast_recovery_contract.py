from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.db import Database
from app.services import data_center_broadcast_jobs as jobs


def _seed_registered_job(db: Database) -> str:
    now = "2026-07-20T00:00:00+00:00"
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, identity_state, created_at, updated_at
        ) VALUES ('sandbox-recovery', 'organization', 'Recovery', 'active',
                  'org-recovery', 'verified', ?, ?)
        """,
        (now, now),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES ('client-recovery', 'sandbox-recovery', 'Recovery', '', '', '', '', '', ?, ?)
        """,
        (now, now),
    )
    scope = jobs.resolve_scope(
        db,
        client_id="client-recovery",
        source_scope="recovery-contract",
        organization_id="org-recovery",
        sandbox_id="sandbox-recovery",
        project_id="project-recovery",
        input_version="input-v1",
    )
    root_job_id, idempotency_key = jobs.operation_identity(
        scope,
        job_id=None,
        idempotency_key="recovery-operation",
    )
    branch_job_id = jobs.branch_job_id(root_job_id, "portrait")
    db.run_in_transaction(
        lambda conn: jobs.ensure_job(
            conn,
            job_id=branch_job_id,
            root_job_id=root_job_id,
            idempotency_key=idempotency_key,
            branch="portrait",
            scope=scope,
            checkpoint={"phase": "registered"},
        ),
        mode="IMMEDIATE",
    )
    return branch_job_id


@pytest.mark.parametrize(
    "production_owner",
    (
        "document-activation:999999:stale-worker",
        "knowledge-job:stale-import-job",
    ),
)
def test_expired_non_pid_production_lease_is_reclaimable(
    tmp_path: Path,
    production_owner: str,
) -> None:
    """Production owner formats must not turn an expired lease into an immortal job."""

    db = Database(tmp_path / "expired-production-owner.db")
    job_id = _seed_registered_job(db)
    first = jobs.claim_job(
        db,
        job_id=job_id,
        lease_owner=production_owner,
        lease_seconds=30.0,
    )
    assert first is not None and first.fencing_token == 1

    row = db.fetchone("SELECT payload_json FROM knowledge_jobs WHERE id = ?", (job_id,))
    assert row is not None
    payload = json.loads(str(row["payload_json"] or "{}"))
    payload["transport"]["leaseExpiresAt"] = "2000-01-01T00:00:00+00:00"
    db.execute(
        "UPDATE knowledge_jobs SET payload_json = ? WHERE id = ?",
        (json.dumps(payload, ensure_ascii=False, sort_keys=True), job_id),
    )

    recovered = jobs.claim_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:recovery-worker",
        lease_seconds=30.0,
    )
    assert recovered is not None
    assert recovered.fencing_token == first.fencing_token + 1
    db.conn.close()


def test_canceled_job_is_terminal_and_can_never_be_claimed(tmp_path: Path) -> None:
    """A lifecycle cancellation is an authority decision, not a retryable transport state."""

    db = Database(tmp_path / "canceled-terminal.db")
    job_id = _seed_registered_job(db)
    db.execute(
        "UPDATE knowledge_jobs SET status = 'canceled', last_error = 'source_revoked' WHERE id = ?",
        (job_id,),
    )

    claim = jobs.claim_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:must-not-run",
    )

    row = db.fetchone("SELECT status FROM knowledge_jobs WHERE id = ?", (job_id,))
    assert claim is None
    assert row is not None and row["status"] == "canceled"
    db.conn.close()
