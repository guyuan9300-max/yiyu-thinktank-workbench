from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.verified_workspace import bind_verified_organization_identity


NOW = "2026-07-20T00:00:00Z"


def _make_client(data_dir: Path) -> TestClient:
    return TestClient(create_app(data_dir), raise_server_exceptions=False)


def _workspace(
    client: TestClient,
    name: str,
    *,
    user_id: str,
    role: str = "employee",
) -> tuple[str, str]:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": name,
            "cloudApiUrl": f"https://{name}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    organization_id = f"org_{name}"
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=organization_id,
        organization_name=name,
        cloud_instance_id=f"cloud_{name}",
        user_id=user_id,
        full_name=f"测试用户 {user_id}",
        access_token=f"token_{name}",
        primary_role=role,
        online=False,
    )
    return sandbox_id, organization_id


def _client_record(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "P0 权威入口反对审查",
            "type": "公益组织",
            "intro": "只存在于隔离临时数据库",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _seed_glossary_attribute(
    client: TestClient,
    client_id: str,
    *,
    attribute_name: str = "年度培训计划完成日期",
    value_text: str = "年度培训计划已完成",
    value_category: str = "date",
    status: str = "pending",
) -> tuple[str, str]:
    db = client.app.state.app_state.db
    term_id = f"term_{uuid4().hex}"
    attr_id = f"attr_{uuid4().hex}"
    db.execute(
        """
        INSERT INTO client_glossary(
            id, client_id, term, normalized_term, definition, aliases_json,
            category, created_at, updated_at
        ) VALUES(?, ?, '年度培训计划', ?, '', '[]', '项目', ?, ?)
        """,
        (term_id, client_id, term_id, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO glossary_attributes(
            id, client_id, term_id, attribute_name, value_category, value_text,
            value_unit, scope, source_type, source_evidence, confidence,
            verification_status, rejection_note, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, '', '', 'user_correction', '隔离测试', 0.99,
                 ?, '', ?, ?)
        """,
        (attr_id, client_id, term_id, attribute_name, value_category, value_text, status, NOW, NOW),
    )
    return term_id, attr_id


def _seed_task(client: TestClient, client_id: str, title: str = "推进年度培训计划") -> str:
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": title,
            "desc": "隔离测试任务",
            "priority": "normal",
            "listId": "",
            "clientId": client_id,
            "sourceType": "manual",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _seed_source(
    client: TestClient,
    *,
    source_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    raw_reference: str,
    status: str,
) -> None:
    client.app.state.app_state.db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, source_owner, client_id,
            project_id, user_id, org_id, sandbox_id, cloud_instance_id,
            source_time, capture_time, visibility_scope, content_hash, version_id,
            prev_version_id, source_role, initial_confidence, raw_reference,
            status, created_at, updated_at
        ) VALUES(?, 'user_verification', 'glossary_attribute_verify', 'tester', ?,
                 NULL, 'user_a', ?, ?, '', ?, ?, 'client', ?, 'v1', NULL,
                 'client_official', 1.0, ?, ?, ?, ?)
        """,
        (
            source_id,
            client_id,
            organization_id,
            sandbox_id,
            NOW,
            NOW,
            f"hash_{source_id}",
            raw_reference,
            status,
            NOW,
            NOW,
        ),
    )


def _seed_fact(
    client: TestClient,
    client_id: str,
    fact_id: str,
    value: str,
    *,
    source_registry_id: str | None = None,
) -> None:
    db = client.app.state.app_state.db
    columns = {str(row["name"]) for row in db.fetchall("PRAGMA table_info(atomic_facts)")}
    if "source_registry_id" in columns:
        db.execute(
            """
            INSERT INTO atomic_facts(
                id, client_id, subject_text, attribute, value_text, value_normalized,
                confidence, evidence_text, status, source_registry_id, created_at, updated_at
            ) VALUES(?, ?, '测试机构', '年度预算', ?, ?, 0.95, '隔离测试证据',
                     'active', ?, ?, ?)
            """,
            (fact_id, client_id, value, value, source_registry_id, NOW, NOW),
        )
    else:
        db.execute(
            """
            INSERT INTO atomic_facts(
                id, client_id, subject_text, attribute, value_text, value_normalized,
                confidence, evidence_text, status, created_at, updated_at
            ) VALUES(?, ?, '测试机构', '年度预算', ?, ?, 0.95, '隔离测试证据',
                     'active', ?, ?)
            """,
            (fact_id, client_id, value, value, NOW, NOW),
        )


def _seed_contradiction(
    client: TestClient,
    client_id: str,
    fact_a_id: str,
    fact_b_id: str,
) -> str:
    contradiction_id = f"conflict_{uuid4().hex}"
    client.app.state.app_state.db.execute(
        """
        INSERT INTO fact_contradictions(
            id, client_id, fact_a_id, fact_b_id, contradiction_type, severity,
            review_status, detected_at
        ) VALUES(?, ?, ?, ?, 'value_diff', 'high', 'pending', ?)
        """,
        (contradiction_id, client_id, fact_a_id, fact_b_id, NOW),
    )
    return contradiction_id


def _seed_drift_alert(
    client: TestClient,
    client_id: str,
    attr_id: str,
    fact_id: str,
    *,
    verified_value: str,
    new_value: str,
    detected_at: str = NOW,
) -> str:
    alert_id = f"drift_{uuid4().hex}"
    client.app.state.app_state.db.execute(
        """
        INSERT INTO glossary_drift_alerts(
            id, client_id, glossary_attribute_id, new_fact_id, verified_value_text,
            new_value_text, severity, review_status, review_note, detected_at
        ) VALUES(?, ?, ?, ?, ?, ?, 'high', 'pending', '', ?)
        """,
        (alert_id, client_id, attr_id, fact_id, verified_value, new_value, detected_at),
    )
    return alert_id


def _seed_entity(client: TestClient, client_id: str, entity_id: str, name: str) -> None:
    client.app.state.app_state.db.execute(
        """
        INSERT INTO entities(
            id, client_id, entity_type, normalized_name, display_name,
            aliases_json, attributes_json, mention_count, confidence,
            first_seen_at, last_seen_at, status, created_at, updated_at
        ) VALUES(?, ?, 'person', ?, ?, '[]', '{}', 0, 0.9, ?, ?, 'active', ?, ?)
        """,
        (entity_id, client_id, name.lower(), name, NOW, NOW, NOW, NOW),
    )


def _seed_thought(client: TestClient, client_id: str, thought_id: str, source_id: str = "") -> None:
    source_refs = []
    if source_id:
        source_refs = [{"sourceType": "source_registry", "sourceId": source_id, "label": "已撤权来源"}]
    client.app.state.app_state.db.execute(
        """
        INSERT INTO strategic_thought_insights(
            id, scope_type, client_id, client_name, project_module_id,
            project_module_name, title, insight_type, insight_text, future_judgment,
            recommended_action, evidence_summary, evidence_labels_json,
            source_refs_json, source_fingerprint, signal_score, raw_payload_json,
            is_favorite, is_deleted, generated_at, created_at, updated_at
        ) VALUES(?, 'client', ?, '隔离客户', NULL, NULL, 'P0 研判',
                 'strategic_shift', '这是一条隔离测试研判', '未来判断', '建议动作',
                 '隔离测试证据', '[]', ?, 'fp', 80, '{}', 0, 0, ?, ?, ?)
        """,
        (thought_id, client_id, json.dumps(source_refs, ensure_ascii=False), NOW, NOW, NOW),
    )


def test_glossary_verify_foreign_attr_must_not_complete_current_client_task(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_a = _client_record(client, "客户 A")
        _, attr_a = _seed_glossary_attribute(client, client_a)

        _workspace(client, "b", user_id="user_b")
        client_b = _client_record(client, "客户 B")
        task_b = _seed_task(client, client_b)

        response = client.post(
            f"/api/v1/clients/{client_b}/glossary-attributes/{attr_a}/verify",
            json={"verifiedBy": "forged-admin"},
        )

        db = client.app.state.app_state.db
        assert db.fetchone("SELECT verification_status FROM glossary_attributes WHERE id=?", (attr_a,))["verification_status"] == "pending"
        task = db.fetchone("SELECT status, progress_status FROM tasks WHERE id=?", (task_b,))
        assert (str(task["status"]), str(task["progress_status"])) != ("done", "done")
        assert response.status_code in {403, 404, 409}


def test_glossary_verify_stale_second_writer_must_not_overwrite_first(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        _, attr_id = _seed_glossary_attribute(client, client_id, value_category="text", value_text="旧值")

        first = client.post(
            f"/api/v1/clients/{client_id}/glossary-attributes/{attr_id}/verify",
            json={"valueText": "第一位审阅者确认值", "verifiedBy": "user_a", "revision": 1},
        )
        stale = client.post(
            f"/api/v1/clients/{client_id}/glossary-attributes/{attr_id}/verify",
            json={"valueText": "旧页面覆盖值", "verifiedBy": "forged-user", "revision": 1},
        )

        assert first.status_code == 200
        row = client.app.state.app_state.db.fetchone(
            "SELECT value_text, verified_by FROM glossary_attributes WHERE id=?", (attr_id,)
        )
        assert str(row["value_text"]) == "第一位审阅者确认值"
        assert str(row["verified_by"]) == "user_a"
        assert stale.status_code == 409


def test_glossary_drift_revoked_source_must_not_replace_verified_value(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        sandbox_id, organization_id = _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        _, attr_id = _seed_glossary_attribute(
            client, client_id, value_category="amount", value_text="100 万", status="verified"
        )
        source_id = f"src_{uuid4().hex}"
        _seed_source(
            client,
            source_id=source_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            raw_reference="revoked-drift-evidence",
            status="revoked",
        )
        fact_id = f"fact_{uuid4().hex}"
        _seed_fact(client, client_id, fact_id, "900 万", source_registry_id=source_id)
        alert_id = _seed_drift_alert(
            client,
            client_id,
            attr_id,
            fact_id,
            verified_value="100 万",
            new_value="900 万",
        )

        response = client.post(
            f"/api/v1/clients/{client_id}/glossary-drift-alerts/{alert_id}/resolve",
            json={"action": "update_glossary"},
        )

        db = client.app.state.app_state.db
        assert str(db.fetchone("SELECT value_text FROM glossary_attributes WHERE id=?", (attr_id,))["value_text"]) == "100 万"
        assert str(db.fetchone("SELECT review_status FROM glossary_drift_alerts WHERE id=?", (alert_id,))["review_status"]) == "pending"
        assert response.status_code in {409, 422}


def test_glossary_drift_stale_alert_must_not_overwrite_newer_resolution(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        _, attr_id = _seed_glossary_attribute(
            client, client_id, value_category="amount", value_text="100 万", status="verified"
        )
        older_fact = f"fact_{uuid4().hex}"
        newer_fact = f"fact_{uuid4().hex}"
        _seed_fact(client, client_id, older_fact, "200 万")
        _seed_fact(client, client_id, newer_fact, "300 万")
        older = _seed_drift_alert(
            client, client_id, attr_id, older_fact,
            verified_value="100 万", new_value="200 万", detected_at="2026-07-19T00:00:00Z",
        )
        newer = _seed_drift_alert(
            client, client_id, attr_id, newer_fact,
            verified_value="100 万", new_value="300 万", detected_at="2026-07-20T00:00:00Z",
        )

        assert client.post(
            f"/api/v1/clients/{client_id}/glossary-drift-alerts/{newer}/resolve",
            json={"action": "update_glossary"},
        ).status_code == 200
        stale = client.post(
            f"/api/v1/clients/{client_id}/glossary-drift-alerts/{older}/resolve",
            json={"action": "update_glossary"},
        )

        value = client.app.state.app_state.db.fetchone(
            "SELECT value_text FROM glossary_attributes WHERE id=?", (attr_id,)
        )["value_text"]
        assert str(value) == "300 万"
        assert stale.status_code == 409


def test_entity_alias_rejects_cross_client_target_without_side_effects(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_a = _client_record(client, "客户 A")
        entity_a = f"entity_{uuid4().hex}"
        _seed_entity(client, client_a, entity_a, "甲")
        _workspace(client, "b", user_id="user_b")
        client_b = _client_record(client, "客户 B")
        entity_b = f"entity_{uuid4().hex}"
        _seed_entity(client, client_b, entity_b, "乙")
        db = client.app.state.app_state.db
        before = {
            str(row["id"]): (str(row["status"]), str(row["verified_status"] or ""))
            for row in db.fetchall(
                "SELECT id, status, verified_status FROM entities WHERE id IN (?, ?)",
                (entity_a, entity_b),
            )
        }

        response = client.post(
            f"/api/v1/entities/{entity_a}/verify",
            json={"status": "alias_of", "alias_target_id": entity_b},
        )

        # 跨客户对象既可按输入无效拒绝，也可为避免泄露对象存在性返回未找到；
        # 权威合同是零副作用，而不是强行暴露另一个客户的对象。
        assert response.status_code in {400, 404}
        after = {
            str(row["id"]): (str(row["status"]), str(row["verified_status"] or ""))
            for row in db.fetchall(
                "SELECT id, status, verified_status FROM entities WHERE id IN (?, ?)",
                (entity_a, entity_b),
            )
        }
        assert after == before


def test_entity_alias_partial_failure_must_roll_back_pre_updates(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        entity_id = f"entity_{uuid4().hex}"
        _seed_entity(client, client_id, entity_id, "甲")
        db = client.app.state.app_state.db
        before = tuple(
            db.fetchone(
                "SELECT status, verified_status, verified_by, verified_at FROM entities WHERE id=?",
                (entity_id,),
            )
        )

        response = client.post(
            f"/api/v1/entities/{entity_id}/verify",
            json={"status": "alias_of", "alias_target_id": entity_id, "reason": "错误的同 ID 合并"},
        )

        assert response.status_code >= 400
        after = tuple(
            db.fetchone(
                "SELECT status, verified_status, verified_by, verified_at FROM entities WHERE id=?",
                (entity_id,),
            )
        )
        assert after == before


def test_entity_old_id_after_workspace_switch_must_fail_and_not_persist(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    entity_id = f"entity_{uuid4().hex}"
    with _make_client(data_dir) as client:
        _workspace(client, "a", user_id="user_a")
        client_a = _client_record(client, "客户 A")
        _seed_entity(client, client_a, entity_id, "甲")
        before = tuple(
            client.app.state.app_state.db.fetchone(
                "SELECT status, verified_status, verified_by, verified_at FROM entities WHERE id=?",
                (entity_id,),
            )
        )
        _workspace(client, "b", user_id="user_b")

        response = client.post(
            f"/api/v1/entities/{entity_id}/verify",
            json={"status": "noise", "reason": "切换后旧页面操作"},
        )
        response_status = response.status_code

    with _make_client(data_dir) as restarted:
        after = tuple(
            restarted.app.state.app_state.db.fetchone(
                "SELECT status, verified_status, verified_by, verified_at FROM entities WHERE id=?",
                (entity_id,),
            )
        )
        assert after == before
        assert response_status in {403, 404}


def test_entity_merge_old_ids_after_workspace_switch_must_not_mutate(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_a = _client_record(client, "客户 A")
        survivor = f"entity_{uuid4().hex}"
        merged = f"entity_{uuid4().hex}"
        _seed_entity(client, client_a, survivor, "甲")
        _seed_entity(client, client_a, merged, "甲别名")
        _workspace(client, "b", user_id="user_b")

        response = client.post(
            f"/api/v1/entities/{merged}/merge",
            json={"survivingEntityId": survivor, "mergeReason": "切换组织后的旧页面操作"},
        )

        rows = {
            str(row["id"]): str(row["status"])
            for row in client.app.state.app_state.db.fetchall(
                "SELECT id, status FROM entities WHERE id IN (?, ?)", (survivor, merged)
            )
        }
        assert rows == {survivor: "active", merged: "active"}
        assert response.status_code in {403, 404}


def test_contradiction_outsider_fact_must_not_mark_conflict_resolved(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        fact_a, fact_b, outsider = (f"fact_{uuid4().hex}" for _ in range(3))
        _seed_fact(client, client_id, fact_a, "100 万")
        _seed_fact(client, client_id, fact_b, "200 万")
        _seed_fact(client, client_id, outsider, "999 万")
        contradiction_id = _seed_contradiction(client, client_id, fact_a, fact_b)

        response = client.post(
            f"/api/v1/contradictions/{contradiction_id}/review",
            json={"reviewStatus": "resolved", "acceptedFactId": outsider},
        )

        row = client.app.state.app_state.db.fetchone(
            "SELECT review_status, reviewed_at FROM fact_contradictions WHERE id=?", (contradiction_id,)
        )
        assert str(row["review_status"]) == "pending"
        assert row["reviewed_at"] is None
        assert response.status_code == 400


def test_contradiction_stale_second_review_must_not_reverse_winner(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        fact_a, fact_b = (f"fact_{uuid4().hex}" for _ in range(2))
        _seed_fact(client, client_id, fact_a, "100 万")
        _seed_fact(client, client_id, fact_b, "200 万")
        contradiction_id = _seed_contradiction(client, client_id, fact_a, fact_b)

        first = client.post(
            f"/api/v1/contradictions/{contradiction_id}/review",
            json={"reviewStatus": "resolved", "acceptedFactId": fact_a},
        )
        stale = client.post(
            f"/api/v1/contradictions/{contradiction_id}/review",
            json={"reviewStatus": "resolved", "acceptedFactId": fact_b},
        )

        assert first.status_code == 200
        rows = {
            str(row["id"]): str(row["status"])
            for row in client.app.state.app_state.db.fetchall(
                "SELECT id, status FROM atomic_facts WHERE id IN (?, ?)", (fact_a, fact_b)
            )
        }
        assert rows == {fact_a: "active", fact_b: "superseded"}
        assert stale.status_code == 409


def test_contradiction_revoked_winner_must_not_be_promoted(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        sandbox_id, organization_id = _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        source_id = f"src_{uuid4().hex}"
        _seed_source(
            client,
            source_id=source_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            raw_reference="revoked-conflict-evidence",
            status="revoked",
        )
        fact_a, fact_b = (f"fact_{uuid4().hex}" for _ in range(2))
        _seed_fact(client, client_id, fact_a, "100 万")
        _seed_fact(client, client_id, fact_b, "900 万", source_registry_id=source_id)
        contradiction_id = _seed_contradiction(client, client_id, fact_a, fact_b)

        response = client.post(
            f"/api/v1/contradictions/{contradiction_id}/review",
            json={"reviewStatus": "resolved", "acceptedFactId": fact_b},
        )

        db = client.app.state.app_state.db
        assert str(db.fetchone("SELECT review_status FROM fact_contradictions WHERE id=?", (contradiction_id,))["review_status"]) == "pending"
        assert str(db.fetchone("SELECT status FROM atomic_facts WHERE id=?", (fact_b,))["status"]) == "active"
        assert response.status_code in {409, 422}


def test_strategic_thought_old_id_after_switch_must_fail_and_not_persist(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    thought_id = f"thought_{uuid4().hex}"
    with _make_client(data_dir) as client:
        _workspace(client, "a", user_id="user_a")
        client_a = _client_record(client, "客户 A")
        _seed_thought(client, client_a, thought_id)
        _workspace(client, "b", user_id="user_b")

        response = client.post(
            f"/api/v1/strategic/thoughts/{thought_id}/state",
            json={"action": "favorite"},
        )
        response_status = response.status_code

    with _make_client(data_dir) as restarted:
        row = restarted.app.state.app_state.db.fetchone(
            "SELECT is_favorite FROM strategic_thought_insights WHERE id=?", (thought_id,)
        )
        assert int(row["is_favorite"]) == 0
        assert response_status in {403, 404}


def test_strategic_thought_revoked_source_must_not_be_confirmed(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        sandbox_id, organization_id = _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        source_id = f"src_{uuid4().hex}"
        _seed_source(
            client,
            source_id=source_id,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            raw_reference="revoked-thought-evidence",
            status="revoked",
        )
        thought_id = f"thought_{uuid4().hex}"
        _seed_thought(client, client_id, thought_id, source_id)

        response = client.post(
            f"/api/v1/strategic/thoughts/{thought_id}/review",
            json={"action": "confirm", "note": "不应通过", "createJudgment": False},
        )

        row = client.app.state.app_state.db.fetchone(
            "SELECT status FROM strategic_thought_reviews WHERE thought_id=?", (thought_id,)
        )
        assert row is None
        assert response.status_code in {409, 422}


def test_strategic_thought_must_not_link_cross_client_task(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_a = _client_record(client, "客户 A")
        thought_id = f"thought_{uuid4().hex}"
        _seed_thought(client, client_a, thought_id)
        _workspace(client, "b", user_id="user_b")
        client_b = _client_record(client, "客户 B")
        task_b = _seed_task(client, client_b, "客户 B 的任务")

        response = client.post(
            f"/api/v1/strategic/thoughts/{thought_id}/review",
            json={"action": "mark_task_created", "taskId": task_b, "note": "跨客户错误关联"},
        )

        row = client.app.state.app_state.db.fetchone(
            "SELECT task_id, status FROM strategic_thought_reviews WHERE thought_id=?", (thought_id,)
        )
        assert row is None
        assert response.status_code in {403, 404, 409}


def test_strategic_thought_stale_review_must_not_overwrite_confirmation(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        thought_id = f"thought_{uuid4().hex}"
        _seed_thought(client, client_id, thought_id)

        first = client.post(
            f"/api/v1/strategic/thoughts/{thought_id}/review",
            json={"action": "confirm", "note": "第一次确认", "createJudgment": False, "revision": 1},
        )
        stale = client.post(
            f"/api/v1/strategic/thoughts/{thought_id}/review",
            json={"action": "dismiss", "note": "旧页面覆盖", "revision": 1},
        )

        assert first.status_code == 200
        row = client.app.state.app_state.db.fetchone(
            "SELECT status, note FROM strategic_thought_reviews WHERE thought_id=?", (thought_id,)
        )
        assert str(row["status"]) == "confirmed"
        assert str(row["note"]) == "第一次确认"
        assert stale.status_code == 409
