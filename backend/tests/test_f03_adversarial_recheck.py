from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.final_model_context import FinalContextSegment, assemble_final_model_context
from app.services.grounded_answer_truth import requires_exhaustive_evidence_coverage
from app.services.workspace_chat_multipass import (
    enforce_incomplete_coverage_answer,
    generate_multipass_answer,
)


class _CoverageSynonymAi:
    def _qwen_generate(self, *, prompt: str, **_: object) -> str:
        return json.dumps(
            {
                "headline": "我已审阅全部资料",
                "judgmentLine": "未发现遗漏",
                "sections": [{"title": "结论", "hints": ["覆盖范围"]}],
            },
            ensure_ascii=False,
        )

    def _qwen_generate_streaming(self, *, prompt: str, on_token, **_: object) -> str:  # noqa: ANN001
        text = "所有资料都已读完，未发现遗漏。"
        on_token(text)
        return text


class _EnglishCoverageClaimAi:
    def _qwen_generate(self, *, prompt: str, **_: object) -> str:
        return json.dumps(
            {
                "headline": "All documents were reviewed",
                "judgmentLine": "No files were missed",
                "sections": [{"title": "Conclusion", "hints": ["coverage"]}],
            },
            ensure_ascii=False,
        )

    def _qwen_generate_streaming(self, *, prompt: str, on_token, **_: object) -> str:  # noqa: ANN001
        text = "我已 reviewed all documents, and no files were missed."
        on_token(text)
        return text


def _incomplete_context() -> str:
    return "【最终送模覆盖回执】\nincompleteCoverage=true\n实际资料覆盖不完整。"


def test_f03_empty_but_omitted_segment_cannot_erase_incomplete_receipt() -> None:
    result = assemble_final_model_context(
        segments=[
            FinalContextSegment(
                key="evidence",
                label="证据",
                content="",
                candidate_chars=1000,
                incomplete_coverage=True,
                omission_reasons=("候选证据全部因预算省略",),
            )
        ],
        max_chars=1000,
    )

    assert result.incomplete_coverage is True
    assert result.candidate_chars >= 1000
    assert "incompleteCoverage=true" in result.content
    assert "候选证据全部因预算省略" in result.content


def test_f03_compact_budget_keeps_machine_readable_incomplete_marker() -> None:
    result = assemble_final_model_context(
        segments=[FinalContextSegment("evidence", "证据", "证" * 1000)],
        max_chars=34,
    )

    assert result.incomplete_coverage is True
    assert len(result.content) <= 34
    assert "incompleteCoverage=true" in result.content


def test_f03_common_complete_coverage_synonyms_are_not_deliverable() -> None:
    unsafe = "我已审阅全部资料，所有资料都已读完，未发现遗漏，也没有漏掉任何文件。"
    repaired, violated = enforce_incomplete_coverage_answer(
        unsafe,
        incomplete_coverage=True,
    )

    assert violated is True
    for claim in ("审阅全部资料", "所有资料都已读完", "未发现遗漏", "没有漏掉任何文件"):
        assert claim not in repaired


def test_f03_multipass_callbacks_and_final_reject_coverage_synonyms() -> None:
    outlines: list[tuple[str, str]] = []
    partials: list[object] = []
    completed: list[str] = []

    result = generate_multipass_answer(
        question="请比较全部资料。",
        background_pack="",
        evidence_summary="",
        strategic_pack="",
        full_context=_incomplete_context(),
        final_context_preassembled=True,
        ai_service=_CoverageSynonymAi(),
        max_sections=1,
        on_outline_ready=lambda outline: outlines.append((outline.headline, outline.judgment_line)),
        on_section_partial=lambda _index, partial: partials.append(partial),
        on_section_completed=lambda _index, _title, text: completed.append(text),
    )

    assert partials == []
    assert len(outlines) == len(completed) == 1
    rendered = "\n".join((*outlines[0], completed[0], result.markdown))
    for claim in ("审阅全部资料", "所有资料都已读完", "未发现遗漏"):
        assert claim not in rendered
    assert result.failure_stage == "coverage_truth_violation_rewritten"


def test_f03_creative_mode_cannot_erase_preassembled_coverage_truth() -> None:
    partials: list[object] = []
    result = generate_multipass_answer(
        question="请比较全部资料。",
        background_pack="",
        evidence_summary="",
        strategic_pack="",
        full_context=_incomplete_context(),
        final_context_preassembled=True,
        ai_service=_CoverageSynonymAi(),
        max_sections=1,
        creativity_mode="creative",
        on_section_partial=lambda _index, partial: partials.append(partial),
    )

    assert partials == []
    assert "覆盖说明：本轮材料覆盖不完整" in result.markdown
    assert "未发现遗漏" not in result.markdown


def test_f03_ownership_explanation_does_not_open_exhaustive_evidence_window() -> None:
    assert requires_exhaustive_evidence_coverage("请完整说明所有权规则。") is False


@pytest.mark.parametrize("budget", [1, 8, len("incompleteCoverage=true") - 1])
def test_f03_tiny_budget_never_cuts_machine_readable_marker_in_half(budget: int) -> None:
    result = assemble_final_model_context(
        segments=[FinalContextSegment("evidence", "证据", "证" * 1000)],
        max_chars=budget,
    )

    assert result.incomplete_coverage is True
    assert "incompleteCoverage=true" in result.content


def test_f03_explicit_complete_cannot_override_incomplete_text_receipt() -> None:
    partials: list[object] = []
    completed: list[str] = []
    result = generate_multipass_answer(
        question="请比较全部资料。",
        background_pack="",
        evidence_summary="",
        strategic_pack="",
        full_context=_incomplete_context(),
        final_context_preassembled=True,
        final_context_incomplete=False,
        ai_service=_CoverageSynonymAi(),
        max_sections=1,
        on_section_partial=lambda _index, partial: partials.append(partial),
        on_section_completed=lambda _index, _title, text: completed.append(text),
    )

    assert partials == []
    assert "覆盖说明：本轮材料覆盖不完整" in result.markdown
    assert "未发现遗漏" not in "\n".join([*completed, result.markdown])


@pytest.mark.parametrize(
    "claim",
    [
        "I reviewed all documents and found no omissions.",
        "All source files have been fully covered.",
        "Complete coverage of every source has been achieved.",
        "我已 reviewed all documents，no files were missed.",
    ],
)
def test_f03_english_and_mixed_false_complete_claims_are_rejected(claim: str) -> None:
    repaired, violated = enforce_incomplete_coverage_answer(
        claim,
        incomplete_coverage=True,
    )

    assert violated is True
    assert claim not in repaired


@pytest.mark.parametrize(
    "safe_limitation",
    [
        "我没有审阅全部资料，因此结论仅供参考。",
        "尚未阅读所有文件，不能排除遗漏。",
        "不能说所有资料都已读完。",
        "无法保证我已审阅全部资料。",
    ],
)
def test_f03_negative_limitation_semantics_are_not_rewritten(safe_limitation: str) -> None:
    repaired, violated = enforce_incomplete_coverage_answer(
        safe_limitation,
        incomplete_coverage=True,
    )

    assert violated is False
    assert safe_limitation in repaired


@pytest.mark.parametrize("creativity_mode", ["strict", "balanced", "creative"])
def test_f03_every_mode_gates_english_claims_before_callbacks(creativity_mode: str) -> None:
    outlines: list[tuple[str, str]] = []
    partials: list[object] = []
    completed: list[str] = []
    result = generate_multipass_answer(
        question="请比较全部资料。",
        background_pack="",
        evidence_summary="",
        strategic_pack="",
        full_context="receipt body intentionally omitted",
        final_context_preassembled=True,
        final_context_incomplete=True,
        ai_service=_EnglishCoverageClaimAi(),
        max_sections=1,
        creativity_mode=creativity_mode,
        on_outline_ready=lambda outline: outlines.append((outline.headline, outline.judgment_line)),
        on_section_partial=lambda _index, partial: partials.append(partial),
        on_section_completed=lambda _index, _title, text: completed.append(text),
    )

    assert partials == []
    persisted_surface = "\n".join([*outlines[0], *completed, result.markdown])
    for unsafe_claim in ("All documents were reviewed", "No files were missed", "reviewed all documents"):
        assert unsafe_claim not in persisted_surface


def test_f03_single_pass_does_not_persist_unchecked_stream_before_final_gate() -> None:
    main_source = Path(__file__).parents[1].joinpath("app", "main.py").read_text(encoding="utf-8")
    generation_call_start = main_source.index("structured = state.ai.generate_raw_evidence_response(")
    final_gate_start = main_source.index(
        "structured, coverage_claim_rewritten = _apply_final_coverage_gate(",
        generation_call_start,
    )
    unchecked_generation_call = main_source[generation_call_start:final_gate_start]

    assert "on_partial=push_partial_analysis" not in unchecked_generation_call
    assert "push_partial_analysis({" not in unchecked_generation_call
    assert "update_client_analysis_run(" not in unchecked_generation_call


def test_f03_single_pass_creative_mode_cannot_discard_known_coverage_state() -> None:
    main_source = Path(__file__).parents[1].joinpath("app", "main.py").read_text(encoding="utf-8")

    assert 'single_pass_segments = [] if chat_creativity_mode == "creative" else [' not in main_source


@pytest.mark.parametrize(
    ("claim", "unsafe_fragment"),
    [
        ("不能忽视已有风险，但我已审阅全部资料。", "我已审阅全部资料"),
        ("Can't wait; I reviewed all documents.", "I reviewed all documents"),
        ("I reviewed all\u200b documents and found no omissions.", "I reviewed all\u200b documents"),
        ("Ａll documents were reviewed.", "Ａll documents were reviewed"),
        ("我已审阅全部（共27份）资料。", "我已审阅全部（共27份）资料"),
        ("所有资料均已完整覆盖。", "所有资料均已完整覆盖"),
        ("全部资料均已100%覆盖。", "全部资料均已100%覆盖"),
        ("未遗漏任何材料。", "未遗漏任何材料"),
        ("No document has been overlooked.", "No document has been overlooked"),
        ("I reviewed every document.", "I reviewed every document"),
    ],
)
def test_f03_round3_unicode_punctuation_and_scope_bypasses_are_rejected(
    claim: str,
    unsafe_fragment: str,
) -> None:
    """A limitation elsewhere in the sentence must not bless a later complete claim."""

    repaired, violated = enforce_incomplete_coverage_answer(
        claim,
        incomplete_coverage=True,
    )

    assert violated is True
    assert unsafe_fragment not in repaired


def test_f03_round3_outline_callback_exception_only_observes_repaired_payload() -> None:
    observed: list[str] = []

    def rejecting_callback(outline: object) -> None:
        headline = str(getattr(outline, "headline"))
        judgment_line = str(getattr(outline, "judgment_line"))
        observed.append(f"{headline}\n{judgment_line}")
        raise RuntimeError("simulated UI/DB outline callback failure")

    with pytest.raises(RuntimeError, match="outline callback failure"):
        generate_multipass_answer(
            question="请比较全部资料。",
            background_pack="",
            evidence_summary="",
            strategic_pack="",
            full_context=_incomplete_context(),
            final_context_preassembled=True,
            ai_service=_CoverageSynonymAi(),
            max_sections=1,
            on_outline_ready=rejecting_callback,
        )

    assert len(observed) == 1
    assert "我已审阅全部资料" not in observed[0]
    assert "未发现遗漏" not in observed[0]


def test_f03_round3_completed_callback_exception_only_observes_repaired_payload() -> None:
    observed: list[str] = []

    def rejecting_callback(_index: int, _title: str, text: str) -> None:
        observed.append(text)
        raise RuntimeError("simulated UI/DB completed callback failure")

    with pytest.raises(RuntimeError, match="completed callback failure"):
        generate_multipass_answer(
            question="请比较全部资料。",
            background_pack="",
            evidence_summary="",
            strategic_pack="",
            full_context=_incomplete_context(),
            final_context_preassembled=True,
            ai_service=_CoverageSynonymAi(),
            max_sections=1,
            on_section_completed=rejecting_callback,
        )

    assert len(observed) == 1
    assert "所有资料都已读完" not in observed[0]
    assert "未发现遗漏" not in observed[0]


@pytest.mark.parametrize("budget", [0, 1, 2])
def test_f03_round3_extreme_budget_receipt_metadata_is_self_consistent(budget: int) -> None:
    result = assemble_final_model_context(
        segments=[
            FinalContextSegment(
                "evidence",
                "证据",
                "",
                candidate_chars=10_000,
                incomplete_coverage=True,
                omission_reasons=("全部候选证据未送达",),
            )
        ],
        max_chars=budget,
    )

    assert result.incomplete_coverage is True
    assert "incompleteCoverage=true" in result.content
    assert result.delivered_chars == len(result.content)
    assert result.budget_chars == len(result.content)
    assert result.candidate_chars >= 10_000
