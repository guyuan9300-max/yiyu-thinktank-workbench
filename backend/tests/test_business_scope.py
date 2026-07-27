from __future__ import annotations

import pytest

from app.services.business_scope import (
    DirectIdParentProof,
    ScopeDecisionCode,
    WorkspaceScope,
    WorkspaceScopePolicy,
    build_workspace_scope_sql,
    evaluate_direct_id_scope,
    evaluate_workspace_scope,
)


def _scope(sandbox: str | None, organization: str | None) -> WorkspaceScope:
    return WorkspaceScope.from_values(
        sandbox_id=sandbox,
        organization_id=organization,
    )


@pytest.mark.parametrize(
    ("active", "resource", "allowed", "code", "used_compatibility"),
    [
        (_scope("sb-a", "org-a"), _scope("sb-a", "org-a"), True, ScopeDecisionCode.ALLOW_EXACT_SCOPE, False),
        (_scope("sb-a", "org-a"), _scope("sb-a", ""), True, ScopeDecisionCode.ALLOW_LOCAL_DRAFT_COMPATIBILITY, True),
        (_scope("sb-a", "org-a"), _scope("sb-a", "org-b"), False, ScopeDecisionCode.DENY_CROSS_ORGANIZATION, False),
        (_scope("sb-a", "org-a"), _scope("sb-b", "org-a"), False, ScopeDecisionCode.DENY_CROSS_SANDBOX, False),
        (_scope("sb-a", ""), _scope("sb-a", ""), True, ScopeDecisionCode.ALLOW_LOCAL_DRAFT_COMPATIBILITY, True),
        (_scope("sb-a", ""), _scope("sb-a", "org-a"), False, ScopeDecisionCode.DENY_CROSS_ORGANIZATION, False),
        (_scope("", "org-a"), _scope("sb-a", "org-a"), False, ScopeDecisionCode.DENY_ACTIVE_SANDBOX_REQUIRED, False),
        (_scope("sb-a", "org-a"), _scope("", "org-a"), False, ScopeDecisionCode.DENY_RESOURCE_SANDBOX_REQUIRED, False),
    ],
)
def test_local_draft_compatibility_matrix(
    active: WorkspaceScope,
    resource: WorkspaceScope,
    allowed: bool,
    code: ScopeDecisionCode,
    used_compatibility: bool,
) -> None:
    decision = evaluate_workspace_scope(
        active=active,
        resource=resource,
        policy=WorkspaceScopePolicy.LOCAL_DRAFT_COMPATIBILITY,
    )

    assert decision.allowed is allowed
    assert decision.code is code
    assert decision.compatibility_window_used is used_compatibility


@pytest.mark.parametrize(
    ("active", "resource", "allowed", "code"),
    [
        (_scope("sb-a", "org-a"), _scope("sb-a", "org-a"), True, ScopeDecisionCode.ALLOW_EXACT_SCOPE),
        (_scope("sb-a", ""), _scope("sb-a", ""), False, ScopeDecisionCode.DENY_ACTIVE_ORGANIZATION_REQUIRED),
        (_scope("sb-a", "org-a"), _scope("sb-a", ""), False, ScopeDecisionCode.DENY_RESOURCE_ORGANIZATION_REQUIRED),
        (_scope("sb-a", "org-a"), _scope("sb-a", "org-b"), False, ScopeDecisionCode.DENY_CROSS_ORGANIZATION),
        (_scope("sb-a", "org-a"), _scope("sb-b", "org-a"), False, ScopeDecisionCode.DENY_CROSS_SANDBOX),
    ],
)
def test_organization_required_target_matrix(
    active: WorkspaceScope,
    resource: WorkspaceScope,
    allowed: bool,
    code: ScopeDecisionCode,
) -> None:
    decision = evaluate_workspace_scope(
        active=active,
        resource=resource,
        policy=WorkspaceScopePolicy.ORGANIZATION_REQUIRED,
    )

    assert decision.allowed is allowed
    assert decision.code is code
    assert decision.compatibility_window_used is False


def test_direct_id_requires_authoritative_parent_proof() -> None:
    active = _scope("sb-a", "org-a")
    resource = _scope("sb-a", "org-a")

    missing = evaluate_direct_id_scope(
        active=active,
        resource=resource,
        parent_proof=None,
        policy=WorkspaceScopePolicy.ORGANIZATION_REQUIRED,
    )
    asserted_by_caller = evaluate_direct_id_scope(
        active=active,
        resource=resource,
        parent_proof=DirectIdParentProof(
            scope=active,
            parent_type="client",
            parent_id="client-a",
            authoritative=False,
            relationship_verified=True,
        ),
        policy=WorkspaceScopePolicy.ORGANIZATION_REQUIRED,
    )

    assert missing.code is ScopeDecisionCode.DENY_PARENT_PROOF_REQUIRED
    assert asserted_by_caller.code is ScopeDecisionCode.DENY_PARENT_PROOF_NOT_AUTHORITATIVE


def test_direct_id_rejects_incomplete_parent_identity() -> None:
    decision = evaluate_direct_id_scope(
        active=_scope("sb-a", "org-a"),
        resource=_scope("sb-a", "org-a"),
        parent_proof=DirectIdParentProof(
            scope=_scope("sb-a", "org-a"),
            parent_type="client",
            parent_id="",
            authoritative=True,
            relationship_verified=True,
        ),
        policy=WorkspaceScopePolicy.ORGANIZATION_REQUIRED,
    )

    assert decision.allowed is False
    assert decision.code is ScopeDecisionCode.DENY_PARENT_PROOF_INCOMPLETE


def test_direct_id_rejects_unproven_parent_relationship() -> None:
    decision = evaluate_direct_id_scope(
        active=_scope("sb-a", "org-a"),
        resource=_scope("sb-a", "org-a"),
        parent_proof=DirectIdParentProof(
            scope=_scope("sb-a", "org-a"),
            parent_type="client",
            parent_id="unrelated-client",
            authoritative=True,
            relationship_verified=False,
        ),
        policy=WorkspaceScopePolicy.ORGANIZATION_REQUIRED,
    )

    assert decision.allowed is False
    assert decision.code is ScopeDecisionCode.DENY_PARENT_RELATIONSHIP_NOT_VERIFIED


@pytest.mark.parametrize(
    ("parent_scope", "failed_code"),
    [
        (_scope("sb-a", "org-b"), ScopeDecisionCode.DENY_CROSS_ORGANIZATION),
        (_scope("sb-b", "org-a"), ScopeDecisionCode.DENY_CROSS_SANDBOX),
    ],
)
def test_direct_id_rejects_foreign_parent_even_when_resource_looks_local(
    parent_scope: WorkspaceScope,
    failed_code: ScopeDecisionCode,
) -> None:
    decision = evaluate_direct_id_scope(
        active=_scope("sb-a", "org-a"),
        resource=_scope("sb-a", "org-a"),
        parent_proof=DirectIdParentProof(
            scope=parent_scope,
            parent_type="client",
            parent_id="client-b",
            authoritative=True,
            relationship_verified=True,
        ),
        policy=WorkspaceScopePolicy.LOCAL_DRAFT_COMPATIBILITY,
    )

    assert decision.allowed is False
    assert decision.code is ScopeDecisionCode.DENY_PARENT_SCOPE
    assert decision.failed_parent_code is failed_code


def test_direct_id_records_when_parent_or_child_uses_compatibility_window() -> None:
    decision = evaluate_direct_id_scope(
        active=_scope("sb-a", "org-a"),
        resource=_scope("sb-a", ""),
        parent_proof=DirectIdParentProof(
            scope=_scope("sb-a", "org-a"),
            parent_type="client",
            parent_id="client-a",
            authoritative=True,
            relationship_verified=True,
        ),
        policy=WorkspaceScopePolicy.LOCAL_DRAFT_COMPATIBILITY,
    )

    assert decision.allowed is True
    assert decision.code is ScopeDecisionCode.ALLOW_LOCAL_DRAFT_COMPATIBILITY
    assert decision.compatibility_window_used is True


def test_sql_scope_matches_compatibility_and_target_policies() -> None:
    compatible = build_workspace_scope_sql(
        alias="t",
        active=_scope("sb-a", "org-a"),
        policy=WorkspaceScopePolicy.LOCAL_DRAFT_COMPATIBILITY,
    )
    target = build_workspace_scope_sql(
        alias="t",
        active=_scope("sb-a", "org-a"),
        policy=WorkspaceScopePolicy.ORGANIZATION_REQUIRED,
    )
    unbound_compatible = build_workspace_scope_sql(
        alias="t",
        active=_scope("sb-a", ""),
        policy=WorkspaceScopePolicy.LOCAL_DRAFT_COMPATIBILITY,
    )

    assert compatible.predicate == (
        "COALESCE(t.sandbox_id, '') = ? "
        "AND COALESCE(t.organization_id, '') IN ('', ?)"
    )
    assert compatible.params == ("sb-a", "org-a")
    assert compatible.compatibility_window_active is True
    assert target.predicate == (
        "COALESCE(t.sandbox_id, '') = ? "
        "AND COALESCE(t.organization_id, '') = ?"
    )
    assert target.params == ("sb-a", "org-a")
    assert target.compatibility_window_active is False
    assert unbound_compatible.predicate == (
        "COALESCE(t.sandbox_id, '') = ? "
        "AND COALESCE(t.organization_id, '') = ''"
    )
    assert unbound_compatible.params == ("sb-a",)
    assert unbound_compatible.compatibility_window_active is True


def test_sql_scope_rejects_unbound_target_and_unsafe_identifiers() -> None:
    with pytest.raises(ValueError, match="organization"):
        build_workspace_scope_sql(
            alias="t",
            active=_scope("sb-a", ""),
            policy=WorkspaceScopePolicy.ORGANIZATION_REQUIRED,
        )
    with pytest.raises(ValueError, match="Unsafe SQL identifier"):
        build_workspace_scope_sql(
            alias="t; DROP TABLE tasks",
            active=_scope("sb-a", "org-a"),
            policy=WorkspaceScopePolicy.ORGANIZATION_REQUIRED,
        )


def test_unknown_policy_fails_closed_instead_of_falling_into_compatibility() -> None:
    with pytest.raises(ValueError, match="Unknown workspace scope policy"):
        evaluate_workspace_scope(
            active=_scope("sb-a", "org-a"),
            resource=_scope("sb-a", ""),
            policy="compatibility",  # type: ignore[arg-type]
        )


def test_scope_values_are_normalized_before_comparison() -> None:
    decision = evaluate_workspace_scope(
        active=WorkspaceScope(" sb-a ", " org-a "),
        resource=WorkspaceScope("sb-a", "org-a"),
        policy=WorkspaceScopePolicy.ORGANIZATION_REQUIRED,
    )

    assert decision.allowed is True
    assert decision.code is ScopeDecisionCode.ALLOW_EXACT_SCOPE
