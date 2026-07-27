"""Strict, path-free input receipt for workspace-answer model calls.

This module is deliberately pure: it performs no database access, file access,
network request, or publication write.  ``complete`` means only that a named
collector finished the frozen selection policy recorded in this receipt; it is
never a claim that the whole database was scanned or understood.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from app.services.projection_input_manifest import (
    _canonical_value,
    projection_input_manifest_fingerprint,
)


CONTRACT_VERSION = "PROJECTION-INPUT-MANIFEST-RECEIPT-v2"
PUBLICATION_BINDING_VERSION = "PROJECTION-PUBLICATION-BINDING-v2"
COLLECTOR_STATUSES = frozenset({"complete", "empty", "blocked"})
GROUNDING_TYPES = frozenset({"source", "entity", "source_free"})
GROUNDING_MODES = frozenset({"source", "entity", "mixed", "source_free"})
PURPOSES = frozenset(
    {
        "source_grounded_answer",
        "entity_grounded_answer",
        "mixed_grounded_answer",
        "source_free_answer",
    }
)


@dataclass(frozen=True, slots=True)
class ContextFragment:
    """One immutable, ordered model-input fragment with exact authority lineage."""

    collectorId: str
    fragmentId: str
    ordinal: int
    text: str
    textSha256: str
    textLength: int
    textByteLength: int
    groundingType: str
    dependencyType: str | None
    dependencyId: str | None
    dependencyVersion: str | None


def _strict_object(value: Any, *, fields: set[str], label: str) -> dict[str, Any]:
    canonical = _canonical_value(value)
    if not isinstance(canonical, dict) or set(canonical) != fields:
        raise ValueError(f"{label} fields are invalid")
    return canonical


def _required_text(value: Any, *, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    text = value.strip()
    if not text:
        raise ValueError(f"{label} is required")
    return text


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    canonical = _canonical_value(value)
    return json.dumps(
        canonical,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )


def _validate_frozen_contracts(
    *,
    scope: Any,
    capability: Any,
    audience: Any,
    cutoff: Any,
    prompt: Any,
    selection_policy: Any,
) -> tuple[dict[str, Any], ...]:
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

    normalized_capability = _strict_object(
        capability,
        fields={"capabilityId", "capabilityVersion"},
        label="capability",
    )
    normalized_capability["capabilityId"] = _required_text(
        normalized_capability["capabilityId"], label="capability.capabilityId"
    )
    normalized_capability["capabilityVersion"] = _required_text(
        normalized_capability["capabilityVersion"], label="capability.capabilityVersion"
    )

    normalized_audience = _strict_object(
        audience,
        fields={"kind", "audienceId"},
        label="audience",
    )
    if normalized_audience["kind"] not in {"local_single_user", "organization_public"}:
        raise ValueError("audience kind is invalid")
    normalized_audience["audienceId"] = _required_text(
        normalized_audience["audienceId"], label="audience.audienceId"
    )
    if normalized_audience["kind"] == "organization_public" and not str(
        normalized_scope["organizationId"] or ""
    ).strip():
        raise ValueError("organization audience requires organization scope")

    normalized_cutoff = _strict_object(
        cutoff,
        fields={"knowledgeCutoff", "lifecycleSnapshotVersion"},
        label="cutoff",
    )
    normalized_cutoff["knowledgeCutoff"] = _required_text(
        normalized_cutoff["knowledgeCutoff"], label="cutoff.knowledgeCutoff"
    )
    normalized_cutoff["lifecycleSnapshotVersion"] = _required_text(
        normalized_cutoff["lifecycleSnapshotVersion"],
        label="cutoff.lifecycleSnapshotVersion",
    )

    normalized_prompt = _strict_object(
        prompt,
        fields={"messageId", "messageVersion", "text"},
        label="prompt",
    )
    normalized_prompt["messageId"] = _required_text(
        normalized_prompt["messageId"], label="prompt.messageId"
    )
    normalized_prompt["messageVersion"] = _required_text(
        normalized_prompt["messageVersion"], label="prompt.messageVersion"
    )
    prompt_text = _required_text(normalized_prompt["text"], label="prompt.text")

    normalized_selection = _strict_object(
        selection_policy,
        fields={"policyId", "policyVersion"},
        label="selectionPolicy",
    )
    normalized_selection["policyId"] = _required_text(
        normalized_selection["policyId"], label="selectionPolicy.policyId"
    )
    normalized_selection["policyVersion"] = _required_text(
        normalized_selection["policyVersion"], label="selectionPolicy.policyVersion"
    )
    return (
        normalized_scope,
        normalized_capability,
        normalized_audience,
        normalized_cutoff,
        {
            "messageId": normalized_prompt["messageId"],
            "messageVersion": normalized_prompt["messageVersion"],
            "textSha256": _sha256_text(prompt_text),
            "textLength": len(prompt_text),
            "textByteLength": len(prompt_text.encode("utf-8")),
        },
        normalized_selection,
    )


def _normalize_collectors(
    collectors: Sequence[Mapping[str, Any]],
    *,
    required_collectors: Sequence[str],
    selection: Mapping[str, Any],
) -> list[dict[str, Any]]:
    required = [_required_text(value, label="required collector") for value in required_collectors]
    if required != sorted(required) or len(required) != len(set(required)):
        raise ValueError("required collectors must be unique and sorted")
    normalized: list[dict[str, Any]] = []
    for raw in collectors:
        collector = _strict_object(
            raw,
            fields={
                "collectorId",
                "status",
                "selectionPolicyId",
                "selectionPolicyVersion",
                "groundingMode",
                "blockedReason",
            },
            label="collector",
        )
        collector_id = _required_text(collector["collectorId"], label="collector.collectorId")
        if not isinstance(collector["status"], str) or collector["status"] not in COLLECTOR_STATUSES:
            raise ValueError("collector status is invalid")
        if not isinstance(collector["groundingMode"], str) or collector["groundingMode"] not in GROUNDING_MODES:
            raise ValueError("collector grounding mode is invalid")
        collector["selectionPolicyId"] = _required_text(
            collector["selectionPolicyId"], label="collector.selectionPolicyId"
        )
        collector["selectionPolicyVersion"] = _required_text(
            collector["selectionPolicyVersion"], label="collector.selectionPolicyVersion"
        )
        if (
            collector["selectionPolicyId"] != selection["policyId"]
            or collector["selectionPolicyVersion"] != selection["policyVersion"]
        ):
            raise ValueError("collector did not execute the frozen selection policy")
        if collector["blockedReason"] is not None and not isinstance(
            collector["blockedReason"], str
        ):
            raise ValueError("collector.blockedReason must be text or null")
        reason = str(collector["blockedReason"] or "").strip()
        if collector["status"] == "blocked" and not reason:
            raise ValueError("blocked collector requires a reason")
        if collector["status"] != "blocked" and reason:
            raise ValueError("non-blocked collector cannot carry a blocked reason")
        collector["collectorId"] = collector_id
        collector["blockedReason"] = reason or None
        normalized.append(collector)
    ids = [item["collectorId"] for item in normalized]
    if ids != sorted(ids) or ids != required:
        raise ValueError("collector set is missing, unknown, or unsorted")
    return normalized


def _normalize_fragments(
    fragments: Sequence[Mapping[str, Any]],
    *,
    collectors: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    collector_by_id = {str(item["collectorId"]): item for item in collectors}
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for expected_ordinal, raw in enumerate(fragments):
        fragment = _strict_object(
            raw,
            fields={
                "collectorId",
                "fragmentId",
                "ordinal",
                "text",
                "groundingType",
                "dependencyType",
                "dependencyId",
                "dependencyVersion",
            },
            label="context fragment",
        )
        if type(fragment["ordinal"]) is not int or fragment["ordinal"] != expected_ordinal:
            raise ValueError("context fragments must use contiguous canonical order")
        collector_id = _required_text(fragment["collectorId"], label="fragment.collectorId")
        collector = collector_by_id.get(collector_id)
        if collector is None:
            raise ValueError("fragment references an unknown collector")
        if collector["status"] != "complete":
            raise ValueError("only complete collectors may emit fragments")
        fragment_id = _required_text(fragment["fragmentId"], label="fragment.fragmentId")
        if fragment_id in seen_ids:
            raise ValueError("fragment ids must be unique")
        seen_ids.add(fragment_id)
        text = _required_text(fragment["text"], label="fragment.text")
        grounding_type = str(fragment["groundingType"] or "").strip()
        if grounding_type not in GROUNDING_TYPES:
            raise ValueError("fragment grounding type is invalid")
        mode = str(collector["groundingMode"])
        if grounding_type == "source_free":
            if mode != "source_free":
                raise ValueError("grounded collector cannot disguise a fragment as source-free")
            if any(fragment[key] not in (None, "") for key in (
                "dependencyType", "dependencyId", "dependencyVersion"
            )):
                raise ValueError("source-free fragment cannot carry an authority dependency")
            dependency_type = dependency_id = dependency_version = None
        else:
            if mode not in {grounding_type, "mixed"}:
                raise ValueError("fragment grounding does not match collector contract")
            dependency_type = _required_text(
                fragment["dependencyType"], label="fragment.dependencyType"
            )
            dependency_id = _required_text(
                fragment["dependencyId"], label="fragment.dependencyId"
            )
            dependency_version = _required_text(
                fragment["dependencyVersion"], label="fragment.dependencyVersion"
            )
        normalized.append(
            _canonical_value(
                ContextFragment(
                    collectorId=collector_id,
                    fragmentId=fragment_id,
                    ordinal=expected_ordinal,
                    text=text,
                    textSha256=_sha256_text(text),
                    textLength=len(text),
                    textByteLength=len(text.encode("utf-8")),
                    groundingType=grounding_type,
                    dependencyType=dependency_type,
                    dependencyId=dependency_id,
                    dependencyVersion=dependency_version,
                )
            )
        )
    counts = {collector_id: 0 for collector_id in collector_by_id}
    for fragment in normalized:
        counts[fragment["collectorId"]] += 1
    for collector in collectors:
        count = counts[str(collector["collectorId"])]
        if collector["status"] == "complete" and count == 0:
            raise ValueError("complete collector must emit at least one fragment")
        if collector["status"] in {"empty", "blocked"} and count:
            raise ValueError("empty or blocked collector cannot emit fragments")
    return normalized


def _purpose_satisfied(purpose: str, fragments: Sequence[Mapping[str, Any]]) -> bool:
    types = {str(item["groundingType"]) for item in fragments}
    if purpose == "source_grounded_answer":
        return bool(fragments) and types == {"source"}
    if purpose == "entity_grounded_answer":
        return bool(fragments) and types == {"entity"}
    if purpose == "mixed_grounded_answer":
        return "source" in types and "entity" in types and "source_free" not in types
    return purpose == "source_free_answer" and types.issubset({"source_free"})


def build_workspace_answer_input_manifest_v2(
    *,
    projection_type: str,
    projection_id: str,
    purpose: str,
    scope: Mapping[str, Any],
    capability: Mapping[str, Any],
    audience: Mapping[str, Any],
    cutoff: Mapping[str, Any],
    prompt: Mapping[str, Any],
    selection_policy: Mapping[str, Any],
    required_collectors: Sequence[str],
    collectors: Sequence[Mapping[str, Any]],
    fragments: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Build and seal one immutable provider-input manifest receipt."""

    projection = _required_text(projection_type, label="projectionType")
    projection_identifier = _required_text(projection_id, label="projectionId")
    normalized_purpose = _required_text(purpose, label="purpose")
    if normalized_purpose not in PURPOSES:
        raise ValueError("answer purpose is invalid")
    (
        normalized_scope,
        normalized_capability,
        normalized_audience,
        normalized_cutoff,
        normalized_prompt,
        normalized_selection,
    ) = _validate_frozen_contracts(
        scope=scope,
        capability=capability,
        audience=audience,
        cutoff=cutoff,
        prompt=prompt,
        selection_policy=selection_policy,
    )
    required = list(required_collectors)
    normalized_collectors = _normalize_collectors(
        collectors,
        required_collectors=required,
        selection=normalized_selection,
    )
    normalized_fragments = _normalize_fragments(
        fragments,
        collectors=normalized_collectors,
    )
    has_blocked_collector = any(
        collector["status"] == "blocked" for collector in normalized_collectors
    )
    purpose_satisfied = _purpose_satisfied(normalized_purpose, normalized_fragments)
    manifest = _canonical_value(
        {
            "contractVersion": CONTRACT_VERSION,
            "sealed": True,
            "projectionType": projection,
            "projectionId": projection_identifier,
            "purpose": normalized_purpose,
            "scope": normalized_scope,
            "capability": normalized_capability,
            "audience": normalized_audience,
            "cutoff": normalized_cutoff,
            "prompt": normalized_prompt,
            "selectionPolicy": normalized_selection,
            "requiredCollectors": required,
            "collectors": normalized_collectors,
            "fragments": normalized_fragments,
            "completenessClaim": {
                "scope": "frozen_selection_policy_only",
                "policyId": normalized_selection["policyId"],
                "policyVersion": normalized_selection["policyVersion"],
                "wholeDatabaseComplete": False,
            },
            "readyForProvider": not has_blocked_collector and purpose_satisfied,
        }
    )
    canonical_json = _canonical_json(manifest)
    return {
        "manifest": manifest,
        "canonicalJson": canonical_json,
        "manifestSha256": projection_input_manifest_fingerprint(manifest),
    }


def validate_workspace_answer_input_manifest_v2(receipt: Any) -> None:
    outer = _strict_object(
        receipt,
        fields={"manifest", "canonicalJson", "manifestSha256"},
        label="manifest receipt",
    )
    manifest = _strict_object(
        outer["manifest"],
        fields={
            "contractVersion", "sealed", "projectionType", "projectionId", "purpose",
            "scope", "capability", "audience", "cutoff", "prompt", "selectionPolicy",
            "requiredCollectors", "collectors", "fragments", "completenessClaim",
            "readyForProvider",
        },
        label="manifest",
    )
    if manifest["contractVersion"] != CONTRACT_VERSION or manifest["sealed"] is not True:
        raise ValueError("manifest version or seal is invalid")
    if outer["canonicalJson"] != _canonical_json(manifest):
        raise ValueError("manifest canonical JSON changed")
    if outer["manifestSha256"] != projection_input_manifest_fingerprint(manifest):
        raise ValueError("manifest fingerprint changed")

    # Rebuild from the normalized receipt to re-run every nested strict gate.
    prompt_meta = _strict_object(
        manifest["prompt"],
        fields={"messageId", "messageVersion", "textSha256", "textLength", "textByteLength"},
        label="manifest prompt",
    )
    if (
        type(prompt_meta["textLength"]) is not int
        or prompt_meta["textLength"] < 1
        or type(prompt_meta["textByteLength"]) is not int
        or prompt_meta["textByteLength"] < 1
        or not isinstance(prompt_meta["textSha256"], str)
        or len(prompt_meta["textSha256"]) != 64
    ):
        raise ValueError("manifest prompt binding is invalid")
    fragments = manifest["fragments"]
    if not isinstance(fragments, list):
        raise ValueError("manifest fragments are invalid")
    rebuilt_fragments: list[dict[str, Any]] = []
    for item in fragments:
        fragment = _strict_object(
            item,
            fields={
                "collectorId", "fragmentId", "ordinal", "text", "textSha256",
                "textLength", "textByteLength", "groundingType", "dependencyType",
                "dependencyId", "dependencyVersion",
            },
            label="sealed fragment",
        )
        text = str(fragment["text"])
        if (
            type(fragment["ordinal"]) is not int
            or type(fragment["textLength"]) is not int
            or type(fragment["textByteLength"]) is not int
            or not isinstance(fragment["textSha256"], str)
            or fragment["textSha256"] != _sha256_text(text)
            or fragment["textLength"] != len(text)
            or fragment["textByteLength"] != len(text.encode("utf-8"))
        ):
            raise ValueError("sealed fragment content binding changed")
        rebuilt_fragments.append(
            {key: fragment[key] for key in (
                "collectorId", "fragmentId", "ordinal", "text", "groundingType",
                "dependencyType", "dependencyId", "dependencyVersion",
            )}
        )
    rebuilt = build_workspace_answer_input_manifest_v2(
        projection_type=manifest["projectionType"],
        projection_id=manifest["projectionId"],
        purpose=manifest["purpose"],
        scope=manifest["scope"],
        capability=manifest["capability"],
        audience=manifest["audience"],
        cutoff=manifest["cutoff"],
        prompt={
            "messageId": prompt_meta["messageId"],
            "messageVersion": prompt_meta["messageVersion"],
            # The original text is intentionally absent from a sealed receipt;
            # length/hash are checked again when the provider request is bound.
            "text": "x",
        },
        selection_policy=manifest["selectionPolicy"],
        required_collectors=manifest["requiredCollectors"],
        collectors=manifest["collectors"],
        fragments=rebuilt_fragments,
    )
    rebuilt_manifest = rebuilt["manifest"]
    rebuilt_manifest["prompt"] = prompt_meta
    if _canonical_value(rebuilt_manifest) != manifest:
        raise ValueError("manifest nested contract is invalid")


def append_context_fragment_after_seal(
    receipt: Mapping[str, Any], fragment: Mapping[str, Any]
) -> None:
    """Explicitly reject mutation attempts against a sealed receipt."""
    del fragment
    validate_workspace_answer_input_manifest_v2(receipt)
    raise ValueError("sealed projection input manifest cannot accept fragments")


def assert_provider_request_matches_manifest_v2(
    *, receipt: Mapping[str, Any], provider_input: Mapping[str, Any]
) -> None:
    validate_workspace_answer_input_manifest_v2(receipt)
    manifest = receipt["manifest"]
    if manifest["readyForProvider"] is not True:
        raise ValueError("projection input manifest is not ready for provider")
    supplied = _strict_object(
        provider_input,
        fields={"manifestSha256", "prompt", "fragments"},
        label="provider input",
    )
    prompt = _strict_object(
        supplied["prompt"],
        fields={"messageId", "messageVersion", "text"},
        label="provider prompt",
    )
    prompt_text = _required_text(prompt["text"], label="provider prompt.text")
    expected_prompt = manifest["prompt"]
    if (
        supplied["manifestSha256"] != receipt["manifestSha256"]
        or prompt["messageId"] != expected_prompt["messageId"]
        or prompt["messageVersion"] != expected_prompt["messageVersion"]
        or _sha256_text(prompt_text) != expected_prompt["textSha256"]
        or len(prompt_text) != expected_prompt["textLength"]
        or len(prompt_text.encode("utf-8")) != expected_prompt["textByteLength"]
    ):
        raise ValueError("provider prompt does not match sealed manifest")
    supplied_fragments = supplied["fragments"]
    if not isinstance(supplied_fragments, list):
        raise ValueError("provider fragments are invalid")
    expected = [
        {
            "fragmentId": item["fragmentId"],
            "ordinal": item["ordinal"],
            "text": item["text"],
        }
        for item in manifest["fragments"]
    ]
    normalized_supplied = [
        _strict_object(
            item,
            fields={"fragmentId", "ordinal", "text"},
            label="provider fragment",
        )
        for item in supplied_fragments
    ]
    if any(type(item["ordinal"]) is not int for item in normalized_supplied):
        raise ValueError("provider fragment ordinal is invalid")
    if normalized_supplied != expected:
        raise ValueError("provider fragment input does not match sealed manifest")


def bind_workspace_answer_publication_v2(
    *, receipt: Mapping[str, Any], answer: str, citations: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    validate_workspace_answer_input_manifest_v2(receipt)
    if receipt["manifest"]["readyForProvider"] is not True:
        raise ValueError("blocked input manifest cannot bind a publication")
    answer_text = _required_text(answer, label="answer")
    normalized_citations: list[dict[str, Any]] = []
    fragment_by_id = {
        item["fragmentId"]: item for item in receipt["manifest"]["fragments"]
    }
    for raw in citations:
        citation = _strict_object(
            raw,
            fields={
                "citationId", "fragmentId", "dependencyType", "dependencyId",
                "dependencyVersion",
            },
            label="publication citation",
        )
        fragment = fragment_by_id.get(citation["fragmentId"])
        citation["citationId"] = _required_text(
            citation["citationId"], label="publication citation.citationId"
        )
        if fragment is None or any(
            citation[key] != fragment[key]
            for key in ("dependencyType", "dependencyId", "dependencyVersion")
        ):
            raise ValueError("publication citation does not match sealed fragment")
        normalized_citations.append(citation)
    citation_ids = [str(item["citationId"] or "") for item in normalized_citations]
    if citation_ids != sorted(citation_ids) or len(citation_ids) != len(set(citation_ids)):
        raise ValueError("publication citations must be uniquely sorted")
    body = {
        "contractVersion": PUBLICATION_BINDING_VERSION,
        "manifestSha256": receipt["manifestSha256"],
        "answerSha256": _sha256_text(answer_text),
        "answerLength": len(answer_text),
        "answerByteLength": len(answer_text.encode("utf-8")),
        "citationsSha256": projection_input_manifest_fingerprint(normalized_citations),
        "citationCount": len(normalized_citations),
    }
    return {
        **body,
        "bindingSha256": projection_input_manifest_fingerprint(body),
    }


def assert_workspace_answer_publication_binding_v2(
    *,
    binding: Mapping[str, Any],
    receipt: Mapping[str, Any],
    answer: str,
    citations: Sequence[Mapping[str, Any]],
) -> None:
    supplied = _strict_object(
        binding,
        fields={
            "contractVersion", "manifestSha256", "answerSha256", "answerLength",
            "answerByteLength", "citationsSha256", "citationCount", "bindingSha256",
        },
        label="publication binding",
    )
    expected = bind_workspace_answer_publication_v2(
        receipt=receipt,
        answer=answer,
        citations=citations,
    )
    if supplied != expected:
        raise ValueError("publication binding changed")
