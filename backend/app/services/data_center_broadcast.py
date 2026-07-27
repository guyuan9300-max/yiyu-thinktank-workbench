"""数据中心写后扩散 (P0 - 治本基础设施).

== 为什么需要这个 ==

数据中心设计初衷是"预制菜模式":
    入口写原始数据 → 预制菜层加工聚合 → 消费层快速读

但实际实现里只有"原始数据写入"和"消费层"两端,中间的"预制菜聚合层"是空的:
    - 写入端不知道下游谁要消费
    - 消费端各自从原始表 patch 着读
    - 新增写入方时下游不会自动接通(漏一个就出 bug)

本模块提供统一的写后通知钩子 `broadcast_data_changed(...)`,任何写入数据中心
的操作完成后调一次,内部负责通知所有下游 collector / re-aggregator.

== 扇出范围 ==

L1 (同步, 轻量, ms 级):
    - 入队 analysis_job (→ worker 写 evidence_cards)
    - 标记 narrative_stale_signals (→ 前端 useEffect 检测自动 regenerate)

L2 (异步 daemon, 重, 秒~分钟级):
    - portrait_build (生成 relations/risks/commits via LLM)
    - narrative regenerate (6 维度叙事 via LLM, 主动后台跑不依赖用户打开页面)
    - thoughts refresh (战略思考研判 via LLM)

== Throttle ==

同 client + 同任务 60-90 秒内只跑一次重操作 (in-memory state, daemon 重启清空).
analysis_job enqueue 不 throttle (后端 dedupe_key 已处理).
"""

from __future__ import annotations

import json as _json
import logging
import ipaddress
import hashlib
import hmac
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.services.background_work_registry import BackgroundWorkRegistry

logger = logging.getLogger(__name__)


# ─── In-memory throttle ─────────────────────────────────────────────────────

_THROTTLE_STATE: dict[tuple[str, str, str], float] = {}
_THROTTLE_LOCK = threading.Lock()

_INSTANCE_ATTESTATION_HEADER = "X-Yiyu-Instance-Attestation"
_INSTANCE_CHALLENGE_HEADER = "X-Yiyu-Instance-Challenge"
_INSTANCE_SECRETS: dict[str, str] = {}
_INSTANCE_SECRETS_LOCK = threading.Lock()

# Per-client 串行锁: 同一 client 的 portrait_build / narrative regen / self_verify
# 共享一个 Lock, 防止多个 daemon 同时 DELETE+INSERT 同一批 ai_inferred 表
# (P0 修复: 之前 broadcast 并发 daemon 写同一表 → race condition + 部分数据丢失)
_CLIENT_WRITE_LOCKS: dict[str, threading.Lock] = {}
_CLIENT_WRITE_LOCKS_MUX = threading.Lock()


def _get_client_write_lock(client_id: str) -> threading.Lock:
    """返回该 client 的写锁(全 backend 进程共用,不跨进程)."""
    with _CLIENT_WRITE_LOCKS_MUX:
        lock = _CLIENT_WRITE_LOCKS.get(client_id)
        if lock is None:
            lock = threading.Lock()
            _CLIENT_WRITE_LOCKS[client_id] = lock
        return lock


def _claim_throttle_token(
    client_id: str,
    task: str,
    window_sec: float,
    scope_key: str = "legacy",
) -> float | None:
    """Claim throttle and return the exact token so rejection can roll it back."""

    key = (client_id, task, scope_key)
    now = time.time()
    with _THROTTLE_LOCK:
        last = _THROTTLE_STATE.get(key, 0.0)
        if now - last < window_sec:
            return None
        _THROTTLE_STATE[key] = now
        return now


def _release_throttle_token(
    client_id: str,
    task: str,
    token: float,
    scope_key: str = "legacy",
) -> None:
    """Undo only this caller's rejected claim, never a newer accepted claim."""

    key = (client_id, task, scope_key)
    with _THROTTLE_LOCK:
        if _THROTTLE_STATE.get(key) == token:
            del _THROTTLE_STATE[key]


def reset_throttle(client_id: str | None = None) -> None:
    """测试 / 用户强制刷新时清掉 throttle. None = 全清."""
    with _THROTTLE_LOCK:
        if client_id is None:
            _THROTTLE_STATE.clear()
        else:
            for key in list(_THROTTLE_STATE.keys()):
                if key[0] == client_id:
                    del _THROTTLE_STATE[key]


@dataclass
class _DerivedTask:
    task_id: str
    branch: str
    client_id: str
    status: str = "queued"
    error: str = ""


class DataCenterBroadcastDispatcher:
    """One bounded, observable derived-memory lane owned by one app instance."""

    _EXECUTOR_NAME = "data-center-derived-memory"
    _MAX_HISTORY = 512

    def __init__(
        self,
        background_work_registry: BackgroundWorkRegistry,
        *,
        max_workers: int = 4,
        backend_base_url: str | None = None,
    ) -> None:
        self._registry = background_work_registry
        self._backend_base_url = (
            _require_backend_base_url(backend_base_url)
            if backend_base_url is not None
            else None
        )
        self._lease_owner = f"pid:{os.getpid()}:{secrets.token_hex(16)}"
        self._instance_attestation_secret = secrets.token_hex(32)
        if self._backend_base_url is not None:
            with _INSTANCE_SECRETS_LOCK:
                _INSTANCE_SECRETS[self._backend_base_url] = self._instance_attestation_secret
        self._lock = threading.RLock()
        self._sequence = 0
        self._tasks: dict[str, _DerivedTask] = {}
        self._registry.create_executor(
            self._EXECUTOR_NAME,
            max_workers=max_workers,
            thread_name_prefix="data-center-derived",
        )

    def ensure_accepting(self) -> None:
        self._registry.ensure_accepting()

    @property
    def backend_base_url(self) -> str | None:
        """Return the exact app-instance URL supplied by the lifecycle owner."""

        return self._backend_base_url

    @property
    def lease_owner(self) -> str:
        """Unique process-generation identity used by durable branch leases."""

        return self._lease_owner

    @property
    def instance_attestation_secret(self) -> str:
        """Per-launch secret shared only with this app instance's middleware."""

        return self._instance_attestation_secret

    def submit(
        self,
        branch: str,
        client_id: str,
        target: Any,
        /,
        *args: Any,
    ) -> None:
        self.submit_batch([(branch, client_id, target, args)])

    def submit_batch(
        self,
        submissions: list[tuple[str, str, Any, tuple[Any, ...]]],
        *,
        before_start: Any = None,
    ) -> None:
        """Publish one all-or-nothing broadcast batch behind a start gate."""

        prepared: list[tuple[_DerivedTask, Any, tuple[Any, ...]]] = []
        with self._lock:
            for branch, client_id, target, args in submissions:
                self._sequence += 1
                task_id = f"data-center-{branch}-{self._sequence:08d}"
                task = _DerivedTask(
                    task_id=task_id,
                    branch=branch,
                    client_id=client_id,
                )
                self._tasks[task_id] = task
                prepared.append((task, target, args))
            self._prune_history_locked()

        def make_runner(
            task: _DerivedTask,
            target: Any,
            args: tuple[Any, ...],
        ) -> Any:
            def run() -> None:
                with self._lock:
                    task.status = "running"
                try:
                    target(*args)
                except BaseException as exc:
                    with self._lock:
                        task.status = "failed"
                        task.error = f"{exc.__class__.__name__}: {exc}"
                    raise
                else:
                    with self._lock:
                        task.status = "completed"

            return run

        runners = [make_runner(task, target, args) for task, target, args in prepared]

        try:
            futures = self._registry.submit_owned_batch(
                self._EXECUTOR_NAME,
                runners,
                before_start=before_start,
            )
        except BaseException:
            with self._lock:
                for task, _target, _args in prepared:
                    self._tasks.pop(task.task_id, None)
            raise

        for (task, _target, _args), future in zip(prepared, futures, strict=True):
            def finalize_cancellation(done: Any, task: _DerivedTask = task) -> None:
                if done.cancelled():
                    with self._lock:
                        task.status = "canceled"

            future.add_done_callback(finalize_cancellation)

    def snapshot(self) -> dict[str, dict[str, str]]:
        with self._lock:
            return {
                task_id: {
                    "kind": "derived-memory-task",
                    "branch": task.branch,
                    "status": task.status,
                    "error": task.error,
                    **(
                        {"client_id": task.client_id}
                        if task.status in {"queued", "running"}
                        else {}
                    ),
                }
                for task_id, task in self._tasks.items()
            }

    def _prune_history_locked(self) -> None:
        overflow = len(self._tasks) - self._MAX_HISTORY
        if overflow <= 0:
            return
        for task_id, task in list(self._tasks.items()):
            if overflow <= 0:
                break
            if task.status in {"completed", "failed", "canceled"}:
                del self._tasks[task_id]
                overflow -= 1


# ─── 主入口 ──────────────────────────────────────────────────────────────────

def broadcast_data_changed(
    db: Any,
    ai: Any,
    *,
    dispatcher: DataCenterBroadcastDispatcher,
    client_id: str,
    scope: str,
    organization_id: str | None = None,
    sandbox_id: str | None = None,
    project_id: str | None = None,
    input_version: str | None = None,
    job_id: str | None = None,
    idempotency_key: str | None = None,
    lease_owner: str | None = None,
    fencing_token: int | None = None,
    checkpoint: dict[str, Any] | None = None,
    sync_narrative: bool = True,
    sync_thoughts: bool = False,  # thoughts LLM 贵, 默认让用户点按钮触发
    sync_portrait: bool = True,
    sync_self_verify: bool = True,  # L3 自校验: 实体聚类+矛盾+canonical
) -> dict[str, Any]:
    """写后扩散统一钩子.

    Args:
        db: sqlite Database wrapper.
        ai: AI service.
        dispatcher: 当前 app 实例拥有的有界派生记忆调度器.
        client_id: 哪个客户的数据变了.
        scope: 变更来源,用于日志 / dedupe,比如 'smart_import_story' / 'document_ingest'.
        sync_narrative: 是否后台自动重生 narrative (默认 True).
        sync_thoughts: 是否后台 refresh strategic_thoughts (默认 False, 太贵).
        sync_portrait: 是否后台跑 portrait_build (默认 True).

    Returns:
        {triggered: [...], skipped: [...], errors: [...]}
    """
    triggered: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    if not client_id:
        return {"triggered": [], "skipped": ["no_client_id"], "errors": []}

    # 先过 app-owned shutdown fence，再允许本钩子触碰同步 DB 主线。
    dispatcher.ensure_accepting()

    # A caller-supplied input version is the durable replay boundary.  Legacy
    # paths remain source-scoped until their producer passes a concrete version;
    # all first-party ingest producers do so below.
    normalized_input_version = str(input_version or f"legacy:{scope}")
    raw_scope_parts = (
        str(organization_id or ""),
        str(sandbox_id or ""),
        str(project_id or ""),
        normalized_input_version,
    )
    throttle_scope_key = hashlib.sha256(
        "\x1f".join(raw_scope_parts).encode("utf-8")
    ).hexdigest()

    reliable_scope: Any = None
    reliable_root_job_id = ""
    reliable_idempotency_key = ""
    from app.services import data_center_broadcast_jobs as _jobs

    if _jobs.supports_durable_jobs(db, client_id):
        reliable_scope = _jobs.resolve_scope(
            db,
            client_id=client_id,
            source_scope=scope,
            organization_id=organization_id,
            sandbox_id=sandbox_id,
            project_id=project_id,
            input_version=normalized_input_version,
        )
        throttle_scope_key = reliable_scope.throttle_key
        reliable_root_job_id, reliable_idempotency_key = _jobs.operation_identity(
            reliable_scope,
            job_id=job_id,
            idempotency_key=idempotency_key,
        )

    reliable_plans: list[tuple[str, str]] = []

    def commit_l1() -> None:
        now_iso = _now_iso()

        def write_l1(_conn: Any) -> None:
            # ── L1.1 ── enqueue analysis_job (轻, 后端 dedupe_key 防重)
            _enqueue_analysis_job(db, client_id, scope)
            triggered.append("analysis_job_enqueued")

            # ── L1.2 ── mark narrative_stale_signals (轻, INSERT ON CONFLICT)
            if sync_narrative:
                _mark_narrative_stale(db, client_id, scope, now_iso)
                triggered.append("narrative_stale_marked")

            # Register every admitted L2/L3 intent in the same transaction as
            # L1.  A crash after this commit therefore leaves resumable work,
            # never an untraceable half-broadcast.
            if reliable_scope is not None:
                for branch, branch_id in reliable_plans:
                    _jobs.ensure_job(
                        _conn,
                        job_id=branch_id,
                        root_job_id=reliable_root_job_id,
                        idempotency_key=reliable_idempotency_key,
                        branch=branch,
                        scope=reliable_scope,
                        checkpoint=checkpoint,
                    )

        # L1 是同一条写后广播的同步主线，必须一起提交或一起回滚。异常必须
        # 穿透 start gate，让已经排队的 L2/L3 wrapper 全部 abort；不能在这里
        # 吞错后继续制造“派生支线已排队”的假成功。
        try:
            run_in_transaction = getattr(db, "run_in_transaction", None)
            if callable(run_in_transaction):
                run_in_transaction(write_l1)
            elif reliable_scope is None and not callable(
                getattr(dispatcher, "submit_batch", None)
            ):
                # Submit-only protocol recorders have no database.  Production
                # owners and every durable path are forbidden from this branch.
                write_l1(object())
            else:
                raise RuntimeError("broadcast requires transactional database")
        except BaseException:
            logger.exception(
                "[broadcast] atomic L1 failed client=%s scope=%s",
                client_id,
                scope,
            )
            raise

    pending: list[tuple[str, str, Any, tuple[Any, ...]]] = []
    claimed_tokens: list[tuple[str, float, str]] = []
    queued_labels: list[str] = []

    def plan_derived(
        *,
        branch: str,
        throttle_task: str,
        throttle_seconds: float,
        target: Any,
        target_args: tuple[Any, ...],
        queued_label: str,
        throttled_label: str,
    ) -> None:
        token = _claim_throttle_token(
            client_id,
            throttle_task,
            throttle_seconds,
            throttle_scope_key,
        )
        if token is None:
            skipped.append(throttled_label)
            return
        claimed_tokens.append((throttle_task, token, throttle_scope_key))
        if reliable_scope is None:
            pending.append((branch, client_id, target, target_args))
        else:
            branch_id = _jobs.branch_job_id(reliable_root_job_id, branch)
            reliable_plans.append((branch, branch_id))
            pending.append(
                (
                    branch,
                    client_id,
                    _run_persisted_branch,
                    (
                        db,
                        reliable_scope,
                        branch_id,
                        str(lease_owner or dispatcher.lease_owner),
                        fencing_token,
                        branch,
                        target,
                        target_args,
                    ),
                )
            )
        queued_labels.append(queued_label)

    # ── L2.1 ── portrait_build (LLM, throttle 60s)
    if sync_portrait:
        plan_derived(
            branch="portrait",
            throttle_task="portrait_build",
            throttle_seconds=60.0,
            target=_bg_portrait_build,
            target_args=(db, ai, client_id, scope),
            queued_label="portrait_build_queued",
            throttled_label="portrait_throttled",
        )

    # ── L2.2 ── narrative regenerate (LLM, throttle 60s)
    if sync_narrative:
        narrative_args: tuple[Any, ...] = (
            client_id,
            scope,
            dispatcher.backend_base_url,
        )
        if reliable_scope is not None:
            # One durable branch owns one remote publication identity.  A
            # retry must never manufacture a new cloud operation ID.
            narrative_args = narrative_args + (
                _jobs.branch_job_id(reliable_root_job_id, "narrative"),
            )
        plan_derived(
            branch="narrative",
            throttle_task="narrative",
            throttle_seconds=60.0,
            target=_bg_regen_narrative,
            target_args=narrative_args,
            queued_label="narrative_regenerate_queued",
            throttled_label="narrative_throttled",
        )

    # ── L2.3 ── refresh strategic_thoughts (LLM, throttle 90s, 默认 off)
    if sync_thoughts:
        plan_derived(
            branch="thoughts",
            throttle_task="thoughts",
            throttle_seconds=90.0,
            target=_bg_refresh_thoughts,
            target_args=(client_id, dispatcher.backend_base_url),
            queued_label="thoughts_refresh_queued",
            throttled_label="thoughts_throttled",
        )

    # ── L3 ── AI 自校验: 实体聚类 / 矛盾检测 / canonical 化
    # 减少人工澄清的概率和内容 — 让 AI 自我审稿,主动标记矛盾和别名
    if sync_self_verify:
        plan_derived(
            branch="verify",
            throttle_task="self_verify",
            throttle_seconds=120.0,
            target=_bg_self_verify,
            target_args=(db, ai, client_id),
            queued_label="self_verify_queued",
            throttled_label="self_verify_throttled",
        )

    try:
        submit_batch = getattr(dispatcher, "submit_batch", None)
        if callable(submit_batch):
            submit_batch(pending, before_start=commit_l1)
        else:
            # Narrow compatibility for recording/protocol fakes.  The real app
            # owner always exposes atomic submit_batch; never treat a custom
            # submit-only owner as the production reliability contract.
            commit_l1()
            for branch, queued_client_id, target, target_args in pending:
                dispatcher.submit(branch, queued_client_id, target, *target_args)
    except BaseException:
        # The registry start gate guarantees no business target ran.  Undo
        # every claim from this rejected batch so the next real change is not
        # silently suppressed.
        for throttle_task, token, token_scope_key in claimed_tokens:
            _release_throttle_token(
                client_id,
                throttle_task,
                token,
                token_scope_key,
            )
        raise
    triggered.extend(queued_labels)

    logger.info(
        "[broadcast] client=%s scope=%s triggered=%s skipped=%s errors=%s",
        client_id, scope, triggered, skipped, errors,
    )
    return {
        "triggered": triggered,
        "skipped": skipped,
        "errors": errors,
        **(
            {
                "job_id": reliable_root_job_id,
                "idempotency_key": reliable_idempotency_key,
            }
            if reliable_scope is not None
            else {}
        ),
    }


def _run_persisted_branch(
    db: Any,
    frozen_scope: Any,
    branch_job_id: str,
    lease_owner: str,
    expected_fencing_token: int | None,
    branch_type: str,
    target: Any,
    target_args: tuple[Any, ...],
) -> None:
    """Claim, re-authorize, execute and receipt one durable derived branch."""

    from app.services import data_center_broadcast_jobs as jobs

    claim = jobs.claim_job(
        db,
        job_id=branch_job_id,
        lease_owner=lease_owner,
        expected_fencing_token=expected_fencing_token,
        expected_branch=branch_type,
        expected_scope=frozen_scope,
    )
    if claim is None:
        return
    try:
        jobs.assert_scope_still_authorized(db, frozen_scope)
        jobs.assert_checkpoint_source_still_authorized(db, claim.checkpoint)
        if branch_type == "portrait":
            _execute_persisted_portrait(
                db,
                target_args[1],
                frozen_scope,
                claim,
            )
        elif branch_type == "narrative":
            _execute_persisted_narrative(
                frozen_scope,
                claim,
                target,
                target_args,
            )
        else:
            target(*target_args)
        if not jobs.complete_job(
            db,
            claim,
            checkpoint={**claim.checkpoint, "phase": "completed"},
        ):
            raise RuntimeError("stale broadcast completion rejected by fencing token")
    except BaseException as exc:
        jobs.fail_job(db, claim, exc)
        raise


def _execute_persisted_narrative(
    frozen_scope: Any,
    claim: Any,
    target: Any,
    target_args: tuple[Any, ...],
) -> None:
    """Send the current fenced lease to the attested in-process route."""

    if len(target_args) != 4 or str(target_args[3] or "") != claim.job_id:
        raise RuntimeError("durable narrative operation identity drifted")
    if frozen_scope.client_id != str(target_args[0] or ""):
        raise RuntimeError("durable narrative client scope drifted")
    target(
        *target_args,
        claim.job_id,
        claim.lease_owner,
        claim.fencing_token,
    )


def _execute_persisted_portrait(
    db: Any,
    ai: Any,
    frozen_scope: Any,
    claim: Any,
) -> dict[str, Any]:
    """Freeze, prepare, and atomically apply one durable portrait effect."""

    from app.services import data_center_effect_receipts as effects
    from app.services.project_portrait_builder import (
        apply_prepared_portrait_in_transaction,
        assert_prepared_portrait_dependencies_in_transaction,
        assert_portrait_input_snapshot_current_in_transaction,
        collect_portrait_input_snapshot,
        generate_prepared_portrait,
        portrait_input_fingerprint,
    )

    request_hash = hashlib.sha256(
        _json.dumps(
            {
                "contract": "portrait-effect-v2",
                "jobId": claim.job_id,
                "clientId": frozen_scope.client_id,
                "sandboxId": frozen_scope.sandbox_id,
                "organizationId": frozen_scope.organization_id,
                "projectId": frozen_scope.project_id,
                "inputVersion": frozen_scope.input_version,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    snapshot_stage = "portrait.input_snapshot.v2"
    projection_stage = "portrait.ai_projection.v2"
    snapshot_receipt = effects.read_receipt(db, claim.job_id, snapshot_stage)
    if snapshot_receipt is None:
        snapshot = collect_portrait_input_snapshot(
            db,
            frozen_scope.client_id,
            frozen_scope,
        )
        input_fingerprint = portrait_input_fingerprint(snapshot)
        snapshot_receipt = effects.prepare_receipt(
            db,
            claim=claim,
            stage=snapshot_stage,
            branch_type="portrait",
            client_id=frozen_scope.client_id,
            sandbox_id=frozen_scope.sandbox_id,
            organization_id=frozen_scope.organization_id,
            request_hash=request_hash,
            input_fingerprint=input_fingerprint,
            prepared_payload=snapshot,
        )
    else:
        if snapshot_receipt.request_hash != request_hash:
            raise effects.EffectReceiptConflictError(
                "portrait snapshot request hash conflict"
            )
        snapshot = snapshot_receipt.prepared_payload
        input_fingerprint = snapshot_receipt.input_fingerprint

    # A receipt freezes intent, not continuing authorization. Recompute the
    # complete collector manifest before every possible model call, including
    # the first execution after snapshot persistence. Revocation, workspace
    # disablement, insertion/deletion, and Top-N displacement therefore all
    # fail closed with zero AI side effects.
    db.run_in_transaction(
        lambda conn: assert_portrait_input_snapshot_current_in_transaction(
            conn,
            client_id=frozen_scope.client_id,
            frozen_scope=frozen_scope,
            expected_snapshot=snapshot,
        ),
        mode="DEFERRED",
    )

    projection_receipt = effects.read_receipt(db, claim.job_id, projection_stage)
    if projection_receipt is None:
        generated = generate_prepared_portrait(ai, snapshot)
        if str(generated.get("status") or "") != "ok":
            detail = str(generated.get("error") or generated)[:300]
            raise RuntimeError(f"portrait generation failed: {detail}")
        projection_receipt = effects.prepare_receipt(
            db,
            claim=claim,
            stage=projection_stage,
            branch_type="portrait",
            client_id=frozen_scope.client_id,
            sandbox_id=frozen_scope.sandbox_id,
            organization_id=frozen_scope.organization_id,
            request_hash=request_hash,
            input_fingerprint=input_fingerprint,
            prepared_payload=generated["prepared_payload"],
        )
    elif (
        projection_receipt.request_hash != request_hash
        or projection_receipt.input_fingerprint != input_fingerprint
    ):
        raise effects.EffectReceiptConflictError(
            "portrait projection receipt conflicts with frozen snapshot"
        )

    if projection_receipt.status == "applied":
        db.run_in_transaction(
            lambda conn: assert_prepared_portrait_dependencies_in_transaction(
                conn,
                client_id=frozen_scope.client_id,
                frozen_scope=frozen_scope,
                prepared_payload=projection_receipt.prepared_payload,
            ),
            mode="DEFERRED",
        )
        return dict(projection_receipt.result or {})

    def apply_effect(conn: Any) -> dict[str, Any]:
        # Another process may have applied this exact prepared receipt while
        # this worker was waiting for the IMMEDIATE lock. Re-read inside the
        # serialized transaction so stable ids are a fallback invariant, not
        # an excuse to execute the same business DELETE/INSERT twice.
        current_receipt = effects.read_receipt_in_transaction(
            conn,
            claim.job_id,
            projection_stage,
        )
        if current_receipt is None:
            raise RuntimeError("portrait projection receipt disappeared before apply")
        if current_receipt.request_hash != request_hash:
            raise effects.EffectReceiptConflictError(
                "portrait projection receipt changed before apply"
            )
        if current_receipt.status == "applied":
            assert_prepared_portrait_dependencies_in_transaction(
                conn,
                client_id=frozen_scope.client_id,
                frozen_scope=frozen_scope,
                prepared_payload=current_receipt.prepared_payload,
            )
            return dict(current_receipt.result or {})
        current_job = conn.execute(
            "SELECT created_at FROM knowledge_jobs WHERE id = ?",
            (claim.job_id,),
        ).fetchone()
        if current_job is None:
            raise RuntimeError("portrait generation job no longer exists")
        current_generation = (str(current_job["created_at"] or ""), claim.job_id)
        newer = conn.execute(
            """
            SELECT r.job_id, j.created_at
              FROM data_center_effect_receipts r
              JOIN knowledge_jobs j ON j.id = r.job_id
             WHERE r.stage = ? AND r.branch_type = 'portrait'
               AND r.client_id = ? AND r.sandbox_id = ?
               AND r.organization_id = ? AND r.status = 'applied'
               AND r.job_id != ?
             ORDER BY j.created_at DESC, r.job_id DESC
             LIMIT 1
            """,
            (
                projection_stage,
                frozen_scope.client_id,
                frozen_scope.sandbox_id,
                frozen_scope.organization_id,
                claim.job_id,
            ),
        ).fetchone()
        if newer is not None and (
            str(newer["created_at"] or ""), str(newer["job_id"] or "")
        ) > current_generation:
            result = {
                "status": "superseded",
                "superseded_by_job_id": str(newer["job_id"] or ""),
                "relations": 0,
                "risk_signals": 0,
                "commitments": 0,
            }
            effects.mark_applied_in_transaction(
                conn,
                claim=claim,
                stage=projection_stage,
                request_hash=request_hash,
                result=result,
            )
            return result
        result = apply_prepared_portrait_in_transaction(
            db,
            conn,
            client_id=frozen_scope.client_id,
            frozen_scope=frozen_scope,
            prepared_payload=projection_receipt.prepared_payload,
            effect_namespace=f"{claim.job_id}:{projection_stage}",
        )
        effects.mark_applied_in_transaction(
            conn,
            claim=claim,
            stage=projection_stage,
            request_hash=request_hash,
            result=result,
        )
        return result

    return db.run_in_transaction(apply_effect, mode="IMMEDIATE")


def recover_persisted_broadcast_jobs(
    db: Any,
    ai: Any,
    *,
    dispatcher: DataCenterBroadcastDispatcher,
    failed_retry_after_seconds: float = 30.0,
    limit: int = 100,
    authorized_sandbox_id: str | None = None,
    authorized_organization_id: str | None = None,
) -> dict[str, list[str]]:
    """Schedule replay-safe durable branches left behind by a crashed process.

    This is a one-shot startup primitive.  The database claim remains the
    authority, so multiple app instances may scan the same rows without sharing
    a business side effect.  Narrative owns both a prepared local effect and a
    cloud operation receipt, so it can be reconciled safely.  Other branches
    stay blocked until they have equivalent atomic contracts.
    """

    from app.services import data_center_broadcast_jobs as jobs

    ensure_accepting = getattr(dispatcher, "ensure_accepting", None)
    if callable(ensure_accepting):
        ensure_accepting()
    scan = jobs.scan_recoverable_jobs(
        db,
        failed_retry_after_seconds=failed_retry_after_seconds,
        limit=limit,
        authorized_sandbox_id=authorized_sandbox_id,
        authorized_organization_id=authorized_organization_id,
    )
    submissions: list[tuple[str, str, Any, tuple[Any, ...]]] = []
    scheduled: list[str] = []
    blocked: list[str] = []
    for candidate in scan.candidates:
        # Until a branch persists a prepared effect and commits its business
        # writes together with an applied receipt, replay after a process crash
        # is not safe.  Thoughts crosses an unreceipted HTTP boundary; verify is
        # a multi-stage local writer.  Keep both fail-closed rather than
        # converting "scheduled again" into duplicate user-visible effects.
        if candidate.branch in {"thoughts", "verify"}:
            blocked.append(candidate.job_id)
            logger.error(
                "[broadcast recovery] blocked non-idempotent HTTP replay job=%s branch=%s",
                candidate.job_id,
                candidate.branch,
            )
            continue
        if candidate.branch == "portrait":
            target = _bg_portrait_build
            target_args = (
                db,
                ai,
                candidate.scope.client_id,
                candidate.scope.source_scope,
            )
        elif candidate.branch == "narrative":
            if not dispatcher.backend_base_url:
                blocked.append(candidate.job_id)
                logger.error(
                    "[broadcast recovery] held narrative job without an "
                    "app-owned backend URL job=%s",
                    candidate.job_id,
                )
                continue
            target = _bg_regen_narrative
            target_args = (
                candidate.scope.client_id,
                candidate.scope.source_scope,
                dispatcher.backend_base_url,
                candidate.job_id,
            )
        else:  # decoder whitelist and this reconstruction whitelist must agree
            blocked.append(candidate.job_id)
            continue
        submissions.append(
            (
                candidate.branch,
                candidate.scope.client_id,
                _run_persisted_branch,
                (
                    db,
                    candidate.scope,
                    candidate.job_id,
                    dispatcher.lease_owner,
                    candidate.expected_fencing_token,
                    candidate.branch,
                    target,
                    target_args,
                ),
            )
        )
        scheduled.append(candidate.job_id)

    if submissions:
        dispatcher.submit_batch(submissions)
    invalid = [job_id for job_id, _reason in scan.invalid]
    for job_id, reason in scan.invalid:
        logger.error(
            "[broadcast recovery] rejected invalid durable envelope job=%s error=%s",
            job_id,
            reason,
        )
    return {"scheduled": scheduled, "blocked": blocked, "invalid": invalid}


# ─── L1: 同步操作 ────────────────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _enqueue_analysis_job(db: Any, client_id: str, scope: str) -> None:
    """复用 analysis_center.create_analysis_job, dedupe_key 保证短时间内不重复."""
    from app.models import AnalysisJobCreatePayload
    from app.services.analysis_center import create_analysis_job

    create_analysis_job(
        db,
        AnalysisJobCreatePayload(
            jobType="strategy_pack",
            clientId=client_id,
            scopeType="client",
            scopeId=client_id,
            priority="normal",
            triggerType="auto",
            question=f"auto:{scope}",
            intentProfile="client_overview",
        ),
        source_snapshot={
            "clientId": client_id,
            "scopeType": "client",
            "scopeId": client_id,
            "triggerType": "auto",
            "reason": scope,
        },
    )


def _mark_narrative_stale(db: Any, client_id: str, scope: str, now_iso: str) -> None:
    """标 narrative 过期. PK=client_id, ON CONFLICT 覆盖 marked_at."""
    db.execute(
        """INSERT INTO narrative_stale_signals (client_id, marked_at, last_doc_title, reason)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(client_id) DO UPDATE SET
             marked_at=excluded.marked_at,
             reason=excluded.reason""",
        (client_id, now_iso, "", scope),
    )


# ─── L2: 后台 LLM 操作 ───────────────────────────────────────────────────────

def _bg_portrait_build(db: Any, ai: Any, client_id: str, scope: str) -> None:
    """后台跑 portrait_build, 生成 relations/risk_signals/commitments (source=ai_inferred).

    用 per-client 写锁串行化, 避免跟 _bg_regen_narrative / _bg_self_verify 并发写冲突.
    """
    write_lock = _get_client_write_lock(client_id)
    if not write_lock.acquire(blocking=True, timeout=300.0):
        raise RuntimeError(f"portrait write lock timeout for client {client_id}")
    try:
        from app.services.project_portrait_builder import (
            backfill_task_glossary_links,
            build_portrait,
        )
        # 门槛:atomic_facts ≥ 10
        atomic_count = int(db.scalar(
            "SELECT COUNT(*) AS n FROM atomic_facts WHERE client_id = ? AND status = 'active'",
            (client_id,),
        ) or 0)
        if atomic_count < 10:
            logger.info(
                "[broadcast bg portrait] skip client=%s atomic=%d<10",
                client_id, atomic_count,
            )
            return
        backfill_task_glossary_links(db, client_id)
        result = build_portrait(db, ai, client_id)
        result_status = str(result.get("status") if isinstance(result, dict) else "")
        if result_status != "ok":
            detail = str(result.get("error") if isinstance(result, dict) else result)[:300]
            raise RuntimeError(
                f"portrait build semantic failure: {result_status or 'invalid_result'}: {detail}"
            )
        logger.info(
            "[broadcast bg portrait] client=%s scope=%s status=%s rels=%d risks=%d commits=%d",
            client_id, scope,
            result.get("status"),
            result.get("relations", 0),
            result.get("risk_signals", 0),
            result.get("commitments", 0),
        )
    except Exception:  # noqa: BLE001
        logger.exception("[broadcast bg portrait] failed client=%s", client_id)
        raise
    finally:
        write_lock.release()


def _require_backend_base_url(backend_base_url: str | None) -> str:
    """Accept only an explicit loopback HTTP origin owned by the desktop app.

    This is deliberately URL validation only.  Proving that the process on the
    accepted port is this exact app instance requires a separately frozen
    instance-attestation contract and remains a strict red gate.
    """

    normalized = str(backend_base_url or "").strip().rstrip("/")
    if not normalized:
        raise RuntimeError(
            "data-center broadcast requires the app-owned backend base URL"
        )
    try:
        parsed = urllib.parse.urlsplit(normalized)
        host = parsed.hostname or ""
        port = parsed.port
        address = ipaddress.ip_address(host)
    except (ValueError, TypeError) as exc:
        raise RuntimeError(
            "data-center broadcast backend URL must be an explicit loopback HTTP origin"
        ) from exc
    if (
        parsed.scheme.lower() != "http"
        or not address.is_loopback
        or port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError(
            "data-center broadcast backend URL must be an explicit loopback HTTP origin"
        )
    return normalized


def _attest_instance_challenge(secret: str, challenge: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        challenge.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _instance_request_proof(backend_base_url: str) -> tuple[str, str]:
    with _INSTANCE_SECRETS_LOCK:
        secret = _INSTANCE_SECRETS.get(backend_base_url)
    if not secret:
        raise RuntimeError("backend instance attestation secret is not registered")
    challenge = secrets.token_hex(24)
    return challenge, _attest_instance_challenge(secret, challenge)


def _verify_instance_response(response: Any, expected: str) -> None:
    headers = getattr(response, "headers", None)
    actual = str(headers.get(_INSTANCE_ATTESTATION_HEADER, "") if headers else "")
    if not actual or not hmac.compare_digest(actual, expected):
        raise RuntimeError("backend instance attestation failed")


def wait_for_backend_instance_ready(
    dispatcher: DataCenterBroadcastDispatcher,
    stop_event: Any,
    *,
    timeout_seconds: float = 30.0,
    poll_interval_seconds: float = 0.1,
) -> bool:
    """Wait until the app-owned loopback server is accepting attested requests.

    FastAPI startup hooks run before Uvicorn begins listening.  Durable
    narrative recovery calls back into this same process, so scheduling it
    directly from the startup hook turns an ordinary restart into a false
    connection-refused failure.  This readiness fence runs in the app-owned
    background thread and never claims a durable job before the exact process
    generation answers the attestation challenge.
    """

    backend_base_url = dispatcher.backend_base_url
    if not backend_base_url:
        return False
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while time.monotonic() < deadline:
        if stop_event.is_set():
            return False
        challenge, expected_attestation = _instance_request_proof(
            backend_base_url
        )
        request = urllib.request.Request(
            f"{backend_base_url}/api/v1/system/health",
            headers={_INSTANCE_CHALLENGE_HEADER: challenge},
            method="GET",
        )
        try:
            with urllib.request.urlopen(
                request,
                timeout=min(0.5, max(0.05, deadline - time.monotonic())),
            ) as response:
                _verify_instance_response(response, expected_attestation)
                status = int(getattr(response, "status", 200) or 200)
                if 200 <= status < 300:
                    return True
        except Exception:  # noqa: BLE001
            # The expected startup state is connection-refused until Uvicorn
            # starts listening.  Authentication or transport failures remain
            # fail-closed and are retried only within this bounded window.
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if stop_event.wait(timeout=min(max(0.01, poll_interval_seconds), remaining)):
            return False
    return False


def _bg_regen_narrative(
    client_id: str,
    scope: str,
    backend_base_url: str | None,
    operation_id: str | None = None,
    job_id: str | None = None,
    lease_owner: str | None = None,
    fencing_token: int | None = None,
) -> None:
    """后台调本机 /narrative/regenerate. 内部跑 collect → LLM 生成 6 维度 → POST 云端持久化."""
    backend_base_url = _require_backend_base_url(backend_base_url)
    challenge, expected_attestation = _instance_request_proof(backend_base_url)
    url = f"{backend_base_url}/api/v1/clients/{client_id}/narrative/regenerate"
    request_payload: dict[str, Any] = {
        "trigger": f"broadcast_{scope}",
        "force": True,
    }
    if operation_id:
        request_payload["operationId"] = str(operation_id)
    durable_identity = None
    if any(value is not None for value in (job_id, lease_owner, fencing_token)):
        if (
            not job_id
            or not lease_owner
            or fencing_token is None
            or str(operation_id or "") != str(job_id)
        ):
            raise RuntimeError("durable narrative callback authority is incomplete")
        durable_identity = {
            "jobId": str(job_id),
            "leaseOwner": str(lease_owner),
            "fencingToken": int(fencing_token),
        }
        request_payload["durableJob"] = durable_identity
    body = _json.dumps(request_payload).encode("utf-8")
    try:
        headers = {
            "Content-Type": "application/json",
            _INSTANCE_CHALLENGE_HEADER: challenge,
        }
        if durable_identity is not None:
            from app.services import data_center_narrative_effect as narrative_effect

            with _INSTANCE_SECRETS_LOCK:
                instance_secret = _INSTANCE_SECRETS.get(backend_base_url, "")
            headers[narrative_effect.AUTHORITY_SIGNATURE_HEADER] = (
                narrative_effect.authority_signature(
                    instance_secret,
                    client_id=client_id,
                    job_id=str(job_id),
                    lease_owner=str(lease_owner),
                    fencing_token=int(fencing_token),
                    operation_id=str(operation_id),
                )
            )
        req = urllib.request.Request(
            url, data=body,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=180.0) as resp:
            _verify_instance_response(resp, expected_attestation)
            payload = _json.loads(resp.read().decode("utf-8"))
            if operation_id:
                cloud_error = str(payload.get("_cloudIngestError") or "").strip()
                try:
                    committed_rev = int(payload.get("rev") or 0)
                except (TypeError, ValueError):
                    committed_rev = 0
                if cloud_error or committed_rev <= 0:
                    raise RuntimeError(
                        "narrative remote publication not committed: "
                        + (cloud_error[:240] or "missing authoritative revision")
                    )
            logger.info(
                "[broadcast bg narrative] client=%s rev=%s dims=%d scope=%s",
                client_id,
                payload.get("rev"),
                len(payload.get("dimensions") or []),
                scope,
            )
    except urllib.error.HTTPError as exc:
        logger.warning(
            "[broadcast bg narrative] http %s for client=%s: %s",
            exc.code, client_id, exc.reason,
        )
        raise
    except Exception:  # noqa: BLE001
        logger.exception("[broadcast bg narrative] failed client=%s", client_id)
        raise


def _bg_self_verify(db: Any, ai: Any, client_id: str) -> None:
    """后台跑 AI 自校验 (canonical + entity cluster + contradictions).

    用 per-client 写锁串行化, 避免跟 portrait/narrative 同时改 atomic_facts/entities.
    """
    write_lock = _get_client_write_lock(client_id)
    if not write_lock.acquire(blocking=True, timeout=300.0):
        raise RuntimeError(f"self-verify write lock timeout for client {client_id}")
    try:
        from app.services.data_center_self_verify import run_self_verify
        result = run_self_verify(db, ai, client_id)
        if not isinstance(result, dict):
            raise RuntimeError("self-verify semantic failure: invalid result")
        semantic_errors = {
            str(stage): str(stage_result.get("error") or "")
            for stage, stage_result in result.items()
            if isinstance(stage_result, dict) and stage_result.get("error")
        }
        if semantic_errors:
            raise RuntimeError(
                "self-verify semantic failure: "
                + "; ".join(
                    f"{stage}={error[:160]}" for stage, error in semantic_errors.items()
                )
            )
        logger.info(
            "[broadcast bg self_verify] client=%s result=%s",
            client_id, result,
        )
    except Exception:  # noqa: BLE001
        logger.exception("[broadcast bg self_verify] failed client=%s", client_id)
        raise
    finally:
        write_lock.release()


def _bg_refresh_thoughts(client_id: str, backend_base_url: str | None) -> None:
    """后台调本机 /strategic/thoughts/refresh."""
    backend_base_url = _require_backend_base_url(backend_base_url)
    challenge, expected_attestation = _instance_request_proof(backend_base_url)
    url = f"{backend_base_url}/api/v1/strategic/thoughts/refresh"
    body = _json.dumps({"clientId": client_id, "limit": 8}).encode("utf-8")
    try:
        req = urllib.request.Request(
            url, data=body,
            headers={
                "Content-Type": "application/json",
                _INSTANCE_CHALLENGE_HEADER: challenge,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=180.0) as resp:
            _verify_instance_response(resp, expected_attestation)
            payload = _json.loads(resp.read().decode("utf-8"))
            logger.info(
                "[broadcast bg thoughts] client=%s thoughts=%d",
                client_id, len(payload.get("items") or []),
            )
    except urllib.error.HTTPError as exc:
        logger.warning(
            "[broadcast bg thoughts] http %s for client=%s: %s",
            exc.code, client_id, exc.reason,
        )
        raise
    except Exception:  # noqa: BLE001
        logger.exception("[broadcast bg thoughts] failed client=%s", client_id)
        raise
