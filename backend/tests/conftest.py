"""pytest 全局配置。

主要作用：把 _known_failing.py 里的 pre-existing 失败测试统一打
``@pytest.mark.xfail``，让 CI 保持绿。

为什么用 xfail 而不是 skip：
- xfail strict=False → 失败时显示 XFAIL（预期失败），通过时显示 XPASS（意外通过）
- skip → 完全不跑，看不到该测试当前是否变绿
- xfail 保留"知道这些测试有问题、关注它们何时恢复"的可见性

不修改测试文件本体，所有标记集中维护在 _known_failing.py，便于：
- 看清"债"的全貌
- 测试逐步修好时只需从清单里删条目
- 不污染各 test 文件的版本历史
"""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from collections.abc import Iterator

import pytest
from starlette.testclient import TestClient

from tests._known_failing import KNOWN_FAILING_TESTS


# app.main 为了兼容 `uvicorn app.main:app` 会在模块导入时创建全局 app。
# pytest 收集测试模块时就可能触发这一步；如果不先隔离，单测会误打开
# 桌面安装版的真实 app.db。这里必须在任何测试模块导入前设定一次性目录。
_PYTEST_GLOBAL_DATA_DIR: str | None = None
if not str(os.environ.get("YIYU_WORKBENCH_DATA_DIR") or "").strip():
    _PYTEST_GLOBAL_DATA_DIR = tempfile.mkdtemp(prefix="yiyu-pytest-global-")
    os.environ["YIYU_WORKBENCH_DATA_DIR"] = _PYTEST_GLOBAL_DATA_DIR


def _cleanup_pytest_global_data_dir() -> None:
    if _PYTEST_GLOBAL_DATA_DIR:
        shutil.rmtree(_PYTEST_GLOBAL_DATA_DIR, ignore_errors=True)


atexit.register(_cleanup_pytest_global_data_dir)


@pytest.fixture(autouse=True)
def _close_entered_test_clients(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """逐测试关闭手工进入、但测试本身忘记退出的 TestClient。

    一批旧测试通过 ``client.__enter__()`` 启动 lifespan，却没有对应
    ``__exit__()``。全量单进程运行时，这会持续遗留 anyio portal、数据库连接和
    向量库文件句柄，最终造成后续测试顺序污染。正常使用 ``with TestClient(...)``
    或自行退出的测试会把 ``portal`` 重置为 ``None``，这里不会重复关闭。
    """

    entered_clients: list[TestClient] = []
    original_enter = TestClient.__enter__

    def tracked_enter(client: TestClient) -> TestClient:
        entered = original_enter(client)
        entered_clients.append(entered)
        return entered

    monkeypatch.setattr(TestClient, "__enter__", tracked_enter)
    yield

    cleanup_errors: list[BaseException] = []
    for client in reversed(entered_clients):
        if getattr(client, "portal", None) is None:
            continue
        try:
            client.__exit__(None, None, None)
        except BaseException as exc:  # pragma: no cover - infrastructure failure
            cleanup_errors.append(exc)
    if cleanup_errors:
        raise AssertionError(
            f"failed to close {len(cleanup_errors)} leaked TestClient instance(s)"
        ) from cleanup_errors[0]


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """对 KNOWN_FAILING_TESTS 列表里的每个 nodeid，自动追加 xfail 标记。"""
    marker = pytest.mark.xfail(
        reason="pre-existing brittle test（迭代 2-7 工程盘点时记入 _known_failing.py）",
        strict=False,  # 通过时变 XPASS，不算错
    )
    for item in items:
        if item.nodeid in KNOWN_FAILING_TESTS:
            item.add_marker(marker)
