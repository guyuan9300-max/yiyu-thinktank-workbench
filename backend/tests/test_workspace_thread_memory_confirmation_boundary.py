from __future__ import annotations

import json
from types import SimpleNamespace

from app.services.workspace_thread_memory import (
    WorkspaceThreadContextPack,
    _try_model_update_thread_context,
    fallback_update_thread_context,
)


def test_fallback_answer_stays_conversation_memory_not_confirmed_judgment() -> None:
    current = WorkspaceThreadContextPack(
        clientId="client-a",
        threadId="thread-a",
        confirmedJudgments=["用户已确认的旧判断"],
    )

    updated = fallback_update_thread_context(
        current,
        prompt="请判断新的战略方向",
        answer_content="AI 推断：应该立即扩大试点。",
        retrieval_summary={},
        created_at="2026-07-20T00:00:00+00:00",
    )

    assert updated.confirmedJudgments == ["用户已确认的旧判断"]
    assert "AI 推断：应该立即扩大试点" in updated.turns[-1].answerSummary


class _ModelThatInventsConfirmation:
    def get_health(self) -> SimpleNamespace:
        return SimpleNamespace(provider="doubao", ready=True)

    def generate_raw_evidence_response(self, *_args, **_kwargs) -> SimpleNamespace:
        return SimpleNamespace(
            content=json.dumps(
                {
                    "version": "thread_context_pack_v1",
                    "clientId": "client-a",
                    "threadId": "thread-a",
                    "threadSummary": "AI 更新的摘要",
                    "currentTopic": "战略方向",
                    "userGoal": "形成建议",
                    "confirmedJudgments": ["AI 擅自新增的已确认判断"],
                    "mentionedObjects": [],
                    "lastSelectedObject": None,
                    "lastEvidenceAnchors": [],
                    "openQuestions": [],
                    "turns": [],
                },
                ensure_ascii=False,
            )
        )


def test_model_maintenance_cannot_mint_confirmed_judgment() -> None:
    current = WorkspaceThreadContextPack(
        clientId="client-a",
        threadId="thread-a",
        confirmedJudgments=["用户已确认的旧判断"],
    )

    updated, error = _try_model_update_thread_context(
        ai_service=_ModelThatInventsConfirmation(),
        pack=current,
        prompt="继续",
        answer_content="AI 新生成的内容",
        retrieval_summary={},
    )

    assert error is None
    assert updated is not None
    assert updated.confirmedJudgments == ["用户已确认的旧判断"]
