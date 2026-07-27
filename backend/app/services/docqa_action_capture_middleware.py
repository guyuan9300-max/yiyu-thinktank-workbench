"""ASGI capture boundary for the lab-only document QA action ledger."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from threading import RLock
from typing import Awaitable, Callable

from app.services.docqa_action_authority_ledger import (
    ActionExchange,
    DocQaActionAuthorityLedger,
    RUN004_STAGE_SEQUENCE,
)
from app.services.docqa_stage_observation_permit import (
    DocQaStageObservationPermitAuthority,
    DocQaStageObservationPermitError,
)
from app.services.working_document_authority import (
    canonical_lifecycle_versions_sha256,
)


UI_ACTION_HEADER = b"x-yiyu-lab-ui-action-id"
STAGE_HEADER = b"x-yiyu-lab-stage-id"
IDEMPOTENCY_HEADER = b"idempotency-key"
API_REQUEST_ID_HEADER = b"x-yiyu-lab-api-request-id"
OBSERVATION_PERMIT_HEADER = b"x-yiyu-lab-observation-permit"
LAB_IMPORT_ACTION_CONTEXT_STATE_KEY = "yiyu_docqa_lab_import_action_context"
_UI_ACTION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{5,191}$")
_CLIENT_PATH = re.compile(r"^/api/v1/clients/([^/]+)(?:/|$)")
_OPAQUE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_AUTHORITY_REF_RESPONSE_CAPTURE_LIMIT = 256 * 1024
_TOTAL_RESPONSE_BUFFER_LIMIT = 4 * 1024 * 1024


@dataclass(frozen=True)
class LabActionScope:
    runtime_run_id: str
    chain_id: str
    sandbox_id: str
    organization_id: str
    client_id: str
    actor_id: str


@dataclass(frozen=True)
class LabImportActionRequestContext:
    """Opaque server-owned proof that one import action reached the route."""

    runtime_run_id: str
    chain_id: str
    stage_id: str
    stage_ordinal: int
    observation_request_id: str
    client_id: str
    _seal: object


class DocQaLabImportActionAuthority:
    """Claim and consume each trusted LAB import action exactly once.

    The browser cannot create this context.  It is minted only after the
    server-owned observation permit has passed the middleware authority and is
    then consumed by the import route before any staging or business mutation.
    """

    _IMPORT_STAGES = frozenset(
        {
            "DOCQA-LC-S02-IMPORT-V1",
            "DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2",
        }
    )

    def __init__(self, trusted_scope: LabActionScope) -> None:
        self._trusted_scope = trusted_scope
        self._seal = object()
        self._claimed_request_ids: set[str] = set()
        self._consumed_request_ids: set[str] = set()
        self._lock = RLock()

    def claim(
        self,
        binding,
    ) -> LabImportActionRequestContext:
        stage_id = str(getattr(binding, "stage_id", "") or "")
        request_id = str(
            getattr(binding, "observation_request_id", "") or ""
        )
        if (
            stage_id not in self._IMPORT_STAGES
            or getattr(binding, "runtime_run_id", None)
            != self._trusted_scope.runtime_run_id
            or getattr(binding, "chain_id", None) != self._trusted_scope.chain_id
            or getattr(binding, "stage_ordinal", None)
            != RUN004_STAGE_SEQUENCE[stage_id]
            or not _OPAQUE_ID.fullmatch(request_id)
        ):
            raise DocQaStageObservationPermitError(
                "DOCQA_IMPORT_ACTION_CONTEXT_INVALID",
                "导入动作上下文不符合服务器冻结范围",
            )
        with self._lock:
            if request_id in self._claimed_request_ids:
                raise DocQaStageObservationPermitError(
                    "DOCQA_IMPORT_ACTION_PERMIT_REPLAYED",
                    "同一导入观察许可不得重复提交",
                )
            self._claimed_request_ids.add(request_id)
        return LabImportActionRequestContext(
            runtime_run_id=self._trusted_scope.runtime_run_id,
            chain_id=self._trusted_scope.chain_id,
            stage_id=stage_id,
            stage_ordinal=RUN004_STAGE_SEQUENCE[stage_id],
            observation_request_id=request_id,
            client_id=self._trusted_scope.client_id,
            _seal=self._seal,
        )

    def consume(
        self,
        context: object,
        *,
        client_id: str,
    ) -> str:
        if (
            not isinstance(context, LabImportActionRequestContext)
            or context._seal is not self._seal
            or context.runtime_run_id != self._trusted_scope.runtime_run_id
            or context.chain_id != self._trusted_scope.chain_id
            or context.client_id != self._trusted_scope.client_id
            or context.client_id != client_id
            or context.stage_id not in self._IMPORT_STAGES
            or context.stage_ordinal
            != RUN004_STAGE_SEQUENCE[context.stage_id]
        ):
            raise DocQaStageObservationPermitError(
                "DOCQA_IMPORT_ACTION_CONTEXT_MISSING",
                "导入请求缺少服务器签发的一次性动作上下文",
            )
        with self._lock:
            request_id = context.observation_request_id
            if (
                request_id not in self._claimed_request_ids
                or request_id in self._consumed_request_ids
            ):
                raise DocQaStageObservationPermitError(
                    "DOCQA_IMPORT_ACTION_CONTEXT_REPLAYED",
                    "导入动作上下文已经消费或不属于当前运行",
                )
            self._consumed_request_ids.add(request_id)
        return context.stage_id


_EXPECTED_HTTP: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "DOCQA-LC-S02-IMPORT-V1": (
        ("POST", re.compile(r"^/api/v1/imports$")),
    ),
    "DOCQA-LC-S04-OPEN-V1-ORIGINAL": (
        ("GET", re.compile(r"^/api/v1/clients/[^/]+/documents/[^/]+/authorized-content$")),
    ),
    "DOCQA-LC-S05-ATTACH-V1": (
        (
            "POST",
            re.compile(
                r"^/api/v1/clients/[^/]+/workspace/working-documents/authorize$"
            ),
        ),
    ),
    "DOCQA-LC-S06-SEND-V1-QUESTION": (
        ("POST", re.compile(r"^/api/v1/clients/[^/]+/workspace/chat/start$")),
    ),
    "DOCQA-LC-S08-OPEN-V1-CITATION": (
        ("GET", re.compile(r"^/api/v1/clients/[^/]+/documents/[^/]+/authorized-content$")),
    ),
    "DOCQA-LC-S10-CONFIRM-V1-REVOKE": (
        ("DELETE", re.compile(r"^/api/v1/clients/[^/]+/documents/[^/]+$")),
    ),
    "DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1": (
        ("GET", re.compile(r"^/api/v1/clients/[^/]+/documents/recoverable$")),
    ),
    "DOCQA-LC-S13-RESTORE-V1": (
        ("POST", re.compile(r"^/api/v1/clients/[^/]+/documents/[^/]+/restore$")),
    ),
    "DOCQA-LC-S15-ATTACH-RESTORED-V1": (
        (
            "POST",
            re.compile(
                r"^/api/v1/clients/[^/]+/workspace/working-documents/authorize$"
            ),
        ),
    ),
    "DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION": (
        ("POST", re.compile(r"^/api/v1/clients/[^/]+/workspace/chat/start$")),
    ),
    "DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION": (
        ("GET", re.compile(r"^/api/v1/clients/[^/]+/documents/[^/]+/authorized-content$")),
    ),
    "DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL": (
        ("GET", re.compile(r"^/api/v1/clients/[^/]+/documents/[^/]+/authorized-content$")),
    ),
    "DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2": (
        ("POST", re.compile(r"^/api/v1/imports$")),
    ),
    "DOCQA-LC-S22-ATTACH-V2": (
        (
            "POST",
            re.compile(
                r"^/api/v1/clients/[^/]+/workspace/working-documents/authorize$"
            ),
        ),
    ),
    "DOCQA-LC-S23-SEND-V2-QUESTION": (
        ("POST", re.compile(r"^/api/v1/clients/[^/]+/workspace/chat/start$")),
    ),
    "DOCQA-LC-S25-OPEN-V2-CITATION": (
        ("GET", re.compile(r"^/api/v1/clients/[^/]+/documents/[^/]+/authorized-content$")),
    ),
    "DOCQA-LC-S26-OPEN-V2-ORIGINAL": (
        ("GET", re.compile(r"^/api/v1/clients/[^/]+/documents/[^/]+/authorized-content$")),
    ),
}


def _header(headers: list[tuple[bytes, bytes]], name: bytes) -> str:
    try:
        matches = [
            value.decode("utf-8", "strict").strip()
            for key, value in headers
            if key.lower() == name
        ]
    except UnicodeDecodeError:
        return ""
    if len(matches) > 1:
        return ""
    return matches[0] if matches else ""


def _expected_exchange(stage_id: str, method: str, path: str) -> bool:
    return any(
        expected_method == method and pattern.fullmatch(path)
        for expected_method, pattern in _EXPECTED_HTTP.get(stage_id, ())
    )


def _authority_refs_from_response(
    *,
    stage_id: str,
    response_status: int,
    response_body: bytes,
    response_body_overflow: bool,
) -> dict[str, str]:
    """Extract only server-produced stable IDs needed by later stage proofs."""

    if (
        response_status < 200
        or response_status >= 300
        or response_body_overflow
        or not response_body
    ):
        return {}
    try:
        payload = json.loads(response_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if stage_id in {
        "DOCQA-LC-S02-IMPORT-V1",
        "DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2",
    }:
        if not isinstance(payload, list) or len(payload) != 1:
            return {}
        import_id = payload[0].get("id") if isinstance(payload[0], dict) else None
        if not isinstance(import_id, str) or not _OPAQUE_ID.fullmatch(import_id):
            return {}
        return {"import_id": import_id}

    if stage_id in {
        "DOCQA-LC-S05-ATTACH-V1",
        "DOCQA-LC-S15-ATTACH-RESTORED-V1",
        "DOCQA-LC-S22-ATTACH-V2",
    }:
        expected_keys = {
            "contractVersion",
            "decision",
            "executionAllowed",
            "requestedIds",
            "acceptedIds",
            "rejectedItems",
            "scopeHash",
            "authorityHash",
            "lifecycleVersions",
        }
        if not isinstance(payload, dict) or set(payload) != expected_keys:
            return {}
        requested_ids = payload.get("requestedIds")
        accepted_ids = payload.get("acceptedIds")
        document_id = (
            requested_ids[0]
            if isinstance(requested_ids, list) and len(requested_ids) == 1
            else None
        )
        lifecycle_versions = payload.get("lifecycleVersions")
        try:
            source_versions_hash = canonical_lifecycle_versions_sha256(
                lifecycle_versions
            )
        except (TypeError, ValueError):
            return {}
        scope_hash = payload.get("scopeHash")
        authority_hash = payload.get("authorityHash")
        if (
            payload.get("contractVersion") != "working-document-receipt-v1"
            or payload.get("decision") != "accepted"
            or payload.get("executionAllowed") is not True
            or not isinstance(document_id, str)
            or not _OPAQUE_ID.fullmatch(document_id)
            or accepted_ids != [document_id]
            or payload.get("rejectedItems") != []
            or not isinstance(scope_hash, str)
            or not _HEX64.fullmatch(scope_hash)
            or not isinstance(authority_hash, str)
            or not _HEX64.fullmatch(authority_hash)
        ):
            return {}
        return {
            "document_id": document_id,
            "scope_hash": scope_hash,
            "authority_hash": authority_hash,
            "source_versions_hash": source_versions_hash,
        }

    if stage_id in {
        "DOCQA-LC-S04-OPEN-V1-ORIGINAL",
        "DOCQA-LC-S08-OPEN-V1-CITATION",
        "DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION",
        "DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL",
        "DOCQA-LC-S25-OPEN-V2-CITATION",
        "DOCQA-LC-S26-OPEN-V2-ORIGINAL",
    }:
        if not isinstance(payload, dict) or not isinstance(payload.get("receipt"), dict):
            return {}
        receipt = payload["receipt"]
        expected_purpose = (
            "citation" if "CITATION" in stage_id else "original_open"
        )
        document_id = receipt.get("documentId")
        if (
            receipt.get("purpose") != expected_purpose
            or not isinstance(document_id, str)
            or not _OPAQUE_ID.fullmatch(document_id)
        ):
            return {}
        refs = {"document_id": document_id}
        if expected_purpose == "citation":
            citation_fields = {
                "answer_message_id": receipt.get("answerMessageId"),
                "citation_id": receipt.get("citationId"),
                "evidence_id": receipt.get("evidenceId"),
            }
            if any(
                not isinstance(value, str) or not _OPAQUE_ID.fullmatch(value)
                for value in citation_fields.values()
            ):
                return {}
            refs.update(citation_fields)
        return refs

    if stage_id in {
        "DOCQA-LC-S06-SEND-V1-QUESTION",
        "DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION",
        "DOCQA-LC-S23-SEND-V2-QUESTION",
    }:
        if not isinstance(payload, dict):
            return {}
        user_message = payload.get("userMessage")
        assistant_message = payload.get("assistantMessage")
        analysis_run = payload.get("analysisRun")
        working_receipt = payload.get("workingDocumentReceipt")
        accepted_ids = (
            working_receipt.get("acceptedIds")
            if isinstance(working_receipt, dict)
            else None
        )
        refs = {
            "document_id": accepted_ids[0]
            if isinstance(accepted_ids, list) and len(accepted_ids) == 1
            else None,
            "thread_id": payload.get("threadId"),
            "user_message_id": user_message.get("id")
            if isinstance(user_message, dict)
            else None,
            "answer_message_id": assistant_message.get("id")
            if isinstance(assistant_message, dict)
            else None,
            "analysis_run_id": analysis_run.get("id")
            if isinstance(analysis_run, dict)
            else None,
        }
        if any(
            not isinstance(value, str) or not _OPAQUE_ID.fullmatch(value)
            for value in refs.values()
        ):
            return {}
        return refs
    return {}


class DocQaLabActionCaptureMiddleware:
    """Capture only explicitly tagged, stage-allowed HTTP exchanges in LAB."""

    def __init__(
        self,
        app: Callable[..., Awaitable[None]],
        *,
        ledger: DocQaActionAuthorityLedger,
        trusted_scope: LabActionScope,
        observation_permits: DocQaStageObservationPermitAuthority,
        import_action_authority: DocQaLabImportActionAuthority | None = None,
    ) -> None:
        self.app = app
        self.ledger = ledger
        self.trusted_scope = trusted_scope
        self.observation_permits = observation_permits
        self.import_action_authority = (
            import_action_authority
            if import_action_authority is not None
            else DocQaLabImportActionAuthority(trusted_scope)
        )
        self._poisoned = False

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = list(scope.get("headers") or [])
        ui_action_id = _header(headers, UI_ACTION_HEADER)
        stage_id = _header(headers, STAGE_HEADER)
        observation_permit = _header(headers, OBSERVATION_PERMIT_HEADER)
        method = str(scope.get("method") or "").upper()
        path = str(scope.get("path") or "")
        if self._poisoned and method not in {"GET", "HEAD", "OPTIONS"}:
            body = json.dumps(
                {
                    "code": "DOCQA_ACTION_EVIDENCE_RUNTIME_POISONED",
                    "detail": "实验动作证据已失败，当前实验必须销毁并重建",
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 423,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": body,
                    "more_body": False,
                }
            )
            return
        tagged = any(
            key.lower()
            in {UI_ACTION_HEADER, STAGE_HEADER, OBSERVATION_PERMIT_HEADER}
            for key, _ in headers
        )
        path_client = _CLIENT_PATH.match(path)
        path_scope_matches = (
            path_client is None
            or path_client.group(1) == self.trusted_scope.client_id
        )
        should_capture = bool(
            _UI_ACTION_ID.fullmatch(ui_action_id)
            and stage_id in RUN004_STAGE_SEQUENCE
            and bool(observation_permit)
            and _expected_exchange(stage_id, method, path)
            and path_scope_matches
        )
        if not should_capture:
            if tagged:
                body = json.dumps(
                    {
                        "code": "DOCQA_ACTION_EVIDENCE_HEADER_INVALID",
                        "detail": "实验动作编号、阶段、路径或客户范围不符合冻结合同",
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 422,
                        "headers": [
                            (b"content-type", b"application/json; charset=utf-8"),
                            (b"content-length", str(len(body)).encode("ascii")),
                        ],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": body,
                        "more_body": False,
                    }
                )
                return
            await self.app(scope, receive, send)
            return

        try:
            observation_binding = self.observation_permits.authorize_action(
                stage_id=stage_id,
                permit_token=observation_permit,
            )
            if (
                observation_binding.runtime_run_id
                != self.trusted_scope.runtime_run_id
                or observation_binding.chain_id != self.trusted_scope.chain_id
                or observation_binding.stage_id != stage_id
                or observation_binding.stage_ordinal
                != RUN004_STAGE_SEQUENCE[stage_id]
            ):
                raise DocQaStageObservationPermitError(
                    "DOCQA_OBSERVATION_ACTION_SCOPE_MISMATCH",
                    "观察许可与动作证据运行范围不一致",
                )
        except DocQaStageObservationPermitError as exc:
            body = json.dumps(
                {
                    "code": exc.code,
                    "detail": str(exc),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 423,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": body,
                    "more_body": False,
                }
            )
            return

        if method == "POST" and path == "/api/v1/imports":
            try:
                import_context = self.import_action_authority.claim(
                    observation_binding
                )
                state = scope.setdefault("state", {})
                if not isinstance(state, dict):
                    raise DocQaStageObservationPermitError(
                        "DOCQA_IMPORT_ACTION_CONTEXT_INVALID",
                        "请求状态容器无效",
                    )
                state[LAB_IMPORT_ACTION_CONTEXT_STATE_KEY] = import_context
            except DocQaStageObservationPermitError as exc:
                body = json.dumps(
                    {"code": exc.code, "detail": str(exc)},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 423,
                        "headers": [
                            (b"content-type", b"application/json; charset=utf-8"),
                            (b"content-length", str(len(body)).encode("ascii")),
                        ],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": body,
                        "more_body": False,
                    }
                )
                return

        request_body_hasher = hashlib.sha256()
        response_hasher = hashlib.sha256()
        response_status = 500
        response_complete = False
        api_request_id = observation_binding.observation_request_id
        buffered_response: list[dict[str, object]] = []
        authority_ref_body = bytearray()
        authority_ref_body_overflow = False
        buffered_response_size = 0

        async def capture_receive():
            message = await receive()
            if message.get("type") == "http.request":
                request_body_hasher.update(message.get("body") or b"")
            return message

        async def capture_send(message):
            nonlocal response_status, response_complete
            nonlocal authority_ref_body_overflow, buffered_response_size
            if message.get("type") == "http.response.start":
                response_status = int(message.get("status") or 500)
                response_headers = list(message.get("headers") or [])
                if any(key.lower() == API_REQUEST_ID_HEADER for key, _ in response_headers):
                    raise RuntimeError("业务响应试图覆盖实验服务器请求编号")
                buffered_response.append({
                    **message,
                    "headers": [
                        *response_headers,
                        (API_REQUEST_ID_HEADER, api_request_id.encode("ascii")),
                    ],
                })
            elif message.get("type") == "http.response.body":
                response_chunk = message.get("body") or b""
                buffered_response_size += len(response_chunk)
                if buffered_response_size > _TOTAL_RESPONSE_BUFFER_LIMIT:
                    raise RuntimeError("实验业务响应超过动作证据缓冲上限")
                response_hasher.update(response_chunk)
                if stage_id in _EXPECTED_HTTP:
                    if (
                        len(authority_ref_body) + len(response_chunk)
                        <= _AUTHORITY_REF_RESPONSE_CAPTURE_LIMIT
                    ):
                        authority_ref_body.extend(response_chunk)
                    else:
                        authority_ref_body_overflow = True
                        authority_ref_body.clear()
                response_complete = not bool(message.get("more_body"))
                buffered_response.append(dict(message))

        caught_error: BaseException | None = None
        try:
            await self.app(scope, capture_receive, capture_send)
        except BaseException as exc:
            caught_error = exc
            response_status = 500
        finally:
            if response_complete or caught_error is not None:
                outcome = "accepted" if 200 <= response_status < 300 else "failed"
                request_sha256 = hashlib.sha256(
                    json.dumps(
                        {
                            "bodySha256": request_body_hasher.hexdigest(),
                            "contentType": _header(headers, b"content-type"),
                            "idempotencyKey": _header(headers, IDEMPOTENCY_HEADER),
                            "method": method,
                            "observationRequestId": api_request_id,
                            "path": path,
                            "queryStringSha256": hashlib.sha256(
                                bytes(scope.get("query_string") or b"")
                            ).hexdigest(),
                            "stageId": stage_id,
                            "uiActionId": ui_action_id,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                try:
                    self.ledger.append(
                        ActionExchange(
                            runtime_run_id=self.trusted_scope.runtime_run_id,
                            chain_id=self.trusted_scope.chain_id,
                            stage_id=stage_id,
                            sequence_no=RUN004_STAGE_SEQUENCE[stage_id],
                            ui_action_id=ui_action_id,
                            api_request_id=api_request_id,
                            method=method,
                            canonical_path=path,
                            status_code=response_status,
                            request_sha256=request_sha256,
                            response_sha256=response_hasher.hexdigest(),
                            sandbox_id=self.trusted_scope.sandbox_id,
                            organization_id=self.trusted_scope.organization_id,
                            client_id=self.trusted_scope.client_id,
                            actor_id=self.trusted_scope.actor_id,
                            outcome=outcome,
                            idempotency_key=_header(headers, IDEMPOTENCY_HEADER),
                            authority_refs=_authority_refs_from_response(
                                stage_id=stage_id,
                                response_status=response_status,
                                response_body=bytes(authority_ref_body),
                                response_body_overflow=authority_ref_body_overflow,
                            ),
                        )
                    )
                except BaseException:
                    # The business handler may already have committed. Never
                    # let this disposable lab continue from an unprovable
                    # mutation; the supervisor must destroy and rebuild it.
                    self._poisoned = True
                    raise
                for message in buffered_response:
                    await send(message)
        if caught_error is not None:
            # A tagged handler may have committed before raising or before the
            # response exceeded the evidence buffer.  The disposable runtime
            # must never accept another mutation after that uncertainty.
            self._poisoned = True
            raise caught_error
