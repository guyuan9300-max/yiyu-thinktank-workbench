"""Build the exact full-text pack for an authorized strict-document answer.

Retrieval evidence is intentionally top-k and therefore cannot stand in for a
user explicitly attaching a file and asking the model to read that file.  This
module keeps the stronger operation behind the same active/queryable authority
gate, then loads only the exact stable document IDs resolved by the strict
source scope.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from app.services.active_queryable_authority import (
    ActiveQueryableReceipt,
    require_active_queryable_document,
)


class StrictWorkingDocumentReadingPackError(RuntimeError):
    """The strict reading pack cannot be built without weakening its boundary."""


@dataclass(frozen=True)
class StrictWorkingDocumentReadingPack:
    content: str
    profile: str
    document_ids: tuple[str, ...]
    source_counts: dict[str, int]
    candidate_context_chars: int
    context_chars: int
    incomplete_coverage: bool
    coverage_omissions: tuple[str, ...]
    boundary_notes: tuple[str, ...]


def _normalize_document_ids(values: Iterable[object]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            normalized
            for item in values
            if (normalized := str(item or "").strip())
        )
    )


def _load_authorized_document(
    db: Any,
    *,
    actor_scope: Any,
    client_id: str,
    document_id: str,
) -> tuple[ActiveQueryableReceipt, dict[str, str]]:
    receipt = require_active_queryable_document(
        db,
        actor_scope=actor_scope,
        client_id=client_id,
        document_id=document_id,
    )
    row = db.fetchone(
        """
        SELECT d.id AS document_id,
               COALESCE(NULLIF(d.title, ''), NULLIF(vd.file_name, ''), d.id) AS title,
               COALESCE(vd.file_name, '') AS file_name,
               COALESCE(vd.markdown_content, '') AS markdown_content,
               COALESCE(vd.content_hash, '') AS content_hash
          FROM documents d
          JOIN v2_documents vd
            ON vd.document_id=d.id AND vd.client_id=d.client_id
         WHERE d.client_id=? AND d.id=? AND vd.id=?
        """,
        (client_id, document_id, receipt.v2_document_id),
    )
    if row is None:
        raise StrictWorkingDocumentReadingPackError(
            f"strict_reading_projection_missing:{document_id}"
        )
    markdown = str(row["markdown_content"] or "").strip()
    if not markdown:
        raise StrictWorkingDocumentReadingPackError(
            f"strict_reading_content_missing:{document_id}"
        )
    # Recheck after loading so a projection replacement between the authority
    # read and the content read cannot silently win this model-input boundary.
    current = require_active_queryable_document(
        db,
        actor_scope=actor_scope,
        client_id=client_id,
        document_id=document_id,
        expected_version_number=receipt.version_number,
    )
    if current != receipt:
        raise StrictWorkingDocumentReadingPackError(
            f"strict_reading_authority_changed:{document_id}"
        )
    return receipt, {
        "document_id": document_id,
        "title": str(row["title"] or document_id).strip() or document_id,
        "file_name": str(row["file_name"] or "").strip(),
        "markdown_content": markdown,
        "content_hash": str(row["content_hash"] or "").strip(),
    }


def _coverage_sample(text: str, budget: int) -> str:
    """Keep beginning, middle, and ending evidence when the full text cannot fit."""

    if len(text) <= budget:
        return text
    marker = "\n\n……【本文件中段因模型输入预算未完整送达】……\n\n"
    available = max(0, budget - (2 * len(marker)))
    if available <= 12:
        return text[:budget]
    head_size = int(available * 0.4)
    middle_size = int(available * 0.2)
    tail_size = available - head_size - middle_size
    middle_start = max(head_size, (len(text) - middle_size) // 2)
    return (
        text[:head_size].rstrip()
        + marker
        + text[middle_start : middle_start + middle_size].strip()
        + marker
        + text[-tail_size:].lstrip()
    )[:budget]


def build_strict_working_document_reading_pack(
    db: Any,
    *,
    actor_scope: Any,
    client_id: str,
    prompt: str,
    document_ids: Iterable[object],
    max_chars: int = 100000,
) -> StrictWorkingDocumentReadingPack:
    """Load full canonical markdown for the exact resolved strict allowlist."""

    normalized_client_id = str(client_id or "").strip()
    normalized_ids = _normalize_document_ids(document_ids)
    if not normalized_client_id or not normalized_ids:
        raise StrictWorkingDocumentReadingPackError("strict_reading_scope_missing")
    if max_chars < 2000:
        raise StrictWorkingDocumentReadingPackError("strict_reading_budget_too_small")

    loaded = [
        _load_authorized_document(
            db,
            actor_scope=actor_scope,
            client_id=normalized_client_id,
            document_id=document_id,
        )
        for document_id in normalized_ids
    ]
    instructions = "\n".join(
        [
            "【用户问题】",
            str(prompt or "").strip(),
            "",
            "【严格原文回答规则】",
            "只能使用下方「已允许原始文件全文阅读包」中明示的内容回答。",
            "不得使用客户画像、工作台状态、DNA、历史对话、战略包、结构化字段、已验证属性或模型常识补全事实。",
            "文件没有写的内容，必须明确说「原始文件中没有写」。",
            "引用页码时必须沿用正文中的页码标记；不要把片段序号当成页码。",
            "文件名中的日期只用于原样标识文件；正文没有明确写出时，不得把它改写成「某年」「某月」「某日」或当作资料事实。",
            "不要暴露系统过程或检索细节。",
        ]
    ).strip()

    documents: list[str] = []
    for index, (receipt, row) in enumerate(loaded, start=1):
        header = [
            f"【允许文件 {index}】",
            f"标题：{row['title']}",
            f"文档编号：{receipt.document_id}",
            f"知识版本：{receipt.version_number}",
        ]
        if row["file_name"] and row["file_name"] != row["title"]:
            header.append(f"原文件名：{row['file_name']}")
        header.extend(["", "【文件正文开始】", row["markdown_content"], "【文件正文结束】"])
        documents.append("\n".join(header).strip())

    full_content = (
        instructions
        + "\n\n【已允许原始文件全文阅读包】\n\n"
        + "\n\n".join(documents)
    ).strip()
    candidate_chars = len(full_content)
    if candidate_chars <= max_chars:
        return StrictWorkingDocumentReadingPack(
            content=full_content,
            profile="strict_working_document_fulltext_v1",
            document_ids=normalized_ids,
            source_counts={"raw_file": len(normalized_ids)},
            candidate_context_chars=candidate_chars,
            context_chars=candidate_chars,
            incomplete_coverage=False,
            coverage_omissions=(),
            boundary_notes=(
                "只读取严格资料范围解析出的稳定文档编号。",
                "每份正文在模型输入前后各复验一次 active/queryable 回执。",
            ),
        )

    coverage_notice = "\n".join(
        [
            "【证据覆盖状态】",
            "证据覆盖不完整：已授权文件全文超过本轮模型输入预算。",
            "不得声称已经读完、穷尽或比较全部内容；不得把未送达部分说成「原始文件中没有写」。",
            "请明确告知用户覆盖有限，并建议缩小到具体页码、章节或单个文件后重试。",
            f"候选上下文字符数：{candidate_chars}；本轮预算：{max_chars}。",
        ]
    )
    fixed = instructions + "\n\n" + coverage_notice + "\n\n【已允许原始文件覆盖采样包】\n\n"
    body_budget = max_chars - len(fixed)
    if body_budget <= len(normalized_ids) * 200:
        raise StrictWorkingDocumentReadingPackError("strict_reading_budget_too_small_for_scope")
    per_document_budget = body_budget // len(documents)
    sampled_documents = [
        _coverage_sample(document, per_document_budget)
        for document in documents
    ]
    delivered = (fixed + "\n\n".join(sampled_documents)).strip()[:max_chars]
    return StrictWorkingDocumentReadingPack(
        content=delivered,
        profile="strict_working_document_coverage_sample_v1",
        document_ids=normalized_ids,
        source_counts={"raw_file": len(normalized_ids)},
        candidate_context_chars=candidate_chars,
        context_chars=len(delivered),
        incomplete_coverage=True,
        coverage_omissions=tuple(
            f"{document_id}:full_text_exceeds_model_budget"
            for document_id in normalized_ids
        ),
        boundary_notes=(
            "只读取严格资料范围解析出的稳定文档编号。",
            "全文超出预算，模型只收到每份文件的头部、中部和尾部覆盖采样。",
        ),
    )
