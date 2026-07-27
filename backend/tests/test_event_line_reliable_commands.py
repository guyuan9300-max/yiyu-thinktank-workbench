from __future__ import annotations

import os
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

os.environ.setdefault(
    "YIYU_WORKBENCH_DATA_DIR",
    tempfile.mkdtemp(prefix="yiyu-event-line-command-tests-"),
)

from app.main import create_app


def test_task_bootstrap_event_line_route_is_removed(tmp_path: Path) -> None:
    app = create_app(tmp_path / "data")
    with TestClient(app) as client:
        response = client.post("/api/v1/tasks/bootstrap-event-lines")
        assert response.status_code in {404, 405}, response.text


def test_event_line_authority_proxy_routes_are_registered(tmp_path: Path) -> None:
    app = create_app(tmp_path / "data")
    routes = {
        (route.path, method)
        for route in app.routes
        for method in getattr(route, "methods", set())
    }
    assert ("/api/v1/event-lines/{event_line_id}/task-candidates", "GET") in routes
    assert ("/api/v1/event-lines/{event_line_id}/tasks/{task_id}/link", "POST") in routes
    assert ("/api/v1/event-lines/{event_line_id}/tasks/{task_id}/milestone", "PATCH") in routes
