from __future__ import annotations

from typing import Any

import pytest

from app.services.active_queryable_authority import (
    ActiveQueryableError,
    ActiveQueryableReceipt,
)
from app.services import strict_working_document_reading_pack as reading_pack_module
from app.services.strict_working_document_reading_pack import (
    build_strict_working_document_reading_pack,
)


def _receipt(document_id: str) -> ActiveQueryableReceipt:
    return ActiveQueryableReceipt(
        contract="active-queryable-v1",
        client_id="client_strict_pack",
        document_id=document_id,
        v2_document_id=f"v2_{document_id}",
        knowledge_document_id=f"kd_{document_id}",
        version_chain_id=f"chain_{document_id}",
        version_number=1,
        section_count=1,
        chunk_count=1,
        source_versions={f"src_{document_id}": 1},
        activation_attempt_id="",
        activation_generation=0,
        materialization_receipt_id="receipt",
        materialization_kind="legacy",
        semantic_ready=True,
        semantic_generation=1,
    )


class _PackDb:
    def __init__(self, rows: dict[str, dict[str, str]]) -> None:
        self.rows = rows

    def fetchone(self, _sql: str, params: tuple[Any, ...]) -> dict[str, str] | None:
        return self.rows.get(str(params[1]))


def test_full_text_pack_keeps_late_pages_and_exact_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {
        "doc_selected": {
            "document_id": "doc_selected",
            "title": "所选文件.pdf",
            "file_name": "所选文件.pdf",
            "markdown_content": "<!-- page: 1 -->开头\n<!-- page: 9 -->LATE_PAGE_FACT",
            "content_hash": "hash-selected",
        },
        "doc_decoy": {
            "document_id": "doc_decoy",
            "title": "未选文件.pdf",
            "file_name": "未选文件.pdf",
            "markdown_content": "DECOY_SECRET",
            "content_hash": "hash-decoy",
        },
    }
    monkeypatch.setattr(
        reading_pack_module,
        "require_active_queryable_document",
        lambda _db, **kwargs: _receipt(str(kwargs["document_id"])),
    )

    pack = build_strict_working_document_reading_pack(
        _PackDb(rows),
        actor_scope={"actor_id": "tester"},
        client_id="client_strict_pack",
        prompt="只依据引用文件回答",
        document_ids=["doc_selected"],
    )

    assert "LATE_PAGE_FACT" in pack.content
    assert "DECOY_SECRET" not in pack.content
    assert "文件名中的日期只用于原样标识文件" in pack.content
    assert pack.document_ids == ("doc_selected",)
    assert pack.incomplete_coverage is False


def test_over_budget_pack_discloses_incomplete_coverage_and_keeps_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_text = "HEAD_FACT\n" + ("中段内容" * 1800) + "\nTAIL_FACT"
    rows = {
        "doc_long": {
            "document_id": "doc_long",
            "title": "长文件.pdf",
            "file_name": "长文件.pdf",
            "markdown_content": long_text,
            "content_hash": "hash-long",
        }
    }
    monkeypatch.setattr(
        reading_pack_module,
        "require_active_queryable_document",
        lambda _db, **kwargs: _receipt(str(kwargs["document_id"])),
    )

    pack = build_strict_working_document_reading_pack(
        _PackDb(rows),
        actor_scope={"actor_id": "tester"},
        client_id="client_strict_pack",
        prompt="只依据引用文件回答",
        document_ids=["doc_long"],
        max_chars=2400,
    )

    assert pack.incomplete_coverage is True
    assert pack.profile == "strict_working_document_coverage_sample_v1"
    assert "证据覆盖不完整" in pack.content
    assert "HEAD_FACT" in pack.content
    assert "TAIL_FACT" in pack.content
    assert len(pack.content) <= 2400


def test_authority_rejection_stops_before_content_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject(*_args: object, **_kwargs: object) -> ActiveQueryableReceipt:
        raise ActiveQueryableError("active_queryable_source_inactive", "来源已撤销")

    monkeypatch.setattr(
        reading_pack_module,
        "require_active_queryable_document",
        reject,
    )

    with pytest.raises(ActiveQueryableError, match="来源已撤销"):
        build_strict_working_document_reading_pack(
            _PackDb({}),
            actor_scope={"actor_id": "tester"},
            client_id="client_strict_pack",
            prompt="只依据引用文件回答",
            document_ids=["doc_revoked"],
        )
