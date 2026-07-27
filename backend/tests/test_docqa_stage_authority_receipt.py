from __future__ import annotations

import hashlib
import json

import pytest

from app.services.lab_runtime_authority import LabRuntimeAuthority
from app.services.docqa_stage_authority_receipt import (
    DocQaStageAuthorityRequest,
    capture_docqa_stage_authority_snapshot,
    issue_docqa_stage_authority_response,
)


STAGES = (
    ("DOCQA-LC-S01-OPEN-CLIENT", "CLIENT_OPEN", "none"),
    ("DOCQA-LC-S02-IMPORT-V1", "IMPORT_V1_COMMAND", "none"),
    ("DOCQA-LC-S03-WAIT-V1-ACTIVE", "V1_ACTIVATION", "active"),
    ("DOCQA-LC-S04-OPEN-V1-ORIGINAL", "V1_ORIGINAL_OPEN", "active"),
    ("DOCQA-LC-S05-ATTACH-V1", "V1_ATTACH", "active"),
    ("DOCQA-LC-S06-SEND-V1-QUESTION", "V1_QUESTION", "active"),
    ("DOCQA-LC-S07-VERIFY-V1-ANSWER", "V1_ANSWER", "active"),
    ("DOCQA-LC-S08-OPEN-V1-CITATION", "V1_CITATION_OPEN", "active"),
    ("DOCQA-LC-S09-REQUEST-V1-REVOKE", "V1_REVOKE_REQUEST", "active"),
    ("DOCQA-LC-S10-CONFIRM-V1-REVOKE", "V1_REVOKE_COMMAND", "revoked"),
    (
        "DOCQA-LC-S11-VERIFY-OLD-CITATION-DISABLED",
        "V1_REVOKED_CITATION",
        "revoked",
    ),
    ("DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1", "V1_TRASH_LOCATE", "revoked"),
    ("DOCQA-LC-S13-RESTORE-V1", "V1_RESTORE_COMMAND", "revoked"),
    (
        "DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE",
        "V1_RESTORED_ACTIVATION",
        "restored",
    ),
    ("DOCQA-LC-S15-ATTACH-RESTORED-V1", "V1_RESTORED_ATTACH", "restored"),
    (
        "DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION",
        "V1_RESTORED_QUESTION",
        "restored",
    ),
    (
        "DOCQA-LC-S17-VERIFY-RESTORED-V1-ANSWER",
        "V1_RESTORED_ANSWER",
        "restored",
    ),
    (
        "DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION",
        "V1_RESTORED_CITATION_OPEN",
        "restored",
    ),
    (
        "DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL",
        "V1_RESTORED_ORIGINAL_OPEN",
        "restored",
    ),
    (
        "DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2",
        "IMPORT_V2_COMMAND",
        "none",
    ),
    ("DOCQA-LC-S21-WAIT-V2-ACTIVE", "V2_ACTIVATION", "v2"),
    ("DOCQA-LC-S22-ATTACH-V2", "V2_ATTACH", "v2"),
    ("DOCQA-LC-S23-SEND-V2-QUESTION", "V2_QUESTION", "v2"),
    ("DOCQA-LC-S24-VERIFY-V2-ANSWER", "V2_ANSWER", "v2"),
    ("DOCQA-LC-S25-OPEN-V2-CITATION", "V2_CITATION_OPEN", "v2"),
    ("DOCQA-LC-S26-OPEN-V2-ORIGINAL", "V2_ORIGINAL_OPEN", "v2"),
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


def _document(mode: str) -> dict[str, object] | None:
    if mode == "none":
        return None
    is_v2 = mode == "v2"
    revoked = mode == "revoked"
    restored = mode == "restored"
    suffix = "v2" if is_v2 else "v1"
    return {
        "contentSha256": ("e" if is_v2 else "d") * 64,
        "documentId": f"doc_cycle004_run004_9f4a31de_{suffix}",
        "evidenceId": f"evidence_cycle004_run004_9f4a31de_{suffix}",
        "lifecycle": "REVOKED" if revoked else "ACTIVE",
        "lifecycleVersion": 2 if revoked else 3 if restored else 1,
        "predecessorDocumentId": (
            "doc_cycle004_run004_9f4a31de_v1" if is_v2 else None
        ),
        "queryable": not revoked,
        "sourceId": f"src_cycle004_run004_9f4a31de_{suffix}",
        "versionFamilyId": "family_cycle004_run004_9f4a31de",
        "versionNumber": 2 if is_v2 else 1,
        "versionState": "CURRENT",
    }


def _facts(kind: str, document: dict[str, object] | None) -> dict[str, object]:
    facts: dict[str, object] = {"receiptKind": kind}
    if kind == "CLIENT_OPEN":
        facts.update(scopeResolved=True, clientVisible=True)
    elif kind in {"IMPORT_V1_COMMAND", "IMPORT_V2_COMMAND"}:
        facts.update(
            commandAccepted=True,
            fixturePayloadSha256=("e" if kind == "IMPORT_V2_COMMAND" else "d") * 64,
            dedupSkipped=False,
            importedCountClaimedAsFinal=False,
            processedCountClaimedAsFinal=False,
        )
        if kind == "IMPORT_V2_COMMAND":
            facts["predecessorDocumentId"] = "doc_cycle004_run004_9f4a31de_v1"
    elif kind.endswith("ACTIVATION"):
        facts.update(
            activationState="committed",
            vectorProjectionState="ready_nonempty",
            projectionCount=7,
            readyEmpty=False,
            jobCompletedOnly=False,
        )
    elif kind.endswith("ORIGINAL_OPEN"):
        facts.update(
            opened=True,
            openedDocumentId=document["documentId"],
            openedContentSha256=document["contentSha256"],
        )
    elif kind.endswith("ATTACH"):
        facts.update(
            workingDocumentAccepted=True,
            acceptedDocumentId=document["documentId"],
        )
    elif kind.endswith("QUESTION"):
        facts.update(
            chatRequestAccepted=True,
            workingDocumentAccepted=True,
            externalModelUsed=False,
        )
    elif kind.endswith("ANSWER"):
        facts.update(
            answerState="final",
            answerMessageId="answer-cycle004",
            citedDocumentId=document["documentId"],
            citedEvidenceId=document["evidenceId"],
            citedSourceId=document["sourceId"],
        )
    elif kind.endswith("CITATION_OPEN"):
        facts.update(
            opened=True,
            openedDocumentId=document["documentId"],
            openedEvidenceId=document["evidenceId"],
            openedSourceId=document["sourceId"],
            openedContentSha256=document["contentSha256"],
        )
        if kind == "V2_CITATION_OPEN":
            facts["predecessorMatched"] = False
    elif kind == "V1_REVOKE_REQUEST":
        facts.update(
            preflightEligible=True,
            targetSourceId=document["sourceId"],
        )
    elif kind == "V1_REVOKE_COMMAND":
        facts.update(
            lifecycleCommandId="command-cycle004",
            sourceQueryable=False,
            documentsQueryable=False,
            v2Queryable=False,
            knowledgeQueryable=False,
            vectorQueryable=False,
        )
    elif kind == "V1_REVOKED_CITATION":
        facts.update(
            citationDisabled=True,
            disabledReason="SOURCE_REVOKED",
            sourceQueryable=False,
            documentsQueryable=False,
            v2Queryable=False,
            knowledgeQueryable=False,
            vectorQueryable=False,
        )
    elif kind == "V1_TRASH_LOCATE":
        facts.update(
            trashedDocumentLocated=True,
            trashLifecycle="REVOKED",
        )
    elif kind == "V1_RESTORE_COMMAND":
        facts.update(
            restoreSubmitted=True,
            commandAccepted=True,
            targetDocumentId=document["documentId"],
        )
    return facts


def _state(kind: str, mode: str) -> dict[str, object]:
    document = _document(mode)
    return {
        "answerMessageId": (
            "answer-cycle004"
            if kind.endswith(("ANSWER", "CITATION_OPEN"))
            or kind == "V1_REVOKED_CITATION"
            else None
        ),
        "commandId": (
            "command-cycle004"
            if kind
            in {
                "IMPORT_V1_COMMAND",
                "IMPORT_V2_COMMAND",
                "V1_REVOKE_COMMAND",
                "V1_RESTORE_COMMAND",
            }
            else None
        ),
        "document": document,
        "facts": _facts(kind, document),
    }


@pytest.mark.parametrize(("stage_id", "receipt_kind", "mode"), STAGES)
def test_all_26_stage_contracts_can_be_mechanically_issued(
    monkeypatch: pytest.MonkeyPatch,
    stage_id: str,
    receipt_kind: str,
    mode: str,
) -> None:
    authority = _authority()
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt.require_lab_runtime_authority",
        lambda: authority,
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt.lab_backend_process_proof",
        lambda challenge, **kwargs: {
            "labBackendPort": kwargs["backend_port"],
            "labFeatureSetSha256": hashlib.sha256(
                "\n".join(sorted(kwargs["feature_flags"])).encode("utf-8")
            ).hexdigest(),
            "labProcessProof": "f" * 64,
            "labProofChallenge": challenge,
            "labServerPid": 24680,
            "labSpawnGenerationId": "12345678-1234-1234-1234-123456789abc",
        },
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_receipt._require_bound_backend_port",
        lambda _: 47831,
    )
    request_id = f"req-{stage_id.lower()}"
    request = DocQaStageAuthorityRequest(
        run_id="cycle004-run004",
        chain_id="CHAIN-P0-DOC-QA-001",
        stage_id=stage_id,
        receipt_kind=receipt_kind,
        client_id=f"client_{authority.namespace_token}_fixture",
        sandbox_id=f"sbx_{authority.namespace_token}_workbench",
        api_request_id=request_id,
        backend_port=47831,
    )
    state = _state(receipt_kind, mode)
    snapshot = capture_docqa_stage_authority_snapshot(
        request=request,
        server_state=state,
    )
    result = {
        "stageId": stage_id,
        "requestId": request_id,
        "receiptKind": receipt_kind,
        "outcome": state,
    }
    issued = issue_docqa_stage_authority_response(
        snapshot=snapshot,
        api_result=result,
    )

    body = json.loads(issued.response_body_raw)
    receipt = body["authorityReceipt"]
    assert receipt["stageId"] == stage_id
    assert receipt["facts"]["receiptKind"] == receipt_kind
    assert receipt["serverAuthoritative"] is True
    assert body["result"] == result
