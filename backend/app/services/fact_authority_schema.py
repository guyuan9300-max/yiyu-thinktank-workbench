"""Bootstrap and read-only contract for source-bound atomic facts.

Fact extraction, contradiction detection, smart import and source lifecycle
operations all depend on the same authority structures.  They may write
business rows, but they must not create or alter schema while handling a
business request.  This module is the single bootstrap installer for those
fact-authority tables and columns; runtime paths call only
``require_fact_authority_schema``.
"""

from __future__ import annotations

from typing import Any


def _table_exists(db: Any, table_name: str) -> bool:
    row = db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    )
    return row is not None


def ensure_fact_authority_schema(db: Any) -> None:
    """Create fact authority structures during database initialization only."""

    from app.services.atomic_fact_confidence_history import ensure_schema as ensure_confidence_schema
    from app.services.source_registry_store import ensure_schema as ensure_source_registry_schema

    ensure_source_registry_schema(db)
    ensure_confidence_schema(db)

    if _table_exists(db, "atomic_facts"):
        db.ensure_column("atomic_facts", "source_registry_id", "TEXT")
        db.ensure_column("atomic_facts", "source_revoked_by_command_id", "TEXT")
        db.ensure_column("atomic_facts", "status_before_source_revoke", "TEXT")
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_atomic_facts_source_registry "
            "ON atomic_facts (source_registry_id)"
        )

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS atomic_fact_source_evidence (
            fact_id TEXT NOT NULL,
            client_id TEXT NOT NULL,
            source_v2_document_id TEXT NOT NULL,
            source_v2_chunk_id TEXT NOT NULL DEFAULT '',
            source_registry_id TEXT NOT NULL DEFAULT '',
            source_lifecycle_version INTEGER NOT NULL DEFAULT 0,
            source_content_hash TEXT NOT NULL DEFAULT '',
            evidence_text TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(fact_id, source_v2_document_id, source_v2_chunk_id),
            FOREIGN KEY(fact_id) REFERENCES atomic_facts(id) ON DELETE CASCADE,
            FOREIGN KEY(source_v2_document_id) REFERENCES v2_documents(id) ON DELETE CASCADE
        )
        """
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_atomic_fact_source_evidence_document "
        "ON atomic_fact_source_evidence(client_id, source_v2_document_id, fact_id)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_atomic_fact_source_evidence_authority "
        "ON atomic_fact_source_evidence(client_id, source_registry_id, fact_id)"
    )
    require_fact_authority_schema(db)


def require_fact_authority_schema(db: Any) -> None:
    """Verify fact authority structures without creating or repairing them."""

    from app.services.runtime_schema_contracts import (
        FACT_AUTHORITY_SCHEMA,
        require_runtime_schema_contract,
    )

    require_runtime_schema_contract(db, FACT_AUTHORITY_SCHEMA)
