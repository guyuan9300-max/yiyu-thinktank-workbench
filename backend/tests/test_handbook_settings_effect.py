from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app  # noqa: E402


def make_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    return client


def create_entry(
    client: TestClient,
    *,
    title: str,
    source_type: str = "manual",
    tags: list[str] | None = None,
    business_category: str | None = None,
):
    payload: dict[str, object] = {
        "title": title,
        "summary": f"{title}摘要",
        "sourceType": source_type,
        "tags": tags or [],
    }
    if business_category is not None:
        payload["businessCategory"] = business_category
    return client.post("/api/v1/handbook", json=payload)


def test_handbook_defaults_reach_created_entry_and_explicit_values_win(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    ai_call_count = 0

    def fail_if_called(**_kwargs):
        nonlocal ai_call_count
        ai_call_count += 1
        raise AssertionError("primary handbook write must not invoke AI")

    client.app.state.app_state.ai.distill_growth_insight_quote = fail_if_called
    updated = client.post(
        "/api/v1/settings/handbook",
        json={
            "defaultTags": ["复盘", "方法"],
            "defaultCategory": "组织方法",
        },
    )
    assert updated.status_code == 200, updated.text

    defaulted = create_entry(client, title="默认沉淀")
    assert defaulted.status_code == 200, defaulted.text
    assert defaulted.json()["tags"] == ["复盘", "方法"]
    assert defaulted.json()["businessCategory"] == "组织方法"

    explicit = create_entry(
        client,
        title="显式沉淀",
        tags=["显式标签"],
        business_category="项目方法",
    )
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()["tags"] == ["显式标签"]
    assert explicit.json()["businessCategory"] == "项目方法"
    assert ai_call_count == 0


def test_handbook_source_switches_block_the_corresponding_write_path(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    updated = client.post(
        "/api/v1/settings/handbook",
        json={
            "allowTaskSource": False,
            "allowAnalysisSource": False,
        },
    )
    assert updated.status_code == 200, updated.text

    task_entry = create_entry(client, title="任务沉淀", source_type="task")
    analysis_entry = create_entry(client, title="分析沉淀", source_type="analysis")
    manual_entry = create_entry(client, title="手动沉淀", source_type="manual")

    assert task_entry.status_code == 403, task_entry.text
    assert analysis_entry.status_code == 403, analysis_entry.text
    assert manual_entry.status_code == 200, manual_entry.text
