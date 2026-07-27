from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any

from app.db import Database
from app.models import EvidenceItem
from app.services.data_center_access import DataCenterAccessContext, build_document_access_where


_STRICT_SOURCE_PROMPT_TOKENS = (
    "只根据",
    "仅根据",
    "只基于",
    "仅基于",
    "只依据",
    "仅依据",
)

_EXPLICIT_ZH_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年")
_FILE_REFERENCE_RE = re.compile(r"\.(?:md|pdf|docx?|pptx?|xlsx?|txt)(?![a-z0-9])", re.IGNORECASE)
_FILE_SUFFIX = r"(?:md|pdf|docx?|pptx?|xlsx?|txt)"
_FILE_END_RE = re.compile(rf"\.{_FILE_SUFFIX}(?![a-z0-9])", re.IGNORECASE)
_FILE_NAME_FULL_RE = re.compile(rf".+\.{_FILE_SUFFIX}", re.IGNORECASE)
_QUOTE_PAIRS = (("《", "》"), ("“", "”"), ('"', '"'), ("'", "'"), ("「", "」"), ("『", "』"), ("（", "）"), ("(", ")"), ("`", "`"), ("【", "】"))
_PLAIN_BOUNDARY_RE = re.compile(
    r"(?:只|仅)(?:根据|基于|依据)|(?:根据|基于|依据)|[，,。、！？!?:：；;\r\n]"
)
_LEADING_FILE_JOINER_RE = re.compile(r"^\s*(?:以及|并且|和|与|及|and)\s*", re.IGNORECASE)
_LEADING_SOURCE_DESCRIPTOR_RE = re.compile(
    r"^\s*(?:(?:这个|该|已经)?已?导入的?|(?:这个|该)文件)\s*",
    re.IGNORECASE,
)
_TRAILING_FILE_JOINER_RE = re.compile(r"\s*(?:以及|并且|和|与|及|and)\s*$", re.IGNORECASE)
_STRICT_SCOPE_FAILURE_REASONS = {
    "scope_missing": "strict_source_scope_missing",
    "not_found": "strict_source_not_found",
    "ambiguous": "strict_source_ambiguous",
    "missing_stable_id": "strict_source_missing_stable_id",
    "working_document_mismatch": "strict_source_working_document_mismatch",
}

_EXHAUSTIVE_EVIDENCE_SCOPE_TOKENS = (
    "全部",
    "逐一",
    "每一",
    "每个",
    "全量",
    "穷尽",
    "无一遗漏",
    "不遗漏",
)
_EXHAUSTIVE_ALL_NOUN_RE = re.compile(
    r"所有(?:的)?(?:资料|文件|文档|版本|证据|矛盾|内容|记录|信息|判断|来源|项目|任务|会议|日程|事实|材料)"
)
_EXHAUSTIVE_EVIDENCE_ACTION_RE = re.compile(
    r"(?:完整|全面)(?:地)?(?:列出|梳理|盘点|枚举|覆盖|核对|检查|比较|对比|分析|说明)"
    r"(?:全部|所有)(?:的)?(?:资料|文件|文档|版本|证据|矛盾|内容|记录|信息|判断|来源|材料)"
)


@dataclass(frozen=True)
class StrictDocumentAllowlist:
    requested_filenames: tuple[str, ...]
    document_ids: frozenset[str]
    status: str


@dataclass(frozen=True)
class StrictSourceScope:
    requested_filenames: tuple[str, ...]
    working_document_ids: tuple[str, ...]
    document_ids: frozenset[str]
    status: str

    @property
    def applies_boundary(self) -> bool:
        return self.status != "not_applicable"

    def as_dict(self) -> dict[str, object]:
        return {
            "requestedFilenames": list(self.requested_filenames),
            "workingDocumentIds": list(self.working_document_ids),
            "documentIds": sorted(self.document_ids),
            "status": self.status,
        }


@dataclass(frozen=True)
class _CatalogDocument:
    document_id: str
    filenames: frozenset[str]


def strict_source_failure_reason(status: object) -> str | None:
    return _STRICT_SCOPE_FAILURE_REASONS.get(str(status or "").strip())


def requested_source_filenames(prompt: str) -> tuple[str, ...]:
    """Extract exact user-named files; never infer a fuzzy title match."""

    text = unicodedata.normalize("NFKC", str(prompt or ""))
    masked = list(text)
    candidates: list[tuple[int, str]] = []

    # Consume quoted spans first. Masking prevents the plain pass from finding a
    # second, shorter filename inside the same quoted filename.
    for opening, closing in _QUOTE_PAIRS:
        start = 0
        while True:
            left = text.find(opening, start)
            if left < 0:
                break
            right = text.find(closing, left + len(opening))
            if right < 0:
                break
            content = text[left + len(opening) : right].strip()
            if _FILE_NAME_FULL_RE.fullmatch(content):
                candidates.append((left, content))
            for index in range(left, right + len(closing)):
                masked[index] = " "
            start = right + len(closing)

    plain_text = "".join(masked)
    previous_file_end = 0
    for match in _FILE_END_RE.finditer(plain_text):
        prefix = plain_text[previous_file_end : match.start()]
        boundary_end = 0
        for boundary in _PLAIN_BOUNDARY_RE.finditer(prefix):
            boundary_end = boundary.end()
        candidate = prefix[boundary_end:] + match.group(0)
        candidate = _LEADING_FILE_JOINER_RE.sub("", candidate).strip()
        candidate = _LEADING_SOURCE_DESCRIPTOR_RE.sub("", candidate).strip()
        # When several unquoted files are adjacent, the previous extension is a
        # stable boundary for the next candidate.
        candidate = _TRAILING_FILE_JOINER_RE.sub("", candidate).strip()
        if candidate:
            candidates.append((match.start() - len(candidate), candidate))
        previous_file_end = match.end()

    names: list[str] = []
    seen: set[str] = set()
    for _, candidate in sorted(candidates, key=lambda item: item[0]):
        basename = PurePath(candidate.replace("\\", "/")).name.strip()
        normalized_key = unicodedata.normalize("NFKC", basename).casefold()
        if basename and normalized_key not in seen and _FILE_NAME_FULL_RE.fullmatch(basename):
            seen.add(normalized_key)
            names.append(basename)
    return tuple(names)


def _normalized_filename(value: object) -> str:
    basename = PurePath(unicodedata.normalize("NFKC", str(value or "")).replace("\\", "/")).name.strip()
    return basename.casefold()


def _authoritative_raw_document_catalog(
    db: Database,
    *,
    client_id: str,
    access_context: DataCenterAccessContext | dict[str, Any] | None = None,
) -> list[_CatalogDocument]:
    access = build_document_access_where("vd", "d", access_context)
    rows = db.fetchall(
        f"""
        SELECT d.id AS document_id, d.title, d.path, d.original_source_path,
               vd.file_name, vd.original_path, vd.managed_path, vd.markdown_path
        FROM v2_documents vd
        JOIN documents d ON d.id = vd.document_id AND d.client_id = vd.client_id
        LEFT JOIN knowledge_documents kd
          ON kd.document_id = vd.document_id AND kd.client_id = vd.client_id
        WHERE vd.client_id = ?
          AND vd.material_layer IN ('evidence', 'external_media_transcript')
          AND COALESCE(NULLIF(vd.canonical_kind, ''), NULLIF(d.canonical_kind, ''), 'raw_file') = 'raw_file'
          AND vd.parse_status IN ('ready', 'partial_ready')
          AND COALESCE(vd.is_searchable, 1) = 1
          AND COALESCE(d.is_searchable, 1) = 1
          AND COALESCE(NULLIF(vd.lifecycle_status, ''), 'active') = 'active'
          AND COALESCE(NULLIF(d.lifecycle_status, ''), 'active') = 'active'
          AND COALESCE(kd.lifecycle_status, 'current') = 'current'
          AND {access.sql}
        ORDER BY vd.updated_at DESC
        """,
        (client_id, *access.params),
    )
    catalog: dict[str, set[str]] = {}
    for row in rows:
        document_id = str(row["document_id"] or "").strip()
        filenames = catalog.setdefault(document_id, set())
        for key in ("title", "path", "original_source_path", "file_name", "original_path", "managed_path", "markdown_path"):
            normalized = _normalized_filename(row[key])
            if normalized:
                filenames.add(normalized)
    return [_CatalogDocument(document_id=document_id, filenames=frozenset(names)) for document_id, names in catalog.items()]


def resolve_strict_source_scope(
    db: Database,
    *,
    client_id: str | None,
    prompt: str,
    working_document_ids: Iterable[str] | None = None,
    source_scope_mode: str = "auto",
    access_context: DataCenterAccessContext | dict[str, Any] | None = None,
) -> StrictSourceScope:
    """Resolve a strict source request before retrieval against the full client catalog."""

    requested = requested_source_filenames(prompt)
    working_ids = tuple(dict.fromkeys(str(item).strip() for item in (working_document_ids or ()) if str(item).strip()))
    normalized_mode = str(source_scope_mode or "auto").strip().lower()
    strict_intent = normalized_mode == "strict" or is_strict_source_grounding_prompt(prompt)
    if not strict_intent:
        return StrictSourceScope(requested, working_ids, frozenset(), "not_applicable")
    if normalized_mode == "strict" and not requested and not working_ids:
        return StrictSourceScope(requested, working_ids, frozenset(), "scope_missing")
    if is_strict_source_grounding_prompt(prompt) and not requested and not working_ids:
        return StrictSourceScope(requested, working_ids, frozenset(), "scope_missing")
    if not str(client_id or "").strip():
        return StrictSourceScope(requested, working_ids, frozenset(), "not_found")

    catalog = _authoritative_raw_document_catalog(
        db,
        client_id=str(client_id).strip(),
        access_context=access_context,
    )
    catalog_ids = {item.document_id for item in catalog if item.document_id}
    supplied_working = set(working_ids)
    eligible_working = supplied_working & catalog_ids
    if supplied_working and eligible_working != supplied_working:
        return StrictSourceScope(requested, working_ids, frozenset(), "working_document_mismatch")

    if not requested:
        if eligible_working:
            return StrictSourceScope(requested, working_ids, frozenset(eligible_working), "resolved")
        return StrictSourceScope(requested, working_ids, frozenset(), "not_found")

    resolved: set[str] = set()
    for filename in requested:
        normalized = _normalized_filename(filename)
        matches = [item for item in catalog if normalized in item.filenames]
        ids = {item.document_id for item in matches if item.document_id}
        if matches and not ids:
            return StrictSourceScope(requested, working_ids, frozenset(), "missing_stable_id")
        if not matches:
            return StrictSourceScope(requested, working_ids, frozenset(), "not_found")
        if supplied_working:
            matching_working_ids = ids & eligible_working
            if not matching_working_ids:
                return StrictSourceScope(requested, working_ids, frozenset(), "working_document_mismatch")
            if len(matching_working_ids) > 1:
                return StrictSourceScope(requested, working_ids, frozenset(), "ambiguous")
            resolved.update(matching_working_ids)
        else:
            if len(ids) > 1:
                return StrictSourceScope(requested, working_ids, frozenset(), "ambiguous")
            resolved.update(ids)
    if not resolved:
        return StrictSourceScope(requested, working_ids, frozenset(), "missing_stable_id")
    return StrictSourceScope(requested, working_ids, frozenset(resolved), "resolved")


def _evidence_filenames(item: EvidenceItem) -> set[str]:
    values = (item.title, item.path, item.originalPath, item.managedPath, item.markdownPath)
    return {
        _normalized_filename(value)
        for value in values
        if str(value or "").strip()
    }


def resolve_strict_document_allowlist(
    *,
    prompt: str,
    evidence: Iterable[EvidenceItem],
) -> StrictDocumentAllowlist:
    """Resolve an explicit strict-file request to exact stable document IDs.

    A filename match without a stable ID is rejected.  Multiple stable IDs for
    one exact basename are ambiguous and must not silently widen retrieval.
    """

    requested = requested_source_filenames(prompt)
    if not is_strict_original_file_prompt(prompt) or not requested:
        return StrictDocumentAllowlist(requested, frozenset(), "not_applicable")

    items = [item for item in evidence if is_original_file_evidence(item)]
    resolved: set[str] = set()
    for filename in requested:
        matches = [item for item in items if filename.casefold() in _evidence_filenames(item)]
        ids = {str(item.documentId).strip() for item in matches if str(item.documentId or "").strip()}
        if not matches:
            return StrictDocumentAllowlist(requested, frozenset(), "not_found")
        if len(ids) > 1:
            return StrictDocumentAllowlist(requested, frozenset(), "ambiguous")
        if not ids:
            return StrictDocumentAllowlist(requested, frozenset(), "missing_stable_id")
        resolved.update(ids)
    return StrictDocumentAllowlist(requested, frozenset(resolved), "resolved")


def is_strict_source_grounding_prompt(prompt: str) -> bool:
    normalized = re.sub(r"\s+", "", str(prompt or ""))
    return any(token in normalized for token in _STRICT_SOURCE_PROMPT_TOKENS)


def is_strict_original_file_prompt(prompt: str) -> bool:
    """Whether the user explicitly limits the answer to imported file text."""

    text = str(prompt or "")
    normalized = re.sub(r"\s+", "", text)
    if not is_strict_source_grounding_prompt(text):
        return False
    return "已导入" in normalized or bool(_FILE_REFERENCE_RE.search(text))


def requires_exhaustive_evidence_coverage(prompt: str) -> bool:
    """Return true when top-N clipping would contradict the requested scope."""

    normalized = re.sub(r"\s+", "", str(prompt or "")).lower()
    # A comparison, a version question, or the word "完整性" does not by
    # itself request the entire corpus.  Removing every selector bound for
    # those ordinary prompts turns a correctness guard into a performance
    # denial of service.  Only an explicit all-items scope (or an explicit
    # complete-enumeration action) opens the full evidence window.
    return (
        any(token in normalized for token in _EXHAUSTIVE_EVIDENCE_SCOPE_TOKENS)
        or bool(_EXHAUSTIVE_ALL_NOUN_RE.search(normalized))
        or bool(_EXHAUSTIVE_EVIDENCE_ACTION_RE.search(normalized))
    )


def is_original_file_evidence(item: EvidenceItem) -> bool:
    return str(item.canonicalKind or "").strip().lower() == "raw_file"


def is_derived_document_evidence(item: EvidenceItem) -> bool:
    canonical_kind = str(item.canonicalKind or "").strip().lower()
    return bool(canonical_kind and canonical_kind != "raw_file")


def evidence_selection_slot_key(item: EvidenceItem) -> str:
    """One generated document gets one answer-evidence slot.

    Original files may contribute multiple non-duplicate chunks because those
    chunks are the reading material itself. Generated/system documents are a
    compressed judgment layer; letting several chunks from the same generated
    document occupy several slots creates false corroboration.
    """

    if not is_derived_document_evidence(item):
        return "raw-or-state:" + ":".join(
            (
                str(item.documentId or ""),
                str(item.path or "").strip().lower(),
                re.sub(r"\s+", "", str(item.excerpt or "").lower())[:120],
            )
        )

    document_id = str(item.documentId or "").strip()
    if document_id:
        return f"derived-document:{document_id}"
    family_id = str(item.documentFamilyId or "").strip()
    canonical_kind = str(item.canonicalKind or "").strip().lower()
    origin_id = str(item.originId or "").strip()
    if family_id:
        return f"derived-family-kind:{family_id}:{canonical_kind}:{origin_id}"
    path = str(item.path or "").strip().lower()
    return f"derived-fallback:{canonical_kind}:{origin_id}:{path}:{item.title.strip().lower()}"


def unsupported_explicit_years(
    *,
    answer: str,
    evidence: Iterable[EvidenceItem],
) -> list[str]:
    """Return explicit Chinese years asserted by the answer but absent in source.

    When original-file evidence exists, generated/system documents cannot be
    used to legitimize a year that the original omitted. This is intentionally
    narrow: it blocks the observed hard-fact invention without pretending to
    solve general natural-language entailment.
    """

    items = list(evidence)
    originals = [item for item in items if is_original_file_evidence(item)]
    source_items = originals or items
    source_text = "\n".join(
        " ".join(
            value
            for value in (
                str(item.sectionLabel or ""),
                str(item.excerpt or ""),
            )
            if value
        )
        for item in source_items
    )
    source_years = {match.group(1) for match in _EXPLICIT_ZH_YEAR_RE.finditer(source_text)}
    answer_years = list(dict.fromkeys(match.group(1) for match in _EXPLICIT_ZH_YEAR_RE.finditer(str(answer or ""))))
    return [f"{year}年" for year in answer_years if year not in source_years]
