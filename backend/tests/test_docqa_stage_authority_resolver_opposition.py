from __future__ import annotations

from pathlib import Path

import pytest

from test_docqa_stage_authority_resolver import (
    FakeActionLedger,
    FakeDb,
    _action_exchange,
    _attempt_row,
    _authority,
    _client_row,
    _document_receipt,
    _install_authority,
    _install_issuer,
    _lifecycle_db,
    _lifecycle_exchange,
)


@pytest.mark.parametrize(
    ("query_items", "body"),
    [
        ([("requestId", "req-safe-0001"), ("serverState", "{}")], b""),
        ([("requestId", "req-safe-0001"), ("serverAuthoritative", "true")], b""),
        ([("requestId", "req-safe-0001"), ("clientId", "client-attacker")], b""),
        ([("requestId", "req-safe-0001"), ("requestId", "req-replay-0002")], b""),
        ([("requestId", "req-safe-0001")], b'{"serverState":{}}'),
        ([], b""),
    ],
)
def test_http_input_never_accepts_browser_claimed_authority(
    query_items: list[tuple[str, str]],
    body: bytes,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        validate_docqa_stage_authority_http_request,
    )

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        validate_docqa_stage_authority_http_request(
            query_items=query_items,
            body=body,
        )
    assert error.value.code == "DOCQA_STAGE_HTTP_INPUT_INVALID"


def test_non_lab_mode_is_rejected_before_database_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    monkeypatch.delenv("YIYU_LAB_MODE", raising=False)
    db = FakeDb()
    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            db,
            stage_id="DOCQA-LC-S01-OPEN-CLIENT",
            api_request_id="req-non-lab-0001",
        )
    assert error.value.code == "DOCQA_STAGE_ROUTE_NOT_AVAILABLE"
    assert db.transaction_modes == []


def test_invalid_request_id_is_rejected_before_database_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    db = FakeDb()
    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            db,
            stage_id="DOCQA-LC-S01-OPEN-CLIENT",
            api_request_id="../../server-state",
        )
    assert error.value.code == "DOCQA_STAGE_REQUEST_ID_INVALID"
    assert db.transaction_modes == []


def test_scope_row_must_match_all_fixed_identity_slots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    row = _client_row(authority)
    row["organization_id"] = "org-attacker"
    db = FakeDb(client_rows=[row])

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            db,
            stage_id="DOCQA-LC-S01-OPEN-CLIENT",
            api_request_id="req-wrong-scope-0001",
        )
    assert error.value.code == "DOCQA_STAGE_SCOPE_NOT_AUTHORITATIVE"


def test_ambiguous_scope_rows_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    row = _client_row(authority)

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            FakeDb(client_rows=[row, dict(row)]),
            stage_id="DOCQA-LC-S01-OPEN-CLIENT",
            api_request_id="req-ambiguous-scope-0001",
        )
    assert error.value.code == "DOCQA_STAGE_SCOPE_NOT_AUTHORITATIVE"


def test_activation_attempt_must_be_unique_and_exactly_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    attempt = _attempt_row(authority, version=1)

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            FakeDb(attempt_rows=[attempt, dict(attempt)]),
            stage_id="DOCQA-LC-S03-WAIT-V1-ACTIVE",
            api_request_id="lab-observe-activation-v1",
            causal_api_request_id="lab-api-1234567890abcdef1234567890abcdef",
            action_ledger=FakeActionLedger(_action_exchange(authority)),
        )
    assert error.value.code == "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS"


def test_activation_never_selects_an_arbitrary_chunk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    db = FakeDb(
        attempt_rows=[_attempt_row(authority, version=1)],
        chunk_rows=[{"id": "chunk-a"}, {"id": "chunk-b"}],
    )

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            db,
            stage_id="DOCQA-LC-S03-WAIT-V1-ACTIVE",
            api_request_id="lab-observe-activation-v1",
            causal_api_request_id="lab-api-1234567890abcdef1234567890abcdef",
            action_ledger=FakeActionLedger(_action_exchange(authority)),
        )
    assert error.value.code == "DOCQA_STAGE_EVIDENCE_AMBIGUOUS"


@pytest.mark.parametrize(
    ("stage_id", "lifecycle_version"),
    [
        ("DOCQA-LC-S03-WAIT-V1-ACTIVE", 3),
        ("DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE", 1),
        ("DOCQA-LC-S21-WAIT-V2-ACTIVE", 3),
    ],
)
def test_lifecycle_generation_cannot_be_replayed_as_another_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage_id: str,
    lifecycle_version: int,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    version = 2 if "V2" in stage_id else 1
    is_restored = stage_id == "DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE"
    db = (
        _lifecycle_db(authority, restored=True)
        if is_restored
        else FakeDb(
            attempt_rows=[_attempt_row(authority, version=version)],
            chunk_rows=[{"id": f"chunk-v{version}"}],
        )
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_document_authority_receipt",
        lambda *_args, **_kwargs: _document_receipt(
            authority,
            version=version,
            lifecycle_version=lifecycle_version,
        ),
    )

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            db,
            stage_id=stage_id,
            api_request_id=(
                "lab-observe-activation-v1"
                if stage_id == "DOCQA-LC-S03-WAIT-V1-ACTIVE"
                else "req-replayed-generation-0001"
            ),
            causal_api_request_id=(
                "lab-api-1234567890abcdef1234567890abcdef"
                if stage_id == "DOCQA-LC-S03-WAIT-V1-ACTIVE"
                else (
                    "request-restore-v1-document"
                    if is_restored
                    else None
                )
            ),
            action_ledger=(
                FakeActionLedger(_action_exchange(authority))
                if stage_id == "DOCQA-LC-S03-WAIT-V1-ACTIVE"
                else (
                    FakeActionLedger(
                        _lifecycle_exchange(
                            authority,
                            stage=13,
                            request_id="request-restore-v1-document",
                        )
                    )
                    if is_restored
                    else None
                )
            ),
        )
    assert error.value.code == "DOCQA_STAGE_LIFECYCLE_GENERATION_MISMATCH"


def test_s02_requires_a_server_captured_accepted_import_exchange(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    request_id = "lab-api-1234567890abcdef1234567890abcdef"

    for ledger in (None, FakeActionLedger(None)):
        with pytest.raises(DocQaStageAuthorityResolutionError) as error:
            resolve_docqa_stage_authority_response(
                FakeDb(),
                stage_id="DOCQA-LC-S02-IMPORT-V1",
                api_request_id=request_id,
                action_ledger=ledger,
            )
        assert error.value.code == "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE"


@pytest.mark.parametrize(
    ("slot", "value"),
    [
        ("stage_id", "DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2"),
        ("method", "GET"),
        ("canonical_path", "/api/v1/imports/forged"),
        ("status_code", 500),
        ("outcome", "failed"),
        ("client_id", "client-attacker"),
        ("response_sha256", "not-a-sha"),
        ("authority_refs_json", "{}"),
    ],
)
def test_s02_rejects_forged_or_incomplete_action_exchange(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slot: str,
    value: object,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    exchange = _action_exchange(authority)
    exchange[slot] = value

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            FakeDb(),
            stage_id="DOCQA-LC-S02-IMPORT-V1",
            api_request_id=str(exchange["api_request_id"]),
            action_ledger=FakeActionLedger(exchange),
        )
    assert error.value.code == "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE"


def test_s03_must_join_the_exact_s02_import_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    attempt = _attempt_row(authority, version=1)
    attempt["import_id"] = "import-different-command"

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            FakeDb(
                attempt_rows=[attempt],
                chunk_rows=[{"id": "chunk-v1"}],
            ),
            stage_id="DOCQA-LC-S03-WAIT-V1-ACTIVE",
            api_request_id="lab-observe-activation-v1",
            causal_api_request_id="lab-api-1234567890abcdef1234567890abcdef",
            action_ledger=FakeActionLedger(_action_exchange(authority)),
        )
    assert error.value.code == "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS"


@pytest.mark.parametrize(
    "causal_api_request_id",
    [None, "lab-observe-activation-v1"],
)
def test_s03_rejects_missing_or_current_observation_as_s02_predecessor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    causal_api_request_id: str | None,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            FakeDb(),
            stage_id="DOCQA-LC-S03-WAIT-V1-ACTIVE",
            api_request_id="lab-observe-activation-v1",
            causal_api_request_id=causal_api_request_id,
            action_ledger=FakeActionLedger(_action_exchange(authority)),
        )

    assert error.value.code == "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE"
