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
        "INSERT INTO source_registry(source_id, client_id, status) VALUES (?, ?, 'active')",
        [("src-a", "client-a"), ("src-b", "client-a"), ("src-foreign", "client-b")],
    )
    db.conn.executemany(
        """INSERT INTO atomic_facts(
               id, client_id, subject_text, attribute, value_text, source_type,
               confidence, verification_status, status, source_registry_id
           ) VALUES (?, ?, ?, '判断', ?, 'client_official_doc', 0.9, 'user_confirmed', 'active', ?)""",
        [
            ("fact-a", "client-a", "甲资料", "只属于来源甲", "src-a"),
            ("fact-b", "client-a", "乙资料", "只属于来源乙", "src-b"),
            # 即使事实行被错误地挂在 client-a，来源权威表属于 client-b，也必须排除。
            ("fact-cross", "client-a", "跨客户资料", "不得泄漏", "src-foreign"),
        ],
    )
    db.execute(
        "INSERT INTO handbook_entries(id, title, content, updated_at) VALUES ('global', '全局方法', '不得混入来源白名单', '2026-01-01')"
    )
    return db


def test_source_ids_are_a_fail_closed_lineage_whitelist() -> None:
    pack = build_company_brain_context(
        _seed_db(),
        client_id="client-a",
        source_ids=["src-a", "src-a", ""],
    )

    assert [fact["id"] for fact in pack.authoritative_facts] == ["fact-a"]
    assert pack.method_cards == []
    assert pack.used_tables == ["atomic_facts"]
    assert pack.evidence_summary["source_scope_applied"] is True
    assert pack.evidence_summary["source_scope_size"] == 1


def test_explicit_empty_source_ids_never_expands_to_all_client_data() -> None:
    pack = build_company_brain_context(
        _seed_db(),
        client_id="client-a",
        source_ids=[],
    )

    assert pack.authoritative_facts == []
    assert pack.candidate_facts == []
    assert pack.method_cards == []
    assert pack.evidence_summary["source_scope_applied"] is True


def test_absent_source_scope_still_requires_active_same_client_authority() -> None:
    pack = build_company_brain_context(_seed_db(), client_id="client-a")

    assert {fact["id"] for fact in pack.authoritative_facts} == {
        "fact-a",
        "fact-b",
    }
    assert [card["id"] for card in pack.method_cards] == ["global"]
    assert pack.evidence_summary["source_scope_applied"] is False


def test_revoked_or_unproven_fact_never_enters_company_brain() -> None:
    db = _seed_db()
    db.execute("UPDATE source_registry SET status = 'revoked' WHERE source_id = 'src-a'")
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, source_type,
            confidence, verification_status, status, source_registry_id
        ) VALUES(
            'fact-orphan', 'client-a', '孤儿资料', '判断', '不得进入模型',
            'client_official_doc', 0.99, 'user_confirmed', 'active', NULL
        )
        """
    )

    pack = build_company_brain_context(db, client_id="client-a")

    assert [fact["id"] for fact in pack.authoritative_facts] == ["fact-b"]


def test_high_confidence_ai_candidate_is_retained_but_never_enters_generation_context() -> None:
    db = _seed_db()
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, source_type,
            confidence, verification_status, status, source_registry_id
        ) VALUES(
            'fact-ai-candidate', 'client-a', 'AI候选', '未经核验判断',
            '即使模型自评很高也不能成为事实', 'ai_extracted', 0.999,
            'unverified', 'active', 'src-a'
        )
        """
    )

    pack = build_company_brain_context(db, client_id="client-a")

    visible_ids = {
        str(fact["id"])
        for fact in (*pack.authoritative_facts, *pack.candidate_facts)
    }
    assert "fact-ai-candidate" not in visible_ids
    # It remains a durable candidate for the dedicated review/promotion flow.
    assert db.fetchone(
        "SELECT verification_status FROM atomic_facts WHERE id='fact-ai-candidate'"
    )["verification_status"] == "unverified"


def test_timeline_requires_authorized_ids_and_keeps_workspace_constraints() -> None:
    db = _seed_db()
    db.conn.executescript(
        """
        CREATE TABLE event_lines (
            id TEXT PRIMARY KEY,
            primary_client_id TEXT,
            sandbox_id TEXT,
            organization_id TEXT
        );
        CREATE TABLE event_line_activities (
            id TEXT PRIMARY KEY,
            event_line_id TEXT,
            happened_at TEXT,
            actor_name TEXT,
            title TEXT,
            summary TEXT
        );
        """
    )
    db.conn.executemany(
        "INSERT INTO event_lines VALUES (?, ?, ?, ?)",
        [
            ("line-a", "client-a", "sandbox-a", "org-a"),
            ("line-b", "client-a", "sandbox-a", "org-a"),
            ("line-other-client", "client-b", "sandbox-a", "org-a"),
            ("line-other-sandbox", "client-a", "sandbox-b", "org-a"),
        ],
    )
    db.conn.executemany(
        "INSERT INTO event_line_activities VALUES (?, ?, ?, 'actor', ?, ?)",
        [
            ("activity-a", "line-a", "2026-07-04", "甲事件", "甲摘要"),
            ("activity-b", "line-b", "2026-07-03", "乙事件", "乙摘要"),
            ("activity-client-b", "line-other-client", "2026-07-02", "跨客户", "不得出现"),
            ("activity-sandbox-b", "line-other-sandbox", "2026-07-01", "跨沙箱", "不得出现"),
        ],
    )

    closed = build_company_brain_context(
        db,
        client_id="client-a",
        include={"timeline": True},
        organization_id="org-a",
        sandbox_id="sandbox-a",
    )
    assert closed.timeline == []

    authorized = build_company_brain_context(
        db,
        client_id="client-a",
        include={"timeline": True},
        organization_id="org-a",
        sandbox_id="sandbox-a",
        allowed_event_line_ids=[
            "line-a",
            "line-other-client",
            "line-other-sandbox",
        ],
    )
    assert [item["id"] for item in authorized.timeline] == ["activity-a"]

    project_only = build_company_brain_context(
        db,
        client_id="client-a",
        project_id="line-b",
        include={"timeline": True},
        organization_id="org-a",
        sandbox_id="sandbox-a",
        allowed_event_line_ids=["line-a", "line-b"],
    )
    assert [item["id"] for item in project_only.timeline] == ["activity-b"]
