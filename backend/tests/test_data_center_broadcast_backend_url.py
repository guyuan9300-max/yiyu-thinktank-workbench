from __future__ import annotations

import json
import threading
import time
from typing import Any

import pytest

from app.services import data_center_broadcast as broadcast
from app.services.background_work_registry import BackgroundWorkRegistry


class _AtomicL1TestDB:
    @staticmethod
    def run_in_transaction(callback: Any) -> Any:
        return callback(object())


def test_app_owned_non_default_url_reaches_both_http_branches(monkeypatch: Any) -> None:
    """Lab port selection must survive the whole app-owner dispatch path."""

    broadcast.reset_throttle()
    registry = BackgroundWorkRegistry()
    dispatcher = broadcast.DataCenterBroadcastDispatcher(
        registry,
        max_workers=2,
        backend_base_url="http://127.0.0.1:47831/",
    )
    observed: dict[str, str | None] = {}
    both_called = threading.Event()

    monkeypatch.setattr(broadcast, "_enqueue_analysis_job", lambda *_args: None)
    monkeypatch.setattr(broadcast, "_mark_narrative_stale", lambda *_args: None)

    def record_narrative(
        _client_id: str,
        _scope: str,
        backend_base_url: str | None,
    ) -> None:
        observed["narrative"] = backend_base_url
        if len(observed) == 2:
            both_called.set()

    def record_thoughts(
        _client_id: str,
        backend_base_url: str | None,
    ) -> None:
        observed["thoughts"] = backend_base_url
        if len(observed) == 2:
            both_called.set()

    monkeypatch.setattr(broadcast, "_bg_regen_narrative", record_narrative)
    monkeypatch.setattr(broadcast, "_bg_refresh_thoughts", record_thoughts)

    try:
        result = broadcast.broadcast_data_changed(
            _AtomicL1TestDB(),
            object(),
            dispatcher=dispatcher,
            client_id="client-lab-port",
            scope="non_default_port_test",
            sync_portrait=False,
            sync_narrative=True,
            sync_thoughts=True,
            sync_self_verify=False,
        )

        assert both_called.wait(timeout=1.0)
        assert observed == {
            "narrative": "http://127.0.0.1:47831",
            "thoughts": "http://127.0.0.1:47831",
        }
        assert "narrative_regenerate_queued" in result["triggered"]
        assert "thoughts_refresh_queued" in result["triggered"]
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if all(
                task["status"] == "completed"
                for task in dispatcher.snapshot().values()
            ):
                break
            time.sleep(0.005)
    finally:
        registry.stop_and_join(join_timeout_seconds=1.0)


def test_http_branches_fail_closed_without_app_owned_url() -> None:
    for target, args in (
        (broadcast._bg_regen_narrative, ("client-a", "scope-a", None)),
        (broadcast._bg_refresh_thoughts, ("client-a", None)),
    ):
        try:
            target(*args)
        except RuntimeError as exc:
            assert "app-owned backend base URL" in str(exc)
        else:
            raise AssertionError("missing app-owned URL did not fail closed")


def test_narrative_helper_sends_stable_operation_id(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    class _Response:
        headers: dict[str, str] = {}

        def __enter__(self) -> "_Response":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        @staticmethod
        def read() -> bytes:
            return b'{"rev":1,"dimensions":[]}'

    def urlopen(request: Any, *, timeout: float) -> _Response:
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _Response()

    monkeypatch.setattr(
        broadcast,
        "_instance_request_proof",
        lambda _url: ("challenge", "attestation"),
    )
    monkeypatch.setattr(broadcast, "_verify_instance_response", lambda *_args: None)
    monkeypatch.setattr(broadcast.urllib.request, "urlopen", urlopen)

    broadcast._bg_regen_narrative(
        "client-a",
        "document_ingest",
        "http://127.0.0.1:47831",
        "dcb_stable_narrative_job",
    )

    assert captured["payload"] == {
        "trigger": "broadcast_document_ingest",
        "force": True,
        "operationId": "dcb_stable_narrative_job",
    }
    assert captured["timeout"] == 180.0


def test_durable_narrative_does_not_report_local_only_as_completed(
    monkeypatch: Any,
) -> None:
    class _LocalOnlyResponse:
        headers: dict[str, str] = {}

        def __enter__(self) -> "_LocalOnlyResponse":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        @staticmethod
        def read() -> bytes:
            return b'{"rev":-1,"dimensions":[],"_cloudIngestError":"cloud offline"}'

    monkeypatch.setattr(
        broadcast,
        "_instance_request_proof",
        lambda _url: ("challenge", "attestation"),
    )
    monkeypatch.setattr(broadcast, "_verify_instance_response", lambda *_args: None)
    monkeypatch.setattr(
        broadcast.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: _LocalOnlyResponse(),
    )

    with pytest.raises(RuntimeError, match="remote publication not committed"):
        broadcast._bg_regen_narrative(
            "client-a",
            "document_ingest",
            "http://127.0.0.1:47831",
            "dcb_stable_narrative_job",
        )
