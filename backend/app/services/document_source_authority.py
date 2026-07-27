"""文档谱系的统一读取权威门。

架构位置：第一层“原件、目录、索引与授权通行证”。物理 ``documents`` 行本身不是
使用授权；只有同一谱系的来源回执和 V2 投影在请求的组织/沙箱/客户范围内仍可用，模型
和页面才可以读取。稳定编号可以从文档、路径、来源族或 origin 别名进入，但必须在这里
收敛到同一谱系，禁止各页面维护自己的别名清单。

失败语义：本模块只读、兼容旧测试库的较少字段；缺列、歧义或范围资料不足都不能被解释
为“默认有权”。它不修库、不激活投影，也不替代 ``active_queryable_authority.py`` 的最终
可查询回执。维护导航见 ``docs/益语智库数据库高速公路-中文维护导航.md``；负向合同见
``test_document_source_authority_opposition_red.py`` 与 ``test_source_lifecycle_contract.py``。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from os.path import realpath
from typing import Any, Protocol

from app.services.judgment_projection_authority import (
    current_judgment_version_predicate,
    resolve_judgment_projection_identity,
)


# These are the one canonical set of aliases that may identify a physical
# document lineage.  Lifecycle commands, remote tombstone projection and read
# filters must not grow their own smaller lists: a revoked path/family/origin
# alias is just as authoritative as a documents.id reference.
DOCUMENT_LINEAGE_ALIAS_COLUMNS = (
    "id",
    "path",
    "original_source_path",
    "document_family_id",
    "origin_id",
)
V2_DOCUMENT_LINEAGE_ALIAS_COLUMNS = (
    "id",
    "document_id",
    "original_path",
    "managed_path",
    "document_family_id",
    "origin_id",
)


class _DbLike(Protocol):
    def fetchone(self, sql: str, params: tuple = ...) -> Any: ...
    def fetchall(self, sql: str, params: tuple = ...) -> Any: ...
    def execute(self, sql: str, params: tuple = ...) -> Any: ...


def _text(value: Any) -> str:
    return str(value or "").strip()


def _columns(db: _DbLike, table: str) -> set[str]:
    try:
        if hasattr(db, "fetchall"):
            rows = db.fetchall(f"PRAGMA table_info({table})")
        else:
            rows = db.execute(f"PRAGMA table_info({table})").fetchall()
        return {
            _text(dict(row).get("name"))
            for row in rows
        }
    except Exception:
        return set()


def _rows(db: _DbLike, table: str, where: str, params: tuple) -> list[dict]:
    if not _columns(db, table):
        return []
    sql = f"SELECT * FROM {table} WHERE {where}"
    if hasattr(db, "fetchall"):
        rows = db.fetchall(sql, params)
    else:
        rows = db.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def _normalized_reference(value: Any) -> str:
    value = _text(value)
    if not value:
        return ""
    if "/" in value or value.startswith("."):
        return realpath(value)
    return value


def _before_or_on(value: Any, as_of: date | None) -> bool:
    if as_of is None or not _text(value):
        return True
    raw = _text(value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(raw).date() <= as_of
    except ValueError:
        try:
            return date.fromisoformat(raw[:10]) <= as_of
        except ValueError:
            return False


def _row_token(row: dict, columns: set[str]) -> str:
    changing = [
        "source_id", "status", "raw_reference", "client_id", "project_id",
        "org_id", "sandbox_id", "visibility_scope", "owner_user_id",
        "lifecycle_version", "updated_at",
    ]
    return "\x1f".join(_text(row.get(name)) for name in changing if name in columns)


def _projection_token(row: dict, columns: set[str]) -> str:
    changing = [
        "id", "document_id", "client_id", "organization_id", "owner_user_id",
        "visibility_scope", "content_domain", "lifecycle_status", "is_searchable",
        "canonical_kind", "origin_type", "origin_id", "source_entity_type",
        "source_entity_id", "created_at", "imported_at", "updated_at",
    ]
    return "\x1f".join(_text(row.get(name)) for name in changing if name in columns)


def _lineage_rows(
    db: _DbLike, *, document_id: str, client_id: str
) -> tuple[set[str], list[dict], set[str], list[dict]]:
    """Return one root document's complete family and V2 membership."""

    document_columns = _columns(db, "documents")
    if not document_columns:
        return set(), [], set(), []
    root_rows = _rows(db, "documents", "id = ?", (document_id,))
    if not root_rows or _text(root_rows[0].get("client_id")) != client_id:
        return document_columns, [], set(), []
    root = root_rows[0]
    family_id = (
        _text(root.get("document_family_id"))
        if "document_family_id" in document_columns
        else ""
    )
    documents = [root]
    if family_id:
        family_rows = _rows(
            db,
            "documents",
            "client_id = ? AND document_family_id = ?",
            (client_id, family_id),
        )
        if family_rows:
            documents = family_rows

    document_ids = tuple(
        sorted({_text(row.get("id")) for row in documents if _text(row.get("id"))})
    )
    v2_columns = _columns(db, "v2_documents")
    v2_documents: list[dict] = []
    if v2_columns and "document_id" in v2_columns and document_ids:
        placeholders = ",".join("?" for _ in document_ids)
        v2_documents = _rows(
            db,
            "v2_documents",
            f"document_id IN ({placeholders})",
            document_ids,
        )
    return document_columns, documents, v2_columns, v2_documents


def _lineage_aliases(
    *,
    document_columns: set[str],
    documents: list[dict],
    v2_columns: set[str],
    v2_documents: list[dict],
) -> tuple[str, ...]:
    aliases: set[str] = set()
    for document in documents:
        for name in DOCUMENT_LINEAGE_ALIAS_COLUMNS:
            if name in document_columns and _text(document.get(name)):
                aliases.add(_normalized_reference(document.get(name)))
                aliases.add(_text(document.get(name)))
    for projection in v2_documents:
        for name in V2_DOCUMENT_LINEAGE_ALIAS_COLUMNS:
            if name in v2_columns and _text(projection.get(name)):
                aliases.add(_normalized_reference(projection.get(name)))
                aliases.add(_text(projection.get(name)))
    aliases.discard("")
    return tuple(sorted(aliases))


def current_source_lineage_rows(rows: list[dict]) -> list[dict]:
    """Return the current source slots while retaining broken chains.

    An inactive predecessor is historical only when a persisted active
    successor explicitly points at it through ``prev_version_id``.  An inactive
    row without that proof stays current and therefore fails closed at the
    caller.
    """

    row_by_id = {
        _text(row.get("source_id")): row
        for row in rows
        if _text(row.get("source_id"))
    }
    predecessor_ids: set[str] = set()
    frontier = [
        _text(row.get("prev_version_id"))
        for row in rows
        if _text(row.get("prev_version_id"))
        and _text(row.get("status")) == "active"
    ]
    # Follow the complete persisted predecessor chain.  The old one-hop rule
    # worked for v2 but made v1 appear current again as soon as v3 was
    # published.  Missing links and active predecessors are deliberately not
    # hidden: they remain in the result and make the reader fail closed.
    seen: set[str] = set()
    while frontier:
        predecessor_id = frontier.pop()
        if not predecessor_id or predecessor_id in seen:
            continue
        seen.add(predecessor_id)
        predecessor = row_by_id.get(predecessor_id)
        if predecessor is None or _text(predecessor.get("status")) == "active":
            continue
        predecessor_ids.add(predecessor_id)
        prior_id = _text(predecessor.get("prev_version_id"))
        if prior_id:
            frontier.append(prior_id)
    return [
        row
        for row in rows
        if not (
            _text(row.get("status")) != "active"
            and _text(row.get("source_id")) in predecessor_ids
        )
    ]


def current_document_family_rows(
    db: _DbLike, *, documents: list[dict], client_id: str
) -> list[dict]:
    """Return current document rows while retaining ambiguous history.

    A document version is historical only when ``knowledge_documents`` proves it
    is superseded by a currently persisted successor in the same client scope.
    Revoked/inactive rows without that successor proof stay in the current
    authority set and therefore fail closed at the caller.
    """

    if len(documents) <= 1:
        return documents
    knowledge_columns = _columns(db, "knowledge_documents")
    if not {"document_id", "client_id", "lifecycle_status"}.issubset(knowledge_columns):
        return documents

    document_ids = tuple(
        sorted({_text(row.get("id")) for row in documents if _text(row.get("id"))})
    )
    if not document_ids:
        return documents
    placeholders = ",".join("?" for _ in document_ids)
    knowledge_rows = _rows(
        db,
        "knowledge_documents",
        f"client_id = ? AND document_id IN ({placeholders})",
        (client_id, *document_ids),
    )
    if not knowledge_rows:
        return documents

    current_kd_ids = {
        _text(row.get("id"))
        for row in knowledge_rows
        if _text(row.get("id"))
        and _text(row.get("lifecycle_status") or "current") == "current"
    }
    current_chain_ids = {
        _text(row.get("version_chain_id")) or _text(row.get("id"))
        for row in knowledge_rows
        if _text(row.get("lifecycle_status") or "current") == "current"
    }
    current_document_ids = {
        _text(row.get("document_id"))
        for row in knowledge_rows
        if _text(row.get("document_id"))
        and _text(row.get("lifecycle_status") or "current") == "current"
    }
    if not current_document_ids:
        return documents

    historical_document_ids: set[str] = set()
    for row in knowledge_rows:
        if _text(row.get("lifecycle_status") or "current") != "superseded":
            continue
        superseded_by_id = _text(row.get("superseded_by_id"))
        version_chain_id = _text(row.get("version_chain_id")) or _text(row.get("id"))
        has_successor = False
        if superseded_by_id and superseded_by_id in current_kd_ids:
            has_successor = True
        elif version_chain_id and version_chain_id in current_chain_ids:
            has_successor = True
        if has_successor and _text(row.get("document_id")):
            historical_document_ids.add(_text(row.get("document_id")))

    return [
        row
        for row in documents
        if _text(row.get("id")) in current_document_ids
        or _text(row.get("id")) not in historical_document_ids
    ]


def resolve_document_lineage_references(
    db: _DbLike, *, document_id: str, client_id: str
) -> tuple[str, ...]:
    """Resolve every stable id/path/family/origin alias for one document family."""

    document_columns, documents, v2_columns, v2_documents = _lineage_rows(
        db, document_id=document_id, client_id=client_id
    )
    return _lineage_aliases(
        document_columns=document_columns,
        documents=documents,
        v2_columns=v2_columns,
        v2_documents=v2_documents,
    )


def resolve_document_ids_for_lineage_reference(
    db: _DbLike, *, raw_reference: str, client_id: str
) -> tuple[str, ...]:
    """Resolve an incoming source alias back to every document family member."""

    raw_reference = _text(raw_reference)
    if not raw_reference or not client_id:
        return ()
    references = tuple(
        sorted({_text(raw_reference), _normalized_reference(raw_reference)} - {""})
    )
    placeholders = ",".join("?" for _ in references)
    document_columns = _columns(db, "documents")
    seed_document_ids: set[str] = set()
    document_alias_columns = [
        name for name in DOCUMENT_LINEAGE_ALIAS_COLUMNS if name in document_columns
    ]
    if document_alias_columns:
        alias_where = " OR ".join(
            f"{name} IN ({placeholders})" for name in document_alias_columns
        )
        params = (client_id, *(references * len(document_alias_columns)))
        seed_document_ids.update(
            _text(row.get("id"))
            for row in _rows(db, "documents", f"client_id = ? AND ({alias_where})", params)
            if _text(row.get("id"))
        )

    v2_columns = _columns(db, "v2_documents")
    v2_alias_columns = [
        name for name in V2_DOCUMENT_LINEAGE_ALIAS_COLUMNS if name in v2_columns
    ]
    if v2_alias_columns:
        alias_where = " OR ".join(
            f"{name} IN ({placeholders})" for name in v2_alias_columns
        )
        params = (client_id, *(references * len(v2_alias_columns)))
        seed_document_ids.update(
            _text(row.get("document_id"))
            for row in _rows(db, "v2_documents", f"client_id = ? AND ({alias_where})", params)
            if _text(row.get("document_id"))
        )

    family_keys: set[str] = set()
    document_ids: set[str] = set()
    for document_id in seed_document_ids:
        document_columns, documents, _, _ = _lineage_rows(
            db, document_id=document_id, client_id=client_id
        )
        for document in documents:
            family_id = (
                _text(document.get("document_family_id"))
                if "document_family_id" in document_columns
                else ""
            )
            family_keys.add(family_id or _text(document.get("id")))
        document_ids.update(
            _text(row.get("id")) for row in documents if _text(row.get("id"))
        )
    # A raw reference carries no alias type.  If the same value points at
    # several logical families, choosing either one would be an authorization
    # guess (for example A.id == B.origin_id), so fail closed.
    if len(family_keys) > 1:
        return ()
    return tuple(sorted(document_ids))


def build_document_lineage_source_match_sql(
    doc_alias: str, source_alias: str
) -> str:
    """Build the shared correlated SQL match used by high-volume read gates.

    The normal resolver above also normalizes filesystem paths.  SQL projections
    use exact persisted aliases, which covers every value written by import and
    lifecycle code without introducing a database-specific realpath function.
    """

    document_alias_match = ", ".join(
        f"dc_authority_document.{name}" for name in DOCUMENT_LINEAGE_ALIAS_COLUMNS
    )
    v2_alias_match = ", ".join(
        f"dc_authority_v2.{name}" for name in V2_DOCUMENT_LINEAGE_ALIAS_COLUMNS
    )
    family_membership = (
        f"(dc_authority_document.id = {doc_alias}.id OR ("
        f"NULLIF({doc_alias}.document_family_id, '') IS NOT NULL AND "
        f"dc_authority_document.document_family_id = {doc_alias}.document_family_id))"
    )
    return (
        f"NULLIF({source_alias}.raw_reference, '') IS NOT NULL AND ("
        "EXISTS ("
        "SELECT 1 FROM documents dc_authority_document "
        f"WHERE dc_authority_document.client_id = {doc_alias}.client_id "
        f"AND {family_membership} "
        f"AND {source_alias}.raw_reference IN ({document_alias_match})"
        ") OR EXISTS ("
        "SELECT 1 FROM v2_documents dc_authority_v2 "
        "JOIN documents dc_authority_document "
        "ON dc_authority_document.id = dc_authority_v2.document_id "
        "AND dc_authority_document.client_id = dc_authority_v2.client_id "
        f"WHERE dc_authority_v2.client_id = {doc_alias}.client_id "
        f"AND {family_membership} "
        f"AND {source_alias}.raw_reference IN ({v2_alias_match})"
        "))"
    )


@dataclass(frozen=True)
class DocumentAuthorityDecision:
    accepted: bool
    reason: str
    document_id: str
    document_ids: tuple[str, ...] = ()
    v2_document_ids: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()
    source_tokens: tuple[str, ...] = ()
    document_tokens: tuple[str, ...] = ()
    v2_tokens: tuple[str, ...] = ()
    compatibility_mode: str = ""

    @property
    def fingerprint(self) -> tuple:
        return (
            self.document_ids,
            self.v2_document_ids,
            self.source_ids,
            self.source_tokens,
            self.document_tokens,
            self.v2_tokens,
            self.compatibility_mode,
        )


def _reject(document_id: str, reason: str) -> DocumentAuthorityDecision:
    return DocumentAuthorityDecision(False, reason, document_id)


def _visibility_rejection(
    row: dict,
    columns: set[str],
    *,
    viewer_user_id: str,
    include_personal: bool,
) -> str:
    if "visibility_scope" not in columns:
        return ""
    visibility = _text(row.get("visibility_scope")) or "project_public"
    if visibility != "private":
        return ""
    # Private access requires all three facts.  A missing owner column cannot
    # be upgraded into permission by an old schema.
    if not include_personal or not viewer_user_id or "owner_user_id" not in columns:
        return "private_document_not_authorized"
    if _text(row.get("owner_user_id")) != viewer_user_id:
        return "private_document_not_authorized"
    return ""


def resolve_document_authority(
    db: _DbLike,
    *,
    document_id: str,
    client_id: str,
    project_ids: set[str] | frozenset[str] = frozenset(),
    sandbox_id: str = "",
    organization_id: str = "",
    as_of: date | None = None,
    viewer_user_id: str = "",
    include_personal: bool = False,
    relation_proven: bool = False,
    require_source: bool = True,
    allow_legacy_without_source: bool = False,
) -> DocumentAuthorityDecision:
    """Resolve the current, whole-lineage permission for one document.

    ``project_ids`` is a set because typed task/weekly consumers can legally
    span several persisted event lines.  Every nonblank source project must be
    inside that set; a blank legacy project is usable only when another
    persisted relation already proves relevance.
    """

    document_columns = _columns(db, "documents")
    if not document_columns or not document_id or not client_id:
        return _reject(document_id, "document_not_found")
    root_rows = _rows(db, "documents", "id = ?", (document_id,))
    if not root_rows:
        return _reject(document_id, "document_not_found")
    root = root_rows[0]
    if _text(root.get("client_id")) != client_id:
        return _reject(document_id, "document_client_mismatch")

    family_id = _text(root.get("document_family_id")) if "document_family_id" in document_columns else ""
    documents = [root]
    if family_id:
        documents = _rows(
            db,
            "documents",
            "client_id = ? AND document_family_id = ?",
            (client_id, family_id),
        )
        if not documents:
            documents = [root]
        else:
            documents = current_document_family_rows(
                db, documents=documents, client_id=client_id
            )
            if _text(root.get("id")) not in {
                _text(row.get("id")) for row in documents
            }:
                return _reject(document_id, "document_not_current_version")

    for document in documents:
        if _text(document.get("client_id")) != client_id:
            return _reject(document_id, "document_client_mismatch")
        if "organization_id" in document_columns and _text(document.get("organization_id")) != organization_id:
            return _reject(document_id, "document_organization_mismatch")
        if "lifecycle_status" in document_columns and _text(document.get("lifecycle_status")) != "active":
            return _reject(document_id, "document_inactive")
        if "is_searchable" in document_columns and int(document.get("is_searchable") or 0) != 1:
            return _reject(document_id, "document_not_searchable")
        if "content_domain" in document_columns and _text(document.get("content_domain")) != "work":
            return _reject(document_id, "document_domain_mismatch")
        visibility_reason = _visibility_rejection(
            document,
            document_columns,
            viewer_user_id=viewer_user_id,
            include_personal=include_personal,
        )
        if visibility_reason:
            return _reject(document_id, visibility_reason)
        if "created_at" in document_columns and not _before_or_on(document.get("created_at"), as_of):
            return _reject(document_id, "document_after_as_of")

    document_ids = tuple(sorted({_text(row.get("id")) for row in documents if _text(row.get("id"))}))
    v2_columns = _columns(db, "v2_documents")
    v2_documents: list[dict] = []
    if v2_columns and "document_id" in v2_columns and document_ids:
        placeholders = ",".join("?" for _ in document_ids)
        v2_documents = _rows(
            db,
            "v2_documents",
            f"document_id IN ({placeholders})",
            tuple(document_ids),
        )
    for projection in v2_documents:
        if "client_id" in v2_columns and _text(projection.get("client_id")) != client_id:
            return _reject(document_id, "v2_document_client_mismatch")
        if "organization_id" in v2_columns and _text(projection.get("organization_id")) != organization_id:
            return _reject(document_id, "v2_document_organization_mismatch")
        if "lifecycle_status" in v2_columns and _text(projection.get("lifecycle_status")) != "active":
            return _reject(document_id, "v2_document_inactive")
        if "is_searchable" in v2_columns and int(projection.get("is_searchable") or 0) != 1:
            return _reject(document_id, "v2_document_not_searchable")
        if "content_domain" in v2_columns and _text(projection.get("content_domain")) != "work":
            return _reject(document_id, "v2_document_domain_mismatch")
        visibility_reason = _visibility_rejection(
            projection,
            v2_columns,
            viewer_user_id=viewer_user_id,
            include_personal=include_personal,
        )
        if visibility_reason:
            return _reject(document_id, visibility_reason)
        if "imported_at" in v2_columns and not _before_or_on(projection.get("imported_at"), as_of):
            return _reject(document_id, "v2_document_after_as_of")

        linked_document = next(
            (
                row
                for row in documents
                if _text(row.get("id")) == _text(projection.get("document_id"))
            ),
            {},
        )
        is_judgment_projection, judgment_id = resolve_judgment_projection_identity(
            projection, linked_document
        )
        if is_judgment_projection:
            judgment_columns = _columns(db, "judgment_versions")
            if not judgment_id or not judgment_columns:
                return _reject(document_id, "judgment_projection_not_current")
            judgment_rows = _rows(
                db,
                "judgment_versions",
                "id = ? AND client_id = ? AND ("
                + current_judgment_version_predicate("judgment_versions")
                + ")",
                (judgment_id, client_id),
            )
            if not judgment_rows:
                return _reject(document_id, "judgment_projection_not_current")

    aliases = _lineage_aliases(
        document_columns=document_columns,
        documents=documents,
        v2_columns=v2_columns,
        v2_documents=v2_documents,
    )

    source_columns = _columns(db, "source_registry")
    sources: list[dict] = []
    if source_columns and aliases and "raw_reference" in source_columns:
        placeholders = ",".join("?" for _ in aliases)
        sources = _rows(
            db,
            "source_registry",
            f"client_id = ? AND raw_reference IN ({placeholders})",
            (client_id, *aliases),
        )

    sources = current_source_lineage_rows(sources)

    if not sources:
        if allow_legacy_without_source and relation_proven and not require_source:
            return DocumentAuthorityDecision(
                accepted=True,
                reason="",
                document_id=document_id,
                document_ids=document_ids,
                v2_document_ids=tuple(sorted(_text(row.get("id")) for row in v2_documents if _text(row.get("id")))),
                document_tokens=tuple(
                    _projection_token(row, document_columns)
                    for row in sorted(documents, key=lambda item: _text(item.get("id")))
                ),
                v2_tokens=tuple(
                    _projection_token(row, v2_columns)
                    for row in sorted(v2_documents, key=lambda item: _text(item.get("id")))
                ),
                compatibility_mode="legacy_persisted_relation_without_source",
            )
        return _reject(document_id, "source_mapping_missing")

    for source in sources:
        if _text(source.get("status")) != "active":
            return _reject(document_id, "source_inactive")
        if "sandbox_id" in source_columns and _text(source.get("sandbox_id")) != sandbox_id:
            return _reject(document_id, "source_sandbox_mismatch")
        if "org_id" in source_columns and _text(source.get("org_id")) != organization_id:
            return _reject(document_id, "source_organization_mismatch")
        source_project_id = _text(source.get("project_id"))
        if source_project_id and source_project_id not in project_ids:
            return _reject(document_id, "project_mismatch")
        if not source_project_id and not relation_proven:
            return _reject(document_id, "unproven_project_scope")
        visibility_reason = _visibility_rejection(
            source,
            source_columns,
            viewer_user_id=viewer_user_id,
            include_personal=include_personal,
        )
        if visibility_reason:
            return _reject(document_id, visibility_reason)
        for time_column in ("capture_time", "source_time", "created_at"):
            if time_column in source_columns and _text(source.get(time_column)):
                if not _before_or_on(source.get(time_column), as_of):
                    return _reject(document_id, "source_after_as_of")
                break

    ordered_sources = sorted(sources, key=lambda row: _text(row.get("source_id")))
    return DocumentAuthorityDecision(
        accepted=True,
        reason="",
        document_id=document_id,
        document_ids=document_ids,
        v2_document_ids=tuple(sorted(_text(row.get("id")) for row in v2_documents if _text(row.get("id")))),
        source_ids=tuple(_text(row.get("source_id")) for row in ordered_sources),
        source_tokens=tuple(_row_token(row, source_columns) for row in ordered_sources),
        document_tokens=tuple(
            _projection_token(row, document_columns)
            for row in sorted(documents, key=lambda item: _text(item.get("id")))
        ),
        v2_tokens=tuple(
            _projection_token(row, v2_columns)
            for row in sorted(v2_documents, key=lambda item: _text(item.get("id")))
        ),
    )
