"""互联网 PDF · 后台 OCR worker.

== 解决的真问题 ==

公益年报 PDF 95% 是扫描件 (image-based, 无文字层). 单个 25MB 95 页扫描件
完整 OCR (含 retry round 2/3) 实测 ~1-2 小时. 这种 IO+CPU 重的工作绝不能
卡在用户主流程里 (爬虫调用 / API 请求 / 字典 Stage 1 调用都不等).

== 闲时 worker 设计 ==

  1. 爬虫层只下载 PDF + 写 v2_documents (parse_status='pending_ocr') → 秒级返回
  2. 后台 worker daemon thread 启动 → 每 60s 扫一次 pending_ocr
  3. 取 1 个 PDF (按落档时间 FIFO) → 调 ingest_document_knowledge 完整 OCR
     (不限页数, 让 OCR retry 跑完, 目标是把整个年报里所有字段都抽出来)
  4. 完成后 parse_status='ready', 触发 fact_extractor + Stage 3 增量
  5. 串行处理避免并发资源冲突, 一个一个慢慢跑

== 机制化原则 ==

  · 用户感受不到 OCR 在跑 (后台线程, daemon, uvicorn 退出自动结束)
  · 30 个客户的 30 个年报 PDF 全部下载落档后, worker 自动顺序 OCR 完
  · 失败的 PDF 标 parse_status='ocr_failed' 跳过 (避免反复重跑)
  · 完整性优先: 不限 OCR 页数, 不切断 retry, 目标是抽完整个 PDF
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 现有 Schema 止血线：v2_documents.updated_at 暂作 OCR 活跃时间。
# 完整的跨进程租约仍需要 owner/expiry/fencing 字段，不能由这个阈值替代。
OCR_STALE_AFTER_SECONDS = 6 * 60 * 60
_ABANDONED_HEARTBEAT = "1970-01-01T00:00:00+00:00"
_RECOVERY_REASON = "OCR 超过安全阈值未刷新活跃时间，启动恢复已重新排队"
OCR_PAGE_LEASE_SECONDS = 10 * 60


class PdfPageJobBusy(RuntimeError):
    """A live knowledge_jobs owner already holds the sole PDF execution lease."""

# 内存状态 (供 UI 查询当前 OCR 进度)
_CURRENT_PROCESSING: dict[str, Any] = {
    "doc_id": None,
    "client_id": None,
    "file_name": None,
    "started_at": None,
    "stage": None,  # "ocr" / "fact_extract" / "stage3"
}


def get_current_processing_status() -> dict[str, Any]:
    """供 UI/API 查询: 当前 worker 在处理哪个 PDF.

    返回 dict 含: doc_id, client_id, file_name, started_at, stage. 没在跑时全 None.
    """
    return dict(_CURRENT_PROCESSING)


def _find_next_pending_pdf(db: Any) -> dict | None:
    """找下一个待 OCR 的 PDF.

    选取规则:
      - parse_status = 'pending_ocr'
      - content_domain = 'internet_enrichment'
      - kind = 'pdf'
      - 按 imported_at 升序 (先到先服务)
    """
    row = db.fetchone(
        """SELECT v.id AS v2_id, v.document_id, v.client_id, v.file_name, v.original_path,
                  v.imported_at, v.organization_id AS document_organization_id,
                  c.sandbox_id, s.organization_id, d.title
           FROM v2_documents v LEFT JOIN documents d ON d.id = v.document_id
           JOIN clients c ON c.id = v.client_id
           JOIN sandboxes s ON s.id = c.sandbox_id AND s.status = 'active'
           WHERE v.parse_status = 'pending_ocr'
             AND v.content_domain = 'internet_enrichment'
             AND v.kind = 'pdf'
           ORDER BY v.imported_at ASC
           LIMIT 1""",
    )
    return dict(row) if row else None


def claim_next_pending_pdf(db: Any, *, claimed_at: str | None = None) -> dict | None:
    """Atomically claim the FIFO V2 document row before any OCR side effect."""
    pending = _find_next_pending_pdf(db)
    if pending is None:
        return None
    if not _claim_pending_pdf(
        db,
        v2_document_id=str(pending["v2_id"]),
        claimed_at=claimed_at or datetime.now(timezone.utc).isoformat(),
    ):
        return None
    return pending


def _transaction_execute(db: Any, connection: Any, query: str, params: tuple[Any, ...]) -> Any:
    """优先使用事务连接；测试替身没有连接接口时退回 Database 外观。"""
    execute = getattr(connection, "execute", None)
    if callable(execute):
        return execute(query, params)
    return db.execute(query, params)


def _run_in_transaction(db: Any, callback: Any) -> Any:
    runner = getattr(db, "run_in_transaction", None)
    if callable(runner):
        return runner(callback)
    return callback(getattr(db, "conn", None))


def _stable_import_id(*, v2_document_id: str, source_path: str) -> str:
    """同一 V2 文档和稳定来源路径在所有重试中复用同一副作用令牌。"""
    normalized_source = str(Path(source_path).expanduser().resolve(strict=False))
    digest = hashlib.sha256(
        f"{v2_document_id}\0{normalized_source}".encode("utf-8")
    ).hexdigest()[:24]
    return f"imp_pdf_worker_{digest}"


def _claim_pending_pdf(db: Any, *, v2_document_id: str, claimed_at: str) -> bool:
    """用一条条件 UPDATE 原子领取；只有真正改到一行的连接能进入 OCR。"""
    query = """UPDATE v2_documents
               SET parse_status='ocr_running', parse_error=NULL, updated_at=?
               WHERE id=?
                 AND parse_status='pending_ocr'
                 AND content_domain='internet_enrichment'
                 AND kind='pdf'"""

    def claim(connection: Any) -> bool:
        cursor = _transaction_execute(
            db,
            connection,
            query,
            (claimed_at, v2_document_id),
        )
        rowcount = getattr(cursor, "rowcount", None)
        if rowcount is not None:
            return int(rowcount) == 1

        # 极简测试替身的 execute 不返回 cursor；真实 Database 总会走上面的
        # sqlite 事务连接。替身没有可查询状态时保持旧单元测试兼容。
        row = db.fetchone(
            "SELECT parse_status, updated_at FROM v2_documents WHERE id=?",
            (v2_document_id,),
        )
        if row is None:
            return True
        return (
            str(row["parse_status"] or "") == "ocr_running"
            and str(row["updated_at"] or "") == claimed_at
        )

    return bool(_run_in_transaction(db, claim))


def _touch_ocr_heartbeat(db: Any, *, v2_document_id: str) -> None:
    """在 OCR 批次进度到达时刷新活跃时间，不把它冒充逐页检查点。"""
    db.execute(
        """UPDATE v2_documents
           SET updated_at=?
           WHERE id=? AND parse_status='ocr_running'""",
        (datetime.now(timezone.utc).isoformat(), v2_document_id),
    )


def _mark_ocr_abandoned(db: Any, *, v2_document_id: str) -> None:
    """受控 BaseException 可明确放弃；真实硬崩溃仍由安全阈值判定。"""
    db.execute(
        """UPDATE v2_documents
           SET updated_at=?, parse_error=?
           WHERE id=? AND parse_status='ocr_running'""",
        (_ABANDONED_HEARTBEAT, "OCR 进程被非正常中断，等待启动恢复", v2_document_id),
    )


def recover_interrupted_ocr_jobs(
    db: Any,
    *,
    stale_after_seconds: float = OCR_STALE_AFTER_SECONDS,
) -> int:
    """把上次进程遗留的 OCR 运行态恢复为可重试态。

    页级任务先按持久化 owner/expiry/fencing 恢复：活进程绝不抢，死进程
    且租约过期才释放；若正文已入库则补写唯一终态，否则把 V2 文档重新
    排队。没有页任务的历史 ``ocr_running`` 行继续走保守心跳阈值恢复。
    """

    from app.services.internet_pdf_page_pipeline import recover_expired_dead_pdf_jobs

    page_scopes: list[dict[str, Any]] = []
    orphaned_retryable_scopes: list[dict[str, Any]] = []
    page_authority_v2_ids: set[str] = set()
    try:
        has_page_job_table = db.fetchone(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_jobs'"
        )
        if has_page_job_table is not None:
            for row in db.fetchall(
                "SELECT id, status, payload_json FROM knowledge_jobs WHERE job_type=?",
                ("internet_pdf_page_ocr_v1",),
            ):
                try:
                    import json

                    payload = json.loads(str(row["payload_json"] or "{}"))
                    v2_id = str((payload.get("scope") or {}).get("v2_document_id") or "")
                    if v2_id:
                        page_authority_v2_ids.add(v2_id)
                    if str(row["status"] or "") in {"queued", "failed"}:
                        scope = dict(payload.get("scope") or {})
                        scope["_job_id"] = str(row["id"] or "")
                        orphaned_retryable_scopes.append(scope)
                except (TypeError, ValueError):
                    continue
            page_scopes = recover_expired_dead_pdf_jobs(db)
    except Exception as exc:  # noqa: BLE001
        # Older disposable fixtures and pre-migration candidates continue onto
        # the conservative V2 heartbeat recovery below.
        logger.info("[internet-pdf-worker] page lease recovery unavailable: %s", exc)
    page_recovered = 0
    # A previous process can die after releasing a page lease but before it
    # mirrors that transition back to v2_documents.  Those already-queued (or
    # explicitly retryable failed) page authorities must therefore take the
    # same startup reconciliation path as leases released in this invocation.
    for scope in [*page_scopes, *orphaned_retryable_scopes]:
        v2_document_id = str(scope.get("v2_document_id") or "")
        v2_row = db.fetchone(
            "SELECT parse_status FROM v2_documents WHERE id=?",
            (v2_document_id,),
        )
        parse_status = str(v2_row["parse_status"] or "") if v2_row is not None else ""
        if parse_status in {"ready", "partial_ready"}:
            from app.services.internet_pdf_page_pipeline import (
                claim_pdf_job,
                complete_pdf_job,
            )

            recovery_claim = claim_pdf_job(
                db,
                job_id=str(scope.get("_job_id") or ""),
                lease_owner=f"pid:{os.getpid()}:startup-terminal-reconcile",
                lease_seconds=OCR_PAGE_LEASE_SECONDS,
            )
            if recovery_claim is not None and complete_pdf_job(db, recovery_claim):
                db.execute(
                    """UPDATE imports SET status='completed', imported_count=1,
                              skipped_count=0
                       WHERE mode='internet_pdf_worker' AND status='running'
                         AND client_id=? AND source_path=?""",
                    (
                        str(scope.get("client_id") or ""),
                        str(scope.get("source_path") or ""),
                    ),
                )
                continue
        requeued_at = datetime.now(timezone.utc).isoformat()

        def requeue_page_mirror(connection: Any) -> bool:
            cursor = _transaction_execute(
                db,
                connection,
                """UPDATE v2_documents
                   SET parse_status='pending_ocr', parse_error=?, updated_at=?
                   WHERE id=? AND parse_status IN ('ocr_running', 'ocr_failed')""",
                (
                    "页级 OCR 权威处于可重试态，启动恢复已重新排队",
                    requeued_at,
                    v2_document_id,
                ),
            )
            rowcount = getattr(cursor, "rowcount", None)
            if rowcount is not None:
                return int(rowcount) == 1
            row = db.fetchone(
                "SELECT parse_status, updated_at FROM v2_documents WHERE id=?",
                (v2_document_id,),
            )
            return bool(
                row is not None
                and str(row["parse_status"] or "") == "pending_ocr"
                and str(row["updated_at"] or "") == requeued_at
            )

        if bool(_run_in_transaction(db, requeue_page_mirror)):
            page_recovered += 1
        db.execute(
            """UPDATE imports SET status='failed'
               WHERE mode='internet_pdf_worker' AND status='running'
                 AND client_id=? AND source_path=?""",
            (
                str(scope.get("client_id") or ""),
                str(scope.get("source_path") or ""),
            ),
        )

    threshold = max(1.0, float(stale_after_seconds))
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    stale_before = (now - timedelta(seconds=threshold)).isoformat()

    def recover(connection: Any) -> int:
        execute = getattr(connection, "execute", None)
        if callable(execute):
            rows = list(
                execute(
                    """SELECT id, client_id, original_path FROM v2_documents
                       WHERE parse_status = 'ocr_running'
                         AND content_domain = 'internet_enrichment'
                         AND kind = 'pdf'
                         AND updated_at < ?""",
                    (stale_before,),
                ).fetchall()
            )
        else:
            rows = db.fetchall(
                """SELECT id, client_id, original_path FROM v2_documents
               WHERE parse_status = 'ocr_running'
                 AND content_domain = 'internet_enrichment'
                 AND kind = 'pdf'
                 AND updated_at < ?""",
                (stale_before,),
            )

        recovered = 0
        for row in rows:
            if str(row["id"]) in page_authority_v2_ids:
                continue
            cursor = _transaction_execute(
                db,
                connection,
                """UPDATE v2_documents
                   SET parse_status='pending_ocr',
                       parse_error=?,
                       updated_at=?
                   WHERE parse_status='ocr_running'
                     AND updated_at < ?
                     AND id=?""",
                (_RECOVERY_REASON, now_iso, stale_before, str(row["id"])),
            )
            rowcount = getattr(cursor, "rowcount", None)
            if rowcount is None or int(rowcount) == 1:
                recovered += 1

        # 只关闭本次明确回收文档对应的历史/当前 receipt；活跃任务不受影响。
        _transaction_execute(
            db,
            connection,
            """UPDATE imports SET status='failed'
               WHERE mode='internet_pdf_worker'
                 AND status='running'
                 AND EXISTS (
                     SELECT 1 FROM v2_documents v
                     WHERE v.client_id=imports.client_id
                       AND v.original_path=imports.source_path
                       AND v.content_domain='internet_enrichment'
                       AND v.kind='pdf'
                       AND v.parse_status='pending_ocr'
                       AND v.parse_error=?
                       AND v.updated_at=?
                 )""",
            (_RECOVERY_REASON, now_iso),
        )
        return recovered

    return page_recovered + int(_run_in_transaction(db, recover))


def _ensure_import_row(db: Any, *, import_id: str, client_id: str, source_path: str) -> None:
    """确保 imports 表有对应行 (满足 knowledge_documents FK)."""
    if db.fetchone("SELECT id FROM imports WHERE id = ?", (import_id,)):
        db.execute(
            """UPDATE imports
               SET status='running', imported_count=0, skipped_count=0
               WHERE id=? AND status='failed'""",
            (import_id,),
        )
        return
    now = datetime.now(timezone.utc).isoformat()
    try:
        db.execute(
            """INSERT INTO imports(id, client_id, source_path, mode, status, imported_count, skipped_count, created_at)
               VALUES (?, ?, ?, 'internet_pdf_worker', 'running', 0, 0, ?)""",
            (import_id, client_id, source_path, now),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[internet-pdf-worker] imports insert failed: %s", exc)


def _finish_import_row(db: Any, *, import_id: str, succeeded: bool) -> None:
    db.execute(
        """UPDATE imports
           SET status=?, imported_count=?, skipped_count=?
           WHERE id=? AND status='running'""",
        (
            "completed" if succeeded else "failed",
            1 if succeeded else 0,
            0 if succeeded else 1,
            import_id,
        ),
    )


def _require_authoritative_worker_import(
    db: Any,
    *,
    client_id: str,
    document_id: str,
) -> tuple[bool, str]:
    """互联网 PDF 后台入口必须服从统一资料高速公路的成功定义。

    OCR 完成、正文解析完成、甚至知识表写入完成，都不等于“前台可以安全读取”。
    只有来源生命周期、导入激活台账、知识投影、文件发布回执和版本一致性全部通过
    ``active_queryable_authority``，这个隐藏入口才允许把 import 计为成功。
    """

    try:
        from app.services.active_queryable_authority import (
            ActiveQueryableError,
            require_active_queryable_document,
        )
        from app.services.async_job_scope import resolve_client_workspace_context

        workspace_context = resolve_client_workspace_context(db, client_id)
        require_active_queryable_document(
            db,
            actor_scope={
                "organization_id": workspace_context.organization_id,
                "sandbox_id": workspace_context.sandbox_id,
            },
            client_id=client_id,
            document_id=document_id,
            require_files_published=True,
        )
        return True, ""
    except ActiveQueryableError as exc:
        return False, exc.code
    except Exception as exc:  # noqa: BLE001
        return False, exc.__class__.__name__


def _freeze_pdf_source(pdf_path: Path, *, data_dir: Path) -> tuple[Path, str]:
    """Create a content-addressed immutable snapshot after a double hash check."""
    from app.services.knowledge_v2 import hash_file_bytes

    initial_hash = str(hash_file_bytes(pdf_path) or "")
    if not initial_hash:
        raise RuntimeError("PDF source cannot be cryptographically versioned")
    snapshot_dir = data_dir / "internet_pdf_source_snapshots"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = snapshot_dir / f"{initial_hash}.pdf"
    if snapshot_path.exists():
        if str(hash_file_bytes(snapshot_path) or "") != initial_hash:
            raise RuntimeError("existing PDF source snapshot hash mismatch")
    else:
        staged_path = snapshot_dir / f".{initial_hash}.{uuid.uuid4().hex}.staged"
        try:
            shutil.copyfile(pdf_path, staged_path)
            source_after_copy = str(hash_file_bytes(pdf_path) or "")
            snapshot_hash = str(hash_file_bytes(staged_path) or "")
            if source_after_copy != initial_hash or snapshot_hash != initial_hash:
                raise RuntimeError("PDF source changed while its snapshot was being frozen")
            os.replace(staged_path, snapshot_path)
        finally:
            staged_path.unlink(missing_ok=True)
    return snapshot_path, f"sha256:{initial_hash}"


def _verify_frozen_pdf_source(
    *,
    source_path: Path,
    snapshot_path: Path,
    source_version: str,
) -> None:
    """Fail closed if either the user-visible source or immutable snapshot drifts."""
    from app.services.knowledge_v2 import hash_file_bytes

    expected_hash = str(source_version).removeprefix("sha256:")
    if not expected_hash:
        raise RuntimeError("PDF source version is missing")
    if str(hash_file_bytes(source_path) or "") != expected_hash:
        raise RuntimeError("PDF original source changed during page processing")
    if str(hash_file_bytes(snapshot_path) or "") != expected_hash:
        raise RuntimeError("PDF immutable source snapshot changed during page processing")


def _prepare_checkpointed_pdf(
    db: Any,
    *,
    pending: dict,
    pdf_path: Path,
    title: str,
    ai_service: Any,
    data_dir: Path,
    stop_event: threading.Event | None,
    on_claimed: Any | None = None,
) -> tuple[Any, Any] | None:
    """Persist every PDF page before returning one aggregate ingest input.

    ``None`` means the file cannot enter the page lane (for example an invalid
    PDF in a compatibility test), so the caller may use the legacy whole-file
    extractor.  A stopped run returns ``(None, claim)`` after a safe boundary.
    """
    from app.services import internet_pdf_page_pipeline as page_pipeline
    from app.services.knowledge_v2 import (
        ExtractedDocument,
        ExtractionMetadata,
        extract_pdf_page_text,
        inspect_pdf_page_count,
    )

    snapshot_path, source_version = _freeze_pdf_source(pdf_path, data_dir=data_dir)
    total_pages = inspect_pdf_page_count(snapshot_path)
    if total_pages is None or total_pages < 1:
        return None
    sandbox_id = str(pending.get("sandbox_id") or "").strip()
    organization_id = str(pending.get("organization_id") or "").strip()
    document_organization_id = str(
        pending.get("document_organization_id") or ""
    ).strip()
    if not sandbox_id:
        raise RuntimeError("PDF page job has no persisted sandbox owner")
    if document_organization_id and document_organization_id != organization_id:
        raise RuntimeError("PDF document organization differs from its sandbox owner")
    job_id = page_pipeline.ensure_pdf_job(
        db,
        v2_document_id=str(pending["v2_id"]),
        document_id=str(pending["document_id"]),
        client_id=str(pending["client_id"]),
        sandbox_id=sandbox_id,
        organization_id=organization_id,
        source_path=pdf_path,
        snapshot_path=snapshot_path,
        source_version=source_version,
        total_pages=total_pages,
    )
    claim = page_pipeline.claim_pdf_job(
        db,
        job_id=job_id,
        lease_owner=f"pid:{os.getpid()}:{uuid.uuid4().hex}",
        lease_seconds=OCR_PAGE_LEASE_SECONDS,
    )
    if claim is None:
        raise PdfPageJobBusy("internet PDF page job is already owned by a live worker")
    db.execute(
        """
        UPDATE v2_documents
           SET parse_status='ocr_running', parse_error=NULL, updated_at=?
         WHERE id=?
        """,
        (datetime.now(timezone.utc).isoformat(), str(pending["v2_id"])),
    )
    if on_claimed is not None:
        on_claimed()

    run_result = page_pipeline.run_pdf_pages(
        db,
        claim,
        total_pages=total_pages,
        process_page=lambda page: page_pipeline.PageDraft(
            *extract_pdf_page_text(
                snapshot_path,
                page_number=page,
                title=title,
                ai_service=ai_service,
                stop_event=stop_event,
            )
        ),
        verify_source=lambda: _verify_frozen_pdf_source(
            source_path=pdf_path,
            snapshot_path=snapshot_path,
            source_version=source_version,
        ),
        stop_event=stop_event,
    )
    if run_result.stopped:
        return None, claim
    if run_result.failed_page is not None:
        raise RuntimeError(
            f"PDF page {run_result.failed_page} failed: {run_result.failure_reason}"
        )

    rows = page_pipeline.load_page_artifacts(db, job_id=job_id)
    sections = [
        {"title": f"第 {int(row['page_number'])} 页", "text": str(row["content"])}
        for row in rows
        if str(row.get("artifact_status") or "") == "ready" and str(row.get("content") or "")
    ]
    failed_pages = max(0, total_pages - len(sections))
    text = "\n\n".join(
        f"## {section['title']}\n\n{section['text']}" for section in sections
    ).strip()
    if not text:
        page_pipeline.fail_pdf_job(
            db,
            claim,
            reason="internet PDF contains no usable text after all pages were classified",
        )
        raise RuntimeError("internet PDF page pipeline produced no usable text")
    extracted = ExtractedDocument(
        text=text,
        sections=sections,
        metadata=ExtractionMetadata(
            parse_status="ready",
            total_pages=total_pages,
            attempted_pages=total_pages,
            succeeded_pages=len(sections),
            failed_pages=failed_pages,
            partial=failed_pages > 0,
        ),
    )
    return extracted, claim


def _process_one_pdf(
    db: Any,
    ai_service: Any,
    data_dir: Path,
    pending: dict,
    *,
    background_work_dispatcher: Any | None = None,
    stop_event: threading.Event | None = None,
    already_claimed: bool = False,
) -> bool:
    """处理 1 个 pending PDF: 完整 OCR + ingest + fact 抽取.

    返回 True 表示成功；False 表示未领取或执行失败。
    """
    from app.services.knowledge_v2 import ingest_document_knowledge

    v2_id = str(pending["v2_id"])
    doc_id = str(pending["document_id"])
    client_id = str(pending["client_id"])
    file_name = str(pending["file_name"] or "")
    pdf_path = Path(pending["original_path"]) if pending["original_path"] else None
    title = str(pending.get("title") or file_name)

    if not pdf_path or not pdf_path.exists():
        logger.warning("[internet-pdf-worker] PDF 物理文件缺失, 跳过并标 ocr_failed: %s", pdf_path)
        try:
            db.execute(
                "UPDATE v2_documents SET parse_status='ocr_failed', parse_error=? WHERE id=?",
                ("PDF 物理文件缺失", v2_id),
            )
        except Exception:  # noqa: BLE001
            pass
        return False

    started_at = datetime.now(timezone.utc).isoformat()
    import_id = _stable_import_id(v2_document_id=v2_id, source_path=str(pdf_path))
    t0 = time.time()
    page_claim: Any | None = None
    import_started = False

    def mark_processing() -> None:
        _CURRENT_PROCESSING.update({
            "doc_id": doc_id,
            "client_id": client_id,
            "file_name": file_name,
            "started_at": started_at,
            "stage": "ocr",
        })

    try:
        prepared = _prepare_checkpointed_pdf(
            db,
            pending=pending,
            pdf_path=pdf_path,
            title=title,
            ai_service=ai_service,
            data_dir=data_dir,
            stop_event=stop_event,
            on_claimed=mark_processing,
        )
        pre_extracted_document = None
        if prepared is None:
            # Compatibility-only fallback for files that cannot enter the page
            # lane. Valid PDFs are authorized solely by knowledge_jobs above.
            if not already_claimed and not _claim_pending_pdf(
                db,
                v2_document_id=v2_id,
                claimed_at=started_at,
            ):
                logger.info(
                    "[internet-pdf-worker] legacy claim lost, skip duplicate OCR · v2_id=%s",
                    v2_id,
                )
                return False
            mark_processing()
        else:
            pre_extracted_document, page_claim = prepared
        _ensure_import_row(
            db,
            import_id=import_id,
            client_id=client_id,
            source_path=str(pdf_path),
        )
        import_started = True
        logger.info(
            "[internet-pdf-worker] start OCR · client=%s · file=%s · size=%.1fMB",
            client_id,
            file_name,
            pdf_path.stat().st_size / 1024 / 1024,
        )
        if prepared is not None:
            if pre_extracted_document is None:
                db.execute(
                    """UPDATE v2_documents
                       SET parse_status='pending_ocr', parse_error=?, updated_at=?
                       WHERE id=? AND parse_status='ocr_running'""",
                    (
                        "后台服务关闭，已在完整页边界暂停",
                        datetime.now(timezone.utc).isoformat(),
                        v2_id,
                    ),
                )
                _finish_import_row(db, import_id=import_id, succeeded=False)
                return False
        # 关键: ocr_max_pages 设大 (完整性优先), ocr_continue_to_end=True
        # 让 OCR pipeline 自己决定何时停 (retry 直到 doc_score ≥ 0.85)
        prepared = ingest_document_knowledge(
            db, data_dir=data_dir, client_id=client_id,
            background_work_dispatcher=background_work_dispatcher,
            import_id=import_id,
            document_id=doc_id, source_path=pdf_path, original_source_path=pdf_path,
            title=title, kind="pdf", source="internet_enrichment",
            fallback_excerpt=f"互联网 PDF · OCR worker 处理 · {file_name[:40]}",
            created_at=started_at,
            ai_service=ai_service,
            force_ocr=False,                 # fitz 抽得到文字就不强制 OCR
            ocr_max_pages=200,               # 实际公益年报很少 > 200 页
            ocr_continue_to_end=True,        # 完整跑, 不切断
            # 现有回调在每批 OCR 后触发，可作活跃心跳；它会吞异常，不能
            # 安全承载 stop/cancel，也不是逐页持久检查点。
            ocr_progress_callback=lambda _progress: _touch_ocr_heartbeat(
                db,
                v2_document_id=v2_id,
            ),
            pre_extracted_document=pre_extracted_document,
        )
        if isinstance(prepared, dict) and prepared.get("dedup_skipped"):
            logger.warning(
                "[internet-pdf-worker] ingest dedup skipped; not counted as success · import_id=%s document_id=%s reason=%s",
                import_id,
                doc_id,
                str(prepared.get("dedup_reason") or "family_dedup"),
            )
            _finish_import_row(db, import_id=import_id, succeeded=False)
            return False
        authoritative, authority_reason = _require_authoritative_worker_import(
            db,
            client_id=client_id,
            document_id=doc_id,
        )
        if not authoritative:
            logger.warning(
                "[internet-pdf-worker] import prepared but not active/queryable; not counted as success · import_id=%s document_id=%s reason=%s",
                import_id,
                doc_id,
                authority_reason or "missing_authoritative_receipt",
            )
            _finish_import_row(db, import_id=import_id, succeeded=False)
            return False
        if page_claim is not None:
            from app.services.internet_pdf_page_pipeline import complete_pdf_job

            if not complete_pdf_job(db, page_claim):
                raise RuntimeError("internet PDF page job lost its lease before terminal commit")
        elapsed = time.time() - t0
        logger.info("[internet-pdf-worker] OCR done · %s · %.0fs", file_name, elapsed)

        # ingest_document_knowledge 内部已经把 parse_status 改成 'ready' 并写 chunks
        _CURRENT_PROCESSING["stage"] = "fact_extract"

        # 触发 Stage 3 增量 (扫新增 chunks 抽属性) — 通过运行额外的字典补全步骤
        try:
            _touch_ocr_heartbeat(db, v2_document_id=v2_id)
            _trigger_stage3_increment(db, ai_service, client_id)
            _CURRENT_PROCESSING["stage"] = "stage3_done"
        except Exception as exc:  # noqa: BLE001
            logger.warning("[internet-pdf-worker] Stage 3 trigger failed: %s", exc)

        _finish_import_row(db, import_id=import_id, succeeded=True)
        return True
    except PdfPageJobBusy:
        logger.info(
            "[internet-pdf-worker] live page authority owns job, skip duplicate · v2_id=%s",
            v2_id,
        )
        return False
    except Exception as exc:  # noqa: BLE001
        elapsed = time.time() - t0
        logger.warning(
            "[internet-pdf-worker] OCR failed after %.0fs · %s · %s",
            elapsed, file_name, exc,
        )
        try:
            db.execute(
                "UPDATE v2_documents SET parse_status='ocr_failed', parse_error=? WHERE id=?",
                (str(exc)[:500], v2_id),
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            if import_started:
                _finish_import_row(db, import_id=import_id, succeeded=False)
        except Exception:  # noqa: BLE001
            # 启动恢复会把任何遗留 running import 收口为 failed。
            pass
        if page_claim is not None:
            try:
                from app.services.internet_pdf_page_pipeline import pause_pdf_job

                pause_pdf_job(db, page_claim, reason=f"ingest failed: {type(exc).__name__}")
            except Exception:  # noqa: BLE001
                pass
        return False
    except BaseException:
        # 测试和受控退出可明确标记放弃；SIGKILL 等硬崩溃无法执行此分支，
        # 会保留最后心跳并仅在超过安全阈值后由启动恢复接管。
        try:
            _mark_ocr_abandoned(db, v2_document_id=v2_id)
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        _CURRENT_PROCESSING.update({
            "doc_id": None, "client_id": None, "file_name": None,
            "started_at": None, "stage": None,
        })


def _trigger_stage3_increment(db: Any, ai_service: Any, client_id: str) -> None:
    """单 PDF OCR 完成后, 跑一次 Stage 3 compact 把新增 chunks 抽进字典 pending.

    用 compact 模式 timeout 240s, 因为只是增量, 不需要 full prompt.
    """
    from app.services.glossary_attribute_extractor import extract_candidates
    extract_candidates(db, ai_service, client_id, compact=True,
                       timeout_seconds=240.0, max_tokens=8000)


def _worker_loop(
    db: Any,
    ai_service: Any,
    data_dir: Path,
    sleep_secs: float = 60,
    *,
    stop_event: threading.Event | None = None,
    background_work_dispatcher: Any | None = None,
) -> None:
    """主循环: 每 sleep_secs 秒扫一次 pending_ocr, 取一个跑.

    由 app lifecycle 持有并在 shutdown 时 stop + join.
    """
    worker_stop = stop_event or threading.Event()
    logger.info("[internet-pdf-worker] worker daemon started · sleep_secs=%d", sleep_secs)
    while not worker_stop.is_set():
        try:
            pending = _find_next_pending_pdf(db)
            if worker_stop.is_set():
                break
            if pending:
                logger.info(
                    "[internet-pdf-worker] picked PDF · client=%s · file=%s",
                    pending["client_id"], pending["file_name"],
                )
                _process_one_pdf(
                    db,
                    ai_service,
                    data_dir,
                    pending,
                    background_work_dispatcher=background_work_dispatcher,
                    stop_event=worker_stop,
                    already_claimed=False,
                )
                # 处理完一个继续找下一个, 不睡 (闲时尽快消化队列)
                continue
            # 没有待处理 PDF, 睡 sleep_secs 后再扫
            if worker_stop.wait(timeout=sleep_secs):
                break
        except Exception as exc:  # noqa: BLE001
            logger.warning("[internet-pdf-worker] loop iteration failed: %s", exc)
            if worker_stop.wait(timeout=sleep_secs):
                break
    logger.info("[internet-pdf-worker] worker stopped")


def start_worker_if_not_running(
    db: Any,
    ai_service: Any,
    data_dir: Path,
    *,
    stop_event: threading.Event | None = None,
) -> threading.Thread:
    """兼容旧调用点；新代码应由 ``BackgroundWorkRegistry`` 启动。

    不再使用进程全局布尔单例，否则同进程第二个 app 会错误复用第一个
    app 的 Database。调用者必须保存返回句柄并负责 stop + join。
    """

    worker_stop = stop_event or threading.Event()
    thread = threading.Thread(
        target=_worker_loop,
        args=(db, ai_service, data_dir),
        kwargs={"sleep_secs": 60, "stop_event": worker_stop},
        daemon=True,
        name="internet_pdf_ocr_worker",
    )
    thread.start()
    logger.info("[internet-pdf-worker] daemon thread spawned")
    return thread
