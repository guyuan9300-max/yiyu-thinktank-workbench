from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi import HTTPException
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.evidence_identity_resolver import EvidenceIdentity  # noqa: E402
from app.services.knowledge_v2 import CitationMatch, RetrievalBundle  # noqa: E402
from app.services.organization_dna_v2 import build_organization_dna_tool_context  # noqa: E402
from app.services.sandbox_registry import (  # noqa: E402
    activate_sandbox,
    ensure_organization_sandbox_for_session,
    get_active_sandbox_id,
    set_sandbox_setting,
)
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


BASE_URL = "https://cloud.example.test"
NOW = "2026-07-20T00:00:00Z"


def _activate_org(client: TestClient, organization_id: str, person_name: str) -> str:
    state = client.app.state.app_state
    workspace = ensure_organization_sandbox_for_session(
        state.db,
        organization_id=organization_id,
        organization_name=f"测试组织 {organization_id}",
        cloud_api_url=BASE_URL,
        cloud_instance_id=f"cloud_{organization_id}",
        defer_local_draft_migration=True,
    )
    bind_verified_organization_identity(
        client,
        workspace.id,
        organization_id=organization_id,
        organization_name=f"测试组织 {organization_id}",
        cloud_instance_id=f"cloud_{organization_id}",
        user_id=f"user_{organization_id}",
        full_name=person_name,
        primary_role="admin",
        online=False,
    )
    activate_sandbox(state.db, workspace.id)
    return workspace.id


def _seed_dna(client: TestClient, sandbox_id: str, organization_id: str, person_name: str) -> None:
    state = client.app.state.app_state
    contents = {
        "stable_dna": f"{person_name}是益语智库的发起人。{organization_id}稳定暗号。",
        "evolving_dna": f"2026年第三季度重点：{organization_id}季度主线。",
        "gap_dna": f"当前仍待补齐：{organization_id}缺口暗号。",
        "risk_dna": f"风险边界：{organization_id}风险暗号不得外泄。",
    }
    for module_kind, content in contents.items():
        state.db.execute(
            """
            INSERT INTO organization_dna_v2_items(
                id, sandbox_id, organization_id, module_kind, title,
                content_markdown, summary, status, evidence_level,
                source_type, source_id, source_label, observed_at,
                source_created_at, last_seen_at, valid_until,
                confidence_score, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 'confirmed', 'internal',
                     'consumer_contract_test', ?, '功能消费者合同测试', ?, ?, ?,
                     '2027-07-20T00:00:00Z', 95, ?, ?)
            """,
            (
                f"dna_{organization_id}_{module_kind}",
                sandbox_id,
                organization_id,
                module_kind,
                f"{organization_id} {module_kind}",
                content,
                content,
                f"source_{organization_id}_{module_kind}",
                NOW,
                NOW,
                NOW,
                NOW,
                NOW,
            ),
        )


def _seed_client(client: TestClient, sandbox_id: str, organization_id: str) -> str:
    client_id = f"client_{organization_id}"
    client.app.state.app_state.db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, color,
            created_at, updated_at
        ) VALUES(?, ?, ?, '', '', 'foundation', '', '', '#5B7BFE', ?, ?)
        """,
        (client_id, sandbox_id, f"{organization_id}客户", NOW, NOW),
    )
    return client_id


def _identity_bundle(organization_id: str, organization_person: str) -> RetrievalBundle:
    citations: list[CitationMatch] = []
    for index in range(4):
        citations.append(
            CitationMatch(
                knowledge_document_id=f"noise_{organization_id}_{index}",
                chunk_id=f"noise_chunk_{index}",
                title=f"组织顾问噪声{index + 1}",
                excerpt=f"{organization_person}参与过项目访谈，是外部顾问。",
                score=10.0 - index * 0.1,
                coverage=0.9,
                section_label="访谈参与人",
                source_stage="raw_chunk",
                drillthrough_used=True,
                matched_terms=[organization_person],
                path=f"/{organization_id}/noise-{index}.md",
            )
        )
    for index in range(3):
        citations.append(
            CitationMatch(
                knowledge_document_id=f"fact_{organization_id}_{index}",
                chunk_id=f"fact_chunk_{index}",
                title=f"客户创始人权威资料{index + 1}",
                excerpt="原始机构资料明确记载：李真是示例仁慈公益基金会创始人。",
                score=5.0 - index * 0.1,
                coverage=0.9,
                section_label="机构沿革",
                source_stage="raw_chunk",
                drillthrough_used=True,
                matched_terms=["创始人"],
                path=f"/{organization_id}/fact-{index}.md",
            )
        )
    return RetrievalBundle(
        citations=citations,
        coverage=0.9,
        retrieval_summary={
            "masterHitCount": 0,
            "surrogateHitCount": 0,
            "rawChunkHitCount": len(citations),
            "drillthroughUsed": True,
            "categoryCoverage": ["组织与战略"],
            "preferredCategories": ["组织与战略"],
        },
        context_text="",
        matched_terms=["创始人"],
    )


def _install_fake_retrieval_identity_authority(monkeypatch) -> None:
    """Give synthetic citations the complete identity chain required at publish.

    These consumer tests replace retrieval itself and have no physical document
    rows. Evidence-authority integration is covered separately; keeping the
    server resolver stub explicit prevents the organization-scope fixture from
    weakening the production identity gate.
    """

    def resolve(*args, client_id: str, chunk_id: str | None, **kwargs):
        anchor = str(chunk_id or "")
        prefix = f"{client_id}_{anchor}"
        return EvidenceIdentity(
            document_id=f"document_{prefix}",
            knowledge_document_id=f"knowledge_{prefix}",
            v2_document_id=f"v2_{prefix}",
            chunk_id=anchor,
        )

    monkeypatch.setattr(app_main, "resolve_active_evidence_identity", resolve)


def _create_review_task(client: TestClient, organization_id: str) -> str:
    state = client.app.state.app_state
    lists_payload = client.get("/api/v1/tasks").json()
    if not lists_payload["lists"]:
        sandbox_id = get_active_sandbox_id(state.db)
        state.db.execute(
            """
            INSERT INTO task_lists(
                id, sandbox_id, organization_id, name, color,
                sort_order, is_default, scope
            ) VALUES(?, ?, ?, '组织收集箱', '#5B7BFE', 0, 1, 'org')
            """,
            (f"list_{organization_id}", sandbox_id, organization_id),
        )
        lists_payload = client.get("/api/v1/tasks").json()
    list_id = lists_payload["lists"][0]["id"]
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": f"推进 {organization_id} 本周重点",
            "desc": "把本周行动与组织季度重点逐项对照。",
            "priority": "high",
            "listId": list_id,
            "dueDate": "2026-07-19",
            "ddl": "2026-07-19",
            "scopeMode": "COLLAB_SHARED",
            "ownerId": f"user_{organization_id}",
            "ownerName": f"负责人 {organization_id}",
        },
    )
    assert response.status_code == 200, response.text
    task_id = str(response.json()["id"])
    submitted_review = client.post(
        "/api/v1/reviews/weekly",
        json={
            "weekLabel": "2026-W29",
            "taskEntries": [
                {
                    "taskId": task_id,
                    "contentDomain": "work",
                    "note": "本周完成第一轮方案收束，下一步需要对照季度重点确认价值。",
                    "structuredNote": {
                        "progress": "完成第一轮方案收束",
                        "successReason": "目标更清楚",
                        "nextAction": "按季度重点复核下一步",
                    },
                }
            ],
        },
    )
    assert submitted_review.status_code == 200, submitted_review.text
    return task_id


class _NoStartThread:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def start(self) -> None:
        return None


def test_v2_tool_context_enforces_purpose_slices_and_hard_expiry(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        state = client.app.state.app_state
        sandbox_id = _activate_org(client, "org_expiry", "有效成员")
        _seed_dna(client, sandbox_id, "org_expiry", "有效成员")
        for module_kind in ("stable_dna", "evolving_dna", "gap_dna", "risk_dna"):
            state.db.execute(
                """
                INSERT INTO organization_dna_v2_items(
                    id, sandbox_id, organization_id, module_kind, title,
                    content_markdown, summary, status, evidence_level,
                    source_type, source_id, source_label, observed_at,
                    source_created_at, last_seen_at, valid_until,
                    confidence_score, created_at, updated_at
                ) VALUES(?, ?, 'org_expiry', ?, ?, ?, ?, 'confirmed', 'internal',
                         'expiry_contract_test', ?, '有效期反向合同测试', ?, ?, ?,
                         ?, 99, ?, ?)
                """,
                (
                    f"expired_{module_kind}",
                    sandbox_id,
                    module_kind,
                    f"过期 {module_kind}",
                    f"绝不能供给消费者的过期暗号-{module_kind}",
                    f"绝不能供给消费者的过期暗号-{module_kind}",
                    f"expired_source_{module_kind}",
                    NOW,
                    NOW,
                    NOW,
                    "2020-01-01T00:00:00Z",
                    NOW,
                    NOW,
                ),
            )
        state.db.execute(
            """
            INSERT INTO organization_dna_v2_items(
                id, sandbox_id, organization_id, module_kind, title,
                content_markdown, summary, status, evidence_level,
                source_type, source_id, source_label, observed_at,
                source_created_at, last_seen_at, valid_until,
                confidence_score, created_at, updated_at
            ) VALUES('malformed_validity', ?, 'org_expiry', 'stable_dna',
                     '损坏有效期', '损坏有效期暗号绝不能被读取', '损坏有效期暗号绝不能被读取',
                     'confirmed', 'internal', 'expiry_contract_test',
                     'malformed_source', '有效期反向合同测试', ?, ?, ?,
                     'not-a-timestamp', 99, ?, ?)
            """,
            (sandbox_id, NOW, NOW, NOW, NOW, NOW),
        )

        intro = build_organization_dna_tool_context(
            state.db,
            sandbox_id=sandbox_id,
            organization_id="org_expiry",
            purpose="intro",
        ).contextText
        strategy = build_organization_dna_tool_context(
            state.db,
            sandbox_id=sandbox_id,
            organization_id="org_expiry",
            purpose="strategy",
        ).contextText
        task = build_organization_dna_tool_context(
            state.db,
            sandbox_id=sandbox_id,
            organization_id="org_expiry",
            purpose="task_next_action",
        ).contextText
        asset = build_organization_dna_tool_context(
            state.db,
            sandbox_id=sandbox_id,
            organization_id="org_expiry",
            purpose="asset_gap",
        ).contextText
        public = build_organization_dna_tool_context(
            state.db,
            sandbox_id=sandbox_id,
            organization_id="org_expiry",
            purpose="public_material",
        ).contextText
        risk = build_organization_dna_tool_context(
            state.db,
            sandbox_id=sandbox_id,
            organization_id="org_expiry",
            purpose="risk_check",
        ).contextText

        assert "org_expiry稳定暗号" in intro
        assert "org_expiry季度主线" not in intro
        assert "org_expiry缺口暗号" not in intro
        assert "org_expiry风险暗号" not in intro

        assert "org_expiry稳定暗号" in strategy
        assert "org_expiry季度主线" in strategy
        assert "org_expiry风险暗号" in strategy
        assert "org_expiry缺口暗号" not in strategy

        assert "org_expiry季度主线" in task
        assert "org_expiry缺口暗号" in task
        assert "org_expiry风险暗号" in task
        assert "org_expiry稳定暗号" not in task

        assert "org_expiry缺口暗号" in asset
        assert "org_expiry季度主线" in asset
        assert "org_expiry风险暗号" in asset
        assert "org_expiry稳定暗号" not in asset

        assert "org_expiry稳定暗号" in public
        assert "org_expiry风险暗号" in public
        assert "org_expiry季度主线" not in public
        assert "org_expiry缺口暗号" not in public

        assert "org_expiry风险暗号" in risk
        assert "org_expiry稳定暗号" in risk
        assert "org_expiry季度主线" not in risk
        assert "org_expiry缺口暗号" not in risk

        for context in (intro, strategy, task, asset, public, risk):
            assert "绝不能供给消费者的过期暗号" not in context
            assert "损坏有效期暗号绝不能被读取" not in context


def test_identity_preview_keeps_initial_org_when_active_sandbox_switches_mid_query(tmp_path: Path, monkeypatch) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        _install_fake_retrieval_identity_authority(monkeypatch)
        state = client.app.state.app_state
        sandbox_a = _activate_org(client, "org_race_a", "甲组织人")
        _seed_dna(client, sandbox_a, "org_race_a", "甲组织人")
        client_a = _seed_client(client, sandbox_a, "org_race_a")
        sandbox_b = _activate_org(client, "org_race_b", "乙组织人")
        _seed_dna(client, sandbox_b, "org_race_b", "乙组织人")
        _seed_client(client, sandbox_b, "org_race_b")
        activate_sandbox(state.db, sandbox_a)

        def switching_retrieve(*args, access_context=None, **kwargs):
            assert access_context is not None
            assert access_context.organization_id == "org_race_a"
            activate_sandbox(state.db, sandbox_b)
            return _identity_bundle("org_race_a", "甲组织人")

        monkeypatch.setattr(app_main, "retrieve_knowledge_bundle", switching_retrieve)
        response = client.post(
            f"/api/v1/clients/{client_a}/knowledge/search",
            json={"prompt": "示例仁慈公益基金会的创始人是谁？"},
        )

        assert response.status_code == 200, response.text
        assert "客户创始人权威资料" in response.json()["previewSummary"]
        assert "组织顾问噪声" not in response.json()["previewSummary"]


def test_task_understanding_keeps_initial_org_when_thread_start_switches_sandbox(tmp_path: Path, monkeypatch) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        state = client.app.state.app_state
        sandbox_a = _activate_org(client, "org_task_a", "甲任务人")
        _seed_dna(client, sandbox_a, "org_task_a", "甲任务人")
        monkeypatch.setattr(app_main, "Thread", _NoStartThread)
        task_id = _create_review_task(client, "org_task_a")

        sandbox_b = _activate_org(client, "org_task_b", "乙任务人")
        _seed_dna(client, sandbox_b, "org_task_b", "乙任务人")
        activate_sandbox(state.db, sandbox_a)

        class _SwitchOnStartThread:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def start(self) -> None:
                activate_sandbox(state.db, sandbox_b)

        captured_prompts: list[str] = []

        def fake_generate(*, prompt: str, **kwargs):
            captured_prompts.append(prompt)
            return {
                "humanBrief": "按冻结组织理解任务。",
                "whatIsThis": prompt,
                "whyItMatters": "组织范围不能在同一请求中漂移。",
                "progressNow": "正在验证。",
                "unknowns": "无。",
                "knownFacts": [prompt],
                "confidence": 90,
            }

        monkeypatch.setattr(app_main, "Thread", _SwitchOnStartThread)
        monkeypatch.setattr(state.ai, "_qwen_generate", fake_generate)
        response = client.get(f"/api/v1/tasks/{task_id}/understanding")

        assert response.status_code == 200, response.text
        output = json.dumps(response.json(), ensure_ascii=False)
        assert captured_prompts
        assert "org_task_a季度主线" in output
        assert "org_task_a缺口暗号" in output
        assert "org_task_a风险暗号" in output
        assert "org_task_b" not in output


def test_task_understanding_uses_rules_without_model_when_process_disables_external_models(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_EXTERNAL_MODELS", "1")
    with TestClient(create_app(tmp_path / "data")) as client:
        state = client.app.state.app_state
        sandbox_id = _activate_org(client, "org_task_no_model", "零模型任务人")
        _seed_dna(client, sandbox_id, "org_task_no_model", "零模型任务人")
        monkeypatch.setattr(app_main, "Thread", _NoStartThread)
        task_id = _create_review_task(client, "org_task_no_model")

        def forbidden_generate(**_kwargs):
            raise AssertionError("external model transport must not be entered")

        monkeypatch.setattr(state.ai, "_qwen_generate", forbidden_generate)
        response = client.get(f"/api/v1/tasks/{task_id}/understanding")

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["mode"] == "basic"
        assert payload["_pending"] is True
        assert payload["humanBrief"]


def test_weekly_and_manager_outputs_keep_initial_org_when_dna_query_switches_sandbox(tmp_path: Path, monkeypatch) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        state = client.app.state.app_state
        sandbox_a = _activate_org(client, "org_review_a", "甲复盘人")
        _seed_dna(client, sandbox_a, "org_review_a", "甲复盘人")
        set_sandbox_setting(
            state.db,
            sandbox_a,
            "settings.review_governance",
            json.dumps(
                {
                    "departments": [
                        {
                            "id": "dept_strategy",
                            "name": "战略部",
                            "color": "#5B7BFE",
                            "monthlyDna": "把组织复盘做深。",
                            "leaders": [{"id": "user_org_review_a", "fullName": "甲复盘人"}],
                            "members": [{"id": "user_org_review_a", "fullName": "甲复盘人"}],
                        }
                    ],
                    "updatedAt": NOW,
                },
                ensure_ascii=False,
            ),
        )
        monkeypatch.setattr(app_main, "Thread", _NoStartThread)
        _create_review_task(client, "org_review_a")

        sandbox_b = _activate_org(client, "org_review_b", "乙复盘人")
        _seed_dna(client, sandbox_b, "org_review_b", "乙复盘人")
        activate_sandbox(state.db, sandbox_a)

        original_fetchall = state.db.fetchall
        switched = False

        def switching_fetchall(sql: str, params=()):
            nonlocal switched
            rows = original_fetchall(sql, params)
            if (
                not switched
                and "FROM organization_dna_v2_items" in sql
                and len(params) >= 2
                and str(params[1]) == "org_review_a"
            ):
                switched = True
                activate_sandbox(state.db, sandbox_b)
            return rows

        monkeypatch.setattr(state.db, "fetchall", switching_fetchall)
        response = client.get(
            "/api/v1/reviews",
            params={"weekLabel": "2026-W29", "perspective": "organization"},
        )

        assert response.status_code == 200, response.text
        payload = response.json()
        work_text = json.dumps(payload["workAnalysis"], ensure_ascii=False)
        manager_text = json.dumps(payload["executiveOrgReport"], ensure_ascii=False)
        assert switched
        assert "org_review_a季度主线" in work_text
        assert "org_review_b" not in work_text
        assert payload["executiveOrgReport"] is not None, json.dumps(
            {
                "activePerspective": payload.get("activePerspective"),
                "availablePerspectives": payload.get("availablePerspectives"),
                "departmentReports": payload.get("departmentReports"),
            },
            ensure_ascii=False,
        )
        assert "org_review_a季度主线" in manager_text
        assert "org_review_b" not in manager_text


def test_legacy_org_dna_settings_routes_are_not_active_supply_paths(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        _activate_org(client, "org_legacy_gate", "旧入口验证人")

        listing = client.get("/api/v1/settings/org-dna")
        read_one = client.get("/api/v1/settings/org-dna/organization_intro")
        write_one = client.post(
            "/api/v1/settings/org-dna/organization_intro",
            json={"markdownContent": "旧组织 DNA 毒化内容"},
        )

        assert listing.status_code == 200
        assert listing.json() == {"modules": []}
        assert read_one.status_code == 410
        assert write_one.status_code == 410


def test_scoped_v2_dna_changes_real_consumers_without_cross_org_poison(tmp_path: Path, monkeypatch) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        _install_fake_retrieval_identity_authority(monkeypatch)
        state = client.app.state.app_state

        sandbox_a = _activate_org(client, "org_a", "甲方人")
        _seed_dna(client, sandbox_a, "org_a", "甲方人")
        client_a = _seed_client(client, sandbox_a, "org_a")

        sandbox_b = _activate_org(client, "org_b", "乙方人")
        _seed_dna(client, sandbox_b, "org_b", "乙方人")
        client_b = _seed_client(client, sandbox_b, "org_b")

        people = {"org_a": "甲方人", "org_b": "乙方人"}

        def fake_retrieve(*args, access_context=None, **kwargs):
            assert access_context is not None
            organization_id = str(access_context.organization_id)
            return _identity_bundle(organization_id, people[organization_id])

        monkeypatch.setattr(app_main, "retrieve_knowledge_bundle", fake_retrieve)

        # 身份/角色是真实知识检索消费者：组织侧人员只可作为本组织排除词，
        # 客户原始资料里的明确角色绑定仍应成为预览中的高信号证据。
        for sandbox_id, client_id, organization_id in (
            (sandbox_a, client_a, "org_a"),
            (sandbox_b, client_b, "org_b"),
        ):
            activate_sandbox(state.db, sandbox_id)
            response = client.post(
                f"/api/v1/clients/{client_id}/knowledge/search",
                json={"prompt": "示例仁慈公益基金会的创始人是谁？"},
            )
            assert response.status_code == 200, response.text
            preview = str(response.json()["previewSummary"])
            assert "客户创始人权威资料" in preview
            assert "组织顾问噪声" not in preview
            assert f"{organization_id}稳定暗号" not in preview

        activate_sandbox(state.db, sandbox_b)
        set_sandbox_setting(
            state.db,
            sandbox_b,
            "settings.review_governance",
            json.dumps(
                {
                    "departments": [
                        {
                            "id": "dept_strategy",
                            "name": "战略部",
                            "color": "#5B7BFE",
                            "monthlyDna": "把战略判断做深。",
                            "leaders": [{"id": "user_org_b", "fullName": "乙方人"}],
                            "members": [{"id": "user_org_b", "fullName": "乙方人"}],
                        }
                    ],
                    "updatedAt": NOW,
                },
                ensure_ascii=False,
            ),
        )
        monkeypatch.setattr(app_main, "Thread", _NoStartThread)
        task_id = _create_review_task(client, "org_b")

        review = client.get(
            "/api/v1/reviews",
            params={
                "weekLabel": "2026-W29",
                "perspective": "organization",
            },
        )
        assert review.status_code == 200, review.text
        review_payload = review.json()
        work_analysis = review_payload["workAnalysis"]
        work_text = json.dumps(work_analysis, ensure_ascii=False)
        assert work_analysis["dnaModuleTitles"] == ["组织 DNA v2（战略与复盘）"]
        assert "org_b季度主线" in work_analysis["weeklyOverview"]
        assert "组织主线对照" in work_analysis["weeklyFocusLines"]
        assert "org_b季度主线" in work_text
        assert "org_b缺口暗号" not in work_text
        assert "org_a" not in work_text

        manager_overlay = review_payload["executiveOrgReport"]
        assert manager_overlay is not None
        manager_text = json.dumps(manager_overlay, ensure_ascii=False)
        assert "org_b季度主线" in manager_overlay["summary"]
        assert "org_b缺口暗号" not in manager_text
        assert "org_a" not in manager_text

        captured_prompts: list[str] = []

        def fake_generate(*, prompt: str, **kwargs):
            captured_prompts.append(prompt)
            return {
                "humanBrief": "已按当前组织的权威上下文理解任务。",
                "whatIsThis": prompt,
                "whyItMatters": "组织重点与当前任务需要形成闭环。",
                "progressNow": "已经进入行动收束阶段。",
                "unknowns": "仍需确认完成标准。",
                "knownFacts": [prompt],
                "confidence": 90,
            }

        monkeypatch.setattr(state.ai, "_qwen_generate", fake_generate)
        understanding = client.get(f"/api/v1/tasks/{task_id}/understanding")
        assert understanding.status_code == 200, understanding.text
        understanding_text = json.dumps(understanding.json(), ensure_ascii=False)
        assert captured_prompts
        assert "org_b季度主线" in understanding_text
        assert "org_b缺口暗号" in understanding_text
        assert "org_b风险暗号" in understanding_text
        assert "org_b稳定暗号" not in understanding_text
        assert "org_a" not in understanding_text

        # 对身份、复盘、管理者视角和任务理解的运行期输出均未读取另一组织。
        assert "org_a" not in json.dumps(
            {
                "review": review_payload,
                "understanding": understanding.json(),
            },
            ensure_ascii=False,
        )


def test_scoped_v2_dna_consumers_fail_closed_without_verified_identity(tmp_path: Path, monkeypatch) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        _install_fake_retrieval_identity_authority(monkeypatch)
        state = client.app.state.app_state
        sandbox_id = _activate_org(client, "org_unverified", "未验证人")
        _seed_dna(client, sandbox_id, "org_unverified", "未验证人")
        client_id = _seed_client(client, sandbox_id, "org_unverified")
        state.db.execute(
            "UPDATE sandboxes SET identity_state = 'unverified' WHERE id = ?",
            (sandbox_id,),
        )

        def retrieve_without_dna(*args, **kwargs):
            return _identity_bundle("org_unverified", "未验证人")

        monkeypatch.setattr(app_main, "retrieve_knowledge_bundle", retrieve_without_dna)
        response = client.post(
            f"/api/v1/clients/{client_id}/knowledge/search",
            json={"prompt": "示例仁慈公益基金会的创始人是谁？"},
        )
        assert response.status_code == 200, response.text
        # 组织尚未验证时，v2 组织 DNA 必须整体退出消费者；因此不会用
        # “未验证人”作为组织身份排除词，也不会泄露稳定 DNA 原文。
        assert "组织顾问噪声" in response.json()["previewSummary"]
        assert "org_unverified稳定暗号" not in response.text
