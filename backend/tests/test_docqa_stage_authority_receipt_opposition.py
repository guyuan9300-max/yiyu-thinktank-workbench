from __future__ import annotations

import hashlib
import json

import pytest

from app.services.lab_runtime_authority import LabRuntimeAuthority
from app.services.docqa_stage_authority_receipt import (
    DocQaStageAuthorityError,
    DocQaStageAuthorityRequest,
    capture_docqa_stage_authority_snapshot,
    issue_docqa_stage_authority_response,
)


def _authority() -> LabRuntimeAuthority:
    return LabRuntimeAuthority(
        experiment_id="candidate-go-cycle004-run004",
        run_namespace="cycle004_run004",
        runtime_run_id="9f4a31de-0000-4000-8000-000000000001",
        workbench_data_dir="/tmp/yiyu-lab/workbench",
        cloud_data_dir="/tmp/yiyu-lab/cloud",
        evidence_dir="/tmp/yiyu-lab/evidence",
        synthetic_fixture_root="/tmp/yiyu-lab/fixtures",
        synthetic_fixture_manifest_path="/tmp/yiyu-lab/fixtures/manifest.json",
        synthetic_fixture_manifest_sha256="a" * 64,
        supervisor_lease_path="/tmp/yiyu-lab/lease.json",
        supervisor_lease_token_sha256="b" * 64,
        external_models_enabled=False,
        locked_domains=("documents", "citations"),
        binding_sha256="c" * 64,
    )


def _request(**overrides: object) -> DocQaStageAuthorityRequest:
    authority = _authority()
    values: dict[str, object] = {
        "run_id": "cycle004-run004",
        "chain_id": "CHAIN-P0-DOC-QA-001",
        "stage_id": "DOCQA-LC-S03-WAIT-V1-ACTIVE",
        "receipt_kind": "V1_ACTIVATION",
        "client_id": f"client_{authority.namespace_token}_fixture",
        "sandbox_id": f"sbx_{authority.namespace_token}_workbench",
        "api_request_id": "req-cycle004-s03-001",
        "backend_port": 47831,
    }
    values.update(overrides)
    return DocQaStageAuthorityRequest(**values)


def _document(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "contentSha256": "d" * 64,
        "documentId": "doc_cycle004_run004_9f4a31de_v1",
        "evidenceId": "evidence_cycle004_run004_9f4a31de_v1",
        "lifecycle": "ACTIVE",
        "lifecycleVersion": 1,
        "predecessorDocumentId": None,
        "queryable": True,
        "sourceId": "src_cycle004_run004_9f4a31de_v1",
        "versionFamilyId": "family_cycle004_run004_9f4a31de",
        "versionNumber": 1,
        "versionState": "CURRENT",
    }
    values.update(overrides)
    return values


def _state(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "answerMessageId": None,
        "commandId": None,
        "document": _document(),
        "facts": {
            "receiptKind": "V1_ACTIVATION",
            "activationState": "committed",
            "vectorProjectionState": "ready_nonempty",
            "projectionCount": 7,
            "readyEmpty": False,
            "jobCompletedOnly": False,
        },
    }
    values.update(overrides)
    return values


def _api_result(state: dict[str, object]) -> dict[str, object]:
    return {
        "stageId": "DOCQA-LC-S03-WAIT-V1-ACTIVE",
        "requestId": "req-cycle004-s03-001",
        "receiptKind": "V1_ACTIVATION",
        "outcome": state,
    }


def _capture(monkeypatch: pytest.MonkeyPatch, state: dict[str, object] | None = None):
    authority = _authority()
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt.require_lab_runtime_authority",
        lambda: authority,
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt.lab_backend_process_proof",
        _process_proof,
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt._require_bound_backend_port",
        lambda _: 47831,
    )
    return capture_docqa_stage_authority_snapshot(
        request=_request(),
        server_state=state or _state(),
    )


def _process_proof(challenge: str, **kwargs: object) -> dict[str, object]:
    feature_flags = kwargs["feature_flags"]
    return {
        "labBackendPort": kwargs["backend_port"],
        "labFeatureSetSha256": hashlib.sha256(
            "\n".join(sorted(feature_flags)).encode("utf-8")
        ).hexdigest(),
        "labProcessProof": "f" * 64,
        "labProofChallenge": challenge,
        "labServerPid": 24680,
        "labSpawnGenerationId": "12345678-1234-1234-1234-123456789abc",
    }


def test_no_verified_lab_authority_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt.require_lab_runtime_authority",
        lambda: (_ for _ in ()).throw(RuntimeError("not a verified lab")),
    )
    with pytest.raises(DocQaStageAuthorityError, match="隔离实验权威"):
        capture_docqa_stage_authority_snapshot(
            request=_request(),
            server_state=_state(),
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("client_id", "client_real_shared"),
        ("client_id", f"client_{_authority().namespace_token}_another"),
        ("sandbox_id", "sbx_local_default"),
        ("sandbox_id", f"sbx_{_authority().namespace_token}_another"),
        ("run_id", "another-run"),
        ("chain_id", "CHAIN-UNRELATED"),
        ("stage_id", "DOCQA-LC-S99"),
        ("receipt_kind", "frontend_claim"),
    ],
)
def test_scope_or_contract_drift_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: str,
) -> None:
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt.require_lab_runtime_authority",
        lambda: _authority(),
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt._require_bound_backend_port",
        lambda _: 47831,
    )
    with pytest.raises(DocQaStageAuthorityError):
        capture_docqa_stage_authority_snapshot(
            request=_request(**{field: value}),
            server_state=_state(),
        )


def test_request_port_must_equal_verified_runtime_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt.require_lab_runtime_authority",
        lambda: _authority(),
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt._require_bound_backend_port",
        lambda _: 47831,
    )
    with pytest.raises(DocQaStageAuthorityError, match="请求端口"):
        capture_docqa_stage_authority_snapshot(
            request=_request(backend_port=47832),
            server_state=_state(),
        )


@pytest.mark.parametrize(
    "document",
    [
        _document(lifecycle="REVOKED", queryable=True),
        _document(lifecycle="ACTIVE", queryable=False),
        _document(versionState="SUPERSEDED", queryable=True),
        _document(contentSha256="not-a-sha"),
        _document(sourceId=""),
        {**_document(), "frontendSaysReady": True},
    ],
)
def test_document_authority_contradictions_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    document: dict[str, object],
) -> None:
    with pytest.raises(DocQaStageAuthorityError):
        _capture(monkeypatch, _state(document=document))


def test_frontend_cannot_self_declare_server_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _state()
    state["serverAuthoritative"] = True
    with pytest.raises(DocQaStageAuthorityError, match="未声明字段"):
        _capture(monkeypatch, state)


def test_api_result_must_exactly_match_server_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _capture(monkeypatch)
    forged = _api_result(_state())
    forged["outcome"] = _state(
        document=_document(contentSha256="e" * 64),
    )
    with pytest.raises(DocQaStageAuthorityError, match="不一致"):
        issue_docqa_stage_authority_response(
            snapshot=snapshot,
            api_result=forged,
        )


def test_unsupervised_backend_process_cannot_issue_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _capture(monkeypatch)
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt.lab_backend_process_proof",
        lambda *_args, **_kwargs: None,
    )
    with pytest.raises(DocQaStageAuthorityError, match="进程证明"):
        issue_docqa_stage_authority_response(
            snapshot=snapshot,
            api_result=_api_result(_state()),
        )


def test_snapshot_is_single_use_and_cannot_be_reconstructed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _capture(monkeypatch)
    api_result = _api_result(_state())
    issue_docqa_stage_authority_response(snapshot=snapshot, api_result=api_result)
    with pytest.raises(DocQaStageAuthorityError, match="已消费"):
        issue_docqa_stage_authority_response(snapshot=snapshot, api_result=api_result)

    reconstructed = object.__new__(type(snapshot))
    with pytest.raises(DocQaStageAuthorityError, match="不是服务器捕获"):
        issue_docqa_stage_authority_response(
            snapshot=reconstructed,
            api_result=api_result,
        )


def test_response_is_canonical_and_binds_runtime_and_api_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _capture(monkeypatch)
    api_result = _api_result(_state())
    issued = issue_docqa_stage_authority_response(
        snapshot=snapshot,
        api_result=api_result,
    )
    body = json.loads(issued.response_body_raw)
    receipt = body["authorityReceipt"]
    expected_api_hash = hashlib.sha256(
        json.dumps(
            api_result,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    assert body["result"] == api_result
    assert receipt["kind"] == "yiyu.docqa-stage-authority-receipt.v2"
    assert receipt["serverAuthoritative"] is True
    assert receipt["facts"]["apiResultSha256"] == expected_api_hash
    assert receipt["facts"]["labRuntimeBindingSha256"] == "c" * 64
    assert receipt["document"] == _document()
    assert issued.response_sha256 == hashlib.sha256(
        issued.response_body_raw
    ).hexdigest()


def test_mutating_original_mappings_after_capture_has_no_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _state()
    snapshot = _capture(monkeypatch, state)
    state["document"] = _document(contentSha256="e" * 64)
    issued = issue_docqa_stage_authority_response(
        snapshot=snapshot,
        api_result=_api_result(_state()),
    )
    body = json.loads(issued.response_body_raw)
    assert body["authorityReceipt"]["document"]["contentSha256"] == "d" * 64
