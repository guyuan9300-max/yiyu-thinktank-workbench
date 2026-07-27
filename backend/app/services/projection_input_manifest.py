"""Generic immutable input contract for derived projections.

The manifest is deliberately data-only: it records the exact audience,
selection policy, normalized model inputs, and authority dependencies used by
one projection.  It creates no new authority table.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, is_dataclass
from typing import Any, Mapping


CONTRACT_VERSION = "yiyu.projection-input-manifest.v1"


def _canonical_value(value: Any) -> Any:
    if is_dataclass(value):
        return _canonical_value(asdict(value))
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("projection manifest object keys must be strings")
        return {key: _canonical_value(value[key]) for key in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ValueError("projection manifest contains non-canonical JSON")


def build_projection_input_manifest(
    *,
    projection_type: str,
    projection_id: str,
    scope: Mapping[str, Any],
    audience_contract: Mapping[str, Any],
    selection_contract: Mapping[str, Any],
    normalized_input: Mapping[str, Any],
    dependencies: Mapping[str, Any],
) -> dict[str, Any]:
    normalized_scope = _canonical_value(scope)
    if not isinstance(normalized_scope, dict) or frozenset(normalized_scope) != {
        "clientId",
        "sandboxId",
        "organizationId",
    }:
        raise ValueError("projection manifest scope fields are invalid")
    if not normalized_scope["clientId"] or not normalized_scope["sandboxId"]:
        raise ValueError("projection manifest scope is incomplete")
    audience = _canonical_value(audience_contract)
    if not isinstance(audience, dict):
        raise ValueError("projection manifest audience is invalid")
    audience_kind = str(audience.get("kind") or "")
    if audience_kind == "organization_public" and not normalized_scope["organizationId"]:
        raise ValueError("organization-public manifest requires organization scope")
    if audience_kind == "local_single_user" and normalized_scope["organizationId"]:
        raise ValueError("local manifest must not carry organization scope")
    if audience_kind not in {"organization_public", "local_single_user"}:
        raise ValueError("projection manifest audience kind is invalid")
    manifest = {
        "contractVersion": CONTRACT_VERSION,
        "projectionType": str(projection_type or "").strip(),
        "projectionId": str(projection_id or "").strip(),
        "scope": normalized_scope,
        "audience": audience,
        "selection": dict(selection_contract),
        "normalizedInput": dict(normalized_input),
        "dependencies": dict(dependencies),
    }
    if not manifest["projectionType"] or not manifest["projectionId"]:
        raise ValueError("projection type and id are required")
    return _canonical_value(manifest)


def projection_input_manifest_fingerprint(manifest: Any) -> str:
    canonical = _canonical_value(manifest)
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def assert_projection_input_manifest_matches(
    *, expected: Any, current: Any
) -> None:
    if projection_input_manifest_fingerprint(expected) != projection_input_manifest_fingerprint(
        current
    ):
        raise ValueError("projection input manifest changed")
