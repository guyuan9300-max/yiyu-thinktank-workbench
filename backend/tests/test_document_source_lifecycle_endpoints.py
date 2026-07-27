"""真实前台文档撤销/恢复入口的统一来源生命周期合同。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.source_registry_store import register_source


NOW = "2026-07-20T00:00:00+00:00"


@dataclass(frozen=True)
class SeededDocument:
    client_id: str
    document_id: str
    v2_document_id: str
    source_ids: tuple[str, ...]
    fact_ids: tuple[str, ...]
    file_path: Path


def _seed_document(client: TestClient, tmp_path: Path, *, suffix: str, source_count: int = 2) -> SeededDocument:
    created = client.post(
        "/api/v1/clients",
        json={
            "name": f"示例仁慈基金会来源生命周期{suffix}",
            "alias": f"示例仁慈{suffix}",
            "domain": "公益",
            "type": "内部陪伴",
            "intro": "真实前台必须使用统一来源生命周期",
            "stage": "推进中",
        },
    )
    assert created.status_code == 200, created.text
    client_id = str(created.json()["id"])
    db = client.app.state.app_state.db
    client_row = db.fetchone("SELECT sandbox_id FROM clients WHERE id=?", (client_id,))
    sandbox_id = str(client_row["sandbox_id"] or "")
    sandbox = db.fetchone(
        "SELECT organization_id, cloud_instance_id FROM sandboxes WHERE id=?",
        (sandbox_id,),
    )
    organization_id = str(sandbox["organization_id"] or "") if sandbox else ""
    cloud_instance_id = str(sandbox["cloud_instance_id"] or "") if sandbox else ""

    document_id = f"doc-lifecycle-{suffix}"
    v2_document_id = f"v2-lifecycle-{suffix}"
    file_path = tmp_path / "managed" / f"示例仁慈基金会-{suffix}.md"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(f"示例仁慈基金会稳定来源原文-{suffix}", encoding="utf-8")
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, folder_id, title, path, original_source_path,
            kind, source, excerpt, tags_json, created_at
        ) VALUES(?, ?, NULL, ?, ?, ?, 'markdown', 'managed', ?, '[]', ?)
        """,
        (
            document_id,
            client_id,
            f"示例仁慈基金会-{suffix}",
            str(file_path),
            str(file_path),
            f"稳定来源原文-{suffix}",
            NOW,
        ),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, markdown_path,
            file_name, kind, material_layer, visible_category, secondary_category,
            parse_status, preview_text, doc_index_text, content_hash, markdown_content,
            classification_confidence, section_count, chunk_count, imported_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, 'markdown', 'evidence', '项目与业务',
                 '测试资料', 'ready', ?, ?, ?, ?, 1.0, 0, 0, ?, ?)
        """,
        (
            v2_document_id,
            client_id,
            document_id,
            str(file_path),
            str(file_path),
            str(file_path),
            file_path.name,
            f"稳定来源原文-{suffix}",
            f"稳定来源原文-{suffix}",
            f"hash-{suffix}",
            f"稳定来源原文-{suffix}",
            NOW,
            NOW,
        ),
    )
    db.ensure_column("atomic_facts", "source_registry_id", "TEXT")
    source_ids: list[str] = []
    fact_ids: list[str] = []
    for index in range(source_count):
        source_id = register_source(
            db,
            source_type="client_internal_doc",
            source_channel="local_workspace",
            source_owner="test-user",
            client_id=client_id,
            project_id="project-a",
            user_id="test-user",
            org_id=organization_id,
            sandbox_id=sandbox_id,
            cloud_instance_id=cloud_instance_id,
            content=f"示例仁慈来源-{suffix}-{index}",
            source_role="client_owned",
            raw_reference=v2_document_id,
        )
        fact_id = f"fact-lifecycle-{suffix}-{index}"
        db.execute(
            """
            INSERT INTO atomic_facts(
                id, client_id, subject_entity_id, subject_text, attribute,
                value_text, value_normalized, confidence, source_v2_chunk_id,
                source_v2_document_id, evidence_text, status, created_at, updated_at,
                source_registry_id
            ) VALUES(?, ?, NULL, '示例仁慈基金会', '项目阶段', '正在推进',
                     '正在推进', 0.95, NULL, ?, '生命周期接口证据', 'active', ?, ?, ?)
            """,
            (fact_id, client_id, v2_document_id, NOW, NOW, source_id),
        )
        source_ids.append(source_id)
        fact_ids.append(fact_id)
    return SeededDocument(
        client_id=client_id,
        document_id=document_id,
        v2_document_id=v2_document_id,
        source_ids=tuple(source_ids),
        fact_ids=tuple(fact_ids),
        file_path=file_path,
    )


def _source_rows(db, seeded: SeededDocument):
    placeholders = ",".join("?" for _ in seeded.source_ids)
    return db.fetchall(
        f"""
        SELECT source_id, status, lifecycle_version, last_lifecycle_command_id
          FROM source_registry WHERE source_id IN ({placeholders}) ORDER BY source_id
        """,
        seeded.source_ids,
    )


def test_delete_keeps_stable_rows_and_returns_idempotent_persistent_receipts(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="delete")
        db = client.app.state.app_state.db
        path = f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"

        deleted = client.delete(path, headers={"Idempotency-Key": "delete-contract-1"})
        assert deleted.status_code == 200, deleted.text
        body = deleted.json()
        assert body["deleted"] is True
        assert body["documentId"] == seeded.document_id
        assert body["fileName"] == seeded.file_path.name
        assert str(body["vectorProjectionJobId"]).startswith("vpj_")
        assert int(body["vectorProjectionGeneration"]) > 0
        assert body["vectorProjectionStatus"] in {"queued", "building", "ready", "degraded"}
        assert body["lifecycleState"] == "completed"
        assert body["sourceIds"] == sorted(seeded.source_ids)
        assert body["effectReceipts"]
        assert {item["state"] for item in body["effectReceipts"]} == {"completed"}
        assert not seeded.file_path.exists()
        assert Path(body["recycledPath"]).is_file()

        document = db.fetchone(
            "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
            (seeded.document_id,),
        )
        v2_document = db.fetchone(
            "SELECT lifecycle_status, is_searchable FROM v2_documents WHERE id=?",
            (seeded.v2_document_id,),
        )
        assert tuple(document) == ("revoked", 0)
        assert tuple(v2_document) == ("revoked", 0)
        source_rows = _source_rows(db, seeded)
        assert {str(row["status"]) for row in source_rows} == {"revoked"}
        assert {int(row["lifecycle_version"]) for row in source_rows} == {2}
        assert {
            str(row["status"])
            for row in db.fetchall(
                "SELECT status FROM atomic_facts WHERE id IN (?, ?)", seeded.fact_ids
            )
        } == {"source_revoked"}

        replay = client.delete(path, headers={"Idempotency-Key": "delete-contract-1"})
        assert replay.status_code == 200, replay.text
        assert replay.json()["lifecycleCommandId"] == body["lifecycleCommandId"]
        assert replay.json()["lifecycleState"] == "completed"
        assert {int(row["lifecycle_version"]) for row in _source_rows(db, seeded)} == {2}


def test_delete_without_canonical_source_fails_closed_and_keeps_original(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="missing-source", source_count=0)
        db = client.app.state.app_state.db
        endpoint = f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"

        refused = client.delete(endpoint)

        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["code"] == "source_lineage_incomplete"
        assert seeded.file_path.is_file()
        assert db.fetchone("SELECT id FROM documents WHERE id=?", (seeded.document_id,))
        assert db.fetchone(
            "SELECT id FROM v2_documents WHERE id=?", (seeded.v2_document_id,)
        )
        assert int(
            db.scalar(
                "SELECT COUNT(*) FROM source_lifecycle_commands WHERE target_id=?",
                (seeded.document_id,),
            )
            or 0
        ) == 0


def test_delete_file_failure_is_retryable_without_reactivating_sources(
    tmp_path: Path, monkeypatch
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="file-failure")
        db = client.app.state.app_state.db
        original_replace = Path.replace

        def fail_recycle_move(path: Path, target: Path):
            if path == seeded.file_path and ".yiyu_recycle" in str(target):
                raise OSError("injected file move failure")
            return original_replace(path, target)

        monkeypatch.setattr(Path, "replace", fail_recycle_move)
        endpoint = f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"
        failed = client.delete(endpoint)
        assert failed.status_code == 503, failed.text
        detail = failed.json()["detail"]
        assert detail["code"] == "source_lifecycle_effect_retryable"
        command_id = detail["lifecycleCommandId"]
        assert {item["state"] for item in detail["effectReceipts"]} == {"failed_retryable"}
        assert seeded.file_path.is_file()
        assert {str(row["status"]) for row in _source_rows(db, seeded)} == {"revoked"}
        assert str(
            db.fetchone(
                "SELECT lifecycle_status FROM documents WHERE id=?", (seeded.document_id,)
            )["lifecycle_status"]
        ) == "revoked"
        assert str(
            db.fetchone(
                "SELECT lifecycle_status FROM v2_documents WHERE id=?",
                (seeded.v2_document_id,),
            )["lifecycle_status"]
        ) == "revoked"
        assert {
            str(row["status"])
            for row in db.fetchall(
                "SELECT status FROM atomic_facts WHERE id IN (?, ?)", seeded.fact_ids
            )
        } == {"source_revoked"}

        monkeypatch.setattr(Path, "replace", original_replace)
        retried = client.delete(endpoint)
        assert retried.status_code == 200, retried.text
        assert retried.json()["lifecycleCommandId"] == command_id
        assert retried.json()["lifecycleState"] == "completed"
        assert not seeded.file_path.exists()


def test_delete_db_failure_precedes_file_effect_and_can_retry_same_command(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="db-failure", source_count=1)
        db = client.app.state.app_state.db
        db.execute(
            f"""
            CREATE TRIGGER fail_document_revoke
            BEFORE UPDATE OF lifecycle_status ON documents
            WHEN OLD.id = '{seeded.document_id}' AND NEW.lifecycle_status = 'revoked'
            BEGIN SELECT RAISE(ABORT, 'injected revoke failure'); END
            """
        )
        endpoint = f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"
        failed = client.delete(endpoint, headers={"Idempotency-Key": "db-failure-1"})
        assert failed.status_code >= 500
        assert seeded.file_path.is_file()
        assert {str(row["status"]) for row in _source_rows(db, seeded)} == {"active"}
        command = db.fetchone(
            "SELECT command_id, state FROM source_lifecycle_commands WHERE idempotency_key=?",
            ("db-failure-1",),
        )
        assert str(command["state"]) == "prepared"
        assert int(
            db.scalar(
                "SELECT COUNT(*) FROM source_lifecycle_effects WHERE command_id=?",
                (str(command["command_id"]),),
            )
            or 0
        ) == 0

        db.execute("DROP TRIGGER fail_document_revoke")
        retried = client.delete(endpoint, headers={"Idempotency-Key": "db-failure-1"})
        assert retried.status_code == 200, retried.text
        assert retried.json()["lifecycleCommandId"] == str(command["command_id"])


def test_restore_reuses_stable_ids_and_is_idempotent(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="restore")
        db = client.app.state.app_state.db
        endpoint = f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"
        deleted = client.delete(endpoint)
        assert deleted.status_code == 200, deleted.text
        revoke_command_id = deleted.json()["lifecycleCommandId"]

        restored = client.post(
            endpoint + "/restore",
            headers={"Idempotency-Key": "restore-contract-1"},
            json={"revokeCommandId": revoke_command_id},
        )
        assert restored.status_code == 200, restored.text
        body = restored.json()
        assert body["restored"] is True
        assert body["revokeCommandId"] == revoke_command_id
        assert body["lifecycleState"] == "completed"
        assert body["sourceIds"] == sorted(seeded.source_ids)
        assert seeded.file_path.read_text(encoding="utf-8") == "示例仁慈基金会稳定来源原文-restore"
        assert {str(row["status"]) for row in _source_rows(db, seeded)} == {"active"}
        assert {int(row["lifecycle_version"]) for row in _source_rows(db, seeded)} == {3}
        assert str(
            db.fetchone(
                "SELECT lifecycle_status FROM documents WHERE id=?", (seeded.document_id,)
            )["lifecycle_status"]
        ) == "active"
        assert str(
            db.fetchone(
                "SELECT lifecycle_status FROM v2_documents WHERE id=?", (seeded.v2_document_id,)
            )["lifecycle_status"]
        ) == "active"
        # This low-level fixture has no complete knowledge/chunk projection, so
        # its restored source is active while its facts remain fail-closed.
        assert {
            str(row["status"])
            for row in db.fetchall(
                "SELECT status FROM atomic_facts WHERE id IN (?, ?)", seeded.fact_ids
            )
        } == {"inactive"}

        replay = client.post(
            endpoint + "/restore",
            headers={"Idempotency-Key": "restore-contract-1"},
            json={"revokeCommandId": revoke_command_id},
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["lifecycleCommandId"] == body["lifecycleCommandId"]
        assert {int(row["lifecycle_version"]) for row in _source_rows(db, seeded)} == {3}

        second_delete = client.delete(endpoint)
        assert second_delete.status_code == 200, second_delete.text
        assert second_delete.json()["lifecycleCommandId"] != revoke_command_id


def test_concurrent_duplicate_revoke_and_restore_are_exactly_one_command(
    tmp_path: Path,
) -> None:
    """两个真实 HTTP 重放共享稳定命令，不重复递增来源版本。"""

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="concurrent-idempotency")
        db = client.app.state.app_state.db
        endpoint = f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"

        def revoke():
            return client.delete(
                endpoint,
                headers={"Idempotency-Key": "concurrent-revoke-contract-1"},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            revoke_responses = list(executor.map(lambda _index: revoke(), range(2)))
        assert [item.status_code for item in revoke_responses] == [200, 200]
        revoke_payloads = [item.json() for item in revoke_responses]
        revoke_command_id = revoke_payloads[0]["lifecycleCommandId"]
        assert {item["lifecycleCommandId"] for item in revoke_payloads} == {
            revoke_command_id
        }
        assert int(
            db.scalar(
                """
                SELECT COUNT(*) FROM source_lifecycle_commands
                 WHERE idempotency_key='concurrent-revoke-contract-1'
                """
            )
            or 0
        ) == 1
        assert {int(row["lifecycle_version"]) for row in _source_rows(db, seeded)} == {2}

        def restore():
            return client.post(
                endpoint + "/restore",
                headers={"Idempotency-Key": "concurrent-restore-contract-1"},
                json={"revokeCommandId": revoke_command_id},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            restore_responses = list(executor.map(lambda _index: restore(), range(2)))
        assert [item.status_code for item in restore_responses] == [200, 200]
        restore_payloads = [item.json() for item in restore_responses]
        assert len({item["lifecycleCommandId"] for item in restore_payloads}) == 1
        assert int(
            db.scalar(
                """
                SELECT COUNT(*) FROM source_lifecycle_commands
                 WHERE idempotency_key='concurrent-restore-contract-1'
                """
            )
            or 0
        ) == 1
        assert {int(row["lifecycle_version"]) for row in _source_rows(db, seeded)} == {3}


def test_restore_activation_failure_compensates_file_back_to_staging(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        seeded = _seed_document(client, tmp_path, suffix="restore-compensation", source_count=1)
        db = client.app.state.app_state.db
        endpoint = f"/api/v1/clients/{seeded.client_id}/documents/{seeded.document_id}"
        deleted = client.delete(endpoint)
        assert deleted.status_code == 200, deleted.text
        revoke_command_id = deleted.json()["lifecycleCommandId"]
        db.execute(
            f"""
            CREATE TRIGGER fail_source_restore
            BEFORE UPDATE OF status ON source_registry
            WHEN OLD.source_id = '{seeded.source_ids[0]}' AND NEW.status = 'active'
            BEGIN SELECT RAISE(ABORT, 'injected restore activation failure'); END
            """
        )

        failed = client.post(
            endpoint + "/restore",
            headers={"Idempotency-Key": "restore-compensation-1"},
            json={"revokeCommandId": revoke_command_id},
        )
        assert failed.status_code >= 500
        assert not seeded.file_path.exists()
        assert {str(row["status"]) for row in _source_rows(db, seeded)} == {"revoked"}
        assert str(
            db.fetchone(
                "SELECT lifecycle_status FROM documents WHERE id=?", (seeded.document_id,)
            )["lifecycle_status"]
        ) == "revoked"
        assert str(
            db.fetchone(
                "SELECT lifecycle_status FROM v2_documents WHERE id=?",
                (seeded.v2_document_id,),
            )["lifecycle_status"]
        ) == "revoked"
        assert {
            str(row["status"])
            for row in db.fetchall(
                "SELECT status FROM atomic_facts WHERE id=?", seeded.fact_ids
            )
        } == {"source_revoked"}
        restore_command = db.fetchone(
            "SELECT command_id FROM source_lifecycle_commands WHERE idempotency_key=?",
            ("restore-compensation-1",),
        )
        effect = db.fetchone(
            "SELECT state, detail_json FROM source_lifecycle_effects WHERE command_id=?",
            (str(restore_command["command_id"]),),
        )
        assert str(effect["state"]) == "compensated"
        staging_path = Path(str(json.loads(str(effect["detail_json"]))["staging_path"]))
        assert staging_path.is_file()
