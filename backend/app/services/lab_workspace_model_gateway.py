"""Verified run004 model-input and exact-request boundary.

The signed T1 experiment forbids external models.  Its three document-QA calls
therefore use an in-process deterministic provider, but they still cross the
same body-free input-manifest and exact-byte request-seal contracts.  This
module exists only at the verified lab composition root; normal application
runs continue to use the ordinary AI service unchanged.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from app.models import AiStructuredResponse
from app.services.active_queryable_authority import require_active_queryable_document
from app.services.data_center_access import DataCenterAccessContext
from app.services.projection_input_manifest import projection_input_manifest_fingerprint
from app.services.provider_request_seal import (
    OPENAI_HTTP_JSON_BOUNDARY,
    ProviderTransportResult,
    complete_nonstream_provider_attempt,
    create_exact_provider_executor,
    dispatch_exact_provider_request,
    seal_openai_chat_completions_request,
)
from app.services.workspace_answer_input_manifest_v3 import (
    TrustedResolverCapability,
    bind_verified_lab_runtime_resolver_capability,
    bind_workspace_answer_provider_call_v3,
    build_workspace_answer_input_manifest_v3,
    validate_workspace_answer_input_manifest_v3,
    validate_workspace_answer_provider_call_binding_v3,
)


CONTRACT_VERSION = "yiyu.run004-lab-model-boundary-receipt.v1"
PROVIDER_PROFILE_ID = "run004-local-deterministic"
MODEL_ID = "run004-deterministic-grounded-answer-v1"
ENDPOINT_CAPABILITY_VERSION = "in-process-openai-compatible-v1"
RUN004_MUTATION_OPPOSITION_PROMPT = (
    "RUN004_OPPOSITION_REVOKE_DURING_MODEL_BOUNDARY"
)
_MUTATION_BARRIER_TIMEOUT_SECONDS = 30.0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _text_binding(value: str) -> dict[str, Any]:
    encoded = value.encode("utf-8")
    return {
        "textSha256": hashlib.sha256(encoded).hexdigest(),
        "textLength": len(value),
        "textByteLength": len(encoded),
    }


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _write_immutable_json(path: Path, payload: Mapping[str, Any]) -> str:
    raw = _canonical_bytes(dict(payload)) + b"\n"
    path.parent.resolve(strict=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    try:
        offset = 0
        while offset < len(raw):
            written = os.write(descriptor, raw[offset:])
            if written <= 0:
                raise OSError("run004 mutation barrier write made no progress")
            offset += written
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    path.chmod(0o444)
    return hashlib.sha256(raw).hexdigest()


def _read_exact_immutable_json(path: Path) -> tuple[dict[str, Any], str]:
    metadata = path.lstat()
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_mode & 0o222
    ):
        raise ValueError("run004 mutation barrier file is not immutable")
    raw = path.read_bytes()
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("run004 mutation barrier payload is not an object")
    return payload, hashlib.sha256(raw).hexdigest()


def _await_run004_mutation_release(
    *,
    evidence_dir: str,
    runtime_run_id: str,
    projection_id: str,
    exact_request_sha256: str,
    answer_sha256: str,
) -> dict[str, Any]:
    """Freeze a real generated candidate until the opposition tool revokes it.

    This handshake exists only in the verified, external-model-disabled LAB
    gateway and only for one exact synthetic prompt.  The marker is emitted
    after deterministic generation, so the live test covers a genuinely late
    answer rather than a merely queued job.
    """

    root = Path(evidence_dir).resolve(strict=True)
    entered_path = root / f"run004-mutation-model-entered-{projection_id}.json"
    release_path = root / f"run004-mutation-model-release-{projection_id}.json"
    entered = {
        "schemaVersion": 1,
        "kind": "yiyu.run004-mutation-model-entered.v1",
        "runtimeRunId": runtime_run_id,
        "projectionId": projection_id,
        "exactRequestSha256": exact_request_sha256,
        "generatedAnswerSha256": answer_sha256,
    }
    entered_sha256 = _write_immutable_json(entered_path, entered)
    deadline = time.monotonic() + _MUTATION_BARRIER_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            release, release_sha256 = _read_exact_immutable_json(release_path)
        except FileNotFoundError:
            time.sleep(0.025)
            continue
        expected = {
            "schemaVersion": 1,
            "kind": "yiyu.run004-mutation-model-release.v1",
            "runtimeRunId": runtime_run_id,
            "projectionId": projection_id,
            "enteredMarkerSha256": entered_sha256,
        }
        if release != expected:
            raise ValueError("run004 mutation release does not match entered marker")
        return {
            "enteredPath": str(entered_path),
            "enteredSha256": entered_sha256,
            "releasePath": str(release_path),
            "releaseSha256": release_sha256,
        }
    raise TimeoutError("run004 mutation opposition did not release generated answer")


@dataclass(frozen=True)
class _InvocationRecord:
    projection_id: str
    client_id: str
    sandbox_id: str
    organization_id: str
    viewer_user_id: str
    role: str
    department_ids: tuple[str, ...]
    include_personal: bool
    user_message_id: str
    user_message_version: str
    prompt: str
    context: str
    document_ids: tuple[str, ...]


class LabWorkspaceModelGateway:
    """One verified composition-root gateway for all run004 QA calls."""

    def __init__(
        self,
        *,
        db: Any,
        ai_service: Any,
        lab_authority: Any,
        resolver_capability: TrustedResolverCapability,
    ) -> None:
        self._db = db
        self._ai = ai_service
        self._authority = lab_authority
        self._resolver_capability = resolver_capability
        self._records: dict[str, _InvocationRecord] = {}
        self._lock = threading.RLock()

    def _active_source(self, record: _InvocationRecord, document_id: str) -> dict[str, Any]:
        receipt = require_active_queryable_document(
            self._db,
            actor_scope=DataCenterAccessContext(
                sandbox_id=record.sandbox_id,
                organization_id=record.organization_id,
                viewer_user_id=record.viewer_user_id,
                role=record.role,
                department_ids=record.department_ids,
                include_personal=record.include_personal,
            ),
            client_id=record.client_id,
            document_id=document_id,
            require_semantic=False,
            require_files_published=True,
        )
        version_material = {
            "documentId": receipt.document_id,
            "v2DocumentId": receipt.v2_document_id,
            "knowledgeDocumentId": receipt.knowledge_document_id,
            "versionChainId": receipt.version_chain_id,
            "versionNumber": receipt.version_number,
            "sourceVersions": dict(receipt.source_versions),
            "activationAttemptId": receipt.activation_attempt_id,
            "activationGeneration": receipt.activation_generation,
            "materializationReceiptId": receipt.materialization_receipt_id,
        }
        return {
            "documentId": receipt.document_id,
            "knowledgeDocumentId": receipt.knowledge_document_id,
            "authorityVersion": projection_input_manifest_fingerprint(version_material),
        }

    def resolve(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        projection_id = str(request.get("projectionId") or "")
        with self._lock:
            record = self._records.get(projection_id)
        if record is None:
            raise ValueError("run004 model resolver has no registered projection")
        scope = request.get("scope")
        prompt = request.get("prompt")
        if scope != {
            "clientId": record.client_id,
            "sandboxId": record.sandbox_id,
            "organizationId": record.organization_id,
        }:
            raise ValueError("run004 model resolver scope changed")
        if not isinstance(prompt, Mapping) or prompt.get("messageId") != record.user_message_id:
            raise ValueError("run004 model resolver prompt identity changed")
        if prompt.get("textSha256") != _text_binding(record.prompt)["textSha256"]:
            raise ValueError("run004 model resolver prompt text changed")

        active_sources = [
            self._active_source(record, document_id)
            for document_id in record.document_ids
        ]
        source_refs = []
        for index, source in enumerate(active_sources):
            bound_text = record.context if index == 0 else f"document:{source['documentId']}"
            source_refs.append(
                {
                    "collectorId": "document_evidence",
                    "fragmentId": f"run004_context_{index}_{source['documentId']}",
                    "ordinal": index,
                    "groundingType": "source",
                    "authorityType": "knowledge_document",
                    "authorityId": source["knowledgeDocumentId"],
                    "authorityVersion": source["authorityVersion"],
                    **_text_binding(bound_text),
                    "lifecycleState": "active",
                    "queryabilityDecision": "allow",
                    "aclDecision": "allow",
                    "scope": {
                        "clientId": record.client_id,
                        "sandboxId": record.sandbox_id,
                        "organizationId": record.organization_id,
                    },
                    "knowledgeCutoff": request["cutoff"]["knowledgeCutoff"],
                }
            )
        prompt_ordinal = len(source_refs)
        prompt_ref = {
            "collectorId": "prompt_input",
            "fragmentId": f"run004_prompt_{record.user_message_id}",
            "ordinal": prompt_ordinal,
            "inputType": "original_user_message",
            "inputId": record.user_message_id,
            "inputVersion": record.user_message_version,
            **_text_binding(record.prompt),
        }
        resolver_material = {
            "projectionId": projection_id,
            "scope": scope,
            "sources": [
                {
                    "authorityId": item["authorityId"],
                    "authorityVersion": item["authorityVersion"],
                    "textSha256": item["textSha256"],
                }
                for item in source_refs
            ],
            "prompt": {
                "inputId": prompt_ref["inputId"],
                "inputVersion": prompt_ref["inputVersion"],
                "textSha256": prompt_ref["textSha256"],
            },
        }
        return {
            "resolverId": "trusted_context_resolver",
            "resolverVersion": "r3",
            "resolverReceiptId": f"run004_resolver_{projection_id}",
            "resolverReceiptVersion": "rr_run004_1",
            "resolverReceiptSha256": projection_input_manifest_fingerprint(resolver_material),
            "selectionPolicy": {
                "policyId": "workspace_answer_selection",
                "policyVersion": "sp_3",
            },
            "requiredCollectors": ["document_evidence", "prompt_input"],
            "collectors": [
                {
                    "collectorId": "document_evidence",
                    "status": "complete",
                    "selectionPolicyId": "workspace_answer_selection",
                    "selectionPolicyVersion": "sp_3",
                    "groundingMode": "source",
                    "blockedReason": None,
                },
                {
                    "collectorId": "prompt_input",
                    "status": "complete",
                    "selectionPolicyId": "workspace_answer_selection",
                    "selectionPolicyVersion": "sp_3",
                    "groundingMode": "source_free",
                    "blockedReason": None,
                },
            ],
            "authorityRefs": source_refs,
            "sourceFreeRefs": [prompt_ref],
        }

    def generate_grounded_answer(
        self,
        *,
        projection_id: str,
        run_id: str,
        client_id: str,
        sandbox_id: str,
        organization_id: str,
        viewer_user_id: str,
        role: str,
        department_ids: tuple[str, ...],
        include_personal: bool,
        user_message_id: str,
        user_message_version: str,
        prompt: str,
        system_instruction: str,
        context: str,
        document_ids: list[str],
        max_tokens: int,
    ) -> tuple[AiStructuredResponse, dict[str, Any]]:
        normalized_documents = tuple(
            dict.fromkeys(str(item or "").strip() for item in document_ids if str(item or "").strip())
        )
        if len(normalized_documents) != 1:
            raise ValueError(
                "run004 grounded answer requires exactly one active working document"
            )
        record = _InvocationRecord(
            projection_id=str(projection_id or "").strip(),
            client_id=str(client_id or "").strip(),
            sandbox_id=str(sandbox_id or "").strip(),
            organization_id=str(organization_id or "").strip(),
            viewer_user_id=str(viewer_user_id or "").strip(),
            role=str(role or "employee").strip() or "employee",
            department_ids=tuple(
                dict.fromkeys(
                    str(item or "").strip()
                    for item in department_ids
                    if str(item or "").strip()
                )
            ),
            include_personal=bool(include_personal),
            user_message_id=str(user_message_id or "").strip(),
            user_message_version=str(user_message_version or "").strip(),
            prompt=str(prompt or "").strip(),
            context=str(context or "").strip(),
            document_ids=normalized_documents,
        )
        if not all(
            (
                record.projection_id,
                record.client_id,
                record.sandbox_id,
                record.user_message_id,
                record.user_message_version,
                record.prompt,
                record.context,
            )
        ):
            raise ValueError("run004 grounded answer identity is incomplete")
        with self._lock:
            if record.projection_id in self._records:
                raise ValueError("run004 model projection was already consumed")
            self._records[record.projection_id] = record

        issued = _utc_now()
        manifest = build_workspace_answer_input_manifest_v3(
            projection_id=record.projection_id,
            purpose="source_grounded_answer",
            scope={
                "clientId": record.client_id,
                "sandboxId": record.sandbox_id,
                "organizationId": record.organization_id,
            },
            capability={"capabilityId": "workspace_answer", "capabilityVersion": "v3"},
            audience={
                "kind": "local_single_user",
                "audienceId": record.viewer_user_id or f"local:{record.sandbox_id}",
            },
            cutoff={
                "knowledgeCutoff": _utc_text(issued),
                "lifecycleSnapshotVersion": projection_input_manifest_fingerprint(
                    {"documents": list(record.document_ids)}
                ),
            },
            prompt={
                "messageId": record.user_message_id,
                "messageVersion": record.user_message_version,
                "text": record.prompt,
            },
            parent={
                "parentType": "original_user_message",
                "parentId": record.user_message_id,
                "parentVersion": record.user_message_version,
                "parentManifestSha256": None,
            },
            issued_at=_utc_text(issued),
            expires_at=_utc_text(issued + timedelta(minutes=5)),
            request_attempt=1,
            nonce=f"run004_{uuid4().hex}",
            resolver_capability=self._resolver_capability,
        )
        validate_workspace_answer_input_manifest_v3(manifest)

        user_content = f"问题：{record.prompt}\n\n已授权资料：\n{record.context}"
        sealed_request = seal_openai_chat_completions_request(
            run_id=str(run_id or self._authority.runtime_run_id),
            call_id=f"call_{record.projection_id}",
            stage="workspace_grounded_answer",
            provider_profile_id=PROVIDER_PROFILE_ID,
            endpoint_capability_version=ENDPOINT_CAPABILITY_VERSION,
            model=MODEL_ID,
            messages=[
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_content},
            ],
            parameters={
                "temperature": 0,
                "top_p": 1,
                "max_tokens": max(1, int(max_tokens)),
                "stream": False,
                "enable_thinking": False,
            },
            response_contract={
                "kind": "json_schema",
                "name": "yiyu_structured_response",
                "strict": True,
                "schema": self._ai._structured_schema(),  # noqa: SLF001
            },
            parent_hashes=[
                {
                    "parentType": "workspace_answer_input_manifest_v3",
                    "parentId": record.projection_id,
                    "ordinal": 0,
                    "sha256": manifest["manifestSha256"],
                }
            ],
        )
        provider_binding = bind_workspace_answer_provider_call_v3(
            receipt=manifest,
            provider_id=PROVIDER_PROFILE_ID,
            model_id=MODEL_ID,
            exact_request_bytes=sealed_request.wire_bytes,
            request_attempt=1,
            resolver_capability=self._resolver_capability,
            now_utc=_utc_text(_utc_now()),
        )
        validate_workspace_answer_provider_call_binding_v3(
            binding=provider_binding,
            receipt=manifest,
        )

        def local_sender(exact_bytes: bytes) -> ProviderTransportResult:
            payload = json.loads(exact_bytes.decode("utf-8"))
            if _canonical_bytes(payload) != exact_bytes:
                raise ValueError("run004 local provider received non-canonical request bytes")
            messages = payload.get("messages")
            if (
                not isinstance(messages, list)
                or len(messages) != 2
                or messages[0].get("content") != system_instruction
                or messages[1].get("content") != user_content
            ):
                raise ValueError("run004 local provider request changed after sealing")
            structured = self._ai._mock_generate(record.prompt, record.context)  # noqa: SLF001
            if record.prompt == RUN004_MUTATION_OPPOSITION_PROMPT:
                if self._authority.external_models_enabled:
                    raise ValueError("run004 mutation barrier forbids external models")
                _await_run004_mutation_release(
                    evidence_dir=self._authority.evidence_dir,
                    runtime_run_id=self._authority.runtime_run_id,
                    projection_id=record.projection_id,
                    exact_request_sha256=hashlib.sha256(exact_bytes).hexdigest(),
                    answer_sha256=hashlib.sha256(
                        _canonical_bytes(structured.model_dump(mode="json"))
                    ).hexdigest(),
                )
            response = {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                structured.model_dump(mode="json"),
                                ensure_ascii=False,
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                        },
                    }
                ]
            }
            return ProviderTransportResult(
                status_code=200,
                response_bytes=_canonical_bytes(response),
                completed=True,
            )

        executor = create_exact_provider_executor(
            sealed_request=sealed_request,
            sender=local_sender,
        )
        observation = dispatch_exact_provider_request(
            sealed_request=sealed_request,
            adapter_boundary=OPENAI_HTTP_JSON_BOUNDARY,
            executor=executor,
        )
        attempt = complete_nonstream_provider_attempt(
            sealed_request=sealed_request,
            attempt_no=1,
            observed_response=observation,
        )
        response_payload = json.loads(attempt.response_bytes.decode("utf-8"))
        answer_payload = json.loads(response_payload["choices"][0]["message"]["content"])
        structured_answer = AiStructuredResponse.model_validate(answer_payload)
        receipt = {
            "contractVersion": CONTRACT_VERSION,
            "runtimeRunId": self._authority.runtime_run_id,
            "projectionId": record.projection_id,
            "scope": {
                "clientId": record.client_id,
                "sandboxId": record.sandbox_id,
                "organizationId": record.organization_id,
            },
            "inputManifest": deepcopy(manifest),
            "providerCallBinding": provider_binding.audit_receipt(),
            "providerRequest": sealed_request.receipt(),
            "providerAttempt": attempt.receipt(),
            "transport": "IN_PROCESS_DETERMINISTIC_EXACT_BYTES",
            "externalModelsEnabled": False,
            "answerSha256": hashlib.sha256(
                _canonical_bytes(structured_answer.model_dump(mode="json"))
            ).hexdigest(),
        }
        return structured_answer, receipt


def create_verified_lab_workspace_model_gateway(
    *,
    db: Any,
    ai_service: Any,
    lab_authority: Any,
) -> LabWorkspaceModelGateway:
    holder: dict[str, LabWorkspaceModelGateway] = {}

    def resolve(request: Mapping[str, Any]) -> Mapping[str, Any]:
        gateway = holder.get("gateway")
        if gateway is None:
            raise ValueError("run004 model gateway is not initialized")
        return gateway.resolve(request)

    capability = bind_verified_lab_runtime_resolver_capability(
        lab_authority=lab_authority,
        resolve=resolve,
    )
    gateway = LabWorkspaceModelGateway(
        db=db,
        ai_service=ai_service,
        lab_authority=lab_authority,
        resolver_capability=capability,
    )
    holder["gateway"] = gateway
    return gateway
