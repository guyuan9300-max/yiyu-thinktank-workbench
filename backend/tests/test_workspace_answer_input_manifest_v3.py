from __future__ import annotations

import copy
import inspect
import json
import pickle
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.services.projection_input_manifest import projection_input_manifest_fingerprint
from app.services.workspace_answer_input_manifest_v3 import (
    TrustedProviderCallBinding,
    TrustedResolverCapability,
    _bind_trusted_resolver_capability,
    bind_workspace_answer_provider_call_v3,
    bind_workspace_answer_publication_v3,
    build_workspace_answer_input_manifest_v3,
    validate_workspace_answer_input_manifest_v3,
    validate_workspace_answer_provider_call_binding_v3,
)


NOW = "2026-07-23T12:00:00Z"
PROMPT = "项目下一步是什么？"
SCOPE = {"clientId": "client_1", "sandboxId": "sbx_1", "organizationId": ""}


def _text_binding(text: str) -> dict:
    import hashlib

    encoded = text.encode("utf-8")
    return {
        "textSha256": hashlib.sha256(encoded).hexdigest(),
        "textLength": len(text),
        "textByteLength": len(encoded),
    }


def _source_ref() -> dict:
    return {
        "collectorId": "document_evidence",
        "fragmentId": "fragment_doc_1",
        "ordinal": 0,
        "groundingType": "source",
        "authorityType": "knowledge_document",
        "authorityId": "kd_1",
        "authorityVersion": "kv_4",
        **_text_binding("项目必须在七月完成需求冻结。"),
        "lifecycleState": "active",
        "queryabilityDecision": "allow",
        "aclDecision": "allow",
        "scope": copy.deepcopy(SCOPE),
        "knowledgeCutoff": NOW,
    }


def _prompt_ref(*, ordinal: int = 1) -> dict:
    return {
        "collectorId": "prompt_input",
        "fragmentId": "fragment_prompt_1",
        "ordinal": ordinal,
        "inputType": "original_user_message",
        "inputId": "msg_user_1",
        "inputVersion": "pv_1",
        **_text_binding(PROMPT),
    }


def _bundle(*, source_free: bool = False) -> dict:
    collectors = [{
        "collectorId": "prompt_input",
        "status": "complete",
        "selectionPolicyId": "workspace_answer_selection",
        "selectionPolicyVersion": "sp_3",
        "groundingMode": "source_free",
        "blockedReason": None,
    }]
    authority_refs: list[dict] = []
    prompt_ordinal = 0
    if not source_free:
        collectors.insert(0, {
            "collectorId": "document_evidence",
            "status": "complete",
            "selectionPolicyId": "workspace_answer_selection",
            "selectionPolicyVersion": "sp_3",
            "groundingMode": "source",
            "blockedReason": None,
        })
        authority_refs = [_source_ref()]
        prompt_ordinal = 1
    return {
        "resolverId": "trusted_context_resolver",
        "resolverVersion": "r3",
        "resolverReceiptId": "resolver_receipt_1",
        "resolverReceiptVersion": "rr_1",
        "resolverReceiptSha256": "a" * 64,
        "selectionPolicy": {
            "policyId": "workspace_answer_selection",
            "policyVersion": "sp_3",
        },
        "requiredCollectors": [item["collectorId"] for item in collectors],
        "collectors": collectors,
        "authorityRefs": authority_refs,
        "sourceFreeRefs": [_prompt_ref(ordinal=prompt_ordinal)],
    }


def _capability(bundle: dict, state: dict | None = None) -> TrustedResolverCapability:
    mutable_state = state if state is not None else {"status": "active"}

    def resolve(_request: dict) -> dict:
        selected = copy.deepcopy(bundle)
        if mutable_state["status"] != "active":
            for ref in selected["authorityRefs"]:
                ref["lifecycleState"] = mutable_state["status"]
        return selected

    def recheck(phase: str, manifest: dict, now: str) -> dict:
        return {
            "resolverId": "trusted_context_resolver",
            "resolverVersion": "r3",
            "phase": phase,
            "status": mutable_state["status"],
            "checkedAt": now,
            "authoritySetSha256": projection_input_manifest_fingerprint(
                manifest["authorityRefs"]
            ),
            "inputSetSha256": projection_input_manifest_fingerprint({
                "authorityRefs": manifest["authorityRefs"],
                "sourceFreeRefs": manifest["sourceFreeRefs"],
            }),
            "resolverReceiptSha256": manifest["resolver"]["resolverReceiptSha256"],
        }

    return _bind_trusted_resolver_capability(
        resolver_id="trusted_context_resolver",
        resolver_version="r3",
        resolve=resolve,
        recheck=recheck,
        registered_templates={},
    )


def _args(capability: TrustedResolverCapability, *, source_free: bool = False) -> dict:
    return {
        "projection_id": "msg_answer_1",
        "purpose": "source_free_answer" if source_free else "source_grounded_answer",
        "scope": copy.deepcopy(SCOPE),
        "capability": {"capabilityId": "workspace_answer", "capabilityVersion": "v3"},
        "audience": {"kind": "local_single_user", "audienceId": "user_1"},
        "cutoff": {"knowledgeCutoff": NOW, "lifecycleSnapshotVersion": "lc_7"},
        "prompt": {"messageId": "msg_user_1", "messageVersion": "pv_1", "text": PROMPT},
        "parent": {
            "parentType": "original_user_message",
            "parentId": "msg_user_1",
            "parentVersion": "pv_1",
            "parentManifestSha256": None,
        },
        "issued_at": "2026-07-23T11:59:00Z",
        "expires_at": "2026-07-23T12:10:00Z",
        "request_attempt": 1,
        "nonce": "nonce_1234567890abcdef",
        "resolver_capability": capability,
    }


def _receipt(*, source_free: bool = False, bundle: dict | None = None, state: dict | None = None):
    selected = copy.deepcopy(bundle if bundle is not None else _bundle(source_free=source_free))
    capability = _capability(selected, state)
    return build_workspace_answer_input_manifest_v3(
        **_args(capability, source_free=source_free)
    ), capability


def _provider_binding(receipt: dict, capability: TrustedResolverCapability):
    return bind_workspace_answer_provider_call_v3(
        receipt=receipt,
        provider_id="volcengine",
        model_id="doubao-test",
        exact_request_bytes=b'{"input":"sealed"}',
        request_attempt=1,
        resolver_capability=capability,
        now_utc=NOW,
    )


def test_body_free_manifest_provider_and_grounded_publication_happy_path() -> None:
    receipt, capability = _receipt()
    validate_workspace_answer_input_manifest_v3(receipt)
    serialized = json.dumps(receipt, ensure_ascii=False)
    assert PROMPT not in serialized
    assert "项目必须在七月完成需求冻结。" not in serialized
    assert "canonicalJson" not in receipt

    provider_binding = _provider_binding(receipt, capability)
    audit = provider_binding.audit_receipt()
    validate_workspace_answer_provider_call_binding_v3(
        binding=provider_binding, receipt=receipt
    )
    assert "sealed" not in json.dumps(audit)
    publication = bind_workspace_answer_publication_v3(
        receipt=receipt,
        provider_call_binding=provider_binding,
        answer="先冻结需求。",
        citations=[{
            "citationId": "citation_1",
            "fragmentId": "fragment_doc_1",
            "authorityType": "knowledge_document",
            "authorityId": "kd_1",
            "authorityVersion": "kv_4",
        }],
        resolver_capability=capability,
        now_utc=NOW,
    )
    assert "先冻结需求。" not in json.dumps(publication, ensure_ascii=False)
    assert publication["citationCount"] == 1


def test_request_cannot_supply_or_construct_trusted_resolver() -> None:
    signature = inspect.signature(build_workspace_answer_input_manifest_v3)
    assert "authority_refs" not in signature.parameters
    with pytest.raises(TypeError, match="trusted resolver"):
        build_workspace_answer_input_manifest_v3(
            **_args({"resolverId": "forged"})  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="caller-constructed"):
        TrustedResolverCapability(
            resolver_id="x",
            resolver_version="1",
            resolve=lambda _request: {},
            recheck=lambda _phase, _manifest, _now: {},
            registered_templates={},
            _seal=object(),
        )


def test_candidate_cannot_masquerade_as_authority() -> None:
    bundle = _bundle()
    bundle["authorityRefs"][0]["authorityType"] = "ai_candidate"
    with pytest.raises(ValueError, match="cannot claim authority"):
        _receipt(bundle=bundle)


def test_revoked_authority_cannot_be_rescued_by_allow_flags() -> None:
    bundle = _bundle()
    bundle["authorityRefs"][0]["lifecycleState"] = "revoked"
    assert bundle["authorityRefs"][0]["queryabilityDecision"] == "allow"
    assert bundle["authorityRefs"][0]["aclDecision"] == "allow"
    with pytest.raises(ValueError, match="not active"):
        _receipt(bundle=bundle)


@pytest.mark.parametrize(
    ("scope", "audience"),
    [
        (
            {"clientId": "client_1", "sandboxId": "sbx_1", "organizationId": "org_1"},
            {"kind": "local_single_user", "audienceId": "user_1"},
        ),
        (
            {"clientId": "client_1", "sandboxId": "sbx_1", "organizationId": ""},
            {"kind": "organization_public", "audienceId": "org_1"},
        ),
        (
            {"clientId": "client_1", "sandboxId": "sbx_1", "organizationId": "org_1"},
            {"kind": "organization_public", "audienceId": "org_2"},
        ),
    ],
)
def test_local_and_organization_scopes_are_strict(scope: dict, audience: dict) -> None:
    capability = _capability(_bundle())
    args = _args(capability)
    args["scope"] = scope
    args["audience"] = audience
    with pytest.raises(ValueError):
        build_workspace_answer_input_manifest_v3(**args)


def test_customer_data_cannot_be_called_source_free() -> None:
    bundle = _bundle(source_free=True)
    bundle["sourceFreeRefs"][0]["inputType"] = "knowledge_document"
    with pytest.raises(ValueError, match="cannot be registered as source-free"):
        _receipt(source_free=True, bundle=bundle)


def test_unregistered_fixed_template_is_rejected() -> None:
    bundle = _bundle(source_free=True)
    bundle["sourceFreeRefs"].append({
        "collectorId": "prompt_input",
        "fragmentId": "fragment_template_1",
        "ordinal": 1,
        "inputType": "fixed_system_template",
        "inputId": "system_workspace_answer",
        "inputVersion": "v9",
        **_text_binding("系统模板"),
    })
    with pytest.raises(ValueError, match="not registered"):
        _receipt(source_free=True, bundle=bundle)


def test_only_capability_registered_fixed_template_is_accepted() -> None:
    bundle = _bundle(source_free=True)
    template = {
        "collectorId": "prompt_input",
        "fragmentId": "fragment_template_1",
        "ordinal": 1,
        "inputType": "fixed_system_template",
        "inputId": "system_workspace_answer",
        "inputVersion": "v1",
        **_text_binding("系统模板"),
    }
    bundle["sourceFreeRefs"].append(template)

    def resolve(_request: dict) -> dict:
        return copy.deepcopy(bundle)

    capability = _bind_trusted_resolver_capability(
        resolver_id="trusted_context_resolver",
        resolver_version="r3",
        resolve=resolve,
        recheck=lambda _phase, _manifest, _now: {},
        registered_templates={
            "system_workspace_answer@v1": {
                **_text_binding("系统模板"),
                "classification": "trusted_system_instruction",
                "provenance": "composition_root_static",
            }
        },
    )
    receipt = build_workspace_answer_input_manifest_v3(
        **_args(capability, source_free=True)
    )
    validate_workspace_answer_input_manifest_v3(receipt)


def test_resolver_cannot_claim_completeness_with_missing_collector() -> None:
    bundle = _bundle()
    bundle["collectors"] = bundle["collectors"][1:]
    with pytest.raises(ValueError, match="missing, unknown, or unsorted"):
        _receipt(bundle=bundle)


@pytest.mark.parametrize("bad_hash", ["z" * 64, "A" * 64, "a" * 63, True])
def test_all_external_hashes_require_lowercase_sha256_hex(bad_hash) -> None:
    bundle = _bundle()
    bundle["authorityRefs"][0]["textSha256"] = bad_hash
    with pytest.raises(ValueError, match="lowercase sha256 hex"):
        _receipt(bundle=bundle)


def test_grounded_answer_cannot_publish_without_citation() -> None:
    receipt, capability = _receipt()
    binding = _provider_binding(receipt, capability)
    with pytest.raises(ValueError, match="requires at least one citation"):
        bind_workspace_answer_publication_v3(
            receipt=receipt,
            provider_call_binding=binding,
            answer="没有引用的回答",
            citations=[],
            resolver_capability=capability,
            now_utc=NOW,
        )


def test_recomputed_plain_provider_receipt_is_not_a_publication_token() -> None:
    receipt, capability = _receipt()
    trusted = _provider_binding(receipt, capability)
    forged = trusted.audit_receipt()
    forged["exactRequestSha256"] = "b" * 64
    body = {key: value for key, value in forged.items() if key != "bindingSha256"}
    forged["bindingSha256"] = projection_input_manifest_fingerprint(body)
    with pytest.raises(TypeError, match="live trusted provider-call binding"):
        validate_workspace_answer_provider_call_binding_v3(
            binding=forged, receipt=receipt
        )
    with pytest.raises(TypeError, match="live trusted provider-call binding"):
        bind_workspace_answer_publication_v3(
            receipt=receipt,
            provider_call_binding=forged,  # type: ignore[arg-type]
            answer="伪造",
            citations=[],
            resolver_capability=capability,
            now_utc=NOW,
        )


def test_recomputed_manifest_cannot_self_register_a_source_free_template() -> None:
    receipt, capability = _receipt(source_free=True)
    forged = copy.deepcopy(receipt)
    forged["manifest"]["sourceFreeRefs"].append({
        "collectorId": "prompt_input",
        "fragmentId": "fragment_forged_template",
        "ordinal": 1,
        "inputType": "fixed_system_template",
        "inputId": "customer_document_disguised_as_template",
        "inputVersion": "v1",
        **_text_binding("客户私密材料"),
    })
    forged["manifestSha256"] = projection_input_manifest_fingerprint(
        forged["manifest"]
    )
    # The persisted selection receipt binds the original authority selection;
    # recomputing only the outer manifest hash is no longer structurally valid.
    with pytest.raises(ValueError, match="authority selection receipt"):
        validate_workspace_answer_input_manifest_v3(forged)


def test_provider_binding_changes_with_exact_serialized_bytes() -> None:
    receipt, capability = _receipt()
    first = bind_workspace_answer_provider_call_v3(
        receipt=receipt,
        provider_id="volcengine",
        model_id="doubao-test",
        exact_request_bytes=b'{"a":1,"b":2}',
        request_attempt=1,
        resolver_capability=capability,
        now_utc=NOW,
    ).audit_receipt()
    with pytest.raises(ValueError, match="consumed|new attempt"):
        bind_workspace_answer_provider_call_v3(
            receipt=receipt,
            provider_id="volcengine",
            model_id="doubao-test",
            exact_request_bytes=b'{"b":2,"a":1}',
            request_attempt=1,
            resolver_capability=capability,
            now_utc=NOW,
        )

    retry_capability = _capability(_bundle())
    retry_args = _args(retry_capability)
    retry_args["projection_id"] = "msg_answer_2"
    retry_args["request_attempt"] = 2
    retry_args["nonce"] = "nonce_retry_234567890abcdef"
    retry_receipt = build_workspace_answer_input_manifest_v3(**retry_args)
    second = bind_workspace_answer_provider_call_v3(
        receipt=retry_receipt,
        provider_id="volcengine",
        model_id="doubao-test",
        exact_request_bytes=b'{"b":2,"a":1}',
        request_attempt=2,
        resolver_capability=retry_capability,
        now_utc=NOW,
    ).audit_receipt()
    assert first["exactRequestSha256"] != second["exactRequestSha256"]
    assert first["nonce"] != second["nonce"]
    assert first["requestAttempt"] != second["requestAttempt"]


def test_concurrent_provider_binding_consumes_attempt_exactly_once() -> None:
    receipt, capability = _receipt()

    def bind_once() -> str:
        try:
            bind_workspace_answer_provider_call_v3(
                receipt=receipt,
                provider_id="volcengine",
                model_id="doubao-test",
                exact_request_bytes=b'{"input":"sealed"}',
                request_attempt=1,
                resolver_capability=capability,
                now_utc=NOW,
            )
            return "bound"
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _index: bind_once(), range(2)))
    assert outcomes.count("bound") == 1
    assert sum("consumed" in outcome for outcome in outcomes) == 1


def test_production_feature_code_cannot_mint_with_exact_trusted_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exact labels still cannot replace an external composition-root grant."""

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with pytest.raises(
        TypeError,
        match="composition root|feature code cannot mint|not integrated",
    ):
        _bind_trusted_resolver_capability(
            resolver_id="trusted_context_resolver",
            resolver_version="r3",
            resolve=lambda _request: copy.deepcopy(_bundle()),
            recheck=lambda _phase, _manifest, _now: {},
            registered_templates={},
        )


def test_revoke_between_call_and_publication_fails_closed() -> None:
    state = {"status": "active"}
    receipt, capability = _receipt(state=state)
    binding = _provider_binding(receipt, capability)
    state["status"] = "revoked"
    with pytest.raises(ValueError, match="not active|fresh live authority"):
        bind_workspace_answer_publication_v3(
            receipt=receipt,
            provider_call_binding=binding,
            answer="此前可用，现在撤回。",
            citations=[{
                "citationId": "citation_1",
                "fragmentId": "fragment_doc_1",
                "authorityType": "knowledge_document",
                "authorityId": "kd_1",
                "authorityVersion": "kv_4",
            }],
            resolver_capability=capability,
            now_utc=NOW,
        )


def test_expiry_attempt_nonce_and_typed_parent_are_enforced() -> None:
    capability = _capability(_bundle())
    args = _args(capability)
    args["expires_at"] = args["issued_at"]
    with pytest.raises(ValueError, match="after issuedAt"):
        build_workspace_answer_input_manifest_v3(**args)

    args = _args(capability)
    args["nonce"] = "short"
    with pytest.raises(ValueError, match="nonce"):
        build_workspace_answer_input_manifest_v3(**args)

    args = _args(capability)
    args["parent"] = {
        "parentType": "prior_answer_manifest",
        "parentId": "msg_answer_0",
        "parentVersion": "av_1",
        "parentManifestSha256": "c" * 64,
    }
    receipt = build_workspace_answer_input_manifest_v3(**args)
    assert receipt["manifest"]["parent"]["parentManifestSha256"] == "c" * 64
    with pytest.raises(ValueError, match="attempt mismatch"):
        bind_workspace_answer_provider_call_v3(
            receipt=receipt,
            provider_id="volcengine",
            model_id="doubao-test",
            exact_request_bytes=b"{}",
            request_attempt=2,
            resolver_capability=capability,
            now_utc=NOW,
        )


def test_expired_manifest_cannot_be_called_or_replayed() -> None:
    receipt, capability = _receipt()
    with pytest.raises(ValueError, match="not active"):
        bind_workspace_answer_provider_call_v3(
            receipt=receipt,
            provider_id="volcengine",
            model_id="doubao-test",
            exact_request_bytes=b"{}",
            request_attempt=1,
            resolver_capability=capability,
            now_utc="2026-07-23T12:10:00Z",
        )


def test_live_capabilities_cannot_be_pickled() -> None:
    receipt, capability = _receipt()
    binding = _provider_binding(receipt, capability)
    with pytest.raises(TypeError, match="not serializable"):
        pickle.dumps(capability)
    with pytest.raises(TypeError, match="not serializable"):
        pickle.dumps(binding)


def test_recomputed_manifest_hash_does_not_bypass_canonical_shape_gate() -> None:
    receipt, _capability_value = _receipt()
    forged = copy.deepcopy(receipt)
    forged["manifest"]["scope"]["clientId"] = " client_1 "
    forged["manifest"]["authorityRefs"][0]["scope"]["clientId"] = " client_1 "
    forged["manifestSha256"] = projection_input_manifest_fingerprint(
        forged["manifest"]
    )
    with pytest.raises(ValueError, match="not canonical"):
        validate_workspace_answer_input_manifest_v3(forged)


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("collectors", [None]),
        ("authorityRefs", [None]),
        ("sourceFreeRefs", [None]),
        ("requiredCollectors", [7]),
    ],
)
def test_malformed_array_items_fail_closed_without_runtime_crash(
    field: str, bad_value
) -> None:
    receipt, _capability_value = _receipt()
    forged = copy.deepcopy(receipt)
    forged["manifest"][field] = bad_value
    forged["manifestSha256"] = projection_input_manifest_fingerprint(
        forged["manifest"]
    )
    with pytest.raises((TypeError, ValueError)):
        validate_workspace_answer_input_manifest_v3(forged)


def test_source_free_publication_never_accepts_authority_citations() -> None:
    receipt, capability = _receipt(source_free=True)
    binding = _provider_binding(receipt, capability)
    publication = bind_workspace_answer_publication_v3(
        receipt=receipt,
        provider_call_binding=binding,
        answer="这是对原始提问的直接回应。",
        citations=[],
        resolver_capability=capability,
        now_utc=NOW,
    )
    assert publication["citationCount"] == 0
    with pytest.raises(ValueError):
        bind_workspace_answer_publication_v3(
            receipt=receipt,
            provider_call_binding=binding,
            answer="错误引用",
            citations=[{
                "citationId": "citation_1",
                "fragmentId": "fragment_missing",
                "authorityType": "knowledge_document",
                "authorityId": "kd_1",
                "authorityVersion": "kv_4",
            }],
            resolver_capability=capability,
            now_utc=NOW,
        )
