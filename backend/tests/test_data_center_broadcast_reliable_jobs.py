from __future__ import annotations

import json
import inspect
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from app.db import Database
from app.services import data_center_broadcast as broadcast
from app.services import data_center_broadcast_jobs as jobs
from app.services.background_work_registry import BackgroundWorkRegistry


def _seed(db: Database) -> jobs.BroadcastScope:
    now = "2026-07-20T00:00:00+00:00"
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, identity_state, created_at, updated_at
        ) VALUES ('sandbox-a', 'organization', 'A', 'active', 'org-a', 'verified', ?, ?)
        """,
        (now, now),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES ('client-a', 'sandbox-a', 'A', '', '', '', '', '', ?, ?)
        """,
        (now, now),
    )
    return jobs.resolve_scope(
        db,
        client_id="client-a",
        source_scope="reliable-test",
        organization_id="org-a",
        sandbox_id="sandbox-a",
        project_id="project-a",
        input_version="input-v1",
    )


def _register(db: Database, scope: jobs.BroadcastScope) -> str:
    root, key = jobs.operation_identity(scope, job_id=None, idempotency_key="operation-a")
    branch_id = jobs.branch_job_id(root, "portrait")
    db.run_in_transaction(
        lambda conn: jobs.ensure_job(
            conn,
            job_id=branch_id,
            root_job_id=root,
            idempotency_key=key,
            branch="portrait",
            scope=scope,
            checkpoint={"page": 0},
        ),
        mode="IMMEDIATE",
    )
    return branch_id


def _ensure_checkpoint(
    db: Database,
    scope: jobs.BroadcastScope,
    *,
    checkpoint: dict[str, Any],
) -> str:
    root, key = jobs.operation_identity(scope, job_id=None, idempotency_key="operation-a")
    branch_id = jobs.branch_job_id(root, "portrait")
    db.run_in_transaction(
        lambda conn: jobs.ensure_job(
            conn,
            job_id=branch_id,
            root_job_id=root,
            idempotency_key=key,
            branch="portrait",
            scope=scope,
            checkpoint=checkpoint,
        ),
        mode="IMMEDIATE",
    )
    return branch_id


def _identity_checkpoint() -> dict[str, Any]:
    return {
        "phase": "registered",
        "sourceRegistryId": "source-a",
        "sourceLifecycleVersion": 3,
        "sourceContentHash": "hash-a",
        "sourceRegistryIds": ["source-a", "source-b"],
        "sourceLifecycleVersions": {"source-a": 3, "source-b": 7},
        "sourceContentHashes": {"source-a": "hash-a", "source-b": "hash-b"},
        "entityVersions": {"client-a": 11, "project-a": 5},
        "inputIdentity": {"kind": "document-activation", "id": "input-a"},
    }


def test_same_immutable_checkpoint_replay_allows_only_runtime_phase_change(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "checkpoint-replay.db")
    scope = _seed(db)
    original = _identity_checkpoint()
    branch_id = _ensure_checkpoint(db, scope, checkpoint=original)

    reordered_replay = {
        "inputIdentity": {"id": "input-a", "kind": "document-activation"},
        "entityVersions": {"project-a": 5, "client-a": 11},
        "sourceContentHashes": {"source-b": "hash-b", "source-a": "hash-a"},
        "sourceLifecycleVersions": {"source-b": 7, "source-a": 3},
        "sourceRegistryIds": ["source-a", "source-b"],
        "sourceContentHash": "hash-a",
        "sourceLifecycleVersion": 3,
        "sourceRegistryId": "source-a",
        "phase": "startup-replay",
    }
    assert jobs.checkpoint_identity_hash(original) == jobs.checkpoint_identity_hash(
        reordered_replay
    )
    assert _ensure_checkpoint(db, scope, checkpoint=reordered_replay) == branch_id

    row = db.fetchone("SELECT payload_json FROM knowledge_jobs WHERE id=?", (branch_id,))
    persisted = json.loads(str(row["payload_json"]))["transport"]["checkpoint"]
    assert persisted == original
    db.conn.close()


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("sourceRegistryId", "source-c"),
        ("sourceLifecycleVersion", 4),
        ("sourceContentHash", "hash-c"),
        ("sourceRegistryIds", ["source-a", "source-c"]),
        ("sourceLifecycleVersions", {"source-a": 3, "source-b": 8}),
        ("sourceContentHashes", {"source-a": "hash-a", "source-b": "hash-c"}),
        ("entityVersions", {"client-a": 12, "project-a": 5}),
        ("inputIdentity", {"kind": "document-activation", "id": "input-b"}),
    ],
)
def test_existing_job_rejects_every_immutable_checkpoint_change_without_overwrite(
    tmp_path: Path,
    field: str,
    replacement: Any,
) -> None:
    db = Database(tmp_path / f"checkpoint-conflict-{field}.db")
    scope = _seed(db)
    original = _identity_checkpoint()
    branch_id = _ensure_checkpoint(db, scope, checkpoint=original)
    conflicting = {**original, "phase": "startup-replay", field: replacement}

    with pytest.raises(jobs.BroadcastJobIdentityConflict, match="checkpoint"):
        _ensure_checkpoint(db, scope, checkpoint=conflicting)

    row = db.fetchone(
        "SELECT status, processed_items, payload_json FROM knowledge_jobs WHERE id=?",
        (branch_id,),
    )
    assert row["status"] == "pending"
    assert int(row["processed_items"]) == 0
    persisted = json.loads(str(row["payload_json"]))["transport"]["checkpoint"]
    assert persisted == original
    db.conn.close()


def test_completion_cannot_mutate_frozen_checkpoint_or_report_success(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "checkpoint-completion-conflict.db")
    scope = _seed(db)
    original = _identity_checkpoint()
    branch_id = _ensure_checkpoint(db, scope, checkpoint=original)
    claim = jobs.claim_job(
        db,
        job_id=branch_id,
        lease_owner=f"pid:{os.getpid()}:checkpoint-conflict",
    )
    assert claim is not None

    with pytest.raises(jobs.BroadcastJobIdentityConflict, match="checkpoint"):
        jobs.complete_job(
            db,
            claim,
            checkpoint={**claim.checkpoint, "sourceRegistryIds": ["source-c"]},
        )

    row = db.fetchone(
        "SELECT status, processed_items, payload_json FROM knowledge_jobs WHERE id=?",
        (branch_id,),
    )
    assert row["status"] == "running"
    assert int(row["processed_items"]) == 0
    persisted = json.loads(str(row["payload_json"]))["transport"]["checkpoint"]
    assert persisted["sourceRegistryIds"] == ["source-a", "source-b"]
    assert jobs.complete_job(
        db,
        claim,
        checkpoint={**claim.checkpoint, "phase": "completed"},
    )
    db.conn.close()


def _child_claim_script(
    db_path: Path,
    job_id: str,
    lease_seconds: float,
    *,
    start_gate: Path | None = None,
) -> str:
    return f"""
import json
import os
import time
from pathlib import Path
from app.db import Database
from app.services import data_center_broadcast_jobs as j

d = Database(Path({str(db_path)!r}))
gate = Path({str(start_gate or '')!r}) if {start_gate is not None!r} else None
if gate is not None:
    print("__READY__", flush=True)
    while not gate.exists():
        time.sleep(0.01)
c = j.claim_job(
    d,
    job_id={job_id!r},
    lease_owner=f"pid:{{os.getpid()}}:child",
    lease_seconds={lease_seconds!r},
)
print(json.dumps(None if c is None else c.fencing_token), flush=True)
d.conn.close()
"""


def test_two_real_processes_only_one_claims_same_job(tmp_path: Path) -> None:
    db = Database(tmp_path / "two-process.db")
    scope = _seed(db)
    branch_id = _register(db, scope)
    db.conn.close()
    start_gate = tmp_path / "start-claim"
    script = _child_claim_script(
        tmp_path / "two-process.db", branch_id, 30.0, start_gate=start_gate
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    children = []
    for _index in range(2):
        child = subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "__READY__"
        children.append(child)
    start_gate.touch()
    results = []
    for child in children:
        stdout, stderr = child.communicate(timeout=15)
        assert child.returncode == 0, stderr
        results.append(json.loads(stdout.strip()))
    assert sorted(results, key=lambda value: value is None) == [1, None]


def test_dead_process_expired_lease_is_reclaimed_after_crash(tmp_path: Path) -> None:
    db_path = tmp_path / "crash-restart.db"
    db = Database(db_path)
    scope = _seed(db)
    branch_id = _register(db, scope)
    db.conn.close()
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    child = subprocess.run(
        [sys.executable, "-c", _child_claim_script(db_path, branch_id, 1.0)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert json.loads(child.stdout.strip()) == 1
    time.sleep(1.05)
    restarted = Database(db_path)
    claim = jobs.claim_job(
        restarted,
        job_id=branch_id,
        lease_owner=f"pid:{os.getpid()}:restart",
        lease_seconds=30.0,
    )
    assert claim is not None and claim.fencing_token == 2
    restarted.conn.close()


def test_old_fencing_token_cannot_complete_new_attempt(tmp_path: Path) -> None:
    db = Database(tmp_path / "fence.db")
    branch_id = _register(db, _seed(db))
    first = jobs.claim_job(
        db, job_id=branch_id, lease_owner=f"pid:{os.getpid()}:first"
    )
    assert first is not None
    assert jobs.fail_job(db, first, RuntimeError("first attempt failed"))
    second = jobs.claim_job(
        db, job_id=branch_id, lease_owner=f"pid:{os.getpid()}:second"
    )
    assert second is not None and second.fencing_token == first.fencing_token + 1
    assert not jobs.complete_job(db, first)
    assert jobs.complete_job(db, second)
    row = db.fetchone("SELECT status FROM knowledge_jobs WHERE id = ?", (branch_id,))
    assert row is not None and row["status"] == "completed"
    db.conn.close()


def test_scope_revocation_after_claim_prevents_business_effect(tmp_path: Path) -> None:
    db = Database(tmp_path / "revocation.db")
    scope = _seed(db)
    branch_id = _register(db, scope)
    claim = jobs.claim_job(
        db, job_id=branch_id, lease_owner=f"pid:{os.getpid()}:revoked"
    )
    assert claim is not None
    db.execute("UPDATE sandboxes SET status = 'archived' WHERE id = 'sandbox-a'")
    business_effects: list[str] = []
    with pytest.raises(PermissionError, match="not active"):
        jobs.assert_scope_still_authorized(db, scope)
        business_effects.append("ran")
    assert business_effects == []
    assert jobs.fail_job(db, claim, PermissionError("sandbox archived"))
    db.conn.close()


def test_completed_receipt_is_reused_after_dispatcher_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "dispatcher-restart.db")
    _seed(db)
    effects: list[str] = []
    completed = threading.Event()

    monkeypatch.setattr(broadcast, "_enqueue_analysis_job", lambda *_args: None)
    monkeypatch.setattr(broadcast, "_mark_narrative_stale", lambda *_args: None)

    def portrait(*_args: Any) -> None:
        effects.append("portrait")
        completed.set()

    monkeypatch.setattr(broadcast, "_execute_persisted_portrait", portrait)

    def run_once(*, expect_business_effect: bool) -> None:
        registry = BackgroundWorkRegistry()
        dispatcher = broadcast.DataCenterBroadcastDispatcher(registry, max_workers=1)
        try:
            broadcast.broadcast_data_changed(
                db,
                object(),
                dispatcher=dispatcher,
                client_id="client-a",
                scope="reliable-test",
                organization_id="org-a",
                sandbox_id="sandbox-a",
                project_id="project-a",
                input_version="input-v1",
                idempotency_key="restart-operation",
                sync_portrait=True,
                sync_narrative=False,
                sync_thoughts=False,
                sync_self_verify=False,
            )
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                snapshot = dispatcher.snapshot()
                if snapshot and all(
                    item["status"] in {"completed", "failed"}
                    for item in snapshot.values()
                ):
                    break
                time.sleep(0.01)
            assert all(
                item["status"] == "completed"
                for item in dispatcher.snapshot().values()
            )
            assert completed.is_set() is expect_business_effect
        finally:
            registry.stop_and_join(join_timeout_seconds=2.0)

    broadcast.reset_throttle()
    run_once(expect_business_effect=True)
    completed.clear()
    broadcast.reset_throttle()
    run_once(expect_business_effect=False)
    assert effects == ["portrait"]
    rows = db.fetchall(
        "SELECT status FROM knowledge_jobs WHERE job_type = 'data_center_broadcast_portrait_v1'"
    )
    assert [row["status"] for row in rows] == ["completed"]
    events = db.fetchall("SELECT id FROM knowledge_job_events")
    assert len(events) == 1
    db.conn.close()


def test_business_broadcast_path_does_not_use_legacy_throttle_authority() -> None:
    """旧布尔 throttle 只保留兼容测试，不能再决定真实广播是否执行。"""

    source = inspect.getsource(broadcast.broadcast_data_changed)
    assert "_claim_throttle(" not in source


def test_durable_narrative_uses_branch_job_id_as_remote_operation_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "narrative-operation-id.db")
    _seed(db)
    observed: list[tuple[str, str, int]] = []
    monkeypatch.setattr(broadcast, "_enqueue_analysis_job", lambda *_args: None)
    monkeypatch.setattr(broadcast, "_mark_narrative_stale", lambda *_args: None)

    def narrative(
        _client_id: str,
        _scope: str,
        _backend_base_url: str | None,
        operation_id: str | None = None,
        job_id: str | None = None,
        lease_owner: str | None = None,
        fencing_token: int | None = None,
    ) -> None:
        assert operation_id == job_id
        assert lease_owner
        assert fencing_token is not None
        observed.append((str(operation_id), str(lease_owner), int(fencing_token)))

    monkeypatch.setattr(broadcast, "_bg_regen_narrative", narrative)

    class _InlineDispatcher:
        lease_owner = f"pid:{os.getpid()}:narrative-operation"
        backend_base_url = "http://127.0.0.1:47831"

        @staticmethod
        def ensure_accepting() -> None:
            return None

        @staticmethod
        def submit_batch(pending: list[Any], *, before_start: Any) -> None:
            before_start()
            for _branch, _client_id, target, args in pending:
                target(*args)

    result = broadcast.broadcast_data_changed(
        db,
        object(),
        dispatcher=_InlineDispatcher(),
        client_id="client-a",
        scope="reliable-test",
        organization_id="org-a",
        sandbox_id="sandbox-a",
        project_id="project-a",
        input_version="input-v1",
        idempotency_key="narrative-operation",
        sync_portrait=False,
        sync_narrative=True,
        sync_thoughts=False,
        sync_self_verify=False,
    )

    expected = jobs.branch_job_id(str(result["job_id"]), "narrative")
    assert observed == [
        (expected, _InlineDispatcher.lease_owner, 1),
    ]
    row = db.fetchone("SELECT status FROM knowledge_jobs WHERE id=?", (expected,))
    assert row is not None and row["status"] == "completed"
    db.conn.close()


def test_two_process_broadcasts_share_one_durable_business_execution(
    tmp_path: Path,
) -> None:
    """即使两个进程各自通过内存优化，持久 job 仍只允许一次业务副作用。"""

    db_path = tmp_path / "two-process-broadcast.db"
    effect_path = tmp_path / "portrait-effects.log"
    db = Database(db_path)
    _seed(db)
    db.conn.close()

    script = f"""
import json
import os
import time
from pathlib import Path
from app.db import Database
from app.services import data_center_broadcast as b

class InlineDispatcher:
    lease_owner = f"pid:{{os.getpid()}}:broadcast-test"
    backend_base_url = "http://127.0.0.1:1"

    def ensure_accepting(self):
        return None

    def submit_batch(self, pending, before_start):
        before_start()
        for _branch, _client_id, target, args in pending:
            target(*args)

def effect(*_args):
    time.sleep(0.25)
    fd = os.open({str(effect_path)!r}, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(fd, (str(os.getpid()) + "\\n").encode("utf-8"))
    finally:
        os.close(fd)

b._enqueue_analysis_job = lambda *_args: None
b._mark_narrative_stale = lambda *_args: None
b._execute_persisted_portrait = effect
d = Database(Path({str(db_path)!r}))
gate = Path({str(tmp_path / 'start-broadcast')!r})
print("__READY__", flush=True)
while not gate.exists():
    time.sleep(0.01)
try:
    result = b.broadcast_data_changed(
        d,
        object(),
        dispatcher=InlineDispatcher(),
        client_id="client-a",
        scope="reliable-test",
        organization_id="org-a",
        sandbox_id="sandbox-a",
        project_id="project-a",
        input_version="input-v1",
        idempotency_key="two-process-broadcast",
        sync_portrait=True,
        sync_narrative=False,
        sync_thoughts=False,
        sync_self_verify=False,
    )
    print(json.dumps(result, ensure_ascii=False))
finally:
    d.conn.close()
"""
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "YIYU_DISABLE_STARTUP_WORKERS": "1",
    }
    children = []
    for _index in range(2):
        child = subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "__READY__"
        children.append(child)
    (tmp_path / "start-broadcast").touch()
    for child in children:
        stdout, stderr = child.communicate(timeout=20)
        assert child.returncode == 0, stderr
        assert json.loads(stdout.strip())["job_id"]

    effect_lines = effect_path.read_text(encoding="utf-8").splitlines()
    assert len(effect_lines) == 1
    checked = Database(db_path)
    jobs_rows = checked.fetchall(
        "SELECT status FROM knowledge_jobs WHERE job_type='data_center_broadcast_portrait_v1'"
    )
    event_rows = checked.fetchall("SELECT id FROM knowledge_job_events")
    assert [row["status"] for row in jobs_rows] == ["completed"]
    assert len(event_rows) == 1
    checked.conn.close()
