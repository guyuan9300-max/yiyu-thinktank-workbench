from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app, now_iso
from app.services.digital_asset_center import build_client_digital_assets
from app.services.digital_asset_narrative import build_digital_asset_narrative_context
from tests.test_narrative_mirror_reauthorization import _create_workspace_and_client


LOCAL_EVENT_MARKER = "当前工作区战略事件线唯一标记"
LOCAL_TASK_MARKER = "当前工作区战略任务唯一标记"
FOREIGN_SANDBOX_EVENT_MARKER = "外部沙箱事件线绝不能进入数字资产"
FOREIGN_SANDBOX_TASK_MARKER = "外部沙箱任务绝不能进入数字资产"
FOREIGN_ORGANIZATION_EVENT_MARKER = "外部组织事件线绝不能进入数字资产"
FOREIGN_ORGANIZATION_TASK_MARKER = "外部组织任务绝不能进入数字资产"
FOREIGN_MARKERS = (
    FOREIGN_SANDBOX_EVENT_MARKER,
    FOREIGN_SANDBOX_TASK_MARKER,
    FOREIGN_ORGANIZATION_EVENT_MARKER,
    FOREIGN_ORGANIZATION_TASK_MARKER,
)


def _seed_event_and_task(
    client: TestClient,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    suffix: str,
    event_marker: str,
    task_marker: str,
) -> None:
    db = client.app.state.app_state.db
    task_list = db.fetchone("SELECT id FROM task_lists ORDER BY id ASC LIMIT 1")
    assert task_list is not None
    stamp = now_iso()
    event_line_id = f"event-digital-asset-scope-{suffix}"
    db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, kind, status, stage, summary,
            intent, primary_client_id, primary_client_name, created_at, updated_at
        ) VALUES(?, ?, ?, ?, 'project_line', 'active', '战略推进', ?, ?, ?,
                 '数字资产权限测试客户', ?, ?)
        """,
        (
            event_line_id,
            sandbox_id,
            organization_id,
            event_marker,
            event_marker,
            event_marker,
            client_id,
            stamp,
            stamp,
        ),
    )
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority,
            list_id, creator_id, owner_id, owner_name, progress_status, ddl,
            scope_mode, event_line_id, source_type, source_id, tags_json,
            tag_ids_json, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, 'todo', 'normal', ?, 'scope-test-user',
                 'scope-test-user', '权限测试人', 'todo', '', 'COLLAB_SHARED', ?,
                 'client', ?, '[]', '[]', ?, ?)
        """,
        (
            f"task-digital-asset-scope-{suffix}",
            sandbox_id,
            organization_id,
            task_marker,
            task_marker,
            str(task_list["id"]),
            event_line_id,
            client_id,
            stamp,
            stamp,
        ),
    )


def _metric_values(detail: object) -> dict[str, int]:
    return {str(item.key): int(item.value) for item in getattr(detail, "metrics")}


def _seed_local_and_foreign_workspace_records(
    client: TestClient,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
) -> None:
    _seed_event_and_task(
        client,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        suffix="local",
        event_marker=LOCAL_EVENT_MARKER,
        task_marker=LOCAL_TASK_MARKER,
    )
    _seed_event_and_task(
        client,
        client_id=client_id,
        sandbox_id="foreign-sandbox",
        organization_id=organization_id,
        suffix="foreign-sandbox",
        event_marker=FOREIGN_SANDBOX_EVENT_MARKER,
        task_marker=FOREIGN_SANDBOX_TASK_MARKER,
    )
    _seed_event_and_task(
        client,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id="foreign-organization",
        suffix="foreign-organization",
        event_marker=FOREIGN_ORGANIZATION_EVENT_MARKER,
        task_marker=FOREIGN_ORGANIZATION_TASK_MARKER,
    )


def test_digital_asset_detail_excludes_foreign_workspace_event_and_task(
    tmp_path: Path,
) -> None:
    """直接数字资产明细只能读取客户当前工作区的数据。"""
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, _owner_user_id, client_id = _create_workspace_and_client(client)
        _seed_local_and_foreign_workspace_records(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
        )

        detail = build_client_digital_assets(client.app.state.app_state.db, client_id)
        payload = detail.model_dump_json()

        assert LOCAL_EVENT_MARKER in payload
        assert LOCAL_TASK_MARKER in payload
        assert [
            marker
            for marker in FOREIGN_MARKERS
            if marker in payload
        ] == []


def test_digital_asset_metrics_count_only_exact_workspace_event_and_task(
    tmp_path: Path,
) -> None:
    """事件线/任务计数不能把其他沙箱或组织的同客户记录算进去。"""
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, _owner_user_id, client_id = _create_workspace_and_client(client)
        _seed_local_and_foreign_workspace_records(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
        )

        metrics = _metric_values(build_client_digital_assets(client.app.state.app_state.db, client_id))

        assert {
            "eventLines": metrics["eventLines"],
            "tasks": metrics["tasks"],
        } == {"eventLines": 1, "tasks": 1}


def test_digital_asset_narrative_context_excludes_foreign_workspace_event_and_task(
    tmp_path: Path,
) -> None:
    """AI 生成叙事的上下文和计数不能吸收其他沙箱/组织的同客户记录。"""
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, _owner_user_id, client_id = _create_workspace_and_client(client)
        _seed_local_and_foreign_workspace_records(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
        )

        context = build_digital_asset_narrative_context(client.app.state.app_state.db, client_id)
        payload = json.dumps(context, ensure_ascii=False, sort_keys=True)
        counts = context["materialAudit"]["counts"]

        assert LOCAL_EVENT_MARKER in payload
        assert LOCAL_TASK_MARKER in payload
        assert {
            "eventLines": counts["eventLines"],
            "tasks": counts["tasks"],
            "foreignMarkers": [
                marker
                for marker in FOREIGN_MARKERS
                if marker in payload
            ],
        } == {"eventLines": 1, "tasks": 1, "foreignMarkers": []}
