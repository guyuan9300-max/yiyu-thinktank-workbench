from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.task_ai_duration import extract_explicit_task_duration_minutes


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("今天晚上九点整理个人三层记忆架构反思，预计20分钟", 20),
        ("明天下午四点完成第二轮身份复核，优先级高，预计45分钟", 45),
        ("预估需要1小时20分钟", 80),
        ("会议时长为1.5小时", 90),
        ("这项工作大约半小时", 30),
        ("访谈预计一个半小时", 90),
    ],
)
def test_extracts_only_explicit_user_duration(text: str, expected: int) -> None:
    assert extract_explicit_task_duration_minutes(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "晚上九点整理笔记",
        "20分钟后提醒我整理笔记",
        "约20分钟后提醒我整理笔记",
        "今天20:45开始整理笔记",
    ],
)
def test_does_not_confuse_clock_or_relative_offset_with_duration(text: str) -> None:
    assert extract_explicit_task_duration_minutes(text) is None


@pytest.mark.parametrize(
    ("text", "scheduled_start", "scheduled_end", "expected_minutes"),
    [
        (
            "今天晚上九点整理个人三层记忆架构反思，预计20分钟",
            "2026-07-19T21:00",
            "2026-07-19T21:20",
            20,
        ),
        (
            "明天下午四点完成第二轮身份复核，优先级高，预计45分钟",
            "2026-07-20T16:00",
            "2026-07-20T16:45",
            45,
        ),
    ],
)
def test_ai_parse_contract_preserves_duration_through_sqlite_without_model(
    tmp_path,
    text: str,
    scheduled_start: str,
    scheduled_end: str,
    expected_minutes: int,
) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        parse_response = client.post(
            "/api/v1/tasks/ai-parse",
            json={
                "text": text,
                "currentDate": "2026-07-19",
            },
        )
        assert parse_response.status_code == 200, parse_response.text
        duration_minutes = parse_response.json()["durationMinutes"]
        assert duration_minutes == expected_minutes

        list_id = client.get("/api/v1/tasks").json()["lists"][0]["id"]
        create_response = client.post(
            "/api/v1/tasks",
            json={
                "title": "整理个人三层记忆架构反思",
                "desc": "验证用户明确输入的预计时长不会被默认值覆盖",
                "priority": "normal",
                "listId": list_id,
                "scheduledStartAt": scheduled_start,
                "scheduledEndAt": scheduled_end,
                "durationMinutes": duration_minutes,
                "ddl": "2026-07-19 21:00",
                "scopeMode": "PERSONAL_ONLY",
            },
        )
        assert create_response.status_code == 200, create_response.text
        created = create_response.json()
        assert created["durationMinutes"] == expected_minutes
        assert created["scheduledStartAt"] == scheduled_start
        assert created["scheduledEndAt"] == scheduled_end

        stored = client.app.state.app_state.db.fetchone(
            """
            SELECT scheduled_start_at, scheduled_end_at, duration_minutes
            FROM tasks
            WHERE id = ?
            """,
            (created["id"],),
        )
        assert stored is not None
        assert dict(stored) == {
            "scheduled_start_at": scheduled_start,
            "scheduled_end_at": scheduled_end,
            "duration_minutes": expected_minutes,
        }
