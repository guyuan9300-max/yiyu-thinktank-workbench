from __future__ import annotations

import json

import pytest

from app.services.event_line_access import (
    EventLineAccessPolicy,
    event_line_is_shared_memory_eligible,
    normalize_event_line_visibility,
)


def _row(
    *,
    visibility: object = "project_public",
    owner_id: str = "owner",
    participant_ids: object = ("participant",),
    sandbox_id: str = "sandbox-a",
    organization_id: str = "org-a",
    department_id: str = "department-a",
) -> dict[str, object]:
    return {
        "sandbox_id": sandbox_id,
        "organization_id": organization_id,
        "primary_department_id": department_id,
        "visibility_scope": visibility,
        "owner_id": owner_id,
        "participant_ids_json": (
            json.dumps(list(participant_ids))
            if isinstance(participant_ids, (list, tuple, set, frozenset))
            else participant_ids
        ),
    }


def _policy(
    actor_id: str | None,
    *,
    is_admin: bool = False,
    is_department_lead: bool = False,
    department_ids: tuple[str, ...] = (),
    sandbox_id: str = "sandbox-a",
    organization_id: str = "org-a",
) -> EventLineAccessPolicy:
    return EventLineAccessPolicy(
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        actor_ids=frozenset({actor_id} if actor_id else set()),
        is_admin=is_admin,
        is_department_lead=is_department_lead,
        department_ids=frozenset(department_ids),
    )


@pytest.mark.parametrize("legacy_value", ["private", "self", "personal", " SELF "])
def test_private_legacy_visibility_is_normalized_without_becoming_public(legacy_value: str) -> None:
    assert normalize_event_line_visibility(legacy_value) == "private"
    assert _policy("owner").can_read(_row(visibility=legacy_value)) is True
    assert _policy("participant").can_read(_row(visibility=legacy_value)) is True
    assert _policy("stranger").can_read(_row(visibility=legacy_value)) is False
    assert event_line_is_shared_memory_eligible(_row(visibility=legacy_value)) is False


@pytest.mark.parametrize("unknown_value", [None, "", " ", "organization_public", "everyone"])
def test_unknown_or_blank_visibility_fails_closed(unknown_value: object) -> None:
    row = _row(visibility=unknown_value)
    assert normalize_event_line_visibility(unknown_value) is None
    assert _policy("owner").can_read(row) is False
    assert _policy("owner", is_admin=True).can_read(row) is False
    assert event_line_is_shared_memory_eligible(row) is False


def test_public_viewer_may_read_but_may_not_write_or_manage() -> None:
    row = _row()
    policy = _policy("stranger")
    assert policy.can_read(row) is True
    assert policy.can_contribute(row) is False
    assert policy.can_edit(row) is False
    assert policy.can_manage(row) is False
    assert policy.can_purge(row) is False


def test_owner_participant_manager_and_admin_have_distinct_capabilities() -> None:
    row = _row()

    owner = _policy("owner")
    assert (owner.can_read(row), owner.can_contribute(row), owner.can_edit(row), owner.can_manage(row), owner.can_purge(row)) == (
        True,
        True,
        True,
        True,
        False,
    )

    participant = _policy("participant")
    assert (
        participant.can_read(row),
        participant.can_contribute(row),
        participant.can_edit(row),
        participant.can_manage(row),
        participant.can_purge(row),
    ) == (True, True, True, False, False)

    manager = _policy(
        "manager",
        is_department_lead=True,
        department_ids=("department-a",),
    )
    assert (manager.can_read(row), manager.can_edit(row), manager.can_manage(row), manager.can_purge(row)) == (
        True,
        True,
        True,
        False,
    )

    admin = _policy("admin", is_admin=True)
    assert (admin.can_read(row), admin.can_edit(row), admin.can_manage(row), admin.can_purge(row)) == (
        True,
        True,
        True,
        True,
    )


def test_private_manager_access_stays_fail_closed_until_product_contract_is_frozen() -> None:
    private_row = _row(visibility="private")
    manager = _policy(
        "manager",
        is_department_lead=True,
        department_ids=("department-a",),
    )
    assert manager.can_read(private_row) is False
    assert manager.can_manage(private_row) is False


@pytest.mark.parametrize(
    ("policy", "row"),
    [
        (_policy(None), _row()),
        (_policy("owner", sandbox_id="sandbox-b"), _row()),
        (_policy("owner", organization_id="org-b"), _row()),
        (_policy("admin", is_admin=True, organization_id="org-b"), _row()),
    ],
)
def test_unverified_cross_sandbox_and_cross_organization_access_is_rejected(
    policy: EventLineAccessPolicy,
    row: dict[str, object],
) -> None:
    assert policy.can_read(row) is False
    assert policy.can_contribute(row) is False
    assert policy.can_edit(row) is False
    assert policy.can_manage(row) is False
    assert policy.can_purge(row) is False


@pytest.mark.parametrize("malformed", ["not-json", "{}", "null", 42])
def test_malformed_participants_never_grant_access(malformed: object) -> None:
    row = _row(visibility="private", owner_id="other", participant_ids=malformed)
    assert _policy("participant").can_read(row) is False


def test_only_explicit_public_rows_are_shared_memory_eligible() -> None:
    assert event_line_is_shared_memory_eligible(_row(visibility=" PROJECT_PUBLIC ")) is True
    assert event_line_is_shared_memory_eligible(_row(visibility="private")) is False
