from __future__ import annotations

from dataclasses import asdict

import pytest

from app.services.task_participation_policy import (
    TaskParticipant,
    project_task_participation,
)


def participant(
    user_id: str,
    status: str,
    *,
    owner: bool = False,
) -> TaskParticipant:
    return TaskParticipant(user_id=user_id, inbox_status=status, is_owner=owner)


@pytest.mark.parametrize(
    ("case", "actor_ids", "creator_id", "owner_id", "task_status", "participants", "expected"),
    [
        (
            "initiator waits for owner and collaborator",
            {"alice"},
            "alice",
            "bob",
            "todo",
            [participant("bob", "pending", owner=True), participant("carol", "pending")],
            {
                "roles": ("initiator",),
                "assignment_state": None,
                "surfaces": {
                    "inbox_inbound": False,
                    "inbox_outbound": True,
                    "delegation_history": True,
                    "task_list": False,
                    "calendar": False,
                },
            },
        ),
        (
            "initiator disappears from inbox after everyone accepts",
            {"alice"},
            "alice",
            "bob",
            "todo",
            [participant("bob", "accepted", owner=True), participant("carol", "accepted")],
            {
                "roles": ("initiator",),
                "assignment_state": None,
                "surfaces": {
                    "inbox_inbound": False,
                    "inbox_outbound": False,
                    "delegation_history": True,
                    "task_list": False,
                    "calendar": False,
                },
            },
        ),
        (
            "initiator sees returned assignment as outbound action",
            {"alice"},
            "alice",
            "bob",
            "todo",
            [participant("bob", "accepted", owner=True), participant("carol", "returned")],
            {
                "roles": ("initiator",),
                "assignment_state": None,
                "surfaces": {
                    "inbox_inbound": False,
                    "inbox_outbound": True,
                    "delegation_history": True,
                    "task_list": False,
                    "calendar": False,
                },
            },
        ),
        (
            "pending owner only receives inbox item",
            {"bob"},
            "alice",
            "bob",
            "todo",
            [participant("bob", "pending", owner=True)],
            {
                "roles": ("owner",),
                "assignment_state": "pending",
                "surfaces": {
                    "inbox_inbound": True,
                    "inbox_outbound": False,
                    "delegation_history": False,
                    "task_list": False,
                    "calendar": False,
                },
            },
        ),
        (
            "accepted collaborator executes from task list and calendar",
            {"carol"},
            "alice",
            "bob",
            "doing",
            [participant("bob", "accepted", owner=True), participant("carol", "accepted")],
            {
                "roles": ("collaborator",),
                "assignment_state": "accepted",
                "surfaces": {
                    "inbox_inbound": False,
                    "inbox_outbound": False,
                    "delegation_history": False,
                    "task_list": True,
                    "calendar": True,
                },
            },
        ),
        (
            "self-created self-owned task is executable immediately",
            {"alice"},
            "alice",
            "alice",
            "todo",
            [],
            {
                "roles": ("initiator", "owner", "self_owner"),
                "assignment_state": "accepted",
                "surfaces": {
                    "inbox_inbound": False,
                    "inbox_outbound": False,
                    "delegation_history": True,
                    "task_list": True,
                    "calendar": True,
                },
            },
        ),
        (
            "returned collaborator has history but no actionable surface",
            {"carol"},
            "alice",
            "bob",
            "todo",
            [participant("bob", "accepted", owner=True), participant("carol", "returned")],
            {
                "roles": ("collaborator",),
                "assignment_state": "returned",
                "surfaces": {
                    "inbox_inbound": False,
                    "inbox_outbound": False,
                    "delegation_history": True,
                    "task_list": False,
                    "calendar": False,
                },
            },
        ),
        (
            "unrelated actor gets no projection",
            {"mallory"},
            "alice",
            "bob",
            "todo",
            [participant("bob", "accepted", owner=True)],
            {
                "roles": (),
                "assignment_state": None,
                "surfaces": {
                    "inbox_inbound": False,
                    "inbox_outbound": False,
                    "delegation_history": False,
                    "task_list": False,
                    "calendar": False,
                },
            },
        ),
        (
            "legacy owner without invitation is not auto-accepted",
            {"bob"},
            "alice",
            "bob",
            "todo",
            [],
            {
                "roles": ("owner",),
                "assignment_state": "legacy_unconfirmed",
                "surfaces": {
                    "inbox_inbound": True,
                    "inbox_outbound": False,
                    "delegation_history": False,
                    "task_list": False,
                    "calendar": False,
                },
            },
        ),
        (
            "cancelled task stays only in related history",
            {"bob"},
            "alice",
            "bob",
            "rejected",
            [participant("bob", "accepted", owner=True)],
            {
                "roles": ("owner",),
                "assignment_state": "accepted",
                "surfaces": {
                    "inbox_inbound": False,
                    "inbox_outbound": False,
                    "delegation_history": True,
                    "task_list": False,
                    "calendar": False,
                },
            },
        ),
    ],
)
def test_task_participation_truth_table(
    case: str,
    actor_ids: set[str],
    creator_id: str,
    owner_id: str,
    task_status: str,
    participants: list[TaskParticipant],
    expected: dict[str, object],
) -> None:
    projection = project_task_participation(
        actor_ids=actor_ids,
        creator_id=creator_id,
        owner_id=owner_id,
        task_status=task_status,
        participants=participants,
    )

    assert projection.roles == expected["roles"], case
    assert projection.assignment_state == expected["assignment_state"], case
    assert asdict(projection.surfaces) == expected["surfaces"], case


def test_accepted_executor_wins_over_pending_alias_and_initiator_outbound() -> None:
    projection = project_task_participation(
        actor_ids={"cloud-alice", "local-alice"},
        creator_id="cloud-alice",
        owner_id="bob",
        task_status="doing",
        participants=[
            participant("cloud-alice", "pending"),
            participant("local-alice", "accepted"),
            participant("bob", "pending", owner=True),
        ],
    )

    assert projection.roles == ("initiator", "collaborator")
    assert projection.assignment_state == "accepted"
    assert projection.surfaces.task_list is True
    assert projection.surfaces.calendar is True
    assert projection.surfaces.inbox_inbound is False
    assert projection.surfaces.inbox_outbound is False
    assert projection.surfaces.delegation_history is True


def test_old_owner_removed_from_participants_is_unrelated_after_reassignment() -> None:
    projection = project_task_participation(
        actor_ids={"old-owner"},
        creator_id="alice",
        owner_id="new-owner",
        task_status="todo",
        participants=[participant("new-owner", "pending", owner=True)],
    )

    assert projection.is_related is False
    assert projection.roles == ()
    assert projection.capabilities == ()


@pytest.mark.parametrize(
    ("relation", "actor_ids", "creator_id", "owner_id", "participants", "capabilities"),
    [
        (
            "initiator",
            {"alice"},
            "alice",
            "bob",
            [participant("bob", "pending", owner=True)],
            ("readDetail", "edit", "reassign", "cancel", "delete"),
        ),
        (
            "pending collaborator",
            {"carol"},
            "alice",
            "bob",
            [participant("bob", "accepted", owner=True), participant("carol", "pending")],
            ("readDetail", "accept", "return"),
        ),
        (
            "accepted collaborator",
            {"carol"},
            "alice",
            "bob",
            [participant("bob", "accepted", owner=True), participant("carol", "accepted")],
            ("readDetail", "updateProgress", "uploadArtifact"),
        ),
        (
            "self owner",
            {"alice"},
            "alice",
            "alice",
            [],
            (
                "readDetail",
                "edit",
                "reassign",
                "updateProgress",
                "uploadArtifact",
                "cancel",
                "delete",
            ),
        ),
    ],
)
def test_capability_matrix(
    relation: str,
    actor_ids: set[str],
    creator_id: str,
    owner_id: str,
    participants: list[TaskParticipant],
    capabilities: tuple[str, ...],
) -> None:
    projection = project_task_participation(
        actor_ids=actor_ids,
        creator_id=creator_id,
        owner_id=owner_id,
        task_status="todo",
        participants=participants,
    )

    assert projection.capabilities == capabilities, relation


def test_terminal_task_removes_mutating_capabilities() -> None:
    projection = project_task_participation(
        actor_ids={"alice"},
        creator_id="alice",
        owner_id="bob",
        task_status="rejected",
        participants=[participant("bob", "accepted", owner=True)],
    )

    assert projection.capabilities == ("readDetail", "delete")
