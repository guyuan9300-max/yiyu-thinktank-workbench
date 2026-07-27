"""统一业务命令门：范围、执行者、来源与版本必须同时成立。

本模块不读数据库、不依赖 HTTP，也不认识某一个页面。调用端必须在每次命令
执行前从权威表重新装载资源与父对象，再把证据一次性交给这里裁决。这样旧 ID、
旧页面窗口或旧的读取回执都不能直接变成写权限。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable

from app.services.business_scope import (
    DirectIdParentProof,
    WorkspaceScope,
    WorkspaceScopePolicy,
    evaluate_direct_id_scope,
)


class BusinessCommandCapability(str, Enum):
    PROPOSAL_REVIEW = "proposal_review"
    PROPOSAL_ADOPT = "proposal_adopt"
    DOCUMENT_READ = "document_read"
    DOCUMENT_OVERWRITE = "document_overwrite"
    MEETING_PUBLISH = "meeting_publish"


class CommandDecisionCode(str, Enum):
    ALLOW = "allow"
    DENY_SCOPE = "deny_scope"
    DENY_ACTOR_REQUIRED = "deny_actor_required"
    DENY_ACTOR_INACTIVE = "deny_actor_inactive"
    DENY_CAPABILITY = "deny_capability"
    DENY_OWNER = "deny_owner"
    DENY_RESOURCE_INACTIVE = "deny_resource_inactive"
    DENY_SOURCE_REVALIDATION = "deny_source_revalidation"
    DENY_EXPECTED_CLIENT_REQUIRED = "deny_expected_client_required"
    DENY_STALE_CLIENT = "deny_stale_client"
    DENY_EXPECTED_REVISION_REQUIRED = "deny_expected_revision_required"
    DENY_REVISION_CONFLICT = "deny_revision_conflict"


@dataclass(frozen=True)
class BusinessActorAuthority:
    user_id: str
    role: str
    account_active: bool
    membership_active: bool
    capabilities: frozenset[BusinessCommandCapability] = field(default_factory=frozenset)


@dataclass(frozen=True)
class BusinessResourceAuthority:
    scope: WorkspaceScope
    parent_proof: DirectIdParentProof | None
    client_id: str
    lifecycle_active: bool
    source_revalidated: bool
    actual_revision: str
    owner_user_id: str = ""
    owner_required: bool = False
    scope_policy: WorkspaceScopePolicy = WorkspaceScopePolicy.ORGANIZATION_REQUIRED


@dataclass(frozen=True)
class BusinessCommandIntent:
    capability: BusinessCommandCapability
    mutating: bool
    require_expected_client: bool = False
    expected_client_id: str = ""
    expected_revision: str = ""


@dataclass(frozen=True)
class BusinessCommandDecision:
    allowed: bool
    code: CommandDecisionCode


def capabilities_for_role(role: str) -> frozenset[BusinessCommandCapability]:
    normalized = str(role or "").strip().lower()
    if normalized in {"ceo", "admin", "owner", "manager", "employee", "member"}:
        return frozenset(BusinessCommandCapability)
    if normalized in {"viewer", "observer", "guest", "readonly", "read_only"}:
        return frozenset({BusinessCommandCapability.DOCUMENT_READ})
    return frozenset()


def evaluate_business_command(
    *,
    active_scope: WorkspaceScope,
    actor: BusinessActorAuthority,
    resource: BusinessResourceAuthority,
    intent: BusinessCommandIntent,
) -> BusinessCommandDecision:
    scope = evaluate_direct_id_scope(
        active=active_scope,
        resource=resource.scope,
        parent_proof=resource.parent_proof,
        policy=resource.scope_policy,
    )
    if not scope.allowed:
        return BusinessCommandDecision(False, CommandDecisionCode.DENY_SCOPE)
    if not str(actor.user_id or "").strip():
        return BusinessCommandDecision(False, CommandDecisionCode.DENY_ACTOR_REQUIRED)
    if not actor.account_active or not actor.membership_active:
        return BusinessCommandDecision(False, CommandDecisionCode.DENY_ACTOR_INACTIVE)
    if intent.capability not in actor.capabilities:
        return BusinessCommandDecision(False, CommandDecisionCode.DENY_CAPABILITY)
    if not resource.lifecycle_active:
        return BusinessCommandDecision(False, CommandDecisionCode.DENY_RESOURCE_INACTIVE)
    if not resource.source_revalidated:
        return BusinessCommandDecision(False, CommandDecisionCode.DENY_SOURCE_REVALIDATION)
    if resource.owner_required and str(resource.owner_user_id or "").strip() != str(actor.user_id or "").strip():
        return BusinessCommandDecision(False, CommandDecisionCode.DENY_OWNER)
    if intent.mutating or intent.require_expected_client:
        if not str(intent.expected_client_id or "").strip():
            return BusinessCommandDecision(False, CommandDecisionCode.DENY_EXPECTED_CLIENT_REQUIRED)
        if str(intent.expected_client_id).strip() != str(resource.client_id or "").strip():
            return BusinessCommandDecision(False, CommandDecisionCode.DENY_STALE_CLIENT)
    if intent.mutating:
        if not str(intent.expected_revision or "").strip():
            return BusinessCommandDecision(False, CommandDecisionCode.DENY_EXPECTED_REVISION_REQUIRED)
        if str(intent.expected_revision).strip() != str(resource.actual_revision or "").strip():
            return BusinessCommandDecision(False, CommandDecisionCode.DENY_REVISION_CONFLICT)
    return BusinessCommandDecision(True, CommandDecisionCode.ALLOW)


def normalize_expected_revision(value: str | None) -> str:
    normalized = str(value or "").strip()
    if normalized.startswith("W/"):
        normalized = normalized[2:].strip()
    if len(normalized) >= 2 and normalized[0] == normalized[-1] == '"':
        normalized = normalized[1:-1]
    return normalized


def build_revision_token(*, namespace: str, values: Iterable[Any]) -> str:
    canonical = json.dumps(
        {"namespace": str(namespace), "values": list(values)},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return "rev-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
