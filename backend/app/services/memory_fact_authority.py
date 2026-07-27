"""正式事实层的统一来源资格谓词。

``memory_facts`` 只应保存已经有业务来源、租户范围和采纳回执的正式事实。早期版本曾把
AI 助手回答再次提炼后，以 ``chat_extraction`` 写入同一张表；这些历史行缺少原始来源
版本和用户确认，不能因为“已经在事实表里”就被笔记本、增长统计或生成内容继续使用。

本模块是这条兼容隔离规则的唯一代码入口。所有读取正式事实的功能都必须复用
``formal_memory_fact_source_predicate``；需要审计历史污染时则应显式读取原始表，并在
界面或报告中标注为遗留未验证数据。历史行保留用于追溯，绝不靠静默删除伪造干净状态。

退出兼容隔离的条件是：历史行完成逐条来源补齐与用户采纳迁移，且独立反对测试证明
任何助手生成内容都只能先进入候选/澄清层，不能直达正式事实层。

维护导航见 ``docs/益语智库数据库高速公路-中文维护导航.md``；正式事实与助手派生隔离
合同见 ``test_memory_fact_authority_opposition_red.py``。本谓词只是事实行的最低资格，
不得被解释为已经完成组织、沙箱、查看者和文档来源版本授权。
"""

from __future__ import annotations

import re


LEGACY_UNVERIFIED_ASSISTANT_SOURCE_TYPE = "chat_extraction"
# 这两类内容都是 AI 的“加工结果”，不是已经被人或权威业务对象确认的客观事实。
# 保留常量而不删除历史行，是为了还能解释旧版本为什么得出某个结论；正式读取必须隔离。
UNVERIFIED_AI_DERIVED_SOURCE_TYPES = frozenset(
    {
        LEGACY_UNVERIFIED_ASSISTANT_SOURCE_TYPE,
        "dream_cycle",
    }
)
_SAFE_SQL_ALIAS = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def formal_memory_fact_source_predicate(alias: str = "") -> str:
    """返回“可作为正式事实使用”的统一 SQL 条件。

    ``alias`` 只能是代码中写死的安全表别名。集中生成谓词，是为了避免某个新页面忘记
    排除旧助手结论，再次形成一条绕开事实权威的支线。

    这里裁决的是一行事实自身是否具备最低资格：

    * 范围、来源类型和来源编号都必须明确，空值不能被猜成正式事实；
    * 事实必须仍处于 active，并且尚未超过有效期；
    * AI 问答再提炼和“做梦整理”只能留在派生/候选层。

    沙箱、组织、用户权限以及文档来源版本属于“查看者在此刻能否使用”的动态资格，
    仍由 ``data_center_access`` 和文档 active/queryable 权威门裁决。不要把这两个层次
    混成一个超长 SQL，也不要因为本函数通过就跳过调用方的范围与来源复验。
    """

    normalized_alias = str(alias or "").strip()
    if normalized_alias and _SAFE_SQL_ALIAS.fullmatch(normalized_alias) is None:
        raise ValueError("memory_fact_sql_alias_invalid")
    prefix = f"{normalized_alias}." if normalized_alias else ""
    blocked_sources = ", ".join(
        f"'{source_type}'" for source_type in sorted(UNVERIFIED_AI_DERIVED_SOURCE_TYPES)
    )
    return " AND ".join(
        (
            f"TRIM(COALESCE({prefix}scope_type, '')) != ''",
            f"TRIM(COALESCE({prefix}scope_id, '')) != ''",
            f"TRIM(COALESCE({prefix}source_type, '')) != ''",
            f"LOWER(TRIM(COALESCE({prefix}source_type, ''))) NOT IN ({blocked_sources})",
            f"TRIM(COALESCE({prefix}source_id, '')) != ''",
            f"LOWER(TRIM(COALESCE({prefix}lifecycle_status, ''))) = 'active'",
            "("
            f"NULLIF(TRIM(COALESCE({prefix}valid_from, '')), '') IS NULL "
            f"OR datetime({prefix}valid_from) <= datetime('now')"
            ")",
            "("
            f"NULLIF(TRIM(COALESCE({prefix}valid_to, '')), '') IS NULL "
            f"OR datetime({prefix}valid_to) > datetime('now')"
            ")",
        )
    )
