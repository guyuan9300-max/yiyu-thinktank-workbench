from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from tests.test_intelligence_station_frontend_chain import (
    _create_workspace,
    _insert_fixture,
)


def _insert_sentiment_fixture(db, *, client_id: str, module_id: str) -> tuple[str, str]:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    now_iso = now.isoformat()
    expires_iso = (now + timedelta(days=1)).isoformat()
    item_id = "sentiment_module_negative"
    theme_id = "sentiment_module_theme"

    db.execute(
        """
        INSERT INTO intelligence_items(
            id, content_kind, scope_type, scope_id, client_id,
            project_module_id, title, summary, key_points_json, analysis,
            impact, intelligence_type, timeliness_label, relevance_reason,
            suggested_action, followup_questions_json, tags_json, source,
            source_url, published_at, captured_at, verification_status,
            verification_reason, user_status, user_feedback_json,
            created_at, updated_at
        )
        VALUES(
            ?, 'public_opinion', 'project_module', ?, ?, ?,
            '公开报道质疑项目透明度', '报道包含可核验的负面评价。',
            '[]', '', '', '舆情', 'negative_alert',
            '监控对象与质疑近距离共现', '', '[]', '["negative","质疑"]',
            '公开媒体', 'https://media.example.test/sentiment/1', ?, ?,
            'verified', '已核验公开原文', 'active',
            '{"sentiment":{"label":"negative","score":-0.8,"confidence":0.9}}',
            ?, ?
        )
        """,
        (
            item_id,
            module_id,
            client_id,
            module_id,
            now_iso,
            now_iso,
            now_iso,
            now_iso,
        ),
    )
    db.execute(
        """
        INSERT INTO intelligence_sentiment_themes(
            id, scope_type, scope_id, theme_label, theme_summary,
            sentiment_tone, item_count, representative_quote,
            representative_item_id, item_ids_json, computed_at, expires_at,
            created_at, updated_at
        )
        VALUES(
            ?, 'project_module', ?, '透明度疑虑', '公众希望看到更完整的过程披露。',
            'negative', 1, '报道质疑项目透明度', ?, ?, ?, ?, ?, ?
        )
        """,
        (
            theme_id,
            module_id,
            item_id,
            f'["{item_id}"]',
            now_iso,
            expires_iso,
            now_iso,
            now_iso,
        ),
    )
    db.execute(
        """
        INSERT INTO intelligence_brand_audits(
            id, scope_type, scope_id, headline, narrative_md,
            tensions_json, recommendations_json, content_angles_json,
            evidence_theme_ids_json, computed_at, expires_at, created_at, updated_at
        )
        VALUES(
            'audit_module_fixture', 'project_module', ?,
            '专业能力被看见，但过程透明度需要加强。',
            '公开评价显示项目能力受到关注，同时存在透明度疑虑。',
            '[]', '[]', '{"amplify":["过程披露"],"new":[]}', ?,
            ?, ?, ?, ?
        )
        """,
        (
            module_id,
            f'["{theme_id}"]',
            now_iso,
            expires_iso,
            now_iso,
            now_iso,
        ),
    )
    return item_id, theme_id


def test_sentiment_frontend_chain_is_scoped_durable_and_reversible(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    data_dir = tmp_path / "data"
    first_sandbox_id = ""
    client_id = ""
    module_id = ""
    item_id = ""

    with TestClient(create_app(data_dir), raise_server_exceptions=False) as client:
        first_sandbox_id = _create_workspace(client, "舆情甲")
        db = client.app.state.app_state.db
        client_id, module_id, _ = _insert_fixture(
            db,
            sandbox_id=first_sandbox_id,
        )
        item_id, theme_id = _insert_sentiment_fixture(
            db,
            client_id=client_id,
            module_id=module_id,
        )

        listed = client.get(
            "/api/v1/intelligence/sentiment/items",
            params={"projectModuleId": module_id},
        )
        assert listed.status_code == 200, listed.text
        assert [item["id"] for item in listed.json()["items"]] == [item_id]

        profile = client.get(
            "/api/v1/intelligence/sentiment/profile",
            params={"projectModuleId": module_id},
        )
        assert profile.status_code == 200, profile.text
        assert profile.json()["negativeCount"] == 1
        assert profile.json()["lastCapturedAt"] == listed.json()["items"][0]["capturedAt"]

        themes = client.get(
            "/api/v1/intelligence/sentiment/themes",
            params={"projectModuleId": module_id, "autoRecompute": "false"},
        )
        assert themes.status_code == 200, themes.text
        assert [theme["id"] for theme in themes.json()["themes"]] == [theme_id]

        theme_items = client.get(
            f"/api/v1/intelligence/sentiment/themes/{theme_id}/items"
        )
        assert theme_items.status_code == 200, theme_items.text
        assert [item["id"] for item in theme_items.json()["items"]] == [item_id]

        audit = client.get(
            "/api/v1/intelligence/sentiment/audit",
            params={"projectModuleId": module_id, "autoRecompute": "false"},
        )
        assert audit.status_code == 200, audit.text
        assert audit.json()["audit"]["scopeId"] == module_id

        proposition = client.patch(
            f"/api/v1/clients/{client_id}/brand-proposition",
            json={"brandProposition": "专业、透明、长期主义"},
        )
        assert proposition.status_code == 200, proposition.text

        confirmed = client.post(
            "/api/v1/intelligence/sentiment/feedback",
            json={"itemId": item_id, "action": "confirm_negative"},
        )
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["userStatus"] == "confirmed_negative"

        resolved = client.post(
            "/api/v1/intelligence/sentiment/feedback",
            json={"itemId": item_id, "action": "mark_resolved"},
        )
        assert resolved.status_code == 200, resolved.text
        resolved_profile = client.get(
            "/api/v1/intelligence/sentiment/profile",
            params={"projectModuleId": module_id},
        )
        assert resolved_profile.json()["negativeCount"] == 0
        assert resolved_profile.json()["lastCapturedAt"] == listed.json()["items"][0]["capturedAt"]
        resolved_items = client.get(
            "/api/v1/intelligence/sentiment/items",
            params={"projectModuleId": module_id},
        ).json()["items"]
        assert resolved_items[0]["userStatus"] == "resolved"

        restored = client.post(
            "/api/v1/intelligence/sentiment/feedback",
            json={"itemId": item_id, "action": "restore"},
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["userStatus"] == "active"

        actions = ["mark_resolved", "restore"] * 8
        with ThreadPoolExecutor(max_workers=8) as pool:
            concurrent_results = list(
                pool.map(
                    lambda current_action: client.post(
                        "/api/v1/intelligence/sentiment/feedback",
                        json={
                            "itemId": item_id,
                            "action": current_action,
                            "notes": f"并发处置-{current_action}",
                        },
                    ),
                    actions,
                )
            )
        assert all(response.status_code == 200 for response in concurrent_results)
        persisted_feedback_row = db.fetchone(
            """
            SELECT user_status, user_feedback_json
            FROM intelligence_items
            WHERE id = ?
            """,
            (item_id,),
        )
        persisted_feedback = json.loads(persisted_feedback_row["user_feedback_json"])
        expected_status = {
            "mark_resolved": "resolved",
            "restore": "active",
        }[persisted_feedback["sentimentAction"]]
        assert persisted_feedback_row["user_status"] == expected_status
        assert persisted_feedback["sentiment"]["label"] == "negative"

        if persisted_feedback_row["user_status"] != "active":
            restored = client.post(
                "/api/v1/intelligence/sentiment/feedback",
                json={"itemId": item_id, "action": "restore"},
            )
            assert restored.status_code == 200, restored.text

        timestamp = datetime.now(timezone.utc).isoformat()
        db.execute(
            """
            INSERT INTO clients(
                id, sandbox_id, name, alias, domain, type, intro, stage, color,
                created_at, updated_at
            )
            VALUES(
                'sentiment_other_client', ?, '同空间另一客户', '', '', 'other',
                '', 'active', '#777777', ?, ?
            )
            """,
            (first_sandbox_id, timestamp, timestamp),
        )
        mismatched_pair = client.get(
            "/api/v1/intelligence/sentiment/items",
            params={
                "clientId": "sentiment_other_client",
                "projectModuleId": module_id,
            },
        )
        assert mismatched_pair.status_code == 404

        second_sandbox_id = _create_workspace(client, "舆情乙")
        assert second_sandbox_id != first_sandbox_id
        cross_workspace_requests = (
            client.get(
                "/api/v1/intelligence/sentiment/items",
                params={"projectModuleId": module_id},
            ),
            client.get(
                "/api/v1/intelligence/sentiment/profile",
                params={"projectModuleId": module_id},
            ),
            client.get(
                "/api/v1/intelligence/sentiment/themes",
                params={"projectModuleId": module_id, "autoRecompute": "false"},
            ),
            client.get(
                f"/api/v1/intelligence/sentiment/themes/{theme_id}/items"
            ),
            client.get(
                "/api/v1/intelligence/sentiment/gap",
                params={"projectModuleId": module_id},
            ),
            client.get(
                "/api/v1/intelligence/sentiment/strategy-preview",
                params={"projectModuleId": module_id},
            ),
            client.get(
                "/api/v1/intelligence/sentiment/audit",
                params={"projectModuleId": module_id, "autoRecompute": "false"},
            ),
            client.get(f"/api/v1/clients/{client_id}/brand-proposition"),
            client.patch(
                f"/api/v1/clients/{client_id}/brand-proposition",
                json={"brandProposition": "越权写入"},
            ),
            client.post(
                "/api/v1/intelligence/sentiment/feedback",
                json={"itemId": item_id, "action": "mark_resolved"},
            ),
            client.post(
                "/api/v1/intelligence/sentiment/themes/recompute",
                json={"projectModuleId": module_id},
            ),
            client.post(
                "/api/v1/intelligence/sentiment/audit/recompute",
                json={"projectModuleId": module_id},
            ),
            client.post(
                "/api/v1/intelligence/sentiment/refresh",
                json={"projectModuleId": module_id},
            ),
        )
        assert all(response.status_code == 404 for response in cross_workspace_requests)

        switch_back = client.post(
            f"/api/v1/workspaces/{first_sandbox_id}/activate"
        )
        assert switch_back.status_code == 200, switch_back.text

    with TestClient(create_app(data_dir), raise_server_exceptions=False) as restarted:
        workspaces = restarted.get("/api/v1/workspaces")
        if workspaces.json()["activeSandboxId"] != first_sandbox_id:
            activate = restarted.post(
                f"/api/v1/workspaces/{first_sandbox_id}/activate"
            )
            assert activate.status_code == 200, activate.text
        persisted_proposition = restarted.get(
            f"/api/v1/clients/{client_id}/brand-proposition"
        )
        assert persisted_proposition.status_code == 200, persisted_proposition.text
        assert persisted_proposition.json()["brandProposition"] == "专业、透明、长期主义"
        persisted_items = restarted.get(
            "/api/v1/intelligence/sentiment/items",
            params={"projectModuleId": module_id},
        )
        assert persisted_items.status_code == 200, persisted_items.text
        assert persisted_items.json()["items"][0]["userStatus"] == "active"


def test_module_refresh_cleanup_does_not_delete_a_sibling_modules_history(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    import app.services.intelligence_query_strategy as query_strategy
    import app.services.intelligence_sentiment as sentiment_service
    import app.services.intelligence_theme_cluster as theme_service

    monkeypatch.setattr(sentiment_service, "fetch_sentiment_candidates", lambda *args, **kwargs: [])
    monkeypatch.setattr(sentiment_service, "persist_sentiment_drafts", lambda *args, **kwargs: 0)
    monkeypatch.setattr(
        query_strategy,
        "generate_query_plan",
        lambda *args, **kwargs: {
            "path": "fixture",
            "queries": [],
            "health": {"status": "fixture"},
        },
    )
    monkeypatch.setattr(
        theme_service,
        "recompute_themes",
        lambda *args, **kwargs: {
            "ok": False,
            "reason": "fixture_no_themes",
            "themes": [],
        },
    )

    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        sandbox_id = _create_workspace(client, "模块清理")
        db = client.app.state.app_state.db
        client_id, module_id, _ = _insert_fixture(db, sandbox_id=sandbox_id)
        timestamp = datetime.now(timezone.utc).isoformat()
        sibling_module_id = "sentiment_sibling_module"
        db.execute(
            """
            INSERT INTO project_modules(
                id, client_id, name, alias, goal, description, owner_name,
                created_at, updated_at
            )
            VALUES(?, ?, '同客户另一业务线', '', '', '', '', ?, ?)
            """,
            (sibling_module_id, client_id, timestamp, timestamp),
        )
        stale_at = "2020-01-01T00:00:00+00:00"
        for stale_item_id, stale_module_id in (
            ("sentiment_stale_target", module_id),
            ("sentiment_stale_sibling", sibling_module_id),
        ):
            db.execute(
                """
                INSERT INTO intelligence_items(
                    id, content_kind, scope_type, scope_id, client_id,
                    project_module_id, title, summary, key_points_json, analysis,
                    impact, intelligence_type, timeliness_label, relevance_reason,
                    suggested_action, followup_questions_json, tags_json, source,
                    source_url, captured_at, user_status, user_feedback_json,
                    created_at, updated_at
                )
                VALUES(
                    ?, 'public_opinion', 'project_module', ?, ?, ?, '历史舆情',
                    '', '[]', '', '', '舆情', 'neutral_mention', '', '', '[]',
                    '[]', '历史来源', ?, ?, 'active', '{}', ?, ?
                )
                """,
                (
                    stale_item_id,
                    stale_module_id,
                    client_id,
                    stale_module_id,
                    f"https://archive.example.test/{stale_item_id}",
                    stale_at,
                    stale_at,
                    stale_at,
                ),
            )

        refreshed = client.post(
            "/api/v1/intelligence/sentiment/refresh",
            json={"projectModuleId": module_id},
        )
        assert refreshed.status_code == 200, refreshed.text
        assert db.fetchone(
            "SELECT id FROM intelligence_items WHERE id = 'sentiment_stale_target'"
        ) is None
        assert db.fetchone(
            "SELECT id FROM intelligence_items WHERE id = 'sentiment_stale_sibling'"
        ) is not None


def test_theme_trace_rejects_cross_scope_item_ids_after_projection_tampering(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    with TestClient(
        create_app(tmp_path / "data"),
        raise_server_exceptions=False,
    ) as client:
        first_sandbox_id = _create_workspace(client, "舆情篡改甲")
        db = client.app.state.app_state.db
        client_id, module_id, _ = _insert_fixture(
            db,
            sandbox_id=first_sandbox_id,
        )
        own_item_id, theme_id = _insert_sentiment_fixture(
            db,
            client_id=client_id,
            module_id=module_id,
        )

        second_sandbox_id = _create_workspace(client, "舆情篡改乙")
        other_client_id, other_module_id, _ = _insert_fixture_with_ids(
            db,
            sandbox_id=second_sandbox_id,
        )
        other_item_id, _ = _insert_sentiment_fixture_with_ids(
            db,
            client_id=other_client_id,
            module_id=other_module_id,
        )
        client.post(f"/api/v1/workspaces/{first_sandbox_id}/activate")
        db.execute(
            """
            UPDATE intelligence_sentiment_themes
            SET item_ids_json = ?
            WHERE id = ?
            """,
            (f'["{own_item_id}","{other_item_id}"]', theme_id),
        )

        traced = client.get(
            f"/api/v1/intelligence/sentiment/themes/{theme_id}/items"
        )
        assert traced.status_code == 200, traced.text
        assert [item["id"] for item in traced.json()["items"]] == [own_item_id]


def _insert_fixture_with_ids(db, *, sandbox_id: str) -> tuple[str, str, str]:
    now_iso = datetime.now(timezone.utc).isoformat()
    client_id = "sentiment_cross_client"
    module_id = "sentiment_cross_module"
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, color,
            created_at, updated_at
        )
        VALUES(?, ?, '跨空间客户', '', '', 'other', '', 'active', '#555555', ?, ?)
        """,
        (client_id, sandbox_id, now_iso, now_iso),
    )
    db.execute(
        """
        INSERT INTO project_modules(
            id, client_id, name, alias, goal, description, owner_name,
            created_at, updated_at
        )
        VALUES(?, ?, '跨空间业务线', '', '', '', '', ?, ?)
        """,
        (module_id, client_id, now_iso, now_iso),
    )
    return client_id, module_id, now_iso


def _insert_sentiment_fixture_with_ids(
    db,
    *,
    client_id: str,
    module_id: str,
) -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    expires_iso = (now + timedelta(days=1)).isoformat()
    item_id = "sentiment_cross_item"
    theme_id = "sentiment_cross_theme"
    db.execute(
        """
        INSERT INTO intelligence_items(
            id, content_kind, scope_type, scope_id, client_id, project_module_id,
            title, summary, key_points_json, analysis, impact, intelligence_type,
            timeliness_label, relevance_reason, suggested_action,
            followup_questions_json, tags_json, source, source_url, captured_at,
            user_status, user_feedback_json, created_at, updated_at
        )
        VALUES(
            ?, 'public_opinion', 'project_module', ?, ?, ?, '跨空间隐私条目',
            '不得通过被篡改主题溯源泄露。', '[]', '', '', '舆情',
            'negative_alert', '跨空间测试', '', '[]', '[]', '私有来源',
            'https://private.example.test/item', ?, 'active', '{}', ?, ?
        )
        """,
        (
            item_id,
            module_id,
            client_id,
            module_id,
            now_iso,
            now_iso,
            now_iso,
        ),
    )
    db.execute(
        """
        INSERT INTO intelligence_sentiment_themes(
            id, scope_type, scope_id, theme_label, theme_summary,
            sentiment_tone, item_count, representative_quote,
            representative_item_id, item_ids_json, computed_at, expires_at,
            created_at, updated_at
        )
        VALUES(
            ?, 'project_module', ?, '跨空间主题', '', 'negative', 1, '', ?,
            ?, ?, ?, ?, ?
        )
        """,
        (
            theme_id,
            module_id,
            item_id,
            f'["{item_id}"]',
            now_iso,
            expires_iso,
            now_iso,
            now_iso,
        ),
    )
    return item_id, theme_id
