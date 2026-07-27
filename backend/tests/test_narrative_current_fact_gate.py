from __future__ import annotations

from pathlib import Path

from app.db import Database
from app.services.historical_material_resolver import ExtractedReference, find_candidates
from app.services.narrative_collector import _collect_atomic_facts


def _seed_client(db: Database, *, now: str) -> None:
    db.execute(
        """
        INSERT INTO sandboxes(
            id, kind, name, status, organization_id, organization_name,
            created_at, updated_at
        ) VALUES('sandbox-current-fact', 'organization', '测试沙箱', 'active',
                 'org-current-fact', '测试组织', ?, ?)
        """,
        (now, now),
    )
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage,
            created_at, updated_at
        ) VALUES('client-current-fact', 'sandbox-current-fact', '测试客户', '', '', '',
                 '', '', ?, ?)
        """,
        (now, now),
    )
    db.execute(
        """
        INSERT INTO source_registry(
            source_id, source_type, source_channel, source_owner,
            client_id, org_id, sandbox_id, source_time, capture_time,
            visibility_scope, content_hash, version_id, source_role,
            raw_reference, status, created_at, updated_at, lifecycle_version
        ) VALUES(
            'doc-current-fact', 'workbench_file', 'workbench_upload', 'tester',
            'client-current-fact', 'org-current-fact', 'sandbox-current-fact',
            ?, ?, 'org', 'sha256-current-fact', 'v1', 'file',
            'doc-current-fact', 'active', ?, ?, 1
        )
        """,
        (now, now, now, now),
    )


def _insert_fact(
    db: Database,
    *,
    fact_id: str,
    value: str,
    status: str,
    created_at: str,
) -> None:
    db.execute(
        """
        INSERT INTO atomic_facts(
            id, client_id, subject_text, attribute, value_text, value_normalized,
            confidence, source_v2_document_id, source_registry_id,
            verification_status, validity_status, status, created_at, updated_at
        ) VALUES(?, 'client-current-fact', '项目甲', '项目状态', ?, ?, 0.95,
                 'doc-current-fact', 'doc-current-fact',
                 'verified', 'current', ?, ?, ?)
        """,
        (fact_id, value, value, status, created_at, created_at),
    )


def test_current_narrative_excludes_superseded_fact_but_keeps_active_replacement(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "app.db")
    now = "2026-07-20T10:00:00"
    _seed_client(db, now=now)

    _insert_fact(
        db,
        fact_id="fact-old",
        value="仍处于筹备期",
        status="superseded",
        created_at="2026-07-19T10:00:00",
    )
    _insert_fact(
        db,
        fact_id="fact-current",
        value="已经正式启动",
        status="active",
        created_at=now,
    )

    grouped = _collect_atomic_facts(
        db,
        "client-current-fact",
        20,
        ("doc-current-fact",),
    )

    assert [fact.id for fact in grouped["项目状态"]] == ["fact-current"]
    assert all(fact.value != "仍处于筹备期" for fact in grouped["项目状态"])


def test_explicit_historical_reference_can_find_superseded_fact(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    now = "2026-07-20T10:00:00"
    _seed_client(db, now=now)
    _insert_fact(
        db,
        fact_id="fact-old-budget",
        value="原预算为300万元",
        status="superseded",
        created_at=now,
    )

    candidates = find_candidates(
        db,
        ExtractedReference(
            ref_text="以前的300万元预算",
            ref_type="amount_reference",
            hint_amount="300",
        ),
        "client-current-fact",
    )

    old = next(candidate for candidate in candidates if candidate.candidate_id == "fact-old-budget")
    assert "历史事实（已被替代）" in old.candidate_summary
    assert "事实状态=superseded" in old.match_reasons
