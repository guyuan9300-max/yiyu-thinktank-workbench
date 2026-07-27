from __future__ import annotations

import json
from pathlib import Path

from app.db import Database
from app.models import ClientSummary, ClientWorkspaceResponse
from app.services.analysis_center import (
    _sync_context_pack,
    _sync_judgment_versions,
    list_judgment_versions,
)
from app.services.analysis_context import (
    build_client_page_context_pack,
    build_task_page_context_pack,
)
from app.services.digital_asset_center import (
    _collect_sources,
    get_authorized_asset_document_scope,
)
from app.services.digital_asset_narrative import build_digital_asset_narrative_context
from app.services.knowledge_v2 import (
    fanout_contradictions_to_judgment_impact,
    materialize_workspace_native_documents,
)
from app.services.source_registry_store import register_source
from tests.test_source_atomicity_repairs import _insert_judgment_task
from tests.test_source_registry_fail_closed_gate import NOW, _client, _db


OLD_TOKEN = "OPPOSITION_OLD_RED_PINE_BRIDGE"
NEW_TOKEN = "OPPOSITION_CURRENT_BLUE_WHALE_HARBOR"


def _minimal_workspace() -> ClientWorkspaceResponse:
    return ClientWorkspaceResponse(
        client=ClientSummary(
            id="client_a",
            name="测试客户",
            alias="测试",
            domain="公益",
            type="陪伴",
            intro="用于失效版本复现的最小客户资料。",
            stage="推进中",
            folderCount=0,
            documentCount=0,
            taskCount=0,
        ),
        folders=[],
        documents=[],
        imports=[],
        threads=[],
        recentMessages=[],
        meetings=[],
        goals=[],
        dnaTerms=[],
        relatedTasks=[],
    )


def _insert_version(
    db: Database,
    *,
    judgment_id: str,
    version: int,
    token: str,
) -> None:
    db.execute(
        """
        INSERT INTO judgment_versions(
            id, client_id, target_type, target_id, topic, version, status,
            summary, evidence_ids_json, risk_level, confidence, created_at,
            updated_at, authority_level, invalidated_by, stale_reason
        ) VALUES(?, 'client_a', 'client', 'client_a', '推进结论', ?, 'awaiting_review',
                 ?, '[]', 'medium', 'high', ?, ?, 'candidate', '', '')
        """,
        (
            judgment_id,
            version,
            f"{token} 是当前用于模型生成的判断文本。",
            NOW,
            NOW,
        ),
    )


def _stale_window_fixture(tmp_path: Path, *, with_task: bool = False) -> Database:
    """Create the real race: projection exists, authority changes, maintenance does not run."""

    db = _db(tmp_path)
    _client(db)
    _insert_version(db, judgment_id="judgment_v1", version=1, token=OLD_TOKEN)
    if with_task:
        _insert_judgment_task(db, token="反对测试")
    materialize_workspace_native_documents(db, data_dir=tmp_path, client_id="client_a")

    _insert_version(db, judgment_id="judgment_v2", version=2, token=NEW_TOKEN)
    # This mirrors analysis_center._mark_previous_record_stale: it does not rewrite
    # the old status or authority level, and there is deliberately no projection
    # maintenance call after this point.
    db.execute(
        """
        UPDATE judgment_versions
           SET invalidated_by='judgment_v2',
               stale_reason='superseded_by_newer_judgment',
               updated_at='2026-07-20T02:00:00+00:00'
         WHERE id='judgment_v1'
        """
    )
    return db


def test_current_analysis_readers_exclude_invalidated_version_before_maintenance(
    tmp_path: Path,
) -> None:
    db = _stale_window_fixture(tmp_path, with_task=True)

    listed = json.dumps(
        [item.model_dump(mode="json") for item in list_judgment_versions(db, "client_a")],
        ensure_ascii=False,
    )
    client_pack = build_client_page_context_pack(
        db,
        data_dir=tmp_path,
        client_id="client_a",
        prompt="请给出当前推进结论",
    ).model_dump_json()
    task_pack = build_task_page_context_pack(
        db,
        data_dir=tmp_path,
        task_id="task_judgment",
        prompt="请结合当前判断给出建议",
    ).model_dump_json()

    leaked_consumers = [
        name
        for name, payload in (
            ("analysis_center.list_judgment_versions", listed),
            ("analysis_context.client_page", client_pack),
            ("analysis_context.task_page", task_pack),
        )
        if OLD_TOKEN in payload
    ]
    assert leaked_consumers == []
    assert NEW_TOKEN in listed


def test_current_digital_asset_consumers_exclude_invalidated_version_before_maintenance(
    tmp_path: Path,
) -> None:
    db = _stale_window_fixture(tmp_path)

    narrative_context = build_digital_asset_narrative_context(db, "client_a")
    narrative_payload = json.dumps(narrative_context, ensure_ascii=False, sort_keys=True)
    document_scope = get_authorized_asset_document_scope(db, "client_a")
    collected_sources = _collect_sources(db, "client_a", document_scope)
    source_payload = json.dumps(
        [source.__dict__ for source in collected_sources],
        ensure_ascii=False,
        sort_keys=True,
    )

    leaked_consumers = [
        name
        for name, payload in (
            ("digital_asset_narrative.model_context", narrative_payload),
            ("digital_asset_center.profile_sources", source_payload),
        )
        if OLD_TOKEN in payload
    ]
    assert leaked_consumers == []
    assert NEW_TOKEN in narrative_payload
    assert NEW_TOKEN in source_payload


def test_explicit_history_may_include_invalidated_version(tmp_path: Path) -> None:
    """Invalidated rows remain legitimate audit history when the caller asks for history."""

    db = _stale_window_fixture(tmp_path)
    rows = db.fetchall(
        """
        SELECT id, invalidated_by, summary
          FROM judgment_versions
         WHERE client_id='client_a'
         ORDER BY version ASC
        """
    )

    assert len(rows) == 2
    assert str(rows[0]["invalidated_by"]) == "judgment_v2"
    assert OLD_TOKEN in str(rows[0]["summary"])


def test_strategic_accompaniment_model_context_excludes_invalidated_version_before_maintenance(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Exercise the real refresh endpoint and inspect what is handed to the model."""

    from tests.test_strategic_accompaniment_hardening import (
        _insert_strategic_context,
        create_test_client_record,
        make_client,
    )

    client = make_client(tmp_path)
    try:
        client_id = create_test_client_record(client)
        _insert_strategic_context(client, client_id)
        db = client.app.state.app_state.db
        for judgment_id, version, token in (
            ("strategic_judgment_v1", 1, OLD_TOKEN),
            ("strategic_judgment_v2", 2, NEW_TOKEN),
        ):
            db.execute(
                """
                INSERT INTO judgment_versions(
                    id, client_id, target_type, target_id, topic, version, status,
                    summary, evidence_ids_json, risk_level, confidence, created_at,
                    updated_at, authority_level, invalidated_by, stale_reason
                ) VALUES(?, ?, 'client', ?, '战略推进结论', ?, 'awaiting_review',
                         ?, '[]', 'medium', 'high', ?, ?, 'candidate', '', '')
                """,
                (
                    judgment_id,
                    client_id,
                    client_id,
                    version,
                    f"{token} 是战略陪伴当前读取的判断文本。",
                    f"2026-07-20T0{version}:00:00+00:00",
                    f"2026-07-20T0{version}:00:00+00:00",
                ),
            )
        db.execute(
            """
            UPDATE judgment_versions
               SET invalidated_by='strategic_judgment_v2',
                   stale_reason='superseded_by_newer_judgment',
                   updated_at='2026-07-20T03:00:00+00:00'
             WHERE id='strategic_judgment_v1'
            """
        )

        observed: dict[str, str] = {}

        def fake_generate_strategic_insights(
            *,
            context_pack: dict[str, object],
            limit: int,
        ) -> dict[str, object]:
            observed["context"] = json.dumps(context_pack, ensure_ascii=False, sort_keys=True)
            return {"insights": []}

        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_strategic_insights",
            fake_generate_strategic_insights,
        )
        response = client.post(
            "/api/v1/strategic/thoughts/refresh",
            json={"clientId": client_id, "limit": 8},
        )

        assert response.status_code == 200, response.text
        assert observed.get("context")
        assert OLD_TOKEN not in observed["context"]
        assert NEW_TOKEN in observed["context"]
    finally:
        client.__exit__(None, None, None)


def test_same_snapshot_sync_creates_new_versions_without_reviving_invalidated_rows(
    tmp_path: Path,
) -> None:
    """A repeated snapshot may be regenerated, but historical tombstones are immutable."""

    db = _db(tmp_path)
    _client(db)
    workspace = _minimal_workspace()
    source_snapshot_hash = "opposition_same_snapshot_hash"

    first_context = _sync_context_pack(
        db,
        workspace,
        "client",
        "client_a",
        [],
        [],
        [],
        None,
        NOW,
        origin_type="projection",
        authority_level="fallback",
        quality_tier="legacy",
        source_snapshot_hash=source_snapshot_hash,
    )
    first_judgment = _sync_judgment_versions(
        db,
        workspace,
        first_context,
        [],
        NOW,
        origin_type="projection",
        authority_level="fallback",
        quality_tier="legacy",
        source_snapshot_hash=source_snapshot_hash,
    )[0]
    db.execute(
        """
        UPDATE context_packs
           SET invalidated_by='revocation_receipt_1', stale_reason='new_document'
         WHERE id=?
        """,
        (first_context.id,),
    )
    db.execute(
        """
        UPDATE judgment_versions
           SET invalidated_by='revocation_receipt_1',
               stale_reason='superseded_by_newer_judgment'
         WHERE id=?
        """,
        (first_judgment.id,),
    )

    second_context = _sync_context_pack(
        db,
        workspace,
        "client",
        "client_a",
        [],
        [],
        [],
        None,
        "2026-07-20T04:00:00+00:00",
        origin_type="projection",
        authority_level="fallback",
        quality_tier="legacy",
        source_snapshot_hash=source_snapshot_hash,
    )
    second_judgment = _sync_judgment_versions(
        db,
        workspace,
        second_context,
        [],
        "2026-07-20T04:00:00+00:00",
        origin_type="projection",
        authority_level="fallback",
        quality_tier="legacy",
        source_snapshot_hash=source_snapshot_hash,
    )[0]

    historical_context = db.fetchone(
        "SELECT invalidated_by, stale_reason FROM context_packs WHERE id=?",
        (first_context.id,),
    )
    historical_judgment = db.fetchone(
        "SELECT invalidated_by, stale_reason, version FROM judgment_versions WHERE id=?",
        (first_judgment.id,),
    )

    assert second_context.id != first_context.id
    assert str(historical_context["invalidated_by"]) == "revocation_receipt_1"
    assert str(historical_context["stale_reason"]) == "new_document"
    assert second_judgment.id != first_judgment.id
    assert int(second_judgment.version) > int(first_judgment.version)
    assert str(historical_judgment["invalidated_by"]) == "revocation_receipt_1"
    assert str(historical_judgment["stale_reason"]) == "superseded_by_newer_judgment"


def test_invalidated_confirmed_judgment_stays_out_of_reevaluation_and_health_queue(
    tmp_path: Path,
) -> None:
    """Both the fanout writer and the user-facing health reader must fail closed."""

    from tests.test_strategic_accompaniment_hardening import (
        create_test_client_record,
        make_client,
    )

    client = make_client(tmp_path)
    try:
        client_id = create_test_client_record(client)
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT INTO judgment_versions(
                id, client_id, target_type, target_id, topic, version, status,
                summary, evidence_ids_json, risk_level, confidence, created_at,
                updated_at, origin_type, authority_level, quality_tier,
                invalidated_by, stale_reason, needs_reevaluation
            ) VALUES(
                'invalidated_confirmed_judgment', ?, 'client', ?, '失效判断', 1,
                'confirmed', '这条历史判断已经撤销。', '[]', 'medium', 'high', ?, ?,
                'human_override', 'approved', 'reviewed', 'revocation_receipt_2',
                'superseded_by_newer_judgment', 0
            )
            """,
            (client_id, client_id, NOW, NOW),
        )
        db.execute(
            """
            INSERT INTO atomic_facts(
                id, client_id, subject_text, attribute, value_text, value_normalized,
                confidence, source_v2_document_id, evidence_text, status, created_at, updated_at
            ) VALUES(
                'opposition_new_fact', ?, '测试客户', '推进状态', '暂停', '暂停',
                0.95, 'opposition_v2_document', '新资料证据', 'active', ?, ?
            )
            """,
            (client_id, NOW, NOW),
        )
        db.execute(
            """
            INSERT INTO atomic_facts(
                id, client_id, subject_text, attribute, value_text, value_normalized,
                confidence, evidence_text, status, created_at, updated_at
            ) VALUES(
                'opposition_old_fact', ?, '测试客户', '推进状态', '继续', '继续',
                0.95, '旧资料证据', 'active', ?, ?
            )
            """,
            (client_id, NOW, NOW),
        )
        db.execute(
            """
            INSERT INTO fact_contradictions(
                id, client_id, fact_a_id, fact_b_id, contradiction_type,
                severity, review_status, detected_at
            ) VALUES(
                'opposition_contradiction', ?, 'opposition_new_fact',
                'opposition_old_fact', 'value_diff', 'high', 'pending', ?
            )
            """,
            (client_id, NOW),
        )

        impacted = fanout_contradictions_to_judgment_impact(
            db,
            client_id,
            "opposition_v2_document",
        )
        row = db.fetchone(
            "SELECT needs_reevaluation FROM judgment_versions WHERE id='invalidated_confirmed_judgment'"
        )

        assert impacted == 0
        assert int(row["needs_reevaluation"] or 0) == 0

        # Simulate a stale flag left by an older binary. The read side must still
        # refuse to publish an invalidated historical row as a current action.
        db.execute(
            """
            UPDATE judgment_versions
               SET needs_reevaluation=1,
                   reevaluation_reason='旧版本遗留标记',
                   reevaluation_triggered_at=?
             WHERE id='invalidated_confirmed_judgment'
            """,
            (NOW,),
        )
        response = client.get(f"/api/v1/clients/{client_id}/knowledge-status")

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["pendingJudgmentReevaluation"] == 0
        assert all(
            item.get("entityId") != "invalidated_confirmed_judgment"
            for item in payload["pendingActions"]
        )
    finally:
        client.__exit__(None, None, None)


def test_authority_resolution_excludes_invalidated_confirmed_judgment(
    tmp_path: Path,
) -> None:
    """A confirmed status cannot resurrect a superseded authority row."""

    from tests.test_strategic_accompaniment_hardening import (
        create_test_client_record,
        make_client,
    )

    client = make_client(tmp_path)
    try:
        client_id = create_test_client_record(client)
        db = client.app.state.app_state.db
        for judgment_id, version, summary, invalidated_by in (
            ("authority_old", 1, OLD_TOKEN, "authority_current"),
            ("authority_current", 2, NEW_TOKEN, ""),
        ):
            db.execute(
                """
                INSERT INTO judgment_versions(
                    id, client_id, target_type, target_id, topic, version,
                    status, summary, evidence_ids_json, risk_level, confidence,
                    created_at, updated_at, authority_level, invalidated_by
                ) VALUES(?, ?, 'client', ?, '推进结论', ?, 'confirmed', ?, '[]',
                         'medium', 'high', ?, ?, 'primary', ?)
                """,
                (
                    judgment_id,
                    client_id,
                    client_id,
                    version,
                    summary,
                    NOW,
                    NOW,
                    invalidated_by,
                ),
            )

        response = client.post(
            f"/api/v1/clients/{client_id}/authority/resolve",
            json={"subject": "推进", "attribute": ""},
        )

        assert response.status_code == 200, response.text
        payload = json.dumps(response.json(), ensure_ascii=False)
        assert OLD_TOKEN not in payload
        assert NEW_TOKEN in payload
    finally:
        client.__exit__(None, None, None)


def test_authority_resolution_excludes_fact_from_revoked_source(
    tmp_path: Path,
) -> None:
    """An active fact row cannot outlive the authority of its source receipt."""

    from tests.test_strategic_accompaniment_hardening import (
        create_test_client_record,
        make_client,
    )

    client = make_client(tmp_path)
    try:
        client_id = create_test_client_record(client)
        db = client.app.state.app_state.db
        source_id = register_source(
            db,
            source_type="user_verification",
            source_channel="decision_record",
            source_owner="opposition_tester",
            client_id=client_id,
            content="撤销来源事实",
            raw_reference="revoked_authority_fact",
        )
        db.ensure_column("atomic_facts", "source_registry_id", "TEXT")
        db.execute(
            """
            INSERT INTO atomic_facts(
                id, client_id, subject_text, attribute, value_text, value_normalized,
                confidence, verification_status, source_type, evidence_text, status,
                source_registry_id, created_at, updated_at
            ) VALUES(
                'revoked_authority_fact', ?, '撤销来源测试', '推进结论',
                'REVOKED_SOURCE_FACT_MUST_NOT_SURVIVE',
                'REVOKED_SOURCE_FACT_MUST_NOT_SURVIVE', 0.99, 'user_confirmed',
                'user_verification', '撤销前有效证据', 'active', ?, ?, ?
            )
            """,
            (client_id, source_id, NOW, NOW),
        )

        before = client.post(
            f"/api/v1/clients/{client_id}/authority/resolve",
            json={"subject": "撤销来源测试", "attribute": "推进结论"},
        )
        assert before.status_code == 200, before.text
        assert "REVOKED_SOURCE_FACT_MUST_NOT_SURVIVE" in json.dumps(
            before.json(), ensure_ascii=False
        )

        db.execute(
            "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
            (NOW, source_id),
        )
        after = client.post(
            f"/api/v1/clients/{client_id}/authority/resolve",
            json={"subject": "撤销来源测试", "attribute": "推进结论"},
        )

        assert after.status_code == 200, after.text
        assert "REVOKED_SOURCE_FACT_MUST_NOT_SURVIVE" not in json.dumps(
            after.json(), ensure_ascii=False
        )
    finally:
        client.__exit__(None, None, None)


def test_project_strategic_context_uses_relations_not_matching_lure_text(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Same-client sibling text cannot impersonate the selected project."""

    from tests.test_strategic_accompaniment_hardening import (
        _insert_strategic_context,
        create_test_client_record,
        make_client,
    )

    client = make_client(tmp_path)
    try:
        client_id = create_test_client_record(client)
        _insert_strategic_context(client, client_id)
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT INTO project_modules(
                id, client_id, name, goal, description, deliverables_json,
                keywords_json, created_at, updated_at
            ) VALUES('project_relation_a', ?, '儿童项目', '推进儿童服务',
                     '只以稳定关系选择材料', '[]', '["儿童服务"]', ?, ?)
            """,
            (client_id, NOW, NOW),
        )
        task = client.post(
            "/api/v1/tasks",
            json={
                "title": f"项目 A 关联任务 {NEW_TOKEN}",
                "desc": "通过任务建立项目与事件线的稳定关系。",
                "priority": "normal",
                "listId": "list-0",
                "clientId": client_id,
                "eventLineId": "event_boundary",
                "projectModuleId": "project_relation_a",
                "scopeMode": "COLLAB_SHARED",
            },
        )
        assert task.status_code == 200, task.text
        scope = db.fetchone(
            "SELECT sandbox_id, organization_id FROM event_lines WHERE id='event_boundary'"
        )
        db.execute(
            """
            INSERT INTO event_lines(
                id, sandbox_id, organization_id, visibility_scope, name, kind,
                status, stage, summary, intent, current_blocker, recent_decision,
                next_step, evidence_count, primary_client_id, primary_client_name,
                created_at, updated_at
            ) VALUES('event_sibling_lure', ?, ?, 'project_public',
                     '儿童服务同名诱饵事件线', 'project_line', 'active', '推进中',
                     ?, '儿童服务', '', '', '', 1, ?, '战略陪伴边界客户', ?, ?)
            """,
            (
                str(scope["sandbox_id"]),
                str(scope["organization_id"]),
                f"{OLD_TOKEN} 儿童服务文字完全匹配，但没有项目稳定关系。",
                client_id,
                NOW,
                NOW,
            ),
        )
        sibling_task = client.post(
            "/api/v1/tasks",
            json={
                "title": f"项目 B 任务诱饵 {OLD_TOKEN}",
                "desc": "同客户但只属于兄弟事件线。",
                "priority": "normal",
                "listId": "list-0",
                "clientId": client_id,
                "eventLineId": "event_sibling_lure",
                "scopeMode": "COLLAB_SHARED",
            },
        )
        assert sibling_task.status_code == 200, sibling_task.text
        for suffix, event_line_id, token in (
            ("project_a", "event_boundary", NEW_TOKEN),
            ("project_b_lure", "event_sibling_lure", OLD_TOKEN),
        ):
            meeting_id = f"meeting_{suffix}"
            db.execute(
                """
                INSERT INTO meetings(
                    id, client_id, title, stage, notes, transcript_text, created_at, updated_at
                ) VALUES(?, ?, ?, 'done', ?, ?, ?, ?)
                """,
                (meeting_id, client_id, f"会议 {suffix} {token}", token, token, NOW, NOW),
            )
            db.execute(
                """
                INSERT INTO event_line_activities(
                    id, event_line_id, source_type, source_id, happened_at,
                    title, summary, created_at
                ) VALUES(?, ?, 'meeting', ?, ?, ?, ?, ?)
                """,
                (
                    f"activity_{suffix}", event_line_id, meeting_id, NOW,
                    f"会议 {suffix}", token, NOW,
                ),
            )
        for judgment_id, target_id, token in (
            ("project_related_judgment", "event_boundary", NEW_TOKEN),
            ("project_lure_judgment", "event_sibling_lure", OLD_TOKEN),
        ):
            db.execute(
                """
                INSERT INTO judgment_versions(
                    id, client_id, target_type, target_id, topic, version,
                    status, summary, evidence_ids_json, risk_level, confidence,
                    created_at, updated_at, authority_level, invalidated_by
                ) VALUES(?, ?, 'event_line', ?, '儿童服务推进', 1,
                         'awaiting_review', ?, '[]', 'medium', 'high', ?, ?,
                         'candidate', '')
                """,
                (judgment_id, client_id, target_id, token, NOW, NOW),
            )

        observed: dict[str, str] = {}

        def fake_generate_strategic_insights(
            *, context_pack: dict[str, object], limit: int
        ) -> dict[str, object]:
            observed["context"] = json.dumps(context_pack, ensure_ascii=False, sort_keys=True)
            return {"insights": []}

        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "generate_strategic_insights",
            fake_generate_strategic_insights,
        )
        response = client.post(
            "/api/v1/strategic/thoughts/refresh",
            json={
                "clientId": client_id,
                "projectModuleId": "project_relation_a",
                "limit": 8,
            },
        )

        assert response.status_code == 200, response.text
        assert observed.get("context")
        assert NEW_TOKEN in observed["context"]
        assert OLD_TOKEN not in observed["context"]
        assert "event_sibling_lure" not in observed["context"]
    finally:
        client.__exit__(None, None, None)
