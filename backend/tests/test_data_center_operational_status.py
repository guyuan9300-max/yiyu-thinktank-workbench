"""Regression coverage for the data-center operational status endpoint."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app


@pytest.mark.integration
def test_operational_status_returns_complete_empty_window_instead_of_500(
    tmp_path: Path,
) -> None:
    """A fresh database has no retried tickets, which is valid operational state."""
    with TestClient(create_app(tmp_path / "data")) as client:
        response = client.get("/api/v1/data-center/operational-status")

    assert response.status_code == 200
    assert response.json() == {
        "fullRegressionVerdict": "unknown",
        "p22StrictPass": False,
        "p23StrictPass": False,
        "rolloutStage": "not_started",
        "rolloutLatestVerdict": "hold",
        "retryAlerts": [],
        "latestSnapshotAt": None,
        "rollbackDrillPass": False,
        "releaseReportVerdict": "unknown",
        "blockingIssues": [],
    }
