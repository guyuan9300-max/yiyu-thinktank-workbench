from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import urlsplit

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main as app_main
from app.services import data_center_broadcast_jobs as jobs
from app.services import data_center_effect_receipts as receipts
from app.services import data_center_narrative_effect as narrative_effect
from app.services.sandbox_registry import (
    activate_sandbox,
    ensure_organization_sandbox_for_session,
    set_sandbox_setting,
)


NOW = "2026-07-20T12:00:00+00:00"
CLIENT_ID = "client-durable-narrative"
ORG_ID = "org-durable-narrative"
USER_ID = "user-durable-narrative"
SOURCE_ID = "source-durable-narrative"
SECRET = "test-durable-narrative-secret"


def _make_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cloud: Callable[..., Any],
    *,
    with_source: bool = False,
) -> tuple[TestClient, Any]:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    app = app_main.create_app(tmp_path / "data")
    state = app.state.app_state
    workspace = ensure_organization_sandbox_for_session(
        state.db,
        organization_id=ORG_ID,
        organization_name="Durable Narrative Org",
        cloud_api_url="https://durable-narrative.example.test",
        cloud_instance_id="cloud-durable-narrative",
    )
    state.db.execute(
        "UPDATE sandboxes SET identity_state='verified' WHERE id=?",
        (workspace.id,),
    )
    session_user = {
        "id": USER_ID,
        "organizationId": ORG_ID,
        "organizationName": "Durable Narrative Org",
        "email": "durable@example.test",
        "fullName": "Durable User",
        "primaryRole": "admin",
        "accountStatus": "approved",
        "membershipStatus": "approved",
    }
    for key, value in (
        ("cloud_access_token", "test-access"),
        ("cloud_refresh_token", "test-refresh"),
        ("cloud_session_user", json.dumps(session_user)),
        ("cloud_session_user_snapshot", json.dumps(session_user)),
    ):
        set_sandbox_setting(state.db, workspace.id, key, value)
    activate_sandbox(state.db, workspace.id)
    state.db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES(?, ?, 'Durable Narrative Client', 'DNC', '', '', '', 'active', ?, ?)
        """,
        (CLIENT_ID, workspace.id, NOW, NOW),
    )
    if with_source:
        state.db.execute(
            """
            INSERT INTO source_registry(
                source_id, source_type, source_channel, source_owner, client_id,
                project_id, user_id, org_id, sandbox_id, cloud_instance_id,
                source_time, capture_time, visibility_scope, content_hash,
                version_id, prev_version_id, source_role, initial_confidence,
                raw_reference, status, lifecycle_version, created_at, updated_at
            ) VALUES(?, 'workbench_file', 'workbench_upload', ?, ?, 'project-a', ?, ?, ?,
                     'cloud-durable-narrative', ?, ?, 'client', 'hash-v1', 'v1', NULL,
                     'client_official', 0.95, 'doc-a', 'active', 1, ?, ?)
            """,
            (SOURCE_ID, USER_ID, CLIENT_ID, USER_ID, ORG_ID, workspace.id, NOW, NOW, NOW, NOW),
        )

    shared_ids = [SOURCE_ID] if with_source else []
    bundle = SimpleNamespace(
        client_id=CLIENT_ID,
        client_name="Durable Narrative Client",
        client_alias="DNC",
        shared_source_registry_ids=shared_ids,
    )
    dimensions = {
        "essence": {
            "narrative": "Frozen once",
            "confidence": "high",
            "confidenceReason": "test",
            "references": [],
            "dataLayerGap": "",
            "openClarifications": [],
            "structuredTodos": [],
        }
    }
    model_calls: list[int] = []
    monkeypatch.setattr(
        "app.services.narrative_collector.collect_client_fact_bundle",
        lambda *_args, **_kwargs: bundle,
    )
    monkeypatch.setattr(
        "app.services.narrative_generator.generate_narrative_dimensions",
        lambda *_args, **_kwargs: (
            model_calls.append(1) or dimensions,
            0.9,
            "test-model",
        ),
    )
    monkeypatch.setattr(
        "app.services.narrative_generator.compute_data_layer_gaps",
        lambda _bundle: [],
    )
    monkeypatch.setattr(
        "app.services.narrative_generator.bundle_summary_for_debug",
        lambda _bundle: {
            "personCount": 0,
            "timeAnchorCount": 0,
            "moneyAnchorCount": 0,
            "atomicAttrCount": 0,
            "eventLineCount": 0,
            "activityCount": 0,
            "taskCount": 0,
            "documentCount": 0,
        },
    )
    class _Response:
        headers: dict[str, str] = {}

        def __init__(self, payload: Any, status_code: int = 200) -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload, ensure_ascii=False)
            self.content = self.text.encode("utf-8")

        def json(self) -> Any:
            return self._payload

    def transport(method: str, url: str, **kwargs: Any) -> _Response:
        parsed = urlsplit(url)
        assert parsed.scheme == "https"
        assert parsed.netloc == "durable-narrative.example.test"
        clarification_path = (
            f"/api/v1/clients/{CLIENT_ID}/narrative/clarifications"
        )
        if parsed.path == clarification_path:
            assert method == "GET"
            # Durable generation now seals the exact cloud clarification set
            # before model invocation.  These exact-once scenarios have no
            # clarifications; keep their operation/ingest callback focused on
            # the effect protocol while still honoring the new prerequisite.
            return _Response({"clarifications": []})
        expected_path = (
            f"/api/v1/clients/{CLIENT_ID}/narrative/operations/"
            if method == "GET"
            else f"/api/v1/clients/{CLIENT_ID}/narrative/ingest"
        )
        if method == "GET":
            assert parsed.path.startswith(expected_path)
        else:
            assert method == "POST"
            assert parsed.path == expected_path
        try:
            payload = cloud(
                None,
                method,
                parsed.path,
                json_body=kwargs.get("json"),
            )
        except HTTPException as exc:
            return _Response({"detail": exc.detail}, exc.status_code)
        return _Response(payload)

    monkeypatch.setattr(app_main.httpx, "request", transport)
    client = TestClient(app)
    client.__enter__()
    # Lifespan startup may reconcile remembered cloud identity.  Re-establish
    # the verified session after startup so the durable route exercises the
    # real scoped-cloud gate rather than an unverified-workspace rejection.
    state.db.execute(
        "UPDATE sandboxes SET identity_state='verified' WHERE id=?",
        (workspace.id,),
    )
    for key, value in (
        ("cloud_access_token", "test-access"),
        ("cloud_refresh_token", "test-refresh"),
        ("cloud_session_user", json.dumps(session_user)),
        ("cloud_session_user_snapshot", json.dumps(session_user)),
    ):
        set_sandbox_setting(state.db, workspace.id, key, value)
    activate_sandbox(state.db, workspace.id)
    state.data_center_broadcast_dispatcher = SimpleNamespace(
        instance_attestation_secret=SECRET
    )
    return client, model_calls


def _claim(client: TestClient, *, owner: str) -> jobs.LeaseClaim:
    db = client.app.state.app_state.db
    scope = jobs.resolve_scope(
        db,
        client_id=CLIENT_ID,
        source_scope="durable-narrative-test",
        organization_id=ORG_ID,
        sandbox_id=None,
        project_id="project-a",
        input_version="input-v1",
    )
    root, key = jobs.operation_identity(
        scope,
        job_id="durable-narrative-operation",
        idempotency_key="durable-narrative-operation",
    )
    job_id = jobs.branch_job_id(root, "narrative")
    db.run_in_transaction(
        lambda conn: jobs.ensure_job(
            conn,
            job_id=job_id,
            root_job_id=root,
            idempotency_key=key,
            branch="narrative",
            scope=scope,
            checkpoint={"phase": "registered"},
        ),
        mode="IMMEDIATE",
    )
    claim = jobs.claim_job(db, job_id=job_id, lease_owner=owner)
    assert claim is not None
    return claim


def _request(client: TestClient, claim: jobs.LeaseClaim):
    signature = narrative_effect.authority_signature(
        SECRET,
        client_id=CLIENT_ID,
        job_id=claim.job_id,
        lease_owner=claim.lease_owner,
        fencing_token=claim.fencing_token,
        operation_id=claim.job_id,
    )
    return client.post(
        f"/api/v1/clients/{CLIENT_ID}/narrative/regenerate",
        headers={narrative_effect.AUTHORITY_SIGNATURE_HEADER: signature},
        json={
            "operationId": claim.job_id,
            "durableJob": {
                "jobId": claim.job_id,
                "leaseOwner": claim.lease_owner,
                "fencingToken": claim.fencing_token,
            },
        },
    )


def _reclaim(client: TestClient, claim: jobs.LeaseClaim) -> jobs.LeaseClaim:
    db = client.app.state.app_state.db
    assert jobs.fail_job(db, claim, RuntimeError("simulated response loss"))
    replacement = jobs.claim_job(
        db,
        job_id=claim.job_id,
        lease_owner=f"{claim.lease_owner}-restart",
    )
    assert replacement is not None
    return replacement


def _cloud_record(
    operation_id: str,
    ingest_payload: dict[str, Any],
    **overrides: Any,
) -> dict[str, Any]:
    dimensions = [
        {"dimension": dimension, **dict(value)}
        for dimension, value in dict(ingest_payload["dimensions"]).items()
    ]
    record = {
        "id": "cloud-narrative-1",
        "clientId": CLIENT_ID,
        "operationId": operation_id,
        "rev": 1,
        "dimensions": dimensions,
        "overallConfidence": ingest_payload["overallConfidence"],
        "modelName": ingest_payload["modelName"],
        "generator": ingest_payload["generator"],
        **narrative_effect.cloud_receipt_binding(
            client_id=CLIENT_ID,
            operation_id=operation_id,
            ingest_payload=ingest_payload,
        ),
    }
    record.update(overrides)
    return record


def test_cloud_committed_response_loss_reconciles_without_second_model_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    committed: dict[str, Any] = {}

    def cloud(_context: Any, method: str, path: str, **kwargs: Any) -> Any:
        if method == "GET":
            if committed:
                return dict(committed)
            raise HTTPException(status_code=404, detail="not found")
        payload = dict(kwargs["json_body"])
        committed.update(
            _cloud_record(str(payload["operationId"]), payload)
        )
        raise HTTPException(status_code=502, detail="response lost")

    client, model_calls = _make_client(tmp_path, monkeypatch, cloud)
    try:
        claim = _claim(client, owner="pid:99999999:first")
        first = _request(client, claim)
        assert first.status_code == 502, first.text
        replacement = _reclaim(client, claim)
        second = _request(client, replacement)
        assert second.status_code == 200
        assert second.json()["rev"] == 1
        assert len(model_calls) == 1
        receipt = receipts.read_receipt(
            client.app.state.app_state.db, claim.job_id, narrative_effect.EFFECT_STAGE
        )
        assert receipt is not None and receipt.status == "applied"
    finally:
        client.__exit__(None, None, None)


def test_cloud_404_replays_the_identical_frozen_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published: list[dict[str, Any]] = []

    def cloud(_context: Any, method: str, _path: str, **kwargs: Any) -> Any:
        if method == "GET":
            raise HTTPException(status_code=404, detail="not found")
        published.append(dict(kwargs["json_body"]))
        if len(published) == 1:
            raise HTTPException(status_code=502, detail="uncertain")
        payload = dict(kwargs["json_body"])
        return _cloud_record(str(payload["operationId"]), payload)

    client, model_calls = _make_client(tmp_path, monkeypatch, cloud)
    try:
        claim = _claim(client, owner="pid:99999999:first")
        assert _request(client, claim).status_code == 502
        replacement = _reclaim(client, claim)
        assert _request(client, replacement).status_code == 200
        assert published[0] == published[1]
        assert len(model_calls) == 1
    finally:
        client.__exit__(None, None, None)


def test_unstable_cloud_fails_closed_without_model_or_local_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def cloud(_context: Any, _method: str, _path: str, **_kwargs: Any) -> Any:
        raise HTTPException(status_code=503, detail="cloud degraded")

    client, model_calls = _make_client(tmp_path, monkeypatch, cloud)
    try:
        claim = _claim(client, owner="pid:99999999:unstable")
        response = _request(client, claim)
        assert response.status_code == 503
        assert model_calls == []
        db = client.app.state.app_state.db
        assert receipts.read_receipt(db, claim.job_id, narrative_effect.EFFECT_STAGE) is None
        assert db.scalar(
            "SELECT COUNT(*) FROM client_narrative_local_mirror WHERE client_id=?",
            (CLIENT_ID,),
        ) == 0
    finally:
        client.__exit__(None, None, None)


def test_revoked_source_blocks_retry_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    post_count = 0

    def cloud(_context: Any, method: str, _path: str, **_kwargs: Any) -> Any:
        nonlocal post_count
        if method == "GET":
            raise HTTPException(status_code=404, detail="not found")
        post_count += 1
        raise HTTPException(status_code=502, detail="uncertain")

    client, model_calls = _make_client(tmp_path, monkeypatch, cloud, with_source=True)
    try:
        claim = _claim(client, owner="pid:99999999:first")
        assert _request(client, claim).status_code == 502
        db = client.app.state.app_state.db
        db.execute(
            "UPDATE source_registry SET status='revoked', lifecycle_version=2 WHERE source_id=?",
            (SOURCE_ID,),
        )
        replacement = _reclaim(client, claim)
        response = _request(client, replacement)
        assert response.status_code == 409
        assert post_count == 1
        assert len(model_calls) == 1
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize(
    ("status", "lifecycle_version"),
    (("revoked", 2), ("active", 2)),
)
def test_applied_receipt_revalidates_sources_before_returning_frozen_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    lifecycle_version: int,
) -> None:
    post_count = 0

    def cloud(_context: Any, method: str, _path: str, **kwargs: Any) -> Any:
        nonlocal post_count
        if method == "GET":
            raise HTTPException(status_code=404, detail="not found")
        post_count += 1
        payload = dict(kwargs["json_body"])
        return _cloud_record(str(payload["operationId"]), payload)

    client, model_calls = _make_client(tmp_path, monkeypatch, cloud, with_source=True)
    try:
        claim = _claim(client, owner="pid:99999999:applied")
        first = _request(client, claim)
        assert first.status_code == 200, first.text
        db = client.app.state.app_state.db
        receipt = receipts.read_receipt(
            db, claim.job_id, narrative_effect.EFFECT_STAGE
        )
        assert receipt is not None and receipt.status == "applied"

        db.execute(
            "UPDATE source_registry SET status=?, lifecycle_version=? WHERE source_id=?",
            (status, lifecycle_version, SOURCE_ID),
        )
        replay = _request(client, claim)

        assert replay.status_code == 409
        assert "Frozen once" not in replay.text
        assert post_count == 1
        assert len(model_calls) == 1
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize(
    ("field", "wrong_value"),
    (
        ("clientId", "foreign-client"),
        ("operationId", "foreign-operation"),
        ("requestHash", "foreign-request-hash"),
        ("contentHash", "foreign-content-hash"),
    ),
)
def test_cloud_get_receipt_must_match_frozen_identity_and_hashes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    wrong_value: str,
) -> None:
    committed: dict[str, Any] = {}

    def cloud(_context: Any, method: str, _path: str, **kwargs: Any) -> Any:
        if method == "GET":
            if committed:
                return {**committed, field: wrong_value}
            raise HTTPException(status_code=404, detail="not found")
        payload = dict(kwargs["json_body"])
        committed.update(_cloud_record(str(payload["operationId"]), payload))
        raise HTTPException(status_code=502, detail="response lost")

    client, model_calls = _make_client(tmp_path, monkeypatch, cloud)
    try:
        claim = _claim(client, owner="pid:99999999:get-binding")
        assert _request(client, claim).status_code == 502
        replacement = _reclaim(client, claim)
        response = _request(client, replacement)

        assert response.status_code == 409
        receipt = receipts.read_receipt(
            client.app.state.app_state.db,
            claim.job_id,
            narrative_effect.EFFECT_STAGE,
        )
        assert receipt is not None and receipt.status == "prepared"
        assert len(model_calls) == 1
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize(
    ("field", "wrong_value"),
    (
        ("clientId", "foreign-client"),
        ("operationId", "foreign-operation"),
        ("requestHash", "foreign-request-hash"),
        ("contentHash", "foreign-content-hash"),
        ("dimensions", [{"dimension": "essence", "narrative": "foreign"}]),
    ),
)
def test_cloud_post_receipt_must_match_frozen_identity_hashes_and_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    wrong_value: Any,
) -> None:
    def cloud(_context: Any, method: str, _path: str, **kwargs: Any) -> Any:
        if method == "GET":
            raise HTTPException(status_code=404, detail="not found")
        payload = dict(kwargs["json_body"])
        return _cloud_record(
            str(payload["operationId"]),
            payload,
            **{field: wrong_value},
        )

    client, model_calls = _make_client(tmp_path, monkeypatch, cloud)
    try:
        claim = _claim(client, owner="pid:99999999:post-binding")
        response = _request(client, claim)

        assert response.status_code == 409
        receipt = receipts.read_receipt(
            client.app.state.app_state.db,
            claim.job_id,
            narrative_effect.EFFECT_STAGE,
        )
        assert receipt is not None and receipt.status == "prepared"
        assert client.app.state.app_state.db.scalar(
            "SELECT COUNT(*) FROM client_narrative_local_mirror WHERE client_id=?",
            (CLIENT_ID,),
        ) == 0
        assert len(model_calls) == 1
    finally:
        client.__exit__(None, None, None)


def test_generation_time_input_mutation_fails_before_receipt_or_cloud_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    post_count = 0

    def cloud(_context: Any, method: str, _path: str, **_kwargs: Any) -> Any:
        nonlocal post_count
        if method == "GET":
            raise HTTPException(status_code=404, detail="not found")
        post_count += 1
        raise AssertionError("changed generation input must not be published")

    client, _original_model_calls = _make_client(tmp_path, monkeypatch, cloud)
    phase = {"changed": False}
    model_calls: list[int] = []
    dimensions = {
        "essence": {
            "narrative": "must never publish",
            "confidence": "high",
            "confidenceReason": "test",
            "references": [],
            "dataLayerGap": "",
            "openClarifications": [],
            "structuredTodos": [],
        }
    }

    def collector(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            client_id=CLIENT_ID,
            client_name="After mutation" if phase["changed"] else "Before mutation",
            client_alias="DNC",
            business_context=[],
            shared_source_registry_ids=[],
        )

    def generate(*_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], float, str]:
        model_calls.append(1)
        phase["changed"] = True
        return dimensions, 0.9, "test-model"

    monkeypatch.setattr(
        "app.services.narrative_collector.collect_client_fact_bundle", collector
    )
    monkeypatch.setattr(
        "app.services.narrative_generator.generate_narrative_dimensions", generate
    )
    try:
        claim = _claim(client, owner="pid:99999999:generation-mutation")
        response = _request(client, claim)

        assert response.status_code == 409, response.text
        assert model_calls == [1]
        assert post_count == 0
        assert receipts.read_receipt(
            client.app.state.app_state.db,
            claim.job_id,
            narrative_effect.EFFECT_STAGE,
        ) is None
        assert client.app.state.app_state.db.scalar(
            "SELECT COUNT(*) FROM client_narrative_local_mirror WHERE client_id=?",
            (CLIENT_ID,),
        ) == 0
    finally:
        client.__exit__(None, None, None)


def test_local_default_durable_job_fails_before_generation_or_local_mirror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    app = app_main.create_app(tmp_path / "local-data")
    client = TestClient(app)
    client.__enter__()
    try:
        state = client.app.state.app_state
        state.data_center_broadcast_dispatcher = SimpleNamespace(
            instance_attestation_secret=SECRET
        )
        created = client.post(
            "/api/v1/clients",
            json={
                "name": "Local Durable Must Fail Closed",
                "alias": "",
                "domain": "test",
                "type": "internal",
                "intro": "durable offline gate",
                "stage": "active",
            },
        )
        assert created.status_code == 200, created.text
        client_id = str(created.json()["id"])
        model_calls: list[int] = []
        monkeypatch.setattr(
            "app.services.narrative_generator.generate_narrative_dimensions",
            lambda *_args, **_kwargs: model_calls.append(1),
        )
        scope = jobs.resolve_scope(
            state.db,
            client_id=client_id,
            source_scope="local-durable-test",
            organization_id="",
            sandbox_id=None,
            project_id="",
            input_version="input-v1",
        )
        root, key = jobs.operation_identity(
            scope,
            job_id="local-durable-operation",
            idempotency_key="local-durable-operation",
        )
        job_id = jobs.branch_job_id(root, "narrative")
        state.db.run_in_transaction(
            lambda conn: jobs.ensure_job(
                conn,
                job_id=job_id,
                root_job_id=root,
                idempotency_key=key,
                branch="narrative",
                scope=scope,
                checkpoint={"phase": "registered"},
            ),
            mode="IMMEDIATE",
        )
        claim = jobs.claim_job(
            state.db,
            job_id=job_id,
            lease_owner="pid:99999999:local-default",
        )
        assert claim is not None
        signature = narrative_effect.authority_signature(
            SECRET,
            client_id=client_id,
            job_id=job_id,
            lease_owner=claim.lease_owner,
            fencing_token=claim.fencing_token,
            operation_id=job_id,
        )
        response = client.post(
            f"/api/v1/clients/{client_id}/narrative/regenerate",
            headers={narrative_effect.AUTHORITY_SIGNATURE_HEADER: signature},
            json={
                "operationId": job_id,
                "durableJob": {
                    "jobId": job_id,
                    "leaseOwner": claim.lease_owner,
                    "fencingToken": claim.fencing_token,
                },
            },
        )
        assert response.status_code == 503, response.text
        assert model_calls == []
        assert receipts.read_receipt(
            state.db, job_id, narrative_effect.EFFECT_STAGE
        ) is None
        assert state.db.scalar(
            "SELECT COUNT(*) FROM client_narrative_local_mirror WHERE client_id=?",
            (client_id,),
        ) == 0
    finally:
        client.__exit__(None, None, None)
