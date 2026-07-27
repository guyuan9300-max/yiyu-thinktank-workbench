"""业务数据范围的统一、纯服务层裁决。

这里不查询数据库，也不依赖 HTTP。调用方先从权威父对象读取归属证据，再把
证据交给本模块裁决。这样任务、事件线和 AI 上下文不会各自发明一套范围语义。

``LOCAL_DRAFT_COMPATIBILITY`` 只服务于旧数据兼容窗口；目标架构必须使用
``ORGANIZATION_REQUIRED``。两者刻意分开，避免把空机构草稿变成永久规范。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum


class WorkspaceScopePolicy(str, Enum):
    """组织归属的两种明确阶段，禁止调用方用布尔值含混表达。"""

    ORGANIZATION_REQUIRED = "organization_required"
    LOCAL_DRAFT_COMPATIBILITY = "local_draft_compatibility"


class ScopeDecisionCode(str, Enum):
    ALLOW_EXACT_SCOPE = "allow_exact_scope"
    ALLOW_LOCAL_DRAFT_COMPATIBILITY = "allow_local_draft_compatibility"
    DENY_ACTIVE_SANDBOX_REQUIRED = "deny_active_sandbox_required"
    DENY_RESOURCE_SANDBOX_REQUIRED = "deny_resource_sandbox_required"
    DENY_ACTIVE_ORGANIZATION_REQUIRED = "deny_active_organization_required"
    DENY_RESOURCE_ORGANIZATION_REQUIRED = "deny_resource_organization_required"
    DENY_CROSS_SANDBOX = "deny_cross_sandbox"
    DENY_CROSS_ORGANIZATION = "deny_cross_organization"
    DENY_PARENT_PROOF_REQUIRED = "deny_parent_proof_required"
    DENY_PARENT_PROOF_INCOMPLETE = "deny_parent_proof_incomplete"
    DENY_PARENT_PROOF_NOT_AUTHORITATIVE = "deny_parent_proof_not_authoritative"
    DENY_PARENT_RELATIONSHIP_NOT_VERIFIED = "deny_parent_relationship_not_verified"
    DENY_PARENT_SCOPE = "deny_parent_scope"


@dataclass(frozen=True)
class WorkspaceScope:
    """请求或资源的组织/沙箱归属。

    空字符串是旧库中“尚未绑定机构”的真实状态；不在构造时偷偷补默认机构。
    """

    sandbox_id: str
    organization_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "sandbox_id", str(self.sandbox_id or "").strip())
        object.__setattr__(
            self,
            "organization_id",
            str(self.organization_id or "").strip(),
        )

    @classmethod
    def from_values(
        cls,
        *,
        sandbox_id: str | None,
        organization_id: str | None,
    ) -> "WorkspaceScope":
        return cls(
            sandbox_id=str(sandbox_id or "").strip(),
            organization_id=str(organization_id or "").strip(),
        )


@dataclass(frozen=True)
class ScopeDecision:
    allowed: bool
    code: ScopeDecisionCode
    compatibility_window_used: bool = False
    failed_parent_code: ScopeDecisionCode | None = None


@dataclass(frozen=True)
class DirectIdParentProof:
    """直接编号读取时，由权威父对象查询产生的范围证据。"""

    scope: WorkspaceScope
    parent_type: str
    parent_id: str
    authoritative: bool
    relationship_verified: bool


@dataclass(frozen=True)
class WorkspaceScopeSql:
    predicate: str
    params: tuple[str, ...]
    compatibility_window_active: bool


_SQL_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def evaluate_workspace_scope(
    *,
    active: WorkspaceScope,
    resource: WorkspaceScope,
    policy: WorkspaceScopePolicy,
) -> ScopeDecision:
    """判断一个资源是否属于当前业务范围。"""

    if not isinstance(policy, WorkspaceScopePolicy):
        raise ValueError(f"Unknown workspace scope policy: {policy!r}")

    if not active.sandbox_id:
        return ScopeDecision(False, ScopeDecisionCode.DENY_ACTIVE_SANDBOX_REQUIRED)
    if not resource.sandbox_id:
        return ScopeDecision(False, ScopeDecisionCode.DENY_RESOURCE_SANDBOX_REQUIRED)
    if active.sandbox_id != resource.sandbox_id:
        return ScopeDecision(False, ScopeDecisionCode.DENY_CROSS_SANDBOX)

    if policy is WorkspaceScopePolicy.ORGANIZATION_REQUIRED:
        if not active.organization_id:
            return ScopeDecision(False, ScopeDecisionCode.DENY_ACTIVE_ORGANIZATION_REQUIRED)
        if not resource.organization_id:
            return ScopeDecision(False, ScopeDecisionCode.DENY_RESOURCE_ORGANIZATION_REQUIRED)
        if active.organization_id != resource.organization_id:
            return ScopeDecision(False, ScopeDecisionCode.DENY_CROSS_ORGANIZATION)
        return ScopeDecision(True, ScopeDecisionCode.ALLOW_EXACT_SCOPE)

    if active.organization_id:
        if resource.organization_id == active.organization_id:
            return ScopeDecision(True, ScopeDecisionCode.ALLOW_EXACT_SCOPE)
        if not resource.organization_id:
            return ScopeDecision(
                True,
                ScopeDecisionCode.ALLOW_LOCAL_DRAFT_COMPATIBILITY,
                compatibility_window_used=True,
            )
        return ScopeDecision(False, ScopeDecisionCode.DENY_CROSS_ORGANIZATION)

    if resource.organization_id:
        return ScopeDecision(False, ScopeDecisionCode.DENY_CROSS_ORGANIZATION)
    return ScopeDecision(
        True,
        ScopeDecisionCode.ALLOW_LOCAL_DRAFT_COMPATIBILITY,
        compatibility_window_used=True,
    )


def evaluate_direct_id_scope(
    *,
    active: WorkspaceScope,
    resource: WorkspaceScope,
    parent_proof: DirectIdParentProof | None,
    policy: WorkspaceScopePolicy,
) -> ScopeDecision:
    """裁决直接 ID 读取，并强制重新证明权威父对象的范围。

    资源本身与父对象都必须通过。调用方不能用“已知编号”代替父对象证明，也
    不能把前端声称的父编号标记为权威证据。
    """

    resource_decision = evaluate_workspace_scope(
        active=active,
        resource=resource,
        policy=policy,
    )
    if not resource_decision.allowed:
        return resource_decision
    if parent_proof is None:
        return ScopeDecision(False, ScopeDecisionCode.DENY_PARENT_PROOF_REQUIRED)
    if not str(parent_proof.parent_type or "").strip() or not str(
        parent_proof.parent_id or ""
    ).strip():
        return ScopeDecision(False, ScopeDecisionCode.DENY_PARENT_PROOF_INCOMPLETE)
    if not parent_proof.authoritative:
        return ScopeDecision(False, ScopeDecisionCode.DENY_PARENT_PROOF_NOT_AUTHORITATIVE)
    if not parent_proof.relationship_verified:
        return ScopeDecision(
            False,
            ScopeDecisionCode.DENY_PARENT_RELATIONSHIP_NOT_VERIFIED,
        )

    parent_decision = evaluate_workspace_scope(
        active=active,
        resource=parent_proof.scope,
        policy=policy,
    )
    if not parent_decision.allowed:
        return ScopeDecision(
            False,
            ScopeDecisionCode.DENY_PARENT_SCOPE,
            failed_parent_code=parent_decision.code,
        )
    return ScopeDecision(
        True,
        (
            ScopeDecisionCode.ALLOW_LOCAL_DRAFT_COMPATIBILITY
            if resource_decision.compatibility_window_used
            or parent_decision.compatibility_window_used
            else ScopeDecisionCode.ALLOW_EXACT_SCOPE
        ),
        compatibility_window_used=(
            resource_decision.compatibility_window_used
            or parent_decision.compatibility_window_used
        ),
    )


def build_workspace_scope_sql(
    *,
    alias: str,
    active: WorkspaceScope,
    policy: WorkspaceScopePolicy,
    sandbox_column: str = "sandbox_id",
    organization_column: str = "organization_id",
) -> WorkspaceScopeSql:
    """为已知内部表别名生成与纯裁决完全一致的 SQL 前置过滤条件。"""

    if not isinstance(policy, WorkspaceScopePolicy):
        raise ValueError(f"Unknown workspace scope policy: {policy!r}")

    for identifier in (alias, sandbox_column, organization_column):
        if not _SQL_IDENTIFIER.fullmatch(identifier):
            raise ValueError(f"Unsafe SQL identifier: {identifier!r}")
    if not active.sandbox_id:
        raise ValueError("Active sandbox is required")

    prefix = f"{alias}." if alias else ""
    clauses = [f"COALESCE({prefix}{sandbox_column}, '') = ?"]
    params: list[str] = [active.sandbox_id]
    compatibility_active = policy is WorkspaceScopePolicy.LOCAL_DRAFT_COMPATIBILITY

    if policy is WorkspaceScopePolicy.ORGANIZATION_REQUIRED:
        if not active.organization_id:
            raise ValueError("Active organization is required by target policy")
        clauses.append(f"COALESCE({prefix}{organization_column}, '') = ?")
        params.append(active.organization_id)
    elif active.organization_id:
        clauses.append(f"COALESCE({prefix}{organization_column}, '') IN ('', ?)")
        params.append(active.organization_id)
    else:
        clauses.append(f"COALESCE({prefix}{organization_column}, '') = ''")

    return WorkspaceScopeSql(
        predicate=" AND ".join(clauses),
        params=tuple(params),
        compatibility_window_active=compatibility_active,
    )
