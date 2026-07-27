"""工作台回答输入清单元依赖候选合同。

清单指纹只证明服务器收集器声明的完整输入集合；它不属于会议、任务或事件线，不能
改变回答用途。当前文件只验证候选授权能力，不注册任何运行入口，也不触碰真实数据库。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.derived_projection_access import (
    CHAT_MESSAGE,
    ENTITY_GROUNDED_PURPOSE,
    MIXED_GROUNDED_PURPOSE,
    PROJECTION_INPUT_MANIFEST,
    ProjectionDependency,
    SOURCE_FREE_PURPOSE,
    authorize_derived_projection,
    chat_message_projection_dependency,
    replace_projection_dependencies_in_transaction,
    resolve_projection_entity_dependencies,
)
from app.services.source_registry_store import register_source


NOW = "2026-07-23T00:00:00Z"


def _seed_workspace(tmp_path: Path) -> tuple[TestClient, dict[str, str]]:
    client = TestClient(create_app(tmp_path / "data"))
    client.__enter__()
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "回答输入清单元依赖测试",
            "alias": "",
            "domain": "测试",
            "type": "内部",
            "intro": "验证清单不是业务实体",
            "stage": "active",
        },
    )
    assert response.status_code == 200, response.text
    client_id = str(response.json()["id"])
    ids = {
        "client": client_id,
        "thread": "manifest-meta-thread",
        "user": "manifest-meta-user",
        "assistant": "manifest-meta-assistant",
    }
    db = client.app.state.app_state.db
    db.execute(
        "INSERT INTO chat_threads(id, client_id, title, created_at, updated_at) VALUES(?, ?, '测试', ?, ?)",
        (ids["thread"], client_id, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO chat_messages(id, thread_id, role, content, evidence_json, status, created_at)
        VALUES(?, ?, 'user', '请根据输入回答', '[]', 'success', ?)
        """,
        (ids["user"], ids["thread"], NOW),
    )
    db.execute(
        """
        INSERT INTO chat_messages(id, thread_id, role, content, evidence_json, status, created_at)
        VALUES(?, ?, 'assistant', '候选回答', '[]', 'success', ?)
        """,
        (ids["assistant"], ids["thread"], NOW),
    )
    return client, ids


def _scope(db, client_id: str) -> tuple[str, str]:
    row = db.fetchone(
        """
        SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
          FROM clients c JOIN sandboxes s ON s.id = c.sandbox_id
         WHERE c.id = ?
        """,
        (client_id,),
    )
    assert row is not None
    return str(row["sandbox_id"]), str(row["organization_id"] or "")


def _prompt(db, ids: dict[str, str]) -> ProjectionDependency:
    return chat_message_projection_dependency(
        db, message_id=ids["user"], client_id=ids["client"]
    )


def _manifest(identifier: str = "manifest-1", version: str = "fingerprint-v1") -> ProjectionDependency:
    return ProjectionDependency(PROJECTION_INPUT_MANIFEST, identifier, version)


def _resolver(versions: dict[str, str]):
    return {
        PROJECTION_INPUT_MANIFEST: lambda identifiers: {
            identifier: versions[identifier]
            for identifier in identifiers
            if identifier in versions
        }
    }


def _save(
    db,
    ids: dict[str, str],
    *,
    purpose: str,
    dependencies: tuple[ProjectionDependency, ...],
    sources: tuple[str, ...] = (),
    resolvers=None,
    require_manifest: bool = False,
) -> None:
    sandbox_id, organization_id = _scope(db, ids["client"])
    db.run_in_transaction(
        lambda conn: replace_projection_dependencies_in_transaction(
            db,
            conn,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            authorized_at=NOW,
            source_dependencies=sources,
            authorization_purpose=purpose,
            entity_dependencies=dependencies,
            entity_version_resolvers=resolvers,
            require_projection_input_manifest=require_manifest,
        )
    )


def test_manifest_requires_explicit_resolver_and_current_nonempty_version(tmp_path: Path) -> None:
    client, ids = _seed_workspace(tmp_path)
    try:
        db = client.app.state.app_state.db
        dependencies = (_prompt(db, ids), _manifest())
        with pytest.raises(ValueError, match="manifest resolver is required"):
            _save(db, ids, purpose=SOURCE_FREE_PURPOSE, dependencies=dependencies)
        with pytest.raises(ValueError, match="manifest version is missing"):
            _save(
                db,
                ids,
                purpose=SOURCE_FREE_PURPOSE,
                dependencies=(_prompt(db, ids), _manifest(version="")),
                resolvers=_resolver({"manifest-1": ""}),
            )
        with pytest.raises(ValueError, match="manifest version is missing"):
            _save(
                db,
                ids,
                purpose=SOURCE_FREE_PURPOSE,
                dependencies=dependencies,
                resolvers=_resolver({"manifest-1": ""}),
            )

        _save(
            db,
            ids,
            purpose=SOURCE_FREE_PURPOSE,
            dependencies=dependencies,
            resolvers=_resolver({"manifest-1": "fingerprint-v1"}),
        )
        assert authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
        ).reason == "projection_input_manifest_resolver_missing"
        assert authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
            entity_version_resolvers=_resolver({"manifest-1": "fingerprint-v1"}),
        ).allowed is True
        empty_current = authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
            entity_version_resolvers=_resolver({"manifest-1": ""}),
        )
        assert empty_current.allowed is False
        assert empty_current.reason == "projection_input_manifest_version_missing"
        changed = authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
            entity_version_resolvers=_resolver({"manifest-1": "fingerprint-v2"}),
        )
        assert changed.allowed is False
        assert changed.reason == "projection_input_manifest_changed"
        failed = authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
            entity_version_resolvers={
                PROJECTION_INPUT_MANIFEST: lambda _ids: (_ for _ in ()).throw(RuntimeError("boom"))
            },
        )
        assert failed.allowed is False
        assert failed.reason == "projection_input_manifest_authorization_failed"
    finally:
        client.__exit__(None, None, None)


def test_legacy_answer_is_compatible_until_strict_manifest_contract_is_enabled(tmp_path: Path) -> None:
    client, ids = _seed_workspace(tmp_path)
    try:
        db = client.app.state.app_state.db
        _save(db, ids, purpose=SOURCE_FREE_PURPOSE, dependencies=(_prompt(db, ids),))
        assert authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
        ).allowed is True
        strict = authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
            require_projection_input_manifest=True,
        )
        assert strict.allowed is False
        assert strict.reason == "projection_input_manifest_missing"
        with pytest.raises(ValueError, match="manifest dependency is required"):
            _save(
                db,
                ids,
                purpose=SOURCE_FREE_PURPOSE,
                dependencies=(_prompt(db, ids),),
                require_manifest=True,
            )
    finally:
        client.__exit__(None, None, None)


def test_duplicate_manifest_is_rejected_on_publish_and_read(tmp_path: Path) -> None:
    client, ids = _seed_workspace(tmp_path)
    try:
        db = client.app.state.app_state.db
        with pytest.raises(ValueError, match="manifest dependency is duplicated"):
            _save(
                db,
                ids,
                purpose=SOURCE_FREE_PURPOSE,
                dependencies=(_prompt(db, ids), _manifest(), _manifest("manifest-2")),
                resolvers=_resolver(
                    {"manifest-1": "fingerprint-v1", "manifest-2": "fingerprint-v1"}
                ),
            )
        _save(
            db,
            ids,
            purpose=SOURCE_FREE_PURPOSE,
            dependencies=(_prompt(db, ids), _manifest()),
            resolvers=_resolver({"manifest-1": "fingerprint-v1"}),
        )
        sandbox_id, organization_id = _scope(db, ids["client"])
        db.execute(
            """
            INSERT INTO derived_projection_source_dependencies(
                projection_type, projection_id, client_id, dependency_type,
                dependency_id, dependency_version, authorized_sandbox_id,
                authorized_organization_id, authorized_at
            ) VALUES(?, ?, ?, ?, 'manifest-2', 'fingerprint-v1', ?, ?, ?)
            """,
            (
                CHAT_MESSAGE,
                ids["assistant"],
                ids["client"],
                PROJECTION_INPUT_MANIFEST,
                sandbox_id,
                organization_id,
                NOW,
            ),
        )
        authorization = authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
            entity_version_resolvers=_resolver(
                {"manifest-1": "fingerprint-v1", "manifest-2": "fingerprint-v1"}
            ),
        )
        assert authorization.allowed is False
        assert authorization.reason == "projection_input_manifest_duplicate"
    finally:
        client.__exit__(None, None, None)


def test_manifest_is_meta_only_and_mixed_answer_purpose_stays_mixed(tmp_path: Path) -> None:
    client, ids = _seed_workspace(tmp_path)
    try:
        db = client.app.state.app_state.db
        sandbox_id, organization_id = _scope(db, ids["client"])
        db.execute(
            """
            INSERT INTO event_lines(
                id, sandbox_id, organization_id, name, kind, status,
                primary_client_id, created_at, updated_at
            ) VALUES('manifest-event', ?, ?, '正式事件线', 'custom', 'active', ?, ?, ?)
            """,
            (sandbox_id, organization_id, ids["client"], NOW, NOW),
        )
        event = resolve_projection_entity_dependencies(
            db,
            dependency_refs=(("event_line", "manifest-event"),),
            client_id=ids["client"],
            sandbox_id=sandbox_id,
            organization_id=organization_id,
        )[0]
        with pytest.raises(ValueError, match="Empty chat projection purpose"):
            _save(
                db,
                ids,
                purpose=ENTITY_GROUNDED_PURPOSE,
                dependencies=(_prompt(db, ids), _manifest()),
                resolvers=_resolver({"manifest-1": "fingerprint-v1"}),
            )

        document_id = "manifest-document"
        v2_document_id = "manifest-v2-document"
        db.execute(
            """
            INSERT INTO documents(
                id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
                organization_id, owner_user_id, source_entity_type, source_entity_id,
                visibility_scope, content_domain, lifecycle_status, is_searchable
            ) VALUES(?, ?, '清单证据', '/tmp/manifest.md', 'md', 'upload', '清单证据',
                     '[]', ?, ?, 'manifest-owner', 'document', ?,
                     'project_public', 'work', 'active', 1)
            """,
            (document_id, ids["client"], NOW, organization_id, document_id),
        )
        db.execute(
            """
            INSERT INTO v2_documents(
                id, client_id, document_id, original_path, managed_path, file_name, kind,
                parse_status, preview_text, imported_at, updated_at, organization_id,
                owner_user_id, source_entity_type, source_entity_id, visibility_scope,
                content_domain, lifecycle_status, is_searchable
            ) VALUES(?, ?, ?, '/tmp/manifest.md', '/tmp/manifest.md', 'manifest.md', 'md',
                     'ready', '清单证据', ?, ?, ?, 'manifest-owner', 'document', ?,
                     'project_public', 'work', 'active', 1)
            """,
            (v2_document_id, ids["client"], document_id, NOW, NOW, organization_id, document_id),
        )
        source_id = register_source(
            db,
            source_type="file_import",
            source_channel="local_workspace",
            source_owner="manifest-owner",
            client_id=ids["client"],
            user_id="manifest-owner",
            org_id=organization_id,
            sandbox_id=sandbox_id,
            visibility_scope="project_public",
            content="清单证据",
            source_role="file",
            raw_reference=v2_document_id,
            strict_4_required=False,
        )
        _save(
            db,
            ids,
            purpose=MIXED_GROUNDED_PURPOSE,
            dependencies=(_prompt(db, ids), event, _manifest()),
            sources=(source_id,),
            resolvers=_resolver({"manifest-1": "fingerprint-v1"}),
        )
        authorization = authorize_derived_projection(
            db,
            projection_type=CHAT_MESSAGE,
            projection_id=ids["assistant"],
            client_id=ids["client"],
            entity_version_resolvers=_resolver({"manifest-1": "fingerprint-v1"}),
        )
        assert authorization.allowed is True
        assert authorization.authorization_purpose == MIXED_GROUNDED_PURPOSE
    finally:
        client.__exit__(None, None, None)
