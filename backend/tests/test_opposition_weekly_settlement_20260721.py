from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import app.main as app_main
from app.db import Database
from app.main import create_app
from app.services.data_center_ingest import ingest_weekly_review_by_id, ingest_user_input
from app.services.data_center_ingest_outbox import (
    DataCenterSettlementError,
    _claim,
    _validate_ingest_event,
    ensure_data_center_ingest_outbox_schema,
    recover_interrupted_data_center_ingest_outbox,
    register_data_center_ingest_outbox_in_transaction,
)
from tests.test_document_materialization_receipts import _canonical
from tests.test_source_registry_fail_closed_gate import _client, _db


def _payload(week: str, note: str, task_entries: list[dict] | None = None) -> dict:
    return {
        "weekLabel": week,
        "workFreeNote": note,
        "personalGrowthNote": "",
        "personalPrivateNote": "",
        "taskEntries": task_entries or [],
    }


@pytest.mark.parametrize(
    ("mutation", "expected_error"),
    [
        ("sandbox_id='sbx_foreign'", "weekly_review_entry_task_sandbox_mismatch"),
        ("organization_id='org_foreign'", "weekly_review_entry_task_organization_mismatch"),
    ],
)
def test_cross_scope_task_cannot_enter_frozen_review(
    tmp_path, mutation: str, expected_error: str
) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        list_id = client.get("/api/v1/tasks").json()["lists"][0]["id"]
        task_id = client.post(
            "/api/v1/tasks",
            json={
                "title": "原范围任务",
                "desc": "",
                "priority": "normal",
                "listId": list_id,
                "scopeMode": "COLLAB_SHARED",
            },
        ).json()["id"]
        payload = _payload(
            "2026-W43",
            "跨范围冻结攻击",
            [{"taskId": task_id, "contentDomain": "work", "note": "不可泄露", "structuredNote": {}}],
        )
        with patch("app.main.ingest_weekly_review_by_id", side_effect=RuntimeError("freeze-only")):
            first = client.post("/api/v1/reviews/weekly", json=payload)
        assert first.status_code == 503
        version = db.fetchone("SELECT id, review_id FROM weekly_review_versions LIMIT 1")
        entry_events_before = db.scalar(
            "SELECT COUNT(*) FROM data_center_ingest_events WHERE source_type='weekly_review_entry'"
        )
        task_facts_before = db.scalar(
            "SELECT COUNT(*) FROM memory_facts WHERE scope_type='task' AND scope_id=?",
            (task_id,),
        )
        db.execute(f"UPDATE tasks SET {mutation} WHERE id=?", (task_id,))
        with pytest.raises(RuntimeError, match=expected_error):
            ingest_weekly_review_by_id(
                db,
                tmp_path / "data",
                version["review_id"],
                include_legacy_writeback=False,
                review_version_id=version["id"],
            )
        assert db.scalar(
            "SELECT COUNT(*) FROM data_center_ingest_events WHERE source_type='weekly_review_entry'"
        ) == entry_events_before
        assert db.scalar(
            "SELECT COUNT(*) FROM memory_facts WHERE scope_type='task' AND scope_id=?",
            (task_id,),
        ) == task_facts_before


def test_completed_outbox_payload_is_immutable(tmp_path) -> None:
    db = Database(tmp_path / "app.db")
    ensure_data_center_ingest_outbox_schema(db)

    def register(payload: dict) -> str:
        return db.run_in_transaction(
            lambda conn: register_data_center_ingest_outbox_in_transaction(
                conn,
                job_type="weekly_review_publish",
                source_id="review_A",
                source_version_id="version_1",
                sandbox_id="sbx_A",
                organization_id="org_A",
                payload=payload,
            )
        )

    outbox_id = register({"reviewId": "review_A", "reviewVersionId": "version_1", "note": "A"})
    db.execute(
        "UPDATE data_center_ingest_outbox SET state='completed', result_json=? WHERE outbox_id=?",
        (json.dumps({"status": "completed", "marker": "A"}), outbox_id),
    )
    before = dict(db.fetchone("SELECT state, payload_json, result_json FROM data_center_ingest_outbox"))
    with pytest.raises(DataCenterSettlementError, match="不同的冻结内容") as error:
        register({"reviewId": "review_A", "reviewVersionId": "version_1", "note": "B"})
    assert error.value.code == "settlement_identity_conflict"
    assert dict(db.fetchone("SELECT state, payload_json, result_json FROM data_center_ingest_outbox")) == before


@pytest.mark.parametrize("status", ["skipped_empty", "private_stored"])
def test_non_public_status_cannot_complete_weekly_outbox(tmp_path, status: str) -> None:
    with patch(
        "app.main.ingest_weekly_review_by_id",
        return_value={"status": status, "ingestEventId": "fake", "documentId": None, "errorMessage": ""},
    ):
        with TestClient(create_app(tmp_path / status / "data")) as client:
            response = client.post("/api/v1/reviews/weekly", json=_payload("2026-W44", "不能假成功"))
            row = client.app.state.app_state.db.fetchone(
                "SELECT state, last_error_code FROM data_center_ingest_outbox"
            )
    assert response.status_code == 503
    assert dict(row) == {"state": "retry", "last_error_code": "settlement_result_not_ready"}


def test_active_document_receipt_is_accepted_before_revocation(tmp_path) -> None:
    db = _db(tmp_path)
    _client(db)
    document = _canonical(db, tmp_path)
    result = ingest_user_input(
        db,
        tmp_path,
        {
            "sourceType": "weekly_review",
            "sourceId": "review_document",
            "title": "文档回执",
            "bodyText": "绑定已发布文档",
            "documentId": document["documentId"],
            "clientId": "client_a",
            "sandboxId": "sbx_local_default",
            "organizationId": None,
            "ownerUserId": "user_a",
            "sourceVersion": "version_document",
            "contentDomain": "work",
            "visibilityScope": "company",
        },
    )
    _validate_ingest_event(
        db,
        event_id=result["ingestEventId"],
        source_type="weekly_review",
        source_id="review_document",
        sandbox_id="sbx_local_default",
        organization_id="",
        expected_status="ready",
        require_queryable_document=True,
        expected_source_version="version_document",
    )
    event_source = db.fetchone(
        "SELECT source_id FROM source_registry WHERE raw_reference=?",
        (f"v2doc_{result['documentId']}",),
    )
    assert event_source is not None
    db.execute(
        "UPDATE source_registry SET status='revoked', lifecycle_version=lifecycle_version+1 WHERE source_id=?",
        (event_source["source_id"],),
    )
    with pytest.raises(DataCenterSettlementError) as error:
        _validate_ingest_event(
            db,
            event_id=result["ingestEventId"],
            source_type="weekly_review",
            source_id="review_document",
            sandbox_id="sbx_local_default",
            organization_id="",
            expected_status="ready",
            require_queryable_document=True,
            expected_source_version="version_document",
        )
    assert error.value.code == "settlement_document_not_queryable"


def test_concurrent_versions_validate_their_own_frozen_snapshot(tmp_path, monkeypatch) -> None:
    original = app_main.ingest_weekly_review_by_id
    first_entered = threading.Event()
    second_finished = threading.Event()
    count_lock = threading.Lock()
    call_count = 0

    def reordered(*args, **kwargs):
        nonlocal call_count
        with count_lock:
            call_count += 1
            order = call_count
        if order == 1:
            first_entered.set()
            assert second_finished.wait(timeout=10)
            return original(*args, **kwargs)
        result = original(*args, **kwargs)
        second_finished.set()
        return result

    monkeypatch.setattr(app_main, "ingest_weekly_review_by_id", reordered)
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        with ThreadPoolExecutor(max_workers=2) as executor:
            future_a = executor.submit(
                client.post, "/api/v1/reviews/weekly", json=_payload("2026-W45", "不可变版本甲")
            )
            assert first_entered.wait(timeout=10)
            future_b = executor.submit(
                client.post, "/api/v1/reviews/weekly", json=_payload("2026-W45", "不可变版本乙")
            )
            responses = [future_a.result(timeout=20), future_b.result(timeout=20)]
        rows = db.fetchall(
            """
            SELECT o.source_version_id, o.state, o.result_json,
                   v.source_snapshot_json
              FROM data_center_ingest_outbox o
              JOIN weekly_review_versions v ON v.id=o.source_version_id
             ORDER BY v.revision
            """
        )
        assert [response.status_code for response in responses] == [200, 200]
        assert len(rows) == 2
        for row in rows:
            result = json.loads(row["result_json"])
            event = db.fetchone(
                "SELECT source_version FROM data_center_ingest_events WHERE id=?",
                (result["ingestEventId"],),
            )
            assert row["state"] == "completed"
            assert result["reviewVersionId"] == row["source_version_id"]
            assert event["source_version"] == row["source_version_id"]
            assert json.loads(row["source_snapshot_json"])["review"]["workFreeNote"] in {
                "不可变版本甲",
                "不可变版本乙",
            }


def test_immediate_restart_does_not_recover_unexpired_claim(tmp_path) -> None:
    db = Database(tmp_path / "app.db")
    ensure_data_center_ingest_outbox_schema(db)
    outbox_id = db.run_in_transaction(
        lambda conn: register_data_center_ingest_outbox_in_transaction(
            conn,
            job_type="weekly_review_publish",
            source_id="review_crash",
            source_version_id="version_crash",
            sandbox_id="sbx_A",
            organization_id="org_A",
            payload={"reviewId": "review_crash", "reviewVersionId": "version_crash"},
        )
    )
    assert _claim(db, outbox_id) is not None
    assert recover_interrupted_data_center_ingest_outbox(db) == 0
    row = db.fetchone("SELECT state, lease_expires_at FROM data_center_ingest_outbox")
    assert row["state"] == "processing" and row["lease_expires_at"]
    with pytest.raises(DataCenterSettlementError) as error:
        _claim(db, outbox_id)
    assert error.value.code == "settlement_already_processing"
    db.execute(
        "UPDATE data_center_ingest_outbox SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE outbox_id=?",
        (outbox_id,),
    )
    assert recover_interrupted_data_center_ingest_outbox(db) == 1
    assert db.fetchone(
        "SELECT state FROM data_center_ingest_outbox WHERE outbox_id=?", (outbox_id,)
    )["state"] == "retry"
