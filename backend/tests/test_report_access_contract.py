"""P0 report lifecycle authorization contract.

These tests deliberately describe the security boundary that report generation
must satisfy before it can be treated as a shared client/org output.  They are
The report routes are wired through the frozen workspace and event-line
authority contract. These tests are therefore a permanent P0 regression gate.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import ReportBlueprint, SectionContent, SectionPlan
from tests.verified_workspace import bind_verified_organization_identity


def _make_client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False)


def _create_workspace(client: TestClient, name: str, *, user_id: str) -> str:
    response = client.post(
        "/api/v1/workspaces",
        json={
            "kind": "organization",
            "name": name,
            "cloudApiUrl": f"https://{name}.example.test",
        },
    )
    assert response.status_code == 200, response.text
    sandbox_id = str(response.json()["activeSandboxId"])
    bind_verified_organization_identity(
        client,
        sandbox_id,
        organization_id=f"org_{name}",
        user_id=user_id,
        online=False,
    )
    return sandbox_id


def _create_client_record(client: TestClient, name: str) -> str:
    response = client.post(
        "/api/v1/clients",
        json={
            "name": name,
            "alias": "",
            "domain": "report-access-contract",
            "type": "公益组织",
            "intro": "报告权限合同测试客户",
            "stage": "active",
            "color": "#5B7BFE",
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _create_event_line(
    client: TestClient,
    client_id: str,
    *,
    visibility: str = "project_public",
) -> str:
    response = client.post(
        "/api/v1/event-lines",
        json={
            "name": f"报告权限事件线-{uuid4().hex[:8]}",
            "kind": "project_line",
            "primaryClientId": client_id,
            "visibilityScope": visibility,
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


def _blueprint(client_id: str, event_line_id: str) -> ReportBlueprint:
    plan = SectionPlan(
        title="进展总览",
        goal="说明当前进展",
        data_sources=["events"],
        estimated_words=100,
    )
    return ReportBlueprint(
        title="权限合同报告",
        report_kind="测试报告",
        audience="客户决策层",
        tone="客观",
        period_start="2026-07-01",
        period_end="2026-07-19",
        sections=[plan],
        inferred_theme="权限合同",
        client_id=client_id,
        event_line_id=event_line_id,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )


def _seed_report_run(
    client: TestClient,
    tmp_path: Path,
    *,
    client_id: str,
    event_line_id: str,
) -> tuple[str, Path]:
    state = client.app.state.app_state
    report_run_id = f"report_{uuid4().hex}"
    blueprint = _blueprint(client_id, event_line_id)
    plan = blueprint.sections[0]
    section = SectionContent(
        plan=plan,
        markdown="REPORT_ACCESS_SECRET_OMEGA",
        confidence=1.0,
    )
    timestamp = datetime.now(timezone.utc).isoformat()
    report_file = tmp_path / f"{report_run_id}.md"
    report_file.write_text("REPORT_ACCESS_SECRET_OMEGA", encoding="utf-8")
    state.db.execute(
        """
        INSERT INTO report_runs(
            id, client_id, event_line_id, period_start, period_end,
            status, blueprint_json, md_path, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, 'rendered', ?, ?, ?, ?)
        """,
        (
            report_run_id,
            client_id,
            event_line_id,
            "2026-07-01",
            "2026-07-19",
            blueprint.model_dump_json(),
            str(report_file),
            timestamp,
            timestamp,
        ),
    )
    state.db.execute(
        """
        INSERT INTO report_section_runs(
            id, report_run_id, section_idx, plan_json, content_json, status
        ) VALUES(?, ?, 0, ?, ?, 'done')
        """,
        (
            f"section_{uuid4().hex}",
            report_run_id,
            plan.model_dump_json(),
            section.model_dump_json(),
        ),
    )
    return report_run_id, report_file


def _request_report_surface(
    client: TestClient,
    surface: str,
    report_run_id: str,
) -> object:
    if surface == "get":
        return client.get(f"/api/v1/reports/{report_run_id}")
    if surface == "download":
        return client.get(f"/api/v1/reports/{report_run_id}/files/md")
    if surface == "draft":
        return client.post(
            f"/api/v1/reports/{report_run_id}/draft-sections",
            json={"section_indices": [0], "max_workers": 1},
        )
    if surface == "render":
        return client.post(f"/api/v1/reports/{report_run_id}/render?format=md")
    raise AssertionError(f"unknown report surface: {surface}")


def test_report_create_rejects_foreign_sandbox_before_context_or_ai(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-sandbox-a", user_id="report_user_a")
        client_id = _create_client_record(client, "报告客户 A")
        event_line_id = _create_event_line(client, client_id)
        state = client.app.state.app_state
        before_count = state.db.scalar("SELECT COUNT(*) FROM report_runs")
        downstream_calls: list[str] = []

        def _unexpected_context(*_args, **_kwargs):
            downstream_calls.append("context")
            raise AssertionError("foreign report must stop before context assembly")

        monkeypatch.setattr(
            "app.services.report_context_builder.build_report_prompt_context",
            _unexpected_context,
        )
        _create_workspace(client, "report-sandbox-b", user_id="report_user_b")

        response = client.post(
            "/api/v1/reports/draft-blueprint",
            json={"event_line_id": event_line_id, "client_id": client_id},
        )

        assert response.status_code == 404, response.text
        assert downstream_calls == []
        assert state.db.scalar("SELECT COUNT(*) FROM report_runs") == before_count


def test_latest_report_run_restores_only_the_current_event_line(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-latest", user_id="report_latest_owner")
        client_id = _create_client_record(client, "报告恢复客户")
        event_line_id = _create_event_line(client, client_id)
        first_id, _ = _seed_report_run(
            client,
            tmp_path,
            client_id=client_id,
            event_line_id=event_line_id,
        )
        second_id, _ = _seed_report_run(
            client,
            tmp_path,
            client_id=client_id,
            event_line_id=event_line_id,
        )
        client.app.state.app_state.db.execute(
            "UPDATE report_runs SET created_at='2026-07-24T00:00:00Z' WHERE id=?",
            (first_id,),
        )
        client.app.state.app_state.db.execute(
            "UPDATE report_runs SET created_at='2026-07-24T00:00:01Z' WHERE id=?",
            (second_id,),
        )

        response = client.get(
            "/api/v1/reports/latest",
            params={"event_line_id": event_line_id},
        )

        assert response.status_code == 200, response.text
        assert response.json()["id"] == second_id
        assert response.json()["event_line_id"] == event_line_id


def test_latest_report_run_does_not_disclose_a_foreign_workspace(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-latest-a", user_id="report_latest_owner_a")
        client_id = _create_client_record(client, "报告恢复客户 A")
        event_line_id = _create_event_line(client, client_id)
        report_run_id, _ = _seed_report_run(
            client,
            tmp_path,
            client_id=client_id,
            event_line_id=event_line_id,
        )
        _create_workspace(client, "report-latest-b", user_id="report_latest_owner_b")

        response = client.get(
            "/api/v1/reports/latest",
            params={"event_line_id": event_line_id},
        )

        assert response.status_code == 404, response.text
        assert report_run_id not in response.text
        assert "REPORT_ACCESS_SECRET_OMEGA" not in response.text


@pytest.mark.parametrize("surface", ["get", "download", "draft", "render"])
def test_report_lifecycle_rejects_cross_sandbox_direct_id_before_side_effects(
    surface: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-lifecycle-a", user_id="report_owner_a")
        client_id = _create_client_record(client, "生命周期客户 A")
        event_line_id = _create_event_line(client, client_id)
        report_run_id, report_file = _seed_report_run(
            client,
            tmp_path,
            client_id=client_id,
            event_line_id=event_line_id,
        )
        state = client.app.state.app_state
        before_run = dict(state.db.fetchone("SELECT * FROM report_runs WHERE id = ?", (report_run_id,)))
        before_section = dict(state.db.fetchone(
            "SELECT * FROM report_section_runs WHERE report_run_id = ?",
            (report_run_id,),
        ))
        before_bytes = report_file.read_bytes()
        downstream_calls: list[str] = []

        def _unexpected(name: str):
            def _raise(*_args, **_kwargs):
                downstream_calls.append(name)
                raise AssertionError(f"foreign report must stop before {name}")

            return _raise

        monkeypatch.setattr(
            "app.services.report_context_builder.build_report_prompt_context",
            _unexpected("context"),
        )
        monkeypatch.setattr(
            "app.services.report_docx_renderer.render_report_artifact_to_markdown",
            _unexpected("render"),
        )
        _create_workspace(client, "report-lifecycle-b", user_id="report_owner_b")

        response = _request_report_surface(client, surface, report_run_id)

        assert response.status_code == 404, getattr(response, "text", "")
        assert downstream_calls == []
        assert dict(state.db.fetchone("SELECT * FROM report_runs WHERE id = ?", (report_run_id,))) == before_run
        assert dict(state.db.fetchone(
            "SELECT * FROM report_section_runs WHERE report_run_id = ?",
            (report_run_id,),
        )) == before_section
        assert report_file.read_bytes() == before_bytes


@pytest.mark.parametrize("mode", ["same_sandbox_other_actor", "revoked_owner"])
def test_report_get_revalidates_actor_on_every_request(
    mode: str,
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path) as client:
        sandbox_id = _create_workspace(
            client,
            "report-actor-revalidation",
            user_id="report_original_owner",
        )
        client_id = _create_client_record(client, "报告身份重验客户")
        event_line_id = _create_event_line(client, client_id, visibility="private")
        report_run_id, _ = _seed_report_run(
            client,
            tmp_path,
            client_id=client_id,
            event_line_id=event_line_id,
        )
        if mode == "same_sandbox_other_actor":
            bind_verified_organization_identity(
                client,
                sandbox_id,
                organization_id="org_report-actor-revalidation",
                user_id="report_other_actor",
                online=False,
            )
        else:
            client.app.state.app_state.db.execute(
                """
                UPDATE event_lines
                   SET owner_id = 'report_other_actor', participant_ids_json = '[]'
                 WHERE id = ?
                """,
                (event_line_id,),
            )

        response = client.get(f"/api/v1/reports/{report_run_id}")

        assert response.status_code == 404, response.text
        assert "REPORT_ACCESS_SECRET_OMEGA" not in response.text


def test_private_event_line_cannot_silently_become_shared_report_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-private-source", user_id="report_private_owner")
        client_id = _create_client_record(client, "私密来源客户")
        event_line_id = _create_event_line(client, client_id, visibility="private")
        state = client.app.state.app_state
        before_count = state.db.scalar("SELECT COUNT(*) FROM report_runs")
        downstream_calls: list[str] = []

        def _unexpected_context(*_args, **_kwargs):
            downstream_calls.append("context")
            raise AssertionError("private line must stop before shared report assembly")

        monkeypatch.setattr(
            "app.services.report_context_builder.build_report_prompt_context",
            _unexpected_context,
        )

        response = client.post(
            "/api/v1/reports/draft-blueprint",
            json={"event_line_id": event_line_id, "client_id": client_id},
        )

        assert response.status_code == 409, response.text
        assert downstream_calls == []
        assert state.db.scalar("SELECT COUNT(*) FROM report_runs") == before_count


def test_report_create_rejects_client_event_line_mismatch_before_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-mismatch", user_id="report_mismatch_owner")
        client_a = _create_client_record(client, "报告客户甲")
        client_b = _create_client_record(client, "报告客户乙")
        event_line_b = _create_event_line(client, client_b)
        state = client.app.state.app_state
        before_count = state.db.scalar("SELECT COUNT(*) FROM report_runs")
        downstream_calls: list[str] = []

        def _unexpected_context(*_args, **_kwargs):
            downstream_calls.append("context")
            raise AssertionError("mismatched client/event-line must fail before assembly")

        monkeypatch.setattr(
            "app.services.report_context_builder.build_report_prompt_context",
            _unexpected_context,
        )

        response = client.post(
            "/api/v1/reports/draft-blueprint",
            json={"event_line_id": event_line_b, "client_id": client_a},
        )

        assert response.status_code in {400, 404}, response.text
        assert downstream_calls == []
        assert state.db.scalar("SELECT COUNT(*) FROM report_runs") == before_count


def test_report_create_persists_frozen_authority_columns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        sandbox_id = _create_workspace(
            client, "report-authority-columns", user_id="report_creator",
        )
        client_id = _create_client_record(client, "报告权限字段客户")
        event_line_id = _create_event_line(client, client_id)
        monkeypatch.setattr(
            "app.services.report_context_builder.build_report_prompt_context",
            lambda *_args, **_kwargs: SimpleNamespace(client_id=client_id),
        )
        monkeypatch.setattr(
            "app.services.report_blueprint_drafter.draft_report_blueprint",
            lambda *_args, **_kwargs: _blueprint(client_id, event_line_id),
        )

        response = client.post(
            "/api/v1/reports/draft-blueprint",
            json={"event_line_id": event_line_id, "client_id": client_id},
        )

        assert response.status_code == 200, response.text
        row = client.app.state.app_state.db.fetchone(
            "SELECT * FROM report_runs WHERE id = ?", (response.json()["id"],),
        )
        assert row is not None
        assert row["sandbox_id"] == sandbox_id
        assert row["organization_id"] == "org_report-authority-columns"
        assert row["created_by"] == "report_creator"
        assert row["output_scope"] == "shared"


def test_report_create_accepts_verified_legacy_shadow_with_blank_org(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-legacy-shadow", user_id="report_creator")
        client_id = _create_client_record(client, "旧云影子报告客户")
        event_line_id = _create_event_line(client, client_id)
        state = client.app.state.app_state
        state.db.execute(
            "UPDATE event_lines SET organization_id = '' WHERE id = ?",
            (event_line_id,),
        )
        monkeypatch.setattr(
            "app.services.report_blueprint_drafter.draft_report_blueprint",
            lambda *_args, **_kwargs: _blueprint(client_id, event_line_id),
        )

        response = client.post(
            "/api/v1/reports/draft-blueprint",
            json={"event_line_id": event_line_id, "client_id": client_id},
        )

        assert response.status_code == 200, response.text
        assert response.json()["event_line_id"] == event_line_id
        assert response.json()["client_id"] == client_id


@pytest.mark.parametrize("surface", ["draft", "render"])
def test_report_mutation_requires_current_event_line_contributor(
    surface: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        sandbox_id = _create_workspace(
            client, "report-contributor", user_id="report_owner",
        )
        client_id = _create_client_record(client, "报告写入权限客户")
        event_line_id = _create_event_line(client, client_id)
        report_run_id, _ = _seed_report_run(
            client, tmp_path, client_id=client_id, event_line_id=event_line_id,
        )
        state = client.app.state.app_state
        before_run = dict(state.db.fetchone(
            "SELECT * FROM report_runs WHERE id = ?", (report_run_id,),
        ))
        before_section = dict(state.db.fetchone(
            "SELECT * FROM report_section_runs WHERE report_run_id = ?",
            (report_run_id,),
        ))
        downstream_calls: list[str] = []
        monkeypatch.setattr(
            "app.services.report_context_builder.build_report_prompt_context",
            lambda *_args, **_kwargs: downstream_calls.append("context"),
        )
        monkeypatch.setattr(
            "app.services.report_docx_renderer.render_report_artifact_to_markdown",
            lambda *_args, **_kwargs: downstream_calls.append("render"),
        )
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id="org_report-contributor",
            user_id="report_reader_only",
            online=False,
        )

        response = _request_report_surface(client, surface, report_run_id)

        assert response.status_code == 403, response.text
        assert downstream_calls == []
        assert dict(state.db.fetchone(
            "SELECT * FROM report_runs WHERE id = ?", (report_run_id,),
        )) == before_run
        assert dict(state.db.fetchone(
            "SELECT * FROM report_section_runs WHERE report_run_id = ?",
            (report_run_id,),
        )) == before_section


def test_report_download_rejects_stored_path_outside_report_directory(
    tmp_path: Path,
) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-path", user_id="report_path_owner")
        client_id = _create_client_record(client, "报告路径客户")
        event_line_id = _create_event_line(client, client_id)
        report_run_id, _ = _seed_report_run(
            client, tmp_path, client_id=client_id, event_line_id=event_line_id,
        )
        outside = tmp_path / "outside-report-secret.md"
        outside.write_text("REPORT_PATH_ESCAPE_SECRET", encoding="utf-8")
        client.app.state.app_state.db.execute(
            "UPDATE report_runs SET md_path = ? WHERE id = ?",
            (str(outside), report_run_id),
        )

        response = client.get(f"/api/v1/reports/{report_run_id}/files/md")

        assert response.status_code == 404, response.text
        assert "REPORT_PATH_ESCAPE_SECRET" not in response.text
        metadata_response = client.get(f"/api/v1/reports/{report_run_id}")
        assert metadata_response.status_code == 200, metadata_response.text
        assert str(outside) not in metadata_response.text
        assert "md" not in metadata_response.json()["output_files"]


def test_report_background_revalidates_event_line_before_section_writeback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-background", user_id="report_bg_owner")
        client_id = _create_client_record(client, "报告后台重验客户")
        event_line_id = _create_event_line(client, client_id)
        report_run_id, _ = _seed_report_run(
            client, tmp_path, client_id=client_id, event_line_id=event_line_id,
        )
        state = client.app.state.app_state
        monkeypatch.setattr(
            "app.services.report_context_builder.build_report_prompt_context",
            lambda *_args, **_kwargs: SimpleNamespace(client_id=client_id),
        )

        def _revoke_then_write(*_args, progress_cb, **_kwargs):
            state.db.execute(
                "UPDATE event_lines SET owner_id = 'report_new_owner', "
                "participant_ids_json = '[]' WHERE id = ?",
                (event_line_id,),
            )
            content = SectionContent(
                plan=_blueprint(client_id, event_line_id).sections[0],
                markdown="REVOKED_BACKGROUND_WRITE",
                confidence=1.0,
            )
            progress_cb(0, "done", content, None)

        monkeypatch.setattr(
            "app.services.report_section_scheduler.draft_sections_parallel",
            _revoke_then_write,
        )

        response = client.post(
            f"/api/v1/reports/{report_run_id}/draft-sections",
            json={"section_indices": [0], "max_workers": 1},
        )

        assert response.status_code == 200, response.text
        section_row = state.db.fetchone(
            "SELECT status, content_json FROM report_section_runs "
            "WHERE report_run_id = ? AND section_idx = 0",
            (report_run_id,),
        )
        assert section_row is not None
        assert section_row["status"] == "drafting"
        assert "REVOKED_BACKGROUND_WRITE" not in str(section_row["content_json"] or "")


def test_report_render_revocation_removes_only_new_unpublished_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-render-cleanup", user_id="report_render_owner")
        client_id = _create_client_record(client, "报告撤权清理客户")
        event_line_id = _create_event_line(client, client_id)
        report_run_id, outside_seed_file = _seed_report_run(
            client,
            tmp_path,
            client_id=client_id,
            event_line_id=event_line_id,
        )
        state = client.app.state.app_state
        report_dir = state.data_dir / "reports" / report_run_id
        report_dir.mkdir(parents=True, exist_ok=True)
        published_path = report_dir / "previously-published.md"
        published_path.write_text("PREVIOUSLY_AUTHORIZED_REPORT", encoding="utf-8")
        state.db.execute(
            "UPDATE report_runs SET md_path = ? WHERE id = ?",
            (str(published_path), report_run_id),
        )
        outside_seed_file.unlink(missing_ok=True)

        def _render_then_revoke(_artifact, output_path, **_kwargs):
            output_path = Path(output_path)
            output_path.write_text("NEW_UNPUBLISHED_REPORT", encoding="utf-8")
            state.db.execute(
                "UPDATE event_lines SET owner_id = 'report_new_owner', "
                "participant_ids_json = '[]' WHERE id = ?",
                (event_line_id,),
            )
            return output_path

        monkeypatch.setattr(
            "app.services.report_docx_renderer.render_report_artifact_to_markdown",
            _render_then_revoke,
        )

        response = client.post(f"/api/v1/reports/{report_run_id}/render?format=md")

        assert response.status_code == 403, response.text
        assert published_path.read_text(encoding="utf-8") == "PREVIOUSLY_AUTHORIZED_REPORT"
        assert sorted(path.name for path in report_dir.iterdir()) == [published_path.name]
        row = state.db.fetchone("SELECT md_path, status FROM report_runs WHERE id = ?", (report_run_id,))
        assert row is not None
        assert row["md_path"] == str(published_path)
        assert row["status"] == "rendered"


def test_report_render_never_registers_existing_published_path_for_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-render-old-path", user_id="report_render_owner")
        client_id = _create_client_record(client, "报告旧成品保护客户")
        event_line_id = _create_event_line(client, client_id)
        report_run_id, outside_seed_file = _seed_report_run(
            client,
            tmp_path,
            client_id=client_id,
            event_line_id=event_line_id,
        )
        state = client.app.state.app_state
        report_dir = state.data_dir / "reports" / report_run_id
        report_dir.mkdir(parents=True, exist_ok=True)
        published_path = report_dir / "previously-published.md"
        published_path.write_text("PREVIOUSLY_AUTHORIZED_REPORT", encoding="utf-8")
        state.db.execute(
            "UPDATE report_runs SET md_path = ? WHERE id = ?",
            (str(published_path), report_run_id),
        )
        outside_seed_file.unlink(missing_ok=True)

        def _renderer_returns_old_path(_artifact, output_path, **_kwargs):
            Path(output_path).write_text("NEW_UNPUBLISHED_REPORT", encoding="utf-8")
            state.db.execute(
                "UPDATE event_lines SET owner_id = 'report_new_owner', "
                "participant_ids_json = '[]' WHERE id = ?",
                (event_line_id,),
            )
            return published_path

        monkeypatch.setattr(
            "app.services.report_docx_renderer.render_report_artifact_to_markdown",
            _renderer_returns_old_path,
        )

        response = client.post(f"/api/v1/reports/{report_run_id}/render?format=md")

        assert response.status_code == 500, response.text
        assert published_path.read_text(encoding="utf-8") == "PREVIOUSLY_AUTHORIZED_REPORT"
        assert sorted(path.name for path in report_dir.iterdir()) == [published_path.name]
        row = state.db.fetchone("SELECT md_path, status FROM report_runs WHERE id = ?", (report_run_id,))
        assert row is not None
        assert row["md_path"] == str(published_path)
        assert row["status"] == "rendered"


def test_report_rerender_removes_replaced_unpublished_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-rerender-cleanup", user_id="report_render_owner")
        client_id = _create_client_record(client, "报告重复渲染清理客户")
        event_line_id = _create_event_line(client, client_id)
        report_run_id, outside_seed_file = _seed_report_run(
            client,
            tmp_path,
            client_id=client_id,
            event_line_id=event_line_id,
        )
        state = client.app.state.app_state
        state.db.execute(
            "UPDATE report_runs SET md_path = NULL WHERE id = ?",
            (report_run_id,),
        )
        outside_seed_file.unlink(missing_ok=True)

        def _render_markdown(_artifact, output_path, **_kwargs):
            output_path = Path(output_path)
            output_path.write_text("RENDERED_REPORT", encoding="utf-8")
            return output_path

        monkeypatch.setattr(
            "app.services.report_docx_renderer.render_report_artifact_to_markdown",
            _render_markdown,
        )

        first = client.post(f"/api/v1/reports/{report_run_id}/render?format=md")
        assert first.status_code == 200, first.text
        first_path = Path(first.json()["output_files"]["md"])
        assert first_path.is_file()

        second = client.post(f"/api/v1/reports/{report_run_id}/render?format=md")
        assert second.status_code == 200, second.text
        second_path = Path(second.json()["output_files"]["md"])

        assert second_path.is_file()
        assert second_path != first_path
        assert not first_path.exists()
        assert sorted(path.name for path in second_path.parent.iterdir()) == [
            second_path.name
        ]


def test_report_render_rejects_overlapping_request_without_orphan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _make_client(tmp_path) as client:
        _create_workspace(client, "report-render-lock", user_id="report_render_owner")
        client_id = _create_client_record(client, "报告并发渲染客户")
        event_line_id = _create_event_line(client, client_id)
        report_run_id, outside_seed_file = _seed_report_run(
            client,
            tmp_path,
            client_id=client_id,
            event_line_id=event_line_id,
        )
        state = client.app.state.app_state
        state.db.execute(
            "UPDATE report_runs SET md_path = NULL WHERE id = ?",
            (report_run_id,),
        )
        outside_seed_file.unlink(missing_ok=True)
        render_entered = Event()
        allow_render_finish = Event()

        def _blocking_render(_artifact, output_path, **_kwargs):
            render_entered.set()
            assert allow_render_finish.wait(timeout=5)
            output_path = Path(output_path)
            output_path.write_bytes(b"ONE_AUTHORIZED_DOCX")
            return output_path

        monkeypatch.setattr(
            "app.services.report_docx_renderer.render_report_artifact_to_docx",
            _blocking_render,
        )

        with ThreadPoolExecutor(max_workers=1) as pool:
            first_future = pool.submit(
                client.post,
                f"/api/v1/reports/{report_run_id}/render?format=docx",
            )
            assert render_entered.wait(timeout=5)
            overlapping = client.post(
                f"/api/v1/reports/{report_run_id}/render?format=docx",
            )
            allow_render_finish.set()
            first = first_future.result(timeout=5)

        assert first.status_code == 200, first.text
        assert overlapping.status_code == 409, overlapping.text
        assert "正在渲染" in overlapping.text
        report_dir = state.data_dir / "reports" / report_run_id
        assert len(list(report_dir.glob("*.unpublished.docx"))) == 1
