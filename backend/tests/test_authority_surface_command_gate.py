from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest

from app.services.authority_surface_commands import (
    AuthorityActor,
    AuthorityCommandError,
    AuthorityScope,
    reject_glossary_attribute,
    verify_glossary_attribute,
)
from tests.test_authority_surfaces_independent_opposition import (
    _client_record,
    _make_client,
    _seed_contradiction,
    _seed_fact,
    _seed_glossary_attribute,
    _seed_task,
    _workspace,
)
from tests.verified_workspace import bind_verified_organization_identity


def test_glossary_adoption_uses_workspace_actor_and_returns_revision(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        _, attribute_id = _seed_glossary_attribute(client, client_id)
        task_id = _seed_task(client, client_id)

        listed = client.get(
            f"/api/v1/clients/{client_id}/glossary-attributes?status=pending"
        )
        assert listed.status_code == 200
        revision = listed.json()["attributes"][0]["revision"]

        adopted = client.post(
            f"/api/v1/clients/{client_id}/glossary-attributes/{attribute_id}/verify",
            json={"verifiedBy": "forged-admin", "revision": revision},
        )

        assert adopted.status_code == 200, adopted.text
        assert adopted.json()["revision"].startswith("rev-")
        row = client.app.state.app_state.db.fetchone(
            "SELECT verification_status, verified_by FROM glossary_attributes WHERE id=?",
            (attribute_id,),
        )
        assert (str(row["verification_status"]), str(row["verified_by"])) == (
            "verified",
            "user_a",
        )
        task = client.app.state.app_state.db.fetchone(
            "SELECT progress_status FROM tasks WHERE id=? AND client_id=?",
            (task_id, client_id),
        )
        assert str(task["progress_status"]) == "done"


def test_glossary_cross_client_term_rejection_has_zero_partial_write(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_a = _client_record(client, "客户 A")
        client_b = _client_record(client, "客户 B")
        original_term, attribute_id = _seed_glossary_attribute(client, client_a)
        foreign_term, _ = _seed_glossary_attribute(client, client_b)

        response = client.post(
            f"/api/v1/clients/{client_a}/glossary-attributes/{attribute_id}/verify",
            json={"termId": foreign_term, "valueText": "不应落库"},
        )

        assert response.status_code == 409
        row = client.app.state.app_state.db.fetchone(
            "SELECT term_id, value_text, verification_status, verified_by "
            "FROM glossary_attributes WHERE id=?",
            (attribute_id,),
        )
        assert str(row["term_id"]) == original_term
        assert str(row["value_text"]) == "年度培训计划已完成"
        assert str(row["verification_status"]) == "pending"
        assert row["verified_by"] is None


def test_glossary_readonly_actor_has_no_adjudication_capability(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        sandbox_id, organization_id = _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        _, attribute_id = _seed_glossary_attribute(client, client_id)

        with pytest.raises(AuthorityCommandError) as captured:
            verify_glossary_attribute(
                client.app.state.app_state.db,
                scope=AuthorityScope(sandbox_id, organization_id),
                actor=AuthorityActor("viewer_a", "viewer", True, True),
                client_id=client_id,
                attribute_id=attribute_id,
                changes={"valueText": "只读身份不应写入"},
                now="2026-07-20T00:00:00Z",
            )

        assert captured.value.status_code == 403
        row = client.app.state.app_state.db.fetchone(
            "SELECT value_text, verification_status, verified_by "
            "FROM glossary_attributes WHERE id=?",
            (attribute_id,),
        )
        assert str(row["value_text"]) == "年度培训计划已完成"
        assert str(row["verification_status"]) == "pending"
        assert row["verified_by"] is None


def test_glossary_rejection_uses_workspace_actor_and_revision(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        _, attribute_id = _seed_glossary_attribute(client, client_id)
        listed = client.get(
            f"/api/v1/clients/{client_id}/glossary-attributes?status=pending"
        )
        revision = listed.json()["attributes"][0]["revision"]

        rejected = client.post(
            f"/api/v1/clients/{client_id}/glossary-attributes/{attribute_id}/reject",
            json={
                "verifiedBy": "forged-admin",
                "note": "证据不成立",
                "revision": revision,
            },
        )

        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["revision"].startswith("rev-")
        row = client.app.state.app_state.db.fetchone(
            "SELECT verification_status, rejection_note, verified_by "
            "FROM glossary_attributes WHERE id=?",
            (attribute_id,),
        )
        assert (
            str(row["verification_status"]),
            str(row["rejection_note"]),
            str(row["verified_by"]),
        ) == ("rejected", "证据不成立", "user_a")


def test_glossary_reject_cross_client_and_replay_have_zero_partial_write(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_a = _client_record(client, "客户 A")
        client_b = _client_record(client, "客户 B")
        _, attribute_id = _seed_glossary_attribute(client, client_a)

        foreign = client.post(
            f"/api/v1/clients/{client_b}/glossary-attributes/{attribute_id}/reject",
            json={"note": "越权驳回"},
        )
        first = client.post(
            f"/api/v1/clients/{client_a}/glossary-attributes/{attribute_id}/reject",
            json={"note": "首次裁决"},
        )
        replay = client.post(
            f"/api/v1/clients/{client_a}/glossary-attributes/{attribute_id}/reject",
            json={"note": "覆盖裁决"},
        )

        assert foreign.status_code == 404
        assert first.status_code == 200
        assert replay.status_code == 409
        row = client.app.state.app_state.db.fetchone(
            "SELECT verification_status, rejection_note, verified_by "
            "FROM glossary_attributes WHERE id=?",
            (attribute_id,),
        )
        assert (
            str(row["verification_status"]),
            str(row["rejection_note"]),
            str(row["verified_by"]),
        ) == ("rejected", "首次裁决", "user_a")


def test_glossary_reject_readonly_actor_cannot_write(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        sandbox_id, organization_id = _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        _, attribute_id = _seed_glossary_attribute(client, client_id)

        with pytest.raises(AuthorityCommandError) as captured:
            reject_glossary_attribute(
                client.app.state.app_state.db,
                scope=AuthorityScope(sandbox_id, organization_id),
                actor=AuthorityActor("viewer_a", "viewer", True, True),
                client_id=client_id,
                attribute_id=attribute_id,
                note="不应落库",
                now="2026-07-20T00:00:00Z",
            )

        assert captured.value.status_code == 403
        row = client.app.state.app_state.db.fetchone(
            "SELECT verification_status, rejection_note, verified_by "
            "FROM glossary_attributes WHERE id=?",
            (attribute_id,),
        )
        assert str(row["verification_status"]) == "pending"
        assert str(row["rejection_note"]) == ""
        assert row["verified_by"] is None


def test_glossary_bulk_mutation_endpoints_require_adjudication_capability(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "data") as client:
        sandbox_id, organization_id = _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        _, attribute_id = _seed_glossary_attribute(client, client_id)
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id=organization_id,
            organization_name="a",
            cloud_instance_id="cloud_a",
            user_id="viewer_a",
            full_name="只读用户",
            access_token="token_viewer_a",
            primary_role="viewer",
            online=False,
        )

        extracted = client.post(
            f"/api/v1/clients/{client_id}/glossary-attributes/extract"
        )
        auto_verified = client.post(
            f"/api/v1/clients/{client_id}/glossary-attributes/auto-verify"
        )

        assert extracted.status_code in {401, 403}
        assert auto_verified.status_code in {401, 403}
        row = client.app.state.app_state.db.fetchone(
            "SELECT verification_status FROM glossary_attributes WHERE id=?",
            (attribute_id,),
        )
        assert str(row["verification_status"]) == "pending"


def test_glossary_competing_verify_and_reject_keep_one_terminal_state(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        _, attribute_id = _seed_glossary_attribute(client, client_id)
        listed = client.get(
            f"/api/v1/clients/{client_id}/glossary-attributes?status=pending"
        )
        revision = listed.json()["attributes"][0]["revision"]

        def _verify():
            return client.post(
                f"/api/v1/clients/{client_id}/glossary-attributes/{attribute_id}/verify",
                json={"revision": revision, "valueText": "并发采纳值"},
            )

        def _reject():
            return client.post(
                f"/api/v1/clients/{client_id}/glossary-attributes/{attribute_id}/reject",
                json={"revision": revision, "note": "并发驳回"},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = [future.result() for future in (pool.submit(_verify), pool.submit(_reject))]

        assert sorted(response.status_code for response in responses) == [200, 409]
        row = client.app.state.app_state.db.fetchone(
            "SELECT verification_status, value_text, rejection_note, verified_by "
            "FROM glossary_attributes WHERE id=?",
            (attribute_id,),
        )
        terminal = str(row["verification_status"])
        assert terminal in {"verified", "rejected"}
        if terminal == "verified":
            assert str(row["value_text"]) == "并发采纳值"
            assert str(row["rejection_note"]) == ""
        else:
            assert str(row["value_text"]) == "年度培训计划已完成"
            assert str(row["rejection_note"]) == "并发驳回"
        assert str(row["verified_by"]) == "user_a"


def test_contradiction_review_uses_terminal_state_and_workspace_actor(tmp_path: Path) -> None:
    with _make_client(tmp_path / "data") as client:
        _workspace(client, "a", user_id="user_a")
        client_id = _client_record(client, "客户 A")
        fact_a, fact_b = (f"fact_{uuid4().hex}" for _ in range(2))
        _seed_fact(client, client_id, fact_a, "100 万")
        _seed_fact(client, client_id, fact_b, "200 万")
        contradiction_id = _seed_contradiction(client, client_id, fact_a, fact_b)

        first = client.post(
            f"/api/v1/contradictions/{contradiction_id}/review",
            json={"reviewStatus": "resolved", "acceptedFactId": fact_a},
        )
        second = client.post(
            f"/api/v1/contradictions/{contradiction_id}/review",
            json={"reviewStatus": "resolved", "acceptedFactId": fact_b},
        )

        assert first.status_code == 200
        assert second.status_code == 409
        row = client.app.state.app_state.db.fetchone(
            "SELECT review_status, reviewed_by FROM fact_contradictions WHERE id=?",
            (contradiction_id,),
        )
        assert (str(row["review_status"]), str(row["reviewed_by"])) == (
            "resolved",
            "user_a",
        )
