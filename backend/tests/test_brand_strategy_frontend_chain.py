from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from app.db import BACKEND_SCHEMA_VERSION, Database
from app.main import create_app
from app.services.data_center_access import DataCenterAccessContext
from app.services.narrative_collector import collect_client_fact_bundle
from app.services.narrative_mirror_access import current_narrative_input_fingerprints
from app.services.sandbox_registry import activate_sandbox
from app.services.strategic_context import (
    build_strategic_context_for_prompt,
    get_strategic_context_for_prompt,
)
from tests.verified_workspace import bind_verified_organization_identity


def _create_workspace(
    client: TestClient,
    key: str,
    *,
    user_id: str,
    role: str = "employee",
) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": f"战略链测试 {key}",
            "cloudApiUrl": f"https://{key}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org-{key}",
        organization_name=f"战略链测试 {key}",
        cloud_instance_id=f"cli-{key}",
        user_id=user_id,
        full_name=f"测试用户 {user_id}",
        primary_role=role,
        online=False,
    )
    return sandbox_id


def _create_client(client: TestClient, key: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": f"战略链客户 {key}",
            "alias": "",
            "domain": "战略数据库链路回归",
            "type": "公益组织",
            "intro": "仅存在于临时测试数据库",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _upload_doc(
    client: TestClient,
    client_id: str,
    doc_type: str,
    content: str,
    *,
    expected_revision: int = 0,
):
    return client.post(
        f"/api/v1/clients/{client_id}/strategic-docs",
        json={
            "docType": doc_type,
            "fileName": f"{doc_type}.md",
            "mdContent": content,
            "expectedRevision": expected_revision,
        },
    )


def _seed_docs(client: TestClient, client_id: str) -> None:
    strategy = _upload_doc(
        client,
        client_id,
        "strategy",
        "# 战略\n以长期陪伴和可验证成效推动公益组织能力成长。",
    )
    methodology = _upload_doc(
        client,
        client_id,
        "methodology",
        "# 方法论\n以事实澄清、共同设计、迭代复盘形成稳定闭环。",
    )
    assert strategy.status_code == 200, strategy.text
    assert methodology.status_code == 200, methodology.text


def _valid_model_payload() -> dict:
    stakeholders = []
    for index in range(3):
        stakeholders.append(
            {
                "name": f"关键相关方{index + 1}",
                "rationale": "该角色直接影响战略落地和反馈闭环。",
                "distinguishing_feature": "其决策与反馈需求具有独立性。",
                "core_message": "需要看见清晰目标、真实证据与持续改进结果。",
                "desired_action": "参与共创并持续反馈。",
                "key_examples": [],
            }
        )
    return {
        "strategic_objective": "战略主张" * 15,
        "strategic_objective_sources": ["战略目标", "机构使命"],
        "methodology": "组织方法" * 15,
        "methodology_sources": ["行动路径", "复盘机制"],
        "stakeholders": stakeholders,
    }


def _install_valid_model(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "_qwen_generate",
        lambda **_kwargs: _valid_model_payload(),
    )


def test_fresh_database_contains_complete_brand_strategy_schema(tmp_path: Path) -> None:
    db = Database(tmp_path / "fresh.db")
    try:
        assert db.get_schema_version() == BACKEND_SCHEMA_VERSION
        strategic_columns = {
            str(row["name"])
            for row in db.conn.execute(
                "PRAGMA table_info(client_strategic_documents)"
            ).fetchall()
        }
        extract_columns = {
            str(row["name"])
            for row in db.conn.execute(
                "PRAGMA table_info(client_brand_strategy_extracts)"
            ).fetchall()
        }
        assert {
            "client_id",
            "sandbox_id",
            "organization_id",
            "doc_type",
            "md_content",
            "content_sha256",
            "revision",
        }.issubset(strategic_columns)
        assert {
            "client_id",
            "sandbox_id",
            "organization_id",
            "source_strategy_md_hash",
            "source_methodology_md_hash",
            "confirmed_by",
            "confirmed_at",
            "revision",
        }.issubset(extract_columns)
    finally:
        db.conn.close()


def test_upload_extract_edit_confirm_and_conflict_chain(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        _create_workspace(client, "positive", user_id="consultant-a")
        client_id = _create_client(client, "positive")

        empty = client.get(f"/api/v1/clients/{client_id}/strategic-docs")
        assert empty.status_code == 200
        assert empty.json()["hasStrategy"] is False

        _seed_docs(client, client_id)
        conflict = _upload_doc(
            client,
            client_id,
            "strategy",
            "# 冲突覆盖\n这次不应写入。",
            expected_revision=0,
        )
        assert conflict.status_code == 409
        docs = client.get(f"/api/v1/clients/{client_id}/strategic-docs").json()
        assert docs["strategy"]["revision"] == 1
        assert "冲突覆盖" not in docs["strategy"]["mdContent"]

        _install_valid_model(client, monkeypatch)
        extracted = client.post(
            "/api/v1/intelligence/brand-mirror/strategy-extract",
            json={"clientId": client_id},
        )
        assert extracted.status_code == 200, extracted.text
        assert extracted.json()["revision"] == 1
        assert extracted.json()["error"] is None
        assert len(extracted.json()["sourceStrategyMdHash"]) == 64

        edited = client.put(
            "/api/v1/intelligence/brand-mirror/strategy-extract",
            json={
                "clientId": client_id,
                "strategicObjective": "用可验证成效推动组织长期成长。",
                "methodology": "事实澄清、共同设计、行动复盘形成循环。",
                "expectedRevision": 1,
            },
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["extract"]["revision"] == 2
        assert edited.json()["extract"]["confirmedAt"] is None

        stale_edit = client.put(
            "/api/v1/intelligence/brand-mirror/strategy-extract",
            json={
                "clientId": client_id,
                "strategicObjective": "过期窗口不应覆盖。",
                "methodology": "旧版本不应覆盖。",
                "expectedRevision": 1,
            },
        )
        assert stale_edit.status_code == 409

        confirmed = client.post(
            "/api/v1/intelligence/brand-mirror/strategy-extract/confirm",
            json={"clientId": client_id, "expectedRevision": 2},
        )
        assert confirmed.status_code == 200, confirmed.text
        confirmed_extract = confirmed.json()["extract"]
        assert confirmed_extract["revision"] == 3
        assert confirmed_extract["confirmedBy"] == "consultant-a"
        assert confirmed_extract["confirmedAt"]

        duplicate_confirm = client.post(
            "/api/v1/intelligence/brand-mirror/strategy-extract/confirm",
            json={"clientId": client_id, "expectedRevision": 2},
        )
        assert duplicate_confirm.status_code == 409

        reextracted = client.post(
            "/api/v1/intelligence/brand-mirror/strategy-extract",
            json={"clientId": client_id},
        )
        assert reextracted.status_code == 200, reextracted.text
        assert reextracted.json()["revision"] == 4
        assert reextracted.json()["confirmedAt"] is None

        replaced = _upload_doc(
            client,
            client_id,
            "strategy",
            "# 新战略\n以新的长期目标校准全部行动。",
            expected_revision=1,
        )
        assert replaced.status_code == 200, replaced.text
        assert replaced.json()["revision"] == 2
        stale = client.get(
            f"/api/v1/intelligence/brand-mirror/strategy-extract?clientId={client_id}"
        )
        assert stale.status_code == 200
        assert stale.json()["extract"]["isStale"] is True
        stale_confirm = client.post(
            "/api/v1/intelligence/brand-mirror/strategy-extract/confirm",
            json={"clientId": client_id, "expectedRevision": 4},
        )
        assert stale_confirm.status_code == 409


def test_scope_and_viewer_permissions_fail_closed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        sandbox_a = _create_workspace(client, "scope-a", user_id="editor-a")
        client_a = _create_client(client, "scope-a")
        _seed_docs(client, client_a)
        _install_valid_model(client, monkeypatch)
        extracted = client.post(
            "/api/v1/intelligence/brand-mirror/strategy-extract",
            json={"clientId": client_a},
        )
        assert extracted.status_code == 200, extracted.text

        bind_verified_organization_identity(
            client,
            sandbox_a,
            organization_id="org-scope-a",
            organization_name="战略链测试 scope-a",
            cloud_instance_id="cli-scope-a",
            user_id="viewer-a",
            full_name="只读用户",
            primary_role="viewer",
            online=False,
        )
        assert client.get(
            f"/api/v1/clients/{client_a}/strategic-docs"
        ).status_code == 200
        assert client.get(
            f"/api/v1/intelligence/brand-mirror/strategy-extract?clientId={client_a}"
        ).status_code == 200
        assert _upload_doc(
            client,
            client_a,
            "strategy",
            "# 无权覆盖\n不应写入。",
            expected_revision=1,
        ).status_code == 403
        assert client.post(
            "/api/v1/intelligence/brand-mirror/strategy-extract",
            json={"clientId": client_a},
        ).status_code == 403
        assert client.put(
            "/api/v1/intelligence/brand-mirror/strategy-extract",
            json={
                "clientId": client_a,
                "strategicObjective": "无权编辑",
                "methodology": "无权编辑",
                "expectedRevision": 1,
            },
        ).status_code == 403
        assert client.post(
            "/api/v1/intelligence/brand-mirror/strategy-extract/confirm",
            json={"clientId": client_a, "expectedRevision": 1},
        ).status_code == 403

        _create_workspace(client, "scope-b", user_id="editor-b")
        assert client.get(
            f"/api/v1/clients/{client_a}/strategic-docs"
        ).status_code == 404
        assert client.get(
            f"/api/v1/intelligence/brand-mirror/strategy-extract?clientId={client_a}"
        ).status_code == 404
        assert client.put(
            "/api/v1/intelligence/brand-mirror/strategy-extract",
            json={
                "clientId": client_a,
                "strategicObjective": "跨空间覆盖",
                "methodology": "跨空间覆盖",
                "expectedRevision": 1,
            },
        ).status_code == 404

        row = client.app.state.app_state.db.fetchone(
            """SELECT revision, strategic_objective
                 FROM client_brand_strategy_extracts
                WHERE client_id = ?""",
            (client_a,),
        )
        assert row is not None
        assert int(row["revision"] or 0) == 1
        assert str(row["strategic_objective"] or "") == "战略主张" * 15


def test_source_change_during_model_call_discards_late_result(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        _create_workspace(client, "source-race", user_id="editor")
        client_id = _create_client(client, "source-race")
        _seed_docs(client, client_id)
        db = client.app.state.app_state.db

        def mutate_source_then_return(**_kwargs):
            content = "# 并发新战略\n模型调用期间源文档已经发生变化。"
            db.execute(
                """UPDATE client_strategic_documents
                      SET md_content = ?, content_sha256 = ?,
                          revision = revision + 1
                    WHERE client_id = ? AND doc_type = 'strategy'""",
                (
                    content,
                    hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    client_id,
                ),
            )
            return _valid_model_payload()

        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "_qwen_generate",
            mutate_source_then_return,
        )
        response = client.post(
            "/api/v1/intelligence/brand-mirror/strategy-extract",
            json={"clientId": client_id},
        )
        assert response.status_code == 409, response.text
        assert db.fetchone(
            "SELECT client_id FROM client_brand_strategy_extracts WHERE client_id = ?",
            (client_id,),
        ) is None


def test_strategic_docs_are_scoped_narrative_inputs_and_change_the_manifest(
    tmp_path: Path,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        sandbox_id = _create_workspace(
            client,
            "narrative-input",
            user_id="narrative-editor",
        )
        client_id = _create_client(client, "narrative-input")
        _seed_docs(client, client_id)
        access = DataCenterAccessContext(
            sandbox_id=sandbox_id,
            organization_id="org-narrative-input",
            viewer_user_id="narrative-editor",
            role="organization_admin",
        )
        bundle = collect_client_fact_bundle(
            client.app.state.app_state.db,
            client_id,
            viewer_user_id="narrative-editor",
            sandbox_id=sandbox_id,
            organization_id="org-narrative-input",
            access_context=access,
            shared_narrative=True,
        )
        assert {doc.doc_type for doc in bundle.strategic_documents} == {
            "strategy",
            "methodology",
        }
        strategic_context = build_strategic_context_for_prompt(
            bundle.strategic_documents
        )
        assert strategic_context["configured"] is True
        assert "以长期陪伴" in strategic_context["prompt_prefix"]
        assert all(
            len(value) == 64
            for value in strategic_context["source_hashes"].values()
        )
        before = current_narrative_input_fingerprints(
            client.app.state.app_state.db,
            client_id=client_id,
            access_context=access,
        )

        replaced = _upload_doc(
            client,
            client_id,
            "strategy",
            "# 叙事新战略\n这次变化必须让旧叙事输入清单失效。",
            expected_revision=1,
        )
        assert replaced.status_code == 200, replaced.text
        after = current_narrative_input_fingerprints(
            client.app.state.app_state.db,
            client_id=client_id,
            access_context=access,
        )
        assert before.input_manifest != after.input_manifest

        wrong_scope = get_strategic_context_for_prompt(
            client.app.state.app_state.db.conn,
            client_id,
            sandbox_id="foreign-sandbox",
            organization_id="foreign-org",
        )
        assert wrong_scope["configured"] is False
        assert "叙事新战略" not in wrong_scope["prompt_prefix"]


def test_workspace_switch_during_model_call_discards_late_result(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        sandbox_a = _create_workspace(client, "late-a", user_id="editor-a")
        client_a = _create_client(client, "late-a")
        _seed_docs(client, client_a)
        sandbox_b = _create_workspace(client, "late-b", user_id="editor-b")
        activate_sandbox(client.app.state.app_state.db, sandbox_a)

        def switch_workspace_then_return(**_kwargs):
            activate_sandbox(client.app.state.app_state.db, sandbox_b)
            return _valid_model_payload()

        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "_qwen_generate",
            switch_workspace_then_return,
        )
        response = client.post(
            "/api/v1/intelligence/brand-mirror/strategy-extract",
            json={"clientId": client_a},
        )
        assert response.status_code == 409, response.text
        assert client.app.state.app_state.db.fetchone(
            "SELECT client_id FROM client_brand_strategy_extracts WHERE client_id = ?",
            (client_a,),
        ) is None
