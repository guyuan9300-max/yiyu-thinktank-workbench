from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from app.db import Database


def _replace_with_legacy_dependency_table(db_path: Path) -> None:
    """Reproduce the first deployed dependency table, before entity versions."""

    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            """
            INSERT INTO clients(
                id, sandbox_id, name, alias, domain, type, intro, stage,
                color, created_at, updated_at
            ) VALUES(
                'legacy-client', '', '旧客户', '旧客户', '公益', 'organization',
                '旧记录必须保留', 'active', '#5B7BFE',
                '2026-07-19T00:00:00Z', '2026-07-19T00:00:00Z'
            )
            """
        )
        conn.execute("DROP TABLE derived_projection_source_dependencies")
        conn.execute(
            """
            CREATE TABLE derived_projection_source_dependencies (
                projection_type TEXT NOT NULL,
                projection_id TEXT NOT NULL,
                client_id TEXT NOT NULL,
                dependency_type TEXT NOT NULL
                    CHECK(dependency_type IN (
                        'source_registry', 'authorization_snapshot'
                    )),
                dependency_id TEXT NOT NULL,
                authorized_sandbox_id TEXT NOT NULL,
                authorized_organization_id TEXT NOT NULL DEFAULT '',
                authorized_at TEXT NOT NULL,
                PRIMARY KEY(
                    projection_type, projection_id, dependency_type, dependency_id
                ),
                FOREIGN KEY(client_id) REFERENCES clients(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX idx_derived_projection_dependency_lookup
                ON derived_projection_source_dependencies(
                    projection_type, projection_id, client_id
                )
            """
        )
        conn.execute(
            """
            CREATE INDEX idx_derived_projection_dependency_source
                ON derived_projection_source_dependencies(
                    dependency_type, dependency_id, client_id
                )
            """
        )
        conn.execute(
            """
            CREATE INDEX idx_derived_projection_client_custom
                ON derived_projection_source_dependencies(client_id, authorized_at)
            """
        )
        conn.execute(
            """
            INSERT INTO derived_projection_source_dependencies(
                projection_type, projection_id, client_id, dependency_type,
                dependency_id, authorized_sandbox_id,
                authorized_organization_id, authorized_at
            ) VALUES(
                'digital_asset_narrative', 'legacy-client', 'legacy-client',
                'source_registry', 'legacy-source', 'legacy-sandbox',
                'legacy-org', '2026-07-19T00:00:00Z'
            )
            """
        )


def _assert_current_dependency_schema(db: Database) -> None:
    columns = {
        str(row["name"]): row
        for row in db.conn.execute(
            "PRAGMA table_info(derived_projection_source_dependencies)"
        ).fetchall()
    }
    assert "dependency_version" in columns
    assert int(columns["dependency_version"]["notnull"]) == 1
    assert str(columns["dependency_version"]["dflt_value"]) == "''"

    indexes = {
        str(row["name"])
        for row in db.conn.execute(
            "PRAGMA index_list(derived_projection_source_dependencies)"
        ).fetchall()
    }
    assert {
        "idx_derived_projection_dependency_lookup",
        "idx_derived_projection_dependency_source",
        "idx_derived_projection_client_custom",
    }.issubset(indexes)

    foreign_keys = db.conn.execute(
        "PRAGMA foreign_key_list(derived_projection_source_dependencies)"
    ).fetchall()
    assert any(
        str(row["table"]) == "clients"
        and str(row["from"]) == "client_id"
        and str(row["to"]) == "id"
        and str(row["on_delete"]).upper() == "CASCADE"
        for row in foreign_keys
    )
    assert db.conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_legacy_dependency_schema_is_upgraded_without_losing_rows_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-dependencies.db"
    seed = Database(db_path)
    seed.conn.close()
    _replace_with_legacy_dependency_table(db_path)

    db = Database(db_path)
    try:
        _assert_current_dependency_schema(db)
        legacy = db.conn.execute(
            """
            SELECT projection_type, projection_id, client_id, dependency_type,
                   dependency_id, dependency_version, authorized_sandbox_id,
                   authorized_organization_id, authorized_at
              FROM derived_projection_source_dependencies
             WHERE dependency_id = 'legacy-source'
            """
        ).fetchone()
        assert legacy is not None
        assert tuple(legacy) == (
            "digital_asset_narrative",
            "legacy-client",
            "legacy-client",
            "source_registry",
            "legacy-source",
            "",
            "legacy-sandbox",
            "legacy-org",
            "2026-07-19T00:00:00Z",
        )

        # Both new projection consumers and versioned entity dependencies must
        # be writable after upgrading the legacy CHECK constraint.
        db.conn.executemany(
            """
            INSERT INTO derived_projection_source_dependencies(
                projection_type, projection_id, client_id, dependency_type,
                dependency_id, dependency_version, authorized_sandbox_id,
                authorized_organization_id, authorized_at
            ) VALUES(?, ?, 'legacy-client', ?, ?, ?, 'legacy-sandbox',
                     'legacy-org', '2026-07-20T00:00:00Z')
            """,
            (
                (
                    "digital_asset_narrative",
                    "legacy-client",
                    "task",
                    "task-1",
                    "task-version-1",
                ),
                (
                    "client_dna_document",
                    "dna-1",
                    "client_dna_document",
                    "dna-1",
                    "dna-version-1",
                ),
                (
                    "organization_notebook_snapshot",
                    "notebook-1",
                    "organization_notebook_input",
                    "legacy-client",
                    "notebook-input-version-1",
                ),
            ),
        )
        db.conn.commit()
    finally:
        db.conn.close()

    # A second ordinary startup must be a no-op for both schema and evidence.
    reopened = Database(db_path)
    try:
        _assert_current_dependency_schema(reopened)
        rows = reopened.conn.execute(
            """
            SELECT dependency_type, dependency_id, dependency_version
              FROM derived_projection_source_dependencies
             ORDER BY dependency_type, dependency_id
            """
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            ("client_dna_document", "dna-1", "dna-version-1"),
            ("organization_notebook_input", "legacy-client", "notebook-input-version-1"),
            ("source_registry", "legacy-source", ""),
            ("task", "task-1", "task-version-1"),
        ]
        stage_tables = reopened.conn.execute(
            """
            SELECT name FROM sqlite_master
             WHERE type = 'table'
               AND name LIKE 'derived_projection_source_dependencies__%'
            """
        ).fetchall()
        assert stage_tables == []
    finally:
        reopened.conn.close()


def test_unsupported_legacy_dependency_rolls_back_the_table_swap_atomically(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "invalid-legacy-dependencies.db"
    seed = Database(db_path)
    seed.conn.close()
    _replace_with_legacy_dependency_table(db_path)

    # Simulate an unvalidated historical build which admitted an unknown type.
    # The upgrader must fail closed, not delete or reinterpret that evidence.
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("ALTER TABLE derived_projection_source_dependencies RENAME TO old_dependencies")
        conn.execute(
            """
            CREATE TABLE derived_projection_source_dependencies (
                projection_type TEXT NOT NULL,
                projection_id TEXT NOT NULL,
                client_id TEXT NOT NULL,
                dependency_type TEXT NOT NULL,
                dependency_id TEXT NOT NULL,
                authorized_sandbox_id TEXT NOT NULL,
                authorized_organization_id TEXT NOT NULL DEFAULT '',
                authorized_at TEXT NOT NULL,
                PRIMARY KEY(
                    projection_type, projection_id, dependency_type, dependency_id
                ),
                FOREIGN KEY(client_id) REFERENCES clients(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            INSERT INTO derived_projection_source_dependencies
            SELECT * FROM old_dependencies
            """
        )
        conn.execute(
            """
            INSERT INTO derived_projection_source_dependencies(
                projection_type, projection_id, client_id, dependency_type,
                dependency_id, authorized_sandbox_id,
                authorized_organization_id, authorized_at
            ) VALUES(
                'unknown_projection', 'bad-projection', 'legacy-client',
                'unknown_dependency', 'unclassified-evidence', 'legacy-sandbox',
                'legacy-org', '2026-07-19T01:00:00Z'
            )
            """
        )
        conn.execute("DROP TABLE old_dependencies")
        conn.execute(
            """
            CREATE INDEX idx_derived_projection_dependency_lookup
                ON derived_projection_source_dependencies(
                    projection_type, projection_id, client_id
                )
            """
        )
        conn.execute(
            """
            CREATE INDEX idx_derived_projection_dependency_source
                ON derived_projection_source_dependencies(
                    dependency_type, dependency_id, client_id
                )
            """
        )

    try:
        Database(db_path)
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("unsupported dependency type must block the migration")

    with closing(sqlite3.connect(db_path)) as conn:
        columns = {
            str(row[1])
            for row in conn.execute(
                "PRAGMA table_info(derived_projection_source_dependencies)"
            ).fetchall()
        }
        assert "dependency_version" not in columns
        rows = conn.execute(
            """
            SELECT dependency_type, dependency_id
              FROM derived_projection_source_dependencies
             ORDER BY dependency_type, dependency_id
            """
        ).fetchall()
        assert rows == [
            ("source_registry", "legacy-source"),
            ("unknown_dependency", "unclassified-evidence"),
        ]
        indexes = {
            str(row[1])
            for row in conn.execute(
                "PRAGMA index_list(derived_projection_source_dependencies)"
            ).fetchall()
        }
        assert {
            "idx_derived_projection_dependency_lookup",
            "idx_derived_projection_dependency_source",
        }.issubset(indexes)
        assert conn.execute(
            """
            SELECT name FROM sqlite_master
             WHERE type = 'table'
               AND name = 'derived_projection_source_dependencies__upgrade_v2'
            """
        ).fetchone() is None
