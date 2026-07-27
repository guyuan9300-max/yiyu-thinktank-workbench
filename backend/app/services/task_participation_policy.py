from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Literal, Sequence

from app.services.sandbox_registry import cloud_offline_local_access_matches
from app.services.workspace_context import WorkspaceContext


TaskViewerRole = Literal["initiator", "owner", "collaborator", "self_owner"]
TaskViewerAssignmentState = Literal[
    "pending",
    "accepted",
    "returned",
    "legacy_unconfirmed",
]
TaskViewerCapability = Literal[
    "readDetail",
    "accept",
    "return",
    "edit",
    "reassign",
    "updateProgress",
    "uploadArtifact",
    "cancel",
    "delete",
]

_ROLE_ORDER: tuple[TaskViewerRole, ...] = (
    "initiator",
    "owner",
    "collaborator",
    "self_owner",
)
_CAPABILITY_ORDER: tuple[TaskViewerCapability, ...] = (
    "readDetail",
    "accept",
    "return",
    "edit",
    "reassign",
    "updateProgress",
    "uploadArtifact",
    "cancel",
    "delete",
)
_TERMINAL_TASK_STATUSES = frozenset(
    {"rejected", "cancelled", "canceled", "terminated"}
)


@dataclass(frozen=True)
class TaskParticipant:
    user_id: str
    inbox_status: str
    is_owner: bool = False


@dataclass(frozen=True)
class TaskViewerSurfaces:
    inbox_inbound: bool = False
    inbox_outbound: bool = False
    delegation_history: bool = False
    task_list: bool = False
    calendar: bool = False


@dataclass(frozen=True)
class TaskParticipationProjection:
    roles: tuple[TaskViewerRole, ...]
    assignment_state: TaskViewerAssignmentState | None
    surfaces: TaskViewerSurfaces
    capabilities: tuple[TaskViewerCapability, ...]

    @property
    def is_related(self) -> bool:
        return bool(self.roles)


@dataclass(frozen=True)
class TaskActorResolution:
    actor_ids: frozenset[str]
    source: Literal[
        "local_operator",
        "cloud_session",
        "verified_offline_snapshot",
        "none",
    ] = "none"
    error: str = ""


@dataclass(frozen=True)
class TaskAssignmentResolution:
    """Server-authoritative owner/collaborator assignment for a task write."""

    owner_id: str = ""
    collaborator_ids: tuple[str, ...] = ()
    normalized_legacy_placeholder: bool = False
    error: str = ""


_LEGACY_LOCAL_DRAFT_USER_IDS = frozenset({"local-draft-user"})


def _normalized_actor_ids(actor_ids: Iterable[str]) -> frozenset[str]:
    return frozenset(str(actor_id or "").strip() for actor_id in actor_ids if str(actor_id or "").strip())


def _participant_status(participant: TaskParticipant) -> str:
    status = str(participant.inbox_status or "").strip().lower()
    return status if status in {"pending", "accepted", "returned"} else "pending"


def _ordered_capabilities(capabilities: set[TaskViewerCapability]) -> tuple[TaskViewerCapability, ...]:
    return tuple(capability for capability in _CAPABILITY_ORDER if capability in capabilities)


def _approved_cloud_subject(
    raw_user: dict[str, Any] | None,
    *,
    organization_id: str,
) -> tuple[str, str]:
    user = raw_user if isinstance(raw_user, dict) else {}
    user_id = str(user.get("id") or "").strip()
    subject_organization_id = str(user.get("organizationId") or "").strip()
    if not user_id:
        return "", "cloud subject is missing"
    if not organization_id or subject_organization_id != organization_id:
        return "", "cloud subject organization mismatch"
    if str(user.get("accountStatus") or "").strip().lower() != "approved":
        return "", "cloud subject account is not approved"
    if str(user.get("membershipStatus") or "").strip().lower() != "approved":
        return "", "cloud subject membership is not approved"
    return user_id, ""


def _cloud_binding_error(
    *,
    user_id: str,
    organization_id: str,
    bound_cloud_user_id: str,
    bound_cloud_organization_id: str,
) -> str:
    bound_user = str(bound_cloud_user_id or "").strip()
    bound_organization = str(bound_cloud_organization_id or "").strip()
    if bound_user and bound_user != user_id:
        return "local cloud binding conflicts with the verified cloud subject"
    if bound_organization and bound_organization != organization_id:
        return "local cloud binding conflicts with the verified organization"
    return ""


def resolve_task_actor_ids(
    workspace_context: WorkspaceContext,
    *,
    current_operator_id: str = "",
    offline_access_marker: str = "",
    bound_cloud_user_id: str = "",
    bound_cloud_organization_id: str = "",
) -> TaskActorResolution:
    """Resolve task actors without guessing from display names or global identities."""

    if workspace_context.kind == "local":
        operator_id = str(current_operator_id or "").strip()
        if not operator_id:
            return TaskActorResolution(frozenset(), error="local operator is missing")
        return TaskActorResolution(frozenset({operator_id}), source="local_operator")

    if workspace_context.kind != "organization":
        return TaskActorResolution(frozenset(), error="workspace is not an active organization")
    if workspace_context.identity_state != "verified":
        return TaskActorResolution(frozenset(), error="workspace identity is not verified")

    organization_id = str(workspace_context.organization_id or "").strip()
    has_live_credentials = bool(
        str(workspace_context.access_token or "").strip()
        or str(workspace_context.refresh_token or "").strip()
    )
    if has_live_credentials:
        user_id, error = _approved_cloud_subject(
            workspace_context.session_user,
            organization_id=organization_id,
        )
        source: Literal["cloud_session", "verified_offline_snapshot"] = "cloud_session"
    else:
        user_id, error = _approved_cloud_subject(
            workspace_context.session_snapshot,
            organization_id=organization_id,
        )
        source = "verified_offline_snapshot"
        if not error and not cloud_offline_local_access_matches(
            offline_access_marker,
            sandbox_id=workspace_context.sandbox_id,
            organization_id=organization_id,
            cloud_instance_id=workspace_context.cloud_instance_id,
            cloud_api_url=workspace_context.cloud_api_url,
            user_id=user_id,
        ):
            error = "offline workspace authorization is missing or does not match"

    if error:
        return TaskActorResolution(frozenset(), error=error)
    binding_error = _cloud_binding_error(
        user_id=user_id,
        organization_id=organization_id,
        bound_cloud_user_id=bound_cloud_user_id,
        bound_cloud_organization_id=bound_cloud_organization_id,
    )
    if binding_error:
        return TaskActorResolution(frozenset(), error=binding_error)
    return TaskActorResolution(frozenset({user_id}), source=source)


def resolve_task_assignment(
    workspace_context: WorkspaceContext,
    *,
    actor_ids: Iterable[str],
    requested_owner_id: str | None,
    requested_collaborator_ids: Iterable[str],
    scope_mode: str,
) -> TaskAssignmentResolution:
    """Resolve write identities without allowing UI placeholders to become people.

    A local draft has one authoritative actor: the current local operator.  Older
    renderers may still send ``local-draft-user``; during the compatibility window
    it is normalized to that actor.  Any other cross-person assignment in an
    unconnected local workspace is rejected because no organization membership
    exists to prove that person is assignable.
    """

    normalized_actors = _normalized_actor_ids(actor_ids)
    if not normalized_actors:
        return TaskAssignmentResolution(error="task actor is missing")
    authoritative_actor = sorted(normalized_actors)[0]
    owner_id = str(requested_owner_id or "").strip()
    collaborators = tuple(
        dict.fromkeys(
            str(value or "").strip()
            for value in requested_collaborator_ids
            if str(value or "").strip()
        )
    )
    supplied_ids = tuple(value for value in (owner_id, *collaborators) if value)
    used_placeholder = any(value in _LEGACY_LOCAL_DRAFT_USER_IDS for value in supplied_ids)

    if workspace_context.kind == "local":
        foreign_ids = sorted(
            {
                value
                for value in supplied_ids
                if value not in normalized_actors
                and value not in _LEGACY_LOCAL_DRAFT_USER_IDS
            }
        )
        if foreign_ids:
            return TaskAssignmentResolution(
                error="未连接组织时只能创建由当前本人执行的本地工作任务"
            )
        return TaskAssignmentResolution(
            owner_id=authoritative_actor,
            collaborator_ids=(authoritative_actor,),
            normalized_legacy_placeholder=used_placeholder,
        )

    if used_placeholder:
        return TaskAssignmentResolution(
            error="组织任务不能使用本机草稿占位身份"
        )

    if str(scope_mode or "COLLAB_SHARED") == "PERSONAL_ONLY":
        foreign_ids = sorted({value for value in supplied_ids if value not in normalized_actors})
        if foreign_ids:
            return TaskAssignmentResolution(error="个人日程只能由当前本人执行")
        return TaskAssignmentResolution(
            owner_id=authoritative_actor,
            collaborator_ids=(authoritative_actor,),
        )

    resolved_owner_id = owner_id or authoritative_actor
    resolved_collaborators = tuple(
        dict.fromkeys((resolved_owner_id, *collaborators))
    )
    return TaskAssignmentResolution(
        owner_id=resolved_owner_id,
        collaborator_ids=resolved_collaborators,
    )


def project_task_participation(
    *,
    actor_ids: Iterable[str],
    creator_id: str | None,
    owner_id: str | None,
    task_status: str,
    participants: Sequence[TaskParticipant],
) -> TaskParticipationProjection:
    """Project one task for one canonical viewer identity set.

    Identity discovery deliberately lives outside this pure function. Callers must
    pass only actor ids already proven to belong to the active workspace subject.
    """

    actors = _normalized_actor_ids(actor_ids)
    creator = str(creator_id or "").strip()
    owner = str(owner_id or "").strip()
    is_initiator = bool(creator and creator in actors)
    is_owner = bool(owner and owner in actors)
    is_self_owner = bool(is_initiator and is_owner)

    matching_participants = [
        participant
        for participant in participants
        if str(participant.user_id or "").strip() in actors
    ]
    has_owner_role = is_owner or any(
        participant.is_owner or str(participant.user_id or "").strip() == owner
        for participant in matching_participants
    )
    has_collaborator_role = any(
        not participant.is_owner and str(participant.user_id or "").strip() != owner
        for participant in matching_participants
    )

    role_set: set[TaskViewerRole] = set()
    if is_initiator:
        role_set.add("initiator")
    if has_owner_role:
        role_set.add("owner")
    if has_collaborator_role:
        role_set.add("collaborator")
    if is_self_owner:
        role_set.add("self_owner")
    roles = tuple(role for role in _ROLE_ORDER if role in role_set)

    matching_statuses = {_participant_status(row) for row in matching_participants}
    assignment_state: TaskViewerAssignmentState | None
    if is_self_owner or "accepted" in matching_statuses:
        assignment_state = "accepted"
    elif "pending" in matching_statuses:
        assignment_state = "pending"
    elif "returned" in matching_statuses:
        assignment_state = "returned"
    elif is_owner:
        assignment_state = "legacy_unconfirmed"
    else:
        assignment_state = None

    is_terminal = str(task_status or "").strip().lower() in _TERMINAL_TASK_STATUSES
    if not roles:
        surfaces = TaskViewerSurfaces()
    elif is_terminal:
        surfaces = TaskViewerSurfaces(delegation_history=True)
    elif assignment_state == "accepted":
        surfaces = TaskViewerSurfaces(
            delegation_history=is_initiator,
            task_list=True,
            calendar=True,
        )
    elif assignment_state in {"pending", "legacy_unconfirmed"}:
        surfaces = TaskViewerSurfaces(
            inbox_inbound=True,
            delegation_history=is_initiator,
        )
    elif assignment_state == "returned":
        surfaces = TaskViewerSurfaces(delegation_history=True)
    else:
        participant_statuses = {_participant_status(row) for row in participants}
        has_outbound_action = bool(
            is_initiator
            and (
                participant_statuses.intersection({"pending", "returned"})
                or (owner and owner != creator and not participants)
            )
        )
        surfaces = TaskViewerSurfaces(
            inbox_outbound=has_outbound_action,
            delegation_history=is_initiator,
        )

    capabilities: set[TaskViewerCapability] = set()
    if roles:
        capabilities.add("readDetail")
    if is_terminal:
        if is_initiator:
            capabilities.add("delete")
    else:
        if is_initiator:
            capabilities.update({"edit", "reassign", "cancel", "delete"})
        if assignment_state in {"pending", "legacy_unconfirmed"}:
            capabilities.update({"accept", "return"})
        if assignment_state == "accepted":
            capabilities.update({"updateProgress", "uploadArtifact"})

    return TaskParticipationProjection(
        roles=roles,
        assignment_state=assignment_state,
        surfaces=surfaces,
        capabilities=_ordered_capabilities(capabilities),
    )
