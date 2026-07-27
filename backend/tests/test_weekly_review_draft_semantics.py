"""Weekly-review draft command boundaries."""
from __future__ import annotations

import sys
import inspect
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

import app.main as app_main
from app.main import create_app


def test_draft_remains_unsubmitted_and_never_emits_cloud_calls(tmp_path: Path, monkeypatch) -> None:
    """Saving a draft must not turn into a submitted organization review."""
    cloud_calls: list[tuple[str, str]] = []

    def record_cloud_call(method: str, url: str, **_kwargs) -> httpx.Response:
        cloud_calls.append((method, url))
        return httpx.Response(200, json={})

    monkeypatch.setattr(app_main.httpx, "request", record_cloud_call)

    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        response = client.post(
            "/api/v1/reviews/weekly/draft",
            json={
                "weekLabel": "2026-W29",
                "workFreeNote": "尚未提交的草稿",
                "personalGrowthNote": "",
                "personalPrivateNote": "",
                "taskEntries": [],
            },
        )

        stored = db.fetchone(
            "SELECT payload_json FROM weekly_review_drafts WHERE week_label = ?",
            ("2026-W29",),
        )
        growth_event_count = db.scalar(
            "SELECT COUNT(1) FROM growth_signal_events WHERE source_type = 'weekly_review'"
        )
        memory_fact_count = db.scalar(
            "SELECT COUNT(1) FROM memory_facts WHERE source_type = 'weekly_review'"
        )
        ingest_event_count = db.scalar(
            "SELECT COUNT(1) FROM data_center_ingest_events WHERE source_type = 'weekly_review'"
        )
        history = client.get("/api/v1/reviews/history")

    assert response.status_code == 200, response.text
    assert response.json()["currentReview"]["submittedAt"] == ""
    assert history.status_code == 200
    assert history.json()["items"] == []
    assert cloud_calls == []
    assert stored is not None
    assert json.loads(stored["payload_json"])["workFreeNote"] == "尚未提交的草稿"
    assert db.scalar("SELECT COUNT(1) FROM weekly_reviews WHERE week_label = '2026-W29'") == 0
    assert growth_event_count == 0
    assert memory_fact_count == 0
    assert ingest_event_count == 0


def test_explicit_submit_publishes_the_review_to_the_data_center(tmp_path: Path) -> None:
    """The submit command, rather than draft autosave, owns publication."""
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        response = client.post(
            "/api/v1/reviews/weekly",
            json={
                "weekLabel": "2026-W29",
                "workFreeNote": "已经确认的正式复盘",
                "personalGrowthNote": "",
                "personalPrivateNote": "",
                "taskEntries": [],
            },
        )

        stored = db.fetchone(
            "SELECT submitted_at FROM weekly_reviews WHERE week_label = ?",
            ("2026-W29",),
        )
        versions = db.fetchall(
            "SELECT revision, source_snapshot_json FROM weekly_review_versions WHERE week_label = ?",
            ("2026-W29",),
        )
        ingest_event_count = db.scalar(
            "SELECT COUNT(1) FROM data_center_ingest_events WHERE source_type = 'weekly_review'"
        )
        history = client.get("/api/v1/reviews/history")

    assert response.status_code == 200, response.text
    assert stored is not None
    assert stored["submitted_at"]
    assert len(versions) == 1
    assert versions[0]["revision"] == 1
    assert json.loads(versions[0]["source_snapshot_json"])["review"]["workFreeNote"] == "已经确认的正式复盘"
    assert ingest_event_count == 1
    assert history.status_code == 200
    assert history.json()["items"] == [
        {
            "weekLabel": "2026-W29",
            "submittedAt": stored["submitted_at"],
            "workItemCount": 0,
            "personalItemCount": 0,
        }
    ]


def test_formal_submit_rolls_back_when_confirmed_memory_writeback_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A review cannot commit while its confirmed cyclic-memory writeback failed."""

    def fail_writeback(*_args, **_kwargs):
        raise RuntimeError("forced_weekly_memory_writeback_failure")

    monkeypatch.setattr(app_main, "record_weekly_review_writeback", fail_writeback)
    with TestClient(create_app(tmp_path / "data"), raise_server_exceptions=False) as client:
        db = client.app.state.app_state.db
        response = client.post(
            "/api/v1/reviews/weekly",
            json={
                "weekLabel": "2026-W30",
                "workFreeNote": "必须和记忆写回一起提交",
                "personalGrowthNote": "",
                "personalPrivateNote": "",
                "taskEntries": [],
            },
        )
        review_count = db.scalar(
            "SELECT COUNT(1) FROM weekly_reviews WHERE week_label='2026-W30'"
        )
        version_count = db.scalar(
            "SELECT COUNT(1) FROM weekly_review_versions WHERE week_label='2026-W30'"
        )
        outbox_count = db.scalar(
            "SELECT COUNT(1) FROM data_center_ingest_outbox WHERE job_type='weekly_review_publish'"
        )
        draft_count = db.scalar(
            "SELECT COUNT(1) FROM weekly_review_drafts WHERE week_label='2026-W30'"
        )

    assert response.status_code == 500
    assert review_count == 0
    assert version_count == 0
    assert outbox_count == 0
    assert draft_count == 1


def test_formal_submit_reports_pending_and_idempotently_resumes_data_highway(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A failed materialization is durable partial state, never a false HTTP 200."""

    original_ingest = app_main.ingest_weekly_review_by_id

    def fail_ingest(*_args, **_kwargs):
        raise RuntimeError("forced_weekly_ingest_failure")

    monkeypatch.setattr(app_main, "ingest_weekly_review_by_id", fail_ingest)
    payload = {
        "weekLabel": "2026-W31",
        "workFreeNote": "第一次结算中断，第二次安全续接",
        "personalGrowthNote": "",
        "personalPrivateNote": "",
        "taskEntries": [],
    }
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        first = client.post("/api/v1/reviews/weekly", json=payload)
        after_first = db.fetchone(
            """
            SELECT state, attempt_count, last_error_code
              FROM data_center_ingest_outbox
             WHERE job_type='weekly_review_publish'
            """
        )
        first_version_count = db.scalar(
            "SELECT COUNT(1) FROM weekly_review_versions WHERE week_label='2026-W31'"
        )
        first_ingest_count = db.scalar(
            "SELECT COUNT(1) FROM data_center_ingest_events WHERE source_type='weekly_review'"
        )

        monkeypatch.setattr(app_main, "ingest_weekly_review_by_id", original_ingest)
        second = client.post("/api/v1/reviews/weekly", json=payload)
        after_second = db.fetchone(
            """
            SELECT state, attempt_count, completed_at, last_error_code
              FROM data_center_ingest_outbox
             WHERE job_type='weekly_review_publish'
            """
        )
        second_version_count = db.scalar(
            "SELECT COUNT(1) FROM weekly_review_versions WHERE week_label='2026-W31'"
        )
        second_ingest_count = db.scalar(
            "SELECT COUNT(1) FROM data_center_ingest_events WHERE source_type='weekly_review'"
        )

    assert first.status_code == 503, first.text
    assert first.json()["detail"]["code"] == "weekly_review_data_highway_pending"
    assert after_first is not None
    assert after_first["state"] == "retry"
    assert after_first["attempt_count"] == 1
    assert after_first["last_error_code"] == "settlement_processing_failed"
    assert first_version_count == 1
    assert first_ingest_count == 0

    assert second.status_code == 200, second.text
    assert after_second is not None
    assert after_second["state"] == "completed"
    assert after_second["attempt_count"] == 2
    assert after_second["completed_at"]
    assert after_second["last_error_code"] == ""
    assert second_version_count == 1
    assert second_ingest_count == 1


def test_formal_submit_rejects_ingest_error_result_without_success_receipt(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A swallowed downstream error result cannot complete the outbox."""

    monkeypatch.setattr(
        app_main,
        "ingest_weekly_review_by_id",
        lambda *_args, **_kwargs: {
            "ingestEventId": "",
            "status": "error",
            "documentId": None,
            "memoryFactCount": 0,
            "contentHash": "",
            "errorMessage": "forced_result_error",
        },
    )
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        response = client.post(
            "/api/v1/reviews/weekly",
            json={
                "weekLabel": "2026-W32",
                "workFreeNote": "返回错误状态也不能算完成",
                "personalGrowthNote": "",
                "personalPrivateNote": "",
                "taskEntries": [],
            },
        )
        outbox = db.fetchone(
            """
            SELECT state, last_error_code
              FROM data_center_ingest_outbox
             WHERE job_type='weekly_review_publish'
            """
        )

    assert response.status_code == 503, response.text
    assert outbox is not None
    assert outbox["state"] == "retry"
    assert outbox["last_error_code"] == "settlement_result_not_ready"


def test_draft_after_submit_does_not_mutate_the_submitted_version(tmp_path: Path) -> None:
    """Keep the remaining one-row-per-week authority defect executable and visible."""
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        submitted = client.post(
            "/api/v1/reviews/weekly",
            json={
                "weekLabel": "2026-W29",
                "workFreeNote": "已经提交的正式版本",
                "personalGrowthNote": "",
                "personalPrivateNote": "",
                "taskEntries": [],
            },
        )
        draft = client.post(
            "/api/v1/reviews/weekly/draft",
            json={
                "weekLabel": "2026-W29",
                "workFreeNote": "下一次修改中的草稿",
                "personalGrowthNote": "",
                "personalPrivateNote": "",
                "taskEntries": [],
            },
        )
        official_row = db.fetchone(
            "SELECT work_free_note, submitted_at FROM weekly_reviews WHERE week_label = ?",
            ("2026-W29",),
        )
        draft_row = db.fetchone(
            "SELECT payload_json FROM weekly_review_drafts WHERE week_label = ?",
            ("2026-W29",),
        )
        version_row = db.fetchone(
            "SELECT revision, source_snapshot_json FROM weekly_review_versions WHERE week_label = ?",
            ("2026-W29",),
        )

    assert submitted.status_code == 200
    assert draft.status_code == 200
    assert official_row is not None
    assert official_row["submitted_at"]
    assert official_row["work_free_note"] == "已经提交的正式版本"
    assert draft.json()["currentReview"]["workFreeNote"] == "下一次修改中的草稿"
    assert draft.json()["currentReview"]["submittedAt"] == ""
    assert draft_row is not None
    assert json.loads(draft_row["payload_json"])["workFreeNote"] == "下一次修改中的草稿"
    assert version_row["revision"] == 1
    assert json.loads(version_row["source_snapshot_json"])["review"]["workFreeNote"] == "已经提交的正式版本"


def test_each_submit_appends_an_immutable_revision_and_clears_the_draft(tmp_path: Path) -> None:
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        first_payload = {
            "weekLabel": "2026-W29",
            "workFreeNote": "第一版正式内容",
            "personalGrowthNote": "",
            "personalPrivateNote": "",
            "taskEntries": [],
        }
        assert client.post("/api/v1/reviews/weekly", json=first_payload).status_code == 200
        draft_payload = {**first_payload, "workFreeNote": "第二版编辑中"}
        assert client.post("/api/v1/reviews/weekly/draft", json=draft_payload).status_code == 200
        assert client.post("/api/v1/reviews/weekly", json=draft_payload).status_code == 200
        versions = db.fetchall(
            """
            SELECT id, revision, submitted_at, source_snapshot_json
            FROM weekly_review_versions
            WHERE week_label = '2026-W29'
            ORDER BY revision
            """
        )
        remaining_drafts = db.scalar(
            "SELECT COUNT(1) FROM weekly_review_drafts WHERE week_label = '2026-W29'"
        )

    assert [row["revision"] for row in versions] == [1, 2]
    assert len({row["id"] for row in versions}) == 2
    assert all(row["submitted_at"] for row in versions)
    snapshots = [json.loads(row["source_snapshot_json"]) for row in versions]
    assert [item["review"]["workFreeNote"] for item in snapshots] == [
        "第一版正式内容",
        "第二版编辑中",
    ]
    assert remaining_drafts == 0


def test_formal_submit_rolls_back_every_authoritative_step_on_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A formal submit is one command, so every authoritative row rolls back together."""
    failure_stages = (
        "review_body",
        "first_task_entry",
        "second_task_entry",
        "summary",
        "submitted_at",
        "version_ledger",
        "draft_cleanup",
    )
    original_now_iso = app_main.now_iso

    for stage in failure_stages:
        monkeypatch.setattr(app_main, "now_iso", original_now_iso)
        app = create_app(tmp_path / stage / "data")
        with TestClient(app, raise_server_exceptions=False) as client:
            db = client.app.state.app_state.db
            list_id = client.get("/api/v1/tasks").json()["lists"][0]["id"]

            def create_task(title: str) -> str:
                response = client.post(
                    "/api/v1/tasks",
                    json={
                        "title": title,
                        "desc": title,
                        "priority": "normal",
                        "listId": list_id,
                        "scopeMode": "COLLAB_SHARED",
                    },
                )
                assert response.status_code == 200, response.text
                return response.json()["id"]

            first_task_id = create_task(f"{stage}-任务甲")
            second_task_id = create_task(f"{stage}-任务乙")
            old_payload = {
                "weekLabel": "2026-W34",
                "workFreeNote": "旧版自由笔记",
                "personalGrowthNote": "旧版成长笔记",
                "personalPrivateNote": "旧版私人笔记",
                "taskEntries": [
                    {
                        "taskId": first_task_id,
                        "contentDomain": "work",
                        "note": "旧内容-1",
                        "structuredNote": {},
                    },
                    {
                        "taskId": second_task_id,
                        "contentDomain": "work",
                        "note": "旧内容-2",
                        "structuredNote": {},
                    },
                ],
            }
            new_payload = {
                **old_payload,
                "workFreeNote": "新版自由笔记",
                "personalGrowthNote": "新版成长笔记",
                "personalPrivateNote": "新版私人笔记",
                "taskEntries": [
                    {**old_payload["taskEntries"][0], "note": "新内容-1 有风险"},
                    {**old_payload["taskEntries"][1], "note": "新内容-2 有收获"},
                ],
            }
            assert client.post("/api/v1/reviews/weekly", json=old_payload).status_code == 200
            assert client.post("/api/v1/reviews/weekly/draft", json=new_payload).status_code == 200
            monkeypatch.setattr(app_main, "now_iso", lambda: "2099-01-01T00:00:00")

            def authoritative_snapshot() -> dict[str, object]:
                review = db.fetchone(
                    """
                    SELECT id, summary, work_free_note, personal_growth_note,
                           personal_private_note, submitted_at, updated_at
                    FROM weekly_reviews WHERE week_label = '2026-W34'
                    """
                )
                entries = db.fetchall(
                    """
                    SELECT id, review_id, task_id, content_domain, note,
                           structured_note_json, reviewed_at, task_snapshot_json, updated_at
                    FROM weekly_review_task_entries
                    WHERE week_label = '2026-W34'
                    ORDER BY task_id
                    """
                )
                versions = db.fetchall(
                    """
                    SELECT id, review_id, revision, content_hash, source_snapshot_json,
                           submitted_at, created_at
                    FROM weekly_review_versions
                    WHERE week_label = '2026-W34'
                    ORDER BY revision
                    """
                )
                draft = db.fetchone(
                    """
                    SELECT payload_json, created_at, updated_at
                    FROM weekly_review_drafts
                    WHERE week_label = '2026-W34'
                    """
                )
                return {
                    "review": dict(review) if review else None,
                    "entries": [dict(row) for row in entries],
                    "versions": [dict(row) for row in versions],
                    "draft": dict(draft) if draft else None,
                }

            before = authoritative_snapshot()
            trigger_when = {
                "review_body": (
                    "BEFORE UPDATE ON weekly_reviews "
                    "WHEN NEW.week_label = '2026-W34' "
                    "AND NEW.work_free_note = '新版自由笔记' "
                    "AND OLD.work_free_note <> NEW.work_free_note"
                ),
                "first_task_entry": (
                    "BEFORE UPDATE ON weekly_review_task_entries "
                    f"WHEN OLD.task_id = '{first_task_id}' AND NEW.note = '新内容-1 有风险'"
                ),
                "second_task_entry": (
                    "BEFORE UPDATE ON weekly_review_task_entries "
                    f"WHEN OLD.task_id = '{second_task_id}' AND NEW.note = '新内容-2 有收获'"
                ),
                "summary": (
                    "BEFORE UPDATE ON weekly_reviews "
                    "WHEN NEW.week_label = '2026-W34' AND OLD.summary <> NEW.summary"
                ),
                "submitted_at": (
                    "BEFORE UPDATE ON weekly_reviews "
                    "WHEN NEW.week_label = '2026-W34' AND OLD.submitted_at <> NEW.submitted_at"
                ),
                "version_ledger": (
                    "BEFORE INSERT ON weekly_review_versions "
                    "WHEN NEW.week_label = '2026-W34' AND NEW.revision = 2"
                ),
                "draft_cleanup": (
                    "BEFORE DELETE ON weekly_review_drafts "
                    "WHEN OLD.week_label = '2026-W34'"
                ),
            }[stage]
            db.execute(
                f"""
                CREATE TRIGGER fail_weekly_submit_{stage}
                {trigger_when}
                BEGIN
                    SELECT RAISE(ABORT, 'forced weekly submit failure at {stage}');
                END;
                """
            )

            failed = client.post("/api/v1/reviews/weekly", json=new_payload)
            after = authoritative_snapshot()

        assert failed.status_code == 500, (stage, failed.text)
        assert after == before, stage


def test_identical_formal_submit_retry_reuses_the_same_version(tmp_path: Path) -> None:
    """An exact network retry must not manufacture a revision or timestamp."""
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        payload = {
            "weekLabel": "2026-W35",
            "workFreeNote": "完全相同的正式内容",
            "personalGrowthNote": "",
            "personalPrivateNote": "",
            "taskEntries": [],
        }
        first = client.post("/api/v1/reviews/weekly", json=payload)
        first_row = db.fetchone(
            "SELECT submitted_at, updated_at FROM weekly_reviews WHERE week_label = '2026-W35'"
        )
        second = client.post("/api/v1/reviews/weekly", json=payload)
        second_row = db.fetchone(
            "SELECT submitted_at, updated_at FROM weekly_reviews WHERE week_label = '2026-W35'"
        )
        versions = db.fetchall(
            """
            SELECT revision, submitted_at, content_hash
            FROM weekly_review_versions
            WHERE week_label = '2026-W35'
            ORDER BY revision
            """
        )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert dict(second_row) == dict(first_row)
    assert len(versions) == 1
    assert versions[0]["revision"] == 1


def test_task_review_retry_ignores_rebuildable_project_context_drift(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Review settlement may rebuild project context without changing authored content."""
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        task_list_id = client.get("/api/v1/tasks").json()["lists"][0]["id"]
        task_id = client.post(
            "/api/v1/tasks",
            json={
                "title": "复盘幂等任务",
                "desc": "",
                "priority": "normal",
                "listId": task_list_id,
                "tagIds": [],
            },
        ).json()["id"]
        payload = {
            "weekLabel": "2026-W35",
            "workFreeNote": "",
            "personalGrowthNote": "",
            "personalPrivateNote": "",
            "taskEntries": [
                {
                    "taskId": task_id,
                    "contentDomain": "work",
                    "note": "同一条用户复盘",
                    "structuredNote": {"reflection": "同一条用户复盘"},
                }
            ],
        }
        first = client.post("/api/v1/reviews/weekly", json=payload)
        assert first.status_code == 200, first.text

        original_snapshot = app_main._task_snapshot_from_task

        def snapshot_with_rebuilt_projection(task, db=None):
            snapshot = original_snapshot(task, db)
            project_context = dict(snapshot.get("projectContext") or {})
            project_context.setdefault("clientId", "")
            project_context.setdefault("clientName", "")
            project_context["backgroundSummary"] = "由第一次复盘结算后重建的派生上下文"
            snapshot["projectContext"] = project_context
            return snapshot

        monkeypatch.setattr(app_main, "_task_snapshot_from_task", snapshot_with_rebuilt_projection)
        second = client.post("/api/v1/reviews/weekly", json=payload)
        versions = db.fetchall(
            """
            SELECT revision, source_snapshot_json
            FROM weekly_review_versions
            WHERE week_label = '2026-W35'
            ORDER BY revision
            """
        )
        growth_signals = db.fetchall(
            """
            SELECT source_id
            FROM growth_signal_events
            WHERE review_id = (SELECT id FROM weekly_reviews WHERE week_label = '2026-W35')
            ORDER BY source_id
            """
        )

    assert second.status_code == 200, second.text
    assert [row["revision"] for row in versions] == [1]
    task_snapshot = json.loads(versions[0]["source_snapshot_json"])["taskEntries"][0]["taskSnapshot"]
    assert "projectContext" not in task_snapshot
    assert len(growth_signals) == 1
    assert str(growth_signals[0]["source_id"]).startswith(f"review_{task_id}_")


def test_concurrent_formal_submits_preserve_both_immutable_versions(tmp_path: Path) -> None:
    """Serialized concurrent submits may choose a latest projection but lose no version."""
    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db
        barrier = threading.Barrier(2)

        def submit(note: str):
            barrier.wait(timeout=3)
            return client.post(
                "/api/v1/reviews/weekly",
                json={
                    "weekLabel": "2026-W36",
                    "workFreeNote": note,
                    "personalGrowthNote": "",
                    "personalPrivateNote": "",
                    "taskEntries": [],
                },
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(submit, ("并发版本甲", "并发版本乙")))

        projection = db.fetchone(
            "SELECT work_free_note FROM weekly_reviews WHERE week_label = '2026-W36'"
        )
        versions = db.fetchall(
            """
            SELECT revision, source_snapshot_json
            FROM weekly_review_versions
            WHERE week_label = '2026-W36'
            ORDER BY revision
            """
        )

    assert [response.status_code for response in responses] == [200, 200]
    assert [row["revision"] for row in versions] == [1, 2]
    version_notes = [
        json.loads(row["source_snapshot_json"])["review"]["workFreeNote"]
        for row in versions
    ]
    assert set(version_notes) == {"并发版本甲", "并发版本乙"}
    assert projection["work_free_note"] == version_notes[-1]


def test_analysis_preflight_never_runs_inside_database_transaction(tmp_path: Path, monkeypatch) -> None:
    """Model-backed analysis must finish before the authoritative transaction starts."""
    original_builder = app_main.build_weekly_review_analysis
    calls = 0

    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db

        def guarded_builder(*args, **kwargs):
            nonlocal calls
            calls += 1
            assert db._in_transaction is False
            return original_builder(*args, **kwargs)

        monkeypatch.setattr(app_main, "build_weekly_review_analysis", guarded_builder)
        response = client.post(
            "/api/v1/reviews/weekly",
            json={
                "weekLabel": "2026-W38",
                "workFreeNote": "事务外分析",
                "personalGrowthNote": "",
                "personalPrivateNote": "",
                "taskEntries": [],
            },
        )

    assert response.status_code == 200, response.text
    assert calls >= 2


def test_newer_draft_saved_during_analysis_is_never_deleted_or_submitted(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A stale analysis cannot consume an autosave or emit derived writes."""
    original_builder = app_main.build_weekly_review_analysis
    forbidden_preflight_writes: list[str] = []
    newer_payload = {
        "weekLabel": "2026-W39",
        "workFreeNote": "分析期间产生的新草稿",
        "personalGrowthNote": "",
        "personalPrivateNote": "",
        "taskEntries": [],
    }
    updated = False

    def record_forbidden_write(name: str):
        def _record(*_args, **_kwargs):
            forbidden_preflight_writes.append(name)

        return _record

    monkeypatch.setattr(app_main, "write_weekly_memory", record_forbidden_write("weekly-memory"))
    monkeypatch.setattr(app_main, "write_project_memory", record_forbidden_write("project-memory"))
    monkeypatch.setattr(app_main, "write_event_line_memory", record_forbidden_write("event-line-memory"))

    with TestClient(create_app(tmp_path / "data")) as client:
        db = client.app.state.app_state.db

        def update_draft_then_build(*args, **kwargs):
            nonlocal updated
            if not updated:
                updated = True
                saved = client.post("/api/v1/reviews/weekly/draft", json=newer_payload)
                assert saved.status_code == 200, saved.text
            return original_builder(*args, **kwargs)

        monkeypatch.setattr(app_main, "build_weekly_review_analysis", update_draft_then_build)
        stale = client.post(
            "/api/v1/reviews/weekly",
            json={
                "weekLabel": "2026-W39",
                "workFreeNote": "开始分析的旧草稿",
                "personalGrowthNote": "",
                "personalPrivateNote": "",
                "taskEntries": [],
            },
        )
        draft = db.fetchone(
            "SELECT payload_json FROM weekly_review_drafts WHERE week_label = '2026-W39'"
        )
        formal_count = int(db.scalar("SELECT COUNT(1) FROM weekly_reviews WHERE week_label = '2026-W39'"))
        version_count = int(db.scalar("SELECT COUNT(1) FROM weekly_review_versions WHERE week_label = '2026-W39'"))
        cache_count = int(
            db.scalar("SELECT COUNT(1) FROM settings WHERE key LIKE '%2026-W39%'")
        )

    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "weekly_review_draft_changed"
    assert draft is not None
    assert json.loads(str(draft["payload_json"]))["workFreeNote"] == newer_payload["workFreeNote"]
    assert formal_count == 0
    assert version_count == 0
    assert cache_count == 0
    assert forbidden_preflight_writes == []


def test_formal_submit_rolls_back_review_when_growth_rebuild_fails(tmp_path: Path) -> None:
    """A submitted review and its derived growth projection are one business commit."""
    app = create_app(tmp_path / "data")
    with TestClient(app, raise_server_exceptions=False) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            CREATE TRIGGER fail_second_review_growth_signal
            BEFORE INSERT ON growth_signal_events
            WHEN NEW.source_type = 'weekly_review_note'
             AND NEW.source_id LIKE '%:personal_growth_note'
            BEGIN
                SELECT RAISE(ABORT, 'forced non-duplicate growth failure');
            END;
            """
        )

        failed = client.post(
            "/api/v1/reviews/weekly",
            json={
                "weekLabel": "2026-W37",
                "workFreeNote": "第一条成长信号会先写入",
                "personalGrowthNote": "第二条信号在此处故意失败",
                "personalPrivateNote": "",
                "taskEntries": [],
            },
        )
        review_count = db.scalar(
            "SELECT COUNT(1) FROM weekly_reviews WHERE week_label = '2026-W37'"
        )
        version_count = db.scalar(
            "SELECT COUNT(1) FROM weekly_review_versions WHERE week_label = '2026-W37'"
        )
        growth_count = db.scalar(
            """
            SELECT COUNT(1)
            FROM growth_signal_events
            WHERE source_id LIKE 'review:%'
              AND week_label = '2026-W37'
            """
        )
        draft_count = db.scalar(
            "SELECT COUNT(1) FROM weekly_review_drafts WHERE week_label = '2026-W37'"
        )

    assert failed.status_code == 500, failed.text
    assert review_count == 0
    assert version_count == 0
    assert growth_count == 0
    assert draft_count == 1


def test_draft_route_has_no_cloud_submission_command(tmp_path: Path) -> None:
    """Guard the command boundary even when a cloud credential is present."""
    app = create_app(tmp_path / "data")
    endpoint = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", "") == "/api/v1/reviews/weekly/draft"
    )
    source = inspect.getsource(endpoint)

    assert "cloud_request" not in source
    assert '"/api/v1/reviews/weekly"' not in source


def test_concurrent_partial_drafts_merge_without_losing_task_notes(tmp_path: Path) -> None:
    """Two autosaves based on the same old draft must preserve disjoint edits."""
    with TestClient(create_app(tmp_path / "data")) as client:
        list_id = client.get("/api/v1/tasks").json()["lists"][0]["id"]

        def create_task(title: str) -> str:
            response = client.post(
                "/api/v1/tasks",
                json={
                    "title": title,
                    "desc": title,
                    "priority": "normal",
                    "listId": list_id,
                    "scopeMode": "COLLAB_SHARED",
                },
            )
            assert response.status_code == 200, response.text
            return response.json()["id"]

        task_ids = [create_task("并发草稿任务甲"), create_task("并发草稿任务乙")]

        def save_task(task_id: str):
            return client.post(
                "/api/v1/reviews/weekly/draft",
                json={
                    "weekLabel": "2026-W32",
                    "taskEntries": [
                        {
                            "taskId": task_id,
                            "contentDomain": "work",
                            "note": f"{task_id} 的独立复盘",
                            "structuredNote": {},
                        }
                    ],
                },
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(save_task, task_ids))

        stored = client.app.state.app_state.db.fetchone(
            "SELECT payload_json FROM weekly_review_drafts WHERE week_label = ?",
            ("2026-W32",),
        )

    assert [response.status_code for response in responses] == [200, 200]
    assert stored is not None
    stored_task_ids = {
        item["taskId"] for item in json.loads(stored["payload_json"])["taskEntries"]
    }
    assert stored_task_ids == set(task_ids)


def test_draft_and_audit_row_roll_back_together(tmp_path: Path) -> None:
    """A failed audit write must not leave a draft after the API reports failure."""
    app = create_app(tmp_path / "data")
    with TestClient(app, raise_server_exceptions=False) as client:
        db = client.app.state.app_state.db
        db.execute(
            """
            CREATE TRIGGER fail_weekly_draft_activity
            BEFORE INSERT ON activity_logs
            WHEN NEW.action = 'review.draft.save'
            BEGIN
                SELECT RAISE(ABORT, 'forced weekly draft audit failure');
            END;
            """
        )
        response = client.post(
            "/api/v1/reviews/weekly/draft",
            json={
                "weekLabel": "2026-W33",
                "workFreeNote": "这条内容不能成为半成品",
                "taskEntries": [],
            },
        )
        draft_count = db.scalar(
            "SELECT COUNT(1) FROM weekly_review_drafts WHERE week_label = ?",
            ("2026-W33",),
        )

    assert response.status_code == 500
    assert draft_count == 0


def test_submitted_review_memory_is_partitioned_by_proven_client(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A multi-client review must never merge notes into one arbitrary client."""
    project_writes: list[tuple[str, str]] = []
    writeback_finished = threading.Event()

    def record_project_memory(
        _data_dir: Path,
        client_id: str,
        _client_name: str,
        content: str,
    ) -> None:
        project_writes.append((client_id, content))
        if len(project_writes) >= 2:
            writeback_finished.set()

    monkeypatch.setattr(
        "app.services.local_memory.write_project_memory",
        record_project_memory,
    )

    with TestClient(create_app(tmp_path / "data")) as client:
        task_list_id = client.get("/api/v1/tasks").json()["lists"][0]["id"]
        client_a = client.post(
            "/api/v1/clients",
            json={"name": "甲客户", "alias": "甲", "domain": "测试", "type": "陪伴", "intro": "", "stage": "推进中"},
        ).json()["id"]
        client_b = client.post(
            "/api/v1/clients",
            json={"name": "乙客户", "alias": "乙", "domain": "测试", "type": "陪伴", "intro": "", "stage": "推进中"},
        ).json()["id"]
        task_a = client.post(
            "/api/v1/tasks",
            json={"title": "甲任务", "desc": "", "priority": "normal", "listId": task_list_id, "clientId": client_a, "tagIds": []},
        ).json()["id"]
        task_b = client.post(
            "/api/v1/tasks",
            json={"title": "乙任务", "desc": "", "priority": "normal", "listId": task_list_id, "clientId": client_b, "tagIds": []},
        ).json()["id"]

        submitted = client.post(
            "/api/v1/reviews/weekly",
            json={
                "weekLabel": "2026-W30",
                "workFreeNote": "",
                "personalGrowthNote": "",
                "personalPrivateNote": "",
                "taskEntries": [
                    {"taskId": task_a, "contentDomain": "work", "note": "甲客户独有结论", "structuredNote": {}},
                    {"taskId": task_b, "contentDomain": "work", "note": "乙客户独有结论", "structuredNote": {}},
                ],
            },
        )
        assert submitted.status_code == 200, submitted.text
        assert writeback_finished.wait(timeout=3), project_writes

    writes_by_client = {client_id: content for client_id, content in project_writes}
    assert set(writes_by_client) == {client_a, client_b}
    assert "甲客户独有结论" in writes_by_client[client_a]
    assert "乙客户独有结论" not in writes_by_client[client_a]
    assert "乙客户独有结论" in writes_by_client[client_b]
    assert "甲客户独有结论" not in writes_by_client[client_b]
