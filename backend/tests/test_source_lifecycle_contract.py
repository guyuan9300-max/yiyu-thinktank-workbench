"""统一来源生命周期 v1 的 P0 RED 合同。

本文件故意先于业务实现落地。它只使用 ``tmp_path`` 临时数据库和临时文件，
不触碰真实资料，也不在这里实现来源撤销。当前实现缺少
``app.services.source_lifecycle`` 时，十道门应分别以清晰的 RED 原因失败。

这里冻结的是长期主干语义，而不是尚未确认的产品细节：

* ``source_registry.status`` 是可读性的唯一权威；
* 撤销冻结精确 ``source_id`` 集合，并在一个事务内让文档、v2 文档和事实不可读；
* 文件、FTS、向量和同步只是可重试副作用，失败不得复活来源；
* 恢复沿用稳定编号，到期后返回 410；
* 生命周期版本只前进，旧 ``active`` 事件不能覆盖新墓碑。

回收期限不在本测试中写死为 30 天或 90 天；到期门直接使用撤销时已经写入
权威表的 ``retention_until``，从而不越过仍待确认的产品决策。
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
import os
from pathlib import Path
import shutil
from typing import Any, Iterable, Mapping

import pytest

from app.db import Database
from app.services.source_registry_store import register_source


NOW = "2026-07-20T00:00:00+00:00"
PAST = "2000-01-01T00:00:00+00:00"


@dataclass(frozen=True)
class FrozenActorScope:
    """路由完成身份核验后交给生命周期服务的最小不可变范围。"""

    actor_id: str
    organization_id: str
    sandbox_id: str
    client_id: str


@dataclass(frozen=True)
class SourceLifecycleTarget:
    """业务目标；服务负责把文档目标解析成精确来源集合。"""

    kind: str
    target_id: str


@dataclass
class SeededGraph:
    db: Database
    db_path: Path
    data_dir: Path
    file_path: Path
    organization_id: str
    sandbox_id: str
    client_id: str
    document_id: str
    v2_document_id: str
    fact_ids: tuple[str, ...]
    source_ids: tuple[str, ...]

    @property
    def actor(self) -> FrozenActorScope:
        return FrozenActorScope(
            actor_id="user_a",
            organization_id=self.organization_id,
            sandbox_id=self.sandbox_id,
            client_id=self.client_id,
        )

    @property
    def target(self) -> SourceLifecycleTarget:
        return SourceLifecycleTarget(kind="document", target_id=self.document_id)


def _contract(gate: str, *symbols: str) -> Any:
    try:
        module = import_module("app.services.source_lifecycle")
    except ModuleNotFoundError as exc:
        if exc.name != "app.services.source_lifecycle":
            raise
        pytest.fail(
            f"{gate} RED：统一来源生命周期服务 app.services.source_lifecycle 尚未实现",
            pytrace=False,
        )
    missing = [name for name in symbols if not callable(getattr(module, name, None))]
    if missing:
        pytest.fail(
            f"{gate} RED：统一来源生命周期服务缺少合同函数 {', '.join(missing)}",
            pytrace=False,
        )
    return module


def _seed_graph(tmp_path: Path, *, source_count: int = 1) -> SeededGraph:
    db_path = tmp_path / "app.db"
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    file_path = data_dir / "示例仁慈基金会测试资料.md"
    file_path.write_text("稳定来源原文：用于统一撤销合同测试。\n", encoding="utf-8")

    db = Database(db_path)
    organization_id = "org_a"
    sandbox_id = "sbx_org_a"
    client_id = "client_a"
    document_id = "doc_a"
    v2_document_id = "v2_doc_a"

    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, cloud_api_url, cloud_instance_id,
            organization_id, organization_name, identity_state, identity_error,
            is_legacy_default, metadata_json, created_at, updated_at
        ) VALUES(?, 'organization', '组织甲', 'active', '', 'cloud_a',
                 ?, '组织甲', 'verified', '', 0, '{}', ?, ?)
        """,
        (sandbox_id, organization_id, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        ) VALUES(?, ?, '示例仁慈基金会测试客户', '示例仁慈测试', '公益', '陪伴', '', '推进中', ?, ?)
        """,
        (client_id, sandbox_id, NOW, NOW),
    )
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, folder_id, title, path, original_source_path,
            kind, source, excerpt, tags_json, created_at
        ) VALUES(?, ?, NULL, '示例仁慈基金会测试资料', ?, ?,
                 'markdown', 'managed', '稳定来源原文', '[]', ?)
        """,
        (document_id, client_id, str(file_path), str(file_path), NOW),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, markdown_path,
            file_name, kind, material_layer, visible_category, secondary_category,
            parse_status, preview_text, doc_index_text, content_hash, markdown_content,
            classification_confidence, section_count, chunk_count, imported_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, '示例仁慈基金会测试资料.md', 'markdown',
                 'evidence', '项目与业务', '测试资料', 'ready', '稳定来源原文',
                 '稳定来源原文', 'hash_test', '稳定来源原文', 1.0, 0, 0, ?, ?)
        """,
        (
            v2_document_id,
            client_id,
            document_id,
            str(file_path),
            str(file_path),
            str(file_path),
            NOW,
            NOW,
        ),
    )

    # 当前写入路径已使用该权威引用；临时库补列只是构造已有业务事实，
    # 生命周期新增列仍必须由未来正式迁移/服务提供。
    db.ensure_column("atomic_facts", "source_registry_id", "TEXT")
    source_ids: list[str] = []
    fact_ids: list[str] = []
    for index in range(source_count):
        source_id = register_source(
            db,
            source_type="client_internal_doc",
            source_channel="local_workspace",
            source_owner="user_a",
            client_id=client_id,
            project_id="project_a",
            user_id="user_a",
            org_id=organization_id,
            sandbox_id=sandbox_id,
            cloud_instance_id="cloud_a",
            content=f"稳定来源原文-{index}",
            source_role="client_owned",
            raw_reference=v2_document_id,
        )
        fact_id = f"fact_{index + 1}"
        db.execute(
            """
            INSERT INTO atomic_facts(
                id, client_id, subject_entity_id, subject_text, attribute,
                value_text, value_normalized, confidence, source_v2_chunk_id,
                source_v2_document_id, evidence_text, status, created_at, updated_at,
                source_registry_id
            ) VALUES(?, ?, NULL, '示例仁慈基金会', '项目阶段', '测试推进中',
                     '测试推进中', 0.95, NULL, ?, '稳定来源原文', 'active', ?, ?, ?)
            """,
            (fact_id, client_id, v2_document_id, NOW, NOW, source_id),
        )
        source_ids.append(source_id)
        fact_ids.append(fact_id)

    return SeededGraph(
        db=db,
        db_path=db_path,
        data_dir=data_dir,
        file_path=file_path,
        organization_id=organization_id,
        sandbox_id=sandbox_id,
        client_id=client_id,
        document_id=document_id,
        v2_document_id=v2_document_id,
        fact_ids=tuple(fact_ids),
        source_ids=tuple(source_ids),
    )


def _field(value: Any, name: str, *aliases: str) -> Any:
    names = (name, *aliases)
    if isinstance(value, Mapping):
        for candidate in names:
            if candidate in value:
                return value[candidate]
    for candidate in names:
        if hasattr(value, candidate):
            return getattr(value, candidate)
    pytest.fail(f"RED：合同回执缺少字段 {name}", pytrace=False)


def _command_id(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        try:
            result = str(_field(value, "command_id", "commandId") or "").strip()
        except pytest.fail.Exception:
            continue
        if result:
            return result
    pytest.fail("RED：预检/执行回执没有稳定 command_id", pytrace=False)


def _table_exists(db: Database, table: str) -> bool:
    return db.fetchone(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ) is not None


def _count(db: Database, table: str, where: str = "1=1", params: tuple = ()) -> int:
    if not _table_exists(db, table):
        return 0
    return int(db.scalar(f"SELECT COUNT(*) FROM {table} WHERE {where}", params))


def _columns(db: Database, table: str) -> set[str]:
    return {str(row["name"]) for row in db.fetchall(f"PRAGMA table_info({table})")}


def _assert_columns(db: Database, table: str, required: Iterable[str], gate: str) -> None:
    missing = set(required) - _columns(db, table)
    assert not missing, f"{gate} RED：{table} 缺少生命周期列 {sorted(missing)}"


def _error_status(error: BaseException) -> int | None:
    for name in ("status_code", "http_status", "status"):
        value = getattr(error, name, None)
        if isinstance(value, int):
            return value
    detail = getattr(error, "detail", None)
    if isinstance(detail, Mapping):
        for name in ("status_code", "status"):
            value = detail.get(name)
            if isinstance(value, int):
                return value
    return None


def _assert_error(error: BaseException, allowed: set[int], gate: str) -> None:
    status = _error_status(error)
    assert status in allowed, (
        f"{gate} RED：错误必须暴露 HTTP 语义 {sorted(allowed)}，"
        f"实际为 {type(error).__name__}(status={status})"
    )


def _preflight_revoke(module: Any, graph: SeededGraph, *, key: str, reason: str) -> Any:
    return module.preflight_source_lifecycle(
        graph.db,
        actor_scope=graph.actor,
        command_type="revoke",
        target=graph.target,
        idempotency_key=key,
        reason=reason,
    )


def _revoke(module: Any, graph: SeededGraph, *, key: str, reason: str = "测试撤销") -> tuple[Any, Any]:
    preflight = _preflight_revoke(module, graph, key=key, reason=reason)
    receipt = module.execute_revoke_source(graph.db, preflight=preflight)
    return preflight, receipt


def _assert_source_denied(module: Any, graph: SeededGraph, source_id: str, gate: str) -> None:
    with pytest.raises(Exception) as caught:
        module.require_authorized_active_source(
            graph.db,
            actor_scope=graph.actor,
            source_id=source_id,
        )
    _assert_error(caught.value, {403, 404, 410}, gate)


def _file_effect_ids(graph: SeededGraph, command_id: str) -> list[str]:
    if not _table_exists(graph.db, "source_lifecycle_effects"):
        return []
    rows = graph.db.fetchall(
        """
        SELECT effect_id
          FROM source_lifecycle_effects
         WHERE command_id = ? AND effect_type = 'file_move'
         ORDER BY effect_id
        """,
        (command_id,),
    )
    return [str(row["effect_id"]) for row in rows]


def _finish_file_moves(module: Any, graph: SeededGraph, command_id: str, gate: str) -> None:
    effect_ids = _file_effect_ids(graph, command_id)
    assert effect_ids, f"{gate} RED：撤销没有写入持久化 file_move 副作用"
    for effect_id in effect_ids:
        module.reconcile_source_lifecycle_effect(graph.db, effect_id=effect_id)


def test_g01_same_key_same_request_returns_same_receipt_without_second_version_bump(
    tmp_path: Path,
) -> None:
    graph = _seed_graph(tmp_path)
    module = _contract(
        "G01",
        "preflight_source_lifecycle",
        "execute_revoke_source",
    )

    first_preflight, first_receipt = _revoke(module, graph, key="idem-same")
    first_version = int(
        graph.db.fetchone(
            "SELECT lifecycle_version FROM source_registry WHERE source_id=?",
            (graph.source_ids[0],),
        )["lifecycle_version"]
    )
    second_preflight, second_receipt = _revoke(module, graph, key="idem-same")
    second_version = int(
        graph.db.fetchone(
            "SELECT lifecycle_version FROM source_registry WHERE source_id=?",
            (graph.source_ids[0],),
        )["lifecycle_version"]
    )

    assert _command_id(first_preflight, first_receipt) == _command_id(
        second_preflight, second_receipt
    )
    assert second_version == first_version
    assert _count(graph.db, "source_lifecycle_commands") == 1
    assert _count(graph.db, "source_lifecycle_command_targets") == 1


def test_g02_same_key_different_request_is_409_and_does_not_mutate_again(
    tmp_path: Path,
) -> None:
    graph = _seed_graph(tmp_path)
    module = _contract("G02", "preflight_source_lifecycle", "execute_revoke_source")
    _revoke(module, graph, key="idem-conflict", reason="第一次请求")
    before = graph.db.fetchone(
        "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
        (graph.source_ids[0],),
    )

    with pytest.raises(Exception) as caught:
        _preflight_revoke(module, graph, key="idem-conflict", reason="不同的第二次请求")
    _assert_error(caught.value, {409}, "G02")

    after = graph.db.fetchone(
        "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
        (graph.source_ids[0],),
    )
    assert tuple(after) == tuple(before)
    assert _count(graph.db, "source_lifecycle_commands") == 1


def test_g03_cross_organization_attempt_has_zero_business_mutation(tmp_path: Path) -> None:
    graph = _seed_graph(tmp_path)
    module = _contract("G03", "preflight_source_lifecycle", "execute_revoke_source")
    graph.db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, cloud_api_url, cloud_instance_id,
            organization_id, organization_name, identity_state, identity_error,
            is_legacy_default, metadata_json, created_at, updated_at
        ) VALUES('sbx_org_b', 'organization', '组织乙', 'active', '', 'cloud_b',
                 'org_b', '组织乙', 'verified', '', 0, '{}', ?, ?)
        """,
        (NOW, NOW),
    )
    foreign_actor = FrozenActorScope(
        actor_id="user_b",
        organization_id="org_b",
        sandbox_id="sbx_org_b",
        client_id=graph.client_id,
    )
    before = {
        "source": tuple(
            graph.db.fetchone(
                "SELECT status, updated_at FROM source_registry WHERE source_id=?",
                (graph.source_ids[0],),
            )
        ),
        "document": tuple(
            graph.db.fetchone(
                "SELECT id, path, created_at FROM documents WHERE id=?",
                (graph.document_id,),
            )
        ),
        "v2": tuple(
            graph.db.fetchone(
                "SELECT id, parse_status, updated_at FROM v2_documents WHERE id=?",
                (graph.v2_document_id,),
            )
        ),
        "fact": tuple(
            graph.db.fetchone(
                "SELECT id, status, updated_at FROM atomic_facts WHERE id=?",
                (graph.fact_ids[0],),
            )
        ),
    }

    with pytest.raises(Exception) as caught:
        preflight = module.preflight_source_lifecycle(
            graph.db,
            actor_scope=foreign_actor,
            command_type="revoke",
            target=graph.target,
            idempotency_key="idem-cross-org",
            reason="越权请求",
        )
        module.execute_revoke_source(graph.db, preflight=preflight)
    _assert_error(caught.value, {403, 404}, "G03")

    after = {
        "source": tuple(
            graph.db.fetchone(
                "SELECT status, updated_at FROM source_registry WHERE source_id=?",
                (graph.source_ids[0],),
            )
        ),
        "document": tuple(
            graph.db.fetchone(
                "SELECT id, path, created_at FROM documents WHERE id=?",
                (graph.document_id,),
            )
        ),
        "v2": tuple(
            graph.db.fetchone(
                "SELECT id, parse_status, updated_at FROM v2_documents WHERE id=?",
                (graph.v2_document_id,),
            )
        ),
        "fact": tuple(
            graph.db.fetchone(
                "SELECT id, status, updated_at FROM atomic_facts WHERE id=?",
                (graph.fact_ids[0],),
            )
        ),
    }
    assert after == before
    assert _count(graph.db, "source_lifecycle_commands") == 0
    assert graph.file_path.read_text(encoding="utf-8") == "稳定来源原文：用于统一撤销合同测试。\n"


def test_g04_document_revoke_freezes_every_exact_source_id(tmp_path: Path) -> None:
    graph = _seed_graph(tmp_path, source_count=2)
    module = _contract(
        "G04",
        "resolve_document_source_targets",
        "preflight_source_lifecycle",
        "execute_revoke_source",
    )
    resolved = module.resolve_document_source_targets(
        graph.db,
        actor_scope=graph.actor,
        document_id=graph.document_id,
    )
    resolved_ids = {
        str(_field(item, "source_id", "sourceId")) for item in tuple(resolved)
    }
    assert resolved_ids == set(graph.source_ids)

    preflight, receipt = _revoke(module, graph, key="idem-multi-source")
    command_id = _command_id(preflight, receipt)
    frozen_ids = {
        str(row["source_id"])
        for row in graph.db.fetchall(
            "SELECT source_id FROM source_lifecycle_command_targets WHERE command_id=?",
            (command_id,),
        )
    }
    assert frozen_ids == set(graph.source_ids)
    statuses = graph.db.fetchall(
        "SELECT source_id, status FROM source_registry WHERE source_id IN (?, ?)",
        graph.source_ids,
    )
    assert {str(row["source_id"]): str(row["status"]) for row in statuses} == {
        source_id: "revoked" for source_id in graph.source_ids
    }


def test_g05_source_document_v2_and_facts_become_unreadable_in_one_commit(
    tmp_path: Path,
) -> None:
    graph = _seed_graph(tmp_path)
    module = _contract(
        "G05",
        "preflight_source_lifecycle",
        "execute_revoke_source",
        "require_authorized_active_source",
    )
    preflight = _preflight_revoke(
        module, graph, key="idem-atomic", reason="测试原子撤销"
    )
    # 在事实失效这一步故意中断；如果来源、文档或 v2 文档已经被单独提交，
    # 下面的回滚断言会立即抓到“半撤销”蜘蛛网。
    graph.db.execute(
        """
        CREATE TRIGGER fail_atomic_source_revoke
        BEFORE UPDATE OF status ON atomic_facts
        WHEN NEW.status = 'source_revoked'
        BEGIN
            SELECT RAISE(ABORT, 'injected atomic revoke failure');
        END
        """
    )
    try:
        module.execute_revoke_source(graph.db, preflight=preflight)
    except Exception:
        pass
    assert graph.db.fetchone(
        "SELECT status FROM source_registry WHERE source_id=?", (graph.source_ids[0],)
    )["status"] == "active"
    if {"lifecycle_status", "is_searchable"} <= _columns(graph.db, "documents"):
        assert tuple(
            graph.db.fetchone(
                "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
                (graph.document_id,),
            )
        ) == ("active", 1)
    if {"lifecycle_status", "is_searchable"} <= _columns(graph.db, "v2_documents"):
        assert tuple(
            graph.db.fetchone(
                "SELECT lifecycle_status, is_searchable FROM v2_documents WHERE id=?",
                (graph.v2_document_id,),
            )
        ) == ("active", 1)
    assert graph.db.fetchone(
        "SELECT status FROM atomic_facts WHERE id=?", (graph.fact_ids[0],)
    )["status"] == "active"

    graph.db.execute("DROP TRIGGER fail_atomic_source_revoke")
    receipt = module.execute_revoke_source(graph.db, preflight=preflight)
    command_id = _command_id(preflight, receipt)

    _assert_columns(
        graph.db, "documents", {"lifecycle_status", "is_searchable"}, "G05"
    )
    _assert_columns(
        graph.db, "v2_documents", {"lifecycle_status", "is_searchable"}, "G05"
    )
    _assert_columns(
        graph.db,
        "atomic_facts",
        {"source_revoked_by_command_id", "status_before_source_revoke"},
        "G05",
    )
    source = graph.db.fetchone(
        "SELECT status FROM source_registry WHERE source_id=?", (graph.source_ids[0],)
    )
    document = graph.db.fetchone(
        "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
        (graph.document_id,),
    )
    v2_document = graph.db.fetchone(
        "SELECT lifecycle_status, is_searchable FROM v2_documents WHERE id=?",
        (graph.v2_document_id,),
    )
    fact = graph.db.fetchone(
        """
        SELECT status, source_revoked_by_command_id, status_before_source_revoke
          FROM atomic_facts WHERE id=?
        """,
        (graph.fact_ids[0],),
    )
    assert str(source["status"]) == "revoked"
    assert tuple(document) == ("revoked", 0)
    assert tuple(v2_document) == ("revoked", 0)
    assert tuple(fact) == ("source_revoked", command_id, "active")
    _assert_source_denied(module, graph, graph.source_ids[0], "G05")

    graph.db.conn.close()
    graph.db = Database(graph.db_path)
    assert graph.db.fetchone(
        "SELECT status FROM source_registry WHERE source_id=?", (graph.source_ids[0],)
    )["status"] == "revoked"

    assert graph.db.fetchone(
        "SELECT status FROM atomic_facts WHERE id=?", (graph.fact_ids[0],)
    )["status"] == "source_revoked"


def test_g06_worker_stopped_and_stale_fts_row_still_fail_closed(tmp_path: Path) -> None:
    graph = _seed_graph(tmp_path)
    module = _contract(
        "G06",
        "preflight_source_lifecycle",
        "execute_revoke_source",
        "require_authorized_active_source",
    )
    _revoke(module, graph, key="idem-worker-stopped")

    # 模拟执行器完全停止且旧索引仍有命中。即使投影落后，权威门也必须拒绝。
    graph.db.execute(
        "DELETE FROM knowledge_master_index_fts WHERE entry_id=?", (graph.v2_document_id,)
    )
    graph.db.execute(
        """
        INSERT INTO knowledge_master_index_fts(
            entry_id, client_id, title, retrieval_summary, searchable_text,
            folder_category, document_role
        ) VALUES(?, ?, '过期索引命中', '过期', '稳定来源原文', '测试', '证据')
        """,
        (graph.v2_document_id, graph.client_id),
    )
    assert graph.db.scalar(
        "SELECT COUNT(*) FROM knowledge_master_index_fts WHERE entry_id=?",
        (graph.v2_document_id,),
    ) == 1
    assert graph.file_path.exists()
    _assert_source_denied(module, graph, graph.source_ids[0], "G06")

    graph.db.conn.close()
    graph.db = Database(graph.db_path)
    _assert_source_denied(module, graph, graph.source_ids[0], "G06")


def test_g07_file_move_failure_is_retryable_and_never_reactivates_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _seed_graph(tmp_path)
    module = _contract(
        "G07",
        "preflight_source_lifecycle",
        "execute_revoke_source",
        "reconcile_source_lifecycle_effect",
        "require_authorized_active_source",
    )
    preflight, receipt = _revoke(module, graph, key="idem-move-failure")
    command_id = _command_id(preflight, receipt)
    effect_ids = _file_effect_ids(graph, command_id)
    assert effect_ids, "G07 RED：撤销没有持久化 file_move 副作用"

    def fail_move(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("injected file move failure")

    monkeypatch.setattr(Path, "replace", fail_move)
    monkeypatch.setattr(shutil, "move", fail_move)
    monkeypatch.setattr(os, "replace", fail_move)
    try:
        module.reconcile_source_lifecycle_effect(graph.db, effect_id=effect_ids[0])
    except OSError:
        # 实现可以把错误向执行器抛出，但必须先持久化可重试状态。
        pass

    effect = graph.db.fetchone(
        "SELECT state FROM source_lifecycle_effects WHERE effect_id=?", (effect_ids[0],)
    )
    source = graph.db.fetchone(
        "SELECT status FROM source_registry WHERE source_id=?", (graph.source_ids[0],)
    )
    assert str(effect["state"]) == "failed_retryable"
    assert str(source["status"]) == "revoked"
    assert graph.file_path.exists()
    _assert_source_denied(module, graph, graph.source_ids[0], "G07")


def test_g08_restore_reuses_all_stable_ids_and_advances_lifecycle_version(
    tmp_path: Path,
) -> None:
    graph = _seed_graph(tmp_path)
    module = _contract(
        "G08",
        "preflight_source_lifecycle",
        "execute_revoke_source",
        "reconcile_source_lifecycle_effect",
        "stage_restore_payloads",
        "execute_restore_source",
    )
    preflight, revoke_receipt = _revoke(module, graph, key="idem-restore-base")
    command_id = _command_id(preflight, revoke_receipt)
    revoked_version = int(
        graph.db.fetchone(
            "SELECT lifecycle_version FROM source_registry WHERE source_id=?",
            (graph.source_ids[0],),
        )["lifecycle_version"]
    )
    _finish_file_moves(module, graph, command_id, "G08")
    staged = module.stage_restore_payloads(
        receipt=revoke_receipt,
        data_dir=graph.data_dir,
    )
    module.execute_restore_source(
        graph.db,
        actor_scope=graph.actor,
        command_id=command_id,
        idempotency_key="idem-restore",
        staged_payloads=staged,
    )

    source = graph.db.fetchone(
        "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
        (graph.source_ids[0],),
    )
    assert tuple(source) == ("active", revoked_version + 1)
    assert _count(graph.db, "source_registry", "source_id=?", (graph.source_ids[0],)) == 1
    assert _count(graph.db, "documents", "id=?", (graph.document_id,)) == 1
    assert _count(graph.db, "v2_documents", "id=?", (graph.v2_document_id,)) == 1
    assert _count(graph.db, "atomic_facts", "id=?", (graph.fact_ids[0],)) == 1
    # This contract fixture deliberately has no knowledge-version row, no
    # sections/chunks and no committed import-publication receipt.  Restore
    # reopens the stable source authorization, but historical searchability is
    # not sufficient to make this incomplete document queryable again.
    assert tuple(
        graph.db.fetchone(
            "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
            (graph.document_id,),
        )
    ) == ("active", 0)
    assert tuple(
        graph.db.fetchone(
            "SELECT lifecycle_status, is_searchable FROM v2_documents WHERE id=?",
            (graph.v2_document_id,),
        )
    ) == ("active", 0)
    assert graph.db.fetchone(
        "SELECT status FROM atomic_facts WHERE id=?", (graph.fact_ids[0],)
    )["status"] == "inactive"


def test_g09_restore_after_authoritative_retention_expiry_is_410(tmp_path: Path) -> None:
    graph = _seed_graph(tmp_path)
    module = _contract(
        "G09",
        "preflight_source_lifecycle",
        "execute_revoke_source",
        "reconcile_source_lifecycle_effect",
        "stage_restore_payloads",
        "execute_restore_source",
    )
    preflight, revoke_receipt = _revoke(module, graph, key="idem-expired-base")
    command_id = _command_id(preflight, revoke_receipt)
    _finish_file_moves(module, graph, command_id, "G09")
    staged = module.stage_restore_payloads(
        receipt=revoke_receipt,
        data_dir=graph.data_dir,
    )
    graph.db.execute(
        "UPDATE source_registry SET retention_until=? WHERE source_id=?",
        (PAST, graph.source_ids[0]),
    )
    before = graph.db.fetchone(
        "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
        (graph.source_ids[0],),
    )

    with pytest.raises(Exception) as caught:
        module.execute_restore_source(
            graph.db,
            actor_scope=graph.actor,
            command_id=command_id,
            idempotency_key="idem-expired-restore",
            staged_payloads=staged,
        )
    _assert_error(caught.value, {410}, "G09")

    after = graph.db.fetchone(
        "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
        (graph.source_ids[0],),
    )
    assert tuple(after) == tuple(before)
    assert str(after["status"]) == "revoked"


def test_g10_old_active_sync_event_cannot_revive_newer_revocation_tombstone(
    tmp_path: Path,
) -> None:
    graph = _seed_graph(tmp_path)
    module = _contract(
        "G10",
        "preflight_source_lifecycle",
        "execute_revoke_source",
        "apply_remote_lifecycle_event",
    )
    _revoke(module, graph, key="idem-new-tombstone")
    revoked = graph.db.fetchone(
        "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
        (graph.source_ids[0],),
    )
    revoked_version = int(revoked["lifecycle_version"])

    result = module.apply_remote_lifecycle_event(
        graph.db,
        source_id=graph.source_ids[0],
        incoming_status="active",
        incoming_lifecycle_version=revoked_version - 1,
        organization_id=graph.organization_id,
        sandbox_id=graph.sandbox_id,
        event_id="remote-old-active-event",
        occurred_at=NOW,
    )
    assert _field(result, "applied") is False
    current = graph.db.fetchone(
        "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
        (graph.source_ids[0],),
    )
    assert tuple(current) == ("revoked", revoked_version)

    graph.db.conn.close()
    reopened = Database(graph.db_path)
    persisted = reopened.fetchone(
        "SELECT status, lifecycle_version FROM source_registry WHERE source_id=?",
        (graph.source_ids[0],),
    )
    assert tuple(persisted) == ("revoked", revoked_version)


def test_g11_remote_projection_aggregates_sibling_sources_and_repairs_drift(
    tmp_path: Path,
) -> None:
    """同一文档的任一来源有墓碑，读投影都必须主动 fail-closed。"""

    graph = _seed_graph(tmp_path, source_count=2)
    module = _contract(
        "G11",
        "ensure_schema",
        "apply_remote_lifecycle_event",
    )
    module.ensure_schema(graph.db)

    second_version = int(
        graph.db.fetchone(
            "SELECT lifecycle_version FROM source_registry WHERE source_id=?",
            (graph.source_ids[1],),
        )["lifecycle_version"]
    )
    module.apply_remote_lifecycle_event(
        graph.db,
        source_id=graph.source_ids[1],
        incoming_status="revoked",
        incoming_lifecycle_version=second_version + 1,
        organization_id=graph.organization_id,
        sandbox_id=graph.sandbox_id,
        event_id="remote-revoke-sibling-source",
        occurred_at=NOW,
    )

    assert tuple(
        graph.db.fetchone(
            "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
            (graph.document_id,),
        )
    ) == ("revoked", 0)
    all_v2 = graph.db.fetchall(
        """
        SELECT lifecycle_status, is_searchable FROM v2_documents
         WHERE document_id=? ORDER BY id
        """,
        (graph.document_id,),
    )
    assert [tuple(row) for row in all_v2] == [("revoked", 0)]

    # 模拟旧消费者/旧同步任务把投影误写回可搜索；下一条相关事件必须主动纠偏。
    graph.db.execute(
        "UPDATE documents SET lifecycle_status='active', is_searchable=1 WHERE id=?",
        (graph.document_id,),
    )
    graph.db.execute(
        """
        UPDATE v2_documents SET lifecycle_status='active', is_searchable=1
         WHERE document_id=?
        """,
        (graph.document_id,),
    )
    first_version = int(
        graph.db.fetchone(
            "SELECT lifecycle_version FROM source_registry WHERE source_id=?",
            (graph.source_ids[0],),
        )["lifecycle_version"]
    )
    module.apply_remote_lifecycle_event(
        graph.db,
        source_id=graph.source_ids[0],
        incoming_status="active",
        incoming_lifecycle_version=first_version + 1,
        organization_id=graph.organization_id,
        sandbox_id=graph.sandbox_id,
        event_id="remote-active-repairs-projection",
        occurred_at=NOW,
    )

    repaired_document = graph.db.fetchone(
        "SELECT lifecycle_status, is_searchable FROM documents WHERE id=?",
        (graph.document_id,),
    )
    repaired_v2 = graph.db.fetchall(
        """
        SELECT lifecycle_status, is_searchable FROM v2_documents
         WHERE document_id=? ORDER BY id
        """,
        (graph.document_id,),
    )
    assert tuple(repaired_document) == ("revoked", 0)
    assert [tuple(row) for row in repaired_v2] == [("revoked", 0)]


def test_g12_restore_validates_document_chain_before_moving_files(tmp_path: Path) -> None:
    graph = _seed_graph(tmp_path)
    module = _contract(
        "G12",
        "preflight_source_lifecycle",
        "execute_revoke_source",
        "reconcile_source_lifecycle_effect",
        "stage_restore_payloads",
        "execute_restore_source",
    )
    preflight, revoke_receipt = _revoke(module, graph, key="idem-g12-base")
    revoke_command_id = _command_id(preflight, revoke_receipt)
    _finish_file_moves(module, graph, revoke_command_id, "G12")
    staged = module.stage_restore_payloads(receipt=revoke_receipt, data_dir=graph.data_dir)
    graph.db.execute(
        "DELETE FROM v2_documents WHERE document_id=?",
        (graph.document_id,),
    )

    with pytest.raises(Exception) as caught:
        module.execute_restore_source(
            graph.db,
            actor_scope=graph.actor,
            command_id=revoke_command_id,
            idempotency_key="idem-g12-restore",
            staged_payloads=staged,
        )
    _assert_error(caught.value, {409}, "G12")

    assert not graph.file_path.exists(), "资料链无效时不得先把原件搬回可见路径"
    assert all(Path(item.staging_path).is_file() for item in staged.payloads)
    assert graph.db.fetchone(
        "SELECT status FROM source_registry WHERE source_id=?", (graph.source_ids[0],)
    )["status"] == "revoked"

def test_g13_restore_db_failure_compensates_file_and_persists_effect(tmp_path: Path) -> None:
    graph = _seed_graph(tmp_path)
    module = _contract(
        "G13",
        "preflight_source_lifecycle",
        "execute_revoke_source",
        "reconcile_source_lifecycle_effect",
        "stage_restore_payloads",
        "execute_restore_source",
    )
    preflight, revoke_receipt = _revoke(module, graph, key="idem-g13-base")
    revoke_command_id = _command_id(preflight, revoke_receipt)
    _finish_file_moves(module, graph, revoke_command_id, "G13")
    staged = module.stage_restore_payloads(receipt=revoke_receipt, data_dir=graph.data_dir)
    graph.db.execute(
        """
        CREATE TRIGGER fail_restore_activation
        BEFORE UPDATE OF status ON source_registry
        WHEN NEW.status='active'
        BEGIN
            SELECT RAISE(ABORT, 'injected restore activation failure');
        END
        """
    )

    with pytest.raises(Exception):
        module.execute_restore_source(
            graph.db,
            actor_scope=graph.actor,
            command_id=revoke_command_id,
            idempotency_key="idem-g13-restore",
            staged_payloads=staged,
        )

    assert not graph.file_path.exists(), "数据库激活失败后必须把原件补偿回隔离区"
    assert all(Path(item.staging_path).is_file() for item in staged.payloads)
    restore_command = graph.db.fetchone(
        """
        SELECT command_id FROM source_lifecycle_commands
         WHERE command_type='restore' AND target_id=?
        """,
        (revoke_command_id,),
    )
    assert restore_command is not None
    effects = graph.db.fetchall(
        """
        SELECT state FROM source_lifecycle_effects
         WHERE command_id=? AND effect_type='restore_file_move'
        """,
        (str(restore_command["command_id"]),),
    )
    assert effects and {str(row["state"]) for row in effects} <= {
        "failed_retryable",
        "compensated",
    }
    assert graph.db.fetchone(
        "SELECT status FROM source_registry WHERE source_id=?", (graph.source_ids[0],)
    )["status"] == "revoked"

    graph.db.execute("DROP TRIGGER fail_restore_activation")
    retry_receipt = module.execute_restore_source(
        graph.db,
        actor_scope=graph.actor,
        command_id=revoke_command_id,
        idempotency_key="idem-g13-restore",
        staged_payloads=staged,
    )
    assert _field(retry_receipt, "state") == "completed"
    assert graph.file_path.is_file()
    assert graph.db.fetchone(
        "SELECT status FROM source_registry WHERE source_id=?", (graph.source_ids[0],)
    )["status"] == "active"
    final_effects = graph.db.fetchall(
        """
        SELECT state FROM source_lifecycle_effects
         WHERE command_id=? AND effect_type='restore_file_move'
        """,
        (str(restore_command["command_id"]),),
    )
    assert final_effects and {str(row["state"]) for row in final_effects} == {"completed"}
