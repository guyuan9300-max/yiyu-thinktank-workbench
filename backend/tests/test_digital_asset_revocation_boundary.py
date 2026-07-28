from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.main import create_app, now_iso
from app.services.derived_projection_access import list_authorized_client_dna_rows
from app.services.digital_asset_center import build_client_digital_assets
from app.services.source_registry_store import register_source
from tests.test_legacy_document_memory_lineage import (
    CLIENT_ID,
    SUMMARY_TOKEN,
    _fact_row,
    _seed_document,
    _seed_workspace,
    _write_summary,
)
from tests.test_narrative_mirror_reauthorization import (
    _create_workspace_and_client,
    _seed_public_document,
)


NARRATIVE_TOKEN = "数字资产撤权边界唯一标记-不可复活"
LEGACY_TOKEN = "旧式无依赖数字资产快照-不可成为权威"
TASK_TOKEN = "任务对象依赖唯一标记-旧叙事必须失效"


def test_manual_dna_read_does_not_enumerate_unrelated_source_history() -> None:
    queries: list[str] = []

    class _ManualOnlyDatabase:
        def fetchone(self, sql: str, params: tuple[object, ...] = ()) -> dict[str, str]:
            queries.append(sql)
            return {"sandbox_id": "sandbox", "organization_id": "org"}

        def fetchall(self, sql: str, params: tuple[object, ...] = ()) -> list[dict[str, str]]:
            queries.append(sql)
            if "FROM client_dna_documents" in sql:
                return [
                    {
                        "client_id": "client",
                        "module_key": "organization_intro",
                        "source_kind": "manual",
                        "updated_at": "2026-07-20T00:00:00+00:00",
                    }
                ]
            if "FROM source_registry" in sql:
                raise AssertionError("manual DNA must not scan source history")
            return []

    rows = list_authorized_client_dna_rows(_ManualOnlyDatabase(), "client")  # type: ignore[arg-type]

    assert [row["module_key"] for row in rows] == ["organization_intro"]
    assert not any("FROM source_registry" in query for query in queries)


def test_authoritative_dna_read_does_not_scan_legacy_generated_candidate_sources() -> None:
    queries: list[str] = []

    class _GeneratedOnlyDatabase:
        def fetchone(self, sql: str, params: tuple[object, ...] = ()) -> dict[str, str]:
            queries.append(sql)
            return {"sandbox_id": "sandbox", "organization_id": "org"}

        def fetchall(self, sql: str, params: tuple[object, ...] = ()) -> list[dict[str, str]]:
            queries.append(sql)
            if "FROM client_dna_documents" in sql:
                return [
                    {
                        "client_id": "client",
                        "module_key": "organization_intro",
                        "source_kind": "generated",
                        "updated_at": "2026-07-20T00:00:00+00:00",
                    }
                ]
            if "FROM source_registry" in sql:
                raise AssertionError(
                    "authoritative DNA reads must not scan sources for discarded AI candidates"
                )
            return []

    rows = list_authorized_client_dna_rows(_GeneratedOnlyDatabase(), "client")  # type: ignore[arg-type]

    assert rows == []
    assert not any("FROM source_registry" in query for query in queries)


def _metric_values(detail: object) -> dict[str, int]:
    return {
        str(item.key): int(item.value)
        for item in getattr(detail, "metrics")
    }


def _response_metric_values(payload: dict[str, object]) -> dict[str, int]:
    metrics = payload.get("metrics")
    assert isinstance(metrics, list)
    return {
        str(item["key"]): int(item["value"])
        for item in metrics
        if isinstance(item, dict)
    }


def _seed_client_task(
    client: TestClient,
    *,
    task_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    marker: str,
) -> None:
    db = client.app.state.app_state.db
    task_list = db.fetchone("SELECT id FROM task_lists ORDER BY id ASC LIMIT 1")
    assert task_list is not None
    stamp = now_iso()
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority,
            list_id, creator_id, owner_id, owner_name, progress_status, ddl,
            source_type, source_id, tags_json, tag_ids_json, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, 'todo', 'normal', ?, 'task-dependency-owner',
                 'task-dependency-owner', '任务依赖测试人', 'todo', '',
                 'client', ?, '[]', '[]', ?, ?)
        """,
        (
            task_id,
            sandbox_id,
            organization_id,
            marker,
            marker,
            str(task_list["id"]),
            client_id,
            stamp,
            stamp,
        ),
    )


def _refresh_task_backed_narrative(client: TestClient, client_id: str, marker: str) -> None:
    prompts: list[str] = []

    def _generate(**kwargs: object) -> str:
        prompts.append(str(kwargs.get("prompt") or ""))
        return "## 资料概况\n" + TASK_TOKEN

    client.app.state.app_state.ai._qwen_generate = _generate  # type: ignore[method-assign]
    refreshed = client.post(f"/api/v1/clients/{client_id}/digital-assets/narrative/refresh")
    assert refreshed.status_code == 200, refreshed.text
    assert any(marker in prompt for prompt in prompts)
    active = client.get(f"/api/v1/clients/{client_id}/digital-assets")
    assert active.status_code == 200, active.text
    assert TASK_TOKEN in active.text


def test_build_client_digital_assets_revocation_removes_content_and_virtual_counts_after_restart(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "app.db"
    db = Database(db_path)
    _seed_workspace(db)
    source_id = _seed_document(db)
    _write_summary(db)

    active = build_client_digital_assets(db, CLIENT_ID)
    active_payload = active.model_dump_json()
    active_metrics = _metric_values(active)
    assert SUMMARY_TOKEN in active_payload
    assert active_metrics["documents"] == 1
    assert active_metrics["memoryFacts"] == 1

    db.execute(
        "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
        (now_iso(), source_id),
    )

    revoked = build_client_digital_assets(db, CLIENT_ID)
    revoked_payload = revoked.model_dump_json()
    revoked_metrics = _metric_values(revoked)
    assert SUMMARY_TOKEN not in revoked_payload
    assert revoked_metrics["documents"] == 0
    assert revoked_metrics["memoryFacts"] == 0
    fact = _fact_row(db)
    assert fact is not None
    assert str(fact["lifecycle_status"]) == "inactive"
    db.conn.close()

    restarted_db = Database(db_path)
    after_restart = build_client_digital_assets(restarted_db, CLIENT_ID)
    after_restart_payload = after_restart.model_dump_json()
    after_restart_metrics = _metric_values(after_restart)
    assert SUMMARY_TOKEN not in after_restart_payload
    assert after_restart_metrics["documents"] == 0
    assert after_restart_metrics["memoryFacts"] == 0
    restarted_db.conn.close()


def test_digital_asset_endpoint_reauthorizes_generated_snapshot_now_and_after_restart(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    with TestClient(create_app(data_dir), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, owner_user_id, client_id = _create_workspace_and_client(client)
        source_id = _seed_public_document(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=owner_user_id,
        )
        client.app.state.app_state.ai._qwen_generate = lambda **_kwargs: (  # type: ignore[method-assign]
            "## 资料概况\n" + NARRATIVE_TOKEN
        )

        refreshed = client.post(f"/api/v1/clients/{client_id}/digital-assets/narrative/refresh")
        assert refreshed.status_code == 200, refreshed.text
        active = client.get(f"/api/v1/clients/{client_id}/digital-assets")
        assert active.status_code == 200, active.text
        assert NARRATIVE_TOKEN in active.text
        assert _response_metric_values(active.json())["documents"] == 1

        client.app.state.app_state.db.execute(
            "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
            (now_iso(), source_id),
        )
        revoked = client.get(f"/api/v1/clients/{client_id}/digital-assets")
        assert revoked.status_code == 200, revoked.text
        assert NARRATIVE_TOKEN not in revoked.text
        assert revoked.json().get("aiNarrative") is None
        revoked_metrics = _response_metric_values(revoked.json())
        assert revoked_metrics["documents"] == 0
        assert revoked_metrics["memoryFacts"] == 0

    with TestClient(create_app(data_dir), raise_server_exceptions=False) as restarted:
        after_restart = restarted.get(f"/api/v1/clients/{client_id}/digital-assets")
        assert after_restart.status_code == 200, after_restart.text
        assert NARRATIVE_TOKEN not in after_restart.text
        assert after_restart.json().get("aiNarrative") is None
        after_restart_metrics = _response_metric_values(after_restart.json())
        assert after_restart_metrics["documents"] == 0
        assert after_restart_metrics["memoryFacts"] == 0


def test_digital_asset_endpoint_rejects_legacy_snapshot_without_dependency_proof(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _sandbox_id, _organization_id, _owner_user_id, client_id = _create_workspace_and_client(client)
        stamp = now_iso()
        client.app.state.app_state.db.execute(
            """
            INSERT INTO digital_asset_narrative_snapshots(
                id, client_id, source_fingerprint, content_markdown, material_audit_json,
                quality_warnings_json, raw_output, provider, model, generated_at,
                failure_reason, created_at, updated_at
            ) VALUES('legacy-unverified-digital-asset-snapshot', ?, 'legacy', ?, '{}',
                     '[]', ?, 'legacy', 'legacy', ?, '', ?, ?)
            """,
            (client_id, LEGACY_TOKEN, json.dumps({"raw": LEGACY_TOKEN}), stamp, stamp, stamp),
        )

        response = client.get(f"/api/v1/clients/{client_id}/digital-assets")
        assert response.status_code == 200, response.text
        assert LEGACY_TOKEN not in response.text
        assert response.json().get("aiNarrative") is None


def test_digital_asset_snapshot_with_two_sources_fails_when_either_source_is_revoked(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, owner_user_id, client_id = _create_workspace_and_client(client)
        first_source_id = _seed_public_document(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=owner_user_id,
        )
        db = client.app.state.app_state.db
        second_source_id = register_source(
            db,
            source_type="file_import",
            source_channel="local_workspace",
            source_owner=owner_user_id,
            client_id=client_id,
            user_id=owner_user_id,
            org_id=organization_id,
            visibility_scope="project_public",
            content="第二份独立来源用于验证任意一个撤权即整体失效",
            source_role="file",
            raw_reference="v2-document-narrative-revoke",
            strict_4_required=False,
        )
        assert second_source_id != first_source_id
        client.app.state.app_state.ai._qwen_generate = lambda **_kwargs: (  # type: ignore[method-assign]
            "## 资料概况\n" + NARRATIVE_TOKEN
        )
        refreshed = client.post(f"/api/v1/clients/{client_id}/digital-assets/narrative/refresh")
        assert refreshed.status_code == 200, refreshed.text
        active = client.get(f"/api/v1/clients/{client_id}/digital-assets")
        assert active.status_code == 200, active.text
        assert NARRATIVE_TOKEN in active.text

        db.execute(
            "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
            (now_iso(), second_source_id),
        )
        first_source = db.fetchone(
            "SELECT status FROM source_registry WHERE source_id = ?",
            (first_source_id,),
        )
        assert first_source is not None
        assert str(first_source["status"]) == "active"

        revoked = client.get(f"/api/v1/clients/{client_id}/digital-assets")
        assert revoked.status_code == 200, revoked.text
        assert NARRATIVE_TOKEN not in revoked.text
        assert revoked.json().get("aiNarrative") is None


def test_digital_asset_snapshot_authorization_query_error_fails_closed(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, owner_user_id, client_id = _create_workspace_and_client(client)
        _seed_public_document(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=owner_user_id,
        )
        client.app.state.app_state.ai._qwen_generate = lambda **_kwargs: (  # type: ignore[method-assign]
            "## 资料概况\n" + NARRATIVE_TOKEN
        )
        refreshed = client.post(f"/api/v1/clients/{client_id}/digital-assets/narrative/refresh")
        assert refreshed.status_code == 200, refreshed.text
        assert NARRATIVE_TOKEN in client.get(f"/api/v1/clients/{client_id}/digital-assets").text

        db = client.app.state.app_state.db
        original_fetchall = db.fetchall

        def _fail_dependency_authorization(sql: str, params: tuple[object, ...] = ()):
            if "derived_projection_source_dependencies" in sql:
                raise sqlite3.DatabaseError("injected dependency authorization failure")
            return original_fetchall(sql, params)

        monkeypatch.setattr(db, "fetchall", _fail_dependency_authorization)  # type: ignore[attr-defined]
        response = client.get(f"/api/v1/clients/{client_id}/digital-assets")
        assert response.status_code == 200, response.text
        assert NARRATIVE_TOKEN not in response.text
        assert response.json().get("aiNarrative") is None


@pytest.mark.parametrize("mutation", ["delete", "move_to_other_client"])
def test_task_backed_digital_asset_snapshot_invalidates_when_task_leaves_client_scope(
    tmp_path: Path,
    mutation: str,
) -> None:
    with TestClient(create_app(tmp_path / mutation), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, _owner_user_id, client_id = _create_workspace_and_client(client)
        marker = f"本客户任务-{mutation}"
        task_id = f"task-digital-asset-{mutation}"
        _seed_client_task(
            client,
            task_id=task_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            marker=marker,
        )
        _refresh_task_backed_narrative(client, client_id, marker)

        db = client.app.state.app_state.db
        if mutation == "delete":
            db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        else:
            other = client.post(
                "/api/v1/clients",
                json={
                    "name": "任务移入的其他客户",
                    "alias": "",
                    "domain": "公益",
                    "type": "公益组织",
                    "intro": "仅用于对象依赖边界测试",
                    "stage": "active",
                    "color": "#5B7BFE",
                },
            )
            assert other.status_code == 200, other.text
            db.execute(
                "UPDATE tasks SET source_id = ?, updated_at = ? WHERE id = ?",
                (str(other.json()["id"]), now_iso(), task_id),
            )

        response = client.get(f"/api/v1/clients/{client_id}/digital-assets")
        assert response.status_code == 200, response.text
        assert TASK_TOKEN not in response.text
        assert response.json().get("aiNarrative") is None


def test_task_backed_digital_asset_snapshot_invalidates_when_task_content_changes(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, _owner_user_id, client_id = _create_workspace_and_client(client)
        marker = "变更前任务内容-必须进入生成资料包"
        task_id = "task-digital-asset-content-change"
        _seed_client_task(
            client,
            task_id=task_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            marker=marker,
        )
        _refresh_task_backed_narrative(client, client_id, marker)

        client.app.state.app_state.db.execute(
            """
            UPDATE tasks
            SET title = '变更后任务内容', description = '原内容已经不再有效',
                updated_at = '2099-07-20T12:00:00'
            WHERE id = ?
            """,
            (task_id,),
        )
        response = client.get(f"/api/v1/clients/{client_id}/digital-assets")
        assert response.status_code == 200, response.text
        assert TASK_TOKEN not in response.text
        assert response.json().get("aiNarrative") is None


def test_unrelated_client_task_change_does_not_invalidate_digital_asset_snapshot(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, _owner_user_id, client_id = _create_workspace_and_client(client)
        own_marker = "本客户稳定任务-不能被其他客户误伤"
        _seed_client_task(
            client,
            task_id="task-digital-asset-own-client",
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            marker=own_marker,
        )
        other = client.post(
            "/api/v1/clients",
            json={
                "name": "无关任务所属客户",
                "alias": "",
                "domain": "公益",
                "type": "公益组织",
                "intro": "用于证明依赖隔离",
                "stage": "active",
                "color": "#5B7BFE",
            },
        )
        assert other.status_code == 200, other.text
        other_client_id = str(other.json()["id"])
        other_task_id = "task-digital-asset-unrelated-client"
        _seed_client_task(
            client,
            task_id=other_task_id,
            client_id=other_client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            marker="其他客户的任务",
        )
        _refresh_task_backed_narrative(client, client_id, own_marker)

        client.app.state.app_state.db.execute(
            """
            UPDATE tasks
            SET title = '其他客户任务已变化', updated_at = '2099-07-20T12:00:00'
            WHERE id = ?
            """,
            (other_task_id,),
        )
        response = client.get(f"/api/v1/clients/{client_id}/digital-assets")
        assert response.status_code == 200, response.text
        assert TASK_TOKEN in response.text
        assert response.json().get("aiNarrative") is not None
