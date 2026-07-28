"""事件线主线还原 (Timeline Narrative) — 让 AI 把碎片素材重组成因果故事。

跟 client_narrative 不同, 这里聚焦在单条事件线: 输入 event_line + activities + tasks +
attachments parsed_preview + 关联到这条线的 atomic_facts / memory_facts, 输出:
  - headline: 一句话当事件线的概括
  - opening: 起源段, 这事是怎么开始的
  - nodes: 3-5 个关键转折点 (每个含 time / title / narrative / linkedRefs)
  - closing: 今天在哪里 / 下一个决策点

LLM 失败时返回 stub 兜底, 不阻塞用户。
"""
from __future__ import annotations

import json
import hashlib
import re
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any

import httpx

SYSTEM_PROMPT = """你是事件线主线还原专家。任务: 给定一条事件线的全部碎片素材
(事件线本体 + 活动流水 + 任务 + 附件摘要 + 相关事实), 重组成一篇 5 分钟能读完的"传记"。

【硬要求】所有输出文字必须是简体中文 (headline / opening / closing / 每个节点的 title 和 narrative)。
不要出现任何英文段落 — 哪怕原素材是英文也要翻译成中文。

【内容要求】
1. 抓 3-5 个**关键转折点** (key turning points): 决定了事件线方向的重要节点。
2. 不要罗列所有活动/任务 — 那些去"按任务查看"看就行。
3. 用具体内容写每个节点的 title/narrative, 不要模板话术。
4. 节点之间有时间和因果, 不是孤立卡片。
5. opening 写"这事是怎么开始的", closing 写"今天在哪里, 下一个决策点"。
6. 用第三人称写, 严肃克制, 不煽情。
7. 如果素材不足某个节点, 宁愿少写也不要编造。
8. 避免提"用户 guyuan 创建"这种技术语言, 用业务语言, 比如"益语团队启动了…"。

严格输出 JSON, schema 见用户消息。"""


@dataclass
class NarrativeNodeOutput:
    id: str
    time: str
    title: str
    narrative: str
    confidence: str
    linkedTaskIds: list[str]
    linkedActivityIds: list[str]
    linkedAttachmentIds: list[str]
    evidenceSummary: str = ""
    evidenceGaps: list[str] | None = None


@dataclass
class TimelineNarrativeOutput:
    eventLineId: str
    rev: int
    headline: str
    opening: str
    closing: str
    nodes: list[NarrativeNodeOutput]
    overallConfidence: float
    generator: str
    modelName: str
    updatedAt: str
    triggeredByDisplayName: str = ""
    outputKind: str = "material_overview"
    inputFingerprint: str = ""
    isStale: bool = False
    availabilityStatus: str = "ready"
    availabilityReason: str = ""
    missingRequirements: list[str] | None = None


def _strip_to_json(raw: str) -> str:
    cleaned = raw.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned


def _collect_context(db, organization_id: str, event_line_id: str) -> dict[str, Any]:
    """收集这条事件线的所有素材。"""
    el = db.fetchone(
        "SELECT * FROM event_lines WHERE id=? AND organization_id=?",
        (event_line_id, organization_id),
    )
    if not el:
        raise ValueError(f"event_line not found: {event_line_id}")

    # event_line_activities 云端没有 actor_name / is_key 字段
    activities = db.fetchall(
        """
        SELECT id, source_type, source_id, happened_at, actor_id, title, summary,
               metadata_json
        FROM event_line_activities
        WHERE event_line_id=?
        ORDER BY happened_at ASC
        LIMIT 60
        """,
        (event_line_id,),
    )
    # 云端 tasks 表没有 owner_name 字段, 用 owner_id 替代
    tasks = db.fetchall(
        """
        SELECT id, title, description, progress_status, due_date, owner_id,
               current_blocker, next_action, recent_decision, updated_at
        FROM tasks
        WHERE event_line_id=? AND organization_id=?
        ORDER BY created_at ASC
        LIMIT 30
        """,
        (event_line_id, organization_id),
    )
    attachments = db.fetchall(
        """
        SELECT id, task_id, title, summary, kind, mime_type, created_at
        FROM task_attachments
        WHERE event_line_id=? AND organization_id=?
        UNION ALL
        SELECT id, '' AS task_id, title, summary, kind, mime_type, created_at
        FROM event_line_attachments
        WHERE event_line_id=? AND organization_id=?
        ORDER BY created_at ASC
        """,
        (event_line_id, organization_id, event_line_id, organization_id),
    )

    return {
        "event_line": dict(el),
        "activities": [dict(r) for r in activities],
        "tasks": [dict(r) for r in tasks],
        "attachments": [dict(r) for r in attachments],
    }

def _normalized_input_state(ctx: dict[str, Any]) -> dict[str, Any]:
    event_line = ctx["event_line"]
    milestone_task_ids: list[str] = []
    activity_state: list[dict[str, Any]] = []
    for activity in ctx["activities"]:
        try:
            metadata = json.loads(activity.get("metadata_json") or "{}")
        except (TypeError, ValueError):
            metadata = {}
        metadata = metadata if isinstance(metadata, dict) else {}
        if (
            activity.get("source_type") == "task_activity"
            and metadata.get("associationStatus") != "revoked"
            and bool(metadata.get("isMilestone"))
        ):
            milestone_task_ids.append(str(activity.get("source_id") or ""))
        activity_state.append(
            {
                "id": str(activity.get("id") or ""),
                "sourceType": str(activity.get("source_type") or ""),
                "sourceId": str(activity.get("source_id") or ""),
                "happenedAt": str(activity.get("happened_at") or ""),
                "summary": str(activity.get("summary") or ""),
                "associationStatus": str(metadata.get("associationStatus") or ""),
                "isMilestone": bool(metadata.get("isMilestone")),
            }
        )
    tasks = [
        {
            "id": str(task.get("id") or ""),
            "updatedAt": str(task.get("updated_at") or ""),
            "title": str(task.get("title") or ""),
            "description": str(task.get("description") or ""),
        }
        for task in ctx["tasks"]
    ]
    attachments = [
        {
            "id": str(item.get("id") or ""),
            "taskId": str(item.get("task_id") or ""),
            "title": str(item.get("title") or ""),
            "summary": str(item.get("summary") or ""),
        }
        for item in ctx["attachments"]
    ]
    return {
        "eventLine": {
            "id": str(event_line.get("id") or ""),
            "version": int(event_line.get("version") or 1),
            "status": str(event_line.get("status") or ""),
            "intent": str(event_line.get("intent") or "").strip(),
            "summary": str(event_line.get("summary") or "").strip(),
        },
        "milestoneTaskIds": sorted(set(filter(None, milestone_task_ids))),
        "activities": activity_state,
        "tasks": tasks,
        "attachments": attachments,
    }


def _input_contract(ctx: dict[str, Any]) -> tuple[str, str, list[str], list[str]]:
    state = _normalized_input_state(ctx)
    missing: list[str] = []
    if not state["eventLine"]["intent"]:
        missing.append("目标")
    milestone_task_ids = list(state["milestoneTaskIds"])
    if not milestone_task_ids:
        missing.append("人工里程碑")
    fingerprint = hashlib.sha256(
        json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return (
        fingerprint,
        "formal_mainline" if not missing else "material_overview",
        missing,
        milestone_task_ids,
    )


def _build_user_prompt(
    ctx: dict[str, Any],
    *,
    output_kind: str,
    milestone_task_ids: list[str],
) -> str:
    el = ctx["event_line"]
    parts: list[str] = []
    parts.append(f"# 事件线本体")
    parts.append(
        f"- name: {el.get('name')}\n"
        f"- kind: {el.get('kind')}\n"
        f"- status: {el.get('status')}\n"
        f"- stage: {el.get('stage')}\n"
        f"- summary: {el.get('summary')}\n"
        f"- intent: {el.get('intent')}\n"
        f"- next_step: {el.get('next_step')}\n"
        f"- current_blocker: {el.get('current_blocker')}\n"
        f"- recent_decision: {el.get('recent_decision')}\n"
        f"- primary_client_name: {el.get('primary_client_name')}\n"
        f"- created_at: {el.get('created_at')}\n"
    )

    parts.append(f"\n# 任务 (共 {len(ctx['tasks'])} 条, 按创建时间排)")
    for t in ctx["tasks"][:30]:
        parts.append(
            f"- [task:{t['id']}] {t['title']} | status={t['progress_status']} | "
            f"due={t.get('due_date') or '-'} | owner_id={t.get('owner_id') or '-'}"
        )
        d = (t.get("description") or "").strip()
        if d:
            parts.append(f"    desc: {d[:200]}")
        for fld in ("current_blocker", "next_action", "recent_decision"):
            v = (t.get(fld) or "").strip()
            if v:
                parts.append(f"    {fld}: {v[:150]}")

    parts.append(f"\n# 活动流水 (共 {len(ctx['activities'])} 条, 按时间排)")
    for a in ctx["activities"][:60]:
        title = (a.get("title") or "").strip()
        summary = (a.get("summary") or "").strip()
        actor = a.get("actor_id") or "-"
        parts.append(f"- [act:{a['id']}] {a['happened_at']} | actor={actor} | {title}")
        if summary and summary != title:
            parts.append(f"    {summary[:200]}")

    parts.append(f"\n# 附件 (共 {len(ctx['attachments'])} 条)")
    for att in ctx["attachments"][:40]:
        title = att.get("title") or ""
        summary = (att.get("summary") or "").strip()
        parts.append(f"- [att:{att['id']}] {title}")
        if summary:
            parts.append(f"    parsed: {summary[:400]}")

    parts.append(
        "\n# 输出 schema (严格 JSON, 不要多余文字)\n"
        + json.dumps(
            {
                "headline": "一句话描述这条事件线 (不超过 40 字)",
                "opening": "起源段, 这事是怎么开始的 (2-3 句)",
                "closing": "今天在哪里, 下一个决策点是什么 (2-3 句)",
                "overallConfidence": "0.0-1.0 浮点",
                "nodes": [
                    {
                        "time": "ISO 时间, 必填",
                        "title": "一句话标题, 抓住这个转折点的本质",
                        "narrative": "1-3 句话: 发生了什么 → 因此后续怎么走",
                        "confidence": "high|medium|low",
                        "linkedTaskIds": ["相关任务 id"],
                        "linkedActivityIds": ["相关活动 id"],
                        "linkedAttachmentIds": ["相关附件 id"],
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if output_kind == "formal_mainline":
        parts.append(
            "\n# 人工确认的里程碑\n"
            + "\n".join(f"- [task:{task_id}]" for task_id in milestone_task_ids)
            + "\n正式主线必须逐一覆盖这些里程碑，不得遗漏、替换或新增虚构里程碑。"
        )
    else:
        parts.append("\n# 输出限制\n当前输入未达到正式主线条件，只能整理素材概览，不得冒充正式项目主线。")
    return "\n".join(parts)


def _chat_completions_endpoint(base_url: str) -> str:
    normalized = str(base_url or "").strip().rstrip("/")
    if not normalized:
        raise RuntimeError("organization AI base URL is missing")
    return normalized if normalized.endswith("/chat/completions") else f"{normalized}/chat/completions"


def _call_llm(
    user_prompt: str,
    *,
    api_key: str,
    base_url: str,
    model: str,
) -> dict[str, Any]:
    if not api_key or not model:
        raise RuntimeError("organization AI configuration is incomplete")
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.3,
        "top_p": 0.9,
        "max_tokens": 4000,
        "stream": False,
        "enable_thinking": False,
    }
    timeout = httpx.Timeout(timeout=None, connect=10.0, read=180.0, write=20.0, pool=10.0)
    with httpx.Client(timeout=timeout) as client:
        response = client.post(
            _chat_completions_endpoint(base_url),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        response.raise_for_status()
        text = response.json().get("choices", [{}])[0].get("message", {}).get("content", "")
    return json.loads(_strip_to_json(text))


def _stub_output(event_line_id: str, reason: str) -> TimelineNarrativeOutput:
    return TimelineNarrativeOutput(
        eventLineId=event_line_id,
        rev=1,
        headline=f"⏳ 主线叙事暂未生成 — {reason}",
        opening="",
        closing="",
        nodes=[],
        overallConfidence=0.0,
        generator="stub",
        modelName="",
        updatedAt=time.strftime("%Y-%m-%dT%H:%M:%S"),
        availabilityStatus="blocked",
        availabilityReason=reason,
        missingRequirements=[],
    )


def regenerate_timeline_narrative(
    db,
    organization_id: str,
    event_line_id: str,
    *,
    triggered_by_user_id: str | None,
    triggered_by_display_name: str,
    trigger: str = "manual",
    ai_api_key: str | None = None,
    ai_base_url: str = "",
    ai_model: str = "",
) -> TimelineNarrativeOutput:
    ctx = _collect_context(db, organization_id, event_line_id)
    input_fingerprint, output_kind, missing_requirements, milestone_task_ids = _input_contract(ctx)

    if not ai_api_key or not ai_base_url or not ai_model:
        out = _stub_output(event_line_id, "当前组织 AI 配置未提供")
        out.outputKind = output_kind
        out.inputFingerprint = input_fingerprint
        out.missingRequirements = missing_requirements
        _write_version(db, organization_id, out, triggered_by_user_id, triggered_by_display_name, trigger)
        return out

    user_prompt = _build_user_prompt(
        ctx,
        output_kind=output_kind,
        milestone_task_ids=milestone_task_ids,
    )
    try:
        parsed = _call_llm(
            user_prompt,
            api_key=ai_api_key,
            base_url=ai_base_url,
            model=ai_model,
        )
    except Exception as exc:
        out = _stub_output(event_line_id, f"LLM 调用失败: {type(exc).__name__}: {exc}")
        out.outputKind = output_kind
        out.inputFingerprint = input_fingerprint
        out.missingRequirements = missing_requirements
        _write_version(db, organization_id, out, triggered_by_user_id, triggered_by_display_name, trigger)
        return out

    if not isinstance(parsed, dict):
        out = _stub_output(event_line_id, "LLM 返回格式不合法")
        out.outputKind = output_kind
        out.inputFingerprint = input_fingerprint
        out.missingRequirements = missing_requirements
        _write_version(db, organization_id, out, triggered_by_user_id, triggered_by_display_name, trigger)
        return out

    nodes_raw = parsed.get("nodes") or []
    nodes: list[NarrativeNodeOutput] = []
    for idx, n in enumerate(nodes_raw):
        if not isinstance(n, dict):
            continue
        linked_task_ids = [str(x) for x in (n.get("linkedTaskIds") or []) if x]
        linked_activity_ids = [str(x) for x in (n.get("linkedActivityIds") or []) if x]
        linked_attachment_ids = [str(x) for x in (n.get("linkedAttachmentIds") or []) if x]
        evidence_count = len(linked_task_ids) + len(linked_activity_ids) + len(linked_attachment_ids)
        nodes.append(
            NarrativeNodeOutput(
                id=f"narrative-{event_line_id}-{idx + 1}",
                time=str(n.get("time") or ""),
                title=str(n.get("title") or "").strip()[:200],
                narrative=str(n.get("narrative") or "").strip()[:800],
                confidence=str(n.get("confidence") or "medium"),
                linkedTaskIds=linked_task_ids,
                linkedActivityIds=linked_activity_ids,
                linkedAttachmentIds=linked_attachment_ids,
                evidenceSummary=f"关联 {evidence_count} 项正式材料" if evidence_count else "",
                evidenceGaps=[] if evidence_count else ["缺少可追溯材料"],
            )
        )

    try:
        confidence = float(parsed.get("overallConfidence") or 0.5)
    except (TypeError, ValueError):
        confidence = 0.5

    output = TimelineNarrativeOutput(
        eventLineId=event_line_id,
        rev=1,
        headline=str(parsed.get("headline") or "").strip()[:200],
        opening=str(parsed.get("opening") or "").strip()[:600],
        closing=str(parsed.get("closing") or "").strip()[:600],
        nodes=nodes,
        overallConfidence=confidence,
        generator="ai_doubao",
        modelName=ai_model,
        updatedAt=time.strftime("%Y-%m-%dT%H:%M:%S"),
        triggeredByDisplayName=triggered_by_display_name or "",
        outputKind=output_kind,
        inputFingerprint=input_fingerprint,
        missingRequirements=missing_requirements,
    )
    _write_version(db, organization_id, output, triggered_by_user_id, triggered_by_display_name, trigger)
    return output


def _write_version(
    db,
    organization_id: str,
    output: TimelineNarrativeOutput,
    triggered_by_user_id: str | None,
    triggered_by_display_name: str,
    trigger: str,
) -> None:
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    # bump is_latest=0 for old versions
    db.execute(
        "UPDATE cloud_event_line_timeline_narratives SET is_latest=0 WHERE event_line_id=? AND organization_id=?",
        (output.eventLineId, organization_id),
    )
    # compute next rev
    row = db.fetchone(
        "SELECT MAX(rev) AS max_rev FROM cloud_event_line_timeline_narratives WHERE event_line_id=? AND organization_id=?",
        (output.eventLineId, organization_id),
    )
    next_rev = int((row["max_rev"] or 0) if row else 0) + 1
    output.rev = next_rev

    db.execute(
        """
        INSERT INTO cloud_event_line_timeline_narratives
        (id, organization_id, event_line_id, rev, headline, opening, closing,
         nodes_json, overall_confidence, generator, model_name,
         triggered_by_user_id, triggered_by_display_name, trigger, is_latest,
         created_at, updated_at, input_fingerprint, output_kind, missing_requirements_json)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?)
        """,
        (
            f"eln_{uuid.uuid4().hex[:12]}",
            organization_id,
            output.eventLineId,
            next_rev,
            output.headline,
            output.opening,
            output.closing,
            json.dumps([asdict(n) for n in output.nodes], ensure_ascii=False),
            output.overallConfidence,
            output.generator,
            output.modelName,
            triggered_by_user_id,
            triggered_by_display_name or "",
            trigger,
            now,
            now,
            output.inputFingerprint,
            output.outputKind,
            json.dumps(output.missingRequirements or [], ensure_ascii=False),
        ),
    )


def get_latest_narrative(db, organization_id: str, event_line_id: str) -> TimelineNarrativeOutput | None:
    row = db.fetchone(
        """
        SELECT * FROM cloud_event_line_timeline_narratives
        WHERE event_line_id=? AND organization_id=? AND is_latest=1
        LIMIT 1
        """,
        (event_line_id, organization_id),
    )
    if not row:
        return None
    try:
        nodes_raw = json.loads(row["nodes_json"] or "[]")
    except Exception:
        nodes_raw = []
    nodes = [
        NarrativeNodeOutput(
            id=str(n.get("id") or ""),
            time=str(n.get("time") or ""),
            title=str(n.get("title") or ""),
            narrative=str(n.get("narrative") or ""),
            confidence=str(n.get("confidence") or "medium"),
            linkedTaskIds=list(n.get("linkedTaskIds") or []),
            linkedActivityIds=list(n.get("linkedActivityIds") or []),
            linkedAttachmentIds=list(n.get("linkedAttachmentIds") or []),
            evidenceSummary=str(n.get("evidenceSummary") or ""),
            evidenceGaps=list(n.get("evidenceGaps") or []),
        )
        for n in nodes_raw
        if isinstance(n, dict)
    ]
    ctx = _collect_context(db, organization_id, event_line_id)
    current_fingerprint, _current_kind, current_missing, _milestones = _input_contract(ctx)
    stored_fingerprint = str(row["input_fingerprint"] or "")
    is_stale = bool(stored_fingerprint and stored_fingerprint != current_fingerprint)
    return TimelineNarrativeOutput(
        eventLineId=str(row["event_line_id"]),
        rev=int(row["rev"]),
        headline=str(row["headline"] or ""),
        opening=str(row["opening"] or ""),
        closing=str(row["closing"] or ""),
        nodes=nodes,
        overallConfidence=float(row["overall_confidence"] or 0.0),
        generator=str(row["generator"] or ""),
        modelName=str(row["model_name"] or ""),
        updatedAt=str(row["updated_at"] or ""),
        triggeredByDisplayName=str(row["triggered_by_display_name"] or ""),
        outputKind=str(row["output_kind"] or "material_overview"),
        inputFingerprint=stored_fingerprint,
        isStale=is_stale,
        availabilityStatus="stale" if is_stale else "ready",
        availabilityReason="目标、里程碑或证据已经变化，请重新生成主线" if is_stale else "",
        missingRequirements=(
            json.loads(row["missing_requirements_json"] or "[]")
            if str(row["missing_requirements_json"] or "").strip()
            else current_missing
        ),
    )
