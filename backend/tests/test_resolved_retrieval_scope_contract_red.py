"""RED contract for the server-owned ResolvedRetrievalScope v1 boundary.

This file intentionally specifies the smallest pure service contract before the
service exists.  It must not reach a database, HTTP route, task schema, or model.
The implementation target is ``app.services.resolved_retrieval_scope``.

The important distinction in this contract is that request values are only
claims.  ``ScopeAuthoritySnapshot`` represents facts already derived by the
server from the frozen session and authoritative resource lookups.
"""

from __future__ import annotations

import importlib
from types import ModuleType

import pytest


def _contract() -> ModuleType:
    # Import inside each test so the initial RED run reports every missing
    # behavior independently instead of failing the whole module at collection.
    return importlib.import_module("app.services.resolved_retrieval_scope")


def _ref(contract: ModuleType, kind: str, object_id: str):
    return contract.TypedScopeRef(kind=kind, id=object_id)


def _authority(contract: ModuleType, **overrides):
    values = {
        "sandbox_id": "sandbox-a",
        "organization_id": "org-a",
        "viewer_user_id": "viewer-a",
        "authority_hash": "authority-v1",
        "authoritative_client_id": "client-a",
        "authoritative_root_ref": _ref(contract, "client", "client-a"),
        "authorized_project_refs": (),
        "authorized_person_entity_ids": (),
        "authorized_source_ids": ("source-a",),
        "authorized_document_ids": ("doc-a",),
        "authorized_v2_document_ids": ("v2-doc-a",),
        "authorized_chunk_ids": ("chunk-a",),
        "authorized_fact_ids": ("fact-a",),
        "authorized_event_line_ids": (),
        "authorized_story_snapshot_ids": ("story-a-v1",),
    }
    values.update(overrides)
    return contract.ScopeAuthoritySnapshot(**values)


def _request(contract: ModuleType, **overrides):
    values = {
        "surface": "workspace_chat",
        "operation": "answer",
        "scope_mode": "CLIENT_SHARED",
        "declared_client_id": "client-a",
        "requested_root_ref": _ref(contract, "client", "client-a"),
        "requested_project_ref": None,
        "ambiguous_project_id": "",
        "requested_person_entity_ids": (),
        "requested_person_names": (),
        # None means no explicit selection; () means an explicitly empty set.
        "selected_document_ids": None,
    }
    values.update(overrides)
    return contract.ScopeResolutionRequest(**values)


def test_missing_server_session_snapshot_is_denied() -> None:
    contract = _contract()

    resolved = contract.resolve_retrieval_scope(
        request=_request(contract),
        authority=None,
    )

    assert resolved.decision == "DENY"
    assert resolved.reason_code == "NO_SERVER_SESSION"
    assert resolved.document_ids == ()
    assert resolved.source_ids == ()


def test_explicit_empty_document_allowlist_never_expands_to_client_defaults() -> None:
    contract = _contract()

    resolved = contract.resolve_retrieval_scope(
        request=_request(contract, selected_document_ids=()),
        authority=_authority(
            contract,
            authorized_document_ids=("doc-client-a", "doc-client-b"),
        ),
    )

    assert resolved.decision == "DENY"
    assert resolved.reason_code == "EMPTY_EXPLICIT_ALLOWLIST"
    assert resolved.document_ids == ()
    assert "doc-client-a" not in resolved.document_ids
    assert "doc-client-b" not in resolved.document_ids


@pytest.mark.parametrize(
    ("authoritative_kind", "requested_kind"),
    [
        ("event_line", "project_module"),
        ("project_module", "event_line"),
    ],
)
def test_event_line_and_project_module_ids_are_never_interpreted_as_each_other(
    authoritative_kind: str,
    requested_kind: str,
) -> None:
    contract = _contract()
    same_physical_id = "same-looking-id"

    resolved = contract.resolve_retrieval_scope(
        request=_request(
            contract,
            scope_mode="OBJECT_NARROWED",
            requested_root_ref=_ref(contract, requested_kind, same_physical_id),
            requested_project_ref=_ref(contract, requested_kind, same_physical_id),
        ),
        authority=_authority(
            contract,
            authoritative_root_ref=_ref(contract, authoritative_kind, same_physical_id),
            authorized_project_refs=(
                _ref(contract, authoritative_kind, same_physical_id),
            ),
            authorized_document_ids=("doc-authoritative",),
        ),
    )

    assert resolved.decision == "DENY"
    assert resolved.reason_code == "TYPED_RESOURCE_MISMATCH"
    assert resolved.project_ref is None
    assert resolved.document_ids == ()


def test_person_name_alone_cannot_create_a_hard_person_boundary() -> None:
    contract = _contract()

    resolved = contract.resolve_retrieval_scope(
        request=_request(
            contract,
            scope_mode="OBJECT_NARROWED",
            requested_person_names=("李明",),
        ),
        authority=_authority(
            contract,
            authorized_person_entity_ids=("person-li-ming-1", "person-li-ming-2"),
            authorized_document_ids=("doc-person-1", "doc-person-2"),
        ),
    )

    assert resolved.decision == "CLARIFY"
    assert resolved.reason_code == "PERSON_STABLE_ID_REQUIRED"
    assert resolved.person_entity_ids == ()
    assert resolved.document_ids == ()


def test_clarify_never_downgrades_an_ambiguous_project_to_client_wide() -> None:
    contract = _contract()

    resolved = contract.resolve_retrieval_scope(
        request=_request(
            contract,
            scope_mode="OBJECT_NARROWED",
            requested_root_ref=None,
            requested_project_ref=None,
            ambiguous_project_id="legacy-project-without-type",
        ),
        authority=_authority(
            contract,
            authorized_document_ids=("doc-client-wide-a", "doc-client-wide-b"),
        ),
    )

    assert resolved.decision == "CLARIFY"
    assert resolved.reason_code == "TYPED_PROJECT_REF_REQUIRED"
    assert resolved.scope_mode == "OBJECT_NARROWED"
    assert resolved.document_ids == ()
    assert resolved.client_wide_fallback_used is False


def test_scope_receipt_becomes_invalid_when_authority_hash_changes() -> None:
    contract = _contract()
    resolved = contract.resolve_retrieval_scope(
        request=_request(contract),
        authority=_authority(contract, authority_hash="authority-v1"),
    )

    assert resolved.decision == "PASS"
    assert resolved.scope_hash
    assert contract.scope_receipt_is_valid(
        resolved,
        current_authority_hash="authority-v1",
    ) is True
    assert contract.scope_receipt_is_valid(
        resolved,
        current_authority_hash="authority-v2",
    ) is False


def test_one_exact_allowlist_is_bound_to_sql_fts_and_vector_channels() -> None:
    contract = _contract()
    resolved = contract.resolve_retrieval_scope(
        request=_request(contract),
        authority=_authority(
            contract,
            authorized_document_ids=("doc-b", "doc-a", "doc-a"),
        ),
    )

    assert resolved.decision == "PASS"
    assert resolved.document_ids == ("doc-a", "doc-b")

    channels = contract.build_retrieval_channel_contract(resolved)
    assert set(channels) == {"sql", "fts", "vector"}
    for channel in ("sql", "fts", "vector"):
        assert channels[channel]["allowed_document_ids"] == ("doc-a", "doc-b")
        assert channels[channel]["scope_hash"] == resolved.scope_hash
        assert channels[channel]["deny_on_empty"] is True

    # Every channel must carry the same immutable tuple, not independently
    # widen or reinterpret the boundary.
    assert channels["sql"]["allowed_document_ids"] is channels["fts"]["allowed_document_ids"]
    assert channels["fts"]["allowed_document_ids"] is channels["vector"]["allowed_document_ids"]
