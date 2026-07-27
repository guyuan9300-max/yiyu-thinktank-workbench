from __future__ import annotations

import sqlite3

from app.services.entity_extractor import extract_by_rules
from app.services.narrative_collector import _collect_persons, _collect_time_anchors


P0_FRONTEND_FACTS = """
项目负责人：林晓岚，负责二期试点统筹与复盘确认。
财务负责人：周远，负责预算核验，不负责课程执行。
课程负责人：陈澄，负责教师培训与课程落地，不负责预算审批。
试点周期：2026 年 8 月 1 日至 2027 年 1 月 31 日，共 6 个月。
2026 年 7 月 29 日前必须完成教师培训排期表。
二期预算上限：48 万元；不得与一期的 30 万元预算混合。
"""


def test_frontend_project_facts_are_not_lost_when_llm_worker_is_off() -> None:
    entities = extract_by_rules(P0_FRONTEND_FACTS)

    people = {
        entity.normalized_name: entity.attributes.get("role")
        for entity in entities
        if entity.entity_type == "person"
    }
    dates = {
        entity.normalized_name
        for entity in entities
        if entity.entity_type == "date"
    }
    amounts = {
        entity.normalized_name
        for entity in entities
        if entity.entity_type == "amount"
    }

    assert people == {
        "林晓岚": "项目负责人",
        "周远": "财务负责人",
        "陈澄": "课程负责人",
    }
    assert dates == {"2026-08-01", "2027-01-31", "2026-07-29"}
    assert amounts == {"48万元", "30万元"}


def test_role_person_rule_rejects_unconfirmed_placeholders() -> None:
    entities = extract_by_rules("项目负责人：待定。联系人：暂无。负责人：另行确认。")

    assert not [entity for entity in entities if entity.entity_type == "person"]


class _FactRows:
    def __init__(self) -> None:
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            CREATE TABLE entities(
                id TEXT PRIMARY KEY,
                client_id TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                status TEXT NOT NULL,
                display_name TEXT NOT NULL,
                confidence REAL NOT NULL
            );
            CREATE TABLE entity_mentions(
                id TEXT PRIMARY KEY,
                entity_id TEXT NOT NULL,
                v2_document_id TEXT NOT NULL
            );
            INSERT INTO entities VALUES
                ('person-1', 'client-1', 'person', 'active', '林晓岚', 0.95),
                ('date-1', 'client-1', 'date', 'active', '2026 年 8 月 1 日', 0.90);
            INSERT INTO entity_mentions VALUES
                ('mention-person-1', 'person-1', 'v2doc-1'),
                ('mention-date-1', 'date-1', 'v2doc-1');
            """
        )

    def fetchall(self, query: str, params: tuple = ()) -> list[sqlite3.Row]:
        return list(self.connection.execute(query, params).fetchall())


def test_single_high_confidence_project_fact_reaches_narrative_candidates() -> None:
    db = _FactRows()

    people = _collect_persons(db, "client-1", 10, ("v2doc-1",))  # type: ignore[arg-type]
    dates = _collect_time_anchors(db, "client-1", 10, ("v2doc-1",))  # type: ignore[arg-type]

    assert [item.name for item in people] == ["林晓岚"]
    assert [item.text for item in dates] == ["2026 年 8 月 1 日"]


def test_single_low_confidence_fact_stays_out_of_narrative_candidates() -> None:
    db = _FactRows()
    db.connection.executescript(
        """
        INSERT INTO entities VALUES
            ('person-low', 'client-1', 'person', 'active', '疑似负责人', 0.60),
            ('date-low', 'client-1', 'date', 'active', '明年春天', 0.60);
        INSERT INTO entity_mentions VALUES
            ('mention-person-low', 'person-low', 'v2doc-1'),
            ('mention-date-low', 'date-low', 'v2doc-1');
        """
    )

    people = _collect_persons(db, "client-1", 10, ("v2doc-1",))  # type: ignore[arg-type]
    dates = _collect_time_anchors(db, "client-1", 10, ("v2doc-1",))  # type: ignore[arg-type]

    assert [item.name for item in people] == ["林晓岚"]
    assert [item.text for item in dates] == ["2026 年 8 月 1 日"]
