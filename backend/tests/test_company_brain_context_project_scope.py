from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.company_brain_context_builder import build_company_brain_context


class _Db:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    def execute(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params)

    def fetchone(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params).fetchall()


def _seed_db() -> _Db:
    db = _Db()
    db.conn.executescript(
        """
        CREATE TABLE source_registry (
            source_id TEXT PRIMARY KEY,
            client_id TEXT,
            project_id TEXT,
            org_id TEXT,
            sandbox_id TEXT,
            status TEXT NOT NULL
        );
        CREATE TABLE atomic_facts (
            id TEXT PRIMARY KEY,
            client_id TEXT NOT NULL,
            subject_text TEXT NOT NULL,
            attribute TEXT NOT NULL,
            value_text TEXT NOT NULL,
            source_type TEXT,
            confidence REAL NOT NULL,
            time_anchor TEXT,
            verification_status TEXT,
            status TEXT NOT NULL,
            source_registry_id TEXT
        );
        CREATE TABLE handbook_entries (
            id TEXT PRIMARY KEY,
            title TEXT,
            content TEXT,
            updated_at TEXT
        );
        """
    )
    db.conn.executemany(
        """INSERT INTO source_registry(
               source_id, client_id, project_id, org_id, sandbox_id, status
           ) VALUES (?, 'client-a', ?, ?, ?, 'active')""",
        [
            ("src-project-a", "project-a", "org-a", "sandbox-a"),
            ("src-project-b", "project-b", "org-a", "sandbox-a"),
            ("src-other-sandbox", "project-a", "org-a", "sandbox-b"),
        ],
    )
    db.conn.executemany(
        """INSERT INTO atomic_facts(
               id, client_id, subject_text, attribute, value_text, source_type,
               confidence, verification_status, status, source_registry_id
           ) VALUES (?, 'client-a', ?, '判断', ?, 'client_official_doc',
                     0.9, 'user_confirmed', 'active', ?)""",
        [
            ("fact-project-a", "项目甲", "仅项目甲", "src-project-a"),
            ("fact-project-b", "项目乙", "仅项目乙", "src-project-b"),
            ("fact-other-sandbox", "其他沙箱", "不得泄漏", "src-other-sandbox"),
        ],
    )
    db.execute(
        "INSERT INTO handbook_entries(id, title, content, updated_at) VALUES ('global', '系统方法', '不属于项目事实', '2026-01-01')"
    )
    return db


def test_project_org_and_sandbox_are_real_sql_constraints() -> None:
    pack = build_company_brain_context(
        _seed_db(),
        client_id="client-a",
        project_id="project-a",
        organization_id="org-a",
        sandbox_id="sandbox-a",
    )

    assert [item["id"] for item in pack.authoritative_facts] == ["fact-project-a"]
    assert pack.method_cards == []
    assert pack.evidence_summary["project_scope_applied"] is True
    assert pack.evidence_summary["organization_scope_applied"] is True
    assert pack.evidence_summary["sandbox_scope_applied"] is True


def test_source_whitelist_cannot_override_project_scope() -> None:
    pack = build_company_brain_context(
        _seed_db(),
        client_id="client-a",
        project_id="project-a",
        organization_id="org-a",
        sandbox_id="sandbox-a",
        source_ids=["src-project-b"],
    )

    assert pack.authoritative_facts == []
    assert pack.candidate_facts == []
