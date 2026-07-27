"""[A] V2.5 P0-3 · ChatMessageReverseIngester · 工作台对话反向入库

顾源源 5/23 钦定:
> chat_messages 不能只保留原文.
> 用户贴会议纪要、写判断、提出纠错时, 系统应识别为
>   candidate_fact / judgment / risk / commitment / correction.
> 普通提问不强行入事实库.

B 报告 38 分 §维度二: 工作台对话 1125 条不进 atomic_facts.
本服务把 user role 消息按意图分类:

  factual_assertion → 只写待用户确认的 clarification candidate
  judgment          → 只写待用户确认的 clarification candidate
  correction        → 只写待用户确认的 clarification candidate
  commitment        → 来源回执与 commitments 原子写入
  risk              → 来源回执与 risk_signals 原子写入
  question          → 跳过 (普通提问不入事实库)
  chitchat          → 跳过

当前真实实现只使用可审计的文本规则分类；本模块没有连接大模型分类器。
如果未来要接入大模型，它也只能提名候选，必须复用同一来源、范围、澄清和晋级合同，
不得因“模型判断更准”而跳过用户确认或直接写正式事实。
分类或抽取结果永远不得自己把自己写成 active atomic_fact。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Protocol

from app.services.memory_foundation import create_system_clarification_record

logger = logging.getLogger(__name__)


class _DbLike(Protocol):
    def execute(self, sql: str, params: tuple = ...) -> Any: ...
    def fetchone(self, sql: str, params: tuple = ...) -> Any: ...
    def fetchall(self, sql: str, params: tuple = ...) -> Any: ...
    def run_in_transaction(self, callback, mode: str = "IMMEDIATE") -> Any: ...


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


MessageIntent = Literal[
    "factual_assertion", "judgment", "correction",
    "commitment", "risk", "question", "chitchat",
]


@dataclass(frozen=True)
class ClassifyResult:
    intent: MessageIntent
    confidence: float
    extracted_subjects: list[str] = field(default_factory=list)
    extracted_numbers: list[str] = field(default_factory=list)
    matched_pattern: str = ""
    # V3 收尾 M5 升级 (顾源源 §M5 §4 必做):
    extracted_persons: list[str] = field(default_factory=list)
    history_refs: list[dict] = field(default_factory=list)     # [{ref_text, ref_type}, ...]
    triggers_clarification: bool = False
    clarification_reason: str = ""


# ─── 分类规则 ─────────────────────────────────────────


_QUESTION_TAILS = ("吗?", "吗？", "?", "？", "什么", "为什么", "如何", "怎么", "怎样")
_QUESTION_HEADS = (
    "请", "帮我", "给我", "麻烦", "能不能", "可不可以",
    "请问", "你能", "AI", "请你",
)

_CORRECTION_PATTERNS = [
    "不对", "错了", "不是", "应该是", "实际是", "纠正一下",
    "你引用的是旧版本", "之前的", "是旧版", "已经更新",
    "实际上",
]

_COMMITMENT_PATTERNS = [
    "我会", "我承诺", "我答应", "我负责", "我来",
    "X月X日前", "之前完成", "下周完成",
    "约定",
]

_RISK_PATTERNS = [
    "担心", "万一", "风险", "可能出问题", "小心",
    "怕的是", "怕他们", "如果出现",
    "隐性风险", "服务质量",
]

_JUDGMENT_PATTERNS = [
    "我觉得", "我判断", "我认为", "我感觉", "可能",
    "也许", "估计", "应该不", "或许",
    "我的看法", "依我看",
]

_FACTUAL_PATTERNS = [
    # 数字 + 单位
    r"\d+\s*(?:万|千|百|所|个|条|份|位)",
    # 日期
    r"\d+\s*月\s*\d+\s*日",
    r"\d{4}-\d{2}-\d{2}",
    # 角色描述
    r"(?:是|为)\s*(?:理事长|秘书长|总经理|项目经理|执行人|负责人)",
]


def _extract_persons(text: str) -> list[str]:
    """V3 收尾 M5 · 抽人物 (中文姓名 + 角色)."""
    persons: list[str] = []
    seen: set[str] = set()
    # 角色 (含姓): 王主任 / 张总 / 李秘书长 / 强哥 / 高老师
    for m in re.finditer(r"([一-龥]{1,2})(主任|总|秘书长|理事长|总经理|项目经理|执行人|负责人|老师|哥|姐|教练|经理)", text):
        p = m.group(0)
        if p not in seen:
            seen.add(p); persons.append(p)
    # 全名: 2-3 字中文 + 后接动词(说/承诺/确认/...)
    for m in re.finditer(r"([一-龥]{2,3})(?=\s*[说承诺确认表示提出反馈])", text):
        p = m.group(1)
        if 2 <= len(p) <= 3 and p not in seen and p not in {"我们", "他们", "你们", "客户", "用户"}:
            seen.add(p); persons.append(p)
    return persons[:8]


def _extract_history_refs(text: str) -> list[dict]:
    """V3 收尾 M5 · 抽历史指代 (复用 historical_material_resolver 的 rule 抽取)."""
    refs: list[dict] = []
    seen: set[str] = set()
    # 月份+合同/协议
    for m in re.finditer(r"([0-9一二三四五六七八九十]{1,2})\s*月(?:份)?(?:签|订)?(?:的)?(补充协议|合同|协议|备忘录|方案)", text):
        rt = m.group(0).strip()
        if rt not in seen:
            seen.add(rt); refs.append({"ref_text": rt[:80], "ref_type": "contract_reference"})
    # 历史指代+名词
    for m in re.finditer(r"(上次|上一[版次份回]|上回|前次|之前的|曾经的?|原来的?|沿用)([一-龥]{0,12}(?:合同|协议|方案|计划|会议|纪要|材料|文件|说明))?", text):
        rt = m.group(0)[:60]
        if rt not in seen:
            seen.add(rt); refs.append({"ref_text": rt, "ref_type": "contract_reference" if "合同" in rt or "协议" in rt else "fact_reference"})
    # 续签/延续
    for m in re.finditer(r"(续签|延续|沿用)([一-龥]{0,12})", text):
        rt = m.group(0)[:50]
        if rt not in seen:
            seen.add(rt); refs.append({"ref_text": rt, "ref_type": "contract_reference"})
    return refs[:5]


_UNCERTAINTY_PATTERNS = [
    "不太清楚", "不知道", "不确定", "可能要确认", "需要核实",
    "好像", "印象中", "记不清", "稍后确认", "回头查一下",
    "暂时不能确定", "得问问", "还要核对",
]


def classify_message(content: str) -> ClassifyResult:
    """规则分类 user 消息意图.

    V3 收尾 M5 升级: 加 _extract_persons / _extract_history_refs / triggers_clarification.
    """
    text = (content or "").strip()
    if not text:
        return ClassifyResult(intent="chitchat", confidence=1.0)
    if len(text) < 10:
        return ClassifyResult(intent="chitchat", confidence=0.8)

    # 提取关键词
    numbers = re.findall(r"\d+\s*(?:万|千|百|所|个|条|份|位|月|日|年)", text)
    has_factual_pattern = any(re.search(p, text) for p in _FACTUAL_PATTERNS)

    # V3 收尾 M5: 人物 / 历史指代 / 待澄清触发 (所有 intent 都抽)
    persons = _extract_persons(text)
    history_refs = _extract_history_refs(text)
    triggers_clarification = any(p in text for p in _UNCERTAINTY_PATTERNS)
    clarification_reason = ""
    if triggers_clarification:
        for p in _UNCERTAINTY_PATTERNS:
            if p in text:
                clarification_reason = f"用户表达不确定: '{p}'"
                break

    # 1. 纠错(优先级最高,因为"实际是"很明确)
    for kw in _CORRECTION_PATTERNS:
        if kw in text:
            return ClassifyResult(
                intent="correction", confidence=0.9,
                extracted_numbers=numbers, matched_pattern=kw,
                extracted_persons=persons, history_refs=history_refs,
                triggers_clarification=triggers_clarification,
                clarification_reason=clarification_reason,
            )

    # 2. 问题 (问号、请求语)
    is_question = (
        any(text.endswith(q) for q in _QUESTION_TAILS)
        or any(text.startswith(h) for h in _QUESTION_HEADS)
    )
    if is_question:
        return ClassifyResult(
            intent="question", confidence=0.85,
            extracted_persons=persons, history_refs=history_refs,
            triggers_clarification=triggers_clarification,
            clarification_reason=clarification_reason,
        )

    # 3. 承诺
    for kw in _COMMITMENT_PATTERNS:
        if kw in text:
            return ClassifyResult(
                intent="commitment", confidence=0.85,
                extracted_numbers=numbers, matched_pattern=kw,
                extracted_persons=persons, history_refs=history_refs,
                triggers_clarification=triggers_clarification,
                clarification_reason=clarification_reason,
            )

    # 4. 风险
    for kw in _RISK_PATTERNS:
        if kw in text:
            return ClassifyResult(
                intent="risk", confidence=0.85,
                extracted_numbers=numbers, matched_pattern=kw,
                extracted_persons=persons, history_refs=history_refs,
                triggers_clarification=triggers_clarification,
                clarification_reason=clarification_reason,
            )

    # 5. 用户判断
    for kw in _JUDGMENT_PATTERNS:
        if kw in text:
            return ClassifyResult(
                intent="judgment", confidence=0.8,
                extracted_numbers=numbers, matched_pattern=kw,
                extracted_persons=persons, history_refs=history_refs,
                triggers_clarification=triggers_clarification,
                clarification_reason=clarification_reason,
            )

    # 6. 事实陈述 (含数字/角色/人物/历史)
    if has_factual_pattern or numbers or persons or history_refs:
        return ClassifyResult(
            intent="factual_assertion", confidence=0.7,
            extracted_numbers=numbers, matched_pattern="numeric/role/person/history",
            extracted_persons=persons, history_refs=history_refs,
            triggers_clarification=triggers_clarification,
            clarification_reason=clarification_reason,
        )

    # 7. 其它视为 chitchat (默认跳过)
    return ClassifyResult(
        intent="chitchat", confidence=0.6,
        extracted_persons=persons, history_refs=history_refs,
        triggers_clarification=triggers_clarification,
        clarification_reason=clarification_reason,
    )


# ─── 入库 ─────────────────────────────────────────────


@dataclass(frozen=True)
class IngestStats:
    total_messages: int = 0
    by_intent: dict[str, int] = field(default_factory=dict)
    facts_written: int = 0
    judgments_written: int = 0
    commitments_written: int = 0
    risks_written: int = 0
    corrections_processed: int = 0
    fact_candidates_queued: int = 0
    skipped_questions: int = 0
    skipped_chitchat: int = 0
    errors: list[str] = field(default_factory=list)


class ChatReverseIngestError(RuntimeError):
    """聊天反向沉淀的来源、范围或事务合同不成立。"""


def _require_active_chat_source(
    db: _DbLike,
    *,
    source_id: str,
    client_id: str,
    message_id: str,
    user_id: str,
    source_scope: dict[str, str],
) -> str:
    """验证已有回执仍完整属于当前聊天消息的精确范围。"""
    from app.services.source_registry_store import (
        SourceRegistryPolicyError,
        require_active_source_receipt,
    )

    try:
        row = require_active_source_receipt(
            db,
            source_id=source_id,
            source_channel="workspace_chat",
            client_id=str(client_id or "").strip(),
            user_id=str(user_id or "").strip(),
            org_id=source_scope["organization_id"],
            sandbox_id=source_scope["sandbox_id"],
            cloud_instance_id=source_scope["cloud_instance_id"],
            raw_reference=str(message_id or "").strip(),
        )
    except SourceRegistryPolicyError as exc:
        raise ChatReverseIngestError(str(exc)) from exc
    return str(row["source_id"])


def _register_chat_source(
    db: _DbLike,
    *,
    client_id: str,
    message_id: str,
    content: str,
    user_id: str,
    intent: MessageIntent,
    source_scope: dict[str, str],
) -> str:
    """登记聊天原话来源；登记或验证失败只能抛错。"""

    if not str(user_id or "").strip():
        raise ChatReverseIngestError("chat source requires an explicit user id")
    from app.services.source_envelope import SourceEnvelope, register_source_envelope

    return register_source_envelope(
        db,
        SourceEnvelope(
            source_type="user_correction" if intent == "correction" else "oral_claim",
            source_channel="workspace_chat",
            source_owner=user_id,
            client_id=client_id,
            user_id=user_id,
            org_id=source_scope["organization_id"] or None,
            sandbox_id=source_scope["sandbox_id"],
            cloud_instance_id=source_scope["cloud_instance_id"] or None,
            visibility_scope="client",
            content=content,
            source_role="user_oral",
            raw_reference=message_id,
        ),
    )


def _load_authoritative_user_message(
    db: _DbLike,
    *,
    client_id: str,
    message_id: str,
    content: str,
) -> dict[str, str]:
    """只接受已持久化、归属当前客户且工作空间仍有效的用户消息。"""

    row = db.fetchone(
        """
        SELECT m.content, m.role, t.client_id,
               COALESCE(c.sandbox_id, '') AS sandbox_id,
               COALESCE(s.kind, '') AS sandbox_kind,
               COALESCE(s.status, '') AS sandbox_status,
               COALESCE(s.identity_state, '') AS identity_state,
               COALESCE(s.organization_id, '') AS organization_id,
               COALESCE(s.cloud_instance_id, '') AS cloud_instance_id
          FROM chat_messages m
          JOIN chat_threads t ON t.id = m.thread_id
          JOIN clients c ON c.id = t.client_id
          LEFT JOIN sandboxes s ON s.id = c.sandbox_id
         WHERE m.id = ?
         LIMIT 1
        """,
        (str(message_id or "").strip(),),
    )
    if row is None:
        raise ChatReverseIngestError("chat source message does not exist")
    values = {key: str(row[key] or "").strip() for key in row.keys()}
    if values["client_id"] != str(client_id or "").strip():
        raise ChatReverseIngestError("chat source belongs to another client")
    if values["role"] != "user":
        raise ChatReverseIngestError("chat source is not a user message")
    if str(row["content"] or "") != str(content or ""):
        raise ChatReverseIngestError("chat source content changed after persistence")
    if not values["sandbox_id"] or values["sandbox_status"] != "active":
        raise ChatReverseIngestError("chat source workspace is missing or revoked")
    if values["sandbox_kind"] == "organization" and values["identity_state"] != "verified":
        raise ChatReverseIngestError("chat source organization identity is not verified")
    return values


def _queue_fact_candidate(
    db: _DbLike,
    *,
    client_id: str,
    message_id: str,
    content: str,
    user_id: str,
    cls: ClassifyResult,
    source_scope: dict[str, str],
) -> tuple[str, str, str]:
    """原子地登记聊天来源并创建待确认候选，绝不写 atomic_facts。"""

    transaction_runner = getattr(db, "run_in_transaction", None)
    if not callable(transaction_runner):
        raise ChatReverseIngestError("chat candidate requires an atomic transaction runner")

    slot_key = f"chat_candidate/{message_id}"

    def _write(_conn: Any) -> tuple[str, str, str]:
        existing = db.fetchone(
            """
            SELECT id, status, producer_context_json
              FROM clarification_records
             WHERE scope_type = 'client'
               AND scope_id = ?
               AND slot_key = ?
             ORDER BY created_at DESC
             LIMIT 1
            """,
            (client_id, slot_key),
        )
        if existing is not None:
            try:
                producer_context = json.loads(str(existing["producer_context_json"] or "{}"))
            except (TypeError, json.JSONDecodeError):
                producer_context = {}
            source_id = str(producer_context.get("source_registry_id") or "").strip()
            if not source_id:
                raise ChatReverseIngestError("existing chat candidate has no source receipt")
            _require_active_chat_source(
                db,
                source_id=source_id,
                client_id=client_id,
                message_id=message_id,
                user_id=user_id,
                source_scope=source_scope,
            )
            return str(existing["id"]), source_id, str(existing["status"] or "")

        source_id = _register_chat_source(
            db,
            client_id=client_id,
            message_id=message_id,
            content=content,
            user_id=user_id,
            intent=cls.intent,
            source_scope=source_scope,
        )
        candidate_label = {
            "factual_assertion": "事实陈述",
            "judgment": "用户判断",
            "correction": "用户纠错",
        }.get(cls.intent, "聊天候选")
        record = create_system_clarification_record(
            db,
            scope_type="client",
            scope_id=client_id,
            slot_key=slot_key,
            question=(
                f"请确认：以下「{candidate_label}」是否可以纳入正式记忆？"
                f"\n{content[:500]}"
            ),
            producer="chat_message_reverse_ingester",
            producer_context={
                "source": "chat_message_reverse_ingester",
                "message_id": message_id,
                "source_registry_id": source_id,
                "intent": cls.intent,
                "candidate_text": content[:1000],
                "classification_confidence": cls.confidence,
                "matched_pattern": cls.matched_pattern,
                "promotion_policy": "user_confirmation_required",
            },
            reusable=False,
        )
        return record.id, source_id, "pending"

    return transaction_runner(_write, mode="IMMEDIATE")


def _persist_scoped_commitment_or_risk(
    db: _DbLike,
    *,
    client_id: str,
    message_id: str,
    content: str,
    user_id: str,
    cls: ClassifyResult,
    source_scope: dict[str, str],
) -> tuple[str, str]:
    """把明确承诺/风险与来源回执在同一事务中落地。"""

    if cls.intent not in ("commitment", "risk"):
        raise ChatReverseIngestError("unsupported scoped chat business write")
    transaction_runner = getattr(db, "run_in_transaction", None)
    if not callable(transaction_runner):
        raise ChatReverseIngestError("chat business write requires an atomic transaction runner")

    table = "commitments" if cls.intent == "commitment" else "risk_signals"
    id_prefix = "com_chat" if cls.intent == "commitment" else "risk_chat"
    stable_digest = hashlib.sha256(
        f"{cls.intent}\0{client_id}\0{message_id}".encode("utf-8")
    ).hexdigest()[:24]
    business_id = f"{id_prefix}_{stable_digest}"

    def _write(_conn: Any) -> tuple[str, str]:
        existing = db.fetchone(
            f"""
            SELECT id FROM {table}
             WHERE client_id = ? AND source_type = 'chat_message' AND source_id = ?
             ORDER BY created_at ASC
             LIMIT 1
            """,
            (client_id, message_id),
        )
        if existing is not None:
            source = db.fetchone(
                """
                SELECT source_id FROM source_registry
                 WHERE client_id = ? AND source_channel = 'workspace_chat'
                   AND raw_reference = ? AND sandbox_id = ? AND status = 'active'
                 ORDER BY capture_time DESC
                 LIMIT 1
                """,
                (client_id, message_id, source_scope["sandbox_id"]),
            )
            if source is None:
                raise ChatReverseIngestError(
                    "existing chat business record has no active source receipt"
                )
            source_id = _require_active_chat_source(
                db,
                source_id=str(source["source_id"]),
                client_id=client_id,
                message_id=message_id,
                user_id=user_id,
                source_scope=source_scope,
            )
            return str(existing["id"]), source_id

        source_id = _register_chat_source(
            db,
            client_id=client_id,
            message_id=message_id,
            content=content,
            user_id=user_id,
            intent=cls.intent,
            source_scope=source_scope,
        )
        now = _now_iso()
        if cls.intent == "commitment":
            db.execute(
                """INSERT INTO commitments (
                    id, client_id, committer, recipient, commitment_type,
                    content, deadline, status, related_term_ids_json,
                    source_type, source_id, fulfilled_at, created_at, updated_at
                ) VALUES (?, ?, '用户', '客户/项目方', 'verbal', ?, NULL,
                          'pending', '[]', 'chat_message', ?, NULL, ?, ?)""",
                (business_id, client_id, content[:500], message_id, now, now),
            )
        else:
            db.execute(
                """INSERT INTO risk_signals (
                    id, client_id, signal_kind, title, description,
                    severity, related_term_ids_json, source_type, source_id,
                    captured_at, status, resolution_note, created_at, updated_at
                ) VALUES (?, ?, 'user_voiced_risk', ?, ?, 'medium', '[]',
                          'chat_message', ?, ?, 'active', '', ?, ?)""",
                (
                    business_id, client_id, content[:120], content[:500],
                    message_id, now, now, now,
                ),
            )
        return business_id, source_id

    return transaction_runner(_write, mode="IMMEDIATE")


def _queue_uncertain_commitment_clarification(
    db: _DbLike,
    *,
    client_id: str,
    message_id: str,
    content: str,
    source_id: str,
    user_id: str,
    cls: ClassifyResult,
    source_scope: dict[str, str],
) -> str:
    """Create one durable clarification slot for one uncertain commitment.

    The visible slot key keeps the legacy prefix for compatibility.  Exact
    message identity is retained in producer context, so prefix collisions do
    not merge unrelated messages and retries/restarts reuse the same record.
    """

    transaction_runner = getattr(db, "run_in_transaction", None)
    if not callable(transaction_runner):
        raise ChatReverseIngestError(
            "uncertain commitment clarification requires an atomic transaction runner"
        )
    slot_key = f"chat_uncertainty/{message_id[:8]}"

    def _write(_conn: Any) -> str:
        rows = db.fetchall(
            """
            SELECT id, producer_context_json
              FROM clarification_records
             WHERE scope_type = 'client'
               AND scope_id = ?
               AND slot_key = ?
             ORDER BY created_at ASC
            """,
            (client_id, slot_key),
        )
        for row in rows:
            try:
                context = json.loads(str(row["producer_context_json"] or "{}"))
            except (TypeError, json.JSONDecodeError):
                context = {}
            if str(context.get("message_id") or "").strip() != message_id:
                continue
            recorded_source_id = str(
                context.get("source_registry_id") or source_id
            ).strip()
            if recorded_source_id != source_id:
                raise ChatReverseIngestError(
                    "uncertain commitment clarification source changed"
                )
            _require_active_chat_source(
                db,
                source_id=recorded_source_id,
                client_id=client_id,
                message_id=message_id,
                user_id=user_id,
                source_scope=source_scope,
            )
            return str(row["id"])

        record = create_system_clarification_record(
            db,
            scope_type="client",
            scope_id=client_id,
            slot_key=slot_key,
            question=f"{cls.clarification_reason}: {content[:120]}",
            producer="chat_message_reverse_ingester",
            producer_context={
                "source": "chat_message_reverse_ingester",
                "message_id": message_id,
                "source_registry_id": source_id,
                "intent": cls.intent,
                "clarification_reason": cls.clarification_reason,
                "promotion_policy": "user_confirmation_required",
            },
            reusable=False,
        )
        return record.id

    return str(transaction_runner(_write, mode="IMMEDIATE"))


def ingest_chat_message(
    db: _DbLike, *, client_id: str,
    message_id: str, content: str,
    user_id: str = "workbench_user",
) -> tuple[ClassifyResult, dict]:
    """处理 1 条 user chat_message, 返回 (分类结果, action 摘要).

    V3 收尾 M5 升级: 任何 intent 都尝试抽历史指代 / 写人物到 entities /
    触发 clarification 当 triggers_clarification=true.
    """
    cls = classify_message(content)
    action = {
        "intent": cls.intent, "written_fact_ids": [],
        "persons_extracted": cls.extracted_persons,
        "history_refs_extracted": cls.history_refs,
        "triggers_clarification": cls.triggers_clarification,
    }

    # 任何副作用之前必须先证明这是已持久化的正式用户消息，
    # 且消息、客户和当前有效工作空间属于同一范围。
    source_scope = _load_authoritative_user_message(
        db,
        client_id=client_id,
        message_id=message_id,
        content=content,
    )

    # 模型/规则分类只有“提名候选”权，没有“晋级正式事实”权。
    # 候选必须等用户通过既有 clarification 回执确认。
    if cls.intent in ("factual_assertion", "judgment", "correction"):
        clarification_id, source_id, candidate_status = _queue_fact_candidate(
            db,
            client_id=client_id,
            message_id=message_id,
            content=content,
            user_id=user_id,
            cls=cls,
            source_scope=source_scope,
        )
        action["candidate_clarification_id"] = clarification_id
        action["source_registry_id"] = source_id
        action["candidate_status"] = candidate_status
        action["promotion_policy"] = "user_confirmation_required"
        return cls, action

    # 用户明确表达的承诺/风险可进入对应业务城市，
    # 但必须先与原话来源回执原子绑定；失败时不得继续写任何辅助投影。
    if cls.intent in ("commitment", "risk"):
        business_id, source_id = _persist_scoped_commitment_or_risk(
            db,
            client_id=client_id,
            message_id=message_id,
            content=content,
            user_id=user_id,
            cls=cls,
            source_scope=source_scope,
        )
        action["source_registry_id"] = source_id
        if cls.intent == "commitment":
            action["commitment_id"] = business_id
        else:
            action["risk_id"] = business_id

    # V3 收尾 M5: 即使 intent=question/chitchat 也抽历史指代到 historical_reference_links
    if cls.history_refs:
        try:
            from app.services.historical_material_resolver import resolve_review_references
            r = resolve_review_references(
                db, client_id=client_id, review_text=content[:2000],
                source_doc_type="chat", source_doc_id=message_id, use_llm=False,
            )
            action["historical_links_written"] = r.get("historical_links_written", 0)
            action["clarifications_from_history"] = r.get("references_clarification", 0)
        except Exception as exc:
            action["history_resolve_error"] = str(exc)

    # 事实/判断/纠错已在上方强制走候选闸门；这里只保留承诺不确定性澄清。
    if cls.triggers_clarification and cls.intent == "commitment":
        try:
            clarification_id = _queue_uncertain_commitment_clarification(
                db,
                client_id=client_id,
                message_id=message_id,
                content=content,
                source_id=source_id,
                user_id=user_id,
                cls=cls,
                source_scope=source_scope,
            )
            action["clarification_id"] = clarification_id
        except Exception as exc:
            action["clarification_error"] = str(exc)

    if cls.intent in ("question", "chitchat"):
        return cls, action
    return cls, action


def batch_ingest_chat_messages(
    db: _DbLike, *, client_id: str, limit: int = 200, dry_run: bool = False,
) -> IngestStats:
    """批量处理一个客户所有 user chat_messages."""
    rows = db.fetchall(
        """SELECT m.id, m.content FROM chat_messages m
           JOIN chat_threads t ON m.thread_id = t.id
           WHERE t.client_id = ? AND m.role = 'user'
             AND length(m.content) > 10
           ORDER BY m.created_at DESC LIMIT ?""",
        (client_id, limit),
    )
    msgs = [dict(r) for r in rows]

    by_intent: dict[str, int] = {}
    facts = judgments = commitments = risks = corrections = skipped_q = skipped_c = candidates = 0
    errors: list[str] = []

    for m in msgs:
        cls = classify_message(m["content"])
        by_intent[cls.intent] = by_intent.get(cls.intent, 0) + 1
        if dry_run:
            continue
        try:
            _, action = ingest_chat_message(
                db, client_id=client_id,
                message_id=m["id"], content=m["content"],
            )
            if action.get("candidate_clarification_id"):
                candidates += 1
            if action.get("written_fact_ids"):
                if cls.intent == "factual_assertion":
                    facts += len(action["written_fact_ids"])
                elif cls.intent == "judgment":
                    judgments += len(action["written_fact_ids"])
            elif cls.intent == "commitment":
                commitments += 1 if "commitment_id" in action else 0
            elif cls.intent == "risk":
                risks += 1 if "risk_id" in action else 0
            elif cls.intent == "correction" and action.get("correction_applied"):
                corrections += 1
            elif cls.intent == "question":
                skipped_q += 1
            elif cls.intent == "chitchat":
                skipped_c += 1
            if action.get("error"):
                errors.append(action["error"])
        except Exception as exc:
            errors.append(f"{m['id']}: {exc}")

    return IngestStats(
        total_messages=len(msgs),
        by_intent=by_intent,
        facts_written=facts,
        judgments_written=judgments,
        commitments_written=commitments,
        risks_written=risks,
        corrections_processed=corrections,
        fact_candidates_queued=candidates,
        skipped_questions=skipped_q,
        skipped_chitchat=skipped_c,
        errors=errors[:10],
    )
