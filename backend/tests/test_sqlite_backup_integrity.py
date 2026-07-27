from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app


def _read_setting(database_path: Path, key: str) -> str | None:
    with sqlite3.connect(f"file:{database_path}?mode=ro", uri=True) as connection:
        row = connection.execute(
            "SELECT value FROM settings WHERE key = ?",
            (key,),
        ).fetchone()
        return str(row[0]) if row else None


def test_online_backup_includes_committed_wal_pages_and_is_a_stable_snapshot(
    tmp_path: Path,
) -> None:
    live_path = tmp_path / "live.db"
    backup_path = tmp_path / "backup.db"
    database = Database(live_path)
    try:
        database.execute("PRAGMA wal_autocheckpoint=0")
        database.set_setting("backup_integrity_marker", "latest-committed-in-wal")
        wal_path = live_path.with_name(f"{live_path.name}-wal")
        assert wal_path.exists()
        assert wal_path.stat().st_size > 0

        database.backup_to(backup_path)
        assert backup_path.is_file()
        assert _read_setting(backup_path, "backup_integrity_marker") == "latest-committed-in-wal"
        with sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True) as backup:
            assert backup.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
            assert backup.execute("PRAGMA quick_check").fetchone()[0] == "ok"

        database.set_setting("backup_integrity_marker", "changed-after-snapshot")
        assert _read_setting(live_path, "backup_integrity_marker") == "changed-after-snapshot"
        assert _read_setting(backup_path, "backup_integrity_marker") == "latest-committed-in-wal"
    finally:
        database.conn.close()


def test_backup_endpoint_uses_unique_verified_files(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("YIYU_DISABLE_STARTUP_WORKERS", "1")
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        first = client.post("/api/v1/settings/backup")
        second = client.post("/api/v1/settings/backup")
        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text

        first_path = Path(first.json()["backupPath"])
        second_path = Path(second.json()["backupPath"])
        assert first_path != second_path
        assert first_path.is_file()
        assert second_path.is_file()
        for backup_path in (first_path, second_path):
            with sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True) as backup:
                assert backup.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
                assert backup.execute("PRAGMA quick_check").fetchone()[0] == "ok"

        last_backup_at = client.app.state.app_state.db.get_setting("last_backup_at")
        assert last_backup_at
