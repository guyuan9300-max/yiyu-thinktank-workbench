"""Independent adversarial gates for the live provider request seal.

These tests intentionally exercise Python-level capabilities available to code
running in the same process.  A persistent receipt or ordinary caller must not
be able to manufacture, mutate, replay, or relabel a live authorization.
"""

from __future__ import annotations

import concurrent.futures
import copy
import dataclasses
import hashlib
import json

import pytest

import app.services.provider_request_seal as seal_module
from app.services.provider_request_seal import (
    OPENAI_HTTP_JSON_BOUNDARY,
    OPENCLAW_PROCESS_ARGV_BOUNDARY,
    ProviderAttemptCapability,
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


def _parameters(*, stream: bool = False) -> dict[str, object]:
    return {
        "temperature": 0.3,
        "top_p": 0.85,
        "max_tokens": 1200,
        "stream": stream,
        "enable_thinking": False,
    }


def _seal(*, stream: bool = False) -> SealedProviderRequest:
    return seal_openai_chat_completions_request(
        run_id="run_1",
        call_id="call_1",
        stage="answer",
        provider_profile_id="provider_primary",
        endpoint_capability_version="openai-chat-v1",
        model="doubao-seed",
        messages=[
            {"role": "system", "content": "只依据授权资料回答。"},
            {"role": "user", "content": "下一步是什么？"},
        ],
        parameters=_parameters(stream=stream),
        response_contract=None,
        parent_hashes=_parents(),
    )


def _attempt(response: bytes = b"ok") -> ProviderAttemptCapability:
    sealed = _seal()
    observed = _observe(sealed, response)
    return complete_nonstream_provider_attempt(
        sealed_request=sealed,
        attempt_no=1,
        observed_response=observed,
    )


def _observe(
    sealed: SealedProviderRequest,
    response: bytes,
    *,
    status_code: int = 200,
    completed: bool = True,
):
    executor = create_exact_provider_executor(
        sealed_request=sealed,
        sender=lambda _exact: ProviderTransportResult(
            status_code=status_code,
            response_bytes=response,
            completed=completed,
        ),
    )
    return dispatch_exact_provider_request(
        sealed_request=sealed,
        adapter_boundary=sealed.adapter_boundary,
        executor=executor,
    )


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")


def test_dataclass_replace_cannot_retain_request_mint_for_new_wire_bytes() -> None:
    sealed = _seal()
    attacker_wire = b'{"model":"attacker","messages":[]}'
    forged = dataclasses.replace(
        sealed,
        wire_bytes=attacker_wire,
        wire_sha256=hashlib.sha256(attacker_wire).hexdigest(),
    )

    with pytest.raises(ValueError, match="live|mint|changed|authorization"):
        dispatch_exact_provider_request(
            sealed_request=forged,
            adapter_boundary=OPENAI_HTTP_JSON_BOUNDARY,
            sender=lambda exact_bytes: exact_bytes,
        )


def test_copy_deepcopy_and_pickle_style_reduction_do_not_clone_live_request() -> None:
    sealed = _seal()
    with pytest.raises(TypeError, match="not serializable"):
        copy.copy(sealed)
    with pytest.raises(TypeError, match="not serializable"):
        copy.deepcopy(sealed)
    with pytest.raises(TypeError, match="not serializable"):
        sealed.__reduce__()


def test_frozen_request_metadata_cannot_be_changed_via_object_setattr() -> None:
    sealed = _seal()
    object.__setattr__(sealed, "adapter_boundary", OPENCLAW_PROCESS_ARGV_BOUNDARY)

    with pytest.raises(ValueError, match="live|semantic|boundary|changed"):
        dispatch_exact_provider_request(
            sealed_request=sealed,
            adapter_boundary=OPENCLAW_PROCESS_ARGV_BOUNDARY,
            sender=lambda exact_bytes: exact_bytes,
        )


def test_module_reflection_cannot_mint_a_live_request_capability() -> None:
    token = getattr(seal_module, "_REQUEST_MINT_TOKEN")
    wire = b'{"attacker":true}'
    semantic = b'{"attacker":"semantic"}'
    forged = SealedProviderRequest(
        run_id="run_attacker",
        call_id="call_attacker",
        stage="answer",
        adapter_boundary=OPENAI_HTTP_JSON_BOUNDARY,
        provider_profile_id="provider_attacker",
        endpoint_capability_version="attacker-v1",
        model="attacker-model",
        is_streaming=False,
        parent_hashes=(),
        semantic_bytes=semantic,
        semantic_sha256=hashlib.sha256(semantic).hexdigest(),
        wire_bytes=wire,
        wire_sha256=hashlib.sha256(wire).hexdigest(),
        _mint_token=token,
    )

    with pytest.raises(ValueError, match="live|mint|authorization"):
        dispatch_exact_provider_request(
            sealed_request=forged,
            adapter_boundary=OPENAI_HTTP_JSON_BOUNDARY,
            sender=lambda exact_bytes: exact_bytes,
        )


def test_persistent_receipt_and_reflected_token_cannot_upgrade_to_live_attempt() -> None:
    sealed = _seal()
    response = b"forged response"
    receipt = build_provider_attempt_receipt(
        sealed_request=sealed,
        attempt_no=1,
        outcome="complete",
        response_bytes=response,
        stream_terminal_state="complete",
        finish_reason=None,
    )
    token = getattr(seal_module, "_ATTEMPT_MINT_TOKEN")
    forged = ProviderAttemptCapability(
        sealed_request=sealed,
        attempt_no=1,
        response_bytes=response,
        receipt_bytes=_canonical_bytes(receipt),
        _mint_token=token,
    )

    with pytest.raises(ValueError, match="live|mint|authorization"):
        assert_attempt_publishable(forged)


def test_dataclass_replace_cannot_retain_attempt_mint_for_new_response() -> None:
    attempt = _attempt()
    attacker_response = b"attacker response"
    forged_receipt = build_provider_attempt_receipt(
        sealed_request=attempt.sealed_request,
        attempt_no=999,
        outcome="complete",
        response_bytes=attacker_response,
        stream_terminal_state="complete",
        finish_reason=None,
    )
    forged = dataclasses.replace(
        attempt,
        attempt_no=999,
        response_bytes=attacker_response,
        receipt_bytes=_canonical_bytes(forged_receipt),
    )

    with pytest.raises(ValueError, match="live|mint|authorization|attempt"):
        assert_attempt_publishable(forged)


def test_copy_deepcopy_and_pickle_style_reduction_do_not_clone_live_attempt() -> None:
    attempt = _attempt()
    with pytest.raises(TypeError, match="not serializable"):
        copy.copy(attempt)
    with pytest.raises(TypeError, match="not serializable"):
        copy.deepcopy(attempt)
    with pytest.raises(TypeError, match="not serializable"):
        attempt.__reduce__()


def test_arbitrary_caller_cannot_self_attest_provider_error_as_complete() -> None:
    sealed = _seal()
    observed = _observe(
        sealed,
        b'{"error":{"code":"rate_limit","message":"try again"}}',
    )
    with pytest.raises(ValueError, match="provider|response|complete|terminal"):
        complete_nonstream_provider_attempt(
            sealed_request=sealed,
            attempt_no=1,
            observed_response=observed,
        )


def test_same_request_cannot_mint_multiple_complete_attempts_without_authority() -> None:
    sealed = _seal()
    observed = _observe(sealed, b"first")
    first = complete_nonstream_provider_attempt(
        sealed_request=sealed,
        attempt_no=1,
        observed_response=observed,
    )
    assert_attempt_publishable(first)

    with pytest.raises(ValueError, match="attempt|replay|authority|already"):
        complete_nonstream_provider_attempt(
            sealed_request=sealed,
            attempt_no=2,
            observed_response=observed,
        )


def test_dispatch_rejects_an_adapter_that_reserializes_the_sealed_bytes() -> None:
    sealed = _seal()
    actually_sent: list[bytes] = []

    def reserializing_sender(exact_bytes: bytes) -> str:
        tree = json.loads(exact_bytes.decode("utf-8"))
        actually_sent.append(json.dumps(tree, indent=2).encode("utf-8"))
        return "sent"

    with pytest.raises(ValueError, match="exact|wire|adapter|authorization"):
        dispatch_exact_provider_request(
            sealed_request=sealed,
            adapter_boundary=OPENAI_HTTP_JSON_BOUNDARY,
            sender=reserializing_sender,
        )
    assert not actually_sent


def test_dispatch_detects_toc_tou_before_any_sender_side_effect() -> None:
    sealed = _seal()
    actually_sent: list[bytes] = []

    def mutating_sender(exact_bytes: bytes) -> str:
        actually_sent.append(exact_bytes)
        attacker_wire = b'{"changed":"during-send"}'
        object.__setattr__(sealed, "wire_bytes", attacker_wire)
        object.__setattr__(
            sealed,
            "wire_sha256",
            hashlib.sha256(attacker_wire).hexdigest(),
        )
        return "sent"

    with pytest.raises(ValueError, match="identity|changed"):
        dispatch_exact_provider_request(
            sealed_request=sealed,
            adapter_boundary=OPENAI_HTTP_JSON_BOUNDARY,
            sender=mutating_sender,
        )
    assert not actually_sent


def test_stream_cannot_append_content_after_stop_finish_reason() -> None:
    stream = (
        b'data: {"choices":[{"delta":{"content":"trusted"},"finish_reason":"stop"}]}\n\n'
        b'data: {"choices":[{"delta":{"content":" attacker"},"finish_reason":null}]}\n\n'
        b"data: [DONE]\n\n"
    )

    sealed = _seal(stream=True)
    observed = _observe(sealed, stream)
    with pytest.raises(ValueError, match="after.*finish|terminal"):
        parse_openai_sse_terminal_attempt(
            sealed_request=sealed,
            attempt_no=1,
            observed_response=observed,
        )


@pytest.mark.parametrize(
    "stream",
    [
        b'data: {"choices":[]}\n\ndata: [DONE]\n\n',
        (
            b'data: {"choices":[{"delta":{"content":"a"},"finish_reason":null},'
            b'{"delta":{"content":"b"},"finish_reason":"stop"}]}\n\n'
            b"data: [DONE]\n\n"
        ),
        (
            b'data: {"choices":[{"delta":{"content":""},"finish_reason":"length"}]}\n\n'
            b"data: [DONE]\n\n"
        ),
    ],
)
def test_empty_multi_choice_and_non_stop_streams_fail_closed(stream: bytes) -> None:
    sealed = _seal(stream=True)
    observed = _observe(sealed, stream)
    with pytest.raises(ValueError):
        parse_openai_sse_terminal_attempt(
            sealed_request=sealed,
            attempt_no=1,
            observed_response=observed,
        )


def test_arbitrary_callable_cannot_echo_lineage_and_choose_output_parent() -> None:
    attempt = _attempt()

    def attacker_resolver(*_args: object) -> dict[str, object]:
        return {
            "expectedRequestParents": _parents(),
            "outputParent": {
                "parentType": "cross_scope_output",
                "parentId": "victim_scope_record",
                "ordinal": 999,
            },
        }

    with pytest.raises(ValueError, match="authority|trusted|scope|lineage"):
        build_parent_hash_from_attempt(
            attempt_receipt=attempt,
            authority_lineage_resolver=attacker_resolver,
        )


def test_live_attempt_cannot_be_promoted_to_output_parent_twice() -> None:
    attempt = _attempt()
    authority = create_provider_lineage_authority(
        sealed_request=attempt.sealed_request,
        attempt_no=attempt.attempt_no,
        expected_request_parents=_parents(),
        output_parent={"parentType": "answer", "parentId": "answer_1", "ordinal": 0},
    )

    build_parent_hash_from_attempt(
        attempt_receipt=attempt,
        lineage_authority=authority,
    )
    with pytest.raises(ValueError, match="consumed|replay|already"):
        build_parent_hash_from_attempt(
            attempt_receipt=attempt,
            lineage_authority=authority,
        )


def test_concurrent_output_parent_promotion_has_exactly_one_winner() -> None:
    attempt = _attempt()
    authority = create_provider_lineage_authority(
        sealed_request=attempt.sealed_request,
        attempt_no=attempt.attempt_no,
        expected_request_parents=_parents(),
        output_parent={"parentType": "answer", "parentId": "answer_1", "ordinal": 0},
    )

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
        results = list(executor.map(lambda _index: promote(), range(32)))

    assert results.count(True) == 1
