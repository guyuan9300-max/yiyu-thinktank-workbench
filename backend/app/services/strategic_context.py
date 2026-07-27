"""客户战略文档（战略定位 + 业务方法论）的提示词注入入口。

架构位置：第三层“故事、判断与延伸层”。它只能把已经通过授权的战略资料交给模型，
不得自己裁决资料是否属于当前组织、沙箱、查看者和来源版本。

主路径只消费 ``ClientFactBundle.strategic_documents``：该集合已经由 collector 用
冻结的 sandbox/organization/client 范围装载，并带有内容哈希与 revision；它也进入
叙事输入清单，因此模型运行期间重传文档会使发布前复核失败。兼容读取函数同样强制
调用方显式传入 sandbox_id 与 organization_id，不再接受裸 client_id。

设计哲学 — 连锁克制 (Chained Honesty):
  用户没上传这两份 .md 时, AI 不允许编造客户的战略基线.
  在所有需要"战略层判断"的 LLM 调用前注入约束 prompt, 让 LLM 在输出文本里
  主动声明"我没看到战略文档, 此处判断可能不准", 而不是用替代算法补一个
  看着合理但实际可能错的答案.

  这样用户读 AI 输出时, 句子开头就告诉他可信度有保留 — 不需要 UI 额外
  贴警告条 (容易被忽略), 也不需要弹窗 (烦人).

用法:
  from app.services.strategic_context import get_strategic_context_for_prompt
  ctx = get_strategic_context_for_prompt(db, client_id)
  prompt = ctx["prompt_prefix"] + your_original_prompt + ctx["honesty_clause_appendix"]

维护导航见 ``docs/益语智库数据库高速公路-中文维护导航.md``。本模块的范围与版本合同
已经接入本地叙事主链；真实前台与真实模型验收仍由 run004/GC 验收门单独裁决。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any, TypedDict


class StrategicContext(TypedDict):
    configured: bool                  # 战略+方法论 都已上传
    has_strategy: bool
    has_methodology: bool
    strategy_md: str
    methodology_md: str
    prompt_prefix: str                # 拼在 user prompt 前面, 给 LLM 上下文 + 约束
    honesty_clause_appendix: str      # (可选) 拼在 prompt 末尾, 强调诚实声明要求
    source_revisions: dict[str, int]
    source_hashes: dict[str, str]


def build_strategic_context_for_prompt(
    documents: Iterable[Any],
) -> StrategicContext:
    """从已授权、已版本化的战略文档集合构造模型上下文。"""

    def _value(item: Any, key: str, default: Any = "") -> Any:
        if isinstance(item, Mapping):
            return item.get(key, default)
        return getattr(item, key, default)

    docs: dict[str, dict[str, Any]] = {}
    for item in documents:
        doc_type = str(_value(item, "doc_type") or "").strip()
        if doc_type not in {"strategy", "methodology"}:
            continue
        docs[doc_type] = {
            "file_name": str(_value(item, "file_name") or ""),
            "md_content": str(_value(item, "md_content") or ""),
            "content_sha256": str(_value(item, "content_sha256") or ""),
            "revision": int(_value(item, "revision", 0) or 0),
        }
    has_strategy = "strategy" in docs and bool(docs["strategy"]["md_content"].strip())
    has_methodology = "methodology" in docs and bool(docs["methodology"]["md_content"].strip())
    strategy_md = docs.get("strategy", {}).get("md_content", "") if has_strategy else ""
    methodology_md = docs.get("methodology", {}).get("md_content", "") if has_methodology else ""

    configured = has_strategy and has_methodology

    if configured:
        prompt_prefix = (
            "## 客户已上传的战略基线 (官方文档, 可信度高)\n\n"
            f"### 战略文档 ({docs['strategy']['file_name']})\n"
            f"{strategy_md}\n\n"
            f"### 方法论文档 ({docs['methodology']['file_name']})\n"
            f"{methodology_md}\n\n"
            "---\n"
            "⚙️ 使用约束: 凡是涉及战略层/方法论判断的地方, 必须基于以上两份文档. "
            "不要脱离文档自由发挥. 如果某个具体问题文档没覆盖, 老实说『文档没明确, "
            "以下仅就字面判断』, 不要从其他碎片资料推断战略含义.\n\n"
        )
        honesty_clause_appendix = ""
    elif has_strategy or has_methodology:
        which = "战略文档" if has_strategy else "方法论文档"
        missing = "方法论文档" if has_strategy else "战略文档"
        partial_md = strategy_md if has_strategy else methodology_md
        partial_label = docs["strategy"]["file_name"] if has_strategy else docs["methodology"]["file_name"]
        # 修订: 删强制 LLM 复述声明 (会污染所有 narrative 文本); 只保留事实告知 + 语气约束.
        # UI 上已有 StrategicDnaCard 显式标"未配置"提示, 无需 LLM 再重复写在文本里.
        prompt_prefix = (
            f"## 客户部分上传的战略基线\n\n"
            f"### 已上传: {which} ({partial_label})\n"
            f"{partial_md}\n\n"
            "---\n"
            f"⚙️ 使用约束: 此客户只上传了{which}, 未上传{missing}. "
            f"涉及{missing.replace('文档', '')}相关判断时, 用『看上去/可能/初步看』"
            "替代笃定语气, 不要编造结论性表述. 不要在 narrative 文本里复述"
            "『未上传方法论文档』这类元信息 — UI 已有显式标识.\n\n"
        )
        honesty_clause_appendix = ""
    else:
        # 修订: 同上, 删强制复述指令.
        # 原版让 LLM 在每个 narrative 维度第一句复述"我在客户资料里没找到..." → 污染所有客户的战略陪伴.
        # 改成: 事实告知 + 语气约束, 不强制 LLM 把这段元信息写进 narrative 文本.
        prompt_prefix = (
            "## ⚙️ 客户战略文档未配置\n\n"
            "此客户尚未上传战略文档和方法论文档.\n\n"
            "---\n"
            "⚙️ 使用约束: 不允许编造客户的战略定位或方法论. "
            "涉及战略层判断时, 用『看上去/可能/初步看』替代笃定语气. "
            "宁可只就具体事实回答, 也不要硬推战略结论. "
            "不要在 narrative 文本里复述『战略文档未配置』这类元信息 — UI 已有显式标识.\n\n"
        )
        honesty_clause_appendix = ""

    return {
        "configured": configured,
        "has_strategy": has_strategy,
        "has_methodology": has_methodology,
        "strategy_md": strategy_md,
        "methodology_md": methodology_md,
        "prompt_prefix": prompt_prefix,
        "honesty_clause_appendix": honesty_clause_appendix,
        "source_revisions": {
            doc_type: int(doc.get("revision") or 0)
            for doc_type, doc in docs.items()
        },
        "source_hashes": {
            doc_type: str(doc.get("content_sha256") or "")
            for doc_type, doc in docs.items()
        },
    }


def get_strategic_context_for_prompt(
    db: sqlite3.Connection,
    client_id: str,
    *,
    sandbox_id: str,
    organization_id: str,
) -> StrategicContext:
    """兼容入口：只允许按完整稳定工作空间范围读取。"""

    rows = db.execute(
        """SELECT doc_type, file_name, md_content, content_sha256, revision
             FROM client_strategic_documents
            WHERE client_id = ? AND sandbox_id = ? AND organization_id = ?
            ORDER BY doc_type ASC""",
        (client_id, sandbox_id, organization_id),
    ).fetchall()
    return build_strategic_context_for_prompt(dict(row) for row in rows)


__all__ = [
    "StrategicContext",
    "build_strategic_context_for_prompt",
    "get_strategic_context_for_prompt",
]
