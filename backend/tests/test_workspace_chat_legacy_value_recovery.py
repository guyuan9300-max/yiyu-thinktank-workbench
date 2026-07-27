from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

import app.main as app_main
from app.main import create_app
from app.models import AiStructuredResponse
from app.services.workspace_answer_finalizer import finalize_workspace_answer


def _make_client(tmp_path: Path) -> TestClient:
    client = TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False)
    client.__enter__()
    return client


def _create_client(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": name,
            "domain": "公益",
            "type": "内部陪伴",
            "intro": "客户工作台旧功能价值恢复验收",
            "stage": "推进中",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _wait_for_knowledge(client: TestClient, client_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    latest: dict = {}
    while time.time() < deadline:
        response = client.get(f"/api/v1/clients/{client_id}/knowledge/status")
        assert response.status_code == 200, response.text
        latest = response.json()
        if (
            latest["pendingJobs"] == 0
            and latest["runningJobs"] == 0
            and latest["lastJobStatus"] not in {"queued", "running"}
        ):
            return latest
        time.sleep(0.05)
    raise AssertionError(f"knowledge worker did not settle: {latest}")


def _import_files(client: TestClient, client_id: str, paths: list[Path]) -> dict:
    response = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "file", "paths": [str(path) for path in paths]},
    )
    assert response.status_code == 200, response.text
    status = _wait_for_knowledge(client, client_id)
    assert status["lastJobStatus"] == "completed", status
    return status


def _successful_answer(*_args, **_kwargs) -> AiStructuredResponse:
    return AiStructuredResponse(
        content="根据已授权资料，预算需要进一步拆解，项目按月同步推进节奏。",
        judgment="资料支持这一判断。",
        analysis="回答只使用本客户资料中的预算透明度和项目里程碑信息。",
        actions="补充预算拆解并按月同步里程碑。",
        timeline="下周开始补充。",
    )


def test_normal_worker_reaches_completed_with_public_truth_accepted(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "正常 worker 验收客户")
    source = tmp_path / "worker-source.md"
    source.write_text("# 客户资料\n预算需要拆解，并按月同步项目里程碑。", encoding="utf-8")
    _import_files(client, client_id, [source])
    monkeypatch.setattr(client.app.state.app_state.ai, "generate_raw_evidence_response", _successful_answer)

    started = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat/start",
        json={"prompt": "资料中的预算和项目推进节奏是什么？"},
    )
    assert started.status_code == 200, started.text
    payload = started.json()
    assert payload["assistantMessage"]["status"] == "loading"

    deadline = time.time() + 20.0
    message: dict = {}
    while time.time() < deadline:
        polled = client.get(
            f"/api/v1/clients/{client_id}/workspace/chat/messages/{payload['assistantMessage']['id']}"
        )
        assert polled.status_code == 200, polled.text
        message = polled.json()
        if message["status"] == "success":
            break
        time.sleep(0.05)

    assert message["status"] == "success", message
    assert message["answerMode"] == "grounded_answer", message
    assert message["retrievalSummary"]["answerTruthContract"]["verdict"] == "accepted"
    assert message["retrievalSummary"]["answerUsability"]["usableForDerivative"] is True
    assert message["evidence"]
    stored = client.app.state.app_state.db.fetchone(
        "SELECT status, content FROM chat_messages WHERE id = ?",
        (payload["assistantMessage"]["id"],),
    )
    assert stored is not None and stored["status"] == "success"
    assert "正在组织回答" not in str(stored["content"])
    assert client.app.state.app_state.db.scalar(
        "SELECT COUNT(*) FROM chat_messages WHERE thread_id = ? AND status = 'loading'",
        (payload["assistantMessage"]["threadId"],),
    ) == 0
    run = client.get(f"/api/v1/clients/{client_id}/analysis-runs/{payload['analysisRun']['id']}")
    assert run.status_code == 200, run.text
    assert run.json()["status"] == "completed"


def test_import_search_and_chat_returns_scoped_citation(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "导入检索引用验收客户")
    source = tmp_path / "donor-note.md"
    source.write_text(
        "# 捐赠人反馈\n捐赠人最关心预算透明度和项目里程碑，建议下周补充预算拆解并同步月度推进节奏。",
        encoding="utf-8",
    )
    status = _import_files(client, client_id, [source])
    assert status["surrogateCount"] >= 1

    prompt = "捐赠人反馈里提到的预算和推进节奏是什么？"
    searched = client.post(f"/api/v1/clients/{client_id}/knowledge/search", json={"prompt": prompt})
    assert searched.status_code == 200, searched.text
    search = searched.json()
    assert search["searchId"]
    assert search["masterHitCount"] >= 1
    assert search["hits"], search

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_raw_evidence_response", _successful_answer)
    answered = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": prompt, "searchId": search["searchId"]},
    )
    assert answered.status_code == 200, answered.text
    payload = answered.json()
    assert payload["answerMode"] == "grounded_answer", payload
    assert payload["evidence"]
    assert all(item["documentId"] for item in payload["evidence"])
    assert payload["retrievalSummary"]["answerTruthContract"]["verdict"] == "accepted"
    assert payload["retrievalSummary"]["answerUsability"]["usableForDerivative"] is True


def test_identity_role_requires_explicit_role_evidence(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "CFXC")
    source = tmp_path / "workshop.md"
    source.write_text(
        "# 战略工作坊实录\n顾源源只负责提问、梳理业务逻辑和推进访谈，并未担任 CFXC 内部角色。",
        encoding="utf-8",
    )
    _import_files(client, client_id, [source])

    def _must_not_generate(*_args, **_kwargs):
        raise AssertionError("角色证据不足时不得进入正式生成")

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_raw_evidence_response", _must_not_generate)
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "CFXC 创始人顾源源是什么样的人？"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["answerMode"] == "grounded_fallback", payload
    assert payload["failureReason"] == "identity_role_evidence_insufficient"
    assert "不足以直接确认" in payload["content"]
    assert payload["retrievalSummary"]["answerTruthContract"]["verdict"] == "rejected"
    assert payload["retrievalSummary"]["answerUsability"]["usableForDerivative"] is False


def test_task_field_label_responsible_person_does_not_trigger_identity_role_guard(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "任务字段验收组织")
    source = tmp_path / "action-plan.md"
    source.write_text(
        "# 行动计划\n两周内完成教师访谈提纲复核。负责人待确认，协作者待确认。",
        encoding="utf-8",
    )
    _import_files(client, client_id, [source])
    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_raw_evidence_response",
        _successful_answer,
    )

    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={
            "prompt": (
                "请根据现有资料提取任务，字段为任务标题、任务背景、负责人、"
                "协作者、开始日期、截止日期、优先级。"
            )
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["failureReason"] != "identity_role_evidence_insufficient"
    assert payload["llmInvoked"] is True


def test_intro_context_filters_ppt_noise_but_keeps_client_fact(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "示例仁慈基金会")
    client_note = tmp_path / "teacher-note.md"
    client_note.write_text(
        "# 示例仁慈基金会教师赋能会议纪要\n示例仁慈基金会围绕教师赋能推进带领者培养和社群运营；益语智库只提供协同支持。",
        encoding="utf-8",
    )
    slide_noise = tmp_path / "slide-noise.txt"
    slide_noise.write_text(
        "单击此处编辑母版文本样式 演示文稿标题 演示文稿副标题 作者和日期",
        encoding="utf-8",
    )
    _import_files(client, client_id, [client_note, slide_noise])
    captured: dict[str, str] = {}

    def _capture(*args, **kwargs) -> AiStructuredResponse:
        captured["all"] = "\n".join(str(item) for item in args) + "\n" + "\n".join(
            str(value) for value in kwargs.values()
        )
        return AiStructuredResponse(
            content="示例仁慈基金会围绕教师赋能推进带领者培养和社群运营。",
            judgment="客户主体明确。",
            analysis="益语智库是支持方，不是客户主体。",
            actions="继续补充阶段资料。",
            timeline="按阶段更新。",
        )

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_raw_evidence_response", _capture)
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "介绍示例仁慈基金会"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["answerMode"] == "grounded_answer", payload
    assert "教师赋能" in captured["all"]
    assert "单击此处编辑母版文本样式" not in captured["all"]
    assert "演示文稿标题" not in payload["content"]


def test_strategy_search_retrieves_cross_category_materials(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "跨类别检索验收客户")
    strategy = tmp_path / "org-strategy.md"
    strategy.write_text(
        "# 组织战略与治理\n项目陪伴与机构筹资需要联动，董事会关注年度路线图和治理风险。",
        encoding="utf-8",
    )
    brand = tmp_path / "brand-note.md"
    brand.write_text(
        "# 品牌传播规划\n统一外部叙事和捐赠人沟通材料，避免战略表达与传播表达脱节。",
        encoding="utf-8",
    )
    status = _import_files(client, client_id, [strategy, brand])
    assert status["surrogateCount"] >= 2
    response = client.post(
        f"/api/v1/clients/{client_id}/knowledge/search",
        json={"prompt": "概括机构战略重点、传播线索和潜在风险"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["masterHitCount"] >= 2
    assert {"组织与战略", "品牌与传播"}.issubset(set(payload["categoryCoverage"]))
    db = client.app.state.app_state.db
    assert set(
        str(row["visible_category"])
        for row in db.fetchall("SELECT visible_category FROM v2_documents WHERE client_id = ?", (client_id,))
    ) == {"资料库"}
    assert {"组织与战略", "品牌与传播"}.issubset(
        {
            str(row["primary_category"])
            for row in db.fetchall("SELECT primary_category FROM knowledge_documents WHERE client_id = ?", (client_id,))
        }
    )


def test_client_dna_is_prioritized_as_background_not_citation(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "客户 DNA 优先验收客户")
    uploaded = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/organization_intro",
        json={
            "markdownContent": "# 组织介绍\n该客户是公益行业的可信基础设施与协作中枢。",
            "fileName": "organization-intro.md",
        },
    )
    assert uploaded.status_code == 200, uploaded.text
    source = tmp_path / "ordinary-source.md"
    source.write_text("# 普通资料\n客户近期在推进知识底座建设。", encoding="utf-8")
    _import_files(client, client_id, [source])
    captured: dict[str, str] = {}

    def _capture(*args, **kwargs) -> AiStructuredResponse:
        captured["all"] = "\n".join(str(item) for item in args) + "\n" + "\n".join(
            str(value) for value in kwargs.values()
        )
        return AiStructuredResponse(
            content="客户定位为公益行业可信基础设施，并推进知识底座建设。",
            judgment="DNA 只修正语境，正式判断仍由原始资料支持。",
            analysis="区分背景底稿与可引用证据。",
            actions="补充更多可引用资料。",
            timeline="持续更新。",
        )

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_raw_evidence_response", _capture)
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "介绍这家客户"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["answerMode"] == "grounded_answer", payload
    assert "可信基础设施与协作中枢" in captured["all"]
    assert payload["retrievalSummary"]["dnaToolChars"] > 0
    assert "组织介绍" in payload["retrievalSummary"]["selectedDnaModules"]
    assert all("organization-intro.md" not in str(item.get("path") or "") for item in payload["evidence"])
    assert all("可信基础设施与协作中枢" not in str(item.get("excerpt") or "") for item in payload["evidence"])


def test_client_dna_writeback_failure_rolls_back_document_and_memory(monkeypatch, tmp_path: Path) -> None:
    """画像正文、事实和组织笔记本必须同成同败，不能留下半成功状态。"""

    client = _make_client(tmp_path)
    client_id = _create_client(client, "客户 DNA 原子写回客户")

    def _fail_writeback(*_args, **_kwargs) -> None:
        raise RuntimeError("injected dna writeback failure")

    monkeypatch.setattr(app_main, "record_client_dna_writeback", _fail_writeback)
    response = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/organization_intro",
        json={
            "markdownContent": "# 组织介绍\n这段内容不得在写回失败后残留。",
            "fileName": "organization-intro.md",
        },
    )
    assert response.status_code == 500, response.text

    db = client.app.state.app_state.db
    assert db.scalar(
        "SELECT COUNT(1) FROM client_dna_documents WHERE client_id = ? AND module_key = ?",
        (client_id, "organization_intro"),
    ) == 0
    assert db.scalar(
        "SELECT COUNT(1) FROM memory_facts WHERE scope_type = 'client' AND scope_id = ? "
        "AND source_type = 'client_dna'",
        (client_id,),
    ) == 0


def test_accepted_answer_vectorizes_to_memory_and_exports_docx(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "回答派生验收客户")
    source = tmp_path / "org-intro.md"
    source.write_text("# 机构介绍\n该机构聚焦山区儿童教育和捐赠人沟通。", encoding="utf-8")
    _import_files(client, client_id, [source])
    monkeypatch.setattr(client.app.state.app_state.ai, "generate_raw_evidence_response", _successful_answer)
    monkeypatch.setattr(client.app.state.app_state.ai, "_qwen_generate", lambda *args, **kwargs: "预算推进记忆")

    answered = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "根据资料介绍机构并给出下一步"},
    )
    assert answered.status_code == 200, answered.text
    answer = answered.json()
    assert answer["retrievalSummary"]["answerTruthContract"]["verdict"] == "accepted"
    assert answer["retrievalSummary"]["answerUsability"]["usableForDerivative"] is True

    vectorized = client.post(
        f"/api/v1/clients/{client_id}/knowledge/vectorize-answer",
        json={"messageId": answer["id"]},
    )
    assert vectorized.status_code == 200, vectorized.text
    row = client.app.state.app_state.db.fetchone(
        "SELECT source_type, chat_message_id, surrogate_md_path FROM knowledge_surrogates WHERE client_id = ? AND chat_message_id = ?",
        (client_id, answer["id"]),
    )
    assert row is not None
    assert row["source_type"] == "memory_answer"
    assert Path(row["surrogate_md_path"]).exists()
    workspace = client.get(f"/api/v1/clients/{client_id}/workspace")
    assert workspace.status_code == 200, workspace.text
    matching_cards = [
        card
        for card in workspace.json()["memoryCards"]
        if card.get("chatMessageId") == answer["id"]
    ]
    assert len(matching_cards) == 1
    assert matching_cards[0]["documentId"] == vectorized.json()["documentId"]

    exported = client.post(
        f"/api/v1/clients/{client_id}/knowledge/export-answer",
        json={"messageId": answer["id"]},
    )
    assert exported.status_code == 200, exported.text
    export_path = Path(exported.json()["path"])
    assert export_path.exists()
    assert export_path.suffix == ".docx"


def test_truth_rejection_wins_over_pass_quality_and_partial_retry_finalizer() -> None:
    finalization = finalize_workspace_answer(
        content="顾源源就是 CFXC 创始人。",
        answer_mode="grounded_fallback",
        failure_reason="llm_partial_preserved_after_retry",
        fallback_presentation_mode="full_answer",
        kernel_result=None,
        answer_quality={
            "grade": "pass",
            "reason": "unsupported_source_assertion",
            "hasDirectAnswer": True,
            "evidenceListOnly": False,
        },
        selected_evidence_count=3,
    )

    assert finalization.internalGenerationStatus == "truth_rejected"
    assert finalization.failureReason == "unsupported_source_assertion"
    assert finalization.answerMode == "grounded_fallback"
    assert finalization.shouldShowRetryBanner is True
    assert "顾源源就是 CFXC 创始人" not in finalization.content


def test_identity_role_cannot_bind_same_person_role_from_another_organization(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "CFXC")
    source = tmp_path / "external-adviser.md"
    source.write_text(
        "# 外部顾问介绍\n顾源源是益语智库创始人，目前以外部顾问身份参与 CFXC 的访谈。",
        encoding="utf-8",
    )
    _import_files(client, client_id, [source])

    def _must_not_generate(*_args, **_kwargs):
        raise AssertionError("另一组织的同名角色不得被绑定到当前客户")

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_raw_evidence_response", _must_not_generate)
    response = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "CFXC 创始人顾源源是什么样的人？"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["answerMode"] == "grounded_fallback", payload
    assert payload["failureReason"] == "identity_role_evidence_insufficient"
    assert payload["retrievalSummary"]["answerTruthContract"]["verdict"] == "rejected"


def test_revoked_citation_invalidates_answer_and_derived_memory(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "来源撤销验收客户")
    source = tmp_path / "revocable-source.md"
    source.write_text("# 唯一来源\n山岚计划的专属暗号是青瓦七号，预算按月拆解。", encoding="utf-8")
    _import_files(client, client_id, [source])
    monkeypatch.setattr(client.app.state.app_state.ai, "generate_raw_evidence_response", _successful_answer)
    monkeypatch.setattr(client.app.state.app_state.ai, "_qwen_generate", lambda *args, **kwargs: "青瓦七号记忆")

    answered = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "山岚计划的专属暗号和预算节奏是什么？"},
    )
    assert answered.status_code == 200, answered.text
    answer = answered.json()
    assert answer["evidence"]
    vectorized = client.post(
        f"/api/v1/clients/{client_id}/knowledge/vectorize-answer",
        json={"messageId": answer["id"]},
    )
    assert vectorized.status_code == 200, vectorized.text

    db = client.app.state.app_state.db
    knowledge_document_ids = [str(item["documentId"]) for item in answer["evidence"]]
    placeholders = ",".join("?" for _ in knowledge_document_ids)
    db.execute(
        f"""
        UPDATE source_registry
           SET status = 'revoked'
         WHERE client_id = ?
           AND raw_reference IN (
               SELECT vd.id
                 FROM v2_documents vd
                 JOIN knowledge_documents kd ON kd.document_id = vd.document_id
                WHERE kd.id IN ({placeholders}) OR kd.document_id IN ({placeholders})
           )
        """,
        (client_id, *knowledge_document_ids, *knowledge_document_ids),
    )

    fetched = client.get(f"/api/v1/clients/{client_id}/workspace/chat/messages/{answer['id']}")
    assert fetched.status_code == 200, fetched.text
    invalidated = fetched.json()
    assert invalidated["status"] == "failed"
    assert invalidated["failureReason"] == "source_evidence_invalidated"
    assert invalidated["evidence"] == []
    assert invalidated["retrievalSummary"]["answerUsability"]["usableForDerivative"] is False

    for endpoint in ("vectorize-answer", "export-answer"):
        derivative = client.post(
            f"/api/v1/clients/{client_id}/knowledge/{endpoint}",
            json={"messageId": answer["id"]},
        )
        assert derivative.status_code == 409, derivative.text
        assert derivative.json()["detail"]["code"] == "source_evidence_invalidated"

    workspace = client.get(f"/api/v1/clients/{client_id}/workspace")
    assert workspace.status_code == 200, workspace.text
    assert all(card.get("chatMessageId") != answer["id"] for card in workspace.json()["memoryCards"])
    assert db.scalar(
        "SELECT COUNT(*) FROM knowledge_surrogates WHERE client_id = ? AND chat_message_id = ?",
        (client_id, answer["id"]),
    ) == 1
    searched = client.post(
        f"/api/v1/clients/{client_id}/knowledge/search",
        json={"prompt": "青瓦七号记忆"},
    )
    assert searched.status_code == 200, searched.text
    assert all(hit.get("title") != "青瓦七号记忆" for hit in searched.json()["hits"])


def test_citation_reauthorization_rejects_version_scope_and_client_drift(monkeypatch, tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "当前客户")
    source = tmp_path / "current" / "same-name.md"
    source.parent.mkdir()
    source.write_text("# 当前客户资料\n当前客户预算按月拆解。", encoding="utf-8")
    _import_files(client, client_id, [source])
    monkeypatch.setattr(client.app.state.app_state.ai, "generate_raw_evidence_response", _successful_answer)
    answered = client.post(
        f"/api/v1/clients/{client_id}/workspace/chat",
        json={"prompt": "当前客户的预算节奏是什么？"},
    )
    assert answered.status_code == 200, answered.text
    answer = answered.json()
    assert answer["evidence"]
    db = client.app.state.app_state.db
    cited_id = str(answer["evidence"][0]["documentId"])
    cited = db.fetchone(
        """
        SELECT kd.id AS knowledge_document_id, kd.document_id, vd.id AS v2_document_id
          FROM knowledge_documents kd
          JOIN v2_documents vd ON vd.document_id = kd.document_id
         WHERE kd.client_id = ? AND (kd.id = ? OR kd.document_id = ?)
        """,
        (client_id, cited_id, cited_id),
    )
    assert cited is not None

    def _assert_invalidated() -> None:
        fetched = client.get(f"/api/v1/clients/{client_id}/workspace/chat/messages/{answer['id']}")
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["failureReason"] == "source_evidence_invalidated"
        assert fetched.json()["evidence"] == []

    db.execute(
        "UPDATE knowledge_documents SET lifecycle_status = 'superseded' WHERE id = ?",
        (str(cited["knowledge_document_id"]),),
    )
    _assert_invalidated()
    db.execute(
        "UPDATE knowledge_documents SET lifecycle_status = 'current' WHERE id = ?",
        (str(cited["knowledge_document_id"]),),
    )

    receipt = db.fetchone(
        "SELECT sandbox_id, org_id FROM source_registry WHERE client_id = ? AND raw_reference = ?",
        (client_id, str(cited["v2_document_id"])),
    )
    assert receipt is not None
    for column, bad_value in (("sandbox_id", "sbx_other"), ("org_id", "org_other")):
        db.execute(
            f"UPDATE source_registry SET {column} = ? WHERE client_id = ? AND raw_reference = ?",
            (bad_value, client_id, str(cited["v2_document_id"])),
        )
        _assert_invalidated()
        db.execute(
            f"UPDATE source_registry SET {column} = ? WHERE client_id = ? AND raw_reference = ?",
            (str(receipt[column] or ""), client_id, str(cited["v2_document_id"])),
        )

    other_client_id = _create_client(client, "同名文件的另一客户")
    other_source = tmp_path / "other" / "same-name.md"
    other_source.parent.mkdir()
    other_source.write_text("# 另一客户资料\n另一客户预算按季度复盘。", encoding="utf-8")
    _import_files(client, other_client_id, [other_source])
    other_row = db.fetchone(
        "SELECT document_id FROM knowledge_documents WHERE client_id = ? LIMIT 1",
        (other_client_id,),
    )
    assert other_row is not None
    other_document_id = str(other_row["document_id"])
    cross_client_evidence = [dict(item, documentId=other_document_id) for item in answer["evidence"]]
    db.execute(
        "UPDATE chat_messages SET evidence_json = ? WHERE id = ?",
        (json.dumps(cross_client_evidence, ensure_ascii=False), answer["id"]),
    )
    _assert_invalidated()
