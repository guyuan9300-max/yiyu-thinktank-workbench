from __future__ import annotations

from typing import Any

from app.services import local_model_optimizer as optimizer


def test_run_now_reports_first_model_failure(monkeypatch) -> None:
    task = {
        "id": "lmt_receipt",
        "sandbox_id": "sbx_receipt",
        "task_type": optimizer.TASK_TYPE_DOCUMENT_CARD,
        "attempts": 1,
        "max_attempts": 3,
    }
    monkeypatch.setattr(optimizer, "_claim_next_task", lambda *args, **kwargs: task)
    monkeypatch.setattr(
        optimizer,
        "_process_document_card_task",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("模型配置不可用")),
    )
    marked: list[str] = []
    monkeypatch.setattr(
        optimizer,
        "_mark_task_failed",
        lambda _db, _task, error: marked.append(str(error)),
    )

    result = optimizer.run_due_local_model_tasks(
        object(),  # type: ignore[arg-type]
        object(),
        sandbox_id="sbx_receipt",
        settings={"cooldownSecondsPerTask": 0},
        batch_size=1,
        force=True,
    )

    assert result["processed"] == 0
    assert result["failed"] == 1
    assert result["failure_reason"] == "模型配置不可用"
    assert marked == ["模型配置不可用"]
