from pathlib import Path

from app.db import Database
from app.services.agent_worklogs import (
    build_agent_weekly_plans,
    build_agent_worklog_response,
    sync_agent_execution_tasks,
)


def _insert_task_and_log(
    db: Database,
    *,
    task_id: str,
    sandbox_id: str,
    organization_id: str,
    title: str,
) -> None:
    list_id = f"source-list-{sandbox_id}-{organization_id or 'local'}"
    db.execute(
        """
        INSERT OR IGNORE INTO task_lists(
            id, sandbox_id, organization_id, name, color, sort_order, is_default
        ) VALUES(?, ?, ?, '来源任务', '#64748B', 99, 0)
        """,
        (list_id, sandbox_id, organization_id),
    )
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status,
            priority, list_id, owner_name, ddl, source_type, tags_json,
            tag_ids_json, scope_mode, created_at, updated_at
        ) VALUES(?, ?, ?, ?, '', 'doing', 'normal', ?, '庆华',
                 '周五', 'manual', '[]', '[]', 'COLLAB_SHARED',
                 '2026-03-17T08:00:00', '2026-03-17T08:00:00')
        """,
        (task_id, sandbox_id, organization_id, title, list_id),
    )
    db.execute(
        """
        INSERT INTO activity_logs(
            id, actor_name, action, entity_type, entity_id, detail_json, created_at
        ) VALUES(?, '庆华', 'task.update', 'task', ?, ?, '2026-03-17T09:00:00')
        """,
        (f"log-{task_id}", task_id, f'{{"title":"{title}"}}'),
    )


def _insert_task_list(
    db: Database,
    *,
    list_id: str,
    sandbox_id: str,
    organization_id: str,
) -> None:
    db.execute(
        """
        INSERT INTO task_lists(
            id, sandbox_id, organization_id, name, color, sort_order, is_default
        ) VALUES(?, ?, ?, '收集箱', '#5B7BFE', 0, 1)
        """,
        (list_id, sandbox_id, organization_id),
    )


def test_scoped_robot_worklogs_keep_local_drafts_but_exclude_foreign_orgs(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "app.db")
    _insert_task_and_log(
        db,
        task_id="task-local-draft",
        sandbox_id="sandbox-a",
        organization_id="",
        title="同沙箱本地草稿",
    )
    _insert_task_and_log(
        db,
        task_id="task-org-a",
        sandbox_id="sandbox-a",
        organization_id="org-a",
        title="机构甲任务",
    )
    _insert_task_and_log(
        db,
        task_id="task-org-b",
        sandbox_id="sandbox-a",
        organization_id="org-b",
        title="同沙箱机构乙任务",
    )
    _insert_task_and_log(
        db,
        task_id="task-sandbox-b",
        sandbox_id="sandbox-b",
        organization_id="org-a",
        title="另一沙箱任务",
    )
    thread_sync_path = tmp_path / "thread-sync.md"
    thread_sync_path.write_text("# Thread Sync\n", encoding="utf-8")

    org_response = build_agent_worklog_response(
        db=db,
        month_label="2026-03",
        thread_sync_path=thread_sync_path,
        sandbox_id="sandbox-a",
        organization_id="org-a",
    )
    org_summary = "\n".join(item.summary for item in org_response.worklogs)
    assert "同沙箱本地草稿" in org_summary
    assert "机构甲任务" in org_summary
    assert "同沙箱机构乙任务" not in org_summary
    assert "另一沙箱任务" not in org_summary

    local_response = build_agent_worklog_response(
        db=db,
        month_label="2026-03",
        thread_sync_path=thread_sync_path,
        sandbox_id="sandbox-a",
        organization_id="",
    )
    local_summary = "\n".join(item.summary for item in local_response.worklogs)
    assert "同沙箱本地草稿" in local_summary
    assert "机构甲任务" not in local_summary
    assert "同沙箱机构乙任务" not in local_summary


def test_robot_task_sync_namespaces_ids_and_deletion_by_workspace(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _insert_task_list(
        db,
        list_id="list-a",
        sandbox_id="sandbox-a",
        organization_id="org-a",
    )
    _insert_task_list(
        db,
        list_id="list-b",
        sandbox_id="sandbox-b",
        organization_id="org-b",
    )
    _insert_task_and_log(
        db,
        task_id="task-org-a",
        sandbox_id="sandbox-a",
        organization_id="org-a",
        title="机构甲任务",
    )
    _insert_task_and_log(
        db,
        task_id="task-org-b",
        sandbox_id="sandbox-b",
        organization_id="org-b",
        title="机构乙任务",
    )
    thread_sync_path = tmp_path / "thread-sync.md"
    thread_sync_path.write_text("# Thread Sync\n", encoding="utf-8")

    ids_a = sync_agent_execution_tasks(
        db=db,
        week_label="2026-W12",
        thread_sync_path=thread_sync_path,
        sandbox_id="sandbox-a",
        organization_id="org-a",
    )
    ids_b = sync_agent_execution_tasks(
        db=db,
        week_label="2026-W12",
        thread_sync_path=thread_sync_path,
        sandbox_id="sandbox-b",
        organization_id="org-b",
    )
    assert ids_a
    assert ids_b
    assert set(ids_a).isdisjoint(ids_b)
    assert db.scalar(
        "SELECT COUNT(*) FROM tasks WHERE source_type = 'agent_auto' AND sandbox_id = ? AND organization_id = ?",
        ("sandbox-a", "org-a"),
    ) == len(ids_a)
    assert db.scalar(
        "SELECT COUNT(*) FROM tasks WHERE source_type = 'agent_auto' AND sandbox_id = ? AND organization_id = ?",
        ("sandbox-b", "org-b"),
    ) == len(ids_b)

    sync_agent_execution_tasks(
        db=db,
        week_label="2026-W12",
        thread_sync_path=thread_sync_path,
        sandbox_id="sandbox-a",
        organization_id="org-a",
    )
    assert db.scalar(
        "SELECT COUNT(*) FROM tasks WHERE source_type = 'agent_auto' AND sandbox_id = ? AND organization_id = ?",
        ("sandbox-b", "org-b"),
    ) == len(ids_b)


def test_scoped_plans_do_not_import_unowned_legacy_manual_override(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _insert_task_and_log(
        db,
        task_id="task-org-a",
        sandbox_id="sandbox-a",
        organization_id="org-a",
        title="机构甲真实任务",
    )
    db.execute(
        """
        INSERT INTO agent_weekly_plan_overrides(
            id, week_label, agent_key, summary, plan_items_json, updated_by,
            created_at, updated_at
        ) VALUES('global-override', '2026-W12', 'strategy_design',
                 '无归属的旧版全局计划',
                 '[{"title":"不应串入机构甲","status":"doing"}]',
                 'legacy', '2026-03-17T10:00:00', '2026-03-17T10:00:00')
        """
    )
    thread_sync_path = tmp_path / "thread-sync.md"
    thread_sync_path.write_text("# Thread Sync\n", encoding="utf-8")

    plans = build_agent_weekly_plans(
        db=db,
        week_label="2026-W12",
        thread_sync_path=thread_sync_path,
        sandbox_id="sandbox-a",
        organization_id="org-a",
    )
    qinghua = next(plan for plan in plans if plan.agentName == "庆华")
    assert qinghua.summary != "无归属的旧版全局计划"
    assert all(item.title != "不应串入机构甲" for item in qinghua.planItems)
