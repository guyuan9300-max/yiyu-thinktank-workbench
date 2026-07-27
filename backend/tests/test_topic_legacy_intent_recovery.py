from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import AiStructuredResponse  # noqa: E402
from app.services.topic_capture import TopicSearchHit  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


class _TopicContractAi:
    def __init__(self) -> None:
        self.chat_contexts: list[str] = []
        self.task_plan_contexts: list[dict[str, object]] = []

    def reset_last_model_snapshot(self) -> None:
        return None

    def localize_topic_hit(self, **payload: str) -> dict[str, str]:
        return {"title": payload["title"], "summary": payload["summary"]}

    def build_topic_candidate_insight(self, **_: object) -> dict[str, object]:
        overview = (
            "这条甲工作区情报记录了示例仁慈基金会项目的真实外部机会，明确包含服务对象、资助窗口、"
            "申报期限、合作条件和证据来源。它不是孤立新闻，而是雷达捕获后进入候选证据池、顾问"
            "研判和行动任务的同一条数据链。当前最需要核对的是资格条件与截止日期，再决定是否进入"
            "正式申报准备，避免把外部推断误当作组织内部事实。"
        )
        editorial_note = (
            "从顾问判断看，这条机会和儿童社会情感学习方向有明确关联，但材料只证明公开资助窗口"
            "存在，尚未证明示例仁慈基金会已经满足全部资格。建议把公开原文视为事实证据，把匹配度视为"
            "待验证判断，并由负责人补充项目预算、区域限制和合作伙伴要求。完成这些核验后，系统才"
            "应把它提升为正式任务，而不是在多个项目之间混用。"
        )
        advisor_memo = "\n".join(
            [
                "情报速览：" + overview,
                "情报研判：" + editorial_note,
                "行动建议：第一步核对原文资格与期限；第二步指定负责人；第三步形成申报材料清单。",
                "证据边界：公开页面只证明资助信息存在，不证明组织已经获批，也不能混入乙工作区。",
            ]
        )
        advisor_memo += " 以上判断必须持续回链到原始证据，并保留事实、推断、待核验三者的区别。" * 5
        return {
            "overview": overview,
            "keyPoints": ["资助窗口已经公开，原文给出了明确截止日期。", "适用方向与儿童社会情感学习相关。"],
            "recommendationReasons": ["与当前雷达主题直接匹配。"],
            "practicalUses": ["核对资格后建立申报准备任务。"],
            "editorialNote": editorial_note,
            "discussionPrompts": ["资格条件中还有哪些材料需要负责人核实？"],
            "advisorMemo": advisor_memo,
            "deepAnalysis": {"advisorMemo": advisor_memo},
        }

    def _has_sufficient_cjk(self, value: str) -> bool:
        return bool(value.strip())

    def _looks_generic_topic_overview(self, _: str) -> bool:
        return False

    def _looks_stale_topic_editorial_note(self, _: str) -> bool:
        return False

    def generate_topic_candidate_chat_response(
        self,
        question: str,
        system_instruction: str,
        context_summary: str,
    ) -> AiStructuredResponse:
        assert question == "这条机会下一步应该如何核验？"
        assert "事实、推断和待核验" in system_instruction
        self.chat_contexts.append(context_summary)
        return AiStructuredResponse(
            content="先核对公开原文中的资格、截止日期和区域限制，再由负责人确认内部预算与合作条件。",
            judgment="有条件推进",
            analysis="证据存在，但资格尚待核验。",
            actions="核对原文并指定负责人",
            timeline="本周",
        )

    def build_topic_task_plan(self, **payload: object) -> dict[str, object]:
        self.task_plan_contexts.append(payload)
        return {
            "overview": "把公开情报转成一条有证据边界的核验任务。",
            "tasks": [
                {
                    "title": "核对甲工作区资助机会的资格与截止日期",
                    "desc": "回到原文核对资格、区域和期限，不把推断写成事实。",
                    "ddl": "本周",
                    "note": "来源：甲工作区公开资助页面",
                    "priority": "high",
                    "tags": ["情报核验"],
                }
            ],
        }


def _create_workspace(client: TestClient, key: str) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": f"选题隔离-{key}",
            "cloudApiUrl": f"https://topic-{key}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org_topic_{key}",
        online=False,
    )
    return sandbox_id


def _create_radar(client: TestClient, key: str) -> str:
    response = client.post(
        "/api/v1/topics/radars",
        json={
            "title": f"{key}工作区公益资助雷达",
            "prompt": f"只追踪{key}工作区的公益资助机会",
            "timeRange": "30_days",
            "preferredSources": [],
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _search_hit() -> TopicSearchHit:
    return TopicSearchHit(
        title="甲工作区儿童社会情感学习资助计划",
        summary="公开页面说明资助对象、申请期限与合作条件，TENANT_A_ONLY。",
        source="甲工作区官方资助站",
        source_url="https://tenant-a.example.test/grants/sel-2026?tracking=ignored",
        published_at="2026-07-20T09:00:00+08:00",
        provider="official_site",
        query="儿童社会情感学习 资助",
    )


def test_single_radar_capture_persists_dedupes_and_deleted_candidate_never_resurrects(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    monkeypatch.setattr(app_main, "fetch_topic_candidates_from_web", lambda *args, **kwargs: [_search_hit()])
    monkeypatch.setattr(app_main, "fetch_topic_source_excerpt", lambda _: "甲工作区原文证据：资格、期限与合作条件。")

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        ai = _TopicContractAi()
        client.app.state.app_state.ai = ai

        sandbox_a = _create_workspace(client, "甲")
        radar_a = _create_radar(client, "甲")
        radar_a_other = _create_radar(client, "甲备用")

        updated = client.put(
            f"/api/v1/topics/radars/{radar_a}",
            json={
                "title": "甲工作区公益资助雷达（已校准）",
                "prompt": "只追踪甲工作区的公益资助机会，并优先读取官方来源",
                "timeRange": "7_days",
                "preferredSources": [
                    {"url": "https://tenant-a.example.test/grants", "label": "甲工作区官方资助站"}
                ],
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["timeRange"] == "7_days"

        first = client.post(f"/api/v1/topics/radars/{radar_a}/capture")
        assert first.status_code == 200, first.text
        assert first.json()["createdCount"] == 1
        assert first.json()["skippedCount"] == 0
        candidate_id = str(first.json()["candidates"][0]["id"])

        db = client.app.state.app_state.db
        stored_radar = db.fetchone("SELECT * FROM topic_radars WHERE id = ?", (radar_a,))
        assert stored_radar is not None
        assert str(stored_radar["title"]) == "甲工作区公益资助雷达（已校准）"
        assert str(stored_radar["time_range"]) == "7_days"
        assert "tenant-a.example.test/grants" in str(stored_radar["preferred_sources_json"])
        candidate = db.fetchone("SELECT * FROM topic_candidates WHERE id = ?", (candidate_id,))
        assert candidate is not None
        assert str(candidate["radar_id"]) == radar_a
        assert str(candidate["summary"]).endswith("TENANT_A_ONLY。")
        assert str(candidate["insight_status"]) == "ready"
        assert db.fetchone("SELECT id FROM topic_candidates WHERE radar_id = ?", (radar_a_other,)) is None
        seen = db.fetchone("SELECT * FROM topic_candidate_seen WHERE radar_id = ?", (radar_a,))
        assert seen is not None
        assert str(seen["source_url_key"]) == "https://tenant-a.example.test/grants/sel-2026"

        duplicate = client.post(f"/api/v1/topics/radars/{radar_a}/capture")
        assert duplicate.status_code == 200, duplicate.text
        assert duplicate.json()["createdCount"] == 0
        assert duplicate.json()["skippedCount"] == 1
        assert db.fetchone("SELECT COUNT(*) AS n FROM topic_candidates WHERE radar_id = ?", (radar_a,))["n"] == 1

        deleted = client.delete(f"/api/v1/topics/candidates/{candidate_id}")
        assert deleted.status_code == 200, deleted.text
        assert db.fetchone("SELECT id FROM topic_candidates WHERE id = ?", (candidate_id,)) is None
        seen_after_delete = db.fetchone("SELECT * FROM topic_candidate_seen WHERE radar_id = ?", (radar_a,))
        assert seen_after_delete is not None
        assert str(seen_after_delete["deleted_at"] or "")

        recapture = client.post(f"/api/v1/topics/radars/{radar_a}/capture")
        assert recapture.status_code == 200, recapture.text
        assert recapture.json()["createdCount"] == 0
        assert recapture.json()["skippedCount"] == 1

        sandbox_b = _create_workspace(client, "乙")
        assert sandbox_b != sandbox_a
        foreign_radar = client.post(f"/api/v1/topics/radars/{radar_a}/capture")
        assert foreign_radar.status_code == 404, foreign_radar.text
        foreign_candidate = client.post(
            f"/api/v1/topics/candidates/{candidate_id}/chat",
            json={"question": "TENANT_A_ONLY 是什么？", "history": []},
        )
        assert foreign_candidate.status_code == 404, foreign_candidate.text
        assert "TENANT_A_ONLY" not in foreign_candidate.text


def test_candidate_evidence_chat_task_plan_and_batch_promotion_return_to_scoped_tasks(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    monkeypatch.setattr(app_main, "fetch_topic_candidates_from_web", lambda *args, **kwargs: [_search_hit()])
    monkeypatch.setattr(app_main, "fetch_topic_source_excerpt", lambda _: "甲工作区原文证据：资格、期限与合作条件。")

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        ai = _TopicContractAi()
        client.app.state.app_state.ai = ai
        sandbox_a = _create_workspace(client, "甲链路")
        radar_a = _create_radar(client, "甲链路")
        captured = client.post(f"/api/v1/topics/radars/{radar_a}/capture")
        assert captured.status_code == 200, captured.text
        candidate_id = str(captured.json()["candidates"][0]["id"])

        insight = client.post(f"/api/v1/topics/candidates/{candidate_id}/insights")
        assert insight.status_code == 200, insight.text
        assert insight.json()["candidateId"] == candidate_id
        assert "证据来源" in insight.json()["overview"]

        chat = client.post(
            f"/api/v1/topics/candidates/{candidate_id}/chat",
            json={
                "question": "这条机会下一步应该如何核验？",
                "history": [{"role": "user", "content": "请不要混入其他项目。", "createdAt": "2026-07-20T09:10:00+08:00"}],
            },
        )
        assert chat.status_code == 200, chat.text
        assert "资格、截止日期和区域限制" in chat.json()["answer"]
        assert len(ai.chat_contexts) == 1
        assert "TENANT_A_ONLY" in ai.chat_contexts[0]
        assert "甲工作区原文证据" in ai.chat_contexts[0]
        assert "请不要混入其他项目" in ai.chat_contexts[0]

        task_plan = client.post(f"/api/v1/topics/candidates/{candidate_id}/task-plan")
        assert task_plan.status_code == 200, task_plan.text
        assert task_plan.json()["tasks"][0]["title"] == "核对甲工作区资助机会的资格与截止日期"
        assert ai.task_plan_contexts
        assert ai.task_plan_contexts[0]["candidate_insight"]["candidateId"] == candidate_id

        # Exercise the payload emitted by both current topic UIs. The Task
        # Domain Contract must fail closed on the legacy free-text tag and
        # must not partially create a task or promote the candidate.
        ui_payload = {
            **task_plan.json()["tasks"][0],
            "listId": "list-0",
            "ownerName": "",
            "collaboratorIds": [],
            "tagIds": [],
            "tags": ["情报跟进"],
            "eventLineId": None,
            "ownerRecipient": None,
            "collaboratorRecipients": [],
            "actorId": "user_org_topic_甲链路",
            "actorName": "甲链路操作人",
            "autoShare": True,
        }
        rejected_ui_payload = client.post(
            f"/api/v1/topics/candidates/{candidate_id}/promote-tasks",
            json={"tasks": [ui_payload]},
        )
        assert rejected_ui_payload.status_code == 422, rejected_ui_payload.text
        db = client.app.state.app_state.db
        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM tasks WHERE source_type = 'topic_candidate' AND source_id = ?",
                (candidate_id,),
            )
            or 0
        ) == 0
        assert str(
            db.fetchone("SELECT status FROM topic_candidates WHERE id = ?", (candidate_id,))["status"]
        ) != "promoted"

        promoted = client.post(
            f"/api/v1/topics/candidates/{candidate_id}/promote-tasks",
            json={
                "tasks": [
                    {
                        **task_plan.json()["tasks"][0],
                        "listId": "list-0",
                        "ownerName": "",
                        "collaboratorIds": [],
                        "tagIds": [],
                        # The current Task Domain Contract only accepts stable
                        # tag ids. The topic UI still sends a legacy tag name;
                        # that separate compatibility conflict is reported as
                        # PARTIAL instead of weakening the task contract here.
                        "tags": [],
                        "eventLineId": None,
                    }
                ]
            },
        )
        assert promoted.status_code == 200, promoted.text
        assert promoted.json()["createdCount"] == 1
        task_id = str(promoted.json()["tasks"][0]["id"])

        task = db.fetchone("SELECT * FROM tasks WHERE id = ?", (task_id,))
        assert task is not None
        assert str(task["sandbox_id"]) == sandbox_a
        assert str(task["organization_id"]) == "org_topic_甲链路"
        assert str(task["source_type"]) == "topic_candidate"
        assert str(task["source_id"]) == candidate_id
        assert str(db.fetchone("SELECT status FROM topic_candidates WHERE id = ?", (candidate_id,))["status"]) == "promoted"

        sandbox_b = _create_workspace(client, "乙链路")
        assert sandbox_b != sandbox_a
        for path in (
            f"/api/v1/topics/candidates/{candidate_id}/insights",
            f"/api/v1/topics/candidates/{candidate_id}/task-plan",
        ):
            foreign = client.post(path)
            assert foreign.status_code == 404, foreign.text
            assert "TENANT_A_ONLY" not in foreign.text
        foreign_chat = client.post(
            f"/api/v1/topics/candidates/{candidate_id}/chat",
            json={"question": "这条机会下一步应该如何核验？", "history": []},
        )
        assert foreign_chat.status_code == 404, foreign_chat.text
        assert "TENANT_A_ONLY" not in foreign_chat.text
        foreign_promote = client.post(
            f"/api/v1/topics/candidates/{candidate_id}/promote-tasks",
            json={
                "tasks": [
                    {
                        "title": "不得创建的跨工作区任务",
                        "listId": "list-0",
                        "tagIds": [],
                        "tags": [],
                    }
                ]
            },
        )
        assert foreign_promote.status_code == 404, foreign_promote.text
        foreign_delete = client.delete(f"/api/v1/topics/candidates/{candidate_id}")
        assert foreign_delete.status_code == 404, foreign_delete.text
        visible_tasks = client.get("/api/v1/tasks")
        assert visible_tasks.status_code == 200, visible_tasks.text
        assert task_id not in visible_tasks.text
        assert "核对甲工作区资助机会" not in visible_tasks.text


def test_batch_promotion_freezes_workspace_before_candidate_read_and_task_write(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    monkeypatch.setattr(app_main, "fetch_topic_candidates_from_web", lambda *args, **kwargs: [_search_hit()])
    monkeypatch.setattr(app_main, "fetch_topic_source_excerpt", lambda _: "切换测试原文证据。")

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        client.app.state.app_state.ai = _TopicContractAi()
        sandbox_a = _create_workspace(client, "切换甲")
        radar_a = _create_radar(client, "切换甲")
        captured = client.post(f"/api/v1/topics/radars/{radar_a}/capture")
        assert captured.status_code == 200, captured.text
        candidate_id = str(captured.json()["candidates"][0]["id"])

        sandbox_b = _create_workspace(client, "切换乙")
        assert sandbox_b != sandbox_a
        activated = client.post(f"/api/v1/workspaces/{sandbox_a}/activate")
        assert activated.status_code == 200, activated.text

        real_get_active_sandbox_id = app_main.get_active_sandbox_id
        calls = 0

        def switching_active_sandbox_id(db):
            nonlocal calls
            calls += 1
            # Simulate the renderer changing the process-global active
            # workspace after this request has begun.
            return sandbox_a if calls == 1 else sandbox_b

        monkeypatch.setattr(app_main, "get_active_sandbox_id", switching_active_sandbox_id)
        promoted = client.post(
            f"/api/v1/topics/candidates/{candidate_id}/promote-tasks",
            json={
                "tasks": [
                    {
                        "title": "切换期间仍应写回甲工作区",
                        "listId": "list-0",
                        "tagIds": [],
                        "tags": [],
                    }
                ]
            },
        )
        monkeypatch.setattr(app_main, "get_active_sandbox_id", real_get_active_sandbox_id)

        assert promoted.status_code == 200, promoted.text
        task_id = str(promoted.json()["tasks"][0]["id"])
        task = client.app.state.app_state.db.fetchone(
            "SELECT sandbox_id, organization_id, source_id FROM tasks WHERE id = ?",
            (task_id,),
        )
        assert task is not None
        assert str(task["sandbox_id"]) == sandbox_a
        assert str(task["organization_id"]) == "org_topic_切换甲"
        assert str(task["source_id"]) == candidate_id
