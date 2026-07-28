"""数据高速公路的统一读取范围和查看者权限裁决。

这个模块回答“某个查看者在此组织/沙箱里此刻可以读什么”，而不是仅根据客户编号
拼接 SQL。所有检索、问答、候选生成、周复盘和战略陪伴都应复用这里的范围语义，
并继续经过来源是否 active/queryable 的服务器权威检查。

权限快照只用于审计，不能替代每次生效前的当前权限复验。新增功能若需要新的读取
规则，应先扩展统一合同和负向测试，禁止在页面或专项服务里复制一段更宽的过滤条件。

遗留兼容窗口：没有来源登记的历史页面记录目前仍可能按旧规则展示；``include_inactive``
只允许受控审计/管理读取，不得用于问答、候选生成或对外导出。退出条件是所有历史记录
完成来源登记且调用点通过统一 active/queryable 回执，之后删除无来源展示兼容分支。
长期导航见 ``docs/益语智库数据库高速公路-中文维护导航.md``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .document_source_authority import (
    DOCUMENT_LINEAGE_ALIAS_COLUMNS,
    V2_DOCUMENT_LINEAGE_ALIAS_COLUMNS,
    build_document_lineage_source_match_sql,
)
from .active_queryable_authority import (
    ActiveQueryableError,
    ActiveQueryableReceipt,
    require_active_queryable_document,
)


PRIVATE_VISIBILITY_SCOPES = {"self", "private", "personal"}
PRIVATE_CONTENT_DOMAINS = {"personal", "private"}
# 外部观察源 (情报站爬取 / 品牌镜子官方语料): 永远不进数据中心 retrieval 通道。
# 与 PRIVATE 不同 — 这些不是"对特定用户可见的私密文档", 而是"任何人都不该当客户事实用"。
# 品牌镜子模块自己按 content_domain='brand_official_corpus' 直查, 不走 data center 通道。
EXTERNAL_OBSERVATION_DOMAINS = {"internet_enrichment", "brand_official_corpus"}
CEO_ROLES = {"ceo", "admin", "organization_admin", "org_admin"}


@dataclass(frozen=True)
class DataCenterAccessContext:
    sandbox_id: str = ""
    organization_id: str = ""
    viewer_user_id: str = ""
    role: str = "employee"
    department_ids: tuple[str, ...] = ()
    include_personal: bool = False
    include_inactive: bool = False

    @property
    def is_ceo(self) -> bool:
        return self.role.strip().lower() in CEO_ROLES


@dataclass(frozen=True)
class AccessWhereClause:
    sql: str
    params: tuple[Any, ...] = ()


def normalize_department_ids(values: object | None) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        stripped = values.strip()
        if not stripped:
            return ()
        if stripped.startswith("[") and stripped.endswith("]"):
            try:
                import json

                parsed = json.loads(stripped)
                return normalize_department_ids(parsed)
            except Exception:
                return ()
        return tuple(dict.fromkeys(part.strip() for part in stripped.split(",") if part.strip()))
    if isinstance(values, (list, tuple, set)):
        return tuple(dict.fromkeys(str(item).strip() for item in values if str(item).strip()))
    return ()


def normalize_access_context(context: DataCenterAccessContext | dict[str, Any] | None = None) -> DataCenterAccessContext:
    if isinstance(context, DataCenterAccessContext):
        return context
    if isinstance(context, dict):
        return DataCenterAccessContext(
            sandbox_id=str(context.get("sandbox_id") or context.get("sandboxId") or "").strip(),
            organization_id=str(context.get("organization_id") or context.get("organizationId") or "").strip(),
            viewer_user_id=str(context.get("viewer_user_id") or context.get("viewerUserId") or "").strip(),
            role=str(context.get("role") or "employee").strip() or "employee",
            department_ids=normalize_department_ids(context.get("department_ids") or context.get("departmentIds")),
            include_personal=bool(context.get("include_personal") or context.get("includePersonal")),
            include_inactive=bool(context.get("include_inactive") or context.get("includeInactive")),
        )
    return DataCenterAccessContext()


def _col(alias: str, name: str) -> str:
    return f"{alias}.{name}"


def _coalesced(v2_alias: str, doc_alias: str, name: str, default: str = "") -> str:
    return f"COALESCE(NULLIF({_col(v2_alias, name)}, ''), NULLIF({_col(doc_alias, name)}, ''), '{default}')"


def _exact_document_source_match_sql(doc_alias: str, source_alias: str) -> str:
    document_aliases = ", ".join(
        f"{doc_alias}.{name}" for name in DOCUMENT_LINEAGE_ALIAS_COLUMNS
    )
    v2_aliases = ", ".join(
        f"dc_exact_v2.{name}" for name in V2_DOCUMENT_LINEAGE_ALIAS_COLUMNS
    )
    return (
        f"NULLIF({source_alias}.raw_reference, '') IS NOT NULL AND ("
        f"{source_alias}.raw_reference IN ({document_aliases}) "
        "OR EXISTS ("
        "SELECT 1 FROM v2_documents dc_exact_v2 "
        f"WHERE dc_exact_v2.client_id = {doc_alias}.client_id "
        f"AND dc_exact_v2.document_id = {doc_alias}.id "
        f"AND {source_alias}.raw_reference IN ({v2_aliases})"
        "))"
    )


def _json_department_match(json_expr: str, department_ids: tuple[str, ...]) -> tuple[str, list[Any]]:
    if not department_ids:
        return "0 = 1", []
    placeholders = ", ".join("?" for _ in department_ids)
    return (
        "EXISTS ("
        "SELECT 1 FROM json_each(CASE WHEN json_valid("
        f"{json_expr}"
        f") THEN {json_expr} ELSE '[]' END) dc_dept WHERE CAST(dc_dept.value AS TEXT) IN ({placeholders})"
        ")",
        list(department_ids),
    )


def _document_lifecycle_truth_clause(
    doc_alias: str, *, require_searchable: bool
) -> str:
    """One document is visible only while every known authority projection is active.

    Historical UI rows without a source-registry entry remain compatible.  Once a
    source exists, however, every *current source slot* must be active.  A
    superseded predecessor is historical only when a persisted successor points
    back to it through ``prev_version_id``; an orphaned superseded row still fails
    closed.
    """

    document_id = _col(doc_alias, "id")
    client_id = _col(doc_alias, "client_id")
    document_searchability = (
        f"AND COALESCE({_col(doc_alias, 'is_searchable')}, 1) = 1 "
        if require_searchable
        else ""
    )
    sibling_searchability = (
        "OR COALESCE(dc_lifecycle_v2.is_searchable, 1) != 1"
        if require_searchable
        else ""
    )
    source_lineage_match = build_document_lineage_source_match_sql(
        doc_alias, "dc_lifecycle_source"
    )
    exact_source_match = _exact_document_source_match_sql(
        doc_alias, "dc_lifecycle_source"
    )
    successor_lineage_match = build_document_lineage_source_match_sql(
        doc_alias, "dc_lifecycle_successor"
    )
    return (
        f"COALESCE(NULLIF({_col(doc_alias, 'lifecycle_status')}, ''), 'active') = 'active' "
        f"{document_searchability}"
        "AND NOT EXISTS ("
        "SELECT 1 FROM v2_documents dc_lifecycle_v2 "
        f"WHERE dc_lifecycle_v2.document_id = {document_id} "
        f"AND dc_lifecycle_v2.client_id = {client_id} "
        "AND ("
        "COALESCE(NULLIF(dc_lifecycle_v2.lifecycle_status, ''), 'active') != 'active' "
        f"{sibling_searchability}"
        ")"
        ") "
        "AND NOT EXISTS ("
        "SELECT 1 FROM source_registry dc_lifecycle_source "
        f"WHERE dc_lifecycle_source.client_id = {client_id} "
        f"AND ({source_lineage_match}) "
        "AND COALESCE(NULLIF(dc_lifecycle_source.status, ''), 'active') != 'active' "
        "AND NOT EXISTS ("
        "SELECT 1 FROM source_registry dc_lifecycle_successor "
        "WHERE dc_lifecycle_successor.client_id = dc_lifecycle_source.client_id "
        "AND dc_lifecycle_successor.source_id != dc_lifecycle_source.source_id "
        "AND COALESCE(NULLIF(dc_lifecycle_successor.status, ''), 'active') = 'active' "
        f"AND ({successor_lineage_match})"
        "AND ("
        "dc_lifecycle_source.status = 'superseded' "
        "OR ("
        "dc_lifecycle_source.status = 'revoked' "
        f"AND NOT ({exact_source_match}) "
        "AND EXISTS ("
        "SELECT 1 FROM documents dc_lifecycle_old_doc "
        f"WHERE dc_lifecycle_old_doc.client_id = {client_id} "
        f"AND NULLIF({_col(doc_alias, 'document_family_id')}, '') IS NOT NULL "
        f"AND dc_lifecycle_old_doc.document_family_id = {_col(doc_alias, 'document_family_id')} "
        f"AND dc_lifecycle_old_doc.id != {document_id} "
        "AND COALESCE(NULLIF(dc_lifecycle_old_doc.lifecycle_status, ''), 'active') != 'active' "
        "AND dc_lifecycle_source.raw_reference IN ("
        + ", ".join(f"dc_lifecycle_old_doc.{name}" for name in DOCUMENT_LINEAGE_ALIAS_COLUMNS)
        + ")"
        ") "
        "OR EXISTS ("
        "SELECT 1 FROM v2_documents dc_lifecycle_old_v2 "
        "JOIN documents dc_lifecycle_old_doc "
        "ON dc_lifecycle_old_doc.id = dc_lifecycle_old_v2.document_id "
        "AND dc_lifecycle_old_doc.client_id = dc_lifecycle_old_v2.client_id "
        f"WHERE dc_lifecycle_old_v2.client_id = {client_id} "
        f"AND NULLIF({_col(doc_alias, 'document_family_id')}, '') IS NOT NULL "
        f"AND dc_lifecycle_old_doc.document_family_id = {_col(doc_alias, 'document_family_id')} "
        f"AND dc_lifecycle_old_doc.id != {document_id} "
        "AND ("
        "COALESCE(NULLIF(dc_lifecycle_old_doc.lifecycle_status, ''), 'active') != 'active' "
        "OR COALESCE(NULLIF(dc_lifecycle_old_v2.lifecycle_status, ''), 'active') != 'active'"
        ") "
        "AND dc_lifecycle_source.raw_reference IN ("
        + ", ".join(f"dc_lifecycle_old_v2.{name}" for name in V2_DOCUMENT_LINEAGE_ALIAS_COLUMNS)
        + ")"
        ")"
        ")"
        ")"
        ")"
        ")"
    )


def build_workspace_document_visibility_where(doc_alias: str = "d") -> AccessWhereClause:
    """Visibility contract for the Files-tab document projection."""

    return AccessWhereClause(
        _document_lifecycle_truth_clause(doc_alias, require_searchable=True)
    )


def _scope_clause(
    *,
    context: DataCenterAccessContext,
    sandbox_expr: str,
    organization_expr: str,
    owner_expr: str,
    department_expr: str,
    department_ids_json_expr: str,
    visibility_expr: str,
    content_domain_expr: str,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    # sandbox is the primary local tenant boundary.  A blank sandbox is not a
    # wildcard: callers must prove one frozen workspace before any data-center
    # retrieval can run.
    if context.sandbox_id:
        clauses.append(f"{sandbox_expr} = ?")
        params.append(context.sandbox_id)
    else:
        clauses.append("0 = 1")

    if context.organization_id:
        clauses.append(f"{organization_expr} = ?")
        params.append(context.organization_id)

    # 外部观察源永远屏蔽: 不论 include_personal / ceo / owner, 都不进数据中心 retrieval。
    if EXTERNAL_OBSERVATION_DOMAINS:
        external_placeholders = ", ".join("?" for _ in EXTERNAL_OBSERVATION_DOMAINS)
        clauses.append(f"LOWER({content_domain_expr}) NOT IN ({external_placeholders})")
        params.extend(sorted(EXTERNAL_OBSERVATION_DOMAINS))

    private_visibility = ", ".join("?" for _ in PRIVATE_VISIBILITY_SCOPES)
    private_domains = ", ".join("?" for _ in PRIVATE_CONTENT_DOMAINS)
    private_params = [*sorted(PRIVATE_VISIBILITY_SCOPES), *sorted(PRIVATE_CONTENT_DOMAINS)]
    non_private_clause = (
        f"LOWER({visibility_expr}) NOT IN ({private_visibility}) "
        f"AND LOWER({content_domain_expr}) NOT IN ({private_domains})"
    )
    if context.include_personal and context.viewer_user_id:
        clauses.append(
            "("
            f"({non_private_clause}) OR "
            f"((LOWER({visibility_expr}) IN ({private_visibility}) OR LOWER({content_domain_expr}) IN ({private_domains})) "
            f"AND {owner_expr} = ?)"
            ")"
        )
        params.extend(private_params)
        params.extend(sorted(PRIVATE_VISIBILITY_SCOPES))
        params.extend(sorted(PRIVATE_CONTENT_DOMAINS))
        params.append(context.viewer_user_id)
    else:
        clauses.append(non_private_clause)
        params.extend(private_params)

    if not context.is_ceo:
        ownership_parts: list[str] = []
        ownership_params: list[Any] = []
        if context.viewer_user_id:
            ownership_parts.append(f"{owner_expr} = ?")
            ownership_params.append(context.viewer_user_id)
        department_match_sql, department_match_params = _json_department_match(department_ids_json_expr, context.department_ids)
        if context.department_ids:
            placeholders = ", ".join("?" for _ in context.department_ids)
            ownership_parts.append(f"({department_expr} IN ({placeholders}) OR {department_match_sql})")
            ownership_params.extend(context.department_ids)
            ownership_params.extend(department_match_params)
        clauses.append(f"({' OR '.join(ownership_parts)})" if ownership_parts else "0 = 1")
        params.extend(ownership_params)

    return " AND ".join(f"({clause})" for clause in clauses), params


def build_document_access_where(
    v2_alias: str,
    doc_alias: str,
    context: DataCenterAccessContext | dict[str, Any] | None = None,
) -> AccessWhereClause:
    normalized = normalize_access_context(context)
    clauses: list[str] = []
    params: list[Any] = []
    visibility_expr = _coalesced(v2_alias, doc_alias, "visibility_scope", "project_public")
    content_domain_expr = _coalesced(v2_alias, doc_alias, "content_domain", "work")
    owner_expr = _coalesced(v2_alias, doc_alias, "owner_user_id")
    if not normalized.include_inactive:
        searchable_expr = (
            f"COALESCE({_col(v2_alias, 'is_searchable')}, 1) = 1 AND "
            f"COALESCE({_col(doc_alias, 'is_searchable')}, 1) = 1"
        )
        if normalized.include_personal and normalized.viewer_user_id:
            private_visibility = ", ".join("?" for _ in PRIVATE_VISIBILITY_SCOPES)
            private_domains = ", ".join("?" for _ in PRIVATE_CONTENT_DOMAINS)
            clauses.append(
                "("
                f"({searchable_expr}) OR "
                f"((LOWER({visibility_expr}) IN ({private_visibility}) OR LOWER({content_domain_expr}) IN ({private_domains})) "
                f"AND {owner_expr} = ?)"
                ")"
            )
            params.extend(sorted(PRIVATE_VISIBILITY_SCOPES))
            params.extend(sorted(PRIVATE_CONTENT_DOMAINS))
            params.append(normalized.viewer_user_id)
        else:
            clauses.append(searchable_expr)
        clauses.append(
            f"COALESCE(NULLIF({_col(v2_alias, 'lifecycle_status')}, ''), 'active') = 'active'"
        )
        clauses.append(
            _document_lifecycle_truth_clause(doc_alias, require_searchable=False)
        )
    scope_sql, scope_params = _scope_clause(
        context=normalized,
        sandbox_expr=(
            "CASE WHEN "
            f"COALESCE({_col(v2_alias, 'client_id')}, '') != '' AND "
            f"COALESCE({_col(doc_alias, 'client_id')}, '') != '' AND "
            f"{_col(v2_alias, 'client_id')} != {_col(doc_alias, 'client_id')} "
            "THEN '' ELSE COALESCE((SELECT dc_client.sandbox_id FROM clients dc_client "
            f"WHERE dc_client.id = COALESCE(NULLIF({_col(doc_alias, 'client_id')}, ''), "
            f"NULLIF({_col(v2_alias, 'client_id')}, '')) LIMIT 1), '') END"
        ),
        organization_expr=_coalesced(v2_alias, doc_alias, "organization_id"),
        owner_expr=owner_expr,
        department_expr=_coalesced(v2_alias, doc_alias, "department_id"),
        department_ids_json_expr=_coalesced(v2_alias, doc_alias, "department_ids_json", "[]"),
        visibility_expr=visibility_expr,
        content_domain_expr=content_domain_expr,
    )
    clauses.append(scope_sql)
    params.extend(scope_params)
    return AccessWhereClause(" AND ".join(f"({clause})" for clause in clauses), tuple(params))


def build_memory_fact_access_where(
    alias: str,
    context: DataCenterAccessContext | dict[str, Any] | None = None,
) -> AccessWhereClause:
    normalized = normalize_access_context(context)
    clauses: list[str] = []
    params: list[Any] = []
    if not normalized.include_inactive:
        clauses.append(f"COALESCE(NULLIF({_col(alias, 'lifecycle_status')}, ''), 'active') = 'active'")
    scope_sql, scope_params = _scope_clause(
        context=normalized,
        sandbox_expr=f"COALESCE(NULLIF({_col(alias, 'sandbox_id')}, ''), '')",
        organization_expr=f"COALESCE(NULLIF({_col(alias, 'organization_id')}, ''), '')",
        owner_expr=f"COALESCE(NULLIF({_col(alias, 'owner_user_id')}, ''), '')",
        department_expr=f"COALESCE(NULLIF({_col(alias, 'department_id')}, ''), '')",
        department_ids_json_expr=f"COALESCE(NULLIF({_col(alias, 'department_ids_json')}, ''), '[]')",
        visibility_expr=f"COALESCE(NULLIF({_col(alias, 'visibility_scope')}, ''), 'project_public')",
        content_domain_expr=f"COALESCE(NULLIF({_col(alias, 'content_domain')}, ''), 'work')",
    )
    clauses.append(scope_sql)
    params.extend(scope_params)
    return AccessWhereClause(" AND ".join(f"({clause})" for clause in clauses), tuple(params))


def build_ingest_event_access_where(
    alias: str,
    context: DataCenterAccessContext | dict[str, Any] | None = None,
) -> AccessWhereClause:
    normalized = normalize_access_context(context)
    clauses: list[str] = []
    params: list[Any] = []
    if not normalized.include_inactive:
        clauses.append(f"COALESCE(NULLIF({_col(alias, 'lifecycle_status')}, ''), 'active') = 'active'")
    scope_sql, scope_params = _scope_clause(
        context=normalized,
        sandbox_expr=f"COALESCE(NULLIF({_col(alias, 'sandbox_id')}, ''), '')",
        organization_expr=f"COALESCE(NULLIF({_col(alias, 'organization_id')}, ''), '')",
        owner_expr=f"COALESCE(NULLIF({_col(alias, 'owner_user_id')}, ''), '')",
        department_expr=f"COALESCE(NULLIF({_col(alias, 'department_id')}, ''), '')",
        department_ids_json_expr=f"COALESCE(NULLIF({_col(alias, 'department_ids_json')}, ''), '[]')",
        visibility_expr=f"COALESCE(NULLIF({_col(alias, 'visibility_scope')}, ''), 'project_public')",
        content_domain_expr=f"COALESCE(NULLIF({_col(alias, 'content_domain')}, ''), 'work')",
    )
    clauses.append(scope_sql)
    params.extend(scope_params)
    return AccessWhereClause(" AND ".join(f"({clause})" for clause in clauses), tuple(params))


def active_queryable_document_allowlist(
    db: Any,
    *,
    client_id: str,
    context: DataCenterAccessContext | dict[str, Any] | None,
    document_references: object | None = None,
    require_semantic: bool = False,
) -> tuple[list[str], dict[str, ActiveQueryableReceipt]]:
    """Return physical document ids that pass both viewer and source authority.

    SQL visibility is only a candidate filter.  Every surviving document is
    re-authorized by ``active-queryable-receipt-v2`` so summaries, paths and
    excerpts cannot escape through a projection whose source was revoked or
    whose import never committed.  Missing scope/schema and ambiguous aliases
    all fail closed.
    """

    normalized_client_id = str(client_id or "").strip()
    normalized = normalize_access_context(context)
    if not normalized_client_id or not normalized.sandbox_id:
        return [], {}

    references_were_supplied = document_references is not None
    references = tuple(
        sorted(
            {
                str(value or "").strip()
                for value in (
                    document_references
                    if isinstance(document_references, (list, tuple, set, frozenset))
                    else (() if document_references is None else (document_references,))
                )
                if str(value or "").strip()
            }
        )
    )
    # Callers that already selected candidate documents pass that candidate
    # set here.  An explicit empty set means there is nothing to authorize; it
    # must not be widened into the legacy "scan every document" behavior used
    # when no reference filter is supplied at all.  On a large source registry
    # that widening turns a cheap empty result into an unbounded lifecycle
    # authority query while holding the shared database lock.
    if references_were_supplied and not references:
        return [], {}

    reference_sql = ""
    reference_params: tuple[str, ...] = ()
    if references:
        placeholders = ",".join("?" for _ in references)
        reference_sql = (
            " AND ("
            f"d.id IN ({placeholders}) OR vd.id IN ({placeholders}) "
            f"OR kd.id IN ({placeholders})"
            ")"
        )
        reference_params = references * 3

    access = build_document_access_where("vd", "d", normalized)
    try:
        rows = db.fetchall(
            f"""
            SELECT DISTINCT d.id AS document_id
              FROM documents d
              JOIN v2_documents vd
                ON vd.document_id=d.id AND vd.client_id=d.client_id
              JOIN knowledge_documents kd
                ON kd.document_id=d.id AND kd.client_id=d.client_id
             WHERE d.client_id=?
               AND {access.sql}
               {reference_sql}
             ORDER BY d.id
            """,
            (normalized_client_id, *access.params, *reference_params),
        )
    except Exception:
        return [], {}

    actor_scope = {
        "actor_id": normalized.viewer_user_id or "server:data-center-read",
        "organization_id": normalized.organization_id,
        "sandbox_id": normalized.sandbox_id,
        "client_id": normalized_client_id,
    }
    allowed: list[str] = []
    receipts: dict[str, ActiveQueryableReceipt] = {}
    for row in rows:
        document_id = str(row["document_id"] or "").strip()
        if not document_id:
            continue
        try:
            receipt = require_active_queryable_document(
                db,
                actor_scope=actor_scope,
                client_id=normalized_client_id,
                document_id=document_id,
                require_semantic=require_semantic,
            )
        except ActiveQueryableError:
            # This boundary returns no document payload on rejection.  The
            # concrete reason stays server-side and cannot leak source details.
            continue
        except Exception:
            # Schema drift and read failures are authority failures here, not a
            # reason to fall back to a less strict projection.
            continue
        allowed.append(document_id)
        receipts[document_id] = receipt
    return allowed, receipts
