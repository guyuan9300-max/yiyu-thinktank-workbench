"""data_center_broadcast 的第二批生命周期红门。

这些测试只锁定进程内已经可以确定的安全合同：四条 L2/L3 派生链必须由
app-owned owner 统一接收、可观察，并受同一个 shutdown fence 约束。跨进程
租约和持久回执尚无已冻结实现，因此保留为 strict xfail，不能用进程内 throttle
冒充通过。
"""

from __future__ import annotations

import ast
import inspect
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from app.services import data_center_broadcast as broadcast
from app.services.background_work_registry import BackgroundWorkRegistry


BRANCH_TOKENS = ("portrait", "narrative", "thoughts", "verify")


class _AtomicL1TestDB:
    """广播要求的最小 DB 合同；L1 helper 在本文件中均被静音。"""

    @staticmethod
    def run_in_transaction(callback: Callable[[object], Any]) -> Any:
        return callback(object())


def _silence_l1(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broadcast, "_enqueue_analysis_job", lambda *_args: None)
    monkeypatch.setattr(broadcast, "_mark_narrative_stale", lambda *_args: None)


def _make_dispatcher(registry: BackgroundWorkRegistry, *, max_workers: int = 2) -> Any:
    """发现受 app owner 管理的 dispatcher；接口不存在时给出明确红门。"""

    dispatcher_type = getattr(broadcast, "DataCenterBroadcastDispatcher", None)
    if dispatcher_type is not None:
        for args, kwargs in (
            ((registry,), {"max_workers": max_workers}),
            ((), {"background_work_registry": registry, "max_workers": max_workers}),
            ((), {"work_registry": registry, "max_workers": max_workers}),
            ((registry,), {}),
        ):
            try:
                return dispatcher_type(*args, **kwargs)
            except TypeError:
                continue

    factory = getattr(broadcast, "create_data_center_broadcast_dispatcher", None)
    if factory is not None:
        for kwargs in (
            {"background_work_registry": registry, "max_workers": max_workers},
            {"work_registry": registry, "max_workers": max_workers},
        ):
            try:
                return factory(**kwargs)
            except TypeError:
                continue

    pytest.fail(
        "data_center_broadcast 缺少 app-owned DataCenterBroadcastDispatcher；"
        "四条派生链仍没有统一 owner、shutdown fence 和任务级快照"
    )


def _broadcast_with_owner(
    dispatcher: Any,
    *,
    client_id: str,
    sync_portrait: bool,
    sync_narrative: bool,
    sync_thoughts: bool,
    sync_self_verify: bool,
) -> dict[str, Any]:
    """兼容有限的参数命名，但拒绝模块全局 owner。"""

    parameters = inspect.signature(broadcast.broadcast_data_changed).parameters
    owner_name = next(
        (
            name
            for name in (
                "dispatcher",
                "background_work_dispatcher",
                "background_work_registry",
                "work_registry",
                "registry",
            )
            if name in parameters
        ),
        None,
    )
    assert owner_name is not None, (
        "broadcast_data_changed 必须显式接收 app-owned dispatcher/registry；"
        "不得使用模块全局 registry，也不得继续创建裸线程"
    )
    result = broadcast.broadcast_data_changed(
        _AtomicL1TestDB(),
        object(),
        client_id=client_id,
        scope="lifecycle_gate",
        sync_portrait=sync_portrait,
        sync_narrative=sync_narrative,
        sync_thoughts=sync_thoughts,
        sync_self_verify=sync_self_verify,
        **{owner_name: dispatcher},
    )
    assert isinstance(result, dict)
    return result


def _snapshot_text(dispatcher: Any, registry: BackgroundWorkRegistry) -> str:
    snapshots: list[Any] = []
    for owner in (dispatcher, registry):
        snapshot = getattr(owner, "snapshot", None)
        if callable(snapshot):
            snapshots.append(snapshot())
    return repr(snapshots).lower()


def _wait_until(predicate: Callable[[], bool], timeout: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_four_derived_branches_do_not_create_bare_threads() -> None:
    """C7：四条支线必须收口，不能把 Thread 换个位置继续织蜘蛛网。"""

    tree = ast.parse(inspect.getsource(broadcast))
    direct_thread_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "threading"
        and node.func.attr == "Thread"
    ]
    assert direct_thread_calls == [], (
        "data_center_broadcast 仍直接创建 threading.Thread："
        f"发现 {len(direct_thread_calls)} 处"
    )


def test_shutdown_fence_rejects_late_broadcast_without_consuming_throttle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C7：shutdown 一开始，四条新扩散均不得虚报 queued 或吃掉 throttle。"""

    _silence_l1(monkeypatch)
    broadcast.reset_throttle()
    registry = BackgroundWorkRegistry()
    dispatcher = _make_dispatcher(registry)
    worker_entered = threading.Event()
    shutdown_started = threading.Event()
    release_worker = threading.Event()
    shutdown_done = threading.Event()

    def hold_shutdown(stop_event: threading.Event) -> None:
        worker_entered.set()
        assert stop_event.wait(timeout=1.0)
        shutdown_started.set()
        assert release_worker.wait(timeout=2.0)

    registry.start_thread("broadcast-shutdown-barrier", hold_shutdown)
    assert worker_entered.wait(timeout=1.0)

    def shutdown() -> None:
        registry.stop_and_join(join_timeout_seconds=2.0)
        shutdown_done.set()

    closer = threading.Thread(target=shutdown, name="broadcast-shutdown-fence")
    closer.start()
    assert shutdown_started.wait(timeout=1.0)
    assert not shutdown_done.is_set()
    throttle_before = dict(broadcast._THROTTLE_STATE)

    try:
        try:
            result = _broadcast_with_owner(
                dispatcher,
                client_id="client-after-shutdown",
                sync_portrait=True,
                sync_narrative=True,
                sync_thoughts=True,
                sync_self_verify=True,
            )
        except RuntimeError as exc:
            assert "shutting down" in str(exc).lower()
        else:
            queued = [
                item
                for item in result.get("triggered", [])
                if str(item).endswith("_queued")
            ]
            assert queued == []
            assert any(
                "shutdown" in str(item).lower()
                for item in result.get("skipped", [])
            )

        assert broadcast._THROTTLE_STATE == throttle_before
    finally:
        release_worker.set()
        closer.join(timeout=2.0)
    assert shutdown_done.is_set()


@pytest.mark.parametrize(
    ("branch_name", "branch_attr", "flags"),
    (
        (
            "portrait",
            "_bg_portrait_build",
            dict(
                sync_portrait=True,
                sync_narrative=False,
                sync_thoughts=False,
                sync_self_verify=False,
            ),
        ),
        (
            "verify",
            "_bg_self_verify",
            dict(
                sync_portrait=False,
                sync_narrative=False,
                sync_thoughts=False,
                sync_self_verify=True,
            ),
        ),
    ),
)
def test_accepted_db_branch_finishes_before_database_close(
    monkeypatch: pytest.MonkeyPatch,
    branch_name: str,
    branch_attr: str,
    flags: dict[str, bool],
) -> None:
    """已接受的 portrait/self_verify 必须被 join，DB close 不能抢跑。"""

    _silence_l1(monkeypatch)
    broadcast.reset_throttle()
    registry = BackgroundWorkRegistry()
    dispatcher = _make_dispatcher(registry, max_workers=1)
    entered = threading.Event()
    release = threading.Event()
    shutdown_done = threading.Event()
    db_closed = threading.Event()
    writes: list[str] = []

    def db_work(*_args: Any) -> None:
        entered.set()
        assert release.wait(timeout=3.0)
        assert not db_closed.is_set(), "派生写入发生在 DB close 之后"
        writes.append(branch_name)

    monkeypatch.setattr(broadcast, branch_attr, db_work)
    _broadcast_with_owner(dispatcher, client_id=f"client-{branch_name}", **flags)
    assert entered.wait(timeout=1.0)

    def shutdown() -> None:
        registry.stop_and_join(join_timeout_seconds=2.0)
        shutdown_done.set()

    closer = threading.Thread(target=shutdown, name=f"gate-close-{branch_name}")
    closer.start()
    time.sleep(0.05)
    assert not shutdown_done.is_set(), "shutdown 未等待已接受的数据库工作"
    release.set()
    closer.join(timeout=2.0)
    assert shutdown_done.is_set()
    db_closed.set()
    assert writes == [branch_name]
    assert "running" not in _snapshot_text(dispatcher, registry)


def test_four_branches_are_visible_in_one_app_owned_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """四条卫星支线必须在同一 app owner 的任务级快照中可观察。"""

    _silence_l1(monkeypatch)
    broadcast.reset_throttle()
    registry = BackgroundWorkRegistry()
    dispatcher = _make_dispatcher(registry, max_workers=4)
    release = threading.Event()

    def block(*_args: Any) -> None:
        release.wait(timeout=3.0)

    for attr in (
        "_bg_portrait_build",
        "_bg_regen_narrative",
        "_bg_refresh_thoughts",
        "_bg_self_verify",
    ):
        monkeypatch.setattr(broadcast, attr, block)

    _broadcast_with_owner(
        dispatcher,
        client_id="client-observable",
        sync_portrait=True,
        sync_narrative=True,
        sync_thoughts=True,
        sync_self_verify=True,
    )
    try:
        assert _wait_until(
            lambda: all(
                token in _snapshot_text(dispatcher, registry)
                for token in BRANCH_TOKENS
            )
        ), "统一快照没有同时暴露 portrait/narrative/thoughts/verify 四分支"
    finally:
        release.set()
        registry.stop_and_join(join_timeout_seconds=2.0)


def test_shutdown_cancels_queued_derived_work_without_fake_running_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C3/C7：有界 dispatcher 的排队项需取消，快照不得遗留 queued/running。"""

    _silence_l1(monkeypatch)
    broadcast.reset_throttle()
    registry = BackgroundWorkRegistry()
    dispatcher = _make_dispatcher(registry, max_workers=1)
    release = threading.Event()
    entered_clients: set[str] = set()
    entered_lock = threading.Lock()

    def block(_db: Any, _ai: Any, client_id: str) -> None:
        with entered_lock:
            entered_clients.add(client_id)
        release.wait(timeout=3.0)

    monkeypatch.setattr(broadcast, "_bg_self_verify", block)
    for index in range(32):
        _broadcast_with_owner(
            dispatcher,
            client_id=f"queued-client-{index:02d}",
            sync_portrait=False,
            sync_narrative=False,
            sync_thoughts=False,
            sync_self_verify=True,
        )

    assert _wait_until(lambda: len(entered_clients) >= 1)
    before = _snapshot_text(dispatcher, registry)
    assert "queued" in before, "dispatcher 未暴露排队状态，无法证明取消语义"

    shutdown_done = threading.Event()

    def shutdown() -> None:
        registry.stop_and_join(join_timeout_seconds=2.0)
        shutdown_done.set()

    closer = threading.Thread(target=shutdown, name="gate-close-queued-derived")
    closer.start()
    time.sleep(0.05)
    assert not shutdown_done.is_set()
    release.set()
    closer.join(timeout=2.0)
    assert shutdown_done.is_set()

    after = _snapshot_text(dispatcher, registry)
    assert "queued" not in after
    assert "running" not in after
    assert "canceled" in after or "cancelled" in after
    assert len(entered_clients) < 32, "所谓有界 dispatcher 实际启动了全部工作"


def test_in_memory_throttle_is_explicitly_not_restart_idempotency() -> None:
    """进程内事实：重启等价的状态清空会重新放行，不能据此宣布 C1/C3 PASS。"""

    assert not hasattr(broadcast, "_claim_throttle")
    broadcast.reset_throttle()
    assert broadcast._claim_throttle_token(
        "same-client", "portrait_build", 60.0, "scope-a"
    ) is not None
    assert broadcast._claim_throttle_token(
        "same-client", "portrait_build", 60.0, "scope-a"
    ) is None

    # 模拟进程重启后的模块内存丢失；第三次放行正是“非持久幂等”的证据。
    broadcast.reset_throttle()
    assert broadcast._claim_throttle_token(
        "same-client", "portrait_build", 60.0, "scope-a"
    ) is not None


def test_restart_reuses_persisted_job_receipt_instead_of_rerunning() -> None:
    parameters = inspect.signature(broadcast.broadcast_data_changed).parameters
    assert "job_id" in parameters and "idempotency_key" in parameters


def test_cross_process_lease_and_fencing_contract_is_explicit() -> None:
    parameters = inspect.signature(broadcast.broadcast_data_changed).parameters
    assert {"lease_owner", "fencing_token", "checkpoint"}.issubset(parameters)
