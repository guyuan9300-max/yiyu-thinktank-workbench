from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.db import Database
from app.services.data_center_access import DataCenterAccessContext
from app.services.review_narrative import (
    build_weekly_event_review_cards_draft,
    build_weekly_event_review_cards_fallback,
    build_weekly_mainline_cards_draft,
    build_weekly_mainline_evidence_pack,
    build_weekly_overview_draft,
    weekly_mainline_attachment_texts,
)
from app.services.review_narrative_stage_receipts import (
    EVENT_CLASSIFICATION,
    MAINLINE_SYNTHESIS,
    OVERVIEW_NARRATIVE,
    WeeklyReviewReceiptContractError,
    attach_weekly_review_receipt_runtime,
    assess_weekly_review_stage,
    build_weekly_review_source_manifest,
    record_weekly_review_stage_receipt,
    weekly_review_project_ids,
)


ACCESS = DataCenterAccessContext(
    sandbox_id="sbx-isolated-dou08",
    organization_id="org-isolated-dou08",
    viewer_user_id="user-isolated-dou08",
    role="ceo",
)

NOW = "2026-07-21T00:00:00+00:00"


class _ReadyWeeklyAi:
    def __init__(self, output: dict) -> None:
        self.output = output

    def get_health(self) -> SimpleNamespace:
        return SimpleNamespace(
            provider="doubao",
            model="doubao-isolated-weekly-test",
            fingerprint="isolated-snapshot-a",
            ready=True,
        )

    def _qwen_generate(self, *_args, **_kwargs) -> dict:
        return self.output

    def _has_sufficient_cjk(self, _text: str) -> bool:
        return True


def _seed_receipt_scope(db: Database) -> None:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, organization_name,
            created_at, updated_at
        ) VALUES(?, 'organization', '隔离周复盘回执', 'active', ?, '隔离组织', ?, ?)
        """,
        (ACCESS.sandbox_id, ACCESS.organization_id, NOW, NOW),
    )


def _event_ai_output(evidence_pack: dict) -> dict:
    fallback = build_weekly_event_review_cards_fallback(evidence_pack)
    return {
        "cards": [
            {
                "id": card.id,
                "title": card.title,
                "cardKind": card.cardKind,
                "taskIds": list(card.taskIds),
                "reflectionPromptText": card.reflectionPromptText,
                "progressText": "",
                "nextActionText": "",
                "materialSuggestionText": "",
                "confidence": card.confidence,
            }
            for card in fallback.cards
        ]
    }


def _evidence_pack() -> dict:
    return {
        "weekLabel": "2026-W30",
        "tasks": [
            {
                "taskId": "task-a",
                "title": "不得写入回执的任务正文",
                "projectContext": {
                    "projectModuleId": "project-module-a",
                    "projectFlowId": "project-flow-a",
                },
            },
            {
                "taskId": "task-b",
                "title": "另一条不得写入回执的任务正文",
                "projectContext": {
                    "projectModuleId": "project-module-a",
                    "projectFlowId": "project-flow-b",
                },
            },
        ],
        "backgroundTasks": [{"taskId": "task-old", "title": "历史背景正文"}],
        "storyWebByLine": [
            {
                "eventLineId": "event-line-a",
                "snapshotVersion": "7",
                "currentWork": "不得写入回执的故事正文",
            }
        ],
        "evidenceMeta": {"materialPackFingerprint": "pack-fingerprint-a"},
        "materialPack": {
            "packFingerprint": "pack-fingerprint-a",
            "tasks": [
                {"taskId": "task-a", "updatedAt": "2026-07-21T01:00:00Z", "title": "任务正文A"},
                {"taskId": "task-b", "updatedAt": "2026-07-21T02:00:00Z", "title": "任务正文B"},
            ],
            "reviewEntries": [
                {"entryId": "review-a", "updatedAt": "2026-07-21T03:00:00Z", "note": "复盘正文"}
            ],
            "eventLines": [
                {"eventLineId": "event-line-a", "updatedAt": "2026-07-21T04:00:00Z", "summary": "事件线正文"}
            ],
            "documents": [
                {
                    "documentId": "doc-a",
                    "version": "2",
                    "lifecycleVersion": "5",
                    "summary": "文档正文",
                }
            ],
            "attachments": [
                {
                    "attachmentId": "attachment-a",
                    "documentUpdatedAt": "2026-07-21T05:00:00Z",
                    "summary": "附件正文",
                }
            ],
        },
    }


def test_manifest_requires_complete_access_scope() -> None:
    with pytest.raises(WeeklyReviewReceiptContractError, match="viewer_user_id"):
        build_weekly_review_source_manifest(
            _evidence_pack(),
            access_context=DataCenterAccessContext(
                sandbox_id="sbx-isolated-dou08",
                organization_id="org-isolated-dou08",
            ),
        )


def test_manifest_contains_stable_ids_versions_and_hashes_only() -> None:
    evidence = _evidence_pack()
    manifest = build_weekly_review_source_manifest(evidence, access_context=ACCESS)

    assert {item["source_type"] for item in manifest} >= {
        "permission_scope",
        "weekly_material_pack",
        "task",
        "weekly_review_entry",
        "event_line",
        "document",
        "attachment",
        "story_snapshot",
    }
    assert all(item["source_id"] and item["content_hash"] for item in manifest)
    serialized = json.dumps(manifest, ensure_ascii=False)
    for forbidden in ("任务正文", "复盘正文", "事件线正文", "文档正文", "附件正文", "故事正文"):
        assert forbidden not in serialized
    assert weekly_review_project_ids(evidence) == [
        "project-flow-a",
        "project-flow-b",
        "project-module-a",
    ]


def test_event_classification_requires_exact_task_coverage() -> None:
    evidence = _evidence_pack()
    passed = assess_weekly_review_stage(
        EVENT_CLASSIFICATION,
        evidence_pack=evidence,
        output={
            "cards": [
                {"id": "card-a", "taskIds": ["task-a"]},
                {"id": "card-b", "taskIds": ["task-b"]},
            ]
        },
    )
    duplicated = assess_weekly_review_stage(
        EVENT_CLASSIFICATION,
        evidence_pack=evidence,
        output={"cards": [{"id": "card-a", "taskIds": ["task-a", "task-a", "task-b"]}]},
    )

    assert passed.quality_gate_status == "passed"
    assert passed.quality_gate["exact_task_coverage"] is True
    assert duplicated.quality_gate_status == "failed"


def test_mainline_and_overview_are_partial_until_their_schema_has_source_ids() -> None:
    evidence = _evidence_pack()
    mainline = assess_weekly_review_stage(
        MAINLINE_SYNTHESIS,
        evidence_pack=evidence,
        output={
            "summaryText": "本周完成一项有证据的交付。",
            "mainlines": [{"title": "主线A", "progressText": "完成A", "nextGoalText": "核对B"}],
        },
    )
    overview = assess_weekly_review_stage(
        OVERVIEW_NARRATIVE,
        evidence_pack=evidence,
        output={
            "headline": "本周完成一项有证据的交付。",
            "needsAttention": [],
            "onTrack": [],
            "blockerSummary": [],
            "nextWeekHint": "",
            "nextWeekFocus": [],
        },
    )

    assert mainline.quality_gate_status == "partial"
    assert mainline.quality_gate["mainline_has_stable_source_attribution"] is False
    assert overview.quality_gate_status == "partial"
    assert overview.quality_gate["overview_has_stable_source_attribution"] is False


def test_completed_receipt_cannot_hide_failed_structure_or_store_raw_output(tmp_path) -> None:
    db = Database(tmp_path / "dou08-receipt.db")
    evidence = _evidence_pack()
    with pytest.raises(WeeklyReviewReceiptContractError, match="quality gate failed"):
        record_weekly_review_stage_receipt(
            db,
            substage=EVENT_CLASSIFICATION,
            week_label="2026-W30",
            evidence_pack=evidence,
            output={"cards": [{"id": "card-a", "taskIds": ["task-a"]}]},
            access_context=ACCESS,
            provider="doubao",
            model_name="fake-isolated-model",
        )

    secret_output = "不得写入回执的模型正文"
    run_id = record_weekly_review_stage_receipt(
        db,
        substage=EVENT_CLASSIFICATION,
        week_label="2026-W30",
        evidence_pack=evidence,
        output={
            "cards": [
                {"id": "card-a", "taskIds": ["task-a"], "text": secret_output},
                {"id": "card-b", "taskIds": ["task-b"]},
            ]
        },
        access_context=ACCESS,
        provider="doubao",
        model_name="fake-isolated-model",
    )

    row = db.fetchone("SELECT * FROM doubao_stage_run_receipts WHERE run_id=?", (run_id,))
    assert row is not None
    assert row["stage_id"] == "DOU-08"
    assert row["prompt_version"] == "weekly-event-review-v1"
    assert row["quality_gate_status"] == "passed"
    assert json.loads(row["project_scope_json"]) == [
        "project-flow-a",
        "project-flow-b",
        "project-module-a",
    ]
    assert json.loads(row["time_scope_json"]) == {"weekLabel": "2026-W30"}
    serialized = "|".join("" if value is None else str(value) for value in tuple(row))
    assert secret_output not in serialized
    assert "不得写入回执" not in serialized


def test_current_and_background_task_overlap_is_a_hard_failure() -> None:
    evidence = _evidence_pack()
    evidence["backgroundTasks"] = [{"taskId": "task-a"}]
    assessed = assess_weekly_review_stage(
        EVENT_CLASSIFICATION,
        evidence_pack=evidence,
        output={"cards": [{"id": "card-a", "taskIds": ["task-a", "task-b"]}]},
    )
    assert assessed.quality_gate_status == "failed"
    assert assessed.quality_gate["current_background_boundary_disjoint"] is False


def test_real_event_generation_persists_receipt_before_returning_ai_content(tmp_path) -> None:
    db = Database(tmp_path / "dou08-runtime-event.db")
    _seed_receipt_scope(db)
    raw_evidence = _evidence_pack()
    evidence = attach_weekly_review_receipt_runtime(
        raw_evidence,
        db=db,
        access_context=ACCESS,
    )
    ai = _ReadyWeeklyAi(_event_ai_output(raw_evidence))

    result = build_weekly_event_review_cards_draft(
        ai=ai, week_label="2026-W30", evidence_pack=evidence
    )

    assert result.generatedBy == "ai"
    row = db.fetchone(
        "SELECT * FROM doubao_stage_run_receipts WHERE prompt_version=?",
        ("weekly-event-review-v1",),
    )
    assert row is not None
    assert row["status"] == "completed"
    assert row["quality_gate_status"] == "passed"
    sources = json.loads(row["input_sources_json"])
    assert any(item["source_type"] == "prompt_invocation" for item in sources)
    serialized = "|".join("" if value is None else str(value) for value in tuple(row))
    assert "只输出 JSON" not in serialized
    assert "不得写入回执" not in serialized


def test_production_evidence_builder_automatically_freezes_receipt_authority(tmp_path) -> None:
    db = Database(tmp_path / "dou08-production-builder.db")
    _seed_receipt_scope(db)

    evidence = build_weekly_mainline_evidence_pack(
        db=db,
        data_dir=tmp_path,
        week_label="2026-W30",
        items=[],
        include_data_center=False,
        access_context=ACCESS,
    )

    assert getattr(evidence, "receipt_required", False) is True
    assert evidence.receipt_runtime is not None
    assert evidence.receipt_runtime.access_context == ACCESS


def test_mainline_and_overview_generation_use_same_frozen_runtime(tmp_path) -> None:
    db = Database(tmp_path / "dou08-runtime-chain.db")
    _seed_receipt_scope(db)
    evidence = attach_weekly_review_receipt_runtime(
        _evidence_pack(),
        db=db,
        access_context=ACCESS,
    )
    mainline_ai = _ReadyWeeklyAi(
        {
            "summaryText": "本周围绕两项真实任务完成了阶段推进，并形成了下一周可以继续核对的明确方向。",
            "mainlines": [
                {
                    "title": "项目主线推进",
                    "taskCount": 2,
                    "completedCount": 2,
                    "pendingCount": 0,
                    "progressText": "本周两项任务都已完成，并把原本分散的信息整理成同一条可核对的项目脉络。当前进度已经能够支持后续复盘。",
                    "nextGoalText": "下一周继续核对实际使用反馈，并据此明确下一阶段的工作重心。",
                }
            ],
        }
    )

    mainline = build_weekly_mainline_cards_draft(
        ai=mainline_ai, week_label="2026-W30", evidence_pack=evidence
    )
    attachments = weekly_mainline_attachment_texts(evidence)
    overview_ai = _ReadyWeeklyAi(
        {
            "headline": "本周两项任务已从分散执行收束为一条能够持续核对的项目主线，下一步应结合真实使用反馈继续完善。",
            "needsAttention": [],
            "onTrack": [
                {
                    "lineName": "项目主线推进",
                    "progress": "两项任务已经完成并形成连贯的项目脉络。",
                }
            ],
            "blockerSummary": [],
            "nextWeekHint": "围绕真实反馈继续核对主线是否完整。",
            "nextWeekFocus": ["核对真实使用反馈并完善项目主线"],
        }
    )
    overview, _, _ = build_weekly_overview_draft(
        ai=overview_ai,
        week_label="2026-W30",
        items=[],
        org_dna_modules=[],
        narratives=[],
        fallback_overview="隔离兜底内容",
        fallback_focus_lines=[],
        fallback_next_focus=[],
        attachment_texts=attachments,
    )

    assert mainline.generatedBy == "ai"
    assert "本周两项任务" in overview
    rows = db.fetchall(
        "SELECT prompt_version, status, quality_gate_status, sandbox_id, organization_id "
        "FROM doubao_stage_run_receipts ORDER BY created_at, run_id"
    )
    assert {row["prompt_version"] for row in rows} == {
        "weekly-mainline-v1",
        "weekly-overview-v1",
    }
    # 中文架构门禁：当前输出协议还没有逐条稳定来源编号，所以只能是“部分完成”。
    assert all(row["status"] == "partial" for row in rows)
    assert all(row["quality_gate_status"] == "partial" for row in rows)
    assert all(row["sandbox_id"] == ACCESS.sandbox_id for row in rows)
    assert all(row["organization_id"] == ACCESS.organization_id for row in rows)


def test_receipt_failure_blocks_ai_content_from_real_generation_path(
    tmp_path, monkeypatch
) -> None:
    db = Database(tmp_path / "dou08-runtime-fail-closed.db")
    _seed_receipt_scope(db)
    raw_evidence = _evidence_pack()
    evidence = attach_weekly_review_receipt_runtime(
        raw_evidence,
        db=db,
        access_context=ACCESS,
    )
    ai = _ReadyWeeklyAi(_event_ai_output(raw_evidence))

    def _fail_receipt(*_args, **_kwargs):
        raise WeeklyReviewReceiptContractError("isolated receipt write failed")

    monkeypatch.setattr(
        "app.services.review_narrative.record_weekly_review_runtime_stage",
        _fail_receipt,
    )
    with pytest.raises(WeeklyReviewReceiptContractError, match="receipt write failed"):
        build_weekly_event_review_cards_draft(
            ai=ai, week_label="2026-W30", evidence_pack=evidence
        )


def test_overview_refuses_explicit_attachment_list_without_frozen_evidence() -> None:
    with pytest.raises(WeeklyReviewReceiptContractError, match="lost its frozen evidence"):
        build_weekly_overview_draft(
            ai=_ReadyWeeklyAi({"headline": "不得返回的模型总览"}),
            week_label="2026-W30",
            items=[],
            org_dna_modules=[],
            narratives=[],
            fallback_overview="隔离兜底内容",
            fallback_focus_lines=[],
            fallback_next_focus=[],
            attachment_texts=[],
        )


def test_empty_organization_is_only_allowed_for_verified_local_sandbox(tmp_path) -> None:
    db = Database(tmp_path / "dou08-local-scope.db")
    db.execute(
        """
        INSERT INTO sandboxes(id, kind, name, status, organization_id, created_at, updated_at)
        VALUES('sbx-local-isolated', 'local', '隔离本地空间', 'active', NULL, ?, ?)
        """,
        (NOW, NOW),
    )
    local_access = DataCenterAccessContext(
        sandbox_id="sbx-local-isolated",
        organization_id="",
        viewer_user_id="user-local-isolated",
        role="owner",
    )
    evidence = attach_weekly_review_receipt_runtime(
        _evidence_pack(), db=db, access_context=local_access
    )
    assert evidence.receipt_runtime is not None
    assert evidence.receipt_runtime.verified_local_sandbox is True

    db.execute(
        """
        INSERT INTO sandboxes(id, kind, name, status, organization_id, created_at, updated_at)
        VALUES('sbx-org-without-org', 'organization', '缺失组织边界', 'active', NULL, ?, ?)
        """,
        (NOW, NOW),
    )
    with pytest.raises(WeeklyReviewReceiptContractError, match="organization_id"):
        attach_weekly_review_receipt_runtime(
            _evidence_pack(),
            db=db,
            access_context=DataCenterAccessContext(
                sandbox_id="sbx-org-without-org",
                organization_id="",
                viewer_user_id="user-isolated",
                role="owner",
            ),
        )
