"""Explicit schema contracts for runtime services.

The old application allowed service methods and startup workers to execute
``CREATE TABLE IF NOT EXISTS`` on demand.  That makes a business action also a
schema migration and produces timing-dependent behaviour.  The data-highway
runtime instead has two phases:

1. ``Database._init_schema`` builds every declared runtime service schema.
2. Workers and requests only *require* the frozen contract; they never repair
   it.  A missing table, column or index is an initialization failure.

This distinction is especially important in the isolated LAB, where SQLite
DDL is irreversibly sealed before the application begins serving requests.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


RUNTIME_SCHEMA_CONTRACT_VERSION = "yiyu.runtime-schema-contracts.v1"


class RuntimeSchemaContractError(RuntimeError):
    """Raised when a sealed runtime service schema is absent or incomplete."""


@dataclass(frozen=True)
class RuntimeSchemaContract:
    name: str
    tables: Mapping[str, tuple[str, ...]]
    indexes: tuple[str, ...] = ()


WORKSPACE_CONTEXT_REFRESH_SCHEMA = RuntimeSchemaContract(
    name="workspace-context-refresh.v1",
    tables={
        "workspace_context_refresh_events": (
            "id", "client_id", "sandbox_id", "scope_type", "scope_id",
            "source_type", "source_id", "reason", "priority", "status",
            "job_id", "dedupe_key", "error", "created_at", "updated_at",
        ),
    },
    indexes=(
        "idx_workspace_context_refresh_client",
        "idx_workspace_context_refresh_active_dedupe",
        "idx_workspace_context_refresh_sandbox_client",
        "idx_workspace_context_refresh_sandbox_status",
    ),
)


VECTOR_PROJECTION_SCHEMA = RuntimeSchemaContract(
    name="vector-projection.v1",
    tables={
        "vector_projection_scopes": (
            "organization_id", "sandbox_id", "client_id", "desired_generation",
            "active_generation", "status", "configured_signature",
            "actual_signature", "dimension", "authority_watermark",
            "acl_generation", "source_set_hash", "expected_master_count",
            "expected_chunk_count", "actual_master_count", "actual_chunk_count",
            "active_master_collection", "active_chunk_collection",
            "active_fence_token", "current_job_id", "error", "updated_at",
        ),
        "vector_projection_jobs": (
            "id", "organization_id", "sandbox_id", "client_id", "generation",
            "reason", "status", "configured_signature", "actual_signature",
            "dimension", "authority_watermark", "acl_generation",
            "source_set_hash", "expected_master_count", "expected_chunk_count",
            "actual_master_count", "actual_chunk_count", "shadow_master_collection",
            "shadow_chunk_collection", "lease_owner", "lease_token", "lease_until",
            "attempt_count", "retry_after", "error", "switch_intent_at",
            "alias_switched_at", "confirmed_at", "operation_key", "created_at",
            "started_at", "finished_at", "updated_at",
        ),
        "vector_projection_receipts": (
            "organization_id", "sandbox_id", "client_id", "generation",
            "v2_document_id", "content_hash", "configured_signature",
            "actual_signature", "expected_chunk_count", "actual_chunk_count",
            "status", "error", "updated_at",
        ),
    },
    indexes=(
        "idx_vector_projection_jobs_claim",
        "idx_vector_projection_receipts_current",
        "uq_vector_projection_jobs_operation",
    ),
)


IMPORT_BATCH_DERIVATION_SCHEMA = RuntimeSchemaContract(
    name="import-batch-derivation.v1",
    tables={
        "import_batch_derivation_runs": (
            "root_job_id", "source_set_hash", "rule_version", "state",
            "lease_owner", "lease_token", "fencing_token", "lease_until",
            "attempt_count", "last_error", "created_at", "updated_at",
        ),
        "import_batch_derivation_stage_receipts": (
            "root_job_id", "source_set_hash", "rule_version", "stage", "status",
            "operation_key", "external_job_id", "external_generation",
            "expected_master_count", "expected_chunk_count", "actual_master_count",
            "actual_chunk_count", "detail_json", "error_code", "error_message",
            "created_at", "updated_at", "completed_at",
        ),
        "import_batch_fact_source_receipts": (
            "root_job_id", "source_set_hash", "rule_version",
            "fact_contract_version", "source_index", "document_id",
            "v2_document_id", "knowledge_document_id", "version_chain_id",
            "version_number", "activation_attempt_id", "activation_generation",
            "status", "claim_fencing_token", "invocation_count", "facts_written",
            "facts_skipped_duplicate", "facts_skipped_general", "facts_failed",
            "outcome", "fact_ids_json", "extraction_summary", "detail_json",
            "error_code", "error_message", "created_at", "updated_at", "completed_at",
        ),
    },
    indexes=(
        "idx_import_batch_derivation_runs_claim",
        "idx_import_batch_fact_source_receipts_next",
    ),
)


TEAM_SYNC_SCHEMA = RuntimeSchemaContract(
    name="team-sync.v1",
    tables={
        "team_sync_state": (
            "source_id", "client_id", "organization_id", "sandbox_id",
            "cloud_instance_id", "content_hash", "status", "attempts",
            "last_error", "cloud_team_doc_id", "enqueued_lifecycle_version",
            "synced_at", "created_at", "updated_at",
        ),
        "team_source_document_lineage": (
            "source_id", "organization_id", "sandbox_id", "cloud_instance_id",
            "document_key", "reference_kind", "updated_at",
        ),
        "team_document_membership": (
            "organization_id", "sandbox_id", "cloud_instance_id", "document_key",
            "membership_revision", "membership_hash", "membership_count", "updated_at",
        ),
    },
    indexes=(
        "idx_team_sync_state_status",
        "idx_team_sync_state_client",
        "idx_team_sync_state_org_status",
        "idx_team_sync_state_cloud_scope_status",
        "idx_team_source_document_lineage_scope",
    ),
)


SOURCE_LIFECYCLE_SCHEMA = RuntimeSchemaContract(
    name="source-lifecycle-authority.v1",
    tables={
        "source_registry": (
            "source_id", "client_id", "org_id", "sandbox_id", "status",
            "lifecycle_version", "revoked_at", "restored_at", "purged_at",
            "last_lifecycle_command_id",
        ),
        "source_lifecycle_commands": (
            "command_id", "command_type", "actor_id", "organization_id",
            "sandbox_id", "client_id", "idempotency_key", "request_hash",
            "state", "receipt_json", "created_at", "updated_at",
        ),
        "source_lifecycle_command_targets": (
            "command_id", "source_id", "expected_lifecycle_version",
            "prior_status", "created_at",
        ),
        "source_lifecycle_effects": (
            "effect_id", "command_id", "effect_type", "effect_key", "state",
            "detail_json", "created_at", "updated_at",
        ),
        "source_lifecycle_remote_events": (
            "event_id", "source_id", "organization_id", "sandbox_id",
            "incoming_status", "incoming_lifecycle_version", "applied",
            "result_status", "result_lifecycle_version", "recorded_at",
        ),
    },
    indexes=(
        "idx_source_lifecycle_commands_scope",
        "idx_source_lifecycle_targets_source",
        "idx_source_lifecycle_effects_state",
        "idx_source_lifecycle_remote_source",
        "idx_source_registry_lifecycle_scope",
    ),
)


SOURCE_VERSIONING_SCHEMA = RuntimeSchemaContract(
    name="source-versioning.v1",
    tables={
        "source_registry": (
            "source_id", "client_id", "org_id", "sandbox_id", "status",
            "lifecycle_version", "prev_version_id", "updated_at",
        ),
    },
)


IMPORT_ACTIVATION_SCHEMA = RuntimeSchemaContract(
    name="import-activation-authority.v1",
    tables={
        "import_document_ownership": (
            "import_id", "document_id", "client_id", "staged_path",
            "original_path", "content_hash", "state", "created_at", "updated_at",
        ),
        "import_activation_attempts": (
            "attempt_id", "import_id", "client_id", "document_id",
            "organization_id", "sandbox_id", "actor_id", "generation", "state",
            "source_registry_id", "v2_document_id", "knowledge_document_id",
            "source_content_hash", "predecessor_source_id", "failure_reason",
            "created_at", "updated_at", "committed_at", "compensated_at",
        ),
    },
    indexes=(
        "idx_import_document_ownership_import_state",
        "idx_import_activation_attempt_document_state",
        "idx_import_activation_attempt_import_state",
    ),
)


DOCUMENT_ACTIVATION_OUTBOX_SCHEMA = RuntimeSchemaContract(
    name="document-activation-outbox.v1",
    tables={
        "document_activation_outbox": (
            "outbox_id", "root_event_id", "branch", "branch_order", "attempt_id",
            "activation_generation", "import_id", "organization_id", "sandbox_id",
            "client_id", "project_id", "document_id", "v2_document_id",
            "knowledge_document_id", "source_registry_id", "source_content_hash",
            "source_lifecycle_version", "payload_json", "state", "lease_owner",
            "fencing_token", "attempt_count", "created_at", "started_at",
            "completed_at", "cancelled_at", "updated_at", "lease_expires_at",
            "next_attempt_at", "last_error",
        ),
    },
    indexes=(
        "idx_document_activation_outbox_ready",
        "idx_document_activation_outbox_source",
    ),
)


FACT_AUTHORITY_SCHEMA = RuntimeSchemaContract(
    name="fact-authority.v1",
    tables={
        "atomic_facts": (
            "id", "client_id", "subject_text", "attribute", "value_text",
            "value_normalized", "confidence", "status", "source_registry_id",
            "source_revoked_by_command_id", "status_before_source_revoke",
            "created_at", "updated_at",
        ),
        "atomic_fact_confidence_history": (
            "id", "fact_id", "old_confidence", "new_confidence",
            "trigger_event", "evidence_link", "actor_id", "reasoning_note",
            "changed_at",
        ),
        "atomic_fact_source_evidence": (
            "fact_id", "client_id", "source_v2_document_id",
            "source_v2_chunk_id", "source_registry_id",
            "source_lifecycle_version", "source_content_hash",
            "evidence_text", "created_at", "updated_at",
        ),
    },
    indexes=(
        "idx_atomic_facts_source_registry",
        "idx_fact_conf_hist_fact",
        "idx_fact_conf_hist_trigger",
        "idx_fact_conf_hist_actor",
        "idx_atomic_fact_source_evidence_document",
        "idx_atomic_fact_source_evidence_authority",
    ),
)


BOT_ORGANIZATION_MEMBERSHIP_SCHEMA = RuntimeSchemaContract(
    name="bot-organization-membership.v1",
    tables={
        "bot_members": (
            "id", "organization_id", "display_name", "handle", "actor_id",
            "actor_type", "department_id", "department_name", "description",
            "status", "created_by_user_id", "token_hash", "token_salt",
            "token_prefix", "token_rotated_at", "origin", "cloud_updated_at",
            "synced_from_cloud_at", "created_at", "updated_at",
        ),
        "bot_reporting_lines": (
            "id", "bot_member_id", "report_to_creator",
            "report_to_department_lead", "report_to_ceo",
            "department_leader_user_ids", "ceo_user_ids", "approval_mode",
            "created_at", "updated_at",
        ),
        "bot_permission_policies": (
            "id", "bot_member_id", "capability_key", "enabled",
            "approval_required", "approval_policy", "created_at", "updated_at",
        ),
        "ai_task_plans": (
            "id", "task_id", "bot_member_id", "client_id", "event_line_id",
            "plan_title", "plan_text", "required_modules_json", "steps_json",
            "expected_outputs_json", "write_actions_json", "approval_required",
            "approval_id", "approval_source", "status", "human_initiator_id",
            "approved_by", "approved_at", "supervisor_feedback", "plan_version",
            "prev_plan_json", "created_by_actor_type", "created_by_actor_id",
            "created_at", "updated_at",
        ),
        "org_members_v": (
            "id", "organization_id", "department_id", "full_name", "email",
            "primary_role", "account_status", "membership_status",
            "is_department_lead", "is_manager", "visibility_scope",
            "management_title_id", "management_title_name", "manager_user_id",
            "task_edit_scope", "can_approve_tasks", "can_reassign_tasks",
            "can_change_deadline", "project_role_labels_json", "avatar_url",
            "cloud_updated_at", "synced_from_cloud_at", "is_bot",
        ),
    },
    indexes=(
        "idx_bot_members_status",
        "idx_bot_reporting_member",
        "idx_bot_perm_member",
        "idx_ai_plans_bot",
        "idx_ai_plans_task",
    ),
)


MODULE_DNA_SCHEMA = RuntimeSchemaContract(
    name="module-dna.v1",
    tables={
        "module_definitions": (
            "id", "level", "parent_id", "display_name", "summary",
            "created_at", "updated_at",
        ),
        "module_definition_entries": (
            "id", "module_id", "category", "content", "is_user_quote",
            "source_thread", "source_session", "confidence", "tags_json",
            "superseded_by", "created_at",
        ),
    },
    indexes=("idx_module_entries_module",),
)


# The data-center is a shared foundation used by chat, review, strategy and
# imports.  Declaring the complete persisted shape here prevents one consumer
# from silently creating a private variation of the same "highway" at request
# time.  AI-facing payloads may evolve, but their authority, scope, lifecycle
# and evidence receipts must remain structurally deterministic.
DATA_CENTER_FOUNDATION_SCHEMA = RuntimeSchemaContract(
    name="data-center-foundation.v1",
    tables={
        "data_center_ingest_events": (
            "id", "source_type", "source_id", "source_version", "content_hash",
            "sandbox_id", "organization_id", "department_ids_json",
            "owner_user_id", "client_id", "event_line_id", "task_id",
            "visibility_scope", "content_domain", "lifecycle_status",
            "document_id", "status", "metadata_json", "created_at", "updated_at",
        ),
        "data_center_sync_outbox": (
            "id", "ingest_event_id", "source_type", "source_id", "content_hash",
            "document_id", "organization_id", "department_ids_json",
            "owner_user_id", "visibility_scope", "content_domain",
            "lifecycle_status", "payload_json", "status", "attempts",
            "error_message", "created_at", "updated_at",
        ),
        "data_center_proposal_drafts": (
            "id", "scope_type", "scope_id", "client_id", "page", "mode",
            "kind", "title", "summary", "source_refs_json", "payload_json",
            "status", "dedupe_key", "created_at", "updated_at",
        ),
        "kernel_primary_rollout_runs": (
            "id", "stage", "client_ids_json", "status", "verdict",
            "recommended_action", "created_at", "updated_at",
        ),
        "external_evidence_cards": (
            "id", "source_url", "source_tier", "fact_excerpt", "summary",
            "related_scope_type", "related_scope_id", "confidence", "status",
            "client_id", "created_at", "updated_at",
        ),
        "data_gaps": (
            "id", "client_id", "gap_type", "subject", "internal_value",
            "external_value", "severity", "suggested_action", "status", "detected_at",
        ),
        "evidence_quality_annotations": (
            "id", "source_type", "source_id", "document_id", "excerpt_hash",
            "source_kind", "quality_score", "demotion_score", "authority_hint",
            "human_label", "created_at", "updated_at",
        ),
        "evidence_quality_feedback_snapshots": (
            "id", "window_start", "window_end", "label_counts_json",
            "recommended_rules_json", "created_at",
        ),
        "workspace_answer_value_reviews": (
            "id", "client_id", "message_id", "prompt", "answer_mode",
            "user_visible_quality_status", "usable_answer", "created_at",
        ),
        "workspace_value_validation_sessions": (
            "id", "client_id", "status", "question_set_json",
            "completed_question_ids_json", "summary_json", "created_at", "updated_at",
        ),
        "workspace_answer_quality_failures": (
            "id", "client_id", "message_id", "prompt", "failure_type",
            "severity", "details_json", "status", "created_at", "updated_at",
        ),
        "generation_runtime_state": (
            "client_id", "answer_intent", "provider", "model", "recent_total",
            "recent_timeouts", "recent_local_fallbacks", "recent_successes",
            "stable_fallback_active", "cooldown_until", "updated_at",
        ),
        "data_center_shadow_runs": (
            "id", "scope_type", "scope_id", "page", "mode", "prompt",
            "baseline_json", "candidate_json", "candidate_failed",
            "failure_reason", "created_at",
        ),
        "retrieval_shadow_runs": (
            "id", "client_id", "page", "prompt", "baseline_summary_json",
            "candidate_summary_json", "candidate_better", "failure_reason", "created_at",
        ),
    },
)


DATA_CENTER_INGEST_OUTBOX_SCHEMA = RuntimeSchemaContract(
    name="data-center-ingest-outbox.v1",
    tables={
        "data_center_ingest_outbox": (
            "outbox_id", "job_type", "source_id", "source_version_id",
            "sandbox_id", "organization_id", "payload_json", "state",
            "claim_token", "claim_owner_id", "claim_owner_host",
            "claim_owner_pid", "lease_expires_at", "attempt_count",
            "result_json", "last_error_code", "last_error", "created_at",
            "started_at", "completed_at", "updated_at",
        ),
    },
    indexes=(
        "idx_data_center_ingest_outbox_ready",
        "idx_data_center_ingest_outbox_scope",
    ),
)


CERTIFIED_IMPORT_AUTHORITY_SCHEMA = RuntimeSchemaContract(
    name="certified-import-authority.v1",
    tables={
        "certified_import_authority": (
            "import_id", "job_id", "client_id", "sandbox_id",
            "organization_id", "organization_binding", "workspace_kind",
            "receipt_json", "receipt_sha256", "created_at",
        ),
        "certified_import_recovery": (
            "import_id", "job_id", "client_id", "sandbox_id",
            "organization_id", "organization_binding", "workspace_kind",
            "receipt_json", "receipt_sha256", "state", "rollback_reason",
            "created_at", "updated_at", "completed_at",
        ),
        "certified_import_cleanup_items": (
            "import_id", "document_id", "path_kind", "original_path",
            "expected_sha256", "quarantine_path", "state", "updated_at",
        ),
    },
    indexes=(
        "idx_certified_import_authority_job",
        "idx_certified_import_recovery_job",
    ),
)


RUNTIME_SCHEMA_CONTRACTS = (
    TEAM_SYNC_SCHEMA,
    SOURCE_VERSIONING_SCHEMA,
    SOURCE_LIFECYCLE_SCHEMA,
    IMPORT_ACTIVATION_SCHEMA,
    DOCUMENT_ACTIVATION_OUTBOX_SCHEMA,
    FACT_AUTHORITY_SCHEMA,
    BOT_ORGANIZATION_MEMBERSHIP_SCHEMA,
    MODULE_DNA_SCHEMA,
    WORKSPACE_CONTEXT_REFRESH_SCHEMA,
    VECTOR_PROJECTION_SCHEMA,
    IMPORT_BATCH_DERIVATION_SCHEMA,
    DATA_CENTER_FOUNDATION_SCHEMA,
    DATA_CENTER_INGEST_OUTBOX_SCHEMA,
    CERTIFIED_IMPORT_AUTHORITY_SCHEMA,
)


def _fetchall(db: Any, query: str, params: tuple[object, ...] = ()) -> list[Any]:
    """Read rows from either ``Database`` or its transaction connection."""

    if hasattr(db, "fetchall"):
        return list(db.fetchall(query, params))
    return list(db.execute(query, params).fetchall())


def _row_name(row: Any) -> str:
    try:
        return str(row["name"])
    except (KeyError, TypeError, IndexError):
        return str(row[1] if len(row) > 1 else row[0])


def require_runtime_schema_contract(db: Any, contract: RuntimeSchemaContract) -> None:
    """Read-only verification used by every worker/request business path."""

    problems: list[str] = []
    for table_name, required_columns in contract.tables.items():
        rows = _fetchall(db, f'PRAGMA table_info("{table_name}")')
        actual_columns = {_row_name(row) for row in rows}
        if not actual_columns:
            problems.append(f"missing-table:{table_name}")
            continue
        missing_columns = sorted(set(required_columns) - actual_columns)
        if missing_columns:
            problems.append(f"missing-columns:{table_name}:{','.join(missing_columns)}")

    if contract.indexes:
        placeholders = ",".join("?" for _ in contract.indexes)
        rows = _fetchall(
            db,
            f"SELECT name FROM sqlite_master WHERE type='index' AND name IN ({placeholders})",
            tuple(contract.indexes),
        )
        actual_indexes = {
            str(row["name"]) if not isinstance(row, tuple) else str(row[0])
            for row in rows
        }
        missing_indexes = sorted(set(contract.indexes) - actual_indexes)
        if missing_indexes:
            problems.append(f"missing-indexes:{','.join(missing_indexes)}")

    if problems:
        raise RuntimeSchemaContractError(
            f"运行结构合同 {contract.name} 不完整；必须在启动初始化阶段修复："
            + ";".join(problems)
        )


def initialize_runtime_schema_contracts(db: Any) -> tuple[str, ...]:
    """The only declared bootstrap entry for these service-owned schemas."""

    # Lazy imports avoid a module cycle: services import the contract objects
    # above, while Database invokes this function only after its core tables
    # have been created.
    from app.services.import_batch_derivation_runner import (
        ensure_import_batch_derivation_runner_schema,
    )
    from app.services.data_center_ingest_outbox import (
        ensure_data_center_ingest_outbox_schema,
    )
    from app.services.data_center_schema import ensure_data_center_schema
    from app.services.certified_corpus_import import (
        ensure_certified_import_authority_schema,
    )
    from app.services.import_activation_attempts import (
        ensure_import_activation_attempt_schema,
    )
    from app.services.bot_members import ensure_bot_schema
    from app.services.document_activation_outbox import (
        ensure_document_activation_outbox_schema,
    )
    from app.services.fact_authority_schema import ensure_fact_authority_schema
    from app.services.module_dna import ensure_schema as ensure_module_dna_schema
    from app.services.source_lifecycle import ensure_schema as ensure_source_lifecycle_schema
    from app.services.source_registry_store import ensure_source_versioning_schema
    from app.services.team_sync_executor import ensure_team_sync_schema
    from app.services.vector_projection import ensure_vector_projection_schema
    from app.services.workspace_context_refresh import (
        ensure_workspace_context_refresh_schema,
    )

    ensure_team_sync_schema(db)
    ensure_source_lifecycle_schema(db)
    ensure_source_versioning_schema(db)
    ensure_import_activation_attempt_schema(db)
    ensure_document_activation_outbox_schema(db)
    ensure_fact_authority_schema(db)
    ensure_bot_schema(db)
    ensure_module_dna_schema(db.conn if hasattr(db, "conn") else db)
    ensure_workspace_context_refresh_schema(db)
    ensure_vector_projection_schema(db)
    ensure_import_batch_derivation_runner_schema(db)
    data_center_status = ensure_data_center_schema(db)
    if data_center_status.get("errors") or data_center_status.get("missingTables"):
        raise RuntimeSchemaContractError(
            "数据中心基础结构初始化失败："
            f"errors={data_center_status.get('errors', [])};"
            f"missing={data_center_status.get('missingTables', [])}"
        )
    ensure_data_center_ingest_outbox_schema(db)
    ensure_certified_import_authority_schema(db)
    assert_runtime_schema_contracts(db)
    return tuple(contract.name for contract in RUNTIME_SCHEMA_CONTRACTS)


def assert_runtime_schema_contracts(db: Any) -> None:
    for contract in RUNTIME_SCHEMA_CONTRACTS:
        require_runtime_schema_contract(db, contract)
