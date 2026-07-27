"""工作台回答的统一来源版本权威边界。

回答是可重建的生成投影，不是永久权威。发布时必须把服务器核准的稳定来源编号和
生命周期版本与正文放在同一事务；读取或派生时再核对这个精确快照。来源撤销、范围
移动或版本替换后，旧回答正文、引用、收藏、导出和其他派生功能全部 fail-closed，
但保留原行供审计。页面引用清单只负责展示，不能替代这里的授权回执。

工作台回答只有三类互斥回执：使用资料的回答绑定来源生命周期版本；明确不读取资料的
轻量回答绑定用户问题的精确版本；模型失败通知才允许真正空依赖，并且不能继续派生。
读取端同时复核回执用途和消息真实状态，正常业务回答不得借“失败通知”绕开来源核验。维护导航见
``docs/益语智库数据库高速公路-中文维护导航.md``；核心反对测试见
``test_workspace_answer_empty_dependency_authority.py``、``test_workspace_chat_primary_fallback_guard.py``、
``test_chat_message_snapshot_derivative_opposition.py`` 和
``test_versioned_answer_dependency_opposition.py``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.db import Database, from_json
from app.services.active_queryable_authority import (
    require_active_queryable_document,
)
from app.services.judgment_projection_authority import (
    current_judgment_projection_predicate,
)
from app.services.derived_projection_access import (
    ProjectionDependency,
    resolve_projection_entity_dependencies,
)


SOURCE_EVIDENCE_INVALIDATED = "source_evidence_invalidated"


@dataclass(frozen=True)
class WorkspaceAnswerSourceSnapshot:
    """一条回答获准发布时的服务器来源边界。

    这里故意保存来源登记快照，而不是文件名或引用标题。只有稳定来源编号加生命周期
    版本，才能区分“同一文件现在又恢复了”和“这条旧回答生成于撤销/恢复之前”。
    """

    client_id: str
    sandbox_id: str
    organization_id: str
    source_registry_ids: tuple[str, ...]


class WorkspaceAnswerSourceAuthorityError(RuntimeError):
    """发布事务使用的失败关闭信号；发生时不得只写正文或降级为无回执成功。"""


_ENTITY_TYPE_BY_EVIDENCE_SOURCE_TYPE = {
    "meeting_note": "meeting",
    "task_attachment": "task",
    "event_line": "event_line",
}


def authorize_workspace_answer_entity_dependencies(
    db: Database,
    *,
    client_id: str,
    evidence: object,
    source_snapshot: WorkspaceAnswerSourceSnapshot,
) -> tuple[ProjectionDependency, ...]:
    """Resolve server-issued non-document evidence identities to exact versions.

    Document ids and business entity ids are separate namespaces.  Candidate
    judgments/topics have no entry in the allowlist and therefore cannot become
    durable dependencies merely because a model returned an id-shaped string.
    """

    if not isinstance(evidence, (list, tuple)):
        raise WorkspaceAnswerSourceAuthorityError("malformed_entity_evidence")
    actor_scope = _workspace_actor_scope(db, client_id=str(client_id or "").strip())
    if actor_scope is None:
        raise WorkspaceAnswerSourceAuthorityError("workspace_scope_unavailable")
    if (
        str(actor_scope["sandbox_id"]) != source_snapshot.sandbox_id
        or str(actor_scope["organization_id"]) != source_snapshot.organization_id
    ):
        raise WorkspaceAnswerSourceAuthorityError("workspace_scope_changed")
    refs: set[tuple[str, str]] = set()
    for raw_item in evidence:
        item = raw_item.model_dump(mode="json") if hasattr(raw_item, "model_dump") else raw_item
        if not isinstance(item, dict):
            raise WorkspaceAnswerSourceAuthorityError("malformed_entity_evidence")
        entity_type = str(item.get("sourceEntityType") or "").strip()
        entity_id = str(item.get("sourceEntityId") or "").strip()
        if bool(entity_type) != bool(entity_id):
            raise WorkspaceAnswerSourceAuthorityError("entity_identity_incomplete")
        if not entity_type:
            continue
        expected_type = _ENTITY_TYPE_BY_EVIDENCE_SOURCE_TYPE.get(
            str(item.get("sourceType") or "").strip()
        )
        if expected_type != entity_type:
            raise WorkspaceAnswerSourceAuthorityError("entity_identity_not_authoritative")
        if any(
            str(item.get(key) or "").strip()
            for key in ("documentId", "knowledgeDocumentId", "v2DocumentId", "chunkId")
        ):
            raise WorkspaceAnswerSourceAuthorityError("mixed_identity_on_one_evidence_item")
        refs.add((entity_type, entity_id))
    try:
        return resolve_projection_entity_dependencies(
            db,
            dependency_refs=refs,
            client_id=str(client_id or "").strip(),
            sandbox_id=source_snapshot.sandbox_id,
            organization_id=source_snapshot.organization_id,
        )
    except Exception as exc:
        raise WorkspaceAnswerSourceAuthorityError(
            "entity_dependency_not_authorized"
        ) from exc


def authorize_workspace_answer_source_snapshot(
    db: Database,
    *,
    client_id: str,
    evidence: object,
) -> WorkspaceAnswerSourceSnapshot:
    """把引用解析为一组精确且此刻可查询的来源快照。

    发布和读取复用同一函数。禁止从标题或路径猜来源：证据必须贯穿物理文档、V2 文档、
    知识文档及 active/queryable 回执。发布者必须在回答行的同一个事务中保存返回的稳定
    来源编号，否则撤销/恢复之间会留下旧回答复活窗口。
    """

    normalized_client_id = str(client_id or "").strip()
    references, malformed = _authority_references(evidence)
    if malformed:
        raise WorkspaceAnswerSourceAuthorityError("malformed_source_identity")
    actor_scope = _workspace_actor_scope(db, client_id=normalized_client_id)
    if actor_scope is None:
        raise WorkspaceAnswerSourceAuthorityError("workspace_scope_unavailable")

    documents_to_sources: dict[str, set[str]] = {}
    try:
        for reference_kind, evidence_reference in references:
            exact_source_id: str | None = None
            if reference_kind == "source":
                document_id, exact_source_id, source_row_found = (
                    _physical_document_id_for_source_reference(
                        db,
                        client_id=normalized_client_id,
                        source_reference=evidence_reference,
                    )
                )
                if not source_row_found:
                    document_id = _physical_document_id_for_evidence(
                        db,
                        client_id=normalized_client_id,
                        evidence_document_id=evidence_reference,
                    )
            else:
                document_id = _physical_document_id_for_evidence(
                    db,
                    client_id=normalized_client_id,
                    evidence_document_id=evidence_reference,
                )
            if not document_id:
                raise WorkspaceAnswerSourceAuthorityError(
                    "evidence_document_identity_unresolved"
                )
            documents_to_sources.setdefault(document_id, set())
            if exact_source_id:
                documents_to_sources[document_id].add(exact_source_id)
    except WorkspaceAnswerSourceAuthorityError:
        raise
    except Exception as exc:
        raise WorkspaceAnswerSourceAuthorityError(
            "source_identity_resolution_failed"
        ) from exc

    authorized_source_ids: set[str] = set()
    for document_id, exact_source_ids in sorted(documents_to_sources.items()):
        try:
            receipt = require_active_queryable_document(
                db,
                actor_scope=actor_scope,
                client_id=normalized_client_id,
                document_id=document_id,
            )
        except Exception as exc:
            raise WorkspaceAnswerSourceAuthorityError(
                "evidence_document_not_queryable"
            ) from exc
        receipt_source_ids = set(receipt.source_versions)
        if exact_source_ids and not exact_source_ids.issubset(receipt_source_ids):
            raise WorkspaceAnswerSourceAuthorityError(
                "evidence_source_receipt_mismatch"
            )
        try:
            current_v2 = db.fetchone(
                f"""
                SELECT 1
                  FROM v2_documents vd
                 WHERE vd.id=? AND vd.client_id=?
                   AND {current_judgment_projection_predicate("vd")}
                 LIMIT 1
                """,
                (receipt.v2_document_id, normalized_client_id),
            )
        except Exception as exc:
            raise WorkspaceAnswerSourceAuthorityError(
                "evidence_projection_authorization_failed"
            ) from exc
        if current_v2 is None:
            raise WorkspaceAnswerSourceAuthorityError(
                "evidence_projection_not_current"
            )
        authorized_source_ids.update(receipt_source_ids)

    return WorkspaceAnswerSourceSnapshot(
        client_id=normalized_client_id,
        sandbox_id=str(actor_scope["sandbox_id"]),
        organization_id=str(actor_scope["organization_id"]),
        source_registry_ids=tuple(sorted(authorized_source_ids)),
    )


def _workspace_actor_scope(db: Database, *, client_id: str) -> dict[str, str] | None:
    row = db.fetchone(
        """
        SELECT c.sandbox_id, COALESCE(s.organization_id, '') AS organization_id
          FROM clients c
          JOIN sandboxes s ON s.id=c.sandbox_id
         WHERE c.id=? AND s.status='active'
         LIMIT 1
        """,
        (client_id,),
    )
    if row is None or not str(row["sandbox_id"] or "").strip():
        return None
    return {
        "actor_id": "server:workspace-answer-read",
        "organization_id": str(row["organization_id"] or "").strip(),
        "sandbox_id": str(row["sandbox_id"] or "").strip(),
        "client_id": client_id,
    }


def _physical_document_id_for_evidence(
    db: Database, *, client_id: str, evidence_document_id: str
) -> str | None:
    rows = db.fetchall(
        """
        SELECT DISTINCT d.id AS document_id
          FROM documents d
          JOIN v2_documents vd
            ON vd.document_id=d.id AND vd.client_id=d.client_id
          JOIN knowledge_documents kd
            ON kd.document_id=d.id AND kd.client_id=d.client_id
         WHERE d.client_id=?
           AND (d.id=? OR vd.id=? OR kd.id=?)
        """,
        (client_id, evidence_document_id, evidence_document_id, evidence_document_id),
    )
    if len(rows) != 1:
        return None
    return str(rows[0]["document_id"] or "").strip() or None


def _physical_document_id_for_source_reference(
    db: Database, *, client_id: str, source_reference: str
) -> tuple[str | None, str | None, bool]:
    """Resolve an exact source-registry citation without guessing its target."""

    rows = db.fetchall(
        """
        SELECT sr.source_id, sr.status,
               COALESCE(vd.document_id, d.id, kd.document_id, '') AS document_id
          FROM source_registry sr
          LEFT JOIN v2_documents vd
            ON vd.id=sr.raw_reference AND vd.client_id=sr.client_id
          LEFT JOIN documents d
            ON d.id=sr.raw_reference AND d.client_id=sr.client_id
          LEFT JOIN knowledge_documents kd
            ON kd.id=sr.raw_reference AND kd.client_id=sr.client_id
         WHERE sr.source_id=? AND sr.client_id=?
        """,
        (source_reference, client_id),
    )
    if not rows:
        return None, None, False
    if len(rows) != 1 or str(rows[0]["status"] or "").strip() != "active":
        return None, source_reference, True
    document_id = str(rows[0]["document_id"] or "").strip()
    return (document_id or None), source_reference, True


_DOCUMENT_REFERENCE_KEYS = frozenset(
    {
        "documentid",
        "documentids",
        "v2documentid",
        "v2documentids",
        "knowledgedocumentid",
        "knowledgedocumentids",
    }
)
_SOURCE_REFERENCE_KEYS = frozenset(
    {"sourceid", "sourceids", "sourceregistryid", "sourceregistryids"}
)


def _authority_references(value: object) -> tuple[list[tuple[str, str]], bool]:
    """Collect document/source identities at any evidence/citation depth.

    The bounded walk prevents malformed historical JSON from turning this read
    boundary into an unbounded traversal.  Hitting a bound or finding a
    malformed recognized identity is an authorization failure, not a reason to
    expose the stored answer.
    """

    references: list[tuple[str, str]] = []
    malformed = False
    nodes_seen = 0

    def add_reference(kind: str, raw: object) -> None:
        nonlocal malformed
        values = raw if isinstance(raw, (list, tuple, set)) else [raw]
        if not values:
            malformed = True
            return
        for item in values:
            if isinstance(item, bool) or not isinstance(item, (str, int)):
                malformed = True
                continue
            normalized = str(item).strip()
            if not normalized:
                malformed = True
                continue
            references.append((kind, normalized))

    def walk(node: object, depth: int) -> None:
        nonlocal malformed, nodes_seen
        nodes_seen += 1
        if nodes_seen > 1024 or depth > 24:
            malformed = True
            return
        if isinstance(node, dict):
            for key, child in node.items():
                normalized_key = "".join(
                    character for character in str(key).lower() if character.isalnum()
                )
                if normalized_key in _DOCUMENT_REFERENCE_KEYS:
                    add_reference("document", child)
                elif normalized_key in _SOURCE_REFERENCE_KEYS:
                    add_reference("source", child)
                walk(child, depth + 1)
        elif isinstance(node, (list, tuple)):
            for child in node:
                walk(child, depth + 1)

    walk(value, 0)
    return list(dict.fromkeys(references)), malformed


def workspace_answer_source_failure(
    db: Database,
    *,
    client_id: str,
    evidence: object,
) -> str | None:
    try:
        authorize_workspace_answer_source_snapshot(
            db,
            client_id=client_id,
            evidence=evidence,
        )
    except Exception:
        return SOURCE_EVIDENCE_INVALIDATED
    return None


def workspace_answer_message_source_failure(
    db: Database,
    *,
    message_id: str,
    expected_client_id: str | None = None,
) -> str | None:
    """核验消息生成时的精确来源版本；旧消息仅保留受限兼容。

    新消息只要生命周期版本变化就永久失效，不能因为来源后来恢复而重新可读或可派生。
    没有历史快照的旧消息才退回当前来源检查，并以 ``legacy_projection_unverified`` 标识。
    """
    row = db.fetchone(
        """
        SELECT m.evidence_json, m.answer_mode, m.failure_reason,
               m.retrieval_summary_json, t.client_id
          FROM chat_messages m
          JOIN chat_threads t ON t.id = m.thread_id
         WHERE m.id = ?
         LIMIT 1
        """,
        (message_id,),
    )
    if not row:
        return SOURCE_EVIDENCE_INVALIDATED
    client_id = str(row["client_id"] or "").strip()
    if expected_client_id and client_id != str(expected_client_id).strip():
        return SOURCE_EVIDENCE_INVALIDATED
    # “来源现在有效”不能复活旧回答。精确快照存在时，撤销/恢复会改变生命周期版本，
    # 这条旧投影必须永久失效；只有没有快照的历史消息走下面的受限兼容检查。
    try:
        from app.services.derived_projection_access import authorize_derived_projection

        projection_authorization = authorize_derived_projection(
            db,
            projection_type="chat_message",
            projection_id=message_id,
            client_id=client_id,
        )
    except Exception:
        return SOURCE_EVIDENCE_INVALIDATED
    if (
        not projection_authorization.allowed
        and projection_authorization.reason != "legacy_projection_unverified"
    ):
        return SOURCE_EVIDENCE_INVALIDATED
    if projection_authorization.allowed and not projection_authorization.source_registry_ids:
        purpose = str(projection_authorization.authorization_purpose or "").strip()
        if purpose == "source_free_answer":
            # 普通无文档回答不是“空依赖”：通用投影门已经逐版本复核了它所依赖的
            # 用户问题。这里只跳过文档证据复核，不能跳过实体依赖复核。
            return None
        if purpose == "failure_notice":
            # 失败通知可以保留“本轮曾检索到什么”的诊断摘要，但它不是业务答案。
            # 除了服务器签发的用途，还要复核持久化回答本身；调用方不能只伪造一个
            # 空回执，就把正常回答伪装成失败通知。
            from app.services.workspace_answer_safety import (
                resolve_workspace_answer_usability,
            )

            summary = from_json(str(row["retrieval_summary_json"] or "{}"), {})
            usability = resolve_workspace_answer_usability(
                role="assistant",
                status="success",
                answer_mode=str(row["answer_mode"] or ""),
                failure_reason=str(row["failure_reason"] or "") or None,
                retrieval_summary=summary if isinstance(summary, dict) else {},
            )
            if not usability.usable_for_derivative:
                return None
        return SOURCE_EVIDENCE_INVALIDATED
    evidence: Any = from_json(str(row["evidence_json"] or "[]"), [])
    return workspace_answer_source_failure(db, client_id=client_id, evidence=evidence)
