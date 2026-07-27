from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.main import create_app  # noqa: E402
from app.modules.client.fact_view import ClientFactView  # noqa: E402
from app.services.event_line_access import EventLineAccessPolicy  # noqa: E402
from tests.verified_workspace import bind_verified_organization_identity  # noqa: E402


SANDBOX_ID = "sandbox-client-fact-access"
ORGANIZATION_ID = "org-client-fact-access"
VIEWER_ID = "user-viewer"
OTHER_ID = "user-other"
CLIENT_ID = "client-access"
NOW = "2026-07-19T12:00:00+00:00"


def _memory_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE sandboxes (
            id TEXT PRIMARY KEY,
            organization_id TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE clients (
            id TEXT PRIMARY KEY,
            sandbox_id TEXT NOT NULL,
            stage TEXT NOT NULL DEFAULT 'active'
        );
        CREATE TABLE event_lines (
            id TEXT PRIMARY KEY,
            sandbox_id TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'custom',
            status TEXT NOT NULL DEFAULT 'active',
            stage TEXT,
            summary TEXT,
            intent TEXT,
            current_blocker TEXT,
            recent_decision TEXT,
            next_step TEXT,
            evidence_count INTEGER NOT NULL DEFAULT 0,
            owner_id TEXT,
            owner_name TEXT,
            primary_client_id TEXT,
            primary_client_name TEXT,
            participant_ids_json TEXT NOT NULL DEFAULT '[]',
            visibility_scope TEXT NOT NULL DEFAULT 'project_public',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            sandbox_id TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            client_id TEXT,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            status TEXT NOT NULL,
            priority TEXT NOT NULL,
            progress_status TEXT NOT NULL DEFAULT 'todo',
            owner_id TEXT,
            owner_name TEXT NOT NULL DEFAULT '',
            creator_id TEXT NOT NULL DEFAULT '',
            deadline_at TEXT,
            due_date TEXT,
            scheduled_start_at TEXT,
            completed_at TEXT,
            event_line_id TEXT,
            business_category TEXT,
            current_blocker TEXT,
            next_action TEXT,
            recent_decision TEXT,
            evidence_count INTEGER NOT NULL DEFAULT 0,
            source_type TEXT NOT NULL DEFAULT 'manual',
            source_id TEXT,
            scope_mode TEXT NOT NULL DEFAULT 'COLLAB_SHARED',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE task_collaborators (
            task_id TEXT NOT NULL,
            organization_id TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL,
            full_name TEXT NOT NULL DEFAULT '',
            is_owner INTEGER NOT NULL DEFAULT 0,
            inbox_status TEXT NOT NULL DEFAULT 'pending',
            PRIMARY KEY(task_id, user_id)
        );
        INSERT INTO sandboxes(id, organization_id)
        VALUES('sandbox-client-fact-access', 'org-client-fact-access');
        INSERT INTO clients(id, sandbox_id, stage)
        VALUES('client-access', 'sandbox-client-fact-access', 'active');
        """
    )
    return conn


def _insert_event_line(
    conn: sqlite3.Connection,
    event_line_id: str,
    *,
    visibility: str,
    owner_id: str,
    participants: str = "[]",
    status: str = "active",
    organization_id: str = ORGANIZATION_ID,
) -> None:
    conn.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, kind, status,
            owner_id, primary_client_id, participant_ids_json,
            visibility_scope, created_at, updated_at
        ) VALUES(?, ?, ?, ?, 'custom', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_line_id,
            SANDBOX_ID,
            organization_id,
            event_line_id,
            status,
            owner_id,
            CLIENT_ID,
            participants,
            visibility,
            NOW,
            NOW,
        ),
    )


def _insert_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    owner_id: str,
    creator_id: str,
    scope_mode: str = "OWNER_PRIVATE",
    status: str = "todo",
    organization_id: str = ORGANIZATION_ID,
) -> None:
    conn.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, client_id, title, description,
            status, priority, progress_status, owner_id, owner_name, creator_id,
            scope_mode, source_type, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, 'normal', 'todo', ?, ?, ?, ?, 'manual', ?, ?)
        """,
        (
            task_id,
            SANDBOX_ID,
            organization_id,
            CLIENT_ID,
            task_id,
            f"secret:{task_id}",
            status,
            owner_id,
            owner_id,
            creator_id,
            scope_mode,
            NOW,
            NOW,
        ),
    )


def _policy() -> EventLineAccessPolicy:
    return EventLineAccessPolicy(
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
        actor_ids=frozenset({VIEWER_ID}),
    )


def _authorized_view(conn: sqlite3.Connection) -> ClientFactView:
    return ClientFactView(
        conn,
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
        viewer_actor_ids=frozenset({VIEWER_ID}),
        event_line_access_policy=_policy(),
    )


def test_client_fact_view_filters_private_rows_and_keeps_authorized_rows() -> None:
    conn = _memory_db()
    _insert_event_line(
        conn,
        "line-public",
        visibility="project_public",
        owner_id=OTHER_ID,
    )
    _insert_event_line(conn, "line-private-other", visibility="private", owner_id=OTHER_ID)
    _insert_event_line(conn, "line-private-self", visibility="private", owner_id=VIEWER_ID)
    _insert_event_line(
        conn,
        "line-private-participant",
        visibility="private",
        owner_id=OTHER_ID,
        participants=f'["{VIEWER_ID}"]',
    )
    _insert_event_line(
        conn,
        "line-archived-public",
        visibility="project_public",
        owner_id=OTHER_ID,
        status="archived",
    )
    _insert_event_line(
        conn,
        "line-foreign-org",
        visibility="project_public",
        owner_id=OTHER_ID,
        organization_id="org-foreign",
    )

    _insert_task(conn, "task-owner-private-other", owner_id=OTHER_ID, creator_id=OTHER_ID)
    _insert_task(conn, "task-owner-private-self", owner_id=VIEWER_ID, creator_id=VIEWER_ID)
    _insert_task(
        conn,
        "task-shared-collaborator",
        owner_id=OTHER_ID,
        creator_id=OTHER_ID,
        scope_mode="COLLAB_SHARED",
    )
    conn.execute(
        """
        INSERT INTO task_collaborators(
            task_id, organization_id, user_id, full_name, is_owner, inbox_status
        ) VALUES(?, ?, ?, 'viewer', 0, 'accepted')
        """,
        ("task-shared-collaborator", ORGANIZATION_ID, VIEWER_ID),
    )
    _insert_task(
        conn,
        "task-archived-self",
        owner_id=VIEWER_ID,
        creator_id=VIEWER_ID,
        status="archived",
    )
    _insert_task(
        conn,
        "task-foreign-org",
        owner_id=VIEWER_ID,
        creator_id=VIEWER_ID,
        organization_id="org-foreign",
    )

    view = _authorized_view(conn)

    assert {row.id for row in view.list_event_lines(CLIENT_ID)} == {
        "line-public",
        "line-private-self",
        "line-private-participant",
    }
    assert {row.id for row in view.list_tasks(CLIENT_ID)} == {
        "task-owner-private-self",
        "task-shared-collaborator",
    }
    assert view.load_task_full("task-owner-private-self") == "secret:task-owner-private-self"
    assert view.load_task_full("task-owner-private-other") is None


def test_client_fact_view_without_actor_or_matching_policy_fails_closed() -> None:
    conn = _memory_db()
    _insert_event_line(
        conn,
        "line-public",
        visibility="project_public",
        owner_id=OTHER_ID,
    )
    _insert_task(conn, "task-self", owner_id=VIEWER_ID, creator_id=VIEWER_ID)

    no_actor = ClientFactView(
        conn,
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
    )
    actor_without_policy = ClientFactView(
        conn,
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
        viewer_actor_ids=frozenset({VIEWER_ID}),
    )
    mismatched_policy = ClientFactView(
        conn,
        sandbox_id=SANDBOX_ID,
        organization_id=ORGANIZATION_ID,
        viewer_actor_ids=frozenset({VIEWER_ID}),
        event_line_access_policy=EventLineAccessPolicy(
            sandbox_id=SANDBOX_ID,
            organization_id=ORGANIZATION_ID,
            actor_ids=frozenset({OTHER_ID}),
        ),
    )

    for view in (no_actor, actor_without_policy, mismatched_policy):
        assert view.list_event_lines(CLIENT_ID) == []
        assert view.list_tasks(CLIENT_ID) == []
        assert view.load_task_full("task-self") is None


def test_task_count_and_limited_list_do_not_materialize_the_client_history() -> None:
    conn = _memory_db()
    task_rows = []
    collaborator_rows = []
    expected = 0
    for index in range(2_500):
        task_id = f"bulk-task-{index}"
        mode = index % 5
        creator_id = VIEWER_ID if mode == 0 else OTHER_ID
        owner_id = VIEWER_ID if mode == 1 else OTHER_ID
        status = "archived" if mode == 4 else "todo"
        if mode in {0, 1, 2}:
            expected += 1
        task_rows.append(
            (
                task_id,
                SANDBOX_ID,
                ORGANIZATION_ID,
                CLIENT_ID,
                task_id,
                "payload",
                status,
                owner_id,
                owner_id,
                creator_id,
                NOW,
                NOW,
            )
        )
        if mode == 2:
            collaborator_rows.append(
                (task_id, ORGANIZATION_ID, VIEWER_ID, "viewer")
            )
    conn.executemany(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, client_id, title, description,
            status, priority, progress_status, owner_id, owner_name, creator_id,
            scope_mode, source_type, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, 'normal', 'todo', ?, ?, ?,
                 'COLLAB_SHARED', 'manual', ?, ?)
        """,
        task_rows,
    )
    conn.executemany(
        """
        INSERT INTO task_collaborators(
            task_id, organization_id, user_id, full_name, is_owner, inbox_status
        ) VALUES(?, ?, ?, ?, 0, 'accepted')
        """,
        collaborator_rows,
    )
    view = _authorized_view(conn)
    trace: list[str] = []
    conn.set_trace_callback(trace.append)

    assert view._count_readable_tasks(CLIENT_ID) == expected
    assert len(view.list_tasks(CLIENT_ID, limit=50)) == 50

    conn.set_trace_callback(None)
    normalized = [" ".join(statement.upper().split()) for statement in trace]
    assert any("SELECT COUNT(*) AS N FROM TASKS" in statement for statement in normalized)
    assert any("FROM TASKS" in statement and "LIMIT 50" in statement for statement in normalized)
    assert not any("LIMIT 1000000" in statement for statement in normalized)


def test_fact_bundle_route_uses_verified_viewer_policy(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        workspace_response = client.post(
            "/api/v1/workspaces",
            json={
                "kind": "organization",
                "name": "client-fact-access-route",
                "cloudApiUrl": "https://client-fact-access-route.example.test",
            },
        )
        assert workspace_response.status_code == 200, workspace_response.text
        sandbox_id = str(workspace_response.json()["activeSandboxId"])
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id=ORGANIZATION_ID,
            user_id=VIEWER_ID,
            online=False,
        )
        create_client_response = client.post(
            "/api/v1/clients",
            json={
                "name": "权限事实客户",
                "alias": "",
                "domain": "access-test",
                "type": "公益组织",
                "intro": "temporary sqlite access test",
                "stage": "active",
                "color": "#5B7BFE",
            },
        )
        assert create_client_response.status_code == 200, create_client_response.text
        client_id = str(create_client_response.json()["id"])
        db = client.app.state.app_state.db
        task_list_id = "list-client-fact-access"
        db.execute(
            """
            INSERT INTO task_lists(
                id, sandbox_id, organization_id, name, color, is_default, scope
            ) VALUES(?, ?, ?, '事实权限测试', '#5B7BFE', 0, 'org')
            """,
            (task_list_id, sandbox_id, ORGANIZATION_ID),
        )

        for event_line_id, visibility, owner_id in (
            ("route-line-public", "project_public", OTHER_ID),
            ("route-line-private-other", "private", OTHER_ID),
            ("route-line-private-self", "private", VIEWER_ID),
        ):
            db.execute(
                """
                INSERT INTO event_lines(
                    id, sandbox_id, organization_id, name, kind, status,
                    owner_id, primary_client_id, participant_ids_json,
                    visibility_scope, created_at, updated_at
                ) VALUES(?, ?, ?, ?, 'custom', 'active', ?, ?, '[]', ?, ?, ?)
                """,
                (
                    event_line_id,
                    sandbox_id,
                    ORGANIZATION_ID,
                    event_line_id,
                    owner_id,
                    client_id,
                    visibility,
                    NOW,
                    NOW,
                ),
            )

        for task_id, owner_id, creator_id, scope_mode in (
            ("route-task-owner-private-other", OTHER_ID, OTHER_ID, "OWNER_PRIVATE"),
            ("route-task-owner-private-self", VIEWER_ID, VIEWER_ID, "OWNER_PRIVATE"),
            ("route-task-collaborator", OTHER_ID, OTHER_ID, "COLLAB_SHARED"),
        ):
            db.execute(
                """
                INSERT INTO tasks(
                    id, sandbox_id, organization_id, client_id,
                    title, description, status, priority, list_id,
                    creator_id, owner_id, owner_name, progress_status, ddl,
                    scope_mode, source_type, tags_json, tag_ids_json,
                    created_at, updated_at
                ) VALUES(
                    ?, ?, ?, ?, ?, ?, 'todo', 'normal', ?, ?, ?, ?, 'todo', '',
                    ?, 'manual', '[]', '[]', ?, ?
                )
                """,
                (
                    task_id,
                    sandbox_id,
                    ORGANIZATION_ID,
                    client_id,
                    task_id,
                    f"secret:{task_id}",
                    task_list_id,
                    creator_id,
                    owner_id,
                    owner_id,
                    scope_mode,
                    NOW,
                    NOW,
                ),
            )
        db.execute(
            """
            INSERT INTO task_collaborators(
                task_id, organization_id, user_id, full_name,
                is_owner, inbox_status, created_at, updated_at
            ) VALUES(?, ?, ?, 'viewer', 0, 'accepted', ?, ?)
            """,
            ("route-task-collaborator", ORGANIZATION_ID, VIEWER_ID, NOW, NOW),
        )

        response = client.get(f"/api/v1/clients/{client_id}/fact-bundle")
        assert response.status_code == 200, response.text
        payload = response.json()
        assert {item["id"] for item in payload["event_lines"]} == {
            "route-line-public",
            "route-line-private-self",
        }
        assert {item["id"] for item in payload["tasks"]} == {
            "route-task-owner-private-self",
            "route-task-collaborator",
        }

        lite_response = client.get(
            f"/api/v1/clients/{client_id}/fact-bundle?lite=true"
        )
        assert lite_response.status_code == 200, lite_response.text
        lite_payload = lite_response.json()
        assert lite_payload["counts"]["event_lines"] == 2
        assert lite_payload["counts"]["tasks"] == 2
        assert lite_payload["event_lines"] == []
        assert lite_payload["tasks"] == []

        db.execute(
            "UPDATE sandboxes SET identity_state = 'unverified' WHERE id = ?",
            (sandbox_id,),
        )
        unverified_response = client.get(
            f"/api/v1/clients/{client_id}/fact-bundle"
        )
        assert unverified_response.status_code == 403, unverified_response.text
