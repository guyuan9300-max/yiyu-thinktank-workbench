from __future__ import annotations

import sqlite3

from app.services.data_center_access import (
    DataCenterAccessContext,
    build_document_access_where,
    build_ingest_event_access_where,
    build_memory_fact_access_where,
)


def _ids(conn: sqlite3.Connection, sql: str, params: tuple[object, ...]) -> list[str]:
    return [str(row[0]) for row in conn.execute(sql, params).fetchall()]


def test_data_center_access_requires_exact_sandbox_and_owner_for_personal_data() -> None:
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE clients(id TEXT PRIMARY KEY, sandbox_id TEXT NOT NULL);
        CREATE TABLE documents(
            id TEXT PRIMARY KEY, client_id TEXT NOT NULL, is_searchable INTEGER,
            lifecycle_status TEXT, visibility_scope TEXT, content_domain TEXT,
            owner_user_id TEXT, organization_id TEXT, department_id TEXT,
            department_ids_json TEXT, path TEXT DEFAULT '',
            original_source_path TEXT DEFAULT '', document_family_id TEXT DEFAULT '',
            origin_id TEXT DEFAULT ''
        );
        CREATE TABLE v2_documents(
            id TEXT PRIMARY KEY, document_id TEXT NOT NULL, client_id TEXT NOT NULL,
            is_searchable INTEGER, lifecycle_status TEXT, visibility_scope TEXT,
            content_domain TEXT, owner_user_id TEXT, organization_id TEXT,
            department_id TEXT, department_ids_json TEXT, original_path TEXT DEFAULT '',
            managed_path TEXT DEFAULT '', document_family_id TEXT DEFAULT '',
            origin_id TEXT DEFAULT ''
        );
        CREATE TABLE source_registry(
            source_id TEXT PRIMARY KEY, client_id TEXT NOT NULL,
            raw_reference TEXT, status TEXT
        );
        CREATE TABLE memory_facts(
            id TEXT PRIMARY KEY, sandbox_id TEXT, lifecycle_status TEXT,
            visibility_scope TEXT, content_domain TEXT, owner_user_id TEXT,
            organization_id TEXT, department_id TEXT, department_ids_json TEXT
        );
        CREATE TABLE data_center_ingest_events(
            id TEXT PRIMARY KEY, sandbox_id TEXT, lifecycle_status TEXT,
            visibility_scope TEXT, content_domain TEXT, owner_user_id TEXT,
            organization_id TEXT, department_id TEXT, department_ids_json TEXT
        );
        """
    )
    conn.executemany(
        "INSERT INTO clients(id, sandbox_id) VALUES(?, ?)",
        [("client_a", "sbx_a"), ("client_b", "sbx_b")],
    )
    for suffix, client_id, visibility, owner in (
        ("a_public", "client_a", "project_public", ""),
        ("a_own", "client_a", "self", "viewer_a"),
        ("a_other", "client_a", "self", "viewer_other"),
        ("b_public", "client_b", "project_public", ""),
    ):
        conn.execute(
            """INSERT INTO documents(
                   id, client_id, is_searchable, lifecycle_status,
                   visibility_scope, content_domain, owner_user_id,
                   organization_id, department_id, department_ids_json
               ) VALUES(?, ?, 1, 'active', ?, ?, ?, '', '', '[]')""",
            (f"doc_{suffix}", client_id, visibility, "personal" if visibility == "self" else "work", owner),
        )
        conn.execute(
            """INSERT INTO v2_documents(
                   id, document_id, client_id, is_searchable, lifecycle_status,
                   visibility_scope, content_domain, owner_user_id,
                   organization_id, department_id, department_ids_json
               ) VALUES(?, ?, ?, 1, 'active', ?, ?, ?, '', '', '[]')""",
            (f"v2_{suffix}", f"doc_{suffix}", client_id, visibility, "personal" if visibility == "self" else "work", owner),
        )
    # A corrupt derivative must not be able to relabel a foreign raw document
    # with an in-sandbox client id.
    conn.execute(
        """INSERT INTO v2_documents(
               id, document_id, client_id, is_searchable, lifecycle_status,
               visibility_scope, content_domain, owner_user_id,
               organization_id, department_id, department_ids_json
           ) VALUES('v2_spoof', 'doc_b_public', 'client_a', 1,
                    'active', 'project_public', 'work', '', '', '', '[]')"""
    )
    # Personal owner visibility is a deliberate exception to searchable=0;
    # lifecycle/source revocation must not accidentally remove that existing rule.
    conn.execute("UPDATE documents SET is_searchable=0 WHERE id='doc_a_own'")
    conn.execute("UPDATE v2_documents SET is_searchable=0 WHERE id='v2_a_own'")
    for table in ("memory_facts", "data_center_ingest_events"):
        conn.executemany(
            f"INSERT INTO {table} VALUES(?, ?, 'active', ?, ?, ?, '', '', '[]')",
            [
                (f"{table}_a_public", "sbx_a", "project_public", "work", ""),
                (f"{table}_a_own", "sbx_a", "self", "personal", "viewer_a"),
                (f"{table}_a_other", "sbx_a", "self", "personal", "viewer_other"),
                (f"{table}_b_public", "sbx_b", "project_public", "work", ""),
            ],
        )

    context = DataCenterAccessContext(
        sandbox_id="sbx_a",
        viewer_user_id="viewer_a",
        role="admin",
        include_personal=True,
    )
    document_access = build_document_access_where("vd", "d", context)
    assert _ids(
        conn,
        "SELECT d.id FROM v2_documents vd JOIN documents d ON d.id = vd.document_id "
        f"WHERE {document_access.sql} ORDER BY d.id",
        document_access.params,
    ) == ["doc_a_own", "doc_a_public"]

    for table, builder in (
        ("memory_facts", build_memory_fact_access_where),
        ("data_center_ingest_events", build_ingest_event_access_where),
    ):
        access = builder("item", context)
        assert _ids(
            conn,
            f"SELECT item.id FROM {table} item WHERE {access.sql} ORDER BY item.id",
            access.params,
        ) == [f"{table}_a_own", f"{table}_a_public"]


def test_data_center_access_without_frozen_sandbox_fails_closed() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE memory_facts(id TEXT, sandbox_id TEXT, lifecycle_status TEXT, "
        "visibility_scope TEXT, content_domain TEXT, owner_user_id TEXT, "
        "organization_id TEXT, department_id TEXT, department_ids_json TEXT)"
    )
    conn.execute(
        "INSERT INTO memory_facts VALUES('secret', 'sbx_b', 'active', "
        "'project_public', 'work', '', '', '', '[]')"
    )

    access = build_memory_fact_access_where("mf", DataCenterAccessContext(role="admin"))

    assert _ids(
        conn,
        f"SELECT mf.id FROM memory_facts mf WHERE {access.sql}",
        access.params,
    ) == []
