from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.services.docqa_stage_observation_permit import (
    DocQaStageObservationPermitAuthority,
    DocQaStageObservationPermitError,
    OBSERVATION_PERMIT_CONTRACT_ID,
    validate_observation_permit_http_request,
)
from app.services.lab_runtime_authority import LabRuntimeAuthority


def _authority(tmp_path: Path, *, run_id: str) -> LabRuntimeAuthority:
    directories = [
        tmp_path / "workbench",
        tmp_path / "cloud",
        tmp_path / "evidence",
        tmp_path / "fixtures",
    ]
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
    fixture_manifest = directories[3] / "manifest.json"
    fixture_manifest.write_text("{}\n", encoding="utf-8")
    return LabRuntimeAuthority(
        experiment_id="cycle004-run004",
        run_namespace="cycle004_run004",
        runtime_run_id=run_id,
        workbench_data_dir=str(directories[0].resolve()),
        cloud_data_dir=str(directories[1].resolve()),
        evidence_dir=str(directories[2].resolve()),
        synthetic_fixture_root=str(directories[3].resolve()),
        synthetic_fixture_manifest_path=str(fixture_manifest.resolve()),
        synthetic_fixture_manifest_sha256="a" * 64,
        supervisor_lease_path=str(
            (directories[2] / "supervisor-lease.json").resolve()
        ),
        supervisor_lease_token_sha256="b" * 64,
        external_models_enabled=False,
        locked_domains=("tasks",),
        binding_sha256="c" * 64,
    )


def _service(
    authority: LabRuntimeAuthority,
    *,
    clock: list[float] | None = None,
) -> DocQaStageObservationPermitAuthority:
    clock = clock if clock is not None else [100.0]
    return DocQaStageObservationPermitAuthority(
        authority,
        ttl_seconds=10,
        authority_loader=lambda: authority,
        monotonic_clock=lambda: clock[0],
        utcnow=lambda: datetime(2026, 7, 23, tzinfo=timezone.utc),
    )


def test_server_owns_first_stage_run_chain_and_request_id(tmp_path: Path) -> None:
    authority = _authority(
        tmp_path,
        run_id="12345678-1234-1234-1234-123456789abc",
    )
    service = _service(authority)

    issued = service.issue_next()

    assert issued.contract_id == OBSERVATION_PERMIT_CONTRACT_ID
    assert issued.runtime_run_id == authority.runtime_run_id
    assert issued.chain_id == "cycle004-run004-docqa-lifecycle"
    assert issued.stage_id == "DOCQA-LC-S01-OPEN-CLIENT"
    assert issued.stage_ordinal == 1
    assert issued.observation_request_id.startswith("lab-observe-")
    assert len(issued.permit_token) >= 32

    consumed = service.consume(
        stage_id=issued.stage_id,
        permit_token=issued.permit_token,
    )
    assert consumed.observation_request_id == issued.observation_request_id
    assert service.next_stage_id == "DOCQA-LC-S02-IMPORT-V1"


def test_action_authorization_is_repeatable_and_does_not_consume(
    tmp_path: Path,
) -> None:
    authority = _authority(
        tmp_path,
        run_id="12345678-1234-1234-1234-123456789abc",
    )
    service = _service(authority)
    issued = service.issue_next()

    first = service.authorize_action(
        stage_id=issued.stage_id,
        permit_token=issued.permit_token,
    )
    second = service.authorize_action(
        stage_id=issued.stage_id,
        permit_token=issued.permit_token,
    )

    assert first == second
    assert first.observation_request_id == issued.observation_request_id
    assert service.next_stage_id == issued.stage_id

    consumed = service.consume(
        stage_id=issued.stage_id,
        permit_token=issued.permit_token,
    )
    assert consumed == first
    assert service.next_stage_id == "DOCQA-LC-S02-IMPORT-V1"


def test_wait_stage_carries_preceding_action_request_id_not_its_own(
    tmp_path: Path,
) -> None:
    authority = _authority(
        tmp_path,
        run_id="12345678-1234-1234-1234-123456789abc",
    )
    service = _service(authority)

    stage_one = service.issue_next()
    service.consume(
        stage_id=stage_one.stage_id,
        permit_token=stage_one.permit_token,
    )
    import_action = service.issue_next()
    service.consume(
        stage_id=import_action.stage_id,
        permit_token=import_action.permit_token,
    )
    wait_stage = service.issue_next()
    seen = []

    service.consume_after_success(
        stage_id=wait_stage.stage_id,
        permit_token=wait_stage.permit_token,
        operation=lambda binding: seen.append(binding),
    )

    assert wait_stage.stage_id == "DOCQA-LC-S03-WAIT-V1-ACTIVE"
    assert len(seen) == 1
    assert seen[0].observation_request_id == wait_stage.observation_request_id
    assert (
        seen[0].causal_action_request_id
        == import_action.observation_request_id
    )
    assert seen[0].causal_action_request_id != seen[0].observation_request_id


def test_browser_cannot_skip_the_server_selected_next_stage(
    tmp_path: Path,
) -> None:
    authority = _authority(
        tmp_path,
        run_id="12345678-1234-1234-1234-123456789abc",
    )
    service = _service(authority)
    issued = service.issue_next()

    with pytest.raises(
        DocQaStageObservationPermitError,
        match="不是服务器冻结的下一阶段",
    ) as exc_info:
        service.consume(
            stage_id="DOCQA-LC-S02-IMPORT-V1",
            permit_token=issued.permit_token,
        )
    assert exc_info.value.code == "DOCQA_OBSERVATION_STAGE_OUT_OF_ORDER"
    assert service.next_stage_id == "DOCQA-LC-S01-OPEN-CLIENT"


def test_consumed_token_cannot_be_replayed(tmp_path: Path) -> None:
    authority = _authority(
        tmp_path,
        run_id="12345678-1234-1234-1234-123456789abc",
    )
    service = _service(authority)
    issued = service.issue_next()
    service.consume(stage_id=issued.stage_id, permit_token=issued.permit_token)

    with pytest.raises(
        DocQaStageObservationPermitError,
        match="禁止重放",
    ) as exc_info:
        service.consume(stage_id=issued.stage_id, permit_token=issued.permit_token)
    assert exc_info.value.code == "DOCQA_OBSERVATION_PERMIT_REPLAYED"


def test_token_is_bound_to_one_runtime_instance(tmp_path: Path) -> None:
    authority_a = _authority(
        tmp_path / "a",
        run_id="12345678-1234-1234-1234-123456789abc",
    )
    authority_b = _authority(
        tmp_path / "b",
        run_id="abcdefab-cdef-abcd-efab-cdefabcdefab",
    )
    service_a = _service(authority_a)
    service_b = _service(authority_b)
    issued_a = service_a.issue_next()
    service_b.issue_next()

    with pytest.raises(DocQaStageObservationPermitError) as exc_info:
        service_b.consume(
            stage_id=issued_a.stage_id,
            permit_token=issued_a.permit_token,
        )
    assert exc_info.value.code == "DOCQA_OBSERVATION_PERMIT_INVALID"
    assert service_b.next_stage_id == "DOCQA-LC-S01-OPEN-CLIENT"


def test_expired_token_fails_without_advancing_and_can_be_reissued(
    tmp_path: Path,
) -> None:
    authority = _authority(
        tmp_path,
        run_id="12345678-1234-1234-1234-123456789abc",
    )
    clock = [100.0]
    service = _service(authority, clock=clock)
    expired = service.issue_next()
    clock[0] = 110.0

    with pytest.raises(DocQaStageObservationPermitError) as exc_info:
        service.consume(
            stage_id=expired.stage_id,
            permit_token=expired.permit_token,
        )
    assert exc_info.value.code == "DOCQA_OBSERVATION_PERMIT_EXPIRED"
    assert service.next_stage_id == "DOCQA-LC-S01-OPEN-CLIENT"

    replacement = service.issue_next()
    assert replacement.stage_id == expired.stage_id
    assert replacement.permit_token != expired.permit_token
    assert replacement.observation_request_id != expired.observation_request_id


def test_forged_token_and_second_outstanding_permit_fail_closed(
    tmp_path: Path,
) -> None:
    authority = _authority(
        tmp_path,
        run_id="12345678-1234-1234-1234-123456789abc",
    )
    service = _service(authority)
    issued = service.issue_next()

    with pytest.raises(DocQaStageObservationPermitError) as duplicate:
        service.issue_next()
    assert (
        duplicate.value.code
        == "DOCQA_OBSERVATION_PERMIT_ALREADY_OUTSTANDING"
    )

    forged = "A" * len(issued.permit_token)
    with pytest.raises(DocQaStageObservationPermitError) as forged_error:
        service.consume(stage_id=issued.stage_id, permit_token=forged)
    assert forged_error.value.code == "DOCQA_OBSERVATION_PERMIT_INVALID"
    assert service.next_stage_id == "DOCQA-LC-S01-OPEN-CLIENT"


def test_runtime_authority_drift_blocks_issue_and_consume(tmp_path: Path) -> None:
    frozen = _authority(
        tmp_path / "frozen",
        run_id="12345678-1234-1234-1234-123456789abc",
    )
    current = {"value": frozen}
    service = DocQaStageObservationPermitAuthority(
        frozen,
        authority_loader=lambda: current["value"],
    )
    issued = service.issue_next()
    current["value"] = _authority(
        tmp_path / "drifted",
        run_id="abcdefab-cdef-abcd-efab-cdefabcdefab",
    )

    with pytest.raises(DocQaStageObservationPermitError) as exc_info:
        service.consume(stage_id=issued.stage_id, permit_token=issued.permit_token)
    assert exc_info.value.code == "DOCQA_OBSERVATION_LAB_AUTHORITY_DRIFT"
    assert service.next_stage_id == "DOCQA-LC-S01-OPEN-CLIENT"


def test_failed_read_only_resolution_does_not_burn_the_permit(
    tmp_path: Path,
) -> None:
    authority = _authority(
        tmp_path,
        run_id="12345678-1234-1234-1234-123456789abc",
    )
    service = _service(authority)
    issued = service.issue_next()

    with pytest.raises(RuntimeError, match="not ready"):
        service.consume_after_success(
            stage_id=issued.stage_id,
            permit_token=issued.permit_token,
            operation=lambda _consumed: (_ for _ in ()).throw(
                RuntimeError("not ready")
            ),
        )

    assert service.next_stage_id == issued.stage_id
    consumed = service.consume(
        stage_id=issued.stage_id,
        permit_token=issued.permit_token,
    )
    assert consumed.observation_request_id == issued.observation_request_id


@pytest.mark.parametrize(
    ("query_items", "body"),
    [
        ([], b""),
        ([("requestId", "browser-chosen")], b""),
        (
            [
                ("observationPermit", "A" * 43),
                ("observationPermit", "A" * 43),
            ],
            b"",
        ),
        ([("observationPermit", "A" * 43)], b"{}"),
        ([("observationPermit", "not valid!")], b""),
    ],
)
def test_http_contract_rejects_caller_request_id_duplicates_and_body(
    query_items: list[tuple[str, str]],
    body: bytes,
) -> None:
    with pytest.raises(DocQaStageObservationPermitError) as exc_info:
        validate_observation_permit_http_request(
            query_items=query_items,
            body=body,
        )
    assert exc_info.value.code == "DOCQA_OBSERVATION_REQUEST_INVALID"
