from __future__ import annotations

import pytest

from app.services.sandbox_registry import build_cloud_offline_local_access_marker
from app.services.task_participation_policy import resolve_task_actor_ids
from app.services.workspace_context import WorkspaceContext


def approved_user(user_id: str = "cloud-user", organization_id: str = "org-a") -> dict[str, str]:
    return {
        "id": user_id,
        "organizationId": organization_id,
        "fullName": "同名用户不会参与身份推断",
        "email": "same-name@example.test",
        "accountStatus": "approved",
        "membershipStatus": "approved",
    }


def organization_context(**overrides: object) -> WorkspaceContext:
    values: dict[str, object] = {
        "sandbox_id": "sandbox-a",
        "kind": "organization",
        "organization_id": "org-a",
        "cloud_instance_id": "cloud-a",
        "cloud_api_url": "https://cloud-a.example.test",
        "identity_state": "verified",
        "access_token": "access-a",
        "session_user": approved_user(),
        "session_snapshot": approved_user(),
    }
    values.update(overrides)
    return WorkspaceContext(**values)


def offline_marker(
    *,
    sandbox_id: str = "sandbox-a",
    organization_id: str = "org-a",
    user_id: str = "cloud-user",
) -> str:
    return build_cloud_offline_local_access_marker(
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        cloud_instance_id="cloud-a",
        cloud_api_url="https://cloud-a.example.test",
        user_id=user_id,
    )


def test_local_draft_uses_only_current_operator_id() -> None:
    resolution = resolve_task_actor_ids(
        WorkspaceContext(sandbox_id="local", kind="local"),
        current_operator_id="operator-a",
        bound_cloud_user_id="must-not-expand-local-actor-set",
    )

    assert resolution.actor_ids == frozenset({"operator-a"})
    assert resolution.source == "local_operator"
    assert resolution.error == ""


def test_verified_online_workspace_uses_only_credential_bound_cloud_subject() -> None:
    resolution = resolve_task_actor_ids(
        organization_context(),
        current_operator_id="operator-with-same-name",
        bound_cloud_user_id="cloud-user",
        bound_cloud_organization_id="org-a",
    )

    assert resolution.actor_ids == frozenset({"cloud-user"})
    assert resolution.source == "cloud_session"


@pytest.mark.parametrize(
    ("case", "context"),
    [
        ("unverified workspace", organization_context(identity_state="unverified")),
        ("session missing", organization_context(session_user=None)),
        ("wrong organization", organization_context(session_user=approved_user(organization_id="org-b"))),
        ("account disabled", organization_context(session_user={**approved_user(), "accountStatus": "disabled"})),
        ("membership pending", organization_context(session_user={**approved_user(), "membershipStatus": "pending"})),
    ],
)
def test_online_identity_failures_never_fall_back_to_operator_or_snapshot(
    case: str,
    context: WorkspaceContext,
) -> None:
    resolution = resolve_task_actor_ids(
        context,
        current_operator_id="operator-a",
        offline_access_marker=offline_marker(),
    )

    assert resolution.actor_ids == frozenset(), case
    assert resolution.source == "none", case
    assert resolution.error, case


def test_verified_offline_snapshot_requires_exact_workspace_marker() -> None:
    context = organization_context(access_token="", refresh_token="", session_user=None)

    resolution = resolve_task_actor_ids(
        context,
        current_operator_id="operator-a",
        offline_access_marker=offline_marker(),
    )

    assert resolution.actor_ids == frozenset({"cloud-user"})
    assert resolution.source == "verified_offline_snapshot"


@pytest.mark.parametrize(
    ("case", "context", "marker"),
    [
        (
            "offline permission revoked",
            organization_context(access_token="", refresh_token="", session_user=None),
            "",
        ),
        (
            "marker belongs to prior workspace",
            organization_context(access_token="", refresh_token="", session_user=None),
            offline_marker(sandbox_id="sandbox-b"),
        ),
        (
            "snapshot missing",
            organization_context(access_token="", refresh_token="", session_user=None, session_snapshot=None),
            offline_marker(),
        ),
        (
            "snapshot belongs to another organization",
            organization_context(
                access_token="",
                refresh_token="",
                session_user=None,
                session_snapshot=approved_user(organization_id="org-b"),
            ),
            offline_marker(),
        ),
    ],
)
def test_offline_identity_failures_are_closed(
    case: str,
    context: WorkspaceContext,
    marker: str,
) -> None:
    resolution = resolve_task_actor_ids(
        context,
        current_operator_id="operator-a",
        offline_access_marker=marker,
    )

    assert resolution.actor_ids == frozenset(), case
    assert resolution.error, case


def test_conflicting_local_cloud_binding_is_diagnostic_not_an_alias() -> None:
    resolution = resolve_task_actor_ids(
        organization_context(),
        bound_cloud_user_id="different-cloud-user",
        bound_cloud_organization_id="org-a",
    )

    assert resolution.actor_ids == frozenset()
    assert resolution.source == "none"
    assert "binding" in resolution.error


def test_matching_local_cloud_binding_does_not_expand_actor_ids() -> None:
    resolution = resolve_task_actor_ids(
        organization_context(),
        bound_cloud_user_id="cloud-user",
        bound_cloud_organization_id="org-a",
    )

    assert resolution.actor_ids == frozenset({"cloud-user"})
