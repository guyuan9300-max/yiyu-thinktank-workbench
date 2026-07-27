from __future__ import annotations

import sys
from pathlib import Path


sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.db import Database
from app.services.data_center_access import DataCenterAccessContext
from app.services.review_narrative import _weekly_mainline_collect_story_web


def _insert_line(
    db: Database,
    line_id: str,
    *,
    sandbox_id: str = "sandbox-a",
    organization_id: str = "org-a",
    visibility: str = "project_public",
    owner_id: str = "owner-a",
    participants: str = "[]",
    client_id: str = "client-a",
) -> None:
    db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, status, stage, summary, intent,
            owner_id, primary_client_id, participant_ids_json, created_at, updated_at,
            visibility_scope
        ) VALUES(?, ?, ?, ?, 'active', '推进中', ?, ?, ?, ?, ?,
                 '2026-07-19T00:00:00', '2026-07-19T00:00:00', ?)
        """,
        (
            line_id,
            sandbox_id,
            organization_id,
            line_id,
            f"{line_id}-摘要",
            f"{line_id}-意图",
            owner_id,
            client_id,
            participants,
            visibility,
        ),
    )
    db.execute(
        """
        INSERT INTO event_line_memory_snapshots(
            id, event_line_id, line_name, current_stage, current_work, recent_decision,
            next_step, created_at, updated_at
        ) VALUES(?, ?, ?, '推进中', ?, ?, ?,
                 '2026-07-19T00:00:00', '2026-07-19T00:00:00')
        """,
        (
            f"snapshot-{line_id}",
            line_id,
            line_id,
            f"{line_id}-当前工作",
            f"{line_id}-最近决策",
            f"{line_id}-下一步",
        ),
    )


def _story(db: Database, line_id: str, *, client_id: str = "client-a", include_personal: bool = False):
    return _weekly_mainline_collect_story_web(
        db,
        Path("/unused"),
        [{"title": line_id, "eventLineId": line_id, "clientId": client_id}],
        access_context=DataCenterAccessContext(
            sandbox_id="sandbox-a",
            organization_id="org-a",
            viewer_user_id="viewer-a",
            role="employee",
            include_personal=include_personal,
        ),
    )


def test_story_web_requires_verified_workspace_and_exact_line_scope(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _insert_line(db, "public-a")
    _insert_line(db, "foreign-sandbox", sandbox_id="sandbox-b")
    _insert_line(db, "foreign-org", organization_id="org-b")
    _insert_line(db, "unknown", visibility="organization_shared")

    assert len(_story(db, "public-a")) == 1
    assert _story(db, "foreign-sandbox") == []
    assert _story(db, "foreign-org") == []
    assert _story(db, "unknown") == []
    assert _weekly_mainline_collect_story_web(
        db,
        Path("/unused"),
        [{"title": "public-a", "eventLineId": "public-a", "clientId": "client-a"}],
        access_context=DataCenterAccessContext(organization_id="org-a", viewer_user_id="viewer-a"),
    ) == []


def test_private_story_web_is_personal_owner_or_participant_only(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    _insert_line(db, "owned", visibility="private", owner_id="viewer-a")
    _insert_line(db, "participant", visibility="self", participants='["viewer-a"]')
    _insert_line(db, "stranger", visibility="personal", owner_id="other")

    assert _story(db, "owned", include_personal=False) == []
    assert len(_story(db, "owned", include_personal=True)) == 1
    assert len(_story(db, "participant", include_personal=True)) == 1
    assert _story(db, "stranger", include_personal=True) == []


def test_story_web_rejects_client_mismatch_and_unrelated_decisions(tmp_path: Path) -> None:
    db = Database(tmp_path / "app.db")
    db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at
        )
        VALUES('client-a', 'sandbox-a', '客户 A', '客户 A', '公益', '陪伴', '', 'active',
               '2026-07-19T00:00:00', '2026-07-19T00:00:00')
        """
    )
    _insert_line(db, "line-a", client_id="client-a")
    for decision_id, title, affected in [
        ("decision-related", "本线决策", '["line-a"]'),
        ("decision-other", "其他项目决策", '["line-other"]'),
    ]:
        db.execute(
            """
            INSERT INTO key_decisions(
                id, client_id, decision_title, decision_body,
                affected_event_line_ids_json, created_at, updated_at
            ) VALUES(?, 'client-a', ?, ?, ?,
                     '2026-07-19T00:00:00', '2026-07-19T00:00:00')
            """,
            (decision_id, title, title, affected),
        )

    assert _story(db, "line-a", client_id="client-b") == []
    stories = _story(db, "line-a")
    assert stories[0]["judgments"] == ["本线决策"]
