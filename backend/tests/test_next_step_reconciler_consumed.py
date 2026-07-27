from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.meeting_action_extractor import make_fingerprint
from app.services.next_step_reconciler import reconcile


def _candidate(text: str) -> dict[str, str]:
    actor = "顾源源"
    return {
        "fingerprint": make_fingerprint(actor, text),
        "kind": "meeting",
        "actor": actor,
        "text": text,
        "dueDate": "",
        "severity": "medium",
        "rawId": "",
    }


def _make_api_client(tmp_path: Path) -> tuple[TestClient, str]:
    api = TestClient(create_app(tmp_path / "data"))
    api.__enter__()
    response = api.post(
        "/api/v1/clients",
        json={
            "name": "下一步失败边界客户",
            "alias": "失败边界",
            "domain": "测试",
            "type": "内部陪伴",
            "intro": "验证下一步接口不会伪造成功",
            "stage": "推进中",
        },
    )
    assert response.status_code == 200, response.text
    return api, str(response.json()["id"])


def test_consuming_representative_suppresses_all_semantic_rewrites() -> None:
    short = _candidate("转写：会议决定：本周完成用户访谈方案")
    detailed = _candidate("补充材料：会议原文 会议决定：本周完成用户访谈方案")

    result = reconcile(
        [short, detailed],
        existing_task_titles=[],
        client_name="测试客户",
        consumed_fingerprints=[detailed["fingerprint"]],
    )

    assert result["candidate_next_steps"] == []
    assert result["consumed_filtered_count"] == 1


def test_consuming_non_representative_still_suppresses_semantic_group() -> None:
    short = _candidate("转写：会议决定：本周完成用户访谈方案")
    detailed = _candidate("补充材料：会议原文 会议决定：本周完成用户访谈方案")

    result = reconcile(
        [short, detailed],
        existing_task_titles=[],
        client_name="测试客户",
        consumed_fingerprints=[short["fingerprint"]],
    )

    assert result["candidate_next_steps"] == []
    assert result["consumed_filtered_count"] == 1


def test_consumed_group_does_not_hide_unrelated_action() -> None:
    dismissed = _candidate("会议决定：本周完成用户访谈方案")
    unrelated = _candidate("顾源源完成季度传播复盘报告")

    result = reconcile(
        [dismissed, unrelated],
        existing_task_titles=[],
        client_name="测试客户",
        consumed_fingerprints=[dismissed["fingerprint"]],
    )

    assert [item["fingerprint"] for item in result["candidate_next_steps"]] == [
        unrelated["fingerprint"]
    ]


def test_next_steps_reports_source_failure_instead_of_partial_success(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from app.services import todo_aggregator

    api, client_id = _make_api_client(tmp_path)
    try:
        def _fail(*_args, **_kwargs):
            raise RuntimeError("synthetic aggregate failure")

        monkeypatch.setattr(todo_aggregator, "collect_all_todos", _fail)
        response = api.get(f"/api/v1/clients/{client_id}/next-steps")

        assert response.status_code == 503
        assert response.json()["detail"] == "下一步事项读取不完整，请稍后重试"
    finally:
        api.__exit__(None, None, None)


def test_next_steps_reports_reconciliation_failure_instead_of_raw_union(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from app.services import next_step_reconciler

    api, client_id = _make_api_client(tmp_path)
    try:
        def _fail(*_args, **_kwargs):
            raise RuntimeError("synthetic reconciliation failure")

        monkeypatch.setattr(next_step_reconciler, "reconcile", _fail)
        response = api.get(f"/api/v1/clients/{client_id}/next-steps")

        assert response.status_code == 503
        assert response.json()["detail"] == "下一步事项对账失败，请稍后重试"
    finally:
        api.__exit__(None, None, None)


def test_next_step_background_never_falls_back_to_cloud(
    tmp_path: Path,
) -> None:
    import inspect

    api, client_id = _make_api_client(tmp_path)
    try:
        create_source = inspect.getsource(create_app)
        local_reader = create_source.split(
            "def _fetch_narrative_next_steps_text",
            1,
        )[1].split("def _find_chunk_for_next_step", 1)[0]
        assert "cloud_request(" not in local_reader
        assert "load_authorized_narrative_mirror(" in local_reader

        response = api.post(
            f"/api/v1/clients/{client_id}/next-steps-background",
            json={
                "fingerprint": "local-background-test",
                "kind": "meeting_action",
                "actor": "顾源源",
                "text": "完成用户访谈方案",
            },
        )

        assert response.status_code == 200, response.text
    finally:
        api.__exit__(None, None, None)
