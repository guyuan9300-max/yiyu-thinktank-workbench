from __future__ import annotations

import concurrent.futures
import copy
import dataclasses
import hashlib
import json
import math
import pickle

import pytest

from app.services.provider_request_seal import (
    OPENAI_HTTP_JSON_BOUNDARY,
    OPENCLAW_PROCESS_ARGV_BOUNDARY,
    ProviderTransportResult,
    SealedProviderRequest,
    assert_attempt_publishable,
    build_parent_hash_from_attempt,
    build_provider_attempt_receipt,
    complete_nonstream_provider_attempt,
    create_exact_provider_executor,
    create_provider_lineage_authority,
    dispatch_exact_provider_request,
    parse_openai_sse_terminal_attempt,
    seal_openai_chat_completions_request,
    seal_openclaw_process_request,
    validate_provider_attempt_receipt,
    validate_provider_request_receipt,
)


def _parents() -> list[dict[str, object]]:
    return [
        {
            "parentType": "input_manifest",
            "parentId": "manifest_1",
            "ordinal": 0,
            "sha256": "a" * 64,
        }
    ]


def _messages() -> list[dict[str, str]]:
    return [
        {"role": "system", "content": "只依据授权资料回答。"},
        {"role": "user", "content": "项目下一步是什么？"},
    ]


def _parameters() -> dict[str, object]:
    return {
        "temperature": 0.3,
        "top_p": 0.85,
        "max_tokens": 1200,
        "stream": False,
        "enable_thinking": False,
    }


def _response_contract() -> dict[str, object]:
    return {
        "kind": "json_schema",
        "name": "answer_outline",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"title": {"type": "string"}},
            "required": ["title"],
        },
    }


def _authority_lineage_resolver(
    run_id: str,
    call_id: str,
    stage: str,
    attempt_no: int,
) -> dict[str, object]:
    assert (run_id, call_id, stage, attempt_no) == (
        "run_1",
        "call_outline_1",
        "outline",
        1,
    )
    return {
        "expectedRequestParents": _parents(),
        "outputParent": {
            "parentType": "section_response",
            "parentId": "section_1",
            "ordinal": 1,
        },
    }


def _observe(
    sealed: object,
    response_bytes: bytes,
    *,
    status_code: int = 200,
    completed: bool = True,
):
    executor = create_exact_provider_executor(
        sealed_request=sealed,
        sender=lambda exact_bytes: ProviderTransportResult(
            status_code=status_code,
            response_bytes=response_bytes,
            completed=completed,
        ),
    )
    return dispatch_exact_provider_request(
        sealed_request=sealed,
        adapter_boundary=sealed.adapter_boundary,
        executor=executor,
    )


def _lineage_authority(
    sealed: object,
    *,
    attempt_no: int = 1,
    output_parent: dict[str, object] | None = None,
):
    return create_provider_lineage_authority(
        sealed_request=sealed,
        attempt_no=attempt_no,
        expected_request_parents=_parents(),
        output_parent=output_parent
        or {
            "parentType": "section_response",
            "parentId": "section_1",
            "ordinal": 1,
        },
    )


def _seal(**overrides: object):
    values: dict[str, object] = {
        "run_id": "run_1",
        "call_id": "call_outline_1",
        "stage": "outline",
        "provider_profile_id": "provider_primary",
        "endpoint_capability_version": "openai-chat-v1",
        "model": "doubao-seed",
        "messages": _messages(),
        "parameters": _parameters(),
        "response_contract": _response_contract(),
        "parent_hashes": _parents(),
    }
    values.update(overrides)
    return seal_openai_chat_completions_request(**values)


def _rehash_attempt(receipt: dict[str, object]) -> None:
    body = dict(receipt)
    body.pop("attemptReceiptSha256", None)
    canonical = json.dumps(
        body,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    receipt["attemptReceiptSha256"] = hashlib.sha256(canonical).hexdigest()


def _rebind_and_rehash_attempt(receipt: dict[str, object]) -> None:
    request_body = {
        "contractVersion": "PROVIDER-REQUEST-SEAL-RECEIPT-v1",
        "requestContractVersion": "PROVIDER-REQUEST-SEAL-v1",
        "runId": receipt["runId"],
        "callId": receipt["callId"],
        "stage": receipt["stage"],
        "adapterBoundary": receipt["adapterBoundary"],
        "providerProfileId": receipt["providerProfileId"],
        "endpointCapabilityVersion": receipt["endpointCapabilityVersion"],
        "model": receipt["model"],
        "isStreaming": receipt["isStreaming"],
        "semanticSha256": receipt["semanticSha256"],
        "semanticByteLength": receipt["semanticByteLength"],
        "wireSha256": receipt["wireSha256"],
        "wireByteLength": receipt["wireByteLength"],
        "parentHashes": receipt["parentHashes"],
    }
    canonical = json.dumps(
        request_body,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    receipt["requestReceiptSha256"] = hashlib.sha256(canonical).hexdigest()
    _rehash_attempt(receipt)


def test_canonical_json_is_deterministic_utf8_and_is_the_exact_wire_body() -> None:
    left = _seal()
    parameters = {
        "stream": False,
        "max_tokens": 1200,
        "top_p": 0.85,
        "enable_thinking": False,
        "temperature": 0.3,
    }
    right = _seal(parameters=parameters)

    assert left.adapter_boundary == OPENAI_HTTP_JSON_BOUNDARY
    assert left.semantic_sha256 == right.semantic_sha256
    assert left.wire_sha256 == right.wire_sha256
    assert hashlib.sha256(left.wire_bytes).hexdigest() == left.wire_sha256
    assert left.wire_bytes.startswith(b'{"enable_thinking":false')
    assert "项目下一步是什么？".encode("utf-8") in left.wire_bytes
    assert b"\\u9879" not in left.wire_bytes


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("system", "不得臆测。"),
        ("user", "项目风险是什么？"),
        ("model", "doubao-pro"),
        ("temperature", 0.4),
        ("top_p", 0.9),
        ("max_tokens", 1300),
        ("stream", True),
        ("enable_thinking", True),
        ("schema_name", "different_outline"),
        ("schema", {"type": "array", "items": {"type": "string"}}),
    ],
)
def test_every_provider_visible_byte_or_parameter_changes_the_seal(
    field: str,
    replacement: object,
) -> None:
    baseline = _seal()
    messages = _messages()
    parameters = _parameters()
    response_contract = _response_contract()
    overrides: dict[str, object] = {}
    if field == "system":
        messages[0]["content"] = str(replacement)
        overrides["messages"] = messages
    elif field == "user":
        messages[1]["content"] = str(replacement)
        overrides["messages"] = messages
    elif field in parameters:
        parameters[field] = replacement
        overrides["parameters"] = parameters
    elif field == "schema_name":
        response_contract["name"] = replacement
        overrides["response_contract"] = response_contract
    elif field == "schema":
        response_contract["schema"] = replacement
        overrides["response_contract"] = response_contract
    else:
        overrides[field] = replacement

    changed = _seal(**overrides)
    assert changed.semantic_sha256 != baseline.semantic_sha256
    assert changed.wire_sha256 != baseline.wire_sha256


@pytest.mark.parametrize(
    "mutator",
    [
        lambda values: values["messages"][0].update({"attacker": True}),
        lambda values: values["parameters"].update({"seed": 7}),
        lambda values: values["response_contract"].update({"attacker": True}),
        lambda values: values["parent_hashes"][0].update({"attacker": True}),
    ],
)
def test_contract_objects_are_closed_at_every_typed_depth(mutator) -> None:
    values = {
        "messages": _messages(),
        "parameters": _parameters(),
        "response_contract": _response_contract(),
        "parent_hashes": _parents(),
    }
    mutator(values)
    with pytest.raises(ValueError, match="fields"):
        _seal(**values)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, True, "0.3"])
def test_numeric_parameters_reject_non_finite_boolean_and_text(value: object) -> None:
    parameters = _parameters()
    parameters["temperature"] = value
    with pytest.raises(ValueError, match="temperature"):
        _seal(parameters=parameters)


def test_invalid_role_lone_surrogate_and_bad_parent_hash_fail_closed() -> None:
    messages = _messages()
    messages[0]["role"] = "root"
    with pytest.raises(ValueError, match="role"):
        _seal(messages=messages)

    messages = _messages()
    messages[1]["content"] = "bad\ud800text"
    with pytest.raises(ValueError, match="Unicode|UTF-8"):
        _seal(messages=messages)

    parents = _parents()
    parents[0]["sha256"] = "not-a-hash"
    with pytest.raises(ValueError, match="sha256"):
        _seal(parent_hashes=parents)


def test_mutating_caller_inputs_after_sealing_cannot_change_retained_bytes() -> None:
    messages = _messages()
    parameters = _parameters()
    contract = _response_contract()
    parents = _parents()
    sealed = _seal(
        messages=messages,
        parameters=parameters,
        response_contract=contract,
        parent_hashes=parents,
    )
    original = (sealed.semantic_bytes, sealed.wire_bytes, sealed.receipt())

    messages[1]["content"] = "被篡改"
    parameters["max_tokens"] = 1
    contract["schema"]["properties"] = {}
    parents[0]["sha256"] = "b" * 64

    assert (sealed.semantic_bytes, sealed.wire_bytes, sealed.receipt()) == original


def test_persistent_request_receipt_contains_no_prompt_or_payload_copy() -> None:
    sealed = _seal()
    receipt = sealed.receipt()
    serialized = repr(receipt)

    assert "项目下一步是什么" not in serialized
    assert "只依据授权资料回答" not in serialized
    assert "messages" not in receipt
    assert "wireBytes" not in receipt
    assert receipt["semanticSha256"] == sealed.semantic_sha256
    assert receipt["wireSha256"] == sealed.wire_sha256
    assert receipt["semanticByteLength"] == len(sealed.semantic_bytes)
    assert receipt["wireByteLength"] == len(sealed.wire_bytes)
    validate_provider_request_receipt(receipt)

    tampered = copy.deepcopy(receipt)
    tampered["model"] = "attacker-model"
    with pytest.raises(ValueError, match="changed"):
        validate_provider_request_receipt(tampered)

    extra = copy.deepcopy(receipt)
    extra["rawPrompt"] = "leak"
    with pytest.raises(ValueError, match="fields"):
        validate_provider_request_receipt(extra)


def test_parent_hash_is_semantically_bound_but_not_injected_into_provider_wire() -> None:
    baseline = _seal()
    changed_parents = _parents()
    changed_parents[0]["sha256"] = "b" * 64
    changed = _seal(parent_hashes=changed_parents)

    assert changed.semantic_sha256 != baseline.semantic_sha256
    assert changed.wire_sha256 == baseline.wire_sha256


def test_attempt_receipts_are_body_free_and_retries_keep_request_identity() -> None:
    sealed = _seal()
    first = build_provider_attempt_receipt(
        sealed_request=sealed,
        attempt_no=1,
        outcome="complete",
        response_bytes="完成回答".encode("utf-8"),
        stream_terminal_state="complete",
        finish_reason="stop",
    )
    second = build_provider_attempt_receipt(
        sealed_request=sealed,
        attempt_no=2,
        outcome="complete",
        response_bytes="完成回答".encode("utf-8"),
        stream_terminal_state="complete",
        finish_reason="stop",
    )

    assert first["semanticSha256"] == second["semanticSha256"]
    assert first["wireSha256"] == second["wireSha256"]
    assert first["attemptReceiptSha256"] != second["attemptReceiptSha256"]
    assert first["requestReceiptSha256"] == sealed.receipt()["requestReceiptSha256"]
    assert "完成回答" not in repr(first)
    validate_provider_attempt_receipt(first)
    validate_provider_attempt_receipt(second)


def test_model_fallback_is_a_new_seal_but_remains_the_same_logical_call() -> None:
    primary = _seal(model="doubao-seed")
    fallback = _seal(model="doubao-pro")

    assert primary.run_id == fallback.run_id
    assert primary.call_id == fallback.call_id
    assert primary.semantic_sha256 != fallback.semantic_sha256
    assert primary.wire_sha256 != fallback.wire_sha256


@pytest.mark.parametrize("terminal_state", ["incomplete", "failed"])
def test_streaming_non_complete_attempt_cannot_publish_or_become_parent(
    terminal_state: str,
) -> None:
    parameters = _parameters()
    parameters["stream"] = True
    sealed = _seal(parameters=parameters, response_contract=None)
    attempt = build_provider_attempt_receipt(
        sealed_request=sealed,
        attempt_no=1,
        outcome=terminal_state,
        response_bytes=b"partial" if terminal_state == "incomplete" else None,
        stream_terminal_state=terminal_state,
        finish_reason=None,
    )

    with pytest.raises(ValueError, match="live terminal attempt capability"):
        assert_attempt_publishable(attempt)
    with pytest.raises(ValueError, match="live terminal attempt capability"):
        build_parent_hash_from_attempt(
            attempt_receipt=attempt,
            parent_type="section_response",
            parent_id="section_1",
            ordinal=1,
        )


def test_streaming_complete_attempt_can_become_a_parent_hash() -> None:
    parameters = _parameters()
    parameters["stream"] = True
    sealed = _seal(parameters=parameters, response_contract=None)
    response = "完整分段".encode("utf-8")
    sse = (
        b'data: {"choices":[{"delta":{"content":"'
        + response
        + b'"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
    )
    attempt = parse_openai_sse_terminal_attempt(
        sealed_request=sealed,
        attempt_no=1,
        observed_response=_observe(sealed, sse),
    )

    assert_attempt_publishable(attempt)
    parent = build_parent_hash_from_attempt(
        attempt_receipt=attempt,
        lineage_authority=_lineage_authority(sealed),
    )
    assert parent == {
        "parentType": "section_response",
        "parentId": "section_1",
        "ordinal": 1,
        "sha256": hashlib.sha256(response).hexdigest(),
    }


def test_tampered_attempt_receipt_is_rejected() -> None:
    attempt = build_provider_attempt_receipt(
        sealed_request=_seal(),
        attempt_no=1,
        outcome="complete",
        response_bytes=b"ok",
        stream_terminal_state="complete",
        finish_reason="stop",
    )
    tampered = copy.deepcopy(attempt)
    tampered["responseSha256"] = "f" * 64

    with pytest.raises(ValueError, match="changed"):
        validate_provider_attempt_receipt(tampered)


def test_attempt_rejects_unknown_adapter_boundary_even_after_digest_recalculation() -> None:
    attempt = build_provider_attempt_receipt(
        sealed_request=_seal(),
        attempt_no=1,
        outcome="complete",
        response_bytes=b"ok",
        stream_terminal_state="complete",
        finish_reason="stop",
    )
    attempt["adapterBoundary"] = "forged_provider_boundary"
    _rehash_attempt(attempt)

    with pytest.raises(ValueError, match="adapter boundary"):
        validate_provider_attempt_receipt(attempt)


def test_attempt_rejects_request_receipt_unbinding_after_digest_recalculation() -> None:
    sealed = _seal()
    attempt = build_provider_attempt_receipt(
        sealed_request=sealed,
        attempt_no=1,
        outcome="complete",
        response_bytes=b"ok",
        stream_terminal_state="complete",
        finish_reason="stop",
    )
    attempt["requestReceiptSha256"] = "f" * 64
    _rehash_attempt(attempt)

    with pytest.raises(ValueError, match="request receipt"):
        validate_provider_attempt_receipt(attempt)


@pytest.mark.parametrize("length_field", ["semanticByteLength", "wireByteLength"])
def test_attempt_rejects_zero_request_byte_length_even_after_resealing(
    length_field: str,
) -> None:
    attempt = build_provider_attempt_receipt(
        sealed_request=_seal(),
        attempt_no=1,
        outcome="complete",
        response_bytes=b"ok",
        stream_terminal_state="complete",
        finish_reason="stop",
    )
    attempt[length_field] = 0
    _rebind_and_rehash_attempt(attempt)

    with pytest.raises(ValueError, match="positive integer"):
        validate_provider_attempt_receipt(attempt)


def test_failed_attempt_rejects_response_metadata_even_after_digest_recalculation() -> None:
    attempt = build_provider_attempt_receipt(
        sealed_request=_seal(),
        attempt_no=1,
        outcome="failed",
        response_bytes=None,
        stream_terminal_state="failed",
        finish_reason=None,
    )
    attempt["responseSha256"] = hashlib.sha256(b"forged").hexdigest()
    attempt["responseByteLength"] = len(b"forged")
    _rehash_attempt(attempt)

    with pytest.raises(ValueError, match="failed.*response"):
        validate_provider_attempt_receipt(attempt)


def test_public_request_type_cannot_be_self_minted() -> None:
    with pytest.raises((TypeError, ValueError), match="mint|private"):
        SealedProviderRequest(
            run_id="run_1",
            call_id="call_1",
            stage="outline",
            adapter_boundary=OPENAI_HTTP_JSON_BOUNDARY,
            provider_profile_id="provider_primary",
            endpoint_capability_version="openai-chat-v1",
            model="doubao-seed",
            is_streaming=False,
            parent_hashes=(("input_manifest", "manifest_1", 0, "a" * 64),),
            semantic_bytes=b"forged",
            semantic_sha256=hashlib.sha256(b"forged").hexdigest(),
            wire_bytes=b"forged",
            wire_sha256=hashlib.sha256(b"forged").hexdigest(),
        )


def test_resealed_receipt_cannot_authorize_adapter_boundary_swap() -> None:
    attempt = build_provider_attempt_receipt(
        sealed_request=_seal(),
        attempt_no=1,
        outcome="complete",
        response_bytes=b"ok",
        stream_terminal_state="complete",
        finish_reason="stop",
    )
    attempt["adapterBoundary"] = OPENCLAW_PROCESS_ARGV_BOUNDARY
    _rebind_and_rehash_attempt(attempt)

    with pytest.raises(ValueError, match="live.*capability|not publishable"):
        assert_attempt_publishable(attempt)


def test_resealed_incomplete_receipt_cannot_be_promoted_to_complete() -> None:
    parameters = _parameters()
    parameters["stream"] = True
    attempt = build_provider_attempt_receipt(
        sealed_request=_seal(parameters=parameters, response_contract=None),
        attempt_no=1,
        outcome="incomplete",
        response_bytes=b"partial",
        stream_terminal_state="incomplete",
        finish_reason=None,
    )
    attempt["outcome"] = "complete"
    attempt["streamTerminalState"] = "complete"
    attempt["finishReason"] = "stop"
    _rehash_attempt(attempt)

    with pytest.raises(ValueError, match="live.*capability|not publishable"):
        assert_attempt_publishable(attempt)


def test_persisted_receipt_cannot_choose_arbitrary_output_parent() -> None:
    attempt = build_provider_attempt_receipt(
        sealed_request=_seal(),
        attempt_no=1,
        outcome="complete",
        response_bytes=b"ok",
        stream_terminal_state="complete",
        finish_reason="stop",
    )

    with pytest.raises(ValueError, match="live.*capability|authority"):
        build_parent_hash_from_attempt(
            attempt_receipt=attempt,
            parent_type="attacker_parent",
            parent_id="attacker_id",
            ordinal=999,
        )


def test_dispatch_hands_trusted_adapter_only_the_exact_immutable_wire_bytes() -> None:
    sealed = _seal()
    observed: list[bytes] = []
    executor = create_exact_provider_executor(
        sealed_request=sealed,
        sender=lambda exact_bytes: (
            observed.append(exact_bytes)
            or ProviderTransportResult(
                status_code=200,
                response_bytes=b"ok",
                completed=True,
            )
        ),
    )

    result = dispatch_exact_provider_request(
        sealed_request=sealed,
        adapter_boundary=OPENAI_HTTP_JSON_BOUNDARY,
        executor=executor,
    )

    assert result.response_bytes == b"ok"
    assert observed == [sealed.wire_bytes]
    assert observed[0] is sealed.wire_bytes
    with pytest.raises(ValueError, match="different adapter boundary"):
        dispatch_exact_provider_request(
            sealed_request=sealed,
            adapter_boundary=OPENCLAW_PROCESS_ARGV_BOUNDARY,
            executor=executor,
        )


def test_raw_sender_is_rejected_before_any_side_effect() -> None:
    sealed = _seal()
    side_effects: list[bytes] = []

    with pytest.raises(ValueError, match="sender identity|authorization"):
        dispatch_exact_provider_request(
            sealed_request=sealed,
            adapter_boundary=sealed.adapter_boundary,
            sender=lambda exact: side_effects.append(exact),
        )

    assert side_effects == []


def test_executor_identity_is_bound_to_one_exact_request_and_one_dispatch() -> None:
    sealed = _seal()
    sends: list[bytes] = []
    executor = create_exact_provider_executor(
        sealed_request=sealed,
        sender=lambda exact: (
            sends.append(exact)
            or ProviderTransportResult(200, b"ok", True)
        ),
    )
    with pytest.raises(ValueError, match="already has an executor"):
        create_exact_provider_executor(
            sealed_request=sealed,
            sender=lambda exact: ProviderTransportResult(200, b"second", True),
        )
    forged = dataclasses.replace(executor)
    with pytest.raises(ValueError, match="authorization"):
        dispatch_exact_provider_request(
            sealed_request=sealed,
            adapter_boundary=sealed.adapter_boundary,
            executor=forged,
        )
    assert sends == []

    dispatch_exact_provider_request(
        sealed_request=sealed,
        adapter_boundary=sealed.adapter_boundary,
        executor=executor,
    )
    with pytest.raises(ValueError, match="already consumed"):
        dispatch_exact_provider_request(
            sealed_request=sealed,
            adapter_boundary=sealed.adapter_boundary,
            executor=executor,
        )
    assert sends == [sealed.wire_bytes]


def test_controlled_error_observation_cannot_be_relabelled_complete() -> None:
    sealed = _seal()
    error_body = b'{"error":{"code":"rate_limit"}}'
    observation = _observe(sealed, error_body, status_code=200)

    with pytest.raises(ValueError, match="provider error response"):
        complete_nonstream_provider_attempt(
            sealed_request=sealed,
            attempt_no=1,
            observed_response=observation,
        )


def test_raw_lineage_resolver_is_never_authority() -> None:
    sealed = _seal()
    attempt = complete_nonstream_provider_attempt(
        sealed_request=sealed,
        attempt_no=1,
        observed_response=_observe(sealed, b"ok"),
    )

    with pytest.raises(ValueError, match="raw authority lineage"):
        build_parent_hash_from_attempt(
            attempt_receipt=attempt,
            authority_lineage_resolver=_authority_lineage_resolver,
        )


def test_lineage_capability_cannot_be_replaced_or_replayed() -> None:
    sealed = _seal()
    attempt = complete_nonstream_provider_attempt(
        sealed_request=sealed,
        attempt_no=1,
        observed_response=_observe(sealed, b"ok"),
    )
    authority = _lineage_authority(sealed)
    forged = dataclasses.replace(authority)
    with pytest.raises(ValueError, match="authorization"):
        build_parent_hash_from_attempt(
            attempt_receipt=attempt,
            lineage_authority=forged,
        )

    build_parent_hash_from_attempt(
        attempt_receipt=attempt,
        lineage_authority=authority,
    )
    with pytest.raises(ValueError, match="already consumed"):
        build_parent_hash_from_attempt(
            attempt_receipt=attempt,
            lineage_authority=authority,
        )


def test_lineage_promotion_has_exactly_one_concurrent_winner() -> None:
    sealed = _seal()
    attempt = complete_nonstream_provider_attempt(
        sealed_request=sealed,
        attempt_no=1,
        observed_response=_observe(sealed, b"ok"),
    )
    authority = _lineage_authority(sealed)

    def promote() -> bool:
        try:
            build_parent_hash_from_attempt(
                attempt_receipt=attempt,
                lineage_authority=authority,
            )
        except ValueError:
            return False
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(executor.map(lambda _index: promote(), range(32)))

    assert outcomes.count(True) == 1


def test_live_request_and_terminal_capabilities_are_not_serializable() -> None:
    sealed = _seal()
    attempt = complete_nonstream_provider_attempt(
        sealed_request=sealed,
        attempt_no=1,
        observed_response=_observe(sealed, b"ok"),
    )

    with pytest.raises(TypeError, match="not serializable"):
        pickle.dumps(sealed)
    with pytest.raises(TypeError, match="not serializable"):
        pickle.dumps(attempt)
    assert_attempt_publishable(attempt)


def test_authority_resolver_must_match_the_exact_request_parent_set() -> None:
    sealed = _seal()
    attempt = complete_nonstream_provider_attempt(
        sealed_request=sealed,
        attempt_no=1,
        observed_response=_observe(sealed, b"ok"),
    )

    parents = _parents()
    parents[0]["sha256"] = "b" * 64
    wrong_lineage = create_provider_lineage_authority(
        sealed_request=sealed,
        attempt_no=1,
        expected_request_parents=parents,
        output_parent={
            "parentType": "section_response",
            "parentId": "section_1",
            "ordinal": 1,
        },
    )

    with pytest.raises(ValueError, match="parent set"):
        build_parent_hash_from_attempt(
            attempt_receipt=attempt,
            lineage_authority=wrong_lineage,
        )


@pytest.mark.parametrize(
    "sse",
    [
        b'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}\n\n',
        b'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":"length"}]}\n\ndata: [DONE]\n\n',
        b'data: [DONE]\n\ndata: {"choices":[{"delta":{"content":"late"},"finish_reason":"stop"}]}\n\n',
    ],
)
def test_stream_parser_never_mints_terminal_capability_for_incomplete_input(
    sse: bytes,
) -> None:
    parameters = _parameters()
    parameters["stream"] = True
    sealed = _seal(parameters=parameters, response_contract=None)
    with pytest.raises(ValueError, match="complete stop terminal|after its terminal"):
        parse_openai_sse_terminal_attempt(
            sealed_request=sealed,
            attempt_no=1,
            observed_response=_observe(sealed, sse),
        )


def test_empty_complete_response_and_non_stop_stream_are_not_terminal() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        build_provider_attempt_receipt(
            sealed_request=_seal(),
            attempt_no=1,
            outcome="complete",
            response_bytes=b"",
            stream_terminal_state="complete",
            finish_reason="stop",
        )

    parameters = _parameters()
    parameters["stream"] = True
    with pytest.raises(ValueError, match="finish_reason=stop"):
        build_provider_attempt_receipt(
            sealed_request=_seal(parameters=parameters, response_contract=None),
            attempt_no=1,
            outcome="complete",
            response_bytes=b"truncated",
            stream_terminal_state="complete",
            finish_reason="length",
        )


def test_openclaw_seals_exact_process_argv_and_never_claims_http_boundary() -> None:
    messages = _messages()
    full_message = f'{messages[0]["content"]}\n\n---\n\n{messages[1]["content"]}'
    argv = [
        "/usr/bin/python3",
        "/opt/openclaw.py",
        "node",
        "/opt/openclaw.mjs",
        "agent",
        "--agent",
        "main",
        "--message",
        full_message,
        "--json",
    ]
    sealed = seal_openclaw_process_request(
        run_id="run_1",
        call_id="call_outline_1",
        stage="outline",
        provider_profile_id="openclaw_local",
        endpoint_capability_version="openclaw-cli-v1",
        model="openclaw-agent-main",
        messages=messages,
        parameters=_parameters(),
        response_contract=None,
        parent_hashes=_parents(),
        argv=argv,
        message_argument_index=8,
    )

    assert sealed.adapter_boundary == OPENCLAW_PROCESS_ARGV_BOUNDARY
    assert sealed.wire_bytes == b"\0".join(item.encode("utf-8") for item in argv)
    assert sealed.receipt()["adapterBoundary"] == "openclaw_process_argv"
    assert "http" not in sealed.receipt()["adapterBoundary"]

    bad_argv = list(argv)
    bad_argv[8] = "different message"
    with pytest.raises(ValueError, match="message argument"):
        seal_openclaw_process_request(
            run_id="run_1",
            call_id="call_outline_1",
            stage="outline",
            provider_profile_id="openclaw_local",
            endpoint_capability_version="openclaw-cli-v1",
            model="openclaw-agent-main",
            messages=messages,
            parameters=_parameters(),
            response_contract=None,
            parent_hashes=_parents(),
            argv=bad_argv,
            message_argument_index=8,
        )
