from __future__ import annotations

import json
from pathlib import Path

import app.main as app_main
import app.services.local_model_optimizer as optimizer
from app.services.analysis_context import (
    build_client_page_context_pack,
    build_event_line_page_context_pack,
    build_project_flow_page_context_pack,
    build_project_module_page_context_pack,
    build_task_page_context_pack,
)
from app.services.data_center_access import DataCenterAccessContext
from app.services.data_center_ingest import ingest_task_by_id
from app.services.local_model_optimizer import (
    TASK_TYPE_DOCUMENT_CARD,
    TASK_TYPE_PATH_OPTIMIZATION,
    enqueue_local_model_optimization_tasks,
    run_due_local_model_tasks,
)
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID
from tests.test_workspace_chat_legacy_value_recovery import (
    _create_client,
    _make_client,
    _wait_for_knowledge,
)


_BUSINESS_CATEGORIES = {
    "项目与业务",
    "品牌与传播",
    "财务与筹款",
    "组织与战略",
    "其他资料",
    "战略陪伴",
}


def test_folder_import_builds_directory_index_and_readable_assets(tmp_path: Path) -> None:
    """文件从前台导入后，必须贯通原件、目录、索引、分块和事实入口。"""

    client = _make_client(tmp_path)
    client_id = _create_client(client, "知识高速公路导入客户")
    root = tmp_path / "knowledge-source"
    nested = root / "项目资料"
    nested.mkdir(parents=True)
    (nested / "推进纪要.md").write_text(
        "# 项目推进纪要\n示例仁慈基金会的预算为50万元。本周推进捐赠人沟通与阶段里程碑确认。",
        encoding="utf-8",
    )
    (nested / "品牌传播.txt").write_text(
        "传播计划围绕品牌故事、媒体合作与公众号节奏展开。",
        encoding="utf-8",
    )
    (nested / "不支持的原始附件.bin").write_bytes(b"unsupported-test-fixture")

    imported = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "folder", "paths": [str(root)]},
    )
    assert imported.status_code == 200, imported.text
    assert sum(item["importedCount"] for item in imported.json()) == 0
    assert sum(item["queuedCount"] for item in imported.json()) == 2
    assert sum(item["unsupportedCount"] for item in imported.json()) == 1
    status = _wait_for_knowledge(client, client_id)
    assert status["lastJobStatus"] == "completed", status

    response = client.get(f"/api/v1/clients/{client_id}/workspace")
    assert response.status_code == 200, response.text
    payload = response.json()
    knowledge = payload["knowledgeStatus"]
    assert knowledge["totalDocuments"] == 2
    assert knowledge["totalChunks"] >= 2
    assert knowledge["surrogateCount"] == 2
    assert knowledge["reclassifiedDocumentCount"] == 2
    assert knowledge["pendingJobs"] == 0
    assert knowledge["runningJobs"] == 0
    assert any(
        item["jobType"] == "ingest_import" and item["status"] == "completed"
        for item in payload["knowledgeJobs"]
    )
    # A reload must project the persisted import counters instead of silently
    # replacing them with ImportRecord defaults.  queuedCount is recovered from
    # the durable ingest job because imports deliberately stores only terminal
    # counters.
    assert payload["imports"][0]["queuedCount"] == 2
    assert payload["imports"][0]["unsupportedCount"] == 1
    assert payload["imports"][0]["duplicateCount"] == 0
    assert payload["imports"][0]["versionUpgradeCount"] == 0

    # “资料库”是唯一物理入口；业务分类保留在逻辑目录，不能退化为真实搬文件。
    assert {folder["label"] for folder in payload["folders"]} == {"资料库"}
    assert len(payload["documentCards"]) == 2
    for card in payload["documentCards"]:
        assert card["chunkCount"] >= 1
        assert card["primaryCategory"] in _BUSINESS_CATEGORIES
        assert card["logicalCategory"] in _BUSINESS_CATEGORIES
        assert Path(card["surrogateMdPath"]).exists()
        assert Path(card["sourcePath"]).exists()

    # 客观事实进入事实层；不能只完成向量化而没有可验证的结构化沉淀。
    fact = client.app.state.app_state.db.fetchone(
        "SELECT subject_text, attribute, value_text, source_v2_document_id "
        "FROM atomic_facts WHERE client_id = ? AND status = 'active'",
        (client_id,),
    )
    assert fact is not None
    assert fact["subject_text"] == "示例仁慈基金会"
    assert fact["attribute"] == "预算"
    assert fact["value_text"] == "50万元"
    assert fact["source_v2_document_id"]


def test_rebuild_backfills_logical_mapping_without_moving_source(tmp_path: Path) -> None:
    """旧资料缺少逻辑目录时可以重建，但原件路径保持不变。"""

    client = _make_client(tmp_path)
    client_id = _create_client(client, "历史知识回填客户")
    source = tmp_path / "legacy-org-intro.md"
    source.write_text(
        "# 机构介绍\n示例公益行重点关注山区儿童教育、捐赠人沟通和项目推进。",
        encoding="utf-8",
    )
    imported = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "file", "paths": [str(source)]},
    )
    assert imported.status_code == 200, imported.text
    assert _wait_for_knowledge(client, client_id)["surrogateCount"] == 1

    db = client.app.state.app_state.db
    original_row = db.fetchone("SELECT path FROM documents WHERE client_id = ?", (client_id,))
    assert original_row is not None
    original_path = str(original_row["path"] or "")
    db.execute(
        "DELETE FROM logical_file_mappings WHERE knowledge_document_id IN "
        "(SELECT id FROM knowledge_documents WHERE client_id = ?)",
        (client_id,),
    )
    db.execute(
        """
        UPDATE knowledge_documents
           SET current_human_path = NULL,
               human_folder_category = NULL,
               reclassified_at = NULL,
               reclass_reason = '',
               reclass_confidence = classification_confidence
         WHERE client_id = ?
        """,
        (client_id,),
    )

    rebuilt = client.post(f"/api/v1/clients/{client_id}/knowledge/rebuild")
    assert rebuilt.status_code == 200, rebuilt.text
    assert _wait_for_knowledge(client, client_id)["reclassifiedDocumentCount"] == 1
    workspace = client.get(f"/api/v1/clients/{client_id}/workspace").json()
    assert workspace["recentReclassEvents"]
    assert workspace["documentCards"][0]["logicalCategory"] in _BUSINESS_CATEGORIES
    rebuilt_row = db.fetchone("SELECT path FROM documents WHERE client_id = ?", (client_id,))
    assert rebuilt_row is not None
    assert str(rebuilt_row["path"] or "") == original_path


def test_orphan_task_is_recorded_but_never_enters_memory(tmp_path: Path) -> None:
    """引用不存在客户的任务必须可审计地跳过，不能成为跨项目幽灵记忆。"""

    client = _make_client(tmp_path)
    db = client.app.state.app_state.db
    db.execute(
        """
        INSERT INTO tasks(
            id, title, description, status, priority, list_id, client_id, event_line_id,
            ddl, due_date, duration_minutes, owner_name, source_type, source_id,
            tags_json, tag_ids_json, created_at, updated_at
        ) VALUES(
            'task_orphan_client', '孤儿客户任务', '引用的客户已经不存在。',
            'todo', 'medium', 'list-0', 'client_missing_for_ingest', NULL,
            '本周', NULL, 60, '顾源源', 'manual', NULL, '[]', '[]',
            '2026-05-06T10:00:00', '2026-05-06T10:00:00'
        )
        """
    )

    result = ingest_task_by_id(db, client.app.state.app_state.data_dir, "task_orphan_client")
    assert result is not None
    assert result["status"] == "skipped_orphan_client"
    event = db.fetchone(
        "SELECT status, document_id FROM data_center_ingest_events "
        "WHERE source_type = 'task' AND source_id = ?",
        ("task_orphan_client",),
    )
    assert event is not None
    assert event["status"] == "skipped_orphan_client"
    assert event["document_id"] is None
    assert db.scalar(
        "SELECT COUNT(1) FROM documents WHERE origin_id = ?", ("task_orphan_client",)
    ) == 0


def test_event_line_snapshot_reads_attachment_parse_result(tmp_path: Path) -> None:
    """事件线报告消费解析结果，而不是只显示一个可点击的空附件。"""

    client = _make_client(tmp_path)
    client_id = _create_client(client, "事件线解析链路测试客户")
    line = client.post(
        "/api/v1/event-lines",
        json={"name": "教师赋能复盘线", "kind": "project_line", "primaryClientId": client_id},
    )
    assert line.status_code == 200, line.text
    event_line_id = line.json()["id"]
    task = client.post(
        "/api/v1/tasks",
        json={
            "title": "整理教师赋能会议纪要",
            "priority": "high",
            "listId": "list-0",
            "clientId": client_id,
            "eventLineId": event_line_id,
        },
    )
    assert task.status_code == 200, task.text

    state = client.app.state.app_state
    timestamp = app_main.now_iso()
    source = state.data_dir / "fixtures" / "教师赋能会议纪要.md"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("# 会议纪要\n确认先完善项目设计，再推进下一轮陪伴。", encoding="utf-8")
    document_id = "doc_event_line_snapshot_parse"
    state.db.execute(
        """
        INSERT INTO documents(
            id, client_id, folder_id, title, path, original_source_path, kind,
            source, excerpt, tags_json, created_at
        ) VALUES(?, ?, NULL, ?, ?, ?, 'md', 'task_attachment', ?, ?, ?)
        """,
        (
            document_id,
            client_id,
            "教师赋能会议纪要",
            str(source),
            str(source),
            "教师赋能会议纪要已经完成解析。",
            json.dumps(["会议纪要"], ensure_ascii=False),
            timestamp,
        ),
    )
    state.db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, chunk_count, section_count, imported_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, 'md', 'ready', ?, 3, 2, ?, ?)
        """,
        (
            "v2_doc_event_line_snapshot_parse",
            client_id,
            document_id,
            str(source),
            str(source),
            source.name,
            "会议确认先完善教师项目设计，再推进下一轮陪伴与资料补齐。",
            timestamp,
            timestamp,
        ),
    )
    state.db.execute(
        """
        INSERT INTO task_attachments(
            id, task_id, client_id, event_line_id, document_id, title, path,
            kind, source, size_bytes, created_at
        ) VALUES(?, ?, ?, NULL, ?, ?, ?, 'md', 'task_attachment', ?, ?)
        """,
        (
            "tatt_event_line_snapshot_parse",
            task.json()["id"],
            client_id,
            document_id,
            source.name,
            str(source),
            source.stat().st_size,
            timestamp,
        ),
    )

    snapshot = client.get(f"/api/v1/event-lines/{event_line_id}/report-snapshot")
    assert snapshot.status_code == 200, snapshot.text
    attachment = snapshot.json()["attachments"][0]
    assert attachment["documentId"] == document_id
    assert attachment["sourceKind"] == "task_attachment"
    assert attachment["openUrl"] == attachment["downloadUrl"]
    assert attachment["parseStatus"] == "ready"
    assert "完善教师项目设计" in attachment["parsedPreview"]
    assert attachment["chunkCount"] == 3
    assert attachment["sectionCount"] == 2


class _FakeOptimizerAi:
    def __init__(self) -> None:
        self.calls: list[object] = []

    def _qwen_generate(self, _prompt: str, _system: str, schema: object, **_kwargs: object):
        self.calls.append(schema)
        if schema is optimizer._DOCUMENT_PATH_SCHEMA:
            return {
                "virtual_path": "示例仁慈基金会/项目报告/云南调研/对外提交",
                "classification_tags": ["项目报告", "云南调研"],
                "recommended_owner": "益语智库",
                "recommended_project": "云南儿童资助研究",
                "confidence": 0.86,
                "reason": "正文和标题共同支持该虚拟归类。",
                "evidence": ["云南", "项目报告"],
            }
        return {
            "title": "云南儿童资助项目报告",
            "purpose": "支撑示例仁慈基金会理解项目进展与后续协作重点。",
            "audience": "示例仁慈基金会项目负责人",
            "project_context": "云南儿童资助研究项目的对外报告。",
            "key_topics": ["项目进展", "成果证据"],
            "good_questions": ["这份报告能证明什么价值？"],
            "keywords": ["示例仁慈基金会", "云南"],
            "summary": "报告呈现项目进展、主要发现和合作价值。",
            "risk_notes": "需保持对外口径一致。",
        }


def test_ai_card_and_virtual_directory_never_move_original_file(tmp_path: Path) -> None:
    """AI 可增加可复用理解和虚拟目录，但没有权力移动真实原件。"""

    client = _make_client(tmp_path)
    client_id = _create_client(client, "示例仁慈基金会")
    source = tmp_path / "云南儿童资助项目报告.txt"
    source.write_text("云南儿童资助项目进展、成果证据、合作价值和后续风险。", encoding="utf-8")
    imported = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "file", "paths": [str(source)]},
    )
    assert imported.status_code == 200, imported.text
    _wait_for_knowledge(client, client_id)
    db = client.app.state.app_state.db
    row = db.fetchone(
        """
        SELECT kd.id AS knowledge_document_id, d.id AS document_id, d.path
          FROM knowledge_documents kd
          JOIN documents d ON d.id = kd.document_id
         WHERE kd.client_id = ?
        """,
        (client_id,),
    )
    assert row is not None
    original_path = str(row["path"])
    enqueue_local_model_optimization_tasks(
        db,
        client_id=client_id,
        document_ids=[str(row["knowledge_document_id"])],
        task_types=[TASK_TYPE_DOCUMENT_CARD, TASK_TYPE_PATH_OPTIMIZATION],
        model_profile_id="local_text_deep",
        model_name="qwen3:32b",
    )
    ai = _FakeOptimizerAi()
    result = run_due_local_model_tasks(
        db,
        ai,
        settings={"enabled": True, "cooldownSecondsPerTask": 0},
        force=True,
        batch_size=2,
    )

    assert result["processed"] == 2, result
    assert len(ai.calls) == 2
    assert db.fetchone(
        "SELECT purpose FROM document_cards WHERE knowledge_document_id = ?",
        (row["knowledge_document_id"],),
    )["purpose"].startswith("支撑示例仁慈基金会")
    path = db.fetchone(
        "SELECT virtual_path, apply_status FROM document_path_optimizations "
        "WHERE knowledge_document_id = ?",
        (row["knowledge_document_id"],),
    )
    assert path["virtual_path"] == "示例仁慈基金会/项目报告/云南调研/对外提交"
    assert path["apply_status"] == "applied"
    current_row = db.fetchone("SELECT path FROM documents WHERE id = ?", (row["document_id"],))
    assert current_row is not None
    assert str(current_row["path"] or "") == original_path


def test_all_page_context_consumers_share_one_authorized_document_highway(tmp_path: Path) -> None:
    """五类功能消费者必须复用同一授权资料干线，缺少授权时继续失败关闭。"""

    client = _make_client(tmp_path)
    client_id = _create_client(client, "知识干线消费者客户")
    source = tmp_path / "项目事实资料.md"
    source.write_text(
        "# 项目事实资料\n项目负责人是李老师，计划在五月完成教师赋能复盘。",
        encoding="utf-8",
    )
    imported = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "file", "paths": [str(source)]},
    )
    assert imported.status_code == 200, imported.text
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"

    line = client.post(
        "/api/v1/event-lines",
        json={"name": "教师赋能推进线", "kind": "project_line", "primaryClientId": client_id},
    )
    assert line.status_code == 200, line.text
    event_line_id = line.json()["id"]
    task = client.post(
        "/api/v1/tasks",
        json={
            "title": "完成教师赋能复盘",
            "priority": "high",
            "listId": "list-0",
            "clientId": client_id,
            "eventLineId": event_line_id,
        },
    )
    assert task.status_code == 200, task.text
    task_id = task.json()["id"]

    state = client.app.state.app_state
    timestamp = app_main.now_iso()
    module_id = "pmodule_document_highway_consumer"
    flow_id = "pflow_document_highway_consumer"
    state.db.execute(
        """
        INSERT INTO project_modules(
            id, client_id, name, owner_name, created_at, updated_at
        ) VALUES(?, ?, '教师赋能模块', '李老师', ?, ?)
        """,
        (module_id, client_id, timestamp, timestamp),
    )
    state.db.execute(
        """
        INSERT INTO project_flows(
            id, client_id, module_id, name, description, scenario, trigger_condition,
            steps_json, inputs_json, outputs_json, collaborators_json, risk_points_json,
            created_at, updated_at
        ) VALUES(?, ?, ?, '教师赋能复盘流程', '从资料到复盘结论', '周复盘', '本周结束',
                 '[]', '[]', '[]', '[]', '[]', ?, ?)
        """,
        (flow_id, client_id, module_id, timestamp, timestamp),
    )

    access = DataCenterAccessContext(
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        role="ceo",
    )
    builders = (
        lambda ctx: build_client_page_context_pack(
            state.db,
            data_dir=state.data_dir,
            client_id=client_id,
            prompt="项目负责人是谁？",
            access_context=ctx,
        ),
        lambda ctx: build_task_page_context_pack(
            state.db,
            data_dir=state.data_dir,
            task_id=task_id,
            prompt="完成这项任务需要哪些资料？",
            access_context=ctx,
        ),
        lambda ctx: build_event_line_page_context_pack(
            state.db,
            data_dir=state.data_dir,
            event_line_id=event_line_id,
            prompt="这条事件线当前进展如何？",
            access_context=ctx,
        ),
        lambda ctx: build_project_module_page_context_pack(
            state.db,
            data_dir=state.data_dir,
            module_id=module_id,
            prompt="这个模块的负责人和计划是什么？",
            access_context=ctx,
        ),
        lambda ctx: build_project_flow_page_context_pack(
            state.db,
            data_dir=state.data_dir,
            flow_id=flow_id,
            prompt="这个流程如何完成复盘？",
            access_context=ctx,
        ),
    )

    for build in builders:
        authorized_pack = build(access)
        assert any(item.get("title") == source.name for item in authorized_pack.relatedDocuments)
        denied_pack = build(None)
        # 页面可以保留自身的任务/事件线快照，但无权访问的客户原件不得混入。
        assert not any(item.get("title") == source.name for item in denied_pack.relatedDocuments)
