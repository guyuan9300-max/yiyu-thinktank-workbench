"""Independent P0 opposition regressions for the live v3 authority boundary."""

from __future__ import annotations

import copy

import pytest

from app.services.projection_input_manifest import projection_input_manifest_fingerprint
from app.services.workspace_answer_input_manifest_v3 import (
    _bind_trusted_resolver_capability,
    bind_workspace_answer_provider_call_v3,
    build_workspace_answer_input_manifest_v3,
    validate_workspace_answer_provider_call_binding_v3,
)
from test_workspace_answer_input_manifest_v3 import (
    NOW,
    _args,
    _bundle,
    _capability,
    _provider_binding,
    _receipt,
    _text_binding,
)


def test_live_resolver_capability_registry_cannot_be_mutated_after_mint() -> None:
    capability = _capability(_bundle(source_free=True))

    with pytest.raises(
        (AttributeError, TypeError), match="immutable|read.only|mappingproxy"
    ):
        capability._registered_templates["customer_private@v1"] = _text_binding(
            "客户私密材料"
        )


def test_feature_code_cannot_self_register_customer_data_as_a_system_template() -> None:
    bundle = _bundle(source_free=True)
    template = {
        "collectorId": "prompt_input",
        "fragmentId": "fragment_customer_private",
        "ordinal": 1,
        "inputType": "fixed_system_template",
        "inputId": "customer_private",
        "inputVersion": "v1",
        **_text_binding("客户私密材料"),
    }
    bundle["sourceFreeRefs"].append(template)

    with pytest.raises(ValueError, match="customer data|trusted template provenance"):
        _bind_trusted_resolver_capability(
            resolver_id="trusted_context_resolver",
            resolver_version="r3",
            resolve=lambda _request: copy.deepcopy(bundle),
            recheck=lambda _phase, manifest, _now: manifest,
            registered_templates={
                "customer_private@v1": {
                    **{
                        key: template[key]
                        for key in ("textSha256", "textLength", "textByteLength")
                    },
                    "classification": "customer_data",
                    "provenance": "feature_runtime",
                }
            },
        )


def test_recheck_cannot_succeed_by_echoing_the_manifest_it_was_given() -> None:
    bundle = _bundle()
    calls = {"count": 0}

    def resolve(_request: dict) -> dict:
        calls["count"] += 1
        selected = copy.deepcopy(bundle)
        if calls["count"] > 1:
            selected["authorityRefs"][0]["lifecycleState"] = "revoked"
        return selected

    echo_capability = _bind_trusted_resolver_capability(
        resolver_id="trusted_context_resolver",
        resolver_version="r3",
        resolve=resolve,
        recheck=lambda _phase, manifest, _now: copy.deepcopy(manifest),
        registered_templates={},
    )
    receipt = build_workspace_answer_input_manifest_v3(**_args(echo_capability))

    with pytest.raises(ValueError, match="not active|fresh live authority"):
        _provider_binding(receipt, echo_capability)
    assert calls["count"] == 2


@pytest.mark.parametrize("replay_kind", ["scope", "parent", "attempt"])
def test_recomputed_manifest_cannot_replay_across_authority_dimensions(
    replay_kind: str,
) -> None:
    receipt, echo_capability = _receipt()
    forged = copy.deepcopy(receipt)
    request_attempt = 1
    if replay_kind == "scope":
        forged["manifest"]["scope"]["clientId"] = "client_2"
        for ref in forged["manifest"]["authorityRefs"]:
            ref["scope"]["clientId"] = "client_2"
    elif replay_kind == "parent":
        forged["manifest"]["parent"] = {
            "parentType": "prior_answer_manifest",
            "parentId": "attacker_parent",
            "parentVersion": "attacker_v1",
            "parentManifestSha256": "b" * 64,
        }
    else:
        request_attempt = 2
        forged["manifest"]["requestAttempt"] = request_attempt
        forged["manifest"]["nonce"] = "nonce_attacker_1234567890"
    forged["manifestSha256"] = projection_input_manifest_fingerprint(
        forged["manifest"]
    )

    with pytest.raises(ValueError, match="authority selection receipt|live authority|replay"):
        bind_workspace_answer_provider_call_v3(
            receipt=forged,
            provider_id="volcengine",
            model_id="doubao-test",
            exact_request_bytes=b"{}",
            request_attempt=request_attempt,
            resolver_capability=echo_capability,
            now_utc=NOW,
        )


def test_live_provider_call_binding_cannot_be_repointed_by_mutating_its_receipt() -> None:
    receipt, capability = _receipt()
    binding = _provider_binding(receipt, capability)
    forged = copy.deepcopy(receipt)
    forged["manifest"]["parent"] = {
        "parentType": "prior_answer_manifest",
        "parentId": "attacker_parent",
        "parentVersion": "attacker_v1",
        "parentManifestSha256": "b" * 64,
    }
    forged["manifestSha256"] = projection_input_manifest_fingerprint(
        forged["manifest"]
    )

    with pytest.raises((AttributeError, TypeError), match="immutable|read.only|mappingproxy"):
        binding._audit_receipt["manifestSha256"] = forged["manifestSha256"]
    # Mutating the detached audit copy also cannot repoint the live token.
    audit_copy = binding.audit_receipt()
    audit_copy["manifestSha256"] = forged["manifestSha256"]
    validate_workspace_answer_provider_call_binding_v3(
        binding=binding,
        receipt=receipt,
    )
