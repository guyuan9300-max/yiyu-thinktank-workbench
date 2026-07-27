from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any, Callable

import pytest

from app.services import data_center_broadcast as broadcast
from app.services import data_center_broadcast_jobs as jobs
from app.services import data_center_effect_receipts as effects
from app.services import project_portrait_builder as portrait_builder
from tests.test_data_center_broadcast_reliable_jobs import _seed as _seed_job_db
from tests.test_project_portrait_durable_exact_once import (
    NOW,
    _PortraitAi,
    _claim,
    _risk_rows,
    _seed_database,
)


_AUTHORITY_ERRORS = (
    ValueError,
    PermissionError,
    effects.EffectReceiptAuthorityError,
)


def _seed_public_database(path: Path) -> tuple[Any, jobs.BroadcastScope]:
    """Seed the organization portrait with one explicitly public authority source."""

    db, scope = _seed_database(path)
    db.execute(
        "UPDATE source_registry SET visibility_scope='project_public' WHERE source_id='source-a'"
    )
    return db, scope


def _pause_after_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    db: Any,
    scope: jobs.BroadcastScope,
    claim: jobs.LeaseClaim,
) -> None:
    """Persist only the frozen snapshot receipt, before any model invocation."""

    original = portrait_builder.generate_prepared_portrait

    def pause(_ai: Any, _snapshot: Any) -> dict[str, Any]:
        raise RuntimeError("opposition pause after snapshot")

    monkeypatch.setattr(portrait_builder, "generate_prepared_portrait", pause)
    with pytest.raises(RuntimeError, match="opposition pause after snapshot"):
        broadcast._execute_persisted_portrait(db, _PortraitAi(), scope, claim)
    monkeypatch.setattr(portrait_builder, "generate_prepared_portrait", original)

    snapshot = effects.read_receipt(db, claim.job_id, "portrait.input_snapshot.v2")
    projection = effects.read_receipt(db, claim.job_id, "portrait.ai_projection.v2")
    assert snapshot is not None and snapshot.status == "prepared"
    assert projection is None


def test_snapshot_replay_rechecks_revoked_source_before_model_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, scope = _seed_public_database(tmp_path / "revoked-before-model.db")
    claim = _claim(db, scope, "revoked-before-model")
    _pause_after_snapshot(monkeypatch, db, scope, claim)
    db.execute(
        """
        UPDATE source_registry
           SET status='revoked', lifecycle_version=lifecycle_version+1
         WHERE source_id='source-a'
        """
    )

    replay_ai = _PortraitAi("撤销后的资料不得再次发送给模型")
    try:
        broadcast._execute_persisted_portrait(db, replay_ai, scope, claim)
    except _AUTHORITY_ERRORS:
        pass

    assert replay_ai.calls == 0
    assert _risk_rows(db) == []
    assert effects.read_receipt(
        db, claim.job_id, "portrait.ai_projection.v2"
    ) is None
    db.conn.close()


def test_snapshot_replay_rechecks_disabled_workspace_before_model_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, scope = _seed_public_database(tmp_path / "disabled-workspace-before-model.db")
    claim = _claim(db, scope, "disabled-workspace-before-model")
    _pause_after_snapshot(monkeypatch, db, scope, claim)
    # ``archived`` is the schema's supported disabled state.
    db.execute("UPDATE sandboxes SET status='archived' WHERE id='sandbox-a'")

    replay_ai = _PortraitAi("失效工作空间不得再次调用模型")
    try:
        broadcast._execute_persisted_portrait(db, replay_ai, scope, claim)
    except _AUTHORITY_ERRORS:
        pass

    assert replay_ai.calls == 0
    assert _risk_rows(db) == []
    db.conn.close()


def _add_eligible_fact(db: Any) -> None:
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, evidence_text, status, created_at, updated_at,
            source_registry_id, verification_status, validity_status
        ) VALUES('fact-new', 'client-a', '主项目', '新增状态', '新增事实', '新增事实',
                 0.99, '新增事实证据', 'active', ?, ?, 'source-a', 'verified', 'current')
        """,
        (NOW, "2026-07-20T09:00:00+00:00"),
    )


def _register_portrait_job(
    db: Any,
    scope: jobs.BroadcastScope,
    key: str,
) -> str:
    root_id, idempotency_key = jobs.operation_identity(
        scope,
        job_id=None,
        idempotency_key=key,
    )
    job_id = jobs.branch_job_id(root_id, "portrait")
    db.run_in_transaction(
        lambda conn: jobs.ensure_job(
            conn,
            job_id=job_id,
            root_job_id=root_id,
            idempotency_key=idempotency_key,
            branch="portrait",
            scope=scope,
            checkpoint={},
        ),
        mode="IMMEDIATE",
    )
    return job_id


def _add_eligible_task(db: Any) -> None:
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority,
            list_id, creator_id, owner_name, progress_status, ddl, source_type,
            tags_json, created_at, updated_at, client_id
        ) VALUES('task-new', 'sandbox-a', 'org-a', '新增关键任务', '新增任务内容',
                 'todo', 'medium', 'list-a', 'user-a', '负责人', 'todo', '', 'manual',
                 '[]', ?, '2026-07-20T09:00:00+00:00', 'client-a')
        """,
        (NOW,),
    )


def _add_eligible_event(db: Any) -> None:
    db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, kind, status,
            primary_client_id, participant_ids_json, created_at, updated_at
        ) VALUES('event-new', 'sandbox-a', 'org-a', '新增事件线', 'custom', 'active',
                 'client-a', '[]', ?, '2026-07-20T09:00:00+00:00')
        """,
        (NOW,),
    )


def _add_eligible_source_and_fact(db: Any) -> None:
    db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, source_owner, client_id,
            project_id, user_id, org_id, sandbox_id, cloud_instance_id,
            source_time, capture_time, visibility_scope, content_hash, version_id,
            prev_version_id, source_role, initial_confidence, raw_reference,
            status, created_at, updated_at
        ) VALUES(
            'source-new', 'manual', 'opposition', '', 'client-a', '', '',
            'org-a', 'sandbox-a', '', ?, ?, 'project_public', 'hash-new', 'version-new', NULL,
            'client_official', 0.95, '', 'active', ?, ?
        )
        """,
        (NOW, NOW, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, evidence_text, status, created_at, updated_at,
            source_registry_id, verification_status, validity_status
        ) VALUES('fact-new-source', 'client-a', '主项目', '新增来源状态',
                 '新增来源事实', '新增来源事实', 0.99, '新增来源证据', 'active',
                 ?, '2026-07-20T09:00:00+00:00', 'source-new', 'verified', 'current')
        """,
        (NOW,),
    )


def _add_private_source_and_fact(db: Any) -> None:
    db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, source_owner, client_id,
            project_id, user_id, org_id, sandbox_id, cloud_instance_id,
            source_time, capture_time, visibility_scope, content_hash, version_id,
            prev_version_id, source_role, initial_confidence, raw_reference,
            status, created_at, updated_at
        ) VALUES(
            'source-private', 'manual', 'opposition', '', 'client-a', '', 'user-a',
            'org-a', 'sandbox-a', '', ?, ?, 'client', 'hash-private', 'version-private',
            NULL, 'client_official', 0.95, '', 'active', ?, ?
        )
        """,
        (NOW, NOW, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, evidence_text, status, created_at, updated_at,
            source_registry_id, verification_status, validity_status
        ) VALUES('fact-private', 'client-a', '主项目', 'A 私有状态',
                 'A 私有事实', 'A 私有事实', 0.99, 'A 私有证据', 'active',
                 ?, '2026-07-20T09:00:00+00:00', 'source-private', 'verified', 'current')
        """,
        (NOW,),
    )


@pytest.mark.parametrize(
    "add_input",
    [_add_eligible_fact, _add_eligible_event, _add_eligible_source_and_fact],
    ids=["fact", "event", "source-and-fact"],
)
def test_snapshot_replay_rejects_new_eligible_input_before_model_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    add_input: Callable[[Any], None],
) -> None:
    db, scope = _seed_public_database(tmp_path / f"new-{add_input.__name__}.db")
    claim = _claim(db, scope, f"new-{add_input.__name__}")
    _pause_after_snapshot(monkeypatch, db, scope, claim)
    frozen = effects.read_receipt(db, claim.job_id, "portrait.input_snapshot.v2")
    assert frozen is not None

    add_input(db)
    current_snapshot = portrait_builder.collect_portrait_input_snapshot(
        db, "client-a", scope
    )
    assert (
        portrait_builder.portrait_input_fingerprint(current_snapshot)
        != frozen.input_fingerprint
    ), "the injected row must really change the portrait model input"

    replay_ai = _PortraitAi("旧快照不得覆盖新增输入")
    try:
        broadcast._execute_persisted_portrait(db, replay_ai, scope, claim)
    except _AUTHORITY_ERRORS:
        pass

    assert replay_ai.calls == 0
    assert _risk_rows(db) == []
    db.conn.close()


def test_empty_public_input_set_rejects_first_public_fact_before_model_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, scope = _seed_public_database(tmp_path / "empty-to-first-public.db")
    db.execute("DELETE FROM atomic_facts")
    db.execute("DELETE FROM event_lines")
    empty = portrait_builder.collect_portrait_input_snapshot(db, "client-a", scope)
    assert empty["atomic_facts"] == []
    assert empty["event_lines"] == []

    claim = _claim(db, scope, "empty-to-first-public")
    _pause_after_snapshot(monkeypatch, db, scope, claim)
    _add_eligible_fact(db)

    replay_ai = _PortraitAi("空集合后的第一条公开事实必须先使旧快照失效")
    with pytest.raises(ValueError, match="projection input manifest changed"):
        broadcast._execute_persisted_portrait(db, replay_ai, scope, claim)

    assert replay_ai.calls == 0
    assert _risk_rows(db) == []
    db.conn.close()


def test_top100_displacement_rejects_frozen_snapshot_before_model_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, scope = _seed_public_database(tmp_path / "top100-displacement.db")
    for index in range(99):
        fact_id = f"fact-boundary-{index:03d}"
        db.execute(
            """
            INSERT INTO atomic_facts(
                id, client_id, subject_text, attribute, value_text, value_normalized,
                confidence, evidence_text, status, created_at, updated_at,
                source_registry_id, verification_status, validity_status
            ) VALUES(?, 'client-a', '主项目', ?, ?, ?, 0.90, ?, 'active', ?, ?,
                     'source-a', 'verified', 'current')
            """,
            (
                fact_id,
                f"边界属性{index}",
                f"边界事实{index}",
                f"边界事实{index}",
                f"边界证据{index}",
                NOW,
                NOW,
            ),
        )
    baseline = portrait_builder.collect_portrait_input_snapshot(db, "client-a", scope)
    assert len(baseline["atomic_facts"]) == 100

    claim = _claim(db, scope, "top100-displacement")
    _pause_after_snapshot(monkeypatch, db, scope, claim)
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, evidence_text, status, created_at, updated_at,
            source_registry_id, verification_status, validity_status
        ) VALUES('fact-new-top', 'client-a', '主项目', '最高优先事实',
                 '挤入前一百', '挤入前一百', 0.999, '最高优先证据', 'active',
                 ?, '2026-07-20T10:00:00+00:00', 'source-a', 'verified', 'current')
        """,
        (NOW,),
    )
    current = portrait_builder.collect_portrait_input_snapshot(db, "client-a", scope)
    current_ids = {str(item.get("id") or "") for item in current["atomic_facts"]}
    assert len(current_ids) == 100
    assert "fact-new-top" in current_ids
    assert "fact-boundary-098" not in current_ids

    replay_ai = _PortraitAi("前一百边界变化必须先使旧快照失效")
    with pytest.raises(ValueError, match="projection input manifest changed"):
        broadcast._execute_persisted_portrait(db, replay_ai, scope, claim)

    assert replay_ai.calls == 0
    assert _risk_rows(db) == []
    db.conn.close()


def test_input_change_during_generation_never_commits_business_or_task_effect(
    tmp_path: Path,
) -> None:
    db, scope = _seed_public_database(tmp_path / "change-during-generation.db")
    job_id = _register_portrait_job(db, scope, "change-during-generation")
    task_before = dict(db.fetchone("SELECT * FROM tasks WHERE id='task-a'"))
    ai = _PortraitAi(
        "生成期间已过期的画像不得落库",
        hook=lambda: _add_eligible_fact(db),
    )

    with pytest.raises(ValueError, match="projection input manifest changed"):
        broadcast._run_persisted_branch(
            db,
            scope,
            job_id,
            f"pid:{os.getpid()}:change-during-generation",
            None,
            "portrait",
            lambda: None,
            (db, ai, scope.client_id, scope.source_scope),
        )

    assert ai.calls == 1
    assert _risk_rows(db) == []
    assert db.fetchone(
        "SELECT 1 FROM glossary_relations WHERE client_id='client-a' AND source='ai_inferred'"
    ) is None
    assert db.fetchone(
        "SELECT 1 FROM commitments WHERE client_id='client-a' AND source_type='ai_inferred'"
    ) is None
    assert dict(db.fetchone("SELECT * FROM tasks WHERE id='task-a'")) == task_before
    job = db.fetchone(
        "SELECT status, processed_items FROM knowledge_jobs WHERE id=?",
        (job_id,),
    )
    assert str(job["status"] or "") == "failed"
    assert int(job["processed_items"] or 0) == 0
    projection = effects.read_receipt(db, job_id, "portrait.ai_projection.v2")
    assert projection is not None and projection.status == "prepared"
    db.conn.close()


def test_participant_task_addition_does_not_change_global_portrait_manifest(
    tmp_path: Path,
) -> None:
    db, scope = _seed_public_database(tmp_path / "participant-task-addition.db")
    before = portrait_builder.collect_portrait_input_snapshot(db, "client-a", scope)

    _add_eligible_task(db)
    after = portrait_builder.collect_portrait_input_snapshot(db, "client-a", scope)
    selected_task_ids = {str(item.get("id") or "") for item in after["tasks"]}

    assert "task-new" not in selected_task_ids
    assert portrait_builder.portrait_input_fingerprint(after) == (
        portrait_builder.portrait_input_fingerprint(before)
    )
    db.conn.close()


def test_private_source_and_fact_do_not_enter_global_portrait_manifest(
    tmp_path: Path,
) -> None:
    db, scope = _seed_public_database(tmp_path / "private-source-addition.db")
    before = portrait_builder.collect_portrait_input_snapshot(db, "client-a", scope)

    _add_private_source_and_fact(db)
    after = portrait_builder.collect_portrait_input_snapshot(db, "client-a", scope)
    selected_fact_ids = {str(item.get("id") or "") for item in after["atomic_facts"]}

    assert "fact-private" not in selected_fact_ids
    assert portrait_builder.portrait_input_fingerprint(after) == (
        portrait_builder.portrait_input_fingerprint(before)
    )
    db.conn.close()


def test_checkpoint_phase_must_not_hide_nested_identity() -> None:
    with pytest.raises(jobs.InvalidBroadcastJob):
        jobs.checkpoint_identity_hash(
            {"phase": {"sourceRegistryId": "source-a", "inputIdentity": "secret-a"}}
        )


def test_checkpoint_array_order_is_immutable_identity(tmp_path: Path) -> None:
    from app.db import Database

    db = Database(tmp_path / "array-order.db")
    scope = _seed_job_db(db)
    root, key = jobs.operation_identity(scope, job_id=None, idempotency_key="array-order")
    job_id = jobs.branch_job_id(root, "thoughts")
    original = {"phase": "registered", "sourceRegistryIds": ["source-a", "source-b"]}
    db.run_in_transaction(
        lambda conn: jobs.ensure_job(
            conn,
            job_id=job_id,
            root_job_id=root,
            idempotency_key=key,
            branch="thoughts",
            scope=scope,
            checkpoint=original,
        ),
        mode="IMMEDIATE",
    )

    with pytest.raises(jobs.InvalidBroadcastJob):
        db.run_in_transaction(
            lambda conn: jobs.ensure_job(
                conn,
                job_id=job_id,
                root_job_id=root,
                idempotency_key=key,
                branch="thoughts",
                scope=scope,
                checkpoint={
                    "phase": "retry",
                    "sourceRegistryIds": ["source-b", "source-a"],
                },
            ),
            mode="IMMEDIATE",
        )
    db.conn.close()


@pytest.mark.parametrize("number", [math.nan, math.inf, -math.inf])
def test_checkpoint_registration_rejects_non_finite_numbers(number: float) -> None:
    with pytest.raises(jobs.InvalidBroadcastJob):
        jobs.checkpoint_identity_hash({"phase": "registered", "score": number})


def test_recovery_rejects_malformed_old_checkpoint_shape(tmp_path: Path) -> None:
    from app.db import Database

    db = Database(tmp_path / "malformed-old-checkpoint.db")
    scope = _seed_job_db(db)
    root, key = jobs.operation_identity(
        scope, job_id=None, idempotency_key="malformed-old-checkpoint"
    )
    job_id = jobs.branch_job_id(root, "thoughts")
    db.run_in_transaction(
        lambda conn: jobs.ensure_job(
            conn,
            job_id=job_id,
            root_job_id=root,
            idempotency_key=key,
            branch="thoughts",
            scope=scope,
            checkpoint={"phase": "registered"},
        ),
        mode="IMMEDIATE",
    )
    row = db.fetchone("SELECT payload_json FROM knowledge_jobs WHERE id=?", (job_id,))
    payload = json.loads(str(row["payload_json"]))
    payload["transport"]["checkpoint"] = ["legacy", "bad-shape"]
    db.execute(
        "UPDATE knowledge_jobs SET payload_json=? WHERE id=?",
        (json.dumps(payload), job_id),
    )

    scan = jobs.scan_recoverable_jobs(db)
    assert scan.candidates == ()
    assert [item[0] for item in scan.invalid] == [job_id]
    db.conn.close()


def test_participant_scoped_task_must_not_enter_viewer_agnostic_global_portrait(
    tmp_path: Path,
) -> None:
    """A-only task content cannot safely feed a client-global projection."""

    db, scope = _seed_public_database(tmp_path / "participant-scope-leak.db")
    db.execute(
        """
        UPDATE tasks
           SET creator_id='user-a', owner_id='user-a', scope_mode='COLLAB_SHARED'
         WHERE id='task-a'
        """
    )
    db.execute(
        """
        INSERT INTO task_collaborators(
            task_id, organization_id, user_id, full_name, is_owner,
            inbox_status, created_at, updated_at
        ) VALUES('task-a', 'org-a', 'user-a', '用户 A', 1, 'accepted', ?, ?)
        """,
        (NOW, NOW),
    )
    assert db.fetchone(
        "SELECT 1 FROM task_collaborators WHERE task_id='task-a' AND user_id='user-b'"
    ) is None

    snapshot = portrait_builder.collect_portrait_input_snapshot(db, "client-a", scope)
    selected_task_ids = {str(item.get("id") or "") for item in snapshot["tasks"]}

    assert "task-a" not in selected_task_ids
    db.conn.close()


def test_recovery_rejects_noncanonical_checkpoint_numbers(tmp_path: Path) -> None:
    from app.db import Database

    db = Database(tmp_path / "noncanonical-recovery.db")
    scope = _seed_job_db(db)
    root, key = jobs.operation_identity(
        scope, job_id=None, idempotency_key="noncanonical-recovery"
    )
    job_id = jobs.branch_job_id(root, "thoughts")
    db.run_in_transaction(
        lambda conn: jobs.ensure_job(
            conn,
            job_id=job_id,
            root_job_id=root,
            idempotency_key=key,
            branch="thoughts",
            scope=scope,
            checkpoint={"phase": "registered", "score": 1.0},
        ),
        mode="IMMEDIATE",
    )
    row = db.fetchone("SELECT payload_json FROM knowledge_jobs WHERE id=?", (job_id,))
    payload = json.loads(str(row["payload_json"]))
    payload["transport"]["checkpoint"]["score"] = math.nan
    db.execute(
        "UPDATE knowledge_jobs SET payload_json=? WHERE id=?",
        (json.dumps(payload, allow_nan=True), job_id),
    )

    scan = jobs.scan_recoverable_jobs(db)
    assert scan.candidates == ()
    assert [item[0] for item in scan.invalid] == [job_id]
    db.conn.close()


def test_corrupted_cross_scope_generic_job_has_zero_business_side_effect(
    tmp_path: Path,
) -> None:
    from app.db import Database

    db = Database(tmp_path / "cross-scope-generic.db")
    scope = _seed_job_db(db)
    root, key = jobs.operation_identity(
        scope, job_id=None, idempotency_key="cross-scope-generic"
    )
    job_id = jobs.branch_job_id(root, "thoughts")
    db.run_in_transaction(
        lambda conn: jobs.ensure_job(
            conn,
            job_id=job_id,
            root_job_id=root,
            idempotency_key=key,
            branch="thoughts",
            scope=scope,
            checkpoint={"phase": "registered"},
        ),
        mode="IMMEDIATE",
    )
    now = "2026-07-20T00:00:00+00:00"
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, identity_state, created_at, updated_at
        ) VALUES ('sandbox-foreign', 'organization', 'Foreign', 'active', 'org-foreign',
                  'verified', ?, ?)
        """,
        (now, now),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES ('client-foreign', 'sandbox-foreign', 'Foreign', '', '', '', '', '', ?, ?)
        """,
        (now, now),
    )
    db.execute(
        """
        UPDATE knowledge_jobs
           SET client_id='client-foreign', sandbox_id='sandbox-foreign',
               job_type='data_center_broadcast_verify_v1'
         WHERE id=?
        """,
        (job_id,),
    )
    side_effects: list[str] = []

    try:
        broadcast._run_persisted_branch(
            db,
            scope,
            job_id,
            f"pid:{os.getpid()}:opposition",
            None,
            "thoughts",
            lambda: side_effects.append("called"),
            (),
        )
    except (jobs.InvalidBroadcastJob, PermissionError, RuntimeError):
        pass

    assert side_effects == []
    row = db.fetchone("SELECT processed_items FROM knowledge_jobs WHERE id=?", (job_id,))
    assert int(row["processed_items"] or 0) == 0
    db.conn.close()
