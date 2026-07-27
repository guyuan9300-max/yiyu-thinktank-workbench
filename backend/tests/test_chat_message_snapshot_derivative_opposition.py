from __future__ import annotations

from pathlib import Path

from tests.test_versioned_answer_dependency_opposition import (
    _create_workspace_client,
    _make_client,
    _seed_v1_answer,
)


def test_revoke_restore_never_reauthorizes_old_answer_derivatives(
    tmp_path: Path,
) -> None:
    """An active v3 source cannot authorize a derivative of a v1 answer."""

    client = _make_client(tmp_path)
    client_id = _create_workspace_client(client)
    ids = _seed_v1_answer(client, client_id)
    db = client.app.state.app_state.db

    db.execute(
        """
        UPDATE source_registry
           SET status='revoked', lifecycle_version=lifecycle_version + 1,
               updated_at='2026-07-20T12:10:00Z'
         WHERE source_id=?
        """,
        (ids["source"],),
    )
    db.execute(
        """
        UPDATE source_registry
           SET status='active', lifecycle_version=lifecycle_version + 1,
               updated_at='2026-07-20T12:20:00Z'
         WHERE source_id=?
        """,
        (ids["source"],),
    )

    # The ordinary read is already safely redacted after the ABA transition.
    read_back = client.get(
        f"/api/v1/clients/{client_id}/workspace/chat/messages/"
        f"{ids['assistant_message']}"
    )
    assert read_back.status_code == 200, read_back.text
    assert read_back.json()["status"] == "failed"

    # Every derivative must consult the exact chat-message snapshot too.  A
    # current source check alone would incorrectly authorize the old v1 body.
    vectorized = client.post(
        f"/api/v1/clients/{client_id}/knowledge/vectorize-answer",
        json={"messageId": ids["assistant_message"]},
    )
    exported = client.post(
        f"/api/v1/clients/{client_id}/knowledge/export-answer",
        json={"messageId": ids["assistant_message"]},
    )

    assert vectorized.status_code == 409, vectorized.text
    assert exported.status_code == 409, exported.text


def test_revoke_restore_blocks_every_answer_action_without_business_writes(
    tmp_path: Path,
) -> None:
    """All answer actions must reject an ABA-invalid snapshot before writing."""

    client = _make_client(tmp_path)
    client_id = _create_workspace_client(client)
    ids = _seed_v1_answer(client, client_id)
    db = client.app.state.app_state.db

    db.execute(
        """
        UPDATE source_registry
           SET status='revoked', lifecycle_version=lifecycle_version + 1,
               updated_at='2026-07-20T12:10:00Z'
         WHERE source_id=?
        """,
        (ids["source"],),
    )
    db.execute(
        """
        UPDATE source_registry
           SET status='active', lifecycle_version=lifecycle_version + 1,
               updated_at='2026-07-20T12:20:00Z'
         WHERE source_id=?
        """,
        (ids["source"],),
    )

    guarded_tables = (
        "tasks",
        "judgment_versions",
        "data_center_proposal_drafts",
    )
    before_counts = {
        table: int(db.fetchone(f"SELECT COUNT(*) AS count FROM {table}")["count"])
        for table in guarded_tables
    }
    requests = (
        (
            f"/api/v1/workspace-answer-action-cards/{ids['assistant_message']}/create-proposal",
            None,
        ),
        (
            f"/api/v1/workspace-answer-action-cards/{ids['assistant_message']}/request-evidence",
            None,
        ),
        (
            f"/api/v1/workspace-answer-action-cards/{ids['assistant_message']}/create-task",
            None,
        ),
        (
            f"/api/v1/workspace-answer/{ids['assistant_message']}/promote-to-judgment",
            {},
        ),
    )

    for url, body in requests:
        blocked = client.post(url, json=body)
        assert blocked.status_code == 409, (url, blocked.text)
        assert blocked.json()["detail"]["code"] in {
            "source_lifecycle_changed",
            "source_evidence_invalidated",
        }

    after_counts = {
        table: int(db.fetchone(f"SELECT COUNT(*) AS count FROM {table}")["count"])
        for table in guarded_tables
    }
    assert after_counts == before_counts


def test_user_prompt_cannot_enter_answer_derivative_endpoints(
    tmp_path: Path,
) -> None:
    """A hidden/direct API call must not turn the user's prompt into an AI answer."""

    client = _make_client(tmp_path)
    client_id = _create_workspace_client(client)
    ids = _seed_v1_answer(client, client_id)
    db = client.app.state.app_state.db
    guarded_tables = (
        "knowledge_surrogates",
        "documents",
        "v2_documents",
        "document_materialization_receipts",
    )
    before_counts = {
        table: int(db.fetchone(f"SELECT COUNT(*) AS count FROM {table}")["count"])
        for table in guarded_tables
    }

    for endpoint in ("vectorize-answer", "export-answer"):
        blocked = client.post(
            f"/api/v1/clients/{client_id}/knowledge/{endpoint}",
            json={"messageId": ids["user_message"]},
        )
        assert blocked.status_code == 409, (endpoint, blocked.text)
        assert blocked.json()["detail"]["code"] == "workspace_answer_role_invalid"

    after_counts = {
        table: int(db.fetchone(f"SELECT COUNT(*) AS count FROM {table}")["count"])
        for table in guarded_tables
    }
    assert after_counts == before_counts
