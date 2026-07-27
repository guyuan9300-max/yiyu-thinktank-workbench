from __future__ import annotations

import sys
from pathlib import Path


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.services.data_center_access import DataCenterAccessContext
from app.services.weekly_review_material_pack import build_weekly_review_material_pack


def _make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "app.db")
    db.execute(
        """
        INSERT OR IGNORE INTO task_lists(id, name, color, sort_order, is_default)
        VALUES('list-weekly-event-access', '周复盘权限测试', '#5B7BFE', 0, 0)
        """
    )
    return db


def _insert_event_line(
    db: Database,
    event_line_id: str,
    *,
    visibility: str,
    owner_id: str = "event-owner",
    participants_json: str = "[]",
) -> None:
    db.execute(
        """
        INSERT INTO event_lines(
            id, organization_id, name, status, owner_id, participant_ids_json,
            created_at, updated_at, visibility_scope
        )
        VALUES(?, 'org-weekly-access', ?, 'active', ?, ?,
            '2026-05-01T00:00:00', '2026-05-01T00:00:00', ?)
        """,
        (event_line_id, event_line_id, owner_id, participants_json, visibility),
    )


def _insert_task(db: Database, task_id: str, event_line_id: str) -> None:
    db.execute(
        """
        INSERT INTO tasks(
            id, organization_id, title, description, status, priority, list_id,
            creator_id, owner_id, owner_name, progress_status, ddl, due_date,
            scope_mode, event_line_id, source_type, tags_json, tag_ids_json,
            created_at, updated_at
        )
        VALUES(?, 'org-weekly-access', ?, '权限边界测试', 'done', 'normal',
            'list-weekly-event-access', 'task-creator', 'task-owner', '任务负责人',
            'done', '', '2026-05-05', 'COLLAB_SHARED', ?, 'manual', '[]', '[]',
            '2026-05-05T00:00:00', '2026-05-05T00:00:00')
        """,
        (task_id, task_id, event_line_id),
    )


def _build_pack(db: Database, tmp_path: Path, *, task_ids: list[str], include_personal: bool, role: str = "ceo"):
    return build_weekly_review_material_pack(
        db=db,
        data_dir=tmp_path / "data",
        access_context=DataCenterAccessContext(
            organization_id="org-weekly-access",
            viewer_user_id="viewer-1",
            role=role,
            include_personal=include_personal,
        ),
        week_label="2026-W19",
        task_ids=task_ids,
    )


def test_shared_weekly_material_accepts_only_explicit_public_event_lines(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    cases = {
        "task-public": ("line-public", "project_public"),
        "task-private-owner": ("line-private-owner", "private"),
        "task-private-participant": ("line-private-participant", "self"),
        "task-blank": ("line-blank", ""),
        "task-unknown": ("line-unknown", "organization_shared"),
    }
    for task_id, (event_line_id, visibility) in cases.items():
        _insert_event_line(
            db,
            event_line_id,
            visibility=visibility,
            owner_id="viewer-1" if "owner" in task_id else "other-user",
            participants_json='["viewer-1"]' if "participant" in task_id else "[]",
        )
        _insert_task(db, task_id, event_line_id)

    pack = _build_pack(db, tmp_path, task_ids=list(cases), include_personal=False)

    assert [task["taskId"] for task in pack["tasks"]] == ["task-public"]
    assert [line["eventLineId"] for line in pack["eventLines"]] == ["line-public"]
    assert pack["eventLines"][0]["visibilityScope"] == "project_public"


def test_personal_weekly_material_allows_private_owner_and_participant_only(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    private_cases = {
        "task-owner": ("line-owner", "viewer-1", "[]"),
        "task-participant": ("line-participant", "other-user", '["viewer-1"]'),
        "task-stranger": ("line-stranger", "other-user", '["someone-else"]'),
        "task-malformed-participants": ("line-malformed", "other-user", "not-json"),
    }
    for task_id, (event_line_id, owner_id, participants_json) in private_cases.items():
        _insert_event_line(
            db,
            event_line_id,
            visibility="personal",
            owner_id=owner_id,
            participants_json=participants_json,
        )
        _insert_task(db, task_id, event_line_id)

    pack = _build_pack(
        db,
        tmp_path,
        task_ids=list(private_cases),
        include_personal=True,
        role="employee",
    )

    assert {task["taskId"] for task in pack["tasks"]} == {"task-owner", "task-participant"}
    assert {line["eventLineId"] for line in pack["eventLines"]} == {"line-owner", "line-participant"}
    assert {line["visibilityScope"] for line in pack["eventLines"]} == {"private"}


def test_bound_task_fails_closed_when_event_line_is_missing(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    _insert_task(db, "task-orphaned-line", "line-does-not-exist")

    pack = _build_pack(
        db,
        tmp_path,
        task_ids=["task-orphaned-line"],
        include_personal=True,
    )

    assert pack["tasks"] == []
    assert pack["eventLines"] == []
    assert pack["missingMeta"]["emptyMaterialPackReason"] == "all_explicit_tasks_filtered"
