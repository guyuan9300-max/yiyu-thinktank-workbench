from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from app.db import Database
from app.services import data_center_broadcast as broadcast
from app.services import data_center_broadcast_jobs as jobs
from app.services import data_center_effect_receipts as effects
from app.services.narrative_collector import _collect_glossary_relations
from app.services.project_portrait_builder import collect_portrait_input_snapshot
from app.services.source_lifecycle import ensure_schema as ensure_source_lifecycle_schema


NOW = "2026-07-20T08:00:00+00:00"


class _PortraitAi:
    def __init__(
        self,
        title: str = "当前画像风险",
        hook: Callable[[], None] | None = None,
    ) -> None:
        self.title = title
        self.hook = hook
        self.calls = 0
        self.prompts: list[str] = []

    def get_health(self) -> SimpleNamespace:
        return SimpleNamespace(ready=True, detail="")

    def _qwen_generate(self, prompt: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        self.prompts.append(prompt)
        if self.hook is not None:
            self.hook()
        return {
            "relations": [
                {
                    "subject_term": "主项目",
                    "predicate": "当前风险是",
                    "object_term": "",
                    "confidence": "high",
                    "evidence": "冻结来源证据",
                }
            ],
            "risk_signals": [
                {
                    "signal_kind": "delivery",
                    "title": self.title,
                    "description": "画像只允许从冻结输入生成",
                    "severity": "medium",
                    "related_terms": ["主项目"],
                }
            ],
            "commitments": [],
        }


def _seed_database(path: Path) -> tuple[Database, jobs.BroadcastScope]:
    db = Database(path)
    ensure_source_lifecycle_schema(db)
    for sandbox_id, org_id, name in (
        ("sandbox-a", "org-a", "组织 A"),
        ("sandbox-b", "org-b", "组织 B"),
    ):
        db.execute(
            """
            INSERT INTO sandboxes(
                id, kind, name, status, organization_id, identity_state,
                created_at, updated_at
            ) VALUES (?, 'organization', ?, 'active', ?, 'verified', ?, ?)
            """,
            (sandbox_id, name, org_id, NOW, NOW),
        )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES('client-a', 'sandbox-a', '客户 A', '', '', '', '', '', ?, ?)
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO client_glossary(
            id, client_id, term, normalized_term, definition, aliases_json,
            category, created_at, updated_at
        ) VALUES('term-main', 'client-a', '主项目', '主项目', '', '[]', '项目', ?, ?)
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO task_lists(
            id, sandbox_id, organization_id, name, color, sort_order, is_default, scope
        ) VALUES('list-a', 'sandbox-a', 'org-a', '默认清单', '#5B7BFE', 0, 1, 'org')
        """
    )
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json,
            created_at, organization_id, visibility_scope, content_domain,
            lifecycle_status, is_searchable
        ) VALUES('doc-a', 'client-a', '权威资料', '/tmp/a.txt', 'txt', 'upload',
                 '', '[]', ?, 'org-a', 'project_public', 'work', 'active', 1)
        """,
        (NOW,),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name,
            kind, parse_status, imported_at, updated_at, lifecycle_status,
            is_searchable, organization_id, visibility_scope, content_domain
        ) VALUES('v2-a', 'client-a', 'doc-a', '/tmp/a.txt', '/tmp/a.txt', 'a.txt',
                 'txt', 'ready', ?, ?, 'active', 1, 'org-a', 'project_public', 'work')
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, source_owner, client_id,
            project_id, user_id, org_id, sandbox_id, cloud_instance_id,
            source_time, capture_time, visibility_scope, content_hash, version_id,
            prev_version_id, source_role, initial_confidence, raw_reference,
            status, created_at, updated_at
        ) VALUES(
            'source-a', 'workbench_file', 'workbench_upload', '', 'client-a', '', '',
            'org-a', 'sandbox-a', '', ?, ?, 'project_public', 'hash-a', 'version-a', NULL,
            'client_official', 0.95, 'v2-a', 'active', ?, ?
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
        ) VALUES('fact-a', 'client-a', '主项目', '当前状态', '有效事实', '有效事实',
                 0.95, '有效事实证据', 'active', ?, ?, 'source-a', 'verified', 'current')
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority,
            list_id, creator_id, owner_name, progress_status, ddl, source_type,
            tags_json, created_at, updated_at, client_id
        ) VALUES('task-a', 'sandbox-a', 'org-a', '主项目里程碑', '有效任务内容',
                 'todo', 'medium', 'list-a', 'user-a', '负责人', 'todo', '', 'manual',
                 '[]', ?, ?, 'client-a')
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, kind, status,
            primary_client_id, participant_ids_json, created_at, updated_at
        ) VALUES('event-a', 'sandbox-a', 'org-a', '有效事件线', 'custom', 'active',
                 'client-a', '[]', ?, ?)
        """,
        (NOW, NOW),
    )
    scope = jobs.resolve_scope(
        db,
        client_id="client-a",
        source_scope="portrait-exact-once-test",
        organization_id="org-a",
        sandbox_id="sandbox-a",
        project_id=None,
        input_version="input-v1",
    )
    return db, scope


def _claim(
    db: Database,
    scope: jobs.BroadcastScope,
    key: str,
    *,
    lease_seconds: int = 60,
) -> jobs.LeaseClaim:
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
    claim = jobs.claim_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:{key}",
        lease_seconds=lease_seconds,
    )
    assert claim is not None
    return claim


def _risk_rows(db: Database) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in db.fetchall(
            """
            SELECT id, title, created_at, updated_at
              FROM risk_signals
             WHERE client_id='client-a' AND source_type='ai_inferred'
             ORDER BY id
            """
        )
    ]


def test_applied_portrait_reuses_receipt_and_stable_ids_after_database_reopen(
    tmp_path: Path,
) -> None:
    path = tmp_path / "portrait-reopen.db"
    db, scope = _seed_database(path)
    claim = _claim(db, scope, "restart")
    first_ai = _PortraitAi("第一次持久画像")

    first = broadcast._execute_persisted_portrait(db, first_ai, scope, claim)
    first_rows = _risk_rows(db)
    assert first["status"] == "ok"
    assert first_ai.calls == 1
    assert len(first_rows) == 1
    db.conn.close()

    reopened = Database(path)
    second_ai = _PortraitAi("不应再次生成")
    second = broadcast._execute_persisted_portrait(reopened, second_ai, scope, claim)

    assert second == first
    assert second_ai.calls == 0
    assert _risk_rows(reopened) == first_rows
    assert effects.read_receipt(
        reopened, claim.job_id, "portrait.ai_projection.v2"
    ).status == "applied"
    reopened.conn.close()


def test_two_database_workers_commit_same_portrait_business_effect_only_once(
    tmp_path: Path,
) -> None:
    path = tmp_path / "portrait-two-workers.db"
    setup_db, scope = _seed_database(path)
    claim = _claim(setup_db, scope, "two-workers", lease_seconds=300)
    setup_db.execute(
        "CREATE TABLE portrait_insert_audit(risk_id TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    setup_db.execute(
        """
        CREATE TRIGGER audit_portrait_risk_insert
        AFTER INSERT ON risk_signals
        WHEN NEW.client_id='client-a' AND NEW.source_type='ai_inferred'
        BEGIN
            INSERT INTO portrait_insert_audit(risk_id, created_at)
            VALUES(NEW.id, NEW.created_at);
        END
        """
    )
    setup_db.conn.close()

    # Open and migrate both independent connections before either worker starts.
    # Otherwise a slow Database() schema pass can consume the generation barrier
    # timeout before the second worker has entered the exact-once code path.
    worker_dbs = {
        worker_name: Database(path) for worker_name in ("worker-a", "worker-b")
    }
    for worker_db in worker_dbs.values():
        worker_db.execute("PRAGMA busy_timeout=30000")
    start_barrier = threading.Barrier(3)
    generation_barrier = threading.Barrier(2, timeout=30)

    def run_worker(worker_name: str) -> tuple[dict[str, Any], int]:
        worker_db = worker_dbs[worker_name]
        ai = _PortraitAi("并发稳定画像", hook=generation_barrier.wait)
        try:
            start_barrier.wait()
            result = broadcast._execute_persisted_portrait(
                worker_db, ai, scope, claim
            )
            return result, ai.calls
        finally:
            worker_db.conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(run_worker, worker_name)
            for worker_name in ("worker-a", "worker-b")
        ]
        start_barrier.wait()
        outcomes = [future.result(timeout=45) for future in futures]

    verify_db = Database(path)
    results = [result for result, _calls in outcomes]
    # Both workers crossed the prepared snapshot boundary and generated from the
    # same frozen input.  Only the serialized winner may execute business DML.
    assert [calls for _result, calls in outcomes] == [1, 1]
    assert [result["status"] for result in results] == ["ok", "ok"]
    rows = _risk_rows(verify_db)
    audit = verify_db.fetchall("SELECT risk_id FROM portrait_insert_audit")
    assert len(rows) == 1
    assert [str(row["risk_id"]) for row in audit] == [str(rows[0]["id"])]
    verify_db.conn.close()


def test_portrait_business_tables_and_receipt_roll_back_together(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, scope = _seed_database(tmp_path / "portrait-rollback.db")
    claim = _claim(db, scope, "rollback")
    original_mark = effects.mark_applied_in_transaction

    def fail_before_commit(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("crash before portrait commit")

    monkeypatch.setattr(effects, "mark_applied_in_transaction", fail_before_commit)
    with pytest.raises(RuntimeError, match="crash before portrait commit"):
        broadcast._execute_persisted_portrait(db, _PortraitAi(), scope, claim)

    assert _risk_rows(db) == []
    assert effects.read_receipt(
        db, claim.job_id, "portrait.ai_projection.v2"
    ).status == "prepared"
    assert db.fetchone(
        """
        SELECT 1 FROM derived_projection_source_dependencies
         WHERE projection_type='client_project_portrait' AND projection_id='client-a'
        """
    ) is None

    monkeypatch.setattr(effects, "mark_applied_in_transaction", original_mark)
    replay_ai = _PortraitAi("不应重新调用模型")
    result = broadcast._execute_persisted_portrait(db, replay_ai, scope, claim)
    assert result["status"] == "ok"
    assert replay_ai.calls == 0
    assert len(_risk_rows(db)) == 1
    db.conn.close()


def test_source_revoked_after_generation_rejects_portrait_apply(tmp_path: Path) -> None:
    db, scope = _seed_database(tmp_path / "portrait-revoke.db")
    claim = _claim(db, scope, "revoke")

    def revoke_used_source() -> None:
        db.execute(
            """
            UPDATE source_registry
               SET status='revoked', lifecycle_version=lifecycle_version+1
             WHERE source_id='source-a'
            """
        )

    with pytest.raises(ValueError, match="projection input manifest changed"):
        broadcast._execute_persisted_portrait(
            db, _PortraitAi(hook=revoke_used_source), scope, claim
        )

    assert _risk_rows(db) == []
    assert effects.read_receipt(
        db, claim.job_id, "portrait.ai_projection.v2"
    ).status == "prepared"
    db.conn.close()


def test_applied_portrait_replay_fails_closed_after_consumed_source_is_revoked(
    tmp_path: Path,
) -> None:
    db, scope = _seed_database(tmp_path / "portrait-applied-revoke.db")
    claim = _claim(db, scope, "applied-revoke")
    first_ai = _PortraitAi()
    first = broadcast._execute_persisted_portrait(db, first_ai, scope, claim)
    assert first["status"] == "ok"
    assert first_ai.calls == 1
    db.execute(
        """
        UPDATE source_registry
           SET status='revoked', lifecycle_version=lifecycle_version+1
         WHERE source_id='source-a'
        """
    )

    replay_ai = _PortraitAi("撤销后不得重新生成")
    with pytest.raises(ValueError, match="projection input manifest changed"):
        broadcast._execute_persisted_portrait(db, replay_ai, scope, claim)

    assert replay_ai.calls == 0
    receipt = effects.read_receipt(db, claim.job_id, "portrait.ai_projection.v2")
    assert receipt is not None and receipt.status == "applied"
    db.conn.close()


def test_applied_portrait_replay_fails_closed_after_entity_version_drift(
    tmp_path: Path,
) -> None:
    db, scope = _seed_database(tmp_path / "portrait-applied-entity-drift.db")
    claim = _claim(db, scope, "applied-entity-drift")
    first = broadcast._execute_persisted_portrait(db, _PortraitAi(), scope, claim)
    assert first["status"] == "ok"
    db.execute(
        "UPDATE clients SET updated_at='2026-07-20T09:00:00+00:00' WHERE id='client-a'"
    )

    replay_ai = _PortraitAi("实体变化后不得重新生成")
    with pytest.raises(ValueError, match="projection input manifest changed"):
        broadcast._execute_persisted_portrait(db, replay_ai, scope, claim)

    assert replay_ai.calls == 0
    receipt = effects.read_receipt(db, claim.job_id, "portrait.ai_projection.v2")
    assert receipt is not None and receipt.status == "applied"
    db.conn.close()


def test_portrait_public_read_recomputes_generic_manifest_dependency(
    tmp_path: Path,
) -> None:
    from app.services.derived_projection_access import (
        CLIENT_PROJECT_PORTRAIT,
        PROJECTION_INPUT_MANIFEST,
        authorize_derived_projection,
        client_project_portrait_projection_id,
    )
    from app.services.project_portrait_builder import (
        current_portrait_input_manifest_versions,
    )

    db, scope = _seed_database(tmp_path / "portrait-read-manifest.db")
    claim = _claim(db, scope, "read-manifest")
    result = broadcast._execute_persisted_portrait(db, _PortraitAi(), scope, claim)
    assert result["status"] == "ok"

    resolver = {
        PROJECTION_INPUT_MANIFEST: lambda identifiers: (
            current_portrait_input_manifest_versions(
                db,
                client_id="client-a",
                dependency_ids=identifiers,
            )
        )
    }
    projection_id = client_project_portrait_projection_id("client-a")
    current = authorize_derived_projection(
        db,
        projection_type=CLIENT_PROJECT_PORTRAIT,
        projection_id=projection_id,
        client_id="client-a",
        entity_version_resolvers=resolver,
    )
    assert current.allowed is True
    db.execute(
        "UPDATE atomic_facts SET value_text='已变化' WHERE id='fact-a'"
    )
    drifted = authorize_derived_projection(
        db,
        projection_type=CLIENT_PROJECT_PORTRAIT,
        projection_id=projection_id,
        client_id="client-a",
        entity_version_resolvers=resolver,
    )
    assert drifted.allowed is False
    assert drifted.reason == "projection_input_manifest_changed"
    db.conn.close()


def test_revoking_unread_source_does_not_invalidate_frozen_portrait(tmp_path: Path) -> None:
    db, scope = _seed_database(tmp_path / "portrait-non-trigger.db")
    db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, client_id, org_id, sandbox_id,
            capture_time, content_hash, version_id, raw_reference, status,
            created_at, updated_at
        ) VALUES('source-unused', 'manual', 'test', 'client-a', 'org-a', 'sandbox-a',
                 ?, 'unused-hash', 'unused-v1', '', 'active', ?, ?)
        """,
        (NOW, NOW, NOW),
    )
    claim = _claim(db, scope, "non-trigger")

    def revoke_unused_source() -> None:
        db.execute(
            """
            UPDATE source_registry
               SET status='revoked', lifecycle_version=lifecycle_version+1
             WHERE source_id='source-unused'
            """
        )

    result = broadcast._execute_persisted_portrait(
        db, _PortraitAi(hook=revoke_unused_source), scope, claim
    )
    assert result["status"] == "ok"
    assert len(_risk_rows(db)) == 1
    db.conn.close()


def test_verified_portrait_relation_fails_closed_after_its_source_is_revoked(
    tmp_path: Path,
) -> None:
    db, scope = _seed_database(tmp_path / "portrait-read-gate.db")
    claim = _claim(db, scope, "read-gate")
    result = broadcast._execute_persisted_portrait(db, _PortraitAi(), scope, claim)
    assert result["status"] == "ok"
    db.execute(
        """
        UPDATE glossary_relations SET status='verified'
         WHERE client_id='client-a' AND source='ai_inferred'
        """
    )
    assert [item.predicate for item in _collect_glossary_relations(db, "client-a")] == [
        "当前风险是"
    ]

    db.execute(
        """
        UPDATE source_registry
           SET status='revoked', lifecycle_version=lifecycle_version+1
         WHERE source_id='source-a'
        """
    )
    assert _collect_glossary_relations(db, "client-a") == []
    db.conn.close()


def test_older_portrait_job_arriving_late_cannot_overwrite_newer_generation(
    tmp_path: Path,
) -> None:
    db, scope = _seed_database(tmp_path / "portrait-generation-cas.db")
    old_claim = _claim(db, scope, "old-generation")
    new_claim = _claim(db, scope, "new-generation")
    db.execute(
        "UPDATE knowledge_jobs SET created_at='2026-07-20T08:00:00+00:00' WHERE id=?",
        (old_claim.job_id,),
    )
    db.execute(
        "UPDATE knowledge_jobs SET created_at='2026-07-20T09:00:00+00:00' WHERE id=?",
        (new_claim.job_id,),
    )

    newer = broadcast._execute_persisted_portrait(
        db, _PortraitAi("新一代画像"), scope, new_claim
    )
    older = broadcast._execute_persisted_portrait(
        db, _PortraitAi("迟到旧画像"), scope, old_claim
    )

    assert newer["status"] == "ok"
    assert older == {
        "status": "superseded",
        "superseded_by_job_id": new_claim.job_id,
        "relations": 0,
        "risk_signals": 0,
        "commitments": 0,
    }
    assert [row["title"] for row in _risk_rows(db)] == ["新一代画像"]
    db.conn.close()


def test_portrait_snapshot_filters_fact_task_and_event_by_org_and_sandbox(
    tmp_path: Path,
) -> None:
    db, scope = _seed_database(tmp_path / "portrait-scope.db")
    db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, client_id, org_id, sandbox_id,
            capture_time, content_hash, version_id, raw_reference, status,
            created_at, updated_at
        ) VALUES('source-foreign', 'manual', 'test', 'client-a', 'org-b', 'sandbox-b',
                 ?, 'foreign-hash', 'foreign-v1', '', 'active', ?, ?)
        """,
        (NOW, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, evidence_text, status, created_at, updated_at,
            source_registry_id, verification_status, validity_status
        ) VALUES('fact-foreign', 'client-a', '越界事实', '状态', '越界事实内容',
                 '越界事实内容', 0.99, '', 'active', ?, ?, 'source-foreign',
                 'verified', 'current')
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority,
            list_id, creator_id, owner_name, progress_status, ddl, source_type,
            tags_json, created_at, updated_at, client_id
        ) VALUES('task-foreign', 'sandbox-b', 'org-b', '越界任务', '越界任务内容',
                 'todo', 'medium', 'list-a', 'user-b', '外部负责人', 'todo', '', 'manual',
                 '[]', ?, ?, 'client-a')
        """,
        (NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, kind, status,
            primary_client_id, participant_ids_json, created_at, updated_at
        ) VALUES('event-foreign', 'sandbox-b', 'org-b', '越界事件线', 'custom',
                 'active', 'client-a', '[]', ?, ?)
        """,
        (NOW, NOW),
    )

    snapshot = collect_portrait_input_snapshot(db, "client-a", scope)
    serialized = json.dumps(snapshot, ensure_ascii=False)
    assert "有效事实" in serialized
    assert "有效任务内容" not in serialized
    assert "有效事件线" in serialized
    assert "越界事实" not in serialized
    assert "越界任务" not in serialized
    assert "越界事件线" not in serialized
    db.conn.close()


def test_expired_lease_during_model_generation_cannot_prepare_or_apply(
    tmp_path: Path,
) -> None:
    db, scope = _seed_database(tmp_path / "portrait-expired-lease.db")
    claim = _claim(db, scope, "expired-lease")

    def expire_lease() -> None:
        row = db.fetchone("SELECT payload_json FROM knowledge_jobs WHERE id=?", (claim.job_id,))
        payload = json.loads(str(row["payload_json"]))
        payload["transport"]["leaseExpiresAt"] = "2026-01-01T00:00:00+00:00"
        db.execute(
            "UPDATE knowledge_jobs SET payload_json=? WHERE id=?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), claim.job_id),
        )

    with pytest.raises(effects.EffectReceiptAuthorityError, match="expired"):
        broadcast._execute_persisted_portrait(
            db, _PortraitAi(hook=expire_lease), scope, claim
        )
    assert _risk_rows(db) == []
    assert effects.read_receipt(
        db, claim.job_id, "portrait.ai_projection.v2"
    ) is None
    db.conn.close()
