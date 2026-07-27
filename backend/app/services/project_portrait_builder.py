"""项目画像构建器 — 从公开客户材料生成 3 类可撤销派生候选。

设计原则:
  · 一次性 LLM 调用 (输入: 现有字典 + atomic_facts + event_lines, 输出: 3 类结构化数据)
  · 不重新抽 atomic_facts (那是 ingest 的工作), 只在已有事实上推关联
  · viewer 无关的客户画像不读取或写回 tasks；任务域合同冻结前保持隔离
"""
from __future__ import annotations

import json
import hashlib
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping

from app.db import Database
from app.services.ai import AiInvocationError, AiService


# ============================================================
# 1. tasks.glossary_term_ids 回填 (regex 匹配, 不调 LLM)
# ============================================================


def backfill_task_glossary_links_in_transaction(conn: Any, client_id: str) -> dict[str, int]:
    """Deprecated safety shim: portrait no longer mutates task authority."""

    del conn, client_id
    return {"task_with_links": 0, "total_links": 0}


def backfill_task_glossary_links(db: Database, client_id: str) -> dict[str, int]:
    """Deprecated no-op retained only for a short caller compatibility window."""

    del db, client_id
    return {"task_with_links": 0, "total_links": 0}


# ============================================================
# 2. LLM 一次性抽: 关联 / 风险 / 承诺
# ============================================================


PORTRAIT_OUTPUT_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "relations": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "subject_term": {"type": "STRING"},
                    "predicate": {"type": "STRING"},
                    "object_term": {"type": "STRING"},
                    "confidence": {"type": "STRING", "enum": ["high", "medium", "low"]},
                    "evidence": {"type": "STRING"},
                },
            },
        },
        "risk_signals": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "signal_kind": {"type": "STRING", "enum": ["business_env", "relationship", "delivery", "other"]},
                    "title": {"type": "STRING"},
                    "description": {"type": "STRING"},
                    "severity": {"type": "STRING", "enum": ["low", "medium", "high", "critical"]},
                    "related_terms": {"type": "ARRAY", "items": {"type": "STRING"}},
                },
            },
        },
        "commitments": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "committer": {"type": "STRING"},
                    "recipient": {"type": "STRING"},
                    "commitment_type": {"type": "STRING", "enum": ["delivery", "payment", "configuration", "meeting", "other"]},
                    "content": {"type": "STRING"},
                    "deadline": {"type": "STRING"},
                    "status": {"type": "STRING", "enum": ["pending", "fulfilled", "overdue", "cancelled"]},
                    "related_terms": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "source_type": {"type": "STRING"},
                },
            },
        },
    },
    "required": ["relations", "risk_signals", "commitments"],
}


SYSTEM_PROMPT = """你是企业知识图谱工程师, 任务: 给某客户的『项目画像』补三类结构化数据。

== 1. relations (字典 term 之间的关联关系) ==

字典里已有 N 个 term (项目/人物/机构/业务术语/规则). 但 term 之间的"边"还没建。
你的工作: 推断**哪些 term 之间有业务关系**, 例如:
  · 笑雨老师 → 负责 → 教师赋能项目
  · 测试项目A → 包含 → 朋辈关怀员培训
  · 张真老师 → 对接 → 战略陪伴 (与益语的对接人)
  · 2026-05-16 → 是关键节点 → 测试项目A (deadline 关联)

predicate 用中文动词 (负责/包含/对接/属于/服务/承诺/影响/涉及/...)。
只推**facts 里有据的关联**, 不推主观猜测。

== 2. risk_signals (风险信号) ==

风险 3 类:
  · business_env — 业务环境 (政策变化/竞品/市场)
  · relationship — 关系 (客户冷却/沟通中断/关键人变动)
  · delivery — 交付 (节点逾期风险/资源过载/质量风险)

例: "测试项目B出现青少年心理健康服务平台搭建方向" → business_env (severity=medium, related: 测试项目A/教师赋能)

== 3. commitments (承诺) ==

把 facts 里出现的**真实承诺**结构化:
  · committer (谁): 益语 / 客户机构名 / 具体人名
  · recipient (向谁): 同上
  · commitment_type: delivery/payment/configuration/meeting
  · content: 承诺内容
  · deadline: ISO 日期 (有就填)
  · status: pending (未到期) / fulfilled (已完成) / overdue (逾期) / cancelled

例:
  · 益语 → 客户 → delivery → "完成核心项目梳理诊断" → 2026-05-16 → pending
  · 张真 → 益语 → configuration → "提交项目相关资料" → 已 fulfilled

**严格只从 facts 抽**, 不臆测。
"""


def _build_portrait_prompt(
    glossary: list[dict[str, Any]],
    atomic_facts: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    event_lines: list[dict[str, Any]],
    client_name: str,
    *,
    glossary_pack: str = "",
) -> str:
    lines: list[str] = []
    if glossary_pack:
        lines.append(glossary_pack)
        lines.append("\n---\n")
    lines.append(f"# 客户: {client_name}\n")

    lines.append(f"\n## 字典 ({len(glossary)} term):")
    for g in glossary:
        aliases = g.get("aliases", [])
        alias_str = f" [别名: {', '.join(aliases[:3])}]" if aliases else ""
        lines.append(f"  · [{g['category']}] {g['term']}{alias_str}")

    lines.append(f"\n## atomic_facts ({len(atomic_facts)} 条, 高置信度):")
    for f in atomic_facts[:80]:
        lines.append(f"  · {f['subject'][:30]} | {f['attribute']} | {f['value'][:60]}")

    lines.append(f"\n## tasks ({len(tasks)} 条):")
    for t in tasks[:30]:
        ddl = f" ddl={t['deadline']}" if t.get("deadline") else ""
        lines.append(f"  · {t['title'][:50]} | owner={t['owner']}{ddl} | status={t['status']}")

    lines.append(f"\n## event_lines ({len(event_lines)} 条):")
    for el in event_lines:
        lines.append(f"  · {el['name']}: intent={el['intent'][:120]}")

    lines.append("\n请抽 relations / risk_signals / commitments, 标 related_terms 用字典 term canonical name (不是 id).")
    return "\n".join(lines)


class _TransactionView:
    """Expose the Database read protocol on the caller's SQLite transaction."""

    def __init__(self, conn: Any):
        self._conn = conn

    def execute(self, query: str, params: tuple = ()) -> Any:
        return self._conn.execute(query, params)

    def fetchone(self, query: str, params: tuple = ()) -> Any:
        return self._conn.execute(query, params).fetchone()

    def fetchall(self, query: str, params: tuple = ()) -> list[Any]:
        return self._conn.execute(query, params).fetchall()


def _scope_value(scope: Any, name: str) -> str:
    if isinstance(scope, Mapping):
        value = scope.get(name)
    else:
        value = getattr(scope, name, "")
    return str(value or "").strip()


def _normalized_scope(scope: Any, *, client_id: str) -> dict[str, str]:
    normalized = {
        "scope_type": "client",
        "client_id": str(client_id or "").strip(),
        "sandbox_id": _scope_value(scope, "sandbox_id"),
        "organization_id": _scope_value(scope, "organization_id"),
        # A project may trigger a client portrait, but never narrows its inputs.
        "trigger_project_id": _scope_value(scope, "project_id"),
    }
    if not normalized["client_id"] or not normalized["sandbox_id"]:
        raise ValueError("portrait client workspace scope is incomplete")
    scoped_client = _scope_value(scope, "client_id")
    if scoped_client and scoped_client != normalized["client_id"]:
        raise ValueError("portrait frozen scope belongs to another client")
    return normalized


def _task_glossary_links(
    glossary: list[dict[str, Any]], tasks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    phrases: list[tuple[str, str, str]] = []
    for row in glossary:
        term_id = str(row.get("id") or "")
        category = str(row.get("category") or "")
        for phrase in [row.get("term"), *(row.get("aliases") or [])]:
            normalized = str(phrase or "").strip()
            if normalized and term_id:
                phrases.append((normalized, term_id, category))
    phrases.sort(key=lambda item: (-len(item[0]), item[0], item[1]))
    frozen: list[dict[str, Any]] = []
    for task in tasks:
        text = f"{task.get('title') or ''} {task.get('description') or ''}"
        matched: list[str] = []
        for phrase, term_id, _category in phrases:
            if phrase in text and term_id not in matched:
                matched.append(term_id)
        frozen.append({"task_id": str(task.get("id") or ""), "term_ids": matched})
    return frozen


def _verified_glossary_pack(
    tx: _TransactionView,
    *,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
) -> tuple[str, list[dict[str, str]], set[str]]:
    """Build the verified pack only from attributes with exact living lineage."""

    rows = tx.fetchall(
        """
        SELECT ga.id, ga.updated_at, cg.term, ga.attribute_name, ga.value_text,
               ga.value_unit, ga.scope, ga.as_of_date, ga.source_evidence,
               ga.source_type, ga.source_doc_id, ga.verified_by
          FROM glossary_attributes ga
          JOIN client_glossary cg ON cg.id = ga.term_id
         WHERE ga.client_id = ? AND cg.client_id = ?
           AND ga.verification_status = 'verified'
         ORDER BY cg.term, ga.attribute_name, ga.id
        """,
        (client_id, client_id),
    )
    included: list[Any] = []
    entity_dependencies: list[dict[str, str]] = []
    source_ids: set[str] = set()
    governed_types = {
        "ai_inferred", "document", "document_ingest", "file_import", "v2_document",
    }
    for row in rows:
        source_type = str(row["source_type"] or "").strip().lower()
        source_doc_id = str(row["source_doc_id"] or "").strip()
        verifier = str(row["verified_by"] or "").strip().lower()
        governed = source_type in governed_types or verifier in {"auto_verify_rule", "ai", "system"}
        matched_sources: list[Any] = []
        if source_doc_id:
            matched_sources = tx.fetchall(
                """
                SELECT DISTINCT sr.source_id, sr.status, sr.sandbox_id,
                       COALESCE(sr.org_id, '') AS org_id,
                       sr.visibility_scope
                  FROM source_registry sr
                 WHERE sr.client_id = ?
                   AND (
                        sr.source_id = ? OR sr.raw_reference = ?
                        OR sr.raw_reference IN (
                            SELECT vd.id FROM v2_documents vd
                             WHERE vd.client_id = ?
                               AND (vd.id = ? OR vd.document_id = ?)
                        )
                        OR sr.raw_reference IN (
                            SELECT vd.id
                              FROM knowledge_documents kd
                              JOIN v2_documents vd
                                ON vd.document_id = kd.document_id
                               AND vd.client_id = kd.client_id
                             WHERE kd.id = ? AND kd.client_id = ?
                        )
                   )
                 ORDER BY sr.source_id
                """,
                (
                    client_id, source_doc_id, source_doc_id, client_id,
                    source_doc_id, source_doc_id, source_doc_id, client_id,
                ),
            )
        if governed and (
            not matched_sources
            or any(
                str(source["status"] or "") != "active"
                or str(source["sandbox_id"] or "") != sandbox_id
                or str(source["org_id"] or "") != organization_id
                or (
                    bool(organization_id)
                    and str(source["visibility_scope"] or "") != "project_public"
                )
                for source in matched_sources
            )
        ):
            continue
        if source_doc_id and matched_sources:
            matched_ids = {
                str(source["source_id"] or "").strip()
                for source in matched_sources
                if str(source["source_id"] or "").strip()
            }
            if governed:
                from app.services.derived_projection_access import (
                    eligible_client_project_portrait_source_ids,
                )

                eligible_ids = eligible_client_project_portrait_source_ids(
                    tx,
                    source_registry_ids=matched_ids,
                    client_id=client_id,
                    sandbox_id=sandbox_id,
                    organization_id=organization_id,
                    raise_on_error=True,
                )
                if eligible_ids != matched_ids:
                    continue
            source_ids.update(matched_ids)
        included.append(row)
        entity_dependencies.append(
            {
                "type": "glossary_attribute",
                "id": str(row["id"] or ""),
                "version": str(row["updated_at"] or ""),
            }
        )
    if not included:
        return "", entity_dependencies, source_ids
    lines = [
        "# ⭐⭐ 字典权威数据档案（人工审核 verified，最高引用优先级）",
        "以下值必须按术语、口径和日期分别引用，不得合并或臆测。",
    ]
    current_term = ""
    for row in included:
        term = str(row["term"] or "")
        if term != current_term:
            lines.append(f"## {term}")
            current_term = term
        scope_part = f" [scope={row['scope']}]" if row["scope"] else ""
        as_of = f" @{row['as_of_date']}" if row["as_of_date"] else ""
        unit = str(row["value_unit"] or "")
        lines.append(
            f"- **{row['attribute_name']}** = {row['value_text']}{unit}{scope_part}{as_of}"
            f" [📚 {term}.{row['attribute_name']}]"
        )
        if row["source_evidence"]:
            lines.append(f"  · 依据: {row['source_evidence']}")
    return "\n".join(lines), entity_dependencies, source_ids


def _collect_inputs_in_transaction(
    conn: Any,
    *,
    client_id: str,
    frozen_scope: Any,
) -> dict[str, Any]:
    from app.services.company_brain_context_builder import atomic_fact_authority_clause
    from app.services.derived_projection_access import (
        eligible_client_project_portrait_source_ids,
    )

    scope = _normalized_scope(frozen_scope, client_id=client_id)
    tx = _TransactionView(conn)
    owner = tx.fetchone(
        """
        SELECT c.id, c.name, c.updated_at, s.kind AS sandbox_kind
          FROM clients c
          JOIN sandboxes s ON s.id = c.sandbox_id
         WHERE c.id = ? AND c.sandbox_id = ?
           AND COALESCE(s.organization_id, '') = ? AND s.status = 'active'
           AND ((s.kind='local' AND COALESCE(s.organization_id, '')='')
             OR (s.kind='organization' AND COALESCE(s.organization_id, '')!=''))
        """,
        (client_id, scope["sandbox_id"], scope["organization_id"]),
    )
    if owner is None:
        raise PermissionError("portrait client workspace is no longer authorized")

    glossary_rows = tx.fetchall(
        """SELECT id, term, aliases_json, category, updated_at
             FROM client_glossary WHERE client_id = ? ORDER BY id""",
        (client_id,),
    )
    glossary: list[dict[str, Any]] = []
    term_name_to_id: dict[str, str] = {}
    entity_dependencies: list[dict[str, str]] = [
        {"type": "client", "id": client_id, "version": str(owner["updated_at"] or "")}
    ]
    for row in glossary_rows:
        try:
            aliases = json.loads(row["aliases_json"] or "[]")
        except Exception:
            aliases = []
        canonical = str(row["term"] or "")
        term_id = str(row["id"] or "")
        term_name_to_id[canonical] = term_id
        for alias in aliases:
            if isinstance(alias, str) and alias.strip():
                term_name_to_id[alias.strip()] = term_id
        glossary.append(
            {
                "id": term_id, "term": canonical, "aliases": aliases,
                "category": str(row["category"] or ""),
            }
        )
        entity_dependencies.append(
            {"type": "glossary_term", "id": term_id, "version": str(row["updated_at"] or "")}
        )

    authority_sql, authority_params = atomic_fact_authority_clause(
        tx,
        source_scope_requested=False,
        normalized_source_ids=[],
        project_id=None,
        organization_id=scope["organization_id"] or None,
        sandbox_id=scope["sandbox_id"],
        fact_alias="af",
    )
    atomic_fact_columns = {
        str(row["name"] or "")
        for row in tx.fetchall("PRAGMA table_info(atomic_facts)")
    }
    source_registry_select = (
        "COALESCE(af.source_registry_id, '') AS source_registry_id"
        if "source_registry_id" in atomic_fact_columns
        else "'' AS source_registry_id"
    )
    source_v2_select = (
        "COALESCE(af.source_v2_document_id, '') AS source_v2_document_id"
        if "source_v2_document_id" in atomic_fact_columns
        else "'' AS source_v2_document_id"
    )
    superseded_filter = (
        "AND COALESCE(af.superseded_by_id, '') = ''"
        if "superseded_by_id" in atomic_fact_columns
        else ""
    )
    public_fact_filter = ""
    public_fact_params: tuple[Any, ...] = ()
    if scope["organization_id"]:
        if "source_registry_id" not in atomic_fact_columns:
            # Legacy rows without stable source lineage cannot be proven public.
            public_fact_filter = "AND 0 = 1"
        else:
            public_fact_filter = """
           AND EXISTS (
                SELECT 1 FROM source_registry portrait_public_source
                 WHERE portrait_public_source.source_id = af.source_registry_id
                   AND portrait_public_source.client_id = af.client_id
                   AND portrait_public_source.sandbox_id = ?
                   AND COALESCE(portrait_public_source.org_id, '') = ?
                   AND portrait_public_source.status = 'active'
                   AND portrait_public_source.visibility_scope = 'project_public'
           )
            """
            public_fact_params = (scope["sandbox_id"], scope["organization_id"])
    atomic_rows = tx.fetchall(
        f"""
        SELECT af.id, af.subject_text AS subject, af.attribute,
               af.value_text AS value, af.confidence, af.updated_at,
               {source_registry_select},
               {source_v2_select}
          FROM atomic_facts af
         WHERE af.client_id=? AND af.status='active' AND af.confidence>=0.65
           {superseded_filter}
           {authority_sql}
           {public_fact_filter}
         ORDER BY af.confidence DESC, af.updated_at DESC, af.id LIMIT 100
        """,
        (client_id, *authority_params, *public_fact_params),
    )
    atomic_facts = [dict(row) for row in atomic_rows]
    for row in atomic_rows:
        entity_dependencies.append(
            {"type": "atomic_fact", "id": str(row["id"]), "version": str(row["updated_at"] or "")}
        )

    # COLLAB_SHARED is participant-scoped, not public.  Until Task Domain
    # Contract v1 defines an explicit public authority, tasks are excluded.
    tasks: list[dict[str, Any]] = []

    event_rows = tx.fetchall(
        """
        SELECT id, name, COALESCE(intent,'') AS intent,
               COALESCE(next_step,'') AS next_step, updated_at
          FROM event_lines
         WHERE primary_client_id = ?
           AND COALESCE(sandbox_id, '') = ?
           AND COALESCE(organization_id, '') = ?
           AND visibility_scope = 'project_public'
         ORDER BY updated_at DESC, id
        """,
        (client_id, scope["sandbox_id"], scope["organization_id"]),
    )
    event_lines = [dict(row) for row in event_rows]
    for row in event_rows:
        entity_dependencies.append(
            {"type": "event_line", "id": str(row["id"]), "version": str(row["updated_at"] or "")}
        )

    glossary_pack, attribute_dependencies, attribute_sources = _verified_glossary_pack(
        tx,
        client_id=client_id,
        sandbox_id=scope["sandbox_id"],
        organization_id=scope["organization_id"],
    )
    entity_dependencies.extend(attribute_dependencies)

    source_ids = {
        str(row["source_registry_id"] or "").strip()
        for row in atomic_rows
        if str(row["source_registry_id"] or "").strip()
    }
    source_ids.update(attribute_sources)
    v2_ids = sorted(
        {
            str(row["source_v2_document_id"] or "").strip()
            for row in atomic_rows
            if str(row["source_v2_document_id"] or "").strip()
        }
    )
    if v2_ids:
        placeholders = ",".join("?" for _ in v2_ids)
        source_ids.update(
            str(row["source_id"] or "")
            for row in tx.fetchall(
                f"""
                SELECT source_id FROM source_registry
                 WHERE raw_reference IN ({placeholders})
                   AND client_id = ? AND sandbox_id = ?
                   AND COALESCE(org_id, '') = ? AND status = 'active'
                """,
                (*v2_ids, client_id, scope["sandbox_id"], scope["organization_id"]),
            )
        )
    source_ids.discard("")
    if eligible_client_project_portrait_source_ids(
        tx,
        source_registry_ids=source_ids,
        client_id=client_id,
        sandbox_id=scope["sandbox_id"],
        organization_id=scope["organization_id"],
        raise_on_error=True,
    ) != source_ids:
        raise PermissionError("portrait input contains unauthorized source lineage")
    source_dependencies: list[dict[str, Any]] = []
    if source_ids:
        placeholders = ",".join("?" for _ in sorted(source_ids))
        source_rows = tx.fetchall(
            f"""
            SELECT source_id, lifecycle_version, content_hash,
                   COALESCE(version_id, '') AS version_id,
                   COALESCE(raw_reference, '') AS raw_reference
              FROM source_registry
             WHERE source_id IN ({placeholders})
               AND client_id = ? AND sandbox_id = ?
               AND COALESCE(org_id, '') = ? AND status = 'active'
             ORDER BY source_id
            """,
            (*sorted(source_ids), client_id, scope["sandbox_id"], scope["organization_id"]),
        )
        if len(source_rows) != len(source_ids):
            raise PermissionError("portrait source lineage changed during snapshot")
        source_dependencies = [
            {
                "id": str(row["source_id"]),
                "lifecycle_version": int(row["lifecycle_version"]),
                "content_hash": str(row["content_hash"] or ""),
                "version_id": str(row["version_id"] or ""),
                "raw_reference": str(row["raw_reference"] or ""),
            }
            for row in source_rows
        ]

    dependencies = {
        "sources": source_dependencies,
        "entities": sorted(
            entity_dependencies,
            key=lambda item: (item["type"], item["id"]),
        ),
    }
    sandbox_kind = str(owner["sandbox_kind"] or "")
    audience = {
        "kind": (
            "organization_public"
            if sandbox_kind == "organization"
            else "local_single_user"
        ),
        "materialVisibility": (
            "project_public" if sandbox_kind == "organization" else "local_single_user"
        ),
        "taskPolicy": "excluded_until_task_domain_contract_v1",
    }
    selection = {
        "contractVersion": "yiyu.client-project-portrait-selection.v1",
        "promptContractVersion": "yiyu.client-project-portrait-prompt.v1",
        "atomicFacts": {
            "limit": 100,
            "minimumConfidence": 0.65,
            "order": ["confidence_desc", "updated_at_desc", "id_asc"],
            "authority": "active_current_public_source_for_organization",
        },
        "eventLines": {
            "limit": None,
            "order": ["updated_at_desc", "id_asc"],
            "visibility": "project_public",
        },
        "glossary": {"order": ["id_asc"]},
        "verifiedGlossaryAttributes": {
            "verification": "verified_with_living_lineage"
        },
        "tasks": {"policy": "excluded"},
    }
    normalized_input = {
        "clientName": str(owner["name"] or client_id),
        "glossary": glossary,
        "termNameToId": term_name_to_id,
        "atomicFacts": atomic_facts,
        "eventLines": event_lines,
        "verifiedGlossaryPack": glossary_pack,
    }
    from app.services.projection_input_manifest import build_projection_input_manifest

    input_manifest = build_projection_input_manifest(
        projection_type="client_project_portrait",
        projection_id=client_id,
        scope={
            "clientId": client_id,
            "sandboxId": scope["sandbox_id"],
            "organizationId": scope["organization_id"],
        },
        audience_contract=audience,
        selection_contract=selection,
        normalized_input=normalized_input,
        dependencies=dependencies,
    )
    return {
        "scope": scope,
        "audience": audience,
        "selection": selection,
        "client_name": str(owner["name"] or client_id),
        "glossary": glossary,
        "term_name_to_id": term_name_to_id,
        "atomic_facts": atomic_facts,
        "tasks": tasks,
        "event_lines": event_lines,
        "glossary_pack": glossary_pack,
        "dependencies": dependencies,
        "input_manifest": input_manifest,
    }


def _canonical_hash(value: Any) -> str:
    raw = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def collect_portrait_input_snapshot(
    db: Database,
    client_id: str,
    frozen_scope: Any,
) -> dict[str, Any]:
    """Freeze all portrait inputs and lineage in one consistent read tx."""

    return db.run_in_transaction(
        lambda conn: _collect_inputs_in_transaction(
            conn,
            client_id=str(client_id or "").strip(),
            frozen_scope=frozen_scope,
        ),
        mode="DEFERRED",
    )


def portrait_input_fingerprint(snapshot: Any) -> str:
    if not isinstance(snapshot, dict):
        raise ValueError("portrait input snapshot must be an object")
    manifest = snapshot.get("input_manifest")
    if not isinstance(manifest, dict):
        raise ValueError("portrait input snapshot has no manifest")
    from app.services.projection_input_manifest import (
        projection_input_manifest_fingerprint,
    )

    return projection_input_manifest_fingerprint(manifest)


def current_portrait_input_manifest_versions(
    db: Database,
    *,
    client_id: str,
    dependency_ids: Any,
) -> dict[str, str]:
    """Resolve the live generic manifest version at a public read boundary."""

    client = str(client_id or "").strip()
    identifiers = {
        str(value or "").strip()
        for value in dependency_ids
        if str(value or "").strip()
    }
    if not client or identifiers != {client}:
        return {}
    owner = db.fetchone(
        """
        SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
          FROM clients c
          JOIN sandboxes s ON s.id = c.sandbox_id
         WHERE c.id = ? AND s.status = 'active'
           AND ((s.kind='local' AND COALESCE(s.organization_id, '')='')
             OR (s.kind='organization' AND COALESCE(s.organization_id, '')!=''))
        """,
        (client,),
    )
    if owner is None:
        return {}
    snapshot = collect_portrait_input_snapshot(
        db,
        client,
        {
            "client_id": client,
            "sandbox_id": str(owner["sandbox_id"] or ""),
            "organization_id": str(owner["organization_id"] or ""),
            "project_id": "",
        },
    )
    return {client: portrait_input_fingerprint(snapshot)}


def assert_portrait_input_snapshot_current_in_transaction(
    conn: Any,
    *,
    client_id: str,
    frozen_scope: Any,
    expected_snapshot: Any,
) -> dict[str, Any]:
    """Recompute the complete collector manifest in the caller transaction."""

    if not isinstance(expected_snapshot, Mapping):
        raise ValueError("portrait expected snapshot is invalid")
    expected_manifest = expected_snapshot.get("input_manifest")
    if not isinstance(expected_manifest, Mapping):
        raise ValueError("portrait expected snapshot has no input manifest")
    current = _collect_inputs_in_transaction(
        conn,
        client_id=str(client_id or "").strip(),
        frozen_scope=frozen_scope,
    )
    from app.services.projection_input_manifest import (
        assert_projection_input_manifest_matches,
    )

    assert_projection_input_manifest_matches(
        expected=expected_manifest,
        current=current["input_manifest"],
    )
    return current


def generate_prepared_portrait(ai: AiService, snapshot: Any) -> dict[str, Any]:
    """只从冻结快照调用一次模型，不读取或写入数据库。"""
    if not isinstance(snapshot, dict):
        return {"status": "bad_input", "error": "portrait snapshot is invalid"}
    health = ai.get_health()
    if not health.ready:
        return {"status": "ai_not_ready", "error": health.detail}

    prompt = _build_portrait_prompt(
        snapshot.get("glossary") or [], snapshot.get("atomic_facts") or [],
        [], snapshot.get("event_lines") or [],
        str(snapshot.get("client_name") or ""),
        glossary_pack=str(snapshot.get("glossary_pack") or ""),
    )

    try:
        result = ai._qwen_generate(  # noqa: SLF001
            prompt, SYSTEM_PROMPT, PORTRAIT_OUTPUT_SCHEMA,
            timeout_seconds=360.0, max_tokens=8000, temperature=0.2,
        )
    except AiInvocationError as exc:
        return {"status": "llm_failed", "error": f"{type(exc).__name__}: {getattr(exc, 'detail', str(exc))[:300]}"}
    except Exception as exc:  # noqa: BLE001
        return {"status": "exception", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}

    if not isinstance(result, dict):
        return {"status": "bad_output", "error": "LLM returned non-dict"}

    return {
        "status": "ok",
        "prepared_payload": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "scope": snapshot.get("scope") or {},
            "term_name_to_id": snapshot.get("term_name_to_id") or {},
            "dependencies": snapshot.get("dependencies") or {},
            "input_manifest": snapshot.get("input_manifest") or {},
            "result": result,
        },
    }


def prepare_portrait(
    db: Database,
    ai: AiService,
    client_id: str,
    frozen_scope: Any,
) -> dict[str, Any]:
    """兼容组合入口：冻结输入并生成效果，但不写画像业务表。"""
    snapshot = collect_portrait_input_snapshot(db, client_id, frozen_scope)
    prepared = generate_prepared_portrait(ai, snapshot)
    if str(prepared.get("status") or "") != "ok":
        return prepared
    return {
        **prepared,
        "input_fingerprint": portrait_input_fingerprint(snapshot),
    }


def _stable_effect_id(effect_namespace: str, kind: str, index: int) -> str:
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"yiyu:data-center:{effect_namespace}:{kind}:{index}",
        )
    )


def _assert_frozen_source_dependencies(
    conn: Any,
    *,
    client_id: str,
    scope: Mapping[str, Any],
    source_dependencies: list[Any],
) -> tuple[str, ...]:
    """Recheck authorization and immutable source identity in the final tx."""

    normalized: dict[str, dict[str, Any]] = {}
    for raw in source_dependencies:
        if not isinstance(raw, Mapping):
            raise ValueError("portrait source dependency is invalid")
        source_id = str(raw.get("id") or "").strip()
        if not source_id or source_id in normalized:
            raise ValueError("portrait source dependency identity is invalid")
        normalized[source_id] = dict(raw)
    if not normalized:
        return ()
    source_ids = tuple(sorted(normalized))
    placeholders = ",".join("?" for _ in source_ids)
    rows = conn.execute(
        f"""
        SELECT source_id, lifecycle_version, content_hash,
               COALESCE(version_id, '') AS version_id,
               COALESCE(raw_reference, '') AS raw_reference,
               status, client_id, sandbox_id, COALESCE(org_id, '') AS org_id
          FROM source_registry
         WHERE source_id IN ({placeholders})
         ORDER BY source_id
        """,
        source_ids,
    ).fetchall()
    if len(rows) != len(source_ids):
        raise ValueError("portrait source dependency is missing")
    for row in rows:
        expected = normalized[str(row["source_id"])]
        actual_identity = (
            int(row["lifecycle_version"]),
            str(row["content_hash"] or ""),
            str(row["version_id"] or ""),
            str(row["raw_reference"] or ""),
        )
        expected_identity = (
            int(expected.get("lifecycle_version") or 0),
            str(expected.get("content_hash") or ""),
            str(expected.get("version_id") or ""),
            str(expected.get("raw_reference") or ""),
        )
        if actual_identity != expected_identity:
            raise ValueError("portrait source version changed after generation")
        if (
            str(row["status"] or "") != "active"
            or str(row["client_id"] or "") != client_id
            or str(row["sandbox_id"] or "") != str(scope.get("sandbox_id") or "")
            or str(row["org_id"] or "") != str(scope.get("organization_id") or "")
        ):
            raise ValueError("portrait source authority changed after generation")
    return source_ids


def assert_prepared_portrait_dependencies_in_transaction(
    conn: Any,
    *,
    client_id: str,
    frozen_scope: Any,
    prepared_payload: Any,
) -> tuple[dict[str, str], list[str], list[Any]]:
    """Revalidate the exact frozen source and entity inputs of one portrait.

    This gate is used both immediately before the first business write and
    before an ``applied`` receipt may be returned on replay.  Exactly-once
    means "do not write twice"; it never means that an old success may bypass
    current source authorization or entity-version checks.
    """

    if not isinstance(prepared_payload, Mapping):
        raise ValueError("portrait prepared payload must be an object")
    prepared_manifest = prepared_payload.get("input_manifest")
    if not isinstance(prepared_manifest, Mapping):
        raise ValueError("portrait prepared payload has no input manifest")
    current_snapshot = _collect_inputs_in_transaction(
        conn,
        client_id=str(client_id or "").strip(),
        frozen_scope=frozen_scope,
    )
    from app.services.projection_input_manifest import (
        assert_projection_input_manifest_matches,
    )

    assert_projection_input_manifest_matches(
        expected=prepared_manifest,
        current=current_snapshot["input_manifest"],
    )
    prepared_scope = prepared_payload.get("scope")
    dependencies = prepared_payload.get("dependencies")
    if not isinstance(prepared_scope, Mapping) or not isinstance(dependencies, Mapping):
        raise ValueError("portrait prepared dependency snapshot is invalid")
    actual_scope = _normalized_scope(frozen_scope, client_id=client_id)
    if dict(prepared_scope) != actual_scope:
        raise ValueError("portrait prepared payload scope conflicts with durable job")
    source_dependencies = dependencies.get("sources")
    entity_dependencies = dependencies.get("entities")
    if not isinstance(source_dependencies, list) or not isinstance(
        entity_dependencies, list
    ):
        raise ValueError("portrait prepared dependency snapshot is invalid")

    source_ids = _assert_frozen_source_dependencies(
        conn,
        client_id=client_id,
        scope=actual_scope,
        source_dependencies=source_dependencies,
    )
    from app.services.derived_projection_access import (
        ENTITY_DEPENDENCY_TYPES,
        PROJECTION_INPUT_MANIFEST,
        ProjectionDependency,
        _load_entity_versions,
    )

    normalized_entities = [
        ProjectionDependency(
            str(item.get("type") or "").strip(),
            str(item.get("id") or "").strip(),
            str(item.get("version") or ""),
        )
        for item in entity_dependencies
        if isinstance(item, Mapping)
    ]
    manifest_version = portrait_input_fingerprint(current_snapshot)
    normalized_entities.append(
        ProjectionDependency(
            PROJECTION_INPUT_MANIFEST,
            str(client_id or "").strip(),
            manifest_version,
        )
    )
    if (
        len(normalized_entities) != len(entity_dependencies) + 1
        or any(
            not item.dependency_type
            or not item.dependency_id
            or item.dependency_type not in ENTITY_DEPENDENCY_TYPES
            for item in normalized_entities
        )
    ):
        raise ValueError("portrait entity dependency is invalid")
    expected_by_type: dict[str, dict[str, str]] = {}
    for item in normalized_entities:
        expected = expected_by_type.setdefault(item.dependency_type, {})
        previous = expected.get(item.dependency_id)
        if previous is not None:
            if previous != item.dependency_version:
                raise ValueError("portrait entity dependency has conflicting versions")
            raise ValueError("portrait entity dependency is duplicated")
        expected[item.dependency_id] = item.dependency_version
    transaction_view = _TransactionView(conn)
    for dependency_type, expected in expected_by_type.items():
        current = _load_entity_versions(
            transaction_view,
            dependency_type=dependency_type,
            dependency_ids=expected,
            client_id=client_id,
            sandbox_id=actual_scope["sandbox_id"],
            organization_id=actual_scope["organization_id"],
            entity_version_resolvers={
                PROJECTION_INPUT_MANIFEST: lambda identifiers: {
                    identifier: manifest_version
                    for identifier in identifiers
                    if identifier == str(client_id or "").strip()
                }
            },
        )
        if current != expected:
            raise ValueError("portrait entity dependency changed after generation")
    return actual_scope, source_ids, normalized_entities


def _apply_frozen_task_links(
    conn: Any,
    *,
    client_id: str,
    scope: Mapping[str, Any],
    links: list[Any],
) -> dict[str, int]:
    del conn, client_id, scope
    if links:
        raise ValueError(
            "portrait task links are disabled until Task Domain Contract v1"
        )
    return {"task_with_links": 0, "total_links": 0}


def apply_prepared_portrait_in_transaction(
    db: Database,
    conn: Any,
    *,
    client_id: str,
    frozen_scope: Any,
    prepared_payload: Any,
    effect_namespace: str,
) -> dict[str, Any]:
    """把冻结画像写入业务表；调用者负责在同一事务标记效果回执。"""
    if not isinstance(prepared_payload, dict):
        raise ValueError("portrait prepared payload must be an object")
    result = prepared_payload.get("result")
    term_name_to_id = prepared_payload.get("term_name_to_id")
    task_glossary_links = prepared_payload.get("task_glossary_links", [])
    if (
        not isinstance(result, dict)
        or not isinstance(term_name_to_id, dict)
        or not isinstance(task_glossary_links, list)
    ):
        raise ValueError("portrait prepared payload is incomplete")
    relations = result.get("relations") or []
    risks = result.get("risk_signals") or []
    commits = result.get("commitments") or []

    # 写入 3 张表 — DELETE + INSERT 必须在同一事务里。
    # 画像由模型生成，即使提示词要求“只从事实抽取”，输出仍然只是待人确认的
    # 派生候选。这里绝不能把风险直接标成 active，或把承诺伪装成正式 pending
    # 履约事实；普通消费者会在确认前排除 source=ai_inferred 的候选。
    # P0 修复: 之前 DELETE 后 INSERT 中间崩 → 旧数据被删, 新数据没写, 永久丢失.
    #         现用 db.run_in_transaction 包裹, 失败自动 rollback.
    now = str(prepared_payload.get("generated_at") or "").strip()
    if not now:
        raise ValueError("portrait prepared payload has no generated_at")
    counters = {"n_rel": 0, "n_risk": 0, "n_commit": 0}

    actual_scope, source_ids, normalized_entities = (
        assert_prepared_portrait_dependencies_in_transaction(
            conn,
            client_id=client_id,
            frozen_scope=frozen_scope,
            prepared_payload=prepared_payload,
        )
    )
    from app.services.derived_projection_access import (
        CLIENT_PROJECT_PORTRAIT,
        PROJECTION_INPUT_MANIFEST,
        client_project_portrait_projection_id,
        replace_projection_dependencies_in_transaction,
    )
    manifest_version = portrait_input_fingerprint(
        {"input_manifest": prepared_payload["input_manifest"]}
    )
    replace_projection_dependencies_in_transaction(
        db,
        conn,
        projection_type=CLIENT_PROJECT_PORTRAIT,
        projection_id=client_project_portrait_projection_id(client_id),
        client_id=client_id,
        sandbox_id=actual_scope["sandbox_id"],
        organization_id=actual_scope["organization_id"],
        authorized_at=now,
        source_dependencies=source_ids,
        entity_dependencies=normalized_entities,
        entity_version_resolvers={
            PROJECTION_INPUT_MANIFEST: lambda identifiers: {
                identifier: manifest_version
                for identifier in identifiers
                if identifier == str(client_id or "").strip()
            }
        },
    )
    task_links = _apply_frozen_task_links(
        conn,
        client_id=client_id,
        scope=actual_scope,
        links=task_glossary_links,
    )
    # 1) 清空旧 ai_inferred 数据(保护 smart_import_story 等用户来源)
    conn.execute("DELETE FROM glossary_relations WHERE client_id=? AND source='ai_inferred'", (client_id,))
    conn.execute("DELETE FROM risk_signals WHERE client_id=? AND source_type='ai_inferred'", (client_id,))
    conn.execute("DELETE FROM commitments WHERE client_id=? AND source_type='ai_inferred'", (client_id,))

    # 2) relations
    for index, r in enumerate(relations):
        if not isinstance(r, dict):
            continue
        subj = term_name_to_id.get(str(r.get("subject_term") or "").strip())
        obj = term_name_to_id.get(str(r.get("object_term") or "").strip())
        predicate = str(r.get("predicate") or "").strip()
        if not subj or not predicate:
            continue
        conn.execute(
                """INSERT INTO glossary_relations
                   (id, client_id, subject_term_id, predicate, object_term_id,
                    source, confidence, status, note, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (_stable_effect_id(effect_namespace, "relation", index), client_id, subj, predicate, obj,
                 "ai_inferred", _conf_to_float(r.get("confidence")),
                 "pending", str(r.get("evidence", ""))[:200], now, now),
            )
        counters["n_rel"] += 1

    # 3) risks
    for index, signal in enumerate(risks):
        if not isinstance(signal, dict):
            continue
        title = str(signal.get("title") or "").strip()
        if not title:
            continue
        related_term_ids = []
        for term_name in (signal.get("related_terms") or []):
            tid = term_name_to_id.get(str(term_name).strip())
            if tid and tid not in related_term_ids:
                related_term_ids.append(tid)
        conn.execute(
                """INSERT INTO risk_signals
                   (id, client_id, signal_kind, title, description, severity,
                    related_term_ids_json, source_type, source_id, captured_at, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (_stable_effect_id(effect_namespace, "risk", index), client_id,
                 str(signal.get("signal_kind", "other") or "other"),
                 title, str(signal.get("description", ""))[:500],
                 str(signal.get("severity", "medium")),
                 json.dumps(related_term_ids, ensure_ascii=False),
                 "ai_inferred", "", now, "candidate", now, now),
            )
        counters["n_risk"] += 1

    # 4) commitments
    for index, commitment in enumerate(commits):
        if not isinstance(commitment, dict):
            continue
        content = str(commitment.get("content") or "").strip()
        if not content:
            continue
        related_term_ids = []
        for term_name in (commitment.get("related_terms") or []):
            tid = term_name_to_id.get(str(term_name).strip())
            if tid and tid not in related_term_ids:
                related_term_ids.append(tid)
        conn.execute(
                """INSERT INTO commitments
                   (id, client_id, committer, recipient, commitment_type, content, deadline,
                    status, related_term_ids_json, source_type, source_id, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (_stable_effect_id(effect_namespace, "commitment", index), client_id,
                 str(commitment.get("committer", ""))[:50], str(commitment.get("recipient", ""))[:50],
                 str(commitment.get("commitment_type", "delivery")),
                 content[:500],
                 str(commitment.get("deadline", "")) or None,
                 "candidate",
                 json.dumps(related_term_ids, ensure_ascii=False),
                 "ai_inferred", "", now, now),
            )
        counters["n_commit"] += 1

    n_rel, n_risk, n_commit = counters["n_rel"], counters["n_risk"], counters["n_commit"]

    return {
        "status": "ok",
        "relations": n_rel,
        "risk_signals": n_risk,
        "commitments": n_commit,
        "raw_counts": {
            "relations_raw": len(relations),
            "risks_raw": len(risks),
            "commits_raw": len(commits),
        },
        "task_links": task_links,
    }


def build_portrait(db: Database, ai: AiService, client_id: str) -> dict[str, Any]:
    """兼容旧入口：准备与落地分离，但在本调用内完成。"""
    from app.services.data_center_broadcast_jobs import resolve_scope

    frozen_scope = resolve_scope(
        db,
        client_id=client_id,
        source_scope="client",
        organization_id=None,
        sandbox_id=None,
        project_id=None,
        input_version="manual-portrait-v2",
    )
    prepared = prepare_portrait(db, ai, client_id, frozen_scope)
    if str(prepared.get("status") or "") != "ok":
        return prepared
    try:
        return db.run_in_transaction(
            lambda conn: apply_prepared_portrait_in_transaction(
                db,
                conn,
                client_id=client_id,
                frozen_scope=frozen_scope,
                prepared_payload=prepared["prepared_payload"],
                effect_namespace=f"manual:{prepared['input_fingerprint']}",
            ),
            mode="IMMEDIATE",
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "tx_failed",
            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
            "relations": 0,
            "risk_signals": 0,
            "commitments": 0,
        }


def _conf_to_float(value: object) -> float:
    s = str(value or "").lower()
    return {"high": 0.85, "medium": 0.6, "low": 0.35}.get(s, 0.5)
