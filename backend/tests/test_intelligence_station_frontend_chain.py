from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.intelligence_ai_runner import IntelligenceAiCallResult  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


def _create_workspace(client: TestClient, key: str, *, primary_role: str = "employee") -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": f"情报站链路-{key}",
            "cloudApiUrl": f"https://intelligence-{key}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org_intelligence_{key}",
        primary_role=primary_role,
        online=False,
    )
    return sandbox_id


def _insert_fixture(db, *, sandbox_id: str) -> tuple[str, str, str]:
    timestamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    client_id = "client_intelligence_chain"
    module_id = "module_intelligence_chain"
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, color,
            created_at, updated_at
        )
        VALUES(?, ?, '真实客户甲', '客户甲', '公益资助', 'foundation',
               '关注儿童社会情感学习', 'active', '#4763E4', ?, ?)
        """,
        (client_id, sandbox_id, timestamp, timestamp),
    )
    db.execute(
        """
        INSERT INTO project_modules(
            id, client_id, name, alias, goal, description, owner_name,
            created_at, updated_at
        )
        VALUES(?, ?, '教师赋能项目', '教师赋能', '形成教师培训闭环',
               '核验资助机会并准备申报', '项目负责人', ?, ?)
        """,
        (module_id, client_id, timestamp, timestamp),
    )
    db.execute(
        """
        INSERT INTO intelligence_search_intents(
            id, scope_type, scope_id, client_id, project_module_id, content_kind,
            query, reason, priority, status, input_hash, expires_at,
            generator_version, created_at, updated_at
        )
        VALUES(
            'intent_module_chain', 'project_module', ?, ?, ?,
            'timely_intelligence', '教师赋能 公益资助 2026',
            '当前项目需要公开资助信息', 90, 'ready', 'fixture-hash',
            '2099-01-01T00:00:00Z', 'test-v1', ?, ?
        )
        """,
        (module_id, client_id, module_id, timestamp, timestamp),
    )
    db.execute(
        """
        INSERT INTO intelligence_source_configs(
            id, scope_type, scope_id, client_id, project_module_id,
            source_type, source_name, source_url_template, content_kinds_json,
            enabled, last_status, next_due_at, created_at, updated_at
        )
        VALUES(
            'source_module_chain', 'project_module', ?, ?, ?,
            'grant', '真实资助官网', 'https://grant.example.test/search',
            '["timely_intelligence"]', 1, 'success',
            '2099-01-01T00:00:00Z', ?, ?
        )
        """,
        (module_id, client_id, module_id, timestamp, timestamp),
    )
    db.execute(
        """
        INSERT INTO intelligence_fetch_jobs(
            id, scope_type, scope_id, client_id, project_module_id,
            content_kind, trigger_source, provider, source_config_id, query,
            status, raw_count, deduped_count, candidate_count, created_at
        )
        VALUES(
            'fetch_module_chain', 'project_module', ?, ?, ?,
            'timely_intelligence', 'manual', 'test-provider',
            'source_module_chain', '教师赋能 公益资助 2026',
            'success', 2, 2, 1, ?
        )
        """,
        (module_id, client_id, module_id, timestamp),
    )
    db.execute(
        """
        INSERT INTO intelligence_candidate_items(
            id, scope_type, scope_id, client_id, project_module_id,
            content_kind, intent_id, source_config_id, fetch_job_id,
            title, url, normalized_url, snippet, source, captured_at,
            dedupe_key, confidence_score, classification_status,
            promotion_reason, created_at, updated_at
        )
        VALUES(
            'candidate_module_chain', 'project_module', ?, ?, ?,
            'timely_intelligence', 'intent_module_chain', 'source_module_chain',
            'fetch_module_chain', '教师赋能资助窗口',
            'https://grant.example.test/item/1',
            'https://grant.example.test/item/1',
            '公开页面给出资格与截止日期', '真实资助官网', ?,
            'candidate-module-chain', 0.92, 'promoted',
            '与当前项目目标直接相关', ?, ?
        )
        """,
        (module_id, client_id, module_id, timestamp, timestamp, timestamp),
    )

    for item_id, scope_type, scope_id, project_module_id, suffix in (
        ("intel_client_dismiss", "client", client_id, None, "客户层"),
        ("intel_module_follow", "project_module", module_id, module_id, "项目层关注"),
        ("intel_module_task", "project_module", module_id, module_id, "项目层转任务"),
    ):
        db.execute(
            """
            INSERT INTO intelligence_items(
                id, content_kind, scope_type, scope_id, client_id,
                project_module_id, title, summary, key_points_json, analysis,
                impact, intelligence_type, timeliness_label, relevance_reason,
                suggested_action, followup_questions_json, tags_json, source,
                source_url, published_at, captured_at, verification_status,
                verification_reason, user_status, user_feedback_json,
                created_at, updated_at
            )
            VALUES(
                ?, 'timely_intelligence', ?, ?, ?, ?,
                ?, '公开页面说明资助资格、期限和合作条件。',
                '["核对资格","确认截止日期"]',
                '这是一条外部公开事实，内部匹配度仍需负责人核验。',
                '可能影响教师赋能项目的资金与排期。',
                '资助机会', '本周截止',
                '与当前客户和项目方向直接相关。',
                '本周内核对资格并形成申报决定。',
                '["资格限制是什么？","需要哪些材料？"]',
                '["情报核验","公益资助"]', '真实资助官网',
                'https://grant.example.test/item/1',
                '2026-07-23T10:00:00Z', ?,
                'verified', '公开原文已核验', 'active', '{}', ?, ?
            )
            """,
            (
                item_id,
                scope_type,
                scope_id,
                client_id,
                project_module_id,
                f"{suffix}真实资助机会",
                timestamp,
                timestamp,
                timestamp,
            ),
        )
    return client_id, module_id, timestamp


def test_intelligence_station_real_frontend_chain_is_scoped_durable_and_idempotent(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    data_dir = tmp_path / "data"
    sandbox_id = ""
    client_id = ""
    module_id = ""
    fixture_timestamp = ""

    with TestClient(create_app(data_dir), raise_server_exceptions=False) as client:
        sandbox_id = _create_workspace(client, "甲")
        db = client.app.state.app_state.db
        client_id, module_id, fixture_timestamp = _insert_fixture(db, sandbox_id=sandbox_id)

        objects_response = client.get("/api/v1/intelligence/work-objects")
        assert objects_response.status_code == 200, objects_response.text
        objects = objects_response.json()
        client_object = next(item for item in objects if item["type"] == "client" and item["id"] == client_id)
        module_object = next(item for item in objects if item["type"] == "project_module" and item["id"] == module_id)
        assert client_object["clientId"] == client_id
        assert module_object["clientId"] == client_id
        assert module_object["projectModuleId"] == module_id
        assert module_object["searchIntentStatus"] == "ready"
        assert module_object["sourceCoverageStatus"] == "ready"
        assert module_object["candidateRefreshStatus"] == "ready"
        assert module_object["candidateCounts"] == {"promoted": 1}
        assert module_object["lastCandidateFetchAt"] == fixture_timestamp

        focus_response = client.put(
            "/api/v1/intelligence/focus-directives",
            json={
                "scopeType": "project_module",
                "scopeId": module_id,
                "profileCompletionFocus": [],
                "timelyIntelligenceFocus": ["资助窗口", "教师赋能"],
                "exclude": ["无来源转载"],
            },
        )
        assert focus_response.status_code == 200, focus_response.text
        assert focus_response.json()["timelyIntelligenceFocus"] == ["资助窗口", "教师赋能"]

        cycle_response = client.put(
            "/api/v1/intelligence/refresh-cycle-settings",
            json={"timelyIntelligenceHours": 12},
        )
        assert cycle_response.status_code == 200, cycle_response.text
        assert cycle_response.json()["timelyIntelligenceHours"] == 12

        module_items_response = client.get(
            "/api/v1/intelligence/items",
            params={
                "contentKind": "timely_intelligence",
                "workObjectType": "project_module",
                "workObjectId": module_id,
            },
        )
        assert module_items_response.status_code == 200, module_items_response.text
        assert {item["id"] for item in module_items_response.json()["items"]} == {
            "intel_module_follow",
            "intel_module_task",
        }
        assert module_items_response.json()["stats"] == {
            "todayNew": 2,
            "pending": 2,
            "following": 0,
            "converted": 0,
        }

        dismiss_response = client.post(
            "/api/v1/intelligence/items/intel_client_dismiss/dismiss",
            json={
                "reasonCode": "irrelevant",
                "reasonCodes": ["irrelevant", "outdated", "irrelevant"],
                "note": "对象不匹配且已过截止期",
            },
        )
        assert dismiss_response.status_code == 200, dismiss_response.text
        assert dismiss_response.json()["userStatus"] == "dismissed"
        dismiss_receipt = json.loads(db.fetchone(
            "SELECT user_feedback_json FROM intelligence_items WHERE id='intel_client_dismiss'"
        )["user_feedback_json"])
        assert dismiss_receipt["reasonCodes"] == ["irrelevant", "outdated"]

        follow_response = client.post(
            "/api/v1/intelligence/items/intel_module_follow/follow",
            json={"followMode": "same_work_object", "note": "继续观察同项目后续公告"},
        )
        assert follow_response.status_code == 200, follow_response.text
        assert follow_response.json()["userStatus"] == "following"
        following_items = client.get(
            "/api/v1/intelligence/items",
            params={
                "contentKind": "timely_intelligence",
                "workObjectType": "project_module",
                "workObjectId": module_id,
                "userStatus": "following",
            },
        )
        assert [item["id"] for item in following_items.json()["items"]] == [
            "intel_module_follow"
        ]
        restored = client.post(
            "/api/v1/intelligence/items/intel_module_follow/restore"
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["userStatus"] == "active"
        restore_receipt = json.loads(db.fetchone(
            "SELECT user_feedback_json FROM intelligence_items WHERE id='intel_module_follow'"
        )["user_feedback_json"])
        assert restore_receipt["previousStatus"] == "following"
        assert restore_receipt["previousFeedback"]["followMode"] == "same_work_object"
        restored_again = client.post(
            "/api/v1/intelligence/items/intel_module_follow/restore"
        )
        assert restored_again.status_code == 200
        assert restored_again.json()["updatedAt"] == restored.json()["updatedAt"]
        refollow = client.post(
            "/api/v1/intelligence/items/intel_module_follow/follow",
            json={"followMode": "same_work_object", "note": "恢复测试后继续关注"},
        )
        assert refollow.status_code == 200

        task_payload = {
            "title": "核验教师赋能资助资格",
            "desc": "回到公开原文核对申报主体、地域、预算、截止日期和合作条件，并形成是否申报的书面结论。",
            "priority": "high",
            "listId": "list-0",
            "ddl": "本周",
            "ownerName": "当前用户",
            "collaboratorIds": [],
            "tags": ["情报跟进"],
            "note": "来源：https://grant.example.test/item/1",
        }
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(
                lambda _: client.post(
                    "/api/v1/intelligence/items/intel_module_task/tasks",
                    json=task_payload,
                ),
                range(2),
            ))
        assert all(response.status_code == 200 for response in responses), [response.text for response in responses]
        task_ids = {response.json()["task"]["id"] for response in responses}
        assert len(task_ids) == 1
        assert all(response.json()["task"]["status"] == "todo" for response in responses)
        assert all(response.json()["task"]["viewerSurfaces"]["taskList"] is True for response in responses)
        assert db.fetchone(
            """
            SELECT COUNT(*) AS count
            FROM tasks
            WHERE source_type='intelligence_item'
              AND source_id='intel_module_task'
              AND sandbox_id=?
            """,
            (sandbox_id,),
        )["count"] == 1
        stats_after_actions = client.get(
            "/api/v1/intelligence/items",
            params={
                "contentKind": "timely_intelligence",
                "workObjectType": "project_module",
                "workObjectId": module_id,
            },
        ).json()["stats"]
        assert stats_after_actions == {
            "todayNew": 2,
            "pending": 0,
            "following": 1,
            "converted": 1,
        }

        other_sandbox_id = _create_workspace(client, "乙")
        assert other_sandbox_id != sandbox_id
        assert client.get("/api/v1/intelligence/work-objects").json() == []
        cross_scope_mutation = client.post(
            "/api/v1/intelligence/items/intel_module_follow/follow",
            json={"followMode": "same_theme"},
        )
        assert cross_scope_mutation.status_code == 404

        switch_back = client.post(f"/api/v1/workspaces/{sandbox_id}/activate")
        assert switch_back.status_code == 200, switch_back.text

    with TestClient(create_app(data_dir), raise_server_exceptions=False) as restarted:
        workspaces = restarted.get("/api/v1/workspaces")
        assert workspaces.status_code == 200, workspaces.text
        if workspaces.json()["activeSandboxId"] != sandbox_id:
            activate = restarted.post(f"/api/v1/workspaces/{sandbox_id}/activate")
            assert activate.status_code == 200, activate.text
        persisted_focus = restarted.get("/api/v1/intelligence/focus-directives")
        persisted_cycle = restarted.get("/api/v1/intelligence/refresh-cycle-settings")
        persisted_items = restarted.get(
            "/api/v1/intelligence/items",
            params={
                "contentKind": "timely_intelligence",
                "workObjectType": "project_module",
                "workObjectId": module_id,
                "userStatus": "following",
            },
        )
        assert persisted_focus.status_code == 200, persisted_focus.text
        assert any(item["scopeId"] == module_id for item in persisted_focus.json())
        assert persisted_cycle.json()["timelyIntelligenceHours"] == 12
        assert [item["id"] for item in persisted_items.json()["items"]] == ["intel_module_follow"]


def test_intelligence_station_ai_draft_and_followup_use_the_real_item_and_history(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    observed_json_prompts: list[str] = []
    observed_chat_prompts: list[str] = []

    def _draft_result(_ai, **kwargs):
        observed_json_prompts.append(str(kwargs["prompt"]))
        return IntelligenceAiCallResult(
            ok=True,
            payload={
                "title": "核验教师赋能资助资格",
                "desc": (
                    "背景：公开资助窗口已发布。\n"
                    "目标：确认当前项目是否符合申报条件。\n"
                    "需要完成：核对主体、地域、预算、截止日期和合作条件。\n"
                    "验收标准：形成带原文引用的申报或放弃结论。\n"
                    "待核验：内部预算与合作方承诺。"
                ),
                "priority": "high",
                "ddl": "本周",
                "tags": ["情报跟进", "资助机会"],
                "note": "只把公开原文当作外部事实。",
                "ownerRoleHint": "项目负责人",
                "collaboratorRoleHints": ["财务负责人"],
            },
        )

    def _chat_result(_ai, **kwargs):
        observed_chat_prompts.append(str(kwargs["prompt"]))
        return IntelligenceAiCallResult(
            ok=True,
            text=(
                "公开原文能够证明资助窗口、截止日期和基本资格存在，但不能证明当前项目已经符合全部条件。"
                "上一轮提到的预算约束仍需内部负责人核验，尤其是配套资金和合作方承诺。"
                "下一步应由项目负责人逐项对照原文资格，并把不确定项记录成待核验清单后再决定是否申报。"
            ),
        )

    monkeypatch.setattr(app_main, "generate_intelligence_json", _draft_result)
    monkeypatch.setattr(app_main, "generate_intelligence_text", _chat_result)

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id = _create_workspace(client, "AI")
        _insert_fixture(client.app.state.app_state.db, sandbox_id=sandbox_id)

        draft_response = client.post(
            "/api/v1/intelligence/items/intel_module_task/task-draft"
        )
        assert draft_response.status_code == 200, draft_response.text
        draft = draft_response.json()["draft"]
        assert draft["title"] == "核验教师赋能资助资格"
        assert draft["ownerRoleHint"] == "项目负责人"
        assert draft["collaboratorRoleHints"] == ["财务负责人"]
        assert "https://grant.example.test/item/1" in draft["note"]
        assert observed_json_prompts
        assert "项目层转任务真实资助机会" in observed_json_prompts[0]
        assert "当前对象" not in observed_json_prompts[0]

        chat_response = client.post(
            "/api/v1/intelligence/items/intel_module_task/chat",
            json={
                "question": "那预算约束会怎样影响是否申报？",
                "history": [
                    {
                        "role": "user",
                        "content": "这条机会是否值得跟进？",
                        "createdAt": "2026-07-24T01:01:00Z",
                    },
                    {
                        "role": "assistant",
                        "content": "值得先核验，但不能把公开窗口等同于已经符合资格。",
                        "createdAt": "2026-07-24T01:02:00Z",
                    },
                ],
            },
        )
        assert chat_response.status_code == 200, chat_response.text
        assert "预算约束" in chat_response.json()["answer"]
        assert observed_chat_prompts
        prompt = observed_chat_prompts[0]
        assert "项目层转任务真实资助机会" in prompt
        assert "这条机会是否值得跟进？" in prompt
        assert "不能把公开窗口等同于已经符合资格" in prompt
        assert "那预算约束会怎样影响是否申报？" in prompt

        monkeypatch.setattr(
            app_main,
            "generate_intelligence_text",
            lambda *_args, **_kwargs: IntelligenceAiCallResult(
                ok=False,
                error="provider_timeout",
            ),
        )
        failed_chat = client.post(
            "/api/v1/intelligence/items/intel_module_task/chat",
            json={"question": "请继续回答", "history": []},
        )
        assert failed_chat.status_code == 503
        assert "provider_timeout" in failed_chat.text


def test_current_intelligence_task_rules_gate_unverified_items_and_apply_owner_prefill(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    draft_calls: list[str] = []

    def _draft_result(_ai, **kwargs):
        draft_calls.append(str(kwargs["prompt"]))
        return IntelligenceAiCallResult(
            ok=True,
            payload={
                "title": "核验教师赋能资助资格",
                "desc": (
                    "背景：公开资助窗口已发布。\n"
                    "目标：确认当前项目是否符合申报条件。\n"
                    "需要完成：核对主体、地域、预算、截止日期和合作条件。\n"
                    "验收标准：形成带原文引用的申报或放弃结论。\n"
                    "待核验：内部预算与合作方承诺。"
                ),
                "priority": "high",
                "ddl": "本周",
                "tags": ["情报跟进"],
                "note": "保留公开原文链接。",
                "ownerRoleHint": "项目负责人",
                "collaboratorRoleHints": [],
            },
        )

    monkeypatch.setattr(app_main, "generate_intelligence_json", _draft_result)

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id = _create_workspace(client, "规则", primary_role="admin")
        db = client.app.state.app_state.db
        _insert_fixture(db, sandbox_id=sandbox_id)
        expected_user_id = "user_org_intelligence_规则"

        self_settings = client.post(
            "/api/v1/settings/topics",
            json={
                "requireInsightBeforeActions": True,
                "defaultTaskOwnerMode": "self",
            },
        )
        assert self_settings.status_code == 200, self_settings.text
        self_draft = client.post(
            "/api/v1/intelligence/items/intel_module_task/task-draft"
        )
        assert self_draft.status_code == 200, self_draft.text
        assert self_draft.json()["draft"]["ownerId"] == expected_user_id
        assert self_draft.json()["draft"]["ownerName"] == f"用户 {expected_user_id}"

        empty_settings = client.post(
            "/api/v1/settings/topics",
            json={"defaultTaskOwnerMode": "empty"},
        )
        assert empty_settings.status_code == 200, empty_settings.text
        empty_draft = client.post(
            "/api/v1/intelligence/items/intel_module_task/task-draft"
        )
        assert empty_draft.status_code == 200, empty_draft.text
        assert empty_draft.json()["draft"]["ownerId"] is None
        assert empty_draft.json()["draft"]["ownerName"] == ""

        db.execute(
            """
            UPDATE intelligence_items
               SET verification_status = 'pending',
                   verification_reason = '等待第二来源'
             WHERE id = 'intel_module_task'
            """
        )
        calls_before_gate = len(draft_calls)
        blocked_draft = client.post(
            "/api/v1/intelligence/items/intel_module_task/task-draft"
        )
        assert blocked_draft.status_code == 409, blocked_draft.text
        assert "尚未完成来源核验" in blocked_draft.text
        assert len(draft_calls) == calls_before_gate

        task_payload = {
            "title": "核验教师赋能资助资格",
            "desc": "核对申报主体、地域、预算、截止日期和合作条件。",
            "priority": "high",
            "listId": "list-0",
            "ddl": "本周",
            "ownerId": expected_user_id,
            "ownerName": f"用户 {expected_user_id}",
            "collaboratorIds": [],
            "tags": ["情报跟进"],
            "note": "来源：https://grant.example.test/item/1",
        }
        blocked_create = client.post(
            "/api/v1/intelligence/items/intel_module_task/tasks",
            json=task_payload,
        )
        assert blocked_create.status_code == 409, blocked_create.text
        assert db.fetchone(
            "SELECT COUNT(*) AS count FROM tasks WHERE source_type='intelligence_item' AND source_id='intel_module_task'"
        )["count"] == 0

        gate_off = client.post(
            "/api/v1/settings/topics",
            json={"requireInsightBeforeActions": False},
        )
        assert gate_off.status_code == 200, gate_off.text
        allowed_create = client.post(
            "/api/v1/intelligence/items/intel_module_task/tasks",
            json=task_payload,
        )
        assert allowed_create.status_code == 200, allowed_create.text
        assert allowed_create.json()["task"]["ownerId"] == expected_user_id
        assert allowed_create.json()["task"]["status"] == "todo"
        assert allowed_create.json()["task"]["viewerSurfaces"]["taskList"] is True

        deleted = client.delete(
            f"/api/v1/tasks/{allowed_create.json()['task']['id']}"
        )
        assert deleted.status_code == 200, deleted.text
        assert db.fetchone(
            "SELECT converted_task_id FROM intelligence_items WHERE id='intel_module_task'"
        )["converted_task_id"] is None
        assert db.fetchone(
            "SELECT COUNT(*) AS count FROM tasks WHERE source_type='intelligence_item' AND source_id='intel_module_task'"
        )["count"] == 0


def test_intelligence_task_draft_deterministic_mock_is_explicit_and_default_fail_closed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id = _create_workspace(client, "确定性草稿", primary_role="admin")
        _insert_fixture(client.app.state.app_state.db, sandbox_id=sandbox_id)

        default_response = client.post(
            "/api/v1/intelligence/items/intel_module_task/task-draft"
        )
        assert default_response.status_code == 503, default_response.text
        assert "AI 暂未生成稳定任务草稿" in default_response.text

        monkeypatch.setenv("YIYU_DETERMINISTIC_MOCK_INTELLIGENCE_TASK_DRAFT", "1")
        deterministic_response = client.post(
            "/api/v1/intelligence/items/intel_module_task/task-draft"
        )
        assert deterministic_response.status_code == 200, deterministic_response.text
        draft = deterministic_response.json()["draft"]
        assert draft["title"].startswith("核验并跟进：")
        assert "只验证数据库承接能力" in draft["desc"]
        assert "不代表真实模型输出" in draft["note"]
        assert draft["ownerId"] == "user_org_intelligence_确定性草稿"
        assert draft["ownerName"] == "用户 user_org_intelligence_确定性草稿"
