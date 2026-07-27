"""Fail-closed, body-free input manifest for workspace-answer model calls.

The module is deliberately pure: it performs no database, filesystem, network,
or clock I/O. Authority is injected through an opaque in-process resolver
capability.  That capability is the trust boundary; this module cannot prove
that an arbitrary Python callback is a real server authority resolver.

The current binder is deliberately available only to isolated contract tests.
Production live authority remains unavailable until an external composition
root adapter is integrated. Never expose a capability through HTTP, IPC, model
output, or persisted JSON.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import threading
import weakref
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

from app.services.projection_input_manifest import (
    _canonical_value,
    projection_input_manifest_fingerprint,
)


CONTRACT_VERSION = "PROJECTION-INPUT-MANIFEST-RECEIPT-v3"
PROVIDER_CALL_BINDING_VERSION = "PROVIDER-CALL-BINDING-v3"
PUBLICATION_BINDING_VERSION = "PROJECTION-PUBLICATION-BINDING-v3"

PURPOSES = frozenset(
    {
        "source_grounded_answer",
        "entity_grounded_answer",
        "mixed_grounded_answer",
        "source_free_answer",
    }
)
COLLECTOR_STATUSES = frozenset({"complete", "empty", "blocked"})
GROUNDING_MODES = frozenset({"source", "entity", "mixed", "source_free"})
AUTHORITY_TYPES = {
    "source": frozenset({"knowledge_document", "document_chunk", "chat_message"}),
    "entity": frozenset({"verified_entity", "verified_fact"}),
}
SOURCE_FREE_TYPES = frozenset({"fixed_system_template", "original_user_message"})
_HEX_64 = re.compile(r"^[0-9a-f]{64}$")
_NONCE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_CAPABILITY_SEAL = object()
_PROVIDER_CALL_SEAL = object()
_TRUSTED_RESOLVER_COORDINATES = frozenset(
    {("trusted_context_resolver", "r3")}
)


def _strict_object(value: Any, *, fields: set[str], label: str) -> dict[str, Any]:
    canonical = _canonical_value(value)
    if not isinstance(canonical, dict) or set(canonical) != fields:
        raise ValueError(f"{label} fields are invalid")
    return canonical


def _required_text(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    return value.strip()


def _hex64(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or _HEX_64.fullmatch(value) is None:
        raise ValueError(f"{label} must be lowercase sha256 hex")
    return value


def _positive_int(value: Any, *, label: str, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label} is invalid")
    return value


def _utc_timestamp(value: Any, *, label: str) -> str:
    text = _required_text(value, label=label)
    if not text.endswith("Z"):
        raise ValueError(f"{label} must be UTC with Z suffix")
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError(f"{label} is invalid") from exc
    if parsed.tzinfo != timezone.utc:
        raise ValueError(f"{label} must be UTC")
    return text


def _timestamp_value(value: str) -> datetime:
    return datetime.fromisoformat(value[:-1] + "+00:00")


def _text_binding(text: Any, *, label: str) -> dict[str, Any]:
    normalized = _required_text(text, label=label)
    encoded = normalized.encode("utf-8")
    return {
        "textSha256": hashlib.sha256(encoded).hexdigest(),
        "textLength": len(normalized),
        "textByteLength": len(encoded),
    }


class _ResolverRuntime:
    """Server-owned live state that is never reachable through the capability."""

    __slots__ = ("selections", "sequence", "identity", "lock")

    def __init__(self) -> None:
        self.selections: dict[str, dict[str, Any]] = {}
        self.sequence = 0
        self.identity = object()
        self.lock = threading.RLock()


class TrustedResolverCapability:
    """Opaque process capability injected by the trusted server composition root.

    Object identity prevents a request/model-produced dict from masquerading as
    a resolver. It is not a cryptographic trust proof against malicious Python
    code already executing in the server process.
    """

    __slots__ = (
        "_seal",
        "_locked",
        "__weakref__",
    )

    def __init__(
        self,
        *,
        resolver_id: str,
        resolver_version: str,
        resolve: Callable[[Mapping[str, Any]], Mapping[str, Any]],
        recheck: Callable[[str, Mapping[str, Any], str], Mapping[str, Any]],
        registered_templates: Mapping[str, Mapping[str, Any]],
        _seal: object,
    ) -> None:
        if _seal is not _CAPABILITY_SEAL:
            raise TypeError("trusted resolver capability cannot be caller-constructed")
        object.__setattr__(self, "_locked", False)
        _required_text(resolver_id, label="resolverId")
        _required_text(resolver_version, label="resolverVersion")
        if not callable(resolve) or not callable(recheck):
            raise TypeError("trusted resolver callbacks are required")
        object.__setattr__(self, "_seal", _seal)
        object.__setattr__(self, "_locked", True)

    @property
    def resolver_id(self) -> str:
        return _capability_record(self)["resolverId"]

    @property
    def resolver_version(self) -> str:
        return _capability_record(self)["resolverVersion"]

    @property
    def _registered_templates(self) -> Mapping[str, Mapping[str, Any]]:
        return _capability_record(self)["registeredTemplates"]

    @property
    def _runtime(self) -> Any:
        raise AttributeError(
            "trusted resolver runtime is immutable and not exposed through the capability"
        )

    def __setattr__(self, _name: str, _value: Any) -> None:
        if getattr(self, "_locked", False):
            raise AttributeError("trusted resolver capability is immutable and read-only")
        object.__setattr__(self, _name, _value)

    def __reduce__(self) -> Any:
        raise TypeError("trusted resolver capability is not serializable")


def _make_capability_registry() -> tuple[
    Callable[[TrustedResolverCapability, dict[str, Any], Callable[..., Any]], None],
    Callable[[Any], dict[str, Any]],
    Callable[[Any, Mapping[str, Any]], Mapping[str, Any]],
]:
    """Keep live authority state in a lexical registry, not capability fields."""

    records: weakref.WeakKeyDictionary[
        TrustedResolverCapability, dict[str, Any]
    ] = weakref.WeakKeyDictionary()
    dispatch_by_identity: dict[
        object, Callable[[Mapping[str, Any]], Mapping[str, Any]]
    ] = {}

    def register(
        capability: TrustedResolverCapability,
        record: dict[str, Any],
        resolve: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    ) -> None:
        runtime = record["runtime"]
        if capability in records or runtime.identity in dispatch_by_identity:
            raise TypeError(
                "trusted resolver registration is immutable and single-assignment"
            )
        dispatch_by_identity[runtime.identity] = resolve
        records[capability] = record

    def record_for(value: Any) -> dict[str, Any]:
        if type(value) is not TrustedResolverCapability:
            raise TypeError("a trusted resolver capability is required")
        record = records.get(value)
        if record is None:
            raise TypeError("a live composition root trusted resolver is required")
        return record

    def resolve_for(
        value: Any, request: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        runtime = record_for(value)["runtime"]
        resolve = dispatch_by_identity.get(runtime.identity)
        if resolve is None:
            raise TypeError("trusted resolver dispatch is unavailable")
        return resolve(request)

    return register, record_for, resolve_for


(
    _register_capability_record,
    _capability_record,
    _resolve_with_capability,
) = _make_capability_registry()


def _runtime_for(value: Any) -> _ResolverRuntime:
    return _capability_record(value)["runtime"]


class TrustedProviderCallBinding:
    """Opaque proof created at the trusted provider-adapter boundary.

    The public audit receipt contains hashes and lengths only.  Publication
    additionally requires this live capability, so a caller cannot replace the
    proof with a request/model-produced mapping and a recomputed digest.

    This object proves which bytes the trusted adapter bound.  The composition
    root must call ``bind_workspace_answer_provider_call_v3`` immediately before
    sending those exact bytes; a pure module cannot observe a network socket.
    """

    __slots__ = (
        "_audit_receipt", "_manifest_sha256", "_selection_id",
        "_selection_sequence", "_request_binding_sha256", "_authority_selection_sha256",
        "_request_attempt", "_nonce", "_provider_id", "_model_id",
        "_exact_request_sha256", "_exact_request_byte_length",
        "_resolver_identity", "_seal", "_locked",
    )

    def __init__(
        self,
        *,
        receipt: Mapping[str, Any],
        manifest_sha256: str,
        selection_id: str,
        selection_sequence: int,
        request_binding_sha256: str,
        authority_selection_sha256: str,
        request_attempt: int,
        nonce: str,
        provider_id: str,
        model_id: str,
        exact_request_sha256: str,
        exact_request_byte_length: int,
        resolver_identity: object,
        _seal: object,
    ) -> None:
        if _seal is not _PROVIDER_CALL_SEAL:
            raise TypeError("trusted provider-call binding cannot be caller-constructed")
        object.__setattr__(self, "_locked", False)
        object.__setattr__(self, "_audit_receipt", _deep_freeze(receipt))
        for name, value in (
            ("_manifest_sha256", manifest_sha256),
            ("_selection_id", selection_id),
            ("_selection_sequence", selection_sequence),
            ("_request_binding_sha256", request_binding_sha256),
            ("_authority_selection_sha256", authority_selection_sha256),
            ("_request_attempt", request_attempt),
            ("_nonce", nonce),
            ("_provider_id", provider_id),
            ("_model_id", model_id),
            ("_exact_request_sha256", exact_request_sha256),
            ("_exact_request_byte_length", exact_request_byte_length),
            ("_resolver_identity", resolver_identity),
            ("_seal", _seal),
        ):
            object.__setattr__(self, name, value)
        object.__setattr__(self, "_locked", True)

    def audit_receipt(self) -> dict[str, Any]:
        """Return the body-free audit record; it is not a publication token."""

        return _canonical_value(self._audit_receipt)

    def __setattr__(self, _name: str, _value: Any) -> None:
        if getattr(self, "_locked", False):
            raise AttributeError("trusted provider-call binding is immutable and read-only")
        object.__setattr__(self, _name, _value)

    def __reduce__(self) -> Any:
        raise TypeError("trusted provider-call binding is not serializable")


def _require_provider_call_binding(value: Any) -> TrustedProviderCallBinding:
    if (
        type(value) is not TrustedProviderCallBinding
        or value._seal is not _PROVIDER_CALL_SEAL
    ):
        raise TypeError("a live trusted provider-call binding is required")
    return value


def _deep_freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _deep_freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_deep_freeze(item) for item in value)
    return value


def _bind_trusted_resolver_capability(
    *,
    resolver_id: str,
    resolver_version: str,
    resolve: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    recheck: Callable[[str, Mapping[str, Any], str], Mapping[str, Any]],
    registered_templates: Mapping[str, Mapping[str, Any]],
) -> TrustedResolverCapability:
    """Bind the synthetic contract-test resolver.

    This compatibility entry point exists only for isolated contract tests.
    Production remains fail-closed until an external composition-root adapter
    supplies live authority without exposing a feature-callable minter.
    Caller-supplied coordinates, labels, or template provenance are never
    sufficient authority.
    """

    if not (
        os.environ.get("PYTEST_CURRENT_TEST")
        and "pytest" in sys.modules
    ):
        raise TypeError(
            "trusted composition root live authority is not integrated; "
            "feature code cannot mint resolver capabilities"
        )
    normalized_resolver_id = _required_text(resolver_id, label="resolverId")
    normalized_resolver_version = _required_text(
        resolver_version, label="resolverVersion"
    )
    if (
        normalized_resolver_id,
        normalized_resolver_version,
    ) not in _TRUSTED_RESOLVER_COORDINATES:
        raise TypeError(
            "resolver capability is available only from the trusted composition root"
        )
    normalized_templates = _normalize_template_registry(registered_templates)
    allowed_templates = _composition_root_static_templates()
    for key, binding in normalized_templates.items():
        if key not in allowed_templates or _canonical_value(binding) != _canonical_value(
            allowed_templates[key]
        ):
            raise ValueError(
                "authority selection receipt rejected: template lacks trusted "
                "composition root registration or provenance"
            )
    capability = TrustedResolverCapability(
        resolver_id=resolver_id,
        resolver_version=resolver_version,
        resolve=resolve,
        recheck=recheck,
        registered_templates=registered_templates,
        _seal=_CAPABILITY_SEAL,
    )
    runtime = _ResolverRuntime()
    _register_capability_record(
        capability,
        {
            "resolverId": normalized_resolver_id,
            "resolverVersion": normalized_resolver_version,
            "runtime": runtime,
            "registeredTemplates": normalized_templates,
        },
        resolve,
    )
    return capability


def bind_verified_lab_runtime_resolver_capability(
    *,
    lab_authority: Any,
    resolve: Callable[[Mapping[str, Any]], Mapping[str, Any]],
) -> TrustedResolverCapability:
    """Bind the run004 resolver at the already-verified server composition root.

    The ordinary production minter remains closed.  This narrow entry point is
    available only while the process is running under the immutable T1 lab
    authority, whose policy forbids external models and whose binding is
    reloaded from the signed environment before the capability is minted.
    """

    from app.services.lab_runtime_authority import (  # noqa: PLC0415
        require_lab_runtime_authority,
    )

    live_authority = require_lab_runtime_authority()
    if lab_authority != live_authority:
        raise TypeError("lab resolver requires the live verified runtime authority")
    if live_authority.external_models_enabled:
        raise TypeError("lab resolver requires external models to remain disabled")
    if not callable(resolve):
        raise TypeError("lab resolver requires a live database authority callback")
    capability = TrustedResolverCapability(
        resolver_id="trusted_context_resolver",
        resolver_version="r3",
        resolve=resolve,
        recheck=lambda _phase, _manifest, _now: {},
        registered_templates={},
        _seal=_CAPABILITY_SEAL,
    )
    _register_capability_record(
        capability,
        {
            "resolverId": "trusted_context_resolver",
            "resolverVersion": "r3",
            "runtime": _ResolverRuntime(),
            "registeredTemplates": _normalize_template_registry({}),
            "labRuntimeBindingSha256": live_authority.binding_sha256,
        },
        resolve,
    )
    return capability


def _bind_structural_validation_capability(
    *,
    resolver_id: str,
    resolver_version: str,
    registered_templates: Mapping[str, Mapping[str, Any]],
) -> TrustedResolverCapability:
    """Create a short-lived structural parser aid, never a live authority."""

    capability = TrustedResolverCapability(
        resolver_id=resolver_id,
        resolver_version=resolver_version,
        resolve=lambda _request: {},
        recheck=lambda _phase, _manifest, _now: {},
        registered_templates=registered_templates,
        _seal=_CAPABILITY_SEAL,
    )
    _register_capability_record(
        capability,
        {
            "resolverId": _required_text(resolver_id, label="resolverId"),
            "resolverVersion": _required_text(
                resolver_version, label="resolverVersion"
            ),
            "runtime": _ResolverRuntime(),
            "registeredTemplates": _normalize_template_registry(
                registered_templates
            ),
            "structuralOnly": True,
        },
        lambda _request: {},
    )
    return capability


def _require_capability(value: Any) -> TrustedResolverCapability:
    record = _capability_record(value)
    if record.get("structuralOnly") is True:
        raise TypeError(
            "structural validation capability cannot authorize a live resolver"
        )
    return value


def _normalize_template_registry(
    registry: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Mapping[str, Any]]:
    if not isinstance(registry, Mapping):
        raise ValueError("registered template registry is invalid")
    normalized: dict[str, dict[str, Any]] = {}
    for key, raw in registry.items():
        template_key = _required_text(key, label="template registry key")
        item = _strict_object(
            raw,
            fields={
                "textSha256", "textLength", "textByteLength",
                "classification", "provenance",
            },
            label="registered template",
        )
        item["textSha256"] = _hex64(item["textSha256"], label="template.textSha256")
        item["textLength"] = _positive_int(item["textLength"], label="template.textLength")
        item["textByteLength"] = _positive_int(
            item["textByteLength"], label="template.textByteLength"
        )
        if item["classification"] != "trusted_system_instruction":
            raise ValueError("customer data cannot claim trusted template classification")
        if item["provenance"] != "composition_root_static":
            raise ValueError("trusted template provenance is invalid")
        normalized[template_key] = item
    return _deep_freeze(normalized)


def _composition_root_static_templates() -> Mapping[str, Mapping[str, Any]]:
    """Return the code-owned template allowlist, never a caller-owned registry."""

    return _deep_freeze(
        {
            "system_workspace_answer@v1": {
                **_text_binding("系统模板", label="system workspace-answer template"),
                "classification": "trusted_system_instruction",
                "provenance": "composition_root_static",
            }
        }
    )


def _normalize_scope_and_audience(
    scope: Any, audience: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    normalized_scope = _strict_object(
        scope,
        fields={"clientId", "sandboxId", "organizationId"},
        label="scope",
    )
    normalized_scope["clientId"] = _required_text(
        normalized_scope["clientId"], label="scope.clientId"
    )
    normalized_scope["sandboxId"] = _required_text(
        normalized_scope["sandboxId"], label="scope.sandboxId"
    )
    if not isinstance(normalized_scope["organizationId"], str):
        raise ValueError("scope.organizationId must be text")
    normalized_scope["organizationId"] = normalized_scope["organizationId"].strip()

    normalized_audience = _strict_object(
        audience, fields={"kind", "audienceId"}, label="audience"
    )
    kind = _required_text(normalized_audience["kind"], label="audience.kind")
    audience_id = _required_text(
        normalized_audience["audienceId"], label="audience.audienceId"
    )
    if kind == "local_single_user":
        if normalized_scope["organizationId"]:
            raise ValueError("local audience cannot carry organization scope")
    elif kind == "organization_public":
        if not normalized_scope["organizationId"]:
            raise ValueError("organization audience requires organization scope")
        if audience_id != normalized_scope["organizationId"]:
            raise ValueError("organization audience must match organization scope")
    else:
        raise ValueError("audience kind is invalid")
    normalized_audience["kind"] = kind
    normalized_audience["audienceId"] = audience_id
    return normalized_scope, normalized_audience


def _normalize_parent(parent: Any, *, prompt_meta: Mapping[str, Any]) -> dict[str, Any]:
    normalized = _strict_object(
        parent,
        fields={"parentType", "parentId", "parentVersion", "parentManifestSha256"},
        label="parent",
    )
    parent_type = _required_text(normalized["parentType"], label="parent.parentType")
    normalized["parentId"] = _required_text(normalized["parentId"], label="parent.parentId")
    normalized["parentVersion"] = _required_text(
        normalized["parentVersion"], label="parent.parentVersion"
    )
    if parent_type == "original_user_message":
        if normalized["parentManifestSha256"] is not None:
            raise ValueError("root user-message parent cannot carry a manifest hash")
        if (
            normalized["parentId"] != prompt_meta["messageId"]
            or normalized["parentVersion"] != prompt_meta["messageVersion"]
        ):
            raise ValueError("root parent must match the original user message")
    elif parent_type == "prior_answer_manifest":
        normalized["parentManifestSha256"] = _hex64(
            normalized["parentManifestSha256"], label="parent.parentManifestSha256"
        )
    else:
        raise ValueError("parent type is invalid")
    normalized["parentType"] = parent_type
    return normalized


def _normalize_collector_bundle(
    bundle: Mapping[str, Any],
    *,
    selection: Mapping[str, Any],
) -> tuple[list[str], list[dict[str, Any]]]:
    required_raw = bundle["requiredCollectors"]
    collectors_raw = bundle["collectors"]
    if not isinstance(required_raw, list) or not isinstance(collectors_raw, list):
        raise ValueError("resolver collector set is invalid")
    required = [_required_text(item, label="required collector") for item in required_raw]
    if required != sorted(required) or len(required) != len(set(required)) or not required:
        raise ValueError("resolver required collectors must be non-empty, unique, and sorted")
    normalized: list[dict[str, Any]] = []
    for raw in collectors_raw:
        item = _strict_object(
            raw,
            fields={
                "collectorId",
                "status",
                "selectionPolicyId",
                "selectionPolicyVersion",
                "groundingMode",
                "blockedReason",
            },
            label="resolver collector",
        )
        item["collectorId"] = _required_text(
            item["collectorId"], label="collector.collectorId"
        )
        if item["status"] not in COLLECTOR_STATUSES:
            raise ValueError("collector status is invalid")
        if item["groundingMode"] not in GROUNDING_MODES:
            raise ValueError("collector grounding mode is invalid")
        if (
            item["selectionPolicyId"] != selection["policyId"]
            or item["selectionPolicyVersion"] != selection["policyVersion"]
        ):
            raise ValueError("collector selection policy is invalid")
        reason = item["blockedReason"]
        if reason is not None and not isinstance(reason, str):
            raise ValueError("collector blocked reason is invalid")
        reason = str(reason or "").strip()
        if (item["status"] == "blocked") != bool(reason):
            raise ValueError("collector blocked reason contradicts status")
        item["blockedReason"] = reason or None
        normalized.append(item)
    ids = [item["collectorId"] for item in normalized]
    if ids != required:
        raise ValueError("resolver collector set is missing, unknown, or unsorted")
    return required, normalized


def _normalize_authority_refs(
    raw_refs: Any,
    *,
    scope: Mapping[str, Any],
    cutoff: Mapping[str, Any],
    collectors: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(raw_refs, list):
        raise ValueError("resolver authority refs are invalid")
    collector_by_id = {item["collectorId"]: item for item in collectors}
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_refs:
        item = _strict_object(
            raw,
            fields={
                "collectorId", "fragmentId", "ordinal", "groundingType",
                "authorityType", "authorityId", "authorityVersion", "textSha256",
                "textLength", "textByteLength", "lifecycleState",
                "queryabilityDecision", "aclDecision", "scope", "knowledgeCutoff",
            },
            label="sealed authority ref",
        )
        collector_id = _required_text(item["collectorId"], label="authority.collectorId")
        item["collectorId"] = collector_id
        collector = collector_by_id.get(collector_id)
        if collector is None or collector["status"] != "complete":
            raise ValueError("authority ref requires a complete registered collector")
        grounding = _required_text(item["groundingType"], label="authority.groundingType")
        authority_type = _required_text(item["authorityType"], label="authority.authorityType")
        item["groundingType"] = grounding
        item["authorityType"] = authority_type
        if grounding not in AUTHORITY_TYPES or authority_type not in AUTHORITY_TYPES[grounding]:
            raise ValueError("candidate or unregistered dependency cannot claim authority")
        if collector["groundingMode"] not in {grounding, "mixed"}:
            raise ValueError("authority grounding contradicts collector mode")
        fragment_id = _required_text(item["fragmentId"], label="authority.fragmentId")
        item["fragmentId"] = fragment_id
        if fragment_id in seen:
            raise ValueError("input fragment ids must be unique")
        seen.add(fragment_id)
        item["ordinal"] = _positive_int(item["ordinal"], label="authority.ordinal", minimum=0)
        item["authorityId"] = _required_text(item["authorityId"], label="authority.authorityId")
        item["authorityVersion"] = _required_text(
            item["authorityVersion"], label="authority.authorityVersion"
        )
        item["textSha256"] = _hex64(item["textSha256"], label="authority.textSha256")
        item["textLength"] = _positive_int(item["textLength"], label="authority.textLength")
        item["textByteLength"] = _positive_int(
            item["textByteLength"], label="authority.textByteLength"
        )
        if item["lifecycleState"] != "active" or item["queryabilityDecision"] != "allow" or item["aclDecision"] != "allow":
            raise ValueError("authority ref is not active, queryable, and authorized")
        if _canonical_value(item["scope"]) != _canonical_value(scope):
            raise ValueError("authority ref scope mismatch")
        if item["knowledgeCutoff"] != cutoff["knowledgeCutoff"]:
            raise ValueError("authority ref cutoff mismatch")
        normalized.append(item)
    return normalized


def _normalize_source_free_refs(
    raw_refs: Any,
    *,
    prompt: Mapping[str, Any],
    collectors: Sequence[Mapping[str, Any]],
    capability: TrustedResolverCapability,
    used_fragment_ids: set[str],
) -> list[dict[str, Any]]:
    if not isinstance(raw_refs, list):
        raise ValueError("resolver source-free refs are invalid")
    collector_by_id = {item["collectorId"]: item for item in collectors}
    normalized: list[dict[str, Any]] = []
    original_message_count = 0
    for raw in raw_refs:
        item = _strict_object(
            raw,
            fields={
                "collectorId", "fragmentId", "ordinal", "inputType", "inputId",
                "inputVersion", "textSha256", "textLength", "textByteLength",
            },
            label="sealed source-free ref",
        )
        collector_id = _required_text(item["collectorId"], label="sourceFree.collectorId")
        item["collectorId"] = collector_id
        collector = collector_by_id.get(collector_id)
        if collector is None or collector["status"] != "complete" or collector["groundingMode"] != "source_free":
            raise ValueError("source-free ref requires a complete source-free collector")
        fragment_id = _required_text(item["fragmentId"], label="sourceFree.fragmentId")
        item["fragmentId"] = fragment_id
        if fragment_id in used_fragment_ids:
            raise ValueError("input fragment ids must be unique")
        used_fragment_ids.add(fragment_id)
        item["ordinal"] = _positive_int(item["ordinal"], label="sourceFree.ordinal", minimum=0)
        input_type = _required_text(item["inputType"], label="sourceFree.inputType")
        item["inputType"] = input_type
        if input_type not in SOURCE_FREE_TYPES:
            raise ValueError("customer data cannot be registered as source-free")
        item["inputId"] = _required_text(item["inputId"], label="sourceFree.inputId")
        item["inputVersion"] = _required_text(
            item["inputVersion"], label="sourceFree.inputVersion"
        )
        item["textSha256"] = _hex64(item["textSha256"], label="sourceFree.textSha256")
        item["textLength"] = _positive_int(item["textLength"], label="sourceFree.textLength")
        item["textByteLength"] = _positive_int(
            item["textByteLength"], label="sourceFree.textByteLength"
        )
        binding = {
            "textSha256": item["textSha256"],
            "textLength": item["textLength"],
            "textByteLength": item["textByteLength"],
        }
        if input_type == "original_user_message":
            original_message_count += 1
            if (
                item["inputId"] != prompt["messageId"]
                or item["inputVersion"] != prompt["messageVersion"]
                or binding != {key: prompt[key] for key in binding}
            ):
                raise ValueError("original user message ref does not match prompt")
        else:
            registry_key = f"{item['inputId']}@{item['inputVersion']}"
            registered = capability._registered_templates.get(registry_key)
            if registered is None or any(
                registered[key] != value for key, value in binding.items()
            ):
                raise ValueError("source-free template is not registered")
            if (
                registered["classification"] != "trusted_system_instruction"
                or registered["provenance"] != "composition_root_static"
            ):
                raise ValueError("trusted template provenance is invalid")
        normalized.append(item)
    if original_message_count != 1:
        raise ValueError("exactly one original user-message ref is required")
    return normalized


def _normalize_resolver_bundle(
    raw: Any,
    *,
    capability: TrustedResolverCapability,
    scope: Mapping[str, Any],
    cutoff: Mapping[str, Any],
    prompt: Mapping[str, Any],
) -> dict[str, Any]:
    bundle = _strict_object(
        raw,
        fields={
            "resolverId", "resolverVersion", "resolverReceiptId",
            "resolverReceiptVersion", "resolverReceiptSha256", "selectionPolicy",
            "requiredCollectors", "collectors", "authorityRefs", "sourceFreeRefs",
        },
        label="trusted resolver bundle",
    )
    if bundle["resolverId"] != capability.resolver_id or bundle["resolverVersion"] != capability.resolver_version:
        raise ValueError("resolver identity mismatch")
    bundle["resolverReceiptId"] = _required_text(
        bundle["resolverReceiptId"], label="resolverReceiptId"
    )
    bundle["resolverReceiptVersion"] = _required_text(
        bundle["resolverReceiptVersion"], label="resolverReceiptVersion"
    )
    bundle["resolverReceiptSha256"] = _hex64(
        bundle["resolverReceiptSha256"], label="resolverReceiptSha256"
    )
    selection = _strict_object(
        bundle["selectionPolicy"],
        fields={"policyId", "policyVersion"},
        label="resolver selection policy",
    )
    selection["policyId"] = _required_text(selection["policyId"], label="selection.policyId")
    selection["policyVersion"] = _required_text(
        selection["policyVersion"], label="selection.policyVersion"
    )
    required, collectors = _normalize_collector_bundle(bundle, selection=selection)
    authority_refs = _normalize_authority_refs(
        bundle["authorityRefs"], scope=scope, cutoff=cutoff, collectors=collectors
    )
    source_free_refs = _normalize_source_free_refs(
        bundle["sourceFreeRefs"],
        prompt=prompt,
        collectors=collectors,
        capability=capability,
        used_fragment_ids={item["fragmentId"] for item in authority_refs},
    )
    all_refs = sorted(authority_refs + source_free_refs, key=lambda item: item["ordinal"])
    if [item["ordinal"] for item in all_refs] != list(range(len(all_refs))):
        raise ValueError("resolver inputs must use contiguous canonical order")
    counts = {collector_id: 0 for collector_id in required}
    for item in all_refs:
        counts[item["collectorId"]] += 1
    for collector in collectors:
        count = counts[collector["collectorId"]]
        if collector["status"] == "complete" and count == 0:
            raise ValueError("complete collector emitted no refs")
        if collector["status"] in {"empty", "blocked"} and count:
            raise ValueError("empty or blocked collector emitted refs")
    return {
        "resolverId": bundle["resolverId"],
        "resolverVersion": bundle["resolverVersion"],
        "resolverReceiptId": bundle["resolverReceiptId"],
        "resolverReceiptVersion": bundle["resolverReceiptVersion"],
        "resolverReceiptSha256": bundle["resolverReceiptSha256"],
        "selectionPolicy": selection,
        "requiredCollectors": required,
        "collectors": collectors,
        "authorityRefs": authority_refs,
        "sourceFreeRefs": source_free_refs,
    }


def _purpose_satisfied(purpose: str, refs: Sequence[Mapping[str, Any]]) -> bool:
    types = {item["groundingType"] for item in refs}
    if purpose == "source_grounded_answer":
        return bool(refs) and types == {"source"}
    if purpose == "entity_grounded_answer":
        return bool(refs) and types == {"entity"}
    if purpose == "mixed_grounded_answer":
        return "source" in types and "entity" in types
    return purpose == "source_free_answer" and not refs


_RESOLVER_REQUEST_FIELDS = (
    "projectionType", "projectionId", "purpose", "scope", "capability",
    "audience", "cutoff", "prompt", "parent", "issuedAt", "expiresAt",
    "requestAttempt", "nonce",
)
_AUTHORITY_SELECTION_FIELDS = (
    "resolverId", "resolverVersion", "resolverReceiptId",
    "resolverReceiptVersion", "resolverReceiptSha256", "selectionPolicy",
    "requiredCollectors", "collectors", "authorityRefs", "sourceFreeRefs",
)


def _resolver_request_from_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return _canonical_value({key: manifest[key] for key in _RESOLVER_REQUEST_FIELDS})


def _authority_selection_payload(bundle: Mapping[str, Any]) -> dict[str, Any]:
    return _canonical_value({key: bundle[key] for key in _AUTHORITY_SELECTION_FIELDS})


def _register_initial_selection(
    *,
    capability: TrustedResolverCapability,
    resolver_request: Mapping[str, Any],
    bundle: Mapping[str, Any],
    selected_at: str,
) -> dict[str, Any]:
    runtime = _runtime_for(capability)
    with runtime.lock:
        runtime.sequence += 1
        sequence = runtime.sequence
        selection_id = f"selection_{sequence}_{resolver_request['nonce']}"
        if selection_id in runtime.selections:
            raise ValueError("live authority selection nonce was already used")
        request_binding = projection_input_manifest_fingerprint(resolver_request)
        authority_binding = projection_input_manifest_fingerprint(
            _authority_selection_payload(bundle)
        )
        record = {
            "selectionId": selection_id,
            "initialSequence": sequence,
            "lastSequence": sequence,
            "requestBindingSha256": request_binding,
            "authoritySelectionSha256": authority_binding,
            "resolverReceiptSha256": bundle["resolverReceiptSha256"],
            "preCallConsumed": False,
        }
        runtime.selections[selection_id] = record
    return {
        "selectionId": selection_id,
        "selectionSequence": sequence,
        "phase": "initial",
        "selectedAt": selected_at,
        "requestBindingSha256": request_binding,
        "authoritySelectionSha256": authority_binding,
        "resolverReceiptSha256": bundle["resolverReceiptSha256"],
    }


def build_workspace_answer_input_manifest_v3(
    *,
    projection_id: str,
    purpose: str,
    scope: Mapping[str, Any],
    capability: Mapping[str, Any],
    audience: Mapping[str, Any],
    cutoff: Mapping[str, Any],
    prompt: Mapping[str, Any],
    parent: Mapping[str, Any],
    issued_at: str,
    expires_at: str,
    request_attempt: int,
    nonce: str,
    resolver_capability: TrustedResolverCapability,
) -> dict[str, Any]:
    """Resolve, normalize, and seal one body-free model input manifest."""

    trusted = _require_capability(resolver_capability)
    normalized_scope, normalized_audience = _normalize_scope_and_audience(scope, audience)
    projection_identifier = _required_text(projection_id, label="projectionId")
    normalized_purpose = _required_text(purpose, label="purpose")
    if normalized_purpose not in PURPOSES:
        raise ValueError("purpose is invalid")
    normalized_capability = _strict_object(
        capability,
        fields={"capabilityId", "capabilityVersion"},
        label="capability",
    )
    if normalized_capability != {"capabilityId": "workspace_answer", "capabilityVersion": "v3"}:
        raise ValueError("workspace-answer capability contract is invalid")
    normalized_cutoff = _strict_object(
        cutoff,
        fields={"knowledgeCutoff", "lifecycleSnapshotVersion"},
        label="cutoff",
    )
    normalized_cutoff["knowledgeCutoff"] = _utc_timestamp(
        normalized_cutoff["knowledgeCutoff"], label="cutoff.knowledgeCutoff"
    )
    normalized_cutoff["lifecycleSnapshotVersion"] = _required_text(
        normalized_cutoff["lifecycleSnapshotVersion"], label="cutoff.lifecycleSnapshotVersion"
    )
    normalized_prompt_input = _strict_object(
        prompt, fields={"messageId", "messageVersion", "text"}, label="prompt"
    )
    prompt_meta = {
        "messageId": _required_text(normalized_prompt_input["messageId"], label="prompt.messageId"),
        "messageVersion": _required_text(
            normalized_prompt_input["messageVersion"], label="prompt.messageVersion"
        ),
        **_text_binding(normalized_prompt_input["text"], label="prompt.text"),
    }
    normalized_parent = _normalize_parent(parent, prompt_meta=prompt_meta)
    issued = _utc_timestamp(issued_at, label="issuedAt")
    expires = _utc_timestamp(expires_at, label="expiresAt")
    if _timestamp_value(expires) <= _timestamp_value(issued):
        raise ValueError("expiresAt must be after issuedAt")
    attempt = _positive_int(request_attempt, label="requestAttempt")
    normalized_nonce = _required_text(nonce, label="nonce")
    if _NONCE.fullmatch(normalized_nonce) is None:
        raise ValueError("nonce is invalid")
    resolver_request = _canonical_value(
        {
            "projectionType": "chat_message",
            "projectionId": projection_identifier,
            "purpose": normalized_purpose,
            "scope": normalized_scope,
            "capability": normalized_capability,
            "audience": normalized_audience,
            "cutoff": normalized_cutoff,
            "prompt": prompt_meta,
            "parent": normalized_parent,
            "issuedAt": issued,
            "expiresAt": expires,
            "requestAttempt": attempt,
            "nonce": normalized_nonce,
        }
    )
    raw_bundle = _resolve_with_capability(
        trusted, _canonical_value(resolver_request)
    )
    bundle = _normalize_resolver_bundle(
        raw_bundle,
        capability=trusted,
        scope=normalized_scope,
        cutoff=normalized_cutoff,
        prompt=prompt_meta,
    )
    blocked = any(item["status"] == "blocked" for item in bundle["collectors"])
    purpose_ok = _purpose_satisfied(normalized_purpose, bundle["authorityRefs"])
    initial_selection = _register_initial_selection(
        capability=trusted,
        resolver_request=resolver_request,
        bundle=bundle,
        selected_at=issued,
    )
    manifest = _canonical_value(
        {
            "contractVersion": CONTRACT_VERSION,
            **resolver_request,
            "resolver": {
                key: bundle[key]
                for key in (
                    "resolverId", "resolverVersion", "resolverReceiptId",
                    "resolverReceiptVersion", "resolverReceiptSha256",
                )
            },
            "selectionPolicy": bundle["selectionPolicy"],
            "requiredCollectors": bundle["requiredCollectors"],
            "collectors": bundle["collectors"],
            "authorityRefs": bundle["authorityRefs"],
            "sourceFreeRefs": bundle["sourceFreeRefs"],
            "authoritySelection": initial_selection,
            "completenessClaim": {
                "scope": "trusted_resolver_frozen_selection_only",
                "wholeDatabaseComplete": False,
                "resolverCapabilityRequired": True,
            },
            "readyForProvider": not blocked and purpose_ok,
        }
    )
    return {
        "manifest": manifest,
        "manifestSha256": projection_input_manifest_fingerprint(manifest),
    }


def validate_workspace_answer_input_manifest_v3(receipt: Any) -> None:
    outer = _strict_object(
        receipt, fields={"manifest", "manifestSha256"}, label="manifest receipt"
    )
    manifest = _strict_object(
        outer["manifest"],
        fields={
            "contractVersion", "projectionType", "projectionId", "purpose", "scope",
            "capability", "audience", "cutoff", "prompt", "parent", "issuedAt",
            "expiresAt", "requestAttempt", "nonce", "resolver", "selectionPolicy",
            "requiredCollectors", "collectors", "authorityRefs", "sourceFreeRefs",
            "authoritySelection", "completenessClaim", "readyForProvider",
        },
        label="manifest",
    )
    if manifest["contractVersion"] != CONTRACT_VERSION or manifest["projectionType"] != "chat_message":
        raise ValueError("manifest contract is invalid")
    _required_text(manifest["projectionId"], label="projectionId")
    if manifest["purpose"] not in PURPOSES:
        raise ValueError("purpose is invalid")
    scope, audience = _normalize_scope_and_audience(manifest["scope"], manifest["audience"])
    if manifest["scope"] != scope or manifest["audience"] != audience:
        raise ValueError("scope or audience is not canonical")
    if manifest["capability"] != {"capabilityId": "workspace_answer", "capabilityVersion": "v3"}:
        raise ValueError("capability is invalid")
    cutoff = _strict_object(
        manifest["cutoff"],
        fields={"knowledgeCutoff", "lifecycleSnapshotVersion"},
        label="cutoff",
    )
    cutoff["knowledgeCutoff"] = _utc_timestamp(cutoff["knowledgeCutoff"], label="knowledgeCutoff")
    cutoff["lifecycleSnapshotVersion"] = _required_text(
        cutoff["lifecycleSnapshotVersion"], label="lifecycleSnapshotVersion"
    )
    prompt = _strict_object(
        manifest["prompt"],
        fields={"messageId", "messageVersion", "textSha256", "textLength", "textByteLength"},
        label="manifest prompt",
    )
    prompt["messageId"] = _required_text(prompt["messageId"], label="prompt.messageId")
    prompt["messageVersion"] = _required_text(prompt["messageVersion"], label="prompt.messageVersion")
    prompt["textSha256"] = _hex64(prompt["textSha256"], label="prompt.textSha256")
    prompt["textLength"] = _positive_int(prompt["textLength"], label="prompt.textLength")
    prompt["textByteLength"] = _positive_int(
        prompt["textByteLength"], label="prompt.textByteLength"
    )
    normalized_parent = _normalize_parent(manifest["parent"], prompt_meta=prompt)
    if manifest["cutoff"] != cutoff or manifest["prompt"] != prompt:
        raise ValueError("cutoff or prompt is not canonical")
    if manifest["parent"] != normalized_parent:
        raise ValueError("parent is not canonical")
    issued = _utc_timestamp(manifest["issuedAt"], label="issuedAt")
    expires = _utc_timestamp(manifest["expiresAt"], label="expiresAt")
    if _timestamp_value(expires) <= _timestamp_value(issued):
        raise ValueError("manifest time window is invalid")
    _positive_int(manifest["requestAttempt"], label="requestAttempt")
    if not isinstance(manifest["nonce"], str) or _NONCE.fullmatch(manifest["nonce"]) is None:
        raise ValueError("nonce is invalid")
    resolver = _strict_object(
        manifest["resolver"],
        fields={
            "resolverId", "resolverVersion", "resolverReceiptId",
            "resolverReceiptVersion", "resolverReceiptSha256",
        },
        label="resolver",
    )
    for key in ("resolverId", "resolverVersion", "resolverReceiptId", "resolverReceiptVersion"):
        _required_text(resolver[key], label=f"resolver.{key}")
    _hex64(resolver["resolverReceiptSha256"], label="resolver.resolverReceiptSha256")
    selection = _strict_object(
        manifest["selectionPolicy"],
        fields={"policyId", "policyVersion"},
        label="selectionPolicy",
    )
    _required_text(selection["policyId"], label="selectionPolicy.policyId")
    _required_text(selection["policyVersion"], label="selectionPolicy.policyVersion")
    # Structural replay uses a parser-only object; it cannot authorize a live
    # resolve, provider call, or publication.
    structural_capability = _bind_structural_validation_capability(
        resolver_id=resolver["resolverId"],
        resolver_version=resolver["resolverVersion"],
        registered_templates={
            f"{item['inputId']}@{item['inputVersion']}": {
                **{
                    key: item[key]
                    for key in ("textSha256", "textLength", "textByteLength")
                },
                "classification": "trusted_system_instruction",
                "provenance": "composition_root_static",
            }
            for item in manifest["sourceFreeRefs"]
            if isinstance(item, Mapping) and item.get("inputType") == "fixed_system_template"
        },
    )
    bundle = _normalize_resolver_bundle(
        {
            "resolverId": resolver["resolverId"],
            "resolverVersion": resolver["resolverVersion"],
            "resolverReceiptId": resolver["resolverReceiptId"],
            "resolverReceiptVersion": resolver["resolverReceiptVersion"],
            "resolverReceiptSha256": resolver["resolverReceiptSha256"],
            "selectionPolicy": manifest["selectionPolicy"],
            "requiredCollectors": manifest["requiredCollectors"],
            "collectors": manifest["collectors"],
            "authorityRefs": manifest["authorityRefs"],
            "sourceFreeRefs": manifest["sourceFreeRefs"],
        },
        capability=structural_capability,
        scope=scope,
        cutoff=cutoff,
        prompt=prompt,
    )
    for key in (
        "selectionPolicy",
        "requiredCollectors",
        "collectors",
        "authorityRefs",
        "sourceFreeRefs",
    ):
        if manifest[key] != bundle[key]:
            raise ValueError(f"{key} is not canonical")
    authority_selection = _strict_object(
        manifest["authoritySelection"],
        fields={
            "selectionId", "selectionSequence", "phase", "selectedAt",
            "requestBindingSha256", "authoritySelectionSha256",
            "resolverReceiptSha256",
        },
        label="authoritySelection",
    )
    _required_text(authority_selection["selectionId"], label="selectionId")
    _positive_int(authority_selection["selectionSequence"], label="selectionSequence")
    if authority_selection["phase"] != "initial":
        raise ValueError("initial authority selection phase is invalid")
    _utc_timestamp(authority_selection["selectedAt"], label="selection.selectedAt")
    expected_request_binding = projection_input_manifest_fingerprint(
        _resolver_request_from_manifest(manifest)
    )
    expected_authority_binding = projection_input_manifest_fingerprint(
        _authority_selection_payload(bundle)
    )
    if (
        _hex64(
            authority_selection["requestBindingSha256"],
            label="selection.requestBindingSha256",
        )
        != expected_request_binding
        or _hex64(
            authority_selection["authoritySelectionSha256"],
            label="selection.authoritySelectionSha256",
        )
        != expected_authority_binding
        or _hex64(
            authority_selection["resolverReceiptSha256"],
            label="selection.resolverReceiptSha256",
        )
        != resolver["resolverReceiptSha256"]
    ):
        raise ValueError("authority selection receipt does not bind the manifest")
    claim = _strict_object(
        manifest["completenessClaim"],
        fields={"scope", "wholeDatabaseComplete", "resolverCapabilityRequired"},
        label="completenessClaim",
    )
    if claim != {
        "scope": "trusted_resolver_frozen_selection_only",
        "wholeDatabaseComplete": False,
        "resolverCapabilityRequired": True,
    }:
        raise ValueError("completeness claim is invalid")
    expected_ready = not any(
        item["status"] == "blocked" for item in bundle["collectors"]
    ) and _purpose_satisfied(manifest["purpose"], bundle["authorityRefs"])
    if type(manifest["readyForProvider"]) is not bool or manifest["readyForProvider"] != expected_ready:
        raise ValueError("readyForProvider is invalid")
    _hex64(outer["manifestSha256"], label="manifestSha256")
    if outer["manifestSha256"] != projection_input_manifest_fingerprint(manifest):
        raise ValueError("manifest fingerprint changed")


def _recheck(
    *,
    receipt: Mapping[str, Any],
    resolver_capability: TrustedResolverCapability,
    phase: str,
    now_utc: str,
) -> dict[str, Any]:
    trusted = _require_capability(resolver_capability)
    validate_workspace_answer_input_manifest_v3(receipt)
    manifest = receipt["manifest"]
    if (
        manifest["resolver"]["resolverId"] != trusted.resolver_id
        or manifest["resolver"]["resolverVersion"] != trusted.resolver_version
    ):
        raise ValueError("resolver capability does not match sealed manifest")
    now = _utc_timestamp(now_utc, label="recheck.now")
    if not (_timestamp_value(manifest["issuedAt"]) <= _timestamp_value(now) < _timestamp_value(manifest["expiresAt"])):
        raise ValueError("manifest is not active at recheck time")
    if phase not in {"pre_call", "pre_publication"}:
        raise ValueError("resolver recheck phase is invalid")
    selection = manifest["authoritySelection"]
    runtime = _runtime_for(trusted)
    with runtime.lock:
        record = runtime.selections.get(selection["selectionId"])
        if record is None:
            raise ValueError("live authority selection receipt is unknown or replayed")
        resolver_request = _resolver_request_from_manifest(manifest)
        request_binding = projection_input_manifest_fingerprint(resolver_request)
        if (
            request_binding != record["requestBindingSha256"]
            or request_binding != selection["requestBindingSha256"]
            or selection["selectionSequence"] != record["initialSequence"]
            or selection["authoritySelectionSha256"]
            != record["authoritySelectionSha256"]
            or selection["resolverReceiptSha256"] != record["resolverReceiptSha256"]
        ):
            raise ValueError(
                "live authority selection receipt rejected scope, parent, attempt, nonce, or request replay"
            )
        if phase == "pre_call":
            if record["preCallConsumed"]:
                raise ValueError(
                    "provider request attempt and nonce were already consumed; retry requires a new attempt"
                )
            # Reserve before invoking any caller-independent live resolver work.
            # Failure is fail-closed: this attempt remains spent and a retry must
            # mint a new requestAttempt plus nonce.
            record["preCallConsumed"] = True

        # Fresh authority comes only from a new resolve.  We deliberately do not
        # pass the previous manifest or selection to a caller-provided recheck
        # callback, so an echo cannot authorize a model call or publication.
        raw_live_bundle = _resolve_with_capability(
            trusted, _canonical_value(resolver_request)
        )
        live_bundle = _normalize_resolver_bundle(
            raw_live_bundle,
            capability=trusted,
            scope=manifest["scope"],
            cutoff=manifest["cutoff"],
            prompt=manifest["prompt"],
        )
        live_authority_binding = projection_input_manifest_fingerprint(
            _authority_selection_payload(live_bundle)
        )
        if live_authority_binding != record["authoritySelectionSha256"]:
            raise ValueError("fresh live authority snapshot changed or was revoked")
        for key in _AUTHORITY_SELECTION_FIELDS:
            expected = (
                manifest["resolver"].get(key)
                if key in {
                    "resolverId", "resolverVersion", "resolverReceiptId",
                    "resolverReceiptVersion", "resolverReceiptSha256",
                }
                else manifest[key]
            )
            if live_bundle[key] != expected:
                raise ValueError("fresh live authority snapshot does not match manifest")

        runtime.sequence += 1
        sequence = runtime.sequence
        if sequence <= record["lastSequence"]:
            raise ValueError("freshness selection sequence did not advance")
        record["lastSequence"] = sequence
    return {
        "resolverId": trusted.resolver_id,
        "resolverVersion": trusted.resolver_version,
        "phase": phase,
        "status": "active",
        "checkedAt": now,
        "selectionId": selection["selectionId"],
        "selectionSequence": sequence,
        "requestBindingSha256": request_binding,
        "authoritySelectionSha256": live_authority_binding,
        "resolverReceiptSha256": live_bundle["resolverReceiptSha256"],
    }


def bind_workspace_answer_provider_call_v3(
    *,
    receipt: Mapping[str, Any],
    provider_id: str,
    model_id: str,
    exact_request_bytes: bytes,
    request_attempt: int,
    resolver_capability: TrustedResolverCapability,
    now_utc: str,
) -> TrustedProviderCallBinding:
    """Bind the exact serialized provider request after a pre-call recheck."""

    recheck = _recheck(
        receipt=receipt,
        resolver_capability=resolver_capability,
        phase="pre_call",
        now_utc=now_utc,
    )
    if not receipt["manifest"]["readyForProvider"]:
        raise ValueError("manifest is not ready for provider")
    if type(exact_request_bytes) is not bytes or not exact_request_bytes:
        raise ValueError("exact provider request bytes are required")
    attempt = _positive_int(request_attempt, label="requestAttempt")
    if attempt != receipt["manifest"]["requestAttempt"]:
        raise ValueError("provider request attempt mismatch")
    body = {
        "contractVersion": PROVIDER_CALL_BINDING_VERSION,
        "manifestSha256": receipt["manifestSha256"],
        "providerId": _required_text(provider_id, label="providerId"),
        "modelId": _required_text(model_id, label="modelId"),
        "exactRequestSha256": hashlib.sha256(exact_request_bytes).hexdigest(),
        "exactRequestByteLength": len(exact_request_bytes),
        "requestAttempt": attempt,
        "nonce": receipt["manifest"]["nonce"],
        "selectionId": recheck["selectionId"],
        "selectionSequence": recheck["selectionSequence"],
        "requestBindingSha256": recheck["requestBindingSha256"],
        "authoritySelectionSha256": recheck["authoritySelectionSha256"],
        "checkedAt": recheck["checkedAt"],
        "resolverRecheckSha256": projection_input_manifest_fingerprint(recheck),
    }
    public_receipt = {
        **body,
        "bindingSha256": projection_input_manifest_fingerprint(body),
    }
    return TrustedProviderCallBinding(
        receipt=public_receipt,
        manifest_sha256=receipt["manifestSha256"],
        selection_id=recheck["selectionId"],
        selection_sequence=recheck["selectionSequence"],
        request_binding_sha256=recheck["requestBindingSha256"],
        authority_selection_sha256=recheck["authoritySelectionSha256"],
        request_attempt=attempt,
        nonce=receipt["manifest"]["nonce"],
        provider_id=body["providerId"],
        model_id=body["modelId"],
        exact_request_sha256=body["exactRequestSha256"],
        exact_request_byte_length=body["exactRequestByteLength"],
        resolver_identity=_runtime_for(resolver_capability).identity,
        _seal=_PROVIDER_CALL_SEAL,
    )


def validate_workspace_answer_provider_call_binding_v3(
    *, binding: Any, receipt: Mapping[str, Any]
) -> dict[str, Any]:
    validate_workspace_answer_input_manifest_v3(receipt)
    trusted_binding = _require_provider_call_binding(binding)
    supplied = _strict_object(
        trusted_binding._audit_receipt,
        fields={
            "contractVersion", "manifestSha256", "providerId", "modelId",
            "exactRequestSha256", "exactRequestByteLength", "requestAttempt", "nonce",
            "selectionId", "selectionSequence", "requestBindingSha256",
            "authoritySelectionSha256", "checkedAt", "resolverRecheckSha256",
            "bindingSha256",
        },
        label="provider call binding",
    )
    if supplied["contractVersion"] != PROVIDER_CALL_BINDING_VERSION:
        raise ValueError("provider call binding version is invalid")
    if supplied["manifestSha256"] != receipt["manifestSha256"] or supplied["nonce"] != receipt["manifest"]["nonce"]:
        raise ValueError("provider call binding manifest mismatch")
    _required_text(supplied["providerId"], label="providerId")
    _required_text(supplied["modelId"], label="modelId")
    _hex64(supplied["exactRequestSha256"], label="exactRequestSha256")
    _positive_int(supplied["exactRequestByteLength"], label="exactRequestByteLength")
    if supplied["requestAttempt"] != receipt["manifest"]["requestAttempt"]:
        raise ValueError("provider request attempt mismatch")
    selection = receipt["manifest"]["authoritySelection"]
    if (
        supplied["selectionId"] != selection["selectionId"]
        or supplied["requestBindingSha256"] != selection["requestBindingSha256"]
        or supplied["authoritySelectionSha256"]
        != selection["authoritySelectionSha256"]
    ):
        raise ValueError("provider binding live authority selection mismatch")
    _positive_int(supplied["selectionSequence"], label="selectionSequence")
    _hex64(supplied["requestBindingSha256"], label="requestBindingSha256")
    _hex64(
        supplied["authoritySelectionSha256"], label="authoritySelectionSha256"
    )
    _utc_timestamp(supplied["checkedAt"], label="provider.checkedAt")
    _hex64(supplied["resolverRecheckSha256"], label="resolverRecheckSha256")
    body = {key: supplied[key] for key in supplied if key != "bindingSha256"}
    if _hex64(supplied["bindingSha256"], label="bindingSha256") != projection_input_manifest_fingerprint(body):
        raise ValueError("provider call binding changed")
    if (
        trusted_binding._manifest_sha256 != receipt["manifestSha256"]
        or trusted_binding._selection_id != supplied["selectionId"]
        or trusted_binding._selection_sequence != supplied["selectionSequence"]
        or trusted_binding._request_binding_sha256
        != supplied["requestBindingSha256"]
        or trusted_binding._authority_selection_sha256
        != supplied["authoritySelectionSha256"]
        or trusted_binding._request_attempt != supplied["requestAttempt"]
        or trusted_binding._nonce != supplied["nonce"]
        or trusted_binding._provider_id != supplied["providerId"]
        or trusted_binding._model_id != supplied["modelId"]
        or trusted_binding._exact_request_sha256 != supplied["exactRequestSha256"]
        or trusted_binding._exact_request_byte_length
        != supplied["exactRequestByteLength"]
    ):
        raise ValueError("provider call binding immutable live state mismatch")
    return supplied


def bind_workspace_answer_publication_v3(
    *,
    receipt: Mapping[str, Any],
    provider_call_binding: TrustedProviderCallBinding,
    answer: str,
    citations: Sequence[Mapping[str, Any]],
    resolver_capability: TrustedResolverCapability,
    now_utc: str,
) -> dict[str, Any]:
    """Bind publication only after provider-call proof and authority recheck."""

    provider_call_receipt = validate_workspace_answer_provider_call_binding_v3(
        binding=provider_call_binding, receipt=receipt
    )
    trusted_resolver = _require_capability(resolver_capability)
    if (
        provider_call_binding._resolver_identity
        is not _runtime_for(trusted_resolver).identity
    ):
        raise ValueError("provider binding resolver live authority mismatch")
    recheck = _recheck(
        receipt=receipt,
        resolver_capability=resolver_capability,
        phase="pre_publication",
        now_utc=now_utc,
    )
    answer_binding = _text_binding(answer, label="answer")
    if not isinstance(citations, Sequence) or isinstance(citations, (str, bytes, bytearray)):
        raise ValueError("citations are invalid")
    authority_by_fragment = {
        item["fragmentId"]: item for item in receipt["manifest"]["authorityRefs"]
    }
    normalized_citations: list[dict[str, Any]] = []
    for raw in citations:
        citation = _strict_object(
            raw,
            fields={
                "citationId", "fragmentId", "authorityType", "authorityId",
                "authorityVersion",
            },
            label="citation",
        )
        citation["citationId"] = _required_text(citation["citationId"], label="citationId")
        fragment = authority_by_fragment.get(citation["fragmentId"])
        if fragment is None or any(
            citation[key] != fragment[key]
            for key in ("authorityType", "authorityId", "authorityVersion")
        ):
            raise ValueError("citation does not match a sealed authority ref")
        normalized_citations.append(citation)
    citation_ids = [item["citationId"] for item in normalized_citations]
    if citation_ids != sorted(citation_ids) or len(citation_ids) != len(set(citation_ids)):
        raise ValueError("citations must be uniquely sorted")
    if receipt["manifest"]["purpose"] == "source_free_answer":
        if normalized_citations:
            raise ValueError("source-free publication cannot carry authority citations")
    elif not normalized_citations:
        raise ValueError("grounded publication requires at least one citation")
    body = {
        "contractVersion": PUBLICATION_BINDING_VERSION,
        "manifestSha256": receipt["manifestSha256"],
        "providerCallBindingSha256": provider_call_receipt["bindingSha256"],
        **{
            "answerSha256": answer_binding["textSha256"],
            "answerLength": answer_binding["textLength"],
            "answerByteLength": answer_binding["textByteLength"],
        },
        "citationsSha256": projection_input_manifest_fingerprint(normalized_citations),
        "citationCount": len(normalized_citations),
        "checkedAt": recheck["checkedAt"],
        "resolverRecheckSha256": projection_input_manifest_fingerprint(recheck),
    }
    return {**body, "bindingSha256": projection_input_manifest_fingerprint(body)}
