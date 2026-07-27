"""Focused contracts for the standard prepared-document activation boundary.

These tests use disposable TestClient databases only.  They prove that the
standard import worker carries its immutable import/scope identity into the
shared activation service and that a late authority rejection rolls back the
whole activation transaction before the existing compensation path settles.
Backfill and internet-PDF workers are deliberately outside this contract.
"""

from __future__ import annotations

from pathlib import Path
import pytest

from app.services import (
    document_activation_publisher,
    import_activation_attempts,
    prepared_document_activation,
)
from tests.test_revoked_reimport_contract import (
    _import_one,
    _wait_for_import_terminal,
)
from tests.test_workspace_chat_legacy_value_recovery import _create_client, _make_client


_SOURCE_TEXT = """# 标准导入激活合同

项目负责人：顾源源。
项目预算为30万元。
"""


def _assert_import_failed_without_new_active_authority(db, import_id: str) -> None:
    settled = _wait_for_import_terminal(db, import_id, timeout_seconds=60.0)
    assert settled == {"status": "failed", "imported_count": 0, "skipped_count": 0}
    attempt = db.fetchone(
        "SELECT document_id, state FROM import_activation_attempts WHERE import_id=?",
        (import_id,),
    )
    assert attempt is not None
    assert str(attempt["state"] or "") == "compensated"
    assert int(
        db.scalar(
            "SELECT COUNT(1) FROM source_registry sr "
            "JOIN v2_documents vd ON vd.id=sr.raw_reference "
            "WHERE vd.document_id=? AND sr.status IN ('preparing','active')",
            (str(attempt["document_id"]),),
        )
        or 0
    ) == 0


def test_standard_import_passes_scope_and_import_identity_to_shared_activation(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    try:
        client_id = _create_client(client, "标准导入共享激活")
        source = tmp_path / "standard-shared-activation.md"
        source.write_text(_SOURCE_TEXT, encoding="utf-8")
        original = (
            prepared_document_activation
            .finalize_prepared_document_activation_in_transaction
        )
        observed: dict[str, object] = {"precommit_called": False}

        def capture_and_finalize(conn, **kwargs):
            observed.update(
                {
                    "import_id": kwargs.get("import_id"),
                    "client_id": kwargs.get("client_id"),
                    "document_id": kwargs.get("document_id"),
                    "organization_id": kwargs.get("organization_id"),
                    "sandbox_id": kwargs.get("sandbox_id"),
                    "actor_scope": dict(kwargs.get("actor_scope") or {}),
                }
            )
            authority_check = kwargs["precommit_authority_check"]

            def checked(inner_conn):
                observed["precommit_called"] = True
                assert inner_conn is conn
                return authority_check(inner_conn)

            kwargs["precommit_authority_check"] = checked
            result = original(conn, **kwargs)
            observed["receipt"] = result.activation_receipt.to_dict()
            observed["root_event_id"] = result.root_event_id
            return result

        monkeypatch.setattr(
            prepared_document_activation,
            "finalize_prepared_document_activation_in_transaction",
            capture_and_finalize,
        )
        queued = _import_one(client, client_id, source)
        db = client.app.state.app_state.db
        settled = _wait_for_import_terminal(db, str(queued["id"]), timeout_seconds=12.0)

        assert settled == {"status": "completed", "imported_count": 1, "skipped_count": 0}
        assert observed["import_id"] == str(queued["id"])
        assert observed["client_id"] == client_id
        assert observed["precommit_called"] is True
        assert str(observed["document_id"] or "")
        assert str(observed["sandbox_id"] or "")
        actor_scope = observed["actor_scope"]
        assert actor_scope["organization_id"] == observed["organization_id"]
        assert actor_scope["sandbox_id"] == observed["sandbox_id"]

        committed = db.fetchone(
            """
            SELECT a.import_id, a.client_id, a.document_id,
                   a.organization_id, a.sandbox_id, a.state AS attempt_state,
                   o.state AS ownership_state,
                   sr.org_id AS source_organization_id,
                   sr.sandbox_id AS source_sandbox_id,
                   sr.status AS source_status,
                   d.lifecycle_status AS document_status, d.is_searchable,
                   vd.lifecycle_status AS v2_status,
                   kd.lifecycle_status AS knowledge_status
              FROM import_activation_attempts a
              JOIN import_document_ownership o
                ON o.import_id=a.import_id AND o.document_id=a.document_id
              JOIN source_registry sr ON sr.source_id=a.source_registry_id
              JOIN documents d ON d.id=a.document_id AND d.client_id=a.client_id
              JOIN v2_documents vd ON vd.id=a.v2_document_id
              JOIN knowledge_documents kd ON kd.id=a.knowledge_document_id
             WHERE a.import_id=?
            """,
            (str(queued["id"]),),
        )
        assert committed is not None
        assert str(committed["client_id"]) == client_id
        assert str(committed["document_id"]) == observed["document_id"]
        assert str(committed["organization_id"] or "") == str(
            observed["organization_id"] or ""
        )
        assert str(committed["sandbox_id"] or "") == str(observed["sandbox_id"])
        assert str(committed["source_organization_id"] or "") == str(
            observed["organization_id"] or ""
        )
        assert str(committed["source_sandbox_id"] or "") == str(observed["sandbox_id"])
        assert str(committed["attempt_state"]) == "committed"
        assert str(committed["ownership_state"]) == "committed"
        assert str(committed["source_status"]) == "active"
        assert str(committed["document_status"]) == "active"
        assert int(committed["is_searchable"] or 0) == 1
        assert str(committed["v2_status"]) == "active"
        assert str(committed["knowledge_status"]) == "current"

        receipt = observed["receipt"]
        assert receipt["contract"] == "import-activation-receipt-v1"
        assert receipt["client_id"] == client_id
        assert receipt["document_id"] == observed["document_id"]
        assert str(observed["root_event_id"] or "")
    finally:
        client.__exit__(None, None, None)


def test_late_authority_rejection_rolls_back_then_uses_existing_compensation(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    try:
        client_id = _create_client(client, "最终权威拒绝整体回滚")
        source = tmp_path / "late-authority-rejection.md"
        source.write_text(_SOURCE_TEXT, encoding="utf-8")
        original_authority = (
            prepared_document_activation.import_activation_authority
            .require_committed_import_activation
        )

        def reject_after_all_activation_writes(db, **kwargs):
            # First prove the would-be private receipt is internally valid;
            # then reject it to force rollback after every projection write.
            original_authority(db, **kwargs)
            raise RuntimeError("forced_late_authority_rejection")

        monkeypatch.setattr(
            prepared_document_activation.import_activation_authority,
            "require_committed_import_activation",
            reject_after_all_activation_writes,
        )
        queued = _import_one(client, client_id, source)
        db = client.app.state.app_state.db
        settled = _wait_for_import_terminal(db, str(queued["id"]), timeout_seconds=12.0)

        assert settled == {"status": "failed", "imported_count": 0, "skipped_count": 0}
        attempt = db.fetchone(
            """
            SELECT a.document_id, a.state AS attempt_state,
                   o.state AS ownership_state
              FROM import_activation_attempts a
              JOIN import_document_ownership o
                ON o.import_id=a.import_id AND o.document_id=a.document_id
             WHERE a.import_id=?
            """,
            (str(queued["id"]),),
        )
        assert attempt is not None
        assert str(attempt["attempt_state"]) == "compensated"
        assert str(attempt["ownership_state"]) == "compensated"
        document_id = str(attempt["document_id"])
        assert int(
            db.scalar(
                """
                SELECT COUNT(1) FROM source_registry
                 WHERE client_id=? AND status IN ('preparing','active')
                """,
                (client_id,),
            )
            or 0
        ) == 0
        assert int(
            db.scalar(
                """
                SELECT COUNT(1) FROM documents
                 WHERE id=? AND client_id=?
                   AND (lifecycle_status='active' OR is_searchable=1)
                """,
                (document_id, client_id),
            )
            or 0
        ) == 0
        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM document_activation_outbox WHERE document_id=?",
                (document_id,),
            )
            or 0
        ) == 0
    finally:
        client.__exit__(None, None, None)


def test_standard_import_rejects_staged_bytes_changed_after_parse(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    try:
        client_id = _create_client(client, "标准导入最终字节复验")
        source = tmp_path / "staged-byte-switch.md"
        source.write_text(_SOURCE_TEXT, encoding="utf-8")
        original = prepared_document_activation.finalize_prepared_document_activation_in_transaction

        def mutate_staged_bytes_before_final_gate(conn, **kwargs):
            staged_row = conn.execute(
                "SELECT path FROM documents WHERE id=? AND client_id=?",
                (kwargs["document_id"], kwargs["client_id"]),
            ).fetchone()
            assert staged_row is not None
            Path(str(staged_row["path"])).write_text(
                "# 被替换的暂存内容\n最终闸门必须拒绝。",
                encoding="utf-8",
            )
            return original(conn, **kwargs)

        monkeypatch.setattr(
            prepared_document_activation,
            "finalize_prepared_document_activation_in_transaction",
            mutate_staged_bytes_before_final_gate,
        )
        queued = _import_one(client, client_id, source)
        _assert_import_failed_without_new_active_authority(
            client.app.state.app_state.db,
            str(queued["id"]),
        )
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize("attack", ["wrong_chain", "skipped_version"])
def test_version_successor_requires_same_chain_and_exact_next_number(
    monkeypatch,
    tmp_path: Path,
    attack: str,
) -> None:
    client = _make_client(tmp_path)
    try:
        client_id = _create_client(client, f"版本链攻击-{attack}")
        source = tmp_path / f"version-{attack}.md"
        source.write_text("# 第一版\n这是第一版。", encoding="utf-8")
        first = _import_one(client, client_id, source)
        db = client.app.state.app_state.db
        assert _wait_for_import_terminal(db, str(first["id"]), timeout_seconds=12.0) == {
            "status": "completed",
            "imported_count": 1,
            "skipped_count": 0,
        }
        source.write_text("# 第二版\n这是内容变化后的第二版。", encoding="utf-8")
        original = prepared_document_activation.finalize_prepared_document_activation_in_transaction

        def corrupt_version_lineage(conn, **kwargs):
            if attack == "wrong_chain":
                kwargs["version_chain_id"] = "kd_foreign_chain"
            else:
                kwargs["expected_version_number"] = int(
                    kwargs["expected_version_number"]
                ) + 1
            return original(conn, **kwargs)

        monkeypatch.setattr(
            prepared_document_activation,
            "finalize_prepared_document_activation_in_transaction",
            corrupt_version_lineage,
        )
        second = _import_one(client, client_id, source)
        _assert_import_failed_without_new_active_authority(db, str(second["id"]))
        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM source_registry WHERE client_id=? AND status='active'",
                (client_id,),
            )
            or 0
        ) == 1
    finally:
        client.__exit__(None, None, None)


def test_predecessor_source_has_one_authoritative_identity_lane(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    try:
        client_id = _create_client(client, "前任来源单一身份")
        source = tmp_path / "single-predecessor-source.md"
        source.write_text("# 第一版\n原始内容。", encoding="utf-8")
        first = _import_one(client, client_id, source)
        db = client.app.state.app_state.db
        assert _wait_for_import_terminal(db, str(first["id"]), timeout_seconds=12.0)[
            "status"
        ] == "completed"
        source.write_text("# 第二版\n合法的新版本。", encoding="utf-8")
        original = prepared_document_activation.finalize_prepared_document_activation_in_transaction

        def fork_legacy_supersede_lane(conn, **kwargs):
            prepared = dict(kwargs["prepared"])
            assert str(prepared.get("predecessor_source_id") or "")
            prepared["supersede_predecessor_source_id"] = "src_attacker_selected"
            kwargs["prepared"] = prepared
            return original(conn, **kwargs)

        monkeypatch.setattr(
            prepared_document_activation,
            "finalize_prepared_document_activation_in_transaction",
            fork_legacy_supersede_lane,
        )
        second = _import_one(client, client_id, source)
        _assert_import_failed_without_new_active_authority(db, str(second["id"]))
        assert int(
            db.scalar(
                "SELECT COUNT(1) FROM source_registry WHERE client_id=? AND status='active'",
                (client_id,),
            )
            or 0
        ) == 1
    finally:
        client.__exit__(None, None, None)


def test_workspace_publication_failure_restores_staged_bytes_and_revokes_commit(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    try:
        client_id = _create_client(client, "正式文件发布失败补偿")
        source = tmp_path / "publication-failure.md"
        source.write_text(_SOURCE_TEXT, encoding="utf-8")
        observed_paths: dict[str, Path] = {}

        def move_raw_file_then_fail(_db, claim):
            staged = Path(str(claim.payload.get("stagedPath") or ""))
            final = Path(str(claim.payload.get("finalManagedPath") or ""))
            assert staged.exists()
            assert not final.exists()
            final.parent.mkdir(parents=True, exist_ok=True)
            staged.replace(final)
            observed_paths.update(staged=staged, final=final)
            raise RuntimeError("forced_failure_after_raw_file_move")

        monkeypatch.setattr(
            document_activation_publisher,
            "_publish_workspace_files",
            move_raw_file_then_fail,
        )
        queued = _import_one(client, client_id, source)
        db = client.app.state.app_state.db
        settled = _wait_for_import_terminal(db, str(queued["id"]), timeout_seconds=12.0)

        assert settled == {"status": "failed", "imported_count": 0, "skipped_count": 0}
        assert observed_paths["staged"].exists()
        assert observed_paths["staged"].read_text(encoding="utf-8") == _SOURCE_TEXT
        assert not observed_paths["final"].exists()
        state = db.fetchone(
            """
            SELECT a.state AS attempt_state, o.state AS ownership_state,
                   sr.status AS source_status,
                   d.lifecycle_status AS document_status, d.is_searchable,
                   vd.lifecycle_status AS v2_status, vd.is_searchable AS v2_searchable,
                   kd.lifecycle_status AS knowledge_status
              FROM import_activation_attempts a
              JOIN import_document_ownership o
                ON o.import_id=a.import_id AND o.document_id=a.document_id
              JOIN source_registry sr ON sr.source_id=a.source_registry_id
              JOIN documents d ON d.id=a.document_id AND d.client_id=a.client_id
              JOIN v2_documents vd ON vd.id=a.v2_document_id
              JOIN knowledge_documents kd ON kd.id=a.knowledge_document_id
             WHERE a.import_id=?
            """,
            (str(queued["id"]),),
        )
        assert state is not None
        assert str(state["attempt_state"]) == "compensated"
        assert str(state["ownership_state"]) == "compensated"
        assert str(state["source_status"]) == "revoked"
        assert (str(state["document_status"]), int(state["is_searchable"])) == (
            "revoked",
            0,
        )
        assert (str(state["v2_status"]), int(state["v2_searchable"])) == (
            "revoked",
            0,
        )
        assert str(state["knowledge_status"]) == "revoked"
        outbox_states = db.fetchall(
            "SELECT state FROM document_activation_outbox WHERE import_id=?",
            (str(queued["id"]),),
        )
        assert outbox_states
        assert {str(row["state"]) for row in outbox_states} == {"cancelled"}
        job = db.fetchone(
            "SELECT status FROM knowledge_jobs WHERE payload_json LIKE ? ORDER BY created_at DESC LIMIT 1",
            (f'%{str(queued["id"])}%',),
        )
        assert job is not None
        assert str(job["status"]) == "failed"
    finally:
        client.__exit__(None, None, None)
