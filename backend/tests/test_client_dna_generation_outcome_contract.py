from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from app.models import AiStructuredResponse
from app.services.ai import AiInvocationError
from app.services.derived_projection_access import list_authorized_client_dna_rows
from app.services.memory_foundation import refresh_organization_notebook_snapshot
from tests.test_workspace_chat_legacy_value_recovery import (
    _create_client,
    _make_client,
    _wait_for_knowledge,
)


CLIENT_DNA_MODULE_KEYS = (
    "organization_intro",
    "business_intro",
    "team_intro",
    "market_intro",
)


def _import_source_and_wait(client, client_id: str, source: Path) -> None:
    imported = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "file", "paths": [str(source)]},
    )
    assert imported.status_code == 200, imported.text
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    _wait_for_existing_dna_generation(client.app.state.app_state.db)


def _start_generation_and_wait(client, client_id: str) -> dict:
    generated = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert generated.status_code == 200, generated.text
    return _wait_for_job(client.app.state.app_state.db, str(generated.json()["id"]))


def _dna_rows(db, client_id: str) -> dict[str, dict]:
    return {
        str(row["module_key"]): dict(row)
        for row in db.fetchall(
            """SELECT module_key, markdown_content, content_hash, updated_at, source_kind
               FROM client_dna_documents
               WHERE client_id = ?
               ORDER BY module_key""",
            (client_id,),
        )
    }


def _successful_structured(label: str) -> AiStructuredResponse:
    return AiStructuredResponse(
        judgment=f"{label}的执行摘要。",
        content=f"## {label}\n\n这是已通过质量门禁的正文。",
        analysis="继续补充预算明细。",
        actions="source.md",
        timeline="补齐资料后再确认。",
    )


def _prepare_authoritative_dna(monkeypatch, client, client_id: str) -> dict[str, dict]:
    call_number = 0

    def _generate_good(*_args, **_kwargs) -> AiStructuredResponse:
        nonlocal call_number
        call_number += 1
        return _successful_structured(f"原正式稿-{call_number}")

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_fast_structured", _generate_good)
    status = _start_generation_and_wait(client, client_id)
    assert status["status"] == "completed", status
    assert int(status["processed_items"]) == len(CLIENT_DNA_MODULE_KEYS)
    rows = _dna_rows(client.app.state.app_state.db, client_id)
    assert set(rows) == set(CLIENT_DNA_MODULE_KEYS)
    return rows


def _wait_for_job(db, job_id: str, timeout_seconds: float = 20.0) -> dict:
    deadline = time.time() + timeout_seconds
    row = None
    while time.time() < deadline:
        row = db.fetchone(
            "SELECT status, processed_items, last_error FROM knowledge_jobs WHERE id = ?",
            (job_id,),
        )
        if row is not None and str(row["status"]) not in {"queued", "running"}:
            return dict(row)
        time.sleep(0.05)
    raise AssertionError(f"knowledge job did not settle: {dict(row) if row else None}")


def _wait_for_existing_dna_generation(db, timeout_seconds: float = 20.0) -> None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        row = db.fetchone(
            """SELECT COUNT(*) AS pending
               FROM knowledge_jobs
               WHERE job_type = 'generate_client_dna_candidates'
                 AND status IN ('queued', 'running')"""
        )
        if row is not None and int(row["pending"] or 0) == 0:
            return
        time.sleep(0.05)
    raise AssertionError("existing client DNA generation did not settle")


def test_generated_client_dna_stays_reviewable_but_cannot_become_ai_authority(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "客户DNA候选权威隔离")
    source = tmp_path / "source-candidate-authority.md"
    source.write_text(
        "# 心桥计划二期\n候选材料只用于测试AI候选与已确认事实的隔离。",
        encoding="utf-8",
    )
    _import_source_and_wait(client, client_id, source)
    _prepare_authoritative_dna(monkeypatch, client, client_id)
    db = client.app.state.app_state.db

    # The review surface can display the generated drafts and says exactly
    # what they are.  Source authorization is necessary for visibility, but
    # it is not sufficient to promote an AI interpretation into authority.
    listed = client.get(f"/api/v1/clients/{client_id}/dna-documents")
    assert listed.status_code == 200, listed.text
    generated_modules = [item for item in listed.json()["modules"] if item["hasDocument"]]
    assert len(generated_modules) == len(CLIENT_DNA_MODULE_KEYS)
    assert all(item["authorityStatus"] == "ai_candidate" for item in generated_modules)
    assert all("不得作为事实" in item["consumerWarning"] for item in generated_modules)

    # Ordinary data-center consumers are authoritative by default and must not
    # silently feed these drafts into another model, report or fact extractor.
    assert list_authorized_client_dna_rows(db, client_id) == []
    reviewable = list_authorized_client_dna_rows(
        db,
        client_id,
        include_generated_candidates=True,
    )
    assert len(reviewable) == len(CLIENT_DNA_MODULE_KEYS)
    assert all(row["authority_status"] == "ai_candidate" for row in reviewable)

    snapshot = refresh_organization_notebook_snapshot(db, client_id)
    assert snapshot is not None
    serialized_snapshot = json.dumps(snapshot.model_dump(), ensure_ascii=False)
    assert "原正式稿" not in serialized_snapshot


def test_all_degraded_client_dna_drafts_cannot_report_completed(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "客户DNA降级回执反对审查")
    source = tmp_path / "source.md"
    source.write_text(
        "# 心桥计划二期\n负责人林晓岚，预算48万元，执行期为2026年8月至2027年1月。",
        encoding="utf-8",
    )

    imported = client.post(
        "/api/v1/imports",
        json={"clientId": client_id, "mode": "file", "paths": [str(source)]},
    )
    assert imported.status_code == 200, imported.text
    assert _wait_for_knowledge(client, client_id)["lastJobStatus"] == "completed"
    _wait_for_existing_dna_generation(client.app.state.app_state.db)

    def _always_fail(*_args, **_kwargs):
        raise AiInvocationError("openai_compatible", "上游模型读取超时")

    monkeypatch.setattr(
        client.app.state.app_state.ai,
        "generate_fast_structured",
        _always_fail,
    )
    generated = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert generated.status_code == 200, generated.text

    status = _wait_for_job(
        client.app.state.app_state.db,
        str(generated.json()["id"]),
    )
    assert status["status"] == "failed"
    assert int(status["processed_items"]) == 0
    assert "超时" in str(status["last_error"] or "")
    fallback_events = client.app.state.app_state.db.fetchall(
        """SELECT detail_json
           FROM knowledge_job_events
           WHERE job_id = ? AND level = 'warning'
           ORDER BY created_at""",
        (str(generated.json()["id"]),),
    )
    assert fallback_events
    assert all(
        json.loads(str(event["detail_json"] or "{}")).get("errorKind") == "read_timeout"
        for event in fallback_events
    )


def test_all_degraded_generation_preserves_existing_authoritative_dna(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "客户DNA失败不覆盖正式稿")
    source = tmp_path / "source-preserve.md"
    source.write_text(
        "# 心桥计划正式资料\n负责人林晓岚，预算48万元，执行期为2026年8月至2027年1月。",
        encoding="utf-8",
    )
    _import_source_and_wait(client, client_id, source)
    before = _prepare_authoritative_dna(monkeypatch, client, client_id)

    def _always_fail(*_args, **_kwargs):
        raise AiInvocationError("openai_compatible", "上游模型读取超时")

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_fast_structured", _always_fail)
    status = _start_generation_and_wait(client, client_id)

    assert status["status"] == "failed"
    assert int(status["processed_items"]) == 0
    after = _dna_rows(client.app.state.app_state.db, client_id)
    assert after == before, "全部降级时必须保留上一份可用的正式 DNA，不得用拼接稿覆盖"

    listed = client.get(f"/api/v1/clients/{client_id}/dna-documents")
    assert listed.status_code == 200, listed.text
    listed_by_key = {item["moduleKey"]: item for item in listed.json()["modules"]}
    assert {
        key: listed_by_key[key]["markdownContent"]
        for key in CLIENT_DNA_MODULE_KEYS
    } == {
        key: before[key]["markdown_content"]
        for key in CLIENT_DNA_MODULE_KEYS
    }, "失败后的授权读取链必须继续返回原正式稿"


def test_all_degraded_generation_without_previous_dna_creates_no_current_row(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "客户DNA失败不产生当前稿")
    source = tmp_path / "source-no-current.md"
    source.write_text(
        "# 心桥计划原始资料\n项目每周复盘，每月与客户确认里程碑。",
        encoding="utf-8",
    )
    _import_source_and_wait(client, client_id, source)
    db = client.app.state.app_state.db
    db.execute(
        "DELETE FROM derived_projection_source_dependencies WHERE projection_type = 'client_dna_document' AND client_id = ?",
        (client_id,),
    )
    db.execute("DELETE FROM client_dna_documents WHERE client_id = ?", (client_id,))
    assert _dna_rows(db, client_id) == {}

    def _always_fail(*_args, **_kwargs):
        raise AiInvocationError("openai_compatible", "上游模型读取超时")

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_fast_structured", _always_fail)
    status = _start_generation_and_wait(client, client_id)

    assert status["status"] == "failed"
    assert int(status["processed_items"]) == 0
    assert _dna_rows(db, client_id) == {}, "没有旧稿时，生成失败不得创建 current DNA 记录"
    assert int(
        db.scalar(
            """SELECT COUNT(*)
               FROM derived_projection_source_dependencies
               WHERE projection_type = 'client_dna_document' AND client_id = ?""",
            (client_id,),
        )
        or 0
    ) == 0, "失败稿不得获得授权来源依赖回执"
    listed = client.get(f"/api/v1/clients/{client_id}/dna-documents")
    assert listed.status_code == 200, listed.text
    assert all(not item["hasDocument"] for item in listed.json()["modules"])


def test_partial_generation_updates_only_successful_modules_and_preserves_failed_ones(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "客户DNA部分成功原子性")
    source = tmp_path / "source-partial.md"
    source.write_text(
        "# 心桥计划部分成功资料\n项目有四个 DNA 模块，必须逐模块保留最后一份可用版本。",
        encoding="utf-8",
    )
    _import_source_and_wait(client, client_id, source)
    before = _prepare_authoritative_dna(monkeypatch, client, client_id)
    call_number = 0

    def _two_success_two_fail(*_args, **_kwargs) -> AiStructuredResponse:
        nonlocal call_number
        call_number += 1
        if call_number <= 2:
            return _successful_structured(f"部分成功新稿-{call_number}")
        raise AiInvocationError("openai_compatible", "上游模型读取超时")

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_fast_structured", _two_success_two_fail)
    status = _start_generation_and_wait(client, client_id)

    assert status["status"] == "failed"
    assert int(status["processed_items"]) == 2
    after = _dna_rows(client.app.state.app_state.db, client_id)
    successful_keys = CLIENT_DNA_MODULE_KEYS[:2]
    failed_keys = CLIENT_DNA_MODULE_KEYS[2:]
    for index, module_key in enumerate(successful_keys, start=1):
        assert f"部分成功新稿-{index}" in after[module_key]["markdown_content"]
        assert after[module_key]["content_hash"] != before[module_key]["content_hash"]
    for module_key in failed_keys:
        assert after[module_key] == before[module_key], (
            f"{module_key} 生成失败时必须保留原正式稿，不得保存降级拼接稿"
        )

    listed = client.get(f"/api/v1/clients/{client_id}/dna-documents")
    assert listed.status_code == 200, listed.text
    listed_by_key = {item["moduleKey"]: item for item in listed.json()["modules"]}
    for module_key in failed_keys:
        assert listed_by_key[module_key]["markdownContent"] == before[module_key]["markdown_content"]


def test_client_dna_model_calls_share_one_snapshot_and_never_exceed_two_in_flight(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "客户DNA双车道并发门禁")
    source = tmp_path / "source-concurrency.md"
    source.write_text(
        "# 心桥计划二期\n负责人林晓岚，预算48万元，截止2026年7月29日。",
        encoding="utf-8",
    )
    _import_source_and_wait(client, client_id, source)

    lock = threading.Lock()
    active_calls = 0
    peak_calls = 0
    call_number = 0

    def _slow_success(*_args, **_kwargs) -> AiStructuredResponse:
        nonlocal active_calls, peak_calls, call_number
        with lock:
            call_number += 1
            label = f"并发候选-{call_number}"
            active_calls += 1
            peak_calls = max(peak_calls, active_calls)
        try:
            time.sleep(0.08)
            return _successful_structured(label)
        finally:
            with lock:
                active_calls -= 1

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_fast_structured", _slow_success)
    generated = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert generated.status_code == 200, generated.text
    job_id = str(generated.json()["id"])
    status = _wait_for_job(client.app.state.app_state.db, job_id)

    assert status["status"] == "completed"
    assert int(status["processed_items"]) == 4
    assert call_number == 4
    assert peak_calls == 2, "候选生成应使用两条受控车道，不能退化为串行或四路洪峰"

    event_rows = client.app.state.app_state.db.fetchall(
        """SELECT detail_json
           FROM knowledge_job_events
           WHERE job_id = ? AND message LIKE '已生成 % 候选文档'
           ORDER BY id""",
        (job_id,),
    )
    event_details = [json.loads(str(row["detail_json"] or "{}")) for row in event_rows]
    assert len(event_details) == 4
    snapshot_hashes = {str(detail.get("evidenceSnapshotHash") or "") for detail in event_details}
    assert len(snapshot_hashes) == 1
    assert "" not in snapshot_hashes
    assert {str(detail.get("outcome") or "") for detail in event_details} == {"published"}

    progress = client.get(f"/api/v1/clients/{client_id}/knowledge/progress")
    assert progress.status_code == 200, progress.text
    job = next(item for item in progress.json()["knowledgeJobs"] if item["id"] == job_id)
    module_receipts = [event for event in job["recentEvents"] if event.get("moduleKey")]
    assert len(module_receipts) == 4
    assert {event["moduleKey"] for event in module_receipts} == set(CLIENT_DNA_MODULE_KEYS)
    assert {event["outcome"] for event in module_receipts} == {"published"}
    assert {event["evidenceSnapshotHash"] for event in module_receipts} == snapshot_hashes
    assert all(event["publishedContentHash"] for event in module_receipts)


def test_source_revoked_during_generation_rejects_all_stale_publications(
    monkeypatch,
    tmp_path: Path,
) -> None:
    client = _make_client(tmp_path)
    client_id = _create_client(client, "客户DNA生成中撤权门禁")
    source = tmp_path / "source-revoke-during-generation.md"
    source.write_text(
        "# 心桥计划二期\n负责人林晓岚，预算48万元，截止2026年7月29日。",
        encoding="utf-8",
    )
    _import_source_and_wait(client, client_id, source)
    before = _prepare_authoritative_dna(monkeypatch, client, client_id)
    db = client.app.state.app_state.db
    document_row = db.fetchone(
        "SELECT id FROM documents WHERE client_id = ? AND title = ?",
        (client_id, source.name),
    )
    assert document_row is not None

    model_started = threading.Event()
    allow_model_to_finish = threading.Event()

    def _blocked_success(*_args, **_kwargs) -> AiStructuredResponse:
        model_started.set()
        assert allow_model_to_finish.wait(timeout=5.0)
        return _successful_structured("撤权后不得发布的新稿")

    monkeypatch.setattr(client.app.state.app_state.ai, "generate_fast_structured", _blocked_success)
    generated = client.post(
        f"/api/v1/clients/{client_id}/dna-documents/generate",
        json={"refreshGenerated": True},
    )
    assert generated.status_code == 200, generated.text
    assert model_started.wait(timeout=5.0), "模型调用没有进入冻结快照阶段"

    revoked = client.delete(
        f"/api/v1/clients/{client_id}/documents/{str(document_row['id'])}",
    )
    assert revoked.status_code == 200, revoked.text
    allow_model_to_finish.set()

    job_id = str(generated.json()["id"])
    status = _wait_for_job(db, job_id)
    assert status["status"] == "failed"
    assert int(status["processed_items"]) == 0
    assert _dna_rows(db, client_id) == before, "撤权后不得把基于旧快照的新稿写入权威表"

    warning_rows = db.fetchall(
        """SELECT detail_json
           FROM knowledge_job_events
           WHERE job_id = ? AND level = 'warning'""",
        (job_id,),
    )
    warning_details = [json.loads(str(row["detail_json"] or "{}")) for row in warning_rows]
    assert len(warning_details) == 4
    assert {detail.get("errorKind") for detail in warning_details} == {"source_changed"}
    assert all(detail.get("outcome") == "failed" for detail in warning_details)
