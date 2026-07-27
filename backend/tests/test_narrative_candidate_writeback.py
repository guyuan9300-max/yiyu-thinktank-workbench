from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app
from app.services.data_center_access import DataCenterAccessContext
from app.services.narrative_generator import upsert_commitments_from_narrative
from app.services.narrative_mirror_access import (
    current_narrative_input_fingerprints,
    save_narrative_mirror,
)


NOW = "2026-07-19T08:00:00+00:00"


def _make_client(tmp_path: Path) -> tuple[TestClient, str]:
    client = TestClient(create_app(tmp_path / "data"))
    client.__enter__()
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "叙事候选边界客户",
            "alias": "候选边界",
            "domain": "测试",
            "type": "内部陪伴",
            "intro": "只验证 AI 建议与正式事实的边界",
            "stage": "推进中",
        },
    )
    assert response.status_code == 200, response.text
    return client, str(response.json()["id"])


def _workspace_ids(client: TestClient, client_id: str) -> tuple[str, str]:
    row = client.app.state.app_state.db.fetchone(
        """SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
           FROM clients c JOIN sandboxes s ON s.id = c.sandbox_id WHERE c.id = ?""",
        (client_id,),
    )
    assert row is not None
    return str(row["sandbox_id"]), str(row["organization_id"])


def _mark_mirror_as_verified(client: TestClient, client_id: str) -> None:
    sandbox_id, organization_id = _workspace_ids(client, client_id)
    db = client.app.state.app_state.db
    operator = db.fetchone("SELECT id FROM operators ORDER BY created_at LIMIT 1")
    mirror = db.fetchone(
        "SELECT record_json, source FROM client_narrative_local_mirror WHERE client_id = ?",
        (client_id,),
    )
    assert operator is not None
    assert mirror is not None
    access_context = DataCenterAccessContext(
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        viewer_user_id=str(operator["id"]),
        role="admin",
    )
    fingerprints = current_narrative_input_fingerprints(
        db,
        client_id=client_id,
        access_context=access_context,
    )
    assert save_narrative_mirror(
        db,
        client_id=client_id,
        record=json.loads(str(mirror["record_json"])),
        source=str(mirror["source"]),
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        mirrored_at=NOW,
        source_dependencies=[],
        input_manifest=fingerprints.input_manifest,
        methodology_fingerprint=fingerprints.methodology,
        access_context=access_context,
    )


def _default_list_id(client: TestClient) -> str:
    row = client.app.state.app_state.db.fetchone(
        "SELECT id FROM task_lists ORDER BY rowid ASC LIMIT 1"
    )
    assert row is not None
    return str(row["id"])


def _candidate_dimensions(*, status: str = "fulfilled") -> dict[str, dict[str, object]]:
    return {
        "next_steps": {
            "narrative": "下一步需要确认，而不是由模型直接宣布为正式承诺。",
            "confidence": "high",
            "confidenceReason": "测试证据",
            "references": [{"sourceType": "document", "sourceId": "doc-test"}],
            "dataLayerGap": "",
            "openClarifications": [],
            "structuredTodos": [
                {
                    "title": "由项目负责人确认下一阶段计划",
                    "committer": "项目负责人",
                    "recipient": "益语顾问",
                    "deadline": "2026-07-31",
                    "commitmentType": "decision",
                    "status": status,
                }
            ],
        }
    }


def _install_verified_candidate(client: TestClient, client_id: str) -> dict:
    db = client.app.state.app_state.db
    record = {
        "id": f"candidate-{client_id}",
        "clientId": client_id,
        "rev": 1,
        "generator": "test",
        "generatedAt": NOW,
        "modelName": "test-model",
        "dimensions": [
            {"dimension": name, **value}
            for name, value in _candidate_dimensions().items()
        ],
        "overallConfidence": 0.8,
        "openClarificationsCount": 0,
    }
    db.execute(
        """INSERT INTO client_narrative_local_mirror(
               client_id, rev, generator, model_name, generated_at,
               overall_confidence, open_clarifications_count, record_json, source, mirrored_at
           ) VALUES (?, 1, 'test', 'test-model', ?, 0.8, 0, ?, 'local-only', ?)""",
        (client_id, NOW, json.dumps(record, ensure_ascii=False), NOW),
    )
    _mark_mirror_as_verified(client, client_id)
    response = client.get(f"/api/v1/clients/{client_id}/todos/unified")
    assert response.status_code == 200, response.text
    return next(
        item
        for item in response.json()["todos"]
        if item["source"] == "narrative_candidate"
    )


def test_narrative_candidate_is_visible_but_never_becomes_a_commitment(tmp_path: Path) -> None:
    client, client_id = _make_client(tmp_path)
    try:
        db = client.app.state.app_state.db
        sandbox_id, _organization_id = _workspace_ids(client, client_id)
        record = {
            "id": "candidate-record",
            "clientId": client_id,
            "rev": 1,
            "generator": "test",
            "generatedAt": NOW,
            "modelName": "test-model",
            "dimensions": [
                {"dimension": name, **value}
                for name, value in _candidate_dimensions().items()
            ],
            "overallConfidence": 0.8,
            "openClarificationsCount": 0,
        }
        db.execute(
            """INSERT INTO client_narrative_local_mirror(
                   client_id, rev, generator, model_name, generated_at,
                   overall_confidence, open_clarifications_count, record_json, source, mirrored_at
               ) VALUES (?, 1, 'test', 'test-model', ?, 0.8, 0, ?, 'local-only', ?)""",
            (client_id, NOW, json.dumps(record, ensure_ascii=False), NOW),
        )
        _mark_mirror_as_verified(client, client_id)

        response = client.get(f"/api/v1/clients/{client_id}/todos/unified")
        assert response.status_code == 200, response.text
        payload = response.json()
        candidate = next(item for item in payload["todos"] if item["source"] == "narrative_candidate")
        assert candidate["status"] == "candidate"
        assert "尚未人工确认" in candidate["description"]
        assert payload["by_source"]["narrative_candidate"] == 1
        assert db.scalar("SELECT COUNT(*) FROM commitments WHERE client_id = ?", (client_id,)) == 0

        dismissed = client.post(
            f"/api/v1/clients/{client_id}/todos/{candidate['id']}/dismiss",
            json={"action": "complete"},
        )
        assert dismissed.status_code == 200, dismissed.text
        dismissed_again = client.post(
            f"/api/v1/clients/{client_id}/todos/{candidate['id']}/dismiss",
            json={"action": "complete"},
        )
        assert dismissed_again.status_code == 200, dismissed_again.text
        refreshed = client.get(f"/api/v1/clients/{client_id}/todos/unified").json()
        assert refreshed["by_source"]["narrative_candidate"] == 0
        assert db.scalar("SELECT COUNT(*) FROM commitments WHERE client_id = ?", (client_id,)) == 0
        assert db.scalar(
            "SELECT COUNT(*) FROM narrative_suggestion_log WHERE client_id = ? AND action = 'completed'",
            (client_id,),
        ) == 1
        list_id = _default_list_id(client)
        rejected_promotion = client.post(
            "/api/v1/tasks",
            json={
                "title": "已完成候选不可再次转任务",
                "desc": "第一终态必须保持稳定",
                "priority": "normal",
                "listId": str(list_id),
                "clientId": client_id,
                "ddl": "2026-07-31",
                "ownerName": "项目负责人",
                "collaboratorIds": [],
                "tagIds": [],
                "sourceType": "narrative_candidate",
                "sourceId": candidate["raw_id"],
            },
        )
        assert rejected_promotion.status_code == 409, rejected_promotion.text
        assert sandbox_id
    finally:
        client.__exit__(None, None, None)


def test_narrative_candidate_promotion_creates_one_traceable_task_and_one_receipt(tmp_path: Path) -> None:
    client, client_id = _make_client(tmp_path)
    try:
        db = client.app.state.app_state.db
        record = {
            "id": "candidate-promotion-record",
            "clientId": client_id,
            "rev": 1,
            "generator": "test",
            "generatedAt": NOW,
            "modelName": "test-model",
            "dimensions": [
                {"dimension": name, **value}
                for name, value in _candidate_dimensions().items()
            ],
            "overallConfidence": 0.8,
            "openClarificationsCount": 0,
        }
        db.execute(
            """INSERT INTO client_narrative_local_mirror(
                   client_id, rev, generator, model_name, generated_at,
                   overall_confidence, open_clarifications_count, record_json, source, mirrored_at
               ) VALUES (?, 1, 'test', 'test-model', ?, 0.8, 0, ?, 'local-only', ?)""",
            (client_id, NOW, json.dumps(record, ensure_ascii=False), NOW),
        )
        _mark_mirror_as_verified(client, client_id)
        candidate = next(
            item
            for item in client.get(f"/api/v1/clients/{client_id}/todos/unified").json()["todos"]
            if item["source"] == "narrative_candidate"
        )
        list_id = _default_list_id(client)
        assert list_id
        payload = {
            "title": "人工确认后的任务",
            "desc": "保留叙事候选的稳定来源，只有这次用户操作才产生正式任务。",
            "priority": "normal",
            "listId": str(list_id),
            "clientId": client_id,
            "ddl": "2026-07-31",
            "ownerName": "项目负责人",
            "collaboratorIds": [],
            "tagIds": [],
            "sourceType": "narrative_candidate",
            "sourceId": candidate["raw_id"],
        }

        created = client.post("/api/v1/tasks", json=payload)
        assert created.status_code == 200, created.text
        task_id = created.json()["id"]
        assert created.json()["sourceType"] == "narrative_candidate"
        assert created.json()["sourceId"] == candidate["raw_id"]

        retried = client.post("/api/v1/tasks", json={**payload, "title": "重试不应创建第二条任务"})
        assert retried.status_code == 200, retried.text
        assert retried.json()["id"] == task_id
        assert db.scalar(
            """SELECT COUNT(*) FROM tasks
                 WHERE client_id = ? AND source_type = 'narrative_candidate' AND source_id = ?""",
            (client_id, candidate["raw_id"]),
        ) == 1
        assert db.scalar(
            """SELECT COUNT(*) FROM narrative_suggestion_log
                 WHERE client_id = ? AND fingerprint = ? AND action = 'promoted'""",
            (client_id, candidate["raw_id"]),
        ) == 1
        refreshed = client.get(f"/api/v1/clients/{client_id}/todos/unified").json()
        assert refreshed["by_source"]["narrative_candidate"] == 0
    finally:
        client.__exit__(None, None, None)


def test_narrative_candidate_task_requires_client_and_stable_source(tmp_path: Path) -> None:
    client, _client_id = _make_client(tmp_path)
    try:
        db = client.app.state.app_state.db
        list_id = _default_list_id(client)
        response = client.post(
            "/api/v1/tasks",
            json={
                "title": "缺少候选来源的任务",
                "desc": "应关闭失败",
                "priority": "normal",
                "listId": str(list_id),
                "ddl": "2026-07-31",
                "ownerName": "项目负责人",
                "collaboratorIds": [],
                "tagIds": [],
                "sourceType": "narrative_candidate",
            },
        )
        assert response.status_code == 422, response.text
        assert db.scalar("SELECT COUNT(*) FROM tasks WHERE title = '缺少候选来源的任务'") == 0

        forged = client.post(
            "/api/v1/tasks",
            json={
                "title": "伪造候选来源",
                "desc": "当前叙事镜像中不存在",
                "priority": "normal",
                "listId": str(list_id),
                "clientId": _client_id,
                "ddl": "2026-07-31",
                "ownerName": "项目负责人",
                "collaboratorIds": [],
                "tagIds": [],
                "sourceType": "narrative_candidate",
                "sourceId": "not-a-real-candidate",
            },
        )
        assert forged.status_code == 409, forged.text
        assert db.scalar("SELECT COUNT(*) FROM tasks WHERE title = '伪造候选来源'") == 0
    finally:
        client.__exit__(None, None, None)


def test_regenerate_keeps_existing_commitment_unchanged_and_marks_candidate_only(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, client_id = _make_client(tmp_path)
    try:
        db = client.app.state.app_state.db
        db.execute(
            """INSERT INTO commitments(
                   id, client_id, committer, recipient, commitment_type, content,
                   deadline, status, related_term_ids_json, source_type, source_id,
                   fulfilled_at, created_at, updated_at
               ) VALUES('commit-existing', ?, '项目负责人', '益语顾问', 'decision',
                        '由项目负责人确认下一阶段计划', '2026-07-31', 'pending', '[]',
                        'human_confirmed', 'manual-test', NULL, ?, ?)""",
            (client_id, NOW, NOW),
        )

        import app.services.narrative_collector as collector
        import app.services.narrative_generator as generator

        monkeypatch.setattr(
            collector,
            "collect_client_fact_bundle",
            lambda *args, **kwargs: SimpleNamespace(
                client_id=client_id,
                client_name="叙事候选边界客户",
                client_alias="候选边界",
                business_context=(),
                shared_source_registry_ids=(),
            ),
        )
        monkeypatch.setattr(
            generator,
            "generate_narrative_dimensions",
            lambda *args, **kwargs: (_candidate_dimensions(status="fulfilled"), 0.8, "test-model"),
        )
        monkeypatch.setattr(generator, "compute_data_layer_gaps", lambda bundle: [])
        monkeypatch.setattr(
            generator,
            "bundle_summary_for_debug",
            lambda bundle: {
                "personCount": 1,
                "timeAnchorCount": 1,
                "moneyAnchorCount": 0,
                "atomicAttrCount": 1,
                "eventLineCount": 1,
                "activityCount": 1,
                "taskCount": 1,
                "documentCount": 1,
            },
        )

        response = client.post(
            f"/api/v1/clients/{client_id}/narrative/regenerate",
            json={"trigger": "test"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["structuredTodoWriteback"] == "candidate_only"
        commitment = db.fetchone(
            "SELECT status, source_type, source_id FROM commitments WHERE id = 'commit-existing'"
        )
        assert commitment is not None
        assert commitment["status"] == "pending"
        assert commitment["source_type"] == "human_confirmed"
        assert commitment["source_id"] == "manual-test"
        assert db.scalar("SELECT COUNT(*) FROM commitments WHERE client_id = ?", (client_id,)) == 1
    finally:
        client.__exit__(None, None, None)


def test_local_narrative_regenerate_never_reports_success_without_a_durable_mirror(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, client_id = _make_client(tmp_path)
    try:
        import app.services.narrative_collector as collector
        import app.services.narrative_generator as generator
        import app.services.narrative_mirror_access as mirror_access

        monkeypatch.setattr(
            collector,
            "collect_client_fact_bundle",
            lambda *args, **kwargs: SimpleNamespace(
                client_id=client_id,
                client_name="叙事落库回执客户",
                client_alias="落库回执",
                business_context=(),
                shared_source_registry_ids=(),
            ),
        )
        monkeypatch.setattr(
            generator,
            "generate_narrative_dimensions",
            lambda *args, **kwargs: (_candidate_dimensions(status="pending"), 0.8, "test-model"),
        )
        monkeypatch.setattr(generator, "compute_data_layer_gaps", lambda bundle: [])
        monkeypatch.setattr(
            generator,
            "bundle_summary_for_debug",
            lambda bundle: {
                "personCount": 1,
                "timeAnchorCount": 1,
                "moneyAnchorCount": 0,
                "atomicAttrCount": 1,
                "eventLineCount": 1,
                "activityCount": 1,
                "taskCount": 1,
                "documentCount": 1,
            },
        )

        def fail_mirror(*_args, **_kwargs) -> None:
            raise RuntimeError("forced_mirror_failure")

        monkeypatch.setattr(mirror_access, "save_narrative_mirror", fail_mirror)

        response = client.post(
            f"/api/v1/clients/{client_id}/narrative/regenerate",
            json={"trigger": "test"},
        )
        assert response.status_code == 503, response.text
        assert "本地叙事未能可靠保存" in str(response.json().get("detail") or "")
        assert client.app.state.app_state.db.scalar(
            "SELECT COUNT(1) FROM client_narrative_local_mirror WHERE client_id=?",
            (client_id,),
        ) == 0
    finally:
        client.__exit__(None, None, None)


def test_legacy_narrative_commitment_writer_requires_user_confirmation_receipt(tmp_path: Path) -> None:
    client, client_id = _make_client(tmp_path)
    try:
        db = client.app.state.app_state.db
        sandbox_id, organization_id = _workspace_ids(client, client_id)
        dims = _candidate_dimensions(status="pending")

        blocked = upsert_commitments_from_narrative(
            db,
            client_id,
            dims,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
        )
        assert blocked["inserted"] == 0
        assert blocked["blocked_unconfirmed"] == 1
        assert db.scalar("SELECT COUNT(1) FROM commitments WHERE client_id = ?", (client_id,)) == 0

        confirmed = upsert_commitments_from_narrative(
            db,
            client_id,
            dims,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            confirmed_by_user=True,
            confirmation_receipt_id="confirmation_receipt_001",
        )
        assert confirmed["inserted"] == 1
        row = db.fetchone(
            "SELECT source_type, source_id FROM commitments WHERE client_id = ?",
            (client_id,),
        )
        assert row is not None
        assert str(row["source_type"]) == "narrative_user_confirmed"
        assert str(row["source_id"]) == "confirmation_receipt_001"
    finally:
        client.__exit__(None, None, None)


def test_sixteen_concurrent_candidate_promotions_create_exactly_one_task_and_receipt(
    tmp_path: Path,
) -> None:
    client, client_id = _make_client(tmp_path)
    try:
        candidate = _install_verified_candidate(client, client_id)
        db = client.app.state.app_state.db
        payload = {
            "title": "并发也只能创建一次",
            "desc": "候选校验、正式任务与终态回执必须串行。",
            "priority": "normal",
            "listId": _default_list_id(client),
            "clientId": client_id,
            "ddl": "2026-07-31",
            "ownerName": "项目负责人",
            "collaboratorIds": [],
            "tagIds": [],
            "sourceType": "narrative_candidate",
            "sourceId": candidate["raw_id"],
        }

        with ThreadPoolExecutor(max_workers=16) as pool:
            responses = list(
                pool.map(
                    lambda index: client.post(
                        "/api/v1/tasks",
                        json={**payload, "title": f"并发也只能创建一次-{index}"},
                    ),
                    range(16),
                )
            )

        assert {response.status_code for response in responses} == {200}
        task_ids = {str(response.json()["id"]) for response in responses}
        assert len(task_ids) == 1
        assert db.scalar(
            """SELECT COUNT(*) FROM tasks
               WHERE client_id = ? AND source_type = 'narrative_candidate'
                 AND source_id = ?""",
            (client_id, candidate["raw_id"]),
        ) == 1
        assert db.scalar(
            """SELECT COUNT(*) FROM narrative_suggestion_log
               WHERE client_id = ? AND fingerprint = ? AND action = 'promoted'""",
            (client_id, candidate["raw_id"]),
        ) == 1
    finally:
        client.__exit__(None, None, None)


def test_concurrent_terminal_actions_preserve_one_first_terminal_fact(
    tmp_path: Path,
) -> None:
    client, client_id = _make_client(tmp_path)
    try:
        candidate = _install_verified_candidate(client, client_id)
        fingerprint = str(candidate["raw_id"])
        actions = ["completed", "dismissed"] * 8

        def write(action: str):
            return client.post(
                f"/api/v1/clients/{client_id}/suggestions/log",
                json={
                    "fingerprint": fingerprint,
                    "action": action,
                    "actor": "项目负责人",
                    "suggestionText": "并发首终态",
                    "sourceDocTitle": "反对测试",
                    "sourceDocId": "doc-concurrent",
                },
            )

        with ThreadPoolExecutor(max_workers=16) as pool:
            responses = list(pool.map(write, actions))

        assert {response.status_code for response in responses}.issubset({200, 409})
        accepted = [response.json()["action"] for response in responses if response.status_code == 200]
        assert accepted
        assert len(set(accepted)) == 1
        row = client.app.state.app_state.db.fetchone(
            """SELECT action FROM narrative_suggestion_log
               WHERE client_id = ? AND fingerprint = ?""",
            (client_id, fingerprint),
        )
        assert row is not None
        assert str(row["action"]) == accepted[0]
        assert client.app.state.app_state.db.scalar(
            """SELECT COUNT(*) FROM narrative_suggestion_log
               WHERE client_id = ? AND fingerprint = ?""",
            (client_id, fingerprint),
        ) == 1
    finally:
        client.__exit__(None, None, None)


def test_restore_racing_with_new_action_never_creates_split_terminal_state(
    tmp_path: Path,
) -> None:
    client, client_id = _make_client(tmp_path)
    try:
        candidate = _install_verified_candidate(client, client_id)
        fingerprint = str(candidate["raw_id"])
        seeded = client.post(
            f"/api/v1/clients/{client_id}/suggestions/log",
            json={
                "fingerprint": fingerprint,
                "action": "dismissed",
                "actor": "项目负责人",
                "suggestionText": "找回争抢",
                "sourceDocTitle": "反对测试",
                "sourceDocId": "doc-restore",
            },
        )
        assert seeded.status_code == 200, seeded.text

        def restore():
            return client.delete(
                f"/api/v1/clients/{client_id}/suggestions/log/{fingerprint}"
            )

        def complete():
            return client.post(
                f"/api/v1/clients/{client_id}/suggestions/log",
                json={
                    "fingerprint": fingerprint,
                    "action": "completed",
                    "actor": "项目负责人",
                    "suggestionText": "找回争抢",
                    "sourceDocTitle": "反对测试",
                    "sourceDocId": "doc-restore",
                },
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            restore_future = pool.submit(restore)
            complete_future = pool.submit(complete)
            restored = restore_future.result()
            completed = complete_future.result()

        assert restored.status_code == 200, restored.text
        assert completed.status_code in {200, 409}, completed.text
        rows = client.app.state.app_state.db.fetchall(
            """SELECT action FROM narrative_suggestion_log
               WHERE client_id = ? AND fingerprint = ?""",
            (client_id, fingerprint),
        )
        assert len(rows) <= 1
        if completed.status_code == 200:
            assert [str(row["action"]) for row in rows] == ["completed"]
        else:
            assert rows == []
    finally:
        client.__exit__(None, None, None)


def test_promoted_suggestion_cannot_be_restored_while_formal_task_exists(
    tmp_path: Path,
) -> None:
    client, client_id = _make_client(tmp_path)
    try:
        candidate = _install_verified_candidate(client, client_id)
        created = client.post(
            "/api/v1/tasks",
            json={
                "title": "仍存在的正式任务",
                "desc": "不能重新冒充候选。",
                "priority": "normal",
                "listId": _default_list_id(client),
                "clientId": client_id,
                "ddl": "2026-07-31",
                "ownerName": "项目负责人",
                "collaboratorIds": [],
                "tagIds": [],
                "sourceType": "narrative_candidate",
                "sourceId": candidate["raw_id"],
            },
        )
        assert created.status_code == 200, created.text

        restored = client.delete(
            f"/api/v1/clients/{client_id}/suggestions/log/{candidate['raw_id']}"
        )
        assert restored.status_code == 409, restored.text
        assert "正式任务仍然存在" in str(restored.json().get("detail") or "")
        assert client.app.state.app_state.db.scalar(
            """SELECT COUNT(*) FROM narrative_suggestion_log
               WHERE client_id = ? AND fingerprint = ? AND action = 'promoted'""",
            (client_id, candidate["raw_id"]),
        ) == 1
    finally:
        client.__exit__(None, None, None)


def test_promoted_meeting_suggestion_cannot_be_restored_while_formal_task_exists(
    tmp_path: Path,
) -> None:
    client, client_id = _make_client(tmp_path)
    try:
        db = client.app.state.app_state.db
        source_id = "action:meeting-action-stable"
        db.execute(
            """INSERT INTO tasks(
                   id, sandbox_id, organization_id, title, description, status,
                   priority, list_id, creator_id, owner_name, ddl, source_type,
                   source_id, client_id, scope_mode, tags_json, tag_ids_json,
                   sync_status, created_at, updated_at
               )
               SELECT 'task-meeting-source', c.sandbox_id,
                      COALESCE(s.organization_id, ''), '会议建议正式任务', '',
                      'todo', 'normal', ?, o.id, o.name, '待确认',
                      'meeting_action', ?, c.id, 'COLLAB_SHARED', '[]', '[]',
                      'local', ?, ?
                 FROM clients c
                 JOIN sandboxes s ON s.id = c.sandbox_id
                 CROSS JOIN operators o
                WHERE c.id = ?
                ORDER BY o.created_at ASC LIMIT 1""",
            (_default_list_id(client), source_id, NOW, NOW, client_id),
        )
        logged = client.post(
            f"/api/v1/clients/{client_id}/suggestions/log",
            json={
                "fingerprint": "meeting-suggestion-fingerprint",
                "action": "promoted",
                "actor": "项目负责人",
                "suggestionText": "会议建议正式任务",
                "sourceDocTitle": "下一步要做什么",
                "sourceDocId": source_id,
            },
        )
        assert logged.status_code == 200, logged.text

        restored = client.delete(
            f"/api/v1/clients/{client_id}/suggestions/log/meeting-suggestion-fingerprint"
        )
        assert restored.status_code == 409, restored.text
        assert db.scalar(
            """SELECT COUNT(*) FROM narrative_suggestion_log
               WHERE client_id = ? AND fingerprint = ? AND action = 'promoted'""",
            (client_id, "meeting-suggestion-fingerprint"),
        ) == 1
    finally:
        client.__exit__(None, None, None)


def test_meeting_action_dismiss_is_scoped_to_the_requested_client(
    tmp_path: Path,
) -> None:
    client, first_client_id = _make_client(tmp_path)
    try:
        second = client.post(
            "/api/v1/clients",
            json={
                "name": "另一个客户",
                "alias": "隔离",
                "domain": "测试",
                "type": "内部陪伴",
                "intro": "跨客户操作必须拒绝",
                "stage": "推进中",
            },
        )
        assert second.status_code == 200, second.text
        second_client_id = str(second.json()["id"])
        db = client.app.state.app_state.db
        db.execute(
            """INSERT INTO meetings(
                   id, client_id, title, stage, scheduled_at, transcript_text,
                   notes, created_at, updated_at
               ) VALUES(
                   'meeting-scope', ?, '范围会议', 'scheduled', ?, '',
                   '范围验证', ?, ?
               )""",
            (first_client_id, NOW, NOW, NOW),
        )
        db.execute(
            """INSERT INTO action_items(
                   id, meeting_id, title, owner_name, due_date, confidence,
                   publish_status, created_at
               ) VALUES('action-scope', 'meeting-scope', '只能由所属客户操作',
                        '项目负责人', '2026-07-31', 0.9, 'published', ?)""",
            (NOW,),
        )

        rejected = client.post(
            f"/api/v1/clients/{second_client_id}/todos/action:action-scope/dismiss",
            json={"action": "complete"},
        )
        assert rejected.status_code == 404, rejected.text
        row = db.fetchone(
            "SELECT publish_status FROM action_items WHERE id = 'action-scope'"
        )
        assert row is not None
        assert str(row["publish_status"]) == "published"
    finally:
        client.__exit__(None, None, None)
