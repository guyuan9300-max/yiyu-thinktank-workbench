from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import create_app, now_iso
from app.services import data_center_effect_receipts as effect_receipts
from app.services import data_center_narrative_effect as narrative_effect
from app.services.narrative_collector import collect_client_fact_bundle
from app.services.narrative_mirror_access import (
    current_narrative_input_fingerprints,
    load_authorized_narrative_mirror,
    save_narrative_mirror,
)
from app.services.data_center_access import DataCenterAccessContext
from tests.test_durable_narrative_exact_once import (
    CLIENT_ID as DURABLE_CLIENT_ID,
    SECRET as DURABLE_SECRET,
    _claim as _durable_claim,
    _cloud_record,
    _make_client as _make_durable_client,
    _request as _durable_request,
)
from tests.test_narrative_mirror_reauthorization import (
    PRIVATE_TASK_SECRET,
    SECRET,
    _access_context,
    _create_public_event_line,
    _create_workspace_and_client,
    _save_secret_mirror,
    _seed_public_document,
)
from app.services.source_registry_store import register_source


def test_review_derived_activity_cannot_enter_client_public_narrative(
    tmp_path: Path,
) -> None:
    """A public event line must not launder actor-scoped review text."""
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, user_id, client_id = _create_workspace_and_client(client)
        event_line_id = _create_public_event_line(client, client_id)
        db = client.app.state.app_state.db
        for index, source_type in enumerate(
            ("weekly_review", "review", "weekly_review_task")
        ):
            db.execute(
                """
                INSERT INTO event_line_activities(
                    id, event_line_id, source_type, source_id, happened_at,
                    title, summary, created_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"private-review-copy-{index}",
                    event_line_id,
                    source_type,
                    f"private-review-{index}",
                    now_iso(),
                    PRIVATE_TASK_SECRET,
                    PRIVATE_TASK_SECRET,
                    now_iso(),
                ),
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

        serialized = json.dumps(asdict(bundle), ensure_ascii=False)
        assert PRIVATE_TASK_SECRET not in serialized
        assert bundle.activities == []


def test_review_structured_document_kind_cannot_enter_client_public_narrative(
    tmp_path: Path,
) -> None:
    """A legacy public label cannot launder a review-derived document copy."""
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
               SET kind='weekly_review_doc', source_entity_type=''
             WHERE id='v2-document-narrative-revoke'
            """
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

        serialized = json.dumps(asdict(bundle), ensure_ascii=False)
        assert SECRET not in serialized
        assert source_id not in bundle.shared_source_registry_ids
    assert bundle.documents == []


@pytest.mark.parametrize(
    ("kind", "source_entity_type"),
    (
        ("internet_source_doc", "internet_source"),
        ("event_line_doc", "event_line"),
    ),
)
def test_explicit_project_public_document_families_remain_in_shared_narrative(
    tmp_path: Path,
    kind: str,
    source_entity_type: str,
) -> None:
    """Private-copy filtering must preserve valid three-layer public lineage."""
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

        serialized = json.dumps(asdict(bundle), ensure_ascii=False)
        assert SECRET in serialized
        assert source_id in bundle.shared_source_registry_ids
        assert [document.id for document in bundle.documents] == [
            "v2-document-narrative-revoke"
        ]


@pytest.mark.parametrize("source_type", ("internet_source", "event_line"))
def test_explicit_public_event_activity_families_remain_in_shared_narrative(
    tmp_path: Path,
    source_type: str,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, user_id, client_id = _create_workspace_and_client(client)
        event_line_id = _create_public_event_line(client, client_id)
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT INTO event_line_activities(
                id, event_line_id, source_type, source_id, happened_at,
                title, summary, created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"public-{source_type}",
                event_line_id,
                source_type,
                f"public-source-{source_type}",
                now_iso(),
                f"公开活动-{source_type}",
                f"合法公开活动-{source_type}",
                now_iso(),
            ),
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

        assert [activity.source_type for activity in bundle.activities] == [source_type]


def test_mirror_json_is_not_parsed_before_authorization(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, user_id, client_id = _create_workspace_and_client(client)
        db = client.app.state.app_state.db
        db.execute(
            """
            INSERT INTO client_narrative_local_mirror(
                client_id, generated_at, record_json, source, mirrored_at
            ) VALUES(?, ?, ?, 'legacy', ?)
            """,
            (client_id, now_iso(), '{"secret":"' + SECRET + '"}', now_iso()),
        )
        context = _access_context(
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            user_id=user_id,
        )
        parse_calls: list[str] = []
        from app.services import narrative_mirror_access

        original_parse = narrative_mirror_access._parse_mirror_record_json

        def recording_parse(value, *args, **kwargs):
            parse_calls.append(str(value))
            return original_parse(value, *args, **kwargs)

        monkeypatch.setattr(
            "app.services.narrative_mirror_access._parse_mirror_record_json",
            recording_parse,
        )
        record, authorization, exists = load_authorized_narrative_mirror(
            db,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            access_context=context,
        )

        assert exists is True
        assert authorization.allowed is False
        assert record is None
        assert parse_calls == []


@pytest.mark.parametrize(
    "mutation",
    ("person", "atomic_fact", "event", "activity", "r4_file_identity"),
)
def test_every_selected_public_input_change_invalidates_old_mirror(
    tmp_path: Path,
    mutation: str,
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
        event_line_id = _create_public_event_line(client, client_id)
        _save_secret_mirror(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=user_id,
            source_id=source_id,
        )
        db = client.app.state.app_state.db

        if mutation == "person":
            db.execute(
                """
                INSERT INTO entities(
                    id, client_id, entity_type, normalized_name, display_name,
                    confidence, first_seen_at, last_seen_at, status, created_at, updated_at
                ) VALUES('person-new-public', ?, 'person', '新增公开人物', '新增公开人物',
                         0.99, ?, ?, 'active', ?, ?)
                """,
                (client_id, now_iso(), now_iso(), now_iso(), now_iso()),
            )
            db.execute(
                """
                INSERT INTO entity_mentions(
                    id, entity_id, v2_document_id, mention_text, confidence, created_at
                ) VALUES('mention-new-public', 'person-new-public',
                         'v2-document-narrative-revoke', '新增公开人物', 1.0, ?)
                """,
                (now_iso(),),
            )
        elif mutation == "atomic_fact":
            db.execute(
                """
                    INSERT INTO atomic_facts(
                        id, client_id, subject_text, attribute, value_text, value_normalized,
                        confidence, source_v2_document_id, verification_status,
                        status, created_at, updated_at
                    ) VALUES('fact-new-public', ?, '新增公开项目', '状态', '进入新阶段',
                             '进入新阶段', 0.99, 'v2-document-narrative-revoke',
                             'verified', 'active', ?, ?)
                """,
                (client_id, now_iso(), now_iso()),
            )
        elif mutation == "event":
            _create_public_event_line(client, client_id)
        elif mutation == "activity":
            db.execute(
                """
                INSERT INTO event_line_activities(
                    id, event_line_id, source_type, source_id, happened_at,
                    title, summary, created_at
                ) VALUES('activity-new-public', ?, 'manual_note', 'manual-public',
                         ?, '新增公开活动', '公开活动改变输入', ?)
                """,
                (event_line_id, now_iso(), now_iso()),
            )
        else:
            from app.services.file_identity_classifier import ensure_file_identity_schema

            ensure_file_identity_schema(db)
            db.execute(
                """
                INSERT INTO file_identities(
                    id, client_id, file_name, v2_document_id, file_type, file_role,
                    project_name, version, file_time, main_subject, is_authoritative,
                    confidence, raw_extracted_json, classified_at
                ) VALUES('fid-new-public', ?, '公开合同.docx',
                         'v2-document-narrative-revoke', 'contract', 'official',
                         '公开项目', 'v1', '2026-07-21', '公开合同', 1, 0.99, '{}', ?)
                """,
                (client_id, now_iso()),
            )

        stale = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert stale.status_code == 409, stale.text
        assert SECRET not in stale.text


def test_active_source_lifecycle_version_change_invalidates_old_mirror(
    tmp_path: Path,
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
        _save_secret_mirror(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=user_id,
            source_id=source_id,
        )
        client.app.state.app_state.db.execute(
            """
            UPDATE source_registry
               SET lifecycle_version=lifecycle_version + 1, updated_at=?
             WHERE source_id=? AND status='active'
            """,
            (now_iso(), source_id),
        )

        stale = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert stale.status_code == 409, stale.text
        assert SECRET not in stale.text


def test_new_authoritative_public_source_invalidates_old_mirror(
    tmp_path: Path,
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
        _save_secret_mirror(
            client,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            owner_user_id=user_id,
            source_id=source_id,
        )
        db = client.app.state.app_state.db
        stamp = now_iso()
        db.execute(
            """
            INSERT INTO documents(
                id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
                organization_id, owner_user_id, source_entity_type, source_entity_id,
                visibility_scope, content_domain, lifecycle_status, is_searchable
            ) VALUES('document-new-public-source', ?, '新增公开来源', '/tmp/new-public.md',
                     'md', 'upload', '新增公开内容', '[]', ?, ?, ?, 'document',
                     'document-new-public-source', 'project_public', 'work', 'active', 1)
            """,
            (client_id, stamp, organization_id, user_id),
        )
        db.execute(
            """
            INSERT INTO v2_documents(
                id, client_id, document_id, original_path, managed_path, file_name, kind,
                parse_status, preview_text, imported_at, updated_at, organization_id,
                owner_user_id, source_entity_type, source_entity_id, visibility_scope,
                content_domain, lifecycle_status, is_searchable
            ) VALUES('v2-document-new-public-source', ?, 'document-new-public-source',
                     '/tmp/new-public.md', '/tmp/new-public.md', '新增公开来源.md', 'md',
                     'ready', '新增公开内容', ?, ?, ?, ?, 'document',
                     'document-new-public-source', 'project_public', 'work', 'active', 1)
            """,
            (client_id, stamp, stamp, organization_id, user_id),
        )
        register_source(
            db,
            source_type="file_import",
            source_channel="local_workspace",
            source_owner=user_id,
            client_id=client_id,
            user_id=user_id,
            org_id=organization_id,
            visibility_scope="project_public",
            content="新增公开内容",
            source_role="file",
            raw_reference="v2-document-new-public-source",
            strict_4_required=False,
        )

        stale = client.get(f"/api/v1/clients/{client_id}/narrative")
        assert stale.status_code == 409, stale.text
        assert SECRET not in stale.text


def test_organization_public_fingerprint_is_department_independent(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_id, organization_id, user_id, client_id = _create_workspace_and_client(client)
        _create_public_event_line(client, client_id)
        db = client.app.state.app_state.db
        context_a = DataCenterAccessContext(
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            viewer_user_id=user_id,
            role="employee",
            department_ids=("department-a",),
        )
        context_b = DataCenterAccessContext(
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            viewer_user_id="user-department-b",
            role="organization_admin",
            department_ids=("department-b", "department-c"),
        )

        fingerprints_a = current_narrative_input_fingerprints(
            db,
            client_id=client_id,
            access_context=context_a,
        )
        fingerprints_b = current_narrative_input_fingerprints(
            db,
            client_id=client_id,
            access_context=context_b,
        )
        assert fingerprints_a == fingerprints_b


def test_applied_quick_replay_revalidates_full_public_input_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    post_count = 0

    def cloud(_context, method: str, _path: str, **kwargs):
        nonlocal post_count
        if method == "GET":
            raise HTTPException(status_code=404, detail="not found")
        post_count += 1
        payload = dict(kwargs["json_body"])
        return _cloud_record(str(payload["operationId"]), payload)

    client, model_calls = _make_durable_client(tmp_path, monkeypatch, cloud)
    try:
        claim = _durable_claim(client, owner="pid:99999999:manifest-replay")
        first = _durable_request(client, claim)
        assert first.status_code == 200, first.text
        receipt = effect_receipts.read_receipt(
            client.app.state.app_state.db,
            claim.job_id,
            narrative_effect.EFFECT_STAGE,
        )
        assert receipt is not None and receipt.status == "applied"

        changed_bundle = SimpleNamespace(
            client_id=DURABLE_CLIENT_ID,
            client_name="Public input changed after apply",
            client_alias="DNC",
            shared_source_registry_ids=[],
        )
        monkeypatch.setattr(
            "app.services.narrative_collector.collect_client_fact_bundle",
            lambda *_args, **_kwargs: changed_bundle,
        )
        replay = _durable_request(client, claim)

        assert replay.status_code == 409, replay.text
        assert DURABLE_SECRET not in replay.text
        assert post_count == 1
        assert model_calls == [1]
    finally:
        client.__exit__(None, None, None)


def test_local_single_user_mirror_can_be_saved_and_reauthorized(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        created = client.post(
            "/api/v1/clients",
            json={
                "name": "本地叙事反对门",
                "alias": "",
                "domain": "本地研究",
                "type": "本地",
                "intro": "本地单用户镜像必须真正可读",
                "stage": "active",
            },
        )
        assert created.status_code == 200, created.text
        client_id = str(created.json()["id"])
        db = client.app.state.app_state.db
        client_row = db.fetchone(
            "SELECT sandbox_id FROM clients WHERE id=?", (client_id,)
        )
        assert client_row is not None
        sandbox_id = str(client_row["sandbox_id"])
        context = _access_context(
            sandbox_id=sandbox_id,
            organization_id="",
            user_id="local:redteam",
        )
        fingerprints = current_narrative_input_fingerprints(
            db,
            client_id=client_id,
            access_context=context,
        )
        record = {
            "clientId": client_id,
            "dimensions": [
                {"dimension": "essence", "narrative": "本地单用户有效"}
            ],
            "generatedAt": now_iso(),
        }
        assert save_narrative_mirror(
            db,
            client_id=client_id,
            record=record,
            source="local-only",
            sandbox_id=sandbox_id,
            organization_id="",
            mirrored_at=now_iso(),
            source_dependencies=[],
            input_manifest=fingerprints.input_manifest,
            methodology_fingerprint=fingerprints.methodology,
            access_context=context,
        )

        loaded, authorization, exists = load_authorized_narrative_mirror(
            db,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id="",
            access_context=context,
        )
        assert exists is True
        assert authorization.allowed is True, authorization.reason
        assert loaded == record
