"""资料目录、版本、分块、检索和规范生成文档的主干服务。

它位于三层循环记忆高速公路的“目录/索引层”：原件先获得稳定文档身份和版本链，
再形成可读正文、分块与向量投影。所有读取必须继续服从来源生命周期和查看者范围；
``current`` 只表示版本位置，绝不能覆盖来源已经 ``revoked`` 的授权事实。

维护时尤其禁止两类看似省事的合并：不能因为正文哈希相同就合并不同周次、任务、
人物或项目的业务来源；不能让文件导入去重、生成文档幂等和版本升级共用一个模糊
条件。三者分别由来源身份、稳定文档编号和正式版本链裁决，才能独立撤销、引用和审计。

数据库事务与文件系统不能真正原子提交：管理文件必须先同目录暂存，再原子替换；若
数据库激活失败，文件要补偿回暂存区或保留可恢复回执，不能一边把新文件丢进垃圾区、
一边向前台报告成功。修改导入/重导路径时必须复验文件移动、数据库提交和失败补偿三者。

长期导航见 ``docs/益语智库数据库高速公路-中文维护导航.md``。
"""

from __future__ import annotations

import hashlib
import base64
import logging
import os
from io import BytesIO
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import perf_counter
from typing import Any, Callable
from urllib.parse import urlencode
from uuid import uuid4
from xml.etree import ElementTree as ET

from docx import Document as WordDocument

from app.db import Database, from_json, to_json
from app.services.async_job_scope import resolve_client_workspace_context
from app.services.workspace_context import WorkspaceContext
from app.services.data_center_access import (
    DataCenterAccessContext,
    active_queryable_document_allowlist,
    build_document_access_where,
    normalize_department_ids,
)
from app.services.knowledge_base import (
    append_file_reclass_event,
    get_vector_runtime_status,
    infer_query_categories,
)
from app.services.retrieval_model_settings import get_retrieval_model_settings
from app.services.judgment_projection_authority import (
    current_judgment_projection_predicate,
    current_judgment_version_predicate,
)
from app.services.vector_projection import (
    get_vector_projection_status,
    search_confirmed_vector_projection,
    validate_confirmed_vector_projection,
)
from app.services.shared_document_lineage import resolve_shared_document_lineage_for_fanout
from app.services.workspace_relation_docs import materialize_workspace_relation_documents

logger = logging.getLogger(__name__)


def _select_team_cloud_reuse_document(
    response: Any,
    *,
    expected_file_content_hash: str,
) -> dict[str, Any] | None:
    """Select an exact active team projection from the scoped search result."""

    expected_hash = str(expected_file_content_hash or "").strip()
    if not expected_hash or not isinstance(response, dict):
        return None
    items = response.get("items")
    if not isinstance(items, list):
        return None
    matches: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        document = item.get("v2Document")
        if not isinstance(document, dict):
            continue
        if str(document.get("fileContentHash") or "").strip() != expected_hash:
            continue
        if not str(document.get("markdownContent") or "").strip():
            continue
        matches.append(document)
    if not matches:
        return None
    # Different local clients may publish distinct document IDs for the same
    # immutable file bytes. Reuse remains safe only when every matching
    # projection carries exactly the same Markdown body.
    canonical_markdown = str(matches[0].get("markdownContent") or "")
    if any(
        str(document.get("markdownContent") or "") != canonical_markdown
        for document in matches[1:]
    ):
        return None
    return matches[0]


def _write_managed_text_atomically(path: Any, text: str) -> None:
    """同目录暂存后原子替换；暂存失败不触碰既有规范文件。"""

    if not isinstance(path, Path):
        # 保留可注入的路径协议，便于负向测试证明补偿行为。
        path.write_text(text, encoding="utf-8")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    staged_path = path.with_name(f".{path.name}.{uuid4().hex}.staged")
    try:
        staged_path.write_text(text, encoding="utf-8")
        staged_path.replace(path)
    finally:
        staged_path.unlink(missing_ok=True)


def _publish_immutable_managed_text(path: Path, text: str) -> None:
    """Publish content-addressed managed text without replacing any version.

    SQLite cannot atomically commit a filesystem replacement.  Canonical
    documents therefore publish each payload to a new content-addressed path.
    A crash before COMMIT can leave an unreferenced file, but can never mutate
    the file referenced by the last committed authority receipt.
    """

    payload = text.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.is_file() and path.read_bytes() == payload:
            return
        raise RuntimeError("immutable managed document path already contains different bytes")

    staged_path = path.with_name(f".{path.name}.{uuid4().hex}.staged")
    try:
        with staged_path.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # A hard link is an atomic no-overwrite publication on the same
            # filesystem.  Unlike replace(), it cannot clobber an authoritative
            # version if two writers race for the same content hash.
            os.link(staged_path, path)
        except FileExistsError:
            if not path.is_file() or path.read_bytes() != payload:
                raise RuntimeError(
                    "immutable managed document path raced with different bytes"
                )
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            # Some filesystems do not permit directory fsync.  The immutable
            # no-overwrite safety property still holds; durability is left to
            # the platform in that case.
            pass
    finally:
        staged_path.unlink(missing_ok=True)

try:
    from pypdf import PdfReader

    HAS_PYPDF = True
except Exception:  # pragma: no cover - runtime dependency
    PdfReader = None  # type: ignore[assignment]
    HAS_PYPDF = False

try:
    import fitz  # type: ignore[import-untyped]

    HAS_PYMUPDF = True
except Exception:  # pragma: no cover - optional runtime dependency
    fitz = None  # type: ignore[assignment]
    HAS_PYMUPDF = False

try:
    from PIL import Image, ImageOps

    HAS_PILLOW = True
except Exception:  # pragma: no cover - optional runtime dependency
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    HAS_PILLOW = False


V2_PIPELINE_VERSION = "v2-minimal-evidence"
MAIN_KNOWLEDGE_STATUS_JOB_TYPES = ("ingest_import", "backfill_workspace_import")
_AUXILIARY_KNOWLEDGE_JOB_TYPES = ("generate_client_dna_candidates",)
INDEPENDENT_GENERATED_DOCUMENT_SOURCES = {
    "answer_export_doc",
    "answer_memory_doc",
    "consultation_knowledge_memory",
    "template_fill",
}
TEXT_EXTENSIONS = {".md", ".txt", ".json", ".csv"}
ARCHIVE_XML_EXTENSIONS = {".pptx", ".xlsx"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
ONLINE_TRANSCRIPT_CATEGORY = "线上转写"
UNIFIED_FOLDER_LABEL = "资料库"
SYSTEM_FOLDER_CATEGORIES = [UNIFIED_FOLDER_LABEL]
# 旧常量保留：迁移脚本需要识别这些目录作为搬运源。
LEGACY_SYSTEM_FOLDER_CATEGORIES = ["收件箱", ONLINE_TRANSCRIPT_CATEGORY, "待处理", "归档"]
LEGACY_FIXED_CATEGORIES = [
    "财务与筹款",
    "品牌与传播",
    "项目与业务",
    "组织与战略",
    "其他资料",
    ONLINE_TRANSCRIPT_CATEGORY,
    "战略陪伴",
]


def _knowledge_status_table_exists(db: Database, table_name: str) -> bool:
    row = db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (table_name,),
    )
    return row is not None


def _activation_outbox_counts_for_knowledge_status(
    db: Database,
    *,
    sandbox_id: str,
    client_id: str,
) -> tuple[int, int]:
    """Count post-import activation work that must settle before UI can say done.

    ``knowledge_jobs`` is only the worker queue.  A document is not genuinely
    available to the frontend until its durable activation branches have also
    reached terminal states.  Keeping these counts in the public status receipt
    prevents the false-success window where an import is marked complete while
    cards/search/surrogate projections are still pending or leased.
    """

    if not _knowledge_status_table_exists(db, "document_activation_outbox"):
        return 0, 0
    pending = int(
        db.scalar(
            """
            SELECT COUNT(1)
              FROM document_activation_outbox
             WHERE sandbox_id=? AND client_id=? AND state IN ('pending', 'retry')
            """,
            (sandbox_id, client_id),
        )
        or 0
    )
    running = int(
        db.scalar(
            """
            SELECT COUNT(1)
              FROM document_activation_outbox
             WHERE sandbox_id=? AND client_id=? AND state='leased'
            """,
            (sandbox_id, client_id),
        )
        or 0
    )
    return pending, running
HUMAN_VISIBLE_CATEGORIES = LEGACY_FIXED_CATEGORIES  # kept for backward compat; new clients use dynamic folders
EVIDENCE_CATEGORIES = [category for category in [*LEGACY_FIXED_CATEGORIES, *SYSTEM_FOLDER_CATEGORIES] if category != "战略陪伴"]
DEFAULT_INBOX_LABEL = "收件箱"
WORKSPACE_BACKFILL_EXTENSIONS = {
    ".pdf",
    ".doc",
    ".docx",
    ".md",
    ".txt",
    ".ppt",
    ".pptx",
    ".xlsx",
    ".json",
    ".csv",
    *IMAGE_EXTENSIONS,
}


# V2.3 Step 1 · 从已持久化 WorkspaceContext 解析 team context。
def _resolve_team_context_for_async_worker(
    db: Any,
    workspace_context: WorkspaceContext,
) -> dict[str, str]:
    """按明确 organization_id 解析团队上下文，绝不选择第一/默认组织。

    返:
      {organization_id, owner_user_id, department_id, visibility_scope}
      表不存在 / 空时返 {} (调用方就退化成单机模式, 不接 source_registry)
    """
    org_id = str(workspace_context.organization_id or "").strip()
    if workspace_context.kind == "local":
        try:
            local_row = db.fetchone(
                """
                SELECT local_identity_id
                FROM sandboxes
                WHERE id = ?
                  AND kind = 'local'
                  AND status = 'active'
                  AND COALESCE(organization_id, '') = ''
                """,
                (str(workspace_context.sandbox_id or "").strip(),),
            )
        except Exception:
            local_row = None
        owner_id = str(local_row["local_identity_id"] or "").strip() if local_row else ""
        # 本机草稿在正式本地身份尚未建立时，任务、日历和数据中心都以
        # 当前本机操作者为权威行为人。文件导入必须沿用同一身份，否则会
        # 产生“任务属于庆华、资料却没有负责人”的断裂，随后被共享读取总闸拒绝。
        if local_row and not owner_id:
            try:
                current_operator_id = str(db.get_setting("current_operator_id", "") or "").strip()
                operator_row = (
                    db.fetchone(
                        "SELECT id FROM operators WHERE id = ? AND is_current = 1",
                        (current_operator_id,),
                    )
                    if current_operator_id
                    else None
                )
                owner_id = str(operator_row["id"] or "").strip() if operator_row else ""
            except Exception:
                owner_id = ""
        if owner_id:
            return {
                "organization_id": "",
                "owner_user_id": owner_id,
                "department_id": "",
                "visibility_scope": "project_public",
            }
        return {}
    if not org_id:
        return {}
    fallback = {"organization_id": org_id, "visibility_scope": "project_public"}
    # 组织导入的 owner 必须来自任务创建时冻结的 workspace 身份。旧逻辑直接取
    # “第一个真人 admin”，会把林佳维发起的导入记到顾源源名下：文件列表可见，
    # 但严格资料检索会按 owner/部门权限正确拒绝，形成“看得见、搜不到”的断链。
    #
    # session_user 是持久化任务上下文的一部分，不读取当前活动工作区。只在组织、
    # 账号和成员状态都匹配时采用；显式失配时失败关闭，不能退回另一个管理员。
    session_user = (
        workspace_context.session_user
        if isinstance(workspace_context.session_user, dict)
        else {}
    )
    frozen_user_id = str(
        workspace_context.user_id or session_user.get("id") or ""
    ).strip()
    if session_user:
        session_org_id = str(session_user.get("organizationId") or "").strip()
        account_status = str(session_user.get("accountStatus") or "").strip().lower()
        membership_status = str(
            session_user.get("membershipStatus") or ""
        ).strip().lower()
        session_user_id = str(session_user.get("id") or "").strip()
        if (
            not session_user_id
            or frozen_user_id != session_user_id
            or session_org_id != org_id
            or account_status != "approved"
            or membership_status != "approved"
        ):
            return fallback
        return {
            "organization_id": org_id,
            "owner_user_id": frozen_user_id,
            "department_id": str(
                session_user.get("departmentId") or ""
            ).strip(),
            "visibility_scope": "project_public",
        }
    try:
        # 跳过系统账号 (user_admin / @yiyu-system.com), 取真人 admin
        admin_row = db.fetchone(
            """
            SELECT id, department_id FROM org_members_v
            WHERE primary_role = 'admin'
              AND organization_id = ?
              AND account_status = 'approved'
              AND is_bot = 0
              AND id NOT LIKE 'user_admin%'
              AND (email IS NULL OR email NOT LIKE '%@yiyu-system.com')
            ORDER BY id LIMIT 1
            """,
            (org_id,),
        )
        if admin_row:
            owner_id = str(admin_row["id"] if hasattr(admin_row, "keys") else admin_row[0])
            dept_id = str((admin_row["department_id"] if hasattr(admin_row, "keys") else admin_row[1]) or "")
            return {
                "organization_id": org_id,
                "owner_user_id": owner_id,
                "department_id": dept_id,
                "visibility_scope": "project_public",
            }
        return fallback
    except Exception as exc:
        logger.warning("V2.3 scoped team-context resolution failed: %s", exc)
        return fallback
QUERY_STOPWORDS = {
    "请",
    "一下",
    "一个",
    "一些",
    "结合",
    "现有",
    "资料",
    "当前",
    "这个",
    "那个",
    "我们",
    "你们",
    "他们",
    "以及",
    "需要",
    "进行",
    "问题",
    "情况",
}
INTRO_QUERY_TOKENS = ("介绍", "简介", "核心定位", "概况", "是什么", "项目特点", "怎么做", "业务", "创始人")
MEETING_QUERY_TOKENS = ("最近一次会议", "会议讲了什么", "会议纪要", "会里", "会议")
INTRO_BUCKET_KEYWORDS: dict[str, tuple[str, ...]] = {
    "institution": ("核心定位", "历史价值", "机构", "基金会", "平台", "定位", "介绍", "概况", "关于"),
    "project": ("项目", "计划", "业务", "学院", "赋能", "服务", "行动营", "平台"),
    "strategy": ("战略", "升级", "路线图", "规划", "重点事项", "第二曲线", "转型"),
    "source": ("申请书", "访谈", "调研", "对话", "转写", "word版"),
}
INTRO_OPERATIONAL_MARKERS = (
    "会议纪要",
    "会议",
    "沟通",
    "待办",
    "清单",
    "任务",
    "询价单",
    "报销",
    "联调",
    "q1",
    "q2",
    "q3",
    "q4",
    "工作坊",
    "ppt",
    "转写原文版",
)
DERIVED_TITLE_MARKERS = ("介绍", "简介", "精简版", "预览", "说明", "ppt", "工作台")
DERIVED_TEXT_MARKERS = (
    "完全基于你提供的材料",
    "为了便于你后续直接做 ppt",
    "为了便于你后续直接做ppt",
    "为了便于你后续直接做 ppt 或对外介绍",
    "为了便于你后续直接做ppt或对外介绍",
    "对外介绍",
    "下面给出",
    "可直接拆进",
    "产品策划 + 功能与价值 + 页面级设计",
    "我用“定位—交付—工作模式—业务价值—近期重点”的结构来写",
    "我用“定位-交付-工作模式-业务价值-近期重点”的结构来写",
    "一句话定义",
)
DERIVED_CITATION_PATTERN = re.compile(r"【\d{1,4}:\d{1,4}†|\[\d{1,4}:\d{1,4}†")
NOISE_FILES = {".ds_store", "thumbs.db", "~$"}
CATEGORY_KEYWORDS = {
    "财务与筹款": ("财务", "预算", "筹款", "募资", "捐赠", "赞助", "基金", "现金流", "审计", "年报"),
    "品牌与传播": ("品牌", "传播", "公关", "媒体", "内容", "公众号", "活动", "叙事", "视觉", "案例"),
    "项目与业务": ("项目", "业务", "交付", "方案", "行业", "客户", "服务", "运营", "年会", "图书馆"),
    "组织与战略": ("战略", "组织", "治理", "团队", "董事会", "理事会", "路线图", "规划", "会议纪要", "访谈"),
}
SECTION_BREAK_PATTERN = re.compile(r"\n{2,}")
CHUNK_TARGET_CHARS = 680
CHUNK_OVERLAP_CHARS = 120
INTERNAL_WORKSPACE_MARKERS = {"_v2_meta", "_imports"}
OCR_DEFAULT_MAX_PAGES = 60
OCR_DEFAULT_BATCH_SIZE = 8
SEARCHABLE_PARSE_STATUSES = {"ready", "partial_ready"}
SOURCE_AVAILABILITY_ORIGINAL = "original_available"
SOURCE_AVAILABILITY_MACHINE_ONLY = "machine_readable_only"
SOURCE_AVAILABILITY_INVALID = "invalid_source"
SOURCE_AVAILABILITY_UNKNOWN = "unknown"

PLACEHOLDER_MACHINE_TEXT_MARKERS = (
    "解析重试",
    "解析后暂无可用正文",
    "用途：兼容旧字段",
    "已进入资料缓冲池",
    "资料缓冲池说明",
)


@dataclass
class CitationMatch:
    knowledge_document_id: str
    chunk_id: str | None
    title: str
    excerpt: str
    score: float
    coverage: float
    section_label: str | None
    source_stage: str
    drillthrough_used: bool
    matched_terms: list[str]
    path: str | None
    original_path: str | None = None
    managed_path: str | None = None
    markdown_path: str | None = None
    openable_kind: str | None = None
    document_family_id: str | None = None
    canonical_kind: str | None = None
    origin_type: str | None = None
    origin_id: str | None = None
    is_searchable: bool | None = None
    source_availability: str | None = None
    original_available: bool | None = None
    machine_readable_available: bool | None = None
    open_original_disabled_reason: str | None = None
    display_path: str | None = None
    virtual_optimized_path: str | None = None
    path_optimization_status: str | None = None
    path_optimization_confidence: float | None = None
    purpose: str | None = None
    audience: str | None = None
    project_context: str | None = None
    key_topics: list[str] = field(default_factory=list)
    good_questions: list[str] = field(default_factory=list)
    risk_notes: str | None = None


@dataclass
class RetrievalBundle:
    citations: list[CitationMatch]
    coverage: float
    retrieval_summary: dict[str, Any]
    context_text: str
    matched_terms: list[str]
    failure_reason: str | None = None


@dataclass
class ExtractionMetadata:
    parse_status: str = "failed"
    parse_error: str | None = None
    failure_type: str | None = None
    total_pages: int | None = None
    attempted_pages: int = 0
    succeeded_pages: int = 0
    failed_pages: int = 0
    ocr_page_limit: int | None = None
    ocr_batch_size: int | None = None
    partial: bool = False


@dataclass
class ExtractedDocument:
    text: str
    sections: list[dict[str, str]]
    metadata: ExtractionMetadata
    # Phase 1：xlsx 走 structured parser 时，把 ParsedSheet 列表带回来，
    # 让 ingest_document_knowledge 顺手写到 structured_tables。pptx 不会用
    # 这个字段（slide 数据已经在 sections 里）。
    structured_sheets: list[Any] = field(default_factory=list)


@dataclass
class VisualOcrResult:
    text: str
    sections: list[dict[str, str]]
    attempted_pages: int = 0
    succeeded_pages: int = 0
    failed_pages: int = 0


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def new_id(prefix: str) -> str:
    # Production keeps its historic shape; a verified lab run receives a
    # server-bound namespace so every created business object proves scope.
    from app.services.lab_runtime_authority import authority_id

    return authority_id(prefix, random_length=10)


def classify_parse_failure_type(error_text: str, *, kind: str = "") -> str:
    lowered = str(error_text or "").strip().lower()
    normalized_kind = str(kind or "").strip().lower().lstrip(".")
    if any(token in lowered for token in ("not found", "no such file", "不存在")):
        return "file_missing"
    if any(token in lowered for token in ("permission denied", "权限")):
        return "permission_denied"
    if any(token in lowered for token in ("unsupported", "不支持")):
        return "unsupported_format"
    if normalized_kind == "pdf" and any(token in lowered for token in ("empty", "为空", "无正文", "可用正文", "no text", "未能解析")):
        return "empty_pdf"
    if any(token in lowered for token in ("ocr", "scan", "扫描")):
        return "ocr_required"
    if any(token in lowered for token in ("empty", "为空", "无正文", "可用正文", "no text", "未能解析")):
        return "empty_text"
    if any(token in lowered for token in ("parser", "解析", "exception", "traceback")):
        return "parser_exception"
    return "unknown"


def parse_failure_recoverable(failure_type: str, *, kind: str = "") -> bool:
    normalized = str(failure_type or "").strip()
    normalized_kind = str(kind or "").strip().lower().lstrip(".")
    if normalized in {"empty_pdf", "ocr_required", "empty_text", "parser_exception", "unknown"}:
        return True
    if normalized == "unsupported_format" and normalized_kind in {"pdf", "jpg", "jpeg", "png", "webp", "docx", "txt", "md"}:
        return True
    return False


def _normalized_family_stem(name: str) -> str:
    stem = safe_filename(Path(str(name or "").strip()).stem or str(name or "").strip()).lower()
    stem = re.sub(r"^\d{8}[_-]?\d{0,6}[_-]*", "", stem)
    stem = re.sub(r"^\d{10,14}[_-]*", "", stem)
    stem = re.sub(r"^副本+", "", stem)
    stem = re.sub(r"^(copy|copied)_*", "", stem)
    stem = re.sub(r"^#+\s*", "", stem)
    stem = re.sub(r"^[一二三四五六七八九十0-9]+[、.．_\-\s]+", "", stem)
    stem = re.sub(r"__+[a-z0-9]{4,}$", "", stem)
    stem = re.sub(r"[\(\[]\d+[\)\]]", "", stem)
    stem = re.sub(r"[_\-\s]+", "", stem)
    return stem[:120]


def _effective_family_id_for_row(row: Any) -> str:
    stored = str(row["document_family_id"] or "").strip()
    canonical_kind = _canonical_kind_for_row(row)
    title = str(row["file_name"] or row["document_title"] or "")
    if canonical_kind == "raw_file":
        normalized = _normalized_family_stem(title)
        if normalized:
            return f"raw_file:{normalized}"
    if stored:
        return stored
    return f"doc:{row['document_id']}"


def _query_style(prompt: str) -> str:
    normalized = re.sub(r"\s+", "", str(prompt or "").lower())
    if any(token in normalized for token in (token.lower() for token in MEETING_QUERY_TOKENS)):
        return "meeting"
    if any(token in normalized for token in (token.lower() for token in INTRO_QUERY_TOKENS)):
        return "intro"
    return "general"


def _family_support_text(family: dict[str, Any]) -> str:
    lines: list[str] = []
    for item in family.get("rows", []):
        row = item.get("row") if isinstance(item, dict) else None
        if row is None:
            continue
        lines.extend(
            [
                str(item.get("title") or ""),
                str(item.get("path") or ""),
                str(row["visible_category"] or ""),
                str(row["secondary_category"] or ""),
                str(row["preview_text"] or ""),
            ]
        )
    return "\n".join(lines).lower()


def _intro_bucket_from_support_text(support_text: str) -> str | None:
    for bucket in ("source", "project", "strategy", "institution"):
        keywords = INTRO_BUCKET_KEYWORDS.get(bucket, ())
        if any(keyword.lower() in support_text for keyword in keywords):
            return bucket
    return None


def _intro_bucket_for_family(family: dict[str, Any]) -> str | None:
    if "raw_file" not in family.get("canonicalKinds", set()):
        return None
    support_text = _family_support_text(family)
    return _intro_bucket_from_support_text(support_text)


def _is_intro_primary_family(family: dict[str, Any]) -> bool:
    if "raw_file" not in family.get("canonicalKinds", set()):
        return False
    support_text = _family_support_text(family)
    if not _intro_bucket_from_support_text(support_text):
        return False
    return not any(marker.lower() in support_text for marker in INTRO_OPERATIONAL_MARKERS)


def backfill_client_document_family_metadata(db: Database, client_id: str) -> dict[str, int]:
    rows = db.fetchall(
        """
        SELECT
            d.id AS document_id,
            d.title AS document_title,
            d.source AS document_source,
            d.document_family_id AS doc_family_id,
            d.canonical_kind AS doc_canonical_kind,
            d.origin_type AS doc_origin_type,
            d.origin_id AS doc_origin_id,
            d.is_searchable AS doc_is_searchable,
            vd.id AS v2_document_id,
            vd.file_name,
            vd.content_hash,
            vd.document_family_id AS v2_family_id,
            vd.canonical_kind AS v2_canonical_kind,
            vd.origin_type AS v2_origin_type,
            vd.origin_id AS v2_origin_id,
            vd.is_searchable AS v2_is_searchable
        FROM v2_documents vd
        JOIN documents d ON d.id = vd.document_id
        WHERE vd.client_id = ?
          AND COALESCE(vd.canonical_kind, 'raw_file') = 'raw_file'
        """,
        (client_id,),
    )
    updated_documents = 0
    updated_v2_documents = 0
    for row in rows:
        document_source = str(row["document_source"] or "").strip()
        resolved_origin_type = (
            document_source
            if document_source in INDEPENDENT_GENERATED_DOCUMENT_SOURCES
            else "file_import"
        )
        resolved_family_id = derive_document_family_id(
            title=str(row["file_name"] or row["document_title"] or ""),
            content_hash=str(row["content_hash"] or ""),
            origin_type=resolved_origin_type,
            origin_id=str(row["document_id"] or ""),
        )
        if (
            str(row["doc_family_id"] or "") != resolved_family_id
            or str(row["doc_canonical_kind"] or "") != "raw_file"
            or str(row["doc_origin_type"] or "") != resolved_origin_type
            or str(row["doc_origin_id"] or "") != str(row["document_id"] or "")
        ):
            db.execute(
                """
                UPDATE documents
                SET document_family_id = ?, canonical_kind = 'raw_file', origin_type = ?, origin_id = ?
                WHERE id = ?
                """,
                (
                    resolved_family_id,
                    resolved_origin_type,
                    str(row["document_id"] or ""),
                    str(row["document_id"] or ""),
                ),
            )
            updated_documents += 1
        if (
            str(row["v2_family_id"] or "") != resolved_family_id
            or str(row["v2_canonical_kind"] or "") != "raw_file"
            or str(row["v2_origin_type"] or "") != resolved_origin_type
            or str(row["v2_origin_id"] or "") != str(row["document_id"] or "")
        ):
            db.execute(
                """
                UPDATE v2_documents
                SET document_family_id = ?, canonical_kind = 'raw_file', origin_type = ?, origin_id = ?
                WHERE id = ?
                """,
                (
                    resolved_family_id,
                    resolved_origin_type,
                    str(row["document_id"] or ""),
                    str(row["v2_document_id"] or ""),
                ),
            )
            updated_v2_documents += 1

    db.execute(
        """
        UPDATE document_chunks
        SET
            document_family_id = COALESCE(
                (
                    SELECT d.document_family_id
                    FROM knowledge_documents kd
                    JOIN documents d ON d.id = kd.document_id
                    WHERE kd.id = document_chunks.knowledge_document_id
                    LIMIT 1
                ),
                document_family_id
            ),
            canonical_kind = COALESCE(
                (
                    SELECT d.canonical_kind
                    FROM knowledge_documents kd
                    JOIN documents d ON d.id = kd.document_id
                    WHERE kd.id = document_chunks.knowledge_document_id
                    LIMIT 1
                ),
                canonical_kind,
                'raw_file'
            ),
            origin_type = COALESCE(
                (
                    SELECT d.origin_type
                    FROM knowledge_documents kd
                    JOIN documents d ON d.id = kd.document_id
                    WHERE kd.id = document_chunks.knowledge_document_id
                    LIMIT 1
                ),
                origin_type,
                'file_import'
            ),
            origin_id = COALESCE(
                (
                    SELECT d.origin_id
                    FROM knowledge_documents kd
                    JOIN documents d ON d.id = kd.document_id
                    WHERE kd.id = document_chunks.knowledge_document_id
                    LIMIT 1
                ),
                origin_id
            )
        WHERE knowledge_document_id IN (
            SELECT id FROM knowledge_documents WHERE client_id = ?
        )
        """,
        (client_id,),
    )
    return {
        "updatedDocuments": updated_documents,
        "updatedV2Documents": updated_v2_documents,
    }


def derive_document_family_id(
    *,
    title: str,
    content_hash: str,
    origin_type: str = "file_import",
    origin_id: str = "",
) -> str:
    origin_type_clean = str(origin_type or "file_import").strip() or "file_import"
    origin_id_clean = str(origin_id or "").strip()
    if origin_type_clean != "file_import" and origin_id_clean:
        return f"{origin_type_clean}:{origin_id_clean}"
    stem = _normalized_family_stem(title)
    if stem:
        return f"{origin_type_clean}:{stem}"
    return f"{origin_type_clean}:{str(content_hash or 'unknown')[:24]}"


def _clean_ingested_text(text: str) -> str:
    normalized = normalize_text(text)
    if not normalized:
        return ""
    lines: list[str] = []
    for raw_line in normalized.splitlines():
        line = raw_line.strip()
        compact = re.sub(r"\s+", "", line).lower()
        if not compact:
            lines.append("")
            continue
        if any(marker in compact for marker in ("说明.txt", "整理说明", "重复件已移至废纸篓")):
            continue
        if "wps演示" in compact or "已用的字体" in compact or "字体列表" in compact or "模板页" in compact:
            continue
        if re.fullmatch(r"[\d\W_]+", compact):
            continue
        if len(compact) <= 2:
            continue
        lines.append(line)
    return normalize_text("\n".join(lines))


def _is_ingestion_noise_document(title: str, text: str) -> bool:
    normalized = f"{safe_filename(title).lower()}\n{str(text or '').lower()}"
    if any(marker in normalized for marker in ("说明.txt", "整理说明", "重复件已移至废纸篓")):
        return True
    if "wps 演示" in normalized and "已用的字体" in normalized:
        return True
    return False


def _system_document_path(data_dir: Path, client_id: str, canonical_kind: str, origin_id: str, title: str) -> Path:
    root = client_workspace_root(data_dir, client_id) / "_v2_meta" / "system_docs" / canonical_kind
    root.mkdir(parents=True, exist_ok=True)
    stem = safe_filename(Path(title).stem or origin_id or canonical_kind)
    return root / f"{origin_id or stem}_{stem}.md"


def _immutable_system_document_path(
    data_dir: Path,
    client_id: str,
    canonical_kind: str,
    origin_id: str,
    content_hash: str,
) -> Path:
    """Return the immutable content-version path for a canonical document."""

    root = (
        client_workspace_root(data_dir, client_id)
        / "_v2_meta"
        / "system_docs"
        / canonical_kind
        / safe_filename(origin_id or canonical_kind)
    )
    return root / f"{content_hash}.md"


def serialize_retrieval_bundle(bundle: RetrievalBundle) -> dict[str, Any]:
    return {
        "citations": [
            {
                "knowledge_document_id": item.knowledge_document_id,
                "chunk_id": item.chunk_id,
                "title": item.title,
                "excerpt": item.excerpt,
                "score": item.score,
                "coverage": item.coverage,
                "section_label": item.section_label,
                "source_stage": item.source_stage,
                "drillthrough_used": item.drillthrough_used,
                "matched_terms": item.matched_terms,
                "path": item.path,
                "original_path": item.original_path,
                "managed_path": item.managed_path,
                "markdown_path": item.markdown_path,
                "openable_kind": item.openable_kind,
                "source_availability": item.source_availability,
                "original_available": item.original_available,
                "machine_readable_available": item.machine_readable_available,
                "open_original_disabled_reason": item.open_original_disabled_reason,
                "display_path": item.display_path,
                "virtual_optimized_path": item.virtual_optimized_path,
                "path_optimization_status": item.path_optimization_status,
                "path_optimization_confidence": item.path_optimization_confidence,
                "purpose": item.purpose,
                "audience": item.audience,
                "project_context": item.project_context,
                "key_topics": item.key_topics,
                "good_questions": item.good_questions,
                "risk_notes": item.risk_notes,
            }
            for item in bundle.citations
        ],
        "coverage": bundle.coverage,
        "retrieval_summary": bundle.retrieval_summary,
        "context_text": bundle.context_text,
        "matched_terms": bundle.matched_terms,
        "failure_reason": bundle.failure_reason,
    }


def deserialize_retrieval_bundle(payload: dict[str, Any]) -> RetrievalBundle:
    citations = []
    for item in payload.get("citations", []):
        if not isinstance(item, dict):
            continue
        citations.append(
            CitationMatch(
                knowledge_document_id=str(item.get("knowledge_document_id") or ""),
                chunk_id=str(item["chunk_id"]) if item.get("chunk_id") else None,
                title=str(item.get("title") or ""),
                excerpt=str(item.get("excerpt") or ""),
                score=float(item.get("score") or 0.0),
                coverage=float(item.get("coverage") or 0.0),
                section_label=str(item["section_label"]) if item.get("section_label") else None,
                source_stage=str(item.get("source_stage") or "raw_chunk"),
                drillthrough_used=bool(item.get("drillthrough_used", False)),
                matched_terms=[str(term) for term in item.get("matched_terms", []) if str(term).strip()],
                path=str(item["path"]) if item.get("path") else None,
                original_path=str(item["original_path"]) if item.get("original_path") else None,
                managed_path=str(item["managed_path"]) if item.get("managed_path") else None,
                markdown_path=str(item["markdown_path"]) if item.get("markdown_path") else None,
                openable_kind=str(item["openable_kind"]) if item.get("openable_kind") else None,
                source_availability=str(item["source_availability"]) if item.get("source_availability") else None,
                original_available=bool(item.get("original_available")) if item.get("original_available") is not None else None,
                machine_readable_available=bool(item.get("machine_readable_available")) if item.get("machine_readable_available") is not None else None,
                open_original_disabled_reason=str(item["open_original_disabled_reason"]) if item.get("open_original_disabled_reason") else None,
                display_path=str(item["display_path"]) if item.get("display_path") else None,
                virtual_optimized_path=str(item["virtual_optimized_path"]) if item.get("virtual_optimized_path") else None,
                path_optimization_status=str(item["path_optimization_status"]) if item.get("path_optimization_status") else None,
                path_optimization_confidence=float(item.get("path_optimization_confidence")) if item.get("path_optimization_confidence") is not None else None,
                purpose=str(item["purpose"]) if item.get("purpose") else None,
                audience=str(item["audience"]) if item.get("audience") else None,
                project_context=str(item["project_context"]) if item.get("project_context") else None,
                key_topics=[str(term) for term in item.get("key_topics", []) if str(term).strip()],
                good_questions=[str(term) for term in item.get("good_questions", []) if str(term).strip()],
                risk_notes=str(item["risk_notes"]) if item.get("risk_notes") else None,
            )
        )
    retrieval_summary = payload.get("retrieval_summary", {})
    return RetrievalBundle(
        citations=citations,
        coverage=float(payload.get("coverage") or 0.0),
        retrieval_summary=retrieval_summary if isinstance(retrieval_summary, dict) else {},
        context_text=str(payload.get("context_text") or ""),
        matched_terms=[str(term) for term in payload.get("matched_terms", []) if str(term).strip()],
        failure_reason=str(payload["failure_reason"]) if payload.get("failure_reason") else None,
    )


def safe_filename(name: str) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|]+", "_", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:180] or "untitled"


def ensure_client_folder_rows(db: Database, data_dir: Path, client_id: str) -> None:
    timestamp = now_iso()
    workspace_root = data_dir / "client_workspace" / client_id
    workspace_root.mkdir(parents=True, exist_ok=True)
    for index, label in enumerate(SYSTEM_FOLDER_CATEGORIES):
        path = workspace_root / label
        path.mkdir(parents=True, exist_ok=True)
        existing = db.fetchone(
            "SELECT id FROM client_folders WHERE client_id = ? AND label = ?",
            (client_id, label),
        )
        if existing:
            db.execute(
                """
                UPDATE client_folders
                SET path = ?, last_scanned_at = ?, folder_kind = 'system', source_type = 'system',
                    is_system = 1, is_hidden = 0, sort_order = ?
                WHERE id = ?
                """,
                (str(path), timestamp, index * 10, str(existing["id"])),
            )
        else:
            db.execute(
                """
                INSERT INTO client_folders(
                    id, client_id, label, path, file_count, last_scanned_at,
                    folder_kind, source_type, is_system, is_hidden, sort_order, created_by_rule,
                    created_at
                )
                VALUES(?, ?, ?, ?, 0, ?, 'system', 'system', 1, 0, ?, 'system_default', ?)
                """,
                (new_id("fld"), client_id, label, str(path), timestamp, index * 10, timestamp),
            )


def client_workspace_root(data_dir: Path, client_id: str) -> Path:
    root = data_dir / "client_workspace" / client_id
    root.mkdir(parents=True, exist_ok=True)
    return root


def normalize_text(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"\u00a0", " ", normalized)
    normalized = re.sub(r"[ \t]+", " ", normalized)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


def tokenize(text: str) -> list[str]:
    normalized = re.sub(r"[^\w\u4e00-\u9fff]+", " ", text.lower())
    tokens: list[str] = []
    seen: set[str] = set()
    for word in re.findall(r"[a-z0-9]{2,}", normalized):
        if word not in seen:
            seen.add(word)
            tokens.append(word)
    for block in re.findall(r"[\u4e00-\u9fff]{2,}", normalized):
        compact = "".join(char for char in block if char not in "的是了和在对与及并把将中上为等于")
        if len(compact) < 2:
            continue
        candidates = {compact}
        if len(compact) >= 2:
            candidates.update(compact[index : index + 2] for index in range(len(compact) - 1))
        if len(compact) >= 4:
            candidates.update(compact[index : index + 4] for index in range(len(compact) - 3))
        for candidate in candidates:
            if len(candidate) < 2 or candidate in QUERY_STOPWORDS or candidate in seen:
                continue
            seen.add(candidate)
            tokens.append(candidate)
    return tokens[:48]


def is_strategy_analysis_query(text: str) -> bool:
    lowered = text.lower()
    return any(
        token in lowered
        for token in ("战略", "主线", "关键取舍", "风险", "判断", "诊断", "路径", "张力", "重点", "取舍")
    )


def build_excerpt(text: str, fallback_title: str) -> str:
    cleaned = normalize_text(text)
    if not cleaned:
        return f"{fallback_title} 解析后暂无可用正文，请检查原文件是否为扫描件或图片。"
    return cleaned[:220]


def stage_import_copy(data_dir: Path, client_id: str, import_id: str, source_path: Path) -> Path:
    intake_root = client_workspace_root(data_dir, client_id) / "_imports" / import_id
    intake_root.mkdir(parents=True, exist_ok=True)
    safe_name = safe_filename(source_path.name)
    target = intake_root / safe_name
    if source_path.resolve() == target.resolve():
        return target
    if target.exists():
        stem = safe_filename(source_path.stem)
        suffix = source_path.suffix.lower()
        target = intake_root / f"{stem}__{uuid4().hex[:6]}{suffix}"
    shutil.copy2(source_path, target)
    return target


def detect_category(title: str, text: str, *, custom_labels: list[str] | None = None) -> tuple[str, str, float]:
    haystack = f"{title}\n{text[:2200]}".lower()
    scores: dict[str, int] = {}
    for category, keywords in CATEGORY_KEYWORDS.items():
        scores[category] = sum(2 if keyword.lower() in title.lower() else 1 for keyword in keywords if keyword.lower() in haystack)
    # Also score against user-created custom folder labels (simple keyword match)
    if custom_labels:
        for label in custom_labels:
            if label in CATEGORY_KEYWORDS or label == DEFAULT_INBOX_LABEL:
                continue
            label_lower = label.lower()
            # Check if the label text appears in the document
            score = 0
            for word in label_lower.replace("与", " ").replace("和", " ").replace("/", " ").split():
                if len(word) >= 2 and word in haystack:
                    score += 2 if word in title.lower() else 1
            if score > 0:
                scores[label] = score
    best_category = max(scores, key=scores.get) if scores else DEFAULT_INBOX_LABEL
    best_score = scores.get(best_category, 0)
    if best_score <= 0:
        return DEFAULT_INBOX_LABEL, "待分类", 0.35
    secondary = "核心资料" if best_score >= 4 else "一般资料"
    confidence = min(0.95, 0.5 + best_score * 0.08)
    return best_category, secondary, confidence


def detect_material_profile(title: str, text: str, primary_category: str, secondary_category: str, confidence: float) -> tuple[str, str, str, float]:
    title_text = safe_filename(Path(title).stem).lower()
    body = normalize_text(text).lower()
    head = body[:4800]
    derived_score = 0

    if any(marker in title_text for marker in DERIVED_TITLE_MARKERS):
        derived_score += 1
    if re.search(r"第\s*[0-9一二三四五六七八九十]+\s*稿", title_text):
        derived_score += 3
    if "精简版" in title_text or "预览" in title_text:
        derived_score += 4
    if "介绍" in title_text or "简介" in title_text:
        derived_score += 2
    if "说明" in title_text and primary_category != "财务与筹款":
        derived_score += 1
    if any(marker in head for marker in DERIVED_TEXT_MARKERS):
        derived_score += 3
    if "为了便于你后续直接做" in head and ("ppt" in head or "对外介绍" in head):
        derived_score += 3
    if ("下面给出" in head or "一句话定义" in head) and ("产品策划" in head or "页面级设计" in head or "功能与价值" in head):
        derived_score += 3
    if "完全基于你提供的材料" in head:
        derived_score += 4
    if DERIVED_CITATION_PATTERN.search(head):
        derived_score += 2

    if derived_score >= 4:
        return "background", "战略陪伴", "派生整理稿", max(confidence, 0.86)
    return "evidence", primary_category, secondary_category, confidence


def _archive_xml_text(path: Path) -> str:
    texts: list[str] = []
    with zipfile.ZipFile(path) as archive:
        for name in sorted(archive.namelist()):
            if not name.endswith(".xml"):
                continue
            try:
                root = ET.fromstring(archive.read(name))
            except ET.ParseError:
                continue
            for element in root.iter():
                value = (element.text or "").strip()
                if value:
                    texts.append(value)
    return normalize_text("\n".join(texts))


def _read_plain_text(path: Path) -> str:
    try:
        return normalize_text(path.read_text("utf-8"))
    except UnicodeDecodeError:
        return normalize_text(path.read_text("utf-8", errors="ignore"))


def _read_docx_text(path: Path) -> tuple[str, list[dict[str, str]]]:
    document = WordDocument(path)
    sections: list[dict[str, str]] = []
    current_title = "正文"
    buffer: list[str] = []

    def flush() -> None:
        nonlocal buffer
        content = normalize_text("\n".join(buffer))
        if content:
            sections.append({"title": current_title, "text": content})
        buffer = []

    def _md_cell(value: str) -> str:
        # 单元格内换行折叠成空格 + 转义竖线，避免破坏 GFM 表格结构
        cleaned = (value or "").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
        cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
        return cleaned.replace("|", "\\|")

    def _table_to_gfm(table) -> str:
        # docx 表格 → 合法 GFM markdown 表格：每行带首尾竖线 + 表头后插 |---| 分隔行 +
        # 保留空单元格补齐列数（否则列错位），这样编辑器(MDXEditor tablePlugin)能渲染、
        # 保存(render_polished_markdown_to_docx)能重建真 docx 表格，往返不丢。
        table_rows = list(table.rows)
        if not table_rows:
            return ""
        n_cols = max((len(row.cells) for row in table_rows), default=0)
        if n_cols == 0:
            return ""
        lines: list[str] = []
        for index, row in enumerate(table_rows):
            cells = [_md_cell(cell.text) for cell in row.cells]
            if len(cells) < n_cols:
                cells = cells + [""] * (n_cols - len(cells))
            lines.append("| " + " | ".join(cells[:n_cols]) + " |")
            if index == 0:
                lines.append("| " + " | ".join(["---"] * n_cols) + " |")
        return "\n".join(lines)

    # 按文档真实顺序遍历正文：段落与表格交错（表格不再被堆到文末），表格转成合法 GFM。
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table as _DocxTable
    from docx.text.paragraph import Paragraph as _DocxParagraph

    for child in document.element.body.iterchildren():
        if isinstance(child, CT_P):
            paragraph = _DocxParagraph(child, document)
            text = normalize_text(paragraph.text)
            if not text:
                continue
            style_name = paragraph.style.name.lower() if paragraph.style and paragraph.style.name else ""
            if "heading" in style_name:
                flush()
                current_title = text
            else:
                buffer.append(text)
        elif isinstance(child, CT_Tbl):
            gfm = _table_to_gfm(_DocxTable(child, document))
            if gfm:
                buffer.append("\n" + gfm + "\n")
    flush()
    if not sections:
        text = normalize_text("\n".join(paragraph.text for paragraph in document.paragraphs))
        if text:
            sections = [{"title": "正文", "text": text}]
    combined = normalize_text("\n\n".join(f"{item['title']}\n{item['text']}" for item in sections))
    return combined, sections


def _read_pdf_text(path: Path) -> tuple[str, list[dict[str, str]]]:
    if not HAS_PYPDF or PdfReader is None:
        return _read_pdf_text_with_pymupdf(path)
    try:
        reader = PdfReader(str(path))
    except Exception:
        return _read_pdf_text_with_pymupdf(path)
    sections: list[dict[str, str]] = []
    pages: list[str] = []
    for index, page in enumerate(reader.pages, start=1):
        try:
            raw = page.extract_text() or ""
        except Exception:
            raw = ""
        text = normalize_text(raw)
        if not text:
            continue
        title = f"第 {index} 页"
        sections.append({"title": title, "text": text})
        pages.append(f"{title}\n{text}")
    combined = normalize_text("\n\n".join(pages))
    if len(combined) >= 120:
        return combined, sections
    pymupdf_text, pymupdf_sections = _read_pdf_text_with_pymupdf(path)
    if len(pymupdf_text) > len(combined):
        return pymupdf_text, pymupdf_sections
    return combined, sections


def _read_pdf_text_with_pymupdf(path: Path) -> tuple[str, list[dict[str, str]]]:
    if not HAS_PYMUPDF or fitz is None:
        return "", []
    sections: list[dict[str, str]] = []
    pages: list[str] = []
    try:
        document = fitz.open(str(path))
    except Exception:
        return "", []
    for index, page in enumerate(document, start=1):
        try:
            raw = page.get_text("text") or ""
        except Exception:
            raw = ""
        text = normalize_text(raw)
        if not text:
            continue
        title = f"第 {index} 页"
        sections.append({"title": title, "text": text})
        pages.append(f"{title}\n{text}")
    return normalize_text("\n\n".join(pages)), sections


def _pdf_page_count(path: Path) -> int | None:
    if not HAS_PYMUPDF or fitz is None:
        return None
    try:
        document = fitz.open(str(path))
        return int(len(document))
    except Exception:
        return None


def inspect_pdf_page_count(path: Path) -> int | None:
    return _pdf_page_count(path)


def extract_pdf_page_text(
    path: Path,
    *,
    page_number: int,
    title: str,
    ai_service: Any | None,
    stop_event: Any | None = None,
) -> tuple[str, str]:
    """Extract exactly one PDF page for the durable page-checkpoint worker.

    Native text is preferred.  Image-only pages are rendered and sent through
    the existing visual OCR adapter.  Returning an error instead of raising
    lets the worker persist a deterministic failed-page artifact and continue
    to the next safe boundary.
    """
    if stop_event is not None and stop_event.is_set():
        return "", "PDF page OCR cancelled before extraction"
    page_index = max(1, int(page_number)) - 1
    if HAS_PYMUPDF and fitz is not None:
        try:
            document = fitz.open(str(path))
            try:
                raw = document[page_index].get_text("text") or ""
            finally:
                document.close()
            native_text = _clean_ingested_text(str(raw))
            if stop_event is not None and stop_event.is_set():
                return "", "PDF page OCR cancelled after native extraction"
            if native_text:
                return native_text, ""
        except Exception as exc:
            native_error = f"native text extraction failed: {type(exc).__name__}"
        else:
            native_error = "native text layer empty"
    else:
        native_error = "PyMuPDF unavailable"

    images = _render_pdf_pages_for_ai_ocr(
        path,
        start_page=page_number,
        max_pages=1,
        stop_event=stop_event,
    )
    result = _read_visual_markdown_with_ai_ocr_result(
        images,
        title=title,
        ai_service=ai_service,
        section_prefix="第",
        source_kind="PDF 单页断点 OCR",
        min_chars=1,
        stop_event=stop_event,
    )
    if result.sections:
        return str(result.sections[0].get("text") or ""), ""
    return "", f"{native_error}; visual OCR returned no text"


# 视觉 API 单图大小上限（base64 编码后 ≈ 原图 * 1.37）。
# 豆包视觉 API 推荐 ≤ 4MB 原图，留 buffer 设 3.5MB
_OCR_MAX_PAGE_BYTES = 3_500_000


def _compress_page_image(raw_png: bytes) -> tuple[bytes, str]:
    """大图压缩：PNG 超 _OCR_MAX_PAGE_BYTES 时转 JPEG（q=85），仍超则按比例缩放。

    返回 (压缩后 bytes, mime_type)。如压缩失败或 PIL 不可用，原样返回。
    """
    if len(raw_png) <= _OCR_MAX_PAGE_BYTES:
        return raw_png, "image/png"
    if not HAS_PILLOW or Image is None:
        return raw_png, "image/png"
    try:
        img = Image.open(BytesIO(raw_png))
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGB")
        # 第一次尝试: JPEG q=85
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=85, optimize=True)
        data = buf.getvalue()
        if len(data) <= _OCR_MAX_PAGE_BYTES:
            return data, "image/jpeg"
        # 仍超：按 sqrt 比例缩放
        scale = (_OCR_MAX_PAGE_BYTES / len(data)) ** 0.5
        new_w = max(800, int(img.width * scale))
        new_h = max(800, int(img.height * scale))
        img2 = img.resize((new_w, new_h), Image.LANCZOS)
        buf2 = BytesIO()
        img2.save(buf2, format="JPEG", quality=85, optimize=True)
        data2 = buf2.getvalue()
        if len(data2) <= _OCR_MAX_PAGE_BYTES:
            return data2, "image/jpeg"
        # 再缩一次（极端大图）
        img3 = img2.resize((max(600, int(new_w * 0.75)), max(600, int(new_h * 0.75))), Image.LANCZOS)
        buf3 = BytesIO()
        img3.save(buf3, format="JPEG", quality=80, optimize=True)
        return buf3.getvalue(), "image/jpeg"
    except Exception:
        return raw_png, "image/png"


def _render_pdf_pages_for_ai_ocr(
    path: Path,
    *,
    start_page: int = 1,
    max_pages: int = OCR_DEFAULT_BATCH_SIZE,
    zoom: float = 1.6,
    stop_event: Any | None = None,
) -> list[dict[str, object]]:
    if stop_event is not None and stop_event.is_set():
        return []
    if not HAS_PYMUPDF or fitz is None:
        return []
    try:
        document = fitz.open(str(path))
    except Exception:
        return []
    rendered: list[dict[str, object]] = []
    matrix = fitz.Matrix(zoom, zoom)
    start_index = max(0, int(start_page or 1) - 1)
    end_index = min(len(document), start_index + max(0, int(max_pages or 0)))
    for page_index in range(start_index, end_index):
        if stop_event is not None and stop_event.is_set():
            break
        try:
            page = document[page_index]
            pixmap = page.get_pixmap(matrix=matrix, alpha=False)
            image_bytes = pixmap.tobytes("png")
        except Exception:
            continue
        if not image_bytes:
            continue
        # 高分辨率扫描件单页可能 >4MB，超视觉 API 上限：压缩后再上传
        compressed_bytes, mime_type = _compress_page_image(image_bytes)
        rendered.append(
            {
                "pageNumber": page_index + 1,
                "mimeType": mime_type,
                "imageBase64": base64.b64encode(compressed_bytes).decode("ascii"),
            }
        )
    return rendered


def _call_visual_markdown_ocr(
    ai_service: Any,
    *,
    title: str,
    image_base64: str,
    mime_type: str,
    page_number: int | None = None,
    source_kind: str = "视觉资料",
    mode: str = "strict",
    stop_event: Any | None = None,
) -> str:
    if stop_event is not None and stop_event.is_set():
        return ""
    if hasattr(ai_service, "generate_visual_markdown"):
        # 兼容旧版本（不支持 stop_event / mode 参数）。
        try:
            return str(
                ai_service.generate_visual_markdown(
                    title=title,
                    page_number=page_number,
                    image_base64=image_base64,
                    mime_type=mime_type,
                    source_kind=source_kind,
                    mode=mode,
                    stop_event=stop_event,
                )
                or ""
            )
        except TypeError:
            try:
                return str(
                    ai_service.generate_visual_markdown(
                        title=title,
                        page_number=page_number,
                        image_base64=image_base64,
                        mime_type=mime_type,
                        source_kind=source_kind,
                        mode=mode,
                    )
                    or ""
                )
            except TypeError:
                return str(
                    ai_service.generate_visual_markdown(
                        title=title,
                        page_number=page_number,
                        image_base64=image_base64,
                        mime_type=mime_type,
                        source_kind=source_kind,
                    )
                    or ""
                )
    if hasattr(ai_service, "generate_pdf_page_markdown"):
        try:
            return str(
                ai_service.generate_pdf_page_markdown(
                    title=title,
                    page_number=page_number or 1,
                    image_base64=image_base64,
                    mime_type=mime_type,
                    stop_event=stop_event,
                )
                or ""
            )
        except TypeError:
            return str(
                ai_service.generate_pdf_page_markdown(
                    title=title,
                    page_number=page_number or 1,
                    image_base64=image_base64,
                    mime_type=mime_type,
                )
                or ""
            )
    return ""


def _read_visual_markdown_with_ai_ocr_result(
    image_items: list[dict[str, object]],
    *,
    title: str,
    ai_service: Any | None,
    section_prefix: str,
    source_kind: str,
    min_chars: int = 24,
    ocr_mode: str = "strict",
    stop_event: Any | None = None,
) -> VisualOcrResult:
    if stop_event is not None and stop_event.is_set():
        return VisualOcrResult(text="", sections=[])
    if ai_service is None or not (
        hasattr(ai_service, "generate_visual_markdown") or hasattr(ai_service, "generate_pdf_page_markdown")
    ):
        return VisualOcrResult(text="", sections=[])
    if not image_items:
        return VisualOcrResult(text="", sections=[])
    sections: list[dict[str, str]] = []
    visual_texts: list[str] = []
    attempted_pages = len(image_items)
    for index, item in enumerate(image_items, start=1):
        if stop_event is not None and stop_event.is_set():
            break
        page_number = int(item.get("pageNumber") or index)
        try:
            markdown = _call_visual_markdown_ocr(
                ai_service,
                title=title,
                page_number=page_number,
                image_base64=str(item.get("imageBase64") or ""),
                mime_type=str(item.get("mimeType") or "image/png"),
                source_kind=source_kind,
                mode=ocr_mode,
                stop_event=stop_event,
            )
        except Exception:
            markdown = ""
        cleaned = _clean_ingested_text(str(markdown or ""))
        if not cleaned:
            continue
        section_title = f"第 {page_number} 页" if section_prefix == "第" else f"{section_prefix} {page_number}".strip()
        sections.append({"title": section_title, "text": cleaned})
        visual_texts.append(f"## {section_title}\n\n{cleaned}")
    combined = normalize_text("\n\n".join(visual_texts))
    if len(combined) < min_chars:
        return VisualOcrResult(text="", sections=[], attempted_pages=attempted_pages, failed_pages=attempted_pages)
    succeeded_pages = len(sections)
    return VisualOcrResult(
        text=combined,
        sections=sections,
        attempted_pages=attempted_pages,
        succeeded_pages=succeeded_pages,
        failed_pages=max(0, attempted_pages - succeeded_pages),
    )


def _read_visual_markdown_with_ai_ocr(
    image_items: list[dict[str, object]],
    *,
    title: str,
    ai_service: Any | None,
    section_prefix: str,
    source_kind: str,
    min_chars: int = 24,
) -> tuple[str, list[dict[str, str]]]:
    result = _read_visual_markdown_with_ai_ocr_result(
        image_items,
        title=title,
        ai_service=ai_service,
        section_prefix=section_prefix,
        source_kind=source_kind,
        min_chars=min_chars,
    )
    return result.text, result.sections


# R13.P2/P3 定向补救：对质量评估器标记 needs_retry 的页单独重 OCR
# 每轮配置：(zoom, ocr_mode)
# 轮 1: 2.0 strict（常规高 DPI 重试）
# 轮 2: 2.4 exhaustive（穷尽印章/手写）
# 轮 3: 3.0 exhaustive（极限高 DPI，最后挽救）
_OCR_RETRY_ROUNDS = [
    (2.0, "strict"),
    (2.4, "exhaustive"),
    (3.0, "exhaustive"),
]


def _retry_low_quality_pages(
    path: Path,
    sections: list[dict[str, str]],
    *,
    title: str,
    ai_service: Any | None,
    document_kind: str = "employee_contract",
    max_rounds: int = 3,
    progress_callback: Callable[[dict[str, object]], None] | None = None,
) -> tuple[list[dict[str, str]], dict[str, object]]:
    """对质量评估器标记 needs_retry 的页单独重渲染重 OCR，原地替换 sections。

    返回 (更新后的 sections, 重试统计 dict)。最多跑 max_rounds 轮，每轮 zoom 递增。
    """
    from app.services.ocr_quality import assess_document_quality

    total_pages = _pdf_page_count(path) or 0
    retry_stats: dict[str, object] = {
        "rounds": 0,
        "pages_retried": [],
        "final_score": 0.0,
        "remaining_suspicious": [],
    }

    if not ai_service or total_pages == 0:
        return sections, retry_stats

    def _build_combined(secs: list[dict[str, str]]) -> str:
        return normalize_text(
            "\n\n".join(f"## {s['title']}\n\n{s['text']}" for s in secs if s.get("text"))
        )

    def _page_num_of(s: dict[str, str]) -> int:
        m = re.match(r"第\s*(\d+)\s*页", str(s.get("title") or ""))
        return int(m.group(1)) if m else 999

    pages_retried_total: set[int] = set()

    for round_idx in range(max_rounds):
        combined = _build_combined(sections)
        report = assess_document_quality(
            document_id="_inflight",
            markdown_content=combined,
            total_pdf_pages=total_pages,
            document_kind=document_kind,
        )
        retry_targets = [p.page_number for p in report.pages if p.needs_retry]

        # 「PDF 有但 markdown 完全没解析到」的页 — 必须先合并再判断
        parsed_nums = {_page_num_of(s) for s in sections}
        for n in range(1, total_pages + 1):
            if n not in parsed_nums and n not in retry_targets:
                retry_targets.append(n)
        retry_targets = sorted(set(retry_targets))

        if not retry_targets:
            retry_stats["final_score"] = float(report.document_score)
            break

        # R13.P2/P3: 按轮次选 zoom 和 ocr_mode
        if round_idx < len(_OCR_RETRY_ROUNDS):
            higher_zoom, ocr_mode = _OCR_RETRY_ROUNDS[round_idx]
        else:
            higher_zoom, ocr_mode = _OCR_RETRY_ROUNDS[-1]

        for page_num in retry_targets:
            try:
                page_images = _render_pdf_pages_for_ai_ocr(
                    path, start_page=page_num, max_pages=1, zoom=higher_zoom
                )
            except Exception as exc:
                logger.warning("[ocr-retry] render page %d failed: %s", page_num, exc)
                continue
            if not page_images:
                logger.warning("[ocr-retry] render page %d returned no images", page_num)
                continue
            try:
                result = _read_visual_markdown_with_ai_ocr_result(
                    page_images,
                    title=title,
                    ai_service=ai_service,
                    section_prefix="第",
                    source_kind=f"PDF 页面 · 第{round_idx+1}轮 zoom={higher_zoom} mode={ocr_mode}",
                    min_chars=24,
                    ocr_mode=ocr_mode,
                )
            except Exception as exc:
                logger.warning("[ocr-retry] llm page %d failed: %s", page_num, exc)
                continue
            pages_retried_total.add(page_num)
            text_len = len(result.text) if result.text else 0
            logger.warning(
                "[ocr-retry] round=%d page=%d zoom=%.1f mode=%s text_len=%d sections=%d",
                round_idx + 1, page_num, higher_zoom, ocr_mode, text_len, len(result.sections),
            )
            if not result.sections:
                continue
            new_section = result.sections[0]
            # 替换或插入
            replaced = False
            for i, s in enumerate(sections):
                if _page_num_of(s) == page_num:
                    sections[i] = new_section
                    replaced = True
                    break
            if not replaced:
                sections.append(new_section)
            if progress_callback is not None:
                try:
                    progress_callback({
                        "stage": "quality_retry",
                        "round": round_idx + 1,
                        "page": page_num,
                        "zoom": higher_zoom,
                    })
                except Exception:
                    pass

        # 排序保持页号
        sections.sort(key=_page_num_of)
        retry_stats["rounds"] = round_idx + 1

    # 最终评估
    final_combined = _build_combined(sections)
    final_report = assess_document_quality(
        document_id="_final",
        markdown_content=final_combined,
        total_pdf_pages=total_pages,
        document_kind=document_kind,
    )
    retry_stats["pages_retried"] = sorted(pages_retried_total)
    retry_stats["final_score"] = float(final_report.document_score)
    retry_stats["remaining_suspicious"] = list(final_report.suspicious_page_numbers)
    return sections, retry_stats


def _read_pdf_markdown_with_ai_ocr(
    path: Path,
    *,
    title: str,
    ai_service: Any | None,
    start_page: int = 1,
    max_pages: int = OCR_DEFAULT_MAX_PAGES,
    batch_size: int = OCR_DEFAULT_BATCH_SIZE,
    continue_to_end: bool = False,
    ocr_progress_callback: Callable[[dict[str, object]], None] | None = None,
    enable_quality_retry: bool = True,  # R13.P2 新增：质量评估触发的定向补救
    quality_retry_kind: str = "unknown",
) -> tuple[str, list[dict[str, str]], ExtractionMetadata]:
    total_pages = _pdf_page_count(path)
    normalized_max_pages = max(1, int(max_pages or OCR_DEFAULT_MAX_PAGES))
    normalized_batch_size = max(1, int(batch_size or OCR_DEFAULT_BATCH_SIZE))
    normalized_start_page = max(1, int(start_page or 1))
    metadata = ExtractionMetadata(
        parse_status="failed",
        parse_error="未能解析出可用正文",
        failure_type="empty_pdf",
        total_pages=total_pages,
        ocr_page_limit=normalized_max_pages,
        ocr_batch_size=normalized_batch_size,
    )
    if total_pages is not None and normalized_start_page > total_pages:
        return "", [], metadata

    sections: list[dict[str, str]] = []
    visual_texts: list[str] = []
    attempted_pages = 0
    succeeded_pages = 0
    failed_pages = 0
    processed_end_page = normalized_start_page - 1
    current_window_start = normalized_start_page

    while True:
        if total_pages is not None and current_window_start > total_pages:
            break
        remaining_pages = (total_pages - current_window_start + 1) if total_pages is not None else normalized_max_pages
        current_window_limit = min(max(0, remaining_pages), normalized_max_pages)
        if current_window_limit <= 0:
            break
        current_window_end = current_window_start + current_window_limit - 1

        for batch_start in range(current_window_start, current_window_end + 1, normalized_batch_size):
            current_batch_size = min(normalized_batch_size, current_window_end - batch_start + 1)
            page_images = _render_pdf_pages_for_ai_ocr(path, start_page=batch_start, max_pages=current_batch_size)
            result = _read_visual_markdown_with_ai_ocr_result(
                page_images,
                title=title or path.name,
                ai_service=ai_service,
                section_prefix="第",
                source_kind="PDF 页面",
                min_chars=24,
            )
            attempted_pages += current_batch_size
            succeeded_pages += result.succeeded_pages
            failed_pages += max(0, current_batch_size - result.succeeded_pages)
            if result.sections:
                sections.extend(result.sections)
                visual_texts.append(result.text)
            if ocr_progress_callback is not None:
                try:
                    ocr_progress_callback(
                        {
                            "totalPages": total_pages,
                            "pageLimit": total_pages or current_window_end,
                            "attemptedPages": attempted_pages,
                            "succeededPages": succeeded_pages,
                            "failedPages": failed_pages,
                            "currentPageRange": [batch_start, batch_start + current_batch_size - 1],
                            "ocrWindowRange": [current_window_start, current_window_end],
                            "continueToEnd": bool(continue_to_end),
                        }
                    )
                except Exception:
                    pass

        processed_end_page = current_window_end
        if not continue_to_end or total_pages is None or current_window_end >= total_pages:
            break
        current_window_start = current_window_end + 1

    combined = normalize_text("\n\n".join(text for text in visual_texts if text))
    metadata.attempted_pages = attempted_pages
    metadata.succeeded_pages = succeeded_pages
    metadata.failed_pages = failed_pages
    if not combined or len(combined) < 120:
        metadata.parse_error = "未能解析出可用正文"
        metadata.failure_type = "empty_pdf"
        return "", [], metadata

    # R13.P2 定向补救：先用质量评估器判断是否需要单页重 OCR
    quality_retry_info: dict[str, object] = {}
    if enable_quality_retry and ai_service is not None and total_pages and total_pages > 0:
        try:
            from app.services.ocr_quality import assess_document_quality
            initial_report = assess_document_quality(
                document_id="_initial",
                markdown_content=combined,
                total_pdf_pages=total_pages,
                document_kind=quality_retry_kind,
            )
            logger.warning(
                "[ocr-retry] initial assessment: score=%.2f suspicious=%s parsed=%d/%d chars=%d",
                initial_report.document_score,
                list(initial_report.suspicious_page_numbers),
                initial_report.parsed_pages,
                initial_report.total_pdf_pages,
                initial_report.total_chars,
            )
            if initial_report.document_score < 0.85 or initial_report.suspicious_page_numbers:
                logger.warning(
                    "[ocr-retry] doc score %.2f, suspicious=%s, starting targeted retry",
                    initial_report.document_score,
                    list(initial_report.suspicious_page_numbers),
                )
                sections, quality_retry_info = _retry_low_quality_pages(
                    path,
                    sections,
                    title=title or path.name,
                    ai_service=ai_service,
                    document_kind=quality_retry_kind,
                    max_rounds=3,  # R13.P3: 增加到 3 轮（zoom 2.0/2.4/3.0）
                    progress_callback=ocr_progress_callback,
                )
                # 重新拼接 combined（sections 已被 retry 改过）
                combined = normalize_text(
                    "\n\n".join(f"## {s['title']}\n\n{s['text']}" for s in sections if s.get("text"))
                )
                # 重新统计页数
                page_nums_after = set()
                for s in sections:
                    m = re.match(r"第\s*(\d+)\s*页", str(s.get("title") or ""))
                    if m:
                        page_nums_after.add(int(m.group(1)))
                succeeded_pages = len(page_nums_after)
                metadata.succeeded_pages = succeeded_pages
                metadata.failed_pages = max(0, total_pages - succeeded_pages)
                logger.warning(
                    "[ocr-retry] final score=%.2f, pages_retried=%s, remaining_suspicious=%s",
                    quality_retry_info.get("final_score", 0.0),
                    quality_retry_info.get("pages_retried"),
                    quality_retry_info.get("remaining_suspicious"),
                )
        except Exception as exc:  # noqa: BLE001 — 补救失败不阻断原流程
            logger.warning("[ocr-retry] failed: %s", exc)

    truncated_by_limit = bool(total_pages and processed_end_page < total_pages)
    has_failed_pages = metadata.failed_pages and metadata.failed_pages > 0
    metadata.partial = bool(truncated_by_limit or has_failed_pages)
    metadata.parse_status = "partial_ready" if metadata.partial else "ready"
    metadata.failure_type = None if metadata.parse_status == "ready" else "ocr_required"

    # R13.P2 把 retry 后仍可疑的页明确标到 parse_error 中
    remaining_suspicious = quality_retry_info.get("remaining_suspicious") or []
    if metadata.partial:
        tail = f"，PDF 共 {total_pages} 页" if total_pages else ""
        base_msg = f"OCR 部分完成：成功 {metadata.succeeded_pages}/{total_pages or attempted_pages} 页{tail}"
        if remaining_suspicious:
            base_msg += f"，可疑页：第{','.join(str(n) for n in remaining_suspicious)}页"
        metadata.parse_error = base_msg
    elif remaining_suspicious:
        metadata.parse_error = (
            f"已完成全部 {total_pages} 页 OCR，但第 "
            f"{','.join(str(n) for n in remaining_suspicious)} 页字符密度异常，建议人工核对"
        )
    else:
        metadata.parse_error = None
    return combined, sections, metadata


def _read_pdf_markdown_with_local_tesseract(
    path: Path,
    *,
    start_page: int = 1,
    max_pages: int = OCR_DEFAULT_MAX_PAGES,
    batch_size: int = OCR_DEFAULT_BATCH_SIZE,
    continue_to_end: bool = False,
    ocr_progress_callback: Callable[[dict[str, object]], None] | None = None,
) -> tuple[str, list[dict[str, str]], ExtractionMetadata]:
    """Use an installed local Tesseract as the offline PDF OCR fallback.

    The source PDF is never rewritten. Each image-only page is rendered in
    memory and passed to the local executable through stdin. This keeps a
    scanned document import usable when the organization has not configured a
    vision model, while remaining fail-closed on machines without Tesseract.
    """

    total_pages = _pdf_page_count(path)
    normalized_max_pages = max(1, int(max_pages or OCR_DEFAULT_MAX_PAGES))
    normalized_batch_size = max(1, int(batch_size or OCR_DEFAULT_BATCH_SIZE))
    normalized_start_page = max(1, int(start_page or 1))
    metadata = ExtractionMetadata(
        parse_status="failed",
        parse_error="未能解析出可用正文",
        failure_type="empty_pdf",
        total_pages=total_pages,
        ocr_page_limit=normalized_max_pages,
        ocr_batch_size=normalized_batch_size,
    )
    if str(os.getenv("YIYU_DISABLE_LOCAL_TESSERACT_OCR") or "").strip() == "1":
        return "", [], metadata
    tesseract_binary = shutil.which("tesseract")
    if not tesseract_binary:
        return "", [], metadata
    if total_pages is not None and normalized_start_page > total_pages:
        return "", [], metadata

    languages = str(os.getenv("YIYU_LOCAL_OCR_LANGUAGES") or "chi_sim+eng").strip()
    timeout_seconds = max(
        10,
        int(str(os.getenv("YIYU_LOCAL_OCR_PAGE_TIMEOUT_SECONDS") or "90").strip()),
    )
    sections: list[dict[str, str]] = []
    attempted_pages = 0
    succeeded_pages = 0
    processed_end_page = normalized_start_page - 1
    current_window_start = normalized_start_page

    while True:
        if total_pages is not None and current_window_start > total_pages:
            break
        remaining_pages = (
            total_pages - current_window_start + 1
            if total_pages is not None
            else normalized_max_pages
        )
        current_window_limit = min(max(0, remaining_pages), normalized_max_pages)
        if current_window_limit <= 0:
            break
        current_window_end = current_window_start + current_window_limit - 1

        for batch_start in range(
            current_window_start,
            current_window_end + 1,
            normalized_batch_size,
        ):
            current_batch_size = min(
                normalized_batch_size,
                current_window_end - batch_start + 1,
            )
            page_images = _render_pdf_pages_for_ai_ocr(
                path,
                start_page=batch_start,
                max_pages=current_batch_size,
                zoom=2.0,
            )
            by_page = {
                int(item.get("pageNumber") or 0): item
                for item in page_images
                if int(item.get("pageNumber") or 0) > 0
            }
            for page_number in range(
                batch_start,
                batch_start + current_batch_size,
            ):
                attempted_pages += 1
                item = by_page.get(page_number)
                if not item:
                    continue
                try:
                    image_bytes = base64.b64decode(
                        str(item.get("imageBase64") or ""),
                        validate=True,
                    )
                    completed = subprocess.run(
                        [
                            tesseract_binary,
                            "stdin",
                            "stdout",
                            "-l",
                            languages,
                            "--psm",
                            "6",
                        ],
                        input=image_bytes,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        check=False,
                        timeout=timeout_seconds,
                    )
                except (OSError, subprocess.SubprocessError, ValueError):
                    continue
                if completed.returncode != 0:
                    continue
                text = _clean_ingested_text(
                    completed.stdout.decode("utf-8", errors="replace")
                )
                if not text:
                    continue
                sections.append({"title": f"第 {page_number} 页", "text": text})
                succeeded_pages += 1
            if ocr_progress_callback is not None:
                try:
                    ocr_progress_callback(
                        {
                            "engine": "local_tesseract",
                            "totalPages": total_pages,
                            "pageLimit": total_pages or current_window_end,
                            "attemptedPages": attempted_pages,
                            "succeededPages": succeeded_pages,
                            "failedPages": max(0, attempted_pages - succeeded_pages),
                            "currentPageRange": [
                                batch_start,
                                batch_start + current_batch_size - 1,
                            ],
                            "ocrWindowRange": [
                                current_window_start,
                                current_window_end,
                            ],
                            "continueToEnd": bool(continue_to_end),
                        }
                    )
                except Exception:
                    pass

        processed_end_page = current_window_end
        if (
            not continue_to_end
            or total_pages is None
            or current_window_end >= total_pages
        ):
            break
        current_window_start = current_window_end + 1

    combined = normalize_text(
        "\n\n".join(
            f"## {section['title']}\n\n{section['text']}"
            for section in sections
            if section.get("text")
        )
    )
    metadata.attempted_pages = attempted_pages
    metadata.succeeded_pages = succeeded_pages
    metadata.failed_pages = max(0, attempted_pages - succeeded_pages)
    if not combined or len(combined) < 120:
        return "", [], metadata

    truncated_by_limit = bool(total_pages and processed_end_page < total_pages)
    metadata.partial = bool(truncated_by_limit or metadata.failed_pages)
    metadata.parse_status = "partial_ready" if metadata.partial else "ready"
    metadata.failure_type = None if metadata.parse_status == "ready" else "ocr_required"
    if metadata.partial:
        metadata.parse_error = (
            "本地 OCR 部分完成：成功 "
            f"{succeeded_pages}/{total_pages or attempted_pages} 页"
        )
    else:
        metadata.parse_error = None
    logger.info(
        "local Tesseract OCR completed path=%s pages=%s/%s status=%s",
        path,
        succeeded_pages,
        total_pages or attempted_pages,
        metadata.parse_status,
    )
    return combined, sections, metadata


def _render_image_for_ai_ocr(
    path: Path,
    *,
    max_side: int = 2200,
) -> list[dict[str, object]]:
    if not HAS_PILLOW or Image is None or ImageOps is None:
        return []
    try:
        image = Image.open(path)
        image = ImageOps.exif_transpose(image)
        image = image.convert("RGB")
    except Exception:
        return []
    width, height = image.size
    longest = max(width, height)
    if longest > max_side:
        scale = max_side / float(longest)
        image = image.resize((max(1, int(width * scale)), max(1, int(height * scale))))
    buffer = BytesIO()
    try:
        image.save(buffer, format="PNG", optimize=True)
    except Exception:
        return []
    image_bytes = buffer.getvalue()
    if not image_bytes:
        return []
    return [
        {
            "pageNumber": 1,
            "mimeType": "image/png",
            "imageBase64": base64.b64encode(image_bytes).decode("ascii"),
        }
    ]


def _read_image_markdown_with_ai_ocr(path: Path, *, title: str, ai_service: Any | None) -> tuple[str, list[dict[str, str]]]:
    image_items = _render_image_for_ai_ocr(path)
    return _read_visual_markdown_with_ai_ocr(
        image_items,
        title=title or path.name,
        ai_service=ai_service,
        section_prefix="图片",
        source_kind="图片资料",
        min_chars=24,
    )


def _build_markdown_sections(text: str) -> list[dict[str, str]]:
    sections: list[dict[str, str]] = []
    current_title = "正文"
    buffer: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            buffer.append("")
            continue
        if line.startswith("#"):
            content = normalize_text("\n".join(buffer))
            if content:
                sections.append({"title": current_title, "text": content})
            current_title = re.sub(r"^#+\s*", "", line) or "正文"
            buffer = []
            continue
        buffer.append(line)
    content = normalize_text("\n".join(buffer))
    if content:
        sections.append({"title": current_title, "text": content})
    return sections or [{"title": "正文", "text": normalize_text(text)}]


def _build_generic_sections(text: str) -> list[dict[str, str]]:
    normalized = normalize_text(text)
    if not normalized:
        return []
    parts = [segment.strip() for segment in SECTION_BREAK_PATTERN.split(normalized) if segment.strip()]
    if len(parts) <= 1:
        return [{"title": "正文", "text": normalized}]
    sections = []
    for index, part in enumerate(parts, start=1):
        lead = part.splitlines()[0][:36]
        sections.append({"title": lead or f"段落 {index}", "text": part})
    return sections


def _extract_legacy_office_document(
    path: Path,
    *,
    title: str | None,
    ai_service: Any | None,
) -> ExtractedDocument:
    """Normalize a real binary ``.doc``/``.ppt`` before normal extraction.

    Renaming an OLE document to an OOXML suffix is not conversion and must
    never be accepted as proof.  LibreOffice is invoked without a shell into a
    one-use directory; the original bytes remain the imported authority and
    only the extracted text/sections leave the temporary directory.
    """

    target_suffix = {".doc": ".docx", ".ppt": ".pptx"}.get(path.suffix.lower())
    if target_suffix is None:
        return ExtractedDocument(
            "",
            [],
            ExtractionMetadata(
                parse_status="failed",
                parse_error="不是受支持的旧版 Office 二进制格式",
                failure_type="unsupported_format",
            ),
        )
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        return ExtractedDocument(
            "",
            [],
            ExtractionMetadata(
                parse_status="failed",
                parse_error="缺少旧版 Office 转换器（soffice/libreoffice）",
                failure_type="legacy_office_converter_unavailable",
            ),
        )

    try:
        with tempfile.TemporaryDirectory(prefix="yiyu-legacy-office-") as temp_dir:
            completed = subprocess.run(
                [
                    soffice,
                    "--headless",
                    "--convert-to",
                    target_suffix.lstrip("."),
                    "--outdir",
                    temp_dir,
                    str(path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=90,
                check=False,
            )
            converted_path = Path(temp_dir) / f"{path.stem}{target_suffix}"
            if completed.returncode != 0 or not converted_path.is_file() or converted_path.stat().st_size <= 0:
                detail = str(completed.stdout or "").strip().replace("\n", " ")[:300]
                return ExtractedDocument(
                    "",
                    [],
                    ExtractionMetadata(
                        parse_status="failed",
                        parse_error=f"旧版 Office 转换失败：{detail or '未生成目标文件'}",
                        failure_type="legacy_office_conversion_failed",
                    ),
                )
            extracted = extract_document_with_metadata(
                converted_path,
                title=title or path.name,
                ai_service=ai_service,
            )
            if extracted.metadata.parse_status != "ready":
                extracted.metadata.failure_type = (
                    extracted.metadata.failure_type or "legacy_office_conversion_empty"
                )
                extracted.metadata.parse_error = (
                    extracted.metadata.parse_error or "旧版 Office 转换后没有解析出正文"
                )
            return extracted
    except subprocess.TimeoutExpired:
        return ExtractedDocument(
            "",
            [],
            ExtractionMetadata(
                parse_status="failed",
                parse_error="旧版 Office 转换超时（90 秒）",
                failure_type="legacy_office_conversion_timeout",
            ),
        )
    except Exception as exc:
        logger.exception("legacy Office conversion failed for %s", path.name)
        return ExtractedDocument(
            "",
            [],
            ExtractionMetadata(
                parse_status="failed",
                parse_error=f"旧版 Office 转换异常：{exc}",
                failure_type="legacy_office_conversion_failed",
            ),
        )


def extract_document_with_metadata(
    path: Path,
    *,
    title: str | None = None,
    ai_service: Any | None = None,
    ocr_start_page: int = 1,
    ocr_max_pages: int = OCR_DEFAULT_MAX_PAGES,
    ocr_batch_size: int = OCR_DEFAULT_BATCH_SIZE,
    ocr_continue_to_end: bool = False,
    force_ocr: bool = False,
    ocr_progress_callback: Callable[[dict[str, object]], None] | None = None,
) -> ExtractedDocument:
    suffix = path.suffix.lower()
    if suffix in {".doc", ".ppt"}:
        return _extract_legacy_office_document(
            path,
            title=title,
            ai_service=ai_service,
        )
    if suffix in {".md"}:
        text = _read_plain_text(path)
        cleaned = _clean_ingested_text(text)
        sections = _build_markdown_sections(cleaned)
        return ExtractedDocument(cleaned, sections, ExtractionMetadata(parse_status="ready" if cleaned and sections else "failed"))
    if suffix in {".txt", ".json", ".csv"}:
        text = _read_plain_text(path)
        cleaned = _clean_ingested_text(text)
        sections = _build_generic_sections(cleaned)
        return ExtractedDocument(cleaned, sections, ExtractionMetadata(parse_status="ready" if cleaned and sections else "failed"))
    if suffix == ".docx":
        try:
            text, sections = _read_docx_text(path)
            cleaned_sections = [
                {"title": section.get("title", "正文"), "text": _clean_ingested_text(str(section.get("text", "")))}
                for section in sections
            ]
            cleaned_sections = [section for section in cleaned_sections if section["text"]]
            cleaned = _clean_ingested_text(text)
            final_sections = cleaned_sections or _build_generic_sections(cleaned)
            return ExtractedDocument(cleaned, final_sections, ExtractionMetadata(parse_status="ready" if cleaned and final_sections else "failed"))
        except Exception:
            text = _archive_xml_text(path)
            cleaned = _clean_ingested_text(text)
            sections = _build_generic_sections(cleaned)
            return ExtractedDocument(cleaned, sections, ExtractionMetadata(parse_status="ready" if cleaned and sections else "failed"))
    if suffix == ".pdf":
        text, sections = ("", []) if force_ocr else _read_pdf_text(path)
        if text:
            cleaned_sections = [
                {"title": section.get("title", "正文"), "text": _clean_ingested_text(str(section.get("text", "")))}
                for section in sections
            ]
            cleaned_sections = [section for section in cleaned_sections if section["text"]]
            cleaned = _clean_ingested_text(text)
            final_sections = cleaned_sections or _build_generic_sections(cleaned)
            return ExtractedDocument(cleaned, final_sections, ExtractionMetadata(parse_status="ready" if cleaned and final_sections else "failed"))
        ai_text, ai_sections, metadata = _read_pdf_markdown_with_ai_ocr(
            path,
            title=title or path.name,
            ai_service=ai_service,
            start_page=ocr_start_page,
            max_pages=ocr_max_pages,
            batch_size=ocr_batch_size,
            continue_to_end=ocr_continue_to_end,
            ocr_progress_callback=ocr_progress_callback,
            # 普通知识库批量导入可以在隔离实验中关闭合同级三轮高分辨率
            # OCR 质检；默认仍开启，生产质量边界不变。
            enable_quality_retry=(
                str(
                    os.getenv(
                        "YIYU_DISABLE_EXPENSIVE_OCR_QUALITY_RETRY",
                        "",
                    )
                    or ""
                ).strip()
                != "1"
            ),
        )
        if ai_text:
            cleaned_sections = [
                {"title": section.get("title", "正文"), "text": _clean_ingested_text(str(section.get("text", "")))}
                for section in ai_sections
            ]
            cleaned_sections = [section for section in cleaned_sections if section["text"]]
            cleaned = _clean_ingested_text(ai_text)
            final_sections = cleaned_sections or _build_markdown_sections(cleaned)
            if not final_sections:
                metadata.parse_status = "failed"
                metadata.parse_error = "未能解析出可用正文"
                metadata.failure_type = "empty_pdf"
            return ExtractedDocument(cleaned, final_sections, metadata)
        local_text, local_sections, local_metadata = (
            _read_pdf_markdown_with_local_tesseract(
                path,
                start_page=ocr_start_page,
                max_pages=ocr_max_pages,
                batch_size=ocr_batch_size,
                continue_to_end=ocr_continue_to_end,
                ocr_progress_callback=ocr_progress_callback,
            )
        )
        if local_text:
            cleaned_sections = [
                {
                    "title": section.get("title", "正文"),
                    "text": _clean_ingested_text(str(section.get("text", ""))),
                }
                for section in local_sections
            ]
            cleaned_sections = [
                section for section in cleaned_sections if section["text"]
            ]
            cleaned = _clean_ingested_text(local_text)
            final_sections = cleaned_sections or _build_markdown_sections(cleaned)
            if final_sections:
                return ExtractedDocument(cleaned, final_sections, local_metadata)
        return ExtractedDocument("", [], local_metadata)
    if suffix in IMAGE_EXTENSIONS:
        ai_text, ai_sections = _read_image_markdown_with_ai_ocr(path, title=title or path.name, ai_service=ai_service)
        if ai_text:
            cleaned_sections = [
                {"title": section.get("title", "正文"), "text": _clean_ingested_text(str(section.get("text", "")))}
                for section in ai_sections
            ]
            cleaned_sections = [section for section in cleaned_sections if section["text"]]
            cleaned = _clean_ingested_text(ai_text)
            final_sections = cleaned_sections or _build_markdown_sections(cleaned)
            return ExtractedDocument(cleaned, final_sections, ExtractionMetadata(parse_status="ready" if cleaned and final_sections else "failed"))
        return ExtractedDocument("", [], ExtractionMetadata(parse_status="failed", parse_error="未能解析出可用正文", failure_type="empty_text"))
    if suffix in ARCHIVE_XML_EXTENSIONS:
        # Phase 0：xlsx / pptx 走结构化解析，保留 sheet/slide 边界 + 表格 +
        # 演讲者备注。失败则 fallback 到旧的 _archive_xml_text 路径，零回归风险。
        try:
            from app.services.structured_table_parser import (
                StructuredParseError,
                parse_pptx_structured,
                parse_xlsx_structured,
            )

            if suffix == ".xlsx":
                parsed_sheets = parse_xlsx_structured(path)
                sections = [
                    {"title": f"Sheet · {s.sheet_name}", "text": s.markdown}
                    for s in parsed_sheets
                ]
                full_text = "\n\n".join(s["text"] for s in sections)
                cleaned = _clean_ingested_text(full_text)
                cleaned_sections = [
                    {"title": s["title"], "text": _clean_ingested_text(s["text"])}
                    for s in sections
                ]
                cleaned_sections = [s for s in cleaned_sections if s["text"]]
                if cleaned and cleaned_sections:
                    return ExtractedDocument(
                        cleaned,
                        cleaned_sections,
                        ExtractionMetadata(parse_status="ready"),
                        structured_sheets=list(parsed_sheets),
                    )
            elif suffix == ".pptx":
                parsed_slides = parse_pptx_structured(path)
                sections = [
                    {"title": f"Slide {s.slide_no} · {s.title or '无标题'}", "text": s.markdown}
                    for s in parsed_slides
                ]
                full_text = "\n\n".join(s["text"] for s in sections)
                cleaned = _clean_ingested_text(full_text)
                cleaned_sections = [
                    {"title": s["title"], "text": _clean_ingested_text(s["text"])}
                    for s in sections
                ]
                cleaned_sections = [s for s in cleaned_sections if s["text"]]
                if cleaned and cleaned_sections:
                    return ExtractedDocument(
                        cleaned,
                        cleaned_sections,
                        ExtractionMetadata(parse_status="ready"),
                    )
        except StructuredParseError as exc:
            logger.warning(
                "structured parser failed for %s, fallback to _archive_xml_text: %s",
                path.name,
                exc,
            )
        except Exception:
            logger.exception("unexpected error in structured parser for %s", path.name)
        # Fallback：旧路径（保底）。文件根本不是 zip 时这里也会抛，再加一层兜底。
        try:
            text = _archive_xml_text(path)
        except Exception as exc:
            return ExtractedDocument(
                "",
                [],
                ExtractionMetadata(
                    parse_status="failed",
                    parse_error=f"无法解析 {suffix} 文件：{exc}",
                    failure_type="unsupported_format",
                ),
            )
        cleaned = _clean_ingested_text(text)
        sections = _build_generic_sections(cleaned)
        return ExtractedDocument(cleaned, sections, ExtractionMetadata(parse_status="ready" if cleaned and sections else "failed"))
    return ExtractedDocument("", [], ExtractionMetadata(parse_status="failed", parse_error="不支持的文件格式", failure_type="unsupported_format"))


def extract_document(path: Path, *, title: str | None = None, ai_service: Any | None = None) -> tuple[str, list[dict[str, str]]]:
    extracted = extract_document_with_metadata(path, title=title, ai_service=ai_service)
    return extracted.text, extracted.sections


def build_chunks(section_text: str, section_title: str) -> list[dict[str, Any]]:
    normalized = normalize_text(section_text)
    if not normalized:
        return []
    paragraphs = [segment.strip() for segment in SECTION_BREAK_PATTERN.split(normalized) if segment.strip()]
    if not paragraphs:
        paragraphs = [normalized]
    chunks: list[dict[str, Any]] = []
    current = ""
    for paragraph in paragraphs:
        next_candidate = f"{current}\n\n{paragraph}".strip() if current else paragraph
        if len(next_candidate) <= CHUNK_TARGET_CHARS:
            current = next_candidate
            continue
        if current:
            chunks.append(
                {
                    "sectionLabel": section_title or "正文",
                    "content": current,
                    "tokenText": " ".join(tokenize(current)),
                    "charCount": len(current),
                }
            )
        if len(paragraph) <= CHUNK_TARGET_CHARS:
            current = paragraph
            continue
        start = 0
        while start < len(paragraph):
            end = min(len(paragraph), start + CHUNK_TARGET_CHARS)
            piece = paragraph[start:end].strip()
            if piece:
                chunks.append(
                    {
                        "sectionLabel": section_title or "正文",
                        "content": piece,
                        "tokenText": " ".join(tokenize(piece)),
                        "charCount": len(piece),
                    }
                )
            if end >= len(paragraph):
                break
            start = max(0, end - CHUNK_OVERLAP_CHARS)
        current = ""
    if current:
        chunks.append(
            {
                "sectionLabel": section_title or "正文",
                "content": current,
                "tokenText": " ".join(tokenize(current)),
                "charCount": len(current),
            }
        )
    return chunks


def _planned_workspace_path(
    data_dir: Path,
    client_id: str,
    source_path: Path,
    category: str,
    document_id: str,
) -> Path:
    workspace_root = client_workspace_root(data_dir, client_id) / category
    safe_name = safe_filename(source_path.name)
    target = workspace_root / safe_name
    if source_path.resolve() == target.resolve():
        return target
    if target.exists():
        stem = safe_filename(source_path.stem)
        suffix = source_path.suffix.lower()
        target = workspace_root / f"{stem}__{document_id[-6:]}{suffix}"
    return target


def _copy_into_workspace(data_dir: Path, client_id: str, source_path: Path, category: str, document_id: str) -> Path:
    target = _planned_workspace_path(
        data_dir, client_id, source_path, category, document_id
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    if source_path.resolve() == target.resolve():
        return target
    source_parts = {part.lower() for part in source_path.parts}
    if source_path.exists() and "_imports" in source_parts:
        shutil.move(str(source_path), target)
    else:
        shutil.copy2(source_path, target)
    return target


def _compat_card_path(data_dir: Path, client_id: str, document_id: str, title: str) -> Path:
    meta_root = client_workspace_root(data_dir, client_id) / "_v2_meta" / "cards"
    stem = safe_filename(Path(title).stem or document_id)
    return meta_root / f"{document_id}_{stem}.md"


def _markdown_derivative_path(data_dir: Path, client_id: str, document_id: str, title: str) -> Path:
    meta_root = client_workspace_root(data_dir, client_id) / "_v2_meta" / "markdown"
    stem = safe_filename(Path(title).stem or document_id)
    return meta_root / f"{document_id}_{stem}.md"


def _render_compat_card_markdown(
    title: str,
    category: str,
    preview_text: str,
    sections: list[dict[str, str]],
) -> str:
    lines = [
        f"# {safe_filename(title)}",
        "",
        f"- V2 目录归类：{category}",
        "- 用途：兼容旧字段，不参与 V2 正式检索",
        "",
        "## 解析摘要",
        preview_text,
    ]
    if sections:
        lines.extend(["", "## 章节索引"])
        for index, section in enumerate(sections[:12], start=1):
            section_title = normalize_text(section.get("title", "")) or f"正文 {index}"
            lines.append(f"{index}. {section_title}")
    return "\n".join(lines).strip() + "\n"


def _render_markdown_derivative(
    title: str,
    sections: list[dict[str, str]],
    fallback_text: str,
) -> str:
    lines = [f"# {safe_filename(title)}", ""]
    if sections:
        for index, section in enumerate(sections, start=1):
            section_title = normalize_text(section.get("title", "")) or f"正文 {index}"
            section_text = normalize_text(section.get("text", ""))
            if not section_text:
                continue
            lines.extend([f"## {section_title}", "", section_text, ""])
    else:
        body = normalize_text(fallback_text)
        if body:
            lines.extend(["## 正文", "", body, ""])
    return "\n".join(lines).strip() + "\n"


def _write_compat_card_markdown(
    data_dir: Path,
    client_id: str,
    document_id: str,
    title: str,
    category: str,
    preview_text: str,
    sections: list[dict[str, str]],
) -> Path:
    target = _compat_card_path(data_dir, client_id, document_id, title)
    _write_managed_text_atomically(
        target,
        _render_compat_card_markdown(title, category, preview_text, sections),
    )
    return target


def _write_markdown_derivative(
    data_dir: Path,
    client_id: str,
    document_id: str,
    title: str,
    sections: list[dict[str, str]],
    fallback_text: str,
) -> tuple[Path, str]:
    target = _markdown_derivative_path(data_dir, client_id, document_id, title)
    markdown_content = _render_markdown_derivative(title, sections, fallback_text)
    _write_managed_text_atomically(target, markdown_content)
    return target, markdown_content


def _content_hash(text: str, path: Path) -> str:
    hasher = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(chunk)
    except Exception:
        hasher.update(text.encode("utf-8"))
    return hasher.hexdigest()


def hash_file_bytes(path: Path) -> str | None:
    """迭代 2 F3：在导入闸门期算文件 SHA-256，用于跨路径/同路径变更检测。

    返回 None 表示读不出来（路径不存在/权限不足），由调用方决定降级策略。
    """
    hasher = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                hasher.update(chunk)
    except Exception:
        return None
    return hasher.hexdigest()


def _remove_existing_v2_rows(db: Database, v2_document_id: str) -> None:
    db.execute("DELETE FROM v2_chunks WHERE v2_document_id = ?", (v2_document_id,))
    db.execute("DELETE FROM v2_sections WHERE v2_document_id = ?", (v2_document_id,))


def _sync_legacy_knowledge_document(
    db: Database,
    *,
    client_id: str,
    import_id: str | None,
    document_id: str,
    source_path: Path,
    original_source_path: Path,
    managed_path: Path,
    kind: str,
    primary_category: str,
    secondary_category: str,
    human_folder_category: str | None = None,
    confidence: float,
    parse_status: str,
    content_hash: str,
    created_at: str,
    lifecycle_status: str = "current",
) -> str:
    existing = db.fetchone(
        "SELECT id FROM knowledge_documents WHERE document_id = ? ORDER BY updated_at DESC LIMIT 1",
        (document_id,),
    )
    knowledge_document_id = str(existing["id"]) if existing and existing["id"] else f"kd_{document_id}"
    doc_uid = f"v2uid_{document_id}"
    original_path = str(original_source_path)
    import_source_path = str(original_source_path)
    current_human_path = str(managed_path)
    display_folder_category = human_folder_category or primary_category
    reclassified_at = created_at
    reclass_reason = f"{V2_PIPELINE_VERSION} 同步的兼容知识文档记录"
    reclass_confidence = confidence
    normalized_path = str(managed_path)
    vector_status = "chunk_indexed" if parse_status in SEARCHABLE_PARSE_STATUSES else "needs_review"
    needs_review = 0 if parse_status == "ready" else 1
    dedup_status = "unique"
    binary_hash = content_hash
    normalized_hash = content_hash
    updated_at = now_iso()
    if existing:
        db.execute(
            """
            UPDATE knowledge_documents
            SET client_id = ?, import_batch_id = ?, document_id = ?, doc_uid = ?, original_path = ?, import_source_path = ?,
                current_human_path = ?, human_folder_category = ?, reclassified_at = ?, reclass_reason = ?, reclass_confidence = ?,
                normalized_path = ?, kind = ?, primary_category = ?, secondary_category = ?, classification_confidence = ?,
                needs_review = ?, dedup_status = ?, vector_status = ?, binary_hash = ?, normalized_hash = ?, created_at = ?, updated_at = ?,
                version_chain_id = COALESCE(NULLIF(version_chain_id, ''), ?),
                version_number = CASE WHEN COALESCE(version_number, 0) < 1 THEN 1 ELSE version_number END
            WHERE id = ?
            """,
            (
                client_id,
                import_id,
                document_id,
                doc_uid,
                original_path,
                import_source_path,
                current_human_path,
                display_folder_category,
                reclassified_at,
                reclass_reason,
                reclass_confidence,
                normalized_path,
                kind,
                primary_category,
                secondary_category,
                confidence,
                needs_review,
                dedup_status,
                vector_status,
                binary_hash,
                normalized_hash,
                created_at,
                updated_at,
                knowledge_document_id,
                knowledge_document_id,
            ),
        )
    else:
        db.execute(
            """
            INSERT INTO knowledge_documents(
                id, client_id, import_batch_id, document_id, doc_uid, original_path, import_source_path, current_human_path,
                human_folder_category, reclassified_at, reclass_reason, reclass_confidence, normalized_path, kind,
                primary_category, secondary_category, classification_confidence, needs_review, deep_read,
                last_hit_question, dedup_status, vector_status, version, binary_hash, normalized_hash, created_at, updated_at,
                version_chain_id, version_number
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, 1, ?, ?, ?, ?, ?, 1)
            """,
            (
                knowledge_document_id,
                client_id,
                import_id,
                document_id,
                doc_uid,
                original_path,
                import_source_path,
                current_human_path,
                display_folder_category,
                reclassified_at,
                reclass_reason,
                reclass_confidence,
                normalized_path,
                kind,
                primary_category,
                secondary_category,
                confidence,
                needs_review,
                dedup_status,
                vector_status,
                binary_hash,
                normalized_hash,
                created_at,
                updated_at,
                knowledge_document_id,
            ),
        )
    db.execute(
        "UPDATE knowledge_documents SET lifecycle_status = ? WHERE id = ?",
        (str(lifecycle_status or "current"), knowledge_document_id),
    )
    existing_reclass = db.fetchone(
        """
        SELECT id
        FROM file_reclass_events
        WHERE knowledge_document_id = ? AND from_path = ? AND to_path = ? AND to_category = ?
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (
            knowledge_document_id,
            original_path,
            current_human_path,
            display_folder_category,
        ),
    )
    if not existing_reclass and str(lifecycle_status or "") == "current":
        append_file_reclass_event(
            db,
            knowledge_document_id=knowledge_document_id,
            from_path=original_path,
            to_path=current_human_path,
            from_category=None,
            to_category=display_folder_category,
            reason=reclass_reason,
            confidence=reclass_confidence,
            created_at=created_at,
        )
    return knowledge_document_id


def _folder_counts(db: Database, client_id: str) -> dict[str, int]:
    rows = db.fetchall(
        """
        SELECT
            CASE
                WHEN material_layer = 'background' THEN '战略陪伴'
                ELSE COALESCE(NULLIF(visible_category, ''), ?)
            END AS category,
            COUNT(1) AS count
        FROM v2_documents
        WHERE client_id = ?
          AND parse_status IN ('ready', 'partial_ready')
        GROUP BY
            CASE
                WHEN material_layer = 'background' THEN '战略陪伴'
                ELSE COALESCE(NULLIF(visible_category, ''), ?)
            END
        """,
        (DEFAULT_INBOX_LABEL, client_id, DEFAULT_INBOX_LABEL),
    )
    return {str(row["category"]): int(row["count"]) for row in rows}


def refresh_client_folder_counts(db: Database, client_id: str) -> None:
    counts = _folder_counts(db, client_id)
    timestamp = now_iso()
    rows = db.fetchall("SELECT label FROM client_folders WHERE client_id = ?", (client_id,))
    for row in rows:
        category = str(row["label"])
        db.execute(
            "UPDATE client_folders SET file_count = ?, last_scanned_at = ? WHERE client_id = ? AND label = ?",
            (counts.get(category, 0), timestamp, client_id, category),
        )


def _require_authoritative_backfill_import(
    db: Database,
    *,
    client_id: str,
    document_id: str,
) -> tuple[bool, str]:
    """工作区回填只能把真正可读取的资料计为成功。

    回填是隐藏入口，不能绕开主导入链的来源生命周期、激活台账、知识投影和文件回执。
    如果这条支路尚未接入统一激活流程，就返回失败原因，让上层诚实地暂停/跳过，
    而不是把“已准备”误报成“已入库可用”。
    """

    try:
        from app.services.active_queryable_authority import (
            ActiveQueryableError,
            require_active_queryable_document,
        )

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


def ingest_document_knowledge(
    db: Database,
    *,
    data_dir: Path,
    client_id: str,
    import_id: str | None,
    document_id: str,
    source_path: Path,
    original_source_path: Path | None,
    title: str,
    kind: str,
    source: str,
    fallback_excerpt: str,
    created_at: str,
    ai_service: Any | None = None,
    broadcast_ai_service: Any | None = None,
    background_work_dispatcher: Any,
    ocr_start_page: int = 1,
    ocr_max_pages: int = OCR_DEFAULT_MAX_PAGES,
    ocr_batch_size: int = OCR_DEFAULT_BATCH_SIZE,
    ocr_continue_to_end: bool = False,
    force_ocr: bool = False,
    ocr_progress_callback: Callable[[dict[str, object]], None] | None = None,
    pre_extracted_document: ExtractedDocument | None = None,
    # V2.3 Step 1 新增: 团队共享所需的 4 个权限字段 (默认空, 老调用方不破坏).
    # 组织工作区必须有 organization_id；本地工作区以持久化 local_identity_id
    # 作为 owner，也要接 source_registry，但绝不会进入云同步队列。
    organization_id: str = "",
    sandbox_id: str = "",
    cloud_instance_id: str = "",
    owner_user_id: str = "",
    department_id: str = "",
    visibility_scope: str = "project_public",
    version_predecessor_document_id: str | None = None,
    replace_existing_materialization: bool = False,
    # V2.3 PULL 新增: 云端复用 callback. 传了才查云端命中则跳 OCR + LLM.
    # 签名: cloud_request(method: str, path: str, *, json_body=None, timeout=3.0) -> object
    # 调用方 (main.py:process_knowledge_job) 把 cloud_request 闭包传进来,
    # knowledge_v2 不依赖 main.py (干净分层).
    cloud_request: Any | None = None,
) -> dict[str, Any]:
    if replace_existing_materialization and (
        not version_predecessor_document_id
        or str(version_predecessor_document_id).strip() != str(document_id).strip()
        or import_id is not None
    ):
        raise ValueError(
            "stable document overwrite requires itself as the direct predecessor "
            "and cannot use the managed-import preparation path"
        )
    # 文件导入、后台补建和工作区重扫必须共用同一个持久化身份来源。
    # 这里只按 client 明确绑定的 sandbox 解析，绝不猜“当前/第一个客户”。
    # 调用方显式传入的权限字段优先，便于组织工作区和受控迁移保持原语义。
    client_scope = db.fetchone(
        "SELECT sandbox_id FROM clients WHERE id = ?",
        (client_id,),
    )
    client_sandbox_id = str(client_scope["sandbox_id"] or "").strip() if client_scope else ""
    sandbox_id = str(sandbox_id or "").strip() or client_sandbox_id
    if not owner_user_id:
        if client_sandbox_id:
            resolved_context = _resolve_team_context_for_async_worker(
                db,
                resolve_client_workspace_context(db, client_id),
            )
            organization_id = organization_id or resolved_context.get("organization_id", "")
            owner_user_id = resolved_context.get("owner_user_id", "")
            department_id = department_id or resolved_context.get("department_id", "")
            visibility_scope = resolved_context.get("visibility_scope", "") or visibility_scope

    # 顾源源 5/26: AI 主动生成的成品文档 (导出答案 / 答案备忘 / 咨询沉淀 / 模板填写) 真不参与
    # 早期 family_id dedup — 用户每次点"导出"真期望拿到新文件, 即便标题相同 (问答历史可能更新).
    # 真bug 5/26: 导出 xlsx 真被同标题的旧 docx dedup 扔进 .trash + 删 db row, 用户感知"自动打开/右侧文件栏都没".
    skip_family_dedup = source in INDEPENDENT_GENERATED_DOCUMENT_SOURCES or bool(
        str(version_predecessor_document_id or "").strip()
    )

    # 早期 family_id dedup：title 经 _normalized_family_stem 后能识别 xxx(1)/副本xxx/xxx_1 等语义重复。
    # 已存在同 family 的 raw_file → 当前文件直接进垃圾桶，跳过 ingest，调用方插入的 documents 行也删掉。
    candidate_family_id = derive_document_family_id(
        title=title, content_hash="", origin_type="file_import", origin_id=document_id,
    )
    if not skip_family_dedup and candidate_family_id and ":" in candidate_family_id:
        stem_part = candidate_family_id.split(":", 1)[1].strip()
        if stem_part and stem_part != "unknown" and len(stem_part) >= 3:
            existing = db.fetchone(
                """
                SELECT d.id, d.path FROM documents d
                WHERE d.client_id = ? AND d.document_family_id = ?
                  AND d.canonical_kind = 'raw_file' AND d.id != ?
                  AND COALESCE(d.lifecycle_status, 'active') = 'active'
                  AND COALESCE(d.is_searchable, 1) = 1
                  AND COALESCE(d.owner_user_id, '') != ''
                  AND (? = '' OR d.owner_user_id = ?)
                  AND EXISTS (
                    SELECT 1 FROM v2_documents vd
                    WHERE vd.client_id = d.client_id
                      AND vd.document_id = d.id
                      AND COALESCE(vd.lifecycle_status, 'active') = 'active'
                      AND COALESCE(vd.is_searchable, 1) = 1
                      AND COALESCE(vd.owner_user_id, '') = d.owner_user_id
                      AND COALESCE(vd.organization_id, '') = COALESCE(d.organization_id, '')
                  )
                  AND EXISTS (
                    SELECT 1 FROM source_registry sr
                    WHERE sr.client_id = d.client_id
                      AND sr.status = 'active'
                      AND COALESCE(sr.user_id, '') = d.owner_user_id
                      AND COALESCE(sr.source_owner, '') = d.owner_user_id
                      AND COALESCE(sr.org_id, '') = COALESCE(d.organization_id, '')
                      AND sr.raw_reference IN (
                        d.id,
                        d.path,
                        d.original_source_path,
                        d.document_family_id,
                        d.origin_id,
                        'v2doc_' || d.id
                      )
                  )
                ORDER BY d.created_at DESC LIMIT 1
                """,
                (client_id, candidate_family_id, document_id, owner_user_id, owner_user_id),
            )
            if existing:
                from app.services import trash_can as _trash_can
                _trash_can.trash_file(
                    db, data_dir,
                    source_path=source_path,
                    client_id=client_id,
                    original_document_id=document_id,
                    original_title=title,
                    reason="dedup_merge",
                )
                db.execute("DELETE FROM documents WHERE id = ?", (document_id,))
                return {
                    "knowledge_document_id": "",
                    "legacy_knowledge_document_id": "",
                    "title": title,
                    "current_human_path": str(existing["path"] or ""),
                    "compat_card_path": "",
                    "markdown_path": "",
                    "primary_category": UNIFIED_FOLDER_LABEL,
                    "secondary_category": "",
                    "short_summary": "",
                    "summary": "",
                    "classification_confidence": 1.0,
                    "material_layer": "",
                    "needs_review": False,
                    "dedup_skipped": True,
                    "dedup_kept_document_id": str(existing["id"]),
                }

    # 可搜索文档的首张通行证。登记必须发生在 OCR、工作区文件写入以及
    # v2_documents/sections/chunks 写入之前；失败时清理调用方刚建立的
    # documents 占位行，避免重启后仍出现无来源的可搜索孤儿。
    v2_document_id = f"v2doc_{document_id}"
    source_content_hash = hash_file_bytes(source_path) or ""
    predecessor_source_id = ""
    predecessor_source_status = ""
    if version_predecessor_document_id:
        from app.services.document_source_authority import current_source_lineage_rows
        from app.services.source_envelope import SourceEnvelopeError

        predecessor_refs = {f"v2doc_{str(version_predecessor_document_id).strip()}"}
        predecessor_v2_rows = db.fetchall(
            "SELECT id FROM v2_documents WHERE client_id = ? AND document_id = ?",
            (client_id, str(version_predecessor_document_id).strip()),
        )
        predecessor_refs.update(str(row["id"] or "").strip() for row in predecessor_v2_rows)
        predecessor_refs.discard("")
        placeholders = ",".join("?" for _ in predecessor_refs)
        predecessor_rows = db.fetchall(
            f"""
            SELECT source_id, status, prev_version_id, source_type, source_role, raw_reference
              FROM source_registry
             WHERE client_id = ? AND raw_reference IN ({placeholders})
            """,
            (client_id, *tuple(sorted(predecessor_refs))),
        ) if predecessor_refs else []
        current_predecessor_rows = [
            row
            for row in current_source_lineage_rows([dict(row) for row in predecessor_rows])
            if str(row.get("source_type") or "") == "file_import"
        ]
        if len(current_predecessor_rows) != 1:
            raise SourceEnvelopeError("file import version predecessor source is ambiguous")
        predecessor_source_id = str(current_predecessor_rows[0]["source_id"] or "").strip()
        predecessor_source_status = str(current_predecessor_rows[0]["status"] or "").strip()
    try:
        from app.services.source_envelope import SourceEnvelope, register_source_envelope

        source_registry_id = register_source_envelope(
            db,
            SourceEnvelope(
                source_type="file_import",
                source_channel="local_workspace",
                source_owner=owner_user_id or None,
                client_id=client_id,
                user_id=owner_user_id or None,
                org_id=organization_id or None,
                sandbox_id=sandbox_id or None,
                visibility_scope=visibility_scope or "org",
                content=source_content_hash or title,
                source_role="file",
                raw_reference=v2_document_id,
                prev_version_id=predecessor_source_id or None,
                lifecycle_status="preparing" if import_id is not None else "active",
            ),
        )
    except Exception:
        db.execute(
            """
            DELETE FROM documents
             WHERE id = ? AND client_id = ?
               AND NOT EXISTS (
                   SELECT 1 FROM v2_documents WHERE document_id = documents.id
               )
            """,
            (document_id, client_id),
        )
        raise
    registered_source = db.fetchone(
        "SELECT content_hash FROM source_registry WHERE source_id=?",
        (source_registry_id,),
    )
    if registered_source is None or not str(registered_source["content_hash"] or "").strip():
        raise RuntimeError("file import source content hash receipt missing")
    source_registry_content_hash = str(registered_source["content_hash"])

    # ★ V2.3 PULL · 云端复用检查 (在 OCR + LLM 之前)
    # 算文件 binary SHA-256 → 查云端 team_documents → 命中直接用 cloud markdown 重建 sections, 跳过 OCR/LLM 30-60s
    # 任何失败 (网络/超时/未命中/没传 cloud_request) 都静默走原 extract 流程
    cloud_reuse_hit = False
    cloud_reuse_doc: dict[str, Any] | None = None
    file_bytes_hash = source_content_hash
    if (
        pre_extracted_document is None
        and organization_id
        and sandbox_id
        and cloud_instance_id
        and cloud_request is not None
        and not skip_family_dedup
    ):
        if file_bytes_hash:
            try:
                query = urlencode(
                    {
                        "organizationId": organization_id,
                        "sandboxId": sandbox_id,
                        "cloudInstanceId": cloud_instance_id,
                        "query": file_bytes_hash,
                    }
                )
                cloud_response = cloud_request(
                    "GET",
                    f"/api/v1/data-center/search?{query}",
                    timeout=2.5,
                )
                cloud_reuse_doc = _select_team_cloud_reuse_document(
                    cloud_response,
                    expected_file_content_hash=file_bytes_hash,
                )
            except Exception as exc:
                # 静默降级: 云端不可用 / 超时 / 404 / 鉴权失败都走本地 OCR
                logger.info(
                    "v2 cloud reuse check failed (fallback to OCR) · client=%s hash=%s: %s",
                    client_id, file_bytes_hash[:12], type(exc).__name__,
                )
                cloud_reuse_doc = None
    if pre_extracted_document is not None:
        extracted = pre_extracted_document
        text, sections = extracted.text, extracted.sections
        extraction_metadata = extracted.metadata
    elif isinstance(cloud_reuse_doc, dict) and cloud_reuse_doc.get("markdownContent"):
        # 云端命中 — 直接用云端 markdown 重建 sections
        cloud_md = str(cloud_reuse_doc.get("markdownContent") or "")
        text = cloud_md
        sections = _canonical_sections(cloud_md)
        extraction_metadata = ExtractionMetadata(parse_status="ready")
        # 构造 stub ExtractedDocument 让后续依赖 extracted.* 的代码 (line 2642 structured_sheets) 不挂.
        # cloud 复用走的是 markdown, 没 xlsx structured_sheets, 给空 list 即可.
        extracted = ExtractedDocument(
            text=text,
            sections=sections,
            metadata=extraction_metadata,
            structured_sheets=[],
        )
        cloud_reuse_hit = True
        logger.info(
            "✓ v2 cloud reuse HIT · client=%s hash=%s file_name=%s md_len=%d sections=%d (skipped OCR/LLM)",
            client_id, file_bytes_hash[:12], title, len(cloud_md), len(sections),
        )
    else:
        # 没命中 — 走原 extract 流程
        try:
            extracted = extract_document_with_metadata(
                source_path,
                title=title,
                ai_service=ai_service,
                ocr_start_page=ocr_start_page,
                ocr_max_pages=ocr_max_pages,
                ocr_batch_size=ocr_batch_size,
                ocr_continue_to_end=ocr_continue_to_end,
                force_ocr=force_ocr,
                ocr_progress_callback=ocr_progress_callback,
            )
        except BaseException:
            # 提取发生在原件之外；失败只撤销本次占位与未被引用的来源回执，
            # 原始用户文件始终保留，重启后不会出现可搜索孤儿。
            from app.services.source_envelope import discard_unreferenced_source_envelope

            discard_unreferenced_source_envelope(db, source_registry_id)
            db.execute(
                """
                DELETE FROM documents
                 WHERE id = ? AND client_id = ?
                   AND NOT EXISTS (
                       SELECT 1 FROM v2_documents WHERE document_id = documents.id
                   )
                """,
                (document_id, client_id),
            )
            raise
        text, sections = extracted.text, extracted.sections
        extraction_metadata = extracted.metadata
    preview_text = build_excerpt(text or fallback_excerpt, title)
    primary_category, secondary_category, confidence = detect_category(title, text or preview_text)
    material_layer, primary_category, secondary_category, confidence = detect_material_profile(
        title,
        text or preview_text,
        primary_category,
        secondary_category,
        confidence,
    )
    # 统一文件夹策略：所有 raw_file 落到「资料库」。primary_category / confidence
    # 仍然计算，作为 v2_documents.visible_category 等字段的元数据保留供检索用。
    display_category = UNIFIED_FOLDER_LABEL
    # Compute dedup identity while the staged original is still present.  A
    # managed import must not move files or publish derivatives before it has
    # passed dedup and committed its activation receipt.
    content_hash = _content_hash(text or preview_text or title, source_path)

    # ★ V2.3 Step 2 · content_hash dedup gate (跨 v2_document_id 同内容判重)
    # 如果当前 client 已有相同 SHA-256 内容的 v2_doc, 复用它不再 INSERT.
    # 这是 UNIQUE INDEX uniq_v2_documents_client_hash 配套的应用层早返回, 让重复导入
    # 立刻命中 "已存在" 而不是触发 IntegrityError.
    # 触发场景:
    #   · 用户多次导入同份 PDF
    #   · 系统反复 regenerate 同份 client_overview / 跨 sync 收到同 hash
    if content_hash and not skip_family_dedup:
        existing_hash_v2 = db.fetchone(
            """
            SELECT vd.id, vd.document_id, vd.file_name FROM v2_documents vd
            JOIN documents d ON d.id = vd.document_id AND d.client_id = vd.client_id
            WHERE vd.client_id = ? AND vd.content_hash = ? AND vd.id != ?
              AND COALESCE(vd.lifecycle_status, 'active') = 'active'
              AND COALESCE(vd.is_searchable, 1) = 1
              AND COALESCE(d.lifecycle_status, 'active') = 'active'
              AND COALESCE(d.is_searchable, 1) = 1
              AND COALESCE(d.owner_user_id, '') != ''
              AND COALESCE(vd.owner_user_id, '') = d.owner_user_id
              AND COALESCE(vd.organization_id, '') = COALESCE(d.organization_id, '')
              AND (? = '' OR d.owner_user_id = ?)
              AND EXISTS (
                SELECT 1 FROM source_registry sr
                WHERE sr.client_id = vd.client_id
                  AND sr.status = 'active'
                  AND COALESCE(sr.user_id, '') = d.owner_user_id
                  AND COALESCE(sr.source_owner, '') = d.owner_user_id
                  AND COALESCE(sr.org_id, '') = COALESCE(d.organization_id, '')
                  AND sr.raw_reference IN (
                    vd.id,
                    vd.document_id,
                    vd.original_path,
                    vd.managed_path,
                    vd.document_family_id,
                    vd.origin_id
                  )
              )
            ORDER BY vd.imported_at ASC LIMIT 1
            """,
            (client_id, content_hash, v2_document_id, owner_user_id, owner_user_id),
        )
        if existing_hash_v2:
            kept_v2_id = str(existing_hash_v2["id"])
            kept_doc_id = str(existing_hash_v2["document_id"])
            kept_name = str(existing_hash_v2["file_name"] or title)
            logger.info(
                "v2_documents content_hash dedup hit · client=%s hash=%s reuse=%s "
                "skip new v2_doc=%s",
                client_id, content_hash[:12], kept_v2_id, v2_document_id,
            )
            # 当前 document 行已 INSERT 到 documents 表, 但 v2_doc 不再新建 → 清理 documents 行,
            # 避免一个 doc row 没有对应 v2_doc.
            from app.services import trash_can as _trash_can
            try:
                _trash_can.trash_file(
                    db, data_dir,
                    source_path=source_path,
                    client_id=client_id,
                    original_document_id=document_id,
                    original_title=title,
                    reason="dedup_content_hash",
                )
            except Exception:
                logger.warning("trash_file dedup failed (continue)", exc_info=True)
            db.execute("DELETE FROM documents WHERE id = ?", (document_id,))
            # 本次重复导入没有形成新的权威文档，必须同步撤销刚登记的来源信封；
            # 否则一次次重导会在来源主干留下无法回到任何资料名片的孤儿回执。
            from app.services.source_envelope import discard_unreferenced_source_envelope

            discard_unreferenced_source_envelope(db, source_registry_id)
            # 返回 dedup 信号, 跟 family_id dedup 同格式让上游统一处理
            return {
                "knowledge_document_id": "",
                "legacy_knowledge_document_id": "",
                "title": kept_name,
                "current_human_path": "",
                "compat_card_path": "",
                "markdown_path": "",
                "primary_category": UNIFIED_FOLDER_LABEL,
                "secondary_category": "",
                "short_summary": "",
                "summary": "",
                "classification_confidence": 1.0,
                "material_layer": "",
                "needs_review": False,
                "dedup_skipped": True,
                "dedup_kept_document_id": kept_doc_id,
                "dedup_reason": "content_hash",
            }

    existing_materialization = None
    if replace_existing_materialization:
        existing_materialization = db.fetchone(
            """
            SELECT vd.managed_path, vd.markdown_path, vd.file_name
              FROM v2_documents vd
             WHERE vd.id=? AND vd.client_id=? AND vd.document_id=?
            """,
            (v2_document_id, client_id, document_id),
        )
        if existing_materialization is None:
            raise RuntimeError("stable document overwrite projection is missing")

    if import_id is not None:
        final_managed_path = _planned_workspace_path(
            data_dir, client_id, source_path, display_category, document_id
        )
        managed_path = source_path
        compat_card_path = _compat_card_path(
            data_dir, client_id, document_id, title
        )
        markdown_path = _markdown_derivative_path(
            data_dir, client_id, document_id, title
        )
        markdown_content = _render_markdown_derivative(
            title,
            sections,
            text or preview_text or fallback_excerpt,
        )
    elif replace_existing_materialization:
        managed_path = Path(str(existing_materialization["managed_path"] or "")).resolve()
        markdown_path = Path(str(existing_materialization["markdown_path"] or "")).resolve()
        existing_file_name = str(existing_materialization["file_name"] or title)
        if not str(managed_path) or not str(markdown_path):
            raise RuntimeError("stable document overwrite paths are incomplete")
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        if source_path.resolve() != managed_path:
            shutil.copy2(source_path, managed_path)
        final_managed_path = managed_path
        compat_card_path = _compat_card_path(
            data_dir, client_id, document_id, existing_file_name
        )
        _write_managed_text_atomically(
            compat_card_path,
            _render_compat_card_markdown(
                title, primary_category, preview_text, sections
            ),
        )
        markdown_content = _render_markdown_derivative(
            title, sections, text or preview_text or fallback_excerpt
        )
        _write_managed_text_atomically(markdown_path, markdown_content)
    else:
        managed_path = _copy_into_workspace(
            data_dir, client_id, source_path, display_category, document_id
        )
        final_managed_path = managed_path
        compat_card_path = _write_compat_card_markdown(
            data_dir,
            client_id,
            document_id,
            title,
            primary_category,
            preview_text,
            sections,
        )
        markdown_path, markdown_content = _write_markdown_derivative(
            data_dir,
            client_id,
            document_id,
            title,
            sections,
            text or preview_text or fallback_excerpt,
        )

    # Generated deliverables deliberately skip title-family dedup because every
    # click publishes an independent user-visible file.  Giving those files the
    # same normalized file_import family anyway is unsafe: deleting one member
    # resolves the whole family and revokes every sibling source while moving
    # only the selected file.  Bind each generated deliverable to its stable
    # document id instead; ordinary imports keep their title/version family.
    document_origin_type = source if skip_family_dedup else "file_import"
    document_family_id = derive_document_family_id(
        title=title,
        content_hash=content_hash,
        origin_type=document_origin_type,
        origin_id=document_id,
    )
    canonical_kind = "raw_file"
    origin_type = document_origin_type
    origin_id = document_id
    content_search_eligible = 0 if _is_ingestion_noise_document(title, text or preview_text) else 1
    content_search_reason = (
        "ingestion_noise"
        if content_search_eligible == 0
        else "parsed_authoritative_content"
    )
    # A managed import only prepares projections here.  Nothing becomes
    # queryable until the activation receipt, source lifecycle and all three
    # document projections commit together in the caller's final transaction.
    projection_lifecycle_status = "preparing" if import_id is not None else "active"
    knowledge_lifecycle_status = "preparing" if import_id is not None else "current"
    is_searchable = content_search_eligible if import_id is None else 0
    parse_status = extraction_metadata.parse_status if text and sections else "failed"
    if parse_status not in SEARCHABLE_PARSE_STATUSES:
        parse_status = "ready" if text and sections else "failed"
    parse_error = None if parse_status == "ready" else (extraction_metadata.parse_error or "未能解析出可用正文")
    doc_tokens = tokenize(f"{title}\n{primary_category}\n{text[:2400] if text else preview_text}")
    heading_tokens = tokenize(" ".join(section["title"] for section in sections[:24]))
    doc_index_text = " ".join(dict.fromkeys([*doc_tokens, *heading_tokens]))
    section_count = len(sections)
    chunk_count = 0
    authoritative_source_path = (
        managed_path if replace_existing_materialization else source_path
    )
    legacy_knowledge_document_id = _sync_legacy_knowledge_document(
        db,
        client_id=client_id,
        import_id=import_id,
        document_id=document_id,
        source_path=authoritative_source_path,
        original_source_path=original_source_path or source_path,
        managed_path=managed_path,
        kind=kind,
        primary_category=primary_category,
        secondary_category=secondary_category,
        human_folder_category=display_category,
        confidence=confidence,
        parse_status=parse_status,
        content_hash=content_hash,
        created_at=created_at,
        lifecycle_status=knowledge_lifecycle_status,
    )
    if replace_existing_materialization:
        db.execute(
            """
            UPDATE knowledge_documents
               SET version_number=CASE
                       WHEN COALESCE(version_number, 0) < 1 THEN 2
                       ELSE version_number + 1
                   END,
                   updated_at=?
             WHERE id=? AND client_id=? AND document_id=?
            """,
            (
                now_iso(),
                legacy_knowledge_document_id,
                client_id,
                document_id,
            ),
        )

    _remove_existing_v2_rows(db, v2_document_id)
    existing = db.fetchone("SELECT id FROM v2_documents WHERE id = ?", (v2_document_id,))
    payload = (
        v2_document_id,
        client_id,
        document_id,
        str(authoritative_source_path),
        str(managed_path),
        str(markdown_path),
        safe_filename(title),
        kind,
        material_layer,
        display_category,
        secondary_category,
        parse_status,
        parse_error,
        preview_text,
        doc_index_text,
        content_hash,
        confidence,
        document_family_id,
        canonical_kind,
        origin_type,
        origin_id,
        is_searchable,
        created_at,
        now_iso(),
    )
    if existing:
        db.execute(
            """
            UPDATE v2_documents
            SET client_id = ?, document_id = ?, original_path = ?, managed_path = ?, markdown_path = ?, file_name = ?, kind = ?,
                material_layer = ?, visible_category = ?, secondary_category = ?, parse_status = ?, parse_error = ?,
                preview_text = ?, doc_index_text = ?, content_hash = ?, classification_confidence = ?,
                document_family_id = ?, canonical_kind = ?, origin_type = ?, origin_id = ?, is_searchable = ?,
                imported_at = ?, updated_at = ?
            WHERE id = ?
            """,
            payload[1:] + (v2_document_id,),
        )
    else:
        db.execute(
            """
            INSERT INTO v2_documents(
                id, client_id, document_id, original_path, managed_path, markdown_path, file_name, kind, material_layer, visible_category,
                secondary_category, parse_status, parse_error, preview_text, doc_index_text, content_hash,
                classification_confidence, document_family_id, canonical_kind, origin_type, origin_id, is_searchable, imported_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            payload,
        )

    db.execute(
        """
        UPDATE v2_documents
        SET lifecycle_status = ?, content_search_eligible = ?, content_search_reason = ?
        WHERE id = ?
        """,
        (
            projection_lifecycle_status,
            content_search_eligible,
            content_search_reason,
            v2_document_id,
        ),
    )

    db.execute(
        "UPDATE v2_documents SET markdown_content = ? WHERE id = ?",
        (markdown_content if parse_status in SEARCHABLE_PARSE_STATUSES else "", v2_document_id),
    )

    # V2.3 Step 1 · 补充 organization/owner/department/visibility 字段 (团队共享必填)
    # INSERT 语句的 24 字段没含这些, 是 _ensure_column 后续加的. 这里用 UPDATE 补.
    # 必须有可信 owner 才能建立共享血缘。组织 id 可为空，但只代表显式本地沙箱；
    # 老调用方既不传组织也不传 owner 时继续 fail-closed，不伪造来源。
    if owner_user_id:
        import json as _json
        dept_ids_json = _json.dumps([department_id]) if department_id else "[]"
        db.execute(
            """
            UPDATE v2_documents
            SET organization_id = ?, owner_user_id = ?, department_id = ?,
                department_ids_json = ?, visibility_scope = ?
            WHERE id = ?
            """,
            (
                organization_id, owner_user_id or "", department_id or "",
                dept_ids_json, visibility_scope or "project_public",
                v2_document_id,
            ),
        )
        db.execute(
            """
            UPDATE documents
            SET organization_id = ?, owner_user_id = ?, department_id = ?,
                department_ids_json = ?, visibility_scope = ?
            WHERE id = ? AND client_id = ?
            """,
            (
                organization_id, owner_user_id or "", department_id or "",
                dept_ids_json, visibility_scope or "project_public",
                document_id, client_id,
            ),
        )

    db.execute(
        """
        UPDATE documents
        SET title = ?, path = ?, original_source_path = ?, kind = ?, source = ?, excerpt = ?, tags_json = ?,
            document_family_id = ?, canonical_kind = ?, origin_type = ?, origin_id = ?, is_searchable = ?,
            lifecycle_status = ?, content_search_eligible = ?, content_search_reason = ?
        WHERE id = ?
        """,
        (
            safe_filename(title),
            str(managed_path),
            str(original_source_path or source_path),
            kind,
            source,
            preview_text,
            to_json([kind, primary_category, secondary_category, V2_PIPELINE_VERSION]),
            document_family_id,
            canonical_kind,
            origin_type,
            origin_id,
            is_searchable,
            projection_lifecycle_status,
            content_search_eligible,
            content_search_reason,
            document_id,
        ),
    )

    if parse_status in SEARCHABLE_PARSE_STATUSES:
        for section_index, section in enumerate(sections):
            section_text = normalize_text(section["text"])
            if not section_text:
                continue
            section_id = f"v2sec_{document_id}_{section_index}"
            section_title = section["title"][:120] if section["title"] else "正文"
            section_tokens = " ".join(tokenize(f"{section_title}\n{section_text[:2400]}"))
            db.execute(
                """
                INSERT INTO v2_sections(
                    id, v2_document_id, section_index, title, content, searchable_text, char_count, created_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (section_id, v2_document_id, section_index, section_title, section_text, section_tokens, len(section_text), created_at),
            )
            for chunk_index, chunk in enumerate(build_chunks(section_text, section_title)):
                chunk_id = f"v2chunk_{document_id}_{section_index}_{chunk_index}"
                db.execute(
                    """
                    INSERT INTO v2_chunks(
                        id, v2_document_id, v2_section_id, chunk_index, section_label, content, searchable_text, char_count, created_at
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chunk_id,
                        v2_document_id,
                        section_id,
                        chunk_index,
                        chunk["sectionLabel"],
                        chunk["content"],
                        chunk["tokenText"],
                        chunk["charCount"],
                        created_at,
                    ),
                )
                chunk_count += 1
                # 迭代 2：规则层实体抽取（不阻塞、不调用 LLM）。
                # 失败只记日志不打断入库——下次 backfill 会补上。
                # Managed imports are still invisible preparation rows here.
                # Entity and relation tables are public client projections and
                # have no useful preparing representation, so publish them only
                # from the post-commit activation outbox.  The legacy direct
                # route keeps its historical synchronous behavior.
                if import_id is None:
                    try:
                        from app.services.entity_extractor import extract_entities_from_chunk
                        from app.services.entity_store import persist_chunk_entities

                        # 不能复用外层 `extracted` 变量名 —— 外层 line 1808 的 `extracted`
                        # 是 extract_document_with_metadata 返回的对象，line 2105 还要读它的
                        # .structured_sheets；这里覆盖会让外层挂在 AttributeError。
                        chunk_entities = extract_entities_from_chunk(chunk["content"])
                        if chunk_entities:
                            persist_chunk_entities(
                                db.conn,
                                client_id=client_id,
                                v2_document_id=v2_document_id,
                                v2_chunk_id=chunk_id,
                                extracted=chunk_entities,
                                now=created_at,
                            )
                    except Exception:
                        logger.exception(
                            "entity extraction failed for chunk %s (doc=%s)",
                            chunk_id,
                            document_id,
                        )
                # 迭代 4：chunk 语义分类（规则层，不阻塞）
                try:
                    from app.services.semantic_classifier import classify_chunk_semantic

                    semantic = classify_chunk_semantic(chunk["content"])
                    db.execute(
                        "UPDATE v2_chunks SET semantic_type = ?, semantic_confidence = ? WHERE id = ?",
                        (semantic.semantic_type, semantic.confidence, chunk_id),
                    )
                except Exception:
                    logger.exception(
                        "semantic classification failed for chunk %s (doc=%s)",
                        chunk_id,
                        document_id,
                    )
                # 迭代 5：关系三元组抽取（规则层）。
                # 依赖实体已经入库（同一 chunk 内 entity 在前面已 persist）。
                if import_id is None:
                    try:
                        from app.services.relation_extractor import extract_relations_from_chunk
                        from app.services.relation_store import persist_chunk_relations

                        relations = extract_relations_from_chunk(chunk["content"])
                        if relations:
                            persist_chunk_relations(
                                db.conn,
                                client_id=client_id,
                                v2_document_id=v2_document_id,
                                v2_chunk_id=chunk_id,
                                extracted=relations,
                                now=created_at,
                            )
                    except Exception:
                        logger.exception(
                            "relation extraction failed for chunk %s (doc=%s)",
                            chunk_id,
                            document_id,
                        )
                # 迭代 6：原子事实 + 矛盾检测（同 client 同 subject+attribute
                # 不同 value → 自动 detect 并写入 fact_contradictions）
                if import_id is None:
                    try:
                        from app.services.contradiction_detector import persist_chunk_facts
                        from app.services.fact_extractor import extract_facts_from_chunk

                        facts = extract_facts_from_chunk(chunk["content"])
                        if facts:
                            persist_chunk_facts(
                                db.conn,
                                client_id=client_id,
                                v2_document_id=v2_document_id,
                                v2_chunk_id=chunk_id,
                                facts=facts,
                                now=created_at,
                            )
                    except Exception:
                        logger.exception(
                            "fact extraction / contradiction detection failed for chunk %s (doc=%s)",
                            chunk_id,
                            document_id,
                        )

    db.execute(
        """
        UPDATE v2_documents
        SET section_count = ?, chunk_count = ?, updated_at = ?
        WHERE id = ?
        """,
        (section_count, chunk_count, now_iso(), v2_document_id),
    )
    # Phase 1：把 xlsx 的 ParsedSheet 写到 structured_tables 表
    if extracted.structured_sheets:
        try:
            from app.services.structured_table_store import upsert_table_from_parsed_sheet

            for sheet_index, parsed_sheet in enumerate(extracted.structured_sheets):
                upsert_table_from_parsed_sheet(
                    db.conn,
                    client_id=client_id,
                    v2_document_id=v2_document_id,
                    knowledge_document_id=None,  # 这一步 knowledge_documents 行还没建
                    sheet_index=sheet_index,
                    parsed=parsed_sheet,
                    activation_state="preparing" if import_id is not None else "active",
                    now=created_at,
                )
        except Exception:
            logger.exception(
                "structured_tables upsert failed for %s (doc=%s)",
                title,
                document_id,
            )
    if import_id is None:
        refresh_client_folder_counts(db, client_id)

    prepared_result = {
        "knowledge_document_id": v2_document_id,
        "legacy_knowledge_document_id": legacy_knowledge_document_id,
        "title": safe_filename(title),
        "current_human_path": str(managed_path),
        "final_managed_path": str(final_managed_path),
        "compat_card_path": str(compat_card_path),
        "markdown_path": str(markdown_path),
        "primary_category": primary_category,
        "secondary_category": secondary_category,
        "short_summary": preview_text,
        "summary": preview_text,
        "classification_confidence": confidence,
        "material_layer": material_layer,
        "needs_review": parse_status != "ready",
        "parse_status": parse_status,
        "parse_error": parse_error,
        "ocr_metadata": {
            "totalPages": extraction_metadata.total_pages,
            "attemptedPages": extraction_metadata.attempted_pages,
            "succeededPages": extraction_metadata.succeeded_pages,
            "failedPages": extraction_metadata.failed_pages,
            "pageLimit": extraction_metadata.ocr_page_limit,
            "batchSize": extraction_metadata.ocr_batch_size,
            "partial": extraction_metadata.partial,
        },
        "chunk_count": chunk_count,
        "raw_text": text,
        "source_registry_id": source_registry_id,
        "source_content_hash": source_registry_content_hash,
        "raw_file_hash": source_content_hash,
        "cloud_reuse_hit": cloud_reuse_hit,
        "content_search_eligible": content_search_eligible,
        "content_search_reason": content_search_reason,
        "predecessor_source_id": predecessor_source_id,
        "supersede_predecessor_source_id": (
            predecessor_source_id
            if predecessor_source_id and predecessor_source_status == "active"
            else ""
        ),
    }
    # Imported documents are only prepared here.  Every business-visible
    # derivative branch is published from the durable activation outbox after
    # the exact source/version receipt commits.  Direct legacy callers retain
    # their previous synchronous behavior until they are routed through the
    # same activation contract.
    if import_id is not None:
        return prepared_result

    # 直接创建资料不伪装成导入批次。只有主文件、可读正文、稳定知识版本和
    # active 来源全部完成后才发布最终回执；中途崩溃只会留下 fail-closed 投影。
    if (
        parse_status in SEARCHABLE_PARSE_STATUSES
        and content_search_eligible == 1
        and chunk_count > 0
    ):
        if replace_existing_materialization:
            if not predecessor_source_id or predecessor_source_status != "active":
                raise RuntimeError(
                    "stable document overwrite predecessor is not active"
                )
            from app.services.source_registry_store import (
                supersede_version_in_transaction,
            )

            supersede_version_in_transaction(
                db.conn,
                predecessor_source_id,
                source_registry_id,
            )
        from app.services.document_materialization_receipts import (
            publish_document_materialization_receipt,
        )

        materialization_receipt = publish_document_materialization_receipt(
            db,
            materialization_kind="direct",
            client_id=client_id,
            document_id=document_id,
            v2_document_id=v2_document_id,
            knowledge_document_id=legacy_knowledge_document_id,
            source_registry_id=source_registry_id,
            published_path=Path(markdown_path),
            operation_id=f"direct:{document_id}",
            now=now_iso(),
        )
        prepared_result["materialization_receipt_id"] = materialization_receipt[
            "receiptId"
        ]

    # Phase 2：根据文档 kind 自动派发本地推理任务（如 pptx → per-slide visual_ocr）
    # 不阻塞导入主流程；任何异常吞掉只打日志
    try:
        from app.services.task_runners.router import route_document_for_local_inference

        route_result = route_document_for_local_inference(db, v2_document_id)
        if route_result.get("enqueued"):
            logger.info(
                "[router] doc=%s kind=%s enqueued=%d",
                v2_document_id,
                route_result.get("kind"),
                route_result.get("enqueued"),
            )
    except Exception:
        logger.exception("router 派发失败 (doc=%s)", v2_document_id)

    # --- 即时写入 master_index，让文档上传后立即可被检索 ---
    try:
        from app.services.knowledge_base import upsert_master_index_record

        surrogate_id = f"ks_instant_{document_id}"
        searchable = doc_index_text or preview_text or title
        retrieval_text = preview_text or fallback_excerpt or ""
        # 先创建轻量 surrogate 记录（满足外键约束）
        existing_surrogate = db.fetchone("SELECT id FROM knowledge_surrogates WHERE id = ?", (surrogate_id,))
        if not existing_surrogate:
            db.execute(
                """INSERT OR IGNORE INTO knowledge_surrogates(
                    id, knowledge_document_id, client_id, source_type, title, folder_category,
                    surrogate_md_path, overview_summary, retrieval_summary, document_role,
                    core_questions_json, query_hints_json, distinct_findings_json, entities_json,
                    time_markers_json, source_links_json, created_at, updated_at
                ) VALUES(?, ?, ?, 'v2_instant', ?, ?, ?, ?, ?, ?, '[]', '[]', '[]', '[]', '[]', '[]', ?, ?)""",
                (surrogate_id, legacy_knowledge_document_id or v2_document_id, client_id, safe_filename(title), primary_category,
                 str(compat_card_path), retrieval_text[:300], retrieval_text,
                 material_layer or kind, created_at, created_at),
            )
        upsert_master_index_record(
            db,
            data_dir=data_dir,
            entry_id=v2_document_id,
            client_id=client_id,
            surrogate_id=surrogate_id,
            title=safe_filename(title),
            folder_category=primary_category,
            document_role=material_layer or kind,
            retrieval_summary=retrieval_text,
            searchable_text=searchable,
            source_path=str(managed_path),
            surrogate_md_path=str(compat_card_path),
            timestamp=created_at,
            sync_after=True,
        )
    except Exception:
        pass  # master_index 写入失败不应阻塞文档入库

    # ─────────────────────────────────────────────────────────────────────
    # Stage B：知识扇出（Karpathy LLM Wiki #3「一资料更新影响 10-15 页面」落地）
    # 每个扇出都包在 try/except 里，失败只 log 不阻塞主 ingest 流程。
    # ─────────────────────────────────────────────────────────────────────
    try:
        n_event_lines = fanout_document_to_event_lines(
            db,
            client_id=client_id,
            v2_document_id=v2_document_id,
            document_id=document_id,
            file_name=safe_filename(title),
            created_at=created_at,
            viewer_user_id=owner_user_id,
        )
        if n_event_lines > 0:
            logger.info(
                "[fanout] document=%s 关联到 %d 条 event_line",
                v2_document_id,
                n_event_lines,
            )
    except Exception:
        logger.exception("fanout_document_to_event_lines 失败 (doc=%s)", v2_document_id)

    # Stage B 扇出 #3：strategic_thought 刷新标记（含信号门槛检测）
    try:
        flagged = fanout_document_to_strategic_thoughts(
            db,
            client_id=client_id,
            v2_document_id=v2_document_id,
            file_name=safe_filename(title),
        )
        if flagged:
            logger.info("[fanout] document=%s flagged strategic_thoughts.refresh_pending", v2_document_id)
    except Exception:
        logger.exception("fanout_document_to_strategic_thoughts 失败 (doc=%s)", v2_document_id)

    # Stage B 扇出 #4：矛盾 → judgment 影响标记（纯 SQL）
    try:
        n_judgments = fanout_contradictions_to_judgment_impact(
            db,
            client_id=client_id,
            v2_document_id=v2_document_id,
        )
        if n_judgments > 0:
            logger.info("[fanout] document=%s 触发 %d 个 judgment 需要重新评估", v2_document_id, n_judgments)
    except Exception:
        logger.exception("fanout_contradictions_to_judgment_impact 失败 (doc=%s)", v2_document_id)

    # Stage B 扇出 #7：深度资料 → 客户画像复审标记（纯 SQL）
    try:
        flagged_profile = fanout_document_to_client_profile(
            db,
            client_id=client_id,
            v2_document_id=v2_document_id,
            file_name=safe_filename(title),
            chunk_count=chunk_count,
            visible_category=primary_category or "",
        )
        if flagged_profile:
            logger.info("[fanout] document=%s 标记 client=%s 画像需要复审", v2_document_id, client_id)
    except Exception:
        logger.exception("fanout_document_to_client_profile 失败 (doc=%s)", v2_document_id)

    # Stage B 扇出 #9 (P0.5)：新资料 → glossary_attributes 候选 (status=pending, 等人审)
    # 字典里没 term 就跳过 (extractor 会返回 ok=False reason='字典为空')
    # 链路：(若字典稀疏) Stage 1 自动抽 terms 落库 → Stage 3 抽 attributes 落库 pending
    # AI 调用走主线（不长，但若失败 try/except 吞掉不阻塞）
    if ai_service is not None and client_id:
        # P-A.1: 字典稀疏 + atomic_facts 已积累 → 后台自动跑 Stage 1 抽 terms 入库
        # 避免每次 ingest 都重跑：客户已有 ≥10 term 或 atomic_facts < 阈值时跳过
        try:
            glossary_count = int(db.scalar(
                "SELECT COUNT(*) AS n FROM client_glossary WHERE client_id = ?",
                (client_id,),
            ) or 0)
            atomic_count = int(db.scalar(
                "SELECT COUNT(*) AS n FROM atomic_facts WHERE client_id = ? AND status = 'active'",
                (client_id,),
            ) or 0)
            if glossary_count < 10 and atomic_count >= 10:
                # 异步线程跑，不阻塞 ingest 返回
                import threading
                def _bg_glossary_generation() -> None:
                    try:
                        from app.services.glossary_candidate_generator import generate_glossary_candidates
                        gen_result = generate_glossary_candidates(
                            db, ai_service, client_id, persist=True,
                        )
                        logger.info(
                            "[fanout] auto Stage1 client=%s status=%s persisted=%d/%d",
                            client_id,
                            gen_result.get("status"),
                            gen_result.get("persisted", 0),
                            gen_result.get("termCount", 0),
                        )
                        # Stage 1 完成后立刻触发 Stage 3 抽属性
                        try:
                            from app.services.glossary_attribute_extractor import extract_candidates as _attr_extract
                            _attr_extract(db, ai_service, client_id)
                        except Exception:
                            logger.exception("[fanout] auto Stage3 after Stage1 failed")
                    except Exception:
                        logger.exception("[fanout] auto glossary Stage1 failed (client=%s)", client_id)
                threading.Thread(
                    target=_bg_glossary_generation,
                    daemon=True,
                    name=f"glossary-stage1-{client_id}",
                ).start()
        except Exception:
            logger.exception("[fanout] auto glossary stage1 check failed (doc=%s)", v2_document_id)

        # Stage 3: 字典属性抽取（字典已有 term 时立刻跑；空时 extractor 会 skip）
        try:
            from app.services.glossary_attribute_extractor import extract_candidates
            attr_result = extract_candidates(db, ai_service, client_id)
            if attr_result.get("ok"):
                logger.info(
                    "[fanout] document=%s 扫出 %d 条 glossary_attribute 候选 (跳过 %d 条)",
                    v2_document_id, attr_result.get("inserted", 0), attr_result.get("skipped", 0),
                )
            else:
                logger.debug(
                    "[fanout] glossary_attribute 抽取跳过: %s", attr_result.get("reason", "")
                )
        except Exception:
            logger.exception("fanout glossary_attribute_extractor 失败 (doc=%s)", v2_document_id)

        # Stage B 扇出 #9.5: portrait build 已迁到 data_center_broadcast (统一 throttle/dedup).
        # 见本函数末尾的 fanout#11 (broadcast_data_changed).

    # ─────────────────────────────────────────────────────────────────────
    # fanout#10 · narrative 待重生标记
    # ingest 完一份资料 → 战略陪伴 6 维叙事会过期, 标 stale 让前端打开页面时自动重生.
    # 仅写本地 db (narrative 本身在云端, 但 stale 标记本地维护避免每次都查云端).
    # ─────────────────────────────────────────────────────────────────────
    try:
        from datetime import datetime, timezone
        db.execute(
            """
            INSERT INTO narrative_stale_signals (client_id, marked_at, last_doc_title, reason)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(client_id) DO UPDATE SET
                marked_at = excluded.marked_at,
                last_doc_title = excluded.last_doc_title,
                reason = excluded.reason
            """,
            (
                client_id,
                datetime.now(timezone.utc).isoformat(),
                str(title)[:200],
                "document_ingested",
            ),
        )
    except Exception:
        logger.exception("[fanout#10] narrative_stale_signals upsert failed (client=%s)", client_id)

    # ─────────────────────────────────────────────────────────────────────
    # fanout#11 · 数据中心统一 broadcast 钩子
    # ingest 完一份资料 → 通知所有下游 collector / re-aggregator 更新:
    #   - 入队 analysis_job (worker 跑 projection → evidence_cards)
    #   - 标 narrative_stale_signals (前端进 narrative tab 自动 regenerate)
    #   - 后台跑 portrait_build + narrative regenerate (throttle)
    # ─────────────────────────────────────────────────────────────────────
    try:
        from app.services.data_center_broadcast import broadcast_data_changed
        broadcast_data_changed(
            db,
            broadcast_ai_service
            if broadcast_ai_service is not None
            else ai_service,
            dispatcher=background_work_dispatcher,
            client_id=client_id,
            scope="document_ingest",
            input_version=f"v2_document:{v2_document_id}",
            idempotency_key=f"document_ingest:{v2_document_id}",
        )
    except Exception:
        logger.exception("[fanout#11] broadcast failed (client=%s)", client_id)

    return prepared_result


def _stable_canonical_document_id(client_id: str, origin_type: str, origin_id: str) -> str:
    digest = hashlib.sha256(f"{client_id}:{origin_type}:{origin_id}".encode("utf-8")).hexdigest()[:20]
    return f"sysdoc_{digest}"


def fanout_contradictions_to_judgment_impact(
    db: Database,
    client_id: str,
    v2_document_id: str,
) -> int:
    """Stage B 扇出 #4：本次 ingest 新产生的事实矛盾，反向影响已有 confirmed judgment。

    Karpathy 启示 #10「矛盾是资产」的真实落地 —— 当一份新资料让事实打架时，
    已采纳的 confirmed judgment 标 needs_reevaluation=1，提示用户「知识结构变了，
    建议复查」。

    简化策略：因为 judgment_versions.evidence_ids_json 引用的是 evidence_cards.id
    （不是 atomic_facts.id），跨表精确匹配复杂；改为：只要本次 ingest 产生了任何
    与该客户相关的新矛盾，**所有** confirmed judgment 都标记复查。误报率可控，
    且产品语义清晰（任何矛盾都是"该 client 知识基础有变化"的信号）。
    """
    if not v2_document_id or not client_id:
        return 0

    # 找本次 ingest 产生的新 facts
    new_fact_rows = db.fetchall(
        "SELECT id FROM atomic_facts WHERE source_v2_document_id = ? AND status='active'",
        (v2_document_id,),
    )
    new_fact_ids = {str(r["id"]) for r in new_fact_rows}
    if not new_fact_ids:
        return 0

    # 看本次 ingest 的 facts 是否引发了矛盾
    placeholders = ",".join("?" for _ in new_fact_ids)
    contra_rows = db.fetchall(
        f"""
        SELECT COUNT(*) AS n
        FROM fact_contradictions
        WHERE client_id = ? AND review_status = 'pending'
          AND (fact_a_id IN ({placeholders}) OR fact_b_id IN ({placeholders}))
        """,
        (client_id, *new_fact_ids, *new_fact_ids),
    )
    contradiction_count = int(contra_rows[0]["n"] if contra_rows else 0)
    if contradiction_count == 0:
        return 0

    # 该客户所有 confirmed judgments 都标 needs_reevaluation
    judgment_rows = db.fetchall(
        f"""
        SELECT id, topic FROM judgment_versions
        WHERE client_id = ? AND status = 'confirmed'
          AND COALESCE(needs_reevaluation, 0) = 0
          AND {current_judgment_version_predicate('judgment_versions')}
        """,
        (client_id,),
    )
    if not judgment_rows:
        return 0
    now_str = datetime.utcnow().isoformat()
    reason = f"新资料引入 {contradiction_count} 条事实矛盾，建议复查这条判断的证据链"
    impacted = 0
    for r in judgment_rows:
        jid = str(r["id"])
        db.execute(
            """
            UPDATE judgment_versions
            SET needs_reevaluation = 1,
                reevaluation_reason = ?,
                reevaluation_triggered_at = ?
            WHERE id = ?
            """,
            (reason, now_str, jid),
        )
        db.execute(
            """
            INSERT INTO activity_logs(id, actor_name, action, entity_type, entity_id, detail_json, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id("evt"),
                "AI",
                "judgment.needs_reevaluation",
                "judgment_version",
                jid,
                to_json({
                    "v2DocumentId": v2_document_id,
                    "contradictionCount": contradiction_count,
                    "fanoutSource": "stage_b_4_contradiction_to_judgment",
                }),
                now_str,
            ),
        )
        impacted += 1
    return impacted


def fanout_document_to_client_profile(
    db: Database,
    client_id: str,
    v2_document_id: str,
    file_name: str,
    chunk_count: int,
    visible_category: str,
) -> bool:
    """Stage B 扇出 #7：深度资料 ingest 时标记客户画像需要复审。

    保守门槛：
      - chunk_count >= 30（深度资料，资料结构对画像有影响）
      - 或 visible_category 属于核心分类（战略陪伴 / 项目方案 / 组织 DNA 等）
    满足任一即标记 client_strategic_profiles.needs_review=1，让用户在客户档案页看到提示。
    纯 SQL，零 LLM 调用。
    """
    if not v2_document_id or not client_id:
        return False
    is_deep = (chunk_count or 0) >= 30
    is_core_category = (visible_category or "").strip() in {
        "战略陪伴", "项目方案", "项目与业务", "组织 DNA", "组织DNA", "核心资料", "战略资料",
    }
    if not (is_deep or is_core_category):
        return False
    # 确保 client_strategic_profiles 有一行可标
    existing = db.fetchone("SELECT client_id FROM client_strategic_profiles WHERE client_id = ?", (client_id,))
    now_str = datetime.utcnow().isoformat()
    trigger = "深度资料" if is_deep else f"核心分类「{visible_category}」"
    reason = f"AI 检测到「{file_name[:40]}」属于{trigger}（{chunk_count or 0} 段），建议复审客户画像是否需要更新"
    if existing:
        db.execute(
            """
            UPDATE client_strategic_profiles
            SET needs_review = 1,
                review_reason = ?,
                review_triggered_at = ?
            WHERE client_id = ?
            """,
            (reason, now_str, client_id),
        )
    else:
        db.execute(
            """
            INSERT INTO client_strategic_profiles (
                client_id, industry, scale, influence, current_needs, pain_points,
                strategic_value_to_yiyu, decision_chain, updated_at,
                needs_review, review_reason, review_triggered_at
            ) VALUES (?, '', '', '', '', '', '', '', ?, 1, ?, ?)
            """,
            (client_id, now_str, reason, now_str),
        )
    db.execute(
        """
        INSERT INTO activity_logs(id, actor_name, action, entity_type, entity_id, detail_json, created_at)
        VALUES(?, ?, ?, ?, ?, ?, ?)
        """,
        (
            new_id("evt"),
            "AI",
            "client_profile.needs_review",
            "client",
            client_id,
            to_json({
                "v2DocumentId": v2_document_id,
                "fileName": file_name,
                "chunkCount": chunk_count,
                "visibleCategory": visible_category,
                "triggerReason": "deep_document" if is_deep else "core_category",
                "fanoutSource": "stage_b_7_document_to_client_profile",
            }),
            now_str,
        ),
    )
    return True


def fanout_document_to_strategic_thoughts(
    db: Database,
    client_id: str,
    v2_document_id: str,
    file_name: str,
) -> bool:
    """Stage B 扇出 #3：满足门槛时，标记 strategic_thoughts 需要刷新。

    保守策略：要求文档已经被抽出 ≥3 atomic_facts 或 ≥3 entities 才标记，避免空文档触发。
    实际刷新由用户在战略陪伴 tab 打开时（或后续异步任务）真实调用 LLM 完成。
    这一步的价值是「让 AI 留下"这份资料应该被进一步思考"的待办」—— 对应 Karpathy 启示 #3
    的扇出追溯能力。
    """
    if not v2_document_id or not client_id:
        return False
    fact_row = db.fetchone(
        "SELECT COUNT(*) AS n FROM atomic_facts WHERE source_v2_document_id = ? AND status='active'",
        (v2_document_id,),
    )
    facts = int(fact_row["n"] if fact_row else 0)
    entity_row = db.fetchone(
        """
        SELECT COUNT(DISTINCT em.entity_id) AS n
        FROM entity_mentions em
        JOIN v2_chunks c ON c.id = em.v2_chunk_id
        WHERE c.v2_document_id = ?
        """,
        (v2_document_id,),
    )
    entities = int(entity_row["n"] if entity_row else 0)
    if facts < 3 and entities < 3:
        return False
    timestamp = datetime.utcnow().isoformat()
    detail = to_json({
        "triggerSource": "document_ingest",
        "v2DocumentId": v2_document_id,
        "fileName": file_name,
        "factsCount": facts,
        "entitiesCount": entities,
        "fanoutSource": "stage_b_3_document_to_strategic_thought",
    })
    db.execute(
        """
        INSERT INTO activity_logs(id, actor_name, action, entity_type, entity_id, detail_json, created_at)
        VALUES(?, ?, ?, ?, ?, ?, ?)
        """,
        (
            new_id("evt"),
            "AI",
            "strategic_thought.refresh_pending",
            "client",
            client_id,
            detail,
            timestamp,
        ),
    )
    return True


def fanout_document_to_event_lines(
    db: Database,
    client_id: str,
    v2_document_id: str,
    document_id: str,
    file_name: str,
    created_at: str,
    viewer_user_id: str = "",
) -> int:
    """Stage B 扇出 #2：新资料 ingest 后，通过 entity 关联自动建立和 event_lines 的活动联系。

    保守策略：至少 2 个 entity 命中同一 event_line 才触发，避免单点匹配的弱关联。
    产出的 event_line_activities is_key=0、source_type='document_ingest'，等用户在战略陪伴看到后确认。
    """
    if not v2_document_id or not client_id:
        return 0

    lineage = resolve_shared_document_lineage_for_fanout(
        db,
        client_id=client_id,
        v2_document_id=v2_document_id,
        document_id=document_id,
        viewer_user_id=viewer_user_id,
    )
    if lineage is None:
        return 0

    entity_rows = db.fetchall(
        """
        SELECT DISTINCT e.id, e.normalized_name, e.display_name
        FROM entity_mentions em
        JOIN entities e ON e.id = em.entity_id
        JOIN v2_chunks c ON c.id = em.v2_chunk_id
        WHERE c.v2_document_id = ? AND e.client_id = ? AND e.status = 'active'
        """,
        (v2_document_id, client_id),
    )
    if not entity_rows or len(entity_rows) < 2:
        return 0
    entity_names: list[str] = []
    entity_display: dict[str, str] = {}
    for r in entity_rows:
        name = str(r["normalized_name"] or "").strip().lower()
        if name:
            entity_names.append(name)
            entity_display[name] = str(r["display_name"] or name)
    if len(entity_names) < 2:
        return 0

    event_line_rows = db.fetchall(
        """
        SELECT id, name, summary, intent, primary_client_name
        FROM event_lines
        WHERE primary_client_id = ?
          AND sandbox_id = ?
          AND organization_id = ?
          AND visibility_scope = 'project_public'
          AND status = 'active'
        """,
        (client_id, lineage.sandbox_id, lineage.organization_id),
    )

    file_name_lower = (file_name or "").lower()
    inserted = 0
    for el in event_line_rows:
        el_name = str(el["name"] or "")
        searchable = " ".join([
            el_name,
            str(el["summary"] or ""),
            str(el["intent"] or ""),
            str(el["primary_client_name"] or ""),
        ]).lower()
        matched_entities: list[str] = []
        for name in entity_names:
            if name and name in searchable:
                matched_entities.append(entity_display.get(name, name))

        # Fallback 触发逻辑：entity_extractor 抽取质量差时（常见痛点），
        # 至少让"文件名含 event_line 名 4+ 字符 substring"也能建立关联。
        # 这样像「测试机构A战略合作.docx」能匹配「测试机构A战略陪伴」事件线。
        filename_substring_match = False
        if el_name and len(el_name) >= 4 and file_name_lower:
            el_name_lower = el_name.lower()
            # 取 event_line.name 的 4 字符滑动 substring 检查
            for i in range(len(el_name_lower) - 3):
                sub = el_name_lower[i:i + 4]
                if sub in file_name_lower:
                    filename_substring_match = True
                    break

        # 触发条件：≥2 个 entity 匹配  OR  文件名 substring 命中
        should_trigger = len(matched_entities) >= 2 or filename_substring_match
        if not should_trigger:
            continue
        # 去重：同一份资料对同一条 event_line 只写一条 activity
        existing = db.fetchone(
            """
            SELECT id FROM event_line_activities
            WHERE event_line_id = ? AND source_type = 'document_ingest' AND source_id = ?
            LIMIT 1
            """,
            (str(el["id"]), lineage.source_registry_id),
        )
        if existing:
            continue
        activity_id = new_id("ela")
        metadata = to_json({
            "v2DocumentId": v2_document_id,
            "documentId": document_id,
            "sourceRegistryId": lineage.source_registry_id,
            "sourceOwnerUserId": lineage.viewer_user_id,
            "fileName": file_name,
            "matchedEntities": matched_entities[:10],
            "matchedByFilename": filename_substring_match,
            "fanoutSource": "stage_b_2_document_to_event_line",
        })
        if len(matched_entities) >= 2:
            summary_text = (
                f"AI 在「{file_name[:40]}」里识别到 {len(matched_entities)} 个与本事件线相关的实体"
                f"（{'、'.join(matched_entities[:3])}{' 等' if len(matched_entities) > 3 else ''}），"
                "等你确认是否纳入正式活动。"
            )
        else:
            summary_text = (
                f"AI 根据文件名「{file_name[:40]}」推测这份资料与本事件线相关，"
                "等你确认是否纳入正式活动。"
            )
        db.execute(
            """
            INSERT INTO event_line_activities(
                id, event_line_id, source_type, source_id, happened_at,
                actor_id, actor_name, title, summary, metadata_json, is_key, created_at
            ) VALUES(?, ?, 'document_ingest', ?, ?, NULL, 'AI', ?, ?, ?, 0, ?)
            """,
            (
                activity_id,
                str(el["id"]),
                lineage.source_registry_id,
                created_at,
                f"新资料关联：{file_name[:60]}",
                summary_text,
                metadata,
                created_at,
            ),
        )
        inserted += 1
    return inserted


def _canonical_sections(text: str) -> list[dict[str, str]]:
    normalized = normalize_text(text)
    if not normalized:
        return []
    if "#" in normalized:
        return _build_markdown_sections(normalized)
    return _build_generic_sections(normalized)


def _upsert_canonical_text_document_in_transaction(
    db: Database,
    *,
    data_dir: Path,
    client_id: str,
    canonical_kind: str,
    origin_type: str,
    origin_id: str,
    title: str,
    text: str,
    visible_category: str,
    secondary_category: str,
    created_at: str,
    updated_at: str,
    organization_id: str = "",
    department_id: str = "",
    department_ids: list[str] | tuple[str, ...] | None = None,
    owner_user_id: str = "",
    source_entity_type: str = "",
    source_entity_id: str = "",
    visibility_scope: str = "project_public",
    content_domain: str = "work",
    lifecycle_status: str = "active",
    skip_inactive_source: bool = False,
) -> dict[str, Any] | None:
    cleaned_text = _clean_ingested_text(text)
    if not cleaned_text:
        return None

    # V2.3 Step 1 后修 · 调用方没传 team context 时 fallback resolve
    # 修补 task_doc / meeting_doc / weekly_review_doc 等 canonical 路径
    # (它们都走这个 upsert, 历史上调用方不传 4 个团队字段)
    if not organization_id:
        # 旧本地资料允许 client 尚未迁入 sandbox；异步 worker 已在入口强制校验，
        # 因而这里只对有明确父 sandbox_id 的 client 解析 WorkspaceContext，绝不猜 active/default。
        client_scope = db.fetchone(
            "SELECT sandbox_id FROM clients WHERE id = ?",
            (client_id,),
        )
        client_sandbox_id = str(client_scope["sandbox_id"] or "").strip() if client_scope else ""
        _ctx = (
            _resolve_team_context_for_async_worker(
                db,
                resolve_client_workspace_context(db, client_id),
            )
            if client_sandbox_id
            else {}
        )
        organization_id = _ctx.get("organization_id", "") or organization_id
        if not owner_user_id:
            owner_user_id = _ctx.get("owner_user_id", "") or owner_user_id
        if not department_id and not department_ids:
            department_id = _ctx.get("department_id", "") or department_id

    department_ids_json = to_json(list(normalize_department_ids(department_ids or department_id)))
    document_id = _stable_canonical_document_id(client_id, origin_type, origin_id)
    v2_document_id = f"v2doc_{document_id}"
    sections = _canonical_sections(cleaned_text)
    preview_text = build_excerpt(cleaned_text, title)
    content_hash = hashlib.sha256(cleaned_text.encode("utf-8")).hexdigest()
    document_family_id = derive_document_family_id(
        title=title,
        content_hash=content_hash,
        origin_type=origin_type,
        origin_id=origin_id,
    )
    doc_index_text = " ".join(
        dict.fromkeys(
            [
                *tokenize(f"{title}\n{visible_category}\n{secondary_category}\n{preview_text}"),
                *tokenize(" ".join(section.get("title", "") for section in sections[:24])),
            ]
        )
    )

    # 来源登记是规范知识文档进入可检索层之前的硬闸门。登记或归属核验失败时，
    # 不允许先写 documents / v2_documents / sections / chunks 后再记录告警继续。
    from app.services.source_envelope import (
        SourceEnvelope,
        SourceEnvelopeError,
        register_source_envelope,
    )

    source_type_by_origin = {
        "file_import": "file_import",
        "task": "task_review",
        "meeting": "task_review",
        "mobile_recording_text": "file_import",
        "weekly_review": "task_review",
        "weekly_review_entry": "task_review",
        "judgment_version": "ai_inference",
        "internet_source": "internet_crawl",
        "internet_fact_card": "internet_crawl",
        "internet_enrichment": "internet_crawl",
        "wechat_sogou_search": "internet_crawl",
        "event_line": "task_review",
        "event_line_manual_update": "task_review",
        "calendar_rollup": "task_review",
        "project_module": "task_review",
        "video_transcript": "file_import",
    }
    source_channel = f"canonical_{canonical_kind}"
    # register_source 会再次对传入值取 SHA-256 前 16 位；历史规范文档传入的
    # 正是 document content_hash，因此比对必须使用同一算法，避免幂等维护
    # 永远误判为“新版本”。
    receipt_content_hash = hashlib.sha256(content_hash.encode("utf-8")).hexdigest()[:16]
    prior_receipts = db.fetchall(
        """
        SELECT source_id, content_hash, status
          FROM source_registry
         WHERE client_id = ? AND source_channel = ? AND raw_reference = ?
         ORDER BY capture_time DESC, source_id DESC
        """,
        (client_id, source_channel, v2_document_id),
    )
    active_receipts = [
        row for row in prior_receipts if str(row["status"] or "").strip() == "active"
    ]
    exact_active = next(
        (
            row
            for row in active_receipts
            if str(row["content_hash"] or "").strip() == receipt_content_hash
        ),
        None,
    )
    if prior_receipts and not active_receipts:
        # 普通索引维护没有恢复来源的资格。只有 source_lifecycle 的显式恢复命令
        # 才能把原稳定来源编号、文档链和事实链一并恢复。
        if skip_inactive_source:
            return None
        raise SourceEnvelopeError(
            "canonical source is inactive; use the explicit source lifecycle restore command"
        )

    source_registry_id = str(exact_active["source_id"]) if exact_active else ""
    registered_new_receipt = False
    if not source_registry_id:
        source_registry_id = register_source_envelope(
            db,
            SourceEnvelope(
                source_type=source_type_by_origin.get(origin_type, "ai_inference"),
                source_channel=source_channel,
                source_owner=owner_user_id or None,
                client_id=client_id,
                user_id=owner_user_id or None,
                org_id=organization_id or None,
                visibility_scope=visibility_scope or "org",
                content=content_hash,
                source_role="generated",
                raw_reference=v2_document_id,
                prev_version_id=(
                    str(active_receipts[0]["source_id"]) if active_receipts else None
                ),
            ),
        )
        registered_new_receipt = True

    managed_text = cleaned_text.strip() + "\n"
    managed_file_hash = hashlib.sha256(managed_text.encode("utf-8")).hexdigest()
    managed_path = _immutable_system_document_path(
        data_dir,
        client_id,
        canonical_kind,
        origin_id,
        managed_file_hash,
    )
    try:
        _publish_immutable_managed_text(managed_path, managed_text)
    except BaseException:
        # 文件还未成为规范文档时，撤销这张尚未被任何事实引用的回执。
        # 真 Path 走同目录暂存+原子替换，因此旧版本和原始用户文件不会被截断。
        from app.services.source_envelope import discard_unreferenced_source_envelope

        if registered_new_receipt:
            discard_unreferenced_source_envelope(db, source_registry_id)
        raise

    canonical_content_search_eligible = (
        0 if _is_ingestion_noise_document(title, cleaned_text) else 1
    )
    canonical_content_search_reason = (
        "ingestion_noise"
        if canonical_content_search_eligible == 0
        else "canonical_authoritative_content"
    )
    canonical_is_searchable = (
        1
        if canonical_content_search_eligible == 1
        and (lifecycle_status or "active") == "active"
        and (visibility_scope or "project_public").lower()
        not in {"self", "private", "personal"}
        else 0
    )

    if db.fetchone("SELECT id FROM documents WHERE id = ?", (document_id,)) is None:
        db.execute(
            """
            INSERT INTO documents(
                id, client_id, folder_id, title, path, original_source_path, kind, source, excerpt, tags_json, created_at,
                document_family_id, canonical_kind, origin_type, origin_id, is_searchable,
                content_search_eligible, content_search_reason,
                organization_id, department_id, department_ids_json, owner_user_id, source_entity_type, source_entity_id,
                visibility_scope, content_domain, lifecycle_status
            )
            VALUES(?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                document_id,
                client_id,
                safe_filename(title),
                str(managed_path),
                str(managed_path),
                canonical_kind,
                "workspace_native",
                preview_text,
                to_json([canonical_kind, visible_category, secondary_category, V2_PIPELINE_VERSION]),
                created_at,
                document_family_id,
                canonical_kind,
                origin_type,
                origin_id,
                canonical_is_searchable,
                canonical_content_search_eligible,
                canonical_content_search_reason,
                organization_id,
                department_id,
                department_ids_json,
                owner_user_id,
                source_entity_type or origin_type,
                source_entity_id or origin_id,
                visibility_scope or "project_public",
                content_domain or "work",
                lifecycle_status or "active",
            ),
        )
    else:
        db.execute(
            """
            UPDATE documents
            SET client_id = ?, title = ?, path = ?, original_source_path = ?, kind = ?, source = ?, excerpt = ?, tags_json = ?,
                document_family_id = ?, canonical_kind = ?, origin_type = ?, origin_id = ?, is_searchable = ?,
                content_search_eligible = ?, content_search_reason = ?,
                organization_id = ?, department_id = ?, department_ids_json = ?, owner_user_id = ?, source_entity_type = ?, source_entity_id = ?,
                visibility_scope = ?, content_domain = ?, lifecycle_status = ?
            WHERE id = ?
            """,
            (
                client_id,
                safe_filename(title),
                str(managed_path),
                str(managed_path),
                canonical_kind,
                "workspace_native",
                preview_text,
                to_json([canonical_kind, visible_category, secondary_category, V2_PIPELINE_VERSION]),
                document_family_id,
                canonical_kind,
                origin_type,
                origin_id,
                canonical_is_searchable,
                canonical_content_search_eligible,
                canonical_content_search_reason,
                organization_id,
                department_id,
                department_ids_json,
                owner_user_id,
                source_entity_type or origin_type,
                source_entity_id or origin_id,
                visibility_scope or "project_public",
                content_domain or "work",
                lifecycle_status or "active",
                document_id,
            ),
        )

    _remove_existing_v2_rows(db, v2_document_id)
    payload = (
        v2_document_id,
        client_id,
        document_id,
        str(managed_path),
        str(managed_path),
        str(managed_path),
        safe_filename(title),
        canonical_kind,
        "evidence",
        visible_category,
        secondary_category,
        "ready",
        None,
        preview_text,
        doc_index_text,
        content_hash,
        0.95,
        document_family_id,
        canonical_kind,
        origin_type,
        origin_id,
        canonical_is_searchable,
        canonical_content_search_eligible,
        canonical_content_search_reason,
        organization_id,
        department_id,
        department_ids_json,
        owner_user_id,
        source_entity_type or origin_type,
        source_entity_id or origin_id,
        visibility_scope or "project_public",
        content_domain or "work",
        lifecycle_status or "active",
        created_at,
        updated_at,
    )
    # 架构意图：内容相同不等于业务来源相同。两个周次、任务、会议或判断即使正文
    # 恰好相同，也必须保留各自稳定 document_id / v2_document_id，才能独立追踪人物、
    # 项目、时间、版本、撤销与引用。历史代码按 (client_id, content_hash) 复用另一来源
    # 的 v2 行，会让“内容去重”吞掉“来源身份”，造成跨周次和跨任务串线。
    # 现行表只要求 document_id 唯一；文件导入去重由正式导入/版本链处理，不在规范
    # 生成正文路径中猜测合并。
    existing_row = db.fetchone("SELECT id FROM v2_documents WHERE id = ?", (v2_document_id,))
    if existing_row is None:
        db.execute(
            """
            INSERT INTO v2_documents(
                id, client_id, document_id, original_path, managed_path, markdown_path, file_name, kind, material_layer, visible_category,
                secondary_category, parse_status, parse_error, preview_text, doc_index_text, content_hash,
                classification_confidence, document_family_id, canonical_kind, origin_type, origin_id, is_searchable,
                content_search_eligible, content_search_reason,
                organization_id, department_id, department_ids_json, owner_user_id, source_entity_type, source_entity_id,
                visibility_scope, content_domain, lifecycle_status, imported_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            payload,
        )
    else:
        db.execute(
            """
            UPDATE v2_documents
            SET client_id = ?, document_id = ?, original_path = ?, managed_path = ?, markdown_path = ?, file_name = ?, kind = ?,
                material_layer = ?, visible_category = ?, secondary_category = ?, parse_status = ?, parse_error = ?,
                preview_text = ?, doc_index_text = ?, content_hash = ?, classification_confidence = ?,
                document_family_id = ?, canonical_kind = ?, origin_type = ?, origin_id = ?, is_searchable = ?,
                content_search_eligible = ?, content_search_reason = ?,
                organization_id = ?, department_id = ?, department_ids_json = ?, owner_user_id = ?, source_entity_type = ?, source_entity_id = ?,
                visibility_scope = ?, content_domain = ?, lifecycle_status = ?, imported_at = ?, updated_at = ?
            WHERE id = ?
            """,
            payload[1:] + (v2_document_id,),
        )

    db.execute(
        "UPDATE v2_documents SET markdown_content = ? WHERE id = ?",
        (cleaned_text.strip() + "\n", v2_document_id),
    )

    chunk_count = 0
    for section_index, section in enumerate(sections):
        section_text = normalize_text(section.get("text", ""))
        if not section_text:
            continue
        section_title = normalize_text(section.get("title", "")) or "正文"
        section_id = f"v2sec_{document_id}_{section_index}"
        db.execute(
            """
            INSERT INTO v2_sections(id, v2_document_id, section_index, title, content, searchable_text, char_count, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                section_id,
                v2_document_id,
                section_index,
                section_title[:120],
                section_text,
                " ".join(tokenize(f"{section_title}\n{section_text[:2400]}")),
                len(section_text),
                updated_at,
            ),
        )
        for chunk_index, chunk in enumerate(build_chunks(section_text, section_title)):
            db.execute(
                """
                INSERT INTO v2_chunks(id, v2_document_id, v2_section_id, chunk_index, section_label, content, searchable_text, char_count, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"v2chunk_{document_id}_{section_index}_{chunk_index}",
                    v2_document_id,
                    section_id,
                    chunk_index,
                    chunk["sectionLabel"],
                    chunk["content"],
                    chunk["tokenText"],
                    chunk["charCount"],
                    updated_at,
                ),
            )
            chunk_count += 1
    db.execute(
        """
        UPDATE v2_documents
        SET section_count = ?, chunk_count = ?, updated_at = ?
        WHERE id = ?
        """,
        (len(sections), chunk_count, updated_at, v2_document_id),
    )

    # Canonical workspace material (judgments, meetings, reviews, tasks) is not
    # a second-class shortcut.  It receives the same stable knowledge-version
    # identity as imported files so every public reader can use one authority
    # predicate instead of type-specific exceptions.
    knowledge_document_id = _sync_legacy_knowledge_document(
        db,
        client_id=client_id,
        import_id=None,
        document_id=document_id,
        source_path=managed_path,
        original_source_path=managed_path,
        managed_path=managed_path,
        kind=canonical_kind,
        primary_category=visible_category,
        secondary_category=secondary_category,
        human_folder_category=visible_category,
        confidence=0.95,
        parse_status="ready",
        content_hash=content_hash,
        created_at=created_at,
        lifecycle_status=(
            "current" if (lifecycle_status or "active") == "active" else lifecycle_status
        ),
    )

    # 同一规范对象只保留一个当前来源版本。旧回执在新文档和分块全部落地后
    # 再单调转为 superseded；失败不会先关闭旧版本。
    superseded_ids = [
        str(row["source_id"])
        for row in active_receipts
        if str(row["source_id"]) != source_registry_id
    ]
    if superseded_ids:
        from app.services.source_registry_store import supersede_version

        for previous_source_id in superseded_ids:
            supersede_version(db, previous_source_id, source_registry_id)

    materialization_receipt_id = ""
    if canonical_is_searchable == 1 and chunk_count > 0:
        from app.services.document_materialization_receipts import (
            publish_document_materialization_receipt,
        )

        materialization_receipt = publish_document_materialization_receipt(
            db,
            materialization_kind="canonical",
            client_id=client_id,
            document_id=document_id,
            v2_document_id=v2_document_id,
            knowledge_document_id=knowledge_document_id,
            source_registry_id=source_registry_id,
            published_path=managed_path,
            operation_id=f"canonical:{origin_type}:{origin_id}",
            now=updated_at,
        )
        materialization_receipt_id = str(
            materialization_receipt["receiptId"] or ""
        )

    return {
        "documentId": document_id,
        "v2DocumentId": v2_document_id,
        "documentFamilyId": document_family_id,
        "canonicalKind": canonical_kind,
        "originType": origin_type,
        "originId": origin_id,
        "sourceRegistryId": source_registry_id,
        "knowledgeDocumentId": knowledge_document_id,
        "materializationReceiptId": materialization_receipt_id,
    }


def upsert_canonical_text_document(
    db: Database,
    *,
    data_dir: Path,
    client_id: str,
    canonical_kind: str,
    origin_type: str,
    origin_id: str,
    title: str,
    text: str,
    visible_category: str,
    secondary_category: str,
    created_at: str,
    updated_at: str,
    organization_id: str = "",
    department_id: str = "",
    department_ids: list[str] | tuple[str, ...] | None = None,
    owner_user_id: str = "",
    source_entity_type: str = "",
    source_entity_id: str = "",
    visibility_scope: str = "project_public",
    content_domain: str = "work",
    lifecycle_status: str = "active",
    skip_inactive_source: bool = False,
) -> dict[str, Any] | None:
    """Atomically publish one canonical document and its authority receipt.

    Each payload is published to an immutable content-addressed file before the
    SQLite commit.  An ordinary failure or abrupt process exit can leave only
    an unreferenced orphan; it cannot overwrite the last committed version.
    """

    def _write(_conn) -> dict[str, Any] | None:
        return _upsert_canonical_text_document_in_transaction(
            db,
            data_dir=data_dir,
            client_id=client_id,
            canonical_kind=canonical_kind,
            origin_type=origin_type,
            origin_id=origin_id,
            title=title,
            text=text,
            visible_category=visible_category,
            secondary_category=secondary_category,
            created_at=created_at,
            updated_at=updated_at,
            organization_id=organization_id,
            department_id=department_id,
            department_ids=department_ids,
            owner_user_id=owner_user_id,
            source_entity_type=source_entity_type,
            source_entity_id=source_entity_id,
            visibility_scope=visibility_scope,
            content_domain=content_domain,
            lifecycle_status=lifecycle_status,
            skip_inactive_source=skip_inactive_source,
        )

    return db.run_in_transaction(_write)


def _render_meeting_doc_text(
    db: Database,
    *,
    meeting_id: str,
    title: str,
    stage: str,
    scheduled_at: str,
    notes: str,
    transcript_text: str,
) -> str:
    agenda_rows = db.fetchall(
        "SELECT title, description FROM agenda_items WHERE meeting_id = ? ORDER BY sort_order ASC, rowid ASC",
        (meeting_id,),
    )
    decision_rows = db.fetchall("SELECT summary FROM decisions WHERE meeting_id = ? ORDER BY created_at DESC", (meeting_id,))
    action_rows = db.fetchall(
        "SELECT title, owner_name, due_date, publish_status FROM action_items WHERE meeting_id = ? ORDER BY created_at DESC",
        (meeting_id,),
    )
    source_rows = db.fetchall(
        "SELECT title, content_text FROM meeting_sources WHERE meeting_id = ? ORDER BY created_at DESC",
        (meeting_id,),
    )
    lines = [
        f"# 会议：{title}",
        "",
        "## 基本信息",
        f"- 阶段：{stage or '未标注'}",
        f"- 时间：{scheduled_at or '未记录'}",
    ]
    if notes:
        lines.extend(["", "## 会议纪要", "", notes])
    if transcript_text:
        lines.extend(["", "## 会议过程", "", transcript_text])
    if agenda_rows:
        lines.extend(["", "## 议程"])
        for row in agenda_rows:
            lines.append(f"- {normalize_text(str(row['title'] or '')) or '议程项'}：{normalize_text(str(row['description'] or '')) or '无描述'}")
    if decision_rows:
        lines.extend(["", "## 决议"])
        for row in decision_rows:
            summary = normalize_text(str(row["summary"] or ""))
            if summary:
                lines.append(f"- {summary}")
    if action_rows:
        lines.extend(["", "## 行动项"])
        for row in action_rows:
            lines.append(
                f"- {normalize_text(str(row['title'] or '')) or '行动项'}｜负责人：{normalize_text(str(row['owner_name'] or '')) or '待定'}｜截止：{normalize_text(str(row['due_date'] or '')) or '未定'}｜状态：{normalize_text(str(row['publish_status'] or '')) or 'draft'}"
            )
    if source_rows:
        lines.extend(["", "## 会议来源材料"])
        for row in source_rows[:8]:
            source_title = normalize_text(str(row["title"] or "")) or "来源材料"
            source_text = normalize_text(str(row["content_text"] or ""))
            if source_text:
                lines.extend([f"### {source_title}", "", source_text])
    return "\n".join(lines)


def _render_task_doc_text(db: Database, *, task_id: str, row: Any) -> str:
    note_row = db.fetchone("SELECT note FROM task_notes WHERE task_id = ?", (task_id,))
    attachment_rows = db.fetchall(
        "SELECT title, kind, path FROM task_attachments WHERE task_id = ? ORDER BY created_at DESC",
        (task_id,),
    )
    collaborator_rows = db.fetchall(
        "SELECT full_name, email, is_owner, inbox_status FROM task_collaborators WHERE task_id = ? ORDER BY order_index ASC, updated_at DESC",
        (task_id,),
    )
    lines = [
        f"# 任务：{str(row['title'] or '').strip() or task_id}",
        "",
        "## 基本信息",
        f"- 状态：{str(row['status'] or '').strip() or '未标注'}",
        f"- 优先级：{str(row['priority'] or '').strip() or '未标注'}",
        f"- 进度：{str(row['progress_status'] or '').strip() or '未标注'}",
        f"- 截止：{str(row['due_date'] or row['ddl'] or '').strip() or '未记录'}",
    ]
    for label, value in (
        ("任务描述", str(row["description"] or "")),
        ("当前阻塞", str(row["current_blocker"] or "")),
        ("下一步", str(row["next_action"] or "")),
        ("最近决策", str(row["recent_decision"] or "")),
    ):
        cleaned = normalize_text(value)
        if cleaned:
            lines.extend(["", f"## {label}", "", cleaned])
    note_text = normalize_text(str(note_row["note"] or "")) if note_row else ""
    if note_text:
        lines.extend(["", "## 任务备注", "", note_text])
    if collaborator_rows:
        lines.extend(["", "## 协作人"])
        for collaborator in collaborator_rows:
            lines.append(
                f"- {normalize_text(str(collaborator['full_name'] or '')) or '未命名'}｜邮箱：{normalize_text(str(collaborator['email'] or '')) or '未记录'}｜负责人：{'是' if int(collaborator['is_owner'] or 0) else '否'}｜收件状态：{normalize_text(str(collaborator['inbox_status'] or 'pending')) or 'pending'}"
            )
    if attachment_rows:
        lines.extend(["", "## 关联附件"])
        for attachment in attachment_rows[:10]:
            lines.append(
                f"- {normalize_text(str(attachment['title'] or '')) or '附件'}｜类型：{normalize_text(str(attachment['kind'] or '')) or '未知'}｜路径：{normalize_text(str(attachment['path'] or '')) or '未记录'}"
            )
    return "\n".join(lines)


def _render_review_doc_text(row: Any) -> str:
    lines = [
        f"# 周复盘：{str(row['week_label'] or '').strip() or str(row['id'])}",
        "",
        "## 基本信息",
        f"- 提交时间：{str(row['submitted_at'] or row['updated_at'] or row['created_at'] or '').strip() or '未记录'}",
    ]
    for label, value in (
        ("工作总结", str(row["summary"] or "")),
        ("工作进展", str(row["work_progress"] or "")),
        ("工作阻塞", str(row["work_blocker"] or "")),
        ("阻塞类型", str(row["blocker_type"] or "")),
        ("工作方向", str(row["work_direction"] or "")),
        ("下周重点", str(row["next_week_focus"] or "")),
        ("需要支持", str(row["support_needed"] or "")),
        ("自由备注", str(row["work_free_note"] or "")),
        ("成长备注", str(row["personal_growth_note"] or "")),
    ):
        cleaned = normalize_text(value)
        if cleaned:
            lines.extend(["", f"## {label}", "", cleaned])
    return "\n".join(lines)


def _render_judgment_doc_text(row: Any) -> str:
    lines = [
        f"# 判断：{str(row['topic'] or '').strip() or str(row['id'])}",
        "",
        "## 基本信息",
        f"- 状态：{str(row['status'] or '').strip() or '未标注'}",
        f"- 目标范围：{str(row['target_type'] or '').strip() or 'unknown'} / {str(row['target_id'] or '').strip() or 'unknown'}",
        f"- 风险等级：{str(row['risk_level'] or '').strip() or '未标注'}",
        f"- 置信度：{str(row['confidence'] or '').strip() or '未标注'}",
    ]
    summary = normalize_text(str(row["summary"] or ""))
    if summary:
        lines.extend(["", "## 判断内容", "", summary])
    evidence_ids = from_json(str(row["evidence_ids_json"] or "[]"), [])
    if isinstance(evidence_ids, list) and evidence_ids:
        lines.extend(["", "## 关联证据 ID"])
        for evidence_id in evidence_ids[:20]:
            lines.append(f"- {str(evidence_id)}")
    return "\n".join(lines)


def _retire_noncurrent_judgment_documents(
    db: Database, *, client_id: str
) -> int:
    """让已失效判断及其所有可读投影在同一批事务内退出。

    ``judgment_versions`` 是判断是否仍然有效的业务权威；``documents``、
    ``v2_documents`` 和 ``source_registry`` 都只是可重建投影。旧判断可能先被
    物化、后被新判断推翻，所以不能只依赖物化查询的 WHERE 条件。调用方须在
    进入本函数前初始化生命周期和同步表；资格扫描会在写锁事务内重新执行。
    """
    from app.services.source_lifecycle import (
        revoke_active_source_in_transaction,
    )
    from app.services.source_registry_store import supersede_version

    def retire_batch(conn: Any) -> int:
        # 在 IMMEDIATE 写锁内重新读取资格；并发恢复/回批不能被事务外旧快照清退。
        rows = conn.execute(
            """
            SELECT d.id AS document_id,
                   vd.id AS v2_document_id,
                   j.id AS judgment_id,
                   COALESCE(j.invalidated_by, '') AS invalidated_by
              FROM documents d
              JOIN v2_documents vd
                ON vd.client_id = d.client_id
               AND vd.document_id = d.id
              JOIN judgment_versions j
                ON j.client_id = d.client_id
               AND j.id = COALESCE(
                    NULLIF(vd.source_entity_id, ''),
                    NULLIF(d.source_entity_id, ''),
                    CASE WHEN vd.origin_type = 'judgment_version'
                         THEN NULLIF(vd.origin_id, '') END,
                    CASE WHEN d.origin_type = 'judgment_version'
                         THEN NULLIF(d.origin_id, '') END
               )
               AND (
                    vd.canonical_kind = 'judgment_doc'
                    OR vd.origin_type = 'judgment_version'
                    OR vd.source_entity_type = 'judgment_version'
                    OR d.canonical_kind = 'judgment_doc'
                    OR d.origin_type = 'judgment_version'
                    OR d.source_entity_type = 'judgment_version'
               )
             WHERE j.client_id = ?
               AND (
                    COALESCE(j.invalidated_by, '') != ''
                    OR COALESCE(j.status, 'draft') IN ('rejected', 'superseded')
               )
               AND (
                    COALESCE(NULLIF(d.lifecycle_status, ''), 'active') = 'active'
                    OR COALESCE(NULLIF(vd.lifecycle_status, ''), 'active') = 'active'
                    OR EXISTS (
                        SELECT 1 FROM source_registry sr
                         WHERE sr.client_id = j.client_id
                           AND sr.raw_reference = vd.id
                           AND sr.status = 'active'
                    )
               )
             ORDER BY j.updated_at, j.id
            """,
            (client_id,),
        ).fetchall()
        retired = 0
        for row in rows:
            document_id = str(row["document_id"])
            v2_document_id = str(row["v2_document_id"])
            invalidated_by = str(row["invalidated_by"] or "").strip()
            replacement = None
            if invalidated_by:
                replacement = conn.execute(
                    """
                    SELECT sr.source_id, sr.sandbox_id, sr.cloud_instance_id, sr.org_id
                      FROM documents next_d
                      JOIN v2_documents next_vd
                        ON next_vd.document_id = next_d.id
                       AND next_vd.client_id = next_d.client_id
                      JOIN source_registry sr
                        ON sr.client_id = next_vd.client_id
                       AND sr.raw_reference = next_vd.id
                       AND sr.status = 'active'
                      JOIN clients c ON c.id = sr.client_id
                      JOIN sandboxes s ON s.id = c.sandbox_id
                     WHERE next_d.client_id = ?
                       AND COALESCE(
                            NULLIF(next_vd.source_entity_id, ''),
                            NULLIF(next_d.source_entity_id, ''),
                            CASE WHEN next_vd.origin_type = 'judgment_version'
                                 THEN NULLIF(next_vd.origin_id, '') END,
                            CASE WHEN next_d.origin_type = 'judgment_version'
                                 THEN NULLIF(next_d.origin_id, '') END
                       ) = ?
                       AND (
                            next_vd.canonical_kind = 'judgment_doc'
                            OR next_vd.origin_type = 'judgment_version'
                            OR next_vd.source_entity_type = 'judgment_version'
                            OR next_d.canonical_kind = 'judgment_doc'
                            OR next_d.origin_type = 'judgment_version'
                            OR next_d.source_entity_type = 'judgment_version'
                       )
                       AND COALESCE(sr.sandbox_id, '') = COALESCE(c.sandbox_id, '')
                       AND COALESCE(sr.cloud_instance_id, '') = COALESCE(s.cloud_instance_id, '')
                       AND COALESCE(sr.org_id, '') = COALESCE(s.organization_id, '')
                     ORDER BY sr.capture_time DESC, sr.source_id DESC
                     LIMIT 1
                    """,
                    (client_id, invalidated_by),
                ).fetchone()
            replacement_source_id = (
                str(replacement["source_id"] or "").strip() if replacement else ""
            )
            now_text = now_iso()
            active_sources = conn.execute(
                """
                SELECT source_id, lifecycle_version, sandbox_id, cloud_instance_id, org_id
                  FROM source_registry
                 WHERE client_id = ? AND raw_reference = ? AND status = 'active'
                 ORDER BY capture_time, source_id
                """,
                (client_id, v2_document_id),
            ).fetchall()
            if replacement is not None and any(
                str(source[field] or "") != str(replacement[field] or "")
                for source in active_sources
                for field in ("sandbox_id", "cloud_instance_id", "org_id")
            ):
                raise RuntimeError("judgment replacement source scope mismatch")
            for source_index, source in enumerate(active_sources):
                source_id = str(source["source_id"])
                if replacement_source_id and source_index == 0:
                    # 复用来源登记层的版本链事务 primitive；外层事务使来源、
                    # 文档和 V2 投影成为一个不可分割的失效单元。
                    supersede_version(db, source_id, replacement_source_id)
                else:
                    changed = revoke_active_source_in_transaction(
                        conn,
                        source_id=source_id,
                        expected_lifecycle_version=int(source["lifecycle_version"]),
                        revoked_at=now_text,
                        revoked_by="system:judgment_authority",
                        revoke_reason="judgment is no longer current",
                        command_id=f"judgment-retire:{row['judgment_id']}:{source_id}",
                    )
                    if changed != 1:
                        raise RuntimeError("judgment source changed concurrently")

            target_status = "superseded" if replacement_source_id else "revoked"
            conn.execute(
                """
                UPDATE documents
                   SET lifecycle_status = ?, is_searchable = 0
                 WHERE id = ? AND client_id = ?
                """,
                (target_status, document_id, client_id),
            )
            conn.execute(
                """
                UPDATE v2_documents
                   SET lifecycle_status = ?, is_searchable = 0
                 WHERE id = ? AND document_id = ? AND client_id = ?
                """,
                (target_status, v2_document_id, document_id, client_id),
            )
            conn.execute(
                """
                UPDATE knowledge_documents
                   SET lifecycle_status = 'superseded', updated_at = ?
                 WHERE document_id = ? AND client_id = ?
                   AND COALESCE(lifecycle_status, 'current') = 'current'
                """,
                (now_text, document_id, client_id),
            )
            retired += 1
        return retired

    return int(db.run_in_transaction(retire_batch, mode="IMMEDIATE"))


def materialize_workspace_native_documents(db: Database, *, data_dir: Path, client_id: str) -> dict[str, int]:
    counts = {
        "meeting_doc": 0,
        "task_doc": 0,
        "review_doc": 0,
        "judgment_doc": 0,
        "event_line_doc": 0,
        "project_doc": 0,
        "calendar_doc": 0,
    }

    def maintenance_upsert(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
        kwargs["skip_inactive_source"] = True
        return upsert_canonical_text_document(*args, **kwargs)

    meeting_rows = db.fetchall(
        "SELECT id, title, stage, scheduled_at, transcript_text, notes, created_at, updated_at FROM meetings WHERE client_id = ?",
        (client_id,),
    )
    for row in meeting_rows:
        content = _render_meeting_doc_text(
            db,
            meeting_id=str(row["id"]),
            title=str(row["title"] or ""),
            stage=str(row["stage"] or ""),
            scheduled_at=str(row["scheduled_at"] or ""),
            notes=str(row["notes"] or ""),
            transcript_text=str(row["transcript_text"] or ""),
        )
        if maintenance_upsert(
            db,
            data_dir=data_dir,
            client_id=client_id,
            canonical_kind="meeting_doc",
            origin_type="meeting",
            origin_id=str(row["id"]),
            title=str(row["title"] or "") or f"meeting_{row['id']}",
            text=content,
            visible_category="会议纪要",
            secondary_category="软件沉淀",
            created_at=str(row["created_at"] or row["updated_at"] or now_iso()),
            updated_at=str(row["updated_at"] or row["created_at"] or now_iso()),
        ):
            counts["meeting_doc"] += 1

    task_rows = db.fetchall(
        """
        SELECT *
        FROM tasks
        WHERE client_id = ?
          AND COALESCE(scope_mode, 'COLLAB_SHARED') != 'PERSONAL_ONLY'
        """,
        (client_id,),
    )
    for row in task_rows:
        content = _render_task_doc_text(db, task_id=str(row["id"]), row=row)
        if maintenance_upsert(
            db,
            data_dir=data_dir,
            client_id=client_id,
            canonical_kind="task_doc",
            origin_type="task",
            origin_id=str(row["id"]),
            title=str(row["title"] or "") or f"task_{row['id']}",
            text=content,
            visible_category="任务资料",
            secondary_category="软件沉淀",
            created_at=str(row["created_at"] or row["updated_at"] or now_iso()),
            updated_at=str(row["updated_at"] or row["created_at"] or now_iso()),
        ):
            counts["task_doc"] += 1

    # 统一生命周期结构已由启动引导建设；维护任务只验证冻结合同，不能
    # 在业务批次中补列或补远端 outbox。
    from app.services.source_registry_store import require_source_versioning_schema

    require_source_versioning_schema(db)

    def materialize_and_retire_judgments(_conn: Any) -> None:
        judgment_rows = db.fetchall(
            """
            SELECT *
              FROM judgment_versions
             WHERE client_id = ?
               AND COALESCE(invalidated_by, '') = ''
               AND COALESCE(status, 'draft') NOT IN ('rejected', 'superseded')
             ORDER BY updated_at DESC
            """,
            (client_id,),
        )
        for row in judgment_rows:
            content = _render_judgment_doc_text(row)
            if maintenance_upsert(
                db,
                data_dir=data_dir,
                client_id=client_id,
                canonical_kind="judgment_doc",
                origin_type="judgment_version",
                origin_id=str(row["id"]),
                title=str(row["topic"] or "") or f"judgment_{row['id']}",
                text=content,
                visible_category="正式判断",
                secondary_category="软件沉淀",
                created_at=str(row["created_at"] or row["updated_at"] or now_iso()),
                updated_at=str(row["updated_at"] or row["created_at"] or now_iso()),
            ):
                counts["judgment_doc"] += 1

        # 时间顺序门：旧判断可能在上一轮已物化，之后才被 invalidate/supersede。
        # 当前判断落成与旧投影整批关闭共用一个事务，任一条失败则全部回滚。
        _retire_noncurrent_judgment_documents(db, client_id=client_id)

    db.run_in_transaction(materialize_and_retire_judgments, mode="IMMEDIATE")

    relation_counts = materialize_workspace_relation_documents(
        db,
        data_dir=data_dir,
        client_id=client_id,
        upsert_canonical_text_document=maintenance_upsert,
        now_iso=now_iso,
    )
    for key, value in relation_counts.items():
        counts[key] = counts.get(key, 0) + int(value or 0)

    refresh_client_folder_counts(db, client_id)
    return counts


def backfill_knowledge_documents(
    db: Database,
    *,
    data_dir: Path,
    client_id: str,
    background_work_dispatcher: Any,
    ai_service: Any | None = None,
    progress_callback: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    del ai_service
    rows = db.fetchall("SELECT * FROM documents WHERE client_id = ? ORDER BY created_at ASC", (client_id,))
    processed = 0
    missing = 0
    for row in rows:
        existing_v2 = db.fetchone(
            "SELECT managed_path, original_path FROM v2_documents WHERE document_id = ? ORDER BY updated_at DESC LIMIT 1",
            (str(row["id"]),),
        )
        source_candidate = (
            str(existing_v2["managed_path"])
            if existing_v2 and existing_v2["managed_path"]
            else str(row["path"])
        )
        source_path = Path(source_candidate)
        if not source_path.exists():
            fallback_original = str(existing_v2["original_path"]) if existing_v2 and existing_v2["original_path"] else str(row["original_source_path"] or "")
            if fallback_original:
                original_fallback_path = Path(fallback_original)
                if original_fallback_path.exists():
                    source_path = original_fallback_path
                else:
                    missing += 1
                    continue
            else:
                missing += 1
                continue
        prepared = ingest_document_knowledge(
            db,
            data_dir=data_dir,
            client_id=client_id,
            import_id=None,
            document_id=str(row["id"]),
            source_path=source_path,
            original_source_path=Path(str(row["original_source_path"])) if row["original_source_path"] else source_path,
            title=str(row["title"]),
            kind=str(row["kind"]),
            source=str(row["source"]),
            fallback_excerpt=str(row["excerpt"] or row["title"]),
            created_at=str(row["created_at"]),
            ai_service=None,
            background_work_dispatcher=background_work_dispatcher,
        )
        processed += 1
        if progress_callback:
            progress_callback(processed)
    refresh_client_folder_counts(db, client_id)
    return {"processed": processed, "missing": missing}


def backfill_workspace_import(
    db: Database,
    *,
    data_dir: Path,
    client_id: str,
    background_work_dispatcher: Any,
    source_root: Path | None = None,
    progress_callback: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    workspace_context = resolve_client_workspace_context(db, client_id)
    ensure_client_folder_rows(db, data_dir, client_id)
    workspace_root = source_root or (data_dir / "client_workspace" / client_id)
    workspace_root.mkdir(parents=True, exist_ok=True)
    timestamp = now_iso()
    import_id = new_id("imp")
    job_id = new_id("kjob")
    db.execute(
        """
        INSERT INTO imports(id, client_id, source_path, mode, status, imported_count, skipped_count, created_at)
        VALUES(?, ?, ?, 'folder', 'processing', 0, 0, ?)
        """,
        (import_id, client_id, str(workspace_root), timestamp),
    )
    db.execute(
        """
        INSERT INTO knowledge_jobs(id, client_id, sandbox_id, job_type, status, payload_json, total_items, processed_items, last_error, created_at, started_at, finished_at, updated_at)
        VALUES(?, ?, ?, 'backfill_workspace_import', 'running', ?, 0, 0, NULL, ?, ?, NULL, ?)
        """,
        (
            job_id,
            client_id,
            workspace_context.sandbox_id,
            to_json({"sourceRoot": str(workspace_root)}),
            timestamp,
            timestamp,
            timestamp,
        ),
    )

    existing_paths: set[str] = set()
    for row in db.fetchall("SELECT path FROM documents WHERE client_id = ?", (client_id,)):
        value = str(row["path"] or "").strip()
        if value:
            existing_paths.add(value)
    for row in db.fetchall(
        """
        SELECT original_path, managed_path
        FROM v2_documents
        WHERE client_id = ?
        """,
        (client_id,),
    ):
        for column in ("original_path", "managed_path"):
            value = str(row[column] or "").strip()
            if value:
                existing_paths.add(value)
    # knowledge_documents inherits the already-validated WorkspaceContext through client_id.
    for row in db.fetchall(
        """
        SELECT original_path, import_source_path, current_human_path
        FROM knowledge_documents
        WHERE client_id = ?
        """,
        (client_id,),
    ):
        for column in ("original_path", "import_source_path", "current_human_path"):
            value = str(row[column] or "").strip()
            if value:
                existing_paths.add(value)

    candidates: list[Path] = []
    for path in workspace_root.rglob("*"):
        if not path.is_file():
            continue
        if any(part.startswith(".") for part in path.parts):
            continue
        if any(marker in path.parts for marker in INTERNAL_WORKSPACE_MARKERS):
            continue
        if path.name.lower() in NOISE_FILES:
            continue
        if path.suffix.lower() not in WORKSPACE_BACKFILL_EXTENSIONS:
            continue
        candidates.append(path)

    db.execute(
        "UPDATE knowledge_jobs SET total_items = ?, updated_at = ? WHERE id = ?",
        (len(candidates), now_iso(), job_id),
    )

    imported = 0
    skipped = 0
    for path in sorted(candidates):
        path_str = str(path)
        if path_str in existing_paths:
            skipped += 1
            continue
        folder_label = next((part for part in HUMAN_VISIBLE_CATEGORIES if part in path.parts), None)
        folder_row = (
            db.fetchone(
                "SELECT id FROM client_folders WHERE client_id = ? AND label = ?",
                (client_id, folder_label),
            )
            if folder_label
            else None
        )
        excerpt = build_excerpt(path.read_text(encoding="utf-8", errors="ignore"), path.name) if path.suffix.lower() in TEXT_EXTENSIONS else f"{path.name} 已进入资料缓冲池，可作为后续问答与证据引用来源。"
        document_id = new_id("doc")
        db.execute(
            """
            INSERT INTO documents(id, client_id, folder_id, title, path, kind, source, excerpt, tags_json, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                document_id,
                client_id,
                str(folder_row["id"]) if folder_row else None,
                path.name,
                path_str,
                path.suffix.lower().lstrip("."),
                "workspace_backfill",
                excerpt,
                to_json([path.suffix.lower().lstrip("."), "workspace_backfill"]),
                timestamp,
            ),
        )
        prepared = ingest_document_knowledge(
            db,
            data_dir=data_dir,
            client_id=client_id,
            import_id=import_id,
            document_id=document_id,
            source_path=path,
            original_source_path=path,
            title=path.name,
            kind=path.suffix.lower().lstrip("."),
            source="workspace_backfill",
            fallback_excerpt=excerpt,
            created_at=timestamp,
            ai_service=None,
            background_work_dispatcher=background_work_dispatcher,
        )
        if isinstance(prepared, dict) and prepared.get("dedup_skipped"):
            skipped += 1
            db.execute(
                "UPDATE imports SET imported_count = ?, skipped_count = ?, status = 'processing' WHERE id = ?",
                (imported, skipped, import_id),
            )
            db.execute(
                "UPDATE knowledge_jobs SET processed_items = ?, last_error = ?, updated_at = ? WHERE id = ? AND sandbox_id = ?",
                (
                    imported,
                    f"workspace_backfill_dedup_not_imported:{prepared.get('dedup_reason') or 'family_dedup'}",
                    now_iso(),
                    job_id,
                    workspace_context.sandbox_id,
                ),
            )
            continue
        authoritative, authority_reason = _require_authoritative_backfill_import(
            db,
            client_id=client_id,
            document_id=document_id,
        )
        if not authoritative:
            skipped += 1
            db.execute(
                "UPDATE imports SET imported_count = ?, skipped_count = ?, status = 'processing' WHERE id = ?",
                (imported, skipped, import_id),
            )
            db.execute(
                "UPDATE knowledge_jobs SET processed_items = ?, last_error = ?, updated_at = ? WHERE id = ? AND sandbox_id = ?",
                (
                    imported,
                    f"workspace_backfill_not_active_queryable:{authority_reason or 'missing_authoritative_receipt'}",
                    now_iso(),
                    job_id,
                    workspace_context.sandbox_id,
                ),
            )
            continue
        existing_paths.add(path_str)
        imported += 1
        db.execute(
            "UPDATE imports SET imported_count = ?, skipped_count = ?, status = 'processing' WHERE id = ?",
            (imported, skipped, import_id),
        )
        db.execute(
            "UPDATE knowledge_jobs SET processed_items = ?, updated_at = ? WHERE id = ? AND sandbox_id = ?",
            (imported, now_iso(), job_id, workspace_context.sandbox_id),
        )
        if progress_callback:
            progress_callback(imported)

    refresh_client_folder_counts(db, client_id)
    finished_at = now_iso()
    terminal_status = "completed" if imported > 0 or not candidates else "failed"
    db.execute(
        "UPDATE imports SET imported_count = ?, skipped_count = ?, status = ? WHERE id = ?",
        (imported, skipped, terminal_status, import_id),
    )
    db.execute(
        """
        UPDATE knowledge_jobs
        SET status = ?, processed_items = ?, finished_at = ?, updated_at = ?
        WHERE id = ? AND sandbox_id = ?
        """,
        (terminal_status, imported, finished_at, finished_at, job_id, workspace_context.sandbox_id),
    )
    return {
        "importId": import_id,
        "jobId": job_id,
        "sourceRoot": str(workspace_root),
        "discovered": len(candidates),
        "imported": imported,
        "skipped": skipped,
    }


def compute_knowledge_status(db: Database, client_id: str, data_dir: Path | None = None) -> dict[str, Any]:
    workspace_context = resolve_client_workspace_context(db, client_id)
    try:
        projection_status = get_vector_projection_status(db, client_id=client_id)
    except Exception:
        projection_status = None
    if projection_status is not None:
        settings = get_retrieval_model_settings(db)
        projection_state = str(projection_status.get("status") or "queued")
        counts_match = (
            int(projection_status.get("expectedMasterCount") or 0)
            == int(projection_status.get("actualMasterCount") or 0)
            and int(projection_status.get("expectedChunkCount") or 0)
            == int(projection_status.get("actualChunkCount") or 0)
        )
        generation_current = int(projection_status.get("desiredGeneration") or 0) == int(
            projection_status.get("activeGeneration") or 0
        )
        confirmed_state = projection_state in {"ready", "ready_empty", "degraded"}
        projection_validation: dict[str, Any] = {
            "ready": False,
            "reason": "qdrant_runtime_not_checked",
        }
        if data_dir is not None and confirmed_state and counts_match and generation_current:
            try:
                projection_validation = validate_confirmed_vector_projection(
                    db,
                    data_dir=data_dir,
                    client_id=client_id,
                )
            except Exception as exc:
                projection_validation = {
                    "ready": False,
                    "reason": f"projection_validation_failed:{exc}",
                }
        actual_signature = str(projection_status.get("actualSignature") or "")
        runtime_status = {
            "qdrantReady": (
                confirmed_state
                and counts_match
                and generation_current
                and bool(projection_validation.get("ready"))
            ),
            "embeddingMode": actual_signature.split(":", 1)[0] if actual_signature else settings.embeddingMode,
            "embeddingModel": settings.embeddingModel or None,
            "embeddingError": projection_status.get("error") or projection_validation.get("reason"),
            "embeddingProvider": actual_signature.split(":", 1)[0] if actual_signature else settings.embeddingProvider,
            "embeddingDimension": int(projection_status.get("dimension") or 0) or settings.embeddingDimension,
            "embeddingSignature": actual_signature or projection_status.get("configuredSignature"),
            "activeVectorCollection": projection_status.get("activeMasterCollection"),
            "vectorIndexStatus": projection_state,
            "routerEnabled": bool(settings.routerEnabled),
            "routerModel": settings.routerModel or None,
            "rerankEnabled": bool(settings.rerankEnabled),
        }
    else:
        runtime_status = (
            get_vector_runtime_status(db, data_dir=data_dir, client_id=client_id)
            if data_dir is not None
            else {
            "qdrantReady": True,
            "embeddingMode": "hash_fallback",
            "embeddingModel": None,
            "embeddingError": None,
            "embeddingProvider": None,
            "embeddingDimension": None,
            "embeddingSignature": None,
            "activeVectorCollection": None,
            "vectorIndexStatus": "ready",
            "routerEnabled": False,
            "routerModel": None,
            "rerankEnabled": False,
            }
        )
    main_job_placeholders = ",".join("?" for _ in MAIN_KNOWLEDGE_STATUS_JOB_TYPES)
    job_params = (workspace_context.sandbox_id, client_id, *MAIN_KNOWLEDGE_STATUS_JOB_TYPES)
    document_count = int(db.scalar("SELECT COUNT(1) AS count FROM v2_documents WHERE client_id = ? AND material_layer IN ('evidence', 'external_media_transcript')", (client_id,)) or 0)
    v2_background_docs = int(db.scalar("SELECT COUNT(1) AS count FROM v2_documents WHERE client_id = ? AND material_layer = 'background'", (client_id,)) or 0)
    section_count = int(db.scalar("SELECT COUNT(1) AS count FROM v2_sections WHERE v2_document_id IN (SELECT id FROM v2_documents WHERE client_id = ? AND material_layer IN ('evidence', 'external_media_transcript'))", (client_id,)) or 0)
    chunk_count = int(db.scalar("SELECT COUNT(1) AS count FROM v2_chunks WHERE v2_document_id IN (SELECT id FROM v2_documents WHERE client_id = ? AND material_layer IN ('evidence', 'external_media_transcript'))", (client_id,)) or 0)
    failed_count = int(db.scalar("SELECT COUNT(1) AS count FROM v2_documents WHERE client_id = ? AND parse_status NOT IN ('ready', 'partial_ready')", (client_id,)) or 0)
    review_count = int(db.scalar("SELECT COUNT(1) AS count FROM v2_documents WHERE client_id = ? AND classification_confidence < 0.62", (client_id,)) or 0)
    # R13: OCR 完整识别率（基于 parse_status 加权：ready=1.0 / partial=0.7 / failed=0.0）
    ready_count = int(db.scalar("SELECT COUNT(1) AS count FROM v2_documents WHERE client_id = ? AND parse_status = 'ready'", (client_id,)) or 0)
    partial_ready_count = int(db.scalar("SELECT COUNT(1) AS count FROM v2_documents WHERE client_id = ? AND parse_status = 'partial_ready'", (client_id,)) or 0)
    _ocr_total = ready_count + partial_ready_count + failed_count
    ocr_ready_rate = round(
        (ready_count * 1.0 + partial_ready_count * 0.7 + failed_count * 0.0) / _ocr_total * 100, 1
    ) if _ocr_total > 0 else 100.0
    dna_background_docs = int(db.scalar("SELECT COUNT(1) AS count FROM client_dna_documents WHERE client_id = ?", (client_id,)) or 0)
    memory_docs = int(db.scalar("SELECT COUNT(1) AS count FROM knowledge_surrogates WHERE client_id = ? AND source_type = 'memory_answer'", (client_id,)) or 0)
    pending_jobs = int(
        db.scalar(
            f"SELECT COUNT(1) AS count FROM knowledge_jobs WHERE sandbox_id = ? AND client_id = ? AND job_type IN ({main_job_placeholders}) AND status = 'queued'",
            job_params,
        )
        or 0
    )
    running_jobs = int(
        db.scalar(
            f"SELECT COUNT(1) AS count FROM knowledge_jobs WHERE sandbox_id = ? AND client_id = ? AND job_type IN ({main_job_placeholders}) AND status = 'running'",
            job_params,
        )
        or 0
    )
    last_job = db.fetchone(
        f"SELECT * FROM knowledge_jobs WHERE sandbox_id = ? AND client_id = ? AND job_type IN ({main_job_placeholders}) ORDER BY created_at DESC LIMIT 1",
        job_params,
    )
    last_status = str(last_job["status"]) if last_job else "idle"
    last_error = str(last_job["last_error"]) if last_job and last_job["last_error"] else None
    activation_pending_jobs, activation_running_jobs = _activation_outbox_counts_for_knowledge_status(
        db,
        sandbox_id=workspace_context.sandbox_id,
        client_id=client_id,
    )
    pending_jobs += activation_pending_jobs
    running_jobs += activation_running_jobs
    if activation_running_jobs > 0 and last_status in {"idle", "completed"}:
        last_status = "running"
    elif activation_pending_jobs > 0 and last_status in {"idle", "completed"}:
        last_status = "queued"
    last_success_row = db.fetchone(
        f"""
        SELECT finished_at
        FROM knowledge_jobs
        WHERE sandbox_id = ? AND client_id = ? AND job_type IN ({main_job_placeholders}) AND status = 'completed'
        ORDER BY finished_at DESC
        LIMIT 1
        """,
        job_params,
    )
    last_updated_row = db.fetchone(
        """
        SELECT updated_at
        FROM v2_documents
        WHERE client_id = ?
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (client_id,),
    )
    last_success = str(last_success_row["finished_at"]) if last_success_row and last_success_row["finished_at"] else None
    last_updated = str(last_updated_row["updated_at"]) if last_updated_row and last_updated_row["updated_at"] else None
    vectorized_documents = 0
    if projection_status is not None and int(projection_status.get("activeGeneration") or 0) > 0:
        vectorized_documents = int(
            db.scalar(
                """
                SELECT COUNT(1)
                FROM vector_projection_receipts vr
                JOIN v2_documents vd
                  ON vd.id = vr.v2_document_id
                 AND vd.client_id = vr.client_id
                 AND vd.content_hash = vr.content_hash
                WHERE vr.organization_id = ? AND vr.sandbox_id = ? AND vr.client_id = ?
                  AND vr.generation = ? AND vr.status IN ('ready', 'degraded')
                  AND COALESCE(vd.lifecycle_status, 'active') = 'active'
                  AND COALESCE(vd.is_searchable, 1) = 1
                """,
                (
                    str(projection_status.get("organizationId") or ""),
                    str(projection_status.get("sandboxId") or ""),
                    client_id,
                    int(projection_status.get("activeGeneration") or 0),
                ),
            )
            or 0
        )
    return {
        "totalDocuments": document_count,
        "evidenceDocuments": document_count,
        "backgroundDocuments": dna_background_docs + v2_background_docs,
        "methodDocuments": 0,
        "totalSections": section_count,
        "totalChunks": chunk_count,
        "parseFailedDocuments": failed_count,
        "ocrReadyRate": ocr_ready_rate,
        "vectorizedDocuments": vectorized_documents,
        "dedupedDocuments": 0,
        "reviewPendingDocuments": review_count,
        "surrogateCount": document_count,
        "memoryDocCount": memory_docs,
        "masterIndexCount": document_count,
        "reclassifiedDocumentCount": document_count,
        "qdrantReady": bool(runtime_status.get("qdrantReady", True)),
        "lastUpdatedAt": last_updated,
        "pendingJobs": pending_jobs,
        "runningJobs": running_jobs,
        "lastJobStatus": last_status,
        "lastJobError": last_error,
        "lastSuccessfulRunAt": last_success,
        "embeddingMode": str(runtime_status.get("embeddingMode") or "hash_fallback"),
        "embeddingModel": runtime_status.get("embeddingModel"),
        "embeddingError": runtime_status.get("embeddingError"),
        "embeddingProvider": runtime_status.get("embeddingProvider"),
        "embeddingDimension": runtime_status.get("embeddingDimension"),
        "embeddingSignature": runtime_status.get("embeddingSignature"),
        "activeVectorCollection": runtime_status.get("activeVectorCollection"),
        "vectorIndexStatus": runtime_status.get("vectorIndexStatus"),
        "routerEnabled": runtime_status.get("routerEnabled"),
        "routerModel": runtime_status.get("routerModel"),
        "rerankEnabled": runtime_status.get("rerankEnabled"),
        "lastPipelineVersion": V2_PIPELINE_VERSION,
    }


def fetch_document_cards(
    db: Database,
    client_id: str,
    data_dir: Path | None = None,
    limit: int | None = 120,
    access_context: DataCenterAccessContext | dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    try:
        projection_status = get_vector_projection_status(db, client_id=client_id)
    except Exception:
        projection_status = None
    receipt_status_by_document: dict[str, tuple[str, str]] = {}
    projection_default_status = "not_built"
    if projection_status is not None:
        projection_default_status = str(projection_status.get("status") or "queued")
        active_generation = int(projection_status.get("activeGeneration") or 0)
        if active_generation > 0:
            receipt_status_by_document = {
                str(row["v2_document_id"]): (str(row["status"]), str(row["content_hash"] or ""))
                for row in db.fetchall(
                    """
                    SELECT v2_document_id, status, content_hash
                    FROM vector_projection_receipts
                    WHERE organization_id = ? AND sandbox_id = ? AND client_id = ?
                      AND generation = ?
                    """,
                    (
                        str(projection_status.get("organizationId") or ""),
                        str(projection_status.get("sandboxId") or ""),
                        client_id,
                        active_generation,
                    ),
                )
            }
    access = build_document_access_where("vd", "d", access_context)
    rows = db.fetchall(
        f"""
        SELECT vd.*, d.created_at AS document_created_at, d.excerpt AS legacy_excerpt,
               COALESCE(NULLIF(vd.source_entity_type, ''), NULLIF(d.source_entity_type, ''), '') AS resolved_source_entity_type,
               COALESCE(NULLIF(vd.source_entity_id, ''), NULLIF(d.source_entity_id, ''), '') AS resolved_source_entity_id,
               kd.primary_category AS business_primary_category,
               kd.human_folder_category AS physical_folder_category,
               dc.purpose AS card_purpose,
               dc.audience AS card_audience,
               dc.project_context AS card_project_context,
               dc.key_topics_json AS card_key_topics_json,
               dc.good_questions_json AS card_good_questions_json,
               dc.risk_notes AS card_risk_notes,
               dc.generated_model AS card_generated_model,
               dc.input_hash AS card_input_hash,
               dc.prompt_version AS card_prompt_version,
               dc.updated_at AS card_updated_at,
               dc.summary_200 AS card_summary_200,
               dc.one_line_summary AS card_one_line_summary,
               dc.keywords_json AS card_keywords_json,
               dc.tags_json AS card_tags_json,
               dpo.virtual_path AS path_virtual_path,
               dpo.classification_tags_json AS path_category_tags_json,
               dpo.client_id AS path_recommended_client_id,
               dpo.recommended_owner AS path_recommended_client_name,
               '' AS path_recommended_project_id,
               dpo.recommended_project AS path_recommended_project_name,
               dpo.virtual_path AS path_recommended_folder_label,
               dpo.confidence AS path_optimization_confidence,
               dpo.apply_status AS path_optimization_status,
               dpo.reason AS path_optimization_reasoning,
               dpo.updated_at AS path_optimization_updated_at
        FROM v2_documents vd
        JOIN documents d ON d.id = vd.document_id
        LEFT JOIN knowledge_documents kd ON kd.document_id = vd.document_id AND kd.client_id = vd.client_id
        LEFT JOIN document_cards dc ON dc.knowledge_document_id = kd.id
        LEFT JOIN document_path_optimizations dpo ON dpo.id = (
            SELECT dpo2.id
            FROM document_path_optimizations dpo2
            WHERE dpo2.knowledge_document_id = kd.id
            ORDER BY dpo2.updated_at DESC
            LIMIT 1
        )
        WHERE vd.client_id = ? AND vd.material_layer IN ('evidence', 'external_media_transcript')
          AND COALESCE(vd.canonical_kind, 'raw_file') = 'raw_file'
          AND {current_judgment_projection_predicate("vd")}
          AND {access.sql}
        ORDER BY vd.updated_at DESC
        LIMIT ?
        """,
        (client_id, *access.params, limit or 120),
    )
    # Document cards are consumed by client DNA, workspace summaries and
    # strategic-generation paths.  The visibility SQL above only narrows the
    # candidates; it is not proof that the import committed, the authoritative
    # source is still active, or all content projections agree.  Re-authorize
    # every candidate at the single active/queryable boundary before any
    # summary, heading, excerpt or path metadata can leave this service.
    allowed_document_ids, _authority_receipts = active_queryable_document_allowlist(
        db,
        client_id=client_id,
        context=access_context,
        document_references=[str(row["document_id"] or "") for row in rows],
        require_semantic=False,
    )
    allowed_document_id_set = set(allowed_document_ids)
    cards: list[dict[str, Any]] = []
    for row in rows:
        if str(row["document_id"] or "") not in allowed_document_id_set:
            continue
        receipt = receipt_status_by_document.get(str(row["id"]))
        vector_status = (
            receipt[0]
            if receipt is not None and receipt[1] == str(row["content_hash"] or "")
            else projection_default_status
        )
        compat_md_path = (
            str(_compat_card_path(data_dir, client_id, str(row["document_id"]), str(row["file_name"])))
            if data_dir is not None
            else None
        )
        card_meta = _card_metadata_for_row(row)
        physical_source_path = str(row["managed_path"] or "")
        display_path = str(card_meta.get("displayPath") or physical_source_path)
        summary_text = str(card_meta.get("cardSummary") or row["preview_text"] or row["legacy_excerpt"] or "")
        short_summary = str(card_meta.get("oneLineSummary") or row["preview_text"] or row["legacy_excerpt"] or "")
        visible_category = str(row["visible_category"] or "")
        # 统一“资料库”只代表真实文件所在的物理入口。业务分类必须独立保留，
        # 否则品牌、财务、项目等消费者都会在入口合并后失去选择信息的能力。
        logical_category = str(row["business_primary_category"] or visible_category)
        classification_reason = (
            f"32B 本地模型建议归入 {logical_category}，真实文件路径保持不变。"
            if card_meta.get("virtualOptimizedPath")
            else f"V2 根据文件标题与正文关键词归入 {visible_category}"
        )
        query_hints = _unique_texts(
            card_meta.get("cardKeywords"),
            card_meta.get("keyTopics"),
            tokenize(str(row["doc_index_text"] or "")),
        )[:10]
        keywords = _unique_texts(
            card_meta.get("cardKeywords"),
            card_meta.get("keyTopics"),
            tokenize(str(row["preview_text"] or "")),
        )[:10]
        tags = _unique_texts(
            card_meta.get("cardTags"),
            card_meta.get("virtualCategoryTags"),
            [logical_category, str(row["kind"]), V2_PIPELINE_VERSION],
        )[:10]
        retrieval_summary = "\n".join(
            str(part)
            for part in [
                card_meta.get("purpose"),
                card_meta.get("audience"),
                card_meta.get("projectContext"),
                summary_text,
            ]
            if str(part or "").strip()
        )
        cards.append(
            {
                "id": str(row["id"]).replace("v2doc_", "dock_"),
                "docId": str(row["id"]).replace("v2doc_", "dock_"),
                "clientId": str(row["client_id"]),
                "documentId": str(row["document_id"]),
                "title": str(row["file_name"]),
                "originalPath": str(row["original_path"]),
                "importSourcePath": str(row["original_path"]),
                "currentHumanPath": physical_source_path,
                "humanFolderCategory": visible_category,
                "sourcePath": physical_source_path,
                "logicalCategory": logical_category,
                "logicalSubcategory": str(row["secondary_category"]),
                "classificationReason": classification_reason,
                "normalizedPath": physical_source_path,
                "surrogateMdPath": compat_md_path,
                "kind": str(row["kind"]),
                "primaryCategory": logical_category,
                "secondaryCategory": str(row["secondary_category"]),
                "shortSummary": short_summary,
                "summary": summary_text,
                "retrievalSummary": retrieval_summary,
                "documentRole": "原始证据",
                "sourceEntityType": str(row["resolved_source_entity_type"] or ""),
                "sourceEntityId": str(row["resolved_source_entity_id"] or ""),
                "queryHints": query_hints,
                "distinctFindings": [],
                "coreQuestions": [],
                "keywords": keywords,
                "tags": tags,
                "entities": [],
                "dateRange": None,
                "classificationConfidence": float(row["classification_confidence"] or 0.0),
                "needsReview": str(row["parse_status"]) != "ready",
                "deepRead": False,
                "lastHitQuestion": None,
                "dedupStatus": "unchecked",
                "vectorStatus": vector_status,
                "version": 1,
                "chunkCount": int(row["chunk_count"] or 0),
                "createdAt": str(row["imported_at"] or row["document_created_at"]),
                "updatedAt": str(row["updated_at"]),
                "purpose": card_meta.get("purpose") or None,
                "audience": card_meta.get("audience") or None,
                "projectContext": card_meta.get("projectContext") or None,
                "keyTopics": card_meta.get("keyTopics") or [],
                "goodQuestions": card_meta.get("goodQuestions") or [],
                "riskNotes": card_meta.get("riskNotes") or None,
                "displayPath": card_meta.get("displayPath"),
                "virtualOptimizedPath": card_meta.get("virtualOptimizedPath"),
                "pathOptimizationStatus": card_meta.get("pathOptimizationStatus"),
                "pathOptimizationConfidence": card_meta.get("pathOptimizationConfidence"),
                "generatedModel": card_meta.get("generatedModel") or None,
            }
        )
    return cards


def _score_by_terms(query_terms: list[str], *haystacks: str, title_weight: float = 1.0) -> tuple[float, list[str]]:
    matched: list[str] = []
    score = 0.0
    lowered_haystacks = [haystack.lower() for haystack in haystacks]
    for term in query_terms:
        if any(term in haystack for haystack in lowered_haystacks):
            matched.append(term)
            score += title_weight if term in lowered_haystacks[0] else 1.0
    return score, matched


def _normalize_path_for_match(path: str | None) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    return re.sub(r"[\\/]+", "/", raw).rstrip("/").lower()


def _normalize_title_for_match(title: str | None) -> str:
    raw = str(title or "").strip().lower()
    if not raw:
        return ""
    return re.sub(r"\s+", "", raw)


def _canonical_kind_for_row(row: Any) -> str:
    return str(row["canonical_kind"] or "raw_file").strip() or "raw_file"


def _is_software_kind(canonical_kind: str) -> bool:
    return canonical_kind not in {"", "raw_file"}


def _row_value(row: Any, key: str) -> Any:
    try:
        return row[key]
    except Exception:
        if isinstance(row, dict):
            return row.get(key)
        return getattr(row, key, None)


def _json_text_list(value: Any) -> list[str]:
    raw = from_json(value, []) if isinstance(value, str) else value
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _unique_texts(*groups: Any) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for group in groups:
        values = group if isinstance(group, (list, tuple, set)) else [group]
        for item in values:
            text = str(item or "").strip()
            if text and text not in seen:
                seen.add(text)
                result.append(text)
    return result


def _text_value(value: Any) -> str:
    return str(value or "").strip()


def _float_or_none(value: Any) -> float | None:
    try:
        if value is None or str(value).strip() == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _card_metadata_for_row(row: Any) -> dict[str, Any]:
    key_topics = _json_text_list(_row_value(row, "card_key_topics_json"))
    good_questions = _json_text_list(_row_value(row, "card_good_questions_json"))
    keywords = _json_text_list(_row_value(row, "card_keywords_json"))
    tags = _json_text_list(_row_value(row, "card_tags_json"))
    category_tags = _json_text_list(_row_value(row, "path_category_tags_json"))
    status = _text_value(_row_value(row, "path_optimization_status"))
    raw_virtual_path = _text_value(_row_value(row, "path_virtual_path"))
    virtual_path = raw_virtual_path if status == "applied" else ""
    return {
        "purpose": _text_value(_row_value(row, "card_purpose")),
        "audience": _text_value(_row_value(row, "card_audience")),
        "projectContext": _text_value(_row_value(row, "card_project_context")),
        "keyTopics": key_topics,
        "goodQuestions": good_questions,
        "riskNotes": _text_value(_row_value(row, "card_risk_notes")),
        "cardSummary": _text_value(_row_value(row, "card_summary_200")),
        "oneLineSummary": _text_value(_row_value(row, "card_one_line_summary")),
        "cardKeywords": keywords,
        "cardTags": tags,
        "generatedModel": _text_value(_row_value(row, "card_generated_model")),
        "displayPath": virtual_path or None,
        "virtualOptimizedPath": virtual_path or None,
        "pathOptimizationStatus": status or None,
        "pathOptimizationConfidence": _float_or_none(_row_value(row, "path_optimization_confidence")),
        "virtualCategoryTags": category_tags,
        "recommendedClientId": _text_value(_row_value(row, "path_recommended_client_id")) or None,
        "recommendedClientName": _text_value(_row_value(row, "path_recommended_client_name")) or None,
        "recommendedProjectId": _text_value(_row_value(row, "path_recommended_project_id")) or None,
        "recommendedProjectName": _text_value(_row_value(row, "path_recommended_project_name")) or None,
        "recommendedFolderLabel": _text_value(_row_value(row, "path_recommended_folder_label")) or None,
        "pathOptimizationReasoning": _text_value(_row_value(row, "path_optimization_reasoning")) or None,
    }


def _card_support_text_for_row(row: Any) -> str:
    meta = _card_metadata_for_row(row)
    parts = [
        meta.get("purpose"),
        meta.get("audience"),
        meta.get("projectContext"),
        meta.get("cardSummary"),
        meta.get("oneLineSummary"),
        meta.get("riskNotes"),
        " ".join(meta.get("keyTopics") or []),
        " ".join(meta.get("goodQuestions") or []),
        " ".join(meta.get("cardKeywords") or []),
        " ".join(meta.get("virtualCategoryTags") or []),
        meta.get("virtualOptimizedPath"),
        meta.get("recommendedFolderLabel"),
        meta.get("pathOptimizationReasoning"),
    ]
    return "\n".join(str(part) for part in parts if str(part or "").strip())


def _clean_path_value(value: Any) -> str:
    return str(value or "").strip()


def _is_markdown_path(path: str | None) -> bool:
    return _clean_path_value(path).lower().endswith(".md")


def is_placeholder_machine_text(text: str) -> bool:
    """Return True for machine-readable text that is only a retry/placeholder stub."""

    normalized = normalize_text(text)
    if not normalized:
        return True
    compact = re.sub(r"\s+", "", normalized)
    if not compact:
        return True
    if any(marker in normalized for marker in PLACEHOLDER_MACHINE_TEXT_MARKERS):
        if len(compact) <= 220:
            return True
        # A document that is mostly headings plus a placeholder should still be invalid.
        body_without_headings = re.sub(r"(?m)^#{1,6}\s+.*$", "", normalized)
        body_compact = re.sub(r"\s+", "", body_without_headings)
        if len(body_compact) <= 80 and any(marker in body_without_headings for marker in PLACEHOLDER_MACHINE_TEXT_MARKERS):
            return True
    # Title-only markdown cards are not useful evidence.
    non_heading_body = re.sub(r"(?m)^#{1,6}\s+.*$", "", normalized)
    if len(compact) <= 160 and len(re.sub(r"\s+", "", non_heading_body)) <= 12:
        return True
    return False


def has_effective_machine_text(*values: Any) -> bool:
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        compact = re.sub(r"\s+", "", normalize_text(text))
        if len(compact) >= 8 and not is_placeholder_machine_text(text):
            return True
    return False


def _read_text_sample(path: str, *, max_chars: int = 1200) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore")[:max_chars]
    except (OSError, ValueError, UnicodeError):
        return ""


def _is_effective_machine_markdown_path(path: str) -> bool:
    cleaned = _clean_path_value(path)
    if not cleaned or not _is_markdown_path(cleaned):
        return False
    try:
        candidate = Path(cleaned)
        if not candidate.exists() or not candidate.is_file() or candidate.stat().st_size <= 0:
            return False
    except (OSError, ValueError):
        return False
    return has_effective_machine_text(_read_text_sample(cleaned))


def _first_non_markdown_path(*values: Any) -> str:
    for value in values:
        path = _clean_path_value(value)
        if path and not _is_markdown_path(path):
            return path
    return ""


def _existing_path(value: Any, *, allow_markdown: bool = True) -> str:
    path = _clean_path_value(value)
    if not path:
        return ""
    if not allow_markdown and _is_markdown_path(path):
        return ""
    try:
        candidate = Path(path)
        if candidate.exists() and candidate.is_file() and candidate.stat().st_size > 0:
            if _is_markdown_path(path) and not _is_effective_machine_markdown_path(path):
                return ""
            return path
    except (OSError, ValueError):
        return ""
    return ""


def _client_workspace_roots_from_paths(*values: Any) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()
    for value in values:
        path = _clean_path_value(value)
        if not path:
            continue
        try:
            parts = Path(path).parts
        except (OSError, ValueError):
            continue
        if "client_workspace" not in parts:
            continue
        index = parts.index("client_workspace")
        if len(parts) <= index + 1:
            continue
        root = Path(*parts[: index + 2])
        root_key = str(root)
        if root_key not in seen and root.exists():
            roots.append(root)
            seen.add(root_key)
    return roots


def _find_existing_same_named_file(*values: Any, allow_markdown: bool = True) -> str:
    """Recover stale workspace paths by searching the same client workspace.

    Some historical document rows kept paths under old folders while the actual
    imported file later moved to `_imports/...`. The search result should open
    the real file when an exact basename match exists inside the same client
    workspace, instead of emitting a dead path as an "original file".
    """

    candidates = [_clean_path_value(value) for value in values]
    roots = _client_workspace_roots_from_paths(*candidates)
    if not roots:
        return ""
    names: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        if not path:
            continue
        if not allow_markdown and _is_markdown_path(path):
            continue
        name = Path(path).name
        if not name or name in seen:
            continue
        names.append(name)
        seen.add(name)
    for name in names:
        for root in roots:
            try:
                for match in root.rglob(name):
                    if (
                        match.is_file()
                        and match.stat().st_size > 0
                        and (allow_markdown or not _is_markdown_path(str(match)))
                        and (not _is_markdown_path(str(match)) or _is_effective_machine_markdown_path(str(match)))
                    ):
                        return str(match)
            except OSError:
                continue
    return ""


def _first_existing_path(*values: Any, allow_markdown: bool = True, recover_by_name: bool = True) -> str:
    for value in values:
        path = _existing_path(value, allow_markdown=allow_markdown)
        if path:
            return path
    if recover_by_name:
        return _find_existing_same_named_file(*values, allow_markdown=allow_markdown)
    return ""


def classify_source_availability_for_row(row: Any) -> dict[str, str | bool | None]:
    """Separate human-openable originals from machine-readable markdown.

    The retrieval layer reads markdown/sections, but the workspace UI needs to
    open editable Word/PDF/XLSX files when they exist. System generated records
    such as task/event-line docs only have markdown and must be labelled as
    system cards instead of "original documents".
    """

    canonical_kind = _canonical_kind_for_row(row)
    managed_path = _clean_path_value(_row_value(row, "managed_path"))
    original_path_raw = _clean_path_value(_row_value(row, "original_path"))
    document_path = _clean_path_value(_row_value(row, "document_path"))
    original_source_path = _clean_path_value(_row_value(row, "original_source_path"))
    markdown_path = _clean_path_value(_row_value(row, "markdown_path"))
    markdown_content = str(_row_value(row, "markdown_content") or "")
    preview_text = str(_row_value(row, "preview_text") or "")
    doc_index_text = str(_row_value(row, "doc_index_text") or "")
    origin_type = _clean_path_value(_row_value(row, "origin_type"))
    material_layer = _clean_path_value(_row_value(row, "material_layer"))
    is_online_transcript = origin_type == "video_transcript" or material_layer == "external_media_transcript"
    machine_text_available = has_effective_machine_text(markdown_content, preview_text, doc_index_text)

    if canonical_kind == "raw_file":
        original_candidates = (
            managed_path,
            original_path_raw,
            document_path,
            original_source_path,
        )
        markdown_candidates = (
            markdown_path,
            managed_path if _is_markdown_path(managed_path) else "",
            document_path if _is_markdown_path(document_path) else "",
            original_path_raw if _is_markdown_path(original_path_raw) else "",
            original_source_path if _is_markdown_path(original_source_path) else "",
        )
        if is_online_transcript:
            markdown_candidates = (
                managed_path if _is_markdown_path(managed_path) else "",
                document_path if _is_markdown_path(document_path) else "",
                original_path_raw if _is_markdown_path(original_path_raw) else "",
                original_source_path if _is_markdown_path(original_source_path) else "",
                markdown_path,
            )
        original_path = _first_existing_path(*original_candidates, allow_markdown=False)
        machine_markdown_path = _first_existing_path(*markdown_candidates, allow_markdown=True)
        machine_readable_available = bool(machine_markdown_path or machine_text_available)
        fallback_path = original_path or machine_markdown_path
        if original_path:
            source_availability = SOURCE_AVAILABILITY_ORIGINAL
            disabled_reason = None
        elif machine_readable_available:
            source_availability = SOURCE_AVAILABILITY_MACHINE_ONLY
            disabled_reason = "原文件已缺失，当前仅有机读稿。"
        else:
            source_availability = SOURCE_AVAILABILITY_INVALID
            disabled_reason = "原文件缺失或为空，且没有有效机读稿。"
        openable_kind = "original_file" if original_path else ("machine_markdown" if machine_markdown_path else "unknown")
        return {
            "path": fallback_path or None,
            "originalPath": original_path or None,
            "managedPath": original_path or machine_markdown_path or None,
            "markdownPath": machine_markdown_path or None,
            "openableKind": openable_kind,
            "sourceAvailability": source_availability,
            "originalAvailable": bool(original_path),
            "machineReadableAvailable": machine_readable_available,
            "openOriginalDisabledReason": disabled_reason,
        }

    system_path = _first_existing_path(
        markdown_path,
        managed_path,
        document_path,
        original_path_raw,
        recover_by_name=False,
    )
    machine_readable_available = bool(system_path or machine_text_available)
    return {
        "path": system_path or None,
        "originalPath": None,
        "managedPath": system_path or None,
        "markdownPath": markdown_path or system_path or None,
        "openableKind": "system_card" if system_path else "unknown",
        "sourceAvailability": SOURCE_AVAILABILITY_MACHINE_ONLY if machine_readable_available else SOURCE_AVAILABILITY_INVALID,
        "originalAvailable": False,
        "machineReadableAvailable": machine_readable_available,
        "openOriginalDisabledReason": "系统整理线索，不是原始上传文件。" if machine_readable_available else "没有有效机读稿。",
    }


def _openable_paths_for_row(row: Any) -> dict[str, str | bool | None]:
    return classify_source_availability_for_row(row)


LOW_INFORMATION_SYSTEM_KINDS = {"task_doc", "calendar_doc"}
LOW_INFORMATION_EXACT_SEGMENTS = {
    "补充录音",
    "补资料",
    "待补资料",
    "待补资料清单",
    "无",
    "暂无",
    "未记录",
}


def _compact_text_for_noise(value: str) -> str:
    return re.sub(r"\s+", "", normalize_text(value))


def _is_low_information_system_segment(canonical_kind: str, section_title: str | None, segment: str) -> bool:
    if canonical_kind not in LOW_INFORMATION_SYSTEM_KINDS:
        return False
    compact = _compact_text_for_noise(segment)
    if not compact:
        return True
    if compact in LOW_INFORMATION_EXACT_SEGMENTS:
        return True
    if compact.startswith("预期输出") and len(compact) <= 80:
        return True
    if compact.startswith("输出") and len(compact) <= 50 and ("清单" in compact or "提纲" in compact):
        return True
    section_compact = _compact_text_for_noise(section_title or "")
    if section_compact in {"下一步", "当前阻塞", "最近决策"} and len(compact) < 18:
        return True
    return False


def _split_reading_segments(text: str, *, min_chars: int = 1200, max_chars: int = 2200) -> list[str]:
    normalized = normalize_text(text)
    if not normalized:
        return []
    paragraphs = [segment.strip() for segment in SECTION_BREAK_PATTERN.split(normalized) if segment.strip()]
    if not paragraphs:
        paragraphs = [normalized]
    segments: list[str] = []
    current = ""
    for paragraph in paragraphs:
        candidate = f"{current}\n\n{paragraph}".strip() if current else paragraph
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            segments.append(current)
        if len(paragraph) <= max_chars:
            current = paragraph
            continue
        start = 0
        while start < len(paragraph):
            end = min(len(paragraph), start + max_chars)
            piece = paragraph[start:end].strip()
            if len(piece) >= max(200, min_chars // 3):
                segments.append(piece)
            if end >= len(paragraph):
                break
            start = end
        current = ""
    if current:
        segments.append(current)
    return [segment for segment in segments if segment]


def _retrieval_category_for_row(row: Any) -> str:
    """Return the logical knowledge category used for retrieval diversification.

    ``visible_category`` describes the physical unified-library location (usually
    just ``资料库``).  Cross-category reasoning needs the classifier result from
    ``knowledge_documents.primary_category`` instead.
    """
    primary_category = str(row["knowledge_primary_category"] or "").strip()
    if primary_category:
        return primary_category
    human_folder_category = str(row["knowledge_human_folder_category"] or "").strip()
    if human_folder_category:
        return human_folder_category
    return str(row["visible_category"] or "其他资料").strip() or "其他资料"


def _score_document_row(query_terms: list[str], prompt: str, row: Any) -> tuple[float, list[str]]:
    title = str(row["file_name"] or row["title"] or "")
    preview = str(row["preview_text"] or "")
    index_text = str(row["doc_index_text"] or "")
    category = _retrieval_category_for_row(row)
    canonical_kind = _canonical_kind_for_row(row)
    card_support = _card_support_text_for_row(row)
    score, matched = _score_by_terms(
        query_terms,
        title.lower(),
        index_text.lower(),
        preview.lower(),
        category.lower(),
        canonical_kind.lower(),
        card_support.lower(),
        title_weight=2.6,
    )
    if category and category in prompt:
        score += 0.5
    virtual_category = str(_card_metadata_for_row(row).get("recommendedFolderLabel") or "")
    if virtual_category and virtual_category in prompt:
        score += 0.45
    if canonical_kind in prompt:
        score += 0.35
    return score, matched


def _current_judgment_authority_clause(v2_alias: str = "vd") -> str:
    """最终读取门：判断投影必须仍有一条有效的权威判断记录。"""
    return f"AND {current_judgment_projection_predicate(v2_alias)}"


def _retrieve_atomic_facts_for_prompt(
    db: Database,
    client_id: str,
    prompt: str,
    query_terms: list[str],
    limit: int = 5,
    allowed_document_ids: set[str] | None = None,
    access_context: DataCenterAccessContext | dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Atomic facts are derived data, not a parallel authority.  Every fact must
    # be explicitly confirmed and still prove an active, model-visible source
    # document for this viewer. AI confidence alone is never a promotion gate.
    rows: list = []
    keys = [t for t in (query_terms or [])[:6] if len(t) >= 2]
    if allowed_document_ids is not None and not allowed_document_ids:
        return {"text": "", "count": 0}
    if keys and client_id:
        like_clauses = " OR ".join(
            ["(af.subject_text LIKE ? OR af.attribute LIKE ? OR af.value_text LIKE ?)"]
            * len(keys)
        )
        access = build_document_access_where("vd", "d", access_context)
        judgment_authority = _current_judgment_authority_clause("vd")
        from app.services.company_brain_context_builder import atomic_fact_authority_clause

        fact_authority, fact_authority_params = atomic_fact_authority_clause(
            db,
            source_scope_requested=False,
            normalized_source_ids=[],
            project_id=None,
            organization_id=None,
            sandbox_id=None,
            fact_alias="af",
        )
        params: list[Any] = [client_id, client_id, client_id, *access.params]
        params.extend(fact_authority_params)
        source_scope = ""
        if allowed_document_ids is not None:
            ordered_allowed_ids = sorted(allowed_document_ids)
            placeholders = ",".join("?" for _ in ordered_allowed_ids)
            source_scope = f" AND d.id IN ({placeholders})"
            params.extend(ordered_allowed_ids)
        for term in keys:
            pat = f"%{term}%"
            params.extend([pat, pat, pat])
        params.append(limit)
        try:
            rows = list(
                db.fetchall(
                    f"SELECT DISTINCT af.subject_text, af.attribute, af.value_text, af.confidence "
                    "FROM atomic_facts af "
                    "JOIN v2_documents vd ON vd.id = af.source_v2_document_id "
                    "JOIN documents d ON d.id = vd.document_id AND d.client_id = vd.client_id "
                    "LEFT JOIN knowledge_documents kd "
                    "  ON kd.document_id = vd.document_id AND kd.client_id = vd.client_id "
                    "WHERE af.client_id = ? AND vd.client_id = ? AND d.client_id = ? "
                    "AND af.status = 'active' "
                    f"AND ({access.sql}) "
                    "AND COALESCE(kd.lifecycle_status, 'current') = 'current' "
                    f"{fact_authority}{judgment_authority}{source_scope} "
                    f"AND ({like_clauses}) "
                    f"ORDER BY af.confidence DESC, af.updated_at DESC LIMIT ?",
                    tuple(params),
                )
            )
        except Exception:
            rows = []
    if not rows:
        return {"text": "", "count": 0}
    lines = ["[客户本质属性]（来自数据中心 atomic_facts，作辅助提示）"]
    for row in rows:
        subject = str(row["subject_text"] or "").strip()
        attr = str(row["attribute"] or "").strip()
        value = str(row["value_text"] or "").strip()
        if subject and attr and value:
            lines.append(f"  · {subject} · {attr}：{value[:200]}")
    if len(lines) == 1:
        return {"text": "", "count": 0}
    return {"text": "\n".join(lines), "count": len(lines) - 1}


def retrieve_knowledge_bundle(
    db: Database,
    data_dir: Path,
    client_id: str,
    prompt: str,
    access_context: DataCenterAccessContext | dict[str, Any] | None = None,
    priority_document_ids: list[str] | None = None,
    allowed_document_ids: list[str] | None = None,
) -> RetrievalBundle:
    retrieval_started_at = perf_counter()
    query_style = _query_style(prompt)
    query_terms = tokenize(prompt)
    if not query_terms and prompt.strip():
        query_terms = [prompt.strip().lower()]
    strategic_mode = is_strategy_analysis_query(prompt)
    preferred_categories = infer_query_categories(prompt, query_terms)
    priority_ids = {str(item).strip() for item in (priority_document_ids or []) if str(item).strip()}
    # `priority_document_ids` only changes ranking and must never be mistaken
    # for an authorization boundary.  The central receipt always establishes
    # the client-wide maximum; a caller-supplied allowlist can only narrow it.
    caller_allowed_ids = None if allowed_document_ids is None else {
        str(item).strip() for item in allowed_document_ids if str(item).strip()
    }
    authority_allowed_ids, _authority_receipts = active_queryable_document_allowlist(
        db,
        client_id=client_id,
        context=access_context,
    )
    allowed_ids = set(authority_allowed_ids)
    if caller_allowed_ids is not None:
        # A page-specific or strict-source allowlist can only narrow the central
        # authority result.  It can never re-admit a preparing, revoked,
        # unpublished or projection-inconsistent document.
        allowed_ids.intersection_update(caller_allowed_ids)
    if not allowed_ids:
        return RetrievalBundle(
            citations=[],
            coverage=0.0,
            retrieval_summary={
                "docHitCount": 0,
                "sectionHitCount": 0,
                "rawChunkHitCount": 0,
                "masterHitCount": 0,
                "surrogateHitCount": 0,
                "semanticHitCount": 0,
                "authorizedDocumentCandidateCount": 0,
                "semanticAuthorizedCandidateCount": 0,
                "sqlCandidateQueryElapsedMs": 0.0,
                "semanticQueryElapsedMs": 0.0,
                "retrievalElapsedMs": round((perf_counter() - retrieval_started_at) * 1000, 2),
                "readingPassCount": 0,
                "selectedDocumentFamilyCount": 0,
                "selectedCanonicalKinds": [],
                "softwareMaterialIncluded": False,
                "backgroundTrail": [],
                "workingDocumentIds": sorted(priority_ids),
                "workingDocumentHitCount": 0,
                "allowedDocumentIds": [],
                "allowedDocumentHitCount": 0,
                "atomicFactHitCount": 0,
                "strategicMode": strategic_mode,
                "categoryCoverage": [],
                "preferredCategories": preferred_categories,
            },
            context_text="",
            matched_terms=[],
            failure_reason="no_candidate_documents",
        )
    access = build_document_access_where("vd", "d", access_context)
    allowed_scope_sql = ""
    allowed_scope_params: tuple[str, ...] = ()
    ordered_allowed_ids = sorted(allowed_ids)
    allowed_scope_sql = f"AND d.id IN ({','.join('?' for _ in ordered_allowed_ids)})"
    allowed_scope_params = tuple(ordered_allowed_ids)
    sql_candidate_query_started_at = perf_counter()
    rows = db.fetchall(
        f"""
        SELECT vd.*, d.title AS document_title, d.path AS document_path, d.original_source_path AS original_source_path,
               dc.purpose AS card_purpose,
               dc.audience AS card_audience,
               dc.project_context AS card_project_context,
               dc.key_topics_json AS card_key_topics_json,
               dc.good_questions_json AS card_good_questions_json,
               dc.risk_notes AS card_risk_notes,
               dc.generated_model AS card_generated_model,
               dc.input_hash AS card_input_hash,
               dc.prompt_version AS card_prompt_version,
               dc.updated_at AS card_updated_at,
               dc.summary_200 AS card_summary_200,
               dc.one_line_summary AS card_one_line_summary,
               dc.keywords_json AS card_keywords_json,
               dc.tags_json AS card_tags_json,
               kd.id AS knowledge_document_row_id,
               kd.primary_category AS knowledge_primary_category,
               kd.human_folder_category AS knowledge_human_folder_category,
               (
                   SELECT mi.id
                   FROM knowledge_master_index mi
                   JOIN knowledge_surrogates ks2 ON ks2.id = mi.surrogate_id
                   WHERE ks2.client_id = vd.client_id
                     AND ks2.knowledge_document_id IN (COALESCE(kd.id, ''), vd.id, d.id)
                   ORDER BY mi.updated_at DESC
                   LIMIT 1
               ) AS semantic_master_index_id,
               dpo.virtual_path AS path_virtual_path,
               dpo.classification_tags_json AS path_category_tags_json,
               dpo.client_id AS path_recommended_client_id,
               dpo.recommended_owner AS path_recommended_client_name,
               '' AS path_recommended_project_id,
               dpo.recommended_project AS path_recommended_project_name,
               dpo.virtual_path AS path_recommended_folder_label,
               dpo.confidence AS path_optimization_confidence,
               dpo.apply_status AS path_optimization_status,
               dpo.reason AS path_optimization_reasoning,
               dpo.updated_at AS path_optimization_updated_at
        FROM v2_documents vd
        JOIN documents d ON d.id = vd.document_id AND d.client_id = vd.client_id
        LEFT JOIN knowledge_documents kd ON kd.document_id = vd.document_id AND kd.client_id = vd.client_id
        LEFT JOIN document_cards dc ON dc.knowledge_document_id = kd.id
        LEFT JOIN document_path_optimizations dpo ON dpo.id = (
            SELECT dpo2.id
            FROM document_path_optimizations dpo2
            WHERE dpo2.knowledge_document_id = kd.id
            ORDER BY dpo2.updated_at DESC
            LIMIT 1
        )
        WHERE vd.client_id = ?
          AND vd.material_layer IN ('evidence', 'external_media_transcript')
          AND vd.parse_status IN ('ready', 'partial_ready')
          AND COALESCE(vd.is_searchable, 1) = 1
          AND COALESCE(d.is_searchable, 1) = 1
          AND COALESCE(NULLIF(vd.lifecycle_status, ''), 'active') = 'active'
          AND COALESCE(NULLIF(d.lifecycle_status, ''), 'active') = 'active'
          -- 新导入资料的 source_registry 是来源通行证。旧兼容资料可以暂时没有回执，
          -- 但一旦存在回执，就必须至少有一个仍然 active；撤销来源不能被旧向量复活。
          AND (
            NOT EXISTS (
              SELECT 1 FROM source_registry sr_any
               WHERE sr_any.client_id = vd.client_id
                 AND sr_any.raw_reference = vd.id
            )
            OR EXISTS (
              SELECT 1 FROM source_registry sr_active
               WHERE sr_active.client_id = vd.client_id
                 AND sr_active.raw_reference = vd.id
                 AND sr_active.status = 'active'
            )
          )
          -- 迭代 2 F3：默认只检索 current 版本，被 superseded 的旧版不进检索池
          AND COALESCE(kd.lifecycle_status, 'current') = 'current'
          AND {access.sql}
          {allowed_scope_sql}
          {_current_judgment_authority_clause("vd")}
          AND NOT (
            vd.canonical_kind = 'task_doc'
            AND vd.origin_type = 'task'
            AND NOT EXISTS (
              SELECT 1 FROM tasks t
              WHERE t.id = COALESCE(NULLIF(vd.source_entity_id, ''), vd.origin_id)
                AND COALESCE(t.scope_mode, 'COLLAB_SHARED') != 'PERSONAL_ONLY'
            )
          )
          AND NOT (
            vd.canonical_kind = 'task_note_doc'
            AND vd.origin_type = 'task_note'
            AND NOT EXISTS (
              SELECT 1 FROM tasks t
              WHERE t.id = COALESCE(NULLIF(vd.source_entity_id, ''), vd.origin_id)
                AND COALESCE(t.scope_mode, 'COLLAB_SHARED') != 'PERSONAL_ONLY'
            )
          )
          AND NOT (
            vd.canonical_kind = 'review_entry_doc'
            AND vd.origin_type = 'weekly_review_entry'
            AND NOT EXISTS (
              SELECT 1 FROM weekly_review_task_entries entry
              WHERE entry.id = COALESCE(NULLIF(vd.source_entity_id, ''), vd.origin_id)
                AND LOWER(COALESCE(entry.content_domain, 'work')) NOT IN ('personal', 'private')
            )
          )
          AND NOT (
            vd.canonical_kind = 'event_line_doc'
            AND vd.origin_type = 'event_line'
            AND NOT EXISTS (
              SELECT 1 FROM event_lines e
              WHERE e.id = COALESCE(NULLIF(vd.source_entity_id, ''), vd.origin_id)
                AND COALESCE(e.status, 'active') NOT IN ('deleted', 'archived')
                AND LOWER(COALESCE(e.visibility_scope, 'project_public')) NOT IN ('self', 'private', 'personal')
            )
          )
          AND NOT (
            vd.canonical_kind = 'event_line_update_doc'
            AND vd.origin_type = 'event_line_manual_update'
            AND NOT EXISTS (
              SELECT 1 FROM event_lines e
              WHERE e.id = COALESCE(NULLIF(vd.source_entity_id, ''), vd.origin_id)
                AND COALESCE(e.status, 'active') NOT IN ('deleted', 'archived')
                AND LOWER(COALESCE(e.visibility_scope, 'project_public')) NOT IN ('self', 'private', 'personal')
            )
          )
        ORDER BY vd.updated_at DESC
        """,
        (client_id, *access.params, *allowed_scope_params),
    )
    sql_candidate_query_elapsed_ms = round((perf_counter() - sql_candidate_query_started_at) * 1000, 2)
    semantic_master_scores: dict[str, float] = {}
    semantic_chunk_scores: dict[str, float] = {}
    semantic_chunk_document_ids: dict[str, str] = {}
    semantic_projection_status = "legacy_compatibility"
    semantic_projection_reason: str | None = None
    semantic_candidate_threshold = 0.10
    semantic_query_elapsed_ms = 0.0
    semantic_authorized_entry_ids = {
        entry_id
        for row in rows
        for entry_id in (
            str(row["id"] or "").strip(),
            str(row["document_id"] or "").strip(),
            str(row["knowledge_document_row_id"] or "").strip(),
            str(row["semantic_master_index_id"] or "").strip(),
        )
        if entry_id
    }
    if rows and prompt.strip():
        semantic_query_started_at = perf_counter()
        try:
            from app.services import knowledge_base as _knowledge_base

            semantic_candidate_threshold = float(_knowledge_base.MASTER_VECTOR_CANDIDATE_THRESHOLD)
            projection_status = get_vector_projection_status(db, client_id=client_id)
            if projection_status is not None:
                projection_result = search_confirmed_vector_projection(
                    db,
                    data_dir=data_dir,
                    client_id=client_id,
                    prompt=prompt,
                    allowed_v2_document_ids={str(row["id"]) for row in rows},
                    limit=max(8, min(len(rows) * 3, 72)),
                )
                semantic_projection_status = str(projection_result.get("status") or "unavailable")
                semantic_projection_reason = str(projection_result.get("reason") or "") or None
                semantic_master_scores = {
                    str(key): float(value)
                    for key, value in dict(projection_result.get("masterScores") or {}).items()
                }
                semantic_chunk_scores = {
                    str(key): float(value)
                    for key, value in dict(projection_result.get("chunkScores") or {}).items()
                }
                semantic_chunk_document_ids = {
                    str(key): str(value)
                    for key, value in dict(projection_result.get("chunkDocumentIds") or {}).items()
                }
            else:
                # Migration compatibility only: once a client has a projection
                # scope, an unconfirmed generation must degrade to lexical
                # retrieval rather than silently resurrect a legacy collection.
                semantic_master_scores = _knowledge_base.search_master_index_qdrant(
                    data_dir,
                    client_id,
                    prompt,
                    limit=max(8, min(len(rows), 72)),
                    db=db,
                    allowed_entry_ids=semantic_authorized_entry_ids,
                )
        except Exception:
            # 向量服务不可用时仍保留原有词法检索，不把一次外部故障扩大为资料库不可用。
            logger.debug("semantic master-index retrieval unavailable", exc_info=True)
        finally:
            semantic_query_elapsed_ms = round((perf_counter() - semantic_query_started_at) * 1000, 2)
    scored_docs: list[dict[str, Any]] = []
    family_pool: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not has_effective_machine_text(row["markdown_content"], row["preview_text"], row["doc_index_text"]):
            continue
        openable_paths = _openable_paths_for_row(row)
        if str(openable_paths.get("sourceAvailability") or "") == SOURCE_AVAILABILITY_INVALID:
            continue
        card_meta = _card_metadata_for_row(row)
        display_path = str(card_meta.get("displayPath") or openable_paths.get("path") or "")
        score, matched = _score_document_row(query_terms, prompt, row)
        semantic_entry_ids = {
            str(row["id"] or "").strip(),
            str(row["document_id"] or "").strip(),
            str(row["knowledge_document_row_id"] or "").strip(),
            str(row["semantic_master_index_id"] or "").strip(),
        }
        semantic_score = max(
            (float(semantic_master_scores.get(entry_id, 0.0)) for entry_id in semantic_entry_ids if entry_id),
            default=0.0,
        )
        semantic_score = max(
            semantic_score,
            max(
                (
                    float(score)
                    for chunk_id, score in semantic_chunk_scores.items()
                    if semantic_chunk_document_ids.get(chunk_id) == str(row["id"])
                ),
                default=0.0,
            ),
        )
        if semantic_score >= semantic_candidate_threshold:
            score += semantic_score * 0.65
            matched = list(dict.fromkeys([*matched, "semantic_vector"]))
        is_priority_document = bool(
            priority_ids
            and (
                str(row["document_id"] or "").strip() in priority_ids
                or str(row["id"] or "").strip() in priority_ids
            )
        )
        if is_priority_document:
            score += 50.0
            matched = list(dict.fromkeys([*matched, "working_document"]))
        canonical_kind = _canonical_kind_for_row(row)
        if query_style == "intro" and canonical_kind == "raw_file":
            intro_support_text = "\n".join(
                [
                    str(row["file_name"] or row["document_title"] or ""),
                    str(row["visible_category"] or ""),
                    str(row["secondary_category"] or ""),
                    _card_support_text_for_row(row),
                    str(row["preview_text"] or ""),
                    str(row["doc_index_text"] or ""),
                ]
            ).lower()
            intro_bucket = _intro_bucket_from_support_text(intro_support_text)
            if intro_bucket is not None:
                score += 0.35
                if not matched:
                    matched = [f"intro_bucket:{intro_bucket}"]
        if not matched and score <= 0:
            continue
        family_id = _effective_family_id_for_row(row)
        doc_payload = {
            "row": row,
            "score": score,
            "matchedTerms": matched,
            "title": str(row["file_name"] or row["document_title"] or "资料"),
            "path": str(openable_paths.get("path") or ""),
            "displayPath": display_path,
            "virtualOptimizedPath": card_meta.get("virtualOptimizedPath"),
            "pathOptimizationStatus": card_meta.get("pathOptimizationStatus"),
            "pathOptimizationConfidence": card_meta.get("pathOptimizationConfidence"),
            "purpose": card_meta.get("purpose"),
            "audience": card_meta.get("audience"),
            "projectContext": card_meta.get("projectContext"),
            "keyTopics": card_meta.get("keyTopics") or [],
            "goodQuestions": card_meta.get("goodQuestions") or [],
            "riskNotes": card_meta.get("riskNotes"),
            "originalPath": openable_paths.get("originalPath"),
            "managedPath": openable_paths.get("managedPath"),
            "markdownPath": openable_paths.get("markdownPath"),
            "openableKind": openable_paths.get("openableKind"),
            "sourceAvailability": openable_paths.get("sourceAvailability"),
            "originalAvailable": bool(openable_paths.get("originalAvailable")),
            "machineReadableAvailable": bool(openable_paths.get("machineReadableAvailable")),
            "openOriginalDisabledReason": openable_paths.get("openOriginalDisabledReason"),
            "familyId": family_id,
            "canonicalKind": canonical_kind,
            "isPriorityWorkingDocument": is_priority_document,
            "semanticScore": semantic_score,
            "folderCategory": _retrieval_category_for_row(row),
        }
        scored_docs.append(doc_payload)
        bucket = family_pool.setdefault(
            family_id,
            {
                "familyId": family_id,
                "bestScore": float("-inf"),
                "rows": [],
                "matchedTerms": set(),
                "canonicalKinds": set(),
                "folderCategories": set(),
            },
        )
        bucket["rows"].append(doc_payload)
        bucket["bestScore"] = max(float(bucket["bestScore"]), float(score))
        bucket["matchedTerms"].update(matched)
        bucket["canonicalKinds"].add(canonical_kind)
        bucket["folderCategories"].add(_retrieval_category_for_row(row))
        bucket["isPriorityWorkingDocument"] = bool(bucket.get("isPriorityWorkingDocument")) or is_priority_document

    families = list(family_pool.values())
    families.sort(key=lambda item: (1 if item.get("isPriorityWorkingDocument") else 0, float(item["bestScore"])), reverse=True)
    if not families:
        empty_atomic = _retrieve_atomic_facts_for_prompt(
            db,
            client_id,
            prompt,
            query_terms,
            allowed_document_ids=allowed_ids,
            access_context=access_context,
        )
        return RetrievalBundle(
            citations=[],
            coverage=0.0,
            retrieval_summary={
                "docHitCount": 0,
                "sectionHitCount": 0,
                "rawChunkHitCount": 0,
                "masterHitCount": 0,
                "surrogateHitCount": 0,
                "semanticHitCount": 0,
                "authorizedDocumentCandidateCount": len(rows),
                "semanticAuthorizedCandidateCount": 0,
                "sqlCandidateQueryElapsedMs": sql_candidate_query_elapsed_ms,
                "semanticQueryElapsedMs": semantic_query_elapsed_ms,
                "retrievalElapsedMs": round((perf_counter() - retrieval_started_at) * 1000, 2),
                "readingPassCount": 0,
                "selectedDocumentFamilyCount": 0,
                "selectedCanonicalKinds": [],
                "softwareMaterialIncluded": False,
                "backgroundTrail": [],
                "workingDocumentIds": sorted(priority_ids),
                "workingDocumentHitCount": 0,
                "allowedDocumentIds": sorted(allowed_ids or []),
                "allowedDocumentHitCount": 0,
                "atomicFactHitCount": empty_atomic["count"],
                "strategicMode": strategic_mode,
                "categoryCoverage": [],
                "preferredCategories": preferred_categories,
            },
            context_text=empty_atomic["text"],
            matched_terms=[],
            failure_reason="no_candidate_documents",
        )

    selected_pass1: list[dict[str, Any]] = []
    selected_ids: set[str] = set()
    for family in [item for item in families if item.get("isPriorityWorkingDocument")]:
        selected_pass1.append(family)
        selected_ids.add(str(family["familyId"]))
        if len(selected_pass1) >= 8:
            break
    if strategic_mode:
        # 战略问题不能只让总分最高的一类资料垄断上下文。先从每个相关类别
        # 选一个代表家族，再进入常规排序；这恢复旧检索器已有的跨类别调度意图。
        for category in preferred_categories:
            family = next(
                (
                    item
                    for item in families
                    if category in item.get("folderCategories", set())
                    and str(item["familyId"]) not in selected_ids
                ),
                None,
            )
            if family is None:
                continue
            selected_pass1.append(family)
            selected_ids.add(str(family["familyId"]))
            if len(selected_pass1) >= 8:
                break
    if query_style == "intro":
        raw_families = [item for item in families if "raw_file" in item["canonicalKinds"]]
        preferred_raw_families = [item for item in raw_families if _is_intro_primary_family(item)]
        for bucket_name in ("institution", "project", "strategy", "source"):
            candidates = [
                item
                for item in preferred_raw_families
                if _intro_bucket_for_family(item) == bucket_name and item["familyId"] not in selected_ids
            ]
            if not candidates:
                continue
            selected = sorted(candidates, key=lambda item: float(item["bestScore"]), reverse=True)[0]
            selected_pass1.append(selected)
            selected_ids.add(str(selected["familyId"]))
        for family in preferred_raw_families:
            if str(family["familyId"]) in selected_ids:
                continue
            selected_pass1.append(family)
            selected_ids.add(str(family["familyId"]))
            if len(selected_pass1) >= 8:
                break
        for family in raw_families:
            if str(family["familyId"]) in selected_ids:
                continue
            selected_pass1.append(family)
            selected_ids.add(str(family["familyId"]))
            if len(selected_pass1) >= 8:
                break
        if len(selected_pass1) < 8:
            for family in families:
                if str(family["familyId"]) in selected_ids:
                    continue
                selected_pass1.append(family)
                selected_ids.add(str(family["familyId"]))
                if len(selected_pass1) >= 8:
                    break
    elif query_style == "meeting":
        meeting_families = [item for item in families if "meeting_doc" in item["canonicalKinds"]]
        raw_families = [item for item in families if "raw_file" in item["canonicalKinds"]]
        for family in meeting_families[:4]:
            if str(family["familyId"]) in selected_ids:
                continue
            selected_pass1.append(family)
            selected_ids.add(str(family["familyId"]))
        for family in raw_families:
            if str(family["familyId"]) in selected_ids:
                continue
            selected_pass1.append(family)
            selected_ids.add(str(family["familyId"]))
            if len(selected_pass1) >= 8:
                break
        if len(selected_pass1) < 8:
            for family in families:
                if str(family["familyId"]) in selected_ids:
                    continue
                selected_pass1.append(family)
                selected_ids.add(str(family["familyId"]))
                if len(selected_pass1) >= 8:
                    break
    else:
        raw_candidate = next((item for item in families if "raw_file" in item["canonicalKinds"]), None)
        software_candidate = next((item for item in families if any(_is_software_kind(kind) for kind in item["canonicalKinds"])), None)
        if raw_candidate is not None and str(raw_candidate["familyId"]) not in selected_ids:
            selected_pass1.append(raw_candidate)
            selected_ids.add(str(raw_candidate["familyId"]))
        if software_candidate is not None and software_candidate is not raw_candidate and str(software_candidate["familyId"]) not in selected_ids:
            selected_pass1.append(software_candidate)
            selected_ids.add(str(software_candidate["familyId"]))
        for family in families:
            if str(family["familyId"]) in selected_ids:
                continue
            selected_pass1.append(family)
            selected_ids.add(str(family["familyId"]))
            if len(selected_pass1) >= 8:
                break
    selected_terms = {term for family in selected_pass1 for term in family["matchedTerms"]}
    selected_kinds = {kind for family in selected_pass1 for kind in family["canonicalKinds"]}
    uncovered_terms = [term for term in query_terms if term not in selected_terms]

    remaining_families = [family for family in families if family not in selected_pass1]
    remaining_families.sort(
        key=lambda item: (
            1 if query_style == "intro" and any(_is_software_kind(kind) for kind in item["canonicalKinds"]) else 0,
            1 if query_style == "meeting" and "meeting_doc" in item["canonicalKinds"] else 0,
            sum(1 for term in uncovered_terms if term in item["matchedTerms"]),
            len([kind for kind in item["canonicalKinds"] if kind not in selected_kinds]),
            float(item["bestScore"]),
        ),
        reverse=True,
    )
    selected_pass2: list[dict[str, Any]] = []
    for family in remaining_families[:4]:
        selected_pass2.append(family)

    selected_families = [*selected_pass1[:8], *selected_pass2]
    representative_docs = []
    for family in selected_families:
        rows_for_family = sorted(family["rows"], key=lambda item: float(item["score"]), reverse=True)
        if rows_for_family:
            representative_docs.append(rows_for_family[0])
    v2_doc_ids = [str(item["row"]["id"]) for item in representative_docs]
    section_rows = db.fetchall(
        f"""
        SELECT *
        FROM v2_sections
        WHERE v2_document_id IN ({','.join('?' for _ in v2_doc_ids)})
        ORDER BY section_index ASC
        """,
        tuple(v2_doc_ids),
    ) if v2_doc_ids else []
    sections_by_doc: dict[str, list[Any]] = defaultdict(list)
    for row in section_rows:
        sections_by_doc[str(row["v2_document_id"])].append(row)
    chunk_rows = db.fetchall(
        f"""
        SELECT id, v2_document_id, v2_section_id, section_label, content, searchable_text
        FROM v2_chunks
        WHERE v2_document_id IN ({','.join('?' for _ in v2_doc_ids)})
        ORDER BY v2_document_id ASC, chunk_index ASC
        """,
        tuple(v2_doc_ids),
    ) if v2_doc_ids else []
    chunks_by_doc: dict[str, list[Any]] = defaultdict(list)
    chunks_by_section: dict[str, list[Any]] = defaultdict(list)
    for row in chunk_rows:
        chunks_by_doc[str(row["v2_document_id"])].append(row)
        section_id = str(row["v2_section_id"] or "").strip()
        if section_id:
            chunks_by_section[section_id].append(row)

    citations: list[CitationMatch] = []
    matched_terms: set[str] = set()
    background_trail: list[dict[str, Any]] = []
    for doc in representative_docs:
        row = doc["row"]
        doc_sections = sections_by_doc.get(str(row["id"]), [])
        scored_segments: list[tuple[float, str, str | None, list[str], str | None]] = []
        for chunk in chunks_by_doc.get(str(row["id"]), []):
            chunk_score = float(semantic_chunk_scores.get(str(chunk["id"]), 0.0))
            if chunk_score <= 0:
                continue
            chunk_content = str(chunk["content"] or chunk["searchable_text"] or "").strip()
            if not chunk_content:
                continue
            scored_segments.append(
                (
                    float(doc["score"]) * 0.35 + chunk_score * 1.1,
                    chunk_content,
                    str(chunk["section_label"] or "正文"),
                    list(dict.fromkeys([*doc["matchedTerms"], "semantic_vector_chunk"])),
                    str(chunk["id"]),
                )
            )
        for section in doc_sections:
            section_title = str(section["title"] or "正文")
            section_content = str(section["content"] or "")
            section_score, section_matched = _score_by_terms(
                query_terms,
                section_title.lower(),
                section_content[:3600].lower(),
                title_weight=2.0,
            )
            section_score += float(doc["score"]) * 0.35
            for segment in _split_reading_segments(section_content):
                canonical_kind = _canonical_kind_for_row(row)
                if _is_low_information_system_segment(canonical_kind, section_title, segment):
                    continue
                segment_score, segment_matched = _score_by_terms(query_terms, segment.lower(), title_weight=1.2)
                merged_terms = sorted(set([*doc["matchedTerms"], *section_matched, *segment_matched]))
                # Section text is a retrieval aid, not an evidence identity.
                # Bind it only when it is covered by an exact persisted chunk
                # in the same v2 section; otherwise it remains non-openable.
                normalized_segment = normalize_text(segment)
                matching_chunk_ids = [
                    str(chunk["id"])
                    for chunk in chunks_by_section.get(str(section["id"]), [])
                    if normalized_segment
                    and (
                        normalized_segment in normalize_text(str(chunk["content"] or ""))
                        or normalize_text(str(chunk["content"] or "")) in normalized_segment
                    )
                ]
                exact_chunk_id = matching_chunk_ids[0] if len(matching_chunk_ids) == 1 else None
                scored_segments.append(
                    (section_score + segment_score, segment, section_title, merged_terms, exact_chunk_id)
                )
        if not scored_segments:
            fallback_excerpt = str(row["preview_text"] or "")
            canonical_kind = _canonical_kind_for_row(row)
            if fallback_excerpt and not _is_low_information_system_segment(canonical_kind, "文档摘要", fallback_excerpt):
                scored_segments.append(
                    (
                        float(doc["score"]),
                        fallback_excerpt[:2200],
                        "文档摘要",
                        list(doc["matchedTerms"]),
                        None,
                    )
                )
        scored_segments.sort(key=lambda item: item[0], reverse=True)
        for score, segment, section_title, segment_terms, matched_chunk_id in scored_segments[:2]:
            matched_terms.update(segment_terms)
            citations.append(
                CitationMatch(
                    knowledge_document_id=str(row["document_id"] or row["id"]),
                    chunk_id=matched_chunk_id,
                    title=str(doc["title"]),
                    excerpt=str(segment)[:2200],
                    score=round(float(score), 4),
                    coverage=0.0,
                    section_label=section_title,
                    source_stage="vector_chunk" if matched_chunk_id else "raw_chunk",
                    drillthrough_used=True,
                    matched_terms=segment_terms,
                    path=str(doc["path"]),
                    original_path=str(doc.get("originalPath") or "") or None,
                    managed_path=str(doc.get("managedPath") or "") or None,
                    markdown_path=str(doc.get("markdownPath") or "") or None,
                    openable_kind=str(doc.get("openableKind") or "") or None,
                    source_availability=str(doc.get("sourceAvailability") or "") or None,
                    original_available=bool(doc.get("originalAvailable")),
                    machine_readable_available=bool(doc.get("machineReadableAvailable")),
                    open_original_disabled_reason=str(doc.get("openOriginalDisabledReason") or "") or None,
                    display_path=str(doc.get("displayPath") or "") or None,
                    virtual_optimized_path=str(doc.get("virtualOptimizedPath") or "") or None,
                    path_optimization_status=str(doc.get("pathOptimizationStatus") or "") or None,
                    path_optimization_confidence=doc.get("pathOptimizationConfidence"),
                    purpose=str(doc.get("purpose") or "") or None,
                    audience=str(doc.get("audience") or "") or None,
                    project_context=str(doc.get("projectContext") or "") or None,
                    key_topics=[str(item) for item in doc.get("keyTopics") or [] if str(item).strip()],
                    good_questions=[str(item) for item in doc.get("goodQuestions") or [] if str(item).strip()],
                    risk_notes=str(doc.get("riskNotes") or "") or None,
                    document_family_id=str(row["document_family_id"] or doc["familyId"]),
                    canonical_kind=_canonical_kind_for_row(row),
                    origin_type=str(row["origin_type"] or ""),
                    origin_id=str(row["origin_id"] or ""),
                    is_searchable=bool(int(row["is_searchable"] or 1)),
                )
            )
        background_trail.append(
            {
                "title": str(doc["title"]),
                "stage": "family_first",
                "sectionLabel": None,
                "path": str(doc["path"]),
                "originalPath": str(doc.get("originalPath") or ""),
                "managedPath": str(doc.get("managedPath") or ""),
                "markdownPath": str(doc.get("markdownPath") or ""),
                "openableKind": str(doc.get("openableKind") or ""),
                "sourceAvailability": str(doc.get("sourceAvailability") or ""),
                "originalAvailable": bool(doc.get("originalAvailable")),
                "machineReadableAvailable": bool(doc.get("machineReadableAvailable")),
                "openOriginalDisabledReason": str(doc.get("openOriginalDisabledReason") or ""),
                "displayPath": str(doc.get("displayPath") or ""),
                "virtualOptimizedPath": str(doc.get("virtualOptimizedPath") or ""),
                "pathOptimizationStatus": str(doc.get("pathOptimizationStatus") or ""),
                "pathOptimizationConfidence": doc.get("pathOptimizationConfidence"),
                "purpose": str(doc.get("purpose") or ""),
                "audience": str(doc.get("audience") or ""),
                "projectContext": str(doc.get("projectContext") or ""),
                "keyTopics": doc.get("keyTopics") or [],
                "goodQuestions": doc.get("goodQuestions") or [],
                "riskNotes": str(doc.get("riskNotes") or ""),
                "excerpt": str(row["preview_text"] or "")[:180],
                "documentFamilyId": str(row["document_family_id"] or doc["familyId"]),
                "canonicalKind": _canonical_kind_for_row(row),
            }
        )
        if len(citations) >= 24:
            break

    citations = citations[:24]
    selected_document_families = list(dict.fromkeys([item.document_family_id or item.knowledge_document_id for item in citations]))
    selected_canonical_kinds = list(dict.fromkeys([item.canonical_kind or "raw_file" for item in citations]))
    selected_document_ids = {str(item.knowledge_document_id or "") for item in citations}
    category_coverage = list(
        dict.fromkeys(
            str(doc.get("folderCategory") or "其他资料")
            for doc in representative_docs
            if str(doc["row"]["document_id"] or doc["row"]["id"]) in selected_document_ids
        )
    )
    coverage = round(len(matched_terms) / len(query_terms), 2) if query_terms and citations else 0.0
    if citations:
        coverage = max(0.55, coverage)
    citations = [
        CitationMatch(
            knowledge_document_id=item.knowledge_document_id,
            chunk_id=item.chunk_id,
            title=item.title,
            excerpt=item.excerpt,
            score=item.score,
            coverage=coverage,
            section_label=item.section_label,
            source_stage=item.source_stage,
            drillthrough_used=item.drillthrough_used,
            matched_terms=item.matched_terms,
            path=item.path,
            original_path=item.original_path,
            managed_path=item.managed_path,
            markdown_path=item.markdown_path,
            openable_kind=item.openable_kind,
            source_availability=item.source_availability,
            original_available=item.original_available,
            machine_readable_available=item.machine_readable_available,
            open_original_disabled_reason=item.open_original_disabled_reason,
            display_path=item.display_path,
            virtual_optimized_path=item.virtual_optimized_path,
            path_optimization_status=item.path_optimization_status,
            path_optimization_confidence=item.path_optimization_confidence,
            purpose=item.purpose,
            audience=item.audience,
            project_context=item.project_context,
            key_topics=item.key_topics,
            good_questions=item.good_questions,
            risk_notes=item.risk_notes,
            document_family_id=item.document_family_id,
            canonical_kind=item.canonical_kind,
            origin_type=item.origin_type,
            origin_id=item.origin_id,
            is_searchable=item.is_searchable,
        )
        for item in citations
    ]
    context_lines = []
    for index, citation in enumerate(citations, start=1):
        label = citation.title
        if citation.section_label:
            label = f"{label} / {citation.section_label}"
        card_context_parts = []
        if citation.purpose:
            card_context_parts.append(f"用途：{citation.purpose}")
        if citation.audience:
            card_context_parts.append(f"服务对象：{citation.audience}")
        if citation.project_context:
            card_context_parts.append(f"项目语境：{citation.project_context}")
        if citation.key_topics:
            card_context_parts.append(f"主题：{'、'.join(citation.key_topics[:6])}")
        if citation.good_questions:
            card_context_parts.append(f"适合回答：{'、'.join(citation.good_questions[:3])}")
        if citation.risk_notes:
            card_context_parts.append(f"风险提示：{citation.risk_notes}")
        card_context = "；".join(card_context_parts)
        card_context_line = f"名片：{card_context}\n" if card_context else ""
        context_lines.append(
            f"[证据{index}] {label}\n命中要点：{'、'.join(citation.matched_terms) or '无'}\n"
            f"{card_context_line}原文：{citation.excerpt}"
        )
    retrieval_summary = {
        "docHitCount": len(families),
        "sectionHitCount": len(section_rows),
        "rawChunkHitCount": len(citations),
        "masterHitCount": len(families),
        "surrogateHitCount": 0,
        "semanticHitCount": len({
            item.knowledge_document_id
            for item in citations
            if "semantic_vector" in item.matched_terms
        }),
        "semanticChunkHitCount": sum(1 for item in citations if item.chunk_id),
        "authorizedDocumentCandidateCount": len(rows),
        "semanticAuthorizedCandidateCount": sum(
            1
            for item in scored_docs
            if float(item.get("semanticScore") or 0.0) >= semantic_candidate_threshold
        ),
        "sqlCandidateQueryElapsedMs": sql_candidate_query_elapsed_ms,
        "semanticQueryElapsedMs": semantic_query_elapsed_ms,
        "semanticProjectionStatus": semantic_projection_status,
        "semanticProjectionReason": semantic_projection_reason,
        "retrievalElapsedMs": round((perf_counter() - retrieval_started_at) * 1000, 2),
        "readingPassCount": 2,
        "selectedDocumentFamilyCount": len(selected_document_families),
        "selectedCanonicalKinds": selected_canonical_kinds,
        "softwareMaterialIncluded": any(_is_software_kind(kind) for kind in selected_canonical_kinds),
        "backgroundTrail": background_trail[:12],
        "workingDocumentIds": sorted(priority_ids),
        "workingDocumentHitCount": sum(1 for item in citations if str(item.knowledge_document_id or "").strip() in priority_ids),
        "allowedDocumentIds": sorted(allowed_ids or []),
        "allowedDocumentHitCount": len({
            str(item.knowledge_document_id or "").strip()
            for item in citations
            if allowed_ids is not None and str(item.knowledge_document_id or "").strip() in allowed_ids
        }),
        "strategicMode": strategic_mode,
        "categoryCoverage": category_coverage,
        "preferredCategories": preferred_categories,
    }
    atomic_block = _retrieve_atomic_facts_for_prompt(
        db,
        client_id,
        prompt,
        query_terms,
        allowed_document_ids=allowed_ids,
        access_context=access_context,
    )
    retrieval_summary["atomicFactHitCount"] = atomic_block["count"]
    if atomic_block["text"]:
        context_lines.append(atomic_block["text"])
    return RetrievalBundle(
        citations=citations,
        coverage=coverage,
        retrieval_summary=retrieval_summary,
        context_text="\n\n".join(context_lines),
        matched_terms=sorted(matched_terms),
        failure_reason=None if citations else "no_grounded_citations",
    )
