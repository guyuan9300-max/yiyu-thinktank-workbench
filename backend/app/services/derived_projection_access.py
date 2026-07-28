"""所有持久化生成投影的统一读取授权边界。

故事、总结和回答都是可重建缓存，不是权威。投影只有同时满足三项才可读：保存了精确
工作空间快照；每个稳定来源依赖仍可共享；记录的生命周期版本与当前版本一致。新功能
必须在这里登记投影类型并复用同一核验，禁止页面、导出或后台任务自行放宽来源规则。

事务合同：生成方必须在发布正文/故事/总结的同一事务里保存工作空间、回执用途和精确
依赖版本；读取方每次重新授权。工作台回答只能使用三类互斥回执：文档来源回答绑定精确
来源生命周期版本；不读文档的轻量回答绑定精确用户问题版本；系统失败通知才允许真正
零依赖，而且只能展示、不能作为二次生成的业务答案。``verified`` 只是服务器签发标记，
不能单独证明回答可继续派生。新投影类型必须先定义来源或实体版本解析器和撤销语义，再
加入本模块，不能只增加常量。维护导航见 ``docs/益语智库数据库高速公路-中文维护导航.md``；合同见
``test_derived_projection_source_lifecycle_version.py``、
``test_derived_projection_dependency_schema_migration.py`` 与
``test_revoked_derived_projection_ai_context_contract.py``。
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Callable, Iterable, Mapping

from app.db import Database
from app.services.judgment_projection_authority import (
    current_judgment_projection_predicate,
    current_judgment_source_receipt_predicate,
)
from app.services.memory_fact_authority import formal_memory_fact_source_predicate
from app.services.shared_document_lineage import eligible_shared_document_source_ids
from app.services.source_lifecycle import (
    SourceLifecycleError,
    load_authorized_active_source_versions,
)


AUTHORIZATION_SNAPSHOT = "authorization_snapshot"
SOURCE_REGISTRY = "source_registry"
VERIFIED_SNAPSHOT_ID = "verified"
SOURCE_GROUNDED_PURPOSE = "source_grounded_answer"
ENTITY_GROUNDED_PURPOSE = "entity_grounded_answer"
MIXED_GROUNDED_PURPOSE = "mixed_grounded_answer"
SOURCE_FREE_PURPOSE = "source_free_answer"
FAILURE_NOTICE_PURPOSE = "failure_notice"
WORKSPACE_ANSWER_FORMAL_ENTITY_TYPES = {"meeting", "task", "event_line"}
DIGITAL_ASSET_NARRATIVE = "digital_asset_narrative"
CLIENT_DNA_DOCUMENT = "client_dna_document"
CHAT_MESSAGE = "chat_message"
CLIENT_PROJECT_PORTRAIT = "client_project_portrait"
ORGANIZATION_NOTEBOOK_SNAPSHOT = "organization_notebook_snapshot"
ORGANIZATION_NOTEBOOK_INPUT = "organization_notebook_input"
# Generic exact-input fingerprint used by any derived projection whose selected
# collector result cannot be represented by row-level updated_at dependencies.
PROJECTION_INPUT_MANIFEST = "projection_input_manifest"
CLIENT_NARRATIVE_METHODOLOGY = "client_narrative_methodology"
ENTITY_DEPENDENCY_TYPES = {
    "client",
    CHAT_MESSAGE,
    "v2_document",
    "knowledge_document",
    "document_card",
    "memory_fact",
    "event_line",
    "meeting",
    "task",
    "evidence_card",
    "theme_cluster",
    "open_question",
    "judgment_version",
    "analysis_run",
    "client_dna_document",
    "atomic_fact",
    "glossary_term",
    "glossary_attribute",
    ORGANIZATION_NOTEBOOK_INPUT,
    PROJECTION_INPUT_MANIFEST,
    CLIENT_NARRATIVE_METHODOLOGY,
}

EntityVersionResolver = Callable[[tuple[str, ...]], Mapping[str, str]]


@dataclass(frozen=True)
class ProjectionDependency:
    dependency_type: str
    dependency_id: str
    dependency_version: str


@dataclass(frozen=True)
class ProjectionAuthorization:
    allowed: bool
    reason: str
    source_registry_ids: tuple[str, ...] = ()
    sandbox_id: str = ""
    organization_id: str = ""
    authorization_purpose: str = ""


def resolve_projection_entity_dependencies(
    db: Database,
    *,
    dependency_refs: Iterable[tuple[str, str]],
    client_id: str,
    sandbox_id: str,
    organization_id: str,
) -> tuple[ProjectionDependency, ...]:
    """Resolve typed entity references to exact versions in the caller snapshot.

    Callers pass only server-issued stable ids.  Missing, out-of-scope or
    unsupported entities fail closed; names and timestamps supplied by a model
    are never accepted as authority.
    """

    grouped: dict[str, set[str]] = {}
    for raw_type, raw_id in dependency_refs:
        dependency_type = str(raw_type or "").strip()
        dependency_id = str(raw_id or "").strip()
        if not dependency_type or not dependency_id:
            raise ValueError("Projection entity identity is incomplete")
        if dependency_type not in ENTITY_DEPENDENCY_TYPES:
            raise ValueError("Projection contains an unsupported entity dependency")
        grouped.setdefault(dependency_type, set()).add(dependency_id)
    resolved: list[ProjectionDependency] = []
    for dependency_type, dependency_ids in sorted(grouped.items()):
        versions = _load_entity_versions(
            db,
            dependency_type=dependency_type,
            dependency_ids=dependency_ids,
            client_id=str(client_id or "").strip(),
            sandbox_id=str(sandbox_id or "").strip(),
            organization_id=str(organization_id or "").strip(),
        )
        if set(versions) != dependency_ids or any(not value for value in versions.values()):
            raise ValueError("Projection entity is unavailable or has no stable version")
        resolved.extend(
            ProjectionDependency(dependency_type, dependency_id, versions[dependency_id])
            for dependency_id in sorted(dependency_ids)
        )
    return tuple(resolved)


def _chat_message_dependency_version(row: Any) -> str:
    """生成不可伪造的用户问题版本；只存摘要，不复制用户正文。"""

    material = "\x00".join(
        str(row[key] or "")
        for key in ("id", "thread_id", "role", "content", "created_at")
    )
    return sha256(material.encode("utf-8")).hexdigest()


def chat_message_projection_dependency(
    db: Database,
    *,
    message_id: str,
    client_id: str,
) -> ProjectionDependency:
    """把“仅根据用户问题生成”的回答绑定到那条不可变输入。

    这不是文档来源的替代品：只有明确不读取资料的轻量回答才可使用。若用户消息不属于
    当前客户、不是用户角色或已不存在，发布必须失败关闭，不能退化成空依赖回答。
    """

    row = db.fetchone(
        """
        SELECT m.id, m.thread_id, m.role, m.content, m.created_at
          FROM chat_messages m
          JOIN chat_threads t ON t.id = m.thread_id
         WHERE m.id = ? AND t.client_id = ? AND m.role = 'user'
         LIMIT 1
        """,
        (str(message_id or "").strip(), str(client_id or "").strip()),
    )
    if row is None:
        raise ValueError("Workspace answer prompt dependency is unavailable")
    return ProjectionDependency(
        dependency_type=CHAT_MESSAGE,
        dependency_id=str(row["id"]),
        dependency_version=_chat_message_dependency_version(row),
    )


def client_dna_projection_id(client_id: str, module_key: str) -> str:
    return f"{str(client_id or '').strip()}:{str(module_key or '').strip()}"


def client_project_portrait_projection_id(client_id: str) -> str:
    """One current client-level portrait per client workspace."""

    return str(client_id or "").strip()


def eligible_client_project_portrait_source_ids(
    db: Database,
    *,
    source_registry_ids: Iterable[str],
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    raise_on_error: bool = False,
) -> set[str]:
    """Authorize portrait inputs under its explicit audience contract.

    Organization portraits are client-level public projections: source,
    document, and V2-document lineage must all be explicitly project-public.
    A local single-user sandbox has no cross-user audience, so its active local
    evidence remains eligible.  Both modes still inherit the exact workspace,
    lifecycle, searchability, and judgment gates.
    """

    source_ids = sorted(
        {
            str(value or "").strip()
            for value in source_registry_ids
            if str(value or "").strip()
        }
    )
    client = str(client_id or "").strip()
    sandbox = str(sandbox_id or "").strip()
    organization = str(organization_id or "").strip()
    if not source_ids or not client or not sandbox:
        return set()
    public_source_filter = ""
    public_document_invalid_filter = ""
    if organization:
        public_source_filter = "AND sr.visibility_scope = 'project_public'"
        public_document_invalid_filter = """
                                OR portrait_v2.visibility_scope != 'project_public'
                                OR portrait_v2.content_domain != 'work'
                                OR EXISTS (
                                    SELECT 1 FROM documents portrait_public_doc
                                     WHERE portrait_public_doc.id = portrait_v2.document_id
                                       AND portrait_public_doc.client_id = portrait_v2.client_id
                                       AND (
                                            portrait_public_doc.visibility_scope != 'project_public'
                                            OR portrait_public_doc.content_domain != 'work'
                                       )
                                )
        """
    eligible: set[str] = set()
    for offset in range(0, len(source_ids), 800):
        batch = source_ids[offset:offset + 800]
        placeholders = ",".join("?" for _ in batch)
        try:
            rows = db.fetchall(
                f"""
                SELECT sr.source_id
                  FROM source_registry sr
                  JOIN clients c
                    ON c.id = sr.client_id
                   AND c.sandbox_id = sr.sandbox_id
                  JOIN sandboxes s ON s.id = c.sandbox_id
                 WHERE sr.source_id IN ({placeholders})
                   AND sr.client_id = ?
                   AND sr.sandbox_id = ?
                   AND COALESCE(sr.org_id, '') = ?
                   AND sr.status = 'active'
                   {public_source_filter}
                   AND s.status = 'active'
                   AND COALESCE(s.organization_id, '') = ?
                   AND (
                        (s.kind = 'local' AND COALESCE(s.organization_id, '') = '')
                        OR
                        (s.kind = 'organization' AND COALESCE(s.organization_id, '') != '')
                   )
                   AND {current_judgment_source_receipt_predicate('sr')}
                   AND NOT EXISTS (
                        SELECT 1
                          FROM v2_documents portrait_v2
                         WHERE portrait_v2.id = sr.raw_reference
                           AND portrait_v2.client_id = sr.client_id
                           AND (
                                COALESCE(portrait_v2.lifecycle_status, 'active') != 'active'
                                OR COALESCE(portrait_v2.is_searchable, 1) != 1
                                OR COALESCE(portrait_v2.organization_id, '') != ?
                                {public_document_invalid_filter}
                                OR NOT EXISTS (
                                    SELECT 1 FROM documents portrait_doc
                                     WHERE portrait_doc.id = portrait_v2.document_id
                                       AND portrait_doc.client_id = portrait_v2.client_id
                                       AND COALESCE(portrait_doc.organization_id, '') = ?
                                       AND COALESCE(portrait_doc.lifecycle_status, 'active') = 'active'
                                       AND COALESCE(portrait_doc.is_searchable, 1) = 1
                                )
                           )
                   )
                """,
                (
                    *batch,
                    client,
                    sandbox,
                    organization,
                    organization,
                    organization,
                    organization,
                ),
            )
        except Exception:
            if raise_on_error:
                raise
            return set()
        eligible.update(str(row["source_id"] or "").strip() for row in rows)
    return eligible


def eligible_workbench_document_source_ids(
    db: Database,
    *,
    source_registry_ids: Iterable[str],
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    raise_on_error: bool = False,
) -> set[str]:
    """Return source ids whose current workbench document lineage is queryable.

    Shared/export projections require explicit public ownership. Internal
    workbench projections, such as generated client DNA drafts, need a narrower
    and different gate: the source must be active in this workspace and its
    document/v2 projections must still be the current searchable document, but
    local imports are allowed even when they do not carry a shareable user owner.
    """

    source_ids = sorted(
        {
            str(value or "").strip()
            for value in source_registry_ids
            if str(value or "").strip()
        }
    )
    client = str(client_id or "").strip()
    sandbox = str(sandbox_id or "").strip()
    organization = str(organization_id or "").strip()
    if not source_ids or not client or not sandbox:
        return set()
    eligible: set[str] = set()
    for offset in range(0, len(source_ids), 900):
        batch = source_ids[offset:offset + 900]
        placeholders = ",".join("?" for _ in batch)
        try:
            rows = db.fetchall(
                f"""
                SELECT sr.source_id
                FROM source_registry sr
                JOIN v2_documents vd
                  ON vd.id = sr.raw_reference
                 AND vd.client_id = sr.client_id
                JOIN documents d
                  ON d.id = vd.document_id
                 AND d.client_id = vd.client_id
                JOIN clients c
                  ON c.id = sr.client_id
                 AND c.sandbox_id = sr.sandbox_id
                JOIN sandboxes s
                  ON s.id = c.sandbox_id
                WHERE sr.source_id IN ({placeholders})
                  AND sr.client_id = ?
                  AND sr.sandbox_id = ?
                  AND COALESCE(sr.org_id, '') = ?
                  AND s.status = 'active'
                  AND (
                        (s.kind = 'local' AND COALESCE(s.organization_id, '') = '')
                     OR (s.kind = 'organization' AND COALESCE(s.organization_id, '') != '')
                  )
                  AND COALESCE(s.organization_id, '') = ?
                  AND COALESCE(vd.organization_id, '') = ?
                  AND COALESCE(d.organization_id, '') = ?
                  AND sr.status = 'active'
                  AND vd.lifecycle_status = 'active'
                  AND d.lifecycle_status = 'active'
                  AND vd.is_searchable = 1
                  AND d.is_searchable = 1
                  AND {current_judgment_projection_predicate("vd")}
                """,
                (
                    *batch,
                    client,
                    sandbox,
                    organization,
                    organization,
                    organization,
                    organization,
                ),
            )
        except Exception:
            if raise_on_error:
                raise
            return set()
        eligible.update(str(row["source_id"] or "").strip() for row in rows)
    return eligible


def _eligible_projection_source_ids(
    db: Database,
    *,
    projection_type: str,
    source_registry_ids: Iterable[str],
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    raise_on_error: bool = False,
) -> set[str]:
    normalized_projection = str(projection_type or "").strip()
    if normalized_projection == CLIENT_PROJECT_PORTRAIT:
        return eligible_client_project_portrait_source_ids(
            db,
            source_registry_ids=source_registry_ids,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            raise_on_error=raise_on_error,
        )
    if normalized_projection in {CLIENT_DNA_DOCUMENT, CHAT_MESSAGE}:
        return eligible_workbench_document_source_ids(
            db,
            source_registry_ids=source_registry_ids,
            client_id=client_id,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            raise_on_error=raise_on_error,
        )
    return eligible_shared_document_source_ids(
        db,
        source_registry_ids=source_registry_ids,
        client_id=client_id,
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        raise_on_error=raise_on_error,
    )


def list_authorized_client_dna_rows(
    db: Database,
    client_id: str,
    *,
    include_generated_candidates: bool = False,
) -> list[dict[str, Any]]:
    """Return client-DNA rows that are safe for the requested consumer.

    ``generated`` means an AI-produced *candidate*, not a verified fact.  A
    valid source dependency proves only that the candidate was derived from
    currently authorized material; it does not prove that the model's
    interpretation is correct.  Authoritative consumers therefore exclude AI
    candidates by default.  The review UI must opt in explicitly so a person
    can inspect, edit and replace a candidate with a manual (confirmed) row.

    New generated rows must carry a generic projection dependency snapshot.
    During the compatibility window, an older generated row is readable only
    while at least one currently eligible source exists and no source in the
    same workspace changed after that row was generated.  This deliberately
    over-invalidates legacy output instead of allowing an untraceable summary
    to survive a source revoke.
    """

    client = str(client_id or "").strip()
    workspace = _active_workspace(db, client)
    if not client or workspace is None:
        return []
    sandbox_id, organization_id = workspace
    rows = [
        dict(row)
        for row in db.fetchall(
            "SELECT * FROM client_dna_documents WHERE client_id = ? ORDER BY updated_at DESC",
            (client,),
        )
    ]
    decisions: dict[str, bool] = {}
    legacy_candidates: list[dict[str, Any]] = []

    def _visible_rows() -> list[dict[str, Any]]:
        visible: list[dict[str, Any]] = []
        for item in rows:
            module_key = str(item["module_key"] or "").strip()
            if not decisions.get(module_key, False):
                continue
            is_generated = str(item["source_kind"] or "manual") == "generated"
            if is_generated and not include_generated_candidates:
                continue
            enriched = dict(item)
            enriched["authority_status"] = (
                "ai_candidate" if is_generated else "user_confirmed"
            )
            enriched["consumer_warning"] = (
                "AI候选内容，尚未经过人工确认，不得作为事实或再次训练AI判断"
                if is_generated
                else ""
            )
            visible.append(enriched)
        return visible

    for row in rows:
        module_key = str(row["module_key"] or "").strip()
        is_generated = str(row["source_kind"] or "manual") == "generated"
        if not is_generated:
            decisions[module_key] = True
            continue
        # Authoritative consumers never return generated candidates. Avoid
        # re-authorizing their potentially vast legacy source history merely
        # to discard the candidates immediately afterwards.
        if not include_generated_candidates:
            decisions[module_key] = False
            continue
        authorization = authorize_derived_projection(
            db,
            projection_type=CLIENT_DNA_DOCUMENT,
            projection_id=client_dna_projection_id(client, module_key),
            client_id=client,
        )
        if authorization.allowed:
            decisions[module_key] = True
            continue
        decisions[module_key] = False
        if authorization.reason == "legacy_projection_unverified":
            legacy_candidates.append(row)

    # Current snapshots already carry their exact dependency set.  Loading and
    # re-authorizing every source ever imported by this client is needed only
    # for the explicitly bounded legacy-compatibility path.
    if not legacy_candidates:
        return _visible_rows()

    source_rows = db.fetchall(
        """
        SELECT source_id, status, updated_at
        FROM source_registry
        WHERE client_id = ?
          AND COALESCE(sandbox_id, '') = ?
          AND COALESCE(org_id, '') = ?
        """,
        (client, sandbox_id, organization_id),
    )
    all_source_ids = {
        str(row["source_id"] or "").strip()
        for row in source_rows
        if str(row["source_id"] or "").strip()
    }
    try:
        eligible_source_ids = _eligible_projection_source_ids(
            db,
            projection_type=CLIENT_DNA_DOCUMENT,
            source_registry_ids=all_source_ids,
            client_id=client,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            raise_on_error=True,
        )
    except Exception:
        return _visible_rows()
    if not eligible_source_ids:
        return _visible_rows()
    for row in legacy_candidates:
        module_key = str(row["module_key"] or "").strip()
        generated_at = str(row["updated_at"] or "")
        if any(
            str(source["status"] or "active") != "active"
            or str(source["updated_at"] or "") > generated_at
            for source in source_rows
        ):
            continue
        decisions[module_key] = True
    return _visible_rows()


def _load_entity_versions(
    db: Database,
    *,
    dependency_type: str,
    dependency_ids: Iterable[str],
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    entity_version_resolvers: Mapping[str, EntityVersionResolver] | None = None,
) -> dict[str, str]:
    """Load the current version of authorized non-document source objects."""

    identifiers = tuple(
        sorted({str(value or "").strip() for value in dependency_ids if str(value or "").strip()})
    )
    if not identifiers:
        return {}
    resolver = (entity_version_resolvers or {}).get(dependency_type)
    if resolver is not None:
        return {
            str(dependency_id or "").strip(): str(version or "")
            for dependency_id, version in resolver(identifiers).items()
            if str(dependency_id or "").strip()
        }
    versions: dict[str, str] = {}
    for offset in range(0, len(identifiers), 800):
        batch = identifiers[offset:offset + 800]
        placeholders = ",".join("?" for _ in batch)
        params: tuple[object, ...]
        if dependency_type == "client":
            query = f"""SELECT id AS dependency_id, COALESCE(updated_at, '') AS dependency_version
                         FROM clients WHERE id IN ({placeholders}) AND id = ? AND sandbox_id = ?"""
            params = (*batch, client_id, sandbox_id)
        elif dependency_type == "v2_document":
            query = f"""SELECT id AS dependency_id, COALESCE(updated_at, '') AS dependency_version
                         FROM v2_documents WHERE id IN ({placeholders}) AND client_id = ?"""
            params = (*batch, client_id)
        elif dependency_type == "knowledge_document":
            query = f"""SELECT id AS dependency_id, COALESCE(updated_at, '') AS dependency_version
                         FROM knowledge_documents WHERE id IN ({placeholders}) AND client_id = ?
                           AND COALESCE(lifecycle_status, 'active') = 'active'"""
            params = (*batch, client_id)
        elif dependency_type == "document_card":
            query = f"""SELECT dc.id AS dependency_id, COALESCE(dc.updated_at, '') AS dependency_version
                         FROM document_cards dc
                         JOIN knowledge_documents kd ON kd.id = dc.knowledge_document_id
                         WHERE dc.id IN ({placeholders}) AND kd.client_id = ?
                           AND COALESCE(kd.lifecycle_status, 'active') = 'active'"""
            params = (*batch, client_id)
        elif dependency_type == "memory_fact":
            query = f"""SELECT id AS dependency_id, COALESCE(updated_at, '') AS dependency_version
                         FROM memory_facts
                         WHERE id IN ({placeholders})
                           AND {formal_memory_fact_source_predicate()}
                           AND scope_type = 'client' AND scope_id = ?
                           AND COALESCE(sandbox_id, '') = ?
                           AND COALESCE(organization_id, '') = ?
                           AND visibility_scope = 'project_public'
                           AND content_domain = 'work'
                           AND lifecycle_status = 'active'
                           AND COALESCE(valid_to, '') = ''"""
            params = (*batch, client_id, sandbox_id, organization_id)
        elif dependency_type == "event_line":
            query = f"""SELECT id AS dependency_id, COALESCE(updated_at, '') AS dependency_version
                         FROM event_lines
                         WHERE id IN ({placeholders}) AND primary_client_id = ?
                           AND COALESCE(sandbox_id, '') = ?
                           AND COALESCE(organization_id, '') = ?
                           AND status = 'active'"""
            params = (*batch, client_id, sandbox_id, organization_id)
        elif dependency_type == "meeting":
            query = f"""SELECT m.id AS dependency_id, COALESCE(m.updated_at, '') AS dependency_version
                         FROM meetings m JOIN clients c ON c.id = m.client_id
                         WHERE m.id IN ({placeholders}) AND m.client_id = ? AND c.sandbox_id = ?"""
            params = (*batch, client_id, sandbox_id)
        elif dependency_type == "task":
            query = f"""SELECT t.id AS dependency_id, COALESCE(t.updated_at, '') AS dependency_version
                         FROM tasks t LEFT JOIN event_lines e ON e.id = t.event_line_id
                         WHERE t.id IN ({placeholders})
                           AND COALESCE(t.sandbox_id, '') = ?
                           AND COALESCE(t.organization_id, '') = ?
                           AND COALESCE(t.scope_mode, 'COLLAB_SHARED') != 'PERSONAL_ONLY'
                           AND (
                                COALESCE(t.client_id, '') = ?
                                OR e.primary_client_id = ?
                                OR (t.source_type = 'client' AND t.source_id = ?)
                           )"""
            params = (
                *batch,
                sandbox_id,
                organization_id,
                client_id,
                client_id,
                client_id,
            )
        elif dependency_type == CHAT_MESSAGE:
            rows = db.fetchall(
                f"""
                SELECT m.id, m.thread_id, m.role, m.content, m.created_at
                  FROM chat_messages m
                  JOIN chat_threads t ON t.id = m.thread_id
                 WHERE m.id IN ({placeholders})
                   AND t.client_id = ?
                   AND m.role = 'user'
                """,
                (*batch, client_id),
            )
            for row in rows:
                versions[str(row["id"] or "").strip()] = _chat_message_dependency_version(row)
            continue
        elif dependency_type == "atomic_fact":
            from app.services.company_brain_context_builder import atomic_fact_authority_clause

            authority_sql, authority_params = atomic_fact_authority_clause(
                db,
                source_scope_requested=False,
                normalized_source_ids=[],
                project_id=None,
                organization_id=organization_id or None,
                sandbox_id=sandbox_id or None,
                fact_alias="af",
            )
            query = f"""SELECT af.id AS dependency_id,
                                COALESCE(af.updated_at, '') AS dependency_version
                         FROM atomic_facts af
                         WHERE af.id IN ({placeholders})
                           AND af.client_id = ?
                           AND af.status = 'active'
                           AND COALESCE(af.superseded_by_id, '') = ''
                           {authority_sql}"""
            params = (*batch, client_id, *authority_params)
        elif dependency_type == "glossary_term":
            query = f"""SELECT id AS dependency_id,
                                COALESCE(updated_at, '') AS dependency_version
                         FROM client_glossary
                         WHERE id IN ({placeholders}) AND client_id = ?"""
            params = (*batch, client_id)
        elif dependency_type == "glossary_attribute":
            query = f"""SELECT ga.id AS dependency_id,
                                COALESCE(ga.updated_at, '') AS dependency_version
                         FROM glossary_attributes ga
                         JOIN client_glossary cg ON cg.id = ga.term_id
                         WHERE ga.id IN ({placeholders})
                           AND cg.client_id = ?
                           AND ga.client_id = ?
                           AND ga.verification_status = 'verified'"""
            params = (*batch, client_id, client_id)
        elif dependency_type in {
            "evidence_card", "theme_cluster", "open_question", "judgment_version", "analysis_run"
        }:
            table = {
                "evidence_card": "evidence_cards",
                "theme_cluster": "theme_clusters",
                "open_question": "open_questions",
                "judgment_version": "judgment_versions",
                "analysis_run": "client_analysis_runs",
            }[dependency_type]
            if dependency_type == "analysis_run":
                status_clause = " AND status IN ('succeeded','completed','done')"
            elif dependency_type == "judgment_version":
                status_clause = (
                    " AND COALESCE(invalidated_by, '') = ''"
                    " AND COALESCE(status, 'draft') NOT IN ('rejected', 'superseded')"
                )
            else:
                status_clause = ""
            query = f"""SELECT id AS dependency_id, COALESCE(updated_at, '') AS dependency_version
                         FROM {table} WHERE id IN ({placeholders}) AND client_id = ?{status_clause}"""
            params = (*batch, client_id)
        elif dependency_type == "client_dna_document":
            authorized_rows = list_authorized_client_dna_rows(db, client_id)
            requested = set(batch)
            for row in authorized_rows:
                module_key = str(row["module_key"] or "").strip()
                if module_key in requested:
                    versions[module_key] = str(row["updated_at"] or "")
            continue
        elif dependency_type == ORGANIZATION_NOTEBOOK_INPUT:
            from app.services.memory_foundation import organization_notebook_report_input_version

            current_version = organization_notebook_report_input_version(
                db,
                client_id=client_id,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
            )
            if client_id in batch and current_version is not None:
                versions[client_id] = current_version
            continue
        else:
            raise ValueError(f"Unsupported projection dependency type: {dependency_type}")
        for row in db.fetchall(query, params):
            versions[str(row["dependency_id"] or "").strip()] = str(row["dependency_version"] or "")
    return versions


def _active_workspace(db: Database, client_id: str) -> tuple[str, str] | None:
    row = db.fetchone(
        """
        SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
        FROM clients c
        JOIN sandboxes s ON s.id = c.sandbox_id
        WHERE c.id = ?
          AND s.status = 'active'
          AND (
                (s.kind = 'local' AND COALESCE(s.organization_id, '') = '')
             OR (s.kind = 'organization' AND COALESCE(s.organization_id, '') != '')
          )
        """,
        (str(client_id or "").strip(),),
    )
    if row is None:
        return None
    return (
        str(row["sandbox_id"] or "").strip(),
        str(row["organization_id"] or "").strip(),
    )


def authorize_derived_projection(
    db: Database,
    *,
    projection_type: str,
    projection_id: str,
    client_id: str,
    entity_version_resolvers: Mapping[str, EntityVersionResolver] | None = None,
    require_projection_input_manifest: bool = False,
) -> ProjectionAuthorization:
    """在公开读取边界重新核验一个生成投影。

    缺表、缺精确依赖快照和数据库异常全部失败关闭。工作台回答没有文档来源时，必须进一步
    区分“绑定用户问题的轻量回答”和“不可派生的失败通知”；没有用途的旧空快照不是通行证。
    本函数只证明回执与当前版本一致，是否允许继续派生仍由具体业务安全门裁决。
    """

    projection = str(projection_type or "").strip()
    identifier = str(projection_id or "").strip()
    client = str(client_id or "").strip()
    if not projection or not identifier or not client:
        return ProjectionAuthorization(False, "projection_identity_missing")
    try:
        workspace = _active_workspace(db, client)
        if workspace is None:
            return ProjectionAuthorization(False, "workspace_not_authorized")
        sandbox_id, organization_id = workspace
        rows = db.fetchall(
            """
            SELECT dependency_type, dependency_id, dependency_version,
                   authorized_sandbox_id, authorized_organization_id
            FROM derived_projection_source_dependencies
            WHERE projection_type = ? AND projection_id = ? AND client_id = ?
            """,
            (projection, identifier, client),
        )
    except Exception:
        return ProjectionAuthorization(False, "authorization_read_failed")
    if not rows:
        return ProjectionAuthorization(False, "legacy_projection_unverified")
    if any(
        str(row["authorized_sandbox_id"] or "").strip() != sandbox_id
        or str(row["authorized_organization_id"] or "").strip() != organization_id
        for row in rows
    ):
        return ProjectionAuthorization(False, "workspace_scope_changed")
    snapshot_rows = [
        row
        for row in rows
        if str(row["dependency_type"] or "") == AUTHORIZATION_SNAPSHOT
        and str(row["dependency_id"] or "") == VERIFIED_SNAPSHOT_ID
    ]
    if len(snapshot_rows) != 1:
        return ProjectionAuthorization(False, "legacy_projection_unverified")
    authorization_purpose = str(
        snapshot_rows[0]["dependency_version"] or ""
    ).strip()
    source_ids = tuple(
        sorted(
            {
                str(row["dependency_id"] or "").strip()
                for row in rows
                if str(row["dependency_type"] or "") == SOURCE_REGISTRY
                and str(row["dependency_id"] or "").strip()
            }
        )
    )
    manifest_rows = [
        row
        for row in rows
        if str(row["dependency_type"] or "").strip() == PROJECTION_INPUT_MANIFEST
    ]
    if len(manifest_rows) > 1:
        return ProjectionAuthorization(
            False, "projection_input_manifest_duplicate"
        )
    if require_projection_input_manifest and not manifest_rows:
        return ProjectionAuthorization(
            False, "projection_input_manifest_missing"
        )
    if manifest_rows:
        manifest_id = str(manifest_rows[0]["dependency_id"] or "").strip()
        manifest_version = str(
            manifest_rows[0]["dependency_version"] or ""
        ).strip()
        if not manifest_id or not manifest_version:
            return ProjectionAuthorization(
                False, "projection_input_manifest_version_missing"
            )
        manifest_resolver = (entity_version_resolvers or {}).get(
            PROJECTION_INPUT_MANIFEST
        )
        if manifest_resolver is None:
            return ProjectionAuthorization(
                False, "projection_input_manifest_resolver_missing"
            )
        try:
            resolved_manifest_versions = {
                str(key or "").strip(): str(value or "").strip()
                for key, value in manifest_resolver((manifest_id,)).items()
                if str(key or "").strip()
            }
        except Exception:
            return ProjectionAuthorization(
                False, "projection_input_manifest_authorization_failed"
            )
        if any(not version for version in resolved_manifest_versions.values()):
            return ProjectionAuthorization(
                False, "projection_input_manifest_version_missing"
            )
        if resolved_manifest_versions != {manifest_id: manifest_version}:
            return ProjectionAuthorization(
                False, "projection_input_manifest_changed"
            )
    if projection == CHAT_MESSAGE:
        entity_types = {
            str(row["dependency_type"] or "").strip()
            for row in rows
            if str(row["dependency_type"] or "").strip() in ENTITY_DEPENDENCY_TYPES
        }
        if authorization_purpose != FAILURE_NOTICE_PURPOSE and CHAT_MESSAGE not in entity_types:
            return ProjectionAuthorization(
                False, "derivable_answer_prompt_dependency_missing"
            )
        purpose_entity_types = entity_types - {PROJECTION_INPUT_MANIFEST}
        formal_entity_types = purpose_entity_types - {CHAT_MESSAGE}
        if not formal_entity_types.issubset(WORKSPACE_ANSWER_FORMAL_ENTITY_TYPES):
            return ProjectionAuthorization(
                False, "grounded_answer_entity_dependency_invalid"
            )
        if source_ids and formal_entity_types:
            if authorization_purpose != MIXED_GROUNDED_PURPOSE:
                return ProjectionAuthorization(False, "grounded_answer_purpose_invalid")
        elif source_ids:
            if authorization_purpose != SOURCE_GROUNDED_PURPOSE:
                return ProjectionAuthorization(False, "grounded_answer_purpose_invalid")
        elif formal_entity_types:
            if authorization_purpose != ENTITY_GROUNDED_PURPOSE:
                return ProjectionAuthorization(False, "grounded_answer_purpose_invalid")
        elif authorization_purpose == SOURCE_FREE_PURPOSE:
            if purpose_entity_types != {CHAT_MESSAGE}:
                return ProjectionAuthorization(
                    False, "source_free_answer_dependency_invalid"
                )
        elif authorization_purpose == FAILURE_NOTICE_PURPOSE:
            if purpose_entity_types:
                return ProjectionAuthorization(
                    False, "failure_notice_dependency_invalid"
                )
        else:
            return ProjectionAuthorization(
                False, "empty_answer_dependency_unclassified"
            )
    expected_source_versions: dict[str, int] = {}
    for row in rows:
        if str(row["dependency_type"] or "").strip() != SOURCE_REGISTRY:
            continue
        source_id = str(row["dependency_id"] or "").strip()
        if not source_id:
            continue
        raw_version = str(row["dependency_version"] or "").strip()
        if not raw_version:
            return ProjectionAuthorization(
                False, "source_lifecycle_version_missing", source_ids
            )
        try:
            expected_source_versions[source_id] = int(raw_version)
        except ValueError:
            return ProjectionAuthorization(
                False, "source_lifecycle_version_invalid", source_ids
            )
    try:
        eligible = _eligible_projection_source_ids(
            db,
            projection_type=projection,
            source_registry_ids=source_ids,
            client_id=client,
            sandbox_id=sandbox_id,
            organization_id=organization_id,
            raise_on_error=True,
        )
    except Exception:
        return ProjectionAuthorization(False, "source_authorization_failed", source_ids)
    if eligible != set(source_ids):
        return ProjectionAuthorization(False, "source_authorization_changed", source_ids)
    try:
        current_source_versions = load_authorized_active_source_versions(
            db,
            actor_scope={
                "actor_id": "derived_projection_access",
                "client_id": client,
                "sandbox_id": sandbox_id,
                "organization_id": organization_id,
            },
            source_ids=source_ids,
        )
    except SourceLifecycleError as exc:
        if exc.code == "source_lifecycle_schema_missing":
            return ProjectionAuthorization(False, exc.code, source_ids)
        return ProjectionAuthorization(False, "source_authorization_failed", source_ids)
    except Exception:
        return ProjectionAuthorization(False, "source_authorization_failed", source_ids)
    if current_source_versions != expected_source_versions:
        return ProjectionAuthorization(
            False, "source_lifecycle_version_changed", source_ids
        )
    entity_rows: dict[str, dict[str, str]] = {}
    for row in rows:
        dependency_type = str(row["dependency_type"] or "").strip()
        if (
            dependency_type not in ENTITY_DEPENDENCY_TYPES
            or dependency_type == PROJECTION_INPUT_MANIFEST
        ):
            continue
        entity_rows.setdefault(dependency_type, {})[
            str(row["dependency_id"] or "").strip()
        ] = str(row["dependency_version"] or "")
    try:
        for dependency_type, expected in entity_rows.items():
            current = _load_entity_versions(
                db,
                dependency_type=dependency_type,
                dependency_ids=expected,
                client_id=client,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                entity_version_resolvers=entity_version_resolvers,
            )
            if current != expected:
                return ProjectionAuthorization(False, "entity_dependency_changed", source_ids)
    except Exception:
        return ProjectionAuthorization(False, "entity_authorization_failed", source_ids)
    return ProjectionAuthorization(
        True,
        "authorized",
        source_ids,
        sandbox_id,
        organization_id,
        authorization_purpose,
    )


def replace_projection_dependencies_in_transaction(
    db: Database,
    conn: Any,
    *,
    projection_type: str,
    projection_id: str,
    client_id: str,
    sandbox_id: str,
    organization_id: str,
    authorized_at: str,
    source_dependencies: Iterable[str],
    authorization_purpose: str = "",
    entity_dependencies: Iterable[ProjectionDependency] = (),
    entity_version_resolvers: Mapping[str, EntityVersionResolver] | None = None,
    require_projection_input_manifest: bool = False,
) -> None:
    """在调用者事务内校验并保存精确依赖快照。

    正文与依赖回执必须一起提交或一起回滚。对工作台回答，零文档来源默认拒绝：轻量回答
    必须携带精确用户问题版本，只有失败通知可以没有实体依赖。调用方不能只写一个
    ``verified`` 标记来伪造合法回答。
    """

    projection = str(projection_type or "").strip()
    identifier = str(projection_id or "").strip()
    client = str(client_id or "").strip()
    sandbox = str(sandbox_id or "").strip()
    organization = str(organization_id or "").strip()
    purpose = str(authorization_purpose or "").strip()
    if not projection or not identifier or not client or not sandbox:
        raise ValueError("Projection authorization scope is incomplete")
    owner = conn.execute(
        """
        SELECT c.id
        FROM clients c
        JOIN sandboxes s ON s.id = c.sandbox_id
        WHERE c.id = ?
          AND c.sandbox_id = ?
          AND COALESCE(s.organization_id, '') = ?
          AND s.status = 'active'
          AND (
                (s.kind = 'local' AND COALESCE(s.organization_id, '') = '')
             OR (s.kind = 'organization' AND COALESCE(s.organization_id, '') != '')
          )
        """,
        (client, sandbox, organization),
    ).fetchone()
    if owner is None:
        raise ValueError("Projection workspace is no longer authorized")
    source_ids = tuple(
        sorted(
            {
                str(value or "").strip()
                for value in source_dependencies
                if str(value or "").strip()
            }
        )
    )
    eligible = _eligible_projection_source_ids(
        db,
        projection_type=projection,
        source_registry_ids=source_ids,
        client_id=client,
        sandbox_id=sandbox,
        organization_id=organization,
        raise_on_error=True,
    )
    if eligible != set(source_ids):
        raise ValueError("Projection sources are no longer authorized")
    source_versions = load_authorized_active_source_versions(
        db,
        actor_scope={
            "actor_id": "derived_projection_access",
            "client_id": client,
            "sandbox_id": sandbox,
            "organization_id": organization,
        },
        source_ids=source_ids,
    )
    raw_entities = tuple(entity_dependencies)
    manifest_entities = tuple(
        item
        for item in raw_entities
        if str(item.dependency_type or "").strip() == PROJECTION_INPUT_MANIFEST
    )
    if len(manifest_entities) > 1:
        raise ValueError("Projection input manifest dependency is duplicated")
    if require_projection_input_manifest and not manifest_entities:
        raise ValueError("Projection input manifest dependency is required")
    if manifest_entities:
        manifest = manifest_entities[0]
        manifest_id = str(manifest.dependency_id or "").strip()
        manifest_version = str(manifest.dependency_version or "").strip()
        if not manifest_id or not manifest_version:
            raise ValueError("Projection input manifest version is missing")
        manifest_resolver = (entity_version_resolvers or {}).get(
            PROJECTION_INPUT_MANIFEST
        )
        if manifest_resolver is None:
            raise ValueError("Projection input manifest resolver is required")
        try:
            resolved_manifest_versions = {
                str(key or "").strip(): str(value or "").strip()
                for key, value in manifest_resolver((manifest_id,)).items()
                if str(key or "").strip()
            }
        except Exception as exc:
            raise ValueError(
                "Projection input manifest authorization failed"
            ) from exc
        if any(not version for version in resolved_manifest_versions.values()):
            raise ValueError("Projection input manifest version is missing")
        if resolved_manifest_versions != {manifest_id: manifest_version}:
            raise ValueError("Projection input manifest changed before publication")
    normalized_entities = tuple(
        sorted(
            {
                ProjectionDependency(
                    str(item.dependency_type or "").strip(),
                    str(item.dependency_id or "").strip(),
                    str(item.dependency_version or ""),
                )
                for item in raw_entities
                if str(item.dependency_type or "").strip()
                and str(item.dependency_id or "").strip()
            },
            key=lambda item: (item.dependency_type, item.dependency_id),
        )
    )
    if any(item.dependency_type not in ENTITY_DEPENDENCY_TYPES for item in normalized_entities):
        raise ValueError("Projection contains an unsupported entity dependency")
    if projection == CHAT_MESSAGE:
        entity_types = {item.dependency_type for item in normalized_entities}
        if purpose != FAILURE_NOTICE_PURPOSE and CHAT_MESSAGE not in entity_types:
            raise ValueError("Derivable answer is missing its user prompt dependency")
        purpose_entity_types = entity_types - {PROJECTION_INPUT_MANIFEST}
        formal_entity_types = purpose_entity_types - {CHAT_MESSAGE}
        if not formal_entity_types.issubset(WORKSPACE_ANSWER_FORMAL_ENTITY_TYPES):
            raise ValueError("Grounded answer contains an unsupported entity dependency")
        if source_ids and formal_entity_types:
            if purpose != MIXED_GROUNDED_PURPOSE:
                raise ValueError("Grounded answer has an invalid authorization purpose")
        elif source_ids:
            if purpose != SOURCE_GROUNDED_PURPOSE:
                raise ValueError("Grounded answer has an invalid authorization purpose")
        elif formal_entity_types:
            if purpose != ENTITY_GROUNDED_PURPOSE:
                raise ValueError("Grounded answer has an invalid authorization purpose")
        elif purpose == SOURCE_FREE_PURPOSE:
            if purpose_entity_types != {CHAT_MESSAGE}:
                raise ValueError("Source-free answer contains an unexpected dependency")
        elif purpose == FAILURE_NOTICE_PURPOSE:
            if purpose_entity_types:
                raise ValueError("Failure notice contains an unexpected dependency")
        else:
            raise ValueError("Empty chat projection purpose is not authorized")
    by_type: dict[str, dict[str, str]] = {}
    for item in normalized_entities:
        previous = by_type.setdefault(item.dependency_type, {}).get(item.dependency_id)
        if previous is not None and previous != item.dependency_version:
            raise ValueError("Projection contains conflicting dependency versions")
        by_type[item.dependency_type][item.dependency_id] = item.dependency_version
    for dependency_type, expected in by_type.items():
        if dependency_type == PROJECTION_INPUT_MANIFEST:
            continue
        current = _load_entity_versions(
            db,
            dependency_type=dependency_type,
            dependency_ids=expected,
            client_id=client,
            sandbox_id=sandbox,
            organization_id=organization,
            entity_version_resolvers=entity_version_resolvers,
        )
        if current != expected:
            raise ValueError("Projection entity changed before the snapshot was saved")
    conn.execute(
        """
        DELETE FROM derived_projection_source_dependencies
        WHERE projection_type = ? AND projection_id = ?
        """,
        (projection, identifier),
    )
    rows = [
        (
            projection,
            identifier,
            client,
            AUTHORIZATION_SNAPSHOT,
            VERIFIED_SNAPSHOT_ID,
            purpose,
            sandbox,
            organization,
            authorized_at,
        ),
        *[
            (
                projection,
                identifier,
                client,
                SOURCE_REGISTRY,
                source_id,
                str(source_versions[source_id]),
                sandbox,
                organization,
                authorized_at,
            )
            for source_id in source_ids
        ],
        *[
            (
                projection,
                identifier,
                client,
                item.dependency_type,
                item.dependency_id,
                item.dependency_version,
                sandbox,
                organization,
                authorized_at,
            )
            for item in normalized_entities
        ],
    ]
    conn.executemany(
        """
        INSERT INTO derived_projection_source_dependencies(
            projection_type, projection_id, client_id,
            dependency_type, dependency_id, dependency_version,
            authorized_sandbox_id, authorized_organization_id, authorized_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
