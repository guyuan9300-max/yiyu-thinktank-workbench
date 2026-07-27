from __future__ import annotations

from dataclasses import asdict
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app, now_iso
from app.services.data_center_access import DataCenterAccessContext
from app.services.narrative_mirror_access import (
    current_narrative_input_fingerprints,
    save_narrative_mirror,
)
from app.services.narrative_collector import collect_client_fact_bundle
from app.services.source_registry_store import register_source
from tests.verified_workspace import bind_verified_organization_identity


SECRET = "撤权后绝不能复活的战略秘密"
PRIVATE_TASK_SECRET = "仅A可见的任务与会议秘密"


def _create_workspace_and_client(client: TestClient) -> tuple[str, str, str, str]:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": "叙事撤权测试组织",
            "cloudApiUrl": "https://narrative-revoke.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    organization_id = "org_narrative_revoke"
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=organization_id,
        online=False,
    )
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "叙事撤权测试客户",
            "alias": "",
            "domain": "公益",
            "type": "公益组织",
            "intro": "验证战略叙事镜像不是第二权威源",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    client_id = str(response.json()["id"])
    owner_user_id = f"user_{organization_id}"
    return sandbox_id, organization_id, owner_user_id, client_id


def _seed_public_document(client: TestClient, *, client_id: str, sandbox_id: str, organization_id: str, owner_user_id: str) -> str:
    db = client.app.state.app_state.db
    stamp = now_iso()
    document_id = "document-narrative-revoke"
    v2_document_id = "v2-document-narrative-revoke"
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            organization_id, owner_user_id, source_entity_type, source_entity_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, '战略撤权资料', '/tmp/narrative-revoke.md', 'md', 'upload', ?, '[]', ?,
                 ?, ?, 'document', ?, 'project_public', 'work', 'active', 1)
        """,
        (document_id, client_id, SECRET, stamp, organization_id, owner_user_id, document_id),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, imported_at, updated_at, organization_id,
            owner_user_id, source_entity_type, source_entity_id, visibility_scope,
            content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, ?, '/tmp/narrative-revoke.md', '/tmp/narrative-revoke.md',
                 '战略撤权资料.md', 'md', 'ready', ?, ?, ?, ?, ?, 'document', ?,
                 'project_public', 'work', 'active', 1)
        """,
        (
            v2_document_id,
            client_id,
            document_id,
            SECRET,
            stamp,
            stamp,
            organization_id,
            owner_user_id,
            document_id,
        ),
    )
    return register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner=owner_user_id,
        client_id=client_id,
        user_id=owner_user_id,
        org_id=organization_id,
        visibility_scope="project_public",
        content=SECRET,
        source_role="file",
        raw_reference=v2_document_id,
        strict_4_required=False,
    )


def _save_secret_mirror(
    client: TestClient,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    owner_user_id: str,
    source_id: str | None,
    narrative: str = SECRET,
) -> None:
    stamp = now_iso()
    record = {
        "clientId": client_id,
        "dimensions": [
            {
                "dimension": "essence",
                "narrative": narrative,
                "structuredTodos": [{"title": narrative, "source": "narrative"}],
            }
        ],
        "generatedAt": stamp,
    }
    access_context = DataCenterAccessContext(
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        viewer_user_id=owner_user_id,
        role="employee",
    )
    fingerprints = current_narrative_input_fingerprints(
        client.app.state.app_state.db,
        client_id=client_id,
        access_context=access_context,
    )
    assert save_narrative_mirror(
        client.app.state.app_state.db,
        client_id=client_id,
        record=record,
        source="local-only",
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        mirrored_at=stamp,
        source_dependencies=[] if source_id is None else [source_id],
        input_manifest=fingerprints.input_manifest,
        methodology_fingerprint=fingerprints.methodology,
        access_context=access_context,
    )


def test_source_revoke_blocks_narrative_all_consumers_and_survives_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    with TestClient(create_app(data_dir), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, owner_user_id, client_id = _create_workspace_and_client(client)
        source_id = _seed_public_document(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=owner_user_id,
        )
        _save_secret_mirror(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=owner_user_id,
            source_id=source_id,
        )

        active = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert active.status_code == 200, active.text
        assert SECRET in active.text

        client.app.state.app_state.db.execute(
            "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
            (now_iso(), source_id),
        )

        revoked = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert revoked.status_code == 409, revoked.text
        assert SECRET not in revoked.text
        stale = client.get(f"/api/v1/clients/{client_id}/narrative/stale-status")
        assert stale.status_code == 200, stale.text
        assert stale.json()["isStale"] is True
        assert SECRET not in stale.text
        todos = client.get(f"/api/v1/clients/{client_id}/todos/unified")
        assert todos.status_code == 200, todos.text
        assert SECRET not in todos.text

    with TestClient(create_app(data_dir), raise_server_exceptions=False) as restarted:
        revoked_after_restart = restarted.get(f"/api/v1/clients/{client_id}/narrative")
        assert revoked_after_restart.status_code == 409, revoked_after_restart.text
        assert SECRET not in revoked_after_restart.text
        todos_after_restart = restarted.get(f"/api/v1/clients/{client_id}/todos/unified")
        assert todos_after_restart.status_code == 200, todos_after_restart.text
        assert SECRET not in todos_after_restart.text


def _access_context(
    *, sandbox_id: str, organization_id: str, user_id: str, role: str = "employee"
) -> DataCenterAccessContext:
    return DataCenterAccessContext(
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        viewer_user_id=user_id,
        role=role,
    )


def _create_public_event_line(client: TestClient, client_id: str) -> str:
    response = client.post(
        "/api/v1/event-lines",
        json={
            "name": "组织公开战略主线",
            "kind": "project_line",
            "primaryClientId": client_id,
            "visibilityScope": "project_public",
            "summary": "可进入组织共享叙事的公开事实",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def test_shared_narrative_is_viewer_independent_and_latest_writer_wins_without_private_task_leak(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, user_a, client_id = _create_workspace_and_client(client)
        event_line_id = _create_public_event_line(client, client_id)
        task = client.post(
            "/api/v1/tasks",
            json={
                "title": PRIVATE_TASK_SECRET,
                "desc": PRIVATE_TASK_SECRET,
                "priority": "normal",
                "listId": "list-0",
                "dueDate": "2026-07-31",
                "scopeMode": "COLLAB_SHARED",
                "clientId": client_id,
                "eventLineId": event_line_id,
            },
        )
        assert task.status_code == 200, task.text
        db = client.app.state.app_state.db
        for index, source_type in enumerate(
            (
                "meeting",
                "MeetingNote",
                "weekly-review-entry",
                "review_copy",
                "calendar_rollup",
                "task_attachment",
                "private_snapshot",
            )
        ):
            db.execute(
                """
                INSERT INTO event_line_activities(
                    id, event_line_id, source_type, source_id, happened_at,
                    title, summary, created_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"private-derived-copy-{index}",
                    event_line_id,
                    source_type,
                    f"private-derived-{index}",
                    now_iso(),
                    PRIVATE_TASK_SECRET,
                    PRIVATE_TASK_SECRET,
                    now_iso(),
                ),
            )
        db.execute(
            """
            INSERT INTO event_line_activities(
                id, event_line_id, source_type, source_id, happened_at,
                title, summary, created_at
            ) VALUES('organization-public-note', ?, 'manual_note', 'public-note', ?,
                     '组织公开活动', '组织公开摘要', ?)
            """,
            (event_line_id, now_iso(), now_iso()),
        )

        context_a = _access_context(
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            user_id=user_a,
        )
        context_b = _access_context(
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            user_id="user-b",
            role="organization_admin",
        )
        bundle_a = collect_client_fact_bundle(
            client.app.state.app_state.db,
            client_id,
            viewer_user_id=user_a,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            access_context=context_a,
            shared_narrative=True,
        )
        bundle_b = collect_client_fact_bundle(
            client.app.state.app_state.db,
            client_id,
            viewer_user_id="user-b",
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            access_context=context_b,
            shared_narrative=True,
        )
        serialized_a = json.dumps(asdict(bundle_a), ensure_ascii=False)
        serialized_b = json.dumps(asdict(bundle_b), ensure_ascii=False)
        assert bundle_a.tasks == bundle_b.tasks == []
        assert [item.source_type for item in bundle_a.activities] == ["manual_note"]
        assert [item.source_type for item in bundle_b.activities] == ["manual_note"]
        assert PRIVATE_TASK_SECRET not in serialized_a
        assert PRIVATE_TASK_SECRET not in serialized_b
        fingerprints_a = current_narrative_input_fingerprints(
            client.app.state.app_state.db,
            client_id=client_id,
            access_context=context_a,
        )
        fingerprints_b = current_narrative_input_fingerprints(
            client.app.state.app_state.db,
            client_id=client_id,
            access_context=context_b,
        )
        assert fingerprints_a == fingerprints_b

        _save_secret_mirror(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=user_a,
            source_id=None,
            narrative="A生成的公开版本",
        )
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id=organization_id,
            user_id="user-b",
            online=False,
        )
        _save_secret_mirror(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id="user-b",
            source_id=None,
            narrative="B生成的公开版本",
        )
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id=organization_id,
            user_id=user_a,
            online=False,
        )

        response = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert response.status_code == 200, response.text
        assert "B生成的公开版本" in response.text
        assert "A生成的公开版本" not in response.text
        assert PRIVATE_TASK_SECRET not in response.text
        projection_rows = client.app.state.app_state.db.fetchall(
            """
            SELECT DISTINCT projection_id
            FROM derived_projection_source_dependencies
            WHERE projection_type = 'client_narrative_mirror' AND client_id = ?
            """,
            (client_id,),
        )
        assert [str(row["projection_id"]) for row in projection_rows] == [client_id]


@pytest.mark.parametrize(
    ("kind", "source_entity_type"),
    (
        ("weekly-review-doc", ""),
        ("CalendarDoc", ""),
        ("md", "task_attachment"),
        ("private_snapshot", ""),
    ),
)
def test_actor_scoped_document_variants_cannot_enter_shared_narrative(
    tmp_path: Path,
    kind: str,
    source_entity_type: str,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, user_id, client_id = _create_workspace_and_client(client)
        source_id = _seed_public_document(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=user_id,
        )
        db = client.app.state.app_state.db
        db.execute(
            """
            UPDATE v2_documents
               SET kind = ?, source_entity_type = ?
             WHERE id = 'v2-document-narrative-revoke'
            """,
            (kind, source_entity_type),
        )
        context = _access_context(
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            user_id=user_id,
        )
        bundle = collect_client_fact_bundle(
            db,
            client_id,
            viewer_user_id=user_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            access_context=context,
            shared_narrative=True,
        )

        assert SECRET not in json.dumps(asdict(bundle), ensure_ascii=False)
        assert source_id not in bundle.shared_source_registry_ids
        assert bundle.documents == []


@pytest.mark.parametrize(
    ("kind", "source_entity_type"),
    (
        ("internet_source_doc", "internet_source"),
        ("intelligence_candidate_doc", "intelligence_candidate"),
        ("event_line_doc", "event_line"),
        ("client_doc", "client"),
        ("project_module_doc", "project_module"),
        ("project_enrichment_doc", "project_enrichment"),
        ("video_transcript_doc", "video_transcript"),
        ("policy_context_doc", "policy_context"),
    ),
)
def test_authorized_public_derived_document_variants_remain_in_shared_narrative(
    tmp_path: Path,
    kind: str,
    source_entity_type: str,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, user_id, client_id = _create_workspace_and_client(client)
        source_id = _seed_public_document(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=user_id,
        )
        db = client.app.state.app_state.db
        db.execute(
            """
            UPDATE v2_documents
               SET kind = ?, source_entity_type = ?
             WHERE id = 'v2-document-narrative-revoke'
            """,
            (kind, source_entity_type),
        )
        context = _access_context(
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            user_id=user_id,
        )
        bundle = collect_client_fact_bundle(
            db,
            client_id,
            viewer_user_id=user_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            access_context=context,
            shared_narrative=True,
        )

        assert SECRET in json.dumps(asdict(bundle), ensure_ascii=False)
        assert source_id in bundle.shared_source_registry_ids
        assert len(bundle.documents) == 1


def test_exact_public_activity_topn_manifest_detects_add_delete_and_content_change(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, user_id, client_id = _create_workspace_and_client(client)
        event_line_id = _create_public_event_line(client, client_id)
        db = client.app.state.app_state.db
        for index in range(81):
            db.execute(
                """
                INSERT INTO event_line_activities(
                    id, event_line_id, source_type, source_id, happened_at,
                    title, summary, created_at
                ) VALUES(?, ?, 'manual_note', ?, ?, ?, ?, ?)
                """,
                (
                    f"public-activity-{index:03d}",
                    event_line_id,
                    f"manual-{index:03d}",
                    f"2026-07-21T00:00:00.{index:03d}Z",
                    f"公开活动{index:03d}",
                    f"公开摘要{index:03d}",
                    now_iso(),
                ),
            )
        context = _access_context(
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            user_id=user_id,
        )

        def fingerprint() -> str:
            return current_narrative_input_fingerprints(
                db, client_id=client_id, access_context=context
            ).input_manifest

        baseline = fingerprint()
        db.execute(
            "UPDATE event_line_activities SET summary='未入选的变化' WHERE id='public-activity-000'"
        )
        assert fingerprint() == baseline
        db.execute(
            "UPDATE event_line_activities SET summary='入选内容变化' WHERE id='public-activity-080'"
        )
        assert fingerprint() != baseline
        db.execute(
            "UPDATE event_line_activities SET summary='公开摘要080' WHERE id='public-activity-080'"
        )
        assert fingerprint() == baseline
        db.execute("DELETE FROM event_line_activities WHERE id='public-activity-080'")
        assert fingerprint() != baseline
        db.execute(
            """
            INSERT INTO event_line_activities(
                id, event_line_id, source_type, source_id, happened_at,
                title, summary, created_at
            ) VALUES('public-activity-080', ?, 'manual_note', 'manual-080',
                     '2026-07-21T00:00:00.080Z', '公开活动080', '公开摘要080', ?)
            """,
            (event_line_id, now_iso()),
        )
        assert fingerprint() == baseline
        _save_secret_mirror(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=user_id,
            source_id=None,
        )
        db.execute(
            """
            INSERT INTO event_line_activities(
                id, event_line_id, source_type, source_id, happened_at,
                title, summary, created_at
            ) VALUES('public-activity-new', ?, 'manual_note', 'manual-new',
                     '2026-07-22T00:00:00Z', '最新公开活动', '改变TopN选择', ?)
            """,
            (event_line_id, now_iso()),
        )
        response = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert response.status_code == 409, response.text
        assert SECRET not in response.text


def test_public_event_content_change_and_methodology_drift_each_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, user_id, client_id = _create_workspace_and_client(client)
        event_line_id = _create_public_event_line(client, client_id)
        _save_secret_mirror(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=user_id,
            source_id=None,
        )
        changed = client.patch(
            f"/api/v1/event-lines/{event_line_id}",
            json={"summary": "公开事实已发生变化"},
        )
        assert changed.status_code == 200, changed.text
        stale = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert stale.status_code == 409, stale.text
        assert SECRET not in stale.text

        _save_secret_mirror(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=user_id,
            source_id=None,
        )
        from app.services import narrative_generator

        monkeypatch.setattr(
            narrative_generator,
            "SYSTEM_PROMPT",
            narrative_generator.SYSTEM_PROMPT + "\n方法论合同漂移",
        )
        methodology_stale = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert methodology_stale.status_code == 409, methodology_stale.text
        assert SECRET not in methodology_stale.text


def test_legacy_mirror_without_authorization_snapshot_never_becomes_offline_authority(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _sandbox_id, _organization_id, _owner_user_id, client_id = _create_workspace_and_client(client)
        stamp = now_iso()
        client.app.state.app_state.db.execute(
            """
            INSERT INTO client_narrative_local_mirror(
                client_id, generated_at, record_json, source, mirrored_at
            ) VALUES(?, ?, ?, 'legacy', ?)
            """,
            (
                client_id,
                stamp,
                '{"dimensions":[{"dimension":"essence","narrative":"' + SECRET + '"}]}',
                stamp,
            ),
        )

        response = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert response.status_code == 409, response.text
        assert SECRET not in response.text


def test_old_authorized_mirror_without_generic_input_receipt_fails_closed(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, owner_user_id, client_id = _create_workspace_and_client(client)
        _save_secret_mirror(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=owner_user_id,
            source_id=None,
        )
        db = client.app.state.app_state.db
        db.execute(
            """
            DELETE FROM derived_projection_source_dependencies
            WHERE projection_type = 'client_narrative_mirror'
              AND projection_id = ?
              AND dependency_type = 'projection_input_manifest'
            """,
            (client_id,),
        )

        response = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert response.status_code == 409, response.text
        assert SECRET not in response.text


def test_verified_empty_mirror_stops_after_official_client_update(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, owner_user_id, client_id = _create_workspace_and_client(client)
        _save_secret_mirror(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=owner_user_id,
            source_id=None,
        )

        active = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert active.status_code == 200, active.text
        assert SECRET in active.text

        updated = client.put(
            f"/api/v1/clients/{client_id}",
            json={
                "name": "叙事变更后的客户",
                "alias": "新别名",
                "domain": "公益",
                "type": "公益组织",
                "intro": "官方客户简介已经变化",
                "stage": "active",
            },
        )
        assert updated.status_code == 200, updated.text

        stale_body = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert stale_body.status_code == 409, stale_body.text
        assert SECRET not in stale_body.text
        stale = client.get(f"/api/v1/clients/{client_id}/narrative/stale-status")
        assert stale.status_code == 200, stale.text
        assert stale.json()["isStale"] is True
        assert SECRET not in stale.text


def test_generic_manifest_accepts_local_single_user_scope(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        created = client.post(
            "/api/v1/clients",
            json={
                "name": "本地单用户叙事",
                "alias": "",
                "domain": "个人研究",
                "type": "本地",
                "intro": "验证 generic manifest 的 local audience",
                "stage": "active",
            },
        )
        assert created.status_code == 200, created.text
        client_id = str(created.json()["id"])
        row = client.app.state.app_state.db.fetchone(
            "SELECT sandbox_id FROM clients WHERE id = ?", (client_id,)
        )
        assert row is not None
        context = _access_context(
            sandbox_id=str(row["sandbox_id"]),
            organization_id="",
            user_id="local-user",
        )
        fingerprints = current_narrative_input_fingerprints(
            client.app.state.app_state.db,
            client_id=client_id,
            access_context=context,
        )
        assert len(fingerprints.input_manifest) == 64
        assert len(fingerprints.methodology) == 64
