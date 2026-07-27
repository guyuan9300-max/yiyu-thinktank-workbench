"""最终送入回答模型的上下文预算与覆盖回执。

中文维护卡：
1. 架构位置：第三层“故事、判断与延伸层”的最后一道送模边界，服务工作台问答等生成链。
2. 读取权威：本模块不查数据库，也不决定资料能否被查看；调用方必须先完成组织、沙箱、
   来源生命周期和精确版本授权，只把已经裁决过的资料段传入。
3. 写入结果：只返回不可变的送模内容和覆盖统计，不写业务真值、正式事实或数据库投影。
4. 身份与范围：客户、项目、人物、查看者和来源版本必须由各资料段的上游冻结；这里不猜。
5. 事务与幂等：纯函数、无副作用；相同资料段与预算应得到相同结果。
6. 禁止绕行：不得在各页面拼好整段提示词后直接截尾；不得把“上游已省略”包装成
   “已经比较全部资料”。预算不足时必须把 incompleteCoverage 回执保留在最前面。
7. 验收入口：backend/tests/test_final_model_context.py，以及工作台真实模型的覆盖声明复验。
8. 遗留出口：局部格式化器的长度限制只作防御，不能取代本模块的最终统一预算。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class FinalContextSegment:
    """一个可独立核对的送模资料段；内容资格必须已由上游裁决。"""

    key: str
    label: str
    content: str
    candidate_chars: int | None = None
    incomplete_coverage: bool = False
    omission_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class FinalModelContext:
    """唯一允许交给最终回答模型的上下文载荷及其覆盖回执。"""

    content: str
    candidate_chars: int
    delivered_chars: int
    budget_chars: int
    incomplete_coverage: bool
    candidate_segment_chars: dict[str, int] = field(default_factory=dict)
    delivered_segment_chars: dict[str, int] = field(default_factory=dict)
    truncated_segment_keys: list[str] = field(default_factory=list)
    omission_reasons: list[str] = field(default_factory=list)


def _render_segment(segment: FinalContextSegment, content: str | None = None) -> str:
    body = str(segment.content if content is None else content).strip()
    if not body:
        return ""
    return f"【{segment.label}】\n{body}"


def assemble_final_model_context(
    *,
    segments: list[FinalContextSegment],
    max_chars: int,
) -> FinalModelContext:
    """在一个明确的最终预算内组装全部已经授权的客户资料段。

    局部格式化器可以有防御性长度限制，但那不能证明线程记忆、已验证属性、战略资料和
    检索证据合并后模型最终收到了什么。本函数只对“送达范围与预算”具有最终裁决权：
    它登记每个非空资料段，把覆盖不完整回执固定在最前面，绝不静默截断已拼好的尾部。
    它不对资料授权、事实真伪或回答质量作背书。
    """

    requested_budget = max(1, int(max_chars or 0))
    # A known omission must always carry one whole machine-readable marker.
    # When a caller supplies a physically impossible smaller limit, widen the
    # authoritative envelope to this minimum safety receipt instead of sending
    # a truncated marker that can be mistaken for complete coverage.
    incomplete_marker = "incompleteCoverage=true"
    budget = max(requested_budget, len(incomplete_marker))
    active_segments = [
        FinalContextSegment(
            key=str(segment.key or "unknown").strip() or "unknown",
            label=str(segment.label or segment.key or "未命名资料段").strip(),
            content=str(segment.content or "").strip(),
            candidate_chars=(
                max(len(str(segment.content or "").strip()), int(segment.candidate_chars))
                if segment.candidate_chars is not None
                else None
            ),
            incomplete_coverage=bool(segment.incomplete_coverage),
            omission_reasons=tuple(
                str(reason).strip()
                for reason in segment.omission_reasons
                if str(reason).strip()
            ),
        )
        for segment in segments
        if (
            str(segment.content or "").strip()
            or int(segment.candidate_chars or 0) > 0
            or bool(segment.incomplete_coverage)
            or any(str(reason).strip() for reason in segment.omission_reasons)
        )
    ]
    rendered_full = [_render_segment(segment) for segment in active_segments]
    full_content = "\n\n".join(item for item in rendered_full if item).strip()
    candidate_segment_chars = {
        segment.key: max(len(segment.content), int(segment.candidate_chars or 0))
        for segment in active_segments
    }
    omission_reasons = list(
        dict.fromkeys(
            reason
            for segment in active_segments
            for reason in segment.omission_reasons
            if reason
        )
    )
    upstream_incomplete = any(segment.incomplete_coverage for segment in active_segments)
    candidate_chars = len(full_content) + sum(
        max(0, candidate_segment_chars[segment.key] - len(segment.content))
        for segment in active_segments
    )
    candidate_gap = candidate_chars > len(full_content)
    if len(full_content) <= budget and not upstream_incomplete and not candidate_gap:
        return FinalModelContext(
            content=full_content,
            candidate_chars=len(full_content),
            delivered_chars=len(full_content),
            budget_chars=budget,
            incomplete_coverage=False,
            candidate_segment_chars=candidate_segment_chars,
            delivered_segment_chars=dict(candidate_segment_chars),
        )

    upstream_coverage_incomplete = upstream_incomplete or candidate_gap
    coverage_summary = (
        "上游资料整理已经发生筛选、裁剪或省略；以下内容不是原始候选集合的完整副本。"
        if upstream_coverage_incomplete
        else "本轮所有资料段合并后超过模型输入预算，以下回执之后的内容只是实际送达子集。"
    )
    receipt_lines = [
        "【最终送模覆盖回执】",
        "incompleteCoverage=true",
        coverage_summary,
        "不得声称已经比较全部资料、全部版本或穷尽所有矛盾；回答中必须明确说明覆盖不完整。",
        f"合并候选字符数：{candidate_chars}；最终送模预算：{budget}。",
        "省略原因：" + ("；".join(omission_reasons) if omission_reasons else "最终预算裁剪"),
        "候选资料段："
        + "；".join(
            f"{segment.label}={candidate_segment_chars[segment.key]}"
            for segment in active_segments
        ),
        # Candidate counts are a safe width reservation for the final delivered
        # counts (which can only be smaller).  This lets allocation include the
        # complete receipt itself in the one authoritative budget.
        "实际送达字符："
        + "；".join(
            f"{segment.label}={len(segment.content)}"
            for segment in active_segments
        ),
    ]
    receipt = "\n".join(receipt_lines)
    if len(receipt) >= budget:
        # The boolean marker is the machine-readable safety contract.  A tiny
        # prompt budget must not cut it in half and turn a known omission into
        # an apparently complete context.  Detailed counts remain available
        # on FinalModelContext even when there is no room to render them.
        compact_receipt = incomplete_marker
        if budget > len(incomplete_marker):
            compact_receipt += "\n" + "覆盖不完整"[: max(0, budget - len(compact_receipt) - 1)]
        return FinalModelContext(
            content=compact_receipt.ljust(budget),
            candidate_chars=candidate_chars,
            delivered_chars=len(compact_receipt.ljust(budget)),
            budget_chars=budget,
            incomplete_coverage=True,
            candidate_segment_chars=candidate_segment_chars,
            delivered_segment_chars={segment.key: 0 for segment in active_segments},
            truncated_segment_keys=[segment.key for segment in active_segments],
            omission_reasons=omission_reasons
            or (["upstream_candidate_gap"] if upstream_coverage_incomplete else ["final_budget_truncation"]),
        )
    separator_chars = 2 if active_segments else 0
    available = max(0, budget - len(receipt) - separator_chars)

    # Divide the remaining budget proportionally.  This avoids a large first
    # segment starving all later segments while retaining the original segment
    # order and an exact per-segment delivery receipt.
    fixed_overhead = sum(len(f"【{segment.label}】\n") for segment in active_segments)
    body_budget = max(0, available - fixed_overhead - max(0, len(active_segments) - 1) * 2)
    total_body_chars = sum(len(segment.content) for segment in active_segments)
    allocations: list[int] = []
    remaining_body_budget = body_budget
    remaining_body_chars = total_body_chars
    for index, segment in enumerate(active_segments):
        segment_chars = len(segment.content)
        if index == len(active_segments) - 1:
            allocation = min(segment_chars, remaining_body_budget)
        elif remaining_body_chars > 0:
            allocation = min(
                segment_chars,
                int(remaining_body_budget * segment_chars / remaining_body_chars),
            )
        else:
            allocation = 0
        allocations.append(max(0, allocation))
        remaining_body_budget -= allocation
        remaining_body_chars -= segment_chars

    delivered_segment_chars: dict[str, int] = {}
    truncated_segment_keys: list[str] = []
    rendered_delivered: list[str] = []
    for segment, allocation in zip(active_segments, allocations, strict=True):
        if allocation >= len(segment.content):
            delivered_body = segment.content
        elif allocation <= 1:
            delivered_body = "…" if allocation else ""
        else:
            marker = "…【中段因预算省略】…"
            usable = max(0, allocation - len(marker))
            head_chars = max(1, int(usable * 0.65)) if usable else 0
            tail_chars = max(0, usable - head_chars)
            delivered_body = (
                segment.content[:head_chars].rstrip()
                + marker
                + (segment.content[-tail_chars:].lstrip() if tail_chars else "")
            )[:allocation]
        delivered_segment_chars[segment.key] = len(delivered_body)
        if len(delivered_body) < len(segment.content):
            truncated_segment_keys.append(segment.key)
        rendered = _render_segment(segment, delivered_body)
        if rendered:
            rendered_delivered.append(rendered)

    receipt_lines[-1] = "实际送达字符：" + "；".join(
        f"{segment.label}={delivered_segment_chars.get(segment.key, 0)}"
        for segment in active_segments
    )
    receipt = "\n".join(receipt_lines)
    delivered_content = receipt
    if rendered_delivered:
        delivered_content += "\n\n" + "\n\n".join(rendered_delivered)
    return FinalModelContext(
        content=delivered_content,
        candidate_chars=candidate_chars,
        delivered_chars=len(delivered_content),
        budget_chars=budget,
        incomplete_coverage=True,
        candidate_segment_chars=candidate_segment_chars,
        delivered_segment_chars=delivered_segment_chars,
        truncated_segment_keys=truncated_segment_keys,
        omission_reasons=omission_reasons
        or (["upstream_candidate_gap"] if upstream_coverage_incomplete else ["final_budget_truncation"]),
    )
