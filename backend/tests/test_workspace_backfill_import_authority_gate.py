from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.services import knowledge_v2


class _FakeDb:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        self.calls.append((query, params))

    def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        self.calls.append((query, params))
        return None

    def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        return []


def test_workspace_backfill_prepared_document_is_not_counted_without_active_queryable_receipt(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    (workspace_root / "prepared-only.txt").write_text("这是一份已解析但尚未获得正式激活回执的资料。", encoding="utf-8")
    db = _FakeDb()

    monkeypatch.setattr(
        knowledge_v2,
        "resolve_client_workspace_context",
        lambda *_args, **_kwargs: SimpleNamespace(sandbox_id="sbx-test"),
    )
    monkeypatch.setattr(knowledge_v2, "ensure_client_folder_rows", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(knowledge_v2, "refresh_client_folder_counts", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        knowledge_v2,
        "ingest_document_knowledge",
        lambda *_args, **_kwargs: {"knowledge_document_id": "kd-prepared"},
    )
    monkeypatch.setattr(
        knowledge_v2,
        "_require_authoritative_backfill_import",
        lambda *_args, **_kwargs: (False, "active_queryable_import_not_committed"),
    )

    summary = knowledge_v2.backfill_workspace_import(
        db,
        data_dir=tmp_path,
        client_id="client-test",
        background_work_dispatcher=object(),
        source_root=workspace_root,
    )

    assert summary["imported"] == 0
    assert summary["skipped"] == 1
    assert any(
        "UPDATE imports SET imported_count = ?, skipped_count = ?, status = ?" in query
        and params[0] == 0
        and params[1] == 1
        and params[2] == "failed"
        for query, params in db.calls
    )
    assert not any(
        "UPDATE knowledge_jobs SET processed_items" in query and params[0] == 1
        for query, params in db.calls
    )
