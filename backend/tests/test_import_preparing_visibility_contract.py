from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from app.services.document_activation_outbox import claim_document_activation_outbox
from app.services.document_activation_publisher import publish_document_activation_claim
from app.services.data_center_access import DataCenterAccessContext
from app.services.import_activation_authority import ImportActivationError
from app.services.knowledge_v2 import fetch_document_cards
from app.services.structured_table_parser import ParsedSheet
from app.services.structured_table_store import upsert_table_from_parsed_sheet
from tests.test_revoked_reimport_contract import (
    _import_one,
    _wait_for_import_terminal,
)
from tests.test_workspace_chat_legacy_value_recovery import _create_client, _make_client


_SOURCE_TEXT = """# 项目资料

项目负责人：顾源源。
顾源源负责心桥计划。
项目预算为30万元。
"""


def _wait_for_fact_publish(db, document_id: str, *, timeout_seconds: float = 12.0) -> dict:
    deadline = time.time() + timeout_seconds
    latest = None
    while time.time() < deadline:
        latest = db.fetchone(
            """
            SELECT * FROM document_activation_outbox
             WHERE document_id=? AND branch='fact_publish_and_contradiction'
             ORDER BY created_at DESC LIMIT 1
            """,
            (document_id,),
        )
        if latest is not None and str(latest["state"] or "") == "completed":
            return dict(latest)
        time.sleep(0.05)
    assert latest is not None, "fact publish outbox was not registered"
    raise AssertionError(f"fact publish outbox did not complete: {dict(latest)}")


def _import_committed_document(client, tmp_path: Path, *, name: str) -> dict[str, str]:
    client_id = _create_client(client, name)
    source = tmp_path / f"{name}.md"
    source.write_text(_SOURCE_TEXT, encoding="utf-8")
    # Keep the lower-level visibility/idempotency gates independently runnable
    # while the separate end-to-end gate below records the current circular
    # dependency: final activation asks for a file-publish outbox receipt before
    # that outbox has even been registered.  The bypass exists only in this
    # tmp_path fixture and does not weaken the production contract.
    with patch(
        "app.services.active_queryable_authority._latest_import_attempt",
        return_value=None,
    ):
        queued = _import_one(client, client_id, source)
        db = client.app.state.app_state.db
        settled = _wait_for_import_terminal(db, str(queued["id"]), timeout_seconds=12.0)
    assert settled == {"status": "completed", "imported_count": 1, "skipped_count": 0}
    row = db.fetchone(
        """
        SELECT d.id AS document_id, vd.id AS v2_document_id,
               kd.id AS knowledge_document_id, sr.source_id
          FROM documents d
          JOIN v2_documents vd
            ON vd.document_id=d.id AND vd.client_id=d.client_id
          JOIN knowledge_documents kd
            ON kd.document_id=d.id AND kd.client_id=d.client_id
          JOIN source_registry sr
            ON sr.raw_reference=vd.id AND sr.client_id=d.client_id
         WHERE d.client_id=? AND d.title=? AND d.lifecycle_status='active'
         ORDER BY d.created_at DESC LIMIT 1
        """,
        (client_id, source.name),
    )
    assert row is not None
    identity = {key: str(row[key]) for key in row.keys()}
    identity["client_id"] = client_id
    identity["import_id"] = str(queued["id"])
    _wait_for_fact_publish(db, identity["document_id"])
    return identity


def test_clean_import_activation_does_not_require_an_outbox_receipt_before_registration(
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    try:
        client_id = _create_client(client, "正常导入激活顺序")
        source = tmp_path / "normal-import.md"
        source.write_text(_SOURCE_TEXT, encoding="utf-8")
        queued = _import_one(client, client_id, source)
        settled = _wait_for_import_terminal(
            client.app.state.app_state.db,
            str(queued["id"]),
            timeout_seconds=12.0,
        )
        assert settled == {"status": "completed", "imported_count": 1, "skipped_count": 0}
        projection = None
        deadline = time.time() + 12.0
        while time.time() < deadline:
            projection = client.app.state.app_state.db.fetchone(
                """
                SELECT projection.status, projection.expected_master_count,
                       projection.expected_chunk_count
                  FROM vector_projection_jobs projection
                  JOIN import_batch_derivation_stage_receipts receipt
                    ON receipt.external_job_id=projection.id
                  JOIN knowledge_jobs root
                    ON root.id=receipt.root_job_id
                 WHERE projection.client_id=?
                   AND receipt.stage='vector_projection'
                   AND json_extract(root.payload_json, '$.identity.importId')=?
                 ORDER BY projection.created_at DESC LIMIT 1
                """,
                (client_id, str(queued["id"])),
            )
            if projection is not None and str(projection["status"] or "") in {
                "ready",
                "degraded",
                "ready_empty",
                "failed",
                "canceled",
            }:
                break
            time.sleep(0.05)
        assert projection is not None
        assert str(projection["status"] or "") not in {"ready_empty", "failed", "canceled"}
        assert int(projection["expected_master_count"] or 0) == 1
        assert int(projection["expected_chunk_count"] or 0) > 0
    finally:
        client.__exit__(None, None, None)


def _add_active_structured_projection(db, identity: dict[str, str]) -> str:
    table_id = upsert_table_from_parsed_sheet(
        db.conn,
        client_id=identity["client_id"],
        v2_document_id=identity["v2_document_id"],
        knowledge_document_id=identity["knowledge_document_id"],
        sheet_index=0,
        parsed=ParsedSheet(
            sheet_name="P0预算",
            headers=["项目", "预算金额"],
            rows=[{"项目": "心桥计划", "预算金额": 300000}],
            column_types={"项目": "text", "预算金额": "number"},
            markdown="| 项目 | 预算金额 |\n| --- | ---: |\n| 心桥计划 | 300000 |",
            row_count=1,
            column_count=2,
        ),
        activation_state="active",
    )
    db.conn.commit()
    return table_id


def _workspace_document_ids(client, client_id: str) -> set[str]:
    response = client.get(f"/api/v1/clients/{client_id}/workspace")
    assert response.status_code == 200, response.text
    return {
        str(item["documentId"])
        for item in response.json().get("documentCards", [])
    }


def _candidate_document_ids(client, client_id: str) -> set[str]:
    state = client.app.state.app_state
    scope = state.db.fetchone(
        """
        SELECT COALESCE(sandbox_id, '') AS sandbox_id,
               COALESCE(org_id, '') AS organization_id,
               COALESCE(NULLIF(user_id, ''), NULLIF(source_owner, ''), '') AS viewer_user_id
          FROM source_registry
         WHERE client_id=?
         ORDER BY capture_time DESC, source_id DESC LIMIT 1
        """,
        (client_id,),
    )
    access_context = DataCenterAccessContext(
        sandbox_id=str(scope["sandbox_id"] or "") if scope is not None else "",
        organization_id=str(scope["organization_id"] or "") if scope is not None else "",
        viewer_user_id=str(scope["viewer_user_id"] or "") if scope is not None else "",
        role="admin",
    )
    return {
        str(item.get("documentId") or item.get("document_id") or "")
        for item in fetch_document_cards(
            state.db,
            client_id,
            data_dir=state.data_dir,
            access_context=access_context,
        )
    }


def _set_document_preparing(db, identity: dict[str, str]) -> None:
    now = datetime.now(timezone.utc).isoformat()

    def apply(conn) -> None:
        conn.execute(
            "UPDATE source_registry SET status='preparing', updated_at=? WHERE source_id=?",
            (now, identity["source_id"]),
        )
        conn.execute(
            """
            UPDATE documents
               SET lifecycle_status='preparing', is_searchable=0,
                   content_search_eligible=0, content_search_reason='preparing'
             WHERE id=? AND client_id=?
            """,
            (identity["document_id"], identity["client_id"]),
        )
        conn.execute(
            """
            UPDATE v2_documents
               SET lifecycle_status='preparing', is_searchable=0,
                   content_search_eligible=0, content_search_reason='preparing'
             WHERE id=? AND client_id=?
            """,
            (identity["v2_document_id"], identity["client_id"]),
        )
        conn.execute(
            """
            UPDATE import_activation_attempts
               SET state='prepared', committed_at=NULL, updated_at=?
             WHERE import_id=? AND document_id=?
            """,
            (now, identity["import_id"], identity["document_id"]),
        )

    db.run_in_transaction(apply, mode="IMMEDIATE")


def _set_document_committed(db, identity: dict[str, str]) -> None:
    now = datetime.now(timezone.utc).isoformat()

    def apply(conn) -> None:
        conn.execute(
            "UPDATE source_registry SET status='active', updated_at=? WHERE source_id=?",
            (now, identity["source_id"]),
        )
        conn.execute(
            """
            UPDATE documents
               SET lifecycle_status='active', is_searchable=1,
                   content_search_eligible=1, content_search_reason=''
             WHERE id=? AND client_id=?
            """,
            (identity["document_id"], identity["client_id"]),
        )
        conn.execute(
            """
            UPDATE v2_documents
               SET lifecycle_status='active', is_searchable=1,
                   content_search_eligible=1, content_search_reason=''
             WHERE id=? AND client_id=?
            """,
            (identity["v2_document_id"], identity["client_id"]),
        )
        conn.execute(
            """
            UPDATE import_activation_attempts
               SET state='committed', committed_at=?, updated_at=?
             WHERE import_id=? AND document_id=?
            """,
            (now, now, identity["import_id"], identity["document_id"]),
        )

    db.run_in_transaction(apply, mode="IMMEDIATE")


def test_preparing_document_is_hidden_from_every_read_surface_until_commit(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    try:
        identity = _import_committed_document(client, tmp_path, name="准备态全域隐藏")
        state = client.app.state.app_state
        db = state.db
        table_id = _add_active_structured_projection(db, identity)

        entity_response = client.get(f"/api/v1/clients/{identity['client_id']}/entities")
        relationship_response = client.get(
            f"/api/v1/clients/{identity['client_id']}/relationships"
        )
        assert entity_response.status_code == 200 and entity_response.json()["total"] > 0
        assert relationship_response.status_code == 200 and relationship_response.json()["total"] > 0
        assert identity["document_id"] in _workspace_document_ids(client, identity["client_id"])
        assert identity["document_id"] in _candidate_document_ids(client, identity["client_id"])

        _set_document_preparing(db, identity)

        leaks: list[str] = []
        entities = client.get(f"/api/v1/clients/{identity['client_id']}/entities")
        if entities.status_code != 200 or int(entities.json().get("total") or 0) != 0:
            leaks.append("实体列表")
        relationships = client.get(f"/api/v1/clients/{identity['client_id']}/relationships")
        if relationships.status_code != 200 or int(relationships.json().get("total") or 0) != 0:
            leaks.append("关系列表")
        tables = client.get(f"/api/v1/clients/{identity['client_id']}/structured-tables")
        if tables.status_code != 200 or int(tables.json().get("total") or 0) != 0:
            leaks.append("结构化表列表")
        if client.get(f"/api/v1/structured-tables/{table_id}").status_code != 404:
            leaks.append("结构化表详情")
        if identity["document_id"] in _workspace_document_ids(client, identity["client_id"]):
            leaks.append("工作台文档列表")
        if identity["document_id"] in _candidate_document_ids(client, identity["client_id"]):
            leaks.append("候选生成取材")
        preview = client.get(
            f"/api/v1/clients/{identity['client_id']}/documents/"
            f"{identity['document_id']}/reading-preview"
        )
        if preview.status_code != 404:
            leaks.append("阅读预览")
        full_text = client.get(
            f"/api/v1/documents/{identity['document_id']}/text",
            headers={"X-Yiyu-Client-Id": identity["client_id"]},
        )
        if full_text.status_code == 200:
            leaks.append("全文读取")

        _set_document_committed(db, identity)

        missing_after_commit: list[str] = []
        if int(client.get(f"/api/v1/clients/{identity['client_id']}/entities").json()["total"]) == 0:
            missing_after_commit.append("实体列表")
        if int(
            client.get(f"/api/v1/clients/{identity['client_id']}/relationships").json()["total"]
        ) == 0:
            missing_after_commit.append("关系列表")
        if int(
            client.get(f"/api/v1/clients/{identity['client_id']}/structured-tables").json()["total"]
        ) == 0:
            missing_after_commit.append("结构化表列表")
        if client.get(f"/api/v1/structured-tables/{table_id}").status_code != 200:
            missing_after_commit.append("结构化表详情")
        if identity["document_id"] not in _workspace_document_ids(client, identity["client_id"]):
            missing_after_commit.append("工作台文档列表")
        if identity["document_id"] not in _candidate_document_ids(client, identity["client_id"]):
            missing_after_commit.append("候选生成取材")
        if client.get(
            f"/api/v1/clients/{identity['client_id']}/documents/"
            f"{identity['document_id']}/reading-preview"
        ).status_code != 200:
            missing_after_commit.append("阅读预览")
        if client.get(
            f"/api/v1/documents/{identity['document_id']}/text",
            headers={"X-Yiyu-Client-Id": identity["client_id"]},
        ).status_code != 200:
            missing_after_commit.append("全文读取")

        assert leaks == [], f"preparing projections leaked: {leaks}"
        assert missing_after_commit == [], f"committed projections remained hidden: {missing_after_commit}"
    finally:
        client.__exit__(None, None, None)


def test_failed_activation_compensates_without_preparing_source_or_visible_derivatives(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    try:
        client_id = _create_client(client, "失败补偿无残留")
        source = tmp_path / "activation-failure.md"
        source.write_text(_SOURCE_TEXT, encoding="utf-8")

        def reject_final_activation(*_args, **_kwargs):
            raise ImportActivationError(
                "test_final_activation_rejected",
                "注入最终激活失败",
            )

        monkeypatch.setattr(
            "app.services.import_activation_authority.require_committed_import_activation",
            reject_final_activation,
        )
        queued = _import_one(client, client_id, source)
        db = client.app.state.app_state.db
        settled = _wait_for_import_terminal(db, str(queued["id"]), timeout_seconds=12.0)
        assert settled == {"status": "failed", "imported_count": 0, "skipped_count": 0}

        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM source_registry WHERE client_id=? AND status='preparing'",
                (client_id,),
            )
            or 0
        ) == 0
        assert int(
            db.scalar(
                """
                SELECT COUNT(1) FROM import_activation_attempts
                 WHERE import_id=? AND state NOT IN ('compensated','skipped')
                """,
                (str(queued["id"]),),
            )
            or 0
        ) == 0
        assert _workspace_document_ids(client, client_id) == set()
        assert _candidate_document_ids(client, client_id) == set()
        assert client.get(f"/api/v1/clients/{client_id}/entities").json()["total"] == 0
        assert client.get(f"/api/v1/clients/{client_id}/relationships").json()["total"] == 0
        assert client.get(f"/api/v1/clients/{client_id}/structured-tables").json()["total"] == 0
    finally:
        client.__exit__(None, None, None)


def test_duplicate_fact_publish_retry_does_not_inflate_entity_or_relation_statistics(
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    try:
        identity = _import_committed_document(client, tmp_path, name="重复投递幂等")
        state = client.app.state.app_state
        db = state.db
        outbox = db.fetchone(
            """
            SELECT outbox_id FROM document_activation_outbox
             WHERE document_id=? AND branch='fact_publish_and_contradiction'
             ORDER BY created_at DESC LIMIT 1
            """,
            (identity["document_id"],),
        )
        assert outbox is not None

        before = {
            "entity_count": int(
                db.scalar("SELECT COUNT(1) FROM entities WHERE client_id=?", (identity["client_id"],))
                or 0
            ),
            "mention_count_sum": int(
                db.scalar(
                    "SELECT COALESCE(SUM(mention_count),0) FROM entities WHERE client_id=?",
                    (identity["client_id"],),
                )
                or 0
            ),
            "mention_rows": int(
                db.scalar(
                    "SELECT COUNT(1) FROM entity_mentions WHERE v2_document_id=?",
                    (identity["v2_document_id"],),
                )
                or 0
            ),
            "relation_rows": int(
                db.scalar(
                    "SELECT COUNT(1) FROM relationship_triples WHERE source_v2_document_id=?",
                    (identity["v2_document_id"],),
                )
                or 0
            ),
        }
        assert before["entity_count"] > 0
        assert before["mention_rows"] > 0
        assert before["relation_rows"] > 0

        db.execute(
            """
            UPDATE document_activation_outbox
               SET state='pending', lease_owner='', lease_expires_at=NULL,
                   next_attempt_at=NULL, completed_at=NULL,
                   last_error='forced_duplicate_delivery'
             WHERE outbox_id=?
            """,
            (str(outbox["outbox_id"]),),
        )
        db.conn.commit()
        claim = claim_document_activation_outbox(
            db,
            outbox_id=str(outbox["outbox_id"]),
            lease_owner="test-duplicate-delivery",
        )
        assert claim is not None
        assert publish_document_activation_claim(
            db,
            data_dir=state.data_dir,
            ai_service=state.ai,
            broadcast_dispatcher=state.data_center_broadcast_dispatcher,
            claim=claim,
        )

        after = {
            "entity_count": int(
                db.scalar("SELECT COUNT(1) FROM entities WHERE client_id=?", (identity["client_id"],))
                or 0
            ),
            "mention_count_sum": int(
                db.scalar(
                    "SELECT COALESCE(SUM(mention_count),0) FROM entities WHERE client_id=?",
                    (identity["client_id"],),
                )
                or 0
            ),
            "mention_rows": int(
                db.scalar(
                    "SELECT COUNT(1) FROM entity_mentions WHERE v2_document_id=?",
                    (identity["v2_document_id"],),
                )
                or 0
            ),
            "relation_rows": int(
                db.scalar(
                    "SELECT COUNT(1) FROM relationship_triples WHERE source_v2_document_id=?",
                    (identity["v2_document_id"],),
                )
                or 0
            ),
        }
        assert after == before, f"duplicate delivery inflated projections: before={before}, after={after}"
    finally:
        client.__exit__(None, None, None)
