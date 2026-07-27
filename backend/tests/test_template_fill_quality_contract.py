from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
import threading

from docx import Document
from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from app.services.ai import AiHealth, AiService
from tests.verified_workspace import bind_verified_organization_identity


def _ready_service(tmp_path: Path, monkeypatch) -> AiService:
    service = AiService(Database(tmp_path / "ai.db"), {"qwen": SimpleNamespace()})
    monkeypatch.setattr(
        service,
        "get_health",
        lambda **_: AiHealth(
            provider="qwen",
            provider_label="Qwen",
            base_url="https://model.example.test",
            model="qwen3.5-plus",
            ready=True,
            detail="ok",
            credential_source="local",
            fingerprint=None,
        ),
    )
    return service


def test_batch_values_are_cleaned_and_keep_field_boundaries(tmp_path: Path, monkeypatch) -> None:
    service = _ready_service(tmp_path, monkeypatch)

    def fake_generate(*, response_schema: dict | None, prompt: str, **_: object):
        assert response_schema is not None
        assert set(response_schema["properties"]) == {"机构名称", "机构简介"}
        assert "只填写这个字段，不要引用其他字段" in prompt
        return {
            "机构名称": "建议填写：示例仁慈基金会",
            "机构简介": "```专注于青少年心理健康与社会情感学习。```",
        }

    monkeypatch.setattr(service, "_qwen_generate", fake_generate)
    values = service.generate_template_field_values_batch(
        template_name="模板.docx",
        client_name="示例仁慈基金会",
        field_contexts=[("机构名称", "登记资料"), ("机构简介", "项目资料")],
        field_types={"机构名称": "precise_fact", "机构简介": "structural_summary"},
    )

    assert values == {
        "机构名称": "示例仁慈基金会",
        "机构简介": "专注于青少年心理健康与社会情感学习。",
    }


def test_fact_governance_and_quantity_fields_fail_closed_without_evidence(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _ready_service(tmp_path, monkeypatch)
    answers = iter(
        (
            "可从登记证书或章程进一步核实统一社会信用代码。",
            "可从制度文件、会议纪要中进一步梳理党建与业务结合方式。",
            "近三年开展了较多活动，覆盖面较广。",
        )
    )
    monkeypatch.setattr(service, "_qwen_generate", lambda **_: next(answers))

    exact = service.generate_template_field_value(
        field_label="统一社会信用代码",
        template_name="模板.docx",
        client_name="示例仁慈基金会",
        context_summary="资料不足",
        field_type="precise_fact",
    )
    governance = service.generate_template_field_value(
        field_label="党建与业务工作的结合方式",
        template_name="模板.docx",
        client_name="示例仁慈基金会",
        context_summary="若干治理资料",
        field_type="governance_mechanism",
    )
    quantity = service.generate_template_field_value(
        field_label="近三年代表性活动数量",
        template_name="模板.docx",
        client_name="示例仁慈基金会",
        context_summary="若干活动总结",
        field_type="quantitative_result",
    )

    assert exact.startswith("【待确认】")
    assert governance.startswith("【待确认】")
    assert quantity.startswith("【待确认】")


def test_chat_profile_compacts_heavy_material_and_has_a_faster_non_thinking_fallback(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _ready_service(tmp_path, monkeypatch)
    context = "\n\n".join(
        f"[原始证据 {index}]\n标题：材料{index}\n片段：{'原文' * 700}"
        for index in range(1, 25)
    )
    profile = service._build_chat_generation_profile(context)

    assert len(profile.primary_context) < len(context)
    assert len(profile.fallback_context) < len(profile.primary_context)
    assert profile.primary_enable_thinking is False
    assert profile.fallback_enable_thinking is False
    assert profile.fallback_timeout_seconds < profile.primary_timeout_seconds
    assert profile.fallback_max_tokens < profile.primary_max_tokens


def test_chat_retry_uses_compact_non_thinking_fallback(tmp_path: Path, monkeypatch) -> None:
    service = _ready_service(tmp_path, monkeypatch)
    context = "\n\n".join(
        f"[原始证据 {index}]\n标题：材料{index}\n片段：{'背景信息' * 300}"
        for index in range(1, 15)
    )
    calls: list[tuple[str, int, bool]] = []

    def fail_primary(*args: object, max_tokens: int, enable_thinking: bool, **__: object):
        calls.append((str(args[2]), max_tokens, enable_thinking))
        raise RuntimeError("read timeout")

    def finish_fallback(*args: object, max_tokens: int, enable_thinking: bool, **__: object):
        calls.append((str(args[2]), max_tokens, enable_thinking))
        return service._structured_from_plain_answer("兜底回答")

    monkeypatch.setattr(service, "_qwen_generate_chat_response", fail_primary)
    monkeypatch.setattr(service, "_qwen_generate_textual_fallback", finish_fallback)

    response = service.generate_chat_response("请给出完整判断", "你是顾问。", context)

    assert response.content == "兜底回答"
    assert len(calls) == 2
    assert calls[1][1] < calls[0][1]
    assert calls[1][2] is False
    assert len(calls[1][0]) < len(calls[0][0])


def test_start_api_reuses_the_same_active_run_for_the_same_template(tmp_path: Path) -> None:
    template_path = tmp_path / "年度模板.docx"
    Document().save(template_path)
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        workspace = client.post(
            "/api/v1/workspaces",
            json={"kind": "organization", "name": "模板验收组织", "cloudApiUrl": "https://template.example.test"},
        )
        assert workspace.status_code == 200, workspace.text
        sandbox_id = str(workspace.json()["activeSandboxId"])
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id="org_template_quality",
            user_id="user_template_owner",
            online=False,
        )
        created = client.post(
            "/api/v1/clients",
            json={
                "name": "示例仁慈基金会模板验收",
                "alias": "",
                "domain": "template-quality",
                "type": "公益组织",
                "intro": "模板质量验收",
                "stage": "active",
                "color": "#5B7BFE",
            },
        )
        assert created.status_code == 200, created.text
        client_id = str(created.json()["id"])
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT INTO client_template_fill_runs(
                id, client_id, template_name, template_path, status, phase, progress,
                stage_label, elapsed_ms, field_count, processed_count, filled_count,
                missing_count, current_field_label, evidence_titles_json, fields_json,
                output_path, error_message, created_at, updated_at
            ) VALUES(
                'tmplfill-active-quality', ?, '年度模板.docx', ?, 'queued', 'queued', 0,
                '等待开始识别模板字段', 0, 0, 0, 0, 0, NULL, '[]', '[]',
                NULL, NULL, '2026-07-20T12:00:00', '2026-07-20T12:00:00'
            )
            """,
            (client_id, str(template_path.resolve())),
        )

        first = client.post(
            f"/api/v1/clients/{client_id}/documents/fill-template/start",
            json={"templatePath": str(template_path)},
        )
        second = client.post(
            f"/api/v1/clients/{client_id}/documents/fill-template/start",
            json={"templatePath": str(template_path)},
        )

        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert first.json()["id"] == second.json()["id"] == "tmplfill-active-quality"
        assert db.scalar(
            "SELECT COUNT(*) FROM client_template_fill_runs WHERE client_id = ? AND status IN ('queued','running')",
            (client_id,),
        ) == 1


def test_concurrent_start_requests_create_only_one_active_run(tmp_path: Path, monkeypatch) -> None:
    template_path = tmp_path / "并发年度模板.docx"
    Document().save(template_path)
    with TestClient(create_app(tmp_path / "concurrent-data"), raise_server_exceptions=False) as client:
        workspace = client.post(
            "/api/v1/workspaces",
            json={"kind": "organization", "name": "模板并发组织", "cloudApiUrl": "https://template-race.example.test"},
        )
        assert workspace.status_code == 200, workspace.text
        sandbox_id = str(workspace.json()["activeSandboxId"])
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id="org_template_race",
            user_id="user_template_race",
            online=False,
        )
        created = client.post(
            "/api/v1/clients",
            json={
                "name": "模板并发客户",
                "alias": "",
                "domain": "template-race",
                "type": "公益组织",
                "intro": "模板并发验收",
                "stage": "active",
                "color": "#5B7BFE",
            },
        )
        assert created.status_code == 200, created.text
        client_id = str(created.json()["id"])
        state = client.app.state.app_state

        worker_entered = threading.Event()
        release_worker = threading.Event()

        def occupy_template_executor() -> None:
            worker_entered.set()
            release_worker.wait(timeout=10.0)

        state.background_work_registry.submit_owned(
            "template-fill-executor",
            occupy_template_executor,
        )
        assert worker_entered.wait(timeout=2.0)

        original_fetchall = state.db.fetchall
        both_read_empty = threading.Barrier(2)
        guarded_reads = 0
        guarded_reads_lock = threading.Lock()

        def synchronized_fetchall(sql: str, params=()):
            nonlocal guarded_reads
            rows = original_fetchall(sql, params)
            if "FROM client_template_fill_runs" in sql and "status IN ('queued', 'running')" in sql:
                with guarded_reads_lock:
                    guarded_reads += 1
                    should_wait = guarded_reads <= 2
                if should_wait:
                    try:
                        both_read_empty.wait(timeout=0.2)
                    except threading.BrokenBarrierError:
                        # 修复后的提交锁会让第二个请求在第一个请求落库后才读；
                        # 修复前两个请求会在这里同时拿到空快照并稳定复现双任务。
                        pass
            return rows

        monkeypatch.setattr(state.db, "fetchall", synchronized_fetchall)

        def start_once():
            return client.post(
                f"/api/v1/clients/{client_id}/documents/fill-template/start",
                json={"templatePath": str(template_path)},
            )

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(lambda _: start_once(), range(2)))
            assert all(response.status_code == 200 for response in responses), [response.text for response in responses]
            run_ids = {str(response.json()["id"]) for response in responses}
            assert len(run_ids) == 1
            assert state.db.scalar(
                "SELECT COUNT(*) FROM client_template_fill_runs WHERE client_id = ? AND status IN ('queued','running')",
                (client_id,),
            ) == 1
        finally:
            release_worker.set()
