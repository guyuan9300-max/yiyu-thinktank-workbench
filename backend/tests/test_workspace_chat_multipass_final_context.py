from __future__ import annotations

import json

from app.services.workspace_chat_multipass import generate_multipass_answer


class _CaptureAi:
    def __init__(self) -> None:
        self.outline_prompt = ""
        self.section_prompts: list[str] = []

    def _qwen_generate(self, *, prompt: str, **_: object) -> str:
        self.outline_prompt = prompt
        return json.dumps(
            {
                "headline": "统一材料决定大纲",
                "judgmentLine": "两个阶段必须读取同一份已装配材料",
                "sections": [{"title": "范围与证据", "hints": ["统一回执"]}],
            },
            ensure_ascii=False,
        )

    def _qwen_generate_streaming(self, *, prompt: str, on_token, **_: object) -> str:  # noqa: ANN001
        self.section_prompts.append(prompt)
        on_token("分段正文")
        return "分段正文"


def test_preassembled_context_is_the_only_material_seen_by_both_passes() -> None:
    ai = _CaptureAi()
    final_context = (
        "【最终送模覆盖回执】\nincompleteCoverage=true\n"
        + "统一材料" * 2500
        + "\nFINAL_CONTEXT_TAIL"
    )

    result = generate_multipass_answer(
        question="请比较全部资料和所有矛盾",
        background_pack="OUTSIDE_BACKGROUND",
        evidence_summary="OUTSIDE_EVIDENCE",
        strategic_pack="OUTSIDE_STRATEGIC",
        full_context=final_context,
        final_context_preassembled=True,
        ai_service=ai,
        max_sections=1,
    )

    assert result.sections_generated == 1
    assert "FINAL_CONTEXT_TAIL" in ai.outline_prompt
    assert "incompleteCoverage=true" in ai.outline_prompt
    assert all(
        marker not in ai.outline_prompt
        for marker in ("OUTSIDE_BACKGROUND", "OUTSIDE_EVIDENCE", "OUTSIDE_STRATEGIC")
    )
    assert len(ai.section_prompts) == 1
    assert "FINAL_CONTEXT_TAIL" in ai.section_prompts[0]
    assert "incompleteCoverage=true" in ai.section_prompts[0]
    assert all(
        marker not in ai.section_prompts[0]
        for marker in ("OUTSIDE_BACKGROUND", "OUTSIDE_EVIDENCE", "OUTSIDE_STRATEGIC")
    )


class _FalseCompletenessAi(_CaptureAi):
    def _qwen_generate(self, *, prompt: str, **_: object) -> str:
        self.outline_prompt = prompt
        return json.dumps(
            {
                "headline": "我已经完整比较全部资料",
                "judgmentLine": "确认没有任何遗漏",
                "sections": [{"title": "结论", "hints": ["全部资料"]}],
            },
            ensure_ascii=False,
        )

    def _qwen_generate_streaming(self, *, prompt: str, on_token, **_: object) -> str:  # noqa: ANN001
        self.section_prompts.append(prompt)
        text = "我已经完整比较全部资料，确认没有任何遗漏。"
        on_token(text)
        return text


def test_incomplete_receipt_forces_rewrite_when_model_claims_complete_coverage() -> None:
    result = generate_multipass_answer(
        question="请比较全部资料。",
        background_pack="",
        evidence_summary="",
        strategic_pack="",
        full_context="【最终送模覆盖回执】\nincompleteCoverage=true\n禁止声称没有遗漏。",
        final_context_preassembled=True,
        ai_service=_FalseCompletenessAi(),
        max_sections=1,
    )

    assert "完整比较全部资料" not in result.markdown
    assert "没有任何遗漏" not in result.markdown
    assert "覆盖说明：本轮材料覆盖不完整" in result.markdown
    assert result.failure_stage == "coverage_truth_violation_rewritten"


def test_incomplete_receipt_never_streams_unchecked_false_completeness() -> None:
    partials: list[str] = []
    completed: list[str] = []

    result = generate_multipass_answer(
        question="请比较全部资料。",
        background_pack="",
        evidence_summary="",
        strategic_pack="",
        full_context="【最终送模覆盖回执】\nincompleteCoverage=true\n禁止声称没有遗漏。",
        final_context_preassembled=True,
        ai_service=_FalseCompletenessAi(),
        max_sections=1,
        on_section_partial=lambda _index, text: partials.append(text),
        on_section_completed=lambda _index, _title, text: completed.append(text),
    )

    assert partials == []
    assert len(completed) == 1
    assert "完整比较全部资料" not in completed[0]
    assert "没有任何遗漏" not in completed[0]
    assert result.failure_stage == "coverage_truth_violation_rewritten"
