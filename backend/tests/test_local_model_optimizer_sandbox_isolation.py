from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from app.db import Database
from app.services.local_model_optimizer import (
    TASK_TYPE_DOCUMENT_CARD,
    enqueue_local_model_optimization_tasks,
    get_local_model_optimization_settings,
    get_local_model_optimization_stats,
    requeue_interrupted_local_model_tasks,
    retry_failed_local_model_optimization_tasks,
    run_due_local_model_tasks,
    save_local_model_optimization_settings,
)
from app.services.local_inference_governor import MachineHealth
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID


NOW = "2026-07-24T14:30:00"
ORG_SANDBOX_ID = "sbx_org_deep_read_test"


def _seed_org_sandbox(db: Database) -> None:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, identity_state,
            created_at, updated_at
        ) VALUES(?, 'organization', '深读隔离组织', 'active', 'org_deep_read',
                 'verified', ?, ?)
        """,
        (ORG_SANDBOX_ID, NOW, NOW),
    )


def _seed_client_and_knowledge_document(
    db: Database,
    *,
    sandbox_id: str,
    client_id: str,
    knowledge_document_id: str,
) -> None:
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, ?, '', '', 'other', '', 'contacted', ?, ?)
        """,
        (client_id, sandbox_id, client_id, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json,
            created_at
        ) VALUES(?, ?, ?, ?, 'txt', 'synthetic_test', '', '[]', ?)
        """,
        (
            f"doc_{client_id}",
            client_id,
            f"{client_id} 合成资料",
            f"/tmp/{client_id}.txt",
            NOW,
        ),
    )
    db.execute(
        """
        INSERT INTO knowledge_documents(
            id, client_id, document_id, doc_uid, original_path, kind,
            primary_category, secondary_category, binary_hash,
            normalized_hash, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, 'txt', '合成测试', '隔离测试', ?, ?, ?, ?)
        """,
        (
            knowledge_document_id,
            client_id,
            f"doc_{client_id}",
            f"uid_{client_id}",
            f"/tmp/{client_id}.txt",
            f"binary_{client_id}",
            f"normalized_{client_id}",
            NOW,
            NOW,
        ),
    )


def test_settings_enqueue_retry_and_stats_are_sandbox_scoped(tmp_path: Path) -> None:
    db = Database(tmp_path / "deep-read-sandbox.db")
    _seed_org_sandbox(db)
    _seed_client_and_knowledge_document(
        db,
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        client_id="client_local_deep_read",
        knowledge_document_id="kd_local_deep_read",
    )
    _seed_client_and_knowledge_document(
        db,
        sandbox_id=ORG_SANDBOX_ID,
        client_id="client_org_deep_read",
        knowledge_document_id="kd_org_deep_read",
    )

    save_local_model_optimization_settings(
        db,
        {"enabled": True, "parseModelMode": "online"},
        DEFAULT_LOCAL_SANDBOX_ID,
    )
    save_local_model_optimization_settings(
        db,
        {"enabled": False, "parseModelMode": "local"},
        ORG_SANDBOX_ID,
    )
    assert get_local_model_optimization_settings(
        db, DEFAULT_LOCAL_SANDBOX_ID
    )["enabled"] is True
    assert get_local_model_optimization_settings(
        db, DEFAULT_LOCAL_SANDBOX_ID
    )["parseModelMode"] == "online"
    assert get_local_model_optimization_settings(
        db, ORG_SANDBOX_ID
    )["enabled"] is False
    assert get_local_model_optimization_settings(
        db, ORG_SANDBOX_ID
    )["parseModelMode"] == "local"

    local_enqueue = enqueue_local_model_optimization_tasks(
        db,
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
        task_types=[TASK_TYPE_DOCUMENT_CARD],
    )
    org_enqueue = enqueue_local_model_optimization_tasks(
        db,
        sandbox_id=ORG_SANDBOX_ID,
        task_types=[TASK_TYPE_DOCUMENT_CARD],
    )
    assert local_enqueue["created"] == 1
    assert org_enqueue["created"] == 1
    assert db.scalar(
        "SELECT COUNT(*) FROM local_model_tasks WHERE sandbox_id = ?",
        (DEFAULT_LOCAL_SANDBOX_ID,),
    ) == 1
    assert db.scalar(
        "SELECT COUNT(*) FROM local_model_tasks WHERE sandbox_id = ?",
        (ORG_SANDBOX_ID,),
    ) == 1

    db.execute(
        "UPDATE local_model_tasks SET status = 'failed' WHERE sandbox_id IN (?, ?)",
        (DEFAULT_LOCAL_SANDBOX_ID, ORG_SANDBOX_ID),
    )
    assert retry_failed_local_model_optimization_tasks(
        db,
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
    ) == 1
    assert db.fetchone(
        "SELECT status FROM local_model_tasks WHERE sandbox_id = ?",
        (ORG_SANDBOX_ID,),
    )["status"] == "failed"

    db.execute(
        "UPDATE local_model_tasks SET status = 'running' WHERE sandbox_id = ?",
        (ORG_SANDBOX_ID,),
    )
    assert requeue_interrupted_local_model_tasks(
        db,
        sandbox_id=ORG_SANDBOX_ID,
    ) == 1
    assert db.fetchone(
        "SELECT status FROM local_model_tasks WHERE sandbox_id = ?",
        (DEFAULT_LOCAL_SANDBOX_ID,),
    )["status"] == "queued"

    local_stats = get_local_model_optimization_stats(
        db,
        sandbox_id=DEFAULT_LOCAL_SANDBOX_ID,
    )
    org_stats = get_local_model_optimization_stats(
        db,
        sandbox_id=ORG_SANDBOX_ID,
    )
    assert local_stats["queueTotal"] == 1
    assert org_stats["queueTotal"] == 1
    assert local_stats["enabled"] is True
    assert org_stats["enabled"] is False


def test_run_pins_claim_and_ai_to_requested_sandbox(monkeypatch) -> None:
    observed: dict[str, object] = {}
    claims = [
        {
            "id": "lmt_scoped",
            "sandbox_id": ORG_SANDBOX_ID,
            "task_type": TASK_TYPE_DOCUMENT_CARD,
            "attempts": 1,
            "max_attempts": 3,
        },
        None,
    ]

    def _claim(_db, _worker_id, sandbox_id, _priority_client_id=""):
        observed["claimSandboxId"] = sandbox_id
        return claims.pop(0)

    class _ScopedAi:
        @contextmanager
        def use_sandbox(self, sandbox_id: str):
            observed["aiSandboxId"] = sandbox_id
            yield self

    monkeypatch.setattr(
        "app.services.local_model_optimizer._claim_next_task",
        _claim,
    )
    monkeypatch.setattr(
        "app.services.local_model_optimizer._process_document_card_task",
        lambda *_args, **_kwargs: {"ok": True},
    )
    monkeypatch.setattr(
        "app.services.local_model_optimizer._mark_task_completed",
        lambda _db, _task_id, sandbox_id, _result: observed.update(
            {"completedSandboxId": sandbox_id}
        ),
    )

    result = run_due_local_model_tasks(
        object(),  # type: ignore[arg-type]
        _ScopedAi(),
        sandbox_id=ORG_SANDBOX_ID,
        settings={"cooldownSecondsPerTask": 0},
        force=True,
        batch_size=1,
    )
    assert result["processed"] == 1
    assert observed == {
        "claimSandboxId": ORG_SANDBOX_ID,
        "aiSandboxId": ORG_SANDBOX_ID,
        "completedSandboxId": ORG_SANDBOX_ID,
    }


def test_online_mode_does_not_require_ollama_but_local_mode_does(
    monkeypatch,
) -> None:
    health = MachineHealth(
        thermal_state=0,
        cpu_speed_limit=100,
        user_idle_seconds=600,
        battery_percent=-1,
        on_ac_power=True,
        ollama_reachable=False,
        memory_pressure="normal",
    )
    monkeypatch.setattr(
        "app.services.local_model_optimizer.collect_machine_health",
        lambda **_kwargs: health,
    )

    from app.services import local_model_optimizer as optimizer

    online = optimizer._governor_check(  # noqa: SLF001
        {
            "parseModelMode": "online",
            "maxThermalState": 3,
            "minIdleSeconds": 0,
            "minBatteryPercent": 30,
            "requireACPower": False,
        }
    )
    local = optimizer._governor_check(  # noqa: SLF001
        {
            "parseModelMode": "local",
            "maxThermalState": 3,
            "minIdleSeconds": 0,
            "minBatteryPercent": 30,
            "requireACPower": False,
            "ollamaBaseUrl": "http://127.0.0.1:11434/v1",
        }
    )

    assert online.verdict == "go"
    assert local.verdict == "wait"
    assert "Ollama" in local.reason
