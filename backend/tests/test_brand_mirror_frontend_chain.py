from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from app.services.brand_mirror_analyzer import _bounded_int
from app.services.sandbox_registry import activate_sandbox
from tests.verified_workspace import bind_verified_organization_identity


def _workspace(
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
            "name": f"品牌镜像 {key}",
            "cloudApiUrl": f"https://{key}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org-{key}",
        organization_name=f"品牌镜像 {key}",
        cloud_instance_id=f"cloud-{key}",
        user_id=user_id,
        full_name=user_id,
        primary_role=role,
        online=False,
    )
    return sandbox_id


def test_semantic_numeric_labels_are_bounded_instead_of_crashing() -> None:
    assert _bounded_int("高", minimum=0, maximum=100, default=0) == 80
    assert _bounded_int("中", minimum=1, maximum=20, default=1) == 11
    assert _bounded_int("较低", minimum=0, maximum=100, default=0) == 30
    assert _bounded_int("72分", minimum=0, maximum=100, default=0) == 72
    assert _bounded_int("not-a-number", minimum=1, maximum=20, default=1) == 1


def _client(client: TestClient, key: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": f"品牌客户 {key}",
            "alias": "",
            "domain": "品牌测试",
            "type": "公益组织",
            "intro": "合成测试客户",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _seed_corpus(
    client: TestClient,
    client_id: str,
    *,
    organization_id: str,
    suffix: str = "",
) -> None:
    db = client.app.state.app_state.db
    excerpt = (
        "公益 儿童 教育 心理健康 教师 培训 乡村 学校 研究 陪伴 "
        f"透明治理 成效评估 {suffix}"
    )
    db.execute(
        """
        INSERT INTO documents (
            id, client_id, title, path, kind, source, excerpt, tags_json,
            created_at, organization_id, visibility_scope, content_domain,
            lifecycle_status, source_revision_no
        ) VALUES (?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, 'project_public',
                  'brand_official_corpus', 'active', 1)
        """,
        (
            f"brand-doc-{suffix or 'base'}",
            client_id,
            f"公益项目介绍 {suffix}",
            f"https://brand.example.test/{suffix or 'base'}",
            "web_page",
            "官网",
            excerpt,
            "2026-07-23T00:00:00+08:00",
            organization_id,
        ),
    )


def _seed_confirmed_strategy(
    client: TestClient,
    client_id: str,
    *,
    sandbox_id: str,
    organization_id: str,
) -> None:
    db = client.app.state.app_state.db
    strategy = "# 战略\n以长期陪伴和可验证成效推动儿童教育与心理健康。"
    methodology = "# 方法\n以教师培训、行动复盘和透明治理形成持续改进。"
    strategy_hash = hashlib.sha256(strategy.encode()).hexdigest()
    methodology_hash = hashlib.sha256(methodology.encode()).hexdigest()
    now = "2026-07-23T00:00:00+08:00"
    for doc_type, content, digest in (
        ("strategy", strategy, strategy_hash),
        ("methodology", methodology, methodology_hash),
    ):
        db.execute(
            """
            INSERT INTO client_strategic_documents (
                client_id, sandbox_id, organization_id, doc_type, file_name,
                md_content, content_sha256, revision, uploaded_at, uploaded_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, 'editor')
            """,
            (
                client_id,
                sandbox_id,
                organization_id,
                doc_type,
                f"{doc_type}.md",
                content,
                digest,
                now,
            ),
        )
    stakeholders = [
        {
            "name": "教师",
            "coreMessage": "培训工具与持续支持",
            "desiredAction": "参与培训",
        },
        {
            "name": "学校",
            "coreMessage": "实施成效与组织价值",
            "desiredAction": "采用项目",
        },
        {
            "name": "资助方",
            "coreMessage": "透明治理与成效评估",
            "desiredAction": "持续支持",
        },
    ]
    db.execute(
        """
        INSERT INTO client_brand_strategy_extracts (
            client_id, sandbox_id, organization_id,
            strategic_objective, strategic_objective_sources_json,
            methodology, methodology_sources_json, stakeholders_json,
            source_strategy_md_hash, source_methodology_md_hash,
            llm_model, llm_raw_json, error, extracted_at,
            confirmed_by, confirmed_at, revision, updated_at
        ) VALUES (?, ?, ?, ?, '[]', ?, '[]', ?, ?, ?, 'test', '{}', NULL,
                  ?, 'editor', ?, 1, ?)
        """,
        (
            client_id,
            sandbox_id,
            organization_id,
            "以长期陪伴和可验证成效推动儿童教育与心理健康。",
            "以教师培训、行动复盘和透明治理形成持续改进。",
            json.dumps(stakeholders, ensure_ascii=False),
            strategy_hash,
            methodology_hash,
            now,
            now,
            now,
        ),
    )


def _model_payload() -> dict:
    words = [
        "公益",
        "儿童",
        "教育",
        "心理健康",
        "教师",
        "培训",
        "乡村",
        "学校",
        "研究",
        "陪伴",
    ]
    return {
        "self_presentation": [
            {
                "label": "儿童教育与心理健康",
                "score": 85,
                "rationale": "官网摘要同时出现儿童、教育与心理健康。",
            }
        ],
        "blindspots": [],
        "consistency": "当前语料围绕儿童教育、教师培训与心理健康展开，证据范围仅限已抓取官网摘要。",
        "media_coverage": [
            {
                "source": "官网",
                "tone": "neutral",
                "summary": "官网公开介绍了儿童教育、教师培训和心理健康工作。",
            }
        ],
        "partners": [],
        "word_cloud": [
            {
                "word": word,
                "weight": 100 - index * 5,
                "tone": "neutral",
                "source_diversity": 1,
            }
            for index, word in enumerate(words)
        ],
        "stakeholder_perceivability": [
            {
                "name": "教师",
                "score": 80,
                "covered": ["培训"],
                "gap": ["持续支持"],
                "commentary": "公开语料明确出现教师培训，尚未看到持续支持机制。",
            },
            {
                "name": "学校",
                "score": 50,
                "covered": ["学校"],
                "gap": ["组织价值"],
                "commentary": "公开语料提到学校，但没有完整呈现组织实施价值。",
            },
            {
                "name": "资助方",
                "score": 20,
                "covered": ["透明治理"],
                "gap": ["成效评估"],
                "commentary": "公开语料仅出现透明治理，成效评估证据仍不足。",
            },
        ],
    }


def _save_channel(client: TestClient, client_id: str, revision: int = 0):
    return client.put(
        "/api/v1/intelligence/brand-mirror/official-channels",
        json={
            "clientId": client_id,
            "expectedRevision": revision,
            "channels": [
                {
                    "id": "och-home",
                    "kind": "homepage",
                    "label": "官网",
                    "url": "https://brand.example.test",
                    "identifier": "",
                    "confidence": 100,
                    "status": "user_confirmed",
                    "source": "用户录入",
                    "meta": "",
                }
            ],
        },
    )


def test_fresh_schema_contains_scoped_brand_mirror_fields(tmp_path: Path) -> None:
    db = Database(tmp_path / "brand.db")
    try:
        client_columns = {
            row["name"] for row in db.conn.execute("PRAGMA table_info(clients)")
        }
        snapshot_columns = {
            row["name"]
            for row in db.conn.execute(
                "PRAGMA table_info(brand_mirror_snapshots)"
            )
        }
        audit_columns = {
            row["name"]
            for row in db.conn.execute(
                "PRAGMA table_info(website_audit_snapshots)"
            )
        }
        assert "official_channels_revision" in client_columns
        assert {
            "sandbox_id",
            "organization_id",
            "source_input_manifest_sha256",
            "model_request_sha256",
            "stakeholder_perceivability_json",
            "strategy_alignment_score",
        }.issubset(snapshot_columns)
        assert {"sandbox_id", "organization_id"}.issubset(audit_columns)
    finally:
        db.conn.close()


def test_channels_cas_and_brand_mirror_positive_stale_chain(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        sandbox_id = _workspace(client, "positive", user_id="editor")
        client_id = _client(client, "positive")
        assert client.get(
            f"/api/v1/intelligence/brand-mirror/official-channels?clientId={client_id}"
        ).json()["revision"] == 0
        private_url = client.put(
            "/api/v1/intelligence/brand-mirror/official-channels",
            json={
                "clientId": client_id,
                "expectedRevision": 0,
                "channels": [
                    {
                        "kind": "homepage",
                        "label": "内网地址",
                        "url": "http://127.0.0.1:8080",
                        "confidence": 100,
                        "status": "user_added",
                    }
                ],
            },
        )
        assert private_url.status_code == 400
        saved = _save_channel(client, client_id)
        assert saved.status_code == 200, saved.text
        assert saved.json()["revision"] == 1
        assert _save_channel(client, client_id).status_code == 409

        client.app.state.app_state.db.execute(
            """
            INSERT INTO knowledge_jobs (
                id, client_id, sandbox_id, job_type, status, payload_json,
                total_items, processed_items, last_error,
                created_at, started_at, finished_at, updated_at
            ) VALUES (
                'brand-crawl-complete', ?, ?, 'internet_enrichment',
                'completed', ?, 1, 1, NULL, ?, ?, ?, ?
            )
            """,
            (
                client_id,
                sandbox_id,
                json.dumps({"reason": "brand_mirror_official_crawl"}),
                "2026-07-23T00:00:00+08:00",
                "2026-07-23T00:00:00+08:00",
                "2026-07-23T00:01:00+08:00",
                "2026-07-23T00:01:00+08:00",
            ),
        )
        latest_crawl = client.get(
            f"/api/v1/intelligence/brand-mirror/crawl/latest?clientId={client_id}"
        )
        assert latest_crawl.status_code == 200, latest_crawl.text
        assert latest_crawl.json()["job"]["status"] == "completed"
        assert client.get(
            "/api/v1/intelligence/brand-mirror/crawl/brand-crawl-complete"
        ).status_code == 200

        _seed_corpus(client, client_id, organization_id="org-positive")
        _seed_confirmed_strategy(
            client,
            client_id,
            sandbox_id=sandbox_id,
            organization_id="org-positive",
        )
        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "_qwen_generate_structured_streaming",
            lambda **_kwargs: _model_payload(),
        )
        analyzed = client.post(
            "/api/v1/intelligence/brand-mirror/analyze",
            json={"clientId": client_id},
        )
        assert analyzed.status_code == 200, analyzed.text
        assert analyzed.json()["strategyAlignmentScore"] == 50
        assert analyzed.json()["strategyAlignmentGrade"] == "B-"
        assert len(analyzed.json()["sourceInputManifestSha256"]) == 64
        assert len(analyzed.json()["modelRequestSha256"]) == 64
        assert len(analyzed.json()["stakeholderPerceivability"]) == 3

        current = client.get(
            f"/api/v1/intelligence/brand-mirror/analyze?clientId={client_id}"
        )
        assert current.status_code == 200, current.text
        assert current.json()["snapshot"]["isStale"] is False

        client.app.state.app_state.db.execute(
            """
            UPDATE documents
               SET excerpt = excerpt || ' 新公开资料',
                   source_revision_no = source_revision_no + 1
             WHERE client_id = ? AND content_domain = 'brand_official_corpus'
            """,
            (client_id,),
        )
        stale = client.get(
            f"/api/v1/intelligence/brand-mirror/analyze?clientId={client_id}"
        )
        assert stale.status_code == 200
        assert stale.json()["snapshot"]["isStale"] is True


def test_model_failure_and_source_race_never_replace_last_good_snapshot(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        _workspace(client, "race", user_id="editor")
        client_id = _client(client, "race")
        _seed_corpus(client, client_id, organization_id="org-race")
        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "_qwen_generate_structured_streaming",
            lambda **_kwargs: {
                **_model_payload(),
                "stakeholder_perceivability": [],
            },
        )
        good = client.post(
            "/api/v1/intelligence/brand-mirror/analyze",
            json={"clientId": client_id},
        )
        assert good.status_code == 200, good.text
        good_id = good.json()["id"]

        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "_qwen_generate_structured_streaming",
            lambda **_kwargs: {"word_cloud": []},
        )
        invalid = client.post(
            "/api/v1/intelligence/brand-mirror/analyze",
            json={"clientId": client_id},
        )
        assert invalid.status_code == 503
        latest = client.get(
            f"/api/v1/intelligence/brand-mirror/analyze?clientId={client_id}"
        ).json()["snapshot"]
        assert latest["id"] == good_id

        fabricated = _model_payload()
        fabricated["stakeholder_perceivability"] = []
        fabricated["word_cloud"][0]["word"] = "语料中不存在的品牌神话"
        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "_qwen_generate_structured_streaming",
            lambda **_kwargs: fabricated,
        )
        ungrounded = client.post(
            "/api/v1/intelligence/brand-mirror/analyze",
            json={"clientId": client_id},
        )
        assert ungrounded.status_code == 503

        db = client.app.state.app_state.db

        def mutate_source(**_kwargs):
            db.execute(
                """
                UPDATE documents
                   SET excerpt = excerpt || ' 并发更新',
                       source_revision_no = source_revision_no + 1
                 WHERE client_id = ?
                """,
                (client_id,),
            )
            return {**_model_payload(), "stakeholder_perceivability": []}

        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "_qwen_generate_structured_streaming",
            mutate_source,
        )
        raced = client.post(
            "/api/v1/intelligence/brand-mirror/analyze",
            json={"clientId": client_id},
        )
        assert raced.status_code == 409, raced.text
        count = db.fetchone(
            "SELECT COUNT(1) AS total FROM brand_mirror_snapshots WHERE client_id = ?",
            (client_id,),
        )
        assert int(count["total"]) == 1


def test_scope_viewer_and_workspace_switch_fail_closed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        sandbox_a = _workspace(client, "scope-a", user_id="editor-a")
        client_a = _client(client, "scope-a")
        _seed_corpus(client, client_a, organization_id="org-scope-a")
        assert _save_channel(client, client_a).status_code == 200

        bind_verified_organization_identity(
            client,
            sandbox_a,
            organization_id="org-scope-a",
            organization_name="品牌镜像 scope-a",
            cloud_instance_id="cloud-scope-a",
            user_id="viewer-a",
            full_name="viewer-a",
            primary_role="viewer",
            online=False,
        )
        assert client.get(
            f"/api/v1/intelligence/brand-mirror/official-channels?clientId={client_a}"
        ).status_code == 200
        assert _save_channel(client, client_a, revision=1).status_code == 403
        assert client.post(
            "/api/v1/intelligence/brand-mirror/analyze",
            json={"clientId": client_a},
        ).status_code == 403
        assert client.post(
            "/api/v1/intelligence/brand-mirror/crawl",
            json={"clientId": client_a},
        ).status_code == 403

        sandbox_b = _workspace(client, "scope-b", user_id="editor-b")
        assert client.get(
            f"/api/v1/intelligence/brand-mirror/official-channels?clientId={client_a}"
        ).status_code == 404
        assert client.get(
            f"/api/v1/intelligence/brand-mirror/analyze?clientId={client_a}"
        ).status_code == 404

        activate_sandbox(client.app.state.app_state.db, sandbox_a)
        bind_verified_organization_identity(
            client,
            sandbox_a,
            organization_id="org-scope-a",
            organization_name="品牌镜像 scope-a",
            cloud_instance_id="cloud-scope-a",
            user_id="editor-a",
            full_name="editor-a",
            primary_role="employee",
            online=False,
        )

        def switch_workspace(**_kwargs):
            activate_sandbox(client.app.state.app_state.db, sandbox_b)
            return {**_model_payload(), "stakeholder_perceivability": []}

        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "_qwen_generate_structured_streaming",
            switch_workspace,
        )
        switched = client.post(
            "/api/v1/intelligence/brand-mirror/analyze",
            json={"clientId": client_a},
        )
        assert switched.status_code == 409, switched.text
        assert client.app.state.app_state.db.fetchone(
            "SELECT id FROM brand_mirror_snapshots WHERE client_id = ?",
            (client_a,),
        ) is None
