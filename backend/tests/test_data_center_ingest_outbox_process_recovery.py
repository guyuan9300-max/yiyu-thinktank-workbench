from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap

from app.db import Database
from app.services import data_center_ingest_outbox as outbox


def _claimed_outbox(tmp_path) -> tuple[Database, str]:
    db = Database(tmp_path / "app.db")
    outbox.ensure_data_center_ingest_outbox_schema(db)
    outbox_id = db.run_in_transaction(
        lambda conn: outbox.register_data_center_ingest_outbox_in_transaction(
            conn,
            job_type=outbox.WEEKLY_REVIEW_JOB,
            source_id="review_crash_recovery",
            source_version_id="review_version_crash_recovery",
            sandbox_id="sbx_test",
            organization_id="org_test",
            payload={
                "reviewId": "review_crash_recovery",
                "reviewVersionId": "review_version_crash_recovery",
            },
        )
    )
    assert outbox._claim(db, outbox_id) is not None
    return db, outbox_id


def test_same_live_process_cannot_steal_its_own_unexpired_claim(tmp_path) -> None:
    db, outbox_id = _claimed_outbox(tmp_path)

    assert outbox.recover_interrupted_data_center_ingest_outbox(db) == 0
    row = db.fetchone(
        "SELECT state, claim_owner_id, claim_owner_pid FROM data_center_ingest_outbox WHERE outbox_id=?",
        (outbox_id,),
    )
    assert row["state"] == "processing"
    assert row["claim_owner_id"] == outbox._PROCESS_INSTANCE_ID
    assert row["claim_owner_pid"] == os.getpid()


def test_new_process_immediately_recovers_proven_dead_local_owner(tmp_path) -> None:
    db, outbox_id = _claimed_outbox(tmp_path)
    db.execute(
        """
        UPDATE data_center_ingest_outbox
           SET claim_owner_id='process_before_crash', claim_owner_pid=987654321
         WHERE outbox_id=?
        """,
        (outbox_id,),
    )

    recovered = outbox.recover_interrupted_data_center_ingest_outbox(
        db,
        process_instance_id="process_after_restart",
        process_pid=os.getpid(),
        pid_is_alive=lambda pid: False,
    )

    assert recovered == 1
    row = db.fetchone(
        """
        SELECT state, claim_token, claim_owner_id, claim_owner_host,
               claim_owner_pid, lease_expires_at, last_error_code
          FROM data_center_ingest_outbox WHERE outbox_id=?
        """,
        (outbox_id,),
    )
    assert row["state"] == "retry"
    assert row["claim_token"] == ""
    assert row["claim_owner_id"] == ""
    assert row["claim_owner_host"] == ""
    assert row["claim_owner_pid"] is None
    assert row["lease_expires_at"] is None
    assert row["last_error_code"] == "settlement_process_interrupted"


def test_new_process_does_not_steal_a_live_owner_on_same_host(tmp_path) -> None:
    db, outbox_id = _claimed_outbox(tmp_path)
    db.execute(
        """
        UPDATE data_center_ingest_outbox
           SET claim_owner_id='another_live_process', claim_owner_pid=4242
         WHERE outbox_id=?
        """,
        (outbox_id,),
    )

    recovered = outbox.recover_interrupted_data_center_ingest_outbox(
        db,
        process_instance_id="this_process",
        process_pid=os.getpid(),
        pid_is_alive=lambda pid: True,
    )

    assert recovered == 0
    assert db.fetchone(
        "SELECT state FROM data_center_ingest_outbox WHERE outbox_id=?", (outbox_id,)
    )["state"] == "processing"


def test_real_child_process_exit_is_recovered_without_waiting_for_lease(tmp_path) -> None:
    db_path = tmp_path / "crashed-process.db"
    child = textwrap.dedent(
        """
        import os
        import sys
        from pathlib import Path
        from app.db import Database
        from app.services import data_center_ingest_outbox as outbox

        db = Database(Path(sys.argv[1]))
        outbox.ensure_data_center_ingest_outbox_schema(db)
        outbox_id = db.run_in_transaction(
            lambda conn: outbox.register_data_center_ingest_outbox_in_transaction(
                conn,
                job_type=outbox.WEEKLY_REVIEW_JOB,
                source_id="review_real_process_crash",
                source_version_id="review_version_real_process_crash",
                sandbox_id="sbx_test",
                organization_id="org_test",
                payload={
                    "reviewId": "review_real_process_crash",
                    "reviewVersionId": "review_version_real_process_crash",
                },
            )
        )
        assert outbox._claim(db, outbox_id) is not None
        os._exit(0)
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", child, str(db_path)],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr

    db = Database(db_path)
    before = db.fetchone(
        "SELECT state, claim_owner_pid, lease_expires_at FROM data_center_ingest_outbox"
    )
    assert before["state"] == "processing"
    assert before["lease_expires_at"]
    assert before["claim_owner_pid"] != os.getpid()

    assert outbox.recover_interrupted_data_center_ingest_outbox(db) == 1
    after = db.fetchone(
        "SELECT state, last_error_code FROM data_center_ingest_outbox"
    )
    assert after["state"] == "retry"
    assert after["last_error_code"] == "settlement_process_interrupted"
