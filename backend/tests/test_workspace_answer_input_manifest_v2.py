from __future__ import annotations

import copy
import math
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.services.workspace_answer_input_manifest_v2 import (
    append_context_fragment_after_seal,
    assert_provider_request_matches_manifest_v2,
    assert_workspace_answer_publication_binding_v2,
    bind_workspace_answer_publication_v2,
    build_workspace_answer_input_manifest_v2,
    validate_workspace_answer_input_manifest_v2,
)


def _args() -> dict:
    return {
        "projection_type": "chat_message",
        "projection_id": "msg_answer_1",
        "purpose": "source_grounded_answer",
        "scope": {"clientId": "client_1", "sandboxId": "sbx_1", "organizationId": ""},
        "capability": {"capabilityId": "workspace_answer", "capabilityVersion": "v2"},
        "audience": {"kind": "local_single_user", "audienceId": "user_1"},
        "cutoff": {"knowledgeCutoff": "2026-07-23T12:00:00Z", "lifecycleSnapshotVersion": "lc_7"},
        "prompt": {"messageId": "msg_user_1", "messageVersion": "pv_1", "text": "项目下一步是什么？"},
        "selection_policy": {"policyId": "workspace_answer_selection", "policyVersion": "sp_2"},
        "required_collectors": ["document_evidence"],
        "collectors": [{
            "collectorId": "document_evidence",
            "status": "complete",
            "selectionPolicyId": "workspace_answer_selection",
            "selectionPolicyVersion": "sp_2",
            "groundingMode": "source",
            "blockedReason": None,
        }],
        "fragments": [{
            "collectorId": "document_evidence",
            "fragmentId": "fragment_1",
            "ordinal": 0,
            "text": "项目必须在七月完成需求冻结。",
            "groundingType": "source",
            "dependencyType": "knowledge_document",
            "dependencyId": "kd_1",
            "dependencyVersion": "kv_4",
        }],
    }


def _receipt() -> dict:
    return build_workspace_answer_input_manifest_v2(**_args())


def _provider_input(receipt: dict) -> dict:
    return {
        "manifestSha256": receipt["manifestSha256"],
        "prompt": {"messageId": "msg_user_1", "messageVersion": "pv_1", "text": "项目下一步是什么？"},
        "fragments": [{"fragmentId": "fragment_1", "ordinal": 0, "text": "项目必须在七月完成需求冻结。"}],
    }


def test_sealed_manifest_binds_provider_and_publication() -> None:
    receipt = _receipt()
    validate_workspace_answer_input_manifest_v2(receipt)
    assert receipt["manifest"]["completenessClaim"] == {
        "scope": "frozen_selection_policy_only",
        "policyId": "workspace_answer_selection",
        "policyVersion": "sp_2",
        "wholeDatabaseComplete": False,
    }
    assert_provider_request_matches_manifest_v2(
        receipt=receipt,
        provider_input=_provider_input(receipt),
    )
    citations = [{
        "citationId": "citation_1",
        "fragmentId": "fragment_1",
        "dependencyType": "knowledge_document",
        "dependencyId": "kd_1",
        "dependencyVersion": "kv_4",
    }]
    binding = bind_workspace_answer_publication_v2(
        receipt=receipt,
        answer="下一步是冻结需求。",
        citations=citations,
    )
    assert_workspace_answer_publication_binding_v2(
        binding=binding,
        receipt=receipt,
        answer="下一步是冻结需求。",
        citations=citations,
    )
    with pytest.raises(ValueError, match="publication binding changed"):
        assert_workspace_answer_publication_binding_v2(
            binding=binding,
            receipt=receipt,
            answer="下一步改成直接发布。",
            citations=citations,
        )


@pytest.mark.parametrize("case", ["missing", "unknown", "unsorted"])
def test_required_collector_set_fails_closed(case: str) -> None:
    args = _args()
    if case == "missing":
        args["collectors"] = []
    elif case == "unknown":
        args["collectors"].append({**args["collectors"][0], "collectorId": "unknown"})
    else:
        args["required_collectors"] = ["z", "a"]
    with pytest.raises(ValueError, match="collector|required collectors"):
        build_workspace_answer_input_manifest_v2(**args)


def test_collector_states_are_exact_and_blocked_never_reaches_provider() -> None:
    for status in ("complete", "empty", "blocked"):
        args = _args()
        args["collectors"][0]["status"] = status
        if status == "empty":
            args["fragments"] = []
        elif status == "blocked":
            args["fragments"] = []
            args["collectors"][0]["blockedReason"] = "authority_unavailable"
        receipt = build_workspace_answer_input_manifest_v2(**args)
        assert receipt["manifest"]["collectors"][0]["status"] == status
        if status != "complete":
            assert receipt["manifest"]["readyForProvider"] is False
            with pytest.raises(ValueError, match="not ready"):
                assert_provider_request_matches_manifest_v2(
                    receipt=receipt,
                    provider_input=_provider_input(receipt),
                )
    args = _args()
    args["collectors"][0]["status"] = "unknown"
    with pytest.raises(ValueError, match="status"):
        build_workspace_answer_input_manifest_v2(**args)


def test_extra_fields_and_non_finite_values_fail_at_any_depth() -> None:
    args = _args()
    args["scope"]["attacker"] = "extra"
    with pytest.raises(ValueError, match="scope fields"):
        build_workspace_answer_input_manifest_v2(**args)
    args = _args()
    args["fragments"][0]["score"] = math.nan
    with pytest.raises(ValueError, match="non-canonical JSON|fields"):
        build_workspace_answer_input_manifest_v2(**args)
    receipt = _receipt()
    receipt["manifest"]["collectors"][0]["extra"] = True
    receipt["canonicalJson"] = "tampered"
    with pytest.raises(ValueError):
        validate_workspace_answer_input_manifest_v2(receipt)


def test_seal_rejects_append_and_fragment_reordering() -> None:
    receipt = _receipt()
    with pytest.raises(ValueError, match="cannot accept"):
        append_context_fragment_after_seal(receipt, _args()["fragments"][0])
    args = _args()
    second = {**args["fragments"][0], "fragmentId": "fragment_2", "ordinal": 1}
    args["fragments"] = [second, args["fragments"][0]]
    with pytest.raises(ValueError, match="canonical order"):
        build_workspace_answer_input_manifest_v2(**args)


@pytest.mark.parametrize("field", ["prompt", "fragment", "manifest"])
def test_provider_input_mismatch_fails_closed(field: str) -> None:
    receipt = _receipt()
    provider = _provider_input(receipt)
    if field == "prompt":
        provider["prompt"]["text"] = "另一个问题"
    elif field == "fragment":
        provider["fragments"][0]["text"] = "被替换的证据"
    else:
        provider["manifestSha256"] = "0" * 64
    with pytest.raises(ValueError, match="does not match"):
        assert_provider_request_matches_manifest_v2(receipt=receipt, provider_input=provider)


def test_grounded_fragment_cannot_disguise_itself_as_source_free() -> None:
    args = _args()
    args["purpose"] = "source_free_answer"
    args["fragments"][0].update({
        "groundingType": "source_free",
        "dependencyType": None,
        "dependencyId": None,
        "dependencyVersion": None,
    })
    with pytest.raises(ValueError, match="disguise"):
        build_workspace_answer_input_manifest_v2(**args)


def test_malformed_sealed_fragment_hash_and_citation_dependency_fail_closed() -> None:
    receipt = _receipt()
    tampered = copy.deepcopy(receipt)
    tampered["manifest"]["fragments"][0]["textSha256"] = "0" * 64
    tampered["canonicalJson"] = "tampered"
    with pytest.raises(ValueError):
        validate_workspace_answer_input_manifest_v2(tampered)
    with pytest.raises(ValueError, match="citation"):
        bind_workspace_answer_publication_v2(
            receipt=receipt,
            answer="有效回答",
            citations=[{
                "citationId": "citation_1",
                "fragmentId": "fragment_1",
                "dependencyType": "knowledge_document",
                "dependencyId": "kd_other",
                "dependencyVersion": "kv_4",
            }],
        )
