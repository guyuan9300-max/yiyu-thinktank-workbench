"""数据中心广播的独立反对组 P0 红门。

本文件曾用 ``strict xfail`` 锁住已证实的反例；每一道门只有在动态对抗证据
成立后才移除标记：

* 缺陷仍在时，pytest 必须明确显示 XFAIL；
* 仅当业务不变量真正成立时，测试才会 XPASS，而 strict=True 会让测试套件
  继续失败，要求维护者阅读证据、复核实现并显式解除红门；
* 不允许用“函数返回了”“按钮有响应”替代后台任务真实成功。

这些测试只连接临时 SQLite，不调用真实外网，也不修改 Schema/API。
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import pytest

from app.db import Database
from app.services import data_center_broadcast as broadcast
from app.services import data_center_self_verify
from app.services import smart_file_import
from app.services.background_work_registry import BackgroundWorkRegistry


def _wait_for_terminal_status(
    dispatcher: broadcast.DataCenterBroadcastDispatcher,
    *,
    timeout: float = 1.0,
) -> dict[str, str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        tasks = dispatcher.snapshot()
        if len(tasks) == 1:
            task = next(iter(tasks.values()))
            if task["status"] in {"completed", "failed", "canceled"}:
                return task
        time.sleep(0.005)
    pytest.fail(f"后台任务未在期限内进入终态: {dispatcher.snapshot()!r}")


class _ExplodingDB:
    def scalar(self, *_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("反对组注入的数据库失败")


class _FakeHttpResponse:
    """能返回业务 JSON，但没有任何本应用实例身份证明。"""

    headers: dict[str, str] = {}

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps({"rev": 1, "dimensions": [], "items": []}).encode()


def _raise_network_failure(*_args: Any, **_kwargs: Any) -> Any:
    raise ConnectionRefusedError("反对组注入的网络失败")


def _raise_verify_failure(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("反对组注入的自校验失败")


@dataclass(frozen=True)
class _HelperCase:
    branch: str
    target: Callable[..., Any]
    args_factory: Callable[[], tuple[Any, ...]]
    patch_kind: str


_HELPER_CASES = (
    _HelperCase(
        branch="portrait",
        target=broadcast._bg_portrait_build,
        args_factory=lambda: (_ExplodingDB(), object(), "helper-client", "gate"),
        patch_kind="none",
    ),
    _HelperCase(
        branch="narrative",
        target=broadcast._bg_regen_narrative,
        args_factory=lambda: (
            "helper-client",
            "gate",
            "http://127.0.0.1:47831",
        ),
        patch_kind="network",
    ),
    _HelperCase(
        branch="thoughts",
        target=broadcast._bg_refresh_thoughts,
        args_factory=lambda: ("helper-client", "http://127.0.0.1:47831"),
        patch_kind="network",
    ),
    _HelperCase(
        branch="verify",
        target=broadcast._bg_self_verify,
        args_factory=lambda: (object(), object(), "helper-client"),
        patch_kind="verify",
    ),
)


@pytest.mark.parametrize("case", _HELPER_CASES, ids=lambda case: case.branch)
def test_helper_failure_must_be_registry_failed_not_completed(
    monkeypatch: pytest.MonkeyPatch,
    case: _HelperCase,
) -> None:
    """真实执行失败必须穿透 helper，进入统一任务账本的 failed 状态。"""

    if case.patch_kind == "network":
        monkeypatch.setattr(broadcast.urllib.request, "urlopen", _raise_network_failure)
    elif case.patch_kind == "verify":
        monkeypatch.setattr(
            data_center_self_verify,
            "run_self_verify",
            _raise_verify_failure,
        )

    registry = BackgroundWorkRegistry()
    dispatcher = broadcast.DataCenterBroadcastDispatcher(registry, max_workers=1)
    try:
        dispatcher.submit(case.branch, "helper-client", case.target, *case.args_factory())
        task = _wait_for_terminal_status(dispatcher)
        assert task["status"] == "failed", (
            "helper 的真实失败被错误记成成功；"
            f"branch={case.branch}, task={task!r}"
        )
        assert task["error"], "failed 任务必须留下可诊断错误"
    finally:
        registry.stop_and_join(join_timeout_seconds=1.0)


def test_one_broadcast_cannot_leave_untracked_half_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """失败返回只能是零副作用；否则必须有可恢复的持久操作回执。

    当前合同没有持久 operation receipt，因此本红门采用更严格且可证明的零副作用
    分支。未来若冻结了持久回执，可把断言升级为“零副作用或可恢复回执”。
    """

    broadcast.reset_throttle()
    l1_effects: list[str] = []
    monkeypatch.setattr(
        broadcast,
        "_enqueue_analysis_job",
        lambda *_args: l1_effects.append("analysis"),
    )
    monkeypatch.setattr(
        broadcast,
        "_mark_narrative_stale",
        lambda *_args: l1_effects.append("narrative_stale"),
    )
    branch_effects: list[str] = []
    monkeypatch.setattr(
        broadcast,
        "_bg_portrait_build",
        lambda *_args: branch_effects.append("portrait"),
    )
    monkeypatch.setattr(
        broadcast,
        "_bg_regen_narrative",
        lambda *_args: branch_effects.append("narrative"),
    )

    registry = BackgroundWorkRegistry()
    dispatcher = broadcast.DataCenterBroadcastDispatcher(
        registry,
        max_workers=2,
        backend_base_url="http://127.0.0.1:47831",
    )
    executor = registry._executors[dispatcher._EXECUTOR_NAME].executor
    real_submit = executor.submit
    submit_calls = 0

    def reject_second_submit(*args: Any, **kwargs: Any) -> Any:
        nonlocal submit_calls
        submit_calls += 1
        if submit_calls == 2:
            raise RuntimeError("反对组注入：shutdown-between-branches")
        return real_submit(*args, **kwargs)

    monkeypatch.setattr(executor, "submit", reject_second_submit)
    try:
        with pytest.raises(RuntimeError, match="shutdown-between-branches"):
            broadcast.broadcast_data_changed(
                object(),
                object(),
                dispatcher=dispatcher,
                client_id="half-completion-client",
                scope="adversarial-half-completion",
                sync_portrait=True,
                sync_narrative=True,
                sync_thoughts=False,
                sync_self_verify=False,
            )

        assert l1_effects == [], f"广播失败前已经写入 L1: {l1_effects!r}"
        assert branch_effects == [], (
            "广播失败前已经执行部分派生支线，且没有持久恢复回执: "
            f"{branch_effects!r}"
        )
        assert dispatcher.snapshot() == {}, "拒绝的批次仍留在任务快照中"
        assert not any(
            key[0] == "half-completion-client"
            for key in broadcast._THROTTLE_STATE
        ), "拒绝的批次没有释放全部 throttle token"
    finally:
        registry.stop_and_join(join_timeout_seconds=1.0)


def _call_mentions_name(call: ast.Call, name: str) -> bool:
    return any(
        isinstance(node, ast.Name) and node.id == name
        for value in (*call.args, *(keyword.value for keyword in call.keywords))
        for node in ast.walk(value)
    )


def test_smart_import_must_not_launch_legacy_ingest_before_persistent_activation() -> None:
    """持久派发未冻结时，commit 不得恢复旧的进程内父 ingest。"""

    tree = ast.parse(inspect.getsource(smart_file_import.commit_session))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]

    direct_thread_calls = [
        call
        for call in calls
        if (
            isinstance(call.func, ast.Name)
            and call.func.id == "Thread"
        )
        or (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "Thread"
        )
    ]
    legacy_owner_submissions = [
        call
        for call in calls
        if isinstance(call.func, ast.Attribute)
        and call.func.attr in {"start_thread", "submit_owned", "submit"}
        and _call_mentions_name(call, "_bg_ingest_files")
    ]

    assert direct_thread_calls == [], "commit_session 仍直接构造 Thread"
    assert legacy_owner_submissions == [], (
        "统一激活和持久派发尚未冻结时，不得再提交 _bg_ingest_files；"
        f"实际找到 {len(legacy_owner_submissions)} 个"
    )
    assert "SmartImportActivationUnavailable" in inspect.getsource(
        smart_file_import.commit_session
    )


@pytest.mark.parametrize(
    "invalid_url",
    (
        "https://wrong.example.invalid/base",
        "file:///tmp/not-a-backend",
        "http://0.0.0.0:47831",
        "http://192.0.2.10:47831",
    ),
)
def test_backend_url_rejects_non_loopback_or_non_http_target(invalid_url: str) -> None:
    """应用内回调只能指向明确的本机 HTTP 实例，不能任意出网。"""

    with pytest.raises(RuntimeError, match="backend|loopback|instance|URL"):
        broadcast._require_backend_base_url(invalid_url)


def test_http_200_without_app_instance_attestation_must_fail_registry_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端口可变不等于实例可信；无实例凭证的 200 响应必须被拒绝。"""

    monkeypatch.setattr(
        broadcast.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: _FakeHttpResponse(),
    )
    registry = BackgroundWorkRegistry()
    dispatcher = broadcast.DataCenterBroadcastDispatcher(
        registry,
        max_workers=1,
        backend_base_url="http://127.0.0.1:47831",
    )
    try:
        dispatcher.submit(
            "narrative",
            "identity-client",
            broadcast._bg_regen_narrative,
            "identity-client",
            "identity-gate",
            dispatcher.backend_base_url,
        )
        task = _wait_for_terminal_status(dispatcher)
        assert task["status"] == "failed", (
            "没有应用实例身份证明的 HTTP 200 被错误当成成功: "
            f"{task!r}"
        )
        assert any(
            token in task["error"].lower()
            for token in ("identity", "instance", "attest", "token", "身份")
        ), f"失败原因没有指出实例身份问题: {task!r}"
    finally:
        registry.stop_and_join(join_timeout_seconds=1.0)


def test_same_operation_is_claimed_by_only_one_process(tmp_path: Path) -> None:
    """两个完整广播进程可同时入场，但持久权威只执行一次业务副作用。"""

    assert not hasattr(broadcast, "_claim_throttle")
    assert "_claim_throttle(" not in inspect.getsource(broadcast.broadcast_data_changed)

    backend_dir = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "broadcast-red-gate.db"
    model_calls_path = tmp_path / "portrait-model-calls.log"
    db = Database(db_path)
    now = "2026-07-20T00:00:00+00:00"
    db.execute(
        """INSERT INTO sandboxes(
               id, kind, name, status, organization_id, identity_state, created_at, updated_at
           ) VALUES ('sandbox-red', 'organization', 'Red', 'active',
                     'org-red', 'verified', ?, ?)""",
        (now, now),
    )
    db.execute(
        """INSERT INTO clients(
               id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
           ) VALUES ('client-red', 'sandbox-red', 'Red', '', '', '', '', '', ?, ?)""",
        (now, now),
    )
    db.conn.close()

    script = f"""
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from app.db import Database
from app.services import data_center_broadcast as b

class InlineDispatcher:
    lease_owner = f"pid:{{os.getpid()}}:red-gate"
    backend_base_url = "http://127.0.0.1:1"
    def ensure_accepting(self):
        return None
    def submit_batch(self, pending, before_start):
        before_start()
        for _branch, _client_id, target, args in pending:
            target(*args)

class DeterministicPortraitAi:
    def get_health(self):
        return SimpleNamespace(ready=True, detail="")

    def build(self, _prompt):
        fd = os.open(
            {str(model_calls_path)!r},
            os.O_APPEND | os.O_CREAT | os.O_WRONLY,
            0o600,
        )
        try:
            os.write(fd, (str(os.getpid()) + "\\n").encode("utf-8"))
        finally:
            os.close(fd)
        # Keep the winning claimant inside the real model boundary long enough
        # for the other process to contend for the same durable job.
        time.sleep(0.25)
        return {{
            "relations": [],
            "risk_signals": [{{
                "signal_kind": "delivery",
                "title": "跨进程精确一次风险",
                "description": "由当前画像持久化路径生成",
                "severity": "medium",
                "related_terms": [],
            }}],
            "commitments": [],
        }}

    def _qwen_generate(self, prompt, *_args, **_kwargs):
        return self.build(prompt)

b._enqueue_analysis_job = lambda *_args: None
b._mark_narrative_stale = lambda *_args: None
d = Database(Path({str(db_path)!r}))
gate = Path({str(tmp_path / 'start-red-broadcast')!r})
print("__READY__", flush=True)
while not gate.exists():
    time.sleep(0.01)
try:
    result = b.broadcast_data_changed(
        d, DeterministicPortraitAi(), dispatcher=InlineDispatcher(),
        client_id="client-red",
        scope="red-gate", organization_id="org-red", sandbox_id="sandbox-red",
        project_id="project-red", input_version="input-v1",
        idempotency_key="same-operation", sync_portrait=True,
        sync_narrative=False, sync_thoughts=False, sync_self_verify=False,
    )
    print(json.dumps(result, ensure_ascii=False))
finally:
    d.conn.close()
"""
    env = {
        **os.environ,
        "PYTHONPATH": str(backend_dir),
        "YIYU_DISABLE_STARTUP_WORKERS": "1",
    }
    children = []
    for _index in range(2):
        child = subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=backend_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "__READY__"
        children.append(child)
    (tmp_path / "start-red-broadcast").touch()
    payloads = []
    for child in children:
        stdout, stderr = child.communicate(timeout=20)
        assert child.returncode == 0, stderr
        payloads.append(json.loads(stdout.strip()))

    # A later retry of the identical command must converge on the same durable
    # operation without invoking the model or applying the business effect again.
    replay = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=backend_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert replay.stdout is not None
    assert replay.stdout.readline().strip() == "__READY__"
    replay_stdout, replay_stderr = replay.communicate(timeout=20)
    assert replay.returncode == 0, replay_stderr
    payloads.append(json.loads(replay_stdout.strip()))

    assert len({payload["job_id"] for payload in payloads}) == 1
    assert all("portrait_build_queued" in payload["triggered"] for payload in payloads)
    assert all("portrait_throttled" not in payload["skipped"] for payload in payloads)
    assert len(model_calls_path.read_text(encoding="utf-8").splitlines()) == 1
    checked = Database(db_path)
    job_rows = checked.fetchall(
        "SELECT status FROM knowledge_jobs WHERE job_type='data_center_broadcast_portrait_v1'"
    )
    event_rows = checked.fetchall("SELECT id FROM knowledge_job_events")
    effect_rows = checked.fetchall(
        """
        SELECT status
          FROM data_center_effect_receipts
         WHERE stage='portrait.ai_projection.v2'
        """
    )
    risk_rows = checked.fetchall(
        """
        SELECT title
          FROM risk_signals
         WHERE client_id='client-red' AND source_type='ai_inferred'
        """
    )
    assert [row["status"] for row in job_rows] == ["completed"]
    assert len(event_rows) == 1
    assert [row["status"] for row in effect_rows] == ["applied"]
    assert [row["title"] for row in risk_rows] == ["跨进程精确一次风险"]
    checked.conn.close()


class _RecordingDispatcher:
    backend_base_url = "http://127.0.0.1:47831"

    def __init__(self) -> None:
        self.accepted: list[str] = []

    def ensure_accepting(self) -> None:
        return None

    def submit(
        self,
        branch: str,
        _client_id: str,
        _target: Any,
        *_args: Any,
    ) -> None:
        self.accepted.append(branch)


@pytest.mark.parametrize(
    ("changed_field", "changed_value"),
    (
        ("organization_id", "org-b"),
        ("sandbox_id", "sandbox-b"),
        ("project_id", "project-b"),
        ("input_version", "input-v2"),
    ),
)
def test_distinct_memory_scope_or_input_version_is_not_silently_throttled(
    monkeypatch: pytest.MonkeyPatch,
    changed_field: str,
    changed_value: str,
) -> None:
    """同 client 不代表同一记忆；作用域或输入版本变化不能被静默丢弃。"""

    monkeypatch.setattr(broadcast, "_enqueue_analysis_job", lambda *_args: None)
    monkeypatch.setattr(broadcast, "_mark_narrative_stale", lambda *_args: None)
    broadcast.reset_throttle()
    dispatcher = _RecordingDispatcher()
    base_context = {
        "organization_id": "org-a",
        "sandbox_id": "sandbox-a",
        "project_id": "project-a",
        "input_version": "input-v1",
    }

    first = broadcast.broadcast_data_changed(
        object(),
        object(),
        dispatcher=dispatcher,  # type: ignore[arg-type]
        client_id="shared-client-id",
        scope="scope-isolation-gate",
        sync_portrait=True,
        sync_narrative=False,
        sync_thoughts=False,
        sync_self_verify=False,
        **base_context,
    )
    changed_context = {**base_context, changed_field: changed_value}
    second = broadcast.broadcast_data_changed(
        object(),
        object(),
        dispatcher=dispatcher,  # type: ignore[arg-type]
        client_id="shared-client-id",
        scope="scope-isolation-gate",
        sync_portrait=True,
        sync_narrative=False,
        sync_thoughts=False,
        sync_self_verify=False,
        **changed_context,
    )

    assert "portrait_build_queued" in first["triggered"]
    assert "portrait_build_queued" in second["triggered"], (
        f"{changed_field} 已变化，但第二次真实输入被 throttle 静默丢弃: {second!r}"
    )
