"""Independent black-box opposition for the v3 live-authority boundary.

These gates deliberately exercise capabilities available to ordinary feature
code in the same process.  They are separate from the implementation-owned
suite so a green result cannot be obtained by weakening the original seven
opposition cases.
"""

from __future__ import annotations

import copy

import pytest

from app.services.workspace_answer_input_manifest_v3 import (
    _bind_trusted_resolver_capability,
    bind_workspace_answer_provider_call_v3,
    build_workspace_answer_input_manifest_v3,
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


def test_feature_code_cannot_mint_customer_text_by_self_asserting_trusted_labels() -> None:
    """Trust must come from the composition root, not two caller-owned strings."""

    bundle = _bundle(source_free=True)
    customer_text = "客户私密材料"
    template = {
        "collectorId": "prompt_input",
        "fragmentId": "fragment_customer_private",
        "ordinal": 1,
        "inputType": "fixed_system_template",
        "inputId": "customer_private",
        "inputVersion": "v1",
        **_text_binding(customer_text),
    }
    bundle["sourceFreeRefs"].append(template)
    bundle["resolverId"] = "feature_owned_resolver"
    bundle["resolverVersion"] = "feature_v1"

    with pytest.raises(
        (TypeError, ValueError),
        match="composition root|trusted registration|caller|provenance",
    ):
        capability = _bind_trusted_resolver_capability(
            resolver_id="feature_owned_resolver",
            resolver_version="feature_v1",
            resolve=lambda _request: copy.deepcopy(bundle),
            recheck=lambda _phase, manifest, _now: copy.deepcopy(manifest),
            registered_templates={
                "customer_private@v1": {
                    **_text_binding(customer_text),
                    "classification": "trusted_system_instruction",
                    "provenance": "composition_root_static",
                }
            },
        )
        build_workspace_answer_input_manifest_v3(
            **_args(capability, source_free=True)
        )


def test_minted_capability_resolver_callback_cannot_be_repointed() -> None:
    """A live capability must not expose a mutable resolver dispatch slot."""

    capability = _capability(_bundle())

    with pytest.raises(
        (AttributeError, TypeError),
        match="immutable|read.only|trusted resolver",
    ):
        capability._runtime.resolve = lambda _request: _bundle(source_free=True)


def test_one_attempt_and_nonce_cannot_mint_two_provider_call_bindings() -> None:
    """Retries require a new requestAttempt/nonce; one attempt is single-use."""

    receipt, capability = _receipt()
    first = _provider_binding(receipt, capability)
    assert first.audit_receipt()["requestAttempt"] == 1

    with pytest.raises(ValueError, match="replay|consumed|already used"):
        bind_workspace_answer_provider_call_v3(
            receipt=receipt,
            provider_id="volcengine",
            model_id="doubao-test",
            exact_request_bytes=b'{"input":"sealed"}',
            request_attempt=1,
            resolver_capability=capability,
            now_utc=NOW,
        )
