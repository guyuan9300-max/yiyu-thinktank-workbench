from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.services.docqa_action_authority_ledger import (
    ActionExchange,
    DocQaActionAuthorityLedger,
    DocQaActionLedgerError,
    RUN004_CAPTURED_STAGE_ORDER,
    RUN004_STAGE_SEQUENCE,
)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _exchange(**overrides: object) -> ActionExchange:
    values: dict[str, object] = {
        "runtime_run_id": "lab-run-000001",
        "chain_id": "cycle004-run004-docqa-lifecycle",
        "stage_id": "DOCQA-LC-S02-IMPORT-V1",
        "sequence_no": 2,
        "ui_action_id": "ui-action-000001",
        "api_request_id": "api-request-000001",
        "method": "POST",
        "canonical_path": "/api/v1/imports",
        "status_code": 200,
        "request_sha256": _sha("request"),
        "response_sha256": _sha("response"),
        "sandbox_id": "sbx-lab-000001",
        "organization_id": "org-lab-000001",
        "client_id": "client-lab-000001",
        "actor_id": "actor-lab-000001",
        "outcome": "accepted",
        "authority_refs": {"import_id": "import-000001"},
    }
    values.update(overrides)
    return ActionExchange(**values)


@pytest.fixture()
def ledger(tmp_path: Path) -> DocQaActionAuthorityLedger:
    business_dir = tmp_path / "business"
    business_dir.mkdir()
    business_db = business_dir / "app.db"
    business_db.touch()
    instance = DocQaActionAuthorityLedger(
        tmp_path / "evidence",
        business_db_path=business_db,
    )
    try:
        yield instance
    finally:
        instance.close()


def test_appends_multiple_real_http_exchanges_to_one_ui_action(
    ledger: DocQaActionAuthorityLedger,
) -> None:
    first = ledger.append(_exchange())
    second = ledger.append(
        _exchange(
            api_request_id="api-request-000002",
            canonical_path="/api/v1/imports/import-000001",
            method="GET",
            outcome="committed",
            response_sha256=_sha("poll-response"),
        )
    )

    assert first["sequenceNo"] == 2
    assert second["exchangeOrdinal"] == 2
    assert second["previousReceiptHash"] == first["receiptHash"]
    rows = ledger.read_chain("lab-run-000001", "cycle004-run004-docqa-lifecycle")
    assert len(rows) == 2
    assert rows[0]["authority_refs_json"] == '{"import_id":"import-000001"}'


def test_next_stage_must_be_monotonic_and_hash_chained(
    ledger: DocQaActionAuthorityLedger,
) -> None:
    first = ledger.append(_exchange())
    second = ledger.append(
        _exchange(
            stage_id="DOCQA-LC-S04-OPEN-V1-ORIGINAL",
            sequence_no=4,
            ui_action_id="ui-action-000002",
            api_request_id="api-request-000002",
            method="GET",
            canonical_path="/api/v1/clients/client-lab-000001/documents",
            outcome="committed",
        )
    )
    assert second["previousReceiptHash"] == first["receiptHash"]
    verified = ledger.verify_chain(
        "lab-run-000001",
        "cycle004-run004-docqa-lifecycle",
    )
    assert verified["recordCount"] == 2
    assert verified["rootHash"] == second["receiptHash"]


def test_verify_chain_detects_persisted_row_tampering(
    ledger: DocQaActionAuthorityLedger,
) -> None:
    ledger.append(_exchange())
    ledger._conn.execute(  # test-only corruption simulates an edited evidence DB
        "UPDATE action_exchanges SET status_code=201"
    )
    ledger._conn.commit()
    with pytest.raises(DocQaActionLedgerError, match="摘要"):
        ledger.verify_chain(
            "lab-run-000001",
            "cycle004-run004-docqa-lifecycle",
        )


@pytest.mark.parametrize("sequence_no", [0, 1, 9])
def test_rejects_stage_sequence_mismatch(
    ledger: DocQaActionAuthorityLedger,
    sequence_no: int,
) -> None:
    with pytest.raises(DocQaActionLedgerError):
        ledger.append(_exchange(sequence_no=sequence_no))


def test_rejects_same_sequence_with_different_action(
    ledger: DocQaActionAuthorityLedger,
) -> None:
    ledger.append(_exchange())
    with pytest.raises(DocQaActionLedgerError, match="同一序号"):
        ledger.append(
            _exchange(
                ui_action_id="ui-action-evil-000002",
                api_request_id="api-request-000002",
            )
        )


def test_rejects_replayed_api_request_id(
    ledger: DocQaActionAuthorityLedger,
) -> None:
    ledger.append(_exchange())
    with pytest.raises(Exception):
        ledger.append(
            _exchange(
                stage_id="DOCQA-LC-S04-OPEN-V1-ORIGINAL",
                sequence_no=4,
                ui_action_id="ui-action-000002",
            )
        )


def test_rejects_reusing_one_ui_action_id_across_stages(
    ledger: DocQaActionAuthorityLedger,
) -> None:
    ledger.append(_exchange())
    with pytest.raises(DocQaActionLedgerError, match="跨阶段"):
        ledger.append(
            _exchange(
                stage_id="DOCQA-LC-S04-OPEN-V1-ORIGINAL",
                sequence_no=4,
                api_request_id="api-request-000002",
            )
        )


def test_partial_hash_chain_is_not_a_complete_run(
    ledger: DocQaActionAuthorityLedger,
) -> None:
    first = ledger.append(_exchange())
    integrity = ledger.verify_chain(
        "lab-run-000001",
        "cycle004-run004-docqa-lifecycle",
    )
    assert integrity["rootHash"] == first["receiptHash"]
    assert integrity["complete"] is False
    with pytest.raises(DocQaActionLedgerError, match="全部服务器阶段"):
        ledger.verify_complete_chain(
            "lab-run-000001",
            "cycle004-run004-docqa-lifecycle",
            expected_record_count=len(RUN004_CAPTURED_STAGE_ORDER),
            expected_root_hash=first["receiptHash"],
        )


def test_complete_chain_requires_externally_frozen_count_and_root(
    ledger: DocQaActionAuthorityLedger,
) -> None:
    last: dict[str, object] | None = None
    for index, stage_id in enumerate(RUN004_CAPTURED_STAGE_ORDER, start=1):
        last = ledger.append(
            _exchange(
                stage_id=stage_id,
                sequence_no=RUN004_STAGE_SEQUENCE[stage_id],
                ui_action_id=f"ui-action-{index:06d}",
                api_request_id=f"api-request-{index:06d}",
            )
        )
    assert last is not None
    verified = ledger.verify_complete_chain(
        "lab-run-000001",
        "cycle004-run004-docqa-lifecycle",
        expected_record_count=len(RUN004_CAPTURED_STAGE_ORDER),
        expected_root_hash=str(last["receiptHash"]),
    )
    assert verified["complete"] is True
    with pytest.raises(DocQaActionLedgerError, match="记录数"):
        ledger.verify_complete_chain(
            "lab-run-000001",
            "cycle004-run004-docqa-lifecycle",
            expected_record_count=len(RUN004_CAPTURED_STAGE_ORDER) + 1,
            expected_root_hash=str(last["receiptHash"]),
        )
    with pytest.raises(DocQaActionLedgerError, match="根摘要"):
        ledger.verify_complete_chain(
            "lab-run-000001",
            "cycle004-run004-docqa-lifecycle",
            expected_record_count=len(RUN004_CAPTURED_STAGE_ORDER),
            expected_root_hash=_sha("attacker-root"),
        )


def test_rejects_starting_from_late_action_or_skipping_action_stage(
    ledger: DocQaActionAuthorityLedger,
) -> None:
    with pytest.raises(DocQaActionLedgerError, match="首个"):
        ledger.append(
            _exchange(
                stage_id="DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2",
                sequence_no=20,
            )
        )
    ledger.append(_exchange())
    with pytest.raises(DocQaActionLedgerError, match="跳跃"):
        ledger.append(
            _exchange(
                stage_id="DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2",
                sequence_no=20,
                ui_action_id="ui-action-000002",
                api_request_id="api-request-000002",
            )
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("canonical_path", "https://example.invalid/api/v1/imports"),
        ("canonical_path", "/api/v1/imports?client=other"),
        ("method", "TRACE"),
        ("outcome", "success"),
        ("request_sha256", "not-a-hash"),
        ("client_id", "../shared-dev"),
    ],
)
def test_rejects_untrusted_or_ambiguous_exchange_fields(
    ledger: DocQaActionAuthorityLedger,
    field: str,
    value: object,
) -> None:
    with pytest.raises(DocQaActionLedgerError):
        ledger.append(_exchange(**{field: value}))


def test_refuses_to_reuse_business_database_path(tmp_path: Path) -> None:
    business_dir = tmp_path / "business"
    business_dir.mkdir()
    business_db = business_dir / "docqa-action-authority-ledger.sqlite3"
    business_db.touch()
    with pytest.raises(DocQaActionLedgerError, match="复用业务数据库"):
        DocQaActionAuthorityLedger(
            business_dir,
            business_db_path=business_db,
        )


def test_refuses_to_place_evidence_ledger_next_to_business_database(
    tmp_path: Path,
) -> None:
    business_dir = tmp_path / "business"
    business_dir.mkdir()
    business_db = business_dir / "app.db"
    business_db.touch()
    with pytest.raises(DocQaActionLedgerError, match="独立证据目录"):
        DocQaActionAuthorityLedger(
            business_dir,
            business_db_path=business_db,
        )
