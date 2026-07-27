"""本地项目记忆：故事/延伸层的文件投影，不是客观事实权威。

这一层把已经允许使用的项目背景、事件线、周复盘整理成 Markdown，供大模型快速读取，
相当于“高速公路服务区里的背景手册”。文件可以被 AI 合并、概括和交叉联想，因此适合
帮助生成内容，却不能单独证明一个事实，也不能覆盖数据库中的来源撤销或权限变化。

目录结构：
    {data_dir}/memory/
    ├── org_memory.md                   # 组织级派生索引
    ├── projects/
    │   ├── {client_id}/
    │   │   ├── project_memory.md       # 项目背景、判断、风险的派生投影
    │   │   └── event_lines/
    │   │       └── {eline_id}.md       # 事件线的时间脉络投影
    │   └── ...
    └── weekly/
        └── 2026-W14.md                # 周期性派生快照

维护合同：
1. 稳定客户/事件线编号决定文件归属，显示名称不能充当身份；
2. 生成前仍须由调用方重新验证沙箱、组织、查看者和上游来源；
3. ``run_dream_cycle`` 只整理派生文件，禁止把 AI 总结直接写入 ``memory_facts``；
4. 若未来需要把某条总结晋级为事实，必须经过候选、澄清/用户确认和来源版本回执；
5. 本地文件损坏或缺失只表示派生投影不可用，绝不能据此修改业务真值。

长期维护入口：``docs/益语智库数据库高速公路-中文维护导航.md``。
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID, get_active_sandbox_id

logger = logging.getLogger(__name__)


def _active_sandbox_id(db) -> str:
    try:
        return get_active_sandbox_id(db)
    except Exception:
        return DEFAULT_LOCAL_SANDBOX_ID


def _now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


# ── Directory helpers ──

def memory_root(data_dir: str | Path) -> Path:
    root = Path(data_dir) / "memory"
    root.mkdir(parents=True, exist_ok=True)
    return root


def project_memory_dir(data_dir: str | Path, client_id: str) -> Path:
    d = memory_root(data_dir) / "projects" / client_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def event_line_memory_dir(data_dir: str | Path, client_id: str) -> Path:
    d = project_memory_dir(data_dir, client_id) / "event_lines"
    d.mkdir(parents=True, exist_ok=True)
    return d


def weekly_memory_dir(data_dir: str | Path) -> Path:
    d = memory_root(data_dir) / "weekly"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ── Read / Write helpers ──

def read_memory_file(path: Path) -> str:
    """Read a memory .md file. Returns empty string if not exists."""
    if path.exists():
        return path.read_text(encoding="utf-8")
    return ""


def write_memory_file(path: Path, content: str) -> None:
    """Write a memory .md file with sync metadata."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _frontmatter(metadata: dict[str, Any]) -> str:
    """Generate YAML frontmatter."""
    lines = ["---"]
    for k, v in metadata.items():
        lines.append(f"{k}: {v}")
    lines.append("---")
    return "\n".join(lines)


# ── Project Memory ──

def read_project_memory(data_dir: str | Path, client_id: str) -> str:
    path = project_memory_dir(data_dir, client_id) / "project_memory.md"
    return read_memory_file(path)


def write_project_memory(
    data_dir: str | Path,
    client_id: str,
    client_name: str,
    content: str,
) -> Path:
    path = project_memory_dir(data_dir, client_id) / "project_memory.md"
    full = _frontmatter({
        "project": client_name,
        "client_id": client_id,
        "updated": _now_iso(),
        "syncedAt": "",  # Reserved for cloud sync
    }) + "\n\n" + content
    write_memory_file(path, full)
    logger.info("[local-memory] wrote project_memory for %s (%d chars)", client_name, len(content))
    try:
        update_memory_index(data_dir)
        record_memory_operation(data_dir)
    except Exception:
        pass
    return path


# ── Event Line Memory ──

def read_event_line_memory(data_dir: str | Path, client_id: str, eline_id: str) -> str:
    path = event_line_memory_dir(data_dir, client_id) / f"{eline_id}.md"
    return read_memory_file(path)


def write_event_line_memory(
    data_dir: str | Path,
    client_id: str,
    eline_id: str,
    eline_name: str,
    client_name: str,
    content: str,
) -> Path:
    path = event_line_memory_dir(data_dir, client_id) / f"{eline_id}.md"
    full = _frontmatter({
        "event_line": eline_name,
        "event_line_id": eline_id,
        "project": client_name,
        "client_id": client_id,
        "updated": _now_iso(),
        "syncedAt": "",
    }) + "\n\n" + content
    write_memory_file(path, full)
    logger.info("[local-memory] wrote event_line memory for %s/%s (%d chars)", client_name, eline_name, len(content))
    try:
        update_memory_index(data_dir)
        record_memory_operation(data_dir)
    except Exception:
        pass
    return path


def _strip_frontmatter_markdown(content: str) -> str:
    if not content.startswith("---"):
        return content
    lines = content.splitlines()
    if not lines or lines[0] != "---":
        return content
    for index in range(1, len(lines)):
        if lines[index] == "---":
            return "\n".join(lines[index + 1 :]).lstrip("\n")
    return content


def rehome_event_line_memory(
    data_dir: str | Path,
    source_client_id: str | None,
    target_client_id: str,
    eline_id: str,
    eline_name: str,
    target_client_name: str,
) -> Path | None:
    normalized_target_client_id = str(target_client_id or "").strip()
    if not normalized_target_client_id:
        return None

    source_path = (
        event_line_memory_dir(data_dir, source_client_id) / f"{eline_id}.md"
        if source_client_id
        else None
    )
    target_path = event_line_memory_dir(data_dir, normalized_target_client_id) / f"{eline_id}.md"

    raw_content = ""
    if source_path and source_path.exists():
        raw_content = read_memory_file(source_path)
    elif target_path.exists():
        raw_content = read_memory_file(target_path)
    else:
        return None

    body = _strip_frontmatter_markdown(raw_content)
    written_path = write_event_line_memory(
        data_dir,
        normalized_target_client_id,
        eline_id,
        eline_name,
        target_client_name,
        body,
    )

    if source_path and source_path.exists() and source_path != written_path:
        source_path.unlink()

    return written_path


# ── Weekly Snapshot ──

def read_weekly_memory(data_dir: str | Path, week_label: str) -> str:
    path = weekly_memory_dir(data_dir) / f"{week_label}.md"
    return read_memory_file(path)


def write_weekly_memory(
    data_dir: str | Path,
    week_label: str,
    content: str,
) -> Path:
    path = weekly_memory_dir(data_dir) / f"{week_label}.md"
    full = _frontmatter({
        "week": week_label,
        "updated": _now_iso(),
        "syncedAt": "",
    }) + "\n\n" + content
    write_memory_file(path, full)
    logger.info("[local-memory] wrote weekly memory for %s (%d chars)", week_label, len(content))
    try:
        update_memory_index(data_dir)
        record_memory_operation(data_dir)
    except Exception:
        pass
    return path


# ── Quote extraction ──

QUOTE_EXTRACTION_PROMPT = """从以下工作内容中提取经验金句。

来源类型：{source_type}
内容：{content}

提炼规则：
1. 像名人名言格式——精炼、有力、一读就记住
2. 必须有具体场景支撑（不要空洞的大道理）
3. 必须是可迁移的（别人遇到类似情况能用）
4. 保留原作者的判断视角（不要改到认不出来）
5. 每条不超过 50 字
6. 只提取真正有价值的，宁可不提也不凑数

返回 JSON：{{"quotes": [{{"text": "金句", "source": "来源简述"}}]}}
如果没有值得提取的金句，返回 {{"quotes": []}}"""


def extract_quotes_from_text(
    ai_service: Any,
    content: str,
    source_type: str,
    *,
    max_quotes: int = 2,
) -> list[dict[str, str]]:
    """Extract golden quotes from text using AI. Returns list of {text, source}."""
    if not content or len(content) < 50:
        return []
    health = ai_service.get_health()
    if health.provider == "mock" or not health.ready:
        return []
    try:
        prompt = QUOTE_EXTRACTION_PROMPT.format(
            source_type=source_type,
            content=content[:3000],
        )
        raw = ai_service._qwen_generate(
            prompt=prompt,
            system_instruction="你是益语智库的经验提炼助手。只返回 JSON，不要解释。",
            response_schema={"type": "object", "properties": {"quotes": {"type": "array", "items": {"type": "object", "properties": {"text": {"type": "string"}, "source": {"type": "string"}}, "required": ["text", "source"]}}}, "required": ["quotes"]},
            timeout_seconds=20.0,
            max_tokens=300,
            temperature=0.4,
            top_p=0.9,
            enable_thinking=False,
        )
        if isinstance(raw, dict):
            quotes = raw.get("quotes", [])
            return [q for q in quotes[:max_quotes] if isinstance(q, dict) and q.get("text")]
        return []
    except Exception:
        return []


def save_pending_quotes(
    db: Any,
    quotes: list[dict[str, str]],
    user_id: str = "user_guyuan",
    user_name: str = "顾源源",
    *,
    author_display_name: str = "",
    exp_wall_source_type: str = "client_analysis",
    exp_wall_source_object_id: str = "",
    exp_wall_category: str = "方法论",
    sandbox_id: str = "sbx_local_default",
) -> int:
    """Save extracted quotes as pending captures + push to organization exp wall.

    Writes two tables:
      - growth_signal_events / growth_capture_states (个人捕获池，待加工)
      - exp_wall_quotes (组织墙，立刻可见、可被点赞复用)
    exp_wall_source_type 必须在 {task, meeting, document, client_analysis, ai_chat}。
    """
    from uuid import uuid4 as _uuid4
    from app.services.exp_wall_service import SOURCE_TYPES, insert_quote, quotes_are_near_duplicate

    saved = 0
    now = _now_iso()
    display_name = str(author_display_name or "").strip() or str(user_name or "").strip()
    if not display_name:
        try:
            historical_author = db.fetchone(
                """
                SELECT author_display_name
                FROM exp_wall_quotes
                WHERE author_user_id = ? AND COALESCE(author_display_name, '') <> ''
                ORDER BY COALESCE(updated_at, created_at) DESC
                LIMIT 1
                """,
                (user_id,),
            )
            display_name = str(historical_author["author_display_name"] or "").strip() if historical_author else ""
        except Exception:
            display_name = ""
    if not display_name:
        display_name = "当前用户"

    batch_texts: list[str] = []
    for q in quotes:
        text = str(q.get("text", "")).strip()
        source = str(q.get("source", "")).strip()
        if not text:
            continue
        if any(quotes_are_near_duplicate(text, existing) for existing in batch_texts):
            continue
        try:
            existing_rows = db.fetchall(
                """
                SELECT quote_text
                FROM exp_wall_quotes
                WHERE author_user_id = ?
                  AND status = 'active'
                  AND COALESCE(sandbox_id, ?) = ?
                ORDER BY COALESCE(created_at, extracted_at) DESC
                LIMIT 300
                """,
                (user_id, "sbx_local_default", sandbox_id),
            )
            if any(quotes_are_near_duplicate(text, str(row["quote_text"] or "")) for row in existing_rows):
                continue
        except Exception:
            pass
        sig_id = f"gse_{_uuid4().hex[:10]}"
        stable_source_id = str(exp_wall_source_object_id or "").strip()
        signal_source_id = stable_source_id or source
        signal_context = {
            "insightQuote": text,
            "insightSourceLabel": f"来源：{source}",
            "contextSummary": f"来源：{source}",
            "enriched": True,
        }
        if stable_source_id:
            signal_context.update(
                {
                    "sourceObjectId": stable_source_id,
                    "sourceObjectType": exp_wall_source_type,
                }
            )
        try:
            db.execute(
                """INSERT INTO growth_signal_events(id, sandbox_id, user_id, user_name, source_type, source_id, raw_text, context_json, dedupe_key, created_at)
                VALUES(?, ?, ?, ?, 'review_insight_pending', ?, ?, ?, ?, ?)""",
                (sig_id, _active_sandbox_id(db), user_id, display_name, signal_source_id, text,
                 json.dumps(signal_context, ensure_ascii=False),
                 f"quote_{text[:30]}", now),
            )
            db.execute(
                """INSERT OR IGNORE INTO growth_capture_states(id, user_id, signal_id, status, reason, created_at, updated_at)
                VALUES(?, ?, ?, 'open', ?, ?, ?)""",
                (f"gc_{_uuid4().hex[:10]}", user_id, sig_id, f"AI从{source}中提炼", now, now),
            )
            # 真5/27 阶段 1 · mark signal pending → 后台 worker push 云端
            try:
                from app.services.growth_sync import mark_signal_pending
                mark_signal_pending(db, sig_id)
            except Exception as _exc:
                import logging
                logging.getLogger(__name__).warning("mark signal pending (local_memory) failed: %s", _exc)
            saved += 1
        except Exception:
            pass
        try:
            wall_source = exp_wall_source_type if exp_wall_source_type in SOURCE_TYPES else "client_analysis"
            existing = db.fetchone(
                "SELECT id FROM exp_wall_quotes WHERE author_user_id = ? AND quote_text = ? AND status = 'active' LIMIT 1",
                (user_id, text),
            )
            if not existing:
                insert_quote(
                    db,
                    author_user_id=user_id,
                    quote_text=text,
                    source_excerpt=source[:500],
                    source_type=wall_source,
                    source_object_id=exp_wall_source_object_id,
                    category=exp_wall_category,
                    sandbox_id=sandbox_id,
                    author_display_name=display_name,
                    now=now,
                )
                batch_texts.append(text)
        except Exception:
            pass
    return saved


_SOURCE_LIFECYCLE_ACTOR = "system:source_lifecycle"
_SOURCE_LIFECYCLE_CAPTURE_REASON_PREFIX = "source_lifecycle_revoked:"


def project_document_quote_lifecycle(
    db: Any,
    *,
    document_id: str,
    sandbox_id: str,
    active: bool,
    legacy_source_labels: list[str] | tuple[str, ...] = (),
) -> dict[str, int]:
    """Project a document revoke/restore into its growth derivatives.

    ``growth_signal_events`` has no lifecycle column, so an open capture is
    closed through ``growth_capture_states`` while the immutable signal row is
    retained for audit.  Experience-wall quotes are soft-deleted and can be
    reactivated only when this lifecycle projector (rather than a user)
    deleted them.

    Older attachment extraction stored a display filename in ``source_id`` and
    left ``source_object_id`` empty.  During revoke we repair only rows in the
    same sandbox whose source label/excerpt matches the authoritative document,
    then persist the stable document id so later restores no longer need the
    legacy fallback.
    """

    stable_document_id = str(document_id or "").strip()
    stable_sandbox_id = str(sandbox_id or "").strip()
    if not stable_document_id or not stable_sandbox_id:
        return {"signals": 0, "captures": 0, "quotes": 0}

    labels = tuple(
        dict.fromkeys(
            str(item or "").strip()
            for item in legacy_source_labels
            if str(item or "").strip()
        )
    )
    timestamp = _now_iso()
    lifecycle_reason = (
        f"{_SOURCE_LIFECYCLE_CAPTURE_REASON_PREFIX}{stable_document_id}"
    )

    signal_clauses = [
        "source_id = ?",
        "json_extract(context_json, '$.sourceObjectId') = ?",
    ]
    signal_params: list[Any] = [stable_document_id, stable_document_id]
    if not active and labels:
        placeholders = ", ".join("?" for _ in labels)
        signal_clauses.append(f"source_id IN ({placeholders})")
        signal_params.extend(labels)
    signal_rows = db.fetchall(
        f"""
        SELECT id, raw_text, context_json
        FROM growth_signal_events
        WHERE COALESCE(sandbox_id, ?) = ?
          AND source_type = 'review_insight_pending'
          AND ({' OR '.join(signal_clauses)})
        """,
        (
            DEFAULT_LOCAL_SANDBOX_ID,
            stable_sandbox_id,
            *signal_params,
        ),
    )
    signal_ids = [str(row["id"]) for row in signal_rows]
    signal_texts = tuple(
        dict.fromkeys(
            str(row["raw_text"] or "").strip()
            for row in signal_rows
            if str(row["raw_text"] or "").strip()
        )
    )

    if not active:
        for row in signal_rows:
            context = {}
            try:
                decoded = json.loads(str(row["context_json"] or "{}"))
                if isinstance(decoded, dict):
                    context = decoded
            except Exception:
                context = {}
            context.update(
                {
                    "sourceObjectId": stable_document_id,
                    "sourceObjectType": "document",
                    "sourceLifecycleStatus": "revoked",
                }
            )
            db.execute(
                """
                UPDATE growth_signal_events
                SET source_id = ?, context_json = ?, updated_at = ?,
                    sync_status = 'pending', pending_sync_action = 'upsert'
                WHERE id = ?
                  AND COALESCE(sandbox_id, ?) = ?
                """,
                (
                    stable_document_id,
                    json.dumps(context, ensure_ascii=False),
                    timestamp,
                    str(row["id"]),
                    DEFAULT_LOCAL_SANDBOX_ID,
                    stable_sandbox_id,
                ),
            )
    else:
        for row in signal_rows:
            context = {}
            try:
                decoded = json.loads(str(row["context_json"] or "{}"))
                if isinstance(decoded, dict):
                    context = decoded
            except Exception:
                context = {}
            context.update(
                {
                    "sourceObjectId": stable_document_id,
                    "sourceObjectType": "document",
                    "sourceLifecycleStatus": "active",
                }
            )
            db.execute(
                """
                UPDATE growth_signal_events
                SET context_json = ?, updated_at = ?,
                    sync_status = 'pending', pending_sync_action = 'upsert'
                WHERE id = ?
                  AND COALESCE(sandbox_id, ?) = ?
                """,
                (
                    json.dumps(context, ensure_ascii=False),
                    timestamp,
                    str(row["id"]),
                    DEFAULT_LOCAL_SANDBOX_ID,
                    stable_sandbox_id,
                ),
            )

    capture_count = 0
    if signal_ids:
        placeholders = ", ".join("?" for _ in signal_ids)
        if active:
            capture_count = int(
                db.scalar(
                    f"""
                    SELECT COUNT(*)
                    FROM growth_capture_states
                    WHERE signal_id IN ({placeholders})
                      AND status = 'dismissed' AND reason = ?
                    """,
                    (*signal_ids, lifecycle_reason),
                )
                or 0
            )
            db.execute(
                f"""
                UPDATE growth_capture_states
                SET status = 'open', reason = '', updated_at = ?
                WHERE signal_id IN ({placeholders})
                  AND status = 'dismissed' AND reason = ?
                """,
                (timestamp, *signal_ids, lifecycle_reason),
            )
        else:
            capture_count = int(
                db.scalar(
                    f"""
                    SELECT COUNT(*)
                    FROM growth_capture_states
                    WHERE signal_id IN ({placeholders}) AND status = 'open'
                    """,
                    tuple(signal_ids),
                )
                or 0
            )
            db.execute(
                f"""
                UPDATE growth_capture_states
                SET status = 'dismissed', reason = ?, updated_at = ?
                WHERE signal_id IN ({placeholders}) AND status = 'open'
                """,
                (lifecycle_reason, timestamp, *signal_ids),
            )

    quote_clauses = ["source_object_id = ?"]
    quote_params: list[Any] = [stable_document_id]
    if not active and labels:
        placeholders = ", ".join("?" for _ in labels)
        quote_clauses.append(
            f"(COALESCE(source_object_id, '') = '' AND source_excerpt IN ({placeholders}))"
        )
        quote_params.extend(labels)
    if not active and signal_texts:
        placeholders = ", ".join("?" for _ in signal_texts)
        quote_clauses.append(
            f"(COALESCE(source_object_id, '') = '' AND quote_text IN ({placeholders}))"
        )
        quote_params.extend(signal_texts)
    quote_rows = db.fetchall(
        f"""
        SELECT id
        FROM exp_wall_quotes
        WHERE COALESCE(sandbox_id, ?) = ?
          AND ({' OR '.join(quote_clauses)})
          AND status = ?
          {"" if not active else "AND deleted_by_user_id = ?"}
        """,
        (
            DEFAULT_LOCAL_SANDBOX_ID,
            stable_sandbox_id,
            *quote_params,
            "active" if not active else "deleted",
            *(() if not active else (_SOURCE_LIFECYCLE_ACTOR,)),
        ),
    )
    quote_ids = [str(row["id"]) for row in quote_rows]
    if quote_ids:
        placeholders = ", ".join("?" for _ in quote_ids)
        if active:
            db.execute(
                f"""
                UPDATE exp_wall_quotes
                SET status = 'active', deleted_by_user_id = NULL,
                    deleted_at = NULL, updated_at = ?,
                    sync_status = 'pending', pending_sync_action = 'upsert'
                WHERE id IN ({placeholders})
                  AND status = 'deleted' AND deleted_by_user_id = ?
                  AND COALESCE(sandbox_id, ?) = ?
                """,
                (
                    timestamp,
                    *quote_ids,
                    _SOURCE_LIFECYCLE_ACTOR,
                    DEFAULT_LOCAL_SANDBOX_ID,
                    stable_sandbox_id,
                ),
            )
        else:
            db.execute(
                f"""
                UPDATE exp_wall_quotes
                SET source_type = 'document', source_object_id = ?,
                    status = 'deleted', deleted_by_user_id = ?,
                    deleted_at = ?, updated_at = ?,
                    sync_status = 'pending', pending_sync_action = 'upsert'
                WHERE id IN ({placeholders}) AND status = 'active'
                  AND COALESCE(sandbox_id, ?) = ?
                """,
                (
                    stable_document_id,
                    _SOURCE_LIFECYCLE_ACTOR,
                    timestamp,
                    timestamp,
                    *quote_ids,
                    DEFAULT_LOCAL_SANDBOX_ID,
                    stable_sandbox_id,
                ),
            )

    return {
        "signals": len(signal_ids),
        "captures": capture_count,
        "quotes": len(quote_ids),
    }


# ── Memory Index ──

def update_memory_index(data_dir: str | Path) -> None:
    """Rebuild MEMORY_INDEX.md from current memory files."""
    from datetime import datetime as _dt
    root = memory_root(data_dir)
    lines = [
        "# 益语智库本地记忆索引",
        f"更新时间：{_dt.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        "## 组织",
    ]
    org_path = root / "org_memory.md"
    if org_path.exists():
        lines.append("- [组织记忆](org_memory.md) — 益语定位、团队、市场、业务")

    lines.extend(["", "## 项目"])
    proj_dir = root / "projects"
    has_projects = False
    if proj_dir.exists():
        for cid_dir in sorted(proj_dir.iterdir()):
            if not cid_dir.is_dir():
                continue
            pm = cid_dir / "project_memory.md"
            if pm.exists():
                has_projects = True
                lines.append(f"- [{cid_dir.name}](projects/{cid_dir.name}/project_memory.md)")
                el_dir = cid_dir / "event_lines"
                if el_dir.exists():
                    for el_file in sorted(el_dir.glob("*.md")):
                        lines.append(f"  - [{el_file.stem}](projects/{cid_dir.name}/event_lines/{el_file.name})")
    if not has_projects:
        lines.append("- （尚无项目记忆）")

    lines.extend(["", "## 周快照"])
    weekly_dir = root / "weekly"
    has_weekly = False
    if weekly_dir.exists():
        for wf in sorted(weekly_dir.glob("*.md"), reverse=True)[:8]:
            has_weekly = True
            lines.append(f"- [{wf.stem}](weekly/{wf.name})")
    if not has_weekly:
        lines.append("- （尚无周快照）")

    (root / "MEMORY_INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info("[local-memory] updated MEMORY_INDEX.md")


# ── Dream (memory consolidation) ──

def should_dream(data_dir: str | Path) -> bool:
    """Check if it's time to consolidate memories (24h since last + 3 meaningful operations)."""
    root = memory_root(data_dir)
    dream_state_path = root / ".dream_state.json"
    try:
        if dream_state_path.exists():
            state = json.loads(dream_state_path.read_text(encoding="utf-8"))
            last_dream = state.get("lastDreamAt", "")
            ops_since = state.get("opsSinceDream", 0)
            if last_dream:
                from datetime import datetime as _dt
                last = _dt.fromisoformat(last_dream)
                hours_ago = (_dt.now() - last).total_seconds() / 3600
                return hours_ago >= 1 and ops_since >= 3
            return ops_since >= 3
        return False  # No state yet, wait for first operations
    except Exception:
        return False


def record_memory_operation(data_dir: str | Path) -> None:
    """Record that a meaningful memory operation happened (for dream trigger)."""
    root = memory_root(data_dir)
    dream_state_path = root / ".dream_state.json"
    try:
        state = {}
        if dream_state_path.exists():
            state = json.loads(dream_state_path.read_text(encoding="utf-8"))
        state["opsSinceDream"] = state.get("opsSinceDream", 0) + 1
        state["lastOpAt"] = _now_iso()
        if "lastDreamAt" not in state:
            state["lastDreamAt"] = _now_iso()  # Initialize
        dream_state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def run_dream_cycle(data_dir: str | Path, ai_service: Any = None, db: Any = None) -> dict[str, int]:
    """
    记忆整理周期 — "做梦"。

    借鉴 Claude Code AutoDream 的做法：
    - 不重读原始文档（成本太高）
    - 用定向搜索从已有记忆中找信号
    - 合并重复、解决矛盾、升级认知

    Phase 1: Orient — 扫描所有记忆文件
    Phase 2: Cross-pollinate — 从周记忆中提取关键判断，写回 project_memory
    Phase 3: Formal-fact gate — AI 整理结果只留在派生记忆，不直写正式事实层
    Phase 4: Trim — 裁剪超长文件
    Phase 5: Index — 更新索引
    """
    root = memory_root(data_dir)
    stats = {
        "files_scanned": 0, "files_trimmed": 0, "index_updated": False,
        "cross_pollinated": 0, "facts_synced": 0,
    }

    all_memory_files: list[Path] = list(root.glob("**/*.md"))
    stats["files_scanned"] = len(all_memory_files)

    # ── Phase 2: Cross-pollinate — 从周记忆提取信号写回项目记忆 ──
    weekly_dir = root / "weekly"
    if weekly_dir.exists():
        # 找最新的周记忆
        weekly_files = sorted(weekly_dir.glob("*.md"), reverse=True)
        for wf in weekly_files[:2]:  # 只处理最近 2 周
            weekly_content = wf.read_text(encoding="utf-8")
            if len(weekly_content) < 100:
                continue

            # 定向搜索：提取"需要关注"、"卡点汇总"、"下周提示"部分
            signals: dict[str, list[str]] = {"关注": [], "卡点": [], "提示": []}
            current_section = ""
            for line in weekly_content.split("\n"):
                stripped = line.strip()
                if "需要关注" in stripped or "风险" in stripped:
                    current_section = "关注"
                elif "卡点" in stripped or "阻塞" in stripped:
                    current_section = "卡点"
                elif "下周" in stripped or "提示" in stripped:
                    current_section = "提示"
                elif "正常推进" in stripped or "## " in stripped:
                    current_section = ""
                elif current_section and stripped.startswith("•"):
                    signals[current_section].append(stripped.lstrip("• ").strip())

            # 把信号写回对应的项目记忆
            proj_root = root / "projects"
            if proj_root.exists():
                for cid_dir in proj_root.iterdir():
                    if not cid_dir.is_dir() or cid_dir.name in ("general", "."):
                        continue
                    pm_path = cid_dir / "project_memory.md"
                    if not pm_path.exists():
                        continue
                    pm_content = pm_path.read_text(encoding="utf-8")
                    # 检查该项目名是否出现在周记忆的信号中
                    client_signals = []
                    for section, items in signals.items():
                        for item in items:
                            # 简单匹配：如果信号中包含项目文件夹对应的客户关键词
                            if cid_dir.name in weekly_content and any(kw in item for kw in _extract_keywords_from_path(pm_content)):
                                client_signals.append(f"[{section}] {item}")

                    if client_signals and "## 做梦整理" not in pm_content:
                        # 追加到项目记忆末尾
                        week_label = wf.stem
                        addition = f"\n\n## 做梦整理（{week_label}）\n" + "\n".join(f"- {s}" for s in client_signals[:5])
                        pm_path.write_text(pm_content + addition, encoding="utf-8")
                        stats["cross_pollinated"] += 1

    # ── Phase 3: Formal-fact gate ──
    # “做梦整理”会合并、概括甚至推断周记忆，属于故事/延伸层的 AI 派生内容。
    # 它可以继续帮助下一轮整理，但不能绕过“原始来源 → 候选 → 澄清/确认”主线，
    # 直接写入 memory_facts。历史 dream_cycle 行由统一正式事实谓词隔离并保留审计。
    # 等组织级候选具备精确 sandbox/organization、来源快照和确认回执后，才允许在
    # 独立的候选晋级服务中恢复“同步”；这里故意保持 facts_synced=0 作为兼容回执。
    del db

    # ── Phase 4: Trim — 裁剪超长文件 ──
    SIZE_LIMITS = {
        "org_memory.md": 4000,
        "project_memory.md": 3000,
        "MEMORY_INDEX.md": 5000,
    }
    DEFAULT_LIMIT = 2000

    for mf in all_memory_files:
        if mf.name.startswith("."):
            continue
        limit = SIZE_LIMITS.get(mf.name, DEFAULT_LIMIT)
        content = mf.read_text(encoding="utf-8")
        if len(content) > limit * 1.5:
            if "---" in content:
                parts = content.split("---", 2)
                if len(parts) >= 3:
                    frontmatter = f"---{parts[1]}---"
                    body = parts[2].strip()
                    if len(body) > limit:
                        body = body[:limit].rsplit("\n", 1)[0] + "\n\n（记忆已自动精简，保留核心内容）"
                        mf.write_text(f"{frontmatter}\n\n{body}\n", encoding="utf-8")
                        stats["files_trimmed"] += 1

    # ── Phase 5: Update index ──
    try:
        update_memory_index(data_dir)
        stats["index_updated"] = True
    except Exception:
        pass

    # Update dream state
    dream_state_path = root / ".dream_state.json"
    try:
        dream_state_path.write_text(json.dumps({
            "lastDreamAt": _now_iso(),
            "opsSinceDream": 0,
            "lastStats": stats,
        }, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

    logger.info("[local-memory] dream cycle complete: %s", stats)
    return stats


def _extract_keywords_from_path(content: str) -> list[str]:
    """从项目记忆内容中提取关键词用于匹配。"""
    keywords = []
    for line in content.split("\n")[:10]:
        stripped = line.strip()
        if stripped.startswith("project:") or stripped.startswith("event_line:"):
            val = stripped.split(":", 1)[1].strip()
            if val:
                keywords.append(val)
                # 也加入短名
                for part in val.split():
                    if len(part) >= 2:
                        keywords.append(part)
    return keywords[:10] if keywords else ["_no_match_"]


# ── Aggregate reader for AI context ──

def gather_project_context_for_ai(
    data_dir: str | Path,
    client_ids: list[str],
    event_line_ids: list[str] | None = None,
) -> str:
    """
    Gather explicitly scoped client/event-line memory for AI consumption.

    这里故意不再读取全局 org_memory、general 目录、未点名客户目录或旧版全局
    附件缓存。调用方若需要组织记忆或附件全文，必须从已验证 sandbox/权限的
    数据链显式传入，不能由这个文件读取器自行扩大范围。
    """
    parts: list[str] = []
    scoped_client_ids = list(dict.fromkeys(
        str(client_id or "").strip()
        for client_id in client_ids
        if str(client_id or "").strip()
    ))
    scoped_event_line_ids = {
        str(event_line_id or "").strip()
        for event_line_id in (event_line_ids or [])
        if str(event_line_id or "").strip()
    }
    event_line_scope_requested = event_line_ids is not None

    for cid in scoped_client_ids:
        pm = read_project_memory(data_dir, cid)
        if pm:
            parts.append(f"【项目记忆】\n{pm}")

        # Event line memories under this project
        el_dir = event_line_memory_dir(data_dir, cid)
        if el_dir.exists():
            for md_file in sorted(el_dir.glob("*.md")):
                eid = md_file.stem
                if event_line_scope_requested and eid not in scoped_event_line_ids:
                    continue
                el_text = read_memory_file(md_file)
                if el_text:
                    parts.append(f"【事件线记忆】\n{el_text}")

    return "\n\n".join(parts)
