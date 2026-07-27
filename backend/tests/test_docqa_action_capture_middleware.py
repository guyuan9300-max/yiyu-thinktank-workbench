from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from app.services.docqa_action_authority_ledger import (
    DocQaActionAuthorityLedger,
    RUN004_STAGE_SEQUENCE,
)
from app.services.docqa_action_capture_middleware import (
    LAB_IMPORT_ACTION_CONTEXT_STATE_KEY,
    DocQaLabImportActionAuthority,
    DocQaLabActionCaptureMiddleware,
    LabActionScope,
    _authority_refs_from_response,
    _expected_exchange,
)
from app.services.docqa_stage_observation_permit import (
    ConsumedObservationPermit,
    DocQaStageObservationPermitError,
    OBSERVATION_PERMIT_CONTRACT_ID,
)
from app.services.working_document_authority import (
    canonical_lifecycle_versions_sha256,
)


_PERMIT_TOKEN = "P" * 43
_OBSERVATION_REQUEST_ID = "lab-observe-server-owned-000001"


class _PermitAuthority:
    def authorize_action(
        self,
        *,
        stage_id: str,
        permit_token: str,
    ) -> ConsumedObservationPermit:
        if permit_token != _PERMIT_TOKEN:
            raise DocQaStageObservationPermitError(
                "DOCQA_OBSERVATION_PERMIT_INVALID",
                "观察许可与当前阶段不匹配",
            )
        return ConsumedObservationPermit(
            contract_id=OBSERVATION_PERMIT_CONTRACT_ID,
            runtime_run_id="lab-run-000001",
            chain_id="cycle004-run004-docqa-lifecycle",
            stage_id=stage_id,
            stage_ordinal=RUN004_STAGE_SEQUENCE[stage_id],
            observation_request_id=_OBSERVATION_REQUEST_ID,
        )


def _make_ledger(tmp_path: Path) -> DocQaActionAuthorityLedger:
    business_dir = tmp_path / "business"
    business_dir.mkdir()
    business_db = business_dir / "app.db"
    business_db.touch()
    return DocQaActionAuthorityLedger(
        tmp_path / "evidence",
        business_db_path=business_db,
    )


async def _invoke(
    middleware: DocQaLabActionCaptureMiddleware,
    *,
    method: str,
    path: str,
    headers: list[tuple[bytes, bytes]],
    request_body: bytes = b"",
) -> list[dict[str, object]]:
    sent: list[dict[str, object]] = []
    received = False

    async def receive() -> dict[str, object]:
        nonlocal received
        if received:
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request", "body": request_body, "more_body": False}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    await middleware(
        {
            "type": "http",
            "method": method,
            "path": path,
            "headers": headers,
        },
        receive,
        send,
    )
    return sent


def _scope() -> LabActionScope:
    return LabActionScope(
        runtime_run_id="lab-run-000001",
        chain_id="cycle004-run004-docqa-lifecycle",
        sandbox_id="sbx-lab-000001",
        organization_id="org-lab-000001",
        client_id="client-lab-000001",
        actor_id="actor-lab-000001",
    )


def test_captures_actual_tagged_business_exchange_without_storing_body(
    tmp_path: Path,
) -> None:
    ledger = _make_ledger(tmp_path)
    response_body = (
        b'[{"id":"import-000001","clientId":"client-lab-000001",'
        b'"secret":"must-not-persist"}]'
    )

    async def app(scope, receive, send) -> None:
        request = await receive()
        assert request["body"] == b'{"clientId":"client-lab-000001"}'
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": response_body, "more_body": False})

    middleware = DocQaLabActionCaptureMiddleware(
        app,
        ledger=ledger,
        observation_permits=_PermitAuthority(),
        trusted_scope=_scope(),
    )
    sent = asyncio.run(
        _invoke(
            middleware,
            method="POST",
            path="/api/v1/imports",
            headers=[
                (b"x-yiyu-lab-ui-action-id", b"ui-action-000001"),
                (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S02-IMPORT-V1"),
                (b"x-yiyu-lab-observation-permit", _PERMIT_TOKEN.encode("ascii")),
                (b"idempotency-key", b"idem-import-000001"),
            ],
            request_body=b'{"clientId":"client-lab-000001"}',
        )
    )

    rows = ledger.read_chain("lab-run-000001", "cycle004-run004-docqa-lifecycle")
    assert len(rows) == 1
    assert rows[0]["sequence_no"] == 2
    assert rows[0]["canonical_path"] == "/api/v1/imports"
    assert len(str(rows[0]["request_sha256"])) == 64
    assert rows[0]["request_sha256"] != hashlib.sha256(
        b'{"clientId":"client-lab-000001"}'
    ).hexdigest()
    assert rows[0]["response_sha256"] == hashlib.sha256(response_body).hexdigest()
    assert json.loads(str(rows[0]["authority_refs_json"])) == {
        "import_id": "import-000001"
    }
    response_headers = dict(sent[0]["headers"])
    assert response_headers[b"x-yiyu-lab-api-request-id"].decode("ascii") == rows[0][
        "api_request_id"
    ]
    assert rows[0]["api_request_id"] == _OBSERVATION_REQUEST_ID
    persisted = ledger.path.read_bytes()
    assert b"must-not-persist" not in persisted
    ledger.close()


def test_lab_import_requires_server_context_and_rejects_duplicate_permit(
    tmp_path: Path,
) -> None:
    ledger = _make_ledger(tmp_path)
    scope_authority = _scope()
    import_authority = DocQaLabImportActionAuthority(scope_authority)
    writes = 0

    async def app(scope, receive, send) -> None:
        nonlocal writes
        try:
            import_authority.consume(
                (scope.get("state") or {}).get(
                    LAB_IMPORT_ACTION_CONTEXT_STATE_KEY
                ),
                client_id=scope_authority.client_id,
            )
        except DocQaStageObservationPermitError as exc:
            body = json.dumps({"code": exc.code}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 423,
                    "headers": [],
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
        writes += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send(
            {
                "type": "http.response.body",
                "body": b"[]",
                "more_body": False,
            }
        )

    middleware = DocQaLabActionCaptureMiddleware(
        app,
        ledger=ledger,
        observation_permits=_PermitAuthority(),
        import_action_authority=import_authority,
        trusted_scope=scope_authority,
    )
    untagged = asyncio.run(
        _invoke(
            middleware,
            method="POST",
            path="/api/v1/imports",
            headers=[],
        )
    )
    assert untagged[0]["status"] == 423
    assert writes == 0

    headers = [
        (b"x-yiyu-lab-ui-action-id", b"ui-action-000001"),
        (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S02-IMPORT-V1"),
        (b"x-yiyu-lab-observation-permit", _PERMIT_TOKEN.encode("ascii")),
    ]
    accepted = asyncio.run(
        _invoke(
            middleware,
            method="POST",
            path="/api/v1/imports",
            headers=headers,
        )
    )
    assert accepted[0]["status"] == 200
    assert writes == 1

    replayed = asyncio.run(
        _invoke(
            middleware,
            method="POST",
            path="/api/v1/imports",
            headers=headers,
        )
    )
    assert replayed[0]["status"] == 423
    assert writes == 1
    ledger.close()


def test_tagged_action_without_observation_permit_fails_before_handler(
    tmp_path: Path,
) -> None:
    ledger = _make_ledger(tmp_path)
    called = False

    async def app(scope, receive, send) -> None:
        nonlocal called
        called = True

    middleware = DocQaLabActionCaptureMiddleware(
        app,
        ledger=ledger,
        observation_permits=_PermitAuthority(),
        trusted_scope=_scope(),
    )
    sent = asyncio.run(
        _invoke(
            middleware,
            method="POST",
            path="/api/v1/imports",
            headers=[
                (b"x-yiyu-lab-ui-action-id", b"ui-action-000001"),
                (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S02-IMPORT-V1"),
            ],
        )
    )

    assert called is False
    assert sent[0]["status"] == 422
    assert ledger.read_chain("lab-run-000001", "cycle004-run004-docqa-lifecycle") == []
    ledger.close()


def test_tagged_action_with_wrong_observation_permit_fails_before_handler(
    tmp_path: Path,
) -> None:
    ledger = _make_ledger(tmp_path)
    called = False

    async def app(scope, receive, send) -> None:
        nonlocal called
        called = True

    middleware = DocQaLabActionCaptureMiddleware(
        app,
        ledger=ledger,
        observation_permits=_PermitAuthority(),
        trusted_scope=_scope(),
    )
    sent = asyncio.run(
        _invoke(
            middleware,
            method="POST",
            path="/api/v1/imports",
            headers=[
                (b"x-yiyu-lab-ui-action-id", b"ui-action-000001"),
                (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S02-IMPORT-V1"),
                (b"x-yiyu-lab-observation-permit", b"W" * 43),
            ],
        )
    )

    assert called is False
    assert sent[0]["status"] == 423
    assert ledger.read_chain("lab-run-000001", "cycle004-run004-docqa-lifecycle") == []
    ledger.close()


def test_untagged_background_request_is_not_captured(tmp_path: Path) -> None:
    ledger = _make_ledger(tmp_path)
    called = False

    async def app(scope, receive, send) -> None:
        nonlocal called
        called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    middleware = DocQaLabActionCaptureMiddleware(
        app,
        ledger=ledger,
        observation_permits=_PermitAuthority(),
        trusted_scope=_scope(),
    )
    sent = asyncio.run(
        _invoke(
            middleware,
            method="GET",
            path="/api/v1/health",
            headers=[],
        )
    )

    assert called is True
    assert sent[0]["status"] == 200
    assert ledger.read_chain("lab-run-000001", "cycle004-run004-docqa-lifecycle") == []
    ledger.close()


def test_rejects_tagged_request_that_is_not_allowed_for_stage(
    tmp_path: Path,
) -> None:
    ledger = _make_ledger(tmp_path)

    async def app(scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    middleware = DocQaLabActionCaptureMiddleware(
        app,
        ledger=ledger,
        observation_permits=_PermitAuthority(),
        trusted_scope=_scope(),
    )
    sent = asyncio.run(
        _invoke(
            middleware,
            method="GET",
            path="/api/v1/health",
            headers=[
                (b"x-yiyu-lab-ui-action-id", b"ui-action-000001"),
                (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S02-IMPORT-V1"),
            ],
        )
    )
    assert ledger.read_chain("lab-run-000001", "cycle004-run004-docqa-lifecycle") == []
    assert sent[0]["status"] == 422
    ledger.close()


def test_rejects_other_client_before_business_handler_runs(tmp_path: Path) -> None:
    ledger = _make_ledger(tmp_path)
    called = False

    async def app(scope, receive, send) -> None:
        nonlocal called
        called = True

    middleware = DocQaLabActionCaptureMiddleware(
        app,
        ledger=ledger,
        observation_permits=_PermitAuthority(),
        trusted_scope=_scope(),
    )
    sent = asyncio.run(
        _invoke(
            middleware,
            method="DELETE",
            path="/api/v1/clients/client-other-000001/documents/doc-000001",
            headers=[
                (b"x-yiyu-lab-ui-action-id", b"ui-action-000001"),
                (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S10-CONFIRM-V1-REVOKE"),
            ],
        )
    )
    assert called is False
    assert sent[0]["status"] == 422
    ledger.close()


def test_records_failed_business_response_as_failed(tmp_path: Path) -> None:
    ledger = _make_ledger(tmp_path)

    async def app(scope, receive, send) -> None:
        await receive()
        await send({"type": "http.response.start", "status": 409, "headers": []})
        await send(
            {
                "type": "http.response.body",
                "body": b'{"detail":"conflict"}',
                "more_body": False,
            }
        )

    middleware = DocQaLabActionCaptureMiddleware(
        app,
        ledger=ledger,
        observation_permits=_PermitAuthority(),
        trusted_scope=_scope(),
    )
    asyncio.run(
        _invoke(
            middleware,
            method="POST",
            path="/api/v1/imports",
            headers=[
                (b"x-yiyu-lab-ui-action-id", b"ui-action-000002"),
                (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S02-IMPORT-V1"),
                (b"x-yiyu-lab-observation-permit", _PERMIT_TOKEN.encode("ascii")),
            ],
        )
    )
    rows = ledger.read_chain("lab-run-000001", "cycle004-run004-docqa-lifecycle")
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["status_code"] == 409
    assert json.loads(str(rows[0]["authority_refs_json"])) == {}
    ledger.close()


def test_import_authority_ref_requires_one_exact_server_response_id(
    tmp_path: Path,
) -> None:
    for index, response_body in enumerate(
        (
            b'{"id":"import-000001"}',
            b'[{"id":"short"}]',
            b'[{"id":"import-000001"},{"id":"import-000002"}]',
        ),
        start=1,
    ):
        case_dir = tmp_path / f"case-{index}"
        case_dir.mkdir()
        ledger = _make_ledger(case_dir)

        async def app(scope, receive, send, body=response_body) -> None:
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send(
                {
                    "type": "http.response.body",
                    "body": body,
                    "more_body": False,
                }
            )

        middleware = DocQaLabActionCaptureMiddleware(
            app,
            ledger=ledger,
            observation_permits=_PermitAuthority(),
            trusted_scope=_scope(),
        )
        asyncio.run(
            _invoke(
                middleware,
                method="POST",
                path="/api/v1/imports",
                headers=[
                    (
                        b"x-yiyu-lab-ui-action-id",
                        f"ui-action-invalid-{index:06d}".encode("ascii"),
                    ),
                    (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S02-IMPORT-V1"),
                    (
                        b"x-yiyu-lab-observation-permit",
                        _PERMIT_TOKEN.encode("ascii"),
                    ),
                ],
            )
        )
        rows = ledger.read_chain(
            "lab-run-000001", "cycle004-run004-docqa-lifecycle"
        )
        assert json.loads(str(rows[0]["authority_refs_json"])) == {}
        ledger.close()


def test_original_open_requires_authorized_content_receipt() -> None:
    stage_id = "DOCQA-LC-S04-OPEN-V1-ORIGINAL"
    path = (
        "/api/v1/clients/client-lab-000001/documents/"
        "document-lab-000001/authorized-content"
    )
    assert _expected_exchange(stage_id, "GET", path) is True
    assert (
        _expected_exchange(
            stage_id,
            "GET",
            path.replace("authorized-content", "authority-receipt"),
        )
        is False
    )
    refs = _authority_refs_from_response(
        stage_id=stage_id,
        response_status=200,
        response_body=json.dumps(
            {
                "receipt": {
                    "purpose": "original_open",
                    "documentId": "document-lab-000001",
                }
            }
        ).encode("utf-8"),
        response_body_overflow=False,
    )
    assert refs == {"document_id": "document-lab-000001"}


def test_chat_start_extracts_only_one_accepted_document_and_server_ids() -> None:
    stage_id = "DOCQA-LC-S06-SEND-V1-QUESTION"
    valid_payload = {
        "threadId": "thread-lab-000001",
        "userMessage": {"id": "message-user-000001"},
        "assistantMessage": {"id": "message-answer-000001"},
        "analysisRun": {"id": "analysis-run-000001"},
        "workingDocumentReceipt": {
            "acceptedIds": ["document-lab-000001"],
        },
    }
    refs = _authority_refs_from_response(
        stage_id=stage_id,
        response_status=200,
        response_body=json.dumps(valid_payload).encode("utf-8"),
        response_body_overflow=False,
    )
    assert refs == {
        "document_id": "document-lab-000001",
        "thread_id": "thread-lab-000001",
        "user_message_id": "message-user-000001",
        "answer_message_id": "message-answer-000001",
        "analysis_run_id": "analysis-run-000001",
    }
    assert (
        _expected_exchange(
            stage_id,
            "POST",
            "/api/v1/clients/client-lab-000001/workspace/chat/start",
        )
        is True
    )
    assert (
        _expected_exchange(
            stage_id,
            "POST",
            "/api/v1/clients/client-lab-000001/workspace/chat",
        )
        is False
    )
    invalid_payload = {
        **valid_payload,
        "workingDocumentReceipt": {
            "acceptedIds": [
                "document-lab-000001",
                "document-lab-000002",
            ],
        },
    }
    assert (
        _authority_refs_from_response(
            stage_id=stage_id,
            response_status=200,
            response_body=json.dumps(invalid_payload).encode("utf-8"),
            response_body_overflow=False,
        )
        == {}
    )


@pytest.mark.parametrize(
    "stage_id",
    [
        "DOCQA-LC-S05-ATTACH-V1",
        "DOCQA-LC-S15-ATTACH-RESTORED-V1",
        "DOCQA-LC-S22-ATTACH-V2",
    ],
)
def test_attach_extracts_only_one_strict_server_authorization(
    stage_id: str,
) -> None:
    document_id = "document-lab-000001"
    lifecycle_versions = {
        "source-lab-primary-000001": 3,
        "source-lab-supporting-000002": 7,
    }
    path = (
        "/api/v1/clients/client-lab-000001/workspace/"
        "working-documents/authorize"
    )
    payload = {
        "contractVersion": "working-document-receipt-v1",
        "decision": "accepted",
        "executionAllowed": True,
        "requestedIds": [document_id],
        "acceptedIds": [document_id],
        "rejectedItems": [],
        "scopeHash": "a" * 64,
        "authorityHash": "b" * 64,
        "lifecycleVersions": lifecycle_versions,
    }
    assert _expected_exchange(stage_id, "POST", path) is True
    assert _authority_refs_from_response(
        stage_id=stage_id,
        response_status=200,
        response_body=json.dumps(payload).encode("utf-8"),
        response_body_overflow=False,
    ) == {
        "document_id": document_id,
        "scope_hash": "a" * 64,
        "authority_hash": "b" * 64,
        "source_versions_hash": canonical_lifecycle_versions_sha256(
            lifecycle_versions
        ),
    }

    for invalid in (
        {**payload, "decision": "rejected"},
        {**payload, "acceptedIds": []},
        {**payload, "scopeHash": "not-a-hash"},
        {**payload, "lifecycleVersions": {}},
        {**payload, "lifecycleVersions": {"source-lab-primary-000001": 0}},
        {
            **payload,
            "lifecycleVersions": {"source-lab-primary-000001": True},
        },
        {**payload, "unexpected": True},
    ):
        assert _authority_refs_from_response(
            stage_id=stage_id,
            response_status=200,
            response_body=json.dumps(invalid).encode("utf-8"),
            response_body_overflow=False,
        ) == {}


def test_citation_open_requires_all_server_authority_refs() -> None:
    stage_id = "DOCQA-LC-S08-OPEN-V1-CITATION"
    receipt = {
        "purpose": "citation",
        "documentId": "document-lab-000001",
        "answerMessageId": "message-answer-000001",
        "citationId": "citation-lab-000001",
        "evidenceId": "evidence-lab-000001",
    }
    assert _authority_refs_from_response(
        stage_id=stage_id,
        response_status=200,
        response_body=json.dumps({"receipt": receipt}).encode("utf-8"),
        response_body_overflow=False,
    ) == {
        "document_id": "document-lab-000001",
        "answer_message_id": "message-answer-000001",
        "citation_id": "citation-lab-000001",
        "evidence_id": "evidence-lab-000001",
    }
    invalid_receipt = dict(receipt)
    invalid_receipt.pop("evidenceId")
    assert (
        _authority_refs_from_response(
            stage_id=stage_id,
            response_status=200,
            response_body=json.dumps({"receipt": invalid_receipt}).encode("utf-8"),
            response_body_overflow=False,
        )
        == {}
    )
    assert (
        _authority_refs_from_response(
            stage_id=stage_id,
            response_status=200,
            response_body=json.dumps(
                {"receipt": {**receipt, "purpose": "original_open"}}
            ).encode("utf-8"),
            response_body_overflow=False,
        )
        == {}
    )


def test_duplicate_stage_header_fails_closed_by_not_capturing(tmp_path: Path) -> None:
    ledger = _make_ledger(tmp_path)

    async def app(scope, receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    middleware = DocQaLabActionCaptureMiddleware(
        app,
        ledger=ledger,
        observation_permits=_PermitAuthority(),
        trusted_scope=_scope(),
    )
    asyncio.run(
        _invoke(
            middleware,
            method="POST",
            path="/api/v1/imports",
            headers=[
                (b"x-yiyu-lab-ui-action-id", b"ui-action-000001"),
                (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S02-IMPORT-V1"),
                (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2"),
            ],
        )
    )
    assert ledger.read_chain("lab-run-000001", "cycle004-run004-docqa-lifecycle") == []
    ledger.close()


def test_tagged_handler_error_poisons_later_mutations(tmp_path: Path) -> None:
    ledger = _make_ledger(tmp_path)
    calls = 0

    async def app(scope, receive, send) -> None:
        nonlocal calls
        calls += 1
        await receive()
        raise RuntimeError("commit outcome is uncertain")

    middleware = DocQaLabActionCaptureMiddleware(
        app,
        ledger=ledger,
        observation_permits=_PermitAuthority(),
        trusted_scope=_scope(),
    )
    headers = [
        (b"x-yiyu-lab-ui-action-id", b"ui-action-poison-000001"),
        (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S02-IMPORT-V1"),
        (b"x-yiyu-lab-observation-permit", _PERMIT_TOKEN.encode("ascii")),
    ]
    try:
        asyncio.run(
            _invoke(
                middleware,
                method="POST",
                path="/api/v1/imports",
                headers=headers,
            )
        )
    except RuntimeError as exc:
        assert str(exc) == "commit outcome is uncertain"
    else:
        raise AssertionError("tagged handler error must propagate")

    blocked = asyncio.run(
        _invoke(
            middleware,
            method="POST",
            path="/api/v1/imports",
            headers=headers,
        )
    )
    assert calls == 1
    assert blocked[0]["status"] == 423
    ledger.close()


def test_oversized_tagged_response_poisons_later_mutations(tmp_path: Path) -> None:
    ledger = _make_ledger(tmp_path)

    async def app(scope, receive, send) -> None:
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send(
            {
                "type": "http.response.body",
                "body": b"x" * (4 * 1024 * 1024 + 1),
                "more_body": False,
            }
        )

    middleware = DocQaLabActionCaptureMiddleware(
        app,
        ledger=ledger,
        observation_permits=_PermitAuthority(),
        trusted_scope=_scope(),
    )
    headers = [
        (b"x-yiyu-lab-ui-action-id", b"ui-action-overflow-000001"),
        (b"x-yiyu-lab-stage-id", b"DOCQA-LC-S02-IMPORT-V1"),
        (b"x-yiyu-lab-observation-permit", _PERMIT_TOKEN.encode("ascii")),
    ]
    try:
        asyncio.run(
            _invoke(
                middleware,
                method="POST",
                path="/api/v1/imports",
                headers=headers,
            )
        )
    except RuntimeError as exc:
        assert "缓冲上限" in str(exc)
    else:
        raise AssertionError("oversized tagged response must fail closed")

    blocked = asyncio.run(
        _invoke(
            middleware,
            method="POST",
            path="/api/v1/imports",
            headers=headers,
        )
    )
    assert blocked[0]["status"] == 423
    ledger.close()
