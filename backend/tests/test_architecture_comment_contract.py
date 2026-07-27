"""核心高速公路模块的中文维护路牌防回退合同。

本测试不证明架构正确，只防止未来重构时把已经建立的“为什么、禁止绕行、合同入口”
一起删掉。业务正确性仍由各模块的正向、负向和真实前台验收证明。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest


SERVICES = Path(__file__).parents[1] / "app" / "services"

# 这里只冻结 P0 主路；外围模块必须按真实功能优先级逐步加入，不能用这十个文件冒充
# 全仓库 262 个服务都已完成中文注释。
CORE_HIGHWAY_MODULES = (
    "source_registry_store.py",
    "source_lifecycle.py",
    "document_source_authority.py",
    "active_queryable_authority.py",
    "import_activation_authority.py",
    "derived_projection_access.py",
    "workspace_answer_source_authority.py",
    "workspace_answer_safety.py",
    "memory_fact_authority.py",
    "strategic_context.py",
)


@pytest.mark.parametrize("module_name", CORE_HIGHWAY_MODULES)
def test_core_highway_module_keeps_chinese_maintenance_contract(module_name: str) -> None:
    source = (SERVICES / module_name).read_text(encoding="utf-8")
    docstring = ast.get_docstring(ast.parse(source)) or ""
    chinese_character_count = sum("\u4e00" <= char <= "\u9fff" for char in docstring)

    assert chinese_character_count >= 80, f"{module_name} 缺少可维护的中文模块合同"
    assert "维护导航" in docstring, f"{module_name} 没有指向统一中文维护导航"
    assert "不得" in docstring or "禁止" in docstring, f"{module_name} 没有写明禁止绕行"
    assert "合同" in docstring or "测试" in docstring, f"{module_name} 没有验收入口或未完成边界"


def test_maintenance_index_keeps_required_traceability_fields() -> None:
    repository_root = Path(__file__).parents[2]
    maintenance_card = (
        repository_root / "docs" / "数据库高速公路-核心功能中文维护卡-v1.md"
    ).read_text(encoding="utf-8")
    for required in (
        "用户得到的完整效果",
        "主要代码入口",
        "服务器权威与可重建结果",
        "不能恢复的蜘蛛网捷径",
        "当前证据状态",
        "真实前台",
        "数据库可视化蓝图",
    ):
        assert required in maintenance_card
