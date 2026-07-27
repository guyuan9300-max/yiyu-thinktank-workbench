from __future__ import annotations

from pathlib import Path

import pytest

from app.services.data_center_access import DataCenterAccessContext
from app.services.narrative_collector import collect_client_fact_bundle
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID
from app.services.source_registry_store import register_source
from tests.test_source_registry_fail_closed_gate import NOW, _client, _db


LOCAL_FACT_TOKEN = "澄明塔本地合法事实"
LOCAL_OWNER = "test_local_operator"


def _seed_default_local_shared_fact(tmp_path: Path):
    db = _db(tmp_path)
    _client(db)
    sandbox = db.fetchone(
        "SELECT organization_id FROM sandboxes WHERE id=?",
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )
    assert sandbox is not None
    assert sandbox["organization_id"] is None

    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            organization_id, owner_user_id, source_entity_type, source_entity_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable
        ) VALUES(
            'doc_f03_local_null', 'client_a', '本地合法资料', '/tmp/f03-local-null.md',
            'md', 'upload', ?, '[]', ?, '', ?, 'document', 'doc_f03_local_null',
            'project_public', 'work', 'active', 1
        )
        """,
        (LOCAL_FACT_TOKEN, NOW, LOCAL_OWNER),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, imported_at, updated_at, organization_id,
            owner_user_id, source_entity_type, source_entity_id, visibility_scope,
            content_domain, lifecycle_status, is_searchable
        ) VALUES(
            'v2doc_f03_local_null', 'client_a', 'doc_f03_local_null',
            '/tmp/f03-local-null.md', '/tmp/f03-local-null.md', '本地合法资料.md', 'md',
            'ready', ?, ?, ?, '', ?, 'document', 'doc_f03_local_null',
            'project_public', 'work', 'active', 1
        )
        """,
        (LOCAL_FACT_TOKEN, NOW, NOW, LOCAL_OWNER),
    )
    register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner=LOCAL_OWNER,
        client_id="client_a",
        user_id=LOCAL_OWNER,
        org_id="",
        visibility_scope="project_public",
        content=LOCAL_FACT_TOKEN,
        source_role="file",
        raw_reference="v2doc_f03_local_null",
        strict_4_required=False,
    )
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, evidence_text, verification_status, status,
            created_at, updated_at
        ) VALUES(
            'fact_f03_local_null', 'client_a', ?, '有效范围', ?, ?, 0.95,
            'v2doc_f03_local_null', ?, 'verified', 'active', ?, ?
        )
        """,
        (LOCAL_FACT_TOKEN, LOCAL_FACT_TOKEN, LOCAL_FACT_TOKEN, LOCAL_FACT_TOKEN, NOW, NOW),
    )
    return db


def test_f03_default_local_null_organization_keeps_same_workspace_fact(
    tmp_path: Path,
) -> None:
    db = _seed_default_local_shared_fact(tmp_path)
    access = DataCenterAccessContext(
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        viewer_user_id=LOCAL_OWNER,
        role="admin",
    )

    bundle = collect_client_fact_bundle(
        db,
        "client_a",
        viewer_user_id=LOCAL_OWNER,
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="",
        access_context=access,
    )
    rendered = "\n".join(
        f"{fact.subject} {fact.attribute} {fact.value}"
        for facts in bundle.atomic_facts_by_attribute.values()
        for fact in facts
    )

    assert LOCAL_FACT_TOKEN in rendered


def test_f03_default_local_workspace_still_rejects_cross_organization_context(
    tmp_path: Path,
) -> None:
    db = _seed_default_local_shared_fact(tmp_path)
    forged_access = DataCenterAccessContext(
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        organization_id="org_foreign",
        viewer_user_id=LOCAL_OWNER,
        role="admin",
    )

    with pytest.raises(ValueError, match="verified workspace access context required"):
        collect_client_fact_bundle(
            db,
            "client_a",
            viewer_user_id=LOCAL_OWNER,
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            organization_id="org_foreign",
            access_context=forged_access,
        )
