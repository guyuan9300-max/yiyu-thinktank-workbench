"""统一待办聚合 service.

数据中心的核心职责之一: 把"下一步要做什么" 跨表 union 起来, 给工作台/任务页/chat
等模块**统一消费**.

来源:
  1. tasks (progress_status='todo') — 主待办源, 用户手动建/AI 抽
  2. action_items — 会议待办 (含 draft, 因为 publish 流程没跑通)
  3. commitments (status='pending') — 字典承诺, 双向 (committer→recipient)
  4. event_lines.next_step — 事件主线的下一步
  5. narrative structuredTodos — 仅作为 AI 候选, 人工确认前不写正式承诺

返回统一 schema, 含 source / due_date / priority, 让 UI 统一渲染.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, asdict
from typing import Any, Literal

from app.services.data_center_access import DataCenterAccessContext


TodoSource = Literal[
    "task",
    "meeting_action",
    "commitment",
    "event_line",
    "narrative_candidate",
]


@dataclass(frozen=True)
class UnifiedTodo:
    id: str                    # 原表 id, 前缀区分: task:xxx / action:xxx / commit:xxx
    source: TodoSource         # task / meeting_action / commitment
    title: str                 # 待办描述
    owner: str                 # 负责人 (空字符串表示未指派)
    due_date: str              # YYYY-MM-DD 或自由文本 ("本周"/"已完成"/"暂无 deadline")
    status: str                # pending / draft / overdue (统一抽象)
    direction: str             # 仅 commitment 用: 我方→客户 / 客户→我方 / 内部
    related_to: str            # 关联实体 (会议名/项目名/合同, 用于 context)
    raw_id: str                # 原表的真 id, 用于回写
    severity: str              # high / medium / low (按 due_date 临近度算)
    description: str = ""      # 转任务时可带入的可追溯背景

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _today_str() -> str:
    from datetime import date
    return date.today().isoformat()


def _severity_by_due(due: str) -> str:
    """due_date 越近 severity 越高. 自由文本一律 medium."""
    if not due or len(due) < 10 or due[4] != "-":
        return "medium"
    today = _today_str()
    if due < today:
        return "high"  # overdue
    # diff in days (simple lexicographic for ISO date works 99%)
    from datetime import date
    try:
        d_due = date.fromisoformat(due[:10])
        d_today = date.fromisoformat(today)
        days = (d_due - d_today).days
        if days <= 7:
            return "high"
        if days <= 30:
            return "medium"
        return "low"
    except Exception:
        return "medium"


def _commitment_direction(committer: str, recipient: str) -> str:
    our_side_keywords = ["益语", "顾源源", "顾老师", "陪伴", "智库"]
    committer_is_ours = any(k in committer for k in our_side_keywords)
    recipient_is_ours = any(k in recipient for k in our_side_keywords)
    if committer_is_ours and not recipient_is_ours:
        return "我方→客户"
    if recipient_is_ours and not committer_is_ours:
        return "客户→我方"
    return "双方"


def _collect_narrative_candidates(
    db: Any,
    client_id: str,
    *,
    sandbox_id: str,
    organization_id: str,
    access_context: DataCenterAccessContext | dict[str, Any] | None = None,
    strict: bool = False,
) -> list[UnifiedTodo]:
    """从当前叙事镜像读取 AI 建议，但绝不把它当成正式承诺。

    候选读取必须带已验证的沙箱边界；没有边界就不返回，避免直接 client_id
    查询把别的工作空间的派生内容带进来。
    """
    if not sandbox_id:
        return []
    try:
        from app.services.narrative_mirror_access import (
            load_authorized_narrative_mirror,
        )

        record, authorization, _ = load_authorized_narrative_mirror(
            db,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            access_context=access_context,
        )
        if record is None or not authorization.allowed:
            return []
        consumed_rows = db.fetchall(
            "SELECT DISTINCT fingerprint FROM narrative_suggestion_log WHERE client_id = ?",
            (client_id,),
        )
        consumed = {str(item["fingerprint"]) for item in consumed_rows if item["fingerprint"]}
    except Exception:
        if strict:
            raise
        return []

    from app.services.meeting_action_extractor import make_fingerprint

    candidates: list[UnifiedTodo] = []
    dimensions = record.get("dimensions") if isinstance(record, dict) else []
    if not isinstance(dimensions, list):
        return []
    for dimension in dimensions:
        if not isinstance(dimension, dict):
            continue
        dimension_name = str(dimension.get("dimension") or "未命名维度")
        confidence = str(dimension.get("confidence") or "low")
        todos = dimension.get("structuredTodos") or []
        if not isinstance(todos, list):
            continue
        for item in todos:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            committer = str(item.get("committer") or "").strip()
            recipient = str(item.get("recipient") or "").strip()
            if not title or not committer or not recipient:
                continue
            fingerprint = make_fingerprint(committer, title)
            if fingerprint in consumed:
                continue
            due = str(item.get("deadline") or "").strip()
            ai_status = str(item.get("status") or "pending").strip().lower()
            candidates.append(UnifiedTodo(
                id=f"narrative:{fingerprint}",
                source="narrative_candidate",
                title=title,
                owner=committer,
                due_date=due,
                status="candidate",
                direction=_commitment_direction(committer, recipient),
                related_to=f"AI 叙事候选 · {dimension_name}",
                raw_id=fingerprint,
                severity=_severity_by_due(due),
                description=(
                    f"这是一条尚未人工确认的 AI 建议。来源维度：{dimension_name}；"
                    f"建议关系：{committer} → {recipient}；模型置信度：{confidence}；"
                    f"模型原始状态：{ai_status}。转为任务后才进入正式执行主线。"
                ),
            ))
    return candidates


def collect_all_todos(
    db: Any,
    client_id: str,
    *,
    sandbox_id: str = "",
    organization_id: str = "",
    access_context: DataCenterAccessContext | dict[str, Any] | None = None,
    strict: bool = False,
) -> list[UnifiedTodo]:
    """跨正式来源和候选来源拉待办, 按 severity + due_date 排序."""
    out: list[UnifiedTodo] = []

    # 源 1 · tasks (progress_status='todo')
    try:
        rows = db.fetchall(
            """SELECT id, title, owner_name, due_date, source_type, event_line_id
               FROM tasks
               WHERE client_id=? AND progress_status='todo'""",
            (client_id,),
        )
        for r in rows:
            due = str(r["due_date"] or "")
            out.append(UnifiedTodo(
                id=f"task:{r['id']}",
                source="task",
                title=str(r["title"] or ""),
                owner=str(r["owner_name"] or ""),
                due_date=due,
                status="pending",
                direction="内部",
                related_to=str(r["source_type"] or "manual"),
                raw_id=str(r["id"]),
                severity=_severity_by_due(due),
            ))
    except Exception:
        if strict:
            raise

    # 源 2 · action_items (会议待办, draft + published 都拉; 排除明显占位符 + 已 dismiss/completed)
    try:
        rows = db.fetchall(
            """SELECT ai.id, ai.title, ai.owner_name, ai.due_date,
                      m.title AS meeting_title, ai.publish_status
               FROM action_items ai
               JOIN meetings m ON m.id = ai.meeting_id
               WHERE m.client_id = ?
                 AND ai.title NOT LIKE '%补齐%'
                 AND ai.title NOT LIKE '%占位%'
                 AND (ai.publish_status IS NULL OR ai.publish_status NOT IN ('completed', 'dismissed'))""",
            (client_id,),
        )
        for r in rows:
            due = str(r["due_date"] or "")
            out.append(UnifiedTodo(
                id=f"action:{r['id']}",
                source="meeting_action",
                title=str(r["title"] or ""),
                owner=str(r["owner_name"] or ""),
                due_date=due,
                status=str(r["publish_status"] or "draft"),
                direction="内部",
                related_to=f"会议: {r['meeting_title']}",
                raw_id=str(r["id"]),
                severity=_severity_by_due(due),
            ))
    except Exception:
        if strict:
            raise

    # 源 3 · commitments (pending) — 区分方向
    # W3:走 CommitmentRepository (SSOT),不再裸 SQL
    try:
        from app.modules.commitment import get_commitment_repository
        commitments = get_commitment_repository(db).list_pending_for_client(client_id)
        for c in commitments:
            committer = c.committer
            recipient = c.recipient
            direction = _commitment_direction(committer, recipient)
            due = c.deadline or ""
            out.append(UnifiedTodo(
                id=f"commit:{c.id}",
                source="commitment",
                title=f"{committer} 向 {recipient}: {c.content}",
                owner=committer,
                due_date=due,
                status="pending",
                direction=direction,
                related_to=c.commitment_type or "delivery",
                raw_id=c.id,
                severity=_severity_by_due(due),
            ))
    except Exception:
        if strict:
            raise

    # 源 5 · AI 叙事候选。只读当前镜像；未确认前不进入 commitments。
    out.extend(_collect_narrative_candidates(
        db,
        client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        access_context=access_context,
        strict=strict,
    ))

    # 源 4 · event_lines.next_step (主线衍生待办 — M4 新增, 原先漏掉)
    # 注意: event_lines 用 primary_client_id (不是 client_id), 排除已关闭主线。
    try:
        rows = db.fetchall(
            """SELECT id, name, next_step, owner_name
               FROM event_lines
               WHERE primary_client_id=?
                 AND next_step IS NOT NULL AND TRIM(next_step) != ''
                 AND COALESCE(status,'') != 'closed'
                 AND closed_at IS NULL""",
            (client_id,),
        )
        for r in rows:
            step = str(r["next_step"] or "").strip()
            out.append(UnifiedTodo(
                id=f"eventline:{r['id']}",
                source="event_line",
                title=f"[主线:{r['name']}] {step[:160]}",
                owner=str(r["owner_name"] or ""),
                due_date="",
                status="pending",
                direction="内部",
                related_to=f"事件线: {r['name']}",
                raw_id=str(r["id"]),
                severity="medium",
            ))
    except Exception:
        if strict:
            raise

    # 机制化 dedup: 同一件事跨多源出现 → 合并, 优先级 task > commitment > meeting_action
    out = _dedupe_todos(out)

    # 排序: severity (high > medium > low) → due_date 升序 (近的在前)
    severity_order = {"high": 0, "medium": 1, "low": 2}
    out.sort(key=lambda t: (severity_order.get(t.severity, 1), t.due_date or "9999-99-99"))
    return out


def _normalize_title_for_match(title: str) -> str:
    """归一化标题用于去重: 去标点/空白/方向前缀/常见客户名/冗余动作词."""
    import re
    s = (title or "").strip()
    # 去掉 "X 向 Y:" / "X → Y:" 等承诺类前缀
    s = re.sub(r"^[^:：]+[:：]\s*", "", s)
    # 去掉所有标点和空白
    s = re.sub(r"[\s，。、；：:,.;\-—!\?\(\)\[\]【】《》""''「」]+", "", s)
    # 去掉 LLM 反复重复的客户名词缀 (例: '完成测试机构A一季度' / '完成测试机构A一季度' / '完成一季度' 归一为 '完成一季度')
    # 通用化: 任意 2-4 字"X+基金会|公益|协会|学院|项目" 都视为同一客户实体, 抹掉
    s = re.sub(r"[一-龥]{2,4}(基金会|公益|协会|学院|项目|集团|公司)", "", s)
    return s.lower()


def _normalize_owner_for_match(owner: str) -> str:
    """归一化承诺人, 解决"顾老师 / 顾源源"同人问题.

    规则:
      - 去掉常见称谓后缀 (老师/总/总监/经理/同学)
      - 仅保留中文名核心 2-3 字
      - 用于 owner 等价判断时的 fallback (优先看 entities 别名表, 没匹配再用此规则)
    """
    import re
    s = (owner or "").strip()
    s = re.sub(r"(老师|总监|经理|主管|同学|总裁|总|博士|教授)$", "", s)
    return s.lower()


def _title_similar(a: str, b: str, *, threshold: float = 0.5) -> bool:
    """标题相似度: 归一化后, 一方包含另一方 或 字符级重叠 ≥ threshold.

    默认阈值 0.5 (放宽口径): 用户原则是"宁可多提醒, 错了也不漏提醒"。
    """
    na = _normalize_title_for_match(a)
    nb = _normalize_title_for_match(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if na in nb or nb in na:
        return True
    set_a, set_b = set(na), set(nb)
    overlap = len(set_a & set_b)
    smaller = min(len(set_a), len(set_b))
    if smaller >= 4 and overlap / smaller >= threshold:
        return True
    return False


_SOURCE_PRIORITY = {
    "task": 0,
    "commitment": 1,
    "meeting_action": 2,
    "event_line": 3,
    "narrative_candidate": 4,
}


def _dedupe_todos(todos: list[UnifiedTodo]) -> list[UnifiedTodo]:
    """跨源去重，但不把“同名任务”误当成“同一件事”。

    标题只是候选线索；只有负责人或截止日期至少一项相同，并且另一项
    没有明确冲突时才合并。宁可暂时显示两条，也不吞掉不同人、不同时间的
    真实事项。合并后仍保留权威优先级最高的来源。
    """
    if not todos:
        return []
    keep: list[UnifiedTodo] = []
    used: set[int] = set()
    for i, a in enumerate(todos):
        if i in used:
            continue
        cluster: list[tuple[int, UnifiedTodo]] = [(i, a)]
        na = _normalize_title_for_match(a.title)
        oa = _normalize_owner_for_match(a.owner or "")
        for j in range(i + 1, len(todos)):
            if j in used:
                continue
            b = todos[j]
            nb = _normalize_title_for_match(b.title)
            ob = _normalize_owner_for_match(b.owner or "")
            merged = False
            owner_match = bool(oa) and bool(ob) and oa == ob
            due_match = bool(a.due_date) and bool(b.due_date) and a.due_date == b.due_date
            owner_conflict = bool(oa) and bool(ob) and oa != ob
            due_conflict = bool(a.due_date) and bool(b.due_date) and a.due_date != b.due_date
            # 档 1: 标题完全一样，仍需要至少一个业务锚点相同。
            if na and nb and na == nb and (owner_match or due_match) and not owner_conflict and not due_conflict:
                merged = True
            # 档 2: owner 归一相等 + 标题相似，但不允许时间冲突。
            elif owner_match and not due_conflict and _title_similar(a.title, b.title):
                merged = True
            # 档 3: 严格 owner 或 due 匹配 + 标题相似，且另一维不冲突。
            else:
                strict_owner_match = bool(a.owner) and bool(b.owner) and a.owner == b.owner
                if (strict_owner_match or due_match) and not owner_conflict and not due_conflict and _title_similar(a.title, b.title):
                    merged = True
            if merged:
                cluster.append((j, b))
                used.add(j)
        cluster.sort(key=lambda x: _SOURCE_PRIORITY.get(x[1].source, 9))
        keep.append(cluster[0][1])
        used.add(i)
    return keep


def summarize_todos_for_chat(db: Any, client_id: str, max_items: int = 15) -> str:
    """给 chat raw_evidence_pack 用 — 把待办格式化成可读 markdown."""
    todos = collect_all_todos(db, client_id)
    if not todos:
        return ""
    top = todos[:max_items]
    lines = [f"# 客户待办清单 (共 {len(todos)} 条, 显示前 {len(top)} 条)"]
    by_src = {
        "task": "📋 任务",
        "meeting_action": "🎤 会议待办",
        "commitment": "🤝 承诺",
        "event_line": "🛣️ 主线下一步",
        "narrative_candidate": "💡 AI 候选",
    }
    for t in top:
        sev_icon = "🔴" if t.severity == "high" else ("🟡" if t.severity == "medium" else "🟢")
        due_str = f" · 截至 {t.due_date}" if t.due_date else ""
        owner_str = f" · {t.owner}" if t.owner else ""
        lines.append(f"  {sev_icon} [{by_src.get(t.source, t.source)}] {t.title}{owner_str}{due_str}")
    return "\n".join(lines)
