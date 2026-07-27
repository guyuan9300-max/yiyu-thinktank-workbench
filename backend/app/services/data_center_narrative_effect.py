"""Durable narrative publication material built on generic effect receipts.

The model output and the exact cloud ingest request are frozen locally before
the first cross-cloud write.  A restarted worker can therefore reconcile the
stable cloud operation id and, only when it is absent, replay the byte-for-byte
equivalent JSON value without invoking the model again.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import asdict
from typing import Any, Mapping

from app.services import data_center_broadcast_jobs as jobs
from app.services import data_center_effect_receipts as effects
from app.services.source_lifecycle import load_authorized_active_source_versions


CONTRACT_VERSION = "yiyu.durable-narrative-effect.v1"
EFFECT_STAGE = "narrative.cloud_publication.v1"
AUTHORITY_SIGNATURE_HEADER = "X-Yiyu-Durable-Job-Authority"

_CLOUD_DIMENSION_FIELDS = (
    "narrative",
    "confidence",
    "confidenceReason",
    "references",
    "dataLayerGap",
    "openClarifications",
    "retrievalMode",
    "fallbackUsed",
    "reindexRequired",
)


class DurableNarrativeEffectError(RuntimeError):
    """A frozen narrative effect is malformed, stale, or unauthorized."""


class _ConnectionView:
    def __init__(self, conn: Any):
        self._conn = conn

    def fetchone(self, query: str, params: tuple = ()) -> Any:
        return self._conn.execute(query, params).fetchone()

    def fetchall(self, query: str, params: tuple = ()) -> list[Any]:
        return self._conn.execute(query, params).fetchall()


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError) as exc:
        raise DurableNarrativeEffectError(
            "durable narrative material must be JSON serializable"
        ) from exc


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _content_from_ingest(ingest_payload: Mapping[str, Any]) -> dict[str, Any]:
    dimensions = ingest_payload.get("dimensions")
    if not isinstance(dimensions, Mapping):
        raise DurableNarrativeEffectError(
            "durable narrative ingest dimensions are invalid"
        )
    normalized_dimensions: list[dict[str, Any]] = []
    for dimension, raw_value in sorted(dimensions.items(), key=lambda item: str(item[0])):
        if not isinstance(raw_value, Mapping):
            raise DurableNarrativeEffectError(
                "durable narrative ingest dimension is invalid"
            )
        normalized_dimensions.append(
            {
                "dimension": str(dimension),
                **{
                    field: raw_value.get(field)
                    for field in _CLOUD_DIMENSION_FIELDS
                },
            }
        )
    return {
        "dimensions": normalized_dimensions,
        "overallConfidence": ingest_payload.get("overallConfidence"),
        "modelName": ingest_payload.get("modelName"),
        "generator": ingest_payload.get("generator"),
    }


def _content_from_cloud_record(
    record: Mapping[str, Any],
    *,
    expected_dimensions: list[dict[str, Any]],
) -> dict[str, Any]:
    dimensions = record.get("dimensions")
    if not isinstance(dimensions, list):
        raise DurableNarrativeEffectError(
            "durable narrative cloud receipt dimensions are invalid"
        )
    expected_by_name = {
        str(item["dimension"]): item for item in expected_dimensions
    }
    actual_by_name: dict[str, dict[str, Any]] = {}
    for item in dimensions:
        if not isinstance(item, Mapping):
            raise DurableNarrativeEffectError(
                "durable narrative cloud receipt dimension is invalid"
            )
        name = str(item.get("dimension") or "")
        if not name or name in actual_by_name or name not in expected_by_name:
            raise DurableNarrativeEffectError(
                "durable narrative cloud receipt dimensions conflict with frozen content"
            )
        actual_by_name[name] = {
            "dimension": name,
            **{
                field: item.get(field)
                for field in _CLOUD_DIMENSION_FIELDS
            },
        }
    if set(actual_by_name) != set(expected_by_name):
        raise DurableNarrativeEffectError(
            "durable narrative cloud receipt dimensions conflict with frozen content"
        )
    return {
        "dimensions": [actual_by_name[name] for name in sorted(actual_by_name)],
        "overallConfidence": record.get("overallConfidence"),
        "modelName": record.get("modelName"),
        "generator": record.get("generator"),
    }


def cloud_receipt_binding(
    *,
    client_id: str,
    operation_id: str,
    ingest_payload: Mapping[str, Any],
) -> dict[str, str]:
    """Return the explicit identity/hash receipt a cloud record must echo."""
    frozen_ingest = dict(ingest_payload)
    if str(frozen_ingest.get("operationId") or "") != str(operation_id):
        raise DurableNarrativeEffectError(
            "durable narrative ingest operation id drifted"
        )
    return {
        "clientId": str(client_id),
        "operationId": str(operation_id),
        "requestHash": _digest(frozen_ingest),
        "contentHash": _digest(_content_from_ingest(frozen_ingest)),
    }


def validate_cloud_receipt(
    *,
    record: Mapping[str, Any],
    client_id: str,
    operation_id: str,
    prepared: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate that a cloud GET/POST result is the exact frozen operation."""
    if not isinstance(record, Mapping):
        raise DurableNarrativeEffectError(
            "durable narrative cloud receipt is invalid"
        )
    try:
        revision = int(record.get("rev") or 0)
    except (TypeError, ValueError) as exc:
        raise DurableNarrativeEffectError(
            "durable narrative cloud receipt revision is invalid"
        ) from exc
    if revision <= 0:
        raise DurableNarrativeEffectError(
            "durable narrative cloud receipt revision is invalid"
        )
    ingest = prepared.get("ingestPayload")
    if not isinstance(ingest, Mapping):
        raise DurableNarrativeEffectError(
            "durable narrative prepared ingest payload is invalid"
        )
    expected_binding = cloud_receipt_binding(
        client_id=client_id,
        operation_id=operation_id,
        ingest_payload=ingest,
    )
    for field, expected in expected_binding.items():
        if str(record.get(field) or "") != expected:
            raise DurableNarrativeEffectError(
                f"durable narrative cloud receipt {field} conflicts with frozen operation"
            )
    expected_content = _content_from_ingest(ingest)
    actual_content = _content_from_cloud_record(
        record,
        expected_dimensions=expected_content["dimensions"],
    )
    if actual_content != expected_content:
        raise DurableNarrativeEffectError(
            "durable narrative cloud receipt content conflicts with frozen content"
        )
    return dict(record)


def authority_signature(
    secret: str,
    *,
    client_id: str,
    job_id: str,
    lease_owner: str,
    fencing_token: int,
    operation_id: str,
) -> str:
    message = "\x1f".join(
        (
            CONTRACT_VERSION,
            str(client_id),
            str(job_id),
            str(lease_owner),
            str(int(fencing_token)),
            str(operation_id),
        )
    )
    return hmac.new(
        str(secret or "").encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_authority_signature(
    secret: str,
    signature: str,
    **identity: Any,
) -> bool:
    supplied = str(signature or "").strip()
    expected = authority_signature(secret, **identity)
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def bind_claim(
    db: Any,
    *,
    client_id: str,
    operation_id: str,
    durable_context: Mapping[str, Any],
) -> tuple[jobs.LeaseClaim, jobs.RecoverableBroadcastJob]:
    job_id = str(durable_context.get("jobId") or "").strip()
    lease_owner = str(durable_context.get("leaseOwner") or "").strip()
    try:
        fencing_token = int(durable_context.get("fencingToken"))
    except (TypeError, ValueError) as exc:
        raise DurableNarrativeEffectError(
            "durable narrative fencing token is invalid"
        ) from exc
    if not job_id or not lease_owner or fencing_token <= 0:
        raise DurableNarrativeEffectError(
            "durable narrative job authority is incomplete"
        )
    if str(operation_id or "").strip() != job_id:
        raise DurableNarrativeEffectError(
            "durable narrative operation id must equal its job id"
        )
    claim = jobs.LeaseClaim(
        job_id=job_id,
        lease_owner=lease_owner,
        fencing_token=fencing_token,
        checkpoint={},
    )
    envelope = effects.assert_claim_authority(
        db,
        claim=claim,
        branch_type="narrative",
        client_id=client_id,
    )
    # Always retain the authoritative checkpoint read from the durable row.
    claim = jobs.LeaseClaim(
        job_id=claim.job_id,
        lease_owner=claim.lease_owner,
        fencing_token=claim.fencing_token,
        checkpoint=dict(envelope.checkpoint),
    )
    return claim, envelope


def request_hash(
    envelope: jobs.RecoverableBroadcastJob,
    *,
    operation_id: str,
) -> str:
    return _digest(
        {
            "contractVersion": CONTRACT_VERSION,
            "jobId": envelope.job_id,
            "operationId": str(operation_id),
            "scope": asdict(envelope.scope),
        }
    )


def _actor_scope(envelope: jobs.RecoverableBroadcastJob) -> dict[str, str]:
    return {
        "actor_id": f"system:durable-narrative:{envelope.job_id}",
        "organization_id": envelope.scope.organization_id,
        "sandbox_id": envelope.scope.sandbox_id,
        "client_id": envelope.scope.client_id,
    }


def load_current_source_versions(
    db: Any,
    *,
    envelope: jobs.RecoverableBroadcastJob,
    source_ids: Any,
) -> dict[str, int]:
    return load_authorized_active_source_versions(
        db,
        actor_scope=_actor_scope(envelope),
        source_ids=source_ids,
    )


def assert_source_versions_current(
    db: Any,
    *,
    envelope: jobs.RecoverableBroadcastJob,
    expected_versions: Mapping[str, Any],
) -> dict[str, int]:
    try:
        expected = {
            str(source_id): int(version)
            for source_id, version in dict(expected_versions).items()
            if str(source_id or "").strip()
        }
    except (TypeError, ValueError) as exc:
        raise DurableNarrativeEffectError(
            "durable narrative source version snapshot is invalid"
        ) from exc
    current = load_current_source_versions(
        db,
        envelope=envelope,
        source_ids=sorted(expected),
    )
    if current != expected:
        raise DurableNarrativeEffectError(
            "durable narrative source lifecycle versions changed"
        )
    return current


def prepare_effect(
    db: Any,
    *,
    claim: jobs.LeaseClaim,
    envelope: jobs.RecoverableBroadcastJob,
    operation_id: str,
    ingest_payload: Mapping[str, Any],
    local_record: Mapping[str, Any],
    source_versions: Mapping[str, int],
    input_manifest: str,
    methodology_fingerprint: str,
) -> effects.EffectReceipt:
    normalized_versions = {
        str(source_id): int(version)
        for source_id, version in sorted(dict(source_versions).items())
    }
    frozen_ingest = dict(ingest_payload)
    if str(frozen_ingest.get("operationId") or "") != str(operation_id):
        raise DurableNarrativeEffectError(
            "durable narrative ingest operation id drifted"
        )
    frozen_input_manifest = str(input_manifest or "").strip()
    frozen_methodology = str(methodology_fingerprint or "").strip()
    if not frozen_input_manifest or not frozen_methodology:
        raise DurableNarrativeEffectError(
            "durable narrative input manifest authority is incomplete"
        )
    prepared_payload = {
        "contractVersion": CONTRACT_VERSION,
        "operationId": str(operation_id),
        "modelResult": {
            "dimensions": frozen_ingest.get("dimensions"),
            "overallConfidence": frozen_ingest.get("overallConfidence"),
            "modelName": frozen_ingest.get("modelName"),
            "generator": frozen_ingest.get("generator"),
        },
        "ingestPayload": frozen_ingest,
        "localRecord": dict(local_record),
        "sourceLifecycleVersions": normalized_versions,
        "inputManifest": frozen_input_manifest,
        "methodologyFingerprint": frozen_methodology,
    }
    prepared_payload.update(
        {
            "ingestRequestHash": _digest(frozen_ingest),
            "contentHash": _digest(_content_from_ingest(frozen_ingest)),
        }
    )
    stable_request_hash = request_hash(envelope, operation_id=operation_id)
    input_fingerprint = _digest(
        {
            "inputVersion": envelope.scope.input_version,
            "sourceLifecycleVersions": normalized_versions,
            "inputManifest": frozen_input_manifest,
            "methodologyFingerprint": frozen_methodology,
        }
    )

    def _prepare(conn: Any) -> effects.EffectReceipt:
        view = _ConnectionView(conn)
        assert_source_versions_current(
            view,
            envelope=envelope,
            expected_versions=normalized_versions,
        )
        return effects.prepare_receipt_in_transaction(
            conn,
            claim=claim,
            stage=EFFECT_STAGE,
            branch_type="narrative",
            client_id=envelope.scope.client_id,
            sandbox_id=envelope.scope.sandbox_id,
            organization_id=envelope.scope.organization_id,
            request_hash=stable_request_hash,
            input_fingerprint=input_fingerprint,
            prepared_payload=prepared_payload,
        )

    return db.run_in_transaction(_prepare, mode="IMMEDIATE")


def validate_prepared_receipt(
    db: Any,
    *,
    receipt: effects.EffectReceipt,
    envelope: jobs.RecoverableBroadcastJob,
    operation_id: str,
    revalidate_sources: bool = True,
) -> dict[str, Any]:
    expected_request_hash = request_hash(envelope, operation_id=operation_id)
    if (
        receipt.stage != EFFECT_STAGE
        or receipt.branch_type != "narrative"
        or receipt.client_id != envelope.scope.client_id
        or receipt.sandbox_id != envelope.scope.sandbox_id
        or receipt.organization_id != envelope.scope.organization_id
        or receipt.request_hash != expected_request_hash
    ):
        raise DurableNarrativeEffectError(
            "durable narrative receipt identity conflicts with its job"
        )
    prepared = receipt.prepared_payload
    if not isinstance(prepared, dict):
        raise DurableNarrativeEffectError(
            "durable narrative prepared payload is invalid"
        )
    ingest = prepared.get("ingestPayload")
    source_versions = prepared.get("sourceLifecycleVersions")
    if (
        prepared.get("contractVersion") != CONTRACT_VERSION
        or str(prepared.get("operationId") or "") != str(operation_id)
        or not isinstance(ingest, dict)
        or str(ingest.get("operationId") or "") != str(operation_id)
        or not isinstance(prepared.get("localRecord"), dict)
        or not isinstance(source_versions, dict)
        or not str(prepared.get("inputManifest") or "").strip()
        or not str(prepared.get("methodologyFingerprint") or "").strip()
    ):
        raise DurableNarrativeEffectError(
            "durable narrative prepared payload is incomplete"
        )
    expected_binding = cloud_receipt_binding(
        client_id=envelope.scope.client_id,
        operation_id=operation_id,
        ingest_payload=ingest,
    )
    if (
        prepared.get("ingestRequestHash") != expected_binding["requestHash"]
        or prepared.get("contentHash") != expected_binding["contentHash"]
    ):
        raise DurableNarrativeEffectError(
            "durable narrative prepared hashes conflict with frozen content"
        )
    try:
        normalized_versions = {
            str(source_id): int(version)
            for source_id, version in dict(source_versions).items()
            if str(source_id or "").strip()
        }
    except (TypeError, ValueError) as exc:
        raise DurableNarrativeEffectError(
            "durable narrative source version snapshot is invalid"
        ) from exc
    if revalidate_sources:
        normalized_versions = assert_source_versions_current(
            db,
            envelope=envelope,
            expected_versions=normalized_versions,
        )
    expected_fingerprint = _digest(
        {
            "inputVersion": envelope.scope.input_version,
            "sourceLifecycleVersions": normalized_versions,
            "inputManifest": prepared["inputManifest"],
            "methodologyFingerprint": prepared["methodologyFingerprint"],
        }
    )
    if receipt.input_fingerprint != expected_fingerprint:
        raise DurableNarrativeEffectError(
            "durable narrative input fingerprint conflicts with source snapshot"
        )
    return prepared


def mark_applied(
    db: Any,
    *,
    claim: jobs.LeaseClaim,
    envelope: jobs.RecoverableBroadcastJob,
    operation_id: str,
    result: Mapping[str, Any],
) -> effects.EffectReceipt:
    return effects.mark_applied(
        db,
        claim=claim,
        stage=EFFECT_STAGE,
        request_hash=request_hash(envelope, operation_id=operation_id),
        result=dict(result),
    )


__all__ = [
    "AUTHORITY_SIGNATURE_HEADER",
    "CONTRACT_VERSION",
    "DurableNarrativeEffectError",
    "EFFECT_STAGE",
    "assert_source_versions_current",
    "authority_signature",
    "bind_claim",
    "cloud_receipt_binding",
    "load_current_source_versions",
    "mark_applied",
    "prepare_effect",
    "request_hash",
    "validate_prepared_receipt",
    "validate_cloud_receipt",
    "verify_authority_signature",
]
