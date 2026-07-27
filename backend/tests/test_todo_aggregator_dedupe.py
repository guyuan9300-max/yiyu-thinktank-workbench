from __future__ import annotations

import pytest

from app.services.todo_aggregator import UnifiedTodo, _dedupe_todos, collect_all_todos


def _todo(*, source: str, raw_id: str, owner: str, due: str) -> UnifiedTodo:
    return UnifiedTodo(
        id=f"{source}:{raw_id}",
        source=source,  # type: ignore[arg-type]
        title="确认下一阶段计划",
        owner=owner,
        due_date=due,
        status="pending",
        direction="内部",
        related_to="测试",
        raw_id=raw_id,
        severity="medium",
    )


def test_same_title_with_different_owner_and_due_is_not_swallowed() -> None:
    todos = [
        _todo(source="task", raw_id="task-a", owner="张三", due="2026-07-21"),
        _todo(source="commitment", raw_id="commit-b", owner="李四", due="2026-08-01"),
    ]
    assert [item.raw_id for item in _dedupe_todos(todos)] == ["task-a", "commit-b"]


def test_same_owner_with_different_due_is_not_swallowed() -> None:
    todos = [
        _todo(source="task", raw_id="task-a", owner="张三", due="2026-07-21"),
        _todo(source="meeting_action", raw_id="action-b", owner="张三", due="2026-08-01"),
    ]
    assert [item.raw_id for item in _dedupe_todos(todos)] == ["task-a", "action-b"]


def test_same_business_anchors_keep_the_authoritative_task() -> None:
    todos = [
        _todo(source="meeting_action", raw_id="action-b", owner="张三", due="2026-07-21"),
        _todo(source="task", raw_id="task-a", owner="张三", due="2026-07-21"),
    ]
    kept = _dedupe_todos(todos)
    assert len(kept) == 1
    assert kept[0].raw_id == "task-a"


class _BrokenDatabase:
    def fetchall(self, *_args, **_kwargs):
        raise RuntimeError("synthetic source read failure")


def test_strict_aggregation_rejects_partial_success() -> None:
    with pytest.raises(RuntimeError, match="synthetic source read failure"):
        collect_all_todos(
            _BrokenDatabase(),
            "client-test",
            sandbox_id="sandbox-test",
            strict=True,
        )


def test_legacy_non_strict_aggregation_can_still_degrade_for_old_callers() -> None:
    assert collect_all_todos(_BrokenDatabase(), "client-test") == []
