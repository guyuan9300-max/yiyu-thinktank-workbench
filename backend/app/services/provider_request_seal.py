"""Pure, provider-neutral sealing for model requests and attempt receipts.

The sealed request keeps the exact request bytes only in memory so an adapter
can send them without re-serializing.  Persistent receipts deliberately contain
only hashes, byte lengths, lineage, and non-secret routing metadata.  This
module performs no network, file, database, or environment access.

The SHA-256 values are deterministic content identities, not signatures and
not authorization.  A later runtime integration must bind receipts to its
trusted signer or audit root instead of treating a recomputable digest as
proof of who issued a request.

Python reflection is not treated as a security boundary.  Module tokens and
dataclass construction are therefore never sufficient authorization.  Live
authority is object identity registered in closure-owned state, and external
side effects are accepted only through an explicitly registered, one-shot
composition-root executor.  Registering that executor or an output-lineage
decision is the application's trust decision; this pure module cannot prove
that arbitrary code in the same interpreter is benevolent.

Two boundaries are intentionally distinct:

* ``openai_http_json`` seals the exact canonical JSON bytes to send as an HTTP
  request body.
* ``openclaw_process_argv`` seals the exact process argv bytes.  It makes no
  claim about any HTTP request OpenClaw may make after the process boundary.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence, TypeVar


REQUEST_CONTRACT_VERSION = "PROVIDER-REQUEST-SEAL-v1"
REQUEST_RECEIPT_VERSION = "PROVIDER-REQUEST-SEAL-RECEIPT-v1"
ATTEMPT_RECEIPT_VERSION = "PROVIDER-ATTEMPT-RECEIPT-v1"
OPENAI_HTTP_JSON_BOUNDARY = "openai_http_json"
OPENCLAW_PROCESS_ARGV_BOUNDARY = "openclaw_process_argv"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MESSAGE_ROLES = frozenset({"system", "user", "assistant"})
_OUTCOMES = frozenset({"complete", "incomplete", "failed"})
_TERMINAL_STATES = frozenset({"complete", "incomplete", "failed"})
_REQUEST_MINT_TOKEN = object()
_ATTEMPT_MINT_TOKEN = object()
_EXECUTOR_MINT_TOKEN = object()
_OBSERVATION_MINT_TOKEN = object()
_LINEAGE_MINT_TOKEN = object()
_DispatchResult = TypeVar("_DispatchResult")
_REQUEST_RECEIPT_FIELDS = {
    "contractVersion",
    "requestContractVersion",
    "runId",
    "callId",
    "stage",
    "adapterBoundary",
    "providerProfileId",
    "endpointCapabilityVersion",
    "model",
    "isStreaming",
    "semanticSha256",
    "semanticByteLength",
    "wireSha256",
    "wireByteLength",
    "parentHashes",
    "requestReceiptSha256",
}


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _validated_text(value: Any, *, label: str, required: bool = True) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{label} is not valid UTF-8 Unicode") from exc
    if required and (not value or value != value.strip()):
        raise ValueError(f"{label} must be non-empty canonical text")
    return value


def _canonical_value(value: Any, *, label: str = "value") -> Any:
    """Return a detached JSON tree and reject values JSON can distort."""

    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{label} contains a non-finite number")
        return value
    if isinstance(value, str):
        return _validated_text(value, label=label, required=False)
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{label} contains a non-text object key")
            normalized_key = _validated_text(key, label=f"{label} key")
            if normalized_key in normalized:
                raise ValueError(f"{label} contains a duplicate object key")
            normalized[normalized_key] = _canonical_value(
                item,
                label=f"{label}.{normalized_key}",
            )
        return normalized
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [
            _canonical_value(item, label=f"{label}[{index}]")
            for index, item in enumerate(value)
        ]
    raise ValueError(f"{label} is not canonical JSON")


def _canonical_json_bytes(value: Any) -> bytes:
    canonical = _canonical_value(value)
    try:
        text = json.dumps(
            canonical,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
        return text.encode("utf-8", errors="strict")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ValueError("value cannot be encoded as canonical UTF-8 JSON") from exc


def _strict_object(value: Any, *, fields: set[str], label: str) -> dict[str, Any]:
    normalized = _canonical_value(value, label=label)
    if not isinstance(normalized, dict) or set(normalized) != fields:
        raise ValueError(f"{label} fields are invalid")
    return normalized


def _validate_sha256(value: Any, *, label: str) -> str:
    text = _validated_text(value, label=label)
    if not _SHA256_RE.fullmatch(text):
        raise ValueError(f"{label} must be a lowercase SHA-256 hash")
    return text


def _validate_nonnegative_integer(value: Any, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def _validate_positive_integer(value: Any, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _validate_number(
    value: Any,
    *,
    label: str,
    minimum: float,
    maximum: float,
) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    if not math.isfinite(float(value)) or not minimum <= float(value) <= maximum:
        raise ValueError(f"{label} is outside the supported range")
    return value


def _validate_messages(messages: Any) -> list[dict[str, str]]:
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes, bytearray)):
        raise ValueError("messages must be a sequence")
    normalized: list[dict[str, str]] = []
    for index, raw in enumerate(messages):
        message = _strict_object(
            raw,
            fields={"role", "content"},
            label=f"messages[{index}]",
        )
        role = _validated_text(message["role"], label=f"messages[{index}].role")
        if role not in _MESSAGE_ROLES:
            raise ValueError(f"messages[{index}].role is unsupported")
        content = _validated_text(
            message["content"],
            label=f"messages[{index}].content",
            required=False,
        )
        normalized.append({"role": role, "content": content})
    if not normalized:
        raise ValueError("messages must not be empty")
    return normalized


def _validate_parameters(parameters: Any) -> dict[str, Any]:
    normalized = _strict_object(
        parameters,
        fields={"temperature", "top_p", "max_tokens", "stream", "enable_thinking"},
        label="parameters",
    )
    temperature = _validate_number(
        normalized["temperature"],
        label="parameters.temperature",
        minimum=0.0,
        maximum=2.0,
    )
    top_p = _validate_number(
        normalized["top_p"],
        label="parameters.top_p",
        minimum=0.0,
        maximum=1.0,
    )
    max_tokens = _validate_positive_integer(
        normalized["max_tokens"],
        label="parameters.max_tokens",
    )
    if not isinstance(normalized["stream"], bool):
        raise ValueError("parameters.stream must be boolean")
    if not isinstance(normalized["enable_thinking"], bool):
        raise ValueError("parameters.enable_thinking must be boolean")
    return {
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_tokens,
        "stream": normalized["stream"],
        "enable_thinking": normalized["enable_thinking"],
    }


def _validate_response_contract(response_contract: Any) -> dict[str, Any] | None:
    if response_contract is None:
        return None
    normalized = _strict_object(
        response_contract,
        fields={"kind", "name", "strict", "schema"},
        label="response_contract",
    )
    if normalized["kind"] != "json_schema":
        raise ValueError("response_contract.kind is unsupported")
    name = _validated_text(normalized["name"], label="response_contract.name")
    if not isinstance(normalized["strict"], bool):
        raise ValueError("response_contract.strict must be boolean")
    schema = _canonical_value(normalized["schema"], label="response_contract.schema")
    if not isinstance(schema, dict):
        raise ValueError("response_contract.schema must be an object")
    return {
        "kind": "json_schema",
        "name": name,
        "strict": normalized["strict"],
        "schema": schema,
    }


def _validate_parent_hashes(parent_hashes: Any) -> list[dict[str, Any]]:
    if not isinstance(parent_hashes, Sequence) or isinstance(
        parent_hashes,
        (str, bytes, bytearray),
    ):
        raise ValueError("parent_hashes must be a sequence")
    normalized: list[dict[str, Any]] = []
    identities: set[tuple[str, str]] = set()
    for index, raw in enumerate(parent_hashes):
        parent = _strict_object(
            raw,
            fields={"parentType", "parentId", "ordinal", "sha256"},
            label=f"parent_hashes[{index}]",
        )
        parent_type = _validated_text(
            parent["parentType"],
            label=f"parent_hashes[{index}].parentType",
        )
        parent_id = _validated_text(
            parent["parentId"],
            label=f"parent_hashes[{index}].parentId",
        )
        ordinal = _validate_nonnegative_integer(
            parent["ordinal"],
            label=f"parent_hashes[{index}].ordinal",
        )
        if ordinal != index:
            raise ValueError("parent_hashes ordinals must be contiguous and ordered")
        identity = (parent_type, parent_id)
        if identity in identities:
            raise ValueError("parent_hashes contains a duplicate parent identity")
        identities.add(identity)
        normalized.append(
            {
                "parentType": parent_type,
                "parentId": parent_id,
                "ordinal": ordinal,
                "sha256": _validate_sha256(
                    parent["sha256"],
                    label=f"parent_hashes[{index}].sha256",
                ),
            }
        )
    return normalized


@dataclass(frozen=True, slots=True)
class SealedProviderRequest:
    """In-memory request bytes plus a body-free persistent receipt view."""

    run_id: str
    call_id: str
    stage: str
    adapter_boundary: str
    provider_profile_id: str
    endpoint_capability_version: str
    model: str
    is_streaming: bool
    parent_hashes: tuple[tuple[str, str, int, str], ...]
    semantic_bytes: bytes = field(repr=False)
    semantic_sha256: str
    wire_bytes: bytes = field(repr=False)
    wire_sha256: str
    _mint_token: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint_token is not _REQUEST_MINT_TOKEN:
            raise ValueError("SealedProviderRequest requires the private runtime mint")

    def __reduce__(self) -> Any:
        raise TypeError("live provider request capabilities are not serializable")

    def receipt(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "contractVersion": REQUEST_RECEIPT_VERSION,
            "requestContractVersion": REQUEST_CONTRACT_VERSION,
            "runId": self.run_id,
            "callId": self.call_id,
            "stage": self.stage,
            "adapterBoundary": self.adapter_boundary,
            "providerProfileId": self.provider_profile_id,
            "endpointCapabilityVersion": self.endpoint_capability_version,
            "model": self.model,
            "isStreaming": self.is_streaming,
            "semanticSha256": self.semantic_sha256,
            "semanticByteLength": len(self.semantic_bytes),
            "wireSha256": self.wire_sha256,
            "wireByteLength": len(self.wire_bytes),
            "parentHashes": [
                {
                    "parentType": parent_type,
                    "parentId": parent_id,
                    "ordinal": ordinal,
                    "sha256": digest,
                }
                for parent_type, parent_id, ordinal, digest in self.parent_hashes
            ],
        }
        body["requestReceiptSha256"] = _sha256(_canonical_json_bytes(body))
        return body


def _request_snapshot(value: SealedProviderRequest) -> tuple[Any, ...]:
    """Capture every authorization-relevant field, including byte identity."""

    return (
        value.run_id,
        value.call_id,
        value.stage,
        value.adapter_boundary,
        value.provider_profile_id,
        value.endpoint_capability_version,
        value.model,
        value.is_streaming,
        value.parent_hashes,
        value.semantic_bytes,
        id(value.semantic_bytes),
        value.semantic_sha256,
        value.wire_bytes,
        id(value.wire_bytes),
        value.wire_sha256,
    )


def _make_request_capability_authority() -> tuple[Callable[..., SealedProviderRequest], Callable[[Any], SealedProviderRequest]]:
    """Create the live request registry in a closure, not in a module token.

    The public dataclass and its token are deliberately *not* authority.  Only
    object identity registered here by the sealing path is live.  This blocks
    ``dataclasses.replace``, reflected-token construction, and
    ``object.__setattr__`` mutation without claiming that a Python module is a
    security boundary against arbitrary memory inspection.
    """

    records: dict[int, tuple[SealedProviderRequest, tuple[Any, ...]]] = {}
    lock = threading.RLock()

    def mint(**fields: Any) -> SealedProviderRequest:
        value = SealedProviderRequest(_mint_token=_REQUEST_MINT_TOKEN, **fields)
        with lock:
            records[id(value)] = (value, _request_snapshot(value))
        return value

    def require(value: Any) -> SealedProviderRequest:
        if not isinstance(value, SealedProviderRequest):
            raise ValueError("a live provider request authorization is required")
        with lock:
            record = records.get(id(value))
            if record is None or record[0] is not value:
                raise ValueError("provider request has no live mint authorization")
            if record[1] != _request_snapshot(value):
                raise ValueError("live provider request identity changed")
        if not value.semantic_bytes or _sha256(value.semantic_bytes) != value.semantic_sha256:
            raise ValueError("live provider request semantic bytes changed")
        if not value.wire_bytes or _sha256(value.wire_bytes) != value.wire_sha256:
            raise ValueError("live provider request wire bytes changed")
        return value

    return mint, require


_mint_live_request, _require_live_request = _make_request_capability_authority()


def validate_provider_request_receipt(receipt: Any) -> None:
    """Validate a persisted request receipt without requiring request bodies."""

    normalized = _strict_object(
        receipt,
        fields=_REQUEST_RECEIPT_FIELDS,
        label="request receipt",
    )
    if normalized["contractVersion"] != REQUEST_RECEIPT_VERSION:
        raise ValueError("request receipt contract version is invalid")
    if normalized["requestContractVersion"] != REQUEST_CONTRACT_VERSION:
        raise ValueError("request receipt request contract version is invalid")
    for field_name in (
        "runId",
        "callId",
        "stage",
        "providerProfileId",
        "endpointCapabilityVersion",
        "model",
    ):
        _validated_text(normalized[field_name], label=f"request receipt.{field_name}")
    if normalized["adapterBoundary"] not in {
        OPENAI_HTTP_JSON_BOUNDARY,
        OPENCLAW_PROCESS_ARGV_BOUNDARY,
    }:
        raise ValueError("request receipt adapter boundary is invalid")
    if not isinstance(normalized["isStreaming"], bool):
        raise ValueError("request receipt.isStreaming must be boolean")
    _validate_sha256(
        normalized["semanticSha256"],
        label="request receipt.semanticSha256",
    )
    _validate_positive_integer(
        normalized["semanticByteLength"],
        label="request receipt.semanticByteLength",
    )
    _validate_sha256(normalized["wireSha256"], label="request receipt.wireSha256")
    _validate_positive_integer(
        normalized["wireByteLength"],
        label="request receipt.wireByteLength",
    )
    _validate_parent_hashes(normalized["parentHashes"])
    receipt_hash = _validate_sha256(
        normalized["requestReceiptSha256"],
        label="request receipt.requestReceiptSha256",
    )
    hash_body = dict(normalized)
    del hash_body["requestReceiptSha256"]
    if _sha256(_canonical_json_bytes(hash_body)) != receipt_hash:
        raise ValueError("request receipt changed after sealing")


def _seal_request(
    *,
    run_id: Any,
    call_id: Any,
    stage: Any,
    adapter_boundary: str,
    adapter_metadata: Mapping[str, Any],
    provider_profile_id: Any,
    endpoint_capability_version: Any,
    model: Any,
    messages: Any,
    parameters: Any,
    response_contract: Any,
    parent_hashes: Any,
    wire_bytes: bytes,
) -> SealedProviderRequest:
    normalized_run_id = _validated_text(run_id, label="run_id")
    normalized_call_id = _validated_text(call_id, label="call_id")
    normalized_stage = _validated_text(stage, label="stage")
    normalized_profile = _validated_text(
        provider_profile_id,
        label="provider_profile_id",
    )
    normalized_capability = _validated_text(
        endpoint_capability_version,
        label="endpoint_capability_version",
    )
    normalized_model = _validated_text(model, label="model")
    normalized_messages = _validate_messages(messages)
    normalized_parameters = _validate_parameters(parameters)
    normalized_response_contract = _validate_response_contract(response_contract)
    normalized_parents = _validate_parent_hashes(parent_hashes)
    normalized_adapter_metadata = _canonical_value(
        adapter_metadata,
        label="adapter_metadata",
    )
    if not isinstance(normalized_adapter_metadata, dict):
        raise ValueError("adapter_metadata must be an object")
    if not isinstance(wire_bytes, bytes):
        raise ValueError("wire_bytes must be bytes")

    semantic = {
        "contractVersion": REQUEST_CONTRACT_VERSION,
        "logicalCall": {
            "runId": normalized_run_id,
            "callId": normalized_call_id,
            "stage": normalized_stage,
        },
        "provider": {
            "adapterBoundary": adapter_boundary,
            "providerProfileId": normalized_profile,
            "endpointCapabilityVersion": normalized_capability,
            "adapterMetadata": normalized_adapter_metadata,
        },
        "model": normalized_model,
        "messages": normalized_messages,
        "parameters": normalized_parameters,
        "responseContract": normalized_response_contract,
        "parentHashes": normalized_parents,
    }
    semantic_bytes = _canonical_json_bytes(semantic)
    return _mint_live_request(
        run_id=normalized_run_id,
        call_id=normalized_call_id,
        stage=normalized_stage,
        adapter_boundary=adapter_boundary,
        provider_profile_id=normalized_profile,
        endpoint_capability_version=normalized_capability,
        model=normalized_model,
        is_streaming=bool(normalized_parameters["stream"]),
        parent_hashes=tuple(
            (
                parent["parentType"],
                parent["parentId"],
                parent["ordinal"],
                parent["sha256"],
            )
            for parent in normalized_parents
        ),
        semantic_bytes=semantic_bytes,
        semantic_sha256=_sha256(semantic_bytes),
        wire_bytes=wire_bytes,
        wire_sha256=_sha256(wire_bytes),
    )


def seal_openai_chat_completions_request(
    *,
    run_id: Any,
    call_id: Any,
    stage: Any,
    provider_profile_id: Any,
    endpoint_capability_version: Any,
    model: Any,
    messages: Any,
    parameters: Any,
    response_contract: Any,
    parent_hashes: Any,
) -> SealedProviderRequest:
    """Seal an OpenAI-compatible chat-completions JSON request."""

    normalized_model = _validated_text(model, label="model")
    normalized_messages = _validate_messages(messages)
    normalized_parameters = _validate_parameters(parameters)
    normalized_response_contract = _validate_response_contract(response_contract)
    payload: dict[str, Any] = {
        "model": normalized_model,
        "messages": normalized_messages,
        "temperature": normalized_parameters["temperature"],
        "top_p": normalized_parameters["top_p"],
        "max_tokens": normalized_parameters["max_tokens"],
        "stream": normalized_parameters["stream"],
        "enable_thinking": normalized_parameters["enable_thinking"],
    }
    if normalized_response_contract is not None:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": normalized_response_contract["name"],
                "strict": normalized_response_contract["strict"],
                "schema": normalized_response_contract["schema"],
            },
        }
    wire_bytes = _canonical_json_bytes(payload)
    return _seal_request(
        run_id=run_id,
        call_id=call_id,
        stage=stage,
        adapter_boundary=OPENAI_HTTP_JSON_BOUNDARY,
        adapter_metadata={},
        provider_profile_id=provider_profile_id,
        endpoint_capability_version=endpoint_capability_version,
        model=normalized_model,
        messages=normalized_messages,
        parameters=normalized_parameters,
        response_contract=normalized_response_contract,
        parent_hashes=parent_hashes,
        wire_bytes=wire_bytes,
    )


def seal_openclaw_process_request(
    *,
    run_id: Any,
    call_id: Any,
    stage: Any,
    provider_profile_id: Any,
    endpoint_capability_version: Any,
    model: Any,
    messages: Any,
    parameters: Any,
    response_contract: Any,
    parent_hashes: Any,
    argv: Any,
    message_argument_index: Any,
) -> SealedProviderRequest:
    """Seal the exact argv crossing into OpenClaw's local process boundary."""

    normalized_messages = _validate_messages(messages)
    if [message["role"] for message in normalized_messages] != ["system", "user"]:
        raise ValueError("OpenClaw process requests require one system and one user message")
    if not isinstance(argv, Sequence) or isinstance(argv, (str, bytes, bytearray)):
        raise ValueError("argv must be a sequence")
    normalized_argv: list[str] = []
    for index, raw in enumerate(argv):
        item = _validated_text(raw, label=f"argv[{index}]", required=False)
        if "\0" in item:
            raise ValueError(f"argv[{index}] contains a NUL byte")
        normalized_argv.append(item)
    if not normalized_argv or not normalized_argv[0]:
        raise ValueError("argv must contain a non-empty executable")
    message_index = _validate_nonnegative_integer(
        message_argument_index,
        label="message_argument_index",
    )
    if message_index >= len(normalized_argv):
        raise ValueError("message_argument_index is outside argv")
    expected_message = (
        normalized_messages[0]["content"]
        + "\n\n---\n\n"
        + normalized_messages[1]["content"]
    )
    if normalized_argv[message_index] != expected_message:
        raise ValueError("OpenClaw message argument does not match sealed messages")
    wire_bytes = b"\0".join(item.encode("utf-8") for item in normalized_argv)
    return _seal_request(
        run_id=run_id,
        call_id=call_id,
        stage=stage,
        adapter_boundary=OPENCLAW_PROCESS_ARGV_BOUNDARY,
        adapter_metadata={"messageArgumentIndex": message_index},
        provider_profile_id=provider_profile_id,
        endpoint_capability_version=endpoint_capability_version,
        model=model,
        messages=normalized_messages,
        parameters=parameters,
        response_contract=response_contract,
        parent_hashes=parent_hashes,
        wire_bytes=wire_bytes,
    )


@dataclass(frozen=True, slots=True)
class ProviderTransportResult:
    """Untrusted adapter value inspected by the controlled executor."""

    status_code: int
    response_bytes: bytes
    completed: bool


@dataclass(frozen=True, slots=True)
class ExactProviderExecutor:
    """Opaque, one-shot composition-root authorization for one exact request."""

    sealed_request: SealedProviderRequest = field(repr=False)
    _mint_token: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint_token is not _EXECUTOR_MINT_TOKEN:
            raise ValueError("ExactProviderExecutor requires controlled registration")

    def __reduce__(self) -> Any:
        raise TypeError("provider executor capabilities are not serializable")


@dataclass(frozen=True, slots=True)
class ProviderResponseObservation:
    """Live observation minted only after the controlled exact-byte send."""

    sealed_request: SealedProviderRequest = field(repr=False)
    status_code: int
    response_bytes: bytes = field(repr=False)
    completed: bool
    _mint_token: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint_token is not _OBSERVATION_MINT_TOKEN:
            raise ValueError("ProviderResponseObservation requires controlled execution")

    def __reduce__(self) -> Any:
        raise TypeError("provider response observations are not serializable")


def _make_exact_execution_authority() -> tuple[
    Callable[[SealedProviderRequest, Callable[[bytes], ProviderTransportResult]], ExactProviderExecutor],
    Callable[[ExactProviderExecutor, SealedProviderRequest], ProviderResponseObservation],
    Callable[[Any], ProviderResponseObservation],
    Callable[[ProviderResponseObservation], None],
]:
    executor_records: dict[
        int,
        tuple[
            ExactProviderExecutor,
            SealedProviderRequest,
            Callable[[bytes], ProviderTransportResult],
            bool,
        ],
    ] = {}
    observation_records: dict[
        int,
        tuple[ProviderResponseObservation, tuple[Any, ...], bool],
    ] = {}
    registered_request_ids: set[int] = set()
    lock = threading.RLock()

    def register(
        request: SealedProviderRequest,
        sender: Callable[[bytes], ProviderTransportResult],
    ) -> ExactProviderExecutor:
        live_request = _require_live_request(request)
        if not callable(sender):
            raise ValueError("controlled provider sender must be callable")
        executor = ExactProviderExecutor(
            sealed_request=live_request,
            _mint_token=_EXECUTOR_MINT_TOKEN,
        )
        with lock:
            if id(live_request) in registered_request_ids:
                raise ValueError("exact provider request already has an executor")
            registered_request_ids.add(id(live_request))
            executor_records[id(executor)] = (
                executor,
                live_request,
                sender,
                False,
            )
        return executor

    def execute(
        executor: ExactProviderExecutor,
        request: SealedProviderRequest,
    ) -> ProviderResponseObservation:
        live_request = _require_live_request(request)
        if not isinstance(executor, ExactProviderExecutor):
            raise ValueError("a controlled exact provider executor is required")
        with lock:
            record = executor_records.get(id(executor))
            if record is None or record[0] is not executor:
                raise ValueError("provider executor has no controlled authorization")
            if record[1] is not live_request:
                raise ValueError("provider executor is bound to a different exact request")
            if record[3]:
                raise ValueError("provider executor was already consumed")
            # Consume before the side effect. A failed send requires a new sealed
            # request/executor attempt instead of replaying ambiguous authority.
            executor_records[id(executor)] = (record[0], record[1], record[2], True)
            sender = record[2]
            exact_bytes = live_request.wire_bytes
        result = sender(exact_bytes)
        if not isinstance(result, ProviderTransportResult):
            raise ValueError("controlled provider sender returned an invalid response")
        status_code = _validate_positive_integer(
            result.status_code,
            label="provider transport status_code",
        )
        if status_code > 599:
            raise ValueError("provider transport status_code is invalid")
        if not isinstance(result.response_bytes, bytes):
            raise ValueError("provider transport response_bytes must be bytes")
        if not isinstance(result.completed, bool):
            raise ValueError("provider transport completed must be boolean")
        _require_live_request(live_request)
        if exact_bytes is not live_request.wire_bytes:
            raise ValueError("live provider request wire identity changed during dispatch")
        observation = ProviderResponseObservation(
            sealed_request=live_request,
            status_code=status_code,
            response_bytes=result.response_bytes,
            completed=result.completed,
            _mint_token=_OBSERVATION_MINT_TOKEN,
        )
        snapshot = (
            id(live_request),
            status_code,
            result.response_bytes,
            id(result.response_bytes),
            result.completed,
        )
        with lock:
            observation_records[id(observation)] = (observation, snapshot, False)
        return observation

    def require_observation(value: Any) -> ProviderResponseObservation:
        if not isinstance(value, ProviderResponseObservation):
            raise ValueError("a live provider response observation is required")
        with lock:
            record = observation_records.get(id(value))
            if record is None or record[0] is not value:
                raise ValueError("provider response has no controlled observation")
            snapshot = (
                id(value.sealed_request),
                value.status_code,
                value.response_bytes,
                id(value.response_bytes),
                value.completed,
            )
            if record[1] != snapshot:
                raise ValueError("provider response observation identity changed")
            if record[2]:
                raise ValueError("provider response observation was already consumed")
        _require_live_request(value.sealed_request)
        return value

    def consume_observation(value: ProviderResponseObservation) -> None:
        with lock:
            record = observation_records.get(id(value))
            if record is None or record[0] is not value or record[2]:
                raise ValueError("provider response observation was already consumed")
            observation_records[id(value)] = (record[0], record[1], True)

    return register, execute, require_observation, consume_observation


(
    _register_exact_executor,
    _execute_exact_request,
    _require_provider_observation,
    _consume_provider_observation,
) = (
    _make_exact_execution_authority()
)


def create_exact_provider_executor(
    *,
    sealed_request: SealedProviderRequest,
    sender: Callable[[bytes], ProviderTransportResult],
) -> ExactProviderExecutor:
    """Register a one-shot low-level sender at the trusted composition root.

    Registration is the explicit trust decision. Ordinary feature code must
    never pass a raw callback to ``dispatch_exact_provider_request``.
    """

    return _register_exact_executor(sealed_request, sender)


def dispatch_exact_provider_request(
    *,
    sealed_request: SealedProviderRequest,
    adapter_boundary: Any,
    executor: ExactProviderExecutor | None = None,
    sender: Callable[[bytes], _DispatchResult] | None = None,
) -> ProviderResponseObservation:
    """Execute one sealed request through its pre-registered exact-byte sender."""

    request = _require_live_request(sealed_request)
    normalized_boundary = _validated_text(adapter_boundary, label="adapter_boundary")
    if normalized_boundary != request.adapter_boundary:
        raise ValueError("live request is bound to a different adapter boundary")
    if sender is not None:
        raise ValueError(
            "raw sender identity has no exact-wire authorization; "
            "use a controlled executor"
        )
    if executor is None:
        raise ValueError("a controlled exact provider executor is required")
    return _execute_exact_request(executor, request)


_ATTEMPT_FIELDS = {
    "contractVersion",
    "runId",
    "callId",
    "stage",
    "attemptNo",
    "outcome",
    "adapterBoundary",
    "providerProfileId",
    "endpointCapabilityVersion",
    "model",
    "semanticSha256",
    "semanticByteLength",
    "wireSha256",
    "wireByteLength",
    "requestReceiptSha256",
    "isStreaming",
    "streamTerminalState",
    "finishReason",
    "responseSha256",
    "responseByteLength",
    "parentHashes",
    "attemptReceiptSha256",
}


def build_provider_attempt_receipt(
    *,
    sealed_request: SealedProviderRequest,
    attempt_no: Any,
    outcome: Any,
    response_bytes: bytes | None,
    stream_terminal_state: Any,
    finish_reason: Any,
) -> dict[str, Any]:
    """Build a body-free, content-addressed receipt for one actual attempt."""

    sealed_request = _require_live_request(sealed_request)
    normalized_attempt = _validate_positive_integer(attempt_no, label="attempt_no")
    normalized_outcome = _validated_text(outcome, label="outcome")
    if normalized_outcome not in _OUTCOMES:
        raise ValueError("outcome is invalid")
    normalized_terminal = _validated_text(
        stream_terminal_state,
        label="stream_terminal_state",
    )
    if normalized_terminal not in _TERMINAL_STATES:
        raise ValueError("stream_terminal_state is invalid")
    if normalized_terminal != normalized_outcome:
        raise ValueError("outcome and stream_terminal_state disagree")
    if finish_reason is not None:
        normalized_finish_reason: str | None = _validated_text(
            finish_reason,
            label="finish_reason",
        )
    else:
        normalized_finish_reason = None
    if response_bytes is not None and not isinstance(response_bytes, bytes):
        raise ValueError("response_bytes must be bytes")
    if normalized_outcome == "complete" and response_bytes is None:
        raise ValueError("complete attempt requires response bytes")
    if normalized_outcome == "complete" and not response_bytes:
        raise ValueError("complete attempt requires non-empty response bytes")
    if normalized_outcome == "failed" and response_bytes is not None:
        raise ValueError("failed attempt cannot carry response bytes")
    if sealed_request.is_streaming and normalized_outcome == "complete":
        if normalized_finish_reason != "stop":
            raise ValueError("complete streaming attempt requires finish_reason=stop")

    request_receipt = sealed_request.receipt()
    body: dict[str, Any] = {
        "contractVersion": ATTEMPT_RECEIPT_VERSION,
        "runId": sealed_request.run_id,
        "callId": sealed_request.call_id,
        "stage": sealed_request.stage,
        "attemptNo": normalized_attempt,
        "outcome": normalized_outcome,
        "adapterBoundary": sealed_request.adapter_boundary,
        "providerProfileId": sealed_request.provider_profile_id,
        "endpointCapabilityVersion": sealed_request.endpoint_capability_version,
        "model": sealed_request.model,
        "semanticSha256": sealed_request.semantic_sha256,
        "semanticByteLength": len(sealed_request.semantic_bytes),
        "wireSha256": sealed_request.wire_sha256,
        "wireByteLength": len(sealed_request.wire_bytes),
        "requestReceiptSha256": request_receipt["requestReceiptSha256"],
        "isStreaming": sealed_request.is_streaming,
        "streamTerminalState": normalized_terminal,
        "finishReason": normalized_finish_reason,
        "responseSha256": _sha256(response_bytes) if response_bytes is not None else None,
        "responseByteLength": len(response_bytes) if response_bytes is not None else 0,
        "parentHashes": request_receipt["parentHashes"],
    }
    body["attemptReceiptSha256"] = _sha256(_canonical_json_bytes(body))
    validate_provider_attempt_receipt(body)
    return body


def validate_provider_attempt_receipt(receipt: Any) -> None:
    normalized = _strict_object(receipt, fields=_ATTEMPT_FIELDS, label="attempt receipt")
    if normalized["contractVersion"] != ATTEMPT_RECEIPT_VERSION:
        raise ValueError("attempt receipt contract version is invalid")
    _validated_text(normalized["runId"], label="attempt receipt.runId")
    _validated_text(normalized["callId"], label="attempt receipt.callId")
    _validated_text(normalized["stage"], label="attempt receipt.stage")
    _validate_positive_integer(normalized["attemptNo"], label="attempt receipt.attemptNo")
    outcome = _validated_text(normalized["outcome"], label="attempt receipt.outcome")
    terminal = _validated_text(
        normalized["streamTerminalState"],
        label="attempt receipt.streamTerminalState",
    )
    if outcome not in _OUTCOMES or terminal not in _TERMINAL_STATES or outcome != terminal:
        raise ValueError("attempt receipt terminal state is invalid")
    if normalized["adapterBoundary"] not in {
        OPENAI_HTTP_JSON_BOUNDARY,
        OPENCLAW_PROCESS_ARGV_BOUNDARY,
    }:
        raise ValueError("attempt receipt adapter boundary is invalid")
    _validated_text(normalized["providerProfileId"], label="attempt receipt.providerProfileId")
    _validated_text(
        normalized["endpointCapabilityVersion"],
        label="attempt receipt.endpointCapabilityVersion",
    )
    _validated_text(normalized["model"], label="attempt receipt.model")
    _validate_sha256(normalized["semanticSha256"], label="attempt receipt.semanticSha256")
    _validate_sha256(normalized["wireSha256"], label="attempt receipt.wireSha256")
    _validate_positive_integer(
        normalized["semanticByteLength"],
        label="attempt receipt.semanticByteLength",
    )
    _validate_positive_integer(
        normalized["wireByteLength"],
        label="attempt receipt.wireByteLength",
    )
    request_receipt_hash = _validate_sha256(
        normalized["requestReceiptSha256"],
        label="attempt receipt.requestReceiptSha256",
    )
    if not isinstance(normalized["isStreaming"], bool):
        raise ValueError("attempt receipt.isStreaming must be boolean")
    finish_reason = normalized["finishReason"]
    if finish_reason is not None:
        _validated_text(finish_reason, label="attempt receipt.finishReason")
    response_hash = normalized["responseSha256"]
    response_length = _validate_nonnegative_integer(
        normalized["responseByteLength"],
        label="attempt receipt.responseByteLength",
    )
    if outcome == "complete":
        _validate_sha256(response_hash, label="attempt receipt.responseSha256")
        if response_length <= 0:
            raise ValueError("complete attempt receipt requires a non-empty response")
        if normalized["isStreaming"] and finish_reason != "stop":
            raise ValueError("complete streaming receipt requires finish_reason=stop")
    elif outcome == "failed":
        if response_hash is not None or response_length != 0:
            raise ValueError("failed attempt receipt cannot carry response metadata")
    elif response_hash is None:
        if response_length != 0:
            raise ValueError("attempt receipt response length has no hash")
    else:
        _validate_sha256(response_hash, label="attempt receipt.responseSha256")
    normalized_parents = _validate_parent_hashes(normalized["parentHashes"])
    request_receipt_body = {
        "contractVersion": REQUEST_RECEIPT_VERSION,
        "requestContractVersion": REQUEST_CONTRACT_VERSION,
        "runId": normalized["runId"],
        "callId": normalized["callId"],
        "stage": normalized["stage"],
        "adapterBoundary": normalized["adapterBoundary"],
        "providerProfileId": normalized["providerProfileId"],
        "endpointCapabilityVersion": normalized["endpointCapabilityVersion"],
        "model": normalized["model"],
        "isStreaming": normalized["isStreaming"],
        "semanticSha256": normalized["semanticSha256"],
        "semanticByteLength": normalized["semanticByteLength"],
        "wireSha256": normalized["wireSha256"],
        "wireByteLength": normalized["wireByteLength"],
        "parentHashes": normalized_parents,
    }
    if _sha256(_canonical_json_bytes(request_receipt_body)) != request_receipt_hash:
        raise ValueError("attempt receipt is not bound to its request receipt")
    actual_receipt_hash = _validate_sha256(
        normalized["attemptReceiptSha256"],
        label="attempt receipt.attemptReceiptSha256",
    )
    hash_body = dict(normalized)
    del hash_body["attemptReceiptSha256"]
    if _sha256(_canonical_json_bytes(hash_body)) != actual_receipt_hash:
        raise ValueError("attempt receipt changed after sealing")


@dataclass(frozen=True, slots=True)
class ProviderAttemptCapability:
    """Non-serializable proof minted only from an observed terminal response."""

    sealed_request: SealedProviderRequest = field(repr=False)
    attempt_no: int
    response_bytes: bytes = field(repr=False)
    receipt_bytes: bytes = field(repr=False)
    _mint_token: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint_token is not _ATTEMPT_MINT_TOKEN:
            raise ValueError("ProviderAttemptCapability requires the private terminal mint")

    def __reduce__(self) -> Any:
        raise TypeError("live provider attempt capabilities are not serializable")

    def receipt(self) -> dict[str, Any]:
        value = json.loads(self.receipt_bytes.decode("utf-8"))
        if not isinstance(value, dict):  # pragma: no cover - protected by the mint
            raise ValueError("live attempt receipt is invalid")
        return value


def _attempt_snapshot(value: ProviderAttemptCapability) -> tuple[Any, ...]:
    return (
        id(value.sealed_request),
        value.attempt_no,
        value.response_bytes,
        id(value.response_bytes),
        value.receipt_bytes,
        id(value.receipt_bytes),
    )


def _make_attempt_capability_authority() -> tuple[
    Callable[..., ProviderAttemptCapability],
    Callable[[Any], ProviderAttemptCapability],
    Callable[[ProviderAttemptCapability], None],
]:
    records: dict[
        int,
        tuple[ProviderAttemptCapability, tuple[Any, ...], bool],
    ] = {}
    completed_request_ids: set[int] = set()
    lock = threading.RLock()

    def mint(
        *,
        request: SealedProviderRequest,
        attempt_no: int,
        response_bytes: bytes,
        receipt_bytes: bytes,
    ) -> ProviderAttemptCapability:
        live_request = _require_live_request(request)
        with lock:
            if id(live_request) in completed_request_ids:
                raise ValueError("provider request already has a complete attempt")
            value = ProviderAttemptCapability(
                sealed_request=live_request,
                attempt_no=attempt_no,
                response_bytes=response_bytes,
                receipt_bytes=receipt_bytes,
                _mint_token=_ATTEMPT_MINT_TOKEN,
            )
            completed_request_ids.add(id(live_request))
            records[id(value)] = (value, _attempt_snapshot(value), False)
        return value

    def require(value: Any) -> ProviderAttemptCapability:
        if not isinstance(value, ProviderAttemptCapability):
            raise ValueError(
                "a live terminal attempt capability authorization is required"
            )
        with lock:
            record = records.get(id(value))
            if record is None or record[0] is not value:
                raise ValueError("terminal attempt has no live mint authorization")
            if record[1] != _attempt_snapshot(value):
                raise ValueError("live terminal attempt identity changed")
        return value

    def consume_for_parent(value: ProviderAttemptCapability) -> None:
        with lock:
            record = records.get(id(value))
            if record is None or record[0] is not value:
                raise ValueError("terminal attempt has no live authorization")
            if record[2]:
                raise ValueError("terminal attempt was already consumed for output")
            records[id(value)] = (record[0], record[1], True)

    return mint, require, consume_for_parent


_mint_live_attempt, _require_registered_attempt, _consume_attempt_for_parent = (
    _make_attempt_capability_authority()
)


def _mint_complete_attempt(
    *,
    sealed_request: SealedProviderRequest,
    attempt_no: Any,
    response_bytes: bytes,
    finish_reason: str | None,
) -> ProviderAttemptCapability:
    request = _require_live_request(sealed_request)
    receipt = build_provider_attempt_receipt(
        sealed_request=request,
        attempt_no=attempt_no,
        outcome="complete",
        response_bytes=response_bytes,
        stream_terminal_state="complete",
        finish_reason=finish_reason,
    )
    return _mint_live_attempt(
        request=request,
        attempt_no=receipt["attemptNo"],
        response_bytes=response_bytes,
        receipt_bytes=_canonical_json_bytes(receipt),
    )


def complete_nonstream_provider_attempt(
    *,
    sealed_request: SealedProviderRequest,
    attempt_no: Any,
    observed_response: ProviderResponseObservation | None = None,
    response_bytes: Any = None,
    observed_adapter_boundary: Any = None,
) -> ProviderAttemptCapability:
    """Mint only from a response observed by the controlled exact executor."""

    request = _require_live_request(sealed_request)
    if request.is_streaming:
        raise ValueError("streaming requests require the stream terminal parser")
    if response_bytes is not None or observed_adapter_boundary is not None:
        raise ValueError(
            "raw provider response self-attestation is forbidden; "
            "a controlled response observation is required"
        )
    observation = _require_provider_observation(observed_response)
    if observation.sealed_request is not request:
        raise ValueError("provider response belongs to a different exact request")
    if not observation.completed or not 200 <= observation.status_code <= 299:
        raise ValueError("provider response is not a successful complete transport")
    response = observation.response_bytes
    if not response:
        raise ValueError("complete provider response must be non-empty bytes")
    # A provider error envelope must never be relabelled as a successful model
    # answer merely because the transport returned bytes.
    try:
        decoded = json.loads(response.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        decoded = None
    if isinstance(decoded, dict) and "error" in decoded:
        raise ValueError("provider error response cannot become a complete attempt")
    _consume_provider_observation(observation)
    return _mint_complete_attempt(
        sealed_request=request,
        attempt_no=attempt_no,
        response_bytes=response,
        finish_reason=None,
    )


def parse_openai_sse_terminal_attempt(
    *,
    sealed_request: SealedProviderRequest,
    attempt_no: Any,
    observed_response: ProviderResponseObservation | None = None,
    sse_bytes: Any = None,
    observed_adapter_boundary: Any = None,
) -> ProviderAttemptCapability:
    """Parse a complete OpenAI-style SSE stream and mint its terminal token."""

    request = _require_live_request(sealed_request)
    if not request.is_streaming or request.adapter_boundary != OPENAI_HTTP_JSON_BOUNDARY:
        raise ValueError("request is not an OpenAI streaming request")
    if sse_bytes is not None or observed_adapter_boundary is not None:
        raise ValueError(
            "raw provider stream self-attestation is forbidden; "
            "a controlled response observation is required"
        )
    observation = _require_provider_observation(observed_response)
    if observation.sealed_request is not request:
        raise ValueError("provider stream belongs to a different exact request")
    if not observation.completed or not 200 <= observation.status_code <= 299:
        raise ValueError("provider stream is not a successful complete transport")
    stream_bytes = observation.response_bytes
    if not stream_bytes:
        raise ValueError("provider stream must be non-empty bytes")

    content: list[str] = []
    finish_reason: str | None = None
    saw_done = False
    for raw_line in stream_bytes.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith(b"data: "):
            raise ValueError("provider stream contains a non-data SSE line")
        payload = line[6:]
        if payload == b"[DONE]":
            if saw_done:
                raise ValueError("provider stream contains duplicate terminal markers")
            saw_done = True
            continue
        if saw_done:
            raise ValueError("provider stream contains data after its terminal marker")
        if finish_reason is not None:
            raise ValueError("provider stream contains data after its finish terminal")
        try:
            event = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("provider stream contains invalid UTF-8 JSON") from exc
        if not isinstance(event, dict) or set(event) != {"choices"}:
            raise ValueError("provider stream event fields are invalid")
        choices = event["choices"]
        if not isinstance(choices, list) or len(choices) != 1:
            raise ValueError("provider stream event must contain one choice")
        choice = _strict_object(
            choices[0],
            fields={"delta", "finish_reason"},
            label="provider stream choice",
        )
        delta = _strict_object(
            choice["delta"],
            fields={"content"},
            label="provider stream delta",
        )
        delta_content = delta["content"]
        if delta_content is not None:
            content.append(
                _validated_text(
                    delta_content,
                    label="provider stream delta.content",
                    required=False,
                )
            )
        event_finish = choice["finish_reason"]
        if event_finish is not None:
            event_finish = _validated_text(
                event_finish,
                label="provider stream finish_reason",
            )
            if finish_reason is not None:
                raise ValueError("provider stream contains duplicate finish reasons")
            finish_reason = event_finish

    response_bytes = "".join(content).encode("utf-8")
    if not saw_done or finish_reason != "stop" or not response_bytes:
        raise ValueError("provider stream is not a complete stop terminal")
    _consume_provider_observation(observation)
    return _mint_complete_attempt(
        sealed_request=request,
        attempt_no=attempt_no,
        response_bytes=response_bytes,
        finish_reason="stop",
    )


def _require_live_attempt(value: Any) -> ProviderAttemptCapability:
    attempt = _require_registered_attempt(value)
    request = _require_live_request(attempt.sealed_request)
    receipt = attempt.receipt()
    validate_provider_attempt_receipt(receipt)
    if receipt["requestReceiptSha256"] != request.receipt()["requestReceiptSha256"]:
        raise ValueError("live attempt is not bound to its request capability")
    if receipt["responseSha256"] != _sha256(attempt.response_bytes):
        raise ValueError("live attempt response bytes changed")
    if receipt["responseByteLength"] != len(attempt.response_bytes):
        raise ValueError("live attempt response length changed")
    return attempt


def assert_attempt_publishable(attempt_receipt: Any) -> None:
    """Require the live token; persisted receipts are audit evidence only."""

    attempt = _require_live_attempt(attempt_receipt)
    receipt = attempt.receipt()
    if (
        receipt["outcome"] != "complete"
        or receipt["streamTerminalState"] != "complete"
        or not receipt["responseSha256"]
    ):
        raise ValueError("attempt is not publishable")
    if receipt["isStreaming"] and receipt["finishReason"] != "stop":
        raise ValueError("attempt is not publishable")


@dataclass(frozen=True, slots=True)
class ProviderLineageAuthority:
    """Opaque composition-root decision for one attempt and output parent."""

    sealed_request: SealedProviderRequest = field(repr=False)
    attempt_no: int
    expected_request_parents: tuple[tuple[str, str, int, str], ...]
    output_parent: tuple[str, str, int]
    _mint_token: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint_token is not _LINEAGE_MINT_TOKEN:
            raise ValueError("ProviderLineageAuthority requires controlled registration")

    def __reduce__(self) -> Any:
        raise TypeError("provider lineage capabilities are not serializable")


def _lineage_snapshot(value: ProviderLineageAuthority) -> tuple[Any, ...]:
    return (
        id(value.sealed_request),
        value.attempt_no,
        value.expected_request_parents,
        value.output_parent,
    )


def _make_lineage_authority() -> tuple[
    Callable[..., ProviderLineageAuthority],
    Callable[[Any], ProviderLineageAuthority],
]:
    records: dict[int, tuple[ProviderLineageAuthority, tuple[Any, ...]]] = {}
    lock = threading.RLock()

    def register(
        *,
        request: SealedProviderRequest,
        attempt_no: Any,
        expected_request_parents: Any,
        output_parent: Any,
    ) -> ProviderLineageAuthority:
        live_request = _require_live_request(request)
        normalized_attempt = _validate_positive_integer(
            attempt_no,
            label="lineage authority.attempt_no",
        )
        normalized_parents = _validate_parent_hashes(expected_request_parents)
        normalized_output = _strict_object(
            output_parent,
            fields={"parentType", "parentId", "ordinal"},
            label="lineage authority.output_parent",
        )
        value = ProviderLineageAuthority(
            sealed_request=live_request,
            attempt_no=normalized_attempt,
            expected_request_parents=tuple(
                (
                    item["parentType"],
                    item["parentId"],
                    item["ordinal"],
                    item["sha256"],
                )
                for item in normalized_parents
            ),
            output_parent=(
                _validated_text(
                    normalized_output["parentType"],
                    label="lineage authority.output_parent.parentType",
                ),
                _validated_text(
                    normalized_output["parentId"],
                    label="lineage authority.output_parent.parentId",
                ),
                _validate_nonnegative_integer(
                    normalized_output["ordinal"],
                    label="lineage authority.output_parent.ordinal",
                ),
            ),
            _mint_token=_LINEAGE_MINT_TOKEN,
        )
        with lock:
            records[id(value)] = (value, _lineage_snapshot(value))
        return value

    def require(value: Any) -> ProviderLineageAuthority:
        if not isinstance(value, ProviderLineageAuthority):
            raise ValueError("a controlled authority lineage capability is required")
        with lock:
            record = records.get(id(value))
            if record is None or record[0] is not value:
                raise ValueError("lineage capability has no controlled authorization")
            if record[1] != _lineage_snapshot(value):
                raise ValueError("lineage authority identity changed")
        _require_live_request(value.sealed_request)
        return value

    return register, require


_register_lineage_authority, _require_lineage_authority = _make_lineage_authority()


def create_provider_lineage_authority(
    *,
    sealed_request: SealedProviderRequest,
    attempt_no: Any,
    expected_request_parents: Any,
    output_parent: Any,
) -> ProviderLineageAuthority:
    """Register the exact output lineage chosen by the trusted composition root."""

    return _register_lineage_authority(
        request=sealed_request,
        attempt_no=attempt_no,
        expected_request_parents=expected_request_parents,
        output_parent=output_parent,
    )


def build_parent_hash_from_attempt(
    *,
    attempt_receipt: Any,
    lineage_authority: ProviderLineageAuthority | None = None,
    authority_lineage_resolver: Callable[[str, str, str, int], Any] | None = None,
    parent_type: Any = None,
    parent_id: Any = None,
    ordinal: Any = None,
) -> dict[str, Any]:
    attempt = _require_live_attempt(attempt_receipt)
    assert_attempt_publishable(attempt)
    if parent_type is not None or parent_id is not None or ordinal is not None:
        raise ValueError("output parent identity must come from the authority resolver")
    if authority_lineage_resolver is not None:
        raise ValueError("raw authority lineage resolvers are forbidden")
    authority = _require_lineage_authority(lineage_authority)
    request = attempt.sealed_request
    if authority.sealed_request is not request or authority.attempt_no != attempt.attempt_no:
        raise ValueError("authority lineage is bound to a different request attempt")
    expected_parents = [
        {
            "parentType": item[0],
            "parentId": item[1],
            "ordinal": item[2],
            "sha256": item[3],
        }
        for item in authority.expected_request_parents
    ]
    actual_parents = [
        {
            "parentType": item[0],
            "parentId": item[1],
            "ordinal": item[2],
            "sha256": item[3],
        }
        for item in request.parent_hashes
    ]
    if expected_parents != actual_parents:
        raise ValueError("request parent set disagrees with authority lineage")
    receipt = attempt.receipt()
    _consume_attempt_for_parent(attempt)
    return {
        "parentType": authority.output_parent[0],
        "parentId": authority.output_parent[1],
        "ordinal": authority.output_parent[2],
        "sha256": receipt["responseSha256"],
    }
