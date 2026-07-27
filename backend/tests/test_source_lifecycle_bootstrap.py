from __future__ import annotations

import sys
from pathlib import Path


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.services.source_lifecycle import require_schema


def test_fresh_database_bootstraps_complete_source_lifecycle_authority(
    tmp_path: Path,
) -> None:
    """新库在任何业务事务前具备完整来源生命周期权威结构。"""

    db = Database(tmp_path / "fresh-source-lifecycle.db")
    try:
        assert db.has_column("source_registry", "lifecycle_version") is True
        assert (
            db.fetchone(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                ("source_lifecycle_commands",),
            )
            is not None
        )
        require_schema(db)
    finally:
        db.conn.close()
