from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any


@dataclass(frozen=True)
class AccessActor:
    user_id: str
    organization_id: str
    primary_role: str = "employee"
    account_status: str = "approved"
    membership_status: str = "approved"
    visibility_scope: str = "self"
    department_id: str = ""
    is_department_lead: bool = False

    @property
    def is_active_member(self) -> bool:
        return self.account_status in {"approved", "active"} and self.membership_status in {
            "approved",
            "active",
        }


@dataclass(frozen=True)
class EventLineAccess:
    can_read: bool
    can_contribute: bool
    can_manage: bool
    is_read_only: bool


def _value(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    try:
        return row[key] if key in row.keys() else default
    except (AttributeError, KeyError, TypeError):
        return default


def participant_ids(row: Any) -> list[str]:
    try:
        raw = json.loads(str(_value(row, "participant_ids_json", "[]") or "[]"))
    except (TypeError, ValueError, json.JSONDecodeError):
        raw = []
    return sorted({str(item).strip() for item in raw if str(item).strip()})


def actor_from_session(actor: Any) -> AccessActor:
    return AccessActor(
        user_id=str(getattr(actor, "id", "") or ""),
        organization_id=str(getattr(actor, "organizationId", "") or ""),
        primary_role=str(getattr(actor, "primaryRole", "employee") or "employee"),
        account_status=str(getattr(actor, "accountStatus", "approved") or "approved"),
        membership_status=str(getattr(actor, "membershipStatus", "approved") or "approved"),
        visibility_scope=str(getattr(actor, "visibilityScope", "self") or "self"),
        department_id=str(getattr(actor, "departmentId", "") or ""),
        is_department_lead=bool(getattr(actor, "isDepartmentLead", False)),
    )


def event_line_access(actor: AccessActor | None, row: Any) -> EventLineAccess:
    if (
        actor is None
        or row is None
        or not actor.is_active_member
        or str(_value(row, "organization_id", "") or "") != actor.organization_id
    ):
        return EventLineAccess(False, False, False, True)

    creator_id = str(
        _value(row, "created_by_user_id", "")
        or _value(row, "owner_id", "")
        or ""
    ).strip()
    department_id = str(_value(row, "primary_department_id", "") or "").strip()
    visibility = str(_value(row, "visibility_scope", "project_public") or "").strip()
    same_department = bool(department_id and actor.department_id == department_id)
    is_creator = bool(creator_id and actor.user_id == creator_id)
    is_participant = actor.user_id in participant_ids(row)
    is_org_manager = actor.primary_role == "admin" or actor.visibility_scope == "organization"
    is_department_manager = actor.is_department_lead and same_department
    is_public = visibility == "project_public"
    is_department_visible = visibility == "department" and same_department

    can_read = bool(
        is_public
        or is_department_visible
        or is_creator
        or is_participant
        or is_org_manager
        or is_department_manager
    )
    status = str(_value(row, "status", "active") or "active").strip().lower()
    is_read_only = status in {"paused", "done", "archived", "closed"}
    can_contribute = bool(
        can_read
        and not is_read_only
        and (
            is_creator
            or is_participant
            or same_department
            or is_org_manager
            or is_department_manager
        )
    )
    can_manage = bool(
        can_read
        and (
            is_creator
            or is_org_manager
            or is_department_manager
        )
    )
    return EventLineAccess(can_read, can_contribute, can_manage, is_read_only)
