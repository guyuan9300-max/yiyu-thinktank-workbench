from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import DEFAULT_ORG_ID, create_app, now_iso
from app.services import client_narrative as narrative_service


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("YIYU_CLOUD_DATA_DIR", str(tmp_path / "cloud-data"))
    monkeypatch.setenv("YIYU_CLOUD_BOOTSTRAP_ADMIN_PASSWORD", "Admin123!")
    return TestClient(create_app(), raise_server_exceptions=False)


def _auth_headers(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@yiyu-system.com", "password": "Admin123!"},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['accessToken']}"}


def _payload(operation_id: str, *, narrative: str = "第一版项目故事") -> dict:
    return {
        "operationId": operation_id,
        "dimensions": {
            "essence": {
                "narrative": narrative,
                "confidence": "high",
                "references": [],
            }
        },
        "overallConfidence": 0.88,
        "generator": "backend_local_ai",
        "modelName": "test-model",
        "dataLayerGaps": [],
        "trigger": "broadcast_document_activation",
        "factBundleSummary": {"documentCount": 1},
        "clientName": "幂等测试客户",
        "clientAlias": "测试",
    }


def test_same_operation_and_payload_returns_original_version_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _auth_headers(client)
        client_id = "client_narrative_idempotent_same"
        payload = _payload("op_narrative_same_001")

        first = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=payload,
        )
        second = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=payload,
        )

        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert second.json()["id"] == first.json()["id"]
        assert second.json()["rev"] == first.json()["rev"] == 1
        db = client.app.state.app_state.db
        assert db.scalar(
            "SELECT COUNT(*) FROM client_narrative_versions WHERE client_id = ?",
            (client_id,),
        ) == 1
        assert db.scalar(
            "SELECT COUNT(*) FROM client_narrative_revisions WHERE client_id = ?",
            (client_id,),
        ) == 1
        assert db.scalar(
            "SELECT COUNT(*) FROM client_narrative_ingest_operations WHERE client_id = ?",
            (client_id,),
        ) == 1


def test_semantically_equal_numeric_json_reuses_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _auth_headers(client)
        client_id = "client_narrative_numeric_canonical"
        integer_payload = _payload("op_narrative_numeric_001")
        integer_payload["factBundleSummary"] = {"documentCount": 1}
        decimal_payload = _payload("op_narrative_numeric_001")
        decimal_payload["factBundleSummary"] = {"documentCount": 1.0}

        first = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=integer_payload,
        )
        retried = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=decimal_payload,
        )

        assert first.status_code == retried.status_code == 200
        assert retried.json() == first.json()
        db = client.app.state.app_state.db
        assert db.scalar(
            "SELECT COUNT(*) FROM client_narrative_ingest_operations WHERE client_id = ?",
            (client_id,),
        ) == 1


def test_unicode_nfc_and_nfd_json_reuse_same_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _auth_headers(client)
        client_id = "client_narrative_unicode_canonical"
        composed = _payload("op_narrative_unicode_001")
        composed["factBundleSummary"] = {"résumé": "café"}
        decomposed = _payload("op_narrative_unicode_001")
        decomposed["factBundleSummary"] = {"re\u0301sume\u0301": "cafe\u0301"}

        first = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=composed,
        )
        retried = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=decomposed,
        )

        assert first.status_code == retried.status_code == 200
        assert retried.json() == first.json()
        db = client.app.state.app_state.db
        assert db.scalar(
            "SELECT COUNT(*) FROM client_narrative_ingest_operations WHERE client_id = ?",
            (client_id,),
        ) == 1


def test_same_operation_with_changed_payload_returns_conflict_without_new_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _auth_headers(client)
        client_id = "client_narrative_idempotent_conflict"
        operation_id = "op_narrative_conflict_001"

        first = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=_payload(operation_id),
        )
        conflict = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=_payload(operation_id, narrative="被错误复用操作号的另一版故事"),
        )

        assert first.status_code == 200, first.text
        assert conflict.status_code == 409, conflict.text
        db = client.app.state.app_state.db
        assert db.scalar(
            "SELECT COUNT(*) FROM client_narrative_versions WHERE client_id = ?",
            (client_id,),
        ) == 1


def test_retry_returns_receipted_version_even_after_a_newer_operation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _auth_headers(client)
        client_id = "client_narrative_idempotent_frozen_receipt"
        original_payload = _payload("op_narrative_frozen_001", narrative="冻结的第一版")

        original = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=original_payload,
        )
        newer = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=_payload("op_narrative_frozen_002", narrative="正常产生的第二版"),
        )
        retried = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=original_payload,
        )

        assert original.status_code == newer.status_code == retried.status_code == 200
        assert newer.json()["rev"] == 2
        assert retried.json()["id"] == original.json()["id"]
        assert retried.json()["rev"] == 1
        essence = next(
            dim for dim in retried.json()["dimensions"] if dim["dimension"] == "essence"
        )
        assert essence["narrative"] == "冻结的第一版"


def test_ingest_failure_rolls_back_client_version_revision_clarification_and_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _auth_headers(client)
        client_id = "client_narrative_idempotent_rollback"

        def fail_receipt(*args, **kwargs) -> None:  # noqa: ANN002, ANN003
            raise RuntimeError("injected operation receipt failure")

        monkeypatch.setattr(
            narrative_service,
            "_insert_narrative_ingest_operation_receipt",
            fail_receipt,
        )
        response = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=_payload("op_narrative_rollback_001"),
        )

        assert response.status_code == 500, response.text
        db = client.app.state.app_state.db
        assert db.scalar("SELECT COUNT(*) FROM clients WHERE id = ?", (client_id,)) == 0
        assert db.scalar(
            "SELECT COUNT(*) FROM client_narrative_versions WHERE client_id = ?",
            (client_id,),
        ) == 0
        assert db.scalar(
            "SELECT COUNT(*) FROM client_narrative_revisions WHERE client_id = ?",
            (client_id,),
        ) == 0
        assert db.scalar(
            "SELECT COUNT(*) FROM client_narrative_ingest_operations WHERE client_id = ?",
            (client_id,),
        ) == 0


def test_ingest_failure_preserves_previous_latest_and_pending_clarification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _auth_headers(client)
        db = client.app.state.app_state.db
        client_id = "client_narrative_idempotent_existing_rollback"
        timestamp = now_iso()
        db.execute(
            """
            INSERT INTO clients(id, organization_id, name, type, created_at, updated_at)
            VALUES(?, ?, '已有客户', 'client', ?, ?)
            """,
            (client_id, DEFAULT_ORG_ID, timestamp, timestamp),
        )
        narrative_service.write_new_version(
            db,
            DEFAULT_ORG_ID,
            client_id,
            {dimension: {} for dimension in narrative_service.DIMENSIONS},
            overall_confidence=0.2,
            data_layer_gaps=[],
        )
        db.execute(
            """
            INSERT INTO client_narrative_clarifications(
                id, organization_id, client_id, based_on_rev, dimension, question,
                asked_by, answer, answered_by_display_name, answered_at, status,
                created_at, updated_at
            ) VALUES(
                'clarification_ingest_rollback', ?, ?, 1, 'essence', '',
                'user', '必须保留为待处理', 'tester', ?, 'pending', ?, ?
            )
            """,
            (DEFAULT_ORG_ID, client_id, timestamp, timestamp, timestamp),
        )

        def fail_receipt(*args, **kwargs) -> None:  # noqa: ANN002, ANN003
            raise RuntimeError("injected operation receipt failure")

        monkeypatch.setattr(
            narrative_service,
            "_insert_narrative_ingest_operation_receipt",
            fail_receipt,
        )
        response = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=_payload("op_narrative_existing_rollback_001"),
        )

        assert response.status_code == 500, response.text
        versions = db.fetchall(
            "SELECT rev, is_latest FROM client_narrative_versions WHERE client_id = ?",
            (client_id,),
        )
        assert [(int(row["rev"]), int(row["is_latest"])) for row in versions] == [(1, 1)]
        clarification = db.fetchone(
            """
            SELECT status, resulted_in_rev FROM client_narrative_clarifications
            WHERE id = 'clarification_ingest_rollback'
            """
        )
        assert clarification is not None
        assert str(clarification["status"]) == "pending"
        assert clarification["resulted_in_rev"] is None


def test_retry_old_operation_keeps_contributors_frozen_to_receipted_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _auth_headers(client)
        client_id = "client_narrative_frozen_contributors"
        first_payload = _payload("op_contributors_frozen_001", narrative="第一版")

        first = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=first_payload,
        )
        clarification = client.post(
            f"/api/v1/clients/{client_id}/narrative/clarifications",
            headers=headers,
            json={
                "dimension": "essence",
                "answer": "第二版才吸收的用户澄清",
                "basedOnRev": 1,
            },
        )
        second = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=_payload("op_contributors_frozen_002", narrative="第二版"),
        )
        retried_first = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=first_payload,
        )

        assert first.status_code == 200, first.text
        assert clarification.status_code == 200, clarification.text
        assert second.status_code == 200, second.text
        assert retried_first.status_code == 200, retried_first.text
        assert first.json()["rev"] == retried_first.json()["rev"] == 1
        assert first.json()["contributors"] == retried_first.json()["contributors"] == []
        assert second.json()["rev"] == 2
        assert len(second.json()["contributors"]) == 1
        assert second.json()["contributors"][0]["dimension"] == "essence"


def test_operation_retry_replays_complete_frozen_response_after_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        headers = _auth_headers(client)
        client_id = "client_narrative_complete_response_snapshot"
        assert client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=_payload("op_snapshot_seed_001", narrative="种子版"),
        ).status_code == 200
        clarification = client.post(
            f"/api/v1/clients/{client_id}/narrative/clarifications",
            headers=headers,
            json={
                "dimension": "essence",
                "answer": "应冻结在回执里的贡献者",
                "basedOnRev": 1,
            },
        )
        assert clarification.status_code == 200, clarification.text
        target_payload = _payload("op_snapshot_target_002", narrative="应完整冻结的第二版")
        first = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=target_payload,
        )
        assert first.status_code == 200, first.text
        assert len(first.json()["contributors"]) == 1

        renamed = client.put(
            f"/api/v1/clients/{client_id}",
            headers=headers,
            json={"name": "回执之后的新客户名"},
        )
        assert renamed.status_code == 200, renamed.text
        db = client.app.state.app_state.db
        db.execute(
            """
            UPDATE client_narrative_clarifications
            SET answered_by_display_name = '回执之后被修改的贡献者名'
            WHERE id = ?
            """,
            (clarification.json()["id"],),
        )
        assert client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=_payload("op_snapshot_newer_003", narrative="第三版"),
        ).status_code == 200

        retried = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=headers,
            json=target_payload,
        )

        assert retried.status_code == 200, retried.text
        assert retried.json() == first.json()


def test_read_only_operation_receipt_returns_frozen_record_and_enforces_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        owner_headers = _auth_headers(client)
        client_id = "client_narrative_operation_lookup"
        operation_id = "op_lookup_frozen_001"
        created = client.post(
            f"/api/v1/clients/{client_id}/narrative/ingest",
            headers=owner_headers,
            json=_payload(operation_id),
        )
        lookup = client.get(
            f"/api/v1/clients/{client_id}/narrative/operations/{operation_id}",
            headers=owner_headers,
        )
        missing = client.get(
            f"/api/v1/clients/{client_id}/narrative/operations/missing-operation",
            headers=owner_headers,
        )
        registered = client.post(
            "/api/v1/auth/register",
            json={
                "email": "receipt-scope@example.com",
                "fullName": "回执外组织用户",
                "phone": "13800138301",
                "password": "Password123!",
                "organizationName": "回执范围外组织",
            },
        )
        assert registered.status_code == 200, registered.text
        foreign_headers = {"Authorization": f"Bearer {registered.json()['accessToken']}"}
        foreign = client.get(
            f"/api/v1/clients/{client_id}/narrative/operations/{operation_id}",
            headers=foreign_headers,
        )
        deleted = client.delete(f"/api/v1/clients/{client_id}", headers=owner_headers)
        revoked = client.get(
            f"/api/v1/clients/{client_id}/narrative/operations/{operation_id}",
            headers=owner_headers,
        )

        assert created.status_code == lookup.status_code == 200
        assert lookup.json() == created.json()
        assert missing.status_code == 404
        assert foreign.status_code == 404
        assert deleted.status_code == 200
        assert revoked.status_code == 410
