"""仍在执行的已知失败，以及被删除测试留下的旧功能验收债务。

最初生成自 commit 6378ac1 后的全量测试结果：90 failed / 466 passed / 24min。
修复项会从这里逐项移除；当前清单只保留仍可复现的完整 nodeid，不能再把
最初的 90 个失败数当作当前状态。

修复策略：
- 已批量修：document_path_optimizations 表、document_cards 9 列、
  local_model_tasks 表、UnderstandingSnapshotV1Record.humanBrief
- 本轮已从清单移除并转为真实回归门禁：移动端文字导入、跨组织申请、
  组织 DNA v2，以及已被新的墓碑测试替代的事件线旧失效条目。

2026-07-20 复核发现，下方 74 个 nodeid 全部指向已经删除的测试文件，pytest
根本不会收集它们。因此它们不能继续伪装成 ``KNOWN_FAILING_TESTS``；它们属于
必须逐条恢复或通过产品决议退出的 ``LEGACY_ACCEPTANCE_DEBT``。

真正仍会被 pytest 收集的历史失败已经全部修复并转成普通回归门禁。CI 当前
不再允许任何自动 xfail 豁免。债务清单的完整性由
``test_legacy_acceptance_denominator.py`` 校验，业务状态仍以审计报告为准。
"""

from __future__ import annotations

# 注：完整 nodeid 路径，pytest 会按这个串匹配 item.nodeid
LEGACY_ACCEPTANCE_DEBT: frozenset[str] = frozenset({
    "tests/test_api_smoke.py::test_analysis_run_keeps_evidence_summary_when_long_answer_fails",
    "tests/test_api_smoke.py::test_auth_me_keeps_cached_session_when_cloud_is_temporarily_unavailable",
    "tests/test_api_smoke.py::test_chat_falls_back_to_local_retrieval_summary_when_llm_generation_times_out",
    "tests/test_api_smoke.py::test_chat_local_fallback_includes_workspace_state_summary",
    "tests/test_api_smoke.py::test_chat_start_returns_loading_then_poll_completes",
    "tests/test_api_smoke.py::test_chat_timeout_does_not_preserve_opening_stage_placeholder_text",
    "tests/test_api_smoke.py::test_chat_timeout_does_not_preserve_placeholder_partial_text",
    "tests/test_api_smoke.py::test_chat_uses_knowledge_citations_and_general_answer_fallback",
    "tests/test_api_smoke.py::test_client_dna_documents_are_saved_and_prioritized_in_chat_context",
    "tests/test_api_smoke.py::test_cloud_task_board_builds_event_line_shadow_and_memory_hints",
    "tests/test_api_smoke.py::test_data_center_ingest_skips_task_with_missing_client",
    # 注：test_event_line_clarification_draft_can_be_generated_from_conversation
    # 已被 document_path_optimizations + document_cards schema 修复（ee88d0c），从清单移除
    "tests/test_api_smoke.py::test_event_line_report_snapshot_includes_document_parse_fields_locally",
    "tests/test_api_smoke.py::test_feishu_user_binding_callback_persists_current_user",
    "tests/test_api_smoke.py::test_feishu_user_binding_start_uses_configured_public_callback",
    "tests/test_api_smoke.py::test_identity_role_query_requires_explicit_role_evidence",
    "tests/test_api_smoke.py::test_intelligence_baseline_schema_api_and_legacy_topics_compatibility",
    "tests/test_api_smoke.py::test_intelligence_capture_deduplicates_by_content_hash_and_similar_title",
    "tests/test_api_smoke.py::test_intelligence_capture_explains_no_new_items",
    "tests/test_api_smoke.py::test_intelligence_capture_filters_weak_signals_and_keeps_selected_advisor_item",
    "tests/test_api_smoke.py::test_intelligence_capture_test_runs_single_radar",
    "tests/test_api_smoke.py::test_intelligence_demo_seed_creates_end_to_end_sample_data",
    "tests/test_api_smoke.py::test_intelligence_easyspider_source_config_feeds_candidate_items",
    "tests/test_api_smoke.py::test_intelligence_item_light_analysis_classifies_direction_and_action_fields",
    "tests/test_api_smoke.py::test_intelligence_item_with_attachment_url_creates_document_artifact",
    "tests/test_api_smoke.py::test_intelligence_normal_web_source_config_feeds_candidate_items",
    "tests/test_api_smoke.py::test_intelligence_priority_urls_are_passed_to_capture_search",
    "tests/test_api_smoke.py::test_intelligence_profile_outputs_work_context_and_background_enrichment_is_not_topic",
    "tests/test_api_smoke.py::test_intelligence_profile_waits_for_material_then_refreshes",
    "tests/test_api_smoke.py::test_intelligence_profiles_admin_overrides_custom_profile_and_trial_run",
    "tests/test_api_smoke.py::test_intelligence_profiles_bootstrap_system_radars_and_capture_with_search_intents",
    "tests/test_api_smoke.py::test_intelligence_profiles_cover_clients_projects_and_feedback_updates_checksum",
    "tests/test_api_smoke.py::test_intelligence_rsshub_source_config_feeds_candidate_items",
    "tests/test_api_smoke.py::test_intelligence_scheduler_runs_due_radars_only",
    "tests/test_api_smoke.py::test_intelligence_scope_radars_ingest_candidate_evidence_and_review",
    "tests/test_api_smoke.py::test_intelligence_share_records_are_created_per_recipient_with_viewer_details",
    "tests/test_api_smoke.py::test_intelligence_source_packages_configs_and_fetch_jobs",
    "tests/test_api_smoke.py::test_intelligence_trendradar_source_config_feeds_public_opinion_candidate",
    "tests/test_api_smoke.py::test_intro_fallback_filters_ppt_noise_and_keeps_client_materials_with_service_provider_mentions",
    "tests/test_api_smoke.py::test_memory_backfill_route_upgrades_legacy_tasks_and_reviews",
    "tests/test_api_smoke.py::test_org_dna_context_is_injected_into_topics_and_analysis",
    "tests/test_api_smoke.py::test_organization_dna_upload_replace_and_settings_roundtrip",
    "tests/test_api_smoke.py::test_rebuild_backfills_logical_mappings_for_existing_knowledge_docs",
    "tests/test_api_smoke.py::test_review_dashboard_drill_target_supports_support_request",
    "tests/test_api_smoke.py::test_review_dashboard_surfaces_cross_week_trend_signals",
    "tests/test_api_smoke.py::test_settings_accept_qwen_provider",
    "tests/test_api_smoke.py::test_strategic_cockpit_ceo_confirm_persists_snapshot",
    "tests/test_api_smoke.py::test_strategic_meeting_pack_apply_updates_cockpit_snapshot",
    "tests/test_api_smoke.py::test_strategic_meeting_pack_apply_updates_event_line_memory",
    "tests/test_api_smoke.py::test_strategic_meeting_pack_writes_into_meeting_object",
    "tests/test_api_smoke.py::test_strategy_query_prefers_cross_category_materials",
    "tests/test_api_smoke.py::test_template_fill_start_reuses_existing_active_run_for_same_template",
    "tests/test_api_smoke.py::test_topic_candidate_async_insight_prepare_returns_cached_status",
    "tests/test_api_smoke.py::test_topic_candidate_chat_fallback_answers_cost_question",
    "tests/test_api_smoke.py::test_topic_candidate_chat_uses_candidate_context",
    "tests/test_api_smoke.py::test_topic_candidate_generates_deep_analysis_on_demand",
    "tests/test_api_smoke.py::test_topic_candidate_insight_grounds_editorial_note_to_article_facts",
    "tests/test_api_smoke.py::test_topic_candidate_insight_uses_advisor_context_and_refreshes_when_facts_change",
    "tests/test_api_smoke.py::test_topic_capture_writes_real_search_results_into_candidate_pool",
    "tests/test_api_smoke.py::test_topic_radar_update_persists_intelligence_config_fields",
    "tests/test_api_smoke.py::test_topics_promote_tasks_auto_shares_and_admin_diagnostics",
    "tests/test_api_smoke.py::test_topics_task_plan_and_batch_promote",
    "tests/test_api_smoke.py::test_vectorize_answer_creates_memory_doc_and_export_answer_writes_docx",
    "tests/test_api_smoke.py::test_weekly_review_analysis_ignores_polluted_event_line_background",
    "tests/test_api_smoke.py::test_workspace_import_builds_document_cards_and_knowledge_status",
    "tests/test_knowledge_v2.py::test_ingest_document_knowledge_moves_derived_intro_into_background_layer",
    "tests/test_knowledge_v2.py::test_retrieve_knowledge_bundle_semantic_recall_can_append_new_doc",
    "tests/test_local_model_optimizer.py::test_processes_card_and_virtual_path_without_moving_original_file",
    # 注：test_empty_queue 和 test_requeue_interrupted 已被 local_model_tasks
    # schema 补建（commit 6378ac1）修复，从清单移除。
    # --- tests/test_ai_template_fill.py (7 个，AiHealth 调用签名 / token 预算漂移) ---
    "tests/test_ai_template_fill.py::test_generate_template_field_values_batch_returns_cleaned_mapping",
    "tests/test_ai_template_fill.py::test_exact_fact_field_stays_conservative_when_model_returns_process_hint",
    "tests/test_ai_template_fill.py::test_governance_field_does_not_output_process_style_hint",
    "tests/test_ai_template_fill.py::test_quantitative_field_cannot_use_vague_description_as_fact",
    "tests/test_ai_template_fill.py::test_generate_chat_response_extreme_context_uses_relaxed_profile",
    "tests/test_ai_template_fill.py::test_generate_chat_response_retry_downgrades_to_fast_non_thinking",
    "tests/test_ai_template_fill.py::test_build_chat_generation_profile_prefers_shorter_first_answer_budget",
})

# 只有“文件存在且 pytest 会收集”的失败才允许进入这里。当前为零；后续若要新增，
# 必须同时提供负责人、退出条件和到期日期，不能再用不存在的 nodeid 粉饰门禁。
KNOWN_FAILING_TESTS: frozenset[str] = frozenset()
