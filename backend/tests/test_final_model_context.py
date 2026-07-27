from __future__ import annotations

from app.services.final_model_context import (
    FinalContextSegment,
    assemble_final_model_context,
)


def test_final_context_accounts_for_every_segment_without_truncation() -> None:
    result = assemble_final_model_context(
        segments=[
            FinalContextSegment("verified", "已核验事实", "人工确认事实"),
            FinalContextSegment("thread", "线程记忆", "上一轮用户指代"),
            FinalContextSegment("strategy", "战略素材", "组织战略判断"),
            FinalContextSegment("evidence", "数据中心证据", "原始资料证据"),
        ],
        max_chars=2000,
    )

    assert result.incomplete_coverage is False
    assert result.candidate_chars == result.delivered_chars == len(result.content)
    assert result.truncated_segment_keys == []
    assert set(result.delivered_segment_chars) == {"verified", "thread", "strategy", "evidence"}
    assert "最终送模覆盖回执" not in result.content
    assert "人工确认事实" in result.content
    assert "上一轮用户指代" in result.content
    assert "组织战略判断" in result.content
    assert "原始资料证据" in result.content


def test_final_context_never_silently_cuts_after_packs_are_combined() -> None:
    result = assemble_final_model_context(
        segments=[
            FinalContextSegment("verified", "已核验事实", "核" * 700),
            FinalContextSegment("thread", "线程记忆", "线" * 700),
            FinalContextSegment("strategy", "战略素材", "战" * 700),
            FinalContextSegment("evidence", "数据中心证据", "证" * 700),
        ],
        max_chars=1000,
    )

    assert result.incomplete_coverage is True
    assert len(result.content) == result.delivered_chars <= 1000
    assert result.candidate_chars > result.budget_chars
    assert result.truncated_segment_keys == ["verified", "thread", "strategy", "evidence"]
    assert all(result.delivered_segment_chars[key] > 0 for key in result.delivered_segment_chars)
    assert result.content.startswith("【最终送模覆盖回执】\nincompleteCoverage=true")
    assert "不得声称已经比较全部资料、全部版本或穷尽所有矛盾" in result.content
    assert "实际送达字符" in result.content


def test_final_context_small_budget_still_stays_inside_authoritative_limit() -> None:
    result = assemble_final_model_context(
        segments=[FinalContextSegment("evidence", "证据", "证" * 1000)],
        max_chars=50,
    )

    assert result.incomplete_coverage is True
    assert result.delivered_chars == 50
    assert len(result.content) == 50
    assert "incompleteCoverage=true" in result.content
