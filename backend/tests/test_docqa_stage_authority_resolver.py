from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from app.services.docqa_stage_authority_receipt import (
    IssuedDocQaStageAuthorityResponse,
)
from app.services.docqa_action_authority_ledger import (
    ActionExchange,
    DocQaActionAuthorityLedger,
)
from app.services.docqa_action_capture_middleware import (
    _authority_refs_from_response,
)
from app.services.lab_runtime_authority import LabRuntimeAuthority
from app.services.working_document_authority import (
    canonical_lifecycle_versions_sha256,
)


def _source_versions(version: int, lifecycle_version: int) -> dict[str, int]:
    return {
        f"source-v{version}": lifecycle_version,
        f"source-v{version}-supporting": lifecycle_version + 10,
    }


class FakeDb:
    def __init__(
        self,
        *,
        client_rows: list[dict[str, object]] | None = None,
        attempt_rows: list[dict[str, object]] | None = None,
        chunk_rows: list[dict[str, object]] | None = None,
        question_rows: list[dict[str, object]] | None = None,
        lifecycle_projection_rows: list[dict[str, object]] | None = None,
        lifecycle_command_rows: dict[str, list[dict[str, object]]] | None = None,
        lifecycle_target_rows: dict[str, list[dict[str, object]]] | None = None,
        lifecycle_effect_rows: dict[str, list[dict[str, object]]] | None = None,
    ) -> None:
        self.client_rows = client_rows or []
        self.attempt_rows = attempt_rows or []
        self.chunk_rows = chunk_rows or []
        self.question_rows = question_rows or []
        self.lifecycle_projection_rows = lifecycle_projection_rows or []
        self.lifecycle_command_rows = lifecycle_command_rows or {}
        self.lifecycle_target_rows = lifecycle_target_rows or {}
        self.lifecycle_effect_rows = lifecycle_effect_rows or {}
        self.transaction_modes: list[str] = []
        self.queries: list[tuple[str, tuple[object, ...]]] = []

    def run_in_transaction(self, callback, mode: str = "IMMEDIATE"):
        self.transaction_modes.append(mode)
        return callback(object())

    def fetchall(self, query: str, params: tuple[object, ...] = ()):
        self.queries.append((query, params))
        if "FROM clients c" in query:
            return self.client_rows
        if "FROM import_activation_attempts attempt" in query:
            hashes = {
                str(value)
                for value in params
                if isinstance(value, str) and len(value) == 64
            }
            if hashes:
                return [
                    row
                    for row in self.attempt_rows
                    if str(row.get("source_content_hash")) in hashes
                ]
            return self.attempt_rows
        if "FROM import_activation_attempts" in query:
            hashes = {
                str(value)
                for value in params
                if isinstance(value, str) and len(value) == 64
            }
            return [
                row
                for row in self.attempt_rows
                if not hashes or str(row.get("source_content_hash")) in hashes
            ]
        if "FROM v2_chunks" in query:
            if params:
                expected = str(params[0])
                matching = [
                    row
                    for row in self.chunk_rows
                    if str(row.get("v2_document_id", expected)) == expected
                ]
                return matching
            return self.chunk_rows
        if "FROM client_analysis_runs run" in query:
            if params:
                return [
                    row
                    for row in self.question_rows
                    if row.get("analysis_run_id") == params[0]
                ]
            return self.question_rows
        if "DOCQA_V1_LIFECYCLE_PROJECTION" in query:
            return self.lifecycle_projection_rows
        if "DOCQA_LIFECYCLE_COMMAND_TARGET" in query:
            return self.lifecycle_target_rows.get(str(params[0]), [])
        if "DOCQA_LIFECYCLE_COMMAND_EFFECTS" in query:
            return self.lifecycle_effect_rows.get(str(params[0]), [])
        if (
            "DOCQA_LIFECYCLE_COMMAND" in query
            or "DOCQA_LINKED_REVOKE_COMMAND" in query
        ):
            return self.lifecycle_command_rows.get(str(params[0]), [])
        raise AssertionError(f"unexpected query: {query}")


class SqliteContractDb:
    """Minimal real SQLite schema that catches drift in production SQL names."""

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.transaction_modes: list[str] = []
        self.conn.executescript(
            """
            CREATE TABLE sandboxes (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                organization_id TEXT,
                local_identity_id TEXT
            );
            CREATE TABLE clients (
                id TEXT PRIMARY KEY,
                sandbox_id TEXT NOT NULL,
                type TEXT NOT NULL,
                stage TEXT NOT NULL
            );
            CREATE TABLE import_activation_attempts (
                attempt_id TEXT PRIMARY KEY,
                import_id TEXT NOT NULL,
                client_id TEXT NOT NULL,
                document_id TEXT NOT NULL,
                organization_id TEXT NOT NULL,
                sandbox_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                generation INTEGER NOT NULL,
                state TEXT NOT NULL,
                source_registry_id TEXT NOT NULL,
                v2_document_id TEXT NOT NULL,
                knowledge_document_id TEXT NOT NULL,
                source_content_hash TEXT NOT NULL
            );
            CREATE TABLE v2_chunks (
                id TEXT PRIMARY KEY,
                v2_document_id TEXT NOT NULL
            );
            """
        )

    def run_in_transaction(self, callback, mode: str = "IMMEDIATE"):
        self.transaction_modes.append(mode)
        self.conn.execute(f"BEGIN {mode}")
        try:
            result = callback(self.conn)
        except Exception:
            self.conn.rollback()
            raise
        self.conn.commit()
        return result

    def fetchall(self, query: str, params: tuple[object, ...] = ()):
        return self.conn.execute(query, params).fetchall()


def _authority(tmp_path: Path) -> LabRuntimeAuthority:
    fixture_root = tmp_path / "fixtures"
    fixture_root.mkdir()
    manifest_path = fixture_root / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "kind": "yiyu.synthetic-fixture-manifest.v1",
                "files": [
                    {
                        "relativePath": "v1.txt",
                        "sha256": (
                            "adb70d0c1ea7126bd5edd493e74e6662a16978bf44f519db7358f68d1d02883f"
                        ),
                        "size": 651,
                    },
                    {
                        "relativePath": "v2.txt",
                        "sha256": (
                            "b38365748cc114833057ae885fb38e04bd9a101b9a0b9dd236f5eb61a4a4cda5"
                        ),
                        "size": 769,
                    },
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return LabRuntimeAuthority(
        experiment_id="cycle004-run004",
        run_namespace="cycle004_run004",
        runtime_run_id="12345678-1234-1234-1234-123456789abc",
        workbench_data_dir=str(tmp_path / "workbench"),
        cloud_data_dir=str(tmp_path / "cloud"),
        evidence_dir=str(tmp_path / "evidence"),
        synthetic_fixture_root=str(fixture_root),
        synthetic_fixture_manifest_path=str(manifest_path),
        synthetic_fixture_manifest_sha256=hashlib.sha256(
            manifest_path.read_bytes()
        ).hexdigest(),
        supervisor_lease_path=str(tmp_path / "lease.json"),
        supervisor_lease_token_sha256="b" * 64,
        external_models_enabled=False,
        locked_domains=("tasks",),
        binding_sha256="c" * 64,
    )


def _fixed_ids(authority: LabRuntimeAuthority) -> tuple[str, str, str, str]:
    token = authority.namespace_token
    return (
        f"client_{token}_fixture",
        f"sbx_{token}_workbench",
        f"org_{token}_authority",
        f"person_{token}_operator",
    )


def _lab_model_boundary(
    authority: LabRuntimeAuthority,
    *,
    user_message_id: str,
    answer_message_id: str,
) -> dict[str, object]:
    client_id, sandbox_id, organization_id, _ = _fixed_ids(authority)
    manifest_sha = "1" * 64
    wire_sha = "2" * 64
    request_sha = "3" * 64
    attempt_sha = "4" * 64
    scope = {
        "clientId": client_id,
        "sandboxId": sandbox_id,
        "organizationId": organization_id,
    }
    return {
        "contractVersion": "yiyu.run004-lab-model-boundary-receipt.v1",
        "runtimeRunId": authority.runtime_run_id,
        "projectionId": answer_message_id,
        "scope": scope,
        "inputManifest": {
            "manifest": {
                "contractVersion": "PROJECTION-INPUT-MANIFEST-RECEIPT-v3",
                "projectionId": answer_message_id,
                "purpose": "source_grounded_answer",
                "scope": scope,
                "prompt": {
                    "messageId": user_message_id,
                    "messageVersion": "5" * 64,
                },
                "readyForProvider": True,
            },
            "manifestSha256": manifest_sha,
        },
        "providerCallBinding": {
            "manifestSha256": manifest_sha,
            "exactRequestSha256": wire_sha,
        },
        "providerRequest": {
            "providerProfileId": "run004-local-deterministic",
            "model": "run004-deterministic-grounded-answer-v1",
            "wireSha256": wire_sha,
            "requestReceiptSha256": request_sha,
        },
        "providerAttempt": {
            "wireSha256": wire_sha,
            "requestReceiptSha256": request_sha,
            "attemptReceiptSha256": attempt_sha,
            "outcome": "complete",
            "streamTerminalState": "complete",
        },
        "transport": "IN_PROCESS_DETERMINISTIC_EXACT_BYTES",
        "externalModelsEnabled": False,
    }


def _install_authority(
    monkeypatch: pytest.MonkeyPatch,
    authority: LabRuntimeAuthority,
) -> None:
    monkeypatch.setenv("YIYU_LAB_MODE", "1")
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_lab_runtime_authority",
        lambda: authority,
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.assert_lab_supervisor_lease",
        lambda current: None,
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_bound_lab_backend_port",
        lambda current: 47943,
    )


def _install_issuer(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    captured: list[object] = []

    def capture(*, request, server_state):
        snapshot = SimpleNamespace(request=request, server_state=server_state)
        captured.append(snapshot)
        return snapshot

    def issue(*, snapshot, api_result):
        assert api_result["outcome"] == snapshot.server_state
        raw = json.dumps(
            {"authorityReceipt": {"stageId": snapshot.request.stage_id}, **api_result},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return IssuedDocQaStageAuthorityResponse(
            receipt={"stageId": snapshot.request.stage_id},
            response_body_raw=raw,
            response_sha256="d" * 64,
        )

    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.capture_docqa_stage_authority_snapshot",
        capture,
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.issue_docqa_stage_authority_response",
        issue,
    )
    return captured


def _client_row(authority: LabRuntimeAuthority) -> dict[str, object]:
    client_id, sandbox_id, organization_id, actor_id = _fixed_ids(authority)
    return {
        "client_id": client_id,
        "client_sandbox_id": sandbox_id,
        "client_type": "synthetic",
        "client_stage": "active",
        "sandbox_id": sandbox_id,
        "sandbox_kind": "organization",
        "sandbox_status": "active",
        "organization_id": organization_id,
        "local_identity_id": actor_id,
    }


def _attempt_row(
    authority: LabRuntimeAuthority,
    *,
    version: int = 1,
) -> dict[str, object]:
    client_id, sandbox_id, organization_id, actor_id = _fixed_ids(authority)
    digest = (
        "adb70d0c1ea7126bd5edd493e74e6662a16978bf44f519db7358f68d1d02883f"
        if version == 1
        else "b38365748cc114833057ae885fb38e04bd9a101b9a0b9dd236f5eb61a4a4cda5"
    )
    return {
        "attempt_id": f"attempt-v{version}",
        "import_id": f"import-v{version}",
        "client_id": client_id,
        "document_id": f"doc-v{version}",
        "organization_id": organization_id,
        "sandbox_id": sandbox_id,
        "actor_id": actor_id,
        "generation": version,
        "state": "committed",
        "source_registry_id": f"source-v{version}",
        "v2_document_id": f"v2-doc-v{version}",
        "knowledge_document_id": f"knowledge-v{version}",
        "source_content_hash": digest,
    }


class FakeActionLedger:
    def __init__(
        self,
        exchange: dict[str, object] | None,
        *,
        chain: list[dict[str, object]] | None = None,
    ) -> None:
        self.exchange = exchange
        self.chain = chain or ([exchange] if exchange is not None else [])
        self.calls: list[tuple[str, str, str]] = []

    def read_api_exchange(
        self,
        runtime_run_id: str,
        chain_id: str,
        api_request_id: str,
    ) -> dict[str, object] | None:
        self.calls.append((runtime_run_id, chain_id, api_request_id))
        for item in self.chain:
            if item.get("api_request_id") == api_request_id:
                return item
        return None

    def read_chain(
        self,
        runtime_run_id: str,
        chain_id: str,
    ) -> list[dict[str, object]]:
        return self.chain

    def verify_chain(
        self,
        runtime_run_id: str,
        chain_id: str,
    ) -> dict[str, object]:
        return {"complete": False}


def _action_exchange(
    authority: LabRuntimeAuthority,
    *,
    api_request_id: str = "lab-api-1234567890abcdef1234567890abcdef",
    import_id: str = "import-v1",
) -> dict[str, object]:
    client_id, sandbox_id, organization_id, actor_id = _fixed_ids(authority)
    return {
        "stage_id": "DOCQA-LC-S02-IMPORT-V1",
        "sequence_no": 2,
        "ui_action_id": "ui-import-v1-0001",
        "api_request_id": api_request_id,
        "method": "POST",
        "canonical_path": "/api/v1/imports",
        "status_code": 200,
        "request_sha256": "a" * 64,
        "response_sha256": "b" * 64,
        "sandbox_id": sandbox_id,
        "organization_id": organization_id,
        "client_id": client_id,
        "actor_id": actor_id,
        "outcome": "accepted",
        "authority_refs_json": json.dumps(
            {"import_id": import_id},
            sort_keys=True,
            separators=(",", ":"),
        ),
        "receipt_hash": "c" * 64,
    }


def _document_receipt(
    authority: LabRuntimeAuthority,
    *,
    version: int,
    lifecycle_version: int,
) -> SimpleNamespace:
    client_id, sandbox_id, organization_id, actor_id = _fixed_ids(authority)
    digest = (
        "adb70d0c1ea7126bd5edd493e74e6662a16978bf44f519db7358f68d1d02883f"
        if version == 1
        else "b38365748cc114833057ae885fb38e04bd9a101b9a0b9dd236f5eb61a4a4cda5"
    )
    return SimpleNamespace(
        clientId=client_id,
        organizationId=organization_id,
        sandboxId=sandbox_id,
        actorId=actor_id,
        documentId=f"doc-v{version}",
        evidenceId=f"chunk-v{version}",
        v2DocumentId=f"v2-doc-v{version}",
        knowledgeDocumentId=f"knowledge-v{version}",
        sourceId=f"source-v{version}",
        sourceContentSha256=digest,
        versionFamilyId="family-docqa",
        versionNumber=version,
        predecessorDocumentId=None if version == 1 else "doc-v1",
        lifecycle="ACTIVE",
        lifecycleVersion=lifecycle_version,
        versionState="CURRENT",
        queryable=True,
        chunkCount=1,
        semanticReady=True,
        activationAttemptId=f"attempt-v{version}",
        activationGeneration=version,
        decision="allow",
        reasonCode="ACTIVE_QUERYABLE",
    )


def _lifecycle_projection_row(
    authority: LabRuntimeAuthority,
    *,
    restored: bool,
) -> dict[str, object]:
    client_id, sandbox_id, organization_id, _ = _fixed_ids(authority)
    return {
        "source_id": "source-v1",
        "org_id": organization_id,
        "sandbox_id": sandbox_id,
        "source_client_id": client_id,
        "content_hash": (
            "adb70d0c1ea7126bd5edd493e74e6662a16978bf44f519db7358f68d1d02883f"
        ),
        "source_status": "active" if restored else "revoked",
        "lifecycle_version": 3 if restored else 2,
        "last_lifecycle_command_id": (
            "restore-command-v1" if restored else "revoke-command-v1"
        ),
        "retention_until": "2099-01-01T00:00:00+00:00",
        "document_id": "doc-v1",
        "document_client_id": client_id,
        "document_status": "active" if restored else "revoked",
        "document_searchable": 1 if restored else 0,
        "v2_document_id": "v2-doc-v1",
        "v2_document_document_id": "doc-v1",
        "v2_client_id": client_id,
        "v2_status": "active" if restored else "revoked",
        "v2_searchable": 1 if restored else 0,
        "knowledge_document_id": "knowledge-v1",
        "knowledge_document_document_id": "doc-v1",
        "knowledge_client_id": client_id,
        "knowledge_status": "current",
        "vector_status": "chunk_indexed",
        "version_family_id": "family-docqa",
        "version_number": 1,
    }


def _lifecycle_command_row(
    authority: LabRuntimeAuthority,
    *,
    command_type: str,
) -> dict[str, object]:
    client_id, sandbox_id, organization_id, actor_id = _fixed_ids(authority)
    command_id = f"{command_type}-command-v1"
    target_id = "doc-v1" if command_type == "revoke" else "revoke-command-v1"
    return {
        "command_id": command_id,
        "command_type": command_type,
        "target_kind": "document" if command_type == "revoke" else "revoke_command",
        "target_id": target_id,
        "actor_id": actor_id,
        "organization_id": organization_id,
        "sandbox_id": sandbox_id,
        "client_id": client_id,
        "request_hash": "d" * 64,
        "reason": f"docqa_{command_type}",
        "state": "completed",
        "receipt_json": json.dumps(
            {
                "command_id": command_id,
                "command_type": command_type,
                "state": "completed",
                "source_ids": ["source-v1"],
                "lifecycle_versions": {
                    "source-v1": 2 if command_type == "revoke" else 3
                },
                "retention_until": "2099-01-01T00:00:00+00:00",
                "file_manifest": [],
            },
            sort_keys=True,
        ),
        "error_code": None,
        "completed_at": "2026-07-23T00:00:00+00:00",
    }


def _lifecycle_target_row(*, command_type: str) -> dict[str, object]:
    return {
        "command_id": f"{command_type}-command-v1",
        "source_id": "source-v1",
        "target_kind": "document" if command_type == "revoke" else "revoke_command",
        "target_id": "doc-v1" if command_type == "revoke" else "revoke-command-v1",
        "expected_lifecycle_version": 1 if command_type == "revoke" else 2,
        "prior_status": "active" if command_type == "revoke" else "revoked",
    }


def _lifecycle_effect_row(*, command_type: str) -> dict[str, object]:
    return {
        "effect_id": f"effect-{command_type}-v1",
        "command_id": f"{command_type}-command-v1",
        "effect_type": "file_move" if command_type == "revoke" else "restore_file_move",
        "effect_key": f"fixture-{command_type}-path",
        "state": "completed",
        "attempts": 1,
        "detail_json": json.dumps({"checksum_sha256": "e" * 64}),
        "last_error": None,
        "completed_at": "2026-07-23T00:00:01+00:00",
    }


def _lifecycle_db(
    authority: LabRuntimeAuthority,
    *,
    restored: bool,
) -> FakeDb:
    commands = {
        "revoke-command-v1": [
            _lifecycle_command_row(authority, command_type="revoke")
        ]
    }
    targets = {
        "revoke-command-v1": [_lifecycle_target_row(command_type="revoke")]
    }
    effects = {
        "revoke-command-v1": [_lifecycle_effect_row(command_type="revoke")]
    }
    if restored:
        commands["restore-command-v1"] = [
            _lifecycle_command_row(authority, command_type="restore")
        ]
        targets["restore-command-v1"] = [
            _lifecycle_target_row(command_type="restore")
        ]
        effects["restore-command-v1"] = [
            _lifecycle_effect_row(command_type="restore")
        ]
    return FakeDb(
        attempt_rows=[_attempt_row(authority, version=1)],
        chunk_rows=[{"id": "chunk-v1"}],
        lifecycle_projection_rows=[
            _lifecycle_projection_row(authority, restored=restored)
        ],
        lifecycle_command_rows=commands,
        lifecycle_target_rows=targets,
        lifecycle_effect_rows=effects,
    )


def _lifecycle_exchange(
    authority: LabRuntimeAuthority,
    *,
    stage: int,
    request_id: str,
) -> dict[str, object]:
    client_id, _, _, _ = _fixed_ids(authority)
    contracts = {
        8: (
            "DOCQA-LC-S08-OPEN-V1-CITATION",
            "GET",
            f"/api/v1/clients/{client_id}/documents/doc-v1/authorized-content",
            {
                "document_id": "doc-v1",
                "evidence_id": "chunk-v1",
                "answer_message_id": "answer-message-v1",
                "citation_id": "citation-v1",
            },
        ),
        10: (
            "DOCQA-LC-S10-CONFIRM-V1-REVOKE",
            "DELETE",
            f"/api/v1/clients/{client_id}/documents/doc-v1",
            {},
        ),
        12: (
            "DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1",
            "GET",
            f"/api/v1/clients/{client_id}/documents/recoverable",
            {},
        ),
        13: (
            "DOCQA-LC-S13-RESTORE-V1",
            "POST",
            f"/api/v1/clients/{client_id}/documents/doc-v1/restore",
            {},
        ),
    }
    stage_id, method, path, refs = contracts[stage]
    return _stage_exchange(
        authority,
        stage_id=stage_id,
        sequence_no=stage,
        api_request_id=request_id,
        method=method,
        canonical_path=path,
        authority_refs=refs,
    )


def test_client_open_is_issued_from_one_deferred_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    db = FakeDb(client_rows=[_client_row(authority)])

    issued = resolve_docqa_stage_authority_response(
        db,
        stage_id="DOCQA-LC-S01-OPEN-CLIENT",
        api_request_id="req-client-open-0001",
    )

    assert db.transaction_modes == ["DEFERRED"]
    assert issued.response_body_raw
    state = captured[0].server_state
    assert state["document"] is None
    assert state["facts"] == {
        "receiptKind": "CLIENT_OPEN",
        "scopeResolved": True,
        "clientVisible": True,
    }


def test_s02_proves_command_acceptance_without_claiming_final_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    request_id = "lab-api-1234567890abcdef1234567890abcdef"
    ledger = FakeActionLedger(_action_exchange(authority))

    resolve_docqa_stage_authority_response(
        FakeDb(),
        stage_id="DOCQA-LC-S02-IMPORT-V1",
        api_request_id=request_id,
        action_ledger=ledger,
    )

    state = captured[0].server_state
    assert state["commandId"] == "import-v1"
    assert state["document"] is None
    assert state["facts"]["commandAccepted"] is True
    assert state["facts"]["dedupSkipped"] is False
    assert state["facts"]["importedCountClaimedAsFinal"] is False
    assert state["facts"]["processedCountClaimedAsFinal"] is False
    assert ledger.calls == [
        (
            authority.runtime_run_id,
            "cycle004-run004-docqa-lifecycle",
            request_id,
        )
    ]


def test_real_sqlite_column_contract_supports_scope_and_activation_queries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    client_id, sandbox_id, organization_id, actor_id = _fixed_ids(authority)
    db = SqliteContractDb()
    db.conn.execute(
        "INSERT INTO sandboxes VALUES(?, 'organization', 'active', ?, ?)",
        (sandbox_id, organization_id, actor_id),
    )
    db.conn.execute(
        "INSERT INTO clients VALUES(?, ?, 'synthetic', 'active')",
        (client_id, sandbox_id),
    )
    attempt = _attempt_row(authority, version=1)
    db.conn.execute(
        """
        INSERT INTO import_activation_attempts VALUES(
            :attempt_id, :import_id, :client_id, :document_id, :organization_id,
            :sandbox_id, :actor_id, :generation, :state,
            :source_registry_id, :v2_document_id, :knowledge_document_id,
            :source_content_hash
        )
        """,
        attempt,
    )
    db.conn.execute(
        "INSERT INTO v2_chunks VALUES('chunk-v1', 'v2-doc-v1')"
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_document_authority_receipt",
        lambda *_args, **_kwargs: _document_receipt(
            authority,
            version=1,
            lifecycle_version=1,
        ),
    )

    resolve_docqa_stage_authority_response(
        db,
        stage_id="DOCQA-LC-S01-OPEN-CLIENT",
        api_request_id="req-real-sql-scope-0001",
    )
    resolve_docqa_stage_authority_response(
        db,
        stage_id="DOCQA-LC-S03-WAIT-V1-ACTIVE",
        api_request_id="lab-observe-activation-v1",
        causal_api_request_id="lab-api-1234567890abcdef1234567890abcdef",
        action_ledger=FakeActionLedger(_action_exchange(authority)),
    )

    assert db.transaction_modes == ["DEFERRED", "DEFERRED"]


def test_s09_revoke_preflight_requires_current_v1_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_document_authority_receipt",
        lambda *_args, **_kwargs: _document_receipt(
            authority, version=1, lifecycle_version=1
        ),
    )
    resolve_docqa_stage_authority_response(
        FakeDb(
            attempt_rows=[_attempt_row(authority, version=1)],
            chunk_rows=[{"id": "chunk-v1"}],
        ),
        stage_id="DOCQA-LC-S09-REQUEST-V1-REVOKE",
        api_request_id="request-revoke-preflight-v1",
    )

    assert captured[0].server_state["facts"] == {
        "receiptKind": "V1_REVOKE_REQUEST",
        "preflightEligible": True,
        "targetSourceId": "source-v1",
    }


@pytest.mark.parametrize(
    ("stage_id", "stage_no", "request_id", "receipt_kind"),
    [
        (
            "DOCQA-LC-S10-CONFIRM-V1-REVOKE",
            10,
            "request-confirm-revoke-v1",
            "V1_REVOKE_COMMAND",
        ),
        (
            "DOCQA-LC-S12-OPEN-TRASH-AND-LOCATE-V1",
            12,
            "request-open-trash-v1",
            "V1_TRASH_LOCATE",
        ),
    ],
)
def test_s10_and_s12_bind_exact_action_and_revoked_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage_id: str,
    stage_no: int,
    request_id: str,
    receipt_kind: str,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    exchange = _lifecycle_exchange(
        authority,
        stage=stage_no,
        request_id=request_id,
    )
    resolve_docqa_stage_authority_response(
        _lifecycle_db(authority, restored=False),
        stage_id=stage_id,
        api_request_id=request_id,
        action_ledger=FakeActionLedger(exchange),
    )

    state = captured[0].server_state
    assert state["commandId"] == "revoke-command-v1"
    assert state["document"]["lifecycle"] == "REVOKED"
    assert state["document"]["lifecycleVersion"] == 2
    assert state["document"]["queryable"] is False
    assert state["facts"]["receiptKind"] == receipt_kind


def test_s11_binds_s10_and_the_unique_prior_s08_citation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    s10_id = "request-confirm-revoke-v1"
    chain = [
        _lifecycle_exchange(
            authority,
            stage=8,
            request_id="request-open-citation-v1",
        ),
        _lifecycle_exchange(authority, stage=10, request_id=s10_id),
    ]
    resolve_docqa_stage_authority_response(
        _lifecycle_db(authority, restored=False),
        stage_id="DOCQA-LC-S11-VERIFY-OLD-CITATION-DISABLED",
        api_request_id="request-observe-revoked-citation",
        causal_api_request_id=s10_id,
        action_ledger=FakeActionLedger(None, chain=chain),
    )

    state = captured[0].server_state
    assert state["answerMessageId"] == "answer-message-v1"
    assert state["facts"]["citationDisabled"] is True
    assert state["facts"]["disabledReason"] == "SOURCE_REVOKED"


def test_s13_and_s14_bind_restore_to_revoked_predecessor_and_same_active_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    restore_id = "request-restore-v1-document"
    exchange = _lifecycle_exchange(authority, stage=13, request_id=restore_id)
    ledger = FakeActionLedger(exchange)
    db = _lifecycle_db(authority, restored=True)

    resolve_docqa_stage_authority_response(
        db,
        stage_id="DOCQA-LC-S13-RESTORE-V1",
        api_request_id=restore_id,
        action_ledger=ledger,
    )
    s13 = captured[-1].server_state
    assert s13["commandId"] == "restore-command-v1"
    assert s13["document"]["lifecycle"] == "REVOKED"
    assert s13["document"]["lifecycleVersion"] == 2
    assert s13["facts"]["targetDocumentId"] == "doc-v1"

    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_document_authority_receipt",
        lambda *_args, **_kwargs: _document_receipt(
            authority, version=1, lifecycle_version=3
        ),
    )
    resolve_docqa_stage_authority_response(
        db,
        stage_id="DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE",
        api_request_id="request-observe-restored-v1",
        causal_api_request_id=restore_id,
        action_ledger=ledger,
    )
    s14 = captured[-1].server_state
    assert s14["commandId"] == "restore-command-v1"
    assert s14["document"]["lifecycle"] == "ACTIVE"
    assert s14["document"]["lifecycleVersion"] == 3


@pytest.mark.parametrize(
    ("stage_id", "api_request_id", "causal_api_request_id"),
    [
        (
            "DOCQA-LC-S11-VERIFY-OLD-CITATION-DISABLED",
            "request-observe-revoked-citation",
            None,
        ),
        (
            "DOCQA-LC-S14-WAIT-RESTORED-V1-ACTIVE",
            "request-observe-restored-v1",
            "request-observe-restored-v1",
        ),
    ],
)
def test_s11_and_s14_fail_closed_without_distinct_causal_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage_id: str,
    api_request_id: str,
    causal_api_request_id: str | None,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            _lifecycle_db(authority, restored=stage_id.endswith("ACTIVE")),
            stage_id=stage_id,
            api_request_id=api_request_id,
            causal_api_request_id=causal_api_request_id,
            action_ledger=FakeActionLedger(None),
        )
    assert error.value.code == "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE"


def test_s10_rejects_completed_action_when_lifecycle_effect_is_not_completed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    db = _lifecycle_db(authority, restored=False)
    db.lifecycle_effect_rows["revoke-command-v1"][0]["state"] = "pending"
    request_id = "request-confirm-revoke-v1"
    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            db,
            stage_id="DOCQA-LC-S10-CONFIRM-V1-REVOKE",
            api_request_id=request_id,
            action_ledger=FakeActionLedger(
                _lifecycle_exchange(authority, stage=10, request_id=request_id)
            ),
        )
    assert error.value.code == "DOCQA_STAGE_LIFECYCLE_COMMAND_INVALID"


@pytest.mark.parametrize(
    ("stage_id", "version", "lifecycle_version"),
    [
        ("DOCQA-LC-S03-WAIT-V1-ACTIVE", 1, 1),
    ],
)
def test_activation_checkpoints_use_exact_fixture_attempt_and_document_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage_id: str,
    version: int,
    lifecycle_version: int,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    db = FakeDb(
        attempt_rows=[_attempt_row(authority, version=version)],
        chunk_rows=[{"id": f"chunk-v{version}"}],
    )
    seen: dict[str, object] = {}

    def require_receipt(_db, **kwargs):
        seen.update(kwargs)
        return _document_receipt(
            authority,
            version=version,
            lifecycle_version=lifecycle_version,
        )

    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_document_authority_receipt",
        require_receipt,
    )
    action_ledger = (
        FakeActionLedger(_action_exchange(authority))
        if stage_id == "DOCQA-LC-S03-WAIT-V1-ACTIVE"
        else None
    )

    issued = resolve_docqa_stage_authority_response(
        db,
        stage_id=stage_id,
        api_request_id=(
            "lab-observe-activation-v1"
            if stage_id == "DOCQA-LC-S03-WAIT-V1-ACTIVE"
            else f"req-activation-v{version}-{lifecycle_version}"
        ),
        causal_api_request_id=(
            "lab-api-1234567890abcdef1234567890abcdef"
            if stage_id == "DOCQA-LC-S03-WAIT-V1-ACTIVE"
            else None
        ),
        action_ledger=action_ledger,
    )

    assert issued.response_body_raw
    assert db.transaction_modes == ["DEFERRED"]
    assert seen["document_id"] == f"doc-v{version}"
    assert seen["evidence_id"] == f"chunk-v{version}"
    assert seen["expected_version_number"] == version
    state = captured[0].server_state
    if stage_id == "DOCQA-LC-S03-WAIT-V1-ACTIVE":
        assert state["commandId"] == "import-v1"
        assert captured[0].request.api_request_id == "lab-observe-activation-v1"
        assert action_ledger is not None
        assert action_ledger.calls == [
            (
                authority.runtime_run_id,
                "cycle004-run004-docqa-lifecycle",
                "lab-api-1234567890abcdef1234567890abcdef",
            )
        ]
    assert state["document"]["versionNumber"] == version
    assert state["document"]["lifecycleVersion"] == lifecycle_version
    assert state["facts"]["projectionCount"] == 1
    assert state["facts"]["readyEmpty"] is False
    assert state["facts"]["jobCompletedOnly"] is False


def _stage_exchange(
    authority: LabRuntimeAuthority,
    *,
    stage_id: str,
    sequence_no: int,
    api_request_id: str,
    method: str,
    canonical_path: str,
    authority_refs: dict[str, str],
) -> dict[str, object]:
    client_id, sandbox_id, organization_id, actor_id = _fixed_ids(authority)
    return {
        "stage_id": stage_id,
        "sequence_no": sequence_no,
        "ui_action_id": f"ui-action-{sequence_no:02d}",
        "api_request_id": api_request_id,
        "method": method,
        "canonical_path": canonical_path,
        "status_code": 200,
        "request_sha256": "a" * 64,
        "response_sha256": "b" * 64,
        "sandbox_id": sandbox_id,
        "organization_id": organization_id,
        "client_id": client_id,
        "actor_id": actor_id,
        "outcome": "accepted",
        "authority_refs_json": json.dumps(
            authority_refs,
            sort_keys=True,
            separators=(",", ":"),
        ),
        "receipt_hash": "c" * 64,
    }


def _question_refs(*, document_id: str = "doc-v1") -> dict[str, str]:
    return {
        "document_id": document_id,
        "thread_id": "thread-v1-question",
        "user_message_id": "message-v1-user",
        "answer_message_id": "message-v1-answer",
        "analysis_run_id": "analysis-v1-question",
    }


def _question_row(
    *,
    document_id: str = "doc-v1",
    completed: bool,
    with_citation: bool = True,
) -> dict[str, object]:
    evidence = (
        [
            {
                "id": "citation-v1-answer",
                "documentId": document_id,
                "chunkId": "chunk-v1",
            }
        ]
        if with_citation
        else []
    )
    working = {
        "decision": "accepted",
        "executionAllowed": True,
        "requestedIds": [document_id],
        "acceptedIds": [document_id],
        "rejectedItems": [],
    }
    return {
        "analysis_run_id": "analysis-v1-question",
        "client_id": "",
        "thread_id": "thread-v1-question",
        "user_message_id": "message-v1-user",
        "assistant_message_id": "message-v1-answer",
        "question": "请只依据合成 V1 资料回答。",
        "analysis_status": "completed" if completed else "queued",
        "long_answer_status": "ready" if completed else "pending",
        "user_role": "user",
        "user_content": "请只依据合成 V1 资料回答。",
        "user_status": "success",
        "answer_role": "assistant",
        "answer_content": "这是有权威引用的非空回答。" if completed else "",
        "answer_status": "success" if completed else "loading",
        "evidence_json": json.dumps(evidence, ensure_ascii=False),
        "retrieval_summary_json": json.dumps(
            {"workingDocumentReceipt": working},
            ensure_ascii=False,
        ),
    }


def _purpose_receipt(
    authority: LabRuntimeAuthority,
    *,
    purpose: str,
    representation: str,
    answer_message_id: str | None = None,
    citation_id: str | None = None,
    lifecycle: str = "ACTIVE",
) -> SimpleNamespace:
    values = vars(
        _document_receipt(authority, version=1, lifecycle_version=1)
    ).copy()
    values.update(
        {
            "purpose": purpose,
            "representation": representation,
            "evidenceId": (
                "chunk-v1" if representation == "evidence_chunk" else None
            ),
            "answerMessageId": answer_message_id,
            "citationId": citation_id,
            "lifecycle": lifecycle,
        }
    )
    return SimpleNamespace(**values)


def _v1_db(
    authority: LabRuntimeAuthority,
    *,
    completed: bool,
    with_citation: bool = True,
    document_id: str = "doc-v1",
) -> FakeDb:
    row = _question_row(
        document_id=document_id,
        completed=completed,
        with_citation=with_citation,
    )
    row["client_id"] = _fixed_ids(authority)[0]
    retrieval = json.loads(str(row["retrieval_summary_json"]))
    retrieval["labModelBoundary"] = _lab_model_boundary(
        authority,
        user_message_id=str(row["user_message_id"]),
        answer_message_id=str(row["assistant_message_id"]),
    )
    row["retrieval_summary_json"] = json.dumps(retrieval, ensure_ascii=False)
    return FakeDb(
        attempt_rows=[_attempt_row(authority, version=1)],
        chunk_rows=[{"id": "chunk-v1"}],
        question_rows=[row],
    )


def _install_stage_receipts(
    monkeypatch: pytest.MonkeyPatch,
    authority: LabRuntimeAuthority,
    *,
    lifecycle: str = "ACTIVE",
) -> None:
    def require_receipt(_db, **kwargs):
        purpose = kwargs["purpose"]
        if purpose == "document_qa":
            receipt = _document_receipt(
                authority,
                version=1,
                lifecycle_version=1,
            )
            receipt.lifecycle = lifecycle
            return receipt
        if purpose == "original_open":
            return _purpose_receipt(
                authority,
                purpose="original_open",
                representation="original_bytes",
                lifecycle=lifecycle,
            )
        return _purpose_receipt(
            authority,
            purpose="citation",
            representation="evidence_chunk",
            answer_message_id=kwargs["answer_message_id"],
            citation_id=kwargs["citation_id"],
            lifecycle=lifecycle,
        )

    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_document_authority_receipt",
        require_receipt,
    )


def test_s04_binds_original_open_to_same_active_v1_document(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    _install_stage_receipts(monkeypatch, authority)
    client_id = _fixed_ids(authority)[0]
    request_id = "lab-api-open-original-v1"
    exchange = _stage_exchange(
        authority,
        stage_id="DOCQA-LC-S04-OPEN-V1-ORIGINAL",
        sequence_no=4,
        api_request_id=request_id,
        method="GET",
        canonical_path=(
            f"/api/v1/clients/{client_id}/documents/doc-v1/authorized-content"
        ),
        authority_refs={"document_id": "doc-v1"},
    )

    resolve_docqa_stage_authority_response(
        _v1_db(authority, completed=False),
        stage_id="DOCQA-LC-S04-OPEN-V1-ORIGINAL",
        api_request_id=request_id,
        action_ledger=FakeActionLedger(exchange),
    )

    state = captured[0].server_state
    assert state["document"]["documentId"] == "doc-v1"
    assert state["facts"]["originalOpenEligible"] is True
    assert state["facts"]["actionResponseSha256"] == "b" * 64


def test_s06_only_proves_exact_question_was_accepted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    _install_stage_receipts(monkeypatch, authority)
    client_id = _fixed_ids(authority)[0]
    request_id = "lab-api-send-question-v1"
    exchange = _stage_exchange(
        authority,
        stage_id="DOCQA-LC-S06-SEND-V1-QUESTION",
        sequence_no=6,
        api_request_id=request_id,
        method="POST",
        canonical_path=f"/api/v1/clients/{client_id}/workspace/chat/start",
        authority_refs=_question_refs(),
    )

    resolve_docqa_stage_authority_response(
        _v1_db(authority, completed=False),
        stage_id="DOCQA-LC-S06-SEND-V1-QUESTION",
        api_request_id=request_id,
        action_ledger=FakeActionLedger(exchange),
    )

    state = captured[0].server_state
    assert state["facts"]["questionAccepted"] is True
    assert state["facts"]["answerSuccessClaimed"] is False
    assert state["answerMessageId"] == "message-v1-answer"


def test_s07_requires_completed_nonempty_answer_and_authoritative_citation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    _install_stage_receipts(monkeypatch, authority)
    client_id = _fixed_ids(authority)[0]
    question_request_id = "lab-api-send-question-v1"
    exchange = _stage_exchange(
        authority,
        stage_id="DOCQA-LC-S06-SEND-V1-QUESTION",
        sequence_no=6,
        api_request_id=question_request_id,
        method="POST",
        canonical_path=f"/api/v1/clients/{client_id}/workspace/chat/start",
        authority_refs=_question_refs(),
    )

    resolve_docqa_stage_authority_response(
        _v1_db(authority, completed=True),
        stage_id="DOCQA-LC-S07-VERIFY-V1-ANSWER",
        api_request_id="lab-observe-answer-v1",
        causal_api_request_id=question_request_id,
        action_ledger=FakeActionLedger(exchange),
    )

    state = captured[0].server_state
    assert state["facts"]["answerPublished"] is True
    assert state["facts"]["answerNonEmpty"] is True
    assert state["facts"]["citationId"] == "citation-v1-answer"
    assert state["facts"]["modelBoundary"]["wireSha256"] == "2" * 64


@pytest.mark.parametrize("tamper", ["missing", "wrong_scope", "request_drift"])
def test_s07_rejects_missing_or_drifted_live_model_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper: str,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    _install_stage_receipts(monkeypatch, authority)
    client_id = _fixed_ids(authority)[0]
    question_request_id = "lab-api-send-question-v1"
    exchange = _stage_exchange(
        authority,
        stage_id="DOCQA-LC-S06-SEND-V1-QUESTION",
        sequence_no=6,
        api_request_id=question_request_id,
        method="POST",
        canonical_path=f"/api/v1/clients/{client_id}/workspace/chat/start",
        authority_refs=_question_refs(),
    )
    db = _v1_db(authority, completed=True)
    retrieval = json.loads(str(db.question_rows[0]["retrieval_summary_json"]))
    if tamper == "missing":
        del retrieval["labModelBoundary"]
    elif tamper == "wrong_scope":
        retrieval["labModelBoundary"]["scope"]["clientId"] = "client_foreign"
    else:
        retrieval["labModelBoundary"]["providerAttempt"]["wireSha256"] = "9" * 64
    db.question_rows[0]["retrieval_summary_json"] = json.dumps(retrieval)

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            db,
            stage_id="DOCQA-LC-S07-VERIFY-V1-ANSWER",
            api_request_id="lab-observe-answer-v1",
            causal_api_request_id=question_request_id,
            action_ledger=FakeActionLedger(exchange),
        )

    assert error.value.code == "DOCQA_STAGE_MODEL_BOUNDARY_NOT_AUTHORITATIVE"


def test_s08_binds_opened_citation_to_exact_s06_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    _install_stage_receipts(monkeypatch, authority)
    client_id = _fixed_ids(authority)[0]
    question_request_id = "lab-api-send-question-v1"
    question_exchange = _stage_exchange(
        authority,
        stage_id="DOCQA-LC-S06-SEND-V1-QUESTION",
        sequence_no=6,
        api_request_id=question_request_id,
        method="POST",
        canonical_path=f"/api/v1/clients/{client_id}/workspace/chat/start",
        authority_refs=_question_refs(),
    )
    citation_request_id = "lab-api-open-citation-v1"
    citation_exchange = _stage_exchange(
        authority,
        stage_id="DOCQA-LC-S08-OPEN-V1-CITATION",
        sequence_no=8,
        api_request_id=citation_request_id,
        method="GET",
        canonical_path=(
            f"/api/v1/clients/{client_id}/documents/doc-v1/authorized-content"
        ),
        authority_refs={
            "document_id": "doc-v1",
            "answer_message_id": "message-v1-answer",
            "citation_id": "citation-v1-answer",
            "evidence_id": "chunk-v1",
        },
    )

    resolve_docqa_stage_authority_response(
        _v1_db(authority, completed=True),
        stage_id="DOCQA-LC-S08-OPEN-V1-CITATION",
        api_request_id=citation_request_id,
        action_ledger=FakeActionLedger(
            citation_exchange,
            chain=[question_exchange, citation_exchange],
        ),
    )

    state = captured[0].server_state
    assert state["facts"]["citationOpenEligible"] is True
    assert state["facts"]["questionApiRequestId"] == question_request_id


@pytest.mark.parametrize(
    "causal_api_request_id",
    [None, "lab-observe-answer-v1"],
)
def test_s07_rejects_missing_or_current_observation_as_s06_predecessor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    causal_api_request_id: str | None,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            FakeDb(),
            stage_id="DOCQA-LC-S07-VERIFY-V1-ANSWER",
            api_request_id="lab-observe-answer-v1",
            causal_api_request_id=causal_api_request_id,
            action_ledger=FakeActionLedger(None),
        )

    assert error.value.code == "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE"


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("wrong_document", "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE"),
        ("revoked_source", "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE"),
        ("no_citation", "DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE"),
        ("background_request", "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE"),
        ("wrong_predecessor", "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE"),
        ("bad_response_hash", "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE"),
    ],
)
def test_v1_question_answer_chain_fails_closed_on_causal_breaks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_code: str,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    _install_stage_receipts(
        monkeypatch,
        authority,
        lifecycle="REVOKED" if case == "revoked_source" else "ACTIVE",
    )
    client_id = _fixed_ids(authority)[0]
    refs = _question_refs(
        document_id="doc-wrong" if case == "wrong_document" else "doc-v1"
    )
    exchange = _stage_exchange(
        authority,
        stage_id=(
            "DOCQA-LC-S04-OPEN-V1-ORIGINAL"
            if case == "background_request"
            else "DOCQA-LC-S06-SEND-V1-QUESTION"
        ),
        sequence_no=6,
        api_request_id="lab-api-send-question-v1",
        method="POST",
        canonical_path=f"/api/v1/clients/{client_id}/workspace/chat/start",
        authority_refs=refs,
    )
    if case == "bad_response_hash":
        exchange["response_sha256"] = "not-a-sha"
    causal_id = (
        "lab-api-missing-predecessor"
        if case == "wrong_predecessor"
        else "lab-api-send-question-v1"
    )

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            _v1_db(
                authority,
                completed=True,
                with_citation=case != "no_citation",
            ),
            stage_id="DOCQA-LC-S07-VERIFY-V1-ANSWER",
            api_request_id="lab-observe-answer-v1",
            causal_api_request_id=causal_id,
            action_ledger=FakeActionLedger(exchange),
        )

    assert error.value.code == expected_code


@pytest.mark.parametrize(
    ("stage_id", "sequence_no", "version", "lifecycle_version", "receipt_kind"),
    [
        ("DOCQA-LC-S05-ATTACH-V1", 5, 1, 1, "V1_ATTACH"),
        (
            "DOCQA-LC-S15-ATTACH-RESTORED-V1",
            15,
            1,
            3,
            "V1_RESTORED_ATTACH",
        ),
        ("DOCQA-LC-S22-ATTACH-V2", 22, 2, 1, "V2_ATTACH"),
    ],
)
def test_attach_stages_require_exact_persisted_server_authorization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage_id: str,
    sequence_no: int,
    version: int,
    lifecycle_version: int,
    receipt_kind: str,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    _install_versioned_receipts(
        monkeypatch,
        authority,
        version=version,
        lifecycle_version=lifecycle_version,
    )
    client_id = _fixed_ids(authority)[0]
    request_id = f"lab-api-attach-v{version}-{sequence_no}"
    attach_exchange = _stage_exchange(
        authority,
        stage_id=stage_id,
        sequence_no=sequence_no,
        api_request_id=request_id,
        method="POST",
        canonical_path=(
            f"/api/v1/clients/{client_id}/workspace/"
            "working-documents/authorize"
        ),
        authority_refs={
            "document_id": f"doc-v{version}",
            "scope_hash": "a" * 64,
            "authority_hash": "b" * 64,
            "source_versions_hash": canonical_lifecycle_versions_sha256(
                _source_versions(version, lifecycle_version)
            ),
        },
    )
    chain = [attach_exchange]
    if version == 2:
        chain.insert(0, _v2_import_exchange(authority))

    resolve_docqa_stage_authority_response(
        _versioned_db(authority, version=version),
        stage_id=stage_id,
        api_request_id=request_id,
        action_ledger=FakeActionLedger(attach_exchange, chain=chain),
    )

    state = captured[0].server_state
    assert state["document"]["documentId"] == f"doc-v{version}"
    assert state["document"]["lifecycleVersion"] == lifecycle_version
    assert state["facts"] == {
        "receiptKind": receipt_kind,
        "workingDocumentAccepted": True,
        "acceptedDocumentId": f"doc-v{version}",
    }


@pytest.mark.parametrize(
    ("mutated_ref", "expected_code"),
    [
        (("document_id", "doc-wrong"), "DOCQA_STAGE_WORKING_DOCUMENT_NOT_AUTHORIZED"),
        (
            ("source_versions_hash", "c" * 64),
            "DOCQA_STAGE_WORKING_DOCUMENT_NOT_AUTHORIZED",
        ),
        (("scope_hash", "not-a-hash"), "DOCQA_STAGE_WORKING_DOCUMENT_NOT_AUTHORIZED"),
    ],
)
def test_attach_stage_fails_closed_on_mutated_authority_refs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutated_ref: tuple[str, str],
    expected_code: str,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    _install_versioned_receipts(
        monkeypatch,
        authority,
        version=1,
        lifecycle_version=1,
    )
    refs = {
        "document_id": "doc-v1",
        "scope_hash": "a" * 64,
        "authority_hash": "b" * 64,
        "source_versions_hash": canonical_lifecycle_versions_sha256(
            _source_versions(1, 1)
        ),
    }
    refs[mutated_ref[0]] = mutated_ref[1]
    client_id = _fixed_ids(authority)[0]
    exchange = _stage_exchange(
        authority,
        stage_id="DOCQA-LC-S05-ATTACH-V1",
        sequence_no=5,
        api_request_id="lab-api-attach-negative-v1",
        method="POST",
        canonical_path=(
            f"/api/v1/clients/{client_id}/workspace/"
            "working-documents/authorize"
        ),
        authority_refs=refs,
    )

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            _versioned_db(authority, version=1),
            stage_id="DOCQA-LC-S05-ATTACH-V1",
            api_request_id="lab-api-attach-negative-v1",
            action_ledger=FakeActionLedger(exchange),
        )

    assert error.value.code == expected_code


def test_attach_endpoint_receipt_flows_through_real_ledger_and_resolver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the real source-map semantics across the complete evidence seam."""

    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    _install_versioned_receipts(
        monkeypatch,
        authority,
        version=1,
        lifecycle_version=1,
    )
    document_id = "document-v1-integration"

    def require_document_receipt(_db, **kwargs):
        receipt = _document_receipt(
            authority,
            version=1,
            lifecycle_version=1,
        )
        receipt.documentId = document_id
        receipt.purpose = kwargs["purpose"]
        receipt.representation = kwargs["representation"]
        return receipt

    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_document_authority_receipt",
        require_document_receipt,
    )
    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_active_queryable_document",
        lambda _db, **kwargs: SimpleNamespace(
            document_id=document_id,
            version_number=1,
            source_versions=_source_versions(1, 1),
        ),
    )
    client_id, sandbox_id, organization_id, actor_id = _fixed_ids(authority)
    business_dir = tmp_path / "business"
    business_dir.mkdir()
    business_db_path = business_dir / "app.db"
    business_db_path.touch()
    ledger = DocQaActionAuthorityLedger(
        Path(authority.evidence_dir),
        business_db_path=business_db_path,
    )
    source_versions = _source_versions(1, 1)
    endpoint_payload = {
        "contractVersion": "working-document-receipt-v1",
        "decision": "accepted",
        "executionAllowed": True,
        "requestedIds": [document_id],
        "acceptedIds": [document_id],
        "rejectedItems": [],
        "scopeHash": "a" * 64,
        "authorityHash": "b" * 64,
        "lifecycleVersions": source_versions,
    }
    attach_refs = _authority_refs_from_response(
        stage_id="DOCQA-LC-S05-ATTACH-V1",
        response_status=200,
        response_body=json.dumps(endpoint_payload).encode("utf-8"),
        response_body_overflow=False,
    )
    assert set(source_versions).isdisjoint({document_id})
    assert attach_refs["source_versions_hash"] == (
        canonical_lifecycle_versions_sha256(source_versions)
    )

    def append(
        *,
        stage_id: str,
        sequence_no: int,
        api_request_id: str,
        method: str,
        canonical_path: str,
        refs: dict[str, str],
    ) -> None:
        ledger.append(
            ActionExchange(
                runtime_run_id=authority.runtime_run_id,
                chain_id="cycle004-run004-docqa-lifecycle",
                stage_id=stage_id,
                sequence_no=sequence_no,
                ui_action_id=f"ui-action-{sequence_no:02d}-integration",
                api_request_id=api_request_id,
                method=method,
                canonical_path=canonical_path,
                status_code=200,
                request_sha256="a" * 64,
                response_sha256="b" * 64,
                sandbox_id=sandbox_id,
                organization_id=organization_id,
                client_id=client_id,
                actor_id=actor_id,
                outcome="accepted",
                authority_refs=refs,
            )
        )

    try:
        append(
            stage_id="DOCQA-LC-S02-IMPORT-V1",
            sequence_no=2,
            api_request_id="lab-api-import-v1-integration",
            method="POST",
            canonical_path="/api/v1/imports",
            refs={"import_id": "import-v1"},
        )
        append(
            stage_id="DOCQA-LC-S04-OPEN-V1-ORIGINAL",
            sequence_no=4,
            api_request_id="lab-api-open-v1-integration",
            method="GET",
            canonical_path=(
                f"/api/v1/clients/{client_id}/documents/{document_id}/"
                "authorized-content"
            ),
            refs={"document_id": document_id},
        )
        attach_request_id = "lab-api-attach-v1-integration"
        append(
            stage_id="DOCQA-LC-S05-ATTACH-V1",
            sequence_no=5,
            api_request_id=attach_request_id,
            method="POST",
            canonical_path=(
                f"/api/v1/clients/{client_id}/workspace/"
                "working-documents/authorize"
            ),
            refs=attach_refs,
        )

        versioned_db = _versioned_db(authority, version=1)
        versioned_db.attempt_rows[0]["document_id"] = document_id
        resolve_docqa_stage_authority_response(
            versioned_db,
            stage_id="DOCQA-LC-S05-ATTACH-V1",
            api_request_id=attach_request_id,
            action_ledger=ledger,
        )
        assert ledger.verify_chain(
            authority.runtime_run_id,
            "cycle004-run004-docqa-lifecycle",
        )["recordCount"] == 3
    finally:
        ledger.close()


def _versioned_question_refs(version: int) -> dict[str, str]:
    return {
        "document_id": f"doc-v{version}",
        "thread_id": f"thread-v{version}-question",
        "user_message_id": f"message-v{version}-user",
        "answer_message_id": f"message-v{version}-answer",
        "analysis_run_id": f"analysis-v{version}-question",
    }


def _versioned_question_row(
    authority: LabRuntimeAuthority,
    *,
    version: int,
    include_predecessor_citation: bool = False,
) -> dict[str, object]:
    refs = _versioned_question_refs(version)
    citations = [
        {
            "id": f"citation-v{version}-answer",
            "documentId": f"doc-v{version}",
            "chunkId": f"chunk-v{version}",
        }
    ]
    if include_predecessor_citation:
        citations.append(
            {
                "id": "citation-v1-leaked",
                "documentId": "doc-v1",
                "chunkId": "chunk-v1",
            }
        )
    working = {
        "decision": "accepted",
        "executionAllowed": True,
        "requestedIds": [f"doc-v{version}"],
        "acceptedIds": [f"doc-v{version}"],
        "rejectedItems": [],
    }
    return {
        "analysis_run_id": refs["analysis_run_id"],
        "client_id": _fixed_ids(authority)[0],
        "thread_id": refs["thread_id"],
        "user_message_id": refs["user_message_id"],
        "assistant_message_id": refs["answer_message_id"],
        "question": f"请只依据合成 V{version} 资料回答。",
        "analysis_status": "completed",
        "long_answer_status": "ready",
        "user_role": "user",
        "user_content": f"请只依据合成 V{version} 资料回答。",
        "user_status": "success",
        "answer_role": "assistant",
        "answer_content": f"这是只引用 V{version} 当前版本的非空回答。",
        "answer_status": "success",
        "evidence_json": json.dumps(citations, ensure_ascii=False),
        "retrieval_summary_json": json.dumps(
            {
                "workingDocumentReceipt": working,
                "labModelBoundary": _lab_model_boundary(
                    authority,
                    user_message_id=refs["user_message_id"],
                    answer_message_id=refs["answer_message_id"],
                ),
            },
            ensure_ascii=False,
        ),
    }


def _versioned_db(
    authority: LabRuntimeAuthority,
    *,
    version: int,
    include_predecessor_citation: bool = False,
    dedup_swallowed: bool = False,
) -> FakeDb:
    attempts = [_attempt_row(authority, version=1)]
    chunks = [{"id": "chunk-v1", "v2_document_id": "v2-doc-v1"}]
    if version == 2:
        current = _attempt_row(authority, version=2)
        if dedup_swallowed:
            current.update(
                {
                    "document_id": "doc-v1",
                    "source_registry_id": "source-v1",
                    "v2_document_id": "v2-doc-v1",
                    "knowledge_document_id": "knowledge-v1",
                }
            )
        attempts.append(current)
        if not dedup_swallowed:
            chunks.append(
                {
                    "id": "chunk-v2",
                    "v2_document_id": "v2-doc-v2",
                }
            )
    return FakeDb(
        attempt_rows=attempts,
        chunk_rows=chunks,
        question_rows=[
            _versioned_question_row(
                authority,
                version=version,
                include_predecessor_citation=include_predecessor_citation,
            )
        ],
    )


def _install_versioned_receipts(
    monkeypatch: pytest.MonkeyPatch,
    authority: LabRuntimeAuthority,
    *,
    version: int,
    lifecycle_version: int,
    lifecycle: str = "ACTIVE",
    wrong_predecessor: bool = False,
    wrong_version: bool = False,
    dedup_swallowed: bool = False,
) -> None:
    def require_receipt(_db, **kwargs):
        receipt = _document_receipt(
            authority,
            version=version,
            lifecycle_version=lifecycle_version,
        )
        receipt.lifecycle = lifecycle
        if wrong_predecessor:
            receipt.predecessorDocumentId = "doc-unrelated"
        if wrong_version:
            receipt.versionNumber = version + 1
        if dedup_swallowed:
            receipt.documentId = "doc-v1"
            receipt.sourceId = "source-v1"
            receipt.v2DocumentId = "v2-doc-v1"
            receipt.knowledgeDocumentId = "knowledge-v1"
            receipt.predecessorDocumentId = "doc-v1"
        purpose = kwargs["purpose"]
        if purpose == "document_qa":
            return receipt
        receipt.purpose = purpose
        receipt.representation = kwargs["representation"]
        receipt.evidenceId = (
            f"chunk-v{version}"
            if kwargs["representation"] == "evidence_chunk"
            else None
        )
        receipt.answerMessageId = kwargs.get("answer_message_id")
        receipt.citationId = kwargs.get("citation_id")
        return receipt

    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_document_authority_receipt",
        require_receipt,
    )

    def require_active(_db, **kwargs):
        assert kwargs["document_id"] == f"doc-v{version}"
        assert kwargs["expected_version_number"] == version
        return SimpleNamespace(
            document_id=f"doc-v{version}",
            version_number=version,
            source_versions=_source_versions(version, lifecycle_version),
        )

    monkeypatch.setattr(
        "app.services.docqa_stage_authority_resolver.require_active_queryable_document",
        require_active,
    )


def _question_exchange_for_version(
    authority: LabRuntimeAuthority,
    *,
    version: int,
) -> dict[str, object]:
    client_id = _fixed_ids(authority)[0]
    stage = 16 if version == 1 else 23
    stage_id = (
        "DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION"
        if version == 1
        else "DOCQA-LC-S23-SEND-V2-QUESTION"
    )
    return _stage_exchange(
        authority,
        stage_id=stage_id,
        sequence_no=stage,
        api_request_id=f"lab-api-question-v{version}",
        method="POST",
        canonical_path=f"/api/v1/clients/{client_id}/workspace/chat/start",
        authority_refs=_versioned_question_refs(version),
    )


def _v2_import_exchange(
    authority: LabRuntimeAuthority,
) -> dict[str, object]:
    return _stage_exchange(
        authority,
        stage_id="DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2",
        sequence_no=20,
        api_request_id="lab-api-import-v2",
        method="POST",
        canonical_path="/api/v1/imports",
        authority_refs={"import_id": "import-v2"},
    )


@pytest.mark.parametrize(
    ("stage_id", "version", "expected_receipt_kind"),
    [
        (
            "DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION",
            1,
            "V1_RESTORED_QUESTION",
        ),
        (
            "DOCQA-LC-S17-VERIFY-RESTORED-V1-ANSWER",
            1,
            "V1_RESTORED_ANSWER",
        ),
        ("DOCQA-LC-S23-SEND-V2-QUESTION", 2, "V2_QUESTION"),
        ("DOCQA-LC-S24-VERIFY-V2-ANSWER", 2, "V2_ANSWER"),
    ],
)
def test_versioned_question_and_answer_stages_bind_exact_current_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage_id: str,
    version: int,
    expected_receipt_kind: str,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    _install_versioned_receipts(
        monkeypatch,
        authority,
        version=version,
        lifecycle_version=3 if version == 1 else 1,
    )
    question_exchange = _question_exchange_for_version(
        authority,
        version=version,
    )
    is_answer = "-VERIFY-" in stage_id
    resolve_docqa_stage_authority_response(
        _versioned_db(authority, version=version),
        stage_id=stage_id,
        api_request_id=(
            f"lab-api-answer-observation-v{version}"
            if is_answer
            else f"lab-api-question-v{version}"
        ),
        causal_api_request_id=(
            f"lab-api-question-v{version}" if is_answer else None
        ),
        action_ledger=FakeActionLedger(
            question_exchange,
            chain=(
                [_v2_import_exchange(authority), question_exchange]
                if version == 2
                else [question_exchange]
            ),
        ),
    )

    state = captured[-1].server_state
    assert state["facts"]["receiptKind"] == expected_receipt_kind
    assert state["document"]["versionNumber"] == version
    if is_answer:
        assert state["facts"]["answerState"] == "final"
        assert state["facts"]["citedDocumentId"] == f"doc-v{version}"


@pytest.mark.parametrize(
    ("stage_id", "version", "sequence_no", "receipt_kind"),
    [
        (
            "DOCQA-LC-S18-OPEN-RESTORED-V1-CITATION",
            1,
            18,
            "V1_RESTORED_CITATION_OPEN",
        ),
        (
            "DOCQA-LC-S25-OPEN-V2-CITATION",
            2,
            25,
            "V2_CITATION_OPEN",
        ),
    ],
)
def test_versioned_citation_open_uses_same_answer_document_and_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage_id: str,
    version: int,
    sequence_no: int,
    receipt_kind: str,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    _install_versioned_receipts(
        monkeypatch,
        authority,
        version=version,
        lifecycle_version=3 if version == 1 else 1,
    )
    client_id = _fixed_ids(authority)[0]
    question_exchange = _question_exchange_for_version(
        authority,
        version=version,
    )
    citation_exchange = _stage_exchange(
        authority,
        stage_id=stage_id,
        sequence_no=sequence_no,
        api_request_id=f"lab-api-citation-v{version}",
        method="GET",
        canonical_path=(
            f"/api/v1/clients/{client_id}/documents/doc-v{version}"
            "/authorized-content"
        ),
        authority_refs={
            "document_id": f"doc-v{version}",
            "evidence_id": f"chunk-v{version}",
            "answer_message_id": f"message-v{version}-answer",
            "citation_id": f"citation-v{version}-answer",
        },
    )
    resolve_docqa_stage_authority_response(
        _versioned_db(authority, version=version),
        stage_id=stage_id,
        api_request_id=f"lab-api-citation-v{version}",
        action_ledger=FakeActionLedger(
            citation_exchange,
            chain=(
                [
                    _v2_import_exchange(authority),
                    question_exchange,
                    citation_exchange,
                ]
                if version == 2
                else [question_exchange, citation_exchange]
            ),
        ),
    )

    facts = captured[-1].server_state["facts"]
    assert facts["receiptKind"] == receipt_kind
    assert facts["openedDocumentId"] == f"doc-v{version}"
    assert facts["openedEvidenceId"] == f"chunk-v{version}"
    if version == 2:
        assert facts["predecessorMatched"] is False


@pytest.mark.parametrize(
    ("stage_id", "version", "sequence_no", "receipt_kind"),
    [
        (
            "DOCQA-LC-S19-OPEN-RESTORED-V1-ORIGINAL",
            1,
            19,
            "V1_RESTORED_ORIGINAL_OPEN",
        ),
        (
            "DOCQA-LC-S26-OPEN-V2-ORIGINAL",
            2,
            26,
            "V2_ORIGINAL_OPEN",
        ),
    ],
)
def test_versioned_original_open_is_exact_document_and_content_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage_id: str,
    version: int,
    sequence_no: int,
    receipt_kind: str,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    _install_versioned_receipts(
        monkeypatch,
        authority,
        version=version,
        lifecycle_version=3 if version == 1 else 1,
    )
    client_id = _fixed_ids(authority)[0]
    exchange = _stage_exchange(
        authority,
        stage_id=stage_id,
        sequence_no=sequence_no,
        api_request_id=f"lab-api-original-v{version}",
        method="GET",
        canonical_path=(
            f"/api/v1/clients/{client_id}/documents/doc-v{version}"
            "/authorized-content"
        ),
        authority_refs={"document_id": f"doc-v{version}"},
    )
    resolve_docqa_stage_authority_response(
        _versioned_db(authority, version=version),
        stage_id=stage_id,
        api_request_id=f"lab-api-original-v{version}",
        action_ledger=FakeActionLedger(
            exchange,
            chain=(
                [_v2_import_exchange(authority), exchange]
                if version == 2
                else [exchange]
            ),
        ),
    )

    facts = captured[-1].server_state["facts"]
    assert facts["receiptKind"] == receipt_kind
    assert facts["openedDocumentId"] == f"doc-v{version}"
    assert facts["openedContentSha256"] == (
        "adb70d0c1ea7126bd5edd493e74e6662a16978bf44f519db7358f68d1d02883f"
        if version == 1
        else "b38365748cc114833057ae885fb38e04bd9a101b9a0b9dd236f5eb61a4a4cda5"
    )


def test_s20_and_s21_prove_command_then_independent_v2_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    captured = _install_issuer(monkeypatch)
    _install_versioned_receipts(
        monkeypatch,
        authority,
        version=2,
        lifecycle_version=1,
    )
    import_exchange = _v2_import_exchange(authority)
    ledger = FakeActionLedger(import_exchange)

    resolve_docqa_stage_authority_response(
        _versioned_db(authority, version=1),
        stage_id="DOCQA-LC-S20-IMPORT-SAME-NAME-CHANGED-V2",
        api_request_id="lab-api-import-v2",
        action_ledger=ledger,
    )
    command_facts = captured[-1].server_state["facts"]
    assert command_facts["dedupSkipped"] is False
    assert command_facts["importedCountClaimedAsFinal"] is False
    assert command_facts["predecessorDocumentId"] == "doc-v1"

    resolve_docqa_stage_authority_response(
        _versioned_db(authority, version=2),
        stage_id="DOCQA-LC-S21-WAIT-V2-ACTIVE",
        api_request_id="lab-api-observe-v2",
        causal_api_request_id="lab-api-import-v2",
        action_ledger=ledger,
    )
    activation = captured[-1].server_state
    assert activation["facts"]["receiptKind"] == "V2_ACTIVATION"
    assert activation["document"]["documentId"] == "doc-v2"
    assert activation["document"]["predecessorDocumentId"] == "doc-v1"
    assert activation["facts"]["readyEmpty"] is False


@pytest.mark.parametrize(
    ("case", "stage_id", "expected_codes"),
    [
        (
            "wrong_predecessor",
            "DOCQA-LC-S21-WAIT-V2-ACTIVE",
            {"DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE"},
        ),
        (
            "wrong_version",
            "DOCQA-LC-S23-SEND-V2-QUESTION",
            {"DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE"},
        ),
        (
            "wrong_stable_id",
            "DOCQA-LC-S23-SEND-V2-QUESTION",
            {"DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE"},
        ),
        (
            "revoked",
            "DOCQA-LC-S23-SEND-V2-QUESTION",
            {"DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE"},
        ),
        (
            "v2_refs_v1",
            "DOCQA-LC-S24-VERIFY-V2-ANSWER",
            {"DOCQA_STAGE_ANSWER_NOT_AUTHORITATIVE"},
        ),
        (
            "dedup_swallowed",
            "DOCQA-LC-S21-WAIT-V2-ACTIVE",
            {
                "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE",
                "DOCQA_STAGE_FIXTURE_DOCUMENT_AMBIGUOUS",
                "DOCQA_STAGE_DOCUMENT_NOT_AUTHORITATIVE",
            },
        ),
    ],
)
def test_v2_chain_fails_closed_on_version_lifecycle_and_dedup_conflicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    stage_id: str,
    expected_codes: set[str],
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    _install_versioned_receipts(
        monkeypatch,
        authority,
        version=2,
        lifecycle_version=1,
        lifecycle="REVOKED" if case == "revoked" else "ACTIVE",
        wrong_predecessor=case == "wrong_predecessor",
        wrong_version=case == "wrong_version",
        dedup_swallowed=case == "dedup_swallowed",
    )
    question_exchange = _question_exchange_for_version(authority, version=2)
    if case == "wrong_stable_id":
        refs = _versioned_question_refs(2)
        refs["document_id"] = "doc-v1"
        question_exchange["authority_refs_json"] = json.dumps(
            refs,
            sort_keys=True,
            separators=(",", ":"),
        )
    import_exchange = _v2_import_exchange(authority)
    is_activation = stage_id == "DOCQA-LC-S21-WAIT-V2-ACTIVE"
    ledger_exchange = import_exchange if is_activation else question_exchange
    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            _versioned_db(
                authority,
                version=2,
                include_predecessor_citation=case == "v2_refs_v1",
                dedup_swallowed=case == "dedup_swallowed",
            ),
            stage_id=stage_id,
            api_request_id=(
                "lab-api-observe-v2"
                if is_activation
                else (
                    "lab-api-answer-observation-v2"
                    if "-VERIFY-" in stage_id
                    else "lab-api-question-v2"
                )
            ),
            causal_api_request_id=(
                "lab-api-import-v2"
                if is_activation
                else (
                    "lab-api-question-v2" if "-VERIFY-" in stage_id else None
                )
            ),
            action_ledger=FakeActionLedger(
                ledger_exchange,
                chain=(
                    [import_exchange]
                    if is_activation
                    else [import_exchange, question_exchange]
                ),
            ),
        )

    assert error.value.code in expected_codes


def test_versioned_stage_rejects_response_digest_chain_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    class DigestDriftLedger(FakeActionLedger):
        def verify_chain(self, runtime_run_id: str, chain_id: str):
            raise ValueError("response digest no longer matches persisted receipt")

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    _install_versioned_receipts(
        monkeypatch,
        authority,
        version=1,
        lifecycle_version=3,
    )
    exchange = _question_exchange_for_version(authority, version=1)
    # The altered digest still has the right shape, so only recomputing the
    # server chain—not a regex check—can reject the tampered response.
    exchange["response_sha256"] = "f" * 64

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            _versioned_db(authority, version=1),
            stage_id="DOCQA-LC-S16-SEND-RESTORED-V1-QUESTION",
            api_request_id="lab-api-question-v1",
            action_ledger=DigestDriftLedger(exchange),
        )

    assert (
        error.value.code
        == "DOCQA_STAGE_ACTION_EXCHANGE_NOT_AUTHORITATIVE"
    )


def test_v2_question_cannot_skip_s20_s21_lineage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.docqa_stage_authority_resolver import (
        DocQaStageAuthorityResolutionError,
        resolve_docqa_stage_authority_response,
    )

    authority = _authority(tmp_path)
    _install_authority(monkeypatch, authority)
    _install_issuer(monkeypatch)
    _install_versioned_receipts(
        monkeypatch,
        authority,
        version=2,
        lifecycle_version=1,
    )
    question_exchange = _question_exchange_for_version(authority, version=2)

    with pytest.raises(DocQaStageAuthorityResolutionError) as error:
        resolve_docqa_stage_authority_response(
            _versioned_db(authority, version=2),
            stage_id="DOCQA-LC-S23-SEND-V2-QUESTION",
            api_request_id="lab-api-question-v2",
            action_ledger=FakeActionLedger(question_exchange),
        )

    assert (
        error.value.code
        == "DOCQA_STAGE_PREDECESSOR_NOT_AUTHORITATIVE"
    )
