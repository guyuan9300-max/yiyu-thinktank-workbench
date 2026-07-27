from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
import pytest

import app.main as app_main
from app.services.lab_runtime_authority import LabRuntimeAuthority


def _lab_authority(tmp_path: Path) -> LabRuntimeAuthority:
    workbench_dir = tmp_path / "lab-workbench"
    cloud_dir = tmp_path / "lab-cloud"
    evidence_dir = tmp_path / "lab-evidence"
    fixture_root = tmp_path / "lab-fixtures"
    for directory in (workbench_dir, cloud_dir, evidence_dir, fixture_root):
        directory.mkdir(parents=True, exist_ok=True)
    fixture_manifest = fixture_root / "manifest.json"
    fixture_manifest.write_text("{}\n", encoding="utf-8")
    lease_path = evidence_dir / "supervisor-lease.json"
    return LabRuntimeAuthority(
        experiment_id="cycle004-run004",
        run_namespace="cycle004_run004",
        runtime_run_id="12345678-1234-1234-1234-123456789abc",
        workbench_data_dir=str(workbench_dir.resolve()),
        cloud_data_dir=str(cloud_dir.resolve()),
        evidence_dir=str(evidence_dir.resolve()),
        synthetic_fixture_root=str(fixture_root.resolve()),
        synthetic_fixture_manifest_path=str(fixture_manifest.resolve()),
        synthetic_fixture_manifest_sha256="a" * 64,
        supervisor_lease_path=str(lease_path.resolve()),
        supervisor_lease_token_sha256="b" * 64,
        external_models_enabled=False,
        locked_domains=(
            "calendar",
            "event_lines",
            "plans",
            "task_collaborators",
            "task_lists",
            "task_settings",
            "task_tags",
            "task_views",
            "tasks",
        ),
        binding_sha256="c" * 64,
    )


def test_non_lab_app_never_registers_lab_stage_route_after_environment_switch(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv("YIYU_LAB_MODE", raising=False)
    monkeypatch.setattr(app_main, "load_lab_runtime_authority", lambda: None)
    monkeypatch.setattr(app_main, "enter_lab_http_request", lambda _method: None)
    monkeypatch.setattr(app_main, "exit_lab_http_request", lambda _token: None)
    app = app_main.create_app(tmp_path / "data")

    with TestClient(app, raise_server_exceptions=False) as client:
        hidden = client.get(
            "/api/v1/lab/docqa-stage-authority/DOCQA-LC-S01-OPEN-CLIENT",
            params={"requestId": "req-route-hidden-0001"},
        )
        assert hidden.status_code == 404

        monkeypatch.setenv("YIYU_LAB_MODE", "1")
        still_hidden = client.get(
            "/api/v1/lab/docqa-stage-authority/DOCQA-LC-S01-OPEN-CLIENT",
            params={"requestId": "req-route-hidden-0002"},
        )
        assert still_hidden.status_code == 404


def test_lab_app_rejects_data_dir_not_bound_to_frozen_authority(
    tmp_path: Path,
    monkeypatch,
) -> None:
    authority = _lab_authority(tmp_path)
    wrong_data_dir = tmp_path / "shared-dev-data"
    monkeypatch.setenv("YIYU_LAB_MODE", "1")
    monkeypatch.setattr(
        app_main,
        "require_lab_runtime_authority",
        lambda: authority,
    )
    monkeypatch.setattr(
        app_main,
        "assert_lab_supervisor_lease",
        lambda _authority=None: None,
    )

    with pytest.raises(
        app_main.LabAuthorityError,
        match="实际数据目录与启动时冻结的权威目录不一致",
    ):
        app_main.create_app(wrong_data_dir)

    assert not wrong_data_dir.exists()


def test_frozen_lab_authority_rejects_runtime_binding_switch(
    tmp_path: Path,
    monkeypatch,
) -> None:
    frozen_authority = _lab_authority(tmp_path / "startup")
    runtime_authority = {"value": frozen_authority}
    monkeypatch.setattr(
        app_main,
        "require_lab_runtime_authority",
        lambda: runtime_authority["value"],
    )

    assert (
        app_main._require_frozen_lab_authority_match(frozen_authority)
        == frozen_authority
    )

    runtime_authority["value"] = _lab_authority(tmp_path / "switched")
    with pytest.raises(
        app_main.LabAuthorityError,
        match="已偏离应用启动时冻结的权威",
    ):
        app_main._require_frozen_lab_authority_match(frozen_authority)
