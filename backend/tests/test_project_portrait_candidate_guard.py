from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.commitment import get_commitment_repository
from app.services import project_portrait_builder
from app.services.narrative_collector import (
    _collect_commitments,
    _collect_glossary_relations,
    _collect_risk_signals,
)
from app.services.project_portrait_builder import build_portrait
from app.services.story_card_generator import _section_8_risks, _section_9_next_steps
from tests.verified_workspace import bind_verified_organization_identity


NOW = "2026-07-20T00:00:00Z"


def _create_workspace(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": name,
            "cloudApiUrl": f"https://{name}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org_{name.replace('-', '_')}",
        online=False,
    )
    return sandbox_id


def _create_client(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "project-portrait-candidate-guard",
            "type": "公益组织",
            "intro": "项目画像候选隔离测试",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _activate_workspace(client: TestClient, sandbox_id: str) -> None:
    response = client.post(f"/api/v1/workspaces/{sandbox_id}/activate")
    assert response.status_code == 200, response.text


class _FakePortraitAi:
    def get_health(self) -> SimpleNamespace:
        return SimpleNamespace(ready=True, detail="")

    def _qwen_generate(self, *_args, **_kwargs) -> dict[str, list[dict[str, object]]]:
        return {
            "relations": [
                {
                    "subject_term": "项目甲",
                    "predicate": "由其负责",
                    "object_term": "负责人乙",
                    "confidence": "high",
                    "evidence": "模型推断关系，尚未经人确认",
                }
            ],
            "risk_signals": [
                {
                    "signal_kind": "delivery",
                    "title": "模型候选风险",
                    "description": "不得进入正式风险主线",
                    "severity": "high",
                    "related_terms": ["项目甲"],
                }
            ],
            "commitments": [
                {
                    "committer": "负责人乙",
                    "recipient": "项目甲",
                    "commitment_type": "delivery",
                    "content": "模型候选承诺",
                    "deadline": "2026-08-01",
                    "status": "pending",
                    "related_terms": ["项目甲"],
                }
            ],
        }


def _seed_glossary(db, client_id: str) -> None:  # noqa: ANN001
    db.execute(
        """
        INSERT INTO client_glossary(
            id, client_id, term, normalized_term, definition, aliases_json,
            category, created_at, updated_at
        ) VALUES(?, ?, ?, ?, '', '[]', '项目', ?, ?)
        """,
        ("term-project", client_id, "项目甲", "项目甲", NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO client_glossary(
            id, client_id, term, normalized_term, definition, aliases_json,
            category, created_at, updated_at
        ) VALUES(?, ?, ?, ?, '', '[]', '人物', ?, ?)
        """,
        ("term-owner", client_id, "负责人乙", "负责人乙", NOW, NOW),
    )


def _seed_historical_and_authoritative_rows(db, client_id: str) -> None:  # noqa: ANN001
    db.execute(
        """
        INSERT INTO glossary_relations(
            id, client_id, subject_term_id, predicate, object_term_id,
            source, confidence, status, note, created_at, updated_at
        ) VALUES('rel-user', ?, 'term-project', '负责人是', 'term-owner',
                 'user_confirmed', 1.0, 'verified', '人工确认', ?, ?)
        """,
        (client_id, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO risk_signals(
            id, client_id, signal_kind, title, description, severity,
            related_term_ids_json, source_type, source_id, captured_at,
            status, created_at, updated_at
        ) VALUES('risk-old-ai', ?, 'delivery', '历史错误生效AI风险', '', 'critical',
                 '[]', 'ai_inferred', '', ?, 'active', ?, ?)
        """,
        (client_id, NOW, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO risk_signals(
            id, client_id, signal_kind, title, description, severity,
            related_term_ids_json, source_type, source_id, captured_at,
            status, created_at, updated_at
        ) VALUES('risk-user', ?, 'delivery', '人工确认风险', '', 'high',
                 '[]', 'user_confirmed', 'evidence-1', ?, 'active', ?, ?)
        """,
        (client_id, NOW, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO commitments(
            id, client_id, committer, recipient, commitment_type, content,
            deadline, status, related_term_ids_json, source_type, source_id,
            created_at, updated_at
        ) VALUES('commit-old-ai', ?, '模型人物', '项目甲', 'delivery',
                 '历史错误生效AI承诺', '2026-08-02', 'pending', '[]',
                 'ai_inferred', '', ?, ?)
        """,
        (client_id, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO commitments(
            id, client_id, committer, recipient, commitment_type, content,
            deadline, status, related_term_ids_json, source_type, source_id,
            created_at, updated_at
        ) VALUES('commit-user', ?, '负责人乙', '项目甲', 'delivery',
                 '人工确认承诺', '2026-08-03', 'pending', '[]',
                 'user_confirmed', 'evidence-2', ?, ?)
        """,
        (client_id, NOW, NOW),
    )


def test_project_portrait_build_is_scoped_before_any_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_build(_db, _ai, client_id: str) -> dict[str, str]:  # noqa: ANN001
        calls.append(f"build:{client_id}")
        return {"status": "ok"}

    monkeypatch.setattr(project_portrait_builder, "build_portrait", fake_build)

    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        sandbox_a = _create_workspace(client, "portrait-a")
        client_a = _create_client(client, "当前工作空间客户")
        _create_workspace(client, "portrait-b")
        client_b = _create_client(client, "其他工作空间客户")
        _activate_workspace(client, sandbox_a)

        forbidden = client.post(f"/api/v1/clients/{client_b}/project-portrait/build")
        assert forbidden.status_code in {403, 404}, forbidden.text
        assert calls == []

        allowed = client.post(f"/api/v1/clients/{client_a}/project-portrait/build")
        assert allowed.status_code == 200, allowed.text
        assert calls == [f"build:{client_a}"]


def test_ai_portrait_candidates_and_historical_ai_rows_never_enter_business_mainline(
    tmp_path: Path,
) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        _create_workspace(client, "portrait-candidate")
        client_id = _create_client(client, "候选隔离客户")
        db = client.app.state.app_state.db
        _seed_glossary(db, client_id)

        result = build_portrait(db, _FakePortraitAi(), client_id)

        assert result["status"] == "ok"
        relation = db.fetchone(
            "SELECT source, status FROM glossary_relations WHERE client_id = ?",
            (client_id,),
        )
        risk = db.fetchone(
            "SELECT source_type, status FROM risk_signals WHERE client_id = ?",
            (client_id,),
        )
        commitment = db.fetchone(
            "SELECT source_type, status FROM commitments WHERE client_id = ?",
            (client_id,),
        )
        assert dict(relation) == {"source": "ai_inferred", "status": "pending"}
        assert dict(risk) == {"source_type": "ai_inferred", "status": "candidate"}
        assert dict(commitment) == {"source_type": "ai_inferred", "status": "candidate"}

        _seed_historical_and_authoritative_rows(db, client_id)

        relations = _collect_glossary_relations(db, client_id)
        risks = _collect_risk_signals(db, client_id)
        commitments = _collect_commitments(db, client_id)
        assert [item.predicate for item in relations] == ["负责人是"]
        assert [item.title for item in risks] == ["人工确认风险"]
        assert [item.content for item in commitments] == ["人工确认承诺"]

        risk_story = _section_8_risks(db, client_id)
        next_step_story = _section_9_next_steps(db, client_id)
        assert "人工确认风险" in risk_story
        assert "模型候选风险" not in risk_story
        assert "历史错误生效AI风险" not in risk_story
        assert "人工确认承诺" in next_step_story
        assert "模型候选承诺" not in next_step_story
        assert "历史错误生效AI承诺" not in next_step_story

        repository = get_commitment_repository(db)
        assert repository.get_by_id("commit-old-ai") is None
        assert repository.mark_fulfilled(
            "commit-old-ai", fulfilled_at=NOW, updated_at=NOW,
        ) is False
        unchanged = db.fetchone(
            "SELECT status FROM commitments WHERE id = 'commit-old-ai'",
        )
        assert str(unchanged["status"]) == "pending"

        db.execute(
            """
            INSERT INTO commitments(
                id, client_id, committer, recipient, commitment_type, content,
                deadline, status, related_term_ids_json, source_type, source_id,
                created_at, updated_at
            ) VALUES('commit-non-ai-candidate', ?, '候选人物', '项目甲', 'delivery',
                     '其他来源候选承诺', '2026-08-04', 'candidate', '[]',
                     'file_extract', 'source-candidate', ?, ?)
            """,
            (client_id, NOW, NOW),
        )
        assert repository.get_by_id("commit-non-ai-candidate") is None
        assert repository.mark_fulfilled(
            "commit-non-ai-candidate", fulfilled_at=NOW, updated_at=NOW,
        ) is False
        non_ai_candidate = db.fetchone(
            "SELECT status FROM commitments WHERE id = 'commit-non-ai-candidate'",
        )
        assert str(non_ai_candidate["status"]) == "candidate"
