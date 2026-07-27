from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path

from app.services.lab_database_template import (
    build_schema_only_database_template,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
TOOL = (
    PROJECT_ROOT
    / "evidence"
    / "tools"
    / "cycle004_run004_database_snapshot.py"
)


def _run(database: Path, *, client_id: str = "client_isolated_0001"):
    return subprocess.run(
        [
            "/usr/bin/python3",
            str(TOOL),
            "--database",
            str(database),
            "--stage-id",
            "DOCQA-LC-S01-OPEN-CLIENT",
            "--phase",
            "before",
            "--request-id",
            "observation-request-0001",
            "--client-id",
            client_id,
            "--sandbox-id",
            "sandbox_isolated_0001",
            "--run-id",
            "cycle004-run004",
            "--scope-id",
            "cycle004-run004-frontend-golden-chain",
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def test_snapshot_is_query_only_deterministic_and_covers_authority_tables(
    tmp_path: Path,
) -> None:
    receipt = build_schema_only_database_template(tmp_path / "template")
    database = Path(receipt["databasePath"])
    before_hash = hashlib.sha256(database.read_bytes()).hexdigest()

    result = _run(database)

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["queryOnly"] is True
    assert payload["mutationProbeDenied"] is True
    assert payload["authorizerMutationActionsDenied"] >= 1
    assert payload["sqlite"]["quickCheck"] == ["ok"]
    assert payload["sqlite"]["foreignKeyViolations"] == 0
    assert len(payload["tables"]) == 33
    assert {
        "client_analysis_runs",
        "derived_projection_source_dependencies",
        "source_lifecycle_commands",
        "source_lifecycle_command_targets",
        "source_lifecycle_effects",
    } <= set(payload["tables"])
    assert len(payload["consistencyChecks"]) == 14
    assert all(item["passed"] for item in payload["consistencyChecks"])
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before_hash
    assert not Path(f"{database}-wal").exists()
    assert not Path(f"{database}-shm").exists()


def test_snapshot_rejects_cross_client_rows(tmp_path: Path) -> None:
    receipt = build_schema_only_database_template(tmp_path / "template")
    database = Path(receipt["databasePath"])
    os.chmod(database, 0o600)
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            """
            INSERT INTO clients(
                id, sandbox_id, name, alias, domain, type, intro, stage,
                created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "client_other_scope",
                "sandbox_isolated_0001",
                "other",
                "other",
                "example.invalid",
                "synthetic",
                "",
                "new",
                "2042-01-01T00:00:00Z",
                "2042-01-01T00:00:00Z",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    result = _run(database)

    assert result.returncode != 0
    assert "跨客户" in result.stderr
