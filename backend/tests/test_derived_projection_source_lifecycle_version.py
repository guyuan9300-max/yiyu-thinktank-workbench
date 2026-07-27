from __future__ import annotations

import sys
from pathlib import Path

import pytest


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.services.derived_projection_access import (
    AUTHORIZATION_SNAPSHOT,
    SOURCE_REGISTRY,
    VERIFIED_SNAPSHOT_ID,
    authorize_derived_projection,
    replace_projection_dependencies_in_transaction,
)
from app.services.source_lifecycle import (
    SourceLifecycleError,
    ensure_lifecycle_version_schema,
    ensure_schema as ensure_source_lifecycle_schema,
    load_authorized_active_source_versions,
)
from app.services.source_registry_store import register_source


NOW = "2026-07-20T12:00:00Z"
SANDBOX_ID = "sandbox-derived-source-version"
ORGANIZATION_ID = "org-derived-source-version"
CLIENT_ID = "client-derived-source-version"
DOCUMENT_ID = "document-derived-source-version"
V2_DOCUMENT_ID = "v2-document-derived-source-version"
PROJECTION_TYPE = "source-lifecycle-version-contract"
PROJECTION_ID = "projection-source-lifecycle-version"
OWNER_ID = "user-derived-source-version"


def _seed_authorized_source(
    db: Database, *, initialize_lifecycle: bool = True
) -> str:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, organization_name,
            created_at, updated_at
        ) VALUES(?, 'organization', '派生来源代次测试', 'active', ?, '测试组织', ?, ?)
        """,
        (SANDBOX_ID, ORGANIZATION_ID, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '派生来源代次客户', '', '测试', '机构', '', 'active', ?, ?)
        """,
        (CLIENT_ID, SANDBOX_ID, NOW, NOW),
    )
    if initialize_lifecycle:
        ensure_source_lifecycle_schema(db)
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            organization_id, owner_user_id, source_entity_type, source_entity_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, '代次证据', '/tmp/source-version.md', 'md', 'upload', '代次证据',
                 '[]', ?, ?, ?, 'document', ?, 'project_public', 'work', 'active', 1)
        """,
        (DOCUMENT_ID, CLIENT_ID, NOW, ORGANIZATION_ID, OWNER_ID, DOCUMENT_ID),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, imported_at, updated_at, organization_id,
            owner_user_id, source_entity_type, source_entity_id, visibility_scope,
            content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, ?, '/tmp/source-version.md', '/tmp/source-version.md',
                 '代次证据.md', 'md', 'ready', '代次证据', ?, ?, ?, ?, 'document', ?,
                 'project_public', 'work', 'active', 1)
        """,
        (
            V2_DOCUMENT_ID,
            CLIENT_ID,
            DOCUMENT_ID,
            NOW,
            NOW,
            ORGANIZATION_ID,
            OWNER_ID,
            DOCUMENT_ID,
        ),
    )
    return register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner=OWNER_ID,
        client_id=CLIENT_ID,
        user_id=OWNER_ID,
        org_id=ORGANIZATION_ID,
        sandbox_id=SANDBOX_ID,
        visibility_scope="project_public",
        content="代次证据",
        source_role="file",
        raw_reference=V2_DOCUMENT_ID,
        strict_4_required=False,
    )


def _save_projection(db: Database, source_id: str) -> None:
    db.run_in_transaction(
        lambda connection: replace_projection_dependencies_in_transaction(
            db,
            connection,
            projection_type=PROJECTION_TYPE,
            projection_id=PROJECTION_ID,
            client_id=CLIENT_ID,
            sandbox_id=SANDBOX_ID,
            organization_id=ORGANIZATION_ID,
            authorized_at=NOW,
            source_dependencies=(source_id,),
        )
    )


def _simulate_legacy_database_without_lifecycle_version(db: Database) -> None:
    """Only for isolated tests of a database created before the P0+ column."""

    db.execute("DROP INDEX IF EXISTS idx_source_registry_lifecycle_scope")
    db.execute("ALTER TABLE source_registry DROP COLUMN lifecycle_version")
    assert db.has_column("source_registry", "lifecycle_version") is False


def test_source_dependency_records_version_and_revoke_restore_cannot_reauthorize_old_projection(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "source-version.db")
    source_id = _seed_authorized_source(db)
    _save_projection(db, source_id)

    dependency = db.fetchone(
        """
        SELECT dependency_version
        FROM derived_projection_source_dependencies
        WHERE projection_type = ? AND projection_id = ?
          AND dependency_type = ? AND dependency_id = ?
        """,
        (PROJECTION_TYPE, PROJECTION_ID, SOURCE_REGISTRY, source_id),
    )
    assert dependency is not None
    assert str(dependency["dependency_version"]) == "1"
    assert authorize_derived_projection(
        db,
        projection_type=PROJECTION_TYPE,
        projection_id=PROJECTION_ID,
        client_id=CLIENT_ID,
    ).allowed

    db.execute(
        """
        UPDATE source_registry
        SET status = 'revoked', lifecycle_version = lifecycle_version + 1, updated_at = ?
        WHERE source_id = ?
        """,
        ("2026-07-20T12:10:00Z", source_id),
    )
    db.execute(
        """
        UPDATE source_registry
        SET status = 'active', lifecycle_version = lifecycle_version + 1, updated_at = ?
        WHERE source_id = ?
        """,
        ("2026-07-20T12:20:00Z", source_id),
    )

    restored = authorize_derived_projection(
        db,
        projection_type=PROJECTION_TYPE,
        projection_id=PROJECTION_ID,
        client_id=CLIENT_ID,
    )
    assert restored.allowed is False
    assert restored.reason == "source_lifecycle_version_changed"


def test_legacy_source_dependency_without_version_fails_closed(tmp_path: Path) -> None:
    db = Database(tmp_path / "legacy-source-version.db")
    source_id = _seed_authorized_source(db)
    _save_projection(db, source_id)
    db.execute(
        """
        UPDATE derived_projection_source_dependencies
        SET dependency_version = ''
        WHERE projection_type = ? AND projection_id = ?
          AND dependency_type = ? AND dependency_id = ?
        """,
        (PROJECTION_TYPE, PROJECTION_ID, SOURCE_REGISTRY, source_id),
    )

    authorization = authorize_derived_projection(
        db,
        projection_type=PROJECTION_TYPE,
        projection_id=PROJECTION_ID,
        client_id=CLIENT_ID,
    )

    assert authorization.allowed is False
    assert authorization.reason == "source_lifecycle_version_missing"


def test_legacy_timestamp_and_version_id_cannot_reauthorize_without_lifecycle_version(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "missing-lifecycle-version.db")
    _simulate_legacy_database_without_lifecycle_version(db)
    source_id = _seed_authorized_source(db, initialize_lifecycle=False)
    before = db.fetchone(
        "SELECT version_id, updated_at FROM source_registry WHERE source_id = ?",
        (source_id,),
    )
    assert before is not None
    db.executemany(
        """
        INSERT INTO derived_projection_source_dependencies(
            projection_type, projection_id, client_id,
            dependency_type, dependency_id, dependency_version,
            authorized_sandbox_id, authorized_organization_id, authorized_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                PROJECTION_TYPE,
                PROJECTION_ID,
                CLIENT_ID,
                AUTHORIZATION_SNAPSHOT,
                VERIFIED_SNAPSHOT_ID,
                "",
                SANDBOX_ID,
                ORGANIZATION_ID,
                NOW,
            ),
            (
                PROJECTION_TYPE,
                PROJECTION_ID,
                CLIENT_ID,
                SOURCE_REGISTRY,
                source_id,
                "1",
                SANDBOX_ID,
                ORGANIZATION_ID,
                NOW,
            ),
        ],
    )

    # 同一时刻撤销再恢复时，这两个旧字段可以完全不变，因此不能充当单调代次。
    db.execute(
        "UPDATE source_registry SET status = 'revoked', updated_at = ? WHERE source_id = ?",
        (str(before["updated_at"]), source_id),
    )
    db.execute(
        "UPDATE source_registry SET status = 'active', updated_at = ? WHERE source_id = ?",
        (str(before["updated_at"]), source_id),
    )
    after = db.fetchone(
        "SELECT version_id, updated_at FROM source_registry WHERE source_id = ?",
        (source_id,),
    )
    assert after is not None
    assert (after["version_id"], after["updated_at"]) == (
        before["version_id"],
        before["updated_at"],
    )

    authorization = authorize_derived_projection(
        db,
        projection_type=PROJECTION_TYPE,
        projection_id=PROJECTION_ID,
        client_id=CLIENT_ID,
    )
    assert authorization.allowed is False
    assert authorization.reason == "source_lifecycle_schema_missing"


def test_minimal_lifecycle_version_initializer_is_idempotent(tmp_path: Path) -> None:
    db = Database(tmp_path / "minimal-lifecycle-version.db")
    _simulate_legacy_database_without_lifecycle_version(db)
    for table_name in (
        "source_lifecycle_effects",
        "source_lifecycle_command_targets",
        "source_lifecycle_commands",
        "source_lifecycle_remote_events",
    ):
        db.execute(f"DROP TABLE IF EXISTS {table_name}")
    assert db.has_column("source_registry", "lifecycle_version") is False
    assert db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_lifecycle_commands'"
    ) is None

    ensure_lifecycle_version_schema(db)
    ensure_lifecycle_version_schema(db)

    assert db.has_column("source_registry", "lifecycle_version") is True
    assert db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_lifecycle_commands'"
    ) is None


def test_fresh_database_can_persist_projection_after_startup_version_initializer(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "fresh-startup-initializer.db")
    ensure_lifecycle_version_schema(db)
    source_id = _seed_authorized_source(db, initialize_lifecycle=False)

    _save_projection(db, source_id)

    dependency = db.fetchone(
        """
        SELECT dependency_version
        FROM derived_projection_source_dependencies
        WHERE projection_type = ? AND projection_id = ?
          AND dependency_type = ? AND dependency_id = ?
        """,
        (PROJECTION_TYPE, PROJECTION_ID, SOURCE_REGISTRY, source_id),
    )
    assert dependency is not None
    assert str(dependency["dependency_version"]) == "1"
    assert authorize_derived_projection(
        db,
        projection_type=PROJECTION_TYPE,
        projection_id=PROJECTION_ID,
        client_id=CLIENT_ID,
    ).allowed


def test_local_sandbox_uses_empty_organization_without_weakening_sandbox_isolation(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "local-sandbox-version.db")
    local_sandbox = "sandbox-derived-source-local"
    local_client = "client-derived-source-local"
    local_document = "document-derived-source-local"
    local_v2_document = "v2-document-derived-source-local"
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, organization_name,
            created_at, updated_at
        ) VALUES(?, 'local', '本地派生来源测试', 'active', '', '', ?, ?)
        """,
        (local_sandbox, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, '本地派生来源客户', '', '测试', '机构', '', 'active', ?, ?)
        """,
        (local_client, local_sandbox, NOW, NOW),
    )
    ensure_source_lifecycle_schema(db)
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            organization_id, owner_user_id, source_entity_type, source_entity_id,
            visibility_scope, content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, '本地代次证据', '/tmp/local-source-version.md', 'md', 'upload',
                 '本地代次证据', '[]', ?, '', ?, 'document', ?, 'project_public',
                 'work', 'active', 1)
        """,
        (local_document, local_client, NOW, OWNER_ID, local_document),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            parse_status, preview_text, imported_at, updated_at, organization_id,
            owner_user_id, source_entity_type, source_entity_id, visibility_scope,
            content_domain, lifecycle_status, is_searchable
        ) VALUES(?, ?, ?, '/tmp/local-source-version.md', '/tmp/local-source-version.md',
                 '本地代次证据.md', 'md', 'ready', '本地代次证据', ?, ?, '', ?,
                 'document', ?, 'project_public', 'work', 'active', 1)
        """,
        (
            local_v2_document,
            local_client,
            local_document,
            NOW,
            NOW,
            OWNER_ID,
            local_document,
        ),
    )
    source_id = register_source(
        db,
        source_type="file_import",
        source_channel="local_workspace",
        source_owner=OWNER_ID,
        client_id=local_client,
        user_id=OWNER_ID,
        org_id="",
        sandbox_id=local_sandbox,
        visibility_scope="project_public",
        content="本地代次证据",
        source_role="file",
        raw_reference=local_v2_document,
        strict_4_required=False,
    )

    db.run_in_transaction(
        lambda connection: replace_projection_dependencies_in_transaction(
            db,
            connection,
            projection_type=PROJECTION_TYPE,
            projection_id="projection-source-lifecycle-local",
            client_id=local_client,
            sandbox_id=local_sandbox,
            organization_id="",
            authorized_at=NOW,
            source_dependencies=(source_id,),
        )
    )

    authorization = authorize_derived_projection(
        db,
        projection_type=PROJECTION_TYPE,
        projection_id="projection-source-lifecycle-local",
        client_id=local_client,
    )
    assert authorization.allowed is True
    assert authorization.organization_id == ""

    with pytest.raises(SourceLifecycleError) as cross_sandbox:
        load_authorized_active_source_versions(
            db,
            actor_scope={
                "actor_id": OWNER_ID,
                "client_id": local_client,
                "sandbox_id": SANDBOX_ID,
                "organization_id": "",
            },
            source_ids=(source_id,),
        )
    assert cross_sandbox.value.code == "actor_workspace_not_found"


def test_organization_sandbox_requires_matching_organization(tmp_path: Path) -> None:
    db = Database(tmp_path / "organization-scope-version.db")
    source_id = _seed_authorized_source(db)

    with pytest.raises(SourceLifecycleError) as missing_organization:
        load_authorized_active_source_versions(
            db,
            actor_scope={
                "actor_id": OWNER_ID,
                "client_id": CLIENT_ID,
                "sandbox_id": SANDBOX_ID,
                "organization_id": "",
            },
            source_ids=(source_id,),
        )
    assert missing_organization.value.code == "organization_scope_required"
