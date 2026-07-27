from __future__ import annotations

import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
import httpx
from fastapi.testclient import TestClient

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app import main as main_module
from app.main import create_app
from app.models import MobileRecordingTextIngestPayload
from app.services.sandbox_registry import get_active_sandbox_id
from tests.verified_workspace import bind_verified_organization_identity


NOW = "2026-05-07T09:30:00"


def make_client(tmp_path: Path) -> TestClient:
    app = create_app(tmp_path / "data")
    client = TestClient(app)
    client.__enter__()
    return client


def seed_recording_context(client: TestClient, *, owner_id: str | None = None) -> str:
    state = client.app.state.app_state
    sandbox_id = get_active_sandbox_id(state.db)
    sandbox = state.db.fetchone("SELECT organization_id FROM sandboxes WHERE id = ?", (sandbox_id,))
    organization_id = str(sandbox["organization_id"] or "") if sandbox else ""
    if not owner_id:
        operator = state.db.fetchone("SELECT id FROM operators ORDER BY created_at LIMIT 1")
        assert operator is not None
        owner_id = str(operator["id"])
    state.db.execute(
        """
        INSERT INTO clients(
            id, sandbox_id, name, alias, domain, type, intro, stage, color,
            created_at, updated_at
        ) VALUES('client_foundation', ?, 'A组织', '', '', 'foundation', '', '', '#5B7BFE', ?, ?)
        """,
        (sandbox_id, NOW, NOW),
    )
    state.db.execute(
        """
        INSERT OR IGNORE INTO task_lists(
            id, sandbox_id, name, color, sort_order, is_default, scope
        ) VALUES('list-0', ?, '收集箱', '#5B7BFE', 0, 1, 'org')
        """,
        (sandbox_id,),
    )
    state.db.execute(
        """
        INSERT INTO event_lines(
            id, sandbox_id, organization_id, name, kind, status,
            primary_client_id, primary_client_name, owner_id, visibility_scope,
            participant_ids_json,
            created_at, updated_at
        ) VALUES(
            'eline-q1', ?, ?, 'A组织战略陪伴 Q1 复盘', 'custom', 'active',
            'client_foundation', 'A组织', ?, 'project_public', '[]', ?, ?
        )
        """,
        (sandbox_id, organization_id, owner_id, NOW, NOW),
    )
    state.db.execute(
        """
        INSERT INTO tasks(
            id, sandbox_id, organization_id, title, description, status,
            progress_status, priority, list_id, owner_name, ddl, source_type,
            client_id, event_line_id, tags_json, tag_ids_json, created_at, updated_at
        ) VALUES(
            'task-local', ?, ?, 'A组织项目复盘', '整理 Q1 项目复盘记录。', 'todo',
            'todo', 'normal', 'list-0', '', '', 'manual', 'client_foundation',
            'eline-q1', '[]', '[]', ?, ?
        )
        """,
        (sandbox_id, organization_id, NOW, NOW),
    )
    state.db.execute(
        """
        INSERT INTO meetings(
            id, client_id, title, stage, scheduled_at, transcript_text, notes,
            created_at, updated_at
        ) VALUES('meeting-q1', 'client_foundation', 'Q1 项目复盘会', 'prepared', ?, '', '', ?, ?)
        """,
        (NOW, NOW, NOW),
    )
    return sandbox_id


def recording_payload(recording_id: str = "rec-20260507-001") -> dict[str, object]:
    return {
        "recordingId": recording_id,
        "clientId": "client_foundation",
        "eventLineId": "eline-q1",
        "taskId": "task-local",
        "meetingId": "meeting-q1",
        "rawTranscript": "老师赋能项目设计待补完善 下一步整理项目复盘结论",
        "cleanTranscript": "老师赋能项目设计待补完善。\n下一步整理项目复盘结论。",
        "summary": {
            "brief": "A组织 Q1 复盘确认项目设计仍需补充。",
            "actionItems": ["整理项目复盘结论"],
        },
        "segments": [
            {
                "segmentIndex": 0,
                "startMs": 0,
                "endMs": 4200,
                "text": "老师赋能项目设计待补完善。",
                "confidence": 0.82,
                "isFinal": True,
            }
        ],
        "recordedAt": NOW,
        "durationSeconds": 4.2,
    }


def test_mobile_recording_text_ingest_is_complete_and_idempotent(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    try:
        sandbox_id = seed_recording_context(client)
        payload = recording_payload()

        first = client.post("/api/v1/mobile/recordings/text-ingest", json=payload)
        assert first.status_code == 200, first.text
        replay = client.post("/api/v1/mobile/recordings/text-ingest", json=payload)
        assert replay.status_code == 200, replay.text
        assert replay.json() == first.json()

        body = first.json()
        assert body["syncStatus"] == "synced"
        assert body["meetingId"] == "meeting-q1"
        assert body["eventLineActivityId"]
        assert "task-local" in body["taskIds"]
        assert any(task_id != "task-local" for task_id in body["taskIds"])

        db = client.app.state.app_state.db
        document = db.fetchone("SELECT * FROM documents WHERE id = ?", (body["documentId"],))
        assert document is not None
        document_path = Path(str(document["path"]))
        assert document["source"] == "mobile_recording_text"
        assert document_path.exists()
        document_text = document_path.read_text(encoding="utf-8")
        assert "## 整理文本" in document_text
        assert "项目设计待补完善" in document_text
        assert "audioPath" not in document_text

        evidence = db.fetchone("SELECT * FROM evidence_refs WHERE id = ?", (body["evidenceRefId"],))
        assert evidence is not None
        assert evidence["document_id"] == body["documentId"]
        assert evidence["source_type"] == "mobile_recording_text"
        assert db.fetchone(
            "SELECT * FROM task_attachments WHERE task_id = 'task-local' AND document_id = ?",
            (body["documentId"],),
        ) is not None
        activity = db.fetchone(
            "SELECT * FROM event_line_activities WHERE id = ?",
            (body["eventLineActivityId"],),
        )
        assert activity is not None
        assert activity["source_id"] == payload["recordingId"]
        meeting = db.fetchone("SELECT * FROM meetings WHERE id = 'meeting-q1'")
        assert meeting["stage"] == "ingested"
        assert "项目设计待补完善" in meeting["transcript_text"]
        action_title = "整理项目复盘结论"
        expected_action_source_id = (
            f"{payload['recordingId']}:action:"
            f"{hashlib.sha256(action_title.encode('utf-8')).hexdigest()[:16]}"
        )
        generated = db.fetchall(
            """
            SELECT * FROM tasks
            WHERE sandbox_id = ? AND source_type = 'mobile_recording_text' AND source_id = ?
            """,
            (sandbox_id, expected_action_source_id),
        )
        assert [row["title"] for row in generated] == [action_title]
        generated_task = generated[0]
        generated_task_id = str(generated_task["id"])
        assert generated_task["creator_id"]
        assert generated_task["owner_id"] == generated_task["creator_id"]
        assert generated_task["ddl"] == "待确认"
        assert generated_task["duration_minutes"] == 60
        assert generated_task["tags_json"] == "[]"
        assert db.fetchone(
            """
            SELECT * FROM task_collaborators
            WHERE task_id = ? AND user_id = ? AND is_owner = 1 AND inbox_status = 'accepted'
            """,
            (generated_task_id, generated_task["owner_id"]),
        ) is not None
        assert db.fetchone(
            """
            SELECT * FROM event_line_activities
            WHERE event_line_id = 'eline-q1' AND source_type = 'task_activity' AND source_id = ?
            """,
            (generated_task_id,),
        ) is not None
        assert db.fetchone(
            "SELECT * FROM activity_logs WHERE action = 'task.create' AND entity_id = ?",
            (generated_task_id,),
        ) is not None

        task_board = client.get("/api/v1/tasks?syncMode=local&projection=summary")
        assert task_board.status_code == 200, task_board.text
        projected = next(item for item in task_board.json()["tasks"] if item["id"] == generated_task_id)
        assert projected["sourceId"] == expected_action_source_id
        assert projected["viewerSurfaces"]["taskList"] is True
        assert projected["viewerSurfaces"]["calendar"] is True
        assert "readDetail" in projected["viewerCapabilities"]

        ingest_events = db.fetchall(
            """
            SELECT * FROM data_center_ingest_events
            WHERE sandbox_id = ? AND source_entity_type = 'mobile_recording_text'
              AND source_entity_id = ?
            """,
            (sandbox_id, payload["recordingId"]),
        )
        assert len(ingest_events) == 1
        assert ingest_events[0]["status"] == "ready"
        assert ingest_events[0]["source_version"]

        canonical_document = db.fetchone(
            """
            SELECT * FROM documents
            WHERE client_id = 'client_foundation'
              AND source_entity_type = 'mobile_recording_text'
              AND source_entity_id = ? AND source = 'workspace_native'
            """,
            (payload["recordingId"],),
        )
        assert canonical_document is not None
        v2_document = db.fetchone(
            "SELECT * FROM v2_documents WHERE document_id = ?",
            (canonical_document["id"],),
        )
        assert v2_document is not None
        source_receipt = db.fetchone(
            "SELECT * FROM source_registry WHERE raw_reference = ?",
            (v2_document["id"],),
        )
        assert source_receipt is not None
        assert source_receipt["source_type"] == "file_import"
        assert source_receipt["client_id"] == "client_foundation"
        assert source_receipt["sandbox_id"] == sandbox_id
        assert source_receipt["status"] == "active"
        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM mobile_recording_ingests WHERE recording_id = ?",
            (payload["recordingId"],),
        )["total"] == 1
        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM documents WHERE source = 'mobile_recording_text'",
        )["total"] == 1
        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM tasks WHERE source_id = ?",
            (expected_action_source_id,),
        )["total"] == 1
    finally:
        client.__exit__(None, None, None)


def test_mobile_recording_text_ingest_rejects_empty_or_conflicting_replay(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    try:
        seed_recording_context(client)
        empty = client.post(
            "/api/v1/mobile/recordings/text-ingest",
            json={
                "recordingId": "rec-empty",
                "clientId": "client_foundation",
                "rawTranscript": "",
                "cleanTranscript": "",
            },
        )
        assert empty.status_code == 400
        assert "录音转写文本为空" in empty.text

        payload = recording_payload("rec-conflict")
        assert client.post("/api/v1/mobile/recordings/text-ingest", json=payload).status_code == 200
        payload["cleanTranscript"] = "同一编号下的另一份文本"
        conflict = client.post("/api/v1/mobile/recordings/text-ingest", json=payload)
        assert conflict.status_code == 409
        assert "请勿覆盖原始证据" in conflict.text
    finally:
        client.__exit__(None, None, None)


def test_mobile_recording_text_ingest_rejects_foreign_sandbox_client(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    try:
        seed_recording_context(client)
        db = client.app.state.app_state.db
        now = NOW
        db.execute(
            """
            INSERT INTO sandboxes(id, kind, name, status, created_at, updated_at)
            VALUES('foreign-sandbox', 'local', '其他沙箱', 'active', ?, ?)
            """,
            (now, now),
        )
        db.execute(
            """
            INSERT INTO clients(
                id, sandbox_id, name, alias, domain, type, intro, stage, color,
                created_at, updated_at
            ) VALUES('foreign-client', 'foreign-sandbox', '其他项目', '', '', 'project', '', '', '#000000', ?, ?)
            """,
            (now, now),
        )
        payload = recording_payload("rec-foreign")
        payload.update({"clientId": "foreign-client", "taskId": None, "eventLineId": None, "meetingId": None})
        response = client.post("/api/v1/mobile/recordings/text-ingest", json=payload)
        assert response.status_code == 404
        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM mobile_recording_ingests WHERE recording_id = 'rec-foreign'"
        )["total"] == 0
        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM documents WHERE source = 'mobile_recording_text'"
        )["total"] == 0
    finally:
        client.__exit__(None, None, None)


def test_conflicting_concurrent_recording_cannot_overwrite_authoritative_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduce the old B-write/A-claim/B-conflict overwrite ordering."""

    client = make_client(tmp_path)
    try:
        sandbox_id = seed_recording_context(client)
        recording_id = "rec-concurrent-authority"
        payload_a = recording_payload(recording_id)
        payload_a["cleanTranscript"] = "权威请求 A 唯一标记：确认老师赋能项目的复盘结论。"
        payload_a["summary"] = {
            "brief": "权威请求 A 唯一标记",
            "actionItems": ["发布 A 版复盘结论"],
        }
        payload_b = recording_payload(recording_id)
        payload_b["cleanTranscript"] = "冲突请求 B 唯一标记：不得进入权威资料。"
        payload_b["summary"] = {
            "brief": "冲突请求 B 唯一标记",
            "actionItems": ["错误的 B 行动项"],
        }

        b_pending_write_started = Event()
        release_b_pending_write = Event()
        original_write_text = Path.write_text

        def block_b_pending_write(path: Path, data: str, *args, **kwargs):
            if "冲突请求 B 唯一标记" in data:
                b_pending_write_started.set()
                assert release_b_pending_write.wait(timeout=60)
            return original_write_text(path, data, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", block_b_pending_write)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future_b = executor.submit(
                client.post,
                "/api/v1/mobile/recordings/text-ingest",
                json=payload_b,
            )
            assert b_pending_write_started.wait(timeout=60)
            response_a = client.post("/api/v1/mobile/recordings/text-ingest", json=payload_a)
            assert response_a.status_code == 200, response_a.text
            release_b_pending_write.set()
            response_b = future_b.result(timeout=60)

        assert response_b.status_code == 409, response_b.text
        db = client.app.state.app_state.db
        receipt = db.fetchone(
            """
            SELECT * FROM mobile_recording_ingests
            WHERE sandbox_id = ? AND recording_id = ?
            """,
            (sandbox_id, recording_id),
        )
        assert receipt is not None
        canonical_a = json.dumps(
            MobileRecordingTextIngestPayload(**payload_a).model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        assert receipt["payload_hash"] == hashlib.sha256(canonical_a.encode("utf-8")).hexdigest()
        document = db.fetchone("SELECT * FROM documents WHERE id = ?", (receipt["document_id"],))
        assert document is not None
        authoritative_text = Path(str(document["path"])).read_text(encoding="utf-8")
        assert "权威请求 A 唯一标记" in authoritative_text
        assert "冲突请求 B 唯一标记" not in authoritative_text
        assert not list(Path(str(document["path"])).parent.glob("*.pending"))
        assert not list(Path(str(document["path"])).parent.glob(".*.pending"))

        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM tasks WHERE source_id LIKE ?",
            (f"{recording_id}:action:%",),
        )["total"] == 1
        assert db.fetchone(
            "SELECT 1 FROM tasks WHERE title = '错误的 B 行动项'",
        ) is None
        canonical_document = db.fetchone(
            """
            SELECT * FROM documents
            WHERE source = 'workspace_native' AND source_entity_type = 'mobile_recording_text'
              AND source_entity_id = ?
            """,
            (recording_id,),
        )
        assert canonical_document is not None
        v2_document = db.fetchone(
            "SELECT * FROM v2_documents WHERE document_id = ?",
            (canonical_document["id"],),
        )
        assert v2_document is not None
        assert "权威请求 A 唯一标记" in v2_document["markdown_content"]
        assert "冲突请求 B 唯一标记" not in v2_document["markdown_content"]
        source_receipt = db.fetchone(
            "SELECT * FROM source_registry WHERE raw_reference = ?",
            (v2_document["id"],),
        )
        assert source_receipt is not None
        assert source_receipt["client_id"] == "client_foundation"
        assert source_receipt["sandbox_id"] == sandbox_id
    finally:
        release_b_pending_write.set()
        client.__exit__(None, None, None)


def test_processing_receipt_recovers_after_crash_without_duplicate_business_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_client(tmp_path)
    try:
        sandbox_id = seed_recording_context(client)
        payload = recording_payload("rec-crash-replay")
        action_title = str(payload["summary"]["actionItems"][0])  # type: ignore[index]
        expected_source_id = (
            f"{payload['recordingId']}:action:"
            f"{hashlib.sha256(action_title.encode('utf-8')).hexdigest()[:16]}"
        )
        real_ingest_user_input = main_module.ingest_user_input

        def fail_only_recording_ingest(db, data_dir, command):
            source_type = command.get("sourceType") if isinstance(command, dict) else command.sourceType
            if source_type == "mobile_recording_text":
                raise RuntimeError("simulated crash after canonical task creation")
            return real_ingest_user_input(db, data_dir, command)

        monkeypatch.setattr(main_module, "ingest_user_input", fail_only_recording_ingest)
        with pytest.raises(RuntimeError, match="simulated crash"):
            client.post("/api/v1/mobile/recordings/text-ingest", json=payload)

        db = client.app.state.app_state.db
        receipt_after_crash = db.fetchone(
            "SELECT * FROM mobile_recording_ingests WHERE sandbox_id = ? AND recording_id = ?",
            (sandbox_id, payload["recordingId"]),
        )
        assert receipt_after_crash is not None
        assert json.loads(receipt_after_crash["response_json"])["syncStatus"] == "processing"
        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM tasks WHERE source_id = ?",
            (expected_source_id,),
        )["total"] == 1
        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM event_line_activities WHERE source_type = 'mobile_recording_text' AND source_id = ?",
            (payload["recordingId"],),
        )["total"] == 0

        monkeypatch.setattr(main_module, "ingest_user_input", real_ingest_user_input)
        recovered = client.post("/api/v1/mobile/recordings/text-ingest", json=payload)
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["syncStatus"] == "synced"
        replay = client.post("/api/v1/mobile/recordings/text-ingest", json=payload)
        assert replay.status_code == 200
        assert replay.json() == recovered.json()

        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM tasks WHERE source_id = ?",
            (expected_source_id,),
        )["total"] == 1
        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM event_line_activities WHERE source_type = 'task_activity' AND source_id = ?",
            (recovered.json()["taskIds"][-1],),
        )["total"] == 1
        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM event_line_activities WHERE source_type = 'mobile_recording_text' AND source_id = ?",
            (payload["recordingId"],),
        )["total"] == 1
        assert db.fetchone(
            "SELECT COUNT(*) AS total FROM data_center_ingest_events WHERE source_type = 'mobile_recording_text' AND source_id = ?",
            (payload["recordingId"],),
        )["total"] == 1
        meeting = db.fetchone("SELECT transcript_text FROM meetings WHERE id = 'meeting-q1'")
        assert meeting["transcript_text"].count("项目设计待补完善") == 1
        final_receipt = db.fetchone(
            "SELECT response_json FROM mobile_recording_ingests WHERE sandbox_id = ? AND recording_id = ?",
            (sandbox_id, payload["recordingId"]),
        )
        assert json.loads(final_receipt["response_json"])["syncStatus"] == "synced"
    finally:
        client.__exit__(None, None, None)


def test_synced_replay_fails_closed_when_authoritative_file_is_tampered(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    try:
        seed_recording_context(client)
        payload = recording_payload("rec-file-integrity")
        first = client.post("/api/v1/mobile/recordings/text-ingest", json=payload)
        assert first.status_code == 200, first.text
        db = client.app.state.app_state.db
        document = db.fetchone("SELECT path FROM documents WHERE id = ?", (first.json()["documentId"],))
        Path(str(document["path"])).write_text("外部篡改内容\n", encoding="utf-8")

        replay = client.post("/api/v1/mobile/recordings/text-ingest", json=payload)
        assert replay.status_code == 409
        assert "权威文件内容已被改变" in replay.text
        assert Path(str(document["path"])).read_text(encoding="utf-8") == "外部篡改内容\n"
    finally:
        client.__exit__(None, None, None)


def test_derived_task_preserves_cloud_create_payload_and_retry_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_client(tmp_path)
    try:
        created_workspace = client.post(
            "/api/v1/workspaces",
            json={
                "kind": "organization",
                "name": "移动录音云同步测试组织",
                "cloudApiUrl": "https://mobile-recording-sync.example.test",
            },
        )
        assert created_workspace.status_code == 200, created_workspace.text
        sandbox_id = str(created_workspace.json()["activeSandboxId"])
        organization_id = "org_mobile_recording_sync"
        user_id = "user_mobile_recording_sync"
        bind_verified_organization_identity(
            client,
            sandbox_id,
            organization_id=organization_id,
            user_id=user_id,
            online=True,
        )
        assert seed_recording_context(client, owner_id=user_id) == sandbox_id
        db = client.app.state.app_state.db
        db.execute(
            """
            UPDATE event_lines
            SET cloud_id = 'cloud-eline-q1', sync_status = 'synced'
            WHERE id = 'eline-q1' AND sandbox_id = ?
            """,
            (sandbox_id,),
        )

        captured_threads: list[object] = []

        class CapturedThread:
            def __init__(self, target=None, args=(), kwargs=None, daemon=None):
                self.target = target
                self.args = args
                self.kwargs = kwargs or {}
                self.daemon = daemon

            def start(self) -> None:
                captured_threads.append(self)

        monkeypatch.setattr(main_module, "Thread", CapturedThread)
        payload = recording_payload("rec-cloud-retry")
        response = client.post("/api/v1/mobile/recordings/text-ingest", json=payload)
        assert response.status_code == 200, response.text
        generated_id = next(item for item in response.json()["taskIds"] if item != "task-local")
        pending = db.fetchone(
            """
            SELECT * FROM tasks WHERE id = ? AND sandbox_id = ? AND organization_id = ?
            """,
            (generated_id, sandbox_id, organization_id),
        )
        assert pending is not None
        assert pending["sync_status"] == "syncing"
        assert pending["pending_sync_action"] == "create"
        cloud_payload = json.loads(pending["cloud_payload_json"])
        assert cloud_payload["id"] == generated_id
        assert cloud_payload["sourceType"] == "mobile_recording_text"
        assert cloud_payload["sourceId"].startswith("rec-cloud-retry:action:")
        assert cloud_payload["clientId"] == "client_foundation"
        assert cloud_payload["eventLineId"] == "eline-q1"
        assert cloud_payload["ownerId"] == user_id
        assert cloud_payload["collaboratorIds"] == [user_id]

        sync_threads = [
            thread
            for thread in captured_threads
            if getattr(getattr(thread, "target", None), "__name__", "") == "_try_cloud_sync_task"
            and getattr(thread, "args", (None,))[0] == generated_id
        ]
        assert len(sync_threads) == 1
        cloud_requests: list[dict[str, object]] = []

        def unavailable_cloud(method: str, url: str, **kwargs):
            cloud_requests.append({"method": method, "url": url, "json": kwargs.get("json")})
            return httpx.Response(503, json={"detail": "temporary unavailable"})

        monkeypatch.setattr(main_module.httpx, "request", unavailable_cloud)
        sync_thread = sync_threads[0]
        sync_thread.target(*sync_thread.args, **sync_thread.kwargs)
        after_failure = db.fetchone("SELECT * FROM tasks WHERE id = ?", (generated_id,))
        assert after_failure["sync_status"] == "pending"
        assert after_failure["pending_sync_action"] == "create"
        assert after_failure["cloud_payload_json"]
        assert "temporary unavailable" in after_failure["last_sync_error"]

        def successful_cloud(method: str, url: str, **kwargs):
            cloud_requests.append({"method": method, "url": url, "json": kwargs.get("json")})
            body = dict(kwargs.get("json") or {})
            return httpx.Response(
                200,
                json={
                    **body,
                    "id": generated_id,
                    "organizationId": organization_id,
                    "createdAt": NOW,
                    "updatedAt": NOW,
                },
            )

        monkeypatch.setattr(main_module.httpx, "request", successful_cloud)
        sync_thread.target(*sync_thread.args, **sync_thread.kwargs)
        after_retry = db.fetchone("SELECT * FROM tasks WHERE id = ?", (generated_id,))
        assert after_retry["sync_status"] == "synced"
        assert after_retry["cloud_id"] == generated_id
        assert after_retry["pending_sync_action"] == ""
        assert after_retry["cloud_payload_json"] is None
        assert cloud_requests[-1]["method"] == "POST"
        assert str(cloud_requests[-1]["url"]).endswith("/api/v1/tasks")
        assert cloud_requests[-1]["json"]["sourceId"].startswith("rec-cloud-retry:action:")  # type: ignore[index]
    finally:
        client.__exit__(None, None, None)
