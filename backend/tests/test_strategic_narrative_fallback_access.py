from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app.db import Database
from app.services.data_center_access import DataCenterAccessContext
from app.services.narrative_collector import (
    GlossaryTerm,
    _collect_dimension_chunks,
    _retrieve_top_chunks,
    _retrieve_visible_meeting_notes,
)
from app.services.strategic_narrative_semantic_retriever import retrieve_dimension


SANDBOX = "sandbox-narrative-acl"
ORG = "org-narrative-acl"
CLIENT = "client-narrative-acl"
VIEWER = "viewer-narrative-acl"
TERM = "星河项目"


def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "app.db")
    db.execute(
        """
        INSERT INTO clients(id, sandbox_id, name, alias, domain, type, intro, stage, created_at, updated_at)
        VALUES(?, ?, '权限客户', '权限客户', '', '', '', '', '2026-07-19', '2026-07-19')
        """,
        (CLIENT, SANDBOX),
    )
    db.execute(
        """
        INSERT OR IGNORE INTO task_lists(id, sandbox_id, name, color, sort_order, is_default)
        VALUES('list-narrative-acl', ?, '权限任务', '#000000', 0, 0)
        """,
        (SANDBOX,),
    )
    return db


def _context(**overrides) -> DataCenterAccessContext:
    values = {
        "sandbox_id": SANDBOX,
        "organization_id": ORG,
        "viewer_user_id": VIEWER,
        "role": "employee",
        "department_ids": ("department-visible",),
        "include_personal": False,
        "include_inactive": False,
    }
    values.update(overrides)
    return DataCenterAccessContext(**values)


def _insert_chunk(
    db: Database,
    suffix: str,
    honeytoken: str,
    *,
    organization_id: str = ORG,
    owner_user_id: str = VIEWER,
    department_id: str = "",
    visibility_scope: str = "project_public",
    content_domain: str = "work",
    lifecycle_status: str = "active",
) -> None:
    document_id = f"document-{suffix}"
    v2_id = f"v2-{suffix}"
    section_id = f"section-{suffix}"
    common = (
        organization_id,
        department_id,
        owner_user_id,
        visibility_scope,
        content_domain,
        lifecycle_status,
    )
    db.execute(
        """
        INSERT INTO documents(
            id, client_id, title, path, kind, source, excerpt, tags_json, created_at,
            is_searchable, organization_id, department_id, department_ids_json,
            owner_user_id, visibility_scope, content_domain, lifecycle_status
        ) VALUES(?, ?, ?, ?, 'txt', 'test', '', '[]', '2026-07-19', 1, ?, ?, '[]', ?, ?, ?, ?)
        """,
        (document_id, CLIENT, f"{TERM}-{suffix}", f"/{suffix}.txt", *common),
    )
    db.execute(
        """
        INSERT INTO v2_documents(
            id, client_id, document_id, original_path, managed_path, file_name, kind,
            imported_at, updated_at, is_searchable, organization_id, department_id,
            department_ids_json, owner_user_id, visibility_scope, content_domain,
            lifecycle_status
        ) VALUES(?, ?, ?, ?, ?, ?, 'txt', '2026-07-19', '2026-07-19', 1, ?, ?, '[]', ?, ?, ?, ?)
        """,
        (v2_id, CLIENT, document_id, f"/{suffix}.txt", f"/{suffix}.md", f"{suffix}.txt", *common),
    )
    db.execute(
        """
        INSERT INTO v2_sections(id, v2_document_id, section_index, title, content, searchable_text, created_at)
        VALUES(?, ?, 0, ?, ?, ?, '2026-07-19')
        """,
        (section_id, v2_id, suffix, honeytoken, honeytoken),
    )
    db.execute(
        """
        INSERT INTO v2_chunks(id, v2_document_id, v2_section_id, chunk_index, content, searchable_text, created_at)
        VALUES(?, ?, ?, 0, ?, ?, '2026-07-19')
        """,
        (f"chunk-{suffix}", v2_id, section_id, honeytoken, honeytoken),
    )


def _insert_event_line(
    db: Database,
    event_line_id: str,
    *,
    sandbox_id: str = SANDBOX,
    organization_id: str = ORG,
    status: str = "active",
    visibility_scope: str = "project_public",
    owner_id: str = VIEWER,
    primary_client_id: str = CLIENT,
) -> None:
    db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, status, owner_id,
            primary_client_id, participant_ids_json, visibility_scope, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, '[]', ?, '2026-07-19', '2026-07-19')
        """,
        (
            event_line_id,
            sandbox_id,
            organization_id,
            event_line_id,
            status,
            owner_id,
            primary_client_id,
            visibility_scope,
        ),
    )


def _insert_task(
    db: Database,
    task_id: str,
    marker: str,
    *,
    sandbox_id: str = SANDBOX,
    organization_id: str = ORG,
    creator_id: str = VIEWER,
    owner_id: str = VIEWER,
    status: str = "active",
    scope_mode: str = "COLLAB_SHARED",
    event_line_id: str = "event-visible",
    collaborator_id: str = "",
) -> None:
    db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status, priority,
            list_id, creator_id, owner_id, owner_name, progress_status, ddl,
            scope_mode, event_line_id, source_type, tags_json, tag_ids_json,
            created_at, updated_at, client_id
        ) VALUES(?, ?, ?, ?, ?, ?, 'normal', 'list-narrative-acl', ?, ?, '',
                 'todo', '', ?, ?, 'manual', '[]', '[]', '2026-07-19', '2026-07-19', ?)
        """,
        (
            task_id,
            sandbox_id,
            organization_id,
            f"{TERM}-{marker}",
            marker,
            status,
            creator_id,
            owner_id,
            scope_mode,
            event_line_id,
            CLIENT,
        ),
    )
    if collaborator_id:
        db.execute(
            """
            INSERT INTO task_collaborators(task_id, organization_id, user_id, inbox_status, created_at, updated_at)
            VALUES(?, ?, ?, 'accepted', '2026-07-19', '2026-07-19')
            """,
            (task_id, organization_id, collaborator_id),
        )


def _insert_review(
    db: Database,
    suffix: str,
    task_id: str,
    marker: str,
    *,
    submitted: bool = True,
    organization_id: str = ORG,
    content_domain: str = "work",
    user_id: str = VIEWER,
) -> None:
    review_id = f"review-{suffix}"
    week_label = f"2026-W29-{suffix}"
    db.execute(
        """
        INSERT INTO weekly_reviews(
            id, sandbox_id, organization_id, week_label, operator_id, user_id,
            summary, submitted_at, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, '', ?, '2026-07-19', '2026-07-19')
        """,
        (
            review_id,
            SANDBOX,
            organization_id,
            week_label,
            user_id,
            user_id,
            "2026-07-19" if submitted else "",
        ),
    )
    db.execute(
        """
        INSERT INTO weekly_review_task_entries(
            id, organization_id, review_id, task_id, user_id, week_label,
            content_domain, note, reviewed_at, created_at, updated_at
        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, '2026-07-19', '2026-07-19', '2026-07-19')
        """,
        (
            f"entry-{suffix}",
            organization_id,
            review_id,
            task_id,
            user_id,
            week_label,
            content_domain,
            f"{TERM}-{marker}",
        ),
    )


def test_like_degradation_forwards_the_frozen_access_context(tmp_path: Path) -> None:
    db = _db(tmp_path)
    context = _context()
    captured = {}

    def fallback(*args, **kwargs):
        captured.update(kwargs)
        return [(TERM, "可见资料", "可见内容")]

    result = retrieve_dimension(
        db,
        CLIENT,
        "business_intro",
        semantic_enabled=False,
        like_keywords=(TERM,),
        like_fallback_fn=fallback,
        viewer_user_id=VIEWER,
        access_context=context,
    )

    assert captured["access_context"] is context
    assert result.retrieval_mode == "legacy_like_only"
    assert [chunk.excerpt for chunk in result.chunks] == ["可见内容"]

    captured.clear()
    denied = retrieve_dimension(
        db,
        CLIENT,
        "business_intro",
        semantic_enabled=False,
        like_keywords=(TERM,),
        like_fallback_fn=fallback,
        viewer_user_id=VIEWER,
        access_context=None,
    )
    assert denied.chunks == []
    assert denied.fallback_reason == "access_context_incomplete"
    assert captured == {}


def test_like_fallback_enforces_scope_department_private_and_lifecycle(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _insert_chunk(db, "visible-owner", f"{TERM} VISIBLE_OWNER")
    _insert_chunk(
        db,
        "visible-department",
        f"{TERM} VISIBLE_DEPARTMENT",
        owner_user_id="other-user",
        department_id="department-visible",
    )
    _insert_chunk(db, "cross-org", f"{TERM} HONEY_CROSS_ORG", organization_id="org-other")
    _insert_chunk(
        db,
        "ceo-only",
        f"{TERM} VISIBLE_CEO_ROLE",
        owner_user_id="other-user",
        department_id="department-other",
    )
    _insert_chunk(
        db,
        "private-other",
        f"{TERM} HONEY_PRIVATE_OTHER",
        owner_user_id="other-user",
        visibility_scope="private",
        content_domain="private",
    )
    _insert_chunk(db, "deleted", f"{TERM} HONEY_DELETED", lifecycle_status="deleted")

    rows = _retrieve_top_chunks(db, CLIENT, (TERM,), limit=20, access_context=_context(include_personal=True))
    text = "\n".join(excerpt for _, _, excerpt in rows)

    assert "VISIBLE_OWNER" in text
    assert "VISIBLE_DEPARTMENT" in text
    assert "VISIBLE_CEO_ROLE" not in text
    assert "HONEY_CROSS_ORG" not in text
    assert "HONEY_PRIVATE_OTHER" not in text
    assert "HONEY_DELETED" not in text
    assert _retrieve_top_chunks(db, CLIENT, (TERM,), access_context=_context(sandbox_id="sandbox-other")) == []
    assert _retrieve_top_chunks(db, CLIENT, (TERM,), access_context=None) == []
    ceo_rows = _retrieve_top_chunks(
        db,
        CLIENT,
        (TERM,),
        limit=20,
        access_context=_context(role="ceo", department_ids=()),
    )
    assert "VISIBLE_CEO_ROLE" in "\n".join(excerpt for _, _, excerpt in ceo_rows)


def test_structured_narrative_sources_use_task_acl_and_fail_closed_meetings(
    tmp_path: Path, monkeypatch
) -> None:
    db = _db(tmp_path)
    _insert_event_line(db, "event-visible")
    _insert_event_line(db, "event-deleted", status="deleted")
    _insert_event_line(db, "event-private", visibility_scope="private", owner_id="other-user")

    _insert_task(db, "task-visible", "VISIBLE_TASK")
    _insert_task(db, "task-cross-sandbox", "HONEY_CROSS_SANDBOX", sandbox_id="sandbox-other")
    _insert_task(db, "task-cross-org", "HONEY_CROSS_ORG", organization_id="org-other")
    _insert_task(db, "task-deleted", "HONEY_DELETED_TASK", status="deleted")
    _insert_task(
        db,
        "task-revoked",
        "HONEY_REVOKED_TASK",
        creator_id="other-user",
        owner_id="other-user",
    )
    _insert_task(db, "task-personal", "HONEY_PERSONAL_TASK", scope_mode="PERSONAL_ONLY")
    _insert_task(db, "task-deleted-event", "HONEY_DELETED_EVENT", event_line_id="event-deleted")
    _insert_task(
        db,
        "task-private-event",
        "HONEY_PRIVATE_EVENT",
        event_line_id="event-private",
    )

    _insert_review(db, "visible", "task-visible", "VISIBLE_REVIEW")
    _insert_review(db, "draft", "task-visible", "HONEY_DRAFT_REVIEW", submitted=False)
    _insert_review(
        db,
        "private-other",
        "task-visible",
        "HONEY_PRIVATE_REVIEW",
        content_domain="private",
        user_id="other-user",
    )
    _insert_review(db, "deleted-task", "task-deleted", "HONEY_DELETED_TASK_REVIEW")
    db.execute(
        """
        INSERT INTO meetings(id, client_id, title, stage, transcript_text, created_at, updated_at)
        VALUES('meeting-honey', ?, '不应读取', '', ?, '2026-07-19', '2026-07-19')
        """,
        (CLIENT, f"{TERM} HONEY_MEETING_TRANSCRIPT"),
    )

    monkeypatch.setattr(
        "app.services.strategic_narrative_semantic_retriever.retrieve_dimension",
        lambda *args, **kwargs: SimpleNamespace(chunks=[]),
    )
    chunks = _collect_dimension_chunks(
        db,
        CLIENT,
        [GlossaryTerm(canonical_name=TERM, aliases=[], category="项目", definition="")],
        viewer_user_id=VIEWER,
        access_context=_context(),
    )["business_intro"]
    text = "\n".join(chunk.excerpt for chunk in chunks)

    assert "VISIBLE_TASK" in text
    assert "VISIBLE_REVIEW" in text
    for honeytoken in (
        "HONEY_CROSS_SANDBOX",
        "HONEY_CROSS_ORG",
        "HONEY_DELETED_TASK",
        "HONEY_REVOKED_TASK",
        "HONEY_PERSONAL_TASK",
        "HONEY_DELETED_EVENT",
        "HONEY_PRIVATE_EVENT",
        "HONEY_DRAFT_REVIEW",
        "HONEY_PRIVATE_REVIEW",
        "HONEY_DELETED_TASK_REVIEW",
        "HONEY_MEETING_TRANSCRIPT",
    ):
        assert honeytoken not in text
    assert _retrieve_visible_meeting_notes(db, CLIENT, TERM, _context()) == []
