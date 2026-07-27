from __future__ import annotations

from datetime import datetime, timezone
import sqlite3
import threading

import pytest

from app.services import data_gap_compensator as compensator
from app.services.data_gap_compensation_contract import (
    ACTION_ID,
    ACTION_POLICY_VERSION,
    AUTHORIZED_DATA_GAP_ROLES,
    CAPABILITY_ID,
    CONTRACT_VERSION,
    DataGapCompensationContractError,
    create_data_gap_execution_context,
    missing_physical_prerequisites,
    parse_data_gap_compensation_request,
    validate_current_scope_claim,
)


def _execution_context():
    return create_data_gap_execution_context(
        path_client_id="client-a",
        authenticated_actor_id="user-a",
        active_sandbox_id="sbx-a",
        idempotency_key="isolated-key-a",
    )


def _payload(**scope_overrides):
    scope = {
        "contract_version": CONTRACT_VERSION,
        "issuer_version": "issuer-v1",
        "authority_receipt_id": "scope-receipt-001",
        "authority_receipt_version": "authority-v1",
        "authority_signature": "server-signature-placeholder",
        "sandbox_id": "sbx-a",
        "organization_id": "org-a",
        "client_id": "client-a",
        "project_id": "",
        "actor_id": "user-a",
        "capability_id": CAPABILITY_ID,
        "allowed_source_ids": ["src-a"],
        "expected_sources": [
            {
                "source_id": "src-a",
                "lifecycle_version": 4,
                "content_hash": "content-hash-src-a",
            }
        ],
        "acl_generation": "acl-7",
        "knowledge_cutoff": "2026-07-22T08:00:00Z",
        "request_generation": 3,
    }
    scope.update(scope_overrides)
    return {
        "scope_receipt": scope,
        "candidate_item_ids": ["candidate-a"],
        "candidate_source_bindings": [
            {"candidate_item_id": "candidate-a", "source_id": "src-a"}
        ],
    }


def _request(
    *candidate_ids: str,
    bindings: dict[str, str] | None = None,
    project_id: str = "",
):
    normalized_candidates = tuple(candidate_ids or ("candidate-a",))
    normalized_bindings = bindings or {
        candidate_id: f"src-{candidate_id.rsplit('-', 1)[-1]}"
        for candidate_id in normalized_candidates
    }
    source_ids = tuple(dict.fromkeys(normalized_bindings.values()))
    body = _payload(
        project_id=project_id,
        allowed_source_ids=list(source_ids),
        expected_sources=[
            {
                "source_id": source_id,
                "lifecycle_version": 4,
                "content_hash": f"content-hash-{source_id}",
            }
            for source_id in source_ids
        ],
    )
    body["candidate_item_ids"] = list(normalized_candidates)
    body["candidate_source_bindings"] = [
        {"candidate_item_id": candidate_id, "source_id": normalized_bindings[candidate_id]}
        for candidate_id in normalized_candidates
    ]
    return parse_data_gap_compensation_request(body)


class _ScopeDb:
    def __init__(
        self,
        *,
        source_status: str = "active",
        captured_at: str = "2026-07-22T07:00:00Z",
        lifecycle_version: int = 4,
        content_hash: str = "content-hash-src-a",
    ) -> None:
        self.source_status = source_status
        self.captured_at = captured_at
        self.lifecycle_version = lifecycle_version
        self.content_hash = content_hash

    def fetchone(self, sql: str, params: tuple = ()):
        if "FROM clients" in sql:
            return {"id": "client-a", "sandbox_id": "sbx-a"}
        if "FROM sandboxes" in sql:
            return {"id": "sbx-a", "organization_id": "org-a"}
        if "FROM event_lines" in sql:
            return {"id": params[0]}
        raise AssertionError(sql)

    def fetchall(self, sql: str, params: tuple = ()):
        if "FROM source_registry" in sql:
            return [{
                "source_id": "src-a",
                "status": self.source_status,
                "lifecycle_version": self.lifecycle_version,
                "content_hash": self.content_hash,
                "capture_time": self.captured_at,
            }]
        if sql.startswith("PRAGMA table_info"):
            return []
        raise AssertionError(sql)


def test_scope_request_rejects_unknown_nested_fields_and_hashes_canonical_content() -> None:
    first = parse_data_gap_compensation_request(_payload())
    second = parse_data_gap_compensation_request(_payload())
    assert first.request_content_hash == second.request_content_hash

    malformed = _payload()
    malformed["scope_receipt"]["surprise"] = "attacker-controlled"
    with pytest.raises(DataGapCompensationContractError) as exc:
        parse_data_gap_compensation_request(malformed)
    assert exc.value.code == "INVALID_SCOPE_RECEIPT"


def test_request_hash_changes_when_authority_receipt_version_changes() -> None:
    first = parse_data_gap_compensation_request(_payload())
    changed = _payload()
    changed["scope_receipt"]["authority_receipt_version"] = "authority-v2"
    second = parse_data_gap_compensation_request(changed)
    assert first.request_content_hash != second.request_content_hash


def test_request_hash_uses_normalized_immutable_contract() -> None:
    canonical = _payload()
    padded = _payload(
        issuer_version=" issuer-v1 ",
        authority_receipt_id=" scope-receipt-001 ",
        authority_signature=" server-signature-placeholder ",
        sandbox_id=" sbx-a ",
        organization_id=" org-a ",
        client_id=" client-a ",
        actor_id=" user-a ",
        capability_id=f" {CAPABILITY_ID} ",
        allowed_source_ids=[" src-a "],
        expected_sources=[
            {
                "source_id": " src-a ",
                "lifecycle_version": 4,
                "content_hash": " content-hash-src-a ",
            }
        ],
        acl_generation=" acl-7 ",
    )
    padded["candidate_item_ids"] = [" candidate-a "]
    padded["candidate_source_bindings"] = [
        {"candidate_item_id": " candidate-a ", "source_id": " src-a "}
    ]

    assert (
        parse_data_gap_compensation_request(canonical).request_content_hash
        == parse_data_gap_compensation_request(padded).request_content_hash
    )


@pytest.mark.parametrize("field", ["candidate_item_ids", "candidate_source_bindings"])
def test_request_rejects_ids_that_collide_after_normalization(field) -> None:
    body = _payload()
    if field == "candidate_item_ids":
        body[field] = ["candidate-a", " candidate-a "]
    else:
        body["candidate_item_ids"] = ["candidate-a"]
        body[field] = [
            {"candidate_item_id": "candidate-a", "source_id": "src-a"},
            {"candidate_item_id": " candidate-a ", "source_id": "src-a"},
        ]
    with pytest.raises(DataGapCompensationContractError):
        parse_data_gap_compensation_request(body)


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        (lambda body: body["scope_receipt"].pop("expected_sources"), "INVALID_SCOPE_RECEIPT"),
        (lambda body: body.pop("candidate_source_bindings"), "INVALID_COMPENSATION_REQUEST"),
        (
            lambda body: body["candidate_source_bindings"][0].update(source_id="src-outside"),
            "CANDIDATE_SOURCE_SCOPE_MISMATCH",
        ),
    ],
)
def test_source_expectations_and_candidate_bindings_are_mandatory(mutation, code) -> None:
    body = _payload()
    mutation(body)
    with pytest.raises(DataGapCompensationContractError) as blocked:
        parse_data_gap_compensation_request(body)
    assert blocked.value.code == code


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"path_client_id": "client-b", "authenticated_actor_id": "user-a", "active_sandbox_id": "sbx-a"}, "CLIENT_SCOPE_MISMATCH"),
        ({"path_client_id": "client-a", "authenticated_actor_id": "user-b", "active_sandbox_id": "sbx-a"}, "ACTOR_SCOPE_MISMATCH"),
        ({"path_client_id": "client-a", "authenticated_actor_id": "user-a", "active_sandbox_id": "sbx-b"}, "SANDBOX_SCOPE_MISMATCH"),
    ],
)
def test_scope_claim_rejects_path_actor_or_sandbox_mismatch(kwargs, code) -> None:
    request = parse_data_gap_compensation_request(_payload())
    with pytest.raises(DataGapCompensationContractError) as exc:
        validate_current_scope_claim(_ScopeDb(), request, **kwargs)
    assert exc.value.code == code


def test_scope_claim_rejects_revoked_or_after_cutoff_sources() -> None:
    request = parse_data_gap_compensation_request(_payload())
    common = {
        "path_client_id": "client-a",
        "authenticated_actor_id": "user-a",
        "active_sandbox_id": "sbx-a",
    }
    with pytest.raises(DataGapCompensationContractError) as revoked:
        validate_current_scope_claim(_ScopeDb(source_status="revoked"), request, **common)
    assert revoked.value.code == "SOURCE_NOT_ACTIVE"

    with pytest.raises(DataGapCompensationContractError) as future:
        validate_current_scope_claim(
            _ScopeDb(captured_at="2026-07-22T09:00:00Z"), request, **common
        )
    assert future.value.code == "SOURCE_AFTER_KNOWLEDGE_CUTOFF"


def test_scope_claim_rejects_duplicate_or_conflicting_authority_rows() -> None:
    class _DuplicateSourceDb(_ScopeDb):
        def fetchall(self, sql: str, params: tuple = ()):
            if "FROM source_registry" in sql:
                active = super().fetchall(sql, params)[0]
                return [active, {**active, "status": "revoked"}]
            return super().fetchall(sql, params)

    request = parse_data_gap_compensation_request(_payload())
    with pytest.raises(DataGapCompensationContractError) as blocked:
        validate_current_scope_claim(
            _DuplicateSourceDb(),
            request,
            path_client_id="client-a",
            authenticated_actor_id="user-a",
            active_sandbox_id="sbx-a",
        )
    assert blocked.value.code == "SOURCE_AUTHORITY_AMBIGUOUS"


@pytest.mark.parametrize(
    ("db", "code"),
    [
        (_ScopeDb(lifecycle_version=5), "SOURCE_LIFECYCLE_VERSION_CHANGED"),
        (_ScopeDb(content_hash="replacement-content"), "SOURCE_CONTENT_HASH_CHANGED"),
    ],
)
def test_scope_claim_rejects_stale_source_version_or_content(db, code) -> None:
    request = parse_data_gap_compensation_request(_payload())
    with pytest.raises(DataGapCompensationContractError) as blocked:
        validate_current_scope_claim(
            db,
            request,
            path_client_id="client-a",
            authenticated_actor_id="user-a",
            active_sandbox_id="sbx-a",
        )
    assert blocked.value.code == code


def test_scope_claim_fails_closed_when_source_authority_schema_is_unavailable() -> None:
    class _BrokenSourceDb(_ScopeDb):
        def fetchall(self, sql: str, params: tuple = ()):
            if "FROM source_registry" in sql:
                raise RuntimeError("missing lifecycle authority column")
            return super().fetchall(sql, params)

    request = parse_data_gap_compensation_request(_payload())
    with pytest.raises(DataGapCompensationContractError) as blocked:
        validate_current_scope_claim(
            _BrokenSourceDb(),
            request,
            path_client_id="client-a",
            authenticated_actor_id="user-a",
            active_sandbox_id="sbx-a",
        )
    assert blocked.value.code == "SOURCE_AUTHORITY_SCHEMA_UNREADY"


class _CandidateAuthorityDb:
    def __init__(self, *candidate_ids: str, source_id: str | None = None) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.sql_log: list[str] = []
        self.conn.executescript(
            """
            CREATE TABLE intelligence_candidate_items(
                id TEXT PRIMARY KEY, scope_type TEXT, scope_id TEXT, client_id TEXT,
                data_center_ingest_event_id TEXT, title TEXT, snippet TEXT, url TEXT
            );
            CREATE TABLE documents(
                id TEXT PRIMARY KEY, client_id TEXT, origin_type TEXT, origin_id TEXT,
                lifecycle_status TEXT, is_searchable INTEGER
            );
            CREATE TABLE source_registry(
                source_id TEXT PRIMARY KEY, client_id TEXT, raw_reference TEXT, status TEXT,
                org_id TEXT, sandbox_id TEXT, lifecycle_version INTEGER,
                content_hash TEXT, capture_time TEXT
            );
            CREATE TABLE clients(id TEXT PRIMARY KEY, sandbox_id TEXT);
            CREATE TABLE sandboxes(id TEXT PRIMARY KEY, organization_id TEXT);
            CREATE TABLE event_lines(
                id TEXT PRIMARY KEY, primary_client_id TEXT, sandbox_id TEXT,
                organization_id TEXT, status TEXT
            );
            CREATE TABLE organization_memberships(
                actor_id TEXT, organization_id TEXT, sandbox_id TEXT,
                membership_status TEXT, role TEXT, acl_generation TEXT,
                PRIMARY KEY(actor_id, organization_id, sandbox_id)
            );
            CREATE TABLE organization_capability_grants(
                actor_id TEXT, organization_id TEXT, sandbox_id TEXT,
                capability_id TEXT, action_id TEXT, grant_status TEXT,
                actor_role TEXT, acl_generation TEXT, request_generation INTEGER,
                authority_receipt_id TEXT, authority_receipt_version TEXT
            );
            CREATE TABLE idempotency_keys_v25(
                key TEXT PRIMARY KEY, sandbox_id TEXT, organization_id TEXT,
                client_id TEXT, project_id TEXT, action TEXT, request_hash TEXT,
                contract_version TEXT, state TEXT, agent_run_id TEXT,
                result_json TEXT, completed_at TEXT
            );
            CREATE TABLE external_evidence_cards(
                id TEXT PRIMARY KEY, source_url TEXT, source_domain TEXT, source_tier TEXT,
                title TEXT, published_at TEXT, fact_excerpt TEXT, summary TEXT,
                tags_json TEXT, related_scope_type TEXT, related_scope_id TEXT,
                confidence REAL, status TEXT, review_note TEXT,
                linked_proposal_ids_json TEXT, created_at TEXT, updated_at TEXT,
                topic_candidate_id TEXT, client_id TEXT, data_center_ingest_event_id TEXT,
                relation_to_internal TEXT,
                related_internal_fact_id TEXT
                , source_registry_id TEXT, source_lifecycle_version INTEGER,
                organization_id TEXT, sandbox_id TEXT, acl_generation TEXT,
                knowledge_cutoff TEXT, content_hash TEXT,
                authority_receipt_id TEXT, authority_receipt_version TEXT,
                action_policy_receipt_id TEXT, action_policy_version TEXT
            );
            CREATE TABLE data_gaps(
                id TEXT PRIMARY KEY, client_id TEXT, gap_type TEXT, subject TEXT,
                internal_value TEXT, external_value TEXT,
                related_fact_ids_json TEXT, severity TEXT, suggested_action TEXT,
                status TEXT, detected_at TEXT
            );
            """
        )
        self.conn.execute("INSERT INTO clients VALUES('client-a', 'sbx-a')")
        self.conn.execute("INSERT INTO sandboxes VALUES('sbx-a', 'org-a')")
        self.conn.execute(
            "INSERT INTO organization_memberships VALUES('user-a', 'org-a', 'sbx-a', 'active', 'data_steward', 'acl-7')"
        )
        self.conn.execute(
            """INSERT INTO organization_capability_grants VALUES(
                'user-a', 'org-a', 'sbx-a', 'data-gaps.compensate',
                'data_gap_compensate', 'active', 'data_steward', 'acl-7', 3,
                'scope-receipt-001', 'authority-v1')"""
        )
        for candidate_id in candidate_ids or ("candidate-a",):
            document_id = f"doc-{candidate_id}"
            candidate_source_id = source_id or f"src-{candidate_id.rsplit('-', 1)[-1]}"
            self.conn.execute(
                "INSERT INTO intelligence_candidate_items VALUES(?, 'client', 'client-a', 'client-a', ?, ?, 'candidate text', 'https://example.org/source')",
                (candidate_id, document_id, f"title-{candidate_id}"),
            )
            self.conn.execute(
                "INSERT INTO documents VALUES(?, 'client-a', 'intelligence_candidate', ?, 'active', 1)",
                (document_id, candidate_id),
            )
            self.conn.execute(
                """INSERT OR IGNORE INTO source_registry VALUES(
                    ?, 'client-a', ?, 'active', 'org-a', 'sbx-a', 4, ?,
                    '2026-07-22T07:00:00Z')""",
                (candidate_source_id, f"v2doc_{document_id}", f"content-hash-{candidate_source_id}"),
            )

    def execute(self, sql: str, params: tuple = ()):
        self.sql_log.append(sql)
        return self.conn.execute(sql, params)

    def fetchall(self, sql: str, params: tuple = ()):
        self.sql_log.append(sql)
        return self.conn.execute(sql, params).fetchall()

    def fetchone(self, sql: str, params: tuple = ()):
        self.sql_log.append(sql)
        return self.conn.execute(sql, params).fetchone()

    def scalar(self, sql: str) -> int:
        return int(self.conn.execute(sql).fetchone()[0])

    def run_in_transaction(self, callback, mode: str = "IMMEDIATE"):
        self.conn.execute(f"BEGIN {mode}")
        try:
            result = callback(self.conn)
            self.conn.commit()
            return result
        except BaseException:
            self.conn.rollback()
            raise


def _idempotency_authority(db) -> compensator.PersistentDataGapIdempotencyAuthority:
    return compensator.PersistentDataGapIdempotencyAuthority(db)


def _harvest(db, request):
    return compensator.harvest_intelligence_for_client(
        db,
        request,
        _execution_context(),
        idempotency_authority=_idempotency_authority(db),
    )


def _pipeline(db, request):
    return compensator.run_data_gap_pipeline(
        db,
        request,
        _execution_context(),
        idempotency_authority=_idempotency_authority(db),
    )


def test_write_path_fails_closed_without_persistent_idempotency_authority() -> None:
    db = _CandidateAuthorityDb("candidate-a")

    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        compensator.harvest_intelligence_for_client(
            db, _request("candidate-a"), _execution_context()
        )

    assert blocked.value.code == "IDEMPOTENCY_AUTHORITY_UNAVAILABLE"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0


def test_arbitrary_execute_once_object_cannot_forge_a_success_receipt() -> None:
    class _ForgedAuthority:
        def execute_once(self, **_kwargs):
            return {"status": "success", "cards_written": 1, "card_ids": ["ghost"]}

    db = _CandidateAuthorityDb("candidate-a")
    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        compensator.harvest_intelligence_for_client(
            db,
            _request("candidate-a"),
            _execution_context(),
            idempotency_authority=_ForgedAuthority(),
        )
    assert blocked.value.code == "IDEMPOTENCY_AUTHORITY_UNAVAILABLE"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0


def test_idempotency_callback_surface_is_not_public() -> None:
    authority = _idempotency_authority(_CandidateAuthorityDb("candidate-a"))
    assert not hasattr(authority, "execute_once")


def test_idempotency_identity_includes_the_effective_candidate_limit() -> None:
    db = _CandidateAuthorityDb("candidate-a")
    authority = _idempotency_authority(db)
    compensator.harvest_intelligence_for_client(
        db,
        _request("candidate-a"),
        _execution_context(),
        limit=1,
        idempotency_authority=authority,
    )
    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        compensator.harvest_intelligence_for_client(
            db,
            _request("candidate-a"),
            _execution_context(),
            limit=2,
            idempotency_authority=authority,
        )
    assert blocked.value.code == "IDEMPOTENCY_KEY_CONFLICT"


def test_current_actor_membership_and_acl_generation_are_required() -> None:
    db = _CandidateAuthorityDb("candidate-a")
    db.conn.execute("DELETE FROM organization_memberships")
    with pytest.raises(DataGapCompensationContractError) as blocked:
        _harvest(db, _request("candidate-a"))
    assert blocked.value.code == "ACTOR_MEMBERSHIP_UNPROVEN"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0


@pytest.mark.parametrize(
    ("membership_status", "role", "acl_generation", "expected_code"),
    [
        ("revoked", "data_steward", "acl-7", "ACTOR_MEMBERSHIP_UNPROVEN"),
        ("active", "", "acl-7", "ACTOR_ROLE_UNPROVEN"),
        ("active", "member", "acl-7", "ACTOR_ROLE_FORBIDDEN"),
        ("active", "data_steward", "acl-8", "ACL_GENERATION_CHANGED"),
    ],
)
def test_current_actor_authority_variants_fail_closed(
    membership_status: str,
    role: str,
    acl_generation: str,
    expected_code: str,
) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    db.conn.execute(
        """UPDATE organization_memberships
              SET membership_status=?, role=?, acl_generation=?
            WHERE actor_id='user-a'""",
        (membership_status, role, acl_generation),
    )
    with pytest.raises(DataGapCompensationContractError) as blocked:
        _harvest(db, _request("candidate-a"))
    assert blocked.value.code == expected_code
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0
    assert db.scalar("SELECT COUNT(*) FROM idempotency_keys_v25") == 0


@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        ("DELETE FROM organization_capability_grants", "ACTION_POLICY_UNPROVEN"),
        (
            "UPDATE organization_capability_grants SET grant_status='revoked'",
            "ACTION_CAPABILITY_REVOKED",
        ),
        (
            "UPDATE organization_capability_grants SET capability_id='other.capability'",
            "CAPABILITY_SCOPE_MISMATCH",
        ),
        (
            "UPDATE organization_capability_grants SET request_generation=4",
            "ACTION_POLICY_GENERATION_CHANGED",
        ),
        (
            "UPDATE organization_capability_grants SET authority_receipt_version='authority-v2'",
            "ACTION_POLICY_AUTHORITY_CHANGED",
        ),
    ],
)
def test_action_level_capability_grant_is_mandatory_and_fail_closed(
    mutation: str,
    expected_code: str,
) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    db.conn.execute(mutation)
    with pytest.raises(DataGapCompensationContractError) as blocked:
        _harvest(db, _request("candidate-a"))
    assert blocked.value.code == expected_code
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0
    assert db.scalar("SELECT COUNT(*) FROM idempotency_keys_v25") == 0


@pytest.mark.parametrize("role", sorted(AUTHORIZED_DATA_GAP_ROLES))
def test_frozen_action_policy_explicitly_accepts_only_reviewed_database_roles(role: str) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    db.conn.execute("UPDATE organization_memberships SET role=?", (role,))
    db.conn.execute("UPDATE organization_capability_grants SET actor_role=?", (role,))
    result = _harvest(db, _request("candidate-a"))
    item = result["item_results"][0]
    assert item["status"] == "committed"
    assert item["action_policy_receipt_id"].startswith("dgapr_")
    assert ACTION_ID == "data_gap_compensate"
    assert ACTION_POLICY_VERSION == "DATA-GAP-ACTION-ACL-POLICY-v0.1"


def test_evidence_receipt_persists_complete_source_scope_acl_and_authority_chain() -> None:
    db = _CandidateAuthorityDb("candidate-a")
    result = _harvest(db, _request("candidate-a"))
    item = result["item_results"][0]
    row = dict(db.conn.execute(
        """SELECT source_registry_id, source_lifecycle_version, organization_id,
                  sandbox_id, acl_generation, knowledge_cutoff, content_hash,
                  authority_receipt_id, authority_receipt_version,
                  action_policy_receipt_id, action_policy_version
             FROM external_evidence_cards WHERE id=?""",
        (item["external_evidence_card_id"],),
    ).fetchone())
    assert row == {
        "source_registry_id": "src-a",
        "source_lifecycle_version": 4,
        "organization_id": "org-a",
        "sandbox_id": "sbx-a",
        "acl_generation": "acl-7",
        "knowledge_cutoff": "2026-07-22T08:00:00Z",
        "content_hash": "content-hash-src-a",
        "authority_receipt_id": "scope-receipt-001",
        "authority_receipt_version": "authority-v1",
        "action_policy_receipt_id": item["action_policy_receipt_id"],
        "action_policy_version": ACTION_POLICY_VERSION,
    }


def test_post_write_authority_tampering_is_detected_and_rolled_back() -> None:
    db = _CandidateAuthorityDb("candidate-a")
    db.conn.execute(
        """CREATE TRIGGER corrupt_data_gap_evidence_receipt
           AFTER INSERT ON external_evidence_cards
           BEGIN
             UPDATE external_evidence_cards
                SET content_hash='tampered-after-write' WHERE id=NEW.id;
           END"""
    )
    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        _harvest(db, _request("candidate-a"))
    assert blocked.value.code == "ALL_CANDIDATE_WRITES_FAILED"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0


def test_failed_operation_leaves_no_ghost_idempotency_claim_and_can_retry(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    authority = _idempotency_authority(db)
    original = compensator._EvidenceCardCreator.create
    monkeypatch.setattr(
        compensator._EvidenceCardCreator,
        "create",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("write failed")),
    )

    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        compensator.harvest_intelligence_for_client(
            db,
            _request("candidate-a"),
            _execution_context(),
            idempotency_authority=authority,
        )
    assert blocked.value.code == "ALL_CANDIDATE_WRITES_FAILED"
    assert db.scalar("SELECT COUNT(*) FROM idempotency_keys_v25") == 0
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0

    monkeypatch.setattr(compensator._EvidenceCardCreator, "create", original)
    result = compensator.harvest_intelligence_for_client(
        db,
        _request("candidate-a"),
        _execution_context(),
        idempotency_authority=authority,
    )
    assert result["status"] == "success"
    assert db.scalar("SELECT COUNT(*) FROM idempotency_keys_v25") == 1
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 1


def test_document_eligibility_change_during_write_rolls_back(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    original = compensator._EvidenceCardCreator.create

    def _write_then_revoke_document(self, *args, **kwargs):
        card_id = original(self, *args, **kwargs)
        db.execute(
            "UPDATE documents SET lifecycle_status='revoked', is_searchable=0 WHERE id='doc-candidate-a'"
        )
        return card_id

    monkeypatch.setattr(
        compensator._EvidenceCardCreator,
        "create",
        _write_then_revoke_document,
    )
    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        _harvest(db, _request("candidate-a"))
    assert blocked.value.code == "AUTHORITY_RECEIPT_CHANGED_DURING_WRITE"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0
    row = db.conn.execute(
        "SELECT lifecycle_status, is_searchable FROM documents WHERE id='doc-candidate-a'"
    ).fetchone()
    assert tuple(row) == ("active", 1)


def test_document_lineage_change_during_write_rolls_back(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    original = compensator._EvidenceCardCreator.create

    def _write_then_change_lineage(self, *args, **kwargs):
        card_id = original(self, *args, **kwargs)
        db.execute(
            "UPDATE documents SET origin_id='candidate-other' WHERE id='doc-candidate-a'"
        )
        return card_id

    monkeypatch.setattr(
        compensator._EvidenceCardCreator,
        "create",
        _write_then_change_lineage,
    )
    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        _harvest(db, _request("candidate-a"))
    assert blocked.value.code == "AUTHORITY_RECEIPT_CHANGED_DURING_WRITE"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0
    row = db.conn.execute(
        "SELECT origin_id FROM documents WHERE id='doc-candidate-a'"
    ).fetchone()
    assert row[0] == "candidate-a"


def test_same_idempotency_key_serial_replay_executes_exactly_once() -> None:
    db = _CandidateAuthorityDb("candidate-a")
    authority = _idempotency_authority(db)

    first = compensator.harvest_intelligence_for_client(
        db,
        _request("candidate-a"),
        _execution_context(),
        idempotency_authority=authority,
    )
    replay = compensator.harvest_intelligence_for_client(
        db,
        _request("candidate-a"),
        _execution_context(),
        idempotency_authority=authority,
    )

    assert replay == first
    assert authority.executions == 1
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 1


def test_completed_idempotency_replay_revalidates_current_authority() -> None:
    db = _CandidateAuthorityDb("candidate-a")
    authority = _idempotency_authority(db)

    compensator.harvest_intelligence_for_client(
        db,
        _request("candidate-a"),
        _execution_context(),
        idempotency_authority=authority,
    )
    db.conn.execute("UPDATE source_registry SET status='revoked' WHERE source_id='src-a'")

    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        compensator.harvest_intelligence_for_client(
            db,
            _request("candidate-a"),
            _execution_context(),
            idempotency_authority=authority,
        )

    assert blocked.value.code == "IDEMPOTENCY_REPLAY_AUTHORITY_CHANGED"
    assert authority.executions == 1
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 1


def test_same_idempotency_key_concurrent_replay_executes_exactly_once() -> None:
    db = _CandidateAuthorityDb("candidate-a")
    authority = _idempotency_authority(db)
    barrier = threading.Barrier(3)
    results: list[dict] = []
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            barrier.wait()
            results.append(compensator.harvest_intelligence_for_client(
                db,
                _request("candidate-a"),
                _execution_context(),
                idempotency_authority=authority,
            ))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=5)

    assert errors == []
    assert len(results) == 2
    assert results[0] == results[1]
    assert authority.executions == 1
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 1


def test_same_idempotency_key_rejects_changed_request_or_action() -> None:
    db = _CandidateAuthorityDb("candidate-a", "candidate-b")
    authority = _idempotency_authority(db)
    compensator.harvest_intelligence_for_client(
        db,
        _request("candidate-a"),
        _execution_context(),
        idempotency_authority=authority,
    )

    with pytest.raises(compensator.DataGapCompensationError) as changed_request:
        compensator.harvest_intelligence_for_client(
            db,
            _request("candidate-b"),
            _execution_context(),
            idempotency_authority=authority,
        )
    assert changed_request.value.code == "IDEMPOTENCY_KEY_CONFLICT"

    with pytest.raises(compensator.DataGapCompensationError) as changed_action:
        compensator.run_data_gap_pipeline(
            db,
            _request("candidate-a"),
            _execution_context(),
            idempotency_authority=authority,
        )
    assert changed_action.value.code == "IDEMPOTENCY_KEY_CONFLICT"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 1


def test_business_logic_uses_an_independent_persistence_api() -> None:
    db = _CandidateAuthorityDb("candidate-a")
    creator = compensator.DataGapEvidenceStore(db)

    for forbidden in ("execute", "commit", "rollback", "savepoint", "connection", "conn"):
        assert not hasattr(creator, forbidden)
    assert creator.__class__.__module__ == "app.services.data_gap_evidence_store"
    assert compensator._EvidenceCardCreator is compensator.DataGapEvidenceStore


def test_authority_change_during_write_rolls_back_entire_transaction(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    authority = _idempotency_authority(db)
    original = compensator._EvidenceCardCreator.create

    def _write_then_revoke(self, *args, **kwargs):
        card_id = original(self, *args, **kwargs)
        db.execute("UPDATE source_registry SET status='revoked' WHERE source_id='src-a'")
        return card_id

    monkeypatch.setattr(compensator._EvidenceCardCreator, "create", _write_then_revoke)
    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        compensator.harvest_intelligence_for_client(
            db,
            _request("candidate-a"),
            _execution_context(),
            idempotency_authority=authority,
        )

    assert blocked.value.code == "AUTHORITY_RECEIPT_CHANGED_DURING_WRITE"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0
    assert db.conn.execute(
        "SELECT status FROM source_registry WHERE source_id='src-a'"
    ).fetchone()[0] == "active"


def test_harvest_uses_database_authority_and_never_customer_name_like() -> None:
    db = _CandidateAuthorityDb("candidate-a")
    result = _harvest(db, _request("candidate-a"))
    assert result["status"] == "success"
    assert result["cards_written"] == 1
    authority_sql = next(sql for sql in db.sql_log if "intelligence_candidate_items" in sql)
    assert " LIKE " not in authority_sql.upper()
    assert "JOIN documents" in authority_sql
    assert "JOIN source_registry" in authority_sql
    assert result["item_results"][0]["source_id"] == "src-a"


def test_legacy_project_module_cannot_impersonate_event_line(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    monkeypatch.setattr(compensator._EvidenceCardCreator, "create", lambda *_args, **_kwargs: "must-not-write")
    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        db.conn.execute("INSERT INTO event_lines VALUES('event-line-a', 'client-a', 'sbx-a', 'org-a', 'active')")
        _harvest(db, _request("candidate-a", project_id="event-line-a"))
    assert blocked.value.code == "EVENT_LINE_CANDIDATE_RELATION_UNAVAILABLE"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0


def test_harvest_rejects_candidate_source_claim_that_disagrees_with_database() -> None:
    db = _CandidateAuthorityDb("candidate-a", source_id="src-a")
    request = _request("candidate-a", bindings={"candidate-a": "src-other"})
    with pytest.raises(DataGapCompensationContractError) as blocked:
        _harvest(db, request)
    assert blocked.value.code == "SOURCE_SCOPE_UNPROVEN"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0


def test_query_failure_and_all_write_failure_are_not_reported_as_empty_or_success(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    db.conn.execute("DROP TABLE documents")
    with pytest.raises(DataGapCompensationContractError) as query_failure:
        _harvest(db, _request("candidate-a"))
    assert query_failure.value.code == "CANDIDATE_LINEAGE_SCHEMA_UNREADY"

    db = _CandidateAuthorityDb("candidate-a")
    monkeypatch.setattr(compensator._EvidenceCardCreator, "create", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("write failed")))
    with pytest.raises(compensator.DataGapCompensationError) as all_failed:
        _harvest(db, _request("candidate-a"))
    assert all_failed.value.code == "ALL_CANDIDATE_WRITES_FAILED"
    assert all_failed.value.item_results[0]["status"] == "failed"


def test_writer_return_without_persisted_row_is_never_counted_as_success(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    monkeypatch.setattr(
        compensator._EvidenceCardCreator,
        "create",
        lambda *_args, **_kwargs: "eec-ghost",
    )

    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        _harvest(db, _request("candidate-a"))

    assert blocked.value.code == "ALL_CANDIDATE_WRITES_FAILED"
    assert blocked.value.item_results == [
        {
            "candidate_item_id": "candidate-a",
            "source_id": "src-a",
            "status": "failed",
            "reason": "EXTERNAL_EVIDENCE_WRITE_FAILED",
        }
    ]
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0


def test_gap_detection_authority_query_failure_is_not_reported_as_success() -> None:
    class _BrokenDetectionDb:
        def fetchall(self, _sql: str, _params: tuple = ()):
            raise RuntimeError("authority query unavailable")

    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        compensator.detect_data_gaps(_BrokenDetectionDb(), "client-a")
    assert blocked.value.code == "DATA_GAP_DETECTION_QUERY_FAILED"


def _one_gap() -> list[compensator.DataGap]:
    return [
        compensator.DataGap(
            gap_type="no_external_evidence",
            subject="测试主题",
            severity="low",
            suggested_action="补证",
        )
    ]


def test_pipeline_rolls_back_gap_when_all_candidate_writes_fail(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    monkeypatch.setattr(compensator, "detect_data_gaps", lambda *_args: _one_gap())

    monkeypatch.setattr(
        compensator._EvidenceCardCreator,
        "create",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("write failed")),
    )
    with pytest.raises(compensator.DataGapCompensationError):
        _pipeline(db, _request("candidate-a"))
    assert db.scalar("SELECT COUNT(*) FROM data_gaps") == 0


def test_pipeline_commits_truthful_partial_result_in_one_transaction(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a", "candidate-b")
    monkeypatch.setattr(compensator, "detect_data_gaps", lambda *_args: _one_gap())
    original_writer = compensator._EvidenceCardCreator.create

    def _write_then_raise(self, item, command):
        card_id = original_writer(self, item, command)
        if item.title.endswith("candidate-b"):
            raise RuntimeError("failed after insert")
        return card_id

    monkeypatch.setattr(compensator._EvidenceCardCreator, "create", _write_then_raise)
    result = _pipeline(db, _request("candidate-a", "candidate-b"))
    assert result["status"] == "partial"
    assert result["external_harvest"]["cards_written"] == 1
    assert result["external_harvest"]["cards_failed"] == 1
    assert db.scalar("SELECT COUNT(*) FROM data_gaps") == 1
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 1
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards WHERE title LIKE '%candidate-b'") == 0


def test_pipeline_revalidates_full_authority_inside_begin_immediate(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    monkeypatch.setattr(compensator, "detect_data_gaps", lambda *_args: [])
    observed: list[bool] = []
    original = compensator.capture_current_write_authority

    def _observe(target_db, request, **kwargs):
        observed.append(target_db.conn.in_transaction)
        return original(target_db, request, **kwargs)

    monkeypatch.setattr(compensator, "capture_current_write_authority", _observe)
    _pipeline(db, _request("candidate-a"))
    assert observed == [True, True]


def test_writer_old_id_or_zero_new_rows_is_never_success(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    monkeypatch.setattr(compensator, "detect_data_gaps", lambda *_args: [])
    monkeypatch.setattr(
        compensator._EvidenceCardCreator,
        "create",
        lambda *_args, **_kwargs: "eec-old",
    )
    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        _pipeline(db, _request("candidate-a"))
    assert blocked.value.code == "ALL_CANDIDATE_WRITES_FAILED"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0


def test_writer_cannot_commit_through_narrow_capability(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    monkeypatch.setattr(compensator, "detect_data_gaps", lambda *_args: [])

    def _commit(target_db, *_args, **_kwargs):
        target_db.execute("COMMIT")
        return "must-not-succeed"

    monkeypatch.setattr(compensator._EvidenceCardCreator, "create", _commit)
    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        _pipeline(db, _request("candidate-a"))
    assert blocked.value.code == "ALL_CANDIDATE_WRITES_FAILED"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0


def test_writer_cannot_hide_multiple_physical_inserts(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    monkeypatch.setattr(compensator, "detect_data_gaps", lambda *_args: [])
    original = compensator._EvidenceCardCreator.create

    def _write_twice(self, item, command):
        expected = original(self, item, command)
        original(
            self,
            item,
            compensator.DataGapEvidenceCommand(
                **{**command.__dict__, "expected_card_id": "eec-unexpected-extra"}
            ),
        )
        return expected

    monkeypatch.setattr(compensator._EvidenceCardCreator, "create", _write_twice)
    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        _pipeline(db, _request("candidate-a"))
    assert blocked.value.code == "ALL_CANDIDATE_WRITES_FAILED"
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 0


def test_raw_connection_commit_is_detected_and_never_reported_success(monkeypatch) -> None:
    db = _CandidateAuthorityDb("candidate-a")
    monkeypatch.setattr(compensator, "detect_data_gaps", lambda *_args: [])
    original = compensator._EvidenceCardCreator.create

    def _escape_and_commit(self, item, command):
        card_id = original(self, item, command)
        db.conn.commit()  # simulates malicious code bypassing the narrow capability
        return card_id

    monkeypatch.setattr(compensator._EvidenceCardCreator, "create", _escape_and_commit)
    with pytest.raises(compensator.DataGapCompensationError) as blocked:
        _pipeline(db, _request("candidate-a"))
    assert blocked.value.code == "TRANSACTION_BOUNDARY_BROKEN"
    # The raw commit is physically irreversible.  This is why the public route
    # remains blocked until trusted-writer isolation and the ledger schema exist.
    assert db.scalar("SELECT COUNT(*) FROM external_evidence_cards") == 1


def test_service_has_no_legacy_sequence_or_mapping_entrypoint() -> None:
    db = _CandidateAuthorityDb("candidate-a")
    with pytest.raises(TypeError):
        compensator.harvest_intelligence_for_client(  # type: ignore[call-arg]
            db, "client-a", candidate_item_ids=["candidate-a"]
        )
    with pytest.raises(TypeError):
        compensator.run_data_gap_pipeline(  # type: ignore[call-arg]
            db, "client-a", candidate_item_ids=["candidate-a"]
        )


def test_physical_prerequisite_check_is_read_only_and_reports_missing_columns() -> None:
    db = _ScopeDb()
    missing = missing_physical_prerequisites(db)
    assert "idempotency_keys_v25.request_hash" in missing
    assert "external_evidence_cards.source_registry_id" in missing


def test_request_time_ddl_was_removed_from_business_functions() -> None:
    source = open(compensator.__file__, "r", encoding="utf-8").read()
    business_section = source[source.index("def persist_data_gap") :]
    assert "ensure_external_evidence_schema(db)" not in business_section
    assert "LIKE ?" not in business_section
