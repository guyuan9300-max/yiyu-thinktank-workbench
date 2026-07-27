from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

from app.services.active_queryable_authority import (
    ActiveQueryableError,
    require_active_queryable_document,
)
from app.services.document_materialization_receipts import (
    DocumentMaterializationError,
    publish_document_materialization_receipt,
)
from app.services.knowledge_v2 import (
    ingest_document_knowledge,
    upsert_canonical_text_document,
)
from app.services.sandbox_registry import DEFAULT_LOCAL_SANDBOX_ID
from tests.test_source_registry_fail_closed_gate import NOW, _client, _db


def _scope() -> dict[str, str]:
    return {
        "actor_id": "user_a",
        "organization_id": "",
        "sandbox_id": DEFAULT_LOCAL_SANDBOX_ID,
        "client_id": "client_a",
    }


def _canonical(db, tmp_path: Path) -> dict[str, str]:
    result = upsert_canonical_text_document(
        db,
        data_dir=tmp_path,
        client_id="client_a",
        canonical_kind="weekly_review_doc",
        origin_type="weekly_review",
        origin_id="review_receipt",
        title="周复盘",
        text="本周完成了试点访谈，并确认下周继续验证服务流程。",
        visible_category="战略陪伴",
        secondary_category="周复盘",
        created_at=NOW,
        updated_at=NOW,
        owner_user_id="user_a",
    )
    assert result is not None
    return result


def test_canonical_materialization_receipt_opens_the_shared_read_gate(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)

    receipt = require_active_queryable_document(
        db,
        actor_scope=_scope(),
        client_id="client_a",
        document_id=result["documentId"],
    )

    assert receipt.materialization_receipt_id == result["materializationReceiptId"]
    assert receipt.materialization_kind == "canonical"
    assert receipt.activation_attempt_id == ""
    row = db.fetchone(
        "SELECT * FROM document_materialization_receipts WHERE receipt_id=?",
        (receipt.materialization_receipt_id,),
    )
    assert row is not None
    assert row["state"] == "committed"
    assert row["source_registry_id"] == result["sourceRegistryId"]


@pytest.mark.parametrize(
    ("mutation", "error_code"),
    [
        (
            "UPDATE document_materialization_receipts SET sandbox_id='sbx_other'",
            "active_queryable_materialization_receipt_mismatch",
        ),
        (
            "UPDATE document_materialization_receipts SET projection_content_hash='tampered'",
            "active_queryable_materialization_receipt_mismatch",
        ),
        (
            "UPDATE document_materialization_receipts SET source_content_hash='tampered'",
            "active_queryable_materialization_source_hash_mismatch",
        ),
    ],
)
def test_tampered_materialization_receipt_fails_closed(
    tmp_path: Path, mutation: str, error_code: str
) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    db.execute(mutation)

    with pytest.raises(ActiveQueryableError) as exc_info:
        require_active_queryable_document(
            db,
            actor_scope=_scope(),
            client_id="client_a",
            document_id=result["documentId"],
        )
    assert exc_info.value.code == error_code


def test_missing_or_changed_published_file_fails_closed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    row = db.fetchone(
        "SELECT published_path FROM document_materialization_receipts WHERE receipt_id=?",
        (result["materializationReceiptId"],),
    )
    assert row is not None
    Path(str(row["published_path"])).write_text("被篡改但数据库未更新", encoding="utf-8")

    with pytest.raises(ActiveQueryableError) as exc_info:
        require_active_queryable_document(
            db,
            actor_scope=_scope(),
            client_id="client_a",
            document_id=result["documentId"],
        )
    assert exc_info.value.code == "active_queryable_materialization_file_mismatch"


def test_same_count_projection_payload_mutation_fails_closed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    row = db.fetchone(
        "SELECT id, content, searchable_text FROM v2_chunks WHERE v2_document_id=? LIMIT 1",
        (result["v2DocumentId"],),
    )
    assert row is not None
    changed_content = "异" * len(str(row["content"] or ""))
    changed_searchable = "变" * len(str(row["searchable_text"] or ""))
    db.execute(
        "UPDATE v2_chunks SET content=?, searchable_text=? WHERE id=?",
        (changed_content, changed_searchable, str(row["id"])),
    )

    with pytest.raises(ActiveQueryableError) as exc_info:
        require_active_queryable_document(
            db,
            actor_scope=_scope(),
            client_id="client_a",
            document_id=result["documentId"],
        )
    assert exc_info.value.code == "active_queryable_materialization_payload_mismatch"


@pytest.mark.parametrize("table_name", ["documents", "v2_documents"])
def test_projection_scope_mutation_after_receipt_fails_closed(
    tmp_path: Path, table_name: str
) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    row_id = result["documentId"] if table_name == "documents" else result["v2DocumentId"]
    db.execute(f"UPDATE {table_name} SET organization_id='org_other' WHERE id=?", (row_id,))

    with pytest.raises(ActiveQueryableError) as exc_info:
        require_active_queryable_document(
            db,
            actor_scope=_scope(),
            client_id="client_a",
            document_id=result["documentId"],
        )
    assert exc_info.value.code == "active_queryable_materialization_receipt_mismatch"


def test_revoked_source_still_fails_closed_even_with_committed_receipt(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    db.execute(
        "UPDATE source_registry SET status='revoked', lifecycle_version=lifecycle_version+1 WHERE source_id=?",
        (result["sourceRegistryId"],),
    )

    with pytest.raises(ActiveQueryableError) as exc_info:
        require_active_queryable_document(
            db,
            actor_scope=_scope(),
            client_id="client_a",
            document_id=result["documentId"],
        )
    assert exc_info.value.code == "active_queryable_source_inactive"


def test_direct_ingest_publishes_a_non_import_receipt(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    source_path = tmp_path / "direct.txt"
    source_path.write_text("客户确认六个月试点，并指定下周完成第二轮访谈。", encoding="utf-8")
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, original_source_path, kind, source,
            excerpt, tags_json, created_at, organization_id, owner_user_id,
            visibility_scope, content_domain, lifecycle_status,
            is_searchable, content_search_eligible
        ) VALUES('doc_direct', 'client_a', '直接资料', ?, ?, 'txt', 'answer_memory_doc',
                 '', '[]', ?, '', 'user_a', 'project_public', 'work', 'active', 1, 1)
        """,
        (str(source_path), str(source_path), NOW),
    )

    result = ingest_document_knowledge(
        db,
        data_dir=tmp_path,
        client_id="client_a",
        import_id=None,
        document_id="doc_direct",
        source_path=source_path,
        original_source_path=source_path,
        title="直接资料",
        kind="txt",
        source="answer_memory_doc",
        fallback_excerpt="",
        created_at=NOW,
        background_work_dispatcher=object(),
        owner_user_id="user_a",
    )

    receipt = require_active_queryable_document(
        db,
        actor_scope=_scope(),
        client_id="client_a",
        document_id="doc_direct",
    )
    assert receipt.materialization_receipt_id == result["materialization_receipt_id"]
    assert receipt.materialization_kind == "direct"
    attempts_table = db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='import_activation_attempts'"
    )
    assert attempts_table is None or db.scalar(
        "SELECT COUNT(1) FROM import_activation_attempts WHERE document_id='doc_direct'"
    ) == 0


def test_direct_ingest_can_keep_parsing_deterministic_but_use_app_ai_for_broadcast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    _client(db)
    source_path = tmp_path / "direct-broadcast-ai.txt"
    source_path.write_text("客户确认继续试点，并指定下周复核风险。", encoding="utf-8")
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, original_source_path, kind, source,
            excerpt, tags_json, created_at, organization_id, owner_user_id,
            visibility_scope, content_domain, lifecycle_status,
            is_searchable, content_search_eligible
        ) VALUES('doc_direct_broadcast_ai', 'client_a', '直接资料', ?, ?, 'txt',
                 'answer_export_doc', '', '[]', ?, '', 'user_a',
                 'project_public', 'work', 'active', 1, 1)
        """,
        (str(source_path), str(source_path), NOW),
    )
    app_ai = object()
    observed: list[object] = []

    def record_broadcast(_db, ai, **_kwargs):
        observed.append(ai)
        return {"triggered": [], "skipped": [], "errors": []}

    monkeypatch.setattr(
        "app.services.data_center_broadcast.broadcast_data_changed",
        record_broadcast,
    )

    ingest_document_knowledge(
        db,
        data_dir=tmp_path,
        client_id="client_a",
        import_id=None,
        document_id="doc_direct_broadcast_ai",
        source_path=source_path,
        original_source_path=source_path,
        title="直接资料",
        kind="txt",
        source="answer_export_doc",
        fallback_excerpt="",
        created_at=NOW,
        ai_service=None,
        broadcast_ai_service=app_ai,
        background_work_dispatcher=object(),
        owner_user_id="user_a",
    )

    assert observed == [app_ai]


def test_direct_managed_file_same_size_mutation_fails_closed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    source_path = tmp_path / "direct-mutable.txt"
    source_path.write_text("客户确认六个月试点，并指定下周完成第二轮访谈。", encoding="utf-8")
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, original_source_path, kind, source,
            excerpt, tags_json, created_at, organization_id, owner_user_id,
            visibility_scope, content_domain, lifecycle_status,
            is_searchable, content_search_eligible
        ) VALUES('doc_direct_mutable', 'client_a', '直接资料', ?, ?, 'txt', 'answer_memory_doc',
                 '', '[]', ?, '', 'user_a', 'project_public', 'work', 'active', 1, 1)
        """,
        (str(source_path), str(source_path), NOW),
    )
    ingest_document_knowledge(
        db,
        data_dir=tmp_path,
        client_id="client_a",
        import_id=None,
        document_id="doc_direct_mutable",
        source_path=source_path,
        original_source_path=source_path,
        title="直接资料",
        kind="txt",
        source="answer_memory_doc",
        fallback_excerpt="",
        created_at=NOW,
        background_work_dispatcher=object(),
        owner_user_id="user_a",
    )
    row = db.fetchone(
        "SELECT managed_path FROM v2_documents WHERE document_id='doc_direct_mutable'"
    )
    assert row is not None
    managed = Path(str(row["managed_path"]))
    original = managed.read_bytes()
    managed.write_bytes(b"x" * len(original))

    with pytest.raises(ActiveQueryableError) as exc_info:
        require_active_queryable_document(
            db,
            actor_scope=_scope(),
            client_id="client_a",
            document_id="doc_direct_mutable",
        )
    assert exc_info.value.code == "active_queryable_materialization_file_mismatch"


def test_publication_rejects_cross_scope_projection(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _client(db)
    result = _canonical(db, tmp_path)
    db.execute("DELETE FROM document_materialization_receipts")
    db.execute(
        "UPDATE v2_documents SET organization_id='org_other' WHERE id=?",
        (result["v2DocumentId"],),
    )
    managed_path = Path(
        str(db.fetchone("SELECT managed_path FROM v2_documents WHERE id=?", (result["v2DocumentId"],))["managed_path"])
    )

    with pytest.raises(DocumentMaterializationError) as exc_info:
        publish_document_materialization_receipt(
            db,
            materialization_kind="canonical",
            client_id="client_a",
            document_id=result["documentId"],
            v2_document_id=result["v2DocumentId"],
            knowledge_document_id=result["knowledgeDocumentId"],
            source_registry_id=result["sourceRegistryId"],
            published_path=managed_path,
            now=NOW,
        )
    assert exc_info.value.code == "materialization_source_scope_mismatch"
    assert db.scalar("SELECT COUNT(1) FROM document_materialization_receipts") == 0


def test_receipt_write_failure_never_falls_back_to_implicit_queryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    _client(db)

    def fail_publish(*_args, **_kwargs):
        raise RuntimeError("injected receipt failure")

    monkeypatch.setattr(
        "app.services.document_materialization_receipts.publish_document_materialization_receipt",
        fail_publish,
    )
    with pytest.raises(RuntimeError, match="injected receipt failure"):
        upsert_canonical_text_document(
            db,
            data_dir=tmp_path,
            client_id="client_a",
            canonical_kind="weekly_review_doc",
            origin_type="weekly_review",
            origin_id="review_failed_receipt",
            title="周复盘",
            text="本周完成试点，下周继续验证。",
            visible_category="战略陪伴",
            secondary_category="周复盘",
            created_at=NOW,
            updated_at=NOW,
            owner_user_id="user_a",
        )

    document_row = db.fetchone(
        "SELECT id FROM documents WHERE origin_id='review_failed_receipt'"
    )
    assert document_row is None
    assert db.scalar("SELECT COUNT(1) FROM document_materialization_receipts") == 0


def test_failed_canonical_update_preserves_the_previous_queryable_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path)
    _client(db)
    original = _canonical(db, tmp_path)
    managed_row = db.fetchone(
        "SELECT managed_path FROM v2_documents WHERE id=?",
        (original["v2DocumentId"],),
    )
    assert managed_row is not None
    managed_path = Path(str(managed_row["managed_path"]))
    original_bytes = managed_path.read_bytes()

    def fail_publish(*_args, **_kwargs):
        raise RuntimeError("injected update receipt failure")

    monkeypatch.setattr(
        "app.services.document_materialization_receipts.publish_document_materialization_receipt",
        fail_publish,
    )
    with pytest.raises(RuntimeError, match="injected update receipt failure"):
        upsert_canonical_text_document(
            db,
            data_dir=tmp_path,
            client_id="client_a",
            canonical_kind="weekly_review_doc",
            origin_type="weekly_review",
            origin_id="review_receipt",
            title="周复盘",
            text="这是一次尚未拿到正式回执的新内容，不能破坏上一版。",
            visible_category="战略陪伴",
            secondary_category="周复盘",
            created_at=NOW,
            updated_at="2026-07-21T10:00:00+08:00",
            owner_user_id="user_a",
        )

    assert managed_path.read_bytes() == original_bytes
    receipt = require_active_queryable_document(
        db,
        actor_scope=_scope(),
        client_id="client_a",
        document_id=original["documentId"],
    )
    assert receipt.materialization_receipt_id == original["materializationReceiptId"]


def test_canonical_update_publishes_a_new_immutable_content_version(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    _client(db)
    original = _canonical(db, tmp_path)
    original_row = db.fetchone(
        "SELECT managed_path FROM v2_documents WHERE id=?",
        (original["v2DocumentId"],),
    )
    assert original_row is not None
    original_path = Path(str(original_row["managed_path"]))
    original_bytes = original_path.read_bytes()

    updated = upsert_canonical_text_document(
        db,
        data_dir=tmp_path,
        client_id="client_a",
        canonical_kind="weekly_review_doc",
        origin_type="weekly_review",
        origin_id="review_receipt",
        title="周复盘",
        text="本周已完成第二轮访谈，并确认下周启动服务流程试运行。",
        visible_category="战略陪伴",
        secondary_category="周复盘",
        created_at=NOW,
        updated_at="2026-07-21T10:00:00+08:00",
        owner_user_id="user_a",
    )
    assert updated is not None
    updated_row = db.fetchone(
        "SELECT managed_path FROM v2_documents WHERE id=?",
        (updated["v2DocumentId"],),
    )
    assert updated_row is not None
    updated_path = Path(str(updated_row["managed_path"]))

    assert updated_path != original_path
    assert original_path.is_file()
    assert original_path.read_bytes() == original_bytes
    assert updated_path.is_file()
    assert updated_path.read_bytes() != original_bytes
    assert original_path.stem != updated_path.stem
    receipt = require_active_queryable_document(
        db,
        actor_scope=_scope(),
        client_id="client_a",
        document_id=updated["documentId"],
    )
    assert receipt.materialization_receipt_id == updated["materializationReceiptId"]


def test_abrupt_exit_after_immutable_publish_keeps_old_authority_queryable(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    _client(db)
    original = _canonical(db, tmp_path)
    original_row = db.fetchone(
        "SELECT managed_path FROM v2_documents WHERE id=?",
        (original["v2DocumentId"],),
    )
    assert original_row is not None
    original_path = Path(str(original_row["managed_path"]))
    original_bytes = original_path.read_bytes()
    db.conn.close()

    script = textwrap.dedent(
        """
        import os
        from pathlib import Path

        from app.db import Database
        import app.services.knowledge_v2 as knowledge_v2

        data_dir = Path(os.environ["YIYU_CRASH_DATA_DIR"])
        db = Database(data_dir / "app.db")
        original_publish = knowledge_v2._publish_immutable_managed_text

        def publish_then_crash(path, text):
            original_publish(path, text)
            os._exit(91)

        knowledge_v2._publish_immutable_managed_text = publish_then_crash
        knowledge_v2.upsert_canonical_text_document(
            db,
            data_dir=data_dir,
            client_id="client_a",
            canonical_kind="weekly_review_doc",
            origin_type="weekly_review",
            origin_id="review_receipt",
            title="周复盘",
            text="这是崩溃窗口中的新版本，绝不能覆盖上一版权威文件。",
            visible_category="战略陪伴",
            secondary_category="周复盘",
            created_at="2026-07-20T00:00:00+00:00",
            updated_at="2026-07-21T11:00:00+08:00",
            owner_user_id="user_a",
        )
        """
    )
    environment = os.environ.copy()
    environment["YIYU_CRASH_DATA_DIR"] = str(tmp_path)
    backend_root = Path(__file__).resolve().parents[1]
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(backend_root), environment.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=backend_root,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 91, completed.stderr

    reopened = _db(tmp_path)
    current = reopened.fetchone(
        "SELECT managed_path FROM v2_documents WHERE id=?",
        (original["v2DocumentId"],),
    )
    assert current is not None
    assert Path(str(current["managed_path"])) == original_path
    assert original_path.read_bytes() == original_bytes
    assert reopened.scalar(
        "SELECT COUNT(*) FROM source_registry WHERE client_id='client_a'"
    ) == 1
    assert reopened.scalar(
        "SELECT COUNT(*) FROM document_materialization_receipts WHERE client_id='client_a'"
    ) == 1
    receipt = require_active_queryable_document(
        reopened,
        actor_scope=_scope(),
        client_id="client_a",
        document_id=original["documentId"],
    )
    assert receipt.materialization_receipt_id == original["materializationReceiptId"]

    # The crash may leave the newly published content-addressed file behind,
    # but SQLite still references only the old immutable authority version.
    version_files = list(original_path.parent.glob("*.md"))
    assert original_path in version_files
    assert len(version_files) == 2
