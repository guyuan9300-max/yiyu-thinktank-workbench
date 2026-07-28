from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app import main as app_main  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services import local_memory  # noqa: E402
from app.services.sandbox_registry import (  # noqa: E402
    get_active_sandbox_id,
    get_sandbox_setting,
)
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


def _make_client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False)


def _create_verified_workspace(
    client: TestClient,
    *,
    user_id: str,
) -> tuple[str, str]:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": "任务附件事件线边界组织",
            "cloudApiUrl": "https://task-attachment-boundary.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    organization_id = "org_task_attachment_event_line_boundary"
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=organization_id,
        user_id=user_id,
        online=False,
    )
    return sandbox_id, organization_id


def _switch_identity(
    client: TestClient,
    sandbox_id: str,
    organization_id: str,
    *,
    user_id: str,
) -> None:
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=organization_id,
        user_id=user_id,
        online=False,
    )


def _create_client_record(client: TestClient) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": "附件权限分流客户",
            "alias": "",
            "domain": "权限回归",
            "type": "公益组织",
            "intro": "任务附件可以保存，但私密事件线必须独立授权。",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_private_event_line(client: TestClient, client_id: str) -> str:
    state = client.app.state.app_state
    sandbox_id = get_active_sandbox_id(state.db)
    sandbox = state.db.fetchone(
        "SELECT organization_id FROM sandboxes WHERE id = ?",
        (sandbox_id,),
    )
    assert sandbox is not None
    session = json.loads(
        get_sandbox_setting(
            state.db,
            sandbox_id,
            "cloud_session_user_snapshot",
            "{}",
        )
        or "{}"
    )
    actor_id = str(session.get("id") or "")
    event_line_id = f"event_{uuid4().hex}"
    now = datetime.now().isoformat()
    state.db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, cloud_id, name, kind, status,
            primary_client_id, owner_id, created_by_user_id,
            participant_ids_json, visibility_scope, version, sync_status,
            created_at, updated_at
        ) VALUES(?, ?, ?, ?, '仅负责人可写的私密事件线', 'project_line',
                 'active', ?, ?, ?, '[]', 'private', 1, 'synced', ?, ?)
        """,
        (
            event_line_id,
            sandbox_id,
            str(sandbox["organization_id"] or ""),
            event_line_id,
            client_id,
            actor_id,
            actor_id,
            now,
            now,
        ),
    )
    return event_line_id


def _create_task(client: TestClient, client_id: str, event_line_id: str) -> str:
    response = client.post(
        "/api/v1/tasks",
        json={
            "title": "带私密事件线的协作任务",
            "desc": "协作者可以补充任务资料，但不能借任务写入私密事件线。",
            "priority": "normal",
            "listId": "",
            "clientId": client_id,
            "eventLineId": event_line_id,
            "sourceType": "manual",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _accept_task_collaborator(client: TestClient, task_id: str, user_id: str) -> None:
    timestamp = "2026-07-19T12:00:00"
    client.app.state.app_state.db.execute(
        """
        INSERT INTO task_collaborators(
            task_id, user_id, full_name, email, order_index, is_owner,
            inbox_status, created_at, updated_at
        ) VALUES(?, ?, ?, '', 1, 0, 'accepted', ?, ?)
        """,
        (task_id, user_id, user_id, timestamp, timestamp),
    )


def _attachment_upload(client: TestClient, task_id: str) -> Any:
    body = (
        "这是一份长度足够触发后台摘要的任务资料。"
        "它只能进入任务和客户资料层，不能越权进入私密事件线。" * 8
    ).encode("utf-8")
    return client.post(
        f"/api/v1/tasks/{task_id}/attachments",
        files={"file": ("boundary-note.md", body, "text/markdown")},
    )


def test_task_collaborator_upload_does_not_bridge_into_unreadable_private_event_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = "attachment_line_owner"
    collaborator_id = "task_only_collaborator"
    memory_writes: list[tuple[Any, ...]] = []
    quote_writes: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        local_memory,
        "write_event_line_memory",
        lambda *args, **kwargs: memory_writes.append(args),
    )
    monkeypatch.setattr(
        local_memory,
        "save_pending_quotes",
        lambda *args, **kwargs: quote_writes.append(args),
    )

    with _make_client(tmp_path) as client:
        sandbox_id, organization_id = _create_verified_workspace(
            client,
            user_id=owner_id,
        )
        client_id = _create_client_record(client)
        event_line_id = _create_private_event_line(client, client_id)
        task_id = _create_task(client, client_id, event_line_id)
        _accept_task_collaborator(client, task_id, collaborator_id)
        _switch_identity(
            client,
            sandbox_id,
            organization_id,
            user_id=collaborator_id,
        )

        response = _attachment_upload(client, task_id)

        assert response.status_code == 200, response.text
        db = client.app.state.app_state.db
        attachment = db.fetchone(
            """
            SELECT id, client_id, event_line_id, document_id
            FROM task_attachments
            WHERE task_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (task_id,),
        )
        assert attachment is not None
        assert str(attachment["client_id"]) == client_id
        assert str(attachment["document_id"] or "")
        assert attachment["event_line_id"] is None
        assert db.scalar(
            """
            SELECT COUNT(*)
            FROM event_line_activities
            WHERE event_line_id = ? AND source_type = 'attachment'
            """,
            (event_line_id,),
        ) == 0
        assert memory_writes == []
        assert quote_writes == []


class _DeferredThread:
    created: list["_DeferredThread"] = []

    def __init__(
        self,
        group: object | None = None,
        target: Callable[..., Any] | None = None,
        name: str | None = None,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
        *,
        daemon: bool | None = None,
    ) -> None:
        del group, daemon
        self.target = target
        self.name = name
        self.args = args
        self.kwargs = kwargs or {}
        self.created.append(self)

    def start(self) -> None:
        return None

    def is_alive(self) -> bool:
        return False

    def join(self, timeout: float | None = None) -> None:
        del timeout
        return None

    def run_now(self) -> None:
        assert self.target is not None
        self.target(*self.args, **self.kwargs)


@pytest.mark.parametrize("boundary_change", ["permission_revoked", "organization_changed"])
def test_attachment_preprocess_reauthorizes_before_file_ai_or_memory_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary_change: str,
) -> None:
    owner_id = "attachment_async_owner"
    _DeferredThread.created = []

    with _make_client(tmp_path) as client:
        sandbox_id, _organization_id = _create_verified_workspace(
            client,
            user_id=owner_id,
        )
        client_id = _create_client_record(client)
        event_line_id = _create_private_event_line(client, client_id)
        task_id = _create_task(client, client_id, event_line_id)

        # Install the deferred thread only around this route call.  Patching it
        # before TestClient startup would also replace the application's normal
        # background-worker threads and would make this a harness test instead
        # of an attachment-boundary test.
        with monkeypatch.context() as thread_patch:
            thread_patch.setattr(app_main.threading, "Thread", _DeferredThread)
            response = _attachment_upload(client, task_id)
        assert response.status_code == 200, response.text
        preprocess_threads = [
            thread
            for thread in _DeferredThread.created
            if getattr(thread.target, "__name__", "") == "_bg_preprocess_attachment"
        ]
        assert len(preprocess_threads) == 1

        db = client.app.state.app_state.db
        if boundary_change == "permission_revoked":
                db.execute(
                    """
                    UPDATE event_lines
                    SET owner_id = 'replacement_owner',
                        created_by_user_id = 'replacement_owner',
                        participant_ids_json = ?
                    WHERE id = ?
                    """,
                (json.dumps([]), event_line_id),
            )
        else:
            db.execute(
                "UPDATE sandboxes SET organization_id = 'org_identity_changed' WHERE id = ?",
                (sandbox_id,),
            )

        file_reads: list[Path] = []
        ai_health_checks: list[bool] = []
        memory_reads: list[tuple[Any, ...]] = []
        memory_writes: list[tuple[Any, ...]] = []
        quote_extractions: list[tuple[Any, ...]] = []
        quote_writes: list[tuple[Any, ...]] = []

        original_read_text = Path.read_text

        def _tracked_read_text(path: Path, *args: Any, **kwargs: Any) -> str:
            file_reads.append(path)
            return original_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _tracked_read_text)
        monkeypatch.setattr(
            client.app.state.app_state.ai,
            "get_health",
            lambda: ai_health_checks.append(True),
        )
        monkeypatch.setattr(
            local_memory,
            "read_event_line_memory",
            lambda *args, **kwargs: memory_reads.append(args) or "",
        )
        monkeypatch.setattr(
            local_memory,
            "write_event_line_memory",
            lambda *args, **kwargs: memory_writes.append(args),
        )
        monkeypatch.setattr(
            local_memory,
            "extract_quotes_from_text",
            lambda *args, **kwargs: quote_extractions.append(args) or [],
        )
        monkeypatch.setattr(
            local_memory,
            "save_pending_quotes",
            lambda *args, **kwargs: quote_writes.append(args),
        )

        preprocess_threads[0].run_now()

        assert file_reads == []
        assert ai_health_checks == []
        assert memory_reads == []
        assert memory_writes == []
        assert quote_extractions == []
        assert quote_writes == []
