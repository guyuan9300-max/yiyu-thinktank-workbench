from __future__ import annotations

import sys
from pathlib import Path

import pytest


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.services.data_center_access import DataCenterAccessContext
from app.services.knowledge_v2 import _resolve_team_context_for_async_worker
from app.services.narrative_collector import collect_client_fact_bundle
from app.services.shared_document_lineage import eligible_shared_document_source_ids
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID, ensure_sandbox_registry
from app.services.source_registry_store import register_source
from app.services.workspace_context import WorkspaceContext


NOW = "2026-07-19T18:00:00"
SANDBOX = "sandbox-local-narrative"
CLIENT = "client-local-narrative"
OWNER = "local-user-narrative"
DOCUMENT = "document-local-narrative"
V2_DOCUMENT = "v2-document-local-narrative"
TOKEN = "本地沙箱资料也必须进入战略叙事高速公路"


def _seed_local_workspace(db: Database) -> str:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, local_identity_id,
            created_at, updated_at
        ) VALUES(?, 'local', '本地叙事测试', 'active', '', ?, ?, ?)
        """,
        (SANDBOX, OWNER, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '本地叙事客户', '', '公益', '机构', '', 'active', ?, ?)
        """,
        (CLIENT, SANDBOX, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            organization_id, owner_user_id, source_entity_type, source_entity_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, '本地战略资料', '/tmp/local-narrative.md', 'md', 'upload', ?, '[]', ?,
                 '', ?, 'document', ?, 'project_public', 'work', 'active', 1)
        """,
        (DOCUMENT, CLIENT, TOKEN, NOW, OWNER, DOCUMENT),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, imported_at, updated_at, organization_id,
            owner_user_id, source_entity_type, source_entity_id, visibility_scope,
            content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, ?, '/tmp/local-narrative.md', '/tmp/local-narrative.md',
                 '本地战略资料.md', 'md', 'ready', ?, ?, ?, '', ?, 'document', ?,
                 'project_public', 'work', 'active', 1)
        """,
        (V2_DOCUMENT, CLIENT, DOCUMENT, TOKEN, NOW, NOW, OWNER, DOCUMENT),
    )
    return register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner=OWNER,
        client_id=CLIENT,
        user_id=OWNER,
        org_id="",
        visibility_scope="project_public",
        content=TOKEN,
        source_role="file",
        raw_reference=V2_DOCUMENT,
        strict_4_required=False,
    )


def test_local_workspace_without_organization_keeps_exact_public_lineage(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    source_id = _seed_local_workspace(db)
    access = DataCenterAccessContext(
        sandbox_id=SANDBOX,
        organization_id="",
        viewer_user_id=OWNER,
        role="organization_admin",
    )

    bundle = collect_client_fact_bundle(
        db,
        CLIENT,
        viewer_user_id=OWNER,
        sandbox_id=SANDBOX,
        organization_id="",
        access_context=access,
    )

    assert source_id in bundle.shared_source_registry_ids
    assert any(document.id == V2_DOCUMENT for document in bundle.documents)
    assert source_id in eligible_shared_document_source_ids(
        db,
        source_registry_ids=[source_id],
        client_id=CLIENT,
        sandbox_id=SANDBOX,
        organization_id="",
    )
    assert _resolve_team_context_for_async_worker(
        db,
        WorkspaceContext(sandbox_id=SANDBOX, kind="local", organization_id=""),
    ) == {
        "organization_id": "",
        "owner_user_id": OWNER,
        "department_id": "",
        "visibility_scope": "project_public",
    }


def test_organization_workspace_with_missing_organization_id_fails_closed(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.execute(
        """
        INSERT INTO sandboxes(id, kind, name, status, organization_id, created_at, updated_at)
        VALUES('sandbox-broken-org', 'organization', '缺失组织编号', 'active', '', ?, ?)
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at)
        VALUES('client-broken-org', 'sandbox-broken-org', '错误组织客户', '', '', '', '', '', ?, ?)
        """,
        (NOW, NOW),
    )
    access = DataCenterAccessContext(
        sandbox_id="sandbox-broken-org",
        organization_id="",
        viewer_user_id="viewer-broken-org",
        role="organization_admin",
    )

    with pytest.raises(ValueError, match="verified workspace access context required"):
        collect_client_fact_bundle(
            db,
            "client-broken-org",
            viewer_user_id="viewer-broken-org",
            sandbox_id="sandbox-broken-org",
            organization_id="",
            access_context=access,
        )


def test_local_draft_resolves_verified_current_operator_as_document_owner(tmp_path: Path) -> None:
    """未建立正式本地身份时，资料和任务仍必须认同一个持久化操作者。"""

    db = Database(tmp_path / "app.db")
    ensure_sandbox_registry(db)
    db.execute(
        """
        INSERT INTO operators(id, name, role, team, color, is_current, created_at, updated_at)
        VALUES('op_local_draft', '本机操作者', '首席咨询助理', '本机', '#5B7BFE', 1, ?, ?)
        """,
        (NOW, NOW),
    )
    db.set_setting("current_operator_id", "op_local_draft")

    assert _resolve_team_context_for_async_worker(
        db,
        WorkspaceContext(
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            kind="local",
            organization_id="",
        ),
    ) == {
        "organization_id": "",
        "owner_user_id": "op_local_draft",
        "department_id": "",
        "visibility_scope": "project_public",
    }


def test_local_draft_rejects_unverified_operator_setting(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    ensure_sandbox_registry(db)
    db.execute(
        """
        INSERT INTO operators(id, name, role, team, color, is_current, created_at, updated_at)
        VALUES('op_not_current', '非当前操作者', '成员', '本机', '#5B7BFE', 0, ?, ?)
        """,
        (NOW, NOW),
    )
    db.set_setting("current_operator_id", "op_not_current")

    assert _resolve_team_context_for_async_worker(
        db,
        WorkspaceContext(
            sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
            kind="local",
            organization_id="",
        ),
    ) == {}


def test_organization_worker_uses_frozen_importing_member_scope(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")

    assert _resolve_team_context_for_async_worker(
        db,
        WorkspaceContext(
            sandbox_id="sbx_org",
            kind="organization",
            organization_id="org_yiyu",
            user_id="emp_linjiawei",
            session_user={
                "id": "emp_linjiawei",
                "organizationId": "org_yiyu",
                "departmentId": "department_tech",
                "accountStatus": "approved",
                "membershipStatus": "approved",
            },
        ),
    ) == {
        "organization_id": "org_yiyu",
        "owner_user_id": "emp_linjiawei",
        "department_id": "department_tech",
        "visibility_scope": "project_public",
    }


def test_organization_worker_rejects_mismatched_frozen_member_scope(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "app.db")

    assert _resolve_team_context_for_async_worker(
        db,
        WorkspaceContext(
            sandbox_id="sbx_org",
            kind="organization",
            organization_id="org_yiyu",
            user_id="emp_foreign",
            session_user={
                "id": "emp_foreign",
                "organizationId": "org_foreign",
                "departmentId": "department_foreign",
                "accountStatus": "approved",
                "membershipStatus": "approved",
            },
        ),
    ) == {
        "organization_id": "org_yiyu",
        "visibility_scope": "project_public",
    }
