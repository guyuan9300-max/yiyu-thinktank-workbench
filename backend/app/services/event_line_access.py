from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Iterable, Mapping


PUBLIC_EVENT_LINE_VISIBILITY = "project_public"
PRIVATE_EVENT_LINE_VISIBILITIES = frozenset({"private", "self", "personal"})


def normalize_event_line_visibility(value: object | None) -> str | None:
    """Return a known visibility value; unknown/blank legacy values fail closed."""
    normalized = str(value or "").strip().lower()
    if normalized == PUBLIC_EVENT_LINE_VISIBILITY:
        return PUBLIC_EVENT_LINE_VISIBILITY
    if normalized in PRIVATE_EVENT_LINE_VISIBILITIES:
        return "private"
    return None


def _value(row: Any, key: str, default: object = "") -> object:
    try:
        if isinstance(row, Mapping):
            return row.get(key, default)
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _identifiers(values: Iterable[object]) -> frozenset[str]:
    return frozenset(str(value).strip() for value in values if str(value).strip())


def event_line_participant_ids(row: Any) -> frozenset[str]:
    raw = _value(row, "participant_ids_json", "[]")
    if isinstance(raw, (list, tuple, set, frozenset)):
        return _identifiers(raw)
    try:
        parsed = json.loads(str(raw or "[]"))
    except (TypeError, json.JSONDecodeError):
        return frozenset()
    return _identifiers(parsed) if isinstance(parsed, list) else frozenset()


@dataclass(frozen=True)
class EventLineAccessPolicy:
    """One server-side tollgate for event-line authority and all projections.

    `actor_ids` must come from the verified workspace identity resolver. Request
    headers and frontend state are never valid inputs by themselves.
    """

    sandbox_id: str
    organization_id: str
    actor_ids: frozenset[str]
    is_admin: bool = False
    managed_owner_ids: frozenset[str] = frozenset()

    @property
    def has_verified_actor(self) -> bool:
        return bool(self.actor_ids)

    def row_is_in_scope(self, row: Any) -> bool:
        row_sandbox_id = str(_value(row, "sandbox_id", "") or "").strip()
        row_organization_id = str(_value(row, "organization_id", "") or "").strip()
        if not self.sandbox_id or row_sandbox_id != self.sandbox_id:
            return False
        if self.organization_id and row_organization_id not in {"", self.organization_id}:
            return False
        return True

    def can_read(self, row: Any) -> bool:
        if not self.has_verified_actor or not self.row_is_in_scope(row):
            return False
        visibility = normalize_event_line_visibility(_value(row, "visibility_scope", ""))
        if visibility == PUBLIC_EVENT_LINE_VISIBILITY:
            return True
        if visibility != "private":
            return False
        if self.is_admin:
            # Keep the currently shipped cloud contract until an explicit ADR
            # replaces automatic administrator access with audited break-glass.
            return True
        owner_id = str(_value(row, "owner_id", "") or "").strip()
        return bool(
            (owner_id and owner_id in self.actor_ids)
            or event_line_participant_ids(row).intersection(self.actor_ids)
        )

    def can_contribute(self, row: Any) -> bool:
        return self.can_edit(row)

    def can_edit(self, row: Any) -> bool:
        if not self.can_read(row):
            return False
        owner_id = str(_value(row, "owner_id", "") or "").strip()
        return bool(
            self.is_admin
            or (owner_id and owner_id in self.actor_ids)
            or event_line_participant_ids(row).intersection(self.actor_ids)
        )

    def can_manage(self, row: Any) -> bool:
        if not self.can_read(row):
            return False
        owner_id = str(_value(row, "owner_id", "") or "").strip()
        return bool(
            self.is_admin
            or (owner_id and owner_id in self.actor_ids)
            or (owner_id and owner_id in self.managed_owner_ids)
        )

    def can_purge(self, row: Any) -> bool:
        return self.is_admin and self.can_read(row)


def event_line_is_shared_memory_eligible(row: Any) -> bool:
    """Shared client/org memory may only consume explicitly public event lines."""
    return normalize_event_line_visibility(_value(row, "visibility_scope", "")) == PUBLIC_EVENT_LINE_VISIBILITY
